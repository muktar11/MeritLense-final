import random
import re
from datetime import date

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from api.audit.models import AuditLog
from api.audit.services import AuditLogService
from api.core.constants import AuditLogAction, AuditLogCategory
from api.core.permisssions import IsSuperAdmin
from api.core.public_ids import PublicIdLookupMixin, filter_by_identifier, get_by_identifier

from .models import Commission, CommissionRateAmendment, Influencer, InfluencerAgreement, InfluencerLink, InfluencerProfile, Payout, Referral
from .onboarding import (
    LinkError, LinkService, OnboardingError, OnboardingService, agreement_pdf_bytes, format_rate,
    referral_qr_png, render_agreement_html,
)
from .secure_files import mask_iban, read_decrypted
from .serializers import (
    CommissionNoteSerializer, CommissionRateAmendmentSerializer, CommissionSerializer, CountersignSerializer, InfluencerAgreementSerializer,
    InfluencerProfileAdminSerializer, InfluencerSerializer, ManualReferralSerializer, PayoutCreateSerializer,
    PayoutSerializer, ReassignReferralSerializer, ReferralSerializer, ReviewSerializer, SignSerializer,
    RegistrationSubmitSerializer,
)
from .services import CommissionService, PayoutService, ReferralService
from .statements import build_statement, statement_csv, statement_pdf

# Commission and payout figures are money owed to third parties - SuperAdmin
# only, the same sensitivity as deal records and package requests.
PERMISSIONS = [IsAuthenticated, IsSuperAdmin]


def _get_influencer(value):
    try:
        return get_by_identifier(Influencer.objects.all(), value)
    except Influencer.DoesNotExist:
        raise ValidationError({"influencer": "Influencer not found."})


def _suggest_code(name):
    letters = re.sub(r"[^A-Za-z0-9]", "", (name or "").split(" ")[0]).upper()[:8] or "REF"
    for _ in range(50):
        code = f"{letters}{random.randint(10, 99)}"
        if not Influencer.objects.filter(code=code).exists():
            return code
    return f"{letters}{random.randint(1000, 9999)}"


