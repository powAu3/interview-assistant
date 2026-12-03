from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import sys

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from api.assist.utterance import UtteranceAssembler  # noqa: E402
from services.stt.text_utils import question_closure  # noqa: E402


class _Logger:
    def info(self, *args, **kwargs):
        pass

    def debug(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass


def _cfg(**overrides):
    base = dict(
        assist_utterance_join_gap_sec=2.0,
        assist_utterance_close_silence_sec=1.2,
        assist_utterance_force_silence_sec=3.0,
        assist_utterance_max_voice_sec=30.0,
        assist_utterance_max_parts=6,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _assembler() -> UtteranceAssembler:
    return UtteranceAssembler(logger=_Logger(), clock=lambda: 0.0)


def test_question_closure_classifies_three_states():
    assert question_closure("那你觉得这种方案你们能够解决吗？")[0] == "closed"
    assert question_closure("你是哪里人呢")[0] == "closed"
    assert question_closure("你给我讲讲 Redis 的持久化。")[0] == "closed"
    assert question_closure("我负责后端开发。")[0] == "statement"
    assert question_closure("那比如说测试场景中有些")[0] == "incomplete"
    assert question_closure("文档非常长，那这个多跳的是指，呃")[0] == "incomplete"


def test_three_segments_of_one_sentence_emit_single_question():
    """2026-11-09 15:55 真实回放：一句话被 VAD 切成 3 段，只应成 1 题。"""
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="那比如说测试场景中有些",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=3.4,
        now_mono=4.4,
    ) == []

    assert asm.push(
        cfg,
        text="文档非常长，或者说涉及到多跳的问题，那这个多跳的是指，呃",
        source="conversation_mic",
        seg_start_mono=3.76,
        seg_end_mono=11.4,
        now_mono=12.5,
    ) == []

    # rollover 让第三段起点略早于第二段终点：负 gap 也必须容忍
    assert asm.push(
        cfg,
        text="呃，我一个问题可能要在文档中多个地方才能找到。那你觉得这种方案你们能够解决吗？",
        source="conversation_mic",
        seg_start_mono=11.0,
        seg_end_mono=19.6,
        now_mono=20.7,
    ) == []

    events = asm.tick(cfg, now_mono=20.9)

    assert len(events) == 1
    event = events[0]
    assert event.kind == "question"
    assert event.reason == "closed"
    assert event.incomplete is False
    assert event.parts == [
        "那比如说测试场景中有些",
        "文档非常长，或者说涉及到多跳的问题，那这个多跳的是指，呃",
        "呃，我一个问题可能要在文档中多个地方才能找到。那你觉得这种方案你们能够解决吗？",
    ]
    assert "那你觉得这种方案你们能够解决吗" in event.text
    assert asm.pending is False


def test_single_complete_question_closes_after_close_silence():
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="你是哪里人呢",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.05,
    ) == []

    events = asm.tick(cfg, now_mono=3.25)

    assert len(events) == 1
    assert events[0].kind == "question"
    assert events[0].reason == "closed"
    assert events[0].voice_sec == 2.0


def test_two_sentences_with_long_pause_emit_two_questions():
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="你是哪里人呢",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.05,
    )
    first = asm.tick(cfg, now_mono=3.3)

    asm.push(
        cfg,
        text="你是工作过一年吗",
        source="conversation_mic",
        seg_start_mono=8.0,
        seg_end_mono=9.5,
        now_mono=10.6,
    )
    second = asm.tick(cfg, now_mono=10.8)

    assert len(first) == 1 and first[0].kind == "question"
    assert len(second) == 1 and second[0].kind == "question"
    assert first[0].text != second[0].text


def test_statement_utterance_is_submitted_as_statement():
    """陈述式提问也要成题：`我看你这个 QPS 也不高` 是真问题，不是噪音。

    2026-11-10 用户实测：面试官大量提问不带疑问词，被判成 statement 后整题静默消失，
    提词框毫无反应。现在「人确实停下来」的陈述按 statement 提交，
    由 answer_worker 换陈述专用提示词作答。
    """
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="我看你这个接口 QPS 也不高。",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    )

    assert asm.tick(cfg, now_mono=3.4) == []
    events = asm.tick(cfg, now_mono=5.3)

    assert len(events) == 1
    assert events[0].kind == "statement"
    assert events[0].reason == "statement"


