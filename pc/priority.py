"""Windows scheduling for the real-time parts of the app. Every call is best effort:
without it audio still works, it is only more exposed to other load.

Windows 11 may run a process whose windows are all hidden (LANTooth in the tray) at
reduced speed and ignore its timer resolution; opt_out_of_throttling() declines
both. audio_thread() registers the calling thread with the multimedia scheduler
(MMCSS "Pro Audio"), like other audio software does for its streaming threads.
"""

import contextlib
import ctypes
import ctypes.wintypes as _wt
import logging

_log = logging.getLogger(__name__)

_PROCESS_POWER_THROTTLING = 4       # PROCESS_INFORMATION_CLASS
_EXECUTION_SPEED = 0x1
_IGNORE_TIMER_RESOLUTION = 0x4      # Windows 11 only


class _THROTTLING_STATE(ctypes.Structure):
    _fields_ = [("Version", _wt.ULONG), ("ControlMask", _wt.ULONG), ("StateMask", _wt.ULONG)]


def opt_out_of_throttling() -> bool:
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = _wt.HANDLE
        k32.SetProcessInformation.argtypes = [_wt.HANDLE, ctypes.c_int, ctypes.c_void_p, _wt.DWORD]
        k32.SetProcessInformation.restype = _wt.BOOL
        # Controlled bits with StateMask 0 = "never throttle this". Windows 10 rejects
        # the timer bit, so fall back to the execution speed alone.
        for mask in (_EXECUTION_SPEED | _IGNORE_TIMER_RESOLUTION, _EXECUTION_SPEED):
            state = _THROTTLING_STATE(1, mask, 0)
            if k32.SetProcessInformation(k32.GetCurrentProcess(), _PROCESS_POWER_THROTTLING,
                                         ctypes.byref(state), ctypes.sizeof(state)):
                return True
    except (OSError, AttributeError) as e:
        _log.info("power throttling opt-out unavailable: %s", e)
    return False


@contextlib.contextmanager
def audio_thread():
    """Run the body of a `with` at audio priority on the calling thread."""
    avrt = handle = None
    try:
        avrt = ctypes.WinDLL("avrt", use_last_error=True)
        avrt.AvSetMmThreadCharacteristicsW.argtypes = [_wt.LPCWSTR, ctypes.POINTER(_wt.DWORD)]
        avrt.AvSetMmThreadCharacteristicsW.restype = _wt.HANDLE
        avrt.AvRevertMmThreadCharacteristics.argtypes = [_wt.HANDLE]
        handle = avrt.AvSetMmThreadCharacteristicsW("Pro Audio", ctypes.byref(_wt.DWORD(0)))
    except (OSError, AttributeError) as e:
        _log.info("audio thread priority unavailable: %s", e)
    try:
        yield bool(handle)
    finally:
        if handle:
            avrt.AvRevertMmThreadCharacteristics(handle)
