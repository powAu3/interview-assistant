"""用真实日志回放「说话结束 → 首 token」的端到端延迟（新链路）。

日志里没有音频，但每条 VAD 段都带三类真实数据：
- `INTERVIEWER_SEGMENT_EMITTED audio_sec`：段长（含 0.8s 尾部静音），日志时间即 VAD 判定说完的时刻；
- `INTERVIEWER_ASR_SEGMENT queue_delay_ms= stt=ms`：排队 + 转写耗时（毫秒级，精确）；
- `ASR publish='...'`：该段转写文本；
- `ANSWER_DONE first_token=ms`：当时那条答案的真实 LLM 首 token 延迟。

据此还原语音时间轴，让 UtteranceAssembler 按真实 publish 时刻推进，
得到「语音结束 → 成题（分发）」这一段；再叠上同一时刻实测的 LLM 首 token，
就是端到端「说完 → 首 token」。

用法：
    python -m scripts.replay_latency_check
    python -m scripts.replay_latency_check --start "2026-11-09 15:50:00" --end "2026-11-09 16:10:00"
    python -m scripts.replay_latency_check --live-llm 4      # 额外现测 N 条首 token，校验供应商漂移
"""

from __future__ import annotations

import argparse
import bisect
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

from api.assist.utterance import UtteranceAssembler  # noqa: E402

DEFAULT_LOG = ROOT / "log" / "interview.log"
DEFAULT_START = "2026-11-09 15:50:00"
DEFAULT_END = "2026-11-09 16:10:00"

# 时间戳的毫秒位是可选的：新格式 `... 15:00:06.510 | INFO  |`，旧日志只有秒
LINE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d{3})?) \| [A-Z]+ +\| \w+ +\| (.*)$"
)
SEG_RE = re.compile(r"INTERVIEWER_SEGMENT_EMITTED flush_reason=(\w+) audio_sec=([\d.]+)")
ASR_RE = re.compile(
    r"INTERVIEWER_ASR_SEGMENT flush_reason=(\w+) queue_delay_ms=(\d+) raw=[\d.]+s "
    r"stt=(\d+)ms ratio=[\d.]+ publish_chars=(\d+)"
)
PUB_RE = re.compile(r"ASR publish='(.*)'$")
Q_RE = re.compile(r"ASR_QUESTION turn=(\d+) .*text='(.*)'$")
ANS_START_RE = re.compile(r"ANSWER_START id=(\S+)")
ANS_DONE_RE = re.compile(r"ANSWER_DONE id=(\S+) .*first_token=(\d+)ms")
TICK_SEC = 0.05


class _Logger:
    def info(self, *args, **kwargs):
        pass

    # assembler 的 tick 兜底路径会打 warning（STT 卡住让路超上限时），
    # 回放日志里也会出现这些行，stub 必须能吃掉
    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


@dataclass
class Seg:
    emit_ts: float
    audio_sec: float
    flush_reason: str = "silence"
    queue_ms: float | None = None
    stt_ms: float | None = None
    publish_chars: int | None = None
    text: str = ""
    voice_start: float = 0.0
    voice_end: float = 0.0
    publish_ts: float = 0.0
    order: int = 0


@dataclass
class OldQuestion:
    ts: float
    turn: int
    text: str
    answer_start_ts: float | None = None
    first_token_ms: float | None = None
    seg: Seg | None = None


@dataclass
class NewQuestion:
    emit_ts: float
    text: str
    reason: str
    parts: list[str]
    voice_end: float
    voice_start: float
    last_pub_ts: float
    old: OldQuestion | None = None


# 解析顺序：带毫秒优先，再退回秒级（strptime 遇到多余的 .510 会直接 ValueError）
_TS_FORMATS = ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S")


def _ts(text: str) -> float:
    """兼容秒级 / 毫秒级日志时间戳。"""
    last_err: Exception | None = None
    for fmt in _TS_FORMATS:
        try:
            return datetime.strptime(text, fmt).timestamp()
        except ValueError as exc:
            last_err = exc
    raise ValueError(f"无法解析时间戳: {text!r}") from last_err


def _load_cfg() -> SimpleNamespace:
    """只读真实配置：本机可能有正在跑的面试实例，绝不写回。"""
    path = BACKEND / "config.json"
    data = {}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    return SimpleNamespace(
        silence_duration=float(data.get("silence_duration", 0.8) or 0.8),
        assist_utterance_join_gap_sec=float(data.get("assist_utterance_join_gap_sec", 2.0) or 2.0),
        assist_utterance_close_silence_sec=float(data.get("assist_utterance_close_silence_sec", 1.2) or 1.2),
        assist_utterance_force_silence_sec=float(data.get("assist_utterance_force_silence_sec", 3.0) or 3.0),
        assist_utterance_max_voice_sec=float(data.get("assist_utterance_max_voice_sec", 30.0) or 30.0),
        assist_utterance_max_parts=int(data.get("assist_utterance_max_parts", 6) or 6),
    )


