import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import requests as req_lib
import yt_dlp
from flask import Flask, jsonify, request, send_file

# ── ffmpeg ─────────────────────────────────────────────────────────────────────
try:
    import imageio_ffmpeg

    _ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
    os.environ["PATH"] = (
        os.path.dirname(_ffmpeg_exe) + os.pathsep + os.environ.get("PATH", "")
    )
    print(f"[ffmpeg] ✅ {_ffmpeg_exe}")
except Exception as e:
    print(f"[ffmpeg] ⚠️ {e}")

# ── Node.js ────────────────────────────────────────────────────────────────────
_node_exe = shutil.which("node") or shutil.which("node.exe")
if not _node_exe:
    for _p in [
        r"C:\Program Files\nodejs\node.exe",
        r"C:\Program Files (x86)\nodejs\node.exe",
        os.path.expanduser(r"~\AppData\Roaming\nvm\current\node.exe"),
        os.path.expanduser(r"~\AppData\Local\Programs\nodejs\node.exe"),
    ]:
        if os.path.exists(_p):
            _node_exe = _p
            break

if _node_exe:
    os.environ["PATH"] = (
        os.path.dirname(_node_exe) + os.pathsep + os.environ.get("PATH", "")
    )
    print(f"[node] ✅ {_node_exe}")
else:
    print("[node] ⚠️ Not found — JS challenge solving will fail")

from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

app = Flask(__name__)
API_SECRET = os.environ.get("API_SECRET", "")

# Only allow requests from your frontend domain
CORS(
    app,
    origins=[
        "https://dzagent.app",
        "https://www.dzagent.app",
    ],
)

# Rate limiting — 30 requests per hour per IP
limiter = Limiter(
    get_remote_address, app=app, default_limits=["30 per hour"], storage_uri="memory://"
)


# ══════════════════════════════════════════════════════════════════════════════
# PROXY MANAGER
# ══════════════════════════════════════════════════════════════════════════════

_PROXY_RAW = os.environ.get("YTDLP_PROXY", "")
_PROXY_LIST_RAW = os.environ.get("YTDLP_PROXY_LIST", "")


def _parse_proxy_list() -> list[str]:
    proxies = []
    if _PROXY_LIST_RAW:
        for entry in _PROXY_LIST_RAW.split(","):
            entry = entry.strip()
            if not entry:
                continue
            parts = entry.split(":")
            if len(parts) == 4:
                host, port, password, username = parts
                formatted = f"http://{password}:{username}@{host}:{port}"
                proxies.append(formatted)
                print(f"[proxy] Parsed → {formatted[:60]}")
            else:
                proxies.append(entry)
    if _PROXY_RAW and _PROXY_RAW not in proxies:
        proxies.append(_PROXY_RAW)
    return proxies


class ProxyManager:
    def __init__(self):
        self._proxies = _parse_proxy_list()
        self._index = 0
        self._lock = threading.Lock()
        if self._proxies:
            print(f"[proxy] {len(self._proxies)} proxies loaded")
            for i, p in enumerate(self._proxies):
                print(f"[proxy]   [{i}] {p[:60]}")
        else:
            print("[proxy] No proxies configured")

    def current(self) -> str:
        with self._lock:
            if not self._proxies:
                return ""
            for _ in range(len(self._proxies)):
                p = self._proxies[self._index % len(self._proxies)]
                with _proxy_failures_lock:
                    if _proxy_failures.get(p, 0) < _PROXY_DEAD_THRESHOLD:
                        return p
                self._index = (self._index + 1) % len(self._proxies)
            return self._proxies[0]  # all dead, return first as fallback

    def rotate(self) -> str:
        with self._lock:
            if not self._proxies:
                return ""
            self._index = (self._index + 1) % len(self._proxies)
            new = self._proxies[self._index]
            print(f"[proxy] Rotated → [{self._index}] {new[:60]}")
            return new

    def has_proxies(self) -> bool:
        return len(self._proxies) > 0

    def record_failure(self, proxy: str):
        if not proxy:
            return
        with _proxy_failures_lock:
            _proxy_failures[proxy] = _proxy_failures.get(proxy, 0) + 1
            count = _proxy_failures[proxy]
            if count >= _PROXY_DEAD_THRESHOLD:
                print(f"[proxy] 💀 {proxy[:50]} marked dead ({count} failures)")

    def record_success(self, proxy: str):
        if not proxy:
            return
        with _proxy_failures_lock:
            if _proxy_failures.get(proxy, 0) > 0:
                print(f"[proxy] ✅ {proxy[:50]} recovered")
            _proxy_failures[proxy] = 0


_proxy_failures: dict[str, int] = {}
_proxy_failures_lock = threading.Lock()
_PROXY_DEAD_THRESHOLD = 5
_proxy_manager = ProxyManager()


# ══════════════════════════════════════════════════════════════════════════════
# COOKIE MANAGEMENT
# ══════════════════════════

_cookie_path_cache: dict[str, str | None] = {}
_cookie_freshness_cache: dict[str, tuple[bool, float]] = {}
_cookie_cache_lock = threading.Lock()

# Track how many consecutive bot-check failures we've seen per cookie file
# so we can emit escalating warnings without spamming logs every request.
_bot_fail_counts: dict[str, int] = {}
_bot_fail_lock = threading.Lock()

# ── PO TOKEN CACHE ─────────────────────────────────────────────────────────────
_po_token_cache: dict[str, tuple[str, str, float]] = {}
_po_lock = threading.Lock()
_po_token_generator_available: bool | None = None  # None = not yet checked


def _check_po_generator() -> bool:
    global _po_token_generator_available
    if _po_token_generator_available is not None:
        return _po_token_generator_available
    found = bool(shutil.which("youtube-po-token-generator"))
    if found:
        try:
            r = subprocess.run(
                ["youtube-po-token-generator"],
                capture_output=True,
                text=True,
                timeout=30,  # ← was 8
            )
            json.loads(r.stdout)
            print(f"[po-token] ✅ found and working")
        except Exception:
            print(f"[po-token] ❌ found but non-functional — disabling")
            found = False
    else:
        print(f"[po-token] ❌ not found — skipping PO tokens")
    _po_token_generator_available = found
    return found


_po_token_broken = False  # module-level flag


def _get_po_token(proxy: str = "") -> tuple[str, str]:
    global _po_token_broken
    if _po_token_broken:
        return "", ""
    if not _check_po_generator():
        return "", ""

    now = time.time()
    key = proxy or "direct"
    with _po_lock:
        cached = _po_token_cache.get(key)
        if cached and now < cached[2]:
            return cached[0], cached[1]

    # Run in background thread with short timeout so we never block a request
    result_holder: list = []

    def _run():
        try:
            env = os.environ.copy()
            if proxy:
                env["HTTPS_PROXY"] = proxy
                env["HTTP_PROXY"] = proxy
            r = subprocess.run(
                ["youtube-po-token-generator"],
                capture_output=True,
                text=True,
                timeout=15,
                env=env,
            )
            data = json.loads(r.stdout)
            result_holder.append((data.get("poToken", ""), data.get("visitorData", "")))
        except Exception as e:
            print(f"[po-token] ❌ {e}")
            result_holder.append(("", ""))

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    # t.join(timeout=12)  # wait max 12s, then give up
    t.join(timeout=25)  # fail fast, don't block requests

    if not result_holder:
        print("[po-token] ⏱ timed out repeatedly — disabling for this session")
        _po_token_broken = True
        return "", ""

    token, visitor = result_holder[0]
    if token:
        with _po_lock:
            _po_token_cache[key] = (token, visitor, now + 21600)
        print(f"[po-token] ✅ cached for proxy={key[:40]}")
    return token, visitor


_YT_SESSION_KEYS = {"SAPISID", "__Secure-3PAPISID", "LOGIN_INFO", "SID", "HSID"}


def _check_cookie_freshness(cookie_path: str) -> bool:
    now = time.time()
    with _cookie_cache_lock:
        cached = _cookie_freshness_cache.get(cookie_path)
        if cached and (now - cached[1]) < 300:
            return cached[0]
    result = _do_check_cookie_freshness(cookie_path)
    with _cookie_cache_lock:
        _cookie_freshness_cache[cookie_path] = (result, now)
    return result


def _invalidate_cookie_cache(cookie_path: str):
    """Force re-validation next time (call after detecting a bot check)."""
    with _cookie_cache_lock:
        _cookie_freshness_cache.pop(cookie_path, None)


def _do_check_cookie_freshness(cookie_path: str) -> bool:
    if not cookie_path or not os.path.exists(cookie_path):
        return False
    now = time.time()
    found = 0
    expired = 0
    try:
        with open(cookie_path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) != 7:
                    continue
                domain, _, _, _, expiry_str, name, _ = parts
                if "youtube.com" not in domain and "google.com" not in domain:
                    continue
                if name not in _YT_SESSION_KEYS:
                    continue
                found += 1
                try:
                    expiry = int(expiry_str)
                    if expiry != 0 and expiry < now:
                        expired += 1
                except ValueError:
                    pass
        if found == 0:
            print("[cookies] ⚠️  No YouTube session cookies found in file")
            return False
        if expired == found:
            print(f"[cookies] ❌ All {found} session cookies are EXPIRED")
            return False
        print(f"[cookies] ✅ {found - expired}/{found} session cookies valid")
        return True
    except Exception as e:
        print(f"[cookies] ⚠️  Could not validate cookies: {e}")
        return False


def _get_cookie_path(platform: str) -> str | None:
    with _cookie_cache_lock:
        if platform in _cookie_path_cache:
            return _cookie_path_cache[platform]
    result = _resolve_cookie_path(platform)
    with _cookie_cache_lock:
        _cookie_path_cache[platform] = result
    return result


