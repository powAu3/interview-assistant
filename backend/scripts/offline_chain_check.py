"""离线语音全链路回归：TTS 音频 → 真实 VAD → 分段队列 → 真实 STT → 成题判定。

只把「答题」这一层打桩（submit_answer_task），因此观察到的就是问题切分本身：
不花 LLM 调用、不受答题耗时干扰，能直接对比新旧两条判定链路的成题数量。

用法：
    python -m scripts.offline_chain_check                  # 全部用例，新旧链路各跑一遍
    python -m scripts.offline_chain_check --mode new       # 只跑新链路
    python -m scripts.offline_chain_check --only c03
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 本机可能同时跑着真实面试实例：测试绝不能改写正式 config.json / 正式日志。
# 复制一份配置到临时目录，并让 core.config 通过 IA_CONFIG_PATH 指向副本。
_BACKEND = Path(__file__).resolve().parent.parent
_REAL_CONFIG = _BACKEND / "config.json"
_TMP_CONFIG = Path(tempfile.gettempdir()) / "ia-offline-chain" / "config.json"
_TMP_LOG_DIR = Path(tempfile.gettempdir()) / "ia-offline-chain" / "log"
_TMP_CONFIG.parent.mkdir(parents=True, exist_ok=True)
if _REAL_CONFIG.exists():
    shutil.copy2(_REAL_CONFIG, _TMP_CONFIG)
os.environ["IA_CONFIG_PATH"] = str(_TMP_CONFIG)

import core.logger as _logger  # noqa: E402

_logger.LOG_DIR = str(_TMP_LOG_DIR)
_logger.setup_logging()

from api.assist import pipeline as P  # noqa: E402
from core.config import get_config, update_config  # noqa: E402
from core.session import get_session, reset_session  # noqa: E402

CASE_DIR = Path(__file__).resolve().parents[2] / "tmp" / "tts"
MANIFEST = CASE_DIR / "manifest.json"
FAKE_DEVICE_ID = 20002
BLOCK = 1024


def _load_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as w:
        sr = w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
        if w.getnchannels() > 1:
            data = data.reshape(-1, w.getnchannels()).mean(axis=1)
    return data, sr


class FakeCapture:
    """按真实时间节奏吐出音频块，替代麦克风采集。"""

    SAMPLE_RATE = 16000

    def __init__(self, audio: np.ndarray, sample_rate: int):
        self._audio = audio.astype(np.float32)
        self._sr = int(sample_rate)
        self._running = False
        self._t0 = 0.0
        self._emitted = 0
        self.owner = None

    def start(self, device_id=None, owner=None, **_kw):
        self._running = True
        self.owner = owner
        self._t0 = time.monotonic()
        self._emitted = 0

    def stop(self, owner=None, clear_queue: bool = True, **_kw):
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def exhausted(self) -> bool:
        return self._emitted >= len(self._audio) // BLOCK

    def capture_stats_snapshot(self) -> dict:
        return {"dropped_chunks_count": 0, "loopback_discontinuity_count": 0}

    def drain_audio_chunks(self, timeout: float = 0.1, max_chunks: int = 6):
        if not self._running:
            return []
        elapsed = time.monotonic() - self._t0
        due = int(elapsed * self._sr) // BLOCK
        total_blocks = len(self._audio) // BLOCK
        due = min(due, total_blocks)
        if due <= self._emitted:
            if self._emitted >= total_blocks:
                return []
            time.sleep(min(0.02, max(0.0, timeout)))
            return []
        count = min(max_chunks, due - self._emitted)
        chunks = []
        for _ in range(count):
            start = self._emitted * BLOCK
            chunks.append(self._audio[start : start + BLOCK].copy())
            self._emitted += 1
        return chunks


class QuestionRecorder:
    def __init__(self):
        self.items: list[dict] = []
        self._t0 = time.monotonic()

    def __call__(self, task) -> bool:
        text = task[0] if task else ""
        meta = task[4] if len(task) > 4 and isinstance(task[4], dict) else {}
        self.items.append(
            {
                "text": text,
                "t": round(time.monotonic() - self._t0, 2),
                "incomplete": bool(meta.get("incomplete_utterance", False)),
                "reason": meta.get("utterance_close_reason", "group"),
                "utterances": list(meta.get("utterances") or []),
            }
        )
        return True


def _wait_until_done(recorder: QuestionRecorder, fake: FakeCapture, deadline_sec: float, quiet_sec: float) -> None:
    """先等音频全部喂完，再等成题结果安静下来（避免把「正在说」当成「说完了」）。"""
    start = time.monotonic()
    last_count = 0
    last_change = time.monotonic()
    fed_all_at: float | None = None
    while time.monotonic() - start < deadline_sec:
        if fake.exhausted and fed_all_at is None:
            fed_all_at = time.monotonic()
        if len(recorder.items) != last_count:
            last_count = len(recorder.items)
            last_change = time.monotonic()
        if fed_all_at is not None and time.monotonic() - last_change >= quiet_sec:
            return
        time.sleep(0.1)


def run_case(case: dict, *, mode: str, settle_sec: float = 4.0) -> dict:
    audio, sr = _load_wav(Path(case["path"]))
    orig_capture = P.audio_capture
    orig_loopback = P._device_is_loopback
    orig_submit = P._asr_state.submit_answer_task
    fake = FakeCapture(audio, sr)
    recorder = QuestionRecorder()
    try:
        update_config({"assist_utterance_assembler_enabled": mode == "new"})
        reset_session()
        P.audio_capture = fake
        P._device_is_loopback = lambda _id: False
        P._asr_state.submit_answer_task = recorder
        P._asr_state.reset_pending_group()
        P._asr_state.reset_merge_buffer()
        P._utterance_assembler.reset()
        P.start_nonblocking(FAKE_DEVICE_ID)
        deadline = len(audio) / sr + settle_sec + 6.0
        _wait_until_done(recorder, fake, deadline, quiet_sec=3.0)
        speech_end = len(audio) / sr - 0.6
        session = get_session()
        transcription = list(session.transcription_history)
    finally:
        try:
            P.stop_interview_loop()
        except Exception:
            pass
        time.sleep(0.3)
        P.audio_capture = orig_capture
        P._device_is_loopback = orig_loopback
        P._asr_state.submit_answer_task = orig_submit

    return {
        "id": case["id"],
        "mode": mode,
        "desc": case.get("desc", ""),
        "expected": case.get("questions"),
        "actual": len(recorder.items),
        "questions": recorder.items,
        "transcription": transcription,
        "speech_end_sec": round(speech_end, 2),
        "first_question_delay": (
            round(recorder.items[0]["t"] - speech_end, 2) if recorder.items else None
        ),
        "assembler_enabled": bool(getattr(get_config(), "assist_utterance_assembler_enabled", True)),
    }


def _match_expected(record: dict, case: dict) -> list[str]:
    problems: list[str] = []
    exp = case.get("questions")
    known = case.get("known_issues") or []
    if exp is not None and record["actual"] != exp:
        delta = record["actual"] - exp
        # 已知边界（例如反问句被算成 1 题）：只允许在已知范围内偏离
        if not (known and delta > 0 and delta <= len(known)):
            problems.append(f'题数 {record["actual"]} != 期望 {exp}')
    joined = "".join(item["text"] for item in record["questions"])
    for needle in case.get("must_contain") or []:
        if needle not in joined:
            problems.append(f"关键片段缺失: {needle}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["new", "old", "both"], default="both")
    parser.add_argument("--only", default="")
    parser.add_argument("--settle", type=float, default=4.0)
    parser.add_argument("--json-out", default="")
    parser.add_argument("--manifest", default="", help="自定义用例清单（默认 tmp/tts/manifest.json）")
    args = parser.parse_args()

    manifest_path = Path(args.manifest) if args.manifest else MANIFEST
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    cases = [c for c in manifest if not args.only or args.only in c["id"]]
    modes = ["new", "old"] if args.mode == "both" else [args.mode]

    results = []
    for mode in modes:
        print(f"\n===== 链路: {mode} =====", flush=True)
        for case in cases:
            record = run_case(case, mode=mode, settle_sec=args.settle)
            problems = _match_expected(record, case)
            record["problems"] = problems
            results.append(record)
            head = f'{case["id"]:<32} 题数 {record["actual"]}'
            if record["expected"] is not None:
                head += f'/期望 {record["expected"]}'
            head += f'  首题延迟 {record["first_question_delay"]}s'
            print(head + ("  <<< " + "; ".join(problems) if problems else "  OK"), flush=True)
            for item in record["questions"]:
                print(f'      - [{item["reason"]}] {item["text"][:70]}', flush=True)

    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    print("\n===== 汇总 =====")
    for mode in modes:
        subset = [r for r in results if r["mode"] == mode]
        bad = [r for r in subset if r["problems"]]
        print(f'{mode}: {len(subset) - len(bad)}/{len(subset)} 通过')
        for r in bad:
            print(f'   {r["id"]}: {"; ".join(r["problems"])}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
