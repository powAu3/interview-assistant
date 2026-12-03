"""Answer generation worker for the assist pipeline."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from core.config import get_config
from core.session import get_session, conversation_lock
from services.stt import (
    classify_followup,
    is_ack_only_answer,
    normalize_transcription_for_analysis,
)
from services.storage.resume_history import ensure_active_resume_loaded
from services.llm import (
    PROMPT_MODE_ASR_REALTIME,
    PROMPT_MODE_MANUAL_TEXT,
    PROMPT_MODE_SERVER_SCREEN,
    PROMPT_MODE_WRITTEN_EXAM,
    PREV_ANSWER_FACT_RULE,
    PromptMode,
    build_system_prompt,
    chat_stream_single_model,
    create_answer_stream_sanitizer,
    get_token_stats,
    LLMAuthError,
    LLMConnectionError,
    LLMError,
    LLMRateLimit,
    LLMServerError,
    LLMTimeout,
    postprocess_answer_for_mode,
)
from api.assist.scheduler import TaskPayload


@dataclass(frozen=True)
class AnswerWorkerDeps:
    abort_check: Callable[[], bool]
    is_session_current: Callable[[int], bool]
    flush_commit: Callable[[int, Callable[[], None]], None]
    mark_seq_skipped: Callable[[int], None]
    submit_knowledge_record: Callable[[str, str, str, str], bool]
    broadcast: Callable[[dict], None]
    logger: Any
    error_logger: Any
    start_abort_check: Optional[Callable[[], bool]] = None
    model_cfg_snapshot: Any = None
    # The dispatcher captures the complete immutable configuration that was
    # active when the task claimed a model.  Runtime/session state is still
    # read through the callbacks above, but prompt and generation settings
    # must not drift while a queued worker is waiting to start.
    config_snapshot: Any = None


def _screen_region_label(region: str) -> str:
    labels = {
        "full": "主显示器全屏",
        "left_half": "主显示器左半屏",
        "right_half": "主显示器右半屏",
        "top_half": "主显示器上半屏",
        "bottom_half": "主显示器下半屏",
    }
    return labels.get(region, "主显示器左半屏")


def prompt_server_screen_code(language: str, region: str) -> str:
    where = _screen_region_label(region)
    return (
        f"下图来自运行本后端的电脑「{where}」的实时画面，可能包含题目描述、输入输出约束或代码片段。\n\n"
        f"请基于图中可见信息作答。若是编程题，代码请优先使用 {language}（SQL 题使用 sql）。\n\n"
        "请尽量按以下顺序组织：题目理解、主方案代码、备选方案代码（1-2 个）、方案对比、思路与复杂度、测试用例设计。\n"
        "如果关键信息看不清，请明确说明缺失项，不要编造；可在合理假设下给出最小可执行方案。"
    )


# 面试官说的是陈述（「我看你这个 QPS 不高」「这块的坑我听听」）时也成题。
# 必须显式告诉模型这是陈述，否则它会把陈述当问句硬答，或者先复述原句再答
# （「你说的是 X，那我回答…」），这两类都是最重的 AI 感。
_STATEMENT_UTTERANCE_HINT = (
    "（面试官这句是陈述/评价，没有明确提问。请顺着这句话里的技术点往下讲，"
    "给出可接话的判断和支撑；不要反问，不要复述这句话本身。）\n"
)


def _normalize_task_images(image: Any) -> list[str]:
    if isinstance(image, list):
        return [str(x) for x in image if x]
    if image:
        return [str(image)]
    return []


def _image_payload_chars(images: list[str]) -> int:
    return sum(len(img or "") for img in images)


def _message_text_chars(messages: list[dict]) -> int:
    total = 0
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            total += len(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    total += len(str(part.get("text") or ""))
    return total


def _clip_text(text: str, max_chars: int) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 1)].rstrip() + "…"


def _context_excerpt(text: str, max_chars: int) -> str:
    cleaned = " ".join(str(text or "").split())
    budget = max(80, int(max_chars or 0))
    if len(cleaned) <= budget:
        return cleaned
    if budget <= 140:
        return _clip_text(cleaned, budget)
    head_budget = max(60, min(120, budget // 2))
    tail_budget = max(60, budget - head_budget - 3)
    return f"{cleaned[:head_budget].rstrip()}…{cleaned[-tail_budget:].lstrip()}"


def _written_exam_question_context_label(question: str, source: str) -> str:
    cleaned = " ".join(str(question or "").split())
    if (
        cleaned.startswith("下图来自运行本后端")
        or "请基于图中可见信息作答" in cleaned
    ):
        if source == "server_screen_multi":
            return "上一批连续截图题面（无 OCR 文本，以上一版答案和当前截图为准）"
        return "上一张截图题面（无 OCR 文本，以上一版答案和当前截图为准）"
    return _clip_text(cleaned, 260)


def _written_exam_followup_context(session_ref, *, source: str, image_count: int) -> str:
    if image_count <= 0 or not (source or "").startswith("server_screen_"):
        return ""
    recent_qas = [
        qa
        for qa in session_ref.qa_pairs[-4:]
        if (qa.question or qa.answer)
        and (qa.source or "").startswith("server_screen_")
        and not (qa.source or "").endswith("exam_preflight")
    ][-2:]
    if not recent_qas:
        return ""

    lines = [
        "[笔试连续截图上下文]",
        "当前截图优先级最高: 若截图里出现新增规则、隐藏/边界条件、失败用例、编译/运行报错、预期输出和实际输出, 必须据此修正上一版答案。",
        "不要因为上一版代码已存在就忽略当前截图; 若当前截图显示上一版未通过, 直接输出修正后的完整可提交代码。",
        "如果当前截图明显是新题或与上一题无关, 忽略下面旧答案, 按新题作答。",
        "最近上一版答案参考:",
    ]
    for idx, qa in enumerate(recent_qas, start=1):
        lines.append(
            f"{idx}. 题目/截图: {_written_exam_question_context_label(qa.question, qa.source)}"
        )
        lines.append(f"   上一版答案: {_clip_text(qa.answer, 900)}")
    return "\n".join(lines)


def _candidate_context_settings(cfg) -> tuple[bool, int, int, int]:
    enabled = bool(getattr(cfg, "candidate_asr_enabled", False)) and bool(
        getattr(cfg, "candidate_context_enabled", True)
    )
    return (
        enabled,
        max(0, min(2000, int(getattr(cfg, "candidate_context_wait_ms", 0) or 0))),
        max(100, min(4000, int(getattr(cfg, "candidate_context_max_chars", 900) or 900))),
        max(1, min(100, int(getattr(cfg, "candidate_context_min_chars", 6) or 6))),
    )


_CANDIDATE_BACKGROUND_STOP_TERMS = frozenset(
    {
        "一个",
        "一下",
        "上一个",
        "上一轮",
        "上一",
        "上轮",
        "上面",
        "下一个",
        "这个",
        "那个",
        "这些",
        "那些",
        "怎么",
        "如何",
        "什么",
        "为什么",
        "为什",
        "可以",
        "能不能",
        "你们",
        "我们",
        "他们",
        "里面",
        "就是",
        "如果",
        "然后",
        "还有",
        "另外",
        "但是",
        "不过",
        "具体",
        "详细",
        "展开",
        "补充",
        "介绍",
        "讲讲",
        "说说",
        "回答",
        "问题",
        "项目",
        "经历",
        "业务",
        "核心",
        "实现",
        "处理",
        "方案",
        "使用",
        "用了",
        "实际",
        "讲的是",
        "候选",
        "候选人",
    }
)
_CANDIDATE_BACKGROUND_EN_STOP_TERMS = frozenset(
    {
        "and",
        "are",
        "can",
        "could",
        "did",
        "does",
        "for",
        "how",
        "that",
        "the",
        "this",
        "what",
        "when",
        "why",
        "would",
        "you",
        "your",
    }
)


def _candidate_background_topic_terms(text: str) -> set[str]:
    normalized = normalize_transcription_for_analysis(text).lower()
    if not normalized:
        return set()
    terms: set[str] = set()
    for token in re.findall(r"[a-z0-9][a-z0-9_+#.-]{1,}", normalized):
        cleaned = token.strip("._-")
        if len(cleaned) >= 2 and cleaned not in _CANDIDATE_BACKGROUND_EN_STOP_TERMS:
            terms.add(cleaned)

    for block in re.findall(r"[\u4e00-\u9fff]+", normalized):
        max_size = min(4, len(block))
        for size in range(2, max_size + 1):
            for start in range(0, len(block) - size + 1):
                term = block[start: start + size]
                if term not in _CANDIDATE_BACKGROUND_STOP_TERMS:
                    terms.add(term)
    return terms


_FOLLOWUP_BRIDGE_PREFIXES = (
    "那",
    "那么",
    "然后",
    "所以",
    "但是",
    "不过",
    "另外",
    "还有",
    "这个",
    "那个",
    "这样",
    "这种",
    "刚才",
    "前面",
    "上面",
    "how",
    "why",
    "what about",
    "then",
    "so",
    "and",
    "also",
    "could you",
    "can you",
)
_FOLLOWUP_BRIDGE_PHRASES = (
    "刚才说的",
    "前面说的",
    "上一个",
    "上一轮",
    "这个怎么",
    "那个怎么",
    "怎么验证",
    "为什么不",
    "展开讲",
    "详细讲",
    "具体讲",
    "举个例子",
    "补充一下",
    "接着说",
    "继续说",
    "you just mentioned",
    "you said",
    "previous one",
    "last round",
    "how did you",
    "how would you",
    "how do you",
    "why did you",
    "why not",
    "can you elaborate",
    "could you elaborate",
    "give an example",
    "tell me more",
    "continue",
)

_RESUME_CONTEXT_NEGATIONS = (
    "不要结合项目",
    "不结合项目",
    "不用结合项目",
    "别结合项目",
    "不要参考项目",
    "不参考项目",
    "不用参考项目",
    "别参考项目",
    "不要带项目",
    "不带项目",
    "不用带项目",
    "别带项目",
    "先不说项目",
    "先别说项目",
    "和项目无关",
    "跟项目无关",
    "与项目无关",
    "不要结合简历",
    "不结合简历",
    "不用结合简历",
    "别结合简历",
    "不要参考简历",
    "不参考简历",
    "不用参考简历",
    "别参考简历",
    "不要看简历",
    "不看简历",
    "不用看简历",
    "别看简历",
    "和简历无关",
    "跟简历无关",
    "与简历无关",
    "without resume",
    "without my resume",
    "without your resume",
    "not based on resume",
    "not based on my resume",
    "not based on your resume",
    "ignore resume",
    "ignore my resume",
    "ignore your resume",
    "do not use resume",
    "don't use resume",
    "without project context",
    "no project context",
    "not based on project",
    "not based on my project",
    "not based on your project",
    "ignore project",
    "ignore my project",
    "ignore your project",
    "do not use project",
    "don't use project",
    "do not relate to my project",
    "don't relate to my project",
    "do not relate to your project",
    "don't relate to your project",
    "do not relate it to my project",
    "don't relate it to my project",
    "do not relate it to your project",
    "don't relate it to your project",
    "do not combine with project",
    "don't combine with project",
)
_CHINESE_RESUME_NEGATION_ACTIONS = (
    "不要结合",
    "不结合",
    "不用结合",
    "别结合",
    "不要参考",
    "不参考",
    "不用参考",
    "别参考",
    "不要带",
    "不带",
    "不用带",
    "别带",
    "不要看",
    "不看",
    "不用看",
    "别看",
    "不要基于",
    "不基于",
    "不用基于",
    "别基于",
    "先不说",
    "先别说",
)
_CHINESE_RESUME_NEGATION_TARGETS = ("项目", "简历")
_CHINESE_RESUME_UNRELATED_PREFIXES = ("和", "跟", "与")
_CHINESE_RESUME_UNRELATED_MARKERS = ("无关", "没关系", "没有关系")


def _contains_resume_context_negation(normalized_lc: str) -> bool:
    if any(phrase in normalized_lc for phrase in _RESUME_CONTEXT_NEGATIONS):
        return True
    for action in _CHINESE_RESUME_NEGATION_ACTIONS:
        start = normalized_lc.find(action)
        while start >= 0:
            tail = normalized_lc[start + len(action): start + len(action) + 14]
            if any(target in tail for target in _CHINESE_RESUME_NEGATION_TARGETS):
                return True
            start = normalized_lc.find(action, start + 1)
    for prefix in _CHINESE_RESUME_UNRELATED_PREFIXES:
        start = normalized_lc.find(prefix)
        while start >= 0:
            tail = normalized_lc[start + len(prefix): start + len(prefix) + 14]
            if (
                any(target in tail for target in _CHINESE_RESUME_NEGATION_TARGETS)
                and any(marker in tail for marker in _CHINESE_RESUME_UNRELATED_MARKERS)
            ):
                return True
            start = normalized_lc.find(prefix, start + 1)
    return False


def _followup_needs_bridge(question_text: str) -> bool:
    normalized = normalize_transcription_for_analysis(question_text)
    if not normalized:
        return False
    normalized_lc = normalized.lower()
    if len(normalized) <= 18:
        return True
    if any(phrase in normalized_lc for phrase in _FOLLOWUP_BRIDGE_PHRASES) and len(normalized) <= 64:
        return True
    if any(normalized_lc.startswith(prefix) for prefix in _FOLLOWUP_BRIDGE_PREFIXES) and len(normalized) <= 56:
        return True
    return False



def _question_rejects_resume_context(question_text: str) -> bool:
    normalized = normalize_transcription_for_analysis(question_text)
    if not normalized:
        return False
    return _contains_resume_context_negation(normalized.lower())


def _should_include_resume_context(
    prompt_mode: PromptMode,
    question_text: str,
    *,
    last_qa=None,
    is_followup: bool = False,
    followup_needs_bridge: bool = False,
) -> bool:
    """简历上下文默认随 prompt 提供（截断 1800 字，成本可控）。

    "这题跟简历有没有关"的决策交给模型按 _RESUME_TWO_MODE_RULE 自行判断——
    cue 正则会漏判口语化指涉（2026-11-04 实战：面试官问"你在虾皮做的挺久"，
    cue 表没有公司名 → 简历未注入 → 模型误称"没有虾皮经历"）。
    唯一硬短路：用户明确说不要结合项目/简历。
    """
    del prompt_mode, is_followup, followup_needs_bridge
    # 否决约束继承：上一问明确"不要结合项目"，短追问也保持关闭
    if _question_rejects_resume_context(question_text):
        return False
    if last_qa is not None and _question_rejects_resume_context(getattr(last_qa, "question", "")):
        return False
    return True


def _empty_history_stats(profile: str) -> dict[str, Any]:
    return {
        "messages": 0,
        "history_messages": 0,
        "stripped_images": 0,
        "profile": profile,
        "raw_text_chars": 0,
        "trimmed_text_chars": 0,
        "max_chars_per_message": 0,
        "total_char_budget": 0,
    }


def _history_context_options(prompt_mode: PromptMode, written_exam: bool) -> dict[str, Any]:
    if written_exam:
        return {
            "profile": "written_none",
            "turns": 0,
            "max_chars_per_message": 0,
            "include_summary": False,
            "total_char_budget": 0,
        }
    if prompt_mode == PROMPT_MODE_ASR_REALTIME:
        return {
            "profile": "asr_compact",
            "turns": 1,
            "max_chars_per_message": 520,
            "include_summary": False,
            "total_char_budget": 1100,
        }
    if prompt_mode == PROMPT_MODE_SERVER_SCREEN:
        return {
            "profile": "screen_light",
            "turns": 1,
            "max_chars_per_message": 700,
            "include_summary": False,
            "total_char_budget": 900,
        }
    if prompt_mode == PROMPT_MODE_MANUAL_TEXT:
        return {
            "profile": "manual_balanced",
            "turns": 3,
            "max_chars_per_message": 900,
            "include_summary": True,
            "total_char_budget": 2600,
        }
    return {
        "profile": "default",
        "turns": None,
        "max_chars_per_message": None,
        "include_summary": True,
        "total_char_budget": None,
    }


def _max_tokens_for_prompt(
    prompt_mode: PromptMode,
    cfg,
    *,
    high_churn_short_answer: bool = False,
) -> int:
    base_limit = max(1, int(getattr(cfg, "max_tokens", 4096) or 4096))
    if prompt_mode == PROMPT_MODE_ASR_REALTIME:
        cap = (
            int(getattr(cfg, "assist_realtime_high_churn_max_tokens", 420) or 420)
            if high_churn_short_answer
            else int(getattr(cfg, "assist_realtime_max_tokens", 2200) or 2200)
        )
        return max(1, min(base_limit, cap))
    return base_limit


def _wait_for_candidate_context_if_pending(session_ref, qa_id: str, wait_ms: int) -> None:
    if wait_ms <= 0 or not qa_id:
        return
    deadline = time.monotonic() + (wait_ms / 1000.0)
    while time.monotonic() < deadline:
        if not getattr(session_ref, "has_candidate_asr_pending_for_qa", lambda *_args, **_kwargs: False)(qa_id):
            return
        time.sleep(0.025)


def _supports_candidate_context_source(source: str, meta: dict[str, Any]) -> bool:
    if source == "manual_text":
        return True
    if source in ("asr", "conversation_loopback", "conversation_mic"):
        return True
    return meta.get("origin") == "asr"


def prompt_mode_for_task(
    source: str,
    manual_input: bool,
    written_exam: bool = False,
) -> PromptMode:
    if written_exam:
        return PROMPT_MODE_WRITTEN_EXAM
    if (source or "").startswith("server_screen_"):
        return PROMPT_MODE_SERVER_SCREEN
    if manual_input:
        return PROMPT_MODE_MANUAL_TEXT
    return PROMPT_MODE_ASR_REALTIME


def process_question_parallel(
    task: TaskPayload,
    seq: int,
    model_idx: int,
    sess_v: int,
    deps: AnswerWorkerDeps,
):
    question_text, image, manual_input, source, meta = task
    exam_preflight_id = str(meta.get("exam_preflight_id") or "") if meta.get("exam_preflight") else ""
    qa_id = f"qa-{seq}-{int(time.time() * 1000)}"

    def _broadcast(data: dict) -> None:
        if exam_preflight_id:
            data = {**data, "exam_preflight_id": exam_preflight_id}
        deps.broadcast(data)
        if exam_preflight_id:
            try:
                from .exam_test import record_exam_preflight_answer_event

                record_exam_preflight_answer_event(data)
            except Exception as exc:  # noqa: BLE001
                deps.error_logger.warning("exam preflight event record failed: %s", exc)

    # Prefer the dispatch-time snapshot.  Falling back to get_config keeps
    # this worker usable from older callers/tests that invoke it directly.
    # 简历加载失败不得中断答题：调用方 _run_answer_worker 只有 finally 没有 except，
    # 异常一旦逃逸，seq 既不落库也不 mark_seq_skipped，_next_commit_seq 会永久卡死。
    # 因此这里吞掉异常（仅记 warning），继续走正常 / 降级路径，由后续分支负责 seq 前进。
    try:
        ensure_active_resume_loaded()
    except Exception as exc:  # noqa: BLE001
        deps.error_logger.warning(
            "ACTIVE_RESUME_LOAD_FAILED id=%s seq=%d: %s", qa_id, seq, exc
        )
    cfg = deps.config_snapshot if deps.config_snapshot is not None else get_config()
    model_cfg = deps.model_cfg_snapshot
    if model_cfg is None and (model_idx < 0 or model_idx >= len(cfg.models)):
        deps.error_logger.warning(
            "ANSWER_MODEL_STALE id=%s seq=%d model_idx=%d model_count=%d",
            qa_id,
            seq,
            model_idx,
            len(cfg.models),
        )
        _broadcast(
            {
                "type": "answer_error",
                "id": qa_id,
                "stage": "generation",
                "message": "答题模型配置已变更，请重新提交问题。",
            }
        )
        deps.mark_seq_skipped(seq)
        return
    if model_cfg is None:
        model_cfg = cfg.models[model_idx]
    if deps.start_abort_check is not None and deps.start_abort_check():
        deps.mark_seq_skipped(seq)
        return

    written_exam = bool(getattr(cfg, "written_exam_mode", False))
    written_exam_think = bool(getattr(cfg, "written_exam_think", False))
    prompt_mode = prompt_mode_for_task(source, manual_input, written_exam=written_exam)
    high_churn_short_answer = bool(meta.get("high_churn_short_answer", False))

    kb_hits: list = []
    kb_latency_ms = 0
    kb_degraded = False
    if (
        bool(getattr(cfg, "kb_enabled", False))
        and prompt_mode in set(getattr(cfg, "kb_trigger_modes", []) or [])
        and (question_text or "").strip()
    ):
        try:
            from services.kb.retriever import retrieve as _kb_retrieve

            deadline_ms = (
                int(getattr(cfg, "kb_asr_deadline_ms", 80) or 80)
                if prompt_mode == PROMPT_MODE_ASR_REALTIME
                else int(getattr(cfg, "kb_deadline_ms", 150) or 150)
            )
            t0 = time.monotonic()
            kb_hits = _kb_retrieve(
                question_text,
                k=int(getattr(cfg, "kb_top_k", 4) or 4),
                deadline_ms=deadline_ms,
                mode=prompt_mode,
            )
            kb_latency_ms = int((time.monotonic() - t0) * 1000)
        except Exception as exc:
            deps.error_logger.warning("kb retrieve in answer worker failed: %s", exc)
            kb_hits = []
            kb_degraded = True

    images = _normalize_task_images(image)
    # 只改喂给模型的那份题干，DB / 日志 / 提词框展示仍是面试官原话。
    question_for_llm = (
        _STATEMENT_UTTERANCE_HINT + question_text
        if meta.get("utterance_is_statement")
        else question_text
    )

    if images:
        user_for_llm: Any = [
            {"type": "text", "text": question_for_llm},
        ]
        for data_url in images:
            user_for_llm.append({"type": "image_url", "image_url": {"url": data_url}})
    else:
        user_for_llm = question_for_llm

    with conversation_lock:
        session_ref = get_session()
        if written_exam:
            base_messages = []
            history_stats = {"messages": 0, "history_messages": 0, "stripped_images": 0}
            written_followup_context = (
                ""
                if exam_preflight_id
                else _written_exam_followup_context(
                    session_ref,
                    source=source,
                    image_count=len(images),
                )
            )
        else:
            history_options = _history_context_options(prompt_mode, written_exam)
            base_messages = list(session_ref.get_conversation_messages_for_llm(**history_options))
            history_stats = dict(getattr(session_ref, "last_llm_history_stats", {}) or {})
            written_followup_context = ""
        last_qa = session_ref.get_last_qa()
        candidate_context_enabled, candidate_wait_ms, candidate_max_chars, candidate_min_chars = _candidate_context_settings(cfg)
        candidate_source_ok = _supports_candidate_context_source(source, meta)
        should_use_candidate_context = bool(
            not written_exam
            and not images
            and last_qa
            and candidate_source_ok
            and candidate_context_enabled
        )
        actual_spoken_answer = (
            session_ref.get_candidate_answer_for_qa(last_qa.id, max_chars=candidate_max_chars)
            if last_qa
            and should_use_candidate_context
            else ""
        )

    if should_use_candidate_context and last_qa:
        _wait_for_candidate_context_if_pending(session_ref, last_qa.id, candidate_wait_ms)
        with conversation_lock:
            actual_spoken_answer = session_ref.get_candidate_answer_for_qa(
                last_qa.id,
                max_chars=candidate_max_chars,
            )
    if len(actual_spoken_answer.strip()) < candidate_min_chars:
        actual_spoken_answer = ""
    candidate_context_chars = len(actual_spoken_answer[:candidate_max_chars]) if actual_spoken_answer else 0

    is_followup = False
    followup_needs_bridge = False
    if (
        not written_exam
        and not images
        and last_qa
        and _supports_candidate_context_source(source, meta)
        and classify_followup(question_text, last_qa.question, actual_spoken_answer or last_qa.answer[:500])
    ):
        # 仅用于 ANSWER_START 日志观测；上下文装配不再按它分支——
        # "是追问还是新题"交给模型结合 [上一轮问答] 自行判断（用户指令：
        # 把决策更多的交给大模型，正则表会漏判口语化切题/回指）
        is_followup = True
        followup_needs_bridge = _followup_needs_bridge(question_text)
    prev_answer_budget = max(160, min(280, candidate_max_chars // 3 if candidate_max_chars > 0 else 160))
    prev_answer_summary = _context_excerpt(last_qa.answer, prev_answer_budget) if last_qa else ""

    if not written_exam and not images and last_qa:
        # 统一上一轮问答块：无论追问还是新题都提供，判断交给模型——
        # 追问就接着深挖，新话题就独立作答（2026-11-04 实战：追问正则误判
        # 会把新题接上错误锚点；中性框架让模型自己决定最稳）
        actual_block = (
            f"候选人麦克风转写（辅助参考，可能有识别误差）：{actual_spoken_answer[:candidate_max_chars]}\n"
            if actual_spoken_answer
            else ""
        )
        user_for_llm = (
            f"[上一轮问答] 面试官上一问：{last_qa.question}\n"
            f"你上次回答的要点：{prev_answer_summary}\n"
            f"{actual_block}"
            "使用规则：只把上一轮当作主题锚点——当前问题是追问就在同一主题上接着讲"
            "（讲清技术思路和做法，不是给经历补细节），"
            "是新话题就独立作答，不要硬套上一题的方向或细节，也不要重复上一轮已说过的内容（拆分题合并场景除外，见下）。"
            "拆分题合并：实时转写常把一个问题拆成两段——若「现在面试官说」读起来像上一问的"
            "后半句（省略主语、只补条件/维度/例子，如上一问「介绍一下调优思路」+本句"
            "「主要是调框架还是调参数」），把上一问与本句合并成一道完整问题再作答，"
            "本句的限定条件必须遵守，先前已答内容可精炼收编进新答案；"
            "只有本句能独立成题时才当新题。"
            + (
                "候选人麦克风转写用于理解你上一轮回答的大意，明显识别错时降权使用，不要当作逐字稿。"
                if actual_spoken_answer
                else ""
            )
            + "\n"
            + PREV_ANSWER_FACT_RULE
            + "\n"
            f"现在面试官说：{question_for_llm}"
        )

    if prompt_mode == PROMPT_MODE_ASR_REALTIME and not images and last_qa:
        # 上一轮问答已由统一块承载，ASR 历史清空避免重复注入。
        # 必须与上面的统一块同条件（not images）：附图轮次统一块不注入，
        # 若这里仍清空历史，会同时丢掉历史与上一轮问答上下文。
        base_messages = []
        history_stats = _empty_history_stats(
            "asr_followup_bridge" if followup_needs_bridge else "asr_prev_anchor"
        )
    elif prompt_mode == PROMPT_MODE_MANUAL_TEXT and last_qa and base_messages:
        # manual 历史为 3 轮，统一块已含上一轮问答——截掉最后一条用户消息避免重复
        try:
            if last_qa.question in str(base_messages[-1].get("content", "")):
                base_messages = base_messages[:-1]
                if base_messages and base_messages[-1]["role"] == "assistant":
                    base_messages = base_messages[:-1]
                history_stats["history_messages"] = len(base_messages)
        except Exception:
            pass

    if written_followup_context:
        if isinstance(user_for_llm, list):
            if user_for_llm and isinstance(user_for_llm[0], dict) and user_for_llm[0].get("type") == "text":
                user_for_llm[0] = {
                    **user_for_llm[0],
                    "text": f"{written_followup_context}\n\n[当前截图/题面]\n{question_text}",
                }
            else:
                user_for_llm.insert(
                    0,
                    {
                        "type": "text",
                        "text": f"{written_followup_context}\n\n[当前截图/题面]\n{question_text}",
                    },
                )
        else:
            user_for_llm = f"{written_followup_context}\n\n[当前题面]\n{question_text}"

    with conversation_lock:
        session_ref.close_candidate_answer_window()

    system_prompt = build_system_prompt(
        manual_input=manual_input,
        mode=prompt_mode,
        screen_region=getattr(cfg, "screen_capture_region", "left_half"),
        high_churn_short_answer=high_churn_short_answer,
        kb_hits=kb_hits or None,
        include_resume=_should_include_resume_context(
            prompt_mode,
            question_text,
            last_qa=last_qa,
            is_followup=is_followup,
            followup_needs_bridge=followup_needs_bridge,
        ),
        # 会话级 JD：面试结束后 session.clear() 会清掉，不会带到下一场
        job_description=getattr(session_ref, "job_description", ""),
    )

    messages_for_llm = base_messages + [{"role": "user", "content": user_for_llm}]
    deps.logger.info(
        "LLM_INPUT_STATS source=%s prompt_mode=%s written_exam=%s image_count=%d "
        "image_payload_chars=%d history_used=%s history_profile=%s history_messages=%d "
        "historical_images_stripped=%d history_text_raw_chars=%d "
        "history_text_trimmed_chars=%d candidate_context_chars=%d "
        "message_count=%d text_chars=%d",
        source,
        prompt_mode,
        written_exam,
        len(images),
        _image_payload_chars(images),
        bool(base_messages),
        str(history_stats.get("profile", "default")),
        int(history_stats.get("history_messages", 0) or 0),
        int(history_stats.get("stripped_images", 0) or 0),
        int(history_stats.get("raw_text_chars", 0) or 0),
        int(history_stats.get("trimmed_text_chars", 0) or 0),
        candidate_context_chars,
        len(messages_for_llm),
        _message_text_chars(messages_for_llm),
    )

    if len(images) > 1:
        display_question = f"{question_text} [📷 多图 x{len(images)}]"
    else:
        display_question = question_text + (" [📷 附图]" if images else "")
    deps.logger.info(
        "ANSWER_START id=%s model=%s source=%s followup=%s q=%r",
        qa_id,
        model_cfg.name,
        source,
        is_followup,
        question_text[:120],
    )
    _broadcast(
        {
            "type": "answer_start",
            "id": qa_id,
            "question": display_question,
            "source": source,
            "model_name": model_cfg.name,
            "model_index": model_idx,
        }
    )
    # 候选人回答窗口用于下一轮上下文、知识记录或后续手动复盘；只要候选人 ASR 开启就绑定 qa_id。
    should_open_candidate_window = (
        _supports_candidate_context_source(source, meta)
        and (
            candidate_context_enabled
            or bool(getattr(cfg, "candidate_asr_enabled", False))
        )
    )
    if should_open_candidate_window:
        with conversation_lock:
            get_session().open_candidate_answer_window(qa_id)

    if kb_hits or kb_degraded:
        try:
            from services.kb.ws import build_kb_hits_payload as _kb_payload

            deps.broadcast(
                _kb_payload(
                    qa_id=qa_id,
                    hits=kb_hits,
                    latency_ms=kb_latency_ms,
                    degraded=kb_degraded,
                    excerpt_chars=int(
                        getattr(cfg, "kb_prompt_excerpt_chars", 300) or 300
                    ),
                )
            )
        except Exception as exc:
            deps.error_logger.warning("broadcast kb_hits failed: %s", exc)

    raw_full_answer = ""
    stream_sanitizer = create_answer_stream_sanitizer(prompt_mode)
    full_think = ""
    token_prompt_delta = 0
    token_completion_delta = 0

    def _record_usage(prompt_tokens: int, completion_tokens: int, _model_name: str) -> None:
        nonlocal token_prompt_delta, token_completion_delta
        token_prompt_delta += int(prompt_tokens or 0)
        token_completion_delta += int(completion_tokens or 0)

    exam_think_notified = False
    gen_start = time.monotonic()
    # User-facing "首字" latency means the first answer token, not a hidden
    # reasoning token.  This matters for written-exam mode where Think output
    # may arrive seconds before any usable code/answer text.
    first_token_mono: Optional[float] = None
    chunk_buffer: list[str] = []
    batch_size = 5
    # 首包立即广播：攒满 5 个 chunk 再发，会把首字额外推迟一段网络往返，
    # 体感上等同于"首 token 变慢"。面试场景首字速度优先于打包效率，
    # 首包之后仍按 batch_size 聚包（否则每 token 一个 WS 帧，前端渲染压力大）。
    first_chunk_sent = False
    try:
        # Precedence: one-shot meta override > written-exam screen think > model/global.
        if "override_think_mode" in meta and meta.get("override_think_mode") is not None:
            think_override = bool(meta.get("override_think_mode"))
        elif prompt_mode == PROMPT_MODE_WRITTEN_EXAM and (source or "").startswith("server_screen_"):
            think_override = written_exam_think
        else:
            think_override = None
        for chunk_type, chunk_text in chat_stream_single_model(
            model_cfg,
            messages_for_llm,
            system_prompt=system_prompt,
            abort_check=deps.abort_check,
            override_think_mode=think_override,
            usage_callback=_record_usage,
            override_max_tokens=_max_tokens_for_prompt(
                prompt_mode,
                cfg,
                high_churn_short_answer=high_churn_short_answer,
            ),
        ):
            if deps.abort_check():
                break
            if chunk_type == "think":
                full_think += chunk_text
                if prompt_mode == PROMPT_MODE_WRITTEN_EXAM:
                    if not exam_think_notified:
                        exam_think_notified = True
                        _broadcast(
                            {
                                "type": "answer_think_chunk",
                                "id": qa_id,
                                "chunk": "思考中...",
                            }
                        )
                else:
                    _broadcast(
                        {
                            "type": "answer_think_chunk",
                            "id": qa_id,
                            "chunk": chunk_text,
                        }
                    )
            else:
                if first_token_mono is None and chunk_text:
                    first_token_mono = time.monotonic()
                raw_full_answer += chunk_text
                clean_chunk = stream_sanitizer.push(chunk_text)
                if clean_chunk:
                    chunk_buffer.append(clean_chunk)
                    if not first_chunk_sent or len(chunk_buffer) >= batch_size:
                        _broadcast(
                            {"type": "answer_chunk", "id": qa_id, "chunk": "".join(chunk_buffer)}
                        )
                        chunk_buffer.clear()
                        first_chunk_sent = True
        # 取消瞬间残留的半截正文直接丢弃：否则用户会先看到半截答案，
        # 紧接着又收到 answer_cancelled。abort 时残余由下方取消分支统一处理。
        if chunk_buffer and not deps.abort_check():
            _broadcast({"type": "answer_chunk", "id": qa_id, "chunk": "".join(chunk_buffer)})
            chunk_buffer.clear()
    except Exception as exc:
        deps.error_logger.error(
            "LLM stream error id=%s: %s",
            qa_id,
            exc,
            exc_info=not isinstance(exc, LLMError),
        )
        if chunk_buffer:
            _broadcast({"type": "answer_chunk", "id": qa_id, "chunk": "".join(chunk_buffer)})
            chunk_buffer.clear()
        tail = stream_sanitizer.finish()
        if tail:
            _broadcast({"type": "answer_chunk", "id": qa_id, "chunk": tail})
        message = (
            exc.user_msg
            if isinstance(exc, LLMError)
            else "生成答案失败，请稍后重试。"
        )
        _broadcast({
            "type": "answer_error",
            "id": qa_id,
            "stage": "generation",
            "message": message,
        })
        # 回写模型失败：调度器据此在 TTL 内优先避让它，下一题自动切备用。
        # 只有「换了模型就可能好」的失败才算模型侧：超时 / 鉴权 / 限流 / 5xx /
        # 连接。上下文超长（换谁都一样）、参数错误、以及本函数自身抛出的异常
        # （广播、分片清洗等）都不标，否则会把健康模型逐个拉黑 60s。
        # 带上 model_cfg：标记会连同指纹存，配置改下标后不会误伤别的模型。
        if isinstance(exc, (LLMTimeout, LLMAuthError, LLMRateLimit, LLMServerError, LLMConnectionError)):
            try:
                from api.assist.scheduler import note_model_failure

                note_model_failure(model_idx, str(exc)[:160], model=model_cfg)
            except Exception:  # noqa: BLE001 - 回写失败不能影响答题主流程
                pass
        # The commit queue must advance past a failed generation, but the
        # failed answer itself must never be written as a successful QA pair.
        deps.mark_seq_skipped(seq)
        return

    gen_elapsed = (time.monotonic() - gen_start) * 1000
    first_token_ms = (
        (first_token_mono - gen_start) * 1000 if first_token_mono else gen_elapsed
    )

    if deps.abort_check():
        deps.logger.info("ANSWER_CANCEL id=%s after=%.0fms", qa_id, gen_elapsed)
        _broadcast({"type": "answer_cancelled", "id": qa_id})
        deps.mark_seq_skipped(seq)
        return

    tail = stream_sanitizer.finish()
    if tail:
        _broadcast({"type": "answer_chunk", "id": qa_id, "chunk": tail})

    full_answer = postprocess_answer_for_mode(raw_full_answer, prompt_mode)
    if not full_answer.strip():
        deps.error_logger.warning(
            "ANSWER_EMPTY id=%s model=%s source=%s think_len=%d raw_len=%d",
            qa_id,
            model_cfg.name,
            source,
            len(full_think),
            len(raw_full_answer),
        )
        _broadcast(
            {
                "type": "answer_error",
                "id": qa_id,
                "stage": "generation",
                "message": "模型未返回有效答案，请重试或更换模型。",
            }
        )
        deps.mark_seq_skipped(seq)
        return

    if is_ack_only_answer(full_answer):
        # 「在听呢，请继续」级回答：对面试零价值，落库或上屏都像系统在自言自语
        # （20:11 那场就是回了这句，用户体感是「莫名其妙生成」）。
        # 广播 answer_suppressed 让前端把已经流式打出来的那张卡整条撤掉；
        # mark_seq_skipped 保证 commit 队列继续往前走，不会卡住后面的题。
        deps.logger.info(
            "ANSWER_ACK_ONLY_SUPPRESSED id=%s source=%s len=%d answer=%r",
            qa_id,
            source,
            len(full_answer),
            full_answer[:40],
        )
        _broadcast({"type": "answer_suppressed", "id": qa_id})
        deps.mark_seq_skipped(seq)
        return

    def _commit():
        if not deps.is_session_current(sess_v):
            return
        session = get_session()
        if exam_preflight_id:
            stats = get_token_stats()
            deps.logger.info(
                "EXAM_PREFLIGHT_ANSWER_DONE id=%s model=%s first_token=%.0fms total=%.0fms answer_len=%d",
                qa_id,
                model_cfg.name,
                first_token_ms,
                gen_elapsed,
                len(full_answer),
            )
            _broadcast(
                {
                    "type": "answer_done",
                    "id": qa_id,
                    "question": display_question,
                    "answer": full_answer,
                    "think": full_think,
                    "model_name": model_cfg.name,
                    "first_token_ms": int(first_token_ms),
                    "total_ms": int(gen_elapsed),
                }
            )
            deps.broadcast(
                {
                    "type": "token_update",
                    "prompt": stats["prompt"],
                    "completion": stats["completion"],
                    "total": stats["total"],
                    "by_model": stats.get("by_model", {}),
                }
            )
            return
        pre_user_len = len(session.conversation_history)
        pre_qa_len = len(session.qa_pairs)
        try:
            with conversation_lock:
                if images:
                    suffix = f" [图片已省略 x{len(images)}]"
                    session.add_user_message(question_text + suffix)
                else:
                    session.add_user_message(question_text)
                session.add_assistant_message(full_answer)
                session.add_qa(
                    display_question,
                    full_answer,
                    qa_id=qa_id,
                    source=source,
                    model_name=model_cfg.name,
                )
            stats = get_token_stats()
            deps.logger.info(
                "ANSWER_DONE id=%s model=%s first_token=%.0fms total=%.0fms "
                "answer_len=%d think_len=%d tokens_prompt_delta=%d tokens_completion_delta=%d "
                "tokens_prompt=%d tokens_completion=%d",
                qa_id,
                model_cfg.name,
                first_token_ms,
                gen_elapsed,
                len(full_answer),
                len(full_think),
                token_prompt_delta,
                token_completion_delta,
                stats["prompt"],
                stats["completion"],
            )
            _broadcast(
                {
                    "type": "answer_done",
                    "id": qa_id,
                    "question": display_question,
                    "answer": full_answer,
                    "think": full_think,
                    "model_name": model_cfg.name,
                    "first_token_ms": int(first_token_ms),
                    "total_ms": int(gen_elapsed),
                }
            )
            deps.broadcast(
                {
                    "type": "token_update",
                    "prompt": stats["prompt"],
                    "completion": stats["completion"],
                    "total": stats["total"],
                    "by_model": stats.get("by_model", {}),
                }
            )
            candidate_answer_for_record = ""
            with conversation_lock:
                candidate_answer_for_record = session.get_candidate_answer_for_qa(
                    qa_id,
                    max_chars=2400,
                )
            if not deps.submit_knowledge_record(question_text, full_answer, qa_id, candidate_answer_for_record):
                deps.error_logger.warning(
                    "KNOWLEDGE_ENQUEUE_DROP id=%s question=%r",
                    qa_id,
                    question_text[:80],
                )
            if prompt_mode in (PROMPT_MODE_SERVER_SCREEN, PROMPT_MODE_WRITTEN_EXAM) and images:
                try:
                    from services.vision_verify import schedule_self_verify

                    schedule_self_verify(
                        qa_id=qa_id,
                        answer=full_answer,
                        image_data_url=images,
                        broadcast_callable=deps.broadcast,
                    )
                except Exception as exc: # noqa: BLE001
                    deps.error_logger.warning(
                        "VISION_VERIFY_SCHEDULE_FAIL id=%s err=%s",
                        qa_id,
                        exc,
                    )
        except Exception as exc:
            with conversation_lock:
                if len(session.qa_pairs) > pre_qa_len:
                    session.qa_pairs.pop()
                if len(session.conversation_history) > pre_user_len:
                    del session.conversation_history[pre_user_len:]
            deps.error_logger.error(
                "_commit failed for id=%s seq=%d: %s",
                qa_id, seq, exc, exc_info=True,
            )
            _broadcast({
                "type": "answer_error",
                "id": qa_id,
                "stage": "persistence",
                "message": "答案保存失败",
            })

    # 回写模型成功：清掉 note_model_failure 留下的冷却标记。
    # 放在 flush_commit 之前，是因为「模型这次答成了」与「答案能否落库」是两件事：
    # _commit 内部自己 catch 了所有异常（失败只广播 persistence 错误，不外抛），
    # 落库失败并不代表模型不可用，不该让成功信号被持久化问题连带吞掉。
    try:
        from api.assist.scheduler import note_model_success

        note_model_success(model_idx, model=model_cfg)
    except Exception:  # noqa: BLE001
        pass
    deps.flush_commit(seq, _commit)
