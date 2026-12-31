"""The audio kept with each meeting.

While recording: audio.wav, 16 kHz 16-bit stereo, microphone on the left and
system audio on the right, written every ~100 ms. A crash therefore leaves a
file that only needs its header corrected. Once the meeting ends it becomes
audio.m4a (AAC, about 20 MB per hour) and the WAV is removed. Uploaded files
are kept the same way, in mono.

meeting.json's "audio" field:
    {"file": "audio.m4a", "channels": 2, "seconds": 61.5, "bytes": 390000,
     "state": "recording" | "converting" | "ready"}
    {"file": null, "removed": "user" | "expired"}   once it has been deleted
    null                                            none was ever kept
"""
from __future__ import annotations

import logging
import os
import re
import struct
import subprocess
import threading
import time
import wave
from datetime import datetime, timedelta
from typing import Optional

import numpy as np

from meetings import MeetingNotFound, MeetingStore

log = logging.getLogger("mt")

SAMPLE_RATE = 16000
MIC, SYS = 0, 1                 # channels
WAV, M4A, TMP = "audio.wav", "audio.m4a", "audio.tmp.m4a"
HEADER = 44
SYNC_INTERVAL = 5.0             # s between header updates + fsync while recording
BITRATE = {1: 32000, 2: 48000}
CONVERT_TIMEOUT = 1800
RETENTION_DAYS = 30

# One conversion at a time, and none while a meeting's audio is being decoded.
_convert_lock = threading.Lock()


# ─── WAV ──────────────────────────────────────────────────────────────────────

def _header(data_bytes: int, channels: int) -> bytes:
    data_bytes = min(data_bytes, 0xFFFFFFFF - 36)  # 18 h; readers go by file size after that
    return (b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, channels, SAMPLE_RATE, SAMPLE_RATE * channels * 2,
                          channels * 2, 16)
            + b"data" + struct.pack("<I", data_bytes))


