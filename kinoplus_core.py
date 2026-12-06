# -*- coding: utf-8 -*-
"""
Lokální modul pro stahování a parsování denních TV tipů z https://www.csfd.cz/televize/.
Používá výhradně standardní knihovny Pythonu 3 (a systémový curl, pokud je dostupný)
a běží přímo z IP adresy uživatele včetně řešení Anubis PoW výzvy.
"""

from datetime import datetime
import gzip
import hashlib
import html as html_lib
import http.cookiejar
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

CSFD_TV_URL = "https://www.csfd.cz/televize/"
ANUBIS_PASS_URL = "https://www.csfd.cz/.within.website/x/cmd/anubis/api/pass-challenge"
CACHE_FILENAME = "csfd_tv_cache.json"
CACHE_VERSION = 2
COOKIE_FILENAME = "csfd_cookies.txt"
CACHE_TTL_SECONDS = 2 * 3600
CURL_TIMEOUT = 12
HTTP_TIMEOUT = 12

SINGLE_TIME_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
SERIES_HINT_RE = re.compile(r"\b(seri[aá]l|tv\s*po[rř]ad|epizoda)\b", re.IGNORECASE)
HTML_TAG_RE = re.compile(r"<[^>]+>")
MULTI_SPACE_RE = re.compile(r"\s+")
TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
ANUBIS_SCRIPT_RE = re.compile(r'<script[^>]+id=["\']anubis_challenge["\'][^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL)
SCRIPT_STYLE_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
TIPS_START_RE = re.compile(r"TV\s+tipy\s+dne", re.IGNORECASE)
TIPS_FOOTER_RE = re.compile(r"(?:<footer\b|Mobiln[íi]\s+aplikace)", re.IGNORECASE)
STATION_IMG_RE = re.compile(r'<img[^>]+src=["\']([^"\']*tv_station/logos[^"\']+)["\'][^>]*>', re.IGNORECASE | re.DOTALL)
IMG_TAG_RE = re.compile(r"<img\b([^>]+)>", re.IGNORECASE | re.DOTALL)
STATION_SRC_RE = re.compile(r'(?:src|data-src)\s*=\s*["\']([^"\']*tv_station/logos[^"\']+)["\']', re.IGNORECASE)
STATION_NAME_RE = re.compile(r'(?:alt|title)\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
TIME_RANGE_RE = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\s*[-–—]\s*([01]?\d|2[0-3]):([0-5]\d)\b")
TITLE_ANCHOR_RE = re.compile(
    r'<a[^>]+class=["\'][^"\']*film-title-name[^"\']*["\'][^>]*>([^<]+)</a>',
    re.IGNORECASE | re.DOTALL,
)
YEAR_RE = re.compile(r"\((\d{4})\)")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

LAST_FETCH_INFO = {"title": "", "bytes": 0}


def get_last_fetch_info():
    return dict(LAST_FETCH_INFO)


def _strip_html(raw_html):
    text = HTML_TAG_RE.sub(" ", raw_html or "")
    text = html_lib.unescape(text)
    return MULTI_SPACE_RE.sub(" ", text).strip()


def _normalize_logo_url(raw_url):
    url = html_lib.unescape((raw_url or "").strip())
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return "https://www.csfd.cz" + url
    return url


def _extract_page_title(html_text):
    m = TITLE_TAG_RE.search(html_text or "")
    if not m:
        return "(bez titulku)"
    t = _strip_html(m.group(1))
    return t or "(prázdný titulek)"


def _decode_http_body(raw_bytes, encoding_header=""):
    enc = (encoding_header or "").lower()
    if "gzip" in enc:
        raw_bytes = gzip.decompress(raw_bytes)
    elif "deflate" in enc:
        raw_bytes = zlib.decompress(raw_bytes)
    return raw_bytes.decode("utf-8", errors="replace")


def _get_cookie_path(profile_dir=""):
    base = profile_dir or tempfile.gettempdir()
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, COOKIE_FILENAME)


def _http_get_curl(url, cookie_txt):
    cmd = [
        "curl",
        "-s",
        "-L",
        "--compressed",
        "-A",
        USER_AGENT,
        "-H",
        "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "-H",
        "Accept-Language: cs-CZ,cs;q=0.9",
        "-H",
        "Referer: https://www.csfd.cz/",
        "-b",
        cookie_txt,
        "-c",
        cookie_txt,
        url,
    ]
    run_kwargs = {"capture_output": True, "timeout": CURL_TIMEOUT, "check": False}
    if os.name == "nt":
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        run_kwargs["creationflags"] = creation_flags
        startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
        if startupinfo_cls is not None:
            si = startupinfo_cls()
            si.dwFlags |= getattr(subprocess, "STARTF_USESHOWWINDOW", 1)
            si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
            run_kwargs["startupinfo"] = si
    res = subprocess.run(cmd, **run_kwargs)
    if res.returncode != 0 and not res.stdout:
        err_msg = (res.stderr or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"curl selhal (kód {res.returncode}): {err_msg}")
    raw_bytes = res.stdout or b""
    return raw_bytes, raw_bytes.decode("utf-8", errors="replace")


def _http_get_urllib(url, cookie_txt):
    cj = http.cookiejar.MozillaCookieJar(cookie_txt)
    if os.path.exists(cookie_txt):
        try:
            cj.load(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "cs-CZ,cs;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Referer": "https://www.csfd.cz/",
            "Cache-Control": "no-cache",
        },
    )
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:
            raw_bytes = resp.read()
            html_text = _decode_http_body(raw_bytes, resp.headers.get("Content-Encoding", ""))
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            raise RuntimeError("Přístup na ČSFD byl dočasně omezen (Access Denied). Zkuste to později.")
        raise RuntimeError(f"ČSFD vrátilo chybu HTTP {exc.code}.")
    finally:
        try:
            cj.save(ignore_discard=True, ignore_expires=True)
        except Exception:
            pass
    return raw_bytes, html_text


def _fetch_with_session(url, cookie_txt):
    """Primárně použije systémový curl s cookie_txt; pokud curl chybí, použije záložní urllib."""
    try:
        return _http_get_curl(url, cookie_txt), True
    except (FileNotFoundError, OSError):
        return _http_get_urllib(url, cookie_txt), False
    except Exception:
        return _http_get_urllib(url, cookie_txt), False


def _solve_anubis_if_present(html_text, cookie_txt, redir_url=CSFD_TV_URL):
    """Vyřeší případnou Anubis SHA-256 PoW výzvu a odešle ji se stejným cookie_txt."""
    if not html_text or "anubis_challenge" not in html_text:
        return None

    m = ANUBIS_SCRIPT_RE.search(html_text)
    if not m:
        return None

    try:
        payload = json.loads(html_lib.unescape(m.group(1).strip()))
    except Exception:
        return None

    challenge_obj = payload.get("challenge")
    if isinstance(challenge_obj, dict):
        challenge_id = str(challenge_obj.get("id") or payload.get("id") or "")
        random_data = str(challenge_obj.get("randomData") or challenge_obj.get("challenge") or "")
        rules = payload.get("rules") or {}
        difficulty = int(rules.get("difficulty") or challenge_obj.get("difficulty") or 4)
    else:
        challenge_id = str(payload.get("id") or "")
        random_data = str(challenge_obj or payload.get("randomData") or "")
        rules = payload.get("rules") or {}
        difficulty = int(rules.get("difficulty") or payload.get("difficulty") or 4)

    if not random_data:
        return None

    difficulty = max(1, min(8, difficulty))
    prefix = "0" * difficulty
    base_bytes = random_data.encode("utf-8")
    t0 = time.time()
    nonce = 0
    digest = ""
    max_iters = min((16 ** difficulty) * 8, 5000000)

    while nonce < max_iters:
        digest = hashlib.sha256(base_bytes + str(nonce).encode("ascii")).hexdigest()
        if digest.startswith(prefix):
            break
        nonce += 1
    else:
        raise RuntimeError("Nepodařilo se vyřešit Anubis PoW výzvu.")

    elapsed_ms = max(1, int((time.time() - t0) * 1000))
    params = {
        "id": challenge_id,
        "response": digest,
        "nonce": str(nonce),
        "redir": redir_url,
        "elapsedTime": str(elapsed_ms),
    }
    pass_url = f"{ANUBIS_PASS_URL}?{urllib.parse.urlencode(params)}"
    (raw_bytes, next_html), _ = _fetch_with_session(pass_url, cookie_txt)

    if not next_html or "anubis_challenge" in next_html or "film-title-name" not in next_html:
        (raw_bytes, next_html), _ = _fetch_with_session(redir_url, cookie_txt)
    return raw_bytes, next_html


def _extract_tips_section_html(html_text):
    """Vyřízne výhradně blok od nadpisu 'TV tipy dne' až po patičku stránky."""
    if not html_text:
        return ""
    cleaned = SCRIPT_STYLE_RE.sub(" ", html_text)
    m_start = TIPS_START_RE.search(cleaned)
    if not m_start:
        return ""
    tail = cleaned[m_start.start():]
    m_footer = TIPS_FOOTER_RE.search(tail)
    if m_footer:
        return tail[:m_footer.start()]
    return tail


def _extract_station_logo_and_name(chunk_html):
    """Extrahuje logo stanice (tv_station/logos) a její název z alt/title."""
    m = STATION_IMG_RE.search(chunk_html or "")
    if not m:
        for im in IMG_TAG_RE.finditer(chunk_html or ""):
            attrs = im.group(1)
            src_m = STATION_SRC_RE.search(attrs)
            if src_m:
                logo_url = _normalize_logo_url(src_m.group(1))
                name_m = STATION_NAME_RE.search(attrs)
                station_name = _strip_html(name_m.group(1)) if name_m else "TV"
                return station_name or "TV", logo_url
        return "", ""

    full_tag = m.group(0)
    logo_url = _normalize_logo_url(m.group(1))
    name_m = STATION_NAME_RE.search(full_tag)
    station_name = _strip_html(name_m.group(1)) if name_m else "TV"
    return station_name or "TV", logo_url


