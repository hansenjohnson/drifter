// Audio for the real-time listening page (listen.html): one drifter at a time, live or from the last hour.
//
// The base station keeps the last hour of audio on the spectrograms' time axis (tdoa/base/audio.py). The
// player fetches it in short pieces by time (/api/audio/<unit>) and queues them one after the other, so live
// and replay are the same thing: live just starts a little before the newest audio and keeps asking for more.
// Plain scheduled buffers rather than an AudioWorklet, which browsers only allow on https pages.

const LIVE_START_S = 2.5;     // live starts this far behind a drifter's newest audio: the radio delivers in bursts
const LIVE_REFILL_S = 0.4;    // after running dry, play on once there is something, and this much later
const LIVE_MAX_BEHIND_S = 12; // further behind the newest audio than this: skip ahead
const LIVE_POLL_S = 0.4;
const QUEUE_S = 6;            // fetched and queued ahead
const LEAD_WINDOW_S = 10;     // how far a drifter's audio is behind now: the least over this long
const FADE_S = 0.015;         // no clicks on seeking and stopping

function unpackAudio(buf) {  // audio.pack
  const v = new DataView(buf);
  const magic = String.fromCharCode(v.getUint8(0), v.getUint8(1), v.getUint8(2), v.getUint8(3));
  if (magic !== "DAUD" || v.getUint16(4, true) !== 1) throw new Error("not an audio message");
  return { fs: v.getUint32(8, true), valid: v.getUint32(12, true), start: v.getFloat64(16, true),
    end: v.getFloat64(24, true), latest: v.getFloat64(32, true), pcm: new Int16Array(buf, 40) };
}

class TimelinePlayer {
  // serverNow(): the base station's time; isDown(unit): its radio link is lost
  constructor(serverNow, isDown) {
    this.serverNow = serverNow; this.isDown = isDown;
    this.unit = null;       // the drifter listened to
    this.playing = false;
    this.live = true;       // following the newest audio (else replaying)
    this.error = null;
    this.known = new Map(); // unit -> {latest, leads: [{at, lead}]}: how far each drifter's audio has come
    this.volume = Number(localStorage.getItem("drifter.listen.volume") ?? 1);
    this.ctx = null;
    this.cursor = null;     // the time to fetch next
    this.pieces = [];       // queued and recent: {c0, c1 (context time), t0, t1 (drifter's time), valid}
    this.next = 0;          // context time where the next piece goes
    this.gen = 0;           // answers to requests from before a seek are dropped
    this.busy = false; this.lastFetch = 0;
    this.stalls = 0;
    setInterval(() => this.pump(), 150);
  }

  setVolume(v) {
    this.volume = v;
    localStorage.setItem("drifter.listen.volume", v);
    if (this.master) this.master.gain.setTargetAtTime(v, this.ctx.currentTime, 0.02);
  }

  // --- where each drifter's audio has come to -------------------------------------------------------

  noteLatest(unit, latest) {
    if (!latest) return;
    const now = this.serverNow();
    let k = this.known.get(unit);
    if (!k) this.known.set(unit, k = { latest: 0, leads: [] });
    k.latest = latest;
    k.leads.push({ at: now, lead: latest - now });
    while (k.leads[0].at < now - LEAD_WINDOW_S) k.leads.shift();
  }

  forget(unit) { this.known.delete(unit); }  // its feed changed

  latest(unit) { return this.known.get(unit)?.latest ?? null; }

  // the newest audio there would be now if the radio's bursts came without delay
  edge(unit) {
    const k = this.known.get(unit);
    return k ? this.serverNow() + Math.max(...k.leads.map(l => l.lead)) : null;
  }

  liveTarget(unit) {
    const latest = this.latest(unit);
    if (latest == null) return null;             // never heard: start when it is
    if (this.isDown(unit)) return latest;        // nothing new: wait, don't play its last seconds
    return Math.min(this.edge(unit) - LIVE_START_S, latest - 0.5);
  }

  // --- controls (from clicks and keys: browsers only let a page make sound after one) ----------------

  goLive(unit = this.unit) { this.start(unit, this.liveTarget(unit), true); }

  seek(unit, t) { this.start(unit, t, false); }

  // another drifter, at the same moment
  select(unit) {
    const at = this.position();
    if (!this.live && at != null) return this.seek(unit, at);
    const target = this.liveTarget(unit), edge = this.edge(unit);
    const same = this.playing && at != null && target != null && at <= this.latest(unit) && at > edge - LIVE_MAX_BEHIND_S;
    this.start(unit, same ? at : target, true);
  }

  pause() {
    const at = this.position();
    this.flush();
    this.playing = false;
    this.cursor = at;
  }

