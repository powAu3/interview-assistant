"""
Pipeline-level P0 fixes (CR follow-up):
  - _interview_worker 任意退出路径 (正常 / 异常) 都必须释放音频设备
  - gc.collect() 不再在主 ASR 循环里同步执行 (移到独立 daemon 线程)
"""

from __future__ import annotations

import importlib
import queue
import sys
import threading
import time
from pathlib import Path

import pytest
import numpy as np

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

pipeline = importlib.import_module("api.assist.pipeline")


# ---------- 共享 fakes -------------------------------------------------------


class _FakeEngine:
    is_loaded = True

    def load_model(self):
        pass

    def transcribe(self, *args, **kwargs):
        return ""


class _FakeSession:
    def __init__(self):
        self.is_recording = True
        self.is_paused = False
        self.transcription_history = []
        self.qa_pairs = []
        self.capture_is_loopback = True
        self.job_description = ""

    def set_job_description(self, text):
        self.job_description = (text or "").strip()
        return self.job_description


class _RecordingAudioCapture:
    """记录 stop 调用次数 + owner; get_audio_chunk 可被外部控制."""

    SAMPLE_RATE = 16000

    def __init__(self):
        self.stop_calls: list[str | None] = []
        self.stop_kwargs: list[dict] = []
        self.start_calls: list[tuple] = []
        self._chunk_provider = lambda: None  # 默认无音频, 走 sleep 分支
        self.dropped_chunks_count = 0
        self._is_running = True

    def start(self, device_id, owner=None, **kwargs):
        self.start_calls.append((device_id, owner, kwargs))
        self._is_running = True

    def stop(self, owner=None, **kwargs):
        self.stop_calls.append(owner)
        self.stop_kwargs.append(kwargs)
        self._is_running = False

    def get_audio_chunk(self, timeout=0.1):
        return self._chunk_provider()

    def drain_audio_chunks(self, timeout=0.1, max_chunks=None):
        chunk = self.get_audio_chunk(timeout=timeout)
        return [chunk] if chunk is not None else []

    @property
    def is_running(self):
        return self._is_running

    def capture_stats_snapshot(self):
        return {
            "dropped_chunks_count": int(self.dropped_chunks_count),
            "loopback_discontinuity_count": 0,
            "max_queue_chunk_samples": 0,
            "last_queue_chunk_samples": 0,
        }


def _wire_common_fakes(monkeypatch, audio_capture, session, *, gc_counter=None):
    """统一打桩 _interview_worker 的全部外部依赖."""

    monkeypatch.setattr(pipeline, "audio_capture", audio_capture)
    monkeypatch.setattr(pipeline, "get_stt_engine", lambda: _FakeEngine())
    monkeypatch.setattr(pipeline, "get_session", lambda: session)
    monkeypatch.setattr(pipeline, "broadcast", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_try_flush_asr_merge_buffer", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_try_flush_asr_question_group", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_reset_asr_merge_buffer", lambda: None)
    # 离线转写补标点会真的加载 ct-punc（秒级），测试只需原样返回
    monkeypatch.setattr(pipeline, "restore_punctuation", lambda text: text)
    monkeypatch.setattr(pipeline, "_reset_pending_asr_group", lambda: None)
    # _stop_event 是模块级单例, 确保新一轮测试干净
    pipeline._stop_event.clear()
    pipeline._flush_stop_event.clear()
    pipeline._pause_event.clear()
    pipeline._interview_thread = None
    pipeline._interviewer_asr_thread = None
    pipeline._flush_thread = None
    pipeline._interviewer_runtime = None
    pipeline._last_interviewer_runtime_snapshot = None

    if gc_counter is not None:
        original_gc_collect = pipeline.gc.collect

        def _counted_gc(*a, **kw):
            gc_counter.append(time.monotonic())
            return original_gc_collect(*a, **kw)

        monkeypatch.setattr(pipeline.gc, "collect", _counted_gc)


# ---------- Fix 1: audio leak --------------------------------------------------


def test_worker_normal_exit_calls_audio_stop(monkeypatch):
    """正常退出 (_stop_event 触发) 必须经过 finally 释放音频设备."""

    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    # 让循环跑一两轮就退出
    iter_count = {"n": 0}

    def _stopping_chunk_provider():
        iter_count["n"] += 1
        if iter_count["n"] > 2:
            pipeline._stop_event.set()
        return None

    audio._chunk_provider = _stopping_chunk_provider

    pipeline._interview_worker()

    # 精确断言: stop 只在 finally 调一次, 不应在 hot loop 误调。
    # 若未来 regress 加成「每轮都 stop」, 这条会立即 fail。
    assert audio.stop_calls == ["assist"], (
        f"audio.stop 应只在 finally 调一次; 实际 stop_calls={audio.stop_calls}"
    )


def test_worker_crash_in_main_loop_still_calls_audio_stop(monkeypatch):
    """主循环抛异常时, finally 仍然必须释放音频设备 (这是原 P0 bug)."""

    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    def _exploding_chunk_provider():
        raise RuntimeError("simulated audio device disappeared")

    audio._chunk_provider = _exploding_chunk_provider

    # 不应再向上抛: 顶层 except 已经 swallow 了
    pipeline._interview_worker()

    # 即使 hot loop 抛异常, 仍然只在 finally 调一次 stop, 不重复
    assert audio.stop_calls == ["assist"], (
        f"worker 崩溃后 stop 应在 finally 恰好调一次; 实际 stop_calls={audio.stop_calls}"
    )
    assert pipeline._flush_thread is None or not pipeline._flush_thread.is_alive()


def test_worker_idempotent_stop_safe_when_outer_already_stopped(monkeypatch):
    """worker finally 的 stop 与 stop_interview_loop 的 stop 重复也必须无害."""

    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    audio.stop_calls.append("assist")  # 模拟外部已先停一次

    iter_count = {"n": 0}

    def _stopping():
        iter_count["n"] += 1
        if iter_count["n"] > 1:
            pipeline._stop_event.set()
        return None

    audio._chunk_provider = _stopping

    pipeline._interview_worker()

    # 至少 2 次 (1 次外部 + 1 次 finally), 第二次必须不抛
    assert audio.stop_calls.count("assist") >= 2


# ---------- Fix 2: gc 不再阻塞主循环 ----------------------------------------


def test_gc_collect_not_called_in_main_loop(monkeypatch):
    """主循环里不应再同步调 gc.collect (移到了 daemon 线程, 60s 才触发一次).

    在 50ms 的快测试窗口内, daemon 线程不会 fire, 所以 gc.collect 调用次数应为 0.
    若实现 regress 回到 inline gc, 就算第一轮也会调一次, 测试就会 fail.
    """

    audio = _RecordingAudioCapture()
    session = _FakeSession()
    gc_calls: list[float] = []
    _wire_common_fakes(monkeypatch, audio, session, gc_counter=gc_calls)

    iter_count = {"n": 0}

    def _stopping_chunk_provider():
        iter_count["n"] += 1
        # 多跑几轮验证主循环本体不触发 gc
        if iter_count["n"] > 50:
            pipeline._stop_event.set()
        return None

    audio._chunk_provider = _stopping_chunk_provider

    pipeline._interview_worker()

    assert gc_calls == [], (
        f"主循环内不应同步触发 gc.collect (会卡音频读取); 实际触发 {len(gc_calls)} 次"
    )


def test_gc_daemon_thread_terminates_when_worker_exits(monkeypatch):
    """worker 退出后 gc 后台线程必须能被 _gc_stop 通知退出, 不留孤儿."""

    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    iter_count = {"n": 0}

    def _stopping():
        iter_count["n"] += 1
        if iter_count["n"] > 1:
            pipeline._stop_event.set()
        return None

    audio._chunk_provider = _stopping

    threads_before = {t.name for t in threading.enumerate()}
    pipeline._interview_worker()
    # finally 已显式 join(timeout=0.5), 不需要再 sleep 等收敛
    threads_after = {t.name for t in threading.enumerate() if t.is_alive()}

    # 不残留与 gc daemon 同名的孤儿线程
    new_threads = threads_after - threads_before
    leaked = [n for n in new_threads if "assist-gc" in n.lower()]
    assert leaked == [], f"gc daemon 线程应该已退出; 残留: {leaked}"


# ---------- 兜底: 仅供 sanity ------------------------------------------------


def test_worker_stop_on_load_failure_does_not_call_audio_stop(monkeypatch):
    """模型加载失败的早退路径不会进入 try 块, audio_capture 也没 start 过,
    因此不应误调 stop (避免与外部 stop 顺序竞争)."""

    audio = _RecordingAudioCapture()
    session = _FakeSession()

    class _BrokenEngine:
        is_loaded = False

        def load_model(self):
            raise RuntimeError("model load failed")

    monkeypatch.setattr(pipeline, "audio_capture", audio)
    monkeypatch.setattr(pipeline, "get_stt_engine", lambda: _BrokenEngine())
    monkeypatch.setattr(pipeline, "get_session", lambda: session)
    monkeypatch.setattr(pipeline, "broadcast", lambda *a, **kw: None)

    pipeline._interview_worker()

    # 早退路径没有 try/finally 保护, audio.stop 不会从 worker 内部触发
    # (外部 stop_interview_loop 自己会调). 这条用例锁定行为, 防止以后
    # "保险起见" 在错误路径乱加 stop 反而干扰外部 owner 一致性。
    assert audio.stop_calls == [], (
        f"模型加载失败的早退路径不应调用 audio.stop; 实际 stop_calls={audio.stop_calls}"
    )


# ---------- Written exam mode: start without audio ---------------------------


def test_start_nonblocking_skips_audio_in_exam_mode(monkeypatch):
    """笔试模式 start_nonblocking(device_id=None) 不调 audio_capture.start() 且不启动 ASR worker."""

    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    monkeypatch.setattr(
        pipeline, "get_config",
        lambda: type("Cfg", (), {"written_exam_mode": True})(),
    )

    pipeline.start_nonblocking(device_id=None)

    assert audio.start_calls == [], (
        f"笔试模式不应调用 audio_capture.start; 实际 start_calls={audio.start_calls}"
    )
    assert session.is_recording is True
    assert session.is_paused is False

    pipeline.stop_interview_loop()

    assert "assist" in audio.stop_calls


def test_start_nonblocking_with_device_in_exam_mode(monkeypatch):
    """笔试模式仍允许传 device_id 走正常音频路径（用户想同时录音）."""

    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    monkeypatch.setattr(
        pipeline, "get_config",
        lambda: type("Cfg", (), {"written_exam_mode": True})(),
    )

    pipeline.start_nonblocking(device_id=1)

    assert audio.start_calls == [(1, "assist", {})], (
        f"传了 device_id 时应走音频路径; 实际 start_calls={audio.start_calls}"
    )

    pipeline.stop_interview_loop()


def test_start_nonblocking_keeps_session_idle_when_audio_start_fails(monkeypatch):
    class _BrokenStartAudio(_RecordingAudioCapture):
        def start(self, device_id, owner=None, **kwargs):
            super().start(device_id, owner=owner, **kwargs)
            raise RuntimeError("boom")

    audio = _BrokenStartAudio()
    session = _FakeSession()
    session.is_recording = False
    session.is_paused = False
    broadcasts: list[dict] = []

    monkeypatch.setattr(pipeline, "stop_interview_loop", lambda **_: None)
    monkeypatch.setattr(pipeline, "audio_capture", audio)
    monkeypatch.setattr(pipeline, "get_session", lambda: session)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)
    monkeypatch.setattr(pipeline, "_device_is_loopback", lambda _device_id: True)

    with pytest.raises(RuntimeError, match="boom"):
        pipeline.start_nonblocking(device_id=7)

    assert session.is_recording is False
    assert session.is_paused is False
    assert not any(
        event.get("type") == "recording" and event.get("value") is True
        for event in broadcasts
    )


