"""LLM 协议层单测：URL 规范化 / 消息转换 / payload 构建 / SSE 解析。"""

import json
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.llm import protocols
from services.llm.streaming import LLMError


class _Model:
    def __init__(self, api_type="openai", base="https://api.example.com"):
        self.name = "t"
        self.api_base_url = base
        self.api_key = "sk-test"
        self.model = "m-1"
        self.api_type = api_type


# ---------------------------------------------------------------------------
# URL normalization & candidates
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "url,api_type,expected",
    [
        ("https://api.openai.com/v1", "openai", "https://api.openai.com/v1"),
        ("https://api.openai.com/v1/", "openai", "https://api.openai.com/v1"),
        ("https://api.deepseek.com", "openai", "https://api.deepseek.com/v1"),
        ("https://ark.cn-beijing.volces.com/api/v3", "openai", "https://ark.cn-beijing.volces.com/api/v3"),
        ("https://api.anthropic.com", "anthropic", "https://api.anthropic.com"),
        ("https://api.anthropic.com/v1", "anthropic", "https://api.anthropic.com"),
        ("https://api.anthropic.com/v1/", "anthropic", "https://api.anthropic.com"),
        ("https://gateway/api/anthropic", "anthropic", "https://gateway/api/anthropic"),
        ("https://api.openai.com", "responses", "https://api.openai.com/v1"),
    ],
)
def test_normalize_api_base_url(url, api_type, expected):
    assert protocols.normalize_api_base_url(url, api_type) == expected


@pytest.mark.parametrize(
    "url,api_type,expected",
    [
        (
            "https://api.openai.com/v1",
            "openai",
            ["https://api.openai.com/v1/chat/completions"],
        ),
        (
            "https://api.deepseek.com",
            "openai",
            [
                "https://api.deepseek.com/v1/chat/completions",
                "https://api.deepseek.com/chat/completions",
            ],
        ),
        (
            "https://api.anthropic.com",
            "anthropic",
            ["https://api.anthropic.com/v1/messages", "https://api.anthropic.com/messages"],
        ),
        (
            "https://api.anthropic.com/v1",
            "anthropic",
            ["https://api.anthropic.com/v1/messages"],
        ),
        (
            "https://api.openai.com/v1",
            "responses",
            ["https://api.openai.com/v1/responses"],
        ),
        (
            "https://api.openai.com",
            "responses",
            ["https://api.openai.com/v1/responses", "https://api.openai.com/responses"],
        ),
    ],
)
def test_chat_url_candidates(url, api_type, expected):
    assert protocols.chat_url_candidates(url, api_type) == expected


def test_build_llm_headers_anthropic():
    # 默认只发 x-api-key（双头同发会被严格网关 401）；Bearer 由 401 重试路径按需使用
    headers = protocols.build_llm_headers("anthropic", "sk-ant")
    assert headers["x-api-key"] == "sk-ant"
    assert headers["anthropic-version"] == protocols.ANTHROPIC_VERSION
    assert "Authorization" not in headers

    bearer = protocols.build_llm_headers("anthropic", "sk-ant", bearer=True)
    assert bearer["Authorization"] == "Bearer sk-ant"
    assert bearer["anthropic-version"] == protocols.ANTHROPIC_VERSION
    assert "x-api-key" not in bearer


# ---------------------------------------------------------------------------
# Message conversion
# ---------------------------------------------------------------------------

def test_convert_messages_anthropic_extracts_system_and_images():
    messages = [
        {"role": "system", "content": "你是面试助手"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "看图"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}},
            ],
        },
    ]
    system_text, converted = protocols.convert_messages(messages, "anthropic")
    assert system_text == "你是面试助手"
    assert len(converted) == 1
    content = converted[0]["content"]
    assert content[0] == {"type": "text", "text": "看图"}
    assert content[1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"},
    }


def test_convert_messages_responses_maps_image_parts():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://x/1.png"}}]},
    ]
    system_text, converted = protocols.convert_messages(messages, "responses")
    assert system_text == "sys"
    assert converted[0]["content"] == [{"type": "input_image", "image_url": "https://x/1.png"}]


