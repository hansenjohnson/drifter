// Shared by the home page (index.html), a drifter's page (unit.html), the system configuration (config.html),
// the map (map.html) and real-time listening (listen.html).

const STATE_TEXT = { ok: "Connected", warn: "Connected: check", down: "No link" };

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function ago(s) {
  if (s == null) return "never";
  if (s < 2) return "just now";
  if (s < 90) return `${Math.round(s)} s ago`;
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  return `${(s / 3600).toFixed(1)} h ago`;
}

function duration(s) {
  if (s == null) return "-";
  if (s < 3600) return `${Math.round(s / 60)} min`;
  if (s < 172800) return `${(s / 3600).toFixed(1)} h`;
  return `${(s / 86400).toFixed(1)} days`;
}

function distance(m) {
  return m < 1000 ? `${m} m` : `${(m / 1000).toFixed(m < 10000 ? 2 : 1)} km`;
}

// a drifter's hydrophone gain setting (0-104, ADC_GAIN) in dB
function gainDb(g) {
  const db = g / 2 - 12;
  return `${db >= 0 ? "+" : ""}${db.toFixed(1)} dB`;
}

function compass(deg) {
  return ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][Math.round(deg / 45) % 8];
}

// the base station's own GPS and clock, for the page header
function baseGpsText(b) {
  const g = b.gps, c = b.clock;
  const parts = [];
  if (g) parts.push(g.mode >= 2 ? `GPS ${g.mode}D fix${g.sats ? ` (${g.sats[0]} sats)` : ""}` : "GPS: no fix");
  else parts.push("no GPS");
  if (c) parts.push(c.locked ? "clock PPS-locked" : c.leap === "Normal" ? `clock from ${c.ref === "PPS" ? "PPS" : "network"}` : "clock not set");
  return parts.join(", ");
}

// a GPS fix as HTML: "3D fix, 9/12 satellites" (`brief`: "3D fix, 9 sats")
function fixText(g, brief = false) {
  const fix = g.mode >= 2 ? `<span class="good">${g.mode}D fix</span>` : `<span class="warned">no fix</span>`;
  return fix + (!g.sats ? "" : brief ? `, ${g.sats[0]} sats` : `, ${g.sats[0]}/${g.sats[1]} satellites`);
}

// a chrony clock (a drifter's summary or the base station's) as HTML
function clockText(c) {
  return c.locked ? `<span class="good">GPS (PPS) locked</span>` :
    c.leap === "Normal" ? `<span class="warned">network time</span> <span class="dim">(not GPS)</span>` : `<span class="bad">not set</span>`;
}

function piText(p) {
  const flags = p.throttled && p.throttled !== "0x0" ? ` <span class="bad">power flags ${esc(p.throttled)}</span>` : "";
  return [p.temp != null ? `${p.temp.toFixed(0)} °C` : null, p.volts != null ? `${p.volts.toFixed(2)} V core` : null]
    .filter(Boolean).join(", ") + flags;
}

async function api(path, opts = {}) {
  const r = await fetch(path, opts.body === undefined ? opts : {
    ...opts, method: opts.method || "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(opts.body),
  });
  let data = null;
  try { data = await r.json(); } catch { /* not json */ }
  if (!r.ok) throw new Error((data && data.detail) || `${r.status} ${r.statusText}`);
  return data;
}

// [label, html] rows describing a drifter, from /api/units summaries; `full` adds the detail rows
function unitRows(u, full) {
  const rows = [];
  const a = u.audio, l = u.link, g = u.gps, c = u.clock, p = u.pi || {}, r = u.radio || {}, st = u.storage || {};

  if (a) {
    const loss = 100 * a.loss;
    rows.push(["Audio", `${a.pkt_s.toFixed(0)} pkt/s, <span class="${loss > 5 ? "bad" : loss > 1 ? "warned" : ""}">${loss.toFixed(1)}% lost</span>` +
      (a.latency_ms != null ? `, ${(a.latency_ms / 1000).toFixed(1)} s behind` : "")]);
  } else {
    rows.push(["Audio", `<span class="bad">none</span>`]);
  }
  if (l) {
    const rssi = l.rssi;
    const cls = rssi == null ? "" : rssi >= -70 ? "good" : rssi >= -82 ? "warned" : "bad";
    let txt = rssi != null ? `<span class="${cls}">${rssi} dBm</span>` : "-";
    if (l.snr != null) txt += `, SNR ${l.snr} dB`;
    if (full) {
      txt += `<br><span class="dim">${l.frames} frames/s, ${l.fec_recovered} repaired, ${l.lost} lost` +
        (l.raw_loss != null ? `, ${(100 * l.raw_loss).toFixed(0)}% lost on air` : "") + `</span>`;
    }
    rows.push(["Signal", txt]);
  } else if (full) {
    rows.push(["Signal", `<span class="dim">no radio statistics</span>`]);
  }
  rows.push(["Recording", `<span class="${st.ok ? "" : "bad"}">${esc(st.text || "-")}</span>` +
    (u.rec && full ? ` <span class="dim">(file ${u.rec.file}${u.rec.xruns ? `, ${u.rec.xruns} overruns` : ""})</span>` : "")]);
  if (g) {
    const pos = g.lat != null ? `<br><span class="dim">${g.lat.toFixed(5)}, ${g.lon.toFixed(5)}</span>` : "";
    rows.push(["GPS", fixText(g) + pos]);
    if (u.from_base) rows.push(["From base", `${distance(u.from_base.m)} ${compass(u.from_base.bearing)} <span class="dim">(${u.from_base.bearing}°)</span>`]);
  } else {
    rows.push(["GPS", "-"]);
  }
  if (c) rows.push(["Clock", clockText(c)]);
  if (p.temp != null || p.volts != null) rows.push(["Pi", piText(p)]);
  if (r.ch != null) rows.push(["Radio", `channel ${r.ch}, power ${esc(r.power)}` + (full && r.fec ? `, FEC ${r.fec[0]}/${r.fec[1]}` : "")]);
  if (u.test) rows.push(["Test calls", esc(u.test.call)]);
  rows.push(["Wi-Fi", u.ssh == null ? `<span class="dim">checking…</span>` :
    u.ssh.ok ? `<span class="good">reachable</span> <span class="dim">(settings work)</span>` :
      `<span class="dim">not reachable (settings unavailable)</span>`]);
  if (full) {
    rows.push(["Up", duration(u.uptime)]);
    rows.push(["Code", esc(u.version || "-")]);
  }
  return rows;
}

