"""Recording health in the status packets: recorder state file -> status["store"] -> one-line summary."""

import json
import time

from tdoa.common import status as S
from tdoa.common.status import describe_storage


def test_recorder_state_ages(tmp_path):
    now = time.clock_gettime(time.CLOCK_BOOTTIME)
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"boot": now - 2, "last_write": now - 1, "store": "sd", "writing": True, "paused": None,
                             "file": 4, "free_gb": 20.5, "err": None}))
    st = S.recorder_state(str(p))
    assert st["store"] == "sd" and st["writing"] is True and st["file"] == 4 and "err" not in st
    assert 1.5 < st["age"] < 3 and 0.5 < st["wrote"] < 2
    assert S.recorder_state(str(tmp_path / "missing.json")) is None


def test_drive_mount_missing(tmp_path):
    assert S.drive_mount(str(tmp_path))["state"] == "missing"  # not a mount point


def test_storage_without_state_file_still_checks_the_drive(tmp_path):
    assert S.storage(str(tmp_path / "none.json"), str(tmp_path)) == {"drive": "missing"}


def ok(**kw):
    return {"store": {"store": "external", "writing": True, "age": 0.5, "wrote": 0.5, "free_gb": 112.0,
                      "drive": "ok", **kw}}


def test_describe_storage():
    assert describe_storage(ok()) == ("drive ok 112G", True)
    assert describe_storage({"disk_gb": 50.0}) == ("50G", True)  # older buoy code
    assert describe_storage({}) == ("-", True)

    text, good = describe_storage(ok(store="sd", drive="missing", free_gb=20.0))
    assert not good and text == "on SD card (drive missing) 20G"
    for kw, want in [({"paused": "full"}, "NOT RECORDING: drive full 112G"),
                     ({"err": "OSError: [Errno 5] Input/output error", "paused": "error"},
                      "NOT RECORDING: OSError: [Errno 5] Input/output error"),
                     ({"age": 40.0, "err": "OSError: x"}, "NOT RECORDING: recorder stopped 40s ago (OSError: x)"),
                     ({"wrote": 25.0}, "NOT RECORDING: no write for 25s"),
                     ({"paused": "starting", "err": "waiting for the drive (attempt 3)"},
                      "NOT RECORDING: waiting for the drive (attempt 3)"),
                     ({"drive": "stale"}, "drive stale 112G")]:
        text, good = describe_storage(ok(**kw))
        assert text == want and not good, kw
