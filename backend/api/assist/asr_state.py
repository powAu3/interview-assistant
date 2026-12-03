"""ASR merge and question-group state machine for interview assist."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from services.stt import (
    build_asr_question_group_text,
    classify_asr_question_candidate,
    ends_with_terminal_punct,
    is_ack_only_utterance,
    is_asr_question_constraint_tail,
    is_viable_asr_question_group,
    join_transcription_fragments,
    transcription_for_publish,
    transcription_significant_len,
)
# 陈述题的合格标准（有效字下限）只在上游定义一次。
# 这里复用同一个常量，避免两处门槛各自漂移（见 _statement_utterance_is_viable）。
# 注意：判题侧现在只看有效字（_STATEMENT_MIN_SIG_CHARS=6），没有谓语正则了。
from api.assist.utterance import _STATEMENT_MIN_SIG_CHARS
from api.assist.scheduler import TaskPayload


@dataclass
class PendingASRGroup:
    source: str
    utterances: list[str] = field(default_factory=list)
    first_mono: float = 0.0
    last_mono: float = 0.0
    has_promote: bool = False
    # 原始 publish 里是否带问号：normalize/切句会把 ？ 剥掉，组内文本再查
    # 问号恒为 False——必须在源头记录（2026-11-08 回放：8-10 字真问题被误杀）
    has_question_mark: bool = False


class AssistAsrStateMachine:
    def __init__(
        self,
        *,
        broadcast: Callable[[dict], None],
        submit_answer_task: Callable[[TaskPayload], bool],
        begin_asr_turn: Callable[[], int],
        record_asr_turn: Callable[[float], None],
        is_high_churn_submission: Callable[[Any, float], bool],
        logger,
        append_late_constraint_tail: Callable[[str, str, float], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.broadcast = broadcast
        self.submit_answer_task = submit_answer_task
        self.begin_asr_turn = begin_asr_turn
        self.record_asr_turn = record_asr_turn
        self.is_high_churn_submission = is_high_churn_submission
        self.append_late_constraint_tail = append_late_constraint_tail or (lambda _text, _source, _now: False)
        self.logger = logger
        self.clock = clock
        self.merge_parts: list[str] = []
        self.merge_mono_first: Optional[float] = None
        self.merge_mono_last: Optional[float] = None
        # 连贯语音段持有中：最后一片没有终止标点，等续句或超时再送出（防一句话拆两问）
        self.merge_hold_active: bool = False
        self.pending_group: Optional[PendingASRGroup] = None

    def reset_merge_buffer(self):
        self.merge_parts = []
        self.merge_mono_first = None
        self.merge_mono_last = None
        self.merge_hold_active = False

    def reset_pending_group(self):
        self.pending_group = None

    def flush_question_group_now(self, cfg, session) -> None:
        group = self.pending_group
        if group is None:
            return
        self.pending_group = None
        if not is_viable_asr_question_group(
            group.utterances,
            getattr(cfg, "transcription_min_sig_chars", 2),
            force_promote=group.has_question_mark,
        ):
            # 漏题曾经在这里静默发生（2026-11-03 22:27:07 真实问题被吞）；必须留痕
            self.logger.info(
                "ASR_GROUP_DROPPED reason=not_viable utterances=%d text=%r",
                len(group.utterances),
                " | ".join(group.utterances)[:150],
            )
            return
        question_text = build_asr_question_group_text(
            group.utterances, force_promote=group.has_question_mark
        )
        if not question_text:
            self.logger.info(
                "ASR_GROUP_DROPPED reason=empty_text utterances=%d text=%r",
                len(group.utterances),
                " | ".join(group.utterances)[:150],
            )
            return
        now_mono = self.clock()
        high_churn_short = self.is_high_churn_submission(cfg, now_mono)
        turn_id = self.begin_asr_turn()
        self.record_asr_turn(now_mono)
        self.logger.info(
            "ASR_QUESTION turn=%d utterances=%d churn=%s text=%r",
            turn_id, len(group.utterances), high_churn_short,
            question_text[:150],
        )
        self.submit_answer_task(
            (
                question_text,
                None,
                False,
                group.source,
                {
                    "origin": "asr",
                    "asr_turn_id": turn_id,
                    "utterances": list(group.utterances),
                    "high_churn_short_answer": high_churn_short,
                    "dispatch_after_mono": now_mono + _asr_late_constraint_grace_sec(cfg),
                    "asr_tail_grace_until_mono": now_mono + _asr_late_constraint_grace_sec(cfg),
                },
            )
        )

    def submit_utterance(
        self,
        cfg,
        session,
        *,
        text: str,
        parts: list[str],
        source: str,
        has_question_mark: bool = False,
        incomplete: bool = False,
        reason: str = "closed",
        voice_sec: float = 0.0,
        quiet_sec: float = 0.0,
        is_statement: bool = False,
    ) -> None:
        """提交一句由 UtteranceAssembler 组装完成的话语。

        与 flush_question_group_now 共用派发路径，但文本已经是完整拼接结果，
        不再做 build_asr_question_group_text 的「连续追问」包装。
        """
        cleaned = (text or "").strip()
        if not cleaned:
            return
        items = [str(item).strip() for item in (parts or []) if str(item).strip()] or [cleaned]
        now_mono = self.clock()
        if not self._should_emit(cleaned):
            return
        if is_statement:
            # 陈述题走独立门槛（8 字 + 谓语），不再套 is_viable_asr_question_group。
            # 那个函数对「无问号、无 cue 的单条」要求 >= 20 有效字，而 20 字是给
            # 连贯长句兜底用的下限；陈述题的上游门槛本来只有 8 字。再过滤一次就会
            # 把 8-19 字的真陈述题（如 11 字「我看你这个 QPS 不高」）在派发口丢掉。
            viable = _statement_utterance_is_viable(cleaned)
        else:
            viable = is_viable_asr_question_group(
                items,
                getattr(cfg, "transcription_min_sig_chars", 2),
                force_promote=has_question_mark,
            )
        if not viable:
            self.logger.info(
                "ASR_UTTERANCE_DROPPED reason=not_viable parts=%d text=%r",
                len(items),
                cleaned[:150],
            )
            return
        high_churn_short = self.is_high_churn_submission(cfg, now_mono)
        turn_id = self.begin_asr_turn()
        self.record_asr_turn(now_mono)
        # 保持与旧链路一致的 ASR_QUESTION 行格式：日志回放脚本按该行提取问题
        self.logger.info(
            "ASR_QUESTION turn=%d utterances=%d churn=%s statement=%s text=%r",
            turn_id,
            len(items),
            high_churn_short,
            bool(is_statement),
            cleaned[:150],
        )
        self.logger.info(
            "ASR_UTTERANCE_CLOSED reason=%s incomplete=%s voice_sec=%.2f quiet_sec=%.2f parts=%d",
            reason,
            bool(incomplete),
            float(voice_sec),
            float(quiet_sec),
            len(items),
        )
        grace = _asr_utterance_dispatch_grace_sec(cfg)
        self.submit_answer_task(
            (
                cleaned,
                None,
                False,
                source,
                {
                    "origin": "asr",
                    "asr_turn_id": turn_id,
                    "utterances": items,
                    "high_churn_short_answer": high_churn_short,
                    "incomplete_utterance": bool(incomplete),
                    "utterance_is_statement": bool(is_statement),
                    "utterance_close_reason": reason,
                    "dispatch_after_mono": now_mono + grace,
                    "asr_tail_grace_until_mono": now_mono + grace,
                },
            )
        )

    # ------------------------------------------------------------------
    # 派发前过滤：只挡整句纯语气词
    # ------------------------------------------------------------------

    def _should_emit(self, text: str) -> bool:
        """成题闸门：只挡「整句只有语气词」的话，其余一律派发。

        口径（2026-11-18 用户明确「应出尽出」）：面试官正常说的话都该有答案，
        宁可多答一次，不可漏一题——漏题是当场卡壳。所以这里不做阶段判断、
        不做相似度去重、不认收尾语，唯一保留的是 `is_ack_only_utterance`：
        整句匹配「哦 / 好的 / 嗯嗯」，text 里没有任何实义词，出答案纯属浪费。

        「一句话被拆成多题」不在这里解决，由 utterance 层的续接词合并负责。
        """
        if is_ack_only_utterance(text):
            self.logger.info("ASR_UTTERANCE_DROPPED reason=ack_only text=%r", text[:120])
            return False
        return True

    def try_flush_question_group(self, cfg, session, now_mono: float, force: bool = False) -> None:
        group = self.pending_group
        if group is None:
            return
        confirm = _asr_confirm_window_sec(cfg)
        fast_confirm = _asr_fast_confirm_sec(cfg)
        max_wait = _asr_group_max_wait_sec(cfg)
        if group.has_promote and len(group.utterances) == 1:
            max_wait = max(max_wait, fast_confirm + confirm)
        since_last = now_mono - group.last_mono
        age = now_mono - group.first_mono
        if force or age >= max_wait:
            self.flush_question_group_now(cfg, session)
        elif group.has_promote and len(group.utterances) == 1 and since_last >= fast_confirm:
            self.flush_question_group_now(cfg, session)
        elif group.has_promote and since_last >= confirm:
            self.flush_question_group_now(cfg, session)
        elif not group.has_promote and since_last >= confirm * 2:
            self.flush_question_group_now(cfg, session)

    def handle_auto_detect_asr_text(self, cfg, session, pub: str, source: str, now_mono: float) -> None:
        # 问号必须在源头就记下来：normalize / classify 会把 ？ 剥掉，组内文本再查恒为 False。
        # 位置也必须在这两条「约束尾」early-return 之前——带问号的约束尾既不入组、
        # 又会在切句后按长度被误杀，不先算就等于把最强的问题信号丢了。
        raw_has_qm = ("？" in pub) or ("?" in pub)
        kind, cleaned = classify_asr_question_candidate(
            pub,
            getattr(cfg, "transcription_min_sig_chars", 2),
        )
        if not cleaned:
            return
        if (
            self.pending_group is None
            and kind == "candidate"
            and is_asr_question_constraint_tail(cleaned)
            and self.append_late_constraint_tail(cleaned, source, now_mono)
        ):
            return
        if (
            self.pending_group is not None
            and kind == "candidate"
            and is_asr_question_constraint_tail(cleaned)
        ):
            self.pending_group.utterances.append(cleaned)
            self.pending_group.last_mono = now_mono
            self.pending_group.source = source
            # 约束尾也要累加问号信号：只补文本不记信号，组内会退化成「无问号单条」，
            # 最终在 viability 里撞上 20 字门槛。
            self.pending_group.has_question_mark = self.pending_group.has_question_mark or raw_has_qm
            return
        self.try_flush_question_group(cfg, session, now_mono, False)
        if kind == "ignore" and self.pending_group is None:
            return
        if self.pending_group is None:
            self.pending_group = PendingASRGroup(
                source=source,
                utterances=[cleaned],
                first_mono=now_mono,
                last_mono=now_mono,
                has_promote=(kind == "promote"),
                has_question_mark=raw_has_qm,
            )
        else:
            self.pending_group.utterances.append(cleaned)
            self.pending_group.last_mono = now_mono
            self.pending_group.source = source
            self.pending_group.has_promote = self.pending_group.has_promote or kind == "promote"
            self.pending_group.has_question_mark = self.pending_group.has_question_mark or raw_has_qm

    def flush_merge_buffer_now(self, cfg, session) -> None:
        if not self.merge_parts:
            return
        parts = list(self.merge_parts)
        self.merge_parts.clear()
        self.merge_mono_first = None
        self.merge_mono_last = None
        self.merge_hold_active = False
        merged_raw = join_transcription_fragments(parts)
        min_sig = getattr(cfg, "transcription_min_sig_chars", 2)
        pub = transcription_for_publish(merged_raw, min_sig)
        if not pub:
            return
        session.add_transcription(pub)
        self.broadcast({"type": "transcription", "text": pub})
        if cfg.auto_detect:
            source = (
                "conversation_loopback"
                if session.capture_is_loopback
                else "conversation_mic"
            )
            self.handle_auto_detect_asr_text(cfg, session, pub, source, self.clock())

    def try_flush_merge_buffer(self, cfg, session, now_mono: float, force: bool = False) -> None:
        if not self.merge_parts:
            return
        gap = float(getattr(cfg, "assist_transcription_merge_gap_sec", 2.0) or 0.0)
        max_wait = float(getattr(cfg, "assist_transcription_merge_max_sec", 12.0) or 12.0)
        if max_wait < 1.0:
            max_wait = 12.0
        if force:
            self.flush_merge_buffer_now(cfg, session)
            return
        if gap <= 0:
            return
        if self.merge_mono_last is None:
            return
        since_last = now_mono - self.merge_mono_last
        burst_age = (now_mono - self.merge_mono_first) if self.merge_mono_first is not None else 0.0
        if self.merge_hold_active:
            # 连贯语音段持有中：普通 gap 规则让位给未完句持有，
            # 但 max_wait 必须保留——FunASR 丢标点时 ends_with_terminal_punct 恒为 False，
            # 整段会一直 hold 住无限累积、永不送题（旧链路的 12s 上限就是这么丢的）。
            if since_last >= _asr_contiguous_hold_sec(cfg) or burst_age >= max_wait:
                self.flush_merge_buffer_now(cfg, session)
            return
        if since_last >= gap or burst_age >= max_wait:
            self.flush_merge_buffer_now(cfg, session)

    def append_transcription_fragment(
        self,
        cfg,
        session,
        pub: str,
        now_mono: float,
        force_flush_tail: bool = False,
        contiguous: bool = False,
    ) -> None:
        gap = float(getattr(cfg, "assist_transcription_merge_gap_sec", 2.0) or 0.0)
        if gap <= 0:
            session.add_transcription(pub)
            self.broadcast({"type": "transcription", "text": pub})
            if cfg.auto_detect:
                source = (
                    "conversation_loopback"
                    if session.capture_is_loopback
                    else "conversation_mic"
                )
                self.handle_auto_detect_asr_text(cfg, session, pub, source, now_mono)
            return
        if self.merge_parts and not contiguous:
            # 连贯语音链被非连贯片段打断：先把持有中的未完句送出，
            # 避免把面试官下一句话拼进上一题的转写批次
            self.flush_merge_buffer_now(cfg, session)
        if not self.merge_parts:
            self.merge_mono_first = now_mono
        self.merge_parts.append(pub)
        self.merge_mono_last = now_mono
        self.merge_hold_active = bool(contiguous) and not ends_with_terminal_punct(pub)
        if force_flush_tail:
            self.flush_merge_buffer_now(cfg, session)
        elif not self.merge_hold_active:
            self.try_flush_merge_buffer(cfg, session, now_mono, False)


def _statement_utterance_is_viable(text: str) -> bool:
    """陈述式话语的独立成题门槛，与 utterance.py 的判定保持一致。

    只挡纯语气词（「嗯」「好的」）：陈述句一律放行成题，不再要求 8 字或谓语。
    这里若再套 is_viable_asr_question_group 的 20 字下限，等于把上游已放行的
    话在派发口二次过滤，表现为「明明问了、提词框毫无反应」。
    """
    normalized = (text or "").strip()
    if not normalized:
        return False
    return transcription_significant_len(normalized) >= _STATEMENT_MIN_SIG_CHARS


def _asr_confirm_window_sec(cfg) -> float:
    confirm = float(getattr(cfg, "assist_asr_confirm_window_sec", 0.45) or 0.0)
    return max(0.0, min(5.0, confirm))


def _asr_group_max_wait_sec(cfg) -> float:
    max_wait = float(getattr(cfg, "assist_asr_group_max_wait_sec", 1.2) or 0.0)
    return max(0.2, min(8.0, max_wait))


def _asr_fast_confirm_sec(cfg) -> float:
    fast = float(getattr(cfg, "assist_asr_fast_confirm_sec", 1.15) or 0.0)
    return max(0.1, min(2.0, fast))


def _asr_contiguous_hold_sec(cfg) -> float:
    """连贯语音段的未完句持有秒数；0 = 关闭持有（下一个 flush tick 按普通 gap 规则送出）。"""
    hold = float(getattr(cfg, "assist_asr_contiguous_hold_sec", 4.5) or 0.0)
    return max(0.0, min(15.0, hold))


def _asr_late_constraint_grace_sec(cfg) -> float:
    grace = float(getattr(cfg, "assist_asr_late_constraint_grace_sec", 1.2) or 0.0)
    return max(0.0, min(3.0, grace))


def _asr_utterance_dispatch_grace_sec(cfg) -> float:
    """话语级组装的派发宽限（默认 0）。

    旧链路的 1.2s「尾句宽限」只为 `append_late_constraint_tail` 服务——它把
    派发后才到的半句并回上一问。新链路按语音时间轴拼句（join_gap 2.0s），
    宽限窗口内能到达的续句早就并进同一 utterance 了，而 `submit_utterance`
    也从不调用尾句追加，所以这段等待是纯延迟：每问白等 1s。
    """
    grace = float(getattr(cfg, "assist_utterance_dispatch_grace_sec", 0.0) or 0.0)
    return max(0.0, min(2.0, grace))


def asr_interrupt_running(cfg) -> bool:
    return bool(getattr(cfg, "assist_asr_interrupt_running", True))
