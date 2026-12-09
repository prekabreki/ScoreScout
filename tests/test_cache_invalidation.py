"""Cache invalidation: content-addressed keys plus analyzer-version bumps.

The web cache key is the SHA-256 of the source bytes combined with
``ANALYZER_VERSION`` (issue #27): editing a file's bytes misses, identical bytes
share one entry regardless of folder, and bumping the version invalidates
everything.
"""

import pytest
from music21 import converter


@pytest.fixture(autouse=True)
def _isolate_cache(tmp_path, monkeypatch):
    import webcache
    import config

    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(webcache, "_analysis_cache", {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    yield


def _score_file(directory, name="tune.musicxml"):
    path = directory / name
    converter.parse("tinyNotation: 4/4 C4 D4 E4 F4").write("musicxml", fp=str(path))
    return path


def test_editing_bytes_misses(tmp_path):
    import webcache

    score_file = _score_file(tmp_path)
    entry = webcache.analyze_and_cache(str(score_file), skip_llm=True)
    assert entry["cached"] is False
    assert webcache._cache_entry_for_path(str(score_file)) is not None

    # Changing the bytes changes the key -> a miss (fresh analysis next time).
    score_file.write_text(
        score_file.read_text(encoding="utf-8") + "<!-- edited -->", encoding="utf-8"
    )
    assert webcache._cache_entry_for_path(str(score_file)) is None


def test_identical_bytes_share_one_entry(tmp_path):
    import webcache

    source = _score_file(tmp_path)
    a = tmp_path / "a"
    b = tmp_path / "b"
    a.mkdir()
    b.mkdir()
    (a / "tune.musicxml").write_bytes(source.read_bytes())
    (b / "tune.musicxml").write_bytes(source.read_bytes())

    first = webcache.analyze_and_cache(str(a / "tune.musicxml"), skip_llm=True)
    assert first["cached"] is False

    second = webcache.analyze_and_cache(str(b / "tune.musicxml"), skip_llm=True)
    assert second["cached"] is True
    assert second["cache_id"] == first["cache_id"]


def test_version_bump_misses(tmp_path, monkeypatch):
    import webcache

    score_file = _score_file(tmp_path)
    webcache.analyze_and_cache(str(score_file), skip_llm=True)
    assert webcache._cache_entry_for_path(str(score_file)) is not None

    monkeypatch.setattr(
        webcache, "ANALYZER_VERSION", webcache.ANALYZER_VERSION + 1
    )
    assert webcache._cache_entry_for_path(str(score_file)) is None
