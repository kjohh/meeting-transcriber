"""Who is speaking: the person at this Mac (microphone) or the remote side
(system audio).

The two streams are recorded separately and only mixed for Whisper, so each
piece of transcribed text can be labelled by asking which stream had speech at
that moment. Nothing here transcribes; it only reads the two waveforms.

The hard part is echo. Without headphones the remote voice comes out of the
speakers and back in through the microphone, so "both streams have speech" may
be one person or two. Echo is the *same* signal, delayed and filtered, so it
shows up as a sharp peak in the cross-correlation of the two waveforms; two
people talking at once don't have one. Where echo is present, its loudness is
predicted from the system audio, and only what is clearly louder than that
counts as someone talking into the microphone.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Optional, Sequence

import numpy as np

SAMPLE_RATE = 16000
FRAME = 512                     # samples per decision (32 ms), same as the VAD
FRAME_S = FRAME / SAMPLE_RATE

MIC, SYS, UNKNOWN = "mic", "sys", ""

# ── Echo ──
ECHO_LAG_MIN = -0.15            # s. The echo can only be later, but the two
ECHO_LAG_MAX = 0.60             # streams aren't started on the same sample.
ECHO_PEAK = 7.5                 # correlation peak (in standard deviations of the
                                # rest of the window) that counts as the same
                                # signal. Unrelated voices stay below 6.
ECHO_DECAY = 0.75               # per frame: how fast a room lets go of a sound
ECHO_MARGIN = 2.2               # mic must be this much louder than the predicted
                                # echo to count as someone talking
ECHO_MEMORY = 6                 # blocks an estimate stays usable without new evidence

# ── Labels ──
MIN_TALK = 0.25                 # s. Less than this of the other source inside a
                                # segment is a cough or a detector blip
MIN_SHARE = 0.15                # …and so is less than this share of its speech
CUT_COST = 0.15                 # price of a cut inside a clause, as a share of the text
MIN_TURN = 0.4                  # s of talk that make a turn, when cutting between words

SpeechFn = Callable[[np.ndarray], np.ndarray]


def frame_rms(audio: np.ndarray) -> np.ndarray:
    n = len(audio) // FRAME
    return np.sqrt(np.mean(audio[: n * FRAME].reshape(n, FRAME) ** 2, axis=1) + 1e-12)


@dataclass
class Activity:
    """Per-FRAME view of one block of audio. mic/sys: is that side talking?
    (echo already removed from mic). mic_level/sys_level: loudness relative to
    that side's usual speaking level, so the two can be compared."""
    mic: np.ndarray
    sys: np.ndarray
    mic_level: np.ndarray
    sys_level: np.ndarray
    echo: bool = False

    @property
    def sys_speech(self) -> float:
        return float(np.count_nonzero(self.sys)) * FRAME_S

    def slice(self, start: float, end: float) -> tuple[int, int]:
        n = len(self.mic)
        a = min(max(0, int(start / FRAME_S)), max(0, n - 1))
        return a, min(n, max(a + 1, int(np.ceil(end / FRAME_S))))

    def talk(self, start: float, end: float) -> tuple[float, float]:
        """(mic, sys) weighted seconds of talk between two times. While both
        talk, only the louder one counts: that is the one Whisper wrote down."""
        a, b = self.slice(start, end)
        m, s = self.mic[a:b], self.sys[a:b]
        both = m & s
        louder = self.mic_level[a:b] > self.sys_level[a:b]
        return (float(np.count_nonzero((m & ~both) | (both & louder))) * FRAME_S,
                float(np.count_nonzero((s & ~both) | (both & ~louder))) * FRAME_S)


def concat(parts: Sequence[Activity]) -> Activity:
    if len(parts) == 1:
        return parts[0]
    return Activity(*(np.concatenate([getattr(p, f) for p in parts]) if parts else np.zeros(0)
                      for f in ("mic", "sys", "mic_level", "sys_level")),
                    echo=any(p.echo for p in parts))


