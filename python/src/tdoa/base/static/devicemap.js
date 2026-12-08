// The map of the base station and the drifters, shared by the map page (map.html) and the home page's
// mini-map (index.html). Needs common.js. Load it after app.css: COLORS come from its variables.
//
// The base maps come from the base station itself (map-setup.sh: a street map of Protomaps vector tiles
// cut from OpenStreetMap, NOAA's nautical chart as raster tiles, the MapLibre library, fonts and icons),
// so the map works with no internet. createDeviceMap builds them all into the one style; choosing one
// (setBasemap) just shows its layers and hides the others, so the overlays stay as they are.
//
// Everything drawn over the base map is an OVERLAY: one GeoJSON source of point features, plus the
// layers that draw them. Each feature's properties say what it is and what the pointer does:
//   kind   "base", "drifter" (later: "localization", ...)
//   name   shown next to it and in the tooltip
//   tip    tooltip HTML on hover
//   href   (optional) clicking it opens this page
// Localizations will be one more overlay (with their own source, layers and properties).

const PAGE_DARK = matchMedia("(prefers-color-scheme: dark)").matches;  // the page's theme
const BASEMAP_KEY = "drifter.map.basemap";  // the chosen base map, shared by both maps
const cssVar = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const COLORS = { ok: cssVar("--ok"), warn: cssVar("--warn"), down: cssVar("--bad"), base: cssVar("--accent") };
const FONT = ["Noto Sans Medium"];
const EMPTY = { type: "FeatureCollection", features: [] };

// a dot with a letter or number in it, then the name under it; one set per kind, drifters drawn last
// so they sit on top of the base station (they are what you click)
function dotLayers(id, filter) {
  return [
    { id: `${id}-dot`, type: "circle", filter, paint: {
        "circle-radius": ["match", ["get", "kind"], "base", 11, 13],
        "circle-color": ["get", "color"],
        "circle-opacity": ["case", ["get", "stale"], 0.45, 1],
        "circle-stroke-width": 2.5,
        "circle-stroke-color": "#ffffff" } },
    { id: `${id}-short`, type: "symbol", filter, layout: {
        "text-field": ["get", "short"], "text-font": FONT, "text-size": 13,
        "text-allow-overlap": true, "text-ignore-placement": true },
      paint: { "text-color": "#ffffff" } },
  ];
}

const OVERLAYS = {
  devices: {
    layers: [
      ...dotLayers("base", ["==", ["get", "kind"], "base"]),
      ...dotLayers("drifters", ["==", ["get", "kind"], "drifter"]),
      { id: "devices-name", type: "symbol", layout: {  // names: a drifter's wins when they collide
          "text-field": ["get", "name"], "text-font": FONT, "text-size": 13, "symbol-sort-key": ["-", 1, ["get", "z"]],
          "text-anchor": "top", "text-offset": [0, 1.25], "text-optional": true },
        paint: { "text-color": "#14181d", "text-halo-color": "#ffffff", "text-halo-width": 1.6 } },
    ],
    interactive: ["base-dot", "drifters-dot", "drifters-short"],
  },
};

// --- the devices, as GeoJSON features ---------------------------------------------------------

function hasFix(g) { return g && g.mode >= 2 && g.lat != null && g.lon != null; }

// base: /api/base, units: /api/units' list (either may still be null)
function deviceFeatures(base, units) {
  const f = [];
  if (base && hasFix(base.gps)) {
    const g = base.gps;
    f.push(point(g, { kind: "base", z: 0, name: "Base station", short: "B", color: COLORS.base, stale: false,
      tip: `<b>Base station</b><br>${g.lat.toFixed(5)}, ${g.lon.toFixed(5)}` }));
  }
  for (const u of units || []) {
    if (!hasFix(u.gps)) continue;
    const g = u.gps;
    const heard = u.heard_age == null ? "never heard" : `heard ${ago(u.heard_age)}`;
    f.push(point(g, { kind: "drifter", z: 1, unit: u.unit, name: `Drifter ${u.unit}`, short: u.unit,
      color: COLORS[u.state] || COLORS.down, stale: u.state === "down",
      href: `/unit/${encodeURIComponent(u.unit)}`,
      tip: `<b>Drifter ${esc(u.unit)}</b> ${headerLine(u)}<br>${heard}` +
        (u.state === "down" ? " <span class=\"dim\">(last known position)</span>" : "") +
        (u.from_base ? `<br>${distance(u.from_base.m)} ${compass(u.from_base.bearing)} of the base station` : "") +
        `<br><span class="dim">Click for its page</span>` }));
  }
  return f;
}

function point(g, props) {
  return { type: "Feature", geometry: { type: "Point", coordinates: [g.lon, g.lat] }, properties: props };
}

// --- the map --------------------------------------------------------------------------------------

function loadScript(src) {
  return new Promise((ok, fail) => {
    const s = document.createElement("script");
    s.src = src; s.onload = ok; s.onerror = () => fail(new Error(`could not load ${src}`));
    document.head.appendChild(s);
  });
}