def _parse_hhmm(hhmm):
    m = HHMM_RE.match(str(hhmm or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _format_hhmm(minutes):
    total = int(minutes) % 1440
    return f"{total // 60:02d}:{total % 60:02d}"


def _extract_start_end_from_text(text):
    tm_range = TIME_RANGE_RE.search(text or "")
    if tm_range:
        sh, sm, eh, em = tm_range.group(1), tm_range.group(2), tm_range.group(3), tm_range.group(4)
        return f"{int(sh):02d}:{sm}", f"{int(eh):02d}:{em}"
    tm_single = SINGLE_TIME_RE.search(text or "")
    if tm_single:
        sh, sm = tm_single.group(1), tm_single.group(2)
        return f"{int(sh):02d}:{sm}", ""
    return "", ""


def _fill_missing_end_times(entries):
    for i, entry in enumerate(entries):
        if entry.get("end"):
            continue
        start_min = _parse_hhmm(entry.get("start"))
        if start_min is None:
            continue
        station_key = str(entry.get("station") or "").strip().lower()
        next_diff = None
        next_start = ""
        if station_key and station_key != "tv":
            for j, other in enumerate(entries):
                if i == j:
                    continue
                if str(other.get("station") or "").strip().lower() != station_key:
                    continue
                o_min = _parse_hhmm(other.get("start"))
                if o_min is None:
                    continue
                diff = o_min - start_min
                if diff <= 0 and start_min >= 1080 and o_min < 360:
                    diff = (o_min + 1440) - start_min
                if 15 <= diff <= 300 and (next_diff is None or diff < next_diff):
                    next_diff = diff
                    next_start = other.get("start") or ""
        if next_start:
            entry["end"] = next_start
        else:
            default_len = 60 if entry.get("is_series") else 120
            entry["end"] = _format_hhmm(start_min + default_len)
    return entries


def parse_tv_html(html_text):
    """
    Rozparsuje sekci 'TV tipy dne' ze https://www.csfd.cz/televize/ na seznam slovníků:
    title, year, start, end, station, station_logo_url, is_series.
    """
    section_html = _extract_tips_section_html(html_text)
    if not section_html:
        return []

    entries = []
    seen = set()

    article_parts = section_html.split("<article")
    if len(article_parts) >= 2:
        prev_tail = article_parts[0][-1200:]
        for raw_part in article_parts[1:]:
            end_idx = raw_part.lower().find("</article>")
            if end_idx >= 0:
                block = raw_part[:end_idx]
                after_block = raw_part[end_idx:]
            else:
                block = raw_part
                after_block = ""

            tm_title = TITLE_ANCHOR_RE.search(block)
            if not tm_title:
                prev_tail = (block + after_block)[-1200:]
                continue

            title = html_lib.unescape(tm_title.group(1)).strip()
            title = MULTI_SPACE_RE.sub(" ", title)
            if not title:
                prev_tail = after_block[-1200:]
                continue

            after_title_html = block[tm_title.end():]
            ym = YEAR_RE.search(after_title_html) or YEAR_RE.search(block)
            year_str = ym.group(1) if ym else ""

            block_text = _strip_html(block)
            start_str, end_str = _extract_start_end_from_text(block_text)
            if not start_str:
                prev_tail = after_block[-1200:]
                continue

            station_name, station_logo_url = _extract_station_logo_and_name(block)
            if not station_logo_url:
                st_prev, logo_prev = _extract_station_logo_and_name(prev_tail)
                if logo_prev:
                    station_name = st_prev
                    station_logo_url = logo_prev

            prev_tail = after_block[-1200:]
            key = (title.lower(), year_str, start_str, (station_name or "").lower())
            if key not in seen:
                seen.add(key)
                entries.append({
                    "title": title,
                    "year": year_str,
                    "start": start_str,
                    "end": end_str,
                    "station": station_name or "TV",
                    "station_logo_url": station_logo_url,
                    "is_series": bool(SERIES_HINT_RE.search(block_text)),
                })
        if entries:
            return _fill_missing_end_times(entries[:40])

    matches = list(TITLE_ANCHOR_RE.finditer(section_html))
    for i, m in enumerate(matches):
        title = MULTI_SPACE_RE.sub(" ", html_lib.unescape(m.group(1))).strip()
        if not title:
            continue

        win_start = matches[i - 1].end() if i > 0 else max(0, m.start() - 1200)
        win_end = matches[i + 1].start() if i + 1 < len(matches) else min(len(section_html), m.end() + 1200)
        before_chunk = section_html[win_start:m.start()]
        after_chunk = section_html[m.end():win_end]

        ym = YEAR_RE.search(after_chunk[:250]) or YEAR_RE.search(before_chunk[-250:])
        year_str = ym.group(1) if ym else ""

        after_text = _strip_html(after_chunk)
        before_text = _strip_html(before_chunk)
        start_str, end_str = _extract_start_end_from_text(after_text)
        if not start_str:
            start_str, end_str = _extract_start_end_from_text(before_text)
        if not start_str:
            continue

        station_name, station_logo_url = _extract_station_logo_and_name(after_chunk)
        if not station_logo_url:
            station_name, station_logo_url = _extract_station_logo_and_name(before_chunk[-1200:])

        key = (title.lower(), year_str, start_str, (station_name or "").lower())
        if key not in seen:
            seen.add(key)
            entries.append({
                "title": title,
                "year": year_str,
                "start": start_str,
                "end": end_str,
                "station": station_name or "TV",
                "station_logo_url": station_logo_url,
                "is_series": bool(SERIES_HINT_RE.search(after_text + " " + before_text)),
            })

    return _fill_missing_end_times(entries[:40])


def _read_cache(profile_dir):
    if not profile_dir:
        return None
    cache_path = os.path.join(profile_dir, CACHE_FILENAME)
    if not os.path.exists(cache_path):
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if (
            isinstance(data, dict)
            and data.get("version") == CACHE_VERSION
            and data.get("expires_at", 0) > time.time()
        ):
            items = data.get("items") or []
            if len(items) > 0:
                return _fill_missing_end_times(items)
    except Exception:
        return None
    return None


def _write_cache(profile_dir, items):
    if not profile_dir or not items:
        return
    os.makedirs(profile_dir, exist_ok=True)
    cache_path = os.path.join(profile_dir, CACHE_FILENAME)
    try:
        with open(cache_path, "w", encoding="utf-8") as fh:
            json.dump(
                {"version": CACHE_VERSION, "expires_at": time.time() + CACHE_TTL_SECONDS, "items": items},
                fh,
                ensure_ascii=False,
                indent=2,
            )
    except Exception:
        pass


def get_tv_tips(profile_dir=""):
    """
    Stáhne (nebo načte z 2h cache) denní TV tipy přímo z https://www.csfd.cz/televize/.
    Používá systémový curl s cookies + Anubis SHA-256 PoW řešič (se záložním urllib).
    """
    global LAST_FETCH_INFO

    cached = _read_cache(profile_dir)
    if cached:
        return cached

    cookie_txt = _get_cookie_path(profile_dir)
    try:
        (raw_bytes, html_text), _ = _fetch_with_session(CSFD_TV_URL, cookie_txt)
    except Exception as exc:
        LAST_FETCH_INFO = {"title": "Chyba sítě", "bytes": 0}
        raise RuntimeError(f"Nepodařilo se stáhnout TV tipy z ČSFD: {exc}")

    if "anubis_challenge" in html_text:
        solved = _solve_anubis_if_present(html_text, cookie_txt, redir_url=CSFD_TV_URL)
        if solved is not None:
            raw_bytes, html_text = solved

    page_title = _extract_page_title(html_text)
    html_len = len(raw_bytes or b"")
    LAST_FETCH_INFO = {"title": page_title, "bytes": html_len}

    lower_html = html_text.lower()
    if "access denied" in lower_html and "film-title-name" not in lower_html:
        raise RuntimeError(f"Přístup na ČSFD byl omezen (title: {page_title}, délka: {html_len} B)")

    items = parse_tv_html(html_text)
    if items:
        _write_cache(profile_dir, items)
    return items


def classify_broadcast_status(item, now=None):
    """
    Určí stav vysílání vůči místnímu času (včetně přechodu přes půlnoc):
      - status: 'live' | 'upcoming' | 'finished' | 'unknown'
      - bucket: 0 (live), 1 (upcoming), 2 (finished), 3 (unknown)
      - start_sort_min: normalizovaný čas začátku pro chronologické řazení
    """
    start_min = _parse_hhmm(item.get("start"))
    if start_min is None:
        return {
            "status": "unknown",
            "bucket": 3,
            "start_sort_min": 9999,
            "is_live": False,
            "is_finished": False,
            "pct": 0,
            "elapsed": 0,
            "remaining": 0,
            "bar": "",
        }

    end_min = _parse_hhmm(item.get("end"))
    if end_min is None:
        end_min = start_min + (60 if item.get("is_series") else 120)
    if end_min <= start_min:
        end_min += 1440

    cur_dt = now if now is not None else datetime.now()
    now_min = cur_dt.hour * 60 + cur_dt.minute

    if now_min >= 1080 and start_min < 360:
        start_min += 1440
        end_min += 1440

    if now_min < start_min and end_min >= 1440 and (now_min + 1440) <= end_min:
        cur_min = now_min + 1440
    elif now_min < 360 and end_min >= 1440 and (now_min + 1440) > end_min:
        cur_min = now_min + 1440
    else:
        cur_min = now_min

    total_min = end_min - start_min
    if total_min > 0 and start_min <= cur_min < end_min:
        elapsed = cur_min - start_min
        remaining = end_min - cur_min
        pct = max(0, min(100, int(round((elapsed / float(total_min)) * 100))))
        filled = max(0, min(10, int(round(pct / 10.0))))
        bar = f"[COLOR lime]{'▰' * filled}[/COLOR][COLOR gray]{'▱' * (10 - filled)}[/COLOR] {pct}%"
        return {
            "status": "live",
            "bucket": 0,
            "start_sort_min": start_min,
            "is_live": True,
            "is_finished": False,
            "pct": pct,
            "elapsed": elapsed,
            "remaining": remaining,
            "bar": bar,
        }

    if cur_min < start_min:
        return {
            "status": "upcoming",
            "bucket": 1,
            "start_sort_min": start_min,
            "is_live": False,
            "is_finished": False,
            "pct": 0,
            "elapsed": 0,
            "remaining": start_min - cur_min,
            "bar": "",
        }

    return {
        "status": "finished",
        "bucket": 2,
        "start_sort_min": start_min,
        "is_live": False,
        "is_finished": True,
        "pct": 100,
        "elapsed": total_min,
        "remaining": 0,
        "bar": "",
    }


def live_progress(item, now=None):
    st = classify_broadcast_status(item, now=now)
    return {
        "is_live": st["is_live"],
        "is_finished": st["is_finished"],
        "status": st["status"],
        "bucket": st["bucket"],
        "start_sort_min": st["start_sort_min"],
        "pct": st["pct"],
        "elapsed": st["elapsed"],
        "remaining": st["remaining"],
        "bar": st["bar"],
    }


def live_label(item, now=None):
    prog = live_progress(item, now=now)
    if not prog["is_live"]:
        return ""
    station = str(item.get("station") or "TV").strip() or "TV"
    return f"[COLOR red][B][PRÁVĚ BĚŽÍ | {station}][/B][/COLOR] "
# -*- coding: utf-8 -*-
import concurrent.futures
import contextvars
from datetime import datetime, timedelta
import gzip
import hashlib
import html as html_lib
import http.client
import http.cookiejar
import io
import json
import logging
import os
import queue
import re
import ssl
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET

try:
    import requests
    from requests.adapters import HTTPAdapter
except ImportError:
    requests = None
    HTTPAdapter = None

import csfd_tv

logger = logging.getLogger("kinoplus")

ADDON_ID = "plugin.video.kinoplus"
ADDON_VERSION = "1.9.0"
WEBSHARE_API_BASE = "https://webshare.cz/api"
TMDB_API_BASE = "https://api.themoviedb.org/3"
TRAKT_API_BASE = "https://api.trakt.tv"
TRAKT_DEFAULT_CLIENT_ID = "jDqTydgrO1NtN2py17wi8Ng4kcIEiCEHfwXEP0QBb_Q"
MDBLIST_API_BASE = "https://api.mdblist.com"
OPENSUBTITLES_REST_BASE = "https://rest.opensubtitles.org/search"
TMDB_IMG_POSTER = "https://image.tmdb.org/t/p/w500"
TMDB_IMG_PERSON = "https://image.tmdb.org/t/p/h632"
TMDB_IMG_BACKDROP = "https://image.tmdb.org/t/p/original"
TMDB_IMG_LANDSCAPE = "https://image.tmdb.org/t/p/w1280"
TMDB_IMG_LOGO = "https://image.tmdb.org/t/p/w500"
CSFD_TV_URL = "https://www.csfd.cz/televize/"
DEFAULT_DEVICE_UUID = "a7b8c9d0-4e5f-4a1b-9c2d-8e7f6a5b4c3d"
HTTP_TIMEOUT = (2.5, 4.0)
HTTP_CONNECT_TIMEOUT = 2.5
HTTP_READ_TIMEOUT = 4.0
HTTP_POOL_CONNECTIONS = 20
HTTP_POOL_MAXSIZE = 20
TMDB_CACHE_TTL = 7 * 24 * 3600
TMDB_CACHE_MAX_ENTRIES = 1800
TMDB_PERSON_CACHE_FILE = "tmdb_person_cache.json"
TMDB_PERSON_CACHE_TTL = 7 * 24 * 3600
TMDB_PERSON_CACHE_MAX_ENTRIES = 1000
TMDB_LIST_CACHE_TTL = 2 * 3600
TMDB_LIST_CACHE_MAX_ENTRIES = 400
WS_BADGE_CACHE_FILE = "ws_badge_cache.json"
WS_BADGE_CACHE_TTL = 7 * 24 * 3600
WS_BADGE_CACHE_MAX_ENTRIES = 5000
CSFD_CACHE_TTL = 2 * 3600
PARALLEL_WORKERS = 14
BADGE_PROBE_WORKERS = 6
BADGE_PROBE_BUDGET_SEC = 1.5
BADGE_PROBE_REQ_TIMEOUT = 1.5
MIN_DUBBED_PAGE_ITEMS = 15
CHRISTMAS_KEYWORDS = "207317|1991"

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
TMDB_DETAIL_PATH_RE = re.compile(r"^/(?:movie|tv)/\d+(?:/videos)?$")
HTML_TAG_RE = re.compile(r"<[^>]+>")
CSFD_HHMM_RE = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*$")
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

_CACHE_LOCK = threading.Lock()
_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None
_ORIG_URLLIB_OPEN = urllib.request.urlopen
_REQUEST_SETTINGS = contextvars.ContextVar("kinoplus_settings", default=None)

_WS_SESSION_LOCK = threading.Lock()
_WS_SESSION_MEM = {}
_PT_SESSION_LOCK = threading.Lock()
_PT_SESSION_MEM = {}
_SUBTITLE_MEM_LOCK = threading.Lock()
_SUBTITLE_MEM = {}

COUNTRIES = [
    ("CZ", "Česko"),
    ("SK", "Slovensko"),
    ("US", "USA"),
    ("GB", "Velká Británie"),
    ("FR", "Francie"),
    ("DE", "Německo"),
    ("JP", "Japonsko"),
    ("KR", "Jižní Korea"),
    ("ES", "Španělsko"),
    ("IT", "Itálie"),
    ("CA", "Kanada"),
    ("AU", "Austrálie"),
]

COLLECTION_IDS = [
    (86311, "Marvel Cinematic Universe / Avengers"),
    (10, "Star Wars"),
    (1241, "Harry Potter"),
    (119, "Pán prstenů"),
    (121938, "Hobit"),
    (9485, "Rychle a zběsile"),
    (645, "James Bond"),
    (87359, "Mission: Impossible"),
    (328, "Jurský park / svět"),
    (726871, "Duna"),
    (404609, "John Wick"),
    (295, "Piráti z Karibiku"),
]

EXTRA_COLLECTION_IDS = COLLECTION_IDS + [
    (2344, "Matrix"),
    (87096, "Avatar"),
    (448150, "Deadpool"),
    (8945, "Šílený Max (Mad Max)"),
    (8091, "Vetřelec (Alien)"),
    (10194, "Toy Story: Příběh hraček"),
    (2150, "Shrek"),
    (263, "Temný rytíř (Batman)"),
    (131292, "Iron Man"),
]

STREAMING_SERVICES = [
    {"id": "netflix", "name": "Netflix", "movie_provider": "8", "tv_provider": "8", "network": "213"},
    {"id": "max", "name": "Max (HBO)", "movie_provider": "1899|384", "tv_provider": "1899|384", "network": "49"},
    {"id": "disney", "name": "Disney+", "movie_provider": "337", "tv_provider": "337", "network": "2739"},
    {"id": "apple", "name": "Apple TV+", "movie_provider": "350", "tv_provider": "350", "network": "2552"},
    {"id": "prime", "name": "Amazon Prime Video", "movie_provider": "119", "tv_provider": "119", "network": "1024"},
    {"id": "skyshowtime", "name": "SkyShowtime", "movie_provider": "1773", "tv_provider": "1773", "network": ""},
]

MDBLIST_PRESETS = [
    {
        "id": "top_watched",
        "name": "MDBList: Nejsledovanější filmy týdne",
        "url": "https://mdblist.com/lists/linaspurinis/top-watched-movies-of-the-week/json",
    },
    {
        "id": "top_imdb",
        "name": "MDBList: Nejlepší filmy podle IMDb",
        "url": "https://mdblist.com/lists/garycrawfordgc/best-movies-on-imdb/json",
    },
    {
        "id": "top_shows",
        "name": "MDBList: Nejlepší seriály",
        "url": "https://mdblist.com/lists/garycrawfordgc/best-tv-shows/json",
    },
    {
        "id": "latest_4k",
        "name": "MDBList: Novinky v 4K / HD",
        "url": "https://mdblist.com/lists/garycrawfordgc/latest-releases/json",
    },
    {
        "id": "trending_movies",
        "name": "MDBList: Trendy filmy",
        "url": "https://mdblist.com/lists/linaspurinis/trending-movies/json",
    },
]


def log(message):
    logger.info(str(message))


def set_request_settings(settings_dict):
    clean = dict(settings_dict) if isinstance(settings_dict, dict) else {}
    return _REQUEST_SETTINGS.set(clean)


def reset_request_settings(token):
    _REQUEST_SETTINGS.reset(token)


def get_setting(key, default=""):
    cur = _REQUEST_SETTINGS.get()
    if isinstance(cur, dict) and key in cur and cur[key] is not None and cur[key] != "":
        return str(cur[key])
    env_map = {
        "tmdb_api_key": "TMDB_API_KEY",
        "webshare_username": "WEBSHARE_USERNAME",
        "webshare_password": "WEBSHARE_PASSWORD",
        "prehrajto_email": "PREHRAJTO_EMAIL",
        "prehrajto_password": "PREHRAJTO_PASSWORD",
        "trakt_client_id": "TRAKT_CLIENT_ID",
        "mdblist_api_key": "MDBLIST_API_KEY",
    }
    env_key = env_map.get(key)
    if env_key and os.environ.get(env_key):
        return os.environ[env_key]
    return default


def get_bool_setting(key, default=True):
    cur = _REQUEST_SETTINGS.get()
    if isinstance(cur, dict) and key in cur and cur[key] is not None:
        val = cur[key]
        if isinstance(val, bool):
            return val
        low = str(val).strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
    return bool(default)


def get_int_setting(key, default=0):
    cur = _REQUEST_SETTINGS.get()
    if isinstance(cur, dict) and key in cur and cur[key] is not None and cur[key] != "":
        try:
            return int(cur[key])
        except (ValueError, TypeError):
            pass
    return int(default)


def get_prehrajto_settings():
    enabled = get_bool_setting("prehrajto_enabled", True)
    email = str(get_setting("prehrajto_email", "") or "").strip()
    password = str(get_setting("prehrajto_password", "") or "")
    return enabled, email, password


def get_preferred_language_mode():
    raw = str(get_setting("preferred_language", "") or "").strip()
    if raw != "":
        try:
            val = int(raw)
            if val in (0, 1, 2):
                return val
        except (ValueError, TypeError):
            pass
    if not get_bool_setting("prefer_cz_dub", True):
        return 2
    return 0


def get_profile_dir():
    path = os.environ.get("KINOPLUS_CACHE_DIR") or os.path.join(tempfile.gettempdir(), "kinoplus_web_cache")
    os.makedirs(path, exist_ok=True)
    return path


def has_webshare_creds():
    return bool(get_setting("webshare_username", "").strip() and get_setting("webshare_password", ""))


# =============================================================================
# HTTP Session & Connection Pool
# =============================================================================

def _requests_timeout(timeout=HTTP_TIMEOUT):
    if timeout is None:
        return HTTP_TIMEOUT
    if isinstance(timeout, (tuple, list)):
        c_t = float(timeout[0]) if len(timeout) > 0 else HTTP_CONNECT_TIMEOUT
        r_t = float(timeout[1]) if len(timeout) > 1 else c_t
        return (min(HTTP_CONNECT_TIMEOUT, c_t) if c_t > 0 else HTTP_CONNECT_TIMEOUT, max(0.2, r_t))
    val = max(0.2, float(timeout))
    return (min(HTTP_CONNECT_TIMEOUT, val), val)


def _scalar_timeout(timeout=HTTP_TIMEOUT, default=HTTP_READ_TIMEOUT):
    if timeout is None:
        return float(default)
    if isinstance(timeout, (tuple, list)):
        if len(timeout) > 1:
            return max(0.2, float(timeout[1]))
        if len(timeout) == 1:
            return max(0.2, float(timeout[0]))
        return float(default)
    return max(0.2, float(timeout))


class _StdlibKeepAlivePool:
    def __init__(self, maxsize=HTTP_POOL_MAXSIZE):
        self.maxsize = max(1, int(maxsize))
        self._lock = threading.Lock()
        self._pools = {}
        self._ssl_ctx = ssl.create_default_context()

    def _get_host_queue(self, key):
        with self._lock:
            q = self._pools.get(key)
            if q is None:
                q = queue.LifoQueue(maxsize=self.maxsize)
                self._pools[key] = q
            return q

    def _new_conn(self, scheme, host, port, timeout):
        sock_t = _scalar_timeout(timeout)
        if scheme == "https":
            return http.client.HTTPSConnection(host, port or 443, timeout=sock_t, context=self._ssl_ctx)
        return http.client.HTTPConnection(host, port or 80, timeout=sock_t)

    def request(self, method, url, data=None, headers=None, timeout=HTTP_TIMEOUT, _redirects=0):
        sock_t = _scalar_timeout(timeout)
        parsed = urllib.parse.urlparse(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        req_headers = dict(headers or {})
        req_headers.setdefault("Connection", "keep-alive")
        if data is not None and "Content-Length" not in req_headers and "content-length" not in req_headers:
            req_headers["Content-Length"] = str(len(data))

        pool_q = self._get_host_queue((scheme, host, port))
        for attempt in range(2):
            conn = None
            reused = False
            try:
                try:
                    conn = pool_q.get_nowait()
                    reused = True
                    if getattr(conn, "sock", None) is None:
                        reused = False
                        conn = None
                    else:
                        conn.timeout = sock_t
                        if conn.sock is not None:
                            conn.sock.settimeout(sock_t)
                except queue.Empty:
                    conn = None

                if conn is None:
                    conn = self._new_conn(scheme, host, port, sock_t)

                conn.request(method, path, body=data, headers=req_headers)
                resp = conn.getresponse()
                body = resp.read()
                status = resp.status
                reason = resp.reason or ""
                resp_headers = resp.headers
                should_close = resp.will_close or (str(resp_headers.get("Connection", "")).lower() == "close")

                if should_close:
                    try:
                        conn.close()
                    except Exception:
                        pass
                else:
                    try:
                        pool_q.put_nowait(conn)
                    except queue.Full:
                        try:
                            conn.close()
                        except Exception:
                            pass

                if status in (301, 302, 303, 307, 308) and _redirects < 5:
                    loc = resp_headers.get("Location")
                    if loc:
                        next_url = urllib.parse.urljoin(url, loc)
                        next_method = "GET" if status in (301, 302, 303) else method
                        next_data = None if next_method == "GET" else data
                        return self.request(next_method, next_url, data=next_data, headers=headers, timeout=sock_t, _redirects=_redirects + 1)

                if status >= 400:
                    raise urllib.error.HTTPError(url, status, reason, resp_headers, io.BytesIO(body))

                return body
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionError, OSError) as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if reused and attempt == 0:
                    continue
                if isinstance(exc, urllib.error.HTTPError):
                    raise
                raise urllib.error.URLError(exc)
            except urllib.error.HTTPError:
                raise
            except Exception as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                if reused and attempt == 0:
                    continue
                raise urllib.error.URLError(exc)

        raise urllib.error.URLError("HTTP connection failed")


def get_http_session():
    global _HTTP_SESSION
    with _HTTP_SESSION_LOCK:
        if _HTTP_SESSION is None:
            if requests is not None and HTTPAdapter is not None:
                sess = requests.Session()
                adapter = HTTPAdapter(pool_connections=HTTP_POOL_CONNECTIONS, pool_maxsize=HTTP_POOL_MAXSIZE)
                sess.mount("https://", adapter)
                sess.mount("http://", adapter)
                _HTTP_SESSION = sess
            else:
                _HTTP_SESSION = _StdlibKeepAlivePool(maxsize=HTTP_POOL_MAXSIZE)
        return _HTTP_SESSION


def _pooled_http_request(url, method="GET", data=None, headers=None, timeout=HTTP_TIMEOUT):
    req_headers = {"User-Agent": f"KinoPlus-Web/{ADDON_VERSION}"}
    if headers:
        req_headers.update(headers)

    if urllib.request.urlopen is not _ORIG_URLLIB_OPEN:
        req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
        with urllib.request.urlopen(req, timeout=_scalar_timeout(timeout)) as resp:
            return resp.read()

    session = get_http_session()
    if requests is not None and isinstance(session, requests.Session):
        resp = session.request(
            method=method,
            url=url,
            data=data,
            headers=req_headers,
            timeout=_requests_timeout(timeout),
        )
        if resp.status_code >= 400:
            raise urllib.error.HTTPError(
                url,
                resp.status_code,
                resp.reason or "",
                resp.headers,
                io.BytesIO(resp.content or b""),
            )
        return resp.content

    return session.request(method, url, data=data, headers=req_headers, timeout=_scalar_timeout(timeout))


# =============================================================================
# Local JSON Caches
# =============================================================================

_MEM_CACHES = {}
_LAST_DISK_HASHES = {}


def _read_json_file(filename, default):
    path = os.path.join(get_profile_dir(), filename)
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            return data if isinstance(data, type(default)) else default
    except Exception:
        return default


def _write_json_file(filename, data):
    path = os.path.join(get_profile_dir(), filename)
    try:
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        digest = hashlib.blake2b(payload.encode("utf-8"), digest_size=16).hexdigest()
        if _LAST_DISK_HASHES.get(path) == digest and os.path.exists(path):
            return
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(payload)
        _LAST_DISK_HASHES[path] = digest
    except Exception as exc:
        log(f"Failed to write {filename}: {exc}")


def _get_cache_entry(filename):
    profile_dir = get_profile_dir()
    key = (profile_dir, filename)
    if key not in _MEM_CACHES:
        _MEM_CACHES[key] = _read_json_file(filename, {})
    return _MEM_CACHES[key], key


def _prune_expiring_cache(cache, max_entries, now=None):
    cur = time.time() if now is None else now
    pruned = {
        k: v for k, v in cache.items()
        if isinstance(v, dict) and v.get("expires_at", 0) > cur
    }
    if len(pruned) > max_entries:
        sorted_keys = sorted(
            pruned.keys(),
            key=lambda k: pruned[k].get("expires_at", 0),
            reverse=True,
        )[:max_entries]
        pruned = {k: pruned[k] for k in sorted_keys}
    return pruned


def load_tmdb_cache():
    with _CACHE_LOCK:
        data, _ = _get_cache_entry("tmdb_cache.json")
        return dict(data)


def save_tmdb_cache(cache, dirty=True):
    if not dirty:
        return
    with _CACHE_LOCK:
        pruned = _prune_expiring_cache(cache, TMDB_CACHE_MAX_ENTRIES)
        profile_dir = get_profile_dir()
        _MEM_CACHES[(profile_dir, "tmdb_cache.json")] = pruned
        _write_json_file("tmdb_cache.json", pruned)


def load_tmdb_list_cache():
    with _CACHE_LOCK:
        data, _ = _get_cache_entry("tmdb_list_cache.json")
        return dict(data)


def save_tmdb_list_cache(cache, dirty=True):
    if not dirty:
        return
    with _CACHE_LOCK:
        pruned = _prune_expiring_cache(cache, TMDB_LIST_CACHE_MAX_ENTRIES)
        profile_dir = get_profile_dir()
        _MEM_CACHES[(profile_dir, "tmdb_list_cache.json")] = pruned
        _write_json_file("tmdb_list_cache.json", pruned)


def load_ws_badge_cache():
    with _CACHE_LOCK:
        data, _ = _get_cache_entry(WS_BADGE_CACHE_FILE)
        return dict(data)


def save_ws_badge_cache(cache, dirty=True):
    if not dirty:
        return
    with _CACHE_LOCK:
        pruned = _prune_expiring_cache(cache, WS_BADGE_CACHE_MAX_ENTRIES)
        profile_dir = get_profile_dir()
        _MEM_CACHES[(profile_dir, WS_BADGE_CACHE_FILE)] = pruned
        _write_json_file(WS_BADGE_CACHE_FILE, pruned)


def load_tmdb_person_cache():
    with _CACHE_LOCK:
        data, _ = _get_cache_entry(TMDB_PERSON_CACHE_FILE)
        return dict(data)


def save_tmdb_person_cache(cache, dirty=True):
    if not dirty:
        return
    with _CACHE_LOCK:
        pruned = _prune_expiring_cache(cache, TMDB_PERSON_CACHE_MAX_ENTRIES)
        profile_dir = get_profile_dir()
        _MEM_CACHES[(profile_dir, TMDB_PERSON_CACHE_FILE)] = pruned
        _write_json_file(TMDB_PERSON_CACHE_FILE, pruned)


def clear_all_caches():
    with _CACHE_LOCK:
        _MEM_CACHES.clear()
        _LAST_DISK_HASHES.clear()
        for fname in (
            "tmdb_cache.json",
            "tmdb_person_cache.json",
            "tmdb_list_cache.json",
            WS_BADGE_CACHE_FILE,
            "csfd_tv_cache.json",
        ):
            _write_json_file(fname, {})
    with _WS_SESSION_LOCK:
        _WS_SESSION_MEM.clear()
    with _PT_SESSION_LOCK:
        _PT_SESSION_MEM.clear()
    with _SUBTITLE_MEM_LOCK:
        _SUBTITLE_MEM.clear()


# =============================================================================
# Pure-Python Unix MD5-Crypt ($1$) & Webshare Authentication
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


def get_device_uuid():
    raw = get_setting("device_uuid", "").strip()
    if len(raw) >= 16:
        return raw
    return DEFAULT_DEVICE_UUID


def post_webshare(endpoint, params, timeout=HTTP_TIMEOUT):
    url = f"{WEBSHARE_API_BASE}/{endpoint.strip('/')}/"
    encoded = urllib.parse.urlencode({k: str(v) for k, v in params.items()}).encode("utf-8")
    xml_bytes = _pooled_http_request(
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
        log("Webshare /api/file_link/ vrátil chybu, prázdný odkaz nebo /300000/ – obnovuji token.")
        clear_webshare_token()
        fresh_token = ensure_webshare_token(force_refresh=True)
        link_root = _request_file_link(fresh_token)
        status = _xml_text(link_root, "status").upper()
        stream_url = _xml_text(link_root, "link")

    if status != "OK":
        msg = _xml_text(link_root, "message", "Nepodařilo se získat přímý odkaz ze Webshare.cz.")
        if _is_webshare_vip_error(msg):
            raise RuntimeError("Váš Webshare.cz VIP účet vypršel nebo není aktivní. Obnovte prosím VIP předplatné.")
        is_vip, _ = check_webshare_vip_active()
        if not is_vip:
            raise RuntimeError("Váš Webshare.cz VIP účet vypršel nebo není aktivní. Pro přehrávání v plné kvalitě obnovte VIP.")
        raise RuntimeError(msg)
    if not stream_url or not stream_url.startswith(("http://", "https://")):
        raise RuntimeError("Neplatná URL adresa z Webshare.cz.")
    if "/300000/" in stream_url:
        raise RuntimeError("Webshare.cz vrátil omezený free odkaz (/300000/) – zkontrolujte prosím aktivní VIP předplatné.")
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
# Přehraj.to Client & Resolver
# =============================================================================

PREHRAJTO_BASE_URL = "https://prehraj.to"
PREHRAJTO_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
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
            timeout=_requests_timeout(timeout),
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

    req = urllib.request.Request(url, data=body_bytes, method=method.upper(), headers=req_headers)
    final_url = url
    try:
        with opener.open(req, timeout=_scalar_timeout(timeout)) as resp:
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
            log("Přehraj.to detail stránky hlásí odhlášení – provádím tichý re-login.")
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
        log("Ověření streamu odhalilo /300000/ po přesměrování – obnovuji Webshare token.")
        clear_webshare_token()
        ensure_webshare_token(force_refresh=True)
        stream_url, pt_sub_url, extra_headers = _resolve_raw_stream_entry(stream_entry)
        ok, _, reason, is_ws_300k = verify_playable_stream_url(
            stream_url, extra_headers=extra_headers, source=source, timeout=timeout
        )
        if not ok and is_ws_300k:
            is_vip, _ = check_webshare_vip_active()
            if not is_vip:
                raise RuntimeError("Váš Webshare.cz VIP účet vypršel nebo není aktivní. Obnovte prosím VIP předplatné.")
            raise RuntimeError("Webshare.cz vrátil omezený free odkaz (/300000/) – zkontrolujte prosím aktivní VIP předplatné.")

    if not ok:
        raise RuntimeError(reason or "Vybraný stream není momentálně dostupný.")

    return stream_url, pt_sub_url


# =============================================================================
# Pro Scene Title Parser, Subtitle/Dubbing Classifier & Webshare Scoring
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


def _tokenize_alnum(text):
    clean = NON_ALNUM_RE.sub(" ", strip_diacritics(text or "").lower()).strip()
    return clean.split() if clean else []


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


def _normalize_sequel_token(tok):
    if tok in SEQUEL_ROMAN_TO_ARABIC:
        return SEQUEL_ROMAN_TO_ARABIC[tok]
    if tok in SEQUEL_WORDS_TO_ARABIC:
        return SEQUEL_WORDS_TO_ARABIC[tok]
    return tok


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
        has_cz_subs = bool(
            has_cz_token
            or has_sk_token
            or CZ_SUB_PHRASE_RE.search(masked)
        )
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
        return "EN+Tit"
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
        lower = strip_diacritics(name or "").lower()
        has_sk_tok = bool(SK_TOKEN_RE.search(lower) or SK_SUB_PHRASE_RE.search(lower))
        has_cz_tok = bool(CZ_TOKEN_RE.search(lower))
        if has_sk_tok and not has_cz_tok:
            tags.append("SK+Tit")
        else:
            tags.append("CZ+Tit")

    if has_sk:
        if has_cz_subs and not has_cz_dub:
            if "SK+Tit" not in tags:
                tags.append("SK+Tit")
        elif "SK" not in tags:
            tags.append("SK")

    return tags


def sort_catalog_language_tags(tag_set):
    normalized = set(tag_set or ())
    if "CZ" in normalized and "CZ+Tit" in normalized:
        normalized.discard("CZ+Tit")
    if "SK" in normalized and "SK+Tit" in normalized:
        normalized.discard("SK+Tit")
    return [t for t in CATALOG_TAG_ORDER if t in normalized]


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
        order = {"EN+Tit": 4, "EN": 3, "CZ+Tit": 2, "CZ dabing": 1, "SK": 1}
    else:
        order = {"CZ dabing": 4, "CZ+Tit": 4, "SK": 3, "EN+Tit": 2, "EN": 1}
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
    cur_settings = _REQUEST_SETTINGS.get()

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
    cur_settings = _REQUEST_SETTINGS.get()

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
            raw_bytes = _pooled_http_request(url, method="GET", headers=headers, timeout=HTTP_TIMEOUT)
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
        sub_bytes = _pooled_http_request(dl_url, method="GET", headers={"User-Agent": "TemporaryUserAgent"}, timeout=HTTP_TIMEOUT)[: 3 * 1024 * 1024]
        return _bytes_to_vtt_text(sub_bytes)
    except Exception as exc:
        log(f"OpenSubtitles public download failed: {exc}")
        return None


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
                sub_bytes = _pooled_http_request(sub_url, method="GET", timeout=HTTP_TIMEOUT)[: 3 * 1024 * 1024]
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


def get_cached_subtitle_vtt(sub_id):
    clean_id = SAFE_KEY_RE.sub("", str(sub_id or ""))
    with _SUBTITLE_MEM_LOCK:
        entry = _SUBTITLE_MEM.get(clean_id)
        if entry and entry.get("expires_at", 0) > time.time():
            return entry.get("vtt")
    return None


# =============================================================================
# TMDB API Client + Cache + Person Localization
# =============================================================================

def _build_tmdb_list_cache_key(tmdb_path, query_params):
    clean = sorted(
        (str(k), str(v))
        for k, v in (query_params or {}).items()
        if v is not None and v != "" and k != "api_key"
    )
    return f"{tmdb_path}?{urllib.parse.urlencode(clean)}" if clean else tmdb_path


def fetch_tmdb(tmdb_path, query_params=None, use_list_cache=True):
    api_key = get_setting("tmdb_api_key", "").strip()
    if not api_key:
        raise RuntimeError("Zadejte TMDB API klíč v nastavení.")

    can_cache = use_list_cache and not TMDB_DETAIL_PATH_RE.match(tmdb_path or "")
    list_cache_key = None
    list_cache = None
    if can_cache:
        list_cache_key = _build_tmdb_list_cache_key(tmdb_path, query_params)
        list_cache = load_tmdb_list_cache()
        entry = list_cache.get(list_cache_key)
        if isinstance(entry, dict) and entry.get("expires_at", 0) > time.time() and isinstance(entry.get("data"), dict):
            return entry["data"]

    is_bearer = len(api_key) > 45 or "." in api_key
    params = dict(query_params or {})
    if not is_bearer:
        params["api_key"] = api_key

    clean_params = {k: str(v) for k, v in params.items() if v is not None and v != ""}
    url = f"{TMDB_API_BASE}{tmdb_path}"
    if clean_params:
        url = f"{url}?{urllib.parse.urlencode(clean_params)}"

    headers = {"Accept": "application/json"}
    if is_bearer:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        raw_bytes = _pooled_http_request(url, method="GET", headers=headers, timeout=HTTP_TIMEOUT)
        payload = json.loads(raw_bytes.decode("utf-8"))
    except urllib.error.HTTPError as err:
        if err.code == 401:
            raise RuntimeError("Neplatný TMDB API klíč. Zkontrolujte nastavení.")
        raise RuntimeError(f"TMDB HTTP {err.code}")

    if can_cache and list_cache is not None and isinstance(payload, dict):
        list_cache[list_cache_key] = {
            "expires_at": time.time() + TMDB_LIST_CACHE_TTL,
            "data": payload,
        }
        save_tmdb_list_cache(list_cache, dirty=True)

    return payload


def select_best_tmdb_logo(images_obj, prefer_sk=True):
    logos = (images_obj or {}).get("logos") or []
    if not logos:
        return ""

    def lang_rank(lang):
        norm = str(lang).lower().strip() if lang else ""
        if prefer_sk:
            if norm == "cs":
                return 4
            if norm == "sk":
                return 3
            if norm == "en":
                return 2
            if norm == "":
                return 1
            return 0
        if norm == "cs":
            return 3
        if norm == "en":
            return 2
        if norm == "":
            return 1
        return 0

    valid = [lg for lg in logos if lg.get("file_path") and lang_rank(lg.get("iso_639_1")) > 0]
    if not valid:
        return ""

    valid.sort(
        key=lambda lg: (
            lang_rank(lg.get("iso_639_1")),
            1 if str(lg.get("file_path", "")).lower().endswith(".png") else 0,
            float(lg.get("vote_average") or 0),
            int(lg.get("vote_count") or 0),
        ),
        reverse=True,
    )
    return f"{TMDB_IMG_LOGO}{valid[0]['file_path']}"


def _backdrop_to_landscape_url(val):
    raw = str(val or "").strip()
    if not raw:
        return ""
    if raw.startswith(TMDB_IMG_BACKDROP):
        return f"{TMDB_IMG_LANDSCAPE}{raw[len(TMDB_IMG_BACKDROP):]}"
    if raw.startswith(TMDB_IMG_LANDSCAPE):
        return raw
    if raw.startswith(TMDB_IMG_POSTER):
        return f"{TMDB_IMG_LANDSCAPE}{raw[len(TMDB_IMG_POSTER):]}"
    if raw.startswith("/"):
        return f"{TMDB_IMG_LANDSCAPE}{raw}"
    return raw


def _extract_alternative_titles(details):
    alt_block = details.get("alternative_titles") or {}
    raw_list = alt_block.get("titles") or alt_block.get("results") or []
    allowed_regions = {"CZ", "SK", "US", "GB"}
    titles = []
    seen = set()
    for entry in raw_list:
        iso = str(entry.get("iso_3166_1") or "").upper()
        t = str(entry.get("title") or "").strip()
        if iso in allowed_regions and t and t.lower() not in seen:
            seen.add(t.lower())
            titles.append(t)
    return titles[:12]


def normalize_tmdb_item(item, forced_type=None):
    media_type = forced_type or (
        "tv" if (item.get("media_type") == "tv" or item.get("first_air_date")) else "movie"
    )
    title = str(item.get("title") or item.get("name") or "")
    original_title = str(item.get("original_title") or item.get("original_name") or title)
    release_date = str(item.get("release_date") or item.get("first_air_date") or "")
    year = release_date[:4] if release_date else ""
    poster_path = item.get("poster_path")
    backdrop_path = item.get("backdrop_path")
    vote_avg = item.get("vote_average")
    rating = round(float(vote_avg), 1) if isinstance(vote_avg, (int, float)) else 0.0

    return {
        "id": int(item["id"]),
        "media_type": media_type,
        "imdb_id": str(item.get("imdb_id") or ""),
        "title": title,
        "original_title": original_title,
        "alt_titles": [],
        "overview": str(item.get("overview") or ""),
        "year": year,
        "release_date": release_date,
        "poster": f"{TMDB_IMG_POSTER}{poster_path}" if poster_path else "",
        "fanart": f"{TMDB_IMG_BACKDROP}{backdrop_path}" if backdrop_path else "",
        "landscape": f"{TMDB_IMG_LANDSCAPE}{backdrop_path}" if backdrop_path else "",
        "clearlogo": "",
        "duration": 0,
        "genres": [],
        "tagline": "",
        "rating": rating,
        "lang_tags": [],
    }


def _extract_detail_fields(details, media_type):
    if media_type == "movie":
        runtime_min = int(details.get("runtime") or 0)
    else:
        ep_rt = details.get("episode_run_time") or []
        runtime_min = int(ep_rt[0]) if ep_rt else 45
    genres = [g.get("name") for g in (details.get("genres") or []) if g.get("name")]
    clearlogo = select_best_tmdb_logo(details.get("images"), prefer_sk=True)
    vote_avg = details.get("vote_average")
    rating = round(float(vote_avg), 1) if isinstance(vote_avg, (int, float)) else 0.0
    alt_titles = _extract_alternative_titles(details)
    ext_ids = details.get("external_ids") or {}
    imdb_id = str(details.get("imdb_id") or ext_ids.get("imdb_id") or "")
    release_date = str(details.get("release_date") or details.get("first_air_date") or "")
    b_path = details.get("backdrop_path")
    if not b_path:
        backdrops = ((details.get("images") or {}).get("backdrops")) or []
        if backdrops and backdrops[0].get("file_path"):
            b_path = backdrops[0]["file_path"]
    return {
        "imdb_id": imdb_id,
        "duration": runtime_min * 60 if runtime_min > 0 else 0,
        "genres": genres,
        "clearlogo": clearlogo,
        "tagline": str(details.get("tagline") or ""),
        "overview": str(details.get("overview") or ""),
        "rating": rating,
        "release_date": release_date,
        "alt_titles": alt_titles,
        "poster": f"{TMDB_IMG_POSTER}{details['poster_path']}" if details.get("poster_path") else "",
        "fanart": f"{TMDB_IMG_BACKDROP}{b_path}" if b_path else "",
        "landscape": f"{TMDB_IMG_LANDSCAPE}{b_path}" if b_path else "",
        "af_images_ok": True,
        "expires_at": time.time() + TMDB_CACHE_TTL,
    }


def get_tmdb_detail_cached(media_type, tmdb_id):
    cache_key = f"{media_type}:{tmdb_id}"
    cache = load_tmdb_cache()
    cached = cache.get(cache_key)
    if (
        isinstance(cached, dict)
        and cached.get("expires_at", 0) > time.time()
        and "alt_titles" in cached
        and "imdb_id" in cached
        and cached.get("af_images_ok")
    ):
        return cached

    details = fetch_tmdb(
        f"/{media_type}/{tmdb_id}",
        {
            "language": "cs-CZ",
            "append_to_response": "external_ids,alternative_titles,images",
            "include_image_language": "cs,sk,en,null",
        },
    )
    fields = _extract_detail_fields(details, media_type)
    cache[cache_key] = fields
    save_tmdb_cache(cache)
    return fields


def enrich_tmdb_items_parallel(items):
    if not items or not get_bool_setting("preload_tmdb_details", True):
        return items

    cache = load_tmdb_cache()
    now = time.time()
    missing = []

    for item in items:
        key = f"{item['media_type']}:{item['id']}"
        cached = cache.get(key)
        if (
            isinstance(cached, dict)
            and cached.get("expires_at", 0) > now
            and "alt_titles" in cached
            and "imdb_id" in cached
            and cached.get("af_images_ok")
        ):
            item["imdb_id"] = item.get("imdb_id") or cached.get("imdb_id") or ""
            item["duration"] = int(cached.get("duration") or 0)
            item["clearlogo"] = cached.get("clearlogo") or ""
            item["genres"] = cached.get("genres") or []
            item["tagline"] = cached.get("tagline") or ""
            item["alt_titles"] = cached.get("alt_titles") or []
            if cached.get("landscape"):
                item["landscape"] = cached["landscape"]
            if not item.get("overview") and cached.get("overview"):
                item["overview"] = cached["overview"]
            if not item.get("rating") and cached.get("rating"):
                item["rating"] = cached["rating"]
        else:
            missing.append(item)

    if not missing:
        return items

    cur_settings = _REQUEST_SETTINGS.get()

    def _fetch_one(item):
        tok = set_request_settings(cur_settings)
        try:
            details = fetch_tmdb(
                f"/{item['media_type']}/{item['id']}",
                {
                    "language": "cs-CZ",
                    "append_to_response": "external_ids,alternative_titles,images",
                    "include_image_language": "cs,sk,en,null",
                },
            )
            return f"{item['media_type']}:{item['id']}", _extract_detail_fields(details, item["media_type"])
        finally:
            reset_request_settings(tok)

    new_entries = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
        futures = [pool.submit(_fetch_one, it) for it in missing]
        for fut in concurrent.futures.as_completed(futures):
            try:
                key, fields = fut.result()
                new_entries[key] = fields
            except Exception as exc:
                log(f"Parallel TMDB detail error: {exc}")

    if new_entries:
        cache.update(new_entries)
        save_tmdb_cache(cache)
        for item in missing:
            fields = new_entries.get(f"{item['media_type']}:{item['id']}")
            if fields:
                item["imdb_id"] = item.get("imdb_id") or fields.get("imdb_id") or ""
                item["duration"] = int(fields.get("duration") or 0)
                item["clearlogo"] = fields.get("clearlogo") or ""
                item["genres"] = fields.get("genres") or []
                item["tagline"] = fields.get("tagline") or ""
                item["alt_titles"] = fields.get("alt_titles") or []
                if fields.get("landscape"):
                    item["landscape"] = fields["landscape"]
                if not item.get("overview") and fields.get("overview"):
                    item["overview"] = fields["overview"]
                if not item.get("rating") and fields.get("rating"):
                    item["rating"] = fields["rating"]

    return items


def get_movie_recommendations(tmdb_id, media_type="movie", limit=12):
    if not tmdb_id or not get_setting("tmdb_api_key", "").strip():
        return []
    try:
        data = fetch_tmdb(f"/{media_type}/{tmdb_id}/recommendations", {"language": "cs-CZ", "page": "1"})
        results = [r for r in (data.get("results") or []) if r.get("poster_path")]
        if not results:
            data = fetch_tmdb(f"/{media_type}/{tmdb_id}/similar", {"language": "cs-CZ", "page": "1"})
            results = [r for r in (data.get("results") or []) if r.get("poster_path")]
        return [normalize_tmdb_item(r, forced_type=media_type) for r in results[:limit]]
    except Exception as exc:
        log(f"TMDB recommendations error ({media_type}:{tmdb_id}): {exc}")
        return []


def get_full_media_detail(media_type, tmdb_id):
    details = fetch_tmdb(
        f"/{media_type}/{tmdb_id}",
        {
            "language": "cs-CZ",
            "append_to_response": "external_ids,alternative_titles,images,credits,videos",
            "include_image_language": "cs,sk,en,null",
        },
        use_list_cache=False,
    )
    fields = _extract_detail_fields(details, media_type)
    cache = load_tmdb_cache()
    cache[f"{media_type}:{tmdb_id}"] = fields
    save_tmdb_cache(cache)

    item = normalize_tmdb_item(details, forced_type=media_type)
    item.update({
        "imdb_id": fields["imdb_id"],
        "duration": fields["duration"],
        "genres": fields["genres"],
        "clearlogo": fields["clearlogo"],
        "tagline": fields["tagline"],
        "overview": fields["overview"] or item["overview"],
        "rating": fields["rating"] or item["rating"],
        "alt_titles": fields["alt_titles"],
        "poster": fields["poster"] or item["poster"],
        "fanart": fields["fanart"] or item["fanart"],
        "landscape": fields["landscape"] or item["landscape"],
    })

    credits = details.get("credits") or {}
    cast_list = []
    for c in (credits.get("cast") or [])[:20]:
        if not c.get("id") or not c.get("name"):
            continue
        cast_list.append({
            "id": int(c["id"]),
            "name": str(c["name"]),
            "role": str(c.get("character") or ""),
            "profile": f"{TMDB_IMG_PERSON}{c['profile_path']}" if c.get("profile_path") else "",
        })

    crew_list = []
    seen_crew = set()
    for cr in (credits.get("crew") or []):
        job = str(cr.get("job") or "")
        if job.lower() not in ("director", "writer", "screenplay", "creator", "executive producer"):
            continue
        cid = cr.get("id")
        if not cid or cid in seen_crew:
            continue
        seen_crew.add(cid)
        crew_list.append({
            "id": int(cid),
            "name": str(cr.get("name") or ""),
            "role": _translate_person_department(job, cr.get("gender") or 0),
            "profile": f"{TMDB_IMG_PERSON}{cr['profile_path']}" if cr.get("profile_path") else "",
        })
        if len(crew_list) >= 8:
            break

    seasons = []
    if media_type == "tv":
        for s in (details.get("seasons") or []):
            s_num = int(s.get("season_number") or 0)
            if s_num <= 0:
                continue
            seasons.append({
                "season_number": s_num,
                "name": str(s.get("name") or f"Série {s_num}"),
                "episode_count": int(s.get("episode_count") or 0),
                "poster": f"{TMDB_IMG_POSTER}{s['poster_path']}" if s.get("poster_path") else item["poster"],
                "air_date": str(s.get("air_date") or ""),
            })

    videos = (details.get("videos") or {}).get("results") or []
    yt_videos = [v for v in videos if v.get("site") == "YouTube" and v.get("key")]
    if not yt_videos:
        try:
            en_vids = fetch_tmdb(f"/{media_type}/{tmdb_id}/videos", {"language": "en-US"}, use_list_cache=False).get("results") or []
            yt_videos = [v for v in en_vids if v.get("site") == "YouTube" and v.get("key")]
        except Exception:
            yt_videos = []
    yt_videos.sort(key=lambda v: 0 if str(v.get("type")).lower() == "trailer" else 1)
    trailer_key = str(yt_videos[0]["key"]) if yt_videos else ""

    similar = get_movie_recommendations(tmdb_id, media_type=media_type, limit=12)

    return {
        "item": item,
        "seasons": seasons,
        "cast": cast_list,
        "crew": crew_list,
        "trailer_key": trailer_key,
        "similar": similar,
    }


def get_tv_season_episodes(tv_id, season):
    season_data = fetch_tmdb(f"/tv/{tv_id}/season/{season}", {"language": "cs-CZ"})
    episodes = []
    for ep in (season_data.get("episodes") or []):
        ep_num = int(ep.get("episode_number") or 0)
        s_num = int(ep.get("season_number") or season)
        ep_runtime = int(ep.get("runtime") or 0)
        still = f"{TMDB_IMG_LANDSCAPE}{ep['still_path']}" if ep.get("still_path") else ""
        episodes.append({
            "season": s_num,
            "episode": ep_num,
            "name": str(ep.get("name") or f"Epizoda {ep_num}"),
            "overview": str(ep.get("overview") or ""),
            "air_date": str(ep.get("air_date") or ""),
            "duration": ep_runtime * 60 if ep_runtime else 0,
            "runtime_min": ep_runtime,
            "rating": round(float(ep.get("vote_average") or 0), 1),
            "still": still,
        })
    return episodes


# =============================================================================
# Person Localization, Bio Caching & Filmography
# =============================================================================

PERSON_DEPT_CS = {
    "directing": "Režie",
    "director": "Režie",
    "writing": "Scénář",
    "screenplay": "Scénář",
    "writer": "Scénář",
    "story": "Scénář",
    "production": "Produkce",
    "producer": "Produkce",
    "executive producer": "Produkce",
    "creator": "Tvůrce",
    "sound": "Zvuk",
    "original music composer": "Zvuk",
    "music": "Zvuk",
    "camera": "Kamera",
    "director of photography": "Kamera",
    "cinematography": "Kamera",
    "editing": "Střih",
    "editor": "Střih",
    "art": "Výprava / Efekty",
    "visual effects": "Výprava / Efekty",
    "art direction": "Výprava / Efekty",
    "production design": "Výprava / Efekty",
}


def _translate_person_department(dept, gender=0):
    raw = str(dept or "").strip()
    low = raw.lower()
    if not low:
        return ""
    if low == "acting":
        try:
            return "Herečka" if int(gender or 0) == 1 else "Herec"
        except (ValueError, TypeError):
            return "Herec"
    return PERSON_DEPT_CS.get(low, raw)


def _format_czech_date(date_str):
    raw = str(date_str or "").strip()
    if not raw:
        return ""
    parts = raw.split("-")
    if len(parts) == 3:
        try:
            y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
            return f"{d}. {m}. {y}"
        except (ValueError, TypeError):
            pass
    return raw


def _truncate_bio_sentence(text, max_chars=500):
    clean = MULTI_SPACE_RE.sub(" ", str(text or "")).strip()
    if not clean or len(clean) <= max_chars:
        return clean
    window = clean[:max_chars]
    best_cut = -1
    for idx in range(len(window) - 1, -1, -1):
        ch = window[idx]
        if ch in ".!?":
            next_ch = clean[idx + 1] if idx + 1 < len(clean) else ""
            if idx >= 80 and (not next_ch or next_ch.isspace()):
                best_cut = idx + 1
                break
    if best_cut > 0:
        return window[:best_cut].strip()
    sp = window.rfind(" ", 0, max(1, max_chars - 3))
    if sp > 0:
        return window[:sp].rstrip(" ,;:-") + "..."
    return window[: max(1, max_chars - 3)] + "..."


def _extract_person_fanart(person_obj):
    known = sorted(
        list(person_obj.get("known_for") or []),
        key=lambda x: float(x.get("popularity") or 0),
        reverse=True,
    )
    for kf in known:
        bd = kf.get("backdrop_path")
        if bd:
            return f"{TMDB_IMG_BACKDROP}{bd}"
    return ""


def _filter_and_sort_people(raw_results):
    by_id = {}
    for p in raw_results or []:
        if not isinstance(p, dict) or not p.get("name"):
            continue
        pid = p.get("id")
        if not pid:
            continue
        existing = by_id.get(pid)
        if existing is None:
            by_id[pid] = p
        else:
            existing_score = (1 if existing.get("profile_path") else 0, len(existing.get("known_for") or []), float(existing.get("popularity") or 0))
            new_score = (1 if p.get("profile_path") else 0, len(p.get("known_for") or []), float(p.get("popularity") or 0))
            if new_score > existing_score:
                by_id[pid] = p

    unique = list(by_id.values())
    unique.sort(key=lambda p: float(p.get("popularity") or 0), reverse=True)

    has_relevant = any(bool(p.get("profile_path")) or bool(p.get("known_for")) for p in unique)
    if not has_relevant:
        return unique

    names_with_photo = {
        normalize_compare_title(p.get("name") or "")
        for p in unique
        if p.get("profile_path")
    }
    filtered = []
    for p in unique:
        has_photo = bool(p.get("profile_path"))
        has_known = bool(p.get("known_for"))
        if not has_photo and not has_known:
            continue
        if not has_photo and normalize_compare_title(p.get("name") or "") in names_with_photo:
            continue
        filtered.append(p)
    return filtered or unique


def _fetch_person_detail_localized(person_id):
    cs_data = fetch_tmdb(f"/person/{person_id}", {"language": "cs-CZ"}) or {}
    bio = str(cs_data.get("biography") or "").strip()
    if not bio:
        try:
            en_data = fetch_tmdb(f"/person/{person_id}", {"language": "en-US"}) or {}
            bio = str(en_data.get("biography") or "").strip()
            for field in ("birthday", "place_of_birth", "known_for_department", "profile_path", "gender"):
                if not cs_data.get(field) and en_data.get(field):
                    cs_data[field] = en_data.get(field)
        except Exception:
            pass
    return {
        "birthday": str(cs_data.get("birthday") or ""),
        "place_of_birth": str(cs_data.get("place_of_birth") or ""),
        "biography": bio,
        "known_for_department": str(cs_data.get("known_for_department") or ""),
        "gender": int(cs_data.get("gender") or 0),
        "profile_path": str(cs_data.get("profile_path") or ""),
        "expires_at": time.time() + TMDB_PERSON_CACHE_TTL,
    }


def enrich_people_details_parallel(people, top_n=12):
    if not people:
        return {}
    cache = load_tmdb_person_cache()
    now = time.time()
    result_map = {}
    missing_ids = []

    for idx, p in enumerate(people):
        pid_key = str(p["id"])
        cached = cache.get(pid_key)
        if isinstance(cached, dict) and cached.get("expires_at", 0) > now and "biography" in cached:
            result_map[pid_key] = cached
        elif idx < top_n:
            missing_ids.append(p["id"])

    if missing_ids:
        cur_settings = _REQUEST_SETTINGS.get()

        def _fetch_p(pid):
            tok = set_request_settings(cur_settings)
            try:
                return _fetch_person_detail_localized(pid)
            finally:
                reset_request_settings(tok)

        new_entries = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(missing_ids))) as pool:
            futs = {pool.submit(_fetch_p, pid): pid for pid in missing_ids}
            for fut in concurrent.futures.as_completed(futs):
                pid = futs[fut]
                try:
                    new_entries[str(pid)] = fut.result()
                except Exception as exc:
                    log(f"Parallel person detail error ({pid}): {exc}")
        if new_entries:
            cache.update(new_entries)
            save_tmdb_person_cache(cache)
            result_map.update(new_entries)

    return result_map


def _build_person_plot(person_summary, detail=None):
    det = detail or {}
    gender = det.get("gender") or person_summary.get("gender") or 0
    dept_raw = det.get("known_for_department") or person_summary.get("known_for_department") or ""
    dept_cs = _translate_person_department(dept_raw, gender)

    birth_date = _format_czech_date(det.get("birthday"))
    birth_place = str(det.get("place_of_birth") or "").strip()
    birth_str = ""
    if birth_date and birth_place:
        birth_str = f"Narození: {birth_date} ({birth_place})"
    elif birth_date:
        birth_str = f"Narození: {birth_date}"
    elif birth_place:
        birth_str = f"Původ: {birth_place}"

    header_parts = [part for part in (dept_cs, birth_str) if part]
    lines = []
    if header_parts:
        lines.append(" • ".join(header_parts))

    bio = _truncate_bio_sentence(det.get("biography"), max_chars=500)
    top_block = "\n".join(lines)
    if top_block and bio:
        return f"{top_block}\n\n{bio}"
    return top_block or bio


def get_person_profile_and_credits(person_id):
    person = fetch_tmdb(f"/person/{person_id}", {"language": "cs-CZ", "append_to_response": "combined_credits"}, use_list_cache=False) or {}
    bio_text = str(person.get("biography") or "").strip()
    if not bio_text:
        try:
            en_person = fetch_tmdb(f"/person/{person_id}", {"language": "en-US"}, use_list_cache=False) or {}
            bio_text = str(en_person.get("biography") or "").strip()
            for field in ("birthday", "place_of_birth", "known_for_department", "profile_path", "gender"):
                if not person.get(field) and en_person.get(field):
                    person[field] = en_person.get(field)
        except Exception:
            pass

    credits = person.get("combined_credits") or {}
    person_gender = person.get("gender") or 0
    raw_cast = list(credits.get("cast") or [])
    raw_crew = list(credits.get("crew") or [])

    def _credit_role_line(raw_entry, is_cast):
        if is_cast:
            char_name = str(raw_entry.get("character") or "").strip()
            return f"Role: {char_name}" if char_name else ""
        job_raw = str(raw_entry.get("job") or raw_entry.get("department") or "").strip()
        job_cs = _translate_person_department(job_raw, person_gender)
        return f"Pozice: {job_cs}" if job_cs else ""

    def _build_credit_bucket(filter_type=None):
        bucket = {}
        for raw, is_cast in [(r, True) for r in raw_cast] + [(r, False) for r in raw_crew]:
            mtype = raw.get("media_type")
            if mtype not in ("movie", "tv") or not raw.get("poster_path"):
                continue
            if filter_type and mtype != filter_type:
                continue
            key = f"{mtype}:{raw['id']}"
            role_txt = _credit_role_line(raw, is_cast)
            if key not in bucket:
                norm = normalize_tmdb_item(raw, forced_type=mtype)
                norm["_popularity"] = float(raw.get("popularity") or 0.0)
                norm["role_line"] = role_txt
                bucket[key] = norm
            else:
                existing = bucket[key]
                existing["_popularity"] = max(existing["_popularity"], float(raw.get("popularity") or 0.0))
                if role_txt and not existing.get("role_line"):
                    existing["role_line"] = role_txt
        items_out = list(bucket.values())
        items_out.sort(key=lambda x: (float(x.get("_popularity") or 0.0), float(x.get("rating") or 0.0)), reverse=True)
        for it in items_out:
            it.pop("_popularity", None)
        return items_out

    known_items = _build_credit_bucket(filter_type=None)[:40]
    movie_items = _build_credit_bucket(filter_type="movie")[:60]
    tv_items = _build_credit_bucket(filter_type="tv")[:60]

    profile_path = person.get("profile_path") or ""
    best_fanart = ""
    for raw in sorted(raw_cast + raw_crew, key=lambda x: float(x.get("popularity") or 0), reverse=True):
        if raw.get("backdrop_path"):
            best_fanart = f"{TMDB_IMG_LANDSCAPE}{raw['backdrop_path']}"
            break

    return {
        "id": int(person.get("id") or person_id),
        "name": str(person.get("name") or ""),
        "department": _translate_person_department(person.get("known_for_department"), person_gender),
        "birthday": _format_czech_date(person.get("birthday")),
        "place_of_birth": str(person.get("place_of_birth") or ""),
        "biography": bio_text,
        "profile": f"{TMDB_IMG_PERSON}{profile_path}" if profile_path else "",
        "fanart": best_fanart,
        "known": known_items,
        "movies": movie_items,
        "tv": tv_items,
    }


# =============================================================================
# ČSFD TV Tipy Dne – Matching & Live Broadcast Classification
# =============================================================================

def _parse_hhmm_minutes(hhmm):
    m = CSFD_HHMM_RE.match(str(hhmm or ""))
    if not m:
        return 9999
    return int(m.group(1)) * 60 + int(m.group(2))


def match_csfd_tips_parallel(tips, now=None):
    if not tips:
        return []

    has_tmdb = bool(get_setting("tmdb_api_key", "").strip())
    cur_settings = _REQUEST_SETTINGS.get()

    def _match_tmdb_one(idx, tip):
        tok = set_request_settings(cur_settings)
        try:
            fallback_item = {
                "id": 0,
                "media_type": "movie",
                "imdb_id": "",
                "title": tip.get("title") or "",
                "original_title": tip.get("title") or "",
                "alt_titles": [],
                "overview": "",
                "year": tip.get("year") or "",
                "release_date": "",
                "poster": "",
                "fanart": "",
                "landscape": "",
                "clearlogo": "",
                "duration": 0,
                "genres": [],
                "tagline": "",
                "rating": 0.0,
                "lang_tags": [],
            }
            if not has_tmdb:
                return idx, fallback_item

            params = {"language": "cs-CZ", "query": tip.get("title", ""), "include_adult": "false", "page": "1"}
            if tip.get("year"):
                params["year"] = tip["year"]
            data = fetch_tmdb("/search/movie", params)
            raw_results = data.get("results") or []
            results = [r for r in raw_results if r.get("poster_path")] or raw_results
            if not results and tip.get("year"):
                data = fetch_tmdb("/search/movie", {"language": "cs-CZ", "query": tip.get("title", ""), "include_adult": "false", "page": "1"})
                raw_results = data.get("results") or []
                results = [r for r in raw_results if r.get("poster_path")] or raw_results
            if not results:
                return idx, fallback_item

            item = normalize_tmdb_item(results[0], forced_type="movie")
            try:
                detail = get_tmdb_detail_cached("movie", item["id"])
                item["imdb_id"] = item.get("imdb_id") or detail.get("imdb_id") or ""
                item["duration"] = int(detail.get("duration") or 0)
                item["clearlogo"] = detail.get("clearlogo") or ""
                item["genres"] = detail.get("genres") or []
                item["tagline"] = detail.get("tagline") or ""
                item["alt_titles"] = detail.get("alt_titles") or []
                if detail.get("landscape"):
                    item["landscape"] = detail["landscape"]
                if not item.get("release_date") and detail.get("release_date"):
                    item["release_date"] = detail["release_date"]
                if not item.get("overview") and detail.get("overview"):
                    item["overview"] = detail["overview"]
                if not item.get("rating") and detail.get("rating"):
                    item["rating"] = detail["rating"]
            except Exception as exc:
                log(f"ČSFD TMDB detail chyba ({tip.get('title')}): {exc}")
            return idx, item
        finally:
            reset_request_settings(tok)

    matched_items = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        future_map = {pool.submit(_match_tmdb_one, i, tip): (i, tip) for i, tip in enumerate(tips)}
        for fut, (idx, tip) in future_map.items():
            try:
                res_idx, item = fut.result(timeout=12)
                matched_items[res_idx] = item
            except Exception as exc:
                log(f"ČSFD TMDB párování selhalo pro '{tip.get('title', '')}': {exc}")
                matched_items[idx] = {
                    "id": 0,
                    "media_type": "movie",
                    "imdb_id": "",
                    "title": tip.get("title") or "",
                    "original_title": tip.get("title") or "",
                    "alt_titles": [],
                    "overview": "",
                    "year": tip.get("year") or "",
                    "release_date": "",
                    "poster": "",
                    "fanart": "",
                    "landscape": "",
                    "clearlogo": "",
                    "duration": 0,
                    "genres": [],
                    "tagline": "",
                    "rating": 0.0,
                    "lang_tags": [],
                }

    tmdb_valid = [it for it in matched_items.values() if int(it.get("id") or 0) > 0]
    if tmdb_valid:
        try:
            enrich_webshare_languages_parallel(tmdb_valid)
        except Exception as exc:
            log(f"ČSFD Webshare jazykové štítky přeskočeny: {exc}")

    combined = []
    for i, tip in enumerate(tips):
        item = dict(matched_items[i])
        prog = csfd_tv.classify_broadcast_status(tip, now=now)
        item["csfd_station"] = tip.get("station") or "TV"
        item["csfd_station_logo"] = tip.get("station_logo_url") or ""
        item["csfd_start"] = tip.get("start") or ""
        item["csfd_end"] = tip.get("end") or ""
        item["csfd_status"] = prog.get("status", "upcoming")
        item["csfd_pct"] = int(prog.get("pct") or 0)
        item["csfd_elapsed"] = int(prog.get("elapsed") or 0)
        item["csfd_remaining"] = int(prog.get("remaining") or 0)
        item["_bucket"] = int(prog.get("bucket", 1))
        item["_start_min"] = int(prog.get("start_sort_min", _parse_hhmm_minutes(tip.get("start"))))
        item["_orig_idx"] = i
        combined.append(item)

    combined.sort(key=lambda e: (e["_bucket"], e["_start_min"], e["_orig_idx"]))
    for entry in combined:
        entry.pop("_bucket", None)
        entry.pop("_start_min", None)
        entry.pop("_orig_idx", None)
    return combined


# =============================================================================
# Trakt.tv Stateless OAuth, Watchlist & Scrobbling
# =============================================================================

def _get_trakt_client_id():
    return get_setting("trakt_client_id", "").strip() or TRAKT_DEFAULT_CLIENT_ID


def _trakt_request(path, payload=None, access_token="", client_id=""):
    cid = client_id or _get_trakt_client_id()
    if not cid:
        raise RuntimeError("Zadejte Trakt Client ID v nastavení.")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "trakt-api-version": "2",
        "trakt-api-key": cid,
    }
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"

    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    raw_bytes = _pooled_http_request(
        f"{TRAKT_API_BASE}{path}",
        method="POST" if payload is not None else "GET",
        data=data_bytes,
        headers=headers,
        timeout=HTTP_TIMEOUT,
    )
    raw = raw_bytes.decode("utf-8", errors="replace")
    return json.loads(raw) if raw else {}