def _resolve_cookie_path(platform: str) -> str | None:
    # Check Render secret file location first — copy to /tmp since /etc/secrets is read-only
    secret_path = f"/etc/secrets/{platform}_cookies.txt"
    if os.path.exists(secret_path):
        tmp_copy = f"/tmp/{platform}_cookies_secret.txt"
        shutil.copy2(secret_path, tmp_copy)
        print(f"[cookies] ✅ secret file copied → {tmp_copy}")
        return tmp_copy

    local = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), f"{platform}_cookies.txt"
    )
    if os.path.exists(local):
        print(f"[cookies] ✅ local {platform}_cookies.txt")
        return local
    env_key = "YOUTUBE_COOKIES" if platform == "youtube" else "INSTAGRAM_COOKIES"
    raw = os.environ.get(env_key, "")
    if not raw.strip():
        print(f"[cookies] ⚠️ no cookies for {platform}")
        return None
    content = raw
    try:
        content = (
            raw.encode("utf-8")
            .decode("unicode_escape")
            .encode("latin-1")
            .decode("utf-8")
        )
    except Exception:
        pass
    content = content.replace("\\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    lines = [l for l in content.split("\n") if l.strip() and not l.startswith("#")]
    valid = [l for l in lines if len(l.split("\t")) == 7]
    print(f"[cookies] {env_key}: {len(lines)} lines, {len(valid)} valid (7-col)")
    if not valid:
        print(f"[cookies] ❌ No valid cookie lines — skipping")
        return None
    tmp = tempfile.NamedTemporaryFile(
        mode="w",
        suffix=".txt",
        delete=False,
        prefix=f"{platform}_cookies_",
        newline="\n",
    )
    tmp.write(content)
    tmp.flush()
    tmp.close()
    print(f"[cookies] ✅ {len(valid)} cookies written → {tmp.name}")
    return tmp.name


# ══════════════════════════════════════════════════════════════════════════════
# BOT-CHECK DETECTION & TRACKING
# ══════════════════════════════════════════════════════════════════════════════

# Error substrings that confirm YouTube served us a bot/consent check.
# Ordered from most to least specific.
_BOT_PATTERNS = [
    "sign in to confirm",
    "confirm you're not a bot",
    "bot check",
    "please sign in",
    "requires authentication",
    "age-restricted",
    "precondition check",
    "nsig",
    "429",
    "too many requests",
]

# Errors that are definitely NOT a bot check and should not trigger cookie advice.
_HARD_ERRORS = [
    "private video",
    "video is private",
    "copyright",
    "not available in your country",
    "removed by",
]


def _is_bot_check(msg: str) -> bool:
    m = msg.lower()
    if any(p in m for p in _HARD_ERRORS):
        return False
    return any(p in m for p in _BOT_PATTERNS)


def _is_proxy_error(msg: str) -> bool:
    m = msg.lower()
    return any(
        x in m
        for x in [
            "407",
            "proxy authentication",
            "tunnel connection failed",
            "unable to connect to proxy",
            "proxyerror",
            "proxy error",
        ]
    )


def _record_bot_check(cookie_path: str | None):
    """
    Increment the consecutive bot-check counter for this cookie file.
    Invalidates the freshness cache so the next request re-validates.
    Logs a clear, actionable message with escalating severity.
    """
    key = cookie_path or "__no_cookies__"
    with _bot_fail_lock:
        _bot_fail_counts[key] = _bot_fail_counts.get(key, 0) + 1
        count = _bot_fail_counts[key]

    if cookie_path:
        _invalidate_cookie_cache(cookie_path)

    if count == 1:
        print(
            "[bot-check] ⚠️  YouTube served a bot/consent challenge. "
            "If this persists, re-export cookies from a fresh browser session."
        )
    elif count == 3:
        print(
            "[bot-check] ❌ 3 consecutive bot checks. Cookies are likely stale. "
            "ACTION REQUIRED: re-export youtube_cookies.txt from Chrome/Firefox "
            "while logged in to YouTube, then restart the server."
        )
    elif count >= 5 and count % 5 == 0:
        print(
            f"[bot-check] 🚨 {count} consecutive bot checks. "
            "All clients are being blocked. Check your IP reputation / proxy health."
        )


def _reset_bot_check_counter(cookie_path: str | None):
    """Call on a successful extraction to reset the failure streak."""
    key = cookie_path or "__no_cookies__"
    with _bot_fail_lock:
        if _bot_fail_counts.get(key, 0) > 0:
            print(f"[bot-check] ✅ Successful extraction — counter reset.")
            _bot_fail_counts[key] = 0


# ══════════════════════════════════════════════════════════════════════════════
# YT-DLP BASE OPTIONS
# ══════════════════════════════════════════════════════════════════════════════

_UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
_UA_IOS = "com.google.ios.youtube/19.29.1 CFNetwork/1490.0.4 Darwin/23.2.0"
_UA_ANDROID = (
    "com.google.android.youtube/19.29.37 (Linux; U; Android 13; en_US; Pixel 7) gzip"
)
_UA_TV = "Mozilla/5.0 (SMART-TV; Linux; Tizen 6.0) AppleWebKit/538.1"


def _base_opts(download: bool = False, proxy: str = "") -> dict:
    opts: dict = {
        "quiet": True,
        "no_warnings": False,
        "noplaylist": False,
        "nocheckcertificate": False,
        "retries": 5 if download else 3,
        "fragment_retries": 5 if download else 2,
        # "socket_timeout": 30 if download else 15,
        # "socket_timeout": 120 if download else 15,  # Increased to 120s
        "socket_timeout": 180 if download else 15,  # ← Change 120 to 180
        "http_chunk_size": 10 * 1024 * 1024,  # 10 MB chunks for large files
    }
    if _node_exe:  # ← YE WAPAS DAL
        opts["js_runtimes"] = {"node": {"path": _node_exe}}  # ← YE WAPAS DAL
        opts["remote_components"] = ["ejs:github"]  # npm nahi, sirf github
    p = proxy or _proxy_manager.current()
    if p:
        opts["proxy"] = p
    return opts


# ══════════════════════════════════════════════════════════════════════════════
# YOUTUBE CLIENT CHAIN
#
# Ordered from least likely to trigger a bot-check to most:
#   1. tv_embedded  — TV/smart-TV client; no JS, rarely challenged
#   2. ios          — mobile client; cookie-free, good success rate
#   3. android      — mobile client; occasionally needs cookies for 18+
#   4. web_embedded — embedded player; lower bot-check rate than plain web
#   5. web          — last resort; highest capability but most challenged
#
# (client, skip_protos, use_cookies, ua)
# ══════════════════════════════════════════════════════════════════════════════

_last_success: dict = {"proxy_index": 0, "client": "android"}
_last_success_lock = threading.Lock()

_YT_CLIENT_CHAIN = [
    ("android_testsuite", [], False, _UA_ANDROID),  # best cookieless
    ("tv_embedded", [], False, _UA_TV),  # you have _UA_TV but never use it
    ("ios", [], False, _UA_IOS),
    ("android", [], False, _UA_ANDROID),
    ("mweb", [], False, _UA_IOS),
    ("web_embedded", [], True, _UA_DESKTOP),
    ("web", [], True, _UA_DESKTOP),
]


def _yt_opts_for_client(
    client: str,
    skip_protos: list,
    use_cookies: bool,
    ua: str,
    extra: dict = {},
    download: bool = False,
    proxy: str = "",
) -> dict:
    opts = _base_opts(download, proxy)
    ea: dict = {"player_client": [client]}
    if skip_protos:
        ea["skip"] = skip_protos

    # Inject PO token — helps bypass bot checks without needing fresh cookies
    po_token, visitor_data = _get_po_token(proxy)
    if po_token:
        ea["po_token"] = [f"web+{po_token}"]
    if visitor_data:
        ea["visitor_data"] = [visitor_data]

    opts.update(
        {
            "extractor_args": {"youtube": ea},
            "http_headers": {"User-Agent": ua},
            "geo_bypass": True,
            "geo_bypass_country": "US",
        }
    )
    opts.update(extra)

    if use_cookies:
        cp = _get_cookie_path("youtube")
        if cp:
            opts["cookiefile"] = cp
            # dl_opts["cookiesfrombrowser"] = ("chrome",)

    return opts


# ══════════════════════════════════════════════════════════════════════════════
# MAIN YOUTUBE EXTRACTOR — with bot-check tracking
# ══════════════════════════════════════════════════════════════════════════════


def _extract_yt(url: str, extra: dict = {}, download: bool = False):
    """
    Try each client in _YT_CLIENT_CHAIN.
    - Starts from last known working proxy+client combo.
    - On bot-check errors: record the failure, try the next client.
    - On proxy errors: rotate the proxy and retry all clients.
    - On hard errors (private, copyright): re-raise immediately.
    - Resets the bot-check counter on any success.
    """

    max_proxy_retries = (
        max(1, len(_proxy_manager._proxies)) if _proxy_manager.has_proxies() else 1
    )
    last_exc = None
    cookie_path = _get_cookie_path("youtube")

    # Start from last known good proxy
    with _last_success_lock:
        _proxy_manager._index = _last_success["proxy_index"]
        preferred_client = _last_success["client"]

    # Reorder chain to try preferred client first
    chain = sorted(_YT_CLIENT_CHAIN, key=lambda c: 0 if c[0] == preferred_client else 1)

    for proxy_attempt in range(max_proxy_retries):
        current_proxy = _proxy_manager.current()
        if proxy_attempt > 0:
            print(
                f"[yt-dlp] Proxy attempt {proxy_attempt + 1}/{max_proxy_retries} "
                f"→ {current_proxy[:50] or 'direct'}"
            )

        # for client, skip_protos, use_cookies, ua in _YT_CLIENT_CHAIN:
        for client, skip_protos, use_cookies, ua in chain:
            try:
                print(f"[yt-dlp] Trying client={client}")
                opts = _yt_opts_for_client(
                    client,
                    skip_protos,
                    use_cookies,
                    ua,
                    extra,
                    download,
                    proxy=current_proxy,
                )
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=download)

                if not info:
                    print(f"[yt-dlp] ⚠️  client={client} returned None")
                    continue

                # Validate we actually got playable formats
                fmts = info.get("formats") or []
                has_real = any(
                    f.get("url") and f.get("vcodec", "none") != "none" for f in fmts
                ) or (not fmts and info.get("url"))

                if download or has_real or info.get("url"):
                    print(f"[yt-dlp] ✅ client={client}")
                    _reset_bot_check_counter(cookie_path)
                    _proxy_manager.record_success(current_proxy)
                    with _last_success_lock:
                        _last_success["proxy_index"] = _proxy_manager._index
                        _last_success["client"] = client
                    return info, client

                print(f"[yt-dlp] ⚠️  client={client} — no real formats, skipping")

            except yt_dlp.utils.DownloadError as e:
                msg = str(e)
                print(f"[yt-dlp] ❌ client={client}: {msg[:160]}")
                last_exc = e

                if _is_proxy_error(msg):
                    print("[yt-dlp] 🔄 Proxy error — rotating and retrying all clients")
                    _proxy_manager.rotate()
                    break  # → retry outer loop with new proxy

                if _is_bot_check(msg):
                    _record_bot_check(cookie_path)
                    _proxy_manager.record_failure(current_proxy)
                    with _po_lock:
                        _po_token_cache.pop(current_proxy or "direct", None)
                    # ← REMOVE the rotate lines, just continue to next client
                    continue

                # Hard errors: propagate immediately
                msg_l = msg.lower()
                if any(p in msg_l for p in ["private", "copyright", "removed by"]):
                    raise

                continue

            except Exception as e:
                msg = str(e)
                print(f"[yt-dlp] ❌ client={client} unexpected: {msg[:120]}")
                last_exc = e
                if _is_proxy_error(msg):
                    print("[yt-dlp] 🔄 Proxy error — rotating and retrying all clients")
                    _proxy_manager.rotate()
                    break
                continue
        else:
            # Inner loop exhausted without a proxy-rotate break → no point
            # trying the same clients with the same proxy again.
            break

    raise last_exc or yt_dlp.utils.DownloadError(
        "All clients and proxies failed — YouTube may be rate-limiting this IP. "
        "Re-export cookies or rotate your proxy."
    )


# ══════════════════════════════════════════════════════════════════════════════
# INSTAGRAM
# ══════════════════════════════════════════════════════════════════════════════

_IG_DL_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15"
    ),
    "Referer": "https://www.instagram.com/",
}


def _ig_opts(extra: dict = {}, proxy: str = "") -> dict:
    p = proxy or _proxy_manager.current()
    opts = _base_opts(download=bool(extra), proxy=p)
    opts.update({"http_headers": {"User-Agent": _IG_DL_HEADERS["User-Agent"]}})
    if p:
        opts["proxy"] = p
    opts.update(extra)
    cp = _get_cookie_path("instagram")
    if cp:
        opts["cookiefile"] = cp
    return opts


def _ig_download_image(img_url: str, timeout: int = 30) -> tuple[bytes, str]:
    r = req_lib.get(img_url, headers=_IG_DL_HEADERS, timeout=timeout)
    r.raise_for_status()
    ct = r.headers.get("Content-Type", "image/jpeg")
    ext = "png" if "png" in ct else "webp" if "webp" in ct else "jpg"
    return r.content, ext


def _ig_best_image_url(entry: dict) -> str:
    thumbs = entry.get("thumbnails") or []
    if thumbs:
        best = sorted(thumbs, key=lambda t: t.get("preference", 0) or 0)[-1]
        url = best.get("url", "")
        if url:
            return url
    return entry.get("url") or entry.get("thumbnail", "")


def _ig_classify(info: dict) -> str:
    entries = info.get("entries") or []
    if entries:
        return "carousel"
    if info.get("_type") == "playlist":
        return "carousel"
    # Also check if it's a multi-media post by looking at the URL pattern
    if info.get("webpage_url", "").count("/p/") > 0 and not info.get("formats"):
        return "carousel"
    fmts = info.get("formats") or []
    # Check vcodec
    has_vid = any((f.get("vcodec") or "none") != "none" for f in fmts if f.get("url"))
    if has_vid:
        return "video"
    # Fallback: if any format has a video extension, treat as video
    video_exts = {"mp4", "mov", "webm", "mkv", "m4v"}
    has_vid_ext = any(f.get("ext", "") in video_exts for f in fmts if f.get("url"))
    if has_vid_ext:
        return "video"
    # Fallback: if top-level url looks like a video
    top_url = info.get("url", "")
    if any(ext in top_url for ext in [".mp4", ".mov", ".webm"]):
        return "video"
    # Fallback: check _type field
    if info.get("_type") == "video":
        return "video"
    return "image"


