"""用 2026-11-09 的真实 ASR 日志回放 UtteranceAssembler，对比成题数量。"""

from __future__ import annotations

import re
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from api.assist.utterance import UtteranceAssembler  # noqa: E402

LOG = Path(__file__).resolve().parents[2] / "log" / "interview.log"
SILENCE_SEC = 0.8
START_AT = "2026-11-09 15:50:00"
END_AT = "2026-11-09 16:06:00"

# 时间戳的毫秒位是可选的：新格式 `... 15:00:06.510 | INFO  |`，旧日志只有秒
LINE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:\.\d{3})?) \| (.+)$")
SEG_RE = re.compile(r"INTERVIEWER_SEGMENT_EMITTED .*audio_sec=([\d.]+)")
PUB_RE = re.compile(r"ASR publish='(.*)'$")
Q_RE = re.compile(r"ASR_QUESTION turn=\d+")


class _Logger:
    def info(self, *args, **kwargs):
        pass


CFG = SimpleNamespace(
    assist_utterance_join_gap_sec=2.0,
    assist_utterance_close_silence_sec=1.2,
    assist_utterance_force_silence_sec=3.0,
    assist_utterance_max_voice_sec=30.0,
    assist_utterance_max_parts=6,
)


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


def main() -> int:
    global LOG, START_AT, END_AT
    if len(sys.argv) > 1:
        LOG = Path(sys.argv[1])
    if len(sys.argv) > 2:
        START_AT = sys.argv[2]
    if len(sys.argv) > 3:
        END_AT = sys.argv[3]

    segments: list[tuple[float, float, str]] = []
    pending: tuple[float, float] | None = None
    old_questions = 0

    for line in LOG.read_text(encoding="utf-8", errors="replace").splitlines():
        m = LINE_RE.match(line)
        if not m:
            continue
        stamp, body = m.group(1), m.group(2)
        # START_AT/END_AT 是秒级参数，按秒比较，避免 `15:00:06.510` 被字符串比较挤出右边界
        if not (START_AT <= stamp[:19] <= END_AT):
            continue
        if Q_RE.search(body):
            old_questions += 1
        seg = SEG_RE.search(body)
        if seg:
            emit_ts = _ts(stamp)
            audio_sec = float(seg.group(1))
            pending = (emit_ts - SILENCE_SEC - audio_sec, emit_ts - SILENCE_SEC)
            continue
        pub = PUB_RE.search(body)
        if pub and pending is not None:
            text = pub.group(1).strip()
            if text:
                segments.append((pending[0], pending[1], text))
            pending = None

    asm = UtteranceAssembler(logger=_Logger(), clock=lambda: 0.0)
    events = []
    for start, end, text in segments:
        now = end + 1.6  # 模拟 STT 耗时（今天实测 1.0~1.7s）
        for event in asm.push(
            CFG,
            text=text,
            source="conversation_mic",
            seg_start_mono=start,
            seg_end_mono=end,
            now_mono=now,
        ):
            events.append(event)
        for event in asm.tick(CFG, now_mono=now + 0.2):
            events.append(event)
    for event in asm.flush(CFG, now_mono=(segments[-1][1] + 5.0) if segments else 0.0):
        events.append(event)

    questions = [e for e in events if e.kind == "question"]
    ignored = [e for e in events if e.kind == "ignored"]

    print(f"segments={len(segments)}  old_questions={old_questions}  new_questions={len(questions)}  ignored={len(ignored)}")
    print("-" * 72)
    for idx, event in enumerate(questions, start=1):
        print(f"[{idx}] close={event.reason} incomplete={event.incomplete} voice={event.voice_sec:.1f}s parts={len(event.parts)}")
        print(f"    {event.text[:110]}")
    print("-" * 72)
    for event in ignored:
        print(f"[ignored] {event.reason}: {event.text[:80]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
