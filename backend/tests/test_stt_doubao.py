from __future__ import annotations

import gzip
import json
import struct
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.stt import engines  # noqa: E402
from services.stt.engines import DoubaoSTT  # noqa: E402


def _server_text_frame(text: str, *, with_sequence: bool = False, is_last: bool = False) -> bytes:
    """构造服务端全量响应帧（gzip JSON）。

    with_sequence=True 时按 header(4)+sequence(4)+size(4)+payload 布局；
    否则按 header(4)+size(4)+payload 布局。is_last 对应 flags 0b0010。
    """
    payload = gzip.compress(
        json.dumps({"result": {"text": text}}, ensure_ascii=False).encode("utf-8")
    )
    flags = (0x01 if with_sequence else 0x00) | (0x02 if is_last else 0x00)
    header = bytes([0x00, (engines.MSG_FULL_SERVER_RESPONSE << 4) | flags, engines.COMPRESSION_GZIP, 0x00])
    prefix = b"\x00\x00\x00\x07" if with_sequence else b""
    return header + prefix + struct.pack(">I", len(payload)) + payload


def test_doubao_stt_does_not_retry_timeout_before_factory_fallback(monkeypatch):
    calls = {"connect": 0, "sleep": []}

    def fake_create_connection(*_args, **_kwargs):
        calls["connect"] += 1
        raise TimeoutError("timed out")

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=fake_create_connection),
    )
    monkeypatch.setattr(engines.time, "sleep", lambda seconds: calls["sleep"].append(seconds))

    engine = DoubaoSTT(api_key="sk-test")

    with pytest.raises(TimeoutError):
        engine.transcribe(np.zeros(1600, dtype=np.float32), sample_rate=16000)

    assert calls["connect"] == 1
    assert calls["sleep"] == []


def test_doubao_stt_leaves_transient_retry_to_factory_fallback(monkeypatch):
    calls = {"connect": 0, "sleep": []}

    class FakeWebSocket:
        def __init__(self):
            self.recv_count = 0

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            self.recv_count += 1
            if self.recv_count == 1:
                return _server_text_frame("你好")
            raise TimeoutError("done")

        def close(self, timeout=3):
            pass

    def fake_create_connection(*_args, **_kwargs):
        calls["connect"] += 1
        if calls["connect"] == 1:
            raise ConnectionError("connection reset")
        return FakeWebSocket()

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=fake_create_connection),
    )
    monkeypatch.setattr(engines.time, "sleep", lambda seconds: calls["sleep"].append(seconds))

    engine = DoubaoSTT(api_key="sk-test")

    with pytest.raises(ConnectionError):
        engine.transcribe(np.zeros(1600, dtype=np.float32), sample_rate=16000)

    assert calls["connect"] == 1
    assert calls["sleep"] == []


# ---------------------------------------------------------------------------
# issue #22：负序号结束包 + 服务端末包立即返回
# ---------------------------------------------------------------------------

def test_last_audio_frame_uses_negative_sequence_with_last_flag():
    frame = engines._build_ws_frame_audio(b"abc", sequence=5, is_last=True)
    assert frame[1] == 0x23  # 音频消息类型 2 << 4 | flags 0b0011
    assert struct.unpack(">i", frame[4:8])[0] == -5
    assert struct.unpack(">I", frame[8:12])[0] == len(frame) - 12

    normal = engines._build_ws_frame_audio(b"abc", sequence=4, is_last=False)
    assert normal[1] == 0x21  # flags 0b0001
    assert struct.unpack(">i", normal[4:8])[0] == 4


def test_full_request_frame_carries_sequence_one():
    frame = engines._build_ws_frame_full_request("app", "")
    assert frame[1] == 0x11  # 全量请求类型 1 << 4 | flags 0b0001
    assert struct.unpack(">i", frame[4:8])[0] == 1


def _decode_full_request(frame: bytes) -> dict:
    size = struct.unpack(">I", frame[8:12])[0]
    return json.loads(gzip.decompress(frame[12: 12 + size]))


