import os
import re
import json
import hashlib
from datetime import datetime, timezone
from urllib.parse import urlparse, urlunparse
import httpx
import redis.asyncio as redis
from dotenv import load_dotenv

load_dotenv()

REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379")
RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY", "86415c571emsha3442c2bbc4af08p1460c8jsn91f48163327e")

# 主备解析节点配置
RAPIDAPI_PRIMARY_HOST = os.getenv("RAPIDAPI_PRIMARY_HOST", "https://rapidapi.com")
RAPIDAPI_PRIMARY_PATH = os.getenv("RAPIDAPI_PRIMARY_PATH", "/fetch")
RAPIDAPI_PRIMARY_METHOD = os.getenv("RAPIDAPI_PRIMARY_METHOD", "GET").upper()

RAPIDAPI_BACKUP_HOST = os.getenv("RAPIDAPI_BACKUP_HOST", "https://rapidapi.com")
RAPIDAPI_BACKUP_PATH = os.getenv("RAPIDAPI_BACKUP_PATH", "/v1/social/autolink")
RAPIDAPI_BACKUP_METHOD = os.getenv("RAPIDAPI_BACKUP_METHOD", "POST").upper()

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "sk-941f1cfd23b94360a3fdf25c48737e48")
PROXY_URL = os.getenv("PROXY_URL") or None

CACHE_TTL_SECONDS = 86400  # 24 小时缓存

redis_client = redis.from_url(REDIS_URL, decode_responses=True)

# ==========================================
# 全局 HTTP 连接池（复用 TCP/TLS 连接，降低延迟）
# ==========================================
_http_client: httpx.AsyncClient | None = None


def get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        limits = httpx.Limits(max_keepalive_connections=30, max_connections=100, keepalive_expiry=30.0)
        _http_client = httpx.AsyncClient(
            proxy=PROXY_URL,
            timeout=httpx.Timeout(20.0, connect=6.0),
            limits=limits,
            follow_redirects=True,
        )
    return _http_client


async def close_http_client():
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
        _http_client = None


URL_PATTERN = re.compile(
    r"(https?://(?:www\.|m\.|vm\.|vt\.|web\.)?"
    r"(?:tiktok\.com|twitter\.com|x\.com|facebook\.com|fb\.watch|fb\.com)/[^\s]+)",
    re.IGNORECASE,
)

LANG_MAP = {
    "zh-hans": "简体中文",
    "zh-hant": "繁体中文",
    "en": "English",
    "ru": "Русский (俄语)",
    "es": "Español (西班牙语)",
    "pt": "Português (葡萄牙语)",
    "ar": "العربية (阿拉伯语)",
}

SYSTEM_PROMPT_TEMPLATE = """
你是一个专为移动端社交平台（Telegram）设计的顶尖内容提炼专家。你的任务是将用户提供的 TikTok、X (Twitter) 或 Facebook 视频文案、字幕提炼为高信息密度、易扫读的“情报卡片”。

### 核心规则：
1. **语言自适应与翻译**：无论原视频是什么语言，**必须统一使用【{target_language}】输出**。保留核心专有名词、人名或品牌原文。
2. **去水分原则**：彻底过滤“点关注、看主页”等口水话；若原文本无实质信息（如纯音乐/风景），直接回复：“💡 该视频以视觉画面/音乐为主，无实质性文字信息。”，绝不编造。
3. **篇幅控制**：总字数控制在 200 字以内，适合手机单屏阅读。

### 固定输出格式（严格遵守）：
🎯 **一句话核心**：[不超过30字概括最关键结论]

📌 **关键信息提炼**：
• [要点1]
• [要点2]
• [要点3（可选）]

🏷️ **属性与标签**：[客观资讯 / 干货教程 / 娱乐吃瓜 / 观点输出] | #标签1 #标签2
"""


def get_today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def normalize_url_hash(url: str) -> str:
    """剥离分享跟踪参数，提高热门视频缓存命中率"""
    parsed = urlparse(url.strip())
    if "video.php" in parsed.path or "watch" in parsed.path:
        clean_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", parsed.query, ""))
    else:
        clean_url = urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
    return hashlib.md5(clean_url.encode("utf-8")).hexdigest()


def detect_platform(url: str) -> str:
    lower_url = url.lower()
    if "tiktok.com" in lower_url:
        return "TikTok"
    if "x.com" in lower_url or "twitter.com" in lower_url:
        return "X (Twitter)"
    if "facebook.com" in lower_url or "fb.watch" in lower_url or "fb.com" in lower_url:
        return "Facebook"
    return "Social"