def parse_log(path: Path, start: str, end: str) -> tuple[list[Seg], list[OldQuestion]]:
    cfg = _load_cfg()
    pending_emit: list[Seg] = []      # 已产出、还没写 ASR_SEGMENT 的段（FIFO）
    pending_text: list[Seg] = []      # 已转写、还没写 publish 文本的段（FIFO）
    segs: list[Seg] = []
    old_questions: list[OldQuestion] = []
    answer_by_id: dict[str, OldQuestion] = {}
    order = 0

    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = LINE_RE.match(line)
        if not m:
            continue
        stamp, body = m.group(1), m.group(2)
        # --start/--end 是秒级参数，按秒比较，避免 `15:00:06.510` 被字符串比较挤出右边界
        if not (start <= stamp[:19] <= end):
            continue
        ts = _ts(stamp)

        seg_m = SEG_RE.search(body)
        if seg_m:
            order += 1
            audio_sec = float(seg_m.group(2))
            voice_end = ts - cfg.silence_duration
            seg = Seg(
                emit_ts=ts,
                audio_sec=audio_sec,
                flush_reason=seg_m.group(1),
                voice_start=voice_end - audio_sec,
                voice_end=voice_end,
                order=order,
            )
            segs.append(seg)
            pending_emit.append(seg)
            continue

        asr_m = ASR_RE.search(body)
        if asr_m:
            if pending_emit:
                seg = pending_emit.pop(0)
                seg.queue_ms = float(asr_m.group(2))
                seg.stt_ms = float(asr_m.group(3))
                seg.publish_chars = int(asr_m.group(4))
                seg.publish_ts = seg.voice_end + cfg.silence_duration + (seg.queue_ms + seg.stt_ms) / 1000.0
                if seg.publish_chars > 0:
                    pending_text.append(seg)
            continue

        pub_m = PUB_RE.search(body)
        if pub_m:
            if pending_text:
                seg = pending_text.pop(0)
                seg.text = pub_m.group(1).replace("\\'", "'").strip()
            continue

        q_m = Q_RE.search(body)
        if q_m:
            old_questions.append(
                OldQuestion(ts=ts, turn=int(q_m.group(1)), text=q_m.group(2).replace("\\'", "'"))
            )
            continue

        start_m = ANS_START_RE.search(body)
        if start_m:
            if old_questions:
                last = old_questions[-1]
                if last.answer_start_ts is None:
                    last.answer_start_ts = ts
                    answer_by_id[start_m.group(1)] = last
            continue

        done_m = ANS_DONE_RE.search(body)
        if done_m:
            q = answer_by_id.get(done_m.group(1))
            if q is not None:
                q.first_token_ms = float(done_m.group(2))
            continue

    # 旧链路：把每个问题落到触发它的那一段上（取发布时刻不晚于问题时刻的最后一个段）
    published = [s for s in segs if s.publish_ts > 0]
    pub_times = [s.publish_ts for s in published]
    for q in old_questions:
        idx = bisect.bisect_right(pub_times, q.ts + 0.9) - 1
        if idx >= 0:
            q.seg = published[idx]
    return segs, old_questions


class _Timeline:
    """语音时间轴：给任意时刻求「采集侧已知的语音结束时刻」和「是否还在说话」。"""

    def __init__(self, segs: list[Seg]):
        self._segs = sorted(segs, key=lambda s: s.voice_start)
        self._ends = [s.voice_end for s in self._segs]

    def water(self, now: float) -> float:
        # 采集侧已知的语音结束时刻：所有已经收完的段的语音终点里的最大值。
        # （段之间允许 rollover 重叠，不能只取「起点最小的前缀」）
        w = max((e for e in self._ends if e <= now), default=0.0)
        for s in self._segs:
            if s.voice_start > now:
                break
            if s.voice_start <= now <= s.voice_end:
                return max(w, now)
        return w

    def speaking(self, now: float) -> bool:
        for s in self._segs:
            if s.voice_start > now:
                break
            if s.voice_start <= now <= s.voice_end:
                return True
        return False


