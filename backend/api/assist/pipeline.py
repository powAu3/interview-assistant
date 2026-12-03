"""Interview assist pipeline: ASR buffering, task dispatch, parallel answer workers."""

import concurrent.futures
import copy
import gc
import numpy as np
import queue
import time
import threading
from collections import deque
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Callable, Literal, Optional

from core.background import BoundedTaskWorker
from core.config import get_config
from core.logger import get_interview_logger, get_logger
from core.session import get_session, reset_session, conversation_lock
from services import review_integration

_ilog = get_interview_logger()
_elog = get_logger("pipeline")
from services.audio import AudioCapture, VADBuffer, audio_capture
from services.stt import (
    build_asr_question_group_text,
    get_stt_engine,
    join_transcription_fragments,
    looks_missing_sentence_punct,
    restore_punctuation,
    transcribe_with_fallback,
    transcription_for_publish,
    postprocess_interview_transcription,
)
from api.common import get_model_health
from api.realtime.ws import broadcast
from api.assist.answer_worker import (
    AnswerWorkerDeps,
    process_question_parallel,
    prompt_mode_for_task as answer_prompt_mode_for_task,
    prompt_server_screen_code,
)
from api.assist.asr_state import (
    AssistAsrStateMachine,
    PendingASRGroup,
    asr_interrupt_running,
)
from api.assist.utterance import UtteranceAssembler
from api.assist.scheduler import (
    TaskPayload,
    begin_asr_turn as scheduler_begin_asr_turn,
    claim_next_dispatch,
    dispatch_model_order as scheduler_dispatch_model_order,
    dispatch_snapshot as scheduler_dispatch_snapshot,
    drain_commit_queue,
    is_asr_task,
    is_stale_inflight_asr_task,
    key_ok,
    max_parallel_slots as scheduler_max_parallel_slots,
    model_eligible as scheduler_model_eligible,
    physical_busy_models as scheduler_physical_busy_models,
    pick_model_index as scheduler_pick_model_index,
    priority_model_index as scheduler_priority_model_index,
    task_meta,
)

# ---------------------------------------------------------------------------
# Module state
# ---------------------------------------------------------------------------

_interview_thread: Optional[threading.Thread] = None
_interviewer_asr_thread: Optional[threading.Thread] = None
_candidate_thread: Optional[threading.Thread] = None
_candidate_audio_capture = AudioCapture()
_stop_event = threading.Event()
_pause_event = threading.Event()
_candidate_flush_event = threading.Event()
_candidate_whisper_preload_lock = threading.Lock()
_candidate_whisper_preload_inflight: set[tuple[str, str]] = set()

# H4: 添加独立 flush 线程，避免阻塞音频采集主循环
_flush_thread: Optional[threading.Thread] = None
_flush_queue: queue.Queue = queue.Queue(maxsize=10)
_flush_stop_event = threading.Event()
_interviewer_segment_queue_maxsize = 12
_interviewer_segment_drain_timeout_sec = 1.5
_interviewer_vad_preroll_sec = 0.24
_interviewer_vad_rollover_sec = 0.28
_vad_feed_chunk_samples = 320

_answer_generation = 0
_gen_lock = threading.Lock()

_pending: list[tuple[TaskPayload, int, int]] = []
_dispatch_lock = threading.Lock()
# 延后派发的定时器：同一时刻只保留一个，避免每题一个 Timer 互相覆盖。
_dispatch_timer_lock = threading.Lock()
_dispatch_timer_obj: Optional[threading.Timer] = None
_asr_state_lock = threading.RLock()
_in_flight_tasks: dict[int, tuple[int, TaskPayload]] = {}
_task_session_version = 0
_latest_asr_turn_id = 0

_commit_buffer: dict[int, Callable[[], None]] = {}
_skipped_commit_seqs: set[int] = set()
_next_commit_seq = 0
_next_submit_seq = 0
_commit_lock = threading.Lock()

_recent_asr_turn_monos: list[float] = []
_asr_submit_blocked = False  # stop 收尾（cancel_answer_work）后拦 ASR 来源提交，start 时解除
_knowledge_worker: Optional[BoundedTaskWorker] = None
_asr_state = AssistAsrStateMachine(
    broadcast=lambda data: broadcast(data),
    submit_answer_task=lambda task: submit_answer_task(task),
    begin_asr_turn=lambda: _begin_asr_turn(),
    record_asr_turn=lambda now_mono: _record_asr_turn(now_mono),
    is_high_churn_submission=lambda cfg, now_mono: _is_high_churn_asr_submission(cfg, now_mono),
    append_late_constraint_tail=lambda text, source, now_mono: _append_late_asr_constraint_tail(text, source, now_mono),
    logger=_ilog,
)

# 话语级组装：按语音时间轴拼 VAD 段、闭合才成题（根治一句话被拆成多问）。
# 关闭开关后回退旧的 merge buffer + pending_group 两层链路，便于灰度与回滚。
_utterance_assembler = UtteranceAssembler(logger=_ilog)

# 采集侧语音水位：最后一段「已经拿到音频」的语音结束时刻（减去 VAD 尾部静音）。
# STT 慢于实时时只按已转写段算静音，会把「还在说话」当成「已安静很久」，
# 导致半句被当陈述丢弃 / 长独白被中途强切；用这个水位算静音才是真实句末静音。
_asr_voice_watermark_mono = 0.0
_asr_voice_active = False
_watermark_lock = threading.Lock()


def _note_asr_voice_watermark(voice_end_mono: float) -> None:
    global _asr_voice_watermark_mono
    if not voice_end_mono or voice_end_mono <= 0:
        return
    with _watermark_lock:
        if voice_end_mono > _asr_voice_watermark_mono:
            _asr_voice_watermark_mono = voice_end_mono


def _set_asr_voice_active(active: bool) -> None:
    global _asr_voice_active
    with _watermark_lock:
        _asr_voice_active = bool(active)


def _is_asr_voice_active() -> bool:
    with _watermark_lock:
        return _asr_voice_active


def _reset_asr_voice_watermark() -> None:
    global _asr_voice_watermark_mono, _asr_voice_active
    with _watermark_lock:
        _asr_voice_watermark_mono = 0.0
        _asr_voice_active = False


def _current_asr_voice_watermark() -> float:
    with _watermark_lock:
        return _asr_voice_watermark_mono


def _utterance_assembler_enabled(cfg) -> bool:
    return bool(getattr(cfg, "assist_utterance_assembler_enabled", True))


@dataclass
class InterviewerSegment:
    audio: Any
    sample_rate: int
    started_mono: float
    ended_mono: float
    audio_sec: float
    flush_reason: Literal["silence", "max_speech", "pause_flush", "stop_flush"]
    capture_is_loopback: bool
    # 与上一段语音间隔 <= _INTERVIEWER_CONTIGUOUS_GAP_SEC（max_speech 硬切/短停顿续说），
    # 转写应与上一段并成同一句，避免长问题被拆成两问
    contiguous_with_prev: bool = False
    # 流式 ASR 定稿文本（interviewer_streaming_asr 开启时由解码器填充；
    # 为空则走离线整段转写兜底）
    stream_final_text: str = ""
    # 从采集线程摘下来的流式定稿任务（会话已喂完整段音频，只差 is_final 收尾）。
    # 由 ASR worker 线程执行，避免 finish 等服务端回包时卡住 VAD 采集循环。
    stream_finish_task: Optional["_StreamFinishTask"] = None


# 连贯语音判定：本段开始距上段结束的间隔上限（秒）。silence_duration 之上的短停顿
# 也算同一次表述；跨题目的间隔通常远大于该值。
_INTERVIEWER_CONTIGUOUS_GAP_SEC = 1.5


class _InterviewerRuntime:
    def __init__(self):
        self.segment_queue: queue.Queue[InterviewerSegment] = queue.Queue(
            maxsize=_interviewer_segment_queue_maxsize
        )
        self.drain_event = threading.Event()
        self.raw_queue_drop_count = 0
        self.segment_emitted = 0
        self.segment_dropped = 0
        self.last_chunk_mono: Optional[float] = None
        self.last_chunk_audio_sec = 0.0
        # 上一段面试官语音的结束时刻，用于判定下一段是否连贯（同一句话被硬切/短停顿拆开）
        self.last_segment_ended_mono: Optional[float] = None
        # 面试官流式 ASR 状态（interviewer_streaming_asr 开启时）：
        # cache=FunASR 增量解码缓存；buffer=待解码音频；parts=已解码增量文本；
        # failed_until=失败冷却（期间回退离线整段转写）
        self.stream_cache: Optional[dict] = None
        self.stream_buffer: list = []
        self.stream_buffer_samples = 0
        self.stream_parts: list[str] = []
        self.stream_last_partial = ""
        self.stream_last_broadcast_mono = 0.0
        self.stream_failed_until = 0.0
        # 连续流式失败次数（成功一次即清零）：冷却按它指数退避，
        # 让偶发抖动只停几秒，真挂了才逐步升级到上限。
        # 网络失败与「定稿拿到空结果」是两类故障（基数 15s vs 3s），
        # 各自记各自的 streak——共用一个会让空结果把下次网络失败的
        # 退避起点翻倍，反之亦然，排查 streak 数字时会互相污染。
        self.stream_fail_streak = 0
        self.stream_empty_streak = 0
        # 本段是否已经为重开会话重试过一次（每段只给一次，防止死链路里
        # 反复握手把采集线程拖死）
        self.stream_retry_done = False
        # 本段已经成功喂进流式会话的采样点数：重开会话只在「一点音频都还没
        # 送进去」时才安全——豆包 feed 不返回文本，光看 stream_parts 为空会把
        # 「第 5 块才断」误判成「还没开始」，重试后只剩段尾文本，题目会残缺
        self.stream_fed_samples = 0
        # 本段流式会话的建立时刻：finalize 用来判定"段头是否早于会话"——
        # 流式在段中途才开启（热切换/冷却恢复）时只可能覆盖段尾，
        # 部分文本必须弃用、整段让给离线转写
        self.stream_cache_created_mono: Optional[float] = None
        # 最近一次"有语音能量"的流式喂入时刻：计费门控用（静音超 3s 停喂）
        self.stream_last_speech_mono = 0.0
        self.max_observed_segment_queue_depth = 0
        self.loopback_discontinuity_count = 0
        self.max_raw_chunk_samples = 0


_interviewer_runtime: Optional[_InterviewerRuntime] = None
_last_interviewer_runtime_snapshot: Optional[dict[str, Any]] = None


# ---------------------------------------------------------------------------
# ASR merge / question grouping
# ---------------------------------------------------------------------------

def _reset_asr_merge_buffer_locked():
    _asr_state.reset_merge_buffer()


def _reset_asr_merge_buffer():
    with _asr_state_lock:
        _reset_asr_merge_buffer_locked()
        _utterance_assembler.reset()
    _reset_asr_voice_watermark()


def _reset_pending_asr_group_locked():
    _asr_state.reset_pending_group()


def _reset_pending_asr_group():
    with _asr_state_lock:
        _reset_pending_asr_group_locked()


def _prune_recent_asr_turns_locked(now_mono: float, window_sec: float = 6.0):
    global _recent_asr_turn_monos
    _recent_asr_turn_monos = [
        ts for ts in _recent_asr_turn_monos
        if now_mono - ts <= window_sec
    ]


def _is_high_churn_asr_submission(cfg, now_mono: float) -> bool:
    if not bool(getattr(cfg, "assist_high_churn_short_answer", False)):
        return False
    with _dispatch_lock:
        _prune_recent_asr_turns_locked(now_mono)
        has_active_asr = any(
            _is_asr_task(task) and not _is_stale_inflight_asr_task(task)
            for _model_idx, task in _in_flight_tasks.values()
        )
        has_recent_turn = bool(_recent_asr_turn_monos)
    return has_active_asr or has_recent_turn


def _record_asr_turn(now_mono: float):
    with _dispatch_lock:
        _prune_recent_asr_turns_locked(now_mono)
        _recent_asr_turn_monos.append(now_mono)


def _asr_confirm_window_sec(cfg) -> float:
    confirm = float(getattr(cfg, "assist_asr_confirm_window_sec", 0.45) or 0.0)
    return max(0.0, min(5.0, confirm))


def _asr_group_max_wait_sec(cfg) -> float:
    max_wait = float(getattr(cfg, "assist_asr_group_max_wait_sec", 1.2) or 0.0)
    return max(0.2, min(8.0, max_wait))


def _asr_interrupt_running(cfg) -> bool:
    return asr_interrupt_running(cfg)


def _task_meta(task: TaskPayload) -> dict[str, Any]:
    return task_meta(task)


def _is_asr_task(task: TaskPayload) -> bool:
    return is_asr_task(task)


def _get_latest_asr_turn_id() -> int:
    with _dispatch_lock:
        return _latest_asr_turn_id


def _is_stale_inflight_asr_task(task: TaskPayload) -> bool:
    return is_stale_inflight_asr_task(task, _latest_asr_turn_id)


def _assist_vad_min_speech_sec(cfg) -> float:
    return max(0.1, float(getattr(cfg, "assist_vad_min_speech_sec", 0.3) or 0.3))


def _assist_vad_min_samples(cfg) -> int:
    return int(AudioCapture.SAMPLE_RATE * _assist_vad_min_speech_sec(cfg))


def _new_interviewer_runtime() -> _InterviewerRuntime:
    return _InterviewerRuntime()


def _set_interviewer_runtime(runtime: Optional[_InterviewerRuntime]) -> None:
    global _interviewer_runtime
    _interviewer_runtime = runtime


def _set_last_interviewer_runtime_snapshot(snapshot: Optional[dict[str, Any]]) -> None:
    global _last_interviewer_runtime_snapshot
    _last_interviewer_runtime_snapshot = dict(snapshot) if snapshot is not None else None


def _snapshot_interviewer_runtime(
    runtime: _InterviewerRuntime,
    *,
    live: bool,
    drained: Optional[bool] = None,
    remaining_after_drain: Optional[int] = None,
) -> dict[str, Any]:
    snapshot = {
        "live": bool(live),
        "raw_queue_drop_count": int(runtime.raw_queue_drop_count),
        "loopback_discontinuity_count": int(runtime.loopback_discontinuity_count),
        "segment_emitted": int(runtime.segment_emitted),
        "segment_dropped": int(runtime.segment_dropped),
        "segment_queue_depth": int(runtime.segment_queue.qsize()),
        "segment_backlog": int(_interviewer_segment_backlog(runtime)),
        "max_observed_segment_queue_depth": int(runtime.max_observed_segment_queue_depth),
        "max_raw_chunk_samples": int(runtime.max_raw_chunk_samples),
    }
    if drained is not None:
        snapshot["drained"] = bool(drained)
        snapshot["drain_timed_out"] = not bool(drained)
    if remaining_after_drain is not None:
        snapshot["remaining_after_drain"] = int(remaining_after_drain)
    return snapshot


def get_interviewer_runtime_snapshot() -> Optional[dict[str, Any]]:
    runtime = _interviewer_runtime
    if runtime is not None:
        return _snapshot_interviewer_runtime(runtime, live=True)
    if _last_interviewer_runtime_snapshot is None:
        return None
    return dict(_last_interviewer_runtime_snapshot)


def _log_interviewer_chunk_gap(
    runtime: _InterviewerRuntime,
    batch_started_mono: float,
    batch_audio_sec: float,
) -> None:
    if runtime.last_chunk_mono is not None:
        expected_next_started = runtime.last_chunk_mono + max(0.0, runtime.last_chunk_audio_sec)
        gap_ms = (batch_started_mono - expected_next_started) * 1000.0
        if gap_ms >= 250:
            _ilog.warning("INTERVIEWER_CHUNK_GAP gap_ms=%.0f", gap_ms)
    runtime.last_chunk_mono = batch_started_mono
    runtime.last_chunk_audio_sec = max(0.0, float(batch_audio_sec or 0.0))


def _refresh_interviewer_raw_drop_count(runtime: _InterviewerRuntime) -> None:
    snapshot_fn = getattr(audio_capture, "capture_stats_snapshot", None)
    if callable(snapshot_fn):
        try:
            capture_stats = snapshot_fn()
        except Exception:
            capture_stats = None
        if isinstance(capture_stats, dict):
            runtime.raw_queue_drop_count = int(
                capture_stats.get("dropped_chunks_count", runtime.raw_queue_drop_count)
            )
            runtime.loopback_discontinuity_count = int(
                capture_stats.get("loopback_discontinuity_count", runtime.loopback_discontinuity_count)
            )
            runtime.max_raw_chunk_samples = int(
                capture_stats.get("max_queue_chunk_samples", runtime.max_raw_chunk_samples)
            )
            return
    dropped = getattr(audio_capture, "dropped_chunks_count", None)
    if dropped is None:
        return
    runtime.raw_queue_drop_count = int(dropped)


def _interviewer_segment_backlog(runtime: _InterviewerRuntime) -> int:
    unfinished = getattr(runtime.segment_queue, "unfinished_tasks", None)
    if unfinished is None:
        return runtime.segment_queue.qsize()
    return max(0, int(unfinished))


def _stt_pending() -> int:
    """还有多少段文本没从 STT 回来（含正在转写的那段）。

    组装器用它判断「静音」是真空闲还是「文本还没到」：豆包单段卡 27s 时，
    音频早就喂完、水位不动，quiet 会虚高到 18s，把完整一句当中途残句丢掉。

    口径固定为「不减 1」：worker 是「取出 → 等转写 → task_done → publish」，
    发布时当前段已经从 unfinished_tasks 里销账了，再减 1 会把「后面还排着
    一段」算成 0。11-18 两场就是这样漏掉的：同一句话被 VAD 切成两段，第一段
    发布时 pending 报 0，静音兜底立刻结算，第二段只能另起一题。
    原先那个 exclude_current 开关正是这个 bug 的入口，已删除——不要再加回来。
    """
    runtime = _interviewer_runtime
    if runtime is None:
        return 0
    return _interviewer_segment_backlog(runtime)


def _discard_segment_stream(segment: Optional["InterviewerSegment"]) -> None:
    """段被丢弃时释放它摘下来的流式会话，别把 ws 连接留到 GC。"""
    task = getattr(segment, "stream_finish_task", None) if segment is not None else None
    if task is not None:
        _close_stream_cache(task.cache)


