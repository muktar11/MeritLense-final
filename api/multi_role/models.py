"""Multi-Role Suitability Assessment (management approval, 8 Dec 2026,
Option D).

A parent record over 2-4 ordinary Screening sessions, one per selected role.
Each session is created through the standard InterviewSessionService path:
its own configuration, question-bank version, approved Screening allocation,
scoring, readiness, report and training plan, and one Assessment Slot
reserved/consumed/released by the existing entitlement mechanism. The parent
only groups the sessions, runs them in order on one candidate link and builds
the side-by-side view. Screening never issues a certificate, so neither does
a Multi-Role assessment.
"""
from django.db import models

from api.core.models import TimeStampedModel


class MultiRoleAssessment(TimeStampedModel):
    MIN_ROLES = 2
    MAX_ROLES = 4

    STATUS_ACTIVE = "ACTIVE"
    STATUS_CANCELLED = "CANCELLED"
    STATUS_CHOICES = [(STATUS_ACTIVE, "Active"), (STATUS_CANCELLED, "Cancelled")]

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="multi_role_assessments",
    )
    organization = models.ForeignKey(
        "accounts.Company", on_delete=models.CASCADE, related_name="multi_role_assessments",
        null=True, blank=True,
    )
    created_by = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, related_name="created_multi_role_assessments",
    )
    # Question-set language (EN/AR) of every role session, and the language
    # the candidate answers in (as in Create Assessment).
    language = models.CharField(max_length=2, default="EN")
    answer_language = models.CharField(max_length=3, blank=True, default="")
    # Lifecycle of the parent only; each role's progress is its session's.
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_ACTIVE)
    overlap_register_version = models.CharField(max_length=40, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(blank=True)

    class Meta:
        verbose_name = "Multi-Role Suitability Assessment"
        verbose_name_plural = "Multi-Role Suitability Assessments"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["organization", "-created_at"]),
            models.Index(fields=["created_by", "-created_at"]),
            models.Index(fields=["candidate", "-created_at"]),
        ]

    def __str__(self):
        roles = ", ".join(self.roles.order_by("position").values_list("role_code", flat=True))
        return f"Multi-Role {self.public_id} ({roles})"


class MultiRoleAssessmentRole(TimeStampedModel):
    assessment = models.ForeignKey(MultiRoleAssessment, on_delete=models.CASCADE, related_name="roles")
    session = models.OneToOneField(
        "interview_sessions.InterviewSession", on_delete=models.PROTECT, related_name="multi_role_entry",
    )
    role_code = models.CharField(max_length=100)
    role_name = models.CharField(max_length=100, blank=True)
    position = models.PositiveSmallIntegerField()
    # Overlap register outcome for this role's draw (see
    # scripts/multi_role/build_overlap_register.py): codes steered away from,
    # and codes kept because their competency had no alternative.
    overlap_avoided_codes = models.JSONField(default=list, blank=True)
    overlap_kept_codes = models.JSONField(default=list, blank=True)

    class Meta:
        verbose_name = "Multi-Role assessment role"
        verbose_name_plural = "Multi-Role assessment roles"
        ordering = ["assessment", "position"]
        constraints = [
            models.UniqueConstraint(fields=["assessment", "position"], name="unique_multi_role_position"),
            models.UniqueConstraint(fields=["assessment", "role_code"], name="unique_multi_role_role"),
        ]

    def __str__(self):
        return f"{self.assessment_id} #{self.position} {self.role_code}"
