const playerState = {
  active: false,
  isDirectPlay: false,
  rawUrl: '',
  subId: '',
  subtitleUrl: '',
  sid: '',
  startOffset: 0,
  totalDuration: 0,
  streamMeta: null,
  availableStreams: [],
  hls: null,
  useDirectFallback: false,
  audioIndex: -1,
  audioTracks: [],
  subCues: [],
  subsEnabled: true,
  playbackRate: 1,
  showTotalTime: false,
  isDragging: false,
  dragRatio: 0,
  swappingSrc: false,
  seekToken: 0,
  hlsFatalRetries: 0,
  controlsHideTimer: null,
  ctx: null,
  lastScrobbleState: ''
};

function isIosDevice() {
  const ua = navigator.userAgent || '';
  return /iPad|iPhone|iPod/.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
}

function getFileExtensionFromInfo(url, streamMeta) {
  const candidate = String(streamMeta?.name || url || '').split('?')[0].trim().toLowerCase();
  const match = candidate.match(/\.([a-z0-9]{2,5})$/);
  return match ? match[1] : '';
}

function canUseDirectPlay(url, streamMeta, probeInfo) {
  // iPhone / iPad Safari vždy používá nativní HLS (/api/stream/hls) kvůli PiP, AirPlay, zvuku a titulkům
  if (isIosDevice()) {
    return false;
  }

  const ext = getFileExtensionFromInfo(url, streamMeta);
  const isMp4Container = ext === 'mp4' || ext === 'm4v' || ext === 'mov';
  const isMkvOrAvi = ext === 'mkv' || ext === 'avi' || ext === 'wmv' || ext === 'flv';
  if (isMkvOrAvi) return false;

  if (probeInfo) {
    const vCodec = String(probeInfo.video_codec || '').toLowerCase();
    const audList = probeInfo.audio_streams || [];
    const singleAudio = audList.length <= 1;
    const aCodec = audList.length === 1 ? String(audList[0].codec || '').toLowerCase() : 'aac';
    const isH264 = vCodec === 'h264' || vCodec === 'avc' || vCodec === 'avc1' || vCodec === '';
    const isWebAudio = aCodec === 'aac' || aCodec === 'mp3' || aCodec === 'mp4a' || aCodec === '';
    return isMp4Container || (isH264 && isWebAudio && singleAudio);
  }

  if (isMp4Container && !streamMeta?.is_dolby && streamMeta?.codec_short !== 'HEVC') {
    return true;
  }
  return false;
}

function formatClock(totalSeconds) {
  const sec = Math.max(0, Math.floor(Number(totalSeconds) || 0));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) {
    return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  }
  return `${m}:${String(s).padStart(2, '0')}`;
}

function parseVttTimestamp(tsStr) {
  const parts = tsStr.trim().replace(',', '.').split(':');
  if (parts.length === 3) {
    return Number(parts[0]) * 3600 + Number(parts[1]) * 60 + Number(parts[2]);
  }
  if (parts.length === 2) {
    return Number(parts[0]) * 60 + Number(parts[1]);
  }
  return 0;
}

