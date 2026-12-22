"""KeyQuest comes to the front after an update restarts it, and only then.

The behavior itself needs a real desktop: it was reproduced and checked in the
Windows-Test VM with a real update and real keys. This pins when it is asked for.
"""

from types import SimpleNamespace

import pytest

from modules import update_controller
from modules.update_controller import AppUpdateController


@pytest.mark.parametrize("outcome, expected", [("success", 1), ("failed", 1), (None, 0)])
def test_front_is_taken_only_after_an_update_restart(monkeypatch, outcome, expected):
    calls = []
    controller = AppUpdateController.__new__(AppUpdateController)
    controller.app = SimpleNamespace(
        _record_update_event=lambda text: None,
        speech=SimpleNamespace(say=lambda *a, **k: None),
    )
    monkeypatch.setattr(update_controller.update_manager, "check_pending_update_marker",
                        lambda *a: outcome)
    monkeypatch.setattr(update_controller, "bring_to_front",
                        lambda hwnd: calls.append(hwnd) or True, raising=False)
    monkeypatch.setattr(update_controller.pygame.display, "get_wm_info",
                        lambda: {"window": 4242})
    controller._verify_pending_update()
    assert calls == [4242] * expected


def test_the_failure_message_is_held_until_the_window_has_been_read(monkeypatch):
    # Said as the window arrives, the screen reader's title would cut it off.
    said, clock = [], [100.0]
    controller = AppUpdateController.__new__(AppUpdateController)
    controller.app = SimpleNamespace(
        _record_update_event=lambda text: None,
        speech=SimpleNamespace(say=lambda text, **k: said.append(text)),
    )
    monkeypatch.setattr(update_controller.update_manager, "check_pending_update_marker",
                        lambda *a: "failed")
    monkeypatch.setattr(update_controller, "bring_to_front", lambda hwnd: True)
    monkeypatch.setattr(update_controller.pygame.display, "get_wm_info", lambda: {"window": 1})
    monkeypatch.setattr(update_controller.time, "monotonic", lambda: clock[0])
    controller._verify_pending_update()
    controller._say_held_message()
    assert said == []
    clock[0] += 5
    controller._say_held_message()
    controller._say_held_message()
    assert len(said) == 1 and "did not apply" in said[0]


def test_it_asks_again_for_a_second_in_case_another_window_is_arriving(monkeypatch):
    # Asked once, a program opening at that same moment stayed in front.
    asked, clock = [], [100.0]
    controller = AppUpdateController.__new__(AppUpdateController)
    controller.app = SimpleNamespace(
        _record_update_event=lambda text: None,
        speech=SimpleNamespace(say=lambda *a, **k: None),
    )
    monkeypatch.setattr(update_controller.update_manager, "check_pending_update_marker",
                        lambda *a: "success")
    monkeypatch.setattr(update_controller, "bring_to_front", lambda hwnd: asked.append(clock[0]) or True)
    monkeypatch.setattr(update_controller.pygame.display, "get_wm_info", lambda: {"window": 1})
    monkeypatch.setattr(update_controller.time, "monotonic", lambda: clock[0])
    controller._verify_pending_update()
    for _ in range(400):  # four seconds of the main loop
        clock[0] += 0.01
        controller._stay_in_front()
    assert len(asked) == 5
    assert asked[-1] - asked[0] < 1.1
