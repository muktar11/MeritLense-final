from rest_framework import serializers
from django.utils import timezone
from django.conf import settings
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from .models import (
    CompetencyEvaluationResult,
    Evaluation,
    EvaluationReadinessDecisionRecord,
    EvaluatorRating,
    ResponseEvaluationResult,
    ScoringRule,
    ScoringRuleSet,
    SessionEvaluationSummary,
)
from api.core.constants import CertificateStatus
from api.core.serializers import PublicIdModelSerializer
from api.candidates.serializers import CandidateSerializer
from api.core.constants import EvaluationType, CandidateJobRoles
from api.interviews.models import InterviewConfiguration
from api.sessions.models import InterviewSession
from api.sessions.services import InterviewSessionService
from api.payments.short_links import meeting_short_link


class CandidateScoreSummaryCompetencySerializer(serializers.Serializer):
    code = serializers.CharField()
    name = serializers.CharField()
    percentage = serializers.FloatField()


class CandidateCertificateSummarySerializer(serializers.Serializer):
    certificate_id = serializers.CharField()
    pdf_url = serializers.CharField()
    issued_at = serializers.DateTimeField(allow_null=True)


class CandidateReportSummarySerializer(serializers.Serializer):
    report_id = serializers.CharField()
    report_number = serializers.CharField()
    report_status = serializers.CharField()
    pdf_url = serializers.CharField()
    generated_at = serializers.DateTimeField()


class CandidateScoreSummarySerializer(serializers.Serializer):
    candidate_id = serializers.CharField()
    evaluation_id = serializers.CharField(allow_null=True)
    role_code = serializers.CharField()
    evaluation_tier = serializers.CharField(allow_null=True)
    overall_percentage = serializers.FloatField()
    status = serializers.CharField()
    # AI_SCORING (AI interview, rule engine) or EVALUATOR_RATING (scheduled
    # interview rated by a person).
    source = serializers.CharField()
    generated_at = serializers.DateTimeField()
    competencies = CandidateScoreSummaryCompetencySerializer(many=True)
    certificate = CandidateCertificateSummarySerializer(allow_null=True)
    report = CandidateReportSummarySerializer(allow_null=True)



MASKED_WHILE_HELD = {
    "score": None,
    "readiness_status": "PENDING",
    "readiness_override_applied": False,
    "readiness_override_reason": "",
    "latest_session_summary": None,
    "readiness_legal_record": None,
    "latest_report": None,
}


class ReviewHoldMaskMixin:
    """Release safeguard: while an evaluation awaits human review, its
    score, readiness and report links are withheld from the employer.
    Admin reviewers see everything."""

    def to_representation(self, instance):
        from api.evaluations.human_review_services import is_hidden_from

        data = super().to_representation(instance)
        request = self.context.get("request")
        if is_hidden_from(instance, getattr(request, "user", None)):
            for field, value in MASKED_WHILE_HELD.items():
                if field in data:
                    data[field] = value
        data["review_status"] = instance.review_status
        return data


