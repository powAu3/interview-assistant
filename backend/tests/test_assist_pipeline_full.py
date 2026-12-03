from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import sys
import threading
import time

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from core.session import get_session, reset_session  # noqa: E402
from api.assist import answer_worker, pipeline  # noqa: E402


class _DeferredThread:
    started: list["_DeferredThread"] = []

    def __init__(self, target, args=(), kwargs=None, daemon=None, name=None):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}
        self.daemon = daemon
        self.name = name

    def start(self):
        self.started.append(self)

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None

    def run(self):
        self.target(*self.args, **self.kwargs)


class _DeferredTimer(_DeferredThread):
    started: list["_DeferredTimer"] = []

    def __init__(self, interval, function, args=None, kwargs=None):
        super().__init__(function, args=tuple(args or ()), kwargs=kwargs or {}, daemon=True)
        self.interval = interval


def _cfg():
    models = [
        SimpleNamespace(
            name="模型一",
            api_key="k1",
            model="fake-1",
            enabled=True,
            supports_vision=False,
        ),
        SimpleNamespace(
            name="模型二",
            api_key="k2",
            model="fake-2",
            enabled=True,
            supports_vision=False,
        ),
    ]
    cfg = SimpleNamespace(
        models=models,
        active_model=0,
        max_parallel_answers=2,
        written_exam_mode=False,
        written_exam_think=False,
        screen_capture_region="left_half",
        kb_enabled=False,
        kb_trigger_modes=[],
        assist_asr_interrupt_running=False,
    )
    cfg.get_active_model = lambda: cfg.models[cfg.active_model]
    return cfg


@pytest.fixture(autouse=True)
def reset_pipeline_state(monkeypatch: pytest.MonkeyPatch):
    reset_session()
    pipeline._answer_generation = 0
    pipeline._pending.clear()
    pipeline._in_flight_tasks.clear()
    pipeline._latest_asr_turn_id = 0
    pipeline._reset_asr_merge_buffer()
    pipeline._reset_pending_asr_group()
    pipeline._recent_asr_turn_monos = []
    pipeline._commit_buffer.clear()
    pipeline._skipped_commit_seqs.clear()
    pipeline._next_commit_seq = 0
    pipeline._next_submit_seq = 0
    pipeline._task_session_version = 0
    pipeline._interview_thread = None
    pipeline._candidate_thread = None
    pipeline._stop_event.clear()
    pipeline._pause_event.clear()
    pipeline._candidate_flush_event.clear()
    pipeline._flush_stop_event.clear()
    pipeline._dispatch_timer_obj = None
    pipeline._candidate_whisper_preload_inflight.clear()
    _DeferredThread.started = []
    _DeferredTimer.started = []

    cfg = _cfg()
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(answer_worker, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "get_model_health", lambda _idx: None)
    monkeypatch.setattr(pipeline.threading, "Thread", _DeferredThread)
    monkeypatch.setattr(pipeline.threading, "Timer", _DeferredTimer)
    monkeypatch.setattr(pipeline, "_submit_knowledge_record", lambda _q, _a, *_rest: True)
    monkeypatch.setattr(answer_worker, "build_system_prompt", lambda **_kwargs: "system")
    monkeypatch.setattr(
        answer_worker,
        "get_token_stats",
        lambda: {"prompt": 1, "completion": 2, "total": 3, "by_model": {}},
    )


def test_submit_answer_task_runs_through_dispatch_worker_and_commit(
    monkeypatch: pytest.MonkeyPatch,
):
    broadcasts: list[dict] = []
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    def fake_stream(model_cfg, messages, **_kwargs):
        question = messages[-1]["content"]
        yield ("text", f"{model_cfg.name}:{question}")

    monkeypatch.setattr(answer_worker, "chat_stream_single_model", fake_stream)

    accepted = pipeline.submit_answer_task(
        ("Redis 怎么持久化？", None, True, "manual_text", {"origin": "manual"})
    )

    assert accepted is True
    assert len(_DeferredThread.started) == 1

    _DeferredThread.started[0].run()

    event_types = [event["type"] for event in broadcasts]
    assert event_types == ["answer_start", "answer_chunk", "answer_done", "token_update"]
    assert pipeline._pending == []
    assert pipeline._in_flight_tasks == {}
    assert pipeline._next_submit_seq == 1
    assert pipeline._next_commit_seq == 1

    session = get_session()
    assert [qa.question for qa in session.qa_pairs] == ["Redis 怎么持久化？"]
    assert [qa.answer for qa in session.qa_pairs] == ["模型一:Redis 怎么持久化？"]


