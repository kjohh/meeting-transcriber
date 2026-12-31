"""The entry in macOS Calendar that a recording belongs to, for the export.

Read with EventKit through pyobjc's own bridge (objc.loadBundle), so there is no
package to add. app.py imports this only when an export wants the details; the
framework is loaded by the first look at the calendar, not by the import.

Nothing here may hold up or spoil an export: every way it can go wrong ends in
a state and no event. States:
    found    there is an event
    none     nothing in the calendar at that time
    ask      macOS has not asked the user yet; only ask() makes it ask
    denied   switched off in System Settings
    off      EventKit failed or took too long
Only the title, the times and the names leave this module: no addresses, notes,
places or links.
"""
from __future__ import annotations

import logging
import re
import threading
from typing import Optional

log = logging.getLogger("mt")

TIMEOUT = 3.0           # for one look at the calendar
ASK_TIMEOUT = 120.0     # for the user to answer macOS's question

_EVENTS = 0             # EKEntityTypeEvent
_STATUS = {0: "ask", 1: "denied", 2: "denied", 3: "granted", 4: "ask"}   # 4: may only add events
_CANCELLED = 3          # EKEventStatusCanceled
_DECLINED = 3           # EKParticipantStatusDeclined
_NOT_PEOPLE = (2, 3)    # EKParticipantTypeRoom, …Resource

_stuck: Optional[threading.Thread] = None    # a look that never came back


# ── Which event ──

def pick(events: list[dict], start: float, end: float) -> Optional[dict]:
    """The event that shares the most time with the recording. Within a fifth
    of the best counts as equal: a meeting that ran over by some minutes would
    otherwise lose to a "focus time" of half a day. Among equals, one the user
    is invited to (not a colleague's shared calendar), then the most people,
    then the closest fit."""
    end = max(end, start + 1)

    def shared(e):
        return min(end, e["end"]) - max(start, e["start"])

    # Touching is not enough: the end of the previous meeting is not this one.
    fits = [e for e in events if not e["all_day"] and not e["declined"]
            and shared(e) > 0 and shared(e) >= min(end - start, e["end"] - e["start"]) / 4]
    if not fits:
        return None
    best = max(map(shared, fits))
    return max((e for e in fits if shared(e) >= best * .8),
               key=lambda e: (e["mine"], len(e["people"]),
                              shared(e) / (max(end, e["end"]) - min(start, e["start"]))))


# ASCII on purpose: in Chinese there is often no space around a link.
_LINK = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.|(?:[a-z0-9-]+\.)+[a-z]{2,}/)(?:(?![<>()\[\]])[!-~])*", re.I)
_ADDRESS = re.compile(r"(?:mailto:)?([a-z0-9._%+'-]*)@(?:[a-z0-9-]+\.)+[a-z0-9-]+", re.I)


def clean(text: Optional[str]) -> str:
    """One line without links and email addresses."""
    text = _ADDRESS.sub(" ", _LINK.sub(" ", str(text or "")))
    return " ".join(re.sub(r"<\s*>|\(\s*\)|\[\s*\]", " ", text).split()).strip(" ,;:|-")


def person(name: Optional[str], address: str = "") -> str:
    """How an attendee appears. One that is only an email address appears as
    the part before the @: often enough the name, and not an address."""
    if shown := clean(name):
        return shown
    found = _ADDRESS.search(str(name or "")) or _ADDRESS.search(address)
    return found.group(1) if found else ""


# ── EventKit ──

def _store_class():
    import objc
    objc.loadBundle("EventKit", {}, scan_classes=False,
                    bundle_path="/System/Library/Frameworks/EventKit.framework")
    # What the bridge can't know without the PyObjC package: the block's type.
    objc.registerMetaDataForSelector(
        b"EKEventStore", b"requestFullAccessToEventsWithCompletion:",
        {"arguments": {2: {"callable": {"retval": {"type": b"v"}, "arguments": {
            0: {"type": b"^v"}, 1: {"type": objc._C_NSBOOL}, 2: {"type": b"@"}}}}}})
    return objc.lookUpClass("EKEventStore")


def _declared() -> bool:
    """macOS refuses, or ends, a process that asks without saying why. Running
    from source there is no Info.plist to say it, so nothing is asked there."""
    from Foundation import NSBundle
    return bool(NSBundle.mainBundle().objectForInfoDictionaryKey_("NSCalendarsFullAccessUsageDescription"))


def _access(store_class) -> str:
    state = _STATUS.get(int(store_class.authorizationStatusForEntityType_(_EVENTS)), "off")
    return "off" if state == "ask" and not _declared() else state


def _plain(e) -> dict:
    guests = list(e.attendees() or [])
    host = e.organizer()
    names = [person(p.name(), str(p.URL() or "")) for p in guests
             if p.participantType() not in _NOT_PEOPLE]
    return {
        "title": clean(e.title()),
        "start": e.startDate().timeIntervalSince1970(), "end": e.endDate().timeIntervalSince1970(),
        "all_day": bool(e.isAllDay()),
        "declined": e.status() == _CANCELLED or any(
            p.isCurrentUser() and p.participantStatus() == _DECLINED for p in guests),
        "mine": any(p.isCurrentUser() for p in guests + ([host] if host else [])),
        "people": list(dict.fromkeys(n for n in names if n)),
    }


def _look(start: float, end: float) -> tuple[str, Optional[dict]]:
    store_class = _store_class()
    state = _access(store_class)
    if state != "granted":
        return state, None
    from Foundation import NSDate
    store = store_class.alloc().init()
    when = store.predicateForEventsWithStartDate_endDate_calendars_(
        NSDate.dateWithTimeIntervalSince1970_(start), NSDate.dateWithTimeIntervalSince1970_(end), None)
    event = pick([_plain(e) for e in store.eventsMatchingPredicate_(when) or []], start, end)
    return ("found" if event else "none"), event


def find(start: float, end: float) -> tuple[str, Optional[dict]]:
    """(state, event) for a recording between two epochs, within TIMEOUT."""
    global _stuck
    if _stuck is not None and _stuck.is_alive():
        return "off", None          # don't make every export wait for it again
    got = []

    def _do():
        try:
            import objc
            with objc.autorelease_pool():
                got.append(_look(start, end))
        except Exception as e:
            log.warning("calendar not readable: %s", type(e).__name__)

    t = threading.Thread(target=_do, daemon=True, name="calendar")
    t.start()
    t.join(TIMEOUT)
    if t.is_alive():
        _stuck = t
        log.warning("calendar did not answer within %.0f s", TIMEOUT)
    return got[0] if got else ("off", None)


def ask() -> str:
    """Have macOS ask for access and wait for the answer: "granted", or the
    state that find() would give. macOS asks once; later calls just return."""
    try:
        store_class = _store_class()
        state = _access(store_class)
        if state != "ask":
            return state
        store, answered, granted = store_class.alloc().init(), threading.Event(), []

        def _answer(ok, _error):
            granted.append(bool(ok))
            answered.set()

        store.requestFullAccessToEventsWithCompletion_(_answer)
        if not answered.wait(ASK_TIMEOUT):
            return "ask"
        return "granted" if granted[0] else "denied"
    except Exception as e:
        log.warning("could not ask for the calendar: %s", type(e).__name__)
        return "off"
