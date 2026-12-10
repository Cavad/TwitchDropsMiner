"""Qt process setup that must run before QApplication exists.

Kept free of miner imports: importing miner code fixes its data paths, which the
packaged smoke check and startup set up first.
"""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import QCoreApplication, Qt


def prepare_application() -> None:
    """Qt WebEngine (in-app sign-in) needs shared OpenGL contexts before QApplication."""
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    if sys.platform.startswith("linux") and hasattr(os, "geteuid") and os.geteuid() == 0:
        # Chromium refuses its sandbox as root (tests and containers only).
        os.environ.setdefault("QTWEBENGINE_DISABLE_SANDBOX", "1")
