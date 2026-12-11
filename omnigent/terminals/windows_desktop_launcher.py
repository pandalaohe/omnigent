"""Run a Windows stdio child on a desktop that is never made interactive."""

from __future__ import annotations

import ctypes
import subprocess
import sys
from ctypes import wintypes
from typing import cast
from uuid import uuid4

from omnigent.inner._proc import windows_no_window_flags
from omnigent.inner.windows_jobobject_sandbox import create_kill_on_close_job
from omnigent.terminals.conpty_process import (
    _EXTENDED_STARTUPINFO_PRESENT,
    _INFINITE,
    _LibraryLoader,
    _ProcessInfo,
    _StartupInfoEx,
    _WindowsApi,
)

_DESKTOP_CREATEWINDOW = 0x0002
_HANDLE_FLAG_INHERIT = 0x0001
_PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
_PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x0002000D
_STARTF_USESTDHANDLES = 0x0100


def _run(argv: list[str]) -> int:
    api = _WindowsApi()
    kernel = api.kernel
    loader = cast(_LibraryLoader, vars(ctypes)["WinDLL"])
    user = loader("user32", use_last_error=True)
    user.CreateDesktopW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    user.CreateDesktopW.restype = wintypes.HANDLE
    desktop = f"omnigent-acp-{uuid4().hex}"
    # CreateDesktop attaches this one-shot launcher's thread to the desktop.
    # Its non-inheritable desktop handle stays open until the launcher exits.
    api.check(
        user.CreateDesktopW(desktop, None, None, 0, _DESKTOP_CREATEWINDOW, None),
        "CreateDesktopW",
    )

    kernel.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
    kernel.SetHandleInformation.restype = wintypes.BOOL
    handles = (wintypes.HANDLE * 3)(
        kernel.GetStdHandle(-10), kernel.GetStdHandle(-11), kernel.GetStdHandle(-12)
    )
    for handle in handles:
        api.check(
            kernel.SetHandleInformation(handle, _HANDLE_FLAG_INHERIT, _HANDLE_FLAG_INHERIT),
            "SetHandleInformation",
        )

    job = create_kill_on_close_job()
    if job is None:
        raise OSError("Could not create the isolated desktop process job")
    with job:
        return _run_child(api, argv, desktop, handles, job.handle)


def _run_child(
    api: _WindowsApi,
    argv: list[str],
    desktop: str,
    handles: ctypes.Array[wintypes.HANDLE],
    job_handle: int,
) -> int:
    kernel = api.kernel
    # Assign the job as part of process creation. The child cannot outlive a
    # launcher terminated before its first instruction.
    jobs = (wintypes.HANDLE * 1)(job_handle)
    size = ctypes.c_size_t()
    kernel.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
    attributes = ctypes.create_string_buffer(size.value)
    api.check(
        kernel.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)),
        "InitializeProcThreadAttributeList",
    )
    process = _ProcessInfo()
    startup = _StartupInfoEx()
    startup.StartupInfo.cb = ctypes.sizeof(startup)
    startup.StartupInfo.lpDesktop = desktop
    startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
    (
        startup.StartupInfo.hStdInput,
        startup.StartupInfo.hStdOutput,
        startup.StartupInfo.hStdError,
    ) = handles
    startup.lpAttributeList = ctypes.addressof(attributes)
    try:
        api.check(
            kernel.UpdateProcThreadAttribute(
                attributes,
                0,
                _PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                handles,
                ctypes.sizeof(handles),
                None,
                None,
            ),
            "UpdateProcThreadAttribute",
        )
        api.check(
            kernel.UpdateProcThreadAttribute(
                attributes,
                0,
                _PROC_THREAD_ATTRIBUTE_JOB_LIST,
                jobs,
                ctypes.sizeof(jobs),
                None,
                None,
            ),
            "UpdateProcThreadAttribute",
        )
        api.check(
            kernel.CreateProcessW(
                None,
                ctypes.create_unicode_buffer(subprocess.list2cmdline(argv)),
                None,
                None,
                True,
                _EXTENDED_STARTUPINFO_PRESENT | windows_no_window_flags(),
                None,
                None,
                ctypes.byref(startup),
                ctypes.byref(process),
            ),
            "CreateProcessW",
        )
    finally:
        kernel.DeleteProcThreadAttributeList(attributes)

    try:
        api.check(
            kernel.WaitForSingleObject(process.hProcess, _INFINITE) == 0, "WaitForSingleObject"
        )
        status = wintypes.DWORD()
        api.check(
            kernel.GetExitCodeProcess(process.hProcess, ctypes.byref(status)), "GetExitCodeProcess"
        )
        return status.value
    finally:
        api.close_handle(process.hThread)
        api.close_handle(process.hProcess)


if __name__ == "__main__":
    # CRT exit status is signed; preserve the underlying DWORD.
    raise SystemExit(ctypes.c_int32(_run(sys.argv[1:])).value)
