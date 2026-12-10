// Live scrolling spectrograms of every drifter, for the real-time listening page (listen.html). Needs common.js.
//
// The base station makes the spectrograms (tdoa/base/spectro.py) and keeps the last hour; this page only
// draws them. New columns come over /ws/spectrogram as they are made, and anything older (the view when
// the page opens, scrolling back, a reconnect) comes from /api/spectrogram/<unit>. Every column has an
// absolute time, so all drifters share one time axis, and columns that arrive late (radio bursts) or not
// at all (dropouts, a drifter switched off) just leave their place empty: hatched, not black.
//
// Storage: per drifter, tiles of TILE_S seconds. A tile has one slot per column time (a column that
// arrives twice lands in the same slot), the raw 8-bit levels, and an offscreen canvas painted through
// the colour map, which the row draws scaled to the view.

const TILE_S = 10;
const LIVE_DELAY_S = 2;            // the live edge: a little behind now, so most columns are in when drawn
const PX_PER_S = 25;               // the view spans width / PX_PER_S seconds...
const MIN_SPAN_S = 15, MAX_SPAN_S = 60;  // ...within these
const GUTTER = 52;                 // css px on the left for the frequency axis
const MAX_TILES = 60;              // per drifter, ~10 min kept in the page (older ones are fetched again)
const MAX_CANVASES = 12;           // per drifter, painted tiles kept
const MAX_FETCHES = 4;             // history requests in flight

// viridis, as a 256-entry lookup
const VIRIDIS = [[68, 1, 84], [72, 40, 120], [62, 74, 137], [49, 104, 142], [38, 130, 142], [31, 158, 137],
  [53, 183, 121], [109, 205, 89], [180, 222, 44], [253, 231, 37]];
const CMAP = (() => {
  const out = [];
  for (let i = 0; i < 256; i++) {
    const p = i / 255 * (VIRIDIS.length - 1), k = Math.min(Math.floor(p), VIRIDIS.length - 2), f = p - k;
    out.push(VIRIDIS[k].map((c, j) => Math.round(c + f * (VIRIDIS[k + 1][j] - c))));
  }
  return out;
})();

function unpackColumns(buf) {  // spectro.pack
  const v = new DataView(buf);
  const magic = String.fromCharCode(v.getUint8(0), v.getUint8(1), v.getUint8(2), v.getUint8(3));
  if (magic !== "DSPC" || v.getUint8(4) !== 1) throw new Error("not a spectrogram message");
  const nameLen = v.getUint8(5), n = v.getUint16(6, true), bins = v.getUint16(8, true);
  let at = 10;
  const unit = String.fromCharCode(...new Uint8Array(buf, at, nameLen));
  at += nameLen;
  const times = new Float64Array(n);
  for (let i = 0; i < n; i++) times[i] = v.getFloat64(at + 8 * i, true);
  return { unit, times, data: new Uint8Array(buf, at + 8 * n, n * bins), bins };
}

function clockTime(t) { return new Date(t * 1000).toLocaleTimeString([], { hour12: false }); }

class Tile {
  constructor(start, slots, bins) {
    this.start = start; this.slots = slots; this.bins = bins;
    this.raw = new Uint8Array(slots * bins);
    this.has = new Uint8Array(slots);
    this.loaded = false; this.pending = false;
    this.canvas = null; this.paintKey = null; this.dirtyLo = Infinity; this.dirtyHi = -1;
    this.seen = 0;  // when last drawn (for evicting)
  }
}

class Drifter {  // one row: a drifter's tiles and how it is drawn
  constructor(view, unit) {
    this.view = view; this.unit = unit;
    this.tiles = new Map();  // tile index -> Tile
    this.status = null;
    this.floorDb = null;     // the colour map's bottom: just under the typical level in the band shown
    this.lut = null; this.lutKey = null;
    this.el = document.createElement("div");
    this.el.className = "srow";
    this.el.innerHTML = `<div class="srow-head"><b>Drifter ${esc(unit)}</b> <span class="badge"></span>
      <span class="dim srow-note"></span></div><canvas></canvas>`;
    this.canvas = this.el.querySelector("canvas");
    this.ctx = this.canvas.getContext("2d");
  }

  tile(idx, create = true) {
    let t = this.tiles.get(idx);
    if (!t && create) {
      const v = this.view;
      t = new Tile(idx * TILE_S, Math.ceil(TILE_S * v.cps), v.cfg.bins);
      this.tiles.set(idx, t);
    }
    return t;
  }

