from __future__ import annotations

from pathlib import Path
import sys

import numpy as np
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.audio import VADBuffer
from services.audio import AudioCapture
from services.audio import _audio_device_sort_key


def test_vad_flushes_when_max_speech_duration_reached():
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.01,
        silence_duration=99.0,
        min_speech_duration=0.1,
        max_speech_duration=0.5,
    )

    result = vad.feed(np.ones(5, dtype=np.float32) * 0.1)

    assert result is not None
    assert len(result) == 5


def test_vad_rollover_preserves_tail_after_max_speech_flush():
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.01,
        silence_duration=99.0,
        min_speech_duration=0.1,
        max_speech_duration=0.5,
        rollover_duration=0.2,
    )

    first = vad.feed(np.ones(5, dtype=np.float32) * 0.1)
    assert first is not None
    assert len(first) == 5

    vad.feed(np.ones(1, dtype=np.float32) * 0.1)
    pending = vad.pending_audio()

    assert pending is not None
    assert len(pending) == 3


def test_vad_min_speech_duration_drops_short_segment():
    """短于 min_speech_duration 的片段应被丢弃; 长于则保留。

    注意: speech_duration 把尾部静音 padding 也计入 (VADBuffer 既有行为),
    所以这里用 (语音+静音) 总采样数控制阈值两侧。
    """
    # sample_rate=10; min_speech_duration=0.5 -> 阈值 5 采样 (含尾部静音)
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.01,
        silence_duration=0.0,  # 第二静音帧即触发判定
        min_speech_duration=0.5,
    )

    # 2 语音 + 2 静音 = 4 采样 (0.4s < 0.5) -> 丢弃
    vad.feed(np.ones(2, dtype=np.float32) * 0.1)          # 语音帧
    vad.feed(np.zeros(1, dtype=np.float32))               # 静音帧1: 起计时
    dropped = vad.feed(np.zeros(1, dtype=np.float32))     # 静音帧2: 判定 -> 丢弃
    assert dropped is None

    # 4 语音 + 2 静音 = 6 采样 (0.6s >= 0.5) -> 保留
    vad.feed(np.ones(4, dtype=np.float32) * 0.1)          # 语音帧
    vad.feed(np.zeros(1, dtype=np.float32))               # 静音帧1
    kept = vad.feed(np.zeros(1, dtype=np.float32))        # 静音帧2: 判定 -> 保留
    assert kept is not None
    assert len(kept) == 6


def test_vad_preroll_preserves_leading_audio_before_voice_threshold():
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.01,
        silence_duration=0.0,
        min_speech_duration=0.2,
        preroll_duration=0.2,
    )

    vad.feed(np.ones(1, dtype=np.float32) * 0.005)       # 预卷帘静音/低声
    vad.feed(np.ones(2, dtype=np.float32) * 0.1)         # 开始说话
    vad.feed(np.zeros(1, dtype=np.float32))              # 触发静音
    kept = vad.feed(np.zeros(1, dtype=np.float32))       # flush

    assert kept is not None
    assert len(kept) == 5


def test_vad_silence_duration_uses_audio_samples_not_wall_clock():
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.01,
        silence_duration=0.2,
        min_speech_duration=0.2,
    )

    vad.feed(np.ones(2, dtype=np.float32) * 0.1)
    assert vad.feed(np.zeros(1, dtype=np.float32)) is None
    kept = vad.feed(np.zeros(1, dtype=np.float32))

    assert kept is not None
    assert len(kept) == 4


def test_audio_capture_push_splits_large_chunk_before_queue():
    capture = AudioCapture()
    large = np.ones(capture.MAX_QUEUE_CHUNK_SAMPLES * 2 + 100, dtype=np.float32) * 0.1

    capture._push(large)

    chunks = capture.drain_audio_chunks(timeout=0.0, max_chunks=10)
    assert len(chunks) == 3
    assert max(len(chunk) for chunk in chunks) == capture.MAX_QUEUE_CHUNK_SAMPLES
    assert sum(len(chunk) for chunk in chunks) == len(large)


