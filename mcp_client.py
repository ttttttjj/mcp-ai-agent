"""
MCP 客户端：通过 subprocess 启动 MCP 服务器，结合 LLM 实现交互式 AI 代理。

支持 DeepSeek API（OpenAI 兼容）或 OpenAI API 的 function calling。
"""

from __future__ import annotations

import json
import locale
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

PROJECT_DIR = Path(__file__).resolve().parent
SERVER_SCRIPT = PROJECT_DIR / "mcp_server.py"
ENV_FILE = PROJECT_DIR / ".env"
ENV_EXAMPLE_FILE = PROJECT_DIR / ".env.example"
MCP_PROTOCOL_VERSION = "2025-11-25"
MCP_IO_ENCODING = "utf-8"

_PLACEHOLDER_KEYS = {
    "your_deepseek_api_key_here",
    "your_openai_api_key_here",
    "your_openweather_api_key_here",
}


def load_project_env() -> None:
    """从项目目录加载 .env，避免工作目录不同导致读不到配置。"""
    load_dotenv(ENV_FILE)


load_project_env()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mcp_client")


def _subprocess_env() -> dict[str, str]:
    """为子进程设置 UTF-8 环境，避免 Windows 下 GBK 编码冲突。"""
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = MCP_IO_ENCODING
    env["PYTHONUTF8"] = "1"
    return env


def _decode_subprocess_output(data: bytes) -> str:
    """
    解码子进程输出字节流。

    MCP 协议通道优先 UTF-8；stderr 日志在 Windows 上可能混用本地编码，
    因此依次尝试 UTF-8、系统 locale、GBK，最后以 replace 兜底。
    """
    if not data:
        return ""

    candidates: list[str] = [MCP_IO_ENCODING]
    preferred = locale.getpreferredencoding(False)
    if preferred and preferred.lower() not in {enc.lower() for enc in candidates}:
        candidates.append(preferred)
    if "gbk" not in {enc.lower() for enc in candidates}:
        candidates.append("gbk")

    for encoding in candidates:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue

    return data.decode(MCP_IO_ENCODING, errors="replace")


# ---------------------------------------------------------------------------
# MCP stdio 传输层
# ---------------------------------------------------------------------------


class MCPStdioClient:
    """通过 stdin/stdout 与 MCP 服务器进行 JSON-RPC 通信。"""

    def __init__(self, server_command: list[str]) -> None:
        self._request_id = 0
        self._lock = threading.Lock()
        logger.info("启动 MCP 服务器进程: %s", " ".join(server_command))
        # 使用二进制管道，自行按 UTF-8 编解码，避免 Windows 默认 GBK 导致 UnicodeDecodeError
        self.process = subprocess.Popen(
            server_command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=_subprocess_env(),
            bufsize=0,
        )
        self._stderr_thread = threading.Thread(
            target=self._consume_stderr,
            daemon=True,
        )
        self._stderr_thread.start()

    def _consume_stderr(self) -> None:
        """将服务器 stderr 日志转发到客户端日志（兼容 Windows GBK 输出）。"""
        assert self.process.stderr is not None
        for raw_line in self.process.stderr:
            line = _decode_subprocess_output(raw_line).rstrip("\r\n")
            if not line:
                continue
            if "Please visit this URL to authorize" in line or "accounts.google.com" in line:
                print("\n[Google 授权] 检测到 OAuth 链接，请在浏览器中完成授权。")
                print("建议先退出客户端，运行: python setup_google_auth.py\n")
            logger.info("[server] %s", line)

    def _next_id(self) -> int:
        with self._lock:
            self._request_id += 1
            return self._request_id

    def _send(self, message: dict[str, Any]) -> None:
        """发送一条 NDJSON 消息（MCP stdio 协议）。"""
        payload = json.dumps(message, ensure_ascii=False)
        assert self.process.stdin is not None
        self.process.stdin.write(payload.encode(MCP_IO_ENCODING) + b"\n")
        self.process.stdin.flush()

    def _read_message(self) -> dict[str, Any]:
        """读取一条 NDJSON 响应，跳过 stdout 中的非 JSON 干扰行。"""
        assert self.process.stdout is not None
        while True:
            raw_line = self.process.stdout.readline()
            if not raw_line:
                raise RuntimeError("MCP 服务器已退出，无法读取响应")
            line = _decode_subprocess_output(raw_line).strip()
            if not line:
                continue
            if not line.startswith("{"):
                logger.warning("忽略非 JSON 的 stdout 输出: %s", line[:200])
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError as exc:
                logger.warning("stdout JSON 解析失败，继续读取: %s", exc)
                continue

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        """发送 JSON-RPC 请求并等待响应。"""
        request_id = self._next_id()
        message: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params

        logger.debug("MCP 请求: %s", method)
        self._send(message)
        response = self._read_message()

        if response.get("id") != request_id:
            raise RuntimeError(f"MCP 响应 ID 不匹配: {response}")

        if "error" in response:
            raise RuntimeError(f"MCP 错误 ({method}): {response['error']}")

        return response.get("result")

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        """发送 JSON-RPC 通知（无响应）。"""
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def initialize(self) -> None:
        """完成 MCP 握手：initialize + initialized。"""
        result = self.request(
            "initialize",
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "mcp-ai-agent", "version": "1.0.0"},
            },
        )
        logger.info("MCP 服务器已连接: %s", result.get("serverInfo", {}))
        self.notify("notifications/initialized")

    def list_tools(self) -> list[dict[str, Any]]:
        """获取服务器注册的工具列表。"""
        result = self.request("tools/list")
        return result.get("tools", [])

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """调用指定工具并返回文本结果。"""
        result = self.request(
            "tools/call",
            {"name": name, "arguments": arguments},
        )
        content = result.get("content", [])
        texts: list[str] = []
        for block in content:
            if block.get("type") == "text":
                texts.append(block.get("text", ""))
        return "\n".join(texts) if texts else json.dumps(result, ensure_ascii=False)

    def close(self) -> None:
        """关闭 MCP 服务器进程。"""
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        logger.info("MCP 服务器进程已关闭")


