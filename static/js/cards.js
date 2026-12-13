const cardRegistry = {};

function registerCardBucket(bucketName, items) {
  cardRegistry[bucketName] = items || [];
}

function renderLangPills(tags) {
  if (!Array.isArray(tags) || !tags.length) return '';
  return tags.map(t => {
    const cls = t === 'CZ' ? 'lang-cz' : t === 'SK' ? 'lang-sk' : t === 'CZ+Tit' ? 'lang-cztit' : 'lang-entit';
    return `<span class="lang-pill ${cls}">${escapeHtml(t)}</span>`;
  }).join('');
}

function getInitials(name) {
  const parts = String(name || '').trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return '';
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return (parts[0][0] + parts[parts.length - 1][0]).toUpperCase();
}

function renderPersonAvatarHtml(name, profileUrl) {
  const initials = getInitials(name);
  const fallbackHtml = `<div class="person-initials">${initials ? escapeHtml(initials) : iconHtml('user')}</div>`;
  if (!profileUrl) {
    return `<div class="person-avatar-box">${fallbackHtml}</div>`;
  }
  return `
    <div class="person-avatar-box">
      <img loading="lazy" decoding="async" src="${escapeHtml(profileUrl)}" alt="${escapeHtml(name)}" onerror="this.style.display='none'; this.nextElementSibling.style.display='flex';">
      <div class="person-initials" style="display:none;align-items:center;justify-content:center;width:100%;height:100%;">${initials ? escapeHtml(initials) : iconHtml('user')}</div>
    </div>
  `;
}

function formatCardRatingHtml(item) {
  const val = Number(item.rating || 0);
  if (val > 0 && !item.is_upcoming) {
    return `<span style="color:var(--match-green)">${Math.round(val * 10)} % shoda</span>`;
  }
  if (item.is_upcoming || (item.year && Number(item.year) >= new Date().getFullYear())) {
    return `<span class="upcoming-tag">Očekávané</span>`;
  }
  return '';
}

function buildSkeletonCardsHtml(count = 8) {
  return Array.from({ length: count }, () => '<div class="skeleton-card"></div>').join('');
}

function createCardHtml(item, idxInCache, cacheBucket) {
  const img = item.landscape || item.fanart || item.poster || '/static/fanart.jpg';
  const title = item.title || item.title_cs || '';
  const year = item.year || '';
  const ratingHtml = formatCardRatingHtml(item);
  const watched = state.watchedKeys.has(`${item.media_type}:${item.id}`);
  const inWl = isInWatchlist(item.media_type, item.id);
  const isCsfd = Boolean(item.csfd_station);
  const isLive = item.csfd_status === 'live';
  const epCode = (item.media_type === 'tv' && item.season && item.episode)
    ? `S${String(item.season).padStart(2, '0')}E${String(item.episode).padStart(2, '0')}`
    : '';
  const csfdTimeSpan = isCsfd
    ? (item.csfd_end ? `${item.csfd_start}–${item.csfd_end}` : (item.csfd_start || ''))
    : '';

  return `
    <div class="card-16x9" data-item-key="${escapeHtml(item.media_type)}:${escapeHtml(item.id)}" onclick="handleCardClick('${cacheBucket}', ${idxInCache})">
      <div class="card-thumb">
        <img class="card-img" loading="lazy" decoding="async" src="${escapeHtml(img)}" alt="${escapeHtml(title)}" onerror="this.src='/static/fanart.jpg'">
        <div class="card-scrim"></div>
        <div class="card-top-overlay">
          <div class="badge-row" data-badge-slot="${escapeHtml(item.media_type)}:${escapeHtml(item.id)}">
            ${renderLangPills(item.lang_tags)}
          </div>
          ${isCsfd ? `
            <div class="csfd-station-pill">
              ${item.csfd_station_logo ? `<img src="${escapeHtml(item.csfd_station_logo)}" alt="" loading="lazy">` : ''}
              <span>${escapeHtml(item.csfd_station)}</span>
            </div>
          ` : (watched ? `<span class="watched-badge">${iconHtml('check')} Zhlédnuto</span>` : '')}
        </div>
        <div class="card-title-overlay">
          ${item.clearlogo ? `<img class="card-clearlogo" loading="lazy" src="${escapeHtml(item.clearlogo)}" alt="${escapeHtml(title)}">` : ''}
          <div class="card-title-text">${escapeHtml(title)}${epCode ? ' • ' + escapeHtml(epCode) : ''}</div>
          <div class="card-sub-meta">
            ${isLive ? '<span class="csfd-live-pill">PRÁVĚ BĚŽÍ</span>' : ''}
            ${csfdTimeSpan ? `<span>${escapeHtml(csfdTimeSpan)}</span>` : ''}
            ${year ? `<span>${escapeHtml(year)}</span>` : ''}
            ${ratingHtml}
          </div>
          ${isLive ? `<div class="csfd-progress-track"><div class="csfd-progress-fill" style="width:${Number(item.csfd_pct || 0)}%"></div></div>` : ''}
        </div>
        <div class="card-hover-overlay">
          <div class="hover-actions">
            <button type="button" class="hover-circle-btn play" title="Přehrát" onclick="event.stopPropagation(); quickPlayFromCache('${cacheBucket}', ${idxInCache})">${iconHtml('play')}</button>
            <button type="button" class="hover-circle-btn" title="${inWl ? 'Odebrat ze seznamu' : 'Přidat do Můj seznam'}" onclick="event.stopPropagation(); quickToggleWatchlist('${cacheBucket}', ${idxInCache})">${iconHtml(inWl ? 'check' : 'plus')}</button>
            <button type="button" class="hover-circle-btn" title="Detail" onclick="event.stopPropagation(); handleCardClick('${cacheBucket}', ${idxInCache})">${iconHtml('info')}</button>
          </div>
        </div>
      </div>
    </div>
  `;
}

