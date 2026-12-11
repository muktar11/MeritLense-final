"""Multi-Role Suitability Assessment API.

Employer side (authenticated, same permissions and scoping as Create
Assessment): available roles, create, list, retrieve (side-by-side summary),
cancel, send-link.

Candidate side (session token only): `candidate-progress` - given the role
session the candidate is in (id + token), the list of roles in order and the
next role session to continue with, so one link runs every role.
"""
import logging

from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response

from api.core.constants import InterviewSessionStatus
from api.core.permisssions import IsCompanyApproved, RequireSetEvaluation, results_viewer_company
from api.core.public_ids import PUBLIC_ID_OR_PK_REGEX, build_object_identifier_filter
from api.sessions.models import InterviewSession

from . import services
from .models import MultiRoleAssessment, MultiRoleAssessmentRole
from .serializers import (
    CandidateContextSerializer,
    MultiRoleCancelSerializer,
    MultiRoleCreateSerializer,
    assessment_payload,
)

logger = logging.getLogger(__name__)

_CLOSED = {
    InterviewSessionStatus.COMPLETED, InterviewSessionStatus.EXPIRED,
    InterviewSessionStatus.CANCELLED, InterviewSessionStatus.FAILED,
}


def _locale(request):
    locale = request.query_params.get("locale")
    if not locale and request.method == "POST" and hasattr(request.data, "get"):
        locale = request.data.get("locale")
    return (locale or "en").lower()


