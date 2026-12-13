# -*- coding: utf-8 -*-
import concurrent.futures
import json
import re
import time
import urllib.error
import urllib.parse

import csfd_tv
from backend.scrapers import enrich_webshare_languages_parallel
from backend.settings_ctx import (
    HTTP_TIMEOUT,
    MDBLIST_API_BASE,
    PARALLEL_WORKERS,
    TRAKT_API_BASE,
    TRAKT_DEFAULT_CLIENT_ID,
    current_settings_copy,
    get_bool_setting,
    get_setting,
    log,
    pooled_http_request,
    reset_request_settings,
    set_request_settings,
)
from backend.tmdb_service import fetch_tmdb, get_tmdb_detail_cached, normalize_tmdb_item

CSFD_HHMM_RE = re.compile(r"^\s*([01]?\d|2[0-3]):([0-5]\d)\s*$")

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
    cur_settings = current_settings_copy()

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
                "is_upcoming": False,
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
                if detail.get("rating"):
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
                    "is_upcoming": False,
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
    raw_bytes = pooled_http_request(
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

    cur_settings = current_settings_copy()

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
                    "is_upcoming": False,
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

    cur_settings = current_settings_copy()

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
    raw_bytes = pooled_http_request(url, method="GET", headers=headers, timeout=HTTP_TIMEOUT)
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
    cur_settings = current_settings_copy()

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
