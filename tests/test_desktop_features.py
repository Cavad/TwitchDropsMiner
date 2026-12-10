"""Native queue budgets, local preferences, and deduplicated notifications."""

import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from desktop.planning import MiningPlanner, NotificationTracker
from desktop.preferences import DesktopPreferences, StartupRegistration
from src.auth.recovery import SessionRecovery
from src.auth.session_bundle import SessionError
from src.services.inventory_service import InventoryService


@pytest.mark.parametrize(("code", "reason", "retry"), [
    ("CATALOG", "integrity", True), ("CATALOG", "catalog_shape", False),
    ("CATALOG", "service", True), ("SDK_TIMEOUT", "timeout", True),
    ("REQUEST", "connection", True), ("REQUEST", "tls", False),
    ("AUTH", "service", False), ("ACCOUNT_MISMATCH", "service", False),
    ("STALE", "timeout", False), ("FILE", "service", False),
])
def test_recovery_only_retries_recoverable_failures(code, reason, retry):
    assert SessionRecovery.retryable(SessionError(code, reason=reason)) is retry


def test_preferences_boolean_projection_and_atomic_save(tmp_path):
    path = tmp_path / "prefs.json"
    path.write_text(json.dumps({"notifications": False, "start_at_login": "yes", "other": True}))
    prefs = DesktopPreferences(path)
    assert not prefs.values["notifications"] and not prefs.values["start_at_login"]
    options = {**prefs.values, "automatic_queue": False}
    prefs.save(options)
    assert DesktopPreferences(path).values == options
    assert not path.with_suffix(".tmp").exists()
    with pytest.raises(ValueError):
        prefs.save({**options, "notifications": 1})


@pytest.mark.parametrize("failure", ["mkdir", "replace"])
def test_preferences_roll_back_startup_on_storage_failure(tmp_path, monkeypatch, failure):
    prefs = DesktopPreferences(tmp_path / "parent" / "prefs.json")
    original = dict(prefs.values)
    configure = Mock()
    monkeypatch.setattr(StartupRegistration, "configure", configure)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    if failure == "mkdir":
        prefs.path.parent.write_text("directory is blocked")
    else:
        monkeypatch.setattr("desktop.preferences.os.replace", Mock(side_effect=OSError("disk")))
    with pytest.raises(OSError):
        prefs.save({**original, "start_at_login": True})
    assert [call.args[0] for call in configure.call_args_list] == [True, False]
    assert prefs.values == original


def test_startup_is_explicit_and_packaged_only(tmp_path, monkeypatch):
    configure = Mock()
    monkeypatch.setattr(StartupRegistration, "configure", configure)
    monkeypatch.delattr(sys, "frozen", raising=False)
    prefs = DesktopPreferences(tmp_path / "prefs.json")
    prefs.save(dict(prefs.values))
    configure.assert_not_called()
    with pytest.raises(OSError, match="packaged"):
        prefs.save({**prefs.values, "start_at_login": True})
    configure.assert_not_called()


def test_startup_registration_uses_own_quoted_hkcu_value(tmp_path, monkeypatch):
    exe = tmp_path / "Miner app.exe"
    exe.touch()
    registry = SimpleNamespace(HKEY_CURRENT_USER=1, KEY_SET_VALUE=2, REG_SZ=3,
                               CreateKeyEx=Mock(), SetValueEx=Mock(), DeleteValue=Mock())
    registry.CreateKeyEx.return_value.__enter__ = Mock(return_value="owned-key")
    registry.CreateKeyEx.return_value.__exit__ = Mock(return_value=False)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(sys, "platform", "win32")
    StartupRegistration.configure(True, exe)
    registry.CreateKeyEx.assert_called_with(1, StartupRegistration.KEY, 0, 2)
    registry.SetValueEx.assert_called_once_with("owned-key", StartupRegistration.NAME, 0, 3, f'"{exe.resolve()}" --start-in-tray')
    StartupRegistration.configure(False)
    registry.DeleteValue.assert_called_once_with("owned-key", StartupRegistration.NAME)


def test_notification_baseline_claim_dedup_and_repeated_attention():
    tracker = NotificationTracker()
    old = {"id": "old", "drop_name": "Old", "game": "Game"}
    new = {"id": "new", "drop_name": "New", "game": "Game"}
    assert tracker.update({"history": [old]}) == []
    assert tracker.update({"history": [new, new, old]}) == [("Reward claimed", "New · Game")]
    assert tracker.update({"history": [new, old]}) == []
    failure = {"connection": {"phase": "attention", "code": "AUTH", "message": "Reconnect"}}
    assert len(tracker.update(failure)) == 1
    assert tracker.update(failure) == []
    tracker.update({"connection": {"phase": "ready"}})
    assert len(tracker.update(failure)) == 1


