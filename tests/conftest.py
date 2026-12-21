"""Test fixtures. Installs the QGIS stubs before any plugin module is imported."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from qgis_stubs import install, reset  # noqa: E402

# Must happen at import time: pytest imports every test module before running anything,
# and those imports pull in qgis_label_client modules that import qgis at module level.
install()


@pytest.fixture(autouse=True)
def _clean_stub_state():
    reset()
    yield
    reset()


@pytest.fixture
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def qgis_app():
    """The QGIS application, for tests that need real widgets. No window system.

    Inside the QGIS Python environment only; a test asking for it is skipped elsewhere.
    Made once for the whole run and ended once: a process holds one application, and one
    that is never ended leaves QGIS's providers and registries to be torn down by the
    interpreter's exit, in no particular order.
    """
    import qgis.core
    from qgis_stubs import StubMeta

    if isinstance(qgis.core.QgsGeometry, StubMeta):
        pytest.skip("needs a real Qt and QGIS")
    from qgis.core import QgsApplication

    running = QgsApplication.instance()
    if running is not None:
        # Somebody else's, QGIS itself included: theirs to end.
        yield running
        return
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    application = QgsApplication([], True)
    application.initQgis()
    yield application
    application.exitQgis()


class FakeMessageItem:
    """A message-bar item: its text, plus the widgets (buttons) added to its layout."""

    def __init__(self, title: str, text: str) -> None:
        self.title, self.text, self.widgets = title, text, []

    def layout(self):
        return self

    def addWidget(self, widget):  # noqa: N802
        self.widgets.append(widget)


class FakeInterface:
    """Records every attach and detach ``QgisInterface`` offers a plugin.

    This is what makes the five-reload test mechanical: after five load/unload cycles the
    recorded toolbar icons, menu entries and dock widgets must all be back to zero.
    """

    def __init__(self) -> None:
        self.toolbar_icons: list[object] = []
        self.plugin_menu: list[tuple[str, object]] = []
        self.docks: list[object] = []
        self.messages: list[tuple[str, str, object]] = []
        self.message_items: list[FakeMessageItem] = []

    # --- attach -----------------------------------------------------------
    def addToolBarIcon(self, action):  # noqa: N802 - Qt naming
        self.toolbar_icons.append(action)
        return len(self.toolbar_icons)

    def addPluginToMenu(self, menu, action):  # noqa: N802
        self.plugin_menu.append((menu, action))

    def addDockWidget(self, area, dock):  # noqa: N802
        self.docks.append(dock)

    # --- detach -----------------------------------------------------------
    def removeToolBarIcon(self, action):  # noqa: N802
        if action in self.toolbar_icons:
            self.toolbar_icons.remove(action)

    def removePluginMenu(self, menu, action):  # noqa: N802
        entry = (menu, action)
        if entry in self.plugin_menu:
            self.plugin_menu.remove(entry)

    def removeDockWidget(self, dock):  # noqa: N802
        if dock in self.docks:
            self.docks.remove(dock)

    # --- accessors --------------------------------------------------------
    def mainWindow(self):  # noqa: N802
        return None

    def messageBar(self):  # noqa: N802
        return self

    def pushMessage(self, title, text, level=None, duration=0, showMore=""):  # noqa: N802, N803
        self.messages.append((title, text, level))

    def createMessage(self, title, text):  # noqa: N802
        return FakeMessageItem(title, text)

    def pushWidget(self, item, level=None, duration=0):  # noqa: N802
        self.messages.append((item.title, item.text, level))
        self.message_items.append(item)

    # ``message_items`` is what the bar still shows: popping or closing an item removes it.
    def items(self):
        return list(self.message_items)

    def popWidget(self, item):  # noqa: N802
        if item not in self.message_items:
            return False
        self.message_items.remove(item)
        return True

    def mapCanvas(self):  # noqa: N802
        return None

    def activeLayer(self):  # noqa: N802
        return None


@pytest.fixture
def fake_iface() -> FakeInterface:
    return FakeInterface()
