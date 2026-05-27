#!/usr/bin/env python3
"""Codex 风格的 unified exec — 后台 watcher 持续读 PTY，每次操作返回增量输出."""

import subprocess
from subprocess import Popen
import os
import time
import select
import pty
from tty import setraw
import re
import threading

# ── ANSI 清理 ────────────────────────────────────────────────────────

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\][0-9;]*[^\x07]*\x07|\r\x1b")


# ── ProcessEntry: 每个 PTY 进程有独立的后台 watcher ─────────────────

class ProcessEntry:
    def __init__(self, pid: str, master_fd: int, proc: Popen, cmd: str):
        self.pid = pid
        self.master_fd = master_fd
        self.proc = proc
        self.cmd = cmd
        self.last_used = time.time()
        self._buf: list[str] = []  # 累积输出
        self._lock = threading.Lock()
        self._running = True
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()

    def _watch(self):
        """后台持续读 PTY，把数据追加到 _buf"""
        while self._running:
            r, _, _ = select.select([self.master_fd], [], [], 0.2)
            if r:
                try:
                    data = os.read(self.master_fd, 4096)
                except (BlockingIOError, OSError):
                    continue
                if not data:
                    break  # fd 关闭
                with self._lock:
                    self._buf.append(data.decode("utf-8", errors="replace"))
            # 检查进程是否退出
            if self.proc.poll() is not None:
                # 读最后的残留
                time.sleep(0.1)
                try:
                    while True:
                        r, _, _ = select.select([self.master_fd], [], [], 0.1)
                        if not r:
                            break
                        data = os.read(self.master_fd, 4096)
                        if not data:
                            break
                        with self._lock:
                            self._buf.append(data.decode("utf-8", errors="replace"))
                except (BlockingIOError, OSError):
                    pass
                break

    def flush(self, clean: bool = True) -> str:
        """取出所有累积输出并清空 buffer"""
        with self._lock:
            raw = "".join(self._buf)
            self._buf.clear()
        if clean:
            raw = ANSI_RE.sub("", raw)
            raw = raw.replace("\r", "")
        return raw

    def is_alive(self) -> bool:
        return self.proc.poll() is None

    def touch(self):
        self.last_used = time.time()

    def kill(self):
        self._running = False
        self.proc.kill()
        try:
            os.close(self.master_fd)
        except OSError:
            pass


# ── ProcessManager ───────────────────────────────────────────────────

class ProcessManager:
    MAX = 8

    def __init__(self):
        self._store: dict[int, ProcessEntry] = {}
        self._next_pid = 100

    def _evict(self):
        if len(self._store) < self.MAX:
            return
        protect = 2
        sorted_pids = sorted(self._store, key=lambda p: self._store[p].last_used)
        for pid in sorted_pids[:-protect]:
            print(f"[evict] session {pid}")
            self._store[pid].kill()
            del self._store[pid]

    def alloc(self, master_fd, proc, cmd) -> int:
        self._evict()
        pid = self._next_pid
        self._next_pid += 1
        self._store[pid] = ProcessEntry(str(pid), master_fd, proc, cmd)
        return pid

    def get(self, pid: int) -> ProcessEntry | None:
        entry = self._store.get(pid)
        if entry:
            entry.touch()
        return entry

    def close(self, pid: int):
        entry = self._store.pop(pid, None)
        if entry:
            entry.kill()

    def close_all(self):
        for pid in list(self._store):
            self.close(pid)

    def list(self):
        return [(p.pid, p.cmd, "alive" if p.is_alive() else "dead",
                 f"{time.time()-p.last_used:.0f}s ago")
                for p in self._store.values()]


_pm = ProcessManager()


# ── exec_command ─────────────────────────────────────────────────────

