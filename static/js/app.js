window.cachedHomeData = null;
let cachedDubbedHomeRow = [];

window.addEventListener('scroll', () => {
  const nav = document.getElementById('navbar');
  if (!nav) return;
  if (window.scrollY > 20) nav.classList.add('scrolled');
  else nav.classList.remove('scrolled');
}, { passive: true });

document.addEventListener('keydown', (e) => {
  const player = document.getElementById('playerOverlay');
  if (player && player.classList.contains('open')) {
    if (e.key === 'Escape') {
      if (closeAllPlayerPopovers()) return;
      closeHtml5Player();
      return;
    }
    if (e.key === ' ') {
      e.preventDefault();
      togglePlayerPlay();
      return;
    }
    if (e.key === 'ArrowLeft') {
      e.preventDefault();
      skipPlayer(-10);
      return;
    }
    if (e.key === 'ArrowRight') {
      e.preventDefault();
      skipPlayer(10);
      return;
    }
    if (e.key === 'f' || e.key === 'F') {
      e.preventDefault();
      togglePlayerFullscreen();
      return;
    }
    if (e.key === 'm' || e.key === 'M') {
      e.preventDefault();
      toggleMute();
      return;
    }
  }
  if (e.key === 'Escape') {
    const openModals = Array.from(document.querySelectorAll('.modal-backdrop.open'));
    if (openModals.length) {
      closeModal(openModals[openModals.length - 1].id);
    }
  }
});

function setActiveNav(view) {
  state.view = view;
  document.querySelectorAll('.nav-pill, .mobile-tab').forEach(el => {
    el.classList.toggle('active', el.dataset.view === view);
  });
}

async function navigate(view) {
  clearPageObservers();
  setActiveNav(view);
  const drawer = document.getElementById('searchDrawer');
  if (drawer) drawer.classList.remove('open');
  window.scrollTo({ top: 0, behavior: 'smooth' });
  if (view === 'home') await loadHomeView();
  else if (view === 'movies') await loadCatalogPage('movie');
  else if (view === 'tv') await loadCatalogPage('tv');
  else if (view === 'dubbed') await loadDubbedView();
  else if (view === 'csfd') await loadCsfdView();
  else if (view === 'genres') await loadGenresView();
  else if (view === 'mylist') renderMyListView();
}

async function ensureMetaLoaded() {
  if (state.meta) return state.meta;
  try {
    state.meta = await apiFetch('/api/catalog?section=meta');
  } catch {
    state.meta = { genres_movie: [], genres_tv: [], countries: [], years: [], streaming_services: [], collections: [], mdblist_presets: [] };
  }
  return state.meta;
}

/* =====================================================================
   Mobile Netflix Category Pills & Genre Bottom-Sheet
   ===================================================================== */
function buildMobileHomePillsHtml() {
  return `
    <div class="mobile-home-spacer">
      <div class="mobile-home-pills" id="mobileHomePills">
        <button type="button" class="chip-btn" onclick="navigate('movies')">Filmy</button>
        <button type="button" class="chip-btn" onclick="navigate('tv')">Seriály</button>
        <button type="button" class="chip-btn" onclick="navigate('dubbed')">Novinky dabované</button>
        <button type="button" class="chip-btn" onclick="navigate('csfd')">ČSFD tipy</button>
        <button type="button" class="chip-btn" onclick="openMobileGenrePicker()">
          <span>Žánry</span>
          ${iconHtml('chevron-down')}
        </button>
      </div>
    </div>
  `;
}

async function openMobileGenrePicker(mediaType = 'movie') {
  const box = document.getElementById('genreModalContent');
  box.innerHTML = `
    <button type="button" class="modal-close" aria-label="Zavřít" onclick="closeModal('genreModal')">${iconHtml('x')}</button>
    <div class="stream-header">
      <h2>Vyberte žánr</h2>
      <div style="display:flex;gap:8px;margin-top:10px;">
        <button type="button" class="chip-btn ${mediaType === 'movie' ? 'active' : ''}" onclick="openMobileGenrePicker('movie')">Filmy</button>
        <button type="button" class="chip-btn ${mediaType === 'tv' ? 'active' : ''}" onclick="openMobileGenrePicker('tv')">Seriály</button>
      </div>
    </div>
    <div class="spinner-wrap"><div class="spinner"></div><span>Načítám žánry...</span></div>
  `;
  refreshIcons(box);
  openModal('genreModal');

  const meta = await ensureMetaLoaded();
  const genres = mediaType === 'tv' ? (meta.genres_tv || []) : (meta.genres_movie || []);
  const gridHtml = genres.length
    ? `<div class="genre-sheet-grid">${genres.map(g =>
        `<button type="button" class="genre-sheet-btn" onclick="pickMobileGenre('${mediaType}', '${g.id}')">${escapeHtml(g.name)}</button>`
      ).join('')}</div>`
    : `<div class="empty-box" style="margin:20px;">Zadejte TMDB API klíč v Nastavení.</div>`;

  box.innerHTML = `
    <button type="button" class="modal-close" aria-label="Zavřít" onclick="closeModal('genreModal')">${iconHtml('x')}</button>
    <div class="stream-header">
      <h2>Vyberte žánr</h2>
      <div style="display:flex;gap:8px;margin-top:10px;">
        <button type="button" class="chip-btn ${mediaType === 'movie' ? 'active' : ''}" onclick="openMobileGenrePicker('movie')">Filmy</button>
        <button type="button" class="chip-btn ${mediaType === 'tv' ? 'active' : ''}" onclick="openMobileGenrePicker('tv')">Seriály</button>
      </div>
    </div>
    <div style="max-height:66vh;overflow-y:auto;">${gridHtml}</div>
  `;
  refreshIcons(box);
}

