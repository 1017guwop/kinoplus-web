# -*- coding: utf-8 -*-
import asyncio
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from backend.scrapers import SAFE_KEY_RE, srt_to_vtt, store_subtitle_vtt
from backend.settings_ctx import PREHRAJTO_USER_AGENT, get_preferred_language_mode, log

HLS_ROOT_DIR = os.path.join(tempfile.gettempdir(), "kinoplus_hls")
os.makedirs(HLS_ROOT_DIR, exist_ok=True)

_PROBE_LOCK = threading.Lock()
_PROBE_CACHE = {}
_PROBE_TTL = 600

_HLS_LOCK = asyncio.Lock()
_HLS_SESSIONS = {}

_FMP4_LOCK = asyncio.Lock()
_FMP4_PROCS = {}

_SAFE_VAR_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SAFE_FILE_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_VTT_CUE_TIME_RE = re.compile(
    r"(\d{1,2}:)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(\d{1,2}:)?(\d{2}):(\d{2})[.,](\d{3})"
)


def validate_media_url(url: str) -> str:
    clean = str(url or "").strip()
    if not clean.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="Neplatná URL adresa videa.")
    return clean


def _safe_token(val: str, fallback: str = "trk") -> str:
    cleaned = _SAFE_VAR_RE.sub("", str(val or ""))
    return cleaned[:24] or fallback


def _safe_filename(val: str) -> str:
    name = os.path.basename(str(val or "").strip())
    if not name or name in (".", ".."):
        raise HTTPException(status_code=400, detail="Neplatný název souboru.")
    return _SAFE_FILE_RE.sub("", name)


def probe_video_info(url: str) -> dict:
    clean_url = validate_media_url(url)
    now = time.time()
    with _PROBE_LOCK:
        cached = _PROBE_CACHE.get(clean_url)
        if cached and cached.get("expires_at", 0) > now:
            return dict(cached["data"])

    cmd = [
        "ffprobe",
        "-v", "quiet",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        "-user_agent", PREHRAJTO_USER_AGENT,
        "-probesize", "1000000",
        "-analyzeduration", "1000000",
        clean_url,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=10, check=False)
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
            video_codec = str(st.get("codec_name") or "").lower()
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
                "codec": str(st.get("codec_name") or "").lower(),
                "channels": int(st.get("channels") or 2),
                "language": lang,
                "title": title,
            })
            audio_rel_idx += 1
        elif ctype == "subtitle":
            lang = str(tags.get("language") or tags.get("LANGUAGE") or "").strip()
            title = str(tags.get("title") or tags.get("TITLE") or "").strip()
            codec = str(st.get("codec_name") or "").lower()
            subtitle_streams.append({
                "index": sub_rel_idx,
                "stream_index": int(st.get("index") or 0),
                "codec": codec,
                "language": lang,
                "title": title,
                "is_text": codec in ("subrip", "srt", "ass", "ssa", "webvtt", "mov_text"),
            })
            sub_rel_idx += 1

    data = {
        "duration": round(max(0.0, duration), 3),
        "video_codec": video_codec,
        "width": width,
        "height": height,
        "audio_streams": audio_streams,
        "subtitle_streams": subtitle_streams,
    }
    with _PROBE_LOCK:
        if len(_PROBE_CACHE) > 200:
            _PROBE_CACHE.clear()
        _PROBE_CACHE[clean_url] = {"expires_at": now + _PROBE_TTL, "data": data}
    return data


def _extract_embedded_text_sub_vtt(url: str, sub_rel_index: int) -> str:
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-nostdin",
        "-user_agent", PREHRAJTO_USER_AGENT,
        "-probesize", "1000000",
        "-analyzeduration", "1000000",
        "-i", url,
        "-map", f"0:s:{sub_rel_index}",
        "-f", "webvtt",
        "pipe:1",
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
        if res.returncode == 0 and res.stdout:
            return srt_to_vtt(res.stdout.decode("utf-8", errors="replace"))
    except Exception as exc:
        log(f"Embedded subtitle extraction skipped: {exc}")
    return ""


