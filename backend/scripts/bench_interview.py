"""端到端 bench：漏题审计 + 首 token + 回答质量。

三块指标：

1. 漏题审计（离线，秒级）：把真实面试日志里的面试官语音发布流
   （`ASR publish='...'`）按时间轴重放进 `UtteranceAssembler`，
   得到「新逻辑会成题 / 会丢弃」的清单，再用一份**独立**的提问判据
   （不复用被测评的 question_closure）找出「看起来是真问题却被丢掉」的条目。
   同时把日志里线上真实成题的 `ASR_QUESTION` 当作真值正样本，
   检查新逻辑是否把已知真问题丢掉（回归）。

2. 首 token（可选，--llm N）：真实流式调用，量首字延迟 / 总时长。

3. 回答质量（可选，--llm N）：字数、小标题数、AI 腔命中、首句合规。

用法：
    cd backend && python -m scripts.bench_interview                 # 只跑漏题审计
    cd backend && python -m scripts.bench_interview --llm 6 --model ds
    cd backend && python -m scripts.bench_interview --log ../log/interview.log --out ../log/bench.md
"""

from __future__ import annotations

import argparse
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LOG_DIR = Path(__file__).resolve().parents[2] / "log"

_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d{3})?)")
_PUBLISH_RE = re.compile(r"ASR publish='(.*)'\s*$")
_QUESTION_RE = re.compile(
    r"ASR_QUESTION turn=[0-9]+ utterances=[0-9]+ churn=[A-Za-z]+"
    r"(?: statement=[A-Za-z]+)?"
    r" text='(.*)'\s*$"
)
_ANSWER_DONE_RE = re.compile(
    r"ANSWER_DONE .*first_token=(\d+)ms total=(\d+)ms answer_len=(\d+)"
)

# 独立的「这看起来像真问题」判据。刻意不复用 question_closure / _QUESTION_CUE，
# 否则等于用被测评的逻辑给自己打分（漏题会被判成"本来就不该成题"）。
_ASK_HINT = re.compile(
    r"(?:什么|怎么|怎样|如何|为什么|为啥|为何|哪些|哪个|哪块|哪部分|多少|多久|几种|"
    r"区别|差别|原理|作用|流程|机制|优缺点|取舍|"
    r"介绍|说一下|说下|说说|讲讲|讲一下|聊聊|谈一谈|谈谈|"
    r"问一下|问下|我问你|想了解|想听听|想知道|好奇|"
    r"看一下|看下|看看|举例|举个例子|具体说|展开|对比|解释|分析|"
    r"你们|你那边|你这边|你之前|你上次|你平时|"
    r"能不能|可不可以|是否|有没有|对不对|是不是|行不行|"
    r"吗|呢)"
)


@dataclass
class Segment:
    ts: float
    text: str


@dataclass
class Emitted:
    kind: str
    reason: str
    text: str


@dataclass
class AuditReport:
    segments: int = 0
    emits: list[Emitted] = field(default_factory=list)
    truth: list[str] = field(default_factory=list)
    must_recall: list[str] = field(default_factory=list)
    noise_truth: list[str] = field(default_factory=list)
    truth_recalled: list[str] = field(default_factory=list)
    truth_missed: list[str] = field(default_factory=list)
    false_drops: list[str] = field(default_factory=list)
    answer_first_token: list[int] = field(default_factory=list)
    answer_total: list[int] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 日志解析
# ---------------------------------------------------------------------------


# 解析顺序：带毫秒优先，再退回秒级（strptime 遇到多余的 .510 会直接 ValueError）
_TS_FORMATS = ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S")


def _parse_ts(raw: str) -> float:
    """兼容秒级 / 毫秒级日志时间戳。"""
    last_err: Exception | None = None
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(raw, fmt).timestamp()
        except ValueError as exc:
            last_err = exc
    raise ValueError(f"无法解析时间戳: {raw!r}") from last_err


def load_log(path: Path) -> tuple[list[Segment], list[str], list[tuple[int, int, int]]]:
    segments: list[Segment] = []
    truth: list[str] = []
    perf: list[tuple[int, int, int]] = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = _TS_RE.match(line)
        ts = _parse_ts(m.group(1)) if m else None
        if ts is not None:
            pm = _PUBLISH_RE.search(line)
            if pm and "CANDIDATE_ASR" not in line:
                text = pm.group(1).strip()
                if text:
                    segments.append(Segment(ts=ts, text=text))
        qm = _QUESTION_RE.search(line)
        if qm:
            truth.append(qm.group(1).strip())
        dm = _ANSWER_DONE_RE.search(line)
        if dm:
            perf.append((int(dm.group(1)), int(dm.group(2)), int(dm.group(3))))
    return segments, truth, perf


