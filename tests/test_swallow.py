"""The main window going into the notch: what the page draws, and what macOS is
told when. The windows are real, but nothing can be seen in them: the picture is
drawn with no color at all."""
import base64
import os
import time
import unittest
from unittest import mock

import AppKit
import WebKit
import objc
from Foundation import NSMakeRect
from PyObjCTools import AppHelper

from _app import A
from _page import spin
from test_live import FakeDevices
import mainwindow
import strip
import swallow

with open(os.path.join(os.path.dirname(A.__file__), "static", "swallow.html"), encoding="utf-8") as f:
    PAGE = f.read()
COLOR = "gl_FragColor = vec4(col, 1.) * a;"
assert COLOR in PAGE
UNSEEN = PAGE.replace(COLOR, "gl_FragColor = vec4(0.);")


class Drawing(unittest.TestCase):
    """swallow() in a window that is never shown, on a screen of 800 x 600."""

    def setUp(self):
        self.view = WebKit.WKWebView.alloc().initWithFrame_configuration_(
            NSMakeRect(0, 0, 800, 600), WebKit.WKWebViewConfiguration.alloc().init())
        self.view.loadHTMLString_baseURL_(PAGE, None)
        end = time.time() + 10
        while self.view.isLoading() and time.time() < end:
            spin(0.02)
        self.js("""picture.width = 400; picture.height = 300;
                   const c = picture.getContext('2d'); c.fillStyle = '#f00'; c.fillRect(0, 0, 400, 300)""")

    def js(self, code, **args):
        out = []
        self.view.callAsyncJavaScript_arguments_inFrame_inContentWorld_completionHandler_(
            code, args, None, WebKit.WKContentWorld.pageWorld(), lambda r, e: out.append((r, e)))
        end = time.time() + 10
        while not out and time.time() < end:
            spin(0.01)
        self.assertIsNone(out[0][1], out)
        return out[0][0]

    def at(self, t, hole):
        """What there is of the window at *t*: its [left, top, right, bottom] and
        the share of black in it, or None."""
        r = self.js("""const draw = swallow({x: 200, y: 150, w: 400, h: 300}, hole); draw(t);
            const canvas = document.querySelector('canvas'), gl = canvas.getContext('webgl'), W = canvas.width, H = canvas.height;
            const px = new Uint8Array(W * H * 4), box = [W, H, 0, 0]; gl.readPixels(0, 0, W, H, gl.RGBA, gl.UNSIGNED_BYTE, px);
            let n = 0, black = 0;
            for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
              const i = (y * W + x) * 4; if (px[i + 3] < 128) continue;
              n++; if (px[i] < 60) black++;
              box[0] = Math.min(box[0], x); box[1] = Math.min(box[1], H - y); box[2] = Math.max(box[2], x); box[3] = Math.max(box[3], H - y);
            }
            return n ? [...box.map(v => v * innerWidth / W), black / n] : []""", t=t, hole=hole)
        return [round(float(v), 2) for v in r] or None

    def test_from_the_window_into_the_notch(self):
        notch = {"x": 400, "y": 0, "w": 100, "dark": True}
        start = self.at(0, notch)
        for a, b in zip(start, (200, 150, 600, 450, 0)):
            self.assertAlmostEqual(a, b, delta=2)               # exactly over the window, or it would jump
        middle, late = self.at(0.6, notch), self.at(0.85, notch)
        self.assertLess(middle[1], 100)                         # the near edge runs ahead
        self.assertGreater(middle[3], 200)
        self.assertGreater(late[4], 0.05)                       # black where it goes in
        self.assertLess(late[3], middle[3])
        self.assertTrue(340 < late[0] and late[2] < 460, late)
        self.assertIsNone(self.at(1, notch))

    def test_into_a_strip_below_it_fades(self):
        below = {"x": 500, "y": 560, "w": 100, "dark": False}
        for a, b in zip(self.at(0, below), (200, 150, 600, 450, 0)):
            self.assertAlmostEqual(a, b, delta=2)
        middle, late = self.at(0.6, below), self.at(0.85, below)
        self.assertGreater(middle[3], 460)
        self.assertGreater(late[1], middle[1])
        self.assertLess(max(middle[4], late[4]), 0.02)
        self.assertIsNone(self.at(1, below))


class Unseen(AppKit.NSWindow):
    """The main window, for macOS in front and for people not there."""

    def setAlphaValue_(self, alpha):
        self.asked = alpha
        objc.super(Unseen, self).setAlphaValue_(min(alpha, 0.004))


