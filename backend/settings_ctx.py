# -*- coding: utf-8 -*-
import contextvars
import hashlib
import http.client
import io
import json
import logging
import os
import queue
import ssl
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import requests
    from requests.adapters import HTTPAdapter
except ImportError:
    requests = None
    HTTPAdapter = None

logger = logging.getLogger("kinoplus")

ADDON_ID = "plugin.video.kinoplus"
ADDON_VERSION = "2.0.0"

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

DEFAULT_DEVICE_UUID = "a7b8c9d0-4e5f-4a1b-9c2d-8e7f6a5b4c3d"
HTTP_TIMEOUT = (2.5, 4.5)
HTTP_CONNECT_TIMEOUT = 2.5
HTTP_READ_TIMEOUT = 4.5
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

PARALLEL_WORKERS = 14
BADGE_PROBE_WORKERS = 6
BADGE_PROBE_BUDGET_SEC = 1.5
BADGE_PROBE_REQ_TIMEOUT = 1.5
MIN_DUBBED_PAGE_ITEMS = 15
CHRISTMAS_KEYWORDS = "207317|1991"

PREHRAJTO_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_REQUEST_SETTINGS = contextvars.ContextVar("kinoplus_settings", default=None)
_CACHE_LOCK = threading.Lock()
_HTTP_SESSION_LOCK = threading.Lock()
_HTTP_SESSION = None
_ORIG_URLLIB_OPEN = urllib.request.urlopen

_MEM_CACHES = {}
_LAST_DISK_HASHES = {}


def log(message):
    logger.info(str(message))


def set_request_settings(settings_dict):
    clean = dict(settings_dict) if isinstance(settings_dict, dict) else {}
    return _REQUEST_SETTINGS.set(clean)


def reset_request_settings(token):
    _REQUEST_SETTINGS.reset(token)


def current_settings_copy():
    cur = _REQUEST_SETTINGS.get()
    return dict(cur) if isinstance(cur, dict) else {}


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


def has_webshare_creds():
    return bool(get_setting("webshare_username", "").strip() and get_setting("webshare_password", ""))


def get_device_uuid():
    raw = get_setting("device_uuid", "").strip()
    if len(raw) >= 16:
        return raw
    return DEFAULT_DEVICE_UUID


def get_profile_dir():
    path = os.environ.get("KINOPLUS_CACHE_DIR") or os.path.join(tempfile.gettempdir(), "kinoplus_web_cache")
    os.makedirs(path, exist_ok=True)
    return path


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


def pooled_http_request(url, method="GET", data=None, headers=None, timeout=HTTP_TIMEOUT):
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


def clear_disk_caches():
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