# ---------------------------------------------------------------------------
# 漏题审计
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    from services.stt.text_utils import normalize_transcription_for_analysis

    return normalize_transcription_for_analysis(text)


def looks_like_real_question(text: str) -> bool:
    """独立判据：这句话在真实面试里大概率是一个提问。"""
    from services.stt.text_utils import (
        is_backchannel_text,
        is_interview_boilerplate_text,
        transcription_significant_len,
    )

    raw = (text or "").strip()
    if not raw:
        return False
    if "？" in raw or "?" in raw:
        return True
    normalized = _norm(raw)
    if not normalized:
        return False
    if is_interview_boilerplate_text(normalized) or is_backchannel_text(normalized):
        return False
    if transcription_significant_len(normalized) < 6:
        return False
    return bool(_ASK_HINT.search(normalized))


def replay_segments(segments: list[Segment], cfg) -> list[Emitted]:
    from api.assist.utterance import UtteranceAssembler

    class _Logger:
        def info(self, *a, **k):
            return None

        debug = warning = error = info

    asm = UtteranceAssembler(logger=_Logger())
    emits: list[Emitted] = []
    prev_end: Optional[float] = None
    t0 = segments[0].ts if segments else 0.0
    for seg in segments:
        now = seg.ts - t0
        start = prev_end if prev_end is not None else max(0.0, now - 1.0)
        # 模拟定时器：新语音到来前，先让静音结算跑一次（线上是 200ms tick）
        emits.extend(
            Emitted(kind=e.kind, reason=e.reason, text=e.text)
            for e in asm.tick(cfg, now_mono=now - 1e-3)
        )
        for e in asm.push(
            cfg,
            text=seg.text,
            source="conversation_mic",
            seg_start_mono=start,
            seg_end_mono=now,
            now_mono=now,
        ):
            emits.append(Emitted(kind=e.kind, reason=e.reason, text=e.text))
        prev_end = now
    tail = prev_end + 10.0 if prev_end is not None else 10.0
    emits.extend(
        Emitted(kind=e.kind, reason=e.reason, text=e.text) for e in asm.flush(cfg, tail)
    )
    return emits


def audit(path: Path, cfg) -> AuditReport:
    segments, truth, perf = load_log(path)
    report = AuditReport(segments=len(segments), truth=truth)
    report.emits = replay_segments(segments, cfg)
    report.answer_first_token = [p[0] for p in perf]
    report.answer_total = [p[1] for p in perf]

    emitted_texts = [_norm(e.text) for e in report.emits if e.kind in ("question", "statement")]
    joined = "\n".join(emitted_texts)
    # 「连续追问包装」是旧链路拼出来的提示词模板，不是面试官原话，不参与召回统计；
    # 明显不像提问的真值（ASR 噪音成题）也不该算漏题。
    must_recall = [
        q
        for q in truth
        if "以下内容来自同一轮" not in q and looks_like_real_question(q)
    ]
    report.must_recall = must_recall
    report.noise_truth = [q for q in truth if q not in must_recall]
    for q in must_recall:
        nq = _norm(q)
        if not nq:
            continue
        # 双向子串：assembler 会把相邻段粘成一句，也会把长句拆开，
        # 逐字相等会把这些都算成漏题。
        if nq in joined or any(nq in t or t in nq for t in emitted_texts if len(t) >= 6):
            report.truth_recalled.append(q)
        else:
            report.truth_missed.append(q)

    for e in report.emits:
        if e.kind != "ignored":
            continue
        if looks_like_real_question(e.text):
            report.false_drops.append(e.text)
    return report


# ---------------------------------------------------------------------------
# LLM：首 token + 质量
# ---------------------------------------------------------------------------


_AI_CLICHE = (
    "这是个很好的问题",
    "很好的问题",
    "总结一下",
    "整体来看",
    "要看具体场景",
    "需要结合业务",
    "没有银弹",
    "可以分几个层面",
    "综上所述",
    "先说结论",
    "一句话结论",
)


@dataclass
class GenSample:
    question: str
    answer: str
    ttft_ms: int = -1
    total_ms: int = -1
    cache_hit: int = 0
    cache_miss: int = 0
    error: str = ""


def _strip_md(text: str) -> str:
    t = re.sub(r"^#{1,6}\s*", "", text, flags=re.M)
    t = re.sub(r"[*_`>]", "", t)
    return re.sub(r"\s+", "", t)


