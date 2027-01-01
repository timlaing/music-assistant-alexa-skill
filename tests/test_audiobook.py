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
        server_info=NS(schema_version=51),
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
        ("Papis Pony", ["Papis Pony - Der Film"], "Papis Pony - Der Film"),
        ("Folge 11 Pony", ["Folge 11: Der Pony Express"], "Folge 11: Der Pony Express"),
        ("Markt", ["Folge 84: Der Weihnachtsmarkt"], "Folge 84: Der Weihnachtsmarkt"),
        (
            "WELT der piraten",
            ["09: Welt der Piraten / Schiffe"],
            "09: Welt der Piraten / Schiffe",
        ),
        (
            "09: Welt der Piraten",
            ["01: Welt der Piraten", "09: Welt der Piraten / Schiffe"],
            "09: Welt der Piraten / Schiffe",
        ),
        (
            "Welt der Piraten",
            ["09: Welt der Piraten / Schiffe", "10: Welt der Piraten"],
            "10: Welt der Piraten",
        ),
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
    ("spoken", "expected"),
    [
        ("bibi und tina folge ein hundert dreizehn", "bibi und tina folge 113"),
        ("bibi und tina folge ein  hundert dreizehn", "bibi und tina folge 113"),
        ("bibi und tina folge ein - hundert - dreizehn", "bibi und tina folge 113"),
        ("bibi und tina ein hundert dreizehn", "bibi und tina 113"),
        ("bibi und tina folge einhundertdreizehn", "bibi und tina folge 113"),
        ("bibi und tina folge hundert dreizehn", "bibi und tina folge 113"),
        ("TKKG Folge zwei hundert vier und dreißig", "TKKG Folge 234"),
        ("TKKG Folge neunundneunzig", "TKKG Folge 99"),
        ("TKKG Folge tausend eins", "TKKG Folge 1001"),
        ("Die Reihe Teil siebzehn", "Die Reihe Teil 17"),
        ("bibi und tina folge fünf und achtzig", "bibi und tina folge 85"),
        ("bibi und tina folge fünfundachtzig", "bibi und tina folge 85"),
        (
            "die schule der magischen tiere folge eins",
            "die schule der magischen tiere folge 1",
        ),
        (
            "der die schule der magischen tiere folge eins",
            "die schule der magischen tiere folge 1",
        ),
        ("Bibi und Tina Folge zweiundzwanzig: Titel", "Bibi und Tina Folge 22: Titel"),
        (
            "Bibi und Tina Folge einhundert: Drei Freunde",
            "Bibi und Tina Folge 100: Drei Freunde",
        ),
        ("Bibi und Tina Folge hundert und drei", "Bibi und Tina Folge 103"),
        ("Bibi und Tina Folge 113", "Bibi und Tina Folge 113"),
        ("Der rätselhafte Fund", "Der rätselhafte Fund"),
        ("Die drei", "Die drei"),
        ("Die drei ???", "Die drei ???"),
        ("Die wilden Hühner zwei!", "Die wilden Hühner zwei!"),
        ("Die wilden Hühner! zwei?", "Die wilden Hühner! zwei?"),
        ("Sieben", "Sieben"),
    ],
)
def test_normalize_spoken_german_episode(spoken, expected):
    assert v.normalize_spoken_episode(spoken) == expected


def test_trailing_episode_handles_unicode_whitespace_and_nondecimal_digits():
    assert v.audiobook_request_parts("Bibi und Tina\u00a0113") == ("bibitina", 113, "")
    assert v.audiobook_request_parts("Series\t23") == ("series", 23, "")
    assert v.audiobook_request_parts("Series ²") == ("", None, "series2")