function parseVttCues(vttText) {
  const cues = [];
  const blocks = String(vttText || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').split(/\n\n+/);
  for (const blk of blocks) {
    const lines = blk.split('\n').filter(Boolean);
    const timeLineIdx = lines.findIndex(l => l.includes('-->'));
    if (timeLineIdx < 0) continue;
    const [startRaw, endRaw] = lines[timeLineIdx].split('-->');
    const start = parseVttTimestamp(startRaw);
    const end = parseVttTimestamp((endRaw || '').trim().split(/\s+/)[0]);
    const text = lines.slice(timeLineIdx + 1).join('\n').replace(/<[^>]+>/g, '').trim();
    if (text && end > start) {
      cues.push({ start, end, text });
    }
  }
  return cues;
}

function buildHlsMasterUrl(rawUrl, startSec, audioIdx, subId, sid) {
  const params = new URLSearchParams({
    url: rawUrl,
    start: String(Math.max(0, Math.floor(startSec || 0))),
    audio_index: String(audioIdx ?? -1),
    sub_id: subId || '',
    sid: sid || ''
  });
  return `/api/stream/hls?${params.toString()}`;
}

function buildDirectStreamUrl(rawUrl, startSec, audioIdx, sid) {
  const params = new URLSearchParams({
    url: rawUrl,
    start: String(Math.max(0, Math.floor(startSec || 0))),
    audio_index: String(Math.max(0, Number(audioIdx || 0))),
    sid: sid || ''
  });
  return `/api/stream?${params.toString()}`;
}

function getActualPlayerTime() {
  const video = document.getElementById('html5Video');
  const offset = playerState.isDirectPlay ? 0 : playerState.startOffset;
  const cur = offset + (Number(video.currentTime) || 0);
  if (playerState.totalDuration > 0) {
    return Math.min(playerState.totalDuration, Math.max(0, cur));
  }
  return Math.max(0, cur);
}

function showPlayerSpinner(show) {
  const el = document.getElementById('playerSpinner');
  if (el) el.classList.toggle('visible', Boolean(show));
}

function closeAllPlayerPopovers() {
  let closed = false;
  document.querySelectorAll('.nf-popover.open').forEach(p => {
    p.classList.remove('open');
    closed = true;
  });
  return closed;
}

function togglePlayerPopover(id) {
  const target = document.getElementById(id);
  if (!target) return;
  const wasOpen = target.classList.contains('open');
  closeAllPlayerPopovers();
  if (!wasOpen) {
    target.classList.add('open');
  }
  wakePlayerControls();
}

function wakePlayerControls() {
  const stage = document.getElementById('playerStage');
  if (!stage) return;
  stage.classList.remove('controls-hidden');
  clearTimeout(playerState.controlsHideTimer);
  const video = document.getElementById('html5Video');
  const anyPopoverOpen = Boolean(document.querySelector('.nf-popover.open'));
  if (playerState.active && !video.paused && !playerState.isDragging && !anyPopoverOpen) {
    playerState.controlsHideTimer = setTimeout(() => {
      stage.classList.add('controls-hidden');
    }, 3000);
  }
}

function updatePlayerPlayIcons() {
  const video = document.getElementById('html5Video');
  const btn = document.getElementById('barPlayBtn');
  if (!btn) return;
  btn.innerHTML = iconHtml(video.paused ? 'play' : 'pause');
  refreshIcons(btn);
}

function toggleTimeDisplayMode() {
  playerState.showTotalTime = !playerState.showTotalTime;
  updatePlayerTimelineUI();
  wakePlayerControls();
}

function updatePlayerTimelineUI() {
  const video = document.getElementById('html5Video');
  const total = playerState.totalDuration || Number(video.duration) || 0;
  if (playerState.isDirectPlay && Number(video.duration) > 0 && Number.isFinite(video.duration)) {
    playerState.totalDuration = video.duration;
  }

  const actual = playerState.isDragging
    ? playerState.dragRatio * total
    : getActualPlayerTime();

  const pct = total > 0 ? Math.min(100, Math.max(0, (actual / total) * 100)) : 0;
  document.getElementById('timelineFill').style.width = `${pct}%`;
  document.getElementById('timelineThumb').style.left = `${pct}%`;

  const readout = document.getElementById('playerTimeReadout');
  if (total > 0) {
    if (playerState.showTotalTime) {
      readout.textContent = `${formatClock(actual)} / ${formatClock(total)}`;
    } else {
      const remaining = Math.max(0, total - actual);
      readout.textContent = `-${formatClock(remaining)}`;
    }
  } else {
    readout.textContent = formatClock(actual);
  }

  if (total > 0 && video.buffered && video.buffered.length > 0) {
    const offset = playerState.isDirectPlay ? 0 : playerState.startOffset;
    const bufEnd = offset + video.buffered.end(video.buffered.length - 1);
    const bufPct = Math.min(100, Math.max(pct, (bufEnd / total) * 100));
    document.getElementById('timelineBuffered').style.width = `${bufPct}%`;
  } else {
    document.getElementById('timelineBuffered').style.width = '0%';
  }

  const subLayer = document.getElementById('playerSubtitlesLayer');
  if (subLayer) {
    if (!playerState.subsEnabled || !playerState.subCues.length) {
      subLayer.innerHTML = '';
    } else {
      const cue = playerState.subCues.find(c => actual >= c.start && actual <= c.end);
      subLayer.innerHTML = cue ? `<span class="player-subtitle-cue">${escapeHtml(cue.text)}</span>` : '';
    }
  }
}

function renderTracksPopover() {
  const pop = document.getElementById('tracksPopover');
  if (!pop) return;

  const video = document.getElementById('html5Video');
  let audioTracks = [];

  if (playerState.hls && Array.isArray(playerState.hls.audioTracks) && playerState.hls.audioTracks.length) {
    audioTracks = playerState.hls.audioTracks.map((t, idx) => ({
      id: idx,
      label: [t.lang ? t.lang.toUpperCase() : '', t.name].filter(Boolean).join(' • ') || `Stopa ${idx + 1}`,
      selected: playerState.hls.audioTrack === idx,
      mode: 'hls'
    }));
  } else if (video && video.audioTracks && video.audioTracks.length > 1) {
    audioTracks = Array.from(video.audioTracks).map((t, idx) => ({
      id: idx,
      label: [t.language ? t.language.toUpperCase() : '', t.label].filter(Boolean).join(' • ') || `Stopa ${idx + 1}`,
      selected: Boolean(t.enabled),
      mode: 'native'
    }));
  } else if (playerState.audioTracks.length) {
    audioTracks = playerState.audioTracks.map((a, idx) => ({
      id: a.index,
      label: [a.language ? a.language.toUpperCase() : `Stopa ${idx + 1}`, a.title, a.codec].filter(Boolean).join(' • '),
      selected: (playerState.audioIndex >= 0 ? playerState.audioIndex : 0) === a.index,
      mode: 'ffprobe'
    }));
  }

  const audioHtml = audioTracks.length
    ? `<div class="nf-popover-heading">Zvuková stopa</div>` + audioTracks.map(a =>
        `<button type="button" class="nf-popover-option ${a.selected ? 'selected' : ''}" onclick="selectPlayerAudioTrack(${a.id}, '${a.mode}')">${escapeHtml(a.label)}</button>`
      ).join('')
    : `<div class="nf-popover-heading">Zvuková stopa</div><button type="button" class="nf-popover-option selected">Výchozí (AAC)</button>`;

  const subHtml = `
    <div class="nf-popover-heading" style="margin-top:4px;">Titulky</div>
    ${playerState.subCues.length
      ? `<button type="button" class="nf-popover-option ${playerState.subsEnabled ? 'selected' : ''}" onclick="setSubtitlesEnabled(true)">Čeština / Slovenština</button>
         <button type="button" class="nf-popover-option ${!playerState.subsEnabled ? 'selected' : ''}" onclick="setSubtitlesEnabled(false)">Vypnuto</button>`
      : `<button type="button" class="nf-popover-option selected" onclick="closeAllPlayerPopovers()">Žádné externí titulky</button>`
    }
  `;
  pop.innerHTML = audioHtml + subHtml;
}

function renderQualityPopover() {
  const pop = document.getElementById('qualityPopover');
  if (!pop) return;
  const list = playerState.availableStreams || [];
  if (!list.length) {
    pop.innerHTML = `<div class="nf-popover-heading">Kvalita / Zdroj</div><button type="button" class="nf-popover-option selected">Aktivní stream</button>`;
    return;
  }
  const curIdent = playerState.streamMeta?.ident || '';
  pop.innerHTML = `<div class="nf-popover-heading">Přepnout kvalitu / stream</div>` + list.slice(0, 10).map((st, idx) => {
    const lbl = `${st.resolution} • ${st.language === 'CZ dabing' ? 'CZ' : st.language} • ${st.size_formatted}`;
    const isSel = st.ident === curIdent;
    return `<button type="button" class="nf-popover-option ${isSel ? 'selected' : ''}" onclick="switchPlayerStream(${idx})">${escapeHtml(lbl)}</button>`;
  }).join('');
}

function selectPlayerAudioTrack(trackId, mode) {
  closeAllPlayerPopovers();
  if (mode === 'hls' && playerState.hls) {
    playerState.hls.audioTrack = Number(trackId);
    renderTracksPopover();
    wakePlayerControls();
    return;
  }
  if (mode === 'native') {
    const video = document.getElementById('html5Video');
    if (video && video.audioTracks) {
      for (let i = 0; i < video.audioTracks.length; i++) {
        video.audioTracks[i].enabled = (i === Number(trackId));
      }
      renderTracksPopover();
      wakePlayerControls();
      return;
    }
  }
  const idxNum = Number(trackId) || 0;
  if (idxNum === playerState.audioIndex) return;
  playerState.audioIndex = idxNum;
  playerState.isDirectPlay = false;
  renderTracksPopover();
  seekStreamTo(getActualPlayerTime(), true);
}

function setSubtitlesEnabled(enabled) {
  playerState.subsEnabled = Boolean(enabled);
  const video = document.getElementById('html5Video');
  if (video && video.textTracks) {
    for (let i = 0; i < video.textTracks.length; i++) {
      video.textTracks[i].mode = (playerState.subsEnabled && !playerState.subCues.length) ? 'showing' : 'disabled';
    }
  }
  renderTracksPopover();
  updatePlayerTimelineUI();
  closeAllPlayerPopovers();
  wakePlayerControls();
}

function setPlaybackSpeed(rate) {
  const r = Number(rate) || 1;
  playerState.playbackRate = r;
  const video = document.getElementById('html5Video');
  video.playbackRate = r;
  document.getElementById('speedBtn').textContent = `${r}x`;
  document.querySelectorAll('#speedPopover .nf-popover-option').forEach(el => {
    el.classList.toggle('selected', Number(el.dataset.rate) === r);
  });
  closeAllPlayerPopovers();
  wakePlayerControls();
}

async function switchPlayerStream(idx) {
  const st = playerState.availableStreams[idx];
  const ctx = playerState.ctx;
  if (!st || !ctx) return;
  closeAllPlayerPopovers();
  if (st.ident === playerState.streamMeta?.ident) return;

  const curPos = getActualPlayerTime();
  showPlayerSpinner(true);
  stopActiveStreamRequest();

  try {
    const res = await apiFetch('/api/resolve_stream', {
      method: 'POST',
      body: JSON.stringify({
        stream: st,
        media_type: ctx.media_type || 'movie',
        tmdb_id: ctx.tmdb_id || '',
        imdb_id: ctx.imdb_id || '',
        title_cs: ctx.title_cs || '',
        title_orig: ctx.title_orig || ctx.title_cs || '',
        year: ctx.year || '',
        season: ctx.season ?? null,
        episode: ctx.episode ?? null
      })
    });
    if (!playerState.active) return;

    playerState.rawUrl = res.url;
    playerState.subId = res.sub_id || playerState.subId;
    playerState.subtitleUrl = res.subtitle_url || playerState.subtitleUrl;
    playerState.streamMeta = st;
    playerState.useDirectFallback = false;
    playerState.audioIndex = -1;
    playerState.audioTracks = [];

    let probeInfo = null;
    try {
      probeInfo = await apiFetch(`/api/video-info?url=${encodeURIComponent(res.url)}`);
    } catch {}
    if (!playerState.active) return;

    if (probeInfo?.duration > 0) playerState.totalDuration = probeInfo.duration;
    playerState.audioTracks = probeInfo?.audio_streams || [];
    playerState.isDirectPlay = canUseDirectPlay(res.url, st, probeInfo);

    updatePlayerHeaderMeta(probeInfo);
    renderTracksPopover();
    renderQualityPopover();

    if (playerState.isDirectPlay) {
      startDirectPlaySource(res.url, curPos);
    } else {
      seekStreamTo(curPos, true);
    }
  } catch (err) {
    showPlayerSpinner(false);
    showToast(err.message);
  }
}

function updatePlayerHeaderMeta(probeInfo = null) {
  const metaEl = document.getElementById('playerMetaInfo');
  if (!metaEl) return;
  const st = playerState.streamMeta;
  const resTag = probeInfo?.height ? `${probeInfo.height}p` : (st?.resolution || '');
  const codecTag = probeInfo?.video_codec ? probeInfo.video_codec.toUpperCase() : (st?.codec_short || 'H264');
  const hdrTag = st?.hdr_label || '';
  const modeTag = playerState.isDirectPlay ? 'Direct Play' : 'HLS';
  metaEl.textContent = [resTag, codecTag, hdrTag, modeTag].filter(Boolean).join(' • ');
}

function triggerSkipFeedback(dir) {
  const el = document.getElementById(dir < 0 ? 'skipFeedbackLeft' : 'skipFeedbackRight');
  if (!el) return;
  el.classList.add('show');
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.remove('show'), 550);
}

