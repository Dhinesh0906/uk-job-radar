"""Tests for 11-key Ollama Cloud exhaustion rotation and ring reset."""

from backend.llm_scorer import OllamaCloudKeyPool, load_ollama_cloud_keys
from backend.config import OLLAMA_KEYS_FILE


def test_key_pool_rotates_and_resets_when_all_exhausted():
    pool = OllamaCloudKeyPool(["k0", "k1", "k2"])

    idx0, k0 = pool.next_key()
    assert (idx0, k0) == (0, "k0")
    assert pool.mark_exhausted(idx0, "http_429") is False

    idx1, k1 = pool.next_key()
    assert (idx1, k1) == (1, "k1")
    assert pool.mark_exhausted(idx1, "http_429") is False

    idx2, k2 = pool.next_key()
    assert (idx2, k2) == (2, "k2")
    # Exhausting the last key resets all keys and starts back at index 0
    assert pool.mark_exhausted(idx2, "http_429") is True
    assert pool.cycles_completed == 1

    idx_reset, k_reset = pool.next_key()
    assert (idx_reset, k_reset) == (0, "k0")


def test_loads_eleven_keys_from_ollama_env():
    if OLLAMA_KEYS_FILE.exists():
        keys = load_ollama_cloud_keys(OLLAMA_KEYS_FILE)
        assert len(keys) == 11


def test_dead_keys_are_parked_and_pool_reports_empty_when_all_dead():
    pool = OllamaCloudKeyPool(["k0", "k1"])
    idx0, _ = pool.next_key()
    pool.mark_exhausted(idx0, "http_402")
    idx1, _ = pool.next_key()
    assert idx1 == 1
    pool.mark_exhausted(idx1, "http_401")
    # No live key left: caller should skip cloud entirely instead of looping the ring
    assert pool.next_key() is None
    assert pool.has_live_keys() is False
    st = pool.status()
    assert st["available_keys"] == 0 and st["dead_keys"] == 2


def test_dead_key_does_not_block_rotation_of_live_keys():
    pool = OllamaCloudKeyPool(["k0", "k1", "k2"])
    pool.mark_exhausted(0, "http_402")
    assert pool.next_key()[0] == 1
    assert pool.mark_exhausted(1, "http_429") is False
    assert pool.next_key()[0] == 2
    # last live key exhausted -> ring resets over live keys only
    assert pool.mark_exhausted(2, "http_429") is True
    assert pool.next_key()[0] == 1