# ---------------------------------------------------------------------------
# Payload builders
# ---------------------------------------------------------------------------

def test_build_chat_payload_anthropic_thinking_forces_temperature_1():
    payload = protocols.build_chat_payload(
        "anthropic",
        "m",
        [{"role": "user", "content": "hi"}],
        temperature=0.5,
        max_tokens=500,
        stream=True,
        think_params={"thinking": {"type": "enabled", "budget_tokens": 1024}},
    )
    assert payload["max_tokens"] == 500
    assert payload["stream"] is True
    assert payload["thinking"]["budget_tokens"] == 1024
    assert payload["temperature"] == 1
    assert "messages" in payload


def test_build_chat_payload_responses_uses_max_output_tokens():
    payload = protocols.build_chat_payload(
        "responses",
        "m",
        [{"role": "system", "content": "s"}, {"role": "user", "content": "hi"}],
        temperature=0.2,
        max_tokens=300,
        stream=False,
        think_params={"reasoning": {"effort": "low"}},
    )
    assert payload["max_output_tokens"] == 300
    assert payload["instructions"] == "s"
    assert payload["reasoning"] == {"effort": "low"}
    assert payload["input"] == [{"role": "user", "content": "hi"}]


# ---------------------------------------------------------------------------
# Reply extraction
# ---------------------------------------------------------------------------

def test_extract_reply_text_anthropic():
    body = {
        "content": [
            {"type": "thinking", "thinking": "让我想想"},
            {"type": "text", "text": "答案是 42"},
        ],
        "usage": {"input_tokens": 10, "output_tokens": 5},
    }
    text, reasoning = protocols.extract_reply_text(body, "anthropic")
    assert text == "答案是 42"
    assert reasoning == "让我想想"


def test_extract_reply_text_responses():
    body = {
        "output": [
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "推理中"}]},
            {"type": "message", "content": [{"type": "output_text", "text": "OK"}]},
        ],
        "usage": {"input_tokens": 7, "output_tokens": 2},
    }
    text, reasoning = protocols.extract_reply_text(body, "responses")
    assert text == "OK"
    assert reasoning == "推理中"


# ---------------------------------------------------------------------------
# SSE parsers
# ---------------------------------------------------------------------------

def test_anthropic_chunk_parsing():
    chunk = protocols._anthropic_chunk({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "你好"}})
    assert chunk.choices[0].delta.content == "你好"
    chunk = protocols._anthropic_chunk({"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "思考"}})
    assert chunk.choices[0].delta.reasoning_content == "思考"
    chunk = protocols._anthropic_chunk({"type": "message_delta", "usage": {"output_tokens": 9}})
    assert chunk.usage.completion_tokens == 9
    empty = protocols._anthropic_chunk({"type": "content_block_start"})
    assert not empty.choices and empty.usage is None


def test_responses_chunk_parsing():
    chunk = protocols._responses_chunk({"type": "response.output_text.delta", "delta": "OK"})
    assert chunk.choices[0].delta.content == "OK"
    chunk = protocols._responses_chunk({
        "type": "response.completed",
        "response": {"usage": {"input_tokens": 3, "output_tokens": 4}},
    })
    assert chunk.usage.prompt_tokens == 3 and chunk.usage.completion_tokens == 4
    with pytest.raises(LLMError):
        protocols._responses_chunk({
            "type": "response.failed",
            "response": {"error": {"message": "boom"}},
        })


# ---------------------------------------------------------------------------
# Raw HTTP paths
# ---------------------------------------------------------------------------

def _fake_response(status_code=200, lines=None, json_body=None):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body if json_body is not None else {}
    resp.text = ""
    resp.iter_lines.return_value = [
        (line.encode("utf-8") if isinstance(line, str) else line) for line in (lines or [])
    ]
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def test_post_chat_stream_tries_url_candidates_on_404():
    responses = [
        _fake_response(status_code=404),
        _fake_response(lines=[
            "data: " + json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "嗨"}}),
            "data: " + json.dumps({"type": "message_stop"}),
        ]),
    ]
    with patch.object(protocols, "_http") as mock_http:
        mock_http.post.side_effect = responses
        chunks = list(
            protocols.post_chat_stream(
                "https://gw.example.com", "anthropic", "sk-x",
                {"model": "m", "messages": [], "stream": True},
            )
        )
    assert mock_http.post.call_count == 2
    assert mock_http.post.call_args_list[0].args[0] == "https://gw.example.com/v1/messages"
    assert mock_http.post.call_args_list[1].args[0] == "https://gw.example.com/messages"
    assert any(c.choices and c.choices[0].delta.content == "嗨" for c in chunks)


