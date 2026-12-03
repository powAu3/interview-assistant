# -*- coding: utf-8 -*-
"""模拟一场面试：验证单模型并发下的 TTFT 与模型分布。

跑两遍同一批题：
  serial     —— 槽位强制 1，等价于改动前「单模型只能串行」的行为
  concurrent —— 槽位取 max_parallel_answers（配置 3），即改动后的行为

其中第 5、6 题**同秒提交**，模拟面试官连问 / 拆题双发。
所有派发都走真实的 scheduler.claim_next_dispatch / pick_model_index，
健康状态用真实探测结果（内网网关当前不可达，会被标 error）。
"""

import argparse
import collections
import copy
import pathlib
import statistics as st
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]  # backend/
sys.path.insert(0, str(ROOT))

from api.assist import scheduler  # noqa: E402
from api.common.model_health import _probe_basic  # noqa: E402
from core.config import get_config  # noqa: E402
from services.llm.prompts import (  # noqa: E402
    PROMPT_MODE_ASR_REALTIME,
    build_system_prompt,
)
from services.llm.streaming import chat_stream_single_model  # noqa: E402

QUESTIONS = [
    "多线程和多进程有什么区别，各自适合什么场景？",
    "数据库索引为什么用 B+ 树而不是红黑树？",
    "什么情况下索引会失效？",
    "消息队列在系统架构里解决什么问题，代价是什么？",
    "你项目里最棘手的一个问题是什么，怎么定位的？",  # 第 5 题
    "那个问题最后怎么验证修好了？",  # 第 6 题：与第 5 题同秒
    "如果让你设计一个短链服务，你会怎么设计？",
    "你平时怎么保证代码质量？",
]

SAME_SECOND_PAIR = (4, 5)  # 这两题背靠背提交


def probe_health(cfg) -> dict[int, str]:
    state: dict[int, str] = {}
    out: dict[int, bool] = {}

    def probe(i, model):
        try:
            _probe_basic(copy.deepcopy(model))
            out[i] = True
        except Exception:
            out[i] = False

    threads = []
    for i, m in enumerate(cfg.models):
        if not getattr(m, "enabled", True):
            continue
        t = threading.Thread(target=probe, args=(i, m), daemon=True)
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    for i, ok in out.items():
        state[i] = "ok" if ok else "error"
    return state


