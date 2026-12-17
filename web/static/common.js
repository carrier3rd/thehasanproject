// Shared helpers. All DB/user text goes into the DOM through textContent, never innerHTML.
// The Twitch player refuses to load on a plain-http page, so a public http visit moves to https
// (the Cloudflare and Tailscale addresses both serve https; local addresses are left alone).
if (location.protocol === 'http:' && !location.port && !/^(localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|100\.|\[?::1)/.test(location.hostname))
  location.replace('https://' + location.host + location.pathname + location.search + location.hash);
const $ = (sel, root = document) => root.querySelector(sel);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === 'class') node.className = v;
    else if (k === 'text') node.textContent = v;
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children) if (c !== null && c !== undefined) node.append(c);
  return node;
}

function fmtTime(s) {
  s = Math.max(0, Math.floor(s));
  const p = n => String(n).padStart(2, '0');
  return `${p(Math.floor(s / 3600))}:${p(Math.floor(s / 60) % 60)}:${p(s % 60)}`;
}
function fmtDate(d) { return d && d.length === 8 ? `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6)}` : (d || ''); }
// "2026-11-27T04:08:52" -> "Nov 27, 4:08 AM" (the server's local time)
function fmtWhen(iso) {
  const d = iso ? new Date(iso) : null;
  return d && !isNaN(d) ? d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) : '—';
}
function watchUrl(id, t) { return `watch.html?v=${encodeURIComponent(id)}&t=${Math.floor(t || 0)}`; }

// "[[hit]] text" -> text nodes and <mark> elements
function snippetNodes(s) {
  const out = [];
  for (const part of String(s || '').split(/(\[\[.*?\]\])/s)) {
    if (part.startsWith('[[') && part.endsWith(']]')) out.push(el('mark', { text: part.slice(2, -2) }));
    else if (part) out.push(document.createTextNode(part));
  }
  return out;
}

// A mod-deleted chat message: hidden behind "deleted by mods · tap to show"; a click shows the text.
// `nodes` is what to show once opened (defaults to the message text). If the text was not published
// (only the placeholder came back), there is nothing to reveal.
const revealable = m => !!(m.deleted && m.kind !== 'mod_action' && m.text && !/^\[deleted by mods\]$/i.test(m.text.trim())
  && !(CONFIG && CONFIG.mode === 'admin'));
const REVEALED = new Set();   // ids opened this visit: the chat panes re-render often, opened stays opened
function deletedBody(m, nodes) {
  if (!revealable(m)) return el('span', { class: 'body', text: m.text || '[deleted by mods]' });
  const text = m.text;
  if (m.id !== undefined && REVEALED.has(m.id))
    return el('span', { class: 'body revealed' }, ...(nodes || [document.createTextNode(text)]));
  const b = el('button', { type: 'button', class: 'reveal', title: 'Show what the message said',
    text: 'deleted by mods · tap to show' });
  b.addEventListener('click', e => {
    e.stopPropagation();
    if (m.id !== undefined) REVEALED.add(m.id);
    b.replaceWith(el('span', { class: 'body revealed' }, ...(nodes || [document.createTextNode(text)])));
  });
  return b;
}

// Twitch deletes past broadcasts about 60 days after the stream; its embed then only says "Failed to determine
// content classification". Older Twitch streams start on the transcript-and-chat clock instead.
// upload_date is YYYYMMDD.
function twitchGone(embedType, uploadDate) {
  const d = String(uploadDate || '');
  if (embedType !== 'twitch' || d.length !== 8) return false;
  return (Date.now() - Date.UTC(+d.slice(0, 4), +d.slice(4, 6) - 1, +d.slice(6, 8))) / 864e5 > 61;
}

// labels for Claude's chat flags (pipeline/chatflags.py, reel.CHAT_CATEGORIES)
const FLAG_LABEL = { slur: 'slur', antisemitism: 'antisemitism', nazi_or_holocaust_comparison: 'Nazi comparison',
  racism_or_bigotry: 'racism / bigotry', dehumanizing: 'dehumanizing', violent_threat_or_glorification: 'violence',
  harassment_or_doxxing: 'harassment', sexual_harassment: 'sexual harassment' };

// destiny.gg-style chat scrolling. Chat follows new messages only while you are at the bottom. Scroll up and it
// holds still so you can read; a "More messages below" bar (with how many arrived) takes you back to live, and so
// does scrolling back down. `box` is the scrolling element; onResume re-renders it.
function chatScroll(box, onResume) {
  const bar = el('button', { type: 'button', class: 'morebelow', text: 'More messages below' });
  const s = { pinned: true, lastT: -Infinity, enabled: () => true };
  const atBottom = () => box.scrollHeight - box.scrollTop - box.clientHeight < 30;
  s.stick = () => { if (s.pinned) box.scrollTop = box.scrollHeight; };
  s.resume = () => { s.pinned = true; bar.remove(); onResume(); s.stick(); };
  s.unseen = n => { bar.textContent = n > 0 ? `More messages below (${n > 99 ? '99+' : n} new)` : 'More messages below'; };
  s.paused = () => !s.pinned && s.enabled();
  box.addEventListener('scroll', () => {
    if (!s.enabled()) return;
    if (atBottom()) { if (!s.pinned) s.resume(); }
    else if (s.pinned && box.scrollHeight > box.clientHeight) { s.pinned = false; s.unseen(0); box.append(bar); }
  }, { passive: true });
  bar.addEventListener('click', s.resume);
  return s;
}

