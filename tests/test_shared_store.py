"""Tests for shared_store live-page and per-player snapshot helpers."""

import pytest

import shared_store


def test_live_page_tracking(monkeypatch):
    assert shared_store.page_live(None) is False
    assert shared_store.page_live("") is False
    assert shared_store.page_live("Echo Dot 1") is False
    shared_store.mark_page_live(None)
    shared_store.mark_page_live("")
    assert not shared_store._live_pages

    clock = [1000.0]
    monkeypatch.setattr(shared_store.time, "time", lambda: clock[0])
    shared_store.mark_page_live("Echo Dot 1")
    assert shared_store.page_live("Echo Dot 1") is True
    clock[0] += shared_store.LIVE_PAGE_TIMEOUT - 1
    assert shared_store.page_live("Echo Dot 1") is True
    clock[0] += 2
    assert shared_store.page_live("Echo Dot 1") is False


def test_pending_actions_are_queued_per_player():
    shared_store.add_pending(None, "pause")
    shared_store.add_pending("p1", "stream")
    shared_store.add_pending("p1", "pause")
    shared_store.add_pending("p2", "resume")
    assert shared_store.pop_pending("p1") == ["stream", "pause"]
    assert shared_store.pop_pending("p1") == []
    assert shared_store.pop_pending("p2") == ["resume"]
    assert shared_store.pop_pending("missing") == []


def test_reports_are_copied_and_require_a_player(monkeypatch):
    monkeypatch.setattr(shared_store.time, "time", lambda: 1234.5)
    assert shared_store.get_report("p1") is None
    shared_store.set_report(None, "PLAYING", 1000, "https://x/a.mp3")
    assert not shared_store._reports

    shared_store.set_report("p1", "PLAYING", 1000.9, "https://x/a.mp3")
    report = shared_store.get_report("p1")
    assert report == {
        "activity": "PLAYING",
        "offsetMs": 1000,
        "observedAt": 1234.5,
        "streamUrl": "https://x/a.mp3",
    }
    report["activity"] = "STOPPED"
    assert shared_store.get_report("p1")["activity"] == "PLAYING"

    shared_store.set_report("p1", "STOPPED", 0, "https://x/a.mp3", observed_at=900.0)
    assert shared_store.get_report("p1")["observedAt"] == 900.0


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (None, None),
        ("", None),
        ("https://streams.example.com/music/song.mp3", "/music/song"),
        ("https://streams.example.com/music/song%20name.flac?t=1", "/music/song name"),
        ("https://streams.example.com/a.b/no-extension", "/a.b/no-extension"),
    ],
)
def test_stream_key(url, expected):
    assert shared_store.stream_key(url) == expected


def test_request_scoped_store_and_overrides(monkeypatch):
    shared_store.set_ma({"streamUrl": "https://x/global.mp3", "playerId": "p1"})
    shared_store.set_ma({"streamUrl": "https://x/other.mp3", "playerId": "p2"})
    assert shared_store.request_player() is None
    assert shared_store.store_for(None) is shared_store._ma
    assert shared_store.store_for("p1")["streamUrl"] == "https://x/global.mp3"

    shared_store.set_request_player("p1")
    assert shared_store.request_player() == "p1"
    assert shared_store._store["streamUrl"] == "https://x/global.mp3"
    assert shared_store._by_player is shared_store._player_snapshots

    monkeypatch.setattr(shared_store, "_store", {"streamUrl": "https://x/scoped.mp3"})
    assert shared_store.get_player_snapshot("p1")["streamUrl"] == "https://x/scoped.mp3"

    shared_store.set_request_player(None)
    monkeypatch.setattr(
        shared_store, "_store", {"streamUrl": "https://x/new-global.mp3"}
    )
    assert shared_store.get_ma()["streamUrl"] == "https://x/new-global.mp3"
    monkeypatch.setattr(shared_store, "_by_player", {})
    assert "p2" in shared_store._by_player


def test_set_ma_preserves_timestamps_for_the_same_stream(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(shared_store.time, "time", lambda: clock[0])
    first = shared_store.set_ma(
        {
            "playerId": "p1",
            "streamUrl": "http://ma.local:8097/a/song.flac?token=1",
            "title": "Same Title",
        }
    )
    snap = shared_store.get_player_snapshot("p1")
    assert (snap["streamFirstSeen"], snap["streamAt"]) == (1000.0, 1000.0)
    assert snap["streamTitle"] == "Same Title"

    clock[0] = 1050.0
    second = shared_store.set_ma(
        {
            "playerId": "p1",
            "streamUrl": "https://streams.example.com/a/song.mp3?token=1",
            "title": "Different Title",
        }
    )
    assert second == first + 1
    snap = shared_store.get_player_snapshot("p1")
    assert (snap["streamFirstSeen"], snap["streamAt"]) == (1000.0, 1000.0)
    assert snap["streamTitle"] == "Same Title"

    clock[0] = 1100.0
    shared_store.set_ma(
        {"playerId": "p1", "streamUrl": "https://streams.example.com/a/other.mp3"}
    )
    snap = shared_store.get_player_snapshot("p1")
    assert (snap["streamFirstSeen"], snap["streamAt"]) == (1100.0, 1100.0)
    assert snap["streamTitle"] is None


def test_set_ma_uses_global_history_and_clears_snapshots_when_unscoped(monkeypatch):
    monkeypatch.setattr(shared_store.time, "time", lambda: 500.0)
    shared_store.set_ma(
        {"playerId": "p1", "streamUrl": "https://x/a.mp3", "title": "First"}
    )
    shared_store._player_snapshots.clear()
    # The global _ma still belongs to p1, so its timestamps are reused.
    shared_store.set_ma(
        {"playerId": "p1", "streamUrl": "https://x/a.mp3", "title": "Second"}
    )
    snap = shared_store.get_player_snapshot("p1")
    assert (snap["streamFirstSeen"], snap["streamTitle"]) == (500.0, "First")

    # A push without a player or parseable player clears all per-player snapshots.
    shared_store.set_ma({"playerId": 42, "streamUrl": "https://x/b.mp3"})
    assert shared_store._player_snapshots == {}
    assert shared_store.get_ma()["playerId"] is None
