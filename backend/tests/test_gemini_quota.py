"""Gemini key pool: per-minute limits rest a key briefly, daily limits until the reset, busy/retired
models fall through, and a bad request never burns a key."""

import httpx
import pytest

from backend.autoapply import gemini


class _Resp:
    def __init__(self, status, payload):
        self.status_code, self._p, self.content = status, payload, b"x"

    def json(self):
        return self._p


OK = _Resp(200, {"candidates": [{"content": {"parts": [{"text": '{"actions": []}'}]}}], "usageMetadata": {}})
PER_MINUTE = _Resp(429, {"error": {"message": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier",
                                   "details": [{"retryDelay": "3s"}]}})
DAILY = _Resp(429, {"error": {"message": "Quota exceeded: GenerateRequestsPerDayPerProjectPerModel-FreeTier"}})


@pytest.fixture
def pool(monkeypatch, tmp_path):
    def setup(keys):
        (tmp_path / "keys.txt").write_text("\n".join(keys))
        monkeypatch.setattr(gemini, "KEYS_FILE", tmp_path / "keys.txt")
        monkeypatch.setattr(gemini, "STATE_FILE", tmp_path / "state.json")
        monkeypatch.setattr(gemini, "USAGE_LOG", tmp_path / "u.jsonl")
        monkeypatch.setattr(gemini, "MODELS", ["m1", "m2"])
        monkeypatch.setattr(gemini, "SMART_MODELS", ["m2"])
        monkeypatch.setattr(gemini, "_DEAD_MODELS", set())
        monkeypatch.setattr(gemini.time, "sleep", lambda s: None)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    return setup


def test_rotates_to_next_key_on_rate_limit(monkeypatch, pool):
    pool(["keyAAAA1111", "keyBBBB2222"])
    used = []
    def post(url, headers, **k):
        used.append(headers["x-goog-api-key"])
        return PER_MINUTE if headers["x-goog-api-key"] == "keyAAAA1111" else OK
    monkeypatch.setattr(httpx, "post", post)
    assert gemini.vision_json("p", b"png") == {"actions": []}
    assert used == ["keyAAAA1111", "keyBBBB2222"]


def test_busy_and_retired_models_fall_through(monkeypatch, pool):
    pool(["keyAAAA1111"])
    calls = iter([_Resp(404, {"error": {"message": "not found"}}), OK])
    monkeypatch.setattr(httpx, "post", lambda *a, **k: next(calls))
    assert gemini.vision_json("p", b"png") == {"actions": []}
    assert "m1" in gemini._DEAD_MODELS


def test_all_keys_on_daily_quota_stops_the_run(monkeypatch, pool):
    pool(["keyAAAA1111", "keyBBBB2222"])
    monkeypatch.setattr(httpx, "post", lambda *a, **k: DAILY)
    with pytest.raises(gemini.QuotaExhausted):
        gemini.vision_json("p", b"png")
    assert not gemini.keys_available()
    assert not issubclass(gemini.QuotaExhausted, Exception)


def test_per_minute_limit_on_every_key_waits_instead_of_stopping(monkeypatch, pool):
    pool(["keyAAAA1111"])
    calls = iter([PER_MINUTE, OK])
    monkeypatch.setattr(httpx, "post", lambda *a, **k: next(calls))
    real_now = gemini.datetime.now
    # pretend the short rest has passed when the pool checks again
    monkeypatch.setattr(gemini, "_is_resting", lambda state, key: False)
    assert gemini.vision_json("p", b"png") == {"actions": []}


def test_bad_request_does_not_burn_the_key(monkeypatch, pool):
    pool(["keyAAAA1111"])
    monkeypatch.setattr(httpx, "post", lambda *a, **k: _Resp(400, {"error": {"message": "Request payload size exceeds the limit"}}))
    with pytest.raises(RuntimeError):
        gemini.vision_json("p", b"png")
    assert gemini.keys_available()