def test_stop_interview_loop_safe_when_no_audio_started(monkeypatch):
    """笔试模式启动后（无音频）stop_interview_loop 安全完成."""

    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    monkeypatch.setattr(
        pipeline, "get_config",
        lambda: type("Cfg", (), {"written_exam_mode": True})(),
    )

    pipeline.start_nonblocking(device_id=None)
    assert session.is_recording is True

    pipeline.stop_interview_loop()

    assert session.is_recording is False
    assert session.is_paused is False


def test_pause_unpause_keeps_interview_worker_alive_without_capture_error(monkeypatch):
    audio = _RecordingAudioCapture()
    candidate_audio = _RecordingAudioCapture()
    candidate_audio._is_running = False
    session = _FakeSession()
    session.last_device_id = 7
    _wire_common_fakes(monkeypatch, audio, session)

    cfg = type(
        "Cfg",
        (),
        {
            "position": "",
            "language": "zh",
            "transcription_min_sig_chars": 1,
        },
    )()
    broadcasts: list[dict] = []

    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)
    monkeypatch.setattr(pipeline, "_candidate_audio_capture", candidate_audio)

    worker = threading.Thread(target=pipeline._interview_worker, daemon=True)
    pipeline._interview_thread = worker
    worker.start()
    time.sleep(0.15)

    pipeline.pause_interview()
    time.sleep(0.25)

    assert worker.is_alive(), "pause 后 interview worker 应继续存活，等待 resume"
    assert audio.stop_kwargs and audio.stop_kwargs[0].get("clear_queue") is False
    assert not any(
        event.get("type") == "error" and "音频采集异常中断" in event.get("message", "")
        for event in broadcasts
    )

    pipeline.unpause_interview()

    assert audio.start_calls[-1] == (7, "assist", {})
    assert worker.is_alive(), "resume 后应继续复用同一条 interview worker"

    pipeline._stop_event.set()
    audio._is_running = True
    worker.join(timeout=2.0)
    assert not worker.is_alive()


def test_interviewer_slow_asr_does_not_block_segment_production(monkeypatch):
    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    cfg = type(
        "Cfg",
        (),
        {
            "position": "",
            "language": "zh",
            "stt_provider": "whisper",
            "silence_threshold": 0.01,
            "silence_duration": 1.0,
            "assist_vad_min_speech_sec": 0.1,
            "assist_vad_max_speech_sec": 0.1,
            "transcription_min_sig_chars": 1,
        },
    )()
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)

    speech = np.ones(1600, dtype=np.float32) * 0.1
    chunks = [speech, speech]
    idx = {"n": 0}
    asr_started = threading.Event()
    release_asr = threading.Event()

    def _chunk_provider():
        n = idx["n"]
        if n < len(chunks):
            idx["n"] += 1
            return chunks[n]
        if idx["n"] == len(chunks):
            idx["n"] += 1
            while True:
                runtime = pipeline._interviewer_runtime
                if runtime is not None and runtime.segment_emitted >= 2:
                    break
                time.sleep(0.01)
            pipeline._stop_event.set()
        return None

    def _slow_asr(*_args, **_kwargs):
        asr_started.set()
        release_asr.wait(timeout=1.0)
        return "第一题"

    audio._chunk_provider = _chunk_provider
    monkeypatch.setattr(pipeline, "transcribe_with_fallback", _slow_asr)
    monkeypatch.setattr(
        pipeline,
        "_append_transcription_fragment",
        lambda *_args, **_kwargs: None,
    )

    worker = threading.Thread(target=pipeline._interview_worker, daemon=True)
    worker.start()

    assert asr_started.wait(timeout=1.0), "ASR worker 应该启动"
    deadline = time.time() + 1.0
    while time.time() < deadline:
        runtime = pipeline._interviewer_runtime
        if runtime is not None and runtime.segment_emitted >= 2:
            break
        time.sleep(0.01)
    runtime = pipeline._interviewer_runtime
    assert runtime is not None
    assert runtime.segment_emitted >= 2, "慢 ASR 时 ingest 仍应持续产出 segment"

    release_asr.set()
    worker.join(timeout=2.0)
    assert not worker.is_alive()


def test_stop_interview_loop_drains_pending_interviewer_segment_before_review_archive(monkeypatch):
    session = _FakeSession()
    session.is_recording = True
    archived_counts: list[int] = []

    runtime = pipeline._new_interviewer_runtime()
    pipeline._set_interviewer_runtime(runtime)
    runtime.segment_queue.put(
        pipeline.InterviewerSegment(
            audio=np.ones(1600, dtype=np.float32),
            sample_rate=16000,
            started_mono=1.0,
            ended_mono=1.1,
            audio_sec=0.1,
            flush_reason="stop_flush",
            capture_is_loopback=True,
        )
    )

    def _append(_cfg, sess, pub, _now, _force, contiguous=False, seg_started_mono=None, seg_ended_mono=None):
        sess.qa_pairs.append(pub)

    class _JoinThread:
        def is_alive(self):
            return False

        def join(self, timeout=None):
            return None

    monkeypatch.setattr(pipeline, "get_session", lambda: session)
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    monkeypatch.setattr(pipeline.audio_capture, "stop", lambda owner=None: None)
    monkeypatch.setattr(pipeline._candidate_audio_capture, "stop", lambda owner=None: None)
    monkeypatch.setattr(pipeline, "transcribe_with_fallback", lambda *_a, **_k: "最后 flush 出来的问题")
    monkeypatch.setattr(pipeline, "restore_punctuation", lambda text: text)
    monkeypatch.setattr(pipeline, "_append_transcription_fragment", _append)
    monkeypatch.setattr(pipeline, "_try_flush_asr_merge_buffer", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_try_flush_asr_question_group", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_wait_for_answer_work_idle", lambda _timeout: True)
    monkeypatch.setattr(pipeline, "cancel_answer_work", lambda **_kwargs: None)
    monkeypatch.setattr(
        pipeline.review_integration,
        "on_assist_stop",
        lambda archived_session: archived_counts.append(len(archived_session.qa_pairs)),
    )

    pipeline._interview_thread = _JoinThread()
    pipeline._interviewer_asr_thread = threading.Thread(
        target=pipeline._interviewer_asr_worker,
        args=(runtime, session, type("Cfg", (), {"position": "", "language": "zh", "transcription_min_sig_chars": 1})()),
        daemon=True,
    )
    pipeline._interviewer_asr_thread.start()

    pipeline.stop_interview_loop()

    assert archived_counts == [1]


def test_interviewer_segment_respects_assist_vad_min_speech_sec(monkeypatch):
    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    cfg = type(
        "Cfg",
        (),
        {
            "position": "",
            "language": "zh",
            "stt_provider": "whisper",
            "silence_threshold": 0.01,
            "silence_duration": 0.0,
            "assist_vad_min_speech_sec": 0.1,
            "assist_vad_max_speech_sec": 5.0,
            "transcription_min_sig_chars": 1,
        },
    )()
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)

    published: list[str] = []
    chunks = [
        np.ones(1600, dtype=np.float32) * 0.1,
        np.zeros(1600, dtype=np.float32),
    ]
    idx = {"n": 0}

    def _chunk_provider():
        n = idx["n"]
        if n < len(chunks):
            idx["n"] += 1
            return chunks[n]
        pipeline._stop_event.set()
        return None

    audio._chunk_provider = _chunk_provider
    monkeypatch.setattr(pipeline, "transcribe_with_fallback", lambda *_a, **_k: "短问题")
    monkeypatch.setattr(
        pipeline,
        "_append_transcription_fragment",
        lambda _cfg, _session, pub, _now, _force, contiguous=False, seg_started_mono=None, seg_ended_mono=None: published.append(pub),
    )

    pipeline._interview_worker()

    assert published == ["短问题"]