def find_echo(mic: np.ndarray, sys: np.ndarray) -> tuple[float, int]:
    """(peak height in standard deviations, lag in samples) of *sys* inside
    *mic*. Phase-only cross-correlation: insensitive to loudness and to what
    the room does to the tone, and unrelated voices don't produce a peak."""
    n = 1 << int(np.ceil(np.log2(len(mic) + len(sys))))
    m, s = np.fft.rfft(mic, n), np.fft.rfft(sys, n)
    cross = m * np.conj(s)
    mag = np.abs(cross)
    # Bins where either side has nothing (above the call's bandwidth, hum) are
    # only noise once whitened.
    keep = mag > np.percentile(mag, 40)
    freq = np.fft.rfftfreq(n, 1 / SAMPLE_RATE)
    keep &= (freq > 150) & (freq < 4000)
    cc = np.fft.irfft(np.where(keep, cross / (mag + 1e-20), 0), n)
    lo, hi = int(ECHO_LAG_MIN * SAMPLE_RATE), int(ECHO_LAG_MAX * SAMPLE_RATE)
    window = np.concatenate([cc[lo:], cc[:hi]])
    k = int(np.argmax(np.abs(window)))
    return float(abs(window[k]) / (np.std(window) + 1e-20)), k + lo


class SourceLabeler:
    """Follows one meeting, block by block (a block is a transcription chunk,
    or up to 30 s of a stored recording). Keeps the echo path and both sides'
    speaking levels between blocks, because a short block may not contain
    enough of either."""

    def __init__(self, speech: SpeechFn) -> None:
        self._speech = speech       # audio → one bool per FRAME
        self._lag = 0
        self._gain = 0.0
        self._age = ECHO_MEMORY + 1  # blocks since the echo path was measured
        self._mic_ref = self._sys_ref = 0.0
        self.sys_speech = 0.0       # seconds of remote speech so far

    def analyse(self, mic: np.ndarray, sys: np.ndarray) -> Activity:
        n = max(len(mic), len(sys)) // FRAME * FRAME
        mic, sys = (np.pad(a[:n], (0, n - len(a[:n]))) for a in (mic, sys))
        em, es = frame_rms(mic), frame_rms(sys)
        vm, vs = (self._frames(a, n // FRAME) for a in (mic, sys))
        echo = self._echo_level(mic, sys, em, es, vs)
        talking = vm & (em > echo * ECHO_MARGIN)
        talking = _drop_short(talking, 3)  # < ~100 ms between echo is a leftover
        self._mic_ref = _level(self._mic_ref, em[talking])
        self._sys_ref = _level(self._sys_ref, es[vs])
        act = Activity(talking, vs, em / (self._mic_ref or 1.0), es / (self._sys_ref or 1.0),
                       echo=bool(echo.any()))
        self.sys_speech += act.sys_speech
        return act

    def _frames(self, audio: np.ndarray, n: int) -> np.ndarray:
        v = np.asarray(self._speech(audio), bool)[:n]
        return np.pad(v, (0, n - len(v)))

    def _echo_level(self, mic, sys, em, es, vs) -> np.ndarray:
        """Loudness the speakers' sound is expected to have in the mic."""
        none = np.zeros(len(em), np.float32)
        if not vs.any():
            self._age += 1
            return none
        if np.count_nonzero(vs) * FRAME_S >= 0.5 and em.max() > 1e-5:
            peak, lag = find_echo(mic, sys)
            if peak >= ECHO_PEAK:
                spread = self._spread(es, lag)
                loud = spread > np.median(es[vs]) * 0.7
                if np.count_nonzero(loud) >= 8:
                    # Low percentile: frames where somebody also talks into the
                    # mic are louder than the echo alone and must not raise it.
                    gain = float(np.percentile(em[loud] / spread[loud], 35))
                    fresh = self._age > ECHO_MEMORY
                    self._gain = gain if fresh else 0.5 * self._gain + 0.5 * gain
                    self._lag, self._age = lag, 0
                    return spread * self._gain
        self._age += 1
        if self._age <= ECHO_MEMORY:
            return self._spread(es, self._lag) * self._gain
        return none

    @staticmethod
    def _spread(es: np.ndarray, lag: int) -> np.ndarray:
        """System-audio loudness as the mic hears it: delayed, and ringing on."""
        shift = int(np.floor(lag / FRAME))
        d = np.zeros_like(es)
        if shift >= 0:
            d[shift:] = es[: max(0, len(es) - shift)]   # the block can be shorter than the delay
        else:
            d[:shift] = es[-shift:]
        d[1:] = np.maximum(d[1:], d[:-1])  # the lag falls between two frames
        out = d.copy()
        for i in range(1, len(out)):
            out[i] = max(out[i], out[i - 1] * ECHO_DECAY)
        return out


def _level(prev: float, speech: np.ndarray) -> float:
    if len(speech) < 8:
        return prev
    now = float(np.sqrt(np.mean(speech ** 2)))
    return now if not prev else 0.7 * prev + 0.3 * now


def _drop_short(v: np.ndarray, frames: int) -> np.ndarray:
    """Clear runs of fewer than *frames* True values."""
    if not v.any():
        return v
    edges = np.flatnonzero(np.diff(np.concatenate([[0], v.astype(np.int8), [0]])))
    out = v.copy()
    for a, b in zip(edges[::2], edges[1::2]):
        if b - a < frames:
            out[a:b] = False
    return out


# ─── Text → source ────────────────────────────────────────────────────────────

@dataclass
class Segment:
    """A piece of transcribed text; times are seconds into its audio."""
    start: float
    end: float
    text: str
    source: str = UNKNOWN


_CLAUSE_END = frozenset("。.!?！？,，、;；")
_CJK = re.compile(r"[一-鿿぀-ヿ]")
# A "." or "," inside a number ("3.5", "1,000") doesn't end a clause.
_CLAUSES = re.compile(r".*?(?:[。!?！？，、;；]|[.,](?!\d))+\s*|.+$", re.S)
_WORDS = re.compile(r"[一-鿿぀-ヿ][^\w\s]*\s*|[^\s一-鿿぀-ヿ]+\s*|\s+")


def _weight(text: str) -> int:
    """Roughly how long a text takes to say: one CJK character is about as
    long as three Latin letters."""
    return sum(3 if _CJK.match(c) else 1 for c in text) or 1


def _place(seg: Segment, parts: list[str], act: Activity) -> list[Segment]:
    """Give each part of a segment's text a time, by spreading the text evenly
    over the frames in which somebody talks. (Measured on synthetic dialogue,
    this labels as well as the decoder's own token times, and it works for
    both backends.)"""
    a, b = act.slice(seg.start, seg.end)
    speech = np.flatnonzero(act.mic[a:b] | act.sys[a:b])
    if len(parts) < 2 or not len(speech):
        return [seg]
    w = np.array([_weight(p) for p in parts], float)
    at = np.concatenate([[0], np.cumsum(w)[:-1]]) / w.sum()
    starts = [seg.start] + [float(a + speech[min(len(speech) - 1, int(x * len(speech)))]) * FRAME_S
                            for x in at[1:]]
    ends = starts[1:] + [seg.end]
    return [Segment(s, max(s, e), p) for s, e, p in zip(starts, ends, parts)]


def _source(act: Activity, start: float, end: float) -> tuple[str, bool]:
    """(who talks most between two times, does the other side talk too?)"""
    m, s = act.talk(start, end)
    if m + s <= 0:
        return UNKNOWN, False
    less = min(m, s)
    return (MIC if m > s else SYS), less >= MIN_TALK and less >= MIN_SHARE * (m + s)


def _turns(act: Activity, start: float, end: float) -> list[tuple[float, str]]:
    """[(from when, who)] between two times, or [] when the two talk over each
    other: then there is no moment at which the speaker changes."""
    a, b = act.slice(start, end)
    m, s = act.mic[a:b], act.sys[a:b]
    if np.count_nonzero(m & s) > 0.2 * min(np.count_nonzero(m), np.count_nonzero(s)):
        return []
    need = int(MIN_TURN / FRAME_S)
    turns: list[tuple[float, str]] = []
    for i in range(a, b):
        who = MIC if act.mic[i] else SYS if act.sys[i] else UNKNOWN
        if who and (not turns or turns[-1][1] != who):
            own = act.mic if who == MIC else act.sys
            if np.count_nonzero(own[i: i + 2 * need]) >= need:
                turns.append((i * FRAME_S, who))
    return turns


def _merge(parts: list[Segment]) -> list[Segment]:
    runs: list[Segment] = []
    for p in parts:
        if runs and p.source in (UNKNOWN, runs[-1].source):
            runs[-1].end, runs[-1].text = p.end, runs[-1].text + p.text
        else:
            runs.append(p)
    return runs


def _deal(seg: Segment, turns: list[tuple[float, str]], act: Activity) -> list[Segment]:
    """Deal the words of a segment out to its turns, in order, so that each
    turn gets about the share of the text that it has of the talking. Cutting
    inside a clause costs extra, so cuts land on punctuation unless there is
    none; a turn may also stay empty (not everything said gets transcribed, and
    the segment may reach a little into the next person's turn)."""
    words = _WORDS.findall(seg.text)
    n = len(words)
    at = np.concatenate([[0], np.cumsum([_weight(w) for w in words])]).astype(float)
    at /= at[-1]
    cut = np.array([0.0] + [0.0 if w.strip()[-1:] in _CLAUSE_END else CUT_COST for w in words])
    ends = [t for t, _ in turns[1:]] + [seg.end]
    talk = np.array([act.talk(t, e)[0 if who == MIC else 1] for (t, who), e in zip(turns, ends)])
    talk /= talk.sum() or 1.0

    # cost[last][i]: cheapest way to have placed the first i words, the most
    # recent of them with *last*. back[...] remembers how.
    length = at[None, :] - at[:, None]                       # [from, to]
    valid = length > 0
    cost = {who: np.full(n + 1, np.inf) for who in (UNKNOWN, MIC, SYS)}
    cost[UNKNOWN][0] = 0.0
    back: list[dict] = []
    for (_, who), share in zip(turns, talk):
        new, step = {}, {}
        for last, c in cost.items():                         # leave this turn empty
            new[last], step[last] = c + share, [(last, i) for i in range(n + 1)]
        for last, c in cost.items():
            change = cut if last not in (UNKNOWN, who) else 0.0
            total = np.where(valid, (c + change)[:, None] + np.abs(length - share), np.inf)
            best = np.argmin(total, axis=0)
            for i in np.flatnonzero(total[best, np.arange(n + 1)] < new[who]):
                new[who][i], step[who][i] = total[best[i], i], (last, int(best[i]))
        cost = new
        back.append(step)
    last, i = min((MIC, SYS), key=lambda who: cost[who][n]), n
    out: list[Segment] = []
    for j in range(len(turns) - 1, -1, -1):
        prev, h = back[j][last][i]
        if h < i:
            out.append(Segment(turns[j][0], ends[j], "".join(words[h:i]), last))
        last, i = prev, h
    return _merge(out[::-1])


def _split(seg: Segment, act: Activity) -> list[Segment]:
    """Cut a segment in which both sides talk: where the turns change, or, if
    they talk over each other, clause by clause to whoever is louder."""
    turns = _turns(act, seg.start, seg.end)
    if len(turns) > 1:
        return _deal(seg, turns, act)
    clauses = _place(seg, _CLAUSES.findall(seg.text), act)
    for c in clauses:
        c.source, _ = _source(act, c.start, c.end)
    return _merge(clauses)


def label(segments: Sequence[Segment], act: Activity) -> list[Segment]:
    """Give every segment a source, cutting the ones in which the speaker
    changes. The texts, put back together, are exactly what came in."""
    out: list[Segment] = []
    for seg in segments:
        source, mixed = _source(act, seg.start, seg.end)
        out.extend(_split(seg, act) if mixed else [Segment(seg.start, seg.end, seg.text, source)])
    # Text placed where nobody was heard (Whisper's times are approximate):
    # whoever was talking next to it.
    for i, seg in enumerate(out):
        if seg.source == UNKNOWN:
            seg.source = (_source(act, seg.start - 0.5, seg.end + 0.5)[0]
                          or (out[i - 1].source if i else UNKNOWN))
    for a, b in zip(reversed(out[:-1]), reversed(out[1:])):
        a.source = a.source or b.source
    return out