def test_short_filler_statement_is_still_ignored():
    """语气词不成题：`对。` `嗯。` 只是应答，给答案等于自说自话。"""
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="对。",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=1.0,
        now_mono=1.5,
    )
    events = asm.tick(cfg, now_mono=5.0)

    assert len(events) == 1
    assert events[0].kind == "ignored"


def test_boilerplate_statement_is_still_ignored():
    """寒暄/流程播报仍是噪音，不能因为放宽陈述就拿它出题。"""
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="我是本次的面试官，这是一个相互了解的机会。",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=3.0,
        now_mono=3.5,
    )
    events = asm.tick(cfg, now_mono=7.0)

    assert len(events) == 1
    assert events[0].kind == "ignored"


def test_incomplete_fragment_before_new_speech_is_dropped():
    """语音已断开说明上一句结束：残句丢弃，不抢答半句。"""
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="那比如说测试场景中有些",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=3.4,
        now_mono=4.4,
    )
    events = asm.push(
        cfg,
        text="文档非常长",
        source="conversation_mic",
        seg_start_mono=6.0,
        seg_end_mono=7.0,
        now_mono=8.0,
    )

    assert len(events) == 1
    assert events[0].kind == "ignored"
    assert events[0].reason == "gap"
    assert asm.pending is True


def test_force_silence_submits_incomplete_utterance():
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="那你觉得这个方案",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    )

    assert asm.tick(cfg, now_mono=4.5) == []
    events = asm.tick(cfg, now_mono=5.2)

    assert len(events) == 1
    assert events[0].kind == "question"
    assert events[0].reason == "force_silence"
    assert events[0].incomplete is True


def test_max_voice_forces_emit_instead_of_waiting_forever():
    asm = _assembler()
    cfg = _cfg(assist_utterance_max_voice_sec=12.0)

    asm.push(
        cfg,
        text="我先讲一下这个项目的背景",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=8.0,
        now_mono=9.0,
    )
    events = asm.push(
        cfg,
        text="然后再说一下我负责的部分",
        source="conversation_mic",
        seg_start_mono=8.2,
        seg_end_mono=13.0,
        now_mono=14.0,
    )

    assert len(events) == 1
    assert events[0].reason == "max_voice"
    # 「我先讲一下…然后再说一下…」是独白中段，没有疑问信号：
    # 强切只负责别丢真问题，不能把陈述升级成问题（实测 44s 独白被切成 2 题）。
    assert events[0].kind == "ignored"


def test_max_voice_promotes_tail_with_question_cue():
    asm = _assembler()
    cfg = _cfg(assist_utterance_max_voice_sec=12.0)

    asm.push(
        cfg,
        text="我先讲一下这个项目的背景",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=8.0,
        now_mono=9.0,
    )
    events = asm.push(
        cfg,
        text="那你觉得这套方案能不能扛住",
        source="conversation_mic",
        seg_start_mono=8.2,
        seg_end_mono=13.0,
        now_mono=14.0,
    )

    assert len(events) == 1
    assert events[0].reason == "max_voice"
    assert events[0].kind == "question"
    assert events[0].incomplete is True


def test_flush_emits_open_utterance():
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="那你觉得这个方案",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    )
    events = asm.flush(cfg, now_mono=3.1)

    assert len(events) == 1
    assert events[0].reason == "flush"
    assert asm.pending is False


def test_voice_active_blocks_silence_close():
    """正在说话时句末静音必须归零：否则 8 秒连续语音会被判成「已安静 3 秒」腰斩。"""
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="那你觉得这个方案能解决吗？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    )
    # 文本已闭合、距语音结束已 4.5s，但采集侧确认仍在说话 → 不能结算
    assert asm.tick(cfg, now_mono=6.5, voice_active=True) == []
    assert asm.pending is True

    # 说话结束：下一个 tick 才发现静音已够，立刻结算
    events = asm.tick(cfg, now_mono=6.6, voice_active=False)

    assert len(events) == 1
    assert events[0].reason == "closed"


def test_watermark_prevents_premature_close_when_stt_lags():
    """STT 慢于实时：水位已推进到还在说的音频，静音不能按「已转写末段」算。"""
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="那你觉得这个方案",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    )
    # 采集侧已经收到 9.0s 处的语音（还没转写）：按 old 口径 quiet=8s 会强切
    assert asm.tick(cfg, now_mono=10.0, water_mono=9.0) == []
    assert asm.pending is True