def replay(segs: list[Seg], cfg: SimpleNamespace) -> list[NewQuestion]:
    timeline = _Timeline(segs)
    asm = UtteranceAssembler(logger=_Logger(), clock=lambda: 0.0)
    part_voice: dict[str, tuple[float, float]] = {}
    questions: list[NewQuestion] = []

    pushes = sorted(
        [(s.publish_ts, s) for s in segs if s.publish_ts > 0], key=lambda item: item[0]
    )
    if not pushes:
        return questions
    t = min(pushes[0][0], min(s.voice_start for s in segs))
    end_t = max(s.publish_ts for s in segs) + 5.0

    pi = 0
    events = []  # (emit_ts, event, last_pub)
    last_pub_ts = 0.0
    while t <= end_t:
        while pi < len(pushes) and pushes[pi][0] <= t:
            pub_ts, seg = pushes[pi]
            pi += 1
            last_pub_ts = max(last_pub_ts, pub_ts)
            voice_end = seg.voice_end
            water = timeline.water(pub_ts)
            active = timeline.speaking(pub_ts)
            if seg.text:
                part_voice[seg.text] = (seg.voice_start, voice_end)
                produced = asm.push(
                    cfg,
                    text=seg.text,
                    source="conversation_mic",
                    seg_start_mono=seg.voice_start,
                    seg_end_mono=voice_end,
                    now_mono=pub_ts,
                    water_mono=water,
                    voice_active=active,
                )
            else:
                produced = asm.note_voice(
                    cfg,
                    seg_start_mono=seg.voice_start,
                    seg_end_mono=voice_end,
                    now_mono=pub_ts,
                )
            for ev in produced:
                events.append((pub_ts, ev, last_pub_ts))
        produced = asm.tick(cfg, t, timeline.water(t), timeline.speaking(t))
        for ev in produced:
            events.append((t, ev, last_pub_ts))
        t += TICK_SEC

    for ev in asm.flush(cfg, end_t):
        events.append((end_t, ev, last_pub_ts))

    for emit_ts, ev, pub_ts in events:
        if ev.kind != "question":
            continue
        spans = [part_voice.get(p) for p in ev.parts]
        spans = [s for s in spans if s is not None]
        voice_end = max((s[1] for s in spans), default=0.0)
        voice_start = min((s[0] for s in spans), default=voice_end)
        questions.append(
            NewQuestion(
                emit_ts=emit_ts,
                text=ev.text,
                reason=ev.reason,
                parts=list(ev.parts),
                voice_end=voice_end,
                voice_start=voice_start,
                last_pub_ts=pub_ts,
            )
        )
    return questions


def _norm(text: str) -> str:
    return re.sub(r"[^\w\u4e00-\u9fff]", "", text or "")


def map_llm_ttft(questions: list[NewQuestion], old: list[OldQuestion]) -> None:
    """给每个新问题配一条当时实测的 LLM 首 token：优先同文本，其次时间最近。"""
    usable = [q for q in old if q.first_token_ms is not None]
    for q in questions:
        target = _norm(q.text)
        hit = None
        for cand in usable:
            cnorm = _norm(cand.text)
            if cnorm and (cnorm in target or target in cnorm):
                if hit is None or cand.ts > hit.ts:
                    hit = cand
        if hit is None and usable:
            hit = min(usable, key=lambda c: abs(c.ts - q.emit_ts))
        q.old = hit


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[k]


