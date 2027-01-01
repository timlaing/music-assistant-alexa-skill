"""Spoken music selection and queue controls using Music Assistant's APIs."""

import asyncio
import itertools
import logging
import re
import secrets
import threading
import time
import unicodedata
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar, copy_context
from xml.sax.saxutils import escape

import aiohttp
from ask_sdk_core.dispatch_components import AbstractRequestHandler
from ask_sdk_model import Intent, Slot
from ask_sdk_model.dialog import ElicitSlotDirective
from env_secrets import get_env_secret
from music_assistant_client import MusicAssistantClient
from music_assistant_client.exceptions import InvalidServerVersion, TransportError
from music_assistant_models.enums import MediaType, QueueOption
from music_assistant_models.errors import (
    AuthenticationFailed,
    AuthenticationRequired,
    InvalidToken,
    MediaNotFoundError,
    MusicAssistantError,
)

from . import device_mapping, playback_requests

logger = logging.getLogger(__name__)
# Alexa speaks about 14 characters a second. Music Assistant's command that starts the new
# stream takes about as long to reach the Echo as Alexa takes to start speaking, so waiting
# for the speaking time alone lets the answer finish before the music cuts in.
SPOKEN_CHARACTERS_PER_SECOND = 14

# Favorite/library changes run after the answer, one at a time; the latest request for
# a song decides its state, even when an earlier change has not run yet.
_song_changes_lock = threading.Lock()
_song_change_order = threading.Lock()
_latest_song_changes = {}
_song_change_requests = itertools.count()

# A redelivered "play next" request must not queue the song twice.
PLAY_NEXT_REPEAT_SECONDS = 300
_play_next_lock = threading.Lock()
_recent_play_next = {}


# Requests and their deferred workers must not share mutable user state.
_route = ContextVar("ma_voice_route", default=(None, None))


@contextmanager
def user_route(player_id, user_id):
    token = _route.set((player_id, user_id))
    try:
        yield
    finally:
        _route.reset(token)


def user_args():
    user_id = _route.get()[1]
    return {"user": user_id} if user_id else {}


@asynccontextmanager
async def connection():
    server = get_env_secret("MA_API_URL")
    token = get_env_secret("MA_API_TOKEN")
    if not server or not token:
        raise ValueError("Please connect the Music Assistant API token first.")
    async with (
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server, session, token=token) as client,
    ):
        player_id, user_id = _route.get()
        if user_id:
            # Older schemas do not consistently support impersonation on reads.
            if client.server_info is None or client.server_info.schema_version < 35:
                raise ValueError(
                    "This Music Assistant version cannot use mapped users."
                )
            user = await client.auth.get_user(user_id)
            if user is None or not user.enabled or user.user_id != user_id:
                raise ValueError("The mapped Music Assistant user is unavailable.")
            if user.player_filter and player_id not in user.player_filter:
                raise ValueError("The mapped user cannot access this player.")
        yield client


def normalized(value):
    return "".join(
        c for c in unicodedata.normalize("NFKD", value.casefold()) if c.isalnum()
    )


def base_title(name):
    """A track title without its trailing (Remastered) or [remix] qualifier."""
    bracket = min(
        (index for index in (name.find("("), name.find("[")) if index != -1),
        default=-1,
    )
    return name[:bracket].rstrip() if bracket != -1 else name


_EPISODE_LABEL = re.compile(
    r"\b(?:folge|teil|chapter|[eé]pisode|epis[oó]dio|cap[ií]tulo|capitolo|puntata)"
    r"\s*(\d+)\b",
    re.I,
)


_NUMBERED_TITLE = re.compile(r"^\s*(\d+)\s*:\s*")


def _trailing_episode(query):
    """Split a trailing decimal episode number off a spoken series name."""
    parts = query.rstrip().rsplit(None, 1)
    if len(parts) < 2:
        return None
    series, number = parts[0].rstrip(), parts[1]
    return (series, int(number)) if series and number.isdecimal() else None


_SERIES_CONJUNCTION = re.compile(r"\b(?:und|and)\b|&", re.I)

_GERMAN_EPISODE_LABEL = re.compile(r"\b(?:folge|teil)\b", re.I)
_GERMAN_WORD = re.compile(r"[a-zäöüß]+", re.I)
_GERMAN_UNITS = {
    "null": 0,
    "ein": 1,
    "eins": 1,
    "eine": 1,
    "zwei": 2,
    "drei": 3,
    "vier": 4,
    "funf": 5,
    "sechs": 6,
    "sieben": 7,
    "acht": 8,
    "neun": 9,
}
_GERMAN_TEENS = {
    "zehn": 10,
    "elf": 11,
    "zwolf": 12,
    "dreizehn": 13,
    "vierzehn": 14,
    "funfzehn": 15,
    "sechzehn": 16,
    "siebzehn": 17,
    "achtzehn": 18,
    "neunzehn": 19,
}
_GERMAN_TENS = {
    "zwanzig": 20,
    "dreissig": 30,
    "vierzig": 40,
    "funfzig": 50,
    "sechzig": 60,
    "siebzig": 70,
    "achtzig": 80,
    "neunzig": 90,
}


def _german_under_hundred(word):
    for numbers in (_GERMAN_UNITS, _GERMAN_TEENS, _GERMAN_TENS):
        if word in numbers:
            return numbers[word]
    unit, sep, tens = word.partition("und")
    if sep and unit in _GERMAN_UNITS and tens in _GERMAN_TENS:
        if _GERMAN_UNITS[unit] > 0:
            return _GERMAN_UNITS[unit] + _GERMAN_TENS[tens]
    return None


def _german_under_thousand(word):
    hundreds, sep, suffix = word.partition("hundert")
    if not sep:
        return _german_under_hundred(word)
    count = _GERMAN_UNITS.get(hundreds or "ein")
    rest = _german_under_hundred(suffix.removeprefix("und")) if suffix else 0
    return count * 100 + rest if count and rest is not None else None


def _german_scaled(word, scale, multiplier):
    count_word, sep, suffix = word.partition(scale)
    if not sep:
        return None
    count = _german_under_thousand(count_word or "ein")
    rest = _german_under_thousand(suffix.removeprefix("und")) if suffix else 0
    return count * multiplier + rest if count and rest is not None else None


def german_cardinal(value):
    """Parse German cardinal number words, including Alexa's spaced compounds."""
    key = normalized(value).replace("ue", "u").replace("oe", "o")
    if not key:
        return None
    return (
        _german_scaled(key, "tausend", 1000)
        if "tausend" in key
        else _german_under_thousand(key)
    )


_NON_GERMAN_NUMBER_CHAR = re.compile(r"[^a-zäöüß\s-]", re.I)


def _labeled_episode(query, label):
    tail = query[label.end() :]
    boundary = _NON_GERMAN_NUMBER_CHAR.search(tail)
    words = list(_GERMAN_WORD.finditer(tail))[:10]
    for word in reversed(words):
        end = word.end()
        if boundary is not None and boundary.start() < end:
            continue
        value = german_cardinal(tail[:end])
        if value is not None:
            series = re.sub(
                r"^(?:der|die|das)\s+(?=(?:der|die|das)\b)",
                "",
                query[: label.end()],
                flags=re.I,
            )
            return f"{series} {value}{tail[end:]}"
    return query


def _trailing_spoken_episode(query):
    for word in list(_GERMAN_WORD.finditer(query))[-10:]:
        start = word.start()
        suffix = query[start:]
        if _NON_GERMAN_NUMBER_CHAR.search(suffix):
            continue
        prefix = query[:start].rstrip()
        if not prefix or prefix.casefold() in {"der", "die", "das", "ein", "eine"}:
            continue
        value = german_cardinal(suffix)
        if value is not None:
            return f"{prefix} {value}"
    return query


def normalize_spoken_episode(query):
    """Turn number words into digits only in episode-shaped voice requests."""
    label = _GERMAN_EPISODE_LABEL.search(query)
    return _labeled_episode(query, label) if label else _trailing_spoken_episode(query)


def series_key(value):
    return normalized(_SERIES_CONJUNCTION.sub(" ", value))


def audiobook_parts(name):
    """Return the normalized series, episode number and title."""
    prefix = _NUMBERED_TITLE.match(name)
    if prefix:
        return "", int(prefix.group(1)), normalized(name[prefix.end() :])
    match = _EPISODE_LABEL.search(name)
    if match is None:
        return "", None, normalized(name)
    return (
        series_key(name[: match.start()]),
        int(match.group(1)),
        normalized(name[match.end() :]),
    )


def audiobook_request_parts(query):
    """Also accept a spoken series followed directly by an episode number."""
    query = normalize_spoken_episode(query)
    series, episode, title = audiobook_parts(query)
    if episode is None and (trailing := _trailing_episode(query)):
        return series_key(trailing[0]), trailing[1], ""
    return series, episode, title


def audiobook_author_keys(item):
    authors = getattr(item, "authors", None) or []
    if isinstance(authors, str):
        authors = [authors]
    names = (
        entry if isinstance(entry, str) else getattr(entry, "name", "")
        for entry in authors
    )
    return {
        series_key(part)
        for name in names
        if name
        for raw in name.split("/")
        if (part := raw.strip())
    }