def exec_command(cmd: str, tty: bool = False, timeout: int = 10,
                 workdir: str = ".", shell: str = "/bin/zsh") -> dict:
    """
    tty=false: pipe 模式，一次性
    tty=true:  PTY + 后台 watcher，返回 session_id
    """
    if not tty:
        try:
            r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                               timeout=timeout, cwd=workdir, executable=shell,
                               env=os.environ)
            output = r.stdout
            if r.stderr:
                output += "\n[stderr]\n" + r.stderr
            return {"session_id": None, "exit_code": r.returncode,
                    "output": output[:4000], "tty": False}
        except subprocess.TimeoutExpired:
            return {"session_id": None, "exit_code": -1,
                    "output": "[timeout]", "tty": False}

    # ── PTY 模式 ──
    master_fd, slave_fd = pty.openpty()
    setraw(master_fd)

    proc = Popen(
        [shell, "-ic", cmd],
        stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
        cwd=workdir, env=os.environ, preexec_fn=os.setsid, close_fds=True,
    )
    os.close(slave_fd)

    # 等初始输出积累
    time.sleep(timeout)

    pid = _pm.alloc(master_fd, proc, cmd)
    entry = _pm.get(pid)
    output = entry.flush()

    if not entry.is_alive():
        _pm.close(pid)
        return {"session_id": None, "exit_code": proc.returncode,
                "output": output[:4000], "tty": True}

    return {"session_id": pid, "exit_code": None,
            "output": output[:4000], "tty": True}


# ── write_stdin ──────────────────────────────────────────────────────

def write_stdin(session_id: int, chars: str = "", timeout: int = 5) -> dict:
    """往 session 写输入，返回自上次操作以来的增量输出"""
    entry = _pm.get(session_id)
    if not entry:
        return {"error": f"session {session_id} 不存在"}
    if not entry.is_alive():
        return {"session_id": None, "exit_code": entry.proc.returncode,
                "output": "[session 已退出]"}

    # 写输入
    if chars:
        decoded = chars.encode().decode("unicode_escape")
        os.write(entry.master_fd, decoded.encode())

    # 等命令执行并积累输出
    time.sleep(timeout)

    output = entry.flush()

    if not entry.is_alive():
        _pm.close(session_id)
        return {"session_id": None, "exit_code": entry.proc.returncode,
                "output": output[:4000]}

    return {"session_id": session_id, "exit_code": None,
            "output": output[:4000]}


# ── 便捷封装 ─────────────────────────────────────────────────────────

def cmd(cmd_str: str, timeout: int = 10) -> str:
    r = exec_command(cmd_str, tty=False, timeout=timeout)
    out = r["output"]
    if r["exit_code"] and r["exit_code"] != 0:
        out += f"\n[exit={r['exit_code']}]"
    print(out or "(无输出)")
    return out


def spawn(cmd_str: str, timeout: int = 5) -> int | None:
    r = exec_command(cmd_str, tty=True, timeout=timeout)
    print(r["output"][:500] or "(无输出)")
    if r["session_id"]:
        print(f"[session_id={r['session_id']}]")
    else:
        print(f"[已退出, exit={r['exit_code']}]")
    return r["session_id"]


def send(session_id: int, chars: str, timeout: int = 3) -> str:
    r = write_stdin(session_id, chars, timeout=timeout)
    out = r.get("output", "") or r.get("error", "")
    print(out[:1000] or "(无输出)")
    if r.get("exit_code") is not None and not r.get("error"):
        print(f"[已退出, exit={r['exit_code']}]")
    return out


def sessions():
    for s in _pm.list():
        print(f"  {s[0]}: {s[1][:40]:40s} {s[2]:5s}  idle={s[3]}")


def kill(pid: int):
    _pm.close(pid)
    print(f"[session {pid} 已终止]")


# ── main ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    print("Codex-style Unified Exec (后台 watcher)")
    print("=" * 50)
    print("  cmd('ls')                   # pipe")
    print("  sid = spawn('python3')      # tty + watcher")
    print("  send(sid, '1+1\\n')         # 增量输出")
    print("  send(sid, 'exit()\\n')")
    print("  sessions()")
    print("=" * 50)

    import code
    code.interact(local={
        "cmd": cmd, "spawn": spawn, "send": send,
        "sessions": sessions, "kill": kill,
        "exec_command": exec_command, "write_stdin": write_stdin,
        "pm": _pm, "subprocess": subprocess, "os": os,
    })
    _pm.close_all()
