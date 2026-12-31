"""The main window goes into the notch like a liquid when a recording begins.

macOS can't bend another web view's window, so a picture of it does the moving,
in a transparent window over the whole screen (static/swallow.html). Taking the
picture needs a tenth of a second and that page has to load, so prepare() is
called when the user presses record, and run() when the recording is running.
Neither holds up the recording. The extra window exists only for that long.

Whatever goes wrong, *instead* is called and the window just fades. Everything
here runs on the main thread.
"""
import base64
import functools
import logging
import time

import AppKit
import Quartz  # noqa: F401  (CGImage; without it PyObjC doesn't know the type)
import WebKit
import objc
from Foundation import NSMakeRect, NSObject

from strip import _Panel

log = logging.getLogger("mt")

SECONDS = 0.55
OPENS = 0.62            # of it: the notch opens as the last of the window goes in
STALE = 1.0             # a picture older than this may no longer be what the window shows
PATIENCE = 0.4          # seconds run() waits for the picture and the first frame
UNUSED = 20.0           # seconds until a prepared one is given up

_LIGHTS = ((AppKit.NSWindowCloseButton, "#ff5f57"), (AppKit.NSWindowMiniaturizeButton, "#febc2e"),
           (AppKit.NSWindowZoomButton, "#28c840"))

_current = None


def _safe(f):
    """For everything macOS calls: an exception that gets out of there ends the
    app, and a recording with it. *f* is a function whose first argument is the
    _Swallow, or a method of it."""
    @functools.wraps(f)
    def call(self, *args):
        try:
            f(self, *args)
        except Exception:
            log.exception("the window can't be drawn in")
            try:
                self.fail("see above")
            except Exception:
                log.exception("and it can't fade either")
    return call


def _web_view(view):
    if view.isKindOfClass_(WebKit.WKWebView):
        return view
    return next((v for v in map(_web_view, view.subviews()) if v is not None), None)


