"""Prompt polish (2026-04-17): intent ladder + resume two-mode + 首句硬约束 + 高 churn 追问."""
from __future__ import annotations

import pytest
from core.config import get_config
from services.llm import build_system_prompt, create_answer_stream_sanitizer


@pytest.fixture
def reset_resume():
    cfg = get_config()
    old = cfg.resume_text
    try:
        yield cfg
    finally:
        cfg.resume_text = old


@pytest.fixture(autouse=True)
def pin_v1_style():
    """本文件断言的是 v1 基线提示词的措辞；answer_style_v2 由配置开关控制。

    线上配置默认开启 v2，这里固定回 v1，避免开关一动就误报。
    """
    cfg = get_config()
    old = getattr(cfg, "answer_style_v2", False)
    cfg.answer_style_v2 = False
    try:
        yield
    finally:
        cfg.answer_style_v2 = old


def _asr_prompt(high_churn: bool = False) -> str:
    return build_system_prompt(
        mode="asr_realtime", high_churn_short_answer=high_churn
    )


def _manual_prompt() -> str:
    return build_system_prompt(mode="manual_text")


# ---- 4.1 intent ladder ---------------------------------------------------

def test_asr_realtime_has_intent_ladder_three_tiers():
    p = _asr_prompt(high_churn=False)
    assert "输入判定三档 ladder" in p
    assert "A. 完整" in p
    assert "B. 可猜意图" in p
    assert "C. 纯寒暄" in p


def test_asr_realtime_forbids_hedge_tail_instead_of_mandating_clarifier():
    """2026-11-03 用户反馈：回答老挂着“如果你实际想问…我可以换个方向”。

    提示词从“强制挂 clarifier”改为“明确禁止对冲尾巴”。
    """
    p = _asr_prompt(high_churn=False)
    assert "对冲禁令" in p
    assert "我可以换个方向" in p  # 仅作为禁令示例出现
    assert "末尾可加一句" not in p
    assert "挂 clarifier" not in p
    # B 档不再压到 ~150 字，与正式回答同长度
    assert "~150 字的最小可用回答" not in p
    assert "长度遵循下方题型档位" in p


def test_asr_realtime_high_churn_also_has_intent_ladder():
    p = _asr_prompt(high_churn=True)
    assert "输入判定三档 ladder" in p
    assert "B. 可猜意图" in p
    assert "~80" in p or "80 字" in p


def test_asr_realtime_no_longer_uses_information_insufficient_halt():
    p = _asr_prompt(high_churn=False)
    assert "信息不足，先等待更完整的问题" not in p


# ---- 4.2 resume two-mode color ------------------------------------------

def test_prompt_has_resume_two_mode_rule_when_resume_present(reset_resume):
    cfg = reset_resume
    cfg.resume_text = "项目A: 后端重构，Kafka, Redis；2022 字节实习。"
    p = _manual_prompt()
    assert "简历使用规则" in p
    assert "简历深挖题" in p
    assert "简历相关题" in p
    assert "简历无关题" in p


def test_no_resume_rule_when_resume_missing(reset_resume):
    cfg = reset_resume
    cfg.resume_text = None
    p = _manual_prompt()
    assert "简历使用规则" not in p


def test_written_exam_prompt_never_includes_resume(reset_resume):
    cfg = reset_resume
    cfg.resume_text = "项目A: 后端重构，Kafka, Redis；2022 字节实习。"
    p = build_system_prompt(mode="written_exam")
    assert "项目A" not in p
    assert "Kafka" not in p
    assert "简历使用规则" not in p
    assert "<resume_context>" not in p


def test_prompt_can_explicitly_disable_resume_context(reset_resume):
    cfg = reset_resume
    cfg.resume_text = "项目A: 后端重构，Kafka, Redis；2022 字节实习。"
    p = build_system_prompt(mode="asr_realtime", include_resume=False)
    assert "项目A" not in p
    assert "Kafka" not in p
    assert "简历使用规则" not in p
    assert "<resume_context>" not in p


