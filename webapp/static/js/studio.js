// modern.js — AI-autoedit Studio NLE

// ── State ────────────────────────────────────────────────────────────────────
let _jobId       = null;
let _frames      = [];     // [{scene, score, duration, path}]
let _timeline    = [];     // [{scene, duration, clip_score, frame_url, energy}]
let _overrides   = {};     // {scene: 'ban' | 'ban-new' | 'include'}
let _removedScenes = new Set(); // dragged from timeline to pool — dashed red, not yet banned
let _pinnedTrack = null;   // music file path (set by modern_music.js)
let _browseRoot  = '';     // stripped from work_dir paths for display
let _timelineMusic = null; // music path from last dry-run (for preview playback)
let _workDir     = '';     // current job work_dir (for clip_path reconstruction)
let _activeCameras = new Set(); // currently visible cameras in pool filter
let _camFilterActive = false;   // true only when the cam checkbox bar is shown
let _photos      = [];     // selected photos: [{path, thumb_url, filename, timestamp}]
let _filterVids  = true;   // pool source filter: video clips visible
let _filterPhotos = true;  // pool source filter: photos visible
let _poolSearch  = '';     // pool search/filter query

// ── Timeline persistence (backend) ───────────────────────────────────────────
let _saveTlTimer = null;
let _savePatternTimer = null;
let _pendingTlSave = null;  // {jobId, payload} — snapshot taken at schedule time
let _tlSaveInflight = null; // PATCH currently in progress (Promise)
function _flushTlSave() {
  if (_saveTlTimer) { clearTimeout(_saveTlTimer); _saveTlTimer = null; }
  if (_pendingTlSave) {
    const { jobId, payload } = _pendingTlSave;
    _pendingTlSave = null;
    // Serialize after any PATCH already in flight, and track this one so
    // Render/Build can await it even after the timer fired.
    const prev = _tlSaveInflight || Promise.resolve();
    const p = prev.catch(() => {})
      .then(() => api.patch(`/api/jobs/${jobId}/params`, payload))
      .then(res => {
        // Failed autosave must stay dirty: re-queue the snapshot (unless a
        // newer edit superseded it) or a later Render ships stale state.
        if (res == null && !_pendingTlSave) {
          _pendingTlSave = { jobId, payload };
          clearTimeout(_saveTlTimer);
          _saveTlTimer = setTimeout(_flushTlSave, 5000);
        }
        return res;
      })
      .finally(() => { if (_tlSaveInflight === p) _tlSaveInflight = null; });
    _tlSaveInflight = p;
  }
  return _tlSaveInflight || Promise.resolve();
}
function _cancelTlSave() {
  // Drop the not-yet-sent snapshot; return the in-flight PATCH (if any) so
  // callers can await it before overwriting server state.
  if (_saveTlTimer) { clearTimeout(_saveTlTimer); _saveTlTimer = null; }
  _pendingTlSave = null;
  return _tlSaveInflight || Promise.resolve();
}
function _saveTimeline(jobId) {
  if (!jobId) return;
  // Pending save for a different project must not be dropped — send it now.
  if (_pendingTlSave && _pendingTlSave.jobId !== jobId) _flushTlSave();
  clearTimeout(_saveTlTimer);
  _pendingTlSave = {
    jobId,
    payload: {
      manual_timeline: JSON.parse(JSON.stringify(_timeline)),
      manual_overrides: { ..._overrides },
    },
  };
  _saveTlTimer = setTimeout(_flushTlSave, 1500);
}
let _marksAt = null;        // job.marks_at the loaded marks belong to
let _i360Running = false;   // 360 scan of the open project (job status stays "done")
function _loadTimeline(job) {
  _marksAt   = job?.marks_at ?? null;
  _overrides = job?.params?.manual_overrides || {};
  const tl = job?.params?.manual_timeline;
  _timeline  = Array.isArray(tl) ? tl : [];
  _showLowPool(null);
}

// Set by Build Timeline when there were fewer than 2 clips per slot.
function _showLowPool(p) {
  const el = document.getElementById('m-timeline-warn');
  if (el) el.textContent = p
    ? _tm('m.low_pool').replace('{clips}', p.clips).replace('{slots}', p.slots) : '';
}

function _sequenceError(data) {
  return data?._status === 409 ? _tm('m.build_busy') : (data?._error || 'check server log');
}
// A scan may have moved the marks to other scene names: take them from the
// server and drop the unsaved snapshot, which still has the old names.
// Returns false when no scan has finished since the marks were loaded.
async function _reloadMarks(jobId) {
  let job = await api.get(`/api/jobs/${jobId}`);
  if (!job || _jobId !== jobId || (job.marks_at ?? null) === _marksAt) return false;
  await _cancelTlSave();
  job = await api.get(`/api/jobs/${jobId}`);
  if (!job || _jobId !== jobId) return false;
  _cancelTlSave();
  _removedScenes.clear();
  _loadTimeline(job);
  drawTimeline();
  await loadPool(jobId);
  return true;
}

