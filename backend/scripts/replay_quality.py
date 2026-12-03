# -*- coding: utf-8 -*-
"""重放一轮真实面试的题目，对比 v1 / v2 提示词的生成质量。

复刻线上 answer_worker 的输入装配（backend/api/assist/answer_worker.py:766-793）：
  - system prompt 走 build_system_prompt(mode=asr_realtime)
  - ASR 实时档不注入 conversation_history，上一轮压缩成「统一块」塞进当前 user 消息
  - 上一答摘要长度 = max(160, min(280, candidate_context_max_chars // 3))，头 120 + 尾部

用法：
  python backend/scripts/replay_quality.py --style v2
  python backend/scripts/replay_quality.py --style v2 --only 4334,4335
  python backend/scripts/replay_quality.py --style v1 --out log/replay_v1.json
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from core.config import get_config  # noqa: E402
from services.llm.prompts import PROMPT_MODE_ASR_REALTIME, build_system_prompt  # noqa: E402
from services.llm.streaming import chat_stream_single_model  # noqa: E402

CONCEPTS = [
    "最左前缀", "回表", "覆盖索引", "聚簇索引", "B+树", "B+ 树", "间隙锁", "MVCC", "undo",
    "分区", "offset", "CommitLog", "commitlog", "at-least-once", "幂等", "consumer group", "消费组",
    "规则匹配", "Embedding", "LLM Router", "GraphRAG", "BM25", "LangGraph",
    "滑动窗口", "头插法", "红黑树", "扩容", "CAS", "AQS", "偏向锁",
    "自动配置", "starter", "条件注解", "Redis", "网关", "限流", "MQTT", "时序",
    "Reactor", "PageCache", "page cache", "NameServer", "死信", "ISR", "acks",
]
CAUSAL = r"(因为|所以|导致|于是|因此|之所以|这就意味着|意味着|换句话说|结果是|才会|不然|否则|根子在|本质是|反过来|代价是)"
PARATACTIC = r"(另外|还有|其次|以及|再就是|同时|一方面|另一个|第一|第二|第三|再有)"
PIT_CLOSE = r"(真会踩的坑|会踩的坑|坑在|有个坑|一个坑|踩过)"
ENUM = r"第[一二三四]，?|其一|其二"


def context_excerpt(text: str, max_chars: int) -> str:
    """同 answer_worker._context_excerpt：头 120 + 尾部。"""
    cleaned = " ".join(str(text or "").split())
    budget = max(80, int(max_chars or 0))
    if len(cleaned) <= budget:
        return cleaned
    if budget <= 140:
        return cleaned[:budget]
    head_budget = max(60, min(120, budget // 2))
    tail_budget = max(60, budget - head_budget - 3)
    return f"{cleaned[:head_budget].rstrip()}…{cleaned[-tail_budget:].lstrip()}"


def build_user_message(question: str, prev_q: str | None, prev_a: str, budget: int) -> str:
    """复刻 answer_worker.py:775-793 的统一块。"""
    if not prev_q:
        return question
    summary = context_excerpt(prev_a, budget)
    return (
        f"[上一轮问答] 面试官上一问：{prev_q}\n"
        f"你上次回答的要点：{summary}\n"
        "使用规则：只把上一轮当作主题锚点——当前问题是追问就接着深挖，"
        "是新话题就独立作答，不要硬套上一题的方向或细节，也不要重复上一轮已说过的内容（拆分题合并场景除外，见下）。"
        "拆分题合并：实时转写常把一个问题拆成两段——若「现在面试官说」读起来像上一问的"
        "后半句（省略主语、只补条件/维度/例子，如上一问「介绍一下调优思路」+本句"
        "「主要是调框架还是调参数」），把上一问与本句合并成一道完整问题再作答，"
        "本句的限定条件必须遵守，先前已答内容可精炼收编进新答案；"
        "只有本句能独立成题时才当新题。"
        "\n\n"
        f"现在面试官说：{question}"
    )


def pick_model(cfg, name: str = "ds", prefer: str = ""):
    """按配置里的 name 挑模型（默认 ds = DeepSeek 官方直连）。

    配置里有两个同名 deepseek-flash（内网自建网关 / 官方 api.deepseek.com），
    key 各不同：内网需要 VPN，官方那个 key 已失效，只有 name="ds" 这条可用。
    """
    cands = [m for m in cfg.models if m.name == name]
    if not cands:
        names = sorted({m.name for m in cfg.models})
        raise SystemExit(f"没有 name={name} 的模型，可选：{names}")
    if prefer:
        for m in cands:
            if prefer in (m.api_base_url or ""):
                return m
        raise SystemExit(f"没有 base_url 含 {prefer} 的 {name}")
    return cands[0]


def load_rows(start_ts: float, only: set[int] | None) -> list[dict]:
    db = BACKEND / "data" / "knowledge.db"
    conn = sqlite3.connect(db)
    cur = conn.cursor()
    cur.execute(
        "select id, question, answer, created_at from question_records "
        "where created_at > ? order by id",
        (start_ts,),
    )
    rows = [
        {"id": r[0], "q": r[1], "baseline": r[2] or "", "t": r[3]}
        for r in cur.fetchall()
    ]
    conn.close()
    if only:
        rows = [r for r in rows if r["id"] in only]
    return rows


def metrics(text: str) -> dict:
    k = max(len(text), 1) / 1000
    causal = len(re.findall(CAUSAL, text))
    para = len(re.findall(PARATACTIC, text))
    return {
        "chars": len(text),
        "causal": causal,
        "paratactic": para,
        "causal_per_k": round(causal / k, 1),
        "paratactic_per_k": round(para / k, 1),
        "ratio": round(causal / para, 2) if para else round(float(causal), 2),
        "pit_close": bool(re.search(PIT_CLOSE, text[-120:])),
        "enum": len(re.findall(ENUM, text)),
        "backticks": len(re.findall(r"`[^`]+`", text)),
        "concepts": sorted({c for c in CONCEPTS if c in text}),
    }


def overlap(a: dict, b: dict) -> list[str]:
    return sorted(set(a.get("concepts") or []) & set(b.get("concepts") or []))


def _load_resume_text(resume_id: int) -> str:
    conn = sqlite3.connect(f"file:{BACKEND / 'data' / 'resume_history.db'}?mode=ro", uri=True)
    cur = conn.cursor()
    cur.execute("select resume_summary from resume_entries where id=?", (resume_id,))
    row = cur.fetchone()
    conn.close()
    return (row[0] or "").strip() if row and row[0] else ""

def stream_one(model_cfg, system_prompt: str, user_msg: str, max_tokens: int) -> tuple[str, int, int]:
    t0 = time.monotonic()
    ttft = 0
    parts: list[str] = []
    for kind, chunk in chat_stream_single_model(
        model_cfg,
        [{"role": "user", "content": user_msg}],
        system_prompt=system_prompt,
        override_max_tokens=max_tokens,
    ):
        if kind != "text":
            continue
        if ttft == 0:
            ttft = int((time.monotonic() - t0) * 1000)
        parts.append(chunk)
    total = int((time.monotonic() - t0) * 1000)
    return "".join(parts).strip(), ttft, total


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--style", choices=["v1", "v2"], default="v2")
    ap.add_argument("--only", default="", help="逗号分隔的题目 id")
    ap.add_argument("--start", default="2026-11-10 11:25", help="从这条时间之后的记录开始")
    ap.add_argument("--out", default="")
    ap.add_argument("--md-out", default="")
    ap.add_argument("--model-name", default="ds", help="配置里的模型 name，默认 ds")
    ap.add_argument("--resume-id", type=int, default=4, help="resume_history.db 的简历 id，0 表示不注入")
    args = ap.parse_args()

    cfg = get_config()
    # 简历必须注入：线上 cfg.resume_text 是会话开始时装好的，不注入会让自我介绍/项目题
    # 变成凭空编造，重放结果不可比。
    if args.resume_id:
        cfg.resume_text = _load_resume_text(args.resume_id) or ""
        if not cfg.resume_text:
            raise SystemExit(f"resume_entries id={args.resume_id} 为空")
    print(f"resume id={args.resume_id} 长度={len(cfg.resume_text or '')}")
    # 用配置开关控制走哪套 body，和线上完全一致
    cfg.answer_style_v2 = args.style == "v2"
    model_cfg = pick_model(cfg, args.model_name)
    max_tokens = int(getattr(cfg, "assist_realtime_max_tokens", 3200) or 3200)

    start_ts = time.mktime(time.strptime(args.start, "%Y-%m-%d %H:%M"))
    only = {int(x) for x in args.only.split(",") if x.strip()} if args.only else None
    rows = load_rows(start_ts, only)
    if not rows:
        raise SystemExit("没有匹配的记录")

    # digests：每题单独构 system prompt（当前无跨题注入，构一次即可，但保留每题重建的余地）
    print(f"style={args.style} model={model_cfg.name} questions={len(rows)} max_tokens={max_tokens}")
    prev_answer_budget = max(160, min(280, int(getattr(cfg, "candidate_context_max_chars", 900) or 900) // 3))

    results = []
    prev = None
    for i, r in enumerate(rows, 1):
        system_prompt = build_system_prompt(
            mode=PROMPT_MODE_ASR_REALTIME,
            high_churn_short_answer=False,
        )
        user_msg = build_user_message(
            r["q"],
            prev["q"] if prev else None,
            prev["v2"] if prev else "",
            prev_answer_budget,
        )
        answer, ttft, total = stream_one(model_cfg, system_prompt, user_msg, max_tokens)
        m = metrics(answer)
        item = {
            "id": r["id"],
            "q": r["q"],
            "baseline": r["baseline"],
            "v2": answer,
            "ttft_ms": ttft,
            "total_ms": total,
            "metrics": m,
            "baseline_metrics": metrics(r["baseline"]),
        }
        results.append(item)
        prev = item
        print(
            f'[{i:2d}/{len(rows)}] {r["id"]} {m["chars"]:4d}字 '
            f'因果{m["causal"]:2d} 并列{m["paratactic"]:2d} 比{m["ratio"]:.2f} '
            f'坑尾{"Y" if m["pit_close"] else "-"} 枚举{m["enum"]:2d} `{m["backticks"]:2d} '
            f'ttft={ttft}ms',
            flush=True,
        )

    # 相邻概念重合（v2 vs 基线）
    for a, b in zip(results, results[1:]):
        b["overlap_prev_v2"] = overlap(a["metrics"], b["metrics"])
        b["overlap_prev_baseline"] = overlap(a["baseline_metrics"], b["baseline_metrics"])

    payload = {
        "style": args.style,
        "model": model_cfg.name,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "results": results,
    }
    out = Path(args.out) if args.out else BACKEND.parent / "log" / f"replay_{args.style}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nJSON -> {out}")

    # 汇总
    def agg(key, items):
        vals = [it["metrics"][key] for it in items]
        return sum(vals) / len(vals) if vals else 0

    n = len(results)
    print("\n=== 汇总（v2 | 基线）===")
    print(f'平均字数      {agg("chars", results):6.0f} | {agg("chars", [{"metrics": r["baseline_metrics"]} for r in results]):6.0f}')
    print(f'因果/千字     {agg("causal_per_k", results):6.1f} | {agg("causal_per_k", [{"metrics": r["baseline_metrics"]} for r in results]):6.1f}')
    print(f'并列/千字     {agg("paratactic_per_k", results):6.1f} | {agg("paratactic_per_k", [{"metrics": r["baseline_metrics"]} for r in results]):6.1f}')
    print(f'坑收尾占比    {sum(1 for r in results if r["metrics"]["pit_close"]) / n:6.0%} | {sum(1 for r in results if r["baseline_metrics"]["pit_close"]) / n:6.0%}')
    print(f'口播枚举      {sum(r["metrics"]["enum"] for r in results):6d} | {sum(r["baseline_metrics"]["enum"] for r in results):6d}')
    print(f'代码标识符    {sum(r["metrics"]["backticks"] for r in results):6d} | {sum(r["baseline_metrics"]["backticks"] for r in results):6d}')
    ov = [len(r.get("overlap_prev_v2") or []) for r in results[1:]] or [0]
    ovb = [len(r.get("overlap_prev_baseline") or []) for r in results[1:]] or [0]
    print(f'相邻概念重合  平均 {sum(ov)/len(ov):.1f} | {sum(ovb)/len(ovb):.1f}   最大 {max(ov)} | {max(ovb)}')
    ttfts = sorted(r["ttft_ms"] for r in results)
    print(f'TTFT p50      {ttfts[len(ttfts)//2]}ms  p90 {ttfts[int(len(ttfts)*0.9)]}ms')

    if args.md_out:
        md = [f"# 重放对比（style={args.style}, model={model_cfg.name}）", ""]
        md.append("| id | 字数 v2/基线 | 因果/千字 | 并列/千字 | 比 | 坑尾 | 枚举 | ` | TTFT |")
        md.append("|---|---|---|---|---|---|---|---|---|")
        for r in results:
            m, b = r["metrics"], r["baseline_metrics"]
            md.append(
                f'| {r["id"]} | {m["chars"]}/{b["chars"]} | {m["causal_per_k"]}/{b["causal_per_k"]} | '
                f'{m["paratactic_per_k"]}/{b["paratactic_per_k"]} | {m["ratio"]}/{b["ratio"]} | '
                f'{"Y" if m["pit_close"] else "-"}/{"Y" if b["pit_close"] else "-"} | '
                f'{m["enum"]}/{b["enum"]} | {m["backticks"]}/{b["backticks"]} | {r["ttft_ms"]} |'
            )
        Path(args.md_out).write_text("\n".join(md) + "\n", encoding="utf-8")
        print(f"MD   -> {args.md_out}")


if __name__ == "__main__":
    main()
