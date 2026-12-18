// Google Maps -> businesses with their own website, for scripts/np_workspace_leads.py.
// Use: open https://www.google.com/maps?hl=en in a browser, paste this file into the DevTools console, then run
//   npStart(npQueries())          // runs in the tab for hours; keep the tab open; re-run to resume
//   npStatus()                    // progress
//   window.__npStop = true        // stop after the current search
//   npExport()                    // downloads maps_leads.csv
// then: python3 scripts/np_workspace_leads.py --no-crt --domains ~/Downloads/maps_leads.csv -o leads.csv
// Results live in this tab's localStorage (google.com), so a closed tab or a reload loses nothing.
// ponytail: Maps' class names (Nv2PK, hfpxzc) change now and then; when a search finds 0, check them first.

const NP_CITIES = ['Kathmandu', 'Lalitpur', 'Bhaktapur', 'Pokhara', 'Biratnagar', 'Birgunj', 'Butwal', 'Bharatpur',
  'Dharan', 'Itahari', 'Hetauda', 'Nepalgunj', 'Dhangadhi', 'Janakpur', 'Bhairahawa'];
const NP_CATEGORIES = ['company', 'office', 'software company', 'IT company', 'bank', 'finance company',
  'insurance company', 'cooperative', 'school', 'college', 'university', 'hospital', 'clinic',
  'travel agency', 'trekking agency', 'consultancy', 'education consultancy', 'NGO', 'law firm',
  'chartered accountant', 'manufacturer', 'trading company', 'distributor', 'real estate company',
  'construction company', 'engineering consultancy', 'media company', 'advertising agency'];
const npQueries = () => NP_CITIES.flatMap(city => NP_CATEGORIES.map(cat => `${cat} in ${city}, Nepal`));

const npSleep = ms => new Promise(r => setTimeout(r, ms));
const npGet = k => JSON.parse(localStorage.getItem(k) || 'null');
const npSet = (k, v) => localStorage.setItem(k, JSON.stringify(v));
const npStatus = () => ({...npGet('npleads_status'), businesses: Object.keys(npGet('npleads') || {}).length});

function npKeep(store, name, website, phone, info, q) {
  let host;
  try { host = new URL(website).hostname.replace(/^www\./, ''); } catch { return 0; }
  if (store[host]) return 0;
  store[host] = [name, phone, info, q];
  return 1;
}

async function npSearch(q) {
  const before = document.querySelector('div[role=feed] a.hfpxzc')?.href;
  const box = document.querySelector('input[name=q]');
  box.focus(); box.value = q; box.dispatchEvent(new Event('input', {bubbles: true}));
  document.querySelector('button[aria-label=Search]').click();
  let feed;
  for (let i = 0; i < 30; i++) {
    await npSleep(500);
    feed = document.querySelector('div[role=feed]');
    const first = feed?.querySelector('a.hfpxzc')?.href;
    if (feed && first && first !== before) break;
  }
  if (!feed) {
    if (/unusual traffic|not a robot/i.test(document.body.innerText)) throw new Error('captcha');
    return 0;  // a search with no list (one exact match, or nothing)
  }
  let last = -1, same = 0;
  for (let i = 0; i < 40; i++) {
    feed.scrollBy(0, 20000); await npSleep(1300);
    if (/reached the end of the list/.test(feed.innerText)) break;
    const n = feed.querySelectorAll('a.hfpxzc').length;
    same = n === last ? same + 1 : 0; last = n;
    if (same >= 4) break;
  }
  const store = npGet('npleads') || {};
  const cards = [...feed.querySelectorAll('div.Nv2PK')];
  let added = 0;
  const lines = c => c.innerText.split('\n').map(s => s.trim()).filter(s => s && !/^(Website|Directions|\d\.\d.*)$/.test(s));
  const phone = t => (t.match(/(?:\+977[-\s]?)?\d{2,4}-\d{5,8}/) || [''])[0];
  // ponytail: only list cards that show a Website button; hotel lists show prices instead, and opening each place
  // loads a new page (ends this loop). Hotels need a per-place pass if they matter.
  for (const c of cards.filter(c => c.querySelector('a[data-value="Website"]'))) {
    const l = lines(c);
    added += npKeep(store, c.querySelector('a.hfpxzc')?.getAttribute('aria-label') || l[0],
      c.querySelector('a[data-value="Website"]').href, phone(c.innerText), l.slice(1, 3).join(' | '), q);
  }
  npSet('npleads', store);
  return added;
}

function npStart(queries) {
  window.__npStop = false;
  window.__npRun = (async () => {
    const done = npGet('npleads_done') || [];
    for (const q of queries) {
      if (done.includes(q)) continue;
      if (window.__npStop) break;
      let added;
      try { added = await npSearch(q); } catch (e) {
        npSet('npleads_status', {...npGet('npleads_status'), stopped: e.message, at: new Date().toISOString()});
        if (e.message === 'captcha') return;  // solve it by hand, then npStart again
        added = 'err ' + e.message;
      }
      done.push(q); npSet('npleads_done', done);
      npSet('npleads_status', {at: new Date().toISOString(), last: q, added, done: done.length, total: queries.length});
      await npSleep(1500 + Math.random() * 2500);
    }
    npSet('npleads_status', {...npGet('npleads_status'), finished: !window.__npStop});
  })();
  return 'started';
}

function npCsv() {
  const esc = v => `"${String(v ?? '').replace(/"/g, '""')}"`;
  const rows = Object.entries(npGet('npleads') || {}).map(([host, [name, phone, info, q]]) =>
    [host, name, phone, info, q.replace(/ in .*/, ''), 'google maps'].map(esc).join(','));
  return ['domain,name,phone,address,category,source', ...rows].join('\n');
}

function npExport() {
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([npCsv()], {type: 'text/csv'}));
  a.download = 'maps_leads.csv';
  a.click();
}