class EvaluationSerializer(ReviewHoldMaskMixin, PublicIdModelSerializer):
    certificate_url = serializers.SerializerMethodField()
    candidate_details = CandidateSerializer(source='candidate', read_only=True)
    evaluation_type_display = serializers.CharField(source='get_evaluation_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    certificate_status_display = serializers.CharField(source='get_certificate_status_display', read_only=True)
    created_by_name = serializers.SerializerMethodField()
    session_id = serializers.SerializerMethodField()
    latest_session_summary = serializers.SerializerMethodField()
    is_scored = serializers.SerializerMethodField()
    readiness_legal_record = serializers.SerializerMethodField()
    latest_report = serializers.SerializerMethodField()
    evaluator_rating = serializers.SerializerMethodField()
    assessment_mode = serializers.SerializerMethodField()
    # SCH-02: scorecard competencies the role marks Not Applicable.
    not_applicable_scorecard_fields = serializers.SerializerMethodField()
    # Short link to share instead of meeting_link (null when it can't be
    # shortened - a meeting on another site).
    meeting_short_link = serializers.SerializerMethodField()

    class Meta:
        model = Evaluation
        fields = [
            'id', 'candidate', 'candidate_details',
            'candidate_first_name', 'candidate_last_name', 'candidate_email',
            'candidate_passport_id', 'candidate_job_role', 'candidate_preferred_language',
            'evaluation_type', 'evaluation_type_display',
            'status', 'status_display',
            'scheduled_date', 'duration_minutes',
            'evaluation_tier', 'package_code', 'coverage_level',
            'readiness_indicator_enabled', 'certificate_enabled',
            'certificate_status', 'certificate_status_display',
            'certificate_issued_at', 'certificate_url',
            'last_evaluation_date',
            'score', 'feedback',
            'latest_session_summary', 'is_scored',
            'readiness_legal_record',
            'latest_report',
            'evaluator_rating',
            'assessment_mode', 'not_applicable_scorecard_fields',
            'readiness_status', 'readiness_override_applied', 'readiness_override_reason',
            'meeting_link', 'meeting_short_link', 'meeting_id', 'meeting_password', 'session_id',
            'location',
            'created_by', 'created_by_name',
            'company',
            'completed_at', 'cancelled_at', 'cancellation_reason',
            'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'candidate_first_name', 'candidate_last_name', 'candidate_email',
            'candidate_passport_id', 'candidate_job_role', 'candidate_preferred_language',
            'created_by', 'company', 'completed_at', 'cancelled_at',
            'evaluation_tier', 'package_code', 'coverage_level',
            'readiness_indicator_enabled', 'certificate_enabled',
            'readiness_status', 'readiness_override_applied', 'readiness_override_reason',
            'session_id',
            'created_at', 'updated_at'
        ]
    
    def get_meeting_short_link(self, obj):
        return meeting_short_link(obj.meeting_link)

    def get_certificate_url(self, obj):
        from api.evaluations.human_review_services import is_hidden_from
        request = self.context.get('request')
        if is_hidden_from(obj, getattr(request, 'user', None)) or obj.certificate_status != CertificateStatus.ISSUED:
            return ''
        certificate = getattr(obj, 'certificate', None)
        url = certificate.pdf_file.url if certificate and certificate.pdf_file else obj.certificate_url
        return request.build_absolute_uri(url) if request and url else url or ''

    def get_created_by_name(self, obj):
        return obj.created_by.get_full_name()

    def get_session_id(self, obj):
        return str(obj.session.public_id) if obj.session_id else None

    def get_latest_session_summary(self, obj):
        summary = obj.session_summaries.select_related("rule_set").first()
        if summary is None:
            return None
        return SessionEvaluationSummarySerializer(summary, context=self.context).data

    def get_is_scored(self, obj):
        """True once Week6ScoringService has actually produced a summary.
        A COMPLETED evaluation with is_scored=False means the session ran
        but nothing could grade it (e.g. no active Scoring Rule Set for
        this role+tier yet) - distinct from a real 0% score."""
        return obj.session_summaries.exists()

    def get_readiness_legal_record(self, obj):
        try:
            record = obj.readiness_legal_record
        except EvaluationReadinessDecisionRecord.DoesNotExist:
            record = None
        if record is None:
            return None
        return EvaluationReadinessDecisionRecordSerializer(record).data

    def get_latest_report(self, obj):
        from api.reports.models import EvaluationReport
        from api.reports.serializers import EvaluationReportListSerializer

        report = obj.reports.filter(report_status=EvaluationReport.STATUS_ACTIVE).first()
        if report is None:
            return None
        return EvaluationReportListSerializer(
            report,
            context={"request": self.context.get("request")},
        ).data

    def get_evaluator_rating(self, obj):
        rating = getattr(obj, "evaluator_rating", None)
        if rating is None:
            return None
        return EvaluatorRatingSerializer(rating).data

    def get_assessment_mode(self, obj):
        session = getattr(obj, "session", None)
        return "SCHEDULED_INTERVIEW" if session and session.is_scheduled_interview else "AI_INTERVIEW"

    def get_not_applicable_scorecard_fields(self, obj):
        from .evaluator_rating_services import SCORE_FIELDS, not_applicable_score_fields

        excluded = not_applicable_score_fields(obj.session if obj.session_id else None)
        return [field for field in SCORE_FIELDS if field in excluded]

    def validate_scheduled_date(self, value):
        if value <= timezone.now():
            raise serializers.ValidationError("Scheduled date must be in the future")
        return value


class EvaluationCreateSerializer(PublicIdModelSerializer):

    class Meta:
        model = Evaluation
        fields = [
            'candidate', 'evaluation_type', 'scheduled_date', 'duration_minutes',
            'meeting_link', 'meeting_id', 'meeting_password', 'location'
        ]
    
    def validate_candidate(self, value):
        request = self.context.get('request')
        user = request.user
        
        if not value.can_access(user):
            raise serializers.ValidationError("You don't have permission to schedule evaluations for this candidate")
        
        return value

    def validate_scheduled_date(self, value):
        if value <= timezone.now():
            raise serializers.ValidationError("Scheduled date must be in the future")
        return value
    
    def create(self, validated_data):
        request = self.context.get('request')
        validated_data['created_by'] = request.user
        
        candidate = validated_data.get('candidate')
        if candidate.company:
            validated_data['company'] = candidate.company

        if validated_data.get("evaluation_type") == EvaluationType.INTERVIEW:
            scheduled_date = validated_data["scheduled_date"]
            duration_minutes = validated_data.get("duration_minutes") or 60
            try:
                session = InterviewSessionService.create_session(
                    candidate=candidate,
                    config=self._resolve_interview_config(candidate),
                    created_by=request.user,
                    scheduled_start_at=scheduled_date,
                )
            except ValueError as exc:
                raise serializers.ValidationError({"detail": str(exc)}) from exc
            session.expires_at = InterviewSession.build_expiry(duration_minutes, anchor_time=scheduled_date)
            session.token_expires_at = session.expires_at
            session.save(update_fields=["expires_at", "token_expires_at", "updated_at"])

            evaluation = session.linked_evaluation
            evaluation.scheduled_date = scheduled_date
            evaluation.duration_minutes = duration_minutes
            evaluation.meeting_link = self._build_interview_link(session, request)
            evaluation.meeting_id = str(session.public_id)
            evaluation.meeting_password = ""
            evaluation.location = ""
            evaluation.save(
                update_fields=[
                    "scheduled_date",
                    "duration_minutes",
                    "meeting_link",
                    "meeting_id",
                    "meeting_password",
                    "location",
                    "updated_at",
                ]
            )
            return evaluation

        return super().create(validated_data)

    def _resolve_interview_config(self, candidate):
        role_names = CandidateJobRoles.INTERVIEW_ROLE_NAME_MAP.get(candidate.job_role)
        if not role_names:
            raise serializers.ValidationError(
                {"candidate": f"AI interview scheduling isn't supported yet for role '{candidate.get_job_role_display()}'."}
            )
        preferred_language = candidate.preferred_language or "EN"
        queryset = InterviewConfiguration.objects.filter(is_active=True)

        for role_name in role_names:
            matching = queryset.filter(role_name__iexact=role_name)
            config = (
                matching.filter(language__iexact=preferred_language).order_by("evaluation_tier", "id").first()
                or matching.order_by("language", "evaluation_tier", "id").first()
            )
            if config is not None:
                return config
        raise serializers.ValidationError(
            {"candidate": f"No active AI interview configuration found for role '{role_names[0]}'."}
        )

    def _build_interview_link(self, session, request):
        base_url = (settings.FRONTEND_URL or request.build_absolute_uri("/")).rstrip("/")
        locale = (request.query_params.get("locale") or session.ui_language or "en").lower()
        path_template = getattr(settings, "INTERVIEW_FRONTEND_PATH_TEMPLATE", "/{locale}/interview")
        path = path_template.format(locale=locale, session_id=session.public_id)
        if not path.startswith("/"):
            path = f"/{path}"

        split = urlsplit(f"{base_url}{path}")
        query = dict(parse_qsl(split.query, keep_blank_values=True))
        query["sessionId"] = str(session.public_id)
        query["token"] = session.access_token
        return urlunsplit((split.scheme, split.netloc, split.path, urlencode(query), split.fragment))


class EvaluationUpdateSerializer(serializers.ModelSerializer):
    
    class Meta:
        model = Evaluation
        fields = [
            'evaluation_type', 'scheduled_date', 'duration_minutes',
            'meeting_link', 'meeting_id', 'meeting_password', 'location'
        ]
    
    def validate_scheduled_date(self, value):
        if value and value <= timezone.now():
            raise serializers.ValidationError("Scheduled date must be in the future")
        return value


class EvaluationCompleteSerializer(serializers.Serializer):
    score = serializers.DecimalField(max_digits=5, decimal_places=2, required=False)
    feedback = serializers.CharField(required=False, allow_blank=True)
    certificate_status = serializers.ChoiceField(
        choices=CertificateStatus.CHOICES,
        required=False,
        default=CertificateStatus.NOT_ISSUED
    )
    certificate_url = serializers.URLField(required=False, allow_blank=True)


class EvaluationRescheduleSerializer(serializers.Serializer):
    new_date = serializers.DateTimeField()
    reason = serializers.CharField(required=False, allow_blank=True)
    
    def validate_new_date(self, value):
        if value <= timezone.now():
            raise serializers.ValidationError("New date must be in the future")
        return value


class EvaluationCancelSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True)


