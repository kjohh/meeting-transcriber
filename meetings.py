"""The meeting library: one folder per recording or uploaded file.

    <user data dir>/meetings/<id>/
        meeting.json            everything about the meeting, including its lines
        meeting.damaged.json    one that could not be read, set aside when it was replaced
        audio.wav / audio.m4a   the recording (see meeting_audio.py)
        versions/<id>.json      transcripts replaced by a re-transcription

This module owns the files and nothing else: it knows nothing about Flask,
Whisper or the audio threads. A meeting is a plain dict. While this process is
writing one (recording, uploading, re-transcribing) the store hands out that
same dict every time, so an edit and a newly transcribed line can't overwrite
each other; all others are read from disk on demand.

Every read-modify-write happens under MeetingStore.lock. Disk I/O happens under
it too, so never take it in an audio callback or while holding app._buf_lock.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Callable, Iterator, Optional

log = logging.getLogger("mt")

SCHEMA = 1
_ID_RE = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")

# Every field with its default. Also what fills the gaps when a file written by
# another version (or edited by hand) misses some.
_DEFAULTS: dict[str, Any] = {
    "schema": SCHEMA,
    "id": "",
    "kind": "recording",     # "recording" | "upload"
    "title": "",
    "filename": "",          # uploads: the original file's name
    "started": "",           # local time, ISO 8601, seconds
    "ended": None,           # None while recording (and after a crash, until recovered)
    "interrupted": False,    # the app died before the meeting was ended
    "duration": 0.0,         # seconds of audio, pauses not counted
    "language": "auto",
    "backend": "local",
    "model": "",
    "clock": [],             # [[audio seconds, epoch]] at the start and each resume
    "sys_speech": None,      # seconds of remote speech heard; None = no separate streams
    "sys_lost_at": None,     # audio seconds at which system audio was given up on
    "sys_gaps": [],          # [from, to]: stretches without it, before it came back
    "audio": None,           # see meeting_audio.py; None = none was ever kept
    "event": None,           # its calendar entry {title, start, end, people}; {} = none; None = not looked up
    "event_title": "",       # the title taken from it, to tell it from one the user typed
    "event_guess": False,    # looked up when the recording had only just started
    "unsaved": False,        # shown on the page and not exported yet (old "draft")
    "lines": [],
}
_LINE_DEFAULTS: dict[str, Any] = {"ts": "", "text": "", "tr": "", "tag": "",
                                  "start": None, "end": None, "source": ""}

# In-person meeting: nobody was heard on system audio, so everyone in the room
# is on the microphone and "mic" does not mean "me". A little is tolerated: a
# notification sound can pass for a syllable.
IN_PERSON_MAX_SYS_SPEECH = 1.0


class MeetingNotFound(KeyError):
    pass


class MeetingDamaged(ValueError):
    """The folder is there, but its meeting.json is not, or can't be read."""


class NotSaved(OSError):
    """The change is not on disk, and not in memory either."""


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def new_id(when: Optional[datetime] = None) -> str:
    return (when or datetime.now()).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)


def make_line(**fields) -> dict:
    return {**_LINE_DEFAULTS, **fields}


def in_person(m: dict) -> Optional[bool]:
    """None when the sources are unknown (uploads, migrated drafts)."""
    if m.get("sys_speech") is None:
        return None
    return m["sys_speech"] < IN_PERSON_MAX_SYS_SPEECH


def default_title(m: dict) -> str:
    if m["kind"] == "upload" and m.get("filename"):
        return os.path.splitext(m["filename"])[0] or m["filename"]
    return "會議 " + m["started"].replace("T", " ")[:16]


F_BARRIERFSYNC = 85     # <sys/fcntl.h>; not in Python's fcntl


def _to_disk(fd: int) -> None:
    """What is in the file gets to the disk before anything written after it.
    On macOS fsync() alone doesn't promise that: the drive may reorder. Under
    1 ms; waiting until it is really there (F_FULLFSYNC) takes 4 to 12."""
    try:
        fcntl.fcntl(fd, F_BARRIERFSYNC)
    except OSError:             # not on every kind of volume
        os.fsync(fd)


def write_json(path: str, data: Any) -> None:
    """Replace *path* in one step, readable by this user only: a crash or a
    power cut leaves either the old file or the new one."""
    tmp = path + ".tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
            f.flush()
            _to_disk(f.fileno())
        os.replace(tmp, path)
    except OSError:
        try:
            os.unlink(tmp)      # half a file takes room on a full disk
        except OSError:
            pass
        raise


