// Sounds picked out on the real-time listening page (listen.html): drawing a box around one, changing it, and
// the "Detected sounds" list under the spectrograms. Needs common.js and spectro.js.
//
// The list is the base station's (tdoa/base/sounds.py, /api/sounds), so every browser shows the same; the
// spectrograms' status messages say when it has changed. "Localize" looks for the sound on the other drifters and
// works out where it was made: each match is drawn as a dashed box on that drifter's row, shifted by its delay.

const GRADE_COLOUR = { good: "#4be37a", fair: "#ffd23f", poor: "#ff6b5e" };
const BOX_COLOUR = "#ffffff";
const EDGE_PX = { mouse: 7, touch: 20, pen: 10 };  // how close to a box's edge takes hold of it
const MIN_BOX_PX = 6;                              // a smaller drawing was a slip
const SHOW_SPAN = [5, 10];                         // showing a sound zooms to about 8 x its length, within these (s)

class SoundList {
  constructor(view, listEl, emptyEl, msgEl, selectBtn) {
    this.view = view; this.listEl = listEl; this.emptyEl = emptyEl; this.msgEl = msgEl; this.selectBtn = selectBtn;
    this.sounds = []; this.rev = null; this.loading = false;
    this.selected = null;      // a sound's id
    this.draft = null;         // {id (null: a new one), unit, t0, t1, f_low, f_high}: being drawn or changed
    this.busy = new Map();     // id -> "Localizing…", "Saving…"
    this.selecting = false;    // a drag draws a box (else: Shift- or Ctrl-drag does)
    this.wanted = Number(new URLSearchParams(location.search).get("sound")) || null;  // from the map page
    view.sounds = this;
    selectBtn.addEventListener("click", () => this.setSelecting(!this.selecting));
    listEl.addEventListener("click", e => {
      const li = e.target.closest("li[data-id]"), b = e.target.closest("button[data-do]");
      if (!li || !b) return;
      const id = Number(li.dataset.id);
      if (b.dataset.do === "show") this.show(id);
      else if (b.dataset.do === "localize") this.localize(id);
      else if (b.dataset.do === "remove") this.remove(id);
    });
    document.addEventListener("keydown", e => {
      if (e.key !== "Escape") return;
      if (this.selecting) this.setSelecting(false); else this.select(null);
    });
  }

  get(id) { return this.sounds.find(s => s.id === id); }

  setSelecting(on) {
    this.selecting = on;
    this.selectBtn.setAttribute("aria-pressed", String(on));
    this.selectBtn.classList.toggle("primary", on);
    this.selectBtn.textContent = on ? "▭ Drag a box on it…" : "▭ Select a sound";
    this.view.root.classList.toggle("selecting", on);
  }

  say(text, cls = "err") { this.msgEl.textContent = text; this.msgEl.className = `msg ${text ? cls : ""}`; }

  // --- the base station's list ----------------------------------------------------------------------

  async sync(rev) {  // from the status messages
    if (rev === this.rev || this.loading) return;
    this.loading = true;
    try {
      const r = await api("/api/sounds");
      this.rev = r.rev; this.sounds = r.sounds;
      if (this.selected != null && !this.get(this.selected)) this.selected = null;
      this.render();
      if (this.wanted != null) {
        const id = this.wanted;
        this.wanted = null;
        if (this.get(id)) this.show(id); else this.say(`Sound ${id} is no longer in the list.`);
      }
    } catch { /* asked again with the next status */ }
    this.loading = false;
  }

  update(s) {  // an answer about one of them
    const i = this.sounds.findIndex(x => x.id === s.id);
    if (i >= 0) this.sounds[i] = s; else this.sounds.push(s);
    this.sounds.sort((a, b) => b.t0 - a.t0);
    this.render();
  }

  async request(id, what, fn) {
    this.busy.set(id, what);
    this.say("");
    this.render();
    try { return await fn(); } catch (e) { this.say(id == null ? e.message : `Sound ${id}: ${e.message}`); return null; } finally {
      this.busy.delete(id);
      this.render();
    }
  }