function destroyHlsInstance() {
  if (playerState.hls) {
    try {
      playerState.hls.destroy();
    } catch {}
    playerState.hls = null;
  }
}

function stopActiveStreamRequest() {
  if (!playerState.sid) return;
  const url = `/api/stream-stop?sid=${encodeURIComponent(playerState.sid)}`;
  fetch(url, { method: 'POST', keepalive: true }).catch(() => {});
}

function startDirectPlaySource(directUrl, startAtSec = 0) {
  const video = document.getElementById('html5Video');
  const token = ++playerState.seekToken;
  playerState.isDirectPlay = true;
  playerState.startOffset = 0;
  playerState.swappingSrc = true;
  showPlayerSpinner(true);
  destroyHlsInstance();

  video.src = directUrl;
  video.load();
  video.playbackRate = playerState.playbackRate;

  const seekTarget = Math.max(0, Math.floor(startAtSec || 0));
  if (seekTarget > 0) {
    const onMeta = () => {
      video.removeEventListener('loadedmetadata', onMeta);
      if (playerState.active && playerState.seekToken === token && playerState.isDirectPlay) {
        video.currentTime = seekTarget;
      }
    };
    video.addEventListener('loadedmetadata', onMeta);
  }
  video.play().catch(() => {});
}

function attachMediaSource(sourceUrl, isHls, token) {
  const video = document.getElementById('html5Video');
  destroyHlsInstance();

  if (isHls) {
    // iPhone / iPad Safari: nativní podpora HLS (.m3u8) v systémovém přehrávači (PiP + AirPlay + stopy)
    if (video.canPlayType('application/vnd.apple.mpegurl')) {
      video.src = sourceUrl;
      video.load();
      video.playbackRate = playerState.playbackRate;
      video.play().catch(() => {});
      return;
    }

    if (window.Hls && window.Hls.isSupported()) {
      const hls = new window.Hls({
        enableWorker: true,
        lowLatencyMode: false,
        maxBufferLength: 24,
        maxMaxBufferLength: 48
      });
      playerState.hls = hls;
      playerState.hlsFatalRetries = 0;
      hls.loadSource(sourceUrl);
      hls.attachMedia(video);

      hls.on(window.Hls.Events.MANIFEST_PARSED, () => {
        if (!playerState.active || playerState.seekToken !== token) return;
        playerState.swappingSrc = false;
        renderTracksPopover();
        video.playbackRate = playerState.playbackRate;
        video.play().catch(() => {});
      });

      hls.on(window.Hls.Events.AUDIO_TRACKS_UPDATED, () => {
        if (!playerState.active || playerState.seekToken !== token) return;
        renderTracksPopover();
      });

      hls.on(window.Hls.Events.ERROR, (_, data) => {
        if (!data || !data.fatal || !playerState.active || playerState.seekToken !== token) return;
        if (playerState.hlsFatalRetries < 1 && data.type === window.Hls.ErrorTypes.MEDIA_ERROR) {
          playerState.hlsFatalRetries += 1;
          hls.recoverMediaError();
          return;
        }
        destroyHlsInstance();
        playerState.useDirectFallback = true;
        const fbUrl = buildDirectStreamUrl(
          playerState.rawUrl,
          playerState.startOffset,
          Math.max(0, playerState.audioIndex),
          playerState.sid
        );
        video.src = fbUrl;
        video.load();
        video.play().catch(() => {});
      });
      return;
    }
  }

  video.src = sourceUrl;
  video.load();
  video.playbackRate = playerState.playbackRate;
  video.play().catch(() => {});
}

