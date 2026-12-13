const STORAGE_KEYS = {
  settings: 'kinoplus_settings_v1',
  watchlist: 'kinoplus_watchlist_v1',
  favorites: 'kinoplus_favorites_v1',
  history: 'kinoplus_history_v1',
  searchHistory: 'kinoplus_search_history_v1',
  traktSession: 'kinoplus_trakt_session_v1',
  watchedKeys: 'kinoplus_watched_keys_v1',
  watchedEpisodes: 'kinoplus_watched_episodes_v1'
};

const DEFAULT_SETTINGS = {
  tmdb_api_key: '',
  webshare_username: '',
  webshare_password: '',
  prehrajto_enabled: true,
  prehrajto_email: '',
  prehrajto_password: '',
  preferred_language: 0,
  preferred_quality: 0,
  auto_play_best: false,
  filter_dovi: true,
  filter_hdr: false,
  subtitle_mode: 0,
  prefer_cz_subs: true,
  auto_bg_subtitles: true,
  trakt_client_id: '',
  trakt_scrobble: true,
  mdblist_api_key: '',
  mdblist_custom_url: ''
};

function loadJson(key, fallback, mergeDefaults = false) {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return mergeDefaults ? { ...fallback } : fallback;
    const parsed = JSON.parse(raw);
    if (mergeDefaults && parsed && typeof parsed === 'object') {
      return { ...fallback, ...parsed };
    }
    return parsed ?? fallback;
  } catch {
    return mergeDefaults ? { ...fallback } : fallback;
  }
}

function saveJson(key, val) {
  try {
    localStorage.setItem(key, JSON.stringify(val));
  } catch (e) {
    console.warn('localStorage error:', e);
  }
}

const state = {
  view: 'home',
  settings: loadJson(STORAGE_KEYS.settings, DEFAULT_SETTINGS, true),
  watchlist: loadJson(STORAGE_KEYS.watchlist, []),
  favorites: loadJson(STORAGE_KEYS.favorites, []),
  history: loadJson(STORAGE_KEYS.history, []),
  searchHistory: loadJson(STORAGE_KEYS.searchHistory, []),
  traktSession: loadJson(STORAGE_KEYS.traktSession, null),
  watchedKeys: new Set(loadJson(STORAGE_KEYS.watchedKeys, [])),
  watchedEpisodes: new Set(loadJson(STORAGE_KEYS.watchedEpisodes, [])),
  meta: null,
  searchMode: 'multi',
  catalogState: {
    media_type: 'movie',
    feed: 'popular',
    section: 'tmdb_feed',
    page: 1,
    tmdb_page: 1,
    genre_id: '',
    country: '',
    year: '',
    decade: '',
    christmas: false,
    service_id: '',
    service_mode: 'movie',
    col_id: '',
    items: [],
    has_next: false,
    next_tmdb_page: 1
  },
  dubbedMediaType: 'movie',
  dubbedPage: 1,
  dubbedTmdbPage: 1,
  dubbedItems: [],
  dubbedHasNext: false,
  genresMediaType: 'movie',
  selectedGenreId: '',
  genresItems: [],
  genresPage: 1,
  genresHasNext: false,
  currentPlayCtx: null,
  currentStreams: [],
  activeDetailRef: null,
  traktPollTimer: null
};

const prefetchCache = new Map();
const inFlightPrefetches = new Map();
let activeInfiniteObserver = null;
const carouselResizeObservers = [];

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function iconHtml(name, cls = '') {
  return `<i data-lucide="${escapeHtml(name)}"${cls ? ` class="${escapeHtml(cls)}"` : ''}></i>`;
}

function refreshIcons(rootEl = null) {
  if (window.lucide && typeof window.lucide.createIcons === 'function') {
    window.lucide.createIcons(rootEl ? { root: rootEl } : undefined);
  }
}

function showToast(msg, ms = 3000) {
  const box = document.getElementById('toastBox');
  if (!box) return;
  box.textContent = msg;
  box.classList.add('show');
  clearTimeout(box._t);
  box._t = setTimeout(() => box.classList.remove('show'), ms);
}

function encodeSettingsHeader() {
  const payload = JSON.stringify(state.settings || {});
  const utf8Bytes = encodeURIComponent(payload).replace(/%([0-9A-F]{2})/g, (_, p1) =>
    String.fromCharCode(parseInt(p1, 16))
  );
  return btoa(utf8Bytes);
}

async function apiFetch(url, options = {}) {
  const headers = {
    ...(options.headers || {}),
    'X-KinoPlus-Settings': encodeSettingsHeader()
  };
  if (options.body && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }
  const resp = await fetch(url, { ...options, headers });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.detail || data.error || `Chyba HTTP ${resp.status}`);
  }
  return data;
}

function prefetchUrl(url) {
  if (!url) return;
  if (prefetchCache.has(url) || inFlightPrefetches.has(url)) return;
  const promise = apiFetch(url)
    .then(data => {
      if (prefetchCache.size > 40) {
        const firstKey = prefetchCache.keys().next().value;
        prefetchCache.delete(firstKey);
      }
      prefetchCache.set(url, data);
      inFlightPrefetches.delete(url);
      return data;
    })
    .catch(() => {
      inFlightPrefetches.delete(url);
      return null;
    });
  inFlightPrefetches.set(url, promise);
}

