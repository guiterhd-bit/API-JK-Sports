
#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
MHD Sports - Sports API updater
Supports:
- GET / POST APIs
- ChuoiChienTV
- GaVangTV
- PLAPI Graph API + live resolver
- M3U / XMLTV
- Configurable stream headers and Referer
"""

import os
import re
import hashlib
import json
import time
import html
import logging
import ssl
import certifi
import urllib.request
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path


# ============================================================
# PATHS AND LOGGING
# ============================================================

VN_TZ = timezone(timedelta(hours=7))
ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "config.json"

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="[%(levelname)s] %(message)s"
)

log = logging.getLogger("MHD-Sports")


# ============================================================
# CONFIGURATION
# ============================================================

def load_config():
    if not CONFIG_FILE.exists():
        raise FileNotFoundError(
            f"Không tìm thấy config.json: {CONFIG_FILE}"
        )

    with open(CONFIG_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


CONFIG = load_config()
TIMEOUT = int(CONFIG.get("request_timeout_seconds", 25))
RETRIES = int(CONFIG.get("request_retries", 2))

# SSL certificate configuration
SSL_CONTEXT = ssl.create_default_context(cafile=certifi.where())

OUTPUT_FILE = ROOT / CONFIG.get("output_file", "thethao.m3u")
EPG_FILE = ROOT / CONFIG.get("epg_file", "epg.xml")

CACHE_FILE = ROOT / "referer_cache.json"

INCLUDE_GROUPS = CONFIG.get(
    "include_stream_groups",
    ["blvs", "blvs_bonglau", "blvs_nguoitho"]
)


# ============================================================
# GENERAL HELPERS
# ============================================================

def clean(value):
    if value is None:
        return ""

    if isinstance(value, (dict, list)):
        return ""

    return str(value).strip()


def safe_filename(value):
    value = clean(value).lower()
    value = re.sub(r"[^a-z0-9_-]+", "-", value)
    return value.strip("-") or "source"


def first_value(*values):
    for value in values:
        if value is not None and value != "":
            return value
    return ""


def parse_datetime(value):
    if value is None or value == "":
        return None

    try:
        # Hỗ trợ Unix timestamp dạng số hoặc chuỗi số.
        if isinstance(value, (int, float)):
            timestamp = float(value)

        elif isinstance(value, str):
            value = value.strip()

            if re.fullmatch(r"\d{9,16}", value):
                timestamp = float(value)
            else:
                timestamp = None

        else:
            timestamp = None

        if timestamp is not None:
            # Tự nhận diện giây hoặc mili giây.
            if timestamp > 9999999999:
                timestamp /= 1000

            return datetime.fromtimestamp(
                timestamp,
                tz=timezone.utc
            )

        # Xử lý chuỗi ISO 8601.
        if isinstance(value, str):
            dt = datetime.fromisoformat(
                value.replace("Z", "+00:00")
            )

            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)

            return dt

    except (ValueError, TypeError, OverflowError, OSError):
        pass

    # Các định dạng ngày giờ phổ biến.
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M"
    ):
        try:
            return datetime.strptime(
                str(value).strip(),
                fmt
            ).replace(tzinfo=timezone.utc)

        except (ValueError, TypeError):
            continue

    return None


def iso_now():
    return datetime.now(timezone.utc).isoformat()


def atomic_write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    temp = path.with_suffix(path.suffix + ".tmp")

    with open(temp, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)

    os.replace(temp, path)


def atomic_write_json(path, data):
    atomic_write(
        path,
        json.dumps(data, ensure_ascii=False, indent=2)
    )


# ============================================================
# HTTP CLIENT
# ============================================================

def retry_delay(response_headers=None, attempt=0):
    if response_headers:
        retry_after = response_headers.get("Retry-After")

        if retry_after:
            try:
                return min(int(retry_after), 30)
            except Exception:
                try:
                    date = parsedate_to_datetime(retry_after)
                    seconds = (
                        date - datetime.now(timezone.utc)
                    ).total_seconds()

                    return max(1, min(int(seconds), 30))
                except Exception:
                    pass

    return min(2 ** attempt, 15)


def request_json(
    url,
    method="GET",
    headers=None,
    params=None,
    body=None,
    timeout=None
):
    method = clean(method).upper() or "GET"

    headers = dict(headers or {})
    headers.setdefault("User-Agent", "MHD-Sports/3.0")
    headers.setdefault("Accept", "application/json")

    if params:
        query = urllib.parse.urlencode(params, doseq=True)
        separator = "&" if "?" in url else "?"
        url = url + separator + query

    data = None

    if body is not None:
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode("utf-8")
            headers.setdefault(
                "Content-Type",
                "application/json"
            )
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = body

    for attempt in range(RETRIES + 1):
        try:
            req = urllib.request.Request(
                url,
                data=data,
                headers=headers,
                method=method
            )

            with urllib.request.urlopen(
                req,
                timeout=timeout or TIMEOUT,
                context=SSL_CONTEXT
            ) as response:
                raw = response.read().decode(
                    "utf-8",
                    errors="replace"
                )

                if not raw.strip():
                    return None

                return json.loads(raw)

        except urllib.error.HTTPError as exc:
            status = exc.code

            try:
                error_body = exc.read().decode(
                    "utf-8",
                    errors="replace"
                )
            except Exception:
                error_body = ""

            retryable = status in (
                408, 425, 429, 500, 502, 503, 504
            )

            if retryable and attempt < RETRIES:
                delay = retry_delay(
                    exc.headers,
                    attempt
                )

                log.warning(
                    "HTTP %s, thử lại sau %ss: %s",
                    status,
                    delay,
                    url
                )

                time.sleep(delay)
                continue

            raise RuntimeError(
                f"HTTP {status}: {error_body[:300]}"
            )

        except (
            urllib.error.URLError,
            TimeoutError,
            ConnectionError
        ) as exc:
            if attempt < RETRIES:
                delay = retry_delay(
                    attempt=attempt
                )

                log.warning(
                    "Lỗi kết nối, thử lại sau %ss: %s",
                    delay,
                    url
                )

                time.sleep(delay)
                continue

            raise RuntimeError(str(exc))

        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"API trả về JSON không hợp lệ: {exc}"
            )

    raise RuntimeError("Không thể kết nối API")



def request_text(url, headers=None, timeout=None):
    'Tải HTML/text, dùng để lấy nonce mới từ trang Highlight.'
    request_headers = dict(headers or {})
    request_headers.setdefault("User-Agent", "MHD-Sports/3.0")

    for attempt in range(RETRIES + 1):
        try:
            req = urllib.request.Request(url, headers=request_headers, method="GET")
            with urllib.request.urlopen(
                req,
                timeout=timeout or TIMEOUT,
                context=SSL_CONTEXT
            ) as response:
                return response.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            if attempt < RETRIES:
                time.sleep(retry_delay(attempt=attempt))
                continue
            raise RuntimeError("Không tải được trang lấy nonce Highlight: {}".format(exc))

    raise RuntimeError("Không tải được trang lấy nonce Highlight")


def extract_highlight_nonce(page_html, action="dv2_highlights_football"):
    'Tìm nonce trong HTML/script của trang Highlight; ưu tiên nonce gần action.'
    if not page_html:
        return ""

    # Các dạng phổ biến: nonce: "...", nonce='...', "nonce":"..."
    patterns = [
        r"""["']nonce["']\s*[:=]\s*["']([A-Za-z0-9_-]{6,})["']""",
        r"""\bnonce\s*[:=]\s*["']([A-Za-z0-9_-]{6,})["']""",
        r"""["']_ajax_nonce["']\s*[:=]\s*["']([A-Za-z0-9_-]{6,})["']""",
        r"""data-nonce=["']([A-Za-z0-9_-]{6,})["']""",
        r"""_ajax_nonce\s*[:=]\s*["']?([A-Za-z0-9_-]{6,})"""
    ]

    # Thường nonce và action nằm cùng một đoạn cấu hình JS.
    action_pos = page_html.find(action)
    if action_pos >= 0:
        window = page_html[max(0, action_pos - 2500):action_pos + 5000]
        for pattern in patterns:
            match = re.search(pattern, window, re.I)
            if match:
                return match.group(1)

    for pattern in patterns:
        match = re.search(pattern, page_html, re.I)
        if match:
            return match.group(1)

    return ""


def fetch_luongson_highlights(settings):
    'Lấy danh mục Highlight độc lập, phân trang bằng page/size.'
    headers = dict(settings.get("headers") or {})
    page_url = settings.get("page_url", "https://luongson8.org/highlights/")
    nonce = clean(settings.get("nonce"))

    # Không đóng đinh nonce lấy từ DevTools vì WordPress có thể thay nonce.
    if page_url:
        page_html = request_text(page_url, {
            "User-Agent": headers.get("User-Agent", "Mozilla/5.0"),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        })
        nonce = extract_highlight_nonce(page_html, settings.get("action", "dv2_highlights_football")) or nonce

    if not nonce:
        raise RuntimeError("Không tìm thấy nonce của API Highlight trong trang /highlights/")

    ajax_url = settings.get("ajax_url", "https://luongson8.org/wp-admin/admin-ajax.php")
    action = settings.get("action", "dv2_highlights_football")
    page_key = settings.get("page_param", "page")
    size_key = settings.get("size_param", "size")
    size = int(settings.get("page_size", 20))
    max_pages = int(settings.get("max_pages", 60))
    all_items, seen = [], set()
    total_pages = max_pages

    for page in range(1, max_pages + 1):
        form = {
            "action": action,
            "nonce": nonce,
            page_key: page,
            size_key: size
        }
        payload = request_json(
            ajax_url,
            method="POST",
            headers=headers,
            body=urllib.parse.urlencode(form)
        )

        if not isinstance(payload, dict) or payload.get("code") not in (1000, "1000", None):
            raise RuntimeError("API Highlight trả response không hợp lệ ở trang {}: {}".format(page, str(payload)[:240]))

        result = payload.get("result") or {}
        chunk = result.get("data") if isinstance(result, dict) else None
        if not isinstance(chunk, list):
            raise RuntimeError("Không tìm thấy result.data trong response Highlight trang {}".format(page))

        try:
            total_pages = min(max_pages, int(result.get("totalPages") or total_pages))
        except (TypeError, ValueError):
            pass

        for item in chunk:
            if not isinstance(item, dict):
                continue
            item_id = clean(item.get("id")) or clean(item.get("urlM3u8")) or clean(item.get("url"))
            if item_id and item_id in seen:
                continue
            if item_id:
                seen.add(item_id)
            all_items.append(item)

        log.info("Highlight: trang %s/%s, nhận %s mục", page, total_pages, len(chunk))
        if page >= total_pages or not chunk:
            break

    return all_items