def audiobook_search_tokens(value):
    """Return spoken title/author words used for safe cross-field matching."""
    return {
        normalized(word)
        for word in re.findall(r"[^\W_]+", value, re.UNICODE)
        if normalized(word)
    }


def audiobook_matches_author_and_title(item, query, *, name):
    """Match a query such as Was ist was Eulen across author and title."""
    requested = audiobook_search_tokens(query)
    if not requested:
        return False
    values = [name]
    authors = getattr(item, "authors", None) or []
    if isinstance(authors, str):
        authors = [authors]
    values.extend(
        entry if isinstance(entry, str) else getattr(entry, "name", "")
        for entry in authors
    )
    available = set().union(*(audiobook_search_tokens(value) for value in values))
    return requested <= available


def compact_episode_query(query):
    """Build the provider-friendly series + number query used by MA search."""
    match = _EPISODE_LABEL.search(query)
    if match is not None:
        prefix = query[: match.start()].strip()
        if not prefix:
            return None
        raw = f"{prefix} {match.group(1)} {query[match.end() :]}"
    elif _trailing_episode(query):
        raw = query
    else:
        return None
    compact = " ".join(_SERIES_CONJUNCTION.sub(" ", raw).split())
    return compact if compact.casefold() != query.casefold() else None


def shuffle(items):
    """Uniform random order for playback, drawn from the OS entropy source."""
    for end in range(len(items) - 1, 0, -1):
        swap = secrets.randbelow(end + 1)
        items[end], items[swap] = items[swap], items[end]


def choose(items):
    """One random item, drawn from the OS entropy source."""
    return items[secrets.randbelow(len(items))]


def choose_playlist(items, query):
    matches = [item for item in items if normalized(item.name) == normalized(query)]
    if len(matches) == 1:
        return matches[0]
    if len(items) == 1:
        return items[0]
    raise ValueError("I could not identify one playlist. Please use its full name.")


def title_and_artist(query):
    # SearchQuery cannot share an Alexa sample with another slot. Keep the
    # unrestricted query and interpret its final "by artist" qualifier here.
    matches = list(re.finditer(r"\s+by\s+", query, re.IGNORECASE))
    if matches:
        match = matches[-1]
        title, artist = query[: match.start()].strip(), query[match.end() :].strip()
        if title and artist:
            return title, artist
    return query.strip(), None


def artist_matches(item, requested):
    def key(name):
        return normalized(re.sub(r"^the\s+", "", name, flags=re.IGNORECASE))

    return any(
        key(artist.name) == key(requested) for artist in getattr(item, "artists", [])
    )


class AudiobookNotFound(ValueError):
    """No available audiobook matched the requested title."""


class AudiobookAmbiguous(ValueError):
    """More than one available audiobook matched equally well."""

    def __init__(self, message, candidates=()):
        super().__init__(message)
        self.candidates = list(candidates)


def _qualifier_tiers(eligible, series, episode, title, qualifier):
    tiers = [
        [
            item
            for item, item_series, item_title in eligible
            if qualifier == item_series + item_title
        ],
        [item for item, _, item_title in eligible if qualifier == item_title],
    ]
    if episode is not None:
        tiers.append(
            [item for item, item_series, _ in eligible if qualifier == item_series]
        )
        if series:
            tiers.append(
                [
                    item
                    for item, _, item_title in eligible
                    if series in audiobook_author_keys(item)
                    and (not title or title in item_title)
                ]
            )
    tiers.append(
        [
            item
            for item, item_series, item_title in eligible
            if qualifier in item_series + item_title
        ]
    )
    return tiers


def select_audiobook(candidates, query, *, aliases=()):
    """Prefer exact titles, scoped series/episode matches, then substrings."""
    requested = normalized(query)
    series, episode, title = audiobook_request_parts(query)
    qualifier = series + title
    names = [(item, item.name) for item in candidates] + list(aliases)
    parsed = [(item, *audiobook_parts(name)) for item, name in names]
    tiers = [
        [item for item, name in names if requested and normalized(name) == requested]
    ]
    if qualifier:
        eligible = [
            (item, item_series, item_title)
            for item, item_series, item_episode, item_title in parsed
            if episode is None or episode == item_episode
        ]
        tiers.extend(_qualifier_tiers(eligible, series, episode, title, qualifier))
        # Deezer stores series/brand in authors and the episode title in
        # name. Match all spoken words across both fields, but keep this
        # token-based so multi-word queries can span author and title fields.
        tiers.append(
            [
                item
                for item, name in names
                if (episode is None or audiobook_parts(name)[1] == episode)
                and audiobook_matches_author_and_title(item, query, name=name)
            ]
        )
    elif episode is not None:
        tiers.append(
            [item for item, _, item_episode, _ in parsed if episode == item_episode]
        )
    for tier in tiers:
        matches = {id(item): item for item in tier}
        if len(matches) == 1:
            return next(iter(matches.values()))
        if len(matches) > 1:
            raise AudiobookAmbiguous(
                "I found more than one audiobook for that title. Please be more specific.",
                candidates=list(matches.values()),
            )
    raise AudiobookNotFound("I could not find that audiobook.")


def _exact_library_hits(library, query, search_query):
    requested = {normalized(query), normalized(search_query)}
    return [
        item
        for item in library
        if getattr(item, "available", True) and normalized(item.name) in requested
    ]


async def _search_catalogue(client, search_query, args, exact_library):
    # Reserve time inside Alexa's response deadline when a fallback is available.
    try:
        async with asyncio.timeout(2 if exact_library else None):
            return (
                await client.music.search(
                    search_query,
                    media_types=[MediaType.AUDIOBOOK],
                    limit=25,
                    library_only=False,
                    **args,
                ),
                None,
            )
    except TimeoutError:
        candidates, _ = group_audiobooks(exact_library)
        if len(candidates) != 1:
            raise
        logger.info("Audiobook catalogue timed out; selected=%r", candidates[0].name)
        return None, candidates[0]


async def _alternate_query_matches(client, query, search_query, args, items):
    alternates = [compact_episode_query(search_query)]
    # A title may itself end in a number word. If a label-less interpretation
    # fails, retry the original spoken title unchanged.
    if search_query != query and not _GERMAN_EPISODE_LABEL.search(query):
        alternates.append(query)
    for alternate_query in dict.fromkeys(filter(None, alternates)):
        alternate = await client.music.search(
            alternate_query,
            media_types=[MediaType.AUDIOBOOK],
            limit=25,
            library_only=False,
            **args,
        )
        logger.info(
            "Audiobook alternate query=%r hits=%d",
            alternate_query,
            len(alternate.audiobooks),
        )
        items.extend(alternate.audiobooks)
        candidates, aliases = group_audiobooks(items)
        try:
            return select_audiobook(candidates, query, aliases=aliases)
        except AudiobookNotFound:
            continue
    return None


async def _scan_library_fallback(client, query, args, items):
    # Some providers/server filters do not return numbered or partial titles.
    # Scan at most 500 library items, within the caller's deadline.
    scanned = 0
    for offset in range(0, 500, 100):
        page = await client.music.get_library_audiobooks(
            limit=100, offset=offset, order_by="sort_name", **args
        )
        scanned += len(page)
        items.extend(page)
        if len(page) < 100:
            break
    logger.info("Audiobook fallback query=%r scanned=%d", query, scanned)
    candidates, aliases = group_audiobooks(items)
    return select_audiobook(candidates, query, aliases=aliases)


SUGGESTION_QUERIES = {
    "vorschläge",
    "vorschläge bitte",
    "empfiehl mir ein hörspiel",
    "empfiehl mir ein hörbuch",
    "such mir ein hörspiel aus",
}


def is_audiobook_suggestion_query(query):
    return normalized(query) in {normalized(item) for item in SUGGESTION_QUERIES}


async def audiobook_suggestions(client):
    """Return up to three mapped-user audiobook suggestions.

    Recently played audiobooks are preferred, then the mapped user's library
    fills the list. This keeps suggestions personal without requiring a new
    recommendation provider or sharing data between Echo users.
    """
    args = user_args()
    recent = []
    try:
        recent = await client.music.recently_played(
            limit=50,
            media_types=[MediaType.AUDIOBOOK],
            fully_played_only=False,
            **({"userid": _route.get()[1]} if user_args() else {}),
        )
    except Exception:
        logger.info("Audiobook suggestions have no readable history", exc_info=True)

    library = await client.music.get_library_audiobooks(limit=500, **args)
    return _rank_audiobook_suggestions(recent, library)


def _rank_audiobook_suggestions(recent, library):
    candidates, _ = group_audiobooks(library)
    remaining = [item for item in candidates if item.name and item.uri]
    suggestions = []
    eligible = (
        item
        for item in recent
        if item.name and item.uri and getattr(item, "available", True)
    )
    for previous in eligible:
        item = next(
            (
                candidate
                for candidate in remaining
                if media_identity_matches(candidate, previous)
            ),
            previous,
        )
        if any(media_identity_matches(item, suggested) for suggested in suggestions):
            continue
        suggestions.append(item)
        if len(suggestions) == 3:
            return suggestions
        if item in remaining:
            remaining.remove(item)
    shuffle(remaining)
    return (suggestions + remaining)[:3]


