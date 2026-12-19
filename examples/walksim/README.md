# WalkSim — a 2D biped learns to walk (no install)

> Built end to end by [Agentic OS](../../README.md) agents from three short messages. See [BUILD_STATS.md](BUILD_STATS.md) for the time, cost and agents it took, and the video.

Open `index.html` in a browser (needs `sim.js` next to it). No network, no build.

## How to use
1. Open `index.html` (double-click or drag into Chrome/Firefox/Edge). A biped appears; the canvas replays the best walker so far.
2. **Start training** – evolution strategy begins; generation, fitness and distance show in the stats box; the chart plots best (green), average (blue), best-ever (orange). Click again to **Pause**.
3. **Speed** – *realtime* keeps the animation smooth; *fast training* spends more time per frame on training.
4. **Watch best** – pauses training and restarts the replay of the best walker.
5. **Sliders** – Population (walkers per generation), Mutation sigma (exploration noise), Motor strength (changing it re-scores the best walker). Suggested: pop 128, sigma 0.1; ~150 generations (~25 s in fast mode) reached 14 m in the reference run.
6. **Save JSON / Load JSON** – download or restore the trained weights; invalid files are rejected with a red message. **Reset** starts from scratch. Progress also autosaves to localStorage.

- **sim.js** – own 2D physics (position-based rigid bodies: torso, 2 thighs, 2 shins; joints with angle limits
  hip -60..90°, knee 0..150° flexion; gravity, ground friction; 10 substeps of 1/60 s; PD motors with clamped torque),
  MLP policy (14 inputs incl. joint angles/velocities, torso angle/rate, foot contacts, sin/cos phase → 16 tanh → 4 target angles),
  and an OpenAI-ES trainer (antithetic sampling, rank shaping, Adam). Works in browser and Node (`require('./sim.js')`).
- **index.html** – canvas view with scrolling camera and metre markers, Start/Pause, Reset, Watch best, speed toggle,
  sliders (population, sigma, motor strength; strength change re-scores best), fitness chart, stats, Save/Load JSON, localStorage autosave (best policy).
- **test_headless.js** – `node test_headless.js [gens] [pop]`: stability check + training log. If Node is missing,
  `test_browser.html?gens=60&pop=48` + `await run()` in the console runs the same file in a browser (served over http).

## Reward and fall rules
- **Fall (episode ends)** on any of: torso (head capsule) touches the ground; a knee point (shin top) touches the ground;
  hip height < 0.66 m (70 % of standing hip height 0.94 m); head height < 1.08 m (75 % of standing head height 1.44 m).
  So kneeling, crouching or crawling ends the episode. (Start pose: hip ~0.88 m, head ~1.41 m.)
- **Scored distance** = torso x at the moment of the fall *minus a 0.25 s (15-step) look-back*, i.e. the x from 15 control steps
  before the fall is used, so a final dive/lunge earns nothing. If no fall, final x after the 10 s episode.
- **Fitness** = scored distance − 0.0004·energy + 0.05 × (alternating single-support foot changes, max 30), the step bonus
  only paid when scored distance > 1 m (max +1.5, small vs. distance; no survival bonus, which previously collapsed to standing still).
- Joint ranges actually used: hip -60..+90°, knee 0..150° flexion. Policy outputs scale to target angles inside those ranges.

## Training result (single run, NOT an average)
Headless in Chromium (Node unavailable), seed 1, pop 128, sigma 0.1, lr 0.03, 150 generations, one run only.
Best distance in generation (best-ever): gen 1 0.15 (0.15), gen 10 1.92 (2.88), gen 25 7.26 (7.26), gen 50 8.06 (9.20),
gen 100 9.83 (12.25), gen 150 13.80 (14.44) m. Earlier attempts with pop 48/lr 0.05 stalled at ~0.7 m in 200 generations;
pop 64/sigma 0.3 reached only ~2 m. So results are sensitive to hyperparameters; other seeds were not tried.
**Reproduce** (numbers re-run in this revision: sim.js pasted into a browser page, `new S.Trainer({seed:1,pop:128})` for 150 generations, identical to the earlier run; `test_headless.js` itself was not run because Node is unavailable). Needs Node: `node walksim/test_headless.js 150 128 1` (args: gens, pop, seed; sigma 0.1 and lr 0.03 are Trainer defaults). Without Node: `cd walksim && python3 -m http.server 8000`, open http://localhost:8000/test_browser.html?gens=150&pop=128&seed=1 and run `await run()` in the console (query params: gens, pop, seed). The app itself: http://localhost:8000/index.html. Expected lines (format `gen N best fit F avg A bestDist D m  bestEverDist E`; only the distances are listed here):
```
gen   1 ... bestDist 0.15 m  bestEverDist 0.15
gen  10 ... bestDist 1.92 m  bestEverDist 2.88
gen  25 ... bestDist 7.26 m  bestEverDist 7.26
gen  50 ... bestDist 8.06 m  bestEverDist 9.20
gen 100 ... bestDist 9.83 m  bestEverDist 12.25
gen 150 ... bestDist 13.80 m  bestEverDist 14.44
```
Re-run check: the same seed-1 run was reproduced exactly in a third browser session (gen 25 7.26 m, gen 150 14.44 m best-ever; first gen with best-ever >1 m / >3 m / >5 m: gen 7 / gen 14 / gen 16).
Best policy over a 10 s episode: 14.44 m (~1.4 m/s), no fall, 28 foot-alternation steps, torso lean about -29..+11°, head 1.11..1.50 m,
knees never lower than 0.32 m. Contact pattern per ~0.67 s cycle: flight phase -> left foot -> both feet -> right foot -> flight,
i.e. feet alternate but with a brief airborne phase (a bouncy run/skip, not a human walk with continuous ground contact).
Head height reaches 1.11 m at the end, close to the 1.08 m limit, so it is borderline stable over longer episodes (not tested).