def test_note_voice_keeps_utterance_open_with_watermark():
    """空转写段也要推进时间轴，并按采集水位算静音（不能按已转写末段算）。"""
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="那你觉得这个方案",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    )
    # 该段 STT 返回空：只有语音没有文本；采集水位已到 9.0s，说话人还在说
    assert asm.note_voice(
        cfg,
        seg_start_mono=2.2,
        seg_end_mono=6.0,
        now_mono=10.0,
        water_mono=9.0,
    ) == []
    assert asm.pending is True
    assert asm._open.last_voice_mono == 6.0


def test_adjacent_questions_within_join_gap_merge_into_one():
    """间隔 0.5s（< join_gap 2s）的两个闭合问句是同一句话换口气，要拼成一题。

    实测 11-11 / 11-12 两份面试日志：16 次「一题拆两题」的语音间隔全部落在
    0.13-1.16s，没有一次是真的换句。拆开后「…负责性能优化，是吧？」这类确认铺垫
    会单独成题，多出一个 400 字的答案；合并只会晚一个 close_silence（1.2s）结算。
    """
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="你是哪里人呢？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    ) == []
    events = asm.push(
        cfg,
        text="你是工作过一年吗？",
        source="conversation_mic",
        seg_start_mono=2.5,
        seg_end_mono=4.0,
        now_mono=4.9,
    )
    assert events == []
    merged = asm.tick(cfg, now_mono=5.3)
    assert len(merged) == 1
    assert merged[0].kind == "question"
    assert "你是哪里人呢？" in merged[0].text
    assert "你是工作过一年吗？" in merged[0].text


def test_questions_separated_by_real_pause_still_split():
    """间隔超过 join_gap 才是换句：上一句照旧先结算，新问句单独成题。"""
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="你们用过向量数据库吗？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=2.5,
    ) == []
    events = asm.push(
        cfg,
        text="那检索效果平时怎么评测？",
        source="conversation_mic",
        seg_start_mono=4.6,
        seg_end_mono=6.0,
        now_mono=7.4,
    )
    assert [e.reason for e in events] == ["gap", "closed"]
    assert events[0].text == "你们用过向量数据库吗？"
    assert events[1].text == "那检索效果平时怎么评测？"


def test_device_wakeup_noise_never_becomes_question():
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="小爱同学，导航去大东海。",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    ) == []
    assert asm.pending is False


def test_max_parts_settles_whole_utterance_without_dropping_head():
    """段数到顶要整句一起结算：只结算前 N 段会让长问句前半截被丢弃。"""
    asm = _assembler()
    cfg = _cfg(assist_utterance_max_parts=3)

    events = []
    for idx in range(3):
        events += asm.push(
            cfg,
            text=["那比如说测试场景中", "有些文档非常长", "或者说涉及到多跳的问题"][idx],
            source="conversation_mic",
            seg_start_mono=idx * 3.0,
            seg_end_mono=idx * 3.0 + 2.5,
            now_mono=idx * 3.0 + 3.5,
        )

    assert len(events) == 1
    assert events[0].reason == "max_parts"
    # 三段都在同一句里，前半句不能被丢
    assert events[0].text.startswith("那比如说测试场景中")
    assert "有些文档非常长" in events[0].text
    assert len(events[0].parts) == 3
    assert asm.pending is False


def test_stt_backlog_blocks_force_silence_from_dropping_full_sentence():
    """STT 积压时不能拿静音兜底结算：文本没到 ≠ 人已经说完。

    实测（2026-11-10 a04 对抗用例）：5 段全部入队后，豆包对第一段卡了 27s，
    水位早在 10.7s 停住，quiet 虚高到 18s → force_silence 把整句当残句丢掉，
    新链路成题 0（旧链路 2 题）。
    """
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="那我问一下",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=1.0,
        now_mono=1.5,
    )
    # 音频已全部喂完（水位停住），但队列里还有 4 段没转写
    assert asm.tick(cfg, now_mono=20.0, water_mono=10.7, stt_pending=4) == []
    assert asm.pending is True
    # 文本追平后（pending 归零）才允许按静音结算
    events = asm.tick(cfg, now_mono=21.0, water_mono=10.7, stt_pending=0)
    assert len(events) == 1
    assert events[0].reason == "force_silence"


