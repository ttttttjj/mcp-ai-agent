"""
MCP 服务器：提供天气查询与 Google Calendar 事件添加工具。

使用 FastMCP 框架，通过 stdio 与 MCP 客户端通信。
"""

from __future__ import annotations

import io
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path


def _configure_stdio_utf8() -> None:
    """Windows 下强制 stdio 使用 UTF-8，避免日志与子进程通信编码不一致。"""
    if sys.platform != "win32":
        return
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        buffer = getattr(stream, "buffer", None)
        if buffer is None:
            continue
        setattr(
            sys,
            stream_name,
            io.TextIOWrapper(
                buffer,
                encoding="utf-8",
                errors="replace",
                line_buffering=True,
            ),
        )


_configure_stdio_utf8()

import requests
from dotenv import load_dotenv
from gcsa.event import Event
from gcsa.google_calendar import GoogleCalendar
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

PROJECT_DIR = Path(__file__).resolve().parent
load_dotenv(PROJECT_DIR / ".env")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mcp_server")

CREDENTIALS_FILE = PROJECT_DIR / "credentials.json"
TOKEN_FILE = PROJECT_DIR / "token.json"
SCOPES = ["https://www.googleapis.com/auth/calendar"]

OPENWEATHER_API_URL = "https://api.openweathermap.org/data/2.5/weather"
OPENWEATHER_GEO_URL = "https://api.openweathermap.org/geo/1.0/direct"

# 常见中文城市名 -> OpenWeatherMap 英文查询名
CN_CITY_ALIASES: dict[str, str] = {
    "北京": "Beijing",
    "上海": "Shanghai",
    "广州": "Guangzhou",
    "深圳": "Shenzhen",
    "杭州": "Hangzhou",
    "南京": "Nanjing",
    "成都": "Chengdu",
    "重庆": "Chongqing",
    "武汉": "Wuhan",
    "西安": "Xi'an",
    "苏州": "Suzhou",
    "天津": "Tianjin",
    "青岛": "Qingdao",
    "大连": "Dalian",
    "厦门": "Xiamen",
    "长沙": "Changsha",
    "郑州": "Zhengzhou",
    "沈阳": "Shenyang",
    "哈尔滨": "Harbin",
    "昆明": "Kunming",
    "福州": "Fuzhou",
    "济南": "Jinan",
    "合肥": "Hefei",
    "南昌": "Nanchang",
    "南宁": "Nanning",
    "贵阳": "Guiyang",
    "海口": "Haikou",
    "兰州": "Lanzhou",
    "乌鲁木齐": "Urumqi",
    "拉萨": "Lhasa",
    "香港": "Hong Kong",
    "澳门": "Macau",
    "台北": "Taipei",
}

# 不适合户外活动的天气类型（OpenWeatherMap weather.main）
BAD_WEATHER_CONDITIONS = {
    "Thunderstorm",
    "Drizzle",
    "Rain",
    "Snow",
    "Squall",
    "Tornado",
}

# 风速阈值（m/s），超过视为大风
HIGH_WIND_SPEED_MS = 10.0

mcp = FastMCP("weather-calendar-agent")


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------


def _json_response(payload: dict) -> str:
    """将字典序列化为 JSON 字符串。"""
    return json.dumps(payload, ensure_ascii=False)


def _is_outdoor_suitable(
    temperature: float,
    condition: str,
    wind_speed: float,
) -> bool:
    """
    判断天气是否适合户外活动：
    - 温度在 15–30°C
    - 无雨/雪/雷暴等恶劣天气
    - 风速不超过阈值
    """
    if not (15 <= temperature <= 30):
        return False
    if condition in BAD_WEATHER_CONDITIONS:
        return False
    if wind_speed > HIGH_WIND_SPEED_MS:
        return False
    return True


def _contains_cjk(text: str) -> bool:
    """判断字符串是否包含中日韩字符。"""
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def _build_city_queries(city: str) -> list[str]:
    """
    生成 OpenWeatherMap 可识别的城市查询候选列表。

    中文城市名直接传给 /weather?q= 常会 404，需尝试英文别名或 Geocoding API。
    """
    cleaned = city.strip()
    queries: list[str] = []

    def add(query: str) -> None:
        if query and query not in queries:
            queries.append(query)

    add(cleaned)
    if _contains_cjk(cleaned):
        add(f"{cleaned},CN")
        alias = CN_CITY_ALIASES.get(cleaned)
        if alias:
            add(alias)
            add(f"{alias},CN")
    elif "," not in cleaned:
        add(f"{cleaned},CN")

    return queries