@pytest.mark.parametrize(
    ("spoken", "search", "episode", "author"),
    [
        (
            "bibi und tina folge ein hundert dreizehn",
            "bibi und tina folge 113",
            113,
            "Bibi und Tina",
        ),
        (
            "bibi und tina ein hundert dreizehn",
            "bibi und tina 113",
            113,
            "Bibi und Tina",
        ),
        (
            "bibi und tina folge fünf und achtzig",
            "bibi und tina folge 85",
            85,
            "Bibi und Tina",
        ),
        (
            "die schule der magischen tiere folge eins",
            "die schule der magischen tiere folge 1",
            1,
            "Die Schule der magischen Tiere",
        ),
    ],
)
@run_async
async def test_logged_voice_queries_select_exact_episode(
    spoken, search, episode, author
):
    chosen = book(f"Folge {episode}: Testtitel", authors=(author,))
    wrong = book(f"Folge {episode + 1}: Anderer Titel", authors=(author,))
    client = client_with_books(catalogue=[wrong, chosen])
    with v.user_route("echo", "child-user"):
        assert await v.find_audiobook(client, spoken) is chosen
    client.music.search.assert_awaited_once_with(
        search,
        media_types=[MediaType.AUDIOBOOK],
        limit=25,
        library_only=False,
        user="child-user",
    )
    client.music.get_library_audiobooks.assert_awaited_once_with(
        search=search, limit=25, user="child-user"
    )
    with pytest.raises(v.AudiobookNotFound):
        v.select_audiobook([wrong], spoken)


@run_async
async def test_spoken_episode_retries_compact_provider_search_with_mapped_user():
    chosen = book("Folge 113: Der rätselhafte Fund")
    chosen.authors = ["Bibi und Tina", "Dirk Petrick"]
    wrong = book("Folge 126: Andere Geschichte", authors=("Bibi und Tina",))
    client = client_with_books()
    client.music.search.side_effect = [
        NS(audiobooks=[wrong]),
        NS(audiobooks=[wrong, chosen]),
    ]
    with v.user_route("echo", "child-user"):
        assert (
            await v.find_audiobook(client, "bibi und tina folge ein hundert dreizehn")
            is chosen
        )
    calls = client.music.search.await_args_list
    assert [call.args[0] for call in calls] == [
        "bibi und tina folge 113",
        "bibi tina 113",
    ]
    assert all(call.kwargs["user"] == "child-user" for call in calls)
    assert all(call.kwargs["library_only"] is False for call in calls)


def test_numbered_school_of_magic_animals_title_matches_logged_query():
    chosen = book(
        "01: Die Schule der magischen Tiere - Teil 01",
        authors=("Margit Auer", "Die Schule der magischen Tiere"),
    )
    wrong = book(
        "02: Die Schule der magischen Tiere - Teil 01",
        authors=("Margit Auer", "Die Schule der magischen Tiere"),
    )
    assert (
        v.select_audiobook(
            [wrong, chosen], "der die schule der magischen tiere folge eins"
        )
        is chosen
    )


@run_async
async def test_number_word_title_retries_original_query_if_needed():
    chosen = book("Die wilden Hühner zwei")
    client = client_with_books()
    client.music.search.side_effect = [NS(audiobooks=[]), NS(audiobooks=[chosen])]
    assert await v.find_audiobook(client, "Die wilden Hühner zwei") is chosen
    assert [call.args[0] for call in client.music.search.await_args_list] == [
        "Die wilden Hühner 2",
        "Die wilden Hühner zwei",
    ]


@pytest.mark.parametrize(
    "query",
    [
        "Bibi und Tina Folge 113",
        "Bibi & Tina Folge 113",
        "Bibi Tina Folge 113",
        "Bibi Tina 113",
        "Bibi und Tina Folge 113 Der rätselhafte Fund",
    ],
)
def test_series_and_episode_match_separate_author_metadata(query):
    chosen = book(
        "Folge 113: Der rätselhafte Fund", authors=("Bibi und Tina", "Dirk Petrick")
    )
    others = [
        book("Folge 112: Andere Geschichte", authors=("Bibi und Tina",)),
        book("Folge 113: Andere Geschichte", authors=("Andere Reihe",)),
    ]
    assert v.select_audiobook([*others, chosen], query) is chosen


def test_query_matches_author_and_title_fields():
    chosen = book("Eulen - Jäger der Nacht", authors=("Was ist was",))
    assert v.select_audiobook([chosen], "Was ist was Eulen") is chosen


def test_query_matches_author_and_alias_title_fields():
    rep = book("Jäger der Nacht", authors=("Was ist was",))
    assert (
        v.select_audiobook(
            [rep], "Was ist was Eulen", aliases=[(rep, "Eulen - Jäger der Nacht")]
        )
        is rep
    )


