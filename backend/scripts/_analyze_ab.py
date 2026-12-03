"""汇总 ab_answer_style 的输出产物（逐题字数 / 标题数 / 套话）。

单独写成文件而不是内联脚本：内联 heredoc 里的反斜杠会被 shell 环境改写
（`\\d` 被替换成 `/d`），正则静默匹配不到东西。
"""

from __future__ import annotations

import argparse
import re
import statistics
from pathlib import Path

SECTION_RE = re.compile(r"^## (\d+)\. \[(\d\d:\d\d:\d\d)\] (.+)$")
BASE_RE = re.compile(r"^\*\*baseline\*\*（(\d+) 字 / (\d+) 标题 / 套话 (\d+)")
NEW_RE = re.compile(r"^\*\*new\*\*（(\d+) 字 / (\d+) 标题 / 套话 (\d+)")


def parse(paths: list[Path]) -> list[dict]:
    rows: list[dict] = []
    for f in paths:
        cur = None
        for line in f.read_text(encoding="utf-8").splitlines():
            m = SECTION_RE.match(line)
            if m:
                if cur:
                    rows.append(cur)
                cur = {
                    "t": m.group(2),
                    "q": m.group(3).strip(),
                    "old_c": None,
                    "new_c": None,
                    "old_h": None,
                    "new_h": None,
                    "src": f.name,
                }
                continue
            if cur is None:
                continue
            b = BASE_RE.match(line)
            if b:
                cur["old_c"], cur["old_h"] = int(b.group(1)), int(b.group(2))
                continue
            n = NEW_RE.match(line)
            if n:
                cur["new_c"], cur["new_h"] = int(n.group(1)), int(n.group(2))
        if cur:
            rows.append(cur)
    return rows


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("paths", nargs="+")
    ap.add_argument("--show", action="store_true", help="逐题打印")
    args = ap.parse_args()
    rows = parse([Path(p) for p in args.paths])
    print(f"总题数 {len(rows)}")
    if args.show:
        print("%-9s %-44s %5s %5s %4s %4s" % ("时间", "题目", "旧字", "新字", "旧#", "新#"))
        for r in rows:
            print(
                "%-9s %-44s %5s %5s %4s %4s"
                % (r["t"], r["q"][:42], r["old_c"], r["new_c"], r["old_h"], r["new_h"])
            )
    olds = [r["old_c"] for r in rows if r["old_c"]]
    news = [r["new_c"] for r in rows if r["new_c"]]
    oh = [r["old_h"] for r in rows if r["old_h"] is not None]
    nh = [r["new_h"] for r in rows if r["new_h"] is not None]
    if not olds or not news:
        print("没有解析到 baseline/new 字数，检查产物格式")
        return
    print(
        "\n字数 均值 %.1f -> %.1f | 中位 %d -> %d | 标题 均值 %.2f -> %.2f"
        % (
            statistics.mean(olds),
            statistics.mean(news),
            statistics.median(olds),
            statistics.median(news),
            statistics.mean(oh) if oh else 0,
            statistics.mean(nh) if nh else 0,
        )
    )
    print("新答案分布 min=%d max=%d ；旧答案 max=%d" % (min(news), max(news), max(olds)))
    over = [r for r in rows if r["new_c"] and r["new_c"] > 600]
    print("新答案超 600 字上限的题数 %d" % len(over))
    for r in over:
        print("   ", r["t"], r["new_c"], r["q"][:40])
    with_h = [r for r in rows if r["new_h"]]
    print("新答案仍带小标题的题数 %d" % len(with_h))
    for r in with_h:
        print("   ", r["t"], r["new_h"], r["q"][:40])


if __name__ == "__main__":
    main()
