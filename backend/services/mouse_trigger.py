"""全局鼠标中键触发器（可选能力）。

Electron 的 ``globalShortcut`` 只能注册键盘加速键，做不了鼠标；而笔试客户端常见
的做法是装键盘底层钩子吞掉热键，鼠标事件受影响要小得多。所以这里在 Python 侧用
pynput 观察全局鼠标，按下中键时往 **stdout 写一行哨兵协议**，Electron 主进程解析
后派发到设置里绑定的动作。

协议（Electron 侧见 desktop/childStdoutTriggers.js）::

    \\x1eIA_MOUSE_TRIGGER\\x1f<action>\\n

选 stdout 而不是新开 HTTP 端口的原因：Electron 本来就用 pipe 拉起后端并转发它的
输出，复用这条既有通道不需要监听端口、不需要轮询，也不会引入新的鉴权面。

设计约束：
- **纯观察**：不 suppress 事件，中键原有行为（浏览器中键开新标签等）不受影响。
- **静默降级**：pynput 没装 / 无桌面环境 / 无辅助功能权限时只记录一次原因，
  绝不抛异常、绝不阻塞后端启动。
- **不加日志噪音**：一次中键只写一行哨兵，Electron 会把这行拦下不打印。
"""

from __future__ import annotations

import threading
import time
from typing import Any

from services.trigger_bus import emit_line

#: 允许绑定到中键的动作。必须与 desktop/main.js 的 shortcutCallbacks 键保持一致，
#: 否则 Electron 只能记一条 warning 然后丢弃。
MOUSE_TRIGGER_ACTIONS: tuple[str, ...] = (
    "askFromServerScreen",
    "addMultiServerScreenShot",
    "cancelAnswer",
    "hardClearSession",
    "toggleInterviewOverlay",
    "overlayPrevQuestion",
    "overlayNextQuestion",
    "toggleThinkMode",
)

DEFAULT_MOUSE_TRIGGER_ACTION = "askFromServerScreen"

#: 「不触发」哨兵值。手改 config.json 或旧版残留可能把 action 写成未知值，
#: 这种时候宁可中键没反应，也不能悄悄回落到截图+提问这类重动作。
#: 它不在 MOUSE_TRIGGER_ACTIONS 里，因此 router 的 422 校验不受影响。
DISABLED_ACTION = "none"

#: 鼠标按键白名单；x1/x2 是侧键，留给只想用侧键的用户。
MOUSE_TRIGGER_BUTTONS: tuple[str, ...] = ("middle", "x1", "x2")

#: 去抖窗口。Electron 侧还有一层 200ms 去抖，这里给到 80ms 只吸收驱动重复上报，
#: 不会把用户有意的双击第二下吞掉。
_DEBOUNCE_SEC = 0.08

#: 停钩子后等线程退出的上限。pynput 的 stop() 不 join，不等就会有一段
#: 新旧线程并存的窗口，旧闭包会按旧 action 再触发一次。
_JOIN_TIMEOUT_SEC = 0.2

_lock = threading.Lock()
#: 去抖表 + 实际写入用单独的锁，避免和 _lock 交叉持锁。
_emit_lock = threading.Lock()
_listener: Any | None = None
_action: str = DEFAULT_MOUSE_TRIGGER_ACTION
_button: str = "middle"
_available: bool | None = None
_unavailable_reason: str = ""
#: 按动作分别记录上次触发时间；共用同一个时间戳会让多动作互相压制。
_last_emit_at: dict[str, float] = {}


def normalize_action(action: str | None) -> str:
    """归一化动作名：空值走默认动作，未知值回落到不触发。"""
    value = (action or "").strip()
    if not value:
        return DEFAULT_MOUSE_TRIGGER_ACTION
    return value if value in MOUSE_TRIGGER_ACTIONS else DISABLED_ACTION


def normalize_button(button: str | None) -> str:
    value = (button or "").strip().lower()
    return value if value in MOUSE_TRIGGER_BUTTONS else "middle"


def _write_trigger(action: str) -> bool:
    return emit_line(action)


def emit_trigger(action: str, *, force: bool = False) -> bool:
    """写出一行触发哨兵；同名动作用 80ms 去抖（防双击/驱动重复上报）。

    去抖时间戳按动作分开记录，不同动作互不压制；写失败时回滚时间戳，
    否则这次真实的点击会被当成「刚触发过」而丢掉。
    """
    name = normalize_action(action)
    if name == DISABLED_ACTION:
        return False
    with _emit_lock:
        now = time.monotonic()
        previous = _last_emit_at.get(name)
        if not force and previous is not None and now - previous < _DEBOUNCE_SEC:
            return False
        _last_emit_at[name] = now
        if _write_trigger(name):
            return True
        if previous is None:
            _last_emit_at.pop(name, None)
        else:
            _last_emit_at[name] = previous
        return False


def _load_mouse():
    """惰性导入 pynput。

    返回 ``(mouse_module, reason)``：导入失败时 mouse_module 为 None，
    reason 是可直接展示给用户的中文原因。
    """
    try:
        from pynput import mouse  # type: ignore
        return mouse, ""
    except Exception as exc:  # 无 X11 / 无辅助功能权限 / 未安装
        return None, f"无法加载鼠标钩子：{exc}"


def _resolve_button(mouse_module: Any, name: str):
    button = getattr(mouse_module.Button, name, None)
    return button


