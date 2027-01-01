"""German music dialogue and audiobook suggestions."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import pytest
from skill import voice_music as v
from test_audiobook import book, run_async
from test_radio import handler_input


def results(**items):
    return NS(**({"tracks": [], "artists": [], "albums": [], "playlists": []} | items))


@pytest.mark.parametrize(
    ("query", "kind", "search_results", "expected"),
    [
        (
            "rock",
            "genre",
            results(playlists=[NS(name="Rock Classics"), NS(name="Rock")]),
            {"Rock"},
        ),
        ("rock", "genre", results(playlists=[NS(name="Rockabye")]), None),
        (
            "rock",
            "genre",
            results(playlists=[NS(name="Rock Classics"), NS(name="Rock Hits")]),
            {"Rock Classics", "Rock Hits"},
        ),
        (
            "Halo",
            "free",
            results(tracks=[NS(name="Halo"), NS(name="Halo Live")]),
            {"Halo"},
        ),
        ("Unknown", "free", results(), None),
    ],
)
def test_free_music_matches(query, kind, search_results, expected):
    client = NS(music=NS(search=AsyncMock(return_value=search_results)))
    if expected is None:
        with pytest.raises(ValueError):
            asyncio.run(v.find_free_music(client, query, kind))
    else:
        _, item = asyncio.run(v.find_free_music(client, query, kind))
        assert item.name in expected


@run_async
async def test_artist_qualifier_falls_back_after_exact_search():
    queen = NS(name="Queen")
    client = NS(
        music=NS(search=AsyncMock(side_effect=[results(), results(artists=[queen])]))
    )
    assert await v.find_free_music(client, "von Queen", "free") == ("artist", queen)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("Meine Lieblingslieder", ("favorites", "")),
        ("meine Playlist Morgen", ("saved_playlist", "Morgen")),
        ("Künstler Queen", ("artist", "Queen")),
        ("Album Jazz", ("album", "Jazz")),
        ("Lied Halo", ("track", "Halo")),
        ("wiedergabeliste Morgen", ("playlist", "Morgen")),
        ("Hip Hop", ("genre", "hip hop")),
    ],
)
def test_music_qualifiers(query, expected):
    assert v.free_music_request(query) == expected


@run_async
async def test_free_music_uses_favorites_path():
    client = NS(
        music=NS(get_library_tracks=AsyncMock(return_value=[NS(uri="test://track/1")]))
    )
    media, _, announcement, _, _ = await v._resolve_music(
        client, "Meine Lieblingslieder", "free", False, "de-DE"
    )
    assert media == ["test://track/1"]
    assert announcement == "Ich spiele deine Lieblingslieder."


@pytest.mark.parametrize(
    ("query", "radio"), [("Lied Halo", True), ("Album Halo", False)]
)
@run_async
async def test_free_music_uses_resolved_kind_for_similar_mix(query, radio):
    item = NS(name="Halo", uri="test://halo")
    client = NS(
        music=NS(search=AsyncMock(return_value=results(tracks=[item], albums=[item]))),
        player_queues=NS(get_active_queue=AsyncMock(return_value=NS(queue_id="echo"))),
    )

    @asynccontextmanager
    async def connection():
        yield client

    with patch.object(v, "connection", connection):
        selection = await v.prepare_music("echo", query, "free", locale="de-DE")
    assert selection["radio"] is radio


def test_music_dialog_elicits_query():
    hi = handler_input(v.FREE_MUSIC_INTENT, "")
    hi.request_envelope.request.locale = "de-DE"
    with patch.object(v.device_mapping, "get_route", return_value=("echo", None)):
        v.VoiceMusicHandler().handle(hi)
    assert hi.response_builder.add_directive.call_args.args[0].slot_to_elicit == "query"
    hi.response_builder.ask.assert_called_once_with("Was möchtest du hören?")


def test_ambiguous_music_explains_how_to_retry():
    hi = handler_input(v.FREE_MUSIC_INTENT, "Halo")
    hi.request_envelope.request.locale = "de-DE"
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", None)),
        patch.object(v, "prepare_music", AsyncMock(side_effect=v.MusicChoiceAmbiguous)),
    ):
        v.VoiceMusicHandler().handle(hi)
    assert (
        "Lied, Album, Künstler oder Wiedergabeliste"
        in hi.response_builder.speak.call_args.args[0]
    )


@run_async
async def test_suggestions_rank_unsaved_history_and_preserve_editions():
    recent = book("Asterix", uri="deezer://audiobook/1")
    saved = book("Asterix", uri="deezer://audiobook/2")
    unavailable = book("Unavailable", available=False)
    client = NS(
        music=NS(
            recently_played=AsyncMock(return_value=[unavailable, recent, recent]),
            get_library_audiobooks=AsyncMock(return_value=[saved]),
        )
    )
    with v.user_route("echo", "child"):
        assert await v.audiobook_suggestions(client) == [recent, saved]
    assert client.music.recently_played.await_args.kwargs["userid"] == "child"
    client.music.get_library_audiobooks.assert_awaited_once_with(
        limit=500, user="child"
    )


def test_repeated_suggestions_refresh_choices_and_elicit_reply():
    hi = handler_input("AudiobookSuggestionsIntent", "")
    hi.request_envelope.request.locale = "de-DE"
    hi.attributes_manager = NS(session_attributes={v.AUDIOBOOK_CHOICES_KEY: ["Old"]})
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(v, "_suggestion_items", AsyncMock(return_value=[book("New")])),
    ):
        v.VoiceMusicHandler().handle(hi)
    assert hi.attributes_manager.session_attributes[v.AUDIOBOOK_CHOICES_KEY] == ["New"]
    directive = hi.response_builder.add_directive.call_args.args[0]
    assert directive.slot_to_elicit == "query"
    assert directive.updated_intent.name == "PlayAudiobookIntent"
    assert directive.updated_intent.slots["query"].name == "query"


@run_async
async def test_saved_playlist_uses_mapped_library():
    playlist = NS(name="Morgen")
    search = AsyncMock(return_value=[NS(name="Morgen", available=False), playlist])
    with v.user_route("echo", "child"):
        result = await v.find_free_music(
            NS(music=NS(get_library_playlists=search)), "Morgen", "saved_playlist"
        )
    assert result == ("playlist", playlist)
    search.assert_awaited_once_with(search="Morgen", limit=25, user="child")


@pytest.mark.parametrize("history_available", [True, False])
@run_async
async def test_suggestion_history_limits_and_library_fallback(history_available):
    saved = [book(f"Book {number}") for number in range(4)]
    history = AsyncMock(
        return_value=saved, side_effect=None if history_available else TimeoutError
    )
    client = NS(
        music=NS(
            recently_played=history,
            get_library_audiobooks=AsyncMock(return_value=saved),
        )
    )
    suggestions = await v.audiobook_suggestions(client)
    if history_available:
        assert suggestions == saved[:3]
    else:
        assert len(suggestions) == 3
        assert all(item in saved for item in suggestions)


@pytest.mark.parametrize(
    ("items", "error", "message"),
    [
        ([], None, "Ich habe noch keine passenden Hörspiel-Vorschläge."),
        (None, TimeoutError, "Ich konnte gerade keine Hörspiel-Vorschläge finden."),
    ],
)
def test_failed_suggestions_clear_old_choices(items, error, message):
    hi = handler_input("AudiobookSuggestionsIntent", "")
    hi.request_envelope.request.locale = "de-DE"
    hi.attributes_manager = NS(
        session_attributes={
            v.AUDIOBOOK_CHOICES_KEY: ["Old"],
            v.AUDIOBOOK_PENDING_ITEMS_KEY: [{"name": "Old"}],
        }
    )
    with (
        patch.object(v.device_mapping, "get_route", return_value=("echo", "child")),
        patch.object(
            v, "_suggestion_items", AsyncMock(return_value=items, side_effect=error)
        ),
    ):
        v.VoiceMusicHandler().handle(hi)
    assert not hi.attributes_manager.session_attributes
    hi.response_builder.speak.assert_called_once_with(message)
