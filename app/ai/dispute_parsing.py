"""Parsing the grader's answer to a disputed grade.

The model never lowers a grade and never sets one: a "raise" counts only when
its score, on the stage's own ladder, is higher than the current one. A "raise"
without one is unreadable: its answer tells the student the grading was wrong,
so it cannot be shown above a grade that stays.
"""

import logging
from typing import Optional

from ..models import DISPUTE_ANSWER_MAX, DisputeResult
from .factory import AIProviderError
from .messages import AUX_UNREADABLE_MESSAGE
from .parsing import normalize_omj_score
from .private_parsing import _load, _text

logger = logging.getLogger(__name__)

DISPUTE_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {
            "type": "string",
            "enum": ["keep", "raise"],
            "description": "keep: the grade stays; raise: the previous grading made a concrete mistake",
        },
        "score": {
            "type": "integer",
            "description": "The score the work deserves under the criteria",
        },
        "answer": {
            "type": "string",
            "description": "Answer to the student in Polish, 2-5 sentences, math in $LaTeX$",
        },
    },
    "required": ["verdict", "score", "answer"],
}


def parse_dispute_response(text: str, etap: str, current_score: int, meta: Optional[dict] = None) -> DisputeResult:
    """Validated answer; AIProviderError when there is nothing to show the student.

    ``meta`` (usage and cost) goes on either: an unusable answer was paid for too.
    """
    try:
        result = _parse(text, etap, current_score)
    except AIProviderError as e:
        e.usage_meta = meta
        raise
    result.meta = meta or {}
    return result


def _parse(text: str, etap: str, current_score: int) -> DisputeResult:
    data = _load(text)
    answer = _text(data.get("answer"), DISPUTE_ANSWER_MAX) if data else ""
    if not answer:
        logger.warning(f"Unreadable dispute response ({len(text or '')} chars)")
        raise AIProviderError(AUX_UNREADABLE_MESSAGE)
    if data.get("verdict") == "raise":
        score = data.get("score")
        if isinstance(score, int) and not isinstance(score, bool):
            score = normalize_omj_score(score, etap)
            if score > current_score:
                return DisputeResult(raises=True, score=score, answer=answer)
        logger.warning("Dispute raise without a higher score")
        raise AIProviderError(AUX_UNREADABLE_MESSAGE)
    return DisputeResult(answer=answer)
