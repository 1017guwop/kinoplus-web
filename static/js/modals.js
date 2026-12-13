let _detailBestStreamUrl = '';

function openExternalPlayerApp(appKind) {
  const ctx = window._activeDetailItem;
  if (!ctx) return;

  if (_detailBestStreamUrl) {
    recordWatchHistory({ ...ctx, title_cs: ctx.title, title_orig: ctx.original_title });
    const target = appKind === 'infuse'
      ? `infuse://x-callback-url/play?url=${encodeURIComponent(_detailBestStreamUrl)}`
      : `vlc://${_detailBestStreamUrl}`;
    window.location.href = target;
    return;
  }

  showToast(`Připravuji odkaz pro ${appKind === 'infuse' ? 'Infuse' : 'VLC'}...`);
  resolveBestStreamForCtx({
    media_type: ctx.media_type || 'movie',
    tmdb_id: ctx.id || '',
    imdb_id: ctx.imdb_id || '',
    title_cs: ctx.title || '',
    title_orig: ctx.original_title || ctx.title || '',
    year: ctx.year || '',
    alt_titles: ctx.alt_titles || [],
    duration: ctx.duration || 0
  }, true).then(res => {
    if (!res?.url) return;
    _detailBestStreamUrl = res.url;
    recordWatchHistory({ ...ctx, title_cs: ctx.title, title_orig: ctx.original_title });
    const target = appKind === 'infuse'
      ? `infuse://x-callback-url/play?url=${encodeURIComponent(res.url)}`
      : `vlc://${res.url}`;
    window.location.href = target;
  }).catch(err => showToast(err.message));
}

async function resolveBestStreamForCtx(ctx, includeDoviPrefer4K = false) {
  const streamsRes = await apiFetch('/api/streams', {
    method: 'POST',
    body: JSON.stringify({
      media_type: ctx.media_type || 'movie',
      tmdb_id: ctx.tmdb_id || '',
      imdb_id: ctx.imdb_id || '',
      title_cs: ctx.title_cs || '',
      title_orig: ctx.title_orig || ctx.title_cs || '',
      year: ctx.year || '',
      season: ctx.season ?? null,
      episode: ctx.episode ?? null,
      alt_titles: ctx.alt_titles || [],
      duration: ctx.duration || 0
    })
  });
  const streams = streamsRes.streams || [];
  if (!streams.length) {
    throw new Error('Žádný odpovídající stream nebyl nalezen.');
  }

  let chosen = streams[0];
  if (includeDoviPrefer4K) {
    const nonKino = streams.filter(s => !s.is_kinorip);
    const uhd = nonKino.find(s => s.resolution === '4K');
    if (uhd) chosen = uhd;
  }

  const resolved = await apiFetch('/api/resolve_stream', {
    method: 'POST',
    body: JSON.stringify({
      stream: chosen,
      media_type: ctx.media_type || 'movie',
      tmdb_id: ctx.tmdb_id || '',
      imdb_id: streamsRes.imdb_id || ctx.imdb_id || '',
      title_cs: ctx.title_cs || '',
      title_orig: ctx.title_orig || ctx.title_cs || '',
      year: ctx.year || '',
      season: ctx.season ?? null,
      episode: ctx.episode ?? null
    })
  });
  return {
    ...resolved,
    stream: chosen,
    streams,
    imdb_id: streamsRes.imdb_id || ctx.imdb_id || '',
    duration: streamsRes.duration || ctx.duration || 0
  };
}

async function playBestDirectlyFromDetail() {
  const item = window._activeDetailItem;
  if (!item) return;
  const ctx = {
    media_type: item.media_type || 'movie',
    tmdb_id: item.id || '',
    imdb_id: item.imdb_id || '',
    title_cs: item.title || '',
    title_orig: item.original_title || item.title || '',
    year: item.year || '',
    poster: item.poster || '',
    fanart: item.fanart || '',
    landscape: item.landscape || '',
    clearlogo: item.clearlogo || '',
    duration: item.duration || 0,
    rating: item.rating || 0,
    is_upcoming: Boolean(item.is_upcoming),
    overview: item.overview || '',
    alt_titles: item.alt_titles || []
  };
  showToast('Hledám nejlepší stream...');
  try {
    const res = await resolveBestStreamForCtx(ctx, false);
    ctx.imdb_id = res.imdb_id;
    ctx.duration = res.duration;
    closeModal('detailModal');
    launchWebPlayer({
      url: res.url,
      subId: res.sub_id || '',
      subtitleUrl: res.subtitle_url || '',
      stream: res.stream,
      streams: res.streams,
      ctx
    });
  } catch (err) {
    showToast(err.message);
    openStreamSelector(ctx);
  }
}

