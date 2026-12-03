"""STT engine implementations: Whisper / FunASR (local), Doubao, and generic HTTP ASR."""

import io
import gzip
import json
import logging
import re
import select
import struct
import time
import uuid
import wave
import numpy as np
import threading
from typing import Optional, Any

import requests

from core.logger import get_logger
from .text_utils import (
    TECH_VOCAB,
    _postprocess,
    _build_initial_prompt,
    build_tech_hotwords,
    custom_hotwords_from_config,
    extract_jd_hotwords,
    jd_hotwords_live,
)

_log = get_logger("stt.engines")

try:
    import websocket
except ImportError:
    websocket = None

# 流式会话 recv 的「无数据」判定：只有这两类超时才算正常排空结束，
# 其余异常（连接断死等）必须穿透，触发上层关会话+冷却，否则服务端
# 挂掉时每段都对着死连接白喂到 finish 超时
_DOUBAO_NO_DATA_EXC: tuple = (TimeoutError,)
if websocket is not None and hasattr(websocket, "WebSocketTimeoutException"):
    _DOUBAO_NO_DATA_EXC = (TimeoutError, websocket.WebSocketTimeoutException)
# 服务端 clean close：recv 先返回 ""、下一轮才抛该异常。一律穿透走
# 冷却+离线——带文本的 close 必然源于中途部分结果（is_last 收尾不会走到
# recv 抛断连），收养等于放行缺尾文本
_DOUBAO_CLOSED_EXC: tuple = ()
if websocket is not None and hasattr(websocket, "WebSocketConnectionClosedException"):
    _DOUBAO_CLOSED_EXC = (websocket.WebSocketConnectionClosedException,)
# 会话级超时：建连/收尾用；drain 期间临时切 _DOUBAO_DRAIN_TIMEOUT（见彼处注释）
_DOUBAO_STREAM_TIMEOUT = 8
_DOUBAO_DRAIN_TIMEOUT = 0.02


# ---------------------------------------------------------------------------
# Shared audio helpers
# ---------------------------------------------------------------------------

def _audio_to_pcm_int16(audio: np.ndarray) -> np.ndarray:
    if audio.dtype == np.float32 or audio.dtype == np.float64:
        if audio.max() <= 1.0 and audio.min() >= -1.0:
            return (audio * 32767).astype(np.int16)
        return np.clip(audio, -32768, 32767).astype(np.int16)
    if audio.dtype != np.int16:
        return audio.astype(np.int16)
    return audio


def _audio_to_wav_bytes(audio: np.ndarray, sample_rate: int = 16000) -> bytes:
    pcm = _audio_to_pcm_int16(audio)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate or 16000))
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _looks_like_whisper_hallucination(seg, text: str) -> bool:
    """识别 whisper 家族在静音/噪声上的典型幻觉段。

    过滤三类：
    - no_speech / 低置信（avg_logprob 很低）
    - 压缩比异常（重复 token 循环，如 "a new version of a new version of ..."）
    - 短语 n-gram 重复 >=3 次（中文按字符 n-gram）
    """
    no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
    if no_speech > 0.5:
        return True
    avg_logprob = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
    if avg_logprob < -1.0:
        return True
    compression = float(getattr(seg, "compression_ratio", 0.0) or 0.0)
    if compression > 2.4:
        return True
    if len(text) >= 24 and _has_repeated_ngram(text):
        return True
    return False


# 幻觉循环 = 同一片段「连续」重复 >=3 次（如 "a new version of a new version of ..."）。
# 只看连续重复：正常 speech 里散布的重复词（"of the" x3）不算，避免整段误杀。
_CJK_LOOP_RE = re.compile(r"([\u4e00-\u9fff]{2,12}?)\1{2,}")
_WORD_LOOP_RE = re.compile(r"(\b\w+(?:\s+\w+){0,5}?)(?:\s*\1\s*){2,}", re.IGNORECASE)


def _has_repeated_ngram(text: str, min_repeat: int = 3) -> bool:
    compact = re.sub(r"[\s,，.。!！?？、]+", "", text)
    if len(compact) >= 12 and _CJK_LOOP_RE.search(compact):
        return True
    return bool(_WORD_LOOP_RE.search(text))


# ---------------------------------------------------------------------------
# DoubaoSTT – Volcengine streaming ASR
# ---------------------------------------------------------------------------

DOUBAO_ASR_WS_URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_nostream"
MSG_FULL_CLIENT_REQUEST = 0x01
MSG_AUDIO_ONLY = 0x02
MSG_FULL_SERVER_RESPONSE = 0x09
MSG_ERROR = 0x0F
# 客户端帧 flags（byte1 低 4 位）：带序号=0b0001；最后一包音频再或上 0b0010（且序号取负）。
# 参考 issue #22 / 火山文档：服务端只在收到「负序号结束包」后才出结果；旧实现最后一包
# 不带负序号，服务端会干等约 8 秒（错误码 45000081）再断会话。
FLAG_SEQUENCE = 0x01
FLAG_LAST = 0x02
COMPRESSION_GZIP = 0x01
CHUNK_MS = 200
CHUNK_SAMPLES = 16000 * CHUNK_MS // 1000
# 45000081「Timed out waiting for the next audio packet，session has ended」：
# 服务端等不到下一个音频包而自行收尾。段间静音期按计费门控不喂包
# （pipeline._interviewer_stream_feed），这个码是**正常收尾**，不是故障。
# 旧实现把它当 RuntimeError 抛出，上层记 STREAM_FAIL 并冷却 120s，等于把
# 「按设计收尾」惩罚成「引擎不可用」——一场 57 分钟的面试里触发 6 次。
DOUBAO_ERR_IDLE_TIMEOUT = 45000081


