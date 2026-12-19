// WalkSim: tiny 2D PBD rigid-body biped + OpenAI-ES trainer. Runs in browser and Node.
(function (root) {
'use strict';
const G = 9.81, DT = 1 / 60, SUB = 10, EP_TIME = 10, FREQ = 1.5, MU = 0.9, TIP_R = 0.04;
const D2R = Math.PI / 180;
// Fall rules: standing heights (legs straight) are hip LH+LS+TIP_R and head hip+LT. Thresholds ~70% / ~75% of those.
const STAND_HIP = 0.45 + 0.45 + 0.04, STAND_HEAD = STAND_HIP + 0.5, HIP_MIN = 0.7 * STAND_HIP, HEAD_MIN = 0.75 * STAND_HEAD;
const LOOKBACK = 15;   // fall score uses torso x from LOOKBACK control steps (0.25 s) before the fall
function rng(seed) { let s = seed >>> 0; return () => { s = (s + 0x6D2B79F5) >>> 0; let t = s; t = Math.imul(t ^ (t >>> 15), t | 1); t ^= t + Math.imul(t ^ (t >>> 7), t | 61); return ((t ^ (t >>> 14)) >>> 0) / 4294967296; }; }
function gauss(r) { return Math.sqrt(-2 * Math.log(r() + 1e-12)) * Math.cos(2 * Math.PI * r()); }

// Body = capsule along its axis u=(sin a,-cos a) (points "down" for a=0). s = distance from center along u.
function mkBody(m, len, contacts, radius) {
  return { m, len, im: 1 / m, ii: 1 / (m * (len * len / 12 + 0.01)), x: 0, y: 0, a: 0, vx: 0, vy: 0, w: 0, px: 0, py: 0, pa: 0, contacts, radius, touch: false, kneeTouch: false };
}
const pt = (b, s, a = b.a, x = b.x, y = b.y) => [x + s * Math.sin(a), y - s * Math.cos(a)];

// Segments: 0 torso, 1 R thigh, 2 R shin, 3 L thigh, 4 L shin
// Joint rel angle = sgn*(a_child - a_parent) in [lo,hi]; hip flexion (+ = leg forward), knee flexion (+ = shin back)
const LT = 0.5, LH = 0.45, LS = 0.45;
const JOINTS = [
  { p: 0, c: 1, sp: LT / 2, sc: -LH / 2, sgn: 1, lo: -60 * D2R, hi: 90 * D2R, tmid: 0.3, trng: 0.9 },
  { p: 1, c: 2, sp: LH / 2, sc: -LS / 2, sgn: -1, lo: 0, hi: 150 * D2R, tmid: 0.75, trng: 0.75 },
  { p: 0, c: 3, sp: LT / 2, sc: -LH / 2, sgn: 1, lo: -60 * D2R, hi: 90 * D2R, tmid: 0.3, trng: 0.9 },
  { p: 3, c: 4, sp: LH / 2, sc: -LS / 2, sgn: -1, lo: 0, hi: 150 * D2R, tmid: 0.75, trng: 0.75 },
];
const TMAX = 180, KP = 400, KD = 14;

class Walker {
  constructor(opts = {}) {
    this.strength = opts.strength || 1;
    const B = [mkBody(30, LT, [-LT / 2], 0.1), mkBody(8, LH, [], 0), mkBody(4, LS, [-LS / 2, LS / 2], TIP_R),
      mkBody(8, LH, [], 0), mkBody(4, LS, [-LS / 2, LS / 2], TIP_R)];
    this.B = B;
    const hip = [0.25, -0.15], knee = [0.1, 0.35];   // initial pose: small stride, slight knee bend
    B[0].a = 0.05;
    const hp = pt(B[0], LT / 2);
    [[1, 2, 0], [3, 4, 1]].forEach(([t, s, k]) => {
      B[t].a = B[0].a + hip[k]; B[s].a = B[t].a - knee[k];
      B[t].x = hp[0] + (LH / 2) * Math.sin(B[t].a); B[t].y = hp[1] - (LH / 2) * Math.cos(B[t].a);
      const k2 = pt(B[t], LH / 2); B[s].x = k2[0] + (LS / 2) * Math.sin(B[s].a); B[s].y = k2[1] - (LS / 2) * Math.cos(B[s].a);
    });
    let lo = 1e9; for (const s of [2, 4]) lo = Math.min(lo, pt(B[s], LS / 2)[1]);
    for (const b of B) b.y += TIP_R - lo;
    this.t = 0; this.energy = 0; this.maxX = 0; this.x0 = B[0].x; this.fallen = false; this.fallReason = ''; this.torsoHit = false; this.kneeHit = false; this.xHist = []; this.steps = 0; this.lastFoot = -1; this.scoreX = 0; this.tau = [0, 0, 0, 0];
    this.target = [0.3, 0.75, 0.3, 0.75];
  }
  jointState(j) { const J = JOINTS[j], p = this.B[J.p], c = this.B[J.c]; return [J.sgn * (c.a - p.a), J.sgn * (c.w - p.w)]; }
  head() { return pt(this.B[0], -LT / 2); }
  obs() {
    const o = [], T = this.B[0];
    for (let j = 0; j < 4; j++) { const [q, v] = this.jointState(j); o.push(q - JOINTS[j].tmid, v * 0.1); }
    o.push(T.a, T.w * 0.3, this.B[2].touch ? 1 : 0, this.B[4].touch ? 1 : 0);
    const ph = 2 * Math.PI * FREQ * this.t; o.push(Math.sin(ph), Math.cos(ph));
    return o; // 14 inputs
  }
  // one control step (DT) with action in [-1,1]^4 (normalized target angles for PD motors)
  step(action) {
    const B = this.B, h = DT / SUB, ts = TMAX * this.strength;
    for (let j = 0; j < 4; j++) { const J = JOINTS[j]; this.target[j] = Math.min(J.hi, Math.max(J.lo, J.tmid + J.trng * action[j])); }
    for (let s = 0; s < SUB; s++) {
      for (let j = 0; j < 4; j++) {            // PD motors, torque clamped
        const J = JOINTS[j], p = B[J.p], c = B[J.c];
        const q = J.sgn * (c.a - p.a), v = J.sgn * (c.w - p.w);
        const tau = Math.max(-ts, Math.min(ts, KP * this.strength * (this.target[j] - q) - KD * v));
        this.tau[j] = tau; this.energy += Math.abs(tau * v) * h;
        c.w += J.sgn * tau * c.ii * h; p.w -= J.sgn * tau * p.ii * h;
      }
      for (const b of B) {
        b.vy -= G * h; b.vx *= 0.9995; b.vy *= 0.9995; b.w *= 0.998;
        b.px = b.x; b.py = b.y; b.pa = b.a; b.x += b.vx * h; b.y += b.vy * h; b.a += b.w * h; b.touch = false; b.kneeTouch = false;
      }
      for (let it = 0; it < 2; it++) for (const J of JOINTS) this.solveJoint(J);
      for (const b of B) this.solveGround(b);
      if (B[0].touch) this.torsoHit = true; if (B[2].kneeTouch || B[4].kneeTouch) this.kneeHit = true;
      for (const b of B) { b.vx = (b.x - b.px) / h; b.vy = (b.y - b.py) / h; b.w = (b.a - b.pa) / h; }
    }
    this.t += DT;
    const hd = this.head(), T = B[0];
    this.xHist.push(T.x - this.x0); if (this.xHist.length > LOOKBACK + 1) this.xHist.shift();
    if (!this.fallen) {
      const hipY = pt(T, LT / 2)[1];
      if (this.torsoHit) this.fallReason = 'torso touched ground';
      else if (this.kneeHit) this.fallReason = 'knee touched ground';
      else if (hipY < HIP_MIN) this.fallReason = 'hip below ' + HIP_MIN.toFixed(2) + ' m';
      else if (hd[1] < HEAD_MIN) this.fallReason = 'head below ' + HEAD_MIN.toFixed(2) + ' m';
      if (this.fallReason) this.fallen = true;
    }
    // foot-contact alternation: a "step" = single support on a foot different from the last single-support foot
    const fr = B[2].touch, fl = B[4].touch;
    if (fr !== fl) { const f = fr ? 0 : 1; if (f !== this.lastFoot) { if (this.lastFoot >= 0) this.steps++; this.lastFoot = f; } }
    // scored x: if fallen, x from LOOKBACK steps before the fall (the final dive earns nothing); else current x
    this.scoreX = this.fallen ? Math.min(this.xHist[0], T.x - this.x0) : T.x - this.x0;
    this.maxX = Math.max(this.maxX, T.x - this.x0);
  }
  solveJoint(J) {
    const p = this.B[J.p], c = this.B[J.c];
    for (let ax = 0; ax < 2; ax++) {
      const pa = pt(p, J.sp), pc = pt(c, J.sc);
      const rpx = pa[0] - p.x, rpy = pa[1] - p.y, rcx = pc[0] - c.x, rcy = pc[1] - c.y;
      const C = ax === 0 ? pc[0] - pa[0] : pc[1] - pa[1];
      const cp = ax === 0 ? -rpy : rpx, cc = ax === 0 ? -rcy : rcx;
      const w = p.im + cp * cp * p.ii + c.im + cc * cc * c.ii, l = -C / w;
      const nx = ax === 0 ? 1 : 0, ny = 1 - nx;
      c.x += nx * l * c.im; c.y += ny * l * c.im; c.a += cc * l * c.ii;
      p.x -= nx * l * p.im; p.y -= ny * l * p.im; p.a -= cp * l * p.ii;
    }
    const rel = J.sgn * (c.a - p.a);
    const viol = rel > J.hi ? rel - J.hi : rel < J.lo ? rel - J.lo : 0;
    if (viol) { const k = c.ii / (c.ii + p.ii); c.a -= J.sgn * viol * k; p.a += J.sgn * viol * (1 - k); }
  }
  solveGround(b) {   // penetration push-out + Coulomb friction (position level)
    for (const s of b.contacts) {
      const P = pt(b, s), d = b.radius - P[1];
      if (d <= 0) continue;
      if (s === b.contacts[b.contacts.length - 1]) b.touch = true; else b.kneeTouch = true;   // last contact = foot tip / head; first shin contact = knee
      const rx = P[0] - b.x, l = d / (b.im + rx * rx * b.ii);
      b.y += l * b.im; b.a += rx * l * b.ii;
      const Q = pt(b, s), Pp = pt(b, s, b.pa, b.px, b.py);
      const dx = Q[0] - Pp[0], c = Math.max(-MU * d, Math.min(MU * d, -dx));
      const ry = Q[1] - b.y, lt = c / (b.im + ry * ry * b.ii);
      b.x += lt * b.im; b.a += -ry * lt * b.ii;
    }
  }
  finite() { return this.B.every(b => isFinite(b.x + b.y + b.a + b.vx + b.vy + b.w)); }
  maxSpeed() { return Math.max(...this.B.map(b => Math.hypot(b.vx, b.vy))); }
}

// ---- Policy: MLP 14 -> 16 tanh -> 4 tanh
const NIN = 14, NH = 16, NOUT = 4, NP = NIN * NH + NH + NH * NOUT + NOUT;
function policyAct(th, o) {
  const hid = new Array(NH);
  for (let i = 0; i < NH; i++) { let s = th[NIN * NH + i]; for (let j = 0; j < NIN; j++) s += th[i * NIN + j] * o[j]; hid[i] = Math.tanh(s); }
  const ob = NIN * NH + NH, bb = ob + NH * NOUT, out = [];
  for (let i = 0; i < NOUT; i++) { let s = th[bb + i]; for (let j = 0; j < NH; j++) s += th[ob + i * NH + j] * hid[j]; out.push(Math.tanh(s)); }
  return out;
}
function initParams(r) { const th = new Float64Array(NP); for (let i = 0; i < NP; i++) th[i] = gauss(r) * 0.3; return th; }

// ---- Episode: fitness = torso forward distance - energy cost. Falling ends the episode (so it stops accumulating distance).
// (A survival bonus made ES converge to standing still; the only bonus is small steps bonus gated on >1 m of progress.)
function makeEpisode(th, strength) { return { w: new Walker({ strength }), th, done: false }; }
function stepEpisode(e) {
  const w = e.w; w.step(policyAct(e.th, w.obs()));
  if (w.fallen || w.t >= EP_TIME - 1e-9 || !w.finite()) e.done = true;
}
function fitnessOf(w) {
  if (!w.finite()) return -10;
  // distance (pre-fall x) - energy cost + small step bonus, only paid once the walker has really travelled >1 m
  const d = w.scoreX, bonus = d > 1 ? 0.05 * Math.min(w.steps, 30) : 0;
  return d - 0.0004 * w.energy + bonus;
}
function evaluate(th, strength) { const e = makeEpisode(th, strength); while (!e.done) stepEpisode(e); return { fit: fitnessOf(e.w), dist: e.w.scoreX, time: e.w.t, steps: e.w.steps, reason: e.w.fallReason }; }

// ---- OpenAI-ES: antithetic sampling, rank shaping, Adam. Incremental (tick) so the UI can time-slice.
class Trainer {
  constructor(o = {}) {
    this.rand = rng(o.seed || 1);
    this.pop = o.pop || 128; this.sigma = o.sigma || 0.1; this.strength = o.strength || 1; this.lr = o.lr || 0.03;
    this.theta = o.theta ? Float64Array.from(o.theta) : initParams(this.rand);
    this.m = new Float64Array(NP); this.v = new Float64Array(NP); this.tAdam = 0;
    this.gen = 0; this.history = []; this.best = { fit: -Infinity, dist: 0, th: this.theta.slice() };
    this.beginGen();
  }
  beginGen() {
    const n = Math.max(2, Math.floor(this.pop / 2)); this.eps = [];
    for (let i = 0; i < n; i++) { const e = new Float64Array(NP); for (let k = 0; k < NP; k++) e[k] = gauss(this.rand); this.eps.push(e); }
    this.jobs = []; for (let i = 0; i < n; i++) for (const sg of [1, -1]) this.jobs.push([i, sg]);
    this.res = []; this.genSigma = this.sigma;
  }
  tick(ms) {   // run ~ms milliseconds of episodes; returns true if a generation completed
    const t0 = Date.now(); let done = false;
    do {
      if (this.res.length < this.jobs.length) {
        const [i, sg] = this.jobs[this.res.length], th = new Float64Array(NP);
        for (let k = 0; k < NP; k++) th[k] = this.theta[k] + sg * this.genSigma * this.eps[i][k];
        const r = evaluate(th, this.strength); r.th = th; this.res.push(r);
      } else { this.finishGen(); done = true; break; }
    } while (Date.now() - t0 < ms);
    return done;
  }
  finishGen() {
    const R = this.res, N = R.length, idx = R.map((_, i) => i).sort((a, b) => R[a].fit - R[b].fit);
    const util = new Float64Array(N); idx.forEach((id, rk) => util[id] = rk / (N - 1) - 0.5);
    const g = new Float64Array(NP);
    for (let j = 0; j < N; j++) { const [i, sg] = this.jobs[j], e = this.eps[i], u = util[j] * sg; for (let k = 0; k < NP; k++) g[k] += u * e[k]; }
    this.tAdam++; const b1 = 0.9, b2 = 0.999;
    for (let k = 0; k < NP; k++) {
      const gk = g[k] / (N * this.genSigma) - 0.005 * this.theta[k];
      this.m[k] = b1 * this.m[k] + (1 - b1) * gk; this.v[k] = b2 * this.v[k] + (1 - b2) * gk * gk;
      this.theta[k] += this.lr * (this.m[k] / (1 - Math.pow(b1, this.tAdam))) / (Math.sqrt(this.v[k] / (1 - Math.pow(b2, this.tAdam))) + 1e-8);
    }
    const bi = idx[N - 1]; let avg = 0; for (const r of R) avg += r.fit / N;
    if (R[bi].fit > this.best.fit) this.best = { fit: R[bi].fit, dist: R[bi].dist, th: R[bi].th.slice() };
    this.gen++;
    this.history.push({ gen: this.gen, best: R[bi].fit, avg, dist: R[bi].dist, bestEver: this.best.fit, bestEverDist: this.best.dist });
    this.beginGen();
  }
  runGen() { while (!this.tick(1e9)); return this.history[this.history.length - 1]; }
  toJSON() { return { version: 1, nin: NIN, nh: NH, nout: NOUT, theta: Array.from(this.best.th), fitness: this.best.fit, distance: this.best.dist, gen: this.gen }; }
}

const api = { STAND_HIP, STAND_HEAD, HIP_MIN, HEAD_MIN, Walker, Trainer, rng, policyAct, initParams, evaluate, makeEpisode, stepEpisode, fitnessOf, NP, NIN, NH, NOUT, DT, SUB, EP_TIME, LT, LH, LS, TIP_R };
if (typeof module !== 'undefined' && module.exports) module.exports = api; else root.WalkSim = api;
})(typeof self !== 'undefined' ? self : this);
