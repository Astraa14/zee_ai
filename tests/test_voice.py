"""Unit tests for zee_voice: wake-word detection, ZEE_WAKE_WORD, approvals, and echo queue drain."""

import pytest

import zee_core
import zee_voice


@pytest.fixture(autouse=True)
def _clean_voice_state(monkeypatch):
    """Reset queue, speaking flag, and wake-word env around every test."""
    monkeypatch.delenv("ZEE_WAKE_WORD", raising=False)
    zee_voice._drain_audio_queue()
    monkeypatch.setattr(zee_voice, "is_speaking", False)
    yield
    zee_voice._drain_audio_queue()


@pytest.mark.parametrize(
    "phrase",
    [
        "zee",
        "Zee",
        "hey zee",
        "zee, what time is it",
        "zi",
        "hey zi",
    ],
)
def test_wake_word_matches_default_aliases(phrase):
    assert zee_voice.is_wake_word(phrase) is True


@pytest.mark.parametrize(
    "phrase",
    [
        "z",
        "Z",
        "gen z",
        "ctrl z",
        "a to z",
        "z axis",
        "zealot",
        "brazil",
        "pizza",
        "zipper",
        "",
        None,
    ],
)
def test_wake_word_rejects_standalone_z_and_substrings(phrase):
    assert zee_voice.is_wake_word(phrase) is False


def test_wake_regex_rejects_standalone_z_directly():
    regex = zee_voice.build_wake_regex("")
    assert regex.search("z") is None
    assert regex.search("gen z") is None
    assert regex.search("hey zee") is not None


def test_wake_word_respects_env_config(monkeypatch):
    monkeypatch.setenv("ZEE_WAKE_WORD", "nova, hey atlas")
    assert zee_voice.is_wake_word("nova please check") is True
    assert zee_voice.is_wake_word("Hey Atlas") is True
    assert zee_voice.is_wake_word("hey zee") is False
    assert zee_voice.is_wake_word("supernova") is False


def test_wake_word_blank_env_falls_back_to_defaults(monkeypatch):
    monkeypatch.setenv("ZEE_WAKE_WORD", "   ,  ")
    assert zee_voice.is_wake_word("hey zee") is True
    assert zee_voice.is_wake_word("z") is False


@pytest.mark.parametrize(
    "phrase",
    [
        "yes",
        "Yes, please",
        "approve",
        "ok",
        "okay",
        "sure",
        "go ahead",
        "do it",
        "confirm",
        "allowed",
    ],
)
def test_approval_phrases_positive(phrase):
    assert zee_voice.is_approval_phrase(phrase) is True


@pytest.mark.parametrize(
    "phrase",
    [
        "no",
        "cancel",
        "deny",
        "stop",
        "no, don't do it",
        "no cancel that",
        "book",
        "pressure",
        "yesterday",
        "",
        None,
    ],
)
def test_approval_phrases_negative_and_non_substring(phrase):
    assert zee_voice.is_approval_phrase(phrase) is False


def test_speak_drains_echo_queue_and_resets_speaking_flag(monkeypatch):
    zee_voice.q.put(b"stale-echo-1")
    zee_voice.q.put(b"stale-echo-2")
    observed_during_tts = []

    def fake_speak(text, wait=True):
        observed_during_tts.append((text, wait, zee_voice.is_speaking))
        # Simulate another frame sneaking in before TTS returns.
        zee_voice.q.put(b"echo-during-tts")

    monkeypatch.setattr(zee_core, "speak", fake_speak)

    zee_voice.speak("Hello there")

    assert observed_during_tts == [("Hello there", True, True)]
    assert zee_voice.is_speaking is False
    assert zee_voice.q.empty() is True


def test_speak_drains_queue_even_when_tts_raises(monkeypatch):
    zee_voice.q.put(b"echo-before-error")

    def failing_speak(text, wait=True):
        raise RuntimeError("tts backend failed")

    monkeypatch.setattr(zee_core, "speak", failing_speak)

    with pytest.raises(RuntimeError, match="tts backend failed"):
        zee_voice.speak("Oops")

    assert zee_voice.is_speaking is False
    assert zee_voice.q.empty() is True


def test_audio_callback_drops_frames_while_speaking(monkeypatch):
    monkeypatch.setattr(zee_voice, "is_speaking", True)
    zee_voice.audio_callback(b"\x01\x02", 2, None, None)
    assert zee_voice.q.empty() is True

    monkeypatch.setattr(zee_voice, "is_speaking", False)
    zee_voice.audio_callback(b"\x03\x04", 2, None, None)
    assert zee_voice.q.get_nowait() == b"\x03\x04"


def test_handle_transcript_approval_and_denial(monkeypatch):
    calls = []
    spoken = []
    monkeypatch.setattr(
        zee_core, "approve_action", lambda aid, actor=None: calls.append(("approve", aid, actor))
    )
    monkeypatch.setattr(
        zee_core, "deny_action", lambda aid, actor=None: calls.append(("deny", aid, actor))
    )
    monkeypatch.setattr(zee_voice, "speak", lambda text: spoken.append(text))

    pending = {"id": "req-1"}
    next_pending, should_exit = zee_voice.handle_transcript("yes go ahead", pending)
    assert (next_pending, should_exit) == (None, False)
    assert calls == [("approve", "req-1", "voice")]
    assert spoken == ["Approved."]

    calls.clear()
    spoken.clear()
    next_pending, should_exit = zee_voice.handle_transcript("no, don't do it", {"id": "req-2"})
    assert (next_pending, should_exit) == (None, False)
    assert calls == [("deny", "req-2", "voice")]
    assert spoken == ["Cancelled."]


def test_handle_transcript_wake_and_exit(monkeypatch):
    broadcasts = []
    spoken = []
    monkeypatch.setattr(zee_voice, "_broadcast_wake", lambda text: broadcasts.append(text))
    monkeypatch.setattr(zee_voice, "speak", lambda text: spoken.append(text))

    next_pending, should_exit = zee_voice.handle_transcript("hey zee", None)
    assert (next_pending, should_exit) == (None, False)
    assert broadcasts == ["hey zee"]
    assert spoken == ["Yes, sir?"]

    spoken.clear()
    next_pending, should_exit = zee_voice.handle_transcript("shutdown", None)
    assert (next_pending, should_exit) == (None, True)
    assert spoken == ["Shutting down. Goodbye."]


def test_check_sound_device_handles_missing_backend(monkeypatch):
    monkeypatch.setattr(zee_voice, "sd", None)
    assert zee_voice._check_sound_device() is False
