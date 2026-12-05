import io
import random
import re
from datetime import date

from django.contrib.auth import get_user_model
from django.db.models import Count, Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from api.audit.services import AuditLogService
from api.core.constants import AuditLogAction, AuditLogCategory
from api.core.permisssions import IsSuperAdmin
from api.core.public_ids import PublicIdLookupMixin, filter_by_identifier, get_by_identifier

from .models import Commission, Influencer, Payout, Referral
from .serializers import (
    CommissionNoteSerializer, CommissionSerializer, InfluencerSerializer, ManualReferralSerializer,
    PayoutCreateSerializer, PayoutSerializer, ReassignReferralSerializer, ReferralSerializer,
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
            description=f"Influencer {verb}: {influencer.name} ({influencer.code}, {influencer.commission_rate}%)",
            resource=influencer,
            data={"code": influencer.code, "commission_rate": str(influencer.commission_rate), "is_active": influencer.is_active},
            request=self.request,
        )

    def perform_create(self, serializer):
        code = serializer.validated_data.get("code") or _suggest_code(serializer.validated_data.get("name"))
        influencer = serializer.save(code=code, created_by=self.request.user)
        self._audit(influencer, "added")

    def perform_update(self, serializer):
        data = serializer.validated_data
        if "code" in data and not data["code"]:
            data.pop("code")
        influencer = serializer.save()
        self._audit(influencer, "updated")

    @action(detail=True, methods=["get"])
    def qr(self, request, id=None):
        import qrcode

        influencer = self.get_object()
        img = qrcode.make(influencer.referral_url, box_size=12, border=3)
        buffer = io.BytesIO()
        img.save(buffer, format="PNG")
        response = HttpResponse(buffer.getvalue(), content_type="image/png")
        response["Content-Disposition"] = f'attachment; filename="meritlense-referral-{influencer.code}.png"'
        return response

    @action(detail=False, methods=["get"], url_path="suggest-code")
    def suggest_code(self, request):
        return Response({"code": _suggest_code(request.query_params.get("name", ""))})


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