def test_written_exam_prompt_handles_incremental_screenshots_and_failures(reset_resume):
    p = build_system_prompt(mode="written_exam")
    assert "连续截图/失败反馈规则" in p
    assert "当前截图优先于上一版答案" in p
    assert "新增约束" in p
    assert "失败用例" in p
    assert "修正后的完整可提交代码" in p


# ---- 4.3 first-sentence hard constraint ---------------------------------

def test_first_sentence_hard_constraint_in_asr():
    p = _asr_prompt(high_churn=False)
    assert "首句硬约束" in p
    assert "第一句直接给结论" in p
    assert "我理解你问的是" in p


def test_first_sentence_hard_constraint_in_manual_text():
    p = _manual_prompt()
    assert "首句硬约束" in p


# ---- 4.4 high-churn follow-up coherence ---------------------------------

def test_high_churn_branch_has_followup_coherence_rule():
    p = _asr_prompt(high_churn=True)
    assert "追问连贯" in p
    assert "[追问上下文]" in p


def test_normal_asr_still_has_followup_rule():
    p = _asr_prompt(high_churn=False)
    assert "[追问上下文]" in p


# ---- 4.5 candidate voice / anti-template polish -------------------------

def test_asr_prompt_asks_for_candidate_voice_not_template_headings():
    """语音模式改成「口述稿」协议：不再强制 `##` 分区。

    实测 2026-11-09 / 11-04 两场：35 题里 31 题被写成 3-5 个小标题的报告体，
    小标题还是「直接回答/工程落地/风险边界/可能被追问的点」这类通用模板词，
    现场既念不出口也不像真人。所以断言反过来了——不能出现 focus-tab 契约。
    """
    p = _asr_prompt(high_churn=False)
    assert "真人候选人口吻" in p
    assert "结论先行" in p
    assert "口述稿，不是文档" in p
    assert "专注面板输出协议" not in p
    assert "直接回答、直接答案" in p          # 禁用标题清单
    assert "闲聊 20-80 字" in p
    assert "八股 260-520 字" in p


def test_asr_prompt_keeps_concept_comparison_from_forced_project_story():
    p = _asr_prompt(high_churn=False)
    assert "八股/原理/区别题" in p
    assert "你的项目/你做过/简历里/实习里/上一家公司/你负责" in p
    assert "项目/经历使用硬规则" in p
    assert "不要把例子伪装成候选人亲历" in p
    assert "匿名工程例子" in p


def test_asr_prompt_uses_density_by_question_type_not_fixed_long_answer():
    """长度按题型分档：只压注水不压信息量，且不设全篇字数上限。

    2026-11-10 复盘：600 字硬上限让小样本里 3 题被迫砍掉取舍和坑，
    现场反而答不深；用户明确"字数长一点没事，首 token 快就行"、
    "不要有上限"，所以档位整体上移，且彻底去掉全篇硬上限。
    """
    p = _asr_prompt(high_churn=False)
    assert "闲聊 20-80 字" in p
    assert "八股 260-520 字" in p
    assert "项目/实习 400-750 字" in p
    assert "设计/排障 500-950 字" in p
    assert "不设全篇字数上限" in p
    assert "字是全篇上限" not in p
    assert "该讲的机制、取舍、坑、数字一个都不能省" in p
    assert "深度来源" in p
    assert "每个回答至少给 1 个硬细节" in p
    assert "不冒认具体项目/公司/数据" in p
    assert "900-1500 字" not in p


def test_asr_prompt_contains_recent_asr_term_repairs():
    p = _asr_prompt(high_churn=False)
    assert "健身测试→兼容性测试" in p
    assert "is 登录→iOS 登录" in p
    assert "街舞综合框架→接口自动化/自动化测试框架" in p
    assert "scale→skills" in p


