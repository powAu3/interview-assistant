"""用真实面试日志里的「已成题句子」回归新判定，量化漏题率变化。

旧口径（本次改动前）：
    closed    = 有终止标点 + (_STRICT_QUESTION_RE 或 _TAIL_QUESTION_RE)
    兜底成题  = incomplete 且 looks_like_question_tail 只看末句的上面两个正则
新口径：额外认 祈使式 / A还是B / 英文题，并加了陈述句否决。

用法：cd backend && python -m scripts.eval_question_closure
"""

from __future__ import annotations

import argparse
import re
from collections import Counter
from pathlib import Path

from services.stt.text_utils import (
    _STRICT_QUESTION_RE,
    _TAIL_QUESTION_RE,
    looks_like_question_tail,
    normalize_transcription_for_analysis,
    question_closure,
)

LOG_DIR = Path(__file__).resolve().parents[2] / "log"
QUESTION_RE = re.compile(
    r"ASR_QUESTION turn=[0-9]+ utterances=[0-9]+ churn=[A-Za-z]+"
    r"(?: statement=[A-Za-z]+)?"
    r" text='(.*)'\s*$"
)
CLAUSE_RE = re.compile(r"[。!！?？;；…]")


def _old_tail(text: str) -> bool:
    """改动前的末句判定，只作为对照基线。"""
    raw = (text or "").strip()
    if not raw:
        return False
    if ("？" in raw) or ("?" in raw):
        return True
    normalized = normalize_transcription_for_analysis(raw)
    if not normalized:
        return False
    clauses = [c.strip() for c in CLAUSE_RE.split(normalized) if c.strip()]
    if not clauses:
        return False
    tail = clauses[-1]
    if len(tail) < 6 and len(clauses) > 1:
        tail = clauses[-2] + tail
    return bool(_STRICT_QUESTION_RE.search(tail)) or bool(_TAIL_QUESTION_RE.search(tail))


def _collect(pattern: str) -> list[str]:
    texts: list[str] = []
    for f in sorted(LOG_DIR.glob("interview.log*")):
        if not re.search(pattern, f.name):
            continue
        for line in f.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = QUESTION_RE.search(line)
            if m:
                texts.append(m.group(1))
    return list(dict.fromkeys(texts))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", default="2026-11-(04|08|09)")
    args = ap.parse_args()
    texts = _collect(args.days)
    print(f"真实已成题句子（去重）: {len(texts)}")

    old_lost = [t for t in texts if question_closure(t)[0] == "incomplete" and not _old_tail(t)]
    new_lost = [t for t in texts if question_closure(t)[0] == "incomplete" and not looks_like_question_tail(t)]
    new_stmt = [t for t in texts if question_closure(t)[0] == "statement"]
    dist = Counter(question_closure(t)[0] for t in texts)

    print("新判定分布:", dict(dist))
    print("旧口径兜底丢: %d (%.1f%%)" % (len(old_lost), 100 * len(old_lost) / len(texts)))
    print("新口径兜底丢: %d (%.1f%%)" % (len(new_lost), 100 * len(new_lost) / len(texts)))
    print("新口径被判陈述（等于静默丢）: %d" % len(new_stmt))
    recovered = [t for t in old_lost if t not in new_lost]
    print("\n修好后救回来的 %d 条:" % len(recovered))
    for t in recovered:
        print("  +", t[:72])
    print("\n仍然会丢的 %d 条（多为 ASR 垃圾/截断半句/面试官铺垫）:" % len(new_lost))
    for t in new_lost:
        print("  -", t[:72])


if __name__ == "__main__":
    main()
