"""岗位 JD 历史留档：去重、上限、标题提炼、会话清空后仍可填回。"""

from __future__ import annotations

import pytest


@pytest.fixture()
def jd_store(tmp_path, monkeypatch):
    """每个用例一个独立库文件，避免污染真实 data 目录。

    不 reload 模块：模块级 init_db() 已按默认路径建过表，reload 只会再走一遍真实路径；
    函数体运行时读的是模块全局 DB_PATH，monkeypatch 后手动 init_db() 即可。
    """
    from services.storage import jd_history

    monkeypatch.setattr(jd_history, "DB_PATH", str(tmp_path / "jd.db"))
    jd_history.init_db()
    return jd_history


def test_remember_dedupes_identical_text(jd_store):
    """同一份 JD 面两场：只留一条，use_count 累加——不要堆重复。"""
    text = "负责 Agent 平台建设，要求熟悉 RAG 检索增强与工具调用链路。"
    first = jd_store.remember_jd(text)
    second = jd_store.remember_jd(text)

    assert first and second
    assert first["id"] == second["id"]
    assert second["use_count"] == 2
    items = jd_store.list_jd()
    assert len(items) == 1


def test_remember_skips_too_short_text(jd_store):
    """边打字边保存会产生大量中间态，太短的不留档。"""
    assert jd_store.remember_jd("测试") is None
    assert jd_store.remember_jd("   ") is None
    assert jd_store.list_jd() == []


def test_title_skips_pure_section_labels(jd_store):
    """JD 常以「工作职责:/任职要求:」开头，标题要取第一行有实义的内容。"""
    text = "工作职责:\n负责测试策略制定与用例设计，覆盖功能、兼容性、性能与稳定性测试。"
    row = jd_store.remember_jd(text)
    assert row is not None
    assert row["title"].startswith("负责测试策略制定")


def test_list_is_ordered_by_recent_use(jd_store):
    a = "第一份岗位：后端开发，负责接口设计与数据库优化。"
    b = "第二份岗位：AI 应用开发，负责 RAG 检索链路与 Agent 编排。"
    jd_store.remember_jd(a)
    jd_store.remember_jd(b)
    # 再用一次 a，a 应该排到最前
    jd_store.remember_jd(a)

    items = jd_store.list_jd()
    assert [it["title"] for it in items][0].startswith("第一份岗位")
    assert len(items) == 2


def test_entries_capped_and_oldest_dropped(jd_store):
    for i in range(jd_store.MAX_ENTRIES + 5):
        jd_store.remember_jd(f"岗位 {i}：负责一件足够长的工作内容，用于触发留档条件。")
    items = jd_store.list_jd(limit=jd_store.MAX_ENTRIES)
    assert len(items) == jd_store.MAX_ENTRIES
    # 最新的那条必须在
    assert items[0]["title"].startswith(f"岗位 {jd_store.MAX_ENTRIES + 4}")


def test_delete_removes_entry(jd_store):
    row = jd_store.remember_jd("某岗位：负责数据平台建设与稳定性保障工作。")
    assert jd_store.delete_jd(row["id"]) is True
    assert jd_store.list_jd() == []
    assert jd_store.delete_jd(row["id"]) is False


def test_session_clear_keeps_history(monkeypatch, jd_store):
    """面试结束 JD 正文要清空（不带到下一场），但历史里必须还能查到。"""
    from api.assist import pipeline

    text = "本场岗位：负责服务器兼容性测试与性能测试执行。"
    jd_store.remember_jd(text)

    class _S:
        job_description = text
        qa_pairs: list = []
        transcription_history: list = []
        candidate_transcription_history: list = []
        is_recording = True
        is_paused = False

        def set_job_description(self, v):
            self.job_description = (v or "").strip()
            return self.job_description

    s = _S()
    monkeypatch.setattr(pipeline, "get_session", lambda: s)
    monkeypatch.setattr(pipeline, "broadcast", lambda _payload: None)
    monkeypatch.setattr(pipeline, "_stop_capture_compat", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "_stream_pool_clear", lambda: None, raising=False)

    pipeline.stop_interview_loop()

    assert s.job_description == ""
    assert any(it["content"] == text for it in jd_store.list_jd())
