"""A scripted provider for tests and offline demos (LLM_MOCK=1).

It answers the map step by quoting the first sentences of the excerpt it was given, so the
grounding checks pass for real, and the reduce step by citing the notes it was given.
"""

from __future__ import annotations

import json
import re
from typing import Any

from concall.summarize.llm.breaker import Target
from concall.summarize.llm.provider import RawResult


def _point(note_id: str) -> dict[str, Any]:
    return {"text": "Management discussed the quarter.", "evidence": [note_id]}


def _sentences(text: str) -> list[str]:
    body = re.sub(r"^[^:\n]{1,80}:\s*", "", text, flags=re.MULTILINE)
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", body) if len(s.split()) >= 8]


class MockProvider:
    async def generate(
        self,
        target: Target,
        *,
        system: str,
        prompt: str,
        json_schema: dict[str, Any],
        max_output_tokens: int,
        temperature: float,
        timeout: float,
        thinking: str | None = None,
    ) -> RawResult:
        if "<transcript_excerpt>" in prompt:
            excerpt = prompt.split("<transcript_excerpt>", 1)[1].split("</transcript_excerpt>", 1)[
                0
            ]
            sentences = _sentences(excerpt)[:4]
            payload: dict[str, Any] = {
                "facts": [
                    {"category": "commentary", "statement": s[:200], "quote": s} for s in sentences
                ],
                "qa": [],
                "tone": [
                    {
                        "polarity": 1,
                        "observation": "Management sounded steady.",
                        "quote": sentences[0],
                    }
                ]
                if sentences
                else [],
            }
        else:
            ids = re.findall(r"^(F\d+) \|", prompt, flags=re.MULTILINE)
            tone_ids = re.findall(r"^(T\d+) \|", prompt, flags=re.MULTILINE)
            payload = {
                "tldr": [_point(i) for i in ids[:3]],
                "management_commentary": [_point(i) for i in ids[3:6]],
                "guidance": [],
                "segment_performance": [],
                "key_metrics": [],
                "notable_qa": [],
                "risks": [],
                "tone": {
                    "score": 1,
                    "label": "confident",
                    "rationale": "Steady delivery.",
                    "evidence": tone_ids[:1] or ids[:1],
                },
            }
        return RawResult(text=json.dumps(payload), tokens_in=len(prompt) // 4, tokens_out=200)
