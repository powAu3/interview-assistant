"""用今天的真实 ASR 段序列回放 UtteranceAssembler，验证调 VAD 静音后会不会拆题。

输入：log/interview.log（2026-11-20 那场，24 题 / 37 段）。
重建：每段发布时刻 - stt_ms = 段结束；再减 raw 秒 = 段起点。

三档配置对比：
  A 基线   silence_tail 1.3 / close_silence 1.2（今天线上）
  B 当前   silence_tail 1.1 / close_silence 1.2（VAD 1.3→1.1，tail 同降）
  C 建议   silence_tail 1.1 / close_silence 1.0（问句闭合也提前 0.2s）

关键关系：VAD 提前 0.2s flush，段尾静音同时少 0.2s，所以
voice_end = 段结束 - tail 在两档之间**完全相同**；差别只有「文本早到 0.2s」
和「close 门槛」。若 close 门槛不放，VAD 省的 0.2s 会被 close_silence 吃掉。

用法：cd backend && python -m scripts.replay_today_utterance
"""

from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from api.assist.utterance import UtteranceAssembler  # noqa: E402

LOG = BACKEND.parent / "log" / "interview.log"

SEG_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}) \|[^|]+\|[^|]+\| "
    r"INTERVIEWER_ASR_SEGMENT path=(\w+) flush_reason=(\w+) .*?raw=([\d.]+)s "
    r"stt=(\d+)ms .*?publish_chars=(\d+)"
)
PUB_RE = re.compile(r"ASR publish='(.*)'$")
Q_RE = re.compile(r"ASR_QUESTION turn=(\d+) .*?statement=(\w+) text='(.*)'$")
TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d{3})?) \|")


class _SilentLogger:
    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    def debug(self, *a, **k):
        pass


def _ts(line: str) -> float | None:
    m = TS_RE.match(line)
    if not m:
        return None
    raw = m.group(1)
    fmt = "%Y-%m-%d %H:%M:%S.%f" if "." in raw else "%Y-%m-%d %H:%M:%S"
    return datetime.strptime(raw, fmt).timestamp()


def load_segments() -> tuple[list[dict], list[str]]:
    segs: list[dict] = []
    online_questions: list[str] = []
    pending: dict | None = None
    for line in LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        m = SEG_RE.search(line)
        if m:
            pending = {
                "t": _ts(line),
                "path": m.group(2),
                "flush": m.group(3),
                "raw": float(m.group(4)),
                "stt_ms": int(m.group(5)),
                "chars": int(m.group(6)),
                "text": "",
            }
            continue
        if pending is not None:
            pub = PUB_RE.search(line)
            if pub:
                pending["text"] = pub.group(1)
                segs.append(pending)
                pending = None
                continue
        q = Q_RE.search(line)
        if q:
            online_questions.append(q.group(3))
    return segs, online_questions


def _make_cfg(tail: float, close: float):
    return SimpleNamespace(
        assist_utterance_join_gap_sec=3.0,
        assist_utterance_split_gap_sec=1.2,
        assist_utterance_close_silence_sec=close,
        assist_utterance_force_silence_sec=3.0,
        assist_utterance_max_voice_sec=30.0,
        assist_utterance_max_parts=6,
        # 回放用：pipeline 的 silence_tail（本脚本自己扣，不传给 assembler）
        _tail=tail,
    )


