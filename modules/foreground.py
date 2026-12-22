"""Bring the window to the front after an update restarts KeyQuest (Windows).

Someone who moves to another program while the update installs used to be left
there: Windows does not let a program started by a hidden script take the
foreground, so the new KeyQuest opened behind and the screen reader said
nothing (Windows-Test, 2026-12-22, the published 1.28.0 to 1.28.2 update).

Sharing input state with the thread that owns the foreground window, for the
length of the call, is what lets SetForegroundWindow through. The method is
ship-shape's (github.com/accessware/ship-shape, MIT), which Paperback uses.

ONLY FOR THE RESTART AFTER AN UPDATE the user was told about. Never call it on
an ordinary start or a background event: that is taking focus from someone.
"""

from __future__ import annotations

import ctypes
import os
import sys


def bring_to_front(hwnd: int | None) -> bool:
    """Put the window in front. Returns whether this program is in front afterwards.

    One of this program's own dialogs being in front counts, and is left alone.
    """
    if sys.platform != "win32" or not hwnd:
        return False
    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.IsHungAppWindow.argtypes = [ctypes.c_void_p]
    front = user32.GetForegroundWindow()
    if _is_ours(user32, front):
        return True
    ours = kernel32.GetCurrentThreadId()
    theirs = user32.GetWindowThreadProcessId(front, None) if front else 0
    # A window that has stopped answering would stall us along with it.
    attached = bool(
        theirs and theirs != ours and not user32.IsHungAppWindow(front)
        and user32.AttachThreadInput(ours, theirs, True)
    )
    try:
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(ours, theirs, False)
    return _is_ours(user32, user32.GetForegroundWindow())


def _is_ours(user32, window) -> bool:
    pid = ctypes.c_ulong()
    if window:
        user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
    return pid.value == os.getpid()