def test_query_does_not_combine_episode_and_title_from_different_aliases():
    item = book("02: Eulen", authors=("Was ist was",))
    with pytest.raises(v.AudiobookNotFound):
        v.select_audiobook(
            [item], "01: Was ist was Eulen", aliases=[(item, "01: Schiffe")]
        )


def test_series_episode_matching_rejects_unrelated_or_ambiguous_author():
    unrelated = book("Folge 113: Andere Geschichte", authors=("Andere Reihe",))
    with pytest.raises(v.AudiobookNotFound):
        v.select_audiobook([unrelated], "Bibi Tina 113")
    candidates = [
        book("Folge 113: Erste Ausgabe", authors=("Bibi und Tina",)),
        book("Folge 113: Zweite Ausgabe", authors=("Bibi & Tina",)),
    ]
    with pytest.raises(ValueError, match="more than one"):
        v.select_audiobook(candidates, "Bibi Tina 113")


@run_async
async def test_series_episode_retries_catalogue_with_compact_query():
    chosen = book("Folge 113: Der rätselhafte Fund", authors=("Bibi und Tina",))
    client = client_with_books()
    client.music.search.side_effect = [NS(audiobooks=[]), NS(audiobooks=[chosen])]
    with v.user_route("echo", "child-user"):
        assert await v.find_audiobook(client, "Bibi und Tina Folge 113") is chosen
    calls = client.music.search.await_args_list
    assert [call.args[0] for call in calls] == [
        "Bibi und Tina Folge 113",
        "Bibi Tina 113",
    ]
    assert all(call.kwargs["user"] == "child-user" for call in calls)
    assert all(call.kwargs["library_only"] is False for call in calls)
    assert client.music.get_library_audiobooks.await_count == 1