def test_dispatched_worker_keeps_selected_model_when_settings_reorder_models(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)

    def fake_stream(model_cfg, messages, **_kwargs):
        question = messages[-1]["content"]
        yield ("text", f"{model_cfg.name}:{question}")

    monkeypatch.setattr(answer_worker, "chat_stream_single_model", fake_stream)

    cfg = pipeline.get_config()
    assert pipeline.submit_answer_task(
        ("配置更新期间的问题", None, True, "manual_text", {"origin": "manual"})
    )
    assert len(_DeferredThread.started) == 1

    cfg.models = [cfg.models[1], cfg.models[0]]
    cfg.active_model = 0
    _DeferredThread.started[0].run()

    session = get_session()
    assert [qa.answer for qa in session.qa_pairs] == ["模型一:配置更新期间的问题"]


def test_dispatched_worker_keeps_full_config_snapshot_when_settings_change(
    monkeypatch: pytest.MonkeyPatch,
):
    """Queued work must not switch prompt/generation settings mid-flight."""

    cfg = pipeline.get_config()
    cfg.written_exam_mode = True
    cfg.written_exam_think = False
    cfg.screen_capture_region = "left_half"
    cfg.max_tokens = 777
    cfg.models[0].supports_vision = True

    captured: dict[str, object] = {}
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)

    def fake_prompt(**kwargs):
        captured["prompt_mode"] = kwargs["mode"]
        captured["screen_region"] = kwargs["screen_region"]
        return "system"

    def fake_stream(_model_cfg, _messages, **kwargs):
        captured["override_think_mode"] = kwargs.get("override_think_mode")
        captured["override_max_tokens"] = kwargs.get("override_max_tokens")
        yield ("text", "截图答案")

    monkeypatch.setattr(answer_worker, "build_system_prompt", fake_prompt)
    monkeypatch.setattr(answer_worker, "chat_stream_single_model", fake_stream)

    assert pipeline.submit_answer_task(
        (
            "截图题",
            "data:image/png;base64,queued",
            True,
            "server_screen_left",
            {"origin": "server_screen", "image_count": 1},
        )
    )
    assert len(_DeferredThread.started) == 1

    # Simulate a settings save while the worker is queued.
    cfg.written_exam_mode = False
    cfg.written_exam_think = True
    cfg.screen_capture_region = "right_half"
    cfg.max_tokens = 2048

    _DeferredThread.started[0].run()

    assert captured["prompt_mode"] == answer_worker.PROMPT_MODE_WRITTEN_EXAM
    assert captured["screen_region"] == "left_half"
    assert captured["override_think_mode"] is False
    assert captured["override_max_tokens"] == 777


def test_parallel_answers_commit_in_submit_order_when_workers_finish_out_of_order(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)

    def fake_stream(model_cfg, messages, **_kwargs):
        question = messages[-1]["content"]
        yield ("text", f"{model_cfg.name}:{question}")

    monkeypatch.setattr(answer_worker, "chat_stream_single_model", fake_stream)

    assert pipeline.submit_answer_task(
        ("第一个问题", None, True, "manual_text", {"origin": "manual"})
    )
    assert pipeline.submit_answer_task(
        ("第二个问题", None, True, "manual_text", {"origin": "manual"})
    )
    assert len(_DeferredThread.started) == 2

    _DeferredThread.started[1].run()
    assert get_session().qa_pairs == []
    assert pipeline._next_commit_seq == 0

    _DeferredThread.started[0].run()

    session = get_session()
    assert [qa.question for qa in session.qa_pairs] == ["第一个问题", "第二个问题"]
    # 主模型钉死之后，两个并发任务都落在同一个模型上（以前会分摊到两个）。
    # 这里要验的是「完成顺序打乱后仍按提交顺序 commit」，不是模型分配。
    assert [qa.answer for qa in session.qa_pairs] == [
        "模型一:第一个问题",
        "模型一:第二个问题",
    ]
    assert pipeline._next_commit_seq == 2
    assert pipeline._commit_buffer == {}


