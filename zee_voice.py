"""ZEE offline voice loop (Vosk + sounddevice).

Run standalone (``python zee_voice.py``) or as part of the daemon via
:func:`run_voice_loop` (``zee daemon`` / ``zee start``).

When the wake word "zee" is heard the loop broadcasts a ``wake`` event on the
SSE channel (``/events``) so the desktop GUI can raise itself.
"""

import json
import os
import queue
import re
import sys
import threading

try:
    import sounddevice as sd
except (ImportError, OSError):
    sd = None

import events
import zee_core
from zee_core import log

q = queue.Queue()
is_speaking = False

DEFAULT_WAKE_WORDS = ("zee", "zi")


def build_wake_regex(wake_word_spec=None):
    """Build a case-insensitive word-boundary regex for configured wake words.

    ``wake_word_spec`` may be a comma-separated string (matching ``ZEE_WAKE_WORD``).
    When unset or blank, defaults to ``("zee", "zi")`` without standalone ``"z"``.
    """
    raw = os.getenv("ZEE_WAKE_WORD", "") if wake_word_spec is None else wake_word_spec
    terms = [part.strip() for part in raw.split(",") if part.strip()]
    if not terms:
        terms = list(DEFAULT_WAKE_WORDS)
    # Longest phrases first so multi-word triggers match before short aliases.
    terms.sort(key=len, reverse=True)
    alternation = "|".join(re.escape(term) for term in terms)
    return re.compile(rf"\b(?:{alternation})\b", re.IGNORECASE)


_LAST_WAKE_ENV = os.getenv("ZEE_WAKE_WORD", "")
_WAKE_RE = build_wake_regex(_LAST_WAKE_ENV)

_APPROVAL_WORDS = (
    "yes",
    "approve",
    "ok",
    "okay",
    "sure",
    "go ahead",
    "do it",
    "confirm",
    "allowed",
)
_APPROVAL_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(word) for word in _APPROVAL_WORDS) + r")\b",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"\b(?:no|nope|cancel|deny|stop|don't|do not|never|abort|reject|decline)\b",
    re.IGNORECASE,
)


def _active_wake_re():
    """Return the active wake-word regex, rebuilding if ZEE_WAKE_WORD changed."""
    global _LAST_WAKE_ENV, _WAKE_RE
    current_env = os.getenv("ZEE_WAKE_WORD", "")
    if current_env != _LAST_WAKE_ENV:
        _LAST_WAKE_ENV = current_env
        _WAKE_RE = build_wake_regex(current_env)
    return _WAKE_RE


def _drain_audio_queue():
    """Discard any queued audio frames without blocking."""
    while True:
        try:
            q.get_nowait()
        except queue.Empty:
            break


def speak(text):
    global is_speaking

    # Cover ears so the microphone ignores our own voice
    is_speaking = True
    try:
        zee_core.speak(text, wait=True)
    finally:
        # Empty the queue of any echoes
        _drain_audio_queue()
        is_speaking = False


def is_wake_word(text):
    """True when the user said the configured wake word (case-insensitive)."""
    if not text:
        return False
    return bool(_active_wake_re().search(text))


def is_approval_phrase(text):
    """True when ``text`` expresses approval without negation."""
    if not text:
        return False
    if _NEGATION_RE.search(text):
        return False
    return bool(_APPROVAL_RE.search(text))


def open_application(command):
    """Open any installed app or website from a voice command. Returns True if handled."""
    m = re.match(
        r"^(?:please\s+)?(?:open|start|launch|run)\s+(?:the\s+)?(.{1,40})$",
        command,
    )
    name = m.group(1).strip() if m else None
    if not name:
        return False
    result = zee_core.run_tool("open_app", {"app": name}, actor="voice")
    if result.get("opened") or result.get("opened_website"):
        speak(f"Opening {name}.")
        return True
    return False


def handle_brain(text):
    """Ask the Ollama brain. Returns a pending approval dict, or None."""
    try:
        answer = zee_core.ask_ollama(text, actor="voice")
    except Exception as e:
        speak("I'm sorry, I am having trouble connecting " "to my cognitive processor.")
        log.error(f"Brain error: {e}")
        return None

    if answer.approval is not None:
        speak(answer.text + " Say yes to approve, or no to cancel.")
        return answer.approval
    speak(answer.text)
    return None


