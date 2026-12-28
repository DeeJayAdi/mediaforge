'use strict';
const CHUNK = 8 * 1024 * 1024;   // mieści się w limicie 100 MB na żądanie, jaki ma Cloudflare
const $ = (id) => document.getElementById(id);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const cards = new Map();
const sending = new Set();       // pliki przesyłane z tej karty przeglądarki
let config, offset = 0, timer;

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((c) => c != null));
  return node;
}

async function api(path, options = {}) {
  const res = await fetch(path, options);
  const body = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) {
    const detail = typeof body?.detail === 'string' ? body.detail : `Serwer odpowiedział błędem ${res.status}.`;
    throw Object.assign(new Error(detail), { status: res.status, body });
  }
  return body;
}
const post = (path, data) => api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });

function notice(text) { $('notice').textContent = text || ''; $('notice').hidden = !text; }

function size(n) {
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  while (n >= 1000 && i < 4) { n /= 1024; i++; }
  return `${n.toLocaleString('pl', { maximumFractionDigits: n < 10 && i ? 1 : 0 })} ${units[i]}`;
}
function length(s) {
  if (!s) return null;
  s = Math.round(s);
  const p = (n) => String(n).padStart(2, '0');
  return s >= 3600 ? `${Math.floor(s / 3600)}:${p(Math.floor(s / 60) % 60)}:${p(s % 60)}` : `${Math.floor(s / 60)}:${p(s % 60)}`;
}
function life(expires) {
  const left = expires - (Date.now() / 1000 + offset);
  const days = left / 86400, total = Math.min(Math.ceil(config.retention_days), 14);
  const text = left <= 0 ? 'zaraz zniknie'
    : days >= 1.5 ? `zniknie za ${Math.round(days)} dni`
    : days >= 1 ? 'zniknie jutro'
    : left >= 3600 ? `zniknie za ${Math.floor(left / 3600)} godz.` : `zniknie za ${Math.ceil(left / 60)} min`;
  const lit = Math.ceil(days / config.retention_days * total);
  const bar = el('span', { className: 'days', ariaHidden: 'true' });
  for (let i = 0; i < total; i++) bar.append(el('i', { className: i < lit ? 'on' : '' }));
  return el('span', { className: `life${days < 1 ? ' last' : ''}`, title: new Date((expires - offset) * 1000).toLocaleString('pl') }, bar, text);
}
function setBar(bar, value) {
  bar.classList.toggle('unknown', value == null);
  bar.firstChild.style.width = value == null ? '' : `${value * 100}%`;
}
const newBar = () => el('div', { className: 'bar' }, el('i'));

/* --- przesyłanie --- */
async function upload(file) {
  const key = `mediaforge:${file.name}:${file.size}:${file.lastModified}`;
  let id = null, received = 0;
  try { id = localStorage.getItem(key); } catch {}
  if (id && sending.has(id)) return;
  if (id) {
    try {
      const s = await api(`/api/uploads/${id}`);
      if (s.status === 'uploading') received = s.received; else id = null;
    } catch { id = null; }
  }
  if (!id) id = (await post('/api/uploads', { name: file.name, size: file.size })).id;
  try { localStorage.setItem(key, id); } catch {}
  sending.add(id);
  refresh();
  let failures = 0;
  try {
    while (received < file.size) {
      try {
        const r = await api(`/api/uploads/${id}?offset=${received}`, { method: 'PATCH', body: file.slice(received, received + CHUNK) });
        received = r.received;
        failures = 0;
      } catch (e) {
        if (e.status === 409) {
          if (e.body.status !== 'uploading') break;
          received = e.body.received;
        } else if (e.status === 404) break;             // usunięty w trakcie
        else if (e.status && e.status < 500) throw e;
        else if (++failures > 60) throw new Error(`Serwer nie odpowiada. Wybierz „${file.name}” ponownie, a przesyłanie ruszy od miejsca przerwania.`);
        else await sleep(Math.min(1000 * failures, 10000));   // restart serwera: czekamy i wznawiamy
      }
    }
    try { localStorage.removeItem(key); } catch {}
  } finally { sending.delete(id); }
}
let queue = Promise.resolve();
function add(files) {
  notice('');
  for (const f of files) {
    queue = queue.then(() => f.size ? upload(f) : Promise.reject(new Error('Plik jest pusty.')))
      .catch((e) => notice(`${f.name}: ${e.message}`)).then(refresh);
  }
}