def _live_ttft(model_cfg, question: str) -> float | None:
    from services.llm.prompts import PROMPT_MODE_ASR_REALTIME, build_system_prompt
    from services.llm.streaming import chat_stream_single_model

    system_prompt = build_system_prompt(mode=PROMPT_MODE_ASR_REALTIME)
    started = time.monotonic()
    for chunk_type, chunk_text in chat_stream_single_model(
        model_cfg,
        [{"role": "user", "content": question}],
        system_prompt=system_prompt,
    ):
        if chunk_type == "text" and chunk_text:
            return (time.monotonic() - started) * 1000.0
    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", default=str(DEFAULT_LOG))
    parser.add_argument("--start", default=DEFAULT_START)
    parser.add_argument("--end", default=DEFAULT_END)
    parser.add_argument("--json-out", default="")
    parser.add_argument("--live-llm", type=int, default=0, help="现测 N 条首 token 用于校验漂移")
    args = parser.parse_args()

    cfg = _load_cfg()
    segs, old_questions = parse_log(Path(args.log), args.start, args.end)
    questions = replay(segs, cfg)
    map_llm_ttft(questions, old_questions)

    print(
        f"日志 {Path(args.log).name}  {args.start} ~ {args.end}\n"
        f"段数 {len(segs)}（有文本 {sum(1 for s in segs if s.text)}）  "
        f"旧链路问题 {len(old_questions)}  新链路问题 {len(questions)}"
    )
    print("=" * 100)
    header = (
        f"{'#':>3} {'语音→发布':>9} {'发布→成题':>9} {'语音→成题':>9} "
        f"{'LLM首token':>9} {'→首token':>9} {'闭合':>9} {'语音':>6}  文本"
    )
    print(header)
    print("-" * 100)

    rows = []
    for idx, q in enumerate(questions, start=1):
        to_pub = q.last_pub_ts - q.voice_end
        to_dispatch = q.emit_ts - q.last_pub_ts
        chain = q.emit_ts - q.voice_end
        ttft = (q.old.first_token_ms / 1000.0) if q.old and q.old.first_token_ms else None
        total = chain + ttft if ttft is not None else None
        same_text = bool(q.old and _norm(q.old.text) and _norm(q.old.text) in _norm(q.text))
        rows.append(
            {
                "idx": idx,
                "reason": q.reason,
                "parts": len(q.parts),
                "voice_sec": round(q.voice_end - q.voice_start, 2),
                "to_publish_sec": round(to_pub, 2),
                "to_dispatch_sec": round(to_dispatch, 2),
                "chain_sec": round(chain, 2),
                "ttft_sec": round(ttft, 2) if ttft else None,
                "total_sec": round(total, 2) if total else None,
                "text": q.text,
                "ttft_from": "same-text" if same_text else "nearest",
                "old_turn": q.old.turn if q.old else None,
            }
        )
        print(
            f"{idx:>3} {to_pub:>8.2f}s {to_dispatch:>8.2f}s {chain:>8.2f}s "
            f"{(f'{ttft:.2f}s' if ttft else '—'):>9} "
            f"{(f'{total:.2f}s' if total else '—'):>9} "
            f"{q.reason[:9]:>9} {q.voice_end - q.voice_start:>5.1f}s  {q.text[:40]}"
        )

    chains = [r["chain_sec"] for r in rows]
    totals = [r["total_sec"] for r in rows if r["total_sec"]]
    ttfts = [r["ttft_sec"] for r in rows if r["ttft_sec"]]

    print("=" * 100)
    print(
        "语音结束→成题: 中位 %.2fs  P90 %.2fs  最小 %.2fs  最大 %.2fs"
        % (
            _percentile(chains, 50),
            _percentile(chains, 90),
            min(chains),
            max(chains),
        )
    )
    if ttfts:
        print(
            "LLM 首 token: 中位 %.2fs  P90 %.2fs  最小 %.2fs  最大 %.2fs（当日实测 %d 条）"
            % (
                _percentile(ttfts, 50),
                _percentile(ttfts, 90),
                min(ttfts),
                max(ttfts),
                len(ttfts),
            )
        )
    if totals:
        print(
            "语音结束→首 token: 中位 %.2fs  P90 %.2fs  最小 %.2fs  最大 %.2fs"
            % (
                _percentile(totals, 50),
                _percentile(totals, 90),
                min(totals),
                max(totals),
            )
        )

    old_rows = [
        q for q in old_questions if q.seg is not None and q.first_token_ms is not None and q.answer_start_ts
    ]
    if old_rows:
        old_totals = [
            (q.answer_start_ts + q.first_token_ms / 1000.0) - q.seg.voice_end for q in old_rows
        ]
        print(
            "对照：旧链路（日志实测，秒级时间戳）语音结束→首 token: 中位 %.2fs  P90 %.2fs  平均 %.2fs（%d 条）"
            % (
                _percentile(old_totals, 50),
                _percentile(old_totals, 90),
                sum(old_totals) / len(old_totals),
                len(old_totals),
            )
        )

    if args.live_llm > 0 and questions:
        try:
            from core.config import get_config

            model_cfg = get_config().get_active_model()
        except Exception as exc:  # pragma: no cover - 只有显式请求才走
            print(f"\n现测首 token 跳过：无法读取答题模型（{exc}）")
            model_cfg = None
        if model_cfg is not None:
            step = max(1, len(questions) // args.live_llm)
            sample = questions[::step][: args.live_llm]
            print(f"\n现测首 token（模型 {model_cfg.name}，样本 {len(sample)} 条）:")
            for q in sample:
                try:
                    ms = _live_ttft(model_cfg, q.text)
                except Exception as exc:
                    print(f"  - 失败：{type(exc).__name__} {exc}")
                    continue
                print(f"  - {(ms or 0) / 1000:.2f}s  {q.text[:50]}")

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