def generate_highlight_m3u(items):
    'Xuất playlist Highlight riêng; tuyệt đối không gộp vào thethao.m3u/EPG.'
    lines = ["#EXTM3U"]
    seen_urls = set()

    def attr(value):
        return clean(value).replace('"', "'").replace("\r", " ").replace("\n", " ")

    for item in items:
        url = clean(first_value(item.get("urlM3u8"), item.get("url")))
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        title = clean(first_value(item.get("title"), "{} vs {}".format(
            clean(item.get("homeName")), clean(item.get("awayName"))
        ))) or "Highlight"
        home = clean(item.get("homeName"))
        away = clean(item.get("awayName"))
        league = clean(item.get("competitionName"))
        thumbnail = clean(item.get("thumbnail"))
        home_logo = clean(item.get("homeLogo"))
        away_logo = clean(item.get("awayLogo"))
        league_logo = clean(item.get("competitionLogo"))
        match_time = ""
        epoch = item.get("matchTimeEpoch")
        try:
            timestamp = float(epoch)
            if timestamp > 9999999999:
                timestamp /= 1000
            match_time = datetime.fromtimestamp(timestamp, tz=timezone.utc).astimezone(VN_TZ).strftime("%Y%m%d%H%M%S +0700")
        except (TypeError, ValueError, OverflowError, OSError):
            pass

        attrs = [
            'tvg-id="{}"'.format(attr(item.get("id"))),
            'tvg-name="{}"'.format(attr(title)),
            'tvg-logo="{}"'.format(attr(thumbnail)),
            'group-title="Highlight"',
            'x-category="highlight"',
            'x-match-id="{}"'.format(attr(item.get("matchId"))),
            'x-home-name="{}"'.format(attr(home)),
            'x-away-name="{}"'.format(attr(away)),
            'x-home-logo="{}"'.format(attr(home_logo)),
            'x-away-logo="{}"'.format(attr(away_logo)),
            'x-league="{}"'.format(attr(league)),
            'x-league-logo="{}"'.format(attr(league_logo))
        ]
        if match_time:
            attrs.append('x-match-time="{}"'.format(match_time))

        lines.append('#EXTINF:-1 {} ,{}'.format(" ".join(attrs), title))
        lines.append(url)

    return "\n".join(lines) + "\n"


# ============================================================
# DATA EXTRACTION
# ============================================================

def unwrap_data(payload):
    """Bóc danh sách từ các kiểu wrapper JSON phổ biến của nhà đài."""
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []

    list_keys = (
        "matches", "items", "results", "records", "list", "rows",
        "videos", "fixtures", "rooms", "liveRooms", "live_rooms",
        "dataList", "videoList", "matchList", "roomList", "response"
    )
    for key in list_keys:
        value = payload.get(key)
        if isinstance(value, list):
            return value

    for wrapper in ("data", "result", "response", "payload"):
        value = payload.get(wrapper)
        if isinstance(value, list):
            return value
        if isinstance(value, dict):
            for key in list_keys:
                nested = value.get(key)
                if isinstance(nested, list):
                    return nested
            # Các API kiểu GVAPI trả data dưới dạng object map theo slug/id.
            if value and all(isinstance(v, dict) for v in value.values()):
                return list(value.values())
    return []


def get_nested(obj, *keys):
    current = obj

    for key in keys:
        if not isinstance(current, dict):
            return None

        current = current.get(key)

    return current


# ============================================================
# STREAM NORMALIZATION
# ============================================================

def normalize_stream(stream, default_referer=""):
    if isinstance(stream, str):
        url = stream
        label = "Live"
        headers = {}

    elif isinstance(stream, dict):
        url = first_value(
            stream.get("url"),
            stream.get("link"),
            stream.get("src"),
            stream.get("source"),
            stream.get("play_url"),
            stream.get("playUrl")
        )

        label = first_value(
            stream.get("label"),
            stream.get("name"),
            stream.get("quality"),
            stream.get("title"),
            "Live"
        )

        headers = stream.get("headers") or {}

    else:
        return None

    url = clean(url)

    if not url.startswith(("http://", "https://")):
        return None

    headers = dict(headers)

    if default_referer and not any(
        k.lower() == "referer" for k in headers
    ):
        headers["Referer"] = default_referer

    return {
        "url": url,
        "label": clean(label),
        "headers": headers
    }


def extract_streams(item, default_referer=""):
    streams = []

    possible_keys = [
        "streams",
        "streamUrls",
        "stream_urls",
        "sources",
        "links",
        "urls"
    ]

    for key in possible_keys:
        value = item.get(key)

        if isinstance(value, list):
            for stream in value:
                normalized = normalize_stream(
                    stream,
                    default_referer
                )

                if normalized:
                    streams.append(normalized)

        elif isinstance(value, dict):
            for label, url in value.items():
                normalized = normalize_stream(
                    {
                        "label": label,
                        "url": url
                    },
                    default_referer
                )

                if normalized:
                    streams.append(normalized)

    for key in ("source_live", "source", "url", "link"):
        value = item.get(key)

        if isinstance(value, str):
            normalized = normalize_stream(
                value,
                default_referer
            )

            if normalized:
                streams.append(normalized)

    result = []
    seen = set()

    for stream in streams:
        if stream["url"] not in seen:
            seen.add(stream["url"])
            result.append(stream)

    return result


# ============================================================
# GENERIC MATCH PARSER
# ============================================================

def parse_generic_match(item, api):
    if not isinstance(item, dict):
        return None

    home = first_value(
        get_nested(item, "teams", "home", "name"),
        get_nested(item, "homeTeam", "name"),
        item.get("home_team"),
        item.get("homeTeamName"),
        item.get("home_name"),
        item.get("team_1"),
        item.get("home"),
        item.get("title"),
        item.get("matchName"),
        item.get("name"),
        "Đội nhà"
    )

    away = first_value(
        get_nested(item, "teams", "away", "name"),
        get_nested(item, "awayTeam", "name"),
        item.get("away_team"),
        item.get("awayTeamName"),
        item.get("team_2"),
        item.get("away"),
        "Đội khách"
    )

    home_logo = first_value(
        get_nested(item, "teams", "home", "logo"),
        get_nested(item, "homeTeam", "logo"),
        item.get("team_1_logo"),
        item.get("home_logo")
    )

    away_logo = first_value(
        get_nested(item, "teams", "away", "logo"),
        get_nested(item, "awayTeam", "logo"),
        item.get("team_2_logo"),
        item.get("away_logo")
    )

    league = first_value(
        get_nested(item, "league", "name"),
        get_nested(item, "league", "title"),
        item.get("competition"),
        item.get("league_name"),
        item.get("league"),
        item.get("tournament"),
        "Thể thao"
    )

    if isinstance(league, dict):
        league = first_value(
            league.get("name"),
            league.get("title"),
            "Thể thao"
        )

    match_time = first_value(
        item.get("matchTime"),
        item.get("match_time"),
        item.get("start_date"),
        item.get("startTime"),
        item.get("start_at"),
        item.get("time_start"),
        item.get("timestamp"),
        item.get("date"),
        item.get("time")
    )

    streams = extract_streams(
        item,
        api.get("default_stream_referer", "")
    )

    blvs = []

    if streams:
        blvs.append({
            "name": api.get("display_name", api["name"]),
            "streams": streams
        })

    return {
        "externalId": clean(
            first_value(
                item.get("id"),
                item.get("match_id"),
                item.get("externalId")
            )
        ),
        "matchTime": clean(match_time),
        "status": clean(
            first_value(
                item.get("status"),
                "live" if item.get("is_live") else ""
            )
        ),
        "teams": {
            "home": {
                "name": clean(home),
                "logo": clean(home_logo)
            },
            "away": {
                "name": clean(away),
                "logo": clean(away_logo)
            }
        },
        "league": {
            "name": clean(league),
            "logo": clean(
                first_value(
                    get_nested(item, "league", "logo"),
                    item.get("league_logo")
                )
            )
        },
        "blvs": blvs
    }


# ============================================================
# GA VANG TV PARSER
# ============================================================

def fetch_colatv(api):
    params = dict(api.get("params") or {})
    if api.get("cache_bust_param"):
        params[clean(api.get("cache_bust_param"))] = str(int(time.time() * 1000))

    payload = request_json(
        api["url"],
        headers=api.get("headers", {}),
        params=params
    )

    # API có thể trả danh sách trực tiếp hoặc bọc trong data
    if isinstance(payload, list):
        items = payload
    else:
        items = unwrap_data(payload)

    results = []

    for item in items:
        if not isinstance(item, dict):
            continue

        streams = []
        seen = set()

        def add_stream(value, name="ColaTV"):
            if isinstance(value, dict):
                value = (
                    value.get("url")
                    or value.get("link")
                    or value.get("src")
                    or value.get("playStreamAddress2")
                    or value.get("playStreamAddress")
                )

            if isinstance(value, list):
                for entry in value:
                    add_stream(entry, name)
                return

            if not isinstance(value, str):
                return

            url = value.strip()

            if not url.startswith(("http://", "https://")):
                return

            if url in seen:
                return

            seen.add(url)

            stream = normalize_stream(url)
            if stream:
                if isinstance(stream, dict):
                    stream.setdefault("name", name)
                streams.append(stream)

        # 1. Luồng phát chính
        add_stream(item.get("videoUrl"), "ColaTV")

        # 2. Luồng từ danh sách BLV
        anchors = item.get("anchorAppointmentVoList") or []

        for anchor in anchors:
            if not isinstance(anchor, dict):
                continue

            anchor_name = (
                anchor.get("nickName")
                or anchor.get("houseName")
                or "ColaTV"
            )

            # Ưu tiên M3U8, sau đó đến FLV
            add_stream(
                anchor.get("playStreamAddress2"),
                anchor_name
            )

            add_stream(
                anchor.get("servers"),
                anchor_name
            )

            add_stream(
                anchor.get("playStreamAddress"),
                anchor_name
            )

        # Không có link phát hợp lệ thì bỏ trận
        if not streams:
            continue

        # Ưu tiên M3U8 trước FLV
        streams.sort(
            key=lambda s: (
                0 if ".m3u8" in (
                    s.get("url", "") if isinstance(s, dict) else str(s)
                ).lower() else 1
            )
        )

        match_id = (
            item.get("matchId")
            or item.get("match_id")
            or item.get("id")
        )

        results.append({
            "externalId": str(match_id or ""),
            "matchTime": (
                item.get("matchTime")
                or item.get("match_time")
            ),
            "status": (
                item.get("match_status")
                or item.get("matchStatus")
                or "unknown"
            ),
            "teams": {
                "home": {
                    "name": item.get("homeTeamName", ""),
                    "logo": item.get("homeTeamLogo", ""),
                },
                "away": {
                    "name": item.get("awayTeamName", ""),
                    "logo": item.get("awayTeamLogo", ""),
                },
            },
            "league": {
                "name": item.get("competitionName", ""),
                "logo": item.get("competitionLogo", ""),
            },
            "blvs": [{
                "name": "ColaTV",
                "streams": streams,
            }],
        })

    print(
        f"[ColaTV] Lấy được {len(results)} trận có luồng phát"
    )

    return results

