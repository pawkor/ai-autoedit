// taste.js — "Taste" window: which of two clips is better, and what is learnt from it.

let _taste = null;            // last state from the server
let _tasteQueue = [];         // pairs with their videos already loading, first = shown
let _tastePast = [];          // the last few rated pairs, for an instant undo
let _tasteSending = Promise.resolve();
let _tasteTimer = null;
let _tasteOpen = false;

const _tasteEl = id => document.getElementById(id);

function _tasteVideo(clip) {
  const v = document.createElement('video');
  v.muted = v.loop = v.playsInline = true;
  v.setAttribute('playsinline', '');
  v.preload = 'auto';
  v.className = 'm-taste-video';
  // The whole file in memory: the next pair must not wait for the network
  v._loaded = fetch(`/api/taste/clip/${clip}`)
    .then(r => { if (!r.ok) throw new Error(r.status); return r.blob(); })
    .then(b => { v.src = URL.createObjectURL(b); v.load(); })
    .catch(() => { v._failed = true; });
  return v;
}

function _tasteDrop(pair) {
  pair.videos.forEach(v => { v.pause(); if (v.src) URL.revokeObjectURL(v.src); v.removeAttribute('src'); v.load(); });
}

function _tasteTake(state) {
  _taste = state;
  const known = new Map([..._tasteQueue, ..._tastePast].filter(p => !p.videos.some(v => v._failed)).map(p => [p.id, p]));
  const queue = state.next.map(p => known.get(p.id) || { ...p, videos: [_tasteVideo(p.a), _tasteVideo(p.b)] });
  const kept = new Set(queue);
  _tastePast = _tastePast.filter(p => !kept.has(p));
  while (_tastePast.length > 5) _tasteDrop(_tastePast.shift());
  _tasteQueue.forEach(p => { if (!kept.has(p) && !_tastePast.includes(p)) _tasteDrop(p); });
  _tasteQueue = queue;
  _tasteDraw();
}

function _tasteDraw() {
  const pair = _tasteQueue[0];
  ['m-taste-a', 'm-taste-b'].forEach((id, i) => {
    const slot = _tasteEl(id), v = pair?.videos[i];
    if (slot.firstChild !== (v || null)) slot.replaceChildren(...(v ? [v] : []));
  });
  if (pair) {
    // Both start together
    Promise.all(pair.videos.map(v => v._loaded)).then(() => {
      if (_tasteQueue[0] !== pair || !_tasteOpen || pair.playing) return;
      if (pair.videos.some(v => v._failed)) {
        _tasteEl('m-taste-status').textContent = _tm('m.taste_error');
        clearTimeout(_tasteTimer);
        _tasteTimer = setTimeout(_tasteRefresh, 3000);
        return;
      }
      pair.playing = true;
      pair.videos.forEach(v => { v.currentTime = 0; v.play().catch(() => {}); });
    });
  }
  _tasteEl('m-taste-wait').style.display = pair ? 'none' : 'flex';
  _tasteEl('m-taste-pair').style.display = pair ? '' : 'none';
  document.querySelectorAll('.m-taste-choice').forEach(b => { b.disabled = !pair; });
  if (!_taste) return;
  _tasteEl('m-taste-wait').textContent = _tm(_taste.paused ? 'm.taste_paused' : 'm.taste_preparing');
  _tasteEl('m-taste-undo').disabled = !_taste.rated;
  _tasteEl('m-taste-count').textContent =
    `${_tm('m.taste_rated')}: ${_taste.rated}` + (_taste.rated < _taste.needed ? ` / ${_taste.needed}` : '');
  const busy = ['queued', 'running'].includes(_taste.training.state);
  const train = _tasteEl('m-taste-train');
  train.disabled = busy || _taste.rated < _taste.needed;
  train.textContent = _tm(busy ? `m.taste_${_taste.training.state}` : 'm.taste_train');
  train.title = _taste.rated < _taste.needed ? _tm('m.taste_train_from').replace('{n}', _taste.needed) : '';
  _tasteEl('m-taste-enabled').checked = _taste.enabled;
  _tasteReport();
}

function _tasteReport() {
  const box = _tasteEl('m-taste-report'), r = _taste.report, lines = [];
  const say = (key, vals = {}) => lines.push(
    Object.entries(vals).reduce((s, [k, v]) => s.replaceAll(`{${k}}`, v), _tm(key)));
  if (_taste.training.state === 'failed') say('m.taste_failed', { error: _taste.training.error || '' });
  if (r) {
    const pct = x => Math.round(x * 100);
    say('m.taste_r_model', { n: pct(r.model), lo: pct(r.model_range[0]), hi: pct(r.model_range[1]), pairs: r.pairs });
    say('m.taste_r_present', { n: pct(r.present) });
    say(r.repeats ? 'm.taste_r_self' : 'm.taste_r_self_none', { same: r.repeats_same, n: r.repeats });
    say(r.more_helps ? 'm.taste_r_more' : 'm.taste_r_enough');
    say(!r.accepted ? 'm.taste_r_rejected' : _taste.enabled ? 'm.taste_r_used' : 'm.taste_r_off');
  }
  box.replaceChildren(...lines.map(t => Object.assign(document.createElement('div'), { textContent: t })));
  box.style.display = lines.length ? '' : 'none';
}

