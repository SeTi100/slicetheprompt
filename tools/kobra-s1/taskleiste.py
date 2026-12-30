"""Symbol neben der Uhr (Windows), nur mit Bordmitteln. Eigener Thread mit unsichtbarem Fenster, meldet Klicks über eine Warteschlange."""
import ctypes as c
import threading
from ctypes import wintypes as w

WM_TRAY, WM_NEU, WM_ENDE = 0x8001, 0x8002, 0x0010
LRESULT = c.c_ssize_t
PROC = c.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)


class KLASSE(c.Structure):
    _fields_ = [("style", w.UINT), ("proc", PROC), ("a", c.c_int), ("b", c.c_int), ("inst", w.HINSTANCE), ("icon", w.HANDLE),
                ("cursor", w.HANDLE), ("brush", w.HANDLE), ("menu", w.LPCWSTR), ("name", w.LPCWSTR)]


class SYMBOL(c.Structure):
    _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT), ("uCallbackMessage", w.UINT), ("hIcon", w.HANDLE),
                ("szTip", w.WCHAR * 128), ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256), ("uVersion", w.UINT),
                ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD), ("guidItem", c.c_byte * 16), ("hBalloonIcon", w.HANDLE)]


u, s, k = c.WinDLL("user32", use_last_error=True), c.WinDLL("shell32", use_last_error=True), c.WinDLL("kernel32", use_last_error=True)


def _art(f, res, *args):
    f.restype, f.argtypes = res, args


_art(k.GetModuleHandleW, w.HMODULE, w.LPCWSTR)
_art(u.DefWindowProcW, LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_art(u.RegisterClassW, w.ATOM, c.POINTER(KLASSE))
_art(u.CreateWindowExW, w.HWND, w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.c_int, c.c_int, c.c_int, c.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
_art(u.GetMessageW, c.c_int, c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)
_art(u.TranslateMessage, w.BOOL, c.POINTER(w.MSG))
_art(u.DispatchMessageW, LRESULT, c.POINTER(w.MSG))
_art(u.PostMessageW, w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
_art(u.PostQuitMessage, None, c.c_int)
_art(u.DestroyWindow, w.BOOL, w.HWND)
_art(u.LoadImageW, w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, c.c_int, c.c_int, w.UINT)
_art(u.GetSystemMetrics, c.c_int, c.c_int)
_art(u.CreatePopupMenu, w.HMENU)
_art(u.AppendMenuW, w.BOOL, w.HMENU, w.UINT, c.c_size_t, w.LPCWSTR)
_art(u.DestroyMenu, w.BOOL, w.HMENU)
_art(u.TrackPopupMenu, w.BOOL, w.HMENU, w.UINT, c.c_int, c.c_int, c.c_int, w.HWND, w.LPVOID)
_art(u.GetCursorPos, w.BOOL, c.POINTER(w.POINT))
_art(u.SetForegroundWindow, w.BOOL, w.HWND)
_art(u.RegisterWindowMessageW, w.UINT, w.LPCWSTR)
_art(s.Shell_NotifyIconW, w.BOOL, w.DWORD, c.POINTER(SYMBOL))


class Symbol(threading.Thread):
    def __init__(self, bilder, melden, menue):
        """bilder: {Name: ico-Pfad}, melden(text) bei Klick oder Menüwahl, menue() -> [(Kennung, Text, Haken)] oder None für eine Linie"""
        super().__init__(daemon=True)
        self.pfade, self.melden, self.menue = bilder, melden, menue
        self.bild, self.text, self.info = next(iter(bilder)), "Kobra S1", None
        self.sperre, self.bereit, self.ok, self.fehler = threading.Lock(), threading.Event(), False, ""
        self.hwnd = None

    def zeige(self, bild, text, info=None):
        with self.sperre:
            self.bild, self.text, self.info = bild, text, info or self.info
        if self.hwnd:
            u.PostMessageW(self.hwnd, WM_NEU, 0, 0)

    def ende(self):
        if self.hwnd:
            u.PostMessageW(self.hwnd, WM_ENDE, 0, 0)
            self.join(2)

    def _daten(self):
        d = SYMBOL(); d.cbSize = c.sizeof(SYMBOL); d.hWnd = self.hwnd; d.uID = 1; d.uFlags = 1 | 2 | 4; d.uCallbackMessage = WM_TRAY
        with self.sperre:
            d.hIcon = self.icons[self.bild]; d.szTip = self.text[:127]
            if self.info:
                d.uFlags |= 0x10; d.szInfoTitle, d.szInfo, d.dwInfoFlags = self.info[0][:63], self.info[1][:255], 1
                self.info = None
        return d

    def _proc(self, h, m, wp, lp):
        try:
            if m == WM_TRAY:
                if lp & 0xFFFF == 0x0202:
                    self.melden("klick")
                elif lp & 0xFFFF == 0x0205:
                    self._menue()
                return 0
            if m == WM_NEU:
                s.Shell_NotifyIconW(1, c.byref(self._daten())); return 0
            if m == self.neustart:                      # Explorer wurde neu gestartet, Symbol wieder anmelden
                s.Shell_NotifyIconW(0, c.byref(self._daten())); return 0
            if m == WM_ENDE:
                s.Shell_NotifyIconW(2, c.byref(self._daten())); u.DestroyWindow(h); return 0
            if m == 0x0002:
                u.PostQuitMessage(0); return 0
        except Exception as f:
            self.fehler = repr(f)
        return u.DefWindowProcW(h, m, wp, lp)

    def _menue(self):
        eintraege = self.menue(); h = u.CreatePopupMenu()
        for i, e in enumerate(eintraege, 1):
            u.AppendMenuW(h, 0x800 if e is None else (0x8 if e[2] else 0), 0 if e is None else i, None if e is None else e[1])
        p = w.POINT(); u.GetCursorPos(c.byref(p)); u.SetForegroundWindow(self.hwnd)
        n = u.TrackPopupMenu(h, 0x0100 | 0x0002 | 0x0020, p.x, p.y, 0, self.hwnd, None)
        u.PostMessageW(self.hwnd, 0, 0, 0); u.DestroyMenu(h)
        if n:
            self.melden(eintraege[n - 1][0])

    def run(self):
        try:
            inst = k.GetModuleHandleW(None); g = max(16, u.GetSystemMetrics(49))
            self.icons = {n: u.LoadImageW(None, str(p), 1, g, g, 0x10) for n, p in self.pfade.items()}
            self.neustart = u.RegisterWindowMessageW("TaskbarCreated")
            self.halt = PROC(self._proc)                # Verweis behalten, sonst räumt Python die Funktion weg
            kl = KLASSE(); kl.proc = self.halt; kl.inst = inst; kl.name = "KobraS1DruckStarten"
            u.RegisterClassW(c.byref(kl))
            self.hwnd = u.CreateWindowExW(0, kl.name, "Kobra S1", 0, 0, 0, 0, 0, None, None, inst, None)
            self.ok = bool(self.hwnd and s.Shell_NotifyIconW(0, c.byref(self._daten())))
            if not self.ok:
                self.fehler = f"Windows-Fehler {c.get_last_error()}"
        except Exception as f:
            self.fehler = repr(f)
        self.bereit.set()
        m = w.MSG()
        while self.hwnd and u.GetMessageW(c.byref(m), None, 0, 0) > 0:
            u.TranslateMessage(c.byref(m)); u.DispatchMessageW(c.byref(m))