class StereoWriter:
    """Writes the two streams of a recording to one stereo WAV. They arrive
    separately and not always in step, so each is placed by its position in the
    recording; whatever nobody writes is silence. One thread only."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.frames = 0
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
        self._f = os.fdopen(fd, "r+b", buffering=0)  # every write reaches the system at once
        self._f.write(_header(0, 2))
        self._synced = time.monotonic()

    def write(self, channel: int, pos: int, samples: np.ndarray) -> None:
        if not len(samples):
            return
        block = np.zeros((len(samples), 2), "<i2")
        if pos < self.frames:   # the other stream got here first: keep it
            self._f.seek(HEADER + pos * 4)
            there = self._f.read((min(self.frames, pos + len(samples)) - pos) * 4)
            old = np.frombuffer(there[: len(there) // 4 * 4], "<i2").reshape(-1, 2)
            block[: len(old)] = old
        block[:, channel] = np.clip(samples * 32767.0, -32768, 32767)
        self._f.seek(HEADER + pos * 4)
        self._f.write(block.tobytes())
        self.frames = max(self.frames, pos + len(samples))
        if time.monotonic() - self._synced > SYNC_INTERVAL:
            self.sync()

    def sync(self) -> None:
        self._f.seek(0)
        self._f.write(_header(self.frames * 4, 2))
        os.fsync(self._f.fileno())
        self._synced = time.monotonic()

    def close(self) -> None:
        try:
            self.sync()
        finally:
            self._f.close()


def repair_wav(path: str) -> float:
    """Correct the sizes in the header of a WAV whose writer died, from the
    size of the file. Returns its length in seconds."""
    size = os.path.getsize(path)
    with open(path, "r+b") as f:
        head = f.read(HEADER)
        if len(head) == HEADER and head[36:40] == b"data":  # the layout _header writes
            channels = struct.unpack("<H", head[22:24])[0] or 1
            data = (size - HEADER) // (2 * channels) * (2 * channels)
            fixed = _header(data, channels)
            if fixed != head:
                f.seek(0)
                f.write(fixed)
            return data / (2 * channels * SAMPLE_RATE)
    return wav_seconds(path)


def wav_seconds(path: str) -> float:
    with wave.open(path, "rb") as w:
        return w.getnframes() / float(w.getframerate())


# ─── AAC ──────────────────────────────────────────────────────────────────────

def _run(*cmd: str) -> str:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=CONVERT_TIMEOUT)
    if r.returncode != 0:
        raise RuntimeError(f"{cmd[0]} failed ({r.returncode}): {r.stderr.strip()[:200]}")
    return r.stdout


def encode_m4a(wav: str, out: str, channels: int) -> None:
    """WAV → AAC, checked: the caller deletes the WAV afterwards."""
    _run("afconvert", "-f", "m4af", "-d", "aac", "-b", str(BITRATE[channels]), wav, out)
    os.chmod(out, 0o600)
    m = re.search(r"estimated duration: ([\d.]+) sec", _run("afinfo", out))
    want = wav_seconds(wav)
    if not m or abs(float(m.group(1)) - want) > 0.5:
        raise RuntimeError(f"converted file is {m.group(1) if m else '?'} s long, expected {want:.1f} s")


def decode_wav(src: str, out: str, channels: int) -> None:
    _run("afconvert", "-f", "WAVE", "-d", f"LEI16@{SAMPLE_RATE}", "-c", str(channels), src, out)


# ─── A meeting's audio ────────────────────────────────────────────────────────

def path_of(store: MeetingStore, m: dict) -> Optional[str]:
    """The audio file that is really there, or None. A damaged meeting can't
    name it; an m4a gets its name only when it is complete."""
    if m.get("damaged"):
        found = (os.path.join(store.dir(m["id"]), n) for n in (M4A, WAV))
        return next((p for p in found if os.path.exists(p)), None)
    name = (m.get("audio") or {}).get("file")
    if name not in (WAV, M4A):
        return None
    p = os.path.join(store.dir(m["id"]), name)
    return p if os.path.exists(p) else None


def convert(store: MeetingStore, mid: str) -> bool:
    """audio.wav → audio.m4a, then drop the WAV. If anything goes wrong the
    WAV stays and is used as it is (and tried again at the next launch)."""
    folder = store.dir(mid)
    wav, tmp = os.path.join(folder, WAV), os.path.join(folder, TMP)
    with _convert_lock:
        try:
            seconds = repair_wav(wav)  # a no-op unless writing it was cut short
            with wave.open(wav, "rb") as w:
                channels = w.getnchannels()
        except (OSError, EOFError, wave.Error):
            return False
        done = False
        try:
            encode_m4a(wav, tmp, channels)
            done = True
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            log.warning("keeping the WAV of %s: %s", mid, e)
        try:
            with store.edit(mid) as m:
                if not os.path.exists(wav):     # deleted while converting
                    _remove(tmp)
                    return False
                if done:
                    os.replace(tmp, os.path.join(folder, M4A))
                name = M4A if done else WAV
                m["audio"] = {"file": name, "channels": channels, "seconds": round(seconds, 2),
                              "bytes": os.path.getsize(os.path.join(folder, name)), "state": "ready"}
            if done and not store.unsaved():    # only once meeting.json names the new file
                _remove(wav)
        except (MeetingNotFound, OSError, ValueError) as e:
            log.warning("audio of %s not updated: %s", mid, e)
            return False
        finally:
            _remove(tmp)
        return done


def decode(store: MeetingStore, mid: str, out: str) -> int:
    """Write the meeting's audio to *out* as a 16 kHz WAV; returns its channel
    count. Waits for a running conversion, which would remove the source."""
    with _convert_lock:
        m = store.look(mid)
        src = path_of(store, m)
        if src is None:
            raise FileNotFoundError("no audio")
        audio = rebuilt(store, m)["audio"] if m.get("damaged") else m["audio"]
        channels = 2 if audio.get("channels") == 2 else 1
        decode_wav(src, out, channels)
        return channels


def rebuilt(store: MeetingStore, m: dict) -> dict:
    """What a damaged meeting's folder still tells about it, as fields for its
    new meeting.json. {} for any other."""
    if not m.get("damaged"):
        return {}
    path, audio, seconds, kind = path_of(store, m), None, 0.0, "recording"
    if path is not None:
        if path.endswith(WAV):
            seconds = repair_wav(path)
            with wave.open(path, "rb") as w:
                channels = w.getnchannels()
        else:
            info = _run("afinfo", path)
            length = re.search(r"estimated duration: ([\d.]+) sec", info)
            seconds, channels = float(length.group(1)) if length else 0.0, 2 if re.search(r"\b2 ch,", info) else 1
        kind = "recording" if channels == 2 else "upload"
        audio = {"file": os.path.basename(path), "channels": channels, "seconds": round(seconds, 2),
                 "bytes": os.path.getsize(path), "state": "ready"}
    ended = datetime.fromisoformat(m["started"]) + timedelta(seconds=seconds)
    return {"kind": kind, "audio": audio, "duration": round(seconds, 2),
            "ended": ended.isoformat(timespec="seconds")}


def remove(store: MeetingStore, mid: str, reason: str) -> bool:
    """Delete a meeting's audio, never its transcript. The user's own delete
    goes to the Trash; an expired recording is really gone."""
    with store.lock:
        folder = store.dir(mid)
        files = [n for n in (WAV, M4A) if os.path.exists(os.path.join(folder, n))]
        for name in files:
            if reason == "user":
                store.trash_file(mid, name)
            else:
                _remove(os.path.join(folder, name))
        _remove(os.path.join(folder, TMP))
        if files or store.get(mid)["audio"]:
            with store.edit(mid) as m:
                m["audio"] = {"file": None, "removed": reason}
        return bool(files)


def discard(store: MeetingStore, mid: str) -> None:
    """Remove a meeting that turned out to be empty, with its audio."""
    with store.lock:
        for name in (WAV, M4A, TMP):
            _remove(os.path.join(store.dir(mid), name))
        store.discard(mid)


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


# ─── Launch ───────────────────────────────────────────────────────────────────

def recovered_seconds(store: MeetingStore, mid: str) -> Optional[float]:
    """Length of the audio a crashed recording left behind, header corrected."""
    p = os.path.join(store.dir(mid), WAV)
    try:
        return repair_wav(p) if os.path.exists(p) else None
    except (OSError, EOFError, wave.Error) as e:
        log.warning("audio of %s unreadable: %s", mid, e)
        return None


def finish_leftovers(store: MeetingStore) -> None:
    """Convert every WAV a previous run left behind (crash, quit while
    converting, failed conversion)."""
    for mid in store.ids():
        folder = store.dir(mid)
        _remove(os.path.join(folder, TMP))
        _remove(os.path.join(folder, WAV + ".part"))   # an upload cut short
        wav = os.path.join(folder, WAV)
        if store.is_live(mid) or not os.path.exists(wav):
            continue
        if _readable(store, mid) and path_of(store, store.get(mid)) == os.path.join(folder, M4A):
            _remove(wav)   # converted, but the app ended before the WAV was removed
        elif recovered_seconds(store, mid) and _readable(store, mid):
            convert(store, mid)


def _readable(store: MeetingStore, mid: str) -> bool:
    try:
        return bool(store.get(mid))
    except (MeetingNotFound, OSError, ValueError):
        return False


def purge_expired(store: MeetingStore, days: int = RETENTION_DAYS) -> list[str]:
    """Remove the audio of meetings older than *days*."""
    limit = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    out = []
    for s in store.list():
        if not store.is_live(s["id"]) and s["started"] < limit and (s["audio"] or {}).get("file"):
            try:
                if remove(store, s["id"], "expired"):
                    out.append(s["id"])
            except (OSError, ValueError, MeetingNotFound) as e:
                log.warning("could not expire the audio of %s: %s", s["id"], e)
    return out
