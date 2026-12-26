# ══════════════════════════════════════════════════════════════
# CD BOT 2  —  Updated: /p command + Redis cookie storage
# ══════════════════════════════════════════════════════════════
import os
import json
import re
import time
import hmac
import hashlib
import urllib.parse
import urllib.request
import ssl
import logging
import requests

from fastapi import FastAPI, Request, Response
from contextlib import asynccontextmanager
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, MenuButtonCommands
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ConversationHandler,
    ContextTypes,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_IDS = [
    int(x.strip()) for x in os.environ.get("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
]

# ─── NEW: Kênh đích cho lệnh /p ───
TARGET_CHANNEL_ID = os.environ.get("TARGET_CHANNEL_ID", "").strip()

# ─── NEW: Redis Key Value (Render) ───
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
redis_client = None
try:
    import redis as redis_lib
    if REDIS_URL:
        redis_client = redis_lib.from_url(REDIS_URL, decode_responses=True)
        redis_client.ping()
        logger.info("Redis connected")
except Exception as e:
    logger.warning(f"Redis not available: {e}")
    redis_client = None

LAZADA_USER_TOKEN = os.environ.get("LAZADA_USER_TOKEN", "")
LAZADA_APP_KEY = os.environ.get("LAZADA_APP_KEY", "")
LAZADA_APP_SECRET = os.environ.get("LAZADA_APP_SECRET", "")
LAZADA_OPEN_API_URL = "https://api.lazada.sg/rest"
LAZADA_DASHBOARD_API = "https://adsense.lazada.vn/newOffer/link-convert-v2.json"

COOKIE_FILE = "cookies.json"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

LAZ_TRACKING_PARAMS = {
    'exlaz', 'laz_share_info', 'laz_token', 'trafficfrom',
    'laz_trackid', 'mkttid', 'spm', 'from_affiliate', 't',
    'dsource', 'data_prefetch', 'hybrid', 'at_iframe',
    'disable_bounces', 'lzd_navbar_hidden', 'pha',
    'disable_pull_refresh', 'prefetch_replace',
    'wx_navbar_transparent', 'c', 'clickid', 'sub_aff_id',
    'sub_id1', 'sub_id2', 'sub_id3', 'sub_id4', 'sub_id5', 'sub_id6',
    'epid', 'laz_prefetch_id', 'etype', 'eurl', 'eredirect',
    'zarsrc', 'utm_source', 'utm_medium', 'utm_campaign',
    'scm', 'lpid', 'nav_right_item_hidden', 'sbucket', 'k',
    '__wml_data_prefetch', 'web_view_type', 'e',
}

TRAILING_PUNCT = '.,;:!?)]}\'"'

# ══════════════════════════════════════════════════════════════
# THIRD-PARTY SHORT DOMAINS
# ══════════════════════════════════════════════════════════════
THIRD_PARTY_DOMAINS = [
    "dealgiare.com",
    "thuydeal.site",
    "nghien.co",
    "buichung.net",
]

THIRD_PARTY_PATTERN = re.compile(
    r'https?://(?:' + '|'.join(re.escape(d) for d in THIRD_PARTY_DOMAINS) + r')/[^\s<>"{}|\\^`\[\]]+',
    re.IGNORECASE,
)


# ══════════════════════════════════════════════════════════════
# COOKIE STORAGE  —  Redis first, file fallback
# ══════════════════════════════════════════════════════════════

REDIS_COOKIE_KEY = "affiliate:cookies"

def load_cookies():
    if redis_client:
        try:
            raw = redis_client.get(REDIS_COOKIE_KEY)
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.error(f"Redis load cookie error: {e}")
    # fallback file
    if os.path.exists(COOKIE_FILE):
        try:
            with open(COOKIE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Load cookie error: {e}")
    return {"shopee": "", "lazada": ""}

def save_cookies(data):
    if redis_client:
        try:
            redis_client.set(REDIS_COOKIE_KEY, json.dumps(data, ensure_ascii=False))
            return
        except Exception as e:
            logger.error(f"Redis save cookie error: {e}")
    # fallback file
    try:
        with open(COOKIE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.error(f"Save cookie error: {e}")

def get_cookie(platform):
    return load_cookies().get(platform, "")

def set_cookie(platform, value):
    data = load_cookies()
    data[platform] = value.strip()
    save_cookies(data)


# ══════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════

def is_admin(user_id):
    return user_id in ADMIN_IDS


# ─── AUTH CHECK ───
async def check_auth(update: Update) -> bool:
    """Chỉ cho phép ADMIN_IDS sử dụng bot. Nếu ADMIN_IDS rỗng thì mở cho tất cả."""
    if not ADMIN_IDS:
        return True
    user = update.effective_user
    if not user:
        return False
    if user.id in ADMIN_IDS:
        return True
    # Không trả lờ gì cho ngườ lạ để tránh lộ thông tin
    return False


def clean_link(link):
    return (link or "").strip().rstrip(TRAILING_PUNCT)

def normalize_link_for_api(link):
    link = clean_link(link)
    if link.startswith("//"):
        return "https:" + link
    if link.startswith("http://") or link.startswith("https://"):
        return link
    return "https://" + link

def is_lazada_host(url):
    try:
        host = urllib.parse.urlparse(url if url.startswith("http") else "https://" + url).netloc.lower()
        return "lazada." in host
    except:
        return False

def is_shopee_host(url):
    try:
        host = urllib.parse.urlparse(url if url.startswith("http") else "https://" + url).netloc.lower()
        return "shopee." in host or "shp.ee" in host
    except:
        return False

def is_third_party_host(url):
    try:
        host = urllib.parse.urlparse(url if url.startswith("http") else "https://" + url).netloc.lower()
        return any(d in host for d in THIRD_PARTY_DOMAINS)
    except:
        return False


# ══════════════════════════════════════════════════════════════
# TEXT FORMATTER (giu nguyen URL)
# ══════════════════════════════════════════════════════════════

_URL_PATTERNS = [
    r'https?://[^\s<>"{}|\\^`\[\]]+',
    r'(?<!\w)(?:s\.|vn\.)?sh(?:opee\.vn|p\.ee|opee\.ee)[^\s<>"{}|\\^`\[\]]*',
    r'(?<!\w)(?:s\.|c\.|www\.)?lazada\.(?:vn|sg|co\.th|co\.id|com\.ph|com\.my)[^\s<>"{}|\\^`\[\]]*',
   # r'(?<!\w)(?:dealgiare\.com|thuydeal\.site|nghien\.co)[^\s<>"{}|\\^`\[\]]*',
    r'(?<!\w)(?:dealgiare\.com|thuydeal\.site|nghien\.co|buichung\.net)[^\s<>"{}|\\^`\[\]]*',
]
_URL_RE = re.compile('|'.join(_URL_PATTERNS))


def format_text(text):
    lines = text.split('\n')
    result = []
    for line in lines:
        stripped = line.lstrip()
        leading = line[:len(line) - len(stripped)]

        stripped = re.sub(r'^(?:\s*(?:🔥+|[0-9]+[.\)]))\s*', '📌', stripped)
        stripped = re.sub(r'^(?:◼️|[✦•►])\s*', '- ', stripped)
        stripped = re.sub(r'(?<!\S)cho don tu(?!\S)', '/', stripped)
        stripped = re.sub(r'(?<!\S)don tu(?!\S)', '/', stripped)
        stripped = re.sub(r'(?<!\S)toi da(?!\S)', 'max', stripped)
        stripped = re.sub(r'(?<!\S)tu(?!\S)', '/', stripped)

        if stripped.startswith('📌'):
            rest = stripped[1:]
            urls_found = []

            def _url_placeholder(m):
                urls_found.append(m.group(0))
                return f"__URL_{len(urls_found) - 1}__"

            rest_ph = _URL_RE.sub(_url_placeholder, rest)
            transformed = rest_ph.lower().title()

            for i, url in enumerate(urls_found):
                transformed = transformed.replace(f"__Url_{i}__", url)

            stripped = f'📌{transformed}'

        result.append(leading + stripped)
    return '\n'.join(result)


# ══════════════════════════════════════════════════════════════
# EXTRACT URLS (Shopee + Lazada + Third-party)
# ══════════════════════════════════════════════════════════════

def extract_all_urls_with_positions(text):
    results = []
    occupied = set()

    for m in re.finditer(r'https?://[^\s<>"{}|\\^`\[\]]+', text, re.I):
        url = m.group()
        s, e = m.start(), m.end()
        if s in occupied:
            continue
        if is_lazada_host(url):
            results.append((s, e, url, 'lazada'))
            for i in range(s, e): occupied.add(i)
        elif is_shopee_host(url):
            results.append((s, e, url, 'shopee'))
            for i in range(s, e): occupied.add(i)
        elif is_third_party_host(url):
            results.append((s, e, url, 'third_party'))
            for i in range(s, e): occupied.add(i)

    for m in re.finditer(
        r'(?<!\w)(?:s\.|c\.|www\.)?lazada\.(?:vn|sg|co\.th|co\.id|com\.ph|com\.my)(?:[/\w\-\.?=&%@:;+]*)?',
        text, re.I
    ):
        s, e = m.start(), m.end()
        if any(i in occupied for i in range(s, e)):
            continue
        results.append((s, e, 'https://' + m.group(), 'lazada'))
        for i in range(s, e): occupied.add(i)

    for m in re.finditer(
        r'(?<!\w)(?:s\.|vn\.)?sh(?:opee\.vn|p\.ee|opee\.ee)[^\s<>"{}|\\^`\[\]]*',
        text, re.I
    ):
        s, e = m.start(), m.end()
        if any(i in occupied for i in range(s, e)):
            continue
        results.append((s, e, 'https://' + m.group(), 'shopee'))
        for i in range(s, e): occupied.add(i)

    return sorted(results, key=lambda x: x[0])


# ══════════════════════════════════════════════════════════════
# THIRD-PARTY LINK RESOLVER
# ══════════════════════════════════════════════════════════════

def resolve_third_party_link(raw_url):
    url = normalize_link_for_api(raw_url)
    logger.info(f"[ThirdParty] Resolving: {url}")

    headers = {
        'User-Agent': USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9,vi;q=0.8',
    }

    visited = set()
    current = url

    for _ in range(5):
        if current in visited:
            break
        visited.add(current)

        try:
            resp = requests.get(current, headers=headers, timeout=15, allow_redirects=False)
        except Exception as e:
            logger.error(f"[ThirdParty] Fetch error: {e}")
            return None, None

        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get('Location', '')
            if loc:
                current = urllib.parse.urljoin(current, loc)
                continue

        js_url = find_js_redirect(resp.text)
        if js_url and js_url.startswith('http'):
            current = urllib.parse.urljoin(current, js_url)
            continue

        final = current
        final_host = urllib.parse.urlparse(final).netloc.lower()

        if is_shopee_host(final):
            logger.info(f"[ThirdParty] → Shopee: {final[:80]}")
            return final, 'shopee'
        if is_lazada_host(final):
            logger.info(f"[ThirdParty] → Lazada: {final[:80]}")
            return final, 'lazada'

        js_url2 = find_js_redirect(resp.text)
        if js_url2 and js_url2.startswith('http'):
            result2 = fetch_with_requests(js_url2)
            if result2:
                if is_shopee_host(result2):
                    return result2, 'shopee'
                if is_lazada_host(result2):
                    return result2, 'lazada'

        logger.warning(f"[ThirdParty] Unknown destination: {final[:80]}")
        return final, None

    return None, None


# ══════════════════════════════════════════════════════════════
# SHOPEE CONVERT
# ══════════════════════════════════════════════════════════════

def convert_shopee_links(links):
    replace_map = {}
    if not links:
        return replace_map

    cookie = get_cookie("shopee")
    if not cookie:
        logger.warning("[Shopee] Cookie missing")
        return replace_map

    api_links = [normalize_link_for_api(link) for link in links]
    payload = {
        "operationName": "batchGetCustomLink",
        "query": (
            "query batchGetCustomLink($linkParams: [CustomLinkParam!], "
            "$sourceCaller: SourceCaller) { "
            "batchCustomLink(linkParams: $linkParams, sourceCaller: $sourceCaller) "
            "{ shortLink, failCode } }"
        ),
        "variables": {
            "linkParams": [{"originalLink": link} for link in api_links],
            "sourceCaller": "CUSTOM_LINK_CALLER",
        },
    }
    headers = {
        "content-type": "application/json",
        "cookie": cookie,
        "user-agent": (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148"
        ),
    }
    try:
        resp = requests.post(
            "https://affiliate.shopee.vn/api/v3/gql?q=batchCustomLink",
            headers=headers, json=payload, timeout=20,
        )
        logger.info(f"[Shopee] Status: {resp.status_code}")
        logger.info(f"[Shopee] Response: {resp.text[:600]}")

        data = resp.json()
        if data.get("errors"):
            logger.error(f"[Shopee] GraphQL errors: {data['errors']}")

        batch = (data.get("data") or {}).get("batchCustomLink") or []
        for idx, item in enumerate(batch):
            if idx >= len(links):
                continue
            short = item.get("shortLink")
            if short:
                replace_map[links[idx]] = short
            else:
                logger.warning(
                    f"[Shopee] Link thu {idx} that bai, failCode={item.get('failCode')}, item={item}"
                )
    except Exception as e:
        logger.error(f"Shopee convert error: {e}")

    return replace_map


# ══════════════════════════════════════════════════════════════
# LAZADA RESOLVE + CONVERT
# ══════════════════════════════════════════════════════════════

def find_js_redirect(body):
    body = body.decode('utf-8', errors='ignore') if isinstance(body, bytes) else body
    patterns = [
        r'window\.location\.href\s*=\s*["\']([^"\']+)["\']',
        r'window\.location\.replace\(["\']([^"\']+)["\']',
        r'window\.location\s*=\s*["\']([^"\']+)["\']',
        r'location\.href\s*=\s*["\']([^"\']+)["\']',
        r'<meta[^>]+refresh[^>]+url=([^"\s>]+)',
        r'data-redirect=[\'"]([^\'"]+)[\'"]',
    ]
    for p in patterns:
        m = re.search(p, body, re.I)
        if m:
            return m.group(1).replace("&amp;", "&")
    return None

def fetch_with_requests(url, max_redirects=5):
    headers = {
        'User-Agent': USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.9,vi;q=0.8',
    }
    visited = set()
    current = url
    for _ in range(max_redirects):
        if current in visited:
            break
        visited.add(current)
        try:
            resp = requests.get(current, headers=headers, timeout=15, allow_redirects=False)
        except Exception as e:
            logger.error(f"Fetch error: {e}")
            return None
        if resp.status_code in (301, 302, 303, 307, 308):
            loc = resp.headers.get('Location', '')
            if loc:
                current = urllib.parse.urljoin(current, loc)
                continue
        js_url = find_js_redirect(resp.text)
        if js_url:
            current = urllib.parse.urljoin(current, js_url)
            continue
        return current
    return current

def extract_url_param(url, param='url'):
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if param in qs:
            return urllib.parse.unquote(qs[param][0])
    except:
        pass
    return None

def resolve_lazada_destination(raw_url):
    url = normalize_link_for_api(raw_url)
    host = urllib.parse.urlparse(url).netloc.lower()

    if not re.match(r'^(s\.|c\.)?lazada\.', host):
        return url

    if host.startswith('c.lazada.'):
        for p in ['url', 't']:
            dest = extract_url_param(url, p)
            if dest:
                if not dest.startswith('http'):
                    dest = urllib.parse.unquote(dest)
                if dest.startswith('http'):
                    return dest
        final = fetch_with_requests(url)
        if final:
            for p in ['url', 't']:
                d = extract_url_param(final, p)
                if d and d.startswith('http'):
                    return urllib.parse.unquote(d)
            return final
        return url

    if host.startswith('s.lazada.'):
        final = fetch_with_requests(url)
        if not final:
            return None
        final_host = urllib.parse.urlparse(final).netloc.lower()
        if final_host.startswith('c.lazada.'):
            for p in ['url', 't']:
                d = extract_url_param(final, p)
                if d and d.startswith('http'):
                    return urllib.parse.unquote(d)
        if re.match(r'^(www\.)?lazada\.', final_host):
            return final
        return final

    return url

def expand_lazada_url(url):
    try:
        parsed = urllib.parse.urlparse(url)
        m = re.match(r'^/i(\d+)-s(\d+)\.html$', parsed.path)
        if m:
            new_path = f'/products/pdp-i{m.group(1)}-s{m.group(2)}.html'
            return urllib.parse.urlunparse(parsed._replace(path=new_path))
    except:
        pass
    return url

def clean_lazada_tracking(url):
    try:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        clean = {k: v for k, v in qs.items() if k.lower() not in LAZ_TRACKING_PARAMS}
        if not clean:
            return urllib.parse.urlunparse(parsed._replace(query=''))
        return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(clean, doseq=True)))
    except:
        return url

def convert_lazada_dashboard(jump_url):
    cookie = get_cookie("lazada")
    if not cookie:
        logger.warning("[Lazada] Cookie missing")
        return None

    payload = {
        "jumpUrl": jump_url,
        "subIdTemplateKey": ""
    }

    headers = {
        "Content-Type": "application/json",
        "Cookie": cookie.strip(),
        "Referer": "https://adsense.lazada.vn/index.htm",
        "Origin": "https://adsense.lazada.vn",
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "vi,en-US;q=0.9,en;q=0.8,ko;q=0.7",
        "bx-v": "2.5.36",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "Priority": "u=1, i",
        "Sec-Ch-Ua": '"Not=A?Brand";v="99", "Google Chrome";v="151", "Chromium";v="151"',
        "Sec-Ch-Ua-Mobile": "?0",
        "Sec-Ch-Ua-Platform": '"Windows"',
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }

    logger.info(f"[Lazada Dashboard] Request URL: {LAZADA_DASHBOARD_API}")
    logger.info(f"[Lazada Dashboard] Payload: {json.dumps(payload)}")
    logger.info(f"[Lazada Dashboard] Cookie length: {len(cookie)}")

    try:
        resp = requests.post(
            LAZADA_DASHBOARD_API,
            headers=headers,
            json=payload,
            timeout=20,
        )
        logger.info(f"[Lazada Dashboard] Status: {resp.status_code}")
        logger.info(f"[Lazada Dashboard] Response: {resp.text[:800]}")

        data = resp.json()

        if data.get("success") and data.get("resultCode") == 1:
            deep = data.get("data", {}).get("deepLink", "")
            short = data.get("data", {}).get("shortLink", "")
            logger.info(f"[Lazada Dashboard] deepLink: {deep[:200]}")
            logger.info(f"[Lazada Dashboard] shortLink: {short}")
            return data.get("data")

        logger.warning(f"[Lazada Dashboard] API returned unexpected: {data}")
        return None

    except requests.exceptions.Timeout:
        logger.error("[Lazada Dashboard] Request TIMEOUT")
        return None
    except requests.exceptions.RequestException as e:
        logger.error(f"[Lazada Dashboard] Request ERROR: {e}")
        return None
    except Exception as e:
        logger.error(f"[Lazada Dashboard] Unexpected ERROR: {e}")
        return None

def convert_lazada_openapi(input_value):
    if not LAZADA_USER_TOKEN or not LAZADA_APP_KEY or not LAZADA_APP_SECRET:
        return None
    params = {
        "app_key": LAZADA_APP_KEY,
        "timestamp": str(int(time.time() * 1000)),
        "sign_method": "sha256",
        "userToken": LAZADA_USER_TOKEN,
        "inputType": "url",
        "inputValue": input_value,
    }
    params["sign"] = sign_lazada(params, LAZADA_APP_SECRET)
    url = f"{LAZADA_OPEN_API_URL}/marketing/getlink?{urllib.parse.urlencode(params)}"
    try:
        req = urllib.request.Request(url, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode())
            items = data.get("data", {}).get("urlBatchGetLinkInfoList", [])
            if items:
                return items[0].get("regularPromotionLink")
    except Exception as e:
        logger.error(f"Lazada openapi error: {e}")
    return None

def convert_single_lazada(target_url):
    data = convert_lazada_dashboard(target_url)
    if data and data.get("shortLink"):
        short = data["shortLink"].strip()
        return short.split('?')[0]

    logger.warning("[Lazada] Dashboard failed, skipping Open API fallback")
    return None


# ══════════════════════════════════════════════════════════════
# MAIN PROCESSOR
# ══════════════════════════════════════════════════════════════

def process_text(text):
    text = format_text(text)

    urls = extract_all_urls_with_positions(text)
    if not urls:
        return None, None

    shopee_links = []
    lazada_links = []
    third_party_links = []

    for s, e, url, typ in urls:
        if typ == 'shopee':
            shopee_links.append(url)
        elif typ == 'lazada':
            lazada_links.append(url)
        elif typ == 'third_party':
            third_party_links.append(url)

    third_party_shopee = []
    third_party_lazada = []
    third_party_failed = {}

    for tp_url in third_party_links:
        dest, platform = resolve_third_party_link(tp_url)
        if not dest:
            third_party_failed[tp_url] = "Khong resolve duoc link"
        elif platform == 'shopee':
            third_party_shopee.append((tp_url, dest))
        elif platform == 'lazada':
            third_party_lazada.append((tp_url, dest))
        else:
            third_party_failed[tp_url] = f"Khong phai Shopee/Lazada: {dest[:60]}"

    all_shopee_links = shopee_links + [item[1] for item in third_party_shopee]
    shopee_map = convert_shopee_links(all_shopee_links) if all_shopee_links else {}

    tp_replace_map = {}
    for orig, dest in third_party_shopee:
        if dest in shopee_map:
            tp_replace_map[orig] = shopee_map[dest]

    lazada_map = {}
    for url in lazada_links:
        dest = resolve_lazada_destination(url)
        if dest:
            prepared = clean_lazada_tracking(dest)
            prepared = expand_lazada_url(prepared)
            logger.info(f"[Lazada] Final URL sent to API: {prepared}")
            result = convert_single_lazada(prepared)
            if result:
                lazada_map[url] = result

    for orig, dest in third_party_lazada:
        if re.match(r'https?://c\.lazada\.vn/t/', dest, re.I):
            extracted = extract_url_param(dest)
            if extracted:
                dest = extracted
            else:
                res = fetch_with_requests(dest)
                if res:
                    extracted2 = extract_url_param(res)
                    dest = extracted2 or res
        prepared = clean_lazada_tracking(dest)
        prepared = expand_lazada_url(prepared)
        logger.info(f"[Lazada] Final URL sent to API (3rd-party): {prepared}")
        result = convert_single_lazada(prepared)
        if result:
            tp_replace_map[orig] = result
        else:
            third_party_failed[orig] = "Khong chuyen doi duoc Lazada"

    final_replace_map = {}
    final_replace_map.update(shopee_map)
    final_replace_map.update(lazada_map)
    final_replace_map.update(tp_replace_map)

    if len(urls) == 1:
        raw_url = urls[0][2]
        typ = urls[0][3]
        raw_in_text = text[urls[0][0]:urls[0][1]]
        clean_input = text.strip()
        if clean_input == raw_in_text or clean_input == raw_url or clean_input == raw_url.replace('https://', ''):
            if raw_url in final_replace_map:
                return final_replace_map[raw_url], None
            return None, "❌ Khong the chuyen doi link."

    parts = []
    last_end = 0
    for start, end, raw_url, typ in urls:
        parts.append(text[last_end:start])
        parts.append(final_replace_map.get(raw_url, "❌ loi"))
        last_end = end
    parts.append(text[last_end:])

    result_text = ''.join(parts)

    if third_party_failed:
        error_lines = ["\n\n⚠️ Mot so link khong xu ly duoc:"]
        for url, reason in third_party_failed.items():
            error_lines.append(f"• {url[:50]}... → {reason}")
        result_text += "\n".join(error_lines)

    return result_text, None


# ══════════════════════════════════════════════════════════════
# TELEGRAM HANDLERS
# ══════════════════════════════════════════════════════════════

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    await update.message.reply_text(
        "👋 Chao mung!\n\n"
        "Gui link Shopee hoac Lazada, bot se chuyen thanh link affiliate! 🚀\n\n"
        "Ho tro:\n"
        "* Shopee: shopee.vn, s.shopee.vn, shp.ee\n"
        "* Lazada: link dai, s.lazada.vn, c.lazada.vn\n"
        "* Link rut gon: dealgiare.com, thuydeal.site, nghien.co\n"
        "* Text kem nhieu link\n\n"
        "📢 /p <noi dung>  —  Chuyen doi va gui vao kenh\n"
        "⚙️ /cookie — Quan ly cookie\n"
        "ℹ️ /status — Xem trang thai"
    )

async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    cookies = load_cookies()
    shopee_ok = "✅ Co" if cookies.get("shopee") else "❌ Chua co"
    lazada_ok = "✅ Co" if cookies.get("lazada") else "❌ Chua co"
    env_laz = "✅ Co" if (LAZADA_APP_KEY and LAZADA_APP_SECRET) else "❌ Thieu"
    redis_ok = "✅ Co" if redis_client else "❌ Khong"
    channel_ok = "✅ Co" if TARGET_CHANNEL_ID else "❌ Chua co"
    await update.message.reply_text(
        f"📊 Trang thai bot\n\n"
        f"🟠 Cookie Shopee: {shopee_ok}\n"
        f"🔵 Cookie Lazada Dashboard: {lazada_ok}\n"
        f"🔧 Lazada Open API: {env_laz}\n"
        f"🗄️ Redis Storage: {redis_ok}\n"
        f"📢 Target Channel: {channel_ok}\n\n"
        f"⚙️ Dung /cookie de cap nhat"
    )

async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    await update.message.reply_text(
        "📖 Huong dan su dung:\n\n"
        "1️⃣ Gui link Shopee hoac Lazada → Bot tu dong chuyen affiliate\n"
        "2️⃣ /p <noi dung> → Chuyen doi va dang vao kenh Telegram\n"
        "3️⃣ /cookie → Menu quan ly cookie Shopee & Lazada\n"
        "4️⃣ /status → Xem trang thai cookie\n\n"
        "💡 Tip: Bam nut ☰ Menu goc trai de xem nhanh cac lenh"
    )

# ─── NEW: Lệnh /p ───
async def cmd_post(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    msg = update.message
    # Lấy text từ message text hoặc caption (nếu gửi kèm ảnh/video)
    raw_text = msg.text or msg.caption or ""
    m = re.match(r'/p(?:@\w+)?\s+(.*)', raw_text, re.DOTALL)
    if not m:
        await msg.reply_text(
            "❌ Vui lòng nhập nội dung sau /p\n"
            "Ví dụ: `/p ⚡️ Deal hot...` hoặc gửi ảnh kèm caption có /p",
            parse_mode='Markdown'
        )
        return

    content = m.group(1)
    result, error = process_text(content)

    if result is None:
        if error:
            await msg.reply_text(error)
        else:
            await msg.reply_text(
                "❌ Khong tim thay link Shopee/Lazada hop le.\n\n"
                "Bot ho tro:\n"
                "* https://shopee.vn/...\n"
                "* https://s.shopee.vn/...\n"
                "* https://www.lazada.vn/...\n"
                "* https://s.lazada.vn/...\n"
                "* https://dealgiare.com/...\n"
                "* https://thuydeal.site/...\n"
                "* https://nghien.co/..."
            )
        return

    if not TARGET_CHANNEL_ID:
        await msg.reply_text("❌ Chua cau hinh TARGET_CHANNEL_ID trong Environment Variables.")
        return

    try:
        # Gửi sang kênh — nếu có media thì gửi kèm media, không thì gửi text
        if msg.photo:
            file_id = msg.photo[-1].file_id
            await ctx.bot.send_photo(
                chat_id=TARGET_CHANNEL_ID,
                photo=file_id,
                caption=result,
                disable_notification=False
            )
        elif msg.video:
            await ctx.bot.send_video(
                chat_id=TARGET_CHANNEL_ID,
                video=msg.video.file_id,
                caption=result,
                disable_notification=False
            )
        elif msg.document:
            await ctx.bot.send_document(
                chat_id=TARGET_CHANNEL_ID,
                document=msg.document.file_id,
                caption=result,
                disable_notification=False
            )
        else:
            await ctx.bot.send_message(
                chat_id=TARGET_CHANNEL_ID,
                text=result,
                disable_web_page_preview=False
            )
        await msg.reply_text("✅ Da gui ket qua vao kenh thanh cong!")
    except Exception as e:
        logger.error(f"[cmd_post] Gui kenh loi: {e}")
        await msg.reply_text(f"❌ Gui kenh that bai: {e}")

async def cmd_cookie(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    keyboard = [
        [InlineKeyboardButton("🟠 Cap nhat Cookie Shopee", callback_data="menu_shopee")],
        [InlineKeyboardButton("🔵 Cap nhat Cookie Lazada", callback_data="menu_lazada")],
        [InlineKeyboardButton("👀 Xem cookie hien tai", callback_data="view_cookie")],
        [InlineKeyboardButton("🗑️ Xoa tat ca cookie", callback_data="clear_all")],
    ]
    await update.message.reply_text(
        "⚙️ Quan ly cookie affiliate:",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )

async def cookie_menu_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "view_cookie":
        cookies = load_cookies()
        shopee = cookies.get("shopee", "")
        lazada = cookies.get("lazada", "")
        text = (
            f"👀 Cookie hien tai:\n\n"
            f"🟠 Shopee:\n{shopee[:100]}{'...' if len(shopee) > 100 else ''}\n\n"
            f"🔵 Lazada:\n{lazada[:100]}{'...' if len(lazada) > 100 else ''}"
        )
        await query.edit_message_text(text, reply_markup=None)
        return

    if data == "clear_all":
        save_cookies({"shopee": "", "lazada": ""})
        await query.edit_message_text("🗑️ Da xoa tat ca cookie.")
        return

    if data == "menu_shopee":
        await query.edit_message_text(
            "🟠 Nhap cookie Shopee Affiliate moi:\n"
            "(Copy tu DevTools > Network > cookie header)\n\n"
            "Go /cancel de huy."
        )
        return "AWAIT_SHOPEE"

    if data == "menu_lazada":
        await query.edit_message_text(
            "🔵 Nhap cookie Lazada Affiliate moi:\n"
            "(Copy tu DevTools > Network > Cookies > adsense.lazada.vn)\n\n"
            "Go /cancel de huy."
        )
        return "AWAIT_LAZADA"

async def received_shopee_cookie(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    text = update.message.text.strip()
    if text == "/cancel":
        await update.message.reply_text("Da huy.")
        return ConversationHandler.END
    set_cookie("shopee", text)
    await update.message.reply_text("✅ Da cap nhat cookie Shopee!")
    return ConversationHandler.END

async def received_lazada_cookie(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    text = update.message.text.strip()
    if text == "/cancel":
        await update.message.reply_text("Da huy.")
        return ConversationHandler.END
    set_cookie("lazada", text)
    await update.message.reply_text("✅ Da cap nhat cookie Lazada!")
    return ConversationHandler.END

async def cancel_conv(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    await update.message.reply_text("Da huy.")
    return ConversationHandler.END

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    text = update.message.text or ""
    # Nếu text bắt đầu bằng /p, chuyển sang cmd_post
    if re.match(r'^/p(?:@\w+)?(?:\s|$)', text):
        await cmd_post(update, ctx)
        return
    result, error = process_text(text)

    if result is None:
        if error:
            await update.message.reply_text(error)
        else:
            await update.message.reply_text(
                "❌ Khong tim thay link Shopee/Lazada hop le.\n\n"
                "Bot ho tro:\n"
                "* https://shopee.vn/...\n"
                "* https://s.shopee.vn/...\n"
                "* https://www.lazada.vn/...\n"
                "* https://s.lazada.vn/...\n"
                "* https://dealgiare.com/...\n"
                "* https://thuydeal.site/...\n"
                "* https://nghien.co/..."
            )
        return

    await update.message.reply_text(result)


# ─── Xử lý ảnh/video/document có caption chứa link ───
async def handle_media(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await check_auth(update): return

    caption = update.message.caption or ""
    # Nếu caption bắt đầu bằng /p, chuyển sang cmd_post
    if re.match(r'^/p(?:@\w+)?(?:\s|$)', caption):
        await cmd_post(update, ctx)
        return
    result, error = process_text(caption)

    if result is None:
        if error:
            await update.message.reply_text(error)
        return

    # Trả lỽ kèm theo media gốc (reply vào message có media)
    await update.message.reply_text(result)


# ══════════════════════════════════════════════════════════════
# BUILD APPLICATION
# ══════════════════════════════════════════════════════════════

tg_app = None

def build_application():
    app = Application.builder().token(BOT_TOKEN).updater(None).build()

    shopee_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cookie_menu_callback, pattern="^menu_shopee$")],
        states={"AWAIT_SHOPEE": [MessageHandler(filters.TEXT & ~filters.COMMAND, received_shopee_cookie)]},
        fallbacks=[CommandHandler("cancel", cancel_conv)],
    )

    lazada_conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(cookie_menu_callback, pattern="^menu_lazada$")],
        states={"AWAIT_LAZADA": [MessageHandler(filters.TEXT & ~filters.COMMAND, received_lazada_cookie)]},
        fallbacks=[CommandHandler("cancel", cancel_conv)],
    )

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("p", cmd_post))          # ← text thuần
    app.add_handler(CommandHandler("cookie", cmd_cookie))
    app.add_handler(CallbackQueryHandler(cookie_menu_callback, pattern="^(view_cookie|clear_all)$"))
    app.add_handler(shopee_conv)
    app.add_handler(lazada_conv)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(
        (filters.PHOTO | filters.VIDEO | filters.Document.ALL) & ~filters.COMMAND,
        handle_media
    ))

    return app