def _emit_interviewer_segment(
    runtime: _InterviewerRuntime,
    segment: InterviewerSegment,
) -> bool:
    """入队成功返回 True；队列满且重试仍失败返回 False（该段被丢弃）。"""
    try:
        runtime.segment_queue.put_nowait(segment)
        runtime.segment_emitted += 1
        depth = runtime.segment_queue.qsize()
        runtime.max_observed_segment_queue_depth = max(
            runtime.max_observed_segment_queue_depth, depth
        )
        _ilog.info(
            "INTERVIEWER_SEGMENT_EMITTED flush_reason=%s audio_sec=%.2f queue_depth=%d",
            segment.flush_reason,
            segment.audio_sec,
            depth,
        )
        return True
    except queue.Full:
        dropped = None
        try:
            dropped = runtime.segment_queue.get_nowait()
            runtime.segment_queue.task_done()
        except queue.Empty:
            dropped = None
        if dropped is not None:
            runtime.segment_dropped += 1
            _discard_segment_stream(dropped)
        try:
            runtime.segment_queue.put_nowait(segment)
            runtime.segment_emitted += 1
            depth = runtime.segment_queue.qsize()
            runtime.max_observed_segment_queue_depth = max(
                runtime.max_observed_segment_queue_depth, depth
            )
        except queue.Full:
            runtime.segment_dropped += 1
            depth = runtime.segment_queue.qsize()
            _discard_segment_stream(segment)
        _elog.warning(
            "INTERVIEWER_SEGMENT_QUEUE_FULL flush_reason=%s audio_sec=%.2f dropped_total=%d queue_depth=%d",
            segment.flush_reason,
            segment.audio_sec,
            runtime.segment_dropped,
            depth,
        )
        return False


_STREAM_CHUNK_SAMPLES = 9600  # 600ms @16k：流式模型单次增量解码的音频粒度
_STREAM_PARTIAL_BROADCAST_GAP_SEC = 0.6
# 流式失败的冷却基数（指数退避起点）：连续失败才逐次翻倍，封顶见 _STREAM_FAILURE_COOLDOWN_MAX_SEC。
# 旧值 120s 是「一次失败停两分钟」——2026-11-16 那场 9 次失败就把流式停了近 18 分钟，
# 期间 553 段里 509 段退化成离线整段转写（stt p50 2.9s、max 13.7s）。
# 失败的代价本来只是「这一段慢 2s」，惩罚成 120s 是把局部抖动放大成整场降级。
_STREAM_FAILURE_COOLDOWN_SEC = 15.0
_STREAM_FAILURE_COOLDOWN_MAX_SEC = 60.0
# 真语音段流式定稿却拿到空结果（服务端异常/超时且未抛错）的短冷却：
# 退避起点取 3s，等于「下一段立刻重试」——空结果只该让当前段走离线兜底，
# 不该连坐后面几段（旧值 30s × 37 次 = 一场停 18 分钟）。
_STREAM_EMPTY_COOLDOWN_SEC = 3.0
# 段长低于此阈值时，流式定稿拿空不算异常、不进冷却。
# 豆包流式对 1~2s 的碎段本来就几乎必定返回空（实测 1.0s 全空、1.5s 只出半句），
# 而 2026-11-16 那场 541 段里有 64% 落在 1~2s：37 次空结果冷却 × 30s 把流式
# 停了 33% 的时长，形成「段碎→空→冷却→只能离线 blast→更慢→段更碎」的正反馈。
# 空结果本身没有被忽略，仍然退回离线整段转写，只是不再惩罚后续段。
_STREAM_EMPTY_MIN_AUDIO_SEC = 2.0
_interviewer_stream_engine = None
_interviewer_stream_engine_provider = ""
_interviewer_stream_engine_lock = threading.Lock()
_stream_engine_failed_until = 0.0  # 模块级：加载失败冷却（不挂 runtime，避免被新会话实例替换后丢失）
_stream_engine_failed_key: tuple = ()  # 失败时的引擎键：冷却只禁同键引擎，热切 provider 不受牵连


def _interviewer_stream_provider(cfg) -> str:
    """面试官流式 ASR 的 provider；返回空串表示流式不可用。"""
    provider = (getattr(cfg, "stt_provider", "") or "").strip()
    if provider == "funasr":
        return provider
    if provider == "doubao" and (
        (getattr(cfg, "doubao_stt_api_key", "") or "")
        or (getattr(cfg, "doubao_stt_access_token", "") or "")
    ):
        # 只认 api_key/access_token（对齐 DoubaoSTT.is_loaded）：app_id 单独存在
        # 时 X-Api-Access-Key 为空，每段都会建连→错误帧→冷却空转
        return provider
    return ""


def _interviewer_stream_enabled(cfg) -> bool:
    provider = _interviewer_stream_provider(cfg)
    if not provider or not bool(getattr(cfg, "interviewer_streaming_asr", True)):
        return False
    # preload 失败冷却按 engine_key 记录：funasr 未安装预热失败后，用户热切
    # doubao 不该跟着被禁 1 小时（引擎键不同 = 一次全新加载，值得一试）
    if (
        _stream_engine_failed_key
        and _interviewer_stream_engine_key(cfg) == _stream_engine_failed_key
        and time.monotonic() < _stream_engine_failed_until
    ):
        return False
    return True


def _interviewer_stream_engine_key(cfg) -> tuple:
    """流式引擎的重建键：provider 变化或豆包凭证/热词表热更都要重建，
    否则流式链路抱着旧凭证对象，出现"流式旧 key、离线新 key"分裂。"""
    provider = _interviewer_stream_provider(cfg)
    if not provider:
        return ("",)
    if provider == "doubao":
        return (
            provider,
            getattr(cfg, "doubao_stt_api_key", "") or "",
            getattr(cfg, "doubao_stt_access_token", "") or "",
            getattr(cfg, "doubao_stt_resource_id", "") or "",
            getattr(cfg, "doubao_stt_boosting_table_id", "") or "",
        )
    return (provider, getattr(cfg, "funasr_model", "") or "")


#: 正在后台加载的流式引擎键（避免采集线程每个音频块都重复拉起加载线程）
_stream_engine_loading_key = None
#: 本地引擎加载失败冷却（按重建键记录）：FunASR 未安装/模型没下载时，同步重试
#: 没有任何意义，而采集线程每块音频都会走进来——没有冷却就会「每 600ms 新建一个
#: 引擎 + 起一个加载线程」，日志与线程被刷爆。冷却到期后自然重试一次。
_STREAM_ENGINE_LOAD_COOLDOWN_SEC = 120.0
_stream_engine_load_failed_key = None
_stream_engine_load_failed_until = 0.0


def _kick_stream_engine_load_locked(engine, engine_key) -> None:
    """在后台线程加载本地流式引擎，调用方必须持有 _interviewer_stream_engine_lock。

    为什么不在采集线程里同步 load_model：FunASR 首次加载要读 GB 级 paraformer
    权重（未下载时还要下载），而本函数由音频采集路径调用——同步加载期间 VAD 与
    音频入队全部停摆，队列溢出直接丢帧，整段问题都会丢。所以这里只登记「正在
    加载」，立刻返回 None 让调用方本段走离线兜底，加载完的下一段自动接上。

    锁：调用方持锁登记占位键，锁只保护登记/回写状态，不保护 load_model。
    `thread.start()` 只等线程引导完成，不会等 target 里的 load_model，也不会等
    target 去拿同一把锁 → 不存在「启动线程时自己等自己」的死锁。
    """
    global _interviewer_stream_engine, _interviewer_stream_engine_provider
    global _stream_engine_loading_key
    global _stream_engine_load_failed_key, _stream_engine_load_failed_until
    if _stream_engine_loading_key == engine_key:
        return
    _stream_engine_loading_key = engine_key

    def _run():
        global _interviewer_stream_engine, _interviewer_stream_engine_provider
        global _stream_engine_loading_key
        global _stream_engine_load_failed_key, _stream_engine_load_failed_until
        ok = False
        try:
            engine.load_model()
            ok = bool(getattr(engine, "is_loaded", False))
        except Exception as e:  # noqa: BLE001 - 加载失败只降级，不能打断采集
            _elog.error("INTERVIEWER_STREAM_ENGINE_LOAD_FAIL err=%s", str(e)[:160])
        with _interviewer_stream_engine_lock:
            # 只清自己的占位键：加载期间用户可能切了模型/凭证，新键的加载线程
            # 已经登记了新占位键，不能被这次回写抹掉（否则会重复起加载线程）
            if _stream_engine_loading_key == engine_key:
                _stream_engine_loading_key = None
            if not ok:
                _stream_engine_load_failed_key = engine_key
                _stream_engine_load_failed_until = (
                    time.monotonic() + _STREAM_ENGINE_LOAD_COOLDOWN_SEC
                )
                return
            # 以「当前配置」为准：加载期间 provider/模型/凭证被切走时，不要把
            # 旧引擎盖到新引擎上（否则下一块音频又得重建一次）
            if _interviewer_stream_engine_key(get_config()) != engine_key:
                return
            _interviewer_stream_engine = engine
            _interviewer_stream_engine_provider = engine_key

    threading.Thread(
        target=_run, daemon=True, name="assist-stream-engine-load"
    ).start()


def _get_stream_engine(cfg):
    """独立的流式引擎实例（不进 factory 单例池，避免与离线引擎互逐）。

    doubao 用 nostream 接口的流式输入会话（边采边喂、说完负包收全量）；
    重建键（provider/凭证/热词表）变化后重建，避免拿旧凭证或旧协议喂包。
    流式不可用（provider 为空）或本地引擎仍在后台加载时返回 None——
    调用方据此直接走离线兜底，绝不在采集线程上阻塞加载。
    """
    global _interviewer_stream_engine, _interviewer_stream_engine_provider
    engine_key = _interviewer_stream_engine_key(cfg)
    if engine_key == ("",):
        return None
    with _interviewer_stream_engine_lock:
        if (
            _interviewer_stream_engine is not None
            and _interviewer_stream_engine_provider == engine_key
        ):
            return _interviewer_stream_engine
        if engine_key[0] == "doubao":
            from services.stt.engines import DoubaoStreamEngine

            engine = get_stt_engine(provider="doubao")
            _interviewer_stream_engine = DoubaoStreamEngine(engine)
            _interviewer_stream_engine_provider = engine_key
            return _interviewer_stream_engine
        # 本地引擎：加载中或失败冷却中直接走离线，不再构造新实例
        if _stream_engine_loading_key == engine_key:
            return None
        if (
            _stream_engine_load_failed_key == engine_key
            and time.monotonic() < _stream_engine_load_failed_until
        ):
            return None
        from services.stt.engines import FunASRSTT

        engine = FunASRSTT(model_name="paraformer-zh-streaming")
        if getattr(engine, "is_loaded", False):
            _interviewer_stream_engine = engine
            _interviewer_stream_engine_provider = engine_key
            return engine
        # 未加载：交给后台线程，本段返回 None 走离线兜底
        _kick_stream_engine_load_locked(engine, engine_key)
        return None


def _close_stream_cache(cache) -> None:
    """关掉会话型 cache 里的底层连接（FunASR 的纯 dict 缓存没有可关的东西）。"""
    if not isinstance(cache, dict):
        return
    session = cache.get("doubao_session")
    if session is not None:
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass


def _interviewer_stream_reset(runtime) -> None:
    _close_stream_cache(runtime.stream_cache)
    runtime.stream_cache = None
    runtime.stream_cache_created_mono = None
    runtime.stream_buffer = []
    runtime.stream_buffer_samples = 0
    runtime.stream_parts = []
    runtime.stream_last_partial = ""
    runtime.stream_retry_done = False
    runtime.stream_fed_samples = 0


def _stream_chunk_samples(cfg) -> int:
    # 豆包文档建议单包 100~200ms（200ms 最优）；FunASR 流式按 600ms 增量解码
    if _interviewer_stream_provider(cfg) == "doubao":
        return 3200
    return _STREAM_CHUNK_SAMPLES


def _stream_backoff_sec(base: float, streak: int, *, cap: float) -> float:
    """连续失败 streak 次之后的冷却时长：base、2×base、4×base…封顶 cap。

    streak 取「本次之前已经连续失败几次」，所以首次失败拿到的是 base。
    """
    delay = base * float(2 ** max(0, min(int(streak), 6)))
    return min(cap, delay)


def _stream_failure_cooldown_sec(cfg, streak: int = 0) -> float:
    # doubao 是网络调用，失败冷却按次退避（15s 起、封顶 60s）：一次连接抖动
    # 只该让当前段退离线，不该停两分钟；真挂了才会逐次升到上限。
    # funasr 本地推理重试成本≈0，起点更低（10s）。
    base = _STREAM_FAILURE_COOLDOWN_SEC if _interviewer_stream_provider(cfg) == "doubao" else 10.0
    return _stream_backoff_sec(base, streak, cap=_STREAM_FAILURE_COOLDOWN_MAX_SEC)


#: 本地流式引擎（FunASR）的解码锁。定稿移到 worker 之后，采集线程的增量解码
#: 会和 worker 的 is_final 收尾并发进同一个模型对象，而 FunASR 的 generate
#: 不是线程安全的。豆包走网络、每次调用独立会话，不需要这把锁（也不能加：
#: 它的 finish 会阻塞 3~5s，加锁等于把采集线程重新卡回去）。
_stream_local_decode_lock = threading.Lock()

#: 冷却状态（failed_until / fail_streak）的读写锁。转写改为池内并发后，
#: 多段的 finish 会同时落败并改这两个字段，无锁会出现「streak 只加了 1」
#: 或「短退避覆盖长退避」——退避阶梯就失效了。
_stream_state_lock = threading.Lock()


def _stream_decode(engine, audio, cache, *, is_final: bool, cfg) -> str:
    if _interviewer_stream_provider(cfg) == "doubao":
        return engine.transcribe_stream_chunk(audio, cache, is_final=is_final)
    with _stream_local_decode_lock:
        return engine.transcribe_stream_chunk(audio, cache, is_final=is_final)


# ---------------------------------------------------------------------------
# 流式会话预热池
# ---------------------------------------------------------------------------
# 现场建连要付 TLS+WS 握手：11-16 那场 44 个流式段里 28 个后面紧跟
# INTERVIEWER_CHUNK_GAP（265~850ms，最长 8s），就是握手发生在音频采集线程上
# 把 VAD 循环卡住、音频块被丢。段间隔本身有 1.3s 静音，足够在后台握完手，
# 所以把「下一段用的会话」提前建好；取不到就走离线，采集线程永远不阻塞。
_STREAM_POOL_MAX_AGE_SEC = 40.0
# 服务端对空闲会话的容忍线实测约 45s（建连后不发音频，45s 内不收尾）——
# 2026-11-18 三场真实面试对账：放宽到 120s 后池命中 25 次里 10 次 idle>40s
# （max 117s），复用被服务端掐掉的会话引发 14 次连接丢失 + 7 次空结果，
# 流式覆盖率被打回 2%。probe_finished() 挡不住 TOCTOU：probe 时关闭帧未到
# （select 无数据 → 判可用），命中后段进行中连接才断。所以上限必须压在
# 服务端线下：取 40s（45s 留 5s 余量）。代价是候选人作答期 >40s 后下一段
# miss → 内联握手 300~800ms——这个代价远小于复用死会话（整段离线 + 冷却）。
# prewarm 的 stale 摘除重建逻辑保留，让 40s 内的池位尽量保持新鲜。
_stream_pool_lock = threading.Lock()
_stream_pool_ready: deque = deque()
_stream_pool_building = False
_stream_pool_key: tuple = ()


def _stream_pool_drain_locked() -> list:
    """锁内只摘引用、绝不 close：close 可能撞死链路的 socket 超时（秒级），
    而池锁被采集线程的 _stream_pool_take 竞争——持锁做 IO 会把 VAD 一起拖停。"""
    sessions: list = []
    while _stream_pool_ready:
        session, _created = _stream_pool_ready.popleft()
        sessions.append(session)
    return sessions


def _close_sessions(sessions) -> None:
    for session in sessions:
        try:
            session.close()
        except Exception:  # noqa: BLE001
            pass


def _stream_pool_clear() -> None:
    with _stream_pool_lock:
        sessions = _stream_pool_drain_locked()
    _close_sessions(sessions)


def _stream_pool_take(cfg) -> tuple[Any, float] | tuple[None, float]:
    """非阻塞取一个预热好的会话；返回 (session, 建连时刻) 或 (None, 0.0)。"""
    global _stream_pool_key
    key = _interviewer_stream_engine_key(cfg)
    stale: list = []
    hit: Optional[tuple[Any, float]] = None
    with _stream_pool_lock:
        if _stream_pool_key != key:
            # 凭证/热词表/模型换了：池里的会话是按旧配置建的，一律作废
            stale.extend(_stream_pool_drain_locked())
            _stream_pool_key = key
        else:
            while _stream_pool_ready:
                session, created = _stream_pool_ready.popleft()
                if time.monotonic() - created > _STREAM_POOL_MAX_AGE_SEC:
                    stale.append(session)
                    continue
                hit = (session, created)
                break
    _close_sessions(stale)
    return hit if hit is not None else (None, 0.0)


_llm_warmup_lock = threading.Lock()
_llm_warmup_last_mono = 0.0


def _warmup_llm_async(
    min_interval_sec: float = 0.0,
    max_tokens: int = 32,
    with_prompt: bool = False,
) -> None:
    """后台预热答题模型连接，不阻塞开录（失败静默）。

    min_interval_sec > 0 时节流：只在「距上次预热够久」才真发请求。
    用在一段语音结束、STT 正在转写的空档里——连接多半已被服务端按
    keep-alive 超时收掉（题间隔动辄 20~60s），TLS+首包 100~300ms 会原封不动
    加到首 token 上；这段时间正好可以后台握手。

    max_tokens / with_prompt：开录那一发要「真实系统提示 + 32 token 生成」，
    这才把服务端从冷态拉出来（只发 1 token 或不带提示，第一个真实请求
    首 token 仍是 4.0~4.2s）；段入队那一发用 1 且不带提示——它只负责
    保活/握手，真生成会和马上发出的答题请求抢同一个引擎，9K 字符的提示
    也没必要每分钟重复付一次。
    """
    global _llm_warmup_last_mono
    now = time.monotonic()
    with _llm_warmup_lock:
        if min_interval_sec > 0 and now - _llm_warmup_last_mono < min_interval_sec:
            return
        # 不节流的调用（开录预热）也要打时间戳：否则开录那一发刚暖完，
        # 紧接着第一段入队又会立刻再发一次（20s 内第二次握手纯浪费）
        _llm_warmup_last_mono = now
    try:
        from services.llm.streaming import warmup_llm_connection
    except Exception:  # noqa: BLE001
        return
    def _run() -> None:
        prompt = None
        if with_prompt:
            try:
                from core.session import get_session
                from services.llm.prompts import build_system_prompt

                prompt = build_system_prompt(
                    manual_input=False,
                    include_resume=False,
                    job_description=getattr(get_session(), "job_description", "") or "",
                )
            except Exception:  # noqa: BLE001 — 拼提示失败就退化成纯保活探测
                prompt = None
        warmup_llm_connection(max_tokens=max_tokens, system_prompt=prompt)

    threading.Thread(target=_run, name="llm-warmup", daemon=True).start()