async function openDetailModal(mediaType, tmdbId) {
  const box = document.getElementById('detailModalContent');
  _detailBestStreamUrl = '';
  state.activeDetailRef = { mediaType, tmdbId, title: '' };

  box.innerHTML = `
    <button type="button" class="modal-close" aria-label="Zavřít" onclick="closeModal('detailModal')">${iconHtml('x')}</button>
    <div class="spinner-wrap" style="padding:70px;"><div class="spinner"></div><span>Načítám detail titulu...</span></div>
  `;
  refreshIcons(box);
  openModal('detailModal');

  try {
    const res = await apiFetch(`/api/detail/${mediaType}/${tmdbId}`);
    const item = res.item;
    const seasons = res.seasons || [];
    const cast = res.cast || [];
    const crew = res.crew || [];
    const similar = res.similar || [];
    const trailerKey = res.trailer_key || '';
    const bgUrl = item.landscape || item.fanart || item.poster || '/static/fanart.jpg';
    const ratingHtml = formatCardRatingHtml(item);
    const durMin = item.duration ? `${Math.round(item.duration / 60)} min` : '';
    const inWl = isInWatchlist(item.media_type, item.id);
    const inFav = isInFavorites(item.media_type, item.id);

    state.activeDetailRef = { mediaType, tmdbId, title: item.title };
    registerCardBucket('detail_main', [item]);
    registerCardBucket('detail_similar', similar);

    box.innerHTML = `
      <button type="button" class="modal-close" aria-label="Zavřít" onclick="closeModal('detailModal')">${iconHtml('x')}</button>
      <div class="detail-hero">
        <img class="detail-bg" src="${escapeHtml(bgUrl)}" alt="${escapeHtml(item.title)}" onerror="this.src='/static/fanart.jpg'">
        <div class="detail-hero-scrim"></div>
        <div class="detail-hero-inner">
          ${item.clearlogo
            ? `<img class="hero-logo" style="max-height:84px;" src="${escapeHtml(item.clearlogo)}" alt="${escapeHtml(item.title)}">`
            : `<h2 class="hero-title" style="font-size:clamp(1.5rem,3vw,2.3rem);">${escapeHtml(item.title)}</h2>`
          }
          <div class="hero-actions">
            ${mediaType === 'movie'
              ? `<button type="button" class="btn-play" onclick="playBestDirectlyFromDetail()">${iconHtml('play')} Přehrát</button>`
              : `<button type="button" class="btn-play" onclick="playFirstEpisodeFromDetail(${item.id})">${iconHtml('play')} Přehrát S01E01</button>`
            }
            <button type="button" class="btn-secondary" onclick="quickPlayFromCache('detail_main', 0)">${iconHtml('layers')} Výběr zdroje / streamu</button>
            <button type="button" class="btn-secondary" id="detailWlBtn" onclick="toggleWatchlistFromDetail()">${iconHtml(inWl ? 'check' : 'plus')} ${inWl ? 'V seznamu' : 'Můj seznam'}</button>
            <button type="button" class="btn-secondary" id="detailFavBtn" onclick="toggleFavoriteFromDetail()">${iconHtml('heart')} ${inFav ? 'Oblíbené' : 'Oblíbit'}</button>
            ${trailerKey ? `<button type="button" class="btn-secondary" onclick="toggleTrailerFrame('${escapeHtml(trailerKey)}')">${iconHtml('film')} Trailer</button>` : ''}
          </div>
        </div>
      </div>
      <div class="detail-body">
        <div class="hero-meta">
          ${ratingHtml}
          ${item.year ? `<span>${escapeHtml(item.year)}</span>` : ''}
          ${durMin ? `<span>${durMin}</span>` : ''}
          ${(item.genres || []).map(g => `<span class="stream-tech-chip">${escapeHtml(g)}</span>`).join('')}
          ${renderLangPills(item.lang_tags)}
        </div>

        ${mediaType === 'movie' ? `
          <div class="external-links-bar" id="detailExternalLinks">
            <a class="chip-btn" id="detailInfuseLink" href="#" onclick="event.preventDefault(); openExternalPlayerApp('infuse')">${iconHtml('external-link')} Otevřít v Infuse</a>
            <a class="chip-btn" id="detailVlcLink" href="#" onclick="event.preventDefault(); openExternalPlayerApp('vlc')">${iconHtml('external-link')} Otevřít ve VLC</a>
          </div>
        ` : ''}

        <div id="trailerBox"></div>
        <p class="detail-overview">${escapeHtml(item.overview || 'Popis není k dispozici.')}</p>

        ${mediaType === 'tv' && seasons.length ? `
          <div>
            <div class="episodes-header">
              <h3 class="detail-sub-title" style="margin:0;">Epizody</h3>
              <select class="filter-select" id="seasonSelect" onchange="loadSeasonEpisodes(${item.id}, this.value)">
                ${seasons.map(s => `<option value="${s.season_number}">${escapeHtml(s.name)} (${s.episode_count} ep.)</option>`).join('')}
              </select>
            </div>
            <div class="episode-list" id="episodesListBox"><div class="spinner-wrap"><div class="spinner"></div><span>Načítám epizody...</span></div></div>
          </div>
        ` : ''}

        ${(cast.length || crew.length) ? `
          <div>
            <h3 class="detail-sub-title">Obsazení a tvůrci</h3>
            <div class="cast-strip">
              ${[...crew, ...cast].map(p => `
                <div class="cast-chip" onclick="openPersonModal(${p.id}, true)">
                  ${renderPersonAvatarHtml(p.name, p.profile)}
                  <div class="cast-chip-text">
                    <div class="cast-chip-name">${escapeHtml(p.name)}</div>
                    <div class="cast-chip-role">${escapeHtml(p.role || '')}</div>
                  </div>
                </div>
              `).join('')}
            </div>
          </div>
        ` : ''}

        ${similar.length ? `
          <div>
            <h3 class="detail-sub-title">Podobné tituly</h3>
            <div class="grid-16x9" style="grid-template-columns:repeat(auto-fill,minmax(210px,1fr));">
              ${similar.slice(0, 8).map((s, idx) => createCardHtml(s, idx, 'detail_similar')).join('')}
            </div>
          </div>
        ` : ''}
      </div>
    `;

    refreshIcons(box);
    window._activeDetailItem = item;
    window._activeDetailSeasons = seasons;

    if (mediaType === 'tv' && seasons.length) {
      loadSeasonEpisodes(item.id, seasons[0].season_number);
    } else if (mediaType === 'movie' && (state.settings.webshare_username || state.settings.prehrajto_email)) {
      resolveBestStreamForCtx({
        media_type: 'movie',
        tmdb_id: item.id,
        imdb_id: item.imdb_id || '',
        title_cs: item.title,
        title_orig: item.original_title || item.title,
        year: item.year || '',
        alt_titles: item.alt_titles || [],
        duration: item.duration || 0
      }, true).then(r => {
        if (!r?.url || !window._activeDetailItem || window._activeDetailItem.id !== item.id) return;
        _detailBestStreamUrl = r.url;
        const infEl = document.getElementById('detailInfuseLink');
        const vlcEl = document.getElementById('detailVlcLink');
        if (infEl) {
          infEl.href = `infuse://x-callback-url/play?url=${encodeURIComponent(r.url)}`;
          infEl.onclick = () => recordWatchHistory({ ...item, title_cs: item.title, title_orig: item.original_title });
        }
        if (vlcEl) {
          vlcEl.href = `vlc://${r.url}`;
          vlcEl.onclick = () => recordWatchHistory({ ...item, title_cs: item.title, title_orig: item.original_title });
        }
      }).catch(() => {});
    }
  } catch (err) {
    box.innerHTML = `<button type="button" class="modal-close" onclick="closeModal('detailModal')">${iconHtml('x')}</button><div class="empty-box" style="margin:40px;">${escapeHtml(err.message)}</div>`;
    refreshIcons(box);
  }
}