def test_cancel_after_dispatch_before_worker_start_suppresses_stale_answer(
    monkeypatch: pytest.MonkeyPatch,
):
    broadcasts: list[dict] = []
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    def fail_stream(*_args, **_kwargs):
        raise AssertionError("cancelled worker must not call the LLM")

    monkeypatch.setattr(answer_worker, "chat_stream_single_model", fail_stream)

    assert pipeline.submit_answer_task(
        ("取消前的问题", None, True, "manual_text", {"origin": "manual"})
    )
    assert len(_DeferredThread.started) == 1

    pipeline.cancel_answer_work(reset_session_data=False)
    _DeferredThread.started[0].run()

    assert broadcasts == []
    assert get_session().qa_pairs == []
    assert pipeline._pending == []
    assert pipeline._in_flight_tasks == {}


def test_running_asr_worker_is_not_cancelled_by_new_asr_turn_by_default(
    monkeypatch: pytest.MonkeyPatch,
):
    broadcasts: list[dict] = []
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    def fake_stream(*_args, **_kwargs):
        yield ("text", "旧回答继续提交")

    monkeypatch.setattr(answer_worker, "chat_stream_single_model", fake_stream)

    pipeline._latest_asr_turn_id = 1
    assert pipeline.submit_answer_task(
        (
            "旧 ASR 问题",
            None,
            False,
            "conversation_mic",
            {"origin": "asr", "asr_turn_id": 1},
        )
    )
    assert len(_DeferredThread.started) == 1

    assert pipeline._begin_asr_turn() == 2
    _DeferredThread.started[0].run()

    event_types = [event["type"] for event in broadcasts]
    assert event_types == ["answer_start", "answer_chunk", "answer_done", "token_update"]
    assert [qa.answer for qa in get_session().qa_pairs] == ["旧回答继续提交"]
    assert pipeline._next_commit_seq == 1
    assert pipeline._in_flight_tasks == {}


