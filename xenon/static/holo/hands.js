// Xenon Holo - hand gesture engine.
//
// Turns MediaPipe hand landmarks (up to two hands, in camera coordinates
// 0..1, NOT mirrored) into poses and gesture events. The page decides what
// the gestures do; this file only recognises them.
//
// Poses per hand:  pinch · point · fist · palm (open) · palmUp (palm facing up)
// Events (emitted through on(name, fn)):
//   pinchStart / pinchMove / pinchEnd     {hand}
//   pinchHold                            {hand}          pinch held still 0.8 s
//   doublePinch                          {hand}          two quick pinches
//   fistStart / fistMove / fistEnd       {hand, dx, dy, dAngle}
//   twist                                {dir: +1 clockwise | -1 counter}
//   twistMove                            {hand, dAngle, total}  continuous wrist turn while a fist is held
//   flick                                {hand, vx, vy}  pointing finger flicked
//   resize                               {ratio}         both hands pinching
//   clap                                 {}
//   fistsApart                           {}              two fists pulled apart
//   palmsApart                           {}              palms together, then apart fast
//   palmFlip                             {up: bool}
//
// Each hand object: {i, lm, pinch, point, fist, palm, palmUp, tip:{x,y}, center:{x,y},
//   size, angle, screen:{x,y}} where screen is in mirrored view pixels.

const D = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);

export class Hands {
  constructor() {
    this.listeners = {};
    this.mirror = true;
    this.view = { w: innerWidth, h: innerHeight };
    this.hands = [];
    this.prev = [{}, {}];
    this.lastPinchAt = [0, 0];
    this.clapCool = 0;
    this.twoFist = null;
    this.palmsTogetherAt = 0;
    this.resizeStart = null;
  }

  on(name, fn) { (this.listeners[name] ||= []).push(fn); return this; }
  emit(name, data) { (this.listeners[name] || []).forEach(fn => { try { fn(data || {}); } catch (e) { console.error(e); } }); }

  // Map a landmark to view pixels (mirrored like a mirror when this.mirror).
  // The video is shown with object-fit: cover, so when the window's shape
  // differs from the camera's, part of the picture is cropped; map through it.
  toScreen(p) {
    const { w, h, vw, vh } = this.view;
    const x = this.mirror ? 1 - p.x : p.x;
    if (!vw || !vh) return { x: x * w, y: p.y * h };
    const s = Math.max(w / vw, h / vh);
    return { x: (w - vw * s) / 2 + x * vw * s, y: (h - vh * s) / 2 + p.y * vh * s };
  }

  pose(raw, handed, was = {}) {
    // Landmarks are normalised to the camera's width and height, so on a 16:9
    // camera a horizontal distance reads 1.78x too short. Measure in true
    // proportions (as the original does) by scaling x and z to the height.
    const k = this.view && this.view.vw && this.view.vh ? this.view.vw / this.view.vh : 1;
    const lm = k === 1 ? raw : raw.map(p => ({ x: p.x * k, y: p.y, z: (p.z || 0) * k }));
    const size = D(lm[0], lm[9]) || 1e-3;
    const pinchD = D(lm[4], lm[8]) / size;
    const ext = (tip, pip) => D(lm[tip], lm[0]) > D(lm[pip], lm[0]) * 1.12;
    const ix = ext(8, 6), mx = ext(12, 10), rx = ext(16, 14), px = ext(20, 18);
    // In a real fist the thumb wraps over the index, so thumb and index tips
    // touch too; a pinch keeps the index tip clear of its own knuckle
    // (fist ~0.2, pinch ~0.5, measured on real photos through MediaPipe).
    // Hysteresis like the original: start below 0.30, let go above 0.42, so a
    // jittery real hand doesn't flicker into accidental double pinches.
    const fold = D(lm[8], lm[5]) / size;
    const pinch = was.pinch ? pinchD < 0.42 && fold > 0.28 : pinchD < 0.30 && fold > 0.35;
    const fist = !ix && !mx && !rx && !px && !pinch;
    const point = ix && !mx && !rx && !px && !pinch;
    const palm = ix && mx && rx && px && !pinch && D(lm[8], lm[20]) / size > 0.55;   // fingers spread (real hands: ~0.6-1.2)
    // Palm up/down: the palm normal from (index base - wrist) x (pinky base - wrist).
    const ax = lm[5].x - lm[0].x, ay = lm[5].y - lm[0].y, az = (lm[5].z || 0) - (lm[0].z || 0);
    const bx = lm[17].x - lm[0].x, by = lm[17].y - lm[0].y, bz = (lm[17].z || 0) - (lm[0].z || 0);
    const nx = ay * bz - az * by, ny = az * bx - ax * bz, nz = ax * by - ay * bx;
    const flip = handed === 'Left' ? -1 : 1;
    // With the handedness flip this normal points OUT of the palm (checked on
    // real photos: palm toward the camera gives z < 0, the back of the hand
    // z > 0). Image y grows downward, so a palm facing the ceiling has a
    // negative y. Unit length, so distance to the camera doesn't matter.
    const up = -ny * flip / (Math.hypot(nx, ny, nz) || 1);
    const palmUp = palm && up > 0.6;                  // same bar as the original
    const angle = Math.atan2(lm[9].y - lm[0].y, lm[9].x - lm[0].x);
    const center = { x: (raw[0].x + raw[9].x) / 2, y: (raw[0].y + raw[9].y) / 2 };
    return { lm: raw, iso: lm, size, pinch, pinchD, point, fist, palm, palmUp, up, handed, angle, tip: raw[8], center };
  }

