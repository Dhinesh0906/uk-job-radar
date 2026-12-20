"""Server shutdown unloads every loaded Ollama model (which stops llama-server)."""

import backend.ollama_lifecycle as lc


class _Resp:
    def __init__(self, data=None, status=200):
        self._data, self.status_code = data or {}, status

    def json(self):
        return self._data


def test_unload_all_models_sends_keep_alive_zero(monkeypatch):
    posted = []
    monkeypatch.setattr(lc.httpx, "get", lambda url, timeout: _Resp({"models": [{"name": "gemma4:31b-it-qat"}, {"name": "qwen"}]}))
    monkeypatch.setattr(lc.httpx, "post", lambda url, json, timeout: posted.append(json) or _Resp())
    assert lc.unload_all_models() == ["gemma4:31b-it-qat", "qwen"]
    assert posted == [{"model": "gemma4:31b-it-qat", "keep_alive": 0}, {"model": "qwen", "keep_alive": 0}]


def test_unload_is_a_noop_when_ollama_is_down(monkeypatch):
    def boom(*a, **k):
        raise OSError("connection refused")
    monkeypatch.setattr(lc.httpx, "get", boom)
    assert lc.unload_all_models() == []


def test_ensure_running_does_not_spawn_when_already_up(monkeypatch):
    monkeypatch.setattr(lc, "is_reachable", lambda timeout=2.0: True)
    monkeypatch.setattr(lc.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("spawned")))
    assert lc.ensure_running() is True