def test_stt_backlog_does_not_block_forever_when_queue_hangs():
    """队列一直不空时也要有上限，不能把 utterance 永久挂住。"""
    asm = _assembler()
    cfg = _cfg(assist_utterance_max_voice_sec=10.0)

    asm.push(
        cfg,
        text="你们的 reranker 用的什么模型",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=2.5,
    )
    # 45s（1.5×max_voice）之后不再等 STT，按兜底结算
    events = asm.tick(cfg, now_mono=50.0, water_mono=2.0, stt_pending=3)
    assert len(events) == 1
    assert asm.pending is False


def test_max_voice_statement_tail_is_not_promoted_by_embedded_quantifier():
    """长独白被强切时，前文「十几个版本」不能让结尾陈述整段成题。

    实测（a06）：26s 独白尾段被判成题，只因为含「十几个」里的「几个」子串。
    """
    asm = _assembler()
    cfg = _cfg(assist_utterance_max_voice_sec=10.0)

    events = asm.push(
        cfg,
        text=(
            "先粗排再精排，才把延迟压下来。另外文档版本这块也很麻烦，"
            "同一份需求有十几个版本在流转，检索的时候经常召回旧版本，"
            "所以我们现在特别看重工程落地和成本之间的平衡，也希望候选人真的在真实业务约束下做过取舍。"
        ),
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=26.0,
        now_mono=26.5,
    )
    assert [e.kind for e in events] == ["ignored"]
    assert asm.pending is False


def test_max_voice_question_tail_is_still_promoted():
    """收严之后，真正停在问句上的强切仍要成题，不能把真问题也丢掉。"""
    asm = _assembler()
    cfg = _cfg(assist_utterance_max_voice_sec=10.0)

    events = asm.push(
        cfg,
        text=(
            "我先说一下背景，我们团队做知识管理平台，过去两年做了三轮架构调整，"
            "从全文检索到向量召回，再到混合检索，中间踩了不少坑，"
            "那你觉得如果让你来做这套混合检索，你会先从哪块下手"
        ),
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=26.0,
        now_mono=26.5,
    )
    assert len(events) == 1
    assert events[0].kind == "question"
    assert events[0].reason == "max_voice"


def test_closed_question_keeps_followup_constraint_clause():
    """问句后紧跟补充说明（陈述）要粘回同一题，不能把约束条件丢掉。

    实测（a15）：问句 1.5s 后补「QPS 不高，几十的量级」，被 closed_split 拆出去
    当陈述丢弃 → 回答按大流量场景展开，前提全错。
    """
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="你们那套 reranker 是自己训的还是开源的？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=3.0,
        now_mono=3.5,
    ) == []
    # 1.5s 后补充限定条件：不是新问题，粘回原句
    assert asm.push(
        cfg,
        text="补充一下，我们这边 QPS 不高，",
        source="conversation_mic",
        seg_start_mono=4.5,
        seg_end_mono=6.0,
        now_mono=6.4,
    ) == []
    events = asm.push(
        cfg,
        text="几十的量级。",
        source="conversation_mic",
        seg_start_mono=6.6,
        seg_end_mono=7.5,
        now_mono=9.0,
    )
    assert len(events) == 1
    assert events[0].reason == "closed"
    assert "QPS 不高" in events[0].text
    assert "几十的量级" in events[0].text


def test_two_closed_questions_split_into_two_turns():
    """两个各自问完整的问题（1.2s 间隔）要分成两题，不能拼成一题。

    口径变更（2026-11-17 用户要求）：拼成一题会让模型只答最后一问，前面几问
    白答 ——「你们用过向量数据库吗？」+「那检索效果平时怎么评测？」合并后，
    回答只会讲评测方案，第一问直接消失。反过来「问句 + 补充说明（陈述）」
    仍然粘回同一题（见 test_closed_question_keeps_followup_constraint_clause）。
    """
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="你们用过向量数据库吗？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=2.5,
    ) == []
    events = asm.push(
        cfg,
        text="那检索效果平时怎么评测？",
        source="conversation_mic",
        seg_start_mono=3.2,
        seg_end_mono=5.0,
        now_mono=6.6,
    )
    # 第一问按 gap 结算，第二问紧接着按 closed 结算（两题各自独立）
    assert [e.text for e in events] == ["你们用过向量数据库吗？", "那检索效果平时怎么评测？"]
    assert events[0].reason == "gap"
    assert events[1].reason == "closed"


