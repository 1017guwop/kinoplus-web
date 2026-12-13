# -*- coding: utf-8 -*-
import concurrent.futures
from datetime import datetime, timedelta
import json
import re
import time
import urllib.error
import urllib.parse

from backend.scrapers import (
    MULTI_SPACE_RE,
    enrich_webshare_languages_parallel,
    normalize_compare_title,
    strip_diacritics,
)
from backend.settings_ctx import (
    CHRISTMAS_KEYWORDS,
    HTTP_TIMEOUT,
    MIN_DUBBED_PAGE_ITEMS,
    PARALLEL_WORKERS,
    TMDB_API_BASE,
    TMDB_CACHE_TTL,
    TMDB_IMG_BACKDROP,
    TMDB_IMG_LANDSCAPE,
    TMDB_IMG_LOGO,
    TMDB_IMG_PERSON,
    TMDB_IMG_POSTER,
    TMDB_LIST_CACHE_TTL,
    TMDB_PERSON_CACHE_TTL,
    current_settings_copy,
    get_bool_setting,
    get_setting,
    has_webshare_creds,
    load_tmdb_cache,
    load_tmdb_list_cache,
    load_tmdb_person_cache,
    log,
    pooled_http_request,
    reset_request_settings,
    save_tmdb_cache,
    save_tmdb_list_cache,
    save_tmdb_person_cache,
    set_request_settings,
)

TMDB_DETAIL_PATH_RE = re.compile(r"^/(?:movie|tv)/\d+(?:/videos)?$")
ALLOWED_ORIGINS_FILTER = "US|GB|CZ|SK|DE|FR"
ALLOWED_ORIGINS_SET = {"US", "GB", "CZ", "SK", "DE", "FR"}
ALLOWED_LANGS_SET = {"en", "cs", "sk", "de", "fr"}
TALKSHOW_NEWS_GENRE_IDS = {10767, 10763}
SEARCH_BONUS_RE = re.compile(
    r"\b(?:making\s+of|behind\s+the\s+scenes|featurette|deleted\s+scenes|gag\s+reel|bloopers|bonus\s+features?)\b",
    re.IGNORECASE,
)

