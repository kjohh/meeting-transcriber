"""The recorder strip: the frameless bar that floats over a call, or sits
around the notch.

A window of its own instead of a second pywebview one, because it has to do
what an ordinary window can't: stay above a full-screen call on every Space,
take a click without bringing this app to the front, and let clicks through
wherever nothing is drawn. The page in it is static/strip.html.

Everything here runs on the main thread; the public functions can be called
from any thread.
"""
import logging

import AppKit
import objc
import WebKit
from Foundation import NSURL, NSMakeRect, NSObject, NSTimer, NSURLRequest
from PyObjCTools import AppHelper

log = logging.getLogger("mt")

WIDTH, HEIGHT = 880, 320        # room for the conversation opened out, and for the haze to fade
BASE = 110                      # from the bottom of the window to the middle of the row
REACH = 280                     # from the bottom to the top of the open conversation
SNAP, PULL = 56, 60             # the pointer this near the top of the screen puts it on the notch,
                                # and pulled down this far takes it off again
BOTTOM_GAP = 40                 # from the Dock to the window, first time
ELSEWHERE, OVER, DRAGGING = 1 / 10, 1 / 30, 1 / 60      # seconds between looks at the pointer

_strip = None


def near(notch, x, y):
    """Is the pointer where letting go puts the strip on the notch? Not above
    it: with a display arranged over the MacBook the pointer goes on up there."""
    return notch["top"] - SNAP < y <= notch["top"] and abs(x - notch["middle"]) < notch["w"] / 2 + 110


class _Panel(AppKit.NSPanel):
    def canBecomeKeyWindow(self):
        return False            # typing stays in the call

    def canBecomeMainWindow(self):
        return False

    def constrainFrameRect_toScreen_(self, rect, _screen):
        return rect             # also over the menu bar


class _View(WebKit.WKWebView):
    def acceptsFirstMouse_(self, event):
        return True             # the first click counts although another app is active