async function pickMobileGenre(mediaType, genreId) {
  closeModal('genreModal');
  state.genresMediaType = mediaType;
  state.selectedGenreId = String(genreId);
  state.genresPage = 1;
  setActiveNav('genres');
  await loadGenresView();
}

/* =====================================================================
   Home View
   ===================================================================== */
async function loadHomeView() {
  const root = document.getElementById('appRoot');
  if (!window.cachedHomeData) {
    root.innerHTML = `${buildMobileHomePillsHtml()}<div class="spinner-wrap" style="padding-top:120px;"><div class="spinner"></div><span>Načítám KinoPlus...</span></div>`;
    refreshIcons(root);
  }
  try {
    const data = await apiFetch('/api/home');
    window.cachedHomeData = data;
    renderHomeView(data);

    const r = data.rows || {};
    const probePool = [...(r.trending || []).slice(0, 8), ...(r.new_releases || []).slice(0, 8), ...(r.popular_movies || []).slice(0, 6)];
    enrichVisibleBadges(probePool);

    if (state.settings.tmdb_api_key && state.settings.webshare_username && state.settings.webshare_password) {
      apiFetch('/api/catalog?section=tmdb_feed&media_type=movie&feed=new_dubbed&page=1&tmdb_page=1')
        .then(dubRes => {
          cachedDubbedHomeRow = dubRes.items || [];
          if (state.view === 'home' && cachedDubbedHomeRow.length) {
            renderHomeView(window.cachedHomeData);
          }
        }).catch(() => {});
    }
  } catch (err) {
    root.innerHTML = `${buildMobileHomePillsHtml()}<div class="page-section"><div class="empty-box"><h3>Chyba načítání</h3><p>${escapeHtml(err.message)}</p><button type="button" class="btn-play" onclick="openSettingsModal()">${iconHtml('settings')} Otevřít Nastavení</button></div></div>`;
    refreshIcons(root);
  }
}