COUNTRIES = [
    ("CZ", "Česko"),
    ("SK", "Slovensko"),
    ("US", "USA"),
    ("GB", "Velká Británie"),
    ("FR", "Francie"),
    ("DE", "Německo"),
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


def normalize_genre_name(name):
    raw = str(name or "").strip()
    if not raw:
        return ""
    low = strip_diacritics(raw).lower()
    if low in ("vedeckofantasticky", "science fiction", "sci-fi & fantasy"):
        return "Sci-Fi"
    if low == "akcni a dobrodruzny":
        return "Akční / Dobrodružný"
    return raw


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
        raw_bytes = pooled_http_request(url, method="GET", headers=headers, timeout=HTTP_TIMEOUT)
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


def _compute_unified_rating(item, cached_detail=None):
    vote_cnt = int((cached_detail or {}).get("vote_count") or item.get("vote_count") or 0)
    raw_avg = (cached_detail or {}).get("rating")
    if raw_avg is None or float(raw_avg or 0) <= 0:
        raw_avg = item.get("vote_average") or item.get("rating") or 0.0
    try:
        val = round(float(raw_avg or 0.0), 1)
    except (ValueError, TypeError):
        val = 0.0
    rel_date = str((cached_detail or {}).get("release_date") or item.get("release_date") or item.get("first_air_date") or "")
    today_str = datetime.now().strftime("%Y-%m-%d")
    is_future = bool(rel_date and len(rel_date) >= 10 and rel_date[:10] > today_str)
    if val <= 0.0 or (is_future and vote_cnt < 5):
        return 0.0, True
    return val, is_future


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
    vote_count = int(item.get("vote_count") or 0)

    tmdb_cache = load_tmdb_cache()
    cached = tmdb_cache.get(f"{media_type}:{item['id']}")
    valid_cached = cached if isinstance(cached, dict) and cached.get("expires_at", 0) > time.time() else None
    rating, is_upcoming = _compute_unified_rating(item, valid_cached)

    return {
        "id": int(item["id"]),
        "media_type": media_type,
        "imdb_id": str((valid_cached or {}).get("imdb_id") or item.get("imdb_id") or ""),
        "title": title,
        "original_title": original_title,
        "alt_titles": list((valid_cached or {}).get("alt_titles") or []),
        "overview": str((valid_cached or {}).get("overview") or item.get("overview") or ""),
        "year": year,
        "release_date": release_date,
        "poster": f"{TMDB_IMG_POSTER}{poster_path}" if poster_path else "",
        "fanart": f"{TMDB_IMG_BACKDROP}{backdrop_path}" if backdrop_path else "",
        "landscape": f"{TMDB_IMG_LANDSCAPE}{backdrop_path}" if backdrop_path else "",
        "clearlogo": str((valid_cached or {}).get("clearlogo") or ""),
        "duration": int((valid_cached or {}).get("duration") or 0),
        "genres": list((valid_cached or {}).get("genres") or []),
        "tagline": str((valid_cached or {}).get("tagline") or ""),
        "rating": rating,
        "vote_count": vote_count,
        "is_upcoming": is_upcoming,
        "lang_tags": [],
    }


def _extract_detail_fields(details, media_type):
    if media_type == "movie":
        runtime_min = int(details.get("runtime") or 0)
    else:
        ep_rt = details.get("episode_run_time") or []
        runtime_min = int(ep_rt[0]) if ep_rt else 45
    genres = [normalize_genre_name(g.get("name")) for g in (details.get("genres") or []) if g.get("name")]
    clearlogo = select_best_tmdb_logo(details.get("images"), prefer_sk=True)
    vote_avg = details.get("vote_average")
    vote_cnt = int(details.get("vote_count") or 0)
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
        "vote_count": vote_cnt,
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
    rating, is_upcoming = _compute_unified_rating(details, fields)
    item.update({
        "imdb_id": fields["imdb_id"],
        "duration": fields["duration"],
        "genres": fields["genres"],
        "clearlogo": fields["clearlogo"],
        "tagline": fields["tagline"],
        "overview": fields["overview"] or item["overview"],
        "rating": rating,
        "vote_count": fields["vote_count"],
        "is_upcoming": is_upcoming,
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
# Person Localization, Bio Translation & Clean Filmography
# =============================================================================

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


def _translate_en_to_cs(text):
    clean = str(text or "").strip()
    if not clean:
        return ""
    snippet = clean[:1800]
    try:
        url = (
            "https://translate.googleapis.com/translate_a/single?"
            + urllib.parse.urlencode({"client": "gtx", "sl": "en", "tl": "cs", "dt": "t", "q": snippet})
        )
        raw_bytes = pooled_http_request(url, method="GET", timeout=(2.0, 3.0))
        parsed = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        if isinstance(parsed, list) and parsed and isinstance(parsed[0], list):
            translated = "".join(str(seg[0] or "") for seg in parsed[0] if isinstance(seg, list) and seg)
            if translated.strip():
                return translated.strip()
    except Exception:
        pass
    return clean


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
            en_bio = str(en_data.get("biography") or "").strip()
            bio = _translate_en_to_cs(en_bio) if en_bio else ""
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
        cur_settings = current_settings_copy()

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


def get_person_profile_and_credits(person_id):
    cache = load_tmdb_person_cache()
    pid_key = str(person_id)
    cached_person = cache.get(pid_key)
    cached_valid = isinstance(cached_person, dict) and cached_person.get("expires_at", 0) > time.time()

    person = fetch_tmdb(f"/person/{person_id}", {"language": "cs-CZ", "append_to_response": "combined_credits"}, use_list_cache=False) or {}
    bio_text = str(person.get("biography") or "").strip()
    if not bio_text:
        if cached_valid and cached_person.get("biography"):
            bio_text = str(cached_person["biography"])
        else:
            try:
                en_person = fetch_tmdb(f"/person/{person_id}", {"language": "en-US"}, use_list_cache=False) or {}
                en_bio = str(en_person.get("biography") or "").strip()
                bio_text = _translate_en_to_cs(en_bio) if en_bio else ""
                for field in ("birthday", "place_of_birth", "known_for_department", "profile_path", "gender"):
                    if not person.get(field) and en_person.get(field):
                        person[field] = en_person.get(field)
            except Exception:
                pass
        if bio_text:
            cache[pid_key] = {
                "birthday": str(person.get("birthday") or ""),
                "place_of_birth": str(person.get("place_of_birth") or ""),
                "biography": bio_text,
                "known_for_department": str(person.get("known_for_department") or ""),
                "gender": int(person.get("gender") or 0),
                "profile_path": str(person.get("profile_path") or ""),
                "expires_at": time.time() + TMDB_PERSON_CACHE_TTL,
            }
            save_tmdb_person_cache(cache)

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

    def _build_credit_bucket(filter_type=None, exclude_talkshows=False):
        bucket = {}
        for raw, is_cast in [(r, True) for r in raw_cast] + [(r, False) for r in raw_crew]:
            mtype = raw.get("media_type")
            if mtype not in ("movie", "tv") or not raw.get("poster_path"):
                continue
            if filter_type and mtype != filter_type:
                continue
            gids = set(raw.get("genre_ids") or [])
            if exclude_talkshows and (gids & TALKSHOW_NEWS_GENRE_IDS):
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

    # V sekci Nejznámější filtrujeme talkshow a zpravodajství (without_genres=10767,10763)
    known_items = _build_credit_bucket(filter_type=None, exclude_talkshows=True)[:40]
    movie_items = _build_credit_bucket(filter_type="movie", exclude_talkshows=False)[:60]
    tv_items = _build_credit_bucket(filter_type="tv", exclude_talkshows=True)[:60]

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
# Clean TMDB Catalog Feeds, Trending Filtering & Smart Search
# =============================================================================

def _is_clean_western_entry(raw):
    orig_lang = str(raw.get("original_language") or "").lower()
    origins = {str(c).upper() for c in (raw.get("origin_country") or [])}
    votes = int(raw.get("vote_count") or 0)
    if votes < 50:
        return False
    if origins and not (origins & ALLOWED_ORIGINS_SET):
        return False
    if orig_lang and orig_lang not in ALLOWED_LANGS_SET and not origins:
        return False
    return True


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
            "with_origin_country": ALLOWED_ORIGINS_FILTER,
            "vote_count.gte": "50",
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

    if feed == "trending":
        if christmas:
            data = fetch_tmdb(
                f"/discover/{media_type}",
                {
                    "language": "cs-CZ",
                    "with_keywords": xmas_kw,
                    "with_origin_country": ALLOWED_ORIGINS_FILTER,
                    "vote_count.gte": "50",
                    "sort_by": "popularity.desc",
                    "page": str(page),
                },
            )
        else:
            raw_t = fetch_tmdb(f"/trending/{media_type}/week", {"language": "cs-CZ", "page": str(page)})
            filtered_t = [r for r in (raw_t.get("results") or []) if r.get("poster_path") and _is_clean_western_entry(r)]
            if len(filtered_t) < 12:
                ninety_days = (datetime.now() - timedelta(days=120)).strftime("%Y-%m-%d")
                disc = fetch_tmdb(
                    f"/discover/{media_type}",
                    {
                        "language": "cs-CZ",
                        "with_origin_country": ALLOWED_ORIGINS_FILTER,
                        "vote_count.gte": "50",
                        f"{date_field}.gte": ninety_days,
                        f"{date_field}.lte": today_str,
                        "sort_by": "popularity.desc",
                        "page": str(page),
                    },
                )
                seen_ids = {r["id"] for r in filtered_t}
                for r in (disc.get("results") or []):
                    if r.get("poster_path") and r["id"] not in seen_ids:
                        seen_ids.add(r["id"])
                        filtered_t.append(r)
            data = {"results": filtered_t[:20], "total_pages": int(raw_t.get("total_pages") or 1)}

    elif feed in ("new_releases", "on_the_air"):
        window_days = 150 if feed == "new_releases" else 60
        start_str = (datetime.now() - timedelta(days=window_days)).strftime("%Y-%m-%d")
        params = {
            "language": "cs-CZ",
            "with_origin_country": ALLOWED_ORIGINS_FILTER,
            "vote_count.gte": "50",
            f"{date_field}.gte": start_str,
            f"{date_field}.lte": today_str,
            "sort_by": "popularity.desc",
            "page": str(page),
        }
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)

    elif feed == "popular":
        params = {
            "language": "cs-CZ",
            "with_origin_country": ALLOWED_ORIGINS_FILTER,
            "vote_count.gte": "50",
            "sort_by": "popularity.desc",
            "page": str(page),
        }
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)

    elif feed == "kids":
        params = {
            "language": "cs-CZ",
            "with_genres": "10751|16",
            "with_origin_country": ALLOWED_ORIGINS_FILTER,
            "vote_count.gte": "50",
            "sort_by": "popularity.desc",
            "page": str(page),
        }
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)

    elif feed == "cz_sk":
        params = {
            "language": "cs-CZ",
            "with_origin_country": "CZ|SK",
            "sort_by": "popularity.desc",
            "page": str(page),
        }
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)

    elif feed == "top_rated":
        params = {
            "language": "cs-CZ",
            "with_origin_country": ALLOWED_ORIGINS_FILTER,
            "sort_by": "vote_average.desc",
            "vote_count.gte": "100" if christmas else "500",
            "page": str(page),
        }
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)

    elif feed == "year":
        params = {
            "language": "cs-CZ",
            "with_origin_country": ALLOWED_ORIGINS_FILTER,
            "vote_count.gte": "50",
            "sort_by": "popularity.desc",
            "page": str(page),
        }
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

    elif feed == "genre":
        two_years_ago = (datetime.now() - timedelta(days=730)).strftime("%Y-%m-%d")
        params = {
            "language": "cs-CZ",
            "with_genres": str(genre_id),
            "with_origin_country": ALLOWED_ORIGINS_FILTER,
            "vote_count.gte": "50",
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
        params = {
            "language": "cs-CZ",
            "with_origin_country": str(country),
            "vote_count.gte": "50" if country not in ("CZ", "SK") else "10",
            "sort_by": "popularity.desc",
            "page": str(page),
        }
        if xmas_kw:
            params["with_keywords"] = xmas_kw
        data = fetch_tmdb(f"/discover/{media_type}", params)

    else:
        data = fetch_tmdb(
            f"/discover/{media_type}",
            {
                "language": "cs-CZ",
                "with_origin_country": ALLOWED_ORIGINS_FILTER,
                "vote_count.gte": "50",
                "sort_by": "popularity.desc",
                "page": str(page),
            },
        )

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
        {
            "language": "cs-CZ",
            "with_watch_providers": provider_id,
            "watch_region": "CZ",
            "with_origin_country": ALLOWED_ORIGINS_FILTER,
            "vote_count.gte": "50",
            "sort_by": "popularity.desc",
            "page": str(page),
        },
    )
    results = [r for r in (data.get("results") or []) if r.get("poster_path")]
    total_pages = int(data.get("total_pages") or 1)

    if len(results) < 5:
        seen_ids = {r["id"] for r in results}
        us_data = fetch_tmdb(
            f"/discover/{media_type}",
            {
                "language": "cs-CZ",
                "with_watch_providers": provider_id,
                "watch_region": "US",
                "with_origin_country": ALLOWED_ORIGINS_FILTER,
                "vote_count.gte": "50",
                "sort_by": "popularity.desc",
                "page": str(page),
            },
        )
        for r in (us_data.get("results") or []):
            if r.get("poster_path") and r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                results.append(r)
        total_pages = max(total_pages, int(us_data.get("total_pages") or 1))

    return results, total_pages