class InfluencerViewSet(PublicIdLookupMixin, viewsets.ModelViewSet):
    permission_classes = PERMISSIONS
    serializer_class = InfluencerSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Influencer.objects.none()
        qs = Influencer.objects.annotate(
            referred_count=Count("referrals", distinct=True),
            purchasing_count=Count(
                "commissions",
                filter=Q(commissions__status__in=[Commission.PENDING, Commission.PAID, Commission.TO_RECOVER]),
                distinct=True,
            ),
        ).order_by("-is_active", "name")
        search = (self.request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(email__icontains=search) | Q(code__icontains=search))
        return qs

    def _audit(self, influencer, verb):
        AuditLogService.log(
            user=self.request.user,
            action=AuditLogAction.INFLUENCER_SAVED,
            category=AuditLogCategory.BILLING,
            description=f"Influencer {verb}: {influencer.name} ({influencer.code}, {influencer.rates_display})",
            resource=influencer,
            data={"code": influencer.code,
                  "b2b_commission_rate": str(influencer.b2b_commission_rate) if influencer.b2b_commission_rate is not None else None,
                  "b2c_commission_rate": str(influencer.b2c_commission_rate) if influencer.b2c_commission_rate is not None else None,
                  "is_active": influencer.is_active},
            request=self.request,
        )

    def perform_create(self, serializer):
        """A new influencer is an invitation: the link stays inactive until
        onboarding completes (see onboarding.py)."""
        code = serializer.validated_data.get("code") or _suggest_code(serializer.validated_data.get("name"))
        with transaction.atomic():
            influencer = serializer.save(
                code=code, created_by=self.request.user, is_active=False, onboarding_status=Influencer.INVITED,
            )
            self._audit(influencer, "invited")
            OnboardingService.invite(influencer, actor=self.request.user, request=self.request)

    def perform_update(self, serializer):
        data = serializer.validated_data
        if "code" in data and not data["code"]:
            data.pop("code")
        old_b2b = serializer.instance.b2b_commission_rate
        old_b2c = serializer.instance.b2c_commission_rate
        with transaction.atomic():
            influencer = serializer.save()
            self._audit(influencer, "updated")
            if (influencer.b2b_commission_rate, influencer.b2c_commission_rate) != (old_b2b, old_b2c):
                OnboardingService.rates_changed(influencer, old_b2b, old_b2c,
                                                actor=self.request.user, request=self.request)

    @action(detail=True, methods=["get"])
    def qr(self, request, id=None):
        influencer = self.get_object()
        if not influencer.is_activated:
            return Response(
                {"detail": "The QR code is available once the influencer's referral link has been activated."},
                status=status.HTTP_409_CONFLICT,
            )
        response = HttpResponse(referral_qr_png(influencer), content_type="image/png")
        response["Content-Disposition"] = f'attachment; filename="meritlense-referral-{influencer.code}.png"'
        return response

    @action(detail=False, methods=["get"], url_path="suggest-code")
    def suggest_code(self, request):
        return Response({"code": _suggest_code(request.query_params.get("name", ""))})

    # --- onboarding -------------------------------------------------------------
    @action(detail=True, methods=["get"])
    def onboarding(self, request, id=None):
        """Everything about the influencer's onboarding: the submitted
        details (decrypted), agreements, links and the audit trail."""
        influencer = self.get_object()
        profile = InfluencerProfile.objects.filter(influencer=influencer).first()
        if profile is not None:
            AuditLogService.log(
                user=request.user, action=AuditLogAction.INFLUENCER_DATA_VIEWED, category=AuditLogCategory.BILLING,
                description=f"Identity and bank details viewed: {influencer.name}", resource=influencer, request=request,
            )
        content_type = ContentType.objects.get_for_model(Influencer)
        events = AuditLog.objects.filter(resource_type=content_type, resource_id=influencer.id).order_by("-created_at")[:300]
        links = influencer.links.all()[:50]
        return Response({
            "influencer": InfluencerSerializer(influencer).data,
            "profile": InfluencerProfileAdminSerializer(profile).data if profile else None,
            "agreements": InfluencerAgreementSerializer(
                influencer.agreements.select_related("company_signed_by").prefetch_related(
                    "amendments__changed_by", "amendments__agreement",
                ), many=True,
            ).data,
            # Every rate amendment, including those of an influencer activated
            # directly (no signed agreement to attach them to).
            "rate_amendments": CommissionRateAmendmentSerializer(
                influencer.rate_amendments.select_related("agreement", "changed_by"), many=True,
            ).data,
            "links": [
                {
                    "purpose": link.purpose,
                    "created_at": link.created_at,
                    "expires_at": link.expires_at,
                    "used_at": link.used_at,
                    "revoked_at": link.revoked_at,
                    "usable": link.is_usable,
                }
                for link in links
            ],
            "events": [
                {
                    "action": e.action,
                    "description": e.description,
                    "user_email": e.user_email or None,
                    "ip_address": e.ip_address,
                    "created_at": e.created_at,
                }
                for e in events
            ],
        })

    @action(detail=True, methods=["get"], url_path="id-document")
    def id_document(self, request, id=None):
        influencer = self.get_object()
        profile = InfluencerProfile.objects.filter(influencer=influencer).first()
        if profile is None or not profile.id_document:
            return Response({"detail": "No identity document has been submitted."}, status=status.HTTP_404_NOT_FOUND)
        content = read_decrypted(profile.id_document)
        AuditLogService.log(
            user=request.user, action=AuditLogAction.INFLUENCER_DATA_VIEWED, category=AuditLogCategory.BILLING,
            description=f"Identity document opened: {influencer.name}", resource=influencer, request=request,
            data={"sha256": profile.id_document_sha256},
        )
        response = HttpResponse(content, content_type=profile.id_document_content_type or "application/octet-stream")
        extension = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}.get(profile.id_document_content_type, "bin")
        response["Content-Disposition"] = f'inline; filename="identity-{influencer.code}.{extension}"'
        response["Cache-Control"] = "no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response

    def _onboarding_call(self, fn):
        try:
            fn()
        except OnboardingError as exc:
            raise ValidationError({"detail": str(exc)})
        influencer = Influencer.objects.get(pk=self.get_object().pk)
        return Response(InfluencerSerializer(influencer).data)

    @action(detail=True, methods=["post"])
    def review(self, request, id=None):
        influencer = self.get_object()
        serializer = ReviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        return self._onboarding_call(lambda: OnboardingService.review(
            influencer, section=data["section"], decision=data["decision"], note=data["note"],
            actor=request.user, request=request,
        ))

    @action(detail=True, methods=["post"], url_path="resend-invitation")
    def resend_invitation(self, request, id=None):
        influencer = self.get_object()
        return self._onboarding_call(
            lambda: OnboardingService.invite(influencer, actor=request.user, request=request, resend=True)
        )

    @action(detail=True, methods=["post"], url_path="resend-signing-link")
    def resend_signing_link(self, request, id=None):
        influencer = self.get_object()
        return self._onboarding_call(
            lambda: OnboardingService.resend_signing_link(influencer, actor=request.user, request=request)
        )


