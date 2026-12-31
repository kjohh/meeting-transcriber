from __future__ import annotations

import atexit
import ctypes
import fcntl
import io
import json
import logging
import multiprocessing as mp
import os
import queue
import re
import secrets
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import wave
from collections import Counter, deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from logging.handlers import RotatingFileHandler
from typing import Any, Optional

import numpy as np
import sounddevice as sd
from flask import Flask, Response, abort, jsonify, request, send_file
from groq import Groq

import meeting_audio
import meetings
import speakers

# ─── Config ───────────────────────────────────────────────────────────────────

SAMPLE_RATE = 16000

# Silence-aware chunking parameters (approach inspired by lazy-take-notes).
# A chunk is triggered when EITHER the buffer hits CHUNK_DURATION (hard cap)
# OR the tail goes silent for PAUSE_DURATION while the body had speech (natural
# sentence boundary). OVERLAP samples are retained between chunks so the next
# transcription gets context.
CHUNK_DURATION = 25.0           # seconds — hard cap when speech is continuous
OVERLAP = 1.0                   # seconds — retained tail for context bleed
PAUSE_DURATION = 1.5            # seconds without speech required to trigger
MIN_SPEECH = 2.0                # don't trigger before this much audio buffered

# Speech detection (Silero VAD, see "Speech detection" below). Loudness is not
# used to decide what is speech: a level gate threw away quiet speakers whole
# and took soft continuous speech for a pause.
VAD_THRESHOLD = 0.5             # per-frame speech probability (Silero default)
VAD_TARGET_RMS = 0.05           # level the detector's input is brought to…
VAD_GAIN_MAX = 30.0             # …with at most this gain (about +30 dB)
VAD_PROBE_STEP = 0.3            # seconds of new audio between pause checks
MIN_ACTIVE_SPEECH = 0.1         # seconds of speech a chunk needs to be sent to
                                # Whisper. Low so a lone "對" survives.
SILENCE_THRESHOLD = 0.005       # per-frame RMS fallback, used only if the
                                # detector can't be loaded

PORT = 0  # real port assigned at launch (bound to a free one; see __main__)

# Consecutive failed system-audio (re)connects before we tell the user that
# only the mic is recorded. From then on it is tried every SYS_RETRY seconds.
MAX_SYS_RECONNECT = 5
SYS_RETRY = 45.0
# The helper sends zeros while nothing plays, so no bytes at all for this long
# (and nothing from it on stderr either) means it hangs. It may still be waiting
# for the user to answer macOS's question when the permission isn't settled.
SYS_HANG, SYS_HANG_ASKING = 8.0, 60.0
# A capture that starts fine but keeps breaking off. Every restart loses about
# a second of the other side, so after this many drops in this many seconds
# the user is told, again every SYS_REMIND seconds while it goes on, and the
# all-clear waits until one capture has run for SYS_STEADY seconds.
SYS_DROPS, SYS_DROP_WINDOW = 3, 30.0
SYS_STEADY, SYS_REMIND = 15.0, 60.0
# Seconds of nothing but zeros while some program plays before the user is told.
# A call where nobody speaks looks the same (someone who joined early), so not
# at once, and once there has been sound in this recording much later.
SYS_SILENT, SYS_SILENT_LATER = 90, 180

# The microphone calls back every 100 ms, paused or not. When it hasn't for
# MIC_QUIET seconds its device is gone, and the default one of now is opened;
# again after 4, 8 and then every MIC_RETRY seconds while that doesn't help.
MIC_TICK, MIC_QUIET, MIC_RETRY = 0.25, 2.0, 10.0

# /stop waits this long for the devices to be let go. What takes longer ends by
# itself, without touching the next recording.
STOP_WAIT = 6.0

# Groq chat model used for EN→ZH live translation. Swap if Groq retires it
# (llama-3.3-70b-versatile was shut down 2026-08-16). gpt-oss is a reasoning
# model: keep reasoning low and out of the response so the content is just
# the translation and latency stays ~0.6s.
TRANSLATE_MODEL = "openai/gpt-oss-120b"

# ── Mixing / signal conditioning ──
MIX_TARGET_RMS = 0.09     # per-stream loudness target before summing mic+sys
MIX_GAIN_MAX = 4.0        # cap on per-stream boost (don't over-amplify a stream)
MIX_GAIN_EMA = 0.3        # smoothing on the per-stream gain across chunks (0..1,
                          # lower = smoother) so levels don't pump between chunks
MIC_GATE_GRACE = 3.0      # seconds. Mic samples are withheld until system audio
                          # is READY (so mic[0] and sys[0] share a wall-clock
                          # start and aren't summed with a ~1s skew); after this
                          # grace we record mic anyway (mic-only fallback / slow
                          # ScreenCaptureKit warmup).

# ── Chunk worker ──
CHUNK_POLL = 0.1          # chunk-loop poll interval (matches the 100ms block
                          # cadence; tighter pause-boundary detection than 0.3s)

# ── Prompt conditioning ──
PROMPT_CHAIN_CHARS = 160  # chars of prior transcript carried as cross-chunk
                          # context (was 80 — too short to keep continuity)
PROMPT_CHAIN_KEEP = 2     # number of recent segments kept in the chain
PROMPT_MAX_CHARS = 330    # hard cap on the assembled prompt (~224 Whisper tokens
                          # for CJK-heavy text); the style prime is placed LAST so
                          # Whisper's tail-keep truncation never drops it

# ── Local whisper.cpp decoding ──
LOCAL_BEAM_SIZE = 5       # beam search (default greedy beam=-1 is lower accuracy);
                          # needs params_sampling_strategy=1 on the Model to engage

# ── Cloud (Groq) model selection ──
CLOUD_MODEL_LIVE = "whisper-large-v3-turbo"  # live default: speed helps serial display
CLOUD_MODEL_BATCH = "whisper-large-v3"       # upload/batch: no latency cost → use accuracy


def _is_frozen_bundle() -> bool:
    """True when running inside a py2app-built .app bundle (read-only)."""
    return getattr(sys, "frozen", False) or "RESOURCEPATH" in os.environ


def _resource_dir() -> str:
    """Where bundled read-only assets live (Swift binary, static files).
    In source mode this is the project root; in a py2app bundle it's
    Contents/Resources/."""
    if _is_frozen_bundle():
        return os.environ.get("RESOURCEPATH") or os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(os.path.abspath(__file__))


def _data_dir_override() -> Optional[str]:
    """MT_DATA_DIR: tests, or trying things out without touching real meetings.
    Set but empty is a mistake, and must not silently mean the real folder."""
    d = os.environ.get("MT_DATA_DIR")
    if d is None:
        return None
    if not d.strip() or os.path.abspath(d) == os.sep:
        raise SystemExit(f"MT_DATA_DIR is not a usable folder: {d!r}")
    return os.path.abspath(d)


def _user_data_dir() -> str:
    """Where mutable per-user state goes (config, vocab).
    Source mode: project root (gitignored). Bundle: ~/Library/Application Support/Meeting Transcriber/.
    MT_DATA_DIR overrides both."""
    if d := _data_dir_override():
        os.makedirs(d, exist_ok=True)
        return d
    if _is_frozen_bundle():
        d = os.path.expanduser("~/Library/Application Support/Meeting Transcriber")
        os.makedirs(d, exist_ok=True)
        return d
    return os.path.dirname(os.path.abspath(__file__))


APP_NAME = "Meeting Transcriber"
LOG_DIR = (os.path.join(_data_dir_override(), "logs") if _data_dir_override()
           else os.path.expanduser(f"~/Library/Logs/{APP_NAME}"))
LOG_FILE = os.path.join(LOG_DIR, "app.log")
WHISPER_LOG_FILE = os.path.join(LOG_DIR, "whisper.log")
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 3

log = logging.getLogger("mt")


class _StreamToLogger(io.TextIOBase):
    """File-like sink so existing print(..., file=sys.stderr) calls and
    Flask/werkzeug output land in the log file inside the .app, where no
    terminal is attached."""

    def __init__(self, level: int):
        self._level = level
        self._buf = ""

    def write(self, s: str) -> int:
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            if line.strip():
                log.log(self._level, line.rstrip())
        return len(s)

    def flush(self):
        if self._buf.strip():
            log.log(self._level, self._buf.rstrip())
        self._buf = ""


class _RedactFilter(logging.Filter):
    """Keep the per-launch session token (it rides on the first URL the
    window opens) and any Groq key out of the log file."""
    _pat = re.compile(r"([?&]t=)[A-Za-z0-9_\-]+|gsk_[A-Za-z0-9]+")

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        red = self._pat.sub(lambda m: (m.group(1) or "") + "<redacted>", msg)
        if red != msg:
            record.msg, record.args = red, ()
        return True


def setup_logging():
    """Rotating log in ~/Library/Logs/<App>/ (app.log, 3 × 2 MB). In the .app,
    stdout/stderr are routed into it too; in a source run they stay on the
    terminal and are mirrored to the file."""
    os.makedirs(LOG_DIR, exist_ok=True)
    handler = RotatingFileHandler(LOG_FILE, maxBytes=LOG_MAX_BYTES,
                                  backupCount=LOG_BACKUPS, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    handler.addFilter(_RedactFilter())
    try:
        os.chmod(LOG_FILE, 0o600)
    except OSError:
        pass
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if _is_frozen_bundle():
        sys.stdout = _StreamToLogger(logging.INFO)
        sys.stderr = _StreamToLogger(logging.WARNING)
    else:
        root.addHandler(logging.StreamHandler(sys.__stderr__))
    log.info("%s %s starting (pid %d)", APP_NAME, APP_VERSION, os.getpid())


BINARY = os.path.join(_resource_dir(), "native/.build/release/coreaudio_tap")
CONFIG_FILE = os.path.join(_user_data_dir(), ".config.json")
# One folder per recording / uploaded file, saved on every new or edited line
# (see meetings.py).
MEETINGS_DIR = os.path.join(_user_data_dir(), "meetings")
# Where versions up to 0.1.16 autosaved their only transcript. Read once, by
# open_library(), which moves it into the library.
DRAFT_FILE = os.path.join(_user_data_dir(), ".draft.json")
VOCAB_FILE = os.path.join(_user_data_dir(), ".vocab.local")

# Downloadable local models. Pinned to a repo commit and verified against the
# file's SHA256 (Hugging Face serves the LFS sha256 as the X-Linked-ETag), so a
# truncated or tampered download is never loaded. Stored in pywhispercpp's
# MODELS_DIR (shared with lazy-take-notes: no double download on machines that
# have both).
BREEZE_REPO = "alan314159/Breeze-ASR-25-whispercpp"
WHISPER_CPP_REPO = "ggerganov/whisper.cpp"
MODEL_REGISTRY: dict[str, dict] = {
    "large-v3-turbo-q8_0": {
        "repo": WHISPER_CPP_REPO,
        "revision": "5359861c739e955e79d9a303bcbc70fb988958b1",
        "file": "ggml-large-v3-turbo-q8_0.bin",
        "size": 874188075,
        "sha256": "317eb69c11673c9de1e1f0d459b253999804ec71ac4c23c17ecf5fbe24e259a1",
    },
    "breeze-q8": {
        "repo": BREEZE_REPO,
        "revision": "c7f120183c8e8ad932f315e04e3d0359d839702d",
        "file": "ggml-model-q8_0.bin",
        "size": 1656129708,
        "sha256": "669eb226a0e23b42465a6d2f60ce1902fbd534e19faab59511730420eb25e90d",
    },
}

# Small multilingual model shipped inside the app so local transcription works
# the moment onboarding ends, with zero download. Used only until the model the
# user's language wants has been downloaded (in the background).
BUNDLED_MODEL = "small-q5_1"
BUNDLED_MODEL_FILE = "ggml-small-q5_1.bin"


def bundled_model_path() -> Optional[str]:
    candidates = [
        os.path.join(_resource_dir(), "models", BUNDLED_MODEL_FILE),        # .app
        os.path.join(_resource_dir(), "build-cache", BUNDLED_MODEL_FILE),   # source run
    ]
    return next((p for p in candidates if os.path.exists(p)), None)


app = Flask(__name__, static_folder=os.path.join(_resource_dir(), "static"))


def _allowed_origins() -> frozenset:
    return frozenset([
        "",  # top-level navigation from pywebview sends no Origin
        f"http://localhost:{PORT}",
        f"http://127.0.0.1:{PORT}",
    ])


# Per-launch secret. The window opens `/?t=<token>`; that first request trades
# the token for an HttpOnly, SameSite=Strict cookie, and every later request
# must carry it. Only our own webview ever sees the token, so another program
# on this Mac (or a web page) can no longer start a recording or pull the
# transcript through the local server. MT_NO_TOKEN=1 disables it for
# debugging the page in a normal browser.
SESSION_TOKEN = secrets.token_urlsafe(32)
SESSION_COOKIE = "mt_session"


def _token_required() -> bool:
    return os.environ.get("MT_NO_TOKEN") != "1"


@app.before_request
def _enforce_origin():
    """Two checks on every request:

    1. Origin: a browser tab on a malicious site could `fetch()` this
       localhost server; browsers always send Origin on cross-origin requests,
       so anything not from our own page is rejected.
    2. Session token (see SESSION_TOKEN): blocks local non-browser callers,
       which can send any Origin they like (or none)."""
    origin = request.headers.get("Origin", "")
    if origin not in _allowed_origins():
        abort(403)
    if not _token_required():
        return None
    if request.cookies.get(SESSION_COOKIE) == SESSION_TOKEN:
        return None
    if request.path in ("/", "/strip") and secrets.compare_digest(request.args.get("t", ""), SESSION_TOKEN):
        resp = app.redirect(request.path)  # drop the token from the visible URL
        resp.set_cookie(SESSION_COOKIE, SESSION_TOKEN, httponly=True, samesite="Strict", path="/")
        return resp
    abort(403)


# ─── Global state ─────────────────────────────────────────────────────────────

_recording = False
_paused = False
_language = "zh"     # default: force Chinese. This user's meetings are zh/en
                     # code-switched; the Chinese decoder natively interleaves
                     # Latin tokens, and forcing zh turns on the bilingual style
                     # prime + the zh hallucination/script-lock cleanup. "auto"
                     # gave no prime and flip-flopped language per chunk.
_backend = "local"   # "cloud" (Groq) or "local" (whisper.cpp). Default local
                     # to match onboarding's privacy-first preselection.

# Set when system audio reaches READY; gates mic-buffer appends so the two
# streams start at the same wall-clock instant (see _mic_cb / MIC_GATE_GRACE).
_sys_ready = threading.Event()
_mic_gate_deadline = 0.0  # monotonic time after which mic records even if sys isn't ready

# Per-stream mix gains, EMA-smoothed across chunks so loudness matching doesn't
# pump between chunks. Reset at session start.
_mix_gain_sys = 1.0
_mix_gain_mic = 1.0
_chunk_worker_thread: Optional[threading.Thread] = None
_transcribe_consumer_thread: Optional[threading.Thread] = None
_mic_test_stream = None  # separate stream used by onboarding mic preview
# Held for every call that opens, closes or lists audio devices; see _devices.
_device_lock = threading.Lock()
_main_window = None      # pywebview window; set in __main__
_on_language = None      # called with the new interface language; set in __main__
_on_starting = None      # called when a recording is about to start (or fail to); set in __main__
_on_recording = None     # called with True / False (and whether the window may go); set in __main__


def _set_quit_guard(on: bool):
    """Ask before closing the window. pywebview reads `confirm_close` at close
    time, so flipping it here is enough (a custom `closing` handler that opens
    a dialog deadlocks ⌘Q). _before_quit sets it from _unfinished(), which
    knows about more than a running recording."""
    if _main_window is not None:
        _main_window.confirm_close = on

# Recording-lifecycle mutations (start/stop/pause/clear, swift_proc, mic_stream,
# worker threads) all serialise through this lock so a double-click or a
# Flask threadpool race can't half-flip state.
_lifecycle_lock = threading.Lock()

# Bounded queue of audio chunks waiting to be transcribed. One consumer
# thread drains it serially — prevents Groq slow / network glitch from
# piling up transcribe threads, and prevents two local-whisper inferences
# from contending for CPU at the same time.
_transcribe_queue: "queue.Queue" = queue.Queue(maxsize=8)

# Set by /stop AFTER the chunk worker is joined (its final flush already
# enqueued). The consumer only checks this on an empty queue, so it always
# drains the last flushed chunk before exiting — fixes a dropped-tail race.
_consumer_should_exit = threading.Event()
_session_key = ""   # Groq key of the recording in progress ("" = not needed)

# Download state (local backend only). Lock-protected so SSE clients can poll.
_download_state: dict = {"active": False, "percent": 0, "model": "", "error": ""}
_download_lock = threading.Lock()

# Whisper inference runs in a spawn subprocess so heavy compute doesn't pin
# P-cores via the parent GUI process's user-interactive QoS. One worker
# per recording session, started at /start and reaped at /stop.
_local_worker: Optional["LocalWhisperWorker"] = None
_local_worker_lock = threading.Lock()
# Whose model the one local worker has: held from deciding that until it is
# loaded, by /start (local) and by files. Loading takes seconds, so a file must
# not hold _lifecycle_lock meanwhile: pausing and stopping would wait for it.
# Taken before _lifecycle_lock, never while holding that.
_model_lock = threading.Lock()

# Prompt chain — last N transcript segments fed back as conditioning. Whisper's
# prompt window is ~224 tokens, so we cap by char count and keep only recent.
_prompt_chain: list[str] = []

# Whisper's `prompt` parameter is conditioning context (not instruction).
# Best practice for code-switched zh/en meetings: force language="zh" so the
# decoder stays in Chinese mode (which natively interleaves Latin tokens),
# and provide example sentences that demonstrate the expected style. The
# decoder mimics the style of the prompt, not its semantic content.
# Kept deliberately short: it competes with vocab + the prompt chain for
# Whisper's ~224-token prompt window, and a bloated prime crowds the chain out
# (or gets truncated itself). Two representative code-switched sentences are
# enough to set the style.
_BILINGUAL_PROMPT = (
    "以下是繁體中文與英文混合的工作會議逐字稿。"
    "這個 feature 的 spec 還沒 finalize,等 review 完再 follow up,我們先 sync 一下 priority。"
)
# Rolling source-line context for translation (separate from the ASR prompt
# chain). Gives the translator cross-sentence context so pronouns / continuations
# resolve across chunk boundaries.
_translate_ctx: "deque[str]" = deque(maxlen=2)
_sys_buf: list[np.ndarray] = []
_mic_buf: list[np.ndarray] = []
_buf_lock = threading.Lock()
# What the page shows: the lines of every session since the last /clear. Each
# entry is the very dict stored in its meeting (meetings.make_line), so an edit
# through either one changes both. text is the original transcription, tr the
# (optional) translation, tag an optional label (e.g. an uploaded filename),
# start/end seconds on the meeting's audio, source "mic" | "sys" | "".
# _lines and _view (the meetings those lines belong to) are guarded by
# _library.lock.
_lines: list[dict] = []
_view: list[dict] = []
_library = meetings.MeetingStore(MEETINGS_DIR, on_unsaved=lambda on: _unsaved_changed(on))

# EN→ZH live translation toggle. Off by default — the user opts in per session.
# Mirrors the config "translate" flag; set on launch and via /translate.
_translate_enabled = False

# Live Groq rate-limit snapshot for translation, read from response headers.
# x-ratelimit-remaining-requests is the per-DAY window, so this is the
# authoritative "how many translations left today" — accurate across app
# restarts and other clients on the same key (it's the server's own count).
_translate_usage: dict = {"limit": 0, "used": 0, "remaining": 0, "reset": "", "exhausted": False}
_swift_proc: Optional[subprocess.Popen] = None
_sys_capture_thread: Optional[threading.Thread] = None
_sys_audio: Optional["SysAudio"] = None     # of the recording in progress, or the last one
_mic_stream = None              # the latest one; each belongs to the _mic_supervisor that closes it
_mic_thread: Optional[threading.Thread] = None
_mic_beat = 0                   # counts the mic's callbacks
# Guarded by _buf_lock:
_mic_gap = False                # the mic has been away: its next block is preceded by silence
_mic_end: Optional[tuple[int, float]] = None    # where the mic's audio ends: (sample, monotonic time)
_buf_cut = 0                    # samples taken off the front of the buffers so far
_sse_clients: list[queue.Queue] = []
_transcribing = False  # True while waiting for Groq response
_sys_bands = (0.0, 0.0, 0.0)    # see _bands


def _broadcast(event_type: str, data):
    for q in list(_sse_clients):
        try:
            q.put_nowait({"type": event_type, "data": data})
        except queue.Full:
            pass


# What the user has to know for as long as it is so, in the order it began. A
# notice is a key; its words are in static/text.js, and both windows show it.
#   mic_lost    the microphone stopped and can't be reopened
#   sys_silent  something is playing, but nothing of it is captured
#   not_saved   a transcript is not on disk; tried again until it is
#   audio_lost  the recording could not be written on; the transcript goes on
_notices: list[str] = []


def _notice(key: str, on: bool):
    """Turn a notice on or off. A page that connects later gets the ones that
    are on from its first event."""
    if on and key not in _notices:
        _notices.append(key)
    elif not on and key in _notices:
        _notices.remove(key)
    _broadcast("notice", {"key": key, "on": on})


def _set_status(msg: str):
    _broadcast("status", msg)


def _append_line(text: str, tr: str = "", tag: str = "", ts: Optional[str] = None,
                 start: Optional[float] = None, end: Optional[float] = None,
                 source: str = "", meeting: Optional[dict] = None):
    """Add a line to *meeting* (and save it), and to the page if that meeting
    is on it. A line that arrives after its meeting was cleared from the page
    still reaches the meeting, never the next one."""
    line = meetings.make_line(
        ts=ts or datetime.now().strftime("%H:%M:%S"), text=text, tr=tr, tag=tag,
        start=None if start is None else round(start, 2),
        end=None if end is None else round(end, 2), source=source)
    where = {}
    with _library.lock:
        if meeting is not None and not _library.exists(meeting["id"]):
            return      # deleted while this was being transcribed
        if meeting is not None:
            meeting["lines"].append(line)
            meeting["duration"] = max(meeting["duration"], line["end"] or 0.0)
            meeting["unsaved"] = True
            _library.save(meeting)
            where = {"meeting": meeting["id"], "index": len(meeting["lines"]) - 1,
                     "in_person": meetings.in_person(meeting),
                     "live": _recording and _session is not None and _session.meeting is meeting}
        shown = meeting is None or any(m is meeting for m in _view)
        if shown:
            _lines.append(line)
    _broadcast("transcript", {**line, **where})


_WHO = {"zh": {"mic": "我", "sys": "對方"}, "en": {"mic": "Me", "sys": "Them"}}


def _who(line: dict, meeting: Optional[dict]) -> str:
    """The speaker's name in an export. As on the page: only when it is known
    that the others were on the far end of a call."""
    if meeting is None or meetings.in_person(meeting) is not False:
        return ""
    return _WHO[load_look()["lang"]].get(line.get("source") or "", "")


def _format_line(line: dict, who: str = "") -> str:
    """Flatten a transcript line to plain text for save / download. When a
    translation is present, the original and translation go on two lines."""
    head = f"[{line['ts']}]" + (f" {who}:" if who else "")
    if line.get("tag") and line["tag"] != "dropped":  # internal marker, not a label
        head += f" [{line['tag']}]"
    text = line.get("text", "")
    tr = line.get("tr", "")
    if tr:
        return f"{head} {text}\n    ↳ {tr}"
    return f"{head} {text}"


# ─── Update check ─────────────────────────────────────────────────────────────

RELEASES_API = "https://api.github.com/repos/kjohh/meeting-transcriber/releases/latest"
UPDATE_CHECK_INTERVAL = 24 * 3600
_update_info: Optional[dict] = None  # {"version", "url"} once a newer release is seen


def _version_tuple(v: str) -> tuple:
    nums = re.findall(r"\d+", v)
    return tuple(int(n) for n in nums[:3]) if nums else (0,)


def check_for_update():
    """Once a day, ask GitHub for the latest release. Newer than us → tell the
    page (SSE 'update'), which shows a small download link. Failures are
    silent: this is a convenience, not something to bother the user with."""
    global _update_info
    cfg = _read_config()
    now = time.time()
    cached = cfg.get("update_seen")
    if cached and now - cfg.get("update_checked_at", 0) < UPDATE_CHECK_INTERVAL:
        if _version_tuple(cached.get("version", "")) > _version_tuple(APP_VERSION):
            _update_info = cached
            _broadcast("update", _update_info)
        return
    try:
        import urllib.request
        req = urllib.request.Request(RELEASES_API, headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"MeetingTranscriber/{APP_VERSION}",
        })
        with urllib.request.urlopen(req, timeout=8) as r:
            rel = json.loads(r.read().decode("utf-8"))
    except Exception as e:
        log.info("update check skipped: %s", e)
        return
    latest = {"version": (rel.get("tag_name") or "").lstrip("v"), "url": rel.get("html_url") or ""}
    cfg = _read_config()
    cfg["update_checked_at"] = now
    cfg["update_seen"] = latest
    _write_config(cfg)
    if latest["url"] and _version_tuple(latest["version"]) > _version_tuple(APP_VERSION):
        _update_info = latest
        log.info("update available: %s", latest["version"])
        _broadcast("update", _update_info)


def _calendar_event(m: dict) -> tuple[str, Optional[dict]]:
    """(state, event) of the calendar entry this recording belongs to; the
    states are in calendar_events.py. The one kept with the meeting if there is
    one, otherwise looked up. It goes by the time of the recording, so renaming
    the meeting changes nothing.
    Only `clock` is a time we measured. Imported files don't have it, and the
    start of a draft from an old version is a guess."""
    if m["event"]:
        return "found", m["event"]
    if not m["clock"]:
        return "unknown", None
    return _look_up_event(m)


def _look_up_event(m: dict, seconds: float = 0.0) -> tuple[str, Optional[dict]]:
    """*seconds*: take the recording to be at least this long."""
    import calendar_events      # here, so that nothing of it is loaded before it is needed
    at, epoch = m["clock"][-1]
    start = m["clock"][0][1]
    return calendar_events.find(start, max(start + seconds, epoch + max(0.0, (m["duration"] or 0.0) - at)))


# ── Meetings named by the calendar ──
#
# Once the user has turned it on, every recording is looked up when it starts
# (so that the name is there during the meeting) and again when it is over (when
# it is known how long it was). While it is off, nothing touches the calendar.

# A recording that has just started is looked up as if it were this long. With
# its first second alone, the meeting before would win when it starts early.
CALENDAR_AHEAD = 15 * 60.0


def _name_by_calendar(mid: str, ahead: float = 0.0) -> str:
    """Keep the calendar entry of a recording with it and take its title,
    unless the user has typed one. Returns the state of the calendar."""
    try:
        m = _library.snapshot(mid)
        if m["kind"] != "recording" or not m["clock"]:
            return "unknown"
        state, event = _look_up_event(m, ahead)
        if state not in ("found", "none"):
            return state
        with _library.edit(mid) as m:
            if ahead and m["ended"]:
                return state        # over already: the look at its end knows better
            untouched = m["title"] in (meetings.default_title(m), m["event_title"])
            m["event"] = {k: event[k] for k in ("title", "start", "end", "people")} if event else {}
            m["event_title"] = m["event"].get("title", "")
            m["event_guess"] = bool(ahead)
            if untouched:
                m["title"] = m["event_title"] or meetings.default_title(m)
        _broadcast_meeting(m)
        return state
    except meetings.MeetingNotFound:
        return "unknown"            # deleted in the meantime
    except Exception as e:
        log.warning("meeting not named by the calendar: %s", type(e).__name__)
        return "off"


def _name_soon(mid: str, ahead: float = 0.0):
    """In the background: the calendar may take seconds to answer."""
    if load_calendar() == "on":
        threading.Thread(target=_name_by_calendar, args=(mid, ahead), daemon=True, name="calendar-name").start()