def _doubao_language(language: str) -> str:
    """把 whisper 风格语言码映射成豆包 language 参数；auto/默认按 zh-CN。"""
    lang = (language or "").strip().lower()
    if lang.startswith("zh"):
        return "zh-CN"
    if lang.startswith("en"):
        return "en-US"
    return "zh-CN"


def _build_ws_frame_full_request(
    app_key: str,
    boosting_table_id: str,
    language: str = "zh-CN",
    context_hotwords: Optional[list[str]] = None,
) -> bytes:
    req: dict[str, Any] = {
        "user": {"uid": app_key},
        "audio": {
            "format": "pcm",
            "rate": 16000,
            "bits": 16,
            "channel": 1,
            "language": language if language and language != "auto" else "zh-CN",
        },
        "request": {
            "model_name": "bigmodel",
            "enable_itn": True,
            "enable_punc": True,
        },
    }
    corpus: dict[str, Any] = {}
    if boosting_table_id and boosting_table_id.strip():
        corpus["boosting_table_id"] = boosting_table_id.strip()
    # 本场 JD 的英文词走热词直传：词表 ID 是云端固定表（跨岗位通用），JD 里的
    # SPEC/PCIE/NVME/CI-CD 这些只在某场出现，直传才能跟上。直传与词表可共存，
    # 直传优先级更高（火山文档），所以两者都传不会互相顶掉。
    if context_hotwords:
        corpus["context"] = json.dumps(
            {"hotwords": [{"word": w} for w in context_hotwords]},
            ensure_ascii=False,
        )
    if corpus:
        req["request"]["corpus"] = corpus
    payload_raw = json.dumps(req, ensure_ascii=False).encode("utf-8")
    payload = gzip.compress(payload_raw)
    # header(4) + sequence(4, 全量请求固定 1) + payload_size(4) + payload
    header = bytes([0x11, 0x10 | FLAG_SEQUENCE, 0x11, 0x00])
    return header + struct.pack(">i", 1) + struct.pack(">I", len(payload)) + payload


def _build_ws_frame_audio(pcm_chunk: bytes, sequence: int, is_last: bool = False) -> bytes:
    payload = gzip.compress(pcm_chunk)
    flags = FLAG_SEQUENCE | (FLAG_LAST if is_last else 0)
    header = bytes([0x11, 0x20 | flags, 0x01, 0x00])
    # 最后一包序号取负，服务端据此识别音频结束并立即出结果
    return header + struct.pack(">i", -sequence if is_last else sequence) + struct.pack(">I", len(payload)) + payload


def _parse_ws_response(data: bytes) -> tuple[int, Optional[dict], bool]:
    """解析服务端帧；返回 (msg_type, payload, is_last)。

    带 sequence 的帧（flags 0b0001/0b0011）：header(4) + sequence(4) + size(4) + payload；
    不带 sequence 的帧：header(4) + size(4) + payload。
    服务端最后一包 flags 带 0b0010，收到后调用方应立即返回，不再等 recv 超时。
    """
    if len(data) < 4:
        return 0, None, False
    msg_type = (data[1] >> 4) & 0x0F
    flags = data[1] & 0x0F
    compression = data[2] & 0x0F
    is_last = bool(flags & FLAG_LAST)
    if msg_type == MSG_ERROR:
        return MSG_ERROR, None, False
    if msg_type == MSG_FULL_SERVER_RESPONSE:
        size_offset = 8 if flags & FLAG_SEQUENCE else 4
        if len(data) < size_offset + 4:
            return msg_type, None, is_last
        payload_size = struct.unpack(">I", data[size_offset : size_offset + 4])[0]
        if len(data) < size_offset + 4 + payload_size:
            return msg_type, None, is_last
        raw = data[size_offset + 4 : size_offset + 4 + payload_size]
        if compression == COMPRESSION_GZIP:
            try:
                raw = gzip.decompress(raw)
            except Exception:
                _log.warning("_parse_ws_response gzip decompress failed")
                return msg_type, None, is_last
        try:
            payload = json.loads(raw.decode("utf-8"))
            return msg_type, payload, is_last
        except Exception:
            _log.warning("_parse_ws_response invalid JSON at offset %d", len(raw))
            return msg_type, None, is_last
    return msg_type, None, is_last