function renderHomeView(data) {
  clearPageObservers();
  const root = document.getElementById('appRoot');
  const hero = data?.hero;
  const rows = data?.rows || {};
  const isMobile = window.innerWidth <= 768;
  let heroHtml = '';

  if (data?.needs_tmdb_key) {
    heroHtml = `
      <section class="hero-section">
        <div class="hero-card">
          <img class="hero-bg" src="/static/fanart.jpg" alt="KinoPlus">
          <div class="hero-scrim"></div>
          <div class="hero-content">
            <div class="hero-kicker"><span class="top10-badge">VÍTEJTE</span><span class="hero-kicker-text">KinoPlus Web</span></div>
            <h1 class="hero-title">Nastavte si svůj KinoPlus</h1>
            <p class="hero-overview">Pro zobrazení filmů, seriálů a streamů zadejte v Nastavení svůj TMDB API klíč a přihlašovací údaje k Webshare.cz (případně Přehraj.to).</p>
            <div class="hero-actions">
              <button type="button" class="btn-play" onclick="openSettingsModal()">${iconHtml('settings')} Otevřít Nastavení</button>
            </div>
          </div>
        </div>
      </section>
    `;
  } else if (hero) {
    const bgUrl = isMobile
      ? (hero.poster || hero.landscape || hero.fanart || '/static/fanart.jpg')
      : (hero.landscape || hero.fanart || hero.poster || '/static/fanart.jpg');
    const ratingHtml = formatCardRatingHtml(hero);
    const durMin = hero.duration ? `${Math.round(hero.duration / 60)} min` : '';
    const inWl = isInWatchlist(hero.media_type, hero.id);
    registerCardBucket('hero_item', [hero]);
    heroHtml = `
      <section class="hero-section">
        <div class="hero-card" onclick="openDetailModal('${escapeHtml(hero.media_type)}', ${hero.id})">
          <img class="hero-bg" src="${escapeHtml(bgUrl)}" alt="${escapeHtml(hero.title)}" onerror="this.src='/static/fanart.jpg'">
          <div class="hero-scrim"></div>
          <div class="hero-content">
            <div class="hero-kicker">
              <span class="top10-badge">TOP 10</span>
              <span class="hero-kicker-text">Právě letí na KinoPlus</span>
              ${renderLangPills(hero.lang_tags)}
            </div>
            ${hero.clearlogo
              ? `<img class="hero-logo" src="${escapeHtml(hero.clearlogo)}" alt="${escapeHtml(hero.title)}">`
              : `<h1 class="hero-title">${escapeHtml(hero.title)}</h1>`
            }
            <div class="hero-meta">
              ${ratingHtml}
              ${hero.year ? `<span>${escapeHtml(hero.year)}</span>` : ''}
              ${durMin ? `<span>• ${durMin}</span>` : ''}
              ${(hero.genres || []).slice(0, 3).map(g => `<span>• ${escapeHtml(g)}</span>`).join(' ')}
            </div>
            <p class="hero-overview">${escapeHtml(hero.overview || '')}</p>
            <div class="hero-actions" onclick="event.stopPropagation()">
              <button type="button" class="btn-play" onclick="quickPlayFromCache('hero_item', 0)">${iconHtml('play')} Přehrát</button>
              <button type="button" class="btn-secondary" onclick="quickToggleWatchlist('hero_item', 0)">${iconHtml(inWl ? 'check' : 'plus')} ${inWl ? 'V seznamu' : 'Můj seznam'}</button>
              ${!isMobile ? `<button type="button" class="btn-secondary" onclick="openDetailModal('${escapeHtml(hero.media_type)}', ${hero.id})">${iconHtml('info')} Více informací</button>` : ''}
            </div>
          </div>
        </div>
      </section>
    `;
  }

  const rowsHtml = [
    buildCarouselRowHtml('Právě letí', rows.trending || [], 'home_trending'),
    buildCarouselRowHtml('Můj seznam', state.watchlist, 'home_watchlist', "navigate('mylist')"),
    buildCarouselRowHtml('Novinky', rows.new_releases || [], 'home_new'),
    buildCarouselRowHtml('Novinky dabované', cachedDubbedHomeRow, 'home_dubbed', "navigate('dubbed')"),
    buildCarouselRowHtml('Ještě jednou', state.history, 'home_history', "navigate('mylist')"),
    buildCarouselRowHtml('Populární filmy', rows.popular_movies || [], 'home_pop_mov', "navigate('movies')"),
    buildCarouselRowHtml('Populární seriály', rows.popular_tv || [], 'home_pop_tv', "navigate('tv')"),
    buildCarouselRowHtml('ČSFD TV tipy dne', rows.csfd_tips || [], 'home_csfd', "navigate('csfd')")
  ].join('');

  root.innerHTML = `${buildMobileHomePillsHtml()}${heroHtml}<div class="rows-container">${rowsHtml}</div>`;
  refreshIcons(root);
  initAllCarouselArrows();
}
window.renderHomeView = renderHomeView;

/* =====================================================================
   Catalog Pages (Filmy / Seriály)
   ===================================================================== */
function buildCatalogUrl(pageNum, tmdbPageNum) {
  const cs = state.catalogState;
  const params = new URLSearchParams({
    section: cs.section,
    media_type: cs.media_type,
    feed: cs.feed,
    page: String(pageNum),
    tmdb_page: String(tmdbPageNum),
    genre_id: cs.genre_id || '',
    country: cs.country || '',
    year: cs.year || '',
    decade: cs.decade || '',
    christmas: cs.christmas ? 'true' : 'false',
    service_id: cs.service_id || '',
    service_mode: cs.service_mode || 'movie',
    col_id: cs.col_id || ''
  });
  return `/api/catalog?${params.toString()}`;
}

async function loadCatalogPage(mediaType) {
  const meta = await ensureMetaLoaded();
  state.catalogState = {
    ...state.catalogState,
    section: 'tmdb_feed',
    media_type: mediaType,
    feed: 'popular',
    page: 1,
    tmdb_page: 1,
    genre_id: '',
    country: '',
    year: '',
    decade: '',
    christmas: false,
    service_id: '',
    col_id: '',
    items: [],
    has_next: false,
    next_tmdb_page: 1
  };
  renderCatalogShell(meta);
  await fetchCatalogItems(false);
}