class MultiRoleAssessmentViewSet(viewsets.GenericViewSet):
    lookup_field = "public_id"
    lookup_url_kwarg = "id"
    lookup_value_regex = PUBLIC_ID_OR_PK_REGEX

    def get_permissions(self):
        if self.action == "create":
            return [IsAuthenticated(), IsCompanyApproved(), RequireSetEvaluation()]
        if self.action == "candidate_progress":
            return [AllowAny()]
        return [IsAuthenticated()]

    def get_serializer_class(self):
        if self.action == "create":
            return MultiRoleCreateSerializer
        if self.action == "cancel":
            return MultiRoleCancelSerializer
        if self.action == "candidate_progress":
            return CandidateContextSerializer
        return MultiRoleCreateSerializer

    def get_queryset(self):
        """Same visibility as Create Assessment sessions."""
        if getattr(self, "swagger_fake_view", False):
            return MultiRoleAssessment.objects.none()
        queryset = MultiRoleAssessment.objects.select_related("candidate", "organization", "created_by").prefetch_related(
            Prefetch("roles", queryset=MultiRoleAssessmentRole.objects.select_related("session").order_by("position"))
        )
        user = self.request.user
        if user.role in {"ADMIN", "SUPERADMIN"}:
            return queryset
        if hasattr(user, "managed_company"):
            return queryset.filter(organization=user.managed_company)
        viewer_company = results_viewer_company(self.request)
        if viewer_company is not None:
            return queryset.filter(organization=viewer_company)
        if user.role == "B2B_TEAM_MEMBER":
            return queryset.filter(candidate__shared_with=user).distinct()
        return queryset.filter(created_by=user)

    def _get_assessment(self):
        try:
            lookup = build_object_identifier_filter(self.kwargs["id"])
        except ValueError as exc:
            raise ValidationError({"id": str(exc)}) from exc
        return get_object_or_404(self.get_queryset(), **lookup)

    def _can_manage(self, assessment, user):
        return all(entry.session.can_manage(user) for entry in assessment.roles.all())

    @action(detail=False, methods=["get"], url_path="available-roles")
    def available_roles(self, request):
        language = (request.query_params.get("language") or "EN").upper()
        if language not in {"EN", "AR"}:
            raise ValidationError({"language": "Use EN or AR."})
        return Response({
            "language": language,
            "min_roles": MultiRoleAssessment.MIN_ROLES,
            "max_roles": MultiRoleAssessment.MAX_ROLES,
            "credits_per_role": 1,
            "roles": services.available_roles(language),
        })

    def list(self, request):
        locale = _locale(request)
        return Response([
            assessment_payload(a, request=request, language=locale) for a in self.get_queryset()[:200]
        ])

    def retrieve(self, request, *args, **kwargs):
        assessment = self._get_assessment()
        return Response(assessment_payload(assessment, request=request, language=_locale(request), include_qr=True))

    @action(detail=True, methods=["get"], url_path="pdf")
    def pdf(self, request, id=None):
        """The Multi-Role Workforce Readiness Report as a PDF, in the
        viewer's language (EN or AR), built from the same data as the page."""
        from django.http import HttpResponse

        from api.reports.services import EvaluationReportError

        from .pdf import render_pdf

        assessment = self._get_assessment()
        language = "ar" if _locale(request).startswith("ar") else "en"
        data = assessment_payload(assessment, request=request, language=language, include_qr=True)
        names = {
            role["role_code"]: services.candidate_role_name(role["role_code"], role["role_name"], language)
            for role in data["roles"]
        }
        try:
            pdf_bytes, _html = render_pdf(data, names, language=language)
        except EvaluationReportError as exc:
            logger.exception("Multi-Role PDF failed for assessment %s", assessment.public_id)
            return Response({"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        response = HttpResponse(pdf_bytes, content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{data["reference"]}.pdf"'
        return response

    def create(self, request):
        serializer = self.get_serializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            assessment = services.create_assessment(
                candidate=data["candidate"],
                role_codes=data["role_codes"],
                language=data.get("language", "EN"),
                created_by=request.user,
                answer_language=data.get("answer_language", ""),
            )
        except ValueError as exc:  # MultiRoleError and create_session's ValueErrors
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(
            assessment_payload(assessment, request=request, language=_locale(request), include_links=True),
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="cancel")
    def cancel(self, request, id=None):
        assessment = self._get_assessment()
        if not self._can_manage(assessment, request.user):
            raise PermissionDenied("You do not have access to cancel this assessment")
        if assessment.status == MultiRoleAssessment.STATUS_CANCELLED:
            raise ValidationError({"detail": "This assessment is already cancelled."})
        serializer = self.get_serializer(data=request.data or {})
        serializer.is_valid(raise_exception=True)
        try:
            services.cancel_assessment(assessment, reason=serializer.validated_data.get("reason", ""), actor=request.user)
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)}) from exc
        return Response(assessment_payload(assessment, request=request, language=_locale(request)))

    @action(detail=True, methods=["get"], url_path="link")
    def link(self, request, id=None):
        """The candidate link: the first role session that is still open (one
        link runs the roles in order)."""
        from api.sessions.links import interview_link, interview_short_link

        assessment = self._get_assessment()
        if not self._can_manage(assessment, request.user):
            raise PermissionDenied("Only the assessment's owner can share its link.")
        session = self._first_open_session(assessment)
        if session is None:
            raise ValidationError({"detail": "Every role of this assessment has ended; the link can no longer be used."})
        locale = _locale(request)
        return Response({
            "session_id": str(session.public_id),
            "interview_link": interview_link(session, locale),
            "short_link": interview_short_link(session, locale),
        })

    @action(detail=True, methods=["post"], url_path="send-link")
    def send_link(self, request, id=None):
        from api.audit.services import AuditLogService
        from api.core.constants import AuditLogCategory
        from api.sessions.links import send_interview_link_email

        assessment = self._get_assessment()
        if not self._can_manage(assessment, request.user):
            raise PermissionDenied("Only the assessment's owner can send its link.")
        if not assessment.candidate.email:
            raise ValidationError({"detail": "This candidate has no email address."})
        session = self._first_open_session(assessment)
        if session is None:
            raise ValidationError({"detail": "Every role of this assessment has ended; the link can no longer be used."})
        try:
            sent_to = send_interview_link_email(session, _locale(request))
        except Exception:
            logger.exception("Multi-Role link email failed for assessment %s", assessment.public_id)
            return Response(
                {"detail": "The email could not be sent. Copy the link and send it another way."},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        AuditLogService.log(
            user=request.user, action="MULTI_ROLE_LINK_SENT", category=AuditLogCategory.SESSION,
            description=f"Multi-Role assessment link emailed to {sent_to}", resource=assessment,
            data={"assessment_id": str(assessment.public_id), "session_id": str(session.public_id), "sent_to": sent_to},
            request=request,
        )
        return Response({"sent_to": sent_to})

    @staticmethod
    def _first_open_session(assessment):
        if assessment.status == MultiRoleAssessment.STATUS_CANCELLED:
            return None
        for entry in assessment.roles.all():
            if entry.session.status not in _CLOSED and not entry.session.is_expired():
                return entry.session
        return None

    @action(detail=False, methods=["get"], url_path="candidate-progress")
    def candidate_progress(self, request):
        """Candidate continuation. Authenticated by the token of the role
        session the candidate holds; returns the roles in order (names and
        progress only - no results) and the next role session to open."""
        from api.sessions.links import interview_link

        serializer = CandidateContextSerializer(data={
            "session_id": request.query_params.get("session_id") or request.query_params.get("sessionId"),
            "token": request.headers.get("X-Session-Token") or request.query_params.get("token"),
        })
        serializer.is_valid(raise_exception=True)
        try:
            lookup = build_object_identifier_filter(serializer.validated_data["session_id"])
        except ValueError as exc:
            raise ValidationError({"session_id": str(exc)}) from exc
        session = get_object_or_404(InterviewSession.objects.select_related("multi_role_entry__assessment"), **lookup)
        if session.access_token != serializer.validated_data["token"]:
            # The token is checked for equality only: a candidate who has just
            # finished a role must still be able to move on to the next one.
            raise PermissionDenied("You do not have access to this interview session")
        entry = getattr(session, "multi_role_entry", None)
        if entry is None:
            return Response({"multi_role": False})
        assessment = entry.assessment
        nxt = None if assessment.status == MultiRoleAssessment.STATUS_CANCELLED else services.next_session(session)
        # The candidate's interface language (EN, AR or any candidate
        # language); role names are shown in it, English as the fallback.
        language = request.query_params.get("language") or ""
        roles, display_names = [], {}
        for item in assessment.roles.select_related("session").order_by("position"):
            s = item.session
            name = item.role_name or s.role_name
            display_names[s.pk] = services.candidate_role_name(item.role_code, name, language)
            roles.append({
                "position": item.position,
                "role_name": name,
                "role_name_display": display_names[s.pk],
                "questions": s.total_questions,
                "status": "COMPLETED" if s.status == InterviewSessionStatus.COMPLETED
                else "CURRENT" if s.pk == session.pk
                else "CLOSED" if s.status in _CLOSED or s.is_expired()
                else "PENDING",
            })
        return Response({
            "multi_role": True,
            "assessment_id": str(assessment.public_id),
            "position": entry.position,
            "total_roles": len(roles),
            "roles": roles,
            "next": {
                "session_id": str(nxt.public_id),
                "token": nxt.access_token,
                "role_name": nxt.role_name,
                "role_name_display": display_names.get(nxt.pk, nxt.role_name),
                "interview_link": interview_link(nxt, request.query_params.get("locale")),
            } if nxt else None,
        })