async def find_audiobook(client, query):
    """Search the catalogue and mapped user's library, with a paged fallback."""
    args = user_args()
    user = args.get("user", "authenticated user")
    logger.info("Audiobook search query=%r user=%s", query, user)
    search_query = normalize_spoken_episode(query)
    if search_query != query:
        logger.info(
            "Audiobook normalized query=%r to=%r user=%s", query, search_query, user
        )
    try:
        # Without a background listener, the client reads each reply directly.
        library = await client.music.get_library_audiobooks(
            search=search_query, limit=25, **args
        )
        logger.info(
            "Audiobook library query=%r user=%s hits=%d",
            search_query,
            user,
            len(library),
        )
        exact_library = _exact_library_hits(library, query, search_query)
        catalogue, exact_match = await _search_catalogue(
            client, search_query, args, exact_library
        )
        if exact_match is not None:
            return exact_match
        logger.info(
            "Audiobook catalogue query=%r user=%s hits=%d",
            search_query,
            user,
            len(catalogue.audiobooks),
        )
        items = [*library, *catalogue.audiobooks]
        candidates, aliases = group_audiobooks(items)
        logger.info("Audiobook search deduplicated candidates=%d", len(candidates))
        try:
            chosen = select_audiobook(candidates, query, aliases=aliases)
        except AudiobookNotFound:
            chosen = await _alternate_query_matches(
                client, query, search_query, args, items
            )
            if chosen is None:
                chosen = await _scan_library_fallback(client, query, args, items)
        logger.info(
            "Audiobook selected query=%r user=%s title=%r", query, user, chosen.name
        )
        return chosen
    except (Exception, asyncio.CancelledError) as exc:
        logger.warning(
            "Audiobook search failed query=%r user=%s error=%s",
            query,
            user,
            type(exc).__name__,
        )
        raise


async def _suggestion_items():
    async with connection() as client:
        return await audiobook_suggestions(client)


def group_audiobooks(items):
    """Merge provider identities while preserving each group's searchable names."""
    groups = []
    for index, item in enumerate(items):
        if not getattr(item, "available", True):
            continue
        keys = {
            (mapping.provider_instance, mapping.item_id)
            for mapping in getattr(item, "provider_mappings", ())
        }
        if item.uri:
            keys.add(item.uri)
        names = {item.name}
        remaining = []
        preferred = (index, item)
        for rank, representative, group_keys, group_names in groups:
            if keys & group_keys:
                keys.update(group_keys)
                names.update(group_names)
                if rank < preferred[0]:
                    preferred = (rank, representative)
            else:
                remaining.append((rank, representative, group_keys, group_names))
        remaining.append((*preferred, keys, names))
        groups = remaining

    candidates = [item for _, item, _, _ in groups]
    aliases = [
        (item, name)
        for _, item, _, names in groups
        for name in names
        if name != item.name
    ]
    return candidates, aliases


async def find_music(client, query, kind):
    if kind == "audiobook":
        return await find_audiobook(client, query)
    title, artist = (
        title_and_artist(query) if kind in ("track", "album") else (query, None)
    )
    searches = [query] if not artist else [query, title]
    candidates = []
    for search in searches:
        results = await client.music.search(
            search, media_types=[MediaType(kind)], limit=25, **user_args()
        )
        items = getattr(
            results, {"track": "tracks", "artist": "artists", "album": "albums"}[kind]
        )
        candidates.extend(item for item in items if getattr(item, "available", True))
        if artist:
            # Titles such as Stand by Me contain 'by' without an artist qualifier.
            exact_phrase = [
                item
                for item in candidates
                if normalized(item.name) == normalized(query)
            ]
            if exact_phrase:
                return exact_phrase[0]
            matches = [
                item
                for item in candidates
                if artist_matches(item, artist)
                and normalized(base_title(item.name)) == normalized(title)
            ]
            if matches:
                return min(
                    matches, key=lambda item: normalized(item.name) != normalized(title)
                )
        elif candidates:
            return min(
                candidates, key=lambda item: normalized(item.name) != normalized(title)
            )
    raise ValueError(
        "I could not find that " + kind + (" by that artist." if artist else ".")
    )


AUDIOBOOK_CHOICES_KEY = "pending_audiobook_choices"
AUDIOBOOK_PENDING_ITEMS_KEY = "pending_audiobook_items"
_AUDIOBOOK_CHOICE_WORDS = {
    "ein": 1,
    "eins": 1,
    "erste": 1,
    "erstes": 1,
    "ersten": 1,
    "zwei": 2,
    "zweite": 2,
    "zweiten": 2,
    "drei": 3,
    "dritte": 3,
    "dritten": 3,
}


def audiobook_choice_index(query, count):
    """Resolve a spoken ordinal/cardinal choice within the displayed list."""
    key = normalized(query)
    for article in ("der", "die", "das"):
        if key.startswith(article):
            key = key[len(article) :]
            break
    key = key.removeprefix("nummer")
    if key.isdigit():
        index = int(key)
    else:
        index = _AUDIOBOOK_CHOICE_WORDS.get(key)
    return index if index is not None and 1 <= index <= count else None


def audiobook_choice_query(query):
    """Turn a trailing spoken number into a label's numeric suffix."""
    words = list(re.finditer(r"[a-zäöüß]+", query, re.I))
    # Longest suffix first so "hundert eins" becomes 101, not "hundert 1".
    for start in range(max(0, len(words) - 10), len(words)):
        tail = query[words[start].start() :]
        if _NON_GERMAN_NUMBER_CHAR.search(tail):
            continue
        prefix = query[: words[start].start()].rstrip()
        if prefix.casefold().endswith("nummer"):
            prefix = prefix[:-6].rstrip()
        if not prefix:
            continue
        value = german_cardinal(tail)
        if value is not None:
            return f"{prefix.strip()} {value}"
    return query


def audiobook_choice_match(titles, query):
    """Return the 0-based index of the displayed choice matching query."""
    index = audiobook_choice_index(query, len(titles))
    if index is not None and 1 <= index <= len(titles):
        return index - 1
    literal = normalized(query)
    if literal:
        exact = [
            pos for pos, title in enumerate(titles) if normalized(title) == literal
        ]
        if len(exact) == 1:
            return exact[0]
    requested = normalized(audiobook_choice_query(query))
    if not requested:
        return None
    exact = [pos for pos, title in enumerate(titles) if normalized(title) == requested]
    if len(exact) == 1:
        return exact[0]
    matches = [
        pos
        for pos, title in enumerate(titles)
        if requested in normalized(title) or normalized(title) in requested
    ]
    return matches[0] if len(matches) == 1 else None


def audiobook_choice(titles, query):
    """Resolve 'eins' or a title against the currently displayed choices."""
    index = audiobook_choice_match(titles, query)
    return titles[index] if index is not None else None


def audiobook_choice_prompt(titles):
    shown = titles[:3]
    return (
        "Ich habe mehrere Hörspiele gefunden: "
        + ", ".join(shown)
        + ". Welches Hörspiel möchtest du hören?"
    )


def ask_audiobook_choice(response, titles):
    prompt = audiobook_choice_prompt(titles)
    escaped = escape(prompt)
    response.speak(escaped)
    response.ask(escaped)
    response.add_directive(
        ElicitSlotDirective(
            slot_to_elicit="query",
            updated_intent=Intent(
                name="PlayAudiobookIntent", slots={"query": Slot(name="query")}
            ),
        )
    )
    return response.set_should_end_session(False).response


def _audiobook_choice_labels(items):
    """Build distinct spoken labels for up to three ambiguous audiobook items."""
    shown = items[:3]
    counts = {}
    for item in shown:
        key = normalized(item.name)
        counts[key] = counts.get(key, 0) + 1
    used = set(counts)
    seen = {}
    labels = []
    for item in shown:
        key = normalized(item.name)
        label = item.name
        if counts[key] > 1:
            number = seen.get(key, 0) + 1
            label = f"{item.name} ({number})"
            while normalized(label) in used:
                number += 1
                label = f"{item.name} ({number})"
            seen[key] = number
        used.add(normalized(label))
        labels.append(label)
    return labels


# The German music dialogue is deliberately distinct from PlayAudio.
FREE_MUSIC_INTENT = "PlayMusicDialogIntent"
GENRE_ALIASES = {
    "pop": "pop",
    "popmusik": "pop",
    "rock": "rock",
    "rockmusik": "rock",
    "hiphop": "hip hop",
    "rap": "rap",
    "jazz": "jazz",
    "schlager": "schlager",
    "klassik": "klassik",
    "kindermusik": "kindermusik",
}


def free_music_request(query):
    """Recognize simple German music qualifiers."""
    query = query.strip()
    key = normalized(query)
    if key in {"meinelieblingslieder", "meinefavoriten", "lieblingsmusik"}:
        return "favorites", ""
    if key in GENRE_ALIASES:
        return "genre", GENRE_ALIASES[key]
    prefixes = (
        ("meine playlist ", "saved_playlist"),
        ("meine wiedergabeliste ", "saved_playlist"),
        ("playlist ", "playlist"),
        ("wiedergabeliste ", "playlist"),
        ("musik von ", "artist"),
        ("lieder von ", "artist"),
        ("interpret ", "artist"),
        ("künstler ", "artist"),
        ("album ", "album"),
        ("lied ", "track"),
        ("song ", "track"),
    )
    for prefix, kind in prefixes:
        if query.casefold().startswith(prefix):
            return kind, query[len(prefix) :].strip()
    return "free", query


