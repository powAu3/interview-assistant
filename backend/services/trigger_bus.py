"""后端 → Electron 的一行式触发通道。

后端进程的 stdout 由 Electron 用 pipe 拉起并转发（见 desktop/main.js），这里往
stdout 写一行哨兵，Electron 侧 desktop/childStdoutTriggers.js 把这行摘出来派发，
其余输出照常进日志。复用既有 pipe 的原因：不新开端口、不需要轮询、不引入鉴权面。

协议::

    \\x1eIA_MOUSE_TRIGGER\\x1f<action>\\n

``action`` 有两类：
- 用户可绑定的动作（见 mouse_trigger.MOUSE_TRIGGER_ACTIONS）；
- 内部事件（如 overlay_guard 的 ``raiseOverlay``），不进设置项。

哨兵字面量保持 ``IA_MOUSE_TRIGGER`` 是历史包袱：通道最早只服务鼠标中键，
Electron 侧的解码器按这个字面量匹配，改字面量要两端同时升级，收益为零。
"""

from __future__ import annotations

import sys
import threading

SENTINEL = "\x1eIA_MOUSE_TRIGGER\x1f"

#: 写入串行化。TextIOWrapper 内部锁并不保证多线程下整行原子写出，两行内容
#: 交错会让 Electron 侧解出错误的 action，所以这里自己加一把模块锁。
_lock = threading.Lock()

#: stdout 已被关闭 / 换成不可写对象时置位，后续调用直接短路，
#: 避免每次触发都走一遍异常路径。
_broken = False


def format_line(action: str) -> str:
    """构造哨兵行（含行尾换行）。"""
    return f"{SENTINEL}{action}\n"


def _is_safe_action(action: str) -> bool:
    """动作名里不能有换行或分隔符，否则会截断/伪造哨兵行。"""
    return bool(action) and "\n" not in action and "\x1f" not in action


def emit_line(action: str) -> bool:
    """把一行哨兵写到 stdout 并立即 flush。

    任何异常都吞掉并返回 False：这条通道是可选优化，不能影响主流程，
    更不能因为 stdout 被重定向成不可写对象而把调用方带崩。写失败一次后
    通道视为永久不可用（``_broken``），后续调用直接返回 False。
    """
    global _broken
    if _broken:
        return False
    if not isinstance(action, str) or not _is_safe_action(action):
        return False
    with _lock:
        if _broken:
            return False
        stream = getattr(sys, "stdout", None)
        if stream is None:
            return False
        try:
            stream.write(format_line(action))
            stream.flush()
            return True
        except Exception:
            _broken = True
            return False