def test_emit_interviewer_segment_drops_oldest_when_queue_full():
    runtime = pipeline._new_interviewer_runtime()
    runtime.segment_queue = queue.Queue(maxsize=1)
    old_segment = pipeline.InterviewerSegment(
        audio=np.ones(1600, dtype=np.float32),
        sample_rate=16000,
        started_mono=0.0,
        ended_mono=0.1,
        audio_sec=0.1,
        flush_reason="silence",
        capture_is_loopback=True,
    )
    new_segment = pipeline.InterviewerSegment(
        audio=np.ones(3200, dtype=np.float32),
        sample_rate=16000,
        started_mono=0.2,
        ended_mono=0.4,
        audio_sec=0.2,
        flush_reason="max_speech",
        capture_is_loopback=True,
    )
    runtime.segment_queue.put_nowait(old_segment)

    pipeline._emit_interviewer_segment(runtime, new_segment)

    kept = runtime.segment_queue.get_nowait()
    assert kept.flush_reason == "max_speech"
    assert runtime.segment_dropped == 1


def test_get_interviewer_runtime_snapshot_uses_last_snapshot_after_stop(monkeypatch):
    session = _FakeSession()
    session.is_recording = True
    runtime = pipeline._new_interviewer_runtime()
    runtime.segment_emitted = 3
    runtime.segment_dropped = 1
    runtime.max_observed_segment_queue_depth = 4
    pipeline._set_interviewer_runtime(runtime)
    pipeline._set_last_interviewer_runtime_snapshot(None)

    class _JoinThread:
        def is_alive(self):
            return False

        def join(self, timeout=None):
            return None

    monkeypatch.setattr(pipeline, "get_session", lambda: session)
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    monkeypatch.setattr(pipeline.audio_capture, "stop", lambda owner=None, clear_queue=False: None)
    monkeypatch.setattr(pipeline._candidate_audio_capture, "stop", lambda owner=None, clear_queue=True: None)
    monkeypatch.setattr(pipeline, "_try_flush_asr_merge_buffer", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_try_flush_asr_question_group", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_wait_for_answer_work_idle", lambda _timeout: True)
    monkeypatch.setattr(pipeline, "cancel_answer_work", lambda **_kwargs: None)
    monkeypatch.setattr(pipeline.review_integration, "on_assist_stop", lambda _session: None)
    monkeypatch.setattr(pipeline, "get_config", lambda: type("Cfg", (), {"assist_stop_answer_wait_sec": 0})())
    monkeypatch.setattr(pipeline.audio_capture, "_dropped_chunks_count", 2, raising=False)

    pipeline._interview_thread = _JoinThread()
    pipeline._interviewer_asr_thread = _JoinThread()
    pipeline._candidate_thread = _JoinThread()
    pipeline._flush_thread = _JoinThread()

    pipeline.stop_interview_loop()

    snapshot = pipeline.get_interviewer_runtime_snapshot()
    assert snapshot is not None
    assert snapshot["live"] is False
    assert snapshot["segment_emitted"] == 3
    assert snapshot["segment_dropped"] == 1
    assert snapshot["raw_queue_drop_count"] == 2
    assert snapshot["max_observed_segment_queue_depth"] == 4


def test_refresh_interviewer_raw_drop_count_reads_capture_snapshot(monkeypatch):
    runtime = pipeline._new_interviewer_runtime()

    class _Capture:
        def capture_stats_snapshot(self):
            return {
                "dropped_chunks_count": 5,
                "loopback_discontinuity_count": 2,
                "max_queue_chunk_samples": 4096,
            }

    monkeypatch.setattr(pipeline, "audio_capture", _Capture())

    pipeline._refresh_interviewer_raw_drop_count(runtime)

    assert runtime.raw_queue_drop_count == 5
    assert runtime.loopback_discontinuity_count == 2
    assert runtime.max_raw_chunk_samples == 4096


def test_log_interviewer_chunk_gap_uses_audio_coverage_instead_of_loop_period(monkeypatch):
    runtime = pipeline._new_interviewer_runtime()
    warnings: list[tuple] = []
    monkeypatch.setattr(pipeline._ilog, "warning", lambda *args, **kwargs: warnings.append(args))

    pipeline._log_interviewer_chunk_gap(runtime, 10.0, 0.064)
    pipeline._log_interviewer_chunk_gap(runtime, 10.20, 0.064)
    assert warnings == []

    pipeline._log_interviewer_chunk_gap(runtime, 10.60, 0.064)
    assert warnings
    assert warnings[-1][0] == "INTERVIEWER_CHUNK_GAP gap_ms=%.0f"


def test_audio_capture_drain_chunks_feeds_interviewer_vad_per_chunk(monkeypatch):
    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    cfg = type(
        "Cfg",
        (),
        {
            "position": "",
            "language": "zh",
            "stt_provider": "whisper",
            "silence_threshold": 0.01,
            "silence_duration": 0.0,
            "assist_vad_min_speech_sec": 0.1,
            "assist_vad_max_speech_sec": 5.0,
            "transcription_min_sig_chars": 1,
        },
    )()
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)

    speech = np.ones(1600, dtype=np.float32) * 0.1
    silence = np.zeros(1600, dtype=np.float32)
    audio_batches = [[speech, silence]]
    published: list[str] = []

    def _drain_audio_chunks(timeout=0.1, max_chunks=None):
        if audio_batches:
            return audio_batches.pop(0)
        pipeline._stop_event.set()
        return []

    audio.drain_audio_chunks = _drain_audio_chunks
    audio.get_audio_chunk = lambda timeout=0.1: None
    monkeypatch.setattr(pipeline, "transcribe_with_fallback", lambda *_a, **_k: "逐块问题")
    monkeypatch.setattr(
        pipeline,
        "_append_transcription_fragment",
        lambda _cfg, _session, pub, _now, _force, contiguous=False, seg_started_mono=None, seg_ended_mono=None: published.append(pub),
    )

    pipeline._interview_worker()

    assert published == ["逐块问题"]


def test_interviewer_large_chunk_is_split_into_smaller_vad_feed_chunks(monkeypatch):
    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    cfg = type(
        "Cfg",
        (),
        {
            "position": "",
            "language": "zh",
            "stt_provider": "whisper",
            "silence_threshold": 0.01,
            "silence_duration": 0.0,
            "assist_vad_min_speech_sec": 0.1,
            "assist_vad_max_speech_sec": 5.0,
            "transcription_min_sig_chars": 1,
        },
    )()
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)

    speech = np.ones(1600, dtype=np.float32) * 0.1
    silence = np.zeros(1600, dtype=np.float32)
    audio_batches = [[np.concatenate([speech, silence])]]
    feed_lengths: list[int] = []

    class FakeVAD:
        def __init__(self, *args, **kwargs):
            self.last_flush_reason = "silence"
            self._calls = 0

        def feed(self, chunk):
            feed_lengths.append(len(chunk))
            self._calls += 1
            if self._calls == 10:
                return np.concatenate([speech, silence])
            return None

        def flush(self):
            return None

    def _drain_audio_chunks(timeout=0.1, max_chunks=None):
        if audio_batches:
            return audio_batches.pop(0)
        pipeline._stop_event.set()
        return []

    audio.drain_audio_chunks = _drain_audio_chunks
    audio.get_audio_chunk = lambda timeout=0.1: None
    monkeypatch.setattr(pipeline, "VADBuffer", FakeVAD)
    monkeypatch.setattr(pipeline, "transcribe_with_fallback", lambda *_a, **_k: "拆小帧问题")
    monkeypatch.setattr(
        pipeline,
        "_append_transcription_fragment",
        lambda *_args, **_kwargs: None,
    )

    pipeline._interview_worker()

    assert feed_lengths
    assert max(feed_lengths) <= pipeline._vad_feed_chunk_samples
    assert len(feed_lengths) >= 10


def test_stop_interview_loop_preserves_raw_queue_for_worker_tail_flush(monkeypatch):
    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    class _JoinThread:
        def is_alive(self):
            return False

        def join(self, timeout=None):
            return None

    pipeline._interview_thread = _JoinThread()
    pipeline._candidate_thread = _JoinThread()
    pipeline._interviewer_asr_thread = _JoinThread()
    pipeline._flush_thread = _JoinThread()
    pipeline._set_interviewer_runtime(pipeline._new_interviewer_runtime())
    monkeypatch.setattr(pipeline, "_wait_for_answer_work_idle", lambda _timeout: True)
    monkeypatch.setattr(pipeline, "cancel_answer_work", lambda **_kwargs: None)
    monkeypatch.setattr(pipeline, "_try_flush_asr_merge_buffer", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_try_flush_asr_question_group", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline.review_integration, "on_assist_stop", lambda _session: None)
    monkeypatch.setattr(pipeline, "get_config", lambda: type("Cfg", (), {"assist_stop_answer_wait_sec": 0})())

    pipeline.stop_interview_loop()

    assert audio.stop_calls[0] == "assist"
    assert audio.stop_kwargs[0] == {"clear_queue": False}


def test_worker_drains_remaining_raw_audio_after_stop_before_tail_flush(monkeypatch):
    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    cfg = type(
        "Cfg",
        (),
        {
            "position": "",
            "language": "zh",
            "stt_provider": "whisper",
            "silence_threshold": 0.01,
            "silence_duration": 0.0,
            "assist_vad_min_speech_sec": 0.1,
            "assist_vad_max_speech_sec": 5.0,
            "transcription_min_sig_chars": 1,
        },
    )()
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)

    speech = np.ones(1600, dtype=np.float32) * 0.1
    silence = np.zeros(1600, dtype=np.float32)
    drained_after_stop = {"done": False}
    published: list[str] = []

    def _drain_audio_chunks(timeout=0.1, max_chunks=None):
        if not pipeline._stop_event.is_set():
            pipeline._stop_event.set()
            return []
        if not drained_after_stop["done"]:
            drained_after_stop["done"] = True
            return [speech, silence]
        return []

    audio.drain_audio_chunks = _drain_audio_chunks
    monkeypatch.setattr(pipeline, "transcribe_with_fallback", lambda *_a, **_k: "停止前最后一句")
    monkeypatch.setattr(
        pipeline,
        "_append_transcription_fragment",
        lambda _cfg, _session, pub, _now, _force, contiguous=False, seg_started_mono=None, seg_ended_mono=None: published.append(pub),
    )

    pipeline._interview_worker()

    assert drained_after_stop["done"] is True
    assert published == ["停止前最后一句"]