def _build_listener(mouse_module: Any, action: str, button: str):
    target = _resolve_button(mouse_module, button)
    if target is None:
        return None

    def on_click(_x, _y, pressed_button, pressed):
        if not pressed:
            return None
        if pressed_button != target:
            return None
        # 热切换时旧线程可能还没退出：只认当前配置，避免补触发旧动作
        # （旧 action 可能是 hardClearSession 这类重动作）。
        if action != _action or button != _button:
            return None
        emit_trigger(action)
        return None

    return mouse_module.Listener(on_click=on_click)


def start(action: str | None = None, button: str | None = None) -> dict:
    """启动（或按新配置重启）监听。已按相同配置运行时是幂等的。"""
    global _listener, _action, _button, _available, _unavailable_reason

    next_action = normalize_action(action if action is not None else _action)
    next_button = normalize_button(button if button is not None else _button)

    with _lock:
        if next_action == DISABLED_ACTION:
            # 未知动作（手改 config.json / 旧版残留）：直接不装钩子。
            # 报 available=False 是为了让设置页显示原因，而不是假装已启用。
            _stop_locked()
            _action = next_action
            _button = next_button
            _available = False
            _unavailable_reason = "触发动作无效，已停用；请在设置里重新选择动作"
            return get_status()

        if is_running() and next_action == _action and next_button == _button:
            return get_status()

        _stop_locked()
        _action = next_action
        _button = next_button

        mouse_module, reason = _load_mouse()
        if mouse_module is None:
            _available = False
            _unavailable_reason = reason
            return get_status()

        listener = _build_listener(mouse_module, next_action, next_button)
        if listener is None:
            _available = False
            _unavailable_reason = f"当前平台不支持 {next_button} 键"
            return get_status()

        try:
            listener.start()
        except Exception as exc:
            _available = False
            _unavailable_reason = f"鼠标钩子启动失败：{exc}"
            return get_status()

        _listener = listener
        _available = True
        _unavailable_reason = ""
        return get_status()


def _stop_locked() -> None:
    """停掉当前钩子，并限时等线程退出。

    pynput 的 ``stop()`` 只置标志、不 join，不等的话新旧线程会短暂并存，
    旧闭包仍持有旧 action，切换后可能再触发一次旧动作。
    """
    global _listener
    listener, _listener = _listener, None
    if listener is None:
        return
    try:
        listener.stop()
    except Exception:
        pass
    join = getattr(listener, "join", None)
    if callable(join):
        try:
            join(_JOIN_TIMEOUT_SEC)  # 超时就放弃，绝不阻塞热更新
        except Exception:
            pass
    # pynput 的 stop() 在 `_running` 还没置位时是空操作（`start()` 刚返回的那一瞬间
    # 线程还没进 run()），线程随后起来就会一直挂着。join 超时后若线程仍在，补一次
    # stop()：此时 `_running` 已置位，钩子才会真正被摘掉。
    alive = getattr(listener, "is_alive", None)
    if callable(alive):
        try:
            if alive():
                listener.stop()
        except Exception:
            pass


def stop() -> dict:
    with _lock:
        _stop_locked()
    return get_status()


def is_running() -> bool:
    """钩子是否真的在跑。

    ``start()`` 之后钩子线程内部的安装失败不会抛回来，只看 ``_listener``
    非空会误报 running；这里以 Listener.running 为准。
    """
    listener = _listener
    if listener is None:
        return False
    running = getattr(listener, "running", None)
    if running:
        return True
    # pynput 的 ``running`` 是在线程 ``run()`` 里才置 True 的：``start()`` 刚返回的
    # 瞬间可能还是 False。这个窗口里若误报未运行，会误导状态提示，也会让紧接着的
    # ``start()`` 以为需要重建而多装一个钩子。用线程存活状态兜住；线程真退出了
    # （钩子装不上/无桌面环境）``is_alive()`` 同样是 False。
    alive = getattr(listener, "is_alive", None)
    if callable(alive):
        try:
            return bool(alive())
        except Exception:
            return False
    # 既没有 running 也没有 is_alive 的对象（测试替身）无法判断，保守认为在跑
    return running is None


def get_status() -> dict:
    return {
        "running": is_running(),
        "available": bool(_available) if _available is not None else True,
        "reason": _unavailable_reason,
        "action": _action,
        "button": _button,
        "actions": list(MOUSE_TRIGGER_ACTIONS),
        "buttons": list(MOUSE_TRIGGER_BUTTONS),
    }


def apply_config(cfg: Any) -> dict:
    """按配置开关监听。配置关闭时停掉钩子（不留后台线程）。"""
    enabled = bool(getattr(cfg, "mouse_trigger_enabled", False))
    action = getattr(cfg, "mouse_trigger_action", DEFAULT_MOUSE_TRIGGER_ACTION)
    button = getattr(cfg, "mouse_trigger_button", "middle")
    if not enabled:
        return stop()
    return start(action, button)


def seed_status(enabled: bool, reason: str) -> None:
    """测试/诊断用：预置可用性结论，避免真的去加载 pynput。"""
    global _available, _unavailable_reason
    _available = bool(enabled)
    _unavailable_reason = reason


def reset_for_tests() -> None:
    global _listener, _action, _button, _available, _unavailable_reason
    with _lock:
        _stop_locked()
    _action = DEFAULT_MOUSE_TRIGGER_ACTION
    _button = "middle"
    _available = None
    _unavailable_reason = ""
    with _emit_lock:
        _last_emit_at.clear()