def test_full_request_carries_jd_hotwords_as_context():
    """JD 里的英文词走 corpus.context 直传：词表 ID 是跨岗位的固定表，跟不上本场 JD。"""
    frame = engines._build_ws_frame_full_request(
        "app", "table-1", context_hotwords=["PCIE", "RAID", "CI/CD"]
    )
    req = _decode_full_request(frame)
    corpus = req["request"]["corpus"]
    assert corpus["boosting_table_id"] == "table-1"
    assert json.loads(corpus["context"]) == {
        "hotwords": [{"word": "PCIE"}, {"word": "RAID"}, {"word": "CI/CD"}]
    }


def test_full_request_without_jd_hotwords_keeps_corpus_minimal():
    """没有 JD 时不能塞一个空的 context：空的 hotwords 列表对模型没有意义，
    还会占掉直传的 token 预算。"""
    req = _decode_full_request(engines._build_ws_frame_full_request("app", "table-1"))
    assert req["request"]["corpus"] == {"boosting_table_id": "table-1"}

    req2 = _decode_full_request(engines._build_ws_frame_full_request("app", ""))
    assert "corpus" not in req2["request"]


def test_parse_ws_response_supports_frames_with_and_without_sequence():
    for with_seq in (True, False):
        frame = _server_text_frame("你好世界", with_sequence=with_seq, is_last=True)
        msg_type, payload, is_last = engines._parse_ws_response(frame)
        assert msg_type == engines.MSG_FULL_SERVER_RESPONSE
        assert payload["result"]["text"] == "你好世界"
        assert is_last is True

    frame = _server_text_frame("中间结果", with_sequence=True, is_last=False)
    msg_type, payload, is_last = engines._parse_ws_response(frame)
    assert payload["result"]["text"] == "中间结果"
    assert is_last is False


def test_transcribe_returns_immediately_on_server_last_frame(monkeypatch):
    calls = {"recv": 0, "close": 0, "sent": []}

    class FakeWebSocket:
        def send_binary(self, frame):
            calls["sent"].append(frame)

        def settimeout(self, _timeout):
            pass

        def recv(self):
            calls["recv"] += 1
            if calls["recv"] == 1:
                return _server_text_frame("RAG 的召回怎么优化", with_sequence=True, is_last=True)
            raise AssertionError("server last frame should end the recv loop")

        def close(self, timeout=3):
            calls["close"] += 1

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    audio = np.zeros(16000, dtype=np.float32)  # 1s → 5 个 200ms 音频包
    text = engine.transcribe(audio, sample_rate=16000)

    assert "RAG" in text
    # 服务端第一帧就是结束包：只 recv 一次就返回，不再空等到超时
    assert calls["recv"] == 1
    assert calls["close"] == 1
    # 全量请求(seq=1) + 5 个音频包(seq 2..6)，最后一包负序号
    audio_frames = calls["sent"][1:]
    assert len(audio_frames) == 5
    assert audio_frames[-1][1] == 0x23
    assert struct.unpack(">i", audio_frames[-1][4:8])[0] == -6
    for i, frame in enumerate(audio_frames[:-1]):
        assert frame[1] == 0x21
        assert struct.unpack(">i", frame[4:8])[0] == 2 + i


# ---------------------------------------------------------------------------
# 流式输入会话（边采边喂，段尾负包收全量）
# ---------------------------------------------------------------------------

def _error_frame() -> bytes:
    return bytes([0x00, engines.MSG_ERROR << 4, 0x00, 0x00])


def _always_readable(monkeypatch):
    """让 _drain_pending 的 select 探测恒可读：fake ws 需带 sock=object()。"""
    monkeypatch.setattr(engines.select, "select", lambda *a, **k: ([object()], [], []))