def _wire_candidate_fakes(monkeypatch, audio_capture, session):
    """打桩 _candidate_worker 的外部依赖 (whisper provider, 远程关, streaming 关)."""
    monkeypatch.setattr(pipeline, "_candidate_audio_capture", audio_capture)
    pipeline._stop_event.clear()
    pipeline._pause_event.clear()
    pipeline._candidate_flush_event.clear()
    monkeypatch.setattr(pipeline, "get_session", lambda: session)
    monkeypatch.setattr(pipeline, "broadcast", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "_preload_candidate_whisper_async", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "stop_interview_loop", lambda **_: None)


def test_candidate_worker_does_not_crash_on_flushed_segment_in_drain_batch(monkeypatch):
    """回归: 候选人 worker 原写法 `vad.feed(vad_chunk) or speech_audio`, 当 feed
    返回多元素 ndarray (一次真正的 flush) 时, `or` 对 ndarray 布尔求值抛 ValueError,
    worker 线程在 except 里被打死 → 该 flush 段永久丢失 + 本场后续候选人音频全漏。
    验证修复后 flush 段能正常 finalize 并发布, 线程不崩。
    """

    class _CandidateAudio:
        SAMPLE_RATE = 16000

        def drain_audio_chunks(self, timeout=0.1, max_chunks=None):
            # 第一轮返回 2s 语音 + 1.3s 静音 (跨过默认 silence_duration=1.2s),
            # 强制 VAD 在本 batch 内 flush 出一段; 之后停录退出。
            speech = np.ones(16000 * 2, dtype=np.float32) * 0.1
            silence = np.zeros(int(16000 * 1.3), dtype=np.float32)
            pipeline._stop_event.set()
            return [np.concatenate([speech, silence])]

        def stop(self, owner=None, **kwargs):
            pass

    session = _FakeSession()
    session.is_recording = True
    _wire_candidate_fakes(monkeypatch, _CandidateAudio(), session)

    cfg = type(
        "Cfg",
        (),
        {
            "candidate_asr_enabled": True,
            "candidate_stt_provider": "whisper",
            "candidate_remote_stt_enabled": False,
            "candidate_whisper_model": "base",
            "candidate_whisper_language": "zh",
            "candidate_streaming_asr_enabled": False,
            "candidate_streaming_asr_interval_ms": 1500,
            "silence_threshold": 0.01,
            "silence_duration": 1.2,
            "position": "",
            "language": "zh",
            "transcription_min_sig_chars": 1,
        },
    )()
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)

    published: list[str] = []

    monkeypatch.setattr(
        pipeline,
        "transcribe_with_fallback",
        lambda *_a, **_k: "候选人完整回答",
    )
    monkeypatch.setattr(
        pipeline,
        "_publish_candidate_transcription",
        lambda _session, text, *_a, **_kw: published.append(text),
    )

    # worker 是 while not _stop_event; 上面 drain 在第一轮就 set 了 stop 且 batch 内
    # 含一次 flush。修复前 `or` 在 flush 段上抛 ValueError, worker 崩溃, publish 为空。
    worker = threading.Thread(target=pipeline._candidate_worker, daemon=True)
    worker.start()
    worker.join(timeout=2.0)

    assert not worker.is_alive(), "候选人 worker 不应被 flush 段阻塞或崩溃"
    assert published == ["候选人完整回答"], (
        "flush 出的段必须被 finalize 并发布, 而非被 `or` 崩溃吞掉"
    )


# ---------- Fix: soundcard 设备断开检测 -----------------------------------


def test_interview_worker_detects_capture_stopped_and_exits(monkeypatch):
    """回归: soundcard _reader 线程异常退出后 audio_capture.is_running=False,
    但主循环只检查 _stop_event, 导致 pipeline 静默空转——设备断开后用户以为
    还在录音, 实际不再采集任何声音 (漏听)。
    修复后主循环检查 is_running, 断开时广播错误并退出。
    """
    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)

    broadcast_log: list[dict] = []
    monkeypatch.setattr(pipeline, "broadcast", lambda data: broadcast_log.append(data))

    # 模拟: 第一轮正常 (无音频), 第二轮标记设备断开
    iter_count = {"n": 0}

    def _chunk_provider():
        iter_count["n"] += 1
        if iter_count["n"] > 1:
            audio._is_running = False
        return None

    audio._chunk_provider = _chunk_provider

    # 用线程 + join(timeout) 防止回归时无限空转卡住测试
    worker = threading.Thread(target=pipeline._interview_worker, daemon=True)
    worker.start()
    worker.join(timeout=3.0)

    assert not worker.is_alive(), (
        "worker 应在设备断开后退出, 而非无限空转 (漏听回归)"
    )
    # 验证广播了错误消息
    error_msgs = [b for b in broadcast_log if b.get("type") == "error"]
    assert any("音频采集异常中断" in b.get("message", "") for b in error_msgs), (
        f"设备断开后应广播错误; 实际 broadcast_log={broadcast_log}"
    )
    # audio.stop 在 finally 里仍应被调用
    assert "assist" in audio.stop_calls


# ---------------------------------------------------------------------------
# 2026-11-04: 连贯语音段判定（contiguous_with_prev）
# ---------------------------------------------------------------------------

def test_interviewer_segment_contiguity_computed_from_gap(monkeypatch):
    """max_speech 硬切/短停顿续说 → 连贯；长停顿与 pause/stop flush → 不连贯。"""
    from types import SimpleNamespace

    session = _FakeSession()
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    runtime = pipeline._new_interviewer_runtime()
    cfg = SimpleNamespace(assist_vad_min_speech_sec=0.3)
    audio = np.zeros(16000, dtype=np.float32)  # 1s >= min 0.3s

    def _build(start, end, reason="silence"):
        return pipeline._maybe_build_interviewer_segment(
            cfg,
            runtime,
            session,
            audio,
            flush_reason=reason,
            segment_started_mono=start,
            segment_ended_mono=end,
        )

    # 首段：无前序 → 不连贯
    assert _build(0.0, 2.0) is True
    seg1 = runtime.segment_queue.get_nowait()
    assert seg1.contiguous_with_prev is False

    # max_speech 硬切后紧接续说（gap≈0，rollover 起点略早也容忍）→ 连贯
    assert _build(1.9, 4.0, reason="max_speech") is True
    seg2 = runtime.segment_queue.get_nowait()
    assert seg2.contiguous_with_prev is True

    # 长停顿（gap 8s，跨题间隔）→ 不连贯
    assert _build(12.0, 14.0) is True
    seg3 = runtime.segment_queue.get_nowait()
    assert seg3.contiguous_with_prev is False

    # pause_flush 属于暂停边界 → 不连贯
    assert _build(14.2, 16.0, reason="pause_flush") is True
    seg4 = runtime.segment_queue.get_nowait()
    assert seg4.contiguous_with_prev is False


def test_interviewer_asr_worker_passes_contiguous_flag_to_merge_buffer(monkeypatch):
    """ASR worker 应把 segment.contiguous_with_prev 透传给 merge buffer。"""
    from types import SimpleNamespace

    captured: list[dict] = []

    def _fake_append(cfg, session, pub, now, force, contiguous=False, seg_started_mono=None, seg_ended_mono=None):
        captured.append({"pub": pub, "contiguous": contiguous})

    monkeypatch.setattr(pipeline, "_append_transcription_fragment", _fake_append)
    monkeypatch.setattr(pipeline, "transcribe_with_fallback", lambda *_a, **_k: "怎么说")
    monkeypatch.setattr(pipeline, "postprocess_interview_transcription", lambda t: t)
    monkeypatch.setattr(
        pipeline, "transcription_for_publish", lambda text, _min: text or None
    )
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    monkeypatch.setattr(
        pipeline,
        "get_config",
        lambda: SimpleNamespace(stt_provider="funasr", position="后端开发", language="Python"),
    )

    session = _FakeSession()
    runtime = pipeline._new_interviewer_runtime()
    segment = pipeline.InterviewerSegment(
        audio=np.ones(1600, dtype=np.float32),
        sample_rate=16000,
        started_mono=1.0,
        ended_mono=3.0,
        audio_sec=2.0,
        flush_reason="silence",
        capture_is_loopback=False,
        contiguous_with_prev=True,
    )
    runtime.segment_queue.put(segment)
    # ASR worker 有会话身份闸（runtime is not _interviewer_runtime 时丢弃 publish，
    # 防幽灵答题）：测试必须把 runtime 注册为当前会话
    pipeline._set_interviewer_runtime(runtime)
    worker = threading.Thread(
        target=pipeline._interviewer_asr_worker,
        args=(runtime, session, SimpleNamespace()),
        daemon=True,
    )
    worker.start()
    try:
        deadline = time.monotonic() + 2.0
        while not captured and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        pipeline._set_interviewer_runtime(None)

    assert len(captured) == 1
    assert captured[0]["contiguous"] is True
    assert captured[0]["pub"] == "怎么说"


def test_stream_feed_cooldown_buffers_without_starting_session(monkeypatch):
    """冷却中/冷却段中过期：继续缓冲但绝不建会话——防"段尾文本"顶掉完整离线转写。"""
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_app_id="",
    )
    runtime = pipeline._new_interviewer_runtime()
    monkeypatch.setattr(pipeline, "_interviewer_stream_engine", object())

    # 冷却中：不解码不建会话，但继续缓冲（首块带语音能量，过计费门控）
    speech_chunk = np.full(320, 0.5, dtype=np.float32)
    silent_chunk = np.zeros(320, dtype=np.float32)
    runtime.stream_failed_until = time.monotonic() + 10
    pipeline._interviewer_stream_feed(runtime, speech_chunk, cfg)
    assert runtime.stream_cache is None
    assert len(runtime.stream_buffer) == 1

    # 冷却在段中过期：头部没进过会话，保持纯缓冲（整段让给离线）
    runtime.stream_failed_until = 0
    pipeline._interviewer_stream_feed(runtime, silent_chunk, cfg)
    assert runtime.stream_cache is None
    assert len(runtime.stream_buffer) == 2

    # finalize 见 cache 为空 → 空串（整段走离线），且不触发空结果冷却
    assert pipeline._interviewer_stream_finalize(runtime, cfg, "silence") == ""
    assert runtime.stream_failed_until == 0


