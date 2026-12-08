"""Map of buoy tracks and positions, plotted in Web Mercator metres over optional OSM tiles."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QStandardPaths, Qt, QTimer, QUrl
from PySide6.QtGui import QPixmap, QTransform
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkDiskCache, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import QCheckBox, QGraphicsPixmapItem, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from ..analysis.session import Session, distance_m

R_EARTH = 6378137.0
HALF = math.pi * R_EARTH
TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
MAX_TILES = 48


def unit_color(i: int) -> pg.Color:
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
        lay.addWidget(attribution)

        self.session: Session | None = None
        self.tracks: dict[str, pg.PlotDataItem] = {}
        self.markers: dict[str, pg.ScatterPlotItem] = {}
        self.labels: dict[str, pg.TextItem] = {}
        self.highlight: dict[str, pg.PlotDataItem] = {}
        self.plot.scene().sigMouseMoved.connect(self._moved)

    def set_session(self, session: Session) -> None:
        self.session = session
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
        if xs:
            x, y = np.concatenate(xs), np.concatenate(ys)
            pad = max(np.ptp(x), np.ptp(y), 500) * 0.1
            self.view.setRange(xRange=(x.min() - pad, x.max() + pad), yRange=(y.min() - pad, y.max() + pad))

    def set_highlight(self, t0: float, t1: float) -> None:
        """Thicken each track over [t0, t1] (e.g. the spectrogram window or a selected file)."""
        if not self.session:
            return
        for u, item in self.highlight.items():
            tr = self.session.track(u)
            m = (tr.t >= t0) & (tr.t <= t1)
            item.setData(*merc(tr.lat[m], tr.lon[m]))

    def set_time(self, t: float) -> None:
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
        self.ranges.setText("Ranges at cursor: " + ("   ".join(pairs) if pairs else "—"))

    def _moved(self, p) -> None:
        v = self.view.mapSceneToView(p)
        lat, lon = inv_merc(v.x(), v.y())
        self.hover.setText(f"{lat:.5f}, {lon:.5f}")