function toggleWatchlistFromDetail() {
  const it = window._activeDetailItem;
  if (!it) return;
  toggleWatchlistItem(it);
  const btn = document.getElementById('detailWlBtn');
  const inWl = isInWatchlist(it.media_type, it.id);
  if (btn) {
    btn.innerHTML = `${iconHtml(inWl ? 'check' : 'plus')} ${inWl ? 'V seznamu' : 'Můj seznam'}`;
    refreshIcons(btn);
  }
}

function toggleFavoriteFromDetail() {
  const it = window._activeDetailItem;
  if (!it) return;
  toggleFavoriteItem(it);
  const btn = document.getElementById('detailFavBtn');
  const inFav = isInFavorites(it.media_type, it.id);
  if (btn) {
    btn.innerHTML = `${iconHtml('heart')} ${inFav ? 'Oblíbené' : 'Oblíbit'}`;
    refreshIcons(btn);
  }
}

function toggleTrailerFrame(ytKey) {
  const box = document.getElementById('trailerBox');
  if (!box) return;
  if (box.innerHTML.trim()) {
    box.innerHTML = '';
    return;
  }
  box.innerHTML = `
    <div style="position:relative;padding-top:56.25%;border-radius:var(--radius-base);overflow:hidden;border:1px solid var(--border-subtle);">
      <iframe style="position:absolute;inset:0;width:100%;height:100%;border:0;" src="https://www.youtube.com/embed/${escapeHtml(ytKey)}?autoplay=1" allow="autoplay; encrypted-media" allowfullscreen></iframe>
    </div>
  `;
}

async function loadSeasonEpisodes(tvId, seasonNum) {
  const box = document.getElementById('episodesListBox');
  if (!box) return;
  box.innerHTML = `<div class="spinner-wrap"><div class="spinner"></div><span>Načítám epizody...</span></div>`;
  try {
    const res = await apiFetch(`/api/tv/${tvId}/season/${seasonNum}`);
    const eps = res.episodes || [];
    window._activeEpisodes = eps;
    const show = window._activeDetailItem || {};
    if (!eps.length) {
      box.innerHTML = `<div class="empty-box">Pro tuto sérii nebyly nalezeny žádné epizody.</div>`;
      return;
    }
    box.innerHTML = eps.map((ep, idx) => {
      const code = `S${String(ep.season).padStart(2, '0')}E${String(ep.episode).padStart(2, '0')}`;
      const watched = state.watchedEpisodes.has(`${tvId}:${ep.season}:${ep.episode}`);
      const thumb = ep.still || show.landscape || show.poster || '/static/fanart.jpg';
      return `
        <div class="episode-row" onclick="playEpisodeFromDetail(${idx})">
          <img class="episode-thumb" loading="lazy" src="${escapeHtml(thumb)}" alt="${escapeHtml(code)}" onerror="this.src='/static/fanart.jpg'">
          <div class="episode-info">
            <h4>${escapeHtml(code)} – ${escapeHtml(ep.name)} ${watched ? `<span class="watched-badge">${iconHtml('check')}</span>` : ''} ${ep.runtime_min ? `<span style="color:var(--text-muted);font-weight:500;">• ${ep.runtime_min} min</span>` : ''}</h4>
            <p>${escapeHtml(ep.overview || 'Popis epizody není k dispozici.')}</p>
          </div>
          <button type="button" class="btn-secondary" style="padding:8px 12px;" onclick="event.stopPropagation(); playEpisodeFromDetail(${idx})">${iconHtml('play')} Přehrát</button>
        </div>
      `;
    }).join('');
    refreshIcons(box);
  } catch (err) {
    box.innerHTML = `<div class="empty-box">${escapeHtml(err.message)}</div>`;
  }
}

function playEpisodeFromDetail(epIdx) {
  const show = window._activeDetailItem;
  const ep = (window._activeEpisodes || [])[epIdx];
  if (!show || !ep) return;
  openStreamSelector({
    media_type: 'tv',
    tmdb_id: show.id,
    imdb_id: show.imdb_id || '',
    title_cs: show.title,
    title_orig: show.original_title || show.title,
    year: show.year || '',
    season: ep.season,
    episode: ep.episode,
    episode_title: ep.name,
    poster: show.poster || '',
    fanart: show.fanart || '',
    landscape: ep.still || show.landscape || '',
    clearlogo: show.clearlogo || '',
    duration: ep.duration || show.duration || 0,
    rating: ep.rating || show.rating || 0,
    overview: ep.overview || show.overview || '',
    alt_titles: show.alt_titles || []
  });
}