  // Feed one MediaPipe result. now = ms.
  //
  // MediaPipe's landmark array is ordered per frame, not per hand: when one
  // hand leaves, the other can move from index 1 to index 0 and would inherit
  // the first hand's pinch or fist (dropping whatever it held). So each hand
  // is matched to a stable slot (h.i, 0 or 1) by nearest wrist to where that
  // slot's hand was last seen, with handedness as a tie-breaker.
  update(result, now) {
    const lms = (result && result.landmarks) || [];
    const handed = (result && (result.handedness || result.handednesses)) || [];
    const raw = lms.slice(0, 2).map((lm, k) => ({ lm, handed: handed[k] && handed[k][0] && handed[k][0].categoryName }));
    const slots = this.assign(raw);
    const hands = raw.map((r, k) => {
      const i = slots[k], p = this.prev[i] || {};
      const h = this.pose(r.lm, r.handed, p);
      h.i = i;
      h.screen = this.toScreen(h.tip);
      h.centerScreen = this.toScreen(h.center);
      return h;
    }).sort((a, b) => a.i - b.i);
    this.hands = hands;

    const seen = new Set(hands.map(h => h.i));
    hands.forEach(h => this.single(h, this.prev[h.i] || (this.prev[h.i] = {}), now));
    for (let i = 0; i < 2; i++) {                   // a hand left the picture
      if (seen.has(i)) continue;
      const p = this.prev[i];
      if (!p || !p.last) continue;
      // A real tracker drops a fast-moving hand for a frame or two; keep the
      // slot (and any pinch or fist) alive through 3 missing frames.
      if ((p.lost = (p.lost || 0) + 1) <= 3) continue;
      if (p.pinch) this.emit('pinchEnd', { hand: p.last });
      if (p.fist) this.emit('fistEnd', { hand: p.last });
      this.prev[i] = {};
    }
    this.pairs(hands, now);
    return hands;
  }

  // Slot per detected hand: try every assignment, keep the cheapest. Cost is
  // wrist distance (camera units) to the slot's last hand plus a penalty when
  // handedness disagrees; an empty slot costs a flat 0.35 so a new hand takes
  // a free slot instead of stealing a tracked one that is a bit far away.
  assign(raw) {
    const cost = (r, i) => {
      const last = this.prev[i] && this.prev[i].last;
      if (!last) return 0.35;
      const w = r.lm[0], lw = last.lm[0];
      return Math.hypot(w.x - lw.x, w.y - lw.y) + (r.handed && last.handed && r.handed !== last.handed ? 0.2 : 0);
    };
    if (raw.length === 0) return [];
    if (raw.length === 1) return [cost(raw[0], 0) <= cost(raw[0], 1) ? 0 : 1];
    return cost(raw[0], 0) + cost(raw[1], 1) <= cost(raw[0], 1) + cost(raw[1], 0) ? [0, 1] : [1, 0];
  }