  async add(box) {
    const s = await this.request(null, "Saving…", () => api("/api/sounds", { body: box }));
    if (!s) return;
    this.selected = s.id;
    this.update(s);
  }

  async change(id, box) {
    const old = this.get(id);
    const s = await this.request(id, "Saving…", () => api(`/api/sounds/${id}`, { method: "PUT", body: box }));
    if (!s) return;
    this.update(s);
    if (old.localized) await this.localize(id);  // see at once whether the new box does better
  }

  async localize(id) {
    this.selected = id;
    const s = await this.request(id, "Localizing…", () => api(`/api/sounds/${id}/localize`, { method: "POST" }));
    if (s) this.update(s);
  }

  async remove(id) {
    if (this.get(id)?.localized && !confirm(`Remove sound ${id} and its localization?`)) return;
    const r = await this.request(id, "Removing…", () => api(`/api/sounds/${id}`, { method: "DELETE" }));
    if (!r) return;
    this.sounds = this.sounds.filter(s => s.id !== id);
    if (this.selected === id) this.selected = null;
    this.render();
  }

  // --- the list on the page ------------------------------------------------------------------------------

  select(id) {
    if (id === this.selected) return;
    this.selected = id;
    this.render();
  }

  show(id) {  // scroll the spectrograms back to it
    const s = this.get(id);
    if (!s) return;
    this.select(id);
    const v = this.view;
    v.root.scrollIntoView({ behavior: "smooth", block: "start" });
    if (!s.audio) return this.say(`Sound ${id} is no longer in the base station's memory (the last hour, since it last started): it can't be shown or changed.`, "warned");
    this.say("");
    v.showBox(s, Math.max(SHOW_SPAN[0], Math.min(SHOW_SPAN[1], 8 * (s.t1 - s.t0))));
  }

  item(s) {
    const busy = this.busy.get(s.id), m = s.matches, w = s.where;
    const matches = m.map(x => x.status === "ok"
      ? `<span class="match ${x.grade}" title="${esc(`${x.delay_s >= 0 ? "+" : ""}${(1000 * x.delay_s).toFixed(1)} ms, correlation ${x.peak.toFixed(2)}`)}">drifter ${esc(x.unit)}: ${esc(x.grade)}</span>`
      : `<span class="match none">drifter ${esc(x.unit)}: ${esc(x.status)}</span>`).join(" ");
    const map = w && w.kind !== "none" ? `<a class="button" href="/map?sound=${s.id}">${w.kind === "fix" ? "View on map" : w.kind === "bearing" ? "View direction on map" : "View on map (no fix)"}</a>` : "";
    return `<li data-id="${s.id}" class="${s.id === this.selected ? "sel" : ""}">
      <button class="sound-show" data-do="show" ${s.id === this.selected ? `aria-current="true"` : ""}><b>${soundName(s)}</b> ${soundBoxText(s)}</button>
      ${s.simulated ? `<span class="badge sim">Simulated</span>` : ""}
      <div class="sound-where">${busy ? `<span class="dim">${esc(busy)}</span>` : w ? whereText(w) : `<span class="dim">Not localized yet</span>`}</div>
      ${matches && !busy ? `<div class="sound-matches">${matches}</div>` : ""}
      <div class="sound-do">
        <button data-do="localize" class="${s.localized ? "" : "primary"}" ${busy || !s.audio ? "disabled" : ""}>${s.localized ? "Localize again" : "Localize"}</button>
        ${map}
        <button data-do="remove" class="danger" ${busy ? "disabled" : ""} aria-label="Remove sound ${s.id}">Remove</button>
      </div></li>`;
  }

