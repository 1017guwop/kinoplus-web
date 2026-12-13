# -*- coding: utf-8 -*-
import concurrent.futures
import gzip
import hashlib
import html as html_lib
import http.cookiejar
import json
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET

from backend.settings_ctx import (
    BADGE_PROBE_BUDGET_SEC,
    BADGE_PROBE_REQ_TIMEOUT,
    BADGE_PROBE_WORKERS,
    HTTP_TIMEOUT,
    OPENSUBTITLES_REST_BASE,
    PREHRAJTO_USER_AGENT,
    WEBSHARE_API_BASE,
    WS_BADGE_CACHE_TTL,
    current_settings_copy,
    get_bool_setting,
    get_device_uuid,
    get_http_session,
    get_int_setting,
    get_prehrajto_settings,
    get_preferred_language_mode,
    get_setting,
    has_webshare_creds,
    load_ws_badge_cache,
    log,
    pooled_http_request,
    reset_request_settings,
    save_ws_badge_cache,
    set_request_settings,
)

try:
    import requests
except ImportError:
    requests = None

ALLOWED_VIDEO_EXT_RE = re.compile(r"\.(mp4|mkv|avi|mov|m4v)$", re.IGNORECASE)
SUBTITLE_EXT_RE = re.compile(r"\.(srt|vtt)$", re.IGNORECASE)
VIDEO_SUB_EXT_RE = re.compile(r"\.(?:mp4|mkv|avi|mov|m4v|srt|vtt)$", re.IGNORECASE)
ANY_EXT_RE = re.compile(r"\.[a-z0-9]{2,5}$", re.IGNORECASE)
LEADING_BRACKETS_RE = re.compile(r"^(?:\s*[\[(][^\]\)]*[\])]\s*[-–—:._]*)+")
BRACKETS_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
SCENE_SEP_RE = re.compile(r"[._\-]+")
DOT_UNDERSCORE_RE = re.compile(r"[._]+")
MULTI_SPACE_RE = re.compile(r"\s+")
QUERY_PUNCT_RE = re.compile(r"[.\-_:–—?!,;\"'„“‚‘`´/\\|~*+&]+")
SUBTITLE_SPLIT_RE = re.compile(r"^(.{2,}?)(?:\s*:\s*|\s+[–—-]\s+)(.+)$")
YEAR_FOUR_DIGITS_RE = re.compile(r"^\d{4}$")
NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
VALID_YEAR_TOKEN_RE = re.compile(r"^(19[5-9]\d|20[0-2]\d|2030)$")
SINGLE_DIGIT_RE = re.compile(r"^\d$")
HARMLESS_EP_RES_RE = re.compile(r"^(?:s\d{1,2}e\d{1,2}|\d{1,2}x\d{1,2}|\d+p|\d+bit)$")
EXPLICIT_SEASON_S_RE = re.compile(r"(?:^|[^a-z0-9])s(\d{1,2})(?=[\s._-]*(?:e\d|$|[^a-z0-9]))", re.IGNORECASE)
EXPLICIT_SEASON_X_RE = re.compile(r"(?:^|[^a-z0-9])(\d{1,2})x\d{1,2}(?:$|[^a-z0-9])", re.IGNORECASE)
RES_4K_RE = re.compile(r"(^|[\s._\-\[\]()])(2160p|4k|uhd)([\s._\-.\[\]()]|$)", re.IGNORECASE)
RES_1080_RE = re.compile(r"(^|[\s._\-\[\]()])(1080p|1080i|fullhd|fhd)([\s._\-.\[\]()]|$)", re.IGNORECASE)
RES_720_RE = re.compile(r"(^|[\s._\-\[\]()])(720p|hd)([\s._\-.\[\]()]|$)", re.IGNORECASE)
BARE_DABING_RE = re.compile(r"(?:^|[\s._\-\[\]()+,/])dabing(?=$|[\s._\-\[\]()+,/])")
CZ_SUB_PHRASE_RE = re.compile(r"(?:titulky|cz[\s._+\-]*tit|cz[\s._+\-]*sub|sub[\s._+\-]*cz)")
SK_SUB_PHRASE_RE = re.compile(r"(?:titulkysk|sk[\s._+\-]*tit|sk[\s._+\-]*sub|sub[\s._+\-]*sk|slovenske[\s._-]*tit\w*)")
CODEC_HEVC_RE = re.compile(r"\b(hevc|x265|h\.?265)\b")
CODEC_AVC_RE = re.compile(r"\b(avc|x264|h\.?264)\b")
CODEC_XVID_RE = re.compile(r"\b(xvid|divx)\b")
HDR_DOVI_RE = re.compile(r"\b(dovi|dolby[\s._-]*vision|dv)\b")
HDR_10_RE = re.compile(r"\bhdr10\+?\b")
HDR_ANY_RE = re.compile(r"\bhdr10\+?\b|\bhdr\b")
HDR_PLAIN_RE = re.compile(r"\bhdr\b")
SOURCE_WEB_RE = re.compile(r"\b(web[\s._-]*dl|web[\s._-]*rip|webrip|nf|amzn|dsnp|atvp|hmax)\b")
SOURCE_BLURAY_RE = re.compile(r"\b(blu[\s._-]*ray|bluray|bdrip|brrip|remux)\b")
SOURCE_HDTV_RE = re.compile(r"\b(hdtv|tvrip)\b")
SOURCE_DVD_RE = re.compile(r"\bdvdrip\b")
AUDIO_DOLBY_RE = re.compile(r"\b(dd\+|ddp|eac3|ac3|dolby|atmos|truehd)\b")
SUB_LANG_CZ_RE = re.compile(r"(^|[\s._\-\[\]])(cz|cze|ces|czech|ceske)([\s._\-.\]]|$)")
SUB_LANG_SK_RE = re.compile(r"(^|[\s._\-\[\]])(sk|svk|slo|slovak|slovenske)([\s._\-.\]]|$)")
SUB_LANG_EN_RE = re.compile(r"(^|[\s._\-\[\]])(en|eng|english)([\s._\-.\]]|$)")
SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9_-]")
NON_DIGIT_RE = re.compile(r"\D")
HTML_TAG_RE = re.compile(r"<[^>]+>")
SRT_TIME_LINE_RE = re.compile(r"(\d{2}:\d{2}:\d{2}),(\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2}),(\d{3})")

_EPISODE_RE_CACHE = {}
_EPISODE_RE_LOCK = threading.Lock()