async def find_free_music(client, query, kind):
    """Resolve a free-form German music request without changing the user scope."""
    if kind == "saved_playlist":
        items = await client.music.get_library_playlists(
            search=query, limit=25, **user_args()
        )
        return "playlist", choose_playlist(
            [item for item in items if getattr(item, "available", True)], query
        )
    if kind in {"track", "album", "artist", "playlist"}:
        return kind, await _resolve_item(client, query, kind)
    if kind == "genre":
        results = await client.music.search(
            query, media_types=[MediaType.PLAYLIST], limit=25, **user_args()
        )
        playlists = [
            item for item in results.playlists if getattr(item, "available", True)
        ]
        relevant = [item for item in playlists if genre_matches(item.name, query)]
        if not relevant:
            raise ValueError("Keine passende Wiedergabeliste gefunden.")
        exact = [
            item for item in relevant if normalized(item.name) == normalized(query)
        ]
        return "playlist", choose(exact or relevant)
    results = await client.music.search(
        query,
        media_types=[
            MediaType.TRACK,
            MediaType.ARTIST,
            MediaType.ALBUM,
            MediaType.PLAYLIST,
        ],
        limit=25,
        **user_args(),
    )
    key = normalized(query)
    matches = [
        (kind, item)
        for kind, values in (
            ("track", results.tracks),
            ("artist", results.artists),
            ("album", results.albums),
            ("playlist", results.playlists),
        )
        for item in values
        if getattr(item, "available", True) and key and key in normalized(item.name)
    ]
    exact = [(kind, item) for kind, item in matches if normalized(item.name) == key]
    if not exact and query.casefold().startswith("von "):
        return "artist", await _resolve_item(client, query[4:].strip(), "artist")
    matches = exact or matches
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError("Keine eindeutige Musik gefunden.")
    raise MusicChoiceAmbiguous()


class MusicChoiceAmbiguous(ValueError):
    """More than one music item matches the free-form query."""


def genre_matches(name, genre):
    words = re.findall(r"[^\W_]+", name.casefold())
    key = normalized(genre)
    return any(
        normalized(" ".join(words[index : index + size])) in {key, key + "musik"}
        for index in range(len(words))
        for size in (1, 2)
    )


async def active_queue(client, player_id):
    queue = await client.player_queues.get_active_queue(player_id)
    if queue is None:
        raise ValueError("This Echo does not have a Music Assistant queue yet.")
    return queue


def artist_names(item):
    entries = getattr(item, "artists", None) or getattr(item, "authors", None) or []
    if isinstance(entries, str):
        return entries
    names = [
        entry if isinstance(entry, str) else getattr(entry, "name", None)
        for entry in entries
    ]
    return ", ".join(name for name in names if name)


def is_german(locale):
    return isinstance(locale, str) and locale.lower().startswith("de-")


def announce(kind, item, locale=None):
    """Say what was found, so a different match than intended is noticed right away."""
    artists = artist_names(item)
    if is_german(locale):
        by = " von " + artists if artists else ""
        return {
            "track": "Ich spiele " + item.name + by,
            "album": "Ich spiele das Album " + item.name + by,
            "artist": "Ich spiele Musik von " + item.name,
            "playlist": "Ich spiele die Wiedergabeliste " + item.name,
            "audiobook": "Ich spiele " + item.name + by,
        }[kind] + "."
    by = " by " + artists if artists else ""
    return {
        "track": "Playing " + item.name + by,
        "album": "Playing the album " + item.name + by,
        "artist": "Playing songs by " + item.name,
        "playlist": "Playing your playlist " + item.name,
        "audiobook": "Playing the audiobook " + item.name + by,
    }[kind] + "."


def first_audiobook_chapter(item):
    """Use the first known chapter number; MA numbers ordinary chapters from 1."""
    chapters = getattr(getattr(item, "metadata", None), "chapters", None) or []
    valid = [
        chapter
        for chapter in chapters
        if isinstance(getattr(chapter, "position", None), int)
        and isinstance(getattr(chapter, "start", None), (int, float))
    ]
    if valid:
        return str(min(valid, key=lambda chapter: chapter.start).position)
    # Search results may omit chapters; the server resolves the full book
    # during play_media. Older servers support chapter selection via start_item.
    return "1"


async def _resolve_item(client, query, kind):
    if kind == "playlist":
        playlists = await client.music.get_library_playlists(
            search=query, limit=20, **user_args()
        )
        return choose_playlist(
            [item for item in playlists if getattr(item, "available", True)], query
        )
    return await find_music(client, query, kind)


async def _resolve_music(client, query, kind, recommended, locale):
    """Resolve media, announcement and playback kind without changing playback."""
    if recommended:
        media, label = await recommended_seed(client)
        announcement = (
            "Playing " + label + "." if label else "Playing your recommendations."
        )
        return media, label or "your music", announcement, None, kind
    free_form = kind == "free"
    if free_form:
        kind, query = free_music_request(query)
    if kind == "favorites":
        return (
            await favorite_tracks(client),
            "your favorites",
            "Ich spiele deine Lieblingslieder."
            if is_german(locale)
            else "Playing your favorites.",
            None,
            kind,
        )
    if free_form:
        kind, item = await find_free_music(client, query, kind)
    else:
        item = await _resolve_item(client, query, kind)
    media = item.uri
    if kind == "artist" and not user_args():
        tracks = await client.music.get_artist_tracks(item.item_id, item.provider)
        media = [track.uri for track in tracks if getattr(track, "available", True)]
        if not media:
            raise ValueError("I could not find tracks for that artist.")
    chapter = first_audiobook_chapter(item) if kind == "audiobook" else None
    return media, item.name, announce(kind, item, locale), chapter, kind


async def prepare_music(
    player_id, query="", kind="track", recommended=False, locale=None
):
    """Resolve without changing playback, while Alexa can report search errors."""
    async with connection() as client:
        queue = await active_queue(client, player_id)
        media, name, announcement, first_chapter, resolved_kind = await _resolve_music(
            client, query, kind, recommended, locale
        )
        return {
            "queue_id": queue.queue_id,
            "media": media,
            "name": name,
            "announcement": announcement,
            "radio": recommended or resolved_kind == "track",
            "recommended": recommended,
            "start_from_beginning": kind == "audiobook",
            "first_chapter": first_chapter,
        }


async def prepare_audiobook_item(player_id, item, locale=None):
    """Build a playback selection from an already resolved audiobook item."""
    async with connection() as client:
        queue = await active_queue(client, player_id)
        if isinstance(item, dict):
            name = item.get("name", "")
            uri = item.get("uri", "")
            authors = item.get("authors") or []
            first_chapter = item.get("first_chapter") or "1"
        else:
            name = getattr(item, "name", "")
            uri = getattr(item, "uri", "")
            authors = getattr(item, "authors", None) or []
            first_chapter = "1"
        if isinstance(authors, str):
            authors = [authors]
        author_names = [
            entry if isinstance(entry, str) else getattr(entry, "name", "")
            for entry in authors
        ]
        author_objects = [type("A", (), {"name": n})() for n in author_names if n]
        fake = type("Item", (), {"name": name, "authors": author_objects})()
        announcement = announce("audiobook", fake, locale)
        return {
            "queue_id": queue.queue_id,
            "media": uri,
            "name": name,
            "announcement": announcement,
            "radio": False,
            "recommended": False,
            "start_from_beginning": True,
            "first_chapter": first_chapter,
        }


async def play_without_radio(
    client, queue_id, media, option, *, start_from_beginning=False, first_chapter=None
):
    """Use only the play_media arguments supported by the negotiated MA schema."""
    schema = getattr(getattr(client, "server_info", None), "schema_version", 0)
    args = {}
    if schema >= 51:
        # Explicit False prevents inherited shuffle on finite selections.
        args["shuffle"] = False
    if start_from_beginning:
        if schema >= 102:
            # Added in server schema 102; the pinned client's raw command
            # accepts require_schema and forwards the supported server field.
            args.update(start_position=0, require_schema=102)
        else:
            # Older servers interpret start_item for audiobooks as the chapter
            # number. Unlike a seek(0), this overrides the saved bookmark.
            args["start_item"] = first_chapter or "1"
    await playback_requests.write(
        client.send_command,
        "player_queues/play_media",
        queue_id=queue_id,
        media=media,
        option=option,
        radio_mode=False,
        **args,
        **user_args(),
    )


async def start_mix(client, queue_id, seed):
    """Replace the upcoming tracks with an endless mix based on the seed song."""
    await playback_requests.write(
        client.player_queues.play_media,
        queue_id,
        seed,
        option=QueueOption.REPLACE_NEXT,
        radio_mode=True,
        **user_args(),
    )