// Tab bars (.tabs with buttons): tablist/tab roles, aria-selected kept in step with the 'on' class, Left/Right/Home/End
// move between tabs (APG tabs pattern). Pages keep their own click handlers; this only adds semantics and keys.
function accessibleTabs(nav, label) {
  if (!nav || nav.dataset.a11y) return;
  nav.dataset.a11y = '1';
  nav.setAttribute('role', 'tablist');
  if (label) nav.setAttribute('aria-label', label);
  const tabs = () => [...nav.querySelectorAll('button')];
  const sync = () => tabs().forEach(b => { const on = b.classList.contains('on');
    b.setAttribute('role', 'tab'); b.setAttribute('aria-selected', on ? 'true' : 'false'); b.tabIndex = on ? 0 : -1; });
  sync();
  new MutationObserver(sync).observe(nav, { subtree: true, attributes: true, attributeFilter: ['class'] });
  nav.addEventListener('keydown', e => {
    const t = tabs(), i = t.indexOf(document.activeElement);
    if (i < 0) return;
    const j = { ArrowRight: (i + 1) % t.length, ArrowLeft: (i - 1 + t.length) % t.length, Home: 0, End: t.length - 1 }[e.key];
    if (j === undefined) return;
    e.preventDefault(); e.stopPropagation();
    t[j].focus(); t[j].click();
  });
}

async function api(path, params = {}) {
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== '' && v !== null && v !== undefined) qs.set(k, v);
  const res = await fetch(path + (qs.toString() ? '?' + qs : ''));
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch (e) { /* not JSON */ }
    throw new Error(res.status === 429 ? 'Too many searches; wait a minute.' : detail);
  }
  return res.json();
}

let CONFIG = null;
async function loadConfig() {
  if (!CONFIG) CONFIG = await api('/api/config');
  return CONFIG;
}

async function chrome(active) {
  const cfg = await loadConfig();
  // the same header as the home page (thisweek.html) on every page: the brand with its prompt, the main links in
  // bold, the rest lighter (owner, Dec 17 2026: every page should look like the main page)
  const link = (href, text, tool) => el('a', { href, text, class: tool ? 'tool' : null,
    'aria-current': active === href ? 'page' : null });
  // every page but the search page itself gets a search box in the header; it opens the search page
  const box = ['index.html', 'home.html'].includes(active) ? null : el('form', { class: 'hsearch', action: 'index.html', role: 'search' },
    el('input', { type: 'search', name: 'q', placeholder: 'Search stream and chat…', 'aria-label': 'Search' }),
    el('input', { type: 'hidden', name: 'tab', value: 'transcripts' }));
  const main = document.querySelector('main');
  if (main && !main.id) main.id = 'main';
  const brand = el('a', { href: '/', class: 'brand', 'aria-label': 'thehasanproject home' }, 'thehasanproject',
    el('span', { class: 'prompt', 'aria-hidden': 'true' }, '>', el('i', { text: '_' })));
  document.body.prepend(el('a', { class: 'skip', href: '#main', text: 'Skip to content' }), el('header', { role: 'banner', class: 'site' },
    el('div', { class: 'in' }, brand,
      // one row; on a phone it scrolls sideways instead of wrapping onto three lines
      el('nav', { class: 'mainnav main', 'aria-label': 'Main' },
        link('/', 'Latest'), link('spotlight.html', 'Topics'), link('factchecks.html', 'Fact-checks'),
        link('reel.html', 'Weekly', true), link('receipts.html', 'Receipts', true), link('chatvs.html', 'Chat vs Hasan', true),
        link('quiz.html', 'Quiz', true), link('index.html', 'Search', true), link('videos.html', 'All streams', true),
        link('about.html', 'About', true)), box,
      cfg.mode === 'admin' ? link('flags.html', 'Reports') : null,
      cfg.mode === 'admin' ? link('review.html', 'Review receipts') : null,
      cfg.mode === 'admin' ? el('span', { class: 'badge', text: 'ADMIN · private' }) : null)));
  // "● Live" in the menu while a live draft transcript is on (live.html; PC live_pc.py, 2026-12-04): while the stream
  // is on and updated in the last 45 min, or for 6 h after it ended (until the full transcript replaces it)
  api('/api/features/live').then(lv => {
    const age = Date.now() / 1000 - (lv.updated || 0);
    if (!(lv.ended ? age < 6 * 3600 : age < 45 * 60)) return;
    const nav = document.querySelector('.mainnav');
    if (nav && !nav.querySelector('.livelink')) nav.prepend(el('a', { href: 'live.html', class: 'livelink',
      text: lv.ended ? 'Last stream (draft)' : '● Live', 'aria-current': active === 'live.html' ? 'page' : null,
      style: 'color:var(--accent);font-weight:700' }));
  }).catch(() => {});
  const cur = document.querySelector('.mainnav [aria-current]');
  if (cur) requestAnimationFrame(() => cur.scrollIntoView({ block: 'nearest', inline: 'center' }));
  const fresh = el('div', { class: 'fresh' });
  document.body.append(el('footer', {}, 'Transcripts and speaker labels are machine-generated and may contain errors. ' +
    'The linked video is the authoritative record.', fresh));
  // what the site is current through, worked out live by /api/status (never blocks the page)
  api('/api/status').then(st => {
    if (!st.newest_stream) return;
    fresh.replaceChildren(`Newest stream: ${fmtDate(st.newest_stream.upload_date)} · published ${fmtWhen(st.published)} · `,
      el('a', { href: 'about.html#status', text: st.behind ? `${st.behind} section${st.behind === 1 ? '' : 's'} catching up` : 'everything is current' }));
  }).catch(() => {});
  return cfg;
}