JUNK_FILE_RE = re.compile(
    r"(?:^|[^a-z0-9])(teaser|ukazka|gameplay|walkthrough|playthrough|"
    r"ps4|ps5|xbox|let'?s[\s._-]*play|twitch|arcadebulls)"
    r"(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
SAMPLE_TRAILER_RE = re.compile(
    r"(?:^|[.\s_\-\[\]\(\)])(?:sample|trailer)(?=$|[.\s_\-\[\]\(\)])",
    re.IGNORECASE,
)
KINORIP_RE = re.compile(
    r"(?:^|[.\s_\-\[\]\(\)])"
    r"(?:cam|camrip|hdcam|hqcam|ts|tsrip|telesync|hdts|pdvd|tc|telecine|hdtc|"
    r"scr|screener|dvdscr|bdscr|r5|r6|wp|workprint|"
    r"kinorip|kino[\s._-]+rip|kinoverze|kino[\s._-]+verze|z[\s._-]+kina|kamerovka)"
    r"(?=$|[.\s_\-\[\]\(\)])",
    re.IGNORECASE,
)
GAMING_DATE_RE = re.compile(
    r"(?:^|[^0-9])(?:19\d{2}|20[0-3]\d)(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?:$|[^0-9])"
)

STOP_WORDS = {
    "the", "a", "an", "of", "and", "or", "in", "on", "at", "to", "for", "by",
    "with", "from", "as", "is", "na", "v", "ve", "z", "ze", "s", "se", "k",
    "ke", "u", "o", "od", "do", "pro", "pri", "nad", "pod", "i",
}

HARMLESS_PREFIX_TOKENS = {
    "cz", "sk", "en", "eng", "cze", "slk", "dab", "dabing", "dub", "tit",
    "titulky", "sub", "subs", "hd", "fhd", "fullhd", "uhd", "4k", "2160p",
    "1080p", "1080i", "720p", "480p", "sd", "hdr", "hdr10", "dv", "dovi",
    "hevc", "h265", "x265", "h264", "x264", "avc", "xvid", "web", "webdl",
    "webrip", "bluray", "bdrip", "brrip", "dvdrip", "hdtv", "remux", "new",
    "novy", "film", "serial", "topserialy", "topserial", "bombuj", "kukaj",
    "prehrajto", "webshare", "slechta", "czsk", "skcz", "czen", "encz", "dolby", "atmos",
}

CATALOG_TAG_ORDER = ["CZ", "CZ+Tit", "SK", "SK+Tit"]
ITOA64 = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

_WS_SESSION_LOCK = threading.Lock()
_WS_SESSION_MEM = {}
_PT_SESSION_LOCK = threading.Lock()
_PT_SESSION_MEM = {}
_SUBTITLE_MEM_LOCK = threading.Lock()
_SUBTITLE_MEM = {}

_ORIG_URLLIB_OPEN = urllib.request.urlopen


def clear_scraper_sessions():
    with _WS_SESSION_LOCK:
        _WS_SESSION_MEM.clear()
    with _PT_SESSION_LOCK:
        _PT_SESSION_MEM.clear()
    with _SUBTITLE_MEM_LOCK:
        _SUBTITLE_MEM.clear()


# =============================================================================
# Webshare.cz Authentication & API
# =============================================================================

def _to64(value, count):
    out = []
    for _ in range(count):
        out.append(ITOA64[value & 0x3F])
        value >>= 6
    return "".join(out)


def md5_crypt(password, salt):
    if salt.startswith("$1$"):
        salt = salt[3:]
    if "$" in salt:
        salt = salt.split("$", 1)[0]
    salt = salt[:8]

    pw_bytes = password.encode("utf-8")
    salt_bytes = salt.encode("utf-8")
    magic = b"$1$"

    alt_ctx = hashlib.md5(pw_bytes + salt_bytes + pw_bytes).digest()
    ctx = bytearray(pw_bytes + magic + salt_bytes)
    pw_len = len(pw_bytes)

    remaining = pw_len
    while remaining > 0:
        take = min(16, remaining)
        ctx.extend(alt_ctx[:take])
        remaining -= 16

    i = pw_len
    while i > 0:
        ctx.extend(b"\x00" if (i & 1) else pw_bytes[:1])
        i >>= 1

    final = hashlib.md5(bytes(ctx)).digest()

    for r in range(1000):
        round_ctx = bytearray()
        round_ctx.extend(pw_bytes if (r & 1) else final)
        if r % 3 != 0:
            round_ctx.extend(salt_bytes)
        if r % 7 != 0:
            round_ctx.extend(pw_bytes)
        round_ctx.extend(final if (r & 1) else pw_bytes)
        final = hashlib.md5(bytes(round_ctx)).digest()

    rearranged = (
        _to64((final[0] << 16) | (final[6] << 8) | final[12], 4)
        + _to64((final[1] << 16) | (final[7] << 8) | final[13], 4)
        + _to64((final[2] << 16) | (final[8] << 8) | final[14], 4)
        + _to64((final[3] << 16) | (final[9] << 8) | final[15], 4)
        + _to64((final[4] << 16) | (final[10] << 8) | final[5], 4)
        + _to64(final[11], 2)
    )
    return f"$1${salt}${rearranged}"


def compute_webshare_auth(username, password, salt):
    crypted = md5_crypt(password, salt)
    password_hash = hashlib.sha1(crypted.encode("utf-8")).hexdigest()
    digest_input = f"{username}:Webshare:{password_hash}".encode("utf-8")
    digest = hashlib.md5(digest_input).hexdigest()
    return password_hash, digest


def _credential_fingerprint(username, password):
    return hashlib.sha256(f"{username}\x00{password}".encode("utf-8")).hexdigest()


def post_webshare(endpoint, params, timeout=HTTP_TIMEOUT):
    url = f"{WEBSHARE_API_BASE}/{endpoint.strip('/')}/"
    encoded = urllib.parse.urlencode({k: str(v) for k, v in params.items()}).encode("utf-8")
    xml_bytes = pooled_http_request(
        url,
        method="POST",
        data=encoded,
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Accept": "text/xml, application/xml, */*",
        },
        timeout=timeout,
    )
    return ET.fromstring(xml_bytes.decode("utf-8", errors="replace"))


def _xml_text(parent, tag, default=""):
    if parent is None:
        return default
    el = parent.find(tag)
    if el is not None and el.text is not None:
        return el.text.strip()
    return default


def _xml_int(parent, tag, default=0):
    txt = _xml_text(parent, tag, "")
    try:
        return int(txt)
    except (ValueError, TypeError):
        return default


def extract_raw_files_from_xml(root):
    if root is None:
        return []
    out = []
    for node in root.findall(".//file"):
        ident = _xml_text(node, "ident")
        name = _xml_text(node, "name")
        if not ident or not name:
            continue
        out.append({
            "ident": ident,
            "name": name,
            "size": _xml_int(node, "size", 0),
            "password": _xml_text(node, "password", "0"),
            "positive_votes": _xml_int(node, "positive_votes", 0),
            "negative_votes": _xml_int(node, "negative_votes", 0),
            "type": _xml_text(node, "type", ""),
        })
    return out


def ensure_webshare_token(force_refresh=False, timeout=HTTP_TIMEOUT):
    username = get_setting("webshare_username", "").strip()
    password = get_setting("webshare_password", "")

    if not username or not password:
        raise RuntimeError("Zadejte přihlašovací údaje Webshare.cz v nastavení.")

    cred_hash = _credential_fingerprint(username, password)
    if not force_refresh:
        with _WS_SESSION_LOCK:
            cached = _WS_SESSION_MEM.get(cred_hash)
            if cached and cached.get("token"):
                return cached["token"]

    salt_root = post_webshare("salt", {"username_or_email": username}, timeout=timeout)
    if _xml_text(salt_root, "status").upper() != "OK":
        raise RuntimeError(_xml_text(salt_root, "message", "Účet Webshare.cz nebyl nalezen."))

    salt = _xml_text(salt_root, "salt")
    if not salt:
        raise RuntimeError("Server Webshare.cz nevrátil salt pro přihlášení.")

    password_hash, digest = compute_webshare_auth(username, password, salt)
    login_root = post_webshare(
        "login",
        {
            "username_or_email": username,
            "password": password_hash,
            "digest": digest,
            "keep_logged_in": 1,
        },
        timeout=timeout,
    )
    if _xml_text(login_root, "status").upper() != "OK":
        raise RuntimeError(_xml_text(login_root, "message", "Nesprávné přihlašovací údaje Webshare.cz."))

    token = _xml_text(login_root, "token")
    if not token:
        raise RuntimeError("Webshare.cz nevrátil přístupový token (wst).")

    with _WS_SESSION_LOCK:
        _WS_SESSION_MEM[cred_hash] = {"token": token, "ts": time.time()}
    return token


def clear_webshare_token():
    username = get_setting("webshare_username", "").strip()
    password = get_setting("webshare_password", "")
    if not username or not password:
        return
    cred_hash = _credential_fingerprint(username, password)
    with _WS_SESSION_LOCK:
        _WS_SESSION_MEM.pop(cred_hash, None)


def _is_webshare_auth_error(msg):
    low = str(msg or "").lower()
    return any(
        k in low
        for k in ("user", "token", "login", "logged", "session", "auth", "wst", "unauthorized", "not logged")
    )


def _is_webshare_vip_error(msg):
    low = str(msg or "").lower()
    return any(k in low for k in ("vip", "limit", "slot", "premium", "credit", "paid"))


def post_webshare_auth(endpoint, params):
    token = ensure_webshare_token(force_refresh=False)
    payload = dict(params)
    payload["wst"] = token
    root = post_webshare(endpoint, payload)
    status = _xml_text(root, "status").upper()
    if status != "OK":
        msg = _xml_text(root, "message", "")
        if _is_webshare_auth_error(msg):
            token = ensure_webshare_token(force_refresh=True)
            payload["wst"] = token
            root = post_webshare(endpoint, payload)
    return root


def check_webshare_vip_active():
    try:
        root = post_webshare_auth("user_data", {})
        if _xml_text(root, "status").upper() != "OK":
            return True, 0
        is_vip = _xml_text(root, "vip", "0") == "1"
        vip_days = _xml_int(root, "vip_days", 0)
        return is_vip, vip_days
    except Exception:
        return True, 0


def get_webshare_file_link(ident, download_type="video_stream"):
    token = ensure_webshare_token(force_refresh=False)
    dev_uuid = get_device_uuid()

    def _request_file_link(wst_token):
        return post_webshare(
            "file_link",
            {
                "ident": ident,
                "wst": wst_token,
                "download_type": download_type,
                "force_https": 1,
                "device_uuid": dev_uuid,
            },
        )

    link_root = _request_file_link(token)
    status = _xml_text(link_root, "status").upper()
    stream_url = _xml_text(link_root, "link")

    needs_relogin = (
        status != "OK"
        or not stream_url
        or not stream_url.startswith(("http://", "https://"))
        or "/300000/" in stream_url
    )
    if needs_relogin:
        log("Webshare /api/file_link/ vrátil chybu nebo /300000/ – obnovuji token.")
        clear_webshare_token()
        fresh_token = ensure_webshare_token(force_refresh=True)
        link_root = _request_file_link(fresh_token)
        status = _xml_text(link_root, "status").upper()
        stream_url = _xml_text(link_root, "link")

    if status != "OK":
        msg = _xml_text(link_root, "message", "Nepodařilo se získat přímý odkaz ze Webshare.cz.")
        if _is_webshare_vip_error(msg):
            raise RuntimeError("Váš Webshare.cz VIP účet vypršel nebo není aktivní.")
        is_vip, _ = check_webshare_vip_active()
        if not is_vip:
            raise RuntimeError("Váš Webshare.cz VIP účet vypršel nebo není aktivní.")
        raise RuntimeError(msg)
    if not stream_url or not stream_url.startswith(("http://", "https://")):
        raise RuntimeError("Neplatná URL adresa z Webshare.cz.")
    if "/300000/" in stream_url:
        raise RuntimeError("Webshare.cz vrátil omezený free odkaz (/300000/) – zkontrolujte VIP předplatné.")
    return stream_url


def verify_webshare_account():
    ensure_webshare_token(force_refresh=True)
    root = post_webshare_auth("user_data", {})
    if _xml_text(root, "status").upper() != "OK":
        raise RuntimeError(_xml_text(root, "message", "Nepodařilo se ověřit uživatele."))
    uname = _xml_text(root, "username") or get_setting("webshare_username", "")
    is_vip = _xml_text(root, "vip", "0") == "1"
    vip_days = _xml_int(root, "vip_days", 0)
    vip_until = _xml_text(root, "vip_until", "")
    info_text = f"VIP aktivní: zbývá {vip_days} dní" if is_vip else "Účet zdarma (bez aktivního VIP)"
    return {
        "ok": True,
        "username": uname,
        "vip": is_vip,
        "vip_days": vip_days,
        "vip_until": vip_until,
        "info": info_text,
    }


# =============================================================================
# Přehraj.to Scraper & Resolver
# =============================================================================

PREHRAJTO_BASE_URL = "https://prehraj.to"
PREHRAJTO_HEADERS = {
    "User-Agent": PREHRAJTO_USER_AGENT,
    "Accept-Language": "cs,sk;q=0.9,en;q=0.8",
}
PREHRAJTO_COOKIE_TTL = 6 * 3600
PREHRAJTO_SEARCH_BUDGET_SEC = 3.5

PREHRAJTO_A_TAG_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.IGNORECASE | re.DOTALL)
PREHRAJTO_HREF_RE = re.compile(r"""href\s*=\s*(?:["']([^"']*)["']|([^\s>]+))""", re.IGNORECASE)
PREHRAJTO_HEADER_LINKS_RE = re.compile(
    r"""<ul\b[^>]*class\s*=\s*["'][^"']*header__links[^"']*["'][^>]*>(.*?)</ul>""",
    re.IGNORECASE | re.DOTALL,
)
PREHRAJTO_COLOR_GREEN_RE = re.compile(
    r"""<span\b[^>]*class\s*=\s*["'][^"']*color-green[^"']*["'][^>]*>(.*?)</span>""",
    re.IGNORECASE | re.DOTALL,
)
PREHRAJTO_LINK_CARD_RE = re.compile(
    r"""<a\b(?=[^>]*class\s*=\s*["'][^"']*video--link[^"']*["'])(?=[^>]*href\s*=\s*["']([^"']+)["'])[^>]*>(.*?)</a>""",
    re.IGNORECASE | re.DOTALL,
)
PREHRAJTO_TITLE_TAG_RE = re.compile(
    r"""<h3\b[^>]*class\s*=\s*["'][^"']*video__title[^"']*["'][^>]*>(.*?)</h3>""",
    re.IGNORECASE | re.DOTALL,
)
PREHRAJTO_SIZE_TAG_RE = re.compile(
    r"""<div\b[^>]*class\s*=\s*["'][^"']*video__tag--size[^"']*["'][^>]*>(.*?)</div>""",
    re.IGNORECASE | re.DOTALL,
)
PREHRAJTO_SIZE_VALUE_RE = re.compile(r"([\d.,]+)\s*(TB|GB|GiB|MB|MiB|KB|KiB|B)\b", re.IGNORECASE)
PREHRAJTO_SCRIPT_TAG_RE = re.compile(r"<script\b[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)
PREHRAJTO_SOURCES_VAR_RE = re.compile(r"(?:var\s+)?sources\s*[:=]\s*(\[.*?\])(?:\s*;|\s*,|\s*\n)", re.IGNORECASE | re.DOTALL)
PREHRAJTO_SOURCE_TAG_RE = re.compile(r"<source\b([^>]*)>", re.IGNORECASE | re.DOTALL)
PREHRAJTO_VIDEO_PATTERNS = (
    re.compile(r'file\s*:\s*["\']([^"\']+\.(?:mp4|mkv|avi|m3u8|ts)[^"\']*)["\']', re.IGNORECASE),
    re.compile(r'src\s*:\s*["\']([^"\']+\.(?:mp4|mkv|avi|m3u8|ts)[^"\']*)["\']', re.IGNORECASE),
    re.compile(r'"file"\s*:\s*"([^"]+\.(?:mp4|mkv|avi|m3u8|ts)[^"]*)"', re.IGNORECASE),
    re.compile(r'<source[^>]+src=["\']([^"\']+\.(?:mp4|mkv|avi|m3u8|ts)[^"\']*)["\']', re.IGNORECASE),
    re.compile(r'["\']?(https?://[^"\'>\s]+\.(?:mp4|mkv|avi|m3u8|ts)(?:\?[^"\'>\s]*)?)["\']?', re.IGNORECASE),
)
PREHRAJTO_TRACKS_VAR_RE = re.compile(r"var\s+tracks\s*=\s*(\[.*?\])\s*;", re.IGNORECASE | re.DOTALL)
PREHRAJTO_VIDEO_LINK_HREF_RE = re.compile(
    r"""<a\b[^>]*class\s*=\s*["'][^"']*video--link[^"']*["'][^>]*href\s*=\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
PREHRAJTO_RES_4K_RE = re.compile(r"\b(?:2160p?|4k|uhd)\b")
PREHRAJTO_RES_1440_RE = re.compile(r"\b1440p?\b")
PREHRAJTO_RES_1080_RE = re.compile(r"\b1080p?\b")
PREHRAJTO_RES_720_RE = re.compile(r"\b720p?\b")
PREHRAJTO_RES_480_RE = re.compile(r"\b480p?\b")
PREHRAJTO_RES_360_RE = re.compile(r"\b360p?\b")
PREHRAJTO_RES_NUM_RE = re.compile(r"\b(\d{3,4})p\b")
PREHRAJTO_JS_KEYS_RE = re.compile(r"([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:")
PREHRAJTO_JS_SINGLE_Q_RE = re.compile(r"'([^'\\]*(?:\\.[^'\\]*)*)'")
PREHRAJTO_JS_TRAILING_COMMA_RE = re.compile(r",\s*([\]}])")
PREHRAJTO_OBJ_BLOCK_RE = re.compile(r"\{([^{}]+)\}", re.DOTALL)
PREHRAJTO_OBJ_FILE_RE = re.compile(r"""["']?(?:file|src|url)["']?\s*:\s*["']([^"']+)["']""", re.IGNORECASE)
PREHRAJTO_OBJ_LABEL_RE = re.compile(r"""["']?(?:label|res|quality|size)["']?\s*:\s*["']([^"']*)["']""", re.IGNORECASE)
PREHRAJTO_TRACK_SRC_RE = re.compile(r"""["']?src["']?\s*:\s*["']([^"']+)["']""")
PREHRAJTO_TRACK_LABEL_RE = re.compile(r"""["']?label["']?\s*:\s*["']([^"']*)["']""")
PREHRAJTO_TRACK_LANG_RE = re.compile(r"""["']?srclang["']?\s*:\s*["']([^"']*)["']""")
PREHRAJTO_HAS_SOURCES_RE = re.compile(r"(?:var\s+)?sources\s*[:=]\s*\[")
PREHRAJTO_ATTR_SRC_RE = re.compile(r"""src\s*=\s*["']([^"']+)["']""", re.IGNORECASE)
PREHRAJTO_ATTR_LABEL_RE = re.compile(r"""(?:label|res|title|size)\s*=\s*["']([^"']*)["']""", re.IGNORECASE)
PREHRAJTO_VIDEO_SRC_TAG_RE = re.compile(r"""<video\b[^>]*src\s*=\s*["']([^"']+)["']""", re.IGNORECASE)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _prehrajto_cred_fingerprint(email, password):
    return hashlib.sha256(f"{email}\x00{password}".encode("utf-8")).hexdigest()


def _load_prehrajto_session(email, password):
    key = _prehrajto_cred_fingerprint(email, password)
    with _PT_SESSION_LOCK:
        data = _PT_SESSION_MEM.get(key)
    if not data:
        return None
    try:
        ts = float(data.get("timestamp") or 0)
    except (ValueError, TypeError):
        return None
    if time.time() - ts > PREHRAJTO_COOKIE_TTL:
        return None
    cookies = data.get("cookies")
    if not isinstance(cookies, dict):
        return None
    return {
        "cookies": dict(cookies),
        "logged_in": bool(data.get("logged_in")),
        "premium": bool(data.get("premium")),
        "status_text": str(data.get("status_text") or ""),
    }


def _save_prehrajto_session(email, password, cookies, logged_in, premium, status_text):
    key = _prehrajto_cred_fingerprint(email, password)
    clean_cookies = {str(k): str(v) for k, v in (cookies or {}).items() if k}
    with _PT_SESSION_LOCK:
        _PT_SESSION_MEM[key] = {
            "timestamp": time.time(),
            "cookies": clean_cookies,
            "logged_in": bool(logged_in),
            "premium": bool(premium),
            "status_text": str(status_text or ""),
        }


def clear_prehrajto_session():
    _, email, password = get_prehrajto_settings()
    if not email or not password:
        return
    key = _prehrajto_cred_fingerprint(email, password)
    with _PT_SESSION_LOCK:
        _PT_SESSION_MEM.pop(key, None)


def _prehrajto_request_ex(
    method,
    url,
    data=None,
    cookies=None,
    headers=None,
    allow_redirects=True,
    timeout=HTTP_TIMEOUT,
    stream_probe=False,
):
    req_headers = dict(PREHRAJTO_HEADERS)
    if headers:
        req_headers.update(headers)

    cookie_dict = {str(k): str(v) for k, v in (cookies or {}).items() if k}

    if requests is not None and urllib.request.urlopen is _ORIG_URLLIB_OPEN:
        sess = requests.Session()
        sess.headers.update(req_headers)
        for ck_name, ck_val in cookie_dict.items():
            sess.cookies.set(ck_name, ck_val, domain="prehraj.to", path="/")
        resp = sess.request(
            method=method.upper(),
            url=url,
            data=data,
            allow_redirects=allow_redirects,
            timeout=(2.5, max(0.5, float(timeout[1] if isinstance(timeout, tuple) else timeout))),
            stream=bool(stream_probe),
        )
        try:
            status = resp.status_code
            resp_headers = dict(resp.headers)
            final_url = str(getattr(resp, "url", "") or url)
            content = b"" if stream_probe else (resp.content or b"")
            out_cookies = dict(cookie_dict)
            for c in sess.cookies:
                out_cookies[c.name] = c.value
            return status, resp_headers, content, out_cookies, final_url
        finally:
            try:
                resp.close()
            except Exception:
                pass

    jar = http.cookiejar.CookieJar()
    for ck_name, ck_val in cookie_dict.items():
        jar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name=ck_name,
                value=ck_val,
                port=None,
                port_specified=False,
                domain=".prehraj.to",
                domain_specified=True,
                domain_initial_dot=True,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
            )
        )

    handlers = [urllib.request.HTTPCookieProcessor(jar)]
    if not allow_redirects:
        handlers.append(_NoRedirectHandler())
    opener = urllib.request.build_opener(*handlers)

    body_bytes = None
    if data is not None:
        if isinstance(data, dict):
            body_bytes = urllib.parse.urlencode(data).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/x-www-form-urlencoded; charset=UTF-8")
        elif isinstance(data, str):
            body_bytes = data.encode("utf-8")
        else:
            body_bytes = data

    sock_t = float(timeout[1] if isinstance(timeout, (tuple, list)) else timeout)
    req = urllib.request.Request(url, data=body_bytes, method=method.upper(), headers=req_headers)
    final_url = url
    try:
        with opener.open(req, timeout=sock_t) as resp:
            status = getattr(resp, "status", resp.getcode())
            resp_headers = dict(resp.headers.items())
            final_url = str(getattr(resp, "geturl", lambda: url)() or url)
            content = b"" if stream_probe else resp.read()
    except urllib.error.HTTPError as exc:
        if not allow_redirects and 300 <= exc.code < 400:
            status = exc.code
            resp_headers = dict(exc.headers.items()) if exc.headers else {}
            final_url = str(getattr(exc, "geturl", lambda: url)() or url)
            content = b"" if stream_probe else (exc.read() if hasattr(exc, "read") else b"")
        else:
            raise

    out_cookies = dict(cookie_dict)
    for c in jar:
        out_cookies[c.name] = c.value
    return status, resp_headers, content, out_cookies, final_url


def _prehrajto_request(method, url, data=None, cookies=None, headers=None, allow_redirects=True, timeout=HTTP_TIMEOUT):
    status, resp_headers, content, out_cookies, _ = _prehrajto_request_ex(
        method,
        url,
        data=data,
        cookies=cookies,
        headers=headers,
        allow_redirects=allow_redirects,
        timeout=timeout,
        stream_probe=False,
    )
    return status, resp_headers, content, out_cookies


def _parse_prehrajto_account_html(html_text):
    if isinstance(html_text, bytes):
        html_text = html_text.decode("utf-8", errors="replace")

    logged_in = False
    for m in PREHRAJTO_A_TAG_RE.finditer(html_text):
        attrs = m.group(1) or ""
        inner = html_lib.unescape(HTML_TAG_RE.sub("", m.group(2) or "")).lower()
        href_m = PREHRAJTO_HREF_RE.search(attrs)
        href = ((href_m.group(1) or href_m.group(2) or "") if href_m else "").lower()
        if "logout" in href or "odhlas" in href or "odhlás" in inner or "odhlas" in inner:
            logged_in = True
            break

    premium = False
    status_text = ""
    links_m = PREHRAJTO_HEADER_LINKS_RE.search(html_text)
    if links_m:
        green_m = PREHRAJTO_COLOR_GREEN_RE.search(links_m.group(1))
        if green_m:
            premium = True
            logged_in = True
            status_text = html_lib.unescape(HTML_TAG_RE.sub("", green_m.group(1))).strip()

    return logged_in, premium, status_text


def prehrajto_login(email, password, timeout=HTTP_TIMEOUT):
    login_headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Accept": "application/json",
    }
    login_data = {
        "password": password,
        "email": email,
        "remember_login": "on",
        "login": "Prihlásiť sa",
        "_do": "loginDialog-login-loginForm-submit",
    }
    _, _, _, cookies = _prehrajto_request("GET", f"{PREHRAJTO_BASE_URL}/", timeout=timeout)
    _, _, _, cookies = _prehrajto_request(
        "POST",
        f"{PREHRAJTO_BASE_URL}/?frm=loginDialog-login-loginForm",
        data=login_data,
        cookies=cookies,
        headers=login_headers,
        timeout=timeout,
    )
    _, _, body, cookies = _prehrajto_request(
        "POST",
        f"{PREHRAJTO_BASE_URL}/",
        data=b"",
        cookies=cookies,
        timeout=timeout,
    )
    logged_in, premium, status_text = _parse_prehrajto_account_html(body)
    return {
        "logged_in": logged_in,
        "premium": premium,
        "status_text": status_text,
        "cookies": cookies,
    }


def ensure_prehrajto_session(force_refresh=False, timeout=HTTP_TIMEOUT):
    enabled, email, password = get_prehrajto_settings()
    if not enabled or not email or not password:
        return None

    if not force_refresh:
        cached = _load_prehrajto_session(email, password)
        if cached and (cached.get("logged_in") or cached.get("premium")) and cached.get("cookies"):
            return cached

    try:
        status = prehrajto_login(email, password, timeout=timeout)
        if status.get("logged_in") or status.get("premium"):
            _save_prehrajto_session(
                email,
                password,
                status.get("cookies") or {},
                status.get("logged_in", False),
                status.get("premium", False),
                status.get("status_text", ""),
            )
            return status
        clear_prehrajto_session()
    except Exception as exc:
        log(f"Přehraj.to přihlášení přeskočeno: {exc}")
    return None


def verify_prehrajto_account():
    _, email, password = get_prehrajto_settings()
    if not email or not password:
        raise RuntimeError("Nejprve zadejte e-mail a heslo pro Přehraj.to v nastavení.")
    clear_prehrajto_session()
    status = prehrajto_login(email, password, timeout=HTTP_TIMEOUT)
    if status.get("premium"):
        _save_prehrajto_session(email, password, status.get("cookies") or {}, True, True, status.get("status_text", ""))
        info = status.get("status_text") or "Aktivní"
        return {
            "ok": True,
            "logged_in": True,
            "premium": True,
            "email": email,
            "status_text": info,
            "info": f"Premium aktivní ({info})",
        }
    if status.get("logged_in"):
        _save_prehrajto_session(email, password, status.get("cookies") or {}, True, False, "")
        return {
            "ok": True,
            "logged_in": True,
            "premium": False,
            "email": email,
            "status_text": "",
            "info": "Přihlášeno (bez aktivního Premium)",
        }
    return {
        "ok": False,
        "logged_in": False,
        "premium": False,
        "email": email,
        "status_text": "",
        "info": "Neplatné přihlašovací údaje",
    }


def parse_prehrajto_size_bytes(size_text):
    m = PREHRAJTO_SIZE_VALUE_RE.search(str(size_text or ""))
    if not m:
        return 0
    try:
        num = float(m.group(1).replace(",", "."))
    except (ValueError, TypeError):
        return 0
    unit = m.group(2).upper()
    mult = {
        "B": 1,
        "KB": 1024,
        "KIB": 1024,
        "MB": 1024 ** 2,
        "MIB": 1024 ** 2,
        "GB": 1024 ** 3,
        "GIB": 1024 ** 3,
        "TB": 1024 ** 4,
    }.get(unit, 1)
    return int(num * mult)


def parse_prehrajto_search_results(html_text):
    if isinstance(html_text, bytes):
        html_text = html_text.decode("utf-8", errors="replace")

    results = []
    seen_paths = set()

    for m in PREHRAJTO_LINK_CARD_RE.finditer(html_text):
        href = html_lib.unescape((m.group(1) or "").strip())
        inner = m.group(2) or ""
        t_m = PREHRAJTO_TITLE_TAG_RE.search(inner)
        if not href or not t_m:
            continue
        title = html_lib.unescape(HTML_TAG_RE.sub("", t_m.group(1))).strip()
        if not title:
            continue
        s_m = PREHRAJTO_SIZE_TAG_RE.search(inner)
        size_bytes = parse_prehrajto_size_bytes(HTML_TAG_RE.sub("", s_m.group(1))) if s_m else 0
        pt_path = urllib.parse.urlparse(href).path or href
        if not pt_path.startswith("/"):
            pt_path = "/" + pt_path
        if pt_path in seen_paths:
            continue
        seen_paths.add(pt_path)
        norm_name = title if ALLOWED_VIDEO_EXT_RE.search(title) else f"{title}.mp4"
        results.append({
            "ident": pt_path,
            "pt_path": pt_path,
            "name": norm_name,
            "size": size_bytes,
            "password": "0",
            "source": "prehrajto",
        })

    if not results:
        titles = [html_lib.unescape(HTML_TAG_RE.sub("", t)).strip() for t in PREHRAJTO_TITLE_TAG_RE.findall(html_text)]
        sizes = [parse_prehrajto_size_bytes(HTML_TAG_RE.sub("", s)) for s in PREHRAJTO_SIZE_TAG_RE.findall(html_text)]
        hrefs = [html_lib.unescape(h.strip()) for h in PREHRAJTO_VIDEO_LINK_HREF_RE.findall(html_text)]
        for idx, (title, href) in enumerate(zip(titles, hrefs)):
            if not title or not href:
                continue
            pt_path = urllib.parse.urlparse(href).path or href
            if not pt_path.startswith("/"):
                pt_path = "/" + pt_path
            if pt_path in seen_paths:
                continue
            seen_paths.add(pt_path)
            size_bytes = sizes[idx] if idx < len(sizes) else 0
            norm_name = title if ALLOWED_VIDEO_EXT_RE.search(title) else f"{title}.mp4"
            results.append({
                "ident": pt_path,
                "pt_path": pt_path,
                "name": norm_name,
                "size": size_bytes,
                "password": "0",
                "source": "prehrajto",
            })

    return results


def _build_prehrajto_queries(title_cs="", title_original="", year="", media_type="movie", season=None, episode=None):
    queries = []
    seen = set()

    def _add(q):
        norm = MULTI_SPACE_RE.sub(" ", strip_diacritics(q or "")).strip()
        if len(norm) < 2:
            return
        low = norm.lower()
        if low not in seen:
            seen.add(low)
            queries.append(norm)

    cs_clean = clean_webshare_query(title_cs)
    orig_clean = clean_webshare_query(title_original)
    if media_type == "tv" and season is not None and episode is not None:
        ep_tag = f"S{int(season):02d}E{int(episode):02d}"
        if cs_clean:
            _add(f"{cs_clean} {ep_tag}")
        if orig_clean:
            _add(f"{orig_clean} {ep_tag}")
    else:
        if cs_clean:
            _add(f"{cs_clean} {year}".strip() if year else cs_clean)
        if orig_clean:
            _add(f"{orig_clean} {year}".strip() if year else orig_clean)
        if not year and not queries:
            _add(cs_clean or orig_clean)
    return queries[:2]


def search_prehrajto_streams(
    title_cs="",
    title_original="",
    year="",
    media_type="movie",
    season=None,
    episode=None,
    alt_titles=None,
    duration_sec=0,
    budget_sec=PREHRAJTO_SEARCH_BUDGET_SEC,
):
    enabled, email, password = get_prehrajto_settings()
    if not enabled or not email or not password:
        return []

    deadline = time.monotonic() + float(budget_sec or PREHRAJTO_SEARCH_BUDGET_SEC)
    session_info = ensure_prehrajto_session(force_refresh=False, timeout=min(2.2, max(0.8, deadline - time.monotonic())))
    if not session_info or not (session_info.get("logged_in") or session_info.get("premium")):
        return []

    queries = _build_prehrajto_queries(
        title_cs=title_cs,
        title_original=title_original,
        year=year,
        media_type=media_type,
        season=season,
        episode=episode,
    )
    if not queries:
        return []

    cookies = session_info.get("cookies") or {}

    def _fetch_query(q):
        rem = deadline - time.monotonic()
        if rem <= 0.15:
            return []
        url = f"{PREHRAJTO_BASE_URL}/hledej/{urllib.parse.quote(q)}?vp-page=1"
        status_code, _, body, _ = _prehrajto_request(
            "GET",
            url,
            cookies=cookies,
            timeout=min(2.5, max(0.5, rem)),
        )
        if status_code >= 400:
            return []
        return parse_prehrajto_search_results(body)

    raw_files = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(queries)) as pool:
        futures = [pool.submit(_fetch_query, q) for q in queries]
        for fut in concurrent.futures.as_completed(futures, timeout=max(0.2, deadline - time.monotonic())):
            try:
                raw_files.extend(fut.result() or [])
            except Exception as exc:
                log(f"Přehraj.to search query skipped: {exc}")

    if not raw_files:
        return []

    qual_idx = get_int_setting("preferred_quality", 0)
    qual_map = {0: "Auto", 1: "4K", 2: "1080p", 3: "720p"}
    pref_quality = qual_map.get(qual_idx, "Auto")
    pref_lang_mode = get_preferred_language_mode()

    return filter_and_sort_webshare_files(
        raw_files,
        title_cs=title_cs,
        title_original=title_original,
        year=year,
        media_type=media_type,
        season=season,
        episode=episode,
        pref_quality=pref_quality,
        prefer_cz=(pref_lang_mode == 0),
        pref_lang_mode=pref_lang_mode,
        check_episode=True,
        alt_titles=alt_titles,
        duration_sec=duration_sec,
    )


def _parse_prehrajto_res_score(label_text="", url=""):
    combined = f"{label_text or ''} {url or ''}".lower()
    if PREHRAJTO_RES_4K_RE.search(combined):
        return 2160
    if PREHRAJTO_RES_1440_RE.search(combined):
        return 1440
    if PREHRAJTO_RES_1080_RE.search(combined):
        return 1080
    if PREHRAJTO_RES_720_RE.search(combined):
        return 720
    if PREHRAJTO_RES_480_RE.search(combined):
        return 480
    if PREHRAJTO_RES_360_RE.search(combined):
        return 360
    m = PREHRAJTO_RES_NUM_RE.search(combined)
    if m:
        try:
            return int(m.group(1))
        except (ValueError, TypeError):
            pass
    return 0


def _normalize_prehrajto_video_url(raw_url):
    url = html_lib.unescape(str(raw_url or "").replace("\\/", "/").strip())
    if not url:
        return ""
    if not url.startswith(("http://", "https://")):
        url = urllib.parse.urljoin(PREHRAJTO_BASE_URL + "/", url)
    return url if url.startswith(("http://", "https://")) else ""


def _parse_prehrajto_sources_array(script_text):
    candidates = []
    for match in PREHRAJTO_SOURCES_VAR_RE.finditer(script_text or ""):
        raw_block = match.group(1).strip()
        items = []
        try:
            parsed = json.loads(raw_block)
            if isinstance(parsed, list):
                items = parsed
        except Exception:
            try:
                js_norm = PREHRAJTO_JS_KEYS_RE.sub(r'\1"\2":', raw_block)
                js_norm = PREHRAJTO_JS_SINGLE_Q_RE.sub(lambda m: json.dumps(m.group(1)), js_norm)
                js_norm = PREHRAJTO_JS_TRAILING_COMMA_RE.sub(r"\1", js_norm)
                parsed = json.loads(js_norm)
                if isinstance(parsed, list):
                    items = parsed
            except Exception:
                items = []

        if not items:
            for obj_m in PREHRAJTO_OBJ_BLOCK_RE.finditer(raw_block):
                obj_txt = obj_m.group(1)
                file_m = PREHRAJTO_OBJ_FILE_RE.search(obj_txt)
                if not file_m:
                    continue
                lbl_m = PREHRAJTO_OBJ_LABEL_RE.search(obj_txt)
                items.append({
                    "file": file_m.group(1),
                    "label": lbl_m.group(1) if lbl_m else "",
                })

        for idx, entry in enumerate(items):
            if not isinstance(entry, dict):
                continue
            raw_url = entry.get("file") or entry.get("src") or entry.get("url") or ""
            norm_url = _normalize_prehrajto_video_url(raw_url)
            if not norm_url:
                continue
            lbl = f"{entry.get('label') or ''} {entry.get('res') or ''} {entry.get('quality') or ''}".strip()
            res_score = _parse_prehrajto_res_score(lbl, norm_url)
            mp4_bonus = 1 if ".mp4" in norm_url.lower() else 0
            candidates.append((res_score, mp4_bonus, idx, norm_url))
    return candidates


def _extract_prehrajto_video_from_script(script_text):
    candidates = _parse_prehrajto_sources_array(script_text)
    if candidates:
        candidates.sort(key=lambda c: (c[0], c[1], c[2]), reverse=True)
        return candidates[0][3]

    fallback_candidates = []
    idx = 0
    for pattern in PREHRAJTO_VIDEO_PATTERNS:
        for raw_match in pattern.findall(script_text or ""):
            norm_url = _normalize_prehrajto_video_url(raw_match)
            if not norm_url:
                continue
            res_score = _parse_prehrajto_res_score("", norm_url)
            mp4_bonus = 1 if ".mp4" in norm_url.lower() else 0
            fallback_candidates.append((res_score, mp4_bonus, idx, norm_url))
            idx += 1
    if fallback_candidates:
        fallback_candidates.sort(key=lambda c: (c[0], c[1], c[2]), reverse=True)
        return fallback_candidates[0][3]
    return None


def _extract_prehrajto_tracks_from_html(html_text):
    match = PREHRAJTO_TRACKS_VAR_RE.search(html_text or "")
    if not match:
        return []
    raw_block = match.group(1).strip()
    tracks = []
    try:
        parsed = json.loads(raw_block)
        if isinstance(parsed, list):
            tracks = parsed
    except Exception:
        try:
            js_norm = PREHRAJTO_JS_KEYS_RE.sub(r'\1"\2":', raw_block)
            js_norm = PREHRAJTO_JS_SINGLE_Q_RE.sub(lambda m: json.dumps(m.group(1)), js_norm)
            js_norm = PREHRAJTO_JS_TRAILING_COMMA_RE.sub(r"\1", js_norm)
            parsed = json.loads(js_norm)
            if isinstance(parsed, list):
                tracks = parsed
        except Exception:
            tracks = []

    out = []
    for item in tracks:
        if isinstance(item, dict) and item.get("src"):
            out.append({
                "src": html_lib.unescape(str(item.get("src") or "").replace("\\/", "/").strip()),
                "label": str(item.get("label") or item.get("srclang") or "").strip(),
                "srclang": str(item.get("srclang") or "").strip().lower(),
            })

    if not out:
        for obj_m in PREHRAJTO_OBJ_BLOCK_RE.finditer(raw_block):
            obj_txt = obj_m.group(1)
            src_m = PREHRAJTO_TRACK_SRC_RE.search(obj_txt)
            if not src_m:
                continue
            lbl_m = PREHRAJTO_TRACK_LABEL_RE.search(obj_txt)
            lang_m = PREHRAJTO_TRACK_LANG_RE.search(obj_txt)
            out.append({
                "src": html_lib.unescape(src_m.group(1).replace("\\/", "/").strip()),
                "label": lbl_m.group(1).strip() if lbl_m else "",
                "srclang": (lang_m.group(1).strip().lower() if lang_m else ""),
            })
    return out


def extract_prehrajto_media_links(html_content, prefer_cz=True):
    if isinstance(html_content, bytes):
        html_content = html_content.decode("utf-8", errors="replace")

    scripts = PREHRAJTO_SCRIPT_TAG_RE.findall(html_content or "")
    video_url = None
    for sc in scripts:
        if PREHRAJTO_HAS_SOURCES_RE.search(sc):
            video_url = _extract_prehrajto_video_from_script(sc)
            if video_url:
                break
    if not video_url:
        for sc in scripts:
            video_url = _extract_prehrajto_video_from_script(sc)
            if video_url:
                break
    if not video_url:
        source_candidates = []
        for idx, sm in enumerate(PREHRAJTO_SOURCE_TAG_RE.finditer(html_content or "")):
            attrs = sm.group(1) or ""
            src_m = PREHRAJTO_ATTR_SRC_RE.search(attrs)
            if not src_m:
                continue
            norm_url = _normalize_prehrajto_video_url(src_m.group(1))
            if not norm_url:
                continue
            lbl_m = PREHRAJTO_ATTR_LABEL_RE.search(attrs)
            res_score = _parse_prehrajto_res_score(lbl_m.group(1) if lbl_m else "", norm_url)
            mp4_bonus = 1 if ".mp4" in norm_url.lower() else 0
            source_candidates.append((res_score, mp4_bonus, idx, norm_url))
        if source_candidates:
            source_candidates.sort(key=lambda c: (c[0], c[1], c[2]), reverse=True)
            video_url = source_candidates[0][3]
    if not video_url:
        vid_m = PREHRAJTO_VIDEO_SRC_TAG_RE.search(html_content or "")
        if vid_m:
            video_url = _normalize_prehrajto_video_url(vid_m.group(1))

    tracks = _extract_prehrajto_tracks_from_html(html_content)
    sub_url = ""
    if tracks:
        def _track_score(tr):
            lang_info = strip_diacritics(f"{tr.get('srclang', '')} {tr.get('label', '')}").lower()
            is_cz = any(k in lang_info for k in ("cs", "cz", "ces", "cze", "cest"))
            is_sk = any(k in lang_info for k in ("sk", "slk", "slo", "sloven"))
            if prefer_cz:
                return (3 if is_cz else 2 if is_sk else 1)
            return (3 if is_sk else 2 if is_cz else 1)

        best_track = max(tracks, key=_track_score)
        sub_url = best_track.get("src", "")
        if sub_url and not sub_url.startswith(("http://", "https://")):
            sub_url = urllib.parse.urljoin(PREHRAJTO_BASE_URL + "/", sub_url)

    return video_url, sub_url


def _header_get_ci(headers_dict, name):
    target = str(name or "").lower()
    for hk, hv in (headers_dict or {}).items():
        if str(hk).lower() == target:
            return str(hv or "").strip()
    return ""


def _is_prehrajto_logged_out_html(html_text, extracted_video_url=None):
    if isinstance(html_text, bytes):
        html_text = html_text.decode("utf-8", errors="replace")
    logged_in, _, _ = _parse_prehrajto_account_html(html_text)
    if logged_in:
        return False
    low = strip_diacritics(html_text or "").lower()
    has_login_markers = (
        "logindialog" in low
        or "header__links" in low
        or "prihlasit" in low
        or "prihlaseni" in low
    )
    return bool(has_login_markers or not extracted_video_url)


def get_prehrajto_stream_info(pt_path):
    enabled, email, password = get_prehrajto_settings()
    if not enabled or not email or not password:
        raise RuntimeError("Zdroj Přehraj.to není povolen nebo nemá nastavené přihlášení.")

    clean_path = urllib.parse.urlparse(str(pt_path or "")).path or str(pt_path or "")
    if not clean_path.startswith("/"):
        clean_path = "/" + clean_path
    clean_url = PREHRAJTO_BASE_URL + clean_path

    def _resolve_with_session(session_info, allow_relogin=True):
        cookies = dict((session_info or {}).get("cookies") or {})
        _, _, page_body, resp_cookies, _ = _prehrajto_request_ex(
            "GET",
            clean_url,
            cookies=cookies,
            timeout=HTTP_TIMEOUT,
        )
        cookies.update(resp_cookies or {})
        prefer_cz = get_bool_setting("prefer_cz_subs", True)
        video_url, sub_url = extract_prehrajto_media_links(page_body, prefer_cz=prefer_cz)

        if allow_relogin and _is_prehrajto_logged_out_html(page_body, video_url):
            clear_prehrajto_session()
            fresh = ensure_prehrajto_session(force_refresh=True, timeout=HTTP_TIMEOUT)
            if fresh and fresh.get("cookies"):
                return _resolve_with_session(fresh, allow_relogin=False)

        try:
            dl_status, dl_headers, _, dl_cookies, dl_final_url = _prehrajto_request_ex(
                "GET",
                f"{clean_url}?do=download",
                cookies=cookies,
                headers={"Range": "bytes=0-1"},
                allow_redirects=True,
                timeout=HTTP_TIMEOUT,
                stream_probe=True,
            )
            cookies.update(dl_cookies or {})
            dl_ct = _header_get_ci(dl_headers, "Content-Type").split(";")[0].strip().lower()
            if (
                dl_status in (200, 206)
                and dl_final_url
                and dl_final_url.startswith(("http://", "https://"))
                and not dl_ct.startswith("text/html")
            ):
                video_url = dl_final_url
        except Exception as exc:
            log(f"Přehraj.to ?do=download přeskočen: {exc}")

        if not video_url or not video_url.startswith(("http://", "https://")):
            raise RuntimeError("Nepodařilo se získat platný stream z Přehraj.to.")
        return video_url, sub_url, cookies

    session_info = ensure_prehrajto_session(force_refresh=False, timeout=HTTP_TIMEOUT)
    if not session_info:
        raise RuntimeError("Přihlášení k Přehraj.to se nezdařilo.")

    try:
        return _resolve_with_session(session_info, allow_relogin=True)
    except Exception:
        clear_prehrajto_session()
        fresh_session = ensure_prehrajto_session(force_refresh=True, timeout=HTTP_TIMEOUT)
        if not fresh_session:
            raise
        return _resolve_with_session(fresh_session, allow_relogin=False)


def verify_playable_stream_url(base_url, extra_headers=None, source="webshare", timeout=2.5):
    if not base_url or not base_url.startswith(("http://", "https://")):
        return False, base_url, "Neplatná URL streamu.", False

    req_headers = dict(extra_headers or {})
    req_headers.setdefault("User-Agent", PREHRAJTO_USER_AGENT)
    req_headers["Range"] = "bytes=0-1"

    probe_timeout = max(0.5, float(timeout or 2.5))
    status = 0
    resp_headers = {}
    final_url = base_url

    try:
        if requests is not None and urllib.request.urlopen is _ORIG_URLLIB_OPEN:
            sess = get_http_session()
            if isinstance(sess, requests.Session):
                resp = sess.request(
                    method="GET",
                    url=base_url,
                    headers=req_headers,
                    allow_redirects=True,
                    timeout=(min(2.5, probe_timeout), probe_timeout),
                    stream=True,
                )
                try:
                    status = int(resp.status_code or 0)
                    resp_headers = dict(resp.headers or {})
                    final_url = str(getattr(resp, "url", "") or base_url)
                finally:
                    try:
                        resp.close()
                    except Exception:
                        pass
            else:
                req = urllib.request.Request(base_url, method="GET", headers=req_headers)
                with urllib.request.urlopen(req, timeout=probe_timeout) as resp:
                    status = int(getattr(resp, "status", resp.getcode()) or 0)
                    resp_headers = dict(resp.headers.items())
                    final_url = str(getattr(resp, "geturl", lambda: base_url)() or base_url)
        else:
            req = urllib.request.Request(base_url, method="GET", headers=req_headers)
            with urllib.request.urlopen(req, timeout=probe_timeout) as resp:
                status = int(getattr(resp, "status", resp.getcode()) or 0)
                resp_headers = dict(resp.headers.items())
                final_url = str(getattr(resp, "geturl", lambda: base_url)() or base_url)
    except urllib.error.HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        final_url = str(getattr(exc, "geturl", lambda: base_url)() or base_url)
        is_300k = (source == "webshare") and ("/300000/" in final_url or "/300000/" in base_url)
        return False, final_url, f"Server vrátil stav HTTP {status}.", is_300k
    except Exception as exc:
        is_300k = (source == "webshare") and ("/300000/" in base_url)
        return False, base_url, f"Stream neodpověděl včas: {exc}", is_300k

    is_ws_300k = (source == "webshare") and ("/300000/" in final_url or "/300000/" in base_url)
    if is_ws_300k:
        return False, final_url, "Webshare.cz vrátil omezený free odkaz (/300000/).", True

    if status not in (200, 206):
        return False, final_url, f"Stream vrátil neplatný HTTP stav {status}.", False

    content_type = _header_get_ci(resp_headers, "Content-Type").split(";")[0].strip().lower()
    if content_type.startswith("text/html"):
        return False, final_url, "Server vrátil HTML stránku místo video streamu.", False

    return True, final_url, "", False


def _resolve_raw_stream_entry(stream_entry):
    if stream_entry.get("source") == "prehrajto":
        pt_target = stream_entry.get("pt_path") or stream_entry.get("ident")
        video_url, pt_sub_url, pt_cookies = get_prehrajto_stream_info(pt_target)
        headers = {"Referer": "https://prehraj.to/"}
        if isinstance(pt_cookies, dict) and pt_cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in pt_cookies.items() if k and v is not None)
        return video_url, pt_sub_url, headers

    ws_url = get_webshare_file_link(stream_entry["ident"], download_type="video_stream")
    return ws_url, "", {"Referer": "https://webshare.cz/"}


def resolve_and_verify_stream_entry(stream_entry, timeout=2.5):
    source = stream_entry.get("source", "webshare")
    stream_url, pt_sub_url, extra_headers = _resolve_raw_stream_entry(stream_entry)
    ok, _, reason, is_ws_300k = verify_playable_stream_url(
        stream_url, extra_headers=extra_headers, source=source, timeout=timeout
    )

    if not ok and is_ws_300k and source == "webshare":
        clear_webshare_token()
        ensure_webshare_token(force_refresh=True)
        stream_url, pt_sub_url, extra_headers = _resolve_raw_stream_entry(stream_entry)
        ok, _, reason, is_ws_300k = verify_playable_stream_url(
            stream_url, extra_headers=extra_headers, source=source, timeout=timeout
        )
        if not ok and is_ws_300k:
            is_vip, _ = check_webshare_vip_active()
            if not is_vip:
                raise RuntimeError("Váš Webshare.cz VIP účet vypršel nebo není aktivní.")
            raise RuntimeError("Webshare.cz vrátil omezený free odkaz (/300000/).")

    if not ok:
        raise RuntimeError(reason or "Vybraný stream není momentálně dostupný.")

    return stream_url, pt_sub_url


# =============================================================================
# Pro Scene Title Parser, Subtitle/Dubbing Classifier & Scoring
# =============================================================================

SEQUEL_ARABIC_TO_ROMAN = {"2": "ii", "3": "iii", "4": "iv", "5": "v", "6": "vi"}
SEQUEL_ROMAN_TO_ARABIC = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6"}
SEQUEL_WORDS_TO_ARABIC = {
    "druha": "2", "druhe": "2", "druhy": "2", "two": "2",
    "treti": "3", "three": "3",
    "ctvrta": "4", "four": "4",
    "pata": "5", "five": "5",
}
ALL_SEQUEL_TOKENS = {"2", "3", "4", "5", "6", "ii", "iii", "iv", "v", "vi"}

SCENE_CUT_RE = re.compile(
    r"\b(?:"
    r"19[5-9]\d|20[0-2]\d|2030|"
    r"s\d{1,2}(?:\s*e\d{1,2})?|\d{1,2}x\d{1,2}|"
    r"2160p|1080p|1080i|720p|480p|4k|uhd|fhd|"
    r"web\s*dl|web\s*rip|webrip|bluray|blu\s*ray|bdrip|brrip|hdrip|dvdrip|hdtv|remux|"
    r"x264|h264|x265|h265|hevc|xvid|avc|hdr10\+?|\bhdr\b|dovi|"
    r"cz|sk|en|eng|cze|slk|dub|dab|dabing|tit|titulky|sub|subs"
    r")\b",
    re.IGNORECASE,
)


def strip_diacritics(text):
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in decomposed if unicodedata.category(ch) != "Mn")


def extract_clean_title(filename):
    raw = str(filename or "").strip()
    no_ext = VIDEO_SUB_EXT_RE.sub("", raw)
    no_leading_brackets = LEADING_BRACKETS_RE.sub("", no_ext).strip()
    spaced = SCENE_SEP_RE.sub(" ", no_leading_brackets)
    spaced = MULTI_SPACE_RE.sub(" ", spaced).strip()
    if not spaced:
        return ""
    for m in SCENE_CUT_RE.finditer(spaced):
        if m.start() == 0:
            continue
        return spaced[: m.start()].strip()
    return spaced


def _tokenize_alnum(text):
    clean = NON_ALNUM_RE.sub(" ", strip_diacritics(text or "").lower()).strip()
    return clean.split() if clean else []


def _normalize_sequel_token(tok):
    if tok in SEQUEL_ROMAN_TO_ARABIC:
        return SEQUEL_ROMAN_TO_ARABIC[tok]
    if tok in SEQUEL_WORDS_TO_ARABIC:
        return SEQUEL_WORDS_TO_ARABIC[tok]
    return tok


def normalize_compare_title(title):
    toks = _tokenize_alnum(title)
    if not toks:
        return ""
    norm = [_normalize_sequel_token(t) for t in toks]
    if len(norm) > 1 and norm[0] == "the":
        norm = norm[1:]
    return " ".join(norm)


def clean_webshare_query(text):
    cleaned = BRACKETS_RE.sub(" ", text or "")
    cleaned = QUERY_PUNCT_RE.sub(" ", cleaned)
    return MULTI_SPACE_RE.sub(" ", cleaned).strip()


def sanitize_ascii_query(text):
    return clean_webshare_query(strip_diacritics(text))


def split_title_and_subtitle(title):
    without_brackets = BRACKETS_RE.sub(" ", title or "").strip()
    match = SUBTITLE_SPLIT_RE.match(without_brackets)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return without_brackets, ""


def extract_main_title_before_colon(title):
    main, sub = split_title_and_subtitle(title)
    return main if sub else ""


def build_webshare_search_queries(
    title_cs="",
    title_original="",
    year="",
    media_type="movie",
    season=None,
    episode=None,
    alt_titles=None,
):
    queries = []
    seen = set()

    def add_query(q):
        cleaned = clean_webshare_query(q)
        key = cleaned.lower()
        if len(cleaned) >= 2 and key not in seen:
            seen.add(key)
            queries.append(cleaned)

    clean_year = year.strip() if year and YEAR_FOUR_DIGITS_RE.match(year.strip()) else ""

    def title_forms(raw):
        if not raw:
            return []
        dia = clean_webshare_query(raw)
        asc = sanitize_ascii_query(raw)
        forms = [t for t in (dia, asc) if t]
        main = extract_main_title_before_colon(raw)
        if main:
            for t in (clean_webshare_query(main), sanitize_ascii_query(main)):
                if t:
                    forms.append(t)
        return list(dict.fromkeys(forms))

    cs_forms = title_forms(title_cs)
    orig_forms = title_forms(title_original)
    alt_forms = []
    for at in (alt_titles or [])[:3]:
        alt_forms.extend(title_forms(at)[:1])
    all_titles = list(dict.fromkeys(cs_forms + orig_forms + alt_forms))

    if media_type == "tv" and season is not None and episode is not None:
        s_int, e_int = int(season), int(episode)
        se_code = f"S{s_int:02d}E{e_int:02d}"
        x_code = f"{s_int}x{e_int:02d}"
        x_pad = f"{s_int:02d}x{e_int:02d}"
        for base in all_titles[:4]:
            add_query(f"{base} {se_code}")
            add_query(f"{base} {x_code}")
            if x_pad != x_code:
                add_query(f"{base} {x_pad}")
        return queries[:10]

    if clean_year:
        for t in all_titles:
            add_query(f"{t} {clean_year}")
        for t in (cs_forms[:2] + orig_forms[:2]):
            add_query(t)
    else:
        for t in all_titles:
            add_query(t)

    return queries[:10]


def _extract_title_sequel_number(title):
    tokens = _tokenize_alnum(title)
    if not tokens:
        return None
    for idx, tok in enumerate(tokens):
        if idx == 0:
            continue
        if tok in ("2", "3", "4", "5", "6"):
            return tok
        if tok in SEQUEL_ROMAN_TO_ARABIC:
            return SEQUEL_ROMAN_TO_ARABIC[tok]
        if tok in SEQUEL_WORDS_TO_ARABIC:
            return SEQUEL_WORDS_TO_ARABIC[tok]
    return None


def _extract_filename_years(filename):
    without_ext = ANY_EXT_RE.sub("", filename or "")
    tokens = _tokenize_alnum(without_ext)
    return [int(t) for t in tokens if VALID_YEAR_TOKEN_RE.match(t)]


def _extract_keywords(title):
    tokens = [_normalize_sequel_token(t) for t in _tokenize_alnum(title)]
    meaningful = [
        t for t in tokens
        if (len(t) >= 2 or SINGLE_DIGIT_RE.match(t)) and t not in STOP_WORDS
    ]
    return list(dict.fromkeys(meaningful or tokens))


def _title_base_tokens_without_sequel(title):
    tokens = _tokenize_alnum(title)
    if len(tokens) > 1 and (
        tokens[-1] in ALL_SEQUEL_TOKENS or tokens[-1] in SEQUEL_WORDS_TO_ARABIC
    ):
        tokens = tokens[:-1]
    return tokens


def _has_immediate_sequel_after_base(file_tokens, base_tokens):
    if not base_tokens or len(file_tokens) <= len(base_tokens):
        return None
    n = len(base_tokens)
    for idx in range(0, len(file_tokens) - n):
        if file_tokens[idx : idx + n] == base_tokens:
            next_tok = file_tokens[idx + n]
            if next_tok in ALL_SEQUEL_TOKENS:
                return next_tok
            if next_tok in ("part", "cast", "vol") and idx + n + 1 < len(file_tokens):
                after_part = file_tokens[idx + n + 1]
                if after_part in ALL_SEQUEL_TOKENS:
                    return after_part
    return None


def _is_harmless_prefix_token(tok):
    if tok in HARMLESS_PREFIX_TOKENS or tok.isdigit():
        return True
    return bool(HARMLESS_EP_RES_RE.match(tok))


def _has_foreign_title_prefix(raw_filename, candidate_title):
    without_ext = ANY_EXT_RE.sub("", raw_filename or "")
    stripped_leading = LEADING_BRACKETS_RE.sub("", without_ext).strip()
    bare_tokens = _tokenize_alnum(stripped_leading)
    if not bare_tokens:
        return False

    base_kws = _extract_keywords(candidate_title)
    if not base_kws:
        return False

    first_kw = base_kws[0]
    match_idx = None
    for idx, tok in enumerate(bare_tokens):
        if _normalize_sequel_token(tok) == first_kw:
            match_idx = idx
            break
    if match_idx is None or match_idx == 0:
        return False

    for pt in bare_tokens[:match_idx]:
        if pt in STOP_WORDS or _is_harmless_prefix_token(pt):
            continue
        return True
    return False


def is_junk_or_gaming_file(filename):
    if JUNK_FILE_RE.search(filename or ""):
        return True
    if GAMING_DATE_RE.search(filename or ""):
        return True
    return False


def is_sample_or_trailer_file(filename):
    stem = ANY_EXT_RE.sub("", str(filename or "").strip())
    return bool(SAMPLE_TRAILER_RE.search(stem))


def matches_strict_movie_or_show_title(
    filename,
    title_cs="",
    title_original="",
    target_year="",
    media_type="movie",
    alt_titles=None,
):
    if is_junk_or_gaming_file(filename):
        return False

    clean_scene = extract_clean_title(filename)
    scene_norm = normalize_compare_title(clean_scene)
    without_ext = ANY_EXT_RE.sub("", filename or "")
    file_tokens = _tokenize_alnum(clean_scene or without_ext)
    if not file_tokens:
        return False

    file_token_set = set(file_tokens)
    norm_file_tokens = {_normalize_sequel_token(t) for t in file_tokens}
    compact_file = "".join(file_tokens)

    file_years = _extract_filename_years(filename)
    t_year = int(target_year.strip()) if (target_year and YEAR_FOUR_DIGITS_RE.match(target_year.strip())) else None
    year_matches = bool(t_year and file_years and any(abs(fy - t_year) <= 1 for fy in file_years))
    if t_year and file_years and not year_matches:
        return False

    candidate_pool = []
    seen_cand = set()
    for t in [title_cs, title_original] + list(alt_titles or []):
        t_clean = str(t or "").strip()
        if t_clean and t_clean.lower() not in seen_cand:
            seen_cand.add(t_clean.lower())
            candidate_pool.append(t_clean)

    matched_title = None
    matched_via_subtitle_main = False

    def _tokens_hit_ratio(kws):
        if not kws:
            return 0.0
        hits = sum(
            1 for kw in kws
            if kw in norm_file_tokens or (len(kw) >= 5 and kw in compact_file)
        )
        return hits / len(kws)

    for cand_title in candidate_pool:
        cand_norm = normalize_compare_title(cand_title)
        if cand_norm and scene_norm == cand_norm:
            matched_title = cand_title
            break

        full_kws = _extract_keywords(cand_title)
        if full_kws and _tokens_hit_ratio(full_kws) >= 0.65:
            if not _has_foreign_title_prefix(filename, cand_title):
                matched_title = cand_title
                break

        main_part, sub_part = split_title_and_subtitle(cand_title)
        if sub_part:
            main_kws = _extract_keywords(main_part)
            sub_kws = _extract_keywords(sub_part)
            main_ok = bool(main_kws) and all(
                kw in norm_file_tokens or (len(kw) >= 5 and kw in compact_file)
                for kw in main_kws
            )
            if main_ok and not _has_foreign_title_prefix(filename, main_part):
                sub_ok = bool(sub_kws) and _tokens_hit_ratio(sub_kws) >= 0.5
                has_series_num = any(tok in ALL_SEQUEL_TOKENS for tok in file_tokens)
                if sub_ok or year_matches or (has_series_num and (not file_years or year_matches)):
                    matched_title = cand_title
                    matched_via_subtitle_main = True
                    break

    if not matched_title:
        return False

    if media_type == "movie":
        seq_cs = _extract_title_sequel_number(title_cs)
        seq_orig = _extract_title_sequel_number(title_original)
        target_seq = seq_cs or seq_orig

        if target_seq is None and not matched_via_subtitle_main:
            for t in (title_cs, title_original):
                if not t:
                    continue
                base_toks = _title_base_tokens_without_sequel(t)
                found_seq = _has_immediate_sequel_after_base(file_tokens, base_toks)
                if found_seq is not None:
                    return False
        elif target_seq is not None:
            roman = SEQUEL_ARABIC_TO_ROMAN.get(target_seq, "")
            if target_seq not in norm_file_tokens and target_seq not in file_token_set and (not roman or roman not in file_token_set):
                return False
            for t in (title_cs, title_original):
                if not t:
                    continue
                base_toks = _title_base_tokens_without_sequel(t)
                found_seq = _has_immediate_sequel_after_base(file_tokens, base_toks)
                if found_seq is not None and _normalize_sequel_token(found_seq) != target_seq:
                    return False

    return True


def _get_episode_patterns(season, episode):
    key = (int(season), int(episode))
    with _EPISODE_RE_LOCK:
        cached = _EPISODE_RE_CACHE.get(key)
        if cached is not None:
            return cached
        s, e = key
        s_pad, e_pad = f"{s:02d}", f"{e:02d}"
        season_part = s_pad if str(s) == s_pad else f"(?:0?{s})"
        episode_part = e_pad if str(e) == e_pad else f"(?:0?{e})"
        exact_pat = re.compile(
            rf"(?:^|[^a-z0-9])(?:s{season_part}[\s._-]*e{episode_part}|{season_part}x{episode_part})(?:$|[^a-z0-9])",
            re.IGNORECASE,
        )
        mini_pat = re.compile(
            rf"(?:^|[^a-z0-9])(?:(?:e|ep\.?\s*|epizoda\s*){episode_part}|{episode_part}\.?\s*dil|dil\.?\s*{episode_part})(?:$|[^a-z0-9])",
            re.IGNORECASE,
        )
        if len(_EPISODE_RE_CACHE) > 1024:
            _EPISODE_RE_CACHE.clear()
        _EPISODE_RE_CACHE[key] = (exact_pat, mini_pat)
        return exact_pat, mini_pat


def matches_strict_episode(filename, season, episode):
    clean = strip_diacritics(filename).lower()
    s, e = int(season), int(episode)
    exact_pat, mini_pat = _get_episode_patterns(s, e)
    if exact_pat.search(clean):
        return True

    explicit_seasons = set()
    for m in EXPLICIT_SEASON_S_RE.finditer(clean):
        explicit_seasons.add(int(m.group(1)))
    for m in EXPLICIT_SEASON_X_RE.finditer(clean):
        explicit_seasons.add(int(m.group(1)))

    if explicit_seasons and s not in explicit_seasons:
        return False

    if s == 1 and mini_pat.search(clean):
        return True

    return False


def format_file_size(size_bytes):
    if not size_bytes or size_bytes <= 0:
        return "0 MB"
    gb = size_bytes / (1024 * 1024 * 1024)
    if gb >= 1:
        return f"{gb:.2f} GB"
    mb = max(1, round(size_bytes / (1024 * 1024)))
    return f"{mb} MB"


def detect_kinorip(name):
    base_name = ANY_EXT_RE.sub("", str(name or "").strip())
    norm = strip_diacritics(base_name).lower()
    return bool(KINORIP_RE.search(norm))


def detect_resolution(name):
    lower = name.lower()
    if RES_4K_RE.search(lower):
        return "4K"
    if RES_1080_RE.search(lower):
        return "1080p"
    if RES_720_RE.search(lower):
        return "720p"
    return "SD"


FOREIGN_DUB_RE = re.compile(
    r"(?:^|[\s._\-\[\]()+,/])"
    r"(?:te|en|eng|de|ger|fr|fra|es|spa|pl|pol|ru|rus|hu|hun|it|ita|jp|jpn|"
    r"ko|kor|hi|hin|ta|tam|zh|chi|pt|por|nl|dut|sv|swe|no|nor|da|dan|fi|fin|"
    r"tr|tur|ar|ara|th|tha|vi|vie|id|ind)"
    r"[\s._-]*dab(?:ing)?(?=$|[\s._\-\[\]()+,/])",
    re.IGNORECASE,
)

EXPLICIT_CZ_DUB_RE = re.compile(
    r"(?:^|[\s._\-\[\]()+,/])"
    r"(?:cz[\s._+\-]*dab(?:ing)?|dab(?:ing)?[\s._+\-]*cz|cz[\s._+\-]*dub|dub[\s._+\-]*cz|"
    r"czech[\s._+\-]*dub(?:bing)?|cesky[\s._+\-]*dab(?:ing)?|dabing[\s._+\-]*cesky|"
    r"cestina[\s._+\-]*dab(?:ing)?|dabing[\s._+\-]*cestina|"
    r"czdab(?:ing)?|czen|encz|czsk|skcz)"
    r"(?=$|[\s._\-\[\]()+,/])",
    re.IGNORECASE,
)

EXPLICIT_SK_DUB_RE = re.compile(
    r"(?:^|[\s._\-\[\]()+,/])"
    r"(?:sk[\s._+\-]*dab(?:ing)?|dab(?:ing)?[\s._+\-]*sk|sk[\s._+\-]*dub|dub[\s._+\-]*sk|"
    r"slovensky[\s._+\-]*dab(?:ing)?|skdab(?:ing)?|czsk|skcz|sken|ensk)"
    r"(?=$|[\s._\-\[\]()+,/])",
    re.IGNORECASE,
)

SUBTITLE_WORD_RE = re.compile(
    r"(?:^|[\s._\-\[\]()+,/])"
    r"(?:titulky|titulkycz|titulkysk|tit|subs?|cz[\s._+\-]*tit(?:ulky)?|cz[\s._+\-]*subs?|"
    r"sub[\s._+\-]*cz|tit[\s._+\-]*cz|sk[\s._+\-]*tit(?:ulky)?|sk[\s._+\-]*subs?|"
    r"sub[\s._+\-]*sk|ceske[\s._-]*tit\w*|slovenske[\s._-]*tit\w*)"
    r"(?=$|[\s._\-\[\]()+,/])",
    re.IGNORECASE,
)

CZ_TOKEN_RE = re.compile(
    r"(?:^|[\s._\-\[\]()+,/])"
    r"(?:cz|cze|czech|cesky|cestina|czdab|czen|encz|czsk|skcz)"
    r"(?=$|[\s._\-\[\]()+,/])",
    re.IGNORECASE,
)
SK_TOKEN_RE = re.compile(
    r"(?:^|[\s._\-\[\]()+,/])"
    r"(?:sk|svk|slo|slovak|slovensky|skdab|czsk|skcz|sken|ensk)"
    r"(?=$|[\s._\-\[\]()+,/])",
    re.IGNORECASE,
)
EN_TOKEN_RE = re.compile(
    r"(?:^|[\s._\-\[\]()+,/])"
    r"(?:en|eng|english|czen|encz|sken|ensk)"
    r"(?=$|[\s._\-\[\]()+,/])",
    re.IGNORECASE,
)


def detect_language_flags(name):
    lower = strip_diacritics(name or "").lower()
    masked = FOREIGN_DUB_RE.sub(" ", lower)

    has_sub_word = bool(SUBTITLE_WORD_RE.search(masked))
    has_explicit_cz_dub = bool(EXPLICIT_CZ_DUB_RE.search(masked))
    has_explicit_sk_dub = bool(EXPLICIT_SK_DUB_RE.search(masked))
    has_cz_token = bool(CZ_TOKEN_RE.search(masked))
    has_sk_token = bool(SK_TOKEN_RE.search(masked))
    has_en_token = bool(EN_TOKEN_RE.search(masked))
    has_bare_dabing = bool(BARE_DABING_RE.search(masked))

    if has_sub_word:
        has_cz_dub = has_explicit_cz_dub
        has_sk = has_explicit_sk_dub
        has_cz_subs = bool(has_cz_token or has_sk_token or CZ_SUB_PHRASE_RE.search(masked))
    else:
        has_cz_dub = bool(
            has_explicit_cz_dub
            or has_cz_token
            or (has_bare_dabing and not has_en_token and not has_sk_token)
        )
        has_sk = bool(has_explicit_sk_dub or has_sk_token)
        has_cz_subs = False

    has_en = has_en_token or (has_sub_word and not has_cz_dub and not has_sk)
    return has_cz_dub, has_cz_subs, has_sk, has_en


def detect_language(name):
    has_cz_dub, has_cz_subs, has_sk, has_en = detect_language_flags(name)
    if has_cz_dub and has_cz_subs:
        return "CZ+Tit"
    if has_cz_dub:
        return "CZ dabing"
    if has_sk:
        return "SK"
    if has_cz_subs:
        return "CZ+Tit"
    if has_en:
        return "EN"
    return "EN"


def extract_catalog_tags_from_filename(name):
    has_cz_dub, has_cz_subs, has_sk, _ = detect_language_flags(name)
    tags = []
    if has_cz_dub and has_cz_subs:
        tags.append("CZ+Tit")
    elif has_cz_dub:
        tags.append("CZ")
    elif has_cz_subs:
        tags.append("CZ+Tit")

    if has_sk and "SK" not in tags:
        tags.append("SK")

    return tags


def sort_catalog_language_tags(tag_set):
    normalized = set(tag_set or ())
    if "CZ" in normalized and "CZ+Tit" in normalized:
        normalized.discard("CZ+Tit")
    if "SK" in normalized and "SK+Tit" in normalized:
        normalized.discard("SK+Tit")
    return [t for t in ["CZ", "SK", "CZ+Tit"] if t in normalized]


def sanitize_brackets(text):
    return (text or "").replace("[", "(").replace("]", ")")


def detect_tech_details(name):
    lower = name.lower()
    if CODEC_HEVC_RE.search(lower):
        codec_short = "HEVC"
    elif CODEC_AVC_RE.search(lower):
        codec_short = "H.264"
    elif CODEC_XVID_RE.search(lower):
        codec_short = "XviD"
    else:
        codec_short = "H.264"

    is_dovi = bool(HDR_DOVI_RE.search(lower))
    is_hdr = bool(HDR_ANY_RE.search(lower))

    hdr_tags = []
    if is_dovi:
        hdr_tags.append("DoVi")
    if HDR_10_RE.search(lower):
        hdr_tags.append("HDR10")
    elif HDR_PLAIN_RE.search(lower):
        hdr_tags.append("HDR")

    if SOURCE_WEB_RE.search(lower):
        source_short = "WEB"
    elif SOURCE_BLURAY_RE.search(lower):
        source_short = "BluRay"
    elif SOURCE_HDTV_RE.search(lower):
        source_short = "HDTV"
    elif SOURCE_DVD_RE.search(lower):
        source_short = "DVD"
    else:
        source_short = "WEB"

    is_dolby = bool(AUDIO_DOLBY_RE.search(lower))

    no_ext = ANY_EXT_RE.sub("", name.strip())
    safe_brackets = sanitize_brackets(no_ext)
    clean_name = DOT_UNDERSCORE_RE.sub(" ", safe_brackets)
    clean_name = MULTI_SPACE_RE.sub(" ", clean_name).strip()

    return {
        "codec_short": codec_short,
        "hdr_label": " ".join(hdr_tags),
        "is_dovi": is_dovi,
        "is_hdr": is_hdr,
        "source_short": source_short,
        "is_dolby": is_dolby,
        "clean_name": clean_name,
    }


def calculate_bitrate_mbps(size_bytes, duration_sec=0, media_type="movie"):
    if not size_bytes or size_bytes <= 0:
        return 0.0
    eff_dur = int(duration_sec or 0)
    if eff_dur <= 0:
        eff_dur = 45 * 60 if media_type == "tv" else 110 * 60
    return (size_bytes * 8.0) / (eff_dur * 1_000_000.0)


def _compute_language_rank(language, pref_lang_mode=0):
    if pref_lang_mode == 1:
        order = {"SK": 4, "CZ dabing": 3, "CZ+Tit": 3, "EN+Tit": 2, "EN": 1}
    elif pref_lang_mode == 2:
        order = {"CZ+Tit": 4, "EN+Tit": 4, "EN": 3, "CZ dabing": 2, "SK": 1}
    else:
        order = {"CZ dabing": 4, "CZ+Tit": 3, "SK": 3, "EN+Tit": 2, "EN": 1}
    return order.get(language, 1)


def parse_and_score_stream(
    raw,
    target_year="",
    pref_quality="Auto",
    prefer_cz=True,
    duration_sec=0,
    media_type="movie",
    pref_lang_mode=None,
):
    name = raw["name"]
    is_kinorip = detect_kinorip(name)
    resolution = detect_resolution(name)
    language = detect_language(name)
    tech = detect_tech_details(name)
    size_bytes = int(raw.get("size") or 0)
    size_formatted = format_file_size(size_bytes)
    bitrate_mbps = calculate_bitrate_mbps(size_bytes, duration_sec=duration_sec, media_type=media_type)
    file_years = _extract_filename_years(name)

    eff_lang_mode = pref_lang_mode if pref_lang_mode is not None else (0 if prefer_cz else 2)
    lang_rank = _compute_language_rank(language, eff_lang_mode)
    res_rank = {"4K": 4, "1080p": 3, "720p": 2, "SD": 1}.get(resolution, 1)
    pref_quality_match = 1 if (pref_quality != "Auto" and resolution == pref_quality) else 0

    score = lang_rank * 1000 + pref_quality_match * 200 + res_rank * 50 + int(round(min(bitrate_mbps, 99.0)))
    if target_year and YEAR_FOUR_DIGITS_RE.match(target_year.strip()):
        if int(target_year.strip()) in file_years:
            score += 5000
    if is_kinorip:
        score -= 100000

    audio_short = (
        "CZ" if language in ("CZ dabing", "CZ+Tit")
        else "SK" if language == "SK"
        else "EN"
    )

    return {
        "ident": raw["ident"],
        "name": name,
        "clean_name": tech["clean_name"],
        "size_bytes": size_bytes,
        "size_formatted": size_formatted,
        "bitrate_mbps": round(bitrate_mbps, 2),
        "resolution": resolution,
        "language": language,
        "audio_short": audio_short,
        "codec_short": tech["codec_short"],
        "hdr_label": tech["hdr_label"],
        "is_dovi": tech["is_dovi"],
        "is_hdr": tech["is_hdr"],
        "is_kinorip": is_kinorip,
        "source_short": "Přehraj.to" if raw.get("source") == "prehrajto" else tech["source_short"],
        "is_dolby": tech["is_dolby"],
        "lang_rank": lang_rank,
        "res_rank": res_rank,
        "pref_quality_match": pref_quality_match,
        "score": score,
        "source": raw.get("source", "webshare"),
        "pt_path": raw.get("pt_path", ""),
    }


def filter_and_sort_webshare_files(
    raw_files,
    title_cs="",
    title_original="",
    year="",
    media_type="movie",
    season=None,
    episode=None,
    pref_quality="Auto",
    prefer_cz=True,
    check_episode=True,
    alt_titles=None,
    duration_sec=0,
    bypass_size_filter=False,
    bypass_title_filter=False,
    pref_lang_mode=None,
    hide_dovi=None,
    hide_hdr=None,
    bypass_video_filters=False,
):
    seen_idents = set()
    min_size = 40 * 1024 * 1024 if media_type == "tv" else 150 * 1024 * 1024
    max_size = 15 * 1024 * 1024 * 1024 if media_type == "tv" else None

    if bypass_video_filters:
        filter_dovi = False
        filter_hdr = False
    else:
        filter_dovi = get_bool_setting("filter_dovi", True) if hide_dovi is None else bool(hide_dovi)
        filter_hdr = get_bool_setting("filter_hdr", False) if hide_hdr is None else bool(hide_hdr)

    parsed = []
    fallback_parsed = []
    for f in raw_files:
        ident = f.get("ident")
        name = f.get("name")
        if not ident or not name or ident in seen_idents:
            continue
        seen_idents.add(ident)

        if str(f.get("password", "0")) == "1":
            continue
        if not ALLOWED_VIDEO_EXT_RE.search(name.strip()):
            continue
        if is_junk_or_gaming_file(name):
            continue

        size = int(f.get("size") or 0)
        if not bypass_size_filter and max_size is not None and size > max_size:
            continue

        if not bypass_title_filter:
            year_for_match = year if media_type == "movie" else ""
            if not matches_strict_movie_or_show_title(
                name,
                title_cs=title_cs,
                title_original=title_original,
                target_year=year_for_match,
                media_type=media_type,
                alt_titles=alt_titles,
            ):
                continue

            if check_episode and media_type == "tv" and season is not None and episode is not None:
                if not matches_strict_episode(name, season, episode):
                    continue

        stream = parse_and_score_stream(
            f,
            target_year=year,
            pref_quality=pref_quality,
            prefer_cz=prefer_cz,
            duration_sec=duration_sec,
            media_type=media_type,
            pref_lang_mode=pref_lang_mode,
        )
        if filter_dovi and stream["is_dovi"]:
            continue
        if filter_hdr and stream["is_hdr"]:
            continue

        if not bypass_size_filter and (is_sample_or_trailer_file(name) or (size > 0 and size < min_size)):
            fallback_stream = dict(stream)
            fallback_stream["is_sample_fallback"] = True
            fallback_parsed.append(fallback_stream)
            continue

        parsed.append(stream)

    final_list = parsed if parsed else fallback_parsed
    final_list.sort(
        key=lambda s: (
            0 if s.get("is_kinorip") else 1,
            s["lang_rank"],
            s["pref_quality_match"],
            s["res_rank"],
            round(float(s.get("bitrate_mbps") or 0.0), 3),
            s.get("size_bytes", 0),
        ),
        reverse=True,
    )
    return final_list


def search_webshare_streams(
    title_cs="",
    title_original="",
    year="",
    media_type="movie",
    season=None,
    episode=None,
    alt_titles=None,
    duration_sec=0,
):
    token = ensure_webshare_token()
    queries = build_webshare_search_queries(
        title_cs=title_cs,
        title_original=title_original,
        year=year,
        media_type=media_type,
        season=season,
        episode=episode,
        alt_titles=alt_titles,
    )
    if not queries:
        return []

    def _run_one(what_query, active_token):
        root = post_webshare(
            "search",
            {"what": clean_webshare_query(what_query), "limit": 30, "offset": 0, "sort": "largest", "wst": active_token},
        )
        status = _xml_text(root, "status").upper()
        if status != "OK":
            return status, _xml_text(root, "message", ""), []
        return status, "", extract_raw_files_from_xml(root)

    raw_files = []
    first_status, first_msg, first_files = _run_one(queries[0], token)
    if first_status != "OK" and _is_webshare_auth_error(first_msg):
        token = ensure_webshare_token(force_refresh=True)
        first_status, first_msg, first_files = _run_one(queries[0], token)

    if first_status == "OK":
        raw_files.extend(first_files)

    if len(queries) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(queries) - 1)) as pool:
            futures = [pool.submit(_run_one, q, token) for q in queries[1:]]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    st, _, files = fut.result()
                    if st == "OK":
                        raw_files.extend(files)
                except Exception as exc:
                    log(f"Parallel Webshare search error: {exc}")

    qual_idx = get_int_setting("preferred_quality", 0)
    qual_map = {0: "Auto", 1: "4K", 2: "1080p", 3: "720p"}
    pref_quality = qual_map.get(qual_idx, "Auto")
    pref_lang_mode = get_preferred_language_mode()

    return filter_and_sort_webshare_files(
        raw_files,
        title_cs=title_cs,
        title_original=title_original,
        year=year,
        media_type=media_type,
        season=season,
        episode=episode,
        pref_quality=pref_quality,
        prefer_cz=(pref_lang_mode == 0),
        pref_lang_mode=pref_lang_mode,
        check_episode=True,
        alt_titles=alt_titles,
        duration_sec=duration_sec,
    )


def search_all_streams(
    title_cs="",
    title_original="",
    year="",
    media_type="movie",
    season=None,
    episode=None,
    alt_titles=None,
    duration_sec=0,
):
    ws_ok = has_webshare_creds()
    pt_enabled, pt_email, pt_password = get_prehrajto_settings()
    pt_ok = bool(pt_enabled and pt_email and pt_password)

    if not ws_ok and not pt_ok:
        raise RuntimeError("Zadejte prosím přihlašovací údaje Webshare.cz nebo Přehraj.to v nastavení.")

    ws_streams = []
    pt_streams = []
    cur_settings = current_settings_copy()

    def _run_ws():
        tok = set_request_settings(cur_settings)
        try:
            return search_webshare_streams(
                title_cs=title_cs,
                title_original=title_original,
                year=year,
                media_type=media_type,
                season=season,
                episode=episode,
                alt_titles=alt_titles,
                duration_sec=duration_sec,
            ) or []
        finally:
            reset_request_settings(tok)

    def _run_pt():
        tok = set_request_settings(cur_settings)
        try:
            return search_prehrajto_streams(
                title_cs=title_cs,
                title_original=title_original,
                year=year,
                media_type=media_type,
                season=season,
                episode=episode,
                alt_titles=alt_titles,
                duration_sec=duration_sec,
                budget_sec=PREHRAJTO_SEARCH_BUDGET_SEC,
            ) or []
        finally:
            reset_request_settings(tok)

    if ws_ok and pt_ok:
        pt_deadline = time.monotonic() + PREHRAJTO_SEARCH_BUDGET_SEC
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            ws_fut = pool.submit(_run_ws)
            pt_fut = pool.submit(_run_pt)
            ws_streams = ws_fut.result()
            try:
                rem_pt = max(0.15, pt_deadline - time.monotonic())
                pt_streams = pt_fut.result(timeout=rem_pt)
            except Exception as exc:
                log(f"Přehraj.to parallel search skipped: {exc}")
                pt_streams = []
    elif ws_ok:
        ws_streams = _run_ws()
    else:
        pt_streams = _run_pt()

    streams = ws_streams + pt_streams
    if any(not s.get("is_sample_fallback") for s in streams):
        streams = [s for s in streams if not s.get("is_sample_fallback")]
    streams.sort(
        key=lambda s: (
            0 if s.get("is_kinorip") else 1,
            s["lang_rank"],
            s["pref_quality_match"],
            s["res_rank"],
            round(float(s.get("bitrate_mbps") or 0.0), 3),
            s.get("size_bytes", 0),
        ),
        reverse=True,
    )
    return streams


def enrich_webshare_languages_parallel(items):
    if not items or not has_webshare_creds():
        return items

    cache = load_ws_badge_cache()
    now = time.time()
    missing = []

    for item in items:
        key = f"{item['media_type']}:{item['id']}"
        cached = cache.get(key)
        if isinstance(cached, dict) and cached.get("expires_at", 0) > now:
            if cached.get("none"):
                item["lang_tags"] = []
                item["has_cz_dub"] = False
            else:
                item["lang_tags"] = sort_catalog_language_tags(cached.get("tags") or [])
                item["has_cz_dub"] = bool(cached.get("cz_dub") or ("CZ" in item["lang_tags"]))
        else:
            missing.append(item)

    if not missing:
        return items

    deadline = time.monotonic() + BADGE_PROBE_BUDGET_SEC
    try:
        token_box = {"token": ensure_webshare_token(timeout=BADGE_PROBE_REQ_TIMEOUT)}
    except Exception as exc:
        log(f"Skipping catalog language enrichment (Webshare auth): {exc}")
        return items

    token_lock = threading.Lock()
    cur_settings = current_settings_copy()

    def _ws_search_silent(query_text, limit=20):
        with token_lock:
            tok = token_box["token"]
        root = post_webshare(
            "search",
            {"what": query_text, "limit": limit, "offset": 0, "sort": "largest", "wst": tok},
            timeout=BADGE_PROBE_REQ_TIMEOUT,
        )
        if _xml_text(root, "status").upper() != "OK":
            msg = _xml_text(root, "message", "")
            if _is_webshare_auth_error(msg):
                with token_lock:
                    token_box["token"] = ensure_webshare_token(force_refresh=True, timeout=BADGE_PROBE_REQ_TIMEOUT)
                    tok = token_box["token"]
                root = post_webshare(
                    "search",
                    {"what": query_text, "limit": limit, "offset": 0, "sort": "largest", "wst": tok},
                    timeout=BADGE_PROBE_REQ_TIMEOUT,
                )
        if _xml_text(root, "status").upper() == "OK":
            return extract_raw_files_from_xml(root)
        return []

    def _probe_one(item):
        ctx_tok = set_request_settings(cur_settings)
        try:
            title_cs = item.get("title", "")
            title_orig = item.get("original_title", "")
            alt_titles = item.get("alt_titles") or []
            year = item.get("year", "")
            mtype = item.get("media_type", "movie")

            base_q = clean_webshare_query(title_cs or title_orig)
            if len(base_q) < 2 and title_orig:
                base_q = clean_webshare_query(title_orig)
            fast_query = f"{base_q} {year}".strip() if (mtype == "movie" and year) else base_q
            if len(fast_query) < 2:
                return f"{mtype}:{item['id']}", [], False

            raw_files = _ws_search_silent(fast_query, limit=20)
            valid_streams = filter_and_sort_webshare_files(
                raw_files,
                title_cs=title_cs,
                title_original=title_orig,
                year=year,
                media_type=mtype,
                check_episode=False,
                alt_titles=alt_titles,
                duration_sec=int(item.get("duration") or 0),
                bypass_video_filters=True,
            )
            tag_set = set()
            has_cz_dub = False
            for st in valid_streams:
                if not has_cz_dub:
                    cz_dub_flag, _, _, _ = detect_language_flags(st["name"])
                    if cz_dub_flag:
                        has_cz_dub = True
                for t in extract_catalog_tags_from_filename(st["name"]):
                    tag_set.add(t)

            return f"{mtype}:{item['id']}", sort_catalog_language_tags(tag_set), has_cz_dub
        finally:
            reset_request_settings(ctx_tok)

    new_entries = {}
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=BADGE_PROBE_WORKERS)
    futures = {}
    try:
        futures = {pool.submit(_probe_one, it): it for it in missing}
        remaining = max(0.05, deadline - time.monotonic())
        try:
            for fut in concurrent.futures.as_completed(list(futures.keys()), timeout=remaining):
                try:
                    key, tags, has_cz_dub = fut.result()
                    new_entries[key] = {
                        "tags": tags,
                        "none": len(tags) == 0,
                        "cz_dub": bool(has_cz_dub),
                        "expires_at": now + WS_BADGE_CACHE_TTL,
                    }
                except Exception as exc:
                    log(f"Parallel catalog Webshare probe error: {exc}")
        except concurrent.futures.TimeoutError:
            log("Catalog Webshare badge probe reached 1.5s page time budget.")
    finally:
        for fut in futures:
            fut.cancel()
        pool.shutdown(wait=False)

    if new_entries:
        cache.update(new_entries)
        save_ws_badge_cache(cache, dirty=True)
        for item in missing:
            entry = new_entries.get(f"{item['media_type']}:{item['id']}")
            if entry:
                item["lang_tags"] = [] if entry.get("none") else (entry.get("tags") or [])
                item["has_cz_dub"] = bool(entry.get("cz_dub"))

    return items


# =============================================================================
# Subtitles Handling (Webshare + Přehraj.to + OpenSubtitles Public -> VTT)
# =============================================================================

def detect_subtitle_language(filename):
    lower = strip_diacritics(filename).lower()
    if SUB_LANG_CZ_RE.search(lower):
        return "CZ"
    if SUB_LANG_SK_RE.search(lower):
        return "SK"
    if SUB_LANG_EN_RE.search(lower):
        return "EN"
    return "Jiné"


def decode_subtitle_bytes(raw_bytes):
    had_utf8_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
    payload = raw_bytes[3:] if had_utf8_bom else raw_bytes
    try:
        return payload.decode("utf-8", errors="strict"), "utf-8"
    except UnicodeDecodeError:
        if had_utf8_bom:
            return payload.decode("utf-8", errors="replace"), "utf-8"
        try:
            return raw_bytes.decode("cp1250", errors="strict"), "windows-1250"
        except UnicodeDecodeError:
            return raw_bytes.decode("cp1250", errors="replace"), "windows-1250"


def filter_subtitle_files(raw_files, media_type="movie", season=None, episode=None, prefer_cz=True):
    seen = set()
    results = []
    for f in raw_files:
        ident = f.get("ident")
        name = f.get("name")
        if not ident or not name or ident in seen:
            continue
        seen.add(ident)
        if str(f.get("password", "0")) == "1":
            continue
        if not SUBTITLE_EXT_RE.search(name.strip()):
            continue
        if media_type == "tv" and season is not None and episode is not None:
            if not matches_strict_episode(name, season, episode):
                continue
        results.append({
            "ident": ident,
            "name": name,
            "size_bytes": int(f.get("size") or 0),
            "language": detect_subtitle_language(name),
        })

    lang_weight = {"CZ": 4, "SK": 3, "EN": 2, "Jiné": 1} if prefer_cz else {"SK": 4, "CZ": 3, "EN": 2, "Jiné": 1}
    results.sort(key=lambda s: (lang_weight[s["language"]], s["size_bytes"]), reverse=True)
    return results


def srt_to_vtt(text):
    clean = (text or "").lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    if clean.upper().startswith("WEBVTT"):
        return clean + "\n"
    converted = SRT_TIME_LINE_RE.sub(r"\1.\2 --> \3.\4", clean)
    return f"WEBVTT\n\n{converted}\n"


def _bytes_to_vtt_text(raw_bytes):
    if len(raw_bytes) >= 2 and raw_bytes[:2] == b"\x1f\x8b":
        raw_bytes = gzip.decompress(raw_bytes)
    text, _ = decode_subtitle_bytes(raw_bytes)
    return srt_to_vtt(text)


def _search_webshare_subtitle_fallback(title_cs="", title_orig="", year="", media_type="movie", season=None, episode=None, prefer_cz=True):
    if not has_webshare_creds():
        return None
    base_title = clean_webshare_query(title_orig or title_cs)
    if len(base_title) < 2:
        return None

    queries = []
    if media_type == "tv" and season is not None and episode is not None:
        code = f"S{int(season):02d}E{int(episode):02d}"
        queries.append(f"{base_title} {code} srt")
        if title_cs and clean_webshare_query(title_cs).lower() != base_title.lower():
            queries.append(f"{clean_webshare_query(title_cs)} {code} titulky")
    else:
        queries.append(f"{base_title} {year} srt".strip())
        if title_cs and clean_webshare_query(title_cs).lower() != base_title.lower():
            queries.append(f"{clean_webshare_query(title_cs)} {year} titulky".strip())

    raw_files = []
    for q in queries[:2]:
        try:
            root = post_webshare_auth("search", {"what": q, "limit": 15, "offset": 0, "sort": "largest"})
            if _xml_text(root, "status").upper() == "OK":
                raw_files.extend(extract_raw_files_from_xml(root))
        except Exception:
            pass

    if not raw_files:
        return None

    filtered = []
    for f in raw_files:
        if matches_strict_movie_or_show_title(
            f.get("name", ""),
            title_cs=title_cs,
            title_original=title_orig,
            target_year=year if media_type == "movie" else "",
            media_type=media_type,
        ):
            filtered.append(f)

    subs = filter_subtitle_files(filtered or raw_files, media_type=media_type, season=season, episode=episode, prefer_cz=prefer_cz)
    cz_sk = [s for s in subs if s["language"] in ("CZ", "SK")]
    return cz_sk[0] if cz_sk else None


def fetch_opensubtitles_public_vtt(
    imdb_id="",
    title="",
    year="",
    media_type="movie",
    season=None,
    episode=None,
    prefer_cz=True,
):
    search_urls = []
    imdb_num = NON_DIGIT_RE.sub("", str(imdb_id or ""))
    if imdb_num:
        if media_type == "tv" and season is not None and episode is not None:
            search_urls.append(
                f"{OPENSUBTITLES_REST_BASE}/episode-{int(episode)}/imdbid-{imdb_num}/season-{int(season)}/sublanguageid-cze,slo"
            )
        else:
            search_urls.append(f"{OPENSUBTITLES_REST_BASE}/imdbid-{imdb_num}/sublanguageid-cze,slo")

    clean_q = clean_webshare_query(title or "")
    if clean_q:
        q_enc = urllib.parse.quote(f"{clean_q} {year}".strip() if (media_type == "movie" and year) else clean_q)
        if media_type == "tv" and season is not None and episode is not None:
            search_urls.append(
                f"{OPENSUBTITLES_REST_BASE}/episode-{int(episode)}/query-{q_enc}/season-{int(season)}/sublanguageid-cze,slo"
            )
        else:
            search_urls.append(f"{OPENSUBTITLES_REST_BASE}/query-{q_enc}/sublanguageid-cze,slo")

    if not search_urls:
        return None

    headers = {"User-Agent": "TemporaryUserAgent", "Accept": "application/json"}
    candidates = []
    for url in search_urls:
        try:
            raw_bytes = pooled_http_request(url, method="GET", headers=headers, timeout=HTTP_TIMEOUT)
            data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
            if isinstance(data, list) and data:
                candidates = data
                break
        except Exception as exc:
            log(f"OpenSubtitles public search skipped: {exc}")

    if not candidates:
        return None

    valid = []
    for entry in candidates:
        if not isinstance(entry, dict):
            continue
        dl_link = str(entry.get("SubDownloadLink") or "").strip()
        if not dl_link.startswith(("http://", "https://")):
            continue
        sub_fmt = str(entry.get("SubFormat") or "srt").lower()
        if sub_fmt not in ("srt", "vtt"):
            continue
        lang_id = str(entry.get("SubLanguageID") or "").lower()
        if lang_id not in ("cze", "slo", "ces", "slk"):
            continue
        lang_score = (2 if lang_id in ("cze", "ces") else 1) if prefer_cz else (2 if lang_id in ("slo", "slk") else 1)
        fmt_score = 1 if sub_fmt == "srt" else 0
        try:
            dl_cnt = int(entry.get("SubDownloadsCnt") or 0)
        except (ValueError, TypeError):
            dl_cnt = 0
        valid.append((lang_score, fmt_score, dl_cnt, entry))

    if not valid:
        return None

    valid.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    best = valid[0][3]
    dl_url = str(best["SubDownloadLink"])

    try:
        sub_bytes = pooled_http_request(dl_url, method="GET", headers={"User-Agent": "TemporaryUserAgent"}, timeout=HTTP_TIMEOUT)[: 3 * 1024 * 1024]
        return _bytes_to_vtt_text(sub_bytes)
    except Exception as exc:
        log(f"OpenSubtitles public download failed: {exc}")
        return None


def store_subtitle_vtt(vtt_text):
    if not vtt_text:
        return None
    sub_id = str(uuid.uuid4())
    now = time.time()
    with _SUBTITLE_MEM_LOCK:
        expired = [k for k, v in _SUBTITLE_MEM.items() if v.get("expires_at", 0) < now]
        for k in expired:
            _SUBTITLE_MEM.pop(k, None)
        if len(_SUBTITLE_MEM) > 200:
            _SUBTITLE_MEM.clear()
        _SUBTITLE_MEM[sub_id] = {"vtt": vtt_text, "expires_at": now + 6 * 3600}
    return sub_id


def prepare_subtitle_vtt_id(
    ws_ident="",
    pt_sub_url="",
    media_type="movie",
    season=None,
    episode=None,
    imdb_id="",
    title_cs="",
    title_orig="",
    year="",
):
    prefer_cz = get_bool_setting("prefer_cz_subs", True)
    vtt_text = None

    if pt_sub_url:
        try:
            status, _, sub_bytes, _ = _prehrajto_request(
                "GET",
                pt_sub_url,
                headers={"Referer": PREHRAJTO_BASE_URL + "/"},
                timeout=HTTP_TIMEOUT,
            )
            if status < 400 and sub_bytes:
                vtt_text = _bytes_to_vtt_text(sub_bytes[: 3 * 1024 * 1024])
        except Exception as exc:
            log(f"Přehraj.to subtitle download failed: {exc}")

    if not vtt_text and get_bool_setting("auto_bg_subtitles", True):
        try:
            best_ws_sub = None
            if ws_ident and has_webshare_creds():
                similar_root = post_webshare_auth("similar_files", {"ident": ws_ident, "limit": 20, "offset": 0})
                if _xml_text(similar_root, "status").upper() == "OK":
                    raw_similar = extract_raw_files_from_xml(similar_root)
                    subtitles = filter_subtitle_files(
                        raw_similar,
                        media_type=media_type,
                        season=season,
                        episode=episode,
                        prefer_cz=prefer_cz,
                    )
                    cz_sk_subs = [s for s in subtitles if s["language"] in ("CZ", "SK")]
                    if cz_sk_subs:
                        best_ws_sub = cz_sk_subs[0]

            if best_ws_sub is None and has_webshare_creds():
                best_ws_sub = _search_webshare_subtitle_fallback(
                    title_cs=title_cs,
                    title_orig=title_orig,
                    year=year,
                    media_type=media_type,
                    season=season,
                    episode=episode,
                    prefer_cz=prefer_cz,
                )

            if best_ws_sub is not None:
                sub_url = get_webshare_file_link(best_ws_sub["ident"], download_type="file_download")
                sub_bytes = pooled_http_request(sub_url, method="GET", timeout=HTTP_TIMEOUT)[: 3 * 1024 * 1024]
                vtt_text = _bytes_to_vtt_text(sub_bytes)
        except Exception as exc:
            log(f"Webshare subtitle fetch skipped: {exc}")

        if not vtt_text and (imdb_id or title_orig or title_cs):
            vtt_text = fetch_opensubtitles_public_vtt(
                imdb_id=imdb_id,
                title=title_orig or title_cs,
                year=year,
                media_type=media_type,
                season=season,
                episode=episode,
                prefer_cz=prefer_cz,
            )

    return store_subtitle_vtt(vtt_text)


def get_cached_subtitle_vtt(sub_id):
    clean_id = SAFE_KEY_RE.sub("", str(sub_id or ""))
    with _SUBTITLE_MEM_LOCK:
        entry = _SUBTITLE_MEM.get(clean_id)
        if entry and entry.get("expires_at", 0) > time.time():
            return entry.get("vtt")
    return None