def parse_colatv_detail(payload, api=None):
    api = api or {}

    if not isinstance(payload, dict):
        return {}, []

    # Bóc các lớp bọc thường gặp trong phản hồi API.
    data = payload.get("data")
    if isinstance(data, dict):
        payload = data

    match = payload.get("match")
    if not isinstance(match, dict):
        match = payload

    raw = match.get("raw_data")
    if not isinstance(raw, dict):
        raw = {}

    streams = []

    def add_stream(value, label="Live"):
        """Nhận URL, object URL hoặc danh sách URL."""
        if isinstance(value, str):
            stream = normalize_stream({
                "url": value,
                "label": label
            })

            if stream:
                streams.append(stream)

        elif isinstance(value, dict):
            stream = normalize_stream(value)

            if stream:
                streams.append(stream)
            else:
                for key in (
                    "url", "link", "src", "source",
                    "playStreamAddress", "playStreamAddress2",
                    "videoUrl"
                ):
                    if value.get(key):
                        add_stream(value[key], key)

        elif isinstance(value, list):
            for index, item in enumerate(value, start=1):
                add_stream(item, f"HD{index}")

    # URL trực tiếp.
    for obj in (payload, match, raw):
        for key in (
            "videoUrl",
            "video_url",
            "playStreamAddress2",
            "playStreamAddress"
        ):
            if obj.get(key):
                add_stream(obj[key], key)

    # Danh sách máy chủ / người phát.
    for obj in (payload, match, raw):
        for key in (
            "anchorAppointmentVoList",
            "servers",
            "streams",
            "streamUrls"
        ):
            value = obj.get(key)

            if isinstance(value, list):
                for anchor in value:
                    if isinstance(anchor, dict):
                        for field in (
                            "streamUrls",
                            "videoUrl",
                            "playStreamAddress2",
                            "servers",
                            "playStreamAddress",
                            "url",
                            "link",
                            "src"
                        ):
                            if anchor.get(field):
                                add_stream(
                                    anchor[field],
                                    first_value(
                                        anchor.get("nickName"),
                                        anchor.get("name"),
                                        field
                                    )
                                )
                    else:
                        add_stream(anchor, key)

            elif isinstance(value, dict):
                add_stream(value, key)

    # Bỏ URL trùng.
    unique = []
    seen = set()

    for stream in streams:
        url = stream["url"]

        if url not in seen:
            seen.add(url)
            unique.append(stream)

    # Ưu tiên M3U8, FLV là phương án dự phòng.
    unique.sort(
        key=lambda stream: (
            0 if ".m3u8" in stream["url"].lower()
            else 1 if ".flv" in stream["url"].lower()
            else 2
        )
    )

    return match, unique

def parse_gavang_match(item, api):
    if not isinstance(item, dict):
        return None

    home = first_value(
        get_nested(item, "homeTeam", "name"),
        item.get("homeTeam"),
        item.get("home_team"),
        "Đội nhà"
    )

    away = first_value(
        get_nested(item, "awayTeam", "name"),
        item.get("awayTeam"),
        item.get("away_team"),
        "Đội khách"
    )

    streams = []

    appointments = item.get(
        "anchorAppointmentVoList",
        []
    )

    if isinstance(appointments, list):
        for appointment in appointments:
            if not isinstance(appointment, dict):
                continue

            urls = appointment.get("streamUrls", [])

            if isinstance(urls, list):
                for stream in urls:
                    normalized = normalize_stream(
                        stream,
                        api.get("default_stream_referer", "")
                    )

                    if normalized:
                        streams.append(normalized)

    if not streams:
        streams = extract_streams(
            item,
            api.get("default_stream_referer", "")
        )

    league = first_value(
        get_nested(item, "competition", "name"),
        item.get("competition"),
        item.get("league"),
        "Thể thao"
    )

    if isinstance(league, dict):
        league = first_value(
            league.get("name"),
            league.get("title"),
            "Thể thao"
        )

    return {
        "externalId": clean(item.get("id")),
        "matchTime": first_value(
            item.get("startTime"),
            item.get("matchTime"),
            item.get("match_time"),
            item.get("start_date"),
            item.get("start_at"),
            item.get("matchDate"),
            item.get("match_date"),
            item.get("date"),
            item.get("timestamp"),
            item.get("time")
        ),
        "status": clean(item.get("status")),
        "teams": {
            "home": {
                "name": clean(home),
                "logo": clean(
                    get_nested(item, "homeTeam", "logo")
                )
            },
            "away": {
                "name": clean(away),
                "logo": clean(
                    get_nested(item, "awayTeam", "logo")
                )
            }
        },
        "league": {
            "name": clean(league),
            "logo": ""
        },
        "blvs": [{
            "name": api.get("display_name", "Gà Vàng TV"),
            "streams": streams
        }] if streams else []
    }


# ============================================================
# PLAPI
# ============================================================


# ============================================================
# CHOANGTV
# ============================================================

def choangtv_truthy(value):
    return value is True or str(value).strip().lower() in ("1", "true", "yes")


def fetch_choangtv(api):
    """Lấy lịch trong ngày; chỉ truy vấn detail cho trận có tín hiệu live.

    Chỉ dùng liveUrl do API trả về. Không thu thập landing video, chat ghim
    hoặc các liên kết phụ trong payload.
    """
    params = {
        clean(api.get("date_param") or "date"):
            datetime.now(VN_TZ).strftime("%Y-%m-%d")
    }

    payload = request_json(
        api["url"],
        method=api.get("method", "GET"),
        headers=api.get("headers", {}),
        params=params
    )

    if not isinstance(payload, dict) or payload.get("code") != 200:
        raise RuntimeError("ChoangTV getList trả phản hồi không hợp lệ")

    items = payload.get("data")
    if not isinstance(items, list):
        raise RuntimeError("ChoangTV getList không có data[]")

    detail_url = clean(api.get("detail_url"))
    if not detail_url:
        raise RuntimeError("Thiếu detail_url trong cấu hình ChoangTV")

    results = []
    detail_errors = 0
    detail_attempts = 0

    for item in items:
        if not isinstance(item, dict):
            continue

        # Trận đã kết thúc không cần đưa vào playlist phát trực tiếp.
        if choangtv_truthy(item.get("end")):
            continue

        # API getList có live=true dù ongoing=false; đây vẫn là tín hiệu
        # để kiểm tra liveUrl từ getDetail.
        if not (
            choangtv_truthy(item.get("live"))
            or choangtv_truthy(item.get("ongoing"))
        ):
            continue

        match_id = item.get("id")
        if match_id is None:
            continue

        detail_attempts += 1
        detail_params = {
            clean(api.get("detail_id_param") or "matchId"): str(match_id)
        }

        try:
            detail_payload = request_json(
                detail_url,
                method="GET",
                headers=api.get("headers", {}),
                params=detail_params
            )

            if not isinstance(detail_payload, dict) or detail_payload.get("code") != 200:
                raise RuntimeError("getDetail trả code không hợp lệ")

            detail = detail_payload.get("data")
            if not isinstance(detail, dict):
                raise RuntimeError("getDetail không có data object")

            merged = dict(item)
            merged.update(detail)
            live_url = clean(merged.get("liveUrl"))
            if live_url.startswith(("http://", "https://")):
                results.append(merged)

        except Exception as exc:
            detail_errors += 1
            log.warning(
                "ChoangTV: không lấy được chi tiết trận %s: %s",
                match_id,
                exc
            )

    # Nếu có trận live nhưng tất cả truy vấn detail đều lỗi, báo nguồn lỗi
    # để cơ chế stale giữ playlist cũ thay vì xóa nhầm các luồng.
    if detail_attempts and not results:
        raise RuntimeError(
            "ChoangTV: không nhận được liveUrl hợp lệ từ các trận có tín hiệu live "
            f"({detail_attempts} chi tiết, {detail_errors} lỗi)"
        )

    log.info(
        "ChoangTV: %s trận lịch, %s trận live được kiểm tra, %s bản ghi chi tiết",
        len(items),
        detail_attempts,
        len(results)
    )
    return results


def parse_choangtv_match(item, api):
    if not isinstance(item, dict):
        return None

    if choangtv_truthy(item.get("end")):
        return None

    live_url = clean(item.get("liveUrl"))
    if not live_url.startswith(("http://", "https://")):
        return None

    match_id = clean(item.get("id"))
    if not match_id:
        return None

    stream = normalize_stream(
        {"url": live_url, "label": "Live"}
    )
    if not stream:
        return None

    home = clean(item.get("name1")) or "Đội nhà"
    away = clean(item.get("name2")) or "Đội khách"
    caster = clean(item.get("caster")) or api.get("display_name", "ChoangTV")

    if choangtv_truthy(item.get("end")):
        status = "ended"
    elif choangtv_truthy(item.get("ongoing")) or choangtv_truthy(item.get("live")):
        status = "live"
    else:
        status = "scheduled"

    score1 = item.get("score1")
    score2 = item.get("score2")
    score = ""
    if score1 is not None and score2 is not None:
        score = f"{score1}-{score2}"

    return {
        # Prefix provider để tránh trùng tvg-id với ID số của nguồn khác.
        "externalId": f"choangtv-{match_id}",
        "matchTime": clean(item.get("time")),
        "status": status,
        "sport": (
            "BILLIARDS"
            if "billiard" in unicodedata.normalize(
                "NFKD", clean(item.get("category"))
            ).lower()
            else clean(item.get("category"))
        ),
        "score": score,
        "teams": {
            "home": {
                "name": home,
                "logo": clean(item.get("logo1"))
            },
            "away": {
                "name": away,
                "logo": clean(item.get("logo2"))
            }
        },
        "league": {
            "name": clean(item.get("league")) or "ChoangTV",
            "logo": ""
        },
        "blvs": [{
            "name": caster,
            "streams": [stream]
        }]
    }


def plapi_get_live(api, match_id):
    endpoint = api.get(
        "match_live_url",
        api.get(
            "live_endpoint",
            "https://api.plapi202624081158.com/match/{id}/live"
        )
    )

    url = endpoint.replace(
        "{id}",
        urllib.parse.quote(clean(match_id), safe="")
    )

    try:
        payload = request_json(
            url,
            method=api.get("live_method", "GET"),
            headers=api.get("headers", {})
        )

        if isinstance(payload, dict) and "data" in payload:
            payload = payload["data"]

        if isinstance(payload, list):
            payload = payload[0] if payload else {}

        if not isinstance(payload, dict):
            return []

        priority = api.get(
            "stream_priority",
            ["hd_1", "hd_2", "sd_1", "sd_2", "source"]
        )

        labels = {
            "hd_1": "HD1",
            "hd_2": "HD2",
            "sd_1": "SD1",
            "sd_2": "SD2",
            "source": "Live"
        }

        streams = []
        seen = set()

        for key in priority:
            value = payload.get(key)

            if isinstance(value, dict):
                value = first_value(
                    value.get("url"),
                    value.get("source"),
                    value.get("link")
                )

            elif isinstance(value, list):
                value = next(
                    (
                        first_value(
                            x.get("url"),
                            x.get("source"),
                            x.get("link")
                        )
                        for x in value
                        if isinstance(x, dict)
                    ),
                    None
                )

            if not isinstance(value, str):
                continue

            value = value.strip()

            if not value.startswith(("http://", "https://")):
                continue

            if value in seen:
                continue

            stream = normalize_stream(
                {
                    "url": value,
                    "label": labels.get(key, key.upper())
                },
                api.get("default_stream_referer", "")
            )

            if stream:
                streams.append(stream)
                seen.add(value)

        return streams

    except Exception as exc:
        log.warning(
            "PLAPI live resolver lỗi cho trận %s: %s",
            match_id,
            exc
        )
        return []

def plapi_is_finished(item):
    if not isinstance(item, dict):
        return False

    # Chỉ chấp nhận cờ kết thúc rõ ràng.
    for key in ("is_finished", "finished", "is_ended", "ended"):
        value = item.get(key)

        if value is True:
            return True

        if str(value).strip().lower() in (
            "1", "true", "yes"
        ):
            return True

    # Chỉ nhận diện những trạng thái kết thúc tường minh.
    for key in ("status", "match_status", "state"):
        value = str(item.get(key, "")).strip().lower()

        if value in (
            "finished",
            "ended",
            "completed",
            "complete",
            "full_time",
            "full-time",
            "ft"
        ):
            return True

    return False