# ══════════════════════════════════════════════════════════════
# FASTAPI + WEBHOOK
# ══════════════════════════════════════════════════════════════

PORT = int(os.environ.get("PORT", 10000))
RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "")

@asynccontextmanager
async def lifespan(app: FastAPI):
    global tg_app

    if not BOT_TOKEN:
        logger.error("TELEGRAM_BOT_TOKEN chua duoc cau hinh!")
    else:
        tg_app = build_application()
        await tg_app.initialize()
        await tg_app.start()

        try:
            await tg_app.bot.set_my_commands([
                BotCommand("start", "Bat dau"),
                BotCommand("status", "Trang thai bot"),
                BotCommand("p", "Chuyen doi va dang kenh"),
                BotCommand("cookie", "Quan ly cookie"),
                BotCommand("help", "Huong dan"),
            ])
            await tg_app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
            logger.info("Menu commands da thiet lap")
        except Exception as e:
            logger.error(f"Loi thiet lap menu: {e}")

        webhook_url = None
        if RENDER_EXTERNAL_URL:
            webhook_url = f"{RENDER_EXTERNAL_URL.rstrip('/')}/webhook"
        else:
            service_name = os.environ.get("RENDER_SERVICE_NAME", "")
            if service_name:
                webhook_url = f"https://{service_name}.onrender.com/webhook"

        if webhook_url:
            try:
                await tg_app.bot.set_webhook(url=webhook_url, drop_pending_updates=True)
                logger.info(f"Webhook da dang ky: {webhook_url}")
            except Exception as e:
                logger.error(f"Loi dang ky webhook: {e}")
        else:
            logger.warning("RENDER_EXTERNAL_URL chua cau hinh!")

    yield

    if tg_app:
        await tg_app.stop()
        await tg_app.shutdown()

api = FastAPI(lifespan=lifespan)

@api.get("/")
def health():
    return {"status": "ok", "bot": "running", "redis": bool(redis_client)}

@api.post("/webhook")
async def webhook(request: Request):
    if not tg_app:
        return Response(status_code=503)
    try:
        data = await request.json()
        update = Update.de_json(data, tg_app.bot)
        await tg_app.process_update(update)
        return Response(status_code=200)
    except Exception as e:
        logger.error(f"Webhook error: {e}")
        return Response(status_code=500)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(api, host="0.0.0.0", port=PORT)