def test_followup_prompt_inherits_context_for_fragments():
    p = _asr_prompt(high_churn=False)
    assert "优先继承上一轮的业务场景和技术对象" in p
    assert "当前追问已经把对象、条件和要问点说完整了" in p
    assert "题干续句" in p
    assert "安卓能登录但 iOS 不行" in p


def test_asr_high_churn_keeps_oral_short_answer_shape():
    p = _asr_prompt(high_churn=True)
    assert "像现场接一句话" in p
    assert "默认 80-200 字" in p


def test_manual_prompt_warns_not_to_emit_template_labels():
    p = _manual_prompt()
    assert "真人候选人口吻" in p
    assert "贴合本题的 `##` section 标题" in p
    assert "不要输出固定模板" in p
    assert "给代码时固定三段" not in p
    assert "普通题 500-900 字" in p
    assert "复杂设计/排障/治理题 900-1500 字" in p
    assert "题型模板" in p
    assert "普通技术题不要强行改写成个人项目故事" in p
    assert "详细模式只代表讲清机制、方案取舍、验证和风险" in p
    assert "不代表要编个人项目经历" in p
    assert "只有题干明确问" in p


def test_stream_sanitizer_removes_split_think_tags():
    s = create_answer_stream_sanitizer("manual_text")
    chunks = ["<thi", "nking>内部思考</thinking>用 AOF", " 和 RDB。"]
    out = "".join(s.push(c) for c in chunks) + s.finish()
    assert out == "用 AOF 和 RDB。"


def test_stream_sanitizer_cleans_manual_markdown_and_meta_preface():
    s = create_answer_stream_sanitizer("manual_text")
    out = s.push("这是一个经典问题。\n# 回答\n**核心**是先止血。") + s.finish()
    assert "这是一个经典问题" not in out
    assert "#" not in out
    assert "回答" not in out
    assert "**" not in out
    assert "核心是先止血。" in out


def test_stream_sanitizer_keeps_focus_tab_headings_for_manual_text():
    s = create_answer_stream_sanitizer("manual_text")
    out = s.push("## 多元答案\n核心是先止血。") + s.finish()
    assert "## 多元答案" in out
    assert "核心是先止血。" in out


def test_stream_sanitizer_keeps_screen_markdown_but_removes_think():
    s = create_answer_stream_sanitizer("server_screen_code")
    out = s.push("<analysis>草稿</analysis># 题目理解\n正文") + s.finish()
    assert "草稿" not in out
    assert "# 题目理解" in out


# ---- 2026-11-04: 对冲尾巴兜底剥离 ---------------------------------------

def test_postprocess_strips_hedge_tail_for_asr_mode():
    from services.llm import postprocess_answer_for_mode

    out = postprocess_answer_for_mode(
        "先按大概率问分布式锁怎么实现。Redisson 加 Lua，看门狗续期兜底。"
        "如果你实际想问的是数据库锁，我可以换个方向。",
        "asr_realtime",
    )
    assert "换个方向" not in out
    assert out.endswith("看门狗续期兜底。")


def test_postprocess_strips_quoted_hedge_tail_with_question_mark():
    from services.llm import postprocess_answer_for_mode

    out = postprocess_answer_for_mode(
        "## 拆解思路\n先归因再调工具。\n"
        '如果你实际想问的是"如何在不改构建的前提下抑制这类误报"，我可以换个方向。',
        "asr_realtime",
    )
    assert "换个方向" not in out
    assert "先归因再调工具。" in out


def test_postprocess_keeps_normal_content_without_hedge():
    from services.llm import postprocess_answer_for_mode

    body = "## 排查路径\n先止血再定位，EXPLAIN 看执行计划。"
    assert postprocess_answer_for_mode(body, "asr_realtime") == body