# ---------------------------------------------------------------------------
# LLM 集成
# ---------------------------------------------------------------------------


def _is_valid_api_key(value: str | None) -> bool:
    """判断 API Key 是否已填写且不是模板占位符。"""
    if not value:
        return False
    cleaned = value.strip()
    if not cleaned:
        return False
    return cleaned.lower() not in _PLACEHOLDER_KEYS


def _missing_llm_key_message() -> str:
    """生成缺少 LLM 密钥时的配置指引。"""
    lines = [
        "未找到有效的 LLM API 密钥（DEEPSEEK_API_KEY 或 OPENAI_API_KEY）。",
        "",
        f"请创建配置文件: {ENV_FILE}",
    ]
    if ENV_EXAMPLE_FILE.exists():
        lines.extend(
            [
                f"可参考模板: {ENV_EXAMPLE_FILE}",
                "",
                "PowerShell 快速创建:",
                f'  Copy-Item "{ENV_EXAMPLE_FILE}" "{ENV_FILE}"',
            ]
        )
    lines.extend(
        [
            "",
            "编辑 .env，填入真实的 API Key，例如:",
            "  DEEPSEEK_API_KEY=sk-xxxxxxxx",
            "",
            "DeepSeek: https://platform.deepseek.com/",
            "OpenAI: https://platform.openai.com/api-keys",
        ]
    )
    return "\n".join(lines)


def ensure_llm_api_key() -> None:
    """启动前检查 LLM 配置，避免 MCP 连接成功后再报错。"""
    if _is_valid_api_key(os.getenv("DEEPSEEK_API_KEY")):
        return
    if _is_valid_api_key(os.getenv("OPENAI_API_KEY")):
        return
    raise RuntimeError(_missing_llm_key_message())


def create_llm_client() -> tuple[OpenAI, str]:
    """
    创建 LLM 客户端。

    优先使用 DeepSeek API，其次使用 OpenAI API。
    """
    deepseek_key = os.getenv("DEEPSEEK_API_KEY")
    if _is_valid_api_key(deepseek_key):
        logger.info("使用 DeepSeek API")
        return (
            OpenAI(api_key=deepseek_key, base_url="https://api.deepseek.com"),
            "deepseek-chat",
        )

    openai_key = os.getenv("OPENAI_API_KEY")
    if _is_valid_api_key(openai_key):
        logger.info("使用 OpenAI API")
        return OpenAI(api_key=openai_key), "gpt-4o-mini"

    raise RuntimeError(_missing_llm_key_message())


def format_llm_error(exc: Exception) -> str:
    """将 LLM API 异常转换为用户可读的中文提示。"""
    if isinstance(exc, (APIConnectionError, APITimeoutError)):
        return (
            "无法连接 LLM API（网络超时或连接失败）。"
            "请检查网络、代理/VPN，并确认能访问 api.deepseek.com。"
        )

    if isinstance(exc, APIStatusError):
        status = exc.status_code
        if status == 402:
            return (
                "DeepSeek/OpenAI 账户余额不足（402 Payment Required）。"
                "请前往控制台充值，或在 .env 中改用有效的 OPENAI_API_KEY。"
            )
        if status == 401:
            return (
                "API 密钥无效或已过期（401 Unauthorized）。"
                "请检查 .env 中的 DEEPSEEK_API_KEY 或 OPENAI_API_KEY。"
            )
        if status == 429:
            return "请求过于频繁或配额已用尽（429 Too Many Requests），请稍后再试。"
        if status == 403:
            return "API 访问被拒绝（403 Forbidden），请检查密钥权限或账户状态。"

    message = str(exc)
    if "Insufficient Balance" in message or "402" in message:
        return (
            "DeepSeek 账户余额不足。请前往 https://platform.deepseek.com/ 充值，"
            "或在 .env 中配置 OPENAI_API_KEY 作为备用。"
        )
    if "Connection error" in message or "10060" in message or "timed out" in message.lower():
        return (
            "网络连接失败。请检查网络、防火墙或代理设置，"
            "确认能访问 api.deepseek.com 后重试。"
        )

    return f"LLM 调用失败: {message}"


