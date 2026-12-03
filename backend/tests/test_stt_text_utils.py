from pathlib import Path
import sys

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from services.stt.text_utils import (
    _postprocess,
    build_asr_question_group_text,
    classify_asr_question_candidate,
    join_transcription_fragments,
    transcription_for_publish,
)


def test_postprocess_merges_slow_speech_intraword_period_for_chinese_phrase():
    assert _postprocess("请介绍。一下你最近做过的项目。") == "请介绍一下你最近做过的项目。"


def test_postprocess_removes_mid_sentence_period_before_short_followup_without_rewriting_content():
    assert _postprocess("请介绍。1下你最近做过的项目。") == "请介绍1下你最近做过的项目。"


def test_postprocess_removes_mid_sentence_period_before_short_cjk_followup():
    assert _postprocess("我最近在做。一个支付项目。") == "我最近在做一个支付项目。"


def test_postprocess_repairs_common_asr_number_followup_noise():
    assert _postprocess("你能说1。下为什么？") == "你能说一下为什么？"


def test_transcription_for_publish_filters_interview_boilerplate():
    assert transcription_for_publish("欢迎参与AI面试，如果音量过大或过小请调整你的设备音量", 2) is None
    assert transcription_for_publish("请介绍一下 Redis 持久化", 2) == "请介绍一下 Redis 持久化"


def test_join_transcription_fragments_dedupes_overlap_boundary():
    joined = join_transcription_fragments([
        "如果线上性能突然下降，你会先看",
        "你会先看什么指标",
    ])

    assert joined == "如果线上性能突然下降，你会先看什么指标"


def test_classify_asr_question_candidate_ignores_interview_ending_boilerplate():
    kind, cleaned = classify_asr_question_candidate("时间差不多了咱们今天的面试就先。", 2)
    assert kind == "ignore"
    assert cleaned == "时间差不多了咱们今天的面试就先"


def test_classify_asr_question_candidate_keeps_problem_statement():
    kind, cleaned = classify_asr_question_candidate("题目就是找出不重复的最长子串。", 2)
    assert kind == "candidate"
    assert "最长子串" in cleaned


def test_classify_asr_question_candidate_keeps_concept_comparison():
    kind, cleaned = classify_asr_question_candidate("rules 跟 skills 有什么区别呢？", 2)
    assert kind == "promote"
    assert "skills" in cleaned


def test_project_negation_tail_is_candidate_and_kept_in_question_group():
    kind, cleaned = classify_asr_question_candidate("不要结合项目", 2)
    assert kind == "candidate"
    assert cleaned == "不要结合项目"

    grouped = build_asr_question_group_text([
        "rules 和 skills 的区别是什么",
        "不要结合项目",
    ])
    assert "rules 和 skills 的区别是什么" in grouped
    assert "不要结合项目" in grouped


def test_postprocess_repairs_whisper_boundary_terms_from_tts_replay():
    assert _postprocess("Rose和Skills的区别是什么?") == "rules和Skills的区别是什么?"
    assert _postprocess("Rose和SQL的区别是什么?") == "rules和Skills的区别是什么?"
    assert _postprocess("如 Redis和SQL的区别也是什么?") == "rules和Skills的区别是什么?"
    assert _postprocess("如 Redis和SQL的区别试试什么?") == "rules和Skills的区别是什么?"
    assert _postprocess("如 Redis、ZSET的区别是什么?") == "rules和Skills的区别是什么?"
    assert _postprocess("不要结合效果母。") == "不要结合项目。"
    assert _postprocess("SQL所以失效你会怎么排查。") == "SQL 索引失效你会怎么排查。"
    assert _postprocess("那准备的验重。") == "那怎么验证。"


# ---------------------------------------------------------------------------
# whisper 幻觉「连续循环」检测（误杀防护）
# ---------------------------------------------------------------------------

def test_has_repeated_ngram_catches_consecutive_loops():
    from services.stt.engines import _has_repeated_ngram

    assert _has_repeated_ngram("a new version of a new version of a new version of the file")
    assert _has_repeated_ngram("就是就是就是就是这样")
    assert _has_repeated_ngram("In this video I'll show you how to make it work work work work done")