def _statement_events(text: str):
    asm = _assembler()
    cfg = _cfg()
    asm.push(
        cfg,
        text=text,
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    )
    return asm.tick(cfg, now_mono=6.0)


def test_noun_phrase_statement_now_becomes_question():
    """口径变更（2026-11-17 用户要求）：陈述句不再做防护，一律成题。

    旧规则要求「8 字 + 谓语」，本意是别把 ASR 切出来的名词短语拿去硬展开；
    但实测它挡掉的是真实追问（面试官常直接抛出名词点让你展开），代价是提词框
    毫无反应。现在的取舍是：名词片段成题最多一次尬答，漏题是当场卡壳。
    「一句话不要出好几题」改由 _EMITTABLE_STATEMENT_REASONS 保证 ——
    中途被 gap / max_parts / max_voice 切开的半句仍然不结算。
    """
    events = _statement_events("这个企业级的 AI 的测试平台。")
    assert len(events) == 1
    assert events[0].kind == "statement"


def test_greeting_only_becomes_question_under_loose_statement_rule():
    """纯问候也不再拦截：只保留 3 个有效字的下限挡「嗯 / 对 / 好的」。"""
    events = _statement_events("嘿，hello。")
    assert len(events) == 1
    assert events[0].kind == "statement"


def test_short_statement_with_predicate_still_becomes_question():
    """陈述式提问仍然要成题（用户要求：陈述句也能生成答案）。"""
    events = _statement_events("我看你这个接口 QPS 也不高。")
    assert len(events) == 1
    assert events[0].kind == "statement"


class _WarningLogger(_Logger):
    def __init__(self):
        self.warnings: list[str] = []

    def warning(self, fmt, *args, **kwargs):
        self.warnings.append(fmt % args if args else fmt)


def test_voice_active_hold_expires_after_wall_cap_without_flush():
    """voice_active 永久为 True 时，wall 超过 1.5×max_voice 必须自己结算。

    VAD 的 is_speaking 残留 True 会让 quiet 一直被压成 0，max_voice 也永远
    等不到（voice 不再增长）——不加上限就只能等 stop 的 flush，中间的提问
    全部答不了。上限触发后要打 ASR_UTTERANCE_HOLD_EXPIRED 并正常结算。
    """
    logger = _WarningLogger()
    asm = UtteranceAssembler(logger=logger, clock=lambda: 0.0)
    cfg = _cfg(assist_utterance_max_voice_sec=10.0)  # hold_cap = 15.0s

    asm.push(
        cfg,
        text="那你觉得这个方案能解决吗？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=3.0,
    )
    # 12s < 15s：还在让路，静音被压成 0，不能结算
    assert asm.tick(cfg, now_mono=12.0, voice_active=True) == []
    assert asm.pending is True

    # 16s > 15s：不再让路，按真实静音结算，不依赖 flush
    events = asm.tick(cfg, now_mono=16.0, voice_active=True)

    assert len(events) == 1
    assert events[0].kind == "question"
    # reason 只是「为什么结算」的标签：本用例要锁的是「不依赖 flush 也要结算」，
    # 不该锁死实现落到哪条兜底分支（closed / force_silence 都会派发同一句）。
    assert events[0].reason in ("closed", "force_silence")
    assert asm.pending is False
    assert any("ASR_UTTERANCE_HOLD_EXPIRED" in line for line in logger.warnings)


