// events.js — "Events" window: what was special that day, where it is in the film.

let _events = [];

async function openEventsModal() {
  if (!_jobId) return;
  document.getElementById('m-events-modal').style.display = 'flex';
  await _loadEvents();
}

function closeEventsModal() {
  document.getElementById('m-events-modal').style.display = 'none';
}

async function _loadEvents() {
  const jobId = _jobId;
  const data = await window._modernApi.get(`/api/jobs/${jobId}/events`);
  if (jobId !== _jobId) return;
  _events = data?.events || [];
  _drawEvents();
}

function _eventClock(epoch) {
  return new Date(epoch * 1000).toLocaleTimeString('pl-PL', { hour: '2-digit', minute: '2-digit' });
}

// Where the timeline that is on the screen shows it
function _eventSeconds(e) {
  const shows = new Set(e.shows || []);
  let at = 0;
  const found = [];
  for (const slot of _timeline) {
    if (shows.has(slot.type === 'photo' ? slot.path : slot.scene)) found.push(at);
    at += slot.duration;
  }
  return found;
}

function _eventState(e) {
  if (e.removed) return _tm('m.event_removed');
  if (!_timeline.length || !e.shows) return _tm('m.event_unbuilt');
  const at = _eventSeconds(e);
  if (at.length) return _tm('m.event_at').replace('{at}', at.map(_fmtPos).join(', '));
  return _tm('m.event_out').replace('{why}', _tm(`m.ev_why_${e.why || 'moved'}`));
}

function _drawEvents() {
  const list = document.getElementById('m-events-list');
  list.replaceChildren();
  if (!_events.length) {
    const none = document.createElement('div');
    none.className = 'm-empty';
    none.textContent = _tm('m.events_none');
    list.appendChild(none);
    return;
  }
  for (const e of _events) {
    const row = document.createElement('div');
    row.className = 'm-event' + (e.removed ? ' removed' : '');
    const picture = document.createElement('img');
    picture.className = 'm-event-picture';
    picture.alt = '';
    if (e.picture_url) picture.src = e.picture_url;
    const text = document.createElement('div');
    text.className = 'm-event-text';
    const add = (cls, value) => {
      const d = document.createElement('div');
      d.className = cls;
      d.textContent = value;
      text.appendChild(d);
    };
    const [from, to] = [_eventClock(e.from), _eventClock(e.to)];
    const what = e.kinds.slice(0, 3).map(k => _tm(`m.ev_${k.replace(' ', '_')}`)).join(', ');
    const where = [e.name, e.alt && `${e.alt} m`].filter(Boolean).join(', ');
    add('m-event-name', `${from === to ? from : `${from}-${to}`}  ${what}${where ? `: ${where}` : ''}`);
    add('m-event-about', e.text);
    add('m-event-state' + (!e.removed && _eventSeconds(e).length ? ' in' : ''), _eventState(e));
    const button = document.createElement('button');
    button.className = 'm-btn m-btn-ghost m-btn-sm';
    button.textContent = _tm(e.removed ? 'm.event_restore' : 'm.event_remove');
    button.onclick = () => _setEventRemoved(e, !e.removed, button);
    row.append(picture, text, button);
    list.appendChild(row);
  }
}

async function _setEventRemoved(e, removed, button) {
  button.disabled = true;
  const r = await fetch(`/api/jobs/${_jobId}/events/${encodeURIComponent(e.id)}`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ removed }),
  }).catch(() => null);
  if (r?.status === 409) alert(_tm('m.event_busy'));
  await _loadEvents();
}

window.openEventsModal = openEventsModal;
window.closeEventsModal = closeEventsModal;
