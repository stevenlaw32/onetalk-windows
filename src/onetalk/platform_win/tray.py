from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pystray
from PIL import Image


class TrayService:
    def __init__(
        self,
        icon_path: str | Path,
        on_show: Callable[[], None],
        on_mini: Callable[[], None],
        on_quit: Callable[[], None],
        on_open_debug: Callable[[], None] | None = None,
    ) -> None:
        self._on_show = on_show
        self._on_mini = on_mini
        self._on_quit = on_quit
        self._on_open_debug = on_open_debug
        items = [
            pystray.MenuItem("显示主窗口", self._show, default=True),
            pystray.MenuItem("显示悬浮球", self._mini),
        ]
        if on_open_debug is not None:
            items.append(pystray.MenuItem("打开调试后台", self._open_debug))
        items.append(pystray.Menu.SEPARATOR)
        items.append(pystray.MenuItem("退出 OneTalk", self._quit))
        self._icon = pystray.Icon(
            "OneTalk",
            Image.open(icon_path).convert("RGBA"),
            "OneTalk",
            menu=pystray.Menu(*items),
        )

    def start(self) -> None:
        self._icon.run_detached()

    def stop(self) -> None:
        self._icon.stop()

    def _show(self, _icon, _item) -> None:
        self._on_show()

    def _mini(self, _icon, _item) -> None:
        self._on_mini()

    def _open_debug(self, _icon, _item) -> None:
        if self._on_open_debug is not None:
            self._on_open_debug()

    def _quit(self, _icon, _item) -> None:
        self._on_quit()