  // 0..1 progress of the current pinch towards pinchHold (for a progress ring).
  holdProgress(i) {
    const p = this.prev[i];
    if (!p || !p.pinch || p.held || !p.holdFrom) return 0;
    return Math.min(1, (this._now - p.holdFrom) / 800);
  }

  single(h, p, now) {
    p.lost = 0; this._now = now;
    if (!p.bornAt) p.bornAt = now;
    const sx = h.screen.x, sy = h.screen.y;
    // ---- pinch: start / move / hold / end, and double pinch
    if (h.pinch && !p.pinch) {
      p.pinchAt = now; p.holdFrom = now; p.pinchFrom = { x: sx, y: sy }; p.held = false;
      if (now - (this.lastPinchAt[h.i] || 0) < 380) this.emit('doublePinch', { hand: h });
      this.lastPinchAt[h.i] = now;
      this.emit('pinchStart', { hand: h });
    } else if (h.pinch && p.pinch) {
      this.emit('pinchMove', { hand: h });
      const still = Math.hypot(sx - p.pinchFrom.x, sy - p.pinchFrom.y) < 28;
      if (!p.held && still && now - p.holdFrom > 800) { p.held = true; this.emit('pinchHold', { hand: h }); }
      // moving restarts the hold: a hold means "held still", not "pinched long"
      if (!still) { p.pinchFrom = { x: sx, y: sy, moved: true }; p.holdFrom = now; }
    } else if (!h.pinch && p.pinch) {
      this.emit('pinchEnd', { hand: h, quick: now - p.pinchAt < 450 });
    }
    // ---- fist: move + twist (wrist rotation)
    // A fist moving fast can blur into an unclear pose for a frame or two on a
    // real camera; hold the fist through up to 3 such frames instead of
    // dropping (and un-throwing) the object. A clear open hand still releases.
    if (h.fist) p.fistMiss = 0;
    const fistHeld = !h.fist && p.fist && !h.palm && !h.point && !h.pinch && (p.fistMiss = (p.fistMiss || 0) + 1) <= 3;
    if (fistHeld) { /* keep holding; no movement this frame */ }
    else if (h.fist) {
      const c = h.centerScreen;
      if (!p.fist) { p.fistFrom = c; p.twistAnchor = c; p.fistAngle = h.angle; p.twistAcc = 0; p.twistTotal = 0; this.emit('fistStart', { hand: h }); }
      else {
        let dA = h.angle - p.angleLast; if (dA > Math.PI) dA -= 2 * Math.PI; if (dA < -Math.PI) dA += 2 * Math.PI;
        if (this.mirror) dA = -dA;
        this.emit('fistMove', { hand: h, dx: c.x - p.lastC.x, dy: c.y - p.lastC.y, dAngle: dA, now });
        // A twist is the wrist turning (~50 degrees) while the fist stays
        // within about half a hand of where the turn began; carrying the fist
        // somewhere (to move an object) restarts the count.
        const handPx = h.size * this.view.h;
        if (Math.hypot(c.x - p.twistAnchor.x, c.y - p.twistAnchor.y) > handPx * 0.6) { p.twistAnchor = c; p.twistAcc = 0; }
        else p.twistAcc += dA;
        // continuous twist for dials (explode amount etc.); 'twist' below stays the discrete step
        p.twistTotal = (p.twistTotal || 0) + dA;
        this.emit('twistMove', { hand: h, dAngle: dA, total: p.twistTotal, accum: p.twistAcc });
        if (Math.abs(p.twistAcc) > 0.9) { this.emit('twist', { dir: p.twistAcc > 0 ? 1 : -1 }); p.twistAcc = 0; p.twistAnchor = c; }
      }
      p.lastC = c;
    } else if (p.fist) this.emit('fistEnd', { hand: h });
    // ---- flick: pointing fingertip moving fast, then stopping
    if (h.point) {
      const v = p.lastTip ? { x: sx - p.lastTip.x, y: sy - p.lastTip.y, t: now - p.lastTipAt } : null;
      if (v && v.t > 0) {
        const speed = Math.hypot(v.x, v.y) / v.t;          // px per ms
        if (speed > 2.2 && now - (p.flickAt || 0) > 500) { p.flickAt = now; this.emit('flick', { hand: h, vx: v.x / v.t, vy: v.y / v.t }); }
      }
    }
    p.lastTip = { x: sx, y: sy }; p.lastTipAt = now;
    // ---- palm flip (up / down)
    // Tri-state: up above 0.6, down below 0.3, and a neutral band between that
    // never changes anything (a tilted hand used to flicker across one bar).
    // A new state must hold 100 ms, and it only counts as a flip when the hand
    // was in the opposite state within the last 0.8 s; a slow drift just
    // updates the state silently. A hand in its first 300 ms never flips: it
    // has no "before", so showing it palm up is not a flip.
    const ps = h.palm ? (h.up > 0.6 ? 'up' : h.up < 0.3 ? 'down' : null) : null;
    if (ps) {
      if (ps === p.palmState) { p.palmSeenAt = now; p.palmCand = null; }
      else if (p.palmCand !== ps) { p.palmCand = ps; p.palmCandAt = now; }
      else if (now - p.palmCandAt >= 100) {
        const quick = p.palmState && now - (p.palmSeenAt || 0) < 800 + 100;
        const settled = now - p.bornAt > 300;
        p.palmState = ps; p.palmSeenAt = now; p.palmCand = null;
        if (quick && settled) this.emit('palmFlip', { up: ps === 'up', hand: h });
      }
    } else p.palmCand = null;
    p.palmUp = p.palmState === 'up';
    p.angleLast = h.angle;
    p.pinch = h.pinch; p.fist = h.fist || fistHeld; p.palm = h.palm; p.last = h;
  }