def test_running_asr_worker_can_still_be_cancelled_when_interrupt_enabled(
    monkeypatch: pytest.MonkeyPatch,
):
    cfg = _cfg()
    cfg.assist_asr_interrupt_running = True
    cfg.max_parallel_answers = 1
    broadcasts: list[dict] = []
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(answer_worker, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    def fake_stream(*_args, **_kwargs):
        yield ("text", "旧回答不应提交")

    monkeypatch.setattr(answer_worker, "chat_stream_single_model", fake_stream)

    pipeline._latest_asr_turn_id = 1
    assert pipeline.submit_answer_task(
        (
            "旧 ASR 问题",
            None,
            False,
            "conversation_mic",
            {"origin": "asr", "asr_turn_id": 1},
        )
    )
    assert pipeline._begin_asr_turn() == 2
    _DeferredThread.started[0].run()

    event_types = [event["type"] for event in broadcasts]
    assert event_types == ["answer_start", "answer_cancelled"]
    assert get_session().qa_pairs == []


def test_running_asr_worker_is_not_cancelled_when_parallel_slots_available(
    monkeypatch: pytest.MonkeyPatch,
):
    cfg = _cfg()
    cfg.assist_asr_interrupt_running = True
    cfg.max_parallel_answers = 2
    broadcasts: list[dict] = []
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(answer_worker, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    def fake_stream(*_args, **_kwargs):
        yield ("text", "旧回答应继续提交")

    monkeypatch.setattr(answer_worker, "chat_stream_single_model", fake_stream)

    pipeline._latest_asr_turn_id = 1
    assert pipeline.submit_answer_task(
        (
            "旧 ASR 问题",
            None,
            False,
            "conversation_mic",
            {"origin": "asr", "asr_turn_id": 1},
        )
    )
    assert pipeline._begin_asr_turn() == 2
    _DeferredThread.started[0].run()

    event_types = [event["type"] for event in broadcasts]
    assert event_types == ["answer_start", "answer_chunk", "answer_done", "token_update"]
    assert [qa.answer for qa in get_session().qa_pairs] == ["旧回答应继续提交"]


def test_late_asr_constraint_tail_updates_deferred_pending_task(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    now_values = iter([100.0, 100.0])
    monkeypatch.setattr(pipeline.time, "monotonic", lambda: next(now_values))

    task = (
        "rules 和 skills 的区别是什么",
        None,
        False,
        "conversation_loopback",
        {
            "origin": "asr",
            "asr_turn_id": 1,
            "utterances": ["rules 和 skills 的区别是什么"],
            "dispatch_after_mono": 101.2,
            "asr_tail_grace_until_mono": 101.2,
        },
    )

    assert pipeline.submit_answer_task(task)
    assert _DeferredThread.started == []
    # 进队时排一个定时器；派发检查发现「还没到时间」会再补一个兜底定时器
    # （防止 Timer 提前醒来后没人重试 → 漏答），所以这里允许 ≥1。
    assert len(_DeferredTimer.started) >= 1

    merged = pipeline._append_late_asr_constraint_tail(
        "不要结合项目",
        "conversation_loopback",
        now_mono=100.6,
    )

    assert merged is True
    assert len(pipeline._pending) == 1
    updated_task = pipeline._pending[0][0]
    assert "rules 和 skills 的区别是什么" in updated_task[0]
    assert "不要结合项目" in updated_task[0]
    assert updated_task[4]["utterances"] == [
        "rules 和 skills 的区别是什么",
        "不要结合项目",
    ]


def test_candidate_whisper_preload_runs_in_background(monkeypatch: pytest.MonkeyPatch):
    broadcasts: list[dict] = []
    calls = {"load": 0}

    class _FakeWhisper:
        @property
        def is_loaded(self):
            return calls["load"] > 0

        def load_model(self):
            calls["load"] += 1

    def fake_get_stt_engine(**kwargs):
        assert kwargs == {
            "provider": "whisper",
            "model_size": "base",
            "language": "auto",
        }
        return _FakeWhisper()

    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)
    monkeypatch.setattr(pipeline, "get_stt_engine", fake_get_stt_engine)

    pipeline._preload_candidate_whisper_async("whisper", "base", "auto")

    assert len(_DeferredThread.started) == 1
    _DeferredThread.started[0].run()

    assert calls["load"] == 1
    assert broadcasts[-1] == {
        "type": "candidate_asr_status",
        "loaded": True,
        "loading": False,
        "provider": "whisper",
    }


def test_candidate_whisper_preload_failure_only_reports_candidate_status(
    monkeypatch: pytest.MonkeyPatch,
):
    broadcasts: list[dict] = []
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)
    monkeypatch.setattr(
        pipeline,
        "get_stt_engine",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("candidate model bad")),
    )

    pipeline._preload_candidate_whisper_async("whisper", "base", "auto")
    _DeferredThread.started[0].run()

    assert broadcasts[-1]["type"] == "candidate_asr_status"
    assert broadcasts[-1]["provider"] == "whisper"
    assert broadcasts[-1]["loaded"] is False
    assert "candidate model bad" in broadcasts[-1]["error"]


def test_startup_preloads_candidate_whisper_when_enabled(monkeypatch: pytest.MonkeyPatch):
    broadcasts: list[dict] = []
    cfg = _cfg()
    cfg.candidate_asr_enabled = True
    cfg.candidate_stt_provider = "whisper"
    cfg.candidate_whisper_model = "tiny"
    cfg.candidate_whisper_language = "zh"

    calls: list[tuple[str, str, str]] = []

    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)
    monkeypatch.setattr(
        pipeline,
        "_preload_candidate_whisper_async",
        lambda provider, model, language: calls.append((provider, model, language)),
    )

    pipeline.preload_candidate_asr_if_enabled()

    assert broadcasts == [{"type": "candidate_asr_status", "loaded": False, "loading": True, "provider": "whisper"}]
    assert calls == [("whisper", "tiny", "zh")]


