// Node check for MCP v1.5.0 LinkedIn extractor (_LINKEDIN_JS) against
// SYNTHETIC SDUI-shaped fixtures (probe 2026-12-13 anchors:
// componentkey / data-testid / role / aria-label; no real user data).
// Run: node tests/test_linkedin_harvest.mjs
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const py = readFileSync(new URL('../ambient-browser-mcp.py', import.meta.url), 'utf8');
function extract(name) {
  const m = py.match(new RegExp('^' + name + ' = """([\\s\\S]*?)"""', 'm'));
  if (!m) throw new Error('JS block not found: ' + name);
  return m[1].replace(/\\\\/g, '\\');
}
const LINKEDIN_JS = extract('_LINKEDIN_JS');

let pass = 0, fail = 0;
function check(name, cond) {
  if (cond) { pass++; console.log('PASS', name); }
  else { fail++; console.log('FAIL', name); }
}

// ---- minimal fake DOM ----
class FakeEl {
  constructor(tag, attrs = {}, children = [], text = '') {
    this.tagName = tag.toUpperCase();
    this._attrs = attrs;
    this.children = children;
    this._text = text;
    this.parentElement = null;
    for (const c of children) c.parentElement = this;
  }
  getAttribute(n) { return this._attrs[n] ?? null; }
  get href() { return this._attrs.href || ''; }
  get innerText() {
    if (this._text) return this._text;
    return this.children.map((c) => c.innerText).filter(Boolean).join('\n');
  }
  get textContent() { return this.innerText; }
  querySelector(sel) { const r = this.querySelectorAll(sel); return r[0] || null; }
  querySelectorAll(sel) {
    const parts = splitDescendant(sel);
    let roots = [this];
    for (const part of parts) {
      const out = [];
      for (const root of roots) {
        const walk = (el) => {
          for (const c of el.children) {
            if (matches(c, part)) out.push(c);
            walk(c);
          }
        };
        walk(root);
      }
      roots = out;
    }
    return roots;
  }
}
function splitDescendant(sel) {
  // split on spaces outside [] and quotes: 'main [role="listitem"]'
  const parts = []; let cur = '', depth = 0, quote = false;
  for (const ch of sel) {
    if (ch === '"') quote = !quote;
    if (!quote && ch === '[') depth++;
    if (!quote && ch === ']') depth--;
    if (ch === ' ' && depth === 0 && !quote && !cur.endsWith(',')) {
      if (cur) parts.push(cur);
      cur = '';
    } else cur += ch;
  }
  if (cur) parts.push(cur);
  return parts;
}
function matches(el, sel) {
  return sel.split(',').map((s) => s.trim()).some((part) => matchOne(el, part));
}
function matchOne(el, part) {
  const m = part.match(/^([a-z][a-z0-9]*)?((\[[^\]]+\])*)$/i);
  if (!m) return false;
  const tag = (m[1] || '').toLowerCase();
  if (tag && el.tagName.toLowerCase() !== tag) return false;
  const attrs = [...(m[2] || '').matchAll(/\[([^\]]+)\]/g)].map((x) => x[1]);
  return attrs.every((attr) => matchAttr(el, attr));
}
function matchAttr(el, attr) {
  let mm = attr.match(/^([a-z-]+)\*="([^"]*)"$/);
  if (mm) return (el.getAttribute(mm[1]) || '').includes(mm[2]);
  mm = attr.match(/^([a-z-]+)\^="([^"]*)"$/);
  if (mm) return (el.getAttribute(mm[1]) || '').startsWith(mm[2]);
  mm = attr.match(/^([a-z-]+)="([^"]*)"$/);
  if (mm) return (el.getAttribute(mm[1]) || '') === mm[2];
  return el.getAttribute(attr) !== null;
}
const el = (tag, attrs, children, text) => new FakeEl(tag, attrs, children, text);

function run(pathname, mainChildren) {
  const main = el('main', {}, mainChildren);
  const body = el('body', {}, [main]);
  const document = {
    body,
    querySelector: (s) => body.querySelector(s),
    querySelectorAll: (s) => body.querySelectorAll(s),
  };
  const sandbox = { document, location: { pathname, href: 'https://www.linkedin.com' + pathname }, console };
  return vm.runInNewContext(LINKEDIN_JS, sandbox);
}

// ---- feed card (synthetic) ----
function feedCard(name, slug, token, opts = {}) {
  return el('div', { role: 'listitem', componentkey: `update-card-focus${token}FeedType_MAIN_FEED_RELEVANCE` }, [
    el('h2', {}, [], 'Feed post'),
    el('a', { href: `https://www.linkedin.com/in/${slug}/` }, [], ''),
    el('a', { href: `https://www.linkedin.com/in/${slug}/`, 'aria-label': `View ${name}’s profile` }, [], name),
    el('span', {}, [], opts.headline || 'Data Analyst di PT Contoh'),
    el('span', {}, [], '2nd'),
    el('span', {}, [], opts.time || '4h •'),
    ...(opts.promoted ? [el('span', {}, [], 'Promoted')] : []),
    el('div', { 'data-testid': 'expandable-text-box' }, [], opts.text || 'Isi postingan sintetis untuk tes extractor.'),
    el('button', { 'aria-label': `Open control menu for post by ${name}` }, [], ''),
    el('button', {}, [], 'Comment'),
    el('button', {}, [], 'Repost'),
    ...(opts.truncated ? [el('button', {}, [], '… more')] : []),
  ]);
}
let r = run('/feed/', [
  feedCard('Sari Contoh', 'sari-contoh', 'tokAAA', { truncated: true }),
  feedCard('PT Contoh', 'pt-contoh', 'tokBBB', { promoted: true, time: '1d • Edited •' }),
]);
check('feed: 2 items', r.items.length === 2 && r.surface === 'feed');
check('feed: author+handle+headline', r.items[0].author_name === 'Sari Contoh'
  && r.items[0].author_handle === 'sari-contoh'
  && r.items[0].headline === 'Data Analyst di PT Contoh');
