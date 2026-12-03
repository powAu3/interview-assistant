"""对抗性语音用例：专门去撞 UtteranceAssembler / VAD / STT 的判定边界。

和 gen_tts_corner_cases.py 的区别：
- corner case 覆盖「正常必须过」的路径；这里的用例是「已知薄弱点 + 真实面试里会出现」的攻击面，
  带简历里真实出现的术语（RAG / BM25 / reranker / Redis / max_iterations），
  方便后续把成题结果直接喂给「简历 + 真实 prompt」的 LLM 重放，观察切错题的代价。
- 支持逐段增益（gain），用来造「轻声收尾」，测试 VAD 能量阈值漏检。
- 支持噪声段（noise），模拟咳嗽/翻页，测试噪声是否被当成一句话。

暂停长度是刻意选的：<2.0s（join_gap 内，必须合并）、2.0~3.0s（歧义区）、>3.0s（必须分开）。

用法：
    cd backend && python -m scripts.gen_tts_adversarial_cases
    cd backend && python -m scripts.gen_tts_adversarial_cases --list
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path

import numpy as np

from scripts.gen_tts_corner_cases import (
    TARGET_SR,
    _read_wav,
    _resample,
    _synthesize_raw,
    _trim,
    _write_wav,
)

OUT_DIR = Path(__file__).resolve().parents[2] / "tmp" / "tts_adv"

# parts: [(文本, 之后停顿毫秒, 增益)]
#   text="__NOISE__" 表示插入一段噪声（模拟咳嗽/翻页），停顿即噪声时长
# questions: 期望成题数（None = 只记录）
CASES: list[dict] = [
    {
        "id": "a01_pronoun_across_pause",
        "desc": "跨句指代：定语从句被 1.1s 停顿切开，后半句单独成题就没有主语",
        "parts": [
            ("你简历里写的那套混合检索，", 1100, 1.0),
            ("就是向量加 BM25 再 rerank，这个链路在长文档多跳场景下召回率大概什么水平？", 0, 1.0),
        ],
        "questions": 1,
        "must_contain": ["多跳"],
        "attack": "半句成题：切碎后第二段没有『混合检索』这个主语",
    },
    {
        "id": "a02_long_pause_two_questions",
        "desc": "两个真问句间隔 3.6s（远超 join_gap=2.0），必须分成两题",
        "parts": [
            ("你在卓驭做的那个 AI 测试平台，主要解决什么问题？", 3600, 1.0),
            ("那你们怎么评估生成用例的质量？", 0, 1.0),
        ],
        "questions": 2,
        "must_contain": ["测试平台", "质量"],
        "attack": "过度合并：为了不拆句把两个独立问题并成一题，会漏答第二问",
    },
    {
        "id": "a03_self_correction",
        "desc": "面试官自我纠正（1.5s 后改口），应合成一题且以改口后的为准",
        "parts": [
            ("你提到用 Redis 缓存热点状态，", 1500, 1.0),
            ("不对，我想问的是会话资产那套分层存储，", 700, 1.0),
            ("Redis 和对象存储具体怎么分工？", 0, 1.0),
        ],
        "questions": 1,
        "must_contain": ["对象存储"],
        "attack": "改口后前半句变噪声，若被切段会出一条基于错误前提的题",
    },
    {
        "id": "a04_filler_pauses",
        "desc": "填充词密集（嗯/那我问一下/就是说），停顿均 <1.0s，必须是一题",
        "parts": [
            ("嗯，", 700, 1.0),
            ("那我问一下，", 900, 1.0),
            ("你在 Shopee 做的那个 Agent 循环问题，", 800, 1.0),
            ("就是说，", 700, 1.0),
            ("最后是怎么判断该终止的？", 0, 1.0),
        ],
        "questions": 1,
        "must_contain": ["终止"],
        "attack": "填充词被当成独立段 → 出「嗯」「就是说」这类空题",
    },
    {
        "id": "a05_question_then_explain",
        "desc": "问句 + 2.6s + 解释性陈述，应只出 1 题",
        "parts": [
            ("你们的 reranker 用的什么模型？", 2600, 1.0),
            ("我问这个是因为我们自己训的模型在长文档上效果一般。", 0, 1.0),
        ],
        "questions": 1,
        "must_contain": ["reranker"],
        "attack": "问句后的补充说明被当成新问题（旧链路高频失败点）",
    },
    {
        "id": "a06_long_monologue_final_question",
        "desc": "约 35s 长独白 + 末尾真问句，考验 max_voice=30s 强切是否腰斩",
        "parts": [
            ("我先花点时间说一下我们这边的业务背景。", 400, 1.0),
            ("我们团队负责整个公司的知识管理和检索平台，服务大概两千多人。", 400, 1.0),
            ("最早那套是纯全文检索，后来加了向量召回，", 400, 1.0),
            ("再往后发现单路召回不够，就做成了混合检索加多路重排。", 400, 1.0),
            ("中间踩的坑挺多的，比如分片策略不合理导致召回率上不去，", 400, 1.0),
            ("还有重排模型太大，延迟直接飙到两秒以上，用户投诉过好几次。", 400, 1.0),
            ("我们后来把重排拆成两级，先粗排再精排，才把延迟压下来。", 400, 1.0),
            ("另外文档版本这块也很麻烦，同一份需求有十几个版本在流转，", 400, 1.0),
            ("检索的时候经常召回旧版本，回答就自相矛盾。", 400, 1.0),
            ("所以我们现在特别看重工程落地和成本之间的平衡，", 400, 1.0),
            ("也希望候选人真的在真实业务约束下做过取舍。", 700, 1.0),
            ("那你觉得，如果让你来做我们这套混合检索，你会先从哪块下手？", 0, 1.0),
        ],
        "questions": 1,
        "must_contain": ["哪块下手"],
        "attack": "超长语音被 max_voice 强切成多题，或前半独白泄漏成题",
    },
    {
        "id": "a07_rhetorical_true_question",
        "desc": "反问语气但确是提问（『还能不能保证』），应当出 1 题",
        "parts": [("你说这种情况下，我们还能不能保证召回率？", 0, 1.0)],
        "questions": 1,
        "must_contain": ["召回率"],
        "attack": "反问句被当陈述丢弃",
    },
    {
        "id": "a08_statement_with_nenghouneng",
        "desc": "纯陈述里含『能不能』，不应成题（已知误报点，做回归观察）",
        "parts": [("我们特别看重候选人能不能在业务约束下做取舍，而不是只堆模型。", 0, 1.0)],
        "questions": 0,
        "must_contain": [],
        "attack": "陈述句因含疑问词被误判成题",
        "known_issues": ["含『能不能』的陈述句可能被算 1 题"],
    },
    {
        "id": "a09_two_short_questions_1s2",
        "desc": "两个短问，间隔 1.2s（join_gap 内），考验是否被糊成一题",
        "parts": [("你们 top k 一般取多少？", 1200, 1.0), ("那延迟大概多少？", 0, 1.0)],
        "questions": 2,
        "must_contain": [],
        "attack": "两个短问被合并 → 只答一个",
    },
    {
        "id": "a10_cough_then_question",
        "desc": "咳嗽噪声（0.6s）+ 真问题，噪声不应单独成题",
        "parts": [
            ("__NOISE__", 600, 0.5),
            ("不好意思，你刚才说 RAG 那条链路，检索不到的时候怎么兜底？", 0, 1.0),
        ],
        "questions": 1,
        "must_contain": ["兜底"],
        "attack": "噪声段被 STT 幻觉成文本 → 出空题",
    },
    {
        "id": "a11_quiet_tail",
        "desc": "收尾问句音量只有 0.18（面试官凑近/转头说话），不能被 VAD 漏掉",
        "parts": [
            ("我大致了解了你的实习经历，", 900, 1.0),
            ("那你自己最想补的一块是什么？", 0, 0.18),
        ],
        "questions": 1,
        "must_contain": ["最想补"],
        "attack": "轻声问句低于 VAD 能量阈值 → 整句丢失",
    },
    {
        "id": "a12_cross_turn_followup",
        "desc": "跨轮追问（依赖上一题上下文），单题本身几乎无信息",
        "parts": [("这个和你刚才说的那个方案，最大的区别在哪？", 0, 1.0)],
        "questions": 1,
        "must_contain": ["区别"],
        "attack": "跨轮指代题即使切分正确也无法作答，考验上一轮上下文注入",
    },
    {
        "id": "a13_triple_ask_one_sentence",
        "desc": "一句里三个并列诉求（同一 VAD 段多问号），记录实际行为",
        "parts": [
            ("讲讲你们的分片策略，召回率怎么算的，还有延迟大概多少？", 0, 1.0),
        ],
        "questions": None,
        "must_contain": [],
        "attack": "单段多问只出一题 → 只答第一问",
    },
    {
        "id": "a14_mixed_en_num_pause",
        "desc": "中英数混说 + 1.0s 停顿，两个问句，记录是否合并",
        "parts": [
            ("你们 top k 一般设 5 还是 10，", 1000, 1.0),
            ("reranker 是用开源还是自己训的？", 0, 1.0),
        ],
        "questions": None,
        "must_contain": [],
        "attack": "术语/数字混说导致 STT 断句错误，进而切分异常",
    },
    {
        "id": "a15_question_then_constraint",
        "desc": "问句后 1.5s 补一个限定条件（QPS 不高），应合成一题且带约束",
        "parts": [
            ("你们那套 reranker 是自己训的还是开源的？", 1500, 1.0),
            ("补充一下，我们这边 QPS 不高，", 600, 1.0),
            ("几十的量级。", 0, 1.0),
        ],
        "questions": 1,
        "must_contain": ["开源"],
        "attack": "补充的限定条件被当成新陈述丢掉 → 回答按大流量场景展开，答偏",
    },
    {
        "id": "a16_pause_2s5_ambiguous",
        "desc": "两个问句间隔 2.5s（正好落在 join_gap=2.0 与 force_silence 之间）",
        "parts": [
            ("你在卓驭那个测试平台，主要用什么框架？", 2500, 1.0),
            ("那用例生成的质量怎么评估？", 0, 1.0),
        ],
        "questions": 2,
        "must_contain": ["框架", "评估"],
        "attack": "边界歧义：合并则漏答一问，拆开才对",
    },
]


def _noise(seconds: float, gain: float = 0.35) -> np.ndarray:
    """短促噪声：包络成咳嗽样的衰减冲击，避免被当成持续语音。"""
    n = int(TARGET_SR * seconds)
    rng = np.random.default_rng(7)
    burst = rng.normal(0.0, 1.0, n).astype(np.float32)
    env = np.exp(-np.linspace(0, 6, n)).astype(np.float32)
    return (burst * env * gain).astype(np.float32)


def build_case(case: dict) -> Path:
    pieces: list[np.ndarray] = []
    with tempfile.TemporaryDirectory() as td:
        for idx, (text, pause_ms, gain) in enumerate(case["parts"]):
            if text == "__NOISE__":
                pieces.append(_noise(pause_ms / 1000.0))
                continue
            raw_path = Path(td) / f"p{idx}.wav"
            _synthesize_raw(text, raw_path)
            audio, sr = _read_wav(raw_path)
            audio = _resample(_trim(audio, sr), sr)
            if gain != 1.0:
                audio = (audio * gain).astype(np.float32)
            pieces.append(audio)
            if pause_ms > 0:
                pieces.append(np.zeros(int(TARGET_SR * pause_ms / 1000), dtype=np.float32))

    body = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
    lead = np.zeros(int(TARGET_SR * 0.2), dtype=np.float32)
    tail = np.zeros(int(TARGET_SR * 1.0), dtype=np.float32)
    out = np.concatenate([lead, body, tail])
    # 逐段增益用例不能再做全局归一化，否则轻声段会被抬回去
    has_gain_variation = any(g != 1.0 for _, _, g in case["parts"])
    if not has_gain_variation:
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
        print(f'{case["id"]:<34} {item["duration_sec"]:>6.2f}s  {case["desc"]}')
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
            print(f'{case["id"]:<34} {case["desc"]}')
        return 0
    generate(args.only)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