def test_has_repeated_ngram_keeps_scattered_repeats():
    from services.stt.engines import _has_repeated_ngram

    # 正常口语：同一介词短语散布出现 3 次不应整段丢弃
    assert not _has_repeated_ngram(
        "the capacity of the cache, the eviction of the keys, the lifetime of the entries"
    )
    # 中文短语气词重复但非连续循环
    assert not _has_repeated_ngram("就是想问一下缓存这块，然后就是并发场景下怎么保证一致性")


def test_funasr_load_auto_threads_no_name_error(monkeypatch):
    """FunASR 加载走 stt_infer_threads=0 自动路径时不应 NameError（os 未导入曾导致崩溃）。"""
    import sys
    from types import SimpleNamespace
    import unittest.mock as mock

    import services.stt.engines as eng

    fake_mod = SimpleNamespace(AutoModel=lambda **kwargs: (captured.update(kwargs), object())[1])
    captured = {}
    monkeypatch.setitem(sys.modules, "funasr", fake_mod)
    torch_mock = mock.MagicMock()
    torch_mock.cuda.is_available.return_value = False
    monkeypatch.setitem(sys.modules, "torch", torch_mock)

    engine = eng.FunASRSTT(model_name="paraformer-zh")
    engine.load_model()  # stt_infer_threads 默认 0 → 走自动路径

    assert torch_mock.set_num_threads.called
    threads = torch_mock.set_num_threads.call_args.args[0]
    assert 1 <= threads <= 8


# ---------------------------------------------------------------------------
# 2026-11-04: FunASR/豆包标点保留 + 问题识别召回 + 纠错词条
# ---------------------------------------------------------------------------

def test_postprocess_preserves_ct_punc_punctuation_when_engine_restores_it():
    """FunASR ct-punc 恢复的句读必须原样保留（2026-11-03 全场零标点导致漏题）。"""
    text = "你通过投喂历史文档让AI学习规范，我很好奇在构建这个知识库时，你具体做了哪些数据清洗，来确保AI能准确理解？"
    assert _postprocess(text, strip_slow_speech_punct=False) == text


def test_postprocess_still_merges_slow_speech_artifacts_for_whisper_path():
    # whisper 路径（默认）保持慢语速伪影清理的既有行为
    assert _postprocess("我最近在做。一个支付项目。") == "我最近在做一个支付项目。"
    assert _postprocess("你能说1。下为什么？") == "你能说一下为什么？"


def test_classify_promotes_real_question_with_naked_cue_words():
    """2026-11-03 22:27:07 漏题句：无问号，仅靠“做了哪些/好奇”这类 cue 也要成题。"""
    missed = "你通过投喂历史文档让AI学习规范我很好奇在构建这个知识库时你具体做了哪些数据清洗或结构化的工作来确保AI能准确理解"
    kind, cleaned = classify_asr_question_candidate(missed, 2)
    assert kind == "promote"


def test_classify_promotes_common_interviewer_lead_ins():
    for text in (
        "我想了解一下你在这套系统里承担的角色",
        "谈谈你对分布式事务的理解",
        "我很好奇你们线上是怎么灰度的",
    ):
        kind, _ = classify_asr_question_candidate(text, 2)
        assert kind == "promote", text


def test_viability_keeps_long_single_candidate_as_question():
    from services.stt.text_utils import is_viable_asr_question_group

    long_statement = "然后这个方案我们当时讨论了很久也参考了几个开源实现最后选了比较稳妥的那一种"
    assert is_viable_asr_question_group([long_statement], 2) is True
    # 短无 cue 碎片仍被丢弃
    assert is_viable_asr_question_group(["然后这个就是那样了吧"], 2) is False
    # 无信号的中短陈述/过渡句（<20 有效字）仍不成题，避免答题干外陈述
    assert (
        is_viable_asr_question_group(["从产品角度一般是运营、产品、研发、测试"], 2) is False
    )


def test_postprocess_corrections_cover_night_interview_terms():
    out = _postprocess(
        "你在夏皮SQLAI平台时要解决a阵的无限循环异常中断上下文膨胀这些棘手问题",
        strip_slow_speech_punct=False,
    )
    assert "虾皮" in out
    assert "SQL AI" in out
    assert "Agent的无限循环" in out


def test_ends_with_terminal_punct_and_missing_punct_helpers():
    from services.stt.text_utils import ends_with_terminal_punct, looks_missing_sentence_punct

    assert ends_with_terminal_punct("怎么排查？") is True
    assert ends_with_terminal_punct("最后对任务推进有") is False
    assert ends_with_terminal_punct("") is False
    assert looks_missing_sentence_punct("接下来你需要作答一些行为面试相关的题目请听题") is True
    assert looks_missing_sentence_punct("这是一句有标点的话，对吧？") is False
    assert looks_missing_sentence_punct("太短") is False