def _name_the_rest():
    """The recordings that were never looked up, or only when they had just
    started (the app ended before they did), newest first."""
    def _do():
        for s in _library.list():
            if load_calendar() != "on":
                return
            if s["kind"] != "recording" or _meeting_state(s["id"]) != "ready":
                continue
            try:
                m = _library.get(s["id"])
                known = m["event"] is not None and not m["event_guess"]
            except Exception:
                continue
            if not known and _name_by_calendar(s["id"]) not in ("found", "none", "unknown"):
                return              # not allowed, or not answering

    if load_calendar() == "on":
        threading.Thread(target=_do, daemon=True, name="calendar-name").start()


def _event_lines(event: Optional[dict], en: bool, title: str) -> list[tuple[str, str]]:
    if event is None:
        return []
    start, end = (datetime.fromtimestamp(event[k]) for k in ("start", "end"))
    until = end.strftime("%H:%M" if end.date() == start.date() else "%Y-%m-%d %H:%M")
    rows = [("Calendar entry" if en else "行事曆名稱", event["title"] if event["title"] != title else ""),
            ("Scheduled" if en else "排定時間", f"{start:%Y-%m-%d %H:%M} - {until}"),
            ("Invited" if en else "受邀的人", (", " if en else "、").join(event["people"]))]
    return [r for r in rows if r[1]]


def _title(m: dict, en: bool) -> str:
    """The title for an export. One that nobody chose is in Chinese on disk;
    the page shows it in the language of the interface as well."""
    default = m["kind"] == "recording" and m["title"] == meetings.default_title(m)
    return re.sub(r"^會議 (?=\d{4}-)", "Meeting ", m["title"]) if en and default else m["title"]


def _about(m: dict, en: bool) -> list[tuple[str, str]]:
    minutes = max(1, round((m.get("duration") or 0) / 60))
    vocab = (", " if en else "、").join(_vocab_lines())
    return [("Meeting" if en else "會議", _title(m, en)),
            ("Time" if en else "時間", m["started"].replace("T", " ")[:16]),
            ("Length" if en else "長度", f"{minutes} min" if en else f"{minutes} 分鐘"),
            *_event_lines(_calendar_event(m)[1], en, m["title"]),
            *([("Vocabulary" if en else "詞彙", vocab)] if vocab else [])]


def _instructions(en: bool, speakers: bool, background: bool) -> list[str]:
    """What an AI needs to know to write the notes: a sentence, then points.
    Mentions only what this export has."""
    if en:
        return [t for t in (
            "Below is the transcript of a meeting. Please write a summary of 3 to 5 sentences, "
            "the decisions, and the to-dos with an owner for each.",
            "The transcript comes from speech recognition, so some words were misheard. Go by the context.",
            speakers and '"Me" is what the microphone heard, "Them" is what the computer played. '
                         "Either can be more than one person.",
            background and 'Use "Background" only to correct names and terms. '
                           "It is not something said in this meeting.",
            "List as a decision only what was really settled, not what was still being discussed.",
            "Leave the owner empty when unsure, and mark every other item you are unsure about.",
            "Give the time of the line each item is based on.",
            "Do not add anything that is not in the transcript.") if t]
    return [t for t in (
        "下面是一場會議的逐字稿。請寫出：摘要（3 到 5 句）、決定、待辦（每項附上負責人）。",
        "逐字稿由語音辨識產生，會有聽錯的字，請照上下文判斷。",
        speakers and "「我」是麥克風收到的聲音，「對方」是電腦播放的聲音，兩邊都可能不只一個人。",
        background and "「背景資料」只用來校正人名和用詞，不是這場會議的內容。",
        "真正談定的才列為決定，還在討論的不算。",
        "負責人不確定就留空，其他不確定的項目請標明。",
        "每一項都附上所根據那一句的時間。",
        "不要加入逐字稿裡沒有的內容。") if t]


def export_meeting(m: dict, fmt: str, translation: bool = True, details: bool = False,
                   brief: bool = False) -> str:
    """A meeting as the export menu asks for it. *details*: when it was, how
    long, its calendar entry and the user's vocabulary, for whoever (or
    whatever) reads on. *brief*: instructions for an AI on top. Can take a few
    seconds (the calendar), so not for the main thread."""
    if not translation:
        m = {**m, "lines": [{**l, "tr": ""} for l in m["lines"]]}
    body = format_transcript(m["lines"], fmt, m)
    if not details and not brief:
        return body
    en = load_look()["lang"] == "en"
    colon = ": " if en else "："
    about = _about(m, en) if details else []
    first, *points = _instructions(en, any(_who(l, m) for l in m["lines"]), details) if brief else [""]
    top, background, transcript = (("Instructions", "Background", "Transcript") if en else
                                   ("整理說明", "背景資料", "逐字稿"))
    todo = "".join(f"\n- {p}" for p in points)
    if fmt == "md":     # title and time are in the header already
        head, rest = body.split("\n\n", 1)
        rest = "".join(f"- {k}{colon}{v}\n" for k, v in about[2:]) + rest
        if not brief:
            return f"{head}\n\n{rest}"
        facts, _, lines = rest.partition("\n\n")
        return (f"{head}\n\n## {top}\n\n{first}\n{todo}\n\n## {background}\n\n{facts}"
                f"\n\n## {transcript}\n\n{lines}")
    facts = "\n".join(f"{k}{colon}{v}" for k, v in about)
    if not brief:
        return f"{facts}\n\n{body}"
    return (f"{top}\n{first}{todo}\n\n" + (f"{background}\n{facts}\n\n" if facts else "")
            + f"{transcript}\n{body}")


def format_transcript(lines: list[dict], fmt: str, meeting: Optional[dict] = None) -> str:
    """Whole transcript as plain text ("txt") or Markdown ("md"). Markdown
    gives each segment its own paragraph with a bold timestamp and puts the
    translation (if any) in a quote under it. With *meeting*, its title and
    start time go into the Markdown header."""
    if fmt != "md":
        return "\n".join(_format_line(l, _who(l, meeting)) for l in lines)
    en = load_look()["lang"] == "en"
    rows = [("Exported" if en else "匯出時間", datetime.now().strftime("%Y-%m-%d %H:%M")),
            ("Lines" if en else "段數", sum(1 for l in lines if l.get("tag") != "dropped"))]
    if meeting:
        rows.insert(0, ("Meeting time" if en else "會議時間", meeting["started"].replace("T", " ")[:16]))
    out = [f"# {_title(meeting, en) if meeting else 'Transcript' if en else '會議逐字稿'}", "",
           *(f"- {k}{': ' if en else '：'}{v}" for k, v in rows), ""]
    for l in lines:
        head = f"**{l.get('ts', '')}**"
        tag = l.get("tag", "")
        text = (l.get("text") or "").strip()
        if tag == "dropped":
            out.append(f"*{text}*")
        else:
            if label := tag or _who(l, meeting):
                head += f" · {label}"
            out.append(f"{head}  \n{text}")
            if l.get("tr"):
                out.append(f"> {l['tr'].strip()}")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def load_export_format() -> str:
    return "md" if _read_config().get("export_format") == "md" else "txt"


def save_export_format(fmt: str):
    _save_setting("export_format", "md" if fmt == "md" else "txt")


# ─── Meeting library ──────────────────────────────────────────────────────────
#
# The page of today works on _lines and knows one "draft"; the library keeps
# every session. "unsaved" in a meeting is the old draft mark: on the page and
# not exported yet. Clearing the page or discarding the draft drops the mark,
# never the meeting.

# Unsaved meetings of the previous run, offered for restoring once. Set by
# open_library(), cleared when the user restores or discards.
_pending_draft: list[str] = []


# Seconds between attempts to write what a full disk refused.
SAVE_RETRY = 10.0


def _unsaved_changed(on: bool):
    """The library has a transcript it can't write, or none any more. Called
    under its lock."""
    _notice("not_saved", on)
    if on:
        threading.Thread(target=_retry_saves, args=(_library,), daemon=True, name="save-retry").start()


def _retry_saves(library: meetings.MeetingStore):
    time.sleep(SAVE_RETRY)
    while library.retry():
        time.sleep(SAVE_RETRY)


# Held for as long as this process lives, see claim_data_folder().
_data_lock = None


def claim_data_folder(wait: float = 2.0) -> Optional[bool]:
    """One copy of the app at a time may work on the data folder: a second one
    would take the meeting being recorded for one that crashed, and convert and
    delete its audio while it is written. True: it is ours, until this process
    ends in whatever way (macOS lets go of the lock then). False: another copy
    has it. None: can't tell, not every kind of volume has locks.
    *wait*: a copy that is just quitting may need a moment."""
    global _data_lock
    until = time.monotonic() + wait
    try:
        f = open(os.path.join(_user_data_dir(), ".lock"), "a+")
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= until:
                    f.close()
                    return False
                time.sleep(0.1)
    except OSError as e:
        log.warning("the data folder can't be locked: %s", e)
        return None
    _data_lock = f
    try:
        f.truncate(0)
        f.write(str(os.getpid()))
        f.flush()
    except OSError:
        pass            # a full disk; only bring_up_other_copy() needs it
    return True


def bring_up_other_copy():
    """Show the copy that has the data folder, instead of starting this one."""
    try:
        with open(os.path.join(_user_data_dir(), ".lock")) as f:
            pid = int(f.read())
        import AppKit
        other = AppKit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if other is None:
            return
        other.unhide()          # while recording its window is put away
        other.activateWithOptions_(AppKit.NSApplicationActivateAllWindows
                                   | AppKit.NSApplicationActivateIgnoringOtherApps)
        # macOS may refuse one app that activates another; opening it always works.
        if _is_frozen_bundle() and other.bundleURL() is not None:
            subprocess.run(["open", str(other.bundleURL().path())], timeout=10)
    except Exception as e:
        print(f"NOTE: could not show the running copy: {e}", file=sys.stderr)


def open_library(alone: bool = True):
    """At launch, before the page loads: move the old draft in, close meetings
    a crash left open, and leave the slow part (audio) to a thread. Not without
    the lock on the data folder: what looks left behind may be in use."""
    global _pending_draft
    if not alone:
        return
    try:
        _library.migrate_draft(DRAFT_FILE)
    except Exception:
        log.exception("could not move the old draft into the library")
    try:
        closed = _library.recover(lambda mid: meeting_audio.recovered_seconds(_library, mid))
        if closed:
            log.info("closed %d meeting(s) the last run didn't end", len(closed))
        _pending_draft = [s["id"] for s in reversed(_library.list())
                          if s["line_count"] and _library.get(s["id"])["unsaved"]]
    except Exception:
        log.exception("could not read the meeting library")
    threading.Thread(target=_tidy_audio, daemon=True, name="tidy-audio").start()
    _name_the_rest()


def _tidy_audio():
    try:
        meeting_audio.finish_leftovers(_library)
        if load_audio_retention() == "30d":
            gone = meeting_audio.purge_expired(_library)
            if gone:
                log.info("removed the audio of %d meeting(s) past %d days", len(gone),
                         meeting_audio.RETENTION_DAYS)
    except Exception:
        log.exception("tidying meeting audio failed")


def _mark_unsaved(on: bool):
    """Set the draft mark on every meeting the page shows."""
    with _library.lock:
        for m in _view:
            m["unsaved"] = on
            _library.save(m)


def _unfinished() -> str:
    """What would be lost or cut short if the app ended now, the worst first:
    a key of QUIT_WORDS, or ""."""
    if _library.unsaved():
        return "unsaved"
    if _recording:
        return "recording"
    if any(_library.exists(mid) for mid in list(_finishing)):   # not one thrown away
        return "finishing"
    if _uploading:
        return "uploading"
    return "retranscribing" if _retranscribe["active"] else ""


def _meeting_state(mid: str) -> str:
    """What this process is doing with a meeting right now."""
    session = _session
    if _recording and session is not None and session.meeting["id"] == mid:
        return "paused" if _paused else "recording"
    if mid in _finishing:
        return "finishing"  # /stop is waiting for the last chunks
    if mid in _uploading:
        return "transcribing"
    if _retranscribe["active"] and _retranscribe["meeting"] == mid:
        return "retranscribing"
    return "ready"


def _meeting_summary(m: dict) -> dict:
    """What the API says about a meeting, except its lines."""
    out = _library.summary(m) if "lines" in m else m
    out["state"] = _meeting_state(m["id"])
    out["has_audio"] = meeting_audio.path_of(_library, m) is not None
    return out


def _broadcast_meeting(m: dict):
    """Tell the page that a meeting is new or has changed (not its lines).
    Background work may still hold one that the user has deleted: the page
    would list it again."""
    with _library.lock:
        if _library.exists(m["id"]):
            _broadcast("meeting", _meeting_summary(m))


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _read_config() -> dict:
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"WARN: config read failed: {e}", file=sys.stderr)
        return {}


def _write_config(cfg: dict):
    # Explicit 0o600: must not leak to other users on shared / misconfigured-
    # umask machines. Written aside and renamed, so a crash or a full disk
    # leaves the old settings instead of half a file.
    part = CONFIG_FILE + ".part"
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f)
    os.replace(part, CONFIG_FILE)


_config_lock = threading.Lock()


def _save_setting(name: str, value):
    """Change one setting. The page can send several changes at once (they are
    served by different threads), so read-change-write is one step."""
    with _config_lock:
        cfg = _read_config()
        cfg[name] = value
        _write_config(cfg)


KEYCHAIN_SERVICE = "Meeting Transcriber"
KEYCHAIN_ACCOUNT = "groq_api_key"


def _keychain_query() -> dict:
    import Security as Sec
    return {
        Sec.kSecClass: Sec.kSecClassGenericPassword,
        Sec.kSecAttrService: KEYCHAIN_SERVICE,
        Sec.kSecAttrAccount: KEYCHAIN_ACCOUNT,
    }


def keychain_get() -> str:
    try:
        import Security as Sec
        q = _keychain_query()
        q[Sec.kSecReturnData] = True
        q[Sec.kSecMatchLimit] = Sec.kSecMatchLimitOne
        status, data = Sec.SecItemCopyMatching(q, None)
        if status == 0 and data is not None:
            return bytes(data).decode("utf-8")
    except Exception as e:
        log.warning("keychain read failed: %s", e)
    return ""


def keychain_set(value: str) -> bool:
    try:
        import Security as Sec
        from Foundation import NSData
        Sec.SecItemDelete(_keychain_query(), )
        if not value:
            return True
        item = _keychain_query()
        raw = value.encode("utf-8")
        item[Sec.kSecValueData] = NSData.dataWithBytes_length_(raw, len(raw))
        item[Sec.kSecAttrLabel] = "Meeting Transcriber：Groq 金鑰"
        status, _ = Sec.SecItemAdd(item, None)
        if status != 0:
            log.warning("keychain write failed: OSStatus %s", status)
        return status == 0
    except Exception as e:
        log.warning("keychain write failed: %s", e)
        return False


_api_key_cache: Optional[str] = None
# Set once the key has been read at launch. The Keychain read can block on a
# macOS "allow access" prompt (e.g. after an unsigned dev rebuild), so it runs
# in the background and the page is told the result via SSE 'has_key'
# instead of the page's first load waiting on it.
_key_loaded = threading.Event()


def preload_api_key():
    try:
        has = bool(load_api_key())
    finally:
        _key_loaded.set()
    _broadcast("has_key", has)


def has_api_key_nonblocking() -> bool:
    if os.environ.get("GROQ_API_KEY"):
        return True
    return _key_loaded.is_set() and bool(_api_key_cache)


def load_api_key() -> str:
    """Groq key: env var (dev) > macOS Keychain. Cached in memory so the
    Keychain isn't hit on every chunk. A key left in the JSON config by older
    versions is moved into the Keychain and removed from the file."""
    global _api_key_cache
    if k := os.environ.get("GROQ_API_KEY", ""):
        return k
    if _api_key_cache is not None:
        return _api_key_cache
    cfg = _read_config()
    legacy = cfg.get("groq_api_key", "")
    if legacy:
        if keychain_set(legacy):
            cfg.pop("groq_api_key", None)
            _write_config(cfg)
            log.info("moved Groq key from config file to Keychain")
        _api_key_cache = legacy
        return legacy
    _api_key_cache = keychain_get()
    return _api_key_cache


def save_api_key(key: str):
    global _api_key_cache
    if not keychain_set(key):
        raise RuntimeError("無法把金鑰存進鑰匙圈")
    _api_key_cache = key
    _key_loaded.set()


def load_backend() -> str:
    return _read_config().get("backend", "local")


def save_backend(backend: str):
    _save_setting("backend", backend)


def load_translate() -> bool:
    return bool(_read_config().get("translate", False))


def save_translate(value: bool):
    _save_setting("translate", bool(value))


# How long a meeting's audio is kept. "off" writes none in the first place.
AUDIO_RETENTION = ("keep", "30d", "off")


def load_audio_retention() -> str:
    v = _read_config().get("audio_retention", "keep")
    return v if v in AUDIO_RETENTION else "keep"


def save_audio_retention(value: str):
    _save_setting("audio_retention", value)


def load_calendar() -> str:
    """Whether recordings take their name from the calendar: "on", "off", or
    "" when the user hasn't decided yet."""
    v = _read_config().get("calendar")
    return v if v in ("on", "off") else ""


def save_calendar(value: str):
    _save_setting("calendar", value)
    _broadcast("calendar", value)


# How the app looks. The palettes themselves live in static/aurora.js.
PALETTES = ("mist", "peach", "sea", "lilac", "pearl", "mono")
UI_LANGS = ("zh", "en")


def load_language() -> str:
    """What the last meeting was set to, so that the next one starts the same."""
    v = _read_config().get("language")
    return v if v in ("auto", "zh", "en") else "zh"


def load_look() -> dict:
    cfg = _read_config()
    palette, lang = cfg.get("palette"), cfg.get("ui_lang")
    return {"palette": palette if palette in PALETTES else PALETTES[0],
            "lang": lang if lang in UI_LANGS else UI_LANGS[0]}


# What a meeting shows while it records, as it was last used:
#   mode      "notch" around the notch, "time" the clock alone, "caption" the
#             latest sentence. A screen without a notch turns "notch" into "time".
#   captions  the notch shows captions; rows: how many lines of them, 1 to 5
#   talk      the caption strip is opened out into the conversation
STRIP_MODES = ("notch", "time", "caption")
STRIP_ROWS = 5


def _strip_ok(name: str, value) -> bool:
    if name == "mode":
        return value in STRIP_MODES
    if name == "rows":
        return type(value) is int and 1 <= value <= STRIP_ROWS
    return name in ("captions", "talk") and isinstance(value, bool)


def load_strip() -> dict:
    saved = _read_config().get("strip")
    look = {"mode": "notch", "rows": 1, "captions": False, "talk": False}
    if isinstance(saved, dict):
        look.update({k: v for k, v in saved.items() if _strip_ok(k, v)})
    return look


def load_cloud_model() -> str:
    """Groq model for the LIVE cloud path. Default = turbo (its speed helps the
    serial chunk display); a user on hard bilingual meetings can opt into the
    higher-accuracy non-turbo large-v3 in Settings. Upload/batch always uses
    large-v3 (no latency cost) regardless of this setting."""
    m = _read_config().get("cloud_model", CLOUD_MODEL_LIVE)
    return m if m in (CLOUD_MODEL_LIVE, CLOUD_MODEL_BATCH) else CLOUD_MODEL_LIVE


def save_cloud_model(model: str):
    _save_setting("cloud_model", model if model in (CLOUD_MODEL_LIVE, CLOUD_MODEL_BATCH) else CLOUD_MODEL_LIVE)


# Local model used when language is forced "zh". Breeze is Traditional-Chinese
# fine-tuned (best for pure Chinese); large-v3-turbo is general multilingual and
# tends to handle dense zh/en code-switching + English proper nouns better.
# Default Breeze (unchanged); exposed so the user can A/B for their meetings.
_ZH_MODELS = ("breeze-q8", "large-v3-turbo-q8_0")


def load_zh_model() -> str:
    m = _read_config().get("zh_model", "breeze-q8")
    return m if m in _ZH_MODELS else "breeze-q8"


def save_zh_model(model: str):
    _save_setting("zh_model", model if model in _ZH_MODELS else "breeze-q8")


def load_onboarding_completed() -> bool:
    return bool(_read_config().get("onboarding_completed", False))


def is_translocated() -> bool:
    """True if running from macOS App Translocation path.

    macOS sandboxes downloaded apps still in their original Downloads
    location by running them from a random read-only path under
    /private/var/folders/.../AppTranslocation/. The path can change on
    every launch, so TCC treats it as a different app each time and
    grants never stick — manifests as an endless re-authorisation loop.

    Fix is for the user: drag the .app into /Applications, which strips
    the quarantine bit and escapes translocation."""
    try:
        path = os.path.realpath(sys.executable)
        return ("AppTranslocation" in path) or (".translocation/" in path.lower())
    except Exception:
        return False


APP_VERSION = "0.2.1"  # Single source of truth; setup.py reads it for the bundle.


def save_onboarding_completed(value: bool):
    _save_setting("onboarding_completed", bool(value))


# ─── Local whisper backend ────────────────────────────────────────────────────

def pick_local_model(language: str) -> str:
    """The model the user's language *wants* (it may not be downloaded yet).

    - Force-Chinese → user-selectable (default Breeze ASR 25, 繁中 fine-tuned;
      can switch to large-v3-turbo for heavy zh/en code-switching)
    - Auto / English → large-v3-turbo-q8_0
    """
    if language == "zh":
        return load_zh_model()
    return "large-v3-turbo-q8_0"


def resolve_local_model(language: str) -> tuple[str, Optional[str]]:
    """(alias, path) actually used for *language*: the wanted model when it is
    on disk, else the bundled small model. Resolved per /start, so a model that
    finishes downloading mid-meeting takes over from the next session, never
    in the middle of one."""
    wanted = pick_local_model(language)
    path = model_local_path(wanted)
    if path:
        return wanted, path
    return BUNDLED_MODEL, bundled_model_path()


def _model_dir(alias: str) -> str:
    from pywhispercpp.constants import MODELS_DIR
    spec = MODEL_REGISTRY[alias]
    if alias.startswith("breeze"):
        return os.path.join(MODELS_DIR, "breeze")
    owner, repo_name = spec["repo"].split("/")
    return os.path.join(MODELS_DIR, "hf", f"{owner}__{repo_name}")


def model_local_path(alias: str) -> Optional[str]:
    """Cached on-disk path for *alias*, or None if missing or incomplete.
    A size check (cheap) guards against a half-written file; the full SHA256
    check runs once, right after download."""
    from pywhispercpp.constants import MODELS_DIR

    if alias not in MODEL_REGISTRY:
        return None
    spec = MODEL_REGISTRY[alias]
    candidates = [os.path.join(_model_dir(alias), spec["file"])]
    if alias.startswith("large-v3-turbo"):
        # lazy-take-notes stores it under 'whisper-cpp/'.
        candidates.append(os.path.join(MODELS_DIR, "whisper-cpp", spec["file"]))
    for p in candidates:
        try:
            if os.path.getsize(p) == spec["size"]:
                return p
        except OSError:
            continue
    return None


def _sha256(path: str) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


DOWNLOAD_ATTEMPTS = 4
DOWNLOAD_BLOCK = 1024 * 1024


def _model_url(spec: dict) -> str:
    return f"https://huggingface.co/{spec['repo']}/resolve/{spec['revision']}/{spec['file']}"