async def play_music_selection(selection):
    """Start already resolved music without repeating the search."""
    queue_id, media = selection["queue_id"], selection["media"]
    async with connection() as client:
        await play_without_radio(
            client,
            queue_id,
            media,
            QueueOption.REPLACE,
            start_from_beginning=selection.get("start_from_beginning", False),
            first_chapter=selection.get("first_chapter"),
        )
        if not selection["radio"]:
            return
        # A dynamic mix can choose any of its tracks first, even with a
        # start_item. Start the selected song literally, then replace only
        # the upcoming tail with its endless mix, as "play similar" does.
        try:
            return await start_mix(client, queue_id, media)
        except MusicAssistantError as exc:
            logger.warning(
                "Similar mix unavailable (%s); selected song keeps playing",
                type(exc).__name__,
            )
        if selection["recommended"]:
            tracks = [uri for uri in await library_selection(client) if uri != media]
            if tracks:
                await play_without_radio(
                    client, queue_id, tracks, QueueOption.REPLACE_NEXT
                )


async def select_and_play(player_id, query, playlist=False, kind="track"):
    selection = await prepare_music(player_id, query, "playlist" if playlist else kind)
    await play_music_selection(selection)
    return selection["name"]


async def play_next(player_id, query):
    """Insert one song after the current one; a running mix continues after it."""
    async with connection() as client:
        queue = await active_queue(client, player_id)
        if getattr(queue, "current_item", None) is None:
            raise ValueError("Nothing is playing. Ask me to play the song instead.")
        track = await find_music(client, query, "track")
        await client.player_queues.play_media(
            queue.queue_id, track.uri, option=QueueOption.NEXT, **user_args()
        )
        return track.name


async def favorite_tracks(client):
    tracks = await client.music.get_library_tracks(
        favorite=True, limit=500, **user_args()
    )
    uris = [track.uri for track in tracks if getattr(track, "available", True)]
    if not uris:
        raise ValueError(
            "You have no favorite songs yet. Say add this song to my favorites to add one."
        )
    shuffle(uris)
    return uris


async def library_copy(client, track):
    if track.provider == "library":
        return track
    try:
        return await client.music.get_library_item_by_prov_id(
            MediaType.TRACK, track.item_id, track.provider
        )
    except MediaNotFoundError:
        return None


def in_collection(saved, collection):
    return saved is not None and (
        collection == "library" or getattr(saved, "favorite", False)
    )


async def apply_song_change(client, collection, add, track, saved):
    if collection == "favorites" and add:
        await client.music.add_item_to_favorites(track.uri)
    elif collection == "favorites":
        await client.music.remove_item_from_favorites(MediaType.TRACK, saved.item_id)
    elif add:
        await client.music.add_item_to_library(track.uri)
    else:
        await client.music.remove_item_from_library(MediaType.TRACK, saved.item_id)


async def plan_song_change(player_id, collection, add):
    """Check the current song now and return (message, change or None).

    Saving to the library also runs Music Assistant's full metadata scan before
    it answers, which can outlast Alexa's response deadline, so the change itself
    runs after the response.
    """
    if user_args():
        # Client 1.6.0 exposes no impersonation for these mutations.
        raise ValueError(
            "Please manage favorites and library changes in Music Assistant."
        )
    async with connection() as client:
        queue = await active_queue(client, player_id)
        track = getattr(getattr(queue, "current_item", None), "media_item", None)
        if track is None or track.media_type != MediaType.TRACK:
            raise ValueError("Please play a song first.")
        saved = await library_copy(client, track)
    key = (collection, track.uri)
    with _song_changes_lock:
        latest = _latest_song_changes.get(key)
        # A change that has not run yet decides what the song will be.
        present = latest[0] if latest else in_collection(saved, collection)
        if add == present:
            state = "already" if add else "not"
            return f"{track.name} is {state} in your {collection}.", None
        request = next(_song_change_requests)
        _latest_song_changes[key] = (add, request)

    def is_latest():
        with _song_changes_lock:
            return _latest_song_changes.get(key, (None, None))[1] == request

    async def change():
        try:
            with _song_change_order:
                if not is_latest():
                    return  # a later request for this song decides
                async with connection() as client:
                    saved = await library_copy(client, track)
                    if add == in_collection(saved, collection):
                        return
                    await apply_song_change(client, collection, add, track, saved)
        finally:
            with _song_changes_lock:
                if _latest_song_changes.get(key, (None, None))[1] == request:
                    del _latest_song_changes[key]

    action = "Adding {} to" if add else "Removing {} from"
    return action.format(track.name) + f" your {collection}.", change


async def library_tracks(client):
    """Random available favorites, or else random library tracks."""
    for favorite in (True, None):
        tracks = await client.music.get_library_tracks(
            favorite=favorite, limit=50, order_by="random", **user_args()
        )
        tracks = [track for track in tracks if getattr(track, "available", True)]
        if tracks:
            shuffle(tracks)
            return tracks
    return []


async def library_selection(client):
    return [track.uri for track in await library_tracks(client)]


def recommendation_identities(track):
    """Link the same song across rows and MA/provider representations."""
    identities = {("uri", track["uri"])}
    for mapping in track.get("provider_mappings", []):
        for provider in (
            mapping.get("provider_instance"),
            mapping.get("provider_domain"),
        ):
            if provider and mapping.get("item_id"):
                identities.add(("uri", f"{provider}://track/{mapping['item_id']}"))
    for kind, value in track.get("external_ids", []):
        if str(kind).lower() == "isrc" and value:
            identities.add(("isrc", value.upper()))
    artists = tuple(
        sorted(
            normalized(artist["name"])
            for artist in track.get("artists", [])
            if artist.get("name")
        )
    )
    if track.get("name") and artists:
        identities.add(
            (
                "song",
                normalized(track["name"]),
                normalized(track.get("version") or ""),
                artists,
            )
        )
    return identities


def unique_recommendations(tracks):
    """Union overlapping identities before sampling, including transitive aliases."""
    parents = list(range(len(tracks)))
    aliases = {}

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    for index, track in enumerate(tracks):
        for identity in recommendation_identities(track):
            if identity in aliases:
                parents[root(index)] = root(aliases[identity])
            aliases[identity] = index
    songs = {}
    for index, track in enumerate(tracks):
        songs.setdefault(root(index), track["uri"])
    return list(songs.values())


def song_label(name, artists):
    """'Song by Artist', just the song without artists, or None without a name."""
    if not name:
        return None
    return name + " by " + artists if artists else name


async def recommended_seed(client):
    """Uniform choice from all unique playable recommendation songs: (uri, label)."""
    # Recommendations do not accept a user; use the filtered library instead.
    rows = [] if user_args() else await client.music.recommendations()
    tracks = []
    # Without a background listener this short-lived MA client receives each
    # reply inline. Concurrent commands would read the same WebSocket at once.
    for row in rows:
        try:
            items = await client.send_command(
                "music/recommendations/items",
                provider=row.provider,
                item_id=row.item_id,
            )
            tracks.extend(
                item
                for item in items
                if item.get("media_type") == "track"
                and item.get("uri")
                and item.get("available", True)
            )
        except MusicAssistantError:
            logger.warning("Skipping unavailable recommendation row")
    pool = unique_recommendations(tracks)
    if pool:
        uri = choose(pool)
        track = next(track for track in tracks if track["uri"] == uri)
        artists = ", ".join(
            artist["name"] for artist in track.get("artists", []) if artist.get("name")
        )
        return uri, song_label(track.get("name"), artists)
    tracks = await library_tracks(client)
    if tracks:
        track = choose(tracks)
        return track.uri, song_label(getattr(track, "name", None), artist_names(track))
    raise ValueError(
        "Music Assistant has no recommended songs or library tracks available right now."
    )


async def play_recommended(player_id):
    selection = await prepare_music(player_id, recommended=True)
    await play_music_selection(selection)


def current_track(queue):
    media = getattr(getattr(queue, "current_item", None), "media_item", None)
    if media is None or media.media_type != MediaType.TRACK:
        raise ValueError("Please play a song first.")
    return media


async def check_similar(player_id):
    """Confirm a song is playing before promising a mix based on it."""
    async with connection() as client:
        current_track(await active_queue(client, player_id))


async def play_similar(player_id):
    async with connection() as client:
        queue = await active_queue(client, player_id)
        seed = current_track(queue).uri
        await start_mix(client, queue.queue_id, seed)


async def prepare_resume(player_id, refuse_playing=True):
    """Check the Echo's queue can be resumed; return its id and the song it continues."""
    async with connection() as client:
        queue = await active_queue(client, player_id)
    if not queue.items:
        raise ValueError(
            "There is nothing to resume. Ask me to play something instead."
        )
    if refuse_playing and getattr(queue, "state", None) == "playing":
        raise ValueError("Your music is already playing.")
    return queue.queue_id, queue.current_item


async def resume_queue(queue_id):
    """Continue the queue where it stopped, as the Music Assistant app's play button does."""
    async with connection() as client:
        await playback_requests.write(client.player_queues.resume, queue_id)


def current_station(queue):
    media = getattr(getattr(queue, "current_item", None), "media_item", None)
    return media if getattr(media, "media_type", None) == MediaType.RADIO else None


def media_identity_matches(left, right):
    """Match library references and provider references without guessing by name."""

    def identities(item):
        provider = getattr(item, "provider", None)
        item_id = getattr(item, "item_id", None)
        keys = {(provider, item_id)} if provider and item_id else set()
        for mapping in getattr(item, "provider_mappings", []):
            keys.add((mapping.provider_instance, mapping.item_id))
        return keys

    uri = getattr(left, "uri", None)
    return bool(
        (uri and uri == getattr(right, "uri", None))
        or identities(left) & identities(right)
    )