/* --- lista --- */
function select(label, options, value) {
  const s = el('select');
  for (const [v, text] of options) s.append(el('option', { value: v, textContent: text }));
  if (value != null) s.value = value;
  return [el('label', {}, label, s), s];
}
async function act(fn, button) {
  if (button) button.disabled = true;
  notice('');
  try { await fn(); } catch (e) { notice(e.message); }
  if (button) button.disabled = false;
  refresh();
}

function convertRow(f) {
  const row = el('div', { className: 'convert' });
  const label = (kind) => config.formats.filter((x) => x.kind === kind && f.formats.includes(x.id));
  const [fl, format] = select('Format', []);
  for (const [kind, title] of [['video', 'Wideo'], ['audio', 'Tylko dźwięk']]) {
    const group = el('optgroup', { label: title });
    for (const x of label(kind)) group.append(el('option', { value: x.id, textContent: x.label }));
    if (group.children.length) format.append(group);
  }
  const [ql, quality] = select('Jakość', Object.entries(config.qualities), 'medium');
  const side = f.info.video ? Math.min(f.info.width, f.info.height) : 0;
  const [rl, resolution] = select('Rozdzielczość',
    config.resolutions.filter((r) => r < side).map((r) => [r, r ? `${r}p` : 'Bez zmian']));
  const button = el('button', { className: 'primary', textContent: 'Konwertuj' });
  const sync = () => {
    const x = config.formats.find((y) => y.id === format.value);
    rl.hidden = x?.kind !== 'video';
    ql.hidden = ['flac', 'wav'].includes(x?.id);
  };
  format.onchange = sync;
  sync();
  button.onclick = () => act(() => post(`/api/files/${f.id}/jobs`, {
    format: format.value, quality: quality.value, resolution: rl.hidden ? 0 : Number(resolution.value),
  }), button);
  row.append(fl, ql, rl, button);
  return row;
}

function describe(f) {
  const i = f.info;
  return [i && (i.video ? 'Wideo' : 'Audio'), i?.video && `${i.width}×${i.height}`, i && length(i.duration), size(f.size)]
    .filter(Boolean).join(' · ');
}

function jobRow(j) {
  const fmt = config.formats.find((x) => x.id === j.format);
  const title = [fmt.label, !['flac', 'wav'].includes(j.format) && config.qualities[j.quality].toLowerCase(), j.resolution && `${j.resolution}p`]
    .filter(Boolean).join(', ');
  const remove = el('button', { className: 'quiet', textContent: j.status === 'done' || j.status === 'failed' ? 'Usuń' : 'Anuluj' });
  remove.ariaLabel = `${remove.textContent} ${title}`;
  remove.onclick = () => act(() => api(`/api/jobs/${j.id}`, { method: 'DELETE' }), remove);
  const info = el('div', {}, el('b', { textContent: title }));
  const actions = el('div', { className: 'actions' });
  const row = el('div', { className: 'job' }, info, actions);
  if (j.status === 'done') {
    info.append(el('p', { className: 'meta', textContent: `${size(j.size)}${j.encoder !== 'cpu' ? ' · kodowane na GPU' : ''}` }), life(j.expires_at));
    actions.append(el('a', { className: 'button primary', href: `/api/jobs/${j.id}/download`, textContent: 'Pobierz' }));
  } else if (j.status === 'failed') {
    info.append(el('p', { className: 'error', textContent: `Nie udało się: ${j.error}` }));
  } else {
    row.status = el('p', { className: 'meta' });
    info.append(row.status);
    if (j.status === 'running') row.append(row.bar = newBar());
  }
  actions.append(remove);
  return row;
}

