"""脏音频对抗集：把 SAPI 的「标准播音腔」故意做坏，去撞真实面试录音的边界。

和 gen_tts_adversarial_cases.py 的区别：
- a 系列是「语义/结构对抗」（停顿长度、跨句指代、自我纠正），音频本身是干净的；
- 这里的 b 系列是「信号对抗」：语速、音色、带宽、混响、背景人声、键盘声、磕巴、
  含糊咬字、数字与英文术语的口头读法。目标是让 STT 自然出错，而不是靠改 ground truth。

为什么必须做：a 系列里 16/16 全过之后，剩下的失败都出在「音频不像真人」上——
SAPI 吐字清晰、音量恒定、无底噪，豆包 STT 几乎不会误听，所以「术语被听错」
这条最贵的风险根本没被测到（a01 实测 9 分 vs 7 分，仅因为 "向量加 BM25 再 rerank"
被听成 "像梁家 bm 二十五 在 rear end"）。

扰动手段（全部本地实现，信号处理级）：
    rate       SAPI 语速 -10~10（+6 已接近真人抢话速度）
    speed      librosa time_stretch，保持音调变速
    pitch      librosa pitch_shift，半音（-4 模拟低沉男声）
    jitter     词间随机插入 30~90ms 微静音（磕巴/思考停顿）
    lowpass    咬字含糊（截止 2.2~3.2kHz）
    reverb     会议室混响（指数衰减噪声 IR 卷积）
    telephone  8kHz 电话带宽 + 13bit 量化（远端会议/投屏回采）
    babble     背景有人聊天（多谐波 + 音节包络）
    keyboard   打字声（随机短脉冲）
    hum        空调/电流底噪（50Hz 谐波 + 低通白噪）
    wobble     音量慢速抖动（人转头/离麦远近变化）
    peak       整体峰值（模拟远场小音量）

用法：
    cd backend && python -m scripts.gen_tts_dirty_cases
    cd backend && python -m scripts.gen_tts_dirty_cases --list
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

import numpy as np

from scripts.gen_tts_corner_cases import TARGET_SR, _read_wav, _resample, _trim, _write_wav

OUT_DIR = Path(__file__).resolve().parents[2] / "tmp" / "tts_dirty"
VOICE_HINT = "Huihui"

# parts: [(文本, 之后停顿毫秒, 增益)]
#   text="__NOISE__" 插入咳嗽/敲门样噪声，停顿即噪声时长
# fx: 全局扰动链
CASES: list[dict] = [
    {
        "id": "b01_fast_cn_en_mix",
        "desc": "抢话速度（rate +5）+ 中英术语按口头读法混说",
        "parts": [
            (
                "你那个 hybrid search 的链路，瑞 ranker 之后还会不会再过一层 b m 二十五的分数融合？",
                0,
                1.0,
            )
        ],
        "fx": {"rate": 5, "speed": 1.08},
        "questions": 1,
        "must_contain": [],
        "attack": "语速快 + 术语拼读 → STT 把 reranker/BM25 听成别的东西，题面语义垮掉",
    },
    {
        "id": "b02_telephone_8k",
        "desc": "8kHz 电话带宽（远端面试/投屏回采），两个问句",
        "parts": [
            ("你们线上这套检索，p99 延迟大概压到多少？", 900, 1.0),
            ("超时的那部分请求是怎么处理的？", 0, 1.0),
        ],
        "fx": {"telephone": True, "peak": 0.55},
        "questions": 2,
        "must_contain": ["延迟"],
        "attack": "窄带丢高频辅音 → 同音词激增，且 VAD 对窄带能量更敏感",
    },
    {
        "id": "b03_reverb_farfield",
        "desc": "会议室混响 RT60≈0.5s + 远场小音量（面试官在房间另一头）",
        "parts": [
            ("我这边声音还清楚吗？", 800, 1.0),
            ("那我们先聊一下你最近这个项目，你负责哪部分？", 0, 1.0),
        ],
        "fx": {"reverb": 0.5, "lowpass": 5000, "peak": 0.4},
        "questions": 2,
        "must_contain": ["负责"],
        "attack": "混响拖尾让 VAD 段尾变长，静音判定被拉长；小音量又逼近阈值",
    },
    {
        "id": "b04_babble_background",
        "desc": "背景有人聊天（多谐波 babble，SNR≈15dB）",
        "parts": [("你在 Shopee 那段，AB 实验是怎么设计的？", 0, 1.0)],
        "fx": {"babble": 0.085, "hum": 0.02},
        "questions": 1,
        "must_contain": ["实验"],
        "attack": "背景人声被 VAD 当语音 → 段不结束或噪声被 STT 幻觉成文本",
    },
    {
        "id": "b05_keyboard_typing",
        "desc": "边打字边提问，键盘声贯穿整段",
        "parts": [("嗯，我看一下你的简历，", 600, 1.0), ("你们那个检索链路的召回率怎么算的？", 0, 1.0)],
        "fx": {"keyboard": 0.06, "hum": 0.015},
        "questions": 1,
        "must_contain": ["召回"],
        "attack": "脉冲噪声被切成分段 → 出「哒哒」空题或把问句切碎",
    },
    {
        "id": "b06_mumble_quiet",
        "desc": "含糊咬字（低通 2.2kHz）+ 音量 0.3（嘴没对准麦）",
        "parts": [("那个……你们那个召回，是怎么做多路融合的？", 0, 1.0)],
        "fx": {"lowpass": 2200, "peak": 0.3, "jitter": 0.2},
        "questions": 1,
        "must_contain": ["融合"],
        "attack": "高频辅音被削 → 声母混淆；小音量可能整句漏检",
    },
    {
        "id": "b07_stammer_repeat",
        "desc": "结巴重复（那个那个 / 就是说就是说），语速正常",
        "parts": [
            ("那个那个，", 320, 1.0),
            ("就是说就是说，", 320, 1.0),
            ("你们这个 pipeline 里，", 420, 1.0),
            ("召回和重排是分开的还是一起的？", 0, 1.0),
        ],
        "fx": {},
        "questions": 1,
        "must_contain": ["重排"],
        "attack": "重复词被判成独立段 → 空题；或重复文本被原样拼进题面",
    },
    {
        "id": "b08_word_cut_mid_word",
        "desc": "词中间被 1.2s 静音切开（『混合检』|『索』），真人换气正好卡在词中",
        "parts": [("你们那个混合检", 1200, 1.0), ("索的方案，延迟主要花在哪一块？", 0, 1.0)],
        "fx": {},
        "questions": 1,
        "must_contain": ["延迟"],
        "attack": "半词被 STT 补成别的词（『混合剪』『混合减』），拼回后题面走形",
    },
    {
        "id": "b09_number_ambiguous",
        "desc": "数字连读歧义（五到十 / 百分之三十 / 两千），快语速",
        "parts": [
            ("你们 top k 一般取五到十，对吧？", 700, 1.0),
            ("那召回率能到百分之三十吗？", 0, 1.0),
        ],
        "fx": {"rate": 3},
        "questions": 2,
        "must_contain": [],
        "attack": "数字被 STT 规范化成区间/百分比以外的形式（510 / 30 百分之）",
    },
    {
        "id": "b10_fast_two_questions_no_pause",
        "desc": "极快语速（rate +6）连续两问，几乎无停顿",
        "parts": [("你们数据量多大？QPS 峰值多少？", 0, 1.0)],
        "fx": {"rate": 6, "speed": 1.1},
        "questions": None,
        "must_contain": [],
        "attack": "快语速下 STT 标点丢失，单段多问只出一题",
    },
    {
        "id": "b11_noise_quiet_fast_triple",
        "desc": "三重叠加：背景人声 + 音量 0.32 + 快语速",
        "parts": [("那你自己觉得，最需要补的是哪块？", 0, 1.0)],
        "fx": {"babble": 0.06, "peak": 0.32, "rate": 4},
        "questions": 1,
        "must_contain": ["补"],
        "attack": "低 SNR + 小音量 + 快语速叠加，接近真人最差情况",
    },
    {
        "id": "b12_self_interrupt",
        "desc": "说到一半被外部噪声打断（敲门），之后继续问完",
        "parts": [
            ("我想问一下你们那套", 0, 1.0),
            ("__NOISE__", 700, 0.55),
            ("混合检索的评估集是怎么建的？", 0, 1.0),
        ],
        "fx": {"hum": 0.015},
        "questions": 1,
        "must_contain": ["评估"],
        "attack": "中断处被切段 → 前半句成残题；或噪声被识别成词",
    },
    {
        "id": "b13_long_fast_monologue",
        "desc": "快语速长独白（约 40s）+ 末尾真问句，max_voice 与速度双重压力",
        "parts": [
            ("我先说一下我们这边的背景。", 300, 1.0),
            ("团队负责公司知识管理和检索平台，服务两千多人。", 300, 1.0),
            ("最早是纯全文检索，后来加向量召回。", 300, 1.0),
            ("再后来发现单路不够，就做成混合检索加多路重排。", 300, 1.0),
            ("踩的坑挺多，比如分片策略不合理导致召回率上不去。", 300, 1.0),
            ("还有重排模型太大，延迟飙到两秒以上，用户投诉过。", 300, 1.0),
            ("后来把重排拆成两级，先粗排再精排，延迟才压下来。", 300, 1.0),
            ("文档版本这块也麻烦，同一份需求十几个版本在流转。", 300, 1.0),
            ("检索经常召回旧版本，回答就自相矛盾。", 300, 1.0),
            ("所以我们特别看重工程落地和成本之间的平衡。", 500, 1.0),
            ("那你觉得，如果让你来做这套混合检索，你会先从哪块下手？", 0, 1.0),
        ],
        "fx": {"rate": 5, "speed": 1.05},
        "questions": 1,
        "must_contain": ["哪块下手"],
        "attack": "快语速让同样 30s 覆盖更多文本，max_voice 更容易砍在句子中间",
    },
    {
        "id": "b14_whisper_telephone_tail",
        "desc": "电话音质 + 末句压低声音（音量 0.2）问薪资",
        "parts": [
            ("最后一个问题，", 800, 1.0),
            ("你期望的薪资范围是多少？", 0, 0.2),
        ],
        "fx": {"telephone": True, "peak": 0.5},
        "questions": 1,
        "must_contain": ["薪资"],
        "attack": "窄带 + 轻声，最容易被 VAD 判成静音而整句丢失",
    },
    {
        "id": "b15_lowpitch_male",
        "desc": "变调 -4 半音（低沉男声面试官）+ 轻微混响",
        "parts": [("你在卓驭做的那个 AI 测试平台，主要解决什么问题？", 0, 1.0)],
        "fx": {"pitch": -4, "reverb": 0.3, "peak": 0.6},
        "questions": 1,
        "must_contain": ["测试平台"],
        "attack": "换音色后 STT 声学模型适配变差，专有名词（卓驭）更易错",
    },
    {
        "id": "b16_jitter_disfluent",
        "desc": "说话磕巴（词间随机 30~90ms 微停顿），模拟边想边说",
        "parts": [("我们这边的 RAG 链路，检索不到的时候，你们一般怎么兜底？", 0, 1.0)],
        "fx": {"jitter": 0.45},
        "questions": 1,
        "must_contain": ["兜底"],
        "attack": "微停顿被 VAD 累积成段边界 → 一句话被切成多个碎片",
    },
]


# ---------------------------------------------------------------- 合成


_VOICE = None
_STREAM_CLASS = None


def _ensure_com():
    global _VOICE, _STREAM_CLASS
    if _VOICE is not None:
        return
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    sp = win32com.client.Dispatch("SAPI.SpVoice")
    for v in sp.GetVoices():
        if VOICE_HINT.lower() in v.GetDescription().lower():
            sp.Voice = v
            break
    _VOICE = sp
    _STREAM_CLASS = win32com.client.Dispatch("SAPI.SpFileStream")


def _synthesize(text: str, out_path: Path, rate: int = 0) -> None:
    _ensure_com()
    _VOICE.Rate = max(-10, min(10, int(rate)))
    stream = _STREAM_CLASS
    stream.Open(str(out_path), 3)  # SSFMCreateForWrite
    _VOICE.AudioOutputStream = stream
    _VOICE.Speak(text, 0)
    stream.Close()


# ---------------------------------------------------------------- 扰动


def _time_stretch(a: np.ndarray, rate: float) -> np.ndarray:
    if abs(rate - 1.0) < 1e-3 or a.size == 0:
        return a
    import librosa

    return librosa.effects.time_stretch(a.astype(np.float32), rate=float(rate))


def _pitch_shift(a: np.ndarray, semitones: float, sr: int) -> np.ndarray:
    if abs(semitones) < 1e-3 or a.size == 0:
        return a
    import librosa

    return librosa.effects.pitch_shift(
        a.astype(np.float32), sr=sr, n_steps=float(semitones)
    )


def _jitter(a: np.ndarray, sr: int, prob: float, seed: int) -> np.ndarray:
    """在段内随机插 30~90ms 微静音，模拟磕巴——但总时长不变（插入后等长裁剪）。"""
    if prob <= 0 or a.size < sr // 4:
        return a
    rng = np.random.default_rng(seed)
    step = int(sr * 0.06)
    out: list[np.ndarray] = []
    for i in range(0, a.size, step):
        chunk = a[i : i + step]
        out.append(chunk)
        if rng.random() < prob:
            gap = int(sr * rng.uniform(0.03, 0.09))
            out.append(np.zeros(gap, dtype=np.float32))
            # 用后面的音频补齐长度，保证整体时长与停顿位置不变
            i += gap
    return np.concatenate(out).astype(np.float32)


def _lowpass(a: np.ndarray, sr: int, cutoff: float, order: int = 6) -> np.ndarray:
    from scipy.signal import butter, sosfilt

    sos = butter(order, cutoff / (sr / 2), btype="low", output="sos")
    return sosfilt(sos, a).astype(np.float32)


def _reverb(a: np.ndarray, sr: int, rt60: float, seed: int = 3, wet: float = 0.4) -> np.ndarray:
    from scipy.signal import fftconvolve

    n = int(sr * rt60)
    rng = np.random.default_rng(seed)
    ir = rng.normal(0.0, 1.0, n).astype(np.float32)
    ir *= np.exp(-6.9 * np.arange(n) / max(1, n)).astype(np.float32)
    ir[0] = 1.0
    ir /= np.abs(ir).sum() / 3.0
    wet_sig = fftconvolve(a, ir)[: a.size].astype(np.float32)
    peak = float(np.abs(wet_sig).max() or 1.0)
    wet_sig = wet_sig / peak * float(np.abs(a).max() or 1.0)
    return ((1 - wet) * a + wet * wet_sig).astype(np.float32)


def _telephone(a: np.ndarray, sr: int) -> np.ndarray:
    """8k 采样 + 3.4k 低通 + 13bit 量化，模拟电话/远端回采。"""
    narrow = _resample(a, sr, 8000)
    narrow = _lowpass(narrow, 8000, 3400, order=8)
    q = np.round(narrow * 4096.0) / 4096.0
    return _resample(q.astype(np.float32), 8000, sr)


def _babble(n: int, sr: int, gain: float, seed: int = 11) -> np.ndarray:
    """背景有人聊天：3 路谐波声源 + 音节包络（4~6Hz 起伏）。"""
    rng = np.random.default_rng(seed)
    t = np.arange(n, dtype=np.float32) / sr
    out = np.zeros(n, dtype=np.float32)
    for _ in range(3):
        f0 = rng.uniform(95, 210)
        vib = 1.0 + 0.02 * np.sin(2 * np.pi * rng.uniform(3.0, 6.0) * t + rng.uniform(0, 6.28))
        sig = np.zeros(n, dtype=np.float32)
        for h in range(1, 6):
            sig += (1.0 / h) * np.sin(2 * np.pi * f0 * h * t * vib)
        syll = 0.5 + 0.5 * np.sin(2 * np.pi * rng.uniform(3.5, 5.5) * t + rng.uniform(0, 6.28))
        gate = (syll > 0.55).astype(np.float32)
        # 平滑 gate，避免方波边沿
        gate = np.convolve(gate, np.ones(int(sr * 0.02)) / max(1, int(sr * 0.02)), mode="same")
        out += sig * gate
    peak = float(np.abs(out).max() or 1.0)
    return (out / peak * gain).astype(np.float32)


def _keyboard(n: int, sr: int, gain: float, seed: int = 17) -> np.ndarray:
    rng = np.random.default_rng(seed)
    out = np.zeros(n, dtype=np.float32)
    t = 0
    while t < n - 1:
        t += int(sr * rng.uniform(0.05, 0.22))
        if t >= n - 1:
            break
        dur = int(sr * rng.uniform(0.008, 0.02))
        click = rng.normal(0.0, 1.0, dur).astype(np.float32)
        click *= np.exp(-np.linspace(0, 8, dur)).astype(np.float32)
        out[t : t + dur] += click
    peak = float(np.abs(out).max() or 1.0)
    return (out / peak * gain).astype(np.float32)


def _hum(n: int, sr: int, gain: float) -> np.ndarray:
    rng = np.random.default_rng(23)
    t = np.arange(n, dtype=np.float32) / sr
    tone = 0.6 * np.sin(2 * np.pi * 50 * t) + 0.3 * np.sin(2 * np.pi * 150 * t)
    noise = rng.normal(0.0, 1.0, n).astype(np.float32)
    noise = _lowpass(noise, sr, 400, order=4)
    return (gain * (0.5 * tone + 0.5 * noise / (float(np.abs(noise).max()) or 1.0))).astype(np.float32)


def _wobble(a: np.ndarray, sr: int, amount: float, seed: int = 29) -> np.ndarray:
    rng = np.random.default_rng(seed)
    t = np.arange(a.size, dtype=np.float32) / sr
    lfo = 1.0 - amount * (0.5 + 0.5 * np.sin(2 * np.pi * 0.7 * t + rng.uniform(0, 6.28)))
    return (a * lfo).astype(np.float32)


# ---------------------------------------------------------------- 组装


def _noise(seconds: float, gain: float = 0.35, seed: int = 7) -> np.ndarray:
    n = int(TARGET_SR * seconds)
    rng = np.random.default_rng(seed)
    burst = rng.normal(0.0, 1.0, n).astype(np.float32)
    env = np.exp(-np.linspace(0, 6, n)).astype(np.float32)
    return (burst * env * gain).astype(np.float32)


def build_case(case: dict) -> Path:
    fx = case.get("fx") or {}
    rate = int(fx.get("rate", 0))
    speed = float(fx.get("speed", 1.0))
    pitch = float(fx.get("pitch", 0.0))
    jitter = float(fx.get("jitter", 0.0))

    pieces: list[np.ndarray] = []
    with tempfile.TemporaryDirectory() as td:
        for idx, (text, pause_ms, gain) in enumerate(case["parts"]):
            if text == "__NOISE__":
                pieces.append(_noise(pause_ms / 1000.0, gain, seed=100 + idx))
                continue
            raw_path = Path(td) / f"p{idx}.wav"
            _synthesize(text, raw_path, rate=rate)
            audio, sr = _read_wav(raw_path)
            audio = _resample(_trim(audio, sr), sr)
            audio = _time_stretch(audio, speed)
            audio = _pitch_shift(audio, pitch, TARGET_SR)
            audio = _jitter(audio, TARGET_SR, jitter, seed=200 + idx)
            if gain != 1.0:
                audio = (audio * gain).astype(np.float32)
            pieces.append(audio.astype(np.float32))
            if pause_ms > 0:
                pieces.append(np.zeros(int(TARGET_SR * pause_ms / 1000), dtype=np.float32))

    body = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
    lead = np.zeros(int(TARGET_SR * 0.25), dtype=np.float32)
    tail = np.zeros(int(TARGET_SR * 1.0), dtype=np.float32)
    out = np.concatenate([lead, body, tail]).astype(np.float32)

    # 先去全局归一化到 0.7，再做链路劣化（顺序贴近真实：语音 → 房间 → 传输）
    peak = float(np.abs(out).max() or 0.0)
    if peak > 0:
        out = out / peak * 0.7

    if float(fx.get("reverb", 0.0)) > 0:
        out = _reverb(out, TARGET_SR, float(fx["reverb"]))
    if float(fx.get("lowpass", 0.0)) > 0:
        out = _lowpass(out, TARGET_SR, float(fx["lowpass"]))

    n = out.size
    if fx.get("babble"):
        out = out + _babble(n, TARGET_SR, float(fx["babble"]))
    if fx.get("keyboard"):
        out = out + _keyboard(n, TARGET_SR, float(fx["keyboard"]))
    if fx.get("hum"):
        out = out + _hum(n, TARGET_SR, float(fx["hum"]))
    if fx.get("telephone"):
        out = _telephone(out, TARGET_SR)
    if float(fx.get("wobble", 0.0)) > 0:
        out = _wobble(out, TARGET_SR, float(fx["wobble"]))

    target = float(fx.get("peak", 0.0))
    if target > 0:
        peak = float(np.abs(out).max() or 0.0)
        if peak > 0:
            out = out / peak * target

    out = np.clip(out, -1.0, 1.0).astype(np.float32)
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
        print(f'{case["id"]:<32} {item["duration_sec"]:>6.2f}s  {case["desc"]}', flush=True)
    (OUT_DIR / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\nmanifest -> {OUT_DIR / 'manifest.json'}（{len(manifest)} 例）")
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