def test_stream_session_feeds_then_finishes_with_negative_last(monkeypatch):
    calls = {"sent": [], "closed": 0, "finish_recv_done": False}

    class FakeWebSocket:
        def send_binary(self, frame):
            calls["sent"].append(frame)

        def settimeout(self, timeout):
            # 0 = feed 阶段非阻塞排空；>0 = finish 阶段，此时才回最终结果
            self._in_finish = timeout > 0

        def recv(self):
            if getattr(self, "_in_finish", False) and not calls["finish_recv_done"]:
                calls["finish_recv_done"] = True
                return _server_text_frame("好的，那么我们换个话题", with_sequence=True, is_last=True)
            raise TimeoutError("no data")

        def close(self, timeout=3):
            calls["closed"] += 1

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))  # 200ms → 1 帧 seq=2
    session.feed(np.zeros(1600, dtype=np.float32))  # 100ms → 1 帧 seq=3

    # 建连后先发全量请求(seq=1)，随后音频帧递增
    assert calls["sent"][0][1] == 0x11
    audio_frames = calls["sent"][1:]
    assert len(audio_frames) == 2
    for i, frame in enumerate(audio_frames):
        assert frame[1] == 0x21
        assert struct.unpack(">i", frame[4:8])[0] == 2 + i

    text = session.finish()
    assert text == "好的，那么我们换个话题"
    # 结束包：负序号 + FLAG_LAST，带 200ms 静音垫底（对齐文档单包建议）
    last_frame = calls["sent"][-1]
    assert last_frame[1] == 0x23
    assert struct.unpack(">i", last_frame[4:8])[0] == -4
    assert len(gzip.decompress(last_frame[12:])) == 320

    session.close()
    assert calls["closed"] == 1


def test_stream_finish_rejects_midstream_partial_on_timeout(monkeypatch):
    """中途部分结果（is_last=False）+ finish 超时：缺尾文本未经丢音裁决，
    必须弃用返回空串走离线整段，不能当完整结果。"""
    _always_readable(monkeypatch)

    class FakeWebSocket:
        def __init__(self):
            self._recv_count = 0
            self.sock = object()

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            # feed 排空阶段（第 1 次）送出 >15s 段的中途部分结果；之后一律超时
            self._recv_count += 1
            if self._recv_count == 1:
                return _server_text_frame("只有前半句", with_sequence=True, is_last=False)
            raise TimeoutError("no data")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))
    assert session.finish() == ""


def test_stream_session_error_frame_raises(monkeypatch):
    _always_readable(monkeypatch)

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            return _error_frame()

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    with pytest.raises(RuntimeError):
        session.feed(np.zeros(3200, dtype=np.float32))


def test_stream_session_stops_after_server_last_frame(monkeypatch):
    """>15s 段服务端可能提前出结果并收尾：之后的喂入/结束包必须 no-op。"""
    _always_readable(monkeypatch)
    calls = {"sent": 0}

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()
            self._recv_count = 0

        def send_binary(self, _frame):
            calls["sent"] += 1

        def settimeout(self, _timeout):
            pass

        def recv(self):
            self._recv_count += 1
            if self._recv_count == 1:
                return _server_text_frame("提前全文", with_sequence=True, is_last=True)
            raise AssertionError("server closed; no further recv expected")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))  # 全量请求 + 1 音频帧 + 排空到 is_last
    assert session._server_finished is True
    sent_after_last = calls["sent"]
    session.feed(np.zeros(3200, dtype=np.float32))  # 已收尾：不能再写
    assert calls["sent"] == sent_after_last
    # 收尾后还丢了 200ms 音频：这段音频从没进过模型，缺的可能就是问题尾巴，
    # 宁可交离线整段（见 test_stream_cut_with_tiny_drop_still_falls_back）
    assert session.finish() == ""
    assert session.last_empty_reason == "server_cut"
    assert calls["sent"] == sent_after_last  # 判空也不发结束包