def _stream_pool_prewarm(cfg) -> None:
    """后台建一条下一段要用的会话（池里有新鲜会话或正在建就跳过）。

    池里挂着过期会话时不能跳过：stale 占位会让 prewarm 永不刷新、下一段
    take 必然 miss。摘掉 stale 后照常重建，握手仍在后台完成。
    """
    global _stream_pool_building, _stream_pool_key
    if _interviewer_stream_provider(cfg) != "doubao":
        return  # 本地引擎建会话不付握手成本，没必要预热
    key = _interviewer_stream_engine_key(cfg)
    stale: list = []
    with _stream_pool_lock:
        if _stream_pool_building:
            return
        if _stream_pool_key != key:
            stale.extend(_stream_pool_drain_locked())
            _stream_pool_key = key
        else:
            fresh = False
            while _stream_pool_ready:
                session, created = _stream_pool_ready.popleft()
                if time.monotonic() - created > _STREAM_POOL_MAX_AGE_SEC:
                    stale.append(session)
                    continue
                _stream_pool_ready.appendleft((session, created))
                fresh = True
                break
            if fresh:
                return
        _stream_pool_building = True
    _close_sessions(stale)

    def _run() -> None:
        global _stream_pool_building
        session = None
        try:
            engine = _get_stream_engine(cfg)
            new_session = getattr(engine, "new_session", None)
            if new_session is not None:
                session = new_session()
        except Exception as e:  # noqa: BLE001
            _elog.debug("INTERVIEWER_STREAM_PREWARM_FAIL err=%s", str(e)[:120])
        handoff = None
        with _stream_pool_lock:
            _stream_pool_building = False
            if (
                session is not None
                and _stream_pool_key == key
                and not _stream_pool_ready
            ):
                _stream_pool_ready.append((session, time.monotonic()))
                handoff = session
                session = None
        if session is not None:  # 已经过期/换配置：别再留着占连接
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
        if handoff is not None:
            _elog.debug("INTERVIEWER_STREAM_PREWARM_OK")

    threading.Thread(
        target=_run, name="iv-stream-prewarm", daemon=True
    ).start()


def _interviewer_stream_feed(runtime, vad_chunk, cfg) -> None:
    """语音进行中：把 VAD 帧喂给流式解码器，凑满增量粒度解码一次并广播 partial。"""
    if _interviewer_stream_engine is None:
        return  # 引擎未就绪（首次下载中）：本块只走 VAD，绝不阻塞音频循环
    # 计费门控：豆包按音频时长计费，段间静音期喂 200ms 静音包等于把会话
    # （和计费表）一路保活（红队实测推演：40min 场成本 2~3.2x）。能量低于
    # 阈值且离最后一次语音超过 3s 时停止喂入——服务端等包超时自行收尾会话，
    # 下一问开始自然重建，语义无损（段内 <0.8s 的换气停顿不受影响）
    try:
        chunk_energy = float(AudioCapture.compute_energy(np.asarray(vad_chunk, dtype=np.float32)))
    except Exception:  # noqa: BLE001
        chunk_energy = 1.0  # 能量算不出时按有语音处理，宁可多喂不丢音频
    now_mono = time.monotonic()
    has_voice = chunk_energy > float(getattr(cfg, "silence_threshold", 0.01) or 0.01)
    if has_voice:
        runtime.stream_last_speech_mono = now_mono
    elif now_mono - runtime.stream_last_speech_mono > 3.0:
        return
    if runtime.stream_failed_until and time.monotonic() < runtime.stream_failed_until:
        # 冷却中：不解码不建会话，但继续缓冲——若冷却在本段中途过期，段头部
        # 没进过会话，流式只可能覆盖段尾；维持纯缓冲让 finalize 因 cache 为空
        # 走离线整段兜底，绝不产生"段尾文本"顶掉完整离线转写（段首丢失）
        runtime.stream_buffer.append(vad_chunk)
        runtime.stream_buffer_samples += len(vad_chunk)
        return
    if runtime.stream_cache is None:
        if not has_voice and not runtime.stream_buffer:
            # 段后静音（VAD flush 后 1.1~3.0s 那个窗口）：绝不建会话。
            # 一、会话会被解码若干次静音，stream_fed_samples 涨到几千（实测
            #     1.8s 静音 → 28800），段首重试条件 `not stream_fed_samples`
            #     从此恒假，重试机制等于死代码；
            # 二、会话建好后要空转整个候选人作答期（30~60s），早被服务端按
            #     空闲收掉，下一问第一次喂就失败。
            # 会话应当只在本段第一个有声块上创建，建完立刻用。
            # （buffer 非空 = 段已被打断/冷却过期，保持原缓冲语义不新建会话）
            return
        if runtime.stream_buffer:
            # 冷却刚在本段中途过期：同上，本段保持纯缓冲，整段走离线
            runtime.stream_buffer.append(vad_chunk)
            runtime.stream_buffer_samples += len(vad_chunk)
            return
        runtime.stream_cache = {}
        runtime.stream_parts = []
        runtime.stream_last_partial = ""
        # 会话与段一一对应：计数器随之归零，段首重试才对每段都成立
        runtime.stream_fed_samples = 0
        runtime.stream_retry_done = False
        prewarmed, prewarmed_created = _stream_pool_take(cfg)
        if prewarmed is not None and not getattr(
            prewarmed, "probe_finished", lambda: False
        )():
            # 池命中：握手已经在上一段的静音期做完了
            runtime.stream_cache["doubao_session"] = prewarmed
            # 建连时刻必须用真实的：detach 用它判定「段头是否早于会话」，
            # 池里的会话建得比段还早，恒通过（覆盖整段）
            runtime.stream_cache_created_mono = prewarmed_created
            _ilog.info(
                "INTERVIEWER_STREAM_POOL_HIT idle_ms=%.0f",
                (time.monotonic() - prewarmed_created) * 1000,
            )
        else:
            if prewarmed is not None:
                try:
                    prewarmed.close()
                except Exception:  # noqa: BLE001
                    pass
            runtime.stream_cache_created_mono = time.monotonic()
            _ilog.info("INTERVIEWER_STREAM_POOL_MISS handshake=inline")
        # 立刻给下一段预备一条：段间隔有 1.3s 静音，握手 0.3~0.8s 足够
        _stream_pool_prewarm(cfg)
    runtime.stream_buffer.append(vad_chunk)
    runtime.stream_buffer_samples += len(vad_chunk)
    if runtime.stream_buffer_samples < _stream_chunk_samples(cfg):
        return
    audio = np.concatenate(runtime.stream_buffer).astype(np.float32)
    if audio.size and np.abs(audio).max(initial=0.0) > 1.0:
        audio = audio / 32768.0
    runtime.stream_buffer = []
    runtime.stream_buffer_samples = 0
    try:
        engine = _get_stream_engine(cfg)
        if engine is None:
            _interviewer_stream_reset(runtime)
            return
        text = _stream_decode(engine, audio, runtime.stream_cache, is_final=False, cfg=cfg)
    except Exception as e:  # noqa: BLE001
        retried = False
        if not runtime.stream_fed_samples and not runtime.stream_retry_done:
            # 段内第一次喂音频就挂：多数是池里那条会话在候选人作答期间被服务端
            # 静默收掉了（2026-11-20 那场 7 次 FAIL 里 5 次落在段首第一次喂）。
            # 此时还没解出任何文本，音频也还在手上——重开一条会话补喂，本段仍能
            # 走流式。不重试的代价是整段退回离线转写（2~7s），重试只多一次
            # 300~800ms 握手，而且是发生在面试官正在说话的时候。
            runtime.stream_retry_done = True
            runtime.stream_cache = {}
            try:
                text = _stream_decode(
                    engine, audio, runtime.stream_cache, is_final=False, cfg=cfg
                )
                retried = True
                with _stream_state_lock:
                    runtime.stream_fail_streak = 0
                    runtime.stream_failed_until = 0.0
                _elog.info(
                    "INTERVIEWER_STREAM_RETRY_OK audio_sec=%.2f err=%s",
                    audio.size / 16000.0,
                    str(e)[:80],
                )
            except Exception as retry_err:  # noqa: BLE001
                e = retry_err
        if not retried:
            with _stream_state_lock:
                runtime.stream_failed_until = time.monotonic() + _stream_failure_cooldown_sec(
                    cfg, runtime.stream_fail_streak
                )
                runtime.stream_fail_streak += 1
                streak = runtime.stream_fail_streak
            _interviewer_stream_reset(runtime)
            _elog.warning(
                "INTERVIEWER_STREAM_FAIL fallback=offline streak=%d err=%s",
                streak,
                str(e)[:120],
            )
            return
    runtime.stream_fed_samples += int(audio.size)
    if text:
        runtime.stream_parts.append(text)
        # 解码成功 = 流式链路当下可用：两种 streak 都清零，并提前解除冷却——
        # 否则段 A 失败设的冷却会把后续明明可用的段压在离线上直到超时
        with _stream_state_lock:
            runtime.stream_fail_streak = 0
            runtime.stream_empty_streak = 0
            runtime.stream_failed_until = 0.0
    merged = "".join(runtime.stream_parts).strip()
    now = time.monotonic()
    if (
        merged
        and merged != runtime.stream_last_partial
        and now - runtime.stream_last_broadcast_mono >= _STREAM_PARTIAL_BROADCAST_GAP_SEC
    ):
        runtime.stream_last_partial = merged
        runtime.stream_last_broadcast_mono = now
        broadcast({"type": "interviewer_partial", "text": merged})


@dataclass
class _StreamFinishTask:
    """从采集线程摘下来的「流式定稿」任务，交给 ASR worker 线程收尾。

    采集线程只负责摘（不算力、不阻塞），because doubao 的 finish 要等服务端
    回包（正常 300~600ms，失联时 3~5s），同步跑会把 VAD 一起卡住。
    """

    cache: dict
    parts: list
    tail: Any
    tail_audio_sec: float


def _detach_stream_finish(
    runtime,
    flush_reason: str,
    *,
    segment_started_mono: Optional[float] = None,
) -> Optional[_StreamFinishTask]:
    """把当前段已喂入的流式会话整段摘下来；不可用时返回 None（本段走离线）。

    判定与旧同步版完全一致：段类型不对、没有会话、仍在失败冷却、或段头早于
    会话建立（只可能覆盖段尾）都直接放弃流式，交离线整段转写。
    """
    if flush_reason not in ("silence", "max_speech") or runtime.stream_cache is None:
        _interviewer_stream_reset(runtime)
        return None
    if runtime.stream_failed_until and time.monotonic() < runtime.stream_failed_until:
        # 仍在失败冷却中：放弃流式定稿，本段走离线兜底（结果不丢，只是慢）
        _interviewer_stream_reset(runtime)
        return None
    created = runtime.stream_cache_created_mono
    if (
        segment_started_mono is not None
        and created is not None
        and segment_started_mono < created - 0.5
    ):
        # 段头早于会话建立超过 0.5s（流式在段中途才开启/恢复，如热切换/冷却
        # 恢复）：会话只可能覆盖段尾，部分文本不得顶掉完整离线转写。
        # 0.5s 容差盖住 VAD rollover 种子（~0.28s）造成的段起点前移
        _interviewer_stream_reset(runtime)
        return None
    tail = (
        np.concatenate(runtime.stream_buffer).astype(np.float32)
        if runtime.stream_buffer
        else np.zeros(160, dtype=np.float32)
    )
    task = _StreamFinishTask(
        cache=runtime.stream_cache,
        parts=list(runtime.stream_parts),
        tail=tail,
        tail_audio_sec=tail.size / 16000.0,
    )
    # 只清引用、不 close：会话所有权已转移给 worker
    runtime.stream_cache = None
    runtime.stream_cache_created_mono = None
    runtime.stream_buffer = []
    runtime.stream_buffer_samples = 0
    runtime.stream_parts = []
    runtime.stream_last_partial = ""
    # 段内状态必须跟着段结算：这两个字段只在「本段」有意义，留着会让下一段
    # 的段首重试永远不触发（stream_fed_samples 非 0 → 判定「已经喂过」），
    # 重试就只对整场第一段有效。
    runtime.stream_fed_samples = 0
    runtime.stream_retry_done = False
    return task


def _finish_stream_task(
    runtime,
    cfg,
    task: _StreamFinishTask,
    *,
    segment_audio_sec: Optional[float] = None,
    expect_text: bool = True,
) -> str:
    """worker 线程上收尾：喂剩余音频 + is_final，返回定稿文本（调用方负责标点恢复）。

    segment_audio_sec 必须是「整段语音」时长，不是剩余 tail 的长度——tail 每
    600ms 就被解码抽干一次，通常只剩 0~0.6s，拿它跟段长门槛比会让门槛永远
    不成立（2026-11-16 的 37 次空结果冷却就是这么漏掉的）。
    """
    audio = task.tail
    if audio.size and np.abs(audio).max(initial=0.0) > 1.0:
        audio = audio / 32768.0
    audio_sec = task.tail_audio_sec if segment_audio_sec is None else float(segment_audio_sec)
    provider = _interviewer_stream_provider(cfg)
    try:
        engine = _get_stream_engine(cfg)
        if engine is None:
            return ""
        text = _stream_decode(engine, audio, task.cache, is_final=True, cfg=cfg)
    except Exception as e:  # noqa: BLE001
        with _stream_state_lock:
            runtime.stream_failed_until = time.monotonic() + _stream_failure_cooldown_sec(
                cfg, runtime.stream_fail_streak
            )
            runtime.stream_fail_streak += 1
            streak = runtime.stream_fail_streak
        _elog.warning(
            "INTERVIEWER_STREAM_FINALIZE_FAIL fallback=offline streak=%d err=%s",
            streak,
            str(e)[:120],
        )
        return ""
    finally:
        _close_stream_cache(task.cache)
    if text:
        task.parts.append(text)
    final_text = "".join(task.parts).strip()
    if final_text:
        # 定稿成功 = 流式链路当下可用：与 feed 成功路径同口径，两种 streak
        # 都清零并提前解除冷却（失败设的冷却不该压住后续可用的段）
        with _stream_state_lock:
            runtime.stream_fail_streak = 0
            runtime.stream_empty_streak = 0
            runtime.stream_failed_until = 0.0
        return final_text
    if not expect_text:
        return ""
    empty_reason = ""
    if isinstance(task.cache, dict):
        empty_reason = str(task.cache.get("doubao_empty_reason") or "")
    if provider == "doubao" and empty_reason == "server_cut":
        # 段长上限截断：服务端在音频没送完时收尾，本段确实只能走离线（缺尾
        # 不能当完整结果），但这不是链路故障——不进冷却。否则一次 32s 长段
        # 设的冷却会把后面几段本来能走流式的短段全压成离线
        # （2026-11-20 那场 streak 一路涨到 4，24s 冷却，覆盖率只有 16%）。
        _elog.info(
            "INTERVIEWER_STREAM_TRUNCATED fallback=offline audio_sec=%.2f reason=%s",
            audio_sec,
            empty_reason,
        )
    elif provider == "doubao" and audio_sec >= _STREAM_EMPTY_MIN_AUDIO_SEC:
        # 空结果冷却只限 doubao：它的空结果意味着服务端异常。冷却按连续次数
        # 退避（3s 起、封顶 30s），等于「下一段立刻重试」——旧值固定 30s 会让
        # 一次空结果连坐后面十几段。funasr 是本地推理，长段拿空也属召回问题，
        # 不冷却（但下面照样打日志，避免像 11-16 那场一样静默降级无从排查）。
        # streak 用独立的 stream_empty_streak：空结果与网络失败是两类故障
        # （基数 3s vs 15s），混用一个计数器会让彼此的退避阶梯互相污染。
        with _stream_state_lock:
            cooldown = _stream_backoff_sec(
                _STREAM_EMPTY_COOLDOWN_SEC, runtime.stream_empty_streak, cap=30.0
            )
            runtime.stream_failed_until = time.monotonic() + cooldown
            runtime.stream_empty_streak += 1
            streak = runtime.stream_empty_streak
        _elog.warning(
            "INTERVIEWER_STREAM_EMPTY_RESULT fallback=offline cooldown=%.1fs streak=%d audio_sec=%.2f reason=%s",
            cooldown,
            streak,
            audio_sec,
            empty_reason or "unknown",
        )
    else:
        _elog.info(
            "INTERVIEWER_STREAM_EMPTY_NO_PENALTY provider=%s audio_sec=%.2f threshold=%.1fs reason=%s",
            provider or "?",
            audio_sec,
            _STREAM_EMPTY_MIN_AUDIO_SEC,
            empty_reason or "unknown",
        )
    return ""


def _interviewer_stream_finalize(
    runtime,
    cfg,
    flush_reason: str,
    *,
    expect_text: bool = True,
    segment_started_mono: Optional[float] = None,
    segment_audio_sec: Optional[float] = None,
) -> str:
    """同步版定稿（摘 + 收尾一气做完）。

    生产链路（_maybe_build_interviewer_segment）已改成「采集线程只摘、worker
    收尾」，这个函数只留给需要一次性同步结果的调用方与测试。
    """
    task = _detach_stream_finish(
        runtime, flush_reason, segment_started_mono=segment_started_mono
    )
    if task is None:
        return ""
    return _finish_stream_task(
        runtime,
        cfg,
        task,
        segment_audio_sec=segment_audio_sec,
        expect_text=expect_text,
    )


