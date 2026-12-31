/* The main window. Talks to app.py over HTTP and one event stream; the few
   things only macOS can do go through window.pywebview.api. */
{
/* ── small tools ── */
const ICONS = {mic: '<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5 11a7 7 0 0 0 14 0M12 18v3"/>', pen: '<path d="M4 20h4L19 9l-4-4L4 16zM13 7l4 4"/>', find: '<circle cx="11" cy="11" r="6"/><path d="m20 20-4.5-4.5"/>', set: '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>', more: '<circle cx="5" cy="12" r="1"/><circle cx="12" cy="12" r="1"/><circle cx="19" cy="12" r="1"/>', play: '<path d="M8 5v14l11-7z" fill="currentColor"/>', pause: '<path d="M8 5v14M16 5v14" stroke-width="3"/>', ok: '<path d="m5 12 5 5 9-10"/>', send: '<path d="M12 15V4M8 8l4-4 4 4M5 14v5h14v-5"/>', copy: '<rect x="9" y="9" width="11" height="11" rx="2"/><path d="M5 15V5h10"/>', bin: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/>', up: '<path d="M12 16V5M8 9l4-4 4 4M5 20h14"/>', re: '<path d="M20 11a8 8 0 1 0-2 6M20 5v6h-6"/>', back: '<path d="M4 11a8 8 0 1 1 2 6M4 5v6h6"/>', stop: '<rect x="7" y="7" width="10" height="10" rx="1.5" fill="currentColor"/>', down: '<path d="m7 10 5 5 5-5"/>', tuck: '<path d="M19 5l-6 6M13 6v5h5M5 19l6-6M11 18v-5H6"/>', x: '<path d="M7 7l10 10M17 7 7 17"/>'};
const I = n => `<svg class="i" viewBox="0 0 24 24" aria-hidden="true">${ICONS[n]}</svg>`;
document.querySelectorAll('i[data-p]').forEach(e => { e.outerHTML = I(e.dataset.p); });
const $ = s => document.querySelector(s), $$ = s => [...document.querySelectorAll(s)];
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => '&#' + c.charCodeAt() + ';');
const clock = s => { s = Math.max(0, Math.floor(s)); const p = n => String(n).padStart(2, '0'); return (s >= 3600 ? (s / 3600 | 0) + ':' : '') + p((s / 60 | 0) % 60) + ':' + p(s % 60); };
const later = ms => new Promise(r => setTimeout(r, ms));
const native = () => window.pywebview?.api;

/* Server calls. A refusal is shown and comes back as null. */
async function call(method, path, body, quiet) {
  try {
    const r = await fetch(path, {method, headers: body && !(body instanceof FormData) ? {'Content-Type': 'application/json'} : undefined,
                                 body: body instanceof FormData ? body : body && JSON.stringify(body)});
    const d = await r.json();
    if (d.ok !== false) return d;
    if (!quiet) toast(said(d.error) || tx('tFail'));
    return quiet ? d : null;
  } catch (e) {
    console.error(method, path, e);
    if (!quiet) toast(tx('tFail'));
    return null;
  }
}
const get = path => call('GET', path), post = (path, body, quiet) => call('POST', path, body || {}, quiet);

/* ── state ── */
const S = {
  list: [], cur: null, m: null,         // summaries; id and content of the meeting on screen
  q: '', hits: null, view: 'meeting',
  rec: null,                            // {id, paused, banked, since} while recording
  starting: false,
  lang: 'zh', backend: 'local', tr: false, vocab: '', hasKey: false,
  cloudModel: '', zhModel: 'breeze-q8', format: 'txt', show: 'notch', keep: 'keep', palette: 'mist',
  models: {}, download: null, usage: null, version: '',
  re: {active: false}, upload: null, versions: [], doing: null,
  exp: {translation: true, details: false, brief: false}, bars: {},
  notes: [], kept: [],                  // notices of the server; typed text that could not be saved
  picked: new Set(), anchor: null,      // meetings picked with Command or Shift; where a Shift range begins
};
const find = id => S.list.find(m => m.id === id);
const isLive = id => !!S.rec && S.rec.id === id;

/* ── motion ── */
const OUT = 'cubic-bezier(.2,.8,.2,1)', still = Aurora.still;
/* While the window is away (recording) animations stand still and never
   finish, so nothing may wait for one longer than it takes. */
const anim = (e, frames, o) => {
  if (still.matches || document.hidden) return {finished: Promise.resolve(), cancel() {}};
  const a = e.animate(frames, {easing: OUT, fill: 'backwards', ...o});
  return {get finished() { return Promise.race([a.finished, later((o.delay || 0) + o.duration + 60)]); }, cancel: () => a.cancel()};
};
const rise = (els, delay = 0) => els.slice(0, 16).forEach((e, i) => anim(e, [{opacity: 0, transform: 'translateY(9px)'}, {opacity: 1, transform: 'none'}], {duration: 420, delay: delay + i * 22}));
/* Re-ordered lists: what stays slides from where it was, what is new fades in. */
function flip(box, key, change) {
  const was = new Map([...box.children].filter(e => e.dataset[key]).map(e => [e.dataset[key], e.getBoundingClientRect().top]));
  change();
  for (const e of box.children) {
    const k = e.dataset[key];
    if (!k) continue;
    if (!was.has(k)) { if (was.size) anim(e, [{opacity: 0, transform: 'translateY(-10px) scale(.97)'}, {opacity: 1, transform: 'none'}], {duration: 480}); continue; }
    const d = was.get(k) - e.getBoundingClientRect().top;
    if (d) anim(e, [{transform: `translateY(${d}px)`}, {transform: 'none'}], {duration: 480});
  }
}

/* ── how meetings read ── */
const DEFAULT_TITLE = /^會議 \d{4}-\d\d-\d\d (\d\d:\d\d)$/;       // what the server names a recording
const nameOf = m => { const d = DEFAULT_TITLE.exec(m.title || ''); return d ? `${tx('meeting')} ${d[1]}` : m.title; };
const lengthOf = m => { const n = Math.max(1, Math.round((m.duration || 0) / 60)); return n < 60 ? tx('min', n) : tx('hour', n / 60 | 0, n % 60); };
const dayStart = d => new Date(d.getFullYear(), d.getMonth(), d.getDate());
function groupOf(m) {
  const now = new Date(), d = new Date(m.started), days = Math.round((dayStart(now) - dayStart(d)) / 864e5), weekday = (now.getDay() + 6) % 7;
  if (days <= 0) return tx('today');
  if (days === 1) return tx('yesterday');
  if (days <= weekday) return tx('week');
  if (days <= weekday + 7) return tx('lastWeek');
  return tx('month', d.getFullYear(), d.getMonth() + 1, d.getFullYear() === now.getFullYear());
}
const timeOf = m => m.started.slice(11, 16);
const dayOf = m => { const d = new Date(m.started), days = Math.round((dayStart(new Date()) - dayStart(d)) / 864e5); return days <= 0 ? tx('today') : days === 1 ? tx('yesterday') : `${d.getMonth() + 1}/${d.getDate()}`; };
const working = m => ['finishing', 'transcribing', 'retranscribing'].includes(m.state);

/* ── sidebar: meetings ── */
const mark = s => { const i = S.q ? s.toLowerCase().indexOf(S.q.toLowerCase()) : -1; return i < 0 ? esc(s) : esc(s.slice(0, i)) + '<mark>' + esc(s.slice(i, i + S.q.length)) + '</mark>' + esc(s.slice(i + S.q.length)); };
function under(m, hit) {
  if (isLive(m.id)) return `<span><i class="live-dot"></i>${tx(S.rec.paused ? 'paused' : 'recording')}</span>`;
  if (working(m)) return '<span><i class="sk wk"></i></span>';
  if (m.damaged) return `<span>${tx('dmg')}</span>`;
  if (hit?.snippet) { const i = hit.snippet.toLowerCase().indexOf(S.q.toLowerCase()); return `<span>${mark((i > 10 ? '…' : '') + hit.snippet.slice(Math.max(0, i - 8), i + 40))}</span>`; }
  return `<span>${timeOf(m)}　${lengthOf(m)}</span>`;
}
function drawList() {
  const box = $('#list'), pick = $('#pick');
  const rows = S.hits ? S.hits.map(h => [h.meeting, h]) : S.list.map(m => [m]);
  flip(box, 'm', () => {
    let html = '', group = '';
    for (const [m, hit] of rows) {
      const g = groupOf(m);
      if (g !== group) { group = g; html += `<h2>${esc(g)}</h2>`; }
      html += `<button class="m${S.picked.has(m.id) ? ' on' : ''}" data-m="${esc(m.id)}"><b>${mark(nameOf(m))}</b>${under(m, hit)}</button>`;
    }
    [...box.children].forEach(e => e !== pick && e.remove());
    pick.insertAdjacentHTML('afterend', html || (S.hits ? `<h2>${esc(tx('none', S.q))}</h2>` : ''));
  });
  const seen = new Set(rows.map(([m]) => m.id));
  for (const id of S.picked) if (!seen.has(id)) S.picked.delete(id);      // or they'd be deleted unseen
  drawPicked();
  drawPick();
}
/* Command adds one or takes it away, Shift takes all from the last one clicked
   to this, a plain click opens. The meeting on screen counts as the first, also
   when the app went there by itself: see load(). */
function pick(id, range) {
  const ids = $$('.m').map(e => e.dataset.m);
  if (!S.picked.size && S.view === 'meeting' && ids.includes(S.cur) && (range || S.cur !== id)) S.picked.add(S.cur);
  if (range) {
    const from = [S.anchor, S.cur, id].find(i => ids.includes(i));          // it may be gone, or not found
    const [a, b] = [ids.indexOf(from), ids.indexOf(id)].sort((x, y) => x - y);
    S.picked = new Set(ids.slice(a, b + 1));
  } else {
    S.picked.has(id) ? S.picked.delete(id) : S.picked.add(id);
    S.anchor = id;
  }
  drawPicked();
}
function unpick() { S.picked.clear(); S.anchor = S.cur; drawPicked(); }
function drawPicked() {
  const n = S.picked.size;
  $$('.m').forEach(e => { e.classList.toggle('on', S.picked.has(e.dataset.m)); e.setAttribute('aria-pressed', S.picked.has(e.dataset.m)); });
  $('.side').classList.toggle('picking', n > 0);
  $('#selbar').inert = !n;
  if (n) $('#seln').textContent = tx('picked', n);
}
const busy = m => working(m) || isLive(m.id);
/* To the Trash, one or many. Those still being recorded or transcribed stay. */
function askDelete(ids) {
  const all = ids.map(find).filter(Boolean), go = all.filter(m => !busy(m)), stay = all.length - go.length;
  if (!go.length) return toast(tx('delBusy'));
  ask(go.length > 1 ? tx('delHN', go.length) : tx('delH'), (go.length > 1 ? tx('delPN') : tx('delP', nameOf(go[0]))) + (stay ? tx('delStay', stay) : ''), tx('delB'), async () => {
    going = new Set(go.map(m => m.id));
    unpick();
    let n = 0;
    for (const id of [...going]) if (await call('DELETE', '/meetings/' + id)) n++; else going.delete(id);
    if (n) toast(n > 1 ? tx('tBinN', n) : tx('tBin'));
  }, true);
}
let going = new Set();                  // being deleted: not where to go next
/* The menu of a right click: for the one under the pointer, or for all that are
   picked when it is one of them. */
function context(e, id) {
  const many = S.picked.size > 1 && S.picked.has(id), m = find(id), box = $('#ctx'), off = busy(m);
  shut();
  const item = (a, i, t, no, cls = '') => `<button role="menuitem" class="${cls}" data-c="${a}" ${no ? 'disabled' : ''}>${I(i)}${esc(t)}</button>`;
  box.innerHTML = many ? item('del', 'bin', tx('delN', S.picked.size), false, 'red')
    : item('name', 'pen', tx('rename'), m.damaged) + item('export', 'send', tx('exp'), off || !m.line_count) + (m.has_audio ? item('retr', 're', tx('retr'), off || S.re.active) : '') + '<hr>' + item('del', 'bin', tx('del'), off, 'red');
  box.of = many ? [...S.picked] : [id];
  const w = box.offsetWidth, h = box.offsetHeight, x = Math.min(e.clientX, innerWidth - w - 8), y = e.clientY + h + 8 > innerHeight ? Math.max(8, e.clientY - h) : e.clientY;
  box.style.cssText = `left:${x}px;top:${y}px;--ox:${e.clientX - x}px;--oy:${e.clientY - y}px`;
  if (!many) $(`.m[data-m="${id}"]`).classList.add('asked');
  box.classList.remove('off');
}
const CONTEXT = {
  del: ids => askDelete(ids),
  async name([id]) { await open(id); const t = $('#title'); if (S.m?.id === id) { t.focus(); t.select(); } },
  async export([id]) { await open(id); if (S.m?.id === id) exporting(); },
  async retr([id]) { await open(id); if (S.m?.id === id) DO.retr(); },
};
function drawPick() {
  $$('.m').forEach(e => e.setAttribute('aria-current', e.dataset.m === S.cur && S.view === 'meeting'));
  const e = $('.m[aria-current=true]'), p = $('#pick');
  p.style.cssText = e ? `opacity:1;height:${e.offsetHeight}px;transform:translateY(${e.offsetTop}px)` : 'opacity:0';
}
function putSummary(m) {            // new or changed
  const i = S.list.findIndex(x => x.id === m.id);
  if (i < 0) { S.list.push(m); S.list.sort((a, b) => a.started < b.started ? 1 : a.started > b.started ? -1 : a.id < b.id ? 1 : -1); } else S.list[i] = m;
  const hit = S.hits?.find(h => h.meeting.id === m.id);
  if (hit) hit.meeting = m;
  drawList();
}
let searching = 0;
async function search(q) {
  S.q = q;
  const n = ++searching;
  if (!q) { S.hits = null; return drawList(); }
  await later(140);
  if (n !== searching) return;
  const d = await get('/meetings/search?q=' + encodeURIComponent(q));
  if (d && n === searching) { S.hits = d.results; drawList(); }
}

/* ── the meeting on screen ── */
/* Me / them only when the others are known to be on the far end of a call. */
const lineHTML = (l, i) => {
  const at = l.start != null ? clock(l.start) : esc(l.ts);
  if (l.tag === 'dropped') return `<div class="l skip" data-l="${i}"><time>${at}</time><span class="who" style="visibility:hidden"></span><div>${esc(said(l.text))}</div></div>`;
  const who = l.source === 'mic' ? 'me' : l.source === 'sys' ? 'them' : '';
  return `<div class="l" data-l="${i}"><time>${at}</time><span class="who ${who}" ${who ? '' : 'style="visibility:hidden"'}>${who ? tx(who) : ''}</span><div><p contenteditable="plaintext-only" spellcheck="false" data-e="text">${esc(l.text)}</p>${l.tr ? `<p class="y" contenteditable="plaintext-only" spellcheck="false" data-e="tr">${esc(l.tr)}</p>` : ''}</div></div>`;
};
const waitingHTML = () => [82, 58].map(w => `<div class="l wait"><time></time><span class="who" style="visibility:hidden"></span><div><div class="sk" style="width:${w}%"></div></div></div>`).join('');
const blankHTML = (h, p, more) => `<div class="blank"><div><h2>${esc(h)}</h2><p>${esc(p || '')}</p></div>${more || ''}</div>`;

let shown = {name: '', title: ''};      // what the title field was last given, and the title it stands for
let retitled = false;                   // something else has been saved since, while typing
function drawHead() {
  const m = S.m, t = $('#title');
  if (document.activeElement !== t) { shown = {name: m ? nameOf(m) : '', title: m?.title}; retitled = false; t.value = shown.name; }
  t.disabled = !m || !!m.damaged;
  $('#meta').textContent = m ? [`${dayOf(m)} ${timeOf(m)}`, isLive(m.id) || m.damaged ? '' : lengthOf(m), m.kind === 'recording' && m.in_person && !isLive(m.id) ? tx('room') : '', m.interrupted ? tx('interrupted') : ''].filter(Boolean).join('　') : '';
  $('#expb').hidden = $('#more').hidden = !m;
  $('#expb').disabled = !m || !m.lines.length || working(m) && m.state !== 'retranscribing';
}
function drawLines(first) {
  if (editing()) { stale = true; return; }                // see leaveLine()
  const m = S.m, box = $('#lines');
  $('#script').classList.toggle('nolabel', !m || m.in_person !== false);
  if (!m) box.innerHTML = S.list.length ? '' : blankHTML(tx('noneYet'), tx('noneYetP'));
  else if (m.lines.length) box.innerHTML = m.lines.map(lineHTML).join('') + (m.state === 'finishing' || m.state === 'transcribing' ? waitingHTML() : '');
  else if (isLive(m.id)) box.innerHTML = blankHTML(tx('wait'));
  else if (working(m)) box.innerHTML = waitingHTML();
  else if (m.damaged) box.innerHTML = blankHTML(tx('dmgH'), tx('dmgP') + (m.has_audio ? tx('dmgA') : ''), m.has_audio && `<button class="btn p" data-a="retr">${tx('dmgB')}</button>`);
  else box.innerHTML = blankHTML(tx('noLines'));
  box.style.height = box.querySelector('.blank') ? '100%' : '';
  box.style.maxWidth = box.querySelector('.blank') ? 'none' : '';
  if (first) { $('#script').scrollTop = isLive(S.cur) ? 1e9 : 0; rise([...box.children]); }
}
/* The user goes to a meeting. load() alone is for when the app does so by
   itself, which must not take anyone out of the settings. */
function open(id, jumpTo) {
  shut();
  show('meeting');
  return load(id, jumpTo);
}
/* Lines that arrive while a meeting is being fetched are neither in the answer
   nor on the page: every fetch collects them here and adds them afterwards. */
const catching = new Set();
let opening = 0;
async function load(id, jumpTo) {
  const n = ++opening, missed = [], before = find(id);
  stopAudio();
  menusOff();
  S.cur = S.anchor = id;
  drawPick();
  $('.m[aria-current=true]')?.scrollIntoView({block: 'nearest', behavior: still.matches || document.hidden ? 'instant' : 'smooth'});
  catching.add(missed);
  const d = id && await get('/meetings/' + id);
  const fade = n === opening && anim($('#script'), [{opacity: 1}, {opacity: 0}], {duration: S.m ? 110 : 0, fill: 'both'});
  if (fade) await fade.finished;
  catching.delete(missed);
  if (n !== opening) return void (fade && fade.cancel());
  typing()?.blur();                                       // saved where it was typed
  S.m = d ? latest(d.meeting, before) : null;
  const older = again;
  stale = again = false;
  drawHead();
  drawLines(true);
  fade.cancel();
  drawPlayer();
  drawDoing(true);
  drawBars();
  if (S.m) anim($('#title'), [{opacity: 0, transform: 'translateY(6px)'}, {opacity: 1, transform: 'none'}], {duration: 420});
  if (jumpTo != null) setTimeout(() => jump(jumpTo), 260);
  missed.forEach(addLine);
  if (older) renew();
}
/* An event about the meeting may have overtaken the answer to the fetch. */
const latest = (m, before) => { const now = find(m.id); return now && now !== before ? {...now, lines: m.lines} : m; };
/* What the server has by now, in place: the view, the playback and whatever is
   being typed stay as they are. */
let renewing = false, again = false;
async function renew() {
  const id = S.m?.id;
  if (renewing || id !== S.cur) { again = true; return; }  // the answer under way may be older than this
  if (!id) return;
  if (editing()) { stale = true; return; }                // leaveLine() comes back here
  renewing = true;
  let saved;
  do await (saved = saving); while (saved !== saving);    // or the answer has a line from before that was saved
  renewing = id === S.cur && id === S.m?.id && !editing();
  if (!renewing) { if (again) { again = false; renew(); } else if (editing()) stale = true; return; }
  const n = opening, missed = [], before = find(id), box = $('#script'), follow = isLive(id) && box.scrollHeight - box.scrollTop - box.clientHeight < 90;
  catching.add(missed);
  const d = await call('GET', '/meetings/' + id, null, true);
  catching.delete(missed);
  renewing = false;
  if (S.m?.id === S.cur && (again || n === opening && saved !== saving)) { again = false; return renew(); }
  if (n !== opening || !d?.meeting) return;               // load() looks at *again* itself
  if (editing()) { stale = true; return; }
  const m = latest(d.meeting, before), other = stale || m.state !== S.m.state || JSON.stringify(m.lines) !== JSON.stringify(S.m.lines);
  stale = false;
  S.m = m;
  drawHead();
  if (other) { drawLines(); if (follow) box.scrollTop = 1e9; }
  drawPlayer();
  drawDoing();
  missed.forEach(addLine);
}
addEventListener('visibilitychange', () => { if (!document.hidden) renew(); });
function jump(i) {
  const e = $(`[data-l="${i}"]`), box = $('#script');
  if (!e) return;
  $$('.l').forEach(x => x.classList.toggle('hit', x === e));
  box.scrollTo({top: e.offsetTop - box.clientHeight / 3, behavior: still.matches ? 'auto' : 'smooth'});
  seek(S.m.lines[i].start);
}
/* A line that has just been transcribed. */
function addLine(l) {
  catching.forEach(missed => missed.push(l));
  if (!S.m || l.meeting !== S.m.id) return;               // S.cur may be ahead of what is on screen
  if (l.index < S.m.lines.length) return;                 // already in what we loaded
  if (l.index > S.m.lines.length) return void renew();    // some never arrived; an index off by one edits the wrong line
  const box = $('#script'), follow = box.scrollHeight - box.scrollTop - box.clientHeight < 90, lines = $('#lines');
  const {meeting, index, live, in_person, ...line} = l;
  S.m.lines.push(line);
  if (S.m.in_person !== in_person) { S.m.in_person = in_person; box.classList.toggle('nolabel', in_person !== false); }
  if (S.m.lines.length === 1) { drawLines(); drawHead(); }       // now there is something to export
  else {
    const waiting = lines.querySelector('.wait');
    if (waiting) waiting.insertAdjacentHTML('beforebegin', lineHTML(line, index)); else lines.insertAdjacentHTML('beforeend', lineHTML(line, index));
  }
  const e = $(`[data-l="${index}"]`);
  if (e) anim(e, [{opacity: 0, transform: 'translateY(8px)', filter: 'blur(4px)'}, {opacity: 1, transform: 'none', filter: 'none'}], {duration: 560});
  if (follow) box.scrollTo({top: 1e9, behavior: still.matches ? 'auto' : 'smooth'});
}

/* ── what is still being done to it (right panel) ── */
let closing = 0;
function doingNow() {
  const m = S.m;
  if (!m) return null;
  if (m.state === 'finishing') return {kind: 'end', step: 0};
  if (m.state === 'transcribing') return {kind: 'up'};
  if (S.re.active && S.re.meeting === m.id) return {kind: 're'};
  if (S.doing?.id === m.id && S.doing.kind === 'end' && ['recording', 'converting'].includes(m.audio?.state)) return {kind: 'end', step: 1};
  return null;
}
function doingHTML(d) {
  const step = (k, i) => `<div class="st ${i < d.step ? 'ok' : i === d.step ? 'now' : ''}"><i>${I('ok')}</i><b>${tx(k)}</b></div>`;
  const bones = '<div class="pre2">' + [92, 100, 70].map(w => `<div class="sk" style="width:${w}%"></div>`).join('') + '</div>';
  if (d.kind === 'end') return `<div><h3>${tx('p0')}</h3><p>${tx('p4')}</p><div style="margin-top:12px">${step('p1', 0)}${step('p2', 1)}</div></div>`;
  if (d.kind === 'up') return `<div><h3>${tx('up0')}</h3><p id="doingp">${tx('upP', S.upload?.done + 1 || 1, S.upload?.total || 1)}</p>${bones}</div>`;
  return `<div><h3>${tx('re0')}</h3><p id="doingp">${tx('reP', S.re.done, S.re.total)}</p>${bones}<button class="btn" data-a="stopRe" style="margin-top:16px">${tx('stopRe')}</button></div>`;
}
/* Each finished step stays visible for a moment, so that one sees it happen. */
async function drawDoing(at_once) {
  const d = doingNow(), was = S.doing, box = $('#sum'), n = ++closing;
  if (d) {
    const same = was && was.id === S.cur && was.kind === d.kind;
    S.doing = {...d, id: S.cur};
    if (!same) box.innerHTML = doingHTML(d);
    else if (d.kind === 'end') $$('#sum .st').forEach((e, i) => { e.classList.toggle('ok', i < d.step); e.classList.toggle('now', i === d.step); });
    else $('#doingp').textContent = d.kind === 'up' ? tx('upP', S.upload?.done + 1 || 1, S.upload?.total || 1) : tx('reP', S.re.done, S.re.total);
    $('#body').classList.add('side');
    return;
  }
  if (was && was.id === S.cur && was.kind === 'end' && !at_once) {
    for (const i of [0, 1]) {
      const e = $$('#sum .st')[i];
      if (!e || e.classList.contains('ok')) continue;
      e.classList.remove('now'); e.classList.add('ok');
      $$('#sum .st')[i + 1]?.classList.add('now');
      await later(650);
      if (n !== closing) return;
    }
    await later(500);
    if (n !== closing) return;
  }
  S.doing = null;
  $('#body').classList.remove('side');
}

/* ── playing ── */
const audio = $('#audio');
let wantsAt = null;
function drawPlayer() {
  const m = S.m, live = !!m && isLive(m.id), on = !!m && !live && m.has_audio && m.state !== 'finishing';
  const box = $('#play');
  box.classList.toggle('off', !live && !on);
  box.classList.toggle('rec-on', live);
  box.classList.toggle('is-paused', live && S.rec.paused);
  $('#lives').textContent = live ? tx(S.rec.paused ? 'paused' : 'recording') : '';
  // The file is another one after the conversion: ask for that, and go on where this one was.
  const src = on && `/meetings/${m.id}/audio` + (m.audio?.file ? '?file=' + m.audio.file : ''), was = audio.getAttribute('src');
  if (on && (src !== was || audio.error)) {
    const same = !!was?.includes(m.id), at = same ? wantsAt ?? audio.currentTime : 0, going = same && !audio.paused;
    audio.src = src;
    wantsAt = at || null;
    position(at);
    if (going) audio.play().catch(() => {});
  }
  if (!on) { audio.removeAttribute('src'); wantsAt = null; }
  box.classList.toggle('on', live ? !S.rec.paused : !audio.paused);
}
const total = () => Number.isFinite(audio.duration) && audio.duration || S.m?.duration || 0;
function position(t) {
  const k = $('#sk'), len = total();
  $('#pt').textContent = clock(t);
  $('#len').textContent = clock(len);
  k.max = len || 1;
  k.value = t;
  k.style.setProperty('--p', (len ? Math.min(100, t / len * 100) : 0) + '%');
}
function seek(t) {
  if (t == null || !audio.src) return;
  if (audio.readyState) audio.currentTime = t; else wantsAt = t;
  position(t);
  markNow(t);
}
function markNow(t = audio.currentTime) {
  let now = -1;
  if (S.m && (t > 0 || !audio.paused)) S.m.lines.forEach((l, i) => { if (l.start != null && l.start <= t + .05) now = i; });
  $$('.l').forEach(e => e.classList.toggle('now', +e.dataset.l === now));
}
function stopAudio() { audio.pause(); markNow(0); }
function togglePlay() { if (!audio.src) return; audio.paused ? audio.play().catch(() => toast(tx('tFail'))) : audio.pause(); }
audio.addEventListener('loadedmetadata', () => { if (wantsAt != null) { audio.currentTime = wantsAt; wantsAt = null; } position(audio.currentTime); });
audio.addEventListener('timeupdate', () => { if (wantsAt != null) return; position(audio.currentTime); markNow(); });
for (const e of ['play', 'pause', 'ended']) audio.addEventListener(e, () => {
  $('#play').classList.toggle('on', !audio.paused || !!S.m && isLive(S.m.id) && !S.rec.paused);
  $('#pbtn').setAttribute('aria-label', tx(audio.paused ? 'play' : 'pause'));
  if (!audio.paused) $$('.hit').forEach(x => x.classList.remove('hit'));
});

/* ── recording ── */
const recSeconds = () => S.rec ? (S.rec.banked + (S.rec.since ? Date.now() - S.rec.since : 0)) / 1000 : 0;
function drawRecord() {
  const b = $('#rec'), two = $('#second');
  b.disabled = S.starting;
  if (S.rec) {
    b.innerHTML = I(S.rec.paused ? 'mic' : 'pause') + `<span>${tx(S.rec.paused ? 'resume' : 'pause')}</span><b id="rect">${clock(recSeconds())}</b>`;
    two.innerHTML = I('stop') + `<span>${tx('end')}</span>`;
    two.setAttribute('aria-label', tx('end'));
  } else {
    b.innerHTML = I('mic') + `<span>${tx('rec')}</span>`;
    two.innerHTML = I('up') + `<span>${tx('imp')}</span>`;
    two.setAttribute('aria-label', tx('impA'));
  }
  $('#win').classList.toggle('is-paused', !!S.rec?.paused);
}
setInterval(() => { if (!S.rec) return; const t = clock(recSeconds()); const e = $('#rect'); if (e) e.textContent = t; $('#livet').textContent = t; }, 500);
async function record() {
  if (S.starting) return;
  if (S.rec) return void post('/pause');
  if (S.backend === 'cloud' && !S.hasKey) return needKey();
  S.starting = true;
  drawRecord();
  const slow = setTimeout(() => toast(tx('starting')), 900), at = S.view;
  await post('/clear', {}, true);         // the server's own page buffer; meetings are kept
  const d = await post('/start', {language: S.lang, backend: S.backend});
  clearTimeout(slow);
  S.starting = false;
  drawRecord();
  if (!d) return;
  hideToast();
  if (d.fallback_model) toast(tx('mFallback'));
  (S.view === at ? open : load)(d.meeting);     // the user may have gone to the settings meanwhile
}
/* From the event stream, so both windows agree. */
let freshT;
function recState(d, id) {
  if (!d.recording) {
    const was = S.rec?.id;
    S.rec = null;
    drawRecord();
    drawQuick();
    if (was) { const m = find(was); if (m) putSummary({...m, state: 'finishing'}); if (S.cur !== was) { if (!typing() || !document.hasFocus()) load(was); } else if (S.m?.id === was) { S.m.state = 'finishing'; drawHead(); drawLines(); drawPlayer(); drawDoing(); } }
    delete S.bars.sys; delete S.bars.queue;
    if (was) { S.bars.fresh = was; clearTimeout(freshT); freshT = setTimeout(() => { delete S.bars.fresh; drawBars(); }, 60000); }
    drawBars();
    return;
  }
  S.rec ||= {id, paused: false, banked: 0, since: 0};
  if (id) S.rec.id = id;
  const r = S.rec;
  r.paused = d.paused;
  if (!d.paused && !r.since) r.since = Date.now();
  if (d.paused && r.since) { r.banked += Date.now() - r.since; r.since = 0; }
  drawRecord();
  drawQuick();
  drawBars();
  drawList();
  if (S.m && isLive(S.m.id)) { drawPlayer(); drawHead(); }
}

/* ── quick settings beside Record ── */
const words = () => S.vocab.split('\n').map(w => w.trim()).filter(w => w && !w.startsWith('#'));
const locked = {lang: () => !!S.rec && S.backend === 'local', backend: () => !!S.rec};
function drawQuick() {
  const v = {lang: tx('l' + S.lang), backend: tx('b' + S.backend), tr: tx(S.tr ? 'trOn' : 'off'), voc: tx('vocN', words().length)};
  for (const k in v) {
    const e = $('#v-' + k);
    if (e.textContent && e.textContent !== v[k]) anim(e, [{opacity: 0, transform: 'translateY(6px)'}, {opacity: 1, transform: 'none'}], {duration: 320});
    e.textContent = v[k];
  }
  $('[data-q=tr]').setAttribute('aria-checked', S.tr);
  for (const k in locked) { const b = $(`[data-q=${k}]`); b.disabled = locked[k](); b.title = b.disabled ? tx('locked') : ''; }
  let note = S.backend === 'cloud' ? (S.tr ? 'nBoth' : 'nBe') : S.tr ? 'nTr' : '';
  note = note && tx(note);
  const u = S.usage;
  if (S.tr && u?.exhausted) note = tx('usageOut', u.reset);
  else if (S.tr && u?.limit && u.remaining / u.limit < .15) note = tx('usageLow');
  if (note) $('#qn span').textContent = note;
  $('#qn').classList.toggle('on', !!note);
  $('#qn').title = S.tr && u?.used ? tx('usage', u.used) : '';
}
let qopen = '';
function qshut() { qopen = ''; $('#qp').classList.add('off'); $$('[data-q][aria-expanded]').forEach(e => e.setAttribute('aria-expanded', false)); }
const tagsHTML = () => words().map(w => `<button data-rm="${esc(w)}" aria-label="${esc(tx('rm', w))}">${esc(w.replace('=>', ' → '))}${I('x')}</button>`).join('');
async function quick(k) {
  if (k === 'tr') { qshut(); return translate(!S.tr); }
  if (qopen === k) return qshut();
  qshut();
  qopen = k;
  $(`[data-q=${k}]`).setAttribute('aria-expanded', true);
  if (k === 'voc') {
    const d = await get('/vocab');
    if (!d || qopen !== k) return;
    S.vocab = d.text || '';
    drawQuick();
    $('#qp').innerHTML = `<div class="voc"><p>${tx('vocP')}</p><form id="vf"><input id="vi" placeholder="${tx('vocPh')}" aria-label="${tx('vocPh')}" autocomplete="off" spellcheck="false"><button class="btn p">${tx('add')}</button></form><div class="tags" id="tags">${tagsHTML()}</div><small>${esc(tx('vocFix'))}</small></div>`;
  } else {
    const all = k === 'lang' ? ['zh', 'en', 'auto'] : ['local', 'cloud'], pre = k === 'lang' ? 'l' : 'b';
    $('#qp').innerHTML = all.map(x => `<button class="opt" role="menuitemradio" aria-checked="${S[k] === x}" data-o="${x}"><div>${tx(pre + x)}<small>${tx(pre + x + 'S')}</small></div>${I('ok')}</button>`).join('');
  }
  $('#qp').classList.remove('off');
  if (k === 'voc') $('#vi').focus({preventScroll: true});
}
async function choose(k, v) {
  if (k === 'backend' && v === 'cloud' && !S.hasKey) { qshut(); return needKey(); }
  const was = S[k];
  S[k] = v;
  $$('#qp .opt').forEach(e => e.setAttribute('aria-checked', e.dataset.o === v));
  drawQuick();
  setTimeout(qshut, still.matches ? 0 : 180);
  if (!await post(k === 'lang' ? '/language' : '/backend', {[k === 'lang' ? 'language' : 'backend']: v})) { S[k] = was; return drawQuick(); }
  wantModel();
}
function translate(on) {
  const go = async () => { S.tr = on; drawQuick(); if (!await post('/translate', {enabled: on})) { S.tr = !on; drawQuick(); } };
  if (!on) return go();
  if (!S.hasKey) return needKey();
  // Asked once, where it matters: this is the only thing that leaves a Mac set to local.
  if (S.backend === 'local' && !localStorage.getItem('mt.tr.ok')) return ask(tx('trH'), tx('trP'), tx('trB'), () => { localStorage.setItem('mt.tr.ok', '1'); go(); });
  go();
}
const needKey = () => ask(tx('keyH'), tx('keyP'), tx('keyGo'), () => { show('settings'); setTimeout(() => { $('#key')?.scrollIntoView({block: 'center', behavior: 'smooth'}); $('#key')?.focus({preventScroll: true}); }, 380); });
async function saveVocab(text) { const was = S.vocab; S.vocab = text; drawQuick(); if (!await post('/vocab', {text})) { S.vocab = was; drawQuick(); return false; } return true; }
const addWords = all => {
  const add = [...new Set(all.map(w => w.trim().replace(/\s*(=>|→)\s*/, '=>')))].filter(w => w && !w.startsWith('#') && !words().includes(w));
  return add.length ? saveVocab(S.vocab.replace(/\n*$/, '') + (S.vocab.trim() ? '\n' : '') + add.join('\n') + '\n') : true;
};
const dropWord = w => saveVocab(S.vocab.split('\n').filter(l => l.trim() !== w).join('\n'));
/* A better model for the language, fetched quietly; the built-in one works meanwhile. */
function wantModel() {
  if (S.backend !== 'local') return;
  const want = S.lang === 'zh' ? S.zhModel : 'large-v3-turbo-q8_0';
  if (S.models[want] && !S.models[want].downloaded && !S.download?.active) post('/model/download', {model: want}, true);
}

/* ── settings ── */
function show(v) {
  if (S.view === v) return;
  S.view = v;
  $('#main').classList.toggle('off', v !== 'meeting');
  $('#prefs').classList.toggle('off', v !== 'settings');
  $('#setb').setAttribute('aria-pressed', v === 'settings');
  if (v === 'settings') { shut(); audio.pause(); drawSettings(); rise($$('#prefs .pbody>div>*'), 80); }
  drawPick();
}
const SELECTS = {
  sShow: ['show', v => post('/strip', {mode: v})],
  sKeep: ['keep', v => post('/audio_retention', {audio_retention: v})],
  sZh: ['zhModel', async v => { const d = await post('/zh_model', {model: v}); if (d?.models) S.models = d.models; wantModel(); return d; }],
  sCl: ['cloudModel', v => post('/cloud_model', {model: v})],
  sCal: ['calendar', v => useCalendar(v)],
  sFmt: ['format', v => post('/export_format', {format: v})],
};
const modelsHTML = () => Object.entries(tx('models')).map(([k, [name, about]]) => {
  const st = S.models[k] || {}, going = S.download?.active && S.download.model === k, failed = !S.download?.active && S.download?.error && S.download.model === k;
  const right = st.bundled || st.downloaded ? `<span class="tick">${tx('mOk')}</span>` : going ? `<span class="tick" style="color:var(--sub)">${tx('mGoing', S.download.percent)}</span>` : `<button class="btn" data-get="${k}">${tx('mGet')}</button>`;
  return `<div class="row"><div>${name}<small>${failed ? tx('mFail') : about}</small></div>${right}</div>`;
}).join('');
function drawSettings() {
  const typed = $('#prefs #key')?.value;                  // a key half typed is not to be lost
  const pick = (k, hint, all) => `<div class="row"><div>${tx(k)}<small>${tx(hint)}</small></div><select data-s="${k}" aria-label="${tx(k)}">${Object.entries(tx(all)).map(([v, n]) => `<option value="${v}" ${(S[SELECTS[k][0]] || 'off') === v ? 'selected' : ''}>${n}</option>`).join('')}</select></div>`;
  $('#prefs').innerHTML = `<div class="top"><div><div class="title">${tx('set')}</div><p class="lead">${tx('sLead')}</p></div><button class="btn" data-a="meeting">${tx('done')}</button></div><div class="pbody"><div>
<h3>${tx('sLook')}</h3><div class="row"><div>${tx('sPal')}<div class="pal" role="group" aria-label="${tx('sPal')}">${Object.entries(Aurora.PALETTES).map(([k, c]) => `<button data-pal="${k}" aria-pressed="${k === S.palette}"><i style="background:conic-gradient(from 210deg,${[...c, c[0]].join(',')})"></i>${PALETTE_NAMES[LANG][k]}</button>`).join('')}</div></div></div>
<div class="row"><div>${tx('sUi')}</div><div class="seg" id="lang"><i></i><button data-lang="zh" aria-pressed="${LANG === 'zh'}">中文</button><button data-lang="en" aria-pressed="${LANG === 'en'}">English</button></div></div>
<h3>${tx('sRec')}</h3>${pick('sShow', 'sShowH', 'show')}${pick('sKeep', 'sKeepH', 'keep')}${pick('sCal', 'sCalH', 'cal')}
<h3>${tx('sTrans')}</h3>${pick('sZh', 'sZhH', 'zhm')}${pick('sCl', 'sClH', 'clm')}
<div class="row"><div>${tx('sKey')}<small>${tx('sKeyH')}　<a href="https://console.groq.com/keys" target="_blank">${tx('keyGet')}</a></small>${keyHTML()}</div></div>
<h3>${tx('sModels')}</h3><div id="models">${modelsHTML()}</div>
<h3>${tx('exp')}</h3>${pick('sFmt', 'sFmtH', 'fmt')}
<h3>${tx('sHelp')}</h3><div class="links"><button class="btn" data-a="guide">${tx('hGuide')}</button><button class="btn" data-a="logs">${tx('hLogs')}</button><button class="btn" data-a="notices">${tx('hNotices')}</button></div><p class="say">Meeting Transcriber ${esc(S.version)}</p></div></div>`;
  if (typed) $('#prefs #key').value = typed;
  drawSeg();
}
const keyHTML = () => `<form class="key" id="kf"><input type="password" id="key" placeholder="${tx(S.hasKey ? 'keyHas' : 'keyPh')}" aria-label="${tx('sKey')}" autocomplete="off" spellcheck="false"><button class="btn">${tx('keyB')}</button></form><p class="say" id="keysay"></p>`;
/* The guide, opened from the settings, has a field of its own in front of theirs. */
const inFront = id => $('#veil:not(.off) ' + id) || $(id);
async function saveKey() {
  const i = inFront('#key'), say = inFront('#keysay'), tell = (t, c = '') => { say.textContent = t; say.className = 'say ' + c; };
  tell(tx('keyTest'));
  const d = await post('/key', {key: i.value.trim()}, true);
  if (!d || !d.ok) return tell(said(d?.error || tx('tFail')), 'bad');
  S.hasKey = true;
  i.value = '';
  $$('#key').forEach(e => { e.placeholder = tx('keyHas'); });
  tell(tx('keyOk'), 'good');
}
const drawSeg = () => { const b = $('#lang [aria-pressed=true]'); if (b) $('#lang i').style.cssText = `width:${b.offsetWidth}px;transform:translateX(${b.offsetLeft}px)`; };
function words_() {                     // everything that isn't redrawn from state
  document.documentElement.lang = LANG === 'zh' ? 'zh-Hant-TW' : 'en';
  $$('[data-i]').forEach(e => { e.textContent = tx(e.dataset.i); });
  $$('[data-al]').forEach(e => e.setAttribute('aria-label', tx(e.dataset.al)));
  $$('[data-ph]').forEach(e => { e.placeholder = tx(e.dataset.ph); });
  $('#pbtn').setAttribute('aria-label', tx(audio.paused ? 'play' : 'pause'));
  drawRecord();
  drawQuick();
}
async function setLanguage(l) {
  if (l === LANG) return;
  const parts = [$('.side'), $('#main'), $('#prefs')].filter(e => !e.classList.contains('off'));
  const out = parts.map(e => anim(e, [{opacity: 1}, {opacity: 0}], {duration: 150, fill: 'both'}));
  await Promise.all(out.map(a => a.finished));
  LANG = l;
  qshut();
  words_();
  drawList();
  drawHead();
  drawLines();
  drawPlayer();
  drawBars();
  S.doing = null;
  drawDoing(true);
  if (S.view === 'settings') { const y = $('.pbody').scrollTop; drawSettings(); $('.pbody').scrollTop = y; }
  if ($('#dlg').classList.contains('ob') && !$('#veil').classList.contains('off')) guide(guideAt);
  out.forEach(a => a.cancel());
  parts.forEach(e => anim(e, [{opacity: 0}, {opacity: 1}], {duration: 320}));
}
function look(l) {
  S.palette = l.palette;
  Aurora.palette(l.palette);
  $$('[data-pal]').forEach(e => e.setAttribute('aria-pressed', e.dataset.pal === l.palette));
  setLanguage(l.lang);
}

/* ── menus, dialogs, messages ── */
let back = null;
function menusOff() { lookAway(); $('#menu').classList.add('off'); $('#exp').classList.add('off'); $('#ctx').classList.add('off'); $$('.m.asked').forEach(e => e.classList.remove('asked')); }
function shut() { menusOff(); qshut(); }
function dialog(html, cls = '', label = '') {
  shut();
  const d = $('#dlg');
  if ($('#veil').classList.contains('off')) back = document.activeElement;
  d.className = 'dlg ' + cls;
  d.setAttribute('aria-label', label);
  d.innerHTML = html;
  $('#veil').classList.remove('off');
  (d.querySelector('.p') || d.querySelector('button'))?.focus({preventScroll: true});
}
function undialog() { $('#veil').classList.add('off'); yes = null; back?.focus?.({preventScroll: true}); back = null; }
const mustAnswer = () => /\b(ob|must)\b/.test($('#dlg').className);
let yes = null;
function ask(h, p, button, then, danger) { dialog(`<h2>${esc(h)}</h2><p>${esc(p)}</p><div class="act"><button class="btn" data-a="no">${tx('cancel')}</button><button class="btn ${danger ? 'd' : 'p'}" data-a="yes">${esc(button)}</button></div>`, '', h); yes = then; if (danger) $('[data-a=no]').focus(); }
let toastT, onToast = null;
function hideToast() { clearTimeout(toastT); $('#toast').classList.add('off'); }
function toast(text, button, then) {
  const e = $('#toast'), go = () => { onToast = then || null; e.innerHTML = `<span>${esc(text)}</span>${button ? `<button data-a="toast">${esc(button)}</button>` : ''}`; e.classList.remove('off'); };
  clearTimeout(toastT);
  if (e.classList.contains('off')) go(); else { e.classList.add('off'); setTimeout(go, 190); }
  toastT = setTimeout(() => e.classList.add('off'), button ? 8000 : 4200);
}
/* Naming by the calendar is offered once there is a recording it could name.
   Closing the offer turns it off; the settings have it too. */
const calOffer = () => !S.calendar && !S.rec && S.list.some(m => m.kind === 'recording' && !m.damaged && !working(m) && DEFAULT_TITLE.test(m.title));
async function useCalendar(v) {
  const d = await post('/calendar', {calendar: v}, true);
  if (v === 'on' && d?.state !== 'granted') toast(tx(d?.state === 'denied' ? 'calNo' : 'tFail'), d?.state === 'denied' && tx('pSet'), DO.calSettings);
  return d?.calendar === v;
}
/* Notices that stay until they no longer apply. The server's come by key (_notice in app.py). */
const NOTES = {mic_lost: () => [tx('bMic')], sys_silent: () => [tx('bQuiet'), 'sysSettings', tx('bSysB')], not_saved: () => [tx('bSave')], audio_lost: () => [tx('bAudio')]};
function drawBars() {
  const b = S.bars, all = new Map();      // name → what is in it
  const bar = (name, cls, text, a, label, x = true) => all.set(name, [cls, `<span>${esc(text)}</span>${a ? `<button class="btn" data-a="${a}">${esc(label)}</button>` : ''}${x ? `<button class="btn icon" data-hide="${name}" aria-label="${tx('close')}">${I('x')}</button>` : ''}`]);
  S.kept.forEach(k => bar('kept' + k.n, 'bad', tx('bKept', k.text), 'copyKept', tx('copy')));
  S.notes.forEach(k => NOTES[k] && bar(k, 'bad', ...NOTES[k]()));
  if (b.sys) bar('sys', 'bad', ...b.sys === 'unstable' ? [tx('bSysU')] : [tx('bSys'), 'sysSettings', tx('bSysB')]);
  if (b.queue > 2) bar('queue', '', tx('bQueue', b.queue), '', '', false);
  if (b.fresh && b.fresh === S.cur) bar('fresh', '', tx('bFresh'), 'drop', tx('bFreshB'));
  if (b.update) bar('update', '', tx('bUpdate', b.update.version), 'update', tx('bUpdateB'));
  if (calOffer()) bar('cal', '', tx('bCal'), 'calNames', tx('pGo'));
  const box = $('#bars'), had = new Map([...box.children].filter(e => !e.gone).map(e => [e.dataset.b, e]));
  const flat = {height: 0, paddingBlock: 0, marginTop: '-8px', opacity: 0}, full = e => ({height: e.offsetHeight + 'px', opacity: 1});
  for (const [name, e] of had) if (!all.has(name)) { e.gone = true; e.inert = true; anim(e, [full(e), flat], {duration: 260, fill: 'both'}).finished.then(() => e.remove()); }
  const names = [...all.keys()];
  for (const [name, [cls, html]] of all) {
    let e = had.get(name);
    if (!e) { e = document.createElement('div'); e.dataset.b = name; }
    if (e.html === html) continue;
    e.className = 'barn ' + cls;
    e.innerHTML = e.html = html;
    if (!had.has(name)) { box.insertBefore(e, had.get(names.slice(names.indexOf(name) + 1).find(k => had.has(k))) || null); anim(e, [flat, full(e)], {duration: 320}); }
  }
}
async function menu() {
  const e = $('#menu'), id = S.m.id;
  if (!e.classList.contains('off')) return shut();
  shut();
  const v = (await call('GET', `/meetings/${id}/versions`, null, true))?.versions || [];
  if (S.m?.id !== id) return;
  S.versions = v.filter(x => !x.current);
  const when = x => { const at = x.replaced, twice = S.versions.filter(y => y.replaced.slice(0, 16) === at.slice(0, 16)).length > 1; return tx('restoreTo', dayOf({started: at}), at.slice(11, twice ? 19 : 16)); };
  const how = x => tx('verS', x.lines.filter(l => l.tag !== 'dropped').length, tx('b' + x.backend), x.backend === 'local' && tx('models')[x.model]?.[0]);
  const m = S.m, busy = working(m) || isLive(m.id), item = (a, i, t, off) => `<button role="menuitem" class="btn_" data-a="${a}" ${off ? 'disabled style="opacity:.45;pointer-events:none"' : ''}>${I(i)}${tx(t)}</button>`;
  e.innerHTML = (m.has_audio || isLive(m.id) ? item('retr', 're', 'retr', busy || S.re.active) : '') + S.versions.map(x => `<button role="menuitem" class="btn_" data-v="${x.id}" ${busy ? 'disabled style="opacity:.45;pointer-events:none"' : ''}>${I('back')}<div>${esc(when(x))}<small>${esc(how(x))}</small></div></button>`).join('') + item('del', 'bin', 'del', busy);
  e.classList.remove('off');
}
function exporting() {
  const e = $('#exp');
  if (!e.classList.contains('off')) return shut();
  shut();
  const row = (k, t, hint, more = '') => `<div class="row"><button class="ck" role="checkbox" aria-label="${tx(t)}" aria-checked="${S.exp[k]}" data-x="${k}">${I('ok')}</button><div>${tx(t)}${hint ? `<small>${tx(hint)}</small>` : ''}${more}</div></div>`;
  e.innerHTML = `<h2>${tx('exH')}</h2>${S.m.lines.some(l => l.tr) ? row('translation', 'exB') : ''}${row('details', 'exD', 'exDS', '<div class="qn" id="cal" role="status"><p></p></div>')}${row('brief', 'exI', 'exIS')}<div class="act"><button class="btn" data-a="copy">${I('copy')}${tx('copy')}</button><button class="btn p" data-a="save">${tx('save')}</button></div>`;
  e.classList.remove('off');
  lookUp();
}
const exportURL = (id, fmt) => `/meetings/${id}/export?format=${fmt}&translation=${+S.exp.translation}&details=${+S.exp.details}&brief=${+S.exp.brief}`;
/* "Meeting details" says what it takes from the calendar. Nothing looks at the
   calendar while that box is empty, and macOS asks only after "Allow". */
let looking = null, lookNo = 0, access = '';
function lookAway() { lookNo++; looking = null; }
function calLine(html) {
  const p = $('#cal p');
  if (!p) return;
  const had = $('#cal').classList.contains('on'), held = p.contains(document.activeElement), from = p.offsetHeight;
  if (html) p.innerHTML = `<span>${html}</span>`;
  $('#cal').classList.toggle('on', !!html);
  if (html && had) { anim(p, [{height: from + 'px'}, {height: p.scrollHeight + 'px'}], {duration: 280}); anim(p.firstChild, [{opacity: 0}, {opacity: 1}], {duration: 280}); }
  if (held) $('[data-x=details]').focus({preventScroll: true});       // its button is gone
}
const calBusy = key => calLine(`<b class="st now"><i></i>${tx(key)}</b>`);
function lookUp() {
  lookAway();
  access = '';
  if (!S.exp.details) return calLine('');
  const no = lookNo;
  calBusy('calWait');
  looking = call('GET', `/meetings/${S.cur}/calendar`, null, true).then(d => { if (no === lookNo) { looking = null; calSay(d || {}); } });
}
function calSay({state, title, people}) {
  const button = (a, t) => `<button class="btn" data-a="${a}">${tx(t)}</button>`;
  access = state;
  calLine(state === 'found' ? esc(tx('calHas', title, people)) : state === 'ask' ? tx('calAsk') + button('calAsk', 'pGo') : state === 'denied' ? tx('calNo') + button('calSettings', 'pSet')
    : tx({none: 'calNone', unknown: 'calNever'}[state] || 'calOff'));
}
async function calAllow() {
  lookAway();
  const no = lookNo;
  calBusy('pAsk');
  const d = await post('/calendar/access', {}, true);
  if (no !== lookNo) return;
  if (d?.state === 'granted') lookUp(); else calSay(d || {});
}
/* Back from System Settings. */
addEventListener('focus', () => { if (access === 'denied' && !$('#exp').classList.contains('off')) lookUp(); });
/* The menu stays until the calendar has answered, so the wait can be seen. */
async function exportReady() {
  if (looking) { $$('#exp .act button').forEach(b => { b.disabled = true; }); await looking; }
  shut();
}

/* ── first run ── */
let guideAt = 1, way = 'local', polling = 0, meter = 0, testing = false, sysRefused = false;
function guide(n) {
  if (S.rec) return toast(tx('locked'));
  guideAt = n;
  const foot = `<div class="act">${n > 1 ? `<button class="btn" data-a="obPrev">${tx('obPrev')}</button>` : ''}<button class="btn p" data-a="obNext">${tx(n === 4 ? 'obGo' : 'obNext')}</button></div>`;
  const head = `<p class="step">${tx('obOf', n, 4)}</p><h2>${tx('ob' + n)}</h2><p>${tx(`ob${n}P`)}</p>`;
  const perm = (k, go) => `<div class="row"><div>${tx(k)}<small>${tx(k + 'S')}</small>${k === 'pMic' ? '<div class="meterw" id="meter" hidden><i></i></div>' : ''}</div><span id="${k}">${`<button class="btn" data-a="${go}">${tx('pGo')}</button>`}</span></div>`;
  const choice = (k, t) => `<button class="way" role="radio" aria-checked="${way === k}" data-way="${k}"><div><b>${tx(t)}</b><span>${tx(t + 'S')}</span></div></button>`;
  const middle = {1: `<p>${tx('ob1Q')}</p>`, 2: `${perm('pSys', 'askSys')}${perm('pMic', 'askMic')}<p class="say" id="obsay"></p><p class="say">${tx('ob2Tip')}</p>`,
    3: `<div role="radiogroup" aria-label="${tx('ob3')}">${choice('local', 'obL')}${choice('cloud', 'obC')}</div>${way === 'cloud' ? `<p class="say" style="margin-bottom:0"><a href="https://console.groq.com/keys" target="_blank">${tx('keyGet')}</a></p>` + keyHTML() : ''}`, 4: ''}[n];
  dialog(head + middle + foot, 'ob', tx('ob' + n));
  clearInterval(polling);
  if (n === 2) { permissions(); polling = setInterval(permissions, 2000); } else quiet();
}
async function quiet() { if (testing) { testing = false; await native()?.stop_mic_test?.(); } }
async function permissions() {
  if (guideAt !== 2 || $('#veil').classList.contains('off') || !native()) return;
  const [sys, mic] = await Promise.all([native().check_system_audio_permission(), native().check_microphone_permission()]);
  if (guideAt !== 2 || !$('#pSys')) return;
  const on = `<span class="tick">${tx('pOn')}</span>`, say = $('#obsay'), tell = (t, c = '') => { say.textContent = t; say.className = 'say ' + c; };
  if (sys?.granted) $('#pSys').innerHTML = on;
  if (mic?.granted || testing) $('#pMic').innerHTML = on;
  // Once refused, macOS never asks again: only System Settings helps.
  if (sys?.status === 'denied') { if (!sysRefused) { sysRefused = true; $('#pSys').innerHTML = `<button class="btn" data-a="sysSettings">${tx('pSet')}</button>`; } tell(tx('pSysNo'), 'bad'); }
  else if (mic?.status === 2) { $('#pMic').innerHTML = `<button class="btn" data-a="micSettings">${tx('pSet')}</button>`; tell(tx('pMicNo'), 'bad'); }
  else if (sys?.granted && (mic?.granted || testing)) tell(tx('pBoth'), 'good');
}
async function guideNext() {
  if (guideAt === 3) {
    if (way === 'cloud' && !S.hasKey) { if (inFront('#key').value.trim()) await saveKey(); else { inFront('#keysay').textContent = tx('keyP'); inFront('#keysay').className = 'say bad'; inFront('#key').focus(); } if (!S.hasKey) return; }
    S.backend = way;
    await post('/backend', {backend: way});
    drawQuick();
  }
  if (guideAt < 4) return guide(guideAt + 1);
  clearInterval(polling);
  quiet();
  undialog();
  post('/onboarding/complete');
}

/* ── third-party notices: headings, tables, paragraphs and links ── */
function markdown(md) {
  const inline = t => esc(t).replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, '<a href="$2" target="_blank">$1</a>').replace(/(^|[\s（(])(https?:\/\/[^\s<|）)&]+)/g, '$1<a href="$2" target="_blank">$2</a>');
  const cells = r => r.trim().replace(/^\||\|$/g, '').split('|').map(c => inline(c.trim())), out = [], lines = md.split('\n');
  for (let i = 0; i < lines.length; i++) {
    const h = /^(##?)\s+(.*)/.exec(lines[i]);
    if (h) out.push(`<h${h[1].length}>${inline(h[2])}</h${h[1].length}>`);
    else if (lines[i].startsWith('|')) {
      const rows = [];
      while (i < lines.length && lines[i].startsWith('|')) rows.push(lines[i++]);
      i--;
      out.push(`<table><tr>${cells(rows[0]).map(c => `<th>${c}</th>`).join('')}</tr>${rows.slice(2).map(r => `<tr>${cells(r).map(c => `<td>${c}</td>`).join('')}</tr>`).join('')}</table>`);
    } else if (lines[i].trim()) out.push(`<p>${inline(lines[i])}</p>`);
  }
  return out.join('');
}

/* ── what the buttons do ── */
const DO = {
  settings: () => show('settings'), meeting: () => show('meeting'), menu, export: exporting, play: togglePlay,
  yes: () => { const f = yes; undialog(); f?.(); }, no: undialog, toast: () => { const f = onToast; hideToast(); f?.(); },
  calNames: async () => { if (await useCalendar('on')) toast(tx('calOn')); },
  calAsk: calAllow, calSettings: () => native()?.open_calendar_settings?.(),
  async copy() {
    const id = S.cur;
    let ok;
    await exportReady();
    if (native()?.copy_meeting) ok = (await native().copy_meeting(id, S.exp.translation, S.exp.details, S.exp.brief)).ok;
    else ok = await fetch(exportURL(id, 'txt')).then(r => r.text()).then(t => navigator.clipboard.writeText(t)).then(() => true, () => false);
    toast(tx(ok ? 'tCopy' : 'tFail'));
  },
  async save() {
    const id = S.cur;
    await exportReady();
    if (!native()?.save_meeting) return void (location.href = exportURL(id, S.format));
    const r = await native().save_meeting(id, S.exp.translation, S.exp.details, S.exp.brief);
    if (r.ok) toast(tx('tSave')); else if (!r.cancelled) toast(said(r.error));
  },
  async retr() { shut(); if (S.backend === 'cloud' && !S.hasKey) return needKey(); await post(`/meetings/${S.cur}/retranscribe`, {backend: S.backend, language: S.lang}); },
  stopRe: () => call('DELETE', `/meetings/${S.cur}/retranscribe`),
  copyKept: b => { const k = S.kept.find(k => 'kept' + k.n === b.closest('.barn').dataset.b); navigator.clipboard.writeText(k.text).then(() => toast(tx('tCopy')), () => toast(tx('tFail'))); },
  del: () => askDelete([S.m.id]), delPicked: () => askDelete([...S.picked]), unpick,
  drop: async () => { const id = S.bars.fresh; delete S.bars.fresh; drawBars(); if (await call('DELETE', '/meetings/' + id)) toast(tx('tBin')); },
  guide: () => { way = S.backend; guide(1); }, obNext: guideNext, obPrev: () => guide(guideAt - 1),
  logs: () => native()?.reveal_logs?.(), sysSettings: () => native()?.open_system_audio_settings?.(), micSettings: () => native()?.open_microphone_settings?.(),
  notices: async () => { const md = await fetch('/notices').then(r => r.text()); dialog(`<h2>${tx('hNotices')}</h2><div id="notices">${markdown(md)}</div><div class="act"><button class="btn p" data-a="no">${tx('close')}</button></div>`, 'wide', tx('hNotices')); },
  tuck: () => native()?.tuck_away?.(),
  update: () => window.open(S.bars.update.url, '_blank'),
  askSys: async () => { $('#obsay').textContent = tx('pAsk'); await native()?.request_system_audio_permission?.(); },
  askMic: async () => { $('#obsay').textContent = tx('pAsk'); const r = await native()?.start_mic_test?.(); if (r?.ok) { testing = true; const e = $('#meter'); if (e) e.hidden = false; setTimeout(permissions, 800); } },
};
/* Correcting a word: offer to do it by itself from now on. */
function learnFrom(was, now) {
  const word = c => /[\p{L}\p{N}]/u.test(c) && !/[\u3040-\u30ff\u3400-\u9fff]/.test(c);
  let a = 0, b = 0;
  while (a < was.length && a < now.length && was[a] === now[a]) a++;
  while (b < was.length - a && b < now.length - a && was.at(-1 - b) === now.at(-1 - b)) b++;
  while (a > 0 && word(was[a - 1])) a--;                                  // whole words in Latin script
  while (b > 0 && word(was[was.length - b])) b--;
  const from = was.slice(a, was.length - b).trim(), to = now.slice(a, now.length - b).trim();
  if (from.length < 2 || !to || from.length > 24 || to.length > 24 || /[，。,.!?！？\n=]/.test(from + to) || from.toLowerCase() === to.toLowerCase() && from === to) return;
  toast(tx('tLearn', from, to), tx('learn'), async () => { if (!S.vocab) S.vocab = (await get('/vocab'))?.text || ''; if (await addWords([`${from}=>${to}`])) toast(tx('tLearned')); });
}

/* ── correcting a line or the title ── */
/* Saved while it is typed, a moment after the last key, so that ending the app
   loses nothing. Leaving the field is what settles it: only then is the user
   told if it could not be saved, and the lines are only then drawn anew. */
const typing = () => { const e = document.activeElement; return e?.dataset?.e || e?.id === 'title' ? e : null; };
const editing = () => { const e = typing(); return e?.id === 'title' ? null : e; };     // in a line
let stale = false;                                        // the lines were to be drawn meanwhile
let typedT, saving = Promise.resolve();                   // one after the other: each says what the line was before it
function saveLine(e, now) {
  const m = S.m, i = +e.closest('.l').dataset.l, field = e.dataset.e, l = m.lines[i];
  return saving = saving.then(async () => {
    if (!now || now === l[field]) return true;
    const d = await call('PATCH', `/meetings/${m.id}/lines/${i}`, {[field]: now, was: {text: l.text, tr: l.tr, start: l.start}}, true);
    if (d?.ok) l[field] = now;
    return !!d?.ok;
  });
}
async function leaveLine(e) {
  const typed = e.textContent.trim(), now = typed || e.first, was = e.first, field = e.dataset.e, l = S.m.lines[+e.closest('.l').dataset.l];
  if (!typed) e.textContent = e.first;                    // a line can't be emptied
  const ok = await saveLine(e, now);
  if (!ok) { keepText(now); e.textContent = l[field]; }
  if (stale || !ok) renew().then(() => { if (stale && !editing()) { stale = false; drawLines(); } });
  if (ok && now !== was && S.kept.some(k => k.text === now)) { S.kept = S.kept.filter(k => k.text !== now); drawBars(); }
  if (ok && now !== was && field === 'text') learnFrom(was, now);
}
function saveTitle(t) {
  const m = S.m, name = t.value.trim(), title = name === shown.name ? shown.title : name;
  return saving = saving.then(async () => {
    if (title === m.title) return true;
    const d = await call('PATCH', '/meetings/' + m.id, {title}, true);
    if (d?.ok) { m.title = d.meeting.title; if (S.m?.id === m.id) S.m.title = m.title; }
    return !!d?.ok;
  });
}
async function leaveTitle(t) {
  const typed = t.value.trim();
  if ((typed !== shown.name || retitled) && !await saveTitle(t)) keepText(typed);
  drawHead();
}
let keptN = 0;
function keepText(text) { if (!S.kept.some(k => k.text === text)) S.kept.push({n: ++keptN, text}); drawBars(); }
function saveTyped() {
  clearTimeout(typedT);
  const e = typing();
  if (!e || !S.m) return;
  if (e.id === 'title') { const name = e.value.trim(); if (name && (name !== shown.name || retitled)) { retitled = true; saveTitle(e); } } else saveLine(e, e.textContent.trim());
}

document.addEventListener('click', e => {
  const t = e.target, b = t.closest('button'), d = b?.dataset || {};
  if (t.isConnected && !t.closest('#quick')) qshut();
  if (!t.closest('#menu,#exp') && !b?.matches('#more,#expb')) menusOff();
  if (d.c) return CONTEXT[d.c]($('#ctx').of);
  if (t.closest('a[href^=http]')) return;
  if (t.id === 'veil') return mustAnswer() ? undefined : undialog();
  if (b?.id === 'rec') return record();
  if (b?.id === 'second') return S.rec ? post('/stop') : $('#file').click();
  if (d.q) return quick(d.q);
  if (d.o) return choose(qopen, d.o);
  if (d.rm) { anim(b, [{opacity: 1, transform: 'none'}, {opacity: 0, transform: 'scale(.8)'}], {duration: 160, fill: 'both'}).finished.then(() => b.remove()); return dropWord(d.rm); }
  if (d.v) { shut(); const id = S.cur; return void post(`/meetings/${id}/versions/${d.v}/restore`).then(r => { if (r && S.cur === id) load(id); }); }
  if (d.a) return DO[d.a]?.(b);
  if (d.m && (e.metaKey || e.shiftKey)) return pick(d.m, e.shiftKey);
  if (d.m) { unpick(); S.anchor = d.m; const hit = S.hits?.find(h => h.meeting.id === d.m); return d.m === S.cur && !hit ? show('meeting') : open(d.m, hit?.lines[0]); }
  if (d.x) { S.exp[d.x] = !S.exp[d.x]; b.setAttribute('aria-checked', S.exp[d.x]); if (d.x === 'details') lookUp(); return; }
  if (d.pal) { look({palette: d.pal, lang: LANG}); return post('/look', {palette: d.pal}); }
  if (d.lang) { $$('#lang button').forEach(x => x.setAttribute('aria-pressed', x === b)); drawSeg(); return void setTimeout(() => post('/look', {lang: d.lang}), still.matches ? 0 : 260); }
  if (d.get) return post('/model/download', {model: d.get});
  if (d.way) { way = d.way; return guide(3); }
  if (d.hide === 'cal') return void useCalendar('off');
  if (d.hide) { delete S.bars[d.hide]; S.notes = S.notes.filter(k => k !== d.hide); S.kept = S.kept.filter(k => 'kept' + k.n !== d.hide); return drawBars(); }
  if (t.closest('[data-e]')) return;
  const l = t.closest('.l[data-l]');
  if (l && audio.src && S.m.lines[+l.dataset.l].start != null) { seek(S.m.lines[+l.dataset.l].start); if (audio.paused) togglePlay(); }
});
document.addEventListener('contextmenu', e => {
  const id = e.target.closest('.m')?.dataset.m;
  if (id || e.target.closest('#ctx')) e.preventDefault();
  if (id) context(e, id);
});
document.addEventListener('input', e => {
  if (e.target.id === 'q') search(e.target.value.trim());
  if (e.target.id === 'sk') seek(+e.target.value);
  clearTimeout(typedT);
  if (typing() && !e.isComposing) typedT = setTimeout(saveTyped, 250);
});
document.addEventListener('compositionend', () => { if (typing()) { clearTimeout(typedT); typedT = setTimeout(saveTyped, 250); } });
document.addEventListener('change', async e => {
  const t = e.target, k = t.dataset?.s;
  if (k) { const [name, save] = SELECTS[k], was = S[name]; S[name] = t.value; if (!await save(t.value)) { S[name] = was; t.value = was || 'off'; } }
  if (t.id === 'file' && t.files[0]) {
    if (S.backend === 'cloud' && !S.hasKey) { t.value = ''; return needKey(); }
    const f = new FormData();
    f.append('file', t.files[0]);
    f.append('language', S.lang);
    t.value = '';
    S.upload = null;
    const at = S.view, d = await call('POST', '/upload', f);
    if (d) (S.view === at ? open : load)(d.meeting);
  }
});
document.addEventListener('submit', async e => {
  e.preventDefault();
  if (e.target.id === 'kf') return saveKey();
  const i = $('#vi'), w = i.value;
  i.value = '';
  enter([w]);
});
async function enter(list) {
  const before = words().length;
  if (!await addWords(list) || words().length === before || !$('#tags')) return;
  $('#tags').innerHTML = tagsHTML();
  [...$('#tags').children].slice(before).forEach(e => anim(e, [{opacity: 0, transform: 'scale(.7)'}, {opacity: 1, transform: 'none'}], {duration: 380}));
  $('#tags').scrollTop = 1e9;
  $('#vi').focus();
}
/* A list copied from elsewhere: one word per line. The field itself would run them together. */
document.addEventListener('paste', e => {
  const list = e.target.id === 'vi' ? (e.clipboardData?.getData('text/plain') || '').split(/[\r\n]+/).filter(w => w.trim()) : [];
  if (list.length > 1) { e.preventDefault(); enter(list); }
});
document.addEventListener('focusin', e => { if (e.target.dataset?.e) e.target.first = e.target.textContent; });
document.addEventListener('focusout', e => {
  clearTimeout(typedT);
  if (!S.m) return;
  if (e.target.dataset?.e) leaveLine(e.target);
  if (e.target.id === 'title') leaveTitle(e.target);
});
/* There is no title bar: empty places move the window instead. A press only
   becomes a drag once it moves, so clicks and double-clicks still arrive. */
const TOP = 52;
const empty = e => !e.target.closest('button,input,select,a,label,textarea,[contenteditable],.dlg,.pop,.qp,.toast')
  && (e.clientY < TOP || !e.target.closest('.list,.body,.pbody,.play,.bars,.qn,.veil'));
let press = null;
document.addEventListener('mousedown', e => { press = e.button === 0 && empty(e) ? [e.screenX, e.screenY] : null; });
document.addEventListener('mousemove', e => {
  if (!press || Math.hypot(e.screenX - press[0], e.screenY - press[1]) < 3) return;
  press = null;
  native()?.drag_window?.();      // checks that the button is still down
});
document.addEventListener('mouseup', () => { press = null; });
document.addEventListener('dblclick', e => { if (e.clientY < TOP && empty(e)) native()?.title_double_click?.(); });
document.addEventListener('keydown', e => {
  // Keys that choose among characters belong to the input method. WebKit sends
  // the Enter that ends a composition when it is already over, but as 229.
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === 'Meta') saveTyped();                      // ⌘Q may be next
  const t = e.target, dialogOpen = !$('#veil').classList.contains('off');
  if (e.key === 'Escape') { if (dialogOpen) { if (!mustAnswer()) undialog(); } else if (t.id === 'q' && S.q) { t.value = ''; search(''); } else if ($('#ctx').classList.contains('off') && S.picked.size) unpick(); else { shut(); t.blur?.(); } return; }
  if (['Backspace', 'Delete'].includes(e.key) && S.picked.size && !dialogOpen && !t.isContentEditable && t.tagName !== 'INPUT') { e.preventDefault(); return askDelete([...S.picked]); }
  if (e.key === 'Enter' && (t.dataset?.e || t.id === 'title')) { e.preventDefault(); return t.blur(); }
  if (e.key === 'Tab' && dialogOpen) {        // focus stays in the dialog
    const all = [...$('#dlg').querySelectorAll('button,input,select,a')], i = all.indexOf(document.activeElement), next = all[(i + (e.shiftKey ? -1 : 1) + all.length) % all.length];
    e.preventDefault();
    return next?.focus();
  }
  // Space = start / pause / resume, unless typing or on a control.
  if (e.code === 'Space' && !e.metaKey && !e.ctrlKey && !e.altKey && !t.isContentEditable && !/^(INPUT|SELECT|BUTTON|A)$/.test(t.tagName)) { e.preventDefault(); onMenu('record'); }
});
/* Menu bar (app.py). */
window.onMenu = what => {
  if (!$('#veil').classList.contains('off')) return;
  if (what === 'settings') show('settings');
  else if (what === 'record') record();
  else if (what === 'new') { if (!S.rec) record(); }
  else if (what === 'upload') { if (!S.rec) $('#file').click(); }
  else if (what === 'save') { if (S.m?.lines.length && !working(S.m) && !isLive(S.cur)) DO.save(); }
};