# ---------------------------------------------------------------------------
# 2026-11-04: 全量日志归纳的确定性误听纠错（面试官+候选人声道）
# ---------------------------------------------------------------------------

def test_interview_corrections_cover_cross_session_mishears():
    from services.stt.text_utils import postprocess_interview_transcription as fix

    assert fix("这个和单车是不是不太一样") == "这个和单测是不是不太一样"
    assert fix("基于百合测试还是黑盒") == "基于白盒测试还是黑盒"
    assert fix("你们的评测机大概有多少") == "你们的评测集大概有多少"
    assert fix("你的财达率到30%") == "你的采纳率到30%"
    assert fix("MySQL里下减锁怎么用") == "MySQL里间隙锁怎么用"
    assert fix("避免缓存穿拖击垮数据库") == "避免缓存穿透击垮数据库"
    assert fix("解决换读问题") == "解决幻读问题"
    assert fix("它一直死熊的根英是什么") == "它一直死循环的根因是什么"
    assert fix("他们在橡皮的系统中已经在用") == "他们在虾皮的系统中已经在用"
    assert fix("重点讲一下原主跟列表") == "重点讲一下元组跟列表"
    assert fix("通过串可存到向量库") == "通过chunk存到向量库"
    assert fix("哈西的那个判重") == "hash的那个判重"


def test_interview_corrections_do_not_corrupt_legitimate_words():
    from services.stt.text_utils import postprocess_interview_transcription as fix

    # 负例：真词/语境组合不允许被误伤
    assert fix("评测机制是什么") == "评测机制是什么"
    assert fix("评测级别有哪些") == "评测级别有哪些"
    assert fix("转换读取的流") == "转换读取的流"
    assert fix("字符串可以拼接") == "字符串可以拼接"
    assert fix("会不会接到电话") == "会不会接到电话"
    assert fix("这个是基本原则") == "这个是基本原则"
    assert fix("给他打个比喻") == "给他打个比喻"


# ---------------------------------------------------------------------------
# 2026-11-04: 追问误判治理——新题不再被抓着上一题硬答
# （语料：87 条 followup=True 中 ~33 条误判，2026-11-03 晚场 8/8 全错）
# ---------------------------------------------------------------------------

from services.stt.text_utils import classify_followup

_PREV_Q = "你构建了基于历史文档的AI知识库来辅助办公这套系统最终落地后有哪些可量化的成效"


def test_classify_followup_rejects_next_question_transitions():
    """面试官切题句式不应再被判为上一题的追问。"""
    new_questions = [
        # 2026-11-03 晚场 8 条误判
        "你提到AST和数据流分析在嵌入式项目中针对资源泄漏检测有哪些具体方案请对比优劣",
        "接下来你需要作答一些行为面试题我看到你在虾皮做SQLAI平台时要解决a阵的无限循环异常能具体说说",
        "你在夏皮SQLAI平台中用AI分析失败样本生成报告那能回忆一下你最早用AI是基于什么考虑",
        "能否分享一个你主动学习并落地新技术的具体案例",
        "你构建了基于历史文档的AI知识库具体在效率提升上有哪些可量化的成效",
        "好的明白了那接下来能请你分享一次学习生活中设定长期高目标的具体经历吗",
        "你通过分阶段规划推进学习我想了解下最终交付的那个可运行项目具体实现了哪些功能",
        "好的明白了那能否聊聊你负责或深度参与过的一个复杂团队项目",
        # 其他日期误判
        "好的那我们继续讨论下一个问题吧请描述HashMap的put元素完整流程",
        "好的那么我们换个话题我们进入下一题吧请解释什么是唯一性约束",
        "好的关于这个问题先聊到这里我们继续下一题吧有没有一件事情过程比较枯燥",
        "行那我们现在开始面试你先做一段自我介绍",
        "那我这边应该没什么问题啊你有什么想问的吗",
        "那你简单自我介绍一下吧",
    ]
    for q in new_questions:
        assert classify_followup(q, _PREV_Q, "上一轮回答") is False, q


