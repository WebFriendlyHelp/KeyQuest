"""Bring the window to the front when an update or Setup has just started KeyQuest.

Someone who moves to another program while the update installs used to be left
there: Windows does not let a program started by a hidden script take the
foreground, so the new KeyQuest opened behind and the screen reader said nothing
(Windows-Test, 2026-12-22).

Sharing input state with the thread that owns the foreground window, for the
length of the call, is what lets SetForegroundWindow through. The method is
ship-shape's (github.com/accessware/ship-shape, MIT), which Paperback uses.

CALL IT ON THE WINDOW'S OWN THREAD. From a helper thread Windows refused 7 times
of 8. The price is that a program which stops answering in the middle of the
call holds this one up until it answers; one already stopped is skipped.

ONLY WHEN THE USER HAS JUST ASKED FOR THIS PROGRAM: the restart after an update,
or the Start box at the end of Setup. Never call it on an ordinary start or a
background event: that is taking focus from someone.
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import time

SETUP_FLAG = "--after-setup"
# Once was not enough: a program opening at the same moment stayed in front. It
# stops after a second so that somebody who then leaves on purpose is let go.
KEEP_ASKING_S = 1.0
ASK_EVERY_S = 0.25

REFUSED, MOVED, ALREADY = "refused", "moved", "already in front"


def started_by_setup(argv: list[str]) -> bool:
    """Whether Setup's Start box started this copy. Takes the flag out of argv."""
    if SETUP_FLAG not in argv:
        return False
    argv[:] = [arg for arg in argv if arg != SETUP_FLAG]
    return True


class ComingForward:
    """Keeps the window in front for a second. Call ``step`` often until it is False.

    ``arrived`` is called whenever another program was in front and the window
    has taken its place.
    """

    def __init__(self, hwnd: int | None, arrived=None) -> None:
        self._hwnd = hwnd
        self._arrived = arrived
        self._next = time.monotonic()
        self._ends = self._next + KEEP_ASKING_S

    def step(self) -> bool:
        now = time.monotonic()
        if sys.platform != "win32" or not self._hwnd or now > self._ends:
            return False
        if now < self._next:
            return True
        self._next = now + ASK_EVERY_S
        try:
            if bring_to_front(self._hwnd) == MOVED and self._arrived:
                self._arrived()
        except Exception:
            logging.getLogger(__name__).exception("could not come to the front")
            return False
        return True


def bring_to_front(hwnd: int) -> str:
    """Ask once. Returns REFUSED, MOVED or ALREADY.

    One of this program's own dialogs being in front counts, and is left alone.
    """
    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.IsHungAppWindow.argtypes = [ctypes.c_void_p]
    front = user32.GetForegroundWindow()
    if _is_ours(user32, front):
        return ALREADY
    ours = kernel32.GetCurrentThreadId()
    theirs = user32.GetWindowThreadProcessId(front, None) if front else 0
    attached = bool(
        theirs and theirs != ours and not user32.IsHungAppWindow(front)
        and user32.AttachThreadInput(ours, theirs, True)
    )
    try:
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(ours, theirs, False)
    return MOVED if _is_ours(user32, user32.GetForegroundWindow()) else REFUSED


def _is_ours(user32, window) -> bool:
    pid = ctypes.c_ulong()
    if window:
        user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
    return pid.value == os.getpid()
