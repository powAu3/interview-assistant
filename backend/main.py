import asyncio
import logging
import os
import re
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse

from core.auth import (
    extract_token_from_headers,
    get_token,
    init_auth,
    is_auth_disabled,
    is_loopback_host,
    loopback_bypass_allowed,
    origin_allows_loopback_bypass,
    verify_token,
)
from core.config import get_config
from core.env import env_int
from core.logger import setup_logging, get_logger
from services.stt import get_stt_engine
from api.realtime import ws
from api import common, assist, analytics, resume, jobs, review
from api import kb as kb_api

setup_logging()
_log = get_logger("app.main")

# H5: 扩大广播队列容量，避免 LLM 流式输出被截断
_BQ_SIZE = env_int("IA_BROADCAST_QUEUE_SIZE", 2000, minimum=1)

#: 关闭标记：mouse_trigger 的 init 线程看到它就把刚装上的钩子收回去，
#: 避免「stop() 先跑完、init 线程随后才赋值 _listener」导致钩子残留到进程退出。
_shutting_down = threading.Event()
#: init 线程句柄，shutdown 时限时 join，确认它不会再装钩子
_mouse_init_thread = None

FRONTEND_DIR = os.environ.get("IA_FRONTEND_DIR") or os.path.join(os.path.dirname(__file__), "..", "frontend", "dist")


def _is_path_within_dir(base_dir: str, candidate_path: str) -> bool:
    try:
        base_abs = os.path.abspath(base_dir)
        candidate_abs = os.path.abspath(candidate_path)
        return os.path.commonpath([base_abs, candidate_abs]) == base_abs
    except ValueError:
        return False


class _SuppressStealthScreenAccessLog(logging.Filter):
    """手机「左屏审题」请求不写 access 日志，减少终端刷新导致 macOS 把终端抢到前台。"""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        return "ask-from-server-screen" not in msg


#: access log 里需要脱敏的 query 参数：`?t=<token>` / `?token=<token>` 是扫码进来的
#: 携带访问令牌的临时链接，原样写入终端与日志文件（IA_LOG_DIR）等于把令牌落盘。
_REDACT_QUERY_PATTERN = re.compile(r"(?i)\b(t|token)=[^&\s\"']*")