def ensure_trakt_access_token_from_session(trakt_session):
    if not isinstance(trakt_session, dict) or not trakt_session.get("access_token"):
        return None, trakt_session
    sess = dict(trakt_session)
    token = sess["access_token"]
    expires_at = float(sess.get("expires_at") or 0)
    if expires_at and time.time() < expires_at - 300:
        return token, sess

    refresh_tok = sess.get("refresh_token")
    cid = _get_trakt_client_id()
    if not refresh_tok or not cid:
        return token, sess

    try:
        refreshed = _trakt_request(
            "/oauth/token",
            {
                "refresh_token": refresh_tok,
                "client_id": cid,
                "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
                "grant_type": "refresh_token",
            },
            client_id=cid,
        )
        if refreshed.get("access_token"):
            sess["access_token"] = refreshed["access_token"]
            sess["refresh_token"] = refreshed.get("refresh_token", refresh_tok)
            sess["expires_at"] = time.time() + int(refreshed.get("expires_in") or 7776000)
            return sess["access_token"], sess
    except Exception as exc:
        log(f"Trakt token refresh failed: {exc}")
    return token, sess


def trakt_device_code(client_id=""):
    cid = client_id or _get_trakt_client_id()
    return _trakt_request("/oauth/device/code", {"client_id": cid}, client_id=cid)