def _ig_extract_with_rotation(url: str, download: bool = False, extra: dict = {}):
    last_exc = None
    cp = _get_cookie_path("instagram")

    # Each attempt uses different options to work around Instagram's blocks
    strategies = [
        # Strategy 1: allow playlist (Instagram posts are playlists)
        {"noplaylist": False},
        # Strategy 2: different UA
        {
            "noplaylist": False,
            "http_headers": {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"
            },
        },
        # Strategy 3: no extractor args
        {"noplaylist": False, "extractor_args": {}},
        # Strategy 4: default fallback
        {"noplaylist": True},
    ]
    for i, strategy_opts in enumerate(strategies):
        current_proxy = _proxy_manager.current()
        try:
            print(f"[IG] Trying strategy {i + 1}/4")
            opts = _base_opts(download=download, proxy=current_proxy)
            opts["http_headers"] = {
                "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15"
            }
            opts.update(strategy_opts)
            opts.update(extra)
            if cp:
                opts["cookiefile"] = cp
                # opts["cookiesfrombrowser"] = ("chrome",)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=download)
            if info:
                print(f"[IG] ✅ strategy {i + 1} worked")
                return info
        except Exception as e:
            msg = str(e)
            last_exc = e
            print(f"[IG] ❌ strategy {i + 1}: {msg[:120]}")
            if _is_proxy_error(msg):
                _proxy_manager.rotate()
            if "login" in msg.lower() or "private" in msg.lower():
                raise
            # For carousel posts, "no video formats" is expected on image slides
            # Don't treat this as a fatal error — let instagram_post handle it
            if "no video formats" in msg.lower():
                # Image-only carousel — yt-dlp can't handle these.
                # Return a minimal info dict; instagram_post will call
                # _ig_scrape_carousel_images to get the actual image URLs.
                print(f"[IG] image-only carousel detected — handing off to scraper")
                return {
                    "_type": "playlist",
                    "entries": [],
                    "title": "",
                    "webpage_url": url,
                    "uploader": "",
                }
            continue

    raise last_exc or Exception("All Instagram strategies failed")


# ══════════════════════════════════════════════════════════════════════════════
# SHARED HELPERS
# ══════════════════════════════════════════════════════════════════════════════


def check_auth():
    """Require a configured server-side secret, supplied only in a header."""
    token = request.headers.get("x-api-secret", "")
    return bool(API_SECRET and token and hmac.compare_digest(token, API_SECRET))


_ALLOWED_MEDIA_HOSTS = {
    "youtube": ("youtube.com", "youtu.be", "youtube-nocookie.com"),
    "instagram": ("instagram.com", "instagr.am"),
    "pinterest": ("pinterest.com", "pin.it"),
    "tiktok": ("tiktok.com",),
    "facebook": ("facebook.com", "fb.watch", "fb.com"),
}


def _valid_media_url(url: str, platform: str) -> bool:
    """Reject non-HTTPS, credentialed, IP-literal and off-platform URLs."""
    if not isinstance(url, str) or not url or len(url) > 4096:
        return False
    try:
        parsed = urlsplit(url.strip())
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            return False
        if parsed.username or parsed.password or parsed.port not in (None, 443):
            return False
        host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        try:
            ipaddress.ip_address(host)
            return False
        except ValueError:
            pass
        if host in {"localhost", "localhost.localdomain"} or "." not in host:
            return False
        roots = _ALLOWED_MEDIA_HOSTS.get(platform, ())
        return any(host == root or host.endswith("." + root) for root in roots)
    except (ValueError, UnicodeError):
        return False


@app.before_request
def _protect_api_routes():
    if request.endpoint in (None, "health"):
        return None
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        url = data.get("url") if isinstance(data, dict) else None
        platform = request.path.strip("/").split("/", 1)[0].lower()
        if not _valid_media_url(url, platform):
            return jsonify({
                "error": "A valid public HTTPS URL from the supported platform is required",
                "reason": "invalid_url",
            }), 400
    return None


def _resolve_platform_short_url(url: str, platform: str, headers: dict | None = None) -> str:
    """Follow only HTTPS redirects that remain on the same approved platform."""
    current = url
    for _ in range(5):
        if not _valid_media_url(current, platform):
            raise ValueError("Short-link redirect left the approved platform")
        response = req_lib.head(
            current,
            allow_redirects=False,
            timeout=10,
            headers=headers or {},
        )
        if response.status_code not in (301, 302, 303, 307, 308):
            return current
        location = response.headers.get("Location")
        if not location:
            return current
        target = urljoin(current, location)
        if not _valid_media_url(target, platform):
            raise ValueError("Short-link redirect left the approved platform")
        current = target
    raise ValueError("Too many short-link redirects")


def sanitize(name: str) -> str:
    return (
        "".join(c for c in (name or "") if c.isalnum() or c in " _-").strip() or "media"
    )


def cleanup(path: str):
    def _rm():
        try:
            shutil.rmtree(path, ignore_errors=True)
        except Exception:
            pass

    threading.Thread(target=_rm, daemon=True).start()


def send_temp_file(path: str, temp_dir: str, mimetype: str, download_name: str):
    """Keep the temporary file alive until the streamed response is closed."""
    response = send_file(
        open(path, "rb"),
        mimetype=mimetype,
        as_attachment=True,
        download_name=download_name,
    )
    response.call_on_close(lambda: cleanup(temp_dir))
    return response


def find_file(folder: str, ext: str):
    for f in os.listdir(folder):
        if f.lower().endswith(f".{ext}"):
            return os.path.join(folder, f)
    for f in os.listdir(folder):
        p = os.path.join(folder, f)
        if os.path.isfile(p):
            return p
    return None


def build_formats(info: dict) -> list:
    fmts = info.get("formats") or []
    if not fmts and info.get("url"):
        return [{"quality": "auto", "ext": info.get("ext", "mp4"), "url": info["url"]}]
    out, seen = [], set()
    for f in fmts:
        h, url = f.get("height"), f.get("url")
        if not h or not url:
            continue
        label = f"{h}p"
        if label in seen:
            continue
        seen.add(label)
        out.append({"quality": label, "ext": f.get("ext", "mp4"), "url": url})
    return sorted(out, key=lambda x: int(x["quality"][:-1]), reverse=True)


HEIGHT_MAP = {
    "2160p": 2160,
    "1440p": 1440,
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
    "360p": 360,
    "240p": 240,
    "144p": 144,
}

_info_cache: dict[str, tuple[dict, float]] = {}
_INFO_CACHE_TTL = 300  # 5 minutes


def _cached_extract_info(url: str):
    now = time.time()
    cached = _info_cache.get(url)
    if cached and (now - cached[1]) < _INFO_CACHE_TTL:
        print(f"[cache] ✅ hit for {url[:60]}")
        return cached[0]
    info, client = _extract_yt(url, download=False)
    result = {"info": info, "client": client}
    _info_cache[url] = (result, now)
    if len(_info_cache) > 500:
        oldest = sorted(_info_cache, key=lambda k: _info_cache[k][1])[:100]
        for k in oldest:
            _info_cache.pop(k, None)
    return result


def yt_err(msg: str):
    """
    Map a yt-dlp error string to a clean HTTP response.
    Includes a machine-readable 'reason' code so clients can act on it.
    """
    print(f"[ERROR] {msg}")
    m = msg.lower()

    # Bot / auth check — most actionable, so check first
    if _is_bot_check(msg):
        cookie_path = _get_cookie_path("youtube")
        fresh = _check_cookie_freshness(cookie_path) if cookie_path else False
        if not fresh:
            detail = (
                "YouTube cookies are missing or expired. "
                "Re-export youtube_cookies.txt from a logged-in browser session."
            )
        else:
            detail = (
                "YouTube served a bot/consent challenge. "
                "Your cookies may be fresh but your IP is flagged — "
                "consider rotating your proxy or waiting before retrying."
            )
        return (
            jsonify(
                {
                    "error": "YouTube bot / consent check triggered",
                    "reason": "bot_check",
                    "detail": detail,
                }
            ),
            403,
        )

    if "private" in m:
        return jsonify({"error": "Video is private", "reason": "private"}), 403
    if "age" in m and "restrict" in m:
        return (
            jsonify({"error": "Age-restricted video", "reason": "age_restricted"}),
            403,
        )
    if "not available" in m:
        return (
            jsonify({"error": "Not available in this region", "reason": "geo_blocked"}),
            404,
        )
    if "copyright" in m:
        return jsonify({"error": "Blocked by copyright", "reason": "copyright"}), 403
    if "429" in m or "too many requests" in m:
        return (
            jsonify(
                {
                    "error": "Rate limited by YouTube",
                    "reason": "rate_limited",
                    "detail": "Too many requests from this IP. Wait a few minutes or rotate your proxy.",
                }
            ),
            429,
        )
    if "format" in m and "available" in m:
        return (
            jsonify({"error": "No downloadable formats", "reason": "no_formats"}),
            404,
        )

    return jsonify({"error": f"yt-dlp: {msg[:400]}", "reason": "unknown"}), 500


# ══════════════════════════════════════════════════════════════════════════════
# HEALTH
# ══════════════════════════════════════════════════════════════════════════════


@app.route("/", methods=["GET"])
def health():
    # Public, minimal health response; never expose runtime configuration.
    return jsonify({"status": "ok"})


# ══════════════════════════════════════════════════════════════════════════════
# NEW: /youtube/cookie-status  — operational dashboard endpoint
# ══════════════════════════════════════════════════════════════════════════════


@app.route("/youtube/cookie-status", methods=["GET"])
def youtube_cookie_status():
    """
    Returns a detailed cookie health report so operators can monitor without
    grepping logs.  No auth required (non-sensitive info).
    """
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    cookie_path = _get_cookie_path("youtube")
    if not cookie_path:
        return jsonify(
            {
                "configured": False,
                "fresh": False,
                "message": "No YouTube cookies configured. Set YOUTUBE_COOKIES env var "
                "or place youtube_cookies.txt next to app.py.",
                "action": "Export cookies from Chrome/Firefox using a browser extension "
                "such as 'Get cookies.txt LOCALLY' while logged in to YouTube.",
            }
        )

    fresh = _check_cookie_freshness(cookie_path)
    with _bot_fail_lock:
        key = cookie_path
        fail_count = _bot_fail_counts.get(key, 0)

    # Parse basic stats from the file
    session_found = 0
    session_valid = 0
    earliest_expiry: int | None = None
    now = time.time()

    try:
        with open(cookie_path, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) != 7:
                    continue
                domain, _, _, _, expiry_str, name, _ = parts
                if "youtube.com" not in domain and "google.com" not in domain:
                    continue
                if name not in _YT_SESSION_KEYS:
                    continue
                session_found += 1
                try:
                    expiry = int(expiry_str)
                    if expiry == 0 or expiry > now:
                        session_valid += 1
                    if expiry > 0:
                        if earliest_expiry is None or expiry < earliest_expiry:
                            earliest_expiry = expiry
                except ValueError:
                    pass
    except Exception:
        pass

    expiry_str_human = (
        datetime.fromtimestamp(earliest_expiry, tz=timezone.utc).isoformat()
        if earliest_expiry
        else "unknown"
    )

    if fresh and fail_count == 0:
        status = "healthy"
        message = "Cookies look good."
        action = None
    elif fresh and fail_count > 0:
        status = "degraded"
        message = (
            f"Cookies are not expired but YouTube issued {fail_count} bot challenge(s). "
            "Your IP may be flagged."
        )
        action = (
            "Rotate your proxy, or wait a few minutes before retrying. "
            "If failures persist, re-export cookies from a fresh browser session."
        )
    else:
        status = "stale"
        message = "Session cookies are expired or missing."
        action = (
            "Re-export youtube_cookies.txt from Chrome or Firefox while logged in "
            "to YouTube (use the 'Get cookies.txt LOCALLY' extension), then restart "
            "the server or update the YOUTUBE_COOKIES environment variable."
        )

    return jsonify(
        {
            "configured": True,
            "fresh": fresh,
            "status": status,
            "session_keys_found": session_found,
            "session_keys_valid": session_valid,
            "earliest_expiry_utc": expiry_str_human,
            "consecutive_bot_checks": fail_count,
            "message": message,
            **({"action": action} if action else {}),
        }
    )


# ══════════════════════════════════════════════════════════════════════════════
# YOUTUBE ENDPOINTS
# ══════════════════════════════════════════════════════════════════════════════


@app.route("/youtube/info", methods=["POST"])
def youtube_info():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    try:
        cached = _cached_extract_info(url)
        info, client = cached["info"], cached["client"]
        thumb = info.get("thumbnail") or ""
        if not thumb and info.get("thumbnails"):
            thumb = sorted(
                info["thumbnails"], key=lambda t: t.get("preference", 0) or 0
            )[-1].get("url", "")
        return jsonify(
            {
                "success": True,
                "client_used": client,
                "videoId": info.get("id", ""),
                "title": info.get("title", ""),
                "author": info.get("uploader") or info.get("channel", ""),
                "thumbnail": thumb,
                "duration": info.get("duration", 0),
                "formats": build_formats(info),
            }
        )
    except yt_dlp.utils.DownloadError as e:
        return yt_err(str(e))
    except Exception as e:
        return jsonify({"error": str(e)[:300]}), 500


