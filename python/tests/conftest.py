import pytest


@pytest.fixture(autouse=True)
def cache_dir(tmp_path, monkeypatch):
    """Keep tdoa.analysis.cache entries inside each test's tmp_path instead of ~/.cache."""
    d = tmp_path / "cache"
    monkeypatch.setenv("TDOA_CACHE_DIR", str(d))
    return d