def trakt_device_token(device_code, client_id=""):
    cid = client_id or _get_trakt_client_id()
    try:
        resp = _trakt_request(
            "/oauth/device/token",
            {
                "code": device_code,
                "client_id": cid,
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            },
            client_id=cid,
        )
    except urllib.error.HTTPError as herr:
        if herr.code in (400, 409):
            return {"authorized": False, "pending": True}
        raise

    if not resp.get("access_token"):
        return {"authorized": False, "pending": True}

    sess = {
        "access_token": resp["access_token"],
        "refresh_token": resp.get("refresh_token", ""),
        "expires_at": time.time() + int(resp.get("expires_in") or 7776000),
    }
    try:
        me = _trakt_request("/users/settings", access_token=sess["access_token"], client_id=cid)
        uname = (me.get("user") or {}).get("username") or "Přihlášeno"
    except Exception:
        uname = "Přihlášeno"
    sess["username"] = uname
    return {"authorized": True, "session": sess}


def trakt_scrobble(action, ctx, progress_pct=0.0, trakt_session=None):
    if action not in ("start", "pause", "stop"):
        return {"ok": False, "session": trakt_session}
    if not get_bool_setting("trakt_scrobble", True):
        return {"ok": False, "session": trakt_session}
    token, updated_sess = ensure_trakt_access_token_from_session(trakt_session)
    if not token or not ctx or not ctx.get("tmdb_id"):
        return {"ok": False, "session": updated_sess}

    tmdb_int = int(ctx["tmdb_id"])
    progress = round(max(0.0, min(100.0, float(progress_pct or 0.0))), 2)
    if ctx.get("media_type") == "tv" and ctx.get("season") is not None and ctx.get("episode") is not None:
        show_ids = {"tmdb": tmdb_int}
        if ctx.get("imdb_id"):
            show_ids["imdb"] = str(ctx["imdb_id"])
        body = {
            "show": {"ids": show_ids},
            "episode": {"season": int(ctx["season"]), "number": int(ctx["episode"])},
            "progress": progress,
        }
    else:
        movie_ids = {"tmdb": tmdb_int}
        if ctx.get("imdb_id"):
            movie_ids["imdb"] = str(ctx["imdb_id"])
        body = {"movie": {"ids": movie_ids}, "progress": progress}

    _trakt_request(f"/scrobble/{action}", payload=body, access_token=token)
    return {"ok": True, "session": updated_sess}


