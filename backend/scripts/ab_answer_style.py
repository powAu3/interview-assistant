"""回答风格 A/B：拿真实面试日志里的原题，用同一模型重跑，量化「AI 感」有没有降下来。

为什么用它而不是主观感觉：
- 库里 question_records 存着两场真实面试的原题 + 当时生成的答案，baseline 零成本；
- 「AI 感」可以落到可数的指标上：小标题数量、模板标题命中、套话命中、篇幅、并列项数量；
- 改 prompt 后同一批题重跑，指标直接对比，不看个人口味。

指标口径：
    chars        正文长度（去空白）
    headings     `##` 小标题数量（真实口述答案应该是 0-1）
    banned       命中模板标题词（直接回答/核心区别/工程落地/可能被追问的点 …）
    cliche       命中套话（总结一下/整体来看/要看具体场景/客观说 …）
    bullets      行首编号或项目符号条数（超过 3 条说明在罗列）

用法：
    cd backend && python -m scripts.ab_answer_style --day 2026-11-09 --from 15:51 --to 16:06
    cd backend && python -m scripts.ab_answer_style --day 2026-11-04 --from 14:02 --to 14:15 --max 8
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
import sqlite3
import statistics
import sys
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from scripts.adv_answer_replay import (  # noqa: E402
    _build_user_text,
    _generate,
    _load_resume_text,
)

KB_DB = BACKEND_DIR / "data" / "knowledge.db"
TZ = ZoneInfo("Asia/Shanghai")

BANNED_HEADINGS = (
    "直接回答", "直接答案", "核心区别", "核心答案", "工程落地", "落地与取舍",
    "风险边界", "适用边界", "掌握程度", "可能被追问的点", "想确认的点",
    "总结", "小结", "先说结论", "一句话结论",
)
CLICHE = (
    "总结一下", "整体来看", "这也说明", "说到底是", "要看具体场景",
    "需要结合业务", "没有银弹", "取决于具体实现", "工程落地要注意",
    "综上所述", "由此可见", "值得注意的是", "客观说", "坦白说",
    "换句话说", "从架构层面", "这块比较考验",
)
# ASR 噪声题（设备抽风、压测串）：重放它们没有意义
NOISE_RE = re.compile(r"^[\sa-zA-Z]{0,6}$|the the|一一一|LAAEE|II一零")


def _metrics(text: str) -> dict[str, Any]:
    body = (text or "").strip()
    heads = re.findall(r"(?m)^\s{0,3}#{2,4}\s+(.+?)\s*$", body)
    headings = len(heads)
    banned = sum(1 for h in heads if any(w in h for w in BANNED_HEADINGS))
    cliche = sum(1 for w in CLICHE if w in body)
    bullets = len(re.findall(r"(?m)^\s*(?:\d+[.)、]|[-*+])\s+", body))
    return {
        "chars": len(re.sub(r"\s", "", body)),
        "headings": headings,
        "banned": banned,
        "cliche": cliche,
        "bullets": bullets,
    }


def _load_records(day: str, t_from: str, t_to: str) -> list[dict[str, Any]]:
    a = int(dt.datetime.strptime(f"{day} {t_from}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp())
    b = int(dt.datetime.strptime(f"{day} {t_to}", "%Y-%m-%d %H:%M").replace(tzinfo=TZ).timestamp())
    conn = sqlite3.connect(f"file:{KB_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT question, answer, created_at FROM question_records "
        "WHERE created_at>=? AND created_at<? ORDER BY created_at",
        (a, b),
    ).fetchall()
    conn.close()
    out: list[dict[str, Any]] = []
    for r in rows:
        q = (r["question"] or "").strip()
        ans = (r["answer"] or "").strip()
        if not q or not ans or len(q) < 4 or NOISE_RE.search(q) or q.startswith("以下内容来自同一轮"):
            continue
        out.append(
            {
                "question": q,
                "baseline": ans,
                "at": dt.datetime.fromtimestamp(r["created_at"], TZ).strftime("%H:%M:%S"),
            }
        )
    return out


def _pick_model(name: str):
    from core.config import get_config

    cfg = get_config()
    models = [m for m in cfg.models if (m.api_key or "").strip()]
    if name:
        hit = [m for m in models if m.name == name]
        if hit:
            return hit[0]
    enabled = [m for m in models if m.enabled]
    return enabled[0] if enabled else models[0]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--day", default="2026-11-09")
    parser.add_argument("--from", dest="t_from", default="15:00")
    parser.add_argument("--to", dest="t_to", default="16:10")
    parser.add_argument("--max", type=int, default=14)
    parser.add_argument("--only", default="", help="逗号分隔关键词，只重放命中的题")
    parser.add_argument("--model-name", default="ds")
    parser.add_argument("--resume-id", type=int, default=4)
    parser.add_argument("--max-tokens", type=int, default=1600)
    parser.add_argument("--out", default=str(BACKEND_DIR.parent / "log" / "ab_answer_style.md"))
    args = parser.parse_args()

    records = _load_records(args.day, args.t_from, args.t_to)
    only = tuple(k.strip() for k in args.only.split(",") if k.strip())
    if only:
        records = [r for r in records if any(k in r["question"] for k in only)]
    records = records[: args.max]
    if not records:
        print("没有可重放的题")
        return 1

    model = _pick_model(args.model_name)
    resume_text = _load_resume_text(args.resume_id)
    print(f"模型 {model.name} / {model.model}，简历 id={args.resume_id}，重放 {len(records)} 题")

    for r in records:
        new, total_ms, first_ms = _generate(
            model, r["question"], resume_text, None, None, args.max_tokens
        )
        r["new"] = new
        r["ms"] = total_ms
        r["first_ms"] = first_ms
        r["mb"] = _metrics(r["baseline"])
        r["mn"] = _metrics(new)
        print(
            f'  {r["at"]} {r["question"][:26]:<28} 字数 {r["mb"]["chars"]:>4}->{r["mn"]["chars"]:<4} '
            f'标题 {r["mb"]["headings"]}->{r["mn"]["headings"]} '
            f'套话 {r["mb"]["cliche"]}->{r["mn"]["cliche"]}'
        )

    def _avg(key: str, which: str) -> float:
        return round(statistics.mean(r[which][key] for r in records), 1)

    lines = [
        f'# 回答风格 A/B（{args.day} {args.t_from}-{args.t_to}，模型 {model.name}）',
        "",
        "同一批真实面试原题：`baseline` 是当时线上生成的答案，`new` 是改 prompt 后重跑。",
        "",
        "| 指标 | baseline | new |",
        "| --- | --- | --- |",
        f'| 平均字数 | {_avg("chars", "mb")} | {_avg("chars", "mn")} |',
        f'| 平均 `##` 小标题 | {_avg("headings", "mb")} | {_avg("headings", "mn")} |',
        f'| 命中模板标题 | {_avg("banned", "mb")} | {_avg("banned", "mn")} |',
        f'| 命中套话 | {_avg("cliche", "mb")} | {_avg("cliche", "mn")} |',
        f'| 平均并列条数 | {_avg("bullets", "mb")} | {_avg("bullets", "mn")} |',
        "",
    ]
    for i, r in enumerate(records, 1):
        lines += [
            f'## {i}. [{r["at"]}] {r["question"]}',
            "",
            f'**baseline**（{r["mb"]["chars"]} 字 / {r["mb"]["headings"]} 标题 / 套话 {r["mb"]["cliche"]}）',
            "",
            r["baseline"],
            "",
            f'**new**（{r["mn"]["chars"]} 字 / {r["mn"]["headings"]} 标题 / 套话 {r["mn"]["cliche"]}，'
            f'首 token {r["first_ms"]}ms）',
            "",
            r["new"],
            "",
            "---",
            "",
        ]
    Path(args.out).write_text("\n".join(lines), encoding="utf-8")
    print(f"\n-> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