function playFirstEpisodeFromDetail(tvId) {
  if (window._activeEpisodes?.length) {
    playEpisodeFromDetail(0);
  } else {
    const show = window._activeDetailItem || {};
    openStreamSelector({
      media_type: 'tv',
      tmdb_id: tvId,
      imdb_id: show.imdb_id || '',
      title_cs: show.title,
      title_orig: show.original_title || show.title,
      year: show.year || '',
      season: 1,
      episode: 1,
      episode_title: 'Epizoda 1',
      poster: show.poster || '',
      fanart: show.fanart || '',
      landscape: show.landscape || '',
      clearlogo: show.clearlogo || '',
      duration: show.duration || 0,
      alt_titles: show.alt_titles || []
    });
  }
}

function backFromPersonToFilm() {
  closeModal('personModal');
}

async function openPersonModal(personId, fromMovieDetail = false) {
  const box = document.getElementById('personModalContent');
  const backTitle = (fromMovieDetail && state.activeDetailRef?.title)
    ? `Zpět k ${state.activeDetailRef.title}`
    : 'Zpět k filmu';
  const backBtnHtml = (fromMovieDetail && state.activeDetailRef)
    ? `<button type="button" class="modal-back-btn" onclick="backFromPersonToFilm()">${iconHtml('arrow-left')} ${escapeHtml(backTitle)}</button>`
    : '';

  box.innerHTML = `
    ${backBtnHtml}
    <button type="button" class="modal-close" aria-label="Zavřít" onclick="closeModal('personModal')">${iconHtml('x')}</button>
    <div class="spinner-wrap" style="padding:70px;"><div class="spinner"></div><span>Načítám profil osobnosti...</span></div>
  `;
  refreshIcons(box);
  openModal('personModal');

  try {
    const p = await apiFetch(`/api/person/${personId}`);
    window._activePersonData = p;
    const bio = String(p.biography || '').trim();
    const isLongBio = bio.length > 210;

    box.innerHTML = `
      ${backBtnHtml}
      <button type="button" class="modal-close" aria-label="Zavřít" onclick="closeModal('personModal')">${iconHtml('x')}</button>
      <div class="detail-hero" style="height:230px;">
        <img class="detail-bg" src="${escapeHtml(p.fanart || '/static/fanart.jpg')}" alt="" onerror="this.src='/static/fanart.jpg'">
        <div class="detail-hero-scrim"></div>
        <div class="detail-hero-inner" style="flex-direction:row;align-items:flex-end;gap:16px;">
          <div style="width:92px;flex-shrink:0;border-radius:var(--radius-base);overflow:hidden;border:1px solid var(--border-strong);">
            ${renderPersonAvatarHtml(p.name, p.profile)}
          </div>
          <div>
            <h2 style="margin:0 0 4px;font-size:1.5rem;font-weight:800;">${escapeHtml(p.name)}</h2>
            <div style="font-size:0.84rem;color:var(--text-secondary);">
              ${[p.department, p.birthday ? 'Narození: ' + p.birthday : '', p.place_of_birth].filter(Boolean).map(escapeHtml).join(' • ')}
            </div>
          </div>
        </div>
      </div>
      <div class="detail-body">
        ${bio ? `
          <div style="display:flex;flex-direction:column;">
            <p class="detail-overview bio-text ${isLongBio ? 'clamped' : ''}" id="personBioText">${escapeHtml(bio)}</p>
            ${isLongBio ? `<button type="button" class="bio-toggle-btn" id="personBioToggle" onclick="togglePersonBio()">Zobrazit více</button>` : ''}
          </div>
        ` : ''}
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button type="button" class="chip-btn active" id="pTabKnown" onclick="renderPersonCreditsTab('known')">Nejznámější (${p.known.length})</button>
          <button type="button" class="chip-btn" id="pTabMovies" onclick="renderPersonCreditsTab('movies')">Filmy (${p.movies.length})</button>
          <button type="button" class="chip-btn" id="pTabTv" onclick="renderPersonCreditsTab('tv')">Seriály (${p.tv.length})</button>
        </div>
        <div id="personCreditsGrid"></div>
      </div>
    `;
    refreshIcons(box);
    renderPersonCreditsTab('known');
  } catch (err) {
    box.innerHTML = `${backBtnHtml}<button type="button" class="modal-close" onclick="closeModal('personModal')">${iconHtml('x')}</button><div class="empty-box" style="margin:40px;">${escapeHtml(err.message)}</div>`;
    refreshIcons(box);
  }
}

function togglePersonBio() {
  const el = document.getElementById('personBioText');
  const btn = document.getElementById('personBioToggle');
  if (!el || !btn) return;
  const clamped = el.classList.toggle('clamped');
  btn.textContent = clamped ? 'Zobrazit více' : 'Zobrazit méně';
}

function renderPersonCreditsTab(tab) {
  const p = window._activePersonData;
  if (!p) return;
  ['Known', 'Movies', 'Tv'].forEach(k => {
    const btn = document.getElementById(`pTab${k}`);
    if (btn) btn.classList.toggle('active', k.toLowerCase() === tab);
  });
  const items = p[tab] || [];
  registerCardBucket('person_credits', items);
  const grid = document.getElementById('personCreditsGrid');
  if (!items.length) {
    grid.innerHTML = `<div class="empty-box">Žádné tituly v této kategorii.</div>`;
    return;
  }
  grid.innerHTML = `
    <div class="grid-16x9" style="grid-template-columns:repeat(auto-fill,minmax(210px,1fr));">
      ${items.map((it, idx) => createCardHtml(it, idx, 'person_credits')).join('')}
    </div>
  `;
  refreshIcons(grid);
}

