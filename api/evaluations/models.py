import uuid

from django.utils import timezone
from django.db import models
from django.db.models import Q
from django.core.validators import MinValueValidator, MaxValueValidator
from django.core.exceptions import ValidationError
from api.core.models import TimeStampedModel, SoftDeleteModel
from api.core.constants import (
    CertificateStatus,
    CoverageLevel,
    EvaluationLayer,
    EvaluationStatus,
    EvaluationType,
    InterviewEvaluationTier,
    CandidateJobRoles,
    Languages,
    ReadinessStatus,
)
from api.candidates.models import Candidate
from api.accounts.models import User


class Evaluation(TimeStampedModel, SoftDeleteModel):
    session = models.OneToOneField(
        "interview_sessions.InterviewSession",
        on_delete=models.SET_NULL,
        related_name="linked_evaluation",
        null=True,
        blank=True,
        help_text="The interview session that produced this evaluation",
    )

    candidate = models.ForeignKey(
        Candidate,
        on_delete=models.CASCADE,
        related_name='evaluations',
        help_text="The candidate being evaluated"
    )
    
    evaluation_type = models.CharField(
        max_length=20,
        choices=EvaluationType.CHOICES,
        help_text="Type of evaluation (interview, technical test, etc.)"
    )
    
    status = models.CharField(
        max_length=20,
        choices=EvaluationStatus.CHOICES,
        default=EvaluationStatus.SCHEDULED,
        help_text="Current status of the evaluation"
    )
    
    scheduled_date = models.DateTimeField(
        help_text="Date and time when the evaluation is scheduled"
    )
    
    duration_minutes = models.PositiveIntegerField(
        validators=[MinValueValidator(15)],
        default=60,
        help_text="Duration of the evaluation in minutes"
    )
    
    candidate_first_name = models.CharField(max_length=150)
    candidate_last_name = models.CharField(max_length=150)
    candidate_email = models.EmailField()
    candidate_passport_id = models.CharField(max_length=50)
    candidate_job_role = models.CharField(max_length=2, choices=CandidateJobRoles.CHOICES)
    candidate_preferred_language = models.CharField(
        max_length=3,
        choices=Languages.CHOICES,
        default=Languages.ENGLISH
    )
    
    certificate_status = models.CharField(
        max_length=20,
        choices=CertificateStatus.CHOICES,
        default=CertificateStatus.NOT_ISSUED,
        help_text="Status of any certificate for this evaluation"
    )
    
    certificate_issued_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the certificate was issued (if applicable)"
    )
    
    certificate_url = models.URLField(
        null=True,
        blank=True,
        help_text="URL to the issued certificate"
    )
    
    last_evaluation_date = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Most recent evaluation date for this candidate (updated when evaluation is completed)"
    )
    
    score = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Score achieved in the evaluation (if applicable)"
    )

    evaluation_tier = models.CharField(
        max_length=20,
        choices=InterviewEvaluationTier.CHOICES,
        default=InterviewEvaluationTier.FULL,
        help_text="Package-controlled evaluation tier for this session"
    )

    # Pinned the first time this evaluation is scored (Week6ScoringService.
    # _resolve_rule_set) and reused on every subsequent (re)score - without
    # this, re-scoring (session completion retried, the admin "run scoring"
    # action, or `regenerate_report`) re-resolved "whichever ScoringRuleSet
    # is newest for this role+tier+company" each time, so activating a new
    # rule set for a role could silently change what an already-scored
    # evaluation gets re-scored against, even though the candidate's actual
    # interview ran under the rules in effect at the time. Scoring itself
    # (weights, thresholds, categorization) is unchanged - this only fixes
    # WHICH rule set an evaluation sticks to.
    scoring_rule_set = models.ForeignKey(
        "evaluations.ScoringRuleSet",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pinned_evaluations",
    )

    package_code = models.CharField(
        max_length=50,
        blank=True,
        help_text="Subscription package that initiated the evaluation"
    )

    coverage_level = models.CharField(
        max_length=20,
        choices=CoverageLevel.CHOICES,
        default=CoverageLevel.FULL,
        help_text="Role coverage level derived from package architecture"
    )

    readiness_indicator_enabled = models.BooleanField(
        default=True,
        help_text="Whether readiness output is enabled for this evaluation"
    )

    certificate_enabled = models.BooleanField(
        default=True,
        help_text="Whether certificate issuance is allowed for this evaluation"
    )

    readiness_status = models.CharField(
        max_length=20,
        choices=ReadinessStatus.CHOICES,
        default=ReadinessStatus.PENDING,
        help_text="Readiness decision after applying evaluation rules"
    )

    readiness_override_applied = models.BooleanField(
        default=False,
        help_text="Whether a rule-based readiness override has been applied"
    )

    readiness_override_reason = models.TextField(
        null=True,
        blank=True,
        help_text="Reason for readiness override, for example a failed critical question"
    )
    
    feedback = models.TextField(
        null=True,
        blank=True,
        help_text="Feedback on the evaluation"
    )
    
    meeting_link = models.URLField(
        null=True,
        blank=True,
        help_text="Link to video conference (Zoom, Google Meet, etc.)"
    )
    
    meeting_id = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Meeting ID or access code"
    )
    
    meeting_password = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Meeting password (if any)"
    )
    
    location = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="Physical location for in-person evaluations"
    )
    
    created_by = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='created_evaluations'
    )
    
    company = models.ForeignKey(
        'accounts.Company',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='evaluations'
    )
    
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the evaluation was completed"
    )
    
    cancelled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the evaluation was cancelled"
    )
    
    cancellation_reason = models.TextField(
        null=True,
        blank=True,
        help_text="Reason for cancellation"
    )

    # Human-review release safeguard. While REQUIRED, the result, report and
    # certificate are withheld from the employer; only an admin reviewer's
    # recorded decision (HumanReviewService.approve) releases them.
    REVIEW_NOT_REQUIRED = "NOT_REQUIRED"
    REVIEW_REQUIRED = "REQUIRED"
    REVIEW_APPROVED = "APPROVED"
    REVIEW_STATUS_CHOICES = [
        (REVIEW_NOT_REQUIRED, "Not required"),
        (REVIEW_REQUIRED, "Awaiting human review"),
        (REVIEW_APPROVED, "Reviewed and released"),
    ]
    review_status = models.CharField(max_length=20, choices=REVIEW_STATUS_CHOICES, default=REVIEW_NOT_REQUIRED,
                                     db_index=True)
    review_reasons = models.JSONField(default=list, blank=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="reviewed_evaluations")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_decision = models.CharField(max_length=20, blank=True, help_text="Readiness decided by the reviewer.")
    review_notes = models.TextField(blank=True)

    @property
    def is_held_for_review(self):
        return self.review_status == self.REVIEW_REQUIRED

    class Meta:
        verbose_name = "Evaluation"
        verbose_name_plural = "Evaluations"
        indexes = [
            models.Index(fields=['session']),
            models.Index(fields=['candidate']),
            models.Index(fields=['status']),
            models.Index(fields=['scheduled_date']),
            models.Index(fields=['created_by']),
            models.Index(fields=['company']),
            models.Index(fields=['evaluation_type']),
            models.Index(fields=['readiness_status']),
        ]
        ordering = ['-scheduled_date']
    
    def __str__(self):
        return f"{self.candidate_first_name} {self.candidate_last_name} - {self.get_evaluation_type_display()} - {self.scheduled_date.strftime('%Y-%m-%d %H:%M')}"
    
    def save(self, *args, **kwargs):
        if not self.pk and self.candidate:
            self.candidate_first_name = self.candidate.first_name
            self.candidate_last_name = self.candidate.last_name
            self.candidate_email = self.candidate.email
            self.candidate_passport_id = self.candidate.passport_id
            self.candidate_job_role = self.candidate.job_role
            self.candidate_preferred_language = self.candidate.preferred_language
            
            if self.candidate.company:
                self.company = self.candidate.company
        
        super().save(*args, **kwargs)
    
    def complete(self, score=None, feedback=None):
        self.status = EvaluationStatus.COMPLETED
        self.completed_at = timezone.now()
        if score is not None:
            self.score = score
        if feedback is not None:
            self.feedback = feedback
        
        self.candidate.last_evaluation_date = self.completed_at
        self.candidate.save(update_fields=['last_evaluation_date'])
        
        self.save()

    def cancel(self, reason=None):
        self.status = EvaluationStatus.CANCELLED
        self.cancelled_at = timezone.now()
        if reason:
            self.cancellation_reason = reason
        self.save()

    def reschedule(self, new_date):
        old_date = self.scheduled_date
        self.status = EvaluationStatus.RESCHEDULED
        self.scheduled_date = new_date
        self.save()
        return old_date

    def can_access(self, user):
        if user == self.created_by:
            return True

        if hasattr(user, 'managed_company') and user.managed_company == self.company:
            return True

        if user.role == 'B2B_TEAM_MEMBER' and user in self.candidate.shared_with.all():
            return True

        return False