@pytest.mark.parametrize(
    ("query", "names", "message"),
    [
        (
            "Folge 11",
            ["Folge 11: Papis Pony", "Folge 11: Der Pony Express"],
            "more than one",
        ),
        (
            "Papis Pony",
            ["Folge 11: Papis Pony", "Folge 12: Papis Pony"],
            "more than one",
        ),
        ("Not in catalogue", ["Folge 11: Papis Pony"], "could not find"),
        (
            "Welt der Piraten",
            ["09: Welt der Piraten / Schiffe", "10: Welt der Piraten / Inseln"],
            "more than one",
        ),
        ("03: Welt der Piraten", ["09: Welt der Piraten / Schiffe"], "could not find"),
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
        start_item="1",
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
async def test_numbered_audiobook_uses_mapped_user_and_paged_library(caplog):
    chosen = book("09: Welt der Piraten / Schiffe")
    client = client_with_books()
    first_page = [book(f"Unrelated {number}") for number in range(100)]
    client.music.get_library_audiobooks.side_effect = [[], first_page, [chosen]]
    with caplog.at_level("INFO"), v.user_route("echo", "child-user"):
        assert await v.find_audiobook(client, "welt der piraten") is chosen
    client.music.search.assert_awaited_once_with(
        "welt der piraten",
        media_types=[MediaType.AUDIOBOOK],
        limit=25,
        library_only=False,
        user="child-user",
    )
    assert client.music.get_library_audiobooks.await_count == 3
    assert client.music.get_library_audiobooks.await_args_list[0].kwargs == {
        "search": "welt der piraten",
        "limit": 25,
        "user": "child-user",
    }
    for offset, actual in zip(
        (0, 100), client.music.get_library_audiobooks.await_args_list[1:], strict=True
    ):
        assert actual.kwargs == {
            "limit": 100,
            "offset": offset,
            "order_by": "sort_name",
            "user": "child-user",
        }
    assert "scanned=101" in caplog.text
    assert "user=child-user" in caplog.text
    assert "welt der piraten" in caplog.text


@pytest.mark.parametrize(
    ("query", "library_title"),
    [
        ("The Example", "The Example"),
        ("Bibi und Tina Folge dreiundzwanzig", "Bibi und Tina Folge 23"),
        ("Bibi und Tina Folge dreiundzwanzig", "Bibi und Tina Folge dreiundzwanzig"),
    ],
)
@run_async
async def test_audiobook_catalogue_deadline_preserves_exact_library_match(
    query, library_title
):
    chosen = book(library_title)
    client = client_with_books(library=[chosen])

    async def stalled_search(*args, **kwargs):
        await asyncio.Future()

    client.music.search.side_effect = stalled_search
    assert await asyncio.wait_for(v.find_audiobook(client, query), 3) is chosen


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
async def test_spoken_episode_timeout_rejects_distinct_exact_matches():
    client = client_with_books(
        library=[
            book("Bibi und Tina Folge 23", uri="library://audiobook/1"),
            book(
                "Bibi und Tina Folge dreiundzwanzig",
                uri="library://audiobook/2",
            ),
        ]
    )
    client.music.search.side_effect = TimeoutError

    with pytest.raises(TimeoutError):
        await v.find_audiobook(client, "Bibi und Tina Folge dreiundzwanzig")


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


def test_announce_audiobook_in_german():
    item = book("Folge 113: Der rätselhafte Fund", authors=("Bibi und Tina",))
    assert v.announce("audiobook", item, "de-DE") == (
        "Ich spiele Folge 113: Der rätselhafte Fund von Bibi und Tina."
    )
    assert v.announce("audiobook", item, "en-US") == (
        "Playing the audiobook Folge 113: Der rätselhafte Fund by Bibi und Tina."
    )


@run_async
async def test_prepare_german_audiobook_response(monkeypatch):
    item = book("Folge 113: Der rätselhafte Fund", authors=("Bibi und Tina",))
    client = client_with_books(catalogue=[item])

    @asynccontextmanager
    async def connection():
        yield client

    monkeypatch.setattr(v, "connection", connection)
    selection = await v.prepare_music(
        "echo", "Der rätselhafte Fund", kind="audiobook", locale="de-DE"
    )
    assert selection["announcement"] == (
        "Ich spiele Folge 113: Der rätselhafte Fund von Bibi und Tina."
    )


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (v.AudiobookNotFound("not found"), "Ich konnte das Hörspiel nicht finden."),
        (
            v.AudiobookAmbiguous("multiple"),
            "Ich habe mehrere Hörspiele gefunden. Bitte nenne den genaueren Titel.",
        ),
    ],
)
def test_german_audiobook_lookup_errors_are_localized(error, expected):
    hi = handler_input("PlayAudiobookIntent", "Bibi Tina 113")
    hi.request_envelope.request.locale = "de-DE"
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(v, "prepare_music", AsyncMock(side_effect=error)) as prepare,
    ):
        v.VoiceMusicHandler().handle(hi)
    assert prepare.await_args.kwargs["locale"] == "de-DE"
    assert hi.response_builder.speak.call_args.args[0] == expected


def test_audiobook_intent_is_registered():
    assert v.MUSIC_INTENTS["PlayAudiobookIntent"] == "audiobook"
    assert "PlayAudiobookIntent" in v.HANDLED_INTENTS


def test_empty_audiobook_query_asks_for_a_title():
    hi = handler_input("PlayAudiobookIntent", "")
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", None)),
        patch.object(v.threading, "Thread") as thread,
    ):
        v.VoiceMusicHandler().handle(hi)
    assert hi.response_builder.speak.call_args.args[0] == (
        "Please say an audiobook or audio drama name."
    )
    thread.assert_not_called()


def test_empty_german_audiobook_query_keeps_dialog_open():
    hi = handler_input("PlayAudiobookIntent", "")
    hi.request_envelope.request.locale = "de-DE"
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(v, "prepare_music", AsyncMock()) as prepare,
        patch.object(v.threading, "Thread") as thread,
    ):
        v.VoiceMusicHandler().handle(hi)
    prompt = "Welches Hörspiel möchtest du hören?"
    hi.response_builder.speak.assert_called_once_with(prompt)
    hi.response_builder.ask.assert_called_once_with(prompt)
    directive = hi.response_builder.add_directive.call_args.args[0]
    assert directive.slot_to_elicit == "query"
    hi.response_builder.set_should_end_session.assert_called_once_with(False)
    prepare.assert_not_awaited()
    thread.assert_not_called()