def test_startup_candidate_preload_skips_when_disabled(monkeypatch: pytest.MonkeyPatch):
    cfg = _cfg()
    cfg.candidate_asr_enabled = False
    cfg.candidate_stt_provider = "whisper"
    calls: list[tuple[str, str, str]] = []

    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(
        pipeline,
        "_preload_candidate_whisper_async",
        lambda provider, model, language: calls.append((provider, model, language)),
    )

    pipeline.preload_candidate_asr_if_enabled()

    assert calls == []


def test_stop_waits_for_worker_flush_before_review_archive(monkeypatch: pytest.MonkeyPatch):
    session = get_session()
    session.is_recording = True
    archived_counts: list[int] = []

    class JoinAddsQa:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            session.add_qa(
                "最后 flush 出来的问题",
                "最后生成完成的答案",
                qa_id="qa-final",
            )

    pipeline._interview_thread = JoinAddsQa()
    monkeypatch.setattr(pipeline, "broadcast", lambda _data: None)
    monkeypatch.setattr(pipeline.audio_capture, "stop", lambda owner=None: None)
    monkeypatch.setattr(pipeline._candidate_audio_capture, "stop", lambda owner=None: None)
    monkeypatch.setattr(
        pipeline.review_integration,
        "on_assist_stop",
        lambda archived_session: archived_counts.append(len(archived_session.qa_pairs)),
    )

    pipeline.stop_interview_loop()

    assert archived_counts == [1]


def test_candidate_whisper_preload_deduplicates_inflight_model(monkeypatch: pytest.MonkeyPatch):
    class _LoadedWhisper:
        is_loaded = True

        def load_model(self):
            raise AssertionError("already loaded")

    monkeypatch.setattr(pipeline, "get_stt_engine", lambda **_kwargs: _LoadedWhisper())

    pipeline._preload_candidate_whisper_async("whisper", "base", "auto")
    pipeline._preload_candidate_whisper_async("whisper", "base", "auto")

    assert len(_DeferredThread.started) == 1
    assert ("base", "auto") in pipeline._candidate_whisper_preload_inflight
    _DeferredThread.started[0].run()
    assert pipeline._candidate_whisper_preload_inflight == set()


def test_candidate_audio_start_failure_does_not_block_interviewer_chain(
    monkeypatch: pytest.MonkeyPatch,
):
    broadcasts: list[dict] = []
    review_calls: list[dict] = []

    class _MainAudio:
        SAMPLE_RATE = 16000

        def __init__(self):
            self.start_calls = []
            self.stop_calls = []

        def start(self, device_id, owner=None, **kwargs):
            self.start_calls.append((device_id, owner, kwargs))

        def stop(self, owner=None):
            self.stop_calls.append(owner)

    class _BrokenCandidateAudio(_MainAudio):
        def start(self, device_id, owner=None, **kwargs):
            self.start_calls.append((device_id, owner, kwargs))
            raise RuntimeError("mic unavailable")

    cfg = _cfg()
    cfg.candidate_asr_enabled = True
    main_audio = _MainAudio()
    candidate_audio = _BrokenCandidateAudio()
    session = get_session()

    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "audio_capture", main_audio)
    monkeypatch.setattr(pipeline, "_candidate_audio_capture", candidate_audio)
    monkeypatch.setattr(pipeline, "_device_is_loopback", lambda _device_id: True)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)
    monkeypatch.setattr(
        pipeline.review_integration,
        "on_assist_start",
        lambda **kwargs: review_calls.append(kwargs),
    )

    pipeline.start_nonblocking(10, 11)

    assert session.is_recording is True
    assert main_audio.start_calls == [(10, "assist", {})]
    assert candidate_audio.start_calls == [(11, "assist-candidate", {"mic_compatibility_mode": True})]
    assert len(_DeferredThread.started) == 1
    assert _DeferredThread.started[0].target is pipeline._interview_worker
    assert any(
        event.get("type") == "candidate_asr_status"
        and event.get("provider") == "off"
        and event.get("safe_degraded") is True
        and "mic unavailable" in event.get("error", "")
        for event in broadcasts
    )
    assert review_calls == [
        {
            "interviewer_device_id": 10,
            "candidate_device_id": None,
            "candidate_asr_enabled": True,
            "written_exam_mode": False,
        }
    ]