/* ── events from the server ── */
const voice = Aurora.voice();
let first = true;
const ON = {
  async init(d) {
    Object.assign(S, {hasKey: !!d.has_key, lang: d.language === 'zh-en' ? 'auto' : d.language, backend: d.backend, tr: d.translate, cloudModel: d.cloud_model, zhModel: d.zh_model,
      format: d.export_format, show: d.strip.mode, keep: d.audio_retention, calendar: d.calendar, models: d.models || {}, download: d.download, usage: d.translate_usage, version: d.version || '', re: d.retranscribe, palette: d.look.palette, notes: d.notices || []});
    if (d.update) S.bars.update = d.update;
    if (d.recording) recState(d, d.meeting); else if (S.rec) S.rec = null;
    Aurora.palette(d.look.palette);
    LANG = d.look.lang;
    const [all, voc] = await Promise.all([get('/meetings'), get('/vocab')]);
    S.list = all?.meetings || [];
    S.vocab = voc?.text || '';
    words_();
    drawBars();
    drawList();
    if (first || !find(S.cur)) load(S.rec?.id || S.list[0]?.id || null); else if (S.m?.id === S.cur) renew(); else load(S.cur);
    if (first && d.translocated) dialog(`<h2>${tx('loc')}</h2><p>${tx('locP')}</p><ol>${tx('locS').map(x => `<li>${x}</li>`).join('')}</ol>`, 'must ob', tx('loc'));
    else if (first && d.onboarding_completed === false) guide(1);
    if (d.draft) post('/draft/discard', {}, true);      // old "restore?" question: it is in the list now
    first = false;
  },
  state: d => recState(d),
  meeting(m) {
    const was = find(m.id)?.state;
    if (m.state === 'recording' && S.rec && !S.rec.id) S.rec.id = m.id;
    putSummary(m);
    if (!S.calendar) drawBars();
    if (S.cur !== m.id || S.m?.id !== m.id) return;
    const lines = S.m.lines, person = S.m.in_person, name = S.m.title;
    S.m = {...m, lines};
    drawHead();
    if (document.activeElement !== $('#title') && name !== m.title) anim($('#title'), [{opacity: 0, transform: 'translateY(6px)'}, {opacity: 1, transform: 'none'}], {duration: 420});
    if (person !== m.in_person) $('#script').classList.toggle('nolabel', m.in_person !== false);
    if (was !== m.state && !working(m) && !isLive(m.id)) { $$('.l.wait').forEach(e => e.remove()); if (!lines.length) drawLines(); }
    drawPlayer();
    drawDoing();
  },
  meeting_deleted({id}) {
    const i = S.list.findIndex(m => m.id === id);
    if (i < 0) return;
    const e = $(`.m[data-m="${id}"]`), go = () => {
      S.list = S.list.filter(m => m.id !== id);
      if (S.hits) S.hits = S.hits.filter(h => h.meeting.id !== id);
      going.delete(id);
      const near = S.list.slice(i).concat(S.list.slice(0, i).reverse()).find(m => !going.has(m.id));
      if (S.cur === id) load(near?.id || null);
      drawList();
    };
    e ? anim(e, [{opacity: 1, transform: 'none'}, {opacity: 0, transform: 'translateX(-26px)'}], {duration: 220, fill: 'both'}).finished.then(go) : go();
  },
  transcript: addLine,
  level: voice.hear,
  mic_test_level: v => { const e = $('#meter i'); if (e) e.style.transform = `scaleX(${v})`; },
  look,
  strip: d => { S.show = d.mode; const e = $('[data-s=sShow]'); if (e) e.value = d.mode; },
  calendar: v => { S.calendar = v; const e = $('[data-s=sCal]'); if (e) e.value = v || 'off'; drawBars(); },
  translate: on => { S.tr = on; drawQuick(); },
  translate_usage: u => { S.usage = u; drawQuick(); },
  has_key: on => { S.hasKey = !!on; },
  sys_audio: d => { if (d.ok) delete S.bars.sys; else if (S.rec || S.starting) S.bars.sys = d.why || true; drawBars(); },
  notice: ({key, on}) => { S.notes = S.notes.filter(k => k !== key || on); if (on && !S.notes.includes(key)) S.notes.push(key); drawBars(); },
  queue: n => { if ((S.bars.queue > 2 ? S.bars.queue : 0) === (n > 2 ? n : 0)) return; S.bars.queue = n; drawBars(); },
  update: u => { S.bars.update = u; drawBars(); },
  upload_progress: p => { S.upload = p; if (S.m?.id === p.meeting) drawDoing(); },
  retranscribe(r) {
    const mine = r.meeting === S.cur, ended = S.re.active && !r.active;
    S.re = r;
    if (mine) drawDoing();
    if (!ended) return;
    if (r.state === 'done') { toast(tx('reDone')); if (mine) renew(); } else toast(tx('reFail'));
  },
  models: m => { S.models = m; if ($('#models')) $('#models').innerHTML = modelsHTML(); },
  download(d) {
    const was = S.download;
    S.download = d;
    if ($('#models')) $('#models').innerHTML = modelsHTML();
    if (was?.active && !d.active) toast(d.error ? tx('mFail') : tx('mReady', tx('models')[d.model]?.[0] || ''));
  },
};
const es = new EventSource('/events');
es.onmessage = ({data}) => { const msg = JSON.parse(data); ON[msg.type]?.(msg.type === 'init' ? msg : msg.data); };

