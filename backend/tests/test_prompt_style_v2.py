"""answer_style_v2 提示词契约（2026-11-10 生成质量 v2）。

v2 改的是结构与深度，不是长度：
- 删除字数区间（让模型不再对着下沿提前收）
- 把「最后给一个坑就停」降级为素材，消除规则冲突
- 三套骨架轮换，禁止每题同一款
- 深度改为一条因果链，并列项 ≤2
- 题干问「学过吗/用过吗」时答案优先，不铺垫免责
"""

from __future__ import annotations

import pytest

from core.config import get_config
from services.llm import build_system_prompt


@pytest.fixture
def v2_cfg():
    cfg = get_config()
    old_style = getattr(cfg, "answer_style_v2", False)
    old_resume = cfg.resume_text
    cfg.answer_style_v2 = True
    cfg.resume_text = "示例大学 计算机技术 硕士；示例科技 AI 应用开发实习"
    try:
        yield cfg
    finally:
        cfg.answer_style_v2 = old_style
        cfg.resume_text = old_resume


def _p() -> str:
    return build_system_prompt(mode="asr_realtime")


def test_v2_drops_length_bands(v2_cfg):
    p = _p()
    assert "闲聊 20-80" not in p
    assert "220-450" not in p
    assert "350-650" not in p
    assert "450-850" not in p
    assert "篇幅不设上限" in p
    assert "每个字都有信息" in p
    assert "如果删掉这句话" in p


def test_v2_resolves_pit_tail_conflict(v2_cfg):
    p = _p()
    # 「最后给一个真会踩的坑就停」是 v1 的固定收尾规定，v2 必须去掉
    assert "真会踩的坑就停" not in p
    assert "骨架" in p


def test_v2_requires_causal_chain(v2_cfg):
    p = _p()
    assert "因果链" in p
    assert "代价" in p
    assert "同层并列项最多 3 条" in p


def test_v2_bans_oral_enumeration(v2_cfg):
    p = _p()
    assert "「第一/第二/第三」" in p
    # 「第一类/第一种」是同一套枚举的变体，一起禁
    assert "第一类" in p


def test_v2_identifier_rule_is_pronounceability_not_count(v2_cfg):
    """2026-11-10：用户指出「最多 3 个」是拿数量代理可念性，Spring Boot 题 14 个名字都该说。

    规则改为：能不能念出来才算数，个数不设上限。
    """
    p = _p()
    assert "配置项/API）最多 3 个" not in p
    assert "代码标识符（函数名/注解/配置项/API）最多" not in p
    assert "念不念得出来" in p
    # 「连续三个以上标识符」是与「按念不念得出来判断、不按个数」互相打架的计数条，
    # v2 已删除；这里断言它不再出现，防止以后又被加回来
    assert "连续三个以上标识符" not in p


def test_v2_answer_first_over_experience_hedge(v2_cfg):
    p = _p()
    assert "答案优先" in p
    # 「先如实说用到哪一层」会让答案变成免责长句，v2 已移除
    assert "先如实说用到哪一层" not in p


def test_v2_self_intro_uses_resume_facts(v2_cfg):
    p = _p()
    assert "自我介绍/背景类" in p
    assert "<resume_context>" in p
    assert "示例大学" in p  # 简历真的进去了


def test_v2_chitchat_band_only_for_ack(v2_cfg):
    p = _p()
    # 纯应答档收窄，避免把「自我介绍」当闲聊压成一两句
    assert "纯应答/确认类" in p
    assert "闲聊/背景/确认类" not in p


def test_switch_off_restores_v1(v2_cfg):
    cfg = get_config()
    cfg.answer_style_v2 = False
    p = _p()
    assert "每个字都有信息" not in p
    assert "闲聊 20-80" in p


# ---------------------------------------------------------------------------
# 简历未覆盖时的编造防线（2026-11-18 下午真实面试暴露）
# ---------------------------------------------------------------------------

def test_resume_prompt_forbids_inventing_examples_for_uncovered_topics(v2_cfg):
    """简历没写的经历，不许为了圆场补一个例子。

    真实事件：面试官问「你做过硬件的开发没有」，简历里连「硬件」两个字都没有，
    唯一线索是课程名「移动应用开发 98 分」。答案冒出一句「本科做过一点单片机
    实验」，下一问「能具体讲一个吗」就展开成「单片机采集温湿度 + 串口帧校验」，
    再下一问又补出「pyserial + tkinter + 后台线程」。三轮编出一个可被追问的假项目。
    """
    p = _p()
    # 防编造的核心约束还在：不能为了圆场虚构例子
    assert "不得为了圆场虚构课程作业" in p
    # 但缺经历时不再让模型主动免责——改成用知识口径把题答完整
    assert "绝对不要声明自己缺经验" in p
    assert "只能说到概念层面" in p
    # 旧措辞「我按一般做法讲」等于给编造许可，不能留
    assert "我按一般" not in p


def test_resume_prompt_warns_against_expanding_course_names(v2_cfg):
    """课程名不能被扩写成具体作品/实验器材。

    「移动应用开发」是硕士课程成绩，跟单片机没有关系；模型却把它当硬件线索。
    """
    p = _p()
    assert "不得把简历里的课程名" in p
    assert "具体作品、实验器材" in p
