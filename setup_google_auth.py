"""
Google Calendar 一次性 OAuth 授权脚本。

在首次使用 add_to_calendar 工具前运行此脚本，完成浏览器授权并生成 token.json。
不要在 MCP 对话过程中触发授权，否则会阻塞 stdio 通信。
"""

from __future__ import annotations

from mcp_server import authorize_google_calendar


def main() -> None:
    try:
        authorize_google_calendar()
    except FileNotFoundError as exc:
        print(f"错误: {exc}")
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        print("\n已取消授权。")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