def test_stream_feed_does_not_open_session_on_post_segment_silence(monkeypatch):
    """段后静音的块不能建会话，也不能把 stream_fed_samples 顶起来。

    真实时序：上一段 detach 清空 cache 后，采集线程还会继续喂 1.1~3.0s 静音。
    旧实现会在这里建会话并解码若干次静音（实测 1.8s → fed=28800），于是段首
    重试条件 `not stream_fed_samples` 从第二段起恒假——11-20 加的段首重试
    在线上等于死代码。会话必须等到本段第一个有声块再建。
    """
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_app_id="",
        silence_threshold=0.01,
    )
    runtime = pipeline._new_interviewer_runtime()
    monkeypatch.setattr(pipeline, "_interviewer_stream_engine", object())
    monkeypatch.setattr(pipeline, "_stream_pool_take", lambda _cfg: (None, 0.0))
    monkeypatch.setattr(pipeline, "_stream_pool_prewarm", lambda _cfg: None)
    decoded: list = []
    monkeypatch.setattr(
        pipeline,
        "_stream_decode",
        lambda *a, **k: decoded.append(1) or "不该被调用",
    )

    for _ in range(9):  # 1.8s 静音
        pipeline._interviewer_stream_feed(runtime, np.zeros(3200, dtype=np.float32), cfg)

    assert runtime.stream_cache is None
    assert runtime.stream_fed_samples == 0
    assert decoded == []


def test_stream_retry_fires_on_first_voiced_chunk_after_silence(monkeypatch):
    """段首第一个有声块撞死会话时必须重试——按真实「detach 后静音」顺序。

    这是 11-20 那场 7 次 STREAM_FAIL 里 5 次的实际形态（会话在候选人作答
    30~60s 间被服务端静默收掉），也是流式覆盖率能否过 70% 的关键。
    """
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_app_id="",
        silence_threshold=0.01,
    )
    runtime = pipeline._new_interviewer_runtime()
    monkeypatch.setattr(pipeline, "_interviewer_stream_engine", object())
    monkeypatch.setattr(pipeline, "_stream_pool_take", lambda _cfg: (None, 0.0))
    monkeypatch.setattr(pipeline, "_stream_pool_prewarm", lambda _cfg: None)

    calls: list[int] = []

    def fake_decode(_engine, audio, cache, is_final=False, cfg=None):
        calls.append(len(audio))
        if len(calls) == 1:
            raise ConnectionError("session closed by server")
        cache["doubao_session"] = object()
        return "好的"

    monkeypatch.setattr(pipeline, "_stream_decode", fake_decode)

    for _ in range(9):
        pipeline._interviewer_stream_feed(runtime, np.zeros(3200, dtype=np.float32), cfg)
    pipeline._interviewer_stream_feed(runtime, np.full(3200, 0.5, dtype=np.float32), cfg)

    assert len(calls) == 2, "段首第一次喂失败必须重开会话补喂"
    assert runtime.stream_retry_done is True
    assert runtime.stream_failed_until == 0, "重试成功不该落冷却"


def test_stream_failure_cooldown_duration_follows_provider():
    from types import SimpleNamespace

    doubao = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_app_id="",
    )
    funasr = SimpleNamespace(stt_provider="funasr")
    # 起点从 120s 降到 15s：一次抖动只该让当前段退离线，不该停两分钟
    assert pipeline._stream_failure_cooldown_sec(doubao) == 15.0
    assert pipeline._stream_failure_cooldown_sec(funasr) == 10.0


def test_stream_failure_cooldown_backs_off_and_caps():
    """连续失败才翻倍，且封顶；成功一次由调用方把 streak 清零。"""
    from types import SimpleNamespace

    doubao = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_app_id="",
    )
    seq = [pipeline._stream_failure_cooldown_sec(doubao, n) for n in range(6)]
    assert seq[0] == 15.0
    assert seq[1] == 30.0
    assert seq[2] == 60.0
    # 封顶 60s：不能无限翻倍成「一场面试都别再用流式」
    assert all(v <= pipeline._STREAM_FAILURE_COOLDOWN_MAX_SEC for v in seq)
    assert seq[-1] == 60.0


def test_stream_provider_gate_rejects_app_id_only():
    from types import SimpleNamespace

    app_id_only = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="",
        doubao_stt_access_token="",
        doubao_stt_app_id="12345",
    )
    assert pipeline._interviewer_stream_provider(app_id_only) == ""


def test_stream_empty_result_cooldown_skips_short_segments(monkeypatch):
    """碎段拿空是召回问题、不是服务端异常：段长 < 2s 不进 30s 空结果冷却。

    2026-11-16 那场 541 段里 64% 只有 1~2 秒（豆包在这个长度上几乎必定返回空，
    实测 1.0s 全空、1.5s 只出半句）。37 次空结果冷却累计把流式停了 33% 的时长，
    形成「段碎→空→冷却→只能离线整段→更慢→段更碎」的正反馈。
    """
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_app_id="",
    )

    class _EmptyEngine:
        def transcribe_stream_chunk(self, audio, cache, is_final=False):
            return ""

    monkeypatch.setattr(pipeline, "_get_stream_engine", lambda _cfg: _EmptyEngine())

    def _prime(runtime, seconds: float) -> None:
        runtime.stream_cache = {"doubao_session": None}
        runtime.stream_cache_created_mono = 0.0
        runtime.stream_buffer = [np.full(int(16000 * seconds), 0.5, dtype=np.float32)]

    runtime = pipeline._new_interviewer_runtime()

    # 1.2s 碎段：空结果只退离线，不惩罚后续段
    _prime(runtime, 1.2)
    assert pipeline._interviewer_stream_finalize(runtime, cfg, "silence") == ""
    assert runtime.stream_failed_until == 0.0

    # 3.0s 正常段：空结果仍按「服务端异常」冷却，避免每段白等 finish 超时
    _prime(runtime, 3.0)
    assert pipeline._interviewer_stream_finalize(runtime, cfg, "silence") == ""
    assert runtime.stream_failed_until > time.monotonic()


class _FakeDoubaoSession:
    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1


def test_stream_finish_is_detached_from_capture_thread(monkeypatch):
    """定稿必须能从采集线程摘下来：摘的时候不 close、不阻塞，收尾交给 worker。

    11-16 那场 44 个流式段里有 28 个后面紧跟 265~850ms 的 INTERVIEWER_CHUNK_GAP，
    就是 finish 在采集线程上等服务端回包时把音频循环卡住了。
    """
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_app_id="",
    )

    class _Engine:
        def transcribe_stream_chunk(self, audio, cache, is_final=False):
            # FunASR 增量语义：只返回这一片的新增文本（豆包返回全量，此时 parts 为空）
            assert is_final is True
            return "性能优化？"

    monkeypatch.setattr(pipeline, "_get_stream_engine", lambda _cfg: _Engine())

    runtime = pipeline._new_interviewer_runtime()
    session = _FakeDoubaoSession()
    runtime.stream_cache = {"doubao_session": session}
    runtime.stream_cache_created_mono = 0.0
    runtime.stream_parts = ["你做过哪些"]
    runtime.stream_buffer = [np.full(1600, 0.5, dtype=np.float32)]
    runtime.stream_buffer_samples = 1600

    task = pipeline._detach_stream_finish(
        runtime, "silence", segment_started_mono=1.0
    )
    assert task is not None
    # 摘完 runtime 立刻干净（下一段可以马上建新会话），但会话还没被关
    assert runtime.stream_cache is None
    assert runtime.stream_parts == []
    assert runtime.stream_buffer == []
    assert session.closed == 0

    text = pipeline._finish_stream_task(
        runtime, cfg, task, segment_audio_sec=3.2
    )
    assert text == "你做过哪些性能优化？"
    # 收尾后才关，且只关一次
    assert session.closed == 1
    assert runtime.stream_fail_streak == 0


def test_stream_empty_gate_uses_segment_length_not_leftover_tail(monkeypatch):
    """空结果门槛必须按整段语音长度判：tail 每 600ms 就被解码抽干，只剩 0~0.6s。

    旧实现把 tail 长度当段长跟 2s 门槛比，门槛永远不成立 → 真降级不冷却、
    也不打日志（11-16 那场 37 次空结果全部静默）。
    """
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_app_id="",
    )

    class _EmptyEngine:
        def transcribe_stream_chunk(self, audio, cache, is_final=False):
            return ""

    monkeypatch.setattr(pipeline, "_get_stream_engine", lambda _cfg: _EmptyEngine())

    runtime = pipeline._new_interviewer_runtime()
    runtime.stream_cache = {"doubao_session": _FakeDoubaoSession()}
    runtime.stream_cache_created_mono = 0.0
    task = pipeline._detach_stream_finish(runtime, "silence")

    # tail 只有 0.1s，但整段是 3.0s → 按段长判，应该进冷却
    assert pipeline._finish_stream_task(
        runtime, cfg, task, segment_audio_sec=3.0
    ) == ""
    assert runtime.stream_failed_until > time.monotonic()
    # 空结果计在独立的 empty streak 上，不污染网络失败退避（两类故障基数不同）
    assert runtime.stream_empty_streak == 1
    assert runtime.stream_fail_streak == 0


def test_stream_empty_cooldown_starts_at_three_seconds():
    """空结果冷却起点 3s：等于「下一段立刻重试」，不再一停 30s。"""
    assert pipeline._STREAM_EMPTY_COOLDOWN_SEC == 3.0
    assert pipeline._stream_backoff_sec(
        pipeline._STREAM_EMPTY_COOLDOWN_SEC, 0, cap=30.0
    ) == 3.0
    assert pipeline._stream_backoff_sec(
        pipeline._STREAM_EMPTY_COOLDOWN_SEC, 4, cap=30.0
    ) == 30.0


