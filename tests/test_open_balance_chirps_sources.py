"""CHIRPS source order of the open route (fetch_open_balance.CHIRPS_SOURCES): fallback, skipping a failed source, and no
fallback when one source is named. No network: the two readers are replaced."""
from datetime import date

import numpy as np
import pytest

from repeat_common import fetch_open_balance as O

MONTH = date(2019, 2, 1)
DAYS = [date(2019, 2, d) for d in range(1, 29)]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("REPEAT_DATA", str(tmp_path))
    calls = []

    def iri_fail(*a, **k):
        calls.append("iri")
        raise ConnectionError("504")

    def chc(lon0, lat0, month, nxt):
        calls.append("chc")
        return DAYS, np.ones((len(DAYS), 100, 100), "float32")

    monkeypatch.setattr(O, "_download", iri_fail)
    monkeypatch.setattr(O, "_chirps_chc", chc)
    monkeypatch.setattr(O, "_DOWN", set())
    monkeypatch.setattr(O, "CHIRPS_SOURCES", ["iri", "chc"])
    return tmp_path, calls


def test_fallback_then_skip(env):
    tmp, calls = env
    days, v = O.chirps_tile_month(100, -5, MONTH)
    assert days == DAYS and calls == ["iri", "chc"]
    z = np.load(tmp / "raw" / "chirps_v2_daily_iri" / "+100_-05" / "chirps_2019-02.npz")
    assert str(z["src"]) == "chc"
    O.chirps_tile_month(105, -5, MONTH)                    # iri failed earlier in the run: not tried again
    assert calls == ["iri", "chc", "chc"]


def test_single_source_no_fallback(env, monkeypatch):
    _, calls = env
    monkeypatch.setattr(O, "CHIRPS_SOURCES", ["iri"])
    with pytest.raises(ConnectionError):
        O.chirps_tile_month(100, -5, MONTH)
    assert calls == ["iri"]


def test_chc_only(env, monkeypatch):
    _, calls = env
    monkeypatch.setattr(O, "CHIRPS_SOURCES", ["chc"])
    O.chirps_tile_month(100, -5, MONTH)
    assert calls == ["chc"]