@app.route("/youtube/audio", methods=["POST"])
def youtube_audio():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    tmp = tempfile.mkdtemp(prefix="vf_audio_")
    try:
        extra = {
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "outtmpl": os.path.join(tmp, "%(title)s.%(ext)s"),
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }
        info, _ = _extract_yt(url, extra=extra, download=True)
        f = find_file(tmp, "mp3")
        if not f:
            cleanup(tmp)
            return jsonify({"error": "MP3 conversion failed — check ffmpeg"}), 500
        print(f"[Audio] ✅ {os.path.getsize(f):,} bytes")
        return send_temp_file(
            f, tmp, "audio/mpeg", f"{sanitize(info.get('title', 'audio'))}.mp3"
        )
    except yt_dlp.utils.DownloadError as e:
        cleanup(tmp)
        return yt_err(str(e))
    except Exception as e:
        cleanup(tmp)
        return jsonify({"error": str(e)[:300]}), 500


@app.route("/youtube/video", methods=["POST"])
def youtube_video():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    quality = data.get("quality", "720p").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    h = HEIGHT_MAP.get(quality, 720)
    tmp = tempfile.mkdtemp(prefix="vf_video_")
    try:
        extra = {
            "format": (
                f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]"
                f"/bestvideo[height<={h}]+bestaudio"
                f"/best[height<={h}]"
                f"/bestvideo+bestaudio/best"
            ),
            "outtmpl": os.path.join(tmp, "%(title)s.%(ext)s"),
            "merge_output_format": "mp4",
            "postprocessors": [
                {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}
            ],
            "quiet": True,
            "no_warnings": True,
        }
        info, _ = _extract_yt(url, extra=extra, download=True)
        f = find_file(tmp, "mp4")
        if not f:
            cleanup(tmp)
            return jsonify({"error": "Download failed"}), 500
        file_size = os.path.getsize(f) / 1024 / 1024
        print(f"[Video] ✅ {file_size:.1f} MB")

        # Stream file instead of loading into memory
        response = send_file(
            open(f, "rb"),
            mimetype="video/mp4",
            as_attachment=True,
            download_name=f"{sanitize(info.get('title', 'video'))}_{quality}.mp4",
        )
        response.headers["X-Accel-Buffering"] = "no"  # Disable buffering
        response.call_on_close(lambda: cleanup(tmp))
        return response
    except yt_dlp.utils.DownloadError as e:
        cleanup(tmp)
        return yt_err(str(e))
    except Exception as e:
        cleanup(tmp)
        return jsonify({"error": str(e)[:300]}), 500




# ══════════════════════════════════════════════════════════════════════════════
# ASYNCHRONOUS YOUTUBE DOWNLOAD JOBS
# Job metadata is stored atomically on the shared instance filesystem so both
# Gunicorn workers can observe the same state. Jobs are intentionally ephemeral:
# a Render instance restart may discard them, in which case the client can retry.
# ══════════════════════════════════════════════════════════════════════════════

_YOUTUBE_JOB_ROOT = os.path.join(tempfile.gettempdir(), "dzagent_youtube_jobs")
_YOUTUBE_JOB_TTL_SECONDS = 4 * 60 * 60


def _youtube_job_dir(job_id: str) -> str | None:
    if not re.fullmatch(r"[0-9a-f]{32}", str(job_id or "")):
        return None
    return os.path.join(_YOUTUBE_JOB_ROOT, job_id)


def _write_youtube_job(job_dir: str, record: dict) -> None:
    os.makedirs(job_dir, exist_ok=True)
    temp_path = os.path.join(job_dir, ".job-" + uuid.uuid4().hex + ".tmp")
    with open(temp_path, "w", encoding="utf-8") as handle:
        json.dump(record, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp_path, os.path.join(job_dir, "job.json"))


def _read_youtube_job(job_dir: str) -> dict | None:
    try:
        with open(os.path.join(job_dir, "job.json"), "r", encoding="utf-8") as handle:
            record = json.load(handle)
        return record if isinstance(record, dict) else None
    except (OSError, ValueError):
        return None


def _cleanup_expired_youtube_jobs() -> None:
    os.makedirs(_YOUTUBE_JOB_ROOT, exist_ok=True)
    cutoff = time.time() - _YOUTUBE_JOB_TTL_SECONDS
    try:
        names = os.listdir(_YOUTUBE_JOB_ROOT)
    except OSError:
        return
    for name in names:
        job_dir = _youtube_job_dir(name)
        if not job_dir or not os.path.isdir(job_dir):
            continue
        record = _read_youtube_job(job_dir)
        created = float((record or {}).get("created_at") or 0)
        if created and created < cutoff:
            shutil.rmtree(job_dir, ignore_errors=True)


def _run_youtube_download_job(job_id: str, source_url: str, mode: str, quality: str) -> None:
    job_dir = _youtube_job_dir(job_id)
    if not job_dir:
        return
    work_dir = os.path.join(job_dir, "work")
    record = _read_youtube_job(job_dir) or {}
    record.update({"status": "processing", "updated_at": time.time()})
    _write_youtube_job(job_dir, record)
    try:
        os.makedirs(work_dir, exist_ok=True)
        if mode == "audio":
            extra = {
                "format": "bestaudio[ext=m4a]/bestaudio/best",
                "outtmpl": os.path.join(work_dir, "%(title)s.%(ext)s"),
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }],
                "quiet": True,
                "no_warnings": True,
            }
            info, _ = _extract_yt(source_url, extra=extra, download=True)
            media_path = next((os.path.join(work_dir, name) for name in os.listdir(work_dir) if name.lower().endswith(".mp3")), None)
            extension = "mp3"
            download_name = f"{sanitize(info.get('title', 'audio'))}.mp3"
            mimetype = "audio/mpeg"
        else:
            height = HEIGHT_MAP.get(quality, 720)
            extra = {
                "format": (
                    f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]"
                    f"/bestvideo[height<={height}]+bestaudio"
                    f"/best[height<={height}]"
                    f"/bestvideo+bestaudio/best"
                ),
                "outtmpl": os.path.join(work_dir, "%(title)s.%(ext)s"),
                "merge_output_format": "mp4",
                "postprocessors": [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}],
                "quiet": True,
                "no_warnings": True,
            }
            info, _ = _extract_yt(source_url, extra=extra, download=True)
            media_path = next((os.path.join(work_dir, name) for name in os.listdir(work_dir) if name.lower().endswith(".mp4")), None)
            extension = "mp4"
            download_name = f"{sanitize(info.get('title', 'video'))}_{quality}.mp4"
            mimetype = "video/mp4"

        if not media_path or not os.path.isfile(media_path) or os.path.getsize(media_path) <= 0:
            raise RuntimeError("لم يكتمل تجهيز ملف الوسائط.")
        record.update({
            "status": "ready",
            "updated_at": time.time(),
            "file_name": download_name,
            "file_path": os.path.basename(media_path),
            "mime_type": mimetype,
            "size": os.path.getsize(media_path),
            "extension": extension,
        })
        _write_youtube_job(job_dir, record)
        print(f"[YouTubeJob] ready id={job_id} mode={mode} bytes={record['size']}")
    except yt_dlp.utils.DownloadError as error:
        shutil.rmtree(work_dir, ignore_errors=True)
        record.update({"status": "failed", "updated_at": time.time(), "error": str(error)[:300]})
        _write_youtube_job(job_dir, record)
        print(f"[YouTubeJob] failed id={job_id}: {str(error)[:180]}")
    except Exception as error:
        shutil.rmtree(work_dir, ignore_errors=True)
        record.update({"status": "failed", "updated_at": time.time(), "error": str(error)[:300]})
        _write_youtube_job(job_dir, record)
        print(f"[YouTubeJob] failed id={job_id}: {str(error)[:180]}")


@app.route("/youtube/jobs", methods=["POST"])
def create_youtube_download_job():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json(silent=True) or {}
    source_url = str(data.get("url") or "").strip()
    mode = data.get("mode")
    quality = str(data.get("quality") or "720p").strip()
    if mode not in ("video", "audio"):
        return jsonify({"error": "mode must be video or audio"}), 400
    if not _valid_media_url(source_url, "youtube"):
        return jsonify({"error": "A valid public YouTube URL is required"}), 400
    if quality not in HEIGHT_MAP:
        quality = "720p"

    _cleanup_expired_youtube_jobs()
    job_id = uuid.uuid4().hex
    job_dir = _youtube_job_dir(job_id)
    os.makedirs(job_dir, exist_ok=False)
    now = time.time()
    _write_youtube_job(job_dir, {
        "job_id": job_id,
        "status": "queued",
        "mode": mode,
        "quality": quality,
        "created_at": now,
        "updated_at": now,
    })
    try:
        thread = threading.Thread(
            target=_run_youtube_download_job,
            args=(job_id, source_url, mode, quality),
            daemon=True,
            name="youtube-job-" + job_id[:8],
        )
        thread.start()
    except Exception as error:
        record = _read_youtube_job(job_dir) or {}
        record.update({"status": "failed", "updated_at": time.time(), "error": str(error)[:200]})
        _write_youtube_job(job_dir, record)
        return jsonify({"error": "Could not start the download job"}), 503

    return jsonify({
        "success": True,
        "job_id": job_id,
        "status": "queued",
        "status_url": f"/youtube/jobs/{job_id}",
        "file_url": f"/youtube/jobs/{job_id}/file",
        "expires_in": _YOUTUBE_JOB_TTL_SECONDS,
    }), 202


@app.route("/youtube/jobs/<job_id>", methods=["GET"])
def get_youtube_download_job(job_id):
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    job_dir = _youtube_job_dir(job_id)
    record = _read_youtube_job(job_dir) if job_dir else None
    if not record:
        return jsonify({"error": "Download job not found or expired"}), 404
    return jsonify({
        "success": True,
        "job_id": job_id,
        "status": record.get("status", "failed"),
        "mode": record.get("mode"),
        "file_name": record.get("file_name"),
        "size": record.get("size"),
        "error": record.get("error"),
        "file_url": f"/youtube/jobs/{job_id}/file" if record.get("status") == "ready" else None,
    })


@app.route("/youtube/jobs/<job_id>/file", methods=["GET"])
def download_youtube_job_file(job_id):
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    job_dir = _youtube_job_dir(job_id)
    record = _read_youtube_job(job_dir) if job_dir else None
    if not record:
        return jsonify({"error": "Download job not found or expired"}), 404
    if record.get("status") != "ready":
        return jsonify({"error": "Download is not ready", "status": record.get("status")}), 409
    filename = record.get("file_path")
    if not isinstance(filename, str) or os.path.basename(filename) != filename:
        return jsonify({"error": "Invalid job file"}), 500
    work_dir = os.path.realpath(os.path.join(job_dir, "work"))
    media_path = os.path.realpath(os.path.join(work_dir, filename))
    if os.path.commonpath([work_dir, media_path]) != work_dir or not os.path.isfile(media_path):
        return jsonify({"error": "Prepared file is no longer available"}), 410
    response = send_file(
        open(media_path, "rb"),
        mimetype=record.get("mime_type") or "application/octet-stream",
        as_attachment=True,
        download_name=record.get("file_name") or filename,
    )
    response.headers["X-Accel-Buffering"] = "no"
    response.call_on_close(lambda: shutil.rmtree(job_dir, ignore_errors=True))
    return response


@app.route("/youtube/shorts", methods=["POST"])
def youtube_shorts():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    quality = data.get("quality", "720p").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    if "/shorts/" in url:
        url = (
            "https://www.youtube.com/watch?v=" + url.split("/shorts/")[1].split("?")[0]
        )
    h = HEIGHT_MAP.get(quality, 720)
    tmp = tempfile.mkdtemp(prefix="vf_shorts_")
    try:
        extra = {
            "format": (
                f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]"
                f"/bestvideo[height<={h}]+bestaudio"
                f"/best[height<={h}]/best"
            ),
            "outtmpl": os.path.join(tmp, "%(title)s.%(ext)s"),
            "merge_output_format": "mp4",
            "postprocessors": [
                {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}
            ],
        }
        info, _ = _extract_yt(url, extra=extra, download=True)
        f = find_file(tmp, "mp4")
        if not f:
            cleanup(tmp)
            return jsonify({"error": "Download failed"}), 500
        return send_temp_file(
            f, tmp, "video/mp4", f"{sanitize(info.get('title', 'short'))}_short.mp4"
        )
    except yt_dlp.utils.DownloadError as e:
        cleanup(tmp)
        return yt_err(str(e))
    except Exception as e:
        cleanup(tmp)
        return jsonify({"error": str(e)[:300]}), 500