def test_stream_engine_reuses_session_and_recovers_after_transport_error(monkeypatch):
    _always_readable(monkeypatch)
    connects = {"n": 0}
    closed = {"n": 0}

    class FlakyFakeWebSocket:
        """第 3 次 recv 起（即第 3 次 feed 排空）模拟连接死亡。"""

        def __init__(self):
            self._recv_count = 0
            self.sock = object()

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            self._recv_count += 1
            if self._recv_count >= 3:
                raise ConnectionError("connection reset")
            raise TimeoutError("no data")

        def close(self, timeout=3):
            closed["n"] += 1

    def fake_create_connection(*_a, **_k):
        connects["n"] += 1
        return FlakyFakeWebSocket()

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=fake_create_connection),
    )

    wrapper = engines.DoubaoStreamEngine(DoubaoSTT(api_key="sk-test"))
    cache: dict = {}
    wrapper.transcribe_stream_chunk(np.zeros(3200, dtype=np.float32), cache)
    assert connects["n"] == 1 and "doubao_session" in cache
    wrapper.transcribe_stream_chunk(np.zeros(3200, dtype=np.float32), cache)
    assert connects["n"] == 1  # 同段复用会话，不重复建连

    with pytest.raises(ConnectionError):
        wrapper.transcribe_stream_chunk(np.zeros(3200, dtype=np.float32), cache)
    assert "doubao_session" not in cache  # 连接死亡后会话逐出
    assert closed["n"] == 1  # 坏会话被显式关闭

    wrapper.transcribe_stream_chunk(np.zeros(3200, dtype=np.float32), cache)
    assert connects["n"] == 2  # 下一次调用重建新会话


def test_stream_finish_rejects_partial_when_audio_dropped(monkeypatch):
    """服务端提前收尾（>15s 段）后丢弃的音频超过 1s：部分文本必须弃用。"""
    _always_readable(monkeypatch)

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()
            self._recv_count = 0

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            self._recv_count += 1
            if self._recv_count == 1:
                return _server_text_frame("只有前半句", with_sequence=True, is_last=True)
            raise AssertionError("server closed; no further recv expected")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))  # 触发排空 → 服务端 is_last
    session.feed(np.zeros(16000, dtype=np.float32))  # 1s
    session.feed(np.zeros(3200, dtype=np.float32))  # 再丢 200ms → 共 1.2s
    # 丢音 >1s：部分文本当完整结果用会吞掉问题尾句，返回空串走离线兜底
    assert session.finish() == ""
    # 段长截断后丢音 ≤1s 同样交离线：截断点之后的语音从没进过模型，
    # 那 200ms 里可能就是「吗」「呢」「举个例子」——半句问题当完整题目
    # 发布比多等一次离线（2~7s）严重得多（2026-11-20 review）
    session2 = engines._DoubaoStreamSession(engine, language="zh-CN")
    session2.feed(np.zeros(3200, dtype=np.float32))  # is_last 到达
    session2.feed(np.zeros(3200, dtype=np.float32))  # 丢 200ms
    assert session2.finish() == ""
    assert session2.last_empty_reason == "server_cut"


def test_stream_finish_is_idempotent_after_server_last(monkeypatch):
    """finish 收到 is_last 后置 _server_finished：重复 finish 不再发帧/收包。"""
    _always_readable(monkeypatch)
    calls = {"sent": 0, "recv": 0}

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()
            self._finish_entered = False

        def send_binary(self, _frame):
            calls["sent"] += 1

        def settimeout(self, _timeout):
            pass

        def recv(self):
            calls["recv"] += 1
            if calls["recv"] == 1:
                return _server_text_frame("完整结果", with_sequence=True, is_last=True)
            raise AssertionError("no further recv after server last frame")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))  # feed 阶段排空读不到东西（TimeoutError）
    assert session.finish() == "完整结果"
    assert session.finish() == "完整结果"  # 幂等：短路返回，不再收发
    assert calls["recv"] == 1


def test_stream_server_close_after_midstream_partial_propagates(monkeypatch):
    """中途部分结果 + 服务端断连：收养等于放行缺尾文本，必须穿透走冷却+离线。"""
    _always_readable(monkeypatch)
    closed_exc = engines._DOUBAO_CLOSED_EXC[0]

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()
            self._recv_count = 0

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            self._recv_count += 1
            if self._recv_count == 1:
                return _server_text_frame("只有前半句", with_sequence=True, is_last=False)
            raise closed_exc("connection closed by server")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    with pytest.raises(closed_exc):
        session.feed(np.zeros(3200, dtype=np.float32))


