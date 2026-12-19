// Loads the REAL index.html + sim.js in jsdom and exercises the UI.
// Install (project-local, no /tmp):  mkdir -p walksim/.jsdom && (cd walksim/.jsdom && npm install jsdom) && node walksim/test_dom.js
const path = require('path'), fs = require('fs');
let JSDOM;
try { ({ JSDOM } = require('jsdom')); } catch (e1) {
  try { ({ JSDOM } = require(path.join(__dirname, '.jsdom', 'node_modules', 'jsdom'))); } catch (e2) {
    console.error('jsdom not found. Install it with:\n  mkdir -p walksim/.jsdom && (cd walksim/.jsdom && npm install jsdom)\nthen re-run: node walksim/test_dom.js'); process.exit(2);
  }
}
const dir = __dirname, errors = [];
let fails = 0; const ok = (c, m) => { console.log((c ? 'PASS ' : 'FAIL ') + m); if (!c) fails++; };
const sleep = ms => new Promise(r => setTimeout(r, ms));
const ctx = new Proxy({}, { get: (t, k) => k in t ? t[k] : () => ({}), set: (t, k, v) => (t[k] = v, true) });
const dom = new JSDOM(fs.readFileSync(path.join(dir, 'index.html'), 'utf8'), {
  runScripts: 'outside-only', pretendToBeVisual: true, url: 'http://localhost/',
});
const w = dom.window;
w.HTMLCanvasElement.prototype.getContext = () => ctx;
w.addEventListener('error', e => errors.push(e.message));
w.console.error = (...a) => errors.push(a.join(' '));
(async () => {
  const doc = w.document, $ = id => doc.getElementById(id);
  // jsdom doesn't fetch <script src>: inject sim.js from disk, then the inline scripts in order (as a browser would)
  const scripts = [...doc.querySelectorAll('script')];
  ok(scripts[0].getAttribute('src') === 'sim.js' && fs.existsSync(path.join(dir, 'sim.js')), 'script src=sim.js exists next to index.html');
  for (const s of scripts) { try { w.eval(s.src ? fs.readFileSync(path.join(dir, s.getAttribute('src')), 'utf8') : s.textContent); } catch (e) { errors.push('script: ' + e.stack); } }
  ok(errors.length === 0, 'page loads without errors ' + errors.join('|'));
  const gen = () => +/generation\s+(\d+)/.exec($('stats').textContent)[1];
  $('bStart').click(); ok($('bStart').textContent === 'Pause training', 'Start toggles label');
  await sleep(3000); const g1 = gen(); ok(g1 > 0, 'generation advances (gen ' + g1 + ')');
  $('bStart').click(); await sleep(300); const g2 = gen(); await sleep(1500);
  ok(gen() === g2 && $('bStart').textContent === 'Start training', 'Pause stops training');
  $('bSpeed').click(); ok(/fast/.test($('bSpeed').textContent), 'speed -> fast'); $('bSpeed').click(); ok(/realtime/.test($('bSpeed').textContent), 'speed -> realtime');
  $('bStart').click(); $('bWatch').click(); ok($('bStart').textContent === 'Start training', 'Watch best pauses training');
  await sleep(500); ok(/viewer\s+[\d.-]+ m/.test($('stats').textContent), 'viewer replays best walker');
  for (const [id, v, lab] of [['sPop', '64', 'vPop'], ['sSig', '0.2', 'vSig'], ['sStr', '1.2', 'vStr']]) {
    $(id).value = v; $(id).dispatchEvent(new w.Event('input')); ok($(lab).textContent === v, id + ' slider updates label');
  }
  ok(/walkers\/gen\s+64/.test($('stats').textContent), 'population slider reaches trainer');
  // Save: capture Blob JSON
  let blob; w.URL.createObjectURL = b => (blob = b, 'blob:x'); w.HTMLAnchorElement.prototype.click = function () {};
  $('bSave').click(); const saved = JSON.parse(await blob.text());
  ok(Array.isArray(saved.theta) && saved.theta.length > 0 && saved.gen >= g2, 'Save produces JSON with theta, gen=' + saved.gen);
  // Load via file input
  const load = async text => { const f = new w.File([text], 'a.json'); Object.defineProperty($('file'), 'files', { value: [f], configurable: true }); $('file').dispatchEvent(new w.Event('change')); await sleep(300); };
  await load(JSON.stringify(saved)); ok($('err').style.display === 'none' && gen() === saved.gen, 'Load restores saved policy (gen ' + gen() + ')');
  await load('not json{'); ok($('err').style.display === 'block' && /invalid JSON/.test($('err').textContent), 'garbage rejected: ' + $('err').textContent);
  await load(JSON.stringify({ theta: [1, 2, 3] })); ok(/Rejected policy/.test($('err').textContent), 'wrong-size rejected: ' + $('err').textContent);
  ok(errors.length === 0, 'no console errors / exceptions ' + errors.join('|'));
  console.log(fails ? fails + ' FAILED' : 'ALL PASSED'); process.exit(fails ? 1 : 0);
})();