  pairs(hands, now) {
    if (hands.length < 2) {
      // Real hands overlap as they clap and the tracker merges them into one:
      // two open hands closing fast that collapse to one count as a clap
      // (the original Holo-Explorer does the same).
      const q = this.lastPair;
      if (hands.length === 1 && q && now - q.at < 150 && q.open && q.closing > 0.9 && q.d < q.scale * 2.2 && now > this.clapCool) { this.clapCool = now + 900; this.emit('clap'); }
      this.lastPair = null; this.pairD = undefined; this.twoFist = null; if (this.resizeStart) { this.resizeStart = null; this.emit('resizeEnd'); }
      return;
    }
    const [a, b] = hands;
    const d = Math.hypot(a.centerScreen.x - b.centerScreen.x, a.centerScreen.y - b.centerScreen.y);
    const scale = (a.size + b.size) / 2 * this.view.h;      // hand size in px
    // clap: two open hands meeting fast (one may read as half-open as it's hidden by the other)
    const prevD = this.pairD; this.pairD = d; const dt = now - (this.pairAt || now); this.pairAt = now;
    const openish = h => h.palm || (!h.fist && !h.pinch && !h.point);
    const open = (a.palm || b.palm) && openish(a) && openish(b);
    const closing = prevD !== undefined && dt > 0 ? (prevD - d) / dt : 0;     // px per ms
    this.lastPair = {d, scale, closing, open, at: now};
    if (open && prevD !== undefined && dt > 0) {
      if (d < scale * 1.3 && closing > 0.9 && now > this.clapCool) { this.clapCool = now + 900; this.emit('clap'); }
      if (d < scale * 1.2) this.palmsTogetherAt = now;
      if (d > scale * 3 && now - this.palmsTogetherAt < 450 && now > this.clapCool) { this.clapCool = now + 900; this.palmsTogetherAt = 0; this.emit('palmsApart'); }
    }
    // two fists pulled apart
    if (a.fist && b.fist) {
      if (!this.twoFist) this.twoFist = d;
      else if (d > this.twoFist * 1.6) { this.emit('fistsApart'); this.twoFist = Infinity; }
    } else this.twoFist = null;
    // resize: both hands pinching
    if (a.pinch && b.pinch) {
      const pd = Math.hypot(a.screen.x - b.screen.x, a.screen.y - b.screen.y);
      if (!this.resizeStart) this.resizeStart = pd;
      this.emit('resize', { ratio: pd / Math.max(10, this.resizeStart) });
    } else if (this.resizeStart) { this.resizeStart = null; this.emit('resizeEnd'); }
  }
}