def get_trakt_playback_progress(ctx, trakt_session=None):
    if not get_bool_setting("trakt_scrobble", True):
        return None, trakt_session
    token, updated_sess = ensure_trakt_access_token_from_session(trakt_session)
    if not token or not ctx:
        return None, updated_sess

    mtype = ctx.get("media_type", "movie")
    tmdb_str = str(ctx.get("tmdb_id") or "").strip()
    imdb_str = str(ctx.get("imdb_id") or "").strip()
    if not tmdb_str and not imdb_str:
        return None, updated_sess

    try:
        if mtype == "tv" and ctx.get("season") is not None and ctx.get("episode") is not None:
            target_s = int(ctx["season"])
            target_e = int(ctx["episode"])
            entries = _trakt_request("/sync/playback/episodes", access_token=token)
            if isinstance(entries, list):
                for entry in entries:
                    show_ids = (entry.get("show") or {}).get("ids") or {}
                    ep_obj = entry.get("episode") or {}
                    same_tmdb = tmdb_str and str(show_ids.get("tmdb") or "") == tmdb_str
                    same_imdb = imdb_str and str(show_ids.get("imdb") or "") == imdb_str
                    if (same_tmdb or same_imdb) and int(ep_obj.get("season") or -1) == target_s and int(ep_obj.get("number") or -1) == target_e:
                        pct = float(entry.get("progress") or 0)
                        if 3.0 <= pct <= 85.0:
                            return pct, updated_sess
        else:
            entries = _trakt_request("/sync/playback/movies", access_token=token)
            if isinstance(entries, list):
                for entry in entries:
                    mov_ids = (entry.get("movie") or {}).get("ids") or {}
                    same_tmdb = tmdb_str and str(mov_ids.get("tmdb") or "") == tmdb_str
                    same_imdb = imdb_str and str(mov_ids.get("imdb") or "") == imdb_str
                    if same_tmdb or same_imdb:
                        pct = float(entry.get("progress") or 0)
                        if 3.0 <= pct <= 85.0:
                            return pct, updated_sess
    except Exception as exc:
        log(f"Trakt playback progress error: {exc}")
    return None, updated_sess


