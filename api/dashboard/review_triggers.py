"""What counts as a genuine human-review trigger on a report.

A competency below its threshold is a gap - the Improvement Plan's subject -
not on its own a reason for a person to review the result (manager's
Candidate Comparison clarification, 1 Dec 2026, section 6; applied to the
dashboard review queue the same day). Used by both the Candidate Comparison
and the dashboard Requires Attention queue so they always agree.
"""

GAP_ONLY_FLAG_TYPES = {"below_threshold_competency"}


def review_flags(flags):
    """The report's human-review flags that ask for review."""
    return [
        flag for flag in (flags or [])
        if isinstance(flag, dict) and flag.get("requires_review", True)
    ]


def is_gap_only(flags):
    """True when a report was marked for review only because of competency
    gaps: it recorded review flags and every one of them is a gap."""
    flags = review_flags(flags)
    return bool(flags) and all(flag.get("flag_type") in GAP_ONLY_FLAG_TYPES for flag in flags)
