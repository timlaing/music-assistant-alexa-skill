"""Bundled voice-model contracts for issue #71 (invocation name + MA tails)."""

import json
from pathlib import Path

import verification

MODELS = Path(__file__).resolve().parent.parent / "app" / "models"
BUILT_IN = MODELS / "built-in"
INVOCATION = "music assistant"


def _locales():
    return sorted(path.stem for path in MODELS.glob("*.json"))


def _language(data):
    return data["interactionModel"]["languageModel"]


def _model(locale):
    return _language(
        json.loads((MODELS / f"{locale}.json").read_text(encoding="utf-8"))
    )


def _built_in(locale):
    return _language(
        json.loads((BUILT_IN / f"{locale}.json").read_text(encoding="utf-8"))
    )


def _play_audio_samples(locale):
    return next(
        intent["samples"]
        for intent in _model(locale)["intents"]
        if intent["name"] == "PlayAudio"
    )


def test_every_custom_model_invokes_music_assistant():
    # Music Assistant hardcodes `music assistant` in its start commands
    # (ALEXA_LANGUAGE_COMMANDS); the bundled models are the source of truth.
    locales = _locales()
    assert len(locales) > 10  # a glob mistake must not silently pass
    for locale in locales:
        assert _model(locale)["invocationName"] == INVOCATION, locale


def test_every_music_assistant_command_addresses_the_invocation():
    # The table is copied from Music Assistant; pin the locales it must cover
    # so a dropped entry fails here instead of shrinking this test.
    assert set(verification.MA_START_COMMANDS) == {
        "de-DE",
        "en-CA",
        "en-US",
        "es-ES",
        "fr-CA",
        "fr-FR",
        "it-IT",
        "nl-NL",
        "pt-BR",
    }
    commands = [
        verification.MA_DEFAULT_START_COMMAND,
        *verification.MA_START_COMMANDS.values(),
    ]
    for command in commands:
        assert verification._names_invocation(command, INVOCATION), command


def test_play_audio_samples_cover_the_music_assistant_start_command_tail():
    # Where MA's start command is the built-in prefix + a tail ("ask music
    # assistant to play audio"), PlayAudio must offer that exact tail or the
    # composed utterance never matches an intent.
    checked = 0
    for locale in _locales():
        prefix = _built_in(locale)["invocationName"] or ""
        command = verification.MA_START_COMMANDS.get(
            locale, verification.MA_DEFAULT_START_COMMAND
        )
        if not prefix or not command.startswith(prefix):
            continue  # name-only launch (fr) or trailing invocation (nl)
        tail = command[len(prefix) :].strip()
        assert tail in _play_audio_samples(locale), f"{locale}: missing {tail!r}"
        checked += 1
    assert checked >= 8  # de, en-* x5, es-ES, it, pt


def test_american_spanish_locales_offer_the_english_fallback_tail():
    # MA has no es-MX or es-US key and falls back to the English command
    # (upstream table gap; V12 reports it as a warning) — the Spanish models
    # still have to accept the English tail MA actually sends.
    for locale in ("es-MX", "es-US"):
        samples = _play_audio_samples(locale)
        assert "play audio" in samples, locale
        assert "reproduzca audio" in samples, locale  # ready if MA adds the key


def test_built_in_prefixes_address_the_invocation():
    # MA composes pause/resume/stop as "<prefix> <utterance>"; an empty or
    # off-name prefix breaks every control command (the other half of #71).
    for locale in _locales():
        prefix = _built_in(locale)["invocationName"] or ""
        assert prefix, f"{locale}: empty built-in invocation prefix"
        assert verification._names_invocation(prefix, INVOCATION), locale


def test_every_locale_declares_fallback_intent():
    # Amazon supports AMAZON.FallbackIntent in every custom-skill locale.
    for locale in _locales():
        intents = _model(locale)["intents"]
        fallback = [i for i in intents if i["name"] == "AMAZON.FallbackIntent"]
        assert len(fallback) == 1, locale
        assert fallback[0].get("samples", []) == [], locale


def test_audioplayer_models_do_not_extend_builtin_intents():
    # With AUDIO_PLAYER enabled, Amazon forbids custom utterances on standard
    # playback-control intents; AMAZON.SelectIntent is never extendable.
    for locale in _locales():
        extended = [
            i["name"]
            for i in _model(locale)["intents"]
            if i["name"].startswith("AMAZON.")
            and i["name"] != "AMAZON.HelpIntent"
            and i.get("samples")
        ]
        assert not extended, f"{locale}: {extended}"


def test_sample_utterances_are_unique_per_model():
    for locale in _locales():
        seen = {}
        for intent in _model(locale)["intents"]:
            for sample in intent.get("samples", []):
                assert sample not in seen, (
                    f"{locale}: {sample!r} in {seen[sample]} and {intent['name']}"
                )
                seen[sample] = intent["name"]


def test_built_in_utterances_are_unique_per_model():
    for locale in _locales():
        seen = {}
        for intent in _built_in(locale)["intents"]:
            for utterance in intent.get("utterances", []):
                assert utterance not in seen, (
                    f"{locale}: {utterance!r} in {seen[utterance]} and {intent['intent']}"
                )
                seen[utterance] = intent["intent"]


def test_english_locales_share_the_full_voice_search_intent_set():
    # Issues #96 / #182: en-GB (and other en-* locales) must not regress to
    # the legacy PlayAudio-only intent set while en-US keeps voice search.
    us_intents = {intent["name"] for intent in _model("en-US")["intents"]}
    assert {
        "PlaySongIntent",
        "PlayAlbumIntent",
        "PlayArtistIntent",
        "PlayPlaylistIntent",
        "AMAZON.NextIntent",
        "AMAZON.PreviousIntent",
    } <= us_intents
    for locale in sorted(path.stem for path in MODELS.glob("en-*.json")):
        intents = {intent["name"] for intent in _model(locale)["intents"]}
        assert intents >= us_intents, locale


def test_restored_english_locales_keep_basic_radio_start_aliases():
    # These locales previously routed "start my radio" to PlayAudio, which
    # plays a reachable stored stream even without a mapped MA player (#183).
    aliases = {"start my radio", "start my radio please"}
    for locale in ("en-AU", "en-CA", "en-GB", "en-IN"):
        intents = {
            intent["name"]: set(intent.get("samples", []))
            for intent in _model(locale)["intents"]
        }
        assert aliases <= intents["PlayAudio"], locale
        assert not (aliases & intents["StartRadioIntent"]), locale
