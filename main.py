# -*- coding: utf-8 -*-
import asyncio
import base64
import concurrent.futures
from contextlib import contextmanager
import json
import os
import subprocess
from typing import Any, Dict

from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import csfd_tv
import kinoplus_core as core

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
os.makedirs(STATIC_DIR, exist_ok=True)

app = FastAPI(title="KinoPlus Web", version=core.ADDON_VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

# Registry of active FFmpeg processes keyed by stream session id (sid)
_ACTIVE_FFMPEG_PROCS: Dict[str, asyncio.subprocess.Process] = {}
_FFMPEG_LOCK = asyncio.Lock()


async def _kill_process_safe(proc: asyncio.subprocess.Process):
    if proc is None:
        return
    try:
        if proc.returncode is None:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass


async def _register_ffmpeg_proc(sid: str, proc: asyncio.subprocess.Process):
    if not sid:
        return
    async with _FFMPEG_LOCK:
        old_proc = _ACTIVE_FFMPEG_PROCS.get(sid)
        _ACTIVE_FFMPEG_PROCS[sid] = proc
    if old_proc is not None and old_proc is not proc:
        await _kill_process_safe(old_proc)


async def _unregister_ffmpeg_proc(sid: str, proc: asyncio.subprocess.Process):
    if not sid:
        return
    async with _FFMPEG_LOCK:
        if _ACTIVE_FFMPEG_PROCS.get(sid) is proc:
            _ACTIVE_FFMPEG_PROCS.pop(sid, None)


@app.on_event("shutdown")
async def _shutdown_ffmpeg_cleanup():
    async with _FFMPEG_LOCK:
        procs = list(_ACTIVE_FFMPEG_PROCS.values())
        _ACTIVE_FFMPEG_PROCS.clear()
    for p in procs:
        await _kill_process_safe(p)


@contextmanager
def request_settings_ctx(request: Request):
    raw_hdr = request.headers.get("X-KinoPlus-Settings", "").strip()
    settings_dict: Dict[str, Any] = {}
    if raw_hdr:
        try:
            decoded = base64.b64decode(raw_hdr).decode("utf-8")
            parsed = json.loads(decoded)
            if isinstance(parsed, dict):
                settings_dict = parsed
        except Exception:
            settings_dict = {}
    tok = core.set_request_settings(settings_dict)
    try:
        yield settings_dict
    finally:
        core.reset_request_settings(tok)


def _current_settings_copy() -> Dict[str, Any]:
    cur = core._REQUEST_SETTINGS.get()
    return dict(cur) if isinstance(cur, dict) else {}


def _validate_media_url(url: str) -> str:
    clean = str(url or "").strip()
    if not clean.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Neplatná URL adresa videa.")
    return clean


@app.get("/")
def serve_index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    if not os.path.exists(index_path):
        raise HTTPException(status_code=404, detail="static/index.html nenalezen.")
    return FileResponse(index_path, media_type="text/html; charset=utf-8")


@app.get("/manifest.json")
def serve_manifest():
    manifest_path = os.path.join(STATIC_DIR, "manifest.json")
    if not os.path.exists(manifest_path):
        raise HTTPException(status_code=404, detail="static/manifest.json nenalezen.")
    return FileResponse(manifest_path, media_type="application/manifest+json")


@app.get("/api/health")
def api_health():
    return {"status": "ok", "version": core.ADDON_VERSION}


@app.get("/api/video-info")
def api_video_info(url: str = Query(...)):
    clean_url = _validate_media_url(url)
    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        "-user_agent", core.PREHRAJTO_USER_AGENT,
        clean_url,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=12, check=False)
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="ffprobe není na serveru nainstalován.")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=504, detail="ffprobe vypršel časový limit při čtení videa.")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Chyba ffprobe: {exc}")

    if res.returncode != 0 or not res.stdout:
        raise HTTPException(status_code=400, detail="Nepodařilo se načíst metadata videa pomocí ffprobe.")

    try:
        probe = json.loads(res.stdout.decode("utf-8", errors="replace"))
    except Exception:
        raise HTTPException(status_code=500, detail="Neplatný výstup z ffprobe.")

    fmt = probe.get("format") or {}
    streams = probe.get("streams") or []

    duration = 0.0
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (ValueError, TypeError):
        duration = 0.0

    video_codec = ""
    width = 0
    height = 0
    audio_streams = []
    subtitle_streams = []
    audio_rel_idx = 0
    sub_rel_idx = 0

    for st in streams:
        ctype = str(st.get("codec_type") or "").lower()
        tags = st.get("tags") or {}
        if ctype == "video" and not video_codec:
            video_codec = str(st.get("codec_name") or "")
            width = int(st.get("width") or 0)
            height = int(st.get("height") or 0)
            if duration <= 0:
                try:
                    duration = float(st.get("duration") or 0.0)
                except (ValueError, TypeError):
                    pass
        elif ctype == "audio":
            lang = str(tags.get("language") or tags.get("LANGUAGE") or "").strip()
            title = str(tags.get("title") or tags.get("TITLE") or "").strip()
            audio_streams.append({
                "index": audio_rel_idx,
                "stream_index": int(st.get("index") or 0),
                "codec": str(st.get("codec_name") or ""),
                "channels": int(st.get("channels") or 2),
                "language": lang,
                "title": title,
            })
            audio_rel_idx += 1
        elif ctype == "subtitle":
            lang = str(tags.get("language") or tags.get("LANGUAGE") or "").strip()
            title = str(tags.get("title") or tags.get("TITLE") or "").strip()
            subtitle_streams.append({
                "index": sub_rel_idx,
                "stream_index": int(st.get("index") or 0),
                "codec": str(st.get("codec_name") or ""),
                "language": lang,
                "title": title,
            })
            sub_rel_idx += 1

    return {
        "duration": round(max(0.0, duration), 3),
        "video_codec": video_codec,
        "width": width,
        "height": height,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
    }