def parse_plapi_match(item, api):
    if not isinstance(item, dict):
        return None

    if plapi_is_finished(item):
        return None

    match_id = clean(item.get("id"))

    home = first_value(
        item.get("team_1"),
        "Đội nhà"
    )

    away = first_value(
        item.get("team_2"),
        "Đội khách"
    )

    league = first_value(
        item.get("league"),
        "Thể thao"
    )

    league_raw = item.get("league")
    league_sport = ""
    if isinstance(league_raw, dict):
        league_sport = first_value(
            league_raw.get("sport"),
            league_raw.get("sport_type"),
            league_raw.get("sportType"),
            get_nested(league_raw, "sport", "name"),
            get_nested(league_raw, "sport", "title"),
        )
        league = first_value(
            league_raw.get("name"),
            league_raw.get("title"),
            "Thể thao"
        )

    # PLAPI có thể trả môn thi đấu ở nhiều dạng/khóa khác nhau.
    # Lưu cả dữ liệu phân loại để tránh mặc định mọi trận thiếu metadata là bóng đá.
    sport_raw = first_value(
        item.get("sport"), item.get("sport_type"), item.get("sportType"),
        item.get("sport_name"), item.get("sportName"),
        item.get("sport_category"), item.get("sportCategory"),
        item.get("category_name"), item.get("categoryName"),
        item.get("game_type"), item.get("gameType"),
        item.get("type"), league_sport,
        get_nested(item, "sport", "name"),
        get_nested(item, "sport", "title"),
        get_nested(item, "sport", "label"),
        get_nested(item, "category", "name"),
        get_nested(item, "category", "title"),
    )

    live_value = item.get("is_live")

    is_live = (
        live_value is True
        or str(live_value).strip().lower() in ("1", "true", "yes")
    )

    streams = []

    # source_live là URL do API cung cấp.
    source_live = item.get("source_live")

    if source_live:
        stream = normalize_stream(
            {
                "url": source_live,
                "label": "Live"
            },
            api.get("default_stream_referer", "")
        )

        if stream:
            streams.append(stream)

    # Chỉ gọi resolver đối với trận đang live.
    if is_live and match_id:
        resolved = plapi_get_live(api, match_id)

        # Đưa link resolver lên trước nếu có.
        if resolved:
            streams = resolved + streams

    unique = []
    seen = set()

    for stream in streams:
        if stream["url"] not in seen:
            seen.add(stream["url"])
            unique.append(stream)

    # Không dùng stream_key để tạo URL.
    return {
        "externalId": match_id,
        "matchTime": clean(item.get("start_date")),
        "status": "live" if is_live else "",
        # Sentinel giúp match_sport không tự gán FOOTBALL khi PLAPI thiếu môn.
        "sport": clean(sport_raw) or "__UNCLASSIFIED__",
        "teams": {
            "home": {
                "name": clean(home),
                "logo": clean(item.get("team_1_logo"))
            },
            "away": {
                "name": clean(away),
                "logo": clean(item.get("team_2_logo"))
            }
        },
        "league": {
            "name": clean(league),
            "logo": ""
        },
        "blvs": [{
            "name": api.get("display_name", "PLAPI"),
            "streams": unique
        }] if unique else []
    }


def fetch_plapi(api):
    url = api["url"]
    headers = api.get("headers", {})
    body_template = api.get("body", {})
    pagination = api.get("pagination", {})

    page_key = pagination.get(
        "page_param",
        pagination.get("page_key", "page")
    )
    limit_key = pagination.get(
        "limit_param",
        pagination.get("limit_key", "limit")
    )

    start_page = int(pagination.get("start_page", 1))
    page_limit = int(
        pagination.get(
            "limit",
            pagination.get(
                "page_limit",
                body_template.get(limit_key, 100)
            )
        )
    )
    max_pages = int(pagination.get("max_pages", 100))

    pagination_enabled = pagination.get("enabled", True)

    all_items = []
    seen_ids = set()

    pages_to_fetch = max_pages if pagination_enabled else 1

    for page in range(start_page, start_page + pages_to_fetch):
        body = dict(body_template)
        body[page_key] = page
        body[limit_key] = page_limit

        payload = request_json(
            url,
            method=api.get("method", "POST"),
            headers=headers,
            body=body
        )

        items = unwrap_data(payload)

        if not items:
            log.info("PLAPI: hết dữ liệu tại trang %s", page)
            break

        added = 0

        for item in items:
            if not isinstance(item, dict):
                continue

            item_id = clean(item.get("id"))

            if item_id and item_id in seen_ids:
                continue

            if item_id:
                seen_ids.add(item_id)

            all_items.append(item)
            added += 1

        log.info(
            "PLAPI: trang %s nhận %s bản ghi, tổng %s",
            page,
            added,
            len(all_items)
        )

        if len(items) < page_limit:
            break

        if added == 0:
            break

    live_count = sum(
        1 for item in all_items
        if str(item.get("is_live", "")).strip().lower()
        in ("true", "1", "yes")
    )

    log.info(
        "PLAPI: tổng %s bản ghi, trong đó %s trận đang live",
        len(all_items),
        live_count
    )

    return all_items

# ============================================================
# API FETCH AND PARSING
# ============================================================

# ============================================================
# SPORT DETECTION (x-sport) - cùng quy tắc với app MHD Sports
# ============================================================

import unicodedata

_SPORT_BASKETBALL = re.compile(
    r"\b(nba|wnba|g league|nba2k|ncaab|ncaa basketball|vba|fiba|nbl|cba|kbl|pba|bsn|acb|liga acb|bcl|eurocup|"
    r"eurobasket|euroleague|basketball|basket|bong ro|b ?league|lega basket|vtb united|"
    r"atlanta hawks|boston celtics|brooklyn nets|charlotte hornets|chicago bulls|cleveland cavaliers|dallas mavericks|"
    r"denver nuggets|detroit pistons|golden state warriors|houston rockets|indiana pacers|la clippers|los angeles clippers|"
    r"los angeles lakers|la lakers|memphis grizzlies|miami heat|milwaukee bucks|minnesota timberwolves|new orleans pelicans|"
    r"new york knicks|oklahoma city thunder|okc thunder|orlando magic|philadelphia 76ers|phoenix suns|portland trail blazers|"
    r"sacramento kings|san antonio spurs|toronto raptors|utah jazz|washington wizards|"
    r"las vegas aces|new york liberty|seattle storm|chicago sky|connecticut sun|atlanta dream|indiana fever|minnesota lynx|"
    r"phoenix mercury|washington mystics|dallas wings|los angeles sparks|golden state valkyries|"
    r"lakers|celtics|cavaliers|mavericks|nuggets|pistons|clippers|grizzlies|timberwolves|pelicans|knicks|76ers|sixers|"
    r"trail blazers|raptors|pacers|bucks)\b"
)

_SPORT_RULES = [
    ("BASKETBALL", _SPORT_BASKETBALL),
    ("VOLLEYBALL", re.compile(r"\b(volleyball|volley|bong chuyen|vnl|fivb)\b")),
    ("TENNIS", re.compile(r"\b(tennis|atp|wta|wimbledon|roland garros|davis cup|billie jean king|grand slam|us open|australian open|itf)\b")),
    ("BADMINTON", re.compile(r"\b(badminton|cau long|bwf|all england|thomas cup|uber cup|sudirman)\b")),
    ("BILLIARDS", re.compile(r"\b(billiards?|bida|bi[ -]a|snooker|carom|three cushion|3 cushion|nine ball|eight ball|ten ball|[89] ?-?ball|10 ?-?ball|pool billiards?|wpa|uk pool)\b")),
    ("ESPORTS", re.compile(r"\b(esports?|e ?-?sports?|league of legends|lol|lck|lec|lcs|vcs|msi|dota ?2?|cs ?go|cs ?2|counter ?-?strike|valorant|vct|pubg|pmgc|mobile legends|mlbb|lien quan|aov|arena of valor|honor of kings|free fire|fortnite|overwatch|rainbow six|apex legends|starcraft|rocket league|tft|pgl|esl|iem|fifa online|ea fc online|fc online)\b")),
    ("FOOTBALL", re.compile(
        r"\b(football|soccer|bong da|premier league|epl|la ?liga|serie a|bundesliga|ligue 1|champions league|"
        r"europa league|conference league|uefa|fifa|world cup|v ?league|afc|copa|mls|j ?league|k ?league|"
        r"wk ?league|w ?league|fa cup|carabao|efl|nations league|ngoai hang|giao huu|friendly|"
        r"cup of nations|afcon|futsal|fc|u ?\d{2})\b"
    )),
]

# Môn không có trong bộ lọc của app: không đoán bừa là bóng đá.
_SPORT_OTHER = re.compile(
    r"\b(cricket|ipl|t20|odi|bbl|psl|rugby|baseball|mlb|nfl|nhl|hockey|mma|ufc|boxing|golf|nascar|f1|formula 1|motogp|handball|table tennis|bong ban|darts|cycling|swimming)\b"
)


def _fold_text(value):
    text = unicodedata.normalize("NFD", clean(value))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.replace("đ", "d").replace("Đ", "D").lower()


def detect_sport(*texts):
    """Trả về FOOTBALL/BASKETBALL/VOLLEYBALL/TENNIS/BADMINTON/BILLIARDS/ESPORTS, hoặc '' nếu không chắc."""
    joined = _fold_text(" | ".join(t for t in texts if t))

    if not joined.strip():
        return ""

    for name, pattern in _SPORT_RULES:
        if pattern.search(joined):
            return name

    return ""


def match_sport(match):
    """Môn của trận: ưu tiên trường do API trả về, sau đó mới đoán theo giải/đội."""
    declared = clean(match.get("sport"))
    strict_unknown = declared.upper() == "__UNCLASSIFIED__"
    found = detect_sport(declared) if declared and not strict_unknown else ""

    if found:
        return found

    teams = match.get("teams", {})

    found = detect_sport(
        match.get("league", {}).get("name"),
        teams.get("home", {}).get("name"),
        teams.get("away", {}).get("name")
    )

    if found:
        return found

    # Với PLAPI: nếu API không khai báo môn và tên giải/đội cũng không đủ dấu hiệu,
    # để trống thay vì gắn nhầm bóng chuyền/bộ môn khác thành bóng đá.
    if strict_unknown:
        return ""

    # Các nguồn bóng đá cũ vẫn giữ quy tắc dự phòng hiện tại.
    joined = _fold_text(" ".join([
        match.get("league", {}).get("name", ""),
        teams.get("home", {}).get("name", ""),
        teams.get("away", {}).get("name", "")
    ]))

    return "" if _SPORT_OTHER.search(joined) else "FOOTBALL"


# ============================================================
# CHUOICHIENTV
# ============================================================
# Mỗi trận có các nhóm bình luận viên (blvs, blvs_bonglau, blvs_nguoitho, ...). Mỗi BLV có
# các luồng HD1/HD2/FHD. Trước đây Chuối Chiên đi qua parser chung (không đọc các nhóm này)
# nên ra 0 trận; parser riêng dưới đây đọc đúng cấu trúc đó và chịu được vài kiểu đặt tên khoá.