  render() {
    this.emptyEl.hidden = this.sounds.length > 0;
    const focus = document.activeElement?.closest?.("li[data-id]")?.dataset.id, what = document.activeElement?.dataset?.do;
    this.listEl.innerHTML = this.sounds.map(s => this.item(s)).join("");
    if (focus && what) this.listEl.querySelector(`li[data-id="${focus}"] [data-do="${what}"]`)?.focus({ preventScroll: true });
    const s = this.get(this.selected);
    for (const d of this.view.drifters.values()) d.el.classList.toggle("editing", !!s && s.unit === d.unit && s.audio);
  }

  // --- on the spectrograms ----------------------------------------------------------------------------------

  // what is drawn on a drifter's row: [{box, sound, match}], the selected sound's last (on top)
  boxesOn(d) {
    const out = [];
    for (const s of this.sounds) {
      if (s.simulated !== !!d.sim || !s.audio) continue;
      const b = this.draft?.id === s.id ? this.draft : s;
      if (s.unit === d.unit) out.push({ box: b, sound: s });
      if (this.draft?.id === s.id) continue;  // its matches were for the old box
      const m = s.matches.find(x => x.unit === d.unit && x.status === "ok");
      if (m) out.push({ box: { t0: s.t0 + m.delay_s, t1: s.t1 + m.delay_s, f_low: s.f_low, f_high: s.f_high }, sound: s, match: m });
    }
    if (this.draft && this.draft.id == null && this.draft.unit === d.unit) out.push({ box: this.draft, sound: null });
    return out.sort((a, b) => (a.sound?.id === this.selected) - (b.sound?.id === this.selected));
  }

  draw(d, ctx) {
    for (const { box, sound, match } of this.boxesOn(d)) {
      const r = d.rect(box);
      if (r.x1 < d.geo.G - 20 || r.x0 > d.geo.G + d.geo.iw + 20) continue;
      const sel = !sound || sound.id === this.selected, w = Math.max(2, r.x1 - r.x0), h = r.y1 - r.y0;
      ctx.save();
      ctx.globalAlpha = sel ? 1 : 0.65;
      ctx.setLineDash(match ? [5, 4] : []);
      ctx.lineWidth = (sel ? 2 : 1.25) + 2; ctx.strokeStyle = "rgba(0, 0, 0, .55)"; ctx.strokeRect(r.x0, r.y0, w, h);
      ctx.lineWidth = sel ? 2 : 1.25; ctx.strokeStyle = match ? GRADE_COLOUR[match.grade] : BOX_COLOUR; ctx.strokeRect(r.x0, r.y0, w, h);
      ctx.setLineDash([]);
      if (sound) {
        const text = match ? `${sound.id} · ${match.grade}` : String(sound.id);
        ctx.font = "600 12px system-ui, sans-serif"; ctx.textAlign = "left"; ctx.textBaseline = "top";
        const tw = ctx.measureText(text).width + 8, tx = Math.min(r.x1 + 3, d.geo.G + d.geo.iw - tw), ty = Math.max(1, Math.min(d.geo.H - 17, r.y0));
        ctx.fillStyle = "rgba(0, 0, 0, .7)"; ctx.fillRect(tx, ty, tw, 16);
        ctx.fillStyle = match ? GRADE_COLOUR[match.grade] : BOX_COLOUR; ctx.fillText(text, tx + 4, ty + 2);
      }
      if (sound && sel && !match) {  // handles
        ctx.fillStyle = BOX_COLOUR; ctx.strokeStyle = "rgba(0, 0, 0, .7)"; ctx.lineWidth = 1;
        for (const [x, y] of [[r.x0, r.y0], [r.x1, r.y0], [r.x0, r.y1], [r.x1, r.y1]]) {
          ctx.fillRect(x - 4, y - 4, 8, 8); ctx.strokeRect(x - 4, y - 4, 8, 8);
        }
      }
      ctx.restore();
    }
  }