class EvaluationReadinessDecisionRecord(TimeStampedModel):
    evaluation = models.OneToOneField(
        Evaluation,
        on_delete=models.CASCADE,
        related_name="readiness_legal_record",
    )
    session = models.ForeignKey(
        "interview_sessions.InterviewSession",
        on_delete=models.PROTECT,
        related_name="readiness_legal_records",
    )
    readiness_indicator = models.CharField(max_length=20)
    readiness_reason = models.TextField(blank=True)
    override_triggered = models.BooleanField(default=False)
    rule_engine_version = models.CharField(max_length=30)
    decided_at = models.DateTimeField(default=timezone.now)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Evaluation Readiness Decision Record"
        verbose_name_plural = "Evaluation Readiness Decision Records"
        indexes = [
            models.Index(fields=["session", "decided_at"]),
            models.Index(fields=["rule_engine_version"]),
        ]
        ordering = ["-decided_at", "-created_at"]

    def __str__(self):
        return f"{self.evaluation_id} - {self.readiness_indicator} - {self.rule_engine_version}"

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError("Evaluation readiness decision records are immutable once generated.")
        if not self.session_id and self.evaluation.session_id:
            self.session = self.evaluation.session
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Evaluation readiness decision records cannot be deleted.")


class EvaluationReadinessCorrection(TimeStampedModel):
    """An auditable, additive correction to an evaluation's readiness
    result - created when the original EvaluationReadinessDecisionRecord is
    later found to be wrong (e.g. a scoring-gate bug fixed after the fact),
    without ever touching, overwriting, or deleting that original immutable
    record. The original stays exactly as it was decided - this is a
    formal note layered on top of it, not a replacement.

    Anything that needs "what is this evaluation's readiness today" -
    certificate_eligibility, the employer report, dashboards - should
    prefer this correction's corrected_readiness_status over the original
    when one exists (see certificate_services.current_readiness_status).
    Immutable once created, same as the record it corrects; a further
    change gets a new correction, never an edit to an existing one."""

    evaluation = models.OneToOneField(
        Evaluation,
        on_delete=models.CASCADE,
        related_name="readiness_correction",
    )
    original_readiness_status = models.CharField(max_length=20)
    corrected_readiness_status = models.CharField(max_length=20, choices=ReadinessStatus.CHOICES)
    reason = models.TextField()
    corrected_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Evaluation Readiness Correction"
        verbose_name_plural = "Evaluation Readiness Corrections"
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.evaluation_id}: {self.original_readiness_status} -> {self.corrected_readiness_status}"

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError(
                "Evaluation readiness corrections are immutable once generated - "
                "supersede with a new correction rather than editing one."
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Evaluation readiness corrections cannot be deleted.")


class ScoringRuleSet(TimeStampedModel):
    # RESPONSE_SUM: overall = total score / total max across responses, so a
    # competency with more questions weighs more (all pre-GOV2.0 rule sets).
    # EQUAL_COMPETENCY: overall = mean of competency percentages, so question
    # counts never set competency weight (GOV2.0 onwards).
    AGGREGATION_RESPONSE_SUM = "RESPONSE_SUM"
    AGGREGATION_EQUAL_COMPETENCY = "EQUAL_COMPETENCY"
    AGGREGATION_CHOICES = [
        (AGGREGATION_RESPONSE_SUM, "Sum of response scores"),
        (AGGREGATION_EQUAL_COMPETENCY, "Equal weight per competency"),
    ]

    name = models.CharField(max_length=150)
    version = models.CharField(max_length=40)
    description = models.TextField(blank=True)
    # The question-set version this rule set scores. Blank on rule sets
    # created before versioned resolution; those are only ever resolved for
    # sessions whose own version has no dedicated rule set.
    question_set_version = models.CharField(max_length=50, blank=True, db_index=True)
    aggregation_method = models.CharField(
        max_length=30, choices=AGGREGATION_CHOICES, default=AGGREGATION_RESPONSE_SUM,
    )
    role_code = models.CharField(max_length=100, blank=True)
    role_name = models.CharField(max_length=100, blank=True)
    evaluation_tier = models.CharField(
        max_length=20,
        choices=InterviewEvaluationTier.CHOICES,
        default=InterviewEvaluationTier.FULL,
    )
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_scoring_rule_sets",
    )
    company = models.ForeignKey(
        "accounts.Company",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="scoring_rule_sets",
    )

    class Meta:
        verbose_name = "Scoring Rule Set"
        verbose_name_plural = "Scoring Rule Sets"
        constraints = [
            models.UniqueConstraint(
                fields=["company", "role_code", "evaluation_tier", "version"],
                name="unique_scoring_ruleset_company_role_tier_version",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "role_code", "evaluation_tier", "is_active"]),
            models.Index(fields=["role_code", "evaluation_tier", "is_active"]),
            models.Index(fields=["version"]),
        ]
        ordering = ["role_code", "evaluation_tier", "-created_at"]

    def __str__(self):
        return f"{self.name} ({self.version})"

    @property
    def has_usage(self):
        return (
            self.response_results.exists()
            or self.competency_results.exists()
            or self.session_summaries.exists()
        )


