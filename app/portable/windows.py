"""Session-local activation and non-invasive desktop availability checks."""

import ctypes as ct
from ctypes import wintypes as w

kernel = ct.WinDLL("kernel32", use_last_error=True)
user = ct.WinDLL("user32", use_last_error=True)
wts = ct.WinDLL("wtsapi32", use_last_error=True)
kernel.CreateEventW.argtypes = [w.LPVOID, w.BOOL, w.BOOL, w.LPCWSTR]
kernel.CreateEventW.restype = w.HANDLE
kernel.CloseHandle.argtypes = [w.HANDLE]
kernel.SetEvent.argtypes = [w.HANDLE]
kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
user.OpenInputDesktop.argtypes = [w.DWORD, w.BOOL, w.DWORD]
user.OpenInputDesktop.restype = w.HANDLE
user.CloseDesktop.argtypes = [w.HANDLE]
user.GetUserObjectInformationW.argtypes = [
    w.HANDLE,
    ct.c_int,
    w.LPVOID,
    w.DWORD,
    w.LPDWORD,
]
wts.WTSQuerySessionInformationW.argtypes = [
    w.HANDLE,
    w.DWORD,
    ct.c_int,
    ct.POINTER(w.LPVOID),
    w.LPDWORD,
]
wts.WTSFreeMemory.argtypes = [w.LPVOID]


def session_id():
    sid = w.DWORD()
    if not kernel.ProcessIdToSessionId(kernel.GetCurrentProcessId(), ct.byref(sid)):
        return 0
    return sid.value


def desktop_available():
    """Require WTSActive and the normal input desktop. Never switch desktops."""
    sid = session_id()
    data, size = w.LPVOID(), w.DWORD()
    if not sid or not wts.WTSQuerySessionInformationW(
        None, sid, 8, ct.byref(data), ct.byref(size)
    ):
        return False
    try:
        if size.value < 4 or ct.cast(data, ct.POINTER(w.DWORD))[0] != 0:
            return False
    finally:
        wts.WTSFreeMemory(data)
    handle = user.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS
    if not handle:
        return False
    try:
        name = ct.create_unicode_buffer(256)
        return bool(
            user.GetUserObjectInformationW(
                handle, 2, name, ct.sizeof(name), ct.byref(size)
            )
            and name.value.lower() == "default"
        )
    finally:
        user.CloseDesktop(handle)


class Activation:
    """The atomic named auto-reset event doubles as a single-instance guard."""

    def __init__(self, name=r"Local\DotBridge.Portable.6.Activate"):
        self.handle = kernel.CreateEventW(None, False, False, name)
        error = ct.get_last_error()
        if not self.handle:
            raise ct.WinError(error)
        self.primary = error != 183  # ERROR_ALREADY_EXISTS
        if not self.primary:
            kernel.SetEvent(self.handle)

    def requested(self):
        return kernel.WaitForSingleObject(self.handle, 0) == 0

    def close(self):
        if self.handle:
            kernel.CloseHandle(self.handle)
            self.handle = None