async function fetchWithPrefetch(url) {
  if (prefetchCache.has(url)) {
    const cached = prefetchCache.get(url);
    prefetchCache.delete(url);
    return cached;
  }
  if (inFlightPrefetches.has(url)) {
    const res = await inFlightPrefetches.get(url);
    if (res) {
      prefetchCache.delete(url);
      return res;
    }
  }
  return apiFetch(url);
}

function clearPageObservers() {
  if (activeInfiniteObserver) {
    activeInfiniteObserver.disconnect();
    activeInfiniteObserver = null;
  }
  while (carouselResizeObservers.length) {
    const obs = carouselResizeObservers.pop();
    obs.disconnect();
  }
}

function attachInfiniteScroll(sentinelId, onIntersect) {
  if (activeInfiniteObserver) {
    activeInfiniteObserver.disconnect();
    activeInfiniteObserver = null;
  }
  const sentinel = document.getElementById(sentinelId);
  if (!sentinel) return;
  let triggered = false;
  activeInfiniteObserver = new IntersectionObserver((entries) => {
    if (triggered) return;
    for (const entry of entries) {
      if (entry.isIntersecting) {
        triggered = true;
        activeInfiniteObserver.disconnect();
        onIntersect();
        break;
      }
    }
  }, { rootMargin: '600px 0px' });
  activeInfiniteObserver.observe(sentinel);
}

function openModal(id) {
  document.getElementById(id).classList.add('open');
  document.body.style.overflow = 'hidden';
}

function closeModal(id) {
  document.getElementById(id).classList.remove('open');
  if (!document.querySelector('.modal-backdrop.open')) {
    document.body.style.overflow = '';
  }
  if (id === 'detailModal') {
    state.activeDetailRef = null;
  }
  if (id === 'settingsModal') {
    if (state.traktPollTimer) {
      clearInterval(state.traktPollTimer);
      state.traktPollTimer = null;
    }
    const body = document.getElementById('settingsBody');
    if (body) {
      body.querySelectorAll('input[type="password"]').forEach(inp => { inp.disabled = true; });
      body.innerHTML = '';
    }
  }
}

function isInWatchlist(mediaType, id) {
  return state.watchlist.some(it => String(it.id) === String(id) && it.media_type === mediaType);
}

function isInFavorites(mediaType, id) {
  return state.favorites.some(it => String(it.id) === String(id) && it.media_type === mediaType);
}

async function toggleWatchlistItem(item) {
  const idx = state.watchlist.findIndex(it => String(it.id) === String(item.id) && it.media_type === item.media_type);
  let added = false;
  if (idx >= 0) {
    state.watchlist.splice(idx, 1);
  } else {
    state.watchlist.unshift({ ...item, added_at: Date.now() });
    added = true;
  }
  saveJson(STORAGE_KEYS.watchlist, state.watchlist);
  showToast(added ? 'Přidáno do Můj seznam' : 'Odebráno z Můj seznam');

  if (state.traktSession?.access_token) {
    apiFetch('/api/trakt/watchlist_toggle', {
      method: 'POST',
      body: JSON.stringify({ entry: item, add: added, trakt_session: state.traktSession })
    }).then(res => {
      if (res.session) {
        state.traktSession = res.session;
        saveJson(STORAGE_KEYS.traktSession, state.traktSession);
      }
    }).catch(() => {});
  }

  if (state.view === 'home' && window.cachedHomeData) window.renderHomeView(window.cachedHomeData);
  if (state.view === 'mylist') window.renderMyListView();
}

function toggleFavoriteItem(item) {
  const idx = state.favorites.findIndex(it => String(it.id) === String(item.id) && it.media_type === item.media_type);
  let added = false;
  if (idx >= 0) {
    state.favorites.splice(idx, 1);
  } else {
    state.favorites.unshift({ ...item, added_at: Date.now() });
    added = true;
  }
  saveJson(STORAGE_KEYS.favorites, state.favorites);
  showToast(added ? 'Přidáno do Oblíbených' : 'Odebráno z Oblíbených');
  if (state.view === 'mylist') window.renderMyListView();
}

function recordWatchHistory(ctx) {
  const key = ctx.media_type === 'tv' && ctx.season && ctx.episode
    ? `tv:${ctx.tmdb_id}:S${String(ctx.season).padStart(2, '0')}E${String(ctx.episode).padStart(2, '0')}`
    : `movie:${ctx.tmdb_id}`;
  const filtered = state.history.filter(h => h.history_key !== key);
  filtered.unshift({
    history_key: key,
    id: ctx.tmdb_id,
    tmdb_id: ctx.tmdb_id,
    imdb_id: ctx.imdb_id || '',
    media_type: ctx.media_type || 'movie',
    title: ctx.title_cs || ctx.title || '',
    original_title: ctx.title_orig || ctx.original_title || '',
    year: ctx.year || '',
    season: ctx.season ?? null,
    episode: ctx.episode ?? null,
    episode_title: ctx.episode_title || '',
    poster: ctx.poster || '',
    fanart: ctx.fanart || '',
    landscape: ctx.landscape || '',
    clearlogo: ctx.clearlogo || '',
    rating: ctx.rating || 0,
    is_upcoming: Boolean(ctx.is_upcoming),
    duration: ctx.duration || 0,
    overview: ctx.overview || '',
    played_at: Date.now()
  });
  state.history = filtered.slice(0, 60);
  saveJson(STORAGE_KEYS.history, state.history);
}