function seekStreamTo(newStartSec, forceRemux = false) {
  if (!playerState.active || !playerState.rawUrl) return;
  const video = document.getElementById('html5Video');
  const maxSec = playerState.totalDuration > 2 ? playerState.totalDuration - 2 : 999999;
  const targetSec = Math.max(0, Math.min(maxSec, Math.floor(newStartSec)));

  if (playerState.isDirectPlay && !forceRemux) {
    showPlayerSpinner(true);
    video.currentTime = targetSec;
    updatePlayerTimelineUI();
    wakePlayerControls();
    return;
  }

  if (!forceRemux && video.buffered && video.buffered.length > 0) {
    const localTarget = targetSec - playerState.startOffset;
    for (let i = 0; i < video.buffered.length; i++) {
      if (localTarget >= video.buffered.start(i) && localTarget <= video.buffered.end(i) - 0.5) {
        video.currentTime = localTarget;
        updatePlayerTimelineUI();
        wakePlayerControls();
        return;
      }
    }
  }

  const token = ++playerState.seekToken;
  playerState.isDirectPlay = false;
  playerState.swappingSrc = true;
  playerState.startOffset = targetSec;
  showPlayerSpinner(true);
  updatePlayerTimelineUI();

  video.pause();
  destroyHlsInstance();
  stopActiveStreamRequest();

  const nextUrl = playerState.useDirectFallback
    ? buildDirectStreamUrl(playerState.rawUrl, targetSec, Math.max(0, playerState.audioIndex), playerState.sid)
    : buildHlsMasterUrl(playerState.rawUrl, targetSec, playerState.audioIndex, playerState.subId, playerState.sid);

  attachMediaSource(nextUrl, !playerState.useDirectFallback, token);
  wakePlayerControls();
}

