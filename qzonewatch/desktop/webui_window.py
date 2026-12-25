"""PyWebView (Edge WebView2) desktop shell with native Windows 11 Obsidian dark chrome."""
from __future__ import annotations

import ctypes
import json
from pathlib import Path
import sys

import webview

from qzonewatch.desktop.webui_backend import DATA, WebUIBackend
from qzonewatch.desktop.webui_server import LocalAssetServer, UI_DIR


WINDOW_TITLE = "QZoneWatch · 暗夜哨兵"
APP_USER_MODEL_ID = "QZoneWatch.ObsidianSentinel"
_ICON_HANDLES: list[int] = []


def _app_icon_path() -> Path | None:
    candidate = UI_DIR / "icon.ico"
    return candidate if candidate.is_file() else None


def _set_win32_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def _apply_win32_icon(hwnd: int) -> None:
    icon_path = _app_icon_path()
    if icon_path is None:
        return
    try:
        user32 = ctypes.windll.user32
        image_icon = 1
        lr_loadfromfile = 0x0010
        wm_seticon = 0x0080
        icon_small = 0
        icon_big = 1
        sm_cxsmicon = 49
        sm_cysmicon = 50
        sm_cxicon = 11
        sm_cyicon = 12

        small_w = user32.GetSystemMetrics(sm_cxsmicon) or 16
        small_h = user32.GetSystemMetrics(sm_cysmicon) or 16
        big_w = user32.GetSystemMetrics(sm_cxicon) or 32
        big_h = user32.GetSystemMetrics(sm_cyicon) or 32

        hicon_small = user32.LoadImageW(None, str(icon_path), image_icon, small_w, small_h, lr_loadfromfile)
        hicon_big = user32.LoadImageW(None, str(icon_path), image_icon, big_w, big_h, lr_loadfromfile)
        if hicon_small:
            user32.SendMessageW(hwnd, wm_seticon, icon_small, hicon_small)
            _ICON_HANDLES.append(hicon_small)
        if hicon_big:
            user32.SendMessageW(hwnd, wm_seticon, icon_big, hicon_big)
            _ICON_HANDLES.append(hicon_big)
    except Exception:
        pass


def _resolve_hwnd(window) -> int | None:
    if sys.platform != "win32":
        return None
    try:
        native = getattr(window, "native", None)
        if native is not None:
            handle = getattr(native, "Handle", None)
            if handle is not None:
                hwnd = int(handle.ToInt64()) if hasattr(handle, "ToInt64") else int(handle)
                if hwnd:
                    return hwnd
        hwnd = ctypes.windll.user32.FindWindowW(None, WINDOW_TITLE)
        return int(hwnd) if hwnd else None
    except Exception:
        return None


def _bring_to_foreground(window) -> bool:
    """Reliably raise and activate the window to the Windows 10/11 foreground on launch."""
    if sys.platform != "win32":
        return False
    hwnd = _resolve_hwnd(window)
    if not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        sw_show = 5
        sw_restore = 9
        hwnd_topmost = ctypes.c_void_p(-1)
        hwnd_notopmost = ctypes.c_void_p(-2)
        swp_flags = 0x0001 | 0x0002 | 0x0040  # NOSIZE | NOMOVE | SHOWWINDOW

        user32.ShowWindow(hwnd, sw_restore if user32.IsIconic(hwnd) else sw_show)

        # Allow this process to take foreground cleanly on launch
        user32.AllowSetForegroundWindow(0xFFFFFFFF)

        fg_hwnd = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        win_tid = user32.GetWindowThreadProcessId(hwnd, None)
        cur_tid = kernel32.GetCurrentThreadId()

        attached_fg = False
        attached_win = False
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if win_tid and win_tid != cur_tid and win_tid != fg_tid:
            attached_win = bool(user32.AttachThreadInput(cur_tid, win_tid, True))
        try:
            # Momentary TOPMOST -> NOTOPMOST lifts above Explorer/browser without staying pinned
            user32.SetWindowPos(hwnd, hwnd_topmost, 0, 0, 0, 0, swp_flags)
            user32.SetWindowPos(hwnd, hwnd_notopmost, 0, 0, 0, 0, swp_flags)
            user32.BringWindowToTop(hwnd)
            if not user32.SetForegroundWindow(hwnd):
                # Fallback: harmless Alt key press lifts Win32 foreground lock
                vk_menu = 0x12
                keyeventf_keyup = 0x0002
                user32.keybd_event(vk_menu, 0, 0, 0)
                user32.keybd_event(vk_menu, 0, keyeventf_keyup, 0)
                user32.SetForegroundWindow(hwnd)
            user32.SetActiveWindow(hwnd)
        finally:
            if attached_win:
                user32.AttachThreadInput(cur_tid, win_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)

        native = getattr(window, "native", None)
        if native is not None:
            try:
                native.Activate()
            except Exception:
                pass
        return bool(user32.GetForegroundWindow() == hwnd)
    except Exception:
        return False