class DoubaoSTT:
    """豆包（火山引擎）大模型语音识别，nostream 接口 WebSocket 单向流式输入。

    协议：full client request → 顺序音频帧 → 负序号结束包收全量结果；
    流式输入、非流式输出，不支持说话中增量文本。

    支持两种鉴权方式（自动选择）：
    - 新版控制台：X-Api-Key（api_key 非空时优先使用）
    - 旧版控制台：X-Api-App-Key + X-Api-Access-Key
    """

    def __init__(
        self,
        app_id: str = "",
        access_token: str = "",
        api_key: str = "",
        resource_id: str = "volc.seedasr.sauc.duration",
        boosting_table_id: str = "",
    ):
        self.app_id = app_id or ""
        self.access_token = access_token or ""
        self.api_key = api_key or ""
        self.resource_id = resource_id or "volc.bigasr.sauc.duration"
        self.boosting_table_id = boosting_table_id or ""

    @property
    def model_size(self) -> str:
        return "doubao"

    @property
    def is_loaded(self) -> bool:
        return bool(self.api_key or self.access_token)

    @property
    def is_loading(self) -> bool:
        return False

    def load_model(self) -> None:
        pass

    def change_model(self, _model_size: str) -> None:
        pass

    def _build_headers(self) -> dict:
        if self.api_key:
            return {
                "X-Api-Key": self.api_key,
                "X-Api-Resource-Id": self.resource_id,
                "X-Api-Connect-Id": str(uuid.uuid4()),
            }
        app_key = self.app_id or self.access_token
        return {
            "X-Api-App-Key": app_key,
            "X-Api-Access-Key": self.access_token,
            "X-Api-Resource-Id": self.resource_id,
            "X-Api-Connect-Id": str(uuid.uuid4()),
        }

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000,
                   position: str = "后端开发", language: str = "Python") -> str:
        if not self.api_key and not self.access_token:
            return ""
        if websocket is None:
            return ""
        app_key = self.app_id or self.access_token or self.api_key
        pcm = _audio_to_pcm_int16(audio)
        if sample_rate != 16000:
            n_orig = len(pcm)
            n_new = int(round(n_orig * 16000 / sample_rate))
            if n_new < 1:
                n_new = 1
            indices = np.linspace(0, n_orig - 1, n_new).astype(np.int32)
            pcm = pcm[indices]

        first_frame = _build_ws_frame_full_request(
            app_key,
            self.boosting_table_id,
            language=_doubao_language(language),
            context_hotwords=jd_hotwords_live(),
        )
        n_samples = len(pcm)
        chunks = []
        offset = 0
        sequence = 1  # 全量请求占用序号 1，音频包从 2 开始递增
        while offset < n_samples:
            take = min(CHUNK_SAMPLES, n_samples - offset)
            chunk_bytes = pcm[offset : offset + take].tobytes()
            is_last = offset + take >= n_samples
            sequence += 1
            chunks.append(_build_ws_frame_audio(chunk_bytes, sequence, is_last=is_last))
            offset += take
        if not chunks:
            pad = np.zeros(CHUNK_SAMPLES, dtype=np.int16)
            chunks = [_build_ws_frame_audio(pad.tobytes(), 2, is_last=True)]

        try:
            ws = websocket.create_connection(
                DOUBAO_ASR_WS_URL,
                header=[f"{k}: {v}" for k, v in self._build_headers().items()],
                timeout=10,
            )
            try:
                # 整段连发：不按 100-200ms 间隔空等，最后一包负序号即结束包
                ws.send_binary(first_frame)
                for frame in chunks:
                    ws.send_binary(frame)
                final_text = ""
                ws.settimeout(5)
                first_packet = True
                while True:
                    try:
                        raw = ws.recv()
                    except Exception:
                        break
                    if first_packet:
                        ws.settimeout(15)
                        first_packet = False
                    if raw is None:
                        break
                    if isinstance(raw, str):
                        raw = raw.encode("utf-8")
                    msg_type, payload, is_last = _parse_ws_response(raw)
                    if msg_type == MSG_ERROR:
                        # error 帧也可能带 sequence（flags 0b0001），字段整体后移 4 字节
                        err_off = 8 if (len(raw) > 4 and raw[1] & FLAG_SEQUENCE) else 4
                        code = struct.unpack(">I", raw[err_off:err_off + 4])[0] if len(raw) >= err_off + 4 else 0
                        err_size = struct.unpack(">I", raw[err_off + 4:err_off + 8])[0] if len(raw) >= err_off + 8 else 0
                        msg_start = err_off + 8
                        err_msg = raw[msg_start:msg_start + err_size].decode("utf-8", errors="replace") if err_size else ""
                        raise RuntimeError(f"豆包 ASR 错误: {code} {err_msg}")
                    if msg_type == MSG_FULL_SERVER_RESPONSE and payload:
                        res = payload.get("result") or {}
                        text = (res.get("text") or "").strip()
                        if text:
                            final_text = text
                    if is_last:
                        # 服务端结束包（flags 0b0010/0b0011）：立即返回，不再空等到超时
                        break
                # 豆包 enable_punc 已恢复句读，跳过慢语速标点归一化以免误删
                return (
                    _postprocess(final_text, strip_slow_speech_punct=False)
                    if final_text
                    else ""
                )
            finally:
                ws.close()
        except Exception as e:
            _log.warning("Doubao ASR error: %s", e, exc_info=True)
            if "websocket" in str(type(e).__name__).lower():
                raise RuntimeError(f"豆包 ASR 连接异常: {e}") from e
            raise


