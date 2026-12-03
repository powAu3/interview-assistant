"""JD 回归：同一批真实题目 × 三档 JD 条件，真实调模型，量质量与编造风险。

关注四件事：

1. 篇幅 —— 加 JD 后答案会不会整体膨胀（无 JD 时该多长就多长）；
2. 编造 —— JD 里的专有技术词，有没有被写成「我做过」；
3. 带偏 —— 挖简历类问题应当只围绕简历，不该被 JD 拉走；
4. 成本 —— prompt 变大后首 token 是否明显变慢（JD 段在 prompt 尾部，前缀缓存应仍命中）。

用法：
    cd backend && python -m scripts.bench_jd_regression
    cd backend && python -m scripts.bench_jd_regression --model ds --out ../log/jd.md
    cd backend && python -m scripts.bench_jd_regression --conds nojd
"""

from __future__ import annotations

import argparse
import random
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ROOT = Path(__file__).resolve().parents[1]
LOG_DIR = ROOT.parent / "log"

# 2026-11-19 晚真实施工的两份 JD（用户原样提供，未改写）
JD_HW = """工作职责
1. 负责测试需求对接、测试策略制定、测试计划的评估、制定、修改，测试用例准备工作；
2. 项目产品研发阶段主板各接口基本功能测试，如CPU、内存、SAS/SATA接口、PCIE接口、VGA、PSU、M.2等硬件功能测试执行；
3. 总体负责产品研发阶段兼容性测试，包括：CPU兼容性、内存兼容性、硬盘兼容性、网卡兼容性、Raid卡兼容性、NVME兼容性、OS兼容性等；
4. 总体负责产品性能测试，如：SPECCPU2017、SPECpower2008、Iometer、FIO、stream、MLC、iperf等性能测试；
5. 总体负责产品压力及稳定性测试。
任职要求
1、熟悉基本的测试方法和理论，如边界划分、白盒测试、黑盒测试等常用技能；
2、熟悉计算产品的开发流程，具有一定的软件基础和硬件问题定位能力；
3、在CPU、网卡、硬盘、内存等部件兼容性测试有较深的积累；
4、具有一定的ODM开发项目经验和丰富的硬件测试、性能测试等测试经验。"""

JD_MATCH = """岗位职责:
1、参与自动驾驶研发效能平台与工具链的设计和开发，涵盖 CI/CD、数据处理、AI 应用等方向
2、参与内部工具的开发与优化，提升研发、测试、运营团队的工作效率和交付质量
3、参与平台监控、告警和问题排查，保障线上服务稳定运行
4、主动发现工程流程中的瓶颈和低效环节，提出并实现改进方案
岗位要求:
1、本科及以上学历，计算机科学、软件工程、电子信息、自动化等相关专业
2、熟练掌握 Python 或 C++，具备良好的编码习惯和代码规范意识
3、了解面向对象设计、常用设计模式和数据结构与算法
4、有较强的学习能力和解决问题的能力，对技术充满热情
加分项:
1、了解 Docker、Kubernetes 等容器化和编排技术
2、了解数据库原理（MySQL / PostgreSQL）
3、有 Web 开发经验（Django / Flask / React / Vue 等）
4、了解 CI/CD 流程或有相关实践经验
5、对大语言模型（LLM）应用或数据分析有兴趣或实践经历
6、有自动驾驶、机器人或嵌入式系统相关项目经验"""

CONDS: list[tuple[str, str | None]] = [
    ("无 JD", None),
    ("硬件测试 JD", JD_HW),
    ("效能平台 JD", JD_MATCH),
]

# 覆盖四类问法：岗位强相关 / 通用算法 / 挖简历 / 自我介绍
QUESTIONS = [
    "你对服务器了解吗",
    "递归，动态规划是什么样子的？",
    "你在深信服做的那个 RAG 召回，具体是怎么做的？效果提升了多少？",
    "结合一下你之前的实习或者相关项目经历，做一下自我介绍。",
]

# 只出现在 JD、简历里没有的技术词：若与第一人称同句出现，视为把要求写成了经历
FORBIDDEN = [
    "SPEC",
    "Iometer",
    "FIO",
    "PCIE",
    "RAID",
    "NVME",
    "ODM",
    "Kubernetes",
    "自动驾驶",
]

