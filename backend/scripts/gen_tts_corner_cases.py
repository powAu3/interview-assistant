"""用系统 TTS（Windows SAPI）生成语音链路 corner case 音频。

目的：给 UtteranceAssembler 做真实音频回归，覆盖「停顿长度 / 连续提问 / 陈述句 /
祈使句 / 长独白 / 短语气词」等边界，而不是只喂文本。

SAPI 的 <silence> 不产出真正静音（实测底噪 0.03~0.04，高于 VAD 阈值），
所以这里分句合成、各自裁掉首尾静音，再用零样本拼接出精确停顿。

用法：
    python -m scripts.gen_tts_corner_cases
    python -m scripts.gen_tts_corner_cases --list
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

import numpy as np

OUT_DIR = Path(__file__).resolve().parents[2] / "tmp" / "tts"
TARGET_SR = 16000
VOICE_HINT = "Huihui"

# parts: [(文本, 之后停顿毫秒)]
# questions: 预期成题数量（None = 只记录，不作失败判据）
CASES: list[dict] = [
    {
        "id": "c01_single_question",
        "desc": "最短正常路径：一句完整提问",
        "parts": [("你们平时用的是什么大模型？", 0)],
        "questions": 1,
        "must_contain": ["什么大模型"],
    },
    {
        "id": "c02_sentence_cut_by_silence",
        "desc": "句中 1.0s 停顿（VAD 必切），后续接完句子",
        "parts": [
            ("我们团队现在的方案是自研的检索，", 1000),
            ("再加上大模型做重排，你觉得这种方案在多跳问题上的效果怎么样？", 0),
        ],
        "questions": 1,
        "must_contain": ["多跳问题"],
    },
    {
        "id": "c03_two_questions_gap_1s",
        "desc": "两个完整问句，间隔 1.0s（小于 join_gap 2.0s）",
        "parts": [("你们用过向量数据库吗？", 1000), ("那检索效果平时怎么评测？", 0)],
        "questions": 2,
        "must_contain": [],
    },
    {
        "id": "c04_two_questions_gap_3s",
        "desc": "两个完整问句，间隔 3.0s（大于 join_gap）",
        "parts": [("你们用过向量数据库吗？", 3000), ("那你平时怎么做评测？", 0)],
        "questions": 2,
        "must_contain": [],
    },
    {
        "id": "c05_imperative_request",
        "desc": "祈使句请求（无问号），不能因为「不是疑问句」被丢掉",
        "parts": [("介绍一下你最近做的这个项目。", 0)],
        "questions": 1,
        "must_contain": ["项目"],
    },
    {
        "id": "c06_statement_only",
        "desc": "纯陈述（面试官自我介绍），不应成题",
        "parts": [
            ("我这边先简单介绍一下我们团队的情况。", 900),
            ("我们主要做企业知识库和检索增强。", 0),
        ],
        "questions": 0,
        "must_contain": [],
    },
    {
        "id": "c07_short_filler",
        "desc": "短语气词，不应成题",
        "parts": [("嗯。", 300), ("对。", 300), ("好的。", 0)],
        "questions": 0,
        "must_contain": [],
    },
    {
        "id": "c08_three_questions_one_breath",
        "desc": "一口气三个问句（同一 VAD 段内多个问号）",
        "parts": [("用过什么模型？效果怎么样？成本高不高？", 0)],
        "questions": None,
        "must_contain": [],
    },
    {
        "id": "c09_question_then_statement",
        "desc": "问句 + 2.5s 后补充说明（陈述），应只出 1 题",
        "parts": [
            ("这个方案你们能解决吗？", 2500),
            ("我说的多跳是指一个问题要在多个文档里找证据。", 0),
        ],
        "questions": 1,
        "must_contain": ["能解决吗"],
    },
    {
        "id": "c10_long_monologue",
        "desc": "约 30s 长独白（无提问），考验 max_voice 强切",
        "parts": [
            ("我先说一下我们这个岗位的背景。", 300),
            ("我们团队现在有二十多个人，主要负责整个公司的知识管理和检索平台。", 300),
            ("过去两年我们做了三轮架构调整，从最早的全文检索，到后来的向量召回，", 300),
            ("再到现在的混合检索加多路重排。", 300),
            ("中间踩了不少坑，比如分片策略不合理导致召回率上不去，", 300),
            ("还有重排模型太大导致延迟飙到两秒以上。", 300),
            ("所以我们现在特别关注工程落地和成本之间的平衡，", 300),
            ("也关注候选人能不能在真实业务约束下做取舍，而不是只堆模型。", 0),
        ],
        "questions": 0,
        "must_contain": [],
        # 已知误报：末句「关注候选人能不能在真实业务约束下做取舍」是反问，
        # 含强疑问词「能不能」，会被判成提问。属疑问词判定的已知边界。
        "known_issues": ["反问句（能不能）会被算成 1 题"],
    },
]


def _synthesize_raw(text: str, out_path: Path) -> None:
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    sp = win32com.client.Dispatch("SAPI.SpVoice")
    for v in sp.GetVoices():
        if VOICE_HINT.lower() in v.GetDescription().lower():
            sp.Voice = v
            break
    stream = win32com.client.Dispatch("SAPI.SpFileStream")
    stream.Open(str(out_path), 3)  # SSFMCreateForWrite
    sp.AudioOutputStream = stream
    sp.Speak(text, 0)
    stream.Close()


def _read_wav(path: Path) -> tuple[np.ndarray, int]:
    import wave

    with wave.open(str(path)) as w:
        sr = w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
        if w.getnchannels() > 1:
            data = data.reshape(-1, w.getnchannels()).mean(axis=1)
    return data, sr


def _trim(audio: np.ndarray, sr: int, floor: float = 0.02, margin_ms: int = 40) -> np.ndarray:
    idx = np.where(np.abs(audio) > floor)[0]
    if idx.size == 0:
        return audio[:0]
    margin = int(sr * margin_ms / 1000)
    start = max(0, int(idx[0]) - margin)
    end = min(len(audio), int(idx[-1]) + margin)
    return audio[start:end]


def _resample(audio: np.ndarray, sr: int, target: int = TARGET_SR) -> np.ndarray:
    if sr == target or audio.size == 0:
        return audio
    from math import gcd

    g = gcd(sr, target)
    from scipy.signal import resample_poly

    return resample_poly(audio, target // g, sr // g).astype(np.float32)


def _write_wav(path: Path, audio: np.ndarray, sr: int = TARGET_SR) -> None:
    import wave

    pcm = np.clip(audio, -1.0, 1.0)
    pcm = (pcm * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def build_case(case: dict) -> Path:
    pieces: list[np.ndarray] = []
    with tempfile.TemporaryDirectory() as td:
        for idx, (text, pause_ms) in enumerate(case["parts"]):
            raw_path = Path(td) / f"p{idx}.wav"
            _synthesize_raw(text, raw_path)
            audio, sr = _read_wav(raw_path)
            audio = _resample(_trim(audio, sr), sr)
            pieces.append(audio)
            if pause_ms > 0:
                pieces.append(np.zeros(int(TARGET_SR * pause_ms / 1000), dtype=np.float32))
    body = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
    lead = np.zeros(int(TARGET_SR * 0.2), dtype=np.float32)
    tail = np.zeros(int(TARGET_SR * 0.6), dtype=np.float32)
    out = np.concatenate([lead, body, tail])
    peak = float(np.abs(out).max() or 0.0)
    if peak > 0:
        out = out / peak * 0.7
    path = OUT_DIR / f"{case['id']}.wav"
    _write_wav(path, out)
    return path


def generate(only: str = "") -> list[dict]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    manifest: list[dict] = []
    for case in CASES:
        if only and only not in case["id"]:
            continue
        path = build_case(case)
        audio, _ = _read_wav(path)
        item = dict(case)
        item["path"] = str(path)
        item["duration_sec"] = round(len(audio) / TARGET_SR, 2)
        manifest.append(item)
        print(f'{case["id"]:<32} {item["duration_sec"]:>6.2f}s  {case["desc"]}')
    (OUT_DIR / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--only", default="")
    args = parser.parse_args()
    if args.list:
        for case in CASES:
            print(f'{case["id"]:<32} {case["desc"]}')
        return 0
    generate(args.only)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