  put(times, data, bins) {
    const cps = this.view.cps;
    for (let i = 0; i < times.length; i++) {
      const t = times[i], tile = this.tile(Math.floor(t / TILE_S));
      const s = Math.floor((t - tile.start) * cps);
      if (s < 0 || s >= tile.slots) continue;
      tile.raw.set(data.subarray(i * bins, (i + 1) * bins), s * bins);
      tile.has[s] = 1;
      tile.dirtyLo = Math.min(tile.dirtyLo, s); tile.dirtyHi = Math.max(tile.dirtyHi, s);
    }
  }

  setStatus(s) {
    this.status = s;
    const head = this.el.querySelector(".srow-head");
    const badge = head.querySelector(".badge");
    badge.className = `badge ${s.state}`;
    badge.textContent = STATE_TEXT[s.state] || s.state;
    const parts = [];
    if (s.state === "down") {
      parts.push(s.heard_age == null ? "never heard" : `no link since ${clockTime(this.view.serverNow() - s.heard_age)}`);
    }
    const clock = { gps: "GPS time", system: "drifter clock, not GPS", arrival: "timed by arrival (no drifter clock)" }[s.clock];
    if (clock) parts.push(clock);
    head.querySelector(".srow-note").textContent = parts.join(" · ");
  }

  // the colour map for this row: level byte -> RGBA (as one 32-bit word)
  colours() {
    const v = this.view, floor = this.floorDb ?? -100, range = v.rangeDb;
    const key = `${floor}|${range}`;
    if (key !== this.lutKey) {
      const bytes = new Uint8ClampedArray(256 * 4);
      for (let b = 0; b < 256; b++) {
        const db = v.cfg.db_min + b * v.cfg.db_step;
        const c = CMAP[Math.max(0, Math.min(255, Math.round((db - floor) / range * 255)))];
        bytes.set([c[0], c[1], c[2], 255], b * 4);
      }
      this.lut = new Uint32Array(bytes.buffer);
      this.lutKey = key;
    }
    return this.lut;
  }

  paint(tile) {  // (re)paint a tile's canvas: all of it if the colours changed, else what is new
    const lut = this.colours(), bins = tile.bins;
    let lo = tile.dirtyLo, hi = tile.dirtyHi;
    if (!tile.canvas) {
      tile.canvas = document.createElement("canvas");
      tile.canvas.width = tile.slots; tile.canvas.height = bins;
      tile.paintKey = null;
    }
    if (tile.paintKey !== this.lutKey) { lo = 0; hi = tile.slots - 1; }
    if (hi < lo) return;
    const w = hi - lo + 1;
    const img = new ImageData(w, bins);
    const px = new Uint32Array(img.data.buffer);
    for (let s = lo; s <= hi; s++) {
      if (!tile.has[s]) continue;  // no data: stays transparent, the hatching shows
      const base = s * bins, x = s - lo;
      for (let k = 0; k < bins; k++) px[(bins - 1 - k) * w + x] = lut[tile.raw[base + k]];
    }
    tile.canvas.getContext("2d").putImageData(img, lo, 0);
    tile.paintKey = this.lutKey; tile.dirtyLo = Infinity; tile.dirtyHi = -1;
  }

  // the colour map's floor from what is in view: the median level in the band shown, less a little
  updateFloor(t0, t1, nBins) {
    const hist = new Uint32Array(256);
    let total = 0;
    for (const tile of this.visibleTiles(t0, t1)) {
      for (let s = 0; s < tile.slots; s += 3) {
        if (!tile.has[s]) continue;
        const base = s * tile.bins;
        for (let k = 1; k < nBins; k += 2) { hist[tile.raw[base + k]]++; total++; }
      }
    }
    if (!total) return;
    let acc = 0, med = 0;
    while (med < 255 && (acc += hist[med]) < total / 2) med++;
    const floor = this.view.cfg.db_min + med * this.view.cfg.db_step - 3;
    if (this.floorDb == null || Math.abs(floor - this.floorDb) > 2) this.floorDb = floor;
  }

  *visibleTiles(t0, t1) {
    for (let i = Math.floor(t0 / TILE_S) - 1; i <= Math.floor(t1 / TILE_S); i++) {
      const t = this.tiles.get(i);
      if (t) yield t;
    }
  }