def _fetch_resumable(url: str, part_path: str, expected_size: int, on_progress=None):
    """Stream *url* into *part_path*, continuing from whatever is already on
    disk (HTTP Range). Progress is reported from the byte count on disk, so a
    resumed download starts at its real percentage, not at 0."""
    import urllib.error
    import urllib.request

    have = os.path.getsize(part_path) if os.path.exists(part_path) else 0
    if have > expected_size:          # stale / foreign file: start over
        os.unlink(part_path)
        have = 0
    if have == expected_size:
        return

    req = urllib.request.Request(url, headers={
        "User-Agent": f"MeetingTranscriber/{APP_VERSION}",
        "Range": f"bytes={have}-",
    })
    try:
        resp = urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as e:
        if e.code == 416:             # nothing left to send
            return
        raise
    with resp:
        if have and resp.status != 206:   # server ignored the range: rewrite
            have = 0
        mode = "ab" if have else "wb"
        last_pct = -1
        with open(part_path, mode) as out:
            while True:
                block = resp.read(DOWNLOAD_BLOCK)
                if not block:
                    break
                out.write(block)
                have += len(block)
                pct = min(100, have * 100 // expected_size)
                if on_progress and pct != last_pct:
                    last_pct = pct
                    on_progress(pct)
    if have != expected_size:
        raise RuntimeError(f"連線中斷（收到 {have} / {expected_size} bytes），將從中斷處繼續")


def download_model(alias: str, on_progress=None) -> str:
    """Download *alias* into MODELS_DIR and verify it. Returns the local path.

    Written to "<file>.part" and only renamed into place after the SHA256
    matches, so model_local_path never sees a half-written file. Interrupted
    downloads (network drop, app quit) continue from the .part file; a
    checksum mismatch deletes it so the next attempt starts clean."""
    if alias not in MODEL_REGISTRY:
        raise ValueError(f"Unknown model alias: {alias}")
    spec = MODEL_REGISTRY[alias]
    cache_dir = _model_dir(alias)
    os.makedirs(cache_dir, exist_ok=True)
    dest = os.path.join(cache_dir, spec["file"])
    part = dest + ".part"

    last_err: Optional[Exception] = None
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            _fetch_resumable(_model_url(spec), part, spec["size"], on_progress)
            if _sha256(part) != spec["sha256"]:
                os.unlink(part)
                raise RuntimeError("檔案檢查碼不符，已刪除，將重新下載")
            os.replace(part, dest)
            log.info("model %s downloaded and verified (attempt %d)", alias, attempt)
            return dest
        except Exception as e:
            last_err = e
            log.warning("model %s download attempt %d failed: %s", alias, attempt, e)
            if attempt < DOWNLOAD_ATTEMPTS:
                time.sleep(min(2 ** attempt, 20))
    raise RuntimeError(f"下載失敗（已重試 {DOWNLOAD_ATTEMPTS} 次）：{last_err}")


# ─── Local whisper worker process ────────────────────────────────────────────
#
# Inference runs in a single-process pool (spawn), not in the GUI process:
# whisper.cpp holds the GIL for the whole decode, and macOS keeps a
# user-interactive GUI process's threads on performance cores, so in-process
# inference froze the UI and ran the Mac hot. The pool's initializer loads
# the model once per process; each chunk is one submitted task.

_pool_model = None       # set inside the worker process only
_pool_load_error = ""


def _exit_with_parent() -> None:
    """Worker-process side: exit as soon as the app process is gone.

    A pool worker blocks on its task queue and does NOT notice its parent
    dying, so after ⌘Q, a crash or a force-quit it (and multiprocessing's
    resource tracker, which lives as long as it does) stayed behind as an
    orphan, one more pair per app session. Watching the parent pid covers
    every way the app can end, including ones where no cleanup code runs."""
    parent = os.getppid()

    def _watch():
        while True:
            time.sleep(2)
            if os.getppid() != parent:
                os._exit(0)

    threading.Thread(target=_watch, daemon=True, name="parent-watch").start()


def _pool_init(model_path: str) -> None:
    """Worker-process initializer: send whisper.cpp's C-level output to
    whisper.log (kept for diagnosis, truncated past LOG_MAX_BYTES) and load
    the model. A load failure is recorded rather than raised, so the parent
    gets the reason from _pool_ready() instead of an opaque broken pool."""
    global _pool_model, _pool_load_error
    _exit_with_parent()
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        if os.path.exists(WHISPER_LOG_FILE) and os.path.getsize(WHISPER_LOG_FILE) > LOG_MAX_BYTES:
            os.truncate(WHISPER_LOG_FILE, 0)
        fd = os.open(WHISPER_LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    except OSError:
        fd = os.open(os.devnull, os.O_WRONLY)
    for target in (1, 2):
        os.dup2(fd, target)
    os.close(fd)
    try:
        # whisper.cpp model files start with the ggml magic; pywhispercpp
        # happily "loads" anything else and only fails (or crashes) later.
        with open(model_path, "rb") as f:
            if f.read(4) != b"lmgg":
                raise RuntimeError("not a whisper model file")
        from pywhispercpp.model import Model
        # params_sampling_strategy=1 = beam search (greedy=0 is lower accuracy);
        # the per-call beam_search dict sets the beam size.
        _pool_model = Model(model_path, params_sampling_strategy=1,
                            print_progress=False, print_realtime=False)
    except Exception as e:
        _pool_load_error = f"model load failed: {e}"


def _pool_ready() -> str:
    """Round-trip used right after start: '' when the model loaded."""
    return _pool_load_error or ("" if _pool_model is not None else "model not loaded")


def _pool_transcribe(audio: np.ndarray, language: str, prompt: str) -> list[tuple[float, float, str]]:
    """[(start seconds, end seconds, text)]"""
    # Always pass both: pywhispercpp keeps every parameter for later calls, and
    # whisper.cpp's default language is "en". Leaving them out made "auto" mean
    # English (or the previous session's language) and reused an old prompt.
    kw: dict = {"language": language or "auto", "initial_prompt": prompt or ""}
    try:
        # NOTE: whisper.cpp's beam_search param needs BOTH keys; beam_size
        # alone raises KeyError 'patience' and silently drops to greedy.
        segments = _pool_model.transcribe(
            audio, beam_search={"beam_size": LOCAL_BEAM_SIZE, "patience": -1.0},
            suppress_nst=True, **kw)  # suppress non-speech tokens ([Music], 字幕…)
    except Exception:
        # A pywhispercpp build that rejects the extra params: plain decode.
        segments = _pool_model.transcribe(audio, **kw)
    # whisper.cpp counts in hundredths of a second.
    return [(seg.t0 / 100, seg.t1 / 100, t) for seg in segments if (t := seg.text.strip())]


@dataclass
class Transcript:
    """What a backend made of one piece of audio. *text* is the authority;
    *segments* are the same text with times (seconds into that piece), joined
    by *joiner*."""
    text: str
    segments: list[speakers.Segment]
    joiner: str = " "


def _whole(text: str, seconds: float) -> Transcript:
    return Transcript(text, [speakers.Segment(0.0, seconds, text)])


# ─── Speech detection ────────────────────────────────────────────────────────
#
# Silero VAD, run by the whisper.cpp library that pywhispercpp already ships
# (its Python binding for these functions can't return the context, so they
# are called through ctypes). About 1 ms per second of audio on one CPU
# thread, and ctypes releases the GIL, so it runs in this process.

VAD_MODEL_FILE = os.path.join(_resource_dir(), "assets", "ggml-silero-v6.2.0.bin")
VAD_FRAME = 512  # samples per probability (32 ms)


class _VadContextParams(ctypes.Structure):
    """struct whisper_vad_context_params in whisper.h, passed by value. Nothing
    checks that it matches the library, so compare it on every pywhispercpp
    upgrade (requirements.txt pins the version for this reason)."""
    _fields_ = [("n_threads", ctypes.c_int), ("use_gpu", ctypes.c_bool),
                ("gpu_device", ctypes.c_int)]


# Module-level because whisper.cpp keeps the pointer for the life of the
# process: owned by a SpeechDetector that failed to load, it would be freed and
# the next whisper call would crash.
_SILENT_LOG = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p)(lambda *_: None)


class SpeechDetector:
    def __init__(self, model_path: str) -> None:
        import _pywhispercpp
        if not os.path.exists(model_path):
            raise FileNotFoundError(model_path)
        floats = ctypes.POINTER(ctypes.c_float)
        # Resolves the symbols in the libwhisper this extension is linked to,
        # wherever the wheel or the .app bundle put it.
        lib = ctypes.CDLL(_pywhispercpp.__file__)
        for name, res, args in (
            ("whisper_vad_init_from_file_with_params", ctypes.c_void_p, [ctypes.c_char_p, _VadContextParams]),
            ("whisper_vad_detect_speech", ctypes.c_bool, [ctypes.c_void_p, floats, ctypes.c_int]),
            ("whisper_vad_n_probs", ctypes.c_int, [ctypes.c_void_p]),
            ("whisper_vad_probs", floats, [ctypes.c_void_p]),
        ):
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = res, args
        # whisper.cpp logs two lines per call; the worker process that writes
        # whisper.log has its own copy of the library and is not affected.
        lib.whisper_log_set(_SILENT_LOG, None)
        self._lib, self._floats, self._lock = lib, floats, threading.Lock()
        self._ctx = lib.whisper_vad_init_from_file_with_params(
            os.fsencode(model_path), _VadContextParams(1, False, 0))
        if not self._ctx:
            raise RuntimeError("could not load the speech detection model")

    def probs(self, audio: np.ndarray) -> np.ndarray:
        """Speech probability of each VAD_FRAME of *audio*."""
        a = np.ascontiguousarray(audio, dtype=np.float32)
        with self._lock:
            if not self._lib.whisper_vad_detect_speech(self._ctx, a.ctypes.data_as(self._floats), len(a)):
                raise RuntimeError("speech detection failed")
            n = self._lib.whisper_vad_n_probs(self._ctx)
            return np.ctypeslib.as_array(self._lib.whisper_vad_probs(self._ctx), (n,)).copy()


_speech_detector: Optional[SpeechDetector] = None
_speech_detector_failed = False
_speech_detector_lock = threading.Lock()


def _get_speech_detector() -> Optional[SpeechDetector]:
    global _speech_detector, _speech_detector_failed
    with _speech_detector_lock:
        if _speech_detector is None and not _speech_detector_failed:
            try:
                _speech_detector = SpeechDetector(VAD_MODEL_FILE)
            except Exception:
                _speech_detector_failed = True
                log.exception("speech detector unavailable, falling back to a loudness check")
        return _speech_detector


def _speech_frames(audio: np.ndarray) -> np.ndarray:
    """One bool per VAD_FRAME of *audio*: does it contain speech?"""
    if len(audio) < VAD_FRAME:
        return np.zeros(0, bool)
    rms = float(np.sqrt(np.mean(audio ** 2)))
    if rms <= 0:
        return np.zeros(len(audio) // VAD_FRAME, bool)
    detector = _get_speech_detector()
    if detector is not None:
        try:
            return detector.probs(audio * min(VAD_TARGET_RMS / rms, VAD_GAIN_MAX)) > VAD_THRESHOLD
        except Exception:
            log.exception("speech detection failed, using the loudness check for this audio")
    n = len(audio) // VAD_FRAME
    return np.sqrt(np.mean(audio[: n * VAD_FRAME].reshape(n, VAD_FRAME) ** 2, axis=1)) > SILENCE_THRESHOLD


def _speech_seconds(frames: np.ndarray) -> float:
    return float(np.count_nonzero(frames)) * VAD_FRAME / SAMPLE_RATE


class LocalWhisperWorker:
    """One whisper model in one worker process.

    App-scoped: the first /start (or upload) for a model pays the load, later
    sessions reuse the live process; a different model path means a new
    worker. Calls are serialised; a call that exceeds its timeout, or a worker
    process that died, marks this worker dead so the caller respawns it."""

    _LOAD_TIMEOUT = 120.0
    _TRANSCRIBE_TIMEOUT = 180.0

    def __init__(self, model_path: str) -> None:
        self.model_path = model_path  # public: caller compares for reuse
        self._pool = None
        self._lock = threading.Lock()

    def start(self) -> None:
        from concurrent.futures import ProcessPoolExecutor
        self._pool = ProcessPoolExecutor(
            max_workers=1, mp_context=mp.get_context("spawn"),
            initializer=_pool_init, initargs=(self.model_path,))
        err = self._run(_pool_ready, timeout=self._LOAD_TIMEOUT)
        if err:
            self.close()
            raise RuntimeError(f"whisper worker: {err}")

    def is_alive(self) -> bool:
        return self._pool is not None and not getattr(self._pool, "_broken", False)

    def transcribe(self, audio: np.ndarray, language: str, prompt: str) -> Transcript:
        with self._lock:
            timed = self._run(_pool_transcribe, audio.astype(np.float32), language, prompt,
                              timeout=self._TRANSCRIBE_TIMEOUT)
        segs = [speakers.Segment(a, max(a, b), t) for a, b, t in timed]
        return Transcript(" ".join(seg.text for seg in segs), segs)

    def _run(self, fn, *args, timeout: float):
        from concurrent.futures import TimeoutError as FutureTimeout
        from concurrent.futures.process import BrokenProcessPool
        if self._pool is None:
            raise RuntimeError("Worker not started")
        try:
            return self._pool.submit(fn, *args).result(timeout=timeout)
        except FutureTimeout:
            self._kill()
            raise RuntimeError("本機轉錄逾時")
        except BrokenProcessPool:
            self._kill()
            raise RuntimeError("本機轉錄程序意外結束")

    def _processes(self) -> list:
        return list((getattr(self._pool, "_processes", None) or {}).values())

    def _kill(self) -> None:
        procs = self._processes()
        pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        for p in procs:
            if p.is_alive():
                p.terminate()

    def close(self) -> None:
        """Let the worker finish its current task (up to 5 s), then stop it."""
        procs = self._processes()
        pool, self._pool = self._pool, None
        if pool is None:
            return
        pool.shutdown(wait=False, cancel_futures=True)
        deadline = time.monotonic() + 5
        for p in procs:
            p.join(max(0.0, deadline - time.monotonic()))
            if p.is_alive():
                p.terminate()
                p.join(1)


def save_vocab(text: str):
    """Persist user vocabulary. Empty text deletes the file."""
    if not text.strip():
        try:
            os.unlink(VOCAB_FILE)
        except FileNotFoundError:
            pass
        return
    with open(VOCAB_FILE, "w", encoding="utf-8") as f:
        f.write(text)


def read_vocab_raw() -> str:
    """Return the raw vocab file contents (for the editor UI)."""
    try:
        with open(VOCAB_FILE, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def cleanup_orphan_tempfiles():
    """Remove temp files (chunk WAVs, uploaded / decoded files) left in
    TMPDIR by previous crashed runs. All of them are named mt_*."""
    tmp_dir = tempfile.gettempdir()
    for name in os.listdir(tmp_dir):
        if name.startswith("mt_"):
            try:
                os.unlink(os.path.join(tmp_dir, name))
            except OSError:
                pass


def _terminate_process(proc: subprocess.Popen, name: str, soft_timeout: float = 2.0):
    """Send SIGTERM, wait briefly, escalate to SIGKILL if still alive.

    `Popen.terminate()` is non-blocking and macOS lets a child trap or stall
    on SIGTERM — without a kill fallback the child becomes an orphan, which
    is exactly how the Swift coreaudio_tap binary kept holding a
    ScreenCaptureKit audio tap after the app appeared to stop recording."""
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=soft_timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    print(f"WARN: {name} ignored SIGTERM after {soft_timeout}s — sending SIGKILL", file=sys.stderr)
    try:
        proc.kill()
        proc.wait(timeout=1.0)
    except Exception:
        pass


# Keeps the Mac awake while recording. macOS idle display-sleep stops the
# ScreenCaptureKit stream and throttles the app, so a meeting left unattended
# stalls (UI still says recording, but capture/transcription has died). We hold
# a `caffeinate` assertion for the duration of a recording session instead.
_caffeinate_proc: Optional[subprocess.Popen] = None


def _start_caffeinate():
    """Prevent display + system idle sleep while recording."""
    global _caffeinate_proc
    if _caffeinate_proc is not None and _caffeinate_proc.poll() is None:
        return
    try:
        # -d: no display sleep, -i: no system idle sleep, -s: no system sleep
        # (AC only), -w <pid>: auto-exit if we crash without cleaning up.
        _caffeinate_proc = subprocess.Popen(
            ["caffeinate", "-d", "-i", "-s", "-w", str(os.getpid())],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception as e:
        print(f"NOTE: caffeinate failed to start: {e}", file=sys.stderr)
        _caffeinate_proc = None


def _stop_caffeinate():
    """Release the keep-awake assertion."""
    global _caffeinate_proc
    if _caffeinate_proc is not None:
        _terminate_process(_caffeinate_proc, "caffeinate", soft_timeout=1.0)
        _caffeinate_proc = None


def reap_orphan_audio_taps():
    """Kill any leftover coreaudio_tap processes from prior crashed runs.

    macOS does NOT auto-clean the Swift audio-capture binary when the
    parent Python app crashes or gets force-quit before /stop runs. Every
    leftover process keeps ScreenCaptureKit + a CoreAudio tap alive and
    contributes to sustained CPU + heat. Run this at app startup.

    Matches by absolute path so we only kill our own binary, never a
    similarly-named user process."""
    try:
        result = subprocess.run(
            ["pgrep", "-f", BINARY],
            capture_output=True, text=True, timeout=5,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return
    if result.returncode != 0:
        return  # pgrep returns 1 when no matches
    my_pid = os.getpid()
    killed = 0
    for line in result.stdout.strip().splitlines():
        try:
            pid = int(line.strip())
        except ValueError:
            continue
        if pid == my_pid:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.2)
            try:
                os.kill(pid, 0)  # still alive?
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            killed += 1
        except (ProcessLookupError, PermissionError):
            pass
    if killed:
        print(f"INFO: reaped {killed} orphan coreaudio_tap process(es)", file=sys.stderr)


def _vocab_lines() -> list[str]:
    try:
        with open(VOCAB_FILE, encoding="utf-8") as f:
            return [ln.strip() for ln in f
                    if ln.strip() and not ln.strip().startswith("#")]
    except FileNotFoundError:
        return []


def load_vocab() -> str:
    """Read user vocabulary from .vocab.local. Returns a comma-joined hint string
    appended to Whisper's prompt, improving recognition of proper nouns that
    aren't in the model's training distribution (brand names, internal jargon,
    people).

    Lines of the form ``wrong=>right`` are correction pairs, NOT prompt hints —
    they're applied as a post-hoc find/replace on transcript output instead of
    eating the limited prompt window (see apply_vocab_corrections). Only the
    plain terms go into the prompt."""
    words = [ln for ln in _vocab_lines() if "=>" not in ln]
    if not words:
        return ""
    return "專有名詞:" + "、".join(words) + "。"


def load_vocab_corrections() -> list[tuple[str, str]]:
    """Parse ``wrong=>right`` lines from .vocab.local into (wrong, right) pairs.
    Deterministic post-transcription correction — fixes a recurring mishear for
    BOTH backends without priming Whisper into a repetition loop."""
    pairs = []
    for ln in _vocab_lines():
        if "=>" in ln:
            wrong, _, right = ln.partition("=>")
            wrong, right = wrong.strip(), right.strip()
            if wrong:
                pairs.append((wrong, right))
    return pairs


def apply_vocab_corrections(text: str) -> str:
    """Apply user-defined wrong=>right replacements to *text* (case-insensitive
    for Latin runs; exact for CJK). Intentionally simple literal replace — no
    fuzzy auto-matching, which would risk silently over-correcting real speech
    when there's no eval harness to catch regressions."""
    if not text:
        return text
    for wrong, right in load_vocab_corrections():
        if re.search(r'[A-Za-z]', wrong):
            # Whole words: "side=>site" must leave "inside" alone.
            start = r"(?<![A-Za-z])" if re.match(r"[A-Za-z]", wrong) else ""
            end = r"(?![A-Za-z])" if re.search(r"[A-Za-z]$", wrong) else ""
            text = re.sub(start + re.escape(wrong) + end, lambda _: right, text, flags=re.IGNORECASE)
        else:
            text = text.replace(wrong, right)
    return text


# ─── Recording session ────────────────────────────────────────────────────────

class RecordingTrack:
    """Where _sys_buf / _mic_buf sit on the recording's timeline, and the file
    their audio goes to.

    The timeline is the audio file's: 0 is the first sample that entered the
    buffers (so after the mic gate opened), and it stands still while paused.
    `origin` is the position of the front of BOTH buffers: whatever leaves
    them, leaves both by the same amount. Used only by the chunk worker, the
    one thread that removes from the buffers; the disk is written there, never
    in an audio callback or under _buf_lock."""

    def __init__(self, meeting: Optional[dict] = None, path: Optional[str] = None) -> None:
        self._meeting = meeting
        self.origin = 0                 # samples
        self._written = [0, 0]          # samples of each channel on disk
        self._anchor_due = True         # clock time of `origin` not noted since (re)start
        self.closed = threading.Event()
        self._writer: Optional[meeting_audio.StereoWriter] = None
        if path:
            try:
                self._writer = meeting_audio.StereoWriter(path)
            except OSError as e:
                self._failed(e)

    @property
    def on_disk(self) -> bool:
        return self._writer is not None

    @property
    def seconds(self) -> float:
        return max(self.origin, *self._written) / SAMPLE_RATE

    def keep(self, sys_blocks: list[np.ndarray], mic_blocks: list[np.ndarray], now: float) -> None:
        """Write what these buffer snapshots (taken at epoch *now*) hold that
        isn't on disk yet."""
        lens = sum(map(len, mic_blocks)), sum(map(len, sys_blocks))
        if self._anchor_due and any(lens):
            self._anchor_due = False
            self._anchor(now - max(lens) / SAMPLE_RATE)
        for ch, blocks, n in ((meeting_audio.MIC, mic_blocks, lens[0]),
                              (meeting_audio.SYS, sys_blocks, lens[1])):
            have = self._written[ch] - self.origin
            if n <= have:
                continue
            fresh, at = [], 0
            for b in blocks:
                if at + len(b) > have:
                    fresh.append(b[max(0, have - at):])
                at += len(b)
            if self._writer is not None:
                try:
                    self._writer.write(ch, self._written[ch], np.concatenate(fresh))
                except (OSError, ValueError) as e:
                    self._failed(e)
            self._written[ch] = self.origin + n

    def advance(self, samples: int) -> None:
        """Both buffers lost *samples* at the front."""
        self.origin += samples
        self._written = [max(w, self.origin) for w in self._written]

    def paused(self) -> None:
        self._anchor_due = True

    def close(self) -> None:
        try:
            if self._writer is not None:
                self._writer.close()
        except OSError as e:
            log.warning("closing the recording failed: %s", e)
        finally:
            self.closed.set()

    def _anchor(self, epoch: float) -> None:
        if self._meeting is not None:
            with _library.lock:
                self._meeting["clock"].append([round(self.origin / SAMPLE_RATE, 2), round(epoch, 2)])
                _library.save(self._meeting)
            if len(self._meeting["clock"]) == 1:    # before this there is no time to look up
                _name_soon(self._meeting["id"], CALENDAR_AHEAD)

    def _failed(self, e: Exception) -> None:
        """Out of disk space or the like: the transcript goes on without it."""
        log.error("recording to disk stopped: %s", e)
        self._writer = None  # what is on disk so far is kept
        _notice("audio_lost", True)     # until the next recording or upload


@dataclass
class Session:
    """The recording in progress (or the last one)."""
    meeting: dict
    track: RecordingTrack
    labeler: speakers.SourceLabeler
    # Set when the recording ends. Its own, so that a thread of this recording
    # that is late to notice can't go on in the next one.
    stop: threading.Event = field(default_factory=threading.Event)
    # Chunks not transcribed yet. The next recording may start before the last
    # one is through; each waits for its own.
    pending: int = 0
    drained: threading.Condition = field(default_factory=threading.Condition)

    def expect(self, n: int):
        with self.drained:
            self.pending += n
            self.drained.notify_all()

    def wait_drained(self):
        with self.drained:
            self.drained.wait_for(lambda: self.pending <= 0)


@dataclass
class ChunkInfo:
    """What a queued chunk knows besides its mixed audio."""
    session: Session
    offset: float           # seconds on the meeting's timeline of its first sample
    mic: np.ndarray
    sys: np.ndarray
    # As they were when it was spoken; the user may have changed them since.
    # "": as they are now.
    language: str = ""
    backend: str = ""


_session: Optional[Session] = None
_finishing: set[str] = set()     # stopped meetings whose last chunks are being transcribed
_uploading: set[str] = set()     # meetings whose uploaded file is being transcribed


def _begin_session(language: str, backend: str) -> Session:
    """Create the meeting for a recording that is about to run."""
    m = _library.create(
        kind="recording", language=language, backend=backend, sys_speech=0.0, unsaved=True,
        model=resolve_local_model(language)[0] if backend == "local" else load_cloud_model())
    keep = load_audio_retention() != "off"
    _notice("audio_lost", False)
    track = RecordingTrack(m, os.path.join(_library.dir(m["id"]), meeting_audio.WAV) if keep else None)
    with _library.lock:
        if track.on_disk:
            m["audio"] = {"file": meeting_audio.WAV, "channels": 2, "state": "recording"}
            _library.save(m)
        _view.append(m)
    return Session(m, track, speakers.SourceLabeler(_speech_frames))


def _end_session(session: Session):
    """The recording is over: note its length, hand the audio to conversion."""
    m, track = session.meeting, session.track
    track.closed.wait(5)
    with _library.lock:
        if not _library.exists(m["id"]):
            return      # the user didn't want it
        if not m["lines"] and track.seconds < 1.0:
            # Started and stopped by mistake: nothing was recorded.
            meeting_audio.discard(_library, m["id"])
            _view[:] = [v for v in _view if v is not m]
            _broadcast("meeting_deleted", {"id": m["id"]})
            return
        m["ended"] = meetings.now_iso()
        m["duration"] = round(max(m["duration"], track.seconds), 2)
        if (m["audio"] or {}).get("file"):
            m["audio"]["state"] = "converting"
        _library.save(m)
    _broadcast_meeting(m)
    _name_soon(m["id"])
    _convert_audio(m)


def _convert_audio(m: dict):
    if not (m["audio"] or {}).get("file"):
        return

    def _do():
        meeting_audio.convert(_library, m["id"])
        _broadcast_meeting(m)

    threading.Thread(target=_do, daemon=True, name="convert-audio").start()


def _note_system_audio(lost: bool):
    """System audio was given up on (it is still tried now and then): from here
    on a voice on the mic may as well be the remote side out of the speakers.
    Or it is back after that, and the stretch without it goes into sys_gaps."""
    session = _session
    if session is None:
        return
    with _buf_lock:
        buffered = max(sum(map(len, _mic_buf)), sum(map(len, _sys_buf)))
    at = round((session.track.origin + buffered) / SAMPLE_RATE, 2)
    with _library.lock:
        m = session.meeting
        if not lost and m["sys_lost_at"] is not None:
            m["sys_gaps"].append([m["sys_lost_at"], at])
        m["sys_lost_at"] = at if lost else None
        _library.save(m)


def _without_system_audio(m: dict, at: float) -> bool:
    return (m["sys_lost_at"] is not None and at >= m["sys_lost_at"]
            or any(a <= at < b for a, b in m["sys_gaps"]))


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_file(os.path.join(_resource_dir(), "static/index.html"))


@app.route("/strip")
def strip_page():
    """The recorder strip that floats over the call (see strip.py)."""
    return send_file(os.path.join(_resource_dir(), "static/strip.html"))


def _draft_summary() -> Optional[dict]:
    if not _pending_draft or _lines:
        return None
    found = [s for s in _library.list() if s["id"] in _pending_draft]
    if not found:
        return None
    return {"count": sum(s["line_count"] for s in found), "updated": found[0]["ended"] or ""}


@app.route("/events")
def events():
    q: queue.Queue = queue.Queue(maxsize=200)
    _sse_clients.append(q)

    def generate():
        try:
            # send initial state on connect
            yield f"data: {json.dumps({'type':'init','has_key':has_api_key_nonblocking(),'lines':_lines,'recording':_recording,'paused':_paused,'language':_language,'backend':load_backend(),'cloud_model':load_cloud_model(),'zh_model':load_zh_model(),'translate':load_translate(),'translate_usage':dict(_translate_usage),'models':_model_status_payload(),'onboarding_completed':load_onboarding_completed(),'translocated':is_translocated(),'draft':_draft_summary(),'version':APP_VERSION,'download':dict(_download_state),'update':_update_info,'export_format':load_export_format(),'audio_retention':load_audio_retention(),'calendar':load_calendar(),'look':load_look(),'strip':load_strip(),'meeting':_session.meeting['id'] if _recording and _session else None,'retranscribe':dict(_retranscribe),'notices':list(_notices)})}\n\n"
            while True:
                try:
                    event = q.get(timeout=25)
                    yield f"data: {json.dumps(event)}\n\n"
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            if q in _sse_clients:
                _sse_clients.remove(q)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/notices")
def route_notices():
    """Third-party license notices (shown in Settings → 關於)."""
    path = os.path.join(_resource_dir(), "THIRD_PARTY_NOTICES.md")
    try:
        with open(path, encoding="utf-8") as f:
            body = f.read()
    except OSError:
        body = "# 第三方軟體授權聲明\n\n找不到授權聲明檔。"
    return Response(body, mimetype="text/plain; charset=utf-8")


@app.route("/key", methods=["POST"])
def route_key():
    """Validate against Groq before persisting — saving an invalid key
    silently is the worst UX failure mode here."""
    key = (request.json or {}).get("key", "").strip()
    if not key:
        return jsonify({"ok": False, "error": "金鑰是空的"})

    try:
        Groq(api_key=key).models.list()
    except Exception as e:
        msg = str(e)
        low = msg.lower()
        if "401" in msg or "invalid" in low or "auth" in low:
            return jsonify({"ok": False, "error": "金鑰無效，請確認有完整複製。"})
        if "connection" in low or "network" in low or "timeout" in low:
            return jsonify({"ok": False, "error": "無法連線到 Groq，請檢查網路。"})
        return jsonify({"ok": False, "error": f"驗證失敗：{msg[:120]}"})

    try:
        save_api_key(key)
    except RuntimeError as e:
        return jsonify({"ok": False, "error": str(e)})
    return jsonify({"ok": True})


def _ensure_local_worker(model_path: str) -> "LocalWhisperWorker":
    """Return a live whisper worker bound to *model_path*, (re)spawning as
    needed. App-scoped and reused across recording sessions AND uploads, so
    the ~1-3s model load is paid at most once per model. The caller handles
    the spawn exception (model-load failure)."""
    global _local_worker
    with _local_worker_lock:
        if (_local_worker is None
                or not _local_worker.is_alive()
                or _local_worker.model_path != model_path):
            if _local_worker is not None:
                _local_worker.close()
            _local_worker = LocalWhisperWorker(model_path)
            _local_worker.start()
        return _local_worker


@app.route("/start", methods=["POST"])
def route_start():
    global _recording, _paused, _swift_proc, _mic_stream, _language, _backend
    global _chunk_worker_thread, _transcribe_consumer_thread, _local_worker
    global _sys_capture_thread, _mic_gate_deadline, _mix_gain_sys, _mix_gain_mic, _session
    global _session_key, _sys_audio, _mic_thread, _mic_end, _mic_gap, _sys_owed, _sys_short

    data = request.json or {}
    language = data.get("language", "auto")
    backend = data.get("backend", "cloud")
    # Never sent by the page; lives in the Keychain. Only read when something
    # will use it, so local-only use never touches the Keychain.
    key = load_api_key() if (backend == "cloud" or _translate_enabled) else ""

    if backend == "cloud" and not key:
        return jsonify({"ok": False, "error": "雲端模式需要 Groq 金鑰，請到設定填寫，或改用本機模式。"})
    using_fallback = False
    if backend == "local":
        alias, model_path = resolve_local_model(language)
        if model_path is None:
            return jsonify({"ok": False, "error": "找不到語音模型，請重新安裝 App。"})
        using_fallback = alias == BUNDLED_MODEL
        log.info("start: local model %s%s", alias, " (bundled fallback)" if using_fallback else "")
    if not os.path.exists(BINARY):
        return jsonify({"ok": False, "error": "找不到音訊擷取元件，請重新安裝 App。"})
    if _on_starting is not None and not _recording:
        _on_starting()

    with _lifecycle_lock:   # a /stop in progress has queued its last chunk by the time we get this
        last = _session if not _recording else None
    if last and ((last.meeting["language"], last.meeting["backend"]) != (language, backend)
                 or backend == "local" and last.meeting["model"] != alias):
        # Its last chunks need the old language and model: let them finish
        # before both change. With the same settings there is no need to wait.
        # (Same language, other model: a better one has just been downloaded.)
        last.wait_drained()

    with _model_lock if backend == "local" else nullcontext(), _lifecycle_lock:
        if _recording:
            return jsonify({"ok": False, "error": "已經在錄音中"})

        _language = language
        _backend = backend
        _recording = True
        _paused = False
        # Arm the mic-buffer gate: withhold mic until system audio is READY (so
        # the two streams start aligned), with a grace fallback. If screen
        # recording isn't granted, system audio will never arrive — open the
        # gate now so a mic-only session records from t=0 (no 3s dead start).
        _sys_ready.clear()
        _mic_gate_deadline = time.monotonic() + MIC_GATE_GRACE
        sys_perm = _system_audio_permission()
        if sys_perm != "authorized":
            _sys_ready.set()
        _mix_gain_sys = 1.0
        _mix_gain_mic = 1.0
        _translate_ctx.clear()
        with _buf_lock:
            _sys_audio = None       # whatever is left of the last one's capture is not for these buffers
            _sys_buf.clear()
            _mic_buf.clear()
            _mic_end, _mic_gap = None, False
            _sys_owed = _sys_short = 0

        # The last recording may still have chunks waiting. They stay in the
        # queue: each one knows its meeting.
        _consumer_should_exit.clear()
        if key:
            _session_key = key

        # Local backend: ensure a whisper subprocess is up with the right
        # model (app-scoped — reused across sessions so back-to-back
        # recordings don't re-pay the ~1-3s model load).
        if backend == "local":
            try:
                _set_status("正在載入本機語音模型…")
                _ensure_local_worker(model_path)
            except Exception as e:
                _recording = False
                _broadcast("state", {"recording": False, "paused": False})
                log.exception("local model failed to start")
                _set_status("⚠ 本機語音模型啟動失敗")
                return jsonify({"ok": False, "error": f"本機語音模型啟動失敗：{e}"})

        # Mic stream — its failure (denied mic permission) is what should abort
        # /start. Roll the half-started state back so _recording doesn't stay
        # True and wedge every future /start on "Already recording".
        try:
            with _devices():
                _refresh_devices()
                _mic_stream = _open_mic(_mic_cb)
        except Exception as e:
            _recording = False
            _broadcast("state", {"recording": False, "paused": False})
            log.exception("mic stream failed to start")
            _set_status("無法使用麥克風")
            return jsonify({"ok": False, "error": f"無法使用麥克風。請確認有接上麥克風，而且系統設定中已允許 Meeting Transcriber 使用。（{e}）"})

        session = _session = _begin_session(language, backend)
        _mic_thread = threading.Thread(target=_mic_supervisor, args=(session.stop, _mic_stream), daemon=True)
        _mic_thread.start()

        # System audio runs under a supervisor thread that re-spawns the Swift
        # capture if macOS stops the ScreenCaptureKit stream mid-recording
        # (the monthly re-confirm / system stop). A transient drop self-heals
        # in ~1s instead of silently losing the rest of the meeting; only a
        # persistent failure (e.g. permission revoked) falls back to mic-only.
        _sys_audio = SysAudio(session.stop, sys_perm)
        _sys_capture_thread = threading.Thread(target=_sys_capture_supervisor, args=(_sys_audio,), daemon=True)
        _sys_capture_thread.start()

        _broadcast("state", {"recording": True, "paused": False})
        if _on_recording is not None:
            # Without the other side's audio the window stays: it says so and
            # has the button to System Settings.
            _on_recording(True, tuck=sys_perm != "denied")
        _set_quit_guard(True)
        _set_status("正在連接電腦音訊…")
        if sys_perm == "denied":
            # The tap delivers silence without the grant; say so up front
            # instead of letting the remote side go missing unnoticed.
            _broadcast("sys_audio", {"ok": False, "msg": "permission denied"})

        # One consumer at a time, or lines would come out of order. The last
        # one may still be busy; with the exit flag cleared above it carries
        # on, unless it had already decided to leave: then it is gone within
        # its 0.5 s poll.
        if _transcribe_consumer_thread:
            _transcribe_consumer_thread.join(timeout=0.7)
        if not (_transcribe_consumer_thread and _transcribe_consumer_thread.is_alive()):
            _transcribe_consumer_thread = threading.Thread(
                target=_transcribe_consumer, args=(key,), daemon=True,
            )
            _transcribe_consumer_thread.start()

        _chunk_worker_thread = threading.Thread(target=_chunk_worker, args=(key, session), daemon=True)
        _chunk_worker_thread.start()

        # Keep the Mac awake for the whole session so an unattended meeting
        # doesn't stall when the screen sleeps.
        _start_caffeinate()

    _broadcast_meeting(session.meeting)
    # Tell the UI when the bundled small model is standing in, so it can say
    # the better model is coming (and will be used from the next meeting).
    return jsonify({"ok": True, "fallback_model": using_fallback, "meeting": session.meeting["id"]})


@app.route("/pause", methods=["POST"])
def route_pause():
    """Toggle pause. The actual buffer flush is handled by `_chunk_worker`
    which watches `_paused` — no separate flush thread, which was the source
    of an earlier race against the chunker.
    """
    global _paused, _mic_end
    with _lifecycle_lock:
        with _buf_lock:
            _paused = not _paused
            _mic_end = None     # the time in between is not missing from the mic
        paused_now = _paused
        # NOTE: we deliberately do NOT re-arm the mic gate on resume. _sys_ready
        # stays set from the first READY, so mic records immediately on resume.
        # Re-arming would discard ~MIC_GATE_GRACE of the user's own speech every
        # resume just to re-align against the system-audio warmup — not worth it
        # (the brief re-skew is absorbed by _mix_buffers' zero-pad-to-longest).
    _broadcast("state", {"recording": _recording, "paused": paused_now})
    _set_status("暫停中" if paused_now else "錄音中…")
    return jsonify({"ok": True, "paused": paused_now})


def _flush_pending_audio(session: Optional[Session] = None, track: Optional[RecordingTrack] = None):
    """Drain whatever's in the merged buffer into the transcribe queue.

    Called by `_chunk_worker` on pause entry and on session shutdown so
    audio that accumulated below the trigger threshold isn't lost. Voice
    activity gate in `_transcribe` filters out pure-silence flushes."""
    global _buf_cut
    track = track or RecordingTrack()
    with _buf_lock:
        sys_blocks, mic_blocks = list(_sys_buf), list(_mic_buf)
        _sys_buf.clear()
        _mic_buf.clear()
        _buf_cut += max(sum(map(len, sys_blocks)), sum(map(len, mic_blocks)))
    track.keep(sys_blocks, mic_blocks, time.time())
    sa = np.concatenate(sys_blocks) if sys_blocks else np.array([], np.float32)
    ma = np.concatenate(mic_blocks) if mic_blocks else np.array([], np.float32)
    offset = track.origin / SAMPLE_RATE
    track.advance(max(len(sa), len(ma)))
    audio = _mix_buffers(sa, ma)
    if len(audio) > SAMPLE_RATE // 2:
        _queue_chunk(audio, "flush", "flush chunk", time.time() - len(audio) / SAMPLE_RATE,
                     ChunkInfo(session, offset, ma, sa, _language, _backend) if session else None)


@app.route("/stop", methods=["POST"])
def route_stop():
    global _recording, _paused
    global _chunk_worker_thread

    with _lifecycle_lock:
        if not _recording:
            return jsonify({"ok": True})  # idempotent
        _set_quit_guard(False)

        _stop_caffeinate()  # let the Mac sleep again once recording ends

        chunk_worker = _chunk_worker_thread
        session = _session
        # The sources first: what they still hold is the end of the last
        # sentence. Only then does the chunk worker hear that it is over. The
        # two threads let go of their devices themselves, so that one that
        # hangs can hold this up for STOP_WAIT at most.
        if session is not None:
            session.stop.set()
        until = time.monotonic() + STOP_WAIT
        for t in (_mic_thread, _sys_capture_thread):
            if t is not None:
                t.join(max(0.0, until - time.monotonic()))
                if t.is_alive():
                    log.warning("stop: an audio device is slow to let go, not waiting for it")
        # In this order, so that at no moment it looks as if nothing were going on.
        if session is not None:
            _finishing.add(session.meeting["id"])
        _recording = False
        _paused = False
        _chunk_worker_thread = None

        # Its final flush needs a moment. Waited for in here, so that the next
        # /start can't clear the buffers it is reading.
        if chunk_worker and chunk_worker.is_alive():
            chunk_worker.join(timeout=15)
        # Signal the consumer to exit only NOW — the chunk worker has flushed
        # its final chunk into the queue, so the consumer drains that (and
        # anything else queued) before it sees an empty queue + this flag.
        _consumer_should_exit.set()

    _broadcast("state", {"recording": False, "paused": False})
    if _on_recording is not None:
        _on_recording(False)
    if session is not None:
        _broadcast_meeting(session.meeting)     # now "finishing"
        # Outside the lock: on a slow Mac the last chunks can take a while and
        # the next recording must not have to wait for them. However long it
        # takes, the meeting ends only when all of it has been transcribed.
        session.wait_drained()
        _finishing.discard(session.meeting["id"])
        _end_session(session)

    # NOTE: do NOT close the whisper subprocess here. Worker is now
    # app-scoped — keeping it alive across sessions skips the 2-3s model
    # reload between recordings. atexit + the next /start's mismatch
    # check still handle cleanup on app exit / language switch.

    _set_status(f"已停止，共 {len(_lines)} 段逐字稿。")
    return jsonify({"ok": True, "meeting": session.meeting["id"] if session else None})


@app.route("/upload", methods=["POST"])
def route_upload():
    # Honour the current backend instead of always going to Groq — a
    # local-only / no-key user must be able to transcribe an uploaded file too,
    # which is the whole point of the privacy-preserving local mode.
    backend = load_backend()
    key = load_api_key() if (backend == "cloud" or _translate_enabled) else ""
    language = request.form.get("language", "auto")
    if language not in ("auto", "zh", "en"):
        language = "auto"

    if backend == "cloud" and not key:
        return jsonify({"ok": False, "error": "雲端模式需要 Groq 金鑰，或切換到本機模式。"})

    f = request.files.get("file")
    if not f:
        return jsonify({"ok": False, "error": "沒有收到檔案"})

    fname = os.path.basename(f.filename or "") or "audio"
    suffix = os.path.splitext(fname)[1] or ".wav"
    tmp = tempfile.NamedTemporaryFile(prefix="mt_", suffix=suffix, delete=False)
    f.save(tmp.name)
    meeting = _library.create(
        kind="upload", filename=fname, language=language, backend=backend, unsaved=True,
        model=resolve_local_model(language)[0] if backend == "local" else CLOUD_MODEL_BATCH)
    with _library.lock:
        _uploading.add(meeting["id"])
        _view.append(meeting)
    if not _recording:
        _notice("audio_lost", False)
    _broadcast_meeting(meeting)

    def _on_lines(lines: list[dict]):
        for l in lines:
            _append_line(l["text"], tr=l["tr"], tag=fname, ts=_fmt_offset(l["start"]),
                         start=l["start"], end=l["end"], meeting=meeting)

    def _on_progress(done: int, total: int):
        if total > 1:
            _set_status(f"正在轉錄 {fname}（{min(done + 1, total)}/{total} 段）…" if done < total
                        else f"{fname} 轉錄完成。")
            _broadcast("upload_progress", {"done": done, "total": total, "meeting": meeting["id"]})

    def _do():
        _set_status(f"正在轉錄 {fname}，長檔可能需要幾分鐘…")
        wav = None
        try:
            direct = backend == "cloud" and os.path.getsize(tmp.name) <= UPLOAD_DIRECT_MAX_BYTES
            keep = load_audio_retention() != "off"
            if keep or not direct:
                try:
                    wav = decode_to_wav16k(tmp.name)
                except Exception as e:
                    if not direct:
                        raise
                    log.warning("upload can't be decoded here, its audio is not kept: %s", e)
            if wav:
                with _library.lock:
                    meeting["duration"] = round(wav_duration(wav), 2)
                    _library.save(meeting)
            if wav and keep:
                wav = _keep_upload(meeting, wav)
            if direct:
                transcribe_direct(tmp.name, fname, key, language, _on_lines, _on_progress)
            else:
                transcribe_file(wav, backend, key, language, _on_lines, _on_progress,
                                on_wait=lambda: _set_status(f"錄音結束後會接著轉錄 {fname}。"))
            _set_status("檔案轉錄完成。")
        except Exception as e:
            log.exception("upload transcription failed")
            _append_line(f"⚠ 檔案轉錄失敗：{_friendly_error(e)}", tag="dropped", ts="00:00:00",
                         meeting=meeting)
            _set_status("檔案轉錄失敗。")
        finally:
            os.unlink(tmp.name)
            kept = bool(meeting["audio"])
            if wav and not kept:
                os.unlink(wav)
            with _library.lock:
                _uploading.discard(meeting["id"])
                meeting["ended"] = meetings.now_iso()
                if kept:
                    meeting["audio"]["state"] = "converting"
                _library.save(meeting)
            _broadcast_meeting(meeting)
            _broadcast("upload_done", True)
            _convert_audio(meeting)

    threading.Thread(target=_do, daemon=True, name="upload").start()
    return jsonify({"ok": True, "meeting": meeting["id"]})


def _keep_upload(meeting: dict, wav: str) -> str:
    """Move a decoded upload into its meeting's folder. Returns where it is:
    if it can't be moved (disk full), the transcription goes on without
    keeping it."""
    import shutil
    dest = os.path.join(_library.dir(meeting["id"]), meeting_audio.WAV)
    try:
        shutil.move(wav, dest + ".part")
        os.chmod(dest + ".part", 0o600)
        os.replace(dest + ".part", dest)   # audio.wav is never half a file
    except OSError as e:
        log.warning("upload's audio not kept: %s", e)
        _notice("audio_lost", True)
        return wav if os.path.exists(wav) else dest + ".part"
    with _library.lock:
        meeting["audio"] = {"file": meeting_audio.WAV, "channels": 1,
                            "seconds": meeting["duration"], "state": "ready"}
        _library.save(meeting)
    return dest


@app.route("/clear", methods=["POST"])
def route_clear():
    """Empty the page. The meetings on it stay in the library."""
    # Serialise with /stop so a late _append_line from a still-draining
    # transcribe doesn't land into the cleared list.
    with _lifecycle_lock:
        with _library.lock:
            _mark_unsaved(False)
            _lines.clear()
            _view[:] = [_session.meeting] if _recording and _session else []
    _translate_ctx.clear()
    return jsonify({"ok": True})


@app.route("/draft/restore", methods=["POST"])
def route_draft_restore():
    """Put the previous run's unsaved transcript back on the page."""
    global _pending_draft
    if not _pending_draft:
        return jsonify({"ok": False, "error": "沒有可恢復的逐字稿"})
    with _lifecycle_lock, _library.lock:
        if _recording or _lines:
            return jsonify({"ok": False, "error": "目前已有逐字稿，無法恢復"})
        for mid in _pending_draft:
            try:
                m = _library.open(mid)
            except (meetings.MeetingNotFound, OSError, ValueError):
                continue  # deleted since launch
            _view.append(m)
            _lines.extend(m["lines"])
        _pending_draft = []
        return jsonify({"ok": True, "lines": _lines})


@app.route("/draft/discard", methods=["POST"])
def route_draft_discard():
    """Stop offering the previous transcript. It stays in the library."""
    global _pending_draft
    pending, _pending_draft = _pending_draft, []
    for mid in pending:
        try:
            with _library.edit(mid) as m:
                m["unsaved"] = False
        except (meetings.MeetingNotFound, OSError, ValueError) as e:
            log.warning("could not discard draft %s: %s", mid, e)
    return jsonify({"ok": True})


@app.route("/line", methods=["POST"])
def route_line():
    """Edit a line of the page in place. The DOM edit alone wouldn't survive
    into the saved file, so it is written back into the line and its meeting."""
    data = request.json or {}
    try:
        idx = int(data.get("index", -1))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "bad index"})
    with _library.lock:
        if not (0 <= idx < len(_lines)):
            return jsonify({"ok": False, "error": "index out of range"})
        line = _lines[idx]
        _edit_line(line, data)
        for m in _view:
            if any(l is line for l in m["lines"]):
                m["unsaved"] = True
                _library.save(m)
    return jsonify({"ok": True})


def _edit_line(line: dict, data: dict):
    for field in ("text", "tr"):
        if field in data:
            line[field] = str(data[field])


@app.route("/cloud_model", methods=["GET", "POST"])
def route_cloud_model():
    """Get/set the LIVE cloud model (turbo vs the higher-accuracy large-v3)."""
    if request.method == "POST":
        model = (request.json or {}).get("model", CLOUD_MODEL_LIVE)
        save_cloud_model(model)
        return jsonify({"ok": True, "cloud_model": load_cloud_model()})
    return jsonify({"ok": True, "cloud_model": load_cloud_model()})


@app.route("/zh_model", methods=["GET", "POST"])
def route_zh_model():
    """Get/set the local model used when language is forced 'zh' (Breeze vs
    large-v3-turbo). Takes effect on the next /start (the worker respawns for
    the new model path)."""
    if request.method == "POST":
        save_zh_model((request.json or {}).get("model", "breeze-q8"))
    return jsonify({"ok": True, "zh_model": load_zh_model(),
                    "models": _model_status_payload()})


@app.route("/language", methods=["POST"])
def route_language():
    """Set the ASR language live. Cloud reads _language per chunk so a
    mid-session switch takes effect on the next chunk; local would need a worker
    respawn across the breeze-q8 ↔ large-v3 boundary, so a mid-session local
    switch is rejected (the UI keeps the selector locked for local while
    recording). When idle, this just stages the value for the next /start."""
    global _language
    lang = (request.json or {}).get("language", "auto")
    if lang not in ("auto", "zh", "en"):
        return jsonify({"ok": False, "error": "bad language"})
    # A /stop under way is still cutting its last chunk, which takes note of
    # the language it was spoken in (ChunkInfo).
    with _lifecycle_lock:
        if _recording and _backend == "local" and lang != _language:
            return jsonify({"ok": False, "error": "本機模式錄音中無法切換語言，請結束這場會議再切換。"})
        _language = lang
    _save_setting("language", lang)
    return jsonify({"ok": True, "language": lang})


@app.route("/vocab", methods=["GET"])
def route_vocab_get():
    return jsonify({"ok": True, "text": read_vocab_raw()})


@app.route("/vocab", methods=["POST"])
def route_vocab_post():
    text = (request.json or {}).get("text", "")
    save_vocab(text)
    return jsonify({"ok": True})


def _model_status_payload() -> dict:
    """Per-model {alias: {downloaded, size}} plus the bundled model."""
    out = {}
    for alias, spec in MODEL_REGISTRY.items():
        out[alias] = {"downloaded": model_local_path(alias) is not None, "size": spec["size"]}
    out[BUNDLED_MODEL] = {"downloaded": bundled_model_path() is not None, "bundled": True}
    return out


def start_model_download(alias: str) -> tuple[bool, str]:
    """Start a background download of *alias* (no-op if it's already on disk).
    Progress goes out as SSE 'download' events; completion re-broadcasts the
    model table so the UI can say the better model is ready."""
    if alias not in MODEL_REGISTRY:
        return False, f"Unknown model: {alias}"
    if model_local_path(alias):
        return True, "already downloaded"
    with _download_lock:
        if _download_state["active"]:
            return False, "已經有一個模型正在下載"
        _download_state.update({"active": True, "percent": 0, "model": alias, "error": ""})
    _broadcast("download", dict(_download_state))

    def _on_progress(percent: int):
        with _download_lock:
            changed = percent != _download_state["percent"]
            _download_state["percent"] = percent
        if changed:
            _broadcast("download", dict(_download_state))

    def _do():
        try:
            download_model(alias, on_progress=_on_progress)
            with _download_lock:
                _download_state.update({"active": False, "percent": 100})
        except Exception as e:
            with _download_lock:
                _download_state.update({"active": False, "error": str(e)})
        _broadcast("download", dict(_download_state))
        _broadcast("models", _model_status_payload())

    threading.Thread(target=_do, daemon=True).start()
    return True, "started"


def auto_download_preferred_model():
    """After onboarding (and on every launch after it), fetch the model the
    current language wants if the user is on the local backend and it's
    missing. A download interrupted by quitting resumes here."""
    if not load_onboarding_completed() or load_backend() != "local":
        return
    wanted = pick_local_model(_language)
    if model_local_path(wanted) is None:
        ok, msg = start_model_download(wanted)
        log.info("auto-download %s: %s", wanted, msg)


@app.route("/backend", methods=["GET"])
def route_backend_get():
    return jsonify({
        "ok": True,
        "backend": load_backend(),
        "models": _model_status_payload(),
        "download": dict(_download_state),
    })


@app.route("/backend", methods=["POST"])
def route_backend_post():
    backend = (request.json or {}).get("backend", "cloud")
    if backend not in ("cloud", "local"):
        return jsonify({"ok": False, "error": "不支援的轉錄方式"})
    save_backend(backend)
    return jsonify({"ok": True, "backend": backend})


@app.route("/translate", methods=["POST"])
def route_translate():
    """Toggle EN→ZH live translation. Takes effect from the next transcribed
    segment — safe to flip mid-session (it's post-transcription, doesn't touch
    the ASR pipeline)."""
    global _translate_enabled, _session_key
    enabled = bool((request.json or {}).get("enabled", False))
    if enabled and _recording and not _session_key:
        _session_key = load_api_key()   # a local recording started without it
    _translate_enabled = enabled
    save_translate(enabled)
    _broadcast("translate", enabled)
    return jsonify({"ok": True, "enabled": enabled})


@app.route("/onboarding/complete", methods=["POST"])
def route_onboarding_complete():
    save_onboarding_completed(True)
    auto_download_preferred_model()
    return jsonify({"ok": True})


@app.route("/model/download", methods=["POST"])
def route_model_download():
    """Manually start a model download (Settings). Progress: SSE 'download'."""
    ok, msg = start_model_download((request.json or {}).get("model", ""))
    return jsonify({"ok": ok, "error": "" if ok else msg})


@app.route("/debug")
def route_debug():
    with _buf_lock:
        mic_samples = sum(len(x) for x in _mic_buf)
        sys_samples = sum(len(x) for x in _sys_buf)
    devices = []
    try:
        with _devices():
            devices = [str(d) for d in sd.query_devices()]
    except Exception as e:
        devices = [str(e)]
    return jsonify({
        "recording": _recording,
        "paused": _paused,
        "mic_buf_seconds": round(mic_samples / SAMPLE_RATE, 2),
        "sys_buf_seconds": round(sys_samples / SAMPLE_RATE, 2),
        "sys_bands": _sys_bands,
        "sse_clients": len(_sse_clients),
        "lines": len(_lines),
        "swift_running": _swift_proc is not None and _swift_proc.poll() is None,
        "input_devices": devices,
    })


@app.route("/transcript")
def route_transcript():
    fmt = load_export_format()
    content = format_transcript(_lines, fmt)
    _mark_unsaved(False)
    fname = f"逐字稿_{datetime.now().strftime('%Y%m%d_%H%M')}.{fmt}"
    return _download(content, fname, fmt)


def _download(content: str, fname: str, fmt: str):
    return send_file(io.BytesIO(content.encode("utf-8")), as_attachment=True, download_name=fname,
                     mimetype="text/markdown" if fmt == "md" else "text/plain")


# ── Meeting library ──

@app.errorhandler(meetings.MeetingNotFound)
def _no_such_meeting(_):
    return jsonify({"ok": False, "error": "找不到這場會議"}), 404


@app.errorhandler(meetings.MeetingDamaged)
def _damaged_meeting(_):
    return jsonify({"ok": False, "error": "這場會議的檔案損壞，讀不出內容"}), 409


@app.errorhandler(meetings.NotSaved)
def _not_saved(e):
    log.warning("change not saved: %s", e)
    return jsonify({"ok": False, "error": "存不進磁碟，可能是空間不夠"}), 507


@app.route("/meetings")
def route_meetings():
    return jsonify({"ok": True, "meetings": [_meeting_summary(s) for s in _library.list()]})


@app.route("/meetings/search")
def route_meetings_search():
    found = _library.search(request.args.get("q", ""))
    for r in found:
        r["meeting"] = _meeting_summary(r["meeting"])
    return jsonify({"ok": True, "results": found})


@app.route("/meetings/<mid>")
def route_meeting(mid):
    m = _library.snapshot(mid)
    return jsonify({"ok": True, "meeting": {**_meeting_summary(m), "lines": m["lines"]}})


@app.route("/meetings/<mid>", methods=["PATCH"])
def route_meeting_rename(mid):
    """An empty title goes back to the one from the calendar, or the default."""
    title = str((request.get_json(silent=True) or {}).get("title", "")).strip()
    with _library.edit(mid) as m:
        m["title"] = title or m["event_title"] or meetings.default_title(m)
    _broadcast_meeting(m)
    return jsonify({"ok": True, "meeting": _meeting_summary(m)})


@app.route("/meetings/<mid>", methods=["DELETE"])
def route_meeting_delete(mid):
    """Move a meeting, audio included, to the Trash. One that has just been
    stopped can go too: what is left of it is then not transcribed any more."""
    with _library.lock:
        if _meeting_state(mid) != "finishing" and (busy := _busy(mid)) is not None:
            return busy
        shown = next((m for m in _view if m["id"] == mid), None)
        try:
            _library.delete(mid)
        except OSError as e:
            log.warning("meeting %s not deleted: %s", mid, e)
            return jsonify({"ok": False, "error": "無法移到垃圾桶"}), 500
        if shown:
            gone = {id(l) for l in shown["lines"]}
            _lines[:] = [l for l in _lines if id(l) not in gone]
            _view[:] = [m for m in _view if m is not shown]
    _broadcast("meeting_deleted", {"id": mid})
    return jsonify({"ok": True})


def _busy(mid: str):
    """An error response while this app is still writing the meeting."""
    error = {"recording": "這場會議還在錄音", "paused": "這場會議還在錄音",
             "finishing": "這場會議還在轉錄最後一段", "transcribing": "這個檔案還在轉錄",
             "retranscribing": "這場會議正在重新轉錄"}.get(_meeting_state(mid))
    return (jsonify({"ok": False, "error": error}), 409) if error else None


@app.route("/meetings/<mid>/lines/<int:index>", methods=["PATCH"])
def route_meeting_line(mid, index):
    """Change "text" and/or "tr" of a line. "was" is the line as the caller
    knows it, {"text", "tr", "start"} or some of these: if it reads differently
    by now (transcribed again meanwhile), nothing is written and the answer is
    409. Without "was" the caller vouches for the index, and the last one wins."""
    data = request.get_json(silent=True) or {}
    was = data.get("was")
    if was is not None and not (isinstance(was, dict) and was and set(was) <= {"text", "tr", "start"}):
        return jsonify({"ok": False, "error": "bad was"}), 400
    with _library.lock:
        lines = _library.get(mid)["lines"]
        line = lines[index] if index < len(lines) else None
        if was is not None and (line is None or any(line[k] != v for k, v in was.items())):
            return jsonify({"ok": False, "error": "這一句的內容已經換過，沒有改到"}), 409
        if line is None:
            return jsonify({"ok": False, "error": "index out of range"}), 404
        with _library.edit(mid) as m:
            line = m["lines"][index]
            _edit_line(line, data)
    return jsonify({"ok": True, "line": line})


@app.route("/meetings/<mid>/export")
def route_meeting_export(mid):
    fmt = request.args.get("format") or load_export_format()
    if fmt not in ("txt", "md"):
        return jsonify({"ok": False, "error": "bad format"}), 400
    m = _library.snapshot(mid)
    flags = {"translation": request.args.get("translation") != "0",
             "details": request.args.get("details") == "1",
             "brief": request.args.get("brief") == "1"}
    return _download(export_meeting(m, fmt, **flags), _export_name(m, fmt), fmt)


@app.route("/meetings/<mid>/calendar")
def route_meeting_calendar(mid):
    """What an export with details would take from the calendar. Never makes
    macOS ask for access."""
    state, event = _calendar_event(_library.snapshot(mid))
    return jsonify({"ok": True, "state": state, "title": event["title"] if event else "",
                    "people": len(event["people"]) if event else 0})


@app.route("/calendar/access", methods=["POST"])
def route_calendar_access():
    """Have macOS ask the user. Answers when the user has. Access given in the
    export menu names the meetings too, unless that was turned off."""
    import calendar_events
    state = calendar_events.ask()
    if state == "granted" and not load_calendar():
        save_calendar("on")
        _name_the_rest()
    return jsonify({"ok": True, "state": state})


@app.route("/calendar", methods=["POST"])
def route_calendar():
    """Turn naming by the calendar "on" or "off". Turning it on has macOS ask
    if needed, and stays as it was unless the user allows it."""
    value = (request.get_json(silent=True) or {}).get("calendar")
    if value not in ("on", "off"):
        return jsonify({"ok": False, "error": "bad value"}), 400
    state = ""
    if value == "on":
        import calendar_events
        state = calendar_events.ask()
    if value == "off" or state == "granted":
        save_calendar(value)
        _name_the_rest()
    return jsonify({"ok": True, "calendar": load_calendar(), "state": state})


def _export_name(m: dict, fmt: str) -> str:
    def usable(title):
        return re.sub(r'[/:\\\x00-\x1f]+', "-", title).strip(" .-")[:80]

    en = load_look()["lang"] == "en"
    # Of "..." nothing is left, and ".md" would be a hidden file.
    return (usable(_title(m, en)) or usable(_title({**m, "title": meetings.default_title(m)}, en))) + f".{fmt}"


@app.route("/meetings/<mid>/audio")
def route_meeting_audio(mid):
    """The recording, with Range support: <audio> in WKWebView asks for the
    first two bytes to see whether it can seek, and won't play otherwise.
    ?file= is the one the caller has begun with. After the conversion the same
    ranges are other bytes, so that one is gone then, not replaced unnoticed."""
    m = _library.look(mid)
    path = meeting_audio.path_of(_library, m)
    if path is None or request.args.get("file", os.path.basename(path)) != os.path.basename(path):
        return jsonify({"ok": False, "error": "這場會議沒有錄音檔"}), 404
    if _meeting_state(mid) in ("recording", "paused", "finishing"):
        return jsonify({"ok": False, "error": "這場會議還在錄音"}), 409
    resp = send_file(path, conditional=True,
                     mimetype="audio/mp4" if path.endswith(".m4a") else "audio/wav")
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/meetings/<mid>/audio", methods=["DELETE"])
def route_meeting_audio_delete(mid):
    """Move only the audio to the Trash; the transcript stays."""
    with _library.lock:
        _library.get(mid)
        if (busy := _busy(mid)) is not None:
            return busy
        try:
            meeting_audio.remove(_library, mid, "user")
        except OSError as e:
            log.warning("audio of %s not deleted: %s", mid, e)
            return jsonify({"ok": False, "error": "無法移到垃圾桶"}), 500
        m = _library.get(mid)
    _broadcast_meeting(m)
    return jsonify({"ok": True, "meeting": _meeting_summary(m)})


@app.route("/meetings/<mid>/retranscribe", methods=["POST"])
def route_retranscribe(mid):
    """Transcribe a meeting's audio again, in the background. Progress: SSE
    'retranscribe'. The old lines are replaced only once it has succeeded."""
    data = request.get_json(silent=True) or {}
    backend, language = data.get("backend") or load_backend(), data.get("language", "auto")
    if backend not in ("cloud", "local") or language not in ("auto", "zh", "en"):
        return jsonify({"ok": False, "error": "不支援的轉錄方式"}), 400
    key = load_api_key() if (backend == "cloud" or _translate_enabled) else ""
    if backend == "cloud" and not key:
        return jsonify({"ok": False, "error": "雲端模式需要 Groq 金鑰，或切換到本機模式。"}), 400
    with _library.lock:
        m = _library.look(mid)
        if (busy := _busy(mid)) is not None:
            return busy
        if _retranscribe["active"]:
            return jsonify({"ok": False, "error": "另一場會議正在重新轉錄"}), 409
        if meeting_audio.path_of(_library, m) is None:
            return jsonify({"ok": False, "error": "這場會議沒有錄音檔"}), 404
        _retranscribe_cancel.clear()
        _retranscribe_event(active=True, meeting=mid, state="running", done=0, total=0, error="")
    threading.Thread(target=_retranscribe_meeting, args=(mid, backend, language, key),
                     daemon=True, name="retranscribe").start()
    return jsonify({"ok": True})


@app.route("/meetings/<mid>/retranscribe", methods=["DELETE"])
def route_retranscribe_cancel(mid):
    """Stop after the piece being transcribed; the old lines stay."""
    if _retranscribe["active"] and _retranscribe["meeting"] == mid:
        _retranscribe_cancel.set()
    return jsonify({"ok": True})


@app.route("/meetings/<mid>/versions")
def route_versions(mid):
    """Transcripts replaced by a re-transcription or by going back to another
    one, newest first. "current": reads the same as the meeting does now."""
    now = _library.look(mid)["lines"]
    return jsonify({"ok": True, "versions": [{**v, "current": v["lines"] == now} for v in _library.versions(mid)]})


@app.route("/meetings/<mid>/versions/<vid>/restore", methods=["POST"])
def route_version_restore(mid, vid):
    """Bring an earlier transcript back. The current one becomes a version, so
    this can be undone the same way."""
    with _library.lock:
        m = _library.look(mid)
        if (busy := _busy(mid)) is not None:
            return busy
        fields = meeting_audio.rebuilt(_library, m)
        _swap_lines(mid, lambda: _library.restore_version(mid, vid, **fields))
        m = _library.snapshot(mid)
    _broadcast_meeting(m)
    return jsonify({"ok": True, "meeting": {**_meeting_summary(m), "lines": m["lines"]}})


@app.route("/audio_retention", methods=["GET", "POST"])
def route_audio_retention():
    """How long audio is kept: "keep" | "30d" | "off". Applies from the next
    recording; "30d" is carried out at launch. Never touches transcripts."""
    if request.method == "POST":
        value = (request.get_json(silent=True) or {}).get("audio_retention")
        if value not in AUDIO_RETENTION:
            return jsonify({"ok": False, "error": "bad value"}), 400
        save_audio_retention(value)
    return jsonify({"ok": True, "audio_retention": load_audio_retention()})


@app.route("/strip", methods=["POST"])
def route_strip_look():
    """How the strip shows itself; it reports every change the user makes."""
    data = request.get_json(silent=True) or {}
    if not data or not all(_strip_ok(k, v) for k, v in data.items()):
        return jsonify({"ok": False, "error": "bad value"}), 400
    look = {**load_strip(), **data}
    _save_setting("strip", look)
    _broadcast("strip", look)
    return jsonify({"ok": True, **look})


@app.route("/look", methods=["POST"])
def route_look():
    """Palette and interface language. Both windows follow the event."""
    data = request.get_json(silent=True) or {}
    for name, key, allowed in (("palette", "palette", PALETTES), ("lang", "ui_lang", UI_LANGS)):
        if name in data:
            if data[name] not in allowed:
                return jsonify({"ok": False, "error": f"bad {name}"}), 400
            _save_setting(key, data[name])
    look = load_look()
    _broadcast("look", look)
    if "lang" in data and _on_language is not None:
        _on_language(look["lang"])
    return jsonify({"ok": True, **look})


@app.route("/export_format", methods=["POST"])
def route_export_format():
    save_export_format((request.json or {}).get("format", "txt"))
    return jsonify({"ok": True, "format": load_export_format()})


# ─── Audio threads ────────────────────────────────────────────────────────────

# Times either stream was filled up with silence; see _cut_chunks.
_sys_aligns = _mic_aligns = 0
# Samples by which chunks went beyond what the capture had delivered. When it
# mends itself (DROP), it sends silence for all the time it was away, and this
# much of that has been counted already. Guarded by _buf_lock.
_sys_owed = 0
_sys_short = 0      # the same, when it was too early to say whether it is away
_sys_last = 0.0     # monotonic time of the capture's latest data


def _sys_away() -> bool:
    """Has the capture broken off? No two devices keep the same time, so being
    a little behind means nothing. Caller holds _buf_lock."""
    return time.monotonic() - _sys_last > STREAM_JITTER / SAMPLE_RATE


def _align_sys_buf(incoming: int) -> None:
    """A capture that (re)connects starts later than the mic. Fill the gap with
    silence, so its audio lines up with the mic in the mix and the missing
    stretch isn't read as the remote side having stopped talking. Caller holds
    _buf_lock."""
    global _sys_aligns, _sys_owed, _sys_short
    _sys_owed = _sys_short = 0      # a new one doesn't send what the last one missed
    mic = sum(map(len, _mic_buf))
    if _mic_end and time.monotonic() - _mic_end[1] > 0.5:
        mic = max(mic, _mic_due() - _buf_cut)   # it is away too, and not filled up yet
    gap = mic - sum(map(len, _sys_buf)) - incoming
    if gap > SAMPLE_RATE // 5:  # smaller is callback timing, not a late start
        _sys_buf.append(np.zeros(gap, np.float32))
        _sys_aligns += 1


def _mic_due() -> int:
    """How far the mic's audio would reach by now, had it gone on. Caller holds
    _buf_lock."""
    sample, at = _mic_end
    return sample + int((time.monotonic() - at) * SAMPLE_RATE)


def _fill_mic(incoming: int = 0) -> None:
    """The mic was away: silence for that long, so that both streams and the
    times of the lines stay in step. By the clock and by position, because the
    chunk worker goes on cutting meanwhile, more than the mic has. Caller holds
    _buf_lock."""
    global _mic_aligns, _mic_end
    here = _buf_cut + sum(map(len, _mic_buf))
    # Nothing from it at all since the start or the end of a pause: up to
    # where the other side is.
    due = _mic_due() if _mic_end else _buf_cut + sum(map(len, _sys_buf))
    gap = due - incoming - here
    if gap > 0:
        _mic_buf.append(np.zeros(gap, np.float32))
        _mic_aligns += 1
        here += gap
    _mic_end = here, time.monotonic()


def _add_sys(watch: "SysAudio", data: bytes) -> bytes:
    """Put bytes from the capture into _sys_buf; returns the odd ones left over.

    The pipe is opened unbuffered (bufsize=0), so a single read can return a
    byte count that isn't a multiple of 4, splitting a float32 sample across
    two reads. The odd bytes go in front of the next read so np.frombuffer
    always gets a 4-byte-aligned buffer (an unaligned buffer raises ValueError,
    which previously killed this thread silently and stranded the Swift process
    holding the audio tap)."""
    global _sys_bands, _sys_owed, _sys_short, _sys_last
    usable = len(data) - len(data) % 4
    if usable:
        samples = np.frombuffer(data[:usable], dtype=np.float32).copy()
        with _buf_lock:
            if watch is _sys_audio:     # not that of a recording since ended
                if not watch.connected:
                    _align_sys_buf(len(samples))
                    watch.connected = True
                if _sys_away():
                    _sys_owed += _sys_short
                _sys_short, _sys_last = 0, time.monotonic()
                late = min(_sys_owed, len(samples))
                _sys_owed -= late
                if late < len(samples):
                    _sys_buf.append(samples[late:])
        _sys_bands = _bands(samples)
        if samples.any():
            watch.sound()
    return data[usable:]


def _read_sys_stdout(proc, watch: "SysAudio") -> bool:
    """Pump *proc*'s stdout (float32 PCM from the Swift capture) into _sys_buf
    until EOF (proc died / was killed), we enter pause, OR it hangs: then the
    result is True. When the recording ends it is told to finish, and what it
    still has is read. The supervisor decides whether the end was a stop, a
    pause (release the tap), or a drop to reconnect."""
    chunk = int(SAMPLE_RATE * 0.1) * 4  # 100ms of float32
    carry, give_up = b"", None
    watch.connected, watch.alive = False, time.monotonic()
    pipe = select.poll()
    pipe.register(proc.stdout, select.POLLIN)
    while not _paused:
        now = time.monotonic()
        if watch.stop.is_set():
            if give_up is None:
                give_up = now + 1
                proc.terminate()
            elif now > give_up:
                break
        if not pipe.poll(200):
            if proc.poll() is not None:
                break
            if now - watch.alive > (SYS_HANG if watch.settled else SYS_HANG_ASKING):
                return True
            continue
        data = proc.stdout.read(chunk)
        if not data:
            break
        watch.alive, watch.settled = time.monotonic(), True
        carry = _add_sys(watch, carry + data)

    # Recover the in-flight pipe tail when we leave while it still runs.
    # Non-blocking drain.
    try:
        os.set_blocking(proc.stdout.fileno(), False)
        _add_sys(watch, carry + (proc.stdout.read() or b""))
    except OSError:
        pass
    return False


class SysAudio:
    """The other side's audio in one recording: what is known about it, and what
    the user has been told. Called from the threads that read the capture."""

    def __init__(self, stop: threading.Event, permission: str = "authorized"):
        self.stop = stop
        self.settled = permission == "authorized"   # not waiting for an answer from the user
        self.alive = 0.0            # when the helper last gave a sign of life
        self.connected = False      # this capture's audio is lined up with the mic
        self._lock = threading.Lock()
        self._denied = permission == "denied"   # /start said so, and no sound since
        self._heard = False         # any sound at all
        self._silent = False        # said: something plays, but only zeros come in
        self._unstable = False      # said: it keeps breaking off
        self._lost = False          # said: only the mic is recorded
        self._drops: list[float] = []   # when audio that had started broke off
        self._reminded = 0.0

    def _all_clear(self):
        # Without the permission a capture runs all the same, and delivers
        # zeros: that it runs is no reason to take the warning back.
        if not (self._denied or self._unstable or self._lost):
            _broadcast("sys_audio", {"ok": True})

    def ready(self, proc):
        """A capture has started."""
        with self._lock:
            if self._lost:
                self._lost = False
                _note_system_audio(lost=False)
            self._all_clear()
            if self._unstable:
                self._steady_later(proc)

    def sound(self):
        if self._heard and not (self._denied or self._silent):
            return      # nearly always
        with self._lock:
            self._heard = True
            if self._denied:
                self._denied = False
                self._all_clear()
            self._take_back_silent()

    def only_zeros(self, seconds: int):
        """For so long, while some program was playing."""
        with self._lock:
            if self._silent or self._denied or self._lost or self.stop.is_set():
                return      # said already, one way or another
            if seconds >= (SYS_SILENT_LATER if self._heard else SYS_SILENT):
                self._silent = True
                _notice("sys_silent", True)

    def _take_back_silent(self):
        if self._silent:
            self._silent = False
            _notice("sys_silent", False)

    def dropped(self, proc=None):
        """Running audio broke off. *proc*: the helper that is mending it
        itself; None when it has ended."""
        now = time.monotonic()
        with self._lock:
            self._drops = [t for t in self._drops if now - t < SYS_DROP_WINDOW] + [now]
            if len(self._drops) >= SYS_DROPS and (not self._unstable or now - self._reminded >= SYS_REMIND):
                self._unstable, self._reminded = True, now
                _broadcast("sys_audio", {"ok": False, "why": "unstable", "msg": "system audio keeps stopping"})
            if proc is not None and self._unstable:
                self._steady_later(proc)

    def _steady_later(self, proc):
        t = threading.Timer(SYS_STEADY, self._steady, args=(proc,))
        t.daemon = True
        t.start()

    def _steady(self, proc):
        """If that capture still runs and nothing broke since, all is well again."""
        with self._lock:
            if (self._unstable and not self.stop.is_set() and proc is _swift_proc and proc.poll() is None
                    and time.monotonic() - self._drops[-1] >= SYS_STEADY):
                self._unstable = False
                log.info("system audio: steady again")
                self._all_clear()

    def lost(self, msg: str, for_good: bool = True):
        """Nothing is being recorded of the other side. *for_good*: it doesn't
        look as if that will change soon."""
        with self._lock:
            if self._lost:
                return
            _broadcast("sys_audio", {"ok": False, "msg": msg})
            if for_good:
                self._lost = True
                _sys_ready.set()    # don't keep withholding the mic
                _note_system_audio(lost=True)
                _set_status("⚠ 錄不到電腦的聲音，目前只錄麥克風。")

    def over(self):
        with self._lock:
            self._take_back_silent()


def _watch_sys_stderr(proc, ready: threading.Event, said: list, watch: SysAudio):
    """Watch *proc*'s stderr; what it said about itself goes into *said*, for
    the log. NOTE → the log, right away. READY → flag success + recording status.
    DROP, SILENT → see SysAudio.dropped, only_zeros. ERROR
    (ScreenCaptureKit's didStopWithError, or a start failure) → kill the proc
    so the stdout reader unblocks and the supervisor can reconnect (the Swift
    side leaves the process alive but the stream dead after didStopWithError)."""
    while True:     # to the end: its last words come as it exits
        try:
            raw = proc.stderr.readline()
        except Exception:
            return
        if not raw:
            return
        line = raw.decode(errors="replace").strip()
        if not line:
            continue
        watch.alive = time.monotonic()
        if line == "READY":
            ready.set()
            _sys_ready.set()  # opens the mic-buffer gate (aligned start)
            _set_status("錄音中…")
            watch.ready(proc)
            continue
        if line.startswith("DROP:"):
            watch.dropped(proc)
            continue
        if line.startswith("SILENT "):
            log.info("system audio: only zeros for %s s while something plays", line[7:20])
            watch.only_zeros(int(line[7:]))
            continue
        if line.startswith("NOTE:"):
            log.info("system audio: %s", line[5:300])
            continue
        said.append(line[:300])
        if line.startswith("ERROR"):
            try:
                proc.terminate()
            except Exception:
                pass
            return


def _system_audio_permission() -> str:
    """Ask the capture helper for the system-audio grant WITHOUT prompting.
    Returns "authorized" | "denied" | "unknown" (never asked yet).

    The helper, not this process, does the check: TCC attributes it to its
    responsible process (this app), and the check lives next to the code that
    actually opens the Core Audio tap."""
    if not os.path.exists(BINARY):
        return "unknown"
    try:
        out = subprocess.run([BINARY, "--preflight"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        return "unknown"
    return out if out in ("authorized", "denied", "unknown") else "unknown"


def _sys_wait(stop: threading.Event, seconds: float):
    """Until then, or until the recording ends or is paused: after a pause the
    capture starts at once, whatever this was waiting for."""
    until = time.monotonic() + seconds
    while not _paused and time.monotonic() < until and not stop.wait(0.1):
        pass


def _sys_capture_supervisor(watch: SysAudio):
    """Own system-audio capture for the whole session and auto-reconnect on a
    mid-recording stream stop.

    macOS can stop an in-flight capture (a device change, display sleep, or a
    system stop), and the helper can hang. Previously that ended capture for
    the rest of the session: the remote side of the meeting was silently lost.
    Here we re-spawn the Swift binary and resume, with backoff, so a transient
    stop self-heals. A run that never reaches READY is a failure (permission
    likely missing): after MAX_SYS_RECONNECT of those in a row the user is told
    that only the mic is recorded, and it is tried only now and then.

    A capture that does start but breaks off every few seconds goes on being
    started at once: half of the other side is better than none. But the
    transcript turns to nonsense (Whisper guesses at half sentences), so the
    user is told.

    Whichever way this ends, no helper is left behind: each is ended here, by
    the thread that started it."""
    global _swift_proc
    stop = watch.stop
    fails = 0  # consecutive (re)connects that never started capturing
    while not stop.is_set():
        # Paused: don't hold a capture process. The tap burns CPU for as long
        # as it is open, so a "pause and walk away" shouldn't keep it spinning.
        # We re-spawn on resume.
        if _paused:
            fails = 0
            stop.wait(0.2)
            continue
        ready, said, began, hung = threading.Event(), [], time.monotonic(), False
        try:
            proc = subprocess.Popen(
                [BINARY], stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            )
        except Exception as e:
            log.warning("system audio: could not start the capture: %s", e)
            watch.lost(f"spawn failed: {e}")
            _sys_wait(stop, SYS_RETRY)
            continue
        ended = None
        try:
            _swift_proc = proc
            watcher = threading.Thread(target=_watch_sys_stderr, args=(proc, ready, said, watch), daemon=True)
            watcher.start()
            hung = _read_sys_stdout(proc, watch)  # blocks until the stream ends, we stop, or we pause
            ended = proc.poll()  # None: still running, and we are the ones to end it
        except Exception:
            log.exception("system audio: reading the capture failed")
        finally:
            _terminate_process(proc, "coreaudio_tap")
            proc.stdout.close()
            if _swift_proc is proc:
                _swift_proc = None

        if stop.is_set() or _paused:
            # The end, or released for a pause: not a failure. The top of the
            # loop knows what to do.
            continue

        ran = time.monotonic() - began
        watcher.join(timeout=0.5)
        log.warning("system audio: capture %s after %.1f s, started=%s exit=%s %s",
                    "hung" if hung else "ended", ran, ready.is_set(),
                    proc.returncode if ended is None else ended, " | ".join(said))
        # One that hangs again soon after it started is as good as one that
        # never did.
        fails = 0 if ready.is_set() and not (hung and ran < SYS_HANG + SYS_STEADY) else fails + 1
        if fails > MAX_SYS_RECONNECT:
            watch.lost("system audio stopped")
            _sys_wait(stop, SYS_RETRY)
            continue
        # A transient stream stop self-heals on the next spawn (usually < 1s).
        # Don't raise the banner for that: it flashes and vanishes, which only
        # alarms the user. Use the low-key status line; the banner is for
        # giving up (above) and for a capture that keeps breaking off.
        _set_status("電腦音訊短暫中斷，重新連線中…")
        if fails:
            if hung and fails > 1:      # that alone took SYS_HANG each time
                watch.lost("system audio hangs", for_good=False)
            _sys_wait(stop, min(2 ** fails, 8))
            continue
        watch.dropped()
        # At once: every moment here is lost speech. Only one that broke off
        # right after starting gets a pause, not to spin.
        if ran < 1:
            _sys_wait(stop, 1)
    watch.over()


# ── The microphone's device ──

@contextmanager
def _devices():
    """Hold this while opening, closing or listing audio devices. A call into
    Core Audio can hang on a device that has just gone; others then get an
    error instead of hanging with it."""
    if not _device_lock.acquire(timeout=STOP_WAIT):
        raise RuntimeError("the audio devices are not answering")
    try:
        yield
    finally:
        _device_lock.release()


def _refresh_devices():
    """PortAudio lists the devices once, when it starts. For headphones that
    came or went since, and for the default input of now, it has to start
    again. That would pull the ground from under any open stream: not done
    while the recording's is open, and the preview of the settings is closed.
    Caller holds _devices()."""
    if _mic_stream is not None:
        return
    _close_mic_test()
    try:
        while sd._initialized:
            sd._terminate()
        sd._initialize()
    except Exception:
        log.exception("could not list the audio devices again")


def _open_mic(callback):
    """The default input, started. Whatever rate and channels the device has,
    PortAudio makes 16 kHz mono of it. Caller holds _devices()."""
    stream = sd.InputStream(
        samplerate=SAMPLE_RATE, channels=1, dtype=np.float32,
        callback=callback, blocksize=int(SAMPLE_RATE * 0.1),
    )
    try:
        stream.start()
    except Exception:
        stream.close()
        raise
    return stream


def _start_mic_test():
    """Open a mic stream so the user can see live waveform feedback. Triggers
    macOS' mic permission prompt the first time. Audio is NOT recorded: the
    callback only broadcasts level events."""
    global _mic_test_stream
    if _mic_test_stream is not None:
        return {"ok": True, "already_running": True}
    try:
        with _devices():
            _refresh_devices()
            _mic_test_stream = _open_mic(_mic_test_cb)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _close_mic_test():
    """Caller holds _devices()."""
    global _mic_test_stream
    stream, _mic_test_stream = _mic_test_stream, None
    if stream is not None:
        try:
            stream.stop()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass


def _mic_supervisor(stop: threading.Event, stream):
    """Own the recording's microphone from when /start has opened it (*stream*).
    A device that goes away (headphones out of reach, or out of battery) just
    stops calling back: open the default input of now, and fill the time in
    between with silence. Closes it when the recording ends, and only its own: when a
    device hangs, that can be after the next recording has opened another."""
    beat, quiet, tries, told, last = _mic_beat, 0.0, 0, False, time.monotonic()
    try:
        while not stop.wait(MIC_TICK):
            # When this thread was held up, so were the callbacks: that says
            # nothing about the device, and counts as two ticks at most.
            now = time.monotonic()
            passed, last = min(now - last, 2 * MIC_TICK), now
            if _mic_beat != beat:
                if tries:
                    log.info("microphone: back after %d attempts", tries)
                beat, quiet, tries = _mic_beat, 0.0, 0
                if told:
                    told = False
                    _notice("mic_lost", False)
                continue
            quiet += passed
            if tries:
                _mic_away()
            if quiet < min(MIC_QUIET * 2 ** min(tries, 5), MIC_RETRY):
                continue
            if not tries:
                log.warning("microphone: nothing from it for %.1f s, opening the default one", quiet)
                _mic_away()
            elif not told:      # a new one is open, and as quiet
                told = True
                _notice("mic_lost", True)
            quiet, tries = 0.0, tries + 1
            stream, opened = _reopen_mic(stop, stream)
            if not opened and not told and not stop.is_set():
                told = True
                _notice("mic_lost", True)
            last = time.monotonic()
    finally:
        if told:
            _notice("mic_lost", False)
        try:
            with _devices():
                _close_mic(stream, drain=not tries)     # one that is away has nothing, and may hang
        except RuntimeError as e:
            log.warning("microphone: %s", e)


def _mic_away():
    """Keep the mic's side of the recording going, with silence."""
    global _mic_gap
    with _buf_lock:
        _mic_gap = True
        if not _paused and _mic_gate_open():
            _fill_mic()


def _close_mic(stream, drain: bool = False):
    """*drain*: let it hand over what it still has. Caller holds _devices()."""
    global _mic_stream
    if stream is None:
        return
    try:
        if drain:
            stream.stop()
    except Exception as e:
        log.warning("microphone: did not stop: %s", e)
    try:
        stream.close()
    except Exception as e:
        log.warning("microphone: did not close: %s", e)
    if _mic_stream is stream:
        _mic_stream = None


def _reopen_mic(stop: threading.Event, stream):
    """Put the default input of now in place of *stream*. Returns the stream
    that is there afterwards, if any, and whether that is a new one."""
    global _mic_stream
    try:
        with _devices():
            _close_mic(stream)
            stream = None
            if stop.is_set():
                return None, False
            _refresh_devices()
            stream = _mic_stream = _open_mic(_mic_cb)
            if stop.is_set():       # it took so long that the recording is over
                _close_mic(stream)
                return None, False
        return stream, True
    except Exception as e:
        log.warning("microphone: could not be opened again: %s", e)
        return stream, False


def _mic_test_cb(indata, frames, time_info, status):
    """Mic callback used by onboarding's live-preview mode (not recording)."""
    samples = indata[:, 0]
    rms = float(min(1.0, np.sqrt(np.mean(samples ** 2)) * 12))
    _broadcast("mic_test_level", rms)


def _mic_gate_open() -> bool:
    return _sys_ready.is_set() or time.monotonic() >= _mic_gate_deadline


def _mic_cb(indata, frames, time_info, status):
    global _sys_bands, _mic_beat, _mic_gap, _mic_end
    _mic_beat += 1
    # Withhold mic until system audio is READY so mic[0] and sys[0] share a
    # wall-clock start (the ScreenCaptureKit warmup made the mic lead system by
    # ~1s, and _mix_buffers overlays by index — a constant skew that smeared
    # overlapping speech). After MIC_GATE_GRACE we record anyway: mic-only
    # fallback (sys permission denied) or an unusually slow warmup.
    if not _paused and _mic_gate_open():
        samples = indata[:, 0].copy()
        with _buf_lock:
            if _paused:
                return      # since a moment ago
            if _mic_gap:
                _mic_gap = False
                _fill_mic(len(samples))
            _mic_buf.append(samples)
            _mic_end = _buf_cut + sum(map(len, _mic_buf)), time.monotonic()
        mic, sys_ = _bands(samples), _sys_bands
        _sys_bands = (0.0, 0.0, 0.0)    # stays silent if system audio stops
        _broadcast("level", {"bands": [max(a, b) for a, b in zip(mic, sys_)],
                             "who": "sys" if sum(sys_) > sum(mic) else "mic"})


# Where the loudness of a voice sits, in Hz: body, vowels, consonants.
_BANDS = ((80, 400), (400, 1600), (1600, 5000))


def _bands(samples: np.ndarray) -> tuple[float, float, float]:
    """Loudness of 100 ms in three bands, 0 (a quiet room) to 1 (loud speech).
    Drives the wave in the recorder strip; nothing else depends on it."""
    n = len(samples)
    if n < 160:
        return (0.0, 0.0, 0.0)
    power = np.abs(np.fft.rfft(samples * np.hanning(n))) ** 2
    hz = SAMPLE_RATE / n
    out = []
    for (lo, hi), floor in zip(_BANDS, (-52, -58, -64)):
        rms = np.sqrt(power[int(lo / hz): int(hi / hz)].sum() * 2 / 0.375) / n
        out.append(float(np.clip((20 * np.log10(rms + 1e-9) - floor) / 32, 0, 1)))
    return tuple(round(v, 3) for v in out)


def _mix_buffers(sa: np.ndarray, ma: np.ndarray) -> np.ndarray:
    """Mix sys + mic, falling back to whichever is non-empty. Call it once per
    emitted chunk: each call advances the cross-chunk gain smoothing."""
    if len(sa) == 0 and len(ma) == 0:
        return np.array([], np.float32)
    if len(sa) == 0:
        return ma
    if len(ma) == 0:
        return sa
    global _mix_gain_sys, _mix_gain_mic
    # Per-stream, noise-gated loudness match so the quieter party (close-mic user
    # vs post-gain remote, or vice-versa) isn't summed near the noise floor and
    # gated out. Gain is EMA-smoothed across emitted chunks so levels don't pump.
    gs = _mix_gain_sys = _stream_gain(sa, _mix_gain_sys)
    gm = _mix_gain_mic = _stream_gain(ma, _mix_gain_mic)
    # Zero-pad to the LONGER stream (don't truncate to the shorter — that
    # silently dropped the tail of whichever stream was ahead).
    n = max(len(sa), len(ma))
    out = np.zeros(n, np.float32)
    if len(sa):
        out[: len(sa)] += sa * gs
    if len(ma):
        out[: len(ma)] += ma * gm
    # Peak-limit instead of hard clip — removes the dual-talk clipping distortion
    # np.clip introduced exactly when both parties spoke at once.
    peak = float(np.max(np.abs(out))) if n else 0.0
    if peak > 1.0:
        out /= peak
    return out


def _stream_gain(stream: np.ndarray, prev_gain: float) -> float:
    """EMA-smoothed gain bringing *stream* toward MIX_TARGET_RMS, but only when
    the stream actually contains SPEECH. An idle-but-noisy channel (typing/fan
    above the RMS floor but no voice) is left at unity so its noise isn't boosted
    up to target and smeared into the active speaker."""
    if len(stream) == 0:
        return prev_gain
    rms = float(np.sqrt(np.mean(stream ** 2)))
    if rms > 0 and _speech_seconds(_speech_frames(stream)) >= MIN_ACTIVE_SPEECH:
        target = min(MIX_TARGET_RMS / rms, MIX_GAIN_MAX)
        target = max(target, 0.25)  # don't over-attenuate a loud stream
    else:
        target = 1.0
    return prev_gain * (1 - MIX_GAIN_EMA) + target * MIX_GAIN_EMA


def _should_trigger(buf_len: int) -> tuple[bool, str]:
    """Decide whether to fire a transcription based on the merged buffer length.

    Returns (trigger, reason). Reason is 'cap', 'pause', or '' (no trigger).
    """
    chunk_samples = int(SAMPLE_RATE * CHUNK_DURATION)
    pause_samples = int(SAMPLE_RATE * PAUSE_DURATION)
    min_speech_samples = int(SAMPLE_RATE * MIN_SPEECH)

    if buf_len >= chunk_samples:
        return True, "cap"
    if buf_len >= min_speech_samples + pause_samples:
        return True, "pause-check"  # actual silence check needs the audio array
    return False, ""


class PauseDetector:
    """Decides when the speaker has stopped, over the chunk being buffered.

    check() looks only at audio it hasn't seen plus the last PAUSE_DURATION,
    so its cost doesn't grow with the buffer. Both streams are checked
    separately: noise on one can't hide speech on the other."""

    _CONTEXT = int(SAMPLE_RATE * 0.5)  # lead-in the detector needs to settle

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """Call whenever the buffers are emptied or cut."""
        self._scanned = 0
        self._heard_speech = False

    def check(self, *streams: np.ndarray) -> bool:
        """True when there was speech and the last PAUSE_DURATION has none."""
        n = max(len(s) for s in streams)
        if n - self._scanned < int(SAMPLE_RATE * VAD_PROBE_STEP):
            return False
        tail = n - int(SAMPLE_RATE * PAUSE_DURATION)
        start = max(0, min(self._scanned, tail) - self._CONTEXT)
        self._scanned = n
        tail_quiet = True
        for s in streams:
            frames = _speech_frames(s[start:])
            if _speech_seconds(frames) >= MIN_ACTIVE_SPEECH:
                self._heard_speech = True
            if _speech_seconds(frames[max(0, tail - start) // VAD_FRAME:]) >= MIN_ACTIVE_SPEECH:
                tail_quiet = False
        return self._heard_speech and tail_quiet


def _build_prompt(vocab: str) -> str:
    """Compose the Whisper conditioning prompt from chain + vocab + (zh-only)
    bilingual style demo.

    Whisper keeps the LAST ~224 tokens of the prompt and truncates the front, so
    parts are ordered lowest-value-first: chain (droppable continuity) → vocab →
    style prime LAST, so the prime — the thing that makes code-switching work —
    always survives. The whole prompt is then capped at PROMPT_MAX_CHARS.

    The bilingual prime only goes in when language is forced zh — under auto it
    would bias the decoder toward Chinese tokens and turn pure-English chunks
    into garbled CJK. Under forced en it's irrelevant."""
    parts: list[str] = []
    if _prompt_chain:
        # Carry recent transcript for cross-chunk continuity (recurring proper
        # nouns, ongoing topic). _is_repetition_loop / _has_runaway_repeat gate
        # the chain, so a longer window doesn't reintroduce loops.
        chain = " ".join(_prompt_chain)[-PROMPT_CHAIN_CHARS:]
        parts.append(chain)
    if vocab:
        parts.append(vocab)
    if _spoken == "zh":
        parts.append(_BILINGUAL_PROMPT)
    prompt = " ".join(parts).strip()
    if len(prompt) > PROMPT_MAX_CHARS:
        # Keep the TAIL (prime + vocab survive; oldest chain drops first).
        prompt = prompt[-PROMPT_MAX_CHARS:]
    if os.environ.get("MT_DEBUG_PROMPT"):
        print(f"DEBUG prompt len={len(prompt)} chars", file=sys.stderr)
    return prompt


def _update_prompt_chain(text: str):
    """Append the latest transcript to the prompt chain, keeping the most recent
    PROMPT_CHAIN_KEEP segments. _build_prompt char-caps the assembled chain, and
    the repetition-loop guards suppress chaining of looped chunks, so a couple of
    segments is safe and preserves more cross-chunk continuity than just one."""
    if not text:
        return
    _prompt_chain.append(text)
    del _prompt_chain[:-PROMPT_CHAIN_KEEP]


_SENT_SPLIT_RE = re.compile(r'(?<=[。\.!?！？])\s*')
# Clause-level split — ALSO breaks on commas. Whisper's zh repetition loops are
# usually comma-separated run-ons with no sentence-ending punctuation
# ("…用途,…用途,…用途,"), so the sentence splitter saw them as ONE sentence and
# the repetition guards missed them entirely. Used by the repetition detectors.
# A run of marks ("...") ends one clause, not three empty ones.
_CLAUSE_SPLIT_RE = re.compile(r'(?<=[。\.!?！？,，、;；])(?![。\.!?！？,，、;；])\s*')
_CLAUSE_PUNCT = "。.!?！？,，、;；:：…「」\"' \t"


def _norm_clause(c: str) -> str:
    """Normalize a clause for repetition comparison: lowercase + strip
    surrounding punctuation/space, so "…用途," and "…用途" (Whisper punctuates
    inconsistently) compare equal."""
    return c.strip().strip(_CLAUSE_PUNCT).lower()

# Hallucinated dialogue labels Whisper emits during fast turn-taking
# ("余婷:", "Brad:", "OK，余婷：先講…"). Matches 1-4 CJK chars OR
# 1-12 latin chars followed by full-width / half-width colon, at sentence
# boundaries only (lookbehind on whitespace / punctuation / start).
_SPEAKER_LABEL_RE = re.compile(
    r'(?:^|(?<=[\s。\.\?\!,，、;；]))'
    r'(?:[一-鿿]{1,4}|[A-Za-z][A-Za-z\s]{0,11})[：:]\s*'
)
# Whisper non-speech markers: "*Piano*", "*Music*", "[Music]", "[Applause]".
# These never come from real meeting audio in our use case.
_NONSPEECH_MARK_RE = re.compile(r'\*[A-Za-z][A-Za-z\s]*\*|\[[A-Za-z][A-Za-z\s]*\]')
_CJK_RE = re.compile(r'[一-鿿]')

# CJK ideographs + kana + CJK/full-width punctuation. A forced-English session
# should never contain these — Whisper drifts into them on low-confidence audio
# (silence → 字幕/subtitle boilerplate), and once such a chunk leaks into the
# prompt chain it snowballs the rest of the meeting into Chinese gibberish.
_CJK_KANA_PUNCT_RE = re.compile(
    "[　-〿"   # CJK symbols & punctuation（、。「」etc.）
    "぀-ヿ"    # hiragana + katakana
    "一-鿿"    # CJK ideographs
    "＀-￯]+"  # full-width forms
)

# Stock Whisper "silence filler" phrases — what it emits on quiet/ambiguous
# audio under a zh lock instead of nothing. Normalised (lowercase, letters +
# spaces only). Used to drop ONLY these, so a real English sentence in a
# code-switching meeting ("let me share my screen") survives the zh lock.
_EN_HALLUCINATION = frozenset({
    "thank you", "thank you very much", "thank you so much", "thanks",
    "thanks for watching", "thank you for watching", "thanks for watching everyone",
    "please subscribe", "subscribe to my channel", "see you next time",
    "see you in the next video", "bye", "bye bye", "you", "the end",
    "im not sure", "i dont know", "okay", "ok", "mm", "mmm", "hmm", "yeah",
})
# Unambiguous YouTube/video boilerplate — never a real meeting utterance, so
# safe to drop in ANY mode even as a lone chunk. The rest of _EN_HALLUCINATION
# ("thank you", "ok", "i dont know", "yeah"…) are also REAL meeting utterances,
# so they're only dropped under the zh lock (bare English is itself suspicious
# there) or when the whole chunk is multiple filler sentences (a hallucinated
# run). A deliberate standalone "OK." / "Yeah." in en/auto survives.
_EN_FILLER_PHRASES = frozenset({
    "thanks for watching", "thank you for watching", "thanks for watching everyone",
    "please subscribe", "subscribe to my channel", "see you next time",
    "see you in the next video", "the end",
})


def _normalize_en(text: str) -> str:
    """Lowercase, strip to letters + single spaces — for matching against the
    boilerplate set regardless of punctuation/casing. Chinese and Japanese stay:
    without them "這樣就 OK" would read as a bare "ok" and be dropped."""
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z぀-ヿ一-鿿\s]', ' ', text.lower())).strip()


# Chinese / Japanese "silence filler" hallucinations Whisper emits on quiet or
# off-script audio — the zh/jp analogue of _EN_HALLUCINATION. These are almost
# always run-ons with NO sentence punctuation, so they're matched by normalized
# substring (not per-sentence). Both Traditional and Simplified variants, since
# Whisper may emit either. Seeded with near-zero-collision boilerplate.
_ZH_HALLUCINATION = frozenset({
    "請不吝點贊訂閱轉發打賞支持明鏡與點點欄目", "请不吝点赞订阅转发打赏支持明镜与点点栏目",
    "明鏡與點點欄目", "明镜与点点栏目", "明鏡新聞", "明镜新闻",
    "請訂閱我的頻道", "请订阅我的频道", "記得訂閱", "记得订阅",
    "請訂閱按贊", "请订阅按赞", "點贊訂閱", "点赞订阅",
    "謝謝大家收看", "谢谢大家收看", "謝謝觀看", "谢谢观看", "謝謝你的觀看", "谢谢你的观看",
    "字幕by", "字幕志願者", "字幕志愿者", "由社群提供的字幕", "由社区提供的字幕",
    "ご視聴ありがとうございました", "本字幕由",
})
# Drop a chunk as a zh/jp hallucination only when the boilerplate DOMINATES the
# normalized text by at least this fraction — a meeting that merely mentions
# "字幕" or "訂閱" in a longer sentence is kept.
_ZH_HALLUCINATION_COVERAGE = 0.6
# Subtitle credits ("字幕by索兰娅", "中文字幕志愿者 李宗盛"): any name can follow.
# Only when that is the whole text, so speech after it, or about subtitles, is
# kept. "會議中文字幕" is Whisper finishing our own prompt, not a credit.
_SUBTITLE_CREDIT_RE = re.compile(
    r'(?:中文|繁體中文|简体中文|簡體中文)?字幕\s*(?:by|志願者|志愿者)\s*[:：]?\s*\S{0,6}'
    r'|[我本]?(?:會議|会议)中文字幕[。.]?', re.IGNORECASE)


def _normalize_zh(text: str) -> str:
    """Strip to CJK ideographs + kana + latin + digits (drop all whitespace and
    punctuation) so the run-on boilerplate phrases match regardless of how
    Whisper punctuated them."""
    return re.sub(r'[^぀-ヿ一-鿿A-Za-z0-9]', '', text)


def _strip_speaker_labels(text: str) -> str:
    """Strip hallucinated speaker labels before feeding to prompt chain.

    Whisper occasionally prepends dialogue labels for fast turn-taking
    sections. Once the format leaks into the chain, the decoder copies it
    forward and attributes everything to the same name. Stripping at the
    chain boundary breaks the propagation without altering what the user
    sees in the transcript."""
    return _SPEAKER_LABEL_RE.sub('', text).strip()


# Display-safe speaker-label stripper. The chain stripper above is aggressive
# (fine — the chain is never shown). For the VISIBLE transcript we must not eat
# legitimate openers ("ETA:", "結論:", "11:30"), so this is tighter: only a
# name-like token (single Capitalized Latin word, or 2-4 CJK chars) followed by a
# colon and real text, and never an allowlisted meeting opener.
_LABEL_ALLOWLIST = frozenset({
    "eta", "etd", "ata", "atd", "hbl", "mbl", "ok", "note", "action", "actions",
    "decision", "todo", "re", "ps", "fyi", "q", "a", "ref", "po", "so", "inv",
    "結論", "重點", "行動", "決議", "決定", "摘要", "總結", "待辦", "問題",
    "回覆", "補充", "提醒", "註", "例", "附註", "備註", "結語",
})
_DISPLAY_LABEL_RE = re.compile(
    r'(?:^|(?<=[\s。\.\?\!,，、;；]))'
    r'(?P<lbl>[A-Z][A-Za-z]{1,11}|[一-鿿]{2,4})[：:](?=\s*\S)'
)


def _strip_display_labels(text: str) -> str:
    """Strip hallucinated speaker-name prefixes from the VISIBLE transcript,
    while preserving real openers via _LABEL_ALLOWLIST."""
    def _repl(m):
        lbl = m.group("lbl")
        if lbl.lower() in _LABEL_ALLOWLIST or lbl in _LABEL_ALLOWLIST:
            return m.group(0)
        return ""
    return _DISPLAY_LABEL_RE.sub(_repl, text).strip()


def _drop_hallucinations(text: str, language: str) -> str:
    """Filter Whisper hallucinations that survived the audio gates.

    Two patterns covered:
      1. Non-speech markers (``*Piano*``, ``[Music]``) — always dropped.
      2. Under ``language="zh"`` lock, a chunk with NO Chinese characters is
         suspicious — but only dropped when every sentence is a known stock
         filler phrase ("thank you", "thanks for watching", …). A genuine
         English sentence in a code-switching meeting is kept. Auto / en
         modes are left alone entirely."""
    text = _NONSPEECH_MARK_RE.sub('', text).strip()
    if not text:
        return ""

    # (A) English stock-filler drop — runs in EVERY mode now (was zh-only, hence
    # a no-op under the default). Under the zh lock, or when the whole chunk is a
    # run of filler sentences, the full ambiguous set drops; in en/auto a single
    # sentence only drops if it's unambiguous video boilerplate — so a real lone
    # "OK." / "I don't know." survives.
    sents = [s for s in _SENT_SPLIT_RE.split(text) if s.strip()] or [text]
    if (language == "zh" or len(sents) > 1) and all(_normalize_en(s) in _EN_HALLUCINATION for s in sents):
        return ""
    if _is_boilerplate(text):
        return ""
    return _strip_cjk_drift(text) if language == "en" else text


def _is_boilerplate(text: str) -> bool:
    """Is all of *text* something Whisper says about videos and nobody says in
    a meeting? Safe to ask about any piece of text, however short."""
    sents = [s for s in _SENT_SPLIT_RE.split(text) if s.strip()] or [text]
    if all(_normalize_en(s) in _EN_FILLER_PHRASES for s in sents):
        return True

    if _SUBTITLE_CREDIT_RE.fullmatch(text):
        return True

    # (B) Chinese/Japanese boilerplate — match the normalized WHOLE text (these
    # are punctuation-free run-ons). Drop only when the boilerplate dominates the
    # chunk (>= coverage), so a passing mention of 字幕/訂閱 in a real sentence
    # is kept. Runs in every mode for the same anti-snowball reason as (C).
    norm = _normalize_zh(text)
    return bool(norm) and any(h in norm and len(h) >= _ZH_HALLUCINATION_COVERAGE * len(norm)
                              for h in _ZH_HALLUCINATION)


def _strip_cjk_drift(text: str) -> str:
    """(C) Forced-English but CJK/kana appeared → Whisper drift / hallucination.
    Strip those runs; keep any real English, drop an all-CJK segment. This also
    keeps the prompt chain clean, which is what stops a single hallucinated
    chunk from snowballing the rest of the session."""
    if not _CJK_KANA_PUNCT_RE.search(text):
        return text
    stripped = re.sub(r'\s+', ' ', _CJK_KANA_PUNCT_RE.sub(' ', text)).strip()
    return stripped if re.search(r'[A-Za-z]', stripped) else ""


def _trim_repetition(text: str, max_repeat: int = 2) -> str:
    """Trim consecutive sentence-level repetitions in *text*.

    Whisper's repetition-loop failure mode emits the same phrase N times in a
    row when it loses confidence (often primed by a prompt token). This keeps
    at most ``max_repeat`` consecutive copies of each clause. Splits on clauses
    (commas too), since zh loops are comma-separated with no sentence enders.
    """
    parts = [p for p in _CLAUSE_SPLIT_RE.split(text) if p.strip()]
    if len(parts) < 2:
        return text
    out: list[str] = []
    prev = None
    count = 0
    trimmed = False
    for p in parts:
        norm = _norm_clause(p)
        if norm == prev:
            count += 1
            if count > max_repeat:
                trimmed = True
                continue
        else:
            prev = norm
            count = 1
        out.append(p)
    if not trimmed:
        return text  # nothing repeated → leave original formatting untouched
    return ' '.join(out)


def _is_repetition_loop(text: str) -> bool:
    """True if *text* contains 3+ consecutive identical clauses (the signature
    of a Whisper repetition loop). Used to suppress prompt-chain propagation so
    the next chunk isn't primed with poisonous context."""
    parts = [_norm_clause(p) for p in _CLAUSE_SPLIT_RE.split(text) if p.strip()]
    if len(parts) < 3:
        return False
    prev, count = None, 0
    for p in parts:
        if p == prev:
            count += 1
            if count >= 3:
                return True
        else:
            prev, count = p, 1
    return False


def _is_loop_hallucination(text: str) -> bool:
    """True when ONE substantial clause dominates the chunk and repeats 3+ times
    — the signature of a pure repetition-loop hallucination (e.g. the classic
    "…用途,…用途,…用途,…用途,…用途" on near-silent audio). Such a chunk is dropped
    wholesale, unlike an emphatic real repeat ("對對對"), which is short and is
    handled by _collapse_runs instead."""
    clauses = [_norm_clause(c) for c in _CLAUSE_SPLIT_RE.split(text) if _norm_clause(c)]
    if len(clauses) < 3:
        return False
    top, n = Counter(clauses).most_common(1)[0]
    return len(top) >= 6 and n >= 3 and n / len(clauses) >= 0.5


# A unit (≤30 chars) repeated 3+ times in a row, tolerating zh/en separators
# between copies. Catches no-separator loops and longer Chinese phrase loops
# (the 12-char cap missed "我們可以更快地了解它們的用途"-length units).
_RUN_REPEAT_RE = re.compile(r'(.{1,30}?)(?:[，、,。.!?！？\s]*\1){2,}')


def _collapse_runs(text: str) -> str:
    """Collapse a consecutively-repeated unit down to 2 copies (matching the
    sentence-level max_repeat=2 semantics). Latin units are rejoined with a
    space (so "you know you know you know" → "you know you know", not glued);
    CJK units join with no separator ("好的好的好的好的" → "好的好的"). A lone
    repeated single digit/letter ("5 5 5") is left alone — too likely real, and
    so are punctuation marks ("...")."""
    def _repl(m):
        unit = m.group(1)
        bare = unit.strip()
        if not re.search(r'\w', bare):
            return m.group(0)
        if len(bare) <= 1 and re.match(r'[A-Za-z0-9]$', bare):
            return m.group(0)  # don't collapse "5 5 5" / "a a a"
        sep = ' ' if (re.search(r'[A-Za-z]', unit) and not _CJK_RE.search(unit)) else ''
        return unit + sep + unit
    return _RUN_REPEAT_RE.sub(_repl, text)


def _has_runaway_repeat(text: str) -> bool:
    """True if *text* contains a phrase repeated 3+ times in a row, or anything
    shorter 6+ times (the punctuation-independent analogue of
    _is_repetition_loop). Such a chunk gets one line, one speaker and no place
    in the prompt chain, so what people really say must not count: "對對對",
    "thank you, thank you, thank you", "1000", or a trailing "..."."""
    for m in _RUN_REPEAT_RE.finditer(text):
        unit = re.sub(r'\W|_', '', m.group(1))
        if not unit or unit.isdigit():
            continue
        copies = len(re.sub(r'\W|_', '', m.group(0))) // len(unit)
        if copies >= 6 or sum(2 if _CJK_RE.match(c) else 1 for c in unit) >= 10:
            return True
    return False


def _dedup_boundary(text: str, from_cap: bool = True) -> str:
    """Drop the leading slice of *text* that repeats the tail of the previous
    transcript line.

    Only meaningful after a hard-'cap' cut, which keeps a 1s audio OVERLAP that
    gets transcribed twice and echoes a phrase at the seam. A silence ('pause')
    cut keeps no overlap, so any boundary match there is a genuine restatement —
    skip dedup entirely (from_cap=False) to avoid clipping legitimately repeated
    phrasing ("好的好的", "對對對"). We find the longest suffix of the previous
    line that is a prefix of this one (char-level, so it works for spaceless
    Chinese too) and strip it. Requires a 5-char match (8 for all-CJK runs, which
    collide more easily) so we don't clip incidental shared openers like "我覺得"."""
    if not from_cap or not _lines or not text.strip():
        return text
    prev_body = (_lines[-1].get("text") or "").strip()
    if not prev_body:
        return text
    cur = text.lstrip()
    tail = prev_body[-60:]                 # bounded search window
    maxk = min(len(tail), len(cur))
    for k in range(maxk, 4, -1):           # require >= 5 overlapping chars
        match = tail[-k:]
        if match.lower() == cur[:k].lower():
            # A pure-CJK overlap collides more easily (no word boundaries); demand
            # a longer match before trusting it's a real seam echo.
            if k < 8 and _CJK_RE.search(match) and not re.search(r'[A-Za-z0-9]', match):
                continue
            return cur[k:].lstrip()
    return text


def _best_cut_index(audio: np.ndarray) -> Optional[int]:
    """For a hard-cap cut, find a low-energy 100ms frame within the last ~2s to
    cut at (an inter-word gap) rather than slicing mid-word at the raw 25s mark.
    Returns a sample index, or None to fall back to the overlap-retain cut."""
    frame = int(SAMPLE_RATE * 0.1)
    window = int(SAMPLE_RATE * 2.0)
    if len(audio) < window + frame:
        return None
    region = audio[-window:]
    nf = len(region) // frame
    if nf < 2:
        return None
    frames = region[: nf * frame].reshape(nf, frame)
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    qi = int(np.argmin(rms))
    cut = (len(audio) - window) + qi * frame
    if cut <= 0 or cut >= len(audio) - frame:
        return None
    return cut


def _queue_chunk(mixed: np.ndarray, reason: str, drop_label: str, started: float,
                 info: Optional[ChunkInfo] = None):
    """Enqueue (audio, reason, *started* = epoch time of its first sample,
    *info*); on a full queue, drop but leave a PERSISTENT, timestamped gap
    marker in the transcript (not just a 0.3s status flash) so the lost span is
    locatable and survives into the saved file."""
    if info:
        info.session.expect(1)
    try:
        _transcribe_queue.put((mixed, reason, started, info), timeout=2)
    except queue.Full:
        if info:
            info.session.expect(-1)
        secs = max(1, round(len(mixed) / SAMPLE_RATE))
        print(f"WARN: transcribe queue full, dropping {drop_label} (~{secs}s)", file=sys.stderr)
        where = {} if info is None else {
            "start": info.offset, "end": info.offset + len(mixed) / SAMPLE_RATE,
            "meeting": info.session.meeting}
        _append_line(f"⚠ 略過約 {secs} 秒音訊：轉錄跟不上錄音速度", tag="dropped",
                     ts=_clock(started), **where)
        _set_status("⚠ 轉錄跟不上速度，跳過一段")


def _drop_front(buf: list[np.ndarray], n: int) -> None:
    """Remove the first *n* samples of a list of blocks. Caller holds _buf_lock."""
    while n > 0 and buf:
        if len(buf[0]) > n:
            buf[0] = buf[0][n:]
            return
        n -= len(buf.pop(0))


# Streams this close in length are in step; the difference is callback timing.
STREAM_JITTER = int(SAMPLE_RATE * 0.3)


def _chunk_worker(api_key: str, session: Optional[Session] = None):
    track = session.track if session else RecordingTrack()
    try:
        _cut_chunks(session, track)
        # Final flush after /stop sets _recording=False.
        _flush_pending_audio(session, track)
    finally:
        track.close()


def _cut_chunks(session: Optional[Session], track: RecordingTrack):
    """Silence-aware chunk loop (approach inspired by lazy-take-notes).

    Triggers on either CHUNK_DURATION (hard cap) or PAUSE_DURATION of tail
    silence (natural sentence boundary). Pushes chunks to `_transcribe_queue`
    rather than spawning per-chunk threads — the consumer thread drains the
    queue serially. Also puts the audio on disk as it comes in (track.keep).
    """
    global _buf_cut, _sys_owed, _sys_short
    overlap_samples = int(SAMPLE_RATE * OVERLAP)
    _prompt_chain.clear()
    last_pause_state = False
    pause = PauseDetector()

    while _recording:
        time.sleep(CHUNK_POLL)
        if _paused:
            # Edge: just entered pause → flush whatever's in the buffer so
            # audio below the trigger threshold isn't lost. Done by the
            # worker (not a separate thread) so it can't race the trigger.
            if not last_pause_state:
                _flush_pending_audio(session, track)
                track.paused()
                pause.reset()
            last_pause_state = True
            continue
        last_pause_state = False

        # Only the snapshot and the removal at the end hold _buf_lock. The mic
        # callback needs it every 100 ms, and speech detection on a full chunk
        # takes about that long. Safe because during a session the callbacks
        # only append and only this thread removes: the snapshot stays the
        # front of the buffers.
        with _buf_lock:
            sys_blocks, mic_blocks = list(_sys_buf), list(_mic_buf)
            aligns = _sys_aligns, _mic_aligns
        now = time.time()
        track.keep(sys_blocks, mic_blocks, now)
        # The longer stream: when system audio stops for good it can leave a
        # short remainder behind, and going by that alone would hold back
        # everything the mic records until /stop.
        buf_len = max(sum(map(len, sys_blocks)), sum(map(len, mic_blocks)))
        trigger, reason = _should_trigger(buf_len)
        if not trigger:
            continue

        sa = np.concatenate(sys_blocks) if sys_blocks else np.array([], np.float32)
        ma = np.concatenate(mic_blocks) if mic_blocks else np.array([], np.float32)
        if reason == "pause-check" and not pause.check(sa, ma):
            continue
        pause.reset()
        started = now - buf_len / SAMPLE_RATE

        # Both streams are always cut at the same moment, or they would drift
        # apart by a callback's worth of audio per chunk, and the timeline with
        # them. What the longer one has beyond that is the end of a pause and
        # goes into the next chunk. A stream that has fallen far behind has
        # stalled: then the longer one decides alone.
        short, buf_len = sorted((len(sa), len(ma)))
        if 0 < buf_len - short <= STREAM_JITTER:
            sa, ma, buf_len = sa[:short], ma[:short], short

        # We're emitting a chunk — build the mix once, advancing the EMA gains
        # exactly once per emitted chunk (not per poll).
        mixed = _mix_buffers(sa, ma)
        if reason == "pause-check":
            # Sentence ended — take everything. A stale-speech tail would
            # prime a phantom silent chunk and Whisper would hallucinate.
            used = buf_len
            reason = "pause"
        else:  # 'cap' — continuous speech hit the hard cap.
            cut = _best_cut_index(mixed)
            if cut is not None:
                # Cut at an inter-word gap and carry the remainder forward
                # (no overlap → no seam echo → no dedup needed downstream).
                mixed = mixed[:cut]
                used = cut
                reason = "cap-clean"
            else:
                # No good gap — keep a 1s overlap tail for context; the seam
                # echo is stripped downstream by _dedup_boundary (from_cap).
                used = buf_len - overlap_samples
                reason = "cap"
        with _buf_lock:
            # A stalled stream gives up only what it had: anything it received
            # since the snapshot is new. Unless it reconnected meanwhile and
            # was filled up to the other, including the part removed here.
            # A capture that is away sends all of the time later: its side is
            # cut in full, and what isn't there yet is taken off that.
            have = sum(map(len, _sys_buf))
            if _sys_aligns != aligns[0]:
                _drop_front(_sys_buf, used)
                _sys_owed = _sys_short = 0
            elif _sys_away():
                _drop_front(_sys_buf, used)
                _sys_owed += max(0, used - have)
            else:       # its clock is a little slow, and it never sends that; or it has just broken off
                _sys_short += max(0, used - have)
                _drop_front(_sys_buf, min(used, len(sa)))
            _drop_front(_mic_buf, used if _mic_aligns != aligns[1] else min(used, len(ma)))
            _buf_cut += used
        offset = track.origin / SAMPLE_RATE
        track.advance(used)

        n = len(mixed)
        _queue_chunk(mixed, reason, "chunk", started,
                     ChunkInfo(session, offset, ma[:n], sa[:n], _language, _backend) if session else None)
        _broadcast("queue", _transcribe_queue.qsize())


def _transcribe_consumer(api_key: str):
    """Single consumer that drains `_transcribe_queue` serially. Lives for
    the full recording session — bounded so Groq slowness / local CPU
    contention can't spawn unbounded threads. If the next recording starts
    before it is through, it goes on into that one (see route_start).

    Exits only when /stop sets `_consumer_should_exit` AND the queue has been
    fully drained. /stop sets that flag after joining the chunk worker, so the
    worker's final flush is already enqueued and gets transcribed here before
    we quit — the trailing segment of a meeting is never dropped."""
    while True:
        try:
            item = _transcribe_queue.get(timeout=0.5)
        except queue.Empty:
            if _consumer_should_exit.is_set():
                break
            continue
        audio, reason, started, info = item
        try:
            if info is None or _library.exists(info.session.meeting["id"]):
                _transcribe(audio, _session_key or api_key, reason, started, info)
            _broadcast("queue", _transcribe_queue.qsize())
        except Exception as e:
            print(f"transcribe failed: {e}", file=sys.stderr)
        finally:
            _transcribe_queue.task_done()
            if info:
                info.session.expect(-1)


def _translate_text(text: str, api_key: str) -> str:
    """Translate *text* (English) to Traditional Chinese via a Groq chat model.

    Conditioned with the user's vocab so proper nouns survive. Kept to a single
    sentence/segment per call — no chat history — to stay fast and stateless."""
    sys_prompt = (
        "你是專業的會議口譯。把使用者輸入的英文逐字稿翻成自然、口語的台灣繁體中文。"
        "規則:只輸出譯文本身,不要任何解釋、引號或前綴;"
        "保留專有名詞、產品名、人名、英文縮寫(如 ETA、HBL、AMS)原樣不譯;"
        "若輸入本來就是中文,原樣輸出。"
    )
    numbered = "\n" in text   # several lines at once, see _translate_lines
    if numbered:
        sys_prompt += "輸入是以 [1]、[2] 編號的多行,逐行翻譯,保留相同的編號與行數。"
    vocab = load_vocab()
    if vocab:
        sys_prompt += f" 參考{vocab}"
    # Give the translator the previous 1-2 source lines as context (NOT to be
    # translated) so pronouns / continuations resolve across chunk boundaries.
    prev = [c for c in _translate_ctx if c.strip()]
    if prev:
        sys_prompt += " 前文(僅供理解上下文,不要翻譯這段):" + " ".join(prev)
    # with_raw_response so we can read the rate-limit headers (remaining quota)
    # alongside the parsed body.
    raw = Groq(api_key=api_key).chat.completions.with_raw_response.create(
        model=TRANSLATE_MODEL,
        messages=[
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": text},
        ],
        temperature=0.2,
        max_tokens=2048 if numbered else 512,
        reasoning_effort="low",
        include_reasoning=False,
    )
    _update_translate_usage(raw.headers)
    chat = raw.parse()
    _translate_ctx.append(re.sub(r'^\[\d+\] ', '', text, flags=re.M) if numbered else text)  # rolling source context for the next line
    return (chat.choices[0].message.content or "").strip()


def _update_translate_usage(headers, exhausted: bool = False):
    """Snapshot Groq's per-day request quota from response headers and push it
    to the UI. x-ratelimit-remaining-requests is the per-day window."""
    try:
        limit = int(headers.get("x-ratelimit-limit-requests") or 0)
        remaining = int(headers.get("x-ratelimit-remaining-requests") or 0)
    except (TypeError, ValueError):
        limit = remaining = 0
    if limit:
        _translate_usage.update({
            "limit": limit,
            "remaining": remaining,
            "used": max(0, limit - remaining),
            "reset": headers.get("x-ratelimit-reset-requests") or "",
        })
    _translate_usage["exhausted"] = exhausted
    if exhausted:
        _translate_usage["remaining"] = 0
    _broadcast("translate_usage", dict(_translate_usage))


TRANSLATE_FAILED = "⚠ 翻譯失敗"


def _maybe_translate(text: str, api_key: str) -> str:
    """Return the EN→ZH translation of *text* when the toggle is on, else "".

    Translation always uses Groq (needs the API key) regardless of the ASR
    backend. Skips text that is already Chinese with no Latin letters. On
    failure returns a visible marker rather than dropping the line."""
    if not _translate_enabled or not api_key:
        return ""
    if _CJK_RE.search(text) and not re.search(r'[A-Za-z]', text):
        return ""
    try:
        return _translate_text(text, api_key)
    except Exception as e:
        # 429 = quota hit. Flag it so the UI shows "額度用盡 · reset in …".
        if getattr(e, "status_code", None) == 429:
            try:
                _update_translate_usage(e.response.headers, exhausted=True)
            except Exception:
                _translate_usage["exhausted"] = True
                _broadcast("translate_usage", dict(_translate_usage))
        print(f"translate failed: {e}", file=sys.stderr)
        return TRANSLATE_FAILED


# Lines per translation request. Splitting a chunk by speaker must not multiply
# the requests: the free tier counts those per day.
TRANSLATE_BATCH = 12


def _translate_lines(texts: list[str], api_key: str) -> list[str]:
    """_maybe_translate for several lines, in as few requests as possible."""
    out = [""] * len(texts)
    if not _translate_enabled or not api_key:
        return out
    todo = [i for i, t in enumerate(texts)
            if t.strip() and not (_CJK_RE.search(t) and not re.search(r'[A-Za-z]', t))]
    for at in range(0, len(todo), TRANSLATE_BATCH):
        batch = todo[at: at + TRANSLATE_BATCH]
        if len(batch) > 1:
            joined = "\n".join(f"[{n}] {' '.join(texts[i].split())}" for n, i in enumerate(batch, 1))
            tr = _maybe_translate(joined, api_key)
            parts = re.findall(r'^\s*\[(\d+)\]\s*(.*?)\s*$', tr, re.M)
            if [int(n) for n, _ in parts] == list(range(1, len(batch) + 1)):
                for i, (_, t) in zip(batch, parts):
                    out[i] = t
                continue
            if tr == TRANSLATE_FAILED:   # asking line by line would fail as well
                for i in batch:
                    out[i] = tr
                continue
        for i in batch:                  # one line, or the numbering came back wrong
            out[i] = _maybe_translate(texts[i], api_key)
    return out


def _clock(epoch: float) -> str:
    return datetime.fromtimestamp(epoch).strftime("%H:%M:%S")


_KANA_RE = re.compile(r'[぀-ヿ]')


def _to_traditional(text: str) -> str:
    """Whisper has one "Chinese" and now and then writes a phrase in simplified
    characters. Only a phrase with a character that Traditional Chinese doesn't
    have (not in Big5) is converted, by macOS, which knows words ("头发" → 頭髮,
    "公里" stays). Japanese is left alone."""
    def simplified(c: str) -> bool:
        return '一' <= c <= '鿿' and not c.encode("cp950", "ignore")

    if not any(map(simplified, text)) or _KANA_RE.search(text):
        return text
    try:
        from Foundation import NSString
        parts = re.split(r'([\s。.!?！？,，、;；]+)', text)
        for i, part in enumerate(parts):
            if any(map(simplified, part)):
                now = NSString.stringWithString_(part).stringByApplyingTransform_reverse_("Hans-Hant", False)
                parts[i] = str(now or part).replace("啓", "啟")
        return "".join(parts)
    except Exception:
        log.exception("could not convert to traditional characters")
        return text


def _tidy(text: str, from_cap: bool = False) -> str:
    """Clean-up of one line of live transcript: traditional characters,
    then punctuation-free repetition loops, sentence-level trim, boundary dedup
    (only on a 'cap' seam), invented speaker names and the user's corrections."""
    text = _dedup_boundary(_trim_repetition(_collapse_runs(_to_traditional(text))), from_cap=from_cap)
    return apply_vocab_corrections(_strip_display_labels(text)).strip()


def _by_speaker(tr: Transcript, act: Optional[speakers.Activity]) -> list[speakers.Segment]:
    """The transcript as one segment per stretch of the same source."""
    segs = speakers.label(tr.segments, act) if act is not None else list(tr.segments)
    out: list[speakers.Segment] = []
    for seg in segs:
        if out and seg.source == out[-1].source:
            out[-1] = speakers.Segment(out[-1].start, seg.end, out[-1].text + tr.joiner + seg.text, seg.source)
        else:
            out.append(seg)
    return out


def _speech_start(frames: np.ndarray, start: float, end: float) -> float:
    """When speech begins between two times (seconds); *start* if it never does."""
    a = int(start * SAMPLE_RATE / VAD_FRAME)
    hits = np.flatnonzero(frames[a: max(a + 1, int(np.ceil(end * SAMPLE_RATE / VAD_FRAME)))])
    return max(start, (a + int(hits[0])) * VAD_FRAME / SAMPLE_RATE) if len(hits) else start


def _speech_end(frames: np.ndarray, start: float, end: float) -> float:
    a = int(start * SAMPLE_RATE / VAD_FRAME)
    hits = np.flatnonzero(frames[a: max(a + 1, int(np.ceil(end * SAMPLE_RATE / VAD_FRAME)))])
    return min(end, (a + int(hits[-1]) + 1) * VAD_FRAME / SAMPLE_RATE) if len(hits) else end


def _hear(info: Optional[ChunkInfo]) -> Optional[speakers.Activity]:
    """Who talks when in this chunk, from its two separate streams. Labels are
    an extra: if this fails, the text goes on without them."""
    if info is None:
        return None
    m, lab = info.session.meeting, info.session.labeler
    try:
        was = meetings.in_person(m)
        act = lab.analyse(info.mic, info.sys)
        m["sys_speech"] = round(lab.sys_speech, 2)
        if meetings.in_person(m) != was:
            _broadcast_meeting(m)
        return act
    except Exception:
        log.exception("could not tell the speakers apart")
        return None


# Language of the chunk being transcribed. Only _transcribe sets it, and only the
# one consumer thread is ever in there. Not _language: that is for what is being
# recorded, or for the next recording, while the last chunks still wait.
_spoken = "zh"


def _transcribe(audio: np.ndarray, api_key: str, reason: str, started: float,
                info: Optional[ChunkInfo] = None):
    """Transcribe *audio*, dispatching to cloud (Groq) or local (whisper.cpp)
    as the chunk says, or else `_backend`. *reason* is the chunk cut type ('cap' keeps a seam
    overlap → boundary dedup runs; everything else has no seam). *started* is
    the epoch time of the first sample; a line is stamped with the moment
    speech begins, not with when its transcription happens to run. A chunk
    becomes one line, or several when the speaker changes in it."""
    global _transcribing, _spoken

    _spoken = info and info.language or _language
    act = _hear(info)
    # Whisper makes text up when there is nothing to transcribe (it can even
    # print its own prompt), so a chunk without speech is never sent.
    frames = _speech_frames(audio)
    speech = _speech_seconds(frames)
    if speech < MIN_ACTIVE_SPEECH:
        # A trace of speech: leave a faint hint instead of saying nothing.
        if speech > 0 and _recording:
            _set_status("偵測到微弱聲音，未轉錄")
        else:
            _restore_idle_status()
        return

    meeting = info.session.meeting if info else None
    offset = info.offset if info else 0.0
    seconds = len(audio) / SAMPLE_RATE

    def _add(text: str, start: float, end: float, source: str = "", **kw):
        if meeting and _without_system_audio(meeting, offset + start):
            source = speakers.UNKNOWN
        _append_line(text, ts=_clock(started + start), start=offset + start, end=offset + end,
                     source=source, meeting=meeting, **kw)

    _transcribing = True
    _broadcast("transcribing", True)
    _set_status("轉錄中…")

    vocab = load_vocab()
    prompt = _build_prompt(vocab)

    try:
        if (info and info.backend or _backend) == "local":
            tr = _transcribe_local(audio, prompt)
        else:
            tr = _transcribe_cloud(audio, api_key, prompt)

        # Whether there is anything real in the chunk is judged on all of it,
        # before it is split: a short answer that would look like a stock
        # phrase on its own ("OK.") is fine inside a conversation.
        text = _drop_hallucinations((tr.text or "").strip(), _spoken)
        if text and _is_loop_hallucination(text):
            # The whole chunk is a repetition-loop hallucination (e.g. the
            # classic "…用途,…用途,…用途" on near-silent audio). Drop it entirely
            # and do NOT chain it — showing even a trimmed version is noise, and
            # chaining it snowballs the rest of the session.
            text = ""
        if text:
            looped = _is_repetition_loop(_collapse_runs(text)) or _has_runaway_repeat(text)
            runs = _by_speaker(tr, act)
            if len(runs) == 1 or looped:
                # Nobody else in it, or the decoder looped and its times mean
                # nothing: one line, cleaned up as a whole.
                m, s = act.talk(0, seconds) if act else (0, 0)
                source = runs[0].source if len(runs) == 1 else speakers.MIC if m > s else speakers.SYS
                runs = [speakers.Segment(runs[0].start, runs[-1].end, text, source)]
            else:
                for run in runs:
                    run.text = _NONSPEECH_MARK_RE.sub('', run.text)
                    if _spoken == "en":
                        run.text = _strip_cjk_drift(run.text)
                runs = [run for run in runs if not _is_boilerplate(run.text.strip())]
            lines = []
            for i, run in enumerate(runs):
                run.text = _tidy(run.text, from_cap=(reason == "cap" and i == 0))
                if run.text:
                    lines.append(run)
            for run, zh in zip(lines, _translate_lines([r.text for r in lines], api_key)):
                _add(run.text, _speech_start(frames, run.start, run.end),
                     _speech_end(frames, run.start, run.end), tr=zh, source=run.source)
            # If the result still shows a repetition loop, the chunk was
            # unreliable — don't poison the next chunk's prompt chain. Also
            # strip speaker labels before chaining so a hallucinated "余婷:"
            # prefix doesn't prime the next chunk.
            if lines and not looped:
                _update_prompt_chain(_strip_speaker_labels(tr.joiner.join(r.text for r in lines)))
    except Exception as e:
        log.exception("chunk transcription failed")
        _add(f"⚠ 這一段轉錄失敗：{_friendly_error(e)}", _speech_start(frames, 0.0, seconds),
             seconds, tag="dropped")
    finally:
        _transcribing = False
        _broadcast("transcribing", False)

    _restore_idle_status()


def _friendly_error(e: Exception) -> str:
    """Short, user-language reason for a failed chunk (details go to the log)."""
    msg = str(e)
    low = msg.lower()
    if "401" in msg or "invalid api key" in low:
        return "Groq 金鑰無效"
    if "429" in msg or "rate limit" in low:
        return "Groq 用量暫時達到上限，稍後會恢復"
    if "timeout" in low:
        return "處理逾時"
    if "connection" in low or "network" in low:
        return "網路連線問題"
    return msg[:80]


def _restore_idle_status():
    """Set the status bar back to the right ambient state — depends on
    whether we're recording, paused, or idle. Called whenever a transient
    "Transcribing…" needs to clear."""
    if not _recording:
        return
    _set_status("暫停中" if _paused else "錄音中…")


def _groq_transcript(result) -> Transcript:
    """Groq's verbose_json: the text plus segments with times. The segments are
    used only if they add up to the text; anything else, or none at all, and
    the text is taken as one piece, as it is."""
    text = result.text or ""
    segs = []
    for seg in getattr(result, "segments", None) or []:
        get = seg.get if isinstance(seg, dict) else lambda k, seg=seg: getattr(seg, k, None)
        try:
            segs.append(speakers.Segment(float(get("start")), float(get("end")), str(get("text"))))
        except (TypeError, ValueError):
            segs = []
            break
    for joiner in ("", " "):
        if segs and joiner.join(seg.text for seg in segs).split() == text.split():
            return Transcript(text, [seg for seg in segs if seg.text.strip()], joiner)
    end = getattr(result, "duration", None) or max([seg.end for seg in segs], default=0.0)
    return _whole(text, float(end))


def _transcribe_cloud(audio: np.ndarray, api_key: str, prompt: str) -> Transcript:
    """Cloud backend — Groq Whisper API."""
    tmp = tempfile.NamedTemporaryFile(prefix="mt_", suffix=".wav", delete=False)
    tmp.close()
    try:
        with wave.open(tmp.name, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes((audio * 32767).astype(np.int16).tobytes())

        kwargs: dict = dict(model=load_cloud_model(), response_format="verbose_json")
        if _spoken != "auto":
            kwargs["language"] = _spoken
        if prompt:
            kwargs["prompt"] = prompt

        with open(tmp.name, "rb") as f:
            kwargs["file"] = ("chunk.wav", f, "audio/wav")
            result = Groq(api_key=api_key).audio.transcriptions.create(**kwargs)
        return _groq_transcript(result)
    finally:
        os.unlink(tmp.name)


def _transcribe_local(audio: np.ndarray, prompt: str) -> Transcript:
    """Local backend — inference runs in the LocalWhisperWorker subprocess.

    See module-level comments on _local_worker for why this isn't in-process."""
    worker = _local_worker
    if worker is None:
        raise RuntimeError("Local worker not started — was /start called with backend=local?")
    return worker.transcribe(audio, _spoken, prompt)


# ─── Upload (whole-file) transcription ──────────────────────────────────────────
# Distinct from the streaming `_transcribe_*` helpers above: those take a numpy
# chunk from the live recording loop, these take an uploaded file on disk.

# Groq rejects uploads above its per-file limit (25 MB on the free tier).
# Anything bigger is decoded and sent as ~10-minute 16 kHz mono WAV pieces
# (10 min ≈ 19 MB), which also keeps local transcription memory-bounded and
# lets the UI show progress on long recordings.
UPLOAD_DIRECT_MAX_BYTES = 24 * 1024 * 1024
UPLOAD_SEGMENT_SECONDS = 600
UPLOAD_CUT_SEARCH_SECONDS = 15  # look this far back for a quiet cut point
_FFMPEG_DIRS = ("/opt/homebrew/bin", "/usr/local/bin")


def _find_ffmpeg() -> Optional[str]:
    import shutil
    return shutil.which("ffmpeg") or next(
        (os.path.join(d, "ffmpeg") for d in _FFMPEG_DIRS if os.path.exists(os.path.join(d, "ffmpeg"))),
        None)


def decode_to_wav16k(src: str) -> str:
    """Decode any common audio/video file to a temp 16 kHz mono 16-bit WAV.
    macOS's built-in afconvert covers mp3 / m4a / aac / wav / aiff / caf /
    flac / mp4 / mov; ffmpeg (if the user happens to have it) covers the
    rest (webm, ogg, mkv…). Caller deletes the returned file."""
    out = tempfile.NamedTemporaryFile(prefix="mt_", suffix=".wav", delete=False).name
    try:
        r = subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", src, out],
                           capture_output=True, timeout=1800)
        if r.returncode == 0 and os.path.getsize(out) > 44:
            return out
        ff = _find_ffmpeg()
        if ff:
            r = subprocess.run([ff, "-nostdin", "-y", "-i", src, "-ac", "1", "-ar", "16000",
                                "-c:a", "pcm_s16le", "-f", "wav", out],
                               capture_output=True, timeout=1800)
            if r.returncode == 0 and os.path.getsize(out) > 44:
                return out
        raise RuntimeError("無法讀取這個檔案。支援 mp3、m4a、wav、aiff、flac、mp4、mov 等常見格式。")
    except Exception:
        try:
            os.unlink(out)
        except OSError:
            pass
        raise


def iter_wav_segments(wav_path: str, seg_seconds: float = UPLOAD_SEGMENT_SECONDS):
    """Yield (start_seconds, float32 audio) pieces of a 16 kHz WAV, reading it
    incrementally: one-dimensional if it is mono, (samples, channels) if not.
    Each cut lands on the quietest 100 ms frame in the last
    UPLOAD_CUT_SEARCH_SECONDS of the piece, so words aren't split."""
    frame = int(SAMPLE_RATE * 0.1)
    seg = int(seg_seconds * SAMPLE_RATE)
    search = min(int(UPLOAD_CUT_SEARCH_SECONDS * SAMPLE_RATE), seg // 2)
    search -= search % frame
    with wave.open(wav_path, "rb") as w:
        ch = w.getnchannels()

        def _out(a: np.ndarray) -> np.ndarray:
            a = a.astype(np.float32) / 32768.0
            return a[:, 0] if ch == 1 else a

        buf = np.zeros((0, ch), dtype=np.int16)
        start = 0  # samples consumed so far
        while True:
            need = seg - len(buf)
            if need > 0:
                raw = w.readframes(need)
                buf = np.concatenate([buf, np.frombuffer(raw, dtype=np.int16).reshape(-1, ch)])
            if len(buf) < seg:  # end of file
                if len(buf) > SAMPLE_RATE // 2:
                    yield start / SAMPLE_RATE, _out(buf)
                return
            region = buf[seg - search: seg].astype(np.float32)
            nf = len(region) // frame
            rms = np.sqrt(np.mean(region[: nf * frame].reshape(nf, frame * ch) ** 2, axis=1))
            cut = seg - search + int(np.argmin(rms)) * frame
            yield start / SAMPLE_RATE, _out(buf[:cut])
            start += cut
            buf = buf[cut:]


def wav_duration(wav_path: str) -> float:
    with wave.open(wav_path, "rb") as w:
        return w.getnframes() / float(w.getframerate())


def _fmt_offset(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _groq_transcribe_file(fileobj, fname: str, api_key: str, language: str, prompt: str) -> Transcript:
    kw: dict = dict(model=CLOUD_MODEL_BATCH, response_format="verbose_json")
    if language != "auto":
        kw["language"] = language
    if prompt:
        kw["prompt"] = prompt
    kw["file"] = (fname, fileobj)
    return _groq_transcript(Groq(api_key=api_key).audio.transcriptions.create(**kw))


def _wav_bytes(audio: np.ndarray) -> bytes:
    bio = io.BytesIO()
    with wave.open(bio, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes((np.clip(audio, -1, 1) * 32767).astype(np.int16).tobytes())
    return bio.getvalue()


def _file_prompt(language: str, prev: str = "") -> str:
    """Prompt for a piece of a file, with the end of the previous piece."""
    parts = [load_vocab(), _BILINGUAL_PROMPT if language == "zh" else "", prev[-PROMPT_CHAIN_CHARS:]]
    return " ".join(p for p in parts if p).strip()[-PROMPT_MAX_CHARS:]


def transcribe_direct(path: str, fname: str, api_key: str, language: str, on_lines, on_progress):
    """Cloud + small file: the original goes straight to Groq (it accepts
    audio/video containers; nothing to decode)."""
    on_progress(0, 1)
    with open(path, "rb") as f:
        tr = _groq_transcribe_file(f, fname, api_key, language, _file_prompt(language))
    on_lines(_file_lines(tr, 0.0, language, api_key))
    on_progress(1, 1)


class Cancelled(Exception):
    pass


def transcribe_file(wav: str, backend: str, api_key: str, language: str, on_lines, on_progress,
                    piece_seconds: float = UPLOAD_SEGMENT_SECONDS, no_sys=lambda at: False,
                    cancelled=lambda: False, on_wait=lambda: None) -> Optional[speakers.SourceLabeler]:
    """Transcribe a whole 16 kHz WAV in pieces, calling on_lines([line, …])
    after each and on_progress(done, total). A stereo file is one of our own
    recordings (mic left, system audio right): its lines get a source, and the
    returned labeler knows how much remote speech there was. *no_sys*(seconds):
    was the system audio missing there, so that nobody knows who spoke?"""
    total = max(1, int(np.ceil(wav_duration(wav) / piece_seconds)))
    labeler, mixer, prev = None, None, ""
    on_progress(0, total)
    for i, (offset, audio) in enumerate(iter_wav_segments(wav, piece_seconds), start=1):
        if cancelled():
            raise Cancelled()
        act = frames = None
        if audio.ndim == 2:
            mic, sys_audio = audio[:, meeting_audio.MIC], audio[:, meeting_audio.SYS]
            if labeler is None:
                labeler, mixer = speakers.SourceLabeler(_speech_frames), StoredMixer()
            act = speakers.concat([labeler.analyse(mic[a: a + _BLOCK], sys_audio[a: a + _BLOCK])
                                   for a in range(0, len(mic), _BLOCK)])
            audio = mixer.mix(mic, sys_audio)
        frames = _speech_frames(audio)
        if labeler is None or _speech_seconds(frames) >= MIN_ACTIVE_SPEECH:
            prompt = _file_prompt(language, prev)
            if backend == "local":
                tr = _transcribe_when_free(audio, language, prompt, cancelled, on_wait)
            else:
                tr = _groq_transcribe_file(io.BytesIO(_wav_bytes(audio)), "segment.wav",
                                           api_key, language, prompt)
            if labeler is not None:
                # Whisper fills long silences with inventions; the live path
                # never sends it any, a stored recording is full of them.
                tr.segments = [seg for seg in tr.segments
                               if _speech_seconds(frames[max(0, int((seg.start - 1) * SAMPLE_RATE / VAD_FRAME)):
                                                         int((seg.end + 1) * SAMPLE_RATE / VAD_FRAME) + 1]) > 0]
            lines = _file_lines(tr, offset, language, api_key, act, frames)
            for l in lines:
                if no_sys(l["start"]):
                    l["source"] = speakers.UNKNOWN
            on_lines(lines)
            prev = " ".join(l["text"] for l in lines)
            if _has_runaway_repeat(prev[-PROMPT_CHAIN_CHARS:]):
                prev = ""
        on_progress(i, max(total, i))
    return labeler


_BLOCK = int(CHUNK_DURATION) * SAMPLE_RATE // speakers.FRAME * speakers.FRAME


class StoredMixer:
    """_mix_buffers for a stored recording: the same loudness matching per
    ~25 s, gliding from one block's gain to the next. Has its own state, so it
    doesn't disturb a recording that is running."""

    def __init__(self) -> None:
        self._gains = [1.0, 1.0]

    def mix(self, *streams: np.ndarray) -> np.ndarray:
        n = len(streams[0])
        starts = range(0, max(1, n), _BLOCK)
        out = np.zeros(n, np.float32)
        for k, stream in enumerate(streams):
            gains, centers = [self._gains[k]], [0.0]
            for a in starts:
                block = stream[a: a + _BLOCK]
                gains.append(_stream_gain(block, gains[-1]))
                centers.append(a + len(block) / 2)
            self._gains[k] = gains[-1]
            out += stream * np.interp(np.arange(n), centers, gains).astype(np.float32)
        peak = float(np.max(np.abs(out))) if n else 0.0
        return out / peak if peak > 1.0 else out


def _worker_wanted() -> bool:
    """Does a recording need the local worker: one that is running, or one
    whose last chunks are still being transcribed? Hold _lifecycle_lock: /stop
    has ended the one a moment before it notes the other."""
    return _backend == "local" and bool(_recording or _finishing)


def _worker_for_file(language: str) -> Optional["LocalWhisperWorker"]:
    """The worker with the model for *language*, or None while a recording
    needs it. In one step, or a recording could start between looking and
    changing the model, and get the wrong one."""
    with _model_lock:           # no local recording can start while this is held
        with _lifecycle_lock:
            if _worker_wanted():
                return None
        _, model_path = resolve_local_model(language)
        if model_path is None:
            raise RuntimeError("找不到語音模型，請重新安裝 App。")
        return _ensure_local_worker(model_path)


def _transcribe_when_free(audio: np.ndarray, language: str, prompt: str, cancelled, on_wait) -> Transcript:
    """Local transcription for a file. There is one local worker and a live
    recording comes first: wait while it needs it, and if one starts in the
    middle and takes the worker away (another model), do this piece again."""
    while True:
        waited = False
        while (worker := _worker_for_file(language)) is None:
            if cancelled():
                raise Cancelled()
            if not waited:
                on_wait()
                waited = True
            time.sleep(0.5)
        try:
            return worker.transcribe(audio, language, prompt)
        except RuntimeError:
            with _lifecycle_lock:
                if not _worker_wanted():
                    raise


LINE_SECONDS = CHUNK_DURATION     # a line of a file is at most about this long
LINE_GAP = PAUSE_DURATION         # and ends where nobody talks for this long


def _file_lines(tr: Transcript, offset: float, language: str, api_key: str,
                act: Optional[speakers.Activity] = None,
                frames: Optional[np.ndarray] = None) -> list[dict]:
    """The transcript of a (possibly long) piece of a file as lines of about
    the size the live path makes: a new one when the speaker changes, after a
    pause, and when it gets long. Same clean-up as the live path."""
    # As in _transcribe, judged on the whole piece before splitting it.
    if not _drop_hallucinations((tr.text or "").strip(), language):
        return []
    segs = speakers.label(tr.segments, act) if act is not None else tr.segments
    out: list[speakers.Segment] = []
    last, count = "", 0
    for seg in segs:
        text = _NONSPEECH_MARK_RE.sub('', seg.text)
        if language == "en":
            text = _strip_cjk_drift(text)
        norm = _norm_clause(text)
        # A looping decoder repeats whole segments.
        last, count = norm, count + 1 if norm == last else 1
        if not norm or count > 2 or _is_boilerplate(text.strip()):
            continue
        start, end = seg.start, seg.end
        if frames is not None:
            start, end = _speech_start(frames, start, end), _speech_end(frames, start, end)
        if (out and out[-1].source == seg.source and start - out[-1].end < LINE_GAP
                and end - out[-1].start <= LINE_SECONDS):
            out[-1].text += tr.joiner + text
            out[-1].end = end
        else:
            out.append(speakers.Segment(start, end, text, seg.source))
    lines = []
    for seg in out:
        text = seg.text.strip()
        if _is_loop_hallucination(text):
            continue
        text = apply_vocab_corrections(_trim_repetition(_collapse_runs(_to_traditional(text)))).strip()
        if text:
            lines.append(meetings.make_line(text=text, start=round(offset + seg.start, 2),
                                            end=round(offset + seg.end, 2), source=seg.source))
    for line, zh in zip(lines, _translate_lines([l["text"] for l in lines], api_key)):
        line["tr"] = zh
    return lines


# ─── Transcribing a stored meeting again ──────────────────────────────────────

# Shorter pieces than an upload's: progress moves more often, and a recording
# that starts meanwhile gets the local worker sooner. Groq counts requests, so
# there the pieces stay long.
RETRANSCRIBE_PIECE = {"local": 120, "cloud": UPLOAD_SEGMENT_SECONDS}

_retranscribe: dict = {"active": False, "meeting": None, "state": "", "done": 0, "total": 0, "error": ""}
_retranscribe_cancel = threading.Event()


def _retranscribe_event(**changes):
    _retranscribe.update(changes)
    _broadcast("retranscribe", dict(_retranscribe))


def _clock_at(m: dict, seconds: float) -> str:
    """Clock time of a position in a recording (pauses are not in the audio)."""
    if not m["clock"]:
        return _fmt_offset(seconds)
    at, epoch = next((a for a in reversed(m["clock"]) if a[0] <= seconds), m["clock"][0])
    return _clock(epoch + seconds - at)


def _retranscribe_meeting(mid: str, backend: str, language: str, key: str):
    """Background job. The new lines are collected on the side and swapped in
    at the end; until then, and if anything fails, the meeting is as it was."""
    wav = tempfile.NamedTemporaryFile(prefix="mt_", suffix=".wav", delete=False).name
    lines: list[dict] = []
    try:
        meeting_audio.decode(_library, mid, wav)
        m = _library.snapshot(mid)
        labeler = transcribe_file(
            wav, backend, key, language, lines.extend,
            lambda done, total: _retranscribe_event(state="running", done=done, total=total),
            piece_seconds=RETRANSCRIBE_PIECE[backend], no_sys=lambda at: _without_system_audio(m, at),
            cancelled=_retranscribe_cancel.is_set,
            on_wait=lambda: _retranscribe_event(state="waiting"))
        if _retranscribe_cancel.is_set():
            raise Cancelled()
        if not lines:
            raise RuntimeError("沒有轉出任何文字，保留原本的逐字稿")
        for l in lines:
            if m["kind"] == "upload":
                l.update(tag=m["filename"], ts=_fmt_offset(l["start"]))
            else:
                l["ts"] = _clock_at(m, l["start"])
        changes = {"backend": backend, "language": language,
                   "model": resolve_local_model(language)[0] if backend == "local" else CLOUD_MODEL_BATCH}
        if labeler is not None:
            changes["sys_speech"] = round(labeler.sys_speech, 2)
        changes.update(meeting_audio.rebuilt(_library, m))
        _swap_lines(mid, lambda: _library.replace_lines(mid, lines, **changes))
        _retranscribe_event(active=False, state="done")
    except Cancelled:
        _retranscribe_event(active=False, state="cancelled")
    except Exception as e:
        log.exception("transcribing a meeting again failed")
        _retranscribe_event(active=False, state="failed", error=_friendly_error(e))
    finally:
        os.unlink(wav)
        try:
            _broadcast_meeting(_library.get(mid))
        except (meetings.MeetingNotFound, OSError, ValueError):
            pass


def _swap_lines(mid: str, swap):
    """Run *swap* (which gives a meeting another list of lines) and show the
    new ones where the page showed the old."""
    with _library.lock:
        shown = next((m for m in _view if m["id"] == mid), None)
        old = {id(l) for l in shown["lines"]} if shown else set()
        result = swap()
        if shown:
            at = next((i for i, l in enumerate(_lines) if id(l) in old), len(_lines))
            _lines[:] = [l for l in _lines if id(l) not in old]
            _lines[at:at] = shown["lines"]
        return result


# ─── In-app updates (Sparkle) ─────────────────────────────────────────────────

_updater = None  # SPUStandardUpdaterController once started


def sparkle_available() -> bool:
    """True in a built .app that embeds Sparkle and carries an update key.
    Dev runs from source, or builds made before the key exists, fall back to
    the plain GitHub "new version" banner (check_for_update)."""
    if not _is_frozen_bundle():
        return False
    try:
        from Foundation import NSBundle
        main = NSBundle.mainBundle()
        fw = os.path.join(str(main.privateFrameworksPath()), "Sparkle.framework")
        return os.path.isdir(fw) and bool(main.objectForInfoDictionaryKey_("SUPublicEDKey"))
    except Exception:
        return False


def start_sparkle():
    """Start Sparkle's standard updater. Must run on the main thread. From
    here Sparkle owns the flow: a daily check, its own "a new version is
    available" window (release notes, Install / Later / Skip), download,
    signature check, replace and relaunch."""
    global _updater
    try:
        import objc
        from Foundation import NSBundle
        fw = os.path.join(str(NSBundle.mainBundle().privateFrameworksPath()), "Sparkle.framework")
        objc.loadBundle("Sparkle", {}, bundle_path=fw)
        controller_cls = objc.lookUpClass("SPUStandardUpdaterController")
        _updater = controller_cls.alloc().initWithStartingUpdater_updaterDelegate_userDriverDelegate_(
            True, None, None)
        log.info("sparkle updater started")
    except Exception as e:
        _updater = None
        log.warning("sparkle failed to start: %s", e)


# ─── Entry point ──────────────────────────────────────────────────────────────

# Strings pywebview draws natively (menus, the quit confirmation).
UI_LOCALIZATION = {
    "global.quitConfirmation": "正在錄音。結束 App 會停止錄音，到目前為止的內容會留在會議清單裡。確定要結束嗎？",
    "global.ok": "好",
    "global.quit": "結束",
    "global.cancel": "繼續錄音",
    "global.saveFile": "儲存檔案",
    "cocoa.menu.about": "關於",
    "cocoa.menu.services": "服務",
    "cocoa.menu.view": "顯示方式",
    "cocoa.menu.edit": "編輯",
    "cocoa.menu.hide": "隱藏",
    "cocoa.menu.hideOthers": "隱藏其他",
    "cocoa.menu.showAll": "全部顯示",
    "cocoa.menu.quit": "結束",
    "cocoa.menu.fullscreen": "進入全螢幕",
    "cocoa.menu.cut": "剪下",
    "cocoa.menu.copy": "拷貝",
    "cocoa.menu.paste": "貼上",
    "cocoa.menu.selectAll": "全選",
}
UI_LOCALIZATION_EN = {
    "global.quitConfirmation": "A recording is running. Quitting stops it; everything up to now stays in "
                               "your list of meetings. Quit anyway?",
    "global.ok": "OK",
    "global.quit": "Quit",
    "global.cancel": "Keep recording",
    "global.saveFile": "Save file",
    "cocoa.menu.about": "About",
    "cocoa.menu.services": "Services",
    "cocoa.menu.view": "View",
    "cocoa.menu.edit": "Edit",
    "cocoa.menu.hide": "Hide",
    "cocoa.menu.hideOthers": "Hide Others",
    "cocoa.menu.showAll": "Show All",
    "cocoa.menu.quit": "Quit",
    "cocoa.menu.fullscreen": "Enter Full Screen",
    "cocoa.menu.cut": "Cut",
    "cocoa.menu.copy": "Copy",
    "cocoa.menu.paste": "Paste",
    "cocoa.menu.selectAll": "Select All",
}
# The question, and the button that goes on instead, for each _unfinished().
QUIT_WORDS = {
    "zh": {
        "unsaved": ("有逐字稿還沒存到磁碟，可能是空間不夠。現在結束 App，沒存到的內容會不見。確定要結束嗎？", "先不結束"),
        "recording": (UI_LOCALIZATION["global.quitConfirmation"], UI_LOCALIZATION["global.cancel"]),
        "finishing": ("會議的最後幾句還在轉錄。現在結束 App，那幾句不會出現在逐字稿裡。確定要結束嗎？", "等它轉完"),
        "uploading": ("匯入的檔案還在轉錄。現在結束 App，只會留下已經轉好的部分。確定要結束嗎？", "繼續轉錄"),
        "retranscribing": ("還在重新轉錄。現在結束 App，會保留原本的逐字稿，這次重轉的不會留下。確定要結束嗎？", "繼續轉錄"),
    },
    "en": {
        "unsaved": ("Part of a transcript is not on disk yet, perhaps because the disk is full. If you quit now, "
                    "that part is lost. Quit anyway?", "Don’t quit"),
        "recording": (UI_LOCALIZATION_EN["global.quitConfirmation"], UI_LOCALIZATION_EN["global.cancel"]),
        "finishing": ("The last lines of the meeting are still being transcribed. If you quit now, they will be "
                      "missing from the transcript. Quit anyway?", "Wait for them"),
        "uploading": ("Your file is still being transcribed. If you quit now, only what is done so far is kept. "
                      "Quit anyway?", "Keep going"),
        "retranscribing": ("A meeting is still being transcribed again. If you quit now, it keeps the transcript "
                           "it has. Quit anyway?", "Keep going"),
    },
}


class WindowWords(dict):
    """The window's strings for pywebview. It reads the question it asks before
    quitting before it tells anyone that the user wants to quit, so that one is
    worked out as it is read."""

    def __getitem__(self, key):
        if key in ("global.quitConfirmation", "global.cancel") and (what := _unfinished()):
            return QUIT_WORDS[load_look()["lang"]][what][key == "global.cancel"]
        return super().__getitem__(key)


# Our own menus.
MENU_EN = {
    "檢查更新…": "Check for Updates…",
    "設定…": "Settings…",
    "檔案": "File",
    "新會議": "New Meeting",
    "匯出這場會議…": "Export This Meeting…",
    "匯入錄音檔…": "Import a Recording…",
    "錄音": "Recording",
    "開始／暫停錄音（空白鍵）": "Start or Pause (Space)",
}


def menu_title(title: str, lang: str) -> str:
    """A menu title in *lang*, whichever of the two languages it is in now.
    macOS puts the app's name after some ("Hide Meeting Transcriber")."""
    pairs = {**{zh: UI_LOCALIZATION_EN[k] for k, zh in UI_LOCALIZATION.items() if k.startswith("cocoa.")},
             **MENU_EN}
    tail = " " + APP_NAME if title.endswith(" " + APP_NAME) else ""
    name = title.removesuffix(tail)
    if lang == "en":
        return pairs.get(name, name) + tail
    return {en: zh for zh, en in pairs.items()}.get(name, name) + tail

if __name__ == "__main__":
    # MUST be first — under py2app's frozen bundle, spawn re-enters the entry
    # point with a sentinel argv. freeze_support() detects that and runs the
    # child target then exits, instead of falling through to launch the full
    # app again. Required even though our worker target is a module-level
    # function, because spawn always re-executes the main module.
    mp.freeze_support()

    # Before anything is read or written: see claim_data_folder().
    alone = claim_data_folder()
    if alone is False:
        bring_up_other_copy()
        sys.exit(0)

    import webview

    setup_logging()
    threading.Thread(target=preload_api_key, daemon=True).start()
    if alone:
        cleanup_orphan_tempfiles()
        reap_orphan_audio_taps()
    open_library(bool(alone))
    _translate_enabled = load_translate()  # restore the toggle from config
    _language = load_language()

    # Belt-and-braces shutdown hook: if the user force-quits, closes the
    # webview window, or we hit an unhandled exception, atexit runs and
    # both the Swift audio binary and the whisper subprocess get reaped.
    # /stop already cleans these up on the happy path — this catches the
    # paths where /stop never fires.
    def _shutdown_cleanup():
        _library.retry()        # the last chance for what a full disk refused
        _stop_caffeinate()
        if _swift_proc is not None:
            _terminate_process(_swift_proc, "coreaudio_tap", soft_timeout=1.0)
        if _local_worker is not None:
            try:
                _local_worker.close()
            except Exception:
                pass
    atexit.register(_shutdown_cleanup)

    class JSAPI:
        """Bridge exposed to the webview JS as `window.pywebview.api`."""

        def request_system_audio_permission(self):
            """Show macOS's "System Audio Recording" prompt (first time only;
            once decided, macOS won't ask again and the user changes it in
            System Settings). Runs in the background because the helper waits
            for the user's answer; the UI polls check_system_audio_permission."""
            if not os.path.exists(BINARY):
                return {"ok": False, "error": "找不到音訊擷取元件，請重新安裝 App。"}

            def _request():
                try:
                    subprocess.run([BINARY, "--request"], capture_output=True, timeout=180)
                except Exception as e:
                    print(f"NOTE: system audio permission request failed: {e}", file=sys.stderr)

            threading.Thread(target=_request, daemon=True).start()
            return {"ok": True}

        def open_system_audio_settings(self):
            """Open System Settings at the recording-permissions pane (it holds
            the "System Audio Recording Only" list)."""
            try:
                subprocess.Popen([
                    "open",
                    "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
                ])
                return {"ok": True}
            except Exception as e:
                return {"ok": False, "error": str(e)}

        def open_microphone_settings(self):
            try:
                subprocess.Popen([
                    "open",
                    "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone",
                ])
                return {"ok": True}
            except Exception as e:
                return {"ok": False, "error": str(e)}

        def open_calendar_settings(self):
            try:
                subprocess.Popen([
                    "open",
                    "x-apple.systempreferences:com.apple.preference.security?Privacy_Calendars",
                ])
                return {"ok": True}
            except Exception as e:
                return {"ok": False, "error": str(e)}

        def drag_window(self):
            from PyObjCTools import AppHelper
            import mainwindow
            AppHelper.callAfter(mainwindow.drag)

        def title_double_click(self):
            from PyObjCTools import AppHelper
            import mainwindow
            AppHelper.callAfter(mainwindow.double_click)

        def tuck_away(self):
            """Back to only the recorder strip."""
            from PyObjCTools import AppHelper
            import mainwindow
            AppHelper.callAfter(mainwindow.tuck)

        def reveal_logs(self):
            """Show the log folder in Finder (Settings → 顯示記錄檔)."""
            os.makedirs(LOG_DIR, exist_ok=True)
            target = LOG_FILE if os.path.exists(LOG_FILE) else LOG_DIR
            subprocess.Popen(["open", "-R", target])
            return {"ok": True}

        def check_system_audio_permission(self):
            """Current system-audio grant, without prompting."""
            status = _system_audio_permission()
            return {"ok": True, "granted": status == "authorized", "status": status}

        def check_microphone_permission(self):
            """Return current microphone authorisation status without
            triggering the system prompt. Uses AVFoundation —
            `AVCaptureDevice.authorizationStatusForMediaType_('soun')`.

            Status codes:
              0 = NotDetermined (never asked)
              1 = Restricted (parental controls etc)
              2 = Denied
              3 = Authorized
            """
            try:
                from AVFoundation import AVCaptureDevice
                status = int(AVCaptureDevice.authorizationStatusForMediaType_("soun"))
                return {"ok": True, "granted": status == 3, "status": status}
            except Exception as e:
                return {"ok": False, "granted": False, "error": str(e)}

        def start_mic_test(self):
            return _start_mic_test()

        def stop_mic_test(self):
            """Close the onboarding mic-preview stream."""
            try:
                with _devices():
                    _close_mic_test()
            except RuntimeError as e:
                return {"ok": False, "error": str(e)}
            return {"ok": True}

        def save_transcript(self):
            """Native save dialog for what the page shows. Format follows the
            extension the user ends up with (.md → Markdown, anything else →
            plain text); the default name uses the format chosen in Settings."""
            if not _lines:
                return {"ok": False, "error": "沒有內容可以儲存"}
            fmt = load_export_format()
            r = self._save_as(f"逐字稿_{datetime.now().strftime('%Y%m%d_%H%M')}.{fmt}",
                              lambda out_fmt: format_transcript(_lines, out_fmt))
            if r["ok"]:
                _mark_unsaved(False)
            return r

        def copy_meeting(self, mid, translation=True, details=False, brief=False):
            """Put a meeting on the clipboard. Done here because the page
            only gets to within the click itself."""
            try:
                text = export_meeting(_library.snapshot(mid), "txt", translation, details, brief)
            except (meetings.MeetingNotFound, OSError, ValueError):
                return {"ok": False, "error": "找不到這場會議"}
            import AppKit
            board = AppKit.NSPasteboard.generalPasteboard()
            board.clearContents()
            return {"ok": bool(board.setString_forType_(text, AppKit.NSPasteboardTypeString))}

        def save_meeting(self, mid, translation=True, details=False, brief=False):
            """Native save dialog for one meeting of the library."""
            try:
                m = _library.snapshot(mid)
            except (meetings.MeetingNotFound, OSError, ValueError):
                return {"ok": False, "error": "找不到這場會議"}
            return self._save_as(_export_name(m, load_export_format()),
                                 lambda out_fmt: export_meeting(m, out_fmt, translation, details, brief))

        def _save_as(self, default_name, content):
            win = webview.windows[0] if webview.windows else None
            if not win:
                return {"ok": False, "error": "視窗尚未就緒，請稍後再試"}
            result = win.create_file_dialog(webview.SAVE_DIALOG, save_filename=default_name)
            if not result:
                return {"ok": False, "cancelled": True}
            path = result if isinstance(result, str) else result[0]
            out_fmt = "md" if path.lower().endswith((".md", ".markdown")) else "txt"
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content(out_fmt))
                return {"ok": True, "path": path}
            except Exception as e:
                return {"ok": False, "error": str(e)}

    # Bind to a free port chosen by the OS. A fixed port failed outright when
    # something else held it (blank window), and a second copy of the app
    # would silently talk to the first one's server. make_server() returns
    # with the socket already listening, so the window can open immediately:
    # no sleep-and-hope.
    from werkzeug.serving import make_server
    _server = make_server("127.0.0.1", int(os.environ.get("MT_PORT", "0")), app, threaded=True)
    PORT = _server.server_port
    log.info("serving on 127.0.0.1:%d", PORT)
    # Daemon thread: dies with the process when the window closes.
    threading.Thread(target=_server.serve_forever, daemon=True).start()
    auto_download_preferred_model()
    use_sparkle = sparkle_available()
    if not use_sparkle:
        threading.Thread(target=check_for_update, daemon=True).start()

    window = webview.create_window(
        APP_NAME,
        f"http://localhost:{PORT}/?t={SESSION_TOKEN}",
        width=1240,
        height=780,
        min_size=(760, 520),
        js_api=JSAPI(),
    )
    _main_window = window

    # The page is the whole window. Before it shows, or the gray bar flashes.
    import mainwindow

    def _dress():
        with open(os.path.join(_resource_dir(), "static", "swallow.html"), encoding="utf-8") as f:
            page = f.read()
        mainwindow.dress(window.native, on_away=lambda _away: _which_window(),
                         mouth=lambda: strip.mouth(load_strip()["mode"] == "notch"), page=page)
    window.events.before_show += _dress

    def _words():           # there from here on, and not handed out yet
        window.localization = WindowWords(window.localization)
    window.events.initialized += _words

    # The bar that floats over the call while recording. It is there exactly
    # while the window is not. All of this runs on the main thread.
    import strip
    recording_now = {"on": False, "activity": None}

    def _which_window():
        strip.show(recording_now["on"] and mainwindow.away())

    def _recording_changed(on, tuck=True):
        from PyObjCTools import AppHelper
        from Foundation import NSActivityUserInitiated, NSProcessInfo

        def _do():
            recording_now["on"] = on
            info = NSProcessInfo.processInfo()
            if on and recording_now["activity"] is None:
                # A hidden app gets slowed down (App Nap); not this one now.
                recording_now["activity"] = info.beginActivityWithOptions_reason_(
                    NSActivityUserInitiated, "Recording a meeting")
            elif not on and recording_now["activity"] is not None:
                info.endActivity_(recording_now["activity"])
                recording_now["activity"] = None
            if on and tuck:
                mainwindow.tuck()
            elif on:
                mainwindow.stay()
            _which_window()
        AppHelper.callAfter(_do)

    def _front():
        from PyObjCTools import AppHelper
        AppHelper.callAfter(mainwindow.back)

    def _before_quit():
        _library.retry()
        _set_quit_guard(bool(_unfinished()))
        if window.confirm_close:
            _front()            # the question belongs to a window one can see
    window.events.closing += _before_quit

    def _show_strip():
        strip.create(f"http://localhost:{PORT}/strip?t={SESSION_TOKEN}",
                     on_moved=lambda origin: _save_setting("strip_origin", origin),
                     on_opened=_front, origin=_read_config().get("strip_origin"))
    _on_recording = _recording_changed

    def _on_starting():
        from PyObjCTools import AppHelper
        AppHelper.callAfter(mainwindow.prepare)

    # ── Native menus + keyboard shortcuts ──
    # pywebview's MenuAction has no shortcut support, so the key equivalents
    # are attached to the NSMenuItems after the menu bar exists (see
    # _install_shortcuts). Each action just forwards to the page, which
    # decides whether the action is allowed in the current state.
    from webview.menu import Menu, MenuAction, MenuSeparator

    def _page(action: str):
        try:
            window.evaluate_js(f"onMenu({json.dumps(action)})")
        except Exception as e:
            log.warning("menu action %s failed: %s", action, e)

    def menu_settings(): _page("settings")
    def menu_new(): _page("new")
    def menu_save(): _page("save")
    def menu_upload(): _page("upload")
    def menu_record(): _page("record")

    def menu_check_updates():
        if _updater is not None:
            from PyObjCTools import AppHelper
            AppHelper.callAfter(lambda: _updater.checkForUpdates_(None))
        else:
            subprocess.Popen(["open", "https://github.com/kjohh/meeting-transcriber/releases/latest"])

    SHORTCUTS = {  # menu title → key (⌘ + key)
        "設定…": ",",
        "新會議": "n",
        "匯出這場會議…": "s",
        "匯入錄音檔…": "o",
    }
    app_menus = [
        Menu("__app__", [MenuAction("檢查更新…", menu_check_updates),
                         MenuAction("設定…", menu_settings)]),
        Menu("檔案", [
            MenuAction("新會議", menu_new),
            MenuAction("匯出這場會議…", menu_save),
            MenuSeparator(),
            MenuAction("匯入錄音檔…", menu_upload),
        ]),
        Menu("錄音", [MenuAction("開始／暫停錄音（空白鍵）", menu_record)]),
    ]

    def _native_language(lang):
        """Menu bar and system dialogs in the language of the page."""
        import AppKit
        from PyObjCTools import AppHelper

        def _do():
            def walk(menu):
                menu.setTitle_(menu_title(str(menu.title()), lang))
                for item in menu.itemArray():
                    item.setTitle_(menu_title(str(item.title()), lang))
                    if item.hasSubmenu():
                        walk(item.submenu())
            if AppKit.NSApp.mainMenu() is not None:
                walk(AppKit.NSApp.mainMenu())
        window.localization.update(UI_LOCALIZATION_EN if lang == "en" else UI_LOCALIZATION)
        AppHelper.callAfter(_do)

    _on_language = _native_language

    def _install_shortcuts():
        window.events.shown.wait(15)
        _show_strip()
        try:
            import AppKit
            from PyObjCTools import AppHelper

            def _assign():
                def walk(menu):
                    for item in menu.itemArray():
                        key = SHORTCUTS.get(str(item.title()))
                        if key:
                            item.setKeyEquivalent_(key)
                            item.setKeyEquivalentModifierMask_(AppKit.NSEventModifierFlagCommand)
                        if item.hasSubmenu():
                            walk(item.submenu())
                main = AppKit.NSApp.mainMenu()
                if main is not None:
                    walk(main)
                _native_language(load_look()["lang"])
            AppHelper.callAfter(_assign)
            if use_sparkle:
                AppHelper.callAfter(start_sparkle)
        except Exception as e:
            log.warning("could not install menu shortcuts: %s", e)

    webview.start(_install_shortcuts, localization=UI_LOCALIZATION, menu=app_menus)
    # webview.start() blocks until window is closed — process exits cleanly