/* Stream Selector Modal */
async function openStreamSelector(ctx) {
  state.currentPlayCtx = ctx;
  state.currentStreams = [];
  const box = document.getElementById('streamModalContent');
  const epTag = (ctx.media_type === 'tv' && ctx.season && ctx.episode)
    ? ` – S${String(ctx.season).padStart(2, '0')}E${String(ctx.episode).padStart(2, '0')}`
    : (ctx.year ? ` (${ctx.year})` : '');

  box.innerHTML = `
    <button type="button" class="modal-close" aria-label="Zavřít" onclick="closeModal('streamModal')">${iconHtml('x')}</button>
    <div class="stream-header">
      <h2>Výběr zdroje / streamu</h2>
      <p>${escapeHtml(ctx.title_cs || '')}${escapeHtml(epTag)}</p>
    </div>
    <div class="stream-list" id="streamListContainer">
      <div class="spinner-wrap"><div class="spinner"></div><span>Hledám streamy na Webshare.cz a Přehraj.to...</span></div>
    </div>
  `;
  refreshIcons(box);
  openModal('streamModal');

  try {
    const res = await apiFetch('/api/streams', {
      method: 'POST',
      body: JSON.stringify({
        media_type: ctx.media_type || 'movie',
        tmdb_id: ctx.tmdb_id || '',
        imdb_id: ctx.imdb_id || '',
        title_cs: ctx.title_cs || '',
        title_orig: ctx.title_orig || ctx.title_cs || '',
        year: ctx.year || '',
        season: ctx.season ?? null,
        episode: ctx.episode ?? null,
        alt_titles: ctx.alt_titles || [],
        duration: ctx.duration || 0
      })
    });
    if (res.imdb_id && !ctx.imdb_id) ctx.imdb_id = res.imdb_id;
    if (res.duration && !ctx.duration) ctx.duration = res.duration;
    state.currentStreams = res.streams || [];
    renderStreamRows();
  } catch (err) {
    document.getElementById('streamListContainer').innerHTML = `
      <div class="empty-box">
        <p>${escapeHtml(err.message)}</p>
        <button type="button" class="btn-play" onclick="closeModal('streamModal'); openSettingsModal();">${iconHtml('settings')} Otevřít Nastavení</button>
      </div>
    `;
    refreshIcons(box);
  }
}

function streamLangBadge(lang) {
  if (lang === 'CZ dabing') return '<span class="lang-pill lang-cz">CZ</span>';
  if (lang === 'CZ+Tit' || lang === 'EN+Tit' || lang === 'CZ titulky') return '<span class="lang-pill lang-cztit">CZ+Tit</span>';
  if (lang === 'SK') return '<span class="lang-pill lang-sk">SK</span>';
  return '<span class="lang-pill lang-en">EN</span>';
}

function renderStreamRows() {
  const container = document.getElementById('streamListContainer');
  const streams = state.currentStreams;
  if (!streams.length) {
    container.innerHTML = `<div class="empty-box">Žádný odpovídající stream nebyl nalezen.</div>`;
    return;
  }
  container.innerHTML = streams.map((st, idx) => {
    const mbps = Number(st.bitrate_mbps || 0);
    const bitrateTxt = mbps >= 0.1 ? ` (${mbps.toFixed(1)} Mbit/s)` : '';
    const audioDetails = `${st.audio_short || 'EN'} • ${st.codec_short || 'H.264'}${st.is_dolby ? ' AC3' : ''} • ${st.source_short || 'WEB'}`;
    return `
      <div class="stream-item ${st.is_kinorip ? 'kinorip' : ''}" id="streamRow_${idx}" onclick="selectStreamRow(${idx})">
        <div class="stream-line1">
          ${st.is_kinorip ? '<span class="lang-pill lang-kinorip">KINORIP</span>' : ''}
          ${streamLangBadge(st.language)}
          <span class="stream-tech-chip">${escapeHtml(st.resolution)}</span>
          ${st.hdr_label ? `<span class="stream-tech-chip hdr">${escapeHtml(st.hdr_label)}</span>` : ''}
          <span class="stream-tech-chip">${escapeHtml(st.size_formatted)}${escapeHtml(bitrateTxt)}</span>
          <span class="stream-tech-chip">${escapeHtml(audioDetails)}</span>
        </div>
        <div class="stream-line2">${escapeHtml(st.name || st.clean_name)}</div>
        <div id="streamRowExpand_${idx}"></div>
      </div>
    `;
  }).join('');
}

async function selectStreamRow(idx) {
  const st = state.currentStreams[idx];
  const ctx = state.currentPlayCtx;
  if (!st || !ctx) return;

  document.querySelectorAll('.stream-item').forEach(el => el.classList.remove('active'));
  const row = document.getElementById(`streamRow_${idx}`);
  const expand = document.getElementById(`streamRowExpand_${idx}`);
  if (row) row.classList.add('active');
  if (expand.dataset.resolved === '1') return;

  expand.innerHTML = `<div class="spinner-wrap" style="padding:12px 0;"><div class="spinner"></div><span>Ověřuji VIP odkaz...</span></div>`;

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

    const directUrl = res.url;
    const subId = res.sub_id || '';
    const subUrl = res.subtitle_url || '';
    expand.dataset.resolved = '1';
    expand.dataset.url = directUrl;
    expand.dataset.subId = subId;
    expand.dataset.subUrl = subUrl;

    const infuseUrl = `infuse://x-callback-url/play?url=${encodeURIComponent(directUrl)}`;
    const vlcUrl = `vlc://${directUrl}`;
    const outplayerUrl = `outplayer://${directUrl}`;

    expand.innerHTML = `
      <div class="stream-actions-panel" onclick="event.stopPropagation()">
        <button type="button" class="stream-action-btn browser" onclick="launchStreamRowInPlayer(${idx})">${iconHtml('play')} Přehrát v prohlížeči</button>
        <a class="stream-action-btn primary" href="${escapeHtml(infuseUrl)}" onclick="onExternalLaunch()">${iconHtml('external-link')} Otevřít v Infuse</a>
        <a class="stream-action-btn" href="${escapeHtml(vlcUrl)}" onclick="onExternalLaunch()">${iconHtml('external-link')} Otevřít ve VLC</a>
        <a class="stream-action-btn" href="${escapeHtml(outplayerUrl)}" onclick="onExternalLaunch()">${iconHtml('external-link')} Outplayer</a>
        <button type="button" class="stream-action-btn" style="grid-column:span 2;" onclick="copyStreamLink(${idx})">${iconHtml('copy')} Kopírovat přímý odkaz</button>
      </div>
    `;
    refreshIcons(expand);
  } catch (err) {
    expand.innerHTML = `<div style="margin-top:10px;color:#FF6B6B;font-size:0.84rem;font-weight:600;">${escapeHtml(err.message)}</div>`;
  }
}