def test_interviewer_asr_worker_finishes_detached_stream(monkeypatch):
    """worker 必须消费 segment.stream_finish_task：走流式就不该再跑离线整段转写。"""
    from types import SimpleNamespace

    captured: list[dict] = []
    offline_calls: list[int] = []

    def _fake_append(cfg, session, pub, now, force, contiguous=False, **kwargs):
        captured.append({"pub": pub})

    def _fake_offline(*_a, **_k):
        offline_calls.append(1)
        return "离线结果"

    monkeypatch.setattr(pipeline, "_append_transcription_fragment", _fake_append)
    monkeypatch.setattr(pipeline, "transcribe_with_fallback", _fake_offline)
    monkeypatch.setattr(pipeline, "postprocess_interview_transcription", lambda t: t)
    monkeypatch.setattr(
        pipeline, "transcription_for_publish", lambda text, _min: text or None
    )
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    monkeypatch.setattr(
        pipeline,
        "get_config",
        lambda: SimpleNamespace(
            stt_provider="doubao",
            doubao_stt_api_key="k",
            doubao_stt_access_token="",
            doubao_stt_app_id="",
            position="后端开发",
            language="Python",
        ),
    )

    class _Engine:
        def transcribe_stream_chunk(self, audio, cache, is_final=False):
            return "你做过哪些性能优化？"

    monkeypatch.setattr(pipeline, "_get_stream_engine", lambda _cfg: _Engine())

    session = _FakeSession()
    runtime = pipeline._new_interviewer_runtime()
    task = pipeline._StreamFinishTask(
        cache={"doubao_session": None},
        parts=[],
        tail=np.zeros(160, dtype=np.float32),
        tail_audio_sec=0.01,
    )
    runtime.segment_queue.put(
        pipeline.InterviewerSegment(
            audio=np.ones(1600, dtype=np.float32),
            sample_rate=16000,
            started_mono=1.0,
            ended_mono=3.0,
            audio_sec=2.0,
            flush_reason="silence",
            capture_is_loopback=False,
            stream_finish_task=task,
        )
    )
    pipeline._set_interviewer_runtime(runtime)
    worker = threading.Thread(
        target=pipeline._interviewer_asr_worker,
        args=(runtime, session, SimpleNamespace()),
        daemon=True,
    )
    worker.start()
    try:
        deadline = time.monotonic() + 2.0
        while not captured and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        pipeline._set_interviewer_runtime(None)

    assert captured and captured[0]["pub"] == "你做过哪些性能优化？"
    assert offline_calls == []


def test_interviewer_asr_worker_publishes_in_enqueue_order(monkeypatch):
    """转写可并发，发布必须按入队顺序：组句器不是线程安全的，乱序会拼错句。

    11-16 那场 509 个离线段单线程串行转写（队列 p90 积压 16s），改成并发后
    唯一新增的风险就是「快的后段先发布」，这里用「第一段故意慢」反证。
    """
    from types import SimpleNamespace

    published: list[str] = []
    starts: dict[float, float] = {}

    def _fake_transcribe(runtime, segment):
        starts[segment.audio_sec] = time.monotonic()
        # 第一段（2.0s）慢 0.25s，第二段（3.0s）立即返回
        time.sleep(0.25 if segment.audio_sec < 2.5 else 0.0)
        return f"seg{int(segment.audio_sec)}", (0.0, 10.0, 0.0, False)

    def _fake_append(cfg, session, pub, now, force, contiguous=False, **kwargs):
        published.append(pub)

    monkeypatch.setattr(pipeline, "_transcribe_interviewer_segment", _fake_transcribe)
    monkeypatch.setattr(pipeline, "_append_transcription_fragment", _fake_append)
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    monkeypatch.setattr(
        pipeline,
        "get_config",
        lambda: SimpleNamespace(
            stt_provider="doubao",
            position="后端开发",
            language="Python",
            transcription_min_sig_chars=2,
        ),
    )

    runtime = pipeline._new_interviewer_runtime()
    for audio_sec in (2.0, 3.0):
        runtime.segment_queue.put(
            pipeline.InterviewerSegment(
                audio=np.ones(int(audio_sec * 1600), dtype=np.float32),
                sample_rate=16000,
                started_mono=1.0,
                ended_mono=1.0 + audio_sec,
                audio_sec=audio_sec,
                flush_reason="silence",
                capture_is_loopback=False,
            )
        )
    pipeline._set_interviewer_runtime(runtime)
    worker = threading.Thread(
        target=pipeline._interviewer_asr_worker,
        args=(runtime, _FakeSession(), SimpleNamespace(interviewer_asr_concurrency=2)),
        daemon=True,
    )
    worker.start()
    try:
        deadline = time.monotonic() + 3.0
        while len(published) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        pipeline._set_interviewer_runtime(None)
        worker.join(timeout=1.0)

    assert published == ["seg2", "seg3"]
    # 两段转写确实是并发的：串行时第二段要等第一段那 0.25s 睡完才开始
    assert abs(starts[3.0] - starts[2.0]) < 0.15


def _doubao_cfg():
    from types import SimpleNamespace

    return SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_resource_id="",
        doubao_stt_boosting_table_id="",
        silence_threshold=0.02,
        language="Python",
        interviewer_streaming_asr=True,
        interviewer_asr_concurrency=3,
    )


class _FakeStreamSession:
    def __init__(self, finished: bool = False):
        self.closed = 0
        self._finished = finished

    def probe_finished(self) -> bool:
        return self._finished

    def close(self) -> None:
        self.closed += 1


def test_stream_pool_hit_reuses_prewarmed_session(monkeypatch):
    """预热池命中时段首不该再握手，且建连时刻要用真实的（不是命中时刻）。

    detach_stream_finish 用 stream_cache_created_mono 判定「段头是否早于会话」，
    池里的会话比段还早，用命中时刻会被判成「只覆盖段尾」→ 白丢一次流式。
    """
    cfg = _doubao_cfg()
    pipeline._stream_pool_clear()
    session = _FakeStreamSession()
    created = time.monotonic() - 0.6
    pipeline._stream_pool_key = pipeline._interviewer_stream_engine_key(cfg)
    pipeline._stream_pool_ready.append((session, created))

    monkeypatch.setattr(pipeline, "_interviewer_stream_engine", object())
    monkeypatch.setattr(pipeline, "_stream_pool_prewarm", lambda _cfg: None)

    runtime = pipeline._new_interviewer_runtime()
    pipeline._interviewer_stream_feed(
        runtime, np.full(1600, 0.1, dtype=np.float32), cfg
    )

    assert runtime.stream_cache["doubao_session"] is session
    assert abs(runtime.stream_cache_created_mono - created) < 1e-6
    assert session.closed == 0


def test_stream_pool_drops_stale_session():
    """空闲过久（服务端已等包收尾）的会话必须丢弃并关闭，不能拿去喂音频。"""
    cfg = _doubao_cfg()
    pipeline._stream_pool_clear()
    session = _FakeStreamSession()
    pipeline._stream_pool_key = pipeline._interviewer_stream_engine_key(cfg)
    pipeline._stream_pool_ready.append(
        (session, time.monotonic() - pipeline._STREAM_POOL_MAX_AGE_SEC - 5)
    )

    assert pipeline._stream_pool_take(cfg) == (None, 0.0)
    assert session.closed == 1


def test_stream_pool_discards_server_closed_session(monkeypatch):
    """服务端已回结束帧的会话：probe 必须拦住，否则整段音频进 _dropped_samples。"""
    cfg = _doubao_cfg()
    pipeline._stream_pool_clear()
    session = _FakeStreamSession(finished=True)
    pipeline._stream_pool_key = pipeline._interviewer_stream_engine_key(cfg)
    pipeline._stream_pool_ready.append((session, time.monotonic()))

    monkeypatch.setattr(pipeline, "_interviewer_stream_engine", object())
    monkeypatch.setattr(pipeline, "_stream_pool_prewarm", lambda _cfg: None)

    runtime = pipeline._new_interviewer_runtime()
    pipeline._interviewer_stream_feed(
        runtime, np.full(1600, 0.1, dtype=np.float32), cfg
    )

    assert "doubao_session" not in runtime.stream_cache
    assert session.closed == 1


def test_stream_feed_retries_when_first_chunk_hits_dead_session(monkeypatch):
    """段首第一次喂音频撞上死会话（池里那条在候选人作答期间被服务端收掉）：
    必须当场重开一条会话补喂，不能直接判整段离线。

    2026-11-20 那场 37 段里 31 段走离线、ASR 中位 1.9s（最长 6.7s），
    是「面试官停下到首字」中位 2.8s 的主要来源；7 次 STREAM_FAIL 里
    5 次落在段首第一次喂。
    """
    cfg = _doubao_cfg()
    pipeline._stream_pool_clear()
    pipeline._stream_pool_key = pipeline._interviewer_stream_engine_key(cfg)
    pipeline._stream_pool_ready.append((_FakeStreamSession(), time.monotonic()))

    monkeypatch.setattr(pipeline, "_interviewer_stream_engine", object())
    monkeypatch.setattr(pipeline, "_stream_pool_prewarm", lambda _cfg: None)

    calls: list[int] = []

    def fake_decode(engine, audio, cache, *, is_final, cfg):
        calls.append(int(audio.size))
        if len(calls) == 1:
            raise RuntimeError("socket is already closed.")
        return ""

    monkeypatch.setattr(pipeline, "_stream_decode", fake_decode)

    runtime = pipeline._new_interviewer_runtime()
    runtime.stream_last_speech_mono = time.monotonic()
    chunk = np.full(3200, 0.5, dtype=np.float32)  # 豆包粒度 200ms，够触发一次解码
    pipeline._interviewer_stream_feed(runtime, chunk, cfg)

    assert len(calls) == 2, "段首失败应重开会话重试一次"
    assert runtime.stream_cache is not None and "doubao_session" not in runtime.stream_cache
    assert runtime.stream_fail_streak == 0
    assert runtime.stream_failed_until == 0.0


