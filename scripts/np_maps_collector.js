// Google Maps -> businesses with their own website, for scripts/np_workspace_leads.py.
// Use: open https://www.google.com/maps?hl=en in a browser, paste this file into the DevTools console, then run
//   npStart(npQueries())                     // runs in the tab for hours; keep the tab open; re-run to resume
//   npStart(npMoreQueries())                 // round 2: Kathmandu neighbourhoods, more business types, more towns
//   npStart(npHotelQueries(), 'npleads_h')   // hotels/resorts, slower (opens each place); may run in a 2nd tab
//   npStatus() / npStatus('npleads_h')       // progress
//   window.__npStop = true                   // stop after the current search
//   npExport()                               // downloads maps_leads.csv (both keys)
// then: python3 scripts/np_workspace_leads.py --no-crt --domains ~/Downloads/maps_leads.csv -o leads.csv
// Results live in this tab's localStorage (google.com), so a closed tab or a reload loses nothing.
// Each search and each place loads in a hidden same-origin frame: the tab itself never navigates (which would end
// the loop), and nothing depends on Maps' search box, which stops answering scripted input after a few hundred.
// Schools and colleges are kept here; np_workspace_leads.py judges them on the site's own title (a study-abroad
// consultancy on .edu.np is a lead).
// ponytail: Maps' class names (Nv2PK, hfpxzc) change now and then; when every search finds 0, check them first.

const NP_CITIES = ['Kathmandu', 'Lalitpur', 'Bhaktapur', 'Pokhara', 'Biratnagar', 'Birgunj', 'Butwal', 'Bharatpur',
  'Dharan', 'Itahari', 'Hetauda', 'Nepalgunj', 'Dhangadhi', 'Janakpur', 'Bhairahawa'];
const NP_CATEGORIES = ['company', 'office', 'software company', 'IT company', 'bank', 'finance company',
  'insurance company', 'cooperative', 'hospital', 'clinic',
  'travel agency', 'trekking agency', 'consultancy', 'education consultancy', 'NGO', 'law firm',
  'chartered accountant', 'manufacturer', 'trading company', 'distributor', 'real estate company',
  'construction company', 'engineering consultancy', 'media company', 'advertising agency'];
const npQueries = () => NP_CITIES.flatMap(city => NP_CATEGORIES.map(cat => `${cat} in ${city}, Nepal`));
// Round 2. A Maps search lists ~120 places at most, so Kathmandu valley is searched by neighbourhood too.
const NP_AREAS = ['New Baneshwor', 'Putalisadak', 'Thamel', 'Lazimpat', 'Naxal', 'Koteshwor', 'Kalimati', 'Kupondole',
  'Pulchowk', 'Jawalakhel', 'Maharajgunj', 'Baluwatar', 'Chabahil', 'Kalanki', 'Tripureshwor', 'Sinamangal',
  'Bagbazar', 'Dillibazar', 'Sanepa', 'Jhamsikhel'];
const NP_AREA_CATEGORIES = ['company', 'office', 'software company', 'IT company', 'consultancy', 'trading company',
  'travel agency', 'trekking agency', 'manpower company', 'education consultancy', 'NGO'];
const NP_MORE_CATEGORIES = ['manpower company', 'recruitment agency', 'logistics company', 'courier service',
  'cargo company', 'hydropower company', 'pharmaceutical company', 'microfinance', 'remittance company',
  'digital marketing agency', 'web design company', 'event management company', 'printing press', 'garment factory',
  'export company', 'automobile showroom', 'electronics store', 'furniture store', 'security company',
  'architecture firm', 'interior design company', 'dental clinic', 'diagnostic center', 'training institute',
  'stock broker', 'internet service provider'];
