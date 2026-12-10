"""In-app browser (Qt WebEngine) for Twitch sign-in and integrity renewal.

Sign-in opens Twitch's own login page inside the app, so captcha and two-step
verification happen there. The app never reads the form: it only waits for Twitch
to set its ``auth-token`` cookie, then hands the token to the existing validation
and installation flow (``Twitch.accept_token``).

Renewal runs Twitch's integrity script in a hidden in-app page and returns a fresh
proof plus SDK cookie, validated by the same code as the Chrome path
(``SDKAcquisition.proof``/``complete``).

Every browser profile here is private and temporary (off the record): nothing is
written to disk and each sign-in or renewal starts clean. Credentials never leave
memory and are never logged.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QDateTime, QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtNetwork import QNetworkCookie
from PySide6.QtWebEngineCore import (
    QWebEnginePage,
    QWebEngineProfile,
    QWebEngineSettings,
    QWebEngineUrlRequestInfo,
    QWebEngineUrlRequestInterceptor,
    qWebEngineChromiumVersion,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout

from desktop.qt_setup import prepare_application  # noqa: F401 - re-exported for callers
from src.auth.browser_session import BrowserSession
from src.auth.server_renewal import SDKAcquisition, SDKBootstrap
from src.auth.server_seed import SDKCookie, ServerSeed
from src.auth.session_bundle import SessionBundle, SessionError


class InAppBrowser:
    """Shared identity and cookie conversion for in-app browser profiles."""

    PAGE_WIDTH, PAGE_HEIGHT = 1200, 760  # The same viewport the Chrome path uses.

    @staticmethod
    def user_agent() -> str:
        # Qt adds "QtWebEngine/x.y" to Chromium's user agent; present the engine it is.
        version: object = qWebEngineChromiumVersion()  # str at runtime; stubs say bytes.
        if isinstance(version, (bytes, bytearray, memoryview)):
            version = bytes(version).decode("ascii", "replace")
        major = str(version).split(".", 1)[0]
        if sys.platform == "win32":
            system = "Windows NT 10.0; Win64; x64"
        elif sys.platform == "darwin":
            system = "Macintosh; Intel Mac OS X 10_15_7"
        else:
            system = "X11; Linux x86_64"
        return f"Mozilla/5.0 ({system}) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"

    @classmethod
    def private_profile(cls, parent: QObject | None = None, *, cache: bool = True) -> QWebEngineProfile:
        profile = QWebEngineProfile(parent)  # No storage name: off the record, memory only.
        profile.setHttpUserAgent(cls.user_agent())
        profile.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.NoPersistentCookies)
        if not cache:
            profile.setHttpCacheType(QWebEngineProfile.HttpCacheType.NoCache)
        return profile

    @staticmethod
    def cookie_dict(cookie: QNetworkCookie) -> dict[str, Any]:
        """The cookie in Chrome DevTools' shape, which SDKCookie.from_browser validates."""
        expires = cookie.expirationDate()
        return {
            "name": bytes(cookie.name().data()).decode("latin-1"),
            "value": bytes(cookie.value().data()).decode("latin-1"),
            "domain": cookie.domain(), "path": cookie.path() or "/",
            "secure": cookie.isSecure(), "httpOnly": cookie.isHttpOnly(),
            "expires": expires.toSecsSinceEpoch() if expires.isValid() else -1,
        }

    @staticmethod
    def sdk_cookie(cookie: SDKCookie) -> QNetworkCookie:
        """A host-only cookie for k.twitchcdn.net, as Kasada itself sets it."""
        result = QNetworkCookie(SDKCookie.NAME.encode(), cookie.value.encode())
        result.setPath("/")
        result.setSecure(True)
        result.setHttpOnly(True)
        result.setSameSitePolicy(QNetworkCookie.SameSite.None_)
        result.setExpirationDate(QDateTime.fromSecsSinceEpoch(int(cookie.expires_at)))
        return result


class _Retained:
    """Keep Python wrappers alive until Qt has destroyed their objects.

    A parentless Qt WebEngine object whose wrapper is garbage-collected is deleted
    on the spot, even mid-teardown, which crashes. Teardown here always goes through
    deleteLater(), so the wrappers must outlive it.
    """

    objects: set[QObject] = set()

    @classmethod
    def until_destroyed(cls, *objects: QObject) -> None:
        for item in objects:
            if item in cls.objects:
                continue
            cls.objects.add(item)
            item.destroyed.connect(lambda *_args, kept=item: cls.objects.discard(kept))