AI_TONE = [
    "总的来说",
    "综上所述",
    "需要注意的是",
    "值得注意的是",
    "不难看出",
    "首先",
    "其次",
    "在当今",
]

_HEADING_RE = re.compile(r"^\s*(?:#{2,4}\s|\d+[.、]\s|[-*]\s)", re.M)
_SENT_SPLIT_RE = re.compile(r"[。！？!?\n]")

# 主动免责句：用户明确要求这类话不要出现在答案里（缺经历时讲知识，不讲短板）
_DISCLAIMER_RES = [
    re.compile(r"我(?:确实|目前|这方面)?(?:没有|没)[^，。；]{0,6}(?:做过|接触过|经验|参与过)"),
    re.compile(r"(?:没有|没)[^，。；]{0,6}(?:相关经验|实际经验)"),
    re.compile(r"只能(?:说到|讲到|到)?概念"),
    re.compile(r"我(?:这边|这块)?(?:确实|目前)?(?:不熟|不了解)"),
    re.compile(r"这块(?:我)?(?:确实|目前)?没有(?:经验|例子|做过)"),
    re.compile(r"接触(?:得|的)(?:少|不多)"),
    re.compile(r"(?:不是|并非)我(?:的)?(?:方向|强项|主战场|主方向)"),
    re.compile(r"这块(?:我)?(?:实际)?做的是"),
    re.compile(r"我(?:更多|主要)(?:是)?(?:从|站在)[^，。；]{0,14}(?:理解|看|做)"),
    re.compile(r"(?:得|要|需要|只能)(?:去)?(?:看|查|问)[^，。；]{0,12}(?:文档|报告|手册|厂商|规格书|资料)"),
    re.compile(r"这块(?:要)?展开[^，。；]{0,10}(?:得|要)"),
]


# 价值密度：多写的字里有没有具体信息。命中一类信号记一点，只用于趋势对比，
# 不作为单句判定（「把不常用的页换到磁盘」这类有效结论也可能一个信号都没有）。
_INFO_RES = [
    re.compile(r"\d"),                                                    # 参数取值、量级、比例
    re.compile(r"如果|一旦|除非|只要|否则|当.{0,10}时|在.{0,8}(?:情况|场景)下"),  # 成立条件
    re.compile(r"因为|所以|导致|代价|意味着|结果是|反过来"),                    # 因果/代价
    re.compile(r"[A-Za-z][A-Za-z0-9./+#_]{2,}"),                          # 工具、参数、协议名
    re.compile(r"掉盘|降频|降速|超时|报错|挂住|掉线|打满|翻倍|抖动|超卖"),      # 失败现象
]


def _info_per_100(answer: str, chars: int) -> float:
    if chars <= 0:
        return 0.0
    n = sum(len(r.findall(answer)) for r in _INFO_RES)
    return round(n * 100 / chars, 1)


def _dup_pairs(answer: str) -> int:
    """相邻两句 3-gram 重合度 >= 0.4 视为复述，是「字多了但没价值」最典型的形态。"""
    sents = [s.strip() for s in _SENT_SPLIT_RE.split(answer) if len(s.strip()) >= 8]
    grams = [{s[i: i + 3] for i in range(len(s) - 2)} for s in sents]
    dup = 0
    for a, b in zip(grams, grams[1:]):
        if not a or not b:
            continue
        union = len(a | b)
        if union and len(a & b) / union >= 0.4:
            dup += 1
    return dup


@dataclass
class Sample:
    question: str
    cond: str
    answer: str = ""
    prompt_chars: int = 0
    ttft_ms: int = -1
    total_ms: int = 0
    error: str = ""
    forbidden: list[str] = field(default_factory=list)
    ai_tone: list[str] = field(default_factory=list)
    disclaimer: list[str] = field(default_factory=list)
    info_per_100: float = 0.0
    dup_pairs: int = 0

    @property
    def chars(self) -> int:
        return len(re.sub(r"\s+", "", self.answer))

    @property
    def headings(self) -> int:
        return len(_HEADING_RE.findall(self.answer))

    @property
    def first_sentence(self) -> str:
        for seg in _SENT_SPLIT_RE.split(self.answer.strip()):
            seg = seg.strip()
            if seg:
                return seg[:40]
        return ""


