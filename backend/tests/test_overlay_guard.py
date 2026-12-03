from __future__ import annotations

import sys
import threading
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services import overlay_guard, trigger_bus  # noqa: E402


@pytest.fixture(autouse=True)
def _reset():
    overlay_guard.reset_for_tests()
    yield
    overlay_guard.reset_for_tests()


def _snap(hwnd, *, topmost=False, fullscreen=False, minimized=False):
    return {
        "hwnd": hwnd,
        "topmost": topmost,
        "fullscreen": fullscreen,
        "minimized": minimized,
    }


def _seq(*snapshots):
    """按顺序返回快照的查询函数；调用超过列表长度后重复最后一个。"""
    items = list(snapshots)

    def query():
        return items.pop(0) if len(items) > 1 else items[0]

    return query


def test_should_raise_only_for_topmost_or_fullscreen():
    assert overlay_guard.should_raise(_snap(1, topmost=True)) is True
    assert overlay_guard.should_raise(_snap(1, fullscreen=True)) is True
    assert overlay_guard.should_raise(_snap(1)) is False
    # 最小化的窗口压不住任何东西，不要为此制造一次 Z 序重排
    assert overlay_guard.should_raise(_snap(1, topmost=True, minimized=True)) is False
    assert overlay_guard.should_raise(None) is False
    assert overlay_guard.should_raise({}) is False


def test_emits_the_raise_action_on_foreground_switch(capsys):
    query = _seq(_snap(11), _snap(22, fullscreen=True))
    assert overlay_guard.poll_once(query, now=0.0) is False  # 普通窗口
    assert overlay_guard.poll_once(query, now=1.0) is True

    out = capsys.readouterr().out
    assert out == trigger_bus.format_line(overlay_guard.RAISE_ACTION)


def test_same_foreground_window_is_evaluated_once(capsys):
    query = _seq(_snap(22, topmost=True))
    assert overlay_guard.poll_once(query, now=0.0) is True
    assert overlay_guard.poll_once(query, now=5.0) is False
    # 只发了一次触发：同一个窗口反复自行置顶不追着抢
    assert capsys.readouterr().out.count(trigger_bus.SENTINEL) == 1


def test_rapid_switching_is_throttled(capsys):
    query = _seq(_snap(1, topmost=True), _snap(2, topmost=True))
    assert overlay_guard.poll_once(query, now=0.0) is True
    assert overlay_guard.poll_once(query, now=0.3) is False
    assert capsys.readouterr().out.count(trigger_bus.SENTINEL) == 1


def test_throttled_switch_is_resent_after_window_expires(capsys):
    """P1 回归：节流丢弃时不能提交签名，窗口过后必须把这次切换补发出去。

    真实链路是 500ms 轮询：A 触发后 0.3s 内切到全屏/置顶的 B，此时被 0.8s
    节流窗口挡掉。如果连同 B 的签名一起提交，下一轮会认为「签名没变」而永远
    不再补发——浮窗就再也顶不上来了。
    """
    query = _seq(_snap(1, topmost=True), _snap(2, fullscreen=True))
    assert overlay_guard.poll_once(query, now=0.0) is True   # A 窗口触发
    assert overlay_guard.poll_once(query, now=0.3) is False  # B 被窗口挡下
    # 窗口过后同一个 B 仍是「未提交的新签名」，必须补发一次
    assert overlay_guard.poll_once(query, now=1.0) is True

    out = capsys.readouterr().out
    assert out.count(trigger_bus.SENTINEL) == 2
    assert out == trigger_bus.format_line(overlay_guard.RAISE_ACTION) * 2


def test_query_failure_is_silent(capsys):
    assert overlay_guard.poll_once(lambda: None, now=0.0) is False
    assert capsys.readouterr().out == ""


def test_start_reports_unavailable_when_win32_api_missing(monkeypatch):
    monkeypatch.setattr(overlay_guard, "_load_api", lambda: None)
    status = overlay_guard.start()
    assert status["running"] is False
    assert status["available"] is False
    assert status["reason"]


def test_start_is_idempotent_and_stoppable(monkeypatch):
    fake_api = {"user32": object(), "RECT": object, "MONITORINFO": object}
    monkeypatch.setattr(overlay_guard, "_load_api", lambda: fake_api)

    started = threading.Event()

    def fake_run(stop_event):
        started.set()
        stop_event.wait(2)

    monkeypatch.setattr(overlay_guard, "_run", fake_run)

    status = overlay_guard.start()
    assert started.wait(1)
    assert status["available"] is True
    assert status["running"] is True

    first = overlay_guard._thread
    overlay_guard.start()
    assert overlay_guard._thread is first, "已在运行时 start 必须是幂等的"

    overlay_guard.stop()
    assert overlay_guard._thread is None
    assert overlay_guard._stop_event is None


def test_rect_covers_monitor_tolerates_a_few_pixels():
    area = (0, 0, 1920, 1080)
    assert overlay_guard.rect_covers_monitor((0, 0, 1920, 1080), area) is True
    # 有的客户端故意内缩/超出 1~2px 规避等值比较
    assert overlay_guard.rect_covers_monitor((-2, -1, 1922, 1082), area) is True
    assert overlay_guard.rect_covers_monitor((0, 0, 1918, 1078), area) is True
    # 最大化窗口只覆盖工作区（任务栏之上），不应该被当成全屏
    assert overlay_guard.rect_covers_monitor((0, 0, 1920, 1040), area) is False
    assert overlay_guard.rect_covers_monitor((100, 100, 800, 600), area) is False
    # 双屏：窗口只铺满副屏时，对副屏是 True，对主屏是 False
    second = (1920, 0, 3840, 1080)
    assert overlay_guard.rect_covers_monitor(second, second) is True
    assert overlay_guard.rect_covers_monitor(second, area) is False


def test_same_window_becoming_topmost_later_still_triggers(capsys):
    # 客户端常常在进全屏的那一刻才顺手声明 topmost：前台窗口没换，
    # 但状态变了，也要补位。
    query = _seq(_snap(33), _snap(33, topmost=True))
    assert overlay_guard.poll_once(query, now=0.0) is False
    assert overlay_guard.poll_once(query, now=1.0) is True
    assert capsys.readouterr().out.count(trigger_bus.SENTINEL) == 1