function togglePlayerPlay() {
  const video = document.getElementById('html5Video');
  if (!playerState.active) return;
  if (video.paused) video.play().catch(() => {});
  else video.pause();
  updatePlayerPlayIcons();
  wakePlayerControls();
}

function skipPlayer(deltaSec) {
  if (!playerState.active) return;
  triggerSkipFeedback(deltaSec);
  const target = getActualPlayerTime() + deltaSec;
  seekStreamTo(target, false);
}

function toggleMute() {
  const video = document.getElementById('html5Video');
  video.muted = !video.muted;
  const btn = document.getElementById('muteBtn');
  if (btn) {
    btn.innerHTML = iconHtml((video.muted || video.volume === 0) ? 'volume-x' : 'volume-2');
    refreshIcons(btn);
  }
  wakePlayerControls();
}

function setPlayerVolume(val) {
  const video = document.getElementById('html5Video');
  video.volume = Number(val);
  video.muted = Number(val) === 0;
  const btn = document.getElementById('muteBtn');
  if (btn) {
    btn.innerHTML = iconHtml(video.muted ? 'volume-x' : 'volume-2');
    refreshIcons(btn);
  }
  wakePlayerControls();
}

function togglePiP() {
  const video = document.getElementById('html5Video');
  if (!video) return;

  // 1. iOS Safari nativní Obraz v obraze (Picture-in-Picture)
  if (typeof video.webkitSetPresentationMode === 'function') {
    const canWebkitPip = typeof video.webkitSupportsPresentationMode !== 'function'
      || video.webkitSupportsPresentationMode('picture-in-picture');
    if (canWebkitPip) {
      try {
        const nextMode = video.webkitPresentationMode === 'picture-in-picture' ? 'inline' : 'picture-in-picture';
        video.webkitSetPresentationMode(nextMode);
        wakePlayerControls();
        return;
      } catch (err) {
        showToast('Spusťte nejprve video a zkuste Obraz v obraze znovu');
        return;
      }
    }
  }

  // 2. Standardní W3C Picture-in-Picture API (Chrome, Edge, macOS Safari)
  if (document.pictureInPictureElement) {
    document.exitPictureInPicture().catch(() => {});
  } else if (typeof video.requestPictureInPicture === 'function') {
    video.requestPictureInPicture().catch(() => {
      showToast('Obraz v obraze vyžaduje spuštěné video');
    });
  } else if (typeof video.webkitEnterFullscreen === 'function') {
    // Záložní iPhone iOS přehrávač se systémovou ikonou PiP
    video.webkitEnterFullscreen();
  } else {
    showToast('Obraz v obraze není v tomto prohlížeči podporován');
  }
  wakePlayerControls();
}

function triggerAirPlay() {
  const video = document.getElementById('html5Video');
  if (video && typeof video.webkitShowPlaybackTargetPicker === 'function') {
    video.webkitShowPlaybackTargetPicker();
  }
  wakePlayerControls();
}

function enterNativeIosFullscreen() {
  const video = document.getElementById('html5Video');
  if (video && typeof video.webkitEnterFullscreen === 'function') {
    try {
      video.webkitEnterFullscreen();
    } catch {
      showToast('Nativní iOS přehrávač bude dostupný po načtení videa');
    }
  }
  wakePlayerControls();
}

function togglePlayerFullscreen() {
  const overlay = document.getElementById('playerOverlay');
  const video = document.getElementById('html5Video');

  // Na iPhonu otevři přímo nativní iOS fullscreen přehrávač (má vlastní systémové PiP + AirPlay)
  if (isIosDevice() && typeof video.webkitEnterFullscreen === 'function') {
    enterNativeIosFullscreen();
    return;
  }

  if (!document.fullscreenElement && !document.webkitFullscreenElement) {
    if (overlay.requestFullscreen) {
      overlay.requestFullscreen().catch(() => {
        if (typeof video.webkitEnterFullscreen === 'function') video.webkitEnterFullscreen();
      });
    } else if (overlay.webkitRequestFullscreen) {
      overlay.webkitRequestFullscreen();
    } else if (typeof video.webkitEnterFullscreen === 'function') {
      video.webkitEnterFullscreen();
    }
  } else {
    if (document.exitFullscreen) document.exitFullscreen().catch(() => {});
    else if (document.webkitExitFullscreen) document.webkitExitFullscreen();
  }
  wakePlayerControls();
}