class InfluencerAgreementViewSet(PublicIdLookupMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = PERMISSIONS
    serializer_class = InfluencerAgreementSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return InfluencerAgreement.objects.none()
        qs = InfluencerAgreement.objects.select_related("influencer", "company_signed_by").prefetch_related(
            "amendments__changed_by", "amendments__agreement",
        )
        return filter_by_identifier(qs, "influencer", self.request.query_params.get("influencer"))

    @action(detail=True, methods=["get"])
    def pdf(self, request, id=None):
        agreement = self.get_object()
        response = HttpResponse(agreement_pdf_bytes(agreement), content_type="application/pdf")
        suffix = "signed" if agreement.status == InfluencerAgreement.COMPLETED else "for-signature"
        response["Content-Disposition"] = f'attachment; filename="{agreement.reference}-{suffix}.pdf"'
        response["Cache-Control"] = "no-store"
        return response

    @action(detail=True, methods=["post"])
    def countersign(self, request, id=None):
        agreement = self.get_object()
        serializer = CountersignSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            OnboardingService.countersign(
                agreement, representative_name=serializer.validated_data["representative_name"],
                position=serializer.validated_data["position"], actor=request.user, request=request,
            )
        except OnboardingError as exc:
            raise ValidationError({"detail": str(exc)})
        agreement.refresh_from_db()
        return Response(InfluencerAgreementSerializer(agreement).data)


class CommissionRateAmendmentViewSet(PublicIdLookupMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                                     viewsets.GenericViewSet):
    """Every commission rate change made while the influencer's link was
    live, with the amendment PDF sent to them (agreement §3.6 / §13)."""
    permission_classes = PERMISSIONS
    serializer_class = CommissionRateAmendmentSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return CommissionRateAmendment.objects.none()
        qs = CommissionRateAmendment.objects.select_related("influencer", "agreement", "changed_by")
        return filter_by_identifier(qs, "influencer", self.request.query_params.get("influencer"))

    @action(detail=True, methods=["get"])
    def pdf(self, request, id=None):
        amendment = self.get_object()
        response = HttpResponse(read_decrypted(amendment.pdf), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{amendment.reference}.pdf"'
        response["Cache-Control"] = "no-store"
        return response


# --- Public onboarding endpoints (the influencer has no account) -------------
# The token travels in the request body, never in the API URL, so it does
# not end up in server access logs.

ALLOWED_DOCUMENT_TYPES = {
    b"%PDF": "application/pdf",
    b"\x89PNG": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
}


def _sniff(content):
    for magic, content_type in ALLOWED_DOCUMENT_TYPES.items():
        if content.startswith(magic):
            return content_type
    return None


def _link_error_response(exc):
    messages = {
        "invalid": "This link is not valid. Please use the latest link we emailed you.",
        "expired": "This link has expired. Contact MeritLense at info@meritlense.com to receive a new one.",
        "used": "This link has already been used.",
        "revoked": "This link has been replaced by a newer one. Please use the latest link we emailed you.",
    }
    return Response(
        {"code": exc.code, "detail": messages.get(exc.code, messages["invalid"])},
        status=status.HTTP_404_NOT_FOUND if exc.code == "invalid" else status.HTTP_410_GONE,
    )


class _PublicOnboardingView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    purpose = None

    def resolve(self, request):
        return LinkService.resolve((request.data.get("token") or "").strip(), self.purpose)


class RegistrationContextView(_PublicOnboardingView):
    """POST {token} -> what the registration form needs."""
    purpose = InfluencerLink.REGISTER

    def post(self, request):
        try:
            link = self.resolve(request)
        except LinkError as exc:
            return _link_error_response(exc)
        influencer = link.influencer
        editable = OnboardingService.editable_sections(influencer)
        profile = InfluencerProfile.objects.filter(influencer=influencer).first()
        values = None
        if profile is not None:
            values = {
                "full_legal_name": profile.full_legal_name,
                "nationality": profile.nationality,
                "country_of_residence": profile.country_of_residence,
                "phone": profile.phone,
                "id_document_type": profile.id_document_type,
                "id_document_name": profile.id_document_name,
                "bank_account_holder": profile.bank_account_holder,
                "bank_name": profile.bank_name,
                "bank_country": profile.bank_country,
                "iban_masked": mask_iban(profile.iban),
                "swift_bic": profile.swift_bic,
            }
        return Response({
            "name": influencer.name,
            "email": influencer.email,
            "phone": influencer.phone,
            "b2b_commission_rate": format_rate(influencer.b2b_commission_rate) if influencer.b2b_commission_rate is not None else None,
            "b2c_commission_rate": format_rate(influencer.b2c_commission_rate) if influencer.b2c_commission_rate is not None else None,
            "status": influencer.onboarding_status,
            "expires_at": link.expires_at,
            "sections": {
                "identity": {
                    "editable": editable["identity"],
                    "status": profile.identity_status if profile else None,
                    "note": profile.identity_note if profile else "",
                },
                "bank": {
                    "editable": editable["bank"],
                    "status": profile.bank_status if profile else None,
                    "note": profile.bank_note if profile else "",
                },
            },
            "values": values,
            "document_types": [{"value": v, "label": label} for v, label in InfluencerProfile.DOC_CHOICES],
            "max_document_mb": _max_document_bytes() // (1024 * 1024),
        })


def _max_document_bytes():
    return int(getattr(settings, "REFERRAL_ID_DOCUMENT_MAX_BYTES", 10 * 1024 * 1024))


class RegistrationSubmitView(_PublicOnboardingView):
    """POST multipart {token, ...details, id_document} -> PENDING_REVIEW."""
    purpose = InfluencerLink.REGISTER
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        try:
            link = self.resolve(request)
        except LinkError as exc:
            return _link_error_response(exc)
        sections = OnboardingService.editable_sections(link.influencer)
        serializer = RegistrationSubmitSerializer(data=request.data, sections=sections)
        serializer.is_valid(raise_exception=True)

        document = None
        upload = request.FILES.get("id_document")
        if upload is not None and sections["identity"]:
            if upload.size > _max_document_bytes():
                raise ValidationError({"id_document": f"The file is larger than {_max_document_bytes() // (1024 * 1024)} MB."})
            content = upload.read()
            content_type = _sniff(content)
            if content_type is None:
                raise ValidationError({"id_document": "Upload a PDF, JPG or PNG file."})
            document = (content, upload.name or "identity", content_type)
        try:
            OnboardingService.submit(link, serializer.validated_data, document, request=request)
        except OnboardingError as exc:
            raise ValidationError({"detail": str(exc)})
        return Response({"status": "submitted"}, status=status.HTTP_201_CREATED)


class SigningContextView(_PublicOnboardingView):
    """POST {token} -> the agreement to review."""
    purpose = InfluencerLink.SIGN

    def post(self, request):
        try:
            link = self.resolve(request)
            agreement = link.agreement
            if agreement is None or agreement.status != InfluencerAgreement.AWAITING_INFLUENCER:
                raise LinkError("revoked")
        except LinkError as exc:
            return _link_error_response(exc)
        return Response({
            "reference": agreement.reference,
            "version": agreement.version,
            "name": link.influencer.name,
            "full_legal_name": agreement.terms.get("full_legal_name", ""),
            "b2b_commission_rate": agreement.terms.get("b2b_commission_rate"),
            "b2c_commission_rate": agreement.terms.get("b2c_commission_rate"),
            "commission_rate": agreement.terms.get("commission_rate"),
            "expires_at": link.expires_at,
            "html": render_agreement_html(agreement),
        })


class SigningPdfView(_PublicOnboardingView):
    """POST {token} -> the agreement PDF for review."""
    purpose = InfluencerLink.SIGN

    def post(self, request):
        try:
            link = self.resolve(request)
            agreement = link.agreement
            if agreement is None or agreement.status != InfluencerAgreement.AWAITING_INFLUENCER:
                raise LinkError("revoked")
        except LinkError as exc:
            return _link_error_response(exc)
        response = HttpResponse(agreement_pdf_bytes(agreement), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{agreement.reference}.pdf"'
        response["Cache-Control"] = "no-store"
        return response


class SigningSubmitView(_PublicOnboardingView):
    """POST {token, signature_name, accept} -> signed by the influencer."""
    purpose = InfluencerLink.SIGN

    def post(self, request):
        try:
            link = self.resolve(request)
        except LinkError as exc:
            return _link_error_response(exc)
        serializer = SignSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            agreement = OnboardingService.sign(link, signature_name=serializer.validated_data["signature_name"], request=request)
        except LinkError as exc:
            return _link_error_response(exc)
        except OnboardingError as exc:
            raise ValidationError({"signature_name": str(exc)})
        return Response({"status": "signed", "reference": agreement.reference})


class ReferralViewSet(PublicIdLookupMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = PERMISSIONS
    serializer_class = ReferralSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Referral.objects.none()
        qs = Referral.objects.select_related("influencer", "user", "commission")
        qs = filter_by_identifier(qs, "influencer", self.request.query_params.get("influencer"))
        search = (self.request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(customer_name__icontains=search) | Q(user__email__icontains=search))
        return qs.order_by("-created_at")

    def create(self, request):
        serializer = ManualReferralSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        influencer = _get_influencer(serializer.validated_data["influencer"])
        user = get_user_model().objects.filter(email__iexact=serializer.validated_data["customer_email"]).first()
        if user is None:
            raise ValidationError({"customer_email": "No account with this email address."})
        try:
            referral = ReferralService.attach_manually(
                influencer=influencer, user=user, actor=request.user, note=serializer.validated_data["note"],
            )
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)})
        return Response(ReferralSerializer(referral).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"])
    def reassign(self, request, id=None):
        referral = self.get_object()
        serializer = ReassignReferralSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        influencer = _get_influencer(serializer.validated_data["influencer"])
        try:
            referral = ReferralService.reassign(
                referral=referral, influencer=influencer, actor=request.user, note=serializer.validated_data["note"],
            )
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)})
        return Response(ReferralSerializer(referral).data)


