"""Shared test setup."""

import os

# Qt WebEngine must be initialised before any QApplication exists, and every test
# module shares one process (and one QApplication), so prepare it here, first.
try:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from desktop.webengine import prepare_application
except ImportError:  # PySide6 (or its WebEngine add-on) is not installed for this run.
    pass
else:
    prepare_application()
