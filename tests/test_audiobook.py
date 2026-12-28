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
from music_assistant_models.media_items import Audiobook, ProviderMapping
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
            "La vuelta",
            ["Saga - Capítulo 11: La vuelta"],
            "Saga - Capítulo 11: La vuelta",
        ),
        ("Le retour", ["Épisode 11: Le retour"], "Épisode 11: Le retour"),
        ("Il ritorno", ["Capitolo 11: Il ritorno"], "Capitolo 11: Il ritorno"),
        ("A volta", ["Episódio 11: A volta"], "Episódio 11: A volta"),
        (
            "Folge 11",
            ["Folge 11: Papis Pony", "Folge 12: Ausritt"],
            "Folge 11: Papis Pony",
        ),
        (
            "Bibi & Tina Folge 11",
            ["Bibi & Tina - Folge 11: Papis Pony", "Bibi & Tina - Folge 12: Ausritt"],
            "Bibi & Tina - Folge 11: Papis Pony",
        ),
        (
            "Papis Pony Folge 11",
            ["Folge 11: Papis Pony", "Papis Pony - Folge 11: Ein neuer Anfang"],
            "Folge 11: Papis Pony",
        ),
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
        ("Folge 11 Pony", ["Folge 11: Der Pony Express"], "could not find"),
        (
            "Folge 11",
            ["Folge 11: Papis Pony", "Folge 11: Der Pony Express"],
            "more than one",
        ),
        ("Markt", ["Folge 84: Der Weihnachtsmarkt"], "could not find"),
        (
            "Papis Pony",
            ["Folge 11: Papis Pony", "Folge 12: Papis Pony"],
            "more than one",
        ),
        ("Not in catalogue", ["Folge 11: Papis Pony"], "could not find"),
        (
            "La vuelta",
            ["Capítulo 11: La vuelta", "Capítulo 12: La vuelta"],
            "more than one",
        ),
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


@pytest.mark.parametrize(
    "library_name", ["Folge 11: Papis Pony", "Papis Pony (ungekürzt)"]
)
@run_async
async def test_find_audiobook_serializes_searches_and_merges_provider_identity(
    library_name,
):
    mapping = ProviderMapping(
        item_id="11", provider_domain="deezer", provider_instance="deezer-instance"
    )
    library = Audiobook(
        item_id="42",
        provider="library",
        name=library_name,
        provider_mappings={mapping},
    )
    catalogue = Audiobook(
        item_id="11",
        provider="deezer",
        name="Folge 11: Papis Pony",
        provider_mappings={mapping},
    )
    assert library.uri != catalogue.uri
    client = client_with_books(catalogue=[catalogue])
    library_completed = False

    async def search_library(**kwargs):
        nonlocal library_completed
        await asyncio.sleep(0)
        library_completed = True
        return [library]

    async def search_catalogue(*args, **kwargs):
        assert library_completed
        return NS(audiobooks=[catalogue])

    client.music.get_library_audiobooks.side_effect = search_library
    client.music.search.side_effect = search_catalogue

    assert await v.find_audiobook(client, "Papis Pony") is library


@run_async
async def test_audiobook_catalogue_deadline_preserves_exact_library_match():
    chosen = book("The Example")
    client = client_with_books(library=[chosen])

    async def stalled_search(*args, **kwargs):
        await asyncio.Future()

    client.music.search.side_effect = stalled_search
    assert await asyncio.wait_for(v.find_audiobook(client, "The Example"), 3) is chosen


@pytest.mark.parametrize(
    "library",
    [
        [book("Unrelated")],
        [book("The Example", available=False)],
        [
            book("The Example", uri="library://audiobook/1"),
            book("The Example", uri="library://audiobook/2"),
        ],
    ],
)
@run_async
async def test_audiobook_catalogue_timeout_requires_unique_available_exact_match(
    library,
):
    client = client_with_books(library=library)
    client.music.search.side_effect = TimeoutError

    with pytest.raises(TimeoutError):
        await v.find_audiobook(client, "The Example")


@run_async
async def test_find_audiobook_keeps_provider_instances_distinct():
    books = [
        Audiobook(
            item_id="book.m4b",
            provider=instance,
            name="Folge 11: Papis Pony",
            provider_mappings={
                ProviderMapping(
                    item_id="book.m4b",
                    provider_domain="filesystem_local",
                    provider_instance=instance,
                )
            },
        )
        for instance in ("filesystem_local--one", "filesystem_local--two")
    ]
    client = client_with_books(catalogue=books)

    with pytest.raises(ValueError, match="more than one"):
        await v.find_audiobook(client, "Papis Pony")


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


SEARCH_QUERY_LOCALES = [
    ("de-DE", "spiele das hörspiel {query}"),
    ("en-AU", "play the audiobook {query}"),
    ("en-CA", "play the audiobook {query}"),
    ("en-GB", "play the audiobook {query}"),
    ("en-IN", "play the audiobook {query}"),
    ("en-US", "play the audiobook {query}"),
    ("es-ES", "reproduce el audiolibro {query}"),
    ("es-MX", "reproduce el audiolibro {query}"),
    ("es-US", "reproduce el audiolibro {query}"),
    ("fr-CA", "joue le livre audio {query}"),
    ("fr-FR", "joue le livre audio {query}"),
    ("it-IT", "riproduci l'audiolibro {query}"),
    ("pt-BR", "toque o audiolivro {query}"),
]


@pytest.mark.parametrize(("locale", "sample"), SEARCH_QUERY_LOCALES)
def test_supported_locales_declare_audiobook_intent_without_ambiguous_samples(
    locale, sample
):
    model = json.loads((MODELS / f"{locale}.json").read_text(encoding="utf-8"))
    intents = model["interactionModel"]["languageModel"]["intents"]
    intent = next(i for i in intents if i["name"] == "PlayAudiobookIntent")
    assert intent["slots"] == [{"name": "query", "type": "AMAZON.SearchQuery"}]
    assert sample in intent["samples"]
    # SearchQuery needs at least one literal-only sample.
    assert any("{query}" not in s for s in intent["samples"])

    others = {
        item_sample: item["name"]
        for item in intents
        if item["name"] != "PlayAudiobookIntent"
        for item_sample in item.get("samples", [])
    }
    collisions = set(intent["samples"]).intersection(others)
    assert not collisions, collisions


def test_dutch_model_is_excluded_from_search_query_intent():
    # Amazon's AMAZON.SearchQuery slot type does not support nl-NL; adding the
    # intent there would prevent the Dutch interaction model from building.
    model = json.loads((MODELS / "nl-NL.json").read_text(encoding="utf-8"))
    names = {
        item["name"] for item in model["interactionModel"]["languageModel"]["intents"]
    }
    assert "PlayAudiobookIntent" not in names
    assert {path.stem for path in MODELS.glob("*.json")} - {
        locale for locale, _ in SEARCH_QUERY_LOCALES
    } == {"nl-NL"}