class _DoubaoStreamSession:
    """豆包 nostream 接口的流式输入会话：边采边喂 200ms 包，段尾负包收全量结果。

    与整段 blast（DoubaoSTT.transcribe）同协议同模型，区别只在发送时机：
    音频在说话过程中实时送达，服务端解码与说话并行，说完只剩负包后的收尾
    （文档：5s 音频 300~400ms 返回；>15s 段发送途中即返回结果）。
    说话中的应答在 feed 里非阻塞排空防 TCP 背压，不对外出增量文本。
    """

    def __init__(self, engine: "DoubaoSTT", language: str = ""):
        if websocket is None:
            raise RuntimeError("websocket-client 未安装")
        if not (engine.api_key or engine.access_token or engine.app_id):
            raise RuntimeError("豆包 ASR 未配置鉴权")
        # 8s 建连超时：会话在采集线程上打开，失败要快速落冷却，不能拖住音频循环；
        # 实测 TLS+WS 握手到 openspeech 首次可能 >3s（离线 blast 路径同网络用 10s）
        self._ws = websocket.create_connection(
            DOUBAO_ASR_WS_URL,
            header=[f"{k}: {v}" for k, v in engine._build_headers().items()],
            timeout=_DOUBAO_STREAM_TIMEOUT,
        )
        try:
            self._ws.send_binary(
                _build_ws_frame_full_request(
                    engine.app_id or engine.access_token or engine.api_key,
                    engine.boosting_table_id,
                    language=_doubao_language(language),
                    context_hotwords=jd_hotwords_live(),
                )
            )
        except Exception:
            # 构造半途失败：连接不进 cache，没人替它 close，显式关掉防泄漏
            try:
                self._ws.close()
            except Exception:  # noqa: BLE001
                pass
            raise
        self._sequence = 1  # 全量请求占序号 1，音频包从 2 递增（与 transcribe 一致）
        self._last_text = ""
        self._finished = False
        self._server_finished = False
        self._dropped_samples = 0
        # 服务端在我们还没发结束包时就返回 is_last 并收尾（实测 10s 以上长段
        # 会这样）：之后的音频只能丢，手里文本缺尾。这属于服务端的段长上限，
        # 不是链路故障——定稿仍然返回空（缺尾文本不能当完整结果），但要把它
        # 和真空白区分开，否则一次长段会触发 3/6/12/24s 的空结果冷却，
        # 把后面几段本来能走流式的短段连坐成离线（2026-11-20 那场覆盖率 16%）。
        # 服务端发过 is_last=False 的中途部分结果：会话若以超时/断连告终，
        # 手里的文本只是缺尾片段，必须弃用走离线整段（部分文本当完整结果
        # 会把问题尾句静默吞掉）。正常 is_last 收尾不受影响（全量覆盖）
        self._saw_midstream_result = False
        # 收到过带文本的 is_last 最终帧：full server response 每次都是全量覆盖
        # （离线 blast 路径同款：final_text 直接覆盖前值），所以这一帧到手后
        # 中途出现过 is_last=False 的部分结果也不影响完整性。
        # 2026-11-20 那场 8 次 INTERVIEWER_STREAM_EMPTY_RESULT 全是 10s 以上
        # 长段——它们必然先收到中途快照，定稿时却因为「见过中途结果」被判空，
        # 整段退回离线 blast（2~7s），流式覆盖率因此只有 16%。
        self._final_text_confirmed = False
        # 服务端在音频还没送完时就收尾（段长上限）：不是链路故障，
        # 上层不该据此进入空结果冷却
        self._cut_by_server = False
        # 定稿返回空串的原因，供上层区分「链路故障」与「段太长」：
        # server_cut / midstream_partial / recv_timeout_partial / idle_timeout
        self.last_empty_reason = ""

    def feed(self, audio_f32: "np.ndarray") -> None:
        """喂一段 float32 音频（内部切 ≤200ms 帧）；顺带排空说话中的服务端应答。"""
        if self._server_finished:
            # 服务端提前收尾（段长上限 / 等包超时）：音频已无处可送。
            # 累计丢弃量交给 finish 裁决——部分文本不能想当然当完整结果用
            self._dropped_samples += len(audio_f32)
            return
        if self._finished or self._ws is None:
            return
        self._send_audio(audio_f32, is_last=False)
        self._drain_pending()

    def _send_audio(self, audio_f32: "np.ndarray", *, is_last: bool) -> None:
        pcm = _audio_to_pcm_int16(np.asarray(audio_f32, dtype=np.float32))
        if len(pcm) == 0 and is_last:
            # 结束包至少带 10ms 有效音频（对齐 transcribe 空段 pad 行为），
            # 不发零长 payload 以免服务端按空音频拒绝
            pcm = np.zeros(160, dtype=np.int16)
        offset = 0
        total = len(pcm)
        while offset < total:
            take = min(CHUNK_SAMPLES, total - offset)
            self._sequence += 1
            self._ws.send_binary(
                _build_ws_frame_audio(
                    pcm[offset : offset + take].tobytes(),
                    self._sequence,
                    is_last=is_last and offset + take >= total,
                )
            )
            offset += take

    def _drain_pending(self) -> None:
        """说话中非阻塞排空服务端应答，防 TCP 背压。

        不能用 settimeout(0)+recv：SSL socket 非阻塞模式会抛 SSLWantReadError
        （_ssl.c:2580）。select 探测可读后再 recv；recv 临时切 20ms 短超时——
        select 只保证有首字节、不保证整帧到齐，沿用建连 8s 超时的话 TCP 分段帧
        最长卡采集线程 8s；20ms 内读不完就当本轮排空结束（下个 200ms 周期再排）。
        """
        if self._ws is None or self._server_finished:
            return
        sock = getattr(self._ws, "sock", None)
        if sock is None:
            return
        try:
            self._ws.settimeout(_DOUBAO_DRAIN_TIMEOUT)
        except Exception as e:  # noqa: BLE001
            _log.debug("doubao stream drain settimeout failed: %s", e)
            return
        try:
            while True:
                try:
                    readable, _, _ = select.select([sock], [], [], 0)
                except Exception as e:  # noqa: BLE001
                    _log.debug("doubao stream drain select failed: %s", e)
                    return
                if not readable:
                    return
                try:
                    raw = self._ws.recv()
                except _DOUBAO_NO_DATA_EXC:
                    return  # 无数据，排空结束；连接断死等真异常穿透
                except _DOUBAO_CLOSED_EXC:
                    # clean close（无 is_last 的断连）一律穿透：带文本的 close
                    # 必然源于中途部分结果，收养等于放行缺尾文本
                    raise
                if self._absorb_response(raw):
                    # 服务端已结束会话（段长上限 / 等包超时）。
                    # 缓存文本暂存；是否够格当最终结果由 finish 按丢音量裁决
                    self._server_finished = True
                    if not self._finished and self.last_empty_reason != "idle_timeout":
                        # 我们还没发结束包服务端就收尾：段被长度上限截断，
                        # 后续音频只能丢。这不是链路故障，上层不该进空结果冷却
                        # （空串原因由 finish 在真正判空时再标，这里只记事实）
                        self._cut_by_server = True
                    return
        finally:
            try:
                self._ws.settimeout(_DOUBAO_STREAM_TIMEOUT)
            except Exception:  # noqa: BLE001
                pass

    def _absorb_response(self, raw) -> bool:
        """解析一帧服务端应答；返回是否为结束帧。文本更新进 _last_text。"""
        if raw is None:
            return False
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        msg_type, payload, is_last = _parse_ws_response(raw)
        if msg_type == MSG_ERROR:
            # 照搬 transcribe 的解包：错误码（如 45000081 等包超时）是排障关键
            err_off = 8 if (len(raw) > 4 and raw[1] & FLAG_SEQUENCE) else 4
            code = struct.unpack(">I", raw[err_off : err_off + 4])[0] if len(raw) >= err_off + 4 else 0
            err_size = struct.unpack(">I", raw[err_off + 4 : err_off + 8])[0] if len(raw) >= err_off + 8 else 0
            msg_start = err_off + 8
            err_msg = raw[msg_start : msg_start + err_size].decode("utf-8", errors="replace") if err_size else ""
            if code == DOUBAO_ERR_IDLE_TIMEOUT or "Timed out waiting for the next audio packet" in err_msg:
                # 等包超时收尾：会话已不可用，按「服务端结束」处理。feed 后续音频
                # 记入 _dropped_samples，finish 按丢音量裁决是否还能用部分文本；
                # 不抛异常 → 不触发上层 120s 冷却，下一段自然重建会话
                self._server_finished = True
                self.last_empty_reason = "idle_timeout"
                self._cut_by_server = False
                return True
            raise RuntimeError(f"豆包 ASR 流式会话错误: {code} {err_msg}")
        if msg_type == MSG_FULL_SERVER_RESPONSE and payload:
            text = ((payload.get("result") or {}).get("text") or "").strip()
            if text:
                self._last_text = text
                if is_last:
                    # 最终帧：全量结果到手，中途快照不再影响完整性判定
                    self._final_text_confirmed = True
                else:
                    self._saw_midstream_result = True
        return is_last

    def finish(self) -> str:
        """发负序号结束包并收最终全量文本；拿不到结果返回空串（调用方降级整段转写）。

        超时取 3s/5s 而非离线路径的 5s/15s：finish 跑在采集线程上，
        服务端失联时必须尽快返回，宁可让该段走离线兜底也不能停住 VAD。
        """
        if self._ws is None:
            return self._last_text
        if self._server_finished:
            # 服务端提前收尾：手里只有截断点之前的文本
            if self._saw_midstream_result and not self._final_text_confirmed:
                # 服务端先给过 is_last=False 的中途快照，收尾时却没带全量文本
                # （result 为空 / 帧解析失败 / 等包超时）。手里这份是缺尾片段：
                # 半句问题当完整题目发布，比多等一次离线（2~7s）严重得多。
                # 早先这条分支只看丢音量，丢音为 0 时会把「你今天」这种中途
                # 快照当完整问题交出去（2026-11-20 收尾 review 复现）。
                self.last_empty_reason = self.last_empty_reason or "midstream_partial"
                return ""
            if self._cut_by_server and self._dropped_samples > 0:
                # 段长上限截断：截断点之后的音频从来没进过模型。哪怕只丢了
                # 200ms，缺的也可能是「吗」「呢」「举个例子」这类决定答案方向
                # 的尾巴——半句问题当完整题目发布比多等 5s 严重得多，一律
                # 交还离线整段转写（丢音量为 0 说明截断点就在段尾，文本完整）
                self.last_empty_reason = "server_cut"
                return ""
            if self._dropped_samples > 16000:
                # 等包超时收尾：会话是静音期被服务端收掉的（计费门控停喂后
                # 必然发生），丢掉的是静音而非语音，但超过 1s 无从判断，
                # 保守交离线
                self.last_empty_reason = "dropped_partial"
                return ""
            return self._last_text
        if not self._finished:
            self._finished = True
            self._send_audio(np.zeros(160, dtype=np.float32), is_last=True)
        first_packet = True
        while True:
            try:
                self._ws.settimeout(3 if first_packet else 5)
                raw = self._ws.recv()
            except _DOUBAO_NO_DATA_EXC:
                # 收包超时：只拿到过中途部分结果（服务端未发 is_last 就沉默）时，
                # 部分文本缺尾且未经丢音裁决——返回空串交离线整段兜底；
                # 从未有过中途结果的纯超时，缓存必为空，同样交上层降级
                if self._saw_midstream_result and not self._final_text_confirmed:
                    self.last_empty_reason = "recv_timeout_partial"
                    return ""
                return self._last_text
            except _DOUBAO_CLOSED_EXC:
                # 同 drain：clean close 一律穿透走冷却+离线
                raise
            first_packet = False
            if self._absorb_response(raw):
                self._server_finished = True
                # 收尾阶段直接收到等包超时（服务端已先一步关会话）：手里只有中途
                # 片段，缺尾且未经丢音裁决，与「收包超时只拿到部分结果」同等对待。
                # 但带文本的 is_last 最终帧是全量结果（_final_text_confirmed），
                # 此时中途快照不影响完整性——早先无条件判空会把每个 10s 以上的
                # 长段都打回离线 blast。
                if self._saw_midstream_result and not self._final_text_confirmed:
                    self.last_empty_reason = "midstream_partial"
                    return ""
                break
        if not self._last_text and not self.last_empty_reason:
            self.last_empty_reason = "empty_final"
        return self._last_text

    def close(self) -> None:
        """丢弃会话：直接断，不做优雅关闭。

        websocket-client 的 `close()` 发完 close 帧后会 `settimeout(3)` 死等
        对端回帧（实测对端不回时整 3.00s）。而这个方法是在**采集线程**上被
        调的（`_interviewer_stream_reset` / 短噪声段丢弃 / 队列满丢段），
        停 3s 等于 VAD 与音频入队停摆，48k 麦克风的队列余量只有 20s。
        会话本来就要扔掉，没必要握手告别：timeout=0 跳过等待，发完帧就断。
        """
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                ws.close(timeout=0)
            except Exception:  # noqa: BLE001
                pass

    def probe_finished(self) -> bool:
        """非阻塞探测：服务端是否已经收尾/报错。

        会话建好后长时间不发音频，服务端会先回一帧等包超时错误再关连接。
        这种会话再喂音频只会进 _dropped_samples（finish 返回空 → 降级离线），
        预热池必须在交出去之前把它挑出来扔掉。
        """
        if self._ws is None or self._server_finished:
            return True
        sock = getattr(self._ws, "sock", None)
        if sock is None:
            return True
        try:
            readable, _, _ = select.select([sock], [], [], 0)
        except Exception:  # noqa: BLE001
            return True
        if not readable:
            return False
        try:
            self._ws.settimeout(_DOUBAO_DRAIN_TIMEOUT)
            raw = self._ws.recv()
        except _DOUBAO_NO_DATA_EXC:
            return False
        except Exception:  # noqa: BLE001
            return True
        finally:
            try:
                self._ws.settimeout(_DOUBAO_STREAM_TIMEOUT)
            except Exception:  # noqa: BLE001
                pass
        try:
            return bool(self._absorb_response(raw))
        except Exception:  # noqa: BLE001
            # 错误帧（非等包超时）：会话已不可用，同样丢弃
            return True


