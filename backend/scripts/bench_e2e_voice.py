"""端到端严格评测：TTS 面试官语音 → 真实 VAD/STT → 成题 → 真实答题。

和已有脚本的分工：
- `offline_chain_check.py` 只测「成题」，答题层打桩，看不到答案质量与总延迟；
- `bench_interview.py` 只测「文本 → 答案」，跳过了语音和 ASR，测不到误听；
- 本脚本把两段接起来，中间任何一环掉链子都能在一条时间轴上看到。

为什么必须用 TTS 而不是直接喂文本：真正会毁掉一场面试的是 ASR 误听
（「B+ 树」听成「毕加数」、「RAG」听成「RAG 的」），文本回放永远测不到。
所以这里的音频故意加真实会议条件（语速、电话带宽、背景人声、键盘声、混响），
ground truth 保持原文不变 —— 让 STT 自然出错，而不是放宽判据。

四个维度分别打分，各自有自己的失败判据：
    速度   speech_end→publish→成题→首字，四段拆开，谁慢一眼能看出
    ASR    CER + 关键术语命中（术语错 = 答非所问的根因）
    成题   题数是否等于预期，是否漏题/拆题
    内容   字数、`##` 标题、AI 腔、要点覆盖 + 一次 LLM 严格打分

用法：
    cd backend && python -m scripts.bench_e2e_voice --list
    cd backend && python -m scripts.bench_e2e_voice                 # 全部 10 例
    cd backend && python -m scripts.bench_e2e_voice --only e03      # 单例调试
    cd backend && python -m scripts.bench_e2e_voice --no-judge      # 跳过 LLM 打分
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 本机可能同时跑着真实面试：绝不改写正式 config.json / 正式日志 / 正式 DB。
_BACKEND = Path(__file__).resolve().parent.parent
_REAL_CONFIG = _BACKEND / "config.json"
_TMP_ROOT = Path(tempfile.gettempdir()) / "ia-e2e-voice"
_TMP_CONFIG = _TMP_ROOT / "config.json"
_TMP_LOG_DIR = _TMP_ROOT / "log"
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
if _REAL_CONFIG.exists():
    shutil.copy2(_REAL_CONFIG, _TMP_CONFIG)
os.environ["IA_CONFIG_PATH"] = str(_TMP_CONFIG)

import core.logger as _logger  # noqa: E402

_logger.LOG_DIR = str(_TMP_LOG_DIR)
_logger.setup_logging()

from api.assist import answer_worker as AW  # noqa: E402
from api.assist import pipeline as P  # noqa: E402
from core.config import get_config, update_config  # noqa: E402
from core.session import get_session, reset_session  # noqa: E402

AUDIO_DIR = Path(__file__).resolve().parents[2] / "tmp" / "e2e_voice"
FAKE_DEVICE_ID = 20002
BLOCK = 1024
TARGET_SR = 16000


# --------------------------------------------------------------------------
# 用例：10 条真实面试官问法，覆盖八股 / 项目 / 实习 / 陈述 / 口语引题 / 设计
# --------------------------------------------------------------------------
CASES: list[dict] = [
    {
        "id": "e01_bagu_bplus_tree",
        "desc": "八股 · 索引原理（干净播音腔，基线）",
        "parts": [("MySQL 的 InnoDB 为什么会选用 B+ 树，而不是 B 树或者哈希索引？", 0)],
        "rate": 0,
        "fx": {},
        "truth": "MySQL 的 InnoDB 为什么会选用 B+ 树，而不是 B 树或者哈希索引？",
        "terms": [["B+树", "B+ 树", "B加树", "b+树"], ["哈希", "hash", "哈希索引"]],
        "points": [["树高", "层数", "高度"], ["磁盘", "IO", "io"], ["范围查询", "顺序", "区间"]],
        "questions": 1,
    },
    {
        "id": "e02_hybrid_rerank_term",
        "desc": "八股 · 中英混术语（电话带宽 8k，考术语误听）",
        "parts": [("你们这个 hybrid search 的链路，reranker 之后还会不会再过一层 BM25 的分数融合？", 0)],
        "rate": 4,
        "fx": {"telephone": True},
        "truth": "你们这个 hybrid search 的链路，reranker 之后还会不会再过一层 BM25 的分数融合？",
        "terms": [
            ["hybrid search", "hybrid", "混合检索"],
            ["reranker", "rerank", "re ranker", "重排"],
            ["BM25", "bm25", "b m 25"],
        ],
        "points": [["融合", "加权", "合并"], ["排序", "重排", "score", "打分"]],
        "questions": 1,
    },
    {
        "id": "e03_project_push",
        "desc": "项目拷打 · 追问调优对象（快语速）",
        "parts": [("你说你做了检索效果优化，那你调的到底是框架参数，还是 RAG 那边的召回参数？", 0)],
        "rate": 5,
        "fx": {"keyboard": 0.02},
        "truth": "你说你做了检索效果优化，那你调的到底是框架参数，还是 RAG 那边的召回参数？",
        "terms": [["框架"], ["RAG", "rag", "R A G"], ["召回", "recall"]],
        "points": [["chunk", "切片", "分段"], ["top", "召回数", "k 值", "名额"], ["评测", "指标", "验证"]],
        "questions": 1,
    },
    {
        "id": "e04_intern_shopee",
        "desc": "实习拷打 · 开放问（背景人声，轻混响）",
        "parts": [("你在虾皮实习那段时间，具体负责哪一块，能展开讲讲吗？", 0)],
        "rate": 0,
        "fx": {"babble": 0.05, "reverb": 0.25},
        "truth": "你在虾皮实习那段时间，具体负责哪一块，能展开讲讲吗？",
        "terms": [["虾皮", "shopee", "Shopee", "下皮", "瞎皮"]],
        "points": [["业务", "场景", "需求"], ["负责", "做了", "承担"], ["结果", "效果", "指标"]],
        "questions": 1,
    },
    {
        "id": "e05_statement_push",
        "desc": "陈述式提问 · 无问号（考「不丢题」）",
        "parts": [("我看你这个接口 QPS 也不高，为什么还要做这么多层缓存。", 0)],
        "rate": 2,
        "fx": {"lowpass": 3200},
        "truth": "我看你这个接口 QPS 也不高，为什么还要做这么多层缓存。",
        "terms": [["QPS", "qps", "Q P S", "并发"]],
        "points": [["峰值", "毛刺", "突发"], ["延迟", "响应时间", "rt"], ["热点", "缓存穿透", "命中率"]],
        "questions": 1,
    },
    {
        "id": "e06_oral_lead_in",
        "desc": "口语引题 · 极短（历史漏题原句）",
        "parts": [("嗯，那我问一下你，之前实习的工作。", 0)],
        "rate": 3,
        "fx": {"hum": 0.01},
        "truth": "嗯，那我问一下你，之前实习的工作。",
        "terms": [["实习"]],
        "points": [["实习", "公司", "团队"], ["做", "负责", "承担"]],
        "questions": 1,
    },
    {
        "id": "e07_design_timeout",
        "desc": "设计排障 · 慢速清楚（考答案结构）",
        "parts": [("线上突然出现大量接口超时，你会从哪几个方向去排查？", 0)],
        "rate": -2,
        "fx": {},
        "truth": "线上突然出现大量接口超时，你会从哪几个方向去排查？",
        "terms": [["超时", "timeout"], ["排查", "定位"]],
        "points": [["监控", "指标", "日志"], ["下游", "依赖", "数据库"], ["线程", "连接池", "GC", "资源"]],
        "questions": 1,
    },
    {
        "id": "e08_metric_number",
        "desc": "数字细节 · 追问量化（键鼠噪声，数字易错）",
        "parts": [("你刚才说召回率提升了，具体从多少提到多少，怎么测出来的？", 0)],
        "rate": 1,
        "fx": {"keyboard": 0.03, "wobble": 0.1},
        "truth": "你刚才说召回率提升了，具体从多少提到多少，怎么测出来的？",
        "terms": [["召回率", "recall", "召回"]],
        "points": [["多少", "百分", "%", "个点"], ["测", "评测集", "标注", "样本"]],
        "questions": 1,
    },
    {
        "id": "e09_cut_by_pause",
        "desc": "句中 1.0s 停顿（VAD 必切，考粘合不拆题）",
        "parts": [
            ("我先说下我们现在的方案是自研检索加多路重排，", 1000),
            ("你觉得这种方案在多跳问答上的短板在哪？", 0),
        ],
        "rate": 0,
        "fx": {},
        "truth": "我先说下我们现在的方案是自研检索加多路重排，你觉得这种方案在多跳问答上的短板在哪？",
        "terms": [["多跳", "multi-hop", "多跳问答"], ["短板", "问题", "缺点", "不足"]],
        "points": [["多跳", "跨文档", "链式"], ["召回", "覆盖", "漏"], ["评测", "难", "成本"]],
        "questions": 1,
    },
    {
        "id": "e10_fast_two_questions",
        "desc": "快语速连问两题（考拆分与不吞题）",
        "parts": [("你们平时怎么做检索评测？用的大模型是哪家的？", 0)],
        "rate": 8,
        "fx": {"speed": 1.05},
        "truth": "你们平时怎么做检索评测？用的大模型是哪家的？",
        "terms": [["评测", "评估", "评"], ["模型", "大模型", "LLM"]],
        "points": [["评测", "指标", "标注"], ["模型", "哪家", "deepseek", "gpt"]],
        "questions": 2,
    },
]


# --------------------------------------------------------------------------
# 音频合成：SAPI 分句 + 零样本拼接停顿 + 真实会议扰动
# --------------------------------------------------------------------------
def _read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path)) as w:
        sr = w.getframerate()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
        if w.getnchannels() > 1:
            data = data.reshape(-1, w.getnchannels()).mean(axis=1)
    return data, sr


def _write_wav(path: Path, audio: np.ndarray, sr: int = TARGET_SR) -> None:
    pcm = np.clip(audio, -1.0, 1.0)
    pcm = (pcm * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _synth(text: str, out_path: Path, rate: int = 0) -> None:
    from scripts.gen_tts_dirty_cases import _synthesize

    _synthesize(text, out_path, rate=rate)


def _trim(audio: np.ndarray, sr: int, floor: float = 0.02, margin_ms: int = 40) -> np.ndarray:
    idx = np.where(np.abs(audio) > floor)[0]
    if idx.size == 0:
        return audio[:0]
    margin = int(sr * margin_ms / 1000)
    return audio[max(0, int(idx[0]) - margin) : min(len(audio), int(idx[-1]) + margin)]


def _resample(audio: np.ndarray, sr: int, target: int = TARGET_SR) -> np.ndarray:
    if sr == target or audio.size == 0:
        return audio
    from math import gcd

    from scipy.signal import resample_poly

    g = gcd(sr, target)
    return resample_poly(audio, target // g, sr // g).astype(np.float32)


def _apply_fx(audio: np.ndarray, fx: dict) -> np.ndarray:
    """真实会议条件扰动。任何一个扰动失败都不该让整轮评测挂掉。"""
    from scripts.gen_tts_dirty_cases import (
        _babble,
        _hum,
        _keyboard,
        _lowpass,
        _reverb,
        _time_stretch,
        _wobble,
    )

    out = audio
    if not fx:
        return out
    try:
        if fx.get("speed"):
            out = _time_stretch(out, float(fx["speed"]))
        if fx.get("lowpass"):
            out = _lowpass(out, TARGET_SR, float(fx["lowpass"]))
        if fx.get("reverb"):
            out = _reverb(out, TARGET_SR, rt60=0.35, wet=float(fx["reverb"]))
        if fx.get("telephone"):
            out = _telephone_wrap(out)
        if fx.get("babble"):
            out = out + _babble(len(out), TARGET_SR, gain=float(fx["babble"]))
        if fx.get("keyboard"):
            out = out + _keyboard(len(out), TARGET_SR, gain=float(fx["keyboard"]))
        if fx.get("hum"):
            out = out + _hum(len(out), TARGET_SR, gain=float(fx["hum"]))
        if fx.get("wobble"):
            out = _wobble(out, TARGET_SR, amount=float(fx["wobble"]))
    except Exception as exc:  # noqa: BLE001
        print(f"  ! fx skipped ({exc})")
    return out.astype(np.float32)


def _telephone_wrap(audio: np.ndarray) -> np.ndarray:
    from scripts.gen_tts_dirty_cases import _telephone

    return _telephone(audio, TARGET_SR)


def build_case(case: dict) -> tuple[Path, float]:
    pieces: list[np.ndarray] = []
    with tempfile.TemporaryDirectory() as td:
        for idx, (text, pause_ms) in enumerate(case["parts"]):
            raw = Path(td) / f"p{idx}.wav"
            _synth(text, raw, rate=int(case.get("rate", 0)))
            audio, sr = _read_wav(raw)
            pieces.append(_resample(_trim(audio, sr), sr))
            if pause_ms > 0:
                pieces.append(np.zeros(int(TARGET_SR * pause_ms / 1000), dtype=np.float32))
    body = np.concatenate(pieces) if pieces else np.zeros(0, dtype=np.float32)
    body = _apply_fx(body, case.get("fx") or {})
    lead = np.zeros(int(TARGET_SR * 0.2), dtype=np.float32)
    # 尾静音必须 > VAD 的 silence_duration（0.8s），否则这一段永远等不到
    # 自然结算，只能靠 stop_flush 兜底 —— 那样测出来的「说完→成题」全是假的，
    # 而且会把 assembler 的粘合逻辑掩护过去（本脚本第一版就栽在这）。
    tail = np.zeros(int(TARGET_SR * 1.4), dtype=np.float32)
    out = np.concatenate([lead, body, tail])
    peak = float(np.abs(out).max() or 0.0)
    if peak > 0:
        out = out / peak * 0.7
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    path = AUDIO_DIR / f"{case['id']}.wav"
    _write_wav(path, out)
    return path, round(len(body) / TARGET_SR, 2)


# --------------------------------------------------------------------------
# 链路：假采集按真实节奏喂音频，拦住成题事件，再真实答题
# --------------------------------------------------------------------------
class FakeCapture:
    """按真实时间节奏吐出音频块，替代麦克风采集。"""

    SAMPLE_RATE = TARGET_SR

    def __init__(self, audio: np.ndarray, sample_rate: int):
        self._audio = audio.astype(np.float32)
        self._sr = int(sample_rate)
        self._running = False
        self._emitted = 0
        self._t0 = 0.0
        self.exhausted = False
        # 音频真正开始播的时刻。pipeline 启动（加载 STT、建 WS）要几秒，
        # 用脚本起跑时刻当基准会把这段启动时间算进 STT 延迟里，必须用这个。
        self.started_at = 0.0

    def start(self, device_id=None, owner=None, **_kw):
        self._running = True
        self._t0 = time.monotonic()
        self.started_at = self._t0
        self._emitted = 0
        self.exhausted = False
        return True

    def stop(self, owner=None, clear_queue: bool = True, **_kw):
        self._running = False

    def is_running(self) -> bool:
        return self._running

    def capture_stats_snapshot(self) -> dict:
        return {"device_id": FAKE_DEVICE_ID, "running": self._running, "peak": 0.5}

    def drain_audio_chunks(self, timeout: float = 0.1, max_chunks: int = 6):
        if not self._running:
            return []
        elapsed = time.monotonic() - self._t0
        due = int(elapsed * self._sr) // BLOCK
        total_blocks = len(self._audio) // BLOCK
        due = min(due, total_blocks)
        if due <= self._emitted:
            if self._emitted >= total_blocks:
                self.exhausted = True
                return []
            time.sleep(min(0.02, max(0.0, timeout)))
            return []
        count = min(max_chunks, due - self._emitted)
        chunks = []
        for _ in range(count):
            start = self._emitted * BLOCK
            chunks.append(self._audio[start : start + BLOCK].copy())
            self._emitted += 1
        if self._emitted >= total_blocks:
            self.exhausted = True
        return chunks


class PublishSniffer(logging.Handler):
    """抓 `ASR publish=` 与 `INTERVIEWER_ASR_SEGMENT`。

    发布时刻用 record.created（毫秒级），转写耗时用链路自己打点的 stt=ms ——
    两个数字互相独立，端到端测量出错时能用日志里的 stt 交叉验证。
    """

    _SEG_RE = re.compile(
        r"INTERVIEWER_ASR_SEGMENT flush_reason=(\S+) queue_delay_ms=(\d+) raw=([\d.]+)s stt=(\d+)ms"
    )

    def __init__(self):
        super().__init__()
        self.times: list[float] = []
        self.texts: list[str] = []
        self.segments: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001
            return
        m = re.search(r"ASR publish='(.*)'$", msg)
        if m:
            self.times.append(record.created)
            self.texts.append(m.group(1))
            return
        s = self._SEG_RE.search(msg)
        if s:
            self.segments.append(
                {
                    "flush_reason": s.group(1),
                    "queue_ms": int(s.group(2)),
                    "audio_sec": float(s.group(3)),
                    "stt_ms": int(s.group(4)),
                }
            )


@dataclass
class Turn:
    text: str
    meta: dict
    at: float                      # 成题时刻（monotonic）
    first_chunk_at: float | None = None
    done_at: float | None = None
    chunks: list[str] = field(default_factory=list)
    error: str = ""
    prompt_tokens: int = 0
    cache_hit_tokens: int = 0

    @property
    def answer(self) -> str:
        return "".join(self.chunks).strip()


class AnswerRunner:
    """真实走 process_question_parallel：KB 检索、prompt 装配、流式、后处理全真的。

    只把落库那一步（flush_commit）掐掉 —— 评测不能往正式 knowledge.db 写脏数据，
    其余每一行都是线上代码。首字时刻取第一个 answer_chunk 广播时间。
    """

    def __init__(self, model_idx: int, model_name: str):
        self.model_idx = model_idx
        self.model_name = model_name
        self._lock = threading.Lock()
        self._seq = 0
        self.turns: list[Turn] = []

    def make_deps(self, turn: Turn) -> Any:
        cfg = get_config()
        model_cfg = cfg.models[self.model_idx]

        def _broadcast(data: dict) -> None:
            if data.get("type") == "answer_chunk" and turn.first_chunk_at is None:
                turn.first_chunk_at = time.monotonic()
            if data.get("type") == "answer_chunk":
                turn.chunks.append(str(data.get("chunk") or ""))
            if data.get("type") == "answer_done":
                turn.done_at = time.monotonic()

        return AW.AnswerWorkerDeps(
            abort_check=lambda: False,
            is_session_current=lambda _v: True,
            flush_commit=lambda _seq, _fn: None,  # 不落库
            mark_seq_skipped=lambda _seq: None,
            submit_knowledge_record=lambda *_a: True,
            broadcast=_broadcast,
            logger=logging.getLogger("interview"),
            error_logger=logging.getLogger("interview"),
            start_abort_check=lambda: False,
            model_cfg_snapshot=model_cfg,
            config_snapshot=cfg,
        )

    def run(self, turn: Turn) -> None:
        with self._lock:
            self._seq += 1
            seq = self._seq
        deps = self.make_deps(turn)
        task = (turn.text, None, False, "conversation_mic", dict(turn.meta))
        try:
            AW.process_question_parallel(task, seq, self.model_idx, 1, deps)
        except Exception as exc:  # noqa: BLE001
            turn.error = f"{type(exc).__name__}: {exc}"[:200]
        finally:
            if turn.done_at is None:
                turn.done_at = time.monotonic()


def _wait_and_answer(
    case: dict,
    audio: np.ndarray,
    sr: int,
    runner: AnswerRunner,
    *,
    settle_sec: float = 3.2,
    deadline_sec: float = 60.0,
) -> tuple[list[Turn], PublishSniffer, float, float]:
    """喂音频 → 等成题 → 每题一个线程真实答题。返回题、发布记录与时间基准。"""
    fake = FakeCapture(audio, sr)
    sniffer = PublishSniffer()
    logging.getLogger("interview").addHandler(sniffer)

    pending: list[Turn] = []
    threads: list[threading.Thread] = []
    orig_capture = P.audio_capture
    orig_loopback = P._device_is_loopback
    orig_submit = P._asr_state.submit_answer_task

    t0 = time.monotonic()
    # record.created 是 wall clock，monotonic 之间差一个常量；t0 时刻采样一次即可
    wall_offset = time.time() - t0

    def _on_question(task) -> bool:
        text = task[0] if task else ""
        meta = task[4] if len(task) > 4 and isinstance(task[4], dict) else {}
        turn = Turn(text=text, meta=dict(meta), at=time.monotonic())
        pending.append(turn)
        th = threading.Thread(target=runner.run, args=(turn,), daemon=True)
        threads.append(th)
        th.start()
        return True

    try:
        reset_session()
        P.audio_capture = fake
        P._device_is_loopback = lambda _id: False
        P._asr_state.submit_answer_task = _on_question
        P._asr_state.reset_pending_group()
        P._asr_state.reset_merge_buffer()
        P._utterance_assembler.reset()
        P.start_nonblocking(FAKE_DEVICE_ID)

        started = time.monotonic()
        last_count = 0
        last_change = time.monotonic()
        while time.monotonic() - started < deadline_sec:
            if len(pending) != last_count:
                last_count = len(pending)
                last_change = time.monotonic()
            if fake.exhausted and pending and time.monotonic() - last_change >= settle_sec:
                # 音频喂完且成题安静了：等答案跑完再收工
                if all(not th.is_alive() for th in threads):
                    break
            elif fake.exhausted and not pending and time.monotonic() - started > len(audio) / sr + settle_sec + 4:
                break
            time.sleep(0.08)
    finally:
        with contextlib.suppress(Exception):
            P.stop_interview_loop()
        time.sleep(0.3)
        P.audio_capture = orig_capture
        P._device_is_loopback = orig_loopback
        P._asr_state.submit_answer_task = orig_submit
        logging.getLogger("interview").removeHandler(sniffer)

    for th in threads:
        th.join(timeout=90)
    return pending, sniffer, fake.started_at or t0, wall_offset


# --------------------------------------------------------------------------
# 评判
# --------------------------------------------------------------------------
_PUNCT_RE = re.compile(r"[\s，。？！、；：,.?!;:\"'（）()《》\-—…~`*#]+")


def _norm(text: str) -> str:
    return _PUNCT_RE.sub("", (text or "").lower())


def _edit_distance(a: str, b: str) -> int:
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def cer(truth: str, hyp: str) -> float:
    t, h = _norm(truth), _norm(hyp)
    if not t:
        return 0.0
    return _edit_distance(t, h) / len(t)


def hit_groups(text: str, groups: list[list[str]]) -> tuple[int, list[str]]:
    """同义词组命中：每组命中任意一个变体即可，返回 (命中组数, 缺失组描述)。"""
    flat = _norm(text)
    if not groups:
        return 0, []
    hit = 0
    miss: list[str] = []
    for group in groups:
        if any(_norm(alias) and _norm(alias) in flat for alias in group):
            hit += 1
        else:
            miss.append("/".join(group[:2]))
    return hit, miss


_AI_CLICHE = (
    "首先", "其次", "最后", "综上所述", "总的来说", "总之",
    "需要注意的是", "值得一提的是", "在当今", "随着", "作为一名", "我认为",
    "这个问题很好", "很好的问题", "让我", "我们可以从", "三个方面", "以下几点",
)


def content_metrics(answer: str, question: str, points: list[list[str]]) -> dict:
    body = answer.strip()
    headings = len(re.findall(r"(?m)^#{2,4}\s", body))
    cliches = [w for w in _AI_CLICHE if w in body]
    head = body[:60]
    restated = bool(_norm(question)[:12]) and _norm(question)[:12] in _norm(head)
    point_hit, point_miss = hit_groups(body, points)
    return {
        "chars": len(_norm(body)),
        "headings": headings,
        "cliches": cliches,
        "restated_question": restated,
        "points_hit": point_hit,
        "points_total": len(points),
        "points_miss": point_miss,
    }


_JUDGE_PROMPT = """你是面试辅导的严格评审。给你三样东西：面试官真正说的话、系统语音识别听到的版本、
候选人的口述回答草稿。按四个维度打 1-10 分，宁可打低不要客套。只输出 JSON。