**UI verification (honest status):** this sandbox has no Node, no npm/jsdom, no headless browser, and its browser tool blocks file:/localhost, so the shipped `index.html` has **never been executed directly**. What was done on the real files:
- Static check of the real `index.html` (scripted): every `$('id')` used by the inline script exists in the markup (no missing IDs), `<script src="sim.js">` points to the sibling file, and every `WalkSim` member the page uses (`DT, NP, Trainer, evaluate, makeEpisode, stepEpisode`) is exported by `sim.js`; `Trainer` has `tick/toJSON/history/best/gen/pop/sigma/strength` as used.
- Earlier behavioural run on a hand-retyped copy in about:blank (not byte-identical): Start/Pause, speed toggle, chart drawn, Watch best, sliders, Save→Load round trip (gen 23), invalid/wrong-size files rejected, no console errors.
- `test_dom.js` (jsdom test of the real file: Start/Pause/speed/Watch/sliders/Save/Load/garbage rejection/console errors) is written but **has not been run here** (no Node). Run: `mkdir -p walksim/.jsdom && (cd walksim/.jsdom && npm install jsdom) && node walksim/test_dom.js` (the script tries `require('jsdom')`, then `walksim/.jsdom/node_modules/jsdom`, else prints install help). Still unrun here (no Node).
- Still unverified: visual styling and canvas pixel rendering (canvas is stubbed in jsdom), real-browser file picker/download behaviour.

Training is time-sliced per animation frame (5 ms realtime, 45 ms fast), so the UI stays responsive.

## Manual check (no Node)
`test_browser.html` only runs the headless training log (not the UI). It loads `sim.js` via a relative `<script>` (fine from file://) but reads `test_headless.js` with `fetch()`, which Chrome blocks on file://; so serve the folder over http (`python3 -m http.server` in `walksim/`, open `test_browser.html?gens=150&pop=128`, then run `await run()` in the console) or use Firefox. It does not test index.html. For the UI, open `index.html` directly (it needs no fetch) and tick off:
1. Start training / Pause: generation counter moves, then stops.
2. The chart grows with generations (green/blue/orange lines).
3. Watch best pauses training and replays the best walker.
4. Sliders take effect (population shows in "walkers/gen"; motor strength re-scores best distance).
5. Save JSON then Load JSON restores the walker and generation (Reset first to see the difference).
6. A broken or edited file (e.g. truncated JSON, or a deleted `theta` value) shows the red error and leaves the current walker unchanged.

## Input handling
Loading JSON (file or localStorage autosave, key `walksim.best.v2`) is wrapped in try/catch; files are fully validated before anything is applied (a rejected file leaves the current walker untouched) and rejected with the red message if: not valid JSON; not an object; no `theta` array; `theta` length != NP (308); any `theta` entry not a number or not finite (`Number.isFinite`); `nin`/`nh`/`nout` present but not 14/16/4; `fitness`/`distance`/`gen` present but not finite numbers; `gen` not a non-negative integer. Slider settings are not stored in the file. The same check applies to the localStorage autosave, but an invalid autosave is silently dropped: the key is removed and one `console.warn` is emitted (no red message). Verification: `validate()` and the file-load path were run in a browser page against 14 cases (all correct, state unchanged after each reject); the full index.html inline script was not run end to end after this edit (only its changed regions were compile-checked).
Changing the motor-strength slider re-runs the stored best walker at the new strength and updates best distance/fitness.

Known limitations: point feet (no ankles), deterministic start pose (policy can overfit to it), fixed gait phase frequency,
bouncy flight-phase gait, 10 s episodes cap distance, only one seed validated, autosave stores only the best policy.