class EvaluatorRatingSerializer(PublicIdModelSerializer):
    rated_by_name = serializers.SerializerMethodField()
    consistency = serializers.SerializerMethodField()
    behavioral_risk_level = serializers.SerializerMethodField()
    overall_score = serializers.SerializerMethodField()
    readiness_status = serializers.SerializerMethodField()
    not_applicable_fields = serializers.SerializerMethodField()

    class Meta:
        model = EvaluatorRating
        # psych_professional is deliberately excluded - see the model's
        # docstring in api/evaluations/models.py. It must never reach any
        # API consumer (frontend, certificate, report) until the
        # legal/compliance review it's pending has happened.
        fields = [
            'id', 'safety_awareness', 'hygiene', 'communication',
            'behavior_integrity', 'behavioral_risk_level',
            'task_execution', 'consistency',
            'critical_safety_failure', 'critical_safety_failure_note',
            'competency_notes', 'competency_evidence',
            'comments', 'overall_score', 'readiness_status', 'not_applicable_fields',
            'rated_by', 'rated_by_name', 'rated_at',
            'created_at', 'updated_at',
        ]
        read_only_fields = fields

    def get_rated_by_name(self, obj):
        return obj.rated_by.get_full_name() if obj.rated_by else None

    def get_consistency(self, obj):
        from .evaluator_rating_services import calculate_response_consistency

        return calculate_response_consistency(obj.evaluation, fallback_rating=obj)

    def _not_applicable(self, obj):
        from .evaluator_rating_services import not_applicable_score_fields

        evaluation = obj.evaluation
        return not_applicable_score_fields(evaluation.session if evaluation.session_id else None)

    def get_not_applicable_fields(self, obj):
        from .evaluator_rating_services import SCORE_FIELDS

        excluded = self._not_applicable(obj)
        return [field for field in SCORE_FIELDS if field in excluded]

    def to_representation(self, instance):
        # SCH-02: a Not Applicable competency reads as empty, even on an
        # older rating that stored a value for it.
        data = super().to_representation(instance)
        for field in self._not_applicable(instance):
            data[field] = None
        return data

    def get_overall_score(self, obj):
        from .evaluator_rating_services import evaluator_outcome
        return float(evaluator_outcome(obj.evaluation, obj)[0])

    def get_readiness_status(self, obj):
        return obj.evaluation.readiness_status

    def get_behavioral_risk_level(self, obj):
        from .evaluator_rating_services import behavioral_risk_level

        return behavioral_risk_level(obj.behavior_integrity)