  // where a paused replay goes on from
  moveTo(t) { this.flush(); this.live = false; this.cursor = t; }

  resume() { if (this.live) this.goLive(); else this.seek(this.unit, this.cursor); }

  start(unit, t, live) {
    this.openContext();
    this.flush();
    this.unit = unit; this.live = live; this.cursor = t; this.playing = true; this.error = null;
    this.pump();
  }

  openContext() {
    if (!this.ctx) {
      // at the audio's own rate the pieces join sample to sample (the browser converts the whole output)
      try { this.ctx = new AudioContext({ sampleRate: 8820 }); } catch { this.ctx = new AudioContext(); }
      this.master = this.ctx.createGain();
      this.master.gain.value = this.volume;
      this.master.connect(this.ctx.destination);
    }
    if (this.ctx.state !== "running") this.ctx.resume();
  }

  flush() {  // stop what is queued, with a short fade
    this.gen++;
    this.busy = false; this.lastFetch = 0;
    if (this.out) {
      const now = this.ctx.currentTime, g = this.out.gain;
      g.cancelScheduledValues(now);
      g.setTargetAtTime(0, now, FADE_S / 3);
      for (const p of this.pieces) if (p.c1 > now) p.src.stop(now + 2 * FADE_S);
    }
    this.out = null; this.pieces = [];
  }

  // --- what is being heard ------------------------------------------------------------------------

  heardAt() { return this.ctx.currentTime - (this.ctx.outputLatency || this.ctx.baseLatency || 0); }

  pieceNow() {
    if (!this.pieces.length) return null;
    const c = this.heardAt();
    let p = this.pieces[0];
    for (const q of this.pieces) if (q.c0 <= c) p = q;
    return { p, c };
  }

  // the time of the sound being heard now (paused: where it stopped)
  position() {
    const n = this.pieceNow();
    if (!n) return this.cursor;
    const { p, c } = n;
    return p.t0 + Math.max(0, Math.min(1, (c - p.c0) / (p.c1 - p.c0))) * (p.t1 - p.t0);
  }

  // "playing", "silence" (nothing was received at this time), "waiting" (for audio to arrive) or "paused"
  state() {
    if (!this.playing) return "paused";
    const n = this.pieceNow();
    if (!n || n.c > n.p.c1 + 0.05) return "waiting";
    return n.p.valid ? "playing" : "silence";
  }

  // --- fetching and queueing ------------------------------------------------------------------------

  pump() {
    if (!this.playing || this.busy) return;
    const now = this.ctx.currentTime, latest = this.latest(this.unit);
    if (this.live) {
      if (this.cursor == null) {
        this.cursor = this.liveTarget(this.unit);
        if (this.cursor == null) return;
      }
      // a long dropout, a sleeping phone, or the drifter's clock was set
      const at = this.position();
      if (at < this.edge(this.unit) - LIVE_MAX_BEHIND_S || this.cursor > latest + 1) {
        const target = this.liveTarget(this.unit);
        if (Math.abs(target - at) > 1) { this.flush(); this.cursor = target; }
      }
    }
    const queued = this.pieces.length ? this.next - now : 0;
    if (queued >= QUEUE_S) return;
    const atEnd = latest == null || this.cursor >= latest - 0.01;  // nothing there (yet)
    const t = performance.now() / 1000;
    if ((atEnd || this.error) && t - this.lastFetch < LIVE_POLL_S) return;
    this.lastFetch = t;
    this.fetchPiece(this.cursor, this.live ? 10 : queued < 1 ? 2 : 4);
  }

  fetchPiece(start, seconds) {
    const gen = this.gen, unit = this.unit;
    this.busy = true;
    fetch(`/api/audio/${encodeURIComponent(unit)}?start=${start}&end=${start + seconds}`)
      .then(r => r.ok ? r.arrayBuffer() : Promise.reject(new Error(r.statusText)))
      .then(buf => {
        const m = unpackAudio(buf);
        if (gen !== this.gen) return;
        this.noteLatest(unit, m.latest);
        this.error = null;
        if (m.pcm.length) this.queue(m);
        this.cursor = m.end;
      })
      .catch(e => { if (gen === this.gen) this.error = e.message; })  // tried again on the next round
      .finally(() => { if (gen === this.gen) { this.busy = false; if (!this.error) this.pump(); } });
  }