function draw(f) {
  let c = cards.get(f.id);
  if (!c) {
    c = { root: el('article', { className: 'file' }), head: el('div'), convert: el('div'), jobs: el('div'), rows: new Map() };
    const remove = el('button', { className: 'quiet', textContent: 'Usuń plik', ariaLabel: `Usuń plik ${f.name}` });
    remove.onclick = () => confirm(`Usunąć „${f.name}” i wszystkie jego konwersje?`) && act(() => api(`/api/files/${f.id}`, { method: 'DELETE' }), remove);
    c.root.append(el('div', { className: 'top' }, el('div', {}, el('h2', { textContent: f.name }), c.head), remove), c.convert, c.jobs);
    cards.set(f.id, c);
  }
  const minute = Math.floor(Date.now() / 60000);
  const headKey = [f.status, f.source_available, f.received, sending.has(f.id), minute].join();
  if (c.headKey !== headKey) {
    c.headKey = headKey;
    c.head.replaceChildren();
    if (f.status === 'uploading') {
      const done = f.received / f.size, bar = newBar();
      const text = f.received === f.size ? 'Sprawdzam plik…'
        : sending.has(f.id) ? `Przesyłanie: ${Math.floor(done * 100)}% z ${size(f.size)}`
        : `Przesyłanie przerwane na ${Math.floor(done * 100)}%. Wybierz ten sam plik ponownie, żeby dokończyć.`;
      setBar(bar, done);
      c.head.append(el('p', { className: 'meta', textContent: text }), bar);
    } else if (f.status === 'invalid') {
      c.head.append(el('p', { className: 'error', textContent: f.error }));
    } else {
      c.head.append(el('p', { className: 'meta', textContent: describe(f) }),
        f.source_available ? life(f.expires_at) : el('p', { className: 'meta', textContent: 'Oryginał już usunięty' }));
    }
  }
  if (f.source_available !== c.available) {
    c.available = f.source_available;
    c.convert.replaceChildren(...(f.source_available ? [convertRow(f)] : []));
  }
  const seen = new Set();
  f.jobs.forEach((j, index) => {
    seen.add(j.id);
    const key = [j.status, minute].join();
    let r = c.rows.get(j.id);
    if (r?.key !== key) {
      const row = jobRow(j);
      if (r) r.row.replaceWith(row);
      c.rows.set(j.id, r = { key, row });
    }
    if (r.row.status) {
      r.row.status.textContent = j.status === 'queued' ? 'Czeka w kolejce'
        : `Konwertuję${j.progress != null && f.info.duration ? `: ${Math.round(j.progress * 100)}%` : '…'}${j.attempts > 1 ? ` (próba ${j.attempts})` : ''}`;
      if (r.row.bar) setBar(r.row.bar, f.info.duration ? j.progress || 0 : null);
    }
    if (c.jobs.children[index] !== r.row) c.jobs.insertBefore(r.row, c.jobs.children[index] || null);
  });
  for (const [id, r] of c.rows) if (!seen.has(id)) { r.row.remove(); c.rows.delete(id); }
  return c.root;
}

let latest = 0;
async function refresh() {
  clearTimeout(timer);
  const mine = ++latest;
  let busy = false;
  try {
    if (!config) {
      config = await api('/api/config');
      $('limits').textContent = `Wideo lub audio, do ${size(config.max_upload)}. Pliki znikają same po ${config.retention_days.toLocaleString('pl')} dniach.`;
    }
    const s = await api('/api/state');
    if (mine !== latest) return;
    offset = s.now - Date.now() / 1000;
    $('server').textContent = `${s.gpu ? `Karta graficzna: ${s.gpu}` : s.gpu_checked ? 'Konwersja na procesorze' : 'Sprawdzam kartę graficzną…'} · wolne ${size(s.free)}`;
    const ids = new Set(s.files.map((f) => f.id));
    for (const [id, c] of cards) if (!ids.has(id)) { c.root.remove(); cards.delete(id); }
    s.files.forEach((f, i) => {
      const node = draw(f);
      if ($('list').children[i] !== node) $('list').insertBefore(node, $('list').children[i] || null);
    });
    busy = !s.gpu_checked || sending.size || s.files.some((f) => f.jobs.some((j) => j.status === 'queued' || j.status === 'running'));
  } catch {
    if (mine !== latest) return;
    $('server').textContent = 'Brak połączenia z serwerem, próbuję ponownie…';
    busy = true;
  }
  timer = setTimeout(refresh, busy ? 1000 : 5000);
}

$('picker').onchange = (e) => { add([...e.target.files]); e.target.value = ''; };
addEventListener('dragover', (e) => { e.preventDefault(); $('drop').classList.add('over'); });
addEventListener('dragleave', (e) => { if (!e.relatedTarget) $('drop').classList.remove('over'); });
addEventListener('drop', (e) => { e.preventDefault(); $('drop').classList.remove('over'); add([...e.dataTransfer.files]); });
addEventListener('beforeunload', (e) => { if (sending.size) e.preventDefault(); });
refresh();