def test_classify_followup_keeps_real_followups():
    """真追问不能被误伤（含 answer_worker 既有测试的 4 条输入）。"""
    real_followups = [
        "那如果其中一个调用接口的子线程发生异常提前退出了会出现什么问题",
        "我先打断一下我想问一下刚刚提到的单测服务",
        "那这个怎么验证？",
        "那你刚才说的这个怎么验证？",
        "那刚才这个怎么验证？",
        "你刚才说到权限是动态获取的那token过期以后怎么续期",
        "How did you validate it?",
        "那全量通过率大概是什么样子的",
        "更详细讲讲",
        "继续说说",
        "展开讲一下",
        "举个别的例子",
    ]
    for q in real_followups:
        assert classify_followup(q, _PREV_Q, "上一轮回答") is True, q


# ---------------------------------------------------------------------------
# 2026-11-04 审查修复回归：误伤负例（P0-1/P1-1/2/3/P1-4/P1-5）
# ---------------------------------------------------------------------------

def test_corrections_do_not_corrupt_shared_bike_and_tech_phrases():
    from services.stt.text_utils import postprocess_interview_transcription as fix

    assert fix("如果让你设计一个共享单车调度系统怎么设计") == "如果让你设计一个共享单车调度系统怎么设计"
    assert fix("共享单车的并发问题怎么解决") == "共享单车的并发问题怎么解决"
    assert fix("说说你怎么评测机器学习模型的效果") == "说说你怎么评测机器学习模型的效果"
    assert fix("评测机器人的回复质量") == "评测机器人的回复质量"
    assert fix("把字节串可以转成字符串") == "把字节串可以转成字符串"
    assert fix("置换读取缓存") == "置换读取缓存"


def test_classify_followup_expansion_words_do_not_override_next_question():
    from services.stt.text_utils import classify_followup

    # 请求展开类词排在 veto 之后：新题动词不能把切题句式判成追问
    assert classify_followup("介绍一下上一个项目", _PREV_Q, "x") is False
    assert classify_followup("最后一个问题，详细讲讲你的毕业设计", _PREV_Q, "x") is False
    assert classify_followup("接下来请你详细讲讲Redis持久化的两种方式", _PREV_Q, "x") is False


def test_hedge_tail_strip_does_not_eat_normal_tech_sentences():
    from services.llm import postprocess_answer_for_mode

    body = "索引失效时如果你怀疑隐式转换，可以先换个方向排查字段类型。"
    assert postprocess_answer_for_mode(body, "asr_realtime") == body
    body2 = "灰度阶段如果你不确定流量比例，可以先换个角度按地域灰度。"
    assert postprocess_answer_for_mode(body2, "asr_realtime") == body2


def test_quantifier_question_cue_requires_boundary():
    """「十几个版本」「好几种方案」是陈述：量词疑问词必须带左边界。"""
    from services.stt.text_utils import looks_like_question, question_closure

    assert question_closure("同一份需求有十几个版本在流转。")[0] == "statement"
    assert question_closure("我们做过好几种召回方案。")[0] == "statement"
    assert question_closure("成本上多少有点压力。")[0] == "statement"
    # 真提问不能被误伤
    assert question_closure("你们有几个数据分片？")[0] == "closed"
    assert question_closure("你们平时有几个人的团队？")[0] == "closed"
    assert looks_like_question("这样大概要多久？") is True


def test_looks_like_question_tail_only_checks_last_clause():
    """兜底结算只看末句：长独白前文的疑问词不能把结尾陈述整段升级成问题。"""
    from services.stt.text_utils import looks_like_question, looks_like_question_tail

    monologue = (
        "早期那套是纯全文检索，后来加了向量召回，什么场景都试过。"
        "中间踩的坑挺多的，比如分片策略不合理导致召回率上不去。"
        "所以我们现在特别看重工程落地和成本之间的平衡。"
    )
    # 前文有「什么」，整段判定会误认为问句；末句判定不会
    assert looks_like_question(monologue) is True
    assert looks_like_question_tail(monologue) is False

    real = "我们团队做知识管理平台，过去两年调整过三次架构，那你觉得这套混合检索该从哪块下手"
    assert looks_like_question_tail(real) is True