_QUALITY_KEYS = [
    ("hd1", "HD1"), ("hd_1", "HD1"), ("hd2", "HD2"), ("hd_2", "HD2"),
    ("fhd", "FHD"), ("fhd1", "FHD"), ("fhd_1", "FHD"), ("fhd2", "FHD2"),
    ("sd", "SD"), ("sd1", "SD1"), ("sd_1", "SD1"), ("sd2", "SD2"), ("sd_2", "SD2"),
    ("flv", "FLV"), ("hls", "HLS"), ("m3u8", "HLS"),
    ("stream", "Live"), ("stream_url", "Live"), ("streamUrl", "Live"),
    ("url", "Live"), ("link", "Live"), ("source", "Live")
]


def _name_of(value):
    if isinstance(value, dict):
        return clean(first_value(
            value.get("name"), value.get("title"), value.get("short_name"), value.get("shortName")
        ))
    return clean(value)


def _logo_of(value):
    if isinstance(value, dict):
        return clean(first_value(
            value.get("logo"), value.get("image"), value.get("icon"), value.get("avatar")
        ))
    return ""


def _ccv_streams(blv, default_referer):
    streams = []

    # 1) danh sách / dict luồng: streams, links, sources, ...
    streams.extend(extract_streams(blv, default_referer))

    # 2) khoá chất lượng nằm thẳng trong đối tượng BLV: hd1, hd2, fhd, ...
    for key, label in _QUALITY_KEYS:
        value = blv.get(key)

        if isinstance(value, dict):
            value = first_value(value.get("url"), value.get("link"), value.get("source"))

        if not isinstance(value, str):
            continue

        stream = normalize_stream({"url": value, "label": label}, default_referer)

        if stream:
            streams.append(stream)

    # 3) tên luồng rỗng/chung chung => đặt HD1, HD2, ... theo thứ tự
    unique = []
    seen = set()

    for stream in streams:
        if stream["url"] in seen:
            continue

        seen.add(stream["url"])
        unique.append(stream)

    generic = {"", "live", "link", "url", "source", "stream"}

    for index, stream in enumerate(unique, start=1):
        if clean(stream.get("label")).lower() in generic and len(unique) > 1:
            stream["label"] = "HD%d" % index

    return unique


def parse_chuoichien_match(item, api):
    if not isinstance(item, dict):
        return None

    # Một số phản hồi bọc trận trong "match"/"data".
    for wrapper in ("match", "data"):
        inner = item.get(wrapper)

        if isinstance(inner, dict) and (
            inner.get("homeTeam") or inner.get("home") or inner.get("home_team")
            or any(k.startswith("blvs") for k in inner)
        ):
            merged = dict(inner)
            for key, value in item.items():
                merged.setdefault(key, value)
            item = merged
            break

    home_raw = first_value(
        item.get("homeTeam"), item.get("home_team"), item.get("home"),
        get_nested(item, "teams", "home"), item.get("team_1"), item.get("homeTeamName")
    )
    away_raw = first_value(
        item.get("awayTeam"), item.get("away_team"), item.get("away"),
        get_nested(item, "teams", "away"), item.get("team_2"), item.get("awayTeamName")
    )

    home = _name_of(home_raw) or "Đội nhà"
    away = _name_of(away_raw) or "Đội khách"

    league_raw = first_value(
        item.get("league"), item.get("competition"), item.get("tournament"),
        item.get("league_name"), item.get("leagueName")
    )
    league = _name_of(league_raw) or "Thể thao"

    default_referer = api.get("default_stream_referer", "")
    blvs = []
    seen_groups = set()

    group_keys = list(INCLUDE_GROUPS) + [
        key for key in item if key.startswith("blvs") and key not in INCLUDE_GROUPS
    ]

    for key in group_keys:
        group = item.get(key)

        if key in seen_groups or not isinstance(group, list):
            continue

        seen_groups.add(key)

        for blv in group:
            if not isinstance(blv, dict):
                continue

            streams = _ccv_streams(blv, default_referer)

            if not streams:
                continue

            blvs.append({
                "name": clean(first_value(
                    blv.get("name"), blv.get("blv_name"), blv.get("blvName"), blv.get("nickname"),
                    blv.get("display_name"), blv.get("displayName"), blv.get("username"),
                    blv.get("title"), api.get("display_name"), "BLV"
                )),
                "streams": streams
            })

    # Luồng gắn thẳng vào trận (không qua BLV).
    direct = extract_streams(item, default_referer)

    if direct and not blvs:
        blvs.append({
            "name": api.get("display_name", api["name"]),
            "streams": direct
        })

    status = clean(first_value(
        item.get("status"), item.get("match_status"),
        "live" if item.get("is_live") or item.get("isLive") else ""
    ))

    return {
        "externalId": clean(first_value(item.get("id"), item.get("match_id"), item.get("matchId"))),
        "matchTime": clean(first_value(
            item.get("matchTime"), item.get("match_time"), item.get("startTime"),
            item.get("start_time"), item.get("start_date"), item.get("startAt"),
            item.get("date"), item.get("time")
        )),
        "status": status,
        "sport": clean(first_value(
            item.get("sport"), item.get("sport_type"), item.get("sportType"),
            get_nested(item, "sport", "name") if isinstance(item.get("sport"), dict) else None
        )),
        "teams": {
            "home": {"name": home, "logo": _logo_of(home_raw) or clean(first_value(item.get("home_logo"), item.get("homeLogo"), item.get("team_1_logo")))},
            "away": {"name": away, "logo": _logo_of(away_raw) or clean(first_value(item.get("away_logo"), item.get("awayLogo"), item.get("team_2_logo")))}
        },
        "league": {
            "name": league,
            "logo": _logo_of(league_raw) or clean(first_value(item.get("league_logo"), item.get("leagueLogo")))
        },
        "blvs": blvs
    }


def fetch_chuoichien(api):
    """Gọi API với từng bộ tham số trong params_variants (vd type=live và type=blv), gộp kết quả.
    Một biến thể lỗi không làm hỏng cả nguồn nếu biến thể khác vẫn có dữ liệu."""
    variants = api.get("params_variants") or [api.get("params") or {}]

    items = []
    last_error = None
    ok = 0

    for params in variants:
        try:
            payload = request_json(
                api["url"],
                method=api.get("method", "GET"),
                headers=api.get("headers", {}),
                params=params,
                body=api.get("body")
            )
            chunk = unwrap_data(payload)
            ok += 1
            log.info("%s: params=%s -> %s bản ghi", api.get("name", "API"), json.dumps(params, ensure_ascii=False), len(chunk))
            items.extend(chunk)

        except Exception as exc:
            last_error = exc
            log.warning("%s: params=%s lỗi: %s", api.get("name", "API"), params, exc)

    if ok == 0 and last_error is not None:
        raise last_error

    return items


def merge_matches_by_id(matches):
    """Gộp các bản ghi trùng id (từ nhiều biến thể params): hợp nhất BLV, bỏ luồng trùng URL."""
    merged = {}
    order = []

    for match in matches:
        key = clean(match.get("externalId")) or match_tvg_id(match)

        if key not in merged:
            merged[key] = match
            order.append(key)
            continue

        base = merged[key]
        known = {
            stream["url"]
            for blv in base["blvs"]
            for stream in blv["streams"]
        }

        for blv in match["blvs"]:
            fresh = [s for s in blv["streams"] if s["url"] not in known]

            if not fresh:
                continue

            known.update(s["url"] for s in fresh)
            target = next((b for b in base["blvs"] if b["name"] == blv["name"]), None)

            if target:
                target["streams"].extend(fresh)
            else:
                base["blvs"].append({"name": blv["name"], "streams": fresh})

        for field in ("status", "sport"):
            if not base.get(field) and match.get(field):
                base[field] = match[field]

    return [merged[key] for key in order]


# ============================================================
# REFERER THEO NGUỒN (Phá Làng TV, ...)
# ============================================================

def _origin_of(url):
    parsed = urllib.parse.urlparse(url)

    if not parsed.scheme or not parsed.netloc:
        return ""

    return f"{parsed.scheme}://{parsed.netloc}/"


def attach_api_referers(matches, api):
    """Gắn Referer cho luồng chưa có Referer, theo thứ tự ưu tiên:
    1. referer_by_host[host]  (khai báo theo máy chủ phát)
    2. stream_referer         (một Referer chung cho cả nguồn, thường là trang player của nhà đài)
    3. referer_self_origin    (dùng chính origin của máy chủ phát: https://<host>/)
    Referer do API tự cung cấp trong stream.headers luôn được giữ nguyên."""
    by_host = {
        clean(host).lower(): clean(ref)
        for host, ref in (api.get("referer_by_host") or {}).items()
        if clean(host) and clean(ref)
    }
    common = clean(api.get("stream_referer"))
    self_origin = bool(api.get("referer_self_origin"))

    if not (by_host or common or self_origin):
        return

    for match in matches:
        for blv in match.get("blvs", []):
            for stream in blv.get("streams", []):
                headers = stream.setdefault("headers", {})

                if any(k.lower() == "referer" for k in headers):
                    continue

                host = (urllib.parse.urlparse(stream["url"]).hostname or "").lower()
                referer = by_host.get(host) or common or (_origin_of(stream["url"]) if self_origin else "")

                if referer:
                    headers["Referer"] = referer




# ============================================================
# PARSERS FOR NEW SOURCES
# ============================================================

_STREAM_URL_KEYS = {
    "url", "link", "src", "source", "videourl", "video_url",
    "playurl", "play_url", "playaddress", "play_address",
    "playstreamaddress", "playstreamaddress2", "m3u8", "m3u8url",
    "hls", "hlsurl", "streamurl", "stream_url", "flv", "flvurl",
    "liveurl", "live_url", "playbackurl", "playback_url",
    "streamaddress", "stream_address", "liveaddress", "live_address"
}


def _collect_deep_streams(value, default_referer="", label="Live", out=None, seen=None, depth=0):
    """Tìm URL phát trong object lồng nhau; tránh lấy logo/avatar/thumbnail."""
    if out is None:
        out = []
    if seen is None:
        seen = set()
    if depth > 9:
        return out

    if isinstance(value, list):
        for child in value:
            _collect_deep_streams(child, default_referer, label, out, seen, depth + 1)
        return out

    if not isinstance(value, dict):
        return out

    for key, child in value.items():
        key_norm = re.sub(r"[^a-z0-9]", "", str(key).lower())
        if isinstance(child, str) and key_norm in _STREAM_URL_KEYS:
            url = child.strip()
            if url.startswith(("http://", "https://")) and url not in seen:
                stream = normalize_stream({"url": url, "label": label}, default_referer)
                if stream:
                    out.append(stream)
                    seen.add(url)
        elif isinstance(child, (dict, list)):
            child_label = first_value(
                value.get("nickName"), value.get("nickname"),
                value.get("name"), value.get("title"), label
            )
            _collect_deep_streams(child, default_referer, clean(child_label), out, seen, depth + 1)
    return out