const NP_MORE_CITIES = ['Damak', 'Birtamod', 'Banepa', 'Ghorahi', 'Tulsipur', 'Tansen', 'Rajbiraj', 'Mahendranagar'];
const npMoreQueries = () => [
  ...NP_AREAS.flatMap(a => NP_AREA_CATEGORIES.map(cat => `${cat} in ${a}, Kathmandu, Nepal`)),
  ...NP_CITIES.slice(0, 8).flatMap(city => NP_MORE_CATEGORIES.map(cat => `${cat} in ${city}, Nepal`)),
  ...NP_MORE_CITIES.flatMap(city => NP_CATEGORIES.map(cat => `${cat} in ${city}, Nepal`)),
];
const npHotelQueries = () => NP_CITIES.concat(['Chitwan', 'Sauraha', 'Nagarkot', 'Lumbini', 'Bandipur', 'Thamel'])
  .flatMap(city => ['hotel', 'resort'].map(cat => `${cat} in ${city}, Nepal`));
// A booking or listing site given as a business's website is not its own domain.
const NP_NOT_OWN = /(^|\.)(booking|agoda|tripadvisor|expedia|hotels|airbnb|makemytrip|trip|hostelworld|goibibo|bedsandhotels|facebook|instagram|business\.site|linktr|wa\.me|google)\./;

// Seconds between searches. 1.5-4 s ran ~230 searches before Google's "unusual traffic" page (18 Dec); go slower.
const NP_PAUSE_MS = 10000;
const NP_BLOCKED = /unusual traffic|not a robot/i;
const npSleep = ms => new Promise(r => setTimeout(r, ms));
const npGet = k => JSON.parse(localStorage.getItem(k) || 'null');
const npSet = (k, v) => localStorage.setItem(k, JSON.stringify(v));
const npStatus = (key = 'npleads') => ({...npGet(key + '_status'), businesses: Object.keys(npGet(key) || {}).length});

function npFrame() {
  const f = document.createElement('iframe');
  f.style.cssText = 'position:fixed;left:-3000px;top:0;width:1200px;height:900px';
  document.body.appendChild(f);
  return f;
}

function npKeep(store, name, website, phone, info, q) {
  let host;
  try { host = new URL(website).hostname.replace(/^www\./, ''); } catch { return 0; }
  if (store[host] || NP_NOT_OWN.test(host + '/')) return 0;
  store[host] = [name, phone, info, q];
  return 1;
}

// The place page loads its website after the HTML: ~1 s with a website, ~4 s without.
async function npPlaceSite(frame, name, href) {
  frame.src = href;
  for (let i = 0; i < 40; i++) {
    await npSleep(250);
    const d = frame.contentDocument, h1 = d?.querySelector('h1')?.innerText;
    if (NP_BLOCKED.test(d?.body?.innerText.slice(0, 600) || '')) throw new Error('captcha');
    if (h1 && h1.trim() === name.trim()) {
      const a = d.querySelector('a[data-item-id="authority"]');
      if (a) return {site: a.href, tel: d.querySelector('button[data-item-id^="phone"]')?.getAttribute('data-item-id')
        ?.replace('phone:tel:', '') || '', addr: d.querySelector('button[data-item-id="address"]')?.innerText.trim() || ''};
      if (i > 16) return null;
    }
  }
  return null;
}