def _trakt_watchlist_payload_for_entries(entries):
    movies, shows = [], []
    for entry in entries:
        mtype = entry.get("media_type", "movie")
        tmdb_id = entry.get("id")
        if not tmdb_id:
            continue
        ids = {"tmdb": int(tmdb_id)}
        if entry.get("imdb_id"):
            ids["imdb"] = str(entry["imdb_id"])
        if mtype == "tv":
            shows.append({"ids": ids})
        else:
            movies.append({"ids": ids})
    body = {}
    if movies:
        body["movies"] = movies
    if shows:
        body["shows"] = shows
    return body


def trakt_watchlist_toggle(entry, add=True, trakt_session=None):
    token, updated_sess = ensure_trakt_access_token_from_session(trakt_session)
    if not token or not entry or not entry.get("id"):
        return {"ok": False, "session": updated_sess}
    payload = _trakt_watchlist_payload_for_entries([entry])
    if not payload:
        return {"ok": False, "session": updated_sess}
    endpoint = "/sync/watchlist" if add else "/sync/watchlist/remove"
    _trakt_request(endpoint, payload=payload, access_token=token)
    return {"ok": True, "session": updated_sess}


def trakt_sync_all(trakt_session, local_watchlist=None):
    token, updated_sess = ensure_trakt_access_token_from_session(trakt_session)
    if not token:
        raise RuntimeError("Účet Trakt.tv není připojen.")

    cur_settings = _REQUEST_SETTINGS.get()

    def _call(path):
        tok = set_request_settings(cur_settings)
        try:
            return _trakt_request(path, access_token=token)
        finally:
            reset_request_settings(tok)

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        f_mov = pool.submit(_call, "/sync/watched/movies")
        f_sho = pool.submit(_call, "/sync/watched/shows?extended=full")
        f_wl = pool.submit(_call, "/users/me/watchlist")
        raw_movies = f_mov.result(timeout=10)
        raw_shows = f_sho.result(timeout=10)
        raw_wl = f_wl.result(timeout=10)

    watched_movies = []
    if isinstance(raw_movies, list):
        for entry in raw_movies:
            ids = (entry.get("movie") or {}).get("ids") or {}
            if ids.get("tmdb"):
                watched_movies.append(f"movie:{ids['tmdb']}")

    watched_shows_completed = []
    watched_episodes = []
    if isinstance(raw_shows, list):
        for entry in raw_shows:
            show = entry.get("show") or {}
            ids = show.get("ids") or {}
            s_tmdb = str(ids.get("tmdb") or "")
            aired_eps = int(show.get("aired_episodes") or 0)
            watched_count = 0
            for s_obj in (entry.get("seasons") or []):
                s_num = s_obj.get("number")
                if s_num is None:
                    continue
                s_int = int(s_num)
                for e_obj in (s_obj.get("episodes") or []):
                    e_num = e_obj.get("number")
                    if e_num is None:
                        continue
                    e_int = int(e_num)
                    if s_int > 0:
                        watched_count += 1
                    if s_tmdb:
                        watched_episodes.append(f"{s_tmdb}:{s_int}:{e_int}")
            if s_tmdb and aired_eps > 0 and watched_count >= aired_eps:
                watched_shows_completed.append(f"tv:{s_tmdb}")

    remote_wl_entries = []
    remote_keys = set()
    if isinstance(raw_wl, list):
        for entry in raw_wl:
            etype = entry.get("type")
            obj = entry.get("movie") if etype == "movie" else entry.get("show")
            if not obj:
                continue
            ids = obj.get("ids") or {}
            tmdb_id = ids.get("tmdb")
            if not tmdb_id:
                continue
            mtype = "movie" if etype == "movie" else "tv"
            key = f"{mtype}:{int(tmdb_id)}"
            if key in remote_keys:
                continue
            remote_keys.add(key)
            remote_wl_entries.append({
                "id": int(tmdb_id),
                "media_type": mtype,
                "imdb_id": str(ids.get("imdb") or ""),
                "title": str(obj.get("title") or ""),
                "year": str(obj.get("year") or ""),
            })

    local_list = list(local_watchlist or [])
    local_keys = {f"{it.get('media_type')}:{it.get('id')}" for it in local_list if it.get("id")}
    to_upload = [it for it in local_list if it.get("id") and f"{it.get('media_type')}:{it.get('id')}" not in remote_keys]
    if to_upload:
        up_payload = _trakt_watchlist_payload_for_entries(to_upload)
        if up_payload:
            _trakt_request("/sync/watchlist", payload=up_payload, access_token=token)

    has_tmdb = bool(get_setting("tmdb_api_key", "").strip())
    missing_remote = [r for r in remote_wl_entries if f"{r['media_type']}:{r['id']}" not in local_keys]
    pulled_items = []
    if missing_remote:
        def _resolve_wl(idx, rinfo):
            tok = set_request_settings(cur_settings)
            try:
                if has_tmdb:
                    try:
                        data = fetch_tmdb(f"/{rinfo['media_type']}/{rinfo['id']}", {"language": "cs-CZ"})
                        norm = normalize_tmdb_item(data, forced_type=rinfo["media_type"])
                        if rinfo.get("imdb_id"):
                            norm["imdb_id"] = rinfo["imdb_id"]
                        return idx, norm
                    except Exception:
                        pass
                return idx, {
                    "id": rinfo["id"],
                    "media_type": rinfo["media_type"],
                    "imdb_id": rinfo.get("imdb_id", ""),
                    "title": rinfo.get("title", ""),
                    "original_title": rinfo.get("title", ""),
                    "overview": "",
                    "year": rinfo.get("year", ""),
                    "poster": "",
                    "fanart": "",
                    "landscape": "",
                    "rating": 0.0,
                }
            finally:
                reset_request_settings(tok)

        resolved = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(missing_remote))) as pool:
            futs = [pool.submit(_resolve_wl, i, r) for i, r in enumerate(missing_remote)]
            for fut in concurrent.futures.as_completed(futs):
                try:
                    idx, norm = fut.result(timeout=10)
                    resolved[idx] = norm
                except Exception:
                    pass
        pulled_items = [resolved[i] for i in sorted(resolved.keys())]

    return {
        "session": updated_sess,
        "watched_keys": list(set(watched_movies + watched_shows_completed)),
        "watched_episodes": watched_episodes,
        "pulled_watchlist": pulled_items,
    }