def _source_match(item, api, fallback_title="Livestream"):
    """Chuẩn hóa một bản ghi dạng fixture/room/video theo schema nội bộ."""
    if not isinstance(item, dict):
        return None
    raw_teams = item.get("teams") if isinstance(item.get("teams"), dict) else {}
    home_raw = first_value(
        get_nested(item, "homeTeam", "name"), raw_teams.get("home", {}).get("name") if isinstance(raw_teams.get("home"), dict) else None,
        item.get("homeTeamName"), item.get("home_team"), item.get("home_name"),
        item.get("title"), item.get("matchName"), item.get("name"), item.get("roomName"),
        item.get("videoName"), fallback_title
    )
    away_raw = first_value(
        get_nested(item, "awayTeam", "name"), raw_teams.get("away", {}).get("name") if isinstance(raw_teams.get("away"), dict) else None,
        item.get("awayTeamName"), item.get("away_team"), item.get("away_name"), item.get("opponent"), "Đội khách"
    )
    league_raw = first_value(
        get_nested(item, "league", "name"), get_nested(item, "league", "title"),
        item.get("competitionName"), item.get("competition"), item.get("league_name"),
        item.get("categoryName"), api.get("display_name"), "Thể thao"
    )
    if isinstance(league_raw, dict):
        league_raw = first_value(league_raw.get("name"), league_raw.get("title"), api.get("display_name"))

    streams = extract_streams(item, api.get("default_stream_referer", ""))
    if not streams:
        streams = _collect_deep_streams(item, api.get("default_stream_referer", ""), clean(api.get("display_name", "Live")))

    blvs = []
    if streams:
        blvs.append({"name": clean(api.get("display_name") or api.get("name") or "Live"), "streams": streams})

    match_time = first_value(
        item.get("matchTime"), item.get("match_time"), item.get("startTime"),
        item.get("start_time"), item.get("time_start"), item.get("timestamp"),
        item.get("dateTime"), item.get("date_time"), item.get("date"), item.get("time")
    )
    return {
        "externalId": clean(first_value(item.get("id"), item.get("matchId"), item.get("match_id"), item.get("videoId"), item.get("_id"))),
        "matchTime": clean(match_time),
        "status": clean(first_value(item.get("status"), item.get("status_code"), "live" if item.get("is_live") or item.get("isLive") else "")),
        "sport": clean(first_value(item.get("sport"), item.get("sportName"), item.get("type"))),
        "teams": {
            "home": {"name": clean(home_raw), "logo": clean(first_value(get_nested(item, "homeTeam", "logo"), get_nested(item, "teams", "home", "logo"), item.get("homeTeamLogo"), item.get("home_logo")))},
            "away": {"name": clean(away_raw), "logo": clean(first_value(get_nested(item, "awayTeam", "logo"), get_nested(item, "teams", "away", "logo"), item.get("awayTeamLogo"), item.get("away_logo")))}
        },
        "league": {"name": clean(league_raw), "logo": clean(first_value(get_nested(item, "league", "logo"), get_nested(item, "league", "icon"), item.get("competitionLogo"), item.get("league_logo")))},
        "blvs": blvs
    }


def parse_socolive_match(item, api):
    # SocoLive là danh sách phòng live; mỗi room có thể chứa nhiều server/stream.
    return _source_match(item, api, "SocoLive")


def parse_s8_match(item, api):
    return _source_match(item, api, "S8 TV")


def parse_giovang_match(item, api):
    # API hiện được kiểm tra trả fixture/đội/trạng thái nhưng chưa có URL video.
    return _source_match(item, api, "Giờ Vàng TV")


def parse_bong69_match(item, api):
    """Parser riêng Bong69TV - gateway-api match/global."""

    if not isinstance(item, dict):
        return None

    # ==================================================
    # 1. THÔNG TIN HAI ĐỘI
    # ==================================================
    home = clean(item.get("homeTeamName")) or "Đội nhà"
    away = clean(item.get("awayTeamName")) or "Đội khách"

    home_logo = clean(item.get("homeTeamLogo"))
    away_logo = clean(item.get("awayTeamLogo"))

    # Logo đại diện trận đấu: ưu tiên đội khách.
    # Không sử dụng leagueLogo tại đây.
    match_logo = first_value(
        away_logo,
        home_logo
    )

    # ==================================================
    # 2. THỜI GIAN TRẬN ĐẤU
    # ==================================================
    # API trả matchTimeUnix dưới dạng Unix timestamp (giây).
    match_time = first_value(
        item.get("matchTimeUnix"),
        item.get("matchTime"),
        item.get("match_time")
    )

    # ==================================================
    # 3. THÔNG TIN GIẢI ĐẤU
    # ==================================================
    league = first_value(
        item.get("matchShortName"),
        item.get("matchName"),
        "Bóng 69 TV"
    )

    league_logo = clean(item.get("leagueLogo"))

    # ==================================================
    # 4. TỈ SỐ
    # ==================================================
    score = ""

    home_score = item.get("homeTeamScore")
    away_score = item.get("awayTeamScore")

    if home_score is not None and away_score is not None:
        score = f"{home_score}-{away_score}"

    # ==================================================
    # 5. LẤY DANH SÁCH STREAM TỪ videos[]
    # ==================================================
    streams = []
    seen = set()

    videos = item.get("videos") or []

    if isinstance(videos, list):
        for video in videos:
            if not isinstance(video, dict):
                continue

            url = clean(first_value(
                video.get("url"),
                video.get("link"),
                video.get("src")
            ))

            if not url.startswith(("http://", "https://")):
                continue

            if url in seen:
                continue

            seen.add(url)

            stream = normalize_stream(
                {
                    "url": url,
                    "label": first_value(
                        video.get("key"),
                        video.get("name"),
                        "Live"
                    )
                },
                api.get("default_stream_referer", "")
            )

            if stream:
                streams.append(stream)

    # ==================================================
    # 6. DỰ PHÒNG TÌM STREAM
    # ==================================================
    if not streams:
        streams = extract_streams(
            item,
            api.get("default_stream_referer", "")
        )

    if not streams:
        streams = _collect_deep_streams(
            item,
            api.get("default_stream_referer", ""),
            "Bóng 69 TV"
        )

    # ==================================================
    # 7. CHUẨN HÓA TRẠNG THÁI
    # ==================================================
    status_value = item.get("matchStatus")

    status = (
        "live" if str(status_value) == "2"
        else "scheduled" if str(status_value) == "1"
        else clean(status_value)
    )

    # ==================================================
    # 8. TRẢ VỀ DỮ LIỆU CHUẨN
    # ==================================================
    return {
        "externalId": clean(first_value(
            item.get("id"),
            item.get("roomId")
        )),

        "matchTime": clean(match_time),

        "status": status,

        "sport": "FOOTBALL",

        "score": score,

        # Logo đại diện trận đấu.
        # Dùng cho bước xuất tvg-logo.
        "logo": match_logo,

        "teams": {
            "home": {
                "name": home,
                "logo": home_logo
            },
            "away": {
                "name": away,
                "logo": away_logo
            }
        },

        "league": {
            "name": clean(league),
            "logo": league_logo
        },

        "blvs": [{
            "name": clean(first_value(
                item.get("roomCreator"),
                item.get("roomName"),
                "Bóng 69 TV"
            )),
            "streams": streams
        }] if streams else []
    }



def parse_luongson_match(item, api):
    """Chuẩn hóa fixture và các link BLV từ API streams-range."""
    if not isinstance(item, dict):
        return None

    teams = item.get("teams") or {}
    home = teams.get("home") or {}
    away = teams.get("away") or {}
    league = item.get("league") or {}
    livestream = item.get("livestream") or {}

    home_name = clean(home.get("name")) or "Đội nhà"
    away_name = clean(away.get("name")) or "Đội khách"
    status = clean(item.get("status"))
    kickoff = clean(item.get("kickoff"))

    # API chỉ cung cấp link phát thực tế cho các trận livestream.available=true.
    links = livestream.get("links") or []
    streams_by_commentator = {}
    seen_urls = set()
    priority = api.get("stream_format_priority") or ["linkHls", "url", "linkFlv"]
    referer = clean(api.get("stream_referer") or api.get("headers", {}).get("Referer"))

    for link in links:
        if not isinstance(link, dict):
            continue
        if link.get("isStreaming") is False:
            continue

        url = ""
        selected_format = ""
        for field in priority:
            candidate = clean(link.get(field))
            if candidate.startswith(("http://", "https://")):
                url = candidate
                selected_format = field
                break

        if not url or url in seen_urls:
            continue
        seen_urls.add(url)

        commentator = clean(link.get("commentator")) or "Lương Sơn TV"
        stream = normalize_stream(
            {
                "url": url,
                "label": selected_format or "HLS",
                "headers": {"Referer": referer} if referer else {}
            },
            referer
        )
        if stream:
            streams_by_commentator.setdefault(commentator, []).append(stream)

    # available=false thường là link placeholder chưa phát; không đưa vào playlist.
    if livestream.get("available") is False:
        streams_by_commentator = {}

    blvs = [
        {"name": commentator, "streams": streams}
        for commentator, streams in streams_by_commentator.items()
        if streams
    ]

    score_data = item.get("score") or {}
    fulltime = score_data.get("fulltime") or {}
    score = ""
    if status and status.lower() not in ("not started", "upcoming", "scheduled"):
        h_score = fulltime.get("home")
        a_score = fulltime.get("away")
        if h_score is not None and a_score is not None:
            score = "{}-{}".format(h_score, a_score)

    return {
        "externalId": clean(first_value(item.get("match_id"), item.get("slug"))),
        "matchTime": kickoff,
        "status": status,
        "currentMinutes": clean(item.get("currentMinutes")),
        "score": score,
        "sport": "FOOTBALL",
        "teams": {
            "home": {
                "name": home_name,
                "logo": clean(home.get("logo"))
            },
            "away": {
                "name": away_name,
                "logo": clean(away.get("logo"))
            }
        },
        "league": {
            "name": clean(league.get("name")) or "Bóng đá",
            "logo": clean(league.get("logo"))
        },
        "blvs": blvs
    }


def parse_tieulam_items(items, api):
    """Tiểu Lâm trả các event _id chứa streamers[]; không có tên hai đội.
    Mỗi streamer có videoUrl nên tạo một entry riêng, không tự bịa tên trận.
    """
    result = []
    for event in items:
        if not isinstance(event, dict):
            continue
        event_id = clean(first_value(event.get("_id"), event.get("id")))
        streamers = event.get("streamers") or []
        if not isinstance(streamers, list):
            continue
        for streamer in streamers:
            if not isinstance(streamer, dict) or streamer.get("isActive") is False:
                continue
            url = first_value(streamer.get("videoUrl"), streamer.get("video_url"))
            stream = normalize_stream({"url": url, "label": "HLS"}, api.get("default_stream_referer", ""))
            if not stream:
                continue
            name = clean(first_value(streamer.get("fullName"), streamer.get("username"), "BLV"))
            match_time = clean(first_value(streamer.get("matchTime"), event.get("matchTime")))
            if match_time and re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}", match_time) and not re.search(r"(?:Z|[+-]\d{2}:?\d{2})$", match_time):
                match_time += "+07:00"
            result.append({
                "externalId": "{}-{}".format(event_id, clean(streamer.get("userId")) or name),
                "matchTime": match_time,
                "status": "live" if streamer.get("isActive") else "scheduled",
                "sport": "",
                "teams": {"home": {"name": name, "logo": clean(streamer.get("profileImageLink"))}, "away": {"name": "Livestream", "logo": ""}},
                "league": {"name": "Tiểu Lâm TV", "logo": ""},
                "blvs": [{"name": name, "streams": [stream]}]
            })
    return result