function launchStreamRowInPlayer(idx) {
  const expand = document.getElementById(`streamRowExpand_${idx}`);
  const st = state.currentStreams[idx];
  const ctx = state.currentPlayCtx;
  if (!expand?.dataset?.url || !st || !ctx) return;
  closeModal('streamModal');
  closeModal('detailModal');
  launchWebPlayer({
    url: expand.dataset.url,
    subId: expand.dataset.subId || '',
    subtitleUrl: expand.dataset.subUrl || '',
    stream: st,
    streams: state.currentStreams,
    ctx
  });
}

function onExternalLaunch() {
  if (state.currentPlayCtx) {
    recordWatchHistory(state.currentPlayCtx);
  }
}

async function copyStreamLink(idx) {
  const expand = document.getElementById(`streamRowExpand_${idx}`);
  const url = expand?.dataset?.url;
  if (!url) return;
  try {
    await navigator.clipboard.writeText(url);
    showToast('Přímý odkaz zkopírován do schránky');
  } catch {
    const ta = document.createElement('textarea');
    ta.value = url;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
    showToast('Přímý odkaz zkopírován do schránky');
  }
}

/* Settings Modal with Lucide Custom Switches */
function renderSwitchHtml(id, labelText, checked) {
  return `
    <label class="toggle-row" for="${id}">
      <span>${escapeHtml(labelText)}</span>
      <span class="kp-switch">
        <input id="${id}" type="checkbox" ${checked ? 'checked' : ''}>
        <span class="kp-switch-track"><span class="kp-switch-thumb"></span></span>
      </span>
    </label>
  `;
}