def test_dialog_answer_uses_current_echo_user():
    hi = handler_input("PlayAudiobookIntent", "Bibi und Tina Folge 23")
    hi.request_envelope.request.locale = "de-DE"
    hi.request_envelope.request.dialog_state = "IN_PROGRESS"

    async def prepare(player, query, kind, **kwargs):
        assert (player, query, kind) == (
            "echo-child",
            "Bibi und Tina Folge 23",
            "audiobook",
        )
        assert v.user_args() == {"user": "child"}
        return {"announcement": "Ich spiele Folge 23."}

    with (
        patch.object(
            v.device_mapping, "get_route", return_value=("echo-child", "child")
        ),
        patch.object(v, "prepare_music", side_effect=prepare),
        patch.object(v.threading, "Thread") as thread,
    ):
        v.VoiceMusicHandler().handle(hi)
    hi.response_builder.speak.assert_called_once_with("Ich spiele Folge 23.")
    hi.response_builder.set_should_end_session.assert_called_once_with(True)
    thread.return_value.start.assert_called_once()


def test_german_audiobook_dialog_model_declares_slot_prompt():
    model = json.loads((MODELS / "de-DE.json").read_text(encoding="utf-8"))[
        "interactionModel"
    ]
    assert model["dialog"]["delegationStrategy"] == "SKILL_RESPONSE"
    dialog = model["dialog"]["intents"][0]
    assert dialog["name"] == "PlayAudiobookIntent"
    slot = dialog["slots"][0]
    assert slot["name"] == "query"
    assert slot["elicitationRequired"] is True
    prompt = model["prompts"][0]
    assert slot["prompts"]["elicitation"] == prompt["id"]
    assert prompt["variations"][0]["value"] == "Welches Hörspiel möchtest du hören?"


def test_ambiguous_audiobook_reads_three_choices_and_keeps_session_open():
    hi = handler_input("PlayAudiobookIntent", "Asterix und Obelix")
    hi.request_envelope.request.locale = "de-DE"
    hi.attributes_manager = NS(session_attributes={})
    choices = [
        book("Asterix und Obelix 1"),
        book("Asterix und Obelix 2"),
        book("Asterix und Obelix bei den Affen"),
        book("Asterix und Obelix 4"),
    ]
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(
            v,
            "prepare_music",
            AsyncMock(side_effect=v.AudiobookAmbiguous("multiple", choices)),
        ),
    ):
        v.VoiceMusicHandler().handle(hi)
    prompt = (
        "Ich habe mehrere Hörspiele gefunden: Asterix und Obelix 1, "
        "Asterix und Obelix 2, Asterix und Obelix bei den Affen. "
        "Welches Hörspiel möchtest du hören?"
    )
    hi.response_builder.speak.assert_called_once_with(prompt)
    hi.response_builder.ask.assert_called_once_with(prompt)
    assert hi.attributes_manager.session_attributes[v.AUDIOBOOK_CHOICES_KEY] == [
        item.name for item in choices[:3]
    ]
    hi.response_builder.set_should_end_session.assert_called_once_with(False)


def test_ambiguous_audiobook_duplicate_titles_get_distinct_labels():
    hi = handler_input("PlayAudiobookIntent", "Asterix")
    hi.request_envelope.request.locale = "de-DE"
    hi.attributes_manager = NS(session_attributes={})
    choices = [
        book("Asterix", uri="deezer://audiobook/1"),
        book("Asterix", uri="deezer://audiobook/2"),
    ]
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(
            v,
            "prepare_music",
            AsyncMock(side_effect=v.AudiobookAmbiguous("multiple", choices)),
        ),
    ):
        v.VoiceMusicHandler().handle(hi)
    assert hi.attributes_manager.session_attributes[v.AUDIOBOOK_CHOICES_KEY] == [
        "Asterix (1)",
        "Asterix (2)",
    ]
    items = hi.attributes_manager.session_attributes[v.AUDIOBOOK_PENDING_ITEMS_KEY]
    assert [item["uri"] for item in items] == [c.uri for c in choices]