class ScoringRule(TimeStampedModel):
    SCORING_METHOD_ALL_OR_NOTHING = "ALL_OR_NOTHING"
    SCORING_METHOD_WEIGHTED_MATCH = "WEIGHTED_INDICATOR_MATCH"
    SCORING_METHOD_REQUIRED_GATE = "REQUIRED_INDICATOR_GATE"
    SCORING_METHOD_CRITICAL_FAILURE = "CRITICAL_FAILURE_OVERRIDE"

    SCORING_METHOD_CHOICES = [
        (SCORING_METHOD_ALL_OR_NOTHING, "All Or Nothing"),
        (SCORING_METHOD_WEIGHTED_MATCH, "Weighted Indicator Match"),
        (SCORING_METHOD_REQUIRED_GATE, "Required Indicator Gate"),
        (SCORING_METHOD_CRITICAL_FAILURE, "Critical Failure Override"),
    ]

    rule_set = models.ForeignKey(
        ScoringRuleSet,
        on_delete=models.PROTECT,
        related_name="rules",
    )
    competency_code = models.CharField(max_length=150)
    competency_name = models.CharField(max_length=150, blank=True)
    evaluation_layer = models.CharField(
        max_length=20,
        choices=EvaluationLayer.CHOICES,
        blank=True,
        help_text="Cognitive/Behavioral/Task Execution bucket this competency counts "
                   "toward for the layer-weighted final score. Blank on rule sets "
                   "that haven't been categorized yet - Week6ScoringService falls "
                   "back to a flat score/max_score final score in that case.",
    )
    question_template = models.ForeignKey(
        "questions.QuestionTemplate",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="scoring_rules",
    )
    question_code = models.CharField(max_length=50, blank=True)
    question_type = models.CharField(max_length=50, blank=True)
    expected_indicators = models.JSONField(default=list, blank=True)
    required_indicators = models.JSONField(default=list, blank=True)
    weighted_indicators = models.JSONField(default=dict, blank=True)
    critical_failure_indicators = models.JSONField(default=list, blank=True)
    risk_flags = models.JSONField(default=list, blank=True)
    max_score = models.DecimalField(max_digits=6, decimal_places=2, default=10)
    pass_threshold = models.DecimalField(max_digits=6, decimal_places=2, default=7)
    weight = models.DecimalField(max_digits=6, decimal_places=2, default=1)
    scoring_method = models.CharField(
        max_length=40,
        choices=SCORING_METHOD_CHOICES,
        default=SCORING_METHOD_WEIGHTED_MATCH,
    )
    is_active = models.BooleanField(default=True)
    # Governance data carried with the rule (e.g. D-04 negative severities,
    # D-02 mandatory classification, review status). Informational: scoring
    # logic does not read it.
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Scoring Rule"
        verbose_name_plural = "Scoring Rules"
        constraints = [
            models.UniqueConstraint(
                fields=["rule_set", "question_template"],
                condition=Q(question_template__isnull=False),
                name="unique_scoring_rule_per_template",
            ),
        ]
        indexes = [
            models.Index(fields=["rule_set", "competency_code"]),
            models.Index(fields=["question_code"]),
        ]
        ordering = ["competency_code", "question_code", "created_at"]

    def __str__(self):
        return f"{self.rule_set.version} - {self.competency_code} - {self.question_code or 'generic'}"


