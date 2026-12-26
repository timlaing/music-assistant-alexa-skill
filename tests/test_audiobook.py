"""Issue #132: German audiobook/audio drama voice playback."""

import asyncio
import json
from contextlib import asynccontextmanager
from functools import wraps
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest
from music_assistant_models.enums import MediaType, QueueOption
from skill import voice_music as v
from test_radio import handler_input

MODELS = Path(__file__).resolve().parents[1] / "app" / "models"


def run_async(function):
    @wraps(function)
    def run(*args, **kwargs):
        return asyncio.run(function(*args, **kwargs))

    return run


def book(name, uri=None, available=True, authors=("Autor",)):
    return NS(
        name=name,
        uri=uri or f"deezer://audiobook/{name}",
        available=available,
        authors=[NS(name=authors)]
        if isinstance(authors, str)
        else [NS(name=a) for a in authors],
    )


def client_with_books(library=(), catalogue=()):
    return NS(
        music=NS(
            get_library_audiobooks=AsyncMock(return_value=list(library)),
            search=AsyncMock(return_value=NS(audiobooks=list(catalogue))),
        ),
        player_queues=NS(get_active_queue=AsyncMock(return_value=NS(queue_id="echo"))),
        send_command=AsyncMock(),
    )


@pytest.mark.parametrize(
    ("query", "names", "expected"),
    [
        ("Papis Pony", ["Folge 11: Papis Pony"], "Folge 11: Papis Pony"),
        (
            "Folge 11: Papis Pony",
            ["Folge 11: Papis Pony", "Folge 12: Papis Pony"],
            "Folge 11: Papis Pony",
        ),
        (
            "Folge 11 Papis Pony",
            ["Folge 12: Papis Pony", "Folge 11: Papis Pony"],
            "Folge 11: Papis Pony",
        ),
        (
            "Der Weihnachtsmarkt",
            ["Bibi & Tina - Folge 84: Der Weihnachtsmarkt"],
            "Bibi & Tina - Folge 84: Der Weihnachtsmarkt",
        ),
    ],
)
def test_episode_aware_exact_and_series_matching(query, names, expected):
    candidates = [book(name) for name in names]
    assert v.select_audiobook(candidates, query).name == expected


@pytest.mark.parametrize(
    ("query", "names", "message"),
    [
        ("Papis Pony", ["Papis Pony - Der Film"], "could not find"),
        (
            "Papis Pony",
            ["Folge 11: Papis Pony", "Folge 12: Papis Pony"],
            "more than one",
        ),
        ("Not in catalogue", ["Folge 11: Papis Pony"], "could not find"),
    ],
)
def test_unrelated_and_ambiguous_results_are_rejected(query, names, message):
    candidates = [book(name) for name in names]
    with pytest.raises(ValueError, match=message):
        v.select_audiobook(candidates, query)


@run_async
async def test_full_catalogue_search_deduplicates_and_excludes_unavailable(monkeypatch):
    chosen = book("Folge 11: Papis Pony", uri="deezer://audiobook/11")
    client = client_with_books(
        library=[chosen],
        catalogue=[
            chosen,
            book("Folge 11: Papis Pony", uri="deezer://audiobook/11"),
            book("Folge 12: Papis Pony", available=False),
        ],
    )

    @asynccontextmanager
    async def connection():
        yield client

    monkeypatch.setattr(v, "connection", connection)
    prepared = await v.prepare_music("echo", "Papis Pony", kind="audiobook")
    await v.play_music_selection(prepared)

    client.music.search.assert_awaited_once_with(
        "Papis Pony", media_types=[MediaType.AUDIOBOOK], limit=25, library_only=False
    )
    client.music.get_library_audiobooks.assert_awaited_once_with(
        search="Papis Pony", limit=25
    )
    assert prepared["media"] == chosen.uri
    assert prepared["radio"] is False
    assert (
        prepared["announcement"]
        == "Playing the audiobook Folge 11: Papis Pony by Autor."
    )
    client.send_command.assert_awaited_once_with(
        "player_queues/play_media",
        queue_id="echo",
        media=chosen.uri,
        option=QueueOption.REPLACE,
        radio_mode=False,
        shuffle=False,
    )


def test_announce_audiobook_handles_string_authors():
    item = book("Folge 11: Papis Pony", authors="Bibi & Tina")
    assert v.announce("audiobook", item) == (
        "Playing the audiobook Folge 11: Papis Pony by Bibi & Tina."
    )
    item.authors = "Bibi & Tina"
    assert v.announce("audiobook", item) == (
        "Playing the audiobook Folge 11: Papis Pony by Bibi & Tina."
    )


def test_audiobook_intent_is_registered():
    assert v.MUSIC_INTENTS["PlayAudiobookIntent"] == "audiobook"
    assert "PlayAudiobookIntent" in v.HANDLED_INTENTS


def test_empty_audiobook_query_asks_for_a_title():
    hi = handler_input("PlayAudiobookIntent", "")
    with (
        patch.object(v.device_mapping, "get_player_for_device", return_value="echo"),
        patch.object(v.threading, "Thread") as thread,
    ):
        v.VoiceMusicHandler().handle(hi)
    assert hi.response_builder.speak.call_args.args[0] == (
        "Please say an audiobook or audio drama name."
    )
    thread.assert_not_called()


def test_audiobook_intent_announces_and_starts_playback():
    hi = handler_input("PlayAudiobookIntent", "Papis Pony")
    with (
        patch.object(v.device_mapping, "get_player_for_device", return_value="echo"),
        patch.object(v.threading, "Thread") as thread,
        patch.object(
            v,
            "prepare_music",
            AsyncMock(
                return_value={
                    "announcement": "Playing the audiobook Folge 11: Papis Pony.",
                    "media": "deezer://audiobook/11",
                    "queue_id": "echo",
                    "radio": False,
                }
            ),
        ),
    ):
        v.VoiceMusicHandler().handle(hi)
    assert hi.response_builder.speak.call_args.args[0] == (
        "Playing the audiobook Folge 11: Papis Pony."
    )
    thread.return_value.start.assert_called_once()


def test_german_model_declares_audiobook_intent_without_ambiguous_samples():
    model = json.loads((MODELS / "de-DE.json").read_text(encoding="utf-8"))
    intents = model["interactionModel"]["languageModel"]["intents"]
    intent = next(i for i in intents if i["name"] == "PlayAudiobookIntent")
    assert intent["slots"] == [{"name": "query", "type": "AMAZON.SearchQuery"}]
    assert "spiele das hörspiel {query}" in intent["samples"]
    # SearchQuery needs at least one literal-only sample.
    assert any("{query}" not in sample for sample in intent["samples"])

    seen = {}
    for item in intents:
        for sample in item.get("samples", []):
            assert sample not in seen, (sample, item["name"], seen.get(sample))
            seen[sample] = item["name"]