def trakt_recommendations(trakt_session):
    token, updated_sess = ensure_trakt_access_token_from_session(trakt_session)
    if not token:
        return [], updated_sess

    entries = []
    try:
        mov_recs = _trakt_request("/recommendations/movies?limit=20&ignore_collected=true", access_token=token)
        if isinstance(mov_recs, list):
            for obj in mov_recs:
                tmdb_id = (obj.get("ids") or {}).get("tmdb")
                if tmdb_id:
                    entries.append(("movie", tmdb_id, (obj.get("ids") or {}).get("imdb", "")))
    except Exception as exc:
        log(f"Trakt movie recommendations error: {exc}")

    try:
        tv_recs = _trakt_request("/recommendations/shows?limit=20&ignore_collected=true", access_token=token)
        if isinstance(tv_recs, list):
            for obj in tv_recs:
                tmdb_id = (obj.get("ids") or {}).get("tmdb")
                if tmdb_id:
                    entries.append(("tv", tmdb_id, (obj.get("ids") or {}).get("imdb", "")))
    except Exception as exc:
        log(f"Trakt TV recommendations error: {exc}")

    if not entries:
        return [], updated_sess

    cur_settings = _REQUEST_SETTINGS.get()

    def _resolve_rec(idx, spec):
        tok = set_request_settings(cur_settings)
        try:
            mtype, tmdb_id, imdb_id = spec
            data = fetch_tmdb(f"/{mtype}/{tmdb_id}", {"language": "cs-CZ"})
            item = normalize_tmdb_item(data, forced_type=mtype)
            if imdb_id:
                item["imdb_id"] = str(imdb_id)
            return idx, item
        finally:
            reset_request_settings(tok)

    resolved = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
        futs = [pool.submit(_resolve_rec, i, s) for i, s in enumerate(entries[:20])]
        for fut in concurrent.futures.as_completed(futs):
            try:
                i, it = fut.result()
                if it:
                    resolved[i] = it
            except Exception as exc:
                log(f"Trakt recommendation resolve error: {exc}")

    return [resolved[i] for i in sorted(resolved.keys())], updated_sess


# =============================================================================
# MDBList Public Lists & Custom Rankings
# =============================================================================

def normalize_mdblist_url(raw_url):
    url = str(raw_url or "").strip()
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    if "mdblist.com" in parsed.netloc.lower() and "/lists/" in parsed.path:
        clean_path = parsed.path.rstrip("/")
        if not clean_path.endswith("/json") and not clean_path.endswith(".json"):
            clean_path = f"{clean_path}/json"
            return urllib.parse.urlunparse(parsed._replace(path=clean_path))
    return url