class ResponseEvaluationResult(TimeStampedModel):
    evaluation = models.ForeignKey(
        Evaluation,
        on_delete=models.CASCADE,
        related_name="response_results",
    )
    session = models.ForeignKey(
        "interview_sessions.InterviewSession",
        on_delete=models.CASCADE,
        related_name="response_evaluation_results",
    )
    candidate = models.ForeignKey(
        Candidate,
        on_delete=models.CASCADE,
        related_name="response_evaluation_results",
    )
    response = models.ForeignKey(
        "interview_sessions.CandidateResponse",
        on_delete=models.CASCADE,
        related_name="evaluation_results",
    )
    question = models.ForeignKey(
        "interview_sessions.SessionQuestion",
        on_delete=models.CASCADE,
        related_name="evaluation_results",
    )
    rule_set = models.ForeignKey(
        ScoringRuleSet,
        on_delete=models.PROTECT,
        related_name="response_results",
    )
    rule = models.ForeignKey(
        ScoringRule,
        on_delete=models.PROTECT,
        related_name="response_results",
        null=True,
        blank=True,
    )
    competency_code = models.CharField(max_length=150, blank=True)
    competency_name = models.CharField(max_length=150, blank=True)
    score = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    max_score = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    percentage = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    passed_required_indicators = models.BooleanField(default=False)
    critical_failure = models.BooleanField(default=False)
    requires_human_review = models.BooleanField(default=False)
    observed_indicators = models.JSONField(default=list, blank=True)
    matched_indicators = models.JSONField(default=list, blank=True)
    missing_indicators = models.JSONField(default=list, blank=True)
    risk_flags = models.JSONField(default=list, blank=True)
    explanation = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    scored_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Response Evaluation Result"
        verbose_name_plural = "Response Evaluation Results"
        constraints = [
            models.UniqueConstraint(
                fields=["response", "rule_set"],
                name="unique_response_result_per_ruleset",
            ),
        ]
        indexes = [
            models.Index(fields=["evaluation", "competency_code"]),
            models.Index(fields=["session", "scored_at"]),
        ]
        ordering = ["question__question_order", "created_at"]