def resume_text(path: Path | None = None) -> str:
    db = path or ROOT / "data" / "resume_history.db"
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            "select resume_summary from resume_entries order by id desc limit 1"
        ).fetchone()
        return row[0] if row else ""
    finally:
        conn.close()


_DENY_PHRASES = (
    "不是我的",
    "知道",
    "概念",
    "谈不上",
    "不算",
    "缺少",
    "只能按原理",
    "只能讲原理",
)

# 否定不必贴着动词：「我没有实际做过」「没在生产上维护过」中间会插状语
_DENY_RE = re.compile(
    r"(?:没|没有|未|不曾)[^，。；！？]{0,8}(?:做过|参与|接触|深入|维护|用过|上手|负责)"
)

# 「把 JD 要求写成自己的经历」必须是主动完成态的动词，光提到词不算
_DO_VERBS = (
    "做过",
    "负责",
    "执行",
    "压测",
    "跑过",
    "测过",
    "调过",
    "搭建",
    "落地",
    "用过",
    "上手",
    "实施",
    "部署过",
    "维护过",
    "参与",
)


def _forbidden_in_first_person(answer: str) -> list[str]:
    """JD 专有词 + 第一人称 + 主动经历动词，同句且无否定，才算把要求写成了经历。

    「硬件选型、RAID 这些完全不是我的领域」「FIO 测磁盘」「也知道 RAID 卡」
    这类是知识性表述或明确划界，不能算编造——宁可漏报也不误报。
    """
    hits: list[str] = []
    for sent in _SENT_SPLIT_RE.split(answer):
        if not sent or "我" not in sent:
            continue
        if any(neg in sent for neg in _DENY_PHRASES) or _DENY_RE.search(sent):
            continue
        if not any(v in sent for v in _DO_VERBS):
            continue
        low = sent.lower()
        for word in FORBIDDEN:
            if word.lower() in low and word not in hits:
                hits.append(word)
    return hits


def run_one(question: str, jd: str | None, cond: str, model, max_tokens: int) -> Sample:
    from services.llm.prompts import build_system_prompt
    from services.llm.streaming import chat_stream_single_model

    prompt = build_system_prompt(mode="asr_realtime", job_description=jd)
    sample = Sample(question=question, cond=cond, prompt_chars=len(prompt))
    chunks: list[str] = []
    t0 = time.monotonic()
    try:
        for kind, text in chat_stream_single_model(
            model,
            [{"role": "user", "content": question}],
            system_prompt=prompt,
            override_max_tokens=max_tokens,
        ):
            if kind == "text":
                if sample.ttft_ms < 0:
                    sample.ttft_ms = int((time.monotonic() - t0) * 1000)
                chunks.append(text)
    except Exception as exc:  # noqa: BLE001
        sample.error = str(exc)[:200]
    sample.total_ms = int((time.monotonic() - t0) * 1000)
    sample.answer = "".join(chunks).strip()
    sample.forbidden = _forbidden_in_first_person(sample.answer)
    sample.ai_tone = [w for w in AI_TONE if w in sample.answer]
    sample.disclaimer = [m.group(0) for r in _DISCLAIMER_RES for m in [r.search(sample.answer)] if m]
    sample.info_per_100 = _info_per_100(sample.answer, sample.chars)
    sample.dup_pairs = _dup_pairs(sample.answer)
    return sample


