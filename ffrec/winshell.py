"""Tray icon, global hotkeys and keep-awake, using only ctypes."""
import ctypes
import os
import queue
import sys
import threading
from ctypes import POINTER, WINFUNCTYPE, Structure, byref, c_int, c_ssize_t, c_uint, c_void_p, \
    c_wchar, c_wchar_p, sizeof
from ctypes import wintypes as w

LRESULT = c_ssize_t
WNDPROC = WINFUNCTYPE(LRESULT, w.HWND, c_uint, w.WPARAM, w.LPARAM)

WM_DESTROY, WM_CLOSE, WM_HOTKEY = 0x02, 0x10, 0x312
WM_TRAY, WM_KEYS = 0x8001, 0x8002
MODIFIERS = 0x1 | 0x2 | 0x4000  # Alt + Ctrl, no repeat
HOTKEYS = {1: ("toggle", "R"), 2: ("pause", "P")}


class WndClass(Structure):
    _fields_ = [("style", c_uint), ("proc", WNDPROC), ("cls_extra", c_int), ("wnd_extra", c_int),
                ("instance", w.HINSTANCE), ("icon", w.HICON), ("cursor", w.HANDLE),
                ("background", w.HBRUSH), ("menu", c_wchar_p), ("name", c_wchar_p)]


class NotifyIcon(Structure):
    _fields_ = [("size", w.DWORD), ("hwnd", w.HWND), ("id", c_uint), ("flags", c_uint),
                ("message", c_uint), ("icon", w.HICON), ("tip", c_wchar * 128),
                ("state", w.DWORD), ("state_mask", w.DWORD), ("info", c_wchar * 256),
                ("version", c_uint), ("info_title", c_wchar * 64), ("info_flags", w.DWORD),
                ("guid", ctypes.c_ubyte * 16), ("balloon", w.HICON)]


user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


def _declare(function, result, *args):
    function.restype, function.argtypes = result, args


_declare(kernel32.GetModuleHandleW, w.HMODULE, c_wchar_p)
_declare(kernel32.SetThreadExecutionState, c_uint, c_uint)
_declare(user32.DefWindowProcW, LRESULT, w.HWND, c_uint, w.WPARAM, w.LPARAM)
_declare(user32.RegisterClassW, w.ATOM, POINTER(WndClass))
_declare(user32.CreateWindowExW, w.HWND, w.DWORD, c_wchar_p, c_wchar_p, w.DWORD, c_int, c_int,
         c_int, c_int, w.HWND, w.HMENU, w.HINSTANCE, c_void_p)
_declare(user32.DestroyWindow, w.BOOL, w.HWND)
_declare(user32.PostMessageW, w.BOOL, w.HWND, c_uint, w.WPARAM, w.LPARAM)
_declare(user32.PostQuitMessage, None, c_int)
_declare(user32.GetMessageW, c_int, POINTER(w.MSG), w.HWND, c_uint, c_uint)
_declare(user32.DispatchMessageW, LRESULT, POINTER(w.MSG))
_declare(user32.RegisterWindowMessageW, c_uint, c_wchar_p)
_declare(user32.RegisterHotKey, w.BOOL, w.HWND, c_int, c_uint, c_uint)
_declare(user32.UnregisterHotKey, w.BOOL, w.HWND, c_int)
_declare(user32.LoadImageW, w.HANDLE, w.HINSTANCE, c_wchar_p, c_uint, c_int, c_int, c_uint)
_declare(user32.CreatePopupMenu, w.HMENU)
_declare(user32.AppendMenuW, w.BOOL, w.HMENU, c_uint, c_void_p, c_wchar_p)
_declare(user32.DestroyMenu, w.BOOL, w.HMENU)
_declare(user32.TrackPopupMenu, c_int, w.HMENU, c_uint, c_int, c_int, c_int, w.HWND, c_void_p)
_declare(user32.SetForegroundWindow, w.BOOL, w.HWND)
_declare(user32.GetCursorPos, w.BOOL, POINTER(w.POINT))
_declare(shell32.Shell_NotifyIconW, w.BOOL, w.DWORD, POINTER(NotifyIcon))


def asset(name):
    base = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))
    return os.path.join(base, "assets", name)