async def saved_stations(client):
    stations = []
    offset = 0
    while True:
        page = await client.music.get_library_radios(
            limit=500, offset=offset, **user_args()
        )
        stations.extend(item for item in page if getattr(item, "available", True))
        if len(page) < 500:
            break
        offset += len(page)
    stations.sort(key=lambda item: (item.name.casefold(), item.uri))
    if not stations:
        raise ValueError(
            "Please add some radio stations to your Music Assistant library first."
        )
    return stations


def named_station(stations, query):
    key = normalized(query)
    if not key:
        raise ValueError("Please say start followed by the station name.")
    matches = [item for item in stations if normalized(item.name) == key]
    if not matches:
        matches = [item for item in stations if key in normalized(item.name)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        names = ", ".join(item.name for item in matches[:3])
        raise ValueError(
            "I found multiple stations: "
            + names
            + ". Please say start followed by the full station name."
        )
    raise ValueError("I could not find that station in your Music Assistant library.")


async def station_for(client, stations, action, query, current, queue):
    """The saved station this request starts, after ambiguity and history checks."""
    if action == "named":
        return named_station(stations, query)
    if action in ("next", "previous"):
        index = next(
            (
                i
                for i, item in enumerate(stations)
                if media_identity_matches(item, current)
            ),
            None,
        )
        if index is None:
            raise ValueError(
                "The current station is not in your saved radio library. Please start a saved station first."
            )
        return stations[(index + (1 if action == "next" else -1)) % len(stations)]
    selected = next(
        (
            item
            for item in stations
            if current and media_identity_matches(item, current)
        ),
        None,
    )
    if selected is None:
        history = await client.music.recently_played(
            limit=50,
            media_types=[MediaType.RADIO],
            queue_id=queue.queue_id,
            fully_played_only=False,
            **({"userid": _route.get()[1]} if user_args() else {}),
        )
        selected = next(
            (
                station
                for previous in history
                for station in stations
                if media_identity_matches(station, previous)
            ),
            None,
        )
    return selected if selected is not None else choose(stations)


def navigation_unchanged(latest, queue, expected):
    """True while the playback the navigation was planned against is still there."""
    return (
        latest.queue_id == queue.queue_id
        and current_station(latest) is not None
        and getattr(latest, "state", None) == "playing"
        and getattr(latest.current_item, "queue_item_id", None) == expected
    )


async def prepare_radio(player_id, action, query=""):
    """Resolve before acknowledging so ambiguity and inactive radio are spoken."""
    async with connection() as client:
        queue = await active_queue(client, player_id)
        current = current_station(queue)
        navigating = action in ("next", "previous")
        if navigating and (
            current is None or getattr(queue, "state", None) != "playing"
        ):
            raise ValueError("No radio station is playing. Your playback is unchanged.")
        stations = await saved_stations(client)
        selected = await station_for(client, stations, action, query, current, queue)
        # Navigation must not interrupt music started while this request was preparing.
        expected = (
            getattr(queue.current_item, "queue_item_id", None) if navigating else None
        )
        if navigating:
            latest = await active_queue(client, player_id)
            if not navigation_unchanged(latest, queue, expected):
                raise ValueError(
                    "Playback changed while selecting a station. Please try again."
                )
        return selected, queue.queue_id, expected


async def play_station(player_id, station, queue_id, expected_item=None):
    async with connection() as client:
        latest = await active_queue(client, player_id)
        if latest.queue_id != queue_id:
            return
        # Cancel navigation if another song or station replaced the original.
        latest_item = getattr(latest, "current_item", None)
        if expected_item is not None and (
            getattr(latest, "state", None) != "playing"
            or latest_item is None
            or current_station(latest) is None
            or latest_item.queue_item_id != expected_item
        ):
            logger.info("Radio navigation cancelled because playback changed")
            return
        await play_without_radio(client, queue_id, station.uri, QueueOption.REPLACE)


def describe_station(queue, include_song=False):
    station = current_station(queue)
    if station is None or getattr(queue, "state", None) not in ("playing", "paused"):
        return "No radio station is playing."
    message = "You are listening to " + station.name + "."
    if include_song:
        details = getattr(queue.current_item, "streamdetails", None)
        metadata = getattr(details, "stream_metadata", None)
        title = getattr(metadata, "title", None)
        artist = getattr(metadata, "artist", None)
        if title and normalized(title) != normalized(station.name):
            message += " This is " + title + (" by " + artist if artist else "") + "."
    return message


def describe_item(item):
    media = getattr(item, "media_item", None)
    title = getattr(media, "name", None) or getattr(item, "name", "an unknown track")
    artists = ", ".join(a.name for a in getattr(media, "artists", []))
    return title + (" by " + artists if artists else "")


async def queue_information(player_id, which):
    async with connection() as client:
        queue = await active_queue(client, player_id)
        if which == "current" and current_station(queue) is not None:
            return describe_station(queue, include_song=True)
        item, message = await queue_item_at(client, queue, which)
        if item is None:
            return message
        prefix = {
            "current": "This is ",
            "next": "Next is ",
            "previous": "Before this was ",
        }[which]
        return prefix + describe_item(item) + "."


async def queue_item_at(client, queue, which):
    """The item `which` points at, and the message when the queue has none."""
    if queue.current_index is None or queue.current_item is None:
        return None, "There is no current song."
    if which == "current":
        return queue.current_item, None
    if which == "next" and queue.next_item is not None:
        return queue.next_item, None
    index = queue.current_index + (1 if which == "next" else -1)
    if index < 0 or index >= queue.items:
        return None, "There is no " + which + " song in this queue."
    items = await client.player_queues.get_queue_items(
        queue.queue_id, limit=1, offset=index
    )
    item = items[0] if items else None
    if item is None:
        return None, "There is no " + which + " song in this queue."
    return item, None


def same_album(left, right):
    return (
        left is not None
        and right is not None
        and (
            left.uri == right.uri
            or (
                getattr(left, "name", None)
                and getattr(right, "name", None)
                and normalized(left.name) == normalized(right.name)
            )
        )
    )


def shuffle_source_error(queue, kind, current, sources, album):
    """Why this queue cannot be shuffled, or None when it can."""
    if (
        current is None
        or queue.current_index is None
        or queue.is_dynamic
        or len(sources) != 1
        or sources[0].media_type != MediaType(kind)
        or (kind == "album" and not same_album(sources[0], album))
    ):
        return (
            "Please start "
            + ("an album" if kind == "album" else "a playlist")
            + " first."
        )
    if queue.shuffle_enabled:
        return "This queue already has shuffle enabled. Please start it normally first."
    return None


async def unbuffered_items(client, queue, boundary):
    """The queue tail after boundary, fetched past Music Assistant's buffer."""
    items, offset = [], boundary + 1
    while offset < queue.items:
        page = await client.player_queues.get_queue_items(
            queue.queue_id, limit=500, offset=offset
        )
        if not page:
            break
        items.extend(page)
        offset += len(page)
    return items


def require_album_tail(items, album):
    if any(
        not same_album(getattr(getattr(item, "media_item", None), "album", None), album)
        for item in items
    ):
        raise ValueError(
            "The remaining queue contains other music. Please start an album first."
        )


async def reorder_shuffled(client, player_id, queue, current, order, original):
    """Apply the shuffled order, restoring the queue when a move fails."""
    ids = list(original)

    async def unchanged_playback():
        latest = await active_queue(client, player_id)
        if (
            latest.queue_id != queue.queue_id
            or latest.current_item is None
            or latest.current_item.queue_item_id != current.queue_item_id
            or latest.index_in_buffer != queue.index_in_buffer
        ):
            raise ValueError("Playback advanced while shuffling. Please try again.")

    try:
        await reorder(
            client,
            queue.queue_id,
            ids,
            [item.queue_item_id for item in order],
            unchanged_playback,
        )
    except Exception:
        # Moves can't be applied at once; put back the order the user had.
        try:
            await reorder(client, queue.queue_id, ids, original)
        except Exception:
            logger.exception("Could not restore the queue order after shuffling")
        raise


async def shuffle_selection(player_id, kind):
    """Reorder only a finite album/playlist tail; never enable shuffle mode."""
    async with connection() as client:
        queue = await active_queue(client, player_id)
        current = getattr(queue, "current_item", None)
        media = getattr(current, "media_item", None)
        album = getattr(media, "album", None)
        sources = getattr(queue, "sources", [])
        error = shuffle_source_error(queue, kind, current, sources, album)
        if error:
            raise ValueError(error)
        boundary = max(
            queue.current_index,
            queue.index_in_buffer if queue.index_in_buffer is not None else -1,
        )
        items = await unbuffered_items(client, queue, boundary)
        if len(items) < 2:
            raise ValueError("There are not enough unbuffered tracks left to shuffle.")
        if kind == "album":
            require_album_tail(items, album)
        order = list(items)
        shuffle(order)
        if order == items:
            order = order[1:] + order[:1]
        original = [item.queue_item_id for item in items]
        await reorder_shuffled(client, player_id, queue, current, order, original)


async def reorder(client, queue_id, ids, wanted, before_move=None):
    """Move queue items until ids (kept up to date) matches the wanted order."""
    for target, item_id in enumerate(wanted):
        if before_move:
            await before_move()
        position = ids.index(item_id)
        if position != target:
            await client.player_queues.move_item(
                queue_id, item_id, pos_shift=target - position
            )
            ids.insert(target, ids.pop(position))


async def shuffle_album(player_id):
    await shuffle_selection(player_id, "album")


async def shuffle_playlist(player_id):
    await shuffle_selection(player_id, "playlist")


MUSIC_INTENTS = {
    "PlaySongIntent": "track",
    "PlayPlaylistIntent": "playlist",
    "PlayArtistIntent": "artist",
    "PlayAlbumIntent": "album",
    "PlayAudiobookIntent": "audiobook",
    FREE_MUSIC_INTENT: "free",
}
INFO_INTENTS = {
    "WhatsPlayingIntent": "current",
    "WhatsNextIntent": "next",
    "WhatsPreviousIntent": "previous",
}
SHUFFLE_INTENTS = {
    "ShuffleAlbumIntent": "album",
    "ShufflePlaylistIntent": "playlist",
}
SONG_INTENTS = {
    "AddFavoriteIntent": ("favorites", True),
    "RemoveFavoriteIntent": ("favorites", False),
    "AddToLibraryIntent": ("library", True),
    "RemoveFromLibraryIntent": ("library", False),
}
RADIO_INTENTS = {
    "StartRadioIntent": "resume",
    "StartStationIntent": "named",
    "NextStationIntent": "next",
    "PreviousStationIntent": "previous",
}
HANDLED_INTENTS = (
    MUSIC_INTENTS.keys()
    | INFO_INTENTS.keys()
    | SHUFFLE_INTENTS.keys()
    | SONG_INTENTS.keys()
    | RADIO_INTENTS.keys()
    | {
        "PlaySimilarIntent",
        "PlayRecommendedIntent",
        "PlayFavoritesIntent",
        "PlayNextIntent",
        "ResumeMusicIntent",
        "AudiobookSuggestionsIntent",
    }
)


def say(response, text):
    return response.speak(escape(text)).set_should_end_session(True).response


def run_now(work, seconds):
    """Run a short MA request inside Alexa's response deadline."""

    async def timed():
        async with asyncio.timeout(seconds):
            return await work()

    return asyncio.run(timed())


def music_assistant_configured():
    return bool(get_env_secret("MA_API_URL") and get_env_secret("MA_API_TOKEN"))


# MA can't be reached or won't let the skill in; the stored stream may still play.
MA_UNREACHABLE = (
    TransportError,
    InvalidServerVersion,
    AuthenticationRequired,
    AuthenticationFailed,
    InvalidToken,
    aiohttp.ClientError,
    OSError,
    TimeoutError,
)


def resume_for_alexa(response, player, supports_apl=False):
    """Alexa's own resume: continue the MA queue silently, with a fresh stream.

    The stream the Echo had before may be gone after a break, and MA's play button for
    this player also arrives here, while MA already reports it as playing. Returns
    None when MA can't be reached, so the caller can replay the stored stream instead.
    """
    try:
        queue_id, current = run_now(
            lambda: prepare_resume(player, refuse_playing=False), 5
        )
    except ValueError as exc:
        return say(response, str(exc))
    except MA_UNREACHABLE:
        logger.warning("Music Assistant unreachable; resuming the stored stream")
        return None
    except Exception:
        logger.exception("Resume failed")
        return say(
            response, "I could not resume your music right now. Please try again."
        )
    from . import util

    media = getattr(current, "media_item", None)
    if getattr(media, "media_type", None) == MediaType.AUDIOBOOK and not (
        supports_apl and util.apl_enabled()
    ):
        return resume_native_audiobook(response, player, queue_id)
    run_after_response(
        player,
        "voice-playback",
        playback_requests.begin(player),
        lambda: resume_queue(queue_id),
    )
    return response.set_should_end_session(True).response


def resume_native_audiobook(response, player, queue_id):
    """Use a fresh MA push directly in the resume response, without a second skill call."""
    import shared_store

    from . import util

    ticket = playback_requests.begin(player)
    handoff = shared_store.begin_resume_handoff(player, ticket)
    try:
        run_after_response(
            player, "voice-playback", ticket, lambda: resume_queue(queue_id)
        )
        url = shared_store.wait_resume_stream(player, handoff, timeout=2.0)
    finally:
        shared_store.cancel_resume_handoff(player, handoff)
    if url and playback_requests.current(ticket):
        logger.info("Using fresh stream in native audiobook resume")
        return util.play(
            url=url, offset=0, text=None, response_builder=response, validate=False
        )
    # A slow push is no longer claimed and MA invokes the usual PlayAudio intent.
    return response.set_should_end_session(True).response


def repeated_play_next(request_id):
    """The song an already handled delivery of this request queued, if any."""
    with _play_next_lock:
        now = time.monotonic()
        for seen, (at, _song) in list(_recent_play_next.items()):
            if now - at > PLAY_NEXT_REPEAT_SECONDS:
                del _recent_play_next[seen]
        return request_id and _recent_play_next.get(request_id, (None, None))[1]


def remember_play_next(request_id, song):
    if request_id:
        with _play_next_lock:
            _recent_play_next[request_id] = (time.monotonic(), song)


def speaking_time(text):
    return len(text) / SPOKEN_CHARACTERS_PER_SECOND


def start_after_answer(player, response, message, work, name="voice-playback"):
    """Answer, then start playback once Alexa has said it; older pending starts end here."""
    ticket = playback_requests.begin(player)

    async def after_answer():
        await asyncio.sleep(speaking_time(message))
        await work()

    run_after_response(player, name, ticket, after_answer)
    return say(response, message)


def run_after_response(player, name, ticket, work):
    """Change playback in the background unless a newer command supersedes it."""

    def run():
        playback_requests.activate(ticket)
        try:
            run_now(work, 90)
            logger.info("%s finished for %s", name, player)
        except playback_requests.SupersededPlayback:
            logger.info("Cancelled superseded %s for %s", name, player)
        except Exception:
            logger.exception("Background %s failed for %s", name, player)

    context = copy_context()
    threading.Thread(target=lambda: context.run(run), name=name, daemon=True).start()


def _playback_error(response, german_book, exc, german_music=False):
    if german_book:
        if isinstance(exc, AudiobookNotFound):
            return say(response, "Ich konnte das Hörspiel nicht finden.")
        if isinstance(exc, AudiobookAmbiguous):
            return say(
                response,
                "Ich habe mehrere Hörspiele gefunden. Bitte nenne den genaueren Titel.",
            )
        if isinstance(exc, TimeoutError):
            return say(
                response,
                "Die Suche hat zu lange gedauert. Bitte versuche es noch einmal.",
            )
        return say(
            response,
            "Ich konnte das Hörspiel gerade nicht vorbereiten. Bitte versuche es noch einmal.",
        )
    if german_music:
        if isinstance(exc, MusicChoiceAmbiguous):
            return say(
                response,
                "Ich habe mehrere Treffer gefunden. Bitte nenne dazu Lied, Album, "
                "Künstler oder Wiedergabeliste.",
            )
        if isinstance(exc, TimeoutError):
            return say(
                response,
                "Die Suche hat zu lange gedauert. Bitte versuche es noch einmal.",
            )
        return say(response, "Ich konnte die Musik gerade nicht eindeutig finden.")
    if isinstance(exc, ValueError):
        return say(response, str(exc))
    if isinstance(exc, TimeoutError):
        return say(
            response,
            "Music Assistant took too long to find that music. Please try again.",
        )
    return say(response, "I could not prepare that music right now. Please try again.")


class VoiceMusicHandler(AbstractRequestHandler):
    def can_handle(self, handler_input):
        intent = getattr(handler_input.request_envelope.request, "intent", None)
        return intent is not None and intent.name in HANDLED_INTENTS

    def handle(self, handler_input):
        """Resolve the request, then answer — one intent branch at a time."""
        name = handler_input.request_envelope.request.intent.name
        slot = (handler_input.request_envelope.request.intent.slots or {}).get("query")
        query = getattr(slot, "value", "") or ""
        device_id = handler_input.request_envelope.context.system.device.device_id
        player, user_id = device_mapping.get_route(device_id)
        response = handler_input.response_builder
        if not player:
            german_dialog = name in {
                "PlayAudiobookIntent",
                "AudiobookSuggestionsIntent",
                FREE_MUSIC_INTENT,
            } and is_german(
                getattr(handler_input.request_envelope.request, "locale", None)
            )
            if german_dialog:
                return say(
                    response, "Bitte ordne diesem Echo zuerst ein Wiedergabegerät zu."
                )
            return say(
                response,
                "Please map this Echo to its player in the bridge devices page first.",
            )
        with user_route(player, user_id):
            return self._dispatch(handler_input, response, player, name, query)

    def _resolve_pending_audiobook_choice(self, handler_input, response, query):
        session = getattr(
            getattr(handler_input, "attributes_manager", None),
            "session_attributes",
            None,
        )
        pending = session.get(AUDIOBOOK_CHOICES_KEY) if session is not None else None
        if pending is None:
            return None, query, None
        pending_items = (
            session.get(AUDIOBOOK_PENDING_ITEMS_KEY) if session is not None else None
        )
        index = audiobook_choice_match(pending, query) if query.strip() else None
        if index is None:
            return ask_audiobook_choice(response, pending), query, None
        if session is not None:
            session.pop(AUDIOBOOK_CHOICES_KEY, None)
            session.pop(AUDIOBOOK_PENDING_ITEMS_KEY, None)
        resolved_item = None
        if pending_items is not None and index < len(pending_items):
            resolved_item = pending_items[index]
        else:
            query = pending[index]
        return None, query, resolved_item

    def _empty_query_response(self, handler_input, response, name):
        if name in {"PlayAudiobookIntent", FREE_MUSIC_INTENT}:
            if is_german(
                getattr(handler_input.request_envelope.request, "locale", None)
            ):
                prompt = (
                    "Was möchtest du hören?"
                    if name == FREE_MUSIC_INTENT
                    else "Welches Hörspiel möchtest du hören?"
                )
                response.speak(prompt)
                response.ask(prompt)
                response.add_directive(ElicitSlotDirective(slot_to_elicit="query"))
                return response.set_should_end_session(False).response
            if name == "PlayAudiobookIntent":
                return say(response, "Please say an audiobook or audio drama name.")
        return say(response, "Please say a song, artist, album or playlist name.")

    def _dispatch(self, handler_input, response, player, name, query):
        resolved_item = None
        if name in {"PlayAudiobookIntent", "AudiobookSuggestionsIntent"}:
            early, query, resolved_item = self._audiobook_request(
                handler_input, response, name, query
            )
            if early is not None:
                return early
            name = "PlayAudiobookIntent"
        if name in RADIO_INTENTS:
            return self._start_radio(response, player, name, query)
        if (name in MUSIC_INTENTS or name == "PlayNextIntent") and not query.strip():
            return self._empty_query_response(handler_input, response, name)
        if name == "PlayNextIntent":
            return self._play_next(response, player, handler_input, query)
        if name in SONG_INTENTS:
            return self._change_song(response, player, name)
        if name in INFO_INTENTS or name in SHUFFLE_INTENTS:
            return self._queue_request(response, player, name)
        if name == "ResumeMusicIntent":
            return self._resume(response, player)
        if name == "PlaySimilarIntent":
            return self._similar(response, player)
        locale = getattr(handler_input.request_envelope.request, "locale", None)
        return self._play_music(
            response,
            player,
            name,
            query,
            locale=locale,
            handler_input=handler_input,
            resolved_item=resolved_item,
        )

    def _audiobook_request(self, handler_input, response, name, query):
        suggestions = name == "AudiobookSuggestionsIntent"
        if (suggestions and not query.strip()) or (
            not suggestions and is_audiobook_suggestion_query(query)
        ):
            return self._suggest_audiobooks(response, handler_input), query, None
        early, chosen_query, item = self._resolve_pending_audiobook_choice(
            handler_input, response, query
        )
        if suggestions and early is None and chosen_query == query and item is None:
            return self._suggest_audiobooks(response, handler_input), query, None
        return early, chosen_query, item

    def _suggest_audiobooks(self, response, handler_input):
        session = getattr(
            getattr(handler_input, "attributes_manager", None),
            "session_attributes",
            None,
        )
        if session is not None:
            session.pop(AUDIOBOOK_CHOICES_KEY, None)
            session.pop(AUDIOBOOK_PENDING_ITEMS_KEY, None)
        try:
            items = run_now(_suggestion_items, 5)
        except Exception:
            logger.exception("Audiobook suggestions failed")
            return say(response, "Ich konnte gerade keine Hörspiel-Vorschläge finden.")
        if not items:
            return say(response, "Ich habe noch keine passenden Hörspiel-Vorschläge.")
        return self._offer_audiobook_choices(response, items, handler_input)

    def _start_radio(self, response, player, name, query):
        try:
            station, queue_id, expected = run_now(
                lambda: prepare_radio(player, RADIO_INTENTS[name], query), 5
            )
        except ValueError as exc:
            return say(response, str(exc))
        except Exception:
            logger.exception("Radio selection failed")
            return say(
                response,
                "I could not find a radio station right now. Please try again.",
            )

        return start_after_answer(
            player,
            response,
            "Starting " + station.name + ".",
            lambda: play_station(player, station, queue_id, expected),
            name="voice-radio",
        )

    def _play_next(self, response, player, handler_input, query):
        request_id = getattr(handler_input.request_envelope.request, "request_id", None)
        if song := repeated_play_next(request_id):
            return say(response, song + " will play next.")
        try:
            song = run_now(lambda: play_next(player, query), 6)
            remember_play_next(request_id, song)
        except ValueError as exc:
            return say(response, str(exc))
        except Exception:
            logger.exception("Play next failed")
            return say(
                response, "I could not queue that song right now. Please try again."
            )
        return say(response, song + " will play next.")

    def _change_song(self, response, player, name):
        try:
            message, change = run_now(
                lambda: plan_song_change(player, *SONG_INTENTS[name]), 5
            )
        except ValueError as exc:
            return say(response, str(exc))
        except Exception:
            logger.exception("Song update failed")
            return say(
                response,
                "I could not update that song right now. Please try again.",
            )
        if change is not None:
            run_after_response(player, "voice-song-update", None, change)
        return say(response, message)

    def _queue_request(self, response, player, name):
        async def queue_request():
            if name in INFO_INTENTS:
                return await queue_information(player, INFO_INTENTS[name])
            await shuffle_selection(player, SHUFFLE_INTENTS[name])
            return "The remaining " + SHUFFLE_INTENTS[name] + " tracks are shuffled."

        try:
            return say(response, run_now(queue_request, 5))
        except ValueError as exc:
            return say(response, str(exc))
        except Exception:
            logger.exception("Voice queue request failed")
            return say(
                response, "I could not finish that queue request. Please try again."
            )

    def _resume(self, response, player):
        try:
            queue_id, current = run_now(lambda: prepare_resume(player), 5)
        except ValueError as exc:
            return say(response, str(exc))
        except Exception:
            logger.exception("Resume failed")
            return say(
                response,
                "I could not resume your music right now. Please try again.",
            )

        what = describe_item(current) if current is not None else "your music"
        return start_after_answer(
            player,
            response,
            "Resuming " + what + ".",
            lambda: resume_queue(queue_id),
        )

    def _similar(self, response, player):
        try:
            run_now(lambda: check_similar(player), 5)
        except ValueError as exc:
            return say(response, str(exc))
        except Exception:
            logger.exception("Similar songs check failed")
            return say(
                response,
                "I could not start similar songs right now. Please try again.",
            )
        return start_after_answer(
            player,
            response,
            "Switching to similar songs after this track.",
            lambda: play_similar(player),
        )

    def _handle_ambiguous_audiobook(self, response, exc, handler_input):
        candidates = [
            item
            for item in getattr(exc, "candidates", [])
            if getattr(item, "name", None)
        ]
        if not candidates or handler_input is None:
            return None
        return self._offer_audiobook_choices(response, candidates, handler_input)

    def _offer_audiobook_choices(self, response, candidates, handler_input):
        labels = _audiobook_choice_labels(candidates)
        items = []
        for item in candidates[:3]:
            authors = getattr(item, "authors", None) or []
            if isinstance(authors, str):
                authors = [authors]
            author_names = [
                entry if isinstance(entry, str) else getattr(entry, "name", "")
                for entry in authors
            ]
            items.append(
                {
                    "name": item.name,
                    "uri": getattr(item, "uri", ""),
                    "authors": author_names,
                    "first_chapter": first_audiobook_chapter(item),
                }
            )
        session = getattr(
            getattr(handler_input, "attributes_manager", None),
            "session_attributes",
            None,
        )
        if session is not None:
            session[AUDIOBOOK_CHOICES_KEY] = labels
            session[AUDIOBOOK_PENDING_ITEMS_KEY] = items
        return ask_audiobook_choice(response, labels)

    def _play_music(
        self,
        response,
        player,
        name,
        query,
        locale=None,
        handler_input=None,
        resolved_item=None,
    ):
        german_book = name == "PlayAudiobookIntent" and is_german(locale)
        german_music = name == FREE_MUSIC_INTENT and is_german(locale)
        locale_args = {"locale": locale} if german_book or german_music else {}
        try:
            if resolved_item is not None:
                selection = run_now(
                    lambda: prepare_audiobook_item(player, resolved_item, locale),
                    6,
                )
            else:
                selection = run_now(
                    lambda: prepare_music(
                        player,
                        query,
                        "favorites"
                        if name == "PlayFavoritesIntent"
                        else MUSIC_INTENTS.get(name, "track"),
                        recommended=name == "PlayRecommendedIntent",
                        **locale_args,
                    ),
                    6,
                )
        except Exception as exc:
            return self._music_selection_error(
                response, handler_input, exc, german_book, german_music
            )
        return start_after_answer(
            player,
            response,
            selection["announcement"],
            lambda: play_music_selection(selection),
        )

    def _music_selection_error(
        self, response, handler_input, exc, german_book, german_music
    ):
        if german_book and isinstance(exc, AudiobookAmbiguous):
            result = self._handle_ambiguous_audiobook(response, exc, handler_input)
            if result is not None:
                return result
        if not isinstance(exc, (ValueError, TimeoutError)):
            logger.exception("Music selection failed")
        return _playback_error(response, german_book, exc, german_music)