def fetch_get_paginated(api):
    pagination = api.get("pagination") or {}
    if not pagination.get("enabled"):
        return unwrap_data(request_json(api["url"], method=api.get("method", "GET"), headers=api.get("headers", {}), params=api.get("params"), body=api.get("body")))
    page_key = pagination.get("page_param", "pageNo")
    size_key = pagination.get("limit_param", "pageSize")
    page = int(pagination.get("start_page", 1))
    size = int(pagination.get("limit", 10))
    max_pages = int(pagination.get("max_pages", 5))
    all_items, seen = [], set()
    for _ in range(max_pages):
        params = dict(api.get("params") or {})
        params[page_key], params[size_key] = page, size
        payload = request_json(api["url"], method=api.get("method", "GET"), headers=api.get("headers", {}), params=params)
        chunk = unwrap_data(payload)
        if not chunk:
            break
        for item in chunk:
            if not isinstance(item, dict):
                continue
            key = clean(first_value(item.get("id"), item.get("videoId"), item.get("_id")))
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            all_items.append(item)
        if len(chunk) < size:
            break
        page += 1
    return all_items


def fetch_luongson(api):
    """Lấy lịch trận Lương Sơn TV theo khoảng ngày và phân trang."""
    today = datetime.now(VN_TZ).date()
    date_from = today - timedelta(days=int(api.get("date_range_days_before", 1)))
    date_to = today + timedelta(days=int(api.get("date_range_days_after", 1)))
    page_size = int(api.get("page_size", 33))
    max_pages = int(api.get("max_pages", 30))

    all_items = []
    seen = set()
    total_pages = max_pages

    for page in range(1, max_pages + 1):
        params = {
            "from": date_from.isoformat(),
            "to": date_to.isoformat(),
            "page": page,
            "pageSize": page_size
        }
        payload = request_json(
            api["url"],
            method="GET",
            headers=api.get("headers", {}),
            params=params
        )
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise RuntimeError(
                "Lương Sơn TV trả response không hợp lệ ở trang {}: {}".format(
                    page, str(payload)[:240]
                )
            )

        pagination = payload.get("pagination") or {}
        chunk = payload.get("matches_by_date")
        if not isinstance(chunk, list):
            raise RuntimeError(
                "Không tìm thấy matches_by_date trong response Lương Sơn TV trang {}".format(page)
            )

        try:
            total_pages = min(max_pages, int(pagination.get("totalPages") or total_pages))
        except (TypeError, ValueError):
            pass

        for item in chunk:
            if not isinstance(item, dict):
                continue
            key = clean(first_value(item.get("match_id"), item.get("slug")))
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            all_items.append(item)

        log.info(
            "Lương Sơn TV: trang %s/%s, nhận %s trận",
            page, total_pages, len(chunk)
        )
        if not chunk or page >= total_pages:
            break

    return all_items


def fetch_api(api):
    if api.get("parser") == "colatv" or api.get("id") == "colatv":
        return fetch_colatv(api)

    parser = clean(api.get("parser") or api.get("api_type")).lower()
    if parser == "luongson" or api.get("id") == "luongson":
        return fetch_luongson(api)
    if parser in ("plapi", "plapi_graph"):
        return fetch_plapi(api)
    if parser == "chuoichientv" or api.get("id") == "chuoichientv":
        return fetch_chuoichien(api)

    if parser == "choangtv" or api.get("id") == "choangtv":
        return fetch_choangtv(api)

    if parser == "bong69tv" and (api.get("pagination") or {}).get("enabled"):
        return fetch_get_paginated(api)

    params = dict(api.get("params") or {})
    if api.get("dynamic_date_param"):
        params[clean(api.get("dynamic_date_param"))] = datetime.now(VN_TZ).strftime("%Y-%m-%d")
    if api.get("cache_bust_param"):
        params[clean(api.get("cache_bust_param"))] = str(int(time.time() * 1000))

    payload = request_json(
        api["url"],
        method=api.get("method", "GET"),
        headers=api.get("headers", {}),
        params=params,
        body=api.get("body")
    )

    # Tiểu Lâm: data[] là event object, không phải từng streamer.
    return unwrap_data(payload)


def parse_api_items(items, api):
    parser = clean(
        api.get("parser") or api.get("api_type")
    ).lower()

    result = []

    if parser == "tieulam":
        result = parse_tieulam_items(items, api)
        attach_api_referers(result, api)
        return result

    # ColaTV đã được chuẩn hóa trong fetch_colatv()
    # Không đưa qua parse_generic_match() lần thứ hai.
    if parser == "colatv" or api.get("id") == "colatv":
        result = [
            item for item in items
            if isinstance(item, dict)
            and isinstance(item.get("teams"), dict)
            and isinstance(item.get("blvs"), list)
        ]

        attach_api_referers(result, api)
        return result

    for item in items:
        try:
            if parser in ("plapi", "plapi_graph"):
                match = parse_plapi_match(item, api)

            elif (
                parser == "chuoichientv"
                or api.get("id") == "chuoichientv"
            ):
                match = parse_chuoichien_match(item, api)

            elif parser == "choangtv" or api.get("id") == "choangtv":
                match = parse_choangtv_match(item, api)

            elif parser == "gavangtv" or api.get("id") == "gavangtv":
                match = parse_gavang_match(item, api)
            elif parser == "socolive":
                match = parse_socolive_match(item, api)
            elif parser == "s8tv":
                match = parse_s8_match(item, api)
            elif parser == "giovangtv":
                match = parse_giovang_match(item, api)
            elif parser == "bong69tv":
                match = parse_bong69_match(item, api)
            elif parser == "luongson" or api.get("id") == "luongson":
                match = parse_luongson_match(item, api)
            else:
                match = parse_generic_match(item, api)

            if match:
                result.append(match)

        except Exception as exc:
            log.warning(
                "%s: bỏ qua bản ghi lỗi: %s",
                api.get("name", "API"),
                exc
            )

    if parser == "chuoichientv" or api.get("id") == "chuoichientv":
        result = merge_matches_by_id(result)

        if items and not any(m["blvs"] for m in result):
            sample = next((i for i in items if isinstance(i, dict)), {})
            log.warning(
                "%s: có %s bản ghi nhưng không đọc được luồng nào. Các khoá của bản ghi đầu: %s",
                api.get("name", "API"),
                len(items),
                ", ".join(sorted(sample.keys()))
            )

    attach_api_referers(result, api)

    return result


# ============================================================
# REFERER CACHE AND STREAM HEADERS
# ============================================================

def load_referer_cache():
    if not CACHE_FILE.exists():
        return {}

    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


REFERER_CACHE = load_referer_cache()


def save_referer_cache():
    atomic_write_json(
        CACHE_FILE,
        REFERER_CACHE
    )


def apply_stream_headers(stream):
    url = stream["url"]
    headers = dict(stream.get("headers") or {})

    host = urllib.parse.urlparse(url).hostname or ""

    for rule in CONFIG.get("stream_header_rules", []):
        rule_host = clean(rule.get("host")).lower()

        if rule_host and (
            host.lower() == rule_host
            or host.lower().endswith("." + rule_host)
        ):
            headers.update(rule.get("headers", {}))

    cached = REFERER_CACHE.get(host)

    if cached and not any(
        key.lower() == "referer" for key in headers
    ):
        headers["Referer"] = cached

    return headers


# ============================================================
# M3U GENERATOR
# ============================================================

def m3u_escape(value):
    return clean(value).replace('"', "'").replace("\n", " ")


def match_tvg_id(match):
    """tvg-id ổn định cho mỗi trận; mọi luồng của trận dùng chung ID này."""
    external_id = clean(match.get("externalId"))

    if external_id:
        return f"mhd-match-{external_id}"

    teams = match.get("teams", {})
    raw = "|".join([
        clean(teams.get("home", {}).get("name")),
        clean(teams.get("away", {}).get("name")),
        clean(match.get("matchTime"))
    ])

    return "mhd-match-" + hashlib.md5(
        raw.encode("utf-8")
    ).hexdigest()[:12]


def match_vs_title(match):
    teams = match["teams"]

    return "{} vs {}".format(
        teams["home"]["name"],
        teams["away"]["name"]
    )


def match_time_label(match):
    dt = parse_datetime(match.get("matchTime"))

    if not dt:
        return ""

    return dt.astimezone(VN_TZ).strftime("%d/%m %H:%M")


def make_match_title(match, broadcaster, stream):
    parts = [match_vs_title(match)]

    for value in (
        match_time_label(match),
        clean(broadcaster),
        clean(stream.get("label"))
    ):
        if value:
            parts.append(value)

    return " | ".join(parts)


def stream_extinf(match, broadcaster, stream, api_logo=""):
    source = match.get("_source", {})

    league = match["league"]["name"]
    teams = match["teams"]

    title = make_match_title(match, broadcaster, stream)

    tvg_name = " - ".join(
        part for part in (
            match_vs_title(match),
            clean(broadcaster),
            clean(stream.get("label"))
        ) if part
    )

    # Chọn logo đại diện trận đấu.
    logo = first_value(
        match["league"].get("logo"),
        teams["home"].get("logo"),
        teams["away"].get("logo"),
        source.get("logo"),
        api_logo
    )
    attributes = [
        'tvg-id="{}"'.format(m3u_escape(match_tvg_id(match))),
        'tvg-name="{}"'.format(m3u_escape(tvg_name)),
        'tvg-logo="{}"'.format(m3u_escape(logo)),
        'group-title="{}"'.format(m3u_escape(source.get("name") or league)),
        'x-source="{}"'.format(
            m3u_escape(source.get("id") or broadcaster)
        ),
        'x-home-logo="{}"'.format(m3u_escape(teams["home"].get("logo"))),
        'x-away-logo="{}"'.format(m3u_escape(teams["away"].get("logo"))),
        'x-league="{}"'.format(m3u_escape(league)),
        'x-home-name="{}"'.format(m3u_escape(teams["home"].get("name"))),
        'x-away-name="{}"'.format(m3u_escape(teams["away"].get("name")))
    ]

    sport = match_sport(match)

    if sport:
        attributes.append('x-sport="{}"'.format(sport))

    if source.get("logo"):
        attributes.append('group-logo="{}"'.format(m3u_escape(source["logo"])))

    return (
        "#EXTINF:-1 "
        + " ".join(attributes)
        + ","
        + m3u_escape(title)
    )
def stream_header_lines(stream):
    headers = apply_stream_headers(stream)

    lines = []

    for key, value in headers.items():
        key = clean(key).lower()
        value = clean(value)

        if not key or not value:
            continue

        if key == "referer":
            lines.append(
                "#EXTVLCOPT:http-referrer=" + value
            )

        elif key == "user-agent":
            lines.append(
                "#EXTVLCOPT:http-user-agent=" + value
            )

        else:
            lines.append(
                "#EXTHTTP:{"
                + json.dumps(
                    {key: value},
                    ensure_ascii=False
                )
                + "}"
            )

    return lines


def collect_playlist_entries(matches):
    entries = []

    for match in matches:
        for broadcaster in match.get("blvs", []):
            broadcaster_name = clean(
                broadcaster.get("name")
            )

            for stream in broadcaster.get("streams", []):
                normalized = normalize_stream(stream)

                if not normalized:
                    continue

                entries.append({
                    "match": match,
                    "broadcaster": broadcaster_name,
                    "stream": normalized
                })

    return entries


