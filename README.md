# MCP AI Agent

基于 [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) 的 Python AI 代理，通过自然语言调用工具：查询天气、添加 Google Calendar 事件。

## 功能

| 工具 | 说明 |
|------|------|
| `get_weather` | 查询城市天气，评估是否适合户外活动（OpenWeatherMap） |
| `add_to_calendar` | 将活动添加到 Google Calendar（gcsa） |

## 架构

```
用户输入 → mcp_client.py (LLM + function calling)
              ↓ stdio (MCP)
         mcp_server.py (FastMCP 工具服务)
              ↓
    OpenWeatherMap / Google Calendar API
```

## 快速开始

### 1. 克隆与安装

```bash
git clone https://github.com/ttttttjj/byoa-agent.git
cd byoa-agent

python -m venv venv
# Windows
venv\Scripts\activate
# macOS / Linux
source venv/bin/activate

pip install -r requirements.txt
```

### 2. 配置环境变量

```bash
copy .env.example .env   # Windows
# cp .env.example .env   # macOS / Linux
```

编辑 `.env`，填入：

```env
OPENWEATHER_API_KEY=your_key
DEEPSEEK_API_KEY=your_key
# 可选备用
# OPENAI_API_KEY=your_key
```

### 3. Google Calendar 授权（使用日历功能时需要）

1. 在 [Google Cloud Console](https://console.cloud.google.com/) 启用 **Google Calendar API**
2. 创建 **OAuth 桌面应用** 凭据，下载 JSON 并重命名为 `credentials.json` 放到项目根目录
3. 运行一次性授权：

```bash
python setup_google_auth.py
```

成功后生成 `token.json`，之后无需重复授权。

> Google 服务需要能访问 Google 网络（部分地区需配置代理）。

### 4. 启动交互式代理

```bash
python mcp_client.py
```

示例：

```
你: 今天杭州天气怎么样，适合跑步吗？
你: 帮我创建一个"团队会议"事件，明天下午3点开始
你: quit
```

## 项目结构

```
byoa-agent/
├── mcp_server.py          # MCP 服务器（FastMCP + 工具实现）
├── mcp_client.py          # MCP 客户端（LLM 交互 + 核心 Prompt）
├── setup_google_auth.py   # Google Calendar 一次性 OAuth 授权
├── requirements.txt
└── .gitignore
```

## 核心 System Prompt

LLM 系统提示词定义在 `mcp_client.py` 的 `run_agent_loop()` 中：

```
你是一个智能助手，可以通过工具查询天气并将活动添加到 Google Calendar。
当用户询问天气或是否适合户外活动时，使用 get_weather 工具。
当用户要求安排日程或添加日历时，使用 add_to_calendar 工具，
start_time 必须使用 ISO 8601 格式（例如 2026-06-15T14:00:00）。
请用中文回复用户。
```

## 工具说明

### get_weather

- **输入**：`city`（城市名，支持中文或英文）
- **输出**：JSON，包含 `temperature`、`condition`、`humidity`、`outdoor_suitable`
- **户外适宜条件**：温度 15–30°C、无雨/雪/雷暴、风速 ≤ 10 m/s
- 中文城市名会自动映射或通过 Geocoding API 解析

### add_to_calendar

- **输入**：`summary`（活动标题）、`start_time`（ISO 8601，如 `2026-06-15T14:00:00`）
- **输出**：JSON，包含 `success` 及 `event_id` 或 `error`
- 默认事件时长 1 小时

## 环境变量

| 变量 | 必填 | 说明 |
|------|------|------|
| `OPENWEATHER_API_KEY` | 是（天气功能） | [OpenWeatherMap](https://openweathermap.org/api) |
| `DEEPSEEK_API_KEY` | 二选一 | [DeepSeek](https://platform.deepseek.com/)（优先） |
| `OPENAI_API_KEY` | 二选一 | [OpenAI](https://platform.openai.com/)（备用） |
| `HTTP_PROXY` / `HTTPS_PROXY` | 否 | 访问 Google 服务时可配置 |

## 注意事项

- **切勿提交** `.env`、`credentials.json`、`token.json` 到 Git
- Google Calendar OAuth 请通过 `setup_google_auth.py` 完成，不要在 MCP 对话中触发授权
- DeepSeek 账户需有余额；402 错误表示余额不足
- Windows 下已处理 stdio 编码（UTF-8 / GBK 兼容）

## License

MIT