def test_stream_feed_does_not_retry_after_audio_already_fed(monkeypatch):
    """已经喂进去过音频再断（段中途掉线）：不能重试。

    豆包 feed 不返回文本，若只按「有没有解出文本」判重试，会把「第 5 块才断」
    误判成「还没开始」，重开会话后只剩段尾文本、题目残缺——比整段离线更糟。
    """
    cfg = _doubao_cfg()
    pipeline._stream_pool_clear()
    pipeline._stream_pool_key = pipeline._interviewer_stream_engine_key(cfg)
    pipeline._stream_pool_ready.append((_FakeStreamSession(), time.monotonic()))

    monkeypatch.setattr(pipeline, "_interviewer_stream_engine", object())
    monkeypatch.setattr(pipeline, "_stream_pool_prewarm", lambda _cfg: None)

    calls: list[int] = []

    def fake_decode(engine, audio, cache, *, is_final, cfg):
        calls.append(int(audio.size))
        if len(calls) == 2:
            raise RuntimeError("Connection to remote host was lost.")
        return ""

    monkeypatch.setattr(pipeline, "_stream_decode", fake_decode)

    runtime = pipeline._new_interviewer_runtime()
    runtime.stream_last_speech_mono = time.monotonic()
    chunk = np.full(3200, 0.5, dtype=np.float32)
    pipeline._interviewer_stream_feed(runtime, chunk, cfg)  # 第一块成功
    pipeline._interviewer_stream_feed(runtime, chunk, cfg)  # 第二块掉线

    assert len(calls) == 2, "段中途掉线不该重开会话"
    assert runtime.stream_cache is None
    assert runtime.stream_failed_until > 0.0


def test_stream_pool_clears_on_engine_key_change():
    """凭证/热词表换了，池里按旧配置建的会话不能再用。"""
    cfg = _doubao_cfg()
    pipeline._stream_pool_clear()
    session = _FakeStreamSession()
    pipeline._stream_pool_key = ("doubao", "old-key")
    pipeline._stream_pool_ready.append((session, time.monotonic()))

    assert pipeline._stream_pool_take(cfg) == (None, 0.0)
    assert session.closed == 1
    assert pipeline._stream_pool_key == pipeline._interviewer_stream_engine_key(cfg)


def test_detach_resets_per_segment_retry_flags():
    """段尾摘走会话时必须清掉「本段已喂采样点数 / 已重试过」。

    这两个字段是「段内」状态：不随 detach 清零的话，第二段起段首撞上死会话
    就再也不重试（重试只对整场第一段有效），而 11-20 那场 5 次段首失败
    有 4 次发生在第二段之后。
    """
    runtime = pipeline._new_interviewer_runtime()
    runtime.stream_cache = {"doubao_session": _FakeStreamSession()}
    runtime.stream_cache_created_mono = time.monotonic()
    runtime.stream_buffer = [np.full(1600, 0.1, dtype=np.float32)]
    runtime.stream_fed_samples = 6400
    runtime.stream_retry_done = True

    task = pipeline._detach_stream_finish(
        runtime, "silence", segment_started_mono=time.monotonic()
    )

    assert task is not None
    assert runtime.stream_fed_samples == 0, "下一段的段首重试会被旧值挡掉"
    assert runtime.stream_retry_done is False


# ---------------------------------------------------------------------------
# 2026-11-18 修复回归：预热池 stale 重建 / 成功解除冷却 / streak 拆分 /
# 按 key 冷却 / 遗孤队列释放
# ---------------------------------------------------------------------------


def test_stream_pool_prewarm_rebuilds_when_stale(monkeypatch):
    """池里挂着过期会话时 prewarm 必须摘掉重建，而不是被「池非空」挡住。

    旧实现：候选人作答期 >30s 没有面试官语音，stale 会话占位、prewarm 永不
    刷新 → 下一段 take 判过期丢弃 → 现场内联握手卡采集线程（CHUNK_GAP 复现）。
    """
    cfg = _doubao_cfg()
    pipeline._stream_pool_clear()
    stale = _FakeStreamSession()
    pipeline._stream_pool_key = pipeline._interviewer_stream_engine_key(cfg)
    pipeline._stream_pool_ready.append(
        (stale, time.monotonic() - pipeline._STREAM_POOL_MAX_AGE_SEC - 1)
    )

    fresh = _FakeStreamSession()

    class _Engine:
        def new_session(self):
            return fresh

    monkeypatch.setattr(pipeline, "_get_stream_engine", lambda _cfg: _Engine())
    pipeline._stream_pool_prewarm(cfg)

    # prewarm 在后台线程建连：轮询等待 handoff
    deadline = time.monotonic() + 2.0
    while not pipeline._stream_pool_ready and time.monotonic() < deadline:
        time.sleep(0.02)
    try:
        assert stale.closed == 1  # 过期会话被摘出并关闭
        assert fresh.closed == 0
        assert pipeline._stream_pool_ready[0][0] is fresh  # 新会话入池
    finally:
        pipeline._stream_pool_clear()


def test_stream_pool_prewarm_skips_when_fresh_session_present():
    """池里有新鲜会话时 prewarm 不重复建连（占连接/计费）。"""
    cfg = _doubao_cfg()
    pipeline._stream_pool_clear()
    session = _FakeStreamSession()
    pipeline._stream_pool_key = pipeline._interviewer_stream_engine_key(cfg)
    pipeline._stream_pool_ready.append((session, time.monotonic()))

    pipeline._stream_pool_prewarm(cfg)

    assert pipeline._stream_pool_ready[0][0] is session
    assert session.closed == 0
    pipeline._stream_pool_clear()
    assert session.closed == 1


def test_stream_pool_max_age_within_server_idle_window():
    """max_age 必须压在服务端空闲容忍线（约 45s）之内，且不能过短。

    2026-11-18 三场真实面试对账：放宽到 120s 后池命中 idle max 117s，
    复用被服务端掐掉的会话 → 14 次连接丢失，流式覆盖率打回 2%。
    probe 有 TOCTOU 窗口挡不住，只能把上限压到线下（40s）。
    下限 30s 防止回退到过短值（段间隔 1.3s、连续提问间隔 ~2s，30s 已够）。
    """
    assert 30.0 <= pipeline._STREAM_POOL_MAX_AGE_SEC <= 45.0


def test_stream_success_clears_failed_until_and_both_streaks(monkeypatch):
    """定稿成功 = 流式链路当下可用：失败设的冷却要解除，两类 streak 都清零。

    旧实现只清 streak 不清 failed_until——并发转写下段 A 失败设的 15s 冷却
    会把段 B（成功）之后明明可用的段压在离线上直到超时。成功清零发生在
    worker 的 _finish_stream_task（feed 在冷却中不解码，属正确行为）。
    """
    from types import SimpleNamespace

    cfg = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="k",
        doubao_stt_access_token="",
        doubao_stt_app_id="",
    )

    class _Engine:
        def transcribe_stream_chunk(self, audio, cache, is_final=False):
            return "定稿文本"

    monkeypatch.setattr(pipeline, "_get_stream_engine", lambda _cfg: _Engine())

    runtime = pipeline._new_interviewer_runtime()
    runtime.stream_failed_until = time.monotonic() + 60.0
    runtime.stream_fail_streak = 2
    runtime.stream_empty_streak = 3
    task = pipeline._StreamFinishTask(
        cache={"doubao_session": _FakeStreamSession()},
        parts=[],
        tail=np.zeros(160, dtype=np.float32),
        tail_audio_sec=0.01,
    )

    assert pipeline._finish_stream_task(runtime, cfg, task) == "定稿文本"
    assert runtime.stream_failed_until == 0.0
    assert runtime.stream_fail_streak == 0
    assert runtime.stream_empty_streak == 0
    assert task.cache["doubao_session"].closed == 1


def test_stream_enabled_cooldown_is_key_scoped(monkeypatch):
    """preload 失败冷却只禁同 engine_key：热切 provider 不该被牵连 1 小时。"""
    from types import SimpleNamespace

    bad_cfg = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="dead",
        interviewer_streaming_asr=True,
    )
    good_cfg = SimpleNamespace(
        stt_provider="doubao",
        doubao_stt_api_key="live",
        interviewer_streaming_asr=True,
    )
    monkeypatch.setattr(
        pipeline,
        "_stream_engine_failed_key",
        pipeline._interviewer_stream_engine_key(bad_cfg),
    )
    monkeypatch.setattr(
        pipeline, "_stream_engine_failed_until", time.monotonic() + 3600.0
    )

    assert pipeline._interviewer_stream_enabled(bad_cfg) is False
    assert pipeline._interviewer_stream_enabled(good_cfg) is True


def test_worker_drains_orphan_queue_on_generation_change(monkeypatch):
    """worker 换代退场时，队列里未消费段携带的流式会话必须被释放。

    identity-break 直接退出后 shutdown 只等已提交 future，残留段的
    stream_finish_task.cache 无人 close 会悬到 GC。
    """
    from types import SimpleNamespace

    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    monkeypatch.setattr(pipeline, "_transcribe_interviewer_segment", None)

    old_runtime = pipeline._new_interviewer_runtime()
    new_runtime = pipeline._new_interviewer_runtime()
    task = pipeline._StreamFinishTask(
        cache={"doubao_session": _FakeStreamSession()},
        parts=[],
        tail=np.zeros(160, dtype=np.float32),
        tail_audio_sec=0.01,
    )
    orphan = pipeline.InterviewerSegment(
        audio=np.ones(1600, dtype=np.float32),
        sample_rate=16000,
        started_mono=1.0,
        ended_mono=3.0,
        audio_sec=2.0,
        flush_reason="silence",
        capture_is_loopback=False,
        stream_finish_task=task,
    )
    old_runtime.segment_queue.put(orphan)

    # 全局已是新会话：worker 一进循环就 identity-break，残留段在 finally 被 drain
    pipeline._set_interviewer_runtime(new_runtime)
    session = _FakeSession()
    worker = threading.Thread(
        target=pipeline._interviewer_asr_worker,
        args=(old_runtime, session, SimpleNamespace()),
        daemon=True,
    )
    worker.start()
    deadline = time.monotonic() + 2.0
    while old_runtime.segment_queue.unfinished_tasks and time.monotonic() < deadline:
        worker.join(timeout=0.05)
    worker.join(timeout=2.0)

    assert orphan.stream_finish_task.cache["doubao_session"].closed == 1
    assert old_runtime.segment_queue.unfinished_tasks == 0
    assert not worker.is_alive()