class _Swallow(NSObject):
    @objc.python_method
    def setup(self, window, page):
        self.of, self.frame = window, window.frame()
        self.loaded = self.taken = self.begun = self.shown = self.gone = False
        self.shot = None            # the picture, until the page has it
        self.at = 0.0               # when the picture was taken
        self.plan = None            # (hole, on_shown, on_inside, instead) once run() was called
        screen = (window.screen() or AppKit.NSScreen.mainScreen()).frame()
        self.screen = screen
        w = self.window = _Panel.alloc().initWithContentRect_styleMask_backing_defer_(
            screen, AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
            AppKit.NSBackingStoreBuffered, False)
        w.setOpaque_(False)
        w.setBackgroundColor_(AppKit.NSColor.clearColor())
        w.setHasShadow_(False)
        w.setLevel_(AppKit.NSStatusWindowLevel)         # over the menu bar, into the notch
        w.setHidesOnDeactivate_(False)
        w.setReleasedWhenClosed_(False)
        w.setCanHide_(False)
        w.setIgnoresMouseEvents_(True)
        w.setAnimationBehavior_(AppKit.NSWindowAnimationBehaviorNone)
        conf = WebKit.WKWebViewConfiguration.alloc().init()
        conf.setWebsiteDataStore_(WebKit.WKWebsiteDataStore.nonPersistentDataStore())
        conf.userContentController().addScriptMessageHandler_name_(self, "swallow")
        v = self.view = WebKit.WKWebView.alloc().initWithFrame_configuration_(
            NSMakeRect(0, 0, screen.size.width, screen.size.height), conf)
        v.setValue_forKey_(False, "drawsBackground")
        try:
            # Or its first frames wait until macOS has told WebKit that the
            # window can be seen.
            v.setValue_forKey_(False, "windowOcclusionDetectionEnabled")
        except (ValueError, KeyError):      # not a documented one: it may go
            pass
        v.setNavigationDelegate_(self)
        w.setContentView_(v)
        v.loadHTMLString_baseURL_(page, None)
        self.take()
        self.performSelector_withObject_afterDelay_(b"unused:", None, UNUSED)
        return self

    # ── the picture ──

    @objc.python_method
    def take(self):
        self.taken, self.at, self.frame = False, time.monotonic(), self.of.frame()
        got = _safe(_Swallow.got)
        view = _web_view(self.of.contentView())
        if view is None:
            return self.fail("no web view")
        view.takeSnapshotWithConfiguration_completionHandler_(None, lambda image, error: got(self, image, error))

    @objc.python_method
    def got(self, image, error):
        if self.gone:
            return
        cg = image and image.CGImageForProposedRect_context_hints_(None, None, None)[0]
        if not cg:
            return self.fail(f"no picture: {error}")
        self.shot = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(cg).representationUsingType_properties_(
            AppKit.NSBitmapImageFileTypeJPEG, {AppKit.NSImageCompressionFactor: 0.92})
        self.hand_over()

    def webView_didFinishNavigation_(self, _view, _navigation):
        self.loaded = True
        _safe(_Swallow.hand_over)(self)

    @objc.python_method
    def hand_over(self):
        if self.gone or not self.loaded or self.shot is None:
            return
        shot, self.shot = base64.b64encode(bytes(self.shot)).decode(), None
        lights, high = [], self.frame.size.height
        for kind, color in _LIGHTS:
            b = self.of.standardWindowButton_(kind)
            if b is not None:
                r = b.convertRect_toView_(b.bounds(), None)
                size = min(r.size.width, r.size.height)
                lights.append([r.origin.x, high - r.origin.y - r.size.height, size, color])

        def done(self, e):
            if self.gone:
                return
            if e is not None:
                return self.fail(f"page: {e}")
            self.taken = True
            self.begin()
        self.view.callAsyncJavaScript_arguments_inFrame_inContentWorld_completionHandler_(
            "await take(shot, w, lights)", {"shot": shot, "w": self.frame.size.width, "lights": lights},
            None, WebKit.WKContentWorld.pageWorld(), lambda _result, e: _safe(done)(self, e))

    # ── going ──

    @objc.python_method
    def run(self, *plan):
        self.plan = plan
        if time.monotonic() - self.at > STALE or not AppKit.NSEqualRects(self.frame, self.of.frame()):
            self.take()
        self.performSelector_withObject_afterDelay_(b"late:", None, PATIENCE)
        self.begin()

    @objc.python_method
    def begin(self):
        """When there is both a picture and somewhere to go."""
        if self.plan is None or not self.taken or self.begun:
            return
        self.begun = True
        s, f, (x, y, w, dark) = self.screen, self.frame, self.plan[0]
        # The strip may be on another screen: then to the edge on that side.
        dark = dark and bool(AppKit.NSPointInRect(AppKit.NSMakePoint(x, y), s))
        x = min(max(x - s.origin.x, 0), s.size.width)
        y = min(max(s.origin.y + s.size.height - y, 0), s.size.height)
        win = {"x": f.origin.x - s.origin.x, "y": s.origin.y + s.size.height - f.origin.y - f.size.height,
               "w": f.size.width, "h": f.size.height}

        def refused(self, e):
            if e is not None:
                self.fail(f"page: {e}")
        self.window.orderFrontRegardless()
        self.view.callAsyncJavaScript_arguments_inFrame_inContentWorld_completionHandler_(
            "go(win, hole, ms, most)", {"win": win, "most": OPENS, "hole": {"x": x, "y": y, "w": w, "dark": dark}, "ms": SECONDS * 1000},
            None, WebKit.WKContentWorld.pageWorld(), lambda _result, e: _safe(refused)(self, e))

    def userContentController_didReceiveScriptMessage_(self, _controller, message):
        _safe(_Swallow.told)(self, str(message.body()))

    @objc.python_method
    def told(self, kind):
        if self.gone:
            return
        if kind == "shown" and self.plan is not None:
            self.shown = True
            self.plan[1]()
            # Animations stand still while the display sleeps: go on without them.
            self.performSelector_withObject_afterDelay_(b"over:", None, SECONDS + 0.5)
        elif kind == "inside":
            self.plan[2]()
        elif kind == "done":
            self.close()
        elif kind == "failed":
            self.fail("no WebGL")

    def late_(self, _):
        _safe(_Swallow.late)(self)

    @objc.python_method
    def late(self):
        if not self.shown:
            self.fail("not ready in time")

    def over_(self, _):
        _safe(_Swallow.over)(self)

    @objc.python_method
    def over(self):
        self.close()
        self.plan[2]()

    def unused_(self, _):
        _safe(_Swallow.unused)(self)

    @objc.python_method
    def unused(self):
        if self.plan is None:
            self.close()

    @objc.python_method
    def fail(self, why):
        if self.gone:
            return
        log.info("the window fades instead: %s", why)
        self.close()
        if self.plan is not None:
            self.plan[2 if self.shown else 3]()

    @objc.python_method
    def close(self):
        """Never raises: whoever calls it still has the main window to see to."""
        global _current
        if self.gone:
            return
        self.gone = True
        if _current is self:
            _current = None
        try:
            self.window.orderOut_(None)
            NSObject.cancelPreviousPerformRequestsWithTarget_(self)
            self.view.setNavigationDelegate_(None)
            self.view.configuration().userContentController().removeAllScriptMessageHandlers()
            self.window.close()
        except Exception:
            log.exception("something is left of the window's picture")
        # A callback that never comes may keep this object, but not the page.
        self.view = self.window = None


def prepare(window, page: str):
    """Get ready for run(). *page*: what is in static/swallow.html."""
    global _current
    try:
        cancel()
        if AppKit.NSWorkspace.sharedWorkspace().accessibilityDisplayShouldReduceMotion():
            return
        new = _Swallow.alloc().init().setup(window, page)
        _current = None if new.gone else new
    except Exception:
        log.exception("the window can't be drawn in")
        cancel()


def run(hole, on_shown, on_inside, instead):
    """The window goes into *hole* (x, y and width in AppKit's screen coordinates,
    and whether it is the notch).
    *on_shown*: its picture covers it, so it can be made invisible. *on_inside*:
    nearly all of it is in; may come twice. *instead*: it can't be done."""
    if _current is None:
        return instead()
    _safe(_Swallow.run)(_current, hole, on_shown, on_inside, instead)


def prepared() -> bool:
    return _current is not None


def cancel():
    if _current is not None:
        _current.close()