// ── API ───────────────────────────────────────────────────────────────────────
const api = {
  async get(url) {
    try { const r = await fetch(url); return r.ok ? r.json() : null; } catch { return null; }
  },
  async post(url, body = {}) {
    try {
      const r = await fetch(url, { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      if (r.ok) return r.json();
      const txt = await r.text().catch(() => '');
      let detail = '';
      try { detail = JSON.parse(txt)?.detail || txt; } catch { detail = txt; }
      return { _error: detail || `HTTP ${r.status}`, _status: r.status };
    } catch { return null; }
  },
  async patch(url, body = {}) {
    try {
      const r = await fetch(url, { method: 'PATCH',
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      return r.ok ? r.json() : null;
    } catch { return null; }
  },
  async del(url) {
    try {
      const r = await fetch(url, { method: 'DELETE' });
      return r.ok;
    } catch { return false; }
  },
};
window._modernApi = api;

// ── Helpers ───────────────────────────────────────────────────────────────────
function trimPath(p) {
  if (!p) return '';
  if (_browseRoot && p.startsWith(_browseRoot + '/')) return p.slice(_browseRoot.length + 1);
  return p.replace(/^\/home\/[^/]+\//, '');
}

// ── Project list ──────────────────────────────────────────────────────────────
let _projSortAsc = false;

// Directory naming has drifted across years of trips (2026-10-10): plain
// YYYY/MM/DD, YYYY/MM-Place/MM.DD, YYYY/MM/DD-Place, YYYY/MM.DD-DD-Place/MM.DD
// (date-range trip + specific day), and YYYY/MM/Place/DD.MM-name (Norwegia/
// Toskania — note DD.MM, reversed from the MM.DD used elsewhere). Parses
// left-to-right, refining as it goes: a later, more specific segment (e.g.
// the exact day under a date-range trip folder) overwrites an earlier,
// coarser guess. Day/month ordering in a "NN.NN" segment is disambiguated
// against whichever month is already known from an ancestor segment —
// works for both MM.DD and DD.MM conventions without hardcoding either.
function _parseProjectLabel(relPath) {
  const segs = (relPath || '').split('/').filter(Boolean);
  let year = null, month = null, day = null, place = null;

  for (const seg of segs) {
    let m;
    if (!year && (m = seg.match(/^(\d{4})$/))) { year = m[1]; continue; }

    // "MM.DD[-DD][-name]" or "DD.MM[-name]" — two dotted numbers, optional
    // day-range, optional trailing name.
    if ((m = seg.match(/^(\d{1,2})\.(\d{1,2})(?:-\d{1,2})?(?:-(.+))?$/))) {
      const a = m[1], b = m[2], nm = m[3];
      if (month && b === month) day = a;
      else if (month && a === month) day = b;
      else { month = a; day = b; }
      if (nm && !place) place = nm;
      continue;
    }

    // "NN-name" — month+place if no month yet, otherwise day+place.
    if ((m = seg.match(/^(\d{1,2})-(.+)$/))) {
      if (!month) { month = m[1]; if (!place) place = m[2]; }
      else { day = m[1]; if (!place) place = m[2]; }
      continue;
    }

    // Bare 1-2 digit segment — month if missing, else day.
    if ((m = seg.match(/^(\d{1,2})$/))) {
      if (!month) month = m[1]; else if (!day) day = m[1];
      continue;
    }

    // Pure name, no digits — the event/place folder (e.g. "Norwegia").
    if (!place) place = seg;
  }

  const line1 = [year, place].filter(Boolean).join(' ') || year || place || '—';
  const line2 = (month && day) ? `${month}.${day}` : (month || day || '');
  return { line1, line2 };
}

function toggleProjectSort() {
  _projSortAsc = !_projSortAsc;
  const btn = document.getElementById('m-sort-btn');
  if (btn) btn.textContent = _projSortAsc ? 'z→a' : 'a→z';
  refreshProjectList();
}
window.toggleProjectSort = toggleProjectSort;

async function deleteProject(id, ev) {
  ev.stopPropagation();
  const job = (await api.get('/api/jobs') || []).find(j => j.id === id);
  const name = trimPath(job?.work_dir) || id;
  if (!confirm(`Remove project "${name}" from list?\n(Files on disk are not deleted)`)) return;
  await fetch(`/api/jobs/${id}/remove`, { method: 'POST' });
  if (_jobId === id) {
    _jobId = null;
    document.getElementById('m-project-name').textContent = 'No project selected';
  }
  refreshProjectList();
}
window.deleteProject = deleteProject;

let _projListFp = '';
async function refreshProjectList() {
  const data = await api.get('/api/jobs') || [];
  const sorted = [...data].sort((a, b) => {
    const cmp = (a.work_dir || '').localeCompare(b.work_dir || '');
    return _projSortAsc ? cmp : -cmp;
  });
  // Skip the rebuild when nothing changed — the 5s poll otherwise replaces
  // the whole list (and kills hover/focus) on every tick.
  const _fp = JSON.stringify([_jobId, _projSortAsc,
                              sorted.map(j => [j.id, j.work_dir])]);
  if (_fp === _projListFp) return;
  _projListFp = _fp;
  const list = document.getElementById('m-project-list');
  if (!list) return;
  const _esc = s => String(s).replace(/[&<>"']/g,
    ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
  list.innerHTML = sorted.map(j => {
    const name = trimPath(j.work_dir) || j.id;
    const { line1, line2 } = _parseProjectLabel(name);
    return `<div class="m-proj-item${j.id === _jobId ? ' active' : ''}"
                 data-id="${j.id}" onclick="openProject('${j.id}')">
              <span class="m-proj-label" title="${_esc(name)}">
                <span class="m-proj-line1">${_esc(line1)}</span>
                <span class="m-proj-line2">${_esc(line2)}</span>
              </span>
              <button class="m-proj-del" onclick="deleteProject('${j.id}',event)" title="Remove project">✕</button>
            </div>`;
  }).join('');
}

async function openProject(id) {
  if (_jobId === id) return;
  // Await the flush: a fast A→B→A hop could otherwise GET the old timeline
  // before the PATCH lands and then persist it over the fresh edit.
  await _flushTlSave();
  _jobId = id;
  _frames = [];
  _timeline = [];
  _overrides = {};
  _pinnedTrack = null;
  _i360Running = false;

  // Disconnect previous job WebSocket and reset per-job UI
  if (_jobWs) { _jobWs.close(); _jobWs = null; }
  clearLog();
  _hideStatus();

  localStorage.setItem('lastJobId', id);
  document.querySelectorAll('.m-proj-item')
    .forEach(el => el.classList.toggle('active', el.dataset.id === id));

  const job = await api.get(`/api/jobs/${id}`);
  if (!job) return;
  if (_jobId !== id) return;   // switched again while awaiting — stale response
  _workDir = job.params?.work_dir || '';
  _loadTimeline(job);  // restore from backend params before loadMusicList runs
  const name = trimPath(job.params?.work_dir) || id;

  // Pattern input
  const cameras = job.params?.cameras || [];
  const patInput = document.getElementById('m-cam-pattern');
  const patRow = document.getElementById('m-pattern-row');
  if (patInput) patInput.value = job.params?.cam_pattern || '';
  if (patRow) patRow.style.display = cameras.length >= 2 ? '' : 'none';
  _updatePatternHint(cameras);
  document.getElementById('m-project-name').textContent = name;
  document.title = `Studio — ${name}`;

  // Reconnect progress if this job is still running
  if (job.status === 'running' || job.status === 'queued') {
    _connectJobProgress(id);
  } else if (job.i360_running) {
    _follow360(id);
  } else {
    _loadLog(id);
  }

  _resultsVideo = null;
  _resultsData  = {};
  const rBtn = document.getElementById('m-btn-results');
  if (rBtn) rBtn.style.display = 'none';
  await loadPool(id);
  _updatePatternHint(cameras);
  drawTimeline();
  if (typeof loadMusicList === 'function') await loadMusicList(id);
  loadResults();
}
window.openProject = openProject;

// ── Pool ──────────────────────────────────────────────────────────────────────
async function loadPool(id) {
  const grid = document.getElementById('m-pool-grid');
  grid.innerHTML = '<div class="m-empty"><span class="m-spinner"></span></div>';

  const [data, ar, ph] = await Promise.all([
    api.get(`/api/jobs/${id}/frames`),
    api.get(`/api/jobs/${id}/analyze-result`).catch(() => null),
    api.get(`/api/jobs/${id}/photos`).catch(() => null),
  ]);
  if (_jobId !== id) return;   // project switched — a late A response must
                               // not populate B's pool
  _frames = (data?.frames ?? data ?? []).sort((a, b) => b.score - a.score);
  _photos = (ph?.photos || []).filter(p => p.selected);
  const gpsBadge = document.getElementById('m-gps-badge');
  if (gpsBadge) gpsBadge.style.display = ar?.gps_detected ? '' : 'none';
  _buildCamFilters();
  _refreshSourceFilterButtons();
  renderPool();
  if (_frames.length > 0 || _photos.length > 0) enableActions(true);
}

// Refresh selected photos (called after Photos modal save)
async function loadPhotos() {
  if (!_jobId) return;
  const jobId = _jobId;
  const ph = await api.get(`/api/jobs/${jobId}/photos`).catch(() => null);
  if (_jobId !== jobId) return;   // project switched — stale response
  _photos = (ph?.photos || []).filter(p => p.selected);
  renderPool();
}
window.loadPhotos = loadPhotos;

function toggleSourceFilter(kind) {
  if (kind === 'vids')   _filterVids   = !_filterVids;
  if (kind === 'photos') _filterPhotos = !_filterPhotos;
  _refreshSourceFilterButtons();
  renderPool();
}
window.toggleSourceFilter = toggleSourceFilter;

let _poolFilterTimer = null;
function filterPool(q) {
  _poolSearch = (q || '').trim();
  // Debounce: each keystroke used to rebuild the whole thumbnail grid.
  clearTimeout(_poolFilterTimer);
  _poolFilterTimer = setTimeout(renderPool, 150);
}
window.filterPool = filterPool;

function _refreshSourceFilterButtons() {
  const v = document.getElementById('m-filter-vids');
  const p = document.getElementById('m-filter-photos');
  if (v) v.classList.toggle('active', _filterVids);
  if (p) p.classList.toggle('active', _filterPhotos);
}

function _buildCamFilters() {
  const bar = document.getElementById('m-cam-filters');
  if (!bar) return;
  const cams = [...new Set(_frames.map(f => f.camera).filter(Boolean))];
  _camFilterActive = cams.length > 1;
  if (cams.length <= 1) { bar.style.display = 'none'; _activeCameras = new Set(cams); return; }
  _activeCameras = new Set(cams);
  bar.style.display = 'flex';
  bar.innerHTML = '';
  for (const cam of cams) {
    const lbl = document.createElement('label');
    lbl.style.cssText = 'display:flex;align-items:center;gap:3px;font-size:10px;color:var(--sub);cursor:pointer;white-space:nowrap';
    const cb = document.createElement('input');
    cb.type = 'checkbox'; cb.checked = true; cb.value = cam;
    cb.onchange = () => {
      if (cb.checked) _activeCameras.add(cam); else _activeCameras.delete(cam);
      renderPool();
    };
    lbl.append(cb, document.createTextNode(cam.split('/').pop()));
    bar.appendChild(lbl);
  }
}

function scoreClass(score) {
  if (score >= 0.85) return 'm-score-hi';
  if (score >= 0.70) return 'm-score-mid';
  if (score >= 0.50) return 'm-score-low';
  return '';
}

function _isBanned(scene) {
  const v = _overrides[scene];
  return v === 'ban' || v === 'ban-new';
}

function toggleBan(scene) {
  if (_isBanned(scene)) {
    delete _overrides[scene];
    _removedScenes.delete(scene);
  } else {
    _overrides[scene] = 'ban-new';
    _removedScenes.delete(scene);
    // Evict from timeline immediately so ban takes effect without rebuilding
    const tIdx = _timeline.findIndex(c => c.scene === scene);
    if (tIdx !== -1) { _timeline.splice(tIdx, 1); drawTimeline(); }
  }
  _saveTimeline(_jobId);
  renderPool();
}

// Include and ban share one slot in _overrides, so setting one clears the other.
function toggleInclude(scene) {
  if (_overrides[scene] === 'include') delete _overrides[scene];
  else _overrides[scene] = 'include';
  _removedScenes.delete(scene);
  _hidePoolCtx();
  _saveTimeline(_jobId);
  renderPool();
}

function _fmtPos(sec) {
  const m = Math.floor(sec / 60), s = Math.floor(sec % 60);
  return `${m}:${String(s).padStart(2, '0')}`;
}

function _makeThumb(scene, frameUrl, score, isBanned, isBannedNew, isRemoved, isInTl, posBadge) {
  const div = document.createElement('div');
  const banCls = isBannedNew ? ' banned banned-new' : (isBanned ? ' banned' : '');
  const tlCls  = isInTl && !isBanned ? ' in-timeline' : '';
  const isIncluded = _overrides[scene] === 'include';
  div.className = `m-thumb ${scoreClass(score)}${banCls}${isRemoved ? ' removed' : ''}${tlCls}${isIncluded ? ' included' : ''}`;
  div.dataset.scene = scene;
  div.draggable = true;
  const scoreLabel = score >= 0.85 ? 'High score (≥0.85) — green border'
                   : score >= 0.70 ? 'Good score (≥0.70) — light green border'
                   : score >= 0.50 ? 'Low score (≥0.50) — yellow border'
                   : 'Very low score (<0.50)';
  div.title = isBanned ? `Banned — click to unban\n${scoreLabel}`
            : isRemoved ? `Removed from timeline — click to ban\n${scoreLabel}`
            : isInTl ? `In timeline — click to ban and remove\n${scoreLabel}`
            : `Click to ban\n${scoreLabel}`;
  const posHtml = posBadge != null
    ? `<span class="m-thumb-pos">${posBadge}</span>`
    : '';
  div.innerHTML = `
    <div class="m-thumb-img">
      <img src="/api/file?path=${encodeURIComponent(frameUrl)}" loading="lazy" draggable="false">
      <span class="m-thumb-score">${score.toFixed(3)}</span>
      ${posHtml}
      <button type="button" class="m-thumb-star" aria-pressed="${isIncluded}">${isIncluded ? '★' : '☆'}</button>
    </div>
    <div class="m-thumb-label"></div>`;
  div.querySelector('.m-thumb-label').textContent = scene;
  const star = div.querySelector('.m-thumb-star');
  const label = _tm(isIncluded ? 'm.include_remove' : 'm.include_add');
  star.title = `${label}\n${_tm('m.tip_include')}`;
  star.setAttribute('aria-label', label);
  star.addEventListener('click', e => { e.stopPropagation(); toggleInclude(scene); });
  // Keep the long-press drag of the thumbnail from arming under the button.
  star.addEventListener('touchstart', e => e.stopPropagation(), { passive: true });
  return div;
}

function _poolSectionHdr(label) {
  const h = document.createElement('div');
  h.className = 'm-pool-section-hdr';
  h.textContent = label;
  return h;
}

function renderPool() {
  const grid  = document.getElementById('m-pool-grid');
  const count = document.getElementById('m-pool-count');
  if (!grid) return;
  if (_frames.length === 0 && _photos.length === 0) {
    grid.innerHTML = '<div class="m-empty">No scenes analyzed yet.</div>';
    if (count) count.textContent = '';
    return;
  }
  const banned     = new Set(Object.keys(_overrides).filter(s => _isBanned(s)));
  const bannedNew  = new Set(Object.keys(_overrides).filter(s => _overrides[s] === 'ban-new'));
  const inTimeline = new Set(_timeline.map(c => c.scene));
  const _sq = _poolSearch.toLowerCase();
  // When the cam bar is shown, an EMPTY selection means "none" — the old
  // `size ? … : all` fallback made unchecking every camera show everything.
  const camFiltered = (_camFilterActive
    ? _frames.filter(f => !f.camera || _activeCameras.has(f.camera))
    : _frames
  ).filter(f => !_sq || f.scene.toLowerCase().includes(_sq));
  const available  = camFiltered.filter(f => !banned.has(f.scene)).length;
  const photosCount = _photos.length;
  const shown = (_filterVids ? available : 0) + (_filterPhotos ? photosCount : 0);
  const total = (_filterVids ? camFiltered.length : 0) + (_filterPhotos ? photosCount : 0);
  if (count) count.textContent = `${shown} / ${total}`;
  grid.innerHTML = '';

  // ── Timeline section: selected clips in chronological order with position ──
  if (_timeline.length > 0) {
    const tlTotal = _timeline.reduce((s, c) => s + (c.duration || 0), 0);
    grid.appendChild(_poolSectionHdr(`▶ In timeline · ${_timeline.length} clips · ${_fmtPos(tlTotal)}`));
    let cumSec = 0;
    for (const slot of _timeline) {
      const isBan    = banned.has(slot.scene);
      const isBanNew = bannedNew.has(slot.scene) || _overrides[slot.scene] === 'ban-new';
      const isRem    = _removedScenes.has(slot.scene);
      const score    = slot.clip_score ?? 0;
      const frameUrl = slot.frame_url || '';
      const div = _makeThumb(slot.scene, frameUrl, score, isBan, isBanNew, isRem, true, _fmtPos(cumSec));
      div.addEventListener('click', () => toggleBan(slot.scene));
      div.addEventListener('contextmenu', e => { e.preventDefault(); _showPoolCtx(e, slot.scene); });
      div.addEventListener('dragstart', onPoolDragStart);
      _bindTouchDrag(div, () => ({ from: 'pool', scene: div.dataset.scene }));
      if (frameUrl) {
        div.addEventListener('mouseenter', () => _showInlinePreview(div, frameUrl));
        div.addEventListener('mouseleave', () => _hideInlinePreview(div));
      }
      grid.appendChild(div);
      cumSec += slot.duration || 0;
    }
    grid.appendChild(_poolSectionHdr('Pool'));
  }

  // ── Photos — only when photos filter active ───────────────────────────────
  const _photosFiltered = _sq ? _photos.filter(ph => (ph.filename||'').toLowerCase().includes(_sq)) : _photos;
  if (_filterPhotos && _photosFiltered.length) {
    for (const ph of _photosFiltered) {
      const div = document.createElement('div');
      div.className = 'm-thumb m-thumb-photo';
      div.title = ph.filename || 'photo';
      div.draggable = true;
      div.innerHTML = `
        <div class="m-thumb-img">
          <img src="${ph.thumb_url || ''}" loading="lazy" draggable="false">
          <span class="m-thumb-score" style="background:#818cf8">📷</span>
        </div>
        <div class="m-thumb-label"></div>`;
      div.querySelector('.m-thumb-label').textContent = ph.filename || '';
      div.addEventListener('dragstart', e => {
        _drag = { from: 'pool', type: 'photo', photo: ph };
        e.dataTransfer.effectAllowed = 'copy';
        e.dataTransfer.setData('text/plain', ph.filename || '');
        div.addEventListener('dragend', () => { _drag = null; }, { once: true });
      });
      _bindTouchDrag(div, () => ({ from: 'pool', type: 'photo', photo: ph }));
      grid.appendChild(div);
    }
  }

  if (!_filterVids) return;
  camFiltered.forEach(f => {
    const isBanned    = banned.has(f.scene);
    const isBannedNew = bannedNew.has(f.scene);
    const isRemoved   = _removedScenes.has(f.scene);
    const isInTl      = inTimeline.has(f.scene);
    const div = _makeThumb(f.scene, f.frame_url, f.score, isBanned, isBannedNew, isRemoved, isInTl, null);
    div.addEventListener('click', () => toggleBan(f.scene));
    div.addEventListener('contextmenu', e => { e.preventDefault(); _showPoolCtx(e, f.scene); });
    div.addEventListener('dragstart', onPoolDragStart);
    _bindTouchDrag(div, () => ({ from: 'pool', scene: div.dataset.scene }));
    div.addEventListener('mouseenter', () => _showInlinePreview(div, f.frame_url));
    div.addEventListener('mouseleave', () => _hideInlinePreview(div));
    grid.appendChild(div);
  });
}

// ── Pool context menu (right-click) ──────────────────────────────────────────
let _ctxScene = null;

function _sourceStem(scene) {
  return scene.replace(/-(scene|clip)-\d+$/, '');
}

function _showPoolCtx(e, scene) {
  _hidePoolCtx();
  _ctxScene = scene;
  const menu  = document.getElementById('m-pool-ctx');
  const label = document.getElementById('m-pool-ctx-label');
  if (!menu) return;
  if (label) label.textContent = _sourceStem(scene);
  const inc = document.getElementById('m-pool-ctx-include');
  if (inc) {
    inc.textContent = _tm(_overrides[scene] === 'include' ? 'm.include_remove' : 'm.include_add');
    inc.title = _tm('m.tip_include');
    inc.onclick = () => toggleInclude(scene);
  }
  menu.style.display = 'block';
  const x = Math.min(e.clientX, window.innerWidth  - menu.offsetWidth  - 8);
  const y = Math.min(e.clientY, window.innerHeight - menu.offsetHeight - 8);
  menu.style.left = x + 'px';
  menu.style.top  = y + 'px';
}

function _hidePoolCtx() {
  const menu = document.getElementById('m-pool-ctx');
  if (menu) menu.style.display = 'none';
  _ctxScene = null;
}

function banSourceFile() {
  if (!_ctxScene) return;
  const stem = _sourceStem(_ctxScene);
  _hidePoolCtx();
  let count = 0;
  for (const f of _frames) {
    if (_sourceStem(f.scene) === stem) {
      _overrides[f.scene] = 'ban-new';
      count++;
    }
  }
  if (count) { renderPool(); _saveTimeline(_jobId); }
}
window.banSourceFile = banSourceFile;

document.addEventListener('click', e => {
  const menu = document.getElementById('m-pool-ctx');
  if (menu && !menu.contains(e.target)) _hidePoolCtx();
});
document.addEventListener('keydown', e => { if (e.key === 'Escape') _hidePoolCtx(); });

// ── Timeline ──────────────────────────────────────────────────────────────────
async function rebuildTimeline() {
  if (!_jobId || !_pinnedTrack) { alert('Pin a music track first.'); return; }
  if (window._timelineBuildBusy) return;
  window._timelineBuildBusy = true;
  // Snapshot the project — in the alternative UI the sidebar stays clickable
  // during Build, and a stale result must never land in another project.
  const jobId = _jobId;

  const overlay = document.getElementById('m-build-overlay');
  const buildBtn = document.getElementById('m-btn-rebuild');
  if (buildBtn) buildBtn.disabled = true;
  if (overlay) overlay.style.display = 'flex';
  // A completed job normally closes its progress socket. Build Timeline is
  // a foreground preview operation, so follow its subprocess output too.
  _connectJobProgress(_jobId, true);

  const _md = (typeof _musicDir !== 'undefined') ? _musicDir : '';
  clearTimeout(_savePatternTimer);
  const _panelPat   = document.getElementById('m-cam-pattern')?.value.trim() ?? '';
  const _settingsPat = document.getElementById('m-settings-cam-pattern')?.value.trim() ?? '';
  const _camPattern = _panelPat || _settingsPat;
  // Clear manual timeline so dry-run rebuilds fresh from pattern.
  // Keep _overrides — backend hard-excludes banned scenes from the dry-run pool.
  // Drop any pending debounced save and wait out an in-flight one — either
  // would restore the old timeline after this PATCH clears it.
  await _cancelTlSave();
  const prevTimeline = _timeline;
  _timeline = [];
  _showLowPool(null);
  await api.patch(`/api/jobs/${jobId}/params`, {
    selected_track: _pinnedTrack,
    manual_timeline: null,
    manual_overrides: _overrides,
    ...(_camPattern ? { cam_pattern: _camPattern } : {}),
    ...(_md ? { music_dir: _md } : {}),
  });
  let data;
  try {
    data = await api.post(`/api/jobs/${jobId}/preview-sequence`);
  } catch (err) {
    if (overlay) overlay.style.display = 'none';
    window._timelineBuildBusy = false;
    if (buildBtn) buildBtn.disabled = false;
    throw err;
  }

  if (overlay) overlay.style.display = 'none';
  window._timelineBuildBusy = false;
  if (buildBtn) buildBtn.disabled = false;
  // Project switched while the dry-run was running — discard the result;
  // applying it would overwrite the other project's timeline on save.
  if (_jobId !== jobId) return;
  if (!data?.sequence) {
    const meta = document.getElementById('m-timeline-meta');
    const msg = _sequenceError(data);
    if (data?._status === 409) {   // nothing was rebuilt: put the timeline back
      _timeline = prevTimeline;
      if (_timeline.length)
        await api.patch(`/api/jobs/${jobId}/params`, { manual_timeline: _timeline });
    }
    if (meta) meta.textContent = `failed: ${msg}`;
    alert(`Sequence failed:\n${msg}`);
    return;
  }
  _timeline = data.sequence;
  _timelineMusic = data.music || null;
  // Promote fresh bans (dashed) → solid: this build is now the "previous" build
  for (const k of Object.keys(_overrides)) {
    if (_overrides[k] === 'ban-new') _overrides[k] = 'ban';
  }
  _removedScenes.clear();
  _saveTimeline(jobId);
  drawTimeline();
  _showLowPool(data.low_pool);
  renderPool();
  enableActions(true);
}
window.rebuildTimeline = rebuildTimeline;

// The pattern letters, as cameras.film_roles() on the server gives them out:
// a looks ahead, b is back together with 360, the phone comes last.
function _filmRoles(cameras, has360) {
  const late = c => ({ phone: 2, back: 1 })[c.toLowerCase()] || 0;
  const roles = cameras.filter(c => c !== '360').sort((a, b) => late(a) - late(b));
  if (roles.length < 2 || late(roles[1]) === 2) {
    if (has360) roles.splice(1, 0, '360');
  } else if (has360) {
    roles[1] += '+360';
  }
  return roles;
}

function _updatePatternHint(cameras) {
  const el = document.getElementById('m-pattern-hint');
  if (!el) return;
  const roles = _filmRoles(cameras || [], _frames.some(f => f.camera === '360'));
  if (roles.length < 2) { el.textContent = ''; return; }
  el.textContent = roles.map((c, i) => `${'abcdefghijklmnopqrstuvwxyz'[i]}=${c}`).join('  ');
}

function saveCamPattern(val) {
  if (!_jobId) return;
  clearTimeout(_savePatternTimer);
  _savePatternTimer = setTimeout(() => {
    api.patch(`/api/jobs/${_jobId}/params`, { cam_pattern: val.trim() });
  }, 600);
}
window.saveCamPattern = saveCamPattern;

function _pinnedTrackObj() {
  if (!_pinnedTrack) return null;
  try { return _allTracks?.find(t => t.file === _pinnedTrack) || null; } catch { return null; }
}


// drawTimeline — builds clip DOM elements in the timeline track
function drawTimeline() {
  const clipTrack  = document.getElementById('m-clip-track');
  const musicBar   = document.getElementById('m-music-bar');
  const musicLabel = document.getElementById('m-music-label');
  const meta       = document.getElementById('m-timeline-meta');
  if (!clipTrack) return;

  const totalDur = _timeline.reduce((s, c) => s + c.duration, 0);
  const trackObj = _pinnedTrackObj();
  const musicDur = trackObj?.duration || 0;

  const refDur = Math.max(musicDur || 0, totalDur || 0) || 1;

  // Clear FIRST, then measure with getBoundingClientRect (forces reflow, sub-px accurate).
  clipTrack.innerHTML = '';
  const trackW = Math.floor(clipTrack.getBoundingClientRect().width);
  if (!trackW) {
    // Hidden (mobile Pool tab): don't spin rAF forever — mark dirty and let
    // the tab switch redraw. Visible zero-width is a transient layout state.
    if (clipTrack.offsetParent === null) { window._tlNeedsRedraw = true; return; }
    requestAnimationFrame(drawTimeline);
    return;
  }
  const ruler = document.getElementById('m-time-ruler');

  if (meta) {
    if (musicDur > 0)
      meta.textContent = `${_timeline.length} clips · ${fmtSec(totalDur)} / ${fmtSec(musicDur)}`;
    else
      meta.textContent = `${_timeline.length} clips · ${fmtSec(totalDur)}`;
  }

  // Music bar: px width relative to clip track content area (same reference as clip %).
  if (musicBar) {
    const musicW = musicDur > 0 ? Math.round(musicDur / refDur * trackW) : trackW;
    musicBar.style.width    = musicW + 'px';
    musicBar.style.minWidth = '';
    musicBar.style.flex     = 'none';
    const name = trackObj?.title || (_pinnedTrack?.split('/').pop() || '');
    if (musicLabel) musicLabel.textContent = name
      ? `${name}${musicDur > 0 ? ' · ' + fmtSec(musicDur) : ''}`
      : 'no track selected';
  }

  // Ruler ticks in px — same reference as music bar.
  if (ruler) {
    ruler.innerHTML = '';
    ruler.style.width = trackW + 'px';
    const step = refDur <= 30 ? 5 : refDur <= 120 ? 10 : refDur <= 300 ? 30 : 60;
    const majorEvery = step <= 10 ? 4 : 2;
    for (let s = 0; s <= refDur; s += step) {
      const x = Math.round(s / refDur * trackW);
      const isMajor = (s / step) % majorEvery === 0;
      const tick = document.createElement('div');
      tick.className = 'm-ruler-tick' + (isMajor ? ' major' : '');
      tick.style.left = x + 'px';
      ruler.appendChild(tick);
      if (isMajor) {
        const lbl = document.createElement('div');
        lbl.className = 'm-ruler-label';
        lbl.style.left = x + 'px';
        lbl.textContent = fmtSec(s);
        ruler.appendChild(lbl);
      }
    }
  }

  const makeInsert = insertIdx => {
    const z = document.createElement('div');
    z.className = 'm-clip-insert';
    z.dataset.insertIdx = insertIdx;   // touch layer resolves zones by index
    z.addEventListener('dragover',  e => { e.preventDefault(); z.classList.add('active'); });
    z.addEventListener('dragleave', () => z.classList.remove('active'));
    z.addEventListener('drop', e => { e.preventDefault(); z.classList.remove('active'); handleInsert(insertIdx); });
    return z;
  };

  const INSERT_PX = 3;
  const clipAreaW = Math.max(1, trackW - (_timeline.length + 1) * INSERT_PX);

  clipTrack.appendChild(makeInsert(0));
  _timeline.forEach((slot, idx) => {
    const w = Math.round(slot.duration / refDur * clipAreaW) + 'px';

    const div = document.createElement('div');
    div.className = 'm-clip';
    div.style.flex  = '0 0 ' + w;
    div.style.width = w;
    div.dataset.idx = idx;
    div.draggable = true;

    if (slot.type === 'photo') {
      const imgSrc = slot.frame_url ? `/api/file?path=${encodeURIComponent(slot.frame_url)}` : null;
      div.dataset.scene = slot.scene || ('photo_' + idx);
      div.title = `photo · ${slot.duration.toFixed(1)}s`;
      div.style.outline = '2px solid #818cf8';
      div.innerHTML = `
        <div class="m-clip-thumb">
          ${imgSrc ? `<img src="${imgSrc}" loading="lazy" draggable="false">` : '<span style="font-size:16px;display:flex;align-items:center;justify-content:center;height:100%">🖼</span>'}
          <div class="m-clip-score-bar" style="background:#818cf8"></div>
        </div>
        <div class="m-clip-ts">${fmtSec(slot.music_start ?? 0)}</div>
        <div class="m-clip-dur">${slot.duration.toFixed(1)}s</div>`;
      if (imgSrc) {
        div.addEventListener('mouseenter', () => _showTlPhotoPreview(div, imgSrc));
        div.addEventListener('mouseleave', _hideTlPreview);
      }
    } else {
      const scoreColor = slot.clip_score >= 0.85 ? '#22c55e'
                       : slot.clip_score >= 0.70 ? '#4ade80'
                       : slot.clip_score >= 0.50 ? '#facc15' : '#475569';
      const frameObj = _frames.find(f => f.scene === slot.scene);
      const frameUrl = frameObj?.frame_url || slot.frame_url || null;
      const imgSrc   = frameUrl ? `/api/file?path=${encodeURIComponent(frameUrl)}` : null;
      div.dataset.scene = slot.scene;
      div.title = `${slot.scene} · ${slot.duration.toFixed(1)}s · score ${slot.clip_score?.toFixed(3)}`;
      div.innerHTML = `
        <div class="m-clip-thumb">
          ${imgSrc ? `<img src="${imgSrc}" loading="lazy" draggable="false">` : ''}
          <div class="m-clip-score-bar" style="background:${scoreColor}"></div>
        </div>
        <div class="m-clip-ts">${fmtSec(slot.music_start ?? 0)}</div>
        <div class="m-clip-dur">${slot.duration.toFixed(1)}s</div>`;
      div.addEventListener('mouseenter', () => _showTlPreview(div, frameUrl));
      div.addEventListener('mouseleave', _hideTlPreview);
    }

    div.addEventListener('dragstart', onClipDragStart);
    _bindTouchDrag(div, () => ({
      from: 'timeline',
      scene: _timeline[parseInt(div.dataset.idx)]?.scene,
      idx: parseInt(div.dataset.idx),
    }));
    div.addEventListener('dblclick',  () => removeClip(idx));
    clipTrack.appendChild(div);
    clipTrack.appendChild(makeInsert(idx + 1));
  });
}

// ── Timeline clip hover preview ───────────────────────────────────────────────
let _tlPvTimer = null;

function _showTlPreview(clipEl, frameUrl) {
  clearTimeout(_tlPvTimer);
  if (!frameUrl) return;
  _tlPvTimer = setTimeout(() => {
    if (_drag) return;
    const pv = document.getElementById('m-tl-preview');
    if (!pv) return;
    const clipPath = _clipPath(frameUrl);
    if (!clipPath) return;
    const src = clipPath.startsWith('/data/') ? clipPath : `/api/file?path=${encodeURIComponent(clipPath)}`;
    const pi = document.getElementById('m-tl-preview-img');
    if (pi) { pi.style.display = 'none'; pi.src = ''; }
    const v = pv.querySelector('video');
    if (v) v.style.display = '';
    if (v && v.src !== src) { v.src = src; v.load(); }
    if (v) v.play().catch(() => {});
    pv.style.display = 'block';   // measure actual size — CSS shrinks it to
                                   // 220px on phone (hardcoded 484/278 used
                                   // to render it off-screen, Codex #11)
    const pvW = pv.offsetWidth  || 484;
    const pvH = pv.offsetHeight || 278;
    const rect = clipEl.getBoundingClientRect();
    const wrap  = document.getElementById('m-timeline-wrap');
    const wRect = wrap?.getBoundingClientRect();
    pv.style.left = Math.max(4, Math.min(rect.left, window.innerWidth - pvW - 4)) + 'px';
    pv.style.top  = Math.max(4, wRect ? (wRect.top - pvH) : (rect.top - pvH)) + 'px';
  }, 1000);
}

function _hideTlPreview() {
  clearTimeout(_tlPvTimer);
  const pv = document.getElementById('m-tl-preview');
  if (!pv) return;
  pv.style.display = 'none';
  const v = pv.querySelector('video');
  if (v) { v.pause(); v.src = ''; v.load(); }
  const pi = document.getElementById('m-tl-preview-img');
  if (pi) { pi.style.display = 'none'; pi.src = ''; }
}

function _showTlPhotoPreview(clipEl, imgSrc) {
  clearTimeout(_tlPvTimer);
  if (!imgSrc) return;
  _tlPvTimer = setTimeout(() => {
    if (_drag) return;
    const pv = document.getElementById('m-tl-preview');
    if (!pv) return;
    const v  = pv.querySelector('video');
    const pi = document.getElementById('m-tl-preview-img');
    if (!pi) return;
    if (v) { v.pause(); v.src = ''; v.style.display = 'none'; }
    pi.src = imgSrc;
    pi.style.display = 'block';
    pv.style.display = 'block';   // measure actual size (see _showTlPreview)
    const pvW = pv.offsetWidth  || 484;
    const pvH = pv.offsetHeight || 278;
    const rect = clipEl.getBoundingClientRect();
    const wrap  = document.getElementById('m-timeline-wrap');
    const wRect = wrap?.getBoundingClientRect();
    pv.style.left = Math.max(4, Math.min(rect.left, window.innerWidth - pvW - 4)) + 'px';
    pv.style.top  = Math.max(4, wRect ? (wRect.top - pvH) : (rect.top - pvH)) + 'px';
  }, 400);
}

function removeClip(idx) {
  const scene = _timeline[idx]?.scene;
  // Removed-from-timeline bans count as fresh (since last Build) — dashed border
  if (scene) _overrides[scene] = 'ban-new';
  _timeline.splice(idx, 1);
  _saveTimeline(_jobId);
  drawTimeline();
  renderPool();
}

// ── Drag & Drop ───────────────────────────────────────────────────────────────
let _drag = null;   // { from: 'pool'|'timeline', scene, idx }

// ── Touch drag (HTML5 DnD has no touch support) ──────────────────────────────
// Long-press (300ms) arms the drag, then touchmove tracks the finger and
// touchend drops through the same _drag/handleInsert path as mouse DnD.
let _touchDrag = null;   // { el, getDrag, x, y, active, timer }
let _touchZone = null;   // currently highlighted .m-clip-insert

function _bindTouchDrag(el, getDrag) {
  el.addEventListener('touchstart', e => {
    if (e.touches.length !== 1) return;
    const t = e.touches[0];
    _touchDrag = {
      el, getDrag, x: t.clientX, y: t.clientY, active: false,
      timer: setTimeout(() => {
        if (!_touchDrag || _touchDrag.el !== el) return;
        _touchDrag.active = true;
        _drag = getDrag();
        el.classList.add('touch-dragging');
      }, 300),
    };
  }, { passive: true });
}

function _touchFindZone(x, y) {
  const el = document.elementFromPoint(x, y);
  if (!el || !el.closest) return null;
  const z = el.closest('.m-clip-insert');
  if (z) return z;
  // The 3px zones are hopeless finger targets — fall back to the nearest
  // clip and pick the zone on the side the finger is on.
  const clip = el.closest('.m-track-clips > [data-idx]');
  if (clip) {
    const r = clip.getBoundingClientRect();
    const i = parseInt(clip.dataset.idx) + (x > r.left + r.width / 2 ? 1 : 0);
    return clip.parentElement.querySelector(`.m-clip-insert[data-insert-idx="${i}"]`);
  }
  return null;
}

function _touchDragCleanup(dropped) {
  if (!_touchDrag) return;
  clearTimeout(_touchDrag.timer);
  _touchDrag.el.classList.remove('touch-dragging');
  if (dropped && _touchDrag.active && _touchZone)
    handleInsert(parseInt(_touchZone.dataset.insertIdx));
  if (_touchZone) _touchZone.classList.remove('active');
  _touchZone = null;
  _drag = null;
  _touchDrag = null;
}

document.addEventListener('touchmove', e => {
  if (!_touchDrag) return;
  const t = e.touches[0];
  if (!_touchDrag.active) {
    // Finger moved before the long-press fired — it's a scroll, not a drag.
    if (Math.hypot(t.clientX - _touchDrag.x, t.clientY - _touchDrag.y) > 10) {
      clearTimeout(_touchDrag.timer);
      _touchDrag = null;
    }
    return;
  }
  e.preventDefault();
  const z = _touchFindZone(t.clientX, t.clientY);
  if (_touchZone && _touchZone !== z) _touchZone.classList.remove('active');
  _touchZone = z;
  if (z) z.classList.add('active');
}, { passive: false });

document.addEventListener('touchend',    () => _touchDragCleanup(true));
document.addEventListener('touchcancel', () => _touchDragCleanup(false));

function onPoolDragStart(e) {
  _drag = { from: 'pool', scene: e.currentTarget.dataset.scene };
  e.dataTransfer.effectAllowed = 'copy';
  e.dataTransfer.setData('text/plain', _drag.scene);
  e.currentTarget.addEventListener('dragend', () => { _drag = null; }, { once: true });
}

function onClipDragStart(e) {
  const idx = parseInt(e.currentTarget.dataset.idx);
  _drag = { from: 'timeline', scene: _timeline[idx]?.scene, idx };
  e.dataTransfer.effectAllowed = 'move';
  e.dataTransfer.setData('text/plain', _drag.scene || '');
  e.stopPropagation();
  e.currentTarget.addEventListener('dragend', () => { _drag = null; }, { once: true });
}

// Insert at position: handles pool→timeline and timeline reorder
function handleInsert(insertIdx) {
  if (!_drag) return;
  if (_drag.from === 'pool' && _drag.type === 'photo') {
    const ph = _drag.photo;
    const existingSlot = _timeline[insertIdx];
    const dur = existingSlot ? existingSlot.duration : 3;
    _timeline.splice(insertIdx, 0, {
      type: 'photo',
      scene: 'photo_' + ph.filename,
      path: ph.path,                       // renderer requires entry["path"]
      frame_url: ph.thumb_url || ph.path,
      duration: dur,
      clip_score: 0,
      energy: 0.5,
    });
  } else if (_drag.from === 'pool') {
    const frame = _frames.find(f => f.scene === _drag.scene);
    if (!frame) return;
    if (_isBanned(frame.scene)) delete _overrides[frame.scene];

    // Inherit duration from the existing slot at that position (preserves music sync).
    // Fall back to scene duration only if inserting at end or timeline is empty.
    const existingSlot = _timeline[insertIdx];
    const slotDur = (existingSlot && existingSlot.duration < frame.duration)
      ? existingSlot.duration
      : frame.duration;

    // clip_ss: center on the best CLIP-scored frame (_f0=25%, _f1=50%, _f2=75%)
    const url = frame.frame_url || '';
    const pct = url.includes('_f0') ? 0.25 : url.includes('_f2') ? 0.75 : 0.50;
    const bestT = pct * frame.duration;
    const clip_ss = Math.max(0, Math.min(bestT - slotDur / 2, frame.duration - slotDur));

    _timeline.splice(insertIdx, 0, {
      scene: frame.scene, duration: slotDur,
      clip_score: frame.score, frame_url: frame.frame_url || null, energy: 0.5,
      clip_path: _workDir ? _workDir + '/_autoframe/autocut/' + frame.scene + '.mp4' : '',
      clip_ss,
    });
  } else {
    const from = _drag.idx;
    const [moved] = _timeline.splice(from, 1);
    _timeline.splice(insertIdx > from ? insertIdx - 1 : insertIdx, 0, moved);
  }
  _drag = null;
  _saveTimeline(_jobId);
  drawTimeline();
  renderPool();
}

function _setupPoolDropTarget() {
  const grid = document.getElementById('m-pool-grid');
  if (!grid) return;
  grid.addEventListener('dragover', e => {
    if (_drag?.from === 'timeline') { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; }
  });
  grid.addEventListener('drop', e => {
    e.preventDefault();
    if (_drag?.from !== 'timeline') return;
    const scene = _timeline[_drag.idx]?.scene;
    _timeline.splice(_drag.idx, 1);
    _drag = null;
    // Drag-out from timeline = fresh ban (dashed red), persisted via manual_overrides
    if (scene) _overrides[scene] = 'ban-new';
    _saveTimeline(_jobId);
    drawTimeline();
    renderPool();
  });
}

// ── Job progress WebSocket ────────────────────────────────────────────────────
function _phaseLabel(phase) {
  return (typeof _tm === 'function' ? _tm('misc.phase.' + phase) : null) || phase;
}
let _jobWs = null;

function _showStatus(phase, text, pct, state) {
  const bar  = document.getElementById('m-job-status');
  const ph   = document.getElementById('m-job-phase');
  const fill = document.getElementById('m-job-bar-fill');
  const txt  = document.getElementById('m-job-text');
  const cancel = document.getElementById('m-btn-cancel');
  if (!bar) return;
  bar.style.display = '';
  if (ph)  ph.textContent  = phase;
  if (txt) txt.textContent = text;
  fill.className = state === 'done' ? 'm-job-bar-fill done'
                 : state === 'error' ? 'm-job-bar-fill error'
                 : pct === null ? 'm-job-bar-fill indeterminate' : '';
  if (pct !== null) fill.style.width = pct + '%';
  if (cancel) cancel.style.display = state === 'running' ? '' : 'none';
}

function _hideStatus() {
  const bar = document.getElementById('m-job-status');
  if (bar) bar.style.display = 'none';
  _clearWorkerBars();
}

const _workerBars = {};
function _clearWorkerBars() {
  const c = document.getElementById('m-worker-bars');
  if (c) { c.innerHTML = ''; c.style.display = 'none'; }
  for (const k in _workerBars) delete _workerBars[k];
}
function _updateWorkerBar(slot, pct, curr, total, done) {
  const c = document.getElementById('m-worker-bars');
  if (!c) return;
  if (done) {
    delete _workerBars[slot];
    const row = document.getElementById(`m-wbar-${slot}`);
    if (row) row.remove();
    if (Object.keys(_workerBars).length === 0) c.style.display = 'none';
    return;
  }
  c.style.display = '';
  _workerBars[slot] = pct;
  let row = document.getElementById(`m-wbar-${slot}`);
  if (!row) {
    row = document.createElement('div');
    row.className = 'm-worker-row';
    row.id = `m-wbar-${slot}`;
    row.innerHTML = `<span class="m-worker-label">enc ${slot + 1}</span>` +
      `<div class="m-worker-track"><div class="m-worker-fill" id="m-wfill-${slot}"></div></div>` +
      `<span class="m-worker-pct" id="m-wpct-${slot}">0%</span>` +
      `<span class="m-worker-clip" id="m-wclip-${slot}"></span>`;
    c.appendChild(row);
  }
  const fill = document.getElementById(`m-wfill-${slot}`);
  const pctEl = document.getElementById(`m-wpct-${slot}`);
  const clipEl = document.getElementById(`m-wclip-${slot}`);
  if (fill)  fill.style.width = pct + '%';
  if (pctEl) pctEl.textContent = pct + '%';
  if (clipEl && curr != null) clipEl.textContent = `${curr}/${total}`;
}

function _fmtEta(sec) {
  if (sec < 5)  return '< 5s';
  if (sec < 60) return `~${Math.round(sec)}s`;
  const m = Math.floor(sec / 60), s = Math.round(sec % 60);
  return s > 0 ? `~${m}m ${s}s` : `~${m}m`;
}

function _follow360(jobId) {
  _i360Running = true;
  _connectJobProgress(jobId, true);
}
window._follow360 = _follow360;

function _connectJobProgress(jobId, followDone = false) {
  if (_jobWs) { _jobWs.close(); _jobWs = null; }
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${proto}://${location.host}/ws/${jobId}${followDone ? '?follow=1' : ''}`);
  _jobWs = ws;
  let total = 0;
  let current = 0;
  let startTime = null;
  let currentPhase = _i360Running ? 'analyzing' : 'rendering';
  let followWaiting = followDone;

  const PROGRESS = /\[\s*(\d+)\s*\/\s*(\d+)\s*\](.*)/;
  const showProgress = line => {
    const m = line.match(PROGRESS);
    if (m) {
      // Counting from the start again = another step, with a pace of its own
      if (!startTime || parseInt(m[1]) < current || parseInt(m[2]) !== total) startTime = Date.now();
      current = parseInt(m[1]);
      total   = parseInt(m[2]);
      const pct = total > 0 ? Math.round(current / total * 100) : null;
      const desc = m[3].trim().replace(/\.{2,}$/, '').trim();
      let label = desc ? desc.substring(0, 55) : `${current} / ${total}`;
      if (current > 0 && total > current && Date.now() > startTime + 1000) {
        const elapsed = (Date.now() - startTime) / 1000;
        const eta = elapsed / current * (total - current);
        label += `  ETA ${_fmtEta(eta)}`;
      }
      _showStatus(_phaseLabel(currentPhase), label, pct, 'running');
    }
  };

  ws.onmessage = e => {
    let msg;
    try { msg = JSON.parse(e.data); } catch { return; }

    if (msg.type === 'status') {
      const st = msg.status;
      if (st === 'running') {
        followWaiting = false;
        currentPhase = msg.phase || 'rendering';
        _showStatus(_phaseLabel(currentPhase), '', null, 'running');
        _clearWorkerBars();
        _setRenderBusy(true);
      } else if (st === 'done') {
        // Follow-mode sockets initially receive the job's old "done" state
        // before Build Timeline changes it to a live timeline operation.
        if (followWaiting && (window._timelineBuildBusy || _i360Running)) return;
        _showStatus('done', '✓ complete', 100, 'done');
        _setRenderBusy(false);
        ws.close();
        setTimeout(_hideStatus, 4000);
        loadResults();
        _reloadMarks(jobId).then(reloaded => {
          if (!reloaded && _jobId) loadPool(_jobId);
        });
      } else if (st === 'failed' || st === 'killed') {
        // Follow-mode: the socket first replays the job's OLD terminal status
        // (a previously failed/killed render) — ignore it, keep following.
        if (followWaiting && (window._timelineBuildBusy || _i360Running)) return;
        _showStatus('failed', '✗ ' + (st === 'killed' ? 'cancelled' : 'error'), 100, 'error');
        _clearWorkerBars();
        _setRenderBusy(false);
        ws.close();
      }
    } else if (msg.type === 'log') {
      _appendLog(msg.line);
      showProgress(msg.line);
    } else if (msg.type === 'log_history') {
      // The whole log so far, once per connection
      _setLog(msg.lines);
      if (!followWaiting) showProgress(msg.lines.findLast(l => PROGRESS.test(l)) || '');
    } else if (msg.type === 'i360_status') {
      _i360Running = false;
      _hideStatus();
      ws.close();
      _reloadMarks(jobId);
    } else if (msg.type === 'shorts_status') {
      if (msg.running) {
        _showStatus('shorts', 'Generating short…', null, 'running');
        _setShortsRenderBusy(true);
      } else {
        _setShortsRenderBusy(false);
        if (msg.status === 'done') {
          _showStatus('shorts', '✓ Short ready', 100, 'done');
          setTimeout(_hideStatus, 3000);
          loadResults();
        } else {
          _showStatus('shorts', '✗ Shorts failed', 100, 'error');
          setTimeout(_hideStatus, 4000);
        }
      }
    } else if (msg.type === 'shorts_batch_progress') {
      _showStatus('shorts', `Short ${msg.done}/${msg.total}`, msg.pct, 'running');
    } else if (msg.type === 'worker_progress') {
      _updateWorkerBar(msg.slot, msg.pct ?? 0, msg.curr, msg.total, msg.state === 'done');
    }
  };
  ws.onclose = () => {
    if (_jobWs !== ws) return;
    _jobWs = null;
    // Server restart / network blip: reconnect if the job may still be
    // running — otherwise progress freezes and Render stays disabled.
    setTimeout(async () => {
      if (_jobId !== jobId || _jobWs) return;
      const j = await api.get(`/api/jobs/${jobId}`).catch(() => null);
      if (_jobId !== jobId || _jobWs) return;
      if (j && (j.status === 'running' || j.status === 'queued')) {
        _connectJobProgress(jobId, followDone);
      } else if (j?.i360_running) {
        _follow360(jobId);
      } else if (j) {
        _i360Running = false;
        _setRenderBusy(false);
        loadResults();
        _reloadMarks(jobId);
      }
    }, 3000);
  };
}
window._connectJobProgress = _connectJobProgress;

// 2026-10-10: mobile browsers suspend JS (and with it the job-progress
// WebSocket's event loop) while a tab is backgrounded — screen lock, app
// switch. No 'close' event fires while suspended, so the ws.onclose
// reconnect-and-resync logic above never runs: a job that finishes while
// the phone is locked leaves Render/Shorts buttons and the status bar
// stuck showing "busy" forever, even though the server already moved on
// (confirmed in production: GPU/VRAM idle, job status="done" on disk, UI
// still showing "Rendering…"/"⏳ Encoding…"). Re-check real job/shorts
// status whenever the tab becomes visible again.
async function _resyncJobStatus() {
  if (!_jobId) return;
  const jobId = _jobId;
  const j = await api.get(`/api/jobs/${jobId}`).catch(() => null);
  if (!j || _jobId !== jobId) return;

  const stillRunning = j.status === 'running' || j.status === 'queued';
  if (stillRunning) {
    _setRenderBusy(true);
    if (!_jobWs) _connectJobProgress(jobId, true);
  } else if (j.i360_running) {
    _setRenderBusy(false);
    if (!_jobWs) _follow360(jobId);
    return;
  } else {
    _i360Running = false;
    _setRenderBusy(false);
    if (_jobWs) { _jobWs.close(); _jobWs = null; }
    _hideStatus();
  }

  _setShortsRenderBusy(!!j.shorts_running);
  if (!j.shorts_running && !stillRunning) {
    loadResults();
    if (!await _reloadMarks(jobId)) loadPool(jobId);
  }
}
window._resyncJobStatus = _resyncJobStatus;

document.addEventListener('visibilitychange', () => {
  // A suspended tab would send its pending save only after waking up, over the
  // marks a scan has moved in the meantime.
  if (document.hidden) _flushTlSave();
  else _resyncJobStatus();
});

// Busy/idle button labels through i18n — hardcoded English here used to
// overwrite the translated captions applied via data-i18n.
// 2026-10-10: these buttons now have an icon span that must survive a
// busy/idle cycle (see m-btn-icon/m-btn-label, mobile icon-only fix) — the
// i18n data lives on the inner .m-btn-label span, not the button itself,
// so every helper here targets that child, never el.textContent directly.
function _btnLabelTarget(el) {
  return (el && el.querySelector('.m-btn-label')) || el;
}
function _btnIdle(id) {
  const el = document.getElementById(id);
  if (!el) return;
  const target = _btnLabelTarget(el);
  if (target.dataset.i18n && typeof _tm === 'function')
    target.textContent = _tm(target.dataset.i18n);
}
function _setRenderBusy(busy) {
  ['m-btn-render'].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    el.disabled = busy;
    if (busy) _btnLabelTarget(el).textContent = _tm('m.busy_render');
    else _btnIdle(id);
  });
}

function _setShortsRenderBusy(busy) {
  const el = document.getElementById('m-btn-shorts');
  if (!el) return;
  el.disabled = busy;
  if (busy) _btnLabelTarget(el).textContent = _tm('m.busy_shorts');
  else _btnIdle('m-btn-shorts');
}

// ── Log modal ──────────────────────────────────────────────────────────────────
let _logLines     = [];
let _logDrawn     = 0;   // lines already in the window
let _logFrame     = 0;
let _logModalOpen = false;

function _logRow(line) {
  const div = document.createElement('div');
  div.className = 'll' + (/error|fail/i.test(line) ? ' err' : '');
  div.textContent = line;
  return div;
}

// Adds a line to the buffer; a progress line replaces the one before it.
function _pushLog(line) {
  const replaces = (line.startsWith('\r') || /\[[█░]+[█░ ]*\]\s+\d+%/.test(line)) && _logLines.length > 0;
  if (replaces) _logLines.pop();
  _logLines.push(line.replace(/^\r/, ''));
  if (replaces) _logDrawn = Math.min(_logDrawn, _logLines.length - 1);
}

// Lines that are in the window already stay there, and so does the place in it.
function _setLog(lines) {
  const before = _logLines, drawn = _logDrawn;
  _logLines = [];
  _logDrawn = 0;
  lines.forEach(_pushLog);
  while (_logDrawn < drawn && _logDrawn < _logLines.length && _logLines[_logDrawn] === before[_logDrawn]) _logDrawn++;
  _logChanged();
}

// At most one DOM update per frame, whatever number of lines came in.
function _logChanged() {
  if (_logFrame) return;
  _logFrame = requestAnimationFrame(() => {
    _logFrame = 0;
    const meta = document.getElementById('m-log-meta');
    if (meta) meta.textContent = _logLines.length ? `${_logLines.length} lines` : '';
    if (_logModalOpen) _logRenderLines();
    _updateLogBadge();
  });
}

// Draws what is new; follows the end only when the user is already there.
function _logRenderLines(toEnd = false) {
  const el = document.getElementById('m-log-lines');
  if (!el) return;
  const atEnd = toEnd || el.scrollHeight - el.scrollTop - el.clientHeight < 40;
  while (el.children.length > _logDrawn) el.lastChild.remove();
  const rows = document.createDocumentFragment();
  for (; _logDrawn < _logLines.length; _logDrawn++) rows.appendChild(_logRow(_logLines[_logDrawn]));
  el.appendChild(rows);
  if (atEnd) el.scrollTop = el.scrollHeight;
}

async function _loadLog(jobId) {
  const d = await api.get(`/api/jobs/${jobId}/log`).catch(() => null);
  if (Array.isArray(d?.lines) && _jobId === jobId && !_jobWs) _setLog(d.lines);
}

function openLogModal() {
  _logModalOpen = true;
  const modal = document.getElementById('m-log-modal');
  if (modal) modal.style.display = '';
  _logRenderLines(true);
  _updateLogBadge();
}

function closeLogModal() {
  _logModalOpen = false;
  const modal = document.getElementById('m-log-modal');
  if (modal) modal.style.display = 'none';
  _updateLogBadge();
}

function _updateLogBadge() {
  const navBtn = document.querySelector('#m-bottom-nav [data-tab="log"]');
  if (navBtn) navBtn.classList.toggle('has-log', _logLines.length > 0 && !_logModalOpen);
}

function _appendLog(line) {
  _pushLog(line);
  _logChanged();
}

function clearLog(alsoServer = false) {
  // Local-only by default: openProject calls this while switching, and the
  // server DELETE was erasing the SELECTED project's persisted log history
  // (audit High #1). The server wipe is reserved for the explicit UI action.
  _setLog([]);
  if (alsoServer && _jobId) {
    fetch(`/api/jobs/${_jobId}/log`, { method: 'DELETE' }).catch(() => {});
  }
}
window.clearLog      = clearLog;
window.openLogModal  = openLogModal;
window.closeLogModal = closeLogModal;
window.toggleLog     = openLogModal;   // backward compat
window.toggleLogMax  = openLogModal;   // backward compat

// ── Preview (NVENC stream) ────────────────────────────────────────────────────
let _previewActive = false;

async function previewTimeline() {
  if (!_jobId) return;
  // Build empties the timeline while it runs, and an empty one makes this
  // request a second Build.
  if (window._timelineBuildBusy) { alert(_tm('m.build_busy')); return; }
  window._timelineBuildBusy = true;
  _previewActive = true;
  const btn = document.getElementById('m-btn-preview');
  if (btn) { btn.disabled = true; _btnLabelTarget(btn).textContent = _tm('m.busy_seq'); }

  // Flush manual timeline to server so preview-sequence uses it instead of dry-run
  let data;
  try {
    if (_timeline.length > 0) {
      await api.patch(`/api/jobs/${_jobId}/params`, {
        manual_timeline: _timeline,
        manual_overrides: _overrides,
      });
    }
    data = await api.post(`/api/jobs/${_jobId}/preview-sequence`);
  } finally {
    window._timelineBuildBusy = false;
  }
  if (btn) { btn.disabled = false; _btnIdle('m-btn-preview'); }
  if (!data?.sequence?.length) { if (_previewActive) alert('Preview failed:\n' + _sequenceError(data)); return; }
  if (!_timeline.length) _timeline = data.sequence;
  _timelineMusic = data.music || null;
  drawTimeline();

  const video = document.getElementById('m-preview-video');
  const modal = document.getElementById('m-preview-modal');
  if (modal) modal.style.display = 'flex';
  if (video) {
    video.src = '';
    if (btn) { btn.disabled = true; _btnLabelTarget(btn).textContent = _tm('m.busy_encode'); }
    const hlsNative = video.canPlayType('application/vnd.apple.mpegurl') !== '';
    if (hlsNative) {
      // Safari / WKWebView — HLS native
      const hls = await api.post(`/api/jobs/${_jobId}/preview-hls`);
      if (btn) { btn.disabled = false; _btnIdle('m-btn-preview'); }
      if (hls?.url) {
        video.src = hls.url;
        video.addEventListener('canplay', () => video.play().catch(() => {}), {once: true});
      } else {
        if (_previewActive) alert('Preview stream failed:\n' + (hls?._error || 'check server log'));
      }
    } else {
      // Chrome / Firefox — full MP4 (no native HLS)
      video.src = `/api/jobs/${_jobId}/preview-stream`;
      video.addEventListener('canplaythrough', () => {
        if (btn) { btn.disabled = false; _btnIdle('m-btn-preview'); }
        video.play().catch(() => {});
      }, {once: true});
      video.addEventListener('error', () => {
        if (!_previewActive) return;
        if (btn) { btn.disabled = false; _btnIdle('m-btn-preview'); }
        alert('Preview failed — check server log');
      }, {once: true});
    }
  }
}
window.previewTimeline = previewTimeline;

function closePreviewModal() {
  _previewActive = false;
  const modal = document.getElementById('m-preview-modal');
  if (modal) modal.style.display = 'none';
  const video = document.getElementById('m-preview-video');
  if (video) { video.pause(); video.src = ''; }
}
window.closePreviewModal = closePreviewModal;

// ── Render ────────────────────────────────────────────────────────────────────
async function renderTimeline() {
  if (!_jobId || !_pinnedTrack) { alert('Pin a music track first.'); return; }
  // Guard + snapshot BEFORE the first await — a double-click during the
  // timeline flush would start two renders, and a project switch mid-flush
  // would target the wrong job.
  if (window._renderStarting) return;
  window._renderStarting = true;
  const jobId = _jobId;
  _setRenderBusy(true);
  try {
    // Await pending timeline save so the render uses the just-edited timeline.
    // A failed save (api.patch resolves to null) means the backend would
    // render a STALE timeline — abort instead of rendering silently wrong.
    const _hadPending = !!_pendingTlSave || !!_tlSaveInflight;
    const _flushRes = await _flushTlSave();
    if (_hadPending && _flushRes === null) {
      _showStatus('error', '✗ timeline save failed — try again', 100, 'error');
      _setRenderBusy(false);
      return;
    }
    _showStatus('queuing…', '', null, 'running');
    _connectJobProgress(jobId);

    const overridesPayload = {};
    Object.keys(_overrides).filter(s => _isBanned(s))
      .forEach(s => { overridesPayload[s] = false; });
    const resp = await api.post(`/api/jobs/${jobId}/render-music-driven`, {
      selected_track: _pinnedTrack,
      overrides: overridesPayload,
    });

    if (!resp || resp._error) {
      _showStatus('error', '✗ ' + (resp?._error || 'failed to start'), 100, 'error');
      _setRenderBusy(false);
    }
  } finally {
    window._renderStarting = false;
  }
}
window.renderTimeline = renderTimeline;

async function cancelRender() {
  if (!_jobId) return;
  await fetch(`/api/jobs/${_jobId}`, { method: 'DELETE' });
}
window.cancelRender = cancelRender;

// ── Results modal ─────────────────────────────────────────────────────────────
let _resultsVideo = null;
let _resultsData  = {};       // cached {name: info}
let _resultsTab   = 'highlight'; // 'highlight' | 'shorts'

async function loadResults() {
  if (!_jobId) return;
  const data = await api.get(`/api/jobs/${_jobId}/result`);
  const entries = data ? Object.entries(data) : [];
  if (entries.length === 0) return;

  // fingerprint — skip rebuild if unchanged
  const fp = JSON.stringify(entries.map(([n, i]) => [n, i.size_mb, i.yt_url || '', i.ig_url || '']));
  if (_resultsData._fp === fp) return;
  _resultsData = data || {};
  _resultsData._fp = fp;

  // show Results button in topbar
  const btn = document.getElementById('m-btn-results');
  if (btn) btn.style.display = '';

  _renderResultsList();
}
window.loadResults = loadResults;

function _renderResultsList() {
  const list = document.getElementById('m-results-list');
  const meta = document.getElementById('m-results-meta');
  if (!list) return;

  const entries = Object.entries(_resultsData).filter(([k]) => k !== '_fp');
  const highlights = entries.filter(([n]) => !/short/i.test(n));
  const shorts     = entries.filter(([n]) => /short/i.test(n));

  const active = _resultsTab === 'shorts' ? shorts : highlights;
  const total  = entries.length;
  const hasMainYt = highlights.some(([, i]) => i.yt_url);
  if (meta) meta.textContent = `${total} file${total !== 1 ? 's' : ''}`;

  list.innerHTML = '';

  // tabs
  const tabs = document.createElement('div');
  tabs.className = 'm-results-tabs';
  ['highlight', 'shorts'].forEach(tab => {
    const count = tab === 'shorts' ? shorts.length : highlights.length;
    const t = document.createElement('button');
    t.className = 'm-results-tab' + (tab === _resultsTab ? ' active' : '');
    t.textContent = (tab === 'highlight' ? 'Highlight' : 'Shorts') + (count ? ` (${count})` : '');
    t.onclick = () => { _resultsTab = tab; _renderResultsList(); };
    tabs.appendChild(t);
  });
  list.appendChild(tabs);

  if (active.length === 0) {
    const empty = document.createElement('div');
    empty.className = 'm-empty';
    empty.textContent = 'No files.';
    list.appendChild(empty);
    return;
  }

  active.forEach(([name, info]) => {
    const playUrl = info.preview_url || info.url;
    const row = document.createElement('div');
    row.className = 'm-rf';
    row.title = name;
    row.onclick = () => playResult(row, playUrl, name, info);

    const rfName = document.createElement('div');
    rfName.className = 'm-rf-name';
    rfName.textContent = name;

    const rfSize = document.createElement('span');
    rfSize.className = 'm-rf-size';
    rfSize.textContent = info.size_mb + ' MB';

    const rfDur = document.createElement('span');
    rfDur.className = 'm-rf-dur';
    rfDur.textContent = info.duration_sec ? fmtSec(info.duration_sec) : '';

    const rfMeta = document.createElement('div');
    rfMeta.className = 'm-rf-meta';
    rfMeta.appendChild(rfSize);
    rfMeta.appendChild(rfDur);

    const dlLink = document.createElement('a');
    dlLink.className = 'm-rf-dl';
    dlLink.textContent = '▼';
    dlLink.title = 'Download';
    dlLink.href = '/api/file?path=' + encodeURIComponent(info.url) + '&dl=1';
    dlLink.download = name;
    dlLink.onclick = e => e.stopPropagation();

    const isShort   = /short/i.test(name);
    const filePath  = info.url;
    const rfActions = document.createElement('div');
    rfActions.className = 'm-rf-actions';

    if (!isShort) {
      const ytBtn = document.createElement('button');
      ytBtn.className = 'm-rf-yt' + (info.yt_url ? ' linked' : '');
      ytBtn.textContent = info.yt_url ? '✓ YT' : '▲ YT';
      ytBtn.title = info.yt_url ? 'Uploaded: ' + info.yt_url : 'Upload to YouTube';
      ytBtn.onclick = e => { e.stopPropagation(); mYtOpen(filePath, name, info.yt_url || '', _jobId, _workDir); };
      rfActions.appendChild(ytBtn);
    } else {
      const ytsBtn = document.createElement('button');
      ytsBtn.className = 'm-rf-yt' + (info.yt_url ? ' linked' : '');
      ytsBtn.textContent = info.yt_url ? '✓ YT' : '▲ YT';
      if (!hasMainYt && !info.yt_url) {
        ytsBtn.disabled = true;
        ytsBtn.title = 'Upload main video to YouTube first';
      } else {
        ytsBtn.title = info.yt_url ? 'Uploaded: ' + info.yt_url : 'Upload Short to YouTube';
      }
      ytsBtn.onclick = e => { e.stopPropagation(); mYtsOpen(filePath, name, _jobId, _workDir); };
      rfActions.appendChild(ytsBtn);

      const igBtn = document.createElement('button');
      igBtn.className = 'm-rf-ig' + (info.ig_url ? ' linked' : '');
      igBtn.textContent = info.ig_url ? '✓ IG' : '▲ IG';
      igBtn.title = info.ig_url ? 'Uploaded to Instagram' : 'Upload Reel to Instagram';
      igBtn.onclick = e => { e.stopPropagation(); mIgOpen(filePath, name, info.ncs_attr || null, _jobId); };
      rfActions.appendChild(igBtn);
    }

    const delBtn = document.createElement('button');
    delBtn.className = 'm-rf-del';
    delBtn.textContent = '✕';
    delBtn.title = 'Delete file';
    delBtn.onclick = async e => {
      e.stopPropagation();
      if (!confirm(`Delete ${name} from disk?`)) return;
      const ok = await api.del(`/api/jobs/${_jobId}/result-file?filename=${encodeURIComponent(name)}`);
      if (ok) { row.remove(); loadResults(); } else { alert('Delete failed'); }
    };

    row.appendChild(rfName);
    if (info.music) {
      const rfMusic = document.createElement('div');
      rfMusic.className = 'm-rf-music';
      rfMusic.textContent = '♪ ' + info.music.replace(/\.[^.]+$/, '');
      rfMusic.title = info.music;
      row.appendChild(rfMusic);
    }
    row.appendChild(rfMeta);
    row.appendChild(dlLink);
    row.appendChild(delBtn);
    row.appendChild(rfActions);
    list.appendChild(row);
  });
}

function playResult(row, url, name, info) {
  const video = document.getElementById('m-results-video');
  const info_el = document.getElementById('m-results-playing-info');
  if (!video) return;
  document.querySelectorAll('.m-rf.playing').forEach(r => r.classList.remove('playing'));
  row.classList.add('playing');
  video.src = url.startsWith('/data/') ? url : '/api/file?path=' + encodeURIComponent(url);
  _resultsVideo = video;
  if (info_el) {
    const parts = [name];
    if (info?.duration_sec) parts.push(fmtSec(info.duration_sec));
    if (info?.size_mb) parts.push(info.size_mb + ' MB');
    if (info?.music) parts.push('♪ ' + info.music.replace(/\.[^.]+$/, ''));
    info_el.textContent = parts.join('  ·  ');
  }
}

function openResultsModal() {
  _renderResultsList();
  document.getElementById('m-results-modal').style.display = 'flex';
}
window.openResultsModal = openResultsModal;

function closeResultsModal() {
  document.getElementById('m-results-modal').style.display = 'none';
  const video = document.getElementById('m-results-video');
  if (video) { video.pause(); video.src = ''; }
}
window.closeResultsModal = closeResultsModal;

// ── Helpers ───────────────────────────────────────────────────────────────────
function fmtSec(s) {
  const m = Math.floor(s / 60);
  return `${m}:${Math.floor(s % 60).toString().padStart(2, '0')}`;
}

function enableActions(on) {
  ['m-btn-rebuild', 'm-btn-preview', 'm-btn-render', 'm-btn-shorts',
   'm-btn-critic', 'm-btn-critic-deep'].forEach(id => {
    const el = document.getElementById(id); if (el) el.disabled = !on; });
}

// ── VLM critic (advisory; applies at most ONE param per round) ──────────────
async function criticTimeline(mode = 'quick') {
  if (!_jobId) return;
  const jobId = _jobId;
  const deep = mode === 'deep';
  const btn = document.getElementById(deep ? 'm-btn-critic-deep' : 'm-btn-critic');
  const idleId = deep ? 'm-btn-critic-deep' : 'm-btn-critic';
  if (btn) { btn.disabled = true; btn.textContent = _tm(deep ? 'm.busy_deep' : 'm.busy_review'); }
  let v = null;
  try {
    v = await api.post(`/api/jobs/${jobId}/critic?mode=${mode}`);
  } finally {
    if (btn) { btn.disabled = false; _btnIdle(idleId); }
  }
  if (!v || v._error) { alert('Critic failed: ' + (v?._error || 'check server log')); return; }
  if (_jobId !== jobId) return;   // project switched during review
  const meta = document.getElementById('m-timeline-meta');
  if (meta) meta.textContent = `Critic ${v.score_0_10}/10: ${v.verdict || ''}`;
  const issues = (v.issues || []).map(i => `[${i.at}] ${i.problem}`).join('\n');
  const s = v.suggestions || {};
  // One bounded change per round — the selection pipeline is discontinuous,
  // multi-knob jumps oscillate. Priority: gap → chron → dedup.
  let key = null;
  for (const k of ['adjacent_time_gap_sec', 'chron_weight', 'dedup_similarity'])
    if (s[k] != null) { key = k; break; }
  let msg = `Critic ${v.score_0_10}/10 — ${v.verdict || ''}\n\n${issues}`;
  if (key) {
    msg += `\n\nSuggestion (${s.comment || ''}):\n  ${key} → ${s[key]}\n\nApply this one change & rebuild?`;
    if (confirm(msg)) {
      // Rebuild ONLY after the config write confirmed — rebuilding clears
      // manual_timeline, so a failed save would lose the current edit for
      // nothing. Also re-check the project after the await.
      const r = await fetch('/api/job-config', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ work_dir: _workDir, [key]: s[key] }),
      }).catch(() => null);
      if (!r || !r.ok) { alert('Saving the suggestion failed — nothing changed.'); return; }
      if (_jobId !== jobId) return;
      rebuildTimeline();
    }
  } else {
    alert(msg + '\n\n(no parameter changes suggested)');
  }
}
window.criticTimeline = criticTimeline;

// ── Inline clip preview ───────────────────────────────────────────────────────
let _activePreviewThumb = null;

function _clipPath(frameUrl) {
  if (!frameUrl) return null;
  return frameUrl
    .replace(/\/frames(?:_cc)?\//, '/autocut/')
    .replace(/_f[012]\.jpg$/, '.mp4')
    .replace(/\.jpg$/, '.mp4');
}

function _showInlinePreview(thumb, frameUrl, delay = 500) {
  clearTimeout(thumb._pvTimer);
  thumb._pvTimer = setTimeout(() => {
    if (_drag) return;
    if (thumb.querySelector('video')) return;
    if (_activePreviewThumb && _activePreviewThumb !== thumb) _hideInlinePreview(_activePreviewThumb);
    _activePreviewThumb = thumb;
    const clip = _clipPath(frameUrl);
    if (!clip) return;
    const src = clip.startsWith('/data/') ? clip : `/api/file?path=${encodeURIComponent(clip)}`;
    const img = thumb.querySelector('img');
    const v = document.createElement('video');
    v.src = src;
    v.muted = true;
    v.loop = true;
    v.playsInline = true;
    v.preload = 'auto';
    v.style.cssText = 'pointer-events:none';
    if (img) { img.style.display = 'none'; img.insertAdjacentElement('afterend', v); }
    else thumb.querySelector('.m-thumb-img').prepend(v);
    v.load();
    v.play().catch(() => {});
  }, delay);
}

function _hideInlinePreview(thumb) {
  clearTimeout(thumb._pvTimer);
  const v = thumb.querySelector('video');
  if (!v) return;
  v.pause(); v.src = ''; v.load(); v.remove();
  if (_activePreviewThumb === thumb) _activePreviewThumb = null;
  const img = thumb.querySelector('img');
  if (img) img.style.display = '';
}

// ── HW monitor ────────────────────────────────────────────────────────────────
let _statsWs = null;

function _updateStats(s) {
  document.getElementById('m-hw-cpu-label').textContent = `CPU ${s.cpu_pct}%`;
  document.getElementById('m-hw-ram-label').textContent = `RAM ${s.ram_used_gb}/${s.ram_total_gb}G`;
  document.getElementById('m-bar-cpu').style.width = Math.min(s.cpu_pct, 100) + '%';
  document.getElementById('m-bar-ram').style.width = Math.min(s.ram_pct, 100) + '%';
  const gpuCol  = document.getElementById('m-hw-gpu-col');
  const vramCol = document.getElementById('m-hw-vram-col');
  if (s.gpu) {
    const vused = (s.gpu.vram_used_mb / 1024).toFixed(1);
    const vtot  = (s.gpu.vram_total_mb / 1024).toFixed(1);
    document.getElementById('m-hw-gpu-label').textContent  = `GPU ${s.gpu.pct}%`;
    document.getElementById('m-hw-vram-label').textContent = `VRAM ${vused}/${vtot}G`;
    document.getElementById('m-bar-gpu').style.width  = Math.min(s.gpu.pct, 100) + '%';
    document.getElementById('m-bar-vram').style.width = Math.min(s.gpu.vram_pct, 100) + '%';
    gpuCol.style.display  = '';
    vramCol.style.display = '';
  } else {
    gpuCol.style.display  = 'none';
    vramCol.style.display = 'none';
  }
  document.getElementById('m-hw-monitor').style.display = '';
}

function _connectStats() {
  if (_statsWs) return;
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  _statsWs = new WebSocket(`${proto}://${location.host}/ws/stats`);
  _statsWs.onmessage = e => _updateStats(JSON.parse(e.data));
  _statsWs.onclose = () => { _statsWs = null; setTimeout(_connectStats, 3000); };
}

// ── Tile size ─────────────────────────────────────────────────────────────────
function setTileSize(px) {
  px = Math.max(120, Math.min(480, parseInt(px) || 120));
  document.documentElement.style.setProperty('--tile-min', px + 'px');
  localStorage.setItem('tileSize', px);
  const sl = document.getElementById('m-tile-slider');
  if (sl) sl.value = px;
}
window.setTileSize = setTileSize;

// ── Navigation helpers ────────────────────────────────────────────────────────
function goToLegacy(hint) {
  location.href = 'index.html' + location.search;
}
window.goToLegacy = goToLegacy;

// ── Theme ─────────────────────────────────────────────────────────────────────
function modernToggleTheme() {
  const next = document.body.dataset.theme === 'light' ? 'dark' : 'light';
  document.body.dataset.theme = next;
  localStorage.setItem('theme', next);
  const btn = document.getElementById('m-theme-btn');
  if (btn) btn.textContent = next === 'dark' ? '☽' : '☀';
}
window.modernToggleTheme = modernToggleTheme;

// ── Boot ──────────────────────────────────────────────────────────────────────
document.addEventListener('keydown', e => {
  if (e.key === 'Tab') {
    // Focus containment: while a modal overlay is open, Tab must cycle
    // inside it — without this, focus walked the studio underneath.
    const ov = [...document.querySelectorAll('.m-modal-overlay')]
      .filter(el => el.style.display !== 'none' && el.getClientRects().length).pop();
    if (ov) {
      const f = [...ov.querySelectorAll(
        'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')]
        .filter(el => !el.disabled && el.getClientRects().length);
      if (!f.length) { e.preventDefault(); return; }
      const first = f[0], last = f[f.length - 1];
      if (!ov.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
      else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
    return;
  }
  if (e.key !== 'Escape') return;
  const visible = id => { const el = document.getElementById(id); return el && el.style.display !== 'none'; };
  if (visible('m-preview-modal'))     { closePreviewModal();     return; }
  if (visible('m-appsettings-modal')) { closeAppSettingsModal(); return; }
  if (visible('m-yt-modal'))          { mYtClose();              return; }
  if (visible('m-yts-modal'))         { mYtsClose();             return; }
  if (visible('m-ig-modal'))          { mIgClose();              return; }
  if (visible('m-picture-modal'))     { closePictureModal();     return; }
  if (visible('m-photos-modal'))      { closePhotoBrowser();     return; }
  if (visible('m-events-modal'))      { closeEventsModal();      return; }
  if (visible('m-project-modal'))     { closeProjectModal();     return; }
  if (visible('m-shorts-modal'))      { closeShortsModal();      return; }
  if (visible('m-music-modal'))       { closeMusicModal();       return; }
  if (visible('m-results-modal'))     { closeResultsModal();     return; }
  if (visible('m-log-modal'))         { closeLogModal();         return; }
});

document.addEventListener('DOMContentLoaded', async () => {
  const t = localStorage.getItem('theme') || 'dark';
  document.body.dataset.theme = t;
  const btn = document.getElementById('m-theme-btn');
  if (btn) btn.textContent = t === 'dark' ? '☽' : '☀';
  if (typeof applyI18nModern === 'function') applyI18nModern();
  const cfg = await api.get('/api/config');
  if (cfg?.data_root) _browseRoot = cfg.data_root;
  else if (cfg?.browse_root && cfg.browse_root !== '/') _browseRoot = cfg.browse_root;
  const savedTile = parseInt(localStorage.getItem('tileSize')) || 120;
  setTileSize(savedTile);
  _connectStats();
  _setupPoolDropTarget();
  await refreshProjectList();
  const lastId = localStorage.getItem('lastJobId');
  if (lastId) openProject(lastId);
  setInterval(refreshProjectList, 5000);
  let _resizeTimer;
  window.addEventListener('resize', () => { clearTimeout(_resizeTimer); _resizeTimer = setTimeout(drawTimeline, 100); });
});

// ── Picture (color correction) modal ─────────────────────────────────────────
const _PIC_DEFAULTS = { brightness: 0, gamma: 1, contrast: 1, saturation: 1, temperature: 0 };
let _pictureSettings = { ..._PIC_DEFAULTS };
let _picPreviewTimer = null;
let _picSceneIdx = 0;
let _picSceneCount = 1;

async function openPictureModal() {
  if (!_jobId) { alert('No project selected.'); return; }
  const job = await api.get(`/api/jobs/${_jobId}`);
  const p = job?.params || {};
  _pictureSettings = {
    brightness:  parseFloat(p.cc_brightness  ?? _PIC_DEFAULTS.brightness),
    gamma:       parseFloat(p.cc_gamma       ?? _PIC_DEFAULTS.gamma),
    contrast:    parseFloat(p.cc_contrast    ?? _PIC_DEFAULTS.contrast),
    saturation:  parseFloat(p.cc_saturation  ?? _PIC_DEFAULTS.saturation),
    temperature: parseFloat(p.cc_temperature ?? _PIC_DEFAULTS.temperature),
  };
  _picSceneIdx = 0;
  _applyPictureSlidersToDom();
  const m = document.getElementById('m-picture-modal');
  if (m) m.style.display = 'flex';
  _refreshPicturePreview();
}
window.openPictureModal = openPictureModal;

function closePictureModal() {
  const m = document.getElementById('m-picture-modal');
  if (m) m.style.display = 'none';
  _picPreviewSeq++;   // invalidate any in-flight preview
  if (_picPreviewUrl) {
    const img = document.getElementById('m-picture-preview-img');
    if (img) img.removeAttribute('src');
    URL.revokeObjectURL(_picPreviewUrl);
    _picPreviewUrl = null;
  }
}
window.closePictureModal = closePictureModal;

function _applyPictureSlidersToDom() {
  document.querySelectorAll('#m-picture-modal .m-pic-row').forEach(row => {
    const k = row.dataset.key;
    const inp = row.querySelector('input[type=range]');
    const val = row.querySelector('.m-pic-val');
    if (!inp || !val) return;
    inp.min  = row.dataset.min;
    inp.max  = row.dataset.max;
    inp.step = row.dataset.step;
    inp.value = _pictureSettings[k];
    val.textContent = (+inp.value).toFixed(2);
  });
}

function onPictureSlider(input) {
  const row = input.closest('.m-pic-row');
  if (!row) return;
  const k = row.dataset.key;
  const v = parseFloat(input.value);
  _pictureSettings[k] = v;
  row.querySelector('.m-pic-val').textContent = v.toFixed(2);
  clearTimeout(_picPreviewTimer);
  _picPreviewTimer = setTimeout(_refreshPicturePreview, 200);
}
window.onPictureSlider = onPictureSlider;

function prevPicScene() { _picSceneIdx = (_picSceneIdx - 1 + _picSceneCount) % _picSceneCount; _refreshPicturePreview(); }
function nextPicScene() { _picSceneIdx = (_picSceneIdx + 1) % _picSceneCount; _refreshPicturePreview(); }
window.prevPicScene = prevPicScene;
window.nextPicScene = nextPicScene;

let _picPreviewSeq = 0;    // freshness token — slow responses must not win
let _picPreviewUrl = null; // current blob URL, revoked on replacement
function _refreshPicturePreview() {
  if (!_jobId) return;
  const img     = document.getElementById('m-picture-preview-img');
  const sp      = document.getElementById('m-picture-spinner');
  const counter = document.getElementById('m-pic-counter');
  if (sp) sp.style.display = 'block';
  const seq = ++_picPreviewSeq;
  const q = new URLSearchParams({
    b: _pictureSettings.brightness,
    g: _pictureSettings.gamma,
    c: _pictureSettings.contrast,
    s: _pictureSettings.saturation,
    t: _pictureSettings.temperature,
    idx: _picSceneIdx,
  });
  fetch(`/api/jobs/${_jobId}/picture-preview?${q}&_=${Date.now()}`)
    .then(r => {
      const cnt = parseInt(r.headers.get('X-Scene-Count') || '1', 10);
      if (cnt > 0) _picSceneCount = cnt;
      if (counter) counter.textContent = `${_picSceneIdx + 1} / ${_picSceneCount}`;
      return r.blob();
    })
    .then(blob => {
      if (seq !== _picPreviewSeq) return;   // an older response — drop it
      if (img) {
        if (_picPreviewUrl) URL.revokeObjectURL(_picPreviewUrl);
        _picPreviewUrl = URL.createObjectURL(blob);
        img.src = _picPreviewUrl;
      }
    })
    .catch(() => {})
    .finally(() => { if (sp && seq === _picPreviewSeq) sp.style.display = 'none'; });
}

function resetPictureDefaults() {
  _pictureSettings = { ..._PIC_DEFAULTS };
  _applyPictureSlidersToDom();
  _refreshPicturePreview();
}
window.resetPictureDefaults = resetPictureDefaults;

async function savePictureSettings() {
  if (!_jobId) return;
  closePictureModal();
  // Persist params + regenerate pool thumbnails with applied filter
  const overlay = document.getElementById('m-build-overlay');
  if (overlay) overlay.style.display = 'flex';
  try {
    await api.post(`/api/jobs/${_jobId}/regenerate-thumbs`, {
      cc_brightness:  _pictureSettings.brightness,
      cc_gamma:       _pictureSettings.gamma,
      cc_contrast:    _pictureSettings.contrast,
      cc_saturation:  _pictureSettings.saturation,
      cc_temperature: _pictureSettings.temperature,
    });
    await loadPool(_jobId);
  } finally {
    if (overlay) overlay.style.display = 'none';
  }
}
window.savePictureSettings = savePictureSettings;
