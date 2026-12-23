"""
Anichin API — Render.com version.
FastAPI + uvicorn, persistent process (beda dari serverless: browser & cookie bisa kept warm).

Strategi fetch (tiered):
1. curl_cffi impersonate Chrome  -> cepat, biasanya cukup kalau IP gak di-challenge
2. Playwright headless Chromium -> fallback kalau Cloudflare kasih JS challenge
   ("Just a moment..."); cookie cf_clearance dari browser disinkron ke session
  Requests biasa supaya subsequent request ikut lolos.
"""

import re
import base64
import asyncio
import time
from typing import Optional

try:
    from curl_cffi import requests as cf_requests
    HAS_CFFI = True
except ImportError:
    HAS_CFFI = False
    cf_requests = None

try:
    from playwright.async_api import async_playwright
    HAS_PLAYWRIGHT = True
except ImportError:
    HAS_PLAYWRIGHT = False
    async_playwright = None

import requests
from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.concurrency import run_in_threadpool

BASE = "https://anichin.moe"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,id;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Cache-Control": "max-age=0",
}

session = requests.Session()
session.headers.update(HEADERS)

cf_session = cf_requests.Session(impersonate="chrome") if HAS_CFFI else None
if cf_session is not None:
    cf_session.headers.update(HEADERS)

# Cache per-instance — di Render prosesnya persistent, jadi cache beneran kepake
CACHE: dict = {}
CACHE_TTL = 300

# Marker halaman challenge Cloudflare — kalau ketemu, dianggap BUKAN konten asli.
# Hanya marker yang spesifik challenge (bukan script CF yang ada di semua halaman).
CHALLENGE_MARKERS = [
    "Just a moment...",
    "Checking your browser",
    "Attention Required! | Cloudflare",
    "cf-browser-verification",
    "cdn-cgi/challenge-platform",
]


def _looks_like_challenge(html: str) -> bool:
    head = html[:4000]
    return any(m in head for m in CHALLENGE_MARKERS)

# --- Headless browser singleton (async, lazy start, reuse lintas request) ---
_pw = None
_browser = None
_browser_lock = asyncio.Lock()


async def _ensure_browser():
    global _pw, _browser
    if _browser is None:
        async with _browser_lock:
            if _browser is None:
                _pw = await async_playwright().start()
                _browser = await _pw.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--disable-blink-features=AutomationControlled",
                    ],
                )
    return _browser