def test_post_chat_stream_openai_done_marker():
    resp = _fake_response(lines=[
        "data: " + json.dumps({"choices": [{"delta": {"content": "A"}}]}),
        "data: [DONE]",
    ])
    with patch.object(protocols, "_http") as mock_http:
        mock_http.post.return_value = resp
        chunks = list(
            protocols.post_chat_stream(
                "https://api.example.com/v1", "openai", "sk-x",
                {"model": "m", "messages": [], "stream": True},
            )
        )
    assert chunks and chunks[0].choices[0].delta.content == "A"


def test_post_chat_blocking_maps_auth_error():
    resp = _fake_response(status_code=401)
    with patch.object(protocols, "_http") as mock_http:
        mock_http.post.return_value = resp
        with pytest.raises(Exception) as exc_info:
            protocols.post_chat_blocking(
                "https://api.example.com/v1", "openai", "sk-x", {"model": "m"}
            )
    assert "401" in str(exc_info.value)


def test_get_api_type_invalid_falls_back_to_openai():
    assert protocols.get_api_type(_Model(api_type="bogus")) == "openai"
    assert protocols.get_api_type(_Model(api_type="")) == "openai"
    assert protocols.get_api_type(_Model(api_type="anthropic")) == "anthropic"


def test_post_chat_stream_retries_bearer_variant_on_401():
    seen_headers = []
    responses = [
        _fake_response(status_code=401),
        _fake_response(lines=[
            "data: " + json.dumps({"type": "content_block_delta", "delta": {"type": "text_delta", "text": "ok"}}),
            "data: " + json.dumps({"type": "message_stop"}),
        ]),
    ]

    def fake_post(url, headers=None, **_kwargs):
        seen_headers.append(headers)
        resp = responses[len(seen_headers) - 1]
        resp.__enter__ = lambda self=resp: self
        return resp

    with patch.object(protocols, "_http") as mock_http:
        mock_http.post.side_effect = fake_post
        chunks = list(
            protocols.post_chat_stream(
                "https://gw.example.com", "anthropic", "sk-ant",
                {"model": "m", "messages": [], "stream": True},
            )
        )
    assert len(seen_headers) == 2
    assert "x-api-key" in seen_headers[0] and "Authorization" not in seen_headers[0]
    assert "Authorization" in seen_headers[1] and "x-api-key" not in seen_headers[1]
    assert any(c.choices and c.choices[0].delta.content == "ok" for c in chunks)


# ---------------------------------------------------------------------------
# 连接预热：首题 7 秒冷启动
# ---------------------------------------------------------------------------