def test_stream_server_close_without_text_propagates(monkeypatch):
    """服务端关连接且没有任何结果：异常必须穿透触发上层冷却。"""
    _always_readable(monkeypatch)
    closed_exc = engines._DOUBAO_CLOSED_EXC[0]

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            raise closed_exc("connection closed with no result")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    with pytest.raises(closed_exc):
        session.feed(np.zeros(3200, dtype=np.float32))


def test_stream_drain_treats_websocket_timeout_as_no_data(monkeypatch):
    """WebSocketTimeoutException（不继承 TimeoutError）也必须被排空吞掉。"""
    timeout_exc = engines._DOUBAO_NO_DATA_EXC[-1]
    assert timeout_exc is not TimeoutError  # 确认这是独立的异常类型分支

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            raise timeout_exc("read timed out")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))  # 排空安静结束，不抛
    assert session.finish() == ""  # finish 阶段同样超时 → 空串交上层降级


def _idle_timeout_error_frame() -> bytes:
    """45000081 等包超时帧：header(4) + code(4) + size(4) + msg。"""
    msg = b"Timed out waiting for the next audio packet. The session has ended."
    return (
        bytes([0x00, engines.MSG_ERROR << 4, 0x00, 0x00])
        + struct.pack(">I", engines.DOUBAO_ERR_IDLE_TIMEOUT)
        + struct.pack(">I", len(msg))
        + msg
    )


def test_stream_idle_timeout_error_is_normal_close_not_failure(monkeypatch):
    """段间静音不喂包 → 服务端回 45000081 收尾。这是设计内行为，不得当故障抛。

    旧实现抛 RuntimeError，上层记 STREAM_FAIL 并冷却 120s：一场 57 分钟的面试
    里触发 6 次，累计 12 分钟流式被禁用，全部段落退化成离线整段转写。
    """
    _always_readable(monkeypatch)

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            return _idle_timeout_error_frame()

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))  # 不抛异常
    assert session._server_finished is True
    # 会话已收尾：后续音频无处可送，计入丢音交给 finish 裁决
    session.feed(np.zeros(32000, dtype=np.float32))
    assert session._dropped_samples == 32000
    assert session.finish() == ""


def test_stream_finish_accepts_full_result_after_midstream_snapshot(monkeypatch):
    """10s 以上长段会先收到 is_last=False 的中途快照。

    最终帧带全量文本时定稿必须用它——早先无条件「见过中途结果就判空」
    会把每个长段都打回离线 blast（2026-11-20 那场 8 次空结果全是长段）。
    """
    _always_readable(monkeypatch)

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()
            self._recv_count = 0
            self._in_finish = False

        def send_binary(self, _frame):
            pass

        def settimeout(self, timeout):
            self._in_finish = timeout >= 1.0

        def recv(self):
            self._recv_count += 1
            if self._in_finish:
                return _server_text_frame(
                    "前半句，后半句。", with_sequence=True, is_last=True
                )
            if self._recv_count == 1:
                return _server_text_frame("前半句", with_sequence=True, is_last=False)
            raise TimeoutError("no data")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))
    assert session._saw_midstream_result is True
    assert session.finish() == "前半句，后半句。"
    assert session.last_empty_reason == ""


def test_stream_engine_marks_server_cut_as_non_fault(monkeypatch):
    """服务端在音频没送完时收尾：定稿为空，但原因要标成 server_cut。

    上层据此不设「空结果冷却」——一次 32s 长段不该把后面几段能走流式的
    短段连坐成离线。
    """
    _always_readable(monkeypatch)

    class FakeWebSocket:
        def __init__(self):
            self.sock = object()
            self._recv_count = 0

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            self._recv_count += 1
            if self._recv_count == 1:
                return _server_text_frame("只到一半", with_sequence=True, is_last=True)
            raise TimeoutError("no data")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    wrapper = engines.DoubaoStreamEngine(DoubaoSTT(api_key="sk-test"))
    cache: dict = {}
    wrapper.transcribe_stream_chunk(np.zeros(3200, dtype=np.float32), cache)
    # 会话已被服务端收尾，这 2s 音频只能丢 → 缺尾文本不得当完整结果
    assert (
        wrapper.transcribe_stream_chunk(
            np.zeros(32000, dtype=np.float32), cache, is_final=True
        )
        == ""
    )
    assert cache.get("doubao_empty_reason") == "server_cut"


