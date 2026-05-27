#!/usr/bin/env python3
"""Interactive terminal chat via OpenAI-compatible API."""

import requests
import json
import sys
import os

def _load_config():
    conf_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json")
    with open(conf_path) as f:
        return json.load(f)

_config = _load_config()
_llm = _config.get("llm", {})

TARGET_URL = os.environ.get("LLM_BASE_URL", _llm.get("base_url", ""))
MODEL_NAME = os.environ.get("LLM_MODEL", _llm.get("model", ""))
AUTH = os.environ.get("LLM_AUTH", _llm.get("auth", ""))

# ---- helpers ----

def sse_event(data):
    event_type = data["type"]
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event_type}\ndata: {payload}\n\n".encode()


def parse_tool_calls_xml(xml_str):
    import re
    m = re.search(r"<tool_calls>(.*)</tool_calls>", xml_str, re.DOTALL)
    if not m:
        return []
    inner = m.group(1)
    results = []
    for tc_match in re.finditer(
        r'<tool_call\s+name="([^"]+)"\s*>(.*?)</tool_call>',
        inner, re.DOTALL,
    ):
        tool_name = tc_match.group(1)
        json_str = tc_match.group(2).strip()
        try:
            args = json.loads(json_str)
        except json.JSONDecodeError:
            args = {"_raw": json_str}
        results.append((tool_name, args))
    return results


# ---- stream & collect ----

