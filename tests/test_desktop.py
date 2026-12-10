"""Behavioral checks for the optional native Windows desktop edition."""

import asyncio
import copy
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QObject, Signal
from PySide6.QtWidgets import QApplication, QDialog, QPushButton

from desktop.engine import MinerEngine
from desktop.model import campaign_matches, desktop_home, normalize_games, progress_percent
from desktop.packaging import keep_binary
from desktop.window import MainWindow


class FakeEngine(QObject):
    snapshot = Signal(dict)
    ready = Signal()
    notice = Signal(str)
    fatal = Signal(str)
    login_phase = Signal(str)
    login_finished = Signal(bool, str)
    command_finished = Signal(str, bool, str)
    exported = Signal(str)
    finished = Signal()

    def __init__(self):
        super().__init__()
        self.commands = []

    def submit(self, name, payload=None):
        self.commands.append((name, copy.deepcopy(payload)))

    def isRunning(self):
        return False


@pytest.mark.parametrize("ci", [False, True])
def test_packaged_verification_cli_routes_without_launching_miner(monkeypatch, tmp_path, ci):
    import desktop_main
    from desktop import verify

    report = str(tmp_path / "report.json")
    arguments = ["desktop_main.py", "--verify-build", report] + (["--ci"] if ci else [])
    monkeypatch.setattr(sys, "argv", arguments)
    run = Mock(return_value=0)
    monkeypatch.setattr(verify, "run", run)
    assert desktop_main.main() == 0
    run.assert_called_once_with(report, interactive=not ci)


def test_packaged_verification_ends_the_exe_once_the_report_is_written(monkeypatch, tmp_path):
    import desktop_main
    from desktop import verify

    monkeypatch.setattr(sys, "argv", ["desktop_main.py", "--verify-build", str(tmp_path / "r.json"), "--ci"])
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(verify, "run", Mock(return_value=1))
    exits, stalls = [], []
    monkeypatch.setattr(desktop_main.os, "_exit", exits.append)
    monkeypatch.setattr(desktop_main.sys, "platform", "linux")
    monkeypatch.setattr("faulthandler.dump_traceback_later", lambda *args, **kwargs: stalls.append(kwargs))
    desktop_main.main()
    assert exits == [1]  # The check's own result, without waiting for Qt teardown.
    assert stalls and (tmp_path / "r.stall.txt").exists()


def test_finish_process_exits_only_the_packaged_exe(monkeypatch):
    import desktop_main

    exits = []
    monkeypatch.setattr(desktop_main.os, "_exit", exits.append)
    monkeypatch.delattr(sys, "frozen", raising=False)
    assert desktop_main.finish_process(0) == 0 and exits == []  # From source: normal exit.
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    desktop_main.finish_process(0)
    assert exits == [0]  # The EXE ends at once, after its work is saved.


