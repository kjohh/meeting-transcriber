"""Who said it: echo versus two people, and cutting text where the speaker
changes. Voices come from macOS `say`; the room is simulated."""
import unittest

import numpy as np

from _app import A, SR, noise, place, say, silence
import speakers as K

ME = "I think we should ship the simple version first and collect feedback."
THEM = "The export button is hidden when the window is small, so people cannot find it."


def through_the_room(audio, lag=0.08, db=-12, seed=0):
    """What a microphone picks up of the speakers: later, quieter, reverberant."""
    n = SR // 4
    ir = np.random.default_rng(seed).normal(size=n) * np.exp(-6.9 * np.arange(n) / n) * 0.25
    ir[0] = 1
    wet = np.convolve(audio, ir)[: len(audio)] * 10 ** (db / 20)
    return np.concatenate([silence(lag), wet])[: len(audio)].astype(np.float32)


def seg(start, end, text):
    return K.Segment(start, end, text)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.me, cls.them = say("me", ME, -30), say("them", THEM, -22)
        cls.me_s, cls.them_s = len(cls.me) / SR, len(cls.them) / SR

    def analyse(self, mic, sys):
        return K.SourceLabeler(A._speech_frames).analyse(mic + noise(len(mic) / SR, -60)[: len(mic)], sys)


class Echo(Base):
    def test_remote_voice_in_the_mic_is_not_me(self):
        sys = place(8, (1, self.them))
        for lag, db in ((0.02, -3), (0.08, -12), (0.25, -20)):
            with self.subTest(lag=lag, db=db):
                act = self.analyse(through_the_room(sys, lag, db), sys)
                self.assertTrue(act.echo)
                mic, remote = act.talk(0, 8)
                self.assertLess(mic, 0.2)
                self.assertGreater(remote, 0.7 * self.them_s)

    def test_i_am_still_heard_between_echoes(self):
        sys = place(12, (1, self.them))
        me_at = 1.5 + self.them_s
        mic = through_the_room(sys) + place(12, (me_at, self.me))
        act = self.analyse(mic, sys)
        self.assertGreater(act.talk(me_at, me_at + self.me_s)[0], 0.7 * self.me_s)
        self.assertEqual(K.label([seg(1, 1 + self.them_s, THEM), seg(me_at, me_at + self.me_s, ME)], act)[0].source, "sys")
        self.assertEqual(K.label([seg(me_at, me_at + self.me_s, ME)], act)[0].source, "mic")

    def test_two_people_at_once_is_not_echo(self):
        sys, mic = place(8, (1, self.them)), place(8, (1, self.me))
        act = self.analyse(mic, sys)
        self.assertFalse(act.echo)
        a, b = act.slice(1.5, 1 + min(self.me_s, self.them_s) - 0.5)
        self.assertGreater(np.mean(act.mic[a:b]), 0.6)
        self.assertGreater(np.mean(act.sys[a:b]), 0.6)

    def test_talking_over_each_other_goes_to_the_dominant_one(self):
        """Both at once, no echo; one of them mumbles compared to how loud
        they usually are."""
        for quiet, want in (("mic", "sys"), ("sys", "mic")):
            lab = K.SourceLabeler(A._speech_frames)
            lab.analyse(place(5, (0.2, self.me)), silence(5))      # learn both levels
            lab.analyse(silence(6), place(6, (0.2, self.them)))
            me, them = (self.me * 0.1, self.them) if quiet == "mic" else (self.me, self.them * 0.1)
            act = lab.analyse(place(5, (0.2, me)), place(5, (0.2, them)))
            self.assertEqual(K.label([seg(0.2, 3.5, "some words")], act)[0].source, want)

    def test_a_block_shorter_than_the_delay(self):
        """The end of a stored recording, or of a 120 s piece of it: any
        length can come up, and one that failed took the whole job with it."""
        for lag in (0.2, 0.4):
            lab = K.SourceLabeler(A._speech_frames)
            sys = place(8, (1, self.them))
            self.assertTrue(lab.analyse(through_the_room(sys, lag), sys).echo)
            for frames in range(1, 16):
                rest = self.them[: frames * K.FRAME]
                with self.subTest(lag=lag, frames=frames):
                    self.assertEqual(len(lab.analyse(rest, rest).mic), frames)
                lab._age = 0
        np.testing.assert_allclose(K.SourceLabeler._spread(np.ones(3), 2 * K.FRAME), [0, 0, 1])

    def test_echo_path_is_remembered_for_a_short_answer(self):
        lab = K.SourceLabeler(A._speech_frames)
        sys = place(8, (1, self.them))
        lab.analyse(through_the_room(sys), sys)
        yes = place(2, (0.5, say("them", "Yes.", -22)))
        act = lab.analyse(through_the_room(yes), yes)
        self.assertEqual(K.label([seg(0.4, 1.2, "Yes.")], act)[0].source, "sys")


class Cutting(Base):
    """me, them, me: 0.5 s apart."""

    def setUp(self):
        self.answer = say("me", "Okay, sounds good.", -30)
        t1 = 0.5 + self.me_s + 0.5
        t2 = t1 + self.them_s + 0.5
        self.total = t2 + len(self.answer) / SR + 0.5
        self.act = self.analyse(place(self.total, (0.5, self.me), (t2, self.answer)),
                                place(self.total, (t1, self.them)))
        self.turns = [("mic", ME), ("sys", THEM), ("mic", "Okay, sounds good.")]

    def cut(self, text):
        out = K.label([seg(0, self.total, text)], self.act)
        self.assertEqual("".join(s.text for s in out), text)   # nothing lost or added
        self.assertTrue(all(a.end <= b.start + 0.01 and a.start < a.end for a, b in zip(out, out[1:])))
        return [(s.source, s.text.strip()) for s in out]

    def test_one_segment_holding_three_turns(self):
        self.assertEqual(self.cut(" ".join(t for _, t in self.turns)), self.turns)

    def test_without_punctuation(self):
        got = self.cut(" ".join(t for _, t in self.turns).lower().translate(str.maketrans("", "", ",.")))
        self.assertEqual([s for s, _ in got], ["mic", "sys", "mic"])
        self.assertIn("ship the simple version", got[0][1])
        self.assertIn("window is small", got[1][1])

    def test_a_cough_does_not_cut(self):
        act = self.analyse(place(6, (0.3, self.me), ), place(6, (2, say("them", "Hm.", -22)[: SR // 8])))
        self.assertEqual(len(K.label([seg(0, 5, ME)], act)), 1)

    def test_text_where_nobody_was_heard_joins_its_neighbour(self):
        out = K.label([seg(0.5, 3, "first"), seg(self.total + 5, self.total + 6, "late")], self.act)
        self.assertEqual([s.source for s in out], ["mic", "mic"])
        quiet = self.analyse(silence(3), silence(3))
        self.assertEqual(K.label([seg(0, 1, "x")], quiet)[0].source, "")

    def test_empty_and_uneven_streams(self):
        lab = K.SourceLabeler(A._speech_frames)
        for mic, sys in ((silence(0), silence(0)), (self.me, silence(0)), (silence(0), self.them),
                         (self.me, self.them[:SR]), (silence(0.01), silence(0.02))):
            K.label([seg(0, 1, "a, b")], lab.analyse(mic, sys))


if __name__ == "__main__":
    unittest.main()