function renderCatalogShell(meta) {
  const cs = state.catalogState;
  const isTv = cs.media_type === 'tv';
  const genres = isTv ? (meta.genres_tv || []) : (meta.genres_movie || []);
  const feeds = [
    { id: 'popular', label: 'Populární' },
    { id: 'new_releases', label: 'Novinky' },
    { id: 'new_dubbed', label: 'Novinky dabované' },
    ...(isTv ? [{ id: 'on_the_air', label: 'Právě vysílané' }] : []),
    { id: 'trending', label: 'Trendy' },
    { id: 'top_rated', label: 'Nejlépe hodnocené' },
    { id: 'cz_sk', label: 'České a slovenské' },
    { id: 'kids', label: 'Pro děti' }
  ];

  const root = document.getElementById('appRoot');
  root.innerHTML = `
    <section class="page-section">
      <div class="page-header">
        <h1 class="page-title">${isTv ? 'Seriály' : 'Filmy'}</h1>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <select class="filter-select" id="catGenreSel" onchange="applyCatalogFilter('genre', this.value)">
            <option value="">Všechny žánry</option>
            ${genres.map(g => `<option value="${g.id}" ${String(cs.genre_id)===String(g.id)?'selected':''}>${escapeHtml(g.name)}</option>`).join('')}
          </select>
          <select class="filter-select" id="catYearSel" onchange="applyCatalogFilter('year', this.value)">
            <option value="">Rok vydání</option>
            ${(meta.years || []).map(y => `<option value="${escapeHtml(y)}" ${(cs.year===y||cs.decade===y)?'selected':''}>${escapeHtml(y)}</option>`).join('')}
          </select>
          <select class="filter-select" id="catCountrySel" onchange="applyCatalogFilter('country', this.value)">
            <option value="">Země původu</option>
            ${(meta.countries || []).map(c => `<option value="${escapeHtml(c.code)}" ${cs.country===c.code?'selected':''}>${escapeHtml(c.name)}</option>`).join('')}
          </select>
          <select class="filter-select" id="catStreamSel" onchange="applyCatalogFilter('streaming', this.value)">
            <option value="">Streamovací služby</option>
            ${(meta.streaming_services || []).map(s => `<option value="${escapeHtml(s.id)}" ${cs.service_id===s.id?'selected':''}>${escapeHtml(s.name)}</option>`).join('')}
          </select>
          ${!isTv ? `
            <select class="filter-select" id="catColSel" onchange="applyCatalogFilter('collection', this.value)">
              <option value="">Filmové série</option>
              ${(meta.collections || []).map(c => `<option value="${c.id}" ${String(cs.col_id)===String(c.id)?'selected':''}>${escapeHtml(c.name)}</option>`).join('')}
            </select>
          ` : ''}
        </div>
      </div>
      <div class="filter-strip">
        ${feeds.map(f => `<button type="button" class="chip-btn ${cs.section === 'tmdb_feed' && cs.feed === f.id && !cs.christmas ? 'active' : ''}" onclick="switchCatalogFeed('${f.id}', false)">${f.label}</button>`).join('')}
        <button type="button" class="chip-btn ${cs.christmas ? 'active' : ''}" onclick="switchCatalogFeed('popular', true)">Vánoční</button>
      </div>
      <div id="catalogGridWrap"><div class="grid-16x9">${buildSkeletonCardsHtml(12)}</div></div>
    </section>
  `;
}

async function switchCatalogFeed(feed, christmas = false) {
  clearPageObservers();
  state.catalogState.section = 'tmdb_feed';
  state.catalogState.feed = feed;
  state.catalogState.christmas = christmas;
  state.catalogState.page = 1;
  state.catalogState.tmdb_page = 1;
  state.catalogState.genre_id = '';
  state.catalogState.country = '';
  state.catalogState.year = '';
  state.catalogState.decade = '';
  state.catalogState.service_id = '';
  state.catalogState.col_id = '';
  state.catalogState.items = [];
  renderCatalogShell(state.meta || {});
  await fetchCatalogItems(false);
}

async function applyCatalogFilter(kind, val) {
  clearPageObservers();
  if (!val) {
    await switchCatalogFeed('popular', false);
    return;
  }
  const cs = state.catalogState;
  cs.page = 1;
  cs.tmdb_page = 1;
  cs.items = [];
  cs.christmas = false;
  cs.genre_id = ''; cs.country = ''; cs.year = ''; cs.decade = ''; cs.service_id = ''; cs.col_id = '';
  if (kind === 'genre') {
    cs.section = 'tmdb_feed'; cs.feed = 'genre'; cs.genre_id = val;
  } else if (kind === 'year') {
    cs.section = 'tmdb_feed'; cs.feed = 'year';
    if (val.endsWith('s')) cs.decade = val;
    else cs.year = val;
  } else if (kind === 'country') {
    cs.section = 'tmdb_feed'; cs.feed = 'country'; cs.country = val;
  } else if (kind === 'streaming') {
    cs.section = 'streaming'; cs.service_id = val; cs.service_mode = cs.media_type;
  } else if (kind === 'collection') {
    cs.section = 'collection'; cs.col_id = val;
  }
  await fetchCatalogItems(false);
}

