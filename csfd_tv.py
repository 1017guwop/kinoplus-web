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

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/125.0.0.0 Safari/537.36"
)

LAST_FETCH_INFO = {"title": "", "bytes": 0}


def get_last_fetch_info():
    return dict(LAST_FETCH_INFO)


def _strip_html(raw_html):
    text = re.sub(r"<[^>]+>", " ", raw_html or "")
    text = html_lib.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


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
    m = re.search(r"<title[^>]*>(.*?)</title>", html_text or "", re.IGNORECASE | re.DOTALL)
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

    m = re.search(
        r'<script[^>]+id=["\']anubis_challenge["\'][^>]*>(.*?)</script>',
        html_text,
        re.IGNORECASE | re.DOTALL,
    )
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
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html_text, flags=re.IGNORECASE | re.DOTALL)
    m_start = re.search(r"TV\s+tipy\s+dne", cleaned, re.IGNORECASE)
    if not m_start:
        return ""
    tail = cleaned[m_start.start():]
    m_footer = re.search(r"(?:<footer\b|Mobiln[íi]\s+aplikace)", tail, re.IGNORECASE)
    if m_footer:
        return tail[:m_footer.start()]
    return tail


def _extract_station_logo_and_name(chunk_html):
    """Extrahuje logo stanice (tv_station/logos) a její název z alt/title."""
    img_re = re.compile(r'<img[^>]+src=["\']([^"\']*tv_station/logos[^"\']+)["\'][^>]*>', re.IGNORECASE | re.DOTALL)
    m = img_re.search(chunk_html or "")
    if not m:
        # Podpora i případného opačného pořadí nebo data-src
        for im in re.finditer(r"<img\b([^>]+)>", chunk_html or "", re.IGNORECASE | re.DOTALL):
            attrs = im.group(1)
            src_m = re.search(r'(?:src|data-src)\s*=\s*["\']([^"\']*tv_station/logos[^"\']+)["\']', attrs, re.IGNORECASE)
            if src_m:
                logo_url = _normalize_logo_url(src_m.group(1))
                name_m = re.search(r'(?:alt|title)\s*=\s*["\']([^"\']+)["\']', attrs, re.IGNORECASE)
                station_name = _strip_html(name_m.group(1)) if name_m else "TV"
                return station_name or "TV", logo_url
        return "", ""

    full_tag = m.group(0)
    logo_url = _normalize_logo_url(m.group(1))
    name_m = re.search(r'(?:alt|title)\s*=\s*["\']([^"\']+)["\']', full_tag, re.IGNORECASE)
    station_name = _strip_html(name_m.group(1)) if name_m else "TV"
    return station_name or "TV", logo_url


def _parse_hhmm(hhmm):
    m = re.match(r"^([01]?\d|2[0-3]):([0-5]\d)$", str(hhmm or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def _format_hhmm(minutes):
    total = int(minutes) % 1440
    return f"{total // 60:02d}:{total % 60:02d}"


def _extract_start_end_from_text(text):
    time_re = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\s*[-–—]\s*([01]?\d|2[0-3]):([0-5]\d)\b")
    tm_range = time_re.search(text or "")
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

    title_anchor_re = re.compile(
        r'<a[^>]+class=["\'][^"\']*film-title-name[^"\']*["\'][^>]*>([^<]+)</a>',
        re.IGNORECASE | re.DOTALL,
    )
    year_re = re.compile(r"\((\d{4})\)")

    entries = []
    seen = set()

    # Varianta 1: záznamy zabalené v <article>...</article> uvnitř sekce TV tipy dne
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

            tm_title = title_anchor_re.search(block)
            if not tm_title:
                prev_tail = (block + after_block)[-1200:]
                continue

            title = html_lib.unescape(tm_title.group(1)).strip()
            title = re.sub(r"\s+", " ", title)
            if not title:
                prev_tail = after_block[-1200:]
                continue

            after_title_html = block[tm_title.end():]
            ym = year_re.search(after_title_html) or year_re.search(block)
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

    # Varianta 2: plochá struktura bez <article> kolem jednotlivých filmů
    matches = list(title_anchor_re.finditer(section_html))
    for i, m in enumerate(matches):
        title = re.sub(r"\s+", " ", html_lib.unescape(m.group(1))).strip()
        if not title:
            continue

        win_start = matches[i - 1].end() if i > 0 else max(0, m.start() - 1200)
        win_end = matches[i + 1].start() if i + 1 < len(matches) else min(len(section_html), m.end() + 1200)
        before_chunk = section_html[win_start:m.start()]
        after_chunk = section_html[m.end():win_end]

        ym = year_re.search(after_chunk[:250]) or year_re.search(before_chunk[-250:])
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
    Do cache nikdy neukládá prázdný seznam [].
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

    # Vyřešení případné Anubis PoW výzvy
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
    """Spočítá průběh aktuálně běžícího vysílání včetně přechodu přes půlnoc (+1440 min)."""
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
    """Vrátí zvýrazněný prefix pokud pořad právě běží, jinak prázdný řetězec."""
    prog = live_progress(item, now=now)
    if not prog["is_live"]:
        return ""
    station = str(item.get("station") or "TV").strip() or "TV"
    return f"[COLOR red][B][PRÁVĚ BĚŽÍ | {station}][/B][/COLOR] "