def shift_vtt_timestamps(vtt_text: str, offset_sec: float = 0.0) -> str:
    if not vtt_text or offset_sec <= 0.0:
        return vtt_text

    def _to_sec(h, m, s, ms):
        hh = int(h[:-1]) if h else 0
        return hh * 3600 + int(m) * 60 + int(s) + int(ms) / 1000.0

    def _fmt_sec(sec):
        val = max(0.0, sec)
        hh = int(val // 3600)
        mm = int((val % 3600) // 60)
        ss = int(val % 60)
        ms = int(round((val - int(val)) * 1000)) % 1000
        return f"{hh:02d}:{mm:02d}:{ss:02d}.{ms:03d}"

    lines = str(vtt_text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out_lines = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _VTT_CUE_TIME_RE.search(line)
        if m:
            s_t = _to_sec(m.group(1), m.group(2), m.group(3), m.group(4)) - offset_sec
            e_t = _to_sec(m.group(5), m.group(6), m.group(7), m.group(8)) - offset_sec
            if e_t <= 0:
                i += 1
                while i < len(lines) and lines[i].strip() != "":
                    i += 1
                i += 1
                continue
            out_lines.append(f"{_fmt_sec(s_t)} --> {_fmt_sec(e_t)}")
        else:
            out_lines.append(line)
        i += 1
    return "\n".join(out_lines)


async def _kill_process_safe(proc):
    if proc is None:
        return
    try:
        if proc.returncode is None:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass


def _cleanup_dir_safe(path: str):
    if path and os.path.isdir(path):
        try:
            shutil.rmtree(path, ignore_errors=True)
        except Exception:
            pass


async def _dispose_old_hls_session(info: dict, remove_root: bool = False):
    if not info:
        return
    await _kill_process_safe(info.get("proc"))
    target_dir = info.get("root_dir") if remove_root else info.get("out_dir")
    _cleanup_dir_safe(target_dir)


async def _cleanup_stale_hls_sessions():
    now = time.time()
    stale = []
    async with _HLS_LOCK:
        for sid, info in list(_HLS_SESSIONS.items()):
            if now - info.get("last_access", 0) > 1800:
                stale.append(_HLS_SESSIONS.pop(sid))
    for info in stale:
        await _dispose_old_hls_session(info, remove_root=True)


async def stop_stream_session(sid: str):
    clean_sid = SAFE_KEY_RE.sub("", sid or "")
    if not clean_sid:
        return
    async with _FMP4_LOCK:
        fmp4_proc = _FMP4_PROCS.pop(clean_sid, None)
    if fmp4_proc is not None:
        await _kill_process_safe(fmp4_proc)

    async with _HLS_LOCK:
        hls_info = _HLS_SESSIONS.pop(clean_sid, None)
    if hls_info is not None:
        await _dispose_old_hls_session(hls_info, remove_root=True)


async def shutdown_all_streams():
    async with _FMP4_LOCK:
        f_procs = list(_FMP4_PROCS.values())
        _FMP4_PROCS.clear()
    for p in f_procs:
        await _kill_process_safe(p)

    async with _HLS_LOCK:
        h_infos = list(_HLS_SESSIONS.values())
        _HLS_SESSIONS.clear()
    for info in h_infos:
        await _dispose_old_hls_session(info, remove_root=True)


def _pick_default_audio_idx(audio_streams, pref_lang_mode: int) -> int:
    if not audio_streams:
        return 0
    for st in audio_streams:
        txt = f"{st.get('language', '')} {st.get('title', '')}".lower()
        if pref_lang_mode == 0 and any(k in txt for k in ("cs", "cz", "ces", "cze")):
            return int(st["index"])
        if pref_lang_mode == 1 and any(k in txt for k in ("sk", "slk", "slo")):
            return int(st["index"])
        if pref_lang_mode == 2 and any(k in txt for k in ("en", "eng")):
            return int(st["index"])
    return int(audio_streams[0]["index"])


def _build_hls_ffmpeg_cmd(clean_url: str, out_dir: str, start: float, audio_streams: list, default_audio_idx: int, single_audio_idx: int = -1):
    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-nostdin",
        "-user_agent", PREHRAJTO_USER_AGENT,
        "-probesize", "1000000",
        "-analyzeduration", "1000000",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-fflags", "+genpts+discardcorrupt",
    ]
    if start > 0:
        cmd.extend(["-ss", f"{start:.3f}"])
    cmd.extend(["-i", clean_url, "-sn", "-dn"])

    if len(audio_streams) > 1 and single_audio_idx < 0:
        tracks = audio_streams[:4]
        cmd.extend(["-map", "0:v:0", "-c:v", "copy"])
        vmap_parts = ["v:0,agroup:aud,name:video"]
        for out_i, st in enumerate(tracks):
            src_i = int(st["index"])
            cmd.extend([
                "-map", f"0:a:{src_i}",
                f"-c:a:{out_i}", "aac",
                f"-ac:a:{out_i}", "2",
                f"-b:a:{out_i}", "160k",
                f"-filter:a:{out_i}", "aresample=async=1:first_pts=0",
            ])
            lang_code = _safe_token(st.get("language") or f"a{out_i}", f"a{out_i}").lower()
            raw_label = st.get("title") or st.get("language") or f"Audio{out_i + 1}"
            disp_name = _safe_token(raw_label, f"Audio{out_i + 1}")
            is_def = "yes" if src_i == default_audio_idx else "no"
            vmap_parts.append(f"a:{out_i},agroup:aud,language:{lang_code},name:{disp_name},default:{is_def}")

        cmd.extend([
            "-threads", "1",
            "-f", "hls",
            "-hls_time", "2",
            "-hls_list_size", "0",
            "-hls_playlist_type", "event",
            "-hls_flags", "independent_segments",
            "-hls_segment_type", "mpegts",
            "-master_pl_name", "master.m3u8",
            "-var_stream_map", " ".join(vmap_parts),
            "-hls_segment_filename", os.path.join(out_dir, "seg_%v_%05d.ts"),
            os.path.join(out_dir, "stream_%v.m3u8"),
        ])
        return cmd, True

    target_aud = max(0, single_audio_idx if single_audio_idx >= 0 else default_audio_idx)
    cmd.extend([
        "-map", "0:v:0",
        "-map", f"0:a:{target_aud}?",
        "-c:v", "copy",
        "-af", "aresample=async=1:first_pts=0",
        "-c:a", "aac",
        "-ac", "2",
        "-b:a", "192k",
        "-threads", "1",
        "-f", "hls",
        "-hls_time", "2",
        "-hls_list_size", "0",
        "-hls_playlist_type", "event",
        "-hls_flags", "independent_segments",
        "-hls_segment_type", "mpegts",
        "-hls_segment_filename", os.path.join(out_dir, "seg_0_%05d.ts"),
        os.path.join(out_dir, "index.m3u8"),
    ])
    return cmd, False


def _rewrite_m3u8(raw_text: str, sid: str, gen: str, sub_id: str = "", start: float = 0.0, is_master: bool = False) -> str:
    lines = raw_text.replace("\r\n", "\n").split("\n")
    out = []
    sub_group_added = False

    if is_master and sub_id:
        sub_m3u8 = f"/api/stream/hls/subs/{urllib.parse.quote(sub_id)}.m3u8?offset={start:.3f}"
        out.append("#EXTM3U")
        out.append(
            f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Čeština / Slovenština",'
            f'DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,LANGUAGE="cs",URI="{sub_m3u8}"'
        )
        sub_group_added = True

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if is_master and sub_group_added and stripped == "#EXTM3U":
            continue
        if is_master and sub_group_added and stripped.startswith("#EXT-X-STREAM-INF:") and "SUBTITLES=" not in stripped:
            stripped = f'{stripped},SUBTITLES="subs"'
        if stripped.startswith("#"):
            def _repl_uri(m):
                fname = os.path.basename(m.group(1))
                if fname.endswith(".m3u8"):
                    return f'URI="/api/stream/hls/playlist/{sid}/{gen}/{fname}"'
                return m.group(0)

            stripped = re.sub(r'URI="([^"]+)"', _repl_uri, stripped)
            out.append(stripped)
            continue

        fname = os.path.basename(stripped)
        if fname.endswith(".m3u8"):
            out.append(f"/api/stream/hls/playlist/{sid}/{gen}/{fname}")
        elif fname.endswith(".ts"):
            out.append(f"/api/stream/hls/seg/{sid}/{gen}/{fname}")
        else:
            out.append(stripped)

    return "\n".join(out) + "\n"


async def _wait_for_hls_ready(proc, out_dir: str, is_master: bool, timeout_sec: float = 10.0) -> str:
    target_pl = "master.m3u8" if is_master else "index.m3u8"
    pl_path = os.path.join(out_dir, target_pl)
    deadline = time.monotonic() + timeout_sec

    while time.monotonic() < deadline:
        if proc.returncode is not None:
            break
        if os.path.exists(pl_path) and os.path.getsize(pl_path) > 20:
            has_ts = any(fn.endswith(".ts") and os.path.getsize(os.path.join(out_dir, fn)) > 0 for fn in os.listdir(out_dir))
            if has_ts:
                if not is_master:
                    return pl_path
                if os.path.exists(os.path.join(out_dir, "stream_0.m3u8")):
                    return pl_path
        await asyncio.sleep(0.08)
    return ""


async def start_hls_playlist(
    url: str,
    start: float = 0.0,
    audio_index: int = -1,
    sub_id: str = "",
    sid: str = "",
):
    clean_url = validate_media_url(url)
    clean_sid = SAFE_KEY_RE.sub("", sid or "") or f"hls_{int(time.time() * 1000)}"

    # Asynchronně na pozadí ukonči předchozí FFmpeg procesy pro toto sid, ať neblokují linku z Webshare
    async with _HLS_LOCK:
        old_hls_info = _HLS_SESSIONS.pop(clean_sid, None)
    if old_hls_info is not None:
        asyncio.create_task(_dispose_old_hls_session(old_hls_info, remove_root=False))

    async with _FMP4_LOCK:
        old_fmp4 = _FMP4_PROCS.pop(clean_sid, None)
    if old_fmp4 is not None:
        asyncio.create_task(_kill_process_safe(old_fmp4))

    asyncio.create_task(_cleanup_stale_hls_sessions())

    try:
        probe = await asyncio.to_thread(probe_video_info, clean_url)
    except Exception:
        probe = {"audio_streams": [], "subtitle_streams": [], "duration": 0}

    audio_streams = probe.get("audio_streams") or []
    pref_lang_mode = get_preferred_language_mode()
    default_aud = _pick_default_audio_idx(audio_streams, pref_lang_mode)

    eff_sub_id = SAFE_KEY_RE.sub("", sub_id or "")
    if not eff_sub_id:
        text_subs = [s for s in (probe.get("subtitle_streams") or []) if s.get("is_text")]
        if text_subs:
            chosen_sub = next(
                (s for s in text_subs if any(k in f"{s.get('language', '')} {s.get('title', '')}".lower() for k in ("cs", "cz", "ces", "cze", "sk", "slk", "slo"))),
                None,
            )
            if chosen_sub is not None:
                vtt_txt = await asyncio.to_thread(_extract_embedded_text_sub_vtt, clean_url, int(chosen_sub["index"]))
                if vtt_txt:
                    eff_sub_id = store_subtitle_vtt(vtt_txt) or ""

    gen = str(time.time_ns())
    sess_root = os.path.join(HLS_ROOT_DIR, clean_sid)
    out_dir = os.path.join(sess_root, gen)
    os.makedirs(out_dir, exist_ok=True)

    cmd, is_master = _build_hls_ffmpeg_cmd(
        clean_url, out_dir, start, audio_streams, default_aud, single_audio_idx=audio_index
    )
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    ready_path = await _wait_for_hls_ready(proc, out_dir, is_master, timeout_sec=10.0)

    if not ready_path and is_master:
        await _kill_process_safe(proc)
        _cleanup_dir_safe(out_dir)
        os.makedirs(out_dir, exist_ok=True)
        cmd, is_master = _build_hls_ffmpeg_cmd(
            clean_url, out_dir, start, audio_streams, default_aud, single_audio_idx=default_aud
        )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        ready_path = await _wait_for_hls_ready(proc, out_dir, False, timeout_sec=10.0)

    if not ready_path:
        await _kill_process_safe(proc)
        _cleanup_dir_safe(out_dir)
        raise HTTPException(status_code=502, detail="FFmpeg HLS remuxer se nepodařilo spustit včas.")

    async with _HLS_LOCK:
        superseded = _HLS_SESSIONS.get(clean_sid)
        _HLS_SESSIONS[clean_sid] = {
            "proc": proc,
            "root_dir": sess_root,
            "out_dir": out_dir,
            "gen": gen,
            "sub_id": eff_sub_id,
            "start": float(start),
            "last_access": time.time(),
        }
    if superseded is not None and superseded.get("proc") is not proc:
        asyncio.create_task(_dispose_old_hls_session(superseded, remove_root=False))

    with open(ready_path, "r", encoding="utf-8", errors="replace") as fh:
        raw_m3u8 = fh.read()

    rewritten = _rewrite_m3u8(
        raw_m3u8,
        sid=clean_sid,
        gen=gen,
        sub_id=eff_sub_id,
        start=float(start),
        is_master=is_master,
    )
    return Response(
        content=rewritten,
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "X-Accel-Buffering": "no",
        },
    )


async def get_hls_sub_playlist(sid: str, gen: str, name: str):
    clean_sid = SAFE_KEY_RE.sub("", sid or "")
    clean_gen = SAFE_KEY_RE.sub("", gen or "")
    clean_name = _safe_filename(name)
    if not clean_name.endswith(".m3u8"):
        raise HTTPException(status_code=400, detail="Neplatný playlist.")

    async with _HLS_LOCK:
        info = _HLS_SESSIONS.get(clean_sid)
        if info:
            info["last_access"] = time.time()

    pl_path = os.path.join(HLS_ROOT_DIR, clean_sid, clean_gen, clean_name)
    for _ in range(50):
        if os.path.exists(pl_path) and os.path.getsize(pl_path) > 10:
            break
        await asyncio.sleep(0.08)
    if not os.path.exists(pl_path):
        raise HTTPException(status_code=404, detail="HLS playlist nenalezen.")

    with open(pl_path, "r", encoding="utf-8", errors="replace") as fh:
        raw_m3u8 = fh.read()

    rewritten = _rewrite_m3u8(raw_m3u8, sid=clean_sid, gen=clean_gen, is_master=False)
    return Response(
        content=rewritten,
        media_type="application/vnd.apple.mpegurl",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "X-Accel-Buffering": "no",
        },
    )