/* ── background and wave ── */
const sky = Aurora.canvas(0), wave = Aurora.canvas(2);
$('#sky').append(sky.c);
$('#pwave').append(wave.c);
let before = 0, t = 20, glow = 0, tint = 0;
addEventListener('resize', () => { before = 0; drawPick(); drawSeg(); sky.draw({t, scale: .25, glow}); });
/* Playing back, the wave follows the text: who has the line being played. */
function playing(dt) {
  const at = audio.currentTime, l = S.m?.lines.findLast(x => x.start != null && x.start <= at), on = l && at < (l.end ?? l.start + 6);
  if (on) { const b = Math.abs(Math.sin(at * 5.1 + Math.sin(at * 1.7))) ** .7 * (.6 + .4 * Math.sin(at * 1.1)); voice.hear({bands: [.35 + .6 * b, .25 + .6 * b * Math.abs(Math.sin(at * 7.7)), .15 + .55 * b * Math.abs(Math.sin(at * 12.3))], who: l.source}); }
}
/* The background drifts slowly, so a few frames a second are enough; behind
   other windows nothing is drawn at all. */
function tick(ms) {
  requestAnimationFrame(tick);
  if (document.hidden) return;
  const live = !!S.m && isLive(S.m.id) && S.view === 'meeting', plays = !audio.paused, busy = !!S.m && working(S.m), front = document.hasFocus();
  if (!front && !plays && ms - tint > 1500) return;
  const waving = (live && !S.rec.paused || plays) || voice.level > .07;
  if (ms - before < (waving ? 32 : busy ? 48 : 82)) return;
  const dt = Math.min(.1, (ms - before) / 1000);
  before = ms;
  if (!still.matches) t += dt * (busy ? 2.4 : 1);
  if (plays) playing(dt);
  voice.step(dt);
  Aurora.mix(dt);
  glow += ((busy ? .8 : waving ? voice.level : 0) - glow) * Math.min(1, dt * 2.5);
  sky.draw({t, scale: .25, glow});
  if (waving) wave.draw({t, scale: .6, bands: voice.bands, who: voice.who});
}
new MutationObserver(() => { tint = performance.now(); }).observe(document.documentElement, {attributes: true, attributeFilter: ['style']});
requestAnimationFrame(tick);
}