def _maybe_build_interviewer_segment(

    cfg,
    runtime: _InterviewerRuntime,
    session,
    speech_audio,
    *,
    flush_reason: Literal["silence", "max_speech", "pause_flush", "stop_flush"],
    segment_started_mono: float,
    segment_ended_mono: float,
) -> bool:
    if speech_audio is None:
        return False
    min_interviewer_samples = _assist_vad_min_samples(cfg)
    if len(speech_audio) < min_interviewer_samples:
        # 丢弃段也要结算流式状态：否则其已解码文本会串进下一段定稿（审查 P2-2）。
        # 这里只关会话、不发 is_final：本段文本注定被丢弃，为一个噪声段在采集
        # 线程上白等一次服务端回包（300~600ms，失联时 3~5s）没有意义。
        if _interviewer_stream_enabled(cfg):
            _interviewer_stream_reset(runtime)
        return False
    audio_sec = len(speech_audio) / AudioCapture.SAMPLE_RATE
    ended_mono = max(0.0, float(segment_ended_mono))
    started_mono = max(0.0, min(float(segment_started_mono), ended_mono))
    if ended_mono - started_mono + 1e-6 < audio_sec:
        started_mono = max(0.0, ended_mono - audio_sec)
    # 采集线程只把会话摘下来，收尾交给 ASR worker：doubao 的 finish 要等服务端
    # 回包，同步跑会把音频循环卡住（11-16 那场流式段后面 64% 跟着 265~850ms 的
    # INTERVIEWER_CHUNK_GAP）。离线兜底路径本来就在 worker 上，两边行为对齐了。
    stream_finish_task = None
    if _interviewer_stream_enabled(cfg):
        stream_finish_task = _detach_stream_finish(
            runtime, flush_reason, segment_started_mono=started_mono
        )
    else:
        _interviewer_stream_reset(runtime)
    contiguous_with_prev = False
    if (
        flush_reason in ("silence", "max_speech")
        and runtime.last_segment_ended_mono is not None
    ):
        # rollover 种子会让下一段起点略早于上一段终点，容忍小幅负值
        gap_from_prev = started_mono - runtime.last_segment_ended_mono
        contiguous_with_prev = (
            -0.5 <= gap_from_prev <= _INTERVIEWER_CONTIGUOUS_GAP_SEC
        )
    segment = InterviewerSegment(
        audio=speech_audio,
        sample_rate=AudioCapture.SAMPLE_RATE,
        started_mono=started_mono,
        ended_mono=ended_mono,
        audio_sec=audio_sec,
        flush_reason=flush_reason,
        capture_is_loopback=bool(getattr(session, "capture_is_loopback", False)),
        contiguous_with_prev=contiguous_with_prev,
        stream_finish_task=stream_finish_task,
    )
    emitted = _emit_interviewer_segment(runtime, segment)
    # 音频已经到手：语音水位立刻推进（不等 STT、也不看是否入队成功）。
    # 队列积压时这一段会被丢弃，但说话人确实在说话，水位不推进就会被误判成
    # 「已经安静很久」，把正在说的长独白强行切断。
    trailing_silence = (
        max(0.0, float(getattr(cfg, "silence_duration", 0.0) or 0.0))
        if flush_reason == "silence"
        else 0.0
    )
    _note_asr_voice_watermark(ended_mono - trailing_silence)
    if emitted:
        # 只在成功入队后记录段尾时刻：被丢弃的段不算前驱，
        # 否则积压路径上后续段会被误判连贯而额外持有
        runtime.last_segment_ended_mono = ended_mono
        # 这段接下来要走 STT（0.4~2s），正好用来后台把 LLM 连接握热：
        # 题与题之间 20~60s 的空闲足以让服务端收掉 keep-alive 连接，
        # 那 100~300ms 握手成本目前是直接加在首 token 上的
        _warmup_llm_async(min_interval_sec=20.0, max_tokens=1)
    return emitted


def _drain_interviewer_segments(timeout_sec: float) -> tuple[bool, int]:
    runtime = _interviewer_runtime
    if runtime is None:
        return True, 0
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while time.monotonic() < deadline:
        if _interviewer_segment_backlog(runtime) == 0:
            return True, 0
        time.sleep(0.02)
    remaining = _interviewer_segment_backlog(runtime)
    return remaining == 0, remaining


def _interviewer_segment_drain_timeout() -> float:
    return max(
        0.5,
        min(
            30.0,
            float(
                getattr(
                    get_config(),
                    "assist_interviewer_asr_drain_timeout_sec",
                    _interviewer_segment_drain_timeout_sec,
                )
                or _interviewer_segment_drain_timeout_sec
            ),
        ),
    )


def _stop_capture_compat(capture, *, owner: str, clear_queue: bool) -> None:
    try:
        capture.stop(owner=owner, clear_queue=clear_queue)
    except TypeError:
        capture.stop(owner=owner)


def _start_interview_worker_thread_if_needed() -> None:
    global _interview_thread
    if _interview_thread and _interview_thread.is_alive():
        return
    _interview_thread = threading.Thread(target=_interview_worker, daemon=True)
    _interview_thread.start()


def _drain_remaining_interviewer_audio_chunks(
    runtime: _InterviewerRuntime,
    vad: VADBuffer,
    cfg,
    session,
) -> None:
    while True:
        chunks = audio_capture.drain_audio_chunks(timeout=0.0, max_chunks=6)
        if not chunks:
            break
        now = time.monotonic()
        offset_samples = 0
        total_samples = sum(len(chunk) for chunk in chunks)
        batch_end_mono = now
        batch_start_mono = max(0.0, batch_end_mono - (total_samples / AudioCapture.SAMPLE_RATE))
        _log_interviewer_chunk_gap(
            runtime,
            batch_start_mono,
            total_samples / AudioCapture.SAMPLE_RATE,
        )
        for chunk in chunks:
            offset_samples += len(chunk)
            chunk_ended_mono = batch_start_mono + (offset_samples / AudioCapture.SAMPLE_RATE)
            speech_audio = vad.feed(chunk)
            if speech_audio is None:
                if _interviewer_stream_enabled(cfg):
                    _interviewer_stream_feed(runtime, chunk, cfg)
                continue
            if _interviewer_stream_enabled(cfg):
                _interviewer_stream_feed(runtime, chunk, cfg)
            flush_reason = getattr(vad, "last_flush_reason", None) or "silence"
            segment_ended_mono = chunk_ended_mono
            segment_started_mono = max(
                0.0,
                segment_ended_mono - (len(speech_audio) / AudioCapture.SAMPLE_RATE),
            )
            _maybe_build_interviewer_segment(
                cfg,
                runtime,
                session,
                speech_audio,
                flush_reason=(
                    "max_speech"
                    if flush_reason == "max_speech"
                    else "silence"
                ),
                segment_started_mono=segment_started_mono,
                segment_ended_mono=segment_ended_mono,
            )


def _iter_vad_feed_chunks(audio_chunk: np.ndarray):
    frame = max(1, int(_vad_feed_chunk_samples))
    total = len(audio_chunk)
    for start in range(0, total, frame):
        yield audio_chunk[start:start + frame]


# ---------------------------------------------------------------------------
# Generation control
# ---------------------------------------------------------------------------

def _bump_generation():
    global _answer_generation
    with _gen_lock:
        _answer_generation += 1


def _capture_generation() -> int:
    with _gen_lock:
        return _answer_generation


def _reset_answer_state():
    global _pending, _in_flight_tasks, _commit_buffer, _skipped_commit_seqs, _next_commit_seq, _task_session_version, _latest_asr_turn_id, _recent_asr_turn_monos
    with _asr_state_lock:
        with _dispatch_lock:
            _pending.clear()
            _in_flight_tasks.clear()
            _latest_asr_turn_id = 0
            _recent_asr_turn_monos = []
            _task_session_version += 1
            next_commit_seq = _next_submit_seq
        _reset_asr_merge_buffer_locked()
        _reset_pending_asr_group_locked()
        # 新链路状态也要清：assembler 的 _open 与语音水位不属于 merge/pending，
        # 不清的话 /clear、取消、截图答题之后仍会把清除前的半句当成新题提交。
        _utterance_assembler.reset()
        _reset_asr_voice_watermark()
    # commit 相关操作单独处理
    with _commit_lock:
        _commit_buffer.clear()
        _skipped_commit_seqs.clear()
        _next_commit_seq = next_commit_seq


def cancel_answer_work(reset_session_data: bool = False):
    _bump_generation()
    _reset_answer_state()
    if reset_session_data:
        with conversation_lock:
            reset_session()


def init_background_workers():
    global _knowledge_worker
    if _knowledge_worker is None:
        _knowledge_worker = BoundedTaskWorker(
            "assist.knowledge_worker",
            _save_knowledge_record,
            maxsize=64,
        )
    _knowledge_worker.start()


def shutdown_background_workers():
    global _knowledge_worker
    if _knowledge_worker is None:
        return
    _knowledge_worker.stop()


def _submit_knowledge_record(
    question: str,
    answer: str,
    qa_id: str = "",
    candidate_answer: str = "",
) -> bool:
    worker = _knowledge_worker
    if worker is None:
        _save_knowledge_record("save", question, answer, qa_id, candidate_answer)
        return True
    return worker.submit("save", question, answer, qa_id, candidate_answer)


def _submit_candidate_knowledge_update(qa_id: str, candidate_answer: str) -> bool:
    if not (qa_id or "").strip() or not (candidate_answer or "").strip():
        return False
    worker = _knowledge_worker
    if worker is None:
        _save_knowledge_record("candidate_update", qa_id, candidate_answer)
        return True
    return worker.submit("candidate_update", qa_id, candidate_answer)


# ---------------------------------------------------------------------------
# Model dispatch
# ---------------------------------------------------------------------------

def _key_ok(m) -> bool:
    return key_ok(m)


def _model_eligible(i: int, m, need_vision: bool) -> bool:
    return scheduler_model_eligible(i, m, need_vision, get_model_health)


def _prompt_mode_for_task(source: str, manual_input: bool, written_exam: bool = False):
    return answer_prompt_mode_for_task(source, manual_input, written_exam=written_exam)


def _priority_model_index(cfg) -> int:
    return scheduler_priority_model_index(cfg)


def _dispatch_model_order(cfg) -> list[int]:
    return scheduler_dispatch_model_order(cfg)


def _dispatch_snapshot_locked() -> tuple[set[int], int]:
    return scheduler_dispatch_snapshot(_in_flight_tasks, _latest_asr_turn_id)


def _physical_busy_models_locked() -> set[int]:
    return scheduler_physical_busy_models(_in_flight_tasks)


def _drain_commit_queue_locked():
    global _next_commit_seq
    _next_commit_seq = drain_commit_queue(
        _commit_buffer,
        _skipped_commit_seqs,
        _next_commit_seq,
    )


def _mark_seq_skipped(seq: int):
    with _commit_lock:
        if seq < _next_commit_seq:
            return
        _skipped_commit_seqs.add(seq)
        _drain_commit_queue_locked()


def _answer_work_idle() -> bool:
    with _dispatch_lock:
        pending = bool(_pending)
        in_flight = bool(_in_flight_tasks)
    with _commit_lock:
        commits = bool(_commit_buffer)
    return not pending and not in_flight and not commits