def test_stream_sanitizer_finish_strips_hedge_tail_for_asr_mode():
    s = create_answer_stream_sanitizer("asr_realtime")
    out = s.push("先说结论，用 Redisson 加 Lua。") + s.finish()
    assert out.endswith("加 Lua。")

    # 首块为了首字够快会先把第一句发出去（不再等满 128 字尾巴），
    # 所以流式拼接里可能短暂残留对冲句；answer_done 的全文后处理负责兜底，
    # 前端 finalizeAnswer 会用这份全文整体替换流式内容。
    s2 = create_answer_stream_sanitizer("asr_realtime")
    out2 = (
        s2.push("先说结论，用 Redisson 加 Lua。如果你指的是行锁而不是分布")
        + s2.push("式锁，请纠正我。")
        + s2.finish()
    )
    from services.llm.prompts import postprocess_answer_for_mode

    assert "纠正我" not in postprocess_answer_for_mode(out2, "asr_realtime")
    assert postprocess_answer_for_mode(out2, "asr_realtime").endswith("加 Lua。")


# ---- 2026-11-04: 总体质量——第一人称语体 + 豆包/FunASR 术语还原 + 垃圾输入护栏 ----

def test_asr_prompt_balances_person_by_question_type():
    """用户反馈：八股题堆“我我我”没用。人称规则改为按题型：做法题用“我”，概念题直接讲技术，禁止堆砌。"""
    p = _asr_prompt(high_churn=False)
    assert "人称与语体" in p
    assert "开发者通常会" in p  # 作为禁令示例出现
    assert "如果是我来做" in p
    assert "当场口述" in p
    assert "不要硬塞" in p
    assert "禁止机械堆砌" in p
    assert "我的做法是" in p  # 做法/排查类 few-shot 自然第一人称
    assert "B 树差在非叶子节点也存数据" in p  # 八股示例：直接讲技术、不堆人称
    # 手动模式共享同一 prefix 规则
    assert "人称与语体" in _manual_prompt()


def test_asr_prompt_contains_doubao_funasr_term_restoration_table():
    p = _asr_prompt(high_churn=False)
    # AI/Agent/RAG 域（豆包面试官声道实测误听重灾区）
    assert "IG/RIG/RNG/IAG" in p
    assert "AINDA/AZ→Agent" in p
    assert "log graph/line graph→LangGraph" in p
    assert "record agent→ReAct Agent" in p
    # 测试域
    assert "确定性误听（夏皮/评测机/单测/间隙锁/幻读/采纳率/badcase 等）已由转写文本层自动纠正" in p
    # 通用 + 公司域
    assert "瞎皮/下笔→虾皮" in p


def test_asr_prompt_restores_hardware_mishearing_as_agent():
    """「硬件」是 agent 的误听（2026-11-18 下午场实测）。

    面试官问「你做过 agent 开发没有」，豆包识别成「你做过硬件的开发没有」。
    简历全是软件/AI 应用，答案却顺着硬件答，编出单片机温湿度采集 + 串口 +
    pyserial/tkinter 上位机三轮；后续追问「你这 n 级的用什么做的」也一起跑偏。
    实际候选人当时正在讲虾皮 SQL Agent。
    """
    p = _asr_prompt(high_churn=False)
    assert "硬件的开发" in p
    assert "Agent 开发" in p
    # 必须给条件，不能无条件把硬件改成 Agent
    assert "简历是软件/AI 应用" in p
    assert "硬件加速、硬件成本、GPU/FPGA/电路/嵌入式" in p
    # 不许先否认硬件再转
    assert "不要先声明" in p
    # 「你这 n 级的」同源
    assert "n 级" in p


def test_ladder_c_guards_non_interview_input():
    """电视节目音频曾被当成业务题完整作答；FunASR 静音幻觉串需要护栏。"""
    p = _asr_prompt(high_churn=False)
    assert "菜谱/剧情解说/游戏解说/电视旁白" in p
    assert "乱码字母串或数字循环串" in p
    assert "绝不展开作答" in p


