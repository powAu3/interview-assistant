"""STT 延迟对比：整段 blast / 长段分块并行 / 流式定稿。

用于验证「面试官停下 → 我们拿到文本」这一段的三条路径，改 STT 参数或
换网络后一键复测：

    cd backend && python -m scripts.bench_stt_latency
    cd backend && python -m scripts.bench_stt_latency --wav tmp/edge_q1.wav
    cd backend && python -m scripts.bench_stt_latency --skip-stream   # 跳过实时喂入

三条路径的耗时口径：
- whole：一次 blast 整段音频（旧兜底路径）
- split：在能量低谷切 2~3 块并行 blast，按序拼接（_transcribe_interviewer_offline）
- stream：按实时节奏边喂边解码，量的是「音频说完 → 拿到文本」

2026-11-20 实测（15.8s 音频 / 32.1s 拼长段，本机 doubao 云端）：
- 15.8s：whole 2671ms → split 1907ms，文本一致
- 32.1s：whole 5703ms → split 2453ms，文本等长
- 32.1s：stream 说完→文本 890ms（中途快照 is_last=False + 最终全量帧）
"""

from __future__ import annotations

import argparse
import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.assist import pipeline  # noqa: E402
from core.config import get_config  # noqa: E402
from services.stt import engines, get_stt_engine  # noqa: E402

DEFAULT_WAV = Path("tmp/edge_interviewer_scenario.wav")


def _load_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as w:
        sr = w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return data.astype(np.float32) / 32768.0, sr


def _resample(audio: np.ndarray, src: int, dst: int = 16000) -> np.ndarray:
    if src == dst:
        return audio
    n = int(round(len(audio) * dst / src))
    idx = np.linspace(0, len(audio) - 1, n).astype(np.int32)
    return audio[idx]


def _blast(audio: np.ndarray, sr: int) -> tuple[str, float]:
    cfg = get_config()
    t0 = time.monotonic()
    text = pipeline.transcribe_with_fallback(
        audio,
        sr,
        position=cfg.position,
        language=cfg.language,
        scope="interviewer",
        fallback_on_empty_remote=True,
    )
    return text, (time.monotonic() - t0) * 1000


def _stream(audio: np.ndarray, sr: int, step_sec: float = 0.6) -> tuple[str, float]:
    """实时喂入：每 step 秒喂同样长的音频，量「说完 → 文本」。"""
    engine = get_stt_engine(provider=get_config().stt_provider, language=get_config().language)
    wrapper = engines.DoubaoStreamEngine(engine)
    cache: dict = {}
    step = int(step_sec * sr)
    fed = 0
    for start in range(0, len(audio) - step, step):
        wrapper.transcribe_stream_chunk(audio[start : start + step], cache, is_final=False)
        fed += step
        time.sleep(step_sec)
    session = cache.get("doubao_session")
    t0 = time.monotonic()
    text = wrapper.transcribe_stream_chunk(audio[fed:], cache, is_final=True)
    elapsed = (time.monotonic() - t0) * 1000
    meta = {
        "midstream": getattr(session, "_saw_midstream_result", None),
        "final_confirmed": getattr(session, "_final_text_confirmed", None),
        "empty_reason": cache.get("doubao_empty_reason"),
        "fed_sec": fed / sr,
    }
    print(f"  stream meta: {meta}")
    return text or "", elapsed


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", default=str(DEFAULT_WAV))
    ap.add_argument("--skip-stream", action="store_true")
    ap.add_argument("--long", action="store_true", help="把音频拼成 32s 长段")
    args = ap.parse_args()

    cfg = get_config()
    print(f"provider={cfg.stt_provider} language={cfg.language}")
    audio, sr = _load_wav(Path(args.wav))
    audio = _resample(audio, sr, 16000)
    sr = 16000
    if args.long:
        audio = np.concatenate([audio, np.zeros(int(sr * 0.6), dtype=np.float32), audio])
    print(f"audio={len(audio) / sr:.1f}s  wav={args.wav}\n")

    whole, whole_ms = _blast(audio, sr)
    print(f"[whole ] {whole_ms:7.0f}ms  {len(whole):4d}字  {whole!r}")

    offsets = pipeline._offline_split_offsets(
        audio, sr, min(pipeline._OFFLINE_SPLIT_MAX_PARTS, max(1, int(len(audio) / sr // 5)))
    )
    t0 = time.monotonic()
    split = pipeline._transcribe_interviewer_offline(audio, sr)
    split_ms = (time.monotonic() - t0) * 1000
    print(
        f"[split ] {split_ms:7.0f}ms  {len(split):4d}字  切点={[round(o / sr, 2) for o in offsets]}"
    )
    print(f"          whole-split = {whole_ms - split_ms:+.0f}ms  同文={whole.strip() == split.strip()}")
    if whole.strip() != split.strip():
        # 分块只在「能量低谷」切，理论上不该丢字/重字；真不同就把差异打出来，
        # 否则「同文=False」看不出是标点差异（可接受）还是词被劈开（不可接受）
        import difflib

        sm = difflib.SequenceMatcher(None, whole, split)
        print(f"          similarity={sm.ratio():.3f}")
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag != "equal":
                print(f"          {tag}: {whole[i1:i2]!r} -> {split[j1:j2]!r}")

    if not args.skip_stream:
        stream, stream_ms = _stream(audio, sr)
        print(f"[stream] {stream_ms:7.0f}ms  {len(stream):4d}字  {stream!r}")


if __name__ == "__main__":
    main()
