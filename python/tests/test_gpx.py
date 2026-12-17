import os

import numpy as np
import pytest

from tdoa.analysis.gpx import read_gpx

# Garmin Connect's export: namespaced, a heart-rate extension, irregular point spacing
GPX = """<?xml version="1.0" encoding="UTF-8"?>
<gpx creator="Garmin Connect" version="1.1" xmlns="http://www.topografix.com/GPX/1/1"
  xmlns:ns3="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">
  <metadata><time>2026-12-17T14:49:32.000Z</time></metadata>
  <wpt lat="43.6701" lon="-70.2420"><time>2026-12-17T14:50:00Z</time><name>strike A</name></wpt>
  <trk><name>Portland A</name><trkseg>
    <trkpt lat="43.6700" lon="-70.2400"><ele>-14.6</ele><time>2026-12-17T14:49:38.000Z</time>
      <extensions><ns3:TrackPointExtension><ns3:hr>60</ns3:hr></ns3:TrackPointExtension></extensions></trkpt>
    <trkpt lat="43.6710" lon="-70.2420"><time>2026-12-17T14:49:48.000Z</time></trkpt>
  </trkseg><trkseg>
    <trkpt lat="43.6720" lon="-70.2440"><time>2026-12-17T14:51:48.000Z</time></trkpt>
    <trkpt lat="43.6730" lon="-70.2450"></trkpt>
  </trkseg></trk>
</gpx>
"""
T0 = 1797518978.0  # 2026-12-17T14:49:38Z


def test_garmin_gpx_track_and_waypoints(tmp_path):
    p = tmp_path / "garmin.gpx"
    p.write_text(GPX)
    g = read_gpx(p)
    assert g.name == "Portland A"
    tr = g.track()
    assert np.array_equal(tr.t, [T0, T0 + 10, T0 + 130])  # segments joined, the untimed point dropped
    assert tr.lat[1] == pytest.approx(43.671) and tr.lon[2] == pytest.approx(-70.244)
    assert g.position(T0 + 5) == pytest.approx((43.6705, -70.241))
    assert g.position(T0 + 70) is None            # 60 s from the nearest point
    assert g.position(T0 + 70, max_gap_s=90) is not None
    [w] = g.waypoints
    assert w.name == "strike A" and w.t == T0 + 22


def test_gpx_overlay_on_the_map(tmp_path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("pyqtgraph")
    from PySide6.QtWidgets import QApplication
    QApplication.instance() or QApplication([])
    from tdoa.gui.mapview import MapView
    p = tmp_path / "garmin.gpx"
    p.write_text(GPX)
    m = MapView()
    m.add_overlay(read_gpx(p), "base")
    [o] = m.overlays
    marker, text = o["items"][2], o["items"][3]
    m.set_time(T0 + 5)
    assert len(marker.data) == 1 and text.isVisible()
    m.set_time(T0 + 1000)
    assert len(marker.data) == 0 and not text.isVisible()
    m.clear_overlays()
    assert m.overlays == []
