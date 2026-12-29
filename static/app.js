/* FBZ 订阅助手 · 前端单页（原生 JS，无构建） */
(() => {
  'use strict';

  const $ = (sel, el = document) => el.querySelector(sel);
  const $$ = (sel, el = document) => Array.from(el.querySelectorAll(sel));

  const S = {
    cfg: {},
    status: {},
    categories: [],
    subs: [],
    home: { category: 'popular_movie', genre: '', page: 1, items: [], genres: [], mediaType: 'movie', loading: false },
    detail: null,
    lastRunning: false,
    pollTimer: null,
  };

  // ---------- 工具 ----------
  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (c) => (
      { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
  }

  function toast(msg, ms = 2400) {
    const el = $('#toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(toast._t);
    toast._t = setTimeout(() => el.classList.add('hidden'), ms);
  }

  async function api(path, options = {}) {
    const opts = { headers: { 'Content-Type': 'application/json' }, ...options };
    if (opts.body && typeof opts.body !== 'string') opts.body = JSON.stringify(opts.body);
    const resp = await fetch(path, opts);
    let data = null;
    try { data = await resp.json(); } catch (e) { data = { ok: false, error: '响应解析失败' }; }
    if (!resp.ok && data && data.error) throw new Error(data.error);
    return data;
  }

  function imgUrl(path, size = 'w342') {
    if (!path) return '';
    return `/api/image?size=${encodeURIComponent(size)}&path=${encodeURIComponent(path)}`;
  }

  function stars(v) {
    const n = Number(v || 0);
    return n ? n.toFixed(1) : '';
  }

  function typeLabel(mt) { return mt === 'tv' ? '剧集' : '电影'; }

  function mediaTypeOf(item) {
    return item.media_type || (item.first_air_date && !item.title ? 'tv' : 'movie');
  }

  function fmtMissing(list) {
    if (!Array.isArray(list) || !list.length) return '-';
    const sorted = [...new Set(list)].sort((a, b) => a - b);
    const parts = [];
    let start = sorted[0], prev = sorted[0];
    for (let i = 1; i <= sorted.length; i++) {
      const cur = sorted[i];
      if (cur === prev + 1) { prev = cur; continue; }
      parts.push(start === prev ? `E${start}` : `E${start}-E${prev}`);
      start = cur; prev = cur;
    }
    return parts.join('、');
  }

  // ---------- 弹层 ----------
  function openModal(html) {
    $('#modalSheet').innerHTML = html;
    $('#modal').classList.remove('hidden');
  }
  function closeModal() { $('#modal').classList.add('hidden'); }
  $('#modal').addEventListener('click', (e) => {
    if (e.target.dataset.close || e.target.closest('[data-modal-close]')) closeModal();
  });

  // ---------- 导航 ----------
  function renderNav(route) {
    $$('#nav a, #tabbar a').forEach((a) => {
      a.classList.toggle('active', a.dataset.route === route);
    });
  }

  function setTopbar(title, subtitle, actionsHtml = '') {
    $('#topbar').innerHTML = `
      <div>
        <h1>${esc(title)}</h1>
        ${subtitle ? `<div class="subtitle">${esc(subtitle)}</div>` : ''}
      </div>
      <div class="topbar-actions">${actionsHtml}</div>`;
  }

  function view() { return $('#view'); }

  function emptyState(icon, text) {
    return `<div class="empty"><div class="big">${icon}</div>${esc(text)}</div>`;
  }

  // ---------- 启动 ----------
  async function bootstrap() {
    const data = await api('/api/bootstrap');
    if (data.ok) {
      S.cfg = data.config || {};
      S.status = data.status || {};
      S.running = data.running || {};
      S.categories = data.categories || [];
      $('#brandSub').textContent = 'v' + (data.version || '1.0.3');
      if (data.github) $('#brandSub').href = data.github;
      document.title = (data.name || 'FBZ 订阅助手') + ' v' + (data.version || '1.0.3');
      applyTheme(localStorage.getItem('fbz-theme') || '');
    }
    await route();
    startPolling();
  }

  function startPolling() {
    if (S.pollTimer) clearInterval(S.pollTimer);
    S.pollTimer = setInterval(async () => {
      try {
        const st = await api('/api/status');
        if (!st.ok) return;
        S.status = st;
        S.running = st.running || {};
        const nowRunning = Object.values(st.running || {}).some(Boolean);
        $('#runningPill').classList.toggle('hidden', !nowRunning);
        if (S.lastRunning && !nowRunning) {
          toast('任务已完成');
          await route(true);
        }
        S.lastRunning = nowRunning;
      } catch (e) { /* ignore */ }
    }, 2500);
  }

  function applyTheme(theme) {
    if (theme === 'dark') document.documentElement.dataset.theme = 'dark';
    else if (theme === 'light') document.documentElement.dataset.theme = 'light';
    else delete document.documentElement.dataset.theme;
  }

  $('#themeToggle').addEventListener('click', () => {
    const cur = document.documentElement.dataset.theme
      || (window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light');
    const next = cur === 'dark' ? 'light' : 'dark';
    localStorage.setItem('fbz-theme', next);
    applyTheme(next);
  });

  // ---------- 路由 ----------
  async function route(silent = false) {
    const hash = location.hash.replace(/^#\/?/, '') || 'home';
    const [name, ...rest] = hash.split('/');
    renderNav(name);
    try {
      if (name === 'home' || name === '') return await renderHome(silent);
      if (name === 'subs') return await renderSubs();
      if (name === 'missing') return await renderMissing();
      if (name === 'mounts') return await renderMounts();
      if (name === 'checkin') return await renderCheckin();
      if (name === 'logs') return await renderLogs();
      if (name === 'settings') return await renderSettings();
      if (name === 'detail' && rest.length >= 2) return await renderDetail(rest[0], rest[1]);
      location.hash = '#/home';
    } catch (err) {
      view().innerHTML = `<div class="card">加载失败：${esc(err.message || err)}</div>`;
    }
  }

  // ==================================================================
  // 首页：排行榜 / 推荐 / 搜索
  // ==================================================================
  async function renderHome(silent) {
    setTopbar('发现', '排行榜与推荐 · 数据来自 TMDB', `
      <button class="btn secondary sm" id="homeRefreshBtn">刷新</button>`);
    $('#homeRefreshBtn').addEventListener('click', () => loadRank(true));

    const h = S.home;
    view().innerHTML = `
      <div class="home-toolbar">
        <div class="search-row">
          <input class="input" id="homeSearchInput" placeholder="搜索电影、剧集…" value="">
          <select class="input" id="homeSearchType" style="width:112px;border-radius:999px;">
            <option value="multi">全部</option>
            <option value="movie">电影</option>
            <option value="tv">剧集</option>
          </select>
          <button class="btn" id="homeSearchBtn">搜索</button>
        </div>
        <div class="segmented" id="catTabs">
          ${S.categories.map((c) => `<button data-key="${c.key}" class="${c.key === h.category && !h.genre ? 'active' : ''}">${esc(c.label)}</button>`).join('')}
        </div>
        <div class="genre-row" id="genreRow"></div>
      </div>
      <div id="homeGrid"></div>`;

    $$('#catTabs button').forEach((b) => b.addEventListener('click', () => {
      h.category = b.dataset.key;
      h.genre = '';
      h.page = 1;
      const cat = S.categories.find((c) => c.key === h.category);
      h.mediaType = cat ? cat.media_type : 'movie';
      $$('#catTabs button').forEach((x) => x.classList.toggle('active', x === b));
      loadRank();
    }));

    const doSearch = () => {
      const q = $('#homeSearchInput').value.trim();
      if (q) openSearchModal(q, $('#homeSearchType').value);
    };
    $('#homeSearchBtn').addEventListener('click', doSearch);
    $('#homeSearchInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') doSearch(); });

    await loadGenreChips();
    await loadRank(!silent);
  }

  async function loadGenreChips() {
    const h = S.home;
    try {
      const data = await api(`/api/genres?media_type=${encodeURIComponent(h.mediaType || 'movie')}`);
      h.genres = (data && data.items) || [];
    } catch (e) { h.genres = []; }
    const row = $('#genreRow');
    if (!row) return;
    row.innerHTML = `<button class="genre-chip ${!h.genre ? 'active' : ''}" data-genre="">全部</button>` +
      h.genres.map((g) => `<button class="genre-chip ${String(h.genre) === String(g.id) ? 'active' : ''}" data-genre="${g.id}">${esc(g.name)}</button>`).join('');
    $$('#genreRow .genre-chip').forEach((b) => b.addEventListener('click', () => {
      S.home.genre = b.dataset.genre || '';
      S.home.page = 1;
      $$('#genreRow .genre-chip').forEach((x) => x.classList.toggle('active', x === b));
      loadRank();
    }));
  }

  async function loadRank(force = false) {
    const h = S.home;
    const grid = $('#homeGrid');
    if (!grid) return;
    grid.innerHTML = `<div class="empty">加载中…</div>`;
    const params = new URLSearchParams({
      category: h.category, genre: h.genre || '', media_type: h.mediaType || '',
      page: String(h.page || 1),
    });
    const data = await api('/api/rank?' + params.toString());
    if (!data.ok) {
      grid.innerHTML = `<div class="card">${esc(data.error || '加载失败')}</div>`;
      return;
    }
    h.items = data.items || [];
    if (!h.items.length) {
      grid.innerHTML = emptyState('◎', '暂无内容');
      return;
    }
    grid.innerHTML = `<div class="poster-grid">${h.items.map((it) => posterCardHtml(it)).join('')}</div>`;
    bindPosterCards(grid);
  }

  function posterCardHtml(it) {
    const title = it.title || it.original_title || '';
    const mt = it.media_type || S.home.mediaType || 'movie';
    const poster = it.poster_path
      ? `<img class="poster-img" src="${imgUrl(it.poster_path, 'w342')}" loading="lazy" alt="">`
      : `<div class="poster-ph">${esc((title || '?').slice(0, 1))}</div>`;
    return `
      <div class="poster-card" data-mt="${mt}" data-id="${esc(it.tmdb_id)}">
        ${poster}
        ${it.vote_average ? `<span class="rating-badge">★ ${stars(it.vote_average)}</span>` : ''}
        <button class="poster-add" title="订阅" data-add="1" data-mt="${mt}" data-id="${esc(it.tmdb_id)}">＋</button>
        <div class="poster-title">${esc(title)}</div>
        <div class="poster-meta"><span>${esc(it.year || '—')}</span><span>${typeLabel(mt)}</span></div>
      </div>`;
  }

  function bindPosterCards(container) {
    $$('.poster-card', container).forEach((card) => {
      card.addEventListener('click', (e) => {
        const addBtn = e.target.closest('[data-add]');
        if (addBtn) {
          e.stopPropagation();
          addFromCard(addBtn.dataset.mt, addBtn.dataset.id, addBtn);
          return;
        }
        location.hash = `#/detail/${card.dataset.mt}/${card.dataset.id}`;
      });
    });
  }

  async function addFromCard(mediaType, tmdbId, btn) {
    if (mediaType === 'tv') {
      // 剧集需要选季
      location.hash = `#/detail/tv/${tmdbId}`;
      toast('请选择要订阅的季');
      return;
    }
    try {
      // 从榜单数据中找到条目
      const item = (S.home.items || []).find((x) => String(x.tmdb_id) === String(tmdbId)) || {};
      const res = await api('/api/subscriptions', {
        method: 'POST',
        body: {
          tmdb_id: String(tmdbId), media_type: mediaType, title: item.title || '',
          original_title: item.original_title || '', year: item.year || '',
          poster_path: item.poster_path || '', overview: item.overview || '',
          vote_average: item.vote_average || 0, season: null,
        },
      });
      if (res.ok) { toast('已订阅'); btn.classList.add('done'); btn.textContent = '✓'; }
      else toast(res.error || '订阅失败');
    } catch (err) { toast('订阅失败：' + err.message); }
  }

  // ---------- TMDB 搜索弹层 ----------
  function openSearchModal(initialQuery = '', mediaType = 'multi') {
    openModal(`
      <h2>搜索并订阅</h2>
      <div class="search-row" style="margin-bottom:14px;">
        <input class="input" id="modalSearchInput" placeholder="输入片名…" value="${esc(initialQuery)}">
        <select class="input" id="modalSearchType" style="width:100px;">
          <option value="multi" ${mediaType === 'multi' ? 'selected' : ''}>全部</option>
          <option value="movie" ${mediaType === 'movie' ? 'selected' : ''}>电影</option>
          <option value="tv" ${mediaType === 'tv' ? 'selected' : ''}>剧集</option>
        </select>
        <button class="btn" id="modalSearchBtn">搜索</button>
      </div>
      <div id="modalSearchResults" style="max-height:50vh;overflow:auto;">
        ${emptyState('⌕', '输入片名后搜索')}
      </div>`);
    const run = async () => {
      const q = $('#modalSearchInput').value.trim();
      const mt = $('#modalSearchType').value;
      if (!q) return;
      const box = $('#modalSearchResults');
      box.innerHTML = `<div class="empty">搜索中…</div>`;
      const data = await api('/api/search?' + new URLSearchParams({ q, media_type: mt }).toString());
      if (!data.ok) { box.innerHTML = `<div class="card">${esc(data.error)}</div>`; return; }
      const items = data.items || [];
      if (!items.length) { box.innerHTML = emptyState('⌕', '没有找到结果'); return; }
      box.innerHTML = `<div class="list">` + items.map((it) => {
        const m = it.media_type || (mt === 'multi' ? 'movie' : mt);
        return `
          <div class="row-card" style="padding:10px 12px;">
            <img class="row-poster" style="width:44px;height:66px;" src="${imgUrl(it.poster_path, 'w185')}" alt="">
            <div class="row-main">
              <div class="row-title">${esc(it.title)} <span class="pill">${typeLabel(m)}</span></div>
              <div class="row-sub"><span>${esc(it.year || '—')}</span><span>★ ${stars(it.vote_average) || '—'}</span>
              <span>${esc((it.overview || '').slice(0, 60))}</span></div>
            </div>
            <button class="btn sm" data-go="${m}/${it.tmdb_id}">选择</button>
          </div>`;
      }).join('') + `</div>`;
      $$('[data-go]', box).forEach((b) => b.addEventListener('click', () => {
        closeModal();
        location.hash = `#/detail/${b.dataset.go}`;
      }));
    };
    $('#modalSearchBtn').addEventListener('click', run);
    $('#modalSearchInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') run(); });
    if (initialQuery) run();
  }

  // ==================================================================
  // 详情页
  // ==================================================================
  async function renderDetail(mediaType, tmdbId) {
    setTopbar('', '', '');
    view().innerHTML = `<div class="empty">加载中…</div>`;
    const data = await api(`/api/detail?media_type=${encodeURIComponent(mediaType)}&tmdb_id=${encodeURIComponent(tmdbId)}`);
    if (!data.ok) {
      setTopbar('详情', '', `<button class="btn secondary sm" onclick="history.back()">返回</button>`);
      view().innerHTML = `<div class="card">${esc(data.error || '加载失败')}</div>`;
      return;
    }
    const d = data.detail;
    const subs = data.subscriptions || [];
    const records = data.records || [];
    const history = data.history || [];
    const isTv = d.media_type === 'tv';
    const subSeason = subs.length ? subs.map((s) => (s.season != null ? `S${String(s.season).padStart(2, '0')}` : '全季')).join(' · ') : '';

    const subActions = [];
    if (isTv) {
      const seasonOptions = (d.seasons || []).filter((s) => s.season_number > 0)
        .map((s) => `<option value="${s.season_number}">第 ${s.season_number} 季（${s.episode_count} 集）</option>`).join('');
      subActions.push(`<select class="input" id="detailSeasonSelect" style="width:auto;">${seasonOptions || '<option value="1">第 1 季</option>'}</select>`);
      subActions.push(`<button class="btn" id="detailSubBtn">订阅所选季</button>`);
    } else {
      subActions.push(`<button class="btn" id="detailSubBtn">＋ 订阅</button>`);
    }

    view().innerHTML = `
      <div class="topbar" style="margin-bottom:16px;">
        <button class="btn secondary sm" onclick="history.back()">← 返回</button>
      </div>
      <div class="detail-hero">
        ${d.backdrop_path ? `<img class="detail-backdrop" src="${imgUrl(d.backdrop_path, 'w1280')}" alt="">` : ''}
        <div class="detail-hero-inner">
          ${d.poster_path ? `<img class="detail-poster" src="${imgUrl(d.poster_path, 'w342')}" alt="">` : '<div class="detail-poster poster-ph">🎬</div>'}
          <div class="detail-info">
            <h1 class="detail-title">${esc(d.title)}</h1>
            <div class="detail-orig">${esc(d.original_title || '')} ${d.tagline ? '· ' + esc(d.tagline) : ''}</div>
            <div class="detail-meta">
              <span class="pill">${esc(d.year || '—')}</span>
              <span class="pill">${typeLabel(d.media_type)}</span>
              ${d.vote_average ? `<span class="pill" style="color:#ffd60a;">★ ${stars(d.vote_average)}</span>` : ''}
              ${(d.genres || []).map((g) => `<span class="pill">${esc(g.name)}</span>`).join('')}
              ${d.runtime ? `<span class="pill">${esc(d.runtime)} 分钟</span>` : ''}
            </div>
            <div class="detail-overview">${esc(d.overview || '暂无简介')}</div>
            <div class="detail-actions">
              ${subs.length
                ? `<button class="pill green pill-btn" id="detailUnsubBtn" title="再点一次即取消订阅">已订阅 ${esc(subSeason)} · 再点取消</button>`
                : subActions.join('')}
            </div>
          </div>
        </div>
      </div>

      <div class="detail-section">
        <h2 class="section-title">FBZ 挂载状态</h2>
        ${records.length ? `<div class="list">${records.map(recordCardHtml).join('')}</div>`
          : `<div class="card" style="color:var(--text-3);">目前 FBZ 里还没有这部片的挂载记录。</div>`}
      </div>

      <div class="detail-section">
        <h2 class="section-title">换链历史</h2>
        ${history.length ? `<div class="table-wrap"><table class="tbl">
          <thead><tr><th>时间</th><th>旧分享</th><th>新分享</th><th>结果</th><th>说明</th></tr></thead>
          <tbody>${history.map((h) => `<tr>
            <td class="muted">${esc(h.created_at || '')}</td>
            <td>${esc(h.old_code || '—')}</td>
            <td>${h.new_code ? esc(h.new_code) : '—'}</td>
            <td>${h.ok ? '<span class="pill green">成功</span>' : '<span class="pill red">失败</span>'}</td>
            <td>${esc(h.message || '')}</td>
          </tr>`).join('')}</tbody></table></div>`
          : `<div class="card" style="color:var(--text-3);">暂无换链记录。</div>`}
      </div>

      ${isTv && (d.seasons || []).length ? `
      <div class="detail-section">
        <h2 class="section-title">季信息</h2>
        <div class="table-wrap"><table class="tbl">
          <thead><tr><th>季</th><th>名称</th><th>播出日期</th><th>集数</th></tr></thead>
          <tbody>
            ${d.seasons.filter((s) => s.season_number > 0).map((s) => `<tr>
              <td>S${String(s.season_number).padStart(2, '0')}</td><td>${esc(s.name)}</td>
              <td>${esc(s.air_date || '—')}</td><td>${esc(s.episode_count || 0)}</td></tr>`).join('')}
          </tbody></table></div>
      </div>` : ''}

      ${(d.cast || []).length ? `
      <div class="detail-section">
        <h2 class="section-title">演职员</h2>
        <div class="cast-row">
          ${d.cast.map((c) => `<div class="cast-item">
            ${c.profile_path ? `<img class="cast-avatar" src="${imgUrl(c.profile_path, 'w185')}" alt="">` : '<div class="cast-avatar"></div>'}
            <div class="cast-name">${esc(c.name)}</div><div class="cast-role">${esc(c.character)}</div>
          </div>`).join('')}
        </div>
      </div>` : ''}

      ${(d.similar || []).length ? `
      <div class="detail-section">
        <h2 class="section-title">相似推荐</h2>
        <div class="poster-grid" id="similarGrid">${d.similar.map((it) => posterCardHtml(it)).join('')}</div>
      </div>` : ''}
    `;

    const subBtn = $('#detailSubBtn');
    if (subBtn) {
      subBtn.addEventListener('click', async () => {
        const season = isTv ? Number($('#detailSeasonSelect').value) : null;
        try {
          const res = await api('/api/subscriptions', {
            method: 'POST',
            body: {
              tmdb_id: String(d.tmdb_id), media_type: d.media_type, title: d.title,
              original_title: d.original_title || '', year: d.year || '',
              poster_path: d.poster_path || '', overview: d.overview || '',
              vote_average: d.vote_average || 0, season,
            },
          });
          if (res.ok) { toast('已订阅'); await renderDetail(mediaType, tmdbId); }
          else toast(res.error || '订阅失败');
        } catch (err) { toast('订阅失败：' + err.message); }
      });
    }
    const unsubBtn = $('#detailUnsubBtn');
    if (unsubBtn) {
      unsubBtn.addEventListener('click', async () => {
        if (unsubBtn.classList.contains('busy')) return;
        unsubBtn.classList.add('busy');
        unsubBtn.textContent = '取消中…';
        try {
          for (const s of subs) await api(`/api/subscriptions/${s.id}`, { method: 'DELETE' });
          toast('已取消订阅（缺集任务不会自动补回）');
          await renderDetail(mediaType, tmdbId);
        } catch (err) {
          toast('取消失败：' + (err.message || err));
          await renderDetail(mediaType, tmdbId);
        }
      });
    }
    const sim = $('#similarGrid');
    if (sim) { bindPosterCards(sim); $$('.poster-card', sim).forEach((c) => c.addEventListener('click', () => { location.hash = `#/detail/${c.dataset.mt}/${c.dataset.id}`; })); }
  }

  function statusPill(status) {
    const map = {
      mounted: ['green', '已入库'], expired: ['red', '已失效'], removed: ['red', '挂载已不存在'],
      unmanaged: ['orange', '未纳管'], active: ['blue', '在追'], paused: ['', '已暂停'], completed: ['', '已完结'],
    };
    const [cls, text] = map[status] || ['', status || '—'];
    return `<span class="pill ${cls}">${esc(text)}</span>`;
  }

  function recordCardHtml(rec) {
    const live = rec.live || {};
    const ok = rec.status === 'mounted' && !rec.last_error;
    return `
      <div class="row-card">
        <div class="row-main">
          <div class="row-title">${esc(rec.title || '—')} ${statusPill(rec.status || 'mounted')}
            ${rec.year ? `<span class="pill">${esc(rec.year)}</span>` : ''}
            ${rec.season != null ? `<span class="pill">S${String(rec.season).padStart(2, '0')}</span>` : ''}
          </div>
          <div class="row-sub">
            <span>分享码 ${esc(rec.share_code || '—')}</span>
            <span>mountId ${esc(rec.mount_id || '—')}</span>
            ${rec.library_name ? `<span>${esc(rec.library_name)}</span>` : ''}
            ${rec.checked_at ? `<span>巡检 ${esc(rec.checked_at)}</span>` : ''}
            ${live.fileCount != null ? `<span>文件 ${esc(live.fileCount)}</span>` : ''}
            ${live.lastError ? `<span style="color:var(--danger);">${esc(live.lastError)}</span>` : ''}
          </div>
          <div class="row-meta">
            ${rec.reason ? `<span class="pill">${esc(rec.reason)}</span>` : ''}
            ${rec.last_error ? `<span class="pill red">${esc(rec.last_error)}</span>` : ''}
            ${live.displayPath ? `<span class="pill" style="max-width:100%;overflow:hidden;text-overflow:ellipsis;">${esc(live.displayPath)}</span>` : ''}
          </div>
        </div>
      </div>`;
  }

  // ==================================================================
  // 订阅
  // ==================================================================
  async function renderSubs() {
    setTopbar('订阅', '订阅清单 · 轮巡搜索并推送 FBZ 入库', `
      <button class="btn secondary sm" id="subsSearchBtn">搜索添加</button>
      <button class="btn sm" id="subsRunBtn">立即轮巡搜索</button>`);
    $('#subsSearchBtn').addEventListener('click', () => openSearchModal());
    $('#subsRunBtn').addEventListener('click', async () => {
      const r = await api('/api/run/sync', { method: 'POST', body: {} });
      toast(r.ok ? '搜索任务已开始' : (r.message || '任务正在执行'));
    });
    view().innerHTML = `<div class="empty">加载中…</div>`;
    const data = await api('/api/subscriptions');
    S.subs = data.items || [];
    if (!S.subs.length) {
      view().innerHTML = emptyState('≡', '还没有订阅，去首页排行榜或搜索添加吧');
      return;
    }
    view().innerHTML = `<div class="list">${S.subs.map(subRowHtml).join('')}</div>`;
    bindSubActions();
  }

  function subRowHtml(sub) {
    const rec = sub.record || {};
    const isTv = sub.media_type === 'tv';
    const poster = sub.poster_path
      ? `<img class="row-poster" src="${imgUrl(sub.poster_path, 'w185')}" alt="">`
      : `<div class="row-poster"></div>`;
    return `
      <div class="row-card" data-id="${sub.id}">
        ${poster}
        <div class="row-main">
          <div class="row-title">
            <a href="#/detail/${esc(sub.media_type)}/${esc(sub.tmdb_id)}">${esc(sub.title)}</a>
            ${statusPill(sub.status)}
            ${isTv && sub.season != null ? `<span class="pill">S${String(sub.season).padStart(2, '0')}</span>` : ''}
            <span class="pill">${typeLabel(sub.media_type)}</span>
          </div>
          <div class="row-sub">
            <span>${esc(sub.year || '—')}</span>
            ${sub.vote_average ? `<span>★ ${stars(sub.vote_average)}</span>` : ''}
            ${rec.share_code ? `<span>分享码 ${esc(rec.share_code)}</span>` : '<span>尚未入库</span>'}
            ${rec.mount_id ? `<span>mountId ${esc(rec.mount_id)}</span>` : ''}
            ${rec.checked_at ? `<span>巡检 ${esc(rec.checked_at)}</span>` : ''}
          </div>
          <div class="row-meta">
            ${rec.status ? statusPill(rec.status) : ''}
            ${rec.last_error ? `<span class="pill red">${esc(rec.last_error)}</span>` : ''}
            ${sub.include ? `<span class="pill">包含 ${esc(sub.include)}</span>` : ''}
            ${sub.exclude ? `<span class="pill">排除 ${esc(sub.exclude)}</span>` : ''}
            ${sub.resolution ? `<span class="pill">${esc(sub.resolution)}</span>` : ''}
          </div>
        </div>
        <div class="row-actions">
          <button class="btn sm" data-act="search" data-id="${sub.id}">立即搜索</button>
          <button class="btn sm secondary" data-act="edit" data-id="${sub.id}">规则</button>
          <button class="btn sm secondary" data-act="toggle" data-id="${sub.id}" data-status="${esc(sub.status)}">${sub.status === 'paused' ? '恢复' : '暂停'}</button>
          <button class="btn sm danger" data-act="del" data-id="${sub.id}" data-title="${esc(sub.title)}">删除</button>
        </div>
      </div>`;
  }

  function bindSubActions() {
    $$('[data-act]', view()).forEach((btn) => btn.addEventListener('click', async () => {
      const id = Number(btn.dataset.id);
      const act = btn.dataset.act;
      if (act === 'search') {
        const r = await api(`/api/subscriptions/${id}/search`, { method: 'POST', body: {} });
        toast(r.ok ? '搜索任务已开始' : (r.message || '任务正在执行'));
      } else if (act === 'toggle') {
        const next = btn.dataset.status === 'paused' ? 'active' : 'paused';
        await api(`/api/subscriptions/${id}`, { method: 'PUT', body: { status: next } });
        renderSubs();
      } else if (act === 'del') {
        openModal(`
          <h2>删除订阅</h2>
          <p style="color:var(--text-2);">确认删除《${esc(btn.dataset.title)}》的订阅吗？已有挂载不会自动卸载，删掉的条目也不会被缺集任务自动订阅回来。</p>
          <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:18px;">
            <button class="btn secondary" data-modal-close>取消</button>
            <button class="btn danger" id="confirmDel">删除</button>
          </div>`);
        $('#confirmDel').addEventListener('click', async () => {
          await api(`/api/subscriptions/${id}`, { method: 'DELETE' });
          closeModal();
          toast('已删除（不会再被自动订阅）');
          renderSubs();
        });
      } else if (act === 'edit') {
        const sub = S.subs.find((x) => Number(x.id) === id) || {};
        openModal(`
          <h2>订阅规则 · ${esc(sub.title)}</h2>
          <div class="field" style="margin-bottom:12px;">
            <label>包含词（逗号分隔，任一命中）</label>
            <input class="input" id="editInclude" value="${esc(sub.include || '')}" placeholder="例如：2160p, 中字">
          </div>
          <div class="field" style="margin-bottom:12px;">
            <label>排除词（逗号分隔，命中即淘汰）</label>
            <input class="input" id="editExclude" value="${esc(sub.exclude || '')}" placeholder="例如：Blu-ray, Remux">
          </div>
          <div class="field" style="margin-bottom:16px;">
            <label>限定分辨率（逗号分隔，留空不限制）</label>
            <input class="input" id="editResolution" value="${esc(sub.resolution || '')}" placeholder="例如：2160p,1080p">
          </div>
          <div style="display:flex;justify-content:flex-end;gap:10px;">
            <button class="btn secondary" data-modal-close>取消</button>
            <button class="btn" id="confirmEdit">保存</button>
          </div>`);
        $('#confirmEdit').addEventListener('click', async () => {
          await api(`/api/subscriptions/${id}`, { method: 'PUT', body: {
            include: $('#editInclude').value.trim(),
            exclude: $('#editExclude').value.trim(),
            resolution: $('#editResolution').value.trim(),
          } });
          closeModal();
          toast('规则已保存');
          renderSubs();
        });
      }
    }));
  }

  // ==================================================================
  // 缺集
  // ==================================================================
  async function renderMissing() {
    setTopbar('缺集', 'TMDB 已播集数 vs FBZ 已入库 · 缺集自动订阅', `
      <button class="btn sm" id="missingRunBtn">立即检测</button>`);
    $('#missingRunBtn').addEventListener('click', async () => {
      const r = await api('/api/run/missing', { method: 'POST', body: {} });
      toast(r.ok ? '缺集检测已开始' : (r.message || '任务正在执行'));
    });
    const res = (S.status && S.status.last_missing) || null;
    if (!res) {
      view().innerHTML = emptyState('◑', '还没有检测结果，点击右上角「立即检测」');
      return;
    }
    const st = res.stats || {};
    const rows = res.rows || [];
    view().innerHTML = `
      <div class="stat-row">
        ${statChip('已订阅剧集', st.subs || 0)}
        ${statChip('缺集项', st.missing_items || 0)}
        ${statChip('缺集数', st.missing_episodes || 0)}
        ${statChip('自动订阅', st.auto_subscribed || 0)}
        ${statChip('自动换链', st.fixed || 0)}
      </div>
      <div class="row-sub" style="margin-bottom:12px;">最近检测：${esc(res.finished_at || '')}</div>
      ${rows.length ? `<div class="table-wrap"><table class="tbl">
        <thead><tr><th>剧集</th><th>季</th><th>缺失集</th><th>操作</th><th>说明</th></tr></thead>
        <tbody>${rows.map((r) => `<tr>
          <td><a href="#/detail/tv/${esc(r.tmdb_id)}" style="color:var(--accent);">${esc(r.title)}</a></td>
          <td>S${String(r.season).padStart(2, '0')}</td>
          <td>${esc(fmtMissing(r.missing))}</td>
          <td>${esc(r.action || '')}</td>
          <td>${esc(r.message || '')}</td>
        </tr>`).join('')}</tbody></table></div>`
        : `<div class="card" style="color:var(--text-3);">没有发现缺集。</div>`}
      ${(res.errors || []).length ? `<div class="card" style="margin-top:12px;color:var(--danger);">${esc(res.errors.join('；'))}</div>` : ''}`;
  }

  function statChip(label, num) {
    return `<div class="stat-chip"><div class="num">${esc(num)}</div><div class="lbl">${esc(label)}</div></div>`;
  }

  // ==================================================================
  // 挂载 / 换链
  // ==================================================================
  async function renderMounts() {
    setTopbar('挂载', 'FBZ 115 分享挂载全量 · 失效自动重搜并原地换链', `
      <button class="btn sm" id="mountsRunBtn">立即巡检</button>`);
    $('#mountsRunBtn').addEventListener('click', async () => {
      const r = await api('/api/run/check', { method: 'POST', body: {} });
      toast(r.ok ? '巡检任务已开始' : (r.message || '任务正在执行'));
    });
    const last = (S.status && S.status.last_check) || null;
    const data = await api('/api/mounts?history=100');
    const items = data.items || [];
    const history = data.history || [];
    const st = (last && last.stats) || {};
    view().innerHTML = `
      <div class="stat-row">
        ${statChip('挂载', st.mounts ?? items.length)}
        ${statChip('巡检', st.checked ?? 0)}
        ${statChip('纳管', st.managed ?? 0)}
        ${statChip('未纳管', st.unmanaged ?? 0)}
        ${statChip('失效', st.expired ?? 0)}
        ${statChip('已换链', st.replaced ?? 0)}
        ${statChip('失败', st.failed ?? 0)}
      </div>
      ${last ? `<div class="row-sub" style="margin-bottom:14px;">最近巡检：${esc(last.finished_at || '')}${(last.errors || []).length ? ' · 错误：' + esc(last.errors.join('；')) : ''}</div>` : ''}
      <h2 class="section-title">挂载列表</h2>
      ${items.length ? `<div class="list">${items.map(mountRowHtml).join('')}</div>` : emptyState('◇', '暂无挂载；巡检或入库后会出现')}
      <h2 class="section-title" style="margin-top:24px;">换链历史</h2>
      ${history.length ? `<div class="table-wrap"><table class="tbl">
        <thead><tr><th>时间</th><th>标题</th><th>旧分享</th><th>新分享</th><th>结果</th><th>说明</th></tr></thead>
        <tbody>${history.map((h) => `<tr>
          <td class="muted">${esc(h.created_at || '')}</td>
          <td>${h.tmdb_id ? `<a href="#/detail/tv/${esc(h.tmdb_id)}" style="color:var(--accent);">${esc(h.title || '')}</a>` : esc(h.title || '')}</td>
          <td>${esc(h.old_code || '—')}</td><td>${esc(h.new_code || '—')}</td>
          <td>${h.ok ? '<span class="pill green">成功</span>' : '<span class="pill red">失败</span>'}</td>
          <td>${esc(h.message || '')}</td></tr>`).join('')}</tbody></table></div>`
        : `<div class="card" style="color:var(--text-3);">暂无换链记录。</div>`}`;
  }

  function mountRowHtml(rec) {
    const live = rec.live || {};
    const title = rec.title || '—';
    const link = rec.tmdb_id ? `<a href="#/detail/${esc(rec.media_type || 'tv')}/${esc(rec.tmdb_id)}" style="color:var(--accent);">${esc(title)}</a>` : esc(title);
    return `
      <div class="row-card">
        <div class="row-main">
          <div class="row-title">${link} ${statusPill(rec.status || 'unmanaged')}
            ${rec.year ? `<span class="pill">${esc(rec.year)}</span>` : ''}
            ${rec.season != null ? `<span class="pill">S${String(rec.season).padStart(2, '0')}</span>` : ''}
          </div>
          <div class="row-sub">
            <span>分享码 ${esc(rec.share_code || '—')}</span>
            <span>mountId ${esc(rec.mount_id || '—')}</span>
            ${rec.library_name ? `<span>${esc(rec.library_name)}</span>` : ''}
            ${rec.checked_at ? `<span>巡检 ${esc(rec.checked_at)}</span>` : ''}
            ${live.fileCount != null ? `<span>文件 ${esc(live.fileCount)}</span>` : ''}
            ${live.lastHealthCheckedAt ? `<span>健康检查 ${esc(live.lastHealthCheckedAt)}</span>` : ''}
          </div>
          <div class="row-meta">
            ${rec.last_error ? `<span class="pill red">${esc(rec.last_error)}</span>` : ''}
            ${live.displayPath ? `<span class="pill" style="max-width:100%;overflow:hidden;text-overflow:ellipsis;">${esc(live.displayPath)}</span>` : ''}
          </div>
        </div>
      </div>`;
  }

  // ==================================================================
  // 签到
  // ==================================================================
  async function renderCheckin() {
    setTopbar('签到', '115 枫叶签到 · re0.me 普通签到 / 赌狗签到', '');
    const logs = await api('/api/checkin/logs?limit=60');
    const lastMap = {};
    (logs.items || []).forEach((l) => { if (!lastMap[l.service]) lastMap[l.service] = l; });
    const lastTxt = (svc) => {
      const l = lastMap[svc];
      if (!l) return '暂无记录';
      return `${l.created_at} · ${l.status} · ${l.message}`;
    };
    const running = S.running || {};
    view().innerHTML = `
      <div class="checkin-grid">
        <div class="checkin-card">
          <h3>115 网盘</h3>
          <div class="desc">枫叶签到（安卓端 Cookie）</div>
          <div class="last">${esc(lastTxt('115'))}</div>
          <button class="btn sm" data-checkin="115">立即签到</button>
        </div>
        <div class="checkin-card">
          <h3>re0.me · 普通签到</h3>
          <div class="desc">每日签到（不消耗积分）</div>
          <div class="last">${esc(lastTxt('re0-normal'))}</div>
          <button class="btn sm" data-checkin="re0_normal">立即签到</button>
        </div>
        <div class="checkin-card">
          <h3>re0.me · 赌狗签到</h3>
          <div class="desc">可能消耗积分，默认不参与定时签到</div>
          <div class="last">${esc(lastTxt('re0-gambler'))}</div>
          <button class="btn sm secondary" data-checkin="re0_gambler">立即赌狗签到</button>
        </div>
      </div>
      <div class="row-sub" style="margin-bottom:12px;">Cookie 在「设置 → 签到」里填写。站点限制普通与赌狗每日只能签一种。</div>
      <h2 class="section-title">签到记录</h2>
      ${(logs.items || []).length ? `<div class="table-wrap"><table class="tbl">
        <thead><tr><th>时间</th><th>服务</th><th>状态</th><th>说明</th></tr></thead>
        <tbody>${logs.items.map((l) => `<tr>
          <td class="muted">${esc(l.created_at)}</td><td>${esc(l.service)}</td>
          <td>${l.status === 'success' || l.status === 'already'
            ? `<span class="pill green">${esc(l.status)}</span>`
            : `<span class="pill red">${esc(l.status)}</span>`}</td>
          <td>${esc(l.message)}</td></tr>`).join('')}</tbody></table></div>`
        : `<div class="card" style="color:var(--text-3);">暂无签到记录。</div>`}`;
    $$('[data-checkin]', view()).forEach((b) => b.addEventListener('click', async () => {
      const which = b.dataset.checkin;
      const r = await api('/api/run/checkin', { method: 'POST', body: { which } });
      toast(r.ok ? '签到任务已开始' : (r.message || '任务正在执行'));
    }));
  }

  // ==================================================================
  // 日志
  // ==================================================================
  async function renderLogs() {
    setTopbar('运行日志', '最近任务执行记录', `
      <button class="btn secondary sm" id="logsRefreshBtn">刷新</button>
      <button class="btn secondary sm" id="logsClearBtn">清空</button>`);
    $('#logsRefreshBtn').addEventListener('click', () => renderLogs());
    $('#logsClearBtn').addEventListener('click', async () => {
      await api('/api/logs', { method: 'DELETE' });
      toast('日志已清空');
      renderLogs();
    });
    const data = await api('/api/logs?limit=300');
    const items = data.items || [];
    view().innerHTML = items.length
      ? `<div class="log-box">${items.map((l) => `<div class="log-line">
          <span class="log-time">${esc((l.created_at || '').slice(5))}</span>
          <span class="log-level ${esc(l.level)}">${esc(l.level)}</span>
          <span>${esc(l.message)}</span></div>`).join('')}</div>`
      : emptyState('⌘', '暂无日志');
  }

  // ==================================================================
  // 设置
  // ==================================================================
  async function renderSettings() {
    setTopbar('设置', '所有配置保存在本地 SQLite，无需 .env / 环境变量文件', '');
    const data = await api('/api/settings');
    const c = data.config || {};
    view().innerHTML = `
      <div class="settings-group">
        <h2 class="section-title">TMDB</h2>
        <div class="settings-card">
          <div class="grid-2">
            ${field('tmdb_api_key', 'TMDB API Key', c.tmdb_api_key, 'password', '在 themoviedb.org → 设置 → API 里申请')}
            ${field('tmdb_proxy', 'TMDB 代理（可选）', c.tmdb_proxy, 'text', '例如 http://192.168.1.2:7890')}
            ${field('tmdb_language', '语言', c.tmdb_language, 'text', '默认 zh-CN')}
          </div>
        </div>
      </div>

      <div class="settings-group">
        <h2 class="section-title">盘搜 PanSou</h2>
        <div class="settings-card">
          <div class="grid-2">
            ${field('pansou_url', '盘搜地址（可填多个，逗号分隔）', c.pansou_url, 'text', '自建：http://192.168.x.x:18111，留空用默认公开实例')}
            ${field('pansou_proxy', '盘搜代理（可选）', c.pansou_proxy, 'text', '')}
            ${field('pansou_token', '盘搜 Token（可选）', c.pansou_token, 'password', '')}
            ${field('pansou_timeout', '超时（秒）', c.pansou_timeout, 'number', '')}
          </div>
        </div>
      </div>

      <div class="settings-group">
        <h2 class="section-title">FBZ</h2>
        <div class="settings-card">
          <div class="grid-2">
            ${field('fbz_url', 'FBZ 地址', c.fbz_url, 'text', '例如 http://192.168.10.8:8888')}
            ${field('fbz_token', 'FBZ API Token（X-Emby-Token，admin）', c.fbz_token, 'password', '在 FBZ 后台 API Token 页面生成')}
            ${selectField('fbz_library_type', '目标库', c.fbz_library_type, [['mixed', '自动区分电影与剧集'], ['movie', '115 分享 · 电影'], ['tv', '115 分享 · 剧集']])}
            ${selectField('fbz_nfo_source', 'NFO 来源', c.fbz_nfo_source, [['cloud', '云端'], ['local', '本地'], ['none', '不使用']])}
            ${selectField('fbz_import_policy', '多链接重复处理', c.fbz_import_policy, [['keep_best', '按权重保留最佳版本'], ['skip_duplicate', '跳过相同文件（保留多版本）'], ['overwrite', '全部保留（不去重）']])}
          </div>
          ${toggle('fbz_is_adult', '允许成人内容', c.fbz_is_adult)}
          ${toggle('fbz_auto_probe', '入库时探测音视频规格（较耗流量）', c.fbz_auto_probe)}
        </div>
      </div>

      <div class="settings-group">
        <h2 class="section-title">匹配规则</h2>
        <div class="settings-card">
          ${toggle('match_strict', '严格匹配', c.match_strict, '年份不符 / 资源未标年份直接淘汰，宁缺勿错')}
          ${toggle('include_season', '剧集关键词带季标记', c.include_season, '先搜「名称 S02」，无结果退回「名称」')}
          ${toggle('use_sub_rule', '启用订阅包含/排除词与分辨率规则', c.use_sub_rule)}
          ${toggle('replace_expired', '分享失效后自动重搜并原地换链', c.replace_expired, '调用 FBZ 原生 replace 接口，mountId 不变、不新建挂载')}
          ${toggle('missing_auto_subscribe', '缺集自动订阅', c.missing_auto_subscribe, '扫描 FBZ 库中未订阅的剧集，发现缺集自动创建订阅')}
          ${toggle('missing_auto_fix', '已有订阅缺集时自动换链', c.missing_auto_fix, '缺集时重搜并调用 replace 尝试换成更新更全的分享')}
          <div class="grid-2" style="margin-top:8px;">
            ${field('max_candidates', '每个订阅最多尝试几个候选', c.max_candidates, 'number', '默认 3')}
          </div>
        </div>
      </div>

      <div class="settings-group">
        <h2 class="section-title">定时任务（标准 5 位 cron）</h2>
        <div class="settings-card">
          <div class="grid-2">
            ${field('cron_search', '订阅轮巡搜索', c.cron_search, 'text', '默认 0 */6 * * *（每 6 小时）')}
            ${field('cron_check', '挂载失效巡检', c.cron_check, 'text', '默认 */10 * * * *（每 10 分钟）')}
            ${field('cron_checkin', '每日签到', c.cron_checkin, 'text', '默认 5 8 * * *（每天 08:05）')}
            ${field('cron_missing', '缺集检测', c.cron_missing, 'text', '默认 0 4 * * *（每天 04:00）')}
          </div>
        </div>
      </div>

      <div class="settings-group">
        <h2 class="section-title">通知推送（Telegram + Webhook）</h2>
        <div class="settings-card">
          <div class="grid-2">
            ${field('notify_tg_token', 'Telegram Bot Token', c.notify_tg_token, 'password', '从 @BotFather 获取')}
            ${field('notify_tg_chat_id', 'Telegram Chat ID', c.notify_tg_chat_id, 'text', '你的用户 ID 或群组 ID')}
            ${field('notify_webhook_url', '通用 Webhook 地址', c.notify_webhook_url, 'text', 'POST JSON：{title, text, content, timestamp}')}
            ${field('notify_proxy', '通知代理（可选）', c.notify_proxy, 'text', 'Telegram 需要代理时填写')}
          </div>
        </div>
      </div>

      <div class="settings-group">
        <h2 class="section-title">签到</h2>
        <div class="settings-card">
          ${textareaField('p115_cookie', '115 安卓端 Cookie（需含 UID 字段）', c.p115_cookie)}
          ${textareaField('re0_cookie', 're0.me Cookie', c.re0_cookie)}
          <div class="grid-2" style="margin-top:12px;">
            ${field('re0_ua', 're0.me User-Agent（可选）', c.re0_ua, 'text', '留空用默认 UA')}
            ${field('re0_proxy', 're0.me 代理（可选）', c.re0_proxy, 'text', '')}
          </div>
          ${toggle('re0_normal_enabled', '定时执行 re0.me 普通签到', c.re0_normal_enabled)}
          ${toggle('re0_gambler_enabled', '定时执行 re0.me 赌狗签到（消耗积分）', c.re0_gambler_enabled, '默认关闭，开启前请确认同意消耗积分')}
        </div>
      </div>

      <div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:20px;">
        <button class="btn secondary" id="probeBtn">连通性探测</button>
        <span id="probeResult" style="font-size:13px;color:var(--text-2);align-self:center;"></span>
      </div>

      <div class="save-bar">
        <button class="btn secondary" id="settingsReload">还原</button>
        <button class="btn" id="settingsSave">保存设置</button>
      </div>`;

    $('#settingsSave').addEventListener('click', async () => {
      const payload = {};
      $$('[data-cfg]', view()).forEach((el) => {
        const key = el.dataset.cfg;
        payload[key] = el.type === 'checkbox' ? el.checked : el.value;
      });
      const res = await api('/api/settings', { method: 'POST', body: payload });
      if (res.ok) {
        S.cfg = res.config;
        toast('设置已保存');
      } else toast(res.error || '保存失败');
    });
    $('#settingsReload').addEventListener('click', () => renderSettings());
    $('#probeBtn').addEventListener('click', async () => {
      const box = $('#probeResult');
      box.textContent = '探测中…';
      const res = await api('/api/probe', { method: 'POST', body: {} });
      const d = res.detail || {};
      box.innerHTML = Object.entries(d).map(([k, v]) => `<span style="margin-right:12px;">${esc(k)}：${esc(v)}</span>`).join('');
    });
  }

  function field(key, label, value, type = 'text', hint = '') {
    return `<div class="field">
      <label>${esc(label)}</label>
      <input class="input" data-cfg="${key}" type="${type}" value="${esc(value ?? '')}" autocomplete="off">
      ${hint ? `<span class="hint">${esc(hint)}</span>` : ''}
    </div>`;
  }

  function textareaField(key, label, value) {
    return `<div class="field" style="margin-top:10px;">
      <label>${esc(label)}</label>
      <textarea class="input" data-cfg="${key}" style="max-height:120px;">${esc(value ?? '')}</textarea>
    </div>`;
  }

  function selectField(key, label, value, options) {
    return `<div class="field">
      <label>${esc(label)}</label>
      <select class="input" data-cfg="${key}">
        ${options.map(([v, t]) => `<option value="${v}" ${String(value) === v ? 'selected' : ''}>${esc(t)}</option>`).join('')}
      </select>
    </div>`;
  }

  function toggle(key, label, checked, desc = '') {
    return `<div class="switch">
      <div><div class="label">${esc(label)}</div>${desc ? `<div class="desc">${esc(desc)}</div>` : ''}</div>
      <label><input type="checkbox" data-cfg="${key}" ${checked ? 'checked' : ''}><span class="track"></span></label>
    </div>`;
  }

  // ---------- 启动 ----------
  window.addEventListener('hashchange', () => route());
  bootstrap();
})();