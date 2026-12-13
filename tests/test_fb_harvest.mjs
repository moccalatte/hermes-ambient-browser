// Node check for MCP v1.3.2 FB harvest: _REPLIES_JS must collect FB
// feed containers even when most have NO /posts/ permalink, and
// _FB_GROUP_JS rows must merge onto them (same keys as harvest).
// Run: node test_fb_harvest.mjs
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const py = readFileSync(new URL('../ambient-browser-mcp.py', import.meta.url), 'utf8');
function extract(name) {
  const m = py.match(new RegExp('^' + name + ' = """([\\s\\S]*?)"""', 'm'));
  if (!m) throw new Error('JS block not found: ' + name);
  // Decode Python triple-quoted escapes the way Python does: \\ -> \
  return m[1].replace(/\\\\/g, '\\');
}
const REPLIES_JS = extract('_REPLIES_JS');
const FB_GROUP_JS = extract('_FB_GROUP_JS');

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
    this._text = text; // own innerText (leaf) or '' for containers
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
    const out = [];
    const walk = (el) => {
      for (const c of el.children) {
        if (matches(c, sel)) out.push(c);
        walk(c);
      }
    };
    walk(this);
    return out;
  }
}
function matches(el, sel) {
  // supports: 'article', 'a[href*="/posts/"]' etc (comma list),
  // '[aria-posinset]', 'div[data-testid="fbfeed_story"]', 'time', 'a[aria-label]'
  for (const part of sel.split(',').map((s) => s.trim())) {
    if (matchOne(el, part)) return true;
  }
  return false;
}
function matchOne(el, part) {
  const m = part.match(/^([a-z]*)?(\[(.+)\])?$/i);
  if (!m) return false;
  const tag = (m[1] || '').toLowerCase();
  if (tag && el.tagName.toLowerCase() !== tag) return false;
  if (!m[3]) return true;
  const attr = m[3];
  const contains = attr.match(/^([a-z-]+)\*="([^"]*)"$/);
  if (contains) {
    const v = el.getAttribute(contains[1]) || '';
    return v.includes(contains[2]);
  }
  const eq = attr.match(/^([a-z-]+)="([^"]*)"$/);
  if (eq) return (el.getAttribute(eq[1]) || '') === eq[2];
  const starts = attr.match(/^([a-z-]+)\^="([^"]*)"$/);
  if (starts) return (el.getAttribute(starts[1]) || '').startsWith(starts[2]);
  return el.getAttribute(attr) !== null;
}
const body = new FakeEl('body');
const doc = {
  querySelectorAll: (sel) => body.querySelectorAll(sel),
  documentElement: { scrollHeight: 5000 },
};
function link(href, label = '', text = '') {
  return new FakeEl('a', { href, 'aria-label': label }, [], text);
}
function mkContainer({ profileName, actionsBy, hideFrom, links, storyText }) {
  const kids = [];
  // live FB containers start with link-preview chrome whose first
  // lines are literally "Facebook" — the author must NOT come from
  // the first text line (v1.3.2c: profile_name instead).
  kids.push(link('https://www.facebook.com/', '', 'Facebook'));
  kids.push(link('https://www.facebook.com/', '', 'Facebook'));
  if (profileName) kids.push(new FakeEl('span', { 'data-ad-rendering-role': 'profile_name' }, [], profileName));
  if (actionsBy) kids.push(new FakeEl('button', { 'aria-label': actionsBy }, []));
  if (hideFrom) kids.push(new FakeEl('button', { 'aria-label': hideFrom }, []));
  for (const l of links) kids.push(link(l.href, l.label || '', l.text || ''));
  kids.push(new FakeEl('div', { 'data-ad-rendering-role': 'story_message' }, [], storyText));
  const c = new FakeEl('div', { 'aria-posinset': '1' }, kids);
  body.children.push(c);
  c.parentElement = body;
  return c;
}
// 1. group post WITH permalink
mkContainer({
  profileName: 'Jual Beli iPhone Jabodetabek',
  actionsBy: 'Tindakan untuk postingan oleh Nayla Azzahra ini',
  links: [{ href: '/groups/123/posts/456/', label: 'Kamis, 03 Desember 2026 pada 02.58', text: '02.58' }],
  storyText: 'Jual iPhone 13 mulus harga nego tipis sekali, garansi masih jalan',
});
// 2. group post WITHOUT permalink (only group link + user link)
mkContainer({
  profileName: 'Sharing Gils Blog II',
  hideFrom: 'Sembunyikan postingan dari Yulia Permatasari',
  links: [
    { href: '/groups/870001220313970/?__cft__=x', label: '', text: 'Sharing Gils Blog II' },
    { href: '/groups/870001220313970/user/100001493753695/', label: '', text: 'Yulia Permatasari' },
  ],
  storyText: 'Akun ChatGPT Plus murah meriah, garansi penuh satu bulan lamanya',
});
// 3. person post WITH permalink
mkContainer({
  profileName: 'Budi Santoso',
  links: [{ href: '/BudiSantoso/posts/123456789012345/', label: 'Rabu, 02 Desember 2026 pada 07.57', text: '07.57' }],
  storyText: 'Pagi yang cerah untuk ngoding hari ini di rumah saja',
});
// 5. no-message link card: NO story_message, NO profile_name, only
// link-preview chrome ("Facebook" repeated). Must be skipped (v1.3.2d).
const junk = new FakeEl('div', { 'aria-posinset': '5' }, [
  link('https://www.facebook.com/', '', 'Facebook'),
  link('https://www.facebook.com/', '', 'Facebook'),
  link('https://www.facebook.com/', '', 'Facebook'),
  link('https://www.facebook.com/', '', 'Facebook'),
  link('https://www.facebook.com/', '', 'Facebook'),
  new FakeEl('div', {}, [], 'Facebook Facebook Facebook Facebook'),
]);
body.children.push(junk);
junk.parentElement = body;
// 4. same story text as #1 but a DIFFERENT post link: a re-mounted /
// differently-rooted copy of the same post. Signature dedupe must
// drop it (3 items total, not 4).
mkContainer({
  profileName: 'Jual Beli iPhone Jabodetabek',
  actionsBy: 'Tindakan untuk postingan oleh Nayla Azzahra ini',
  links: [{ href: '/groups/123/posts/999/', label: 'Kamis, 03 Desember 2026 pada 02.58', text: '02.58' }],
  storyText: 'Jual iPhone 13 mulus harga nego tipis sekali, garansi masih jalan',
});

