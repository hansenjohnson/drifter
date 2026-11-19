import csv

from tdoa import linkreport


def _write(path, rows):
    fields = sorted({k for r in rows for k in r})
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def test_report_bins_by_distance_and_compares_links(tmp_path):
    rows = []
    for d, wfb_lost, rfd_lost in ((50, 0, 0), (60, 0, 1), (450, 25, 2), (460, 25, 2), (None, 0, 0)):
        rows.append({"distance_m": "" if d is None else d, "pkts": 25 - wfb_lost, "lost": wfb_lost,
                     "rssi": -50 - (d or 0) / 10, "latency_ms": 200, "rfd_pkts": 25 - rfd_lost, "rfd_lost": rfd_lost,
                     "rfd_rssi": -70, "rfd_noise": -115, "rfd_latency_ms": 60})
    p = tmp_path / "metrics.csv"
    _write(p, rows)
    loaded = linkreport.load([str(p)])
    near, far, nodist = (rs for _, rs in linkreport.bands(loaded, 100))
    assert len(near) == 2 and len(far) == 2 and len(nodist) == 1
    assert linkreport.link_summary(far, "")["loss_pct"] == 100.0
    assert linkreport.link_summary(far, "")["audio_pct"] == 0.0
    assert linkreport.link_summary(far, "rfd_")["loss_pct"] == 8.0
    assert linkreport.link_summary(near, "rfd_")["noise"] == -115.0
    text = linkreport.report(loaded, 100)
    assert "0-100 m" in text and "400-500 m" in text and "no distance" in text and "900 MHz" in text
    # a recording without the 900 MHz link: only the Wi-Fi columns
    _write(tmp_path / "wfb.csv", [{k: v for k, v in r.items() if not k.startswith("rfd_")} for r in rows])
    head = linkreport.report(linkreport.load([str(tmp_path / "wfb.csv")]), 100).splitlines()[0]
    assert "Wi-Fi" in head and "900 MHz" not in head
    assert linkreport.main([str(p), "--png", str(tmp_path / "links.png")]) == 0
    assert (tmp_path / "links.png").stat().st_size > 1000