def generate_m3u(entries, source_logo=""):
    lines = ["#EXTM3U"]

    seen = set()

    for entry in entries:
        match = entry["match"]
        broadcaster = entry["broadcaster"]
        stream = entry["stream"]

        url = stream["url"]

        if url in seen:
            continue

        seen.add(url)

        lines.append(
            stream_extinf(
                match,
                broadcaster,
                stream,
                source_logo
            )
        )

        lines.extend(stream_header_lines(stream))
        lines.append(url)

    return "\n".join(lines) + "\n"


# ============================================================
# EPG GENERATOR
# ============================================================

def epg_time(value):
    dt = parse_datetime(value)

    if not dt:
        return ""

    return dt.strftime("%Y%m%d%H%M%S +0000")


def generate_epg(entries):
    source_names = []

    for entry in entries:
        name = clean(
            entry["match"].get("_source", {}).get("name")
        )

        if name and name not in source_names:
            source_names.append(name)

    root = ET.Element(
        "tv",
        {
            "generator-info-name": "MHD Sports",
            "source-info-name": " / ".join(source_names)
        }
    )

    seen_matches = set()

    for entry in entries:
        match = entry["match"]
        tvg_id = match_tvg_id(match)

        # Mỗi trận chỉ một channel/programme; HD1/HD2/FHD dùng chung ID.
        if tvg_id in seen_matches:
            continue

        seen_matches.add(tvg_id)

        dt = parse_datetime(match.get("matchTime"))

        if not dt:
            continue

        teams = match["teams"]
        league = match["league"]

        title = match_vs_title(match)

        channel = ET.SubElement(
            root,
            "channel",
            {"id": tvg_id}
        )

        ET.SubElement(
            channel,
            "display-name",
            {"lang": "vi"}
        ).text = title

        channel_logo = first_value(
            league.get("logo"),
            teams["home"].get("logo"),
            teams["away"].get("logo")
        )

        if channel_logo:
            ET.SubElement(channel, "icon", {"src": channel_logo})

        attrs = {
            "start": dt.astimezone(VN_TZ).strftime(
                "%Y%m%d%H%M%S +0700"
            ),
            "channel": tvg_id
        }

        # Chỉ ghi stop nếu API thật sự cung cấp giờ kết thúc.
        end_dt = parse_datetime(match.get("endTime"))

        if end_dt:
            attrs["stop"] = end_dt.astimezone(VN_TZ).strftime(
                "%Y%m%d%H%M%S +0700"
            )

        programme = ET.SubElement(root, "programme", attrs)

        ET.SubElement(
            programme,
            "title",
            {"lang": "vi"}
        ).text = title

        if clean(league.get("name")):
            ET.SubElement(
                programme,
                "sub-title",
                {"lang": "vi"}
            ).text = clean(league["name"])

        ET.SubElement(
            programme,
            "category",
            {"lang": "vi"}
        ).text = "Bóng đá"

        desc = []

        if clean(league.get("name")):
            desc.append("Giải đấu: " + clean(league["name"]))

        if clean(match.get("status")):
            desc.append("Trạng thái: " + clean(match["status"]))

        if clean(match.get("score")):
            desc.append("Tỉ số: " + clean(match["score"]))

        if desc:
            ET.SubElement(
                programme,
                "desc",
                {"lang": "vi"}
            ).text = " | ".join(desc)

        for icon in (
            teams["home"].get("logo"),
            teams["away"].get("logo"),
            league.get("logo")
        ):
            if clean(icon):
                ET.SubElement(
                    programme,
                    "icon",
                    {"src": clean(icon)}
                )

    return ET.tostring(
        root,
        encoding="unicode",
        xml_declaration=True
    )


def split_m3u_blocks(text):
    """Tách playlist thành các block: (tvg-id, url, [dòng...])."""
    blocks = []
    current = []

    for line in text.splitlines():
        line = line.rstrip()

        if not line or line.startswith("#EXTM3U"):
            continue

        current.append(line)

        if not line.startswith("#"):
            joined = "\n".join(current)
            match = re.search(r'tvg-id="([^"]*)"', joined)

            blocks.append((
                match.group(1) if match else "",
                line.strip(),
                current
            ))
            current = []

    return blocks


def build_global_outputs(apis, api_results):
    """Playlist tổng + EPG, kể cả khi một vài API lỗi.

    API thành công: dùng dữ liệu mới. API lỗi: giữ nguyên các luồng
    và chương trình EPG đã ghi lần trước của nguồn đó.
    """
    fresh_entries = []
    stale_blocks = []

    for api in apis:
        source_id = clean(api.get("id"))
        matches = api_results.get(source_id)

        if matches is not None:
            fresh_entries.extend(collect_playlist_entries(matches))
            continue

        # Khi API lỗi, lấy các luồng cũ của riêng nhà đài đó từ
        # thethao.m3u hiện tại; không cần playlist tạm riêng từng nhà đài.
        playlist = OUTPUT_FILE

        if playlist.exists():
            try:
                for tvg_id, url, block in split_m3u_blocks(
                    playlist.read_text(encoding="utf-8")
                ):
                    block_text = "\n".join(block)
                    source_match = re.search(
                        r'\bx-source="([^"]*)"', block_text
                    )
                    if source_match and source_match.group(1) == source_id:
                        stale_blocks.append((tvg_id, url, block))
            except Exception as exc:
                log.warning(
                    "%s: không đọc được dữ liệu cũ trong %s: %s",
                    source_id, playlist.name, exc
                )

    lines = generate_m3u(fresh_entries).splitlines()

    seen_urls = {
        line.strip() for line in lines if not line.startswith("#")
    }

    stale_ids = set()
    stale_count = 0

    for tvg_id, url, block in stale_blocks:
        if url in seen_urls:
            continue

        seen_urls.add(url)
        lines.extend(block)
        stale_count += 1

        if tvg_id:
            stale_ids.add(tvg_id)

    epg = merge_stale_epg(generate_epg(fresh_entries), stale_ids)

    return (
        "\n".join(lines) + "\n",
        epg,
        len(fresh_entries),
        stale_count
    )


def merge_stale_epg(epg_text, stale_ids):
    """Chép lại channel/programme cũ của các trận thuộc API lỗi."""
    if not stale_ids or not EPG_FILE.exists():
        return epg_text

    try:
        root = ET.fromstring(epg_text.split("?>", 1)[-1])
        old_root = ET.parse(EPG_FILE).getroot()
    except Exception as exc:
        log.warning("Không gộp được EPG cũ: %s", exc)
        return epg_text

    present = {c.get("id") for c in root.findall("channel")}

    for tag in ("channel", "programme"):
        for element in old_root.findall(tag):
            key = (
                element.get("id") if tag == "channel"
                else element.get("channel")
            )

            if key in stale_ids and key not in present:
                root.append(element)

    return ET.tostring(
        root,
        encoding="unicode",
        xml_declaration=True
    )



def update_highlights():
    settings = CONFIG.get("highlight") or {}
    if not settings.get("enabled", False):
        log.info("Danh mục Highlight đang tắt.")
        return True

    output_path = ROOT / settings.get("output_file", "highlight.m3u")
    try:
        items = fetch_luongson_highlights(settings)
        if not items:
            raise RuntimeError("API Highlight không trả về mục nào; giữ nguyên file cũ.")
        playlist = generate_highlight_m3u(items)
        atomic_write(output_path, playlist)
        log.info("Đã tạo %s (%s video Highlight)", output_path.name, len(items))
        return True
    except Exception as exc:
        log.error("Highlight: %s. Giữ nguyên dữ liệu Highlight hiện có.", exc)
        return False


# ============================================================
# MAIN UPDATE
# ============================================================

def main():
    # Cập nhật Highlight độc lập, không phụ thuộc tình trạng API trận trực tiếp.
    update_highlights()

    apis = [
        api for api in CONFIG.get("apis", [])
        if api.get("enabled", True)
    ]

    if not apis:
        log.error("Không có API nào được bật trong config.json")
        return 1

    api_results = {}
    all_matches = []

    success_count = 0
    failed_count = 0
    api_errors = {}

    for api in apis:
        name = api.get("name", api.get("id", "API"))
        source_id = clean(api.get("id"))

        log.info("Đang cập nhật: %s", name)

        try:
            raw_items = fetch_api(api)

            matches = parse_api_items(
                raw_items,
                api
            )

            for match in matches:
                match["_source"] = {
                    "id": source_id,
                    "name": clean(
                        api.get("display_name") or name
                    ),
                    "logo": clean(
                        api.get("logo") if "logo" in api else (
                        "{}/{}.png".format(
                            CONFIG["source_logo_base"].rstrip("/"),
                            source_id
                        ) if CONFIG.get("source_logo_base") else ""
                    )
                    )
                }

            api_results[source_id] = matches
            all_matches.extend(matches)

            success_count += 1

            log.info(
                "%s: nhận %s bản ghi, %s trận có luồng",
                name,
                len(raw_items),
                len([
                    m for m in matches
                    if collect_playlist_entries([m])
                ])
            )

        except Exception as exc:
            failed_count += 1
            api_results[source_id] = None
            api_errors[source_id] = str(exc)[:300]

            log.error(
                "%s: %s",
                name,
                exc
            )

    # Xuất playlist riêng cho nguồn nào khai báo playlist_file (ví dụ Lương Sơn TV).
    # API lỗi thì giữ nguyên file nguồn cũ; playlist này không thay thế playlist tổng.
    for api in apis:
        source_id = clean(api.get("id"))
        output_name = clean(api.get("playlist_file"))
        source_matches = api_results.get(source_id)
        if output_name and source_matches is not None:
            source_entries = collect_playlist_entries(source_matches)
            source_path = ROOT / output_name
            atomic_write(source_path, generate_m3u(source_entries))
            log.info(
                "Đã tạo %s (%s luồng)",
                source_path.name,
                len(source_entries)
            )

    all_entries = collect_playlist_entries(all_matches)

    # Avoid overwriting valid outputs when every API fails.
    if success_count == 0:
        log.error(
            "Tất cả API đều lỗi. Giữ nguyên dữ liệu cũ."
        )
        return 1

    if not all_entries:
        log.error(
            "Không tìm thấy luồng hợp lệ. "
            "Giữ nguyên playlist hiện tại."
        )

        return 1

    # Global playlist + EPG (API lỗi thì giữ dữ liệu cũ của riêng nguồn đó).
    global_m3u, global_epg, fresh_count, stale_count = (
        build_global_outputs(apis, api_results)
    )

    atomic_write(OUTPUT_FILE, global_m3u)

    log.info(
        "Đã tạo %s (%s luồng mới, %s luồng giữ từ lần trước)",
        OUTPUT_FILE.name,
        fresh_count,
        stale_count
    )

    # XMLTV EPG.
    atomic_write(EPG_FILE, global_epg)

    log.info("Đã tạo %s", EPG_FILE.name)

    if failed_count:
        log.warning(
            "Hoàn tất một phần: %s API thành công, %s API lỗi",
            success_count,
            failed_count
        )
    else:
        log.info("Tất cả API đã cập nhật thành công.")

    save_referer_cache()

    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())

    except KeyboardInterrupt:
        log.warning("Đã dừng theo yêu cầu.")
        raise SystemExit(130)

    except Exception:
        log.exception("Lỗi không xác định")
        raise SystemExit(1)
