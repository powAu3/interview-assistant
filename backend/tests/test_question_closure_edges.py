"""语音成题判定的第二组边界（2026-11-10 第二轮对抗 review 补）。

这一组全部来自真实面试日志里「旧链路已经成过题、新判定却会丢」的句子，
以及「带疑问词但其实不是提问」的陈述句。它们共同的特点是：
既没有问号，也没有传统疑问词，靠的是祈使式、选择问、英文句式。
"""

from services.llm.prompts import postprocess_answer_for_mode
from services.stt.text_utils import looks_like_question_tail, question_closure


def test_imperative_request_is_recognized_as_question():
    """「你可以先简单做个自我介绍」是每场面试第一题，不能判成陈述丢掉。"""
    for text in (
        "你可以先简单做个自我介绍",
        "OK，你可以简单介绍一下你的，先简单介绍一下工作职责",
        "简单介绍一下这个系统。",
        "说说你的项目。",
        "聊聊你们的架构。",
        "你自我介绍一下。",
        "请结合你的项目说说。",
        "你先简单做个自我介绍",
        "接下来进入基本情况环节，请花1分钟左右时间进行自我介绍",
    ):
        state, _ = question_closure(text)
        assert state != "statement", text
        assert looks_like_question_tail(text) is True, text


def test_choice_question_without_interrogative_word():
    """「是 A 还是 B」「还是说 …」是中文高频问法，没有任何疑问词。"""
    for text in (
        "主要是调这些框架，还是说还有一些 RG 的这些参数",
        "做的是 Agent 开发，还是说后端的开发呀",
        "你是想让我讲检索这块，还是讲生成这块？",
    ):
        assert question_closure(text)[0] != "statement", text
        assert looks_like_question_tail(text) is True, text


def test_english_question_without_question_mark():
    """英文面常见，ASR 常常不给问号。"""
    assert looks_like_question_tail("What is one thing you really want to achieve") is True
    assert looks_like_question_tail("how do you debug a memory leak") is True
    # 陈述句里的 what/how 不能当提问
    assert looks_like_question_tail("we use what framework internally") is False


def test_declarative_with_interrogative_word_is_not_a_question():
    """带疑问词但不是提问：面试官在陈述、在解释、在收尾。"""
    for text in (
        "这个我也没想明白该怎么优化。",
        "这一块我没什么特别的经验。",
        "候选人能不能扛住压力是我们很看重的。",
        "这个其实也没什么大不了的。",
        "我是这么理解如何做缓存设计的。",
        "就是这个原因，所以我才问你怎么定位的。",
        "我先简单介绍一下我们团队，大概二十多个人。",
    ):
        assert question_closure(text)[0] == "statement", text
        assert looks_like_question_tail(text) is False, text


def test_declarative_override_does_not_eat_real_question_in_long_preamble():
    """长引导句里的「我先讲一下背景」不能把结尾的真问题一起吞掉。"""
    text = (
        "我先讲一下这个项目的背景，我们团队做知识管理平台，"
        "过去两年做了三轮架构调整，那你觉得这套混合检索该从哪块下手"
    )
    assert looks_like_question_tail(text) is True


def test_postprocess_strips_banned_headings_and_negative_restatement():
    """prompt 说「出现即视为失败」，后处理必须真的执行。"""
    raw = (
        "## 直接回答\n"
        "不是演的，RAG 系统是真实链路。\n"
        "## 工程落地\n"
        "向量加 BM25，再 rerank。\n"
    )
    out = postprocess_answer_for_mode(raw, "asr_realtime")
    assert "##" not in out
    assert "直接回答" not in out
    assert "工程落地" not in out
    assert "不是演的" not in out
    assert "RAG 系统是真实链路" in out


def test_oral_ask_phrase_without_interrogative_is_closed():
    """面试官最口语的提问方式：没有任何疑问词，只靠「问一下 / 你那边」引出题目。

    2026-11-09 真实日志：这两句被判成陈述，先在 max_voice 兜底、再在
    not_viable 门槛上被丢弃，提词框全程没反应 —— 漏题就是漏在这种句子上。
    """
    for text in (
        "嗯，那我问一下你，虾皮的工作。",
        "我问一下你的实习经历吧。",
        "你那边团队一般多少人。",
        "你这边现在主要是做哪块。",
        "我问下你平时怎么排查这种问题。",
    ):
        state, _ = question_closure(text)
        assert state == "closed", text
        assert looks_like_question_tail(text) is True, text