class CommissionViewSet(PublicIdLookupMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = PERMISSIONS
    serializer_class = CommissionSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Commission.objects.none()
        qs = Commission.objects.select_related("influencer", "referral", "referral__user", "payout")
        qs = filter_by_identifier(qs, "influencer", self.request.query_params.get("influencer"))
        wanted = (self.request.query_params.get("status") or "").upper()
        now = timezone.now()
        if wanted == Commission.PAYABLE:
            qs = qs.filter(status=Commission.PENDING, payable_at__lte=now)
        elif wanted == Commission.PENDING:
            qs = qs.filter(status=Commission.PENDING, payable_at__gt=now)
        elif wanted == "UNPAID":
            qs = qs.filter(status=Commission.PENDING)
        elif wanted:
            qs = qs.filter(status=wanted)
        return qs.order_by("-purchased_at")

    @action(detail=True, methods=["post"])
    def cancel(self, request, id=None):
        serializer = CommissionNoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            commission = CommissionService.cancel(self.get_object(), actor=request.user, reason=serializer.validated_data["reason"])
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)})
        return Response(CommissionSerializer(commission).data)

    @action(detail=True, methods=["post"], url_path="mark-recovered")
    def mark_recovered(self, request, id=None):
        serializer = CommissionNoteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            commission = CommissionService.mark_recovered(self.get_object(), actor=request.user, note=serializer.validated_data["reason"])
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)})
        return Response(CommissionSerializer(commission).data)