def test_audio_capture_stats_snapshot_reports_queue_chunk_and_discontinuity():
    capture = AudioCapture()
    capture._loopback_discontinuity_count = 3
    capture._push(np.ones(1280, dtype=np.float32) * 0.1)

    stats = capture.capture_stats_snapshot()

    assert stats["loopback_discontinuity_count"] == 3
    assert stats["max_queue_chunk_samples"] == 1280
    assert stats["last_queue_chunk_samples"] == 1280


def test_audio_capture_loopback_min_chunk_samples_is_smaller_than_max():
    capture = AudioCapture()

    assert capture.MIN_LOOPBACK_QUEUE_CHUNK_SAMPLES < capture.MAX_QUEUE_CHUNK_SAMPLES


def test_audio_device_sort_keeps_default_loopback_first():
    devices = [
        {"id": 1, "name": "Alpha Mic", "is_loopback": False},
        {"id": 20001, "name": "ZZZ Speakers (系统音频)", "is_loopback": True, "is_default_output": True},
        {"id": 20000, "name": "AAA Monitor (系统音频)", "is_loopback": True, "is_default_output": False},
    ]

    ordered = sorted(devices, key=_audio_device_sort_key)

    assert [item["id"] for item in ordered] == [20001, 20000, 1]


def test_vad_records_segment_energy_for_threshold_calibration():
    """段结算时留档段内能量，用于校准 silence_threshold。

    speech_rms_min 是本段被算作「说话」的最轻一块、silence_rms_max 是被算作
    「静音」的最响一块。阈值若切在两者之间才是合适的；silence_rms_max 贴着
    阈值说明被切掉的是轻声说话（阈值偏高 → 一句话被切成多段）。
    """
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.1,
        silence_duration=0.3,
        min_speech_duration=0.1,
    )

    assert vad.feed(np.full(5, 0.5, dtype=np.float32)) is None
    result = vad.feed(np.zeros(5, dtype=np.float32))  # 尾部静音 0.5s ≥ 0.3s 触发结算

    assert result is not None
    energy = vad.last_segment_energy
    assert energy["speech_rms_min"] == pytest.approx(0.5)
    assert energy["silence_rms_max"] == pytest.approx(0.0)
    assert energy["speech_sec"] == pytest.approx(1.0)  # 5 语音 + 5 尾部静音样本

    # 新段用新的统计，上一段的留档不被覆盖（只有结算时才写 last_segment_energy）
    vad.feed(np.full(5, 0.2, dtype=np.float32))
    assert vad.last_segment_energy["speech_rms_min"] == pytest.approx(0.5)


def test_vad_adaptive_gate_tracks_noise_floor_when_speech_is_loud():
    """嗓门正常时门限跟着底噪走：键盘/风扇这类低能量点击不再切出假语音段。"""
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.02,
        silence_duration=0.3,
        min_speech_duration=0.1,
        adaptive_threshold=True,
        noise_margin_db=6.0,
    )

    for _ in range(6):
        assert vad.feed(np.full(5, 0.02, dtype=np.float32)) is None
    assert vad.feed(np.full(5, 0.4, dtype=np.float32)) is None  # 正常音量说话
    assert vad.is_speaking is True
    assert vad.feed(np.zeros(5, dtype=np.float32)) is not None  # 尾部静音结算

    assert vad.noise_floor() == pytest.approx(0.02, rel=0.2)
    # 门限 = max(0.02, 0.02×10^(6/20)=0.04)，且被语音峰值 0.4×0.5 封顶 → 0.04
    assert vad.current_threshold() == pytest.approx(0.04, rel=0.1)

    # 0.03 的点击低于门限 → 不开段（纯固定阈值下会被当成语音）
    assert vad.feed(np.full(5, 0.03, dtype=np.float32)) is None
    assert vad.is_speaking is False


