"""Map of buoy tracks and positions, plotted in Web Mercator metres over optional OSM tiles.

show_location() draws where a selected sound came from (tdoa.analysis.locate): the likelihood as orange
shading, each pair's hyperbola in the other drifter's colour (grey between two non-reference drifters, dashed
when a match was only fair), the fix(es) with their 95% ellipses in white, or a bearing ray when the range is
unknown (too far away, or an ellipse longer than half the distance). Right-click "Known source here" to see
the delays' residuals at a spot where a test sound was made.

add_overlay() adds another GPS's track from a GPX file (the base station's, the boat's), drawn dashed in
magenta with a diamond at the cursor time; it stays when the drifters' recordings are reloaded."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QStandardPaths, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QPixmap, QTransform
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkDiskCache, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import QCheckBox, QGraphicsPixmapItem, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ..analysis import locate
from ..analysis.gpx import Gpx
from ..analysis.session import Session, distance_m

R_EARTH = 6378137.0
HALF = math.pi * R_EARTH
TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
MAX_TILES = 48
LOC_RGB = (255, 176, 0)
LIKELIHOOD_FLOOR = 1e-3  # shading fades out at this likelihood (relative to the best)
OVERLAY_RGB = (255, 79, 216)
OVERLAY_MAX_GAP_S = 120.0  # GPX tracks are sparser than the drifters' 1 Hz fixes (a watch: 1-9 s, gaps to ~95 s)


# Distinct on the dark background and on map tiles, and unlike OVERLAY_RGB (magenta) and the known source (cyan).
UNIT_COLORS = ["#ff5a5a", "#ffb000", "#3ddc84", "#4aa8ff", "#b388ff", "#c8e040", "#ff8a3d", "#a0a0a0"]


def unit_color(i: int) -> pg.Color:
    """Colour of the i-th unit, on the map and the spectrogram rows."""
    if i < len(UNIT_COLORS):
        return pg.mkColor(UNIT_COLORS[i])
    return pg.intColor(i, hues=8, values=1, maxValue=255, sat=200)


def merc(lat, lon):
    lat = np.clip(np.asarray(lat, dtype=float), -85, 85)
    x = np.radians(lon) * R_EARTH
    y = np.log(np.tan(np.pi / 4 + np.radians(lat) / 2)) * R_EARTH
    return x, y


def inv_merc(x, y):
    lon = np.degrees(x / R_EARTH)
    lat = np.degrees(2 * np.arctan(np.exp(y / R_EARTH)) - np.pi / 2)
    return lat, lon


class TileLayer:
    """Fetches and places slippy-map tiles covering a pyqtgraph ViewBox."""

    def __init__(self, view: pg.ViewBox):
        self.view = view
        self.enabled = True
        self.items: dict[tuple[int, int, int], QGraphicsPixmapItem] = {}
        self.pending: set[tuple[int, int, int]] = set()
        self.zoom = None
        self.net = QNetworkAccessManager()
        cache = QNetworkDiskCache()
        loc = QStandardPaths.writableLocation(QStandardPaths.CacheLocation) or str(Path.home() / ".cache")
        cache.setCacheDirectory(str(Path(loc) / "tdoa-tiles"))
        cache.setMaximumCacheSize(200 * 1024 * 1024)
        self.net.setCache(cache)
        self.net.finished.connect(self._done)
        self.timer = QTimer(singleShot=True, interval=250)
        self.timer.timeout.connect(self.update)
        view.sigRangeChanged.connect(lambda *_: self.timer.start())

    def set_enabled(self, on: bool) -> None:
        self.enabled = on
        for it in self.items.values():
            it.setVisible(on)
        if on:
            self.update()

    def update(self) -> None:
        if not self.enabled:
            return
        (x0, x1), (y0, y1) = self.view.viewRange()
        px = max(self.view.width(), 1)
        if x1 <= x0:
            return
        z = int(np.clip(round(math.log2(2 * HALF * px / (256 * (x1 - x0)))), 0, 18))
        size = 2 * HALF / 2 ** z
        tx = range(max(0, int((x0 + HALF) // size)), min(2 ** z, int((x1 + HALF) // size) + 1))
        ty = range(max(0, int((HALF - y1) // size)), min(2 ** z, int((HALF - y0) // size) + 1))
        if len(tx) * len(ty) > MAX_TILES:
            return
        if z != self.zoom:
            for k in [k for k in self.items if k[0] != z]:
                self.view.removeItem(self.items.pop(k))
            self.zoom = z
        for x in tx:
            for y in ty:
                key = (z, x, y)
                if key in self.items or key in self.pending:
                    continue
                req = QNetworkRequest(QUrl(TILE_URL.format(z=z, x=x, y=y)))
                req.setRawHeader(b"User-Agent", b"drifter-tdoa/0.1 (research; github.com/maland16/drifter)")
                req.setAttribute(QNetworkRequest.CacheLoadControlAttribute, QNetworkRequest.PreferCache)
                req.setAttribute(QNetworkRequest.User, key)
                self.pending.add(key)
                self.net.get(req)

    def _done(self, reply: QNetworkReply) -> None:
        key = reply.request().attribute(QNetworkRequest.User)
        self.pending.discard(key)
        data = reply.readAll()
        reply.deleteLater()
        if reply.error() != QNetworkReply.NoError or key is None or key[0] != self.zoom:
            return
        pm = QPixmap()
        if not pm.loadFromData(data):
            return
        z, x, y = key
        size = 2 * HALF / 2 ** z
        item = QGraphicsPixmapItem(pm)
        item.setTransformationMode(Qt.SmoothTransformation)
        s = size / pm.width()
        item.setTransform(QTransform(s, 0, 0, -s, -HALF + x * size, HALF - y * size))
        item.setZValue(-100)
        item.setVisible(self.enabled)
        self.view.addItem(item)
        self.items[key] = item


class MapView(QWidget):
    """Tracks for every unit, a marker at the cursor time, and pairwise ranges."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.plot = pg.PlotWidget()
        self.plot.setAspectLocked(True)
        self.plot.hideAxis("left")
        self.plot.hideAxis("bottom")
        self.plot.setBackground("#202020")
        self.view = self.plot.getViewBox()
        self.tiles = TileLayer(self.view)

        self.basemap = QCheckBox("OpenStreetMap basemap", checked=True)
        self.basemap.toggled.connect(self.tiles.set_enabled)
        self.hover = QLabel()
        self.ranges = QLabel(wordWrap=True)
        self.ranges.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.location_info = QLabel(wordWrap=True)
        self.location_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        attribution = QLabel('<small>Map data © <a href="https://www.openstreetmap.org/copyright">'
                             'OpenStreetMap</a> contributors</small>', openExternalLinks=True)

        top = QHBoxLayout()
        top.addWidget(self.basemap)
        top.addStretch()
        top.addWidget(self.hover)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addLayout(top)
        lay.addWidget(self.plot, 1)
        lay.addWidget(self.ranges)
        lay.addWidget(self.location_info)
        lay.addWidget(attribution)

        self.session: Session | None = None
        self.tracks: dict[str, pg.PlotDataItem] = {}
        self.markers: dict[str, pg.ScatterPlotItem] = {}
        self.labels: dict[str, pg.TextItem] = {}
        self.highlight: dict[str, pg.PlotDataItem] = {}
        self.overlays: list[dict] = []  # {"label", "gpx", "items": [line, highlight, marker, text, ...]}
        self.plot.scene().sigMouseMoved.connect(self._moved)

        self.location: locate.LocateResult | None = None
        self.loc_items: list = []
        self.known: tuple[float, float] | None = None  # where a test sound was made (lat, lon)
        self._menu_pos: tuple[float, float] | None = None
        self.plot.scene().sigMouseClicked.connect(self._clicked)
        menu = self.view.menu
        menu.addSeparator()
        self.known_action = QAction("Known source here", menu)
        self.known_action.triggered.connect(lambda: self._menu_pos and self.set_known_source(*self._menu_pos))
        self.clear_known_action = QAction("Clear known source", menu)
        self.clear_known_action.triggered.connect(lambda: self.set_known_source(None))
        menu.addAction(self.known_action)
        menu.addAction(self.clear_known_action)

    def set_session(self, session: Session) -> None:
        self.session = session
        self.clear_location()
        for d in (self.tracks, self.markers, self.labels, self.highlight):
            for it in d.values():
                self.plot.removeItem(it)
            d.clear()
        xs, ys = [], []
        for i, u in enumerate(session.units):
            tr = session.track(u)
            if tr.t.size == 0:
                continue
            x, y = merc(tr.lat, tr.lon)
            xs.append(x)
            ys.append(y)
            c = unit_color(i)
            # break the line where fixes are more than a minute apart
            connect = np.ones(x.size, dtype=bool)
            connect[:-1] = np.diff(tr.t) < 60
            self.tracks[u] = self.plot.plot(x, y, pen=pg.mkPen(c, width=1.5), connect=connect)
            self.highlight[u] = self.plot.plot([], [], pen=pg.mkPen(c, width=4))
            self.markers[u] = pg.ScatterPlotItem(size=13, brush=pg.mkBrush(c), pen=pg.mkPen("w", width=1.5))
            self.labels[u] = pg.TextItem(f"U{u}", color="w", anchor=(-0.3, 1.2))
            self.plot.addItem(self.markers[u])
            self.plot.addItem(self.labels[u])
        self._fit(xs, ys)

    def _fit(self, xs: list, ys: list) -> None:
        """Show all the given points and every overlay."""
        for o in self.overlays:
            tr = o["gpx"].track()
            x, y = merc(tr.lat, tr.lon)
            xs.append(x)
            ys.append(y)
        if xs:
            x, y = np.concatenate(xs), np.concatenate(ys)
            pad = max(np.ptp(x), np.ptp(y), 500) * 0.1
            self.view.setRange(xRange=(x.min() - pad, x.max() + pad), yRange=(y.min() - pad, y.max() + pad))

    # --- other GPS tracks (GPX) ---------------------------------------------------------------------------

    def add_overlay(self, gpx: Gpx, label: str | None = None) -> None:
        """Draw a GPX track (and its waypoints) over the map; see the module doc."""
        label = label or gpx.name
        tr = gpx.track()
        c = pg.mkColor(*OVERLAY_RGB)
        x, y = merc(tr.lat, tr.lon)
        connect = np.ones(x.size, dtype=bool)
        connect[:-1] = np.diff(tr.t) < OVERLAY_MAX_GAP_S
        line = self.plot.plot(x, y, pen=pg.mkPen(c, width=1.5, style=Qt.DashLine), connect=connect)
        hi = self.plot.plot([], [], pen=pg.mkPen(c, width=4))
        marker = pg.ScatterPlotItem(size=14, symbol="d", brush=pg.mkBrush(c), pen=pg.mkPen("w", width=1.5))
        text = pg.TextItem(label, color=c, anchor=(-0.15, 1.2))
        text.setVisible(False)
        items = [line, hi, marker, text]
        for it in (marker, text):
            self.plot.addItem(it)
        for w in gpx.waypoints:
            wx, wy = merc(w.lat, w.lon)
            sp = pg.ScatterPlotItem([float(wx)], [float(wy)], size=9, symbol="t", brush=pg.mkBrush(None),
                                    pen=pg.mkPen(c, width=1.5))
            sp.setToolTip(f"{label}: {w.name} {w.lat:.6f}, {w.lon:.6f}")
            wt = pg.TextItem(w.name, color=c, anchor=(-0.2, 0.5))
            wt.setPos(float(wx), float(wy))
            for it in (sp, wt):
                self.plot.addItem(it)
                items.append(it)
        self.overlays.append({"label": label, "gpx": gpx, "items": items})
        self._fit([], [])

    def clear_overlays(self) -> None:
        for o in self.overlays:
            for it in o["items"]:
                self.plot.removeItem(it)
        self.overlays.clear()

    def overlay_position(self, o: dict, t: float) -> tuple[float, float] | None:
        return o["gpx"].position(t, max_gap_s=OVERLAY_MAX_GAP_S / 2)

    def set_highlight(self, t0: float, t1: float) -> None:
        """Thicken each track over [t0, t1] (e.g. the spectrogram window or a selected file)."""
        for o in self.overlays:
            tr = o["gpx"].track()
            m = (tr.t >= t0) & (tr.t <= t1)
            o["items"][1].setData(*merc(tr.lat[m], tr.lon[m]))
        if not self.session:
            return
        for u, item in self.highlight.items():
            tr = self.session.track(u)
            m = (tr.t >= t0) & (tr.t <= t1)
            item.setData(*merc(tr.lat[m], tr.lon[m]))

    def set_time(self, t: float) -> None:
        ov = []
        for o in self.overlays:
            p = self.overlay_position(o, t)
            marker, text = o["items"][2], o["items"][3]
            if p is None:
                marker.setData([])
                text.setVisible(False)
                continue
            ov.append((o["label"], p))
            x, y = merc(*p)
            marker.setData([float(x)], [float(y)])
            text.setPos(float(x), float(y))
            text.setVisible(True)
        if not self.session:
            return
        pos = {}
        for u in self.markers:
            p = self.session.position(u, t)
            if p is None:
                self.markers[u].setData([])
                self.labels[u].setVisible(False)
                continue
            pos[u] = p
            x, y = merc(*p)
            self.markers[u].setData([float(x)], [float(y)])
            self.labels[u].setPos(float(x), float(y))
            self.labels[u].setVisible(True)
        us = list(pos)
        pairs = [f"{a}–{b}: {distance_m(pos[a], pos[b]):,.0f} m" for i, a in enumerate(us) for b in us[i + 1:]]
        pairs += [f"{label}–{u}: {distance_m(p, pos[u]):,.0f} m" for label, p in ov for u in us]
        self.ranges.setText("Ranges at cursor: " + ("   ".join(pairs) if pairs else "—"))

    def _moved(self, p) -> None:
        v = self.view.mapSceneToView(p)
        lat, lon = inv_merc(v.x(), v.y())
        self.hover.setText(f"{lat:.5f}, {lon:.5f}")

    # --- where a sound came from ----------------------------------------------------------------------------

    def _clicked(self, ev) -> None:
        if ev.button() == Qt.RightButton:
            v = self.view.mapSceneToView(ev.scenePos())
            lat, lon = inv_merc(v.x(), v.y())
            self._menu_pos = (float(lat), float(lon))

    def _colour(self, unit: str):
        units = self.session.units if self.session else []
        return unit_color(units.index(unit)) if unit in units else pg.mkColor("w")

    def _add(self, item, z: float) -> None:
        item.setZValue(z)
        self.plot.addItem(item, ignoreBounds=True)
        self.loc_items.append(item)

    def _outlined(self, xs, ys, width: int, z: float, dashed: bool = False) -> None:
        """A white line with a dark outline, visible on the dark background and on map tiles."""
        style = Qt.DashLine if dashed else Qt.SolidLine
        self._add(pg.PlotDataItem(xs, ys, pen=pg.mkPen(20, 20, 20, 220, width=width + 2, style=style)), z)
        self._add(pg.PlotDataItem(xs, ys, pen=pg.mkPen("w", width=width, style=style)), z + 0.1)

    def _merc_local(self, loc: locate.LocateResult, x, y):
        return merc(*loc.latlon(np.asarray(x, float), np.asarray(y, float)))

    def clear_location(self) -> None:
        """Remove the located sound (the known source stays)."""
        for it in self.loc_items:
            self.plot.removeItem(it)
        self.loc_items.clear()
        self.location = None
        self.location_info.clear()
        self._draw_known()

    def show_location(self, loc: locate.LocateResult | None) -> None:
        """Draw a located sound (see the module doc); None clears it."""
        self.clear_location()
        self.location = loc
        if loc is None:
            return
        if loc.ok and loc.chi2 is not None:
            self._draw_likelihood(loc)
            o = loc.obs
            for h in loc.hyperbolas:
                if not h.points.size:
                    continue
                ref_pair = o.ref in (h.a, h.b)
                other = h.b if h.a == o.ref else h.a
                fair = "fair" in (o.grades.get(h.a), o.grades.get(h.b))
                pen = pg.mkPen(self._colour(other) if ref_pair else pg.mkColor(200, 200, 200, 160),
                               width=2 if ref_pair else 1, style=Qt.DashLine if fair else Qt.SolidLine)
                self._add(pg.PlotDataItem(*self._merc_local(loc, h.points[:, 0], h.points[:, 1]), pen=pen), 6)
            if loc.bounded:
                for k, f in enumerate(loc.fixes):
                    e = f.ellipse()
                    if e.size:
                        self._outlined(*self._merc_local(loc, e[:, 0], e[:, 1]), 2, 8, dashed=k > 0)
                    x, y = merc(f.lat, f.lon)
                    sp = pg.ScatterPlotItem([float(x)], [float(y)], size=14 if k == 0 else 11, symbol="o",
                                            brush=pg.mkBrush("w") if k == 0 else pg.mkBrush(None),
                                            pen=pg.mkPen("k" if k == 0 else "w", width=2))
                    sp.setToolTip(f"{'fix' if k == 0 else 'also fits'} {f.lat:.6f}, {f.lon:.6f}")
                    self._add(sp, 10)
                self._show_all(loc)
            elif math.isfinite(loc.bearing_deg) and loc.bearing_sigma_deg <= locate.MAX_BEARING_SIGMA_DEG:
                reach = 1.5 * loc.half_width_m
                for db, w in ((0.0, 3), (-loc.bearing_sigma_deg, 1), (loc.bearing_sigma_deg, 1)):
                    th = math.radians(loc.bearing_deg + db)
                    xs, ys = self._merc_local(loc, [0.0, reach * math.sin(th)], [0.0, reach * math.cos(th)])
                    self._outlined(xs, ys, w, 8, dashed=w == 1)
        self._draw_known()
        self._update_location_text()

    def _draw_likelihood(self, loc: locate.LocateResult) -> None:
        lk = loc.likelihood()
        a = np.clip(1 + np.log10(np.maximum(lk, 1e-12)) / -math.log10(LIKELIHOOD_FLOOR), 0, 1)
        rgba = np.zeros(lk.shape + (4,), np.uint8)
        rgba[..., :3] = LOC_RGB
        rgba[..., 3] = (a * 130).astype(np.uint8)
        img = pg.ImageItem(rgba, axisOrder="col-major", levels=(0, 255))  # [ix, iy]
        g = loc.grid_x
        cell = float(g[1] - g[0])
        x0, n = float(g[0]) - cell / 2, g.size
        span = n * cell
        p00 = self._merc_local(loc, x0, x0)
        p10 = self._merc_local(loc, x0 + span, x0)
        p01 = self._merc_local(loc, x0, x0 + span)
        img.setTransform(QTransform(float(p10[0] - p00[0]) / n, float(p10[1] - p00[1]) / n,
                                    float(p01[0] - p00[0]) / n, float(p01[1] - p00[1]) / n,
                                    float(p00[0]), float(p00[1])))
        self._add(img, 5)

    def _show_all(self, loc: locate.LocateResult) -> None:
        """Widen the view if a fix or a drifter is outside it."""
        pts = [merc(f.lat, f.lon) for f in loc.fixes] + [merc(*p) for p in loc.obs.latlon.values()]
        xs = np.array([float(p[0]) for p in pts])
        ys = np.array([float(p[1]) for p in pts])
        (vx0, vx1), (vy0, vy1) = self.view.viewRange()
        if xs.min() >= vx0 and xs.max() <= vx1 and ys.min() >= vy0 and ys.max() <= vy1:
            return
        pad = max(np.ptp(xs), np.ptp(ys), 200) * 0.2
        self.view.setRange(xRange=(min(xs.min() - pad, vx0), max(xs.max() + pad, vx1)),
                           yRange=(min(ys.min() - pad, vy0), max(ys.max() + pad, vy1)))

    def set_known_source(self, lat: float | None, lon: float | None = None) -> None:
        """Where a test sound was made: shows the location's residuals there. None clears it."""
        self.known = None if lat is None else (float(lat), float(lon))
        if self.location is not None:
            self.show_location(self.location)
        else:
            self._draw_known()

    def _draw_known(self) -> None:
        for it in [it for it in self.loc_items if getattr(it, "_known", False)]:
            self.plot.removeItem(it)
            self.loc_items.remove(it)
        if self.known is None:
            return
        x, y = merc(*self.known)
        sp = pg.ScatterPlotItem([float(x)], [float(y)], size=20, symbol="star", brush=pg.mkBrush(0, 229, 255),
                                pen=pg.mkPen("k", width=1.5))
        sp._known = True
        sp.setToolTip(f"known source {self.known[0]:.6f}, {self.known[1]:.6f}")
        self._add(sp, 11)

    def _update_location_text(self) -> None:
        loc = self.location
        if loc is None:
            self.location_info.clear()
            return
        txt = locate.summary(loc)
        if self.known and loc.obs is not None:
            r = locate.residuals_at(loc.obs, self.known)
            txt += "<br>Known source: residuals " + ", ".join(f"U{u} {v * 1e3:+.2f} ms" for u, v in r.items())
            if loc.best is not None and loc.bounded:
                txt += f", fix {distance_m((loc.best.lat, loc.best.lon), self.known):,.0f} m from it"
        self.location_info.setText(txt)