def _geocode_city(city: str, api_key: str) -> tuple[float, float, str] | None:
    """通过 Geocoding API 将城市名解析为经纬度。"""
    geo_queries = _build_city_queries(city)
    for query in geo_queries:
        logger.info("Geocoding 查询: %s", query)
        response = requests.get(
            OPENWEATHER_GEO_URL,
            params={"q": query, "limit": 1, "appid": api_key},
            timeout=15,
        )
        if response.status_code != 200:
            continue

        results = response.json()
        if not results:
            continue

        location = results[0]
        name = location.get("local_names", {}).get("zh") or location.get("name", city)
        return float(location["lat"]), float(location["lon"]), str(name)

    return None


def _parse_weather_payload(data: dict, fallback_city: str) -> dict:
    """从 OpenWeatherMap 响应中提取标准结果字段。"""
    temperature = float(data["main"]["temp"])
    humidity = int(data["main"]["humidity"])
    condition = str(data["weather"][0]["main"])
    wind_speed = float(data.get("wind", {}).get("speed", 0.0))

    return {
        "city": data.get("name", fallback_city),
        "temperature": round(temperature, 1),
        "condition": condition,
        "humidity": humidity,
        "wind_speed_ms": round(wind_speed, 1),
        "outdoor_suitable": _is_outdoor_suitable(temperature, condition, wind_speed),
    }


def _fetch_weather(city: str, api_key: str) -> dict:
    """
    查询城市天气，自动处理中文城市名。

    策略：依次尝试多种 q 参数；均失败时通过 Geocoding 获取坐标再查询。
    """
    last_error = "未知错误"

    for query in _build_city_queries(city):
        logger.info("尝试天气查询: q=%s", query)
        response = requests.get(
            OPENWEATHER_API_URL,
            params={"q": query, "appid": api_key, "units": "metric", "lang": "zh_cn"},
            timeout=15,
        )
        if response.status_code == 200:
            return _parse_weather_payload(response.json(), city)

        last_error = response.text
        logger.warning("天气查询失败 q=%s: HTTP %s %s", query, response.status_code, last_error)

    geocoded = _geocode_city(city, api_key)
    if geocoded is None:
        raise LookupError(f"无法解析城市「{city}」，OpenWeatherMap 返回: {last_error}")

    lat, lon, resolved_name = geocoded
    logger.info("Geocoding 成功: %s -> lat=%s, lon=%s", city, lat, lon)
    response = requests.get(
        OPENWEATHER_API_URL,
        params={
            "lat": lat,
            "lon": lon,
            "appid": api_key,
            "units": "metric",
            "lang": "zh_cn",
        },
        timeout=15,
    )
    response.raise_for_status()
    result = _parse_weather_payload(response.json(), resolved_name)
    result["resolved_from"] = city
    return result


def _get_google_calendar() -> GoogleCalendar:
    """
    获取已授权的 GoogleCalendar 实例。

    需事先运行 `python setup_google_auth.py` 完成 OAuth2 授权；
    凭据保存在 credentials.json 与 token.json 中。
    """
    creds = _load_google_credentials()
    return GoogleCalendar(credentials=creds)


def _load_google_credentials() -> Credentials:
    """加载或刷新 Google OAuth 凭据；未完成授权时抛出明确错误。"""
    if not CREDENTIALS_FILE.exists():
        raise FileNotFoundError(
            f"未找到 OAuth 客户端凭据文件: {CREDENTIALS_FILE}。"
            "请从 Google Cloud Console 下载 credentials.json 并放到项目目录。"
        )

    creds: Credentials | None = None
    if TOKEN_FILE.exists():
        logger.info("从 token.json 加载 Google 凭据")
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)

    if creds and creds.valid:
        return creds

    if creds and creds.expired and creds.refresh_token:
        logger.info("刷新过期的 Google 访问令牌")
        creds.refresh(Request())
        TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
        return creds

    raise RuntimeError(
        "尚未完成 Google Calendar 授权。"
        f"请在新终端运行: python {PROJECT_DIR / 'setup_google_auth.py'}"
    )


def authorize_google_calendar() -> None:
    """
    交互式完成 Google Calendar OAuth2 授权（仅需运行一次）。

    由 setup_google_auth.py 调用，不应在 MCP 工具内触发，
    以免 OAuth 流程阻塞 stdio 通信。
    """
    if not CREDENTIALS_FILE.exists():
        raise FileNotFoundError(
            f"未找到 {CREDENTIALS_FILE}。"
            "请从 Google Cloud Console 下载 OAuth 客户端 JSON 并重命名为 credentials.json。"
        )

    print("即将打开浏览器完成 Google Calendar 授权...")
    print(f"凭据文件: {CREDENTIALS_FILE}")
    print(f"授权完成后将保存: {TOKEN_FILE}\n")

    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_FILE), SCOPES)
    creds = flow.run_local_server(port=0)
    TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")

    calendar = GoogleCalendar(credentials=creds)
    print(f"授权成功！已连接 Google 账号，默认日历: {calendar.default_calendar}")
    print("现在可以运行 python mcp_client.py 并使用 add_to_calendar 工具。")