def parse_mdblist_payload(data):
    raw_entries = []
    if isinstance(data, list):
        raw_entries = data
    elif isinstance(data, dict):
        if isinstance(data.get("items"), list):
            raw_entries = data["items"]
        else:
            for key, forced_mtype in (("movies", "movie"), ("shows", "tv")):
                for entry in (data.get(key) or []):
                    if isinstance(entry, dict):
                        copy_e = dict(entry)
                        copy_e.setdefault("mediatype", forced_mtype)
                        raw_entries.append(copy_e)

    parsed = []
    seen = set()
    for e in raw_entries:
        if not isinstance(e, dict):
            continue
        ids = e.get("ids") if isinstance(e.get("ids"), dict) else {}
        tmdb_id = e.get("tmdb_id") or e.get("tmdbid") or ids.get("tmdb") or e.get("id")
        imdb_id = str(e.get("imdb_id") or e.get("imdbid") or ids.get("imdb") or "").strip()
        raw_mtype = str(e.get("mediatype") or e.get("type") or e.get("media_type") or "movie").lower()
        mtype = "tv" if raw_mtype in ("show", "shows", "tv", "series") else "movie"

        tmdb_str = str(tmdb_id or "").strip()
        if tmdb_str.isdigit() and (e.get("tmdb_id") or e.get("tmdbid") or ids.get("tmdb")):
            tmdb_val = int(tmdb_str)
        elif imdb_id.startswith("tt"):
            tmdb_val = None
        elif tmdb_str.isdigit():
            tmdb_val = int(tmdb_str)
        else:
            continue

        dedup = (mtype, tmdb_val or imdb_id)
        if dedup in seen:
            continue
        seen.add(dedup)
        parsed.append({
            "media_type": mtype,
            "tmdb_id": tmdb_val,
            "imdb_id": imdb_id,
            "title": str(e.get("title") or e.get("name") or ""),
        })
    return parsed


def _fetch_json_url(url, extra_headers=None):
    headers = {"Accept": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    raw_bytes = _pooled_http_request(url, method="GET", headers=headers, timeout=HTTP_TIMEOUT)
    raw = raw_bytes.decode("utf-8", errors="replace")
    return json.loads(raw) if raw else []


def fetch_mdblist_items(list_url="", list_id=""):
    api_key = get_setting("mdblist_api_key", "").strip()
    target_url = normalize_mdblist_url(list_url)

    if list_id and not target_url:
        target_url = f"{MDBLIST_API_BASE}/lists/{list_id}/items"
        if api_key:
            target_url = f"{target_url}?{urllib.parse.urlencode({'apikey': api_key})}"
    elif target_url and api_key and "api.mdblist.com" in target_url and "apikey=" not in target_url:
        sep = "&" if "?" in target_url else "?"
        target_url = f"{target_url}{sep}{urllib.parse.urlencode({'apikey': api_key})}"

    if not target_url:
        raise RuntimeError("Není zadána URL ani ID seznamu MDBList.")

    payload = _fetch_json_url(target_url)
    return parse_mdblist_payload(payload)


def resolve_mdblist_entries_parallel(entries):
    cur_settings = _REQUEST_SETTINGS.get()

    def _resolve_one(idx, entry):
        tok = set_request_settings(cur_settings)
        try:
            mtype = entry["media_type"]
            tmdb_id = entry.get("tmdb_id")
            imdb_id = entry.get("imdb_id") or ""
            if tmdb_id:
                data = fetch_tmdb(f"/{mtype}/{tmdb_id}", {"language": "cs-CZ"})
                item = normalize_tmdb_item(data, forced_type=mtype)
                if imdb_id:
                    item["imdb_id"] = imdb_id
                return idx, item
            if imdb_id.startswith("tt"):
                found = fetch_tmdb(f"/find/{imdb_id}", {"external_source": "imdb_id", "language": "cs-CZ"})
                pool = (
                    (found.get("tv_results") or []) + (found.get("movie_results") or [])
                    if mtype == "tv"
                    else (found.get("movie_results") or []) + (found.get("tv_results") or [])
                )
                if pool:
                    detected_type = "tv" if pool[0] in (found.get("tv_results") or []) else "movie"
                    item = normalize_tmdb_item(pool[0], forced_type=detected_type)
                    item["imdb_id"] = imdb_id
                    return idx, item
            return idx, None
        finally:
            reset_request_settings(tok)

    resolved = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
        futs = [pool.submit(_resolve_one, i, e) for i, e in enumerate(entries)]
        for fut in concurrent.futures.as_completed(futs):
            try:
                i, it = fut.result()
                if it:
                    resolved[i] = it
            except Exception as exc:
                log(f"MDBList TMDB resolve error: {exc}")
    return [resolved[i] for i in sorted(resolved.keys())]


# =============================================================================
# Catalog Feeds & Streaming Providers
# =============================================================================

def collect_dubbed_releases(media_type, disp_page=1, start_tmdb_page=1, christmas=False):
    if not has_webshare_creds():
        raise RuntimeError("Pro filtrování dabovaných novinek zadejte přihlašovací údaje Webshare.cz v nastavení.")

    date_field = "primary_release_date" if media_type == "movie" else "first_air_date"
    today_str = datetime.now().strftime("%Y-%m-%d")
    nine_months_ago = (datetime.now() - timedelta(days=275)).strftime("%Y-%m-%d")

    collected = []
    seen_ids = set()
    cur_tmdb_page = max(1, int(start_tmdb_page))
    total_pages = cur_tmdb_page
    max_pages_to_scan = 6

    for _ in range(max_pages_to_scan):
        params = {
            "language": "cs-CZ",
            "sort_by": "popularity.desc",
            f"{date_field}.gte": nine_months_ago,
            f"{date_field}.lte": today_str,
            "page": str(cur_tmdb_page),
        }
        if christmas:
            params["with_keywords"] = CHRISTMAS_KEYWORDS

        data = fetch_tmdb(f"/discover/{media_type}", params)
        total_pages = int(data.get("total_pages") or 1)
        batch = [
            normalize_tmdb_item(r, forced_type=media_type)
            for r in (data.get("results") or [])
            if r.get("poster_path") and r["id"] not in seen_ids
        ]
        if batch:
            enrich_webshare_languages_parallel(batch)
            for it in batch:
                seen_ids.add(it["id"])
                tags = it.get("lang_tags") or []
                if it.get("has_cz_dub") or "CZ" in tags:
                    collected.append(it)

        if len(collected) >= MIN_DUBBED_PAGE_ITEMS or cur_tmdb_page >= total_pages:
            break
        cur_tmdb_page += 1

    next_tmdb_page = cur_tmdb_page + 1
    return {
        "items": collected,
        "page": disp_page,
        "next_tmdb_page": next_tmdb_page if next_tmdb_page <= total_pages else None,
        "has_next": next_tmdb_page <= total_pages,
    }


def fetch_tmdb_feed(
    media_type="movie",
    feed="popular",
    page=1,
    tmdb_page=1,
    genre_id="",
    country="",
    letter="",
    year="",
    decade="",
    keyword_id="",
    christmas=False,
):
    date_field = "primary_release_date" if media_type == "movie" else "first_air_date"
    today_str = datetime.now().strftime("%Y-%m-%d")

    if feed == "new_dubbed":
        return collect_dubbed_releases(media_type, disp_page=page, start_tmdb_page=tmdb_page, christmas=christmas)

    xmas_kw = CHRISTMAS_KEYWORDS if christmas else ""

    if feed == "tips_today":
        if christmas:
            data = fetch_tmdb(f"/discover/{media_type}", {"language": "cs-CZ", "with_keywords": xmas_kw, "sort_by": "popularity.desc", "page": str(page)})
        else:
            data = fetch_tmdb(f"/trending/{media_type}/day", {"language": "cs-CZ", "page": str(page)})
    elif feed in ("new_releases", "on_the_air"):
        if christmas:
            one_year_ago = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
            data = fetch_tmdb(
                f"/discover/{media_type}",
                {
                    "language": "cs-CZ",
                    "with_keywords": xmas_kw,
                    f"{date_field}.gte": one_year_ago,
                    f"{date_field}.lte": today_str,
                    "sort_by": "popularity.desc",
                    "page": str(page),
                },
            )
        else:
            ep = "/movie/now_playing" if (media_type == "movie" and feed == "new_releases") else "/tv/on_the_air"
            params = {"language": "cs-CZ", "page": str(page)}
            if feed == "new_releases":
                params["region"] = "CZ"
            data = fetch_tmdb(ep, params)
    elif feed == "popular":
        if christmas:
            data = fetch_tmdb(f"/discover/{media_type}", {"language": "cs-CZ", "with_keywords": xmas_kw, "sort_by": "popularity.desc", "page": str(page)})
        else:
            data = fetch_tmdb(f"/{media_type}/popular", {"language": "cs-CZ", "page": str(page)})
    elif feed == "trending":
        if christmas:
            data = fetch_tmdb(f"/discover/{media_type}", {"language": "cs-CZ", "with_keywords": xmas_kw, "sort_by": "popularity.desc", "page": str(page)})
        else:
            data = fetch_tmdb(f"/trending/{media_type}/week", {"language": "cs-CZ", "page": str(page)})
    elif feed == "kids":
        params = {"language": "cs-CZ", "with_genres": "10751|16", "sort_by": "popularity.desc", "page": str(page)}
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)
    elif feed == "cz_sk":
        params = {"language": "cs-CZ", "with_origin_country": "CZ|SK", "sort_by": "popularity.desc", "page": str(page)}
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)
    elif feed == "top_rated":
        params = {"language": "cs-CZ", "sort_by": "vote_average.desc", "vote_count.gte": "50" if christmas else "500", "page": str(page)}
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)
    elif feed == "year":
        params = {"language": "cs-CZ", "sort_by": "popularity.desc", "page": str(page)}
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        if decade == "1970s":
            params[f"{date_field}.gte"] = "1970-01-01"
            params[f"{date_field}.lte"] = "1979-12-31"
        elif decade == "1960s":
            params[f"{date_field}.gte"] = "1960-01-01"
            params[f"{date_field}.lte"] = "1969-12-31"
        else:
            y_key = "primary_release_year" if media_type == "movie" else "first_air_date_year"
            params[y_key] = str(year)
        data = fetch_tmdb(f"/discover/{media_type}", params)
    elif feed == "keyword":
        data = fetch_tmdb(
            f"/discover/{media_type}",
            {"language": "cs-CZ", "with_keywords": str(keyword_id), "sort_by": "popularity.desc", "page": str(page)},
        )
    elif feed == "genre":
        two_years_ago = (datetime.now() - timedelta(days=730)).strftime("%Y-%m-%d")
        params = {
            "language": "cs-CZ",
            "with_genres": str(genre_id),
            f"{date_field}.gte": two_years_ago,
            f"{date_field}.lte": today_str,
            "sort_by": "popularity.desc",
            "page": str(page),
        }
        if xmas_kw:
            params.pop(f"{date_field}.gte", None)
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)
    elif feed == "country":
        params = {"language": "cs-CZ", "with_origin_country": str(country), "sort_by": "popularity.desc", "page": str(page)}
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)
    elif feed == "letter":
        target_l = strip_diacritics(letter).lower()
        data = fetch_tmdb(f"/search/{media_type}", {"language": "cs-CZ", "query": letter, "include_adult": "false", "page": str(page)})
        raw_results = []
        for r in data.get("results", []):
            if not r.get("poster_path"):
                continue
            t1 = strip_diacritics(str(r.get("title") or r.get("name") or "")).lower()
            t2 = strip_diacritics(str(r.get("original_title") or r.get("original_name") or "")).lower()
            if target_l == "0-9":
                if (t1 and t1[0].isdigit()) or (t2 and t2[0].isdigit()):
                    raw_results.append(r)
            elif t1.startswith(target_l) or t2.startswith(target_l):
                raw_results.append(r)
        data["results"] = raw_results or [r for r in data.get("results", []) if r.get("poster_path")]
    else:
        data = fetch_tmdb(f"/{media_type}/popular", {"language": "cs-CZ", "page": str(page)})

    items = [normalize_tmdb_item(raw, forced_type=media_type) for raw in data.get("results", []) if raw.get("poster_path")]
    total_pages = int(data.get("total_pages") or 1)
    return {
        "items": items,
        "page": page,
        "total_pages": total_pages,
        "has_next": page < total_pages,
    }


def fetch_provider_page(svc, media_type, page):
    provider_id = svc["movie_provider"] if media_type == "movie" else svc["tv_provider"]
    data = fetch_tmdb(
        f"/discover/{media_type}",
        {"language": "cs-CZ", "with_watch_providers": provider_id, "watch_region": "CZ", "sort_by": "popularity.desc", "page": str(page)},
    )
    results = [r for r in (data.get("results") or []) if r.get("poster_path")]
    total_pages = int(data.get("total_pages") or 1)

    if len(results) < 5:
        seen_ids = {r["id"] for r in results}
        us_data = fetch_tmdb(
            f"/discover/{media_type}",
            {"language": "cs-CZ", "with_watch_providers": provider_id, "watch_region": "US", "sort_by": "popularity.desc", "page": str(page)},
        )
        for r in (us_data.get("results") or []):
            if r.get("poster_path") and r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                results.append(r)
        total_pages = max(total_pages, int(us_data.get("total_pages") or 1))

        if media_type == "tv" and len(results) < 5 and svc.get("network"):
            net_data = fetch_tmdb(
                "/discover/tv",
                {"language": "cs-CZ", "with_networks": svc["network"], "sort_by": "popularity.desc", "page": str(page)},
            )
            for r in (net_data.get("results") or []):
                if r.get("poster_path") and r["id"] not in seen_ids:
                    seen_ids.add(r["id"])
                    results.append(r)
            total_pages = max(total_pages, int(net_data.get("total_pages") or 1))

    return results, total_pages
