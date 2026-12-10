"""Native desktop preferences and optional per-user Windows startup registration."""

from __future__ import annotations

import json
import os
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from desktop.model import desktop_home
from desktop.themes import DEFAULT_THEME, THEMES


class StartupRegistration:
    KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
    NAME = "TwitchDropsMinerDesktop"

    @classmethod
    def configure(cls, enabled: bool, executable: Path | None = None) -> None:
        if sys.platform != "win32":
            if enabled:
                raise OSError("Windows startup is unavailable")
            return
        import winreg

        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, cls.KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, cls.NAME, 0, winreg.REG_SZ, cls.command(executable))
            else:
                with suppress(FileNotFoundError):
                    winreg.DeleteValue(key, cls.NAME)

    @staticmethod
    def command(executable: Path | None = None) -> str:
        path = (executable or Path(sys.executable)).resolve()
        if not path.is_file() or '"' in str(path):
            raise OSError("Executable is unavailable")
        command = f'"{path}" --start-in-tray'
        if len(command) > 260:
            raise OSError("Executable path is too long for Windows startup")
        return command

    @classmethod
    def registered(cls) -> str | None:
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, cls.KEY, 0, winreg.KEY_QUERY_VALUE) as key:
                value, _kind = winreg.QueryValueEx(key, cls.NAME)
        except FileNotFoundError:
            return None
        return value if isinstance(value, str) else None

    @classmethod
    def repair(cls, enabled: bool, executable: Path | None = None) -> bool:
        """Point an enabled startup entry at this executable; return True if it changed.

        Users often extract a new version into another folder, which would leave the
        entry pointing at an old or missing EXE and silently stop launch with the PC.
        """
        if not enabled or sys.platform != "win32" or not getattr(sys, "frozen", False):
            return False
        command = cls.command(executable)
        if cls.registered() == command:
            return False
        cls.configure(True, executable)
        return True


class DesktopPreferences:
    DEFAULTS = {"notifications": True, "close_to_tray": False, "start_at_login": False, "automatic_queue": True,
                "theme": DEFAULT_THEME}

    @classmethod
    def _valid(cls, key: str, value: object) -> bool:
        if key == "theme":
            return isinstance(value, str) and value in THEMES
        return type(value) is bool

    def __init__(self, path: Path | None = None):
        self.path = path or desktop_home() / "desktop-preferences.json"
        self.values: dict[str, Any] = dict(self.DEFAULTS)
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.values.update({key: raw[key] for key in self.DEFAULTS if self._valid(key, raw.get(key))})
        except (OSError, ValueError):
            pass

    def save(self, values: dict[str, Any]) -> None:
        if set(values) != set(self.DEFAULTS) or not all(self._valid(key, value) for key, value in values.items()):
            raise ValueError("Invalid desktop preferences")
        previous = self.values
        changed_startup = values["start_at_login"] != previous["start_at_login"]
        if changed_startup and values["start_at_login"] and not getattr(sys, "frozen", False):
            raise OSError("Launch at sign-in is available in the packaged executable")
        if changed_startup:
            StartupRegistration.configure(values["start_at_login"] is True)
        temporary = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps(values, indent=2), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError:
            with suppress(OSError):
                if changed_startup:
                    StartupRegistration.configure(previous["start_at_login"] is True)
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise
        self.values = dict(values)