  evict() {
    if (this.tiles.size > MAX_TILES) {
      const old = [...this.tiles.entries()].sort((a, b) => a[1].seen - b[1].seen || a[0] - b[0]);
      for (const [i] of old.slice(0, this.tiles.size - MAX_TILES)) this.tiles.delete(i);
    }
    const painted = [...this.tiles.values()].filter(t => t.canvas).sort((a, b) => a.seen - b.seen);
    for (const t of painted.slice(0, Math.max(0, painted.length - MAX_CANVASES))) t.canvas = null;
  }

  draw(t0, t1, fmax, hatch, frame) {
    const v = this.view, ctx = this.ctx, dpr = devicePixelRatio || 1;
    const W = this.canvas.clientWidth, H = this.canvas.clientHeight;
    if (!W || !H) return;
    if (this.canvas.width !== Math.round(W * dpr) || this.canvas.height !== Math.round(H * dpr)) {
      this.canvas.width = Math.round(W * dpr); this.canvas.height = Math.round(H * dpr);
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const iw = W - GUTTER, span = t1 - t0;
    ctx.clearRect(0, 0, W, H);
    ctx.fillStyle = hatch;
    ctx.fillRect(GUTTER, 0, iw, H);

    const binHz = v.cfg.fs / v.cfg.nfft;
    const nBins = Math.min(v.cfg.bins, Math.round(fmax / binHz) + 1);
    ctx.imageSmoothingEnabled = true;
    this.colours();  // brings lutKey up to date: tiles painted with other colours are repainted
    ctx.save();
    ctx.beginPath(); ctx.rect(GUTTER, 0, iw, H); ctx.clip();
    for (const tile of this.visibleTiles(t0, t1)) {
      tile.seen = frame;
      if (!tile.has.some(x => x)) continue;
      if (!tile.canvas || tile.paintKey !== this.lutKey || tile.dirtyHi >= tile.dirtyLo) this.paint(tile);
      const x0 = GUTTER + (tile.start - t0) / span * iw;
      const x1 = GUTTER + (tile.start + tile.slots / v.cps - t0) / span * iw;
      const dx = Math.floor(x0);
      ctx.drawImage(tile.canvas, 0, tile.bins - nBins, tile.slots, nBins, dx, 0, Math.ceil(x1) - dx, H);
    }
    ctx.restore();

    // frequency axis
    const css = getComputedStyle(document.documentElement);
    ctx.fillStyle = css.getPropertyValue("--muted");
    ctx.font = "12px system-ui, sans-serif";
    ctx.textAlign = "right";
    const top = (nBins - 1) * binHz;  // the image's top edge: within half a bin of fmax
    for (const f of [0, fmax / 2, fmax]) {
      const y = H - f / top * H;
      ctx.textBaseline = f === 0 ? "bottom" : f === fmax ? "top" : "middle";
      ctx.fillText(f >= 1000 ? `${(f / 1000).toFixed(f % 1000 ? 1 : 0)} kHz` : `${Math.round(f)} Hz`, GUTTER - 6, Math.min(H - 1, Math.max(1, y)));
      ctx.fillRect(GUTTER - 4, Math.min(H - 1, Math.max(0, y)), 4, 1);
    }
  }
}

class SpectroView {
  constructor(root) {
    this.root = root;
    this.rowsEl = root.querySelector(".srows");
    this.axis = root.querySelector(".saxis");
    this.liveBtn = root.querySelector(".tolive");
    this.readout = document.getElementById("readout");
    this.banner = document.getElementById("banner");
    this.cfg = null; this.cps = 0;
    this.drifters = new Map();
    this.offsets = [];  // (base station time - this clock) estimates
    this.offset = 0;
    this.live = true; this.viewEnd = 0;
    this.fmax = Number(localStorage.getItem("drifter.listen.fmax")) || 1000;
    this.contrast = Number(localStorage.getItem("drifter.listen.contrast")) || 45;
    this.rangeDb = 90 - this.contrast;
    this.fetches = 0; this.frame = 0; this.lastFloor = 0;
    this.ws = null; this.wsOpen = false; this.retry = 1; this.lastMessage = 0;
    this.hatch = null;
    this.wireInput();
    this.connect();
    requestAnimationFrame(() => this.tick());
    setInterval(() => this.backfill(), 500);
  }

  serverNow() { return Date.now() / 1000 + this.offset; }
  span() { return Math.max(MIN_SPAN_S, Math.min(MAX_SPAN_S, (this.rowsEl.clientWidth - GUTTER) / PX_PER_S)); }
  liveEdge() { return this.serverNow() - LIVE_DELAY_S; }
  oldest() { return this.serverNow() - (this.cfg ? this.cfg.history_s : 3600); }