def _done_future(text="seg"):
    from concurrent.futures import Future

    fut: Future = Future()
    fut.set_result((text, (0.0, 10.0, 0.0, False)))
    return fut


def _pending_future():
    from concurrent.futures import Future

    return Future()  # 没 set_result：模拟还在转写


def _seg(start: float, end: float):
    return pipeline.InterviewerSegment(
        audio=np.zeros(16, dtype=np.float32),
        sample_rate=16000,
        started_mono=start,
        ended_mono=end,
        audio_sec=end - start,
        flush_reason="silence",
        capture_is_loopback=False,
    )


def test_take_publish_batch_merges_adjacent_ready_segments():
    """相邻且已完成的段要一起发布，否则一句话会被拆成两题。

    11-18 两场实测：相邻两段的发布间隔只有 3 / 116 / 187 / 217ms。逐段发布
    时第一段一进组装器就被「文本迟到」的静音兜底立刻结算，第二段只能另起
    一题——这就是「一题拆成多题」的直接成因。
    """
    from collections import deque
    from types import SimpleNamespace

    cfg = SimpleNamespace(assist_utterance_split_gap_sec=1.2)
    pending = deque([(_seg(1.0, 3.0), _done_future("seg2")), (_seg(3.2, 5.0), _done_future("seg1"))])
    batch = pipeline._take_publish_batch(pending, cfg)
    assert len(batch) == 2
    assert list(pending) == []


def test_take_publish_batch_keeps_distant_segments_apart():
    """语音间隔超过换句阈值的是两个独立问题，不能合并。"""
    from collections import deque
    from types import SimpleNamespace

    cfg = SimpleNamespace(assist_utterance_split_gap_sec=1.2)
    pending = deque([(_seg(1.0, 3.0), _done_future()), (_seg(5.5, 7.0), _done_future())])
    batch = pipeline._take_publish_batch(pending, cfg)
    assert len(batch) == 1
    assert len(pending) == 1  # 第二段留在队里，下一轮再发


def test_take_publish_batch_does_not_wait_for_unfinished_transcription():
    """后一段还没转写完时立刻发前一段，不为合并拖慢链路。"""
    from collections import deque
    from types import SimpleNamespace

    cfg = SimpleNamespace(assist_utterance_split_gap_sec=1.2)
    pending = deque([(_seg(1.0, 3.0), _done_future()), (_seg(3.2, 5.0), _pending_future())])
    batch = pipeline._take_publish_batch(pending, cfg)
    assert len(batch) == 1
    assert len(pending) == 1


def test_publish_interviewer_batch_pushes_once(monkeypatch):
    """一批相邻段只推一次，文本拼在一起、区间覆盖整批。"""
    from types import SimpleNamespace

    pushed: list[dict] = []

    def _fake_append(cfg, session, pub, now, force, contiguous=False, **kwargs):
        pushed.append({"pub": pub, **kwargs})

    monkeypatch.setattr(pipeline, "_append_transcription_fragment", _fake_append)
    monkeypatch.setattr(
        pipeline,
        "get_config",
        lambda: SimpleNamespace(stt_provider="doubao", transcription_min_sig_chars=2),
    )

    pipeline._publish_interviewer_batch(
        None,
        [
            (_seg(1.0, 3.0), "我们看项目，如果正常情况一般是不加班的。", (0.0, 10.0, 0.0, False)),
            (_seg(3.2, 5.0), "我们加班是有加班转调休的制度的。", (0.0, 10.0, 0.0, False)),
        ],
    )

    assert len(pushed) == 1
    assert "不加班" in pushed[0]["pub"]
    assert "调休" in pushed[0]["pub"]
    assert pushed[0]["seg_started_mono"] == 1.0
    assert pushed[0]["seg_ended_mono"] == 5.0


def test_publish_reports_remaining_backlog_to_assembler(monkeypatch):
    """发布某一段时，必须把「后面还排着段」告诉组装器。

    11-18 两场：同一句话被 VAD 切成两段，第一段发布时 pending 报 0，静音
    兜底立刻结算，第二段只能另起一题——一题拆两题。worker 是「取出 → 等
    转写 → task_done → publish」，发布时当前段已销账，不能再减 1。
    """
    from types import SimpleNamespace

    seen: list[dict] = []

    def _fake_push(
        cfg,
        *,
        text,
        source,
        seg_start_mono,
        seg_end_mono,
        now_mono=None,
        water_mono=None,
        voice_active=False,
        stt_pending=0,
    ):
        seen.append({"text": text, "pending": stt_pending})
        return []

    def _fake_transcribe(runtime, segment):
        return f"seg{int(segment.audio_sec)}", (0.0, 10.0, 0.0, False)

    monkeypatch.setattr(pipeline._utterance_assembler, "push", _fake_push)
    monkeypatch.setattr(pipeline, "_transcribe_interviewer_segment", _fake_transcribe)
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    monkeypatch.setattr(
        pipeline,
        "get_config",
        lambda: SimpleNamespace(
            stt_provider="doubao",
            position="后端开发",
            language="Python",
            transcription_min_sig_chars=2,
            assist_utterance_split_gap_sec=1.2,
            auto_detect=True,
        ),
    )

    class _Session:
        is_recording = True
        is_paused = False
        capture_is_loopback = False

        def add_transcription(self, _text):
            pass

    runtime = pipeline._new_interviewer_runtime()
    # 两段隔了 5s（真换句），不会并批：第一段发布时段二还在队列里
    for started, ended in ((1.0, 4.0), (9.0, 12.0)):
        runtime.segment_queue.put(
            pipeline.InterviewerSegment(
                audio=np.ones(int((ended - started) * 1600), dtype=np.float32),
                sample_rate=16000,
                started_mono=started,
                ended_mono=ended,
                audio_sec=ended - started,
                flush_reason="silence",
                capture_is_loopback=False,
            )
        )
    pipeline._set_interviewer_runtime(runtime)
    worker = threading.Thread(
        target=pipeline._interviewer_asr_worker,
        args=(runtime, _Session(), SimpleNamespace(interviewer_asr_concurrency=2)),
        daemon=True,
    )
    worker.start()
    try:
        deadline = time.monotonic() + 3.0
        while len(seen) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        pipeline._set_interviewer_runtime(None)
        worker.join(timeout=1.0)

    assert len(seen) == 2
    assert seen[0]["pending"] == 1  # 发布第一段时段二还在队里，不能报 0
    assert seen[1]["pending"] == 0  # 最后一段发完，确实没人了


def test_job_description_survives_start_and_is_cleared_on_stop(monkeypatch):
    """开录不能清 JD（用户是开录前粘贴的），结束面试必须清（下一场不带着用）。

    start_nonblocking 内部会先调 stop_interview_loop 做兜底清理；早期实现把
    JD 清空写进了那个函数里，结果「粘贴 JD → 点开始」直接把 JD 抹掉，整场
    答案都没参考 JD。
    """
    audio = _RecordingAudioCapture()
    session = _FakeSession()
    _wire_common_fakes(monkeypatch, audio, session)
    monkeypatch.setattr(
        pipeline, "get_config",
        lambda: type("Cfg", (), {"written_exam_mode": True})(),
    )

    session.set_job_description("负责 Agent 平台建设，要求熟悉 RAG/LangGraph")
    pipeline.start_nonblocking(device_id=None)
    assert "Agent 平台" in session.job_description

    pipeline.stop_interview_loop()
    assert session.job_description == ""


# ---------- 离线长段分块并行 -------------------------------------------------


def _voiced(seconds: float, amp: float = 0.3, sr: int = 16000):
    return np.full(int(sr * seconds), amp, dtype=np.float32)


def test_offline_split_prefers_silence_valley():
    """长段在停顿处切：切点必须落在静音谷，不能落在语音中间。"""
    sr = 16000
    audio = np.concatenate(
        [_voiced(6.0), np.zeros(int(sr * 0.4), dtype=np.float32), _voiced(6.0)]
    )
    offsets = pipeline._offline_split_offsets(audio, sr, 2)
    assert len(offsets) == 1
    # 停顿在 6.0~6.4s，±2s 窗口内最安静的一帧必落在这里
    assert 5.8 <= offsets[0] / sr <= 6.6


def test_offline_split_skips_uniform_speech():
    """整段都是连续说话（没有明显低谷）时不切：宁可慢一次也不把词劈成两半。"""
    audio = _voiced(10.0)
    assert pipeline._offline_split_offsets(audio, 16000, 2) == []


def test_offline_transcribe_falls_back_to_whole_on_empty_chunk(monkeypatch):
    """任一块转出空 → 整段重转（正确性优先），不吃掉半句。"""
    calls = []

    def fake_transcribe(audio, sample_rate, **kwargs):
        calls.append(len(audio))
        return "" if len(calls) == 1 else "整段结果"

    monkeypatch.setattr(pipeline, "transcribe_with_fallback", fake_transcribe)
    monkeypatch.setattr(
        pipeline,
        "get_config",
        lambda: type("Cfg", (), {"position": "后端", "language": "zh"})(),
    )
    sr = 16000
    audio = np.concatenate(
        [_voiced(6.0), np.zeros(int(sr * 0.4), dtype=np.float32), _voiced(6.0)]
    )
    assert pipeline._transcribe_interviewer_offline(audio, sr) == "整段结果"
    assert calls[0] < len(audio)  # 先跑的是切块
    assert calls[-1] == len(audio)  # 兜底是整段