def test_unpause_restarts_candidate_audio_from_last_device_when_worker_stopped(
    monkeypatch: pytest.MonkeyPatch,
):
    broadcasts: list[dict] = []

    class _Audio:
        def __init__(self):
            self.start_calls = []
            self._is_running = False

        def start(self, device_id, owner=None, **kwargs):
            self.start_calls.append((device_id, owner, kwargs))
            self._is_running = True

        @property
        def is_running(self):
            return self._is_running

    class _AliveThread:
        def is_alive(self):
            return True

    cfg = _cfg()
    cfg.candidate_asr_enabled = True
    main_audio = _Audio()
    candidate_audio = _Audio()
    session = get_session()
    session.last_device_id = 10
    session.last_candidate_mic_device_id = 11

    pipeline._interview_thread = _AliveThread()
    pipeline._candidate_thread = None
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "audio_capture", main_audio)
    monkeypatch.setattr(pipeline, "_candidate_audio_capture", candidate_audio)
    monkeypatch.setattr(pipeline, "_device_is_loopback", lambda _device_id: True)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    pipeline.unpause_interview()

    assert main_audio.start_calls == [(10, "assist", {})]
    assert candidate_audio.start_calls == [(11, "assist-candidate", {"mic_compatibility_mode": True})]
    assert session.last_candidate_mic_device_id == 11
    assert _DeferredThread.started[-1].target is pipeline._candidate_worker


def test_unpause_written_exam_ignores_audio_devices_and_clears_stale_state(
    monkeypatch: pytest.MonkeyPatch,
):
    broadcasts: list[dict] = []

    class _Audio:
        def __init__(self):
            self.start_calls = []
            self._is_running = True

        def start(self, device_id, owner=None, **kwargs):
            self.start_calls.append((device_id, owner, kwargs))

        @property
        def is_running(self):
            return self._is_running

    cfg = _cfg()
    cfg.written_exam_mode = True
    cfg.candidate_asr_enabled = True
    main_audio = _Audio()
    candidate_audio = _Audio()
    session = get_session()
    session.last_device_id = 20
    session.last_candidate_mic_device_id = 21
    session.capture_is_loopback = True
    session.is_paused = True

    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "audio_capture", main_audio)
    monkeypatch.setattr(pipeline, "_candidate_audio_capture", candidate_audio)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    pipeline.unpause_interview(10, 11)

    assert main_audio.start_calls == []
    assert candidate_audio.start_calls == []
    assert session.last_device_id == -1
    assert session.last_candidate_mic_device_id == -1
    assert session.capture_is_loopback is False
    assert session.is_paused is False
    assert broadcasts[-1] == {"type": "paused", "value": False}


def test_unpause_restarts_interviewer_from_last_device_when_worker_stopped(
    monkeypatch: pytest.MonkeyPatch,
):
    broadcasts: list[dict] = []

    class _Audio:
        def __init__(self):
            self.start_calls = []
            self._is_running = False

        def start(self, device_id, owner=None, **kwargs):
            self.start_calls.append((device_id, owner, kwargs))
            self._is_running = True

        @property
        def is_running(self):
            return self._is_running

    cfg = _cfg()
    cfg.candidate_asr_enabled = False
    main_audio = _Audio()
    candidate_audio = _Audio()
    session = get_session()
    session.last_device_id = 10
    session.last_candidate_mic_device_id = -1
    session.is_paused = True

    pipeline._interview_thread = None
    pipeline._candidate_thread = None
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "audio_capture", main_audio)
    monkeypatch.setattr(pipeline, "_candidate_audio_capture", candidate_audio)
    monkeypatch.setattr(pipeline, "_device_is_loopback", lambda _device_id: True)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    pipeline.unpause_interview()

    assert main_audio.start_calls == [(10, "assist", {})]
    assert candidate_audio.start_calls == []
    assert session.last_device_id == 10
    assert session.is_paused is False
    assert any(t.target is pipeline._interview_worker for t in _DeferredThread.started)
    assert broadcasts[-1] == {"type": "paused", "value": False}


