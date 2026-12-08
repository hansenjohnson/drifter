import csv

from tdoa.receive import linkreport


def _write(path, rows):
    fields = sorted({k for r in rows for k in r})
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def test_report_bins_by_distance(tmp_path):
    rows = []
    for d, lost in ((50, 0), (60, 1), (450, 25), (460, 25), (None, 0)):
        rows.append({"distance_m": "" if d is None else d, "pkts": 25 - lost, "lost": lost,
                     "rssi": -50 - (d or 0) / 10, "snr": 30 - (d or 0) / 20, "latency_ms": 200})
    p = tmp_path / "metrics.csv"
    _write(p, rows)
    loaded = linkreport.load([str(p)])
    near, far, nodist = (rs for _, rs in linkreport.bands(loaded, 100))
    assert len(near) == 2 and len(far) == 2 and len(nodist) == 1
    assert linkreport.summary(far)["loss_pct"] == 100.0
    assert linkreport.summary(far)["audio_pct"] == 0.0
    assert linkreport.summary(near)["loss_pct"] == 2.0
    assert linkreport.summary(near)["snr"] == 27.5
    text = linkreport.report(loaded, 100)
    assert "0-100 m" in text and "400-500 m" in text and "no distance" in text
    assert linkreport.main([str(p), "--png", str(tmp_path / "link.png")]) == 0
    assert (tmp_path / "link.png").stat().st_size > 1000


def test_report_has_a_table_per_buoy(tmp_path):
    rows = [{"time": t, "unit": u, "distance_m": 50, "pkts": 25 - lost, "lost": lost, "rssi": -50, "snr": 30,
             "latency_ms": 200} for t in range(3) for u, lost in (("3", 0), ("2", 5))]
    p = tmp_path / "metrics.csv"
    _write(p, rows)
    loaded = linkreport.load([str(p)])
    assert linkreport.units(loaded) == ["3", "2"]
    text = linkreport.report(loaded, 100)
    assert text.index("unit 3:") < text.index("unit 2:")
    assert linkreport.summary([r for r in loaded if r["unit"] == "2"])["loss_pct"] == 20.0
    assert linkreport.main([str(p), "--unit", "2", "--png", str(tmp_path / "two.png")]) == 0
    assert linkreport.main([str(p), "--unit", "9"]) == 1  # no such buoy: no rows