  // which part of the selected sound's box is at (x, y): {l, r, t, b} edges, or {move}; null: none of it
  grip(d, x, y, pointer) {
    const s = this.get(this.selected);
    if (!s || !s.audio || s.unit !== d.unit || s.simulated !== !!d.sim || this.busy.has(s.id)) return null;
    const r = d.rect(s), tol = EDGE_PX[pointer] || EDGE_PX.mouse;
    if (x < r.x0 - tol || x > r.x1 + tol || y < r.y0 - tol || y > r.y1 + tol) return null;
    const tx = Math.min(tol, (r.x1 - r.x0) / 3), ty = Math.min(tol, (r.y1 - r.y0) / 3);  // inside, leave a middle to move it by
    const g = { l: x < r.x0 + tx, r: x > r.x1 - tx, t: y < r.y0 + ty, b: y > r.y1 - ty };
    return g.l || g.r || g.t || g.b ? g : { move: true };
  }

  cursor(d, x, y) {
    const g = this.grip(d, x, y, "mouse");
    if (this.selecting) return "crosshair";
    if (!g) return "";
    if (g.move) return "move";
    if ((g.l && g.t) || (g.r && g.b)) return "nwse-resize";
    if ((g.r && g.t) || (g.l && g.b)) return "nesw-resize";
    return g.l || g.r ? "ew-resize" : "ns-resize";
  }

  // a press on drifter d's spectrogram at (x, y): {move(x, y), end(cancelled)} if it draws or changes a box
  press(d, x, y, e) {
    if (x < d.geo.G) return null;
    const drawing = this.selecting || e.shiftKey || e.ctrlKey;
    const g = drawing ? null : this.grip(d, x, y, e.pointerType);
    if (!drawing && !g) return null;
    this.view.hold();  // the spectrogram stands still under the pointer
    const s = g ? this.get(this.selected) : null;
    const start = { t: d.timeAt(x), f: d.freqAt(y) }, from = s && { t0: s.t0, t1: s.t1, f_low: s.f_low, f_high: s.f_high };
    let moved = false;
    return {
      move: (px, py) => {
        if (!moved && Math.hypot(px - x, py - y) < CLICK_PX) return;
        moved = true;
        const t = d.timeAt(px), f = d.freqAt(py);
        if (!g) {
          this.draft = { id: null, unit: d.unit, t0: Math.min(start.t, t), t1: Math.max(start.t, t), f_low: Math.min(start.f, f), f_high: Math.max(start.f, f) };
          return;
        }
        const b = { ...from }, dt = t - start.t, df = f - start.f;
        if (g.move) {
          const up = Math.max(-b.f_low, df);
          b.t0 += dt; b.t1 += dt; b.f_low += up; b.f_high += up;
        }
        if (g.l) b.t0 = Math.min(b.t0 + dt, b.t1 - 0.02);
        if (g.r) b.t1 = Math.max(b.t1 + dt, b.t0 + 0.02);
        if (g.b) b.f_low = Math.max(0, Math.min(b.f_low + df, b.f_high - 5));
        if (g.t) b.f_high = Math.max(b.f_high + df, b.f_low + 5);
        this.draft = { id: s.id, unit: s.unit, ...b };
      },
      end: async cancelled => {  // false: it was only a click
        const b = this.draft;
        if (cancelled || !moved || !b) { this.draft = null; return !cancelled && !moved ? false : true; }
        const r = d.rect(b), box = { unit: b.unit, t0: b.t0, t1: b.t1, f_low: b.f_low, f_high: b.f_high };
        if (b.id != null) await this.change(b.id, box);
        else if (r.x1 - r.x0 >= MIN_BOX_PX && r.y1 - r.y0 >= MIN_BOX_PX) {
          this.setSelecting(false);
          await this.add(box);
        }
        if (this.draft === b) this.draft = null;
        return true;
      },
    };
  }

  click(d, x, y) {  // also plays from there: select the sound it is on, if any
    const on = this.boxesOn(d).reverse().find(({ box }) => {
      const r = d.rect(box);
      return x >= r.x0 - 4 && x <= r.x1 + 4 && y >= r.y0 - 4 && y <= r.y1 + 4;
    });
    this.select(on?.sound ? on.sound.id : null);
  }
}
