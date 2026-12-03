"""量化 system prompt 各部分字符占比，定位 TTFT 的输入侧成本。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.llm import prompts as P  # noqa: E402


def main() -> None:
    full = P.build_system_prompt()
    print(f"full system prompt: {len(full)} chars")
    parts = {
        "_SPOKEN_OUTPUT_CONTRACT": P._SPOKEN_OUTPUT_CONTRACT,
        "_ANTI_AI_CLICHE": P._ANTI_AI_CLICHE,
        "_DEPTH_RULES": P._DEPTH_RULES,
        "_FIRST_SENTENCE_CONSTRAINT": P._FIRST_SENTENCE_CONSTRAINT,
        "_FOLLOWUP_COHERENCE": P._FOLLOWUP_COHERENCE,
        "_FEWSHOT_ASR": P._FEWSHOT_ASR,
        "_FEWSHOT_ASR_HIGH_CHURN": P._FEWSHOT_ASR_HIGH_CHURN,
        "_RESUME_TWO_MODE_RULE": P._RESUME_TWO_MODE_RULE,
        "_FIRST_PERSON_RULE": P._FIRST_PERSON_RULE,
        "_PROJECT_GROUNDING_RULE": P._PROJECT_GROUNDING_RULE,
    }
    for name, text in parts.items():
        print(f"{name}: {len(text or '')} chars")
    cfg = P.get_config()
    resume = getattr(cfg, "resume_text", "") or ""
    print(f"resume_text: {len(resume)} chars")
    body = P._asr_realtime_prompt_body(cfg.language, cfg.language.lower())
    print(f"asr body: {len(body)} chars")
    prefix = P._base_prompt_prefix(
        cfg.position, cfg.language, P._resume_reference_section(resume), "", output_contract=""
    )
    print(f"prefix(with resume): {len(prefix)} chars")
    # 粗估 token：中文约 1 字 ≈ 0.7 token，英文按 4 char/token 混算
    print(f"approx tokens: {int(len(full) * 0.75)}")


if __name__ == "__main__":
    main()