// The map in `container`, from /api/map's answer `m` (which must have assets). Resolves once the map has
// loaded and the overlays are on it, showing the saved base map, to
//   { map, basemaps: [{id, label, note, available, dark, layers}], area, darkMap }.
// `options` go to maplibregl.Map (e.g. interactive: false for the mini-map).
async function createDeviceMap(container, m, options = {}) {
  const A = "/map-data/assets/";
  const link = document.createElement("link");
  link.rel = "stylesheet"; link.href = A + m.assets.maplibre_css;
  document.head.appendChild(link);
  await loadScript(A + m.assets.maplibre_js);
  await loadScript(A + m.assets.pmtiles_js);
  await loadScript(A + m.assets.basemaps_js);

  const origin = location.origin;
  const flavor = PAGE_DARK ? "dark" : "light";
  maplibregl.addProtocol("pmtiles", new pmtiles.Protocol().tile);
  const style = { version: 8, glyphs: `${origin}${A}fonts/{fontstack}/{range}.pbf`, sources: {},
    layers: [{ id: "bg", type: "background", paint: { "background-color": "#e9edf1" } }] };
  const choices = [  // (`basemaps` is the Protomaps library)
    { id: "street", label: "Street map", dark: true, available: !!m.tiles, note: m.tiles ? "" : "not downloaded",
      layers: m.tiles ? basemaps.layers("protomaps", basemaps.namedFlavor(flavor), { lang: "en" }) : [] },
    { id: "chart", label: "Nautical chart", dark: false, available: !!m.chart,
      note: m.chart ? `NOAA${m.chart.date ? ", " + m.chart.date : ""}` : "not downloaded",
      layers: m.chart ? [{ id: "chart", type: "raster", source: "chart" }] : [] },
  ];
  if (m.tiles) {
    style.sprite = `${origin}${A}sprites/v4/${flavor}`;
    style.sources.protomaps = { type: "vector", url: `pmtiles://${origin}${m.tiles}`,
      attribution: '<a href="https://protomaps.com">Protomaps</a> © <a href="https://openstreetmap.org/copyright">OpenStreetMap</a>' };
  }
  if (m.chart) {
    style.sources.chart = { type: "raster", url: `pmtiles://${origin}${m.chart.tiles}`, tileSize: 256,
      attribution: '<a href="https://nauticalcharts.noaa.gov/">NOAA Office of Coast Survey</a>, not for navigation' };
  }
  for (const b of choices) style.layers.push(...b.layers.map(l => ({ ...l, layout: { ...(l.layout || {}), visibility: "none" } })));

  const area = m.area;
  const map = new maplibregl.Map({
    container, style, attributionControl: { compact: true },
    ...(area ? { bounds: areaBounds(area) } : { center: [-70.2568, 43.6591], zoom: 10 }),
    maxZoom: 18,
    ...options,
  });
  const dm = { map, basemaps: choices, area, darkMap: PAGE_DARK };
  await new Promise(ok => map.on("load", ok));
  for (const [name, o] of Object.entries(OVERLAYS)) {
    map.addSource(name, { type: "geojson", data: EMPTY });
    o.layers.forEach(l => map.addLayer({ ...l, source: name }));
  }
  setBasemap(dm, localStorage.getItem(BASEMAP_KEY) || "street");
  return dm;
}

function areaBounds(area) { return [[area.bbox[0], area.bbox[1]], [area.bbox[2], area.bbox[3]]]; }

// show base map `id` (or the first available one), remember it, and suit the overlays to it;
// returns the one shown
function setBasemap(dm, id) {
  const chosen = dm.basemaps.find(b => b.id === id && b.available) || dm.basemaps.find(b => b.available);
  if (!chosen) return null;
  for (const b of dm.basemaps) {
    for (const l of b.layers) dm.map.setLayoutProperty(l.id, "visibility", b === chosen ? "visible" : "none");
  }
  dm.darkMap = PAGE_DARK && chosen.dark;  // the chart only comes in daylight colours
  dm.map.setPaintProperty("bg", "background-color", dm.darkMap ? "#1b2027" : "#e9edf1");
  overlayTheme(dm);
  localStorage.setItem(BASEMAP_KEY, chosen.id);
  return chosen;
}

function overlayTheme(dm) {  // marker outlines and names to suit the base map under them
  const [ink, paper] = dm.darkMap ? ["#e8ecf0", "#0f1215"] : ["#14181d", "#ffffff"];
  for (const id of ["base-dot", "drifters-dot"]) dm.map.setPaintProperty(id, "circle-stroke-color", paper);
  dm.map.setPaintProperty("devices-name", "text-color", ink);
  dm.map.setPaintProperty("devices-name", "text-halo-color", paper);
}

function showDevices(dm, features) {
  dm.map.getSource("devices").setData({ type: "FeatureCollection", features });
}

// zoom to these features; false if there are none
function fitDevices(map, features, { animate = true, padding = 70, maxZoom = 15 } = {}) {
  const pts = features.map(f => f.geometry.coordinates);
  if (!pts.length) return false;
  if (pts.length === 1) { map.jumpTo({ center: pts[0], zoom: 13 }); return true; }
  const b = new maplibregl.LngLatBounds(pts[0], pts[0]);
  pts.forEach(p => b.extend(p));
  map.fitBounds(b, { padding, maxZoom, animate });
  return true;
}