def test_unpause_skips_interviewer_when_last_device_is_unset(
    monkeypatch: pytest.MonkeyPatch,
):
    broadcasts: list[dict] = []

    class _Audio:
        def __init__(self):
            self.start_calls = []
            self._is_running = False

        def start(self, device_id, owner=None, **kwargs):
            self.start_calls.append((device_id, owner, kwargs))
            self._is_running = True

        @property
        def is_running(self):
            return self._is_running

    cfg = _cfg()
    main_audio = _Audio()
    candidate_audio = _Audio()
    session = get_session()
    session.last_device_id = -1
    session.last_candidate_mic_device_id = -1
    session.is_paused = True

    pipeline._interview_thread = None
    pipeline._candidate_thread = None
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "audio_capture", main_audio)
    monkeypatch.setattr(pipeline, "_candidate_audio_capture", candidate_audio)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    pipeline.unpause_interview()

    assert main_audio.start_calls == []
    assert candidate_audio.start_calls == []
    assert session.last_device_id == -1
    assert session.is_paused is False
    assert _DeferredThread.started == []
    assert broadcasts[-1] == {"type": "paused", "value": False}


def test_unpause_restarts_interviewer_from_device_zero(
    monkeypatch: pytest.MonkeyPatch,
):
    """PortAudio index 0 is a real device; resume must not treat it as unset."""
    broadcasts: list[dict] = []

    class _Audio:
        def __init__(self):
            self.start_calls = []
            self._is_running = False

        def start(self, device_id, owner=None, **kwargs):
            self.start_calls.append((device_id, owner, kwargs))
            self._is_running = True

        @property
        def is_running(self):
            return self._is_running

    cfg = _cfg()
    cfg.candidate_asr_enabled = False
    main_audio = _Audio()
    candidate_audio = _Audio()
    session = get_session()
    session.last_device_id = 0
    session.last_candidate_mic_device_id = -1
    session.is_paused = True

    pipeline._interview_thread = None
    pipeline._candidate_thread = None
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "audio_capture", main_audio)
    monkeypatch.setattr(pipeline, "_candidate_audio_capture", candidate_audio)
    monkeypatch.setattr(pipeline, "_device_is_loopback", lambda _device_id: True)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    pipeline.unpause_interview()

    assert main_audio.start_calls == [(0, "assist", {})]
    assert candidate_audio.start_calls == []
    assert session.last_device_id == 0
    assert session.is_paused is False
    assert any(t.target is pipeline._interview_worker for t in _DeferredThread.started)
    assert broadcasts[-1] == {"type": "paused", "value": False}


@pytest.mark.parametrize(
    ("candidate_enabled", "last_candidate_id", "expected_reason"),
    [
        (False, 11, "disabled"),
        (True, 10, "missing_or_same_device"),
    ],
)
def test_unpause_clears_invalid_candidate_audio_state(
    monkeypatch: pytest.MonkeyPatch,
    candidate_enabled: bool,
    last_candidate_id: int,
    expected_reason: str,
):
    broadcasts: list[dict] = []

    class _Audio:
        def __init__(self):
            self.start_calls = []
            self._is_running = False

        def start(self, device_id, owner=None, **kwargs):
            self.start_calls.append((device_id, owner, kwargs))
            self._is_running = True

        @property
        def is_running(self):
            return self._is_running

    class _AliveThread:
        def is_alive(self):
            return True

    cfg = _cfg()
    cfg.candidate_asr_enabled = candidate_enabled
    main_audio = _Audio()
    candidate_audio = _Audio()
    session = get_session()
    session.last_device_id = 10
    session.last_candidate_mic_device_id = last_candidate_id

    pipeline._interview_thread = _AliveThread()
    pipeline._candidate_thread = None
    monkeypatch.setattr(pipeline, "get_config", lambda: cfg)
    monkeypatch.setattr(pipeline, "audio_capture", main_audio)
    monkeypatch.setattr(pipeline, "_candidate_audio_capture", candidate_audio)
    monkeypatch.setattr(pipeline, "_device_is_loopback", lambda _device_id: True)
    monkeypatch.setattr(pipeline, "broadcast", broadcasts.append)

    pipeline.unpause_interview()

    assert main_audio.start_calls == [(10, "assist", {})]
    assert candidate_audio.start_calls == []
    assert session.last_candidate_mic_device_id == -1
    assert any(
        event.get("type") == "candidate_asr_status"
        and event.get("provider") == "off"
        and event.get("reason") == expected_reason
        for event in broadcasts
    )