function openSettingsModal() {
  const s = state.settings;
  const traktName = state.traktSession?.username || '';
  const body = document.getElementById('settingsBody');
  body.innerHTML = `
    <form id="settingsForm" autocomplete="off" onsubmit="event.preventDefault();">
      <div style="display:flex;flex-direction:column;gap:18px;">
        <div class="settings-group">
          <h3>TMDB API (Katalog filmů a seriálů)</h3>
          <div class="form-field">
            <label>TMDB API klíč (v3 nebo Read Access Token)</label>
            <input class="form-input" id="set_tmdb_api_key" type="text" autocomplete="off" data-lpignore="true" value="${escapeHtml(s.tmdb_api_key)}" placeholder="Zadejte svůj TMDB API klíč">
          </div>
        </div>

        <div class="settings-group">
          <h3>Webshare.cz</h3>
          <div class="form-field">
            <label>Uživatelské jméno nebo e-mail</label>
            <input class="form-input" id="set_webshare_username" type="text" autocomplete="off" data-lpignore="true" value="${escapeHtml(s.webshare_username)}">
          </div>
          <div class="form-field">
            <label>Heslo</label>
            <input class="form-input kp-secret-field" id="set_webshare_password" type="password" autocomplete="new-password" data-lpignore="true" data-1p-ignore="true" disabled value="${escapeHtml(s.webshare_password)}">
          </div>
          <div class="settings-inline-actions">
            <button type="button" class="btn-secondary" style="padding:8px 14px;" onclick="verifyWebshareBtn()">${iconHtml('shield-check')} Ověřit Webshare VIP</button>
            <span class="status-note" id="wsStatusNote"></span>
          </div>
        </div>

        <div class="settings-group">
          <h3>Přehraj.to</h3>
          ${renderSwitchHtml('set_prehrajto_enabled', 'Povolit vyhledávání na Přehraj.to', s.prehrajto_enabled)}
          <div class="form-field">
            <label>E-mail k Přehraj.to</label>
            <input class="form-input" id="set_prehrajto_email" type="email" autocomplete="off" data-lpignore="true" value="${escapeHtml(s.prehrajto_email)}">
          </div>
          <div class="form-field">
            <label>Heslo k Přehraj.to</label>
            <input class="form-input kp-secret-field" id="set_prehrajto_password" type="password" autocomplete="new-password" data-lpignore="true" data-1p-ignore="true" disabled value="${escapeHtml(s.prehrajto_password)}">
          </div>
          <div class="settings-inline-actions">
            <button type="button" class="btn-secondary" style="padding:8px 14px;" onclick="verifyPrehrajtoBtn()">${iconHtml('shield-check')} Ověřit stav účtu / Premium</button>
            <span class="status-note" id="ptStatusNote"></span>
          </div>
        </div>

        <div class="settings-group">
          <h3>Přehrávání, Jazyk a Filtry</h3>
          <div class="form-field">
            <label>Preferovaný jazyk streamů</label>
            <select class="form-select" id="set_preferred_language">
              <option value="0" ${Number(s.preferred_language) === 0 ? 'selected' : ''}>Český dabing (CZ)</option>
              <option value="1" ${Number(s.preferred_language) === 1 ? 'selected' : ''}>Slovenský dabing (SK)</option>
              <option value="2" ${Number(s.preferred_language) === 2 ? 'selected' : ''}>Originál s titulky</option>
            </select>
          </div>
          <div class="form-field">
            <label>Preferovaná kvalita obrazu</label>
            <select class="form-select" id="set_preferred_quality">
              <option value="0" ${Number(s.preferred_quality) === 0 ? 'selected' : ''}>Auto (nejvyšší možná)</option>
              <option value="1" ${Number(s.preferred_quality) === 1 ? 'selected' : ''}>4K UHD</option>
              <option value="2" ${Number(s.preferred_quality) === 2 ? 'selected' : ''}>1080p Full HD</option>
              <option value="3" ${Number(s.preferred_quality) === 3 ? 'selected' : ''}>720p HD</option>
            </select>
          </div>
          ${renderSwitchHtml('set_filter_dovi', 'Skrýt Dolby Vision (DoVi)', s.filter_dovi)}
          ${renderSwitchHtml('set_filter_hdr', 'Skrýt HDR streamy', s.filter_hdr)}
        </div>

        <div class="settings-group">
          <h3>Titulky</h3>
          <div class="form-field">
            <label>Režim titulků pro vestavěný přehrávač</label>
            <select class="form-select" id="set_subtitle_mode">
              <option value="0" ${Number(s.subtitle_mode) === 0 ? 'selected' : ''}>Automaticky u cizojazyčných</option>
              <option value="1" ${Number(s.subtitle_mode) === 1 ? 'selected' : ''}>Vždy hledat CZ/SK titulky</option>
              <option value="2" ${Number(s.subtitle_mode) === 2 ? 'selected' : ''}>Vypnuto</option>
            </select>
          </div>
          ${renderSwitchHtml('set_prefer_cz_subs', 'Preferovat české titulky před slovenskými', s.prefer_cz_subs)}
          ${renderSwitchHtml('set_auto_bg_subtitles', 'Automaticky hledat titulky na pozadí', s.auto_bg_subtitles)}
        </div>

        <div class="settings-group">
          <h3>Trakt.tv &amp; MDBList</h3>
          <div class="form-field">
            <label>Trakt Client ID (nepovinné – výchozí je předvyplněno)</label>
            <input class="form-input" id="set_trakt_client_id" type="text" autocomplete="off" data-lpignore="true" value="${escapeHtml(s.trakt_client_id)}">
          </div>
          ${renderSwitchHtml('set_trakt_scrobble', 'Odesílat průběh přehrávání a zhlédnutí (Scrobbling)', s.trakt_scrobble)}
          <div class="settings-inline-actions" id="traktActionRow">
            ${traktName
              ? `<span style="color:var(--match-green);font-weight:700;">Propojeno: ${escapeHtml(traktName)}</span>
                 <button type="button" class="btn-secondary" style="padding:8px 14px;" onclick="syncTraktNow()">${iconHtml('refresh-cw')} Synchronizovat</button>
                 <button type="button" class="chip-btn" onclick="disconnectTrakt()">Odpojit</button>`
              : `<button type="button" class="btn-secondary" style="padding:8px 14px;" onclick="startTraktDeviceFlow()">${iconHtml('link')} Propojit s Trakt.tv</button>`
            }
          </div>
          <div id="traktDeviceBox"></div>
          <div class="form-field">
            <label>MDBList API klíč (volitelné)</label>
            <input class="form-input" id="set_mdblist_api_key" type="text" autocomplete="off" data-lpignore="true" value="${escapeHtml(s.mdblist_api_key)}">
          </div>
          <div class="form-field">
            <label>Vlastní veřejná MDBList URL</label>
            <input class="form-input" id="set_mdblist_custom_url" type="text" autocomplete="off" data-lpignore="true" value="${escapeHtml(s.mdblist_custom_url)}">
          </div>
        </div>

        <div class="settings-inline-actions" style="justify-content:space-between;">
          <button type="button" class="chip-btn" onclick="clearServerCacheBtn()">${iconHtml('trash-2')} Vymazat mezipaměť serveru</button>
          <button type="button" class="btn-play" onclick="saveSettingsFromModal()">${iconHtml('save')} Uložit nastavení</button>
        </div>
      </div>
    </form>
  `;
  refreshIcons(body);
  openModal('settingsModal');
  requestAnimationFrame(() => {
    document.querySelectorAll('#settingsForm .kp-secret-field').forEach(el => {
      el.disabled = false;
    });
  });
}

function collectSettingsFromInputs() {
  state.settings = {
    ...state.settings,
    tmdb_api_key: document.getElementById('set_tmdb_api_key').value.trim(),
    webshare_username: document.getElementById('set_webshare_username').value.trim(),
    webshare_password: document.getElementById('set_webshare_password').value,
    prehrajto_enabled: document.getElementById('set_prehrajto_enabled').checked,
    prehrajto_email: document.getElementById('set_prehrajto_email').value.trim(),
    prehrajto_password: document.getElementById('set_prehrajto_password').value,
    preferred_language: Number(document.getElementById('set_preferred_language').value),
    preferred_quality: Number(document.getElementById('set_preferred_quality').value),
    filter_dovi: document.getElementById('set_filter_dovi').checked,
    filter_hdr: document.getElementById('set_filter_hdr').checked,
    subtitle_mode: Number(document.getElementById('set_subtitle_mode').value),
    prefer_cz_subs: document.getElementById('set_prefer_cz_subs').checked,
    auto_bg_subtitles: document.getElementById('set_auto_bg_subtitles').checked,
    trakt_client_id: document.getElementById('set_trakt_client_id').value.trim(),
    trakt_scrobble: document.getElementById('set_trakt_scrobble').checked,
    mdblist_api_key: document.getElementById('set_mdblist_api_key').value.trim(),
    mdblist_custom_url: document.getElementById('set_mdblist_custom_url').value.trim()
  };
  saveJson(STORAGE_KEYS.settings, state.settings);
}