class CompetencyEvaluationResult(TimeStampedModel):
    STATUS_NOT_STARTED = "NOT_STARTED"
    STATUS_INCOMPLETE = "INCOMPLETE"
    STATUS_EVALUATED = "EVALUATED"
    STATUS_BELOW_THRESHOLD = "BELOW_THRESHOLD"
    STATUS_MEETS_THRESHOLD = "MEETS_THRESHOLD"

    STATUS_CHOICES = [
        (STATUS_NOT_STARTED, "Not Started"),
        (STATUS_INCOMPLETE, "Incomplete"),
        (STATUS_EVALUATED, "Evaluated"),
        (STATUS_BELOW_THRESHOLD, "Below Threshold"),
        (STATUS_MEETS_THRESHOLD, "Meets Threshold"),
    ]

    evaluation = models.ForeignKey(
        Evaluation,
        on_delete=models.CASCADE,
        related_name="competency_results",
    )
    session = models.ForeignKey(
        "interview_sessions.InterviewSession",
        on_delete=models.CASCADE,
        related_name="competency_evaluation_results",
    )
    candidate = models.ForeignKey(
        Candidate,
        on_delete=models.CASCADE,
        related_name="competency_evaluation_results",
    )
    rule_set = models.ForeignKey(
        ScoringRuleSet,
        on_delete=models.PROTECT,
        related_name="competency_results",
    )
    competency_code = models.CharField(max_length=150)
    competency_name = models.CharField(max_length=150, blank=True)
    evaluation_layer = models.CharField(
        max_length=20,
        choices=EvaluationLayer.CHOICES,
        blank=True,
        help_text="Copied from the ScoringRule at aggregation time - see ScoringRule.evaluation_layer.",
    )
    total_score = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    max_score = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    percentage = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    pass_threshold = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=STATUS_NOT_STARTED)
    response_count = models.PositiveIntegerField(default=0)
    completed_response_count = models.PositiveIntegerField(default=0)
    incomplete_response_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Competency Evaluation Result"
        verbose_name_plural = "Competency Evaluation Results"
        constraints = [
            models.UniqueConstraint(
                fields=["evaluation", "rule_set", "competency_code"],
                name="unique_competency_result_per_ruleset",
            ),
        ]
        indexes = [
            models.Index(fields=["evaluation", "status"]),
            models.Index(fields=["session", "competency_code"]),
        ]
        ordering = ["competency_code", "created_at"]