def test_submit_answer_task_suppresses_asr_origin_after_stop(monkeypatch):
    """停止后 daemon ASR 线程的组题提交必须被拦（幽灵答题防线）。"""
    stopped = threading.Event()
    stopped.set()
    monkeypatch.setattr(pipeline, "_stop_event", stopped)
    monkeypatch.setattr(pipeline, "_asr_submit_blocked", True)
    picked = []
    def _fake_pick(*a, **k):
        picked.append(1)
        return 0  # 非 None：表示有可用模型

    monkeypatch.setattr(pipeline, "pick_model_index", _fake_pick)

    asr_task = ("停止后的尾问", None, False, "conversation_mic", {"origin": "asr"})
    assert pipeline.submit_answer_task(asr_task) is False
    assert not picked  # 拦截发生在派发模型选择之前

    manual_task = ("手动输入", None, True, "manual", {})
    assert pipeline.submit_answer_task(manual_task) is True  # 非 ASR 来源不受影响
    assert len(picked) == 1

    live = threading.Event()  # 未停止：ASR 提交照常放行
    monkeypatch.setattr(pipeline, "_stop_event", live)
    monkeypatch.setattr(pipeline, "_asr_submit_blocked", False)
    live_task = ("进行中的问题", None, False, "conversation_mic", {"origin": "asr"})
    assert pipeline.submit_answer_task(live_task) is True
    assert len(picked) == 2


class _ManualTimer:
    """可控定时器：验证「同一时刻只保留一个延后派发定时器」。"""

    instances: list["_ManualTimer"] = []

    def __init__(self, interval, function, args=None, kwargs=None):
        self.interval = interval
        self.function = function
        self.alive = True
        self.started = False
        _ManualTimer.instances.append(self)

    def start(self):
        self.started = True

    def is_alive(self):
        return self.alive


def test_schedule_dispatch_keeps_single_pending_timer(monkeypatch: pytest.MonkeyPatch):
    """每题一个 Timer 会互相覆盖；只保留一个，且死掉的定时器要能被替换。"""
    _ManualTimer.instances = []
    monkeypatch.setattr(pipeline.threading, "Timer", _ManualTimer)
    pipeline._dispatch_timer_obj = None

    pipeline._schedule_dispatch(0.5)
    pipeline._schedule_dispatch(0.5)

    assert len(_ManualTimer.instances) == 1
    assert _ManualTimer.instances[0].started is True

    # 定时器已触发（不再 alive）→ 允许再排一个，不能永久卡住后续派发
    _ManualTimer.instances[0].alive = False
    pipeline._schedule_dispatch(0.5)
    assert len(_ManualTimer.instances) == 2


def test_try_dispatch_reschedules_when_task_not_yet_due(
    monkeypatch: pytest.MonkeyPatch,
):
    """定时器提前醒/丢失时的兜底：claim 不到就按最早到期任务补一次，否则漏答。"""
    from api.assist.scheduler import DispatchStep

    recorded: list[float] = []
    monkeypatch.setattr(pipeline, "_schedule_dispatch", recorded.append)
    monkeypatch.setattr(pipeline, "claim_next_dispatch", lambda *a, **k: DispatchStep(claim=None))

    due = time.monotonic() + 0.4
    task = (
        "Redis 的持久化方式有哪些？",
        None,
        True,
        "manual_text",
        {"origin": "manual", "dispatch_after_mono": due},
    )
    pipeline._pending.append((task, 0, pipeline._task_session_version))

    pipeline._try_dispatch()

    assert recorded, "还有未到派发时间的题时必须补一次定时器"
    assert 0.35 <= recorded[0] <= 0.6
    assert pipeline._pending, "补定时器不应丢掉任务"