def _wait_for_answer_work_idle(timeout_sec: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while time.monotonic() < deadline:
        if _answer_work_idle():
            return True
        time.sleep(0.05)
    return _answer_work_idle()


def _begin_asr_turn() -> int:
    global _latest_asr_turn_id
    cfg = get_config()
    with _dispatch_lock:
        _latest_asr_turn_id, skipped = scheduler_begin_asr_turn(
            _pending,
            _latest_asr_turn_id,
            # 新 turn 一到，未派发的旧 ASR 就过期了，和槽位无关；
            # 是否允许打断只看配置开关。
            interrupt_pending_asr=asr_interrupt_running(cfg),
        )
        turn_id = _latest_asr_turn_id
    for seq in skipped:
        _mark_seq_skipped(seq)
    return turn_id


def pick_model_index(
    task: TaskPayload,
    busy: set[int],
    avoid_models: Optional[set[int]] = None,
) -> Optional[int]:
    return scheduler_pick_model_index(
        task,
        busy,
        get_config(),
        get_model_health,
        avoid_models=avoid_models,
    )


def _max_parallel_slots() -> int:
    return scheduler_max_parallel_slots(get_config(), get_model_health)


def _should_interrupt_stale_asr(cfg=None) -> bool:
    """新问题进来时，是否中止还在流的旧 ASR 答案。

    同一模型可以并发之后，旧题不再占新题的位置，提前中止只是白丢一个已经付了
    算力的答案。所以只在槽位真的用满时才掐最旧的。
    """
    cfg = cfg or get_config()
    if not asr_interrupt_running(cfg):
        return False
    slots = scheduler_max_parallel_slots(cfg, get_model_health)
    if slots <= 0:
        return False
    # 调用方（aborted 回调 / 调度循环）可能已持有 _dispatch_lock，
    # 这里只读 dict 长度，不再取锁，避免重入死锁。
    return len(_in_flight_tasks) >= slots


def _schedule_dispatch(delay_sec: float) -> None:
    """安排一次延后派发（同一时间只保留一个定时器）。

    为什么需要这个而不是每题一个 Timer：带 `dispatch_after_mono` 的任务进队后，
    若定时器比 `dispatch_after_mono` 略微提前醒来，`claim_next_dispatch` 会判
    「还没到派发时间」返回空，而**没有任何人再重试** —— 这条题就留在 _pending 里
    直到下一题进队才被顺带带走。表现就是"面试官问了 7 句，只答了 4 句"
    （上游 fork 的真实日志：ASR_QUESTION 有、ANSWER_START 没有）。
    这里三重保险：进队时 +30ms 缓冲、claim 不到时按最早到期任务补一次、
    定时器去重避免堆叠。
    """
    global _dispatch_timer_obj
    with _dispatch_timer_lock:
        existing = _dispatch_timer_obj
        if existing is not None and existing.is_alive():
            return
        timer = threading.Timer(max(0.02, float(delay_sec)), _try_dispatch)
        timer.daemon = True
        _dispatch_timer_obj = timer
    timer.start()


def submit_answer_task(task: TaskPayload) -> bool:
    global _next_submit_seq
    # 停止后防线：daemon ASR 线程可能在 drain 超时后继续 publish→组题提交，
    # 不拦的话停止后还会广播新答案（幽灵答题）。旗标在 stop 收尾
    # （cancel_answer_work）之后才置位——之前的常规 confirm 路与 force flush
    # 都是合法提交（停止前最后一问要出答案）；start 时解除。
    # 只拦 ASR 来源——手动/笔试/截屏提交不受影响
    if _asr_submit_blocked and str((_task_meta(task) or {}).get("origin") or "") == "asr":
        _ilog.info("ASR_SUBMIT_SUPPRESSED_AFTER_STOP q=%r", str(task[0])[:80])
        return False
    if pick_model_index(task, set()) is None:
        broadcast(
            {
                "type": "error",
                "message": "\u6ca1\u6709\u53ef\u7528\u7684\u7b54\u9898\u6a21\u578b\uff1a\u8bf7\u81f3\u5c11\u542f\u7528\u4e00\u4e2a\u5df2\u914d\u7f6e API Key \u7684\u6a21\u578b\uff08\u8bc6\u56fe\u9898\u9700\u8bc6\u56fe\u6a21\u578b\uff09\u3002",
            }
        )
        return False
    with _dispatch_lock:
        seq = _next_submit_seq
        _next_submit_seq += 1
        tv = _task_session_version
        _pending.append((task, seq, tv))
        delay = max(0.0, float(_task_meta(task).get("dispatch_after_mono", 0.0) or 0.0) - time.monotonic())
    if delay > 0:
        # +30ms 缓冲：Timer 提前醒来 / 两个时钟有微差时，不会刚好卡在派发点之前。
        _schedule_dispatch(delay + 0.03)
    _try_dispatch()
    return True


# ---------------------------------------------------------------------------
# ASR question group handling
# ---------------------------------------------------------------------------

def _flush_asr_question_group_now(cfg, session) -> None:
    with _asr_state_lock:
        _asr_state.flush_question_group_now(cfg, session)


def _try_flush_asr_question_group(cfg, session, now_mono: float, force: bool = False) -> None:
    with _asr_state_lock:
        _asr_state.try_flush_question_group(cfg, session, now_mono, force)


def _handle_auto_detect_asr_text(cfg, session, pub: str, source: str, now_mono: float) -> None:
    with _asr_state_lock:
        _asr_state.handle_auto_detect_asr_text(cfg, session, pub, source, now_mono)


def _append_late_asr_constraint_tail(text: str, source: str, now_mono: float) -> bool:
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    with _dispatch_lock:
        for idx in range(len(_pending) - 1, -1, -1):
            task, seq, session_version = _pending[idx]
            question, image, manual_input, task_source, meta = task
            if not _is_asr_task(task) or task_source != source:
                continue
            grace_until = float(meta.get("asr_tail_grace_until_mono", 0.0) or 0.0)
            if grace_until and now_mono > grace_until:
                continue
            utterances = [str(item).strip() for item in (meta.get("utterances") or []) if str(item).strip()]
            if not utterances:
                utterances = [str(question or "").strip()]
            if cleaned in utterances:
                return True
            utterances.append(cleaned)
            updated_question = build_asr_question_group_text(utterances) or f"{question}\n{cleaned}".strip()
            updated_meta = {**meta, "utterances": utterances, "late_constraint_tail": True}
            _pending[idx] = (
                (updated_question, image, manual_input, task_source, updated_meta),
                seq,
                session_version,
            )
            _ilog.info(
                "ASR_LATE_CONSTRAINT_MERGED seq=%d text=%r question=%r",
                seq,
                cleaned[:80],
                updated_question[:150],
            )
            return True
    return False


# ---------------------------------------------------------------------------
# ASR merge buffer
# ---------------------------------------------------------------------------

def _flush_asr_merge_buffer_now(cfg, session) -> None:
    with _asr_state_lock:
        _asr_state.flush_merge_buffer_now(cfg, session)


def _try_flush_asr_merge_buffer(cfg, session, now_mono: float, force: bool = False) -> None:
    with _asr_state_lock:
        _asr_state.try_flush_merge_buffer(cfg, session, now_mono, force)


def _append_transcription_fragment(
    cfg,
    session,
    pub: str,
    now_mono: float,
    force_flush_tail: bool = False,
    contiguous: bool = False,
    seg_started_mono: Optional[float] = None,
    seg_ended_mono: Optional[float] = None,
) -> None:
    if _utterance_assembler_enabled(cfg):
        _push_utterance(
            cfg,
            session,
            pub,
            now_mono,
            seg_started_mono=seg_started_mono,
            seg_ended_mono=seg_ended_mono,
        )
        return
    with _asr_state_lock:
        _asr_state.append_transcription_fragment(cfg, session, pub, now_mono, force_flush_tail, contiguous)


def _push_utterance(
    cfg,
    session,
    pub: str,
    now_mono: float,
    *,
    seg_started_mono: Optional[float],
    seg_ended_mono: Optional[float],
) -> None:
    """新链路入口：转写实时广播，判题交给话语组装器。"""
    source = (
        "conversation_loopback"
        if getattr(session, "capture_is_loopback", False)
        else "conversation_mic"
    )
    session.add_transcription(pub)
    broadcast({"type": "transcription", "text": pub})
    if not getattr(cfg, "auto_detect", False):
        return
    end = float(seg_ended_mono) if seg_ended_mono else float(now_mono)
    start = float(seg_started_mono) if seg_started_mono else end
    if end <= 0:
        end = float(now_mono)
    if start <= 0 or start > end:
        start = max(0.0, end - 1.0)
    # VAD 段的音频含尾部静音（VAD 触发 flush 时静音已累积 silence_duration），
    # 语音真正结束得更早；扣掉后 quiet/voice 才是真实语音时间，
    # close_silence=1.2s 才真的代表「句末静音 1.2 秒」。
    silence_tail = max(0.0, float(getattr(cfg, "silence_duration", 0.0) or 0.0))
    voice_end = end - silence_tail
    if voice_end > start:
        end = voice_end
    with _asr_state_lock:
        events = _utterance_assembler.push(
            cfg,
            text=pub,
            source=source,
            seg_start_mono=start,
            seg_end_mono=end,
            now_mono=now_mono,
            water_mono=_current_asr_voice_watermark(),
            voice_active=_is_asr_voice_active(),
            stt_pending=_stt_pending(),
        )
    for event in events:
        _handle_utterance_event(cfg, session, event)


def _note_utterance_voice_only(cfg, session, seg_started_mono, seg_ended_mono) -> None:
    """STT 返回空文本的段：只推进语音时间轴，不产出问题。"""
    if not _utterance_assembler_enabled(cfg):
        return
    end = float(seg_ended_mono or 0.0)
    start = float(seg_started_mono or 0.0)
    if end <= 0:
        return
    if start <= 0 or start > end:
        start = max(0.0, end - 1.0)
    silence_tail = max(0.0, float(getattr(cfg, "silence_duration", 0.0) or 0.0))
    if end - silence_tail > start:
        end = end - silence_tail
    water = _current_asr_voice_watermark()
    voice_active = _is_asr_voice_active()
    with _asr_state_lock:
        events = _utterance_assembler.note_voice(
            cfg,
            seg_start_mono=start,
            seg_end_mono=end,
            water_mono=water,
            voice_active=voice_active,
            stt_pending=_stt_pending(),
        )
    for event in events:
        _handle_utterance_event(cfg, session, event)


def _handle_utterance_event(cfg, session, event) -> None:
    # statement 也提交：面试官大量提问是陈述式的（「我看你这块 QPS 不高」），
    # 丢掉等于当场漏题。下游按 meta["utterance_is_statement"] 换提示词。
    if event is None or event.kind not in ("question", "statement"):
        return
    with _asr_state_lock:
        _asr_state.submit_utterance(
            cfg,
            session,
            text=event.text,
            parts=event.parts,
            source=event.source,
            has_question_mark=event.has_question_mark,
            incomplete=event.incomplete,
            reason=event.reason,
            voice_sec=event.voice_sec,
            quiet_sec=event.quiet_sec,
            is_statement=event.kind == "statement",
        )


def _try_flush_utterance(cfg, session, now_mono: float, force: bool = False) -> None:
    if not _utterance_assembler_enabled(cfg):
        return
    water = _current_asr_voice_watermark()
    voice_active = _is_asr_voice_active()
    with _asr_state_lock:
        events = (
            _utterance_assembler.flush(cfg, now_mono)
            if force
            else _utterance_assembler.tick(
                cfg, now_mono, water, voice_active, _stt_pending()
            )
        )
    for event in events:
        _handle_utterance_event(cfg, session, event)


# ---------------------------------------------------------------------------
# Dispatch / worker
# ---------------------------------------------------------------------------

# 「没有可用模型」不是一次性事件，也不会自己恢复派发：健康状态只由
# /models/health 探针写入，运行期失败标记靠 TTL 自动过期——两者都不经过这里。
# 只广播不重试的话，题会一直躺在 pending 里，直到下一次有新的 submit 才被看见。
# 所以这里挂一个后台重试计时器：pending 还有题就定时重探一次（模型恢复后自动
# 派出去），pending 空了就不再续，不会长期空转。
_DISPATCH_UNAVAILABLE_RETRY_SEC = 20.0
_dispatch_retry_lock = threading.Lock()
_dispatch_retry_timer: Optional[threading.Timer] = None
_dispatch_unavailable_notified = False


def _fire_dispatch_retry() -> None:
    """计时器到点：先摘掉自己再重探，否则新一轮判断会看到「自己还活着」而不续挂。"""
    global _dispatch_retry_timer
    with _dispatch_retry_lock:
        _dispatch_retry_timer = None
    _try_dispatch()


def _notify_dispatch_unavailable(pending_count: int) -> None:
    """同一个「无可用模型」周期只播一次错，但持续为 pending 安排恢复探测。"""
    global _dispatch_retry_timer, _dispatch_unavailable_notified
    with _dispatch_retry_lock:
        newly = not _dispatch_unavailable_notified
        _dispatch_unavailable_notified = True
        if not (_dispatch_retry_timer and _dispatch_retry_timer.is_alive()):
            timer = threading.Timer(_DISPATCH_UNAVAILABLE_RETRY_SEC, _fire_dispatch_retry)
            timer.daemon = True
            _dispatch_retry_timer = timer
            timer.start()
    if newly:
        _elog.error("DISPATCH_NO_ELIGIBLE_MODEL pending=%d retry_in=%.0fs", pending_count, _DISPATCH_UNAVAILABLE_RETRY_SEC)
        broadcast({
            "type": "error",
            "message": "没有可用的答题模型，请检查模型配置后重试",
        })


def _try_dispatch():
    global _dispatch_unavailable_notified
    while True:
        # Keep model selection and the model object passed to the worker tied
        # to one immutable configuration snapshot. Settings updates replace
        # the global config while a worker may still be waiting to start.
        cfg = get_config()

        def _pick_from_snapshot(
            task: TaskPayload,
            busy: set[int],
            avoid_models: Optional[set[int]] = None,
            cfg_snapshot=cfg,
        ) -> Optional[int]:
            return scheduler_pick_model_index(
                task,
                busy,
                cfg_snapshot,
                get_model_health,
                avoid_models=avoid_models,
            )

        # 只取一次时钟：认领和下面的「补定时器」用同一个时间点，
        # 避免多一次 monotonic 调用把注入的时钟序列提前耗尽（测试依赖）。
        dispatch_now_mono = time.monotonic()
        with _dispatch_lock:
            step = claim_next_dispatch(
                _pending,
                _in_flight_tasks,
                _latest_asr_turn_id,
                scheduler_max_parallel_slots(cfg, get_model_health),
                _pick_from_snapshot,
                interrupt_stale_asr=_should_interrupt_stale_asr(cfg),
                now_mono=dispatch_now_mono,
            )
            model_cfg_snapshot = None
            config_snapshot = None
            if step.claim is not None:
                selected_idx = step.claim.model_idx
                if 0 <= selected_idx < len(cfg.models):
                    # Keep model selection and every prompt/generation option
                    # tied to the same immutable configuration generation.
                    # update_config() replaces the global object while a
                    # worker may be queued; copying only the model used to
                    # let written-exam/KB/token settings drift underneath it.
                    config_snapshot = copy.deepcopy(cfg)
                    model_cfg_snapshot = copy.deepcopy(config_snapshot.models[selected_idx])
        if step.skipped_seq is not None:
            _mark_seq_skipped(step.skipped_seq)
            continue
        if step.claim is None:
            # 只有 pending 里真的压着题时才报错/重试：worker 收尾时也会走这里，
            # 没有题还弹「没有可用模型」纯属噪音。
            if getattr(step, "unavailable", False) and _pending:
                # 槽位 -1 表示「一个可用模型都没有」，与「槽位已满」必须区分：
                # 前者要立刻告诉用户，否则题进来后只进 pending、永远不出答案。
                _notify_dispatch_unavailable(len(_pending))
            elif _pending:
                # 兜底重排：有题还没到派发时间（定时器提前醒/丢失），按最早到期补一次。
                waits = [
                    float(_task_meta(pending_task).get("dispatch_after_mono", 0.0) or 0.0)
                    - dispatch_now_mono
                    for pending_task, _seq, _ver in _pending
                ]
                future = [wait for wait in waits if wait > 0]
                if future:
                    _schedule_dispatch(min(future) + 0.05)
            return
        with _dispatch_retry_lock:
            # 派发成功：下一个「无可用模型」周期可以重新播错
            _dispatch_unavailable_notified = False
        threading.Thread(
            target=_run_answer_worker,
            args=(
                step.claim.task,
                step.claim.seq,
                step.claim.model_idx,
                step.claim.session_version,
                model_cfg_snapshot,
                config_snapshot,
            ),
            daemon=True,
        ).start()


def _run_answer_worker(
    task: TaskPayload,
    seq: int,
    model_idx: int,
    sess_v: int,
    model_cfg_snapshot=None,
    config_snapshot=None,
):
    try:
        _process_question_parallel(
            task,
            seq,
            model_idx,
            sess_v,
            model_cfg_snapshot,
            config_snapshot,
        )
    finally:
        with _dispatch_lock:
            _in_flight_tasks.pop(seq, None)
        _try_dispatch()


def _flush_commit(seq: int, apply_fn: Callable[[], None]):
    with _commit_lock:
        if seq < _next_commit_seq:
            return
        _commit_buffer[seq] = apply_fn
        _drain_commit_queue_locked()


# ---------------------------------------------------------------------------
# Interview loop
# ---------------------------------------------------------------------------

# PortAudio device indices are 0-based. Never reuse 0 as "unset".
_UNSET_DEVICE_ID = -1


def _device_is_loopback(device_id: Optional[int]) -> bool:
    if device_id is None:
        return False
    for d in AudioCapture.list_devices():
        if d["id"] == device_id:
            return bool(d["is_loopback"])
    return False


def _normalize_stored_device_id(value: Any, *, fallback: int = _UNSET_DEVICE_ID) -> int:
    """Coerce session/API device ids; negative or invalid → unset sentinel."""
    if value is None:
        return fallback
    try:
        device_id = int(value)
    except (TypeError, ValueError):
        return fallback
    return device_id if device_id >= 0 else fallback


def _is_valid_device_id(value: Any) -> bool:
    try:
        return value is not None and int(value) >= 0
    except (TypeError, ValueError):
        return False


def start_nonblocking(device_id: Optional[int] = None, candidate_mic_device_id: Optional[int] = None):
    global _interview_thread, _candidate_thread
    # 开录前先兜底清掉上一场的残留，但本场 JD 要留着——用户是开录前粘贴的
    stop_interview_loop(clear_job_description=False)
    _set_last_interviewer_runtime_snapshot(None)
    _stop_event.clear()
    global _asr_submit_blocked
    _asr_submit_blocked = False
    _pause_event.clear()
    _candidate_flush_event.clear()

    session = get_session()
    capture_is_loopback = bool(getattr(session, "capture_is_loopback", False))
    review_candidate_device_id: Optional[int] = None

    if device_id is not None:
        capture_is_loopback = _device_is_loopback(device_id)

        audio_capture.start(device_id, owner="assist")

        with conversation_lock:
            session.last_device_id = int(device_id)
            session.capture_is_loopback = capture_is_loopback
        _ilog.info("INTERVIEW_START device=%s loopback=%s", device_id, capture_is_loopback)
    else:
        with conversation_lock:
            session.last_device_id = _UNSET_DEVICE_ID
            session.last_candidate_mic_device_id = _UNSET_DEVICE_ID
            session.capture_is_loopback = False
        _ilog.info("INTERVIEW_START no_device (written_exam_mode)")

    with conversation_lock:
        session.is_recording = True
        session.is_paused = False
        # 新一场面试独立起算：清空上一场残留的 qa，否则新面试第一题会被
        # classify_followup 拿上一场最后一题当 prev_question 误判成追问
        session.qa_pairs.clear()
        # 只清 qa 会漏掉对话历史/滚动摘要——上一场的最后一轮会经 asr_compact
        # 注入新面试第一题（跨会话上下文泄漏），这里一并清空
        if hasattr(session, "conversation_history"):
            session.conversation_history.clear()
        if hasattr(session, "system_summary"):
            session.system_summary = ""
    if device_id is not None and _interviewer_stream_enabled(get_config()):
        # written_exam（no_device）没有音频 worker：funasr 流式引擎 preload
        # 会白加载 paraformer-streaming（首次还下载），与笔试引擎挤内存
        def _preload_stream_engine():
            try:
                if _get_stream_engine(get_config()) is None:
                    return  # 预热途中 provider 被切成不支持流式：静默放弃
                if _interviewer_stream_provider(get_config()) != "doubao":
                    # 豆包 enable_punc 自带标点，定稿不过 ct-punc，无需预热
                    from services.stt import restore_punctuation

                    restore_punctuation("标点预热")
                _ilog.info("INTERVIEWER_STREAM_ENGINE_READY")
            except Exception as e:  # noqa: BLE001
                global _stream_engine_failed_until, _stream_engine_failed_key
                _stream_engine_failed_key = _interviewer_stream_engine_key(get_config())
                _stream_engine_failed_until = time.monotonic() + 3600.0
                _elog.warning("INTERVIEWER_STREAM_ENGINE_UNAVAILABLE fallback=offline key=%s: %s", str(_stream_engine_failed_key)[:80], str(e)[:160])

        threading.Thread(target=_preload_stream_engine, daemon=True).start()

    broadcast({"type": "recording", "value": True})
    broadcast({"type": "paused", "value": False})

    if device_id is not None:
        _start_interview_worker_thread_if_needed()

    cfg = get_config()
    if (
        device_id is not None
        and candidate_mic_device_id is not None
        and bool(getattr(cfg, "candidate_asr_enabled", False))
        and int(candidate_mic_device_id) != int(device_id)
    ):
        try:
            _candidate_audio_capture.start(
                int(candidate_mic_device_id),
                owner="assist-candidate",
                mic_compatibility_mode=bool(getattr(cfg, "candidate_mic_compatibility_mode", True)),
            )
            with conversation_lock:
                session.last_candidate_mic_device_id = int(candidate_mic_device_id)
            _candidate_thread = threading.Thread(target=_candidate_worker, daemon=True)
            _candidate_thread.start()
            review_candidate_device_id = int(candidate_mic_device_id)
            _ilog.info("CANDIDATE_ASR_START device=%s", candidate_mic_device_id)
        except Exception as exc:
            with conversation_lock:
                session.last_candidate_mic_device_id = _UNSET_DEVICE_ID
            _elog.warning("CANDIDATE_ASR_START_FAIL device=%s err=%s", candidate_mic_device_id, exc)
            broadcast({
                "type": "candidate_asr_status",
                "loaded": False,
                "loading": False,
                "provider": "off",
                "error": str(exc)[:160],
                "reason": "mic_unavailable",
                "safe_degraded": True,
            })
    elif device_id is not None:
        with conversation_lock:
            session.last_candidate_mic_device_id = _UNSET_DEVICE_ID
        reason = "disabled" if not bool(getattr(cfg, "candidate_asr_enabled", False)) else "missing_or_same_device"
        broadcast({"type": "candidate_asr_status", "loaded": False, "loading": False, "provider": "off", "reason": reason})

    # 创建 review session（如果满足条件）
    review_integration.on_assist_start(
        interviewer_device_id=device_id,
        candidate_device_id=review_candidate_device_id,
        candidate_asr_enabled=bool(getattr(cfg, "candidate_asr_enabled", False)),
        written_exam_mode=bool(getattr(cfg, "written_exam_mode", False)),
    )


def stop_interview_loop(*, clear_job_description: bool = True):
    """停止采集与各路 worker。

    clear_job_description：岗位 JD 是会话级临时数据，正常「结束面试」要清掉，
    但开录前会先调用本函数做兜底清理（start_nonblocking），此时 JD 正是用户
    刚粘贴、这场面试要用的内容，清掉等于白填。所以开录路径传 False。
    """
    global _interview_thread, _interviewer_asr_thread, _candidate_thread, _flush_thread
    _stop_event.set()
    _pause_event.clear()
    _candidate_flush_event.set()
    _stop_capture_compat(audio_capture, owner="assist", clear_queue=False)
    _stop_capture_compat(_candidate_audio_capture, owner="assist-candidate", clear_queue=True)
    session = get_session()
    runtime = _interviewer_runtime
    runtime_snapshot: Optional[dict[str, Any]] = None

    current_thread = threading.current_thread()
    worker_was_running = bool(
        _interview_thread and _interview_thread.is_alive() and _interview_thread is not current_thread
    )
    if worker_was_running:
        _interview_thread.join(timeout=5)
    # join 超时后 worker 可能仍在收尾（残留块 flush + 尾段入队）
    worker_still_running = worker_was_running and bool(_interview_thread and _interview_thread.is_alive())
    _interview_thread = None
    if runtime is not None:
        try:
            _refresh_interviewer_raw_drop_count(runtime)
            if not worker_still_running:
                # worker 已退场（其 finally 会自行 set drain_event），这里只兜底。
                # worker 仍在收尾时提前 set：ASR 线程见 backlog==0 抢先退出，
                # worker 尾部随后入队的 stop_flush 段变孤儿（尾段语音静默丢失）
                runtime.drain_event.set()
            drain_timeout_sec = _interviewer_segment_drain_timeout()
            drained, remaining = _drain_interviewer_segments(drain_timeout_sec)
            if _interviewer_asr_thread and _interviewer_asr_thread.is_alive() and _interviewer_asr_thread is not current_thread:
                _interviewer_asr_thread.join(timeout=drain_timeout_sec)
                drained = _interviewer_segment_backlog(runtime) == 0
                remaining = _interviewer_segment_backlog(runtime)
            _ilog.info(
                "INTERVIEWER_ASR_DRAIN drained=%s remaining=%d segment_emitted=%d segment_dropped=%d raw_queue_drop_count=%d loopback_discontinuity_count=%d max_raw_chunk_samples=%d max_segment_queue_depth=%d",
                drained,
                remaining,
                runtime.segment_emitted,
                runtime.segment_dropped,
                runtime.raw_queue_drop_count,
                runtime.loopback_discontinuity_count,
                runtime.max_raw_chunk_samples,
                runtime.max_observed_segment_queue_depth,
            )
            if not drained:
                _elog.warning("INTERVIEWER_ASR_DRAIN_TIMEOUT remaining=%d", remaining)
            runtime_snapshot = _snapshot_interviewer_runtime(
                runtime,
                live=False,
                drained=drained,
                remaining_after_drain=remaining,
            )
        except Exception:
            _elog.error("interviewer ASR drain failed", exc_info=True)
        if runtime_snapshot is None:
            runtime_snapshot = _snapshot_interviewer_runtime(runtime, live=False)
        _set_last_interviewer_runtime_snapshot(runtime_snapshot)
    if _interviewer_asr_thread and _interviewer_asr_thread.is_alive() and _interviewer_asr_thread is not current_thread:
        _interviewer_asr_thread.join(timeout=0.2)
    _interviewer_asr_thread = None
    if _flush_thread and _flush_thread.is_alive() and _flush_thread is not current_thread:
        _flush_thread.join(timeout=1)
    _flush_thread = None
    if _candidate_thread and _candidate_thread.is_alive() and _candidate_thread is not current_thread:
        _candidate_thread.join(timeout=5)
    _candidate_thread = None

    try:
        final_cfg = get_config()
        if _utterance_assembler_enabled(final_cfg):
            _try_flush_utterance(final_cfg, session, time.monotonic(), True)
        else:
            _try_flush_asr_merge_buffer(
                final_cfg, session, time.monotonic(), True
            )
            _try_flush_asr_question_group(
                final_cfg, session, time.monotonic(), True
            )
    except Exception:
        _elog.debug("final ASR flush during stop skipped", exc_info=True)

    wait_sec = float(getattr(get_config(), "assist_stop_answer_wait_sec", 3.0))
    if wait_sec > 0 and not _wait_for_answer_work_idle(min(wait_sec, 20.0)):
        _elog.warning("ANSWER_STOP_WAIT_TIMEOUT pending/inflight work will be cancelled")
    cancel_answer_work(reset_session_data=False)
    # 幽灵答题闸：答案工作已确认收尾，此后任何 ASR 来源的提交都来自
    # drain 超时后存活的 daemon 线程（start 时解除）。必须在 cancel 之后
    # 置位——之前的常规 confirm 路与 force flush 是合法提交
    global _asr_submit_blocked
    _asr_submit_blocked = True

    # 结束 review session（如果存在）。必须在音频 worker 最后 flush、候选人 ASR final、
    # 以及可等待的答案 commit 之后执行，否则关闭应用时复盘会漏掉末尾问题。
    review_integration.on_assist_stop(session)

    with conversation_lock:
        session.is_recording = False
        session.is_paused = False
        if hasattr(session, "close_candidate_answer_window"):
            session.close_candidate_answer_window()
        if len(session.transcription_history) > 30:
            session.transcription_history = session.transcription_history[-30:]
        if hasattr(session, "candidate_transcription_history") and len(session.candidate_transcription_history) > 30:
            session.candidate_transcription_history = session.candidate_transcription_history[-30:]
    broadcast({"type": "recording", "value": False})
    broadcast({"type": "paused", "value": False})
    _candidate_flush_event.clear()
    _set_interviewer_runtime(None)
    # 岗位 JD 是会话级临时数据：面试结束即清除，下一场不能带着上一场的岗位要求，
    # 前端也据此把输入框收掉（stop 之后 qa_pairs 非空 + 未录音 = 面试已结束）。
    # 开录路径不清（clear_job_description=False）：那份 JD 是这场要用的。
    if clear_job_description:
        if getattr(session, "job_description", ""):
            # 清空之前先留档：这一场用过的 JD 之后要能在「历史 JD」里一键填回。
            # 历史库写失败不能影响收尾，所以整段吞异常并只记日志。
            try:
                from services.storage import jd_history

                jd_history.remember_jd(session.job_description)
            except Exception:  # noqa: BLE001 - 留档失败不该阻断 stop
                _ilog.warning("JD_HISTORY_SAVE_FAILED", exc_info=True)
            session.set_job_description("")
        broadcast({"type": "job_description", "value": ""})
    # 预热池里的会话是空闲连接：不主动关就会一直挂到服务端等包超时/GC
    _stream_pool_clear()
    gc.collect()
    _ilog.info("INTERVIEW_STOP qa_count=%d", len(session.qa_pairs))


def pause_interview():
    _pause_event.set()
    _candidate_flush_event.set()
    _stop_capture_compat(audio_capture, owner="assist", clear_queue=False)
    _stop_capture_compat(_candidate_audio_capture, owner="assist-candidate", clear_queue=False)
    session = get_session()
    with conversation_lock:
        session.is_paused = True
    broadcast({"type": "paused", "value": True})


def unpause_interview(device_id: Optional[int] = None, candidate_mic_device_id: Optional[int] = None):
    global _interview_thread, _candidate_thread
    session = get_session()
    cfg = get_config()
    written_exam = bool(getattr(cfg, "written_exam_mode", False))
    if written_exam:
        # A written exam has no audio workers. Ignore stale device IDs from a
        # previous interview and requests from older clients.
        device_id = None
        candidate_mic_device_id = None
    capture_is_loopback = bool(getattr(session, "capture_is_loopback", False))
    last_id = (
        _UNSET_DEVICE_ID
        if written_exam
        else _normalize_stored_device_id(getattr(session, "last_device_id", _UNSET_DEVICE_ID))
    )
    next_device_id = last_id
    if device_id is not None:
        next_device_id = int(device_id)
        capture_is_loopback = _device_is_loopback(next_device_id)
    # Mirror candidate resume: prefer last_device_id when the worker/capture died.
    # Valid capture targets are PortAudio indices >= 0 (including device 0).
    should_resume_interviewer = bool(
        not written_exam
        and _is_valid_device_id(next_device_id)
        and (
            device_id is not None
            or _is_valid_device_id(last_id)
            or (_interview_thread and _interview_thread.is_alive())
            or bool(getattr(audio_capture, "is_running", False))
        )
    )
    if should_resume_interviewer:
        audio_capture.start(next_device_id, owner="assist")
        _start_interview_worker_thread_if_needed()
    last_candidate_id = (
        _UNSET_DEVICE_ID
        if written_exam
        else _normalize_stored_device_id(
            getattr(session, "last_candidate_mic_device_id", _UNSET_DEVICE_ID)
        )
    )
    next_candidate_id = last_candidate_id
    should_resume_candidate = bool(
        candidate_mic_device_id is not None
        or _is_valid_device_id(last_candidate_id)
        or (_candidate_thread and _candidate_thread.is_alive())
        or bool(getattr(_candidate_audio_capture, "is_running", False))
    )
    if candidate_mic_device_id is not None:
        next_candidate_id = int(candidate_mic_device_id)
    candidate_enabled = bool(getattr(cfg, "candidate_asr_enabled", False))
    candidate_device_valid = bool(
        _is_valid_device_id(next_candidate_id)
        and candidate_enabled
        and int(next_candidate_id) != int(next_device_id)
    )
    if (
        should_resume_candidate
        and candidate_device_valid
    ):
        try:
            _candidate_audio_capture.start(
                next_candidate_id,
                owner="assist-candidate",
                mic_compatibility_mode=bool(getattr(cfg, "candidate_mic_compatibility_mode", True)),
            )
            if not _candidate_thread or not _candidate_thread.is_alive():
                _candidate_thread = threading.Thread(target=_candidate_worker, daemon=True)
                _candidate_thread.start()
        except Exception as exc:
            next_candidate_id = _UNSET_DEVICE_ID
            _elog.warning("CANDIDATE_ASR_RESUME_FAIL err=%s", exc)
            broadcast({
                "type": "candidate_asr_status",
                "loaded": False,
                "loading": False,
                "provider": "off",
                "error": str(exc)[:160],
                "reason": "mic_unavailable",
                "safe_degraded": True,
            })
    elif _is_valid_device_id(next_candidate_id) and not candidate_device_valid:
        reason = "disabled" if not candidate_enabled else "missing_or_same_device"
        next_candidate_id = _UNSET_DEVICE_ID
        if should_resume_candidate or candidate_mic_device_id is not None:
            broadcast({
                "type": "candidate_asr_status",
                "loaded": False,
                "loading": False,
                "provider": "off",
                "reason": reason,
            })
    _candidate_flush_event.clear()
    _pause_event.clear()
    with conversation_lock:
        session.last_device_id = (
            _UNSET_DEVICE_ID if written_exam else _normalize_stored_device_id(next_device_id)
        )
        session.last_candidate_mic_device_id = (
            _UNSET_DEVICE_ID if written_exam else _normalize_stored_device_id(next_candidate_id)
        )
        session.capture_is_loopback = False if written_exam else capture_is_loopback
        session.is_paused = False
    broadcast({"type": "paused", "value": False})


def is_paused() -> bool:
    return _pause_event.is_set()


# H4: 独立 flush worker 线程，避免阻塞音频采集主循环
def _flush_worker():
    """独立线程处理 ASR buffer flush，避免阻塞音频采集"""
    while not _flush_stop_event.is_set():
        try:
            flush_signal = _flush_queue.get(timeout=0.1)
            if flush_signal:
                cfg, session, now = flush_signal
                if _utterance_assembler_enabled(cfg):
                    _try_flush_utterance(cfg, session, now, False)
                else:
                    _try_flush_asr_merge_buffer(cfg, session, now, False)
                    _try_flush_asr_question_group(cfg, session, now, False)
        except queue.Empty:
            continue
        except Exception as e:
            _elog.error("flush_worker error: %s", e, exc_info=True)


# ---------------------------------------------------------------------------
# 离线整段转写：长段分块并行
# ---------------------------------------------------------------------------
# doubao blast 的耗时与音频长度近似线性（11-20 实测 26s→5.9s、32s→6.7s），
# 而这一段的耗时整段压在「面试官停下 → 我们请求模型」的关键路径上。
# 段与段之间 iv-asr 线程池已经并发，但单个 30s 长段只能一个请求。把长段在
# 能量低谷切成 2~3 块并行转写，切点落在停顿上、按序拼接即可，切点选不出
# 明显低谷时（连续说话）宁可整段转，绝不在词中间硬切。
_OFFLINE_SPLIT_MIN_AUDIO_SEC = 10.0  # 受「每块 ≥5s」约束，8~10s 段实际不会切
_OFFLINE_SPLIT_MAX_PARTS = 3
_OFFLINE_SPLIT_MIN_PART_SEC = 5.0
# 段级并发（3）× 块级并发叠加会放大到 9 个在飞的 blast，豆包侧有并发上限；
# 用信号量把同时在飞的离线请求压住，多出来的排队（仍快于串行整段）
_OFFLINE_BLAST_MAX_INFLIGHT = 4
_offline_semaphore = threading.Semaphore(_OFFLINE_BLAST_MAX_INFLIGHT)
_offline_split_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=_OFFLINE_BLAST_MAX_INFLIGHT, thread_name_prefix="iv-asr-split"
)