def test_vad_adaptive_gate_never_rises_above_quiet_speech():
    """低电平场景（2026-11-20 loopback -34dBFS）：底噪 0.0199、语音 0.0201。

    原版按 6dB margin 会把门限抬到 0.0398——比语音还高 6dB，整场听不到人说话。
    所以门限必须被「近期语音峰值 × 0.5」封顶，信噪比不够时退回固定阈值。
    """
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.02,
        silence_duration=0.3,
        min_speech_duration=0.1,
        adaptive_threshold=True,
        noise_margin_db=6.0,
    )

    for _ in range(6):
        assert vad.feed(np.full(5, 0.0199, dtype=np.float32)) is None
    assert vad.noise_floor() == pytest.approx(0.0199, rel=0.05)
    # 还没说过话时没有峰值，门限只能停在固定阈值
    assert vad.current_threshold() == pytest.approx(0.02, rel=0.01)

    assert vad.feed(np.full(5, 0.0201, dtype=np.float32)) is None
    assert vad.is_speaking is True  # 0.2dB 信噪比仍然能开段
    # 开段后仍被峰值封顶，不会把自己后面的话判成静音
    assert vad.current_threshold() <= 0.0201


def test_vad_adaptive_active_threshold_keeps_quiet_tail():
    """开口后门限打折：句尾轻声（「…擦除」）不会被切成静音。"""
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.02,
        silence_duration=1.0,
        min_speech_duration=0.1,
        adaptive_threshold=True,
        active_threshold_ratio=0.65,
    )

    for _ in range(6):
        assert vad.feed(np.full(5, 0.01, dtype=np.float32)) is None
    assert vad.feed(np.full(5, 0.1, dtype=np.float32)) is None
    assert vad.is_speaking is True

    # 0.014 < 固定阈值 0.02，但 > 0.02×0.65=0.013 → 仍算语音
    assert vad.feed(np.full(5, 0.014, dtype=np.float32)) is None
    assert vad.is_speaking is True


def test_vad_adaptive_disabled_keeps_legacy_threshold():
    """开关关掉就是旧行为：门限恒等于 silence_threshold。"""
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.02,
        silence_duration=0.3,
        min_speech_duration=0.1,
        adaptive_threshold=False,
    )

    for _ in range(6):
        vad.feed(np.full(5, 0.02, dtype=np.float32))
    vad.feed(np.full(5, 0.4, dtype=np.float32))
    assert vad.noise_floor() is None
    assert vad.current_threshold() == pytest.approx(0.02)


def test_vad_adaptive_gate_stays_below_heard_quiet_speech():
    """底噪高于固定阈值时门限会抬，但不能抬过「刚说过的最轻声」，否则轻声句被吞。"""
    vad = VADBuffer(
        sample_rate=10,
        silence_threshold=0.02,
        silence_duration=0.3,
        min_speech_duration=0.1,
        adaptive_threshold=True,
        # 12dB margin：底噪 0.0199 → 目标门限 0.0796，故意高过说话声，逼出安全上限
        noise_margin_db=12.0,
    )

    for _ in range(6):
        assert vad.feed(np.full(5, 0.0199, dtype=np.float32)) is None
    assert vad.noise_floor() is not None
    assert vad.current_threshold() == pytest.approx(0.02, rel=0.01)

    # 第一句就说得很轻（0.05）：门限此时还是固定阈值，能开段
    assert vad.feed(np.full(5, 0.05, dtype=np.float32)) is None
    assert vad.is_speaking is True
    assert vad.feed(np.zeros(5, dtype=np.float32)) is not None

    # 0.0199×10^(12/20)=0.0796 会被「最轻声 0.05×0.8=0.04」封顶 → 门限必须 < 0.05
    assert vad.current_threshold() < 0.05
    # 再说一句同样轻的，仍然能被识别
    assert vad.feed(np.full(5, 0.05, dtype=np.float32)) is None
    assert vad.is_speaking is True
