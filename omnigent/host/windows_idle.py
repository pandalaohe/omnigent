"""Process-local Windows idle clock driven by keyboard and mouse Raw Input."""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from collections.abc import Callable
from ctypes import wintypes

from omnigent.host.presence import AWAY_IDLE_THRESHOLD_S

_logger = logging.getLogger(__name__)
_WM_INPUT = 0x00FF
_RID_HEADER = 0x10000005
_RIM_TYPEMOUSE = 0
_RIM_TYPEKEYBOARD = 1
_RIDEV_INPUTSINK = 0x0100
_HWND_MESSAGE = wintypes.HWND(-3)
_RETRY_DELAY_S = 60.0


class _RawInputDevice(ctypes.Structure):
    _fields_ = [
        ("usage_page", ctypes.c_uint16),
        ("usage", ctypes.c_uint16),
        ("flags", ctypes.c_uint32),
        ("target", wintypes.HWND),
    ]


class _RawInputHeader(ctypes.Structure):
    _fields_ = [
        ("device_type", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("device", wintypes.HANDLE),
        ("wparam", wintypes.WPARAM),
    ]


def _watch_raw_input(mark_ready: Callable[[], None], mark_input: Callable[[], None]) -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)  # type: ignore[missing-attribute]
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        ctypes.c_void_p,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.RegisterRawInputDevices.argtypes = [
        ctypes.POINTER(_RawInputDevice),
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetRawInputData.argtypes = [
        wintypes.HANDLE,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.UINT),
        wintypes.UINT,
    ]
    user32.GetRawInputData.restype = wintypes.UINT
    user32.DefWindowProcW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.DefWindowProcW.restype = wintypes.LPARAM
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = wintypes.LPARAM

    # A stock message-only window has no desktop surface and needs no custom WndProc.
    window = user32.CreateWindowExW(
        0, "STATIC", None, 0, 0, 0, 0, 0, _HWND_MESSAGE, None, None, None
    )
    if not window:
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[missing-attribute]
    try:
        devices = (_RawInputDevice * 2)(
            _RawInputDevice(0x01, 0x02, _RIDEV_INPUTSINK, window),  # Generic Desktop / Mouse
            _RawInputDevice(0x01, 0x06, _RIDEV_INPUTSINK, window),  # Generic Desktop / Keyboard
        )
        if not user32.RegisterRawInputDevices(
            devices, len(devices), ctypes.sizeof(_RawInputDevice)
        ):
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[missing-attribute]

        mark_ready()
        message = wintypes.MSG()
        header = _RawInputHeader()
        header_size = ctypes.sizeof(header)
        size = wintypes.UINT(header_size)
        while (result := user32.GetMessageW(ctypes.byref(message), None, 0, 0)) > 0:
            if message.message != _WM_INPUT:
                user32.DispatchMessageW(ctypes.byref(message))
                continue
            size.value = header_size
            # Only read the header, which contains the device type and no key or mouse data.
            copied = user32.GetRawInputData(
                message.lParam, _RID_HEADER, ctypes.byref(header), ctypes.byref(size), header_size
            )
            if copied == header_size and header.device_type in (_RIM_TYPEMOUSE, _RIM_TYPEKEYBOARD):
                mark_input()
            user32.DefWindowProcW(message.hWnd, message.message, message.wParam, message.lParam)
        if result < 0:
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[missing-attribute]
    finally:
        user32.DestroyWindow(window)


class _WindowsInputIdle:
    def __init__(self) -> None:
        self._start_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._clock: tuple[float, bool] | None = None
        self._retry_at = 0.0

    def _mark_ready(self) -> None:
        self._clock = (time.monotonic(), False)

    def _mark_input(self) -> None:
        self._clock = (time.monotonic(), True)

    def _run(self) -> None:
        try:
            _watch_raw_input(self._mark_ready, self._mark_input)
        except OSError:
            _logger.debug("Windows Raw Input listener failed", exc_info=True)
        finally:
            self._clock = None
            self._retry_at = time.monotonic() + _RETRY_DELAY_S

    def read(self) -> float | None:
        with self._start_lock:
            if (self._thread is None or not self._thread.is_alive()) and (
                time.monotonic() >= self._retry_at
            ):
                self._thread = threading.Thread(
                    target=self._run, name="omnigent-windows-idle", daemon=True
                )
                self._thread.start()
        clock = self._clock
        if clock is None:
            return None
        started_at, input_seen = clock
        idle = time.monotonic() - started_at
        # Without a real report, publish the lower bound only once it proves the
        # desktop has been quiet for at least the away threshold.
        if not input_seen and idle < AWAY_IDLE_THRESHOLD_S:
            return None
        return round(idle, 1)


read_windows_input_idle = _WindowsInputIdle().read