@app.get("/api/stream")
async def api_stream(
    request: Request,
    url: str = Query(...),
    start: float = Query(0.0, ge=0.0),
    audio_index: int = Query(0, ge=0),
    sid: str = Query(""),
):
    clean_url = _validate_media_url(url)
    clean_sid = core.SAFE_KEY_RE.sub("", sid or "")

    # If a previous stream is running for the same sid (e.g. rapid scrub/seek), kill it first
    if clean_sid:
        async with _FFMPEG_LOCK:
            existing = _ACTIVE_FFMPEG_PROCS.pop(clean_sid, None)
        if existing is not None:
            await _kill_process_safe(existing)

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-nostdin",
        "-user_agent", core.PREHRAJTO_USER_AGENT,
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
    ]
    if start > 0:
        cmd.extend(["-ss", f"{start:.3f}"])

    cmd.extend([
        "-i", clean_url,
        "-map", "0:v:0",
        "-map", f"0:a:{audio_index}?",
        "-sn", "-dn",
        "-c:v", "copy",
        "-c:a", "aac",
        "-ac", "2",
        "-b:a", "192k",
        "-threads", "1",
        "-movflags", "frag_keyframe+empty_moov+default_base_moof",
        "-f", "mp4",
        "pipe:1",
    ])

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="ffmpeg není na serveru nainstalován.")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Nepodařilo se spustit ffmpeg: {exc}")

    await _register_ffmpeg_proc(clean_sid, proc)

    async def stream_generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    chunk = await asyncio.wait_for(proc.stdout.read(65536), timeout=0.5)
                except asyncio.TimeoutError:
                    if proc.returncode is not None:
                        break
                    continue
                if not chunk:
                    break
                yield chunk
        except (asyncio.CancelledError, GeneratorExit, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            await _unregister_ffmpeg_proc(clean_sid, proc)
            await _kill_process_safe(proc)

    return StreamingResponse(
        stream_generator(),
        media_type="video/mp4",
        headers={
            "Accept-Ranges": "none",
            "Cache-Control": "no-store, no-cache, must-revalidate",
        },
    )


@app.api_route("/api/stream-stop", methods=["GET", "POST"])
async def api_stream_stop(sid: str = Query("")):
    clean_sid = core.SAFE_KEY_RE.sub("", sid or "")
    if not clean_sid:
        return {"ok": True}
    async with _FFMPEG_LOCK:
        proc = _ACTIVE_FFMPEG_PROCS.pop(clean_sid, None)
    if proc is not None:
        await _kill_process_safe(proc)
    return {"ok": True}


@app.get("/api/home")
def api_home(request: Request):
    with request_settings_ctx(request):
        has_tmdb = bool(core.get_setting("tmdb_api_key", "").strip())
        cur_settings = _current_settings_copy()

        def _load_csfd():
            tok = core.set_request_settings(cur_settings)
            try:
                tips = csfd_tv.get_tv_tips(core.get_profile_dir())
                return core.match_csfd_tips_parallel(tips)[:25] if tips else []
            except Exception as exc:
                core.log(f"Home ČSFD tips skipped: {exc}")
                return []
            finally:
                core.reset_request_settings(tok)

        if not has_tmdb:
            csfd_items = _load_csfd()
            return {
                "needs_tmdb_key": True,
                "hero": None,
                "rows": {
                    "trending": [],
                    "new_releases": [],
                    "popular_movies": [],
                    "popular_tv": [],
                    "csfd_tips": csfd_items,
                },
            }

        def _load_feed(mtype, feed):
            tok = core.set_request_settings(cur_settings)
            try:
                res = core.fetch_tmdb_feed(media_type=mtype, feed=feed, page=1)
                return res.get("items", [])[:20]
            except Exception as exc:
                core.log(f"Home feed {mtype}/{feed} error: {exc}")
                return []
            finally:
                core.reset_request_settings(tok)

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                f_trend = pool.submit(_load_feed, "movie", "trending")
                f_new = pool.submit(_load_feed, "movie", "new_releases")
                f_pop_mov = pool.submit(_load_feed, "movie", "popular")
                f_pop_tv = pool.submit(_load_feed, "tv", "popular")
                f_csfd = pool.submit(_load_csfd)

                trending = f_trend.result()
                new_releases = f_new.result()
                popular_movies = f_pop_mov.result()
                popular_tv = f_pop_tv.result()
                csfd_items = f_csfd.result()

            hero = None
            hero_candidates = [it for it in trending if it.get("fanart")] or trending or popular_movies
            if hero_candidates:
                hero = dict(hero_candidates[0])
                try:
                    detail = core.get_tmdb_detail_cached(hero["media_type"], hero["id"])
                    hero.update({
                        "imdb_id": detail.get("imdb_id", ""),
                        "clearlogo": detail.get("clearlogo", ""),
                        "landscape": detail.get("landscape") or hero.get("landscape", ""),
                        "duration": int(detail.get("duration") or 0),
                        "genres": detail.get("genres") or [],
                        "overview": detail.get("overview") or hero.get("overview", ""),
                        "rating": detail.get("rating") or hero.get("rating", 0),
                        "alt_titles": detail.get("alt_titles") or [],
                    })
                    if core.has_webshare_creds():
                        core.enrich_webshare_languages_parallel([hero])
                except Exception as exc:
                    core.log(f"Hero detail enrich error: {exc}")

            return {
                "needs_tmdb_key": False,
                "hero": hero,
                "rows": {
                    "trending": trending,
                    "new_releases": new_releases,
                    "popular_movies": popular_movies,
                    "popular_tv": popular_tv,
                    "csfd_tips": csfd_items,
                },
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/csfd_tv")
def api_csfd_tv(request: Request):
    with request_settings_ctx(request):
        try:
            tips = csfd_tv.get_tv_tips(core.get_profile_dir())
            if not tips:
                info = csfd_tv.get_last_fetch_info()
                return {
                    "items": [],
                    "warning": f"ČSFD vrátilo 0 tipů (title: {info.get('title', 'neznámý')}).",
                }
            items = core.match_csfd_tips_parallel(tips)
            return {"items": items, "warning": ""}
        except Exception as exc:
            return {"items": [], "warning": str(exc)}


@app.get("/api/catalog")
def api_catalog(
    request: Request,
    section: str = Query("tmdb_feed"),
    media_type: str = Query("movie"),
    feed: str = Query("popular"),
    page: int = Query(1, ge=1),
    tmdb_page: int = Query(1, ge=1),
    genre_id: str = Query(""),
    country: str = Query(""),
    letter: str = Query(""),
    year: str = Query(""),
    decade: str = Query(""),
    keyword_id: str = Query(""),
    christmas: bool = Query(False),
    service_id: str = Query(""),
    service_mode: str = Query("movie"),
    col_id: str = Query(""),
    list_type: str = Query("top_movies"),
    mdblist_url: str = Query(""),
):
    with request_settings_ctx(request):
        try:
            if section == "meta":
                genres_mov = []
                genres_tv = []
                if core.get_setting("tmdb_api_key", "").strip():
                    try:
                        genres_mov = core.fetch_tmdb("/genre/movie/list", {"language": "cs-CZ"}).get("genres", [])
                        genres_tv = core.fetch_tmdb("/genre/tv/list", {"language": "cs-CZ"}).get("genres", [])
                    except Exception:
                        pass
                return {
                    "genres_movie": genres_mov,
                    "genres_tv": genres_tv,
                    "countries": [{"code": c, "name": n} for c, n in core.COUNTRIES],
                    "years": [str(y) for y in range(2026, 1979, -1)] + ["1970s", "1960s"],
                    "streaming_services": core.STREAMING_SERVICES,
                    "collections": [{"id": cid, "name": cname} for cid, cname in core.EXTRA_COLLECTION_IDS],
                    "mdblist_presets": core.MDBLIST_PRESETS,
                }

            if section == "concerts":
                data = core.fetch_tmdb("/discover/movie", {"language": "cs-CZ", "with_genres": "10402", "sort_by": "popularity.desc", "page": str(page)})
                items = [core.normalize_tmdb_item(r, forced_type="movie") for r in data.get("results", []) if r.get("poster_path")]
                total_pages = int(data.get("total_pages") or 1)
                return {"items": items, "page": page, "total_pages": total_pages, "has_next": page < total_pages}

            if section == "documentary":
                data = core.fetch_tmdb("/discover/movie", {"language": "cs-CZ", "with_genres": "99", "sort_by": "popularity.desc", "page": str(page)})
                items = [core.normalize_tmdb_item(r, forced_type="movie") for r in data.get("results", []) if r.get("poster_path")]
                total_pages = int(data.get("total_pages") or 1)
                return {"items": items, "page": page, "total_pages": total_pages, "has_next": page < total_pages}

            if section == "anime":
                tv_data = core.fetch_tmdb("/discover/tv", {"language": "cs-CZ", "with_genres": "16", "with_origin_country": "JP", "sort_by": "popularity.desc", "page": str(page)})
                mov_data = core.fetch_tmdb("/discover/movie", {"language": "cs-CZ", "with_genres": "16", "with_origin_country": "JP", "sort_by": "popularity.desc", "page": str(page)})
                combined = (
                    [(float(r.get("popularity") or 0), core.normalize_tmdb_item(r, forced_type="tv")) for r in tv_data.get("results", []) if r.get("poster_path")]
                    + [(float(r.get("popularity") or 0), core.normalize_tmdb_item(r, forced_type="movie")) for r in mov_data.get("results", []) if r.get("poster_path")]
                )
                combined.sort(key=lambda x: x[0], reverse=True)
                max_pages = max(int(tv_data.get("total_pages") or 1), int(mov_data.get("total_pages") or 1))
                return {"items": [x[1] for x in combined], "page": page, "total_pages": max_pages, "has_next": page < max_pages}

            if section == "sport_movies":
                kw = "6075|159290|6078|13042|207317"
                mov_data = core.fetch_tmdb("/discover/movie", {"language": "cs-CZ", "with_keywords": kw, "sort_by": "popularity.desc", "page": str(page)})
                tv_data = core.fetch_tmdb("/discover/tv", {"language": "cs-CZ", "with_keywords": kw, "sort_by": "popularity.desc", "page": str(page)})
                combined = (
                    [(float(r.get("popularity") or 0), core.normalize_tmdb_item(r, forced_type="movie")) for r in mov_data.get("results", []) if r.get("poster_path")]
                    + [(float(r.get("popularity") or 0), core.normalize_tmdb_item(r, forced_type="tv")) for r in tv_data.get("results", []) if r.get("poster_path")]
                )
                combined.sort(key=lambda x: x[0], reverse=True)
                max_pages = max(int(mov_data.get("total_pages") or 1), int(tv_data.get("total_pages") or 1))
                return {"items": [x[1] for x in combined], "page": page, "total_pages": max_pages, "has_next": page < max_pages}

            if section == "streaming":
                svc = next((s for s in core.STREAMING_SERVICES if s["id"] == service_id), None)
                if not svc:
                    raise HTTPException(status_code=404, detail="Streamovací služba nenalezena.")
                if service_mode == "both":
                    m_res, m_pages = core.fetch_provider_page(svc, "movie", page)
                    t_res, t_pages = core.fetch_provider_page(svc, "tv", page)
                    combined = (
                        [(float(r.get("popularity") or 0), core.normalize_tmdb_item(r, forced_type="movie")) for r in m_res]
                        + [(float(r.get("popularity") or 0), core.normalize_tmdb_item(r, forced_type="tv")) for r in t_res]
                    )
                    combined.sort(key=lambda x: x[0], reverse=True)
                    max_pages = max(m_pages, t_pages)
                    items = [x[1] for x in combined]
                else:
                    mode = "tv" if service_mode == "tv" else "movie"
                    raw_res, max_pages = core.fetch_provider_page(svc, mode, page)
                    items = [core.normalize_tmdb_item(r, forced_type=mode) for r in raw_res]
                return {"items": items, "page": page, "total_pages": max_pages, "has_next": page < max_pages}

            if section == "collection":
                data = core.fetch_tmdb(f"/collection/{col_id}", {"language": "cs-CZ"})
                parts = [p for p in (data.get("parts") or []) if p.get("poster_path")]
                parts.sort(key=lambda p: str(p.get("release_date") or "9999"))
                items = [core.normalize_tmdb_item(p, forced_type="movie") for p in parts]
                return {"items": items, "page": 1, "total_pages": 1, "has_next": False}

            if section == "ranked":
                if list_type == "top_movies":
                    endpoint, mtype = "/movie/top_rated", "movie"
                elif list_type == "top_tv":
                    endpoint, mtype = "/tv/top_rated", "tv"
                else:
                    endpoint, mtype = "/movie/upcoming", "movie"
                data = core.fetch_tmdb(endpoint, {"language": "cs-CZ", "page": str(page)})
                items = [core.normalize_tmdb_item(r, forced_type=mtype) for r in data.get("results", []) if r.get("poster_path")]
                total_pages = int(data.get("total_pages") or 1)
                return {"items": items, "page": page, "total_pages": total_pages, "has_next": page < total_pages}

            if section == "mdblist":
                target_url = mdblist_url or core.get_setting("mdblist_custom_url", "").strip()
                entries = core.fetch_mdblist_items(list_url=target_url)
                per_page = 20
                start = (page - 1) * per_page
                end = start + per_page
                items = core.resolve_mdblist_entries_parallel(entries[start:end])
                total_pages = max(1, (len(entries) + per_page - 1) // per_page)
                return {"items": items, "page": page, "total_pages": total_pages, "has_next": end < len(entries)}

            return core.fetch_tmdb_feed(
                media_type=media_type,
                feed=feed,
                page=page,
                tmdb_page=tmdb_page,
                genre_id=genre_id,
                country=country,
                letter=letter,
                year=year,
                decade=decade,
                keyword_id=keyword_id,
                christmas=christmas,
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/search")
def api_search(
    request: Request,
    mode: str = Query("multi"),
    query: str = Query(""),
    page: int = Query(1, ge=1),
):
    with request_settings_ctx(request):
        clean_q = (query or "").strip()
        if not clean_q:
            return {"items": [], "mode": mode, "page": 1, "total_pages": 1, "has_next": False}
        try:
            if mode == "person":
                data = core.fetch_tmdb("/search/person", {"language": "cs-CZ", "query": clean_q, "include_adult": "false", "page": str(page)})
                people = core._filter_and_sort_people(data.get("results", []))
                details_map = core.enrich_people_details_parallel(people, top_n=12)
                out = []
                for p in people:
                    det = details_map.get(str(p["id"])) or {}
                    profile_path = p.get("profile_path") or det.get("profile_path") or ""
                    out.append({
                        "id": int(p["id"]),
                        "media_type": "person",
                        "title": str(p.get("name") or "").strip(),
                        "poster": f"{core.TMDB_IMG_PERSON}{profile_path}" if profile_path else "",
                        "fanart": core._extract_person_fanart(p),
                        "department": core._translate_person_department(
                            det.get("known_for_department") or p.get("known_for_department"),
                            det.get("gender") or p.get("gender"),
                        ),
                        "plot": core._build_person_plot(p, det),
                    })
                total_pages = int(data.get("total_pages") or 1)
                return {"items": out, "mode": "person", "page": page, "total_pages": total_pages, "has_next": page < total_pages}

            if mode == "multi":
                data = core.fetch_tmdb("/search/multi", {"language": "cs-CZ", "query": clean_q, "include_adult": "false", "page": str(page)})
                items = [
                    core.normalize_tmdb_item(raw, forced_type=raw.get("media_type"))
                    for raw in data.get("results", [])
                    if raw.get("media_type") in ("movie", "tv") and raw.get("poster_path")
                ]
            else:
                mtype = "tv" if mode == "tv" else "movie"
                data = core.fetch_tmdb(f"/search/{mtype}", {"language": "cs-CZ", "query": clean_q, "include_adult": "false", "page": str(page)})
                items = [core.normalize_tmdb_item(raw, forced_type=mtype) for raw in data.get("results", []) if raw.get("poster_path")]

            total_pages = int(data.get("total_pages") or 1)
            return {"items": items, "mode": mode, "page": page, "total_pages": total_pages, "has_next": page < total_pages}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/person/{person_id}")
def api_person_detail(request: Request, person_id: int):
    with request_settings_ctx(request):
        try:
            return core.get_person_profile_and_credits(person_id)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/detail/{media_type}/{tmdb_id}")
def api_media_detail(request: Request, media_type: str, tmdb_id: int):
    if media_type not in ("movie", "tv"):
        raise HTTPException(status_code=400, detail="Neplatný typ média.")
    with request_settings_ctx(request):
        try:
            res = core.get_full_media_detail(media_type, tmdb_id)
            if core.has_webshare_creds():
                try:
                    core.enrich_webshare_languages_parallel([res["item"]])
                except Exception:
                    pass
            return res
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/tv/{tv_id}/season/{season}")
def api_tv_season(request: Request, tv_id: int, season: int):
    with request_settings_ctx(request):
        try:
            episodes = core.get_tv_season_episodes(tv_id, season)
            return {"episodes": episodes}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/enrich_badges")
def api_enrich_badges(request: Request, payload: Dict[str, Any] = Body(...)):
    with request_settings_ctx(request):
        raw_items = payload.get("items") or []
        if not raw_items or not core.has_webshare_creds():
            return {"badges": {}}
        work_items = []
        for it in raw_items[:30]:
            if not isinstance(it, dict) or not it.get("id") or not it.get("media_type"):
                continue
            work_items.append({
                "id": int(it["id"]),
                "media_type": str(it["media_type"]),
                "title": str(it.get("title") or ""),
                "original_title": str(it.get("original_title") or it.get("title") or ""),
                "year": str(it.get("year") or ""),
                "alt_titles": list(it.get("alt_titles") or []),
                "duration": int(it.get("duration") or 0),
                "lang_tags": [],
            })
        try:
            core.enrich_webshare_languages_parallel(work_items)
        except Exception as exc:
            core.log(f"Badge enrich error: {exc}")
        badges = {
            f"{it['media_type']}:{it['id']}": it.get("lang_tags") or []
            for it in work_items
            if it.get("lang_tags")
        }
        return {"badges": badges}


@app.post("/api/streams")
def api_streams(request: Request, payload: Dict[str, Any] = Body(...)):
    with request_settings_ctx(request):
        media_type = str(payload.get("media_type") or "movie")
        tmdb_id = str(payload.get("tmdb_id") or "").strip()
        title_cs = str(payload.get("title_cs") or "")
        title_orig = str(payload.get("title_orig") or title_cs)
        year = str(payload.get("year") or "")
        season = int(payload["season"]) if payload.get("season") not in (None, "") else None
        episode = int(payload["episode"]) if payload.get("episode") not in (None, "") else None
        alt_titles = list(payload.get("alt_titles") or [])
        duration = int(payload.get("duration") or 0)
        imdb_id = str(payload.get("imdb_id") or "")

        if tmdb_id and core.get_setting("tmdb_api_key", "").strip():
            try:
                detail = core.get_tmdb_detail_cached(media_type, tmdb_id)
                alt_titles = alt_titles or (detail.get("alt_titles") or [])
                duration = duration or int(detail.get("duration") or 0)
                imdb_id = imdb_id or detail.get("imdb_id", "")
            except Exception as exc:
                core.log(f"TMDB detail lookup before stream search skipped: {exc}")

        try:
            streams = core.search_all_streams(
                title_cs=title_cs,
                title_original=title_orig,
                year=year,
                media_type=media_type,
                season=season,
                episode=episode,
                alt_titles=alt_titles,
                duration_sec=duration,
            )
            return {
                "streams": streams,
                "imdb_id": imdb_id,
                "duration": duration,
            }
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/resolve_stream")
def api_resolve_stream(request: Request, payload: Dict[str, Any] = Body(...)):
    with request_settings_ctx(request):
        stream = payload.get("stream")
        if not isinstance(stream, dict) or not stream.get("ident"):
            raise HTTPException(status_code=400, detail="Chybí údaje o vybraném streamu.")

        try:
            stream_url, pt_sub_url = core.resolve_and_verify_stream_entry(stream, timeout=2.5)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        sub_url = ""
        sub_mode = core.get_int_setting("subtitle_mode", 0)
        pref_lang_mode = core.get_preferred_language_mode()
        lang_label = str(stream.get("language") or "")
        is_foreign_audio = (pref_lang_mode == 2) or (lang_label not in ("CZ dabing", "CZ+Tit", "SK"))
        want_subs = (sub_mode == 1) or (sub_mode == 0 and is_foreign_audio)

        if want_subs and sub_mode != 2:
            try:
                ws_ident = stream["ident"] if stream.get("source", "webshare") == "webshare" else ""
                sub_id = core.prepare_subtitle_vtt_id(
                    ws_ident=ws_ident,
                    pt_sub_url=pt_sub_url,
                    media_type=str(payload.get("media_type") or "movie"),
                    season=int(payload["season"]) if payload.get("season") not in (None, "") else None,
                    episode=int(payload["episode"]) if payload.get("episode") not in (None, "") else None,
                    imdb_id=str(payload.get("imdb_id") or ""),
                    title_cs=str(payload.get("title_cs") or ""),
                    title_orig=str(payload.get("title_orig") or ""),
                    year=str(payload.get("year") or ""),
                )
                if sub_id:
                    sub_url = f"/api/subtitle/{sub_id}.vtt"
            except Exception as exc:
                core.log(f"Subtitle preparation skipped: {exc}")

        return {
            "url": stream_url,
            "subtitle_url": sub_url,
            "source": stream.get("source", "webshare"),
            "name": stream.get("name", ""),
        }


@app.get("/api/subtitle/{sub_id}.vtt")
def api_serve_subtitle(sub_id: str):
    vtt = core.get_cached_subtitle_vtt(sub_id)
    if not vtt:
        raise HTTPException(status_code=404, detail="Titulky vypršely nebo neexistují.")
    return Response(content=vtt, media_type="text/vtt; charset=utf-8")


@app.post("/api/verify_webshare")
def api_verify_webshare(request: Request):
    with request_settings_ctx(request):
        try:
            return core.verify_webshare_account()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/verify_prehrajto")
def api_verify_prehrajto(request: Request):
    with request_settings_ctx(request):
        try:
            return core.verify_prehrajto_account()
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/clear_cache")
def api_clear_cache(request: Request):
    with request_settings_ctx(request):
        core.clear_all_caches()
        return {"ok": True}


@app.post("/api/trakt/device_code")
def api_trakt_device_code(request: Request, payload: Dict[str, Any] = Body(default={})):
    with request_settings_ctx(request):
        try:
            cid = str(payload.get("client_id") or "").strip()
            return core.trakt_device_code(client_id=cid)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/trakt/device_token")
def api_trakt_device_token(request: Request, payload: Dict[str, Any] = Body(...)):
    with request_settings_ctx(request):
        try:
            device_code = str(payload.get("device_code") or "")
            cid = str(payload.get("client_id") or "").strip()
            return core.trakt_device_token(device_code=device_code, client_id=cid)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/trakt/sync")
def api_trakt_sync(request: Request, payload: Dict[str, Any] = Body(...)):
    with request_settings_ctx(request):
        try:
            trakt_session = payload.get("trakt_session")
            local_watchlist = payload.get("watchlist") or []
            return core.trakt_sync_all(trakt_session=trakt_session, local_watchlist=local_watchlist)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/trakt/watchlist_toggle")
def api_trakt_watchlist_toggle(request: Request, payload: Dict[str, Any] = Body(...)):
    with request_settings_ctx(request):
        try:
            trakt_session = payload.get("trakt_session")
            entry = payload.get("entry") or {}
            add = bool(payload.get("add", True))
            return core.trakt_watchlist_toggle(entry=entry, add=add, trakt_session=trakt_session)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/trakt/scrobble")
def api_trakt_scrobble(request: Request, payload: Dict[str, Any] = Body(...)):
    with request_settings_ctx(request):
        try:
            action = str(payload.get("action") or "start")
            ctx = payload.get("ctx") or {}
            progress = float(payload.get("progress") or 0.0)
            trakt_session = payload.get("trakt_session")
            return core.trakt_scrobble(action=action, ctx=ctx, progress_pct=progress, trakt_session=trakt_session)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


@app.post("/api/trakt/playback_progress")
def api_trakt_playback_progress(request: Request, payload: Dict[str, Any] = Body(...)):
    with request_settings_ctx(request):
        ctx = payload.get("ctx") or {}
        trakt_session = payload.get("trakt_session")
        pct, updated_sess = core.get_trakt_playback_progress(ctx=ctx, trakt_session=trakt_session)
        return {"progress": pct, "session": updated_sess}


@app.post("/api/trakt/recommendations")
def api_trakt_recommendations(request: Request, payload: Dict[str, Any] = Body(...)):
    with request_settings_ctx(request):
        trakt_session = payload.get("trakt_session")
        items, updated_sess = core.trakt_recommendations(trakt_session=trakt_session)
        return {"items": items, "session": updated_sess}