class _RedactTokenQuery(logging.Filter):
    """把 access log 里的 `t=<token>` / `token=<token>` 脱敏成 `t=***`。

    只改渲染后的消息文本（args 置空），其余部分（客户端地址、路径、状态码）保持原样。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        redacted = _REDACT_QUERY_PATTERN.sub(lambda m: f"{m.group(1)}=***", msg)
        if redacted != msg:
            # 直接替换 msg 并清空 args：否则 %s 会把原始 token 再插回去
            record.msg = redacted
            record.args = ()
        return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _mouse_init_thread

    logging.getLogger("uvicorn.access").addFilter(_SuppressStealthScreenAccessLog())
    # access log 落盘前先脱敏 token（?t= / ?token=）
    logging.getLogger("uvicorn.access").addFilter(_RedactTokenQuery())
    _shutting_down.clear()

    token = init_auth()
    if is_auth_disabled():
        _log.info("AUTH disabled (set IA_AUTH_ENABLE=1 or IA_AUTH_TOKEN to protect LAN access)")
    else:
        _log.info(
            "AUTH ready (loopback bypass; LAN clients must include token; len=%d)",
            len(token),
        )

    try:
        from services.storage.resume_history import ensure_active_resume_loaded

        loaded = ensure_active_resume_loaded()
        if loaded:
            _log.info("RESUME restored from history: chars=%d", len(loaded))
    except Exception as e:
        _log.warning("RESUME restore failed: %s", e)

    cfg = get_config()
    models_summary = ", ".join(
        f"{m.name}({'on' if m.enabled else 'off'})" for m in cfg.models
    )
    _log.info(
        "CONFIG stt=%s position=%s lang=%s models=[%s] temp=%.1f max_tokens=%d think=%s",
        cfg.stt_provider, cfg.position, cfg.language,
        models_summary, cfg.temperature, cfg.max_tokens, cfg.think_mode,
    )

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue(maxsize=_BQ_SIZE)
    ws.init_broadcast(loop, queue)
    dispatch_task = asyncio.create_task(ws.ws_dispatcher())
    heartbeat_task = asyncio.create_task(ws.ws_heartbeat())
    assist.init_background_workers()
    # Packaged startup skips the default Whisper download, but must restore a
    # saved FunASR selection on every launch (AutoModel reuses its disk cache).
    if os.environ.get("IA_STT_LAZY_START") != "1" or cfg.whisper_preload or cfg.stt_provider == "funasr":
        threading.Thread(target=_preload_stt, daemon=True).start()
    # 鼠标中键触发（可选）：pynput 的导入在钩子启动线程里做，不拖慢启动
    _mouse_init_thread = threading.Thread(
        target=_init_mouse_trigger, daemon=True, name="mouse-trigger-init"
    )
    _mouse_init_thread.start()
    # 前台窗口观察（只读）：切到置顶/全屏窗口时让前端补一次置顶，
    # 取代常驻的 SetWindowPos 心跳（后者会持续扰动系统 Z 序）
    try:
        from services import overlay_guard

        status = overlay_guard.start()
        # start() 不抛异常，只返回 status：非 Windows 或 user32 加载失败时
        # available=False，不在这里说明原因的话只能看到「补置顶不生效」而无从排查
        if not status.get("available"):
            _log.warning(
                "OVERLAY guard unavailable: %s", status.get("reason") or "unknown reason"
            )
    except Exception as e:
        _log.debug("overlay guard unavailable: %s", e)
    assist.preload_candidate_asr_if_enabled()
    try:
        from services.storage.resume_history import restore_active_resume
        if restore_active_resume():
            _log.info("Resume auto-restored from history (id=%s)", cfg.resume_active_history_id)
    except Exception as e:
        _log.debug("Resume auto-restore skipped: %s", e)
    yield
    _log.info("SHUTDOWN cleaning up")
    # 先置关闭标记：init 线程可能还在 pynput 导入里，看到标记后会自己回收钩子
    _shutting_down.set()
    assist.stop_interview_loop()
    assist.shutdown_background_workers()
    await _stop_mouse_trigger()
    try:
        from services import overlay_guard

        overlay_guard.stop()
    except Exception:
        pass
    dispatch_task.cancel()
    heartbeat_task.cancel()
    # 只 cancel 不 await，任务可能还在 while True 里跑；等它们真正退出再关事件循环
    await asyncio.gather(dispatch_task, heartbeat_task, return_exceptions=True)
    # 断开广播入口：_preload_stt 是 daemon 线程，事件循环关闭后再 broadcast 会在
    # call_soon_threadsafe 上抛 "Event loop is closed"；置空后广播直接丢弃
    ws._loop = None
    ws._msg_queue = None
    # 主动发 close 帧给已连接的客户端，而不是让 TCP 连接被硬断。
    # 单个连接加超时：客户端不读数据时 close 会卡在发送队列上，不能让退出流程被拖死。
    clients = list(ws.ws_clients)
    ws.ws_clients.clear()
    if clients:
        await asyncio.gather(
            *(
                asyncio.wait_for(client.close(code=1001), timeout=1.0)  # 1001 = going away
                for client in clients
            ),
            return_exceptions=True,
        )
    # 清掉队列里没发出去的消息：dispatcher 已取消，这些消息不会再被消费
    while not queue.empty():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            break


def _init_mouse_trigger():
    try:
        from services import mouse_trigger

        status = mouse_trigger.apply_config(get_config())
        if status.get("running"):
            _log.info(
                "MOUSE trigger ready action=%s button=%s",
                status.get("action"), status.get("button"),
            )
        elif getattr(get_config(), "mouse_trigger_enabled", False):
            _log.warning("MOUSE trigger enabled but not running: %s", status.get("reason") or "unknown")
        # 与 shutdown 的竞态兜底：shutdown 里的 stop() 可能早于这次赋值跑完，
        # 此时必须自己回收，否则钩子会残留到进程退出
        if _shutting_down.is_set():
            if status.get("running"):
                _log.info("MOUSE trigger released after shutdown raced with init")
            mouse_trigger.stop()
    except Exception as e:
        _log.debug("MOUSE trigger init skipped: %s", e)


async def _stop_mouse_trigger():
    """停鼠标钩子，并处理与 init 线程的竞态。

    顺序 stop → join(init) → stop：init 线程可能在第一次 stop 之后才把
    ``_listener`` 赋值上去，所以要等它收尾后补停一次。
    stop / join 都走线程池——init 线程可能正持锁做 pynput 导入（macOS 授权弹窗
    能卡数秒），在事件循环线程里同步等会卡住整个 shutdown。
    """
    try:
        from services import mouse_trigger
    except Exception as e:
        _log.debug("MOUSE trigger stop skipped: %s", e)
        return
    try:
        await run_in_threadpool(mouse_trigger.stop)
    except Exception as e:
        _log.debug("MOUSE trigger stop failed: %s", e)
    init_thread = _mouse_init_thread
    join = getattr(init_thread, "join", None)
    is_alive = getattr(init_thread, "is_alive", None)
    if callable(join) and callable(is_alive) and is_alive():
        # 限时 1s：可选能力不值得拖死退出流程
        await run_in_threadpool(join, 1.0)
    try:
        await run_in_threadpool(mouse_trigger.stop)
    except Exception as e:
        _log.debug("MOUSE trigger stop retry failed: %s", e)


def _broadcast_safe(data: dict) -> None:
    """STT 预加载线程专用广播。

    ``_preload_stt`` 是 daemon，可能在事件循环关闭后才回写状态；那之后
    ``broadcast`` 会走 ``call_soon_threadsafe`` 抛 RuntimeError，这里统一挡掉。
    """
    if ws._loop is None:
        return
    try:
        ws.broadcast(data)
    except RuntimeError:
        # 判断与调用之间 loop 恰好关闭，丢弃即可
        pass


def _preload_stt():
    try:
        cfg = get_config()
        engine = get_stt_engine()
        _log.info("STT preload start provider=%s", cfg.stt_provider)
        is_remote = cfg.stt_provider in ("doubao", "generic")
        if not is_remote:
            _broadcast_safe({"type": "stt_status", "loaded": False, "loading": True, "provider": cfg.stt_provider})
        engine.load_model()
        loaded = bool(engine.is_loaded) if not is_remote else True
        _log.info("STT preload done provider=%s loaded=%s", cfg.stt_provider, loaded)
        _broadcast_safe({"type": "stt_status", "loaded": loaded, "loading": False, "provider": cfg.stt_provider})
    except Exception as e:
        _log.error("STT preload failed: %s", e, exc_info=True)
        _broadcast_safe({"type": "stt_status", "loaded": False, "loading": False, "provider": get_config().stt_provider, "error": str(e)})
    try:
        from services.stt.factory import preload_whisper_fallback
        preload_whisper_fallback()
    except Exception as e:
        _log.debug("Whisper fallback preload skipped: %s", e)


app = FastAPI(title="学习助手", lifespan=lifespan)

# CORS: 默认只允许后端自身的 loopback origin。局域网扫码页面与桌面端均为同源访问,
# 不需要跨源；如确需单独前端直连后端，可通过 IA_CORS_REGEX 显式放宽。
# 「allow_credentials=True」与「allow_origins=['*']」并存会被浏览器拒绝。
_DEFAULT_CORS_PORT = env_int("PORT", 18080, minimum=1)
_DEFAULT_ORIGIN_REGEX = (
    rf"^https?://("
    rf"localhost|127\.0\.0\.1|\[::1\]"
    rf"):{_DEFAULT_CORS_PORT}$"
)
_ALLOW_ORIGIN_REGEX = (
    os.environ.get("IA_CORS_REGEX") or _DEFAULT_ORIGIN_REGEX
)
app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=_ALLOW_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# 鉴权放行规则
_AUTH_BYPASS_PATH_PREFIXES = (
    "/assets/",
    "/static/",
)
_AUTH_BYPASS_EXACT = {
    "/",
    "/index.html",
    "/favicon.ico",
    "/robots.txt",
    "/api/auth/info",  # 仅环回返回真实 token,LAN 调用此处也不会泄露
}


_AUTH_PROTECTED_EXACT = {
    "/docs",
    "/redoc",
    "/openapi.json",
}
_AUTH_PROTECTED_PREFIXES = (
    "/api/",
    "/docs/",   # FastAPI 子路径如 /docs/oauth2-redirect
    "/redoc/",
)


def _request_needs_auth(path: str) -> bool:
    if path in _AUTH_BYPASS_EXACT:
        return False
    for prefix in _AUTH_BYPASS_PATH_PREFIXES:
        if path.startswith(prefix):
            return False
    if path in _AUTH_PROTECTED_EXACT:
        return True
    for prefix in _AUTH_PROTECTED_PREFIXES:
        if path.startswith(prefix):
            return True
    return False


def _origin_allows_loopback_bypass(request: Request) -> bool:
    return origin_allows_loopback_bypass(
        request.headers.get("origin"),
        request.url.hostname,
        request.url.scheme,
        request.url.port,
    )


@app.middleware("http")
async def lan_auth_middleware(request: Request, call_next):
    if is_auth_disabled():
        return await call_next(request)
    path = request.url.path
    if not _request_needs_auth(path):
        return await call_next(request)
    client_host = request.client.host if request.client else None
    if loopback_bypass_allowed(
        client_host,
        request.headers.get("origin"),
        request.url.hostname,
        request.url.scheme,
        request.url.port,
    ):
        return await call_next(request)
    token = extract_token_from_headers(request.headers.get("authorization"))
    if not token:
        token = request.query_params.get("token")
    if verify_token(token):
        return await call_next(request)
    return JSONResponse(
        {"detail": "未授权:LAN 访问需要在请求头 Authorization: Bearer 或 ?token= 中携带令牌。"},
        status_code=401,
    )


@app.get("/api/auth/info")
async def api_auth_info(request: Request):
    """返回当前会话的访问令牌。仅环回访问可拿到真实 token。"""
    client_host = request.client.host if request.client else None
    if is_auth_disabled():
        return {"required": False, "token": None}
    if not is_loopback_host(client_host):
        return JSONResponse(
            {"detail": "auth/info 仅允许环回访问,LAN 端请扫码获取带 token 的 URL。"},
            status_code=403,
        )
    return {"required": True, "token": get_token()}

app.include_router(ws.router)
app.include_router(common.router, prefix="/api")
app.include_router(assist.router, prefix="/api")
app.include_router(analytics.router, prefix="/api")
app.include_router(resume.router, prefix="/api")
app.include_router(jobs.router, prefix="/api")
app.include_router(review.router, prefix="/api")
app.include_router(kb_api.router, prefix="/api")


if os.path.isdir(FRONTEND_DIR):
    if os.path.isdir(os.path.join(FRONTEND_DIR, "assets")):
        app.mount("/assets", StaticFiles(directory=os.path.join(FRONTEND_DIR, "assets")), name="assets")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        # Prevent path traversal: resolve to realpath and ensure under FRONTEND_DIR
        file_path = os.path.abspath(os.path.join(FRONTEND_DIR, full_path))
        if not _is_path_within_dir(FRONTEND_DIR, file_path):
            return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))
        if os.path.isfile(file_path):
            return FileResponse(file_path)
        return FileResponse(os.path.join(FRONTEND_DIR, "index.html"))