function stopActiveStreamBeacon() {
  if (!playerState.sid) return;
  const url = `/api/stream-stop?sid=${encodeURIComponent(playerState.sid)}`;
  if (navigator.sendBeacon) {
    navigator.sendBeacon(url);
  } else {
    fetch(url, { method: 'POST', keepalive: true }).catch(() => {});
  }
}

window.addEventListener('pagehide', () => {
  if (playerState.active) stopActiveStreamBeacon();
});

function launchWebPlayer({ url, subId = '', subtitleUrl = '', stream = null, streams = [], ctx }) {
  if (!url || !ctx) return;

  recordWatchHistory(ctx);

  const overlay = document.getElementById('playerOverlay');
  const video = document.getElementById('html5Video');
  const titleEl = document.getElementById('playerTitle');
  const resumeBanner = document.getElementById('resumeBanner');
  const airplayBtn = document.getElementById('airplayBtn');
  const pipBtn = document.getElementById('pipBtn');
  resumeBanner.style.display = 'none';
  closeAllPlayerPopovers();

  // Garantované iOS Safari atributy přímo na <video>
  video.setAttribute('playsinline', '');
  video.setAttribute('webkit-playsinline', '');
  video.setAttribute('x-webkit-airplay', 'allow');
  video.playsInline = true;

  const epTag = (ctx.media_type === 'tv' && ctx.season && ctx.episode)
    ? ` S${String(ctx.season).padStart(2, '0')}E${String(ctx.episode).padStart(2, '0')}`
    : '';
  titleEl.textContent = `${ctx.title_cs || ''}${epTag}`;

  playerState.active = true;
  playerState.rawUrl = url;
  playerState.subId = subId || '';
  playerState.subtitleUrl = subtitleUrl || '';
  playerState.sid = (crypto.randomUUID ? crypto.randomUUID() : `kp_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`);
  playerState.startOffset = 0;
  playerState.totalDuration = Number(ctx.duration || 0);
  playerState.streamMeta = stream;
  playerState.availableStreams = streams || [];
  playerState.useDirectFallback = false;
  playerState.audioIndex = -1;
  playerState.audioTracks = [];
  playerState.subCues = [];
  playerState.subsEnabled = true;
  playerState.playbackRate = 1;
  playerState.swappingSrc = true;
  playerState.seekToken = 1;
  playerState.hlsFatalRetries = 0;
  playerState.ctx = ctx;
  playerState.lastScrobbleState = '';

  const optimisticDirect = canUseDirectPlay(url, stream, null);
  playerState.isDirectPlay = optimisticDirect;

  if (airplayBtn) {
    airplayBtn.style.display = window.WebKitPlaybackTargetAvailabilityEvent ? 'inline-flex' : 'none';
  }
  if (pipBtn) {
    pipBtn.classList.remove('active');
  }

  document.getElementById('speedBtn').textContent = '1x';
  document.querySelectorAll('#speedPopover .nf-popover-option').forEach(el => {
    el.classList.toggle('selected', Number(el.dataset.rate) === 1);
  });
  document.getElementById('playerSubtitlesLayer').innerHTML = '';

  updatePlayerHeaderMeta();
  renderTracksPopover();
  renderQualityPopover();
  showPlayerSpinner(true);
  updatePlayerTimelineUI();
  overlay.classList.add('open');
  refreshIcons(overlay);
  wakePlayerControls();

  const currentSid = playerState.sid;

  // Na iPhone / iPad vždy HLS (/api/stream/hls); na ostatních Direct Play pokud je H264+AAC MP4
  if (optimisticDirect) {
    startDirectPlaySource(url, 0);
  } else {
    const hlsMasterUrl = buildHlsMasterUrl(url, 0, -1, playerState.subId, playerState.sid);
    attachMediaSource(hlsMasterUrl, true, playerState.seekToken);
  }

  if (subtitleUrl) {
    fetch(subtitleUrl)
      .then(r => r.ok ? r.text() : '')
      .then(vttText => {
        if (!playerState.active || playerState.sid !== currentSid || !vttText) return;
        playerState.subCues = parseVttCues(vttText);
        renderTracksPopover();
      }).catch(() => {});
  }

  apiFetch(`/api/video-info?url=${encodeURIComponent(url)}`)
    .then(info => {
      if (!playerState.active || playerState.sid !== currentSid) return;
      if (info.duration && info.duration > 0) {
        playerState.totalDuration = info.duration;
      }
      playerState.audioTracks = info.audio_streams || [];

      const shouldDirect = canUseDirectPlay(url, stream, info);
      if (playerState.isDirectPlay && !shouldDirect) {
        const curPos = getActualPlayerTime();
        playerState.isDirectPlay = false;
        updatePlayerHeaderMeta(info);
        renderTracksPopover();
        seekStreamTo(curPos, true);
        return;
      }

      if (!playerState.isDirectPlay && shouldDirect && getActualPlayerTime() < 3) {
        stopActiveStreamRequest();
        destroyHlsInstance();
        playerState.isDirectPlay = true;
        updatePlayerHeaderMeta(info);
        renderTracksPopover();
        startDirectPlaySource(url, getActualPlayerTime());
        return;
      }

      updatePlayerHeaderMeta(info);
      renderTracksPopover();
      updatePlayerTimelineUI();
    })
    .catch(() => {});

  if (state.traktSession?.access_token && state.settings.trakt_scrobble) {
    apiFetch('/api/trakt/playback_progress', {
      method: 'POST',
      body: JSON.stringify({ ctx, trakt_session: state.traktSession })
    }).then(res => {
      if (res.session) {
        state.traktSession = res.session;
        saveJson(STORAGE_KEYS.traktSession, state.traktSession);
      }
      if (playerState.active && playerState.sid === currentSid && res.progress && res.progress >= 3 && res.progress <= 85 && playerState.totalDuration > 30) {
        document.getElementById('resumeBannerText').textContent = `Pokračovat od ${Math.round(res.progress)} %?`;
        document.getElementById('resumeConfirmBtn').onclick = () => {
          const targetSec = (res.progress / 100) * playerState.totalDuration;
          resumeBanner.style.display = 'none';
          seekStreamTo(targetSec, false);
        };
        resumeBanner.style.display = 'flex';
      }
    }).catch(() => {});
  }
}

