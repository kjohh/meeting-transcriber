"""The main window's real page against the real server, for the tests: a web
view in a window that is never shown. Nothing appears and nothing is heard.
To the page this looks like the window being away (document.hidden), which is
how it is during a recording."""
import threading
import time

import AppKit
import WebKit
from Foundation import NSURL, NSDate, NSMakeRect, NSRunLoop, NSURLRequest
from unittest import mock
from werkzeug.serving import WSGIRequestHandler, make_server

from _app import A, AppCase, meetings

AppKit.NSApplication.sharedApplication().setActivationPolicy_(AppKit.NSApplicationActivationPolicyProhibited)


class _Quiet(WSGIRequestHandler):
    def log(self, *_):
        pass


ERRORS = """window.errors = [];
addEventListener('error', e => errors.push(e.message));
addEventListener('unhandledrejection', e => errors.push(String(e.reason)));"""


def spin(seconds):
    end = time.time() + seconds
    while time.time() < end:
        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(0.01))


class PageCase(AppCase):
    def setUp(self):
        super().setUp()
        note = A._broadcast             # AppCase's: into self.events

        def both(kind, data):
            note(kind, data)
            for q in list(A._sse_clients):
                q.put({"type": kind, "data": data})

        for name, value in {"_broadcast": both, "_sse_clients": [], "_retranscribe": {**A._retranscribe},
                            "start_model_download": lambda alias: (True, "")}.items():
            p = mock.patch.object(A, name, value)
            p.start()
            self.addCleanup(p.stop)
        A.save_onboarding_completed(True)
        A._save_setting("calendar", "off")      # or the page offers it
        self.server = make_server("127.0.0.1", 0, A.app, threaded=True, request_handler=_Quiet)
        self.server.daemon_threads = True
        p = mock.patch.object(A, "PORT", self.server.server_port)
        p.start()
        self.addCleanup(p.stop)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)

    def open(self, path="/", ready="return !!document.querySelector('.m, .blank')"):
        conf = WebKit.WKWebViewConfiguration.alloc().init()
        conf.setWebsiteDataStore_(WebKit.WKWebsiteDataStore.nonPersistentDataStore())
        conf.userContentController().addUserScript_(
            WebKit.WKUserScript.alloc().initWithSource_injectionTime_forMainFrameOnly_(
                ERRORS, WebKit.WKUserScriptInjectionTimeAtDocumentStart, True))
        self.view = WebKit.WKWebView.alloc().initWithFrame_configuration_(NSMakeRect(0, 0, 1240, 780), conf)
        # Never ordered in. Without one WebKit doesn't load any audio.
        self.window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 1240, 780), AppKit.NSWindowStyleMaskBorderless, AppKit.NSBackingStoreBuffered, True)
        self.window.setReleasedWhenClosed_(False)
        self.window.setContentView_(self.view)
        self.addCleanup(self.view.loadHTMLString_baseURL_, "", None)
        self.addCleanup(lambda: self.assertEqual(list(self.js("return errors")), []))
        self.view.loadRequest_(NSURLRequest.requestWithURL_(
            NSURL.URLWithString_(f"http://localhost:{self.server.server_port}{path}")))
        self.until(ready)
        spin(0.2)

    def js(self, code, **args):
        """What *code* (the body of an async function) returns."""
        out = []
        self.view.callAsyncJavaScript_arguments_inFrame_inContentWorld_completionHandler_(
            code, args, None, WebKit.WKContentWorld.pageWorld(), lambda r, e: out.append((r, e)))
        end = time.time() + 10
        while not out and time.time() < end:
            spin(0.01)
        self.assertTrue(out, "the page does not answer")
        value, error = out[0]
        if error is not None:
            raise AssertionError(str(error.userInfo()))
        return value

    def until(self, code, seconds=10):
        """Wait until *code* is true, in the page or (a function) out here."""
        end = time.time() + seconds
        while time.time() < end:
            spin(0.03)
            if code() if callable(code) else self.view.isLoading() is False and self.js(code):
                return
        self.fail(f"timed out: {code}")

    # ── what is on the page ──

    def lines(self):
        return list(self.js("return [...document.querySelectorAll('#lines .l[data-l]')]"
                            ".map(e => e.dataset.l + ' ' + e.querySelector('div').textContent)"))

    def bars(self):
        return str(self.js("return [...document.querySelectorAll('#bars .barn')].filter(e => !e.inert)"
                           ".map(e => e.querySelector('span').textContent).join(' | ')"))

    def click(self, selector):
        self.js("document.querySelector(s).click()", s=selector)
        spin(0.05)

    def edit(self, selector, text, leave=True):
        """Type *text* in place of what a line or field says."""
        self.js("""const e = document.querySelector(s);
                   e.focus();
                   if (e.select) e.select(); else getSelection().selectAllChildren(e);
                   document.execCommand('insertText', false, t);
                   if (leave) e.blur();""", s=selector, t=text, leave=leave)

    def texts(self, mid):
        return [l["text"] for l in A._library.snapshot(mid)["lines"]]

    def meeting(self, *texts, **fields):
        """A finished meeting with times and labels."""
        return self.stored(*[meetings.make_line(ts="10:00:0%d" % i, text=t, start=i * 5.0, end=i * 5.0 + 4,
                                                source="mic") for i, t in enumerate(texts)],
                           **{"sys_speech": 5.0, "duration": 60.0, **fields})