def replay(segs: list[dict], *, tail: float, close: float, vad_shrink: float) -> list[dict]:
    """回放一组段；返回产出的题目事件（按时间序）。"""
    cfg = _make_cfg(tail, close)
    asm = UtteranceAssembler(logger=_SilentLogger())
    out: list[dict] = []
    water = 0.0
    clock = 0.0
    base_t = segs[0]["t"] if segs else 0.0
    for seg in segs:
        if not seg["text"]:
            continue
        # 段结束时刻：发布时刻 - 转写耗时；VAD 提前 flush 时整体前移
        end = seg["t"] - base_t - seg["stt_ms"] / 1000.0 - vad_shrink
        start = end - max(0.1, seg["raw"] - vad_shrink)
        voice_end = end - tail
        # tick：从上次时钟推进到本段文本到达，每 100ms 评估一次
        t = clock
        while t < end:
            t += 0.1
            ev = asm._maybe_emit(
                cfg, t, water_mono=water, voice_active=False, stt_pending=0
            )
            if ev is not None:
                out.append({"t": t, "reason": ev.reason, "text": ev.text})
        events = asm.push(
            cfg,
            text=seg["text"],
            source="interviewer",
            seg_start_mono=start,
            seg_end_mono=end,
            now_mono=end,
            water_mono=voice_end,
            voice_active=False,
            stt_pending=0,
        )
        for ev in events:
            out.append({"t": end, "reason": ev.reason, "text": ev.text})
        water = voice_end
        clock = end
    # 收尾：再推 4s 让兜底结算
    t = clock
    while t < clock + 4.0:
        t += 0.1
        ev = asm._maybe_emit(
            cfg, t, water_mono=water, voice_active=False, stt_pending=0
        )
        if ev is not None:
            out.append({"t": t, "reason": ev.reason, "text": ev.text})
    return out


def main() -> None:
    segs, online = load_segments()
    print(f"段数={len(segs)}  线上题目={len(online)}")
    paths = {}
    for s in segs:
        paths[s["path"]] = paths.get(s["path"], 0) + 1
    print("路径分布:", paths)
    if segs:
        span = segs[-1]["t"] - segs[0]["t"]
        print(f"时间跨度 {span / 60:.1f} min")

    variants = [
        ("A 基线 tail1.3/close1.2", 1.3, 1.2, 0.0),
        ("B 当前 tail1.1/close1.2", 1.1, 1.2, 0.2),
        ("C 建议 tail1.1/close1.0", 1.1, 1.0, 0.2),
    ]
    results = {}
    for name, tail, close, shrink in variants:
        qs = replay(segs, tail=tail, close=close, vad_shrink=shrink)
        results[name] = qs
        reasons = {}
        for q in qs:
            reasons[q["reason"]] = reasons.get(q["reason"], 0) + 1
        print(f"\n{name}: 成题 {len(qs)}  结算原因 {reasons}")

    base = results["A 基线 tail1.3/close1.2"]
    print("\n=== 与基线逐题比对 ===")
    for name in ("B 当前 tail1.1/close1.2", "C 建议 tail1.1/close1.0"):
        cur = results[name]
        print(f"\n{name}")
        for i in range(max(len(base), len(cur))):
            a = base[i]["text"] if i < len(base) else "(无)"
            b = cur[i]["text"] if i < len(cur) else "(无)"
            mark = "  " if a == b else "≠ "
            if a != b:
                print(f"{mark}#{i + 1} A={a[:60]!r}")
                print(f"      B={b[:60]!r}")
        same = sum(
            1 for i in range(min(len(base), len(cur))) if base[i]["text"] == cur[i]["text"]
        )
        print(f"  逐题相同 {same}/{min(len(base), len(cur))}；成题数 A={len(base)} 本档={len(cur)}")

    # 结算时刻差：这才是「有没有真的快」的度量——
    # 成题边界不变但每题都晚 0.2s，说明 VAD 省的 0.2s 被 close_silence 吃掉了
    print("\n=== 成题时刻相对基线（负数=更早）===")
    for name in ("B 当前 tail1.1/close1.2", "C 建议 tail1.1/close1.0"):
        cur = results[name]
        deltas = [
            cur[i]["t"] - base[i]["t"]
            for i in range(min(len(base), len(cur)))
        ]
        if deltas:
            deltas_sorted = sorted(deltas)
            mid = deltas_sorted[len(deltas_sorted) // 2]
            print(
                f"{name}: 中位 {mid:+.2f}s  最快 {min(deltas):+.2f}s  "
                f"最慢 {max(deltas):+.2f}s  提前的题数 {sum(1 for d in deltas if d < -0.05)}/{len(deltas)}"
            )

    print("\n=== 线上实际题目（供对照）===")
    for i, q in enumerate(online, 1):
        print(f"{i:2d}. {q[:70]}")


if __name__ == "__main__":
    main()