async def _fetch_via_browser(url: str, params: Optional[dict] = None) -> str:
    """Render halaman pake headless Chromium (async) — nembus JS challenge Cloudflare."""
    browser = await _ensure_browser()
    context = browser.contexts[0] if browser.contexts else await browser.new_context(
        user_agent=HEADERS["User-Agent"],
        viewport={"width": 1366, "height": 768},
        locale="en-US",
        timezone_id="Asia/Makassar",
    )
    page = await context.new_page()
    # Stealth: samarkan flag otomasi biar CF gak nge-block headless
    await page.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
        Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
        window.chrome = {runtime: {}};
        const _gp = WebGLRenderingContext.prototype.getParameter;
        WebGLRenderingContext.prototype.getParameter = function(p) {
            if (p === 37445) return 'Intel Inc.';
            if (p === 37446) return 'Intel Iris OpenGL Engine';
            return _gp.call(this, p);
        };
    """)
    try:
        full_url = url
        if params:
            from urllib.parse import urlencode
            sep = "&" if "?" in url else "?"
            full_url = url + sep + urlencode(params)
        await page.goto(full_url, timeout=60000, wait_until="domcontentloaded")
        # Polling: tunggu challenge Cloudflare kelar (title berubah). JS challenge
        # bisa makan beberapa detik + redirect, jadi polling lebih tahan banting
        # daripada wait_for_function yang bisa keputus pas navigasi.
        for _ in range(12):
            try:
                title = await page.title()
            except Exception:
                title = ""
            if title and "Just a moment" not in title and "Attention Required" not in title:
                break
            await asyncio.sleep(3)
        # Pastikan halaman habis challenge kelar load
        try:
            await page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        html = await page.content()
        # Sync cookie cf_clearance ke session requests/curl_cffi biar request
        # berikutnya lewat tanpa render ulang
        for c in await context.cookies():
            try:
                session.cookies.set(c["name"], c["value"], domain=c.get("domain", ".anichin.moe"))
                if cf_session is not None:
                    cf_session.cookies.set(c["name"], c["value"])
            except Exception:
                pass
        return html
    finally:
        await page.close()


def _fetch_via_http(url: str, params: Optional[dict] = None):
    """Tier 1: curl_cffi/requests (sync, jalan di thread pool). Return (html, err)."""
    last_err = None
    for attempt in range(2):
        try:
            if HAS_CFFI and cf_session is not None:
                r = cf_session.get(url, params=params, timeout=15)
            else:
                r = session.get(url, params=params, timeout=15)
            if r.status_code == 200:
                if not _looks_like_challenge(r.text):
                    return r.text, None
                # 200 tapi isi halaman challenge — tier 1 gak akan nembus JS challenge
                last_err = "200 tapi halaman challenge Cloudflare"
                break
            if r.status_code in (403, 503, 429):
                last_err = f"HTTP {r.status_code}"
                time.sleep(0.5 * (attempt + 1))
                continue
            last_err = f"HTTP {r.status_code}"
        except Exception as e:
            last_err = str(e)
        time.sleep(0.3 * (attempt + 1))
    return None, last_err


async def fetch_html(url: str, params: Optional[dict] = None, ttl: int = CACHE_TTL) -> str:
    key = url + "|" + str(sorted((params or {}).items()))
    now = time.time()
    if key in CACHE:
        ts, data = CACHE[key]
        if now - ts < ttl:
            return data

    # Tier 1: HTTP cepet (sync, di thread pool biar gak blok event loop)
    html, err = await run_in_threadpool(_fetch_via_http, url, params)
    if html:
        CACHE[key] = (now, html)
        return html
    last_err = err

    # Tier 2: headless browser async (kalau tersedia)
    if HAS_PLAYWRIGHT:
        for attempt in range(2):
            try:
                html = await _fetch_via_browser(url, params)
                if html and len(html) > 500 and not _looks_like_challenge(html):
                    CACHE[key] = (now, html)
                    return html
                last_err = "browser: masih challenge / HTML kosong"
                await asyncio.sleep(1.0)
            except Exception as e:
                last_err = f"browser: {e}"
                break

    raise HTTPException(status_code=502, detail=f"Gagal ambil data dari anichin.moe: {last_err}")


# ---------- Parser ----------
ARTICLE_RE = re.compile(r"<article class=\"bs\".*?</article>", re.DOTALL)


def _abs(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    return url if url.startswith("http") else BASE + url


def parse_article(art: str) -> dict:
    d = {}
    m = re.search(r'href="(/[^"]+)"', art)
    d["slug"] = m.group(1).strip("/") if m else None
    d["url"] = _abs(m.group(1)) if m else None

    m = re.search(r"<h2 itemprop=\"headline\">([^<]+)</h2>", art)
    d["title"] = m.group(1).strip() if m else None

    m = re.search(r'<div class="typez ([^"]+)">', art)
    d["type"] = m.group(1).strip() if m else None

    m = re.search(r'<span class="epx">([^<]+)</span>', art)
    d["episode"] = m.group(1).strip() if m else None

    m = re.search(r'<img src="([^"]+)"', art)
    d["thumbnail"] = _abs(m.group(1)) if m else None

    m = re.search(r'<div class="status ([^"]+)">', art)
    d["status"] = m.group(1).strip() if m else None

    m = re.search(r'<div class="tt">([^<]+)<h2', art)
    d["series"] = m.group(1).strip() if m else None

    return d


def parse_listing(html: str) -> list:
    return [parse_article(a) for a in ARTICLE_RE.findall(html)]


def parse_anime(html: str, slug: str) -> dict:
    d = {"slug": slug, "url": f"{BASE}/{slug}/"}

    m = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.DOTALL)
    if m:
        d["title"] = re.sub(r"<[^>]+>", "", m.group(1)).strip()

    m = re.search(r'name="description" content="([^"]+)"', html)
    if not m:
        m = re.search(r'property="og:description" content="([^"]+)"', html)
    d["description"] = m.group(1).strip() if m else None

    m = re.search(r'property="og:image" content="([^"]+)"', html)
    d["thumbnail"] = _abs(m.group(1)) if m else None

    servers = []
    seen = set()

    def add_server(name: str, embed_url: str):
        if embed_url and embed_url not in seen:
            seen.add(embed_url)
            servers.append({"name": name.strip() or "Server", "embed_url": embed_url})

    for val, label in re.findall(
        r"<option[^>]*value=\"([A-Za-z0-9+/=]{20,})\"[^>]*>\s*([^<]*)", html
    ):
        try:
            decoded = base64.b64decode(val).decode("utf-8", "ignore")
        except Exception:
            continue
        name = label.strip() or "Server"
        for src in re.findall(r'src="([^"]+)"', decoded, re.I):
            add_server(name, src)

    m = re.search(r"<iframe[^>]*src=\"([^\"]+)\"", html)
    if m:
        add_server("Default", m.group(1))

    d["servers"] = servers

    genres = re.findall(r'href="(?:https://anichin\.moe)?/genres/([^"]+)"', html)
    d["genres"] = sorted(set(g.strip("/") for g in genres))

    return d


# ---------- App ----------
app = FastAPI(title="Anichin API", version="1.1.0", redirect_slashes=False)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
async def root():
    return {
        "name": "Anichin API",
        "source": BASE,
        "runtime": "render.com",
        "endpoints": {
            "latest": "/latest?page=1",
            "search": "/search?q=judul",
            "genres": "/genres",
            "genre": "/genre/{slug}?page=1",
            "series": "/series?page=1",
            "series_detail": "/series/{slug}",
            "anime_detail": "/anime/{slug}",
        },
    }


@app.get("/debug-html")
async def debug_html(url: str = BASE + "/"):
    html = await fetch_html(url)
    return {
        "len": len(html),
        "challenge": _looks_like_challenge(html),
        "articles": html.count('<article class="bs"'),
        "has_cffi": HAS_CFFI,
        "has_playwright": HAS_PLAYWRIGHT,
        "snippet": html[:300],
    }


@app.get("/debug-browser")
async def debug_browser(url: str = BASE + "/"):
    info = {"has_playwright": HAS_PLAYWRIGHT}
    try:
        html = await _fetch_via_browser(url)
        import re as _re
        m = _re.search(r"<title>(.*?)</title>", html, _re.DOTALL)
        info["len"] = len(html)
        info["challenge"] = _looks_like_challenge(html)
        info["title"] = m.group(1).strip()[:120] if m else None
        info["articles"] = html.count('<article class="bs"')
        # Analisis jenis challenge Cloudflare
        info["has_turnstile"] = "turnstile" in html.lower()
        info["has_checkbox"] = "checkbox" in html.lower()
        info["iframe_count"] = html.count("<iframe")
        info["challenge_scripts"] = _re.findall(
            r'src="([^"]*challenges\.cloudflare[^"]*)"', html
        )[:5]
        info["snippet"] = html[:1500]
    except Exception as e:
        info["error"] = str(e)
    return info


@app.get("/latest")
async def latest(page: int = Query(1, ge=1)):
    url = f"{BASE}/" if page == 1 else f"{BASE}/page/{page}/"
    html = await fetch_html(url)
    results = parse_listing(html)
    if not results and page > 1:
        raise HTTPException(404, f"Halaman {page} gak ketemu")
    return {"page": page, "count": len(results), "results": results}


@app.get("/search")
async def search(q: str = Query(..., min_length=1)):
    html = await fetch_html(BASE + "/", {"s": q})
    results = parse_listing(html)
    return {"query": q, "count": len(results), "results": results}


@app.get("/genres")
async def genres():
    html = await fetch_html(BASE + "/")
    slugs = re.findall(r'href="(?:https://anichin\.moe)?/genres/([^"]+)"', html)
    uniq = sorted(set(s.strip("/") for s in slugs))
    return {"count": len(uniq), "genres": uniq}


@app.get("/genre/{slug}")
async def genre(slug: str, page: int = Query(1, ge=1)):
    url = f"{BASE}/genres/{slug}/"
    if page > 1:
        url += f"page/{page}/"
    html = await fetch_html(url)
    results = parse_listing(html)
    if not results and page > 1:
        raise HTTPException(404, f"Halaman {page} genre '{slug}' gak ketemu")
    return {"genre": slug, "page": page, "count": len(results), "results": results}


@app.get("/series")
async def series(page: int = Query(1, ge=1), type: Optional[str] = None,
               status: Optional[str] = None, order: Optional[str] = None):
    url = f"{BASE}/anime/"
    params = {}
    if type:
        params["type"] = type
    if status:
        params["status"] = status
    if order:
        params["order"] = order
    if page > 1:
        url += f"page/{page}/"
    html = await fetch_html(url, params or None)
    results = parse_listing(html)
    return {"page": page, "count": len(results), "results": results}


@app.get("/series/{slug}")
async def series_detail(slug: str):
    slug = slug.strip("/")
    html = await fetch_html(f"{BASE}/anime/{slug}/")
    data = {"slug": slug, "url": f"{BASE}/anime/{slug}/"}

    m = re.search(r'<h2><a[^>]*data-jtitle="([^"]+)"[^>]*>', html)
    if m:
        data["title"] = m.group(1).strip()
    else:
        m = re.search(r'<h2><a[^>]*>([^<]+)</a></h2>', html)
        data["title"] = m.group(1).strip() if m else None

    m = re.search(r'<div class="info">.*?<h2>.*?</h2>\s*<p>(.*?)</p>', html, re.DOTALL)
    if m:
        desc = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        data["description"] = desc[:500] if desc else None

    m = re.search(r'<img[^>]+class="[^"]*ts-post-image[^"]*"[^>]+src="([^"]+)"', html)
    if not m:
        m = re.search(r'style="background:url\([^)]*?([\'"]?)([^\'")]+\.(?:webp|jpg|png))[\'"]?\)', html)
    data["thumbnail"] = _abs(m.group(1)) if m else None

    genres = re.findall(r'href="(?:https://anichin\.moe)?/genres/([^"]+)"', html)
    data["genres"] = sorted(set(g.strip("/") for g in genres))

    eps = []
    seen = set()
    for u, t in re.findall(r'href="(/[a-z0-9-]+-episode-[^"]*/)"[^>]*title="([^"]*)"', html):
        if u not in seen:
            seen.add(u)
            eps.append({"url": _abs(u), "title": t})
    if not eps:
        for u in re.findall(r'href="(/[a-z0-9-]+-episode-[^"]*/)"', html):
            if u not in seen:
                seen.add(u)
                eps.append({"url": _abs(u), "title": None})
    data["episodes"] = eps
    data["episode_count"] = len(eps)
    return data


@app.get("/anime/{slug}")
async def anime(slug: str):
    slug = slug.strip("/")
    html = await fetch_html(f"{BASE}/{slug}/")
    data = parse_anime(html, slug)
    if not data.get("title") and not data.get("servers"):
        raise HTTPException(404, f"Anime '{slug}' gak ketemu")
    return data


if __name__ == "__main__":
    import os
    import uvicorn

    port = int(os.environ.get("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)