class EvaluatorRatingWriteSerializer(serializers.Serializer):
    """Pass context={"not_applicable": <fields>} (not_applicable_score_fields
    of the session): those fields are not rated (SCH-02) and every other
    averaged field is required."""
    safety_awareness = serializers.IntegerField(min_value=0, max_value=100, required=False, allow_null=True)
    hygiene = serializers.IntegerField(min_value=0, max_value=100, required=False, allow_null=True)
    communication = serializers.IntegerField(min_value=0, max_value=100, required=False, allow_null=True)
    behavior_integrity = serializers.IntegerField(min_value=0, max_value=100)
    task_execution = serializers.IntegerField(min_value=0, max_value=100, required=False, allow_null=True)
    comments = serializers.CharField(required=False, allow_blank=True, max_length=10000)
    critical_safety_failure = serializers.BooleanField(required=False, default=False)
    critical_safety_failure_note = serializers.CharField(required=False, allow_blank=True, max_length=5000)
    competency_notes = serializers.DictField(
        child=serializers.CharField(allow_blank=True, max_length=5000), required=False,
    )
    competency_evidence = serializers.DictField(
        child=serializers.ListField(child=serializers.UUIDField(), max_length=200), required=False,
    )

    def _validate_competency_keys(self, value):
        from .evaluator_rating_services import SCORECARD_FIELDS

        unknown = sorted(set(value) - set(SCORECARD_FIELDS))
        if unknown:
            raise serializers.ValidationError(f"Unknown competencies: {', '.join(unknown)}.")
        return value

    def validate_competency_notes(self, value):
        return {key: note.strip() for key, note in self._validate_competency_keys(value).items()}

    def validate_competency_evidence(self, value):
        return {key: [str(item) for item in items] for key, items in self._validate_competency_keys(value).items()}

    def validate(self, attrs):
        # Decision B (20 Oct 2026): a critical safety failure needs its
        # supporting evidence note.
        if attrs.get("critical_safety_failure") and not (attrs.get("critical_safety_failure_note") or "").strip():
            raise serializers.ValidationError(
                {"critical_safety_failure_note": "Describe the evidence for the critical safety failure."}
            )
        if not attrs.get("critical_safety_failure"):
            attrs["critical_safety_failure_note"] = ""
        from .evaluator_rating_services import SCORE_FIELDS

        excluded = frozenset(self.context.get("not_applicable") or ())
        missing = {
            field: "This field is required." for field in SCORE_FIELDS
            if field not in excluded and attrs.get(field) is None
        }
        if missing:
            raise serializers.ValidationError(missing)
        for field in excluded:
            attrs[field] = None
        return attrs


