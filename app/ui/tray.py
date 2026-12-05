# -*- coding: utf-8 -*-
"""
Programmatic application icon generator and Windows system tray controller.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Callable, Optional

from PIL import Image, ImageDraw

from app.config import APP_DIR, BUNDLE_DIR
from app.logger import logger


def create_app_icon_image(size: int = 128) -> Image.Image:
    """Create a crisp cobalt-blue & gold rewards trophy/medal icon."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = max(2, size // 16)
    r = size // 4
    # Rounded cobalt-blue badge
    draw.rounded_rectangle(
        [pad, pad, size - pad, size - pad],
        radius=r,
        fill=(0, 103, 192, 255),
    )
    # Inner subtle highlight ring
    inner_pad = max(4, size // 8)
    draw.ellipse(
        [inner_pad, inner_pad, size - inner_pad, size - inner_pad],
        fill=(15, 133, 229, 255),
        outline=(255, 255, 255, 90),
        width=max(1, size // 32),
    )
    # Gold medal circle
    cx, cy = size // 2, size // 2
    medal_r = int(size * 0.25)
    draw.ellipse(
        [cx - medal_r, cy - medal_r, cx + medal_r, cy + medal_r],
        fill=(255, 196, 36, 255),
        outline=(255, 240, 160, 255),
        width=max(1, size // 32),
    )
    # Inner star/diamond accent
    sr = int(medal_r * 0.55)
    pts = [
        (cx, cy - sr),
        (cx + int(sr * 0.35), cy - int(sr * 0.35)),
        (cx + sr, cy),
        (cx + int(sr * 0.35), cy + int(sr * 0.35)),
        (cx, cy + sr),
        (cx - int(sr * 0.35), cy + int(sr * 0.35)),
        (cx - sr, cy),
        (cx - int(sr * 0.35), cy - int(sr * 0.35)),
    ]
    draw.polygon(pts, fill=(255, 255, 255, 240))
    return img


def ensure_icon_files() -> Path:
    """Ensure app/ui/assets/icon.ico exists for window/tray/PyInstaller."""
    bundled = BUNDLE_DIR / "app" / "ui" / "assets" / "icon.ico"
    if bundled.exists():
        return bundled
    target = APP_DIR / "app" / "ui" / "assets" / "icon.ico"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        base = create_app_icon_image(256)
        base.save(target, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    return target


class TrayManager:
    def __init__(
        self,
        on_show: Callable[[], None],
        on_run_all: Callable[[], None],
        on_quit: Callable[[], None],
    ):
        self._on_show = on_show
        self._on_run_all = on_run_all
        self._on_quit = on_quit
        self._lock = threading.Lock()
        self._stopped = threading.Event()
        self._icon = None
        self._thread: Optional[threading.Thread] = None

    def _safe_invoke(self, fn: Callable[[], None], label: str, offload: bool = False) -> None:
        def _runner():
            try:
                fn()
            except Exception as e:
                logger.warn(f"系统托盘回调异常 ({label}): {e}", "ui")

        if offload:
            threading.Thread(target=_runner, name=f"TrayAction-{label}", daemon=True).start()
        else:
            _runner()

    def _run_icon(self, icon) -> None:
        if self._stopped.is_set():
            return
        try:
            def _setup(ic):
                if self._stopped.is_set():
                    try:
                        ic.stop()
                    except Exception:
                        pass
                    return
                ic.visible = True

            icon.run(setup=_setup)
        except Exception as e:
            logger.warn(f"系统托盘消息循环异常退出: {e}", "ui")

    def start(self):
        with self._lock:
            if self._icon is not None:
                return
            self._stopped.clear()
            try:
                import pystray
                from pystray import MenuItem as Item

                img = create_app_icon_image(64)
                menu = pystray.Menu(
                    Item("打开主界面", lambda icon, item: self._safe_invoke(self._on_show, "show"), default=True),
                    Item(
                        "立即执行全套打卡",
                        lambda icon, item: self._safe_invoke(self._on_run_all, "run_all", offload=True),
                    ),
                    pystray.Menu.SEPARATOR,
                    Item("退出程序", lambda icon, item: self._quit_clicked()),
                )
                icon = pystray.Icon("MicrosoftRewardsDesktop", img, "Microsoft Rewards 桌面助手", menu)
                thread = threading.Thread(target=self._run_icon, args=(icon,), name="TrayIcon", daemon=True)
                self._icon = icon
                self._thread = thread
                thread.start()
            except Exception as e:
                logger.warn(f"系统托盘初始化失败: {e}", "ui")

    def _quit_clicked(self):
        self.stop()
        self._safe_invoke(self._on_quit, "quit", offload=True)

    def stop(self):
        with self._lock:
            self._stopped.set()
            icon = self._icon
            thread = self._thread
            self._icon = None
            self._thread = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            try:
                thread.join(timeout=2.0)
            except Exception:
                pass
