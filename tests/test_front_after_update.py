"""KeyQuest comes to the front after an update or Setup starts it, and only then.

The behavior itself needs a real desktop: it was reproduced and checked in the
Windows-Test VM with real updates, a real Setup and real keys. This pins when it
is asked for.
"""

import re
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from modules import foreground, update_controller
from modules.update_controller import AppUpdateController

ISS = Path(__file__).resolve().parents[1] / "tools" / "build" / "installer" / "KeyQuest.iss"


def _start(monkeypatch, outcome, argv=(), said=None):
    asked = []
    controller = AppUpdateController.__new__(AppUpdateController)
    controller.app = SimpleNamespace(
        _record_update_event=lambda text: None,
        speech=SimpleNamespace(say=lambda text, **k: said.append(text)),
    )
    monkeypatch.setattr(update_controller.sys, "argv", ["KeyQuest.exe", *argv])
    monkeypatch.setattr(update_controller.update_manager, "check_pending_update_marker",
                        lambda *a: outcome)
    monkeypatch.setattr(update_controller, "ComingForward",
                        lambda hwnd, arrived: asked.append((hwnd, arrived))
                        or SimpleNamespace(step=lambda: True))
    monkeypatch.setattr(update_controller.pygame.display, "get_wm_info", lambda: {"window": 4242})
    controller._verify_pending_update()
    return controller, asked


@pytest.mark.parametrize("outcome, argv, expected", [
    ("success", [], 1), ("failed", [], 1), (None, ["--after-setup"], 1),
    (None, [], 0), (None, ["--dev-server"], 0),
])
def test_front_is_taken_only_after_an_update_or_setup(monkeypatch, outcome, argv, expected):
    _, asked = _start(monkeypatch, outcome, argv, [])
    assert [hwnd for hwnd, _ in asked] == [4242] * expected


def test_a_missing_window_does_not_stop_the_start(monkeypatch):
    def broken():
        raise RuntimeError("no display")
    monkeypatch.setattr(update_controller.update_manager, "check_pending_update_marker",
                        lambda *a: "success")
    monkeypatch.setattr(update_controller.pygame.display, "get_wm_info", broken)
    controller = AppUpdateController.__new__(AppUpdateController)
    controller.app = SimpleNamespace(_record_update_event=lambda text: None)
    controller._verify_pending_update()


def test_the_failure_message_waits_for_the_title_and_the_menu_line(monkeypatch):
    # The window title cut it off, and then so did the startup menu line, which
    # interrupts whatever is being said 1.8 seconds in (VM, 2026-12-22).
    said, clock = [], [100.0]
    monkeypatch.setattr(update_controller.time, "monotonic", lambda: clock[0])
    controller, asked = _start(monkeypatch, "failed", said=said)
    clock[0] += 3.0  # the menu line was at 1.8
    controller._say_held_message()
    assert said == []
    asked[0][1]()  # the window only got to the front now
    clock[0] += 0.9
    controller._say_held_message()
    assert said == []
    clock[0] += 0.2
    controller._say_held_message()
    controller._say_held_message()
    assert len(said) == 1 and "did not apply" in said[0]


def test_a_new_update_is_not_announced_over_the_failure_message(monkeypatch):
    said, clock = [], [100.0]
    monkeypatch.setattr(update_controller.time, "monotonic", lambda: clock[0])
    controller, _ = _start(monkeypatch, "failed", said=said)
    handled = []
    controller._update_lock = threading.Lock()
    controller._update_check_result = {"status": "update_available"}
    controller._update_download_result = controller._fallback_apply_result = None
    controller._pending_update_release = None
    controller._self_update_supported = False
    controller._announce_download_progress_milestone = lambda: None
    controller._handle_update_check_result = lambda result: handled.append(clock[0])
    for _ in range(200):
        controller.poll_update_work()
        clock[0] += 0.1
    assert len(said) == 1
    assert len(handled) == 1 and handled[0] >= 100.0 + 3.0 + update_controller.QUIET_AFTER_FAILURE_S


def test_setup_offers_to_start_keyquest_but_a_silent_update_does_not():
    # The in-app updater runs Setup silently and starts KeyQuest itself; without
    # skipifsilent there would be two.
    run = ISS.read_text(encoding="utf-8").split("[Run]")[1].split("\n[")[0]
    entry = [line for line in run.splitlines() if "--after-setup" in line]
    assert len(entry) == 1
    assert "&" not in entry[0]  # read out as a symbol here, not a shortcut key
    flags = set(re.search(r"Flags: (.*)", entry[0]).group(1).split())
    assert flags == {"nowait", "postinstall", "skipifsilent"}


def _run(monkeypatch, fronts, call_takes=0.0):
    """Step on a pretend clock, 100 times a second. Returns (times asked, arrivals)."""
    clock, asked, arrived = [100.0], [], []
    fronts = iter(fronts)

    def ask(hwnd):
        asked.append(clock[0])
        clock[0] += call_takes
        return next(fronts, foreground.ALREADY)

    monkeypatch.setattr(foreground, "bring_to_front", ask)
    monkeypatch.setattr(foreground.time, "monotonic", lambda: clock[0])
    coming = foreground.ComingForward(4242, lambda: arrived.append(clock[0]))
    for _ in range(400):
        coming.step()
        clock[0] += 0.01
    return asked, arrived


def test_it_keeps_asking_for_a_second_in_case_another_window_is_arriving(monkeypatch):
    # Asked once, a program opening at that same moment stayed in front.
    asked, arrived = _run(monkeypatch, [foreground.REFUSED, foreground.MOVED])
    assert len(asked) >= 4 and asked[-1] - asked[0] <= 1.0
    assert len(arrived) == 1


def test_a_stall_does_not_let_it_take_the_front_back_later(monkeypatch):
    # The person may have left on purpose while it was stuck.
    asked, _ = _run(monkeypatch, [], call_takes=5.0)
    assert len(asked) == 1


def test_an_error_never_reaches_the_program(monkeypatch):
    def broken(hwnd):
        raise OSError("no desktop")
    monkeypatch.setattr(foreground, "bring_to_front", broken)
    assert foreground.ComingForward(4242).step() is False


def test_the_window_thread_asks_not_a_helper_thread(monkeypatch):
    # From a helper thread Windows refused 7 of 8 (Windows-Test, 2026-12-22).
    import threading
    where = []
    monkeypatch.setattr(foreground, "bring_to_front",
                        lambda hwnd: where.append(threading.current_thread()) or foreground.MOVED)
    foreground.ComingForward(4242).step()
    assert where == [threading.current_thread()]