def search_tmdb_clean(mode, query, page=1):
    clean_q = (query or "").strip()
    if not clean_q:
        return {"items": [], "mode": mode, "page": 1, "total_pages": 1, "has_next": False}

    if mode == "person":
        data = fetch_tmdb("/search/person", {"language": "cs-CZ", "query": clean_q, "include_adult": "false", "page": str(page)})
        people = _filter_and_sort_people(data.get("results", []))
        details_map = enrich_people_details_parallel(people, top_n=12)
        out = []
        for p in people:
            det = details_map.get(str(p["id"])) or {}
            profile_path = p.get("profile_path") or det.get("profile_path") or ""
            out.append({
                "id": int(p["id"]),
                "media_type": "person",
                "title": str(p.get("name") or "").strip(),
                "poster": f"{TMDB_IMG_PERSON}{profile_path}" if profile_path else "",
                "fanart": _extract_person_fanart(p),
                "department": _translate_person_department(
                    det.get("known_for_department") or p.get("known_for_department"),
                    det.get("gender") or p.get("gender"),
                ),
                "biography": str(det.get("biography") or ""),
            })
        total_pages = int(data.get("total_pages") or 1)
        return {"items": out, "mode": "person", "page": page, "total_pages": total_pages, "has_next": page < total_pages}

    if mode == "multi":
        data = fetch_tmdb("/search/multi", {"language": "cs-CZ", "query": clean_q, "include_adult": "false", "page": str(page)})
        raw_pool = [
            (raw, raw.get("media_type"))
            for raw in data.get("results", [])
            if raw.get("media_type") in ("movie", "tv") and raw.get("poster_path")
        ]
    else:
        mtype = "tv" if mode == "tv" else "movie"
        data = fetch_tmdb(f"/search/{mtype}", {"language": "cs-CZ", "query": clean_q, "include_adult": "false", "page": str(page)})
        raw_pool = [(raw, mtype) for raw in data.get("results", []) if raw.get("poster_path")]

    norm_q = normalize_compare_title(clean_q)
    filtered_pool = []
    for raw, rtype in raw_pool:
        title_str = str(raw.get("title") or raw.get("name") or "")
        orig_str = str(raw.get("original_title") or raw.get("original_name") or "")
        votes = int(raw.get("vote_count") or 0)
        gids = set(raw.get("genre_ids") or [])
        if (gids & TALKSHOW_NEWS_GENRE_IDS) and votes < 20:
            continue
        if SEARCH_BONUS_RE.search(f"{title_str} {orig_str}") and votes < 25:
            continue
        is_exact = normalize_compare_title(title_str) == norm_q or normalize_compare_title(orig_str) == norm_q
        pop = float(raw.get("popularity") or 0.0)
        filtered_pool.append((1 if is_exact else 0, votes >= 20, pop, votes, raw, rtype))

    filtered_pool.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
    items = [normalize_tmdb_item(x[4], forced_type=x[5]) for x in filtered_pool]
    total_pages = int(data.get("total_pages") or 1)
    return {"items": items, "mode": mode, "page": page, "total_pages": total_pages, "has_next": page < total_pages}