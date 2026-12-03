from core.config import model_health_fingerprint
from services.storage.resume_history import get_filename_for_id


# 话语级组装/断句节奏配置：此前 config_payload / router / core.config / assist.utterance
# 四处各写一份钳制逻辑，已经出现分歧（router 的 force_silence 下限是 0.5，
# core.config 是 close_silence + 0.1）。这里收敛成唯一实现，router 直接复用。
# TODO(config.py): core.config 的 model_validator 后续应改为调用本函数，彻底消除重复。
UTTERANCE_CFG_FIELDS = (
    "assist_utterance_assembler_enabled",
    "assist_utterance_join_gap_sec",
    "assist_utterance_split_gap_sec",
    "assist_utterance_close_silence_sec",
    "assist_utterance_force_silence_sec",
    "assist_utterance_max_voice_sec",
    "assist_utterance_max_parts",
    "assist_utterance_dispatch_grace_sec",
)

_UTTERANCE_DEFAULTS = {
    "assist_utterance_assembler_enabled": True,
    "assist_utterance_join_gap_sec": 2.0,
    "assist_utterance_split_gap_sec": 1.2,
    "assist_utterance_close_silence_sec": 1.2,
    "assist_utterance_force_silence_sec": 3.0,
    "assist_utterance_max_voice_sec": 30.0,
    "assist_utterance_max_parts": 6,
    "assist_utterance_dispatch_grace_sec": 0.0,
}


def _cfg_value(source, name: str, default):
    """同时兼容配置对象与 dict（router 里传的是待写入的字段子集）。"""
    if isinstance(source, dict):
        value = source.get(name, default)
    else:
        value = getattr(source, name, default)
    return default if value is None else value


def normalize_utterance_cfg(source) -> dict:
    """把话语级组装配置钳到合法区间，返回规范化后的完整字段字典。

    与之前各处的关键差异：**只有 None/缺失才回落默认值**，不再用 `x or 默认值`
    （0.0 是合法值，例如 dispatch_grace=0 表示不再额外等待尾句）；
    force_silence 的下限跟随 close_silence + 0.1，而不是固定的 0.5。
    """
    defaults = _UTTERANCE_DEFAULTS

    def as_float(name: str) -> float:
        try:
            return float(_cfg_value(source, name, defaults[name]))
        except (TypeError, ValueError):
            return float(defaults[name])

    def as_int(name: str) -> int:
        try:
            return int(_cfg_value(source, name, defaults[name]))
        except (TypeError, ValueError):
            return int(defaults[name])

    close_silence = max(0.4, min(3.0, as_float("assist_utterance_close_silence_sec")))
    return {
        "assist_utterance_assembler_enabled": bool(
            _cfg_value(source, "assist_utterance_assembler_enabled", defaults["assist_utterance_assembler_enabled"])
        ),
        "assist_utterance_join_gap_sec": max(0.3, min(4.0, as_float("assist_utterance_join_gap_sec"))),
        "assist_utterance_split_gap_sec": max(0.3, min(3.0, as_float("assist_utterance_split_gap_sec"))),
        "assist_utterance_close_silence_sec": close_silence,
        "assist_utterance_force_silence_sec": max(
            close_silence + 0.1,
            min(10.0, as_float("assist_utterance_force_silence_sec")),
        ),
        "assist_utterance_max_voice_sec": max(10.0, min(60.0, as_float("assist_utterance_max_voice_sec"))),
        "assist_utterance_max_parts": max(1, min(20, as_int("assist_utterance_max_parts"))),
        "assist_utterance_dispatch_grace_sec": max(
            0.0, min(2.0, as_float("assist_utterance_dispatch_grace_sec"))
        ),
    }


def _secret_set(value) -> bool:
    """凭据是否已配置。只用于 *_set 标记，绝不回显内容本身。"""
    return bool(str(value or "").strip())


def _mouse_trigger_status() -> dict:
    """鼠标钩子的当前状态；任何异常都不能影响 /api/config 的主流程。"""
    try:
        from services import mouse_trigger

        return mouse_trigger.get_status()
    except Exception:
        return {"running": False, "available": False, "reason": "", "action": "", "button": "middle"}