  setFmax(f) { this.fmax = f; localStorage.setItem("drifter.listen.fmax", f); this.lastFloor = 0; }
  setContrast(c) { this.contrast = c; this.rangeDb = 90 - c; localStorage.setItem("drifter.listen.contrast", c); }

  // --- the base station's live stream -----------------------------------------------------------

  connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = this.ws = new WebSocket(`${proto}://${location.host}/ws/spectrogram`);
    ws.binaryType = "arraybuffer";
    ws.onopen = () => { this.retry = 1; };
    ws.onmessage = ev => {
      this.lastMessage = this.serverNow();
      if (typeof ev.data === "string") return this.onJson(JSON.parse(ev.data));
      const m = unpackColumns(ev.data);
      this.drifter(m.unit).put(m.times, m.data, m.bins);
    };
    ws.onclose = () => {
      const reconnecting = this.wsOpen;
      this.wsOpen = false;
      this.banner.hidden = false;
      this.banner.textContent = `Lost the connection to the base station; reconnecting…`;
      if (reconnecting) this.sinceDrop = this.lastMessage;
      setTimeout(() => this.connect(), this.retry * 1000);
      this.retry = Math.min(10, this.retry * 2);
    };
  }

  onJson(m) {
    if (m.type === "config") {
      if (this.cfg && (this.cfg.bins !== m.bins || this.cfg.hop !== m.hop)) this.drifters.forEach(d => d.tiles.clear());
      this.cfg = m;
      this.cps = m.fs / m.hop;
      this.addOffset(m.server_time);
      this.wsOpen = true;
      this.banner.hidden = true;
      if (this.sinceDrop) {  // fetch again what was missed while the connection was down
        const from = Math.floor(this.sinceDrop / TILE_S) - 1;
        this.drifters.forEach(d => d.tiles.forEach((t, i) => { if (i >= from) t.loaded = false; }));
        this.sinceDrop = 0;
      }
    } else if (m.type === "status") {
      this.addOffset(m.server_time);
      for (const s of m.units) this.drifter(s.unit).setStatus(s);
    }
  }

  addOffset(serverTime) {  // the largest is the least delayed estimate
    this.offsets.push(serverTime - Date.now() / 1000);
    if (this.offsets.length > 30) this.offsets.shift();
    this.offset = Math.max(...this.offsets);
  }

  drifter(unit) {
    let d = this.drifters.get(unit);
    if (!d) {
      d = new Drifter(this, unit);
      this.drifters.set(unit, d);
      const sorted = [...this.drifters.keys()].sort((a, b) => a.length - b.length || a.localeCompare(b));
      this.rowsEl.insertBefore(d.el, this.drifters.get(sorted[sorted.indexOf(unit) + 1])?.el || null);
      this.root.querySelector(".sempty")?.remove();
    }
    return d;
  }

  // --- history ------------------------------------------------------------------------------------

  backfill() {
    if (!this.wsOpen || !this.cfg) return;
    const end = this.viewEnd, span = this.span(), now = this.serverNow();
    for (const d of this.drifters.values()) {
      for (let i = Math.floor((end - span) / TILE_S) - 1; i <= Math.floor(end / TILE_S) + 1; i++) {
        if (this.fetches >= MAX_FETCHES) return;
        if (i * TILE_S > now || i * TILE_S + TILE_S < this.oldest()) continue;
        const tile = d.tile(i);
        if (tile.loaded || tile.pending) continue;
        tile.pending = true;
        this.fetches++;
        const start = tile.start, stop = tile.start + tile.slots / this.cps;
        fetch(`/api/spectrogram/${encodeURIComponent(d.unit)}?start=${start}&end=${stop}`)
          .then(r => r.ok ? r.arrayBuffer() : Promise.reject(new Error(r.statusText)))
          .then(buf => { const m = unpackColumns(buf); d.put(m.times, m.data, m.bins); tile.loaded = true; })
          .catch(() => { /* tried again on the next round */ })
          .finally(() => { tile.pending = false; this.fetches--; });
      }
    }
  }

  // --- scrolling back -------------------------------------------------------------------------

  panBy(seconds) {
    if (!this.cfg) return;
    const end = (this.live ? this.liveEdge() : this.viewEnd) + seconds;
    if (end >= this.liveEdge() - 0.05) return this.goLive();
    this.live = false;
    this.viewEnd = Math.max(this.oldest() + this.span(), end);
    this.liveBtn.hidden = false;
  }

  goLive() { this.live = true; this.liveBtn.hidden = true; }