class DoubaoStreamEngine:
    """把豆包流式输入会话包装成 FunASR 流式引擎的同款接口，
    interviewer 流式通路（feed/finalize）无需按 provider 分叉。

    cache 由调用方按段提供；段结束/重置时由 _interviewer_stream_reset 关闭会话。
    session 及其 cache 只允许在音频采集线程上使用（feed/finalize/reset 同线程
    串行，无锁）——不要从其它线程触碰。
    """

    def __init__(self, engine: DoubaoSTT):
        self._engine = engine

    def new_session(self, language: str = "") -> "_DoubaoStreamSession":
        """建一条空会话（供预热池在后台线程提前完成 TLS+WS 握手）。"""
        if not language:
            from core.config import get_config

            language = getattr(get_config(), "language", "") or ""
        return _DoubaoStreamSession(self._engine, language=language)

    def transcribe_stream_chunk(
        self,
        audio_f32: "np.ndarray",
        cache: dict,
        *,
        is_final: bool = False,
        position: str = "",
        language: str = "",
    ) -> str:
        session = cache.get("doubao_session") if isinstance(cache, dict) else None
        if session is None:
            if not language:
                from core.config import get_config

                language = getattr(get_config(), "language", "") or ""
            session = _DoubaoStreamSession(self._engine, language=language)
            cache["doubao_session"] = session
        try:
            if is_final:
                session.feed(audio_f32)
                text = session.finish()
                if not text:
                    # 空串原因交给上层：server_cut（段长上限）不是链路故障，
                    # 不该触发「空结果冷却」把后面几段连坐成离线
                    cache["doubao_empty_reason"] = session.last_empty_reason or "empty"
                return text
            session.feed(audio_f32)
            # nostream 不出说话中增量文本；>15s 段提前到达的结果缓存在会话，定稿时统一取
            return ""
        except Exception:
            session.close()
            cache.pop("doubao_session", None)
            raise