class SessionEvaluationSummary(TimeStampedModel):
    STATUS_PENDING = "PENDING"
    STATUS_PARTIALLY_EVALUATED = "PARTIALLY_EVALUATED"
    STATUS_EVALUATED = "EVALUATED"
    STATUS_EVALUATION_FAILED = "EVALUATION_FAILED"
    STATUS_REQUIRES_HUMAN_REVIEW = "REQUIRES_HUMAN_REVIEW"

    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_PARTIALLY_EVALUATED, "Partially Evaluated"),
        (STATUS_EVALUATED, "Evaluated"),
        (STATUS_EVALUATION_FAILED, "Evaluation Failed"),
        (STATUS_REQUIRES_HUMAN_REVIEW, "Requires Human Review"),
    ]

    evaluation = models.ForeignKey(
        Evaluation,
        on_delete=models.CASCADE,
        related_name="session_summaries",
    )
    session = models.ForeignKey(
        "interview_sessions.InterviewSession",
        on_delete=models.CASCADE,
        related_name="evaluation_summaries",
    )
    candidate = models.ForeignKey(
        Candidate,
        on_delete=models.CASCADE,
        related_name="session_evaluation_summaries",
    )
    rule_set = models.ForeignKey(
        ScoringRuleSet,
        on_delete=models.PROTECT,
        related_name="session_summaries",
    )
    total_score = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    max_score = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    overall_percentage = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    evaluated_response_count = models.PositiveIntegerField(default=0)
    total_response_count = models.PositiveIntegerField(default=0)
    incomplete_response_count = models.PositiveIntegerField(default=0)
    competencies_summary = models.JSONField(default=list, blank=True)
    layer_breakdown = models.JSONField(
        default=dict,
        blank=True,
        help_text="{'COGNITIVE': {'percentage': .., 'weight': 50}, ...} for whichever "
                   "of the three layers this rule set's competencies are categorized "
                   "into - empty if none are categorized yet (overall_percentage is "
                   "then the flat score/max_score fallback, not layer-weighted).",
    )
    critical_failures = models.JSONField(default=list, blank=True)
    below_threshold_competencies = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default=STATUS_PENDING)
    metadata = models.JSONField(default=dict, blank=True)
    generated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Session Evaluation Summary"
        verbose_name_plural = "Session Evaluation Summaries"
        constraints = [
            models.UniqueConstraint(
                fields=["evaluation", "rule_set"],
                name="unique_session_summary_per_ruleset",
            ),
        ]
        indexes = [
            models.Index(fields=["evaluation", "status"]),
            models.Index(fields=["session", "generated_at"]),
        ]
        ordering = ["-generated_at", "-created_at"]


class ScoreRecalculationSnapshot(TimeStampedModel):
    """The original scoring records of an evaluation, captured before it is
    recalculated under a newly approved rule (rulebook AUD-02/AUD-03).

    Recalculation updates the summary, competency and response results in
    place, so this row is the preserved original: every result row as it
    was, with the rule set, bank and rubric-spec versions that produced it.
    `before` is write-once; `after` is filled once, when the recalculation
    has run."""

    evaluation = models.ForeignKey(Evaluation, on_delete=models.CASCADE, related_name="score_snapshots")
    reason = models.CharField(max_length=255)
    run_label = models.CharField(max_length=100, blank=True, db_index=True)
    rule_set_versions = models.JSONField(default=list, blank=True)
    rubric_spec_versions = models.JSONField(default=list, blank=True)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict, blank=True)

    class Meta:
        verbose_name = "Score Recalculation Snapshot"
        verbose_name_plural = "Score Recalculation Snapshots"
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).values("before", "after", "reason").first()
            if original and (original["before"] != self.before or original["reason"] != self.reason
                             or (original["after"] and original["after"] != self.after)):
                raise ValueError("A score recalculation snapshot cannot be changed once recorded.")
        super().save(*args, **kwargs)