class EvaluationListSerializer(ReviewHoldMaskMixin, PublicIdModelSerializer):
    candidate = serializers.UUIDField(source='candidate.public_id', read_only=True)
    candidate_name = serializers.SerializerMethodField()
    evaluation_type_display = serializers.CharField(source='get_evaluation_type_display', read_only=True)
    status_display = serializers.CharField(source='get_status_display', read_only=True)
    latest_session_summary = serializers.SerializerMethodField()
    is_scored = serializers.SerializerMethodField()
    readiness_legal_record = serializers.SerializerMethodField()
    latest_report = serializers.SerializerMethodField()
    # The detail/edit view (EvaluationSerializer) already exposes these -
    # the list view didn't, which is why the table's "Copy Meeting Link"
    # action had nothing to copy and there was no way to link a "Join Live
    # Interview" action to the right call room without an extra request.
    session_id = serializers.SerializerMethodField()
    evaluator_rating = serializers.SerializerMethodField()
    assessment_mode = serializers.SerializerMethodField()
    meeting_short_link = serializers.SerializerMethodField()
    # Set when the evaluation is one role of a Multi-Role Suitability
    # assessment: {"id", "position", "total_roles"}; null otherwise.
    multi_role = serializers.SerializerMethodField()

    class Meta:
        model = Evaluation
        fields = [
            'id', 'candidate', 'candidate_name', 'evaluation_type', 'evaluation_type_display',
            'candidate_job_role', 'candidate_email', 'candidate_preferred_language', 'evaluation_tier', 'completed_at',
            'status', 'status_display', 'scheduled_date', 'duration_minutes',
            'score', 'latest_session_summary', 'is_scored', 'readiness_legal_record', 'latest_report',
            'readiness_status', 'readiness_override_applied', 'created_by', 'created_at',
            'meeting_link', 'meeting_short_link', 'session_id',
            'evaluator_rating', 'assessment_mode', 'multi_role',
        ]

    def get_multi_role(self, obj):
        session = getattr(obj, "session", None)
        entry = getattr(session, "multi_role_entry", None) if session is not None else None
        if entry is None:
            return None
        return {
            "id": str(entry.assessment.public_id),
            "position": entry.position,
            "total_roles": entry.assessment.roles.count(),
        }

    def get_candidate_name(self, obj):
        return f"{obj.candidate_first_name} {obj.candidate_last_name}"

    def get_meeting_short_link(self, obj):
        return meeting_short_link(obj.meeting_link)

    def get_session_id(self, obj):
        return str(obj.session.public_id) if obj.session_id else None

    def get_evaluator_rating(self, obj):
        rating = getattr(obj, "evaluator_rating", None)
        return EvaluatorRatingSerializer(rating).data if rating is not None else None

    def get_assessment_mode(self, obj):
        session = getattr(obj, "session", None)
        return "SCHEDULED_INTERVIEW" if session and session.is_scheduled_interview else "AI_INTERVIEW"

    def get_latest_session_summary(self, obj):
        summary = obj.session_summaries.select_related("rule_set").first()
        if summary is None:
            return None
        return SessionEvaluationSummarySerializer(summary, context=self.context).data

    def get_is_scored(self, obj):
        return obj.session_summaries.exists()

    def get_readiness_legal_record(self, obj):
        try:
            record = obj.readiness_legal_record
        except EvaluationReadinessDecisionRecord.DoesNotExist:
            record = None
        if record is None:
            return None
        return EvaluationReadinessDecisionRecordSerializer(record).data

    def get_latest_report(self, obj):
        from api.reports.models import EvaluationReport
        from api.reports.serializers import EvaluationReportListSerializer

        report = obj.reports.filter(report_status=EvaluationReport.STATUS_ACTIVE).first()
        if report is None:
            return None
        return EvaluationReportListSerializer(
            report,
            context={"request": self.context.get("request")},
        ).data


