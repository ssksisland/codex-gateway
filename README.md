# Codex Gateway

将 OpenAI Responses API 格式（Codex CLI）翻译为 Chat Completions API 格式的 Flask 代理。

## 快速开始

```bash
# 1. 编辑配置
vim config.json

# 2. 启动代理
python3 gateway

# 3. 在 Codex CLI 中配置
# codex --api-base-url http://127.0.0.1:8089/v1
```

## 配置文件

编辑 `config.json`，支持通过环境变量覆盖：

| 配置项 | 环境变量 | 说明 |
|---|---|---|
| `llm.base_url` | `LLM_BASE_URL` | API 地址 |
| `llm.model` | `LLM_MODEL` | 模型名称 |
| `proxy.host` | - | 监听地址 |
| `proxy.port` | - | 监听端口 |

环境变量优先级高于配置文件。

## 工具翻译

代理自动转发 Codex CLI 的核心工具给上游模型，包括 `exec_command`、`write_stdin`、`read_file`、`write_file` 等 PTY 相关工具。

针对 DeepSeek 等模型不自动给 `write_stdin` 的 `chars` 加 `\n` 的问题，代理会在转发前自动补齐。

## 作者说

国产主流的大模型按理都能通过配置completions api地址使用，目前亲测kimi-k2.6/qwen-3.7-max可以食用😌