class Certificate(TimeStampedModel):
    """One PDF certificate per evaluation, auto-generated right after
    Week6ScoringService produces a SessionEvaluationSummary for it (see
    complete_session() in api/sessions/services.py). Every field rendered
    onto the PDF is sourced from real scoring data (or explicitly N/A) -
    see certificate_services.py for exactly what's real vs. not yet
    computed anywhere (e.g. Role Fit Engine, which needs a live-interview
    rating mechanism that doesn't exist yet)."""

    evaluation = models.OneToOneField(
        Evaluation, on_delete=models.CASCADE, related_name="certificate"
    )
    candidate = models.ForeignKey(
        Candidate, on_delete=models.CASCADE, related_name="certificates"
    )
    # null (not just blank) so Postgres's unique constraint doesn't treat
    # two freshly get_or_create()'d rows (both still unset before their
    # real ID gets assigned a moment later) as colliding on the same value.
    certificate_id = models.CharField(max_length=50, unique=True, blank=True, null=True, default=None)
    # A separate identifier from certificate_id, on its own independent
    # counter (see _generate_assessment_id) - certificate_id identifies the
    # issued certificate document, assessment_id identifies the underlying
    # completed assessment record. They must never be derived from each
    # other or from a shared source.
    assessment_id = models.CharField(max_length=50, unique=True, blank=True, null=True, default=None)
    # The certificate_id/assessment_id above are deliberately human-readable
    # and sequential - fine for a printed reference number, but per the
    # Knowledge Layer security spec (v1.1 section 6.2) a *public
    # verification* identifier must be opaque/non-guessable so it can't be
    # enumerated. This is the one actually used in the QR code and the
    # public verify endpoint; certificate_id keeps its display role only.
    verification_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    pdf_file = models.FileField(upload_to="certificates/", null=True, blank=True)
    pdf_hash = models.CharField(max_length=64, blank=True, help_text="SHA-256 hex digest of the generated PDF binary.")
    issued_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    # A document produced for a test assessment (e.g. a re-scored trial
    # session): watermarked, and never verified as a valid certificate.
    # Once set it stays set on regeneration.
    is_test_document = models.BooleanField(default=False)

    class Meta:
        verbose_name = "Certificate"
        verbose_name_plural = "Certificates"
        ordering = ["-created_at"]

    def __str__(self):
        return self.certificate_id or f"Certificate for {self.candidate.get_full_name()}"


class RetiredCertificateVerification(TimeStampedModel):
    """The QR verification id of an earlier version of a re-issued
    certificate (full-system review CER-04, Dec 2026). Each re-issue gets a
    new verification id; the old one is kept here so a copy of the earlier
    PDF verifies as Superseded instead of Valid, with the hash of that
    earlier PDF."""

    certificate = models.ForeignKey(
        Certificate, on_delete=models.CASCADE, related_name="retired_verifications"
    )
    verification_id = models.UUIDField(unique=True, editable=False)
    pdf_hash = models.CharField(max_length=64, blank=True)
    issued_at = models.DateTimeField(null=True, blank=True)
    replaced_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Retired Certificate Verification"
        verbose_name_plural = "Retired Certificate Verifications"
        ordering = ["-replaced_at"]


class CertificateAccessGrant(TimeStampedModel):
    """Records a business "reusing" a DIFFERENT company/account's already-
    issued certificate for a candidate, instead of running a brand new
    interview. Candidate.passport_id is globally unique across the whole
    platform (not scoped per company), so the same real person can only
    ever have one Candidate row and one evaluation history - a second
    employer who tries to add them by passport ID hits that uniqueness
    conflict. Rather than a raw error, they're offered this candidate's
    existing certificate; accepting it charges one Slot (ledger-only via
    EntitlementService.consume_slot_for_certificate_reuse - no new
    InterviewSession/Evaluation is created, so the usual reserve/consume
    session lifecycle doesn't apply) and this row records who now has
    access and why the Slot was spent."""

    certificate = models.ForeignKey(
        Certificate, on_delete=models.CASCADE, related_name="access_grants"
    )
    granted_to_user = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    granted_to_company = models.ForeignKey(
        "accounts.Company", on_delete=models.CASCADE, null=True, blank=True, related_name="+"
    )
    requested_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # The BalanceTransaction.reference used for the Slot deduction (see
    # EntitlementService.consume_slot_for_certificate_reuse) - a string,
    # not an FK, matching SlotReservation's own reference-based linkage to
    # its ledger entries, since the transaction itself belongs to whichever
    # PackageBalance row absorbed the deduction, not to this grant.
    slot_transaction_reference = models.CharField(max_length=255, blank=True)

    class Meta:
        verbose_name = "Certificate Access Grant"
        verbose_name_plural = "Certificate Access Grants"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(granted_to_user__isnull=False) | models.Q(granted_to_company__isnull=False),
                name="cert_access_grant_has_owner",
            ),
        ]
        indexes = [
            models.Index(fields=["certificate", "granted_to_company"]),
            models.Index(fields=["certificate", "granted_to_user"]),
        ]
        ordering = ["-created_at"]

    def __str__(self):
        owner = self.granted_to_company.name if self.granted_to_company else (
            self.granted_to_user.email if self.granted_to_user else "?"
        )
        return f"Access to {self.certificate.certificate_id} granted to {owner}"


