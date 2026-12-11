from rest_framework import serializers

from api.candidates.models import Candidate
from api.core.constants import Languages
from api.core.public_ids import get_by_identifier

from .models import MultiRoleAssessment


class MultiRoleCreateSerializer(serializers.Serializer):
    candidate_id = serializers.CharField()
    role_codes = serializers.ListField(
        child=serializers.CharField(), min_length=MultiRoleAssessment.MIN_ROLES,
        max_length=MultiRoleAssessment.MAX_ROLES,
    )
    language = serializers.ChoiceField(choices=[("EN", "English"), ("AR", "Arabic")], default="EN")
    answer_language = serializers.ChoiceField(choices=Languages.CHOICES, required=False, allow_blank=True)
    # v1 is AI Assessment only. No scheduled start time: a session with one
    # is classed as an employer-led Scheduled Assessment
    # (InterviewSession.is_scheduled_interview), whose result comes from the
    # employer's scorecard, not the per-role AI scoring Multi-Role relies on.

    def validate(self, attrs):
        try:
            attrs["candidate"] = get_by_identifier(Candidate.objects.all(), attrs["candidate_id"])
        except Candidate.DoesNotExist:
            raise serializers.ValidationError({"candidate_id": "Candidate not found"})
        if not attrs["candidate"].can_access(self.context["request"].user):
            raise serializers.ValidationError({"candidate_id": "You do not have access to this candidate"})
        return attrs


class MultiRoleCancelSerializer(serializers.Serializer):
    reason = serializers.CharField(required=False, allow_blank=True)


class CandidateContextSerializer(serializers.Serializer):
    session_id = serializers.CharField()
    token = serializers.CharField()


def assessment_payload(assessment, *, request=None, language="en", include_links=False, include_qr=False):
    from api.sessions.links import interview_link, interview_short_link

    from .services import assessment_reference, assessment_summary

    viewer = getattr(request, "user", None)
    summary = assessment_summary(assessment, viewer=viewer, language=language)
    if include_qr:
        from api.reports.services import EvaluationReportService

        for role in summary["roles"]:
            if role.get("verification_url"):
                role["verification_qr"] = EvaluationReportService._build_qr_data_uri(role["verification_url"])
    data = {
        "id": str(assessment.public_id),
        "reference": assessment_reference(assessment),
        "candidate": {
            "id": str(assessment.candidate.public_id),
            "name": assessment.candidate.get_full_name(),
        },
        "language": assessment.language,
        "answer_language": assessment.answer_language,
        "created_at": assessment.created_at,
        "created_by_name": assessment.created_by.get_full_name() if assessment.created_by_id else "",
        "lifecycle_status": assessment.status,
        "overlap_register_version": assessment.overlap_register_version,
        "screening_credits": assessment.roles.count(),
        **summary,
    }
    if include_links:
        first = assessment.roles.select_related("session").order_by("position").first()
        if first is not None:
            data["interview_link"] = interview_link(first.session, language)
            data["short_link"] = interview_short_link(first.session, language)
    return data
