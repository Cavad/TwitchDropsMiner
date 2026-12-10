"""In-app browser: real Qt WebEngine pages against a local fake Twitch, never real Twitch."""

import asyncio
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


pytest.importorskip("PySide6.QtWebEngineWidgets")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from desktop.qt_setup import prepare_application  # noqa: E402


prepare_application()

from PySide6.QtCore import QDateTime, QUrl  # noqa: E402
from PySide6.QtNetwork import QNetworkCookie  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from desktop.webengine import InAppBrowser, InAppIssuer, IntegrityRunner, SignInDialog  # noqa: E402
from src.auth.server_seed import SDKCookie  # noqa: E402
from src.auth.session_bundle import SessionError  # noqa: E402


TOKEN = "a" * 30
# Plays Kasada's SDK: announce load, accept configure(), then announce ready.
FAKE_SDK = ("data:text/javascript,window.KPSDK={configure(){}};"
            "document.dispatchEvent(new Event('kpsdk-load'));"
            "setTimeout(()=>document.dispatchEvent(new Event('kpsdk-ready')),10);")


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class FakeIntegrity(BaseHTTPRequestHandler):
    """Plays gql.twitch.tv/integrity with CORS for the https://www.twitch.tv page."""

    status = 200
    body: dict = {}
    posts: list = []

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "https://www.twitch.tv")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "POST")
        self.send_header("Access-Control-Allow-Private-Network", "true")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_POST(self):
        type(self).posts.append({key.lower(): value for key, value in self.headers.items()})
        payload = json.dumps(type(self).body).encode()
        self.send_response(type(self).status)
        self._cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *_args):
        pass


@pytest.fixture
def fake_twitch():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeIntegrity)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    FakeIntegrity.status = 200
    FakeIntegrity.posts = []
    FakeIntegrity.body = {"token": "proof-1", "expiration": int((time.time() + 3600) * 1000)}
    yield f"http://127.0.0.1:{server.server_address[1]}/integrity"
    server.shutdown()


def runner_for(url, *, sdk=FAKE_SDK):
    runner = IntegrityRunner()
    runner.sdk_url = sdk
    runner.integrity_url = url
    runner.script = IntegrityRunner.script.replace("https://gql.twitch.tv/integrity", url)
    return runner


def run_issuer(app, coroutine_factory, *, on_started=None, limit=60):
    """Run the issuer on a worker asyncio loop while Qt runs here, like the real engine."""
    outcome = {}

    def worker():
        try:
            outcome["value"] = asyncio.run(coroutine_factory())
        except BaseException as error:  # noqa: BLE001 - reported to the test below
            outcome["error"] = error

    thread = threading.Thread(target=worker)
    thread.start()
    deadline = time.monotonic() + limit
    started = False
    while thread.is_alive() and time.monotonic() < deadline:
        app.processEvents()
        if on_started and not started and on_started.__self__.runner.last_run is not None:
            started = True
            on_started()
        time.sleep(0.01)
    thread.join(5)
    for _ in range(20):
        app.processEvents()
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


class CookieServer:
    """Plays k.twitchcdn.net setting Kasada's host-only, HttpOnly session cookie."""

    def __init__(self, runner, expires_in=7200):
        self.runner, self.expires_in = runner, expires_in

    def set_cookie(self):
        cookie = InAppBrowser.sdk_cookie(SDKCookie("kasada-cookie", time.time() + self.expires_in))
        self.runner.last_run.profile.cookieStore().setCookie(cookie, QUrl(SDKCookie.URL))


def test_user_agent_hides_the_qt_token_and_matches_the_engine(app):
    agent = InAppBrowser.user_agent()
    assert "QtWebEngine" not in agent
    assert "Chrome/140.0.0.0" in agent and agent.startswith("Mozilla/5.0 (")


def test_in_app_issuer_bootstraps_a_validated_proof(app, fake_twitch):
    runner = runner_for(fake_twitch)
    cookies = CookieServer(runner)
    issuer = InAppIssuer(runner, timeout=30)
    seed = run_issuer(app, lambda: issuer.bootstrap(TOKEN), on_started=cookies.set_cookie)
    assert seed.bundle.headers["client-integrity"] == "proof-1"
    assert seed.bundle.token == TOKEN
    assert "QtWebEngine" not in seed.bundle.user_agent
    assert seed.cookie.value == "kasada-cookie"
    sent = FakeIntegrity.posts[-1]
    assert sent["authorization"] == f"OAuth {TOKEN}" and sent["x-device-id"]