def _parse_iso_datetime(value: str) -> datetime:
    """解析 ISO 8601 时间字符串。"""
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    return datetime.fromisoformat(normalized)


def _format_network_error(exc: Exception, service: str) -> str:
    """将网络相关异常转为可读提示。"""
    message = str(exc)
    lowered = message.lower()
    if "10060" in message or "timeout" in lowered or "timed out" in lowered:
        return (
            f"无法连接 {service}（网络超时 WinError 10060）。"
            "Google Calendar 需要稳定访问 Google 服务器，请检查网络、代理或 VPN。"
        )
    if "connection" in lowered or "connect" in lowered:
        return f"无法连接 {service}，请检查网络连接后重试。"
    return message


# ---------------------------------------------------------------------------
# MCP 工具
# ---------------------------------------------------------------------------


@mcp.tool()
def get_weather(city: str) -> str:
    """
    查询指定城市的当前天气，并评估是否适合户外活动。

    Args:
        city: 城市名称，支持中文或英文。

    Returns:
        JSON 字符串，包含 temperature、condition、humidity、outdoor_suitable；
        若 API 调用失败则包含 error 字段。
    """
    api_key = os.getenv("OPENWEATHER_API_KEY")
    if not api_key:
        logger.error("未设置环境变量 OPENWEATHER_API_KEY")
        return _json_response({"error": "未设置环境变量 OPENWEATHER_API_KEY"})

    try:
        logger.info("查询城市天气: %s", city)
        result = _fetch_weather(city, api_key)
        logger.info("天气查询成功: %s", result)
        return _json_response(result)

    except LookupError as exc:
        logger.error("城市解析失败: %s", exc)
        return _json_response({"error": str(exc)})
    except requests.HTTPError as exc:
        detail = exc.response.text if exc.response is not None else str(exc)
        status_code = getattr(exc.response, "status_code", "unknown")
        logger.error("OpenWeatherMap HTTP 错误: %s", detail)
        return _json_response(
            {"error": f"天气 API 请求失败 (HTTP {status_code}): {detail}"}
        )
    except requests.RequestException as exc:
        logger.error("OpenWeatherMap 网络错误: %s", exc)
        return _json_response({"error": f"天气 API 网络错误: {exc}"})
    except (KeyError, TypeError, ValueError) as exc:
        logger.error("解析天气响应失败: %s", exc)
        return _json_response({"error": f"解析天气数据失败: {exc}"})


@mcp.tool()
def add_to_calendar(summary: str, start_time: str) -> str:
    """
    将活动添加到 Google Calendar。

    Args:
        summary: 活动标题。
        start_time: 开始时间，ISO 8601 格式，例如 "2026-06-15T14:00:00"。

    Returns:
        JSON 字符串，包含 success 字段及 event_id 或 error 信息。
    """
    try:
        start_dt = _parse_iso_datetime(start_time)
        end_dt = start_dt + timedelta(hours=1)

        logger.info("添加日历事件: %s @ %s", summary, start_dt.isoformat())
        calendar = _get_google_calendar()
        event = Event(summary, start=start_dt, end=end_dt)
        created = calendar.add_event(event)

        result = {
            "success": True,
            "message": f"已成功添加活动「{summary}」",
            "event_id": getattr(created, "id", None),
            "start_time": start_dt.isoformat(),
            "end_time": end_dt.isoformat(),
        }
        logger.info("日历事件创建成功: %s", result)
        return _json_response(result)

    except FileNotFoundError as exc:
        logger.error("Google 凭据缺失: %s", exc)
        return _json_response({"success": False, "error": str(exc)})
    except ValueError as exc:
        logger.error("时间格式错误: %s", exc)
        return _json_response(
            {"success": False, "error": f"无效的时间格式: {exc}"}
        )
    except (TimeoutError, requests.Timeout, requests.ConnectionError) as exc:
        logger.error("Google Calendar 网络错误: %s", exc)
        return _json_response(
            {"success": False, "error": _format_network_error(exc, "Google Calendar API")}
        )
    except OSError as exc:
        if getattr(exc, "winerror", None) == 10060 or "10060" in str(exc):
            logger.error("Google Calendar 连接超时: %s", exc)
            return _json_response(
                {
                    "success": False,
                    "error": _format_network_error(exc, "Google Calendar API"),
                }
            )
        logger.exception("添加日历事件失败")
        return _json_response({"success": False, "error": str(exc)})
    except Exception as exc:
        error_text = _format_network_error(exc, "Google Calendar API")
        if error_text != str(exc):
            logger.error("Google Calendar 网络错误: %s", exc)
            return _json_response({"success": False, "error": error_text})
        logger.exception("添加日历事件失败")
        return _json_response({"success": False, "error": str(exc)})


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    logger.info("启动 MCP 服务器 (stdio)")
    mcp.run()