def _apply_win11_obsidian_chrome(window) -> None:
    """Style the native Windows 10/11 titlebar, border, and icon to match Obsidian Telemetry."""
    if sys.platform != "win32":
        return
    try:
        hwnd = _resolve_hwnd(window)
        if not hwnd:
            return

        _apply_win32_icon(hwnd)

        dwmapi = ctypes.windll.dwmapi
        # DWMWA_USE_IMMERSIVE_DARK_MODE (20 on Win11 / newer Win10, 19 on older Win10)
        dark = ctypes.c_int(1)
        for attr in (20, 19):
            dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark))

        # COLORREF is 0x00BBGGRR:
        # Caption #0B0E14 -> 0x00140E0B
        caption = ctypes.c_int(0x00140E0B)
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption), ctypes.sizeof(caption))

        # Text #EEF2F9 -> 0x00F9F2EE
        text_color = ctypes.c_int(0x00F9F2EE)
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text_color), ctypes.sizeof(text_color))

        # Border #232C40 -> 0x00402C23
        border_color = ctypes.c_int(0x00402C23)
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border_color), ctypes.sizeof(border_color))

        # Rounded corners on Windows 11 (DWMWCP_ROUND = 2)
        corner_pref = ctypes.c_int(2)
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner_pref), ctypes.sizeof(corner_pref))
    except Exception:
        pass


def run(*, data: Path = DATA, debug: bool = False) -> None:
    _set_win32_app_id()
    server = LocalAssetServer(data_dir=data)
    base_url = server.start()
    backend = WebUIBackend(data=data, media_token=server.token, auto_avatars=True)

    window_ref: dict[str, object] = {"win": None}

    def emit(event_type: str, payload) -> None:
        win = window_ref.get("win")
        if win is None or backend.closed:
            return
        js = f"window.__qzwEvent && window.__qzwEvent({json.dumps(event_type, ensure_ascii=False)}, {json.dumps(payload, ensure_ascii=False)});"
        try:
            win.evaluate_js(js)
        except Exception:
            pass

    def save_dialog(title: str, directory: str, filename: str) -> str | None:
        win = window_ref.get("win")
        if win is None:
            return None
        dialog_type = getattr(webview, "FileDialog", None)
        mode = dialog_type.SAVE if dialog_type is not None else webview.SAVE_DIALOG
        result = win.create_file_dialog(
            mode,
            directory=directory,
            save_filename=filename,
            file_types=("CSV 文件 (*.csv)",),
        )
        if not result:
            return None
        if isinstance(result, (list, tuple)):
            return str(result[0]) if result else None
        return str(result)

    backend.set_emitter(emit)
    backend.set_save_dialog(save_dialog)

    win = webview.create_window(
        WINDOW_TITLE,
        url=base_url + "/",
        js_api=backend,
        width=1360,
        height=860,
        min_size=(1024, 680),
        background_color="#07090D",
        text_select=True,
        resizable=True,
        focus=True,
    )
    window_ref["win"] = win

    def on_shown():
        _apply_win11_obsidian_chrome(win)
        _bring_to_foreground(win)

    def on_loaded():
        _apply_win11_obsidian_chrome(win)
        _bring_to_foreground(win)
        try:
            win.evaluate_js("window.__qzwWindowVisible && window.__qzwWindowVisible();")
        except Exception:
            pass
        backend.restore_last_if_idle()

    def on_closed():
        backend.shutdown()
        server.stop()

    win.events.shown += on_shown
    win.events.loaded += on_loaded
    win.events.closed += on_closed

    icon_path = _app_icon_path()
    try:
        webview.start(
            gui="edgechromium",
            debug=debug,
            private_mode=True,
            icon=str(icon_path) if icon_path is not None else None,
        )
    finally:
        backend.shutdown()
        server.stop()