# ══════════════════════════════════════════════════════════════════════════════
# INSTAGRAM ENDPOINTS  (unchanged logic, kept intact)
# ══════════════════════════════════════════════════════════════════════════════


@app.route("/instagram/info", methods=["POST"])
def instagram_info():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    try:
        info = _ig_extract_with_rotation(url)
        if not info:
            return jsonify({"error": "No info"}), 404

        post_type = _ig_classify(info)
        entries = info.get("entries") or []

        if post_type == "carousel":
            slides = []
            for i, entry in enumerate(entries):
                entry_fmts = entry.get("formats") or []
                has_vid = any(
                    (f.get("vcodec") or "none") != "none"
                    for f in entry_fmts
                    if f.get("url")
                )
                slides.append(
                    {
                        "index": i,
                        "type": "video" if has_vid else "image",
                        "thumbnail": _ig_best_image_url(entry),
                        "url": entry.get("url", ""),
                    }
                )
            return jsonify(
                {
                    "success": True,
                    "type": "carousel",
                    "slide_count": len(slides),
                    "title": info.get("title")
                    or info.get("description")
                    or "Instagram Post",
                    "author": info.get("uploader") or info.get("channel", ""),
                    "thumbnail": info.get("thumbnail", ""),
                    "slides": slides,
                }
            )

        if post_type == "video":
            fmts = info.get("formats") or []
            formats = []
            for f in fmts:
                if f.get("url") and (f.get("vcodec") or "none") != "none":
                    h = f.get("height") or 0
                    formats.append(
                        {
                            "quality": f"{h}p" if h else "HD",
                            "url": f["url"],
                            "height": h,
                        }
                    )
            formats.sort(key=lambda x: x.get("height", 0), reverse=True)
            if not formats and info.get("url"):
                formats = [{"quality": "HD", "url": info["url"], "height": 0}]
            return jsonify(
                {
                    "success": True,
                    "type": "video",
                    "title": info.get("title")
                    or info.get("description")
                    or "Instagram Post",
                    "author": info.get("uploader") or info.get("channel", ""),
                    "thumbnail": info.get("thumbnail", ""),
                    "duration": info.get("duration", 0),
                    "formats": formats,
                    "defaultUrl": formats[0]["url"] if formats else "",
                }
            )

        img_url = _ig_best_image_url(info)
        return jsonify(
            {
                "success": True,
                "type": "image",
                "title": info.get("title")
                or info.get("description")
                or "Instagram Post",
                "author": info.get("uploader") or info.get("channel", ""),
                "thumbnail": img_url,
                "defaultUrl": img_url,
            }
        )

    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        if "login" in msg.lower() or "private" in msg.lower():
            return jsonify({"error": "Private or login required"}), 403
        return jsonify({"error": msg[:300]}), 500
    except Exception as e:
        return jsonify({"error": str(e)[:300]}), 500


def _ig_scrape_carousel_images(url: str) -> list[str]:
    """
    Fetch carousel image URLs via Instagram's internal GraphQL API.
    Tries multiple API endpoints in order.
    """
    cp = _get_cookie_path("instagram")
    cookies = {}
    if cp and os.path.exists(cp):
        with open(cp, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) == 7 and "instagram.com" in parts[0]:
                    cookies[parts[5]] = parts[6]

    # Extract shortcode from URL
    shortcode = ""
    for part in url.rstrip("/").split("/"):
        if part and part not in (
            "www.instagram.com",
            "instagram.com",
            "p",
            "https:",
            "",
        ):
            shortcode = part
    if not shortcode:
        print("[IG scrape] ❌ Could not extract shortcode from URL")
        return []

    print(f"[IG scrape] shortcode={shortcode}")

    session = req_lib.Session()
    session.cookies.update(cookies)

    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": "https://www.instagram.com/",
        "Origin": "https://www.instagram.com",
        "X-IG-App-ID": "936619743392459",
        "X-Requested-With": "XMLHttpRequest",
    }
    session.headers.update(base_headers)

    # ── Method 1: /api/v1/media/{media_id}/info/ ──────────────────────────
    # First convert shortcode → media_id
    def shortcode_to_id(sc: str) -> str:
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        n = 0
        for char in sc:
            n = n * 64 + alphabet.index(char)
        return str(n)

    try:
        media_id = shortcode_to_id(shortcode)
        api_url = f"https://www.instagram.com/api/v1/media/{media_id}/info/"
        r = session.get(api_url, timeout=15)
        if r.status_code == 200:
            data = r.json()
            items = data.get("items") or []
            if items:
                media = items[0]
                carousel = media.get("carousel_media") or []
                if carousel:
                    urls = []
                    for slide in carousel:
                        img_versions = (
                            slide.get("image_versions2", {}).get("candidates") or []
                        )
                        if img_versions:
                            # Pick highest resolution (first candidate is largest)
                            urls.append(img_versions[0]["url"])
                    if urls:
                        print(
                            f"[IG scrape] ✅ Method 1 (media/info API): {len(urls)} images"
                        )
                        return urls
                # Single image post
                img_versions = media.get("image_versions2", {}).get("candidates") or []
                if img_versions:
                    print(f"[IG scrape] ✅ Method 1 (single image): 1 image")
                    return [img_versions[0]["url"]]
        else:
            print(f"[IG scrape] Method 1 status={r.status_code}")
    except Exception as e:
        print(f"[IG scrape] Method 1 failed: {e}")

    # ── Method 2: GraphQL query ───────────────────────────────────────────
    try:
        graphql_url = "https://www.instagram.com/graphql/query/"
        # doc_id for PostPageContainer query
        payload = {
            "doc_id": "8845758582119845",
            "variables": json.dumps(
                {
                    "shortcode": shortcode,
                    "fetch_tagged_user_count": None,
                    "hoisted_comment_id": None,
                    "hoisted_reply_id": None,
                }
            ),
        }
        r = session.post(graphql_url, data=payload, timeout=15)
        if r.status_code == 200:
            data = r.json()
            media = (
                data.get("data", {}).get("xdt_shortcode_media")
                or data.get("data", {}).get("shortcode_media")
                or {}
            )
            edges = media.get("edge_sidecar_to_children", {}).get("edges") or []
            if edges:
                urls = []
                for edge in edges:
                    node = edge.get("node", {})
                    resources = node.get("display_resources") or []
                    if resources:
                        urls.append(resources[-1]["src"])
                    elif node.get("display_url"):
                        urls.append(node["display_url"])
                if urls:
                    print(f"[IG scrape] ✅ Method 2 (GraphQL): {len(urls)} images")
                    return urls
        else:
            print(f"[IG scrape] Method 2 status={r.status_code}")
    except Exception as e:
        print(f"[IG scrape] Method 2 failed: {e}")

    # ── Method 3: ?__a=1 API ─────────────────────────────────────────────
    try:
        api_url = f"https://www.instagram.com/p/{shortcode}/?__a=1&__d=dis"
        r = session.get(api_url, timeout=15)
        if r.status_code == 200:
            data = r.json()
            media = (
                data.get("graphql", {}).get("shortcode_media")
                or (data.get("items") or [{}])[0]
                or {}
            )
            edges = (
                media.get("edge_sidecar_to_children", {}).get("edges")
                or media.get("carousel_media")
                or []
            )
            urls = []
            for edge in edges:
                node = edge.get("node") or edge
                resources = node.get("display_resources") or []
                img_versions = node.get("image_versions2", {}).get("candidates") or []
                if resources:
                    urls.append(resources[-1].get("src", ""))
                elif img_versions:
                    urls.append(img_versions[0].get("url", ""))
                elif node.get("display_url"):
                    urls.append(node["display_url"])
            urls = [u for u in urls if u]
            if urls:
                print(f"[IG scrape] ✅ Method 3 (?__a=1): {len(urls)} images")
                return urls
        else:
            print(f"[IG scrape] Method 3 status={r.status_code}")
    except Exception as e:
        print(f"[IG scrape] Method 3 failed: {e}")

    print("[IG scrape] ❌ All methods failed")
    return []


@app.route("/instagram/post", methods=["POST"])
def instagram_post():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400

    tmp = tempfile.mkdtemp(prefix="vf_igpost_")
    try:
        info = _ig_extract_with_rotation(url)
        if not info:
            return jsonify({"error": "Could not fetch post info"}), 404

        post_type = _ig_classify(info)
        safe_title = sanitize(info.get("title") or info.get("description") or "post")
        print(f"[IG post] type={post_type}  title={safe_title!r}")

        # ── VIDEO ──────────────────────────────────────────────────────────
        if post_type == "video":
            return _ig_download_video_response(url, safe_title, tmp)

        # ── SINGLE IMAGE ───────────────────────────────────────────────────
        if post_type == "image":
            img_url = _ig_best_image_url(info)
            if not img_url:
                return jsonify({"error": "No image URL found"}), 404
            img_bytes, ext = _ig_download_image(img_url)
            mime = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(
                ext, "image/jpeg"
            )
            return send_file(
                io.BytesIO(img_bytes),
                mimetype=mime,
                as_attachment=True,
                download_name=f"{safe_title}.{ext}",
            )
        # ── CAROUSEL ───────────────────────────────────────────────────────
        if post_type == "carousel":
            zip_buf = io.BytesIO()
            entries = info.get("entries") or []
            files = []

            if entries:
                # Has entries — could be mixed video/image, try yt-dlp first
                cp = _get_cookie_path("instagram")
                dl_opts = {
                    "quiet": True,
                    "verbose": False,
                    "noplaylist": False,
                    "nocheckcertificate": False,
                    "outtmpl": os.path.join(
                        tmp, "%(playlist_index)s_%(title)s.%(ext)s"
                    ),
                    "http_headers": {"User-Agent": _IG_DL_HEADERS["User-Agent"]},
                    "merge_output_format": "mp4",
                    "postprocessors": [
                        {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}
                    ],
                }
                if cp:
                    dl_opts["cookiefile"] = cp
                try:
                    with yt_dlp.YoutubeDL(dl_opts) as ydl:
                        ydl.download([url])
                except Exception as e:
                    print(f"[IG carousel] yt-dlp download error: {e}")
                files = sorted(
                    [
                        os.path.join(tmp, f)
                        for f in os.listdir(tmp)
                        if os.path.isfile(os.path.join(tmp, f))
                    ]
                )

            if not files:
                # No entries or yt-dlp failed — use scraper (handles image-only carousels)
                print("[IG carousel] using scraper for images")
                image_urls = _ig_scrape_carousel_images(url)
                for i, img_url in enumerate(image_urls, start=1):
                    try:
                        img_bytes, ext = _ig_download_image(img_url)
                        img_path = os.path.join(tmp, f"{i:02d}_slide.{ext}")
                        with open(img_path, "wb") as fh:
                            fh.write(img_bytes)
                        print(f"[IG carousel] saved slide {i} ({ext})")
                    except Exception as e:
                        print(f"[IG carousel] failed slide {i}: {e}")
                files = sorted(
                    [
                        os.path.join(tmp, f)
                        for f in os.listdir(tmp)
                        if os.path.isfile(os.path.join(tmp, f))
                    ]
                )

            print(f"[IG carousel] total files: {len(files)}")

            if not files:
                return (
                    jsonify({"error": "Carousel download failed — no files produced"}),
                    500,
                )

            with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for i, fpath in enumerate(files, start=1):
                    ext = os.path.splitext(fpath)[1].lstrip(".")
                    with open(fpath, "rb") as fh:
                        zf.writestr(f"slide_{i:02d}.{ext}", fh.read())
                    print(f"[IG carousel] slide {i} ✅ ({ext})")

            zip_buf.seek(0)
            return send_file(
                zip_buf,
                mimetype="application/zip",
                as_attachment=True,
                download_name=f"{safe_title}_carousel.zip",
            )
        return jsonify({"error": f"Unknown post type: {post_type}"}), 500

    except yt_dlp.utils.DownloadError as e:
        msg = str(e)
        if "login" in msg.lower() or "private" in msg.lower():
            return jsonify({"error": "Private or login required"}), 403
        return jsonify({"error": msg[:300]}), 500
    except Exception as e:
        return jsonify({"error": str(e)[:300]}), 500
    finally:
        cleanup(tmp)