  wireInput() {
    let drag = null;
    const el = this.rowsEl;
    el.addEventListener("pointerdown", e => {
      if (e.button !== 0) return;
      drag = { x: e.clientX, id: e.pointerId };
      el.setPointerCapture(e.pointerId);
      el.classList.add("dragging");
    });
    el.addEventListener("pointermove", e => {
      if (!drag || e.pointerId !== drag.id) return;
      const dx = e.clientX - drag.x;
      drag.x = e.clientX;
      this.panBy(-dx / (el.clientWidth - GUTTER) * this.span());
    });
    const end = () => { drag = null; el.classList.remove("dragging"); };
    el.addEventListener("pointerup", end);
    el.addEventListener("pointercancel", end);
    el.addEventListener("wheel", e => {
      const dx = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.shiftKey ? e.deltaY : 0;
      if (!dx) return;  // vertical: the page scrolls
      e.preventDefault();
      const px = e.deltaMode === 1 ? dx * 16 : dx;
      this.panBy(px / (el.clientWidth - GUTTER) * this.span());
    }, { passive: false });
    this.root.addEventListener("keydown", e => {
      if (e.key === "ArrowLeft") this.panBy(-this.span() / 5);
      else if (e.key === "ArrowRight") this.panBy(this.span() / 5);
      else if (e.key === "End") this.goLive();
      else return;
      e.preventDefault();
    });
    this.liveBtn.addEventListener("click", () => this.goLive());
  }

  // --- drawing ------------------------------------------------------------------------------------

  hatchPattern() {
    const dark = matchMedia("(prefers-color-scheme: dark)").matches;
    if (this.hatch && this.hatch.dark === dark) return this.hatch.p;
    const c = document.createElement("canvas");
    c.width = c.height = 8;
    const g = c.getContext("2d");
    g.fillStyle = dark ? "#15191e" : "#eef1f4"; g.fillRect(0, 0, 8, 8);
    g.strokeStyle = dark ? "#262c33" : "#dde2e8"; g.lineWidth = 2;
    g.beginPath(); g.moveTo(-2, 10); g.lineTo(10, -2); g.stroke();
    this.hatch = { dark, p: g.createPattern(c, "repeat") };
    return this.hatch.p;
  }

  tick() {
    requestAnimationFrame(() => this.tick());
    if (!this.cfg) return;
    this.frame++;
    if (this.live) this.viewEnd = this.liveEdge();
    const span = this.span(), t1 = this.viewEnd, t0 = t1 - span;
    const binHz = this.cfg.fs / this.cfg.nfft;
    const now = performance.now();
    if (now - this.lastFloor > 2000) {
      this.lastFloor = now;
      for (const d of this.drifters.values()) { d.updateFloor(t0, t1, Math.round(this.fmax / binHz) + 1); d.evict(); }
    }
    const hatch = this.hatchPattern();
    for (const d of this.drifters.values()) d.draw(t0, t1, this.fmax, hatch, this.frame);
    this.drawAxis(t0, t1);
    const ago = this.serverNow() - t1;
    this.readout.textContent = this.live ? `Live · the last ${Math.round(span)} s` :
      `${clockTime(t0)} – ${clockTime(t1)} · ${ago < 90 ? `${Math.round(ago)} s` : `${Math.round(ago / 60)} min`} ago`;
  }

  drawAxis(t0, t1) {
    const c = this.axis, dpr = devicePixelRatio || 1, W = c.clientWidth, H = c.clientHeight;
    if (!W) return;
    if (c.width !== Math.round(W * dpr) || c.height !== Math.round(H * dpr)) { c.width = Math.round(W * dpr); c.height = Math.round(H * dpr); }
    const g = c.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, W, H);
    const css = getComputedStyle(document.documentElement);
    g.fillStyle = css.getPropertyValue("--muted");
    g.font = "12px system-ui, sans-serif";
    g.textAlign = "center"; g.textBaseline = "top";
    const span = t1 - t0, iw = W - GUTTER;
    const step = span <= 20 ? 2 : span <= 40 ? 5 : 10;
    const minGap = 70;  // px between labels
    const labelEvery = Math.max(1, Math.ceil(minGap / (step / span * iw)));
    for (let t = Math.ceil(t0 / step) * step, k = Math.round(t / step); t <= t1; t += step, k++) {
      const x = GUTTER + (t - t0) / span * iw;
      g.fillRect(Math.round(x), 0, 1, 5);
      if (k % labelEvery === 0 && x > GUTTER + 25 && x < W - 25) g.fillText(clockTime(t), x, 8);
    }
  }
}