async function _tasteCall(path, body, method = 'POST') {
  const r = await fetch(`/api/taste${path}`, method === 'GET' ? {} : {
    method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.status);
  return r.json();
}

async function _tasteRefresh() {
  clearTimeout(_tasteTimer);
  await _tasteSending.catch(() => {});
  try {
    const state = await _tasteCall('', null, 'GET');
    if (!_tasteOpen) return;
    _tasteTake(state);
    _tasteEl('m-taste-status').textContent = '';
  } catch (e) {
    _tasteEl('m-taste-status').textContent = `${_tm('m.taste_error')} (${e.message})`;
  }
  if (_tasteOpen && (!_taste || _tasteQueue.length < 2 || ['queued', 'running'].includes(_taste.training.state)))
    _tasteTimer = setTimeout(_tasteRefresh, 3000);
}

// Answers go to the server one after another; only the last reply sets the state.
let _tasteLeft = 0;
function _tasteSend(path, body) {
  _tasteLeft++;
  _tasteSending = _tasteSending.catch(() => {}).then(() => _tasteCall(path, body)).then(state => {
    _tasteLeft--;
    _tasteEl('m-taste-status').textContent = '';
    if (!_tasteLeft && _tasteOpen) {
      _tasteTake(state);
      if (_tasteQueue.length < 2) { clearTimeout(_tasteTimer); _tasteTimer = setTimeout(_tasteRefresh, 3000); }
    }
  }, e => {
    _tasteLeft--;
    if (!_tasteOpen) return;
    _tasteEl('m-taste-status').textContent = `${_tm('m.taste_error')} (${e.message})`;
    if (!_tasteLeft) { clearTimeout(_tasteTimer); _tasteTimer = setTimeout(_tasteRefresh, 1500); }
  });
}

function tasteChoose(choice) {
  const pair = _tasteQueue[0];
  if (!pair || !pair.playing) return;      // never rate what was not shown
  pair.playing = false;
  pair.videos.forEach(v => v.pause());
  _tastePast.push(_tasteQueue.shift());
  _taste.rated++;
  _tasteDraw();
  _tasteSend('/rate', { pair: pair.id, choice });
}
window.tasteChoose = tasteChoose;

function tasteUndo() {
  if (!_taste?.rated) return;
  const pair = _tastePast.pop();
  _taste.rated--;
  if (pair) {
    if (_tasteQueue[0]) { _tasteQueue[0].playing = false; _tasteQueue[0].videos.forEach(v => v.pause()); }
    _tasteQueue.unshift(pair);
  }
  _tasteDraw();
  _tasteSend('/undo');
}
window.tasteUndo = tasteUndo;

async function tasteTrain() {
  _tasteEl('m-taste-train').disabled = true;
  await _tasteSending.catch(() => {});
  try { await _tasteCall('/train'); } catch (e) { _tasteEl('m-taste-status').textContent = e.message; }
  _tasteRefresh();
}
window.tasteTrain = tasteTrain;

window.tasteEnable = on => { _taste.enabled = on; _tasteReport(); return _tasteCall('/settings', { enabled: on }, 'PUT').then(_tasteTake, _tasteRefresh); };

function openTasteModal() {
  if (window.innerWidth <= 768 && _tasteEl('m-sidebar')?.classList.contains('open')) toggleSidebar();
  _tasteOpen = true;
  _tasteEl('m-taste-modal').style.display = 'flex';
  _tasteRefresh();
}
window.openTasteModal = openTasteModal;

function closeTasteModal() {
  _tasteOpen = false;
  clearTimeout(_tasteTimer);
  _tasteEl('m-taste-modal').style.display = 'none';
  [..._tasteQueue, ..._tastePast].forEach(_tasteDrop);
  _tasteQueue = []; _tastePast = []; _taste = null;
}
window.closeTasteModal = closeTasteModal;

document.addEventListener('keydown', e => {
  if (!_tasteOpen) return;
  const act = { ArrowLeft: () => tasteChoose('a'), ArrowRight: () => tasteChoose('b'),
                ArrowDown: () => tasteChoose('same'), Backspace: tasteUndo, Escape: closeTasteModal }[e.key];
  if (!act) return;
  e.preventDefault();
  e.stopPropagation();
  if (!e.repeat) act();
}, true);