class EvaluationReadinessDecisionRecordSerializer(PublicIdModelSerializer):
    session_id = serializers.UUIDField(source="session.public_id", read_only=True)
    evaluation_id = serializers.UUIDField(source="evaluation.public_id", read_only=True)

    class Meta:
        model = EvaluationReadinessDecisionRecord
        fields = [
            "id",
            "evaluation_id",
            "session_id",
            "readiness_indicator",
            "readiness_reason",
            "override_triggered",
            "rule_engine_version",
            "decided_at",
            "metadata",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class ScoringRuleSerializer(PublicIdModelSerializer):
    class Meta:
        model = ScoringRule
        fields = [
            "id",
            "rule_set",
            "competency_code",
            "competency_name",
            "evaluation_layer",
            "question_template",
            "question_code",
            "question_type",
            "expected_indicators",
            "required_indicators",
            "weighted_indicators",
            "critical_failure_indicators",
            "risk_flags",
            "max_score",
            "pass_threshold",
            "weight",
            "scoring_method",
            "is_active",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "rule_set", "created_at", "updated_at"]

    def validate(self, attrs):
        weighted_indicators = attrs.get("weighted_indicators", getattr(self.instance, "weighted_indicators", {})) or {}
        max_score = attrs.get("max_score", getattr(self.instance, "max_score", 0))
        if weighted_indicators and sum(float(value) for value in weighted_indicators.values()) <= 0:
            raise serializers.ValidationError({"weighted_indicators": "Weighted indicators must add up to more than zero"})
        if attrs.get("pass_threshold", getattr(self.instance, "pass_threshold", 0)) > max_score:
            raise serializers.ValidationError({"pass_threshold": "Pass threshold cannot exceed max score"})
        return attrs


class ScoringRuleSetSerializer(PublicIdModelSerializer):
    rules = ScoringRuleSerializer(many=True, required=False)
    has_usage = serializers.BooleanField(read_only=True)

    class Meta:
        model = ScoringRuleSet
        fields = [
            "id",
            "name",
            "version",
            "description",
            "company",
            "role_code",
            "role_name",
            "evaluation_tier",
            "is_active",
            "has_usage",
            "created_by",
            "rules",
            "created_at",
            "updated_at",
        ]
        read_only_fields = ["id", "company", "has_usage", "created_by", "created_at", "updated_at"]

    def create(self, validated_data):
        rules_data = validated_data.pop("rules", [])
        user = self.context["request"].user
        validated_data["created_by"] = user
        if hasattr(user, "company_profile") and user.company_profile:
            validated_data["company"] = user.company_profile.company
        elif hasattr(user, "managed_company") and user.managed_company:
            validated_data["company"] = user.managed_company
        rule_set = ScoringRuleSet.objects.create(**validated_data)
        for rule_data in rules_data:
            ScoringRule.objects.create(rule_set=rule_set, **rule_data)
        return rule_set

    def update(self, instance, validated_data):
        if instance.has_usage:
            raise serializers.ValidationError("This rule set has already been used and can no longer be modified")
        rules_data = validated_data.pop("rules", None)
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        if rules_data is not None:
            instance.rules.all().delete()
            for rule_data in rules_data:
                ScoringRule.objects.create(rule_set=instance, **rule_data)
        return instance


class ResponseEvaluationResultSerializer(PublicIdModelSerializer):
    rule_set_version = serializers.CharField(source="rule_set.version", read_only=True)
    question_id = serializers.UUIDField(source="question.public_id", read_only=True)
    response_id = serializers.UUIDField(source="response.public_id", read_only=True)

    class Meta:
        model = ResponseEvaluationResult
        fields = [
            "id",
            "response_id",
            "question_id",
            "competency_code",
            "competency_name",
            "score",
            "max_score",
            "percentage",
            "passed_required_indicators",
            "critical_failure",
            "requires_human_review",
            "observed_indicators",
            "matched_indicators",
            "missing_indicators",
            "risk_flags",
            "explanation",
            "rule_set_version",
            "metadata",
            "scored_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        from api.evaluations.scoring_services import localize_scoring_explanation
        from api.reports.services import EvaluationReportService

        data = super().to_representation(instance)
        language = EvaluationReportService.viewer_language(self.context.get("request"))
        data["explanation"] = localize_scoring_explanation(data.get("explanation"), language)
        return data


class CompetencyEvaluationResultSerializer(PublicIdModelSerializer):
    rule_set_version = serializers.CharField(source="rule_set.version", read_only=True)

    class Meta:
        model = CompetencyEvaluationResult
        fields = [
            "id",
            "competency_code",
            "competency_name",
            "total_score",
            "max_score",
            "percentage",
            "pass_threshold",
            "status",
            "response_count",
            "completed_response_count",
            "incomplete_response_count",
            "rule_set_version",
            "metadata",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields


class SessionEvaluationSummarySerializer(PublicIdModelSerializer):
    rule_set_version = serializers.CharField(source="rule_set.version", read_only=True)

    class Meta:
        model = SessionEvaluationSummary
        fields = [
            "id",
            "total_score",
            "max_score",
            "overall_percentage",
            "evaluated_response_count",
            "total_response_count",
            "incomplete_response_count",
            "competencies_summary",
            "critical_failures",
            "below_threshold_competencies",
            "status",
            "rule_set_version",
            "metadata",
            "generated_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = fields

    def to_representation(self, instance):
        from api.evaluations.scoring_services import localize_scoring_explanation
        from api.reports.services import EvaluationReportService

        data = super().to_representation(instance)
        language = EvaluationReportService.viewer_language(self.context.get("request"))
        if language == "ar":
            data["critical_failures"] = [
                {**item, "explanation": localize_scoring_explanation(item.get("explanation"), language)}
                if isinstance(item, dict) else item
                for item in data.get("critical_failures") or []
            ]
        return data