const sandbox = {
  document: doc,
  window: { location: { href: 'https://www.facebook.com/', hostname: 'www.facebook.com', pathname: '/' }, scrollTo: () => {} },
};
sandbox.window = sandbox.window;
vm.createContext(sandbox);
const res = vm.runInContext(REPLIES_JS, sandbox);
check('REPLIES_JS: 3 FB items harvested (sig-dedupe drops the re-mounted copy; junk chrome card skipped)',
  res.items.length === 3);
check('REPLIES_JS: item text is the story_message, not polluted container text',
  res.items.some((it) => it.text === 'Jual iPhone 13 mulus harga nego tipis sekali, garansi masih jalan'));
check('REPLIES_JS: author comes from profile_name, not the "Facebook" chrome first line',
  res.items.some((it) => it.author === 'Jual Beli iPhone Jabodetabek') &&
  res.items.some((it) => it.author === 'Budi Santoso') &&
  !res.items.some((it) => it.author === 'Facebook'));
check('REPLIES_JS: group post without permalink still collected (text key)',
  res.items.some((it) => (it.text || '').includes('ChatGPT Plus murah')));
check('REPLIES_JS: group post with permalink has url',
  res.items.some((it) => (it.url || '').includes('/groups/123/posts/456/')));

const fb = vm.runInContext(FB_GROUP_JS, sandbox);
check('FB_GROUP_JS: 4 rows (no dedupe there — harvest dedupes)', fb.rows.length === 4);
const g1 = fb.rows.find((r) => r.url.includes('/groups/123/posts/456/'));
check('FB_GROUP_JS: row 1 group + person',
  g1 && g1.group_name === 'Jual Beli iPhone Jabodetabek' && g1.group_slug === '123' && g1.author_name === 'Nayla Azzahra');
const g2 = fb.rows.find((r) => (r.text_key || '').includes('yulia permatasari'));
check('FB_GROUP_JS: row 2 (no permalink) group via Hide-label + slug',
  g2 && g2.group_name === 'Sharing Gils Blog II' && g2.group_slug === '870001220313970' && g2.author_name === 'Yulia Permatasari');
const g3 = fb.rows.find((r) => r.url.includes('/BudiSantoso/posts/'));
check('FB_GROUP_JS: row 3 person post has no group',
  g3 && g3.author_name === 'Budi Santoso' && !g3.group_name && !g3.group_slug);
// merge alignment: harvest item 2 (no url) must match FB row 2 by text key
const item2 = res.items.find((it) => (it.text || '').includes('ChatGPT Plus murah'));
const key2 = ((item2.author || '').trim().toLowerCase() + '|' + (item2.text || '').replace(/\s+/g, ' ').trim().toLowerCase().slice(0, 80));
const textPart = (s) => (s || '').split('|')[1];
check('merge: item 2 text-key matches FB row 2 text-key',
  !!g2 && textPart(key2) === textPart(g2.text_key));

console.log(`\n${pass} pass, ${fail} fail`);
process.exit(fail ? 1 : 0);