def mcp_tools_to_openai_functions(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将 MCP 工具定义转换为 OpenAI function calling 格式。"""
    functions: list[dict[str, Any]] = []
    for tool in tools:
        functions.append(
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "parameters": tool.get(
                        "inputSchema",
                        {"type": "object", "properties": {}},
                    ),
                },
            }
        )
    return functions


def run_agent_loop(mcp_client: MCPStdioClient, llm: OpenAI, model: str) -> None:
    """交互式命令行循环。"""
    tools = mcp_client.list_tools()
    openai_tools = mcp_tools_to_openai_functions(tools)
    tool_names = [t["name"] for t in tools]
    logger.info("可用工具: %s", ", ".join(tool_names))

    system_prompt = (
        "你是一个智能助手，可以通过工具查询天气并将活动添加到 Google Calendar。"
        "当用户询问天气或是否适合户外活动时，使用 get_weather 工具。"
        "当用户要求安排日程或添加日历时，使用 add_to_calendar 工具，"
        "start_time 必须使用 ISO 8601 格式（例如 2026-06-15T14:00:00）。"
        "请用中文回复用户。"
    )

    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]

    print("\n=== MCP AI 代理 ===")
    print("可用工具:", ", ".join(tool_names))
    print('输入自然语言指令，输入 "quit" 或 "exit" 退出。\n')

    while True:
        try:
            user_input = input("你: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n再见！")
            break

        if not user_input:
            continue
        if user_input.lower() in {"quit", "exit"}:
            print("再见！")
            break

        messages.append({"role": "user", "content": user_input})

        try:
            response = llm.chat.completions.create(
                model=model,
                messages=messages,
                tools=openai_tools,
                tool_choice="auto",
            )
        except Exception as exc:
            logger.error("LLM 调用失败: %s", exc)
            print(f"助手: 抱歉，{format_llm_error(exc)}")
            messages.pop()
            continue

        assistant_message = response.choices[0].message
        tool_calls = assistant_message.tool_calls or []

        if tool_calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": assistant_message.content,
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": tc.function.arguments,
                            },
                        }
                        for tc in tool_calls
                    ],
                }
            )

            for tool_call in tool_calls:
                fn_name = tool_call.function.name
                try:
                    fn_args = json.loads(tool_call.function.arguments or "{}")
                except json.JSONDecodeError:
                    fn_args = {}

                logger.info("调用工具 %s(%s)", fn_name, fn_args)
                print(f"[调用工具] {fn_name}({json.dumps(fn_args, ensure_ascii=False)})")

                try:
                    tool_result = mcp_client.call_tool(fn_name, fn_args)
                except Exception as exc:
                    tool_result = json.dumps(
                        {"error": str(exc)}, ensure_ascii=False
                    )
                    logger.error("工具调用失败: %s", exc)

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.id,
                        "content": tool_result,
                    }
                )

            try:
                follow_up = llm.chat.completions.create(
                    model=model,
                    messages=messages,
                )
                final_content = follow_up.choices[0].message.content or ""
            except Exception as exc:
                logger.error("LLM 后续回复失败: %s", exc)
                final_content = f"工具已执行，但生成回复时出错: {format_llm_error(exc)}"

            messages.append({"role": "assistant", "content": final_content})
            print(f"助手: {final_content}\n")
        else:
            content = assistant_message.content or ""
            messages.append({"role": "assistant", "content": content})
            print(f"助手: {content}\n")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def ensure_calendar_auth_hint() -> None:
    """启动时提示用户完成 Google 授权（若尚未配置）。"""
    credentials = PROJECT_DIR / "credentials.json"
    token = PROJECT_DIR / "token.json"
    if credentials.exists() and not token.exists():
        print(
            "\n提示: 已发现 credentials.json，但尚未完成 Google 授权。\n"
            f"请先运行: python {PROJECT_DIR / 'setup_google_auth.py'}\n"
        )


def main() -> None:
    if not SERVER_SCRIPT.exists():
        logger.error("找不到 MCP 服务器脚本: %s", SERVER_SCRIPT)
        sys.exit(1)

    try:
        ensure_llm_api_key()
    except RuntimeError as exc:
        print(f"配置错误:\n{exc}")
        sys.exit(1)

    ensure_calendar_auth_hint()

    server_command = [sys.executable, str(SERVER_SCRIPT)]
    mcp_client = MCPStdioClient(server_command)

    try:
        mcp_client.initialize()
        llm, model = create_llm_client()
        run_agent_loop(mcp_client, llm, model)
    except RuntimeError as exc:
        print(f"错误: {exc}")
        sys.exit(1)
    except Exception as exc:
        logger.exception("客户端运行失败")
        print(f"错误: {exc}")
        sys.exit(1)
    finally:
        mcp_client.close()


if __name__ == "__main__":
    main()