class Going(unittest.TestCase):
    page, HOLE = UNSEEN, (700, 900, 120, True)

    def setUp(self):
        AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyProhibited)
        self.window = Unseen.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(100, 90, 900, 600), 15, AppKit.NSBackingStoreBuffered, False)
        self.window.setReleasedWhenClosed_(False)
        self.window.setAlphaValue_(1)
        self.window.setIgnoresMouseEvents_(True)
        self.view = WebKit.WKWebView.alloc().initWithFrame_(NSMakeRect(0, 0, 900, 600))
        self.window.setContentView_(self.view)
        self.view.loadHTMLString_baseURL_("<body>page", None)
        self.window.orderFrontRegardless()
        self.addCleanup(self.window.orderOut_, None)
        self.addCleanup(swallow.cancel)
        self.seen, self.hole = [], self.HOLE
        mainwindow.dress(self.window, on_away=self.seen.append, mouth=lambda: self.hole, page=self.page)
        self.chrome = mainwindow._chrome
        self.addCleanup(lambda: (setattr(self.chrome, "on_away", None), mainwindow.back(), spin(0.3)))
        self.addCleanup(lambda: AppKit.NSNotificationCenter.defaultCenter().removeObserver_(self.chrome))
        spin(0.3)

    def until(self, what, seconds=5):
        end = time.time() + seconds
        while not what():
            self.assertLess(time.time(), end, "timed out")
            spin(0.005)

    def test_the_picture_covers_it_then_it_goes_then_the_strip_comes(self):
        mainwindow.prepare()
        spin(0.4)
        extra = swallow._current.window
        self.assertFalse(extra.isVisible())
        mainwindow.tuck()
        self.assertEqual((self.window.asked, self.seen), (1, []))       # nothing to see through yet
        self.until(lambda: self.window.asked == 0)
        self.assertTrue(extra.isVisible() and extra.ignoresMouseEvents())
        self.assertEqual(self.seen, [])
        began = time.time()
        self.until(lambda: self.seen == [True])
        self.assertTrue(swallow.prepared())             # the last of it is still on the way
        self.until(lambda: not swallow.prepared())
        self.assertLess(time.time() - began, 1.5)
        self.assertFalse(extra.isVisible())

    def test_nothing_is_left_of_it(self):
        """The page has a process and memory of its own, for each recording."""
        def go():
            mainwindow.prepare()
            left.extend([objc.WeakRef(swallow._current.view), objc.WeakRef(swallow._current.window)])
            mainwindow.tuck()
        for how in ("played", "never used"):
            with self.subTest(how=how):
                left = []
                AppHelper.callAfter(go if how == "played" else lambda: (go(), mainwindow.back()))   # as in the app
                self.until(lambda: left and not swallow.prepared())
                with objc.autorelease_pool():
                    mainwindow.back()
                self.until(lambda: [r() for r in left] == [None, None])

    def test_without_notice(self):
        """The button that hides the window during a recording."""
        mainwindow.tuck()
        self.until(lambda: self.seen == [True])
        self.assertTrue(swallow.prepared() or self.window.asked == 0)

    def test_called_back_on_the_way(self):
        mainwindow.tuck()
        self.until(lambda: self.window.asked == 0)
        mainwindow.back()
        self.assertFalse(swallow.prepared())
        spin(1)
        self.assertEqual((self.window.asked, mainwindow.away()), (1, False))

    def test_stopped_on_the_way(self):
        """Neither the window nor the strip would be there."""
        for moment, there in (("before the picture", lambda: swallow.prepared()),
                              ("while it plays", lambda: self.window.asked == 0)):
            with self.subTest(moment):
                mainwindow.tuck()
                self.until(there)
                mainwindow.stay()
                self.assertFalse(swallow.prepared())
                spin(1)
                self.assertEqual((self.window.asked, mainwindow.away(), self.seen), (1, False, []))

    def test_stopped_while_it_fades(self):
        """And the end of that fade doesn't take the window of the next recording."""
        self.hole = None
        mainwindow.tuck()
        mainwindow.stay()
        self.chrome.tucking = True          # as when the next one has just begun
        spin(0.5)
        self.assertFalse(mainwindow.away())
        mainwindow.stay()
        self.assertEqual(self.window.asked, 1)

    def test_not_recording_after_all(self):
        mainwindow.prepare()
        mainwindow.stay()
        spin(0.4)
        self.assertEqual((swallow.prepared(), self.window.asked, self.seen), (False, 1, []))

    def fades(self):
        mainwindow.tuck()
        self.until(lambda: self.seen == [True])
        self.assertFalse(swallow.prepared())

    def test_fades_when_the_page_is_broken(self):
        self.chrome.page = "<script>nothing of what is called"
        self.fades()

    def test_fades_when_there_are_no_frames(self):
        """As with the display asleep."""
        self.chrome.page = UNSEEN.replace("requestAnimationFrame", "(() => 0)")
        self.fades()

    def test_fades_for_those_who_want_less_motion(self):
        with mock.patch.object(swallow, "prepare", lambda *_: None):    # what it does then
            self.fades()

    def test_fades_without_a_strip_to_go_to(self):
        self.hole = None
        self.fades()

    def test_an_error_in_what_macos_calls_does_not_end_the_app(self):
        def broken(*_):
            raise KeyError
        for name in ("got", "hand_over", "begin", "told"):
            real = getattr(swallow._Swallow, name)
            setattr(swallow._Swallow, name, objc.python_method(broken))
            try:
                with self.subTest(name=name), self.assertLogs("mt", "ERROR"):
                    self.fades()
            finally:
                setattr(swallow._Swallow, name, objc.python_method(real))
            mainwindow.back()
            spin(0.4)
            self.seen.clear()

    def test_fades_when_the_place_to_go_to_is_unknown(self):
        """No screen, for one."""
        def nowhere():
            raise IndexError
        self.chrome.mouth = nowhere
        with self.assertLogs("mt", "ERROR"):
            self.fades()

    def test_frames_that_stop_on_the_way(self):
        """The display goes to sleep: the window goes all the same."""
        self.chrome.page = UNSEEN.replace("const step = now => {", "const step = now => { if (now - began > 100) return;")
        mainwindow.tuck()
        self.until(lambda: self.seen == [True])
        self.assertFalse(swallow.prepared())