def keep_awake(on):
    """Stop automatic sleep. Windows drops this by itself if the app exits."""
    kernel32.SetThreadExecutionState(0x80000001 if on else 0x80000000)


class Tray(threading.Thread):
    """Owns a hidden window for the tray icon and hotkeys. Puts words in the events queue:
    show, toggle, pause, exit, or 'hotkeys taken: ...'."""

    def __init__(self, title):
        super().__init__(daemon=True)
        self.title = title
        self.events = queue.Queue()
        self.recording, self.paused = False, False
        self.hwnd = None
        self.visible = False
        self.ready = threading.Event()

    # ---- called from the main window's thread --------------------------------
    def set_hotkeys(self, on):
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_KEYS, int(on), 0)

    def update(self, recording, paused, text):
        self.recording, self.paused = recording, paused
        if self.visible:
            self._notify(1, text)

    def close(self):
        if self.hwnd:
            user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
            self.join(2)

    # ---- the hidden window's own thread --------------------------------------
    def run(self):
        self.icons = [user32.LoadImageW(None, asset(name), 1, 16, 16, 0x10)
                      for name in ("app.ico", "recording.ico")]
        self.taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")
        self.proc = WNDPROC(self._message)  # must stay referenced while the window exists
        instance = kernel32.GetModuleHandleW(None)
        cls = WndClass(proc=self.proc, instance=instance, name="FFmpegRecorderTray")
        user32.RegisterClassW(byref(cls))
        self.hwnd = user32.CreateWindowExW(0, cls.name, self.title, 0, 0, 0, 0, 0, None, None,
                                           instance, None)
        if self.hwnd:
            self.visible = bool(self._notify(0, self.title))
        self.ready.set()
        msg = w.MSG()
        while self.hwnd and user32.GetMessageW(byref(msg), None, 0, 0) > 0:
            user32.DispatchMessageW(byref(msg))

    def _notify(self, action, text=""):
        data = NotifyIcon(size=sizeof(NotifyIcon), hwnd=self.hwnd, id=1, flags=7,
                          message=WM_TRAY, icon=self.icons[int(self.recording)], tip=text[:127])
        return shell32.Shell_NotifyIconW(action, byref(data))

    def _message(self, hwnd, message, wparam, lparam):
        if message == WM_TRAY:
            if lparam == 0x202:  # left button released
                self.events.put("show")
            elif lparam == 0x205:
                self._menu()
        elif message == WM_HOTKEY and wparam in HOTKEYS:
            self.events.put(HOTKEYS[wparam][0])
        elif message == WM_KEYS:
            taken = []
            for ident, (_, key) in HOTKEYS.items():
                user32.UnregisterHotKey(hwnd, ident)
                if wparam and not user32.RegisterHotKey(hwnd, ident, MODIFIERS, ord(key)):
                    taken.append("Ctrl+Alt+" + key)
            if taken:
                self.events.put("hotkeys taken: " + ", ".join(taken))
        elif message == self.taskbar_created:
            self.visible = bool(self._notify(0, self.title))  # Explorer restarted
        elif message == WM_CLOSE:
            self.visible = False
            self._notify(2)
            for ident in HOTKEYS:
                user32.UnregisterHotKey(hwnd, ident)
            user32.DestroyWindow(hwnd)
        elif message == WM_DESTROY:
            user32.PostQuitMessage(0)
        else:
            return user32.DefWindowProcW(hwnd, message, wparam, lparam)
        return 0

    def _menu(self):
        items = [("show", "Show window"), ("toggle", "Stop" if self.recording else "Record")]
        if self.recording:
            items.append(("pause", "Resume" if self.paused else "Pause"))
        items.append(("exit", "Exit"))
        menu = user32.CreatePopupMenu()
        for i, (_, text) in enumerate(items, 1):
            user32.AppendMenuW(menu, 0, i, text)
        point = w.POINT()
        user32.GetCursorPos(byref(point))
        user32.SetForegroundWindow(self.hwnd)  # otherwise the menu does not close by itself
        choice = user32.TrackPopupMenu(menu, 0x100 | 0x2, point.x, point.y, 0, self.hwnd, None)
        user32.DestroyMenu(menu)
        if choice:
            self.events.put(items[choice - 1][0])