评分标准：
- accuracy 准确性：技术事实是否正确，是否回答了**面试官真正问的那件事**。
  如果回答是在答一个听错的题目（例如真实问题是「怎么检索评测」，被听成「怎么做前体前屈」，
  回答就着错题海答），accuracy 必须 ≤2，并在 flaws 第一条写明「听错题干导致答非所问」。
  答非所问但技术内容自洽，也最多 3 分。
- depth 深度：有没有机制层面的解释、具体参数/取舍/坑，还是只有名词堆砌。名词堆砌上限 5 分。
- spoken 口语化：像不像真人现场说出来的话。出现小标题、条目罗列、书面总结段、
  "首先其次最后"、口播式排比（"第一块…第二块…"）要扣 3 分以上。
- targeted 针对性：有没有正面回答这一问，而不是讲通用大道理或转成项目自荐。

flaws 写具体硬伤（最多 3 条，每条 20 字内），不要写"可以更深入"这种空话。
听错、漏句这类系统问题必须写进 flaws。
输出格式：
{"accuracy": 0, "depth": 0, "spoken": 0, "targeted": 0, "flaws": ["..."]}"""


def _extract_json(raw: str) -> dict:
    """模型偶尔会把 JSON 写坏（截断、前后带解释），这里尽量抢救出四个分数。"""
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("empty judge response")
    candidates = [raw]
    start, end = raw.find("{"), raw.rfind("}")
    if start >= 0 and end > start:
        candidates.append(raw[start : end + 1])
    for cand in candidates:
        try:
            data = json.loads(cand)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            continue
    # 兜底：逐个字段正则抓，flaws 抓不到就留空
    out: dict = {}
    for key in ("accuracy", "depth", "spoken", "targeted"):
        m = re.search(rf'"{key}"\s*:\s*(\d+)', raw)
        if m:
            out[key] = int(m.group(1))
    if not out:
        raise ValueError(f"unparsable judge response: {raw[:80]}")
    out["flaws"] = []
    return out


def judge(question: str, answer: str, model, truth: str = "") -> dict:
    from services.llm.streaming import get_client_for_model

    client = get_client_for_model(model)
    user_msg = (
        f"【面试官真正说的话】\n{truth or question}\n\n"
        f"【系统语音识别听到的】\n{question}\n\n"
        f"【候选人回答】\n{answer}"
    )
    last_err = ""
    for _attempt in range(2):
        try:
            resp = client.chat.completions.create(
                model=model.model,
                messages=[
                    {"role": "system", "content": _JUDGE_PROMPT},
                    {"role": "user", "content": user_msg},
                ],
                temperature=0.0,
                # 400 会在 flaws 写长时把 JSON 截断，导致整题打分丢失
                max_tokens=900,
                response_format={"type": "json_object"},
            )
            raw = (resp.choices[0].message.content or "").strip()
            data = _extract_json(raw)
            out = {k: int(data.get(k) or 0) for k in ("accuracy", "depth", "spoken", "targeted")}
            if not any(out.values()):
                raise ValueError(f"all-zero judge scores: {raw[:60]}")
            out["flaws"] = [str(x)[:40] for x in (data.get("flaws") or [])][:3]
            return out
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"[:120]
    return {"error": last_err}


def _pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    data = sorted(values)
    idx = min(len(data) - 1, max(0, int(round((len(data) - 1) * q))))
    return data[idx]


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def _find_model(name: str) -> tuple[int, Any]:
    cfg = get_config()
    target = (name or "").strip().lower()
    for idx, m in enumerate(cfg.models):
        if (m.name or "").lower() == target and getattr(m, "enabled", True):
            return idx, m
    raise SystemExit(f"模型 {name!r} 不存在或未启用")


def run_case(case: dict, runner: AnswerRunner, model, judge_on: bool) -> dict:
    path, body_sec = build_case(case)
    audio, sr = _read_wav(path)
    turns, sniffer, t0, wall_offset = _wait_and_answer(case, audio, sr, runner)

    # 时间基准 t0 = 音频真正开始播的时刻（不是脚本起跑时刻）。
    # 说话结束 = t0 + 0.2s 前导静音 + 正文时长（尾部 0.6s 静音不算说话）。
    total_sec = len(audio) / sr
    speech_end_rel = 0.2 + body_sec

    publish_rel = [round(ts - (t0 + wall_offset), 2) for ts in sniffer.times]
    question_rel = [round(t.at - t0, 2) for t in turns]
    asr_text = " ".join(sniffer.texts) if sniffer.texts else ""

    first = turns[0] if turns else None
    timing = {
        "speech_end_sec": round(speech_end_rel, 2),
        "audio_sec": round(total_sec, 2),
        "segments": len(sniffer.segments),
        "segment_detail": sniffer.segments,
        # 链路自报：队列等待 + 转写耗时，与下面的端到端测量互为校验
        "queue_ms": sum(s["queue_ms"] for s in sniffer.segments),
        "stt_logged_ms": sum(s["stt_ms"] for s in sniffer.segments),
        "publish_rel": publish_rel,
        "question_rel": question_rel,
        # 多段（句中停顿被 VAD 切开）时用「最后一段发布」对「最后一句说完」，
        # 否则拿首段发布去减整段结束时间会算出负数，看起来像 STT 提前返回。
        "stt_latency": round(publish_rel[-1] - speech_end_rel, 2) if publish_rel else None,
        "assemble_latency": (
            round(question_rel[-1] - publish_rel[-1], 2) if publish_rel and question_rel else None
        ),
        "ttft_ms": (
            int((first.first_chunk_at - first.at) * 1000) if first and first.first_chunk_at else None
        ),
        "e2e_first_char": (
            round(first.first_chunk_at - t0 - speech_end_rel, 2) if first and first.first_chunk_at else None
        ),
        "total_ms": (
            int((first.done_at - first.at) * 1000) if first and first.done_at else None
        ),
    }

    asr = {
        "text": asr_text,
        "cer": round(cer(case["truth"], asr_text), 4) if asr_text else None,
        "term_hit": 0,
        "term_total": len(case.get("terms") or []),
        "term_miss": [],
    }
    if asr_text:
        hit, miss = hit_groups(asr_text, case.get("terms") or [])
        asr["term_hit"] = hit
        asr["term_miss"] = miss

    items = []
    for turn in turns:
        cm = content_metrics(turn.answer, turn.text, case.get("points") or [])
        score = (
            judge(turn.text, turn.answer, model, truth=case["truth"]) if judge_on and turn.answer else {}
        )
        items.append(
            {
                "question": turn.text,
                "answer": turn.answer,
                "error": turn.error,
                "prompt_tokens": turn.prompt_tokens,
                **cm,
                "judge": score,
            }
        )

    return {
        "id": case["id"],
        "desc": case["desc"],
        "path": str(path),
        "expected_questions": case.get("questions"),
        "actual_questions": len(turns),
        "questions": items,
        "asr": asr,
        "timing": timing,
        "truth": case["truth"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="端到端严格评测：TTS → STT → 成题 → 答题")
    parser.add_argument("--only", default="", help="只跑 id 含该子串的用例")
    parser.add_argument("--model", default="ds", help="答题/打分模型名（默认 ds，公网 DeepSeek）")
    parser.add_argument("--no-judge", action="store_true", help="跳过 LLM 打分（只跑指标）")
    parser.add_argument("--json-out", default="")
    parser.add_argument("--md-out", default="")
    parser.add_argument(
        "--judge-only",
        default="",
        help="读取已有结果 JSON，只补跑 LLM 打分并重写报告（不重跑语音链路）",
    )
    parser.add_argument("--no-fx", action="store_true", help="关闭所有音频扰动（定位失真来源用）")
    parser.add_argument("--rate", type=int, default=None, help="覆盖语速（SAPI rate，-10~10）")
    parser.add_argument("--rejudge", action="store_true", help="配合 --judge-only：已有的打分也重跑")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args(argv)

    if args.list:
        for c in CASES:
            print(f'{c["id"]:<28} {c["desc"]}')
        return 0

    model_idx, model = _find_model(args.model)
    update_config({"active_model": model_idx})

    if args.judge_only:
        data = json.loads(Path(args.judge_only).read_text(encoding="utf-8"))
        for res in data:
            for item in res.get("questions") or []:
                if not item.get("answer"):
                    continue
                old = item.get("judge") or {}
                if not args.rejudge and old.get("accuracy") is not None and "error" not in old:
                    continue
                item["judge"] = judge(
                    item["question"], item["answer"], model, truth=res.get("truth") or ""
                )
                j = item["judge"]
                print(
                    f'{res["id"]} 准{j.get("accuracy")}/深{j.get("depth")}/'
                    f'口{j.get("spoken")}/针{j.get("targeted")} {j.get("error") or ""}',
                    flush=True,
                )
        Path(args.judge_only).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        _write_report(data, args.md_out or str(_default_md_path("")))
        return 0

    cases = [c for c in CASES if not args.only or args.only in c["id"]]
    if args.no_fx or args.rate is not None:
        patched = []
        for c in cases:
            c = dict(c)
            if args.no_fx:
                c["fx"] = {}
            if args.rate is not None:
                c["rate"] = args.rate
            patched.append(c)
        cases = patched
    runner = AnswerRunner(model_idx, model.name)

    print(f"模型 {model.name} ({model.model})，用例 {len(cases)} 条\n", flush=True)
    results: list[dict] = []
    for case in cases:
        print(f'== {case["id"]}  {case["desc"]}', flush=True)
        t_start = time.monotonic()
        try:
            res = run_case(case, runner, model, not args.no_judge)
        except Exception as exc:  # noqa: BLE001
            print(f"   !! 运行失败: {type(exc).__name__}: {exc}", flush=True)
            res = {"id": case["id"], "desc": case["desc"], "fatal": f"{type(exc).__name__}: {exc}"}
        res["wall_sec"] = round(time.monotonic() - t_start, 1)
        results.append(res)

        if "fatal" in res:
            continue
        timing, asr = res["timing"], res["asr"]
        print(
            f'   ASR : CER={asr["cer"]}  术语{asr["term_hit"]}/{asr["term_total"]}'
            f'  段{timing["segments"]}  题数 {res["actual_questions"]}/{res["expected_questions"]}',
            flush=True,
        )
        print(
            f'   速度: STT {timing["stt_latency"]}s（链路自报 {timing["queue_ms"]}ms 排队 + '
            f'{timing["stt_logged_ms"]}ms 转写）| 成题 +{timing["assemble_latency"]}s | '
            f'首字 {timing["ttft_ms"]}ms | 说完→首字 {timing["e2e_first_char"]}s',
            flush=True,
        )
        print(f'   ASR文本: {asr["text"][:80]}', flush=True)
        if asr["term_miss"]:
            print(f'   漏术语: {asr["term_miss"]}', flush=True)
        for item in res["questions"]:
            j = item.get("judge") or {}
            jtxt = (
                f' 判分 准{j.get("accuracy")}/深{j.get("depth")}/口{j.get("spoken")}/针{j.get("targeted")}'
                if j and "error" not in j
                else ""
            )
            print(
                f'   - {item["chars"]}字 #{item["headings"]} 要点{item["points_hit"]}/'
                f'{item["points_total"]}{jtxt}',
                flush=True,
            )
            if j.get("flaws"):
                print(f'     硬伤: {" / ".join(j["flaws"])}', flush=True)

    _write_report(results, args.md_out or str(_default_md_path(args.only)))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


def _default_md_path(only: str) -> Path:
    """单例复跑不覆盖主报告 —— 否则调一次 e10 就把 10 例汇总冲掉了。"""
    suffix = f"_{only}" if only else ""
    return Path(__file__).resolve().parents[2] / "log" / f"bench_e2e_voice{suffix}.md"


def _write_report(results: list[dict], md_out: str) -> None:
    ok = [r for r in results if "fatal" not in r]
    lines = ["# 端到端评测：TTS → STT → 成题 → 答题", ""]
    lines.append(f"用例 {len(results)} 条，有效 {len(ok)} 条。")
    lines.append("")

    ttfts = [r["timing"]["ttft_ms"] for r in ok if r["timing"].get("ttft_ms")]
    e2es = [r["timing"]["e2e_first_char"] for r in ok if r["timing"].get("e2e_first_char") is not None]
    stts = [r["timing"]["stt_latency"] for r in ok if r["timing"].get("stt_latency") is not None]
    cers = [r["asr"]["cer"] for r in ok if r["asr"].get("cer") is not None]
    if ttfts:
        lines.append("## 汇总")
        lines.append("")
        lines.append(f'- 首字（成题→屏幕）：p50 **{_pct(ttfts, 0.5):.0f}ms**，p90 {_pct(ttfts, 0.9):.0f}ms')
        if e2es:
            lines.append(f'- 说完→首字：p50 **{_pct(e2es, 0.5):.2f}s**，max {max(e2es):.2f}s')
        if stts:
            lines.append(f'- STT（说完→发布）：p50 **{_pct(stts, 0.5):.2f}s**，max {max(stts):.2f}s')
        if cers:
            lines.append(f'- ASR 字错率：p50 **{_pct(cers, 0.5) * 100:.1f}%**，max {max(cers) * 100:.1f}%')
        chars = [i["chars"] for r in ok for i in r["questions"] if i["chars"]]
        if chars:
            lines.append(f'- 答案字数：中位 **{int(_pct(chars, 0.5))}**（{min(chars)}–{max(chars)}）')
        heads = [i["headings"] for r in ok for i in r["questions"]]
        if heads:
            lines.append(f'- `##` 小标题：{sum(heads)} 个 / {len(heads)} 题，有标题 {sum(1 for h in heads if h)} 题')
        judged = [i["judge"] for r in ok for i in r["questions"] if i.get("judge") and "error" not in i["judge"]]
        if judged:
            for key, label in (("accuracy", "准确性"), ("depth", "深度"), ("spoken", "口语化"), ("targeted", "针对性")):
                vals = [j[key] for j in judged if j.get(key) is not None]
                if vals:
                    lines.append(f'- 评审{label}：均分 **{sum(vals) / len(vals):.1f}**（min {min(vals)}）')
            low = [(i["question"][:24], i["judge"]) for r in ok for i in r["questions"] if i.get("judge") and "error" not in i["judge"] and i["judge"].get("accuracy", 10) <= 5]
            if low:
                lines.append("")
                lines.append("**准确性 ≤5 的题**：")
                for q, j in low:
                    lines.append(f'- `{q}` — {" / ".join(j.get("flaws") or [])}')
        lines.append("")

    lines.append("## 明细")
    lines.append("")
    lines.append("| 用例 | 题数 | 段 | CER | 术语 | STT | 成题 | 首字 | 说完→首字 | 字数 | 判分 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in results:
        if "fatal" in r:
            lines.append(f'| {r["id"]} | — | — | — | — | — | — | — | — | 运行失败 |')
            continue
        t = r["timing"]
        a = r["asr"]
        first = r["questions"][0] if r["questions"] else {}
        j = first.get("judge") or {}
        jtxt = f'{j.get("accuracy")}/{j.get("depth")}/{j.get("spoken")}/{j.get("targeted")}' if j and "error" not in j else "—"
        lines.append(
            f'| {r["id"]} | {r["actual_questions"]}/{r["expected_questions"]} | '
            f'{t.get("segments", "—")} | '
            f'{(a["cer"] or 0) * 100:.0f}% | {a["term_hit"]}/{a["term_total"]} | '
            f'{t.get("stt_latency")}s | +{t.get("assemble_latency")}s | {t.get("ttft_ms")}ms | '
            f'{t.get("e2e_first_char")}s | {first.get("chars", "—")} | {jtxt} |'
        )
    lines.append("")

    for r in results:
        if "fatal" in r:
            continue
        lines.append(f'### {r["id"]} · {r["desc"]}')
        lines.append("")
        lines.append(f'- ASR 原文：`{r["asr"]["text"]}`')
        if r["asr"]["term_miss"]:
            lines.append(f'- 漏术语：{", ".join(r["asr"]["term_miss"])}')
        for item in r["questions"]:
            j = item.get("judge") or {}
            lines.append("")
            lines.append(f'**Q**：{item["question"]}')
            lines.append("")
            lines.append(item["answer"] or "（无答案）")
            if j.get("flaws"):
                lines.append("")
                lines.append(f'> 评审硬伤：{" / ".join(j["flaws"])}')
        lines.append("")

    text = "\n".join(lines)
    out = Path(md_out) if md_out else Path(__file__).resolve().parents[2] / "log" / "bench_e2e_voice.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"\n报告写入 {out}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
