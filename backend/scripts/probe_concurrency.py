# -*- coding: utf-8 -*-
"""实测：同一模型并发两个流式请求，首字会不会互相拖慢。

对照组：
  A. 串行：先跑完第一题再发第二题 —— 现在「忙就跳过」退化成槽位 1 时的行为
  B. 并发：两个请求同时发出 —— 改完之后的行为

预热一次建立前缀缓存，避免第一发的 cache miss 污染对比。
"""

import pathlib
import statistics as st
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]  # backend/
sys.path.insert(0, str(ROOT))

from core.config import get_config  # noqa: E402
from services.llm.prompts import (  # noqa: E402
    PROMPT_MODE_ASR_REALTIME,
    build_system_prompt,
)
from services.llm.streaming import chat_stream_single_model  # noqa: E402

QUESTIONS = [
    "多线程和多进程有什么区别，各自适合什么场景？",
    "消息队列在系统架构里解决什么问题，代价是什么？",
]


def run_one(model, system, q):
    t0 = time.monotonic()
    first = None
    chars = 0
    for kind, chunk in chat_stream_single_model(
        model,
        [{"role": "user", "content": q}],
        system_prompt=system,
        override_max_tokens=2000,
    ):
        if kind == "text" and chunk:
            if first is None:
                first = time.monotonic() - t0
            chars += len(chunk)
    return {
        "first": first or 0.0,
        "total": time.monotonic() - t0,
        "chars": chars,
    }


def main():
    cfg = get_config()
    cfg.answer_style_v2 = True
    system = build_system_prompt(mode=PROMPT_MODE_ASR_REALTIME)
    model = next(m for m in cfg.models if m.name == "ds")
    print(f"model={model.name}/{model.model}  system={len(system)} 字\n")

    print("[预热] 建立前缀缓存 ...")
    warm = run_one(model, system, "用一句话说明什么是线程池。")
    print(f"  首字 {warm['first']:.2f}s  {warm['chars']} 字\n")

    print("[A] 串行（现在的行为：第二题等第一题流完）")
    serial = []
    for i in range(2):
        a = run_one(model, system, QUESTIONS[0])
        b = run_one(model, system, QUESTIONS[1])
        serial.append((a, b))
        print(
            f"  第{i+1}轮  题1 首字 {a['first']:.2f}s / 全文 {a['total']:.2f}s"
            f"    题2 首字 {b['first']:.2f}s / 全文 {b['total']:.2f}s"
        )
    # 用户感知：第二题从「发出」到「看到首字」= 题1 全文 + 题2 首字
    serial_wait = [
        x[0]["total"] + x[1]["first"] for x in serial
    ]
    print(f"  → 第二题的感知等待 中位 {st.median(serial_wait):.2f}s\n")

    print("[B] 并发（改完之后：两题同时发）")
    concurrent = []
    for i in range(2):
        out = {}

        def worker(key, q, sink=out):
            sink[key] = run_one(model, system, q)

        t1 = threading.Thread(target=worker, args=("a", QUESTIONS[0]))
        t2 = threading.Thread(target=worker, args=("b", QUESTIONS[1]))
        t0 = time.monotonic()
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        a, b = out["a"], out["b"]
        concurrent.append((a, b))
        print(
            f"  第{i+1}轮  题1 首字 {a['first']:.2f}s / 全文 {a['total']:.2f}s"
            f"    题2 首字 {b['first']:.2f}s / 全文 {b['total']:.2f}s"
            f"  (墙钟 {time.monotonic()-t0:.2f}s)"
        )
    concurrent_wait = [x[1]["first"] for x in concurrent]
    print(f"  → 第二题的感知等待 中位 {st.median(concurrent_wait):.2f}s\n")

    print("=" * 62)
    print(f"{'':14s}{'题1首字':>10s}{'题2首字':>10s}{'第二题感知':>12s}")
    print(
        f"{'串行':14s}{st.median([x[0]['first'] for x in serial]):9.2f}s"
        f"{st.median([x[1]['first'] for x in serial]):9.2f}s"
        f"{st.median(serial_wait):11.2f}s"
    )
    print(
        f"{'并发':14s}{st.median([x[0]['first'] for x in concurrent]):9.2f}s"
        f"{st.median([x[1]['first'] for x in concurrent]):9.2f}s"
        f"{st.median(concurrent_wait):11.2f}s"
    )


if __name__ == "__main__":
    main()
