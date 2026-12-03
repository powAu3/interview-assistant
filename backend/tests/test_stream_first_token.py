"""流式清洗器的首字时延约束。

背景：`AnswerStreamSanitizer` 为了做尾部兜底剥离（hedge tail / 隐藏标签）保留
128 字尾巴，但首块也留 128 字 → 模型要先吐 128 字，UI 才有第一个字。
中文生成约 50-90 字/秒，等于白白多等 1.3-2.5 秒的"假首 token"。
这里是那条 128 字边界的行为契约：首块提前吐，后续仍按 128 走。
"""

from services.llm.prompts import (
    PROMPT_MODE_ASR_REALTIME,
    PROMPT_MODE_MANUAL_TEXT,
    AnswerStreamSanitizer,
    create_answer_stream_sanitizer,
)


def _feed(sanitizer: AnswerStreamSanitizer, text: str, chunk_size: int = 4) -> str:
    out: list[str] = []
    for i in range(0, len(text), chunk_size):
        out.append(sanitizer.push(text[i:i + chunk_size]))
    out.append(sanitizer.finish())
    return "".join(out)


def test_first_chunk_emitted_before_tail_keep_threshold():
    """首块不该等到 128 字：七十来字时就该有可见文字。"""
    s = create_answer_stream_sanitizer(PROMPT_MODE_ASR_REALTIME)
    text = (
        "因为它把树高压到三四层，磁盘 IO 次数最省。InnoDB 一页 16KB，"
        "非叶子节点只存键和指针，一页能放上千个键，千万行数据三次 IO 就能定位。"
        "换红黑树树高二十多层，每层一次磁盘 IO，根本扛不住。"
    )
    consumed = 0
    emitted = ""
    while consumed < len(text) and not emitted.strip():
        emitted += s.push(text[consumed:consumed + 2])
        consumed += 2
    # 首字必须在 128 字安全边界之前出现（旧行为要等满 128 字才吐）
    assert emitted.strip()
    assert consumed < AnswerStreamSanitizer._TAIL_KEEP
    assert s._started is True


def test_later_chunks_still_keep_tail_window():
    """首块之后仍保留 128 字尾巴，尾部兜底剥离才有上下文可用。"""
    s = create_answer_stream_sanitizer(PROMPT_MODE_ASR_REALTIME)
    s.push("结论先给出来，后面再补机制。" * 6)  # 84 字，越过首块门槛
    assert s._started is True
    assert len(s._buffer) >= AnswerStreamSanitizer._FIRST_EMIT_KEEP
    s.push("x" * 40)  # 不到 128 字尾巴，不应提前吐
    assert len(s._buffer) >= 40


def test_streamed_output_matches_postprocessed_text():
    """提前吐字不能改变最终文本：拼起来的流式输出要和整段后处理一致。"""
    from services.llm.prompts import postprocess_answer_for_mode

    text = (
        "这是个很好的问题，我先说结论：用 B+ 树不用 B 树。\n"
        "因为 InnoDB 一页 16KB，B+ 树非叶子节点只存键和指针，扇出大、树高只有三四层，"
        "一次查询三次磁盘 IO 就能定位。B 树非叶子节点也存数据，扇出小、树更高，"
        "范围查询还要在层间来回跳。\n"
        "坑在 buffer pool 配小了，非叶子节点进不了内存，树矮也白搭。"
    )
    streamed = _feed(create_answer_stream_sanitizer(PROMPT_MODE_ASR_REALTIME), text, chunk_size=3)
    # 流式中剥掉的是 meta 引子，正文化整段一致
    assert "用的是 B+ 树" not in streamed
    assert "这是个很好的问题" not in streamed
    assert streamed.strip().startswith("用 B+ 树不用 B 树")
    assert "B+ 树非叶子节点只存键和指针" in streamed
    assert streamed.replace("\n", "") == postprocess_answer_for_mode(text, PROMPT_MODE_ASR_REALTIME).replace("\n", "")


def test_first_emit_does_not_swallow_leading_whitespace_or_headings():
    s = create_answer_stream_sanitizer(PROMPT_MODE_MANUAL_TEXT)
    out = _feed(s, "\n\n### 直接回答\n\n先说结论：这台机器是内存瓶颈。", chunk_size=2)
    assert not out.startswith("\n")
    assert "先说结论" in out