class _Strip(NSObject):
    """Owns the panel. The page says which part of the window is the strip
    ({area: [x, y, w, h]}); a timer compares that with the pointer and tells the
    page where it is, since a web view in an inactive app gets no hover events."""

    @objc.python_method
    def setup(self, url, on_moved, on_opened, origin):
        self.on_moved, self.on_opened = on_moved, on_opened
        self.origin = origin
        self.high = None                # where it was before making room above
        self.notched = False            # on the notch; the page decides, see {place}
        self.area = (0, 0, WIDTH, HEIGHT)
        self.hover = False
        self.point = None
        self.grab = None
        self.timer = None
        self.shown = False
        style = AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel
        w = self.window = _Panel.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, WIDTH, HEIGHT), style, AppKit.NSBackingStoreBuffered, False)
        w.setOpaque_(False)
        w.setBackgroundColor_(AppKit.NSColor.clearColor())
        w.setHasShadow_(False)
        w.setLevel_(AppKit.NSStatusWindowLevel)
        w.setHidesOnDeactivate_(False)
        w.setReleasedWhenClosed_(False)
        w.setCanHide_(False)                    # it is there while the app is hidden
        w.setIgnoresMouseEvents_(True)
        w.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                 | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
                                 | AppKit.NSWindowCollectionBehaviorStationary
                                 | AppKit.NSWindowCollectionBehaviorIgnoresCycle)
        conf = WebKit.WKWebViewConfiguration.alloc().init()
        conf.setWebsiteDataStore_(WebKit.WKWebsiteDataStore.nonPersistentDataStore())
        conf.userContentController().addScriptMessageHandler_name_(self, "strip")
        v = self.view = _View.alloc().initWithFrame_configuration_(
            NSMakeRect(0, 0, WIDTH, HEIGHT), conf)
        v.setValue_forKey_(False, "drawsBackground")
        w.setContentView_(v)
        v.loadRequest_(NSURLRequest.requestWithURL_(NSURL.URLWithString_(url)))
        AppKit.NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
            self, b"screens:", AppKit.NSApplicationDidChangeScreenParametersNotification, None)
        return self

    @objc.python_method
    def js(self, code):
        self.view.evaluateJavaScript_completionHandler_(code, None)

    # ── what the page tells us ──

    def userContentController_didReceiveScriptMessage_(self, _controller, message):
        msg = message.body()
        kind = str(msg.get("kind", ""))
        if kind == "area":
            self.area = tuple(float(n) for n in msg["rect"])
        elif kind == "grab":
            p, f = AppKit.NSEvent.mouseLocation(), self.window.frame()
            self.grab = (str(msg.get("what")), p.x - f.origin.x, p.y - f.origin.y)
            self.tick(DRAGGING)
        elif kind == "drop":
            what, self.grab = self.grab and self.grab[0], None
            self.tick(OVER if self.hover else ELSEWHERE)
            if what == "move":
                self.moved()
        elif kind == "place":
            self.settle(bool(msg.get("notch")), bool(msg.get("held")))
        elif kind == "unfold":
            self.make_room()
        elif kind == "fold":
            if self.high is not None:
                self.slide(self.high)
                self.high = None
        elif kind == "open":
            self.on_opened()

    @objc.python_method
    def moved(self):
        self.high = None
        o = self.window.frame().origin
        self.origin = [o.x, o.y]
        self.on_moved(self.origin)

    @objc.python_method
    def settle(self, notched, held):
        """The page went to the notch or left it. *held*: with the pointer still
        down on it, so it goes on being dragged from where the pointer is."""
        self.notched, self.high = notched, None
        held = held and bool(AppKit.NSEvent.pressedMouseButtons() & 1)
        p, self.grab = AppKit.NSEvent.mouseLocation(), None
        if notched or not held:
            self.place()
            if held:
                f = self.window.frame()
                self.grab = ("pull", p.x - f.origin.x, p.y - f.origin.y)
        else:
            self.grab = ("move", WIDTH / 2 - 260, BASE)     # on the clock
            self.window.setFrameOrigin_(AppKit.NSMakePoint(p.x - self.grab[1], p.y - self.grab[2]))
        if self.shown:
            self.tick(DRAGGING if self.grab else OVER if self.hover else ELSEWHERE)

    # ── pointer ──

    @objc.python_method
    def tick(self, every):
        """Slow while the pointer is elsewhere, quick over the buttons, and every
        frame while dragging."""
        if self.timer is not None:
            self.timer.invalidate()
        self.timer = NSTimer.timerWithTimeInterval_target_selector_userInfo_repeats_(
            every, self, b"pointer:", None, True)
        AppKit.NSRunLoop.mainRunLoop().addTimer_forMode_(self.timer, AppKit.NSRunLoopCommonModes)

    def pointer_(self, _timer):
        p = AppKit.NSEvent.mouseLocation()
        if self.grab is not None:
            if AppKit.NSEvent.pressedMouseButtons() & 1:
                self.dragged(p)
                return
            self.js("dropped()")    # the page missed the button going up
            return
        f = self.window.frame()
        x, y, w, h = self.area
        at = (round(p.x - f.origin.x), round(HEIGHT - (p.y - f.origin.y)))
        inside = x <= at[0] <= x + w and y <= at[1] <= y + h
        if inside != self.hover:
            self.hover = inside
            self.window.setIgnoresMouseEvents_(not inside)
            self.js(f"hover({'true' if inside else 'false'})")
            self.tick(OVER if inside else ELSEWHERE)
        if inside and at != self.point:
            self.js(f"point({at[0]}, {at[1]})")
        self.point = at if inside else None

    @objc.python_method
    def dragged(self, p):
        what, x, y = self.grab
        if what == "move":
            at = self.notch()
            if at and near(at, p.x, p.y):
                self.grab = ("changing", x, y)      # until the page asks for its {place}
                self.js("snapped()")
            else:
                self.window.setFrameOrigin_(AppKit.NSMakePoint(p.x - x, p.y - y))
        elif what == "pull" and self.window.frame().origin.y + y - p.y > PULL:
            self.grab = ("changing", x, y)
            self.js("torn()")
        elif what == "stretch":
            self.js(f"stretch({HEIGHT - (p.y - self.window.frame().origin.y):.0f})")

    # ── showing ──

    @objc.python_method
    def notch(self):
        """The notch, if a screen has one: its size, its middle and the screen's top."""
        for s in AppKit.NSScreen.screens():
            h = s.safeAreaInsets().top
            left, right = s.auxiliaryTopLeftArea(), s.auxiliaryTopRightArea()
            if h > 0 and right.size.width > 0:
                a, b = left.origin.x + left.size.width, right.origin.x
                return {"w": b - a, "h": h, "middle": (a + b) / 2,
                        "top": s.frame().origin.y + s.frame().size.height}
        return None

    @objc.python_method
    def notch_js(self):
        at = self.notch()
        return f"{{w: {at['w']}, h: {at['h']}}}" if at else "null"

    def screens_(self, _):
        if self.shown:
            self.js(f"screens({self.notch_js()})")
            if self.grab is None:
                self.place()

    @objc.python_method
    def screen(self, x, y):
        """The screen the row is on with the window at *x*, *y*, if any."""
        middle = AppKit.NSMakePoint(x + WIDTH / 2, y + BASE)
        for s in AppKit.NSScreen.screens():
            if AppKit.NSPointInRect(middle, s.visibleFrame()):
                return s
        return None

    @objc.python_method
    def make_room(self):
        """The conversation opens upwards: near the top of the screen the strip
        moves down for it, and back when it folds."""
        o = self.window.frame().origin
        s = self.screen(o.x, o.y)
        if s is None:
            return
        over = o.y + REACH - (s.visibleFrame().origin.y + s.visibleFrame().size.height)
        if over > 0:
            self.high = o
            self.slide(AppKit.NSMakePoint(o.x, o.y - over))

    @objc.python_method
    def slide(self, origin):
        AppKit.NSAnimationContext.beginGrouping()
        AppKit.NSAnimationContext.currentContext().setDuration_(0.35)
        self.window.animator().setFrame_display_(NSMakeRect(origin.x, origin.y, WIDTH, HEIGHT), True)
        AppKit.NSAnimationContext.endGrouping()

    @objc.python_method
    def place(self):
        """On the notch, or where it was last time if that is still on a screen."""
        at = self.notch() if self.notched else None
        self.window.setFrameOrigin_(AppKit.NSMakePoint(at["middle"] - WIDTH / 2, at["top"] - HEIGHT) if at
                                    else AppKit.NSMakePoint(*self.spot()))

    @objc.python_method
    def spot(self):
        """Where the window goes when it is not on the notch."""
        if self.origin:
            x, y = self.origin
            if self.screen(x, y) is not None:
                return x, y
        s = AppKit.NSScreen.mainScreen() or AppKit.NSScreen.screens()[0]
        v = s.visibleFrame()
        return v.origin.x + (v.size.width - WIDTH) / 2, v.origin.y + BOTTOM_GAP

    @objc.python_method
    def show(self):
        if self.shown:
            return
        self.shown = True
        self.place()
        self.window.orderFrontRegardless()      # without activating this app
        self.tick(ELSEWHERE)
        self.js(f"appear({self.notch_js()})")

    @objc.python_method
    def hide(self):
        if not self.shown:
            return
        self.shown = False
        self.js("vanish()")                     # fades, then:
        self.performSelector_withObject_afterDelay_(b"gone:", None, 0.7)

    def gone_(self, _):
        if self.shown:
            return                              # a new recording came first
        if self.timer is not None:
            self.timer.invalidate()
            self.timer = None
        self.hover, self.grab, self.point, self.high = False, None, None, None
        self.window.setIgnoresMouseEvents_(True)
        self.window.orderOut_(None)


def create(url, on_moved, on_opened, origin=None):
    """Prepare the strip, hidden. *origin*: where it was left ([x, y])."""
    def _do():
        global _strip
        try:
            _strip = _Strip.alloc().init().setup(url, on_moved, on_opened, origin)
        except Exception:
            log.exception("the recorder strip could not be created")
    AppHelper.callAfter(_do)


def mouth(notched: bool):
    """Where the main window disappears into the strip that is about to show:
    (x, y, width, is it the notch) on the screen. *notched*: the user has it there."""
    if _strip is None:
        return None
    at = _strip.notch() if notched else None
    if at:
        return at["middle"], at["top"] - 6, at["w"] * 0.65, True
    x, y = _strip.spot()
    return x + WIDTH / 2, y + BASE, 120, False


def show(on: bool):
    def _do():
        if _strip is not None:
            _strip.show() if on else _strip.hide()
    AppHelper.callAfter(_do)