def _offline_split_offsets(audio, sample_rate: int, parts: int) -> list[int]:
    """在能量低谷给长段找切点；返回采样点偏移（parts-1 个，找不到就少给）。"""
    total = int(len(audio))
    win = max(1, int(sample_rate * 0.05))  # 50ms 一帧
    frames = total // win
    if frames < 8 or parts < 2:
        return []
    block = np.asarray(audio[: frames * win], dtype=np.float32).reshape(frames, win)
    rms = np.sqrt(np.mean(block ** 2, axis=1))
    span = max(1, int(2.0 / 0.05))  # 目标点 ±2s 内挑最安静的一帧
    offsets: list[int] = []
    for k in range(1, parts):
        target = int(frames * k / parts)
        lo = max(1, target - span)
        hi = min(frames - 1, target + span)
        if hi <= lo:
            continue
        local = rms[lo:hi]
        idx = lo + int(np.argmin(local))
        # 只有明显低谷才切：连续说话里硬切会把词劈成两半
        median = float(np.median(local)) or 1.0
        if float(rms[idx]) > 0.35 * median:
            continue
        offset = idx * win
        left_edge = offsets[-1] if offsets else 0
        if offset - left_edge < _OFFLINE_SPLIT_MIN_PART_SEC * sample_rate:
            continue
        if total - offset < _OFFLINE_SPLIT_MIN_PART_SEC * sample_rate:
            continue
        offsets.append(offset)
    return offsets


