from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import sys

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from core.session import reset_session  # noqa: E402
from api.assist.asr_state import AssistAsrStateMachine  # noqa: E402


class _Logger:
    def info(self, *args, **kwargs):
        pass


def _cfg(**overrides):
    base = dict(
        auto_detect=True,
        transcription_min_sig_chars=2,
        assist_asr_confirm_window_sec=0.4,
        assist_asr_fast_confirm_sec=0.2,
        assist_asr_group_max_wait_sec=1.0,
        assist_transcription_merge_gap_sec=0,
        assist_transcription_merge_max_sec=12.0,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_question_group_flush_submits_asr_task_with_turn_metadata():
    submitted: list[tuple] = []
    recorded: list[float] = []
    turn_ids = iter([7])
    state = AssistAsrStateMachine(
        broadcast=lambda _data: None,
        submit_answer_task=lambda task: submitted.append(task) or True,
        begin_asr_turn=lambda: next(turn_ids),
        record_asr_turn=recorded.append,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_Logger(),
        clock=lambda: 10.0,
    )
    session = reset_session()

    state.handle_auto_detect_asr_text(
        _cfg(),
        session,
        "Redis 持久化讲一下",
        "conversation_mic",
        now_mono=0.0,
    )
    state.try_flush_question_group(_cfg(), session, now_mono=0.45)

    assert len(submitted) == 1
    question_text, image, manual_input, source, meta = submitted[0]
    assert "Redis 持久化讲一下" in question_text
    assert image is None
    assert manual_input is False
    assert source == "conversation_mic"
    assert meta["origin"] == "asr"
    assert meta["asr_turn_id"] == 7
    assert meta["utterances"] == ["Redis 持久化讲一下"]
    assert meta["high_churn_short_answer"] is False
    assert recorded == [10.0]
    assert state.pending_group is None


def test_append_transcription_fragment_broadcasts_and_feeds_auto_detect_when_unmerged():
    broadcasts: list[dict] = []
    state = AssistAsrStateMachine(
        broadcast=broadcasts.append,
        submit_answer_task=lambda _task: True,
        begin_asr_turn=lambda: 1,
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_Logger(),
        clock=lambda: 10.0,
    )
    session = reset_session()
    session.capture_is_loopback = False

    state.append_transcription_fragment(
        _cfg(assist_transcription_merge_gap_sec=0),
        session,
        "Kafka 如何保证顺序",
        now_mono=3.0,
    )

    assert session.transcription_history == ["Kafka 如何保证顺序"]
    assert broadcasts == [{"type": "transcription", "text": "Kafka 如何保证顺序"}]
    assert state.pending_group is not None
    assert state.pending_group.source == "conversation_mic"
    assert state.pending_group.utterances == ["Kafka 如何保证顺序"]


def test_constraint_tail_is_merged_with_previous_question_before_fast_confirm():
    submitted: list[tuple] = []
    state = AssistAsrStateMachine(
        broadcast=lambda _data: None,
        submit_answer_task=lambda task: submitted.append(task) or True,
        begin_asr_turn=lambda: 8,
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_Logger(),
        clock=lambda: 2.0,
    )
    session = reset_session()
    cfg = SimpleNamespace(
        auto_detect=True,
        transcription_min_sig_chars=2,
        assist_asr_confirm_window_sec=0.4,
        assist_asr_group_max_wait_sec=1.2,
        assist_transcription_merge_gap_sec=0,
        assist_transcription_merge_max_sec=12.0,
    )

    state.handle_auto_detect_asr_text(
        cfg,
        session,
        "rules 和 skills 的区别是什么",
        "conversation_loopback",
        now_mono=0.0,
    )
    state.handle_auto_detect_asr_text(
        cfg,
        session,
        "不要结合项目",
        "conversation_loopback",
        now_mono=0.3,
    )
    state.try_flush_question_group(cfg, session, now_mono=0.9)

    assert len(submitted) == 1
    question_text = submitted[0][0]
    assert "rules 和 skills 的区别是什么" in question_text
    assert "不要结合项目" in question_text


def test_late_constraint_tail_is_merged_before_question_flush():
    submitted: list[tuple] = []
    state = AssistAsrStateMachine(
        broadcast=lambda _data: None,
        submit_answer_task=lambda task: submitted.append(task) or True,
        begin_asr_turn=lambda: len(submitted) + 1,
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_Logger(),
        clock=lambda: 5.0,
    )
    session = reset_session()
    cfg = _cfg(
        assist_asr_confirm_window_sec=0.4,
        assist_asr_fast_confirm_sec=0.8,
        assist_asr_group_max_wait_sec=3.0,
    )

    state.handle_auto_detect_asr_text(
        cfg,
        session,
        "rules 和 skills 的区别是什么",
        "conversation_loopback",
        now_mono=0.0,
    )
    state.handle_auto_detect_asr_text(
        cfg,
        session,
        "不要结合项目",
        "conversation_loopback",
        now_mono=0.95,
    )
    assert submitted == []

    state.handle_auto_detect_asr_text(
        cfg,
        session,
        "pipeline 里怎么做 retry 和 timeout",
        "conversation_loopback",
        now_mono=1.6,
    )

    assert len(submitted) == 1
    question_text = submitted[0][0]
    assert "rules 和 skills 的区别是什么" in question_text
    assert "不要结合项目" in question_text
    assert state.pending_group is not None
    assert state.pending_group.utterances == ["pipeline 里怎么做 retry 和 timeout"]


# ---------------------------------------------------------------------------
# 2026-11-04: 连贯语音段未完句持有（防一句话被 max_speech 硬切拆成两问）
# ---------------------------------------------------------------------------

def _hold_cfg(**overrides):
    base = {
        "assist_transcription_merge_gap_sec": 0.5,
        "assist_asr_contiguous_hold_sec": 4.5,
    }
    base.update(overrides)
    return _cfg(**base)


def test_contiguous_incomplete_tail_holds_until_hold_expires():
    """模拟 2026-11-03 turn=6/7：18s 硬切的未完句 2 秒后尾句到达，应并回同一批。"""
    broadcasts: list[dict] = []
    state = AssistAsrStateMachine(
        broadcast=broadcasts.append,
        submit_answer_task=lambda _task: True,
        begin_asr_turn=lambda: 1,
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_Logger(),
        clock=lambda: 10.0,
    )
    session = reset_session()
    cfg = _hold_cfg()

    # 第一段：max_speech 硬切的未完句（无终止标点，连贯）
    state.append_transcription_fragment(
        cfg, session, "能具体说说你当时怎么用AI相关工具一步步拆解和落地的最后对任务推进有",
        now_mono=0.0, contiguous=True,
    )
    # 普通 gap（0.5s）到了也不 flush（持有中）
    state.try_flush_merge_buffer(cfg, session, now_mono=0.6)
    assert session.transcription_history == []
    assert broadcasts == []

    # 2 秒后尾句到达（连贯），仍无终止标点 → 继续持有
    state.append_transcription_fragment(
        cfg, session, "有什么时间帮助", now_mono=2.0, contiguous=True,
    )
    state.try_flush_merge_buffer(cfg, session, now_mono=2.5)
    assert session.transcription_history == []

    # 超过 hold（最后一片 + 4.5s）→ 整批一次送出
    state.try_flush_merge_buffer(cfg, session, now_mono=7.0)
    assert len(session.transcription_history) == 1
    merged = session.transcription_history[0]
    assert "最后对任务推进有" in merged
    assert "有什么时间帮助" in merged
    assert len(broadcasts) == 1


def test_contiguous_complete_sentence_flushes_by_normal_gap():
    """有终止标点的完整句不受持有影响，仍按普通 gap 快速送出。"""
    broadcasts: list[dict] = []
    state = AssistAsrStateMachine(
        broadcast=broadcasts.append,
        submit_answer_task=lambda _task: True,
        begin_asr_turn=lambda: 1,
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_Logger(),
        clock=lambda: 10.0,
    )
    session = reset_session()
    cfg = _hold_cfg()

    state.append_transcription_fragment(
        cfg, session, "说说你的项目经验。",
        now_mono=0.0, contiguous=True,
    )
    state.try_flush_merge_buffer(cfg, session, now_mono=0.6)
    assert session.transcription_history == ["说说你的项目经验。"]
    assert len(broadcasts) == 1


def test_non_contiguous_fragment_flushes_held_batch_before_starting_new():
    """连贯链被非连贯片段打断：先送出持有中的旧批，避免两句拼进同一批。"""
    broadcasts: list[dict] = []
    state = AssistAsrStateMachine(
        broadcast=broadcasts.append,
        submit_answer_task=lambda _task: True,
        begin_asr_turn=lambda: 1,
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_Logger(),
        clock=lambda: 10.0,
    )
    session = reset_session()
    cfg = _hold_cfg()

    state.append_transcription_fragment(
        cfg, session, "上一题的最后对任务推进有", now_mono=0.0, contiguous=True,
    )
    state.append_transcription_fragment(
        cfg, session, "好的明白那接下来聊聊你的项目。", now_mono=10.0, contiguous=False,
    )

    assert len(session.transcription_history) == 1
    assert "上一题" in session.transcription_history[0]
    assert "下一题" not in session.transcription_history[0]
    assert len(broadcasts) == 1
    assert not state.merge_hold_active
    # 新片段已进入新批次
    assert state.merge_parts == ["好的明白那接下来聊聊你的项目。"]


def test_hold_disabled_when_contiguous_hold_sec_zero():
    """hold=0 时连贯片段也不持有，退化为普通 gap 规则。"""
    broadcasts: list[dict] = []
    state = AssistAsrStateMachine(
        broadcast=broadcasts.append,
        submit_answer_task=lambda _task: True,
        begin_asr_turn=lambda: 1,
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_Logger(),
        clock=lambda: 10.0,
    )
    session = reset_session()
    cfg = _hold_cfg(assist_asr_contiguous_hold_sec=0)

    state.append_transcription_fragment(
        cfg, session, "还没说完的句子", now_mono=0.0, contiguous=True,
    )
    state.try_flush_merge_buffer(cfg, session, now_mono=0.6)
    assert session.transcription_history == ["还没说完的句子"]


# ---------------------------------------------------------------------------
# 2026-11-04: 漏题不再静默——组被丢弃必须留痕
# ---------------------------------------------------------------------------

def test_not_viable_group_drop_is_logged():
    logs: list[str] = []

    class _CaptureLogger:
        def info(self, fmt, *args):
            logs.append(fmt % args if args else fmt)

    submitted: list[tuple] = []
    state = AssistAsrStateMachine(
        broadcast=lambda _data: None,
        submit_answer_task=lambda task: submitted.append(task) or True,
        begin_asr_turn=lambda: 1,
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_CaptureLogger(),
        clock=lambda: 10.0,
    )
    session = reset_session()
    # 短 candidate（无 cue 词、<12 有效字）→ 整组丢弃且打日志
    state.handle_auto_detect_asr_text(
        _cfg(), session, "然后这个就是那样了吧", "conversation_mic", now_mono=0.0,
    )
    state.try_flush_question_group(_cfg(), session, now_mono=1.0)

    assert submitted == []
    assert any("ASR_GROUP_DROPPED" in line for line in logs)


def test_question_mark_signal_survives_to_viability():
    """原始 ？ 信号从 pub 传到组（has_question_mark）并 force_promote viability：
    8-10 字无 cue 短问句（2026-11-08 回放误杀案例）不再被 not_viable 吞。"""
    from services.stt.text_utils import classify_asr_question_candidate, is_viable_asr_question_group

    # 哪X cue 命中 → promote
    kind, _ = classify_asr_question_candidate("项目里你负责哪部分", 2)
    assert kind == "promote"
    # 不确定前缀 + 仅哪X命中 → 降级（陈述句不成题）
    kind2, _ = classify_asr_question_candidate("我不确定哪部分是对的", 2)
    assert kind2 in ("candidate", "ignore")
    # 无 cue 短问句：normalize 后无 ？、无信号 → 单条 <20 字被拒……
    assert is_viable_asr_question_group(["薪资多少"], 2) is False
    # ……但源头 ？ 信号传入后放行（has_question_mark 的效果）
    assert is_viable_asr_question_group(["薪资多少"], 2, force_promote=True) is True


def test_state_machine_records_question_mark_from_raw_pub():
    """pub 带 ？ 时组记录 has_question_mark；？ 在 normalize 中被剥掉也不丢信号。"""
    import time

    cfg = _cfg()
    session = reset_session()
    submitted = []
    machine = AssistAsrStateMachine(
        broadcast=lambda data: None,
        submit_answer_task=lambda task: submitted.append(task) or True,
        begin_asr_turn=lambda: 1,
        record_asr_turn=lambda now: None,
        is_high_churn_submission=lambda cfg, now: False,
        logger=_Logger(),
    )
    machine.handle_auto_detect_asr_text(cfg, session, "薪资多少？", "conversation_mic", time.monotonic())
    assert machine.pending_group is not None
    assert machine.pending_group.has_question_mark is True
    machine.flush_question_group_now(cfg, session)
    assert len(submitted) == 1  # force_promote 使其成题，不再被 not_viable 吞


def test_submit_utterance_dispatches_without_late_tail_grace():
    """话语级组装已按句末静音闭合，派发不应再叠旧链路的尾句宽限（曾每问白等 1s）。"""
    import time

    cfg = _cfg(assist_utterance_dispatch_grace_sec=0.0)
    session = reset_session()
    submitted = []
    machine = AssistAsrStateMachine(
        broadcast=lambda data: None,
        submit_answer_task=lambda task: submitted.append(task) or True,
        begin_asr_turn=lambda: 3,
        record_asr_turn=lambda now: None,
        is_high_churn_submission=lambda cfg, now: False,
        logger=_Logger(),
    )

    before = time.monotonic()
    machine.submit_utterance(
        cfg,
        session,
        text="那你觉得这种方案你们能够解决吗？",
        parts=["那你觉得这种方案你们能够解决吗？"],
        source="conversation_mic",
        has_question_mark=True,
    )

    assert len(submitted) == 1
    _question, _image, _manual, _source, meta = submitted[0]
    assert meta["dispatch_after_mono"] <= before + 0.5
    assert meta["asr_tail_grace_until_mono"] <= before + 0.5
    assert meta["utterance_close_reason"] == "closed"


def test_short_statement_utterance_passes_viability_without_20_char_gate():
    """11 字陈述题在 is_statement=True 时必须能派发。

    修复前 submit_utterance 对陈述句也走 is_viable_asr_question_group，而该函数
    对「无问号、无 cue 的单条」要求 20 有效字，8-19 字的真陈述题（如
    「我看你这个 QPS 不高。」）会在派发口被静默丢掉。
    """
    from services.stt.text_utils import is_viable_asr_question_group

    text = "我看你这个 QPS 不高。"
    # 旧门槛确实会拒绝它：这正是本次去掉的二次过滤
    assert is_viable_asr_question_group([text], 2) is False

    submitted: list[tuple] = []
    machine = AssistAsrStateMachine(
        broadcast=lambda _data: None,
        submit_answer_task=lambda task: submitted.append(task) or True,
        begin_asr_turn=lambda: 9,
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=_Logger(),
        clock=lambda: 10.0,
    )

    machine.submit_utterance(
        _cfg(),
        reset_session(),
        text=text,
        parts=[text],
        source="conversation_mic",
        has_question_mark=False,
        reason="statement",
        voice_sec=2.0,
        quiet_sec=3.5,
        is_statement=True,
    )

    assert len(submitted) == 1
    question_text, image, manual_input, source, meta = submitted[0]
    assert question_text == text
    assert image is None
    assert manual_input is False
    assert source == "conversation_mic"
    # 派发标记必须完整：只断言「有提交」会让丢失 origin/turn 的回归漏过
    assert meta["origin"] == "asr"
    assert meta["asr_turn_id"] == 9
    assert meta["utterances"] == [text]
    assert meta["incomplete_utterance"] is False
    assert meta["utterance_is_statement"] is True
    assert meta["utterance_close_reason"] == "statement"


# ---------------------------------------------------------------------------
# 反问环节 / 收尾语 / 重复题（2026-11-18 两场真实面试暴露）
# ---------------------------------------------------------------------------

class _PhaseLogger:
    def __init__(self):
        self.lines: list[str] = []

    def info(self, fmt, *args, **kwargs):
        self.lines.append(fmt % args if args else fmt)


def _machine(logger=None, clock=lambda: 100.0):
    submitted: list[tuple] = []
    ids = iter(range(1, 100))
    machine = AssistAsrStateMachine(
        broadcast=lambda _data: None,
        submit_answer_task=lambda task: submitted.append(task) or True,
        begin_asr_turn=lambda: next(ids),
        record_asr_turn=lambda _now: None,
        is_high_churn_submission=lambda _cfg, _now: False,
        logger=logger or _Logger(),
        clock=clock,
    )
    return machine, submitted


def _utter(machine, text, *, statement=False, now=100.0, source="conversation_mic"):
    machine.submit_utterance(
        _cfg(),
        reset_session(),
        text=text,
        parts=[text],
        source=source,
        has_question_mark=("？" in text or "?" in text),
        reason="statement" if statement else "closed",
        voice_sec=3.0,
        quiet_sec=3.5,
        is_statement=statement,
    )


def test_ack_only_utterance_is_never_dispatched():
    """纯应答（「哦，好的。」）不成题，但短陈述题照旧放行。"""
    machine, submitted = _machine()
    _utter(machine, "哦，好的。", statement=True)
    _utter(machine, "嗯嗯，行。", statement=True)
    assert submitted == []

    _utter(machine, "这个企业级的 AI 的测试平台。", statement=True)
    assert len(submitted) == 1


def test_every_normal_utterance_gets_an_answer():
    """口径（2026-11-18 晚用户反馈修正）：有内容的陈述照出、不判阶段、不去重，
    但寒暄/应答碎句不再成题。

    上午口径「说拜拜也照常出答案」被真机反馈推翻：反问环节讲作息、收尾说
    「好嘞，嗯，拜拜」各自成题后模型对着「拜拜」硬答一遍，用户体感是重复。
    门槛收到 6 个有效字（_STATEMENT_MIN_SIG_CHARS）：碎句丢、真题保
    （「正常上班 8 点半到 5 点半」这类有信息量的陈述照出）。复述同一问仍
    不去重（那是面试官的真实意图，重复感主要来自碎句而非复述）。
    """
    clock = {"now": 100.0}
    machine, submitted = _machine(clock=lambda: clock["now"])

    _utter(machine, "我在 AI 开发里面会提到 token、上下文窗口、temperature 这三个名词，是指什么？")
    clock["now"] += 8.0
    # 8 秒后复述同一问：仍然出答案（旧版本会按重复拦掉）
    _utter(machine, "token、上下文窗口、temperature，请依次回答啊。", statement=True)
    assert len(submitted) == 2

    clock["now"] += 30.0
    _utter(machine, "我们正常上班是早上 8 点半到 5 点半，周末双休。", statement=True)
    assert len(submitted) == 3
    clock["now"] += 20.0
    # 收尾寒暄碎句（有效字 <6）：不再成题
    _utter(machine, "好嘞，嗯，拜拜。", statement=True)
    assert len(submitted) == 3

    clock["now"] += 6.0
    _utter(machine, "那能具体讲一个吗？")
    assert len(submitted) == 4
    clock["now"] += 20.0
    _utter(machine, "你这 NI 的是用什么做的？用什么实现的？")
    assert len(submitted) == 5
