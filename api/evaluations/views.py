import json
import uuid

from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from django.db.models import Prefetch, Q
from django.utils import timezone
from api.audit.services import AuditLogService
from api.payments.mixins import SubscriptionUsageMixin
from .utils import (
    send_evaluation_scheduled_email,
    send_evaluation_rescheduled_email,
    send_evaluation_cancelled_email,
    send_evaluation_completed_email
)
from .models import Evaluation, EvaluatorRating
from .serializers import (
    CompetencyEvaluationResultSerializer,
    EvaluationReadinessDecisionRecordSerializer,
    EvaluationSerializer,
    EvaluationCreateSerializer,
    EvaluationUpdateSerializer,
    EvaluationListSerializer,
    EvaluationCompleteSerializer,
    EvaluationRescheduleSerializer,
    EvaluationCancelSerializer,
    CandidateScoreSummarySerializer,
    ResponseEvaluationResultSerializer,
    ScoringRuleSetSerializer,
    SessionEvaluationSummarySerializer,
    EvaluatorRatingSerializer,
    EvaluatorRatingWriteSerializer,
)
from .permissions import CanManageEvaluation, CanViewEvaluation
from api.core.permisssions import IsCompanyApproved, RequireSetEvaluation, results_viewer_company
from api.core.constants import CertificateStatus, Roles, EvaluationStatus, EvaluationType
from api.core.constants import AuditLogCategory, AuditLogAction, AuditLogSeverity
from api.core.public_ids import PublicIdLookupMixin, filter_by_identifier, get_by_identifier
from .models import Certificate, EvaluationReadinessDecisionRecord, ScoringRuleSet, SessionEvaluationSummary
from .scoring_services import Week6ScoringError, Week6ScoringService
from .evaluator_rating_services import (
    SCORE_FIELDS, correct_evaluator_rating, finalize_scheduled_assessment, not_applicable_score_fields,
    save_scorecard_draft, submit_evaluator_rating,
)
from .certificate_services import generate_certificate
from api.reports.models import EvaluationReport
from api.reports.serializers import EvaluationReportSerializer
from api.reports.services import EvaluationReportError, EvaluationReportService
from api.sessions.models import InterviewSession
from api.sessions.services import InterviewSessionService

MAX_SCORECARD_DRAFT_BYTES = 100_000


def _accessible_evaluations_queryset(user, request=None):
    queryset = Evaluation.objects.select_related("session", "evaluator_rating", "candidate")

    if user.role in [Roles.ADMIN, Roles.SUPERADMIN]:
        return queryset

    if user.role == Roles.B2C:
        return queryset.filter(created_by=user)

    if user.role == Roles.B2B:
        if hasattr(user, 'company_profile'):
            return queryset.filter(company=user.company_profile.company)
        return queryset.none()

    if user.role == Roles.B2B_TEAM_MEMBER:
        viewer_company = results_viewer_company(request) if request is not None else None
        if viewer_company is not None:
            return queryset.filter(company=viewer_company)
        return queryset.filter(
            Q(created_by=user) |
            Q(candidate__shared_with=user)
        ).distinct()

    return queryset.none()


