"""前台窗口观察器（**纯只读**，用于替代常驻的置顶心跳）。

问题：提词浮窗被"自己也抢 topmost"的客户端压下去。最直接的做法是每隔几百毫秒调用
一次 ``SetWindowPos(HWND_TOPMOST)``，但那样会持续扰动系统 Z 序——每一次都会产生
``EVENT_OBJECT_REORDER``，是任何窗口都没有的规律性行为，也是这套东西里唯一"看不
见但查得到"的痕迹。既然需求是尽量不可被检测，就不能挂常驻心跳。

这里的做法：用一个 500ms 的**只读轮询**盯前台窗口。当用户切到一个「置顶」或
「铺满显示器」的窗口上时，往 stdout 写一行触发（协议见 services/trigger_bus.py），
Electron 收到后补一两次置顶就停。轮询只调用
``GetForegroundWindow`` / ``GetWindowLongW`` / ``GetWindowRect`` /
``GetMonitorInfoW`` / ``IsIconic`` / ``GetWindowThreadProcessId``，全部是查询，
不修改任何窗口状态，客户端没有任何可感知的迹象（没有钩子、没有 Z 序变化、
没有新线程泄漏到系统里）。

局限（有意为之）：
- 只在**前台窗口切换**的那一刻判断，同一个窗口反复自行置顶不会被追着抢——
  那种客户端本质是在和浮窗打拉锯战，抢回来只会变成两边一起闪。
- 非 Windows 平台直接不支持，``start()`` 返回 available=False，不抛异常。
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time

from services.trigger_bus import emit_line

#: 内部事件名。不进用户可绑定的动作白名单（见 mouse_trigger.MOUSE_TRIGGER_ACTIONS）。
RAISE_ACTION = "raiseOverlay"

POLL_INTERVAL_SEC = 0.5
#: 两次触发之间的最小间隔：切窗口很容易连切（Alt+Tab 连按），别把 Electron 打爆。
MIN_EMIT_INTERVAL_SEC = 0.8

GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
MONITOR_DEFAULTTONEAREST = 2
#: 判定"铺满显示器"的容差：有的客户端会故意超出 1~2px 规避等值比较。
FULLSCREEN_TOLERANCE_PX = 2

_lock = threading.Lock()
_thread: threading.Thread | None = None
_stop_event: threading.Event | None = None
_last_signature: tuple | None = None
_last_emit_at = float("-inf")
_available: bool | None = None
_reason = ""

_api_cache: dict | None | bool = None
#: 上一次加载是否抛过异常。失败**不写进** ``_api_cache``（否则等于永久缓存 False），
#: 轮询期间不再反复加载 DLL，由 ``start()`` 清掉标记后再试一次。
_api_failed = False


def _load_api():
    """惰性加载 user32 并声明签名；非 Windows 或加载失败返回 None。"""
    global _api_cache, _api_failed
    if isinstance(_api_cache, dict):
        return _api_cache
    if _api_cache is False:
        # 平台本来就不支持，不必反复尝试
        return None
    if _api_failed:
        # 上次是偶发失败：轮询里不再重试，等 start() 显式放开
        return None
    if sys.platform != "win32":
        _api_cache = False
        return None
    try:
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)

        class MONITORINFO(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
            ]

        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetForegroundWindow.argtypes = []
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.MonitorFromWindow.restype = wintypes.HMONITOR
        user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        # 只读查询：拿到窗口所属进程，用于给签名加一道「句柄被回收复用」的保险
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        _api_cache = {
            "user32": user32,
            "RECT": wintypes.RECT,
            "DWORD": wintypes.DWORD,
            "MONITORINFO": MONITORINFO,
        }
    except Exception:
        _api_failed = True
        return None
    return _api_cache


def rect_covers_monitor(rect, area, tol: int = FULLSCREEN_TOLERANCE_PX) -> bool:
    """窗口矩形是否铺满显示器矩形（允许 tol 像素误差）。纯函数，便于测试。"""
    return (
        rect[0] <= area[0] + tol
        and rect[1] <= area[1] + tol
        and rect[2] >= area[2] - tol
        and rect[3] >= area[3] - tol
    )


def _covers_monitor(api: dict, hwnd, rect) -> bool:
    user32 = api["user32"]
    info = api["MONITORINFO"]()
    info.cbSize = ctypes.sizeof(api["MONITORINFO"])
    monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    if not monitor or not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return False
    area = info.rcMonitor
    return rect_covers_monitor(
        (rect.left, rect.top, rect.right, rect.bottom),
        (area.left, area.top, area.right, area.bottom),
    )


def query_foreground() -> dict | None:
    """返回当前前台窗口的只读快照；不可用时返回 None。"""
    api = _load_api()
    if api is None:
        return None
    user32 = api["user32"]
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    rect = api["RECT"]()
    has_rect = bool(user32.GetWindowRect(hwnd, ctypes.byref(rect)))
    ex_style = int(user32.GetWindowLongW(hwnd, GWL_EXSTYLE)) & 0xFFFFFFFF
    pid = api["DWORD"](0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return {
        "hwnd": int(hwnd),
        "pid": int(pid.value),
        "topmost": bool(ex_style & WS_EX_TOPMOST),
        "minimized": bool(user32.IsIconic(hwnd)),
        "fullscreen": bool(has_rect and _covers_monitor(api, hwnd, rect)),
    }


def should_raise(snapshot: dict | None) -> bool:
    """切到的这个窗口是否"可能压住浮窗"。最小化的窗口不算。"""
    if not snapshot:
        return False
    if snapshot.get("minimized"):
        return False
    return bool(snapshot.get("topmost") or snapshot.get("fullscreen"))


def poll_once(query=None, now: float | None = None) -> bool:
    """跑一次检测，返回是否写出了触发（测试可直接调用）。"""
    global _last_signature, _last_emit_at
    snapshot = (query or query_foreground)()
    if not snapshot:
        return False
    # 用「窗口 + 进程 + 置顶/全屏/最小化状态」当签名：窗口切过去要补位，同一个窗口
    # 后来才变成全屏或顶到最前也要补位（客户端进全屏时常常顺手声明 topmost）。
    # 带上 pid：HWND 会被系统回收复用，句柄相同但换了进程仍是「状态变化」。
    signature = (
        int(snapshot.get("hwnd") or 0),
        int(snapshot.get("pid") or 0),
        bool(snapshot.get("topmost")),
        bool(snapshot.get("fullscreen")),
        bool(snapshot.get("minimized")),
    )
    if signature == _last_signature:
        return False
    if not should_raise(snapshot):
        _last_signature = signature
        return False
    current = time.monotonic() if now is None else now
    if current - _last_emit_at < MIN_EMIT_INTERVAL_SEC:
        # 被节流丢弃时**不提交签名**：否则下一轮会判定"签名没变"而永远不补发，
        # 节流窗口（0.8s）过后这一轮会重新走到这里，把这次触发补上。
        return False
    _last_emit_at = current
    _last_signature = signature
    return emit_line(RAISE_ACTION)


def _run(stop_event: threading.Event) -> None:
    while not stop_event.wait(POLL_INTERVAL_SEC):
        try:
            poll_once()
        except Exception:
            # 观察器挂了不影响主流程，也不该反复刷日志
            pass


def start() -> dict:
    global _thread, _stop_event, _available, _reason, _api_failed
    with _lock:
        # 只有「正在跑且没有被叫停」才是幂等退出。stop() 现在在锁外 join，
        # 这期间线程还活着但 _stop_event 已置位：若在这里直接返回，stop() 随后
        # 会把 _thread 清成 None，结果谁都没在轮询，观察器静默失效。
        stop_event = _stop_event
        if (
            _thread is not None
            and _thread.is_alive()
            and not (stop_event is not None and stop_event.is_set())
        ):
            return get_status()
        # 上次可能是偶发加载失败：清掉失败标记，允许这次 start() 重试一次
        _api_failed = False
        if _load_api() is None:
            _available = False
            _reason = (
                "仅 Windows 支持前台窗口观察"
                if sys.platform != "win32"
                else "无法加载 user32"
            )
            return get_status()
        _stop_event = threading.Event()
        _thread = threading.Thread(
            target=_run, args=(_stop_event,), name="overlay-guard", daemon=True
        )
        _thread.start()
        _available = True
        _reason = ""
    return get_status()


def stop() -> dict:
    global _thread, _stop_event
    # 先在锁内取出引用并置信号，再出锁 join：持锁 join 会把并发的 start() 卡住，
    # 而不 join 的话旧线程可能还在 poll，紧接着 start() 就会出现两个线程一起轮询。
    with _lock:
        event = _stop_event
        thread = _thread
        if event is not None:
            event.set()
    if thread is not None and thread.is_alive():
        # 线程每个 POLL_INTERVAL_SEC 才醒一次，给一点余量
        thread.join(1.5 * POLL_INTERVAL_SEC)
    with _lock:
        # join 期间可能已经有新的 start()；只清掉自己那一份引用
        if _thread is thread:
            _thread = None
        if _stop_event is event:
            _stop_event = None
    return get_status()


def is_running() -> bool:
    thread = _thread
    return bool(thread is not None and thread.is_alive())


def get_status() -> dict:
    return {
        "running": is_running(),
        # 没 start 过（_available 为 None）时不能自报可用：非 Windows 上 _load_api
        # 可能还没跑过，默认 True 会让前端以为观察器已就绪。
        "available": bool(_available) if _available is not None else False,
        "reason": _reason,
        "action": RAISE_ACTION,
        "interval": POLL_INTERVAL_SEC,
    }


def reset_for_tests() -> None:
    global _last_signature, _last_emit_at, _available, _reason, _api_cache, _api_failed
    stop()
    _last_signature = None
    _last_emit_at = float("-inf")
    _available = None
    _reason = ""
    _api_cache = None
    _api_failed = False