function sendHtml5Scrobble(action) {
  const ctx = playerState.ctx;
  if (!ctx || !state.traktSession?.access_token || !state.settings.trakt_scrobble) return;
  const total = playerState.totalDuration || 0;
  const actual = getActualPlayerTime();
  const pct = total > 0 ? Math.min(100, Math.max(0, (actual / total) * 100)) : 0;
  if (action === 'stop' && pct >= 80) {
    state.watchedKeys.add(`${ctx.media_type}:${ctx.tmdb_id}`);
    saveJson(STORAGE_KEYS.watchedKeys, Array.from(state.watchedKeys));
  }
  apiFetch('/api/trakt/scrobble', {
    method: 'POST',
    body: JSON.stringify({ action, ctx, progress: pct, trakt_session: state.traktSession })
  }).catch(() => {});
}

(function bindCustomPlayerEvents() {
  const video = document.getElementById('html5Video');
  const stage = document.getElementById('playerStage');
  const timelineWrap = document.getElementById('timelineWrap');
  const tooltip = document.getElementById('timelineTooltip');
  const pipBtn = document.getElementById('pipBtn');
  if (!video || !stage || !timelineWrap) return;

  stage.addEventListener('mousemove', wakePlayerControls, { passive: true });

  let lastTapTime = 0;
  let lastTapSide = '';
  let singleTapTimer = null;

  stage.addEventListener('click', (e) => {
    if (e.target !== stage && e.target !== video) return;
    if (closeAllPlayerPopovers()) return;
    const isTouch = e.pointerType === 'touch' || ('ontouchstart' in window && window.innerWidth <= 900);
    if (!isTouch) {
      if (stage.classList.contains('controls-hidden')) {
        wakePlayerControls();
      } else {
        togglePlayerPlay();
      }
    }
  });

  stage.addEventListener('touchend', (e) => {
    if (e.target !== stage && e.target !== video) return;
    if (closeAllPlayerPopovers()) return;
    const touch = e.changedTouches && e.changedTouches[0];
    if (!touch) return;

    const rect = stage.getBoundingClientRect();
    const relX = (touch.clientX - rect.left) / Math.max(1, rect.width);
    const side = relX < 0.34 ? 'left' : relX > 0.66 ? 'right' : 'center';
    const now = Date.now();

    if (side !== 'center' && side === lastTapSide && (now - lastTapTime) < 300) {
      clearTimeout(singleTapTimer);
      lastTapTime = 0;
      lastTapSide = '';
      skipPlayer(side === 'left' ? -10 : 10);
      return;
    }

    lastTapTime = now;
    lastTapSide = side;
    clearTimeout(singleTapTimer);
    singleTapTimer = setTimeout(() => {
      if (stage.classList.contains('controls-hidden')) {
        wakePlayerControls();
      } else {
        clearTimeout(playerState.controlsHideTimer);
        stage.classList.add('controls-hidden');
      }
    }, 260);
  });

  video.addEventListener('webkitpresentationmodechanged', () => {
    if (pipBtn) {
      pipBtn.classList.toggle('active', video.webkitPresentationMode === 'picture-in-picture');
    }
  });
  video.addEventListener('enterpictureinpicture', () => {
    if (pipBtn) pipBtn.classList.add('active');
  });
  video.addEventListener('leavepictureinpicture', () => {
    if (pipBtn) pipBtn.classList.remove('active');
  });

  video.addEventListener('loadstart', () => {
    if (playerState.active) showPlayerSpinner(true);
  });
  video.addEventListener('waiting', () => {
    if (playerState.active) showPlayerSpinner(true);
  });
  video.addEventListener('seeked', () => {
    if (playerState.active && playerState.isDirectPlay) {
      showPlayerSpinner(false);
    }
  });
  video.addEventListener('canplay', () => {
    playerState.swappingSrc = false;
    showPlayerSpinner(false);
    updatePlayerPlayIcons();
  });
  video.addEventListener('playing', () => {
    playerState.swappingSrc = false;
    showPlayerSpinner(false);
    updatePlayerPlayIcons();
    wakePlayerControls();
    if (playerState.lastScrobbleState !== 'start') {
      playerState.lastScrobbleState = 'start';
      sendHtml5Scrobble('start');
    }
  });
  video.addEventListener('pause', () => {
    updatePlayerPlayIcons();
    wakePlayerControls();
    if (!video.ended && !playerState.swappingSrc && playerState.lastScrobbleState === 'start') {
      playerState.lastScrobbleState = 'pause';
      sendHtml5Scrobble('pause');
    }
  });
  video.addEventListener('timeupdate', updatePlayerTimelineUI);
  video.addEventListener('progress', updatePlayerTimelineUI);
  video.addEventListener('ended', () => {
    if (playerState.totalDuration > 0 && getActualPlayerTime() >= playerState.totalDuration - 5) {
      playerState.lastScrobbleState = 'stop';
      sendHtml5Scrobble('stop');
    }
    updatePlayerPlayIcons();
  });
  video.addEventListener('error', () => {
    if (!playerState.active || playerState.swappingSrc) return;
    if (playerState.isDirectPlay) {
      const curPos = getActualPlayerTime();
      playerState.isDirectPlay = false;
      updatePlayerHeaderMeta();
      seekStreamTo(curPos, true);
      return;
    }
    if (!playerState.hls) {
      showPlayerSpinner(false);
      showToast('Stream byl přerušen nebo není podporován');
    }
  });

  function ratioFromPointer(clientX) {
    const rect = document.getElementById('timelineTrack').getBoundingClientRect();
    if (!rect.width) return 0;
    return Math.min(1, Math.max(0, (clientX - rect.left) / rect.width));
  }

  function updateHoverPreview(clientX) {
    const ratio = ratioFromPointer(clientX);
    const total = playerState.totalDuration || Number(video.duration) || 0;
    tooltip.style.left = `${ratio * 100}%`;
    tooltip.textContent = formatClock(ratio * total);
    return ratio;
  }

  timelineWrap.addEventListener('mousemove', (e) => {
    updateHoverPreview(e.clientX);
  });

  timelineWrap.addEventListener('mousedown', (e) => {
    e.preventDefault();
    playerState.isDragging = true;
    timelineWrap.classList.add('dragging');
    playerState.dragRatio = updateHoverPreview(e.clientX);
    updatePlayerTimelineUI();

    const onMove = (mv) => {
      playerState.dragRatio = updateHoverPreview(mv.clientX);
      updatePlayerTimelineUI();
    };
    const onUp = (up) => {
      document.removeEventListener('mousemove', onMove);
      document.removeEventListener('mouseup', onUp);
      const finalRatio = updateHoverPreview(up.clientX);
      playerState.isDragging = false;
      timelineWrap.classList.remove('dragging');
      const total = playerState.totalDuration || Number(video.duration) || 0;
      if (total > 0) {
        seekStreamTo(finalRatio * total, false);
      }
    };
    document.addEventListener('mousemove', onMove);
    document.addEventListener('mouseup', onUp);
  });

  timelineWrap.addEventListener('touchstart', (e) => {
    if (!e.touches.length) return;
    playerState.isDragging = true;
    timelineWrap.classList.add('dragging');
    playerState.dragRatio = updateHoverPreview(e.touches[0].clientX);
    updatePlayerTimelineUI();
    wakePlayerControls();
  }, { passive: true });

  timelineWrap.addEventListener('touchmove', (e) => {
    if (!playerState.isDragging || !e.touches.length) return;
    e.preventDefault();
    playerState.dragRatio = updateHoverPreview(e.touches[0].clientX);
    updatePlayerTimelineUI();
  }, { passive: false });

  timelineWrap.addEventListener('touchend', (e) => {
    if (!playerState.isDragging) return;
    const touch = e.changedTouches[0];
    const finalRatio = touch ? updateHoverPreview(touch.clientX) : playerState.dragRatio;
    playerState.isDragging = false;
    timelineWrap.classList.remove('dragging');
    const total = playerState.totalDuration || Number(video.duration) || 0;
    if (total > 0) {
      seekStreamTo(finalRatio * total, false);
    }
  });
})();

function closeHtml5Player() {
  const video = document.getElementById('html5Video');
  if (playerState.lastScrobbleState !== 'stop' && playerState.ctx) {
    sendHtml5Scrobble('stop');
  }
  playerState.active = false;
  playerState.isDirectPlay = false;
  playerState.swappingSrc = true;
  ++playerState.seekToken;
  destroyHlsInstance();
  stopActiveStreamBeacon();
  video.pause();
  video.removeAttribute('src');
  video.load();
  playerState.ctx = null;
  playerState.subCues = [];
  clearTimeout(playerState.controlsHideTimer);
  closeAllPlayerPopovers();
  document.getElementById('playerSubtitlesLayer').innerHTML = '';
  document.getElementById('playerOverlay').classList.remove('open');
  if (document.fullscreenElement) {
    document.exitFullscreen().catch(() => {});
  } else if (document.webkitFullscreenElement && document.webkitExitFullscreen) {
    document.webkitExitFullscreen();
  }
}