def _ig_download_video_response(url: str, safe_title: str, tmp: str):
    extra = {
        "format": "bestvideo[ext=mp4]+bestaudio/best[ext=mp4]/best",
        "outtmpl": os.path.join(tmp, "%(title)s.%(ext)s"),
        "merge_output_format": "mp4",
        "postprocessors": [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}],
    }
    _ig_extract_with_rotation(url, download=True, extra=extra)
    f = find_file(tmp, "mp4")
    if not f:
        cleanup(tmp)
        return jsonify({"error": "Download failed — no MP4 produced"}), 500
    print(f"[IG video] ✅ {os.path.getsize(f) / 1024 / 1024:.1f} MB")
    return send_temp_file(f, tmp, "video/mp4", f"{safe_title}.mp4")


@app.route("/instagram/video", methods=["POST"])
def instagram_video():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    tmp = tempfile.mkdtemp(prefix="vf_ig_")
    try:
        return _ig_download_video_response(url, "reel", tmp)
    except yt_dlp.utils.DownloadError as e:
        cleanup(tmp)
        msg = str(e)
        if "login" in msg.lower() or "private" in msg.lower():
            return jsonify({"error": "Private or login required"}), 403
        return jsonify({"error": msg[:300]}), 500
    except Exception as e:
        cleanup(tmp)
        return jsonify({"error": str(e)[:300]}), 500


@app.route("/instagram/image", methods=["POST"])
def instagram_image():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    tmp = tempfile.mkdtemp(prefix="vf_ig_img_")
    try:
        info = _ig_extract_with_rotation(url)
        if not info:
            return jsonify({"error": "No info"}), 404

        post_type = _ig_classify(info)
        if post_type == "video":
            return (
                jsonify(
                    {"error": "Video post — use /instagram/video or /instagram/post"}
                ),
                400,
            )
        if post_type == "carousel":
            return jsonify({"error": "Carousel post — use /instagram/post"}), 400

        img_url = _ig_best_image_url(info)
        if not img_url:
            cleanup(tmp)
            return jsonify({"error": "No image found"}), 404

        img_bytes, ext = _ig_download_image(img_url)
        safe = sanitize(info.get("title") or info.get("description") or "post")
        mime = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(
            ext, "image/jpeg"
        )
        return send_file(
            io.BytesIO(img_bytes),
            mimetype=mime,
            as_attachment=True,
            download_name=f"{safe}.{ext}",
        )
    except Exception as e:
        return jsonify({"error": str(e)[:300]}), 500
    finally:
        cleanup(tmp)


# ══════════════════════════════════════════════════════════════════════════════
# PINTEREST SUPPORT
# ══════════════════════════════════════════════════════════════════════════════
#
# HOW TO ADD TO app.py:
#   1. Paste the HELPER FUNCTIONS block after the Instagram helpers (~line 460)
#   2. Paste the ENDPOINTS block just before the DEBUG section at the bottom
#   3. No new pip packages required — uses yt-dlp + requests (already imported)
#
# SUPPORTED:
#   POST /pinterest/info   → metadata (type, title, thumbnail, url(s))
#   POST /pinterest/pin    → download: video → .mp4, image → .jpg/.png/.webp,
#                            board/carousel → .zip of all images
#
# PINTEREST NOTES:
#   • yt-dlp supports Pinterest video pins natively.
#   • Image-only pins require scraping Pinterest's API (no yt-dlp support).
#   • Board URLs (pinterest.com/user/board/) are not yet supported — returns 400.
#   • Cookies are optional but improve success rate for logged-in content.
# ══════════════════════════════════════════════════════════════════════════════


# ── PASTE BLOCK 1 ─ Pinterest helpers ─────────────────────────────────────────
# Place this after the Instagram helpers, before the SHARED HELPERS section.

_PINTEREST_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

_PINTEREST_HEADERS = {
    "User-Agent": _PINTEREST_UA,
    "Accept": "application/json, text/javascript, */*, q=0.01",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.pinterest.com/",
    "X-Requested-With": "XMLHttpRequest",
    "X-APP-VERSION": "1cf6e32",
    "X-Pinterest-AppState": "active",
}


def _get_pinterest_cookie_path() -> str | None:
    """
    Same cookie resolution logic as YouTube/Instagram.
    Looks for:
      1. /etc/secrets/pinterest_cookies.txt  (Render secret files)
      2. pinterest_cookies.txt next to app.py
      3. PINTEREST_COOKIES env var (Netscape format, newlines as \n)
    """
    return _get_cookie_path("pinterest")  # reuses existing helper


def _pinterest_opts(extra: dict = {}, download: bool = False, proxy: str = "") -> dict:
    """Build yt-dlp options for Pinterest (video pins)."""
    p = proxy or _proxy_manager.current()
    opts = _base_opts(download=download, proxy=p)
    opts.update(
        {
            "http_headers": {"User-Agent": _PINTEREST_UA},
            "geo_bypass": True,
        }
    )
    opts.update(extra)
    cp = _get_pinterest_cookie_path()
    if cp:
        opts["cookiefile"] = cp
    return opts


def _pinterest_extract_with_rotation(
    url: str, download: bool = False, extra: dict = {}
):
    """
    Try up to 3 times with proxy rotation for Pinterest.
    Pinterest is much less aggressive than YouTube — no client-chain needed.
    """
    last_exc = None
    max_tries = max(
        1, min(3, len(_proxy_manager._proxies) if _proxy_manager.has_proxies() else 1)
    )

    for attempt in range(max_tries):
        current_proxy = _proxy_manager.current()
        try:
            print(
                f"[Pinterest] attempt {attempt + 1}/{max_tries} proxy={current_proxy[:40] or 'direct'}"
            )
            opts = _pinterest_opts(extra=extra, download=download, proxy=current_proxy)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=download)
            if info:
                _proxy_manager.record_success(current_proxy)
                print(f"[Pinterest] ✅ extracted type={info.get('_type', 'video')}")
                return info
        except yt_dlp.utils.DownloadError as e:
            msg = str(e)
            last_exc = e
            print(f"[Pinterest] ❌ attempt {attempt + 1}: {msg[:160]}")
            if _is_proxy_error(msg):
                _proxy_manager.rotate()
                continue
            # Private / login-gated — propagate immediately
            if any(x in msg.lower() for x in ["login", "private", "unauthorized"]):
                raise
            # "no video formats" on an image pin — return None so caller can
            # fall through to the image scraper
            if "no video formats" in msg.lower() or "no suitable" in msg.lower():
                print("[Pinterest] image-only pin — will use API scraper")
                return None
            _proxy_manager.record_failure(current_proxy)
            _proxy_manager.rotate()
            continue
        except Exception as e:
            msg = str(e)
            last_exc = e
            print(f"[Pinterest] ❌ unexpected: {msg[:120]}")
            if _is_proxy_error(msg):
                _proxy_manager.rotate()
            continue

    # If we ran out of tries and last error was image-only, return None gracefully
    if last_exc and any(
        x in str(last_exc).lower()
        for x in ["no video formats", "no suitable", "no media"]
    ):
        return None

    raise last_exc or Exception("Pinterest: all attempts failed")


def _pinterest_extract_pin_id(url: str) -> str:
    """
    Extract the numeric pin ID from any Pinterest URL format.
    Handles:
      https://www.pinterest.com/pin/123456789/
      https://pin.it/AbCdEfG  (short links — resolved by requests)
      https://pinterest.com/pin/123456789/?utm_source=...
    """
    # Resolve short links without following redirects outside Pinterest.
    if "pin.it" in url:
        url = _resolve_platform_short_url(url, "pinterest", {"User-Agent": _PINTEREST_UA})
        print(f"[Pinterest] short link → {url}")

    # Extract numeric ID
    import re as _re

    m = _re.search(r"/pin/(\d+)", url)
    if m:
        return m.group(1)
    return ""


def _pinterest_api_fetch_pin(pin_id: str, cookies: dict = {}) -> dict:
    """
    Fetch pin metadata from Pinterest's internal v3 API.
    Returns a dict with keys: type, url, images, video_url, title.
    """
    session = req_lib.Session()
    session.cookies.update(cookies)
    session.headers.update(_PINTEREST_HEADERS)

    fields = (
        "id,title,description,dominant_color,"
        "images[orig,736x,564x],"
        "videos[video_list[V_720P,V_480P,V_360P,V_HLSV4]],"
        "type,rich_metadata,embed"
    )
    api_url = f"https://www.pinterest.com/resource/PinResource/get/"
    params = {
        "source_url": f"/pin/{pin_id}/",
        "data": '{"options":{"id":"'
        + pin_id
        + '","field_set_key":"unauth_react_main_pin"},"context":{}}',
    }

    try:
        r = session.get(api_url, params=params, timeout=15)
        print(f"[Pinterest API] status={r.status_code}")
        if r.status_code != 200:
            return {}

        data = r.json()
        pin = data.get("resource_response", {}).get("data") or data.get("data", {})
        if not pin:
            return {}

        # Determine type
        pin_type = pin.get("type", "pin")
        videos = pin.get("videos") or {}
        video_list = videos.get("video_list") or {}

        # Best video URL (prefer 720p → 480p → 360p → HLS)
        video_url = ""
        video_thumb = ""
        for quality in ["V_720P", "V_480P", "V_360P", "V_HLSV4"]:
            v = video_list.get(quality)
            if v and v.get("url"):
                video_url = v["url"]
                video_thumb = v.get("thumbnail", "")
                print(f"[Pinterest API] video quality={quality}")
                break

        # Best image URL
        images = pin.get("images") or {}
        img_url = ""
        for size in ["orig", "736x", "564x"]:
            img = images.get(size)
            if img and img.get("url"):
                img_url = img["url"]
                break

        title = pin.get("title") or pin.get("description") or "Pinterest Pin"

        return {
            "type": "video" if video_url else "image",
            "pin_id": pin_id,
            "title": title,
            "video_url": video_url,
            "video_thumb": video_thumb,
            "image_url": img_url,
            "thumbnail": video_thumb or img_url,
            "raw": pin,
        }

    except Exception as e:
        print(f"[Pinterest API] ❌ {e}")
        return {}