def test_b_tier_answers_directly_without_judgment_cadence():
    """评审反馈：“先按大概率问…理解”被判为套话/揣测声明；B 档改为直接作答。"""
    p = _asr_prompt(high_churn=False)
    assert "不要输出“先按大概率问 X 理解”这类判定腔或揣测声明" in p
    assert "不要输出通用框架后再请面试官补充场景" in p


def test_job_description_feeds_prompt_without_becoming_experience_facts():
    """岗位 JD 只对齐方向：进 prompt（缓存友好的末尾位置），但不得成为经历依据。"""
    p = build_system_prompt(job_description="负责 Agent 平台建设，要求熟悉 RAG/LangGraph")
    assert "<job_description>" in p
    assert "负责 Agent 平台建设" in p
    # 关键边界：JD 里的技术不能变成「我做过」
    assert "不决定「你做过什么」" in p
    assert "不得声称在项目里用过" in p
    # 必须排在静态规则之后（DeepSeek 前缀缓存）
    assert p.index("<job_description>") > p.index("最终只输出面向面试官的可读答案")


def test_job_description_absent_means_no_section():
    p = build_system_prompt(job_description="   ")
    assert "<job_description>" not in p


def test_job_description_is_truncated_and_session_scoped():
    from core.session import Session

    s = Session()
    assert s.set_job_description("x" * 5000)
    assert len(s.job_description) == Session.MAX_JOB_DESCRIPTION
    # 清空 = 本场结束：JD 必须一起丢，不能带到下一场
    s.clear()
    assert s.job_description == ""
    assert s.snapshot()["job_description"] == ""


def test_job_description_is_reference_not_task_list():
    """JD 必须是「参考级」，不能变成必须逐条回应的任务书。

    2026-11-19 实测（服务器测试岗 JD + AI 应用开发简历）：JD 让岗位相关题明显变好
    （按知识口径把硬件接口验证讲全），但也让无关题答案变长 15~25%。规则里写死优先级
    题干 > 简历 > JD；篇幅不设锚（用户后来明确「字数多一点没事」），只要求多出来的
    字属于题目本身，而不是往岗位靠的总结段。
    """
    p = build_system_prompt(job_description="负责服务器兼容性测试、SPEC 性能测试，熟悉 PCIE/RAID")

    # 优先级写死在提示词里
    assert "题干要求什么就答什么 > 简历里真实做过的 > JD 里的岗位方向" in p
    # 不是任务清单
    assert "不是必须逐条回应的清单" in p
    # 不再设篇幅锚（用户 2026-11-19 明确「字数多一点没事」），但多出来的
    # 只能是题目本身的细节，不能是往岗位靠的总结段
    assert "篇幅长一点没关系" in p
    assert "不能是往岗位靠的段落或表态" in p
    # 不许主动把话题往 JD 上引
    assert "不要主动把话题引向 JD" in p
    # 冲突时以简历为准
    assert "JD 与简历冲突时一律以简历为准" in p
    # 最硬的一条边界：JD 描述的是岗位、不是你，不许转写成第一人称经历
    assert "描述的是「这个岗位想要什么样的人」，不是你" in p
    assert "不得转写成第一人称经历" in p
    # 挖简历型面试：整段只讲简历里写过的，不许往 JD 上靠
    # （用户观察：挖简历型面试官只挖简历、不看 JD，靠过去反而像背稿）
    assert "「挖简历」类问题" in p
    assert "整段回答只围绕简历里写过的内容组织" in p


def test_job_description_section_stays_near_prompt_tail():
    """JD 段必须排在静态规则之后：DeepSeek 前缀缓存只对稳定前缀生效。"""
    p = build_system_prompt(job_description="负责 Agent 平台建设，熟悉 RAG")
    jd_at = p.index("<job_description>")
    static_at = p.index("最终只输出面向面试官的可读答案")
    assert jd_at > static_at
