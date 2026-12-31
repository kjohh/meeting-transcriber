"""Unit tests for the pure text / audio helpers in app.py.

Run:  /opt/homebrew/bin/python3.13 -m unittest discover -s tests -v
(No test framework to install; plain unittest.)
"""
import os
import tempfile
import unittest
import wave

import numpy as np

import _env  # noqa: F401  (before app: points it at a temporary data folder)
import app as A  # noqa: E402

SR = A.SAMPLE_RATE


def tone(seconds, amp=0.1, freq=220.0):
    t = np.arange(int(seconds * SR)) / SR
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def silence(seconds):
    return np.zeros(int(seconds * SR), dtype=np.float32)


class TrimRepetition(unittest.TestCase):
    def test_keeps_at_most_two_consecutive_copies(self):
        out = A._trim_repetition("好的,好的,好的,好的,我們開始")
        self.assertEqual(out.count("好的"), 2)
        self.assertIn("我們開始", out)

    def test_untouched_when_nothing_repeats(self):
        s = "今天先討論需求,再排時程。"
        self.assertEqual(A._trim_repetition(s), s)


class CollapseRuns(unittest.TestCase):
    def test_cjk_run_collapses_to_two_without_separator(self):
        self.assertEqual(A._collapse_runs("好的好的好的好的"), "好的好的")

    def test_latin_run_rejoined_with_space(self):
        self.assertEqual(A._collapse_runs("you know you know you know"), "you know you know")

    def test_single_digit_repeat_left_alone(self):
        self.assertEqual(A._collapse_runs("5 5 5"), "5 5 5")


class LoopDetection(unittest.TestCase):
    def test_dominant_long_clause_is_loop(self):
        self.assertTrue(A._is_loop_hallucination("我們可以了解它的用途," * 5))

    def test_short_emphatic_repeat_is_not_loop(self):
        self.assertFalse(A._is_loop_hallucination("對,對,對,我同意"))

    def test_repetition_loop_needs_three_in_a_row(self):
        self.assertTrue(A._is_repetition_loop("嗯,好,好,好"))
        self.assertFalse(A._is_repetition_loop("好,好,嗯"))


    def test_what_people_say_is_not_a_loop(self):
        for s in ("那我想一下...再跟你說", "嗯... 好, 那就下週", "對對對, 就是這樣", "好好好好, 我知道了",
                  "大概要 1000 元, 或是 20000", "可以可以可以", "thank you, thank you, thank you.",
                  "等一下... 等一下... 好了"):
            self.assertFalse(A._has_runaway_repeat(s), s)
            self.assertFalse(A._is_repetition_loop(A._collapse_runs(s)), s)

    def test_decoder_loops_still_count(self):
        for s in ("我們可以了解它的用途" * 3, "好的" * 8, "you know what " * 4, "對" * 12):
            self.assertTrue(A._has_runaway_repeat(s), s)

    def test_dots_stay_as_they_are(self):
        s = "那我想一下... 再跟你說, 1000 元"
        self.assertEqual(A._trim_repetition(A._collapse_runs(s)), s)


class Traditional(unittest.TestCase):
    def test_simplified_phrases_are_converted(self):
        self.assertEqual(A._to_traditional("我看你 这就是我们说的头发"), "我看你 這就是我們說的頭髮")
        self.assertEqual(A._to_traditional("启动为什么着急"), "啟動為什麼著急")

    def test_everything_else_is_left_alone(self):
        for s in ("皇后在公里數裡面, 台北只有一間", "吃里扒外 乾杯 干涉 發現", "Let us review 這個 feature",
                  "会議は三時からです", ""):
            self.assertEqual(A._to_traditional(s), s)