def build_config_payload(cfg) -> dict:
    active_model = cfg.get_active_model()
    resume_active_history_id = getattr(cfg, "resume_active_history_id", None)
    utterance = normalize_utterance_cfg(cfg)
    return {
        "models": [
            {
                "name": model.name,
                "api_type": getattr(model, "api_type", "openai") or "openai",
                "supports_think": model.supports_think,
                "supports_vision": model.supports_vision,
                "enabled": getattr(model, "enabled", True),
                "health_fingerprint": model_health_fingerprint(model),
            }
            for model in cfg.models
        ],
        "max_parallel_answers": getattr(cfg, "max_parallel_answers", 2),
        "active_model": cfg.active_model,
        "model_name": active_model.name,
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
        "think_mode": cfg.think_mode,
        "think_effort": cfg.think_effort,
        "stt_provider": cfg.stt_provider,
        "whisper_model": cfg.whisper_model,
        "whisper_language": cfg.whisper_language,
        "whisper_preload": cfg.whisper_preload,
        "funasr_model": getattr(cfg, "funasr_model", "paraformer-zh") or "paraformer-zh",
        "stt_hotwords": getattr(cfg, "stt_hotwords", {}) or {},
        "stt_fallback_provider": getattr(cfg, "stt_fallback_provider", "whisper") or "whisper",
        "stt_infer_threads": int(getattr(cfg, "stt_infer_threads", 0) or 0),
        # 凭据类字段一律不回显明文（与下面 api_key_set、/config/models-full 的 has_key 口径一致）。
        # 原字段保留空串占位，避免前端读 undefined；是否已配置改看对应的 *_set 标记。
        # generic_stt_custom_headers 可能含 Authorization，同样按凭据处理。
        "doubao_stt_app_id": cfg.doubao_stt_app_id or "",
        "doubao_stt_access_token": "",
        "doubao_stt_access_token_set": _secret_set(cfg.doubao_stt_access_token),
        "doubao_stt_api_key": "",
        "doubao_stt_api_key_set": _secret_set(getattr(cfg, "doubao_stt_api_key", "")),
        "doubao_stt_resource_id": cfg.doubao_stt_resource_id or "",
        "doubao_stt_boosting_table_id": cfg.doubao_stt_boosting_table_id or "",
        "generic_stt_api_base_url": getattr(cfg, "generic_stt_api_base_url", "") or "",
        "generic_stt_api_key": "",
        "generic_stt_api_key_set": _secret_set(getattr(cfg, "generic_stt_api_key", "")),
        "generic_stt_model": getattr(cfg, "generic_stt_model", "") or "",
        "generic_stt_custom_headers": "",
        "generic_stt_custom_headers_set": _secret_set(
            getattr(cfg, "generic_stt_custom_headers", "")
        ),
        "candidate_asr_enabled": bool(getattr(cfg, "candidate_asr_enabled", False)),
        "candidate_stt_provider": getattr(cfg, "candidate_stt_provider", "whisper") or "whisper",
        "candidate_whisper_model": getattr(cfg, "candidate_whisper_model", "") or "",
        "candidate_whisper_language": getattr(cfg, "candidate_whisper_language", "") or "",
        "candidate_remote_stt_enabled": bool(getattr(cfg, "candidate_remote_stt_enabled", False)),
        "candidate_context_enabled": bool(getattr(cfg, "candidate_context_enabled", True)),
        "candidate_context_wait_ms": max(0, min(2000, int(getattr(cfg, "candidate_context_wait_ms", 200) or 0))),
        "candidate_context_max_chars": max(100, min(4000, int(getattr(cfg, "candidate_context_max_chars", 900) or 900))),
        "candidate_context_min_chars": max(1, min(100, int(getattr(cfg, "candidate_context_min_chars", 6) or 6))),
        "candidate_streaming_asr_enabled": bool(getattr(cfg, "candidate_streaming_asr_enabled", True)),
        "candidate_streaming_asr_interval_ms": max(800, min(5000, int(getattr(cfg, "candidate_streaming_asr_interval_ms", 1500) or 1500))),
        "candidate_mic_compatibility_mode": bool(getattr(cfg, "candidate_mic_compatibility_mode", True)),
        "position": cfg.position,
        "language": cfg.language,
        "auto_detect": cfg.auto_detect,
        "silence_threshold": cfg.silence_threshold,
        "silence_duration": cfg.silence_duration,
        "answer_autoscroll_bottom_px": max(4, min(400, getattr(cfg, "answer_autoscroll_bottom_px", 40))),
        "transcription_min_sig_chars": max(1, min(50, getattr(cfg, "transcription_min_sig_chars", 2))),
        "assist_transcription_merge_gap_sec": max(
            0.0, min(15.0, float(getattr(cfg, "assist_transcription_merge_gap_sec", 2.0) or 0.0))
        ),
        "assist_transcription_merge_max_sec": max(
            1.0, min(120.0, float(getattr(cfg, "assist_transcription_merge_max_sec", 12.0) or 12.0))
        ),
        "assist_vad_max_speech_sec": max(
            6.0, min(60.0, float(getattr(cfg, "assist_vad_max_speech_sec", 32.0) or 32.0))
        ),
        "assist_vad_min_speech_sec": max(
            0.1, min(2.0, float(getattr(cfg, "assist_vad_min_speech_sec", 0.3) or 0.3))
        ),
        "assist_asr_confirm_window_sec": max(
            0.0, min(5.0, float(getattr(cfg, "assist_asr_confirm_window_sec", 0.45) or 0.0))
        ),
        "assist_asr_group_max_wait_sec": max(
            0.2, min(8.0, float(getattr(cfg, "assist_asr_group_max_wait_sec", 1.2) or 1.2))
        ),
        "assist_asr_interrupt_running": bool(getattr(cfg, "assist_asr_interrupt_running", True)),
        "answer_style_v2": bool(getattr(cfg, "answer_style_v2", False)),
        "interviewer_streaming_asr": bool(getattr(cfg, "interviewer_streaming_asr", True)),
        "assist_asr_contiguous_hold_sec": max(
            0.0,
            min(
                15.0,
                float(
                    getattr(cfg, "assist_asr_contiguous_hold_sec", 4.5)
                    if getattr(cfg, "assist_asr_contiguous_hold_sec", None) is not None
                    else 4.5
                ),
            ),
        ),
        # 话语级组装：统一走 normalize_utterance_cfg（与写入侧同一套钳制）
        "assist_utterance_assembler_enabled": utterance["assist_utterance_assembler_enabled"],
        "assist_utterance_join_gap_sec": utterance["assist_utterance_join_gap_sec"],
        "assist_utterance_split_gap_sec": utterance["assist_utterance_split_gap_sec"],
        "assist_utterance_close_silence_sec": utterance["assist_utterance_close_silence_sec"],
        "assist_utterance_force_silence_sec": utterance["assist_utterance_force_silence_sec"],
        "assist_utterance_max_voice_sec": utterance["assist_utterance_max_voice_sec"],
        "assist_utterance_max_parts": utterance["assist_utterance_max_parts"],
        "assist_utterance_dispatch_grace_sec": utterance["assist_utterance_dispatch_grace_sec"],
        "assist_high_churn_short_answer": bool(getattr(cfg, "assist_high_churn_short_answer", False)),
        "assist_realtime_max_tokens": max(
            256, min(4096, int(getattr(cfg, "assist_realtime_max_tokens", 2200) or 2200))
        ),
        "assist_realtime_high_churn_max_tokens": max(
            128,
            min(
                max(256, min(4096, int(getattr(cfg, "assist_realtime_max_tokens", 2200) or 2200))),
                int(getattr(cfg, "assist_realtime_high_churn_max_tokens", 420) or 420),
            ),
        ),
        "assist_stop_answer_wait_sec": max(
            0.0, min(20.0, float(getattr(cfg, "assist_stop_answer_wait_sec", 3.0)))
        ),
        "assist_interviewer_asr_drain_timeout_sec": max(
            0.5,
            min(30.0, float(getattr(cfg, "assist_interviewer_asr_drain_timeout_sec", 6.0) or 6.0)),
        ),
        "screen_capture_region": getattr(cfg, "screen_capture_region", "left_half") or "left_half",
        "screen_capture_max_long_edge": max(
            0,
            min(4000, int(getattr(cfg, "screen_capture_max_long_edge", 1600) or 0)),
        ),
        "multi_screen_capture_idle_sec": max(
            1.0, min(60.0, float(getattr(cfg, "multi_screen_capture_idle_sec", 10.0) or 10.0))
        ),
        "written_exam_mode": bool(getattr(cfg, "written_exam_mode", False)),
        "written_exam_think": bool(getattr(cfg, "written_exam_think", False)),
        # 鼠标中键触发：enabled/action 是配置，running/available/reason 是当前钩子状态，
        # 设置页要能区分「开了但钩子没起来」（例如 pynput 缺失/无权限）。
        "mouse_trigger_enabled": bool(getattr(cfg, "mouse_trigger_enabled", False)),
        "mouse_trigger_action": str(getattr(cfg, "mouse_trigger_action", "") or ""),
        "mouse_trigger_button": str(getattr(cfg, "mouse_trigger_button", "middle") or "middle"),
        "mouse_trigger_status": _mouse_trigger_status(),
        "kb_enabled": bool(getattr(cfg, "kb_enabled", False)),
        "kb_top_k": int(getattr(cfg, "kb_top_k", 4) or 4),
        "kb_deadline_ms": int(getattr(cfg, "kb_deadline_ms", 150) or 150),
        "kb_asr_deadline_ms": int(getattr(cfg, "kb_asr_deadline_ms", 80) or 80),
        "has_resume": bool(cfg.resume_text),
        "resume_active_history_id": resume_active_history_id,
        "resume_active_filename": (
            get_filename_for_id(resume_active_history_id)
            if resume_active_history_id is not None
            else None
        ),
        "api_key_set": bool(active_model.api_key and active_model.api_key not in ("", "sk-your-api-key-here")),
        "review_enabled": bool(getattr(cfg, "review_enabled", False)),
        "review_model_index": int(getattr(cfg, "review_model_index", 0)),
    }