async function fetchCatalogItems(append = false) {
  const cs = state.catalogState;
  const wrap = document.getElementById('catalogGridWrap');
  if (!wrap) return;

  const url = buildCatalogUrl(cs.page, cs.tmdb_page);
  let gridEl = document.getElementById('catalogGridEl');

  if (!append) {
    wrap.innerHTML = `<div class="grid-16x9">${buildSkeletonCardsHtml(12)}</div>`;
  } else if (gridEl && !prefetchCache.has(url)) {
    gridEl.insertAdjacentHTML('beforeend', buildSkeletonCardsHtml(4));
  }

  try {
    const res = await fetchWithPrefetch(url);
    const newItems = res.items || [];
    const startIdx = append ? cs.items.length : 0;
    cs.items = append ? [...cs.items, ...newItems] : newItems;
    cs.has_next = Boolean(res.has_next);
    if (res.next_tmdb_page) cs.next_tmdb_page = res.next_tmdb_page;
    registerCardBucket('catalog_grid', cs.items);

    if (!cs.items.length) {
      wrap.innerHTML = `<div class="empty-box">Žádné odpovídající tituly nebyly nalezeny.</div>`;
      return;
    }

    const cardsHtml = newItems.map((it, i) => createCardHtml(it, startIdx + i, 'catalog_grid')).join('');
    if (!append || !gridEl) {
      wrap.innerHTML = `
        <div class="grid-16x9" id="catalogGridEl">${cardsHtml}</div>
        <div class="infinite-sentinel" id="catalogSentinel"></div>
      `;
    } else {
      gridEl.querySelectorAll('.skeleton-card').forEach(el => el.remove());
      gridEl.insertAdjacentHTML('beforeend', cardsHtml);
    }

    refreshIcons(wrap);
    if (cs.feed !== 'new_dubbed') enrichVisibleBadges(newItems);

    if (cs.has_next) {
      const nextPage = cs.page + 1;
      const nextTmdb = cs.feed === 'new_dubbed' && cs.next_tmdb_page ? cs.next_tmdb_page : nextPage;
      prefetchUrl(buildCatalogUrl(nextPage, nextTmdb));
      attachInfiniteScroll('catalogSentinel', () => {
        cs.page = nextPage;
        if (cs.feed === 'new_dubbed' && cs.next_tmdb_page) cs.tmdb_page = cs.next_tmdb_page;
        fetchCatalogItems(true);
      });
    }
  } catch (err) {
    if (!append) wrap.innerHTML = `<div class="empty-box"><p>${escapeHtml(err.message)}</p></div>`;
  }
}

/* =====================================================================
   Dubbed / Novinky View
   ===================================================================== */
function buildDubbedUrl(pageNum, tmdbPageNum) {
  return `/api/catalog?section=tmdb_feed&media_type=${state.dubbedMediaType}&feed=new_dubbed&page=${pageNum}&tmdb_page=${tmdbPageNum}`;
}

async function loadDubbedView(append = false) {
  const root = document.getElementById('appRoot');
  if (!append) {
    clearPageObservers();
    state.dubbedPage = 1;
    state.dubbedTmdbPage = 1;
    state.dubbedItems = [];
    root.innerHTML = `
      <section class="page-section">
        <div class="page-header">
          <h1 class="page-title">Novinky dabované (Webshare CZ)</h1>
          <div style="display:flex;gap:8px;">
            <button type="button" class="chip-btn ${state.dubbedMediaType === 'movie' ? 'active' : ''}" onclick="switchDubbedType('movie')">Filmy</button>
            <button type="button" class="chip-btn ${state.dubbedMediaType === 'tv' ? 'active' : ''}" onclick="switchDubbedType('tv')">Seriály</button>
          </div>
        </div>
        <div id="dubbedGridWrap"><div class="grid-16x9">${buildSkeletonCardsHtml(12)}</div></div>
      </section>
    `;
  }

  const wrap = document.getElementById('dubbedGridWrap');
  const url = buildDubbedUrl(state.dubbedPage, state.dubbedTmdbPage);
  let gridEl = document.getElementById('dubbedGridEl');

  if (append && gridEl && !prefetchCache.has(url)) {
    gridEl.insertAdjacentHTML('beforeend', buildSkeletonCardsHtml(4));
  }

  try {
    const res = await fetchWithPrefetch(url);
    const newItems = res.items || [];
    const startIdx = append ? state.dubbedItems.length : 0;
    state.dubbedItems = append ? [...state.dubbedItems, ...newItems] : newItems;
    state.dubbedHasNext = Boolean(res.has_next);
    state.dubbedTmdbPage = res.next_tmdb_page || (state.dubbedTmdbPage + 1);
    registerCardBucket('dubbed_grid', state.dubbedItems);

    if (!state.dubbedItems.length) {
      wrap.innerHTML = `<div class="empty-box">Nebyly nalezeny žádné dabované novinky.</div>`;
      return;
    }

    const cardsHtml = newItems.map((it, i) => createCardHtml(it, startIdx + i, 'dubbed_grid')).join('');
    if (!append || !gridEl) {
      wrap.innerHTML = `
        <div class="grid-16x9" id="dubbedGridEl">${cardsHtml}</div>
        <div class="infinite-sentinel" id="dubbedSentinel"></div>
      `;
    } else {
      gridEl.querySelectorAll('.skeleton-card').forEach(el => el.remove());
      gridEl.insertAdjacentHTML('beforeend', cardsHtml);
    }

    refreshIcons(wrap);

    if (state.dubbedHasNext) {
      const nextPage = state.dubbedPage + 1;
      prefetchUrl(buildDubbedUrl(nextPage, state.dubbedTmdbPage));
      attachInfiniteScroll('dubbedSentinel', () => {
        state.dubbedPage = nextPage;
        loadDubbedView(true);
      });
    }
  } catch (err) {
    if (!append) {
      wrap.innerHTML = `<div class="empty-box"><p>${escapeHtml(err.message)}</p><button type="button" class="btn-play" onclick="openSettingsModal()">${iconHtml('settings')} Otevřít Nastavení</button></div>`;
      refreshIcons(wrap);
    }
  }
}

