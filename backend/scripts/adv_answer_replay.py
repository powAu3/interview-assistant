"""对抗性 review 的质量侧：把「成题结果」原样喂给真实答题链路。

切分对不对，最终要落到「候选人听到的这题能不能答」。所以这里不做任何人工改写：
直接取 offline_chain_check 产出的 old/new 两条链路的成题文本（含碎片），
配上真实简历（resume_history.db）+ 真实系统提示词（build_system_prompt, asr_realtime）
+ 真实模型，逐题生成回答，再以面试官视角评分。

用法：
    cd backend && python -m scripts.adv_answer_replay --chain-json ../log/adv_chain.json
    cd backend && python -m scripts.adv_answer_replay --chain-json ../log/adv_chain.json --all
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
import time
from pathlib import Path
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.llm import (  # noqa: E402
    build_system_prompt,
    chat_stream_single_model,
    postprocess_answer_for_mode,
)

RESUME_DB = BACKEND_DIR / "data" / "resume_history.db"


def _load_resume_text(resume_id: int | None) -> str | None:
    if not resume_id:
        return None
    conn = sqlite3.connect(f"file:{RESUME_DB}?mode=ro", uri=True)
    cur = conn.cursor()
    cur.execute("SELECT resume_summary FROM resume_entries WHERE id=?", (resume_id,))
    row = cur.fetchone()
    conn.close()
    return (row[0] or "").strip() if row and row[0] else None


def _build_user_text(question: str, prev_q: str | None, prev_a: str | None) -> str:
    """复刻 answer_worker 的统一「上一轮问答」块。"""
    if not prev_q:
        return question
    excerpt = (prev_a or "").strip()[-280:]
    return (
        f"[上一轮问答] 面试官上一问：{prev_q}\n"
        f"你上次回答的要点：{excerpt}\n"
        "使用规则：只把上一轮当作主题锚点——当前问题是追问就接着深挖，"
        "是新话题就独立作答，不要硬套上一题的方向或细节，也不要重复上一轮已说过的内容。\n\n"
        f"现在面试官说：{question}"
    )


def _generate(model_cfg, question: str, resume_text: str | None, prev_q, prev_a, max_tokens: int):
    from api.realtime import ws as ws_mod

    ws_mod.broadcast = lambda payload: None  # 本地脚本无 WS
    from core.config import get_config

    get_config().resume_text = resume_text
    system_prompt = build_system_prompt(mode="asr_realtime", high_churn_short_answer=False)
    chunks: list[str] = []
    t0 = time.monotonic()
    first_token_ms = None
    for kind, txt in chat_stream_single_model(
        model_cfg,
        messages=[{"role": "user", "content": _build_user_text(question, prev_q, prev_a)}],
        system_prompt=system_prompt,
        override_max_tokens=max_tokens,
    ):
        if kind == "text" and txt:
            if first_token_ms is None:
                first_token_ms = int((time.monotonic() - t0) * 1000)
            chunks.append(txt)
    raw = "".join(chunks)
    return (
        postprocess_answer_for_mode(raw, "asr_realtime"),
        int((time.monotonic() - t0) * 1000),
        first_token_ms,
    )


def _is_fragment(text: str) -> bool:
    """轻量残句判定：无问号、无明确诉求动词、且很短 —— 用于标注而不是判分。"""
    t = (text or "").strip()
    if any(ch in t for ch in "？?"):
        return False
    verbs = ("讲", "说", "介绍", "解释", "比较", "怎么", "如何", "为什么", "多少", "哪些", "什么", "是否", "有没有")
    if any(v in t for v in verbs):
        return False
    return len(t) <= 30


def _norm(text: str) -> str:
    return "".join(ch for ch in (text or "") if ch not in "，。？！、,.?! 　")


def _pick_diff_cases(records: list[dict], only_all: bool) -> list[str]:
    by_id: dict[str, dict[str, list[str]]] = {}
    for r in records:
        by_id.setdefault(r["id"], {})[r["mode"]] = [q["text"] for q in r["questions"]]
    picked: list[str] = []
    for cid, both in by_id.items():
        old = both.get("old") or []
        new = both.get("new") or []
        if only_all or len(old) != len(new) or [_norm(t) for t in old] != [_norm(t) for t in new]:
            picked.append(cid)
    return picked


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chain-json", default=str(BACKEND_DIR.parent / "log" / "adv_chain.json"))
    parser.add_argument("--resume-id", type=int, default=4)
    parser.add_argument("--model-name", default="deepseek-flash")
    parser.add_argument("--max-tokens", type=int, default=1600)
    parser.add_argument("--all", action="store_true", help="不筛差异用例，全量重放")
    parser.add_argument("--only", default="", help="逗号分隔 id 子串：只重放这些用例")
    parser.add_argument("--judge", action="store_true", default=True)
    parser.add_argument("--out", default=str(BACKEND_DIR.parent / "log" / "adv_answer_replay.md"))
    args = parser.parse_args()

    from core.config import get_config
    from scripts.bench_prompt import _judge_answer

    cfg = get_config()
    # 允许用未启用但配了 key 的模型：内网答题模型走公司 VPN，离线回放时常不可达，
    # 公网豆包/DeepSeek 才是可复现的选择。不启用、只在本脚本内使用。
    usable = [m for m in cfg.models if (m.api_key or "").strip()]
    enabled = [m for m in usable if m.enabled]
    if args.model_name:
        match = [m for m in usable if m.name == args.model_name]
        if not match:
            raise SystemExit(f"模型 {args.model_name} 未配置 key；可选：{[m.name for m in usable]}")
        model_cfg = match[0]
    else:
        if not enabled:
            raise SystemExit("没有启用的模型")
        model_cfg = enabled[0]
    print(f"答题模型：{model_cfg.name}（{model_cfg.api_base_url}）")
    resume_text = _load_resume_text(args.resume_id or None)
    if args.resume_id and not resume_text:
        raise SystemExit(f"resume id={args.resume_id} 无内容")

    records = json.loads(Path(args.chain_json).read_text(encoding="utf-8"))
    meta = {r["id"]: r for r in records}
    case_ids = _pick_diff_cases(records, args.all)
    only = tuple(k.strip() for k in args.only.split(",") if k.strip())
    if only:
        case_ids = [c for c in case_ids if any(k in c for k in only)]
        if not case_ids:  # only 命中但不在差异集里时，直接按 only 取
            case_ids = sorted({r["id"] for r in records if any(k in r["id"] for k in only)})
    print(f"重放 {len(case_ids)} 例（resume=id{args.resume_id}, model={model_cfg.name}）: {case_ids}")

    rows: list[dict[str, Any]] = []
    for cid in case_ids:
        case = meta[cid]
        for mode in ("old", "new"):
            items = [r for r in records if r["id"] == cid and r["mode"] == mode]
            if not items:
                continue
            questions = items[0]["questions"]
            prev_q = prev_a = None
            for idx, item in enumerate(questions, 1):
                q = item["text"]
                answer, elapsed, ttft = _generate(
                    model_cfg, q, resume_text, prev_q, prev_a, args.max_tokens
                )
                judge = _judge_answer(model_cfg, q, answer) if args.judge and answer else None
                rows.append(
                    {
                        "id": cid,
                        "desc": case.get("desc", ""),
                        "mode": mode,
                        "idx": idx,
                        "n": len(questions),
                        "reason": item.get("reason", ""),
                        "question": q,
                        "answer": answer,
                        "elapsed_ms": elapsed,
                        "ttft_ms": ttft,
                        "fragment": _is_fragment(q),
                        "judge": judge,
                    }
                )
                if answer:
                    prev_q, prev_a = q, answer
                total = (judge or {}).get("total")
                print(f"  [{cid}][{mode}] {idx}/{len(questions)} frag={rows[-1]['fragment']} "
                      f"judge={total} {elapsed}ms | {q[:40]}")

    # ---- 报告 ----
    def _avg(key: str, subset: list[dict]) -> str:
        nums = [float((r["judge"] or {}).get(key)) for r in subset
                if isinstance((r["judge"] or {}).get(key), (int, float))]
        return f"{sum(nums) / len(nums):.1f}" if nums else "n/a"

    old_rows = [r for r in rows if r["mode"] == "old"]
    new_rows = [r for r in rows if r["mode"] == "new"]
    old_frag = [r for r in old_rows if r["fragment"]]
    new_frag = [r for r in new_rows if r["fragment"]]

    lines: list[str] = ["# 对抗性 review · 答题质量侧（成题原文 → 简历 + 真实 prompt → 真实模型）\n"]
    lines.append(
        f"- 用例数 {len(case_ids)}；模型 {model_cfg.name}；简历 resume_history id={args.resume_id}"
        f"（{len(resume_text or '')} 字）；提示词 build_system_prompt(mode=asr_realtime)；"
        f"max_tokens={args.max_tokens}"
    )
    lines.append("- 说明：**问题文本不做任何改写**，就是两条链路真实切出来的结果；旧链路单题多、句子碎，"
                 "新链路单题少、句子完整。评分由同一评审提示词给出（0-10）。\n")

    lines.append("## 汇总\n")
    lines.append("| 指标 | 旧链路（merge buffer） | 新链路（UtteranceAssembler） |")
    lines.append("|---|---|---|")
    lines.append(f"| 成题总数 | {len(old_rows)} | {len(new_rows)} |")
    lines.append(f"| 残句题数（无问号/无诉求动词） | {len(old_frag)} | {len(new_frag)} |")
    lines.append(f"| 评审均分 total | {_avg('total', old_rows)} | {_avg('total', new_rows)} |")
    lines.append(f"| 准确性 | {_avg('accuracy', old_rows)} | {_avg('accuracy', new_rows)} |")
    lines.append(f"| 深度 | {_avg('depth', old_rows)} | {_avg('depth', new_rows)} |")
    lines.append(f"| 结构 | {_avg('structure', old_rows)} | {_avg('structure', new_rows)} |")
    lines.append(f"| 自然度 | {_avg('natural', old_rows)} | {_avg('natural', new_rows)} |")
    lines.append(f"| 平均生成耗时 | {statistics.mean([r['elapsed_ms'] for r in old_rows]) / 1000:.1f}s "
                 f"| {statistics.mean([r['elapsed_ms'] for r in new_rows]) / 1000:.1f}s |" if old_rows and new_rows else "")
    lines.append("")

    lines.append("## 逐题明细\n")
    lines.append("| 用例 | 链路 | # | 完整? | judge | 字数 | 成题原文 |")
    lines.append("|---|---|---|---|---|---|---|")
    for r in rows:
        total = (r["judge"] or {}).get("total")
        lines.append(
            f"| {r['id'][:22]} | {r['mode']} | {r['idx']}/{r['n']} | "
            f"{'✅' if not r['fragment'] else '❌残句'} | {total if total is not None else '—'} | "
            f"{len(r['answer'])} | {r['question'][:46].replace('|', '/')} |"
        )
    lines.append("")

    lines.append("## 抽样明细（含回答原文）\n")
    for cid in case_ids[:6]:
        subset = [r for r in rows if r["id"] == cid]
        if not subset:
            continue
        lines.append(f"### {cid} — {subset[0]['desc']}\n")
        for r in subset:
            total = (r["judge"] or {}).get("total")
            issues = "；".join((r["judge"] or {}).get("issues") or [])[:200]
            lines.append(f"**[{r['mode']}] #{r['idx']}/{r['n']} judge={total}** 成题：{r['question']}\n")
            lines.append(f"> {r['answer'][:500]}{'…' if len(r['answer']) > 500 else ''}\n")
            if issues:
                lines.append(f"- 评审问题：{issues}")
            lines.append("")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n报告 -> {out_path}")
    print("\n".join(lines[9:20]))


if __name__ == "__main__":
    main()