def test_assembler_reset_is_thread_safe_against_push():
    """reset（API 线程 /clear）与 push（ASR 发布线程）并发不崩溃、不丢锁。

    旧实现无锁：/clear 与发布并发的毫秒级窗口里，清除前的半句可能粘进
    reset 后新建的话语。加 RLock 后并发冒烟 2x500 次，只需不抛异常且
    结束后状态收敛（_open 由最后一次 push 或 reset 决定）。
    """
    import threading

    asm = _assembler()
    cfg = _cfg()
    stop = threading.Event()
    errors: list[BaseException] = []

    def _pusher():
        try:
            for i in range(500):
                asm.push(
                    cfg,
                    text=f"第{i}句问一下这块的方案？",
                    source="asr",
                    seg_start_mono=i,
                    seg_end_mono=i + 0.5,
                )
        except BaseException as e:  # noqa: BLE001
            errors.append(e)
        finally:
            stop.set()

    def _resetter():
        try:
            for _ in range(500):
                asm.reset()
                assert asm.pending in (True, False)  # property 走锁读，不为值只为并发冒烟
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    t1 = threading.Thread(target=_pusher, daemon=True)
    t2 = threading.Thread(target=_resetter, daemon=True)
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert errors == []
    # 收尾：最后一次操作要么是 push（pending True）要么是 reset（pending False）
    assert isinstance(asm.pending, bool)
    asm.reset()
    assert asm.pending is False


def test_continuation_prefix_merges_instead_of_splitting():
    """以「就比如说」开头的续说是同一题的举例，不能拆成两题。

    2026-11-18 下午场：「我们要防止哪些提示词注入攻击？」+2.1s 停顿+
    「就比如说我是一个普通员工，我能不能去问老板明天在不在公司？」
    被拆成两题，第二题其实是第一题的例子，答案把同一件事讲了两遍。
    """
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="我们企业环境里要防止哪些提示词注入攻击？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=4.0,
        now_mono=4.5,
    ) == []
    events = asm.push(
        cfg,
        text="就比如说我是一个普通员工，我能不能去问老板明天在不在公司？",
        source="conversation_mic",
        seg_start_mono=6.1,
        seg_end_mono=9.0,
        now_mono=12.8,
    )
    # 合并进同一句后按静音结算：只有一题，且两段文本都在里面
    assert len(events) == 1
    assert "提示词注入攻击" in events[0].text
    assert "普通员工" in events[0].text


def test_breath_gap_keeps_one_question():
    """换口气（1.0s）接着说的还是同一句，不能被拆成两题。

    11-18 两场实测「一题拆两题」的语音间隔集中在 0.1~1.0s，全是换气停顿；
    旧阈值 0.5s 会把这些全拆开，一题变两题、两份答案各答一半。
    """
    asm = _assembler()
    cfg = _cfg()

    assert (
        asm.push(
            cfg,
            text="你能接受出差吗？",
            source="conversation_mic",
            seg_start_mono=0.0,
            seg_end_mono=2.0,
            now_mono=2.5,
        )
        == []
    )
    # 间隔 1.0s < 1.2s：并进上一句
    events = asm.push(
        cfg,
        text="一个月大概出去几次？",
        source="conversation_mic",
        seg_start_mono=3.0,
        seg_end_mono=5.0,
        now_mono=5.5,
    )
    assert events == []
    events = asm.tick(cfg, now_mono=7.0)
    assert len(events) == 1
    assert "出差" in events[0].text
    assert "一个月" in events[0].text


def test_gap_beyond_split_threshold_starts_new_question():
    """真停下来等回答（1.5s）才换句，两个问题各成各的题。"""
    asm = _assembler()
    cfg = _cfg()

    assert (
        asm.push(
            cfg,
            text="你能接受出差吗？",
            source="conversation_mic",
            seg_start_mono=0.0,
            seg_end_mono=2.0,
            now_mono=2.5,
        )
        == []
    )
    events = asm.push(
        cfg,
        text="一个月大概出去几次？",
        source="conversation_mic",
        seg_start_mono=3.5,
        seg_end_mono=5.0,
        now_mono=5.5,
    )
    assert len(events) == 1
    assert "出差" in events[0].text
    assert "一个月" not in events[0].text


def test_pending_backlog_holds_until_next_segment_arrives():
    """后面还排着段时不能按「文本迟到」结算，否则一题被切成两题。

    11-18 两场：同一句话被 VAD 切成两段，第一段文本迟到 3.2s，静音兜底
    立刻结算；第二段紧随其后到达，只能另起一题。
    """
    asm = _assembler()
    cfg = _cfg()

    # 段一：文本迟到 3.2s，但后面还有一段在转写（stt_pending=1）
    events = asm.push(
        cfg,
        text="呃，我们看项目，如果正常情况一般是不加班的，然后如果项目需求着急，那这个加班肯定没办法的事情。",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=11.29,
        now_mono=14.5,
        stt_pending=1,
    )
    assert events == []  # 不结算，等后面那段
    assert asm.pending is True

    # 段二紧接着到（语音间隔 0.5s）：并进同一句
    events = asm.push(
        cfg,
        text="我们加班是有这个加班转调休的这个制度。",
        source="conversation_mic",
        seg_start_mono=11.8,
        seg_end_mono=14.7,
        now_mono=17.9,
    )
    # 合并后按陈述结算：只有一题，两段文本都在里面
    events += asm.tick(cfg, now_mono=25.0)
    assert len(events) == 1
    assert "不加班" in events[0].text
    assert "调休" in events[0].text