class DropHallucinations(unittest.TestCase):
    def test_nonspeech_markers_removed(self):
        self.assertEqual(A._drop_hallucinations("[Music]", "zh"), "")

    def test_zh_lock_drops_stock_english_filler(self):
        self.assertEqual(A._drop_hallucinations("Thank you.", "zh"), "")

    def test_chinese_sentence_with_an_english_filler_kept(self):
        for s in ("我覺得這樣就 OK。", "OK 好。", "那天我有跟他說 thank you。"):
            self.assertEqual(A._drop_hallucinations(s, "zh"), s)

    def test_subtitle_credit_dropped_but_not_a_mention(self):
        self.assertEqual(A._drop_hallucinations("字幕by索兰娅", "zh"), "")
        for s in ("影片的字幕 by 誰負責要先確認",
                  "字幕 by 誰負責要先確認，因為下週就要上線了",
                  "字幕by索兰娅 好那我們開始今天的會議，先看上週的進度。"):
            self.assertEqual(A._drop_hallucinations(s, "zh"), s)

    def test_subtitle_volunteer_dropped_but_not_a_mention(self):
        for s in ("中文字幕志愿者 王小明", "字幕志願者：陳大文", "我會議中文字幕。", "會議中文字幕"):
            self.assertEqual(A._drop_hallucinations(s, "zh"), "", s)
        for s in ("中文字幕。", "會議中文字幕要誰來做？", "我們要找字幕志願者來幫忙嗎？", "影片要加中文字幕",
                  "這場會議中文字幕要開著"):
            self.assertEqual(A._drop_hallucinations(s, "zh"), s)

    def test_zh_lock_keeps_real_english_sentence(self):
        s = "Let me share my screen."
        self.assertEqual(A._drop_hallucinations(s, "zh"), s)

    def test_en_lock_strips_cjk_drift_keeps_english(self):
        self.assertEqual(A._drop_hallucinations("Hello team 你好世界", "en"), "Hello team")

    def test_en_lock_drops_all_cjk_segment(self):
        self.assertEqual(A._drop_hallucinations("你好世界", "en"), "")

    def test_auto_leaves_mixed_text(self):
        s = "這個 feature 下週上線"
        self.assertEqual(A._drop_hallucinations(s, "auto"), s)


class DedupBoundary(unittest.TestCase):
    def setUp(self):
        self._saved = list(A._lines)
        A._lines.clear()
        A._lines.append({"ts": "", "text": "we should ship the new report next week", "tr": "", "tag": ""})

    def tearDown(self):
        A._lines.clear()
        A._lines.extend(self._saved)

    def test_strips_seam_echo_after_cap_cut(self):
        out = A._dedup_boundary("next week and then review it", from_cap=True)
        self.assertEqual(out, "and then review it")

    def test_no_dedup_after_pause_cut(self):
        s = "next week and then review it"
        self.assertEqual(A._dedup_boundary(s, from_cap=False), s)

    def test_short_overlap_not_clipped(self):
        s = "week, fine"
        self.assertEqual(A._dedup_boundary(s, from_cap=True), s)


class Formatting(unittest.TestCase):
    def test_dropped_tag_not_printed(self):
        self.assertEqual(A._format_line({"ts": "10:00:00", "text": "x", "tr": "", "tag": "dropped"}),
                         "[10:00:00] x")

    def test_translation_on_second_line(self):
        out = A._format_line({"ts": "1", "text": "hi", "tr": "嗨", "tag": ""})
        self.assertEqual(out, "[1] hi\n    ↳ 嗨")

    def test_markdown_export(self):
        md = A.format_transcript([
            {"ts": "10:00:00", "text": "第一段", "tr": "", "tag": ""},
            {"ts": "10:00:30", "text": "hello", "tr": "你好", "tag": ""},
        ], "md")
        self.assertTrue(md.startswith("# 會議逐字稿"))
        self.assertIn("**10:00:00**  \n第一段", md)
        self.assertIn("> 你好", md)

    def test_offset_format(self):
        self.assertEqual(A._fmt_offset(3725.9), "01:02:05")

    def test_version_compare(self):
        self.assertGreater(A._version_tuple("v0.2.0"), A._version_tuple("0.1.12"))
        self.assertEqual(A._version_tuple("0.1.12"), (0, 1, 12))


class UploadSegments(unittest.TestCase):
    def test_segments_cover_whole_file_and_cut_in_silence(self):
        # 3 × (4 s tone + 1 s silence) = 15 s; 6 s segments must cut in the gaps.
        audio = np.concatenate([np.concatenate([tone(4), silence(1)]) for _ in range(3)])
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            with wave.open(path, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(SR)
                w.writeframes((audio * 32767).astype(np.int16).tobytes())
            segs = list(A.iter_wav_segments(path, seg_seconds=6))
            self.assertAlmostEqual(sum(len(a) for _, a in segs) / SR, 15.0, places=2)
            for start, a in segs[1:]:
                # every cut lands in a silent gap (4–5 s, 9–10 s, …)
                self.assertGreaterEqual(start % 5, 4.0 - 1e-6, f"cut at {start:.2f}s is inside speech")
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