def test_finish_process_terminates_the_windows_exe_without_dll_unload(monkeypatch):
    import ctypes

    import desktop_main

    terminated, exits = [], []

    class Function:
        def __init__(self, call):
            self.call = call

        def __call__(self, *args):
            return self.call(*args)

    kernel32 = SimpleNamespace(GetCurrentProcess=Function(lambda: "self"),
                               TerminateProcess=Function(lambda handle, code: terminated.append((handle, code))))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kwargs: kernel32, raising=False)
    monkeypatch.setattr(desktop_main.os, "_exit", exits.append)
    monkeypatch.setattr(desktop_main.sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    desktop_main.finish_process(3)
    assert terminated == [("self", 3)] and exits == [3]  # _exit only if terminate returned.
    # The pseudo-handle must be typed as a full handle, not truncated to a C int.
    assert kernel32.GetCurrentProcess.restype is ctypes.wintypes.HANDLE
    assert kernel32.TerminateProcess.argtypes[0] is ctypes.wintypes.HANDLE


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def snapshot():
    return {
        "logged_in": False,
        "settings": {
            "games_to_watch": ["First game"], "games_available": ["First game", "Second game"],
            "priority_list_only": True, "minimum_refresh_interval_minutes": 30,
            "mining_benefits": dict.fromkeys(("BADGE", "EMOTE", "DIRECT_ENTITLEMENT", "UNKNOWN"), True),
        },
        "campaigns": [], "history": [], "lines": [],
    }


TOKEN = "a" * 30


class FakeSignInDialog(QDialog):
    """Stands in for the in-app Twitch page; tests decide how sign-in ends."""

    opened = []

    def __init__(self, parent=None):
        super().__init__(parent)
        self.token = ""
        type(self).opened.append(self)

    def finish(self, token=TOKEN):
        self.token = token
        self.accept()


@pytest.fixture
def window(app, monkeypatch):
    # Never load real Twitch pages from window tests.
    FakeSignInDialog.opened = []
    monkeypatch.setattr("desktop.webengine.SignInDialog", FakeSignInDialog)
    engine = FakeEngine()
    widget = MainWindow(engine)
    engine.ready.emit()
    engine.snapshot.emit(snapshot())
    yield widget, engine
    widget.close()
    widget.deleteLater()
    app.processEvents()


def test_desktop_data_is_not_written_inside_bundle(monkeypatch, tmp_path):
    monkeypatch.setenv("TDM_DESKTOP_HOME", str(tmp_path / "desktop"))
    assert desktop_home() == tmp_path / "desktop"
    data_dir = tmp_path / "private-data"
    environment = {**os.environ, "TDM_DATA_DIR": str(data_dir)}
    result = subprocess.run(
        [sys.executable, "-c", "from src.config.paths import DATA_DIR; print(DATA_DIR)"],
        cwd=Path(__file__).resolve().parents[1], env=environment,
        capture_output=True, text=True, check=True,
    )
    assert Path(result.stdout.strip()) == data_dir
    assert data_dir.is_dir()


def test_game_and_campaign_rules_do_not_invent_progress():
    assert normalize_games(" First\nfirst\n Second \n\n") == ["First", "Second"]
    assert progress_percent(None) == 0
    assert progress_percent({"current_minutes": 900, "required_minutes": 60}) == 100
    assert progress_percent({"current_minutes": 5, "required_minutes": 0}) == 0
    assert progress_percent({"current_minutes": 15, "required_minutes": 60}) == 25
    campaign = {"name": "Weekend", "game_name": "Example", "active": True, "finished": False}
    assert campaign_matches(campaign, "EXAMPLE", "Active")
    assert not campaign_matches(campaign, "wrong", "All campaigns")
    assert not campaign_matches(campaign, "", "Completed")
    assert campaign_matches({**campaign, "finished": True}, "", "Completed")


@pytest.mark.parametrize("name", ["icuuc.dll", "PySide6\\ICUUC.dll", "ucrtbase.dll", "api-ms-win-crt-runtime-l1-1-0.dll"])
def test_packaging_never_shadows_windows_icu_or_api_runtime(name):
    assert not keep_binary(name)
    assert keep_binary("PySide6\\Qt6Core.dll")
    assert keep_binary("python312.dll")




def test_successful_login_renders_actual_snapshot_and_changes_primary_action(window):
    widget, engine = window
    data = snapshot()
    data.update(logged_in=True, total_claimed=3, progress={"drop_name": "Test reward", "game_name": "First game", "current_minutes": 15, "required_minutes": 60})
    engine.snapshot.emit(data)
    assert widget.metrics[1].text() == "3"
    assert widget.mining_title.text() == "Test reward"
    assert widget.mining_progress.value() == 25
    widget.connect_button.click()
    assert widget.pages.currentIndex() == 0
    assert not engine.commands
    widget.pause_button.click()
    assert engine.commands[-1] == ("pause", True)


def acknowledge_games(engine, games, success=True, **extra):
    data = snapshot()
    if success:
        data["settings"].update({"games_to_watch": games, **extra})
    engine.snapshot.emit(data)
    engine.command_finished.emit("games", success, "" if success else "Failed")


def test_mining_list_edits_save_immediately_and_queue_later_edits(window):
    widget, engine = window
    widget.game_picker.setCurrentText("Second game")
    widget._add_game()
    assert engine.commands[-1] == ("games", {
        "games_to_watch": ["First game", "Second game"], "priority_list_only": True,
        "allow_unlinked_campaigns": False,
    })
    widget.game_picker.setCurrentText("Third game")
    widget._add_game()
    # One save at a time; the newer edit waits for the acknowledgement.
    assert sum(name == "games" for name, _ in engine.commands) == 1
    acknowledge_games(engine, ["First game", "Second game"])
    assert widget._game_names() == ["First game", "Second game", "Third game"]
    assert engine.commands[-1][1]["games_to_watch"] == ["First game", "Second game", "Third game"]
    acknowledge_games(engine, ["First game", "Second game", "Third game"])
    assert not widget._games_dirty()
    assert widget.games_status.text() == "Mining list saved."
    assert not widget.save_button.isEnabled()


def test_failed_mining_list_save_keeps_edits_and_offers_retry(window):
    widget, engine = window
    widget.game_picker.setCurrentText("Second game")
    widget._add_game()
    acknowledge_games(engine, [], success=False)
    assert widget._game_names() == ["First game", "Second game"]
    assert widget._games_dirty() and not widget.games_retry.isHidden()
    assert "not saved" in widget.games_status.text()
    # Later snapshots of the old saved list must not discard the unsaved edit.
    engine.snapshot.emit(snapshot())
    assert widget._game_names() == ["First game", "Second game"]
    widget.games_retry.click()
    assert engine.commands[-1][1]["games_to_watch"] == ["First game", "Second game"]
    acknowledge_games(engine, ["First game", "Second game"])
    assert not widget._games_dirty() and widget.games_retry.isHidden()


def test_reward_settings_save_without_resending_the_mining_list(window):
    widget, engine = window
    widget.interval.setValue(45)
    widget.save_button.click()
    assert engine.commands[-1] == ("settings", {
        "mining_benefits": dict.fromkeys(("DIRECT_ENTITLEMENT", "BADGE", "EMOTE", "UNKNOWN"), True),
        "minimum_refresh_interval_minutes": 45,
    })


def test_successful_save_clears_dirty_only_after_confirmed_snapshot(window):
    widget, engine = window
    widget.game_picker.setCurrentText("Second game")
    widget._add_game()
    widget.save_button.click()
    data = snapshot()
    data["settings"]["games_to_watch"] = ["First game", "Second game"]
    engine.snapshot.emit(data)
    engine.command_finished.emit("settings", True, "")
    assert not widget.settings_dirty
    assert not widget.save_button.isEnabled()
    assert widget._game_names() == ["First game", "Second game"]


def test_campaign_addition_saves_once_and_keeps_the_campaigns_page(window):
    widget, engine = window
    widget.navigate(1)
    widget._add_campaign_game("Campaign game")
    assert widget._game_names() == ["First game", "Campaign game"]
    assert widget.pages.currentIndex() == 1
    assert engine.commands[-1][0] == "games"
    widget._add_campaign_game("CAMPAIGN GAME")
    assert widget.games_list.count() == 2
    assert sum(name == "games" for name, _ in engine.commands) == 1


def add_buttons(widget):
    # Rebuilt cards are released with deleteLater(); flush them before inspecting.
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    return [button for button in widget.findChildren(QPushButton)
            if button.text().startswith("Add to mining list")]


def test_campaign_add_action_follows_mining_list(window):
    widget, engine = window
    data = snapshot()
    data["campaigns"] = [{"game_name": "Second game", "name": "November", "drops": [], "active": True}]
    engine.snapshot.emit(data)
    assert len(add_buttons(widget)) == 1
    add_buttons(widget)[0].click()
    # The action disappears as soon as the game is added, before the save completes.
    assert add_buttons(widget) == []
    saved = copy.deepcopy(data)
    saved["settings"]["games_to_watch"] = ["First game", "Second game"]
    engine.snapshot.emit(saved)
    engine.command_finished.emit("games", True, "")
    assert add_buttons(widget) == []
    widget.games_list.setCurrentRow(1)
    widget._remove_game()
    assert len(add_buttons(widget)) == 1


def test_campaign_add_action_hides_for_games_loaded_in_the_same_update(window):
    widget, engine = window
    data = snapshot()
    data["settings"]["games_to_watch"] = ["First game", "Second game"]
    data["campaigns"] = [{"game_name": "Second game", "name": "November", "drops": [], "active": True}]
    engine.snapshot.emit(data)
    assert add_buttons(widget) == []


def unlinked_campaign(game="First game", url="https://example.com/link", **extra):
    return {"game_name": game, "name": "Campaign", "linked": False, "link_url": url, "expired": False,
            "drops": [{"name": "Reward", "benefits": [{"type": "DIRECT_ENTITLEMENT"}]}], **extra}


def test_mining_list_marks_unlinked_games_and_opens_their_link(window, monkeypatch):
    widget, engine = window
    opened = []
    monkeypatch.setattr("desktop.window.QDesktopServices.openUrl", lambda url: opened.append(url.toString()))
    data = snapshot()
    data["campaigns"] = [unlinked_campaign()]
    engine.snapshot.emit(data)
    item = widget.games_list.item(0)
    assert item.text() == "First game   ⚠ Account not linked"
    assert widget._game_names() == ["First game"]
    assert not widget.link_button.isEnabled()
    widget.games_list.setCurrentRow(0)
    assert widget.link_button.isEnabled()
    widget.link_button.click()
    assert opened == ["https://example.com/link"]
    link = next(b for b in widget.findChildren(QPushButton) if b.text().startswith("Link account on Twitch"))
    link.click()
    assert opened[-1] == "https://example.com/link"
    data["campaigns"] = [unlinked_campaign(linked=True)]
    engine.snapshot.emit(data)
    assert item.text() == "First game" and not widget.link_button.isEnabled()


def test_unlinked_toggle_saves_with_the_mining_list(window):
    widget, engine = window
    widget.allow_unlinked.setChecked(True)
    assert engine.commands[-1] == ("games", {
        "games_to_watch": ["First game"], "priority_list_only": True, "allow_unlinked_campaigns": True,
    })
    acknowledge_games(engine, ["First game"], allow_unlinked_campaigns=True)
    assert widget.allow_unlinked.isChecked()
    engine.snapshot.emit({**snapshot(), "settings": {**snapshot()["settings"], "allow_unlinked_campaigns": False}})
    assert not widget.allow_unlinked.isChecked()


def test_export_uses_entire_backend_content_and_reports_unwritable_path(window, tmp_path):
    widget, engine = window
    widget.export_path = tmp_path / "history.csv"
    engine.exported.emit("\ufeffgame,reward\nExample,Reward\n")
    assert (tmp_path / "history.csv").read_text(encoding="utf-8").startswith("\ufeffgame,reward")
    widget.export_path = tmp_path / "not-created" / "history.csv"
    engine.exported.emit("content")
    assert "Could not save" in widget.banner_text.text()


def test_startup_failure_disables_actions(window):
    widget, engine = window
    engine.fatal.emit("Startup failed")
    assert not widget.connect_button.isEnabled()
    assert not widget.pause_button.isEnabled()
    assert not widget.save_button.isEnabled()
    assert widget.banner_text.text() == "Startup failed"






def test_native_layout_fits_supported_window_sizes(window, app):
    widget, _engine = window
    for width, height in ((1280, 860), (1000, 720)):
        widget.resize(width, height)
        widget.show()
        app.processEvents()
        assert widget.connect_button.geometry().width() >= 190
        assert widget.pages.width() > 650
        assert widget.status_line.geometry().bottom() <= widget.centralWidget().height()


def test_long_login_error_and_waiting_hint_do_not_overlap_controls(window, app):
    from PySide6.QtCore import QPoint

    widget, engine = window
    widget.resize(1000, 720)
    widget.show()
    start_sign_in(widget, app)
    widget.show_notice("The temporary browser profile could not be deleted. " * 4, persistent=True)
    app.processEvents()
    copy_bottom = widget.hero_copy.mapTo(widget.centralWidget(), QPoint(0, widget.hero_copy.height())).y()
    button_top = widget.connect_button.mapTo(widget.centralWidget(), QPoint(0, 0)).y()
    button_bottom = widget.connect_button.mapTo(widget.centralWidget(), QPoint(0, widget.connect_button.height())).y()
    hint_top = widget.login_hint.mapTo(widget.centralWidget(), QPoint(0, 0)).y()
    assert copy_bottom < button_top
    assert button_bottom < hint_top
    assert widget.hero_copy.height() >= widget.hero_copy.heightForWidth(widget.hero_copy.width())
    assert widget.overview_scroll.verticalScrollBar().maximum() > 0
    assert widget.overview_scroll.widget().width() <= widget.overview_scroll.viewport().width(), overview_widths(widget)








def test_progress_recovery_action_and_queue_keep_current_page(window):
    widget, engine = window
    widget.navigate(5)
    widget._render_connection({"phase": "attention", "message": "Retry verification", "can_recover": True,
                               "diagnostic": {"code": "CATALOG", "stage": "issued_validation", "reason": "integrity"}})
    assert not widget.recover_button.isHidden()
    assert "issued_validation" in widget.connection_message.text()
    widget.recover_button.click()
    assert engine.commands[-1] == ("recover", None)
    widget._render_connection({"phase": "loading", "message": "Loading"})
    assert widget.connection_progress.value() == 3 and widget.recover_button.isHidden()
    row = {"id": "one", "game": "Game", "campaign": "Campaign", "reward": "Reward", "chain_minutes": 65,
           "estimated_finish": "2026-11-06T14:30:01+00:00", "deadline": "2026-11-06T16:00:00+00:00", "fits": True}
    widget._render_queue([row])
    assert widget.queue_table.item(0, 2).text() == "1h 05m"
    assert widget.queue_table.item(0, 5).text() == "May fit"
    signature = widget.queue_signature
    widget._render_queue([{**row, "estimated_finish": "2026-11-06T14:30:03+00:00"}])
    assert widget.queue_signature == signature and widget.pages.currentIndex() == 5


def test_close_to_tray_keeps_engine_running_and_explicit_quit_stops(window, monkeypatch):
    from PySide6.QtGui import QCloseEvent

    widget, engine = window
    engine.isRunning = lambda: True
    engine.stop = Mock()
    widget.preferences.values["close_to_tray"] = True
    widget.system_tray.available = True
    widget.system_tray.hide_window = Mock(return_value=True)
    event = QCloseEvent()
    widget.closeEvent(event)
    assert not event.isAccepted() and not widget.closing
    engine.stop.assert_not_called()
    widget.system_tray.hide_window.assert_called_once()
    widget.force_quit = True
    widget.closeEvent(QCloseEvent())
    engine.stop.assert_called_once()
    assert widget.closing
    engine.isRunning = lambda: False


def test_no_tray_never_hides_window_and_close_stops_engine(window):
    from PySide6.QtGui import QCloseEvent

    widget, engine = window
    widget.system_tray.available = False
    widget.system_tray.hide_window = Mock(return_value=False)
    widget._hide_to_tray()
    assert "tray" in widget.banner_text.text().lower()
    engine.isRunning = lambda: True
    engine.stop = Mock()
    widget.preferences.values["close_to_tray"] = True
    widget.closeEvent(QCloseEvent())
    engine.stop.assert_called_once()
    engine.isRunning = lambda: False


def test_desktop_options_save_is_local_and_updates_queue_policy(window, tmp_path):
    from desktop.preferences import DesktopPreferences

    widget, engine = window
    widget.preferences = DesktopPreferences(tmp_path / "desktop.json")
    widget.desktop_options["automatic_queue"].setChecked(False)
    widget._save_desktop_options()
    assert not widget.desktop_options_dirty
    assert engine.commands[-1] == ("desktop_policy", False)
    assert not DesktopPreferences(tmp_path / "desktop.json").values["automatic_queue"]


@pytest.mark.asyncio
async def test_saved_recovery_retries_then_refreshes_without_login_browser(app, monkeypatch):
    from src.auth.recovery import SessionRecovery
    from src.auth.session_bundle import SessionError

    monkeypatch.setattr(SessionRecovery, "DELAYS", (0, 0))
    engine = MinerEngine()
    controller = SimpleNamespace(session=SimpleNamespace(seed=lambda: object()),
                                 renew_once=AsyncMock(side_effect=[SessionError("CATALOG", reason="integrity"), {}]))
    engine.client = SimpleNamespace(session_controller=controller, request_inventory_refresh=Mock())
    await engine._recover()
    assert controller.renew_once.await_count == 2
    engine.client.request_inventory_refresh.assert_called_once()
    assert not engine.recovering and engine.connection_error is None
    assert engine.connection["phase"] == "loading"


@pytest.mark.asyncio
async def test_saved_recovery_does_not_retry_account_failure_and_clears_busy(app):
    from src.auth.session_bundle import SessionError

    engine = MinerEngine()
    renew = AsyncMock(side_effect=SessionError("ACCOUNT_MISMATCH"))
    engine.client = SimpleNamespace(session_controller=SimpleNamespace(session=SimpleNamespace(seed=lambda: object()), renew_once=renew))
    with pytest.raises(SessionError, match="ACCOUNT_MISMATCH"):
        await engine._recover()
    renew.assert_awaited_once()
    assert not engine.recovering and engine.connection_error.code == "ACCOUNT_MISMATCH"


@pytest.mark.parametrize(("pending", "state", "expected"), [(True, "IDLE", "loading"), (False, "INVENTORY_FETCH", "loading"), (False, "IDLE", "ready")])
def test_cached_inventory_does_not_report_ready_during_refresh(app, monkeypatch, pending, state, expected):
    from desktop.planning import MiningPlanner

    engine = MinerEngine()
    gui = Mock()
    gui.status.get.return_value = "Status"
    gui.login.get_status.return_value = {}
    gui.progress.get_current_drop.return_value = None
    gui.channels.get_channels.return_value = []
    gui.inv.get_campaigns.return_value = []
    gui.settings.get_settings.return_value = {}
    gui.output.get_history.return_value = []
    engine.client = SimpleNamespace(gui=gui, _auth_state=SimpleNamespace(_logged_in=SimpleNamespace(is_set=lambda: True)),
                                     _inventory_loaded=True, _inventory_refresh_pending=pending, _state=SimpleNamespace(name=state),
                                     session_controller=SimpleNamespace(status=lambda: {}, session=SimpleNamespace(seed=lambda: None)),
                                     pause_info=lambda: {}, drop_history=SimpleNamespace(get_entries=lambda **kwargs: [], total_count=0))
    monkeypatch.setattr(MiningPlanner, "build", lambda _: [])
    monkeypatch.setattr(engine.mining_health, "update", lambda *args, **kwargs: {})
    assert engine._snapshot()["connection"]["phase"] == expected








def test_copy_connection_diagnostics_projects_safe_fields_only(window, app):
    widget, _ = window
    widget._render_connection({
        "phase": "attention", "can_recover": True,
        "diagnostic": {"code": "SAVE", "stage": "persistence", "reason": "secret-value",
                       "session": "secret-value", "http_status": 503},
    })
    assert "write access" in widget.connection_message.text()
    widget.copy_diagnostics.click()
    copied = app.clipboard().text()
    assert "secret-value" not in copied
    assert '"code": "SAVE"' in copied
    assert '"http_status": 503' in copied





def test_importing_desktop_ui_defers_miner_storage_paths():
    result = subprocess.run(
        [sys.executable, "-c",
         "import sys; import desktop.window; assert 'src.config.paths' not in sys.modules"],
        capture_output=True, text=True, check=False, timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_activity_shows_overnight_recap_and_clears_private_campaigns_on_logout(window):
    widget, _ = window
    widget._render_recap({
        "start": "2026-11-07T22:00:00+00:00", "end": "2026-11-08T08:00:00+00:00",
        "watch_minutes": 31, "claimed": 2, "waiting_ms": 125_000, "observed": True,
        "expired": ["<Campaign name>"],
    })
    assert "31 confirmed watch min" in widget.recap_summary.text()
    assert "2 rewards claimed" in widget.recap_summary.text()
    assert "2m waiting" in widget.recap_summary.text()
    assert widget.recap_expired.toPlainText() == "<Campaign name>"
    widget._render_recap({})
    assert widget.recap_expired.isHidden()
    assert widget.recap_expired.toPlainText() == ""




def connected_client(state):
    return SimpleNamespace(
        cancel_helper=AsyncMock(),
        _auth_state=SimpleNamespace(_logged_in=SimpleNamespace(is_set=lambda: state["connected"])),
        session_controller=SimpleNamespace(session=SimpleNamespace(
            status=lambda: {"state": "ready" if state["connected"] else "logged_out"},
        )),
    )




def test_failed_sign_in_diagnostic_clears_when_saved_session_connects_later(app):
    from src.auth.session_bundle import SessionError

    state = {"connected": False}
    engine = MinerEngine()
    engine.client = connected_client(state)
    failure = SessionError("HELPER_EXPIRED", stage="helper_admission", reason="http_error").diagnostic
    engine.connection_error = engine.login_diagnostic = failure
    engine._clear_stale_login_error()
    assert engine.connection_error is failure
    state["connected"] = True
    engine._clear_stale_login_error()
    assert engine.connection_error is None and engine.login_diagnostic is None
    # Renewal and recovery failures are not sign-in leftovers and stay visible.
    renewal = SessionError("SDK_TIMEOUT", stage="renewal_issuance", reason="timeout").diagnostic
    engine.connection_error = renewal
    engine._clear_stale_login_error()
    assert engine.connection_error is renewal






def test_recap_date_selection_survives_updates_and_clears_on_logout(window):
    widget, _ = window
    current = {"start": "2026-11-08T22:00:00+00:00", "end": "2026-11-09T08:00:00+00:00",
               "watch_minutes": 10, "claimed": 0, "waiting_ms": 0, "observed": True, "expired": []}
    old = {**current, "start": "2026-11-07T22:00:00+00:00", "end": "2026-11-08T08:00:00+00:00",
           "watch_minutes": 25}
    widget._render_recap({**current, "history": [old]})
    widget.recap_night.setCurrentIndex(1)
    widget._render_recap({**current, "watch_minutes": 15, "history": [old]})
    assert "25 confirmed watch min" in widget.recap_summary.text()
    widget._render_recap({})
    assert widget.recap_night.count() == 0


def test_campaign_troubleshooting_requests_the_clicked_campaign(window):
    widget, engine = window
    data = snapshot()
    data["campaigns"] = [{"id": "specific", "name": "Campaign", "game_name": "Game"}]
    engine.snapshot.emit(data)
    action = next(item for item in widget.findChildren(QPushButton) if item.text() == "Why am I not earning this?")
    action.click()
    assert engine.commands[-1] == ("campaign_help", "specific")


def test_campaign_troubleshooting_shows_first_blocker_immediately(window):
    from PySide6.QtWidgets import QMessageBox

    widget, engine = window
    engine.command_finished.emit("campaign_help", True, "<Campaign>\n\nFirst reward: Link your account.\n\nSecond reward: Claim the prerequisite.")
    dialog = widget.findChild(QMessageBox)
    assert dialog.text() == "<Campaign>"
    assert dialog.informativeText() == "First reward: Link your account."
    assert "Second reward" in dialog.detailedText()
    dialog.close()


def test_theme_picker_applies_immediately_and_saves_only_the_theme(window, tmp_path):
    from desktop.preferences import DesktopPreferences
    from desktop.themes import THEMES

    widget, _ = window
    widget.preferences = DesktopPreferences(tmp_path / "desktop.json")
    # An unsaved desktop option must not be saved along with the theme.
    widget.desktop_options["notifications"].setChecked(False)
    widget.theme_picker.setCurrentIndex(widget.theme_picker.findData("office"))
    assert widget.theme.key == "office"
    assert widget.styleSheet().startswith(THEMES["office"].stylesheet())
    assert "QComboBox::down-arrow" in widget.styleSheet()
    assert all(art.theme.key == "office" for art in widget.theme_art)
    assert len(widget.theme_art) == 6  # Overview plus five page headers.
    assert widget.theme_description.text() == THEMES["office"].description
    saved = DesktopPreferences(tmp_path / "desktop.json").values
    assert saved["theme"] == "office" and saved["notifications"] is True
    widget._ready()
    assert THEMES["office"].colors["success"] in widget.engine_indicator.styleSheet()
    # Saving desktop options later keeps the chosen theme.
    widget._save_desktop_options()
    assert DesktopPreferences(tmp_path / "desktop.json").values["theme"] == "office"


def test_theme_save_failure_restores_the_previous_theme(window, monkeypatch):
    widget, _ = window

    def fail(_values):
        raise OSError("read-only")

    monkeypatch.setattr(widget.preferences, "save", fail)
    before = widget.theme.key
    widget.theme_picker.setCurrentIndex(widget.theme_picker.findData("neon_hollow"))
    assert widget.theme.key == before
    assert widget.theme_picker.currentData() == before
    assert "Could not save the theme" in widget.banner_text.text()


@pytest.mark.parametrize("key", ["midnight", "neon_hollow", "office"])
def test_buttons_keep_their_size_when_focused_and_connect_width_is_stable(window, key):
    from pathlib import Path

    from PySide6.QtCore import Qt

    widget, _ = window
    widget.apply_theme(key)
    widget.show()
    widget.cancel_login.show()
    for item in [widget.connect_button, widget.cancel_login, widget.navigation[0]]:
        item.setEnabled(True)
        item.clearFocus()
        item.style().unpolish(item)
        item.style().polish(item)
        plain = item.sizeHint()
        item.setFocus(Qt.FocusReason.TabFocusReason)
        item.style().unpolish(item)
        item.style().polish(item)
        assert item.sizeHint() == plain, item.text()
    widths = set()
    for text in widget.CONNECT_TEXTS:
        widget.connect_button.setText(text)
        QApplication.processEvents()
        assert widget.connect_button.sizeHint().width() <= widget.connect_button.minimumWidth(), text
        widths.add(widget.connect_button.width())
    assert len(widths) == 1
    down, up = widget.control_arrows.paths(widget.theme.color("muted"))
    assert Path(down).is_file() and Path(up).is_file()


def overview_widths(widget):
    """The widest visible overview widgets, to explain any sideways overflow."""
    from PySide6.QtWidgets import QWidget

    content = widget.overview_scroll.widget()
    rows = sorted(((child.minimumSizeHint().width(), child.minimumWidth(), type(child).__name__,
                    child.objectName(), str(getattr(child, "text", lambda: "")())[:40])
                   for child in content.findChildren(QWidget) if child.isVisible()), reverse=True)
    return f"content min {content.minimumSizeHint().width()}; widest: {rows[:12]}"


def test_overview_artwork_hides_whenever_it_would_overflow(window, app):
    widget, engine = window
    widget.resize(1000, 720)
    widget.show()
    start_sign_in(widget, app)
    # Reproduce the Windows case: artwork still visible after the window shrank.
    widget.overview_scroll.artwork.show()
    for _ in range(10):  # Let the deferred check and scroll-area relayout settle.
        app.processEvents()
    assert not widget.overview_scroll.artwork.isVisible()
    assert widget.overview_scroll.widget().width() <= widget.overview_scroll.viewport().width(), overview_widths(widget)
    widget.resize(1600, 900)
    for _ in range(10):  # Let the deferred check and scroll-area relayout settle.
        app.processEvents()
    assert widget.overview_scroll.artwork.isVisible()
    assert widget.overview_scroll.widget().width() <= widget.overview_scroll.viewport().width(), overview_widths(widget)




def test_sign_in_controls_fit_the_minimum_window_with_windows_button_widths(window, app):
    """Windows' style measured Connect 312px and Cancel ~132px wide."""
    widget, engine = window
    widget.resize(1000, 720)
    widget.show()
    start_sign_in(widget, app)
    widget.connect_button.setMinimumWidth(312)
    widget.cancel_login.setMinimumWidth(132)
    for _ in range(10):
        app.processEvents()
    assert widget.overview_scroll.widget().width() <= widget.overview_scroll.viewport().width(), overview_widths(widget)
    assert widget.cancel_login.isVisible()
    connect_bottom = widget.connect_button.mapTo(widget, widget.connect_button.rect().bottomLeft()).y()
    assert widget.cancel_login.mapTo(widget, widget.cancel_login.rect().topLeft()).y() > connect_bottom


def test_quit_from_tray_ends_the_application_once_the_engine_stops(window, monkeypatch):
    """Regression: quitting while hidden in the tray left a windowless process running."""
    widget, engine = window
    quits = []
    monkeypatch.setattr("desktop.window.QApplication.quit", lambda: quits.append(True))
    # Run deferred (0 ms) callbacks at once; the 75 s watchdog never fires here.
    monkeypatch.setattr("desktop.window.QTimer.singleShot", lambda ms, callback: callback() if ms == 0 else None)
    widget.system_tray.stop = Mock()
    running = [True]
    engine.isRunning = lambda: running[0]
    engine.stop = Mock()
    widget.hide()  # In the tray.
    widget._request_quit()
    engine.stop.assert_called_once()
    assert widget.closing and not quits
    running[0] = False
    engine.finished.emit()  # The engine thread ends.
    assert quits == [True]
    widget.system_tray.stop.assert_called()
    widget.close()  # A repeated close never quits twice.
    assert quits == [True]


def test_session_end_stops_cleanly_even_in_tray_mode_with_unsaved_changes(window, monkeypatch):
    widget, engine = window
    asked = Mock()
    monkeypatch.setattr("desktop.window.QMessageBox.question", asked)
    engine.isRunning = lambda: True
    engine.stop = Mock()
    widget.preferences.values["close_to_tray"] = True
    widget.system_tray.available = True
    widget.settings_dirty = True
    widget.prepare_session_end()
    asked.assert_not_called()
    engine.stop.assert_called_once()
    assert widget.closing
    engine.isRunning = lambda: False


def test_stuck_engine_shutdown_still_quits(window, monkeypatch):
    widget, engine = window
    quits = []
    monkeypatch.setattr("desktop.window.QApplication.quit", lambda: quits.append(True))
    monkeypatch.setattr("desktop.window.QTimer.singleShot", lambda _ms, callback: None)
    engine.isRunning = lambda: True
    engine.stop = Mock()
    widget._request_quit()
    monkeypatch.setattr("desktop.window.QTimer.singleShot", lambda _ms, callback: callback())
    widget._shutdown_timeout()
    assert quits == [True]
    engine.isRunning = lambda: False


def test_application_lifecycle_and_bounded_engine_stop(app):
    import desktop_main

    window = SimpleNamespace(prepare_session_end=Mock())
    app.setQuitOnLastWindowClosed(True)
    desktop_main.install_lifecycle(app, window)
    assert not app.quitOnLastWindowClosed()
    app.commitDataRequest.disconnect(window.prepare_session_end)
    app.setQuitOnLastWindowClosed(True)

    stopped = SimpleNamespace(isRunning=lambda: False, stop=Mock(), wait=Mock())
    assert desktop_main.stop_engine(stopped)
    stopped.stop.assert_not_called()
    stuck = SimpleNamespace(isRunning=lambda: True, stop=Mock(), wait=Mock(return_value=False))
    assert not desktop_main.stop_engine(stuck, 5)
    stuck.stop.assert_called_once()
    stuck.wait.assert_called_once_with(5)


def test_quit_completes_when_engine_stops_while_unsaved_prompt_is_open(window, monkeypatch):
    """Review finding: the window stayed on 'Closing…' forever after Discard."""
    from PySide6.QtWidgets import QMessageBox

    widget, engine = window
    quits = []
    monkeypatch.setattr("desktop.window.QApplication.quit", lambda: quits.append(True))
    monkeypatch.setattr("desktop.window.QTimer.singleShot", lambda ms, callback: callback() if ms == 0 else None)
    running = [True]
    engine.isRunning = lambda: running[0]
    engine.stop = Mock()
    widget.settings_dirty = True

    def discard_after_engine_stops(*_args, **_kwargs):
        running[0] = False
        engine.finished.emit()  # Delivered while the question is still open.
        return QMessageBox.StandardButton.Discard

    monkeypatch.setattr("desktop.window.QMessageBox.question", discard_after_engine_stops)
    widget._request_quit()
    assert quits == [True]


def test_watchdog_quits_even_if_the_engine_already_stopped(window, monkeypatch):
    widget, engine = window
    quits = []
    monkeypatch.setattr("desktop.window.QApplication.quit", lambda: quits.append(True))
    monkeypatch.setattr("desktop.window.QTimer.singleShot", lambda ms, callback: callback() if ms == 0 else None)
    engine.isRunning = lambda: False
    widget.closing = True
    widget._shutdown_timeout()
    assert quits == [True]
    widget._shutdown_timeout()
    assert quits == [True]


def test_session_end_waits_briefly_for_the_engine_then_quits(window, monkeypatch):
    widget, engine = window
    quits = []
    monkeypatch.setattr("desktop.window.QApplication.quit", lambda: quits.append(True))
    monkeypatch.setattr("desktop.window.QTimer.singleShot", lambda ms, callback: callback() if ms == 0 else None)
    running = [True]
    engine.isRunning = lambda: running[0]
    engine.stop = Mock()

    def wait(ms):
        assert ms <= 4_000  # Under Windows' blocking-shutdown limit.
        running[0] = False
        return True

    engine.wait = wait
    widget.prepare_session_end()
    engine.stop.assert_called_once()
    assert quits == [True]


def test_ready_after_quit_keeps_the_closing_state(window):
    widget, engine = window
    engine.isRunning = lambda: True
    engine.stop = Mock()
    engine.commands.clear()
    widget._request_quit()
    engine.ready.emit()
    assert widget.status_line.text().startswith("Closing the miner")
    assert not widget.connect_button.isEnabled()
    assert ("desktop_policy", True) not in engine.commands
    engine.isRunning = lambda: False


def test_sidebar_buttons_take_focus_from_keyboard_only(window):
    from PySide6.QtCore import Qt

    widget, _ = window
    assert all(nav.focusPolicy() == Qt.FocusPolicy.TabFocus for nav in widget.navigation)
    widget.show()
    widget.activateWindow()
    QApplication.processEvents()
    assert widget.focusWidget() not in widget.navigation


def start_sign_in(widget, app, token=TOKEN):
    """Open in-app sign-in (or use the one that opened by itself) and complete it."""
    for _ in range(3):
        app.processEvents()
    if widget.signin_dialog is None:
        widget.connect_button.click()
    widget.signin_dialog.finish(token)
    app.processEvents()


def signed_out(**connection):
    data = snapshot()
    data["connection"] = {"phase": "signed_out", **connection}
    return data


def test_sign_in_happens_in_app_and_sends_only_the_token(window, app):
    widget, engine = window
    start_sign_in(widget, app)
    assert engine.commands[-1] == ("login", TOKEN)
    assert widget.signin_dialog is None and FakeSignInDialog.opened[-1].token == ""
    assert widget.login_busy and not widget.connect_button.isEnabled()
    assert widget.connect_button.text() == "Checking session…"
    assert not widget.cancel_login.isHidden()
    # No external browser choice or manual "Finish sign-in" step remain.
    assert not hasattr(widget, "login_browser") and not hasattr(widget, "finish_login")
    engine.login_finished.emit(True, "Twitch connected. Checking your eligible campaigns…")
    assert not widget.login_busy and widget.cancel_login.isHidden()


def test_sign_in_opens_by_itself_only_when_needed(window, app):
    widget, engine = window
    for _ in range(3):
        app.processEvents()
    # No session at startup: sign-in opens without the user asking.
    assert len(FakeSignInDialog.opened) == 1 and widget.signin_dialog is not None
    widget.signin_dialog.reject()
    app.processEvents()
    for phase, extra in (("recovering", {}), ("loading", {}), ("attention", {"can_recover": True})):
        engine.snapshot.emit(signed_out(phase=phase, **extra))
        app.processEvents()
    # Restoring or recoverable sessions never prompt, and a dismissed prompt stays dismissed.
    engine.snapshot.emit(signed_out())
    engine.snapshot.emit(signed_out(phase="attention", can_recover=False))
    app.processEvents()
    assert len(FakeSignInDialog.opened) == 1
    assert widget.connect_button.isEnabled() and widget.connect_button.text() == "Sign in to Twitch  →"
    # Once connected and then losing the session again, it asks again.
    connected = snapshot()
    connected.update(logged_in=True, connection={"phase": "ready"})
    engine.snapshot.emit(connected)
    assert widget.connect_button.isHidden()
    engine.snapshot.emit(signed_out(phase="attention", can_recover=False))
    app.processEvents()
    assert len(FakeSignInDialog.opened) == 2


def test_signing_out_does_not_pop_the_sign_in_window_back_up(window, app):
    widget, engine = window
    for _ in range(3):
        app.processEvents()
    widget.signin_dialog.reject()
    connected = snapshot()
    connected.update(logged_in=True, connection={"phase": "ready"})
    engine.snapshot.emit(connected)
    widget._logout()
    assert engine.commands[-1] == ("logout", None)
    engine.snapshot.emit(connected)  # A snapshot from before the logout landed.
    engine.snapshot.emit(signed_out())
    app.processEvents()
    assert len(FakeSignInDialog.opened) == 1  # Only the button signs in again.
    assert widget.connect_button.isEnabled()
    # A later lost session (not a sign-out) asks again.
    engine.snapshot.emit(connected)
    engine.snapshot.emit(signed_out())
    app.processEvents()
    assert len(FakeSignInDialog.opened) == 2


def test_sign_in_window_closes_when_the_saved_session_connects(window, app):
    widget, engine = window
    for _ in range(3):
        app.processEvents()
    dialog = widget.signin_dialog
    connected = snapshot()
    connected.update(logged_in=True, connection={"phase": "ready"})
    engine.snapshot.emit(connected)
    app.processEvents()
    assert widget.signin_dialog is None and not dialog.isVisible()
    assert not widget.signin_declined and not any(c[0] == "login" for c in engine.commands)
    assert "cancelled" not in widget.login_hint.text()


def test_in_app_browser_that_cannot_start_does_not_retry_in_a_loop(window, app, monkeypatch):
    widget, engine = window
    for _ in range(3):
        app.processEvents()
    widget.signin_dialog.reject()
    widget.signin_declined = False
    calls = []

    def broken(parent=None):
        calls.append(parent)
        raise RuntimeError("no GPU")

    monkeypatch.setattr("desktop.webengine.SignInDialog", broken)
    for _ in range(4):
        engine.snapshot.emit(signed_out())
        app.processEvents()
    assert len(calls) == 1 and widget.signin_dialog is None and widget.signin_declined
    assert widget.connect_button.isEnabled() and "could not start" in widget.banner_text.text()


def test_failed_sign_in_waits_for_the_user_to_retry(window, app):
    widget, engine = window
    start_sign_in(widget, app)
    engine.login_finished.emit(False, "Twitch rejected the session verification. (SESSION_CATALOG)")
    assert widget.signin_declined and widget.connect_button.isEnabled()
    assert "SESSION_CATALOG" in widget.banner_text.text()
    engine.snapshot.emit(signed_out(phase="attention", can_recover=False))
    app.processEvents()
    assert len(FakeSignInDialog.opened) == 1  # Not reopened in a loop.
    widget.connect_button.click()
    assert len(FakeSignInDialog.opened) == 2


def test_cancelling_verification_is_not_reentrant(window, app):
    widget, engine = window
    start_sign_in(widget, app)
    widget.cancel_login.click()
    widget.cancel_login.click()
    assert engine.commands.count(("cancel_login", None)) == 1
    assert widget.connect_button.text() == "Cancelling…"


def test_sign_in_needed_while_in_the_tray_brings_the_window_back(window, app):
    widget, engine = window
    for _ in range(3):
        app.processEvents()
    widget.signin_dialog.reject()
    app.processEvents()
    widget.signin_declined = False
    widget.hide()
    widget.system_tray.restore = Mock()
    engine.snapshot.emit(signed_out())
    app.processEvents()
    widget.system_tray.restore.assert_called_once()
    assert widget.signin_dialog is not None


def test_closing_ignores_a_sign_in_that_completes_late(window, app):
    widget, engine = window
    for _ in range(3):
        app.processEvents()
    widget.closing = True
    widget.signin_dialog.finish()
    app.processEvents()
    assert ("login", TOKEN) not in engine.commands


class FakeClient:
    def __init__(self, result=None, connected=False):
        self.accept_token = AsyncMock(side_effect=result)
        self._auth_state = SimpleNamespace(_logged_in=SimpleNamespace(is_set=lambda: connected))
        self.session_controller = SimpleNamespace(session=SimpleNamespace(
            status=lambda: {"state": "ready" if connected else "logged_out"}))


@pytest.mark.asyncio
async def test_engine_sign_in_installs_the_token_through_the_shared_flow(app):
    engine = MinerEngine()
    engine.client = FakeClient()
    outcomes = []
    engine.login_finished.connect(lambda success, message: outcomes.append((success, message)))
    await engine._login(TOKEN)
    engine.client.accept_token.assert_awaited_once()
    assert engine.client.accept_token.await_args.args[0] == TOKEN
    assert outcomes[0][0] is True and engine.connection["phase"] == "loading"
    assert engine.connection_error is None and engine.login_diagnostic is None


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [True, False])
async def test_engine_sign_in_racing_a_restored_session(app, connected):
    from src.auth.session_bundle import SessionError

    engine = MinerEngine()
    engine.client = FakeClient(SessionError("BROWSER_STATE"), connected=connected)
    outcomes = []
    engine.login_finished.connect(lambda success, message: outcomes.append((success, message)))
    await engine._login(TOKEN)
    assert outcomes[0][0] is connected
    if connected:
        assert engine.connection_error is None and "restored" in outcomes[0][1]
    else:
        assert engine.login_diagnostic is engine.connection_error is not None
        assert TOKEN not in outcomes[0][1]


@pytest.mark.asyncio
async def test_engine_sign_in_failure_and_timeout_report_without_the_token(app, monkeypatch):
    from src.auth.session_bundle import SessionError

    engine = MinerEngine()
    engine.client = FakeClient(SessionError("CATALOG", reason="integrity"))
    outcomes = []
    engine.login_finished.connect(lambda success, message: outcomes.append((success, message)))
    await engine._login(TOKEN)
    assert outcomes[-1] == (False, outcomes[-1][1]) and "SESSION_CATALOG" in outcomes[-1][1]
    assert engine.connection_error.code == "CATALOG"

    async def hang(*_args):
        await asyncio.sleep(10)

    monkeypatch.setattr(MinerEngine, "LOGIN_TIMEOUT_SECONDS", 0.01)
    engine.client.accept_token = hang
    await engine._login(TOKEN)
    assert outcomes[-1][0] is False and engine.connection_error.code == "HELPER_LOGIN_TIMEOUT"
    assert all(TOKEN not in message for _ok, message in outcomes)


@pytest.mark.asyncio
async def test_engine_login_command_requires_a_token(app):
    engine = MinerEngine()
    engine.client = FakeClient()
    engine._snapshot = Mock(return_value={})
    outcomes = []
    engine.command_finished.connect(lambda *args: outcomes.append(args))
    await engine._dispatch("login", {"browser": "chrome"})
    assert outcomes[-1][:2] == ("login", False)
    engine.client.accept_token.assert_not_awaited()


def test_engine_renews_in_app_first_with_chrome_as_fallback(app):
    from desktop.webengine import InAppIssuer
    from src.auth.server_renewal import FallbackIssuer

    engine = MinerEngine()
    chrome = object()
    engine.client = SimpleNamespace(session_controller=SimpleNamespace(issuer=chrome))
    engine.install_in_app_issuer()
    assert engine.client.session_controller.issuer is chrome  # No runner: unchanged.
    engine.integrity_runner = object()
    engine.install_in_app_issuer()
    issuer = engine.client.session_controller.issuer
    assert isinstance(issuer, FallbackIssuer)
    assert isinstance(issuer.issuers[0], InAppIssuer) and issuer.issuers[1] is chrome


def test_window_gives_the_engine_its_in_app_integrity_runner(window):
    from desktop.webengine import IntegrityRunner

    widget, engine = window
    assert isinstance(widget.integrity_runner, IntegrityRunner)
    assert engine.integrity_runner is widget.integrity_runner