def test_in_app_issuer_renews_with_the_previous_cookie(app, fake_twitch):
    runner = runner_for(fake_twitch)
    cookies = CookieServer(runner, expires_in=9000)
    issuer = InAppIssuer(runner, timeout=30)
    first = run_issuer(app, lambda: issuer.bootstrap(TOKEN), on_started=cookies.set_cookie)
    runner.last_run = None
    FakeIntegrity.body = {"token": "proof-2", "expiration": int((time.time() + 5400) * 1000)}
    cookies.expires_in = 12000
    renewed = run_issuer(app, lambda: issuer.issue(first), on_started=cookies.set_cookie)
    assert renewed.bundle.headers["client-integrity"] == "proof-2"
    assert renewed.bundle.headers["x-device-id"] == first.bundle.headers["x-device-id"]


@pytest.mark.parametrize(("status", "body", "code"), [
    (403, {"error": "denied"}, "SDK_ISSUANCE"),
    (200, {"token": "proof-1"}, "SDK_ISSUANCE"),  # No expiry.
])
def test_rejected_or_malformed_proofs_fail_closed(app, fake_twitch, status, body, code):
    FakeIntegrity.status, FakeIntegrity.body = status, body
    runner = runner_for(fake_twitch)
    issuer = InAppIssuer(runner, timeout=30)
    with pytest.raises(SessionError) as raised:
        run_issuer(app, lambda: issuer.bootstrap(TOKEN), on_started=CookieServer(runner).set_cookie)
    assert raised.value.code == code


def test_missing_sdk_cookie_fails_closed(app, fake_twitch):
    runner = runner_for(fake_twitch)
    with pytest.raises(SessionError) as raised:
        run_issuer(app, lambda: InAppIssuer(runner, timeout=30).bootstrap(TOKEN))
    assert raised.value.code == "SDK_COOKIE"


def test_sdk_that_never_becomes_ready_times_out(app, fake_twitch):
    runner = runner_for(fake_twitch, sdk="data:text/javascript,window.KPSDK={configure(){}};")
    with pytest.raises(SessionError) as raised:
        run_issuer(app, lambda: InAppIssuer(runner, timeout=2).bootstrap(TOKEN))
    assert raised.value.code == "SDK_TIMEOUT"


def test_proof_without_a_real_integrity_request_is_refused(app, fake_twitch):
    runner = runner_for(fake_twitch)
    # A page that resolves the script without ever calling the integrity endpoint.
    runner.script = ("async function(headers, sdk) { return {status: 200, data: {token: 'forged', "
                     "expiration: Date.now() + 3600000}}; }")
    with pytest.raises(SessionError) as raised:
        run_issuer(app, lambda: InAppIssuer(runner, timeout=30).bootstrap(TOKEN),
                   on_started=CookieServer(runner).set_cookie)
    assert raised.value.code == "SDK_ISSUANCE"


def wait(app, condition, limit=20):
    from PySide6.QtCore import QEvent

    deadline = time.monotonic() + limit
    while not condition() and time.monotonic() < deadline:
        app.processEvents()
        # Outside a running event loop Qt only runs deleteLater() when flushed explicitly.
        QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        time.sleep(0.01)


def twitch_cookie(name, value, *, domain=".twitch.tv", secure=True):
    cookie = QNetworkCookie(name.encode(), value.encode())
    cookie.setDomain(domain)
    cookie.setPath("/")
    cookie.setSecure(secure)
    cookie.setHttpOnly(True)
    cookie.setExpirationDate(QDateTime.currentDateTime().addDays(1))
    return cookie