def planning_client():
    now = datetime(2026, 11, 6, tzinfo=timezone.utc)
    def drop(name, minutes, parents=()):
        return SimpleNamespace(id=name, name=name, remaining_minutes=minutes,
                               total_remaining_minutes=minutes + (20 if parents else 0),
                               precondition_drops=parents, is_claimed=False,
                               starts_at=now, ends_at=now + timedelta(hours=5), can_earn=lambda: not parents)
    first, second, third = drop("first", 20), drop("second", 30, ("first",)), drop("third", 10, ("first",))
    drops = {item.id: item for item in (first, second, third)}
    campaign = SimpleNamespace(id="c", name="Campaign", starts_at=now, ends_at=now + timedelta(hours=5), get_drop=drops.get)
    tree = [{"game_name": "Game", "campaigns": [{"id": "c", "drops": [{"id": "second"}, {"id": "third"}]}]}]
    return SimpleNamespace(gui=SimpleNamespace(get_wanted_game_tree=lambda: tree), inventory=[campaign],
                           desktop_deadline_queue=True, settings=SimpleNamespace(reward_priority=[])), now, drops


def test_forecast_includes_shared_prerequisite_once_and_waits_for_start():
    client, now, drops = planning_client()
    rows = MiningPlanner.build(client, now)
    assert [row["estimated_finish"] for row in rows] == [(now + timedelta(minutes=50)).isoformat(), (now + timedelta(minutes=60)).isoformat()]
    drops["third"].starts_at = now + timedelta(hours=6)
    rows = MiningPlanner.build(client, now)
    assert rows[0]["fits"] and not rows[1]["fits"]
    assert datetime.fromisoformat(rows[1]["estimated_finish"]) == now + timedelta(hours=6, minutes=10)
    assert rows[0]["chain_minutes"] == 50


def test_native_active_campaign_obeys_game_preference_then_deadline():
    now = datetime.now(timezone.utc)
    def campaign(game, deadline, minutes):
        return SimpleNamespace(game=game, ends_at=now + timedelta(hours=deadline), remaining_minutes=minutes, can_earn=lambda _: True)
    soon = campaign("preferred", 1, 40)
    later = campaign("preferred", 2, 5)
    fallback = campaign("fallback", .5, 1)
    excluded = campaign("excluded", .1, 0)
    client = SimpleNamespace(settings=SimpleNamespace(reward_priority=[]), inventory=[excluded, later, fallback, soon],
                             wanted_games=["preferred", "fallback"], desktop_deadline_queue=True,
                             watching_channel=SimpleNamespace(get_with_default=lambda _: object()))
    assert InventoryService(client).get_active_campaign() is soon
    client.wanted_games = ["fallback", "preferred"]
    assert InventoryService(client).get_active_campaign() is fallback


def test_native_queue_switches_to_earlier_deadline_channel_without_overriding_game_preferences():
    from src.services.channel_service import ChannelService
    from src.services.watch_service import WatchService
    from tests.test_priority_fallback import _campaign, _channel, _settings

    now = datetime.now(timezone.utc)
    settings = _settings("Preferred", "Fallback", priority_list_only=True)
    soon = _campaign("soon", "Preferred", settings=settings, acl=(100,), ends_at=now + timedelta(hours=1))
    later = _campaign("later", "Preferred", settings=settings, acl=(200,), ends_at=now + timedelta(hours=5))
    fallback = _campaign("fallback", "Fallback", game_id=2, settings=settings, acl=(300,), ends_at=now + timedelta(minutes=30))
    client = soon._twitch
    client.inventory = [later, soon, fallback]
    client.wanted_games = [soon.game, fallback.game]
    client.desktop_deadline_queue = True
    client._channel_service = ChannelService(client)
    channels = [_channel(client, identifier, {"id": str(game), "name": name})
                for identifier, game, name in ((100, 1, "Preferred"), (200, 1, "Preferred"), (300, 2, "Fallback"))]
    assert sorted(channels, key=client._channel_service.get_mining_priority) == channels
    client.watching_channel.get_with_default.return_value = channels[1]
    assert WatchService(client).should_switch(channels[0])
    client.watching_channel.get_with_default.return_value = channels[0]
    assert not WatchService(client).should_switch(channels[2])
    soon.can_earn = lambda _: False
    assert client._channel_service.get_mining_priority(channels[1]) < client._channel_service.get_mining_priority(channels[0])