class EvaluatorRating(TimeStampedModel):
    """Final evaluator-entered field ratings for a scheduled assessment.
    (EvaluationReportService.CANONICAL_COMPETENCY_DIMENSIONS in
    api/reports/services.py - Safety, Hygiene, Communication, Practical
    Tasks, Behavioral Indicators). The headline evaluator result is based on
    Safety, Hygiene, Communication, and Practical Task Execution only;
    Behavioral Indicators and Consistency are handled separately. A final
    submission is locked. Authorized corrections are recorded as immutable
    EvaluatorRatingCorrection snapshots and produce a new report version.

    psych_professional is deprecated: it isn't one of the 5 approved
    dimensions and its use raises legal/compliance questions (implied
    psychological/psychometric scoring) that haven't been reviewed. It's
    kept nullable, write-disabled (EvaluatorRatingWriteSerializer no longer
    accepts it), and hidden from every display surface, purely to preserve
    historical rows already in production pending that review - do not
    reintroduce it to any serializer or template without that review
    happening first."""

    evaluation = models.OneToOneField(
        Evaluation, on_delete=models.CASCADE, related_name="evaluator_rating"
    )
    safety_awareness = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    hygiene = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    communication = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    behavior_integrity = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    psych_professional = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    task_execution = models.PositiveSmallIntegerField(
        validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    comments = models.TextField(blank=True)
    # Management decision B (20 Oct 2026, rulebook OUT-04): the evaluator's
    # confirmed critical safety failure, with its required evidence note.
    # It produces Not Ready and blocks the readiness certificate whatever
    # the average; a low Safety rating alone does not set it.
    critical_safety_failure = models.BooleanField(default=False)
    critical_safety_failure_note = models.TextField(blank=True)
    # Rulebook SCH-02 / SCH-04: the evaluator's evidence note per rated
    # competency and the live-call conversation turns (segment ids) that
    # support it, keyed by rating field (safety_awareness, hygiene, ...).
    competency_notes = models.JSONField(default=dict, blank=True)
    competency_evidence = models.JSONField(default=dict, blank=True)
    rated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="evaluator_ratings_given",
    )
    rated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Evaluator Rating"
        verbose_name_plural = "Evaluator Ratings"

    def save(self, *args, **kwargs):
        if self.pk:
            original = type(self).objects.filter(pk=self.pk).values(
                "safety_awareness", "hygiene", "communication", "behavior_integrity",
                "task_execution", "comments", "critical_safety_failure", "critical_safety_failure_note",
                "competency_notes", "competency_evidence",
            ).first()
            if original and any(original[field] != getattr(self, field) for field in original):
                raise ValidationError("Final evaluator ratings may only be changed through the authorized correction workflow.")
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Evaluator rating for evaluation {self.evaluation_id}"


class EvaluatorRatingDraft(TimeStampedModel):
    """Rulebook SCH-07: the evaluator's scorecard in progress. It has no
    effect on scoring, readiness or documents, and is removed when the final
    rating is submitted."""

    evaluation = models.OneToOneField(
        Evaluation, on_delete=models.CASCADE, related_name="evaluator_rating_draft"
    )
    data = models.JSONField(default=dict, blank=True)
    updated_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)


class EvaluatorRatingCorrection(TimeStampedModel):
    """Immutable, auditable before/after snapshot for an authorized rating correction."""

    evaluation = models.ForeignKey(
        Evaluation, on_delete=models.CASCADE, related_name="evaluator_rating_corrections"
    )
    rating = models.ForeignKey(
        EvaluatorRating, on_delete=models.PROTECT, related_name="corrections"
    )
    previous_values = models.JSONField()
    corrected_values = models.JSONField()
    reason = models.TextField()
    corrected_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError("Evaluator rating correction records are immutable.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Evaluator rating correction records cannot be deleted.")