def test_audiobook_choice_resolves_stored_item_directly():
    hi = handler_input("PlayAudiobookIntent", "Nummer zwei")
    hi.request_envelope.request.locale = "de-DE"
    hi.attributes_manager = NS(
        session_attributes={
            v.AUDIOBOOK_CHOICES_KEY: ["Asterix (1)", "Asterix (2)"],
            v.AUDIOBOOK_PENDING_ITEMS_KEY: [
                {"name": "Asterix", "uri": "deezer://audiobook/1", "authors": ["A"]},
                {"name": "Asterix", "uri": "deezer://audiobook/2", "authors": ["B"]},
            ],
        }
    )
    selection = {
        "announcement": "Ich spiele Asterix von B.",
        "media": "deezer://audiobook/2",
        "queue_id": "echo",
        "radio": False,
    }
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(v.threading, "Thread"),
        patch.object(
            v, "prepare_audiobook_item", AsyncMock(return_value=selection)
        ) as prepare_item,
        patch.object(v, "prepare_music", AsyncMock()) as prepare_music,
    ):
        v.VoiceMusicHandler().handle(hi)
    prepare_item.assert_awaited_once_with(
        "echo",
        {"name": "Asterix", "uri": "deezer://audiobook/2", "authors": ["B"]},
        "de-DE",
    )
    prepare_music.assert_not_awaited()
    assert hi.response_builder.speak.call_args.args[0] == selection["announcement"]


def test_audiobook_suggestion_plays_selected_edition_without_search():
    suggestion = book("Asterix", uri="deezer://audiobook/1")
    hi = handler_input("AudiobookSuggestionsIntent", "")
    hi.request_envelope.request.locale = "de-DE"
    hi.attributes_manager = NS(session_attributes={})
    reply = handler_input("PlayAudiobookIntent", "eins")
    reply.request_envelope.request.locale = "de-DE"
    reply.attributes_manager = hi.attributes_manager
    handler = v.VoiceMusicHandler()
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(v, "_suggestion_items", AsyncMock(return_value=[suggestion])),
        patch.object(v, "start_after_answer"),
        patch.object(
            v,
            "prepare_audiobook_item",
            AsyncMock(return_value={"announcement": "Asterix"}),
        ) as prepare_item,
        patch.object(v, "prepare_music", AsyncMock()) as prepare_music,
    ):
        handler.handle(hi)
        handler.handle(reply)
    assert prepare_item.await_args.args[1]["uri"] == suggestion.uri
    prepare_music.assert_not_awaited()


def test_audiobook_choice_invalid_reprompts():
    hi = handler_input("PlayAudiobookIntent", "Unbekannt")
    hi.request_envelope.request.locale = "de-DE"
    hi.attributes_manager = NS(
        session_attributes={v.AUDIOBOOK_CHOICES_KEY: ["Asterix (1)", "Asterix (2)"]}
    )
    with patch.object(v.device_mapping, "get_route", return_value=("echo", "child")):
        v.VoiceMusicHandler().handle(hi)
    assert hi.response_builder.speak.call_args.args[0] == (
        "Ich habe mehrere Hörspiele gefunden: Asterix (1), Asterix (2). "
        "Welches Hörspiel möchtest du hören?"
    )
    assert v.AUDIOBOOK_CHOICES_KEY in hi.attributes_manager.session_attributes


def test_audiobook_choice_falls_back_to_query_without_stored_items():
    hi = handler_input("PlayAudiobookIntent", "Asterix")
    hi.request_envelope.request.locale = "de-DE"
    hi.attributes_manager = NS(
        session_attributes={v.AUDIOBOOK_CHOICES_KEY: ["Asterix"]}
    )
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(v.threading, "Thread"),
        patch.object(
            v,
            "prepare_music",
            AsyncMock(
                return_value={
                    "announcement": "Ich spiele Asterix.",
                    "media": "deezer://audiobook/1",
                    "queue_id": "echo",
                    "radio": False,
                }
            ),
        ) as prepare_music,
    ):
        v.VoiceMusicHandler().handle(hi)
    assert prepare_music.await_args.args[1] == "Asterix"