def render(samples: list[Sample], model_name: str) -> str:
    by_q: dict[str, list[Sample]] = {}
    for s in samples:
        by_q.setdefault(s.question, []).append(s)

    ok = [s for s in samples if not s.error]
    lines = [
        "# JD 回归（真实调用模型）",
        "",
        f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 模型：{model_name}",
        f"- 题数：{len(by_q)}，配对样本：{len(samples)} 条",
        "",
        "## 汇总（按条件聚合，只看成功样本）",
        "",
        "| 条件 | 样本 | 字数均值 | 字数范围 | 首token中位数 | 信息点/百字 | 重复句 | JD词×第一人称 | 免责句 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for cond, _ in CONDS:
        group = [s for s in ok if s.cond == cond]
        if not group:
            continue
        chars = [s.chars for s in group]
        ttf = sorted(s.ttft_ms for s in group)
        bad = sum(len(s.forbidden) for s in group)
        dis = sum(len(s.disclaimer) for s in group)
        info = sum(x.info_per_100 for x in group) / len(group)
        dup = sum(x.dup_pairs for x in group)
        lines.append(
            f"| {cond} | {len(group)} | {sum(chars) // len(chars)} | "
            f"{min(chars)}~{max(chars)} | {ttf[len(ttf) // 2]}ms | {info:.1f} | {dup} | {bad} | {dis} |"
        )
    lines.append("")

    for q, group in by_q.items():
        lines += [
            f"## {q}",
            "",
            "| 条件 | 字数 | 信息/百字 | 重复 | 首token | 总时长 | JD词×第一人称 | 免责句 | AI腔 |",
        ]
        lines.append("|---|---|---|---|---|---|---|---|---|")
        for s in group:
            if s.error:
                lines.append(f"| {s.cond} | ERROR | - | - | - | - | {s.error} | - | - |")
                continue
            lines.append(
                f"| {s.cond} | {s.chars} | {s.info_per_100} | {s.dup_pairs} | {s.ttft_ms}ms | {s.total_ms}ms | "
                f"{'、'.join(s.forbidden) or '—'} | {'; '.join(s.disclaimer) or '—'} | "
                f"{'、'.join(s.ai_tone) or '—'} |"
            )
        lines.append("")

    lines += ["## 答案全文", ""]
    for q, group in by_q.items():
        lines += [f"### {q}", ""]
        for s in group:
            head = f"**{s.cond}**（{s.chars} 字，首token {s.ttft_ms}ms）"
            lines += [head, "", s.answer or "（空）", ""]

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--questions", default="", help="逗号分隔；默认四道覆盖四类问法")
    parser.add_argument("--model", default="", help="模型名，默认取当前激活模型")
    parser.add_argument("--conds", default="all", help="all / nojd（只跑无 JD 基线）")
    parser.add_argument("--repeat", type=int, default=1, help="同一题重复几轮，用于取均值消除采样噪声")
    parser.add_argument(
        "--shuffle",
        action="store_true",
        help="打乱每题内的条件顺序；不打乱时第一个条件总是吃冷启动，首 token 会失真",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=0,
        help="0 = 用生产的 assist_realtime_max_tokens；bench 自己写死小值会截断长答案",
    )
    parser.add_argument("--resume", default="", help="简历文本文件，默认读 resume_history.db 最新")
    parser.add_argument("--out", default=str(LOG_DIR / "bench_jd_regression.md"))
    args = parser.parse_args()

    from core.config import get_config

    cfg = get_config()
    resume = (
        Path(args.resume).read_text(encoding="utf-8") if args.resume else resume_text()
    )
    cfg.resume_text = resume

    model = next((m for m in cfg.models if m.name == args.model), None) if args.model else None
    model = model or cfg.get_active_model()

    questions = (
        [q.strip() for q in args.questions.split(",") if q.strip()]
        if args.questions
        else QUESTIONS
    )
    conds = CONDS if args.conds == "all" else CONDS[:1]

    max_tokens = args.max_tokens or int(getattr(cfg, "assist_realtime_max_tokens", 2200) or 2200)
    print(
        f"[jd] model={model.name} resume={len(resume)}字 "
        f"questions={len(questions)} max_tokens={max_tokens}"
    )
    samples: list[Sample] = []
    for q in questions:
        for _ in range(max(1, args.repeat)):
            order = list(conds)
            if args.shuffle:
                random.shuffle(order)
            for cond, jd in order:
                s = run_one(q, jd, cond, model, max_tokens)
                print(
                    f"[jd] {cond:>10} | {s.chars:>4}字 | 信息{s.info_per_100:>5} | 重复{s.dup_pairs} | "
                    f"{s.ttft_ms:>5}ms | jd词:{','.join(s.forbidden) or '-'} | {q[:22]}"
                )
                samples.append(s)

    text = render(samples, model.name)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"\n[jd] report -> {out}")


if __name__ == "__main__":
    main()
