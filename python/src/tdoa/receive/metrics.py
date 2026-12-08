"""The per-second link metrics (metrics.csv) of the field test GUI and the base station.

One row per buoy per second: the radio link (wfb_rx's statistics), the audio stream (tdoa.receive.rx's
counters), the buoy's own status (health, GPS, radio) and its distance from the receiver. The field
test GUI (tdoa-fieldtest, Record) and the base station's web app (tdoa-base, always) write the same
columns, so tdoa-linkreport reads either. No GUI libraries (runs on the base station).

The receiver's position goes in laptop_lat/laptop_lon (the laptop's GPS in the GUI, the base
station's GPS HAT on the base station), or ref_lat/ref_lon for a typed-in reference (GUI only).
"""

from __future__ import annotations

from ..common.testcalls import distance_m

METRICS_FIELDS = ["time", "unit", "dt", "frames", "frags", "frags_lost", "raw_loss_pct", "fec_recovered", "lost_after_fec",
                  "dec_err", "rssi", "rssi_min", "rssi_max", "snr", "snr_min", "snr_max", "pkts", "lost",
                  "stream_loss_pct", "late", "latency_ms", "test_pkts", "fec_k", "fec_n", "mcs", "core_volts",
                  "throttled", "temp", "tx_power", "channel", "rx_channel",
                  "buoy_lat", "buoy_lon", "laptop_lat", "laptop_lon", "ref_lat", "ref_lon", "distance_m"]


def link_fields(secs: list) -> dict:
    """The radio link over some wfb_rx reports (wfbstats.LinkSecond), summed; the last one's signal."""
    if not secs:
        return {}
    frags, frags_lost = sum(s.frags for s in secs), sum(s.frags_lost for s in secs)
    last = secs[-1]
    row = {"frames": sum(s.frames for s in secs), "frags": frags, "frags_lost": frags_lost,
           "fec_recovered": sum(s.fec_recovered for s in secs), "lost_after_fec": sum(s.lost for s in secs),
           "dec_err": sum(s.dec_err for s in secs),
           "raw_loss_pct": 100 * frags_lost / frags if frags else None}
    if last.rssi:
        row.update(rssi_min=last.rssi[0], rssi=last.rssi[1], rssi_max=last.rssi[2],
                   snr_min=last.snr[0], snr=last.snr[1], snr_max=last.snr[2])
    if last.fec:
        row.update(fec_k=last.fec[0], fec_n=last.fec[1])
    if last.mcs is not None:
        row["mcs"] = last.mcs
    return row


def stream_fields(stats, prev) -> dict:
    """The audio stream since the previous snapshot (rx.UnitStats; prev None = from the start)."""
    if stats is None:
        return {}
    rec = stats.received - (prev.received if prev else 0)
    lost = stats.lost - (prev.lost if prev else 0)
    lat = sorted(stats.latency[-max(1, rec):]) if stats.latency and rec else []
    return {"pkts": rec, "lost": lost, "stream_loss_pct": 100 * lost / max(1, rec + lost) if (rec + lost) else None,
            "latency_ms": 1e3 * lat[len(lat) // 2] if lat else None,
            "test_pkts": stats.test - (prev.test if prev else 0), "late": stats.late - (prev.late if prev else 0)}


def status_fields(st: dict | None) -> dict:
    """The buoy's health, radio and position from its latest status packet."""
    if not st:
        return {}
    pi, gps, radio = st.get("pi") or {}, st.get("gps") or {}, st.get("radio") or {}
    row = {"throttled": pi.get("throttled")}
    if "volts" in pi:
        row["core_volts"] = pi["volts"]
    if "temp" in pi:
        row["temp"] = pi["temp"]
    if radio:
        row.update(tx_power=radio.get("power"), channel=radio.get("ch"))
    if "lat" in gps and gps.get("mode", 0) >= 2:
        row.update(buoy_lat=gps["lat"], buoy_lon=gps["lon"])
    return row


def position_fields(row: dict, rx_pos: tuple[float, float] | None) -> dict:
    """The receiver's position and the buoy's distance from it (if both are known)."""
    if rx_pos is None:
        return {}
    out = {"laptop_lat": rx_pos[0], "laptop_lon": rx_pos[1]}
    if row.get("buoy_lat") is not None:
        out["distance_m"] = round(distance_m(rx_pos, (row["buoy_lat"], row["buoy_lon"])), 1)
    return out