check('feed: no permalink, card_token key', r.items[0].url === ''
  && r.items[0].card_token === 'tokAAA' && r.items[0].kind === 'post');
check('feed: time + truncated', r.items[0].time === '4h •' && r.items[0].truncated_text === true);
check('feed: promoted flagged', r.items[1].promoted === true);

// ---- permalink + comment ----
const permaCard = feedCard('Sari Contoh', 'sari-contoh', 'tokCCC');
permaCard.children.push(el('div',
  { 'data-testid': 'ReactionFacepileCollection-urn:li:activity:7510000000000000001' }, [], ''));
const comment = el('div',
  { componentkey: 'replaceableComment_urn:li:comment:(activity:7510000000000000001,7510000000000000002)' }, [
    el('a', { href: 'https://www.linkedin.com/in/budi-contoh/' }, [], 'Budi Contoh'),
    el('span', {}, [], '2h'),
    el('div', { 'data-testid': 'expandable-text-box' }, [], 'Komentar sintetis.'),
    el('button', { 'aria-label': 'View more options for Budi Contoh’s comment.' }, [], ''),
    el('button', {}, [], 'Reply'),
  ]);
r = run('/feed/update/urn:li:activity:7510000000000000001/', [permaCard, comment]);
check('permalink: post + comment', r.items.length === 2
  && r.items[0].kind === 'post' && r.items[1].kind === 'comment');
check('permalink: post_id + canonical url', r.items[0].post_id === '7510000000000000001'
  && r.items[0].url === 'https://www.linkedin.com/feed/update/urn:li:activity:7510000000000000001/'
  && r.items[0].main === true);
check('permalink: comment ids + author', r.items[1].post_id === '7510000000000000002'
  && r.items[1].parent_post_id === '7510000000000000001'
  && r.items[1].author_name === 'Budi Contoh');

// ---- profile ----
const section = (h2, lines, extra = []) => el('section', {}, [
  el('h2', {}, [], h2), ...lines.map((l) => el('span', {}, [], l)), ...extra,
]);
r = run('/in/sari-contoh/', [
  section('Sari Contoh', ['Data Analyst', 'Jakarta, Indonesia'],
    [el('div', { componentkey: 'com.linkedin.sdui.profile.card.refXYZTopcard' }, [], '')]),
  section('About', ['Analis data sintetis.']),
  section('Experience', ['Data Analyst — PT Contoh']),
]);
check('profile: 1 item kind profile', r.items.length === 1 && r.items[0].kind === 'profile');
check('profile: name/headline/handle', r.items[0].author_name === 'Sari Contoh'
  && r.items[0].headline === 'Data Analyst' && r.items[0].author_handle === 'sari-contoh');
check('profile: about+experience in text', r.items[0].text.includes('Analis data sintetis.')
  && r.items[0].experience.includes('PT Contoh'));

// ---- search people ----
const searchItem = el('div', { role: 'listitem' }, [
  el('a', { href: 'https://www.linkedin.com/in/budi-contoh/' }, [
    el('span', {}, [], 'Budi Contoh'),
    el('span', {}, [], '3rd+'),
    el('span', {}, [], 'Software Engineer'),
    el('span', {}, [], 'Bandung, Indonesia'),
  ]),
  el('button', { 'aria-label': 'Invite Budi Contoh to connect' }, [], 'Connect'),
]);
r = run('/search/results/people/', [searchItem]);
check('search: 1 profile item', r.items.length === 1 && r.items[0].kind === 'profile'
  && r.items[0].surface === 'search');
check('search: headline+location', r.items[0].headline === 'Software Engineer'
  && r.items[0].location === 'Bandung, Indonesia');

// ---- jobs ----
const jobCard = el('div',
  { role: 'button', componentkey: 'job-card-component-ref-1234567890' }, [
    el('span', {}, [], 'Data Analyst'),
    el('span', {}, [], 'PT Contoh'),
    el('span', {}, [], 'Jakarta, Indonesia'),
    el('span', {}, [], '2 days ago'),
    el('button', { 'aria-label': 'Dismiss Data Analyst job' }, [], ''),
  ]);
r = run('/jobs/search-results', [jobCard, jobCard]); // duplicate element, same job id
check('jobs: 1 job item', r.items.length === 1 && r.items[0].kind === 'job');
check('jobs: id+url+company', r.items[0].job_id === '1234567890'
  && r.items[0].url === 'https://www.linkedin.com/jobs/view/1234567890/'
  && r.items[0].company === 'PT Contoh' && r.items[0].time === '2 days ago');

// ---- connections ----
const connRoot = el('div', {}, [
  el('div', { componentkey: 'ConnectionCardProfileImage_0-budi-contoh' }, [], ''),
  el('a', { href: 'https://www.linkedin.com/in/budi-contoh/' }, [], 'Budi Contoh'),
  el('span', {}, [], 'Software Engineer'),
  el('span', {}, [], 'Connected 3 months ago'),
  el('a', { href: 'https://www.linkedin.com/messaging/compose/' }, [], 'Message'),
]);
r = run('/mynetwork/invite-connect/connections/', [connRoot]);
check('connections: 1 item', r.items.length === 1 && r.items[0].kind === 'connection');
check('connections: slug+headline', r.items[0].author_handle === 'budi-contoh'
  && r.items[0].headline === 'Software Engineer');

console.log(`\n${pass} pass, ${fail} fail`);
process.exit(fail ? 1 : 0);