def broadcast_event(payload):
    """Emit an SSE event to every connected client (GUI raises on wake).

    payload is a JSON-serializable dict, e.g. ``{"type": "wake", "text": ...}``.
    Best-effort: failures are logged by events.broadcast, never raised.
    """
    events.broadcast(payload)


def _broadcast_wake(text):
    import time

    now = time.time()
    broadcast_event(
        {
            "type": "wake",
            "phrase": text,
            "text": text,
            "ts": now,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
        }
    )


def audio_callback(indata, frames, time, status):
    global is_speaking
    if status:
        log.warning(f"Audio status: {status}")

    # Only save the audio if ZEE is NOT currently speaking
    if not is_speaking:
        q.put(bytes(indata))


def _check_vosk_model():
    """Fail fast with clear instructions when the Vosk model is missing."""
    if not zee_core.find_vosk_model():
        log.error(
            "Vosk model not found. Download one from "
            "https://alphacephei.com/vosk/models and unpack it as 'model' "
            "in the project folder. The web UI (zee_api.py) does NOT need it."
        )
        return False
    try:
        import vosk  # noqa: F401 — bundle sanity: module + native lib present
    except Exception as e:
        log.error(
            f"Vosk import failed ({e}); reinstall with "
            "'pip install vosk' (or use the bundled build). "
            "The web UI does NOT need it."
        )
        return False
    return True


def _check_sound_device():
    """Warn early when no microphone input device is available."""
    if sd is None:
        log.error(
            "Audio backend (sounddevice/PortAudio) unavailable. "
            "The voice loop cannot listen without a microphone."
        )
        return False
    try:
        sd.query_devices()
        return True
    except Exception as e:
        log.error(
            f"No audio input device detected: {e}. "
            "The voice loop cannot listen without a microphone."
        )
        return False


def handle_transcript(text, pending_approval):
    """Process one recognized utterance and return ``(next_pending_approval, should_exit)``."""
    if pending_approval is not None:
        if is_approval_phrase(text):
            zee_core.approve_action(pending_approval["id"], actor="voice")
            speak("Approved.")
        else:
            zee_core.deny_action(pending_approval["id"], actor="voice")
            speak("Cancelled.")
        return None, False

    if is_wake_word(text):
        _broadcast_wake(text)
        speak("Yes, sir?")
    elif "open" in text:
        if not open_application(text):
            return handle_brain(text), False
    elif "stop" in text or "exit" in text or "shutdown" in text:
        speak("Shutting down. Goodbye.")
        return None, True
    else:
        return handle_brain(text), False
    return None, False


def run_voice_loop():
    """Background-able entry point: blocks listening for the wake word.

    Broadcasts a ``wake`` SSE event whenever "zee" is heard, so a connected
    GUI can raise itself. Returns when the user says stop/exit/shutdown.
    """
    log.info("Starting ZEE voice loop...")

    if not _check_vosk_model():
        sys.exit(1)
    import vosk

    if not _check_sound_device():
        sys.exit(1)

    # Diagnostics: warn (don't stop) if Ollama or the model is missing —
    # the brain fails gracefully per request, but the user should know.
    if not zee_core.check_ollama():
        log.error(
            "Ollama server is not reachable. Start it with 'ollama serve' "
            "and pull the model first: ollama pull " + zee_core.OLLAMA_MODEL
        )

    model = vosk.Model(zee_core.find_vosk_model())
    samplerate = 16000
    pending_approval = None

    # Audio must be initialized in the main thread before any speech threads.
    zee_core.init_audio()
    # Preload the model so the first question isn't slow.
    threading.Thread(target=zee_core.warmup_model, daemon=True).start()

    with sd.RawInputStream(
        samplerate=samplerate, blocksize=8000, dtype="int16", channels=1, callback=audio_callback
    ):
        rec = vosk.KaldiRecognizer(model, samplerate)

        speak("I am online and ready.")
        log.info("Listening... (Press Ctrl+C to stop)")

        while True:
            data = q.get()
            if rec.AcceptWaveform(data):
                result = json.loads(rec.Result())
                text = result.get("text", "")

                if not text:
                    continue
                log.info(f"You said: {text}")

                pending_approval, should_exit = handle_transcript(text, pending_approval)
                if should_exit:
                    break


def main():
    try:
        run_voice_loop()
    except KeyboardInterrupt:
        log.info("Program stopped manually.")


if __name__ == "__main__":
    main()