def test_reduplicated_verb_question_cue_is_viable():
    """「说说 X / 讲讲 X / 聊聊 X」是最常见的口语提问，不能被 20 字下限吞掉。

    2026-11-18 复测：_QUESTION_CUE 里的「说(?:一下|下)」不覆盖叠词形态，
    这类句子稳定落 candidate，单条 10~15 字撞上 is_viable_asr_question_group
    的 20 字下限被 not_viable DROPPED —— 表现为面试官问了、提词框毫无反应。
    """
    from services.stt.text_utils import (
        classify_asr_question_candidate,
        is_viable_asr_question_group,
    )

    for text in ("说说 redis 的持久化", "讲讲你们团队的分工", "聊聊你最近做的项目"):
        assert classify_asr_question_candidate(text, 2)[0] == "promote", text
        assert is_viable_asr_question_group([text], 2) is True, text


def test_reduplicated_verb_cue_skips_first_person_self_talk():
    """候选人的「我讲讲我理解的这部分」是自述，不能被当成新提问。"""
    from services.stt.text_utils import classify_asr_question_candidate

    assert classify_asr_question_candidate("我讲讲我理解的这部分", 2)[0] != "promote"


# ---------------------------------------------------------------------------
# JD 热词（2026-11-20 用户提出：JD 里的英文词应该进 ASR 热词）
# ---------------------------------------------------------------------------

_JD_HW = """工作职责
2. 主板各接口基本功能测试，如CPU、内存、SAS/SATA接口、PCIE接口、VGA、PSU、M.2等；
4. 负责产品性能测试，如：SPECCPU2017、SPECpower2008、Iometer、FIO、stream、MLC、iperf等；
任职要求：熟悉白盒测试、黑盒测试，有ODM开发经验，能读写英文文档。"""


def test_jd_hotwords_keep_technical_terms_and_drop_english_filler():
    """JD 里的英文虚词和泛化名词必须被滤掉，否则会挤掉真正的技术词。"""
    from services.stt.text_utils import extract_jd_hotwords

    words = extract_jd_hotwords(_JD_HW)
    for must in ("CPU", "SAS", "SATA", "PCIE", "PSU", "M.2", "ODM", "FIO", "iperf"):
        assert must in words, words
    for filler in ("test", "the", "and", "experience", "requirement"):
        assert filler not in [w.lower() for w in words], words


def test_jd_hotwords_split_slash_pairs_but_keep_short_acronyms():
    """「SAS/SATA」要拆成两个接口名；「CI/CD」拆成 CI、CD 反而没有偏置价值。"""
    from services.stt.text_utils import extract_jd_hotwords

    assert "SAS" in extract_jd_hotwords("支持 SAS/SATA 盘位")
    assert "SATA" in extract_jd_hotwords("支持 SAS/SATA 盘位")
    assert "CI/CD" in extract_jd_hotwords("熟悉 CI/CD 流程")


def test_jd_hotwords_are_capped_for_doubao_token_budget():
    """热词直传的预算是 100 tokens，按传入顺序从头截断——必须自己先裁，
    否则服务端砍在中间，后面的词白传。"""
    from services.stt.text_utils import extract_jd_hotwords

    words = extract_jd_hotwords(" ".join(f"TERM{i}" for i in range(80)))
    assert len(words) == 16
    assert sum(len(w) for w in words) <= 120
    assert extract_jd_hotwords("") == []
    assert extract_jd_hotwords(None) == []


def test_jd_hotwords_prefer_uppercase_and_model_numbers():
    """缩写和型号（含大写/数字）优先：JD 前段常是中文职责描述，
    英文缩写出现在后面也要能被选中。"""
    from services.stt.text_utils import extract_jd_hotwords

    words = extract_jd_hotwords("负责平台建设。熟悉 docker、Kubernetes、SPEC CPU2017")
    # 前三全是「大写/型号」，小写 docker 只能排它们后面
    assert words == ["Kubernetes", "SPEC", "CPU2017", "docker"]


def test_asr_garbage_flags_real_hallucinated_segments():
    """2026-11-20 那场的真实乱码段：整段无实义，必须拦在成题之前。"""
    from services.stt.text_utils import looks_like_asr_garbage

    samples = [
        "没有没有意见The the dthe.我个我这r这这这这这的这的这个。",
        "我零一零一一一一AA的东的。The the the the.这个不是不是我是这的一个。",
        "Galaxy xxxay YYYY.",
        "the的的你的你的的嗯，对the不the the the的。",
        "没有一个这个一个一一一一的一的一个。",
    ]
    for text in samples:
        assert looks_like_asr_garbage(text) is True, text


