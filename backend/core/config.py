from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Literal, Optional, Any
import hashlib
import hmac
import json
import math
import os
import secrets

from core.logger import get_logger

logger = get_logger(__name__)
import shutil
import threading

logger = get_logger(__name__)

DEFAULT_TEMPERATURE = 0.5
DEFAULT_MAX_TOKENS = 4096
_MODEL_HEALTH_FINGERPRINT_KEY = secrets.token_bytes(32)

# LLM 接口协议（模型级配置 api_type 的取值范围）
API_TYPE_OPENAI = "openai"
API_TYPE_ANTHROPIC = "anthropic"
API_TYPE_RESPONSES = "responses"
API_TYPE_OPTIONS = [API_TYPE_OPENAI, API_TYPE_ANTHROPIC, API_TYPE_RESPONSES]


def _finite_number(value: Any, fallback: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(parsed):
        return fallback
    return parsed


def normalize_llm_temperature(value: Any) -> float:
    parsed = _finite_number(value, DEFAULT_TEMPERATURE)
    return max(0.0, min(2.0, parsed))


def normalize_llm_max_tokens(value: Any) -> int:
    parsed = _finite_number(value, DEFAULT_MAX_TOKENS)
    return max(256, min(32768, int(parsed)))

_BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.environ.get("IA_CONFIG_PATH") or os.path.join(_BACKEND_DIR, "config.json")
CONFIG_EXAMPLE = os.path.join(_BACKEND_DIR, "config.example.json")


class ModelConfig(BaseModel):
    name: str = "Default"
    api_base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    model: str = "gpt-4o-mini"
    # 接口协议：openai=Chat Completions，anthropic=Messages，responses=Responses
    api_type: str = API_TYPE_OPENAI
    supports_think: bool = False
    supports_vision: bool = False
    enabled: bool = True
    think_enabled_params: dict[str, Any] = Field(default_factory=dict)
    think_disabled_params: dict[str, Any] = Field(default_factory=dict)

    @field_validator("api_type", mode="before")
    @classmethod
    def _normalize_api_type(cls, value: Any) -> str:
        normalized = str(value or "").strip().lower()
        if normalized not in API_TYPE_OPTIONS:
            return API_TYPE_OPENAI
        return normalized


def model_health_fingerprint(model: Any) -> str:
    """Return a process-local opaque identity for health-check ownership.

    The API key participates so changing credentials invalidates an old
    health result, but the key itself (and a reusable unsalted hash of it) is
    never exposed to the frontend.
    """

    fields = (
        str(getattr(model, "name", "") or "").strip(),
        str(getattr(model, "api_base_url", "") or "").strip().rstrip("/"),
        str(getattr(model, "model", "") or "").strip(),
        str(getattr(model, "api_type", "") or "").strip() or API_TYPE_OPENAI,
        str(getattr(model, "api_key", "") or ""),
    )
    payload = "\x1f".join(fields).encode("utf-8", errors="surrogatepass")
    return hmac.new(
        _MODEL_HEALTH_FINGERPRINT_KEY,
        payload,
        hashlib.sha256,
    ).hexdigest()[:24]


def _default_model_config() -> ModelConfig:
    return ModelConfig(
        name="请在 config.json 中配置",
        api_base_url="https://api.openai.com/v1",
        api_key="",
        model="gpt-4o-mini",
    )


class AppConfig(BaseModel):
    models: list[ModelConfig] = Field(default_factory=lambda: [_default_model_config()])
    active_model: int = 0

    temperature: float = 0.5
    max_tokens: int = 4096
    think_mode: bool = False
    # 推理强度: off=关闭, low/medium/high/xhigh 分别对应低/中/高/超高强度推理
    think_effort: Literal["off", "low", "medium", "high", "xhigh"] = "off"

    # 语音识别：whisper=本地 faster-whisper，funasr=本地 FunASR（paraformer/SenseVoice），
    # doubao=豆包语音识别 API，generic=OpenAI-compatible HTTP ASR
    stt_provider: str = "whisper"
    whisper_model: str = "base"
    # "auto" is more robust for Chinese interview speech mixed with English terms.
    whisper_language: str = "auto"
    # 启动时预加载 whisper 降级模型（远程 ASR 为主引擎时，~300MB 内存换更快降级）
    whisper_preload: bool = False
    # FunASR 本地模型（stt_provider=funasr 时使用）：首次使用需显式下载（设置页有下载按钮）
    funasr_model: str = "paraformer-zh"
    # 本地 ASR 自定义热词（岗位 -> 空格分隔词串；"通用" 键对所有岗位生效）。
    # 与内置 TECH_VOCAB 合并后传给 FunASR(paraformer)/Whisper 做偏置。
    stt_hotwords: dict[str, str] = Field(default_factory=dict)
    # 远程 ASR（豆包/通用）失败时的降级引擎：whisper（默认）/funasr/none（不降级）。
    # 主链路本身是本地引擎时此配置不生效（本地引擎失败无需再降级）。
    stt_fallback_provider: str = "whisper"
    # 本地 ASR 推理线程数：0=自动（min(8, 核数-2)）；调小降温降噪，调大更快。
    # 改动重启后端生效。
    stt_infer_threads: int = 0
    # 豆包语音识别 API（当 stt_provider=doubao 时使用），使用小时版 + WebSocket 双流式
    doubao_stt_app_id: str = ""
    doubao_stt_access_token: str = ""
    # 新版控制台 API Key（优先于 app_id + access_token）
    doubao_stt_api_key: str = ""
    # 资源 ID：豆包流式语音识别模型2.0 小时版
    doubao_stt_resource_id: str = "volc.seedasr.sauc.duration"
    # 热词表 ID：在自学习平台上传热词文件后获得；有则传入请求，没有则不传
    doubao_stt_boosting_table_id: str = ""
    # 通用 ASR（OpenAI-compatible multipart: POST /audio/transcriptions）
    generic_stt_api_base_url: str = ""
    generic_stt_api_key: str = ""
    generic_stt_model: str = ""
    # 自定义 HTTP header，JSON 格式如 {"X-Custom":"value"} 或每行 Key: Value
    generic_stt_custom_headers: str = ""
    # 实时辅助候选人麦克风 ASR：默认关闭；开启后默认本地 Whisper，避免额外远程识别成本。
    candidate_asr_enabled: bool = False
    candidate_stt_provider: str = "whisper"
    candidate_whisper_model: str = ""
    candidate_whisper_language: str = ""
    candidate_remote_stt_enabled: bool = False
    # 候选人真实回答上下文：下一轮问题可携带，追问时强优先，非追问时作为可忽略背景。
    candidate_context_enabled: bool = True
    # 候选人上下文等待：0=不等（有则用、无则略，绝不拖慢主流程——用户指令）
    candidate_context_wait_ms: int = 0
    candidate_context_max_chars: int = 900
    candidate_context_min_chars: int = 6
    candidate_streaming_asr_enabled: bool = True
    candidate_streaming_asr_interval_ms: int = 1500
    # 只用于“我的麦克风”：始终共享读取；开启后冲突时会尝试更保守的采样与默认输入设备。
    candidate_mic_compatibility_mode: bool = True

    position: str = "后端开发"
    language: str = "Python"
    resume_text: Optional[str] = None
    # 当前生效的简历对应的历史记录 id（写入 config.json；简历正文仍不入库）
    resume_active_history_id: Optional[int] = None

    auto_detect: bool = True
    silence_threshold: float = 0.01
    # Lower default reduces turn latency after interviewer finishes speaking.
    silence_duration: float = 1.2
    # 同时生成答案的最大路数（受可用模型数限制）
    max_parallel_answers: int = 2
    # 答案区流式输出时，距底部小于该像素则自动滚到底（调小便于手动上滑回看）
    answer_autoscroll_bottom_px: int = 40
    # 转写广播/入历史/自动答题：去标点后的有效字符（中英数字）至少为该值；过滤「嗯」等
    transcription_min_sig_chars: int = 2
    # 实时辅助：多段 ASR 合并后再写入转写/触发自动答题。上一段结束后若超过该秒数仍无新段则送出；0=关闭合并（恢复每段立即发送）
    assist_transcription_merge_gap_sec: float = 2.0
    # 从第一段 ASR 起最长等待（秒），超时强制送出，避免对方长停顿导致永远不触发
    assist_transcription_merge_max_sec: float = 12.0
    # 主链路 VAD 单段最长语音（秒），避免面试官连续讲话被攒成超长音频导致远程 ASR 超时。
    # 2026-11-03 实测 18s 会把 20-31s 的长问题硬切成两问，本地 FunASR 32s 推理 ~3s 可接受。
    assist_vad_max_speech_sec: float = 32.0
    # 主链路 VAD 单段最短语音（秒）；短于该值的片段视为噪声/语气词丢弃，不送 STT。
    # 调小可减少短句被误丢（漏听），调大可减少噪声片段送 STT。原硬编码 0.5。
    assist_vad_min_speech_sec: float = 0.3
    # 自适应噪声底：门限 = max(silence_threshold, 底噪 × 10^(margin_db/20))，
    # 且被"近期语音峰值 × 0.5"封顶（信噪比不够时自动退回固定阈值，不会更差）。
    # 关掉即回到纯固定阈值（旧行为）。
    assist_vad_adaptive: bool = True
    assist_vad_noise_margin_db: float = 6.0
    # 实时辅助：问句候选组在最后一条有效追问后静默超过该秒数再确认提交
    assist_asr_confirm_window_sec: float = 0.45
    # 实时辅助：单个"promote"问句组（一句话成题）的确认秒数；调小换触发时延。
    # 低于 1.15 后，(0.7,1.15)s 间隔到达的补充句会从"并进同组"退化为"拆开+丢尾"
    # （回放实测：问句后 1s 的「控制台里面」旧值能并组），0.9 为折中
    # （读端钳制 0.1~2.0，见 asr_state）
    assist_asr_fast_confirm_sec: float = 1.15
    # 实时辅助：候选问句组从第一条有效追问开始的最长等待时间
    assist_asr_group_max_wait_sec: float = 1.2
    # 实时辅助：问句派发后的晚到约束尾句宽限（秒），期间尾句会并进同一问。
    # 10-25 日志 14 次命中（尾句相对派发 +0~1s）；11 月日志"零命中"是回放场景
    # 不含尾句，不是模式消失——说完才补的尾句（如「用 Java 写」）实测相对派发
    # 间隔 1.3~1.9s，压到 0.5 会系统性漏接且静默丢弃（读端钳制 0~3s，见 asr_state）
    assist_asr_late_constraint_grace_sec: float = 1.2
    # 实时辅助：确认新问句组后是否中断仍在生成的旧 ASR 回答
    assist_asr_interrupt_running: bool = True
    # 面试官声道流式 ASR：说完立即定稿（跳过整段推理等待），解码与说话并行。
    # stt_provider=funasr 用本地 paraformer-streaming：边说边出字（interviewer_partial）；
    # doubao 用 nostream 接口流式输入：同模型同热词，无中途字幕，段尾负包收全量。
    # 流式引擎失败/空结果（doubao 30s 冷却）时自动回退离线整段转写。
    interviewer_streaming_asr: bool = True
    # 面试官段转写并发度（段与段之间无依赖）：单线程时一场 553 段的队列积压
    # p90 达 16s。转写并发、发布仍按入队顺序串行，组句器不跨线程。
    # doubao 是远程调用，2~3 已能覆盖段间隔；调高只会堆连接数。
    interviewer_asr_concurrency: int = 3
    # 连贯语音段（间隔 <=1.5s）转写无终止标点时的未完句持有秒数：等续句并回同一问，
    # 防止长问题尾句被拆成独立问题；0=关闭持有。有终止标点的完整句不受影响。
    assist_asr_contiguous_hold_sec: float = 4.5
    # 话语级组装（根治「一句话被 VAD 拆成多问」）：按语音时间轴拼接相邻段，
    # 只在「终止标点 + 疑问信号 + 句末静音」同时满足时提交；关闭后回退旧链路。
    assist_utterance_assembler_enabled: bool = True
    # 同一句话的语音间隔上限：本段起点距上段语音终点 <= 该值即视为续句，
    # 与 STT 耗时/队列积压无关（旧 merge gap 按 ASR 结果到达时刻计时，必然失效）。
    # 2026-11-18 真机对账 2.0→3.0：换气想词（2~3s 停顿）的同句两半不再被拆成两题。
    assist_utterance_join_gap_sec: float = 3.0
    # 换句的最小停顿：新段起点距上段语音终点超过该值，且两句结构都闭合时才断开。
    # 面试官换口气（0.5~1.2s）接着说的是同一句；11-18 两场 4 次「一题拆两题」
    # 全是 0.1~1.0s 的换气停顿，没一次是真的换句。
    assist_utterance_split_gap_sec: float = 1.2
    # 句末静音达到该值且结构闭合才提交；与 STT 耗时并行，通常不额外增加等待。
    assist_utterance_close_silence_sec: float = 1.2
    # 结构不闭合（半句）时的兜底静音：超过则按「可能没说完」提交，避免永远不答。
    assist_utterance_force_silence_sec: float = 3.0
    # 单次发言的语音时长上限：超过强制结算，防止长独白无限拼接。
    # 取 30s：2026-11-09 实测一段完整长问题语音 19.6s，18s 会把正常长句截成半句。
    assist_utterance_max_voice_sec: float = 30.0
    # 单次发言最多拼接的 ASR 段数。
    assist_utterance_max_parts: int = 6
    # 话语级组装的派发宽限（秒）：闭合时已等过句末静音，默认不再额外等待。
    # 旧链路的 1.2s 尾句宽限只服务 append_late_constraint_tail（新链路不调用），
    # 保留非 0 值等于每问白加这么多延迟。
    assist_utterance_dispatch_grace_sec: float = 0.0
    # 实时辅助：高 churn 场景下自动切短答，优先跟住最新问题
    assist_high_churn_short_answer: bool = False
    # 答题风格 v2：骨架轮换 + 因果链深度 + 不设字数区间（见 docs/方案-生成质量v2-2026-11-10.md）。
    # False 时回退到"八股题收在坑上 + 字数区间"的旧提示词，可一键切回基线。
    answer_style_v2: bool = False
    # 实时语音问答默认输出 token 上限；详细模式 900-1500 字需要 ~2000 token 空间。
    assist_realtime_max_tokens: int = 2200
    # 高 churn 短答模式的更严格 token 上限；260 字追问约需 340-400 token（审查 P2-1）。
    assist_realtime_high_churn_max_tokens: int = 420
    # stop 时等待 answer worker 收尾的最长时间；压测 interviewer 转写链路时可设为 0。
    assist_stop_answer_wait_sec: float = 3.0
    # stop 时等待面试官 ASR segment worker 清空队列的最长时间；本地 Whisper 需要更宽裕。
    assist_interviewer_asr_drain_timeout_sec: float = 6.0
    # 电脑截图区域：full=全屏，left_half/right_half/top_half/bottom_half=对应半屏
    screen_capture_region: str = "left_half"
    # 截图送入识图模型前的最长边限制；0=不缩放。默认 1600 兼顾题面可读性与 token/带宽。
    screen_capture_max_long_edge: int = 1600
    # 多图截图判题：最后一次截图后等待多少秒再提交整批图片
    multi_screen_capture_idle_sec: float = 10.0
    # 笔试模式：截屏后选择题直接输出答案，编程题直接输出代码，不做分析
    written_exam_mode: bool = False
    # 笔试模式下是否开启 think（深度思考），默认关闭以加快响应
    written_exam_think: bool = False
    # 全局鼠标触发：笔试客户端常吞键盘热键，鼠标钩子受影响小得多。
    # 由 backend/services/mouse_trigger.py 用 pynput 观察，触发经 stdout 哨兵交给 Electron。
    mouse_trigger_enabled: bool = False
    # 触发的动作，取值见 mouse_trigger.MOUSE_TRIGGER_ACTIONS
    mouse_trigger_action: str = "askFromServerScreen"
    # 触发按键：middle=中键，x1/x2=鼠标侧键
    mouse_trigger_button: str = "middle"

    # --- Knowledge Base ---
    # 路径相对 backend/ 目录解析; 默认值与 .gitignore (backend/data/kb/) 对齐。
    kb_enabled: bool = False
    kb_dir: str = "data/kb"
    kb_db_path: str = "data/kb.sqlite"
    kb_cache_dir: str = "data/kb_cache"
    kb_top_k: int = 4
    kb_deadline_ms: int = 150
    kb_asr_deadline_ms: int = 80
    # BM25 对稀疏语料区分度低 (常返回很小的分数), MVP 只靠 top_k + 排序,
    # 将 min_score 设为 0 关闭阈值过滤; 上线后看热点 query 再调。
    kb_min_score: float = 0.0
    kb_chunk_max_chars: int = 800
    kb_prompt_excerpt_chars: int = 300
    kb_trigger_modes: list[str] = Field(
        default_factory=lambda: ["asr_realtime", "manual_text", "written_exam"]
    )
    kb_file_extensions: list[str] = Field(
        default_factory=lambda: [".md", ".txt", ".log", ".docx", ".pdf"]
    )
    kb_ocr_enabled: bool = False
    kb_vision_caption_enabled: bool = False
    kb_max_upload_bytes: int = 20 * 1024 * 1024
    kb_recent_hits_capacity: int = 50
    kb_asr_min_query_chars: int = 6

    # --- Review (面试复盘) ---
    review_enabled: bool = False
    review_model_index: int = 0

    @field_validator("temperature", mode="before")
    @classmethod
    def _normalize_temperature_field(cls, value: Any) -> float:
        return normalize_llm_temperature(value)

    @field_validator("max_tokens", mode="before")
    @classmethod
    def _normalize_max_tokens_field(cls, value: Any) -> int:
        return normalize_llm_max_tokens(value)

    @model_validator(mode="after")
    def _ensure_valid_models(self):
        if self.stt_provider == "iflytek":
            logger.warning(
                "检测到已废弃的 stt_provider=iflytek；请在设置中改为 generic 或 whisper"
            )
        if self.candidate_stt_provider == "iflytek":
            logger.warning(
                "检测到已废弃的 candidate_stt_provider=iflytek；已重置为 whisper"
            )
            self.candidate_stt_provider = "whisper"
        if self.candidate_stt_provider not in STT_PROVIDER_OPTIONS:
            logger.warning(
                "candidate_stt_provider=%r 不支持，已重置为 whisper",
                self.candidate_stt_provider,
            )
            self.candidate_stt_provider = "whisper"
        if self.candidate_stt_provider in ("doubao", "generic") and not self.candidate_remote_stt_enabled:
            self.candidate_stt_provider = "whisper"
        self.temperature = normalize_llm_temperature(self.temperature)
        self.max_tokens = normalize_llm_max_tokens(self.max_tokens)
        self.candidate_context_wait_ms = max(0, min(2000, int(self.candidate_context_wait_ms or 0)))
        self.candidate_context_max_chars = max(100, min(4000, int(self.candidate_context_max_chars or 900)))
        self.candidate_context_min_chars = max(1, min(100, int(self.candidate_context_min_chars or 6)))
        self.assist_realtime_max_tokens = max(256, min(4096, int(self.assist_realtime_max_tokens or 2200)))
        self.assist_realtime_high_churn_max_tokens = max(
            128,
            min(self.assist_realtime_max_tokens, int(self.assist_realtime_high_churn_max_tokens or 320)),
        )
        self.candidate_streaming_asr_interval_ms = max(800, min(5000, int(self.candidate_streaming_asr_interval_ms or 1500)))
        self.candidate_mic_compatibility_mode = bool(self.candidate_mic_compatibility_mode)
        wl = (self.whisper_language or "").strip()
        if wl and wl != "auto":
            import re as _re
            if not _re.match(r"^[a-z]{2}(-[A-Z]{2})?$", wl):
                logger.warning(
                    "whisper_language=%r 格式不正确，已重置为 auto (应为 ISO 639-1 码如 en/zh)", wl
                )
                self.whisper_language = "auto"
        cwl = (self.candidate_whisper_language or "").strip()
        if cwl and cwl != "auto":
            import re as _re
            if not _re.match(r"^[a-z]{2}(-[A-Z]{2})?$", cwl):
                logger.warning(
                    "candidate_whisper_language=%r 格式不正确，已重置为空（沿用 whisper_language）",
                    cwl,
                )
                self.candidate_whisper_language = ""
        self.stt_infer_threads = max(0, min(64, int(self.stt_infer_threads or 0)))
        fbp = (self.stt_fallback_provider or "").strip().lower()
        if fbp not in STT_FALLBACK_PROVIDER_OPTIONS:
            logger.warning("stt_fallback_provider=%r 不支持，已重置为 whisper", fbp)
            self.stt_fallback_provider = "whisper"
        fm = (self.funasr_model or "").strip()
        if fm not in FUNASR_MODEL_OPTIONS:
            logger.warning("funasr_model=%r 不支持，已重置为 paraformer-zh", fm)
            self.funasr_model = "paraformer-zh"
        if not isinstance(self.stt_hotwords, dict):
            self.stt_hotwords = {}
        self.stt_hotwords = {
            str(k).strip(): str(v).strip()
            for k, v in self.stt_hotwords.items()
            if str(k).strip() and str(v).strip()
        }
        if not self.models:
            self.models = [_default_model_config()]
        self.screen_capture_max_long_edge = max(0, min(4000, int(self.screen_capture_max_long_edge or 0)))
        self.assist_vad_max_speech_sec = max(6.0, min(60.0, float(self.assist_vad_max_speech_sec or 32.0)))
        self.assist_vad_min_speech_sec = max(0.1, min(2.0, float(self.assist_vad_min_speech_sec or 0.3)))
        self.assist_vad_adaptive = bool(self.assist_vad_adaptive)
        self.assist_vad_noise_margin_db = max(
            0.0, min(18.0, float(self.assist_vad_noise_margin_db or 6.0))
        )
        self.assist_asr_contiguous_hold_sec = max(
            0.0,
            min(15.0, float(self.assist_asr_contiguous_hold_sec if self.assist_asr_contiguous_hold_sec is not None else 4.5)),
        )
        self.assist_utterance_assembler_enabled = bool(self.assist_utterance_assembler_enabled)
        self.assist_utterance_join_gap_sec = max(
            0.3, min(4.0, float(self.assist_utterance_join_gap_sec or 3.0))
        )
        # 钳制区间与 config_payload.normalize_utterance_cfg / assist.utterance 一致
        self.assist_utterance_split_gap_sec = max(
            0.3, min(3.0, float(self.assist_utterance_split_gap_sec or 1.2))
        )
        self.assist_utterance_close_silence_sec = max(
            0.4, min(3.0, float(self.assist_utterance_close_silence_sec or 1.2))
        )
        self.assist_utterance_force_silence_sec = max(
            self.assist_utterance_close_silence_sec + 0.1,
            min(10.0, float(self.assist_utterance_force_silence_sec or 3.0)),
        )
        self.assist_utterance_max_voice_sec = max(
            10.0, min(60.0, float(self.assist_utterance_max_voice_sec or 30.0))
        )
        self.assist_utterance_max_parts = max(
            1, min(20, int(self.assist_utterance_max_parts or 6))
        )
        self.assist_utterance_dispatch_grace_sec = max(
            0.0, min(2.0, float(self.assist_utterance_dispatch_grace_sec or 0.0))
        )
        self.assist_stop_answer_wait_sec = max(0.0, min(20.0, float(self.assist_stop_answer_wait_sec)))
        self.assist_interviewer_asr_drain_timeout_sec = max(
            0.5,
            min(30.0, float(self.assist_interviewer_asr_drain_timeout_sec or 6.0)),
        )
        self.active_model = max(0, min(int(self.active_model), len(self.models) - 1))
        if not getattr(self.models[self.active_model], "enabled", True):
            for i, model in enumerate(self.models):
                if getattr(model, "enabled", True):
                    self.active_model = i
                    break
        self.review_model_index = max(0, min(int(self.review_model_index), len(self.models) - 1))
        return self

    def get_active_model(self) -> ModelConfig:
        idx = max(0, min(self.active_model, len(self.models) - 1))
        return self.models[idx]

    def get_review_model(self) -> ModelConfig:
        idx = max(0, min(self.review_model_index, len(self.models) - 1))
        return self.models[idx]


_config: Optional[AppConfig] = None
_config_lock = threading.RLock()


def get_config() -> AppConfig:
    global _config
    with _config_lock:
        if _config is None:
            _config = _load_config()
        return _config


def update_config(updates: dict) -> AppConfig:
    global _config
    with _config_lock:
        cfg = get_config()
        data = cfg.model_dump()
        for k, v in updates.items():
            if hasattr(cfg, k):
                data[k] = v
        _config = AppConfig(**data)
        _save_config(_config)
        return _config


def _load_config() -> AppConfig:
    _custom_path = os.environ.get("IA_CONFIG_PATH")
    if not os.path.exists(CONFIG_FILE):
        if _custom_path:
            logger.warning("IA_CONFIG_PATH=%s does not exist, using defaults", _custom_path)
            return AppConfig()
        if os.path.exists(CONFIG_EXAMPLE):
            shutil.copy2(CONFIG_EXAMPLE, CONFIG_FILE)
            print("[Config] 已从 config.example.json 创建 config.json，请填入你的 API Key")
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                return AppConfig(**json.load(f))
        except Exception as e:
            print(f"[Config] 配置文件解析失败: {e}，使用默认配置")
    return AppConfig()


def _save_config(cfg: AppConfig) -> bool:
    try:
        data = cfg.model_dump()
        data.pop("resume_text", None)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except Exception as e:
        logger.warning("保存配置失败: %s", e, exc_info=True)
        return False


POSITION_OPTIONS = [
    "前端开发", "后端开发", "全栈开发", "算法工程师", "测试开发",
    "机器学习工程师", "数据开发", "DBA", "产品经理", "项目经理",
]
LANGUAGE_OPTIONS = [
    "Python", "Java", "C++", "JavaScript", "TypeScript",
    "Go", "SQL",
]
WHISPER_MODEL_OPTIONS = ["tiny", "base", "small", "medium", "large-v3"]
# 远程 ASR 失败降级目标：本地引擎或关闭
STT_FALLBACK_PROVIDER_OPTIONS = ["whisper", "funasr", "none"]
# FunASR 本地模型（中文面试场景推荐 paraformer-zh：准确率高、CPU 快、支持热词）
FUNASR_MODEL_OPTIONS = ["paraformer-zh", "sensevoice-small", "paraformer-zh-streaming"]
# 语音识别引擎：whisper=本地，funasr=本地 FunASR，doubao=豆包 API，generic=OpenAI-compatible HTTP ASR
STT_PROVIDER_OPTIONS = ["whisper", "funasr", "doubao", "generic"]
# 电脑截图区域
SCREEN_CAPTURE_REGION_OPTIONS = ["full", "left_half", "right_half", "top_half", "bottom_half"]