def _transcribe_interviewer_offline(audio, sample_rate: int) -> str:
    """离线整段转写（长段分块并行）；任何一块失败/为空就退回整段，绝不丢内容。"""
    cfg = get_config()
    audio_sec = len(audio) / sample_rate if sample_rate else 0.0

    def _blast(chunk) -> str:
        with _offline_semaphore:
            return transcribe_with_fallback(
                chunk,
                sample_rate,
                position=cfg.position,
                language=cfg.language,
                scope="interviewer",
                fallback_on_empty_remote=True,
            )

    parts = min(
        _OFFLINE_SPLIT_MAX_PARTS,
        max(1, int(audio_sec // _OFFLINE_SPLIT_MIN_PART_SEC)),
    )
    offsets = (
        _offline_split_offsets(audio, sample_rate, parts)
        if audio_sec >= _OFFLINE_SPLIT_MIN_AUDIO_SEC and parts > 1
        else []
    )
    if not offsets:
        return _blast(audio)
    bounds = [0, *offsets, len(audio)]
    chunks = [audio[bounds[i] : bounds[i + 1]] for i in range(len(bounds) - 1)]
    futures = [_offline_split_pool.submit(_blast, chunk) for chunk in chunks]
    try:
        texts = [f.result() for f in futures]
    except Exception as e:  # noqa: BLE001
        _elog.warning(
            "INTERVIEWER_ASR_SPLIT_FAIL parts=%d err=%s fallback=whole",
            len(chunks),
            str(e)[:120],
        )
        return _blast(audio)
    if any(not (t or "").strip() for t in texts):
        # 空块意味着切点吃掉了内容：整段重转，正确性优先于这 1~3s
        _elog.info(
            "INTERVIEWER_ASR_SPLIT_EMPTY parts=%d audio_sec=%.1f fallback=whole",
            len(chunks),
            audio_sec,
        )
        return _blast(audio)
    _ilog.info(
        "INTERVIEWER_ASR_SPLIT parts=%d audio_sec=%.1f cut_at=%s",
        len(chunks),
        audio_sec,
        ",".join(f"{o / sample_rate:.1f}s" for o in offsets),
    )
    return "".join(texts)


def _transcribe_interviewer_segment(
    runtime: "_InterviewerRuntime", segment: InterviewerSegment
) -> tuple[str, tuple[float, float, float, bool]]:
    """单段转写（纯计算，可并发）：返回 (text, stats)。

    这里不发布、不碰 session：顺序性由 worker 的「按入队顺序消费 future」
    保证，组句器/话题状态因此仍然只被单线程访问。
    """
    cfg = get_config()
    queue_delay_ms = max(0.0, (time.monotonic() - segment.ended_mono) * 1000.0)
    t0 = time.monotonic()
    stream_text = getattr(segment, "stream_final_text", "") or ""
    stream_ms = 0.0
    stream_finish = getattr(segment, "stream_finish_task", None)
    if not stream_text and stream_finish is not None:
        # 流式收尾（采集线程已把整段音频喂进会话，这里只发 is_final 取文本）。
        # 放在 worker 侧跑：失联时 finish 会阻塞 3~5s，绝不能再卡住采集循环。
        stream_t0 = time.monotonic()
        stream_text = (
            _finish_stream_task(
                runtime,
                cfg,
                stream_finish,
                segment_audio_sec=segment.audio_sec,
            )
            or ""
        )
        stream_ms = (time.monotonic() - stream_t0) * 1000
    if stream_text:
        # 流式定稿：跳过离线整段转写。豆包 enable_punc 已带标点，
        # 直接过；FunASR 流式模型不挂 ct-punc，仍需补标点
        if _interviewer_stream_provider(cfg) == "doubao":
            text = stream_text
        else:
            text = restore_punctuation(stream_text)
    else:
        text = _transcribe_interviewer_offline(segment.audio, segment.sample_rate)
        # 离线整段同样补标点：funasr 的 punc_model 在短段/降级路径上常常
        # 不生效（实测 paraformer 输出整句无句读）。没有句号/问号，
        # question_closure 只能判 incomplete 或 statement —— 陈述句会被
        # 并进下一题（一题多问）；问句则只能等 force_silence 兜底。
        # 门槛 10 字：十个字以内即使没句读也不会把两句并题，没必要为
        # 它付一次 punc 推理（也让只喂短文本的测试不必加载标点模型）。
        if text and looks_missing_sentence_punct(text, 10):
            text = restore_punctuation(text)
    text = postprocess_interview_transcription(text)
    stt_ms = (time.monotonic() - t0) * 1000
    return text, (queue_delay_ms, stt_ms, stream_ms, bool(stream_text))


def _prepare_interviewer_publish(
    segment: InterviewerSegment,
    text: str,
    stats: tuple[float, float, float, bool],
) -> str:
    """打段级日志并清洗成可发布文本；返回空串表示这段没有可用内容。"""
    queue_delay_ms, stt_ms, stream_ms, used_stream = stats
    current_cfg = get_config()
    pub = transcription_for_publish(
        text,
        getattr(current_cfg, "transcription_min_sig_chars", 2),
    )
    _ilog.info(
        "INTERVIEWER_ASR_SEGMENT path=%s flush_reason=%s queue_delay_ms=%.0f raw=%.1fs stt=%.0fms stream_ms=%.0fms ratio=%.2f publish_chars=%d",
        "stream" if used_stream else "offline",
        segment.flush_reason,
        queue_delay_ms,
        segment.audio_sec,
        stt_ms,
        stream_ms,
        (stt_ms / 1000.0 / segment.audio_sec) if segment.audio_sec > 0 else 0.0,
        len(pub) if pub else 0,
    )
    if not pub:
        return ""
    _ilog.info("ASR publish=%r", pub[:120])
    if (
        getattr(current_cfg, "stt_provider", "") in ("funasr", "doubao")
        and looks_missing_sentence_punct(pub)
    ):
        _ilog.warning(
            "ASR_PUNCT_SUSPECT provider=%s chars=%d text=%r",
            getattr(current_cfg, "stt_provider", "?"),
            len(pub),
            pub[:80],
        )
    return pub


# 同一批 STT 结果里相邻两段常常只差几毫秒到几百毫秒就发布（实测 3ms /
# 116ms / 187ms / 217ms）。逐段发布时第一段一进组装器就被「文本迟到」的
# 静音兜底立刻结算，紧接着的第二段只能另起一题——这是 11-18 两场里 4 次
# 「一题拆两题」的直接成因。所以发布前先并批：语音间隔在换句阈值以内的
# 相邻段合成一次 push，组装器看到的始终是完整一句。
_PUBLISH_BATCH_MAX_SEGMENTS = 4


def _take_publish_batch(pending: deque, cfg) -> list:
    """取出队首 + 紧随其后、语音上相邻且**已经转写完成**的段。

    只吃已完成的：为了合并干等会拖慢正常链路，而同批段本来就在毫秒级到齐。
    还没转写完的那段不并批也不丢，留在队列里由下一轮处理；此时组装器靠
    「后面还排着段」自己就不会提前结算（见 _stt_pending）。
    """
    batch = [pending.popleft()]
    try:
        split_gap = max(
            0.3,
            min(3.0, float(getattr(cfg, "assist_utterance_split_gap_sec", 1.2))),
        )
    except (TypeError, ValueError):
        split_gap = 1.2
    while pending and len(batch) < _PUBLISH_BATCH_MAX_SEGMENTS:
        prev_segment = batch[-1][0]
        next_segment, next_future = pending[0]
        gap = float(getattr(next_segment, "started_mono", 0.0) or 0.0) - float(
            getattr(prev_segment, "ended_mono", 0.0) or 0.0
        )
        # gap 为负是 VAD preroll 的正常重叠（<= 0.3s）；重叠更多说明时间轴
        # 异常或两段本就平行，不并批。
        if gap > split_gap or gap < -0.3:
            break
        if not next_future.done():
            break
        batch.append(pending.popleft())
    return batch


def _publish_interviewer_batch(session, batch: list) -> None:
    """把一批相邻段合成一次 push（单段时行为与逐段发布完全一致）。"""
    current_cfg = get_config()
    ready: list[tuple[str, InterviewerSegment]] = []
    for segment, text, stats in batch:
        pub = _prepare_interviewer_publish(segment, text, stats)
        if pub:
            ready.append((pub, segment))
        else:
            _note_utterance_voice_only(
                current_cfg,
                session,
                float(getattr(segment, "started_mono", 0.0) or 0.0),
                float(getattr(segment, "ended_mono", 0.0) or 0.0),
            )
    if not ready:
        return
    if len(ready) == 1:
        pub, segment = ready[0]
        _append_transcription_fragment(
            current_cfg,
            session,
            pub,
            time.monotonic(),
            False,
            contiguous=bool(getattr(segment, "contiguous_with_prev", False)),
            seg_started_mono=float(getattr(segment, "started_mono", 0.0) or 0.0),
            seg_ended_mono=float(getattr(segment, "ended_mono", 0.0) or 0.0),
        )
        return
    merged = join_transcription_fragments([pub for pub, _ in ready])
    _ilog.info(
        "ASR_PUBLISH_BATCH segments=%d merged_chars=%d text=%r",
        len(ready),
        len(merged),
        merged[:120],
    )
    _append_transcription_fragment(
        current_cfg,
        session,
        merged,
        time.monotonic(),
        False,
        contiguous=True,
        seg_started_mono=float(getattr(ready[0][1], "started_mono", 0.0) or 0.0),
        seg_ended_mono=float(getattr(ready[-1][1], "ended_mono", 0.0) or 0.0),
    )


def _interviewer_asr_worker(runtime: _InterviewerRuntime, session, cfg) -> None:
    """段队列消费者：转写并发、发布串行。

    11-16 那场 509 个离线段由单个 worker 串行转写（stt p50 2.9s / p90 9s），
    队列积压 p90 16s —— 段与段之间本无依赖，串行纯粹在攒延迟。这里把转写
    丢进线程池并发跑，发布仍按入队顺序逐段做：组句器与话题状态是非线程安全
    的单线程模型，乱序发布会把句子拼错、把两问并成一问。
    """
    concurrency = max(1, int(getattr(cfg, "interviewer_asr_concurrency", 3) or 3))
    pool = concurrent.futures.ThreadPoolExecutor(
        max_workers=concurrency, thread_name_prefix="iv-asr"
    )
    pending: deque = deque()
    transcribing_on = False  # 广播状态：只在翻转时发，避免空闲期 10Hz 重复 False
    try:
        while True:
            if runtime is not _interviewer_runtime:
                break  # 会话已换代：遗孤线程立即退场（发布侧身份闸已拦，双保险）
            # 先尽量把池灌满，让网络转写相互重叠
            while len(pending) < concurrency:
                try:
                    segment = runtime.segment_queue.get_nowait()
                except queue.Empty:
                    break
                if runtime is not _interviewer_runtime:
                    # 会话已换代/停止（stop 会把全局置 None）：本线程是上一场
                    # 遗孤，它 publish 的任何文本都不得进入转写/组题。
                    _discard_segment_stream(segment)
                    runtime.segment_queue.task_done()
                    continue
                pending.append(
                    (
                        segment,
                        pool.submit(
                            _transcribe_interviewer_segment, runtime, segment
                        ),
                    )
                )
            if pending:
                batch = _take_publish_batch(pending, cfg)
                results: list[tuple] = []
                for segment, future in batch:
                    text, stats = "", (0.0, 0.0, 0.0, False)
                    try:
                        text, stats = future.result()
                    except Exception as e:  # noqa: BLE001
                        _elog.error(
                            "interviewer ASR segment error: %s", e, exc_info=True
                        )
                    finally:
                        runtime.segment_queue.task_done()
                    results.append((segment, text, stats))
                if runtime is _interviewer_runtime:
                    _publish_interviewer_batch(session, results)
                continue
            if runtime.drain_event.is_set() and _interviewer_segment_backlog(runtime) == 0:
                break
            try:
                segment = runtime.segment_queue.get(timeout=0.1)
            except queue.Empty:
                if transcribing_on:
                    broadcast({"type": "transcribing", "value": False})
                    transcribing_on = False
                continue
            if runtime is not _interviewer_runtime:
                _discard_segment_stream(segment)
                runtime.segment_queue.task_done()
                continue
            if not transcribing_on:
                broadcast({"type": "transcribing", "value": True})
                transcribing_on = True
            pending.append(
                (
                    segment,
                    pool.submit(_transcribe_interviewer_segment, runtime, segment),
                )
            )
    finally:
        pool.shutdown(wait=True)
        # shutdown 等到的只是已提交的 future；队列里还没 get 的段不会再被消费
        # （本线程已决定退场），它们携带的流式会话（stream_finish_task.cache）
        # 不释放会悬到 GC——换代/停止超时后的残留段就在这里兜底
        while True:
            try:
                orphan = runtime.segment_queue.get_nowait()
            except queue.Empty:
                break
            _discard_segment_stream(orphan)
            runtime.segment_queue.task_done()
        broadcast({"type": "transcribing", "value": False})


def _interview_worker():
    cfg = get_config()
    engine = get_stt_engine()
    # 每次开新会话都用全新 runtime：上次异常退出遗留的 last_chunk_mono 会把
    # 跨会话的间隔当成音频空洞，打出 gap_ms=几千万 的假警报（日志已多次出现）。
    runtime = _new_interviewer_runtime()
    old_runtime = _interviewer_runtime
    if old_runtime is not None:
        # 换 runtime 前结算旧的：上一场若在段中被杀，cache 里的 doubao ws
        # 没人 close 会悬到 GC；reset 顺带清缓冲
        _interviewer_stream_reset(old_runtime)
    _set_interviewer_runtime(runtime)

    if not engine.is_loaded:
        broadcast({"type": "stt_status", "loaded": False, "loading": True, "provider": getattr(cfg, "stt_provider", "whisper")})
        try:
            engine.load_model()
        except Exception as e:
            broadcast({"type": "error", "message": f"Whisper \u6a21\u578b\u52a0\u8f7d\u5931\u8d25: {e}"})
            broadcast({"type": "recording", "value": False})
            with conversation_lock:
                get_session().is_recording = False
            return
    broadcast({"type": "stt_status", "loaded": bool(engine.is_loaded), "loading": False, "provider": getattr(cfg, "stt_provider", "whisper")})

    vad = VADBuffer(
        sample_rate=AudioCapture.SAMPLE_RATE,
        silence_threshold=getattr(cfg, "silence_threshold", 0.01),
        silence_duration=getattr(cfg, "silence_duration", 1.2),
        max_speech_duration=getattr(cfg, "assist_vad_max_speech_sec", 18.0),
        min_speech_duration=getattr(cfg, "assist_vad_min_speech_sec", 0.3),
        preroll_duration=_interviewer_vad_preroll_sec,
        rollover_duration=_interviewer_vad_rollover_sec,
        adaptive_threshold=getattr(cfg, "assist_vad_adaptive", True),
        noise_margin_db=getattr(cfg, "assist_vad_noise_margin_db", 6.0),
    )
    session = get_session()
    _reset_asr_merge_buffer()
    _reset_pending_asr_group()
    # 首段也能吃到预热：握手 500ms（实测）在开录这一刻就在后台做掉，
    # 不用等到面试官开口才付这笔钱
    _stream_pool_prewarm(cfg)
    # 答题模型连接同理：首题 first_token 7094ms 里绝大部分是建连与冷启动，
    # 开录就暖一发最小请求，面试官开口时已经是热连接。
    _warmup_llm_async(with_prompt=True)
    pause_flushed = False

    # gc.collect() 之前直接放在主 ASR 循环里 (每 60s 同步执行),
    # 大堆下单次 50~500ms, 期间无法读音频可能丢块。改成独立 daemon 线程,
    # 主循环零阻塞; 线程靠 _stop_event 退出, 与 worker 生命周期对齐。
    _gc_stop = threading.Event()

    def _gc_periodic_worker() -> None:
        while not _gc_stop.wait(60.0):
            try:
                gc.collect()
            except Exception:
                pass

    _gc_thread = threading.Thread(
        target=_gc_periodic_worker, daemon=True, name="assist-gc"
    )
    _gc_thread.start()

    # H4: 启动独立 flush 线程
    global _flush_thread
    _flush_thread = threading.Thread(
        target=_flush_worker, daemon=True, name="assist-flush"
    )
    _flush_stop_event.clear()
    # 清掉上一场残留的 flush 信号：stop 后旧 flush 线程可能没来得及退，
    # start 把 _flush_stop_event.clear() 等于把它复活，消费 stale 信号会把
    # 新会话刚缓冲的 merge/组题提前冲掉（拆题）
    while True:
        try:
            _flush_queue.get_nowait()
        except queue.Empty:
            break
    _flush_thread.start()

    global _interviewer_asr_thread
    # asr_thread 局部快照：finally 的 join 必须落在本 worker 自己创建的线程上。
    # join 全局变量在换代竞态下会 join 到新会话的 ASR 线程（stop 已把全局置
    # None、新 worker 又写了新值），误等最多 1.5s 且语义错。
    asr_thread = threading.Thread(
        target=_interviewer_asr_worker,
        args=(runtime, session, cfg),
        daemon=True,
        name="assist-interviewer-asr",
    )
    _interviewer_asr_thread = asr_thread
    asr_thread.start()

    try:
        while not _stop_event.is_set():
            if runtime is not _interviewer_runtime:
                # 会话已换代（stop 后 start）：本 worker 是上一场遗孤，立即退场，
                # 不再与新 worker 抢 audio_capture、不再建流式会话计费
                break
            if _pause_event.is_set():
                # 暂停后采集侧不再更新 is_speaking，残留的 True 会让 quiet 恒为 0，
                # 话语永不闭合；先落下标记，下面这次 flush 才能正常结算。
                _set_asr_voice_active(False)
                if not pause_flushed:
                    _refresh_interviewer_raw_drop_count(runtime)
                    _drain_remaining_interviewer_audio_chunks(runtime, vad, cfg, session)
                    remaining = vad.flush()
                    if remaining is not None:
                        remaining_end_mono = time.monotonic()
                        _maybe_build_interviewer_segment(
                            cfg,
                            runtime,
                            session,
                            remaining,
                            flush_reason="pause_flush",
                            segment_started_mono=max(
                                0.0,
                                remaining_end_mono - (len(remaining) / AudioCapture.SAMPLE_RATE),
                            ),
                            segment_ended_mono=remaining_end_mono,
                        )
                    pause_flushed = True
                now = time.monotonic()
                try:
                    _flush_queue.put_nowait((get_config(), session, now))
                except queue.Full:
                    pass
                time.sleep(0.1)
                continue
            pause_flushed = False
            if not audio_capture.is_running:
                _elog.error("Interview worker: audio capture stopped unexpectedly, exiting loop")
                broadcast({"type": "error", "message": "音频采集异常中断，面试录音已停止"})
                break
            now = time.monotonic()
            _refresh_interviewer_raw_drop_count(runtime)
            # H4: 将 flush 逻辑移到独立线程，避免阻塞音频采集
            try:
                _flush_queue.put_nowait((get_config(), session, now))
            except queue.Full:
                pass  # 如果队列满，跳过本次 flush

            chunks = audio_capture.drain_audio_chunks(timeout=0.1, max_chunks=6)
            if not chunks:
                time.sleep(0.05)
                continue
            # 每批刷新 config 快照：设置页热切换 provider 后，流式 gate/引擎
            # 判定必须跟着走，否则采集线程拿启动时的旧 cfg 冻结旧链路，
            # 与 ASR worker 的 fresh cfg 判定错配（标点分支错乱）
            cfg = get_config()
            energy = AudioCapture.compute_energy(np.concatenate(chunks))
            broadcast({"type": "audio_level", "value": round(energy, 4)})

            offset_samples = 0
            total_samples = sum(len(chunk) for chunk in chunks)
            batch_end_mono = now
            batch_start_mono = max(0.0, batch_end_mono - (total_samples / AudioCapture.SAMPLE_RATE))
            _log_interviewer_chunk_gap(
                runtime,
                batch_start_mono,
                total_samples / AudioCapture.SAMPLE_RATE,
            )
            for chunk in chunks:
                for vad_chunk in _iter_vad_feed_chunks(chunk):
                    offset_samples += len(vad_chunk)
                    sub_ended_mono = batch_start_mono + (offset_samples / AudioCapture.SAMPLE_RATE)
                    speech_audio = vad.feed(vad_chunk)
                    # 说话过程中逐块推进语音水位（扣掉已累积的尾部静音）：
                    # VAD 段可能长达 20s，只在「段结束入队」时推进水位，
                    # 长句中途水位会停住，被判成「安静很久」而腰斩。
                    if getattr(vad, "has_pending_audio", False):
                        _note_asr_voice_watermark(
                            sub_ended_mono
                            - float(getattr(vad, "trailing_silence_sec", 0.0) or 0.0)
                        )
                    if speech_audio is None:
                        if _interviewer_stream_enabled(cfg):
                            _interviewer_stream_feed(runtime, vad_chunk, cfg)
                        continue
                    if _interviewer_stream_enabled(cfg):
                        _interviewer_stream_feed(runtime, vad_chunk, cfg)
                    flush_reason = getattr(vad, "last_flush_reason", None) or "silence"
                    _energy = getattr(vad, "last_segment_energy", None) or {}
                    if _energy:
                        # 阈值校准依据：speech_rms_min 与 silence_rms_max 应该被
                        # silence_threshold 分开；若两者贴着阈值或 silence_rms_max
                        # 明显偏大，说明阈值把轻声说话切成了静音（=段被切碎）
                        _sr_min = _energy.get("speech_rms_min")
                        _sl_max = _energy.get("silence_rms_max")
                        _gate = _energy.get("gate")
                        _floor = _energy.get("noise_floor")
                        _elog.info(
                            "INTERVIEWER_VAD_ENERGY audio_sec=%.2f threshold=%.4f gate=%s "
                            "noise_floor=%s speech_rms_min=%s silence_rms_max=%s",
                            len(speech_audio) / AudioCapture.SAMPLE_RATE,
                            float(getattr(vad, "silence_threshold", 0.0) or 0.0),
                            f"{_gate:.4f}" if _gate is not None else "-",
                            f"{_floor:.4f}" if _floor is not None else "-",
                            f"{_sr_min:.4f}" if _sr_min is not None else "-",
                            f"{_sl_max:.4f}" if _sl_max is not None else "-",
                        )
                    segment_ended_mono = sub_ended_mono
                    segment_started_mono = max(
                        0.0,
                        segment_ended_mono - (len(speech_audio) / AudioCapture.SAMPLE_RATE),
                    )
                    _maybe_build_interviewer_segment(
                        cfg,
                        runtime,
                        session,
                        speech_audio,
                        flush_reason=(
                            "max_speech"
                            if flush_reason == "max_speech"
                            else "silence"
                        ),
                        segment_started_mono=segment_started_mono,
                        segment_ended_mono=segment_ended_mono,
                    )
            # 采集侧实时说话状态：正在说话时句末静音不累计，
            # 否则「一段 8 秒的连续语音」会被判成「已安静 3 秒」而中途强切。
            _set_asr_voice_active(bool(getattr(vad, "is_speaking", False)))

        _refresh_interviewer_raw_drop_count(runtime)
        _drain_remaining_interviewer_audio_chunks(runtime, vad, cfg, session)
        remaining = vad.flush()
        if remaining is not None:
            remaining_end_mono = time.monotonic()
            _maybe_build_interviewer_segment(
                cfg,
                runtime,
                session,
                remaining,
                flush_reason="stop_flush",
                segment_started_mono=remaining_end_mono - (len(remaining) / AudioCapture.SAMPLE_RATE),
                segment_ended_mono=remaining_end_mono,
            )
    except Exception as e:
        _elog.error("Interview worker crashed: %s", e, exc_info=True)
        broadcast({"type": "error", "message": f"\u9762\u8bd5\u5faa\u73af\u5f02\u5e38: {e}"})
        with conversation_lock:
            get_session().is_recording = False
        broadcast({"type": "recording", "value": False})
    finally:
        # 采集侧说话标记只在采集循环里更新，异常/换代退出时不会自然复位；
        # 残留 True 会让下一场的 tick 一直认为「还在说话」，首句永不闭合。
        # 换代时旧 worker 可能比新 worker 晚退出（stop 的 join 超时），此时
        # _interviewer_runtime 已指向新会话——不能把新 worker 的标记抹掉。
        if _interviewer_runtime is runtime or _interviewer_runtime is None:
            _set_asr_voice_active(False)
        # 代际守卫：doubao 卡网时旧 worker 可能在 stop 的 join(5s) 超时后才退
        # 场，而用户可能已经 start 了新会话——此时全局的 audio_capture（模块级
        # 单例）与 _flush_stop_event/_flush_thread 都归新会话所有，无条件清理
        # 会停掉新采集、清空新会话已采的音频块（clear_queue=True）、杀掉新
        # flush 线程，表现成新一场「音频异常中断」或永不组题。所以清理只认
        # 「runtime 仍是自己」或「全局已空（正常停止，stop_interview_loop 已
        # 无条件清过，这里重复执行靠 AudioCapture.stop 幂等兜底）」；真正的换
        # 代僵尸只做 per-runtime 的收尾（放行本会话 drain、统计丢弃数）。
        if _interviewer_runtime is not None and _interviewer_runtime is not runtime:
            # 代际守卫：doubao 卡网时旧 worker 可能在 stop 的 join(5s) 超时后才退
            # 场，而用户可能已经 start 了新会话——此时全局的 audio_capture（模块级
            # 单例）与 _flush_stop_event/_flush_thread 都归新会话所有，无条件清理
            # 会停掉新采集、清空新会话已采的音频块（clear_queue=True）、杀掉新
            # flush 线程，表现成新一场「音频异常中断」或永不组题。真正的换代僵尸
            # 只做 per-runtime 的收尾，全局清理交给新会话 / stop 的无条件路径。
            try:
                runtime.drain_event.set()
                # 新 worker 开头会 reset 旧 runtime 的流式会话，但若旧 worker
                # 之后又在残留块 flush 中重建了 cache（_drain_remaining... 里的
                # feed），这条 ws 只有本 zombie 自己能收尾——退出前复位
                _interviewer_stream_reset(runtime)
                _refresh_interviewer_raw_drop_count(runtime)
            except Exception:
                _elog.error("stale worker cleanup failed", exc_info=True)
        else:
            # 保证 worker 任何退出路径 (正常 / 异常 / 早退) 都释放音频设备。
            # AudioCapture.stop 是幂等的: 即使外部 stop_interview_loop 已经先调过,
            # 重复调用也是 no-op (内部用 _lock + _running 标志位防御)。
            # 这能修复 worker 异常崩溃后麦克风/系统音频设备一直被占用的泄漏。
            try:
                _stop_capture_compat(audio_capture, owner="assist", clear_queue=True)
            except Exception:
                _elog.error("audio_capture.stop in worker finally failed", exc_info=True)
            # 通知 GC daemon 退出并 join, 让 worker 生命周期完全确定 (避免测试需要
            # sleep 等收敛, 也不让旧 daemon 与下一轮 worker 的 daemon 短暂并存)。
            # threading.Event.set() 不会抛, 不需要 try; join(timeout) 只兜个上限。
            # _gc_stop/_gc_thread 是本函数的局部对象，天然无代际混淆。
            _gc_stop.set()
            try:
                _gc_thread.join(timeout=0.5)
            except Exception:
                pass
            _flush_stop_event.set()
            try:
                if _flush_thread and _flush_thread.is_alive():
                    _flush_thread.join(timeout=0.5)
            except Exception:
                pass
            try:
                # 无条件放行 drain：drain_event 是 per-runtime 的，重复 set 无害。
                # join 用本 worker 自己创建的线程快照（见上方 asr_thread 局部变量），
                # 不读全局——换代竞态下全局可能已被 stop 置 None 或被新 worker 覆写。
                runtime.drain_event.set()
                if asr_thread and asr_thread.is_alive():
                    asr_thread.join(timeout=_interviewer_segment_drain_timeout())
            except Exception:
                pass
            _refresh_interviewer_raw_drop_count(runtime)


def _candidate_provider_config(cfg) -> tuple[str, str, str, bool]:
    provider = (getattr(cfg, "candidate_stt_provider", "whisper") or "whisper").strip()
    allow_remote = bool(getattr(cfg, "candidate_remote_stt_enabled", False))
    if provider in ("doubao", "generic") and not allow_remote:
        provider = "whisper"
    # 本地引擎互斥：候选人链路跟随主链路的本地引擎，避免 funasr 与 whisper
    # 两个模型同时驻留内存（合计 ~1GB+）把 CPU 机器拖卡。
    primary = (getattr(cfg, "stt_provider", "whisper") or "whisper").strip()
    if primary == "funasr" and provider == "whisper":
        provider = "funasr"
    elif primary == "whisper" and provider == "funasr":
        provider = "whisper"
    model = (getattr(cfg, "candidate_whisper_model", "") or getattr(cfg, "whisper_model", "base") or "base").strip()
    candidate_lang_raw = (getattr(cfg, "candidate_whisper_language", "") or "").strip()
    language = candidate_lang_raw or (getattr(cfg, "whisper_language", "auto") or "auto").strip() or "auto"
    return provider, model, language, allow_remote


def _candidate_streaming_config(cfg, provider: str) -> tuple[bool, int]:
    enabled = bool(getattr(cfg, "candidate_streaming_asr_enabled", True)) and provider in ("whisper", "funasr")
    interval_ms = max(800, min(5000, int(getattr(cfg, "candidate_streaming_asr_interval_ms", 1500) or 1500)))
    return enabled, interval_ms


def _preload_candidate_whisper_async(provider: str, model: str, language: str) -> None:
    if provider != "whisper":
        return
    preload_key = (model or "base", language or "auto")
    with _candidate_whisper_preload_lock:
        if preload_key in _candidate_whisper_preload_inflight:
            return
        _candidate_whisper_preload_inflight.add(preload_key)

    def _load() -> None:
        try:
            try:
                engine = get_stt_engine(
                    provider="whisper",
                    model_size=model,
                    language=language,
                )
            except TypeError:
                engine = get_stt_engine(model_size=model, language=language)
            if not engine.is_loaded:
                engine.load_model()
            broadcast(
                {
                    "type": "candidate_asr_status",
                    "loaded": bool(engine.is_loaded),
                    "loading": False,
                    "provider": "whisper",
                }
            )
        except Exception as exc:
            _elog.warning(
                "CANDIDATE_ASR_PRELOAD_FAIL model=%s language=%s err=%s",
                model,
                language,
                exc,
            )
            broadcast(
                {
                    "type": "candidate_asr_status",
                    "loaded": False,
                    "loading": False,
                    "provider": "whisper",
                    "error": str(exc)[:160],
                }
            )
        finally:
            with _candidate_whisper_preload_lock:
                _candidate_whisper_preload_inflight.discard(preload_key)

    threading.Thread(target=_load, daemon=True, name="candidate-whisper-preload").start()


def preload_candidate_asr_if_enabled() -> None:
    cfg = get_config()
    if not bool(getattr(cfg, "candidate_asr_enabled", False)):
        return
    provider, model, language, _allow_remote = _candidate_provider_config(cfg)
    if provider != "whisper":
        return
    broadcast({"type": "candidate_asr_status", "loaded": False, "loading": True, "provider": "whisper"})
    _preload_candidate_whisper_async(provider, model, language)


def _publish_candidate_transcription(
    session,
    text: str,
    provider: str,
    qa_id: str = "",
    *,
    segment_id: str = "",
    is_final: bool = True,
) -> None:
    cleaned = (text or "").strip()
    if not cleaned:
        return
    recent_interviewer = session.transcription_history[-3:]
    for item in recent_interviewer:
        interviewer_text = (item or "").strip()
        if len(cleaned) < 12 or len(interviewer_text) < 12:
            continue
        threshold = 0.95 if len(cleaned) < 30 else 0.88
        similarity = SequenceMatcher(None, cleaned, interviewer_text).ratio()
        if similarity >= threshold:
            _ilog.info("CANDIDATE_ASR_SKIP_ECHO ratio=%.2f text=%r", similarity, cleaned[:80])
            return
    with conversation_lock:
        segment = session.add_candidate_transcription(
            cleaned,
            qa_id=qa_id or None,
            provider=provider,
            segment_id=segment_id,
            is_final=is_final,
        )
    if segment is None:
        return
    if segment.is_final and segment.qa_id:
        with conversation_lock:
            candidate_answer = session.get_candidate_answer_for_qa(segment.qa_id, max_chars=2400)
        if candidate_answer:
            _submit_candidate_knowledge_update(segment.qa_id, candidate_answer)
    _ilog.info(
        "CANDIDATE_ASR_PUBLISH segment=%s qa_id=%s final=%s provider=%s chars=%d",
        segment.segment_id,
        segment.qa_id,
        segment.is_final,
        provider,
        len(cleaned),
    )
    broadcast(
        {
            "type": "candidate_transcription",
            "scope": "assist",
            "text": cleaned,
            "qa_id": segment.qa_id,
            "provider": provider,
            "segment_id": segment.segment_id,
            "is_final": segment.is_final,
        }
    )


def _candidate_worker():
    cfg = get_config()
    provider, model, language, allow_remote = _candidate_provider_config(cfg)
    streaming_enabled, streaming_interval_ms = _candidate_streaming_config(cfg, provider)
    _ilog.info(
        "CANDIDATE_ASR_WORKER_START provider=%s model=%s language=%s remote=%s streaming=%s interval_ms=%d",
        provider,
        model,
        language,
        allow_remote,
        streaming_enabled,
        streaming_interval_ms,
    )
    broadcast({"type": "candidate_asr_status", "loaded": False, "loading": provider == "whisper", "provider": provider})
    _preload_candidate_whisper_async(provider, model, language)

    vad = VADBuffer(
        sample_rate=AudioCapture.SAMPLE_RATE,
        silence_threshold=getattr(cfg, "silence_threshold", 0.01),
        silence_duration=getattr(cfg, "silence_duration", 1.2),
        adaptive_threshold=getattr(cfg, "assist_vad_adaptive", True),
        noise_margin_db=getattr(cfg, "assist_vad_noise_margin_db", 6.0),
    )
    session = get_session()
    current_segment_id = ""
    last_partial_at = 0.0
    last_partial_text = ""

    def _finalize_candidate_audio(final_audio, log_kind: str) -> None:
        nonlocal current_segment_id, last_partial_text, last_partial_at
        if final_audio is None or len(final_audio) <= AudioCapture.SAMPLE_RATE * 0.3:
            current_segment_id = ""
            last_partial_text = ""
            last_partial_at = 0.0
            with conversation_lock:
                if hasattr(session, "mark_candidate_asr_idle"):
                    session.mark_candidate_asr_idle()
            return
        local_cfg = get_config()
        final_provider, final_model, final_language, final_allow_remote = _candidate_provider_config(local_cfg)
        try:
            with conversation_lock:
                target_qa_id = (
                    getattr(session, "candidate_asr_active_qa_id", "")
                    or getattr(session, "current_candidate_qa_id", "")
                )
                if hasattr(session, "mark_candidate_asr_busy"):
                    session.mark_candidate_asr_busy(target_qa_id)
            t0 = time.monotonic()
            text = transcribe_with_fallback(
                final_audio,
                AudioCapture.SAMPLE_RATE,
                position=local_cfg.position,
                language=final_language,
                provider=final_provider,
                whisper_model=final_model,
                whisper_language=final_language,
                allow_remote=final_allow_remote,
                status_event_type="candidate_asr_status",
                scope="candidate",
                whisper_lock_timeout_sec=0.0,
            )
            pub = transcription_for_publish(
                postprocess_interview_transcription(text),
                max(3, int(getattr(local_cfg, "transcription_min_sig_chars", 2) or 2)),
            )
            if pub:
                replaced_partial = bool(current_segment_id and last_partial_text)
                _ilog.info(
                    "CANDIDATE_ASR_%s segment=%s qa_id=%s provider=%s raw=%.1fs stt=%.0fms chars=%d replaced_partial=%s text=%r",
                    log_kind,
                    current_segment_id,
                    target_qa_id,
                    final_provider,
                    len(final_audio) / AudioCapture.SAMPLE_RATE,
                    (time.monotonic() - t0) * 1000,
                    len(pub),
                    replaced_partial,
                    pub[:120],
                )
                _publish_candidate_transcription(
                    session,
                    pub,
                    final_provider,
                    qa_id=target_qa_id,
                    segment_id=current_segment_id,
                    is_final=True,
                )
                broadcast({"type": "candidate_asr_status", "loaded": True, "loading": False, "provider": final_provider})
        except Exception as e:
            _elog.error("Candidate ASR transcribe error: %s", e, exc_info=True)
            broadcast({"type": "candidate_asr_status", "loaded": False, "loading": False, "provider": final_provider, "error": str(e)[:160]})
        finally:
            with conversation_lock:
                if hasattr(session, "mark_candidate_asr_idle"):
                    session.mark_candidate_asr_idle()
            current_segment_id = ""
            last_partial_text = ""
            last_partial_at = 0.0

    try:
        while not _stop_event.is_set():
            if _pause_event.is_set():
                if _candidate_flush_event.is_set():
                    _candidate_flush_event.clear()
                    _finalize_candidate_audio(vad.flush(), "PAUSE_FINAL")
                time.sleep(0.1)
                continue
            chunks = _candidate_audio_capture.drain_audio_chunks(timeout=0.1, max_chunks=6)
            if not chunks:
                time.sleep(0.05)
                continue

            cfg = get_config()
            if not bool(getattr(cfg, "candidate_asr_enabled", False)):
                with conversation_lock:
                    if hasattr(session, "mark_candidate_asr_idle"):
                        session.mark_candidate_asr_idle()
                continue

            pending_audio = None
            speech_audio = None
            for chunk in chunks:
                for vad_chunk in _iter_vad_feed_chunks(chunk):
                    # 注意: 不能写 `vad.feed(vad_chunk) or speech_audio` —— feed 返回的是
                    # 多元素 ndarray, 布尔求值会抛 ValueError。显式判 None 后覆盖, 语义为
                    # 「保留本 batch 内最后一个 flush 段」(drain batch ≤1.5s, 默认 silence
                    # duration 1.2s 下一个 batch 最多一次 flush, 与原版单块 feed 等价)。
                    flushed = vad.feed(vad_chunk)
                    if flushed is not None:
                        speech_audio = flushed
            if getattr(vad, "has_pending_audio", False):
                with conversation_lock:
                    if hasattr(session, "mark_candidate_asr_busy"):
                        session.mark_candidate_asr_busy()
                    target_qa_id = (
                        getattr(session, "candidate_asr_active_qa_id", "")
                        or getattr(session, "current_candidate_qa_id", "")
                    )
                if not current_segment_id:
                    current_segment_id = f"cand-{int(time.time() * 1000)}"
                    last_partial_text = ""
                    last_partial_at = 0.0
                    _ilog.info("CANDIDATE_ASR_SEGMENT_START segment=%s qa_id=%s", current_segment_id, target_qa_id)
                provider, model, language, allow_remote = _candidate_provider_config(cfg)
                streaming_enabled, streaming_interval_ms = _candidate_streaming_config(cfg, provider)
                now_mono = time.monotonic()
                pending_audio = vad.pending_audio() if hasattr(vad, "pending_audio") else None
                if (
                    streaming_enabled
                    and pending_audio is not None
                    and len(pending_audio) >= AudioCapture.SAMPLE_RATE * 1.0
                    and now_mono - last_partial_at >= streaming_interval_ms / 1000.0
                ):
                    last_partial_at = now_mono
                    try:
                        partial_t0 = time.monotonic()
                        partial_text = transcribe_with_fallback(
                            pending_audio,
                            AudioCapture.SAMPLE_RATE,
                            position=cfg.position,
                            language=language,
                            provider=provider,
                            whisper_model=model,
                            whisper_language=language,
                            allow_remote=False,
                            status_event_type="candidate_asr_status",
                            scope="candidate",
                            whisper_lock_timeout_sec=0.0,
                            whisper_require_loaded=True,
                        )
                        partial_pub = transcription_for_publish(
                            postprocess_interview_transcription(partial_text),
                            max(3, int(getattr(cfg, "transcription_min_sig_chars", 2) or 2)),
                        )
                        if partial_pub and partial_pub != last_partial_text:
                            last_partial_text = partial_pub
                            _ilog.info(
                                "CANDIDATE_ASR_PARTIAL segment=%s qa_id=%s provider=%s raw=%.1fs stt=%.0fms chars=%d text=%r",
                                current_segment_id,
                                target_qa_id,
                                provider,
                                len(pending_audio) / AudioCapture.SAMPLE_RATE,
                                (time.monotonic() - partial_t0) * 1000,
                                len(partial_pub),
                                partial_pub[:120],
                            )
                            _publish_candidate_transcription(
                                session,
                                partial_pub,
                                provider,
                                qa_id=target_qa_id,
                                segment_id=current_segment_id,
                                is_final=False,
                            )
                        elif partial_pub:
                            _ilog.debug(
                                "CANDIDATE_ASR_PARTIAL_DUP segment=%s qa_id=%s chars=%d",
                                current_segment_id,
                                target_qa_id,
                                len(partial_pub),
                            )
                        else:
                            _ilog.debug(
                                "CANDIDATE_ASR_PARTIAL_EMPTY segment=%s qa_id=%s raw=%.1fs",
                                current_segment_id,
                                target_qa_id,
                                len(pending_audio) / AudioCapture.SAMPLE_RATE,
                            )
                    except Exception as exc:
                        _elog.debug("Candidate streaming ASR partial failed: %s", exc)
            if speech_audio is None:
                continue
            if len(speech_audio) <= AudioCapture.SAMPLE_RATE * 0.3:
                current_segment_id = ""
                last_partial_text = ""
                last_partial_at = 0.0
                with conversation_lock:
                    if hasattr(session, "mark_candidate_asr_idle"):
                        session.mark_candidate_asr_idle()
                continue

            _finalize_candidate_audio(speech_audio, "FINAL")

        remaining = vad.flush()
        if remaining is not None:
            _finalize_candidate_audio(remaining, "FLUSH_FINAL")
    except Exception as e:
        _elog.error("Candidate ASR worker crashed: %s", e, exc_info=True)
        broadcast({"type": "candidate_asr_status", "loaded": False, "loading": False, "provider": provider, "error": str(e)[:160]})
    finally:
        try:
            _stop_capture_compat(_candidate_audio_capture, owner="assist-candidate", clear_queue=True)
        except Exception:
            _elog.error("candidate audio_capture.stop failed", exc_info=True)


# ---------------------------------------------------------------------------
# Answer generation worker
# ---------------------------------------------------------------------------

def _process_question_parallel(
    task: TaskPayload,
    seq: int,
    model_idx: int,
    sess_v: int,
    model_cfg_snapshot=None,
    config_snapshot=None,
):
    cfg = config_snapshot if config_snapshot is not None else get_config()
    my_gen = _capture_generation()
    my_asr_turn = int(_task_meta(task).get("asr_turn_id", 0)) if _is_asr_task(task) else 0

    def session_stale() -> bool:
        return sess_v != _task_session_version

    def aborted() -> bool:
        if session_stale():
            return True
        if my_gen != _answer_generation:
            return True
        if (
            _is_asr_task(task)
            and _should_interrupt_stale_asr(cfg)
            and my_asr_turn
            and my_asr_turn < _get_latest_asr_turn_id()
        ):
            return True
        return False

    return process_question_parallel(
        task,
        seq,
        model_idx,
        sess_v,
        AnswerWorkerDeps(
            abort_check=aborted,
            is_session_current=lambda version: version == _task_session_version,
            flush_commit=_flush_commit,
            mark_seq_skipped=_mark_seq_skipped,
            submit_knowledge_record=_submit_knowledge_record,
            broadcast=broadcast,
            logger=_ilog,
            error_logger=_elog,
            start_abort_check=session_stale,
            model_cfg_snapshot=model_cfg_snapshot,
            config_snapshot=config_snapshot,
        ),
    )


def _save_knowledge_record(action: str, *args: object):
    try:
        from services.storage.knowledge import save_record, update_candidate_answer_for_qa

        if action == "candidate_update":
            qa_id = str(args[0] if len(args) > 0 else "")
            candidate_answer = str(args[1] if len(args) > 1 else "")
            update_candidate_answer_for_qa(qa_id, candidate_answer)
            return

        question = str(args[0] if len(args) > 0 else "")
        answer = str(args[1] if len(args) > 1 else "")
        qa_id = str(args[2] if len(args) > 2 else "")
        candidate_answer = str(args[3] if len(args) > 3 else "")
        save_record("assist", question, answer, qa_id=qa_id, candidate_answer=candidate_answer)
    except Exception as exc:
        _elog.warning("_save_knowledge_record failed: %s", exc)