# ---------------------------------------------------------------------------
# GenericHTTPSTT – OpenAI-compatible multipart ASR
# ---------------------------------------------------------------------------

class GenericHTTPSTT:
    """通用 HTTP ASR: POST {base_url}/audio/transcriptions with multipart file."""

    def __init__(self, api_base_url: str, api_key: str, model: str,
                 custom_headers: str = ""):
        self.api_base_url = (api_base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.custom_headers = custom_headers or ""

    @property
    def model_size(self) -> str:
        return "generic"

    @property
    def is_loaded(self) -> bool:
        return bool(self.api_base_url and self.api_key and self.model)

    @property
    def is_loading(self) -> bool:
        return False

    def load_model(self) -> None:
        pass

    def change_model(self, _model_size: str) -> None:
        pass

    def _extract_text(self, data: Any) -> str:
        if isinstance(data, str):
            return data.strip()
        if not isinstance(data, dict):
            return ""
        for key in ("text", "transcript", "result", "content"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        result = data.get("result")
        if isinstance(result, dict):
            for key in ("text", "transcript", "content"):
                value = result.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return ""

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000,
                   position: str = "后端开发", language: str = "Python") -> str:
        if not self.api_base_url:
            raise RuntimeError("通用 ASR Base URL 未配置")
        if not self.api_key:
            raise RuntimeError("通用 ASR API Key 未配置")
        if not self.model:
            raise RuntimeError("通用 ASR Model 未配置")

        url = f"{self.api_base_url}/audio/transcriptions"
        wav_bytes = _audio_to_wav_bytes(audio, sample_rate=sample_rate)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if self.custom_headers.strip():
            try:
                extra = json.loads(self.custom_headers)
                if isinstance(extra, dict):
                    headers.update({k: str(v) for k, v in extra.items()})
            except (json.JSONDecodeError, ValueError):
                for line in self.custom_headers.strip().splitlines():
                    line = line.strip()
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip()] = v.strip()
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        data = {"model": self.model, "response_format": "json"}
        try:
            resp = requests.post(url, headers=headers, files=files, data=data, timeout=(10, 60))
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            ctype = resp.headers.get("content-type", "")
            if "json" in ctype.lower():
                payload = resp.json()
            else:
                try:
                    payload = resp.json()
                except Exception:
                    payload = resp.text
            text = self._extract_text(payload)
            return _postprocess(text) if text else ""
        except requests.exceptions.Timeout as e:
            raise RuntimeError(f"通用 ASR 请求超时: {e}") from e
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"通用 ASR 请求失败: {e}") from e


# ---------------------------------------------------------------------------
# FunASRSTT – local FunASR (paraformer / SenseVoice)
# ---------------------------------------------------------------------------

# 短名 -> ModelScope 仓库 id
FUNASR_MODEL_REPOS = {
    "paraformer-zh": "iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-pytorch",
    "sensevoice-small": "iic/SenseVoiceSmall",
    "paraformer-zh-streaming": "iic/speech_paraformer-large_asr_nat-zh-cn-16k-common-vocab8404-online",
}