def test_short_tail_fragment_merges_into_previous_question():
    """2026-11-19 AI 面 19:33:58 真实回放：一问被 TTS 停顿切成两半。

    「…当时是如何面对的？」+1.3s+「结果怎样？」——第二段只有 4 个有效字，
    却是结构闭合的疑问句，旧口径会按 split_gap=1.2 拆成两题，两条答案
    相隔 4ms 同时开答。碎片必须粘回上一句，且立刻结算（不等 force_silence）。
    """
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="接下来我想再了解下，成功应对过某个让你觉得压力非常大的任务，当时是如何面对的？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=5.0,
        now_mono=5.6,
    ) == []
    events = asm.push(
        cfg,
        text="结果怎样？",
        source="conversation_mic",
        seg_start_mono=6.3,
        seg_end_mono=6.7,
        now_mono=7.2,
    )
    assert len(events) == 1, [e.text for e in events]
    assert events[0].reason == "gap"
    assert events[0].text.endswith("当时是如何面对的？结果怎样？")
    assert asm.pending is False


def test_short_question_after_real_pause_is_still_a_new_question():
    """短问句只在「换口气窗口」内才粘回上一句；真停下来问的短问题照旧独立成题。"""
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="你老家哪里的？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=1.5,
        now_mono=2.0,
    ) == []
    events = asm.push(
        cfg,
        text="你有倾向性吗？",
        source="conversation_mic",
        seg_start_mono=7.5,
        seg_end_mono=9.0,
        now_mono=9.6,
    )
    assert [e.text for e in events] == ["你老家哪里的？"]
    # 第二问自己开了一句，等它自己的静音/兜底结算，而不是被粘进上一题
    assert asm.pending is True
    assert [e.text for e in asm.flush(cfg, now_mono=10.0)] == ["你有倾向性吗？"]


def test_garbage_segment_never_becomes_a_question():
    """低信噪比下的 ASR 幻觉段不该成题（2026-11-20 那场 11 轮都是它）。"""
    asm = _assembler()
    cfg = _cfg()

    events = asm.push(
        cfg,
        text="没有没有意见The the dthe.我个我这r这这这这这的这的这个。",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=2.4,
    )

    assert events == []
    assert asm.pending is False


def test_garbage_segment_advances_voice_watermark_instead_of_settling():
    """乱码段是「还有人声」，不能把上一句算成安静很久而提前结算。"""
    asm = _assembler()
    cfg = _cfg()

    assert asm.push(
        cfg,
        text="那你平时怎么排查线上问题呢？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=2.2,
    ) == []
    events = asm.push(
        cfg,
        text="the的的你的你的的嗯，对the不the the the的。",
        source="conversation_mic",
        seg_start_mono=2.5,
        seg_end_mono=4.0,
        now_mono=4.2,
    )

    assert events == []
    assert asm.pending is True


def test_garbage_after_real_pause_still_settles_previous_question():
    """乱码段落在真停顿之后时，先把上一句正常结算，再丢弃这段。"""
    asm = _assembler()
    cfg = _cfg()

    asm.push(
        cfg,
        text="那你平时怎么排查线上问题呢？",
        source="conversation_mic",
        seg_start_mono=0.0,
        seg_end_mono=2.0,
        now_mono=2.2,
    )
    events = asm.push(
        cfg,
        text="我零一零一一一一AA的东的。The the the the.这个不是不是我是这的一个。",
        source="conversation_mic",
        seg_start_mono=6.0,
        seg_end_mono=7.5,
        now_mono=7.9,
    )

    assert [e.text for e in events] == ["那你平时怎么排查线上问题呢？"]
    assert events[0].reason == "gap"
    assert asm.pending is False
