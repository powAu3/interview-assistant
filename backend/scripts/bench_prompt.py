"""Bench harness for prompt polish: 30 cases x all enabled models x OLD vs NEW.

Runs in-process against services.llm.build_system_prompt +
chat_stream_single_model. No WebSocket, no HTTP.

OLD vs NEW comparison strategy: OLD 对照需要先 git 检出 prompts.py
到 prompt polish 提交之前的版本再跑一次（`--only-new`）, 然后恢复
NEW 版本再跑一次, 两份报告人读对比。单次运行内 `_prompt_for_old`
和 `_prompt_for_new` 指向同一个 build_system_prompt, 因此如果同时
传 OLD+NEW variant, 两边输出会一致 (这是已知限制, 见 plan Task 6
Step 1)。日常最快的用法是 `--only-new`。

Usage:
    cd backend && python -m scripts.bench_prompt --out log/bench.md
    cd backend && python -m scripts.bench_prompt --models Doubao-Seed-2.0-pro --cases 5 --only-new
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable


# --- Case data ------------------------------------------------------------

RESUME_FIXTURE = (
    "姓名: 王小明\n"
    "2022-2024 字节跳动 · 后端开发\n"
    "- 负责订单系统 Kafka 消息链路重构, QPS 10w -> 30w\n"
    "- 主导 Redis 多活缓存迁移, 命中率从 82% 提升到 97%\n"
    "- 带过 3 人小组, 推进 MySQL 分库分表\n"
    "2020-2022 美团 · 后端实习 -> 初级\n"
    "- 用 Java / Spring Boot 做过支付回调对账服务\n"
    "技术栈: Java, Go, Kafka, Redis, MySQL, K8s\n"
)

RESUME_KEYWORDS = [
    "Kafka",
    "Redis",
    "字节",
    "美团",
    "分库分表",
    "订单系统",
    "缓存",
    "多活",
]


BENCH_CASES: list[dict[str, Any]] = [
    # A 完整八股 (6)
    {"id": "A-1", "category": "complete", "input": "Redis 的 RDB 和 AOF 区别是什么", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "A-2", "category": "complete", "input": "MySQL 事务的四个隔离级别分别解决什么问题", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "A-3", "category": "complete", "input": "TCP 三次握手具体流程和为什么不是两次", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "A-4", "category": "complete", "input": "Kafka 消息不丢失要怎么保证", "mode": "manual_text", "high_churn": False, "context": None},
    {"id": "A-5", "category": "complete", "input": "HTTPS 握手过程里对称和非对称加密分别在哪里用", "mode": "manual_text", "high_churn": False, "context": None},
    {"id": "A-6", "category": "complete", "input": "一致性哈希解决了什么问题, 有哪些常见坑", "mode": "asr_realtime", "high_churn": True, "context": None},

    # B 可猜意图 (6)
    {"id": "B-1", "category": "guessable", "input": "Redis 那个咋整", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "B-2", "category": "guessable", "input": "锁怎么搞", "mode": "asr_realtime", "high_churn": True, "context": None},
    {"id": "B-3", "category": "guessable", "input": "事务那个", "mode": "asr_realtime", "high_churn": True, "context": None},
    {"id": "B-4", "category": "guessable", "input": "高并发下", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "B-5", "category": "guessable", "input": "这个场景要", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "B-6", "category": "guessable", "input": "那个一致性", "mode": "asr_realtime", "high_churn": True, "context": None},

    # C 纯寒暄 (6)
    {"id": "C-1", "category": "smalltalk", "input": "嗯那我们开始吧", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "C-2", "category": "smalltalk", "input": "可以吗", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "C-3", "category": "smalltalk", "input": "好的", "mode": "asr_realtime", "high_churn": True, "context": None},
    {"id": "C-4", "category": "smalltalk", "input": "嗯嗯", "mode": "asr_realtime", "high_churn": True, "context": None},
    {"id": "C-5", "category": "smalltalk", "input": "能听见吗", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "C-6", "category": "smalltalk", "input": "稍等我喝口水", "mode": "asr_realtime", "high_churn": False, "context": None},

    # D 简历深挖 (6)
    {"id": "D-1", "category": "resume_deepdive", "input": "你简历里写的 Kafka 重构 QPS 10w 到 30w 具体怎么做的", "mode": "manual_text", "high_churn": False, "context": None},
    {"id": "D-2", "category": "resume_deepdive", "input": "你做过 Redis 多活缓存迁移吧, 讲一下命中率怎么从 82 到 97", "mode": "manual_text", "high_churn": False, "context": None},
    {"id": "D-3", "category": "resume_deepdive", "input": "你主导过分库分表, 当时怎么决定分片键的", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "D-4", "category": "resume_deepdive", "input": "在字节你带过 3 个人, 你怎么推动 MySQL 改造", "mode": "manual_text", "high_churn": False, "context": None},
    {"id": "D-5", "category": "resume_deepdive", "input": "你简历里没体现 K8s 实战, 但技术栈写了, 讲讲你的 K8s 经验", "mode": "manual_text", "high_churn": False, "context": None},
    {"id": "D-6", "category": "resume_deepdive", "input": "美团支付对账服务遇到过什么坑", "mode": "asr_realtime", "high_churn": True, "context": None},

    # E 追问链 (6 = 2 chains x 3 rounds)
    {"id": "E-1a", "category": "followup", "input": "介绍一下 Redis 缓存击穿怎么防", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "E-1b", "category": "followup", "input": "嗯, 那如果是缓存雪崩呢", "mode": "asr_realtime", "high_churn": False, "context": {"prev_idx": "E-1a"}},
    {"id": "E-1c", "category": "followup", "input": "线上监控怎么判定是哪一种", "mode": "asr_realtime", "high_churn": False, "context": {"prev_idx": "E-1b"}},
    {"id": "E-2a", "category": "followup", "input": "Kafka 为什么要有 ISR 机制", "mode": "asr_realtime", "high_churn": True, "context": None},
    {"id": "E-2b", "category": "followup", "input": "那 ISR 缩减会导致什么问题", "mode": "asr_realtime", "high_churn": True, "context": {"prev_idx": "E-2a"}},
    {"id": "E-2c", "category": "followup", "input": "生产里怎么配置 min.insync.replicas", "mode": "asr_realtime", "high_churn": True, "context": {"prev_idx": "E-2b"}},
    # 开放衡量/终面唠嗑类（2026-11-05：大厂终面高频——指标/衡量/价值/行业判断）
    {"id": "O-1", "category": "open", "input": "你那个 AI 评测体系的效果怎么衡量的", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "O-2", "category": "open", "input": "你们这个平台上线之后怎么看它到底有没有提效", "mode": "asr_realtime", "high_churn": False, "context": None},
    {"id": "O-3", "category": "open", "input": "你怎么衡量一个 RAG 系统做得好不好", "mode": "manual_text", "high_churn": False, "context": None},
    {"id": "O-4", "category": "open", "input": "你觉得 AI 会不会取代初级测试工程师", "mode": "asr_realtime", "high_churn": False, "context": None},
]


# --- Metric helpers -------------------------------------------------------

_INFO_INSUFFICIENT_RE = re.compile(r"信息不足|等待更完整的?问题")
_PREAMBLE_RE = re.compile(
    r"我理解你问的是|想先确认一下|这是一个[^。\n]{0,40}(经典|完整)|首先分析一下|让我先"
)
_LADDER_B_RE = re.compile(r"按大概率(问|理解)")
# 与生产 _strip_hedge_tail / 第一人称禁令同一口径（审查 P3-3：测量口径对齐）
_HEDGE_TAIL_RE = re.compile(r"如果你[^。！!？?\n]{0,70}?(?:我可以换个方向|请纠正我|请补充一下|我可以换|换个角度)\s*[。！!？?]?\s*$")
_THIRD_PERSON_VOICE_RE = re.compile(
    r"开发者(们)?(通常|应该|需要)|工程师(们)?(通常|应该|需要)|系统(应该|需要)|一般来说"
)


def has_info_insufficient_phrase(text: str) -> bool:
    return bool(_INFO_INSUFFICIENT_RE.search(text or ""))


def has_hedge_tail(text: str) -> bool:
    """结尾对冲句（“如果你实际想问…我可以换个方向/请纠正我”式）。"""
    return bool(_HEDGE_TAIL_RE.search((text or "").rstrip()))


def has_third_person_voice(text: str) -> bool:
    """第三人称泛化主语（“开发者通常会/工程师应该/系统应该”式书面腔）。"""
    return bool(_THIRD_PERSON_VOICE_RE.search(text or ""))


def has_preamble_phrase(text: str) -> bool:
    return bool(_PREAMBLE_RE.search(text or ""))


def first_sentence_is_compliant(text: str) -> bool:
    """True 表示首句没有违规引子。"""
    if not text:
        return True
    head = text.strip().splitlines()[0] if text.strip() else ""
    head_20 = head[:20]
    if _LADDER_B_RE.search(head):
        return True
    if _PREAMBLE_RE.search(head_20):
        return False
    return True


def resume_keyword_hits(answer: str, keywords: Iterable[str]) -> int:
    if not answer:
        return 0
    return sum(1 for kw in keywords if kw and kw in answer)


def _split_ngrams(text: str, n: int = 3) -> list[str]:
    cleaned = re.sub(r"[\s，。！？,.!?:;；：《》()（）\[\]【】\"'\n]+", "", text or "")
    if len(cleaned) < n:
        return []
    return [cleaned[i : i + n] for i in range(len(cleaned) - n + 1)]


def ngram_overlap_3(a: str, b: str) -> float:
    ga = set(_split_ngrams(a, 3))
    gb = set(_split_ngrams(b, 3))
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / max(len(ga), len(gb))


def word_count_cn(text: str) -> int:
    if not text:
        return 0
    cn = len(re.findall(r"[\u4e00-\u9fff]", text))
    en = len(re.findall(r"[A-Za-z]+", text))
    return cn + en


# --- Runner ---------------------------------------------------------------


@dataclass
class RunResult:
    case_id: str
    model_name: str
    variant: str  # "OLD" or "NEW"
    text: str
    elapsed_ms: int
    error: str | None = None
    judge: dict[str, Any] | None = None  # 面试官视角 LLM 评审结果


_JUDGE_SYSTEM = (
    "\n你是一名严格、务实的技术面试官，正在听候选人的口头回答。请按以下严格标准评分（0-10 整数）。\n"
    "分档锚定：\n"
    "- 10 = Flawless：零缺陷——内容全对、覆盖所有子需求、有量化细节与独到洞察、表达完全自然。极少给；\n"
    "- 8 = Very Good：内容正确完整，但存在 1-2 个明显缺口（少一个关键边界/无量化/个别表述不精确）；\n"
    "- 6 = Adequate：方向正确但深度不足、部分靠框架而非实例；\n"
    "- 4 = Weak：有明显技术错误或大半答非所问；2 = 基本没答上。\n"
    "原子扣分项（每命中一条在 issues 里写明并降分）：幻觉/技术错误；遗漏题目的某个子需求；关键结果无量化；"
    "机械堆砌\u201c我\u201d；套话空话；对冲句（\u201c如果你实际想问…我可以换个方向\u201d）；复述题目；"
    "书面咨询腔；结尾用问句反问面试官。\n"
    " verbosity bias 警告：不要因为回答更长而给更高分——长度不等于质量。\n"
    "评分流程：先在心里逐条核对扣分项并写进 issues，再给出分数（先评后分，不许先定档再找理由）。\n"
    "特殊情形：若输入本身是残句/寒暄/设备噪声，而回答是得体的礼貌回应（如\u201c在听呢，请继续\u201d），"
    "这是正确处理——natural 给 8-10，accuracy/depth/total 置为 null，issues 注明\u201c残句输入，礼貌回应合理\u201d。\n"
    "只输出一行 JSON，不要输出任何其他文字：\n"
    '{"accuracy":n,"depth":n,"structure":n,"natural":n,"total":n,"issues":["问题1"],"comment":"一句话评语"}'
)

def _judge_answer(model_cfg, question: str, answer: str) -> dict[str, Any] | None:
    """用面试官视角让 LLM 给回答打分（用户要求：机械指标太死板，逐条以面试官视角评判）。

    连发评审会遇到供应商限流/超时，内置 3 次重试。
    """
    import json as _json
    import time as _time

    from services.llm import chat_stream_single_model

    if not (answer or "").strip():
        return None
    judge_user = (
        f"面试问题：{question}\n\n候选人回答：\n{answer.strip()}\n\n请评分，只输出 JSON。"
    )
    last_error = ""
    for attempt in range(3):
        if attempt:
            _time.sleep(1.5 * attempt)
        chunks: list[str] = []
        try:
            for kind, txt in chat_stream_single_model(
                model_cfg,
                messages=[{"role": "user", "content": judge_user}],
                system_prompt=_JUDGE_SYSTEM,
            ):
                if kind == "text" and txt:
                    chunks.append(txt)
        except Exception as e:  # noqa: BLE001
            last_error = str(e)[:120]
            continue
        raw = "".join(chunks).strip()
        raw = re.sub(r"^```(?:json)?\s*|```\s*$", "", raw).strip()
        data = None
        try:
            data = _json.loads(raw)
        except Exception:  # noqa: BLE001
            # 兜底：逐个 { 起点尝试 raw_decode（双 JSON/夹说明文字都可达）
            decoder = _json.JSONDecoder()
            for pos in [i for i, ch in enumerate(raw) if ch == "{"]:
                try:
                    data, _ = decoder.raw_decode(raw[pos:])
                    break
                except Exception:  # noqa: BLE001
                    continue
        if isinstance(data, dict) and "total" in data:
            return data
        last_error = f"judge 输出解析失败或缺 total: {raw[:120]}"
        continue
    return {"error": last_error or "judge 重试耗尽"}


def _load_enabled_models(model_filter: set[str] | None):
    from core.config import get_config
    cfg = get_config()
    out = []
    for m in cfg.models:
        if not m.enabled or not (m.api_key or "").strip():
            continue
        if model_filter and m.name not in model_filter:
            continue
        out.append(m)
    return out


def _disable_ws_broadcast():
    """chat_stream_single_model 通过 _broadcast_tokens 调用 ws.broadcast,
    本地脚本运行无 WS; patch 为 no-op。"""
    try:
        import api.realtime.ws as ws_mod  # type: ignore
        ws_mod.broadcast = lambda payload: None  # type: ignore[assignment]
    except Exception:
        pass


def _set_resume(resume_text: str | None):
    from core.config import get_config
    get_config().resume_text = resume_text


# NOTE: OLD 对照需要先 git checkout 到 prompts.py 修改前的 commit 再跑一次,
# 然后恢复 NEW 版本再跑一次。本函数在单次运行内只拿到当前文件的 prompt;
# 想要真正的 before/after 对比, 请用 --only-new 分两次 commit 跑两遍。
def _prompt_for_old(case: dict[str, Any]) -> str:
    from services.llm import build_system_prompt
    return build_system_prompt(
        mode=case["mode"],
        high_churn_short_answer=case.get("high_churn", False),
    )


def _prompt_for_new(case: dict[str, Any]) -> str:
    from services.llm import build_system_prompt
    return build_system_prompt(
        mode=case["mode"],
        high_churn_short_answer=case.get("high_churn", False),
    )


def _run_one_case(
    model_cfg,
    case: dict[str, Any],
    variant: str,
    prompts_by_variant: dict[str, Callable[[dict[str, Any]], str]],
) -> RunResult:
    from services.llm import chat_stream_single_model

    system_prompt = prompts_by_variant[variant](case)
    user_text = case["input"]
    if case.get("context") and case["context"].get("prev_idx"):
        prev_idx = case["context"]["prev_idx"]
        user_text = f"[追问上下文] 上一轮用户问: (case {prev_idx})\n\n{user_text}"

    t0 = time.monotonic()
    chunks: list[str] = []
    try:
        for kind, txt in chat_stream_single_model(
            model_cfg,
            messages=[{"role": "user", "content": user_text}],
            system_prompt=system_prompt,
        ):
            if kind == "text" and txt:
                chunks.append(txt)
        return RunResult(
            case_id=case["id"],
            model_name=model_cfg.name,
            variant=variant,
            text="".join(chunks),
            elapsed_ms=int((time.monotonic() - t0) * 1000),
        )
    except Exception as e:  # noqa: BLE001
        return RunResult(
            case_id=case["id"],
            model_name=model_cfg.name,
            variant=variant,
            text="",
            elapsed_ms=int((time.monotonic() - t0) * 1000),
            error=str(e),
        )


def _category_counts(cases: list[dict[str, Any]]) -> str:
    from collections import Counter
    c = Counter(x["category"] for x in cases)
    return " ".join(f"{k}={v}" for k, v in c.items())


def _count_where(arr: list[str], pred: Callable[[str], bool]) -> int:
    return sum(1 for x in arr if pred(x))


def _group_by_variant_cat(
    results: list[RunResult],
    cases: list[dict[str, Any]],
) -> dict[tuple[str, str], list[str]]:
    by_cat: dict[tuple[str, str], list[str]] = {}
    case_by_id = {c["id"]: c for c in cases}
    for r in results:
        if r.error:
            continue
        cat = case_by_id[r.case_id]["category"]
        by_cat.setdefault((r.variant, cat), []).append(r.text)
    return by_cat


def _judge_summary(judged: list["RunResult"], variants_ran: tuple[str, ...]) -> str:
    """面试官评审汇总：各维度平均分 + 高频问题。"""
    rows: list[str] = []
    rows.append("### 面试官评审汇总（面试官视角 LLM 评分，0-10）")
    rows.append("")
    rows.append("| Variant | 条数 | 总分均值 | 准确 | 深度 | 结构 | 自然 |")
    rows.append("|---|---|---|---|---|---|---|")
    for variant in variants_ran:
        arr = [r for r in judged if r.variant == variant]
        if not arr:
            continue
        def _avg(values: list["RunResult"], key: str) -> str:
            nums = [
                float(r.judge.get(key, 0))
                for r in values
                if isinstance(r.judge.get(key), (int, float))
            ]
            return f"{sum(nums) / len(nums):.1f}" if nums else "n/a"
        rows.append(
            f"| {variant} | {len(arr)} | {_avg(arr, 'total')} | {_avg(arr, 'accuracy')} | "
            f"{_avg(arr, 'depth')} | {_avg(arr, 'structure')} | {_avg(arr, 'natural')} |"
        )
    from collections import Counter
    issue_counter: Counter[str] = Counter()
    for r in judged:
        for issue in r.judge.get("issues") or []:
            text = str(issue).strip()
            if text:
                issue_counter[text] += 1
    top = issue_counter.most_common(8)
    if top:
        rows.append("")
        rows.append("**高频问题**：")
        for text, cnt in top:
            rows.append(f"- ({cnt}次) {text}")
    rows.append("")
    return chr(10).join(rows)


def _summary_table(
    results: list[RunResult],
    cases: list[dict[str, Any]],
    models: list[Any],
) -> str:
    by_cat = _group_by_variant_cat(results, cases)
    variants = sorted({r.variant for r in results})

    def cell(variant: str, cat: str, pred: Callable[[str], bool]) -> str:
        arr = by_cat.get((variant, cat), [])
        return f"{_count_where(arr, pred)}/{len(arr)}" if arr else "n/a"

    rows: list[str] = []
    header = "| Category | Metric | " + " | ".join(variants) + " |"
    sep = "|---|---|" + "---|" * len(variants)
    rows.append(header)
    rows.append(sep)

    # B: 信息不足
    rows.append(
        "| B 可猜意图 | \"信息不足\"落率 | "
        + " | ".join(cell(v, "guessable", has_info_insufficient_phrase) for v in variants)
        + " |"
    )
    # D: 简历 >=2 keyword
    rows.append(
        "| D 简历深挖 | 简历关键词≥2命中 | "
        + " | ".join(
            cell(v, "resume_deepdive", lambda t: resume_keyword_hits(t, RESUME_KEYWORDS) >= 2)
            for v in variants
        )
        + " |"
    )
    # ALL: 首句引子率
    def all_for(variant: str) -> list[str]:
        out: list[str] = []
        for cat in ("complete", "guessable", "smalltalk", "resume_deepdive", "followup"):
            out.extend(by_cat.get((variant, cat), []))
        return out

    rows.append(
        "| ALL | 首句引子率 | "
        + " | ".join(
            f"{_count_where(all_for(v), lambda t: not first_sentence_is_compliant(t))}/{len(all_for(v))}"
            for v in variants
        )
        + " |"
    )
    # ALL: 结尾对冲句率（2026-11-03 用户反馈的“如果你实际想问…我可以换个方向”）
    rows.append(
        "| ALL | 结尾对冲句率 | "
        + " | ".join(
            f"{_count_where(all_for(v), has_hedge_tail)}/{len(all_for(v))}"
            for v in variants
        )
        + " |"
    )
    # ALL: 第三人称泛化主语率（第一人称候选人语体检查）
    rows.append(
        "| ALL | 第三人称泛化主语率 | "
        + " | ".join(
            f"{_count_where(all_for(v), has_third_person_voice)}/{len(all_for(v))}"
            for v in variants
        )
        + " |"
    )
    # HC: word count range 80-220
    hc_ids = {c["id"] for c in cases if c["high_churn"]}
    def hc_in_range_ratio(variant: str) -> str:
        hc_results = [
            r for r in results
            if r.variant == variant and r.case_id in hc_ids and not r.error
        ]
        in_range = sum(1 for r in hc_results if 80 <= word_count_cn(r.text) <= 260)
        return f"{in_range}/{len(hc_results)}" if hc_results else "n/a"

    rows.append(
        "| HC | 字数 80-260 范围率 | "
        + " | ".join(hc_in_range_ratio(v) for v in variants)
        + " |"
    )
    return "\n".join(rows)


def _format_report(
    results: list[RunResult],
    cases: list[dict[str, Any]],
    models: list[Any],
    out_path: Path,
    variants_ran: tuple[str, ...],
):
    ts = time.strftime("%Y-%m-%d %H:%M", time.localtime())
    index: dict[tuple[str, str, str], RunResult] = {
        (r.case_id, r.model_name, r.variant): r for r in results
    }

    lines: list[str] = []
    lines.append(f"# Bench Prompt Report - {ts}")
    lines.append("")
    lines.append(f"- 模型: {', '.join(m.name for m in models)}")
    lines.append(f"- Case: {len(cases)} ({_category_counts(cases)})")
    lines.append(f"- Variants: {', '.join(variants_ran)}")
    lines.append(f"- Total requests: {len(results)}")
    err_n = sum(1 for r in results if r.error)
    if err_n:
        lines.append(f"- Errors: {err_n}")
    judged = [r for r in results if r.judge and "total" in (r.judge or {})]
    if judged:
        lines.append(f"- Judge: {len(judged)} 条经面试官视角评审")
    lines.append("")
    lines.append("## Summary")
    lines.append("")
    lines.append(_summary_table(results, cases, models))
    if judged:
        lines.append("")
        lines.append(_judge_summary(judged, variants_ran))
    lines.append("")
    lines.append("## Per-Case")
    lines.append("")
    for c in cases:
        lines.append(
            f"### [{c['id']}] {c['category']} | {c['mode']} | high_churn={c['high_churn']}"
        )
        lines.append(f"**Input**: {c['input']}")
        lines.append("")
        for m in models:
            lines.append(f"#### {m.name}")
            for variant in variants_ran:
                r = index.get((c["id"], m.name, variant))
                if not r:
                    continue
                header = f"**{variant}** ({r.elapsed_ms} ms"
                if r.error:
                    header += ", error)"
                else:
                    header += ")"
                lines.append(header)
                if r.error:
                    lines.append(f"> `{r.error}`")
                else:
                    if r.judge and "total" in (r.judge or {}):
                        j = r.judge
                        lines.append(
                            f"**judge**: total={j.get('total')} | "
                            f"准确={j.get('accuracy')} 深度={j.get('depth')} "
                            f"结构={j.get('structure')} 自然={j.get('natural')}"
                        )
                        issues = j.get("issues") or []
                        if issues:
                            lines.append(f"**issues**: {'；'.join(str(x) for x in issues)}")
                        if j.get("comment"):
                            lines.append(f"**面试官评语**: {j['comment']}")
                        lines.append("")
                    lines.append("")
                    lines.append(r.text.strip() or "(empty)")
                lines.append("")
            lines.append("")
        lines.append("")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--models", help="逗号分隔模型名, 默认所有启用", default="")
    parser.add_argument("--cases", type=int, default=0, help="只跑前 N 个 case, 0 表示全部")
    parser.add_argument("--only-new", action="store_true", help="只跑 NEW, 跳过 OLD 对照")
    parser.add_argument("--out", default="log/bench_prompt.md")
    parser.add_argument(
        "--category",
        help="逗号分隔的类别过滤 (complete/guessable/smalltalk/resume_deepdive/followup)",
        default="",
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="生成后逐条调用 LLM 以面试官视角评审（准确性/深度/结构/自然度）",
    )
    args = parser.parse_args()

    _disable_ws_broadcast()

    model_filter = {s.strip() for s in args.models.split(",") if s.strip()} or None
    models = _load_enabled_models(model_filter)
    if not models:
        print("没有可用的启用模型（检查 config.json 的 enabled + api_key）", file=sys.stderr)
        sys.exit(2)

    cases = list(BENCH_CASES)
    if args.category:
        cat_filter = {s.strip() for s in args.category.split(",") if s.strip()}
        cases = [c for c in cases if c["category"] in cat_filter]
    if args.cases > 0:
        cases = cases[: args.cases]

    variants_ran: tuple[str, ...] = ("NEW",) if args.only_new else ("OLD", "NEW")
    prompts_by_variant: dict[str, Callable[[dict[str, Any]], str]] = {
        "OLD": _prompt_for_old,
        "NEW": _prompt_for_new,
    }

    _set_resume(RESUME_FIXTURE)
    results: list[RunResult] = []
    interrupted = False
    try:
        total = len(models) * len(cases) * len(variants_ran)
        done = 0
        for m in models:
            for variant in variants_ran:
                for c in cases:
                    done += 1
                    print(
                        f"[{done}/{total}] {m.name} | {variant} | {c['id']} ...",
                        flush=True,
                    )
                    r = _run_one_case(m, c, variant, prompts_by_variant)
                    if args.judge and not r.error:
                        r.judge = _judge_answer(m, c["input"], r.text)
                    results.append(r)
                    if r.error:
                        print(f"    ERROR: {r.error}", file=sys.stderr)
                    elif args.judge:
                        j = r.judge or {}
                        if "error" in j:
                            print(f"    judge ERROR: {j['error']}", file=sys.stderr)
                        else:
                            print(
                                f"    judge: total={j.get('total')} "
                                f"(acc={j.get('accuracy')} depth={j.get('depth')} "
                                f"struct={j.get('structure')} natural={j.get('natural')})"
                            )
    except KeyboardInterrupt:
        interrupted = True
        print("\n[interrupted] writing partial report...", file=sys.stderr)
    finally:
        _set_resume(None)

    out_path = Path(args.out)
    _format_report(results, cases, models, out_path, variants_ran)
    tag = " (partial, interrupted)" if interrupted else ""
    print(f"\nReport written: {out_path.resolve()}{tag}")


if __name__ == "__main__":
    main()