@run_async
async def test_prepare_audiobook_item_announces_and_preserves_chapter(monkeypatch):
    client = client_with_books()

    @asynccontextmanager
    async def connection():
        yield client

    monkeypatch.setattr(v, "connection", connection)
    selection = await v.prepare_audiobook_item(
        "echo",
        {
            "name": "Asterix",
            "uri": "deezer://audiobook/1",
            "authors": ["René Goscinny"],
            "first_chapter": "3",
        },
        "de-DE",
    )
    assert selection["media"] == "deezer://audiobook/1"
    assert selection["announcement"] == "Ich spiele Asterix von René Goscinny."
    assert selection["first_chapter"] == "3"
    assert selection["start_from_beginning"] is True


def test_audiobook_choice_accepts_german_article_ordinals():
    titles = ["Asterix (1)", "Asterix (2)", "Asterix (3)"]
    assert v.audiobook_choice(titles, "die erste") == titles[0]
    assert v.audiobook_choice(titles, "das zweite") == titles[1]
    assert v.audiobook_choice(titles, "die nummer drei") == titles[2]


def test_audiobook_choice_accepts_spoken_label_suffix():
    titles = ["Asterix (1)", "Asterix (2)", "Asterix (3)"]
    assert v.audiobook_choice(titles, "Asterix eins") == titles[0]
    assert v.audiobook_choice(titles, "Asterix Nummer zwei") == titles[1]
    assert v.audiobook_choice(titles, "Asterix drei") == titles[2]


def test_ambiguous_audiobook_labels_avoid_literal_collisions():
    hi = handler_input("PlayAudiobookIntent", "Asterix")
    hi.request_envelope.request.locale = "de-DE"
    hi.attributes_manager = NS(session_attributes={})
    choices = [
        book("Asterix", uri="deezer://audiobook/1"),
        book("Asterix", uri="deezer://audiobook/2"),
        book("Asterix (2)", uri="deezer://audiobook/3"),
    ]
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(
            v,
            "prepare_music",
            AsyncMock(side_effect=v.AudiobookAmbiguous("multiple", choices)),
        ),
    ):
        v.VoiceMusicHandler().handle(hi)
    assert hi.attributes_manager.session_attributes[v.AUDIOBOOK_CHOICES_KEY] == [
        "Asterix (1)",
        "Asterix (3)",
        "Asterix (2)",
    ]
    selection = {
        "announcement": "Ich spiele Asterix (2).",
        "media": "deezer://audiobook/3",
        "queue_id": "echo",
        "radio": False,
    }
    hi2 = handler_input("PlayAudiobookIntent", "Nummer drei")
    hi2.request_envelope.request.locale = "de-DE"
    hi2.attributes_manager = hi.attributes_manager
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(v.threading, "Thread"),
        patch.object(
            v, "prepare_audiobook_item", AsyncMock(return_value=selection)
        ) as prepare_item,
    ):
        v.VoiceMusicHandler().handle(hi2)
    assert prepare_item.await_args.args[1]["uri"] == "deezer://audiobook/3"


def test_audiobook_choice_accepts_compound_german_number():
    titles = ["Reihe 101", "Reihe 1"]
    assert v.audiobook_choice_query("Reihe hundert eins") == "Reihe 101"
    assert v.audiobook_choice_query("Reihe hundert drei") == "Reihe 103"
    assert v.audiobook_choice(titles, "Reihe hundert eins") == titles[0]


def test_ambiguous_labels_avoid_normalized_title_collisions():
    items = [book("Asterix"), book("Asterix"), book("Asterix 2")]
    labels = v._audiobook_choice_labels(items)
    assert labels == ["Asterix (1)", "Asterix (3)", "Asterix 2"]
    assert v.audiobook_choice_match(labels, "Asterix zwei") == 2


def test_audiobook_choice_prefers_exact_literal_title():
    titles = ["Die wilden Hühner zwei", "Die wilden Hühner (2)"]
    assert v.audiobook_choice(titles, "Die wilden Hühner zwei") == titles[0]


def test_audiobook_choice_handles_punctuation_before_spoken_suffix():
    titles = ["Bibi & Tina (1)", "Bibi & Tina (2)"]
    assert v.audiobook_choice(titles, "Bibi & Tina zwei") == titles[1]