def run_llm(
    questions: Iterable[str], model, limit: int, interval: float = 0.0
) -> list[GenSample]:
    """直连 OpenAI SDK 流式，额外读 prompt_cache_hit_tokens 量化缓存命中。

    首 token 成本 = prefill 未命中部分 + 服务端排队；缓存命中率能把「prompt 太大」
    和「排队」区分开，所以这里不复用 chat_stream_single_model。
    interval>0 时每题之间空一会儿，避免连续请求触发限流污染 TTFT。
    """
    from core.config import get_config
    from services.llm import build_system_prompt
    from services.llm.streaming import get_client_for_model

    cfg = get_config()
    client = get_client_for_model(model)
    system_prompt = build_system_prompt(manual_input=False, mode="asr_realtime")
    max_tokens = int(getattr(cfg, "assist_realtime_max_tokens", 3200) or 3200)
    out: list[GenSample] = []
    for idx, question in enumerate(list(questions)[:limit]):
        if idx and interval > 0:
            time.sleep(interval)
        sample = GenSample(question=question, answer="")
        chunks: list[str] = []
        t0 = time.monotonic()
        try:
            response = client.chat.completions.create(
                model=model.model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question},
                ],
                temperature=0.3,
                max_tokens=max_tokens,
                stream=True,
                stream_options={"include_usage": True},
            )
            for chunk in response:
                if chunk.choices and chunk.choices[0].delta.content:
                    if sample.ttft_ms < 0:
                        sample.ttft_ms = int((time.monotonic() - t0) * 1000)
                    chunks.append(chunk.choices[0].delta.content)
                usage = getattr(chunk, "usage", None)
                if usage:
                    sample.cache_hit = int(
                        getattr(usage, "prompt_cache_hit_tokens", 0) or 0
                    )
                    sample.cache_miss = int(
                        getattr(usage, "prompt_cache_miss_tokens", 0) or 0
                    )
        except Exception as exc:  # noqa: BLE001
            sample.error = str(exc)[:160]
        sample.total_ms = int((time.monotonic() - t0) * 1000)
        sample.answer = "".join(chunks).strip()
        out.append(sample)
    return out


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


def _pct(values: list[int], p: float) -> int:
    if not values:
        return -1
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return ordered[idx]


