"""The main window's own top edge: no title bar, only the traffic lights over
the page, and dragging from wherever the page is empty.

pywebview paints the title bar gray, and with a full-size page the web view
gets every click up there, so macOS never starts a drag. The page says when one
begins (see empty() in static/app.js) and macOS does the moving, which keeps
snapping, tiling and other Spaces working.

Everything here runs on the main thread.
"""
import AppKit
import objc
from Foundation import NSNotificationCenter, NSObject, NSUserDefaults

_chrome = None


class _Chrome(NSObject):
    @objc.python_method
    def setup(self, window):
        self.window = window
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
        self.window.toolbar().setVisible_(True)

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


def dress(window):
    global _chrome
    _chrome = _Chrome.alloc().init().setup(window)


def drag():
    if _chrome is not None:
        _chrome.drag()


def double_click():
    if _chrome is not None:
        _chrome.double_click()