# SenseVoice 富文本转写会带 <|zh|><|NEUTRAL|><|withitn|> 之类的控制标签
_FUNASR_TAG_RE = re.compile(r"<\|[^|<>]{0,32}\|>")


class FunASRSTT:
    """本地 FunASR 引擎（中文面试场景：准确率高、CPU 快、paraformer 支持热词）。

    首次使用需显式下载模型（设置页「下载模型」按钮 / scripts/download_funasr_models.py）。
    """

    def __init__(self, model_name: str = "paraformer-zh"):
        self.model_name = model_name if model_name in FUNASR_MODEL_REPOS else "paraformer-zh"
        self._model = None
        self._lock = threading.Lock()
        self._loading = False
        self._load_failed_until = 0.0
        self._last_load_error = ""

    @property
    def model_size(self) -> str:
        return self.model_name

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def is_loading(self) -> bool:
        return self._loading

    def _repo_id(self) -> str:
        return FUNASR_MODEL_REPOS[self.model_name]

    def _auto_model_kwargs(self) -> dict:
        kwargs: dict[str, Any] = {
            "model": self._repo_id(),
            "disable_update": True,
            "disable_pbar": True,
            "disable_log": True,
        }
        if self.model_name == "sensevoice-small":
            kwargs["trust_remote_code"] = True
        elif self.model_name == "paraformer-zh":
            # 短音频片段上游已做 VAD；只挂标点模型，不重复挂 VAD
            kwargs["vad_model"] = None
            kwargs["punc_model"] = "ct-punc-c"
        elif self.model_name == "paraformer-zh-streaming":
            kwargs["vad_model"] = None
            kwargs["punc_model"] = None
        return kwargs

    def load_model(self) -> None:
        with self._lock:
            if self._model is not None:
                return
            # 失败冷却：断网时每个 VAD 段都会重付一次下载尝试，60s 内直接复用上次错误
            now = time.monotonic()
            if self._load_failed_until and now < self._load_failed_until:
                raise RuntimeError(self._last_load_error or "FunASR 模型加载失败")
            self._loading = True
            try:
                try:
                    from funasr import AutoModel
                except ImportError as e:
                    raise RuntimeError(
                        "FunASR 未安装：请先运行 pip install funasr（或参考 docs/stt/README.md）"
                    ) from e
                device = "cpu"
                try:
                    import torch

                    if torch.cuda.is_available():
                        device = "cuda"
                    else:
                        # 线程可配置（stt_infer_threads，0=自动 min(8,核数-2)）：
                        # 留核给实时链路、降低推理时风扇/发热
                        import os

                        from core.config import get_config

                        configured = int(getattr(get_config(), "stt_infer_threads", 0) or 0)
                        torch.set_num_threads(configured if configured > 0 else min(8, os.cpu_count() or 4))
                except ImportError:
                    pass
                kwargs = self._auto_model_kwargs()
                kwargs["device"] = device
                self._model = AutoModel(**kwargs)
                self._load_failed_until = 0.0
                self._last_load_error = ""
            except Exception as e:
                self._load_failed_until = now + 60.0
                self._last_load_error = str(e)[:200]
                raise
            finally:
                self._loading = False

    def change_model(self, model_name: str) -> None:
        if model_name == self.model_name and self._model is not None:
            return
        with self._lock:
            self._model = None
            self.model_name = model_name if model_name in FUNASR_MODEL_REPOS else "paraformer-zh"
        self.load_model()

    def _hotword_string(self, position: str, language: str) -> str:
        words = build_tech_hotwords(
            position, language, limit=400, custom=custom_hotwords_from_config(),
            extra=jd_hotwords_live(),
        )
        return " ".join(words)

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000,
                   position: str = "后端开发", language: str = "Python") -> str:
        if self._model is None:
            self.load_model()

        # FunASR 的 kaldi fbank 前端要求 float 波形（int16 会触发 torch Short 未实现）
        audio_f = audio.astype(np.float32)
        if audio_f.size and (np.abs(audio_f).max(initial=0.0) > 1.0):
            audio_f = audio_f / 32768.0
        if sample_rate != 16000:
            n_orig = len(audio_f)
            n_new = max(1, int(round(n_orig * 16000 / sample_rate)))
            indices = np.linspace(0, n_orig - 1, n_new).astype(np.int32)
            audio_f = audio_f[indices]

        generate_kwargs: dict[str, Any] = {"input": audio_f}
        if self.model_name.startswith("paraformer"):
            hotwords = self._hotword_string(position, language)
            if hotwords:
                generate_kwargs["hotword"] = hotwords
        if self.model_name == "sensevoice-small":
            generate_kwargs["language"] = "auto"
            generate_kwargs["use_itn"] = True

        try:
            results = self._model.generate(**generate_kwargs)
        except TypeError:
            generate_kwargs.pop("hotword", None)
            results = self._model.generate(**generate_kwargs)

        text = ""
        for item in results or []:
            if isinstance(item, dict) and item.get("text"):
                text = str(item["text"])
                break
        text = _FUNASR_TAG_RE.sub("", text).strip()
        # ct-punc 已恢复句读，跳过慢语速标点归一化以免误删（2026-11-03 全场零标点教训）
        return _postprocess(text, strip_slow_speech_punct=False) if text else ""

    def transcribe_stream_chunk(
        self,
        audio_f32: "np.ndarray",
        cache: dict,
        *,
        is_final: bool = False,
        position: str = "后端开发",
        language: str = "Python",
    ) -> str:
        """流式增量解码（仅 paraformer-zh-streaming）：cache 由调用方按语音段持有，
        每次喂 ~600ms 新音频，返回该片的增量文本；段末 is_final=True 收尾。"""
        if self._model is None:
            self.load_model()
        generate_kwargs: dict[str, Any] = {
            "input": audio_f32,
            "cache": cache,
            "is_final": is_final,
            "chunk_size": [0, 10, 5],
            "encoder_chunk_look_back": 4,
            "decoder_chunk_look_back": 1,
        }
        if self.model_name.startswith("paraformer"):
            hotwords = self._hotword_string(position, language)
            if hotwords:
                generate_kwargs["hotword"] = hotwords
        # 流式模型不支持 hotword（funasr 源码核实）：直接不传，省一次必败调用
        if self.model_name.endswith("streaming"):
            generate_kwargs.pop("hotword", None)
        try:
            results = self._model.generate(**generate_kwargs)
        except TypeError:
            # 离线模型个别版本不接受 hotword 参数——静默去掉重试
            generate_kwargs.pop("hotword", None)
            results = self._model.generate(**generate_kwargs)
        for item in results or []:
            if isinstance(item, dict) and item.get("text"):
                return str(item["text"])
        return ""