async function npSearch(q, key, frame, placeFrame) {
  frame.src = '/maps/search/' + encodeURIComponent(q) + '?hl=en';
  let d, feed;
  for (let i = 0; i < 40; i++) {
    await npSleep(500);
    d = frame.contentDocument;
    if (NP_BLOCKED.test(d?.body?.innerText.slice(0, 600) || '')) throw new Error('captcha');
    feed = d?.querySelector('div[role=feed]');
    if (feed?.querySelector('a.hfpxzc')) break;
  }
  if (!feed?.querySelector('a.hfpxzc')) return 0;  // a search with no list (one exact match, or nothing)
  let last = -1, same = 0;
  for (let i = 0; i < 40; i++) {
    feed.scrollBy(0, 20000); await npSleep(1300);
    if (/reached the end of the list/.test(feed.innerText)) break;
    const n = feed.querySelectorAll('a.hfpxzc').length;
    same = n === last ? same + 1 : 0; last = n;
    if (same >= 4) break;
  }
  const store = npGet(key) || {};
  const cards = [...feed.querySelectorAll('div.Nv2PK')];
  let added = 0;
  const lines = c => c.innerText.split('\n').map(s => s.trim()).filter(s => s && !/^(Website|Directions|\d\.\d.*)$/.test(s));
  const phone = t => (t.match(/(?:\+977[-\s]?)?\d{2,4}-\d{5,8}/) || [''])[0];
  const withSite = cards.filter(c => c.querySelector('a[data-value="Website"]'));
  for (const c of withSite) {
    const l = lines(c);
    added += npKeep(store, c.querySelector('a.hfpxzc')?.getAttribute('aria-label') || l[0],
      c.querySelector('a[data-value="Website"]').href, phone(c.innerText), l.slice(1, 3).join(' | '), q);
  }
  if (!withSite.length && cards.length) {  // hotel-style lists show prices, not websites: open each place
    // Top 60 only, one place at a time, 3-6 s apart: three at once with 1-3 s pauses met the CAPTCHA within
    // ~80 places (21 Dec); one at a time with 0.8-2 s ran ~40 min before the 18 Dec block.
    for (const c of cards.slice(0, 60)) {
      if (window.__npStop) break;
      const a = c.querySelector('a.hfpxzc'), name = a?.getAttribute('aria-label');
      if (!name) continue;
      const r = await npPlaceSite(placeFrame, name, a.href);
      if (r) { added += npKeep(store, name, r.site, r.tel, r.addr, q); npSet(key, store); }
      await npSleep(3000 + Math.random() * 3000);
    }
  }
  npSet(key, store);
  return added;
}

function npStart(queries, key = 'npleads') {
  window.__npStop = false;
  window.__npRun = (async () => {
    const done = npGet(key + '_done') || [];
    for (const q of queries) {
      if (done.includes(q)) continue;
      if (window.__npStop) break;
      // Fresh frames per search: one frame reloaded for ~25 min froze the whole tab (18 Dec, 4 times).
      // ponytail: not yet run for a full session; if a tab still freezes, reopen it every ~20 min (progress is kept).
      const frame = npFrame(), placeFrame = npFrame();
      let added;
      try { added = await npSearch(q, key, frame, placeFrame); } catch (e) {
        npSet(key + '_status', {...npGet(key + '_status'), stopped: e.message, at: new Date().toISOString()});
        if (e.message === 'captcha') return;  // solve it by hand, then npStart again
        added = 'err ' + e.message;
      } finally { frame.remove(); placeFrame.remove(); }
      done.push(q); npSet(key + '_done', done);
      npSet(key + '_status', {at: new Date().toISOString(), last: q, added,
        done: done.filter(x => queries.includes(x)).length, total: queries.length});
      await npSleep(NP_PAUSE_MS + Math.random() * NP_PAUSE_MS);
    }
    npSet(key + '_status', {...npGet(key + '_status'), finished: !window.__npStop});
  })();
  return 'started';
}

function npCsv() {
  const esc = v => `"${String(v ?? '').replace(/"/g, '""')}"`;
  const all = {...(npGet('npleads_h') || {}), ...(npGet('npleads') || {})};
  const rows = Object.entries(all).filter(([host]) => !NP_NOT_OWN.test(host + '/')).map(([host, [name, phone, info, q]]) =>
    [host, name, phone, info, q.replace(/ in .*/, ''), 'google maps'].map(esc).join(','));
  return ['domain,name,phone,address,category,source', ...rows].join('\n');
}

function npExport() {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([npCsv()], {type: 'text/csv'}));
  a.download = 'maps_leads.csv';
  a.click();
}