def run_round(cfg, system, health, slots: int, label: str):
    pending: list[scheduler.PendingTask] = []
    in_flight: dict[int, tuple[int, scheduler.TaskPayload]] = {}
    results: dict[int, dict] = {}
    submit_at: dict[int, float] = {}
    lock = threading.Lock()
    stop = threading.Event()
    seq_counter = [0]

    def pick(task, busy, avoid=None):
        return scheduler.pick_model_index(task, busy, cfg, lambda i: health.get(i), avoid)

    def worker(claim, dispatched_at):
        model = cfg.models[claim.model_idx]
        t0 = time.monotonic()
        first = None
        chars = 0
        err = ""
        try:
            for kind, chunk in chat_stream_single_model(
                model,
                [{"role": "user", "content": claim.task[0]}],
                system_prompt=system,
                override_max_tokens=1200,
            ):
                if kind == "text" and chunk:
                    if first is None:
                        first = time.monotonic() - t0
                    chars += len(chunk)
        except Exception as e:  # 让失败可见，不静默
            err = str(e)[:80]
        with lock:
            in_flight.pop(claim.seq, None)
            results[claim.seq] = dict(
                seq=claim.seq,
                q=claim.task[0],
                model=model.name,
                wait=dispatched_at - submit_at[claim.seq],
                ttft=first,
                total=time.monotonic() - t0,
                chars=chars,
                err=err,
            )

    def dispatch_loop():
        while not stop.is_set():
            with lock:
                step = scheduler.claim_next_dispatch(
                    pending, in_flight, 9999, slots, pick, interrupt_stale_asr=False
                )
            if step.claim is not None:
                threading.Thread(
                    target=worker,
                    args=(step.claim, time.monotonic()),
                    daemon=True,
                ).start()
            else:
                time.sleep(0.02)

    disp = threading.Thread(target=dispatch_loop, daemon=True)
    disp.start()

    t_round = time.monotonic()
    for idx, q in enumerate(QUESTIONS):
        if idx not in SAME_SECOND_PAIR or idx == SAME_SECOND_PAIR[0]:
            if idx != 0:
                time.sleep(4.0)
        task: scheduler.TaskPayload = (
            q,
            None,
            False,
            "conversation_mic",
            {"origin": "asr", "asr_turn_id": idx + 1},
        )
        with lock:
            seq = seq_counter[0]
            seq_counter[0] += 1
            submit_at[seq] = time.monotonic()
            pending.append((task, seq, 1))

    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        with lock:
            if not pending and not in_flight:
                break
        time.sleep(0.05)
    stop.set()
    time.sleep(0.1)

    rows = [results[k] for k in sorted(results)]
    print(f"\n{'='*84}\n[{label}]  槽位={slots}  总墙钟 {time.monotonic()-t_round:.1f}s\n")
    print(f"{'#':>2s} {'模型':<16s} {'派发等待':>9s} {'首字':>7s} {'全文':>7s} {'字数':>5s}  题干")
    for r in rows:
        ttft = f"{r['ttft']:.2f}s" if r["ttft"] else "  —"
        print(
            f"{r['seq']:2d} {r['model']:<16s} {r['wait']:9.2f}s {ttft:>7s} "
            f"{r['total']:7.2f}s {r['chars']:5d}  {r['q'][:26]}"
            + (f"  !! {r['err']}" if r["err"] else "")
        )

    ok = [r for r in rows if not r["err"]]
    waits = [r["wait"] for r in ok]
    ttfts = [r["ttft"] for r in ok if r["ttft"]]
    print(
        f"\n模型分布: {dict(collections.Counter(r['model'] for r in ok))}"
        f"   失败 {len(rows)-len(ok)}"
    )
    if waits:
        print(
            f"派发等待: 中位 {st.median(waits):.2f}s  max {max(waits):.2f}s"
            f"   TTFT: 中位 {st.median(ttfts):.2f}s  max {max(ttfts):.2f}s"
        )
    pair = [r for r in ok if r["seq"] in SAME_SECOND_PAIR]
    if len(pair) == 2:
        print(
            f"同秒双题: 首字 {pair[0]['ttft']:.2f}s / {pair[1]['ttft']:.2f}s"
            f"   等待 {pair[0]['wait']:.2f}s / {pair[1]['wait']:.2f}s"
        )
    return rows


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-name", default="ds")
    ap.add_argument("--skip-probe", action="store_true", help="跳过真实探测，直接用 ok")
    args = ap.parse_args()

    cfg = get_config()
    cfg.answer_style_v2 = True
    system = build_system_prompt(mode=PROMPT_MODE_ASR_REALTIME)
    model = next(m for m in cfg.models if m.name == args.model_name)
    print(f"答题模型: {model.name}/{model.model}  system={len(system)} 字")

    if args.skip_probe:
        health = {i: "ok" for i, m in enumerate(cfg.models) if getattr(m, "enabled", True)}
    else:
        print("探测模型健康（内网网关会超时 10s）...")
        health = probe_health(cfg)
    print(f"健康状态: {health}")

    caps = max(1, int(getattr(cfg, "max_parallel_answers", 3) or 1))
    serial = run_round(cfg, system, health, 1, "改动前：单模型串行")
    conc = run_round(cfg, system, health, caps, f"改动后：单模型并发（槽位 {caps}）")

    def summarize(rows, name):
        ok = [r for r in rows if not r["err"]]
        pair = [r for r in ok if r["seq"] in SAME_SECOND_PAIR]
        second = pair[1] if len(pair) == 2 else None
        return (
            name,
            st.median([r["wait"] for r in ok]),
            max(r["wait"] for r in ok),
            second["wait"] + second["ttft"] if second else float("nan"),
            len(ok),
            dict(collections.Counter(r["model"] for r in ok)),
        )

    print(f"\n{'='*84}\n对比汇总\n")
    print(f"{'模式':<22s}{'派发等待中位':>14s}{'最大等待':>10s}{'双题第二题感知':>16s}{'成功':>6s}  模型分布")
    for name, med, mx, perc, n, dist in (
        summarize(serial, "改动前（串行）"),
        summarize(conc, "改动后（并发）"),
    ):
        print(f"{name:<22s}{med:12.2f}s{mx:9.2f}s{perc:14.2f}s{n:5d}  {dist}")


if __name__ == "__main__":
    main()