function switchDubbedType(mtype) {
  state.dubbedMediaType = mtype;
  loadDubbedView(false);
}

/* =====================================================================
   ČSFD TV View
   ===================================================================== */
async function loadCsfdView() {
  const root = document.getElementById('appRoot');
  root.innerHTML = `
    <section class="page-section">
      <div class="page-header">
        <h1 class="page-title">ČSFD TV tipy dne</h1>
        <button type="button" class="btn-secondary" style="padding:8px 14px;" onclick="loadCsfdView()">${iconHtml('refresh-cw')} Obnovit</button>
      </div>
      <div id="csfdWrap"><div class="grid-16x9">${buildSkeletonCardsHtml(12)}</div></div>
    </section>
  `;
  refreshIcons(root);
  try {
    const res = await apiFetch('/api/csfd_tv');
    const items = res.items || [];
    registerCardBucket('csfd_grid', items);
    const wrap = document.getElementById('csfdWrap');
    if (!items.length) {
      wrap.innerHTML = `<div class="empty-box">${escapeHtml(res.warning || 'Žádné TV tipy nebyly nalezeny.')}</div>`;
      return;
    }
    wrap.innerHTML = `<div class="grid-16x9">${items.map((it, idx) => createCardHtml(it, idx, 'csfd_grid')).join('')}</div>`;
    refreshIcons(wrap);
  } catch (err) {
    document.getElementById('csfdWrap').innerHTML = `<div class="empty-box">${escapeHtml(err.message)}</div>`;
  }
}

/* =====================================================================
   Genres View
   ===================================================================== */
function buildGenresUrl(pageNum) {
  return `/api/catalog?section=tmdb_feed&media_type=${state.genresMediaType}&feed=genre&genre_id=${state.selectedGenreId}&page=${pageNum}`;
}

async function loadGenresView() {
  clearPageObservers();
  const meta = await ensureMetaLoaded();
  const genres = state.genresMediaType === 'tv' ? (meta.genres_tv || []) : (meta.genres_movie || []);
  if (!state.selectedGenreId && genres.length) {
    state.selectedGenreId = String(genres[0].id);
  }
  document.getElementById('appRoot').innerHTML = `
    <section class="page-section">
      <div class="page-header">
        <h1 class="page-title">Žánry</h1>
        <div style="display:flex;gap:8px;">
          <button type="button" class="chip-btn ${state.genresMediaType === 'movie' ? 'active' : ''}" onclick="switchGenresType('movie')">Filmy</button>
          <button type="button" class="chip-btn ${state.genresMediaType === 'tv' ? 'active' : ''}" onclick="switchGenresType('tv')">Seriály</button>
        </div>
      </div>
      <div class="filter-strip">
        ${genres.map(g => `<button type="button" class="chip-btn ${String(g.id) === String(state.selectedGenreId) ? 'active' : ''}" onclick="selectGenre('${g.id}')">${escapeHtml(g.name)}</button>`).join('')}
      </div>
      <div id="genresGridWrap"><div class="grid-16x9">${buildSkeletonCardsHtml(12)}</div></div>
    </section>
  `;
  if (state.selectedGenreId) await fetchGenresItems(false);
}

function switchGenresType(mtype) {
  state.genresMediaType = mtype;
  state.selectedGenreId = '';
  state.genresPage = 1;
  loadGenresView();
}

async function selectGenre(gid) {
  state.selectedGenreId = String(gid);
  state.genresPage = 1;
  await loadGenresView();
}

async function fetchGenresItems(append = false) {
  const wrap = document.getElementById('genresGridWrap');
  if (!wrap) return;
  const url = buildGenresUrl(state.genresPage);
  let gridEl = document.getElementById('genresGridEl');

  if (append && gridEl && !prefetchCache.has(url)) {
    gridEl.insertAdjacentHTML('beforeend', buildSkeletonCardsHtml(4));
  }

  try {
    const res = await fetchWithPrefetch(url);
    const newItems = res.items || [];
    const startIdx = append ? state.genresItems.length : 0;
    state.genresItems = append ? [...state.genresItems, ...newItems] : newItems;
    state.genresHasNext = Boolean(res.has_next);
    registerCardBucket('genres_grid', state.genresItems);

    const cardsHtml = newItems.map((it, i) => createCardHtml(it, startIdx + i, 'genres_grid')).join('');
    if (!append || !gridEl) {
      wrap.innerHTML = `
        <div class="grid-16x9" id="genresGridEl">${cardsHtml}</div>
        <div class="infinite-sentinel" id="genresSentinel"></div>
      `;
    } else {
      gridEl.querySelectorAll('.skeleton-card').forEach(el => el.remove());
      gridEl.insertAdjacentHTML('beforeend', cardsHtml);
    }

    refreshIcons(wrap);
    enrichVisibleBadges(newItems);

    if (state.genresHasNext) {
      const nextPage = state.genresPage + 1;
      prefetchUrl(buildGenresUrl(nextPage));
      attachInfiniteScroll('genresSentinel', () => {
        state.genresPage = nextPage;
        fetchGenresItems(true);
      });
    }
  } catch (err) {
    if (!append) wrap.innerHTML = `<div class="empty-box">${escapeHtml(err.message)}</div>`;
  }
}

