import pytest


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch):
    """Keep tdoa.analysis.cache entries inside each test's tmp_path instead of ~/.cache."""
    d = tmp_path / "cache"
    monkeypatch.setenv("TDOA_CACHE_DIR", str(d))
    return d


@pytest.fixture(autouse=True)
def qt_settings_dir(tmp_path):
    """Keep QSettings (e.g. the review GUI's stored sound speed) away from the user's real ~/.config."""
    try:
        from PySide6.QtCore import QSettings
    except ImportError:
        yield None
        return
    d = tmp_path / "qsettings"
    for fmt in (QSettings.NativeFormat, QSettings.IniFormat):
        QSettings.setPath(fmt, QSettings.UserScope, str(d))
    yield d
