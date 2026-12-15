"""What counts as a genuine human-review trigger on a report.

Manager decision HR-01 (15 Dec 2026): a failed required point, a critical
failure or a competency gap is an ordinary scoring outcome. It is reported
with the result (Identified Gaps, Improvement Plan, risk indicators) and is
never a reason for a person to review it. Human review is kept for scheduled
evaluations and for exceptional cases where a genuine technical or data
problem needs a person: an answer whose translation failed, or an assessment
item for which no usable answer was captured. The AI's own notes on an
answer (the "transcript_issue" notes, which in practice describe answer
quality, e.g. "off-topic" or "lacks detail") and low-confidence
interpretations stay visible as information only.

Used by both the Candidate Comparison and the dashboard Requires Attention
queue so they always agree.
"""

TECHNICAL_TRIGGER_FLAG_TYPES = ("translation_issue", "incomplete_response")

# Kept for callers that still name the gap flag; a gap is not a trigger.
GAP_ONLY_FLAG_TYPES = {"below_threshold_competency"}


def review_flags(flags):
    """The report's human-review flags that ask for review."""
    return [
        flag for flag in (flags or [])
        if isinstance(flag, dict) and flag.get("requires_review", True)
    ]


def technical_flags(flags):
    """The flags that are a genuine technical or data-related review trigger."""
    return [flag for flag in review_flags(flags) if flag.get("flag_type") in TECHNICAL_TRIGGER_FLAG_TYPES]


def has_technical_trigger(flags):
    return bool(technical_flags(flags))


def is_gap_only(flags):
    """True when a report recorded review flags and none of them is a
    genuine trigger (kept under its old name for existing callers)."""
    flags = review_flags(flags)
    return bool(flags) and not technical_flags(flags)