def test_asr_garbage_keeps_real_questions_even_with_garbage_prefix():
    """乱码前缀 + 真问题的段绝不能整条丢掉——那等于漏题。"""
    from services.stt.text_utils import looks_like_asr_garbage

    keeps = [
        "我零一零是这的事个嗯，当你的代码在测试环境中运行的一切正常，但在生产环境上就出现了问题。"
        "这个时刻你会如何处理和排查？",
        "The the的，the的没的证据。The有没有的有对的一的一个。"
        "能说一下你对智驾的了解吗？包括 L2、L3、L4，他们主流的技术方案是什么？",
        "接下来进入英语能力环节，共有一个问题，预计用时约2分钟。"
        "What is one thing you really want to achieve next year How will you do it",
    ]
    for text in keeps:
        assert looks_like_asr_garbage(text) is False, text


def test_ack_only_answer_detects_listening_placeholder():
    """"在听呢，请继续"级回答不该落库也不该上屏（用户主诉的「莫名其妙生成」）。"""
    from services.stt.text_utils import is_ack_only_answer

    for text in ("在听呢，请继续。", "在听呢", "等你问题", "好嘞", "好的，", "收到。"):
        assert is_ack_only_answer(text) is True, text
    # 有实质内容的一律放行，哪怕开头是「好的」
    for text in (
        "好的，我理解你的意思是先把链路拆开再逐段验证。",
        "这个我没做过，但从技术角度可以这样理解。",
        "",
    ):
        assert is_ack_only_answer(text) is False, text


def test_asr_garbage_never_flags_real_english_questions():
    """英语能力环节的题不能被乱码闸门吞掉。

    「英文虚词密度」在中文乱码上是可靠指纹，在真英文句子里却是常态
    （the/of/to/you 本来就多），早期版本因此把 "Tell me about yourself."
    整条判成乱码 —— 那是漏题，比放过一句乱码严重得多。
    """
    from services.stt.text_utils import looks_like_asr_garbage

    keeps = [
        "Tell me about yourself.",
        "Tell me about a time you had a conflict with a teammate.",
        "Walk me through your resume.",
        "Describe a challenging project.",
        "Explain the difference between a process and a thread.",
        "We use Kubernetes and Prometheus for monitoring.",
        "Tell me about a project where you had to make a tradeoff between latency and cost.",
    ]
    for text in keeps:
        assert looks_like_asr_garbage(text) is False, text


def test_asr_garbage_never_flags_acronym_heavy_questions():
    """缩写密集的技术题：全大写词没有元音，不能按「无元音=碎片」判。"""
    from services.stt.text_utils import looks_like_asr_garbage

    keeps = [
        "让一下,UTP,BHTTVS的区别。",
        "对，MCP 我并没有问 skill。",
        "TCP 和 UDP 的区别讲一下",
        "讲一下 TCP 三次握手",
        "这个项目用了 Redis 和 Kafka",
    ]
    for text in keeps:
        assert looks_like_asr_garbage(text) is False, text


def test_asr_garbage_flags_repeated_one_word_output():
    """同一句被反复吐出（"OK,OK,OK…"）是纯英文场景下最常见的乱码形态。"""
    from services.stt.text_utils import looks_like_asr_garbage

    assert looks_like_asr_garbage("OK,OK,OK,OK,OK,OK,OK,OK,OK,OK,OK,OK") is True


def test_asr_garbage_keeps_long_statement_with_noisy_middle():
    """长句用字天然集中，重复字判据必须随长度收紧，否则整段真问题被吞。

    这条是历史题库里 271 个有效字的真问题（中间夹了一段 ASR 复读噪声），
    uniq≈0.35 —— 固定 0.40 阈值会把它判成乱码，等于当场漏题。
    """
    from services.stt.text_utils import looks_like_asr_garbage

    text = (
        "回到自动驾驶的测试这一块，你这岗位的话我先说一下，可能是偏运营质量维护的这么一个岗位。"
        "我们在车上跑真的去接客，然后接客的过程中可能会有各种各样的问题，不单单只是软件系统的"
        "自动驾驶本身的软件系统的问题，可能还会有我们周边系统的问题，比如说接单平台，比如说路径规划，"
        "或者是说 APP 这一块的能力。那你是怎么看待这种情况的，会不会跟你的预期有不一样？"
    )
    assert looks_like_asr_garbage(text) is False, text