/* =====================================================================
   My Profile / My List View (Oblíbené + Seznamy + Nastavení KinoPlus)
   ===================================================================== */
function renderMyListView() {
  clearPageObservers();
  const root = document.getElementById('appRoot');
  const hasTrakt = Boolean(state.traktSession?.access_token);
  root.innerHTML = `
    <section class="page-section">
      <div class="page-header">
        <h1 class="page-title">Můj profil a seznamy</h1>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button type="button" class="btn-play" style="padding:9px 16px;" onclick="openSettingsModal()">${iconHtml('settings')} Nastavení KinoPlus</button>
          ${hasTrakt ? `<button type="button" class="btn-secondary" style="padding:8px 14px;" onclick="syncTraktNow()">${iconHtml('refresh-cw')} Synchronizovat Trakt.tv</button>` : ''}
          ${state.history.length ? `<button type="button" class="chip-btn" onclick="clearHistory()">${iconHtml('trash-2')} Vymazat rozkoukané</button>` : ''}
        </div>
      </div>
      <div style="display:flex;flex-direction:column;gap:28px;">
        <div>
          <h2 class="row-title" style="margin-bottom:12px;">Chci vidět (${state.watchlist.length})</h2>
          ${state.watchlist.length
            ? (() => { registerCardBucket('wl_grid', state.watchlist); return `<div class="grid-16x9">${state.watchlist.map((it, idx) => createCardHtml(it, idx, 'wl_grid')).join('')}</div>`; })()
            : `<div class="empty-box">Seznam Chci vidět je prázdný. Přidejte filmy či seriály kliknutím na tlačítko + u karty.</div>`
          }
        </div>
        <div>
          <h2 class="row-title" style="margin-bottom:12px;">Ještě jednou (${state.history.length})</h2>
          ${state.history.length
            ? (() => { registerCardBucket('hist_grid', state.history); return `<div class="grid-16x9">${state.history.map((it, idx) => createCardHtml(it, idx, 'hist_grid')).join('')}</div>`; })()
            : `<div class="empty-box">Zatím jste nic nepřehráli.</div>`
          }
        </div>
        <div>
          <h2 class="row-title" style="margin-bottom:12px;">Oblíbené (${state.favorites.length})</h2>
          ${state.favorites.length
            ? (() => { registerCardBucket('fav_grid', state.favorites); return `<div class="grid-16x9">${state.favorites.map((it, idx) => createCardHtml(it, idx, 'fav_grid')).join('')}</div>`; })()
            : `<div class="empty-box">Seznam oblíbených je prázdný.</div>`
          }
        </div>
        <div id="traktRecsSection"></div>
      </div>
    </section>
  `;
  refreshIcons(root);
  if (hasTrakt) loadTraktRecommendations();
}
window.renderMyListView = renderMyListView;

function clearHistory() {
  state.history = [];
  saveJson(STORAGE_KEYS.history, []);
  renderMyListView();
  showToast('Historie rozkoukaných vymazána');
}

async function loadTraktRecommendations() {
  const box = document.getElementById('traktRecsSection');
  if (!box || !state.traktSession?.access_token) return;
  try {
    const res = await apiFetch('/api/trakt/recommendations', {
      method: 'POST',
      body: JSON.stringify({ trakt_session: state.traktSession })
    });
    if (res.session) {
      state.traktSession = res.session;
      saveJson(STORAGE_KEYS.traktSession, state.traktSession);
    }
    const items = res.items || [];
    if (!items.length) return;
    registerCardBucket('trakt_recs', items);
    box.innerHTML = `
      <h2 class="row-title" style="margin-bottom:12px;">Trakt.tv doporučuje pro vás</h2>
      <div class="grid-16x9">${items.map((it, idx) => createCardHtml(it, idx, 'trakt_recs')).join('')}</div>
    `;
    refreshIcons(box);
  } catch {}
}

/* =====================================================================
   Search Drawer & Mobile Search Tab
   ===================================================================== */
function openMobileSearch() {
  setActiveNav('search');
  const drawer = document.getElementById('searchDrawer');
  if (drawer) {
    drawer.classList.add('open');
    renderSearchHistoryChips();
    const inp = document.getElementById('searchInput');
    if (inp) {
      inp.focus();
      setTimeout(() => inp.focus(), 60);
    }
  }
}