// the few rows of a drifter's card on the home page; a drifter that is down shows its last known
// recording state and fix (the card dims them), but no uptime
function briefRows(u) {
  const st = u.storage || {};
  return [
    ["Recording", `<span class="${st.ok ? "" : "bad"}">${esc(st.text || "-")}</span>`],
    ["GPS", u.gps ? fixText(u.gps, true) : "-"],
    ["Up", u.state === "down" || u.uptime == null ? "-" : duration(u.uptime)],
  ];
}

// the base station's status, from /api/base
function baseRows(b) {
  const r = b.radio, p = b.pi || {};
  const rows = [
    ["Network", esc([b.host, ...(b.ips || [])].filter(Boolean).join(" · ") || "-")],
    ["Radio", r ? `listening on channel ${esc(r.ch)}` : `<span class="bad">no radio adapter</span>`],
    ["GPS", b.gps ? fixText(b.gps) : `<span class="dim">no GPS</span>`],
  ];
  if (b.clock) rows.push(["Clock", clockText(b.clock)]);
  if (b.disk_gb != null) rows.push(["Storage", `${b.disk_gb} GB free`]);
  if (p.temp != null || p.volts != null) rows.push(["Pi", piText(p)]);
  rows.push(["Up", duration(b.up)]);
  rows.push(["Code", esc(b.version || "-")]);
  return rows;
}

function kv(rows) {
  return `<dl class="kv">${rows.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${v}</dd>`).join("")}</dl>`;
}

function headerLine(u) {
  return `<span class="badge ${u.state}">${STATE_TEXT[u.state]}</span>`;
}

function problemsList(u) {
  return u.problems.length ? `<ul class="problems">${u.problems.map(p => `<li>${esc(p)}</li>`).join("")}</ul>` : "";
}

// poll fn every `ms`, and show a banner if the base station stops answering
function poll(fn, ms, banner) {
  let failing = false;
  const tick = async () => {
    try {
      await fn();
      if (failing && banner) banner.hidden = true;
      failing = false;
    } catch (e) {
      failing = true;
      if (banner) { banner.hidden = false; banner.textContent = `Base station not answering (${e.message}); retrying…`; }
    }
    setTimeout(tick, ms);
  };
  tick();
}

// --- sounds picked out on the listening page (/api/sounds), as the listening page and the map show them ---

function soundName(s) { return `Sound ${s.id}`; }

function soundBoxText(s) {
  const t = new Date(1000 * s.t0).toLocaleTimeString([], { hour12: false }), d = s.t1 - s.t0;
  return `drifter ${esc(s.unit)} · ${t} · ${d < 1 ? `${Math.round(1000 * d)} ms` : `${d.toFixed(1)} s`} · ${Math.round(s.f_low)}–${Math.round(s.f_high)} Hz`;
}

function metres(m) { return m < 10 ? `${m.toFixed(1)} m` : m < 1000 ? `${Math.round(m)} m` : `${(m / 1000).toFixed(1)} km`; }

// where a sound came from, as HTML: `w` is its `where` (tdoa/base/sounds.py _result)
function whereText(w) {
  const heard = `Heard on drifters ${w.units.map(esc).join(", ")}`;
  if (w.kind === "fix") {
    return `<b class="good">Located</b> at ${w.lat.toFixed(5)}, ${w.lon.toFixed(5)}, ±${metres(w.semi_major_m)} × ${metres(w.semi_minor_m)} (95%)` +
      (w.speed_shift_m >= 1 ? ` <span class="${w.speed_shift_m > 2 * w.semi_major_m ? "warned" : "dim"}">· a sound speed ${Math.round(w.speed_tol)} m/s off would move it ${metres(w.speed_shift_m)}</span>` : "") +
      (w.ambiguous ? ` <span class="warned">· another position fits as well</span>` : "") +
      (w.dof === 0 ? ` <span class="dim">· 3 drifters: nothing to check it against</span>` : "") +
      (w.truth_m != null ? ` <span class="dim">· ${metres(w.truth_m)} from where it was simulated</span>` : "");
  }
  if (w.kind === "bearing") {
    return `<b class="warned">Direction only</b>: ${Math.round(w.bearing_deg)}° (${compass(w.bearing_deg)}) ± ${Math.max(1, Math.round(w.bearing_sigma_deg))}° from the drifters; too far, or too uncertain, for a distance`;
  }
  if (w.kind === "curve") return `<b class="warned">No position</b>: ${heard.toLowerCase()} only, so it was somewhere along a curve. It takes 3.`;
  const dropped = Object.entries(w.dropped || {}).map(([u, why]) => `drifter ${esc(u)}: ${esc(why)}`).join(", ");
  return `<b class="bad">Could not be located</b>: ${esc(w.reason || "unknown")}${dropped ? ` <span class="dim">(${dropped})</span>` : ""}`;
}
