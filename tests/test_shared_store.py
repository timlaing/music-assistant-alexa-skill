"""Tests for the shared streaming store."""

import shared_store


def test_metadata_only_push_updates_same_player_snapshot(monkeypatch):
    stream = (
        "http://192.168.150.133:8097/single/abc/pl0d5d542c029f/item/"
        "G0911B06105306HE.mp3"
    )
    monkeypatch.setattr(shared_store, "_player_snapshots", {})
    monkeypatch.setattr(shared_store, "_ma", None)
    shared_store.set_ma(
        {
            "streamUrl": stream,
            "playerId": "pl0d5d542c029f",
            "title": "planetrock_premhigh",
        }
    )
    shared_store.set_ma(
        {
            "streamUrl": stream,
            "title": "Bon Jovi",
            "artist": "Bad Medicine",
            "imageUrl": "https://cdn.example.com/cover.jpg",
        }
    )
    snapshot = shared_store.get_player_snapshot("pl0d5d542c029f")
    assert snapshot["title"] == "Bon Jovi"
    assert snapshot["artist"] == "Bad Medicine"
    assert snapshot["imageUrl"] == "https://cdn.example.com/cover.jpg"