class Contained(unittest.TestCase):
    """Whatever goes wrong stays in there. No window is made."""

    def setUp(self):
        def broken(*_):
            raise RuntimeError
        self.broken = broken
        s = self.swallow = swallow._Swallow.alloc().init()
        s.of = s.view = s.window = s.frame = s.screen = mock.MagicMock()
        s.loaded = s.taken = s.begun = s.shown = s.gone = False
        s.shot, s.at = None, 0.0
        s.plan = (None, broken, broken, broken)

    def test_the_picture(self):
        s = self.swallow
        for name, call in {"told": lambda: swallow._safe(swallow._Swallow.told)(s, "shown"),
                           "late": lambda: s.late_(None), "over": lambda: s.over_(None)}.items():
            with self.subTest(name), self.assertLogs("mt", "ERROR"):
                s.gone = s.shown = False
                s.window = s.view = mock.MagicMock()
                call()

    def test_closing_it(self):
        """What was to happen next still does."""
        s, said = self.swallow, []
        s.plan = (None, None, None, lambda: said.append("instead"))
        s.window.orderOut_ = self.broken
        with self.assertLogs("mt", "ERROR"):
            s.late_(None)
        self.assertEqual((said, s.gone), (["instead"], True))

    def test_preparing_it(self):
        with mock.patch.object(swallow, "AppKit") as ak, self.assertLogs("mt", "ERROR"):
            ak.NSWorkspace.sharedWorkspace = self.broken
            swallow.prepare(None, "")
        self.assertFalse(swallow.prepared())

    def test_the_main_window(self):
        c = mainwindow._Chrome.alloc().init()
        c.window, c.tucking, c.mouth, c.page, c.on_away = mock.MagicMock(), False, None, "", None
        c.window.styleMask.return_value, c.window.isMiniaturized.return_value = 0, False
        with mock.patch.object(mainwindow, "AppKit") as ak:
            ak.NSApp.isHidden.return_value, ak.NSWindowStyleMaskFullScreen = False, 1 << 14
            ak.NSAnimationContext.beginGrouping = self.broken
            with self.assertLogs("mt", "ERROR"):
                c.tuck()
            ak.NSApp.hide_.assert_called_once()             # it goes without fading
            ak.NSApp.hide_ = ak.NSApp.isHidden = self.broken
            for name, call in {"faded": lambda: c.faded_(None), "moved": lambda: c.moved_(None),
                               "tuck": c.tuck, "stay": c.stay, "prepare": c.prepare}.items():
                c.tucking = True
                with self.subTest(name), self.assertLogs("mt", "ERROR"):
                    call()


class Mouth(unittest.TestCase):
    def setUp(self):
        s = mock.Mock(notch=lambda: self.notch, spot=lambda: (300, 40))
        self.notch = {"w": 200, "h": 32, "middle": 756, "top": 982}
        p = mock.patch.object(strip, "_strip", s)
        p.start()
        self.addCleanup(p.stop)

    def test_where_the_strip_will_be(self):
        self.assertEqual(strip.mouth(True), (756, 976, 130, True))
        floating = (300 + strip.WIDTH / 2, 40 + strip.BASE, 120, False)
        self.assertEqual(strip.mouth(False), floating)
        self.notch = None
        self.assertEqual(strip.mouth(True), floating)
        with mock.patch.object(strip, "_strip", None):
            self.assertIsNone(strip.mouth(True))


class Starting(FakeDevices):
    def test_told_before_the_devices_are_opened(self):
        said = []
        self.gate.set()
        with mock.patch.object(A, "_on_starting", lambda: said.append(A._recording)), \
                mock.patch.object(A, "_on_recording", lambda on, tuck=True: said.append((on, tuck))):
            self.start()
            self.post("/start", language="en", backend="local")         # already recording
            self.post("/stop")
        self.assertEqual(said, [False, (True, False), (False, True)])   # no permission here: the window stays


if __name__ == "__main__":
    unittest.main()
