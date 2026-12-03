"""用今天（2026-11-20）那场的真实题目重跑生成，看质量有没有变。

输入：log/interview.log 里的 ANSWER_START / ANSWER_DONE（题目、线上字数、线上首 token）。
做法：按线上顺序逐题生成，把新答案按顺序塞进 history（模拟线上递增上下文），
      每题记录字数、首 token、免责句、AI 腔、重复句、信息密度。

口径与 bench_jd_regression 一致（prompt mode = asr_realtime，max_tokens 取生产值），
只差「不带简历 / 不带 JD」——所以字数只作趋势参考，硬指标看免责、编造、重复。

用法：
    cd backend && python -m scripts.replay_today_quality
    cd backend && python -m scripts.replay_today_quality --limit 8
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from core.config import get_config  # noqa: E402
from services.llm.prompts import build_system_prompt  # noqa: E402
from services.llm.streaming import chat_stream_single_model  # noqa: E402

sys.path.insert(0, str(BACKEND))
from scripts.bench_jd_regression import (  # noqa: E402
    _DISCLAIMER_RES,
    _HEADING_RE,
    _dup_pairs,
    _info_per_100,
    AI_TONE,
)

LOG = BACKEND.parent / "log" / "interview.log"
OUT = BACKEND.parent / "log" / "replay_today_quality_2026-11-20.md"

START_RE = re.compile(r"^(\S+ \S+) \|.*ANSWER_START id=(\S+) model=(\S+) source=(\S+) followup=(\w+) q='(.*)'$")
DONE_RE = re.compile(r"ANSWER_DONE id=(\S+) model=\S+ first_token=(\d+)ms total=(\d+)ms answer_len=(\d+)")

# 寒暄/确认类不参与质量评估（「还在吗」「拜拜」）
_SKIP = ("还在吗", "拜拜", "可以听到吗", "先到这里")


def load_questions() -> list[dict]:
    items: dict[str, dict] = {}
    order: list[str] = []
    for line in LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        m = START_RE.search(line)
        if m:
            qid = m.group(2)
            if qid not in items:
                items[qid] = {
                    "id": qid,
                    "source": m.group(4),
                    "followup": m.group(5) == "True",
                    "q": m.group(6),
                }
                order.append(qid)
            continue
        d = DONE_RE.search(line)
        if d:
            it = items.get(d.group(1))
            if it is not None:
                it["online_ttft"] = int(d.group(2))
                it["online_total"] = int(d.group(3))
                it["online_len"] = int(d.group(4))
    return [
        items[q]
        for q in order
        if any(k in items[q]["q"] for k in ("吗", "呢", "什么", "怎么", "哪些", "如何", "为什么", "介绍", "说一下", "区别", "多少", "有没有", "？", "?"))
        and not any(s in items[q]["q"] for s in _SKIP)
    ]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    cfg = get_config()
    model = cfg.get_active_model()
    max_tokens = int(getattr(cfg, "assist_realtime_max_tokens", 3200) or 3200)
    print(f"model={model.name} max_tokens={max_tokens}")

    questions = load_questions()
    if args.limit:
        questions = questions[: args.limit]
    print(f"题目 {len(questions)} 道\n")

    prompt = build_system_prompt(mode="asr_realtime")
    print(f"system prompt {len(prompt)} 字\n")

    messages: list[dict] = []
    rows: list[dict] = []
    for i, it in enumerate(questions, 1):
        chunks: list[str] = []
        ttft = -1
        t0 = time.monotonic()
        messages.append({"role": "user", "content": it["q"]})
        try:
            for kind, text in chat_stream_single_model(
                model, messages, system_prompt=prompt, override_max_tokens=max_tokens
            ):
                if kind == "text":
                    if ttft < 0:
                        ttft = int((time.monotonic() - t0) * 1000)
                    chunks.append(text)
        except Exception as exc:  # noqa: BLE001
            print(f"#{i} 生成失败: {exc}")
            messages.pop()
            continue
        answer = "".join(chunks).strip()
        messages.append({"role": "assistant", "content": answer})
        chars = len(re.sub(r"\s", "", answer))
        disc = [m.group(0) for r in _DISCLAIMER_RES for m in [r.search(answer)] if m]
        ai = [w for w in AI_TONE if w in answer]
        row = {
            "i": i,
            "q": it["q"],
            "online_len": it.get("online_len", 0),
            "online_ttft": it.get("online_ttft", 0),
            "chars": chars,
            "ttft": ttft,
            "heads": len(_HEADING_RE.findall(answer)),
            "disc": disc,
            "ai": ai,
            "dup": _dup_pairs(answer),
            "info": _info_per_100(answer, chars),
            "answer": answer,
        }
        rows.append(row)
        print(
            f"#{i:02d} {chars:4d}字(线上{row['online_len']:4d}) 首tok={ttft:4d}ms "
            f"小标题={row['heads']} 免责={len(disc)} 重复={row['dup']} 信息/百字={row['info']} "
            f"q={it['q'][:28]}"
        )

    if not rows:
        print("没有产出，检查日志或模型配置")
        return

    med = sorted(r["chars"] for r in rows)[len(rows) // 2]
    tts = sorted(r["ttft"] for r in rows)
    lines = [
        "# 2026-11-20 题目质量重跑（改 STT 之后）",
        "",
        f"- 模型 {model.name}，max_tokens={max_tokens}，prompt mode=asr_realtime，无简历/无 JD",
        f"- 题数 {len(rows)}，字数中位 {med}（线上同题中位 "
        f"{sorted(r['online_len'] for r in rows)[len(rows) // 2]}）",
        f"- 首 token 中位 {tts[len(tts) // 2]}ms",
        f"- 免责句合计 {sum(len(r['disc']) for r in rows)} 处，"
        f"重复句合计 {sum(r['dup'] for r in rows)} 处，"
        f"含小标题 {sum(1 for r in rows if r['heads'])} 题",
        "",
        "| # | 字数 | 线上 | 首tok | 小标题 | 免责 | 重复 | 信息/百字 | 题目 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['i']} | {r['chars']} | {r['online_len']} | {r['ttft']} | {r['heads']} | "
            f"{'、'.join(r['disc']) or '-'} | {r['dup']} | {r['info']} | {r['q'][:40]} |"
        )
    lines.append("\n## 全文\n")
    for r in rows:
        lines.append(f"### {r['i']}. {r['q']}\n\n{r['answer']}\n")
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n写到 {OUT}")


if __name__ == "__main__":
    main()