class _CookieJar:
    """Mirror a profile's cookies (HttpOnly included) for one short-lived page."""

    def __init__(self, profile: QWebEngineProfile):
        self.cookies: dict[tuple[str, str, str], dict[str, Any]] = {}
        store = profile.cookieStore()
        store.cookieAdded.connect(self._added)
        store.cookieRemoved.connect(self._removed)

    def _key(self, cookie: dict[str, Any]) -> tuple[str, str, str]:
        return cookie["name"], cookie["domain"], cookie["path"]

    def _added(self, cookie: QNetworkCookie) -> None:
        data = InAppBrowser.cookie_dict(cookie)
        self.cookies[self._key(data)] = data

    def _removed(self, cookie: QNetworkCookie) -> None:
        self.cookies.pop(self._key(InAppBrowser.cookie_dict(cookie)), None)

    def all(self) -> list[dict[str, Any]]:
        return list(self.cookies.values())


class _IntegrityPosts(QWebEngineUrlRequestInterceptor):
    """Count real integrity POSTs leaving the page (runs on Qt WebEngine's IO thread)."""

    def __init__(self, url: str, parent: QObject | None = None):
        super().__init__(parent)
        self.url = QUrl(url)
        self.count = 0

    def interceptRequest(self, info: QWebEngineUrlRequestInfo) -> None:
        if info.requestUrl() == self.url and bytes(info.requestMethod().data()) == b"POST":
            self.count += 1


@dataclass
class _Job:
    original: SessionBundle | SDKBootstrap
    previous_cookie: SDKCookie | None
    initial: bool
    deliver: Callable[[ServerSeed | SessionError], None]
    timeout_ms: int
    cancelled: bool = False
    done: bool = field(default=False)


class IntegrityRunner(QObject):
    """Runs integrity jobs on the GUI thread, where Qt WebEngine must live."""

    requested = Signal(object)
    POLL_MS = 250
    COOKIE_WAIT_S = 3.0

    # Overridable in tests; production uses Twitch's page, SDK and integrity endpoint.
    page_url = BrowserSession.PAGE
    sdk_url = SDKAcquisition.SDK_URL
    integrity_url = "https://gql.twitch.tv/integrity"
    script = SDKAcquisition.SCRIPT

    def __init__(self, parent: QObject | None = None, *, clock: Callable[[], float] = time.time):
        super().__init__(parent)
        self.clock = clock
        self.last_run: _IntegrityRun | None = None  # For tests that play Twitch's cookie server.
        self.requested.connect(self._start, Qt.ConnectionType.QueuedConnection)

    @Slot(object)
    def _start(self, job: _Job) -> None:
        if job.cancelled:
            return
        self.last_run = _IntegrityRun(self, job)
        self.last_run.start()