def render(report: AuditReport, samples: list[GenSample], log_path: Path) -> str:
    lines: list[str] = []
    lines.append(f"# 面试助手 bench — {log_path.name}")
    lines.append("")
    lines.append("## 1. 漏题审计（离线回放面试官语音流）")
    lines.append("")
    total = len(report.emits)
    by_kind: dict[str, int] = {}
    for e in report.emits:
        by_kind[e.kind] = by_kind.get(e.kind, 0) + 1
    lines.append(f"- 面试官语音发布片段：**{report.segments}**")
    lines.append(f"- 回放后结算事件：{total}（{by_kind}）")
    truth_n = len(report.must_recall)
    recall = len(report.truth_recalled) / truth_n * 100 if truth_n else 0.0
    lines.append(
        f"- 必召回真值（线上已成题且确实像提问）：{truth_n} 条"
        f"（另有 {len(report.noise_truth)} 条模板包装/ASR 噪音，不计）"
    )
    lines.append(
        f"- 真值召回：**{len(report.truth_recalled)}/{truth_n}"
        f"（{recall:.1f}%）**"
    )
    lines.append(f"- 疑似漏题（被判 ignored 但像真问题）：**{len(report.false_drops)}**")
    if report.truth_missed:
        lines.append("")
        lines.append("**真值漏召回明细**：")
        for q in report.truth_missed[:20]:
            lines.append(f"- `{q}`")
    if report.false_drops:
        lines.append("")
        lines.append("**疑似漏题明细**：")
        for q in report.false_drops[:30]:
            lines.append(f"- `{q}`")

    ignored = [e for e in report.emits if e.kind == "ignored"]
    if ignored:
        lines.append("")
        lines.append("**全部丢弃明细（reason / 文本）**：")
        for e in ignored[:40]:
            lines.append(f"- `{e.reason}` — `{e.text[:80]}`")

    statements = [e for e in report.emits if e.kind == "statement"]
    if statements:
        lines.append("")
        lines.append("**陈述成题明细（人工复核噪音）**：")
        for e in statements[:20]:
            lines.append(f"- `{e.text[:80]}`")

    if report.answer_first_token:
        ft = report.answer_first_token
        lines.append("")
        lines.append("## 2. 线上首 token（日志里的 ANSWER_DONE）")
        lines.append("")
        lines.append(
            f"- 样本 {len(ft)}；p50 **{_pct(ft, 0.5)}ms**；p90 **{_pct(ft, 0.9)}ms**；"
            f"max {max(ft)}ms；min {min(ft)}ms"
        )

    if samples:
        ok = [s for s in samples if not s.error and s.answer]
        lines.append("")
        lines.append("## 3. 生成质量与首 token（本机实测）")
        lines.append("")
        if ok:
            ttfts = [s.ttft_ms for s in ok if s.ttft_ms >= 0]
            lens = [len(_strip_md(s.answer)) for s in ok]
            heads = [len(re.findall(r"^#{1,6}\s", s.answer, flags=re.M)) for s in ok]
            cliche = [
                s for s in ok if any(c in s.answer for c in _AI_CLICHE)
            ]
            truncated = [
                s
                for s in ok
                if s.answer and s.answer.rstrip()[-1:] not in "。！？.!?」）)…\"'`"
            ]
            lines.append(
                f"- 真实首 token：p50 **{_pct(ttfts, 0.5)}ms**，"
                f"p90 **{_pct(ttfts, 0.9)}ms**（{len(ttfts)} 题）"
            )
            lines.append(
                f"- 答案字数：中位 **{int(statistics.median(lens))}**，"
                f"min {min(lens)}，max {max(lens)}"
            )
            hit = [s.cache_hit for s in ok if s.cache_hit or s.cache_miss]
            miss = [s.cache_miss for s in ok if s.cache_hit or s.cache_miss]
            if hit:
                total_hit = sum(hit)
                total_miss = sum(miss)
                rate = total_hit / (total_hit + total_miss) * 100 if (total_hit + total_miss) else 0
                lines.append(
                    f"- prompt 缓存：命中 **{total_hit}** / 未命中 {total_miss}"
                    f"（命中率 {rate:.0f}%）— 命中部分是 prefill 省下来的首 token"
                )
            lines.append(
                f"- `##` 小标题：中位 **{int(statistics.median(heads))}**，"
                f"有标题的题 {sum(1 for h in heads if h)}/{len(heads)}"
            )
            lines.append(f"- AI 腔命中：**{len(cliche)}/{len(ok)}**")
            lines.append(
                f"- 疑似被 max_tokens 截断：**{len(truncated)}/{len(ok)}**"
                "（结尾没有收束标点，通常是把 assist_realtime_max_tokens 顶满了）"
            )
        for s in samples:
            lines.append("")
            if s.error:
                lines.append(f"### ❌ {s.question}")
                lines.append(f"`{s.error}`")
                continue
            lines.append(
                f"### {s.question}（ttft={s.ttft_ms}ms, total={s.total_ms}ms, "
                f"cache={s.cache_hit}/{s.cache_hit + s.cache_miss}, "
                f"{len(_strip_md(s.answer))} 字）"
            )
            lines.append("")
            lines.append(s.answer or "（空）")
    lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", default=str(LOG_DIR / "interview.log"))
    parser.add_argument("--out", default=str(LOG_DIR / "bench_interview.md"))
    parser.add_argument("--all-logs", action="store_true", help="合并 data 目录下全部 interview.log*")
    parser.add_argument("--llm", type=int, default=0, help="跑 N 道题的真实生成（0 只做离线审计）")
    parser.add_argument("--model", default="ds", help="模型名（默认 ds，公网 DeepSeek）")
    parser.add_argument(
        "--interval", type=float, default=0.0, help="每题之间的间隔秒数，避免限流污染 TTFT"
    )
    parser.add_argument("--questions", default="", help="逗号分隔的题目，给了就不用日志里的")
    args = parser.parse_args()

    from core.config import get_config

    cfg = get_config()
    log_path = Path(args.log)
    report = audit(log_path, cfg)

    samples: list[GenSample] = []
    if args.llm > 0:
        model = next((m for m in cfg.models if m.name == args.model), None)
        if model is None:
            print(f"model {args.model} not found", file=sys.stderr)
            sys.exit(2)
        if args.questions:
            questions = [q.strip() for q in args.questions.split(",") if q.strip()]
        else:
            questions = [
                e.text for e in report.emits if e.kind in ("question", "statement")
            ] or report.truth
        samples = run_llm(questions, model, args.llm, args.interval)

    text = render(report, samples, log_path)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text[:4000])
    print(f"\n[bench] report -> {out}")


if __name__ == "__main__":
    main()
