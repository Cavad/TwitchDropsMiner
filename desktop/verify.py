"""Packaged smoke check with temporary data, blank browser pages and no credentials."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any


def in_app_browser_checks(report: dict[str, Any]) -> None:
    """The bundled browser engine runs offline pages; no Twitch, account or network use."""
    from PySide6.QtCore import QEventLoop, QTimer, QUrl
    from PySide6.QtWebEngineCore import QWebEnginePage

    from desktop.webengine import InAppBrowser, SignInDialog

    def wait(signal, limit_ms=30000):
        loop = QEventLoop()
        values = []
        signal.connect(lambda *args: (values.append(args), loop.quit()))
        QTimer.singleShot(limit_ms, loop.quit)
        loop.exec()
        assert values, "In-app browser did not respond in time"
        return values[0]

    profile = InAppBrowser.private_profile(None, cache=False)
    page = QWebEnginePage(profile)
    loaded = page.loadFinished
    page.setHtml("<!doctype html><html><body></body></html>", QUrl("https://www.twitch.tv/"))
    assert wait(loaded)[0], "In-app browser could not load a page"
    result = []
    loop = QEventLoop()
    page.runJavaScript("navigator.userAgent", 0, lambda value: (result.append(value), loop.quit()))
    QTimer.singleShot(30000, loop.quit)
    loop.exec()
    assert result and "QtWebEngine" not in result[0] and "Chrome/" in result[0], "In-app browser identity"
    page.deleteLater()
    page.destroyed.connect(profile.deleteLater)
    report["checks"].append("in_app_browser_page")

    dialog = SignInDialog(url="data:text/html,<p>Verification</p>")
    dialog.show()
    assert wait(dialog.page.loadFinished)[0], "In-app sign-in window could not load"
    dialog.reject()
    assert not dialog.token
    report["checks"].append("in_app_sign_in_window")


def run(report_path: str, *, interactive: bool = True) -> int:
    if not interactive:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from desktop.qt_setup import prepare_application

    prepare_application()

    from desktop.engine import MinerEngine
    from desktop.window import MainWindow

    report: dict[str, Any] = {"frozen": bool(getattr(__import__("sys"), "frozen", False)),
                              "browser_mode": "in_app", "checks": []}
    target = Path(report_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    result = 1
    # Not TemporaryDirectory: its cleanup can spin on Windows while a file is still in
    # use, after the report is written. Removal here is best effort and never blocks.
    directory = tempfile.mkdtemp(prefix="tdm-desktop-verification-")
    try:
        os.environ["TDM_DESKTOP_HOME"] = directory
        os.environ["TDM_DATA_DIR"] = str(Path(directory) / "data")
        try:
            import shutil

            from src.auth.server_renewal import OwnedChromium
            from src.auth.session_controller import SessionController

            async def renewal_fallback_check():
                async with (
                    OwnedChromium(executable, background=True).start() as targets,
                    targets.target() as page,
                ):
                    value = await page.command("Runtime.evaluate", {"expression": "1+1", "returnByValue": True})
                    assert value["result"]["value"] == 2

            # Chrome is only the renewal fallback now; check it when it is installed.
            executable = SessionController._browser_executable()
            if Path(executable).is_file() or shutil.which(executable):
                from src.auth.session_bundle import SessionError

                # Hosted runners occasionally fail a cold Chrome start; a real fault
                # fails every attempt, and any other error fails at once.
                for attempt in range(3):
                    try:
                        asyncio.run(renewal_fallback_check())
                        break
                    except SessionError as error:
                        if error.code != "BROWSER_START" or attempt == 2:
                            raise
                        time.sleep(3)
                report["checks"].append("renewal_fallback_browser_protocol_and_cleanup")
            else:
                report["checks"].append("renewal_fallback_browser_not_installed")
            application = QApplication.instance() or QApplication([])
            in_app_browser_checks(report)
            engine = MinerEngine()
            window = MainWindow(engine)
            # Check native tray lifecycle using only this temporary verification window.
            # No startup registry changes and no user notifications are made.
            window.preferences.values["notifications"] = False
            if window.system_tray.available:
                assert window.system_tray.hide_window()
                assert window.isHidden()
                window.system_tray.restore()
                assert not window.isHidden()
                window.hide()
                report["checks"].append("native_tray_hide_and_restore")
            window._render_connection({"phase": "loading", "message": "Loading campaigns…"})
            assert window.connection_progress.value() == 3
            window.navigate(5)
            assert window.pages.currentIndex() == 5
            window.navigate(3)
            window._render_recap({
                "start": "2026-11-07T22:00:00+00:00", "end": "2026-11-08T08:00:00+00:00",
                "watch_minutes": 7, "claimed": 1, "waiting_ms": 60_000, "observed": True,
                "expired": ["Verification campaign"],
            })
            assert "7 confirmed watch min" in window.recap_summary.text()
            assert window.recap_expired.toPlainText() == "Verification campaign"
            window._render_recap({})
            assert window.recap_expired.isHidden() and not window.recap_expired.toPlainText()
            window.navigate(0)
            report["checks"].extend(("connection_progress_and_queue_navigation", "overnight_recap_display"))
            stage = {"settings_sent": False, "settings_saved": False, "snapshot": False}
            timed_out = []

            def snapshot(data):
                stage["snapshot"] = True
                assert not data["logged_in"]
                if not stage["settings_sent"]:
                    stage["settings_sent"] = True
                    engine.submit("settings", {"games_to_watch": ["Desktop verification game"], "priority_list_only": True})
                elif stage["settings_saved"] and data["settings"]["games_to_watch"] == ["Desktop verification game"]:
                    report["checks"].append("engine_snapshot_and_settings_roundtrip")
                    window.grab().save(str(target.with_suffix(".png")))
                    engine.stop()

            def finished(name, success, message):
                if name == "settings":
                    if not success:
                        report["error"] = message
                        engine.stop()
                    stage["settings_saved"] = success

            def fatal(message):
                report["error"] = message
                engine.stop()

            def timeout():
                timed_out.append(True)
                engine.stop()

            engine.snapshot.connect(snapshot)
            engine.command_finished.connect(finished)
            engine.fatal.connect(fatal)
            engine.finished.connect(application.quit)
            timer = QTimer()
            timer.setSingleShot(True)
            timer.timeout.connect(timeout)
            timer.start(45000)
            engine.start()
            application.exec()
            engine.wait()
            if timed_out:
                raise TimeoutError("Desktop engine check timed out")
            if "error" in report or not stage["settings_saved"] or not stage["snapshot"]:
                raise RuntimeError("Desktop engine check did not complete")
            assert (Path(directory) / "data" / "settings.json").exists()
            report["checks"].append("graceful_shutdown_and_persistent_settings")
            result = 0
        except Exception as error:
            report["error"] = f"{type(error).__name__}: {error}"
        finally:
            report["success"] = result == 0
            target.write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        import shutil

        shutil.rmtree(directory, ignore_errors=True)
    return result