function toggleSearchDrawer() {
  const drawer = document.getElementById('searchDrawer');
  const isOpen = drawer.classList.toggle('open');
  renderSearchHistoryChips();
  if (isOpen) {
    setTimeout(() => document.getElementById('searchInput').focus(), 60);
  }
}

function setSearchMode(mode) {
  state.searchMode = mode;
  document.querySelectorAll('[data-search-mode]').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.searchMode === mode);
  });
}

function renderSearchHistoryChips() {
  const box = document.getElementById('searchHistoryChips');
  if (!box) return;
  box.innerHTML = state.searchHistory.slice(0, 5).map(h =>
    `<button type="button" class="chip-btn" onclick="runQuickSearch('${escapeHtml(h.mode)}', '${escapeHtml(h.query)}')">${escapeHtml(h.query)}</button>`
  ).join('');
}

function runQuickSearch(mode, q) {
  setSearchMode(mode);
  document.getElementById('searchInput').value = q;
  submitSearch(1, false);
}

function buildSearchUrl(mode, query, pageNum) {
  return `/api/search?mode=${encodeURIComponent(mode)}&query=${encodeURIComponent(query)}&page=${pageNum}`;
}

async function submitSearch(page = 1, append = false) {
  const query = document.getElementById('searchInput').value.trim();
  if (!query) return;
  if (!append) {
    clearPageObservers();
    state._searchQuery = query;
    state._searchItems = [];
    state.searchHistory = [
      { mode: state.searchMode, query },
      ...state.searchHistory.filter(h => !(h.mode === state.searchMode && h.query.toLowerCase() === query.toLowerCase()))
    ].slice(0, 20);
    saveJson(STORAGE_KEYS.searchHistory, state.searchHistory);
    renderSearchHistoryChips();
    setActiveNav('search');
    document.getElementById('appRoot').innerHTML = `
      <section class="page-section">
        <h1 class="page-title" style="margin-bottom:18px;">Výsledky: „${escapeHtml(query)}“</h1>
        <div id="searchResultsWrap"><div class="grid-16x9">${buildSkeletonCardsHtml(12)}</div></div>
      </section>
    `;
  }

  const wrap = document.getElementById('searchResultsWrap');
  if (!wrap) return;
  const url = buildSearchUrl(state.searchMode, query, page);
  let gridEl = document.getElementById('searchGridEl');

  if (append && gridEl && !prefetchCache.has(url)) {
    gridEl.insertAdjacentHTML('beforeend', buildSkeletonCardsHtml(4));
  }

  try {
    const res = await fetchWithPrefetch(url);
    const newItems = res.items || [];
    const startIdx = append ? (state._searchItems || []).length : 0;
    state._searchItems = append ? [...(state._searchItems || []), ...newItems] : newItems;

    if (!state._searchItems.length) {
      wrap.innerHTML = `<div class="empty-box">Nic nebylo nalezeno.</div>`;
      return;
    }

    if (state.searchMode === 'person') {
      const cardsHtml = newItems.map(p => `
        <div class="person-card" onclick="openPersonModal(${p.id}, false)">
          ${renderPersonAvatarHtml(p.title, p.poster)}
          <div class="person-card-body">
            <div class="person-card-name">${escapeHtml(p.title)}</div>
            <div class="person-card-dept">${escapeHtml(p.department || '')}</div>
          </div>
        </div>
      `).join('');
      if (!append || !gridEl) {
        wrap.innerHTML = `<div class="person-grid" id="searchGridEl">${cardsHtml}</div><div class="infinite-sentinel" id="searchSentinel"></div>`;
      } else {
        gridEl.querySelectorAll('.skeleton-card').forEach(el => el.remove());
        gridEl.insertAdjacentHTML('beforeend', cardsHtml);
      }
      refreshIcons(wrap);
    } else {
      registerCardBucket('search_grid', state._searchItems);
      const cardsHtml = newItems.map((it, i) => createCardHtml(it, startIdx + i, 'search_grid')).join('');
      if (!append || !gridEl) {
        wrap.innerHTML = `<div class="grid-16x9" id="searchGridEl">${cardsHtml}</div><div class="infinite-sentinel" id="searchSentinel"></div>`;
      } else {
        gridEl.querySelectorAll('.skeleton-card').forEach(el => el.remove());
        gridEl.insertAdjacentHTML('beforeend', cardsHtml);
      }
      refreshIcons(wrap);
      enrichVisibleBadges(newItems);
    }

    if (res.has_next) {
      const nextPage = page + 1;
      prefetchUrl(buildSearchUrl(state.searchMode, query, nextPage));
      attachInfiniteScroll('searchSentinel', () => submitSearch(nextPage, true));
    }
  } catch (err) {
    if (!append) wrap.innerHTML = `<div class="empty-box">${escapeHtml(err.message)}</div>`;
  }
}

/* Bootstrap */
(async function init() {
  refreshIcons();
  await loadHomeView();
  if (state.traktSession?.access_token) {
    syncTraktNow();
  }
})();