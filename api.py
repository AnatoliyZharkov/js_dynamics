import asyncio
import aiohttp
import json
import logging
import random
import time

BASE_URL = 'https://apiopenapk.rks-gov.net/api/v1/opendata/declarations'
DECLARATION_URL = 'https://apiopenapk.rks-gov.net/api/v1/declarations'

PAGE_SIZE = 100
REQUEST_RATE = 35.0  # records per second

log = logging.getLogger('parsing_log')

USER_AGENTS = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.5790.102 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/113.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/117.0.0.0 Safari/537.36"
)
API_KEY = "od_portal_apkOpenData_7f3a9c2e1b4d8e6f"

XLSX_MAGIC = b"PK\x03\x04"
PDF_MAGIC = b"%PDF"


def _build_headers():
    return {
        "User-Agent": random.choice(USER_AGENTS),
        "x-api-key": API_KEY
    }


def rate_limiter(rate=REQUEST_RATE):
    tokens = 0.0
    updated = time.monotonic()
    refill = 1.0 / rate
    lock = asyncio.Lock()

    async def acquire():
        nonlocal tokens, updated
        while True:
            async with lock:
                now = time.monotonic()
                tokens = min(rate, tokens + (now - updated) * rate)
                updated = now
                if tokens >= 1.0:
                    tokens -= 1.0
                    return
            await asyncio.sleep(refill)

    return acquire


async def api_get(session, url, limiter, label, retries=5):
    for attempt in range(1, retries + 1):
        await limiter()
        try:
            async with session.get(url, headers=_build_headers()) as response:
                status = response.status
                if status == 200:
                    return await response.read()

                if status == 429 or status >= 500:
                    retry_after = response.headers.get("Retry-After")
                    delay = (float(retry_after) if retry_after and retry_after.isdigit() else 7)
                    log.warning(f"{label}: HTTP {status}, retry in {delay}s (attempt {attempt}/{retries})")
                    await asyncio.sleep(delay)
                    continue
                log.warning(f"{label}: HTTP {status}")
                return None
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            delay = 7
            log.debug(f"{label}: {type(e).__name__}: {e}, retry in {delay}s (attempt {attempt}/{retries})")
            await asyncio.sleep(delay)

    log.warning(f"{label}: gave up after {retries} attempts")
    return None


async def fetch_main_page(session, page, limiter):
    url = f"{BASE_URL}?pageNumber={page}&pageSize={PAGE_SIZE}"
    payload = await api_get(session, url, limiter, f"Page {page}")
    if payload is None:
        return None
    try:
        data = json.loads(payload)
    except ValueError as e:
        log.warning(f"Page {page}: invalid JSON: {e}")
        return None
    if isinstance(data, dict):
        return data.get("items") or data.get("data") or []
    return data


async def get_total_pages(session, limiter):
    url = f"{BASE_URL}?pageNumber=1&pageSize={PAGE_SIZE}"
    res = await api_get(session, url, limiter, "Page count probe")
    if res is None:
        return None
    data = json.loads(res)
    total = data.get("totalCount")
    if not total:
        return None
    return (total + PAGE_SIZE - 1) // PAGE_SIZE, total


async def _fetch_rendition(session, site_record_id, limiter, kind, magic):
    url = f"{DECLARATION_URL}/{site_record_id}/{kind}"
    label = f"{kind.capitalize()} {site_record_id}"
    res = await api_get(session, url, limiter, label)
    if res is None:
        return None
    if not res.startswith(magic):
        log.warning(f"{label}: not a {kind} file ({len(res)} bytes)")
        return None
    return res


async def fetch_excel(session, site_record_id, limiter):
    return await _fetch_rendition(session, site_record_id, limiter, 'excel', XLSX_MAGIC)


async def fetch_pdf(session, site_record_id, limiter):
    return await _fetch_rendition(session, site_record_id, limiter, 'pdf', PDF_MAGIC)