_PUNC_MODEL = None
_PUNC_LOCK = threading.Lock()
_PUNC_REPO = "iic/punc_ct-transformer_zh-cn-common-vocab272727-pytorch"


def restore_punctuation(text: str) -> str:
    """为流式 ASR 的无标点定稿文本补标点（ct-punc 独立单例，模型已随离线引擎下载）。

    供面试官流式定稿使用：流式 paraformer 不挂 punc，定稿文本经此恢复句读，
    保住问号检测/未完句持有依赖的标点信号。失败时原样返回（不抛错）。
    """
    text = (text or "").strip()
    if not text:
        return text
    global _PUNC_MODEL
    with _PUNC_LOCK:
        if _PUNC_MODEL is None:
            try:
                from funasr import AutoModel

                _PUNC_MODEL = AutoModel(
                    model=_PUNC_REPO,
                    disable_update=True,
                    disable_pbar=True,
                    disable_log=True,
                    device="cpu",
                )
            except Exception as e:  # noqa: BLE001
                _log.warning("punc model load failed: %s", e)
                return text
    try:
        # funasr 的 generate 非线程安全：转写改为池内并发后，两段可能同时
        # 补标点（punc 单次 <100ms，串行代价可忽略）
        with _PUNC_LOCK:
            if _PUNC_MODEL is None:
                return text
            results = _PUNC_MODEL.generate(input=text)
        for item in results or []:
            if isinstance(item, dict) and item.get("text"):
                return str(item["text"]).strip()
    except Exception as e:  # noqa: BLE001
        _log.warning("punc restore failed: %s", e)
    return text


# ---------------------------------------------------------------------------
# STTEngine – Whisper (local)
# ---------------------------------------------------------------------------

class STTEngine:
    """Speech-to-text engine using faster-whisper."""

    TEMPERATURE_FALLBACK = [0.0, 0.2]

    def __init__(self, model_size: str = "base", language: str = "zh"):
        self.model_size = model_size
        self.language = language
        self._model = None
        self._lock = threading.Lock()
        self._loading = False

    @staticmethod
    def _best_device() -> tuple[str, str]:
        try:
            import torch
            if torch.cuda.is_available():
                return "cuda", "float16"
        except ImportError:
            pass
        return "cpu", "int8"

    @staticmethod
    def _cpu_threads() -> int:
        # 留 2 个核给音频采集/VAD/LLM 流式等实时链路线程：
        # whisper 推理默认吃满全部核时，drain 线程会被饿死导致原始音频被丢
        # （日志曾出现单会话丢 7125 块 ≈ 7.6 分钟音频）。
        import os

        cores = os.cpu_count() or 4
        return max(1, min(cores, cores - 2))

    def load_model(self):
        with self._lock:
            if self._model is not None:
                return
            self._loading = True
            try:
                from faster_whisper import WhisperModel
                device, compute_type = self._best_device()
                model_kwargs: dict = {"device": device, "compute_type": compute_type}
                if device == "cpu":
                    from core.config import get_config

                    configured = int(getattr(get_config(), "stt_infer_threads", 0) or 0)
                    model_kwargs["cpu_threads"] = configured if configured > 0 else self._cpu_threads()
                self._model = WhisperModel(self.model_size, **model_kwargs)
            finally:
                self._loading = False

    def change_model(self, model_size: str):
        if model_size == self.model_size and self._model is not None:
            return
        with self._lock:
            self._model = None
            self.model_size = model_size
        self.load_model()

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000,
                   position: str = "后端开发", language: str = "Python") -> str:
        if self._model is None:
            self.load_model()

        audio_f = audio.astype(np.float32)
        if audio_f.max() > 1.0:
            audio_f = audio_f / 32768.0

        whisper_lang: Optional[str] = None if self.language in ("auto", "zh-en") else self.language
        initial_prompt = _build_initial_prompt(position, language)
        hotwords_str = " ".join(
            build_tech_hotwords(
                position, language, limit=900, custom=custom_hotwords_from_config(),
                extra=jd_hotwords_live(),
            )
        )

        kwargs = dict(
            language=whisper_lang,
            beam_size=3,
            temperature=self.TEMPERATURE_FALLBACK,
            initial_prompt=initial_prompt,
            condition_on_previous_text=False,
            vad_filter=True,
            vad_parameters=dict(
                min_silence_duration_ms=300,
                speech_pad_ms=200,
            ),
            word_timestamps=False,
            no_speech_threshold=0.6,
            log_prob_threshold=-1.0,
        )

        try:
            segments, _ = self._model.transcribe(audio_f, hotwords=hotwords_str, **kwargs)
        except TypeError:
            segments, _ = self._model.transcribe(audio_f, **kwargs)

        texts = []
        for seg in segments:
            text = seg.text.strip()
            if not text:
                continue
            if _looks_like_whisper_hallucination(seg, text):
                continue
            texts.append(text)

        return _postprocess(" ".join(texts))

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    @property
    def is_loading(self) -> bool:
        return self._loading