def move_to_trash(path: str) -> None:
    from Foundation import NSURL, NSFileManager
    ok, _, err = NSFileManager.defaultManager().trashItemAtURL_resultingItemURL_error_(
        NSURL.fileURLWithPath_(path), None, None)
    if not ok:
        raise OSError(str(err.localizedDescription()) if err else "could not move to Trash")


def _normalise(m: Any, mid: str) -> dict:
    """A meeting as the rest of the app expects it, or ValueError."""
    if not isinstance(m, dict) or not isinstance(m.get("lines", []), list):
        raise ValueError("not a meeting")
    out = {**json.loads(json.dumps(_DEFAULTS)), **m, "id": mid}
    out["lines"] = [make_line(**l) for l in out["lines"] if isinstance(l, dict)]
    if not isinstance(out["started"], str) or not out["started"]:
        out["started"] = datetime.strptime(mid[:15], "%Y%m%d-%H%M%S").isoformat()
    out["title"] = str(out["title"] or default_title(out))
    return out


class MeetingStore:
    def __init__(self, root: str, trash: Callable[[str], None] = move_to_trash,
                 on_unsaved: Callable[[bool], None] = lambda on: None) -> None:
        # Everything this class moves or deletes is <root>/<id>[/<name>], with
        # all three checked, so that a wrong value can't reach other files.
        if not root or not os.path.isabs(root) or not os.path.normpath(root).strip(os.sep):
            raise ValueError(f"not a usable library folder: {root!r}")
        self.root = os.path.normpath(root)
        self.lock = threading.RLock()
        self._trash = trash
        self._live: dict[str, dict] = {}            # meetings this process works on
        self._summaries: dict[str, tuple] = {}      # id → (file stamp, summary)
        self._unsaved: set[str] = set()             # live ones that are not on disk as they are
        self._on_unsaved = on_unsaved               # told when there are some, and when there are none left

    # ── Files ──

    def dir(self, mid: str) -> str:
        if not isinstance(mid, str) or not _ID_RE.fullmatch(mid):   # no "", "..", "a/b"
            raise MeetingNotFound(mid)
        path = os.path.join(self.root, mid)
        if os.path.islink(path):    # would lead out of the library
            raise MeetingNotFound(mid)
        return path

    def _file(self, mid: str) -> str:
        return os.path.join(self.dir(mid), "meeting.json")

    def _read(self, mid: str) -> dict:
        path = self._file(mid)
        try:
            with open(path, encoding="utf-8") as f:
                m = _normalise(json.load(f), mid)
            self.summary(m)         # fields of the wrong kind show here
            return m
        except FileNotFoundError:
            if self._remains(mid):
                raise MeetingDamaged(mid) from None
            raise MeetingNotFound(mid) from None
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            raise MeetingDamaged(f"{mid}: {type(e).__name__}") from e

    def _remains(self, mid: str) -> bool:
        """Without its meeting.json, does the folder hold anything of a meeting?"""
        try:
            return any(n == "versions" or n in ("audio.wav", "audio.m4a") for n in os.listdir(self.dir(mid)))
        except OSError:
            return False

    def ids(self) -> list[str]:
        try:
            names = os.listdir(self.root)
        except FileNotFoundError:
            return []
        return sorted((n for n in names if _ID_RE.fullmatch(n)), reverse=True)

    # ── One meeting ──

    def create(self, when: Optional[datetime] = None, mid: Optional[str] = None, **fields) -> dict:
        when = when or datetime.now()
        mid = mid or new_id(when)
        m = _normalise({"started": when.isoformat(timespec="seconds"), **fields}, mid)
        with self.lock:
            self._live[mid] = m
            self.save(m)
        return m

    def save(self, m: dict) -> None:
        """Write a live meeting. A full disk must not stop a recording, so a
        failure is only noted: see retry()."""
        with self.lock:
            if self._live.get(m["id"]) is not m:   # deleted meanwhile
                return
            try:
                os.makedirs(self.root, mode=0o700, exist_ok=True)
                os.makedirs(self.dir(m["id"]), mode=0o700, exist_ok=True)
                write_json(self._file(m["id"]), m)
            except OSError as e:
                log.warning("meeting save failed: %s", e)
                self._note_unsaved(m["id"], True)
            else:
                self._note_unsaved(m["id"], False)

    def _note_unsaved(self, mid: str, on: bool) -> None:
        before = bool(self._unsaved)
        (self._unsaved.add if on else self._unsaved.discard)(mid)
        if bool(self._unsaved) != before:
            self._on_unsaved(not before)

    def unsaved(self) -> bool:
        """Is there a meeting whose last change is not on disk?"""
        return bool(self._unsaved)

    def retry(self) -> bool:
        """Write what could not be written before. True if some still can't."""
        with self.lock:
            for mid in list(self._unsaved):
                self.save(self._live[mid])
            return bool(self._unsaved)

    def get(self, mid: str) -> dict:
        """The live dict, or a fresh copy from disk. Don't modify the result;
        use edit(). Raises MeetingDamaged, so that nothing that runs by itself
        takes a stand-in for the meeting and writes it over the broken file."""
        with self.lock:
            return self._live.get(mid) or self._read(mid)

    def look(self, mid: str) -> dict:
        """get() for showing: a meeting that can't be read comes as a stand-in
        marked "damaged", with what its folder still tells."""
        with self.lock:
            try:
                return self.get(mid)
            except (MeetingDamaged, OSError):
                return {**_normalise({}, mid), "damaged": True}

    def snapshot(self, mid: str) -> dict:
        with self.lock:
            m = self.look(mid)
            return {**m, "lines": [dict(l) for l in m["lines"]]}

    def exists(self, mid: str) -> bool:
        with self.lock:
            return mid in self._live or os.path.isdir(self.dir(mid))

    def is_live(self, mid: str) -> bool:
        with self.lock:
            return mid in self._live

    def open(self, mid: str) -> dict:
        """Make a stored meeting live."""
        with self.lock:
            return self._live.setdefault(mid, self.get(mid))

    @contextmanager
    def edit(self, mid: str) -> Iterator[dict]:
        """with store.edit(id) as m: change it; written when the block ends.
        A live meeting is save()d, so what can't be written now is kept and
        written later. Any other exists only on disk: a failed write raises."""
        with self.lock:
            m = self.get(mid)
            yield m
            if self._live.get(mid) is m:
                return self.save(m)
            try:
                write_json(self._file(mid), m)
            except OSError as e:
                raise NotSaved(*e.args) from e

    def discard(self, mid: str) -> None:
        """Remove a meeting that turned out to be empty."""
        with self.lock:
            self._live.pop(mid, None)
            self._note_unsaved(mid, False)
            try:
                os.unlink(self._file(mid))
                os.rmdir(self.dir(mid))
            except OSError:
                pass

    def delete(self, mid: str) -> None:
        """Move the folder to the Trash. ("Put Back" in Finder restores it.)"""
        with self.lock:
            if not os.path.isdir(self.dir(mid)):
                raise MeetingNotFound(mid)
            self._trash(self.dir(mid))
            self._live.pop(mid, None)
            self._note_unsaved(mid, False)
            self._summaries.pop(mid, None)

    def trash_file(self, mid: str, name: str) -> None:
        """Move one file of a meeting to the Trash."""
        if not name or name in (".", "..") or os.path.basename(name) != name:
            raise ValueError(f"not a file name: {name!r}")
        self._trash(os.path.join(self.dir(mid), name))

    # ── All meetings ──

    def summary(self, m: dict) -> dict:
        out = {k: v for k, v in m.items() if k not in ("lines", "clock", "schema", "unsaved",
                                                       "event", "event_title", "event_guess", "sys_gaps")}
        out["line_count"] = sum(1 for l in m["lines"] if l.get("tag") != "dropped")
        out["in_person"] = in_person(m)
        return out

    def _each(self) -> Iterator[dict]:
        """Every readable meeting, newest first. One bad file is skipped."""
        for mid in self.ids():
            try:
                yield self.get(mid)
            except MeetingNotFound:
                continue
            except (OSError, ValueError, TypeError) as e:
                log.warning("meeting %s unreadable, skipped: %s", mid, e)

    def list(self) -> list[dict]:
        """Summaries, newest first. One that can't be read is there too, marked
        "damaged": its recording may be fine, and gone without a word it would
        look deleted."""
        out = []
        for mid in self.ids():
            try:
                with self.lock:
                    if mid in self._live:
                        out.append(self.summary(self._live[mid]))
                        continue
                    try:
                        st = os.stat(self._file(mid))
                        stamp = (st.st_mtime_ns, st.st_size)
                    except FileNotFoundError:
                        stamp = None
                    cached = self._summaries.get(mid)
                    if not cached or cached[0] != stamp or stamp is None:
                        m = self.look(mid)
                        if m.get("damaged") and not cached:
                            log.warning("meeting %s can't be read", mid)
                        cached = (stamp, self.summary(m))
                        self._summaries[mid] = cached
                    out.append(dict(cached[1]))
            except MeetingNotFound:
                continue
            except (OSError, ValueError, TypeError) as e:
                log.warning("meeting %s unreadable, skipped: %s", mid, e)
        out.sort(key=lambda s: (s["started"], s["id"]), reverse=True)
        return out

    def search(self, query: str) -> list[dict]:
        """Meetings whose title, lines or translations contain *query* (case ignored):
        [{"meeting": summary, "title_match": bool, "lines": [index, …],
        "snippet": the first matching text}]."""
        q = query.strip().casefold()
        if not q:
            return []
        out = []
        for m in self._each():
            with self.lock:
                hits = [i for i, l in enumerate(m["lines"])
                        if q in str(l["text"]).casefold() or q in str(l["tr"]).casefold()]
                in_title = q in m["title"].casefold()
                if hits or in_title:
                    out.append({"meeting": self.summary(m), "title_match": in_title, "lines": hits,
                                "snippet": next((t for i in hits[:1] for t in (m["lines"][i]["text"], m["lines"][i]["tr"])
                                                 if q in str(t).casefold()), "")})
        out.sort(key=lambda r: (r["meeting"]["started"], r["meeting"]["id"]), reverse=True)
        return out

    # ── Earlier versions of a transcript ──

    def _versions_dir(self, mid: str) -> str:
        return os.path.join(self.dir(mid), "versions")

    def _version_file(self, mid: str, vid: str) -> str:
        if not _ID_RE.fullmatch(vid or ""):
            raise MeetingNotFound(vid)
        return os.path.join(self._versions_dir(mid), vid + ".json")

    def versions(self, mid: str) -> list[dict]:
        """Newest first, with their lines."""
        try:
            names = sorted(os.listdir(self._versions_dir(mid)), reverse=True)
        except FileNotFoundError:
            return []
        out = []
        for n in names:
            vid, ext = os.path.splitext(n)
            if ext != ".json" or not _ID_RE.fullmatch(vid):
                continue
            try:
                with open(os.path.join(self._versions_dir(mid), n), encoding="utf-8") as f:
                    v = json.load(f)
                out.append({**v, "id": vid, "lines": [make_line(**l) for l in v["lines"]]})
            except (OSError, ValueError, TypeError, KeyError) as e:
                log.warning("version %s of %s unreadable, skipped: %s", vid, mid, e)
        return out

    _VERSION_FIELDS = ("language", "backend", "model", "sys_speech")

    def replace_lines(self, mid: str, lines: list[dict], **fields) -> Optional[str]:
        """Swap in a new transcript. The one it replaces, including whatever
        the user edited up to this moment, is written to versions/ first; if
        that fails nothing changes. Returns the kept version's id. This is also
        how a damaged meeting gets a transcript again, and only because the
        user asked for one; the broken file is set aside."""
        with self.lock:
            m = self.look(mid)
            if m.pop("damaged", False):
                self._set_aside(mid)
            kept = None
            if m["lines"] and not any(v["lines"] == m["lines"] for v in self.versions(mid)):
                kept = new_id()
                os.makedirs(self._versions_dir(mid), mode=0o700, exist_ok=True)
                write_json(self._version_file(mid, kept),
                           {"schema": SCHEMA, "replaced": now_iso(), "lines": m["lines"],
                            **{k: m[k] for k in self._VERSION_FIELDS}})
            before = {k: m[k] for k in ("lines", *fields)}
            m.update(lines=lines, **fields)
            try:
                write_json(self._file(mid), m)
            except OSError as e:
                m.update(before)
                raise NotSaved(*e.args) from e
            self._note_unsaved(mid, False)
            return kept

    def _set_aside(self, mid: str) -> None:
        """A second name for the broken file, so that writing a new one leaves
        it there. Never two for the same content, never one over another."""
        path, n = self._file(mid), 1
        if not os.path.exists(path):
            return
        while True:
            aside = os.path.join(self.dir(mid), "meeting.damaged%s.json" % ("" if n == 1 else f"-{n}"))
            try:
                return os.link(path, aside)
            except FileExistsError:
                if os.path.samefile(path, aside):
                    return
                n += 1

    def restore_version(self, mid: str, vid: str, **fields) -> Optional[str]:
        self._version_file(mid, vid)  # validates the id
        v = next((v for v in self.versions(mid) if v["id"] == vid), None)
        if v is None:
            raise MeetingNotFound(vid)
        return self.replace_lines(mid, v["lines"],
                                  **{k: v[k] for k in self._VERSION_FIELDS if k in v}, **fields)

    # ── Launch ──

    def recover(self, audio_seconds: Callable[[str], Optional[float]]) -> list[str]:
        """Close meetings the previous run didn't get to end. *audio_seconds*
        gives the length of a meeting's audio file, if it has one."""
        out = []
        for m in list(self._each()):
            if m["ended"] is not None or m["id"] in self._live:
                continue
            length = audio_seconds(m["id"]) or 0.0
            length = max([length, m["duration"] or 0.0, *(l["end"] or 0.0 for l in m["lines"])])
            started = datetime.fromisoformat(m["started"])
            at, epoch = m["clock"][-1] if m["clock"] else (0.0, started.timestamp())
            ended = datetime.fromtimestamp(epoch + max(0.0, length - at))
            try:
                with self.edit(m["id"]) as e:
                    e.update(ended=max(started, ended).isoformat(timespec="seconds"),
                             duration=round(length, 2), interrupted=True)
                    if (e["audio"] or {}).get("file"):
                        e["audio"]["state"] = "converting"   # finish_leftovers() does it
                out.append(m["id"])
            except OSError as err:
                log.warning("could not close meeting %s: %s", m["id"], err)
        return out

    def migrate_draft(self, path: str) -> Optional[str]:
        """Turn the single autosaved transcript of older versions into a
        meeting. The draft is removed only once the meeting is on disk, and its
        id is derived from the content, so a crash in between can't duplicate
        it. An unreadable draft is set aside, not deleted."""
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            return None
        try:
            d = json.loads(raw)
            lines = [make_line(**{k: str(l.get(k) or "") for k in ("ts", "text", "tr", "tag")})
                     for l in d["lines"]]
            updated = _parse_time(d.get("updated")) or datetime.fromtimestamp(os.path.getmtime(path))
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            log.warning("draft unreadable, set aside: %s", e)
            os.replace(path, path + ".unreadable")
            return None
        if not lines:
            os.unlink(path)
            return None
        started, kind, filename = _draft_origin(lines, updated)
        mid = started.strftime("%Y%m%d-%H%M%S-") + hashlib.sha256(raw).hexdigest()[:6]
        if not os.path.exists(self._file(mid)):
            os.makedirs(self.dir(mid), mode=0o700, exist_ok=True)
            write_json(self._file(mid), _normalise({
                "kind": kind, "filename": filename, "lines": lines,
                "started": started.isoformat(timespec="seconds"),
                "ended": updated.isoformat(timespec="seconds"),
                "duration": 0.0 if kind == "upload" else (updated - started).total_seconds(),
                "unsaved": not d.get("saved"),
            }, mid))
        self._read(mid)  # raises, and so keeps the draft, if it can't be read back
        os.unlink(path)
        log.info("moved the autosaved transcript into the meeting library")
        return mid


def _parse_time(s: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def _draft_origin(lines: list[dict], updated: datetime) -> tuple[datetime, str, str]:
    """(start time, kind, filename) of an old draft. Recorded lines carry a
    wall-clock time without a date, uploaded ones a file name and an offset."""
    tags = {l["tag"] for l in lines} - {"dropped"}
    if len(tags) == 1 and "" not in tags:
        return updated, "upload", tags.pop()
    first = next((l["ts"] for l in lines if not l["tag"]), "")
    try:
        t = datetime.strptime(first, "%H:%M:%S").time()
    except ValueError:
        return updated, "recording", ""
    started = datetime.combine(updated.date(), t)
    if started > updated:            # the meeting ran past midnight
        started -= timedelta(days=1)
    return started, "recording", ""