def _pinterest_load_cookies() -> dict:
    """Load Pinterest cookies into a plain dict for requests.Session."""
    cp = _get_pinterest_cookie_path()
    cookies = {}
    if not cp or not os.path.exists(cp):
        return cookies
    try:
        with open(cp, "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) == 7 and "pinterest.com" in parts[0]:
                    cookies[parts[5]] = parts[6]
    except Exception as e:
        print(f"[Pinterest] cookie load error: {e}")
    return cookies


def _pinterest_classify(info: dict | None, api_data: dict) -> str:
    """Return 'video' or 'image'."""
    if api_data.get("type") == "video" and api_data.get("video_url"):
        return "video"
    if info:
        fmts = info.get("formats") or []
        has_vid = any(
            (f.get("vcodec") or "none") != "none" and f.get("url") for f in fmts
        )
        if has_vid or info.get("url"):
            return "video"
    return "image"


def _pinterest_download_image(img_url: str, timeout: int = 30) -> tuple[bytes, str]:
    """Download a Pinterest image, return (bytes, ext)."""
    r = req_lib.get(
        img_url,
        headers={"User-Agent": _PINTEREST_UA, "Referer": "https://www.pinterest.com/"},
        timeout=timeout,
    )
    r.raise_for_status()
    ct = r.headers.get("Content-Type", "image/jpeg")
    ext = "png" if "png" in ct else "webp" if "webp" in ct else "jpg"
    return r.content, ext


# ── PASTE BLOCK 2 ─ Pinterest endpoints ───────────────────────────────────────
# Place this just before the DEBUG section (before @app.route("/youtube/debug"...))


@app.route("/pinterest/info", methods=["POST"])
def pinterest_info():
    """
    Returns metadata for a Pinterest pin.
    Body: { "url": "https://www.pinterest.com/pin/..." }
    Response:
      {
        "success": true,
        "type": "video" | "image",
        "pin_id": "...",
        "title": "...",
        "thumbnail": "...",
        "video_url": "...",   // only for videos
        "image_url": "..."    // always present
      }
    """
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400

    try:
        pin_id = _pinterest_extract_pin_id(url)
        cookies = _pinterest_load_cookies()

        # Try Pinterest internal API first (faster, works for both types)
        api_data = _pinterest_api_fetch_pin(pin_id, cookies) if pin_id else {}

        # Try yt-dlp as well (better for video format enumeration)
        ydl_info = None
        if not api_data.get("video_url"):
            try:
                ydl_info = _pinterest_extract_with_rotation(url, download=False)
            except Exception as e:
                print(f"[Pinterest info] yt-dlp skipped: {e}")

        pin_type = _pinterest_classify(ydl_info, api_data)

        # Resolve best URLs
        video_url = api_data.get("video_url", "")
        if not video_url and ydl_info:
            fmts = ydl_info.get("formats") or []
            vid_fmts = sorted(
                [
                    f
                    for f in fmts
                    if (f.get("vcodec") or "none") != "none" and f.get("url")
                ],
                key=lambda f: f.get("height") or 0,
                reverse=True,
            )
            video_url = vid_fmts[0]["url"] if vid_fmts else (ydl_info.get("url") or "")

        image_url = api_data.get("image_url", "")
        if not image_url and ydl_info:
            image_url = ydl_info.get("thumbnail", "")

        thumbnail = api_data.get("thumbnail") or image_url
        title = (
            api_data.get("title")
            or (ydl_info.get("title") if ydl_info else None)
            or "Pinterest Pin"
        )

        response = {
            "success": True,
            "type": pin_type,
            "pin_id": pin_id,
            "title": title,
            "thumbnail": thumbnail,
            "image_url": image_url,
        }
        if pin_type == "video":
            response["video_url"] = video_url

        return jsonify(response)

    except Exception as e:
        print(f"[Pinterest info] ❌ {e}")
        return jsonify({"error": str(e)[:300]}), 500


@app.route("/pinterest/pin", methods=["POST"])
def pinterest_pin():
    """
    Download a Pinterest pin.
    Body: { "url": "https://www.pinterest.com/pin/..." }

    Returns:
      • Video pin  → video/mp4 attachment
      • Image pin  → image/jpeg (or png/webp) attachment
    """
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400

    # Board URLs not yet supported
    if "/pin/" not in url and "pin.it" not in url:
        return jsonify(
            {
                "error": "Board URLs are not supported — please provide a single pin URL "
                "(e.g. pinterest.com/pin/123456/)"
            }
        ), 400

    pin_id = _pinterest_extract_pin_id(url)
    cookies = _pinterest_load_cookies()
    tmp = tempfile.mkdtemp(prefix="vf_pin_")

    try:
        # ── Step 1: try Pinterest API (fast, no rate limit issues) ──────────
        api_data = _pinterest_api_fetch_pin(pin_id, cookies) if pin_id else {}
        pin_type = "unknown"

        # ── Step 2: video via API direct URL ────────────────────────────────
        if api_data.get("video_url"):
            pin_type = "video"
            video_url = api_data["video_url"]
            safe_title = sanitize(api_data.get("title") or "pinterest_video")

            try:
                r = req_lib.get(
                    video_url,
                    headers={
                        "User-Agent": _PINTEREST_UA,
                        "Referer": "https://www.pinterest.com/",
                    },
                    stream=True,
                    timeout=60,
                )
                r.raise_for_status()
                out_path = os.path.join(tmp, f"{safe_title}.mp4")
                with open(out_path, "wb") as fh:
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        fh.write(chunk)

                size_mb = os.path.getsize(out_path) / 1024 / 1024
                print(f"[Pinterest] ✅ video (API) {size_mb:.1f} MB")
                return send_temp_file(out_path, tmp, "video/mp4", f"{safe_title}.mp4")
            except Exception as e:
                print(
                    f"[Pinterest] API video download failed: {e} — falling back to yt-dlp"
                )

        # ── Step 3: video via yt-dlp ─────────────────────────────────────────
        if pin_type != "video":
            ydl_extra = {
                "format": "bestvideo[ext=mp4]+bestaudio/best[ext=mp4]/best",
                "outtmpl": os.path.join(tmp, "%(title)s.%(ext)s"),
                "merge_output_format": "mp4",
                "postprocessors": [
                    {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}
                ],
            }
            try:
                ydl_info = _pinterest_extract_with_rotation(
                    url, download=True, extra=ydl_extra
                )
                if ydl_info:
                    f = find_file(tmp, "mp4")
                    if f:
                        pin_type = "video"
                        safe_title = sanitize(
                            ydl_info.get("title")
                            or api_data.get("title")
                            or "pinterest_video"
                        )
                        size_mb = os.path.getsize(f) / 1024 / 1024
                        print(f"[Pinterest] ✅ video (yt-dlp) {size_mb:.1f} MB")
                        return send_temp_file(f, tmp, "video/mp4", f"{safe_title}.mp4")
            except Exception as e:
                # None return from yt-dlp means image-only pin — not a real error
                if "image" not in str(e).lower():
                    print(f"[Pinterest] yt-dlp error: {e}")

        # ── Step 4: image pin ─────────────────────────────────────────────────
        img_url = api_data.get("image_url", "")
        if not img_url:
            # Last resort: try yt-dlp thumbnail
            try:
                ydl_info = _pinterest_extract_with_rotation(url, download=False)
                if ydl_info:
                    img_url = ydl_info.get("thumbnail") or ydl_info.get("url") or ""
            except Exception:
                pass

        if not img_url:
            cleanup(tmp)
            return jsonify(
                {
                    "error": "Could not find downloadable content for this pin. "
                    "The pin may be private, a story, or an unsupported type."
                }
            ), 404

        img_bytes, ext = _pinterest_download_image(img_url)
        safe_title = sanitize(api_data.get("title") or "pinterest_image")
        mime = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}.get(
            ext, "image/jpeg"
        )
        print(f"[Pinterest] ✅ image ({ext}) {len(img_bytes) / 1024:.0f} KB")
        cleanup(tmp)
        return send_file(
            io.BytesIO(img_bytes),
            mimetype=mime,
            as_attachment=True,
            download_name=f"{safe_title}.{ext}",
        )

    except yt_dlp.utils.DownloadError as e:
        cleanup(tmp)
        msg = str(e)
        if any(x in msg.lower() for x in ["private", "login", "unauthorized"]):
            return jsonify({"error": "Private pin or login required"}), 403
        return jsonify({"error": msg[:300]}), 500

    except Exception as e:
        cleanup(tmp)
        print(f"[Pinterest] ❌ {e}")
        return jsonify({"error": str(e)[:300]}), 500


# ══════════════════════════════════════════════════════════════════════════════
# TIKTOK SUPPORT
# ══════════════════════════════════════════════════════════════════════════════
#
# HOW TO ADD TO app.py:
#   Run the inject_tiktok.py script (provided separately) from your project root.
#   Or manually:
#     1. Paste BLOCK 1 (helpers) before the SHARED HELPERS section
#     2. Paste BLOCK 2 (endpoints) before @app.route("/youtube/debug"...)
#   No new pip packages required.
#
# SUPPORTED:
#   POST /tiktok/info    → metadata (title, author, thumbnail, duration)
#   POST /tiktok/video   → download WITHOUT watermark (.mp4)
#   POST /tiktok/audio   → extract audio as .mp3
#
# TIKTOK NOTES:
#   • yt-dlp supports TikTok natively via multiple clients.
#   • Watermark removal: we request the no-watermark format_id directly.
#   • Cookies are optional but help with age-restricted / FYP content.
#   • vm.tiktok.com / vt.tiktok.com short links are handled automatically.
#   • Slideshow posts (image carousels) are not yet supported — returns 400.
# ══════════════════════════════════════════════════════════════════════════════


# ── PASTE BLOCK 1 ─ TikTok helpers ───────────────────────────────────────────
# Place this before the SHARED HELPERS section in app.py.

_TIKTOK_UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.0 Mobile/15E148 Safari/604.1"
)

_TIKTOK_UA_DESKTOP = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# TikTok client chain — ordered by no-watermark reliability
# (api → app → web → mobile_web)
_TIKTOK_CLIENT_CHAIN = [
    # Best: TikTok's internal API client — gives no-watermark MP4 directly
    {
        "extractor_args": {
            "tiktok": {"api_hostname": ["api22-normal-c-useast2a.tiktokv.com"]}
        },
        "http_headers": {"User-Agent": _TIKTOK_UA_MOBILE},
        "label": "api_useast",
    },
    # Second: alternate API endpoint
    {
        "extractor_args": {
            "tiktok": {"api_hostname": ["api19-normal-c-useast1a.tiktokv.com"]}
        },
        "http_headers": {"User-Agent": _TIKTOK_UA_MOBILE},
        "label": "api_useast2",
    },
    # Third: app client (no extractor_args override — yt-dlp default)
    {
        "extractor_args": {},
        "http_headers": {"User-Agent": _TIKTOK_UA_MOBILE},
        "label": "default_mobile",
    },
    # Fallback: desktop UA
    {
        "extractor_args": {},
        "http_headers": {"User-Agent": _TIKTOK_UA_DESKTOP},
        "label": "default_desktop",
    },
]


def _get_tiktok_cookie_path() -> str | None:
    """Resolve TikTok cookies — same pattern as YouTube/Instagram."""
    return _get_cookie_path("tiktok")


def _tiktok_base_opts(download: bool = False, proxy: str = "") -> dict:
    """Build base yt-dlp options for TikTok."""
    p = proxy or _proxy_manager.current()
    opts = _base_opts(download=download, proxy=p)
    opts.update(
        {
            "geo_bypass": True,
            "geo_bypass_country": "US",
            "nocheckcertificate": False,
        }
    )
    cp = _get_tiktok_cookie_path()
    if cp:
        opts["cookiefile"] = cp
    return opts


def _tiktok_nowater_format() -> str:
    """
    Format selector that tries to get a no-watermark MP4.
    TikTok exposes a special format with format_id containing 'h264_540p_'
    or the 'download_addr' format which has no watermark.
    Falls back through progressively less strict selectors.
    """
    return (
        # No-watermark formats (TikTok internal API)
        "download_addr/h264_540p_/h264_720p_"
        # Standard best video + audio merged
        "/bestvideo[ext=mp4]+bestaudio[ext=m4a]"
        "/bestvideo[ext=mp4]+bestaudio"
        "/best[ext=mp4]/best"
    )


def _tiktok_resolve_url(url: str) -> str:
    """
    Resolve TikTok short links (vm.tiktok.com, vt.tiktok.com) to full URLs.
    Also normalises mobile URLs to desktop format.
    """
    short_domains = ("vm.tiktok.com", "vt.tiktok.com", "m.tiktok.com")
    try:
        host = urlsplit(url).hostname or ""
        if any(host == domain or host.endswith("." + domain) for domain in short_domains):
            resolved = _resolve_platform_short_url(
                url, "tiktok", {"User-Agent": _TIKTOK_UA_DESKTOP}
            )
            print(f"[TikTok] short link → {resolved[:80]}")
            return resolved
    except Exception as e:
        print(f"[TikTok] short link resolution rejected: {e}")
        raise
    return url


def _tiktok_is_slideshow(info: dict) -> bool:
    """
    Detect TikTok slideshows (image carousels / photo posts).
    These have no video formats and can't be downloaded as MP4.
    """
    fmts = info.get("formats") or []
    has_video = any(
        (f.get("vcodec") or "none") != "none" and f.get("url") for f in fmts
    )
    # If the only formats are images or there's no video at all
    if not has_video and not info.get("url"):
        return True
    # TikTok slideshow posts often have _type=playlist with image entries
    if info.get("_type") == "playlist":
        entries = info.get("entries") or []
        if entries and all(
            (e.get("vcodec") or "none") == "none" for e in entries if e.get("formats")
        ):
            return True
    return False


def _tiktok_extract(url: str, extra: dict = {}, download: bool = False):
    """
    Try each TikTok client in _TIKTOK_CLIENT_CHAIN.
    Returns (info, label) on success.
    Raises on all failures.
    """
    url = _tiktok_resolve_url(url)
    last_exc = None
    max_proxy_retries = (
        max(1, min(2, len(_proxy_manager._proxies)))
        if _proxy_manager.has_proxies()
        else 1
    )

    for proxy_attempt in range(max_proxy_retries):
        current_proxy = _proxy_manager.current()

        for client_cfg in _TIKTOK_CLIENT_CHAIN:
            label = client_cfg["label"]
            try:
                print(
                    f"[TikTok] Trying client={label} proxy={current_proxy[:40] or 'direct'}"
                )
                opts = _tiktok_base_opts(download=download, proxy=current_proxy)
                opts["http_headers"] = client_cfg["http_headers"]
                if client_cfg.get("extractor_args"):
                    opts["extractor_args"] = client_cfg["extractor_args"]
                opts.update(extra)

                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(url, download=download)

                if not info:
                    print(f"[TikTok] ⚠️  client={label} returned None")
                    continue

                print(f"[TikTok] ✅ client={label}")
                _proxy_manager.record_success(current_proxy)
                return info, label

            except yt_dlp.utils.DownloadError as e:
                msg = str(e)
                last_exc = e
                print(f"[TikTok] ❌ client={label}: {msg[:160]}")

                if _is_proxy_error(msg):
                    print("[TikTok] 🔄 Proxy error — rotating")
                    _proxy_manager.rotate()
                    break  # try next proxy with all clients

                # Private / login-gated
                if any(
                    x in msg.lower()
                    for x in ["private", "login", "removed", "unavailable"]
                ):
                    raise

                _proxy_manager.record_failure(current_proxy)
                continue

            except Exception as e:
                msg = str(e)
                last_exc = e
                print(f"[TikTok] ❌ client={label} unexpected: {msg[:120]}")
                if _is_proxy_error(msg):
                    _proxy_manager.rotate()
                    break
                continue
        else:
            # Inner loop finished without proxy-rotate break — no point retrying same proxy
            break

    raise last_exc or yt_dlp.utils.DownloadError(
        "All TikTok clients failed — the video may be private, region-locked, or removed."
    )