class PayoutViewSet(PublicIdLookupMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    permission_classes = PERMISSIONS
    serializer_class = PayoutSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Payout.objects.none()
        qs = Payout.objects.select_related("influencer", "created_by")
        return filter_by_identifier(qs, "influencer", self.request.query_params.get("influencer"))

    def create(self, request):
        serializer = PayoutCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        influencer = _get_influencer(data["influencer"])
        commissions = []
        for value in data["commission_ids"]:
            try:
                commissions.append(get_by_identifier(Commission.objects.select_related("referral"), value))
            except Commission.DoesNotExist:
                raise ValidationError({"commission_ids": f"Commission {value} not found."})
        if data["paid_on"] > timezone.localdate():
            raise ValidationError({"paid_on": "The payment date cannot be in the future."})
        try:
            payout = PayoutService.record(
                influencer=influencer, commissions=commissions, paid_on=data["paid_on"], method=data["method"],
                reference=data["reference"], note=data["note"], actor=request.user,
            )
        except ValueError as exc:
            raise ValidationError({"detail": str(exc)})
        return Response(PayoutSerializer(payout).data, status=status.HTTP_201_CREATED)


def _parse_date(value, field):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValidationError({field: "Use YYYY-MM-DD."})


class StatementView(APIView):
    """GET ?start=YYYY-MM-DD&end=YYYY-MM-DD[&influencer=<id>][&export=pdf|csv]
    Defaults to the current calendar month."""
    permission_classes = PERMISSIONS

    def get(self, request):
        today = timezone.localdate()
        start = _parse_date(request.query_params.get("start"), "start") if request.query_params.get("start") else today.replace(day=1)
        end = _parse_date(request.query_params.get("end"), "end") if request.query_params.get("end") else today
        if end < start:
            raise ValidationError({"end": "The end date must be on or after the start date."})
        influencer = _get_influencer(request.query_params["influencer"]) if request.query_params.get("influencer") else None

        statement = build_statement(influencer, start, end)
        export = (request.query_params.get("export") or "").lower()
        name = f"influencer-statement-{influencer.code if influencer else 'all'}-{start:%Y%m%d}-{end:%Y%m%d}"
        if export == "csv":
            response = HttpResponse(statement_csv(statement), content_type="text/csv; charset=utf-8")
            response["Content-Disposition"] = f'attachment; filename="{name}.csv"'
            return response
        if export == "pdf":
            response = HttpResponse(statement_pdf(statement, influencer), content_type="application/pdf")
            response["Content-Disposition"] = f'attachment; filename="{name}.pdf"'
            return response
        return Response(statement)
