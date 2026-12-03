from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services import mouse_trigger, trigger_bus  # noqa: E402


class _FakeButton:
    middle = "BTN_MIDDLE"
    x1 = "BTN_X1"
    x2 = "BTN_X2"


class _FakeListener:
    def __init__(self, on_click=None):
        self.on_click = on_click
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True


class _FakeMouse:
    Button = _FakeButton
    Listener = _FakeListener


class _ExitedListener(_FakeListener):
    """模拟 pynput Listener 线程启动后立刻退出（钩子装不上/无桌面环境）。"""

    running = False


class _ExitedMouse:
    Button = _FakeButton

    @staticmethod
    def Listener(on_click=None):
        return _ExitedListener(on_click=on_click)


@pytest.fixture(autouse=True)
def _reset():
    mouse_trigger.reset_for_tests()
    yield
    mouse_trigger.reset_for_tests()


def _install_fake_pynput(monkeypatch):
    monkeypatch.setattr(mouse_trigger, "_load_mouse", lambda: (_FakeMouse, ""))


def test_trigger_line_uses_the_sentinel_protocol():
    line = trigger_bus.format_line("askFromServerScreen")
    assert line == f"{trigger_bus.SENTINEL}askFromServerScreen\n"
    # Electron 侧 childStdoutTriggers.js 按 \n 切行并找这个标记
    assert "\n" in line and line.startswith("\x1e")


def test_action_and_button_are_normalized():
    assert mouse_trigger.normalize_action("cancelAnswer") == "cancelAnswer"
    # 未知动作 → 不触发：宁可中键没反应，也不能回落到截图+提问这类重动作
    assert mouse_trigger.normalize_action("not-an-action") == "none"
    assert mouse_trigger.normalize_action("not-an-action") == mouse_trigger.DISABLED_ACTION
    assert mouse_trigger.normalize_action("") == mouse_trigger.DEFAULT_MOUSE_TRIGGER_ACTION
    assert mouse_trigger.normalize_button("X2") == "x2"
    assert mouse_trigger.normalize_button("wheel") == "middle"


def test_unknown_action_neither_loads_pynput_nor_installs_hook(monkeypatch):
    loads: list[str] = []

    def _load():
        loads.append("loaded")
        return _FakeMouse, ""

    monkeypatch.setattr(mouse_trigger, "_load_mouse", _load)

    status = mouse_trigger.start("not-an-action", "middle")

    assert status["action"] == "none"
    assert status["running"] is False
    assert status["available"] is False
    assert status["reason"]
    # 禁用路径要在加载 pynput 之前就返回，不留任何监听器
    assert mouse_trigger._listener is None
    assert loads == []


def test_start_emits_a_trigger_only_on_button_press(monkeypatch, capsys):
    _install_fake_pynput(monkeypatch)

    status = mouse_trigger.start("cancelAnswer", "middle")
    assert status["running"] is True
    assert status["available"] is True

    listener = mouse_trigger._listener
    assert isinstance(listener, _FakeListener) and listener.started is True

    listener.on_click(0, 0, _FakeButton.middle, True)
    out = capsys.readouterr().out
    assert out == trigger_bus.format_line("cancelAnswer")

    # 抬起/其它按键都不应再写哨兵
    listener.on_click(0, 0, _FakeButton.middle, False)
    listener.on_click(0, 0, _FakeButton.x1, True)
    assert capsys.readouterr().out == ""


def test_repeated_presses_are_debounced(monkeypatch, capsys):
    _install_fake_pynput(monkeypatch)
    mouse_trigger.start("askFromServerScreen", "middle")
    listener = mouse_trigger._listener

    listener.on_click(0, 0, _FakeButton.middle, True)
    listener.on_click(0, 0, _FakeButton.middle, True)
    out = capsys.readouterr().out
    assert out.count(trigger_bus.SENTINEL) == 1


class _BrokenStdout:
    """Electron 退出后 stdout 管道关闭：write 抛 BrokenPipeError。"""

    def write(self, _data):
        raise BrokenPipeError("stdout pipe closed")

    def flush(self):  # pragma: no cover - write 会先失败
        raise AssertionError("write 失败后不应再 flush")


def test_emit_line_returns_false_when_stdout_is_broken(monkeypatch):
    monkeypatch.setattr(trigger_bus, "_broken", False)
    monkeypatch.setattr(sys, "stdout", _BrokenStdout())

    assert trigger_bus.emit_line("cancelAnswer") is False
    # 一次写失败后通道永久置 broken，后续调用直接短路，不再走异常路径
    assert trigger_bus.emit_line("cancelAnswer") is False


def test_is_running_reads_listener_running_flag(monkeypatch):
    """钩子线程启动后立刻退出时 listener 对象还在，但 running 必须报 False。"""
    monkeypatch.setattr(mouse_trigger, "_load_mouse", lambda: (_ExitedMouse, ""))

    status = mouse_trigger.start("cancelAnswer", "middle")

    assert mouse_trigger._listener is not None
    assert mouse_trigger.is_running() is False
    assert status["running"] is False


def test_disabled_config_stops_the_hook(monkeypatch):
    _install_fake_pynput(monkeypatch)
    mouse_trigger.start("askFromServerScreen", "middle")
    listener = mouse_trigger._listener

    status = mouse_trigger.apply_config(
        type("Cfg", (), {"mouse_trigger_enabled": False, "mouse_trigger_action": "cancelAnswer"})(),
    )
    assert status["running"] is False
    assert listener.stopped is True


def test_missing_pynput_degrades_with_a_reason(monkeypatch):
    monkeypatch.setattr(mouse_trigger, "_load_mouse", lambda: (None, "pynput 未安装"))

    status = mouse_trigger.start("askFromServerScreen", "middle")
    assert status["running"] is False
    assert status["available"] is False
    assert "pynput" in status["reason"]


def test_apply_config_starts_the_hook_when_enabled(monkeypatch):
    _install_fake_pynput(monkeypatch)

    cfg = type("Cfg", (), {
        "mouse_trigger_enabled": True,
        "mouse_trigger_action": "toggleInterviewOverlay",
        "mouse_trigger_button": "middle",
    })()
    status = mouse_trigger.apply_config(cfg)
    assert status["running"] is True
    assert status["action"] == "toggleInterviewOverlay"


# ---------- /api/config 白名单校验 -------------------------------------------


def _router_module():
    import importlib

    return importlib.import_module("api.common.router")


def test_router_rejects_unknown_mouse_action():
    router = _router_module()
    body = router.ConfigUpdate(mouse_trigger_action="not-an-action")
    with pytest.raises(router.HTTPException) as exc:
        asyncio.run(router.api_update_config(body))
    assert exc.value.status_code == 422


def test_router_rejects_unknown_mouse_button():
    router = _router_module()
    body = router.ConfigUpdate(mouse_trigger_button="wheel")
    with pytest.raises(router.HTTPException) as exc:
        asyncio.run(router.api_update_config(body))
    assert exc.value.status_code == 422