def test_finish_discards_midstream_snapshot_without_final_frame(monkeypatch):
    """服务端只给中途快照、收尾帧没带文本时，不能把半句当完整题目。

    收尾帧可能是空 result / 解析失败 / 等包超时（`_absorb_response` 返回 True
    但 `_final_text_confirmed` 仍为 False）。旧逻辑只看丢音量——丢音为 0 时
    直接把 `_last_text`（其实是 is_last=False 的快照）交出去，等于发布
    「你今天」这种半句问题。
    """
    _always_readable(monkeypatch)
    import gzip
    import struct

    def _empty_last_frame():
        header = bytearray([0x11, 0x23, 0x10, 0x00])
        header.extend(struct.pack(">i", -2))
        payload = gzip.compress(b"{}")
        header.extend(struct.pack(">I", len(payload)))
        return bytes(header) + payload

    class FakeWebSocket:
        sock = object()

        def __init__(self):
            self._n = 0

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            # 两帧都在 feed 的 drain 里到达 → finish 走 `_server_finished` 早退分支
            # （这条分支旧实现只看丢音量，丢音为 0 就把半句交出去）
            self._n += 1
            if self._n == 1:
                return _server_text_frame("你今天", with_sequence=True, is_last=False)
            if self._n == 2:
                return _empty_last_frame()
            raise TimeoutError("no data")

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))  # drain 里收到快照 + 空收尾帧
    assert session._saw_midstream_result is True
    assert session._final_text_confirmed is False
    assert session._server_finished is True  # 走 finish 的早退分支

    assert session.finish() == ""
    assert session.last_empty_reason == "midstream_partial"


def test_session_close_does_not_wait_for_peer(monkeypatch):
    """丢弃会话时不能优雅关闭：websocket-client 的 close() 会死等对端 3s。

    采集线程上调 close 就是 3s 停摆（48k 麦克风队列余量只有 ~20s），
    短噪声段丢弃、队列满丢段、段尾重置都会走到这里。
    """
    timeouts: list = []

    class FakeWebSocket:
        sock = object()

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def close(self, timeout=3):
            timeouts.append(timeout)

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.close()

    assert timeouts == [0], "必须用 timeout=0 跳过等待对端 close 帧"


def test_stream_cut_with_tiny_drop_still_falls_back(monkeypatch):
    """段长截断后哪怕只丢 200ms 也要交离线：缺的可能是问题尾巴。

    「你觉得呢」「举个例子」这类尾巴决定答题方向，半句问题当完整题目发布
    比多等一次离线整段（2~7s）严重得多。丢音量为 0 才说明截断点就在段尾。
    """
    _always_readable(monkeypatch)

    class FakeWebSocket:
        sock = object()

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            return _server_text_frame("你最近做的项目", with_sequence=True, is_last=True)

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))  # 服务端在喂入途中就收尾
    assert session._cut_by_server is True
    session.feed(np.zeros(3200, dtype=np.float32))  # 只丢 200ms

    assert session.finish() == ""
    assert session.last_empty_reason == "server_cut"


def test_stream_cut_at_segment_end_keeps_text(monkeypatch):
    """截断点正好在段尾（丢音量 0）：文本是完整的，别白丢一次流式结果。"""
    _always_readable(monkeypatch)

    class FakeWebSocket:
        sock = object()

        def send_binary(self, _frame):
            pass

        def settimeout(self, _timeout):
            pass

        def recv(self):
            return _server_text_frame("你最近做的项目", with_sequence=True, is_last=True)

        def close(self, timeout=3):
            pass

    monkeypatch.setattr(
        engines,
        "websocket",
        SimpleNamespace(create_connection=lambda *_a, **_k: FakeWebSocket()),
    )

    engine = DoubaoSTT(api_key="sk-test")
    session = engines._DoubaoStreamSession(engine, language="zh-CN")
    session.feed(np.zeros(3200, dtype=np.float32))

    assert session.finish() == "你最近做的项目"
    assert session.last_empty_reason == ""