class CandidateScoreSummaryView(APIView):
    """GET /evaluations/candidate-scores - every scored evaluation for each
    accessible candidate (not just the latest - a candidate re-assessed for a
    different role, or re-scored after a retry, keeps all of their prior
    scores visible), ordered most-recent-first per candidate, including both
    certificate and transcript report artifacts when they exist."""

    permission_classes = [IsAuthenticated, RequireSetEvaluation]

    def get(self, request):
        user = request.user
        summaries = (
            SessionEvaluationSummary.objects.select_related(
                "candidate",
                "session",
                "evaluation",
                "evaluation__certificate",
            )
            .prefetch_related(
                Prefetch(
                    "evaluation__reports",
                    queryset=EvaluationReport.objects.filter(
                        report_status=EvaluationReport.STATUS_ACTIVE,
                    ).order_by("-generated_at", "-created_at"),
                )
            )
            # GOV-02: a scheduled assessment's AI summary is reference only;
            # its result is the evaluator row below, so it is not listed
            # here as a second, AI-scored result.
            .filter(session__scheduled_start_at__isnull=True)
            .order_by("candidate_id", "-generated_at", "-created_at")
        )

        if user.role in [Roles.ADMIN, Roles.SUPERADMIN]:
            pass
        elif user.role == Roles.B2C:
            summaries = summaries.filter(evaluation__created_by=user)
        elif user.role == Roles.B2B:
            if hasattr(user, "company_profile") and user.company_profile:
                summaries = summaries.filter(evaluation__company=user.company_profile.company)
            else:
                summaries = summaries.none()
        elif user.role == Roles.B2B_TEAM_MEMBER and results_viewer_company(request) is not None:
            summaries = summaries.filter(evaluation__company=results_viewer_company(request))
        elif user.role == Roles.B2B_TEAM_MEMBER:
            summaries = summaries.filter(
                Q(evaluation__created_by=user) | Q(evaluation__candidate__shared_with=user)
            ).distinct()
        else:
            summaries = summaries.none()
        if user.role not in [Roles.ADMIN, Roles.SUPERADMIN]:
            # Release safeguard: results awaiting human review are withheld.
            summaries = summaries.exclude(evaluation__review_status="REQUIRED")

        results = []
        for summary in summaries:
            evaluation = summary.evaluation
            results.append(
                {
                    "candidate_id": str(summary.candidate.public_id),
                    "evaluation_id": str(evaluation.public_id) if evaluation else None,
                    "role_code": summary.session.role_code if summary.session_id else summary.candidate.job_role,
                    "evaluation_tier": evaluation.evaluation_tier if evaluation else None,
                    "overall_percentage": float(summary.overall_percentage),
                    "status": summary.status,
                    "source": self.SOURCE_AI_SCORING,
                    "generated_at": summary.generated_at,
                    "competencies": [
                        {
                            "code": item.get("competency_code") or "",
                            "name": item.get("competency_name")
                            or (item.get("competency_code") or "").replace("_", " ").title(),
                            "percentage": float(item.get("percentage") or 0),
                        }
                        for item in (summary.competencies_summary or [])
                    ],
                    **self._documents(request, evaluation),
                    "_sort": (summary.candidate_id, summary.generated_at or summary.created_at),
                }
            )

        results.extend(self._evaluator_rating_rows(request, user))
        # Same order as before (per candidate, most recent first), now with
        # evaluator-rated scheduled interviews interleaved by date.
        results.sort(key=lambda row: row["_sort"][1], reverse=True)
        results.sort(key=lambda row: row["_sort"][0])
        for row in results:
            del row["_sort"]
        return Response(CandidateScoreSummarySerializer(results, many=True).data)

    SOURCE_AI_SCORING = "AI_SCORING"
    SOURCE_EVALUATOR_RATING = "EVALUATOR_RATING"
    # The 5 approved report dimensions an evaluator rates (psych_professional
    # is not one of them; consistency is a reliability metric, not a rating).
    EVALUATOR_DIMENSIONS = (
        ("safety_awareness", "safety_awareness", "Safety Awareness"),
        ("hygiene", "hygiene_standards", "Hygiene & Standards"),
        ("communication", "communication_ability", "Communication Ability"),
        ("task_execution", "task_execution", "Practical Task Execution"),
        ("behavior_integrity", "behavior_integrity", "Behavioral Indicators"),
    )

    @staticmethod
    def _documents(request, evaluation):
        cert = getattr(evaluation, "certificate", None) if evaluation else None
        active_report = next(iter(evaluation.reports.all()), None) if evaluation else None
        return {
            "certificate": {
                "certificate_id": cert.certificate_id,
                "pdf_url": request.build_absolute_uri(cert.pdf_file.url),
                "issued_at": cert.issued_at,
            }
            if cert and cert.pdf_file
            else None,
            "report": {
                "report_id": str(active_report.public_id),
                "report_number": active_report.report_number,
                "report_status": active_report.report_status,
                "pdf_url": request.build_absolute_uri(active_report.employer_pdf.url),
                "generated_at": active_report.generated_at,
            }
            if active_report and active_report.employer_pdf
            else None,
        }

    def _evaluator_rating_rows(self, request, user):
        """Scheduled interviews are scored by a person (EvaluatorRating), not
        by the AI pipeline, so they never get a SessionEvaluationSummary.
        Without these rows a rated scheduled interview was invisible on the
        Scores page. The overall score is the evaluator outcome stored on the
        evaluation (the four-field average, OUT-01) - the same figure the
        Evaluations table and report show."""
        evaluations = (
            _accessible_evaluations_queryset(user, request)
            .filter(evaluator_rating__isnull=False, session__scheduled_start_at__isnull=False)
            .select_related("candidate", "certificate")
            .prefetch_related(
                Prefetch(
                    "reports",
                    queryset=EvaluationReport.objects.filter(
                        report_status=EvaluationReport.STATUS_ACTIVE,
                    ).order_by("-generated_at", "-created_at"),
                )
            )
        )
        rows = []
        for evaluation in evaluations:
            rating = evaluation.evaluator_rating
            # SCH-02: a competency the role marks Not Applicable is not listed.
            excluded = not_applicable_score_fields(evaluation.session)
            competencies = [
                {"code": code, "name": name, "percentage": float(getattr(rating, field))}
                for field, code, name in self.EVALUATOR_DIMENSIONS
                if getattr(rating, field) is not None and field not in excluded
            ]
            if not competencies:
                continue
            rated_at = rating.rated_at or rating.updated_at
            # Older ratings were saved before the evaluation stored its
            # score; derive the same evaluator outcome instead of failing.
            overall = evaluation.score
            if overall is None:
                rated = [
                    getattr(rating, field) for field in SCORE_FIELDS
                    if getattr(rating, field) is not None and field not in excluded
                ]
                overall = sum(rated) / len(rated) if rated else 0
            rows.append(
                {
                    "candidate_id": str(evaluation.candidate.public_id),
                    "evaluation_id": str(evaluation.public_id),
                    "role_code": evaluation.session.role_code or evaluation.candidate.job_role,
                    "evaluation_tier": evaluation.evaluation_tier,
                    "overall_percentage": round(float(overall), 2),
                    # Same meaning as the AI rows' status: scoring is complete.
                    "status": SessionEvaluationSummary.STATUS_EVALUATED,
                    "source": self.SOURCE_EVALUATOR_RATING,
                    "generated_at": rated_at,
                    "competencies": competencies,
                    **self._documents(request, evaluation),
                    "_sort": (evaluation.candidate_id, rated_at),
                }
            )
        return rows


