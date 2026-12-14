"""PDF layout guards for the employer report.

Full-system review PDF-01 (14 Dec 2026): the Improvement Plan used a
two-column CSS grid of cards. When the plan is long (every answer fell
short, so each gap card lists the training for many questions), the grid
falls across a page break and WeasyPrint 68 either raises inside its grid
pagination or never finishes - report generation hung the web worker. The
plan is laid out one card per row instead.
"""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

TEMPLATES = Path(settings.BASE_DIR) / "api/reports/templates/reports"


class ImprovementPlanLayoutTests(SimpleTestCase):
    def test_plan_cards_are_not_laid_out_in_a_css_grid(self):
        for name in ("employer_report.html", "employer_report_ar.html"):
            css = (TEMPLATES / name).read_text(encoding="utf-8")
            rule = re.search(r"\.plan-grid\s*\{([^}]*)\}", css)
            self.assertIsNotNone(rule, name)
            self.assertNotIn("grid", rule.group(1), f"{name}: .plan-grid must not be a CSS grid")