function handleCardClick(bucketName, idx) {
  const item = (cardRegistry[bucketName] || [])[idx];
  if (!item) return;
  if (Number(item.id) > 0) {
    openDetailModal(item.media_type, item.id, item);
  } else {
    openStreamSelector({
      media_type: item.media_type || 'movie',
      tmdb_id: '',
      title_cs: item.title,
      title_orig: item.original_title || item.title,
      year: item.year || '',
      poster: item.poster || '',
      fanart: item.fanart || '',
      landscape: item.landscape || '',
      clearlogo: item.clearlogo || '',
      rating: item.rating || 0,
      is_upcoming: Boolean(item.is_upcoming)
    });
  }
}

function quickPlayFromCache(bucketName, idx) {
  const item = (cardRegistry[bucketName] || [])[idx];
  if (!item) return;
  if (item.media_type === 'tv' && (!item.season || !item.episode) && Number(item.id) > 0) {
    openDetailModal('tv', item.id, item);
    return;
  }
  openStreamSelector({
    media_type: item.media_type || 'movie',
    tmdb_id: item.id || '',
    imdb_id: item.imdb_id || '',
    title_cs: item.title || '',
    title_orig: item.original_title || item.title || '',
    year: item.year || '',
    season: item.season ?? null,
    episode: item.episode ?? null,
    episode_title: item.episode_title || '',
    poster: item.poster || '',
    fanart: item.fanart || '',
    landscape: item.landscape || '',
    clearlogo: item.clearlogo || '',
    duration: item.duration || 0,
    rating: item.rating || 0,
    is_upcoming: Boolean(item.is_upcoming),
    overview: item.overview || '',
    alt_titles: item.alt_titles || []
  });
}

function quickToggleWatchlist(bucketName, idx) {
  const item = (cardRegistry[bucketName] || [])[idx];
  if (item) toggleWatchlistItem(item);
}

function scrollCarousel(trackId, dir) {
  const el = document.getElementById(trackId);
  if (!el) return;
  const step = Math.max(320, el.clientWidth * 0.8);
  el.scrollBy({ left: dir * step, behavior: 'smooth' });
}

function updateCarouselArrows(track) {
  if (!track) return;
  const wrap = track.closest('.carousel-wrap');
  if (!wrap) return;
  const leftBtn = wrap.querySelector('.carousel-arrow.left');
  const rightBtn = wrap.querySelector('.carousel-arrow.right');
  const maxScroll = track.scrollWidth - track.clientWidth;

  if (leftBtn) {
    const atStart = track.scrollLeft <= 8 || maxScroll <= 8;
    leftBtn.classList.toggle('is-hidden', atStart);
  }
  if (rightBtn) {
    const atEnd = maxScroll <= 8 || (track.scrollLeft + track.clientWidth >= track.scrollWidth - 8);
    rightBtn.classList.toggle('is-hidden', atEnd);
  }
}

function initAllCarouselArrows() {
  document.querySelectorAll('.carousel-track').forEach(track => {
    track.scrollLeft = 0;
    updateCarouselArrows(track);

    let ticking = false;
    track.addEventListener('scroll', () => {
      if (!ticking) {
        ticking = true;
        requestAnimationFrame(() => {
          updateCarouselArrows(track);
          ticking = false;
        });
      }
    }, { passive: true });

    if (typeof ResizeObserver !== 'undefined') {
      const ro = new ResizeObserver(() => updateCarouselArrows(track));
      ro.observe(track);
      carouselResizeObservers.push(ro);
    }
  });
}

function buildCarouselRowHtml(title, items, bucketName, moreAction = '') {
  if (!items || !items.length) return '';
  registerCardBucket(bucketName, items);
  const trackId = `track_${bucketName}`;
  return `
    <section class="carousel-row">
      <div class="row-header">
        <h2 class="row-title">${escapeHtml(title)}</h2>
        ${moreAction ? `<button type="button" class="row-more-btn" onclick="${moreAction}">Zobrazit vše ${iconHtml('chevron-right')}</button>` : ''}
      </div>
      <div class="carousel-wrap">
        <button type="button" class="carousel-arrow left is-hidden" aria-label="Předchozí" onclick="scrollCarousel('${trackId}', -1)">${iconHtml('chevron-left')}</button>
        <div class="carousel-track" id="${trackId}">
          ${items.map((it, idx) => createCardHtml(it, idx, bucketName)).join('')}
        </div>
        <button type="button" class="carousel-arrow right" aria-label="Další" onclick="scrollCarousel('${trackId}', 1)">${iconHtml('chevron-right')}</button>
      </div>
    </section>
  `;
}

async function enrichVisibleBadges(items) {
  if (!items?.length || !state.settings.webshare_username || !state.settings.webshare_password) return;
  const toProbe = items.filter(it => Number(it.id) > 0 && (!it.lang_tags || !it.lang_tags.length)).slice(0, 24);
  if (!toProbe.length) return;
  try {
    const res = await apiFetch('/api/enrich_badges', {
      method: 'POST',
      body: JSON.stringify({ items: toProbe })
    });
    const badges = res.badges || {};
    Object.entries(badges).forEach(([key, tags]) => {
      document.querySelectorAll(`[data-badge-slot="${key}"]`).forEach(slot => {
        slot.innerHTML = renderLangPills(tags);
      });
    });
  } catch {}
}