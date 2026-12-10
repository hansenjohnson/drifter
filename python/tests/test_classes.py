import csv
import dataclasses
import re

import numpy as np
import pytest
import soundfile as sf

from tdoa.analysis import classes, cli
from tdoa.analysis.detect import detect_transients, detect_upcalls
from tdoa.analysis.pipeline import COLUMNS, Config, read_csv, write_csv

from test_detect import FS, scene  # noqa: F401  (fixture: upcalls, knocks and a tone in 40 s)


def test_registry_is_consistent():
    names = [c.name for c in classes.REGISTRY.values()]
    assert len(names) == len(set(names))
    assert classes.LABELS == (*names, "noise", "unsure")
    for c in classes.REGISTRY.values():
        assert 0 < c.band[0] < c.band[1], c.name
        assert c.tdoa_pre_s > 0 and c.tdoa_post_s > 0, c.name
        assert re.fullmatch(r"#[0-9a-f]{6}", c.color), c.name
        if c.has_detector:
            p = c.default_params()
            assert dataclasses.is_dataclass(p)
            assert c.threshold_field in {f.name for f in dataclasses.fields(p)}
        else:
            with pytest.raises(ValueError, match="no detector"):
                c.detect(np.zeros(10), FS)
    assert classes.detectors() == ["upcall", "transient"]


def test_parse_param():
    p = classes.parse_param("upcall.threshold=6", {})
    p = classes.parse_param("transient.fmin = 200", p)
    assert p["upcall"].threshold == 6.0 and p["transient"].fmin == 200.0
    assert p["upcall"].fmax == classes.get("upcall").default_params().fmax  # the rest stay at defaults
    p = classes.parse_param("upcall.decimate=10", p)
    assert p["upcall"].decimate == 10 and isinstance(p["upcall"].decimate, int) and p["upcall"].threshold == 6.0
    for bad, err in (("upcall.nope=1", ValueError), ("gunshot.threshold=1", ValueError),
                     ("whale.threshold=1", KeyError), ("upcall=1", ValueError), ("upcall.kernels=1", ValueError)):
        with pytest.raises(err):
            classes.parse_param(bad, {})


def test_config_rejects_label_only_classes():
    with pytest.raises(ValueError, match="no detector"):
        Config(kinds=("gunshot",))
    with pytest.raises(KeyError):
        Config(kinds=("whale",))


def test_detect_cli_output_unchanged(tmp_path, scene):  # noqa: F811
    x, _, _ = scene
    sf.write(tmp_path / "001-UNIT1-2026-04-20_171949.wav", x, FS, subtype="PCM_16")
    out = tmp_path / "d.csv"
    assert cli.main([str(tmp_path), "-o", str(out), "--clock", "name", "-j", "1",
                     "--param", "upcall.threshold=4.5"]) == 0
    rows = read_csv(out)
    y = sf.read(tmp_path / "001-UNIT1-2026-04-20_171949.wav", dtype="float32")[0]
    want = sorted(detect_upcalls(y, FS) + detect_transients(y, FS), key=lambda d: d.onset)
    assert [(r["kind"], int(r["onset"])) for r in rows] == [(d.kind, d.onset) for d in want]
    assert list(rows[0]) == COLUMNS
    # the old threshold option still works, as an alias
    assert cli.main([str(tmp_path), "-o", str(out), "--clock", "name", "-j", "1", "--kinds", "upcall",
                     "--upcall-threshold", "50"]) == 0
    assert read_csv(out) == []


def test_write_csv_keeps_extra_columns(tmp_path):
    row = {k: "1" for k in COLUMNS}
    rows = [dict(row, label="noise"), dict(row, queue_reason="random")]
    write_csv(rows, tmp_path / "x.csv")
    with open(tmp_path / "x.csv", newline="") as f:
        r = list(csv.DictReader(f))
    assert list(r[0])[-2:] == ["label", "queue_reason"]
    assert r[0]["label"] == "noise" and r[1]["queue_reason"] == "random" and r[1]["label"] == ""