class EvaluationViewSet(SubscriptionUsageMixin, PublicIdLookupMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = EvaluationSerializer
    
    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Evaluation.objects.none()

        queryset = _accessible_evaluations_queryset(self.request.user, self.request)
        
        status = self.request.query_params.get('status')
        if status:
            queryset = queryset.filter(status=status)
        
        evaluation_type = self.request.query_params.get('evaluation_type')
        if evaluation_type:
            queryset = queryset.filter(evaluation_type=evaluation_type)
        
        candidate_id = self.request.query_params.get('candidate_id')
        if candidate_id:
            queryset = filter_by_identifier(queryset, "candidate", candidate_id)
        
        from_date = self.request.query_params.get('from_date')
        if from_date:
            queryset = queryset.filter(scheduled_date__gte=from_date)
        
        to_date = self.request.query_params.get('to_date')
        if to_date:
            queryset = queryset.filter(scheduled_date__lte=to_date)
        
        return queryset
    
    def get_serializer_class(self):
        if self.action == 'create':
            return EvaluationCreateSerializer
        elif self.action in ['update', 'partial_update']:
            return EvaluationUpdateSerializer
        elif self.action == 'list':
            return EvaluationListSerializer
        return EvaluationSerializer
    
    def get_permissions(self):
        if self.action in ['create', 'update', 'partial_update', 'destroy']:
            self.permission_classes = [IsAuthenticated, CanManageEvaluation, IsCompanyApproved]
        elif self.action in ['list', 'retrieve', 'scheduled_outputs', 'assessment_results']:
            self.permission_classes = [IsAuthenticated, CanViewEvaluation]
        elif self.action in ['complete', 'reschedule', 'cancel', 'finalize_scheduled']:
            self.permission_classes = [IsAuthenticated, CanManageEvaluation, IsCompanyApproved]
        elif self.action in ('evaluator_rating', 'evaluator_rating_draft'):
            self.permission_classes = (
                [IsAuthenticated, CanManageEvaluation, IsCompanyApproved] if self.request.method in ('POST', 'PUT')
                else [IsAuthenticated, CanViewEvaluation]
            )

        self.permission_classes = [*self.permission_classes, RequireSetEvaluation]
        return super().get_permissions()

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        evaluation = serializer.instance
        output = EvaluationSerializer(evaluation, context={"request": request})
        headers = self.get_success_headers(output.data)
        return Response(output.data, status=status.HTTP_201_CREATED, headers=headers)
    
    def perform_create(self, serializer):
        if not self.check_subscription_limit(self.request.user, 'evaluation_limit'):
            raise PermissionDenied(
                "You've reached the evaluation limit for your current package. "
                "Upgrade your plan to schedule more evaluations."
            )

        evaluation = serializer.save()
        self.increment_subscription_usage(self.request.user, 'evaluation_limit')

        AuditLogService.log(
            user=self.request.user,
            action=AuditLogAction.EVALUATION_CREATED,
            category=AuditLogCategory.EVALUATION,
            description=f"Evaluation created for candidate: {evaluation.candidate_first_name} {evaluation.candidate_last_name}",
            resource=evaluation,
            data={
                'candidate_name': f"{evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                'candidate_email': evaluation.candidate_email,
                'evaluation_type': evaluation.evaluation_type,
                'scheduled_date': evaluation.scheduled_date.isoformat() if evaluation.scheduled_date else None,
                'created_by': self.request.user.email
            },
            request=self.request
        )
        
        send_evaluation_scheduled_email(evaluation, self.request)
    
    def perform_update(self, serializer):
        old_evaluation = self.get_object()
        old_data = {
            'evaluation_type': old_evaluation.evaluation_type,
            'scheduled_date': old_evaluation.scheduled_date,
            'duration_minutes': old_evaluation.duration_minutes,
            'status': old_evaluation.status
        }
        
        evaluation = serializer.save()
        self._sync_interview_session_after_update(
            evaluation=evaluation,
            old_scheduled_date=old_data["scheduled_date"],
            old_duration_minutes=old_data["duration_minutes"],
            actor=self.request.user,
        )
        
        changes = {}
        new_data = {
            'evaluation_type': evaluation.evaluation_type,
            'scheduled_date': evaluation.scheduled_date,
            'duration_minutes': evaluation.duration_minutes,
            'status': evaluation.status
        }
        
        for field, new_value in new_data.items():
            old_value = old_data.get(field)
            if old_value != new_value:
                if isinstance(old_value, timezone.datetime):
                    old_value = old_value.isoformat() if old_value else None
                if isinstance(new_value, timezone.datetime):
                    new_value = new_value.isoformat() if new_value else None
                changes[field] = {
                    'old': str(old_value) if old_value else None,
                    'new': str(new_value) if new_value else None
                }
        
        if changes:
            AuditLogService.log(
                user=self.request.user,
                action=AuditLogAction.EVALUATION_UPDATED,
                category=AuditLogCategory.EVALUATION,
                description=f"Evaluation updated for candidate: {evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                resource=evaluation,
                data={
                    'candidate_name': f"{evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                    'changes': changes,
                    'updated_by': self.request.user.email
                },
                request=self.request
            )
    
    def perform_destroy(self, instance):
        evaluation_data = {
            'id': instance.id,
            'candidate_name': f"{instance.candidate_first_name} {instance.candidate_last_name}",
            'candidate_email': instance.candidate_email,
            'evaluation_type': instance.evaluation_type,
            'status': instance.status
        }
        
        AuditLogService.log(
            user=self.request.user,
            action='EVALUATION_DELETED',
            category=AuditLogCategory.EVALUATION,
            description=f"Evaluation deleted for candidate: {instance.candidate_first_name} {instance.candidate_last_name}",
            data={
                **evaluation_data,
                'deleted_by': self.request.user.email
            },
            request=self.request,
            severity=AuditLogSeverity.WARNING
        )

        instance.delete()
        self.decrement_subscription_usage(self.request.user, 'evaluation_limit')

    def retrieve(self, request, *args, **kwargs):
        response = super().retrieve(request, *args, **kwargs)
        
        evaluation = self.get_object()
        AuditLogService.log(
            user=request.user,
            action='VIEW_EVALUATION',
            category=AuditLogCategory.EVALUATION,
            description=f"Evaluation details viewed for candidate: {evaluation.candidate_first_name} {evaluation.candidate_last_name}",
            resource=evaluation,
            data={
                'candidate_name': f"{evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                'evaluation_type': evaluation.evaluation_type,
                'status': evaluation.status
            },
            request=request
        )
        
        return response
    
    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_EVALUATIONS_LIST',
            category=AuditLogCategory.EVALUATION,
            description="Evaluation list viewed",
            data={'count': len(response.data) if hasattr(response, 'data') else 0},
            request=request
        )
        
        return response
    
    @action(detail=True, methods=['post'])
    def complete(self, request, id=None):
        evaluation = self.get_object()
        
        if evaluation.status not in [EvaluationStatus.SCHEDULED, EvaluationStatus.RESCHEDULED]:
            return Response(
                {'error': f'Cannot complete evaluation with status {evaluation.status}'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        serializer = EvaluationCompleteSerializer(data=request.data)
        if serializer.is_valid():
            if not evaluation.certificate_enabled and serializer.validated_data.get('certificate_status') == 'ISSUED':
                return Response(
                    {'error': 'Certificate issuance is disabled for this evaluation tier'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            old_status = evaluation.status
            evaluation.complete(
                score=serializer.validated_data.get('score'),
                feedback=serializer.validated_data.get('feedback')
            )

            if not evaluation.readiness_indicator_enabled:
                evaluation.readiness_status = 'PENDING'
                evaluation.readiness_override_applied = False
                evaluation.readiness_override_reason = ''
            
            certificate_info = {}
            if 'certificate_status' in serializer.validated_data:
                requested_certificate_status = serializer.validated_data['certificate_status']
                if requested_certificate_status == CertificateStatus.ISSUED and evaluation.certificate_enabled:
                    summary = evaluation.session_summaries.select_related("rule_set").first()
                    generated_certificate = generate_certificate(evaluation, summary) if summary is not None else None
                    certificate_info = {
                        'certificate_issued': generated_certificate is not None,
                        'certificate_url': serializer.validated_data.get('certificate_url', ''),
                    }
                else:
                    evaluation.certificate_status = requested_certificate_status if evaluation.certificate_enabled else 'NOT_ISSUED'
                    if evaluation.certificate_status == 'ISSUED':
                        evaluation.certificate_issued_at = timezone.now()
                        evaluation.certificate_url = serializer.validated_data.get('certificate_url', '')
                        certificate_info = {
                            'certificate_issued': True,
                            'certificate_url': evaluation.certificate_url
                        }
                    evaluation.save()
            
            AuditLogService.log(
                user=request.user,
                action=AuditLogAction.EVALUATION_COMPLETED,
                category=AuditLogCategory.EVALUATION,
                description=f"Evaluation completed for candidate: {evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                resource=evaluation,
                data={
                    'candidate_name': f"{evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                    'old_status': old_status,
                    'new_status': evaluation.status,
                    'score': float(evaluation.score) if evaluation.score else None,
                    'certificate_status': evaluation.certificate_status,
                    **certificate_info,
                    'completed_by': request.user.email
                },
                request=request
            )
            
            send_evaluation_completed_email(evaluation, request)
            
            return Response(EvaluationSerializer(evaluation).data)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='run-scoring')
    def run_scoring(self, request, id=None):
        evaluation = self.get_object()
        rule_set_id = request.data.get("rule_set_id")
        rule_set = None
        try:
            if rule_set_id:
                rule_set = get_by_identifier(ScoringRuleSet.objects.all(), rule_set_id)
            summary = Week6ScoringService.run_for_evaluation(
                evaluation=evaluation,
                actor=request.user,
                rule_set=rule_set,
            )
        except (ScoringRuleSet.DoesNotExist, Week6ScoringError) as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        serializer = SessionEvaluationSummarySerializer(summary, context={"request": request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='pending-review')
    def pending_review(self, request):
        """Admin reviewer queue: results held from employers until reviewed."""
        from api.evaluations.human_review_services import can_see_held_results

        if not can_see_held_results(request.user):
            return Response({"detail": "Only an admin reviewer can view the review queue."},
                            status=status.HTTP_403_FORBIDDEN)
        held = Evaluation.objects.filter(review_status=Evaluation.REVIEW_REQUIRED).select_related(
            "session", "company").order_by("completed_at", "created_at")
        return Response([
            {
                "evaluation_id": str(e.public_id),
                "candidate_name": f"{e.candidate_first_name} {e.candidate_last_name}".strip(),
                "role_code": e.session.role_code if e.session_id else e.candidate_job_role,
                "language": e.session.candidate_language if e.session_id else e.candidate_preferred_language,
                "evaluation_tier": e.evaluation_tier,
                "company": e.company.name if e.company_id else None,
                "automatic_readiness": e.readiness_status,
                "score": float(e.score) if e.score is not None else None,
                "review_reasons": e.review_reasons,
                "completed_at": e.completed_at,
            }
            for e in held
        ])

    @action(detail=True, methods=['post'], url_path='human-review')
    def human_review(self, request, id=None):
        """Record a reviewer's decision and release the held result.
        Body: {"decision": "READY|PARTIALLY_READY|NOT_READY|INCOMPLETE", "notes": "..."}"""
        from api.evaluations.human_review_services import HumanReviewError, HumanReviewService

        evaluation = self.get_object()
        try:
            evaluation, report = HumanReviewService.approve(
                evaluation=evaluation,
                reviewer=request.user,
                decision=str(request.data.get("decision") or "").strip().upper(),
                notes=str(request.data.get("notes") or ""),
            )
        except HumanReviewError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        evaluation.refresh_from_db()
        return Response({
            "evaluation_id": str(evaluation.public_id),
            "review_status": evaluation.review_status,
            "decision": evaluation.review_decision,
            "reviewed_by": evaluation.reviewed_by.email if evaluation.reviewed_by else None,
            "reviewed_at": evaluation.reviewed_at,
            "report_number": getattr(report, "report_number", None),
            "certificate_status": evaluation.certificate_status,
        })

    def _held_for_review_response(self, evaluation):
        """Release safeguard: a result awaiting human review is not shown
        to the employer (reviewers - admins - still see it)."""
        from api.evaluations.human_review_services import is_hidden_from

        if is_hidden_from(evaluation, self.request.user):
            return Response(
                {"detail": "This result is awaiting human review and will be released after approval.",
                 "code": "awaiting_human_review"},
                status=status.HTTP_403_FORBIDDEN,
            )
        return None

    @action(detail=True, methods=['get'], url_path='scoring-summary')
    def scoring_summary(self, request, id=None):
        evaluation = self.get_object()
        held = self._held_for_review_response(evaluation)
        if held is not None:
            return held
        summary = evaluation.session_summaries.select_related("rule_set").first()
        if summary is None:
            return Response({"detail": "No scoring summary has been generated yet."}, status=status.HTTP_404_NOT_FOUND)
        return Response(SessionEvaluationSummarySerializer(summary, context={"request": request}).data)

    @action(detail=True, methods=['get'], url_path='certificate')
    def certificate(self, request, id=None):
        evaluation = self.get_object()
        held = self._held_for_review_response(evaluation)
        if held is not None:
            return held
        cert = getattr(evaluation, "certificate", None)
        if cert is None or not cert.pdf_file:
            return Response({"detail": "No certificate has been generated yet."}, status=status.HTTP_404_NOT_FOUND)
        return Response({
            "certificate_id": cert.certificate_id,
            "pdf_url": request.build_absolute_uri(cert.pdf_file.url),
            "issued_at": cert.issued_at,
            "expires_at": cert.expires_at,
        })

    @action(detail=True, methods=['get'], url_path='response-results')
    def response_results(self, request, id=None):
        evaluation = self.get_object()
        held = self._held_for_review_response(evaluation)
        if held is not None:
            return held
        results = evaluation.response_results.select_related("rule_set", "question", "response").all()
        return Response(ResponseEvaluationResultSerializer(results, many=True, context={"request": request}).data)

    @action(detail=True, methods=['get'], url_path='competency-results')
    def competency_results(self, request, id=None):
        evaluation = self.get_object()
        held = self._held_for_review_response(evaluation)
        if held is not None:
            return held
        results = evaluation.competency_results.select_related("rule_set").all()
        return Response(CompetencyEvaluationResultSerializer(results, many=True).data)

    @action(detail=True, methods=['get'], url_path='readiness-legal-record')
    def readiness_legal_record(self, request, id=None):
        evaluation = self.get_object()
        held = self._held_for_review_response(evaluation)
        if held is not None:
            return held
        try:
            record = evaluation.readiness_legal_record
        except EvaluationReadinessDecisionRecord.DoesNotExist:
            record = None
        if record is None:
            return Response(
                {"detail": "No readiness legal record has been generated yet."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(EvaluationReadinessDecisionRecordSerializer(record).data)

    @action(detail=True, methods=['get'], url_path='assessment-results')
    def assessment_results(self, request, id=None):
        evaluation = self.get_object()
        held = self._held_for_review_response(evaluation)
        if held is not None:
            return held
        finalized_rating = self._has_finalized_rating(evaluation)
        if evaluation.status != 'COMPLETED' and not finalized_rating:
            return Response({'detail': 'Assessment results are available after completion.'}, status=409)
        transcript, conversation = self._transcript_and_conversation(evaluation)
        reports = evaluation.reports.select_related('generated_by').all()
        from .certificate_services import certificate_eligibility
        eligible, reason = certificate_eligibility(evaluation, evaluation.session_summaries.select_related('rule_set').first())
        return Response({
            'certificate_eligibility': {'eligible': eligible, 'reason': reason},
            'can_finalize': finalized_rating and CanManageEvaluation().has_object_permission(request, self, evaluation),
            'can_manage_exceptions': request.user.role in [Roles.ADMIN, Roles.SUPERADMIN],
            'evaluation': EvaluationSerializer(evaluation, context={'request': request}).data,
            'transcript': transcript,
            'conversation': conversation,
            'reports': EvaluationReportSerializer(reports, many=True, context={'request': request}).data,
            'corrections': [{
                'created_at': item.created_at, 'reason': item.reason,
                'recorded_by': item.corrected_by.get_full_name() if item.corrected_by else None,
            } for item in evaluation.evaluator_rating_corrections.select_related('corrected_by').order_by('created_at')],
        })

    @staticmethod
    def _has_finalized_rating(evaluation):
        """A scheduled assessment the evaluator has rated, and not cancelled."""
        return bool(
            evaluation.session_id and evaluation.session.is_scheduled_interview
            and getattr(evaluation, 'evaluator_rating', None)
            and evaluation.status != 'CANCELLED'
            and evaluation.session.status not in ('CANCELLED', 'EXPIRED', 'FAILED')
        )

    @staticmethod
    def _transcript_and_conversation(evaluation):
        """The AI interview's questions and answers, and a scheduled call's
        own turns - shared by Assessment Results and its transcript PDF."""
        transcript = []
        if evaluation.session_id:
            for question in evaluation.session.questions.prefetch_related('responses').order_by('question_order'):
                responses = list(question.responses.all())
                transcript.append({
                    'question': question.question_text,
                    'responses': [{
                        'original': response.original_transcript or response.transcript or response.text_response,
                        'language': response.transcript_language,
                        'translation': response.translated_transcript,
                        'translation_language': response.translation_target_language,
                    } for response in responses],
                })
        # Ratings alone never imply that dialogue was captured.
        if not any((response['original'] or '').strip() for item in transcript for response in item['responses']):
            transcript = []
        # A live call's own turns are what was actually said; the question
        # bank text a candidate turn was filed under may never have been asked.
        conversation = []
        if evaluation.session_id and evaluation.session.is_scheduled_interview:
            from api.live_calls.models import LiveCallSegment
            from api.live_calls.serializers import LiveCallSegmentSerializer
            conversation = LiveCallSegmentSerializer(
                LiveCallSegment.objects.filter(call__interview_session_id=evaluation.session_id), many=True,
            ).data
        return transcript, conversation

    @action(detail=True, methods=['get'], url_path='transcript-pdf')
    def transcript_pdf(self, request, id=None):
        """The interview transcript as a branded PDF (?lang=ar for Arabic)."""
        from django.http import HttpResponse

        from api.reports.services import EvaluationReportError, EvaluationReportService

        evaluation = self.get_object()
        held = self._held_for_review_response(evaluation)
        if held is not None:
            return held
        if evaluation.status != 'COMPLETED' and not self._has_finalized_rating(evaluation):
            return Response({'detail': 'Assessment results are available after completion.'}, status=409)
        transcript, conversation = self._transcript_and_conversation(evaluation)
        scheduled = bool(evaluation.session_id and evaluation.session.is_scheduled_interview and conversation)
        if not transcript and not scheduled:
            return Response({'detail': 'No captured dialogue for this assessment.'}, status=404)
        language = 'ar' if str(request.query_params.get('lang', '')).lower().startswith('ar') else 'en'
        try:
            pdf = EvaluationReportService.render_transcript_pdf(
                evaluation, transcript=transcript, conversation=conversation if scheduled else [], language=language,
            )
        except EvaluationReportError as exc:
            return Response({'detail': str(exc)}, status=503)
        response = HttpResponse(pdf, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{evaluation.public_id}-interview-transcript.pdf"'
        return response

    @action(detail=True, methods=['post'], url_path='finalize-scheduled')
    def finalize_scheduled(self, request, id=None):
        evaluation = self.get_object()
        try:
            finalize_scheduled_assessment(evaluation, actor=request.user)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=400)
        return Response(EvaluationSerializer(evaluation, context={'request': request}).data)

    @action(detail=True, methods=['get', 'post'], url_path='scheduled-outputs')
    def scheduled_outputs(self, request, id=None):
        evaluation = self.get_object()
        held = self._held_for_review_response(evaluation)
        if held is not None:
            return held
        if not evaluation.session_id or not evaluation.session.is_scheduled_interview:
            return Response({'detail': 'Only available for scheduled evaluator-led assessments.'}, status=400)
        can_manage = request.user.role in [Roles.ADMIN, Roles.SUPERADMIN]
        if request.method == 'POST':
            if not can_manage:
                raise PermissionDenied('Only administrators may record exception actions.')
            notes = request.data.get('notes', '')
            operation = request.data.get('operation')
            if operation not in ['request_correction', 'record_resolution'] or not isinstance(notes, str) or not notes.strip() or len(notes) > 10000:
                return Response({'detail': 'Choose a valid action and supply notes (maximum 10000 characters).'}, status=400)
            AuditLogService.log(
                user=request.user, action=AuditLogAction.EVALUATOR_RATING_SUBMITTED,
                category=AuditLogCategory.EVALUATION, resource=evaluation,
                description=f'Scheduled evaluation exception: {operation}',
                data={'operation': operation, 'notes': notes.strip()},
            )
            return Response({'detail': 'Exception action recorded.'})
        corrections = evaluation.evaluator_rating_corrections.select_related('corrected_by').order_by('created_at', 'pk')
        return Response({
            'can_manage_exceptions': can_manage,
            'certificate_status': evaluation.certificate_status,
            'certificate_url': EvaluationSerializer(evaluation, context={'request': request}).data.get('certificate_url'),
            'reports': [{
                'report_id': str(report.public_id),
                'report_number': report.report_number, 'report_status': report.report_status,
                'generated_at': report.generated_at,
                'pdf_url': request.build_absolute_uri(report.employer_pdf.url) if report.employer_pdf and report.report_status == 'ACTIVE' else None,
            } for report in evaluation.reports.all()],
            'corrections': [{
                'created_at': item.created_at, 'reason': item.reason,
                'recorded_by': item.corrected_by.get_full_name() if item.corrected_by else None,
                'previous_values': item.previous_values, 'corrected_values': item.corrected_values,
            } for item in corrections],
        })

    @action(detail=True, methods=['get', 'post'], url_path='evaluator-rating')
    def evaluator_rating(self, request, id=None):
        evaluation = self.get_object()

        if request.method == 'GET':
            rating = getattr(evaluation, "evaluator_rating", None)
            if rating is None:
                return Response(
                    {"detail": "No evaluator rating has been submitted yet."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            return Response(EvaluatorRatingSerializer(rating).data)

        serializer = EvaluatorRatingWriteSerializer(data=request.data, context={
            "not_applicable": not_applicable_score_fields(evaluation.session if evaluation.session_id else None),
        })
        serializer.is_valid(raise_exception=True)
        try:
            rating, created = submit_evaluator_rating(
                evaluation,
                ratings=serializer.validated_data,
                actor=request.user,
            )
        except ValueError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_409_CONFLICT)
        AuditLogService.log(
            user=request.user,
            action=AuditLogAction.EVALUATOR_RATING_SUBMITTED,
            category=AuditLogCategory.EVALUATION,
            description=f"Evaluator rating {'submitted' if created else 'updated'} for {evaluation.candidate.get_full_name()}",
            resource=evaluation,
            data=serializer.validated_data,
        )
        return Response(
            EvaluatorRatingSerializer(rating).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @action(detail=True, methods=['get', 'put'], url_path='evaluator-rating/draft')
    def evaluator_rating_draft(self, request, id=None):
        """SCH-07: the scorecard in progress. No scoring effect."""
        evaluation = self.get_object()
        if request.method == 'GET':
            draft = getattr(evaluation, 'evaluator_rating_draft', None)
            return Response({
                'data': draft.data if draft else {},
                'updated_at': draft.updated_at if draft else None,
            })
        data = request.data.get('data')
        if not isinstance(data, dict) or len(json.dumps(data)) > MAX_SCORECARD_DRAFT_BYTES:
            return Response({'detail': 'Send the draft as an object (maximum 100 KB).'}, status=400)
        try:
            draft = save_scorecard_draft(evaluation, data=data, actor=request.user)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response({'data': draft.data, 'updated_at': draft.updated_at})

    @action(detail=True, methods=['post'], url_path='evaluator-rating/correct')
    def correct_evaluator_rating(self, request, id=None):
        if request.user.role not in [Roles.ADMIN, Roles.SUPERADMIN]:
            raise PermissionDenied("Only administrators may authorize evaluator rating corrections.")
        evaluation = self.get_object()
        serializer = EvaluatorRatingWriteSerializer(data=request.data, context={
            "not_applicable": not_applicable_score_fields(evaluation.session if evaluation.session_id else None),
        })
        serializer.is_valid(raise_exception=True)
        reason = request.data.get("reason", "")
        if not isinstance(reason, str) or not reason.strip():
            return Response({"detail": "A correction reason is required."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            rating = correct_evaluator_rating(
                evaluation, ratings=serializer.validated_data, reason=reason, actor=request.user
            )
        except EvaluatorRating.DoesNotExist:
            return Response({"detail": "No evaluator rating exists to correct."}, status=status.HTTP_404_NOT_FOUND)
        AuditLogService.log(
            user=request.user, action=AuditLogAction.EVALUATOR_RATING_SUBMITTED,
            category=AuditLogCategory.EVALUATION,
            description=f"Authorized evaluator rating correction for {evaluation.candidate.get_full_name()}: {reason.strip()}",
            resource=evaluation,
            data={"reason": reason.strip(), "corrected_values": serializer.validated_data},
        )
        return Response(EvaluatorRatingSerializer(rating).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="generate-report")
    def generate_report(self, request, id=None):
        evaluation = self.get_object()
        try:
            report = EvaluationReportService.generate_for_evaluation(
                evaluation=evaluation,
                actor=request.user,
            )
        except EvaluationReportError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            EvaluationReportSerializer(report, context={"request": request}).data,
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get"], url_path="report")
    def report(self, request, id=None):
        evaluation = self.get_object()
        held = self._held_for_review_response(evaluation)
        if held is not None:
            return held
        report = evaluation.reports.filter(report_status="ACTIVE").select_related("generated_by").first()
        if report is None:
            return Response(
                {"detail": "No evaluation report has been generated yet."},
                status=status.HTTP_404_NOT_FOUND,
            )
        AuditLogService.log(
            user=request.user,
            action=AuditLogAction.REPORT_VIEWED,
            category=AuditLogCategory.EVALUATION,
            description=f"Latest report viewed for evaluation {evaluation.public_id}",
            resource=report,
            data={
                "evaluation_id": str(evaluation.public_id),
                "report_id": str(report.public_id),
                "report_number": report.report_number,
            },
            request=request,
        )
        return Response(EvaluationReportSerializer(report, context={"request": request}).data)

    @action(detail=False, methods=['get'])
    def upcoming(self, request):
        queryset = self.get_queryset().filter(
            status__in=[EvaluationStatus.SCHEDULED, EvaluationStatus.RESCHEDULED],
            scheduled_date__gte=timezone.now()
        ).order_by('scheduled_date')[:20]
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_UPCOMING_EVALUATIONS',
            category=AuditLogCategory.EVALUATION,
            description="Viewed upcoming evaluations",
            data={'count': queryset.count()},
            request=request
        )
        
        serializer = EvaluationListSerializer(queryset, many=True)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def past(self, request):
        queryset = self.get_queryset().filter(
            scheduled_date__lt=timezone.now()
        ).order_by('-scheduled_date')[:50]
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_PAST_EVALUATIONS',
            category=AuditLogCategory.EVALUATION,
            description="Viewed past evaluations",
            data={'count': queryset.count()},
            request=request
        )
        
        serializer = EvaluationListSerializer(queryset, many=True)
        return Response(serializer.data)
    
    @action(detail=False, methods=['get'])
    def my_evaluations(self, request):
        queryset = self.get_queryset().filter(created_by=request.user)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_MY_EVALUATIONS',
            category=AuditLogCategory.EVALUATION,
            description="Viewed evaluations created by user",
            data={'count': queryset.count()},
            request=request
        )
        
        serializer = EvaluationListSerializer(queryset, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['post'])
    def reschedule(self, request, id=None):
        evaluation = self.get_object()
        
        if evaluation.status not in [EvaluationStatus.SCHEDULED, EvaluationStatus.RESCHEDULED]:
            return Response(
                {'error': f'Cannot reschedule evaluation with status {evaluation.status}'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        serializer = EvaluationRescheduleSerializer(data=request.data)
        if serializer.is_valid():
            old_date = evaluation.scheduled_date
            new_date = serializer.validated_data['new_date']
            reason = serializer.validated_data.get('reason', '')

            if evaluation.evaluation_type == EvaluationType.INTERVIEW and evaluation.session_id:
                InterviewSessionService.reschedule_session(
                    evaluation.session,
                    scheduled_start_at=new_date,
                    actor=request.user,
                )
                evaluation.refresh_from_db()
                evaluation.session.expires_at = InterviewSession.build_expiry(
                    evaluation.duration_minutes,
                    anchor_time=new_date,
                )
                evaluation.session.token_expires_at = evaluation.session.expires_at
                evaluation.session.save(update_fields=["expires_at", "token_expires_at", "updated_at"])
                evaluation.status = EvaluationStatus.RESCHEDULED
                evaluation.scheduled_date = new_date
                evaluation.save(update_fields=["status", "scheduled_date", "updated_at"])
            else:
                evaluation.reschedule(new_date)
            
            AuditLogService.log(
                user=request.user,
                action=AuditLogAction.EVALUATION_RESCHEDULED,
                category=AuditLogCategory.EVALUATION,
                description=f"Evaluation rescheduled for candidate: {evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                resource=evaluation,
                data={
                    'candidate_name': f"{evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                    'old_date': old_date.isoformat() if old_date else None,
                    'new_date': new_date.isoformat() if new_date else None,
                    'reason': reason,
                    'rescheduled_by': request.user.email
                },
                request=request
            )
            
            send_evaluation_rescheduled_email(evaluation, old_date, request)
            
            return Response({
                'message': 'Evaluation rescheduled successfully',
                'old_date': old_date,
                'new_date': evaluation.scheduled_date,
                'evaluation': EvaluationSerializer(evaluation).data
            })
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @action(detail=True, methods=['post'])
    def cancel(self, request, id=None):
        evaluation = self.get_object()
        
        if evaluation.status in [
            EvaluationStatus.IN_PROGRESS,
            EvaluationStatus.COMPLETED,
            EvaluationStatus.CANCELLED,
        ]:
            return Response(
                {'error': f'Cannot cancel evaluation with status {evaluation.status}'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        serializer = EvaluationCancelSerializer(data=request.data)
        if serializer.is_valid():
            old_status = evaluation.status
            reason = serializer.validated_data.get('reason', '')

            if evaluation.evaluation_type == EvaluationType.INTERVIEW and evaluation.session_id:
                InterviewSessionService.cancel_session(
                    evaluation.session,
                    reason=reason,
                    actor=request.user,
                )
                evaluation.refresh_from_db()
            else:
                evaluation.cancel(reason=reason)
            
            AuditLogService.log(
                user=request.user,
                action=AuditLogAction.EVALUATION_CANCELLED,
                category=AuditLogCategory.EVALUATION,
                description=f"Evaluation cancelled for candidate: {evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                resource=evaluation,
                data={
                    'candidate_name': f"{evaluation.candidate_first_name} {evaluation.candidate_last_name}",
                    'old_status': old_status,
                    'new_status': evaluation.status,
                    'reason': reason,
                    'cancelled_by': request.user.email
                },
                request=request,
                severity=AuditLogSeverity.WARNING if reason else AuditLogSeverity.INFO
            )
            
            send_evaluation_cancelled_email(evaluation, request)
            
            return Response({
                'message': 'Evaluation cancelled successfully',
                'evaluation': EvaluationSerializer(evaluation).data
            })
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def _sync_interview_session_after_update(self, *, evaluation, old_scheduled_date, old_duration_minutes, actor):
        if evaluation.evaluation_type != EvaluationType.INTERVIEW or not evaluation.session_id:
            return

        scheduled_changed = old_scheduled_date != evaluation.scheduled_date
        duration_changed = old_duration_minutes != evaluation.duration_minutes
        session = evaluation.session

        if scheduled_changed:
            InterviewSessionService.reschedule_session(
                session,
                scheduled_start_at=evaluation.scheduled_date,
                actor=actor,
            )
            evaluation.refresh_from_db()
            evaluation.status = EvaluationStatus.RESCHEDULED

        if scheduled_changed or duration_changed:
            session.expires_at = InterviewSession.build_expiry(
                evaluation.duration_minutes,
                anchor_time=evaluation.scheduled_date,
            )
            session.token_expires_at = session.expires_at
            session.save(update_fields=["expires_at", "token_expires_at", "updated_at"])

        if scheduled_changed or duration_changed:
            evaluation.save(update_fields=["status", "scheduled_date", "duration_minutes", "updated_at"])

class CertificateVerifyView(APIView):
    """GET /evaluations/certificates/verify/{verification_id} - public QR
    verification, mirroring api/contracts/views.py's agreement_verify.
    No auth, and only the fields already printed on the certificate
    itself - this lets a holder confirm a PDF/printed copy is genuine,
    not a general-purpose evaluation lookup.

    Looked up by the opaque verification_id (a UUID), not the
    human-readable certificate_id - certificate_id is sequential
    (ML-YYYY-NNNNNN) and would let this endpoint be enumerated to
    discover other candidates' names/certificate status (Knowledge Layer
    security spec v1.1 section 6.2: verification identifiers must be
    non-sequential and non-guessable)."""

    permission_classes = [AllowAny]

    def get(self, request, verification_id):
        try:
            uuid.UUID(str(verification_id))
        except ValueError:
            return Response({"detail": "No certificate found for this ID."}, status=status.HTTP_404_NOT_FOUND)
        certificate = Certificate.objects.filter(verification_id=verification_id).select_related("evaluation").first()
        if certificate is None:
            # CER-04: the QR code of an earlier version of a re-issued
            # certificate. It reads Superseded, with that earlier PDF's hash.
            from .models import RetiredCertificateVerification

            retired = RetiredCertificateVerification.objects.filter(
                verification_id=verification_id,
            ).select_related("certificate__candidate").first()
            if retired is not None:
                return Response({
                    "certificate_id": retired.certificate.certificate_id,
                    "candidate_name": retired.certificate.candidate.get_full_name(),
                    "issued_at": retired.issued_at,
                    "expires_at": None,
                    "status": "TEST_DOCUMENT" if retired.certificate.is_test_document else "SUPERSEDED",
                    "pdf_hash": retired.pdf_hash,
                    "replaced_at": retired.replaced_at,
                })
        if certificate is None or not certificate.pdf_file:
            return Response({"detail": "No certificate found for this ID."}, status=status.HTTP_404_NOT_FOUND)

        certificate_status = certificate.evaluation.certificate_status
        is_expired = bool(certificate.expires_at and certificate.expires_at < timezone.now())
        if certificate.is_test_document:
            display_status = "TEST_DOCUMENT"
        elif certificate_status == CertificateStatus.REVOKED:
            display_status = "REVOKED"
        elif certificate_status == CertificateStatus.SUPERSEDED:
            display_status = "SUPERSEDED"
        elif is_expired:
            display_status = "EXPIRED"
        else:
            display_status = "VALID"
        return Response({
            "certificate_id": certificate.certificate_id,
            "candidate_name": certificate.candidate.get_full_name(),
            "issued_at": certificate.issued_at,
            "expires_at": certificate.expires_at,
            "status": display_status,
            "pdf_hash": certificate.pdf_hash,
            "replaced_at": None,
        })


class ScoringRuleSetViewSet(PublicIdLookupMixin, viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated, RequireSetEvaluation]
    serializer_class = ScoringRuleSetSerializer

    def get_queryset(self):
        queryset = ScoringRuleSet.objects.prefetch_related("rules").all()
        user = self.request.user
        if user.role not in [Roles.ADMIN, Roles.SUPERADMIN]:
            if user.role == Roles.B2B and hasattr(user, "company_profile") and user.company_profile:
                queryset = queryset.filter(company=user.company_profile.company)
            elif user.role == Roles.B2B_TEAM_MEMBER and hasattr(user, "team_member_profile") and user.team_member_profile:
                queryset = queryset.filter(company=user.team_member_profile.company)
            elif user.role == Roles.B2C:
                queryset = queryset.filter(created_by=user, company__isnull=True)
            else:
                queryset = queryset.none()
        role_code = self.request.query_params.get("role_code")
        if role_code:
            queryset = queryset.filter(role_code=role_code)
        evaluation_tier = self.request.query_params.get("evaluation_tier")
        if evaluation_tier:
            queryset = queryset.filter(evaluation_tier=evaluation_tier)
        is_active = self.request.query_params.get("is_active")
        if is_active in {"true", "false"}:
            queryset = queryset.filter(is_active=is_active == "true")
        return queryset

    def create(self, request, *args, **kwargs):
        if request.user.role not in [Roles.ADMIN, Roles.SUPERADMIN, Roles.B2B, Roles.B2C]:
            raise PermissionDenied("You do not have permission to create scoring rule sets")
        return super().create(request, *args, **kwargs)

    def update(self, request, *args, **kwargs):
        if request.user.role not in [Roles.ADMIN, Roles.SUPERADMIN, Roles.B2B, Roles.B2C]:
            raise PermissionDenied("You do not have permission to update scoring rule sets")
        return super().update(request, *args, **kwargs)

    def destroy(self, request, *args, **kwargs):
        if request.user.role not in [Roles.ADMIN, Roles.SUPERADMIN]:
            raise PermissionDenied("Only admins can delete scoring rule sets")
        return super().destroy(request, *args, **kwargs)
    
    @action(detail=False, methods=['get'])
    def for_candidate(self, request):
        candidate_id = request.query_params.get('candidate_id')
        if not candidate_id:
            return Response(
                {'error': 'candidate_id parameter is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        queryset = filter_by_identifier(self.get_queryset(), "candidate", candidate_id)
        
        AuditLogService.log(
            user=request.user,
            action='VIEW_CANDIDATE_EVALUATIONS',
            category=AuditLogCategory.EVALUATION,
            description=f"Viewed evaluations for candidate ID: {candidate_id}",
            data={'candidate_id': candidate_id, 'count': queryset.count()},
            request=request
        )
        
        serializer = EvaluationListSerializer(queryset, many=True)
        return Response(serializer.data)