def _tiktok_err(msg: str):
    """Map TikTok errors to clean HTTP responses."""
    m = msg.lower()
    if "private" in m:
        return jsonify({"error": "This TikTok is private", "reason": "private"}), 403
    if "removed" in m or "unavailable" in m or "not available" in m:
        return jsonify(
            {
                "error": "This TikTok has been removed or is unavailable",
                "reason": "unavailable",
            }
        ), 404
    if "login" in m:
        return jsonify(
            {"error": "Login required for this TikTok", "reason": "login_required"}
        ), 403
    if "429" in m or "too many requests" in m:
        return jsonify(
            {"error": "Rate limited by TikTok", "reason": "rate_limited"}
        ), 429
    if "region" in m or "country" in m:
        return jsonify(
            {"error": "Not available in this region", "reason": "geo_blocked"}
        ), 403
    return jsonify({"error": f"TikTok error: {msg[:300]}", "reason": "unknown"}), 500


# ── PASTE BLOCK 2 ─ TikTok endpoints ─────────────────────────────────────────
# Place this just before @app.route("/youtube/debug"...) in app.py.


@app.route("/tiktok/info", methods=["POST"])
def tiktok_info():
    """
    Fetch TikTok video metadata.
    Body: { "url": "https://www.tiktok.com/@user/video/123..." }
    Response:
      {
        "success": true,
        "type": "video" | "slideshow",
        "videoId": "...",
        "title": "...",
        "author": "...",
        "thumbnail": "...",
        "duration": 15,
        "formats": [{ "quality": "720p", "ext": "mp4", "url": "..." }]
      }
    """
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400

    try:
        info, client = _tiktok_extract(url, download=False)

        is_slideshow = _tiktok_is_slideshow(info)

        # Build format list
        fmts = info.get("formats") or []
        formats = []
        seen_heights = set()
        for f in fmts:
            h = f.get("height")
            u = f.get("url")
            vcodec = f.get("vcodec") or "none"
            if not u or vcodec == "none":
                continue
            label = f"{h}p" if h else "HD"
            if label in seen_heights:
                continue
            seen_heights.add(label)
            formats.append(
                {
                    "quality": label,
                    "ext": f.get("ext", "mp4"),
                    "url": u,
                    "format_id": f.get("format_id", ""),
                }
            )
        formats.sort(
            key=lambda x: (
                int(x["quality"].replace("p", "")) if x["quality"].endswith("p") else 0
            ),
            reverse=True,
        )

        # Thumbnail
        thumb = info.get("thumbnail") or ""
        if not thumb and info.get("thumbnails"):
            thumb = sorted(
                info["thumbnails"], key=lambda t: t.get("preference", 0) or 0
            )[-1].get("url", "")

        return jsonify(
            {
                "success": True,
                "client_used": client,
                "type": "slideshow" if is_slideshow else "video",
                "videoId": info.get("id", ""),
                "title": info.get("title") or info.get("description") or "",
                "author": info.get("uploader")
                or info.get("creator")
                or info.get("channel")
                or "",
                "thumbnail": thumb,
                "duration": info.get("duration") or 0,
                "formats": formats,
                "watermark_free": True,  # we always attempt no-watermark
            }
        )

    except yt_dlp.utils.DownloadError as e:
        return _tiktok_err(str(e))
    except Exception as e:
        return jsonify({"error": str(e)[:300]}), 500


@app.route("/tiktok/video", methods=["POST"])
def tiktok_video():
    """
    Download a TikTok video WITHOUT watermark.
    Body: { "url": "https://www.tiktok.com/@user/video/123..." }
    Returns: video/mp4 attachment
    """
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400

    tmp = tempfile.mkdtemp(prefix="vf_tiktok_")
    try:
        extra = {
            "format": _tiktok_nowater_format(),
            "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
            "merge_output_format": "mp4",
            "postprocessors": [
                {"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}
            ],
        }

        info, client = _tiktok_extract(url, extra=extra, download=True)

        # Check for slideshow (unsupported)
        if _tiktok_is_slideshow(info):
            return jsonify(
                {
                    "error": "This is a TikTok slideshow/photo post — video download not supported",
                    "reason": "slideshow",
                }
            ), 400

        f = find_file(tmp, "mp4")
        if not f:
            # Sometimes downloaded as webm — try that
            f = find_file(tmp, "webm")
        if not f:
            # Last resort: any file in tmp
            files = [
                os.path.join(tmp, x)
                for x in os.listdir(tmp)
                if os.path.isfile(os.path.join(tmp, x))
            ]
            f = files[0] if files else None

        if not f:
            cleanup(tmp)
            return jsonify({"error": "Download failed — no file produced"}), 500

        size_mb = os.path.getsize(f) / 1024 / 1024
        print(f"[TikTok video] ✅ client={client} {size_mb:.1f} MB")

        title = (
            info.get("title") or info.get("description") or info.get("id") or "tiktok"
        )
        safe_title = sanitize(title)

        return send_temp_file(f, tmp, "video/mp4", f"{safe_title}.mp4")

    except yt_dlp.utils.DownloadError as e:
        cleanup(tmp)
        return _tiktok_err(str(e))
    except Exception as e:
        cleanup(tmp)
        return jsonify({"error": str(e)[:300]}), 500


@app.route("/tiktok/audio", methods=["POST"])
def tiktok_audio():
    """
    Extract audio from a TikTok video as MP3.
    Body: { "url": "https://www.tiktok.com/@user/video/123..." }
    Returns: audio/mpeg attachment (.mp3)
    """
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401

    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400

    tmp = tempfile.mkdtemp(prefix="vf_tiktok_audio_")
    try:
        extra = {
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
            "postprocessors": [
                {
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "192",
                }
            ],
        }

        info, client = _tiktok_extract(url, extra=extra, download=True)

        f = find_file(tmp, "mp3")
        if not f:
            cleanup(tmp)
            return jsonify({"error": "MP3 conversion failed — check ffmpeg"}), 500

        size_kb = os.path.getsize(f) / 1024
        print(f"[TikTok audio] ✅ client={client} {size_kb:.0f} KB")

        title = (
            info.get("title") or info.get("description") or info.get("id") or "tiktok"
        )
        safe_title = sanitize(title)

        return send_temp_file(f, tmp, "audio/mpeg", f"{safe_title}.mp3")

    except yt_dlp.utils.DownloadError as e:
        cleanup(tmp)
        return _tiktok_err(str(e))
    except Exception as e:
        cleanup(tmp)
        return jsonify({"error": str(e)[:300]}), 500



# ══════════════════════════════════════════════════════════════════════════════
# FACEBOOK PUBLIC MEDIA
# ══════════════════════════════════════════════════════════════════════════════

def _facebook_extract(url: str, download: bool = False, extra: dict | None = None):
    """Extract public Facebook video metadata/media; private posts are not bypassed."""
    opts = _base_opts(download=download)
    opts.update({"noplaylist": True, "socket_timeout": 30})
    if extra:
        opts.update(extra)
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=download)


def _facebook_error(exc: Exception):
    message = str(exc)
    lower = message.lower()
    if any(x in lower for x in ("private", "login required", "log in")):
        return jsonify({"error": "This Facebook video is private or requires login", "reason": "private"}), 403
    if "429" in lower or "too many requests" in lower:
        return jsonify({"error": "Facebook rate limit reached", "reason": "rate_limited"}), 429
    if any(x in lower for x in ("not available", "deleted", "removed")):
        return jsonify({"error": "Facebook video is unavailable", "reason": "unavailable"}), 404
    return jsonify({"error": f"Facebook download failed: {message[:250]}", "reason": "download_failed"}), 502


@app.route("/facebook/info", methods=["POST"])
def facebook_info():
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    try:
        info = _facebook_extract(url)
        thumb = info.get("thumbnail") or ""
        if not thumb and info.get("thumbnails"):
            thumb = sorted(info["thumbnails"], key=lambda item: item.get("preference", 0) or 0)[-1].get("url", "")
        return jsonify({
            "success": True,
            "videoId": info.get("id", ""),
            "title": info.get("title", ""),
            "author": info.get("uploader") or info.get("channel") or "",
            "thumbnail": thumb,
            "duration": info.get("duration") or 0,
            "formats": build_formats(info),
        })
    except Exception as exc:
        return _facebook_error(exc)


@app.route("/facebook/video", methods=["POST"])
def facebook_video():
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    quality = data.get("quality", "720p").strip()
    height = HEIGHT_MAP.get(quality, 720)
    temp_dir = tempfile.mkdtemp(prefix="dz_facebook_video_")
    try:
        extra = {
            "format": (
                f"bestvideo[height<={height}][ext=mp4]+bestaudio[ext=m4a]"
                f"/best[height<={height}][ext=mp4]/best[height<={height}]/best"
            ),
            "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
            "merge_output_format": "mp4",
            "postprocessors": [{"key": "FFmpegVideoConvertor", "preferedformat": "mp4"}],
        }
        info = _facebook_extract(url, download=True, extra=extra)
        media_file = find_file(temp_dir, "mp4")
        if not media_file:
            cleanup(temp_dir)
            return jsonify({"error": "No MP4 file was produced"}), 502
        name = sanitize(info.get("title") or info.get("id") or "facebook_video")
        return send_temp_file(media_file, temp_dir, "video/mp4", f"{name}_{quality}.mp4")
    except Exception as exc:
        cleanup(temp_dir)
        return _facebook_error(exc)


@app.route("/facebook/audio", methods=["POST"])
def facebook_audio():
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    temp_dir = tempfile.mkdtemp(prefix="dz_facebook_audio_")
    try:
        extra = {
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "outtmpl": os.path.join(temp_dir, "%(id)s.%(ext)s"),
            "postprocessors": [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }],
        }
        info = _facebook_extract(url, download=True, extra=extra)
        media_file = find_file(temp_dir, "mp3")
        if not media_file:
            cleanup(temp_dir)
            return jsonify({"error": "MP3 conversion failed — check ffmpeg"}), 502
        name = sanitize(info.get("title") or info.get("id") or "facebook_audio")
        return send_temp_file(media_file, temp_dir, "audio/mpeg", f"{name}.mp3")
    except Exception as exc:
        cleanup(temp_dir)
        return _facebook_error(exc)


# ══════════════════════════════════════════════════════════════════════════════
# DEBUG
# ══════════════════════════════════════════════════════════════════════════════


@app.route("/youtube/debug", methods=["POST"])
def youtube_debug():
    if not check_auth():
        return jsonify({"error": "Unauthorized"}), 401
    data = request.get_json() or {}
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "URL required"}), 400
    results = {}
    for client, skip_protos, use_cookies, ua in _YT_CLIENT_CHAIN:
        try:
            opts = _yt_opts_for_client(client, skip_protos, use_cookies, ua)
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            fmts = info.get("formats") or []
            results[client] = {
                "ok": True,
                "total_formats": len(fmts),
                "video_formats": sum(
                    1
                    for f in fmts
                    if f.get("vcodec", "none") != "none" and f.get("url")
                ),
                "formats": [
                    {
                        "id": f.get("format_id"),
                        "ext": f.get("ext"),
                        "height": f.get("height"),
                        "vcodec": f.get("vcodec"),
                        "acodec": f.get("acodec"),
                        "note": f.get("format_note"),
                        "has_url": bool(f.get("url")),
                    }
                    for f in fmts
                ],
            }
        except Exception as e:
            results[client] = {"ok": False, "error": str(e)[:200]}
    return jsonify(results)


# Warm up PO token in background at startup
def _warmup():
    time.sleep(3)  # let gunicorn finish booting
    print("[startup] warming up PO token...")
    token, visitor = _get_po_token()
    if token:
        print(f"[startup] ✅ PO token ready")
    else:
        print(f"[startup] ❌ PO token not available — will retry on first request")


threading.Thread(target=_warmup, daemon=True).start()

# ══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