  queue(m) {
    const ctx = this.ctx, rate = ctx.sampleRate;
    const buf = ctx.createBuffer(1, m.pcm.length, m.fs), x = buf.getChannelData(0);
    for (let i = 0; i < x.length; i++) x[i] = m.pcm[i] / 32768;
    const first = !this.out;
    if (first) {
      this.out = ctx.createGain();
      this.out.connect(this.master);
    }
    if (first || this.next < ctx.currentTime + 0.01) {
      if (!first) this.stalls++;
      const wait = !first && this.live ? LIVE_REFILL_S : 0.06;
      this.next = Math.ceil((ctx.currentTime + wait) * rate) / rate;  // on a sample
    }
    if (first) {
      this.out.gain.setValueAtTime(0, this.next);
      this.out.gain.linearRampToValueAtTime(1, this.next + FADE_S);
    }
    const src = ctx.createBufferSource();
    src.buffer = buf;
    src.connect(this.out);
    src.start(this.next);
    const c0 = this.next;
    this.next = c0 + buf.duration;
    this.pieces.push({ src, c0, c1: this.next, t0: m.start, t1: m.end, valid: m.valid });
    const heard = this.heardAt();
    while (this.pieces.length > 1 && this.pieces[1].c0 < heard) this.pieces.shift();
  }
}

// The buttons, scrubber and status line over the spectrograms.
class Transport {
  constructor(view, root) {
    const $ = c => root.querySelector(c);
    this.view = view; this.player = view.player;
    this.play = $(".tplay"); this.scrub = $(".tscrub"); this.liveBtn = $(".tlive"); this.text = $(".ttext");
    this.scrubbing = false;
    this.play.addEventListener("click", () => view.togglePlay());
    $(".tback").addEventListener("click", () => view.skipBack(10));
    this.liveBtn.addEventListener("click", () => view.goLive());
    const vol = $(".tvol");
    vol.value = String(this.player.volume);
    vol.addEventListener("input", () => this.player.setVolume(Number(vol.value)));
    this.scrub.addEventListener("input", () => { this.scrubbing = true; view.scrubTo(this.scrubTime()); });
    this.scrub.addEventListener("change", () => {
      this.scrubbing = false;
      if (Number(this.scrub.value) >= Number(this.scrub.max)) view.goLive();
      else view.scrubTo(this.scrubTime(), true);
    });
    for (const ev of ["pointerup", "pointercancel", "blur"]) {  // let go without a change
      this.scrub.addEventListener(ev, () => setTimeout(() => { this.scrubbing = false; }));
    }
  }

  scrubTime() { return this.view.serverNow() - (Number(this.scrub.max) - Number(this.scrub.value)); }

  ago(t) {
    const s = Math.max(0, this.view.serverNow() - t);
    return s < 90 ? `${Math.round(s)} s` : `${Math.round(s / 60)} min`;
  }

  set(el, key, value) { if (el[key] !== value) el[key] = value; }  // leave the page alone if nothing changed

  statusText() {
    const p = this.player, v = this.view;
    if (this.scrubbing) return `${clockTime(this.scrubTime())}, ${this.ago(this.scrubTime())} ago`;
    if (!p.unit) return "Press Listen on a drifter, or click a sound to hear it";
    const who = `Drifter ${p.unit}${v.simulated(p.unit) ? " (simulated)" : ""}`, at = p.position(), state = p.state();
    if (state === "paused") return p.live || at == null ? `${who} · paused` : `${who} · paused at ${clockTime(at)}`;
    if (p.error) return `${who} · no answer from the base station, retrying…`;
    if (p.ctx.state !== "running") return `${who} · the browser is holding the sound back: press Pause, then Play`;
    if (p.live) {
      if (state === "waiting") return v.isDown(p.unit) ? `${who} · no radio link: waiting for audio` : `${who} · waiting for audio…`;
      return `${who} · live, ${this.ago(at)} behind` + (state === "silence" ? " · dropout" : "");
    }
    return `${who} · ${at == null ? "" : `${clockTime(at)}, ${this.ago(at)} ago`}` +
      (state === "silence" ? " · no audio received here" : state !== "waiting" ? "" :
        p.latest(p.unit) == null ? " · nothing received from it yet" : at >= p.latest(p.unit) - 0.05 ? " · no audio received after this" : " · loading…");
  }

  update() {  // every frame
    const p = this.player, v = this.view;
    this.set(this.play, "textContent", p.playing ? "❚❚ Pause" : "► Play");
    const live = v.allLive();
    this.set(this.liveBtn, "textContent", live ? "● Live" : "Return to live ▸");
    this.set(this.liveBtn, "className", live ? "tlive on" : "tlive primary");
    if (!this.scrubbing) {
      const max = Math.round(v.cfg.history_s), at = v.scrubPosition();
      this.set(this.scrub, "max", String(max));
      this.set(this.scrub, "value", String(Math.max(0, Math.min(max, Math.round(at == null ? max : max - (v.serverNow() - at))))));
      this.set(this.scrub, "ariaValueText", live ? "live" : `${this.ago(at)} ago`);
    }
    this.set(this.text, "textContent", this.statusText());
  }
}
