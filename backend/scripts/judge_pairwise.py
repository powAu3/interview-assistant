"""对 replay_quality.py 产出的 A/B 两份答案做盲测打分。

用法:
    python backend/scripts/judge_pairwise.py --in log/replay_full_v2.json --md-out log/judge_v2.md

要点:
- 同一题内随机交换 A/B 位置，避免位置偏好；
- 四个维度各给 1-10 分，另给一个 winner（A/B/tie）；
- 不告诉裁判哪份是新版，输出后再还原映射。
"""

from __future__ import annotations

import argparse
import json
import pathlib
import random
import re
import sys
from concurrent.futures import ThreadPoolExecutor

BACKEND = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from core.config import get_config  # noqa: E402
from services.llm.streaming import chat_stream_single_model  # noqa: E402

SYS = (
    "你是资深技术面试官，正在比较同一道面试题的两位候选人的口头回答。"
    "只评回答本身，不看是谁写的。严格、不客气、不追求两边打平。"
)

TPL = """面试题：{q}

回答 A：
{a}

回答 B：
{b}

按下面四项各打 1-10 分（10 最好），只输出 JSON：
- logic: 有没有推理链（因为什么→所以必须付什么代价→何时失效），而不是并列罗列要点
- answer: 有没有真正回答题干问的那一层（问原理就讲机制，问职责就讲边界）
- spoken: 能不能直接照着念出口（句子短、不书面、不口播枚举、术语能读出来）
- trust: 听起来像真做过/真懂，而不是背模板

再给 winner：更想听哪一位继续讲下去，只能是 "A" / "B" / "tie"。
只输出 JSON：{{"logic_a":n,"logic_b":n,"answer_a":n,"answer_b":n,"spoken_a":n,"spoken_b":n,"trust_a":n,"trust_b":n,"winner":"A","why":"一句话"}}"""


def pick_model(cfg, name: str):
    for m in cfg.models:
        if m.name == name:
            return m
    raise SystemExit(f"config.json 里没有 name={name} 的模型")


def ask(model_cfg, prompt: str) -> dict:
    buf = []
    for kind, chunk in chat_stream_single_model(
        model_cfg,
        [{"role": "user", "content": prompt}],
        system_prompt=SYS,
        override_max_tokens=700,
    ):
        if kind == "text":
            buf.append(chunk)
    text = "".join(buf)
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {"error": text[:200]}
    try:
        return json.loads(m.group(0))
    except Exception:
        return {"error": text[:200]}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--in", dest="inp", default="log/replay_full_v2.json")
    ap.add_argument("--model-name", default="ds")
    ap.add_argument("--md-out", default="log/judge_v2.md")
    ap.add_argument("--json-out", default="log/judge_v2.json")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()

    data = json.load(open(args.inp, encoding="utf-8"))
    cfg = get_config()
    model_cfg = pick_model(cfg, args.model_name)
    rng = random.Random(args.seed)

    jobs = []
    for r in data["results"]:
        swap = rng.random() < 0.5
        a, b = (r["v2"], r["baseline"]) if swap else (r["baseline"], r["v2"])
        jobs.append((r, swap, a, b))

    def run(job):
        r, swap, a, b = job
        out = ask(model_cfg, TPL.format(q=r["q"][:300], a=a[:2600], b=b[:2600]))
        out["_id"] = r["id"]
        out["_swap"] = swap
        return out

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        results = list(ex.map(run, jobs))

    dims = ("logic", "answer", "spoken", "trust")
    agg = {d: {"v2": [], "base": []} for d in dims}
    win = {"v2": 0, "base": 0, "tie": 0}
    rows = []
    for o in results:
        if "error" in o:
            rows.append((o["_id"], "ERR", o["error"][:40]))
            continue
        swap = o["_swap"]
        # swap=True 表示 A 位是新版 v2：判分时按此还原
        for d in dims:
            va, vb = o.get(f"{d}_a"), o.get(f"{d}_b")
            if va is None or vb is None:
                continue
            agg[d]["v2"].append(va if swap else vb)
            agg[d]["base"].append(vb if swap else va)
        w = o.get("winner", "tie")
        if w == "tie":
            win["tie"] += 1
            who = "tie"
        elif (w == "A") == swap:
            win["v2"] += 1
            who = "v2"
        else:
            win["base"] += 1
            who = "base"
        rows.append((o["_id"], who, o.get("why", "")[:40]))

    lines = ["# 盲测对比（v2 vs 基线，A/B 位置随机）", "", "| 维度 | v2 | 基线 | 差 |", "|---|---|---|---|"]
    for d in dims:
        a, b = agg[d]["v2"], agg[d]["base"]
        if not a:
            continue
        ma, mb = sum(a) / len(a), sum(b) / len(b)
        lines.append(f"| {d} | {ma:.2f} | {mb:.2f} | {ma - mb:+.2f} |")
    n = win["v2"] + win["base"] + win["tie"]
    lines += [
        "",
        f"胜负：v2 **{win['v2']}** / 基线 **{win['base']}** / 平 **{win['tie']}**（共 {n} 题）",
        "",
        "| id | 结果 | 理由 |",
        "|---|---|---|",
    ]
    for i, w, why in rows:
        tag = {"ERR": "ERR"}.get(w, "")
        if not tag and w != "tie":
            tag = "v2" if w == "v2" else "base"
        lines.append(f"| {i} | {w} | {why} |")
    md = "\n".join(lines) + "\n"
    pathlib.Path(args.md_out).write_text(md, encoding="utf-8")
    json.dump({"agg": {d: {k: (sum(v) / len(v) if v else None) for k, v in agg[d].items()} for d in dims},
               "win": win, "rows": results}, open(args.json_out, "w", encoding="utf-8"),
              ensure_ascii=False, indent=1)
    print(md)


if __name__ == "__main__":
    main()
