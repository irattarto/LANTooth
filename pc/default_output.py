"""Which output device Windows uses right now.

PortAudio reads the device list once and keeps it while any stream is open, so it
can't tell that the default changed. This asks Windows itself (Core Audio's
IMMDeviceEnumerator, called through ctypes).
"""

import ctypes
import uuid

_CLSID_MMDeviceEnumerator = uuid.UUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}").bytes_le
_IID_IMMDeviceEnumerator = uuid.UUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}").bytes_le
_CLSCTX_ALL = 23
_RENDER, _MULTIMEDIA = 0, 1      # the same default PortAudio picks

_RELEASE, _GET_DEFAULT_ENDPOINT, _GET_ID = 2, 4, 5   # positions in the COM method tables


def _call(obj: ctypes.c_void_p, method: int, argtypes=(), *args) -> int:
    table = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(table[method])(obj, *args)


def default_output_id() -> str | None:
    """Windows' id of the default output device; None if there is none (or on an error)."""
    ole32 = ctypes.windll.ole32
    initialized = ole32.CoInitializeEx(None, 0) in (0, 1)
    enumerator, device, text = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        if ole32.CoCreateInstance(_CLSID_MMDeviceEnumerator, None, _CLSCTX_ALL,
                                  _IID_IMMDeviceEnumerator, ctypes.byref(enumerator)) != 0:
            return None
        if _call(enumerator, _GET_DEFAULT_ENDPOINT, (ctypes.c_int, ctypes.c_int, ctypes.c_void_p),
                 _RENDER, _MULTIMEDIA, ctypes.addressof(device)) != 0:
            return None
        if _call(device, _GET_ID, (ctypes.c_void_p,), ctypes.addressof(text)) != 0:
            return None
        return ctypes.wstring_at(text.value)
    finally:
        if text:
            ole32.CoTaskMemFree(text)
        for obj in (device, enumerator):
            if obj:
                _call(obj, _RELEASE)
        if initialized:
            ole32.CoUninitialize()
