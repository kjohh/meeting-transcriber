"""The main window's own top edge: no title bar, only the traffic lights over
the page, and dragging from wherever the page is empty.

pywebview paints the title bar gray, and with a full-size page the web view
gets every click up there, so macOS never starts a drag. The page says when one
begins (see empty() in static/app.js) and macOS does the moving, which keeps
snapping, tiling and other Spaces working.

While recording, the window gets out of the way: tuck() hides the app the way
⌘H does, so focus returns to the call and the Dock or ⌘Tab brings it back. The
recorder strip (strip.py) is on screen exactly while the window is not, and the
window is seen going into it (swallow.py).

Everything here runs on the main thread.
"""
import functools
import logging

import AppKit
import objc
from Foundation import NSNotificationCenter, NSObject, NSUserDefaults

import swallow

log = logging.getLogger("mt")

FADE = 0.22             # seconds

_chrome = None


def _safe(f):
    """Nothing about how the window comes and goes may end the app, and a
    recording with it: see swallow._safe()."""
    @functools.wraps(f)
    def call(self, *args):
        try:
            f(self, *args)
        except Exception:
            log.exception("the main window: %s", f.__name__)
    return call


class _Chrome(NSObject):
    @objc.python_method
    def setup(self, window, on_away, mouth, page):
        self.window = window
        self.on_away = on_away          # called when the window goes away or comes back
        self.mouth = mouth              # says where it goes: see swallow.run(); None: nowhere
        self.page = page                # static/swallow.html
        self.tucking = False
        self.press = None               # the last mouse-down, which a drag has to start from
        w = window
        frame = w.frame()
        w.setStyleMask_(w.styleMask() | AppKit.NSWindowStyleMaskFullSizeContentView)
        w.setTitlebarAppearsTransparent_(True)
        w.setTitleVisibility_(AppKit.NSWindowTitleHidden)
        w.setTitlebarSeparatorStyle_(AppKit.NSTitlebarSeparatorStyleNone)
        for v in w.contentView().superview().subviews():
            if v.className() == "NSTitlebarContainerView":
                v.setBackgroundColor_(None)
        # An empty toolbar moves the traffic lights in, onto the side panel.
        w.setToolbar_(AppKit.NSToolbar.alloc().initWithIdentifier_("main"))
        w.setToolbarStyle_(AppKit.NSWindowToolbarStyleUnified)
        w.setFrame_display_(frame, True)    # both changes resize the window

        # Full screen draws the toolbar as a gray band, so it goes for as long.
        center = NSNotificationCenter.defaultCenter()
        center.addObserver_selector_name_object_(
            self, b"fullScreen:", AppKit.NSWindowWillEnterFullScreenNotification, w)
        center.addObserver_selector_name_object_(
            self, b"windowed:", AppKit.NSWindowDidExitFullScreenNotification, w)
        for name, of in ((AppKit.NSApplicationDidHideNotification, None),
                         (AppKit.NSApplicationDidUnhideNotification, None),
                         (AppKit.NSWindowDidMiniaturizeNotification, w),
                         (AppKit.NSWindowDidDeminiaturizeNotification, w)):
            center.addObserver_selector_name_object_(self, b"moved:", name, of)
        self.monitor = AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskLeftMouseDown, self.pressed)
        return self

    @objc.python_method
    def pressed(self, event):
        if event.windowNumber() == self.window.windowNumber():
            self.press = event
        return event

    def fullScreen_(self, _note):
        self.window.toolbar().setVisible_(False)

    def windowed_(self, _note):
        _safe(_Chrome.windowed)(self)

    @objc.python_method
    def windowed(self):
        self.window.toolbar().setVisible_(True)
        if self.tucking:
            self.tuck()

    # ── out of the way and back ──

    @objc.python_method
    def away(self):
        return bool(AppKit.NSApp.isHidden() or self.window.isMiniaturized())

    def moved_(self, _note):
        _safe(_Chrome.moved)(self)

    @objc.python_method
    def moved(self):
        self.tucking = False
        if AppKit.NSApp.isHidden():
            self.window.setAlphaValue_(0.0)     # it fades in when it returns
        else:
            swallow.cancel()
            self.fade(1.0)
        if self.on_away is not None:
            self.on_away(self.away())

    @objc.python_method
    def fade(self, alpha):
        AppKit.NSAnimationContext.beginGrouping()
        AppKit.NSAnimationContext.currentContext().setDuration_(FADE)
        self.window.animator().setAlphaValue_(alpha)
        AppKit.NSAnimationContext.endGrouping()

    @objc.python_method
    @_safe
    def tuck(self):
        if self.away():
            return
        self.tucking = True
        if self.window.styleMask() & AppKit.NSWindowStyleMaskFullScreen:
            self.window.toggleFullScreen_(None)     # windowed_ carries on
            return
        try:
            hole = self.mouth and self.mouth()
        except Exception:                           # no screen at all, say
            log.exception("nowhere for the window to go")
            hole = None
        if not hole:
            return self.dissolve()
        self.prepare()
        swallow.run(hole, self.covered, self.leave, self.dissolve)

    @objc.python_method
    @_safe
    def stay(self):
        """The recording ended before the window was gone, or the window is not
        to go at all: it may be invisible by now."""
        self.tucking = False
        swallow.cancel()
        NSObject.cancelPreviousPerformRequestsWithTarget_selector_object_(self, b"faded:", None)
        if not self.away():
            self.fade(1.0)

    @objc.python_method
    @_safe
    def prepare(self):
        """tuck() is about to come."""
        if not self.away() and not swallow.prepared():
            swallow.prepare(self.window, self.page)

    @objc.python_method
    def covered(self):
        """Its picture is over it and on the way."""
        if not self.tucking:
            return swallow.cancel()
        self.window.setAlphaValue_(0.0)

    @objc.python_method
    def dissolve(self):
        if not self.tucking:
            return
        try:
            self.fade(0.0)
            # Not the animation's completion handler: with the display asleep
            # animations stand still and the window would never go.
            self.performSelector_withObject_afterDelay_(b"faded:", None, FADE)
        except Exception:
            log.exception("the window goes without fading")
            self.leave()

    def faded_(self, _):
        self.leave()

    @objc.python_method
    @_safe
    def leave(self):
        if self.tucking:
            AppKit.NSApp.hide_(None)

    @objc.python_method
    def back(self):
        self.tucking = False
        swallow.cancel()
        if self.window.isMiniaturized():
            self.window.deminiaturize_(None)
        AppKit.NSApp.unhide_(None)
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)
        self.fade(1.0)

    @objc.python_method
    def drag(self):
        event, self.press = self.press, None
        # The page's message takes a moment; the button may be up again.
        if event is not None and AppKit.NSEvent.pressedMouseButtons() & 1:
            self.window.performWindowDragWithEvent_(event)

    @objc.python_method
    def double_click(self):
        """What System Settings says a double-click on a title bar does."""
        action = NSUserDefaults.standardUserDefaults().stringForKey_("AppleActionOnDoubleClick")
        if action == "Minimize":
            self.window.performMiniaturize_(None)
        elif action != "None":
            self.window.performZoom_(None)


def dress(window, on_away=None, mouth=None, page=""):
    global _chrome
    _chrome = _Chrome.alloc().init().setup(window, on_away, mouth, page)


def drag():
    if _chrome is not None:
        _chrome.drag()


def double_click():
    if _chrome is not None:
        _chrome.double_click()


def prepare():
    """The user pressed record: tuck() will follow, unless that fails."""
    if _chrome is not None:
        _chrome.prepare()


def tuck():
    if _chrome is not None:
        _chrome.tuck()


def stay():
    """tuck() isn't coming after all, or there is no longer a reason for it."""
    if _chrome is not None:
        _chrome.stay()


def back():
    if _chrome is not None:
        _chrome.back()


def away():
    return _chrome is not None and _chrome.away()