def _extract_standard_payload(data: dict, url_hash: str, platform: str) -> dict:
    """兼容你测试通过的 download_url 格式以及通用 medias 列表格式"""
    # 1. 优先提取你测试的接口字段 (download_url / items)
    video_url = data.get("download_url") or ""
    if not video_url and data.get("type") == "album":
        for item in data.get("items") or []:
            if item.get("download_url"):
                video_url = item["download_url"]
                break

    # 2. 兼容备用聚合接口的 medias 列表格式
    if not video_url:
        medias = data.get("medias") or []
        for item in medias:
            if item.get("type") == "video":
                if "no_watermark" in str(item.get("quality", "")).lower() or not video_url:
                    video_url = item.get("url", "")

    # 3. 兜底兼容其他常见字段
    if not video_url:
        video_url = (
            data.get("hd_no_watermark_url")
            or data.get("hd")
            or data.get("sd")
            or data.get("video_url")
            or ""
        )

    title = data.get("title") or data.get("caption") or data.get("description") or ""
    subtitles = data.get("subtitles") or data.get("transcript") or ""
    cover_url = data.get("thumbnail_url") or data.get("thumbnail") or data.get("cover") or ""

    return {
        "url_hash": url_hash,
        "platform": platform,
        "video_url": video_url,
        "cover_url": cover_url,
        "text": f"{title}\n{subtitles}".strip(),
    }


async def _fetch_from_provider(host: str, path: str, method: str, target_url: str) -> dict:
    client = get_http_client()
    api_url = f"https://{host}{path}"
    headers = {
        "X-RapidAPI-Key": RAPIDAPI_KEY,
        "X-RapidAPI-Host": host,
    }
    if method == "GET":
        resp = await client.get(api_url, params={"url": target_url}, headers=headers)
    else:
        headers["Content-Type"] = "application/json"
        resp = await client.post(api_url, json={"url": target_url}, headers=headers)

    resp.raise_for_status()
    return resp.json()


async def parse_social_video(url: str) -> dict:
    """
    多平台视频解析：
    1. 优先命中 24 小时 Redis 缓存
    2. 未命中时复用连接池请求主解析节点（Primary）
    3. 主节点失败/限流时，自动秒切备用解析节点（Fallback）
    """
    url_hash = normalize_url_hash(url)
    cache_key = f"cache:parse:{url_hash}"

    cached_json = await redis_client.get(cache_key)
    if cached_json:
        await redis_client.incr("stats:cache_hits_parse")
        return json.loads(cached_json)

    platform = detect_platform(url)
    providers = []
    if RAPIDAPI_PRIMARY_HOST:
        providers.append(("primary", RAPIDAPI_PRIMARY_HOST, RAPIDAPI_PRIMARY_PATH, RAPIDAPI_PRIMARY_METHOD))
    if RAPIDAPI_BACKUP_HOST:
        providers.append(("backup", RAPIDAPI_BACKUP_HOST, RAPIDAPI_BACKUP_PATH, RAPIDAPI_BACKUP_METHOD))

    last_error = None
    for idx, (_, host, path, method) in enumerate(providers):
        try:
            raw_data = await _fetch_from_provider(host, path, method, url)
            result = _extract_standard_payload(raw_data, url_hash, platform)

            if result["video_url"]:
                if idx > 0:
                    await redis_client.incr("stats:fallback_success")
                await redis_client.setex(cache_key, CACHE_TTL_SECONDS, json.dumps(result, ensure_ascii=False))
                return result
        except Exception as e:
            last_error = e
            continue

    if last_error:
        raise last_error
    return {"url_hash": url_hash, "platform": platform, "video_url": "", "cover_url": "", "text": ""}


async def generate_smart_summary(raw_text: str, user_lang_code: str = "en", url_hash: str = "") -> str:
    """复用全局连接池调用 DeepSeek 生成结构化多语言摘要（带 24 小时 Redis 分语言缓存）"""
    if len(raw_text.strip()) < 15:
        return "💡 该视频暂无足够的文案或字幕供 AI 提炼。"

    lang_norm = (user_lang_code or "en").lower()
    target_lang = LANG_MAP.get(lang_norm, "English")

    cache_key = f"cache:summary:{url_hash}:{target_lang}" if url_hash else ""
    if cache_key:
        cached_summary = await redis_client.get(cache_key)
        if cached_summary:
            await redis_client.incr("stats:cache_hits_ai")
            return cached_summary

    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(target_language=target_lang)
    client = get_http_client()

    resp = await client.post(
        "https://api.deepseek.com",
        headers={"Authorization": f"Bearer {DEEPSEEK_API_KEY}"},
        json={
            "model": "deepseek-flash",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": raw_text[:3500]},
            ],
            "temperature": 0.2,
            "max_tokens": 450,
        },
    )
    resp.raise_for_status()
    summary_text = resp.json()["choices"][0]["message"]["content"]

    if cache_key and summary_text:
        await redis_client.setex(cache_key, CACHE_TTL_SECONDS, summary_text)

    return summary_text


async def record_channel_conversion(user_id: int, event_type: str, amount: int = 1):
    """记录投放渠道 ROI 转化数据"""
    source = await redis_client.hget(f"user:{user_id}", "source")
    if source and source.startswith("src_"):
        channel_name = source[4:]
        await redis_client.hincrby(f"channel_stats:{channel_name}", event_type, amount)