def chat_stream(messages, tools=None, tool_choice="auto"):
    payload = {
        "model": MODEL_NAME,
        "messages": messages,
        "stream": True,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice

    headers = {
        "Authorization": AUTH,
        "Content-Type": "application/json",
    }

    resp = requests.post(TARGET_URL, json=payload, headers=headers,
                         stream=True, timeout=(10, 120))
    if resp.status_code != 200:
        print(f"\n[上游错误 {resp.status_code}] {resp.text[:300]}")
        return None, None

    full_text = ""
    content_buf = []
    tool_call_acc = {}
    state = "init"  # init | text | buffered_xml | buffered_tc
    has_reasoning = False

    for line in resp.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data: "):
            continue
        data_part = line[6:]
        if data_part == "[DONE]":
            continue

        try:
            j = json.loads(data_part)
            delta = j["choices"][0]["delta"]

            r = delta.get("reasoning_content")
            c = delta.get("content")
            tc_list = delta.get("tool_calls")

            if r:
                if not has_reasoning:
                    has_reasoning = True
                    print("\n[思考]", end="", flush=True)
                print(r, end="", flush=True)

            if tc_list:
                if state in ("init", "text"):
                    state = "buffered_tc"
                for tc in tc_list:
                    idx = tc.get("index", 0)
                    if idx not in tool_call_acc:
                        tool_call_acc[idx] = {"id": "", "name": "", "arguments": ""}
                    acc = tool_call_acc[idx]
                    if tc.get("id"):
                        acc["id"] = tc["id"]
                    func = tc.get("function", {})
                    if func.get("name"):
                        acc["name"] = func["name"]
                    if func.get("arguments"):
                        acc["arguments"] += func["arguments"]

            if c:
                if state == "init":
                    if "<tool_calls>" in c:
                        state = "buffered_xml"
                        content_buf.append(c)
                    else:
                        state = "text"
                        if has_reasoning:
                            print("\n[回答]", end="", flush=True)
                        print(c, end="", flush=True)
                        full_text += c
                elif state == "text":
                    if "<tool_calls>" in c:
                        state = "buffered_xml"
                        content_buf.append(c)
                    else:
                        print(c, end="", flush=True)
                        full_text += c
                else:
                    content_buf.append(c)

        except (json.JSONDecodeError, KeyError, IndexError):
            pass

    if has_reasoning:
        print()

    # --- process collected results ---
    tool_calls_result = []

    if state == "buffered_tc":
        full_content = "".join(content_buf)
        if full_content.strip():
            full_text = full_content

        if tool_call_acc:
            sorted_tcs = [tool_call_acc[i] for i in sorted(tool_call_acc.keys())]
            for tc in sorted_tcs:
                try:
                    args = json.loads(tc["arguments"])
                except (json.JSONDecodeError, TypeError):
                    args = {"_raw": tc["arguments"]}
                tool_calls_result.append({
                    "name": tc["name"],
                    "args": args,
                    "call_id": tc.get("id"),
                })

    elif state == "buffered_xml":
        full_content = "".join(content_buf)
        tc_idx = full_content.find("<tool_calls>")
        if tc_idx >= 0:
            if tc_idx > 0:
                text_part = full_content[:tc_idx].strip()
                if text_part:
                    full_text = text_part
            xml_part = full_content[tc_idx:]
            tool_calls_result = parse_tool_calls_xml(xml_part)

    return full_text.strip(), tool_calls_result


# ---- main loop ----

def main():
    global AUTH

    if not AUTH:
        AUTH = input("Authorization header (或设置 LLM_AUTH 环境变量): ").strip()
        if not AUTH:
            print("需要 Authorization header")
            sys.exit(1)

    messages = []

    print("=" * 50)
    print(f"{MODEL_NAME} 交互终端")
    print("输入消息开始对话，输入 /quit 退出，输入 /clear 清空上下文")
    print("输入 /tools 查看当前可用工具")
    print("=" * 50)

    # default tools matching gateway
    tools = [
        {
            "type": "function",
            "function": {
                "name": "exec_command",
                "description": "执行 shell 命令并返回输出。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "cmd": {"type": "string", "description": "要执行的 shell 命令"},
                        "workdir": {"type": "string", "description": "工作目录"},
                    },
                    "required": ["cmd"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "读取文件内容。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "文件路径"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "write_file",
                "description": "写入文件。",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "文件路径"},
                        "content": {"type": "string", "description": "文件内容"},
                    },
                    "required": ["path", "content"],
                    "additionalProperties": False,
                },
            },
        },
    ]

    tool_handlers = {
        "exec_command": lambda args: _handle_exec(args),
        "read_file": lambda args: _handle_read(args),
        "write_file": lambda args: _handle_write(args),
    }

    while True:
        try:
            user_input = input("\n>>> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见！")
            break

        if not user_input:
            continue

        if user_input == "/quit":
            print("再见！")
            break
        if user_input == "/clear":
            messages.clear()
            print("[上下文已清空]")
            continue
        if user_input == "/tools":
            for t in tools:
                name = t["function"]["name"]
                desc = t["function"]["description"]
                print(f"  {name}: {desc}")
            continue

        # add user message
        messages.append({"role": "user", "content": user_input})

        while True:
            text, tool_calls = chat_stream(messages, tools)

            if text:
                print()  # newline after streaming

            if not tool_calls:
                # final answer — add to history
                if text:
                    messages.append({"role": "assistant", "content": text})
                break

            # model wants to call tools
            print(f"\n[工具调用: {len(tool_calls)} 个]")

            # build assistant message with tool_calls
            assistant_tool_calls = []
            for tc in tool_calls:
                name = tc["name"]
                args = tc["args"]
                call_id = tc.get("call_id", f"call_{name}")
                print(f"  -> {name}({json.dumps(args, ensure_ascii=False)})")
                assistant_tool_calls.append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(args, ensure_ascii=False),
                    },
                })

            # add assistant message
            assistant_msg = {"role": "assistant", "content": text or None}
            if assistant_tool_calls:
                assistant_msg["tool_calls"] = assistant_tool_calls
            messages.append(assistant_msg)

            # execute tools and add results
            for tc in tool_calls:
                name = tc["name"]
                args = tc["args"]
                call_id = tc.get("call_id", f"call_{name}")
                handler = tool_handlers.get(name)
                if handler:
                    result = handler(args)
                else:
                    result = f"[不支持的工具: {name}]"
                print(f"  <- {name}: {result[:200]}")
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": result,
                })

            # continue the loop — model may call more tools or give final answer


def _handle_exec(args):
    import subprocess
    cmd = args.get("cmd", "")
    workdir = args.get("workdir", os.getcwd())
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           timeout=30, cwd=workdir)
        output = r.stdout
        if r.stderr:
            output += "\n[stderr]\n" + r.stderr
        if r.returncode != 0:
            output += f"\n[exit code: {r.returncode}]"
        return output[:2000]
    except subprocess.TimeoutExpired:
        return "[命令超时]"
    except Exception as e:
        return f"[执行错误: {e}]"


def _handle_read(args):
    path = args.get("path", "")
    try:
        with open(path, "r") as f:
            return f.read()[:2000]
    except Exception as e:
        return f"[读取错误: {e}]"


def _handle_write(args):
    path = args.get("path", "")
    content = args.get("content", "")
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
        return f"[已写入 {len(content)} 字符到 {path}]"
    except Exception as e:
        return f"[写入错误: {e}]"


if __name__ == "__main__":
    main()
