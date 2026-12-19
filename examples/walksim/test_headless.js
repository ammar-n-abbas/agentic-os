// Run: node test_headless.js [gens] [pop]   (also runnable in a browser via test_browser.html)
const S = require('./sim.js');
const gens = +(process.argv[2]) || 150, pop = +(process.argv[3]) || 128, seed = +(process.argv[4]) || 1;
let maxV = 0, bad = 0; const r = S.rng(7);
for (let k = 0; k < 20; k++) {   // stability: random policies + bang-bang actions
  const w = new S.Walker(); const th = S.initParams(r);
  for (let i = 0; i < 600; i++) {
    const a = k % 2 ? [1, -1, -1, 1].map(x => x * (i % 20 < 10 ? 1 : -1)) : S.policyAct(th, w.obs()); w.step(a);
    if (!w.finite()) { bad++; break; } maxV = Math.max(maxV, w.maxSpeed());
  }
}
console.log(`stability: NaN episodes=${bad}, max body speed=${maxV.toFixed(1)} m/s`);
const tr = new S.Trainer({ seed, pop }); const t0 = Date.now();
for (let g = 0; g < gens; g++) {
  const h = tr.runGen();
  console.log(`gen ${String(h.gen).padStart(3)} best fit ${h.best.toFixed(2)} avg ${h.avg.toFixed(2)} bestDist ${h.dist.toFixed(2)} m  bestEverDist ${h.bestEverDist.toFixed(2)}`);
}
const e = S.evaluate(tr.best.th, 1);
console.log(`final best policy (seed ${seed}): dist=${e.dist.toFixed(2)} m, time=${e.time.toFixed(2)} s, steps=${e.steps}, end="${e.reason || "time limit"}", ${((Date.now() - t0) / 1000).toFixed(1)}s wall`);
if (bad || maxV > 100) { console.log('FAIL: unstable'); process.exit(1); }