def test_game_link_status_follows_account_and_reward_rules():
    from desktop.model import game_link_status, safe_link_url

    def campaign(**fields):
        return {"game_name": "Nikke", "linked": False, "expired": False, "link_url": "https://example.com/link",
                "drops": [{"benefits": [{"type": "DIRECT_ENTITLEMENT"}]}], **fields}

    assert game_link_status([], "Nikke") == (None, "")
    assert game_link_status([campaign()], "NIKKE") == ("not_linked", "https://example.com/link")
    # One linked campaign links the game account.
    assert game_link_status([campaign(), campaign(linked=True)], "Nikke") == ("linked", "")
    # Badge and emote rewards are mined without a linked account.
    badge = campaign(drops=[{"benefits": [{"type": "BADGE"}]}])
    assert game_link_status([badge], "Nikke") == (None, "")
    assert game_link_status([campaign(expired=True)], "Nikke") == (None, "")
    assert game_link_status([campaign(link_url="javascript:alert(1)")], "Nikke") == ("not_linked", "")
    for unsafe in ("http://example.com", "https://user:pass@example.com", "", None, "https://" + "a" * 2050):
        assert safe_link_url(unsafe) == ""


@pytest.mark.asyncio
async def test_engine_mining_list_command_accepts_only_its_fields():
    pytest.importorskip("PySide6")
    from desktop.engine import MinerEngine

    engine = MinerEngine()
    update = Mock()
    engine.client = SimpleNamespace(gui=SimpleNamespace(settings=SimpleNamespace(update_settings=update)))
    engine._snapshot = Mock(return_value={})
    outcomes = []
    engine.command_finished.connect(lambda *args: outcomes.append(args))
    payload = {"games_to_watch": ["Nikke"], "priority_list_only": True, "allow_unlinked_campaigns": False}
    await engine._dispatch("games", payload)
    update.assert_called_once_with(payload)
    await engine._dispatch("games", {"proxy": "http://example.com"})
    await engine._dispatch("games", {})
    assert update.call_count == 1
    assert [success for _name, success, _message in outcomes] == [True, False, False]


class FakeRegistry:
    """Minimal winreg stand-in for the per-user Run key."""

    HKEY_CURRENT_USER, KEY_SET_VALUE, KEY_QUERY_VALUE, REG_SZ = object(), 2, 1, 1

    def __init__(self, value=None):
        self.values = {} if value is None else {"TwitchDropsMinerDesktop": value}
        self.writes = 0

    def _key(self, *_args):
        registry = self

        class Key:
            def __enter__(self):
                return registry

            def __exit__(self, *_exc):
                return False
        return Key()

    CreateKeyEx = OpenKey = _key

    def QueryValueEx(self, registry, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], self.REG_SZ

    def SetValueEx(self, registry, name, _reserved, _kind, value):
        self.values[name] = value
        self.writes += 1

    def DeleteValue(self, registry, name):
        del self.values[name]


@pytest.mark.parametrize(("stored", "changed"), [
    (None, True),  # Entry missing although launch with PC is on: restore it.
    ('"C:\\\\Old folder\\\\Twitch Drops Miner.exe" --start-in-tray', True),  # EXE moved or updated elsewhere.
    ("current", False),  # Already correct: no registry write.
])
def test_launch_with_pc_follows_the_running_executable(monkeypatch, tmp_path, stored, changed):
    executable = tmp_path / "New folder" / "Twitch Drops Miner.exe"
    executable.parent.mkdir()
    executable.write_bytes(b"")
    expected = f'"{executable.resolve()}" --start-in-tray'
    registry = FakeRegistry(expected if stored == "current" else stored)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert StartupRegistration.repair(True, executable) is changed
    assert registry.values["TwitchDropsMinerDesktop"] == expected
    assert registry.writes == int(changed)


def test_launch_with_pc_repair_never_acts_when_off_or_outside_the_exe(monkeypatch, tmp_path):
    registry = FakeRegistry('"C:\\\\Old\\\\Twitch Drops Miner.exe" --start-in-tray')
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert not StartupRegistration.repair(False, tmp_path / "x.exe")  # Option off: never re-add.
    monkeypatch.setattr(sys, "frozen", False)
    assert not StartupRegistration.repair(True, tmp_path / "x.exe")  # Running from source.
    assert registry.writes == 0