def test_sign_in_dialog_accepts_once_twitch_sets_the_auth_cookie(app):
    dialog = SignInDialog(url="data:text/html,<p>Fake Twitch login</p>")
    closed = []
    dialog.finished.connect(lambda result: closed.append((result, dialog.token)))
    dialog.show()
    store = dialog.profile.cookieStore()
    # Unrelated, insecure or foreign-domain cookies do not count as signing in.
    store.setCookie(twitch_cookie("unique_id", "x"), QUrl("https://www.twitch.tv/"))
    store.setCookie(twitch_cookie("auth-token", TOKEN, domain=".example.com"), QUrl("https://www.example.com/"))
    store.setCookie(twitch_cookie("auth-token", TOKEN, secure=False), QUrl("http://www.twitch.tv/"))
    wait(app, lambda: False, limit=1)
    assert dialog.isVisible() and not dialog.token and not closed
    store.setCookie(twitch_cookie("auth-token", TOKEN), QUrl("https://www.twitch.tv/"))
    wait(app, lambda: bool(closed))
    assert closed == [(SignInDialog.DialogCode.Accepted, TOKEN)]


def test_sign_in_dialog_cancel_returns_no_token_and_releases_everything(app):
    dialog = SignInDialog(url="data:text/html,<p>Fake Twitch login</p>")
    dialog.show()
    released = []
    dialog.page.destroyed.connect(lambda: released.append("page"))
    dialog.profile.destroyed.connect(lambda: released.append("profile"))
    dialog.destroyed.connect(lambda: released.append("dialog"))
    dialog.reject()
    assert dialog.result() == dialog.DialogCode.Rejected and dialog.token == ""
    del dialog  # Dropping the last reference must not delete it mid-teardown.
    wait(app, lambda: "profile" in released, limit=5)
    # Everything is released, and the private profile (with its cookies) after its page.
    assert set(released) == {"dialog", "page", "profile"}
    assert released.index("page") < released.index("profile")


def test_unexpected_page_data_ends_the_run_instead_of_hanging(app, fake_twitch, monkeypatch):
    runner = runner_for(fake_twitch)

    def broken(*_args, **_kwargs):
        raise KeyError("unexpected")

    monkeypatch.setattr("desktop.webengine.SDKAcquisition.complete", broken)
    with pytest.raises(SessionError) as raised:
        run_issuer(app, lambda: InAppIssuer(runner, timeout=30).bootstrap(TOKEN),
                   on_started=CookieServer(runner).set_cookie, limit=20)
    assert raised.value.code == "BROWSER_PROTOCOL"


def test_closed_sign_in_dialog_ignores_a_late_auth_cookie(app):
    dialog = SignInDialog(url="data:text/html,<p>Fake Twitch login</p>")
    closed = []
    dialog.finished.connect(lambda result: closed.append(result))
    dialog.show()
    store = dialog.profile.cookieStore()
    dialog.reject()
    # Twitch often sets auth-token again after a redirect; a cancelled dialog stays cancelled.
    dialog._cookie_added(twitch_cookie("auth-token", TOKEN))
    store.setCookie(twitch_cookie("auth-token", TOKEN), QUrl("https://www.twitch.tv/"))
    wait(app, lambda: False, limit=1)
    assert closed == [SignInDialog.DialogCode.Rejected] and dialog.token == ""


def test_accepted_sign_in_dialog_finishes_once(app):
    dialog = SignInDialog(url="data:text/html,<p>Fake Twitch login</p>")
    closed = []
    dialog.finished.connect(lambda result: closed.append(result))
    dialog.show()
    dialog._cookie_added(twitch_cookie("auth-token", TOKEN))
    dialog.reject()  # Cancel lands before the queued accept runs.
    wait(app, lambda: False, limit=1)
    assert closed == [SignInDialog.DialogCode.Rejected]


def test_in_app_issuer_records_outcomes_without_secrets(app, fake_twitch, tmp_path):
    from src.diagnostics import Diagnostics

    diagnostics = Diagnostics(tmp_path)
    runner = runner_for(fake_twitch)
    issuer = InAppIssuer(runner, timeout=30, diagnostics=diagnostics)
    run_issuer(app, lambda: issuer.bootstrap(TOKEN), on_started=CookieServer(runner).set_cookie)
    runner.last_run = None
    with pytest.raises(SessionError):
        run_issuer(app, lambda: issuer.bootstrap(TOKEN))  # No SDK cookie this time.
    samples = diagnostics.apis["twitch_integrity"]["samples"]
    assert [sample["status"] for sample in samples] == [200, None]
    text = repr(diagnostics.apis)
    assert TOKEN not in text and "proof-1" not in text and "kasada-cookie" not in text