async function saveSettingsFromModal() {
  collectSettingsFromInputs();
  closeModal('settingsModal');
  state.meta = null;
  window.cachedHomeData = null;
  prefetchCache.clear();
  showToast('Nastavení bylo uloženo do prohlížeče');
  await navigate(state.view || 'home');
}

async function verifyWebshareBtn() {
  collectSettingsFromInputs();
  const note = document.getElementById('wsStatusNote');
  note.textContent = 'Ověřuji...';
  try {
    const res = await apiFetch('/api/verify_webshare', { method: 'POST' });
    note.style.color = res.vip ? '#46D369' : '#FACC15';
    note.textContent = `${res.username}: ${res.info}`;
  } catch (err) {
    note.style.color = '#FF6B6B';
    note.textContent = err.message;
  }
}

async function verifyPrehrajtoBtn() {
  collectSettingsFromInputs();
  const note = document.getElementById('ptStatusNote');
  note.textContent = 'Ověřuji...';
  try {
    const res = await apiFetch('/api/verify_prehrajto', { method: 'POST' });
    note.style.color = res.premium ? '#46D369' : (res.logged_in ? '#FACC15' : '#FF6B6B');
    note.textContent = res.info;
  } catch (err) {
    note.style.color = '#FF6B6B';
    note.textContent = err.message;
  }
}

async function clearServerCacheBtn() {
  try {
    await apiFetch('/api/clear_cache', { method: 'POST' });
    prefetchCache.clear();
    showToast('Mezipaměť serveru byla vymazána');
  } catch (err) {
    showToast(err.message);
  }
}

async function startTraktDeviceFlow() {
  collectSettingsFromInputs();
  const box = document.getElementById('traktDeviceBox');
  box.innerHTML = `<span class="status-note">Získávám aktivační kód...</span>`;
  try {
    const res = await apiFetch('/api/trakt/device_code', {
      method: 'POST',
      body: JSON.stringify({ client_id: state.settings.trakt_client_id })
    });
    const verifyUrl = res.verification_url || 'https://trakt.tv/activate';
    const intervalMs = Math.max(3, Number(res.interval || 5)) * 1000;
    box.innerHTML = `
      <div style="padding:12px;border-radius:var(--radius-base);background:rgba(255,255,255,0.06);border:1px solid var(--border-subtle);">
        <div style="font-size:0.86rem;margin-bottom:6px;">Otevřete <a href="${escapeHtml(verifyUrl)}" target="_blank" style="color:#60A5FA;text-decoration:underline;">${escapeHtml(verifyUrl)}</a> a zadejte kód:</div>
        <div style="font-size:1.45rem;font-weight:800;letter-spacing:0.12em;color:#46D369;">${escapeHtml(res.user_code)}</div>
        <div style="font-size:0.78rem;color:var(--text-secondary);margin-top:4px;">Čekám na potvrzení autorizace...</div>
      </div>
    `;
    if (state.traktPollTimer) clearInterval(state.traktPollTimer);
    state.traktPollTimer = setInterval(async () => {
      try {
        const tokRes = await apiFetch('/api/trakt/device_token', {
          method: 'POST',
          body: JSON.stringify({ device_code: res.device_code, client_id: state.settings.trakt_client_id })
        });
        if (tokRes.authorized && tokRes.session) {
          clearInterval(state.traktPollTimer);
          state.traktPollTimer = null;
          state.traktSession = tokRes.session;
          saveJson(STORAGE_KEYS.traktSession, state.traktSession);
          showToast(`Trakt.tv propojeno (${tokRes.session.username})`);
          openSettingsModal();
          syncTraktNow();
        }
      } catch {}
    }, intervalMs);
  } catch (err) {
    box.innerHTML = `<span style="color:#FF6B6B;font-size:0.84rem;">${escapeHtml(err.message)}</span>`;
  }
}

function disconnectTrakt() {
  state.traktSession = null;
  saveJson(STORAGE_KEYS.traktSession, null);
  openSettingsModal();
  showToast('Účet Trakt.tv odpojen');
}

async function syncTraktNow() {
  if (!state.traktSession?.access_token) return;
  try {
    const res = await apiFetch('/api/trakt/sync', {
      method: 'POST',
      body: JSON.stringify({ trakt_session: state.traktSession, watchlist: state.watchlist })
    });
    if (res.session) {
      state.traktSession = res.session;
      saveJson(STORAGE_KEYS.traktSession, state.traktSession);
    }
    state.watchedKeys = new Set(res.watched_keys || []);
    state.watchedEpisodes = new Set(res.watched_episodes || []);
    saveJson(STORAGE_KEYS.watchedKeys, Array.from(state.watchedKeys));
    saveJson(STORAGE_KEYS.watchedEpisodes, Array.from(state.watchedEpisodes));

    const pulled = res.pulled_watchlist || [];
    if (pulled.length) {
      const existing = new Set(state.watchlist.map(it => `${it.media_type}:${it.id}`));
      const merged = [...pulled.filter(it => !existing.has(`${it.media_type}:${it.id}`)), ...state.watchlist];
      state.watchlist = merged;
      saveJson(STORAGE_KEYS.watchlist, state.watchlist);
    }
    showToast('Synchronizace Trakt.tv dokončena');
    if (state.view === 'home' && window.cachedHomeData) window.renderHomeView(window.cachedHomeData);
    if (state.view === 'mylist') window.renderMyListView();
  } catch (err) {
    showToast(`Trakt sync: ${err.message}`);
  }
}