async def get_hls_segment_file(sid: str, gen: str, name: str):
    clean_sid = SAFE_KEY_RE.sub("", sid or "")
    clean_gen = SAFE_KEY_RE.sub("", gen or "")
    clean_name = _safe_filename(name)
    if not clean_name.endswith(".ts"):
        raise HTTPException(status_code=400, detail="Neplatný segment.")

    async with _HLS_LOCK:
        info = _HLS_SESSIONS.get(clean_sid)
        if info:
            info["last_access"] = time.time()

    seg_path = os.path.join(HLS_ROOT_DIR, clean_sid, clean_gen, clean_name)
    for _ in range(50):
        if os.path.exists(seg_path) and os.path.getsize(seg_path) > 0:
            break
        await asyncio.sleep(0.08)
    if not os.path.exists(seg_path):
        raise HTTPException(status_code=404, detail="HLS segment nenalezen.")

    return FileResponse(
        seg_path,
        media_type="video/mp2t",
        headers={"Cache-Control": "public, max-age=60", "X-Accel-Buffering": "no"},
    )


def build_hls_subtitle_playlist(sub_id: str, offset: float = 0.0) -> Response:
    clean_id = SAFE_KEY_RE.sub("", sub_id or "")
    vtt_url = f"/api/subtitle/{clean_id}.vtt?offset={offset:.3f}"
    body = (
        "#EXTM3U\n"
        "#EXT-X-TARGETDURATION:100000\n"
        "#EXT-X-VERSION:3\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXTINF:100000.0,\n"
        f"{vtt_url}\n"
        "#EXT-X-ENDLIST\n"
    )
    return Response(
        content=body,
        media_type="application/vnd.apple.mpegurl",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# =============================================================================
# Direct Fragmented MP4 Stream Fallback (/api/stream)
# =============================================================================

async def stream_direct_fmp4(
    request: Request,
    url: str,
    start: float = 0.0,
    audio_index: int = 0,
    sid: str = "",
):
    clean_url = validate_media_url(url)
    clean_sid = SAFE_KEY_RE.sub("", sid or "")

    if clean_sid:
        async with _FMP4_LOCK:
            existing = _FMP4_PROCS.pop(clean_sid, None)
        if existing is not None:
            asyncio.create_task(_kill_process_safe(existing))

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-nostdin",
        "-user_agent", PREHRAJTO_USER_AGENT,
        "-probesize", "1000000",
        "-analyzeduration", "1000000",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
        "-fflags", "+genpts+discardcorrupt",
    ]
    if start > 0:
        cmd.extend(["-ss", f"{start:.3f}"])

    cmd.extend([
        "-i", clean_url,
        "-map", "0:v:0",
        "-map", f"0:a:{audio_index}?",
        "-sn", "-dn",
        "-c:v", "copy",
        "-af", "aresample=async=1:first_pts=0",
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

    if clean_sid:
        async with _FMP4_LOCK:
            _FMP4_PROCS[clean_sid] = proc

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
            if clean_sid:
                async with _FMP4_LOCK:
                    if _FMP4_PROCS.get(clean_sid) is proc:
                        _FMP4_PROCS.pop(clean_sid, None)
            await _kill_process_safe(proc)

    return StreamingResponse(
        stream_generator(),
        media_type="video/mp4",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Accept-Ranges": "none",
        },
    )