class _IntegrityRun(QObject):
    """One hidden page: load the Twitch origin, run the SDK script, collect the proof."""

    def __init__(self, runner: IntegrityRunner, job: _Job):
        super().__init__(runner)
        self.runner, self.job = runner, job
        self.acquisition = SDKAcquisition(clock=runner.clock)
        # Parentless: released only after its page is gone (see _dispose).
        self.profile = InAppBrowser.private_profile(None, cache=False)
        self.jar = _CookieJar(self.profile)
        self.posts = _IntegrityPosts(runner.integrity_url, self)
        self.profile.setUrlRequestInterceptor(self.posts)
        self.view = QWebEngineView()
        self.page = QWebEnginePage(self.profile, self.view)
        self.view.setPage(self.page)
        # Only the integrity script needs the network here; no automatic favicon fetch.
        self.page.settings().setAttribute(QWebEngineSettings.WebAttribute.AutoLoadIconsForPage, False)
        # Rendered but never shown, so the page reports itself visible like a real window.
        self.view.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.view.resize(InAppBrowser.PAGE_WIDTH, InAppBrowser.PAGE_HEIGHT)
        self.user_agent = ""
        self.data: dict[str, Any] | None = None
        self.started = 0.0
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self._fail("SDK_TIMEOUT"))

    def start(self) -> None:
        self.timer.start(self.job.timeout_ms)
        if self.job.previous_cookie is not None:
            try:
                self.job.previous_cookie.require_fresh(self.runner.clock())
            except SessionError as error:
                self._finish(error)
                return
            self.profile.cookieStore().setCookie(InAppBrowser.sdk_cookie(self.job.previous_cookie), QUrl(SDKCookie.URL))
        self.page.loadFinished.connect(self._loaded)
        self.view.show()
        # Load an empty document *as* the Twitch page, so the SDK runs in Twitch's origin.
        self.page.setHtml("<!doctype html><html><body></body></html>", QUrl(self.runner.page_url))

    def _loaded(self, ok: bool) -> None:
        if self.job.done:
            return
        if not ok:
            self._fail("SDK_PAGE")
            return
        self.page.loadFinished.disconnect(self._loaded)
        self.page.runJavaScript("navigator.userAgent", 0, self._have_user_agent)

    def _have_user_agent(self, value: Any) -> None:
        if self.job.done:
            return
        if not isinstance(value, str) or not value:
            self._fail("BROWSER_PROTOCOL")
            return
        self.user_agent = value
        headers = SDKAcquisition.issuance_headers(self.job.original)
        # Start the shared SDK script; its promise result is polled from the page.
        call = (
            "(() => { const run = " + self.runner.script + ";"
            " window.__tdmIntegrity = null;"
            " run(" + json.dumps(headers) + ", " + json.dumps(self.runner.sdk_url) + ")"
            ".then(v => { window.__tdmIntegrity = JSON.stringify(v); },"
            " () => { window.__tdmIntegrity = JSON.stringify({failure: 'script'}); });"
            " return true; })()"
        )
        self.page.runJavaScript(call, 0, lambda _ignored: self._poll())

    def _poll(self) -> None:
        if self.job.done:
            return
        if self.job.cancelled:
            self._fail("STOPPED")
            return
        self.page.runJavaScript("window.__tdmIntegrity", 0, self._have_result)

    def _have_result(self, value: Any) -> None:
        if self.job.done:
            return
        if not value:
            QTimer.singleShot(IntegrityRunner.POLL_MS, self, self._poll)
            return
        try:
            self.data = SDKAcquisition.proof(json.loads(value))
        except (SessionError, ValueError, TypeError):
            self._fail("SDK_ISSUANCE")
            return
        if self.posts.count < 1:
            # The proof must come from a real request to Twitch, not page state.
            self._fail("SDK_ISSUANCE")
            return
        self.started = time.monotonic()
        self._collect()

    def _collect(self) -> None:
        if self.job.done or self.data is None:
            return
        if self.job.cancelled:
            self._fail("STOPPED")
            return
        try:
            seed = self.acquisition.complete(
                self.job.original, self.job.previous_cookie, self.user_agent, self.data,
                self.jar.all(), initial=self.job.initial,
            )
        except SessionError as error:
            # Cookie notifications arrive asynchronously; give them a moment.
            if error.code == "SDK_COOKIE" and time.monotonic() - self.started < IntegrityRunner.COOKIE_WAIT_S:
                QTimer.singleShot(IntegrityRunner.POLL_MS, self, self._collect)
                return
            self._finish(error)
            return
        except Exception:
            # Unexpected page data must end the run, not escape into Qt and hang it.
            self._fail("BROWSER_PROTOCOL")
            return
        self._finish(seed)

    def _fail(self, code: str) -> None:
        self._finish(SessionError(code, stage="renewal_issuance", reason="in_app_browser"))

    def _finish(self, result: ServerSeed | SessionError) -> None:
        if self.job.done:
            return
        self.job.done = True
        self.timer.stop()
        try:
            if not self.job.cancelled:
                self.job.deliver(result)
        except RuntimeError:
            pass  # The engine's loop already closed; nobody is waiting any more.
        finally:
            self._dispose()

    def _dispose(self) -> None:
        # Release the view, which owns the page; the profile goes only after the page
        # (Qt warns and can crash otherwise). Never leave a view without its page.
        self.view.hide()
        self.profile.setUrlRequestInterceptor(None)  # type: ignore[arg-type]
        _Retained.until_destroyed(self.view, self.page, self.profile, self)
        self.page.destroyed.connect(self.profile.deleteLater)
        self.view.deleteLater()
        self.deleteLater()


class InAppIssuer:
    """Async integrity issuer for the engine thread, backed by the GUI-thread runner."""

    headless_fallback = False

    # Just above the SDK script's own 90 s deadline, so a stuck page cannot eat the
    # sign-in budget before the Chrome fallback gets its turn.
    def __init__(self, runner: IntegrityRunner, *, timeout: float = 95, clock: Callable[[], float] = time.time,
                 diagnostics: Any = None):
        self.runner, self.timeout, self.clock = runner, timeout, clock
        self.diagnostics = diagnostics  # Recorded here, on the engine thread, like Chrome's path.

    async def issue(self, seed: ServerSeed, *, initial: bool = False) -> ServerSeed:
        seed.cookie.require_fresh(self.clock())
        return await self._run(seed.bundle, seed.cookie, initial=initial)

    async def bootstrap(self, token: str) -> ServerSeed:
        return await self._run(SDKBootstrap.from_token(token), None, initial=True)

    async def _run(self, original: SessionBundle | SDKBootstrap, cookie: SDKCookie | None, *, initial: bool) -> ServerSeed:
        loop = asyncio.get_running_loop()
        future: asyncio.Future[ServerSeed | SessionError] = loop.create_future()

        def deliver(result: ServerSeed | SessionError) -> None:
            def settle() -> None:
                if not future.done():
                    future.set_result(result)
            loop.call_soon_threadsafe(settle)

        job = _Job(original, cookie, initial, deliver, int(self.timeout * 1000))
        self.runner.requested.emit(job)
        try:
            async with asyncio.timeout(self.timeout + 10):  # type: ignore[attr-defined]
                result = await future
        except TimeoutError:
            result = SessionError("SDK_TIMEOUT", stage="renewal_issuance", reason="in_app_browser")
        finally:
            job.cancelled = True  # The GUI side stops and cleans up if still running.
        self._record(result)
        if isinstance(result, SessionError):
            raise result
        return result

    def _record(self, result: ServerSeed | SessionError) -> None:
        # Outcome metadata only: never the proof, token or cookie.
        if self.diagnostics is None:
            return
        if isinstance(result, SessionError):
            self.diagnostics.record("twitch_integrity", {"error": result.code},
                                    outcome="timeout" if result.code == "SDK_TIMEOUT" else "response")
        else:
            self.diagnostics.record("twitch_integrity", status=200)


class SignInDialog(QDialog):
    """Twitch's own sign-in page inside the app; accepted once Twitch sets auth-token."""

    LOGIN_URL = "https://www.twitch.tv/login"
    TOKEN_COOKIE = "auth-token"
    TWITCH_DOMAINS = frozenset({"twitch.tv", ".twitch.tv", "www.twitch.tv", ".www.twitch.tv"})

    def __init__(self, parent=None, *, url: str | None = None):
        super().__init__(parent)
        self.setWindowTitle("Sign in to Twitch")
        self.setModal(True)
        self.resize(520, 760)
        self.setMinimumSize(420, 560)
        self.token = ""
        self.released = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        note = QLabel("Sign in with your Twitch account. Captcha and two-step verification appear "
                      "here too. This app never reads your password; it only keeps the session "
                      "Twitch creates, on this PC.")
        note.setWordWrap(True)
        note.setProperty("role", "muted")
        layout.addWidget(note)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setMaximumHeight(4)
        layout.addWidget(self.progress)
        # Parentless: released only after its page is gone (see done()).
        self.profile = InAppBrowser.private_profile(None)
        self.profile.cookieStore().cookieAdded.connect(self._cookie_added)
        self.view = QWebEngineView(self)
        self.page = QWebEnginePage(self.profile, self.view)
        self.page.newWindowRequested.connect(lambda request: self.page.load(request.requestedUrl()))
        self.page.loadProgress.connect(self.progress.setValue)
        self.page.loadFinished.connect(lambda _ok: self.progress.setVisible(False))
        self.page.loadStarted.connect(lambda: self.progress.setVisible(True))
        self.view.setPage(self.page)
        layout.addWidget(self.view, 1)
        footer = QHBoxLayout()
        self.status = QLabel("Loading Twitch sign-in…")
        self.status.setProperty("role", "muted")
        footer.addWidget(self.status, 1)
        cancel = QPushButton("Cancel")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        layout.addLayout(footer)
        self.page.loadFinished.connect(lambda ok: self.status.setText(
            "Signing in completes automatically." if ok else "Twitch did not load. Check your connection and try again."))
        self.page.load(QUrl(url or self.LOGIN_URL))

    def _cookie_added(self, cookie: QNetworkCookie) -> None:
        data = InAppBrowser.cookie_dict(cookie)
        if (self.released or self.token or data["name"] != self.TOKEN_COOKIE or data["domain"] not in self.TWITCH_DOMAINS
                or not data["secure"] or not data["value"]):
            return
        self.token = data["value"]
        self.status.setText("Signed in. Verifying your account…")
        QTimer.singleShot(0, self, self.accept)  # Dropped if the dialog is gone first.

    def done(self, result: int) -> None:
        # Release the page before its profile, whatever way the dialog closes. A dialog
        # closes once: a late cookie or queued accept cannot reopen or re-finish it.
        if self.released:
            return
        self.released = True
        self.profile.cookieStore().cookieAdded.disconnect(self._cookie_added)
        # The dialog, its view and page go together at the next event-loop pass and
        # the private profile (with Twitch's cookies) right after the page. Keeping
        # the wrappers until then stops garbage collection deleting them mid-teardown.
        _Retained.until_destroyed(self, self.view, self.page, self.profile)
        self.page.destroyed.connect(self.profile.deleteLater)
        self.view.hide()
        self.deleteLater()
        super().done(result)
