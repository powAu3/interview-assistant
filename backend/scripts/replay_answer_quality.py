"""日志回放：用真实历史面试问题对比新旧提示词的回答质量。

从 knowledge.db 取最近几场真实面试的问题原文（当时由旧提示词生成的回答也存库里），
用当前提示词现场重新生成回答，逐条对比风格指标（字数/第一人称/对冲尾/复述开头/
第三人称腔/section 数/术语误听外泄），输出 markdown 报告。

Usage:
    cd backend && python -m scripts.replay_answer_quality --out log/replay_answer_quality.md
    cd backend && python -m scripts.replay_answer_quality --sessions 2 --per-session 8 --only-new
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import statistics
import sys
import time
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from core.config import get_config  # noqa: E402
from services.llm import (  # noqa: E402
    build_system_prompt,
    chat_stream_single_model,
    postprocess_answer_for_mode,
)

KNOWLEDGE_DB = BACKEND_DIR / "data" / "knowledge.db"
SESSION_GAP_SEC = 30 * 60  # 超过 30 分钟视为新一场
MIN_QUESTION_CHARS = 12
MIN_ANSWER_CHARS = 60
# 压测/自检固定问题（10-25 等压测日）
_STRESS_RE = re.compile(r"^(第一题|第[一二三四]个问题|短问题|逐块问题|拆小帧问题|停止前最后一句|旧 ?ASR|截图题)")
# 截屏笔试模板题（走 server_screen 管线，不应按 asr_realtime 回放）
_SCREENSHOT_RE = re.compile(r"^下图来自运行本后端的电脑")
# 误听原文 -> 提示词术语还原后回答里不应再出现的词
_TERM_LEAK_RE = re.compile(r"a阵|阿阵|夏皮|瞎皮|橡皮|IG体系|RIG|graphIg|log graph|单侧|百合测试|评测机|财达率")

_FIRST_PERSON_RE = re.compile(r"我(?:的|会|在|做|一般|遇到|认为|先|当时|们不|们)|如果是我")
_THIRD_PERSON_RE = re.compile(r"开发者(?:们)?(?:通常|应该|需要)|工程师(?:们)?(?:通常|应该|需要)|系统应该|一般来说(?:大家)?(?:会|都)")
_HEDGE_TAIL_RE = re.compile(r"(?:换个方向|纠正我|请纠正)[^。！!？?\n]*[。！!？?]?\s*$")
_RECAP_OPEN_RE = re.compile(r"^(?:好的？)?[。，,]?\s*(?:先按大概率|按大概率)")


def _cn_len(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text or ""))


def _metrics(text: str) -> dict[str, Any]:
    t = (text or "").strip()
    return {
        "cn": _cn_len(t),
        "hedge": bool(_HEDGE_TAIL_RE.search(t)),
        "recap": bool(_RECAP_OPEN_RE.match(t)),
        "third": bool(_THIRD_PERSON_RE.search(t)),
        "fp": len(_FIRST_PERSON_RE.findall(t)),
        "sections": len(re.findall(r"(?m)^##\s+\S", t)),
        "leak": bool(_TERM_LEAK_RE.search(t)),
    }


def _load_sessions(
    limit_sessions: int,
    per_session_cap: int,
    max_latest: int = 0,
    key_patterns: tuple[str, ...] = (),
    only_patterns: tuple[str, ...] = (),
) -> list[list[dict[str, Any]]]:
    conn = sqlite3.connect(f"file:{KNOWLEDGE_DB}?mode=ro", uri=True)
    cur = conn.cursor()
    cur.execute(
        "SELECT question, answer, created_at FROM question_records "
        "WHERE session_type='assist' ORDER BY created_at ASC"
    )
    rows = cur.fetchall()
    conn.close()

    sessions: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    last_ts = 0.0
    for question, answer, created_at in rows:
        if not question or not answer:
            continue
        q = str(question).strip()
        a = str(answer).strip()
        if len(q) < MIN_QUESTION_CHARS or len(a) < MIN_ANSWER_CHARS:
            continue
        if _STRESS_RE.match(q) or _SCREENSHOT_RE.match(q):
            continue
        ts = float(created_at)
        if current and ts - last_ts > SESSION_GAP_SEC:
            sessions.append(current)
            current = []
        current.append({"question": q, "old_answer": a, "ts": ts})
        last_ts = ts
    if current:
        sessions.append(current)

    if only_patterns:
        sessions = [
            [it for it in sess if any(k in it["question"] for k in only_patterns)]
            for sess in sessions
        ]
        sessions = [sess for sess in sessions if sess]
    min_sess = 1 if only_patterns else 5  # only 模式下匹配数本就少，不按场次数清零
    real = [s for s in sessions if len(s) >= min_sess]  # 过滤碎片化自检
    picked = real[-limit_sessions:]
    out: list[list[dict[str, Any]]] = []
    for idx, sess in enumerate(picked):
        is_latest = idx == len(picked) - 1
        cap = per_session_cap if not is_latest else (max_latest or len(sess))
        if len(sess) > cap:
            # 均匀抽样，但保底包含关键题（用户点名/误判案例）
            step = len(sess) / cap
            sampled = [sess[int(i * step)] for i in range(cap)]
            seen_qs = {id(x) for x in sampled}
            for item in sess:
                if id(item) not in seen_qs and any(k in item["question"] for k in key_patterns):
                    sampled.append(item)
            sampled.sort(key=lambda x: x["ts"])
            out.append(sampled)
        else:
            out.append(sess)  # 最新一场全量
    return out


def _load_resume_text(resume_id: int | None) -> str | None:
    if not resume_id:
        return None
    conn = sqlite3.connect(f"file:{(BACKEND_DIR / 'data' / 'resume_history.db')}?mode=ro", uri=True)
    cur = conn.cursor()
    cur.execute("SELECT resume_summary FROM resume_entries WHERE id=?", (resume_id,))
    row = cur.fetchone()
    conn.close()
    return (row[0] or "").strip() if row and row[0] else None


def _build_user_text(question: str, prev_q: str | None, prev_a: str | None, chain: bool) -> str:
    """复刻 answer_worker 的统一 [上一轮问答] 块（决策交给大模型的新架构）。"""
    if not chain or not prev_q:
        return question
    excerpt = (prev_a or "").strip()[-280:]
    return (
        f"[上一轮问答] 面试官上一问：{prev_q}\n"
        f"你上次回答的要点：{excerpt}\n"
        "使用规则：只把上一轮当作主题锚点——当前问题是追问就接着深挖，"
        "是新话题就独立作答，不要硬套上一题的方向或细节，也不要重复上一轮已说过的内容。\n\n"
        f"现在面试官说：{question}"
    )


def _generate_new_answer(
    model_cfg,
    question: str,
    resume_text: str | None,
    max_tokens: int,
    prev_q: str | None = None,
    prev_a: str | None = None,
    chain: bool = False,
) -> tuple[str, int]:
    from api.realtime import ws as ws_mod

    ws_mod.broadcast = lambda payload: None  # 本地脚本无 WS
    get_config().resume_text = resume_text
    system_prompt = build_system_prompt(mode="asr_realtime", high_churn_short_answer=False)
    user_text = _build_user_text(question, prev_q, prev_a, chain)
    chunks: list[str] = []
    t0 = time.monotonic()
    for kind, txt in chat_stream_single_model(
        model_cfg,
        messages=[{"role": "user", "content": user_text}],
        system_prompt=system_prompt,
        override_max_tokens=max_tokens,
    ):
        if kind == "text" and txt:
            chunks.append(txt)
    raw = "".join(chunks)
    final = postprocess_answer_for_mode(raw, "asr_realtime")
    return final, int((time.monotonic() - t0) * 1000)


def _agg(values: list[dict[str, Any]], key: str) -> str:
    nums = [v[key] for v in values if isinstance(v[key], (int, float))]
    if not nums:
        return "n/a"
    return f"{statistics.median(nums):.0f}"


def _sum_bool(values: list[dict[str, Any]], key: str) -> tuple[int, int]:
    hits = sum(1 for v in values if v[key])
    return hits, len(values)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sessions", type=int, default=1, help="回放最近几场真实面试")
    parser.add_argument("--per-session", type=int, default=8, help="旧场次每场抽样上限（最新一场全量）")
    parser.add_argument("--max-latest", type=int, default=24, help="最新一场抽样上限（关键题保底）")
    parser.add_argument("--resume-id", type=int, default=4, help="注入的简历 history id（0=不注入）")
    parser.add_argument("--max-tokens", type=int, default=2200)
    parser.add_argument("--chain", action="store_true", default=True, help="按新管线的统一上一轮问答块链式重放")
    parser.add_argument("--no-chain", dest="chain", action="store_false", help="独立作答（不带上一轮上下文）")
    parser.add_argument("--judge", action="store_true", help="逐条调用 LLM 以面试官视角评审新旧回答")
    parser.add_argument("--model-name", default="", help="指定答题模型名（默认第一个启用模型）")
    parser.add_argument("--only", default="", help="逗号分隔子串过滤：只回放含这些关键词的题目")
    parser.add_argument("--out", default="log/replay_answer_quality.md")
    args = parser.parse_args()

    from core.config import get_config as _cfg

    cfg = _cfg()
    models = [m for m in cfg.models if m.enabled and (m.api_key or "").strip()]
    if not models:
        print("没有启用的模型，无法回放")
        return
    model_cfg = models[0]
    if args.model_name:
        match = [m for m in models if m.name == args.model_name]
        if not match:
            raise SystemExit(f"模型 {args.model_name} 未启用；启用中的：{[m.name for m in models]}")
        model_cfg = match[0]

    if args.resume_id and not _load_resume_text(args.resume_id):
        raise SystemExit(f"resume_history.db 中不存在 id={args.resume_id} 或其 resume_summary 为空；--resume-id 0 可显式关闭简历注入")
    resume_text = _load_resume_text(args.resume_id or None)
    key_patterns = ("虾皮", "Shopee", "WebSocket", "实习", "倒着查", "用 Python 写", "连续追问", "自我介绍", "评测", "harness", "Agent")
    only_patterns = tuple(k.strip() for k in args.only.split(",") if k.strip())
    sessions = _load_sessions(args.sessions, args.per_session, args.max_latest, key_patterns, only_patterns)
    total = sum(len(s) for s in sessions)
    print(f"回放 {len(sessions)} 场 / {total} 问（resume={'id' + str(args.resume_id) if resume_text else '无'}，model={model_cfg.name}）")

    pairs: list[dict[str, Any]] = []
    for si, sess in enumerate(sessions):
        first_ts = time.strftime("%m-%d %H:%M", time.localtime(sess[0]["ts"]))
        print(f"[session {si + 1}] {first_ts} ({len(sess)} 问)")
        prev_q: str | None = None
        prev_a: str | None = None
        for item in sess:
            q = item["question"]
            try:
                new_answer, elapsed_ms = _generate_new_answer(
                    model_cfg, q, resume_text, args.max_tokens,
                    prev_q=prev_q, prev_a=prev_a, chain=args.chain,
                )
            except Exception as e:  # noqa: BLE001
                print(f"  生成失败: {e}")
                new_answer, elapsed_ms = "", 0
            pairs.append({
                "ts": item["ts"],
                "question": q,
                "old": item["old_answer"],
                "new": new_answer,
                "old_m": _metrics(item["old_answer"]),
                "new_m": _metrics(new_answer),
                "elapsed_ms": elapsed_ms,
            })
            # 链式：用新生成的回答作为下一题的上一轮上下文（模拟新管线）
            if new_answer:
                prev_q, prev_a = q, new_answer
            print(f"  ok {elapsed_ms}ms old={item['old_answer'] and _cn_len(item['old_answer'])}字 new={_cn_len(new_answer)}字 | {q[:32]}")

    old_ms = [p["old_m"] for p in pairs]
    new_ms = [p["new_m"] for p in pairs]

    lines: list[str] = []
    lines.append("# 答题质量回放（历史真实问题 × 新提示词现场重答）\n")
    lines.append(f"- 场次：最近 {len(sessions)} 场，共 {len(pairs)} 问；模型 {model_cfg.name}，"
                 f"resume={'注入 id' + str(args.resume_id) if resume_text else '未注入'}，max_tokens={args.max_tokens}，"
                 f"chain={'on（统一上一轮问答块）' if args.chain else 'off'}")
    lines.append("- 说明：旧回答是当时面试里生成的（旧提示词+旧上下文机制）；"
                 "新回答用当前管线链式重放（新提示词+简历 always-on+统一上一轮块）。\n")

    if args.judge:
        from scripts.bench_prompt import _judge_answer

        print("逐条面试官评审（old/new 各一次）...")
        for i, p_ in enumerate(pairs, 1):
            p_["old_judge"] = _judge_answer(model_cfg, p_["question"], p_["old"])
            p_["new_judge"] = _judge_answer(model_cfg, p_["question"], p_["new"])
            o_t = (p_["old_judge"] or {}).get("total")
            n_t = (p_["new_judge"] or {}).get("total")
            print(f"  [{i}] judge old={o_t} new={n_t} | {p_['question'][:32]}")

        def _javg(key: str, side: str) -> str:
            nums = [
                float(p_[f"{side}_judge"].get(key))
                for p_ in pairs
                if isinstance((p_[f"{side}_judge"] or {}).get(key), (int, float))
            ]
            return f"{sum(nums) / len(nums):.1f}" if nums else "n/a"

        lines.append("## 面试官评审汇总（0-10）\n")
        lines.append("| 维度 | 旧（当时生成） | 新（当前管线重放） |")
        lines.append("|---|---|---|")
        for dim, label in (("total", "总分"), ("accuracy", "准确性"), ("depth", "深度"), ("structure", "结构"), ("natural", "自然度")):
            lines.append(f"| {label} | {_javg(dim, 'old')} | {_javg(dim, 'new')} |")
        lines.append("")

    def row(name: str, key: str, fmt) -> str:
        o = fmt(old_ms, key)
        n = fmt(new_ms, key)
        return f"| {name} | {o} | {n} |"

    lines.append("## 汇总对比\n")
    lines.append("| 指标 | 旧提示词（当时入库） | 新提示词（现场重答） |")
    lines.append("|---|---|---|")
    lines.append(row("中位字数", "cn", _agg))
    oh, on = _sum_bool(old_ms, "hedge")
    nh, nn = _sum_bool(new_ms, "hedge")
    lines.append(f"| 结尾对冲句 | {oh}/{on} | {nh}/{nn} |")
    orr, or2 = _sum_bool(old_ms, "recap")
    nrr, nr2 = _sum_bool(new_ms, "recap")
    lines.append(f"| “先按大概率”复述开头 | {orr}/{or2} | {nrr}/{nr2} |")
    ot, ot2 = _sum_bool(old_ms, "third")
    nt, nt2 = _sum_bool(new_ms, "third")
    lines.append(f"| 第三人称泛化主语 | {ot}/{ot2} | {nt}/{nt2} |")
    ol, ol2 = _sum_bool(old_ms, "leak")
    nl, nl2 = _sum_bool(new_ms, "leak")
    lines.append(f"| 误听词外泄（a阵/夏皮/IG…） | {ol}/{ol2} | {nl}/{nl2} |")
    lines.append(f"| 每答“我”字句（中位） | {_agg(old_ms, 'fp')} | {_agg(new_ms, 'fp')} |")
    lines.append(f"| `##` section 数（中位） | {_agg(old_ms, 'sections')} | {_agg(new_ms, 'sections')} |")

    lines.append("\n## 逐题明细\n")
    if args.judge:
        lines.append("| # | 问题（截断） | 旧judge | 新judge | Δ | 旧字数 | 新字数 |")
        lines.append("|---|---|---|---|---|---|---|")
        for i, p in enumerate(pairs, 1):
            o_t = (p["old_judge"] or {}).get("total")
            n_t = (p["new_judge"] or {}).get("total")
            delta = ""
            if isinstance(o_t, (int, float)) and isinstance(n_t, (int, float)):
                d = round(float(n_t) - float(o_t), 1)
                delta = f"{d:+.1f}"
            lines.append(
                f"| {i} | {p['question'][:32]}… | {o_t if o_t is not None else '—'} "
                f"| {n_t if n_t is not None else '—'} | {delta} "
                f"| {p['old_m']['cn']} | {p['new_m']['cn']} |"
            )
    else:
        lines.append("| # | 问题（截断） | 旧字数 | 新字数 | 旧我× | 新我× | 旧对冲 | 新对冲 |")
        lines.append("|---|---|---|---|---|---|---|---|")
        for i, p in enumerate(pairs, 1):
            lines.append(
                f"| {i} | {p['question'][:36]}… | {p['old_m']['cn']} | {p['new_m']['cn']} "
                f"| {p['old_m']['fp']} | {p['new_m']['fp']} "
                f"| {'⚠' if p['old_m']['hedge'] else ''} | {'⚠' if p['new_m']['hedge'] else ''} |"
            )

    lines.append("\n## 抽样对照（前 5 题）\n")
    for i, p in enumerate(pairs[:5], 1):
        lines.append(f"### [{i}] {p['question'][:80]}\n")
        lines.append(f"**旧提示词当时生成**（{p['old_m']['cn']} 字，我×{p['old_m']['fp']}）：\n")
        lines.append(f"> {p['old'][:400]}{'…' if len(p['old']) > 400 else ''}\n")
        lines.append(f"**新提示词现场重答**（{p['new_m']['cn']} 字，我×{p['new_m']['fp']}，{p['elapsed_ms']}ms）：\n")
        lines.append(f"> {p['new'][:400]}{'…' if len(p['new']) > 400 else ''}\n")

    out_path = BACKEND_DIR / args.out
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n报告已写入 {out_path}")
    summary_start = next(i for i, ln in enumerate(lines) if "## 汇总对比" in ln)
    summary_end = next(i for i, ln in enumerate(lines) if "## 逐题明细" in ln)
    print("\n".join(lines[summary_start:summary_end]))


if __name__ == "__main__":
    main()