def _fake_model(**overrides):
    from types import SimpleNamespace

    base = dict(
        name="ds",
        model="deepseek-chat",
        api_base_url="https://api.deepseek.com/v1",
        api_key="sk-test",
        api_type="openai",
        supports_vision=False,
        supports_think=False,
        enabled=True,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_warmup_triggers_real_generation(monkeypatch):
    """预热必须触发一次**真实生成**，不能只发 max_tokens=1。

    11-20 实测：max_tokens=1 的预热不会让服务端离开冷态，紧接着的第一个
    真实请求仍要 4.2s 首 token；改成 32 token 的真实生成后，预热自身吃掉
    5.7s 冷启动，下一个请求首 token 降到 0.5~0.9s。
    """
    from services.llm import streaming

    captured: dict = {}

    def _fake_post(base_url, api_type, api_key, payload, *, timeout=(10, 90)):
        captured.update(
            {"base_url": base_url, "api_type": api_type, "payload": payload, "timeout": timeout}
        )
        yield object()  # 只吐一个 chunk 就够判断「连通且首包已到」

    monkeypatch.setattr(streaming, "post_chat_stream", _fake_post)
    monkeypatch.setattr(
        streaming,
        "get_config",
        lambda: type("C", (), {"get_active_model": staticmethod(lambda: _fake_model())})(),
    )

    elapsed = streaming.warmup_llm_connection()

    assert elapsed >= 0
    assert captured["payload"]["max_tokens"] == 32
    assert captured["payload"]["stream"] is True
    assert captured["payload"]["messages"] == [
        {"role": "user", "content": "[当前题面]\n预热"}
    ]


def test_warmup_with_system_prompt_sends_it_verbatim(monkeypatch):
    """开录那一发必须带真实系统提示：只加 max_tokens 不传提示，服务端仍冷。

    11-20 实测：无提示 + 32 token → 下一题首 token 4.0s；带真实提示 + 16 token
    → 下一题 0.78s。冷启动成本跟着「真实上下文的生成」走。
    """
    from services.llm import streaming

    captured: dict = {}

    def _fake_post(_base_url, _api_type, _api_key, payload, *, timeout=(10, 90)):
        captured.update(payload)
        yield object()

    monkeypatch.setattr(streaming, "post_chat_stream", _fake_post)
    monkeypatch.setattr(
        streaming,
        "get_config",
        lambda: type("C", (), {"get_active_model": staticmethod(lambda: _fake_model())})(),
    )

    assert streaming.warmup_llm_connection(system_prompt="SYS-PROMPT") >= 0
    assert captured["messages"][0] == {"role": "system", "content": "SYS-PROMPT"}
    assert captured["messages"][-1]["role"] == "user"


def test_warmup_drains_stream_so_connection_returns_to_pool(monkeypatch):
    """预热必须把流读到自然结束：拿到首包就 break 会让 requests 半读关连接。

    post_chat_stream 里是 `with _http.post(..., stream=True)`，生成器提前关闭时
    响应体没读完，urllib3 无法把 socket 还给连接池 —— 预热就只剩「服务端热了」，
    下一个真实请求照样重新 TCP+TLS 握手。
    """
    from services.llm import streaming

    consumed: list[int] = []

    def _fake_post(*_a, **_k):
        for i in range(4):
            consumed.append(i)
            yield object()

    monkeypatch.setattr(streaming, "post_chat_stream", _fake_post)
    monkeypatch.setattr(
        streaming,
        "get_config",
        lambda: type("C", (), {"get_active_model": staticmethod(lambda: _fake_model())})(),
    )

    assert streaming.warmup_llm_connection() >= 0
    assert consumed == [0, 1, 2, 3], "读完整条流，连接才会回到池里"


def test_warmup_skips_when_api_key_missing(monkeypatch):
    """没配 key 时不该发请求（开录那刻不能因为占位 key 打一堆失败日志）。"""
    from services.llm import streaming

    called: list = []
    monkeypatch.setattr(
        streaming, "post_chat_stream", lambda *a, **k: called.append(1) or iter(())
    )
    monkeypatch.setattr(
        streaming,
        "get_config",
        lambda: type(
            "C", (), {"get_active_model": staticmethod(lambda: _fake_model(api_key="sk-your-api-key-here"))}
        )(),
    )

    assert streaming.warmup_llm_connection() == -1.0
    assert called == []


def test_warmup_failure_is_silent(monkeypatch):
    """上游报错只是不走运，绝不能让开录流程炸掉。"""
    from services.llm import streaming

    def _boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(streaming, "post_chat_stream", _boom)
    monkeypatch.setattr(
        streaming,
        "get_config",
        lambda: type("C", (), {"get_active_model": staticmethod(lambda: _fake_model())})(),
    )

    assert streaming.warmup_llm_connection() == -1.0