def test_audiobook_choice_accepts_spoken_number_and_title():
    titles = ["Asterix und Obelix 1", "Asterix und Obelix 2", "Bei den Affen"]
    assert v.audiobook_choice(titles, "eins") == titles[0]
    assert v.audiobook_choice(titles, "Nummer zwei") == titles[1]
    assert v.audiobook_choice(titles, "das bei den Affen") == titles[2]


def test_audiobook_intent_announces_and_starts_playback():
    hi = handler_input("PlayAudiobookIntent", "Papis Pony")
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", None)),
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
    expected_slot = {"name": "query", "type": "AMAZON.SearchQuery"}
    if locale == "de-DE":
        expected_slot["samples"] = ["{query}"]
    assert intent["slots"] == [expected_slot]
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


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (35, {"start_item": "3"}),
        (51, {"start_item": "3", "shuffle": False}),
        (101, {"start_item": "3", "shuffle": False}),
        (
            102,
            {"start_position": 0, "shuffle": False, "require_schema": 102},
        ),
    ],
)
@run_async
async def test_restart_uses_negotiated_server_schema(schema, expected):
    client = NS(server_info=NS(schema_version=schema), send_command=AsyncMock())
    item = NS(metadata=NS(chapters=[NS(position=4, start=30), NS(position=3, start=0)]))
    with v.user_route("echo", "child"):
        await v.play_without_radio(
            client,
            "echo",
            "deezer://audiobook/11",
            QueueOption.REPLACE,
            start_from_beginning=True,
            first_chapter=v.first_audiobook_chapter(item),
        )
    client.send_command.assert_awaited_once_with(
        "player_queues/play_media",
        queue_id="echo",
        media="deezer://audiobook/11",
        option=QueueOption.REPLACE,
        radio_mode=False,
        user="child",
        **expected,
    )


@run_async
async def test_legacy_start_item_matches_the_real_pinned_client():
    from inspect import signature
    from music_assistant_client.player_queues import PlayerQueues

    # A strict client signature check prevents another mocked unsupported
    # play_media field slipping into the legacy branch.
    params = signature(PlayerQueues.play_media).parameters
    assert "start_item" in params
    assert "start_position" not in params
    client = NS(server_info=NS(schema_version=35), send_command=AsyncMock())
    await v.play_without_radio(
        client,
        "echo",
        "deezer://audiobook/11",
        QueueOption.REPLACE,
        start_from_beginning=True,
    )
    args = client.send_command.await_args.kwargs
    signature(PlayerQueues.play_media).bind(None, **args)
    assert args["start_item"] == "1"


@pytest.mark.parametrize("failure_point", ["start", "wait"])
def test_failed_native_resume_releases_handoff(monkeypatch, failure_point):
    import shared_store

    player = f"failed-resume-{failure_point}"

    def fail(*args, **kwargs):
        raise RuntimeError("resume failed")

    if failure_point == "start":
        monkeypatch.setattr(v.threading.Thread, "start", fail)
    else:
        monkeypatch.setattr(v, "run_after_response", lambda *args: None)
        monkeypatch.setattr(shared_store, "wait_resume_stream", fail)

    with pytest.raises(RuntimeError, match="resume failed"):
        v.resume_native_audiobook(NS(), player, "queue")

    assert not shared_store.claim_resume_stream(player, "https://example.com/new")


def test_failed_native_resume_preserves_newer_handoff(monkeypatch):
    import shared_store

    player = "superseded-failed-resume"
    newer = None

    def replace_and_fail(*args):
        nonlocal newer
        newer = shared_store.begin_resume_handoff(player)
        raise RuntimeError("resume failed")

    monkeypatch.setattr(v, "run_after_response", replace_and_fail)
    try:
        with pytest.raises(RuntimeError, match="resume failed"):
            v.resume_native_audiobook(NS(), player, "queue")
        assert newer is not None
        assert shared_store.claim_resume_stream(player, "https://example.com/new")
        assert (
            shared_store.wait_resume_stream(player, newer, timeout=0)
            == "https://example.com/new"
        )
    finally:
        if newer is not None:
            shared_store.cancel_resume_handoff(player, newer)
