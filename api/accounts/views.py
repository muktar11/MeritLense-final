from datetime import timedelta
import logging
import secrets
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, MultiPartParser, JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import AllowAny
from django.utils import timezone
from rest_framework.permissions import IsAuthenticated
from drf_spectacular.utils import OpenApiExample, OpenApiResponse, PolymorphicProxySerializer, extend_schema, inline_serializer
from rest_framework import serializers
from api.audit.services import AuditLogService
from api.core.constants import AdminPermissions, AuditLogAction, AuditLogCategory, AuditLogSeverity, CompanyTeamPermissions, DocumentStatus, Roles
from api.core.permisssions import CanVerifyDocuments, IsAdminOrSuperAdmin, IsB2BTeamMember, IsB2BUser, IsB2BUserOrTeamMember, IsEmployer, IsOwnerOrAdmin, IsSuperAdmin, get_user_company
from api.core.public_ids import get_by_identifier
from api.referrals.services import ReferralService
from .models import BusinessAddress, Company, CompanyDocumentRequest, TeamInvitation, TeamMemberProfile, User, IndividualEmployerProfile, CompanyEmployerProfile, AdminProfile
from .serializers import (
    BusinessAddressSerializer,
    AcceptInvitationSerializer,
    AdminProfileSerializer,
    AdminUserSerializer,
    B2CRegistrationSerializer, 
    B2BRegistrationSerializer,
    ChangePasswordSerializer,
    CompanyProfileSerializer,
    CompanySerializer,
    CreateAdminSerializer,
    CustomTokenObtainPairSerializer,
    DocumentVerificationSerializer,
    EmailVerificationSerializer,
    EmployerListSerializer,
    ForgotPasswordSerializer,
    IndividualProfileSerializer,
    InviteTeamMemberSerializer,
    ProfileSerializer,
    ResendVerificationSerializer,
    ResetPasswordSerializer,
    TeamInvitationSerializer,
    TeamMemberProfileSerializer,
    TeamMemberUpdateSerializer,
    UserStatusUpdateSerializer
)
from .utils import (
    send_password_reset_email, send_password_reset_confirmation_email, send_verification_email, send_team_invitation_email,
    send_admin_credentials_email, send_employer_welcome_email, invalidate_user_sessions,
    send_welcome_email, send_account_approved_email, send_account_rejected_email, send_license_received_email,
    send_document_request_email, send_admin_contact_email, notify_superadmins,
)
import random

logger = logging.getLogger(__name__)


class StandardResultsSetPagination(PageNumberPagination):
    page_size = 20
    page_size_query_param = 'page_size'
    max_page_size = 100


message_response_serializer = inline_serializer(
    name="MessageResponse",
    fields={
        "message": serializers.CharField(),
    },
)

error_response_serializer = inline_serializer(
    name="ErrorResponse",
    fields={
        "error": serializers.CharField(required=False),
        "detail": serializers.CharField(required=False),
    },
)

validate_reset_token_request_serializer = inline_serializer(
    name="ValidateResetTokenRequest",
    fields={
        "token": serializers.CharField(),
    },
)

profile_document_upload_request_serializer = inline_serializer(
    name="ProfileDocumentUploadRequest",
    fields={
        "document_type": serializers.ChoiceField(
            choices=["id", "resume", "additional", "registration", "license", "tax"]
        ),
        "document": serializers.FileField(),
    },
)

profile_update_request_serializer = PolymorphicProxySerializer(
    component_name="ProfileUpdateRequest",
    serializers=[
        inline_serializer(
            name="B2CProfileUpdateRequest",
            fields={
                "first_name": serializers.CharField(required=False),
                "last_name": serializers.CharField(required=False),
                "passport_id": serializers.CharField(required=False),
                "phone_number": serializers.CharField(required=False),
                "date_of_birth": serializers.DateField(required=False),
                "address": serializers.CharField(required=False),
                "job_role": serializers.CharField(required=False),
                "nationality": serializers.CharField(required=False),
                "preferred_language": serializers.CharField(required=False),
            },
        ),
        inline_serializer(
            name="B2BProfileUpdateRequest",
            fields={
                "first_name": serializers.CharField(required=False),
                "last_name": serializers.CharField(required=False),
                "company_name": serializers.CharField(required=False),
                "company_registration_number": serializers.CharField(required=False),
                "company_size": serializers.CharField(required=False),
                "industry": serializers.CharField(required=False),
                "phone_number": serializers.CharField(required=False),
                "country": serializers.CharField(required=False),
                "city": serializers.CharField(required=False),
                "address": serializers.CharField(required=False),
                "website": serializers.URLField(required=False),
                "preferred_language": serializers.CharField(required=False),
            },
        ),
        inline_serializer(
            name="AdminProfileUpdateRequest",
            fields={
                "first_name": serializers.CharField(required=False),
                "last_name": serializers.CharField(required=False),
                "department": serializers.CharField(required=False),
                "phone_number": serializers.CharField(required=False),
            },
        ),
        inline_serializer(
            name="TeamMemberSelfProfileUpdateRequest",
            fields={
                "job_title": serializers.CharField(required=False),
                "department": serializers.CharField(required=False),
                "phone_number": serializers.CharField(required=False),
            },
        ),
    ],
    resource_type_field_name=None,
)

company_update_request_serializer = inline_serializer(
    name="CompanyUpdateRequest",
    fields={
        "name": serializers.CharField(required=False),
        "company_size": serializers.CharField(required=False),
        "industry": serializers.CharField(required=False),
        "phone_number": serializers.CharField(required=False),
        "country": serializers.CharField(required=False),
        "city": serializers.CharField(required=False),
        "address": serializers.CharField(required=False),
        "website": serializers.URLField(required=False),
    },
)

admin_stats_response_serializer = inline_serializer(
    name="AdminStatsResponse",
    fields={
        "total_users": serializers.IntegerField(),
        "total_b2c": serializers.IntegerField(),
        "total_b2b": serializers.IntegerField(),
        "pending_email_verification": serializers.IntegerField(),
        "pending_document_verification": serializers.IntegerField(),
        "recent_registrations": serializers.IntegerField(),
    },
)

paginated_admin_users_response_serializer = inline_serializer(
    name="PaginatedAdminUsersResponse",
    fields={
        "count": serializers.IntegerField(),
        "next": serializers.CharField(required=False, allow_null=True),
        "previous": serializers.CharField(required=False, allow_null=True),
        "results": AdminUserSerializer(many=True),
    },
)

paginated_employers_response_serializer = inline_serializer(
    name="PaginatedEmployersResponse",
    fields={
        "count": serializers.IntegerField(),
        "next": serializers.CharField(required=False, allow_null=True),
        "previous": serializers.CharField(required=False, allow_null=True),
        "results": EmployerListSerializer(many=True),
    },
)

pending_verification_response_serializer = inline_serializer(
    name="PendingVerificationResponse",
    fields={
        "count": serializers.IntegerField(),
        "results": serializers.ListField(child=serializers.JSONField()),
    },
)

admin_dashboard_stats_response_serializer = inline_serializer(
    name="AdminDashboardStatsResponse",
    fields={
        "user_stats": serializers.JSONField(),
        "verification_stats": serializers.JSONField(),
        "recent_users": serializers.ListField(child=serializers.JSONField()),
    },
)

my_company_info_response_serializer = inline_serializer(
    name="MyCompanyInfoResponse",
    fields={
        "id": serializers.IntegerField(),
        "name": serializers.CharField(),
        "registration_number": serializers.CharField(),
        "company_size": serializers.CharField(),
        "industry": serializers.CharField(allow_blank=True),
        "country": serializers.CharField(),
        "city": serializers.CharField(),
        "address": serializers.CharField(allow_blank=True),
        "phone_number": serializers.CharField(),
        "website": serializers.CharField(allow_blank=True),
        "is_verified": serializers.BooleanField(),
        "subscription": serializers.JSONField(required=False, allow_null=True),
    },
)

team_member_permissions_response_serializer = inline_serializer(
    name="TeamMemberPermissionsResponseItem",
    fields={
        "key": serializers.CharField(),
        "label": serializers.CharField(),
    },
)

team_member_permissions_list_response_serializer = inline_serializer(
    name="TeamMemberPermissionsListResponse",
    fields={
        "results": serializers.ListField(child=serializers.JSONField()),
    },
)


class B2CRegistrationView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        summary="Register a B2C account",
        description="Create an individual employer account with the required personal information and uploaded documents.",
        request=B2CRegistrationSerializer,
        responses={
            201: inline_serializer(
                name="B2CRegistrationSuccessResponse",
                fields={
                    "message": serializers.CharField(),
                    "email": serializers.EmailField(),
                },
            ),
            400: inline_serializer(
                name="RegistrationErrorResponse",
                fields={
                    "detail": serializers.CharField(required=False),
                },
            ),
        },
        examples=[
            OpenApiExample(
                "B2C registration example",
                summary="Individual account",
                description="Use multipart/form-data in Swagger and attach real files for the document fields.",
                value={
                    "email": "new-b2c@example.com",
                    "first_name": "Sara",
                    "last_name": "Ahmed",
                    "password": "Password123!",
                    "confirm_password": "Password123!",
                    "passport_id": "REG-1001",
                    "job_role": "SE",
                    "nationality": "US",
                    "preferred_language": "EN",
                    "phone_number": "+251911223344",
                    "date_of_birth": "1993-04-05",
                    "address": "Addis Ababa",
                    "id_document": "(binary file)",
                    "resume_document": "(binary file)",
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = B2CRegistrationSerializer(data=request.data, context={'request': request})
        
        if serializer.is_valid():
            try:
                with transaction.atomic():
                    user = serializer.save()
                    profile_data = serializer.context.get('profile_data', {})

                    IndividualEmployerProfile.objects.create(
                        user=user,
                        passport_id=profile_data.get('passport_id'),
                        job_role=profile_data.get('job_role'),
                        nationality=profile_data.get('nationality'),
                        preferred_language=profile_data.get('preferred_language'),
                        phone_number=profile_data.get('phone_number'),
                        date_of_birth=profile_data.get('date_of_birth'),
                        address=profile_data.get('address'),
                        country_of_residence=profile_data.get('country_of_residence'),
                        target_market=profile_data.get('target_market'),
                        timezone=profile_data.get('timezone'),
                        nationality_other=profile_data.get('nationality_other', ''),
                        country_of_residence_other=profile_data.get('country_of_residence_other', ''),
                        target_city=profile_data.get('target_city', ''),
                        id_document=profile_data.get('id_document'),
                        resume_document=profile_data.get('resume_document')
                    )

                    send_verification_email(user, request)

                    AuditLogService.log(
                        user=user,
                        action=AuditLogAction.USER_CREATED,
                        category=AuditLogCategory.USER,
                        description=f"New B2C user registered: {user.email}",
                        resource=user,
                        data={'registration_type': 'B2C'},
                        request=request
                    )

                    notify_superadmins(
                        f"New registration: {user.get_full_name()}",
                        f"A new Individual Employer account was registered: {user.get_full_name()} "
                        f"({user.email}). Pending email verification.",
                        action="admin_accounts",
                    )

                    ReferralService.attach_from_registration(user, request.data.get('referral_code'), request)
            except IntegrityError:
                return Response(
                    {'detail': 'Registration failed because one of the submitted unique values already exists.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            return Response({
                'message': 'Registration successful. Please check your email for the 5-digit verification code.',
                'email': user.email
            }, status=status.HTTP_201_CREATED)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class B2BRegistrationView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        summary="Register a B2B account",
        description="Create a company employer account with company details and uploaded compliance documents.",
        request=B2BRegistrationSerializer,
        responses={
            201: inline_serializer(
                name="B2BRegistrationSuccessResponse",
                fields={
                    "message": serializers.CharField(),
                    "email": serializers.EmailField(),
                },
            ),
            400: inline_serializer(
                name="RegistrationValidationErrorResponse",
                fields={
                    "detail": serializers.CharField(required=False),
                },
            ),
        },
        examples=[
            OpenApiExample(
                "B2B registration example",
                summary="Company account",
                description="Use multipart/form-data in Swagger and attach real files for the document fields.",
                value={
                    "email": "company-admin@example.com",
                    "first_name": "John",
                    "last_name": "Smith",
                    "password": "Password123!",
                    "confirm_password": "Password123!",
                    "company_name": "ABC Solutions Ltd",
                    "company_registration_number": "BIZ-2024-001",
                    "company_size": "1-10",
                    "country": "Ethiopia",
                    "city": "Addis Ababa",
                    "preferred_language": "EN",
                    "phone_number": "+251922334455",
                    "website": "https://abcsolutions.example.com",
                    "industry": "Technology",
                    "address": "Bole, Addis Ababa",
                    "registration_certificate": "(binary file)",
                    "resachetified_license": "(binary file)",
                    "tax_id_document": "(binary file)",
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = B2BRegistrationSerializer(data=request.data, context={'request': request})
        
        if serializer.is_valid():
            try:
                with transaction.atomic():
                    user = serializer.save()
                    profile_data = serializer.context.get('profile_data', {})

                    profile = CompanyEmployerProfile.objects.create(
                        user=user,
                        company_name=profile_data.get('company_name'),
                        company_registration_number=profile_data.get('company_registration_number'),
                        company_size=profile_data.get('company_size'),
                        country=profile_data.get('country'),
                        city=profile_data.get('city'),
                        preferred_language=profile_data.get('preferred_language'),
                        phone_number=profile_data.get('phone_number'),
                        website=profile_data.get('website'),
                        industry=profile_data.get('industry'),
                        address=profile_data.get('address'),
                        target_market=profile_data.get('target_market'),
                        timezone=profile_data.get('timezone'),
                        registration_certificate=profile_data.get('registration_certificate'),
                        resachetified_license=profile_data.get('resachetified_license'),
                        tax_id_document=profile_data.get('tax_id_document')
                    )

                    company = Company.objects.create(
                        name=profile.company_name,
                        registration_number=profile.company_registration_number,
                        company_size=profile.company_size,
                        industry=profile.industry,
                        phone_number=profile.phone_number,
                        country=profile.country,
                        city=profile.city,
                        address=profile.address,
                        website=profile.website,
                        admin_user=user,
                        registration_certificate=profile.registration_certificate,
                        tax_id_document=profile.tax_id_document,
                        is_verified=False
                    )

                    profile.company = company
                    profile.save()

                    send_verification_email(user, request)

                    AuditLogService.log(
                        user=user,
                        action=AuditLogAction.COMPANY_CREATED,
                        category=AuditLogCategory.COMPANY,
                        description=f"New company registered: {company.name}",
                        resource=company,
                        data={'company_name': company.name, 'registration_number': company.registration_number},
                        request=request
                    )

                    AuditLogService.log(
                        user=user,
                        action=AuditLogAction.USER_CREATED,
                        category=AuditLogCategory.USER,
                        description=f"New B2B user registered: {user.email}",
                        resource=user,
                        data={'registration_type': 'B2B', 'company': company.name},
                        request=request
                    )

                    notify_superadmins(
                        f"New B2B registration: {company.name}",
                        f"A new Company account was registered: {company.name}, admin "
                        f"{user.get_full_name()} ({user.email}). Pending email verification, "
                        f"document review, and account approval.",
                        action="admin_accounts",
                    )

                    ReferralService.attach_from_registration(user, request.data.get('referral_code'), request)
            except IntegrityError:
                return Response(
                    {'detail': 'Registration failed because one of the submitted unique values already exists.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            return Response({
                'message': 'Registration successful. Please check your email for the 5-digit verification code.',
                'email': user.email
            }, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AdminCreateB2CEmployerView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        summary="Admin: create an individual employer account",
        description="Create a B2C individual employer account on behalf of a user. The account is created "
                    "already verified, and the user is emailed login instructions instead of a verification code.",
        request=B2CRegistrationSerializer,
        responses={
            201: inline_serializer(
                name="AdminCreateB2CEmployerResponse",
                fields={
                    "message": serializers.CharField(),
                    "employer": serializers.JSONField(),
                },
            ),
            400: inline_serializer(
                name="AdminCreateEmployerErrorResponse",
                fields={"detail": serializers.CharField(required=False)},
            ),
        },
    )
    def post(self, request):
        serializer = B2CRegistrationSerializer(data=request.data, context={'request': request, 'created_by_admin': True})

        if serializer.is_valid():
            try:
                with transaction.atomic():
                    user = serializer.save()
                    profile_data = serializer.context.get('profile_data', {})

                    IndividualEmployerProfile.objects.create(
                        user=user,
                        passport_id=profile_data.get('passport_id'),
                        job_role=profile_data.get('job_role'),
                        nationality=profile_data.get('nationality'),
                        preferred_language=profile_data.get('preferred_language'),
                        phone_number=profile_data.get('phone_number'),
                        date_of_birth=profile_data.get('date_of_birth'),
                        address=profile_data.get('address'),
                        country_of_residence=profile_data.get('country_of_residence'),
                        target_market=profile_data.get('target_market'),
                        timezone=profile_data.get('timezone'),
                        nationality_other=profile_data.get('nationality_other', ''),
                        country_of_residence_other=profile_data.get('country_of_residence_other', ''),
                        target_city=profile_data.get('target_city', ''),
                        id_document=profile_data.get('id_document'),
                        resume_document=profile_data.get('resume_document')
                    )

                    user.is_verified = True
                    user.save(update_fields=['is_verified'])

                    send_employer_welcome_email(user, request)

                    AuditLogService.log(
                        user=request.user,
                        action=AuditLogAction.USER_CREATED,
                        category=AuditLogCategory.USER,
                        description=f"B2C employer created by admin: {user.email}",
                        resource=user,
                        data={'registration_type': 'B2C', 'created_by': request.user.email},
                        request=request
                    )
            except IntegrityError:
                return Response(
                    {'detail': 'Creation failed because one of the submitted unique values already exists.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            return Response({
                'message': 'Employer account created successfully.',
                'employer': EmployerListSerializer(user).data
            }, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class AdminCreateB2BEmployerView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        summary="Admin: create a company employer account",
        description="Create a B2B company employer account on behalf of a user. The account is created "
                    "already verified, and the user is emailed login instructions instead of a verification code.",
        request=B2BRegistrationSerializer,
        responses={
            201: inline_serializer(
                name="AdminCreateB2BEmployerResponse",
                fields={
                    "message": serializers.CharField(),
                    "employer": serializers.JSONField(),
                },
            ),
            400: inline_serializer(
                name="AdminCreateEmployerErrorResponse2",
                fields={"detail": serializers.CharField(required=False)},
            ),
        },
    )
    def post(self, request):
        serializer = B2BRegistrationSerializer(data=request.data, context={'request': request, 'created_by_admin': True})

        if serializer.is_valid():
            try:
                with transaction.atomic():
                    user = serializer.save()
                    profile_data = serializer.context.get('profile_data', {})

                    profile = CompanyEmployerProfile.objects.create(
                        user=user,
                        company_name=profile_data.get('company_name'),
                        company_registration_number=profile_data.get('company_registration_number'),
                        company_size=profile_data.get('company_size'),
                        country=profile_data.get('country'),
                        city=profile_data.get('city'),
                        preferred_language=profile_data.get('preferred_language'),
                        phone_number=profile_data.get('phone_number'),
                        website=profile_data.get('website'),
                        industry=profile_data.get('industry'),
                        address=profile_data.get('address'),
                        target_market=profile_data.get('target_market'),
                        timezone=profile_data.get('timezone'),
                        registration_certificate=profile_data.get('registration_certificate'),
                        resachetified_license=profile_data.get('resachetified_license'),
                        tax_id_document=profile_data.get('tax_id_document')
                    )

                    company = Company.objects.create(
                        name=profile.company_name,
                        registration_number=profile.company_registration_number,
                        company_size=profile.company_size,
                        industry=profile.industry,
                        phone_number=profile.phone_number,
                        country=profile.country,
                        city=profile.city,
                        address=profile.address,
                        website=profile.website,
                        admin_user=user,
                        registration_certificate=profile.registration_certificate,
                        tax_id_document=profile.tax_id_document,
                        is_verified=False
                    )

                    profile.company = company
                    profile.save()

                    user.is_verified = True
                    user.save(update_fields=['is_verified'])

                    send_employer_welcome_email(user, request)

                    AuditLogService.log(
                        user=request.user,
                        action=AuditLogAction.COMPANY_CREATED,
                        category=AuditLogCategory.COMPANY,
                        description=f"Company created by admin: {company.name}",
                        resource=company,
                        data={'company_name': company.name, 'registration_number': company.registration_number, 'created_by': request.user.email},
                        request=request
                    )

                    AuditLogService.log(
                        user=request.user,
                        action=AuditLogAction.USER_CREATED,
                        category=AuditLogCategory.USER,
                        description=f"B2B employer created by admin: {user.email}",
                        resource=user,
                        data={'registration_type': 'B2B', 'company': company.name, 'created_by': request.user.email},
                        request=request
                    )
            except IntegrityError:
                return Response(
                    {'detail': 'Creation failed because one of the submitted unique values already exists.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            return Response({
                'message': 'Employer account created successfully.',
                'employer': EmployerListSerializer(user).data
            }, status=status.HTTP_201_CREATED)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class EmailVerificationView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Verify email",
        request=EmailVerificationSerializer,
        responses={
            200: inline_serializer(
                name="EmailVerificationSuccessResponse",
                fields={
                    "message": serializers.CharField(),
                    "role": serializers.CharField(),
                    "access": serializers.CharField(required=False),
                    "refresh": serializers.CharField(required=False),
                    "user_id": serializers.CharField(required=False),
                    "is_superuser": serializers.BooleanField(required=False),
                    "is_staff": serializers.BooleanField(required=False),
                    "is_verified": serializers.BooleanField(required=False),
                    "documents_verified": serializers.BooleanField(required=False),
                    "full_name": serializers.CharField(required=False),
                },
            ),
            400: error_response_serializer,
        },
        examples=[
            OpenApiExample(
                "Verify email example",
                value={"email": "new-b2c@example.com", "code": "12345"},
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = EmailVerificationSerializer(data=request.data)
        
        if serializer.is_valid():
            email = serializer.validated_data['email']
            code = serializer.validated_data['code']
            
            try:
                user = User.objects.get(
                    email=email, 
                    email_verification_code=code,
                    is_verified=False
                )

                if not user.is_email_verification_code_valid():
                    AuditLogService.log_system(
                        action=AuditLogAction.LOGIN_FAILED,
                        category=AuditLogCategory.SECURITY,
                        description=f"Expired email verification code used for {email}",
                        severity=AuditLogSeverity.WARNING,
                        data={'email': email, 'reason': 'code_expired'}
                    )
                    return Response({
                        'error': 'This verification code has expired. Please request a new one.',
                        'code_expired': True,
                    }, status=status.HTTP_400_BAD_REQUEST)

                user.is_verified = True
                user.email_verified_at = timezone.now()
                user.email_verification_code = None
                user.email_verification_code_sent_at = None
                user.save()
                
                AuditLogService.log(
                    user=user,
                    action=AuditLogAction.USER_VERIFIED,
                    category=AuditLogCategory.SECURITY,
                    description=f"Email verified for user: {user.email}",
                    resource=user,
                    request=request
                )

                send_welcome_email(user, request)

                response_data = {
                    'message': (
                        'Email verified successfully. Your account is active.'
                        if user.role == Roles.B2C
                        else 'Email verified successfully. You can now log in.'
                    ),
                    'role': user.role
                }
                if user.role == Roles.B2C:
                    AuditLogService.log_login(user, request, "email_verification")
                    refresh = CustomTokenObtainPairSerializer.get_token(user)
                    response_data.update({
                        'refresh': str(refresh),
                        'access': str(refresh.access_token),
                        'user_id': str(user.public_id),
                        'is_superuser': user.is_superuser,
                        'is_staff': user.is_staff,
                        'is_verified': user.is_verified,
                        'documents_verified': user.documents_verified,
                        'full_name': user.get_full_name(),
                    })

                return Response(response_data, status=status.HTTP_200_OK)
                
            except User.DoesNotExist:
                
                AuditLogService.log_system(
                    action=AuditLogAction.LOGIN_FAILED,
                    category=AuditLogCategory.SECURITY,
                    description=f"Failed email verification attempt for {email}",
                    severity=AuditLogSeverity.WARNING,
                    data={'email': email}
                )
                
                return Response({
                    'error': 'Invalid email or verification code.'
                }, status=status.HTTP_400_BAD_REQUEST)
                
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ResendVerificationView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Resend verification code",
        request=ResendVerificationSerializer,
        responses={200: message_response_serializer, 400: error_response_serializer},
        examples=[
            OpenApiExample(
                "Resend verification example",
                value={"email": "new-b2c@example.com"},
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = ResendVerificationSerializer(data=request.data)
        
        if serializer.is_valid():
            email = serializer.validated_data['email']
            
            try:
                user = User.objects.get(email=email, is_verified=False)
                
                new_code = ''.join([str(random.randint(0, 9)) for _ in range(5)])
                user.email_verification_code = new_code
                user.email_verification_code_sent_at = timezone.now()
                user.save()
                
                send_verification_email(user, request)
                
                return Response({
                    'message': 'Verification code sent successfully.'
                }, status=status.HTTP_200_OK)
                
            except User.DoesNotExist:
                return Response({
                    'message': 'If the email exists and is unverified, a verification code will be sent.'
                }, status=status.HTTP_200_OK)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class ForgotPasswordView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Request password reset",
        request=ForgotPasswordSerializer,
        responses={200: message_response_serializer, 400: error_response_serializer},
        examples=[
            OpenApiExample(
                "Forgot password example",
                value={"email": "verified@example.com"},
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data, context={'request': request})

        if serializer.is_valid():
            email = serializer.validated_data['email']

            user = serializer.context.get('user')

            if user:
                try:
                    send_password_reset_email(user, request)
                except Exception:
                    # An SMTP/infra failure here must never surface as a
                    # raw 500 - that would also leak that this email DOES
                    # belong to a real account (the one case this generic
                    # response exists to hide). Log it loudly so the
                    # failure is actually visible to us instead of silently
                    # telling the user "check your email" for a mail that
                    # was never sent.
                    logger.exception("Failed to send password reset email to user %s", user.id)
                else:
                    AuditLogService.log(
                        user=user,
                        action=AuditLogAction.PASSWORD_RESET,
                        category=AuditLogCategory.SECURITY,
                        description=f"Password reset requested for user: {user.email}",
                        resource=user,
                        request=request
                    )

            return Response({
                'message': 'If an account exists with this email, you will receive a password reset link.'
            }, status=status.HTTP_200_OK)

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class ResetPasswordView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Reset password",
        request=ResetPasswordSerializer,
        responses={200: message_response_serializer, 400: error_response_serializer},
        examples=[
            OpenApiExample(
                "Reset password example",
                value={
                    "token": "reset-token-from-email",
                    "password": "NewPassword123!",
                    "confirm_password": "NewPassword123!",
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = ResetPasswordSerializer(data=request.data)
        
        if serializer.is_valid():
            token = serializer.validated_data['token']
            new_password = serializer.validated_data['password']
            
            try:
                user = User.objects.get(
                    password_reset_token=token,
                    is_active=True
                )
                
                if not user.is_password_reset_token_valid():
                    return Response({
                        'error': 'Password reset link has expired. Please request a new one.'
                    }, status=status.HTTP_400_BAD_REQUEST)
                
                user.set_password(new_password)

                user.password_reset_token = None
                user.password_reset_token_created_at = None

                user.last_login = None

                user.save()

                invalidate_user_sessions(user)

                AuditLogService.log(
                    user=user,
                    action=AuditLogAction.PASSWORD_CHANGE,
                    category=AuditLogCategory.SECURITY,
                    description=f"Password reset completed for user: {user.email}",
                    resource=user,
                    request=request
                )

                try:
                    send_password_reset_confirmation_email(user)
                except Exception:
                    # The reset itself already succeeded and must not be
                    # undone or reported as failed just because the
                    # confirmation email didn't send - log it so the
                    # failure is still visible to us.
                    logger.exception("Failed to send password reset confirmation email to user %s", user.id)

                return Response({
                    'message': 'Password has been reset successfully. You can now log in with your new password.'
                }, status=status.HTTP_200_OK)
                
            except User.DoesNotExist:
                return Response({
                    'error': 'Invalid or expired password reset token.'
                }, status=status.HTTP_400_BAD_REQUEST)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class ChangePasswordView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Change password",
        request=ChangePasswordSerializer,
        responses={200: message_response_serializer, 400: error_response_serializer},
        examples=[
            OpenApiExample(
                "Change password example",
                value={
                    "current_password": "Password123!",
                    "new_password": "NewestPassword123!",
                    "confirm_new_password": "NewestPassword123!",
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = ChangePasswordSerializer(
            data=request.data,
            context={'request': request}
        )
        
        if serializer.is_valid():
            user = request.user
            new_password = serializer.validated_data['new_password']
            
            user.set_password(new_password)

            user.save()

            invalidate_user_sessions(user)

            AuditLogService.log(
                user=user,
                action=AuditLogAction.PASSWORD_CHANGE,
                category=AuditLogCategory.SECURITY,
                description=f"Password changed for user: {user.email}",
                resource=user,
                request=request
            )
            
            return Response({
                'message': 'Password changed successfully. Please log in again with your new password.'
            }, status=status.HTTP_200_OK)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class ValidateResetTokenView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        summary="Validate password reset token",
        request=validate_reset_token_request_serializer,
        responses={
            200: inline_serializer(
                name="ValidateResetTokenSuccessResponse",
                fields={
                    "valid": serializers.BooleanField(),
                    "message": serializers.CharField(),
                },
            ),
            400: inline_serializer(
                name="ValidateResetTokenErrorResponse",
                fields={
                    "valid": serializers.BooleanField(),
                    "error": serializers.CharField(),
                },
            ),
        },
        examples=[
            OpenApiExample(
                "Validate reset token example",
                value={"token": "reset-token-from-email"},
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        token = request.data.get('token')
        
        if not token:
            return Response({
                'valid': False,
                'error': 'Token is required.'
            }, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            user = User.objects.get(
                password_reset_token=token,
                is_active=True
            )
            
            if user.is_password_reset_token_valid():
                return Response({
                    'valid': True,
                    'message': 'Token is valid.'
                }, status=status.HTTP_200_OK)
            else:
                return Response({
                    'valid': False,
                    'error': 'Token has expired.'
                }, status=status.HTTP_400_BAD_REQUEST)
                
        except User.DoesNotExist:
            return Response({
                'valid': False,
                'error': 'Invalid token.'
            }, status=status.HTTP_400_BAD_REQUEST)
class ProfileDetailView(APIView):
    permission_classes = [IsAuthenticated, IsOwnerOrAdmin]

    @extend_schema(
        summary="Get my profile",
        responses={200: OpenApiResponse(description="Current authenticated user profile.")},
    )
    def get(self, request):
        serializer = ProfileSerializer(request.user)
        return Response(serializer.data)

    @extend_schema(
        summary="Update my profile",
        request=profile_update_request_serializer,
        responses={
            200: OpenApiResponse(description="Updated profile for the current user."),
            400: error_response_serializer,
        },
        examples=[
            OpenApiExample(
                "B2C profile patch example",
                value={
                    "first_name": "Sara",
                    "last_name": "Ahmed",
                    "phone_number": "+251911223344",
                    "address": "Addis Ababa",
                },
                request_only=True,
            ),
            OpenApiExample(
                "B2B profile patch example",
                value={
                    "company_name": "ABC Solutions Ltd",
                    "phone_number": "+251922334455",
                    "city": "Addis Ababa",
                    "website": "https://abcsolutions.example.com",
                },
                request_only=True,
            ),
        ],
    )
    def patch(self, request):
        user = request.user
        
        if user.role == Roles.B2C:
            profile = get_object_or_404(IndividualEmployerProfile, user=user)
            serializer = IndividualProfileSerializer(profile, data=request.data, partial=True)
        elif user.role == Roles.B2B:
            profile = get_object_or_404(CompanyEmployerProfile, user=user)
            company = get_user_company(user)
            approved_with_license = bool(
                company and company.business_license_verified and profile.resachetified_license
            )
            document_fields = {
                'registration_certificate', 'resachetified_license',
                'tax_id_document', 'additional_documents',
            }
            if not approved_with_license and document_fields.intersection(request.data.keys()):
                return Response(
                    {'error': 'Upload the trade license through the document upload endpoint.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            serializer = CompanyProfileSerializer(profile, data=request.data, partial=True)
        elif user.role in [Roles.ADMIN, Roles.SUPERADMIN]:
            try:
                profile = AdminProfile.objects.get(user=user)
            except AdminProfile.DoesNotExist:
                profile = AdminProfile.objects.create(
                    user=user,
                    department='',
                    phone_number=''
                )
            serializer = AdminProfileSerializer(profile, data=request.data, partial=True)
        elif user.role == Roles.B2B_TEAM_MEMBER: 
            profile = get_object_or_404(TeamMemberProfile, user=user)
            allowed_fields = ['job_title', 'department', 'phone_number']
            update_data = {k: v for k, v in request.data.items() if k in allowed_fields}
            serializer = TeamMemberProfileSerializer(profile, data=update_data, partial=True)  
        else:
            return Response({'error': 'Invalid user role'}, status=status.HTTP_400_BAD_REQUEST)
        
        if serializer.is_valid():
            serializer.save()
            AuditLogService.log(
                user=user,
                action=AuditLogAction.USER_UPDATED,
                category=AuditLogCategory.USER,
                description=f"Profile updated for user: {user.email}",
                resource=user,
                data={'changes': request.data},
                request=request
            )
            return Response(serializer.data)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class ProfileDocumentUploadView(APIView):
    permission_classes = [IsAuthenticated, IsEmployer]

    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        summary="Upload a profile document",
        request=profile_document_upload_request_serializer,
        responses={
            200: inline_serializer(
                name="ProfileDocumentUploadResponse",
                fields={
                    "message": serializers.CharField(),
                    "profile": serializers.JSONField(),
                },
            ),
            400: error_response_serializer,
        },
        examples=[
            OpenApiExample(
                "Profile document upload example",
                description="Use multipart/form-data and attach a real file in the document field.",
                value={"document_type": "id", "document": "(binary file)"},
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        user = request.user
        document_type = request.data.get('document_type')
        document_file = request.FILES.get('document')
        
        if not document_file:
            return Response({'error': 'No document provided'}, status=status.HTTP_400_BAD_REQUEST)
        
        if user.role == Roles.B2C:
            profile = get_object_or_404(IndividualEmployerProfile, user=user)
            
            if document_type == 'id':
                profile.id_document = document_file
            elif document_type == 'resume':
                profile.resume_document = document_file
            elif document_type == 'additional':
                profile.additional_documents = document_file
            else:
                return Response({'error': 'Invalid document type'}, status=status.HTTP_400_BAD_REQUEST)
            
            profile.save()
            serializer = IndividualProfileSerializer(profile)
            
        elif user.role == Roles.B2B:
            profile = get_object_or_404(CompanyEmployerProfile, user=user)
            company = get_user_company(user)
            approved_with_license = bool(
                company and company.business_license_verified and profile.resachetified_license
            )
            if not approved_with_license and document_type != 'license':
                return Response(
                    {'error': 'Only the trade license can be uploaded while company access is restricted.'},
                    status=status.HTTP_403_FORBIDDEN,
                )
            
            if document_type == 'registration':
                profile.registration_certificate = document_file
            elif document_type == 'license':
                profile.resachetified_license = document_file
            elif document_type == 'tax':
                profile.tax_id_document = document_file
            elif document_type == 'additional':
                profile.additional_documents = document_file
            else:
                return Response({'error': 'Invalid document type'}, status=status.HTTP_400_BAD_REQUEST)
            
            profile.save()
            if document_type == 'license':
                profile.documents_verified = False
                profile.verified_at = None
                profile.save(update_fields=['documents_verified', 'verified_at', 'updated_at'])
                user.documents_verified = False
                user.documents_verified_at = None
                user.documents_verification_status = DocumentStatus.PENDING
                user.rejection_reason = None
                user.save(update_fields=[
                    'documents_verified', 'documents_verified_at',
                    'documents_verification_status', 'rejection_reason',
                ])
                if company:
                    company.is_verified = False
                    company.business_license_verified = False
                    company.verified_at = None
                    company.verified_by = None
                    company.save(update_fields=[
                        'is_verified', 'business_license_verified',
                        'verified_at', 'verified_by', 'updated_at',
                    ])
                try:
                    send_license_received_email(user)
                except Exception:
                    logger.exception("Unable to send license receipt email to %s", user.email)
            serializer = CompanyProfileSerializer(profile)
        else:
            return Response({'error': 'Invalid user role'}, status=status.HTTP_400_BAD_REQUEST)
        
        AuditLogService.log(
                user=user,
                action=AuditLogAction.USER_UPDATED,
                category=AuditLogCategory.USER,
                description=f"Profile updated for user: {user.email}",
                resource=user,
                data={
                    'changes': {
                        'document_type': document_type,
                        'document_name': getattr(document_file, 'name', None),
                    }
                },
                request=request
            )
        return Response({
            'message': f'{document_type} uploaded successfully',
            'profile': serializer.data
        }, status=status.HTTP_200_OK)


PROFILE_PICTURE_MAX_BYTES = 5 * 1024 * 1024
PROFILE_PICTURE_EXTENSIONS = ('jpg', 'jpeg', 'png', 'webp')


class ProfilePictureView(APIView):
    permission_classes = [IsAuthenticated]

    parser_classes = [MultiPartParser, FormParser]

    @extend_schema(
        summary="Upload or replace my profile picture",
        request=inline_serializer(
            name="ProfilePictureUploadRequest",
            fields={"profile_picture": serializers.ImageField()},
        ),
        responses={
            200: inline_serializer(
                name="ProfilePictureUploadResponse",
                fields={"profile_picture": serializers.URLField()},
            ),
            400: error_response_serializer,
        },
    )
    def post(self, request):
        user = request.user
        picture_file = request.FILES.get('profile_picture')
        if not picture_file:
            return Response({'error': 'No image provided'}, status=status.HTTP_400_BAD_REQUEST)

        extension = picture_file.name.rsplit('.', 1)[-1].lower() if '.' in picture_file.name else ''
        if extension not in PROFILE_PICTURE_EXTENSIONS:
            return Response(
                {'error': f'Unsupported file type. Allowed: {", ".join(PROFILE_PICTURE_EXTENSIONS)}'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if picture_file.size > PROFILE_PICTURE_MAX_BYTES:
            return Response(
                {'error': 'Image must be smaller than 5MB'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        old_picture = user.profile_picture
        user.profile_picture = picture_file
        user.save(update_fields=['profile_picture'])
        if old_picture:
            old_picture.storage.delete(old_picture.name)

        AuditLogService.log(
            user=user,
            action=AuditLogAction.USER_UPDATED,
            category=AuditLogCategory.USER,
            description=f"Profile picture updated for user: {user.email}",
            resource=user,
            data={'changes': {'profile_picture': getattr(picture_file, 'name', None)}},
            request=request,
        )

        return Response({
            'profile_picture': request.build_absolute_uri(user.profile_picture.url),
        }, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Remove my profile picture",
        responses={200: OpenApiResponse(description="Profile picture removed.")},
    )
    def delete(self, request):
        user = request.user
        if user.profile_picture:
            user.profile_picture.storage.delete(user.profile_picture.name)
            user.profile_picture = None
            user.save(update_fields=['profile_picture'])
        return Response({'message': 'Profile picture removed'}, status=status.HTTP_200_OK)


class DeleteAccountView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        summary="Delete my account",
        description=(
            "B2C only. Requires the current password as confirmation. Cancels any active "
            "Stripe subscription immediately, deactivates the account (blocks login and "
            "invalidates any active session on the next request), and soft-deletes the "
            "employer profile. Candidates, evaluations, and payment records created under "
            "this account are kept for audit purposes and are not deleted."
        ),
        request=inline_serializer(
            name="DeleteAccountRequest",
            fields={"password": serializers.CharField()},
        ),
        responses={
            200: OpenApiResponse(description="Account deleted."),
            400: error_response_serializer,
        },
    )
    def post(self, request):
        user = request.user

        if user.role != Roles.B2C:
            return Response(
                {'error': 'Self-service account deletion is only available for individual accounts'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        password = request.data.get('password')
        if not password or not user.check_password(password):
            return Response({'error': 'Incorrect password'}, status=status.HTTP_400_BAD_REQUEST)

        from api.payments.models import Subscription

        for subscription in Subscription.objects.filter(user=user):
            if subscription.is_active():
                subscription.cancel(at_period_end=False)

        profile = getattr(user, 'individual_profile', None)
        if profile:
            profile.is_deleted = True
            profile.save(update_fields=['is_deleted'])

        AuditLogService.log(
            user=user,
            action=AuditLogAction.USER_DELETED,
            category=AuditLogCategory.USER,
            severity=AuditLogSeverity.WARNING,
            description=f"Account deleted by user: {user.email}",
            resource=user,
            request=request,
        )

        # is_active=False both blocks future logins and - via SimpleJWT's
        # default_user_authentication_rule, which re-checks is_active from
        # the DB on every request - immediately invalidates any
        # already-issued access token too, with no separate blacklist step
        # needed.
        user.is_active = False
        user.save(update_fields=['is_active'])

        return Response({'message': 'Account deleted'}, status=status.HTTP_200_OK)


class AdminStatsView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    @extend_schema(
        summary="Get admin statistics",
        responses={200: admin_stats_response_serializer},
    )
    def get(self, request):
        total_users = User.objects.count()
        total_b2c = User.objects.filter(role=Roles.B2C).count()
        total_b2b = User.objects.filter(role=Roles.B2B).count()
        
        pending_email_verification = User.objects.filter(is_verified=False).count()
        pending_document_verification = (
            IndividualEmployerProfile.objects.filter(documents_verified=False).count() +
            CompanyEmployerProfile.objects.filter(documents_verified=False).count()
        )
        
        week_ago = timezone.now() - timedelta(days=7)
        recent_users = User.objects.filter(created_at__gte=week_ago).count()
        
        return Response({
            'total_users': total_users,
            'total_b2c': total_b2c,
            'total_b2b': total_b2b,
            'pending_email_verification': pending_email_verification,
            'pending_document_verification': pending_document_verification,
            'recent_registrations': recent_users
        })


class AdminUserListView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    pagination_class = StandardResultsSetPagination

    @extend_schema(
        summary="List admin users",
        responses={200: paginated_admin_users_response_serializer},
    )
    def get(self, request):
        admins = User.objects.filter(role__in=[Roles.SUPERADMIN, Roles.ADMIN])
        
        role = request.query_params.get('role')
        if role:
            admins = admins.filter(role=role)
        
        is_active = request.query_params.get('is_active')
        if is_active is not None:
            admins = admins.filter(is_active=is_active.lower() == 'true')
        
        search = request.query_params.get('search')
        if search:
            admins = admins.filter(
                Q(email__icontains=search) |
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search)
            )
        
        paginator = StandardResultsSetPagination()
        paginated_admins = paginator.paginate_queryset(admins, request)
        serializer = AdminUserSerializer(paginated_admins, many=True)
        
        return paginator.get_paginated_response(serializer.data)


class CreateAdminView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]

    @extend_schema(
        summary="Create a new admin user",
        request=CreateAdminSerializer,
        responses={
            201: inline_serializer(
                name="CreateAdminResponse",
                fields={
                    "message": serializers.CharField(),
                    "admin": serializers.JSONField(),
                },
            ),
            400: error_response_serializer,
        },
        examples=[
            OpenApiExample(
                "Create admin example",
                value={
                    "email": "admin@example.com",
                    "first_name": "System",
                    "last_name": "Admin",
                    "password": "Password123!",
                    "confirm_password": "Password123!",
                    "permissions": ["can_manage_users", "can_verify_documents"],
                    "department": "Operations",
                    "phone_number": "+251900000001",
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = CreateAdminSerializer(data=request.data)
        
        if serializer.is_valid():
            admin_user = serializer.save()

            send_admin_credentials_email(admin_user, admin_user.admin_permissions, request)

            AuditLogService.log(
                user=request.user,
                action=AuditLogAction.USER_CREATED,
                category=AuditLogCategory.USER,
                description=f"Admin user created: {admin_user.email}",
                resource=admin_user,
                data={'created_by': request.user.email},
                request=request
            )

            return Response({
                'message': 'Admin user created successfully',
                'admin': AdminUserSerializer(admin_user).data
            }, status=status.HTTP_201_CREATED)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class AdminUserDetailView(APIView):
    permission_classes = [IsAuthenticated, IsSuperAdmin]
    
    def get_object(self, user_id):
        try:
            return User.objects.get(public_id=user_id, role__in=[Roles.SUPERADMIN, Roles.ADMIN])
        except User.DoesNotExist:
            return None

    @extend_schema(
        summary="Get an admin user",
        responses={200: AdminUserSerializer, 404: error_response_serializer},
    )
    def get(self, request, user_id):
        user = self.get_object(user_id)
        if not user:
            return Response({'error': 'Admin user not found'}, status=status.HTTP_404_NOT_FOUND)
        
        serializer = AdminUserSerializer(user)
        return Response(serializer.data)

    @extend_schema(
        summary="Update an admin user",
        request=inline_serializer(
            name="AdminUserPatchRequest",
            fields={
                "first_name": serializers.CharField(required=False),
                "last_name": serializers.CharField(required=False),
                "is_active": serializers.BooleanField(required=False),
                "admin_permissions": serializers.ListField(
                    child=serializers.ChoiceField(choices=AdminPermissions.CHOICES),
                    required=False,
                ),
            },
        ),
        responses={200: AdminUserSerializer, 400: error_response_serializer, 404: error_response_serializer},
        examples=[
            OpenApiExample(
                "Admin update example",
                value={"first_name": "Updated", "is_active": True},
                request_only=True,
            ),
        ],
    )
    def patch(self, request, user_id):
        user = self.get_object(user_id)
        if not user:
            return Response({'error': 'Admin user not found'}, status=status.HTTP_404_NOT_FOUND)
        
        allowed_fields = ['first_name', 'last_name', 'is_active', 'admin_permissions']
        update_data = {k: v for k, v in request.data.items() if k in allowed_fields}

        if update_data.get('is_active') is False:
            if user.id == request.user.id:
                return Response({'error': 'Cannot disable your own account'}, status=status.HTTP_400_BAD_REQUEST)
            if user.role == Roles.SUPERADMIN and not User.objects.filter(
                role=Roles.SUPERADMIN, is_active=True
            ).exclude(pk=user.pk).exists():
                return Response(
                    {'error': 'Cannot disable the last active Super Admin'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        serializer = AdminUserSerializer(user, data=update_data, partial=True)
        if serializer.is_valid():
            serializer.save()
            
            AuditLogService.log(
                user=request.user,
                action=AuditLogAction.USER_UPDATED,
                category=AuditLogCategory.USER,
                description=f"Admin user updated: {user.email}",
                resource=user,
                data={'changes': update_data, 'updated_by': request.user.email},
                request=request
            )
            return Response(serializer.data)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @extend_schema(
        summary="Delete an admin user",
        request=None,
        responses={200: message_response_serializer, 400: error_response_serializer, 404: error_response_serializer},
    )
    def delete(self, request, user_id):
        user = self.get_object(user_id)
        if not user:
            return Response({'error': 'Admin user not found'}, status=status.HTTP_404_NOT_FOUND)
        
        if user.id == request.user.id:
            return Response({'error': 'Cannot delete your own account'}, status=status.HTTP_400_BAD_REQUEST)

        if user.role == Roles.SUPERADMIN and not User.objects.filter(
            role=Roles.SUPERADMIN
        ).exclude(pk=user.pk).exists():
            return Response(
                {'error': 'Cannot delete the last Super Admin'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.delete()
        AuditLogService.log(
            user=request.user,
            action=AuditLogAction.USER_DELETED,
            category=AuditLogCategory.USER,
            description=f"Admin user deleted: {user_id}",
            data={'deleted_user': user_id, 'deleted_by': request.user.email},
            request=request
        )
        return Response({'message': 'Admin user deleted successfully'}, status=status.HTTP_200_OK)


class EmployerListView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    pagination_class = StandardResultsSetPagination

    @extend_schema(
        summary="List employers",
        responses={200: paginated_employers_response_serializer},
    )
    def get(self, request):
        employers = User.objects.filter(role__in=[Roles.B2B, Roles.B2C, Roles.B2B_TEAM_MEMBER])
        
        role = request.query_params.get('role')
        if role:
            employers = employers.filter(role=role)
        
        verification_status = request.query_params.get('verification_status')
        if verification_status:
            employers = employers.filter(documents_verification_status=verification_status.upper())
        
        is_verified = request.query_params.get('is_verified')
        if is_verified is not None:
            employers = employers.filter(is_verified=is_verified.lower() == 'true')
        
        documents_verified = request.query_params.get('documents_verified')
        if documents_verified is not None:
            employers = employers.filter(documents_verified=documents_verified.lower() == 'true')
        
        search = request.query_params.get('search')
        if search:
            employers = employers.filter(
                Q(email__icontains=search) |
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search)
            )
        
        date_from = request.query_params.get('date_from')
        if date_from:
            employers = employers.filter(created_at__gte=date_from)
        
        date_to = request.query_params.get('date_to')
        if date_to:
            employers = employers.filter(created_at__lte=date_to)
        
        ordering = request.query_params.get('ordering', '-created_at')
        employers = employers.order_by(ordering)
        
        paginator = StandardResultsSetPagination()
        paginated_employers = paginator.paginate_queryset(employers, request)
        serializer = EmployerListSerializer(
            paginated_employers, many=True, context={'request': request}
        )
        
        return paginator.get_paginated_response(serializer.data)


class EmployerDetailView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]
    
    def get_object(self, user_id):
        try:
            return User.objects.get(
                public_id=user_id,
                role__in=[Roles.B2B, Roles.B2C, Roles.B2B_TEAM_MEMBER],
            )
        except User.DoesNotExist:
            return None
    
    @extend_schema(
        summary="Get an employer",
        responses={200: EmployerListSerializer, 404: error_response_serializer},
    )
    def get(self, request, user_id):
        user = self.get_object(user_id)
        if not user:
            return Response({'error': 'Employer not found'}, status=status.HTTP_404_NOT_FOUND)
        
        serializer = EmployerListSerializer(user, context={'request': request})
        return Response(serializer.data)

    @extend_schema(
        summary="Update employer status",
        request=UserStatusUpdateSerializer,
        responses={
            200: inline_serializer(
                name="EmployerStatusUpdateResponse",
                fields={
                    "message": serializers.CharField(),
                    "user": serializers.JSONField(),
                },
            ),
            400: error_response_serializer,
            404: error_response_serializer,
        },
        examples=[
            OpenApiExample(
                "Employer status update example",
                value={
                    "is_active": True,
                    "is_verified": False,
                    "rejection_reason": "Missing required documents",
                },
                request_only=True,
            ),
        ],
    )
    def patch(self, request, user_id):
        user = self.get_object(user_id)
        if not user:
            return Response({'error': 'Employer not found'}, status=status.HTTP_404_NOT_FOUND)
        
        serializer = UserStatusUpdateSerializer(data=request.data)
        if serializer.is_valid():
            if 'is_active' in serializer.validated_data:
                user.is_active = serializer.validated_data['is_active']
            
            if 'is_verified' in serializer.validated_data:
                user.is_verified = serializer.validated_data['is_verified']
            
            if 'rejection_reason' in serializer.validated_data:
                user.rejection_reason = serializer.validated_data['rejection_reason']
            
            user.save()
            
            AuditLogService.log(
                user=request.user,
                action=AuditLogAction.USER_UPDATED,
                category=AuditLogCategory.USER,
                description=f"Employer status updated: {user.email}",
                resource=user,
                data={'changes': serializer.validated_data, 'updated_by': request.user.email},
                request=request
            )
            
            return Response({
                'message': 'User status updated successfully',
                'user': EmployerListSerializer(user).data
            })
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class PendingVerificationListView(APIView):
    permission_classes = [IsAuthenticated, CanVerifyDocuments]

    @extend_schema(
        summary="List pending employer verifications",
        responses={200: pending_verification_response_serializer},
    )
    def get(self, request):
        pending_users = User.objects.filter(
            documents_verification_status=DocumentStatus.PENDING,
            role__in=[Roles.B2B, Roles.B2C]
        ).order_by('created_at')
        
        result = []
        for user in pending_users:
            profile = user.get_profile()
            user_data = EmployerListSerializer(user, context={'request': request}).data

            if not profile:
                # Data-integrity edge case: a User row exists but its
                # IndividualEmployerProfile/CompanyEmployerProfile doesn't
                # (e.g. an incomplete signup). Previously silently dropped
                # from this list entirely, which under-counted "Total
                # Pending" relative to the System Configuration stat that
                # counts the same PENDING/B2B+B2C users - still surface the
                # user so counts stay consistent and the gap is visible.
                logger.warning(
                    "Pending verification user %s (role=%s) has no profile row",
                    user.id, user.role,
                )
                user_data['documents'] = {}
                result.append(user_data)
                continue

            if user.role == Roles.B2C:
                user_data['documents'] = {
                    'id_document': request.build_absolute_uri(profile.id_document.url) if profile.id_document else None,
                    'resume_document': request.build_absolute_uri(profile.resume_document.url) if profile.resume_document else None,
                }
            elif user.role == Roles.B2B:
                user_data['documents'] = {
                    'registration_certificate': request.build_absolute_uri(profile.registration_certificate.url) if profile.registration_certificate else None,
                    'resachetified_license': request.build_absolute_uri(profile.resachetified_license.url) if profile.resachetified_license else None,
                    'tax_id_document': request.build_absolute_uri(profile.tax_id_document.url) if profile.tax_id_document else None,
                    'requested_documents': [
                        serialize_company_document_request(item, request)
                        for item in CompanyDocumentRequest.objects.filter(company=get_user_company(user))
                    ],
                }

            result.append(user_data)
        
        return Response({
            'count': len(result),
            'results': result
        })


class VerifyDocumentsView(APIView):
    permission_classes = [IsAuthenticated, CanVerifyDocuments]

    @extend_schema(
        summary="Verify employer documents",
        request=DocumentVerificationSerializer,
        responses={
            200: inline_serializer(
                name="VerifyDocumentsResponse",
                fields={
                    "message": serializers.CharField(),
                    "user": serializers.JSONField(),
                },
            ),
            400: error_response_serializer,
            404: error_response_serializer,
        },
        examples=[
            OpenApiExample(
                "Approve documents example",
                value={
                    "user_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
                    "status": "APPROVED",
                    "verification_notes": "All submitted documents are valid.",
                },
                request_only=True,
            ),
            OpenApiExample(
                "Reject documents example",
                value={
                    "user_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
                    "status": "REJECTED",
                    "rejection_reason": "Registration certificate is unreadable.",
                    "verification_notes": "Please re-upload a clear copy.",
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = DocumentVerificationSerializer(data=request.data)
        
        if serializer.is_valid():
            try:
                user = get_by_identifier(
                    User.objects.filter(role__in=[Roles.B2B, Roles.B2C]),
                    serializer.validated_data['user_id']
                )
            except User.DoesNotExist:
                return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)
            
            profile = user.get_profile()
            if not profile:
                return Response({'error': 'User profile not found'}, status=status.HTTP_404_NOT_FOUND)
            
            status_value = serializer.validated_data['status']
            if (
                status_value == 'APPROVED'
                and user.role == Roles.B2B
                and not profile.resachetified_license
            ):
                return Response(
                    {'error': 'A trade license must be uploaded before the company can be approved.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if status_value == 'APPROVED':
                user.documents_verified = True
                user.documents_verification_status = DocumentStatus.APPROVED
                user.documents_verified_at = timezone.now()
                profile.documents_verified = True
                profile.verified_at = timezone.now()
                profile.verification_notes = serializer.validated_data.get('verification_notes', '')

                if user.role == Roles.B2B:
                    company = get_user_company(user)
                    if company:
                        company.is_verified = True
                        company.business_license_verified = True
                        company.verified_at = timezone.now()
                        company.verified_by = request.user
                        company.save(update_fields=[
                            'is_verified', 'business_license_verified',
                            'verified_at', 'verified_by', 'updated_at',
                        ])

                message = 'Documents approved successfully'
                
                AuditLogService.log(
                    user=request.user,
                    action=AuditLogAction.DOCUMENT_VERIFIED,
                    category=AuditLogCategory.DOCUMENT,
                    description=f"Documents approved for {user.get_full_name()} ({user.email})",
                    resource=user,
                    data={
                        'verifier': request.user.email,
                        'verification_notes': serializer.validated_data.get('verification_notes', ''),
                        'user_role': user.role
                    },
                    request=request
                )
                
            else:
                user.documents_verified = False
                user.documents_verification_status = DocumentStatus.REJECTED
                user.documents_verified_at = None
                user.rejection_reason = serializer.validated_data.get('rejection_reason', '')
                profile.documents_verified = False
                profile.verified_at = None
                profile.verification_notes = serializer.validated_data.get('verification_notes', '')

                if user.role == Roles.B2B:
                    company = get_user_company(user)
                    if company:
                        company.is_verified = False
                        company.business_license_verified = False
                        company.verified_at = None
                        company.verified_by = None
                        company.save(update_fields=[
                            'is_verified', 'business_license_verified',
                            'verified_at', 'verified_by', 'updated_at',
                        ])

                message = 'Documents rejected'
                
                AuditLogService.log(
                    user=request.user,
                    action=AuditLogAction.DOCUMENT_REJECTED,
                    category=AuditLogCategory.DOCUMENT,
                    description=f"Documents rejected for {user.get_full_name()} ({user.email})",
                    resource=user,
                    data={
                        'verifier': request.user.email,
                        'rejection_reason': serializer.validated_data.get('rejection_reason', ''),
                        'verification_notes': serializer.validated_data.get('verification_notes', ''),
                        'user_role': user.role
                    },
                    request=request
                )
            
            user.save()
            profile.save()

            if status_value == 'APPROVED':
                send_account_approved_email(user)
            else:
                send_account_rejected_email(user, serializer.validated_data.get('rejection_reason', ''))

            return Response({
                'message': message,
                'user': EmployerListSerializer(user).data
            })

        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class RejectDocumentsView(APIView):
    permission_classes = [IsAuthenticated, CanVerifyDocuments]

    @extend_schema(
        summary="Reject employer documents",
        request=inline_serializer(
            name="RejectDocumentsRequest",
            fields={
                "user_id": serializers.CharField(),
                "rejection_reason": serializers.CharField(),
                "verification_notes": serializers.CharField(required=False, allow_blank=True),
            },
        ),
        responses={
            200: inline_serializer(
                name="RejectDocumentsResponse",
                fields={
                    "message": serializers.CharField(),
                    "user": serializers.JSONField(),
                },
            ),
            400: error_response_serializer,
            404: error_response_serializer,
        },
        examples=[
            OpenApiExample(
                "Reject documents direct example",
                value={
                    "user_id": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
                    "rejection_reason": "Tax ID document is missing.",
                    "verification_notes": "Upload the missing file and resubmit.",
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        user_id = request.data.get('user_id')
        rejection_reason = request.data.get('rejection_reason', '')
        verification_notes = request.data.get('verification_notes', '')
        
        if not user_id:
            return Response({'error': 'user_id is required'}, status=status.HTTP_400_BAD_REQUEST)
        
        if not rejection_reason:
            return Response({'error': 'rejection_reason is required'}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            user = get_by_identifier(
                User.objects.filter(role__in=[Roles.B2B, Roles.B2C]),
                user_id
            )
        except User.DoesNotExist:
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)

        profile = user.get_profile()
        if not profile:
            return Response({'error': 'User profile not found'}, status=status.HTTP_404_NOT_FOUND)

        user.documents_verified = False
        user.documents_verification_status = DocumentStatus.REJECTED
        user.documents_verified_at = None
        user.rejection_reason = rejection_reason
        user.save()
        
        profile.documents_verified = False
        profile.verified_at = None
        profile.verification_notes = verification_notes
        profile.save()

        if user.role == Roles.B2B:
            company = get_user_company(user)
            if company:
                company.is_verified = False
                company.business_license_verified = False
                company.verified_at = None
                company.verified_by = None
                company.save(update_fields=[
                    'is_verified', 'business_license_verified',
                    'verified_at', 'verified_by', 'updated_at',
                ])

        AuditLogService.log(
            user=request.user,
            action=AuditLogAction.DOCUMENT_REJECTED,
            category=AuditLogCategory.DOCUMENT,
            description=f"Documents rejected for {user.get_full_name()} ({user.email})",
            resource=user,
            data={
                'verifier': request.user.email,
                'rejection_reason': rejection_reason,
                'verification_notes': verification_notes,
                'user_role': user.role
            },
            request=request
        )

        send_account_rejected_email(user, rejection_reason)

        return Response({
            'message': 'Documents rejected successfully',
            'user': EmployerListSerializer(user).data
        }, status=status.HTTP_200_OK)


class ContactApplicantView(APIView):
    """POST /accounts/admin/contact-applicant — flag an issue with an
    applicant's submitted documents without rejecting the account. Unlike
    VerifyDocumentsView/RejectDocumentsView, this never touches
    documents_verified / company.is_verified - it's purely a message, for
    cases like "your registration certificate photo is a bit blurry,
    could you re-upload it" that don't warrant a full rejection."""
    permission_classes = [IsAuthenticated, CanVerifyDocuments]

    @extend_schema(
        summary="Contact an applicant about their documents",
        request=inline_serializer(
            name="ContactApplicantRequest",
            fields={
                "user_id": serializers.CharField(),
                "message": serializers.CharField(),
            },
        ),
        responses={
            200: inline_serializer(
                name="ContactApplicantResponse",
                fields={"message": serializers.CharField()},
            ),
            400: error_response_serializer,
            404: error_response_serializer,
        },
    )
    def post(self, request):
        user_id = request.data.get('user_id')
        contact_message = request.data.get('message', '').strip()

        if not user_id:
            return Response({'error': 'user_id is required'}, status=status.HTTP_400_BAD_REQUEST)
        if not contact_message:
            return Response({'error': 'message is required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            user = get_by_identifier(
                User.objects.filter(role__in=[Roles.B2B, Roles.B2C]),
                user_id
            )
        except User.DoesNotExist:
            return Response({'error': 'User not found'}, status=status.HTTP_404_NOT_FOUND)

        send_admin_contact_email(user, contact_message, request.user)

        AuditLogService.log(
            user=request.user,
            action=AuditLogAction.DOCUMENT_CONTACT_REQUESTED,
            category=AuditLogCategory.DOCUMENT,
            description=f"Admin contacted {user.get_full_name()} ({user.email}) about their documents",
            resource=user,
            data={'verifier': request.user.email, 'message': contact_message, 'user_role': user.role},
            request=request
        )

        return Response({'message': 'Message sent to applicant'}, status=status.HTTP_200_OK)


class AdminDashboardStatsView(APIView):
    permission_classes = [IsAuthenticated, IsAdminOrSuperAdmin]

    @extend_schema(
        summary="Get admin dashboard statistics",
        responses={200: admin_dashboard_stats_response_serializer},
    )
    def get(self, request):
        total_users = User.objects.count()
        total_admins = User.objects.filter(role__in=[Roles.SUPERADMIN, Roles.ADMIN]).count()
        total_b2c = User.objects.filter(role=Roles.B2C).count()
        total_b2b = User.objects.filter(role=Roles.B2B).count()
        
        pending_email = User.objects.filter(is_verified=False).count()
        # Document verification only ever applies to B2B/B2C accounts (see
        # DocumentVerificationView, PendingVerificationListView, and
        # EmployerListView, which all scope the same way) - ADMIN/SUPERADMIN/
        # B2B_TEAM_MEMBER default to PENDING and are never actively verified,
        # so counting them here inflated these stats relative to every other
        # admin page showing the same concept.
        verifiable_roles = [Roles.B2B, Roles.B2C]
        pending_documents = User.objects.filter(
            documents_verification_status=DocumentStatus.PENDING,
            role__in=verifiable_roles,
        ).count()

        approved_documents = User.objects.filter(
            documents_verification_status=DocumentStatus.APPROVED,
            role__in=verifiable_roles,
        ).count()

        rejected_documents = User.objects.filter(
            documents_verification_status=DocumentStatus.REJECTED,
            role__in=verifiable_roles,
        ).count()
        
        recent_users = User.objects.order_by('-created_at')[:10]
        recent_users_data = EmployerListSerializer(recent_users, many=True).data
        
        return Response({
            'user_stats': {
                'total_users': total_users,
                'total_admins': total_admins,
                'total_b2c': total_b2c,
                'total_b2b': total_b2b,
            },
            'verification_stats': {
                'pending_email': pending_email,
                'pending_documents': pending_documents,
                'approved_documents': approved_documents,
                'rejected_documents': rejected_documents,
            },
            'recent_users': recent_users_data
        })

def serialize_company_document_request(document_request, request):
    document_url = None
    if document_request.document:
        document_url = request.build_absolute_uri(document_request.document.url)
    return {
        "id": document_request.id,
        "name": document_request.document_name,
        "document_name": document_request.document_name,
        "status": document_request.status,
        "document_url": document_url,
        "document": document_url,
        "requested_at": document_request.created_at,
        "created_at": document_request.created_at,
        "uploaded_at": document_request.uploaded_at,
    }


class AdminCompanyDocumentRequestsView(APIView):
    permission_classes = [IsAuthenticated, CanVerifyDocuments]

    def _get_company_owner(self, user_id):
        try:
            user = get_by_identifier(User.objects.filter(role=Roles.B2B), user_id)
        except User.DoesNotExist:
            return None, Response({"error": "Company owner not found"}, status=status.HTTP_404_NOT_FOUND)
        company = get_user_company(user)
        if not company:
            return None, Response({"error": "Company not found"}, status=status.HTTP_404_NOT_FOUND)
        return (user, company), None

    def get(self, request, user_id):
        owner_company, error = self._get_company_owner(user_id)
        if error:
            return error
        _, company = owner_company
        items = company.document_requests.select_related("requested_by").all()
        return Response({
            "results": [serialize_company_document_request(item, request) for item in items]
        })

    def post(self, request, user_id=None):
        user_id = user_id or request.data.get("user_id")
        if not user_id:
            return Response({"user_id": "This field is required."}, status=status.HTTP_400_BAD_REQUEST)
        owner_company, error = self._get_company_owner(user_id)
        if error:
            return error
        user, company = owner_company

        document_name = str(request.data.get("name", request.data.get("document_name", ""))).strip()
        if not document_name or len(document_name) > 255:
            return Response(
                {"name": "Provide a document name of 1 to 255 characters."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        document_request = CompanyDocumentRequest.objects.create(
            company=company,
            requested_by=request.user,
            document_name=document_name,
        )
        try:
            send_document_request_email(user, document_name)
        except Exception:
            logger.exception("Unable to send document request email to %s", user.email)
        AuditLogService.log(
            user=request.user,
            action=AuditLogAction.USER_UPDATED,
            category=AuditLogCategory.DOCUMENT,
            description=f"Requested {document_name} from {company.name}",
            resource=user,
            data={"document_request_id": document_request.id, "document_name": document_name},
            request=request,
        )
        return Response(
            serialize_company_document_request(document_request, request),
            status=status.HTTP_201_CREATED,
        )


class CompanyDocumentRequestsView(APIView):
    permission_classes = [IsAuthenticated, IsB2BUserOrTeamMember]

    def get(self, request):
        company = get_user_company(request.user)
        if not company:
            return Response({"error": "Company not found"}, status=status.HTTP_404_NOT_FOUND)
        items = company.document_requests.all()
        return Response({
            "results": [serialize_company_document_request(item, request) for item in items]
        })


class CompanyDocumentRequestUploadView(APIView):
    permission_classes = [IsAuthenticated, IsB2BUserOrTeamMember]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, request_id):
        company = get_user_company(request.user)
        if not company:
            return Response({"error": "Company not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            document_request = CompanyDocumentRequest.objects.get(id=request_id, company=company)
        except CompanyDocumentRequest.DoesNotExist:
            return Response({"error": "Document request not found"}, status=status.HTTP_404_NOT_FOUND)

        if document_request.status != CompanyDocumentRequest.PENDING:
            return Response({"error": "This document request is no longer pending."},
                            status=status.HTTP_400_BAD_REQUEST)
        document = request.FILES.get("document")
        if not document:
            return Response({"error": "No document provided"}, status=status.HTTP_400_BAD_REQUEST)
        if document.name.rsplit(".", 1)[-1].lower() not in {"pdf", "jpg", "jpeg", "png"}:
            return Response({"error": "Only PDF, JPG, JPEG, or PNG files are accepted."},
                            status=status.HTTP_400_BAD_REQUEST)

        document_request.document = document
        document_request.status = CompanyDocumentRequest.UPLOADED
        document_request.uploaded_at = timezone.now()
        document_request.save(update_fields=["document", "status", "uploaded_at", "updated_at"])
        return Response(serialize_company_document_request(document_request, request))


class CompanyProfileView(APIView):
    permission_classes = [IsAuthenticated, IsB2BUser]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @extend_schema(
        summary="Get company profile",
        responses={200: CompanySerializer, 400: error_response_serializer, 404: error_response_serializer},
    )
    def get(self, request):
        try:
            if hasattr(request.user, 'managed_company'):
                company = request.user.managed_company
                serializer = CompanySerializer(company, context={'request': request})
                return Response(serializer.data)

            if hasattr(request.user, 'company_profile') and request.user.company_profile.company:
                company = request.user.company_profile.company
                serializer = CompanySerializer(company, context={'request': request})
                return Response(serializer.data)
            
            return Response(
                {'error': 'No company found for this user'},
                status=status.HTTP_404_NOT_FOUND
            )
            
        except Exception as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )

    @extend_schema(
        summary="Update company profile",
        request=company_update_request_serializer,
        responses={200: CompanySerializer, 400: error_response_serializer, 404: error_response_serializer},
        examples=[
            OpenApiExample(
                "Company profile patch example",
                value={
                    "name": "ABC Solutions Ltd",
                    "industry": "Technology",
                    "phone_number": "+251922334455",
                    "city": "Addis Ababa",
                },
                request_only=True,
            ),
        ],
    )
    def patch(self, request):
        try:
            if hasattr(request.user, 'managed_company'):
                company = request.user.managed_company
            elif hasattr(request.user, 'company_profile') and request.user.company_profile.company:
                company = request.user.company_profile.company
            else:
                return Response(
                    {'error': 'No company found for this user'},
                    status=status.HTTP_404_NOT_FOUND
                )
            
            serializer = CompanySerializer(company, data=request.data, partial=True, context={'request': request})

            if serializer.is_valid():
                serializer.save()
                
                if hasattr(request.user, 'company_profile'):
                    profile = request.user.company_profile
                    if 'name' in request.data:
                        profile.company_name = request.data['name']
                    if 'phone_number' in request.data:
                        profile.phone_number = request.data['phone_number']
                    if 'country' in request.data:
                        profile.country = request.data['country']
                    if 'city' in request.data:
                        profile.city = request.data['city']
                    if 'address' in request.data:
                        profile.address = request.data['address']
                    if 'website' in request.data:
                        profile.website = request.data['website']
                    if 'industry' in request.data:
                        profile.industry = request.data['industry']
                    profile.save()

                # An address edited here (older clients) moves the Main Office entry too.
                if any(key in request.data for key in ('address', 'city', 'country')):
                    company.refresh_from_db()
                    company.business_addresses.filter(address_type=BusinessAddress.TYPE_MAIN).update(
                        street=company.address, city=company.city, country=company.country,
                    )
                
                return Response(serializer.data)
            
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
            
        except Exception as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )

def _owned_company(user):
    if hasattr(user, 'managed_company'):
        return user.managed_company
    profile = getattr(user, 'company_profile', None)
    return profile.company if profile else None


def _sync_main_address(company):
    """The rest of the app (agreements, invoices, admin) reads the single
    Company.address/city/country, so keep it equal to the MAIN entry."""
    main = company.business_addresses.filter(address_type=BusinessAddress.TYPE_MAIN).first()
    if main is None:
        return
    company.address, company.city, company.country = main.street, main.city, main.country
    company.save(update_fields=['address', 'city', 'country', 'updated_at'])
    profile = getattr(company.admin_user, 'company_profile', None)
    if profile is not None:
        profile.address, profile.city, profile.country = main.street, main.city, main.country
        profile.save(update_fields=['address', 'city', 'country', 'updated_at'])


class BusinessAddressListView(APIView):
    """GET/POST /companies/profile/addresses - the company owner's list of
    business addresses (Company Profile page)."""
    permission_classes = [IsAuthenticated, IsB2BUser]

    def get(self, request):
        company = _owned_company(request.user)
        if company is None:
            return Response({'error': 'No company found for this user'}, status=status.HTTP_404_NOT_FOUND)
        return Response(BusinessAddressSerializer(company.business_addresses.all(), many=True).data)

    def post(self, request):
        company = _owned_company(request.user)
        if company is None:
            return Response({'error': 'No company found for this user'}, status=status.HTTP_404_NOT_FOUND)
        if company.business_addresses.count() >= 20:
            return Response({'detail': 'A company can have at most 20 addresses.'}, status=status.HTTP_400_BAD_REQUEST)
        serializer = BusinessAddressSerializer(data=request.data, context={'company': company})
        serializer.is_valid(raise_exception=True)
        address = serializer.save(company=company)
        _sync_main_address(company)
        return Response(BusinessAddressSerializer(address).data, status=status.HTTP_201_CREATED)


class BusinessAddressDetailView(APIView):
    """PATCH/DELETE /companies/profile/addresses/<id>."""
    permission_classes = [IsAuthenticated, IsB2BUser]

    def _get(self, request, address_id):
        company = _owned_company(request.user)
        if company is None:
            raise NotFound('No company found for this user')
        try:
            return company, get_by_identifier(company.business_addresses.all(), address_id)
        except BusinessAddress.DoesNotExist:
            raise NotFound('Address not found')

    def patch(self, request, address_id):
        company, address = self._get(request, address_id)
        serializer = BusinessAddressSerializer(
            address, data=request.data, partial=True, context={'company': company},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        _sync_main_address(company)
        return Response(serializer.data)

    def delete(self, request, address_id):
        company, address = self._get(request, address_id)
        if address.address_type == BusinessAddress.TYPE_MAIN:
            return Response(
                {'detail': 'The Main Office cannot be removed. Edit it, or make another address the Main Office first.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        address.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class MyCompanyInfoView(APIView):
    permission_classes = [IsAuthenticated, IsB2BTeamMember]

    @extend_schema(
        summary="Get my company info",
        responses={200: my_company_info_response_serializer, 404: error_response_serializer},
    )
    def get(self, request):
        try:
            profile = request.user.team_member_profile
            company = profile.company
            
            from api.payments.models import Subscription
            active_subscription = Subscription.objects.filter(
                company=company,
                status__in=['ACTIVE', 'TRIALING']
            ).first()
            
            data = {
                'id': company.id,
                'name': company.name,
                'registration_number': company.registration_number,
                'company_size': company.company_size,
                'industry': company.industry,
                'country': company.country,
                'city': company.city,
                'address': company.address,
                'phone_number': company.phone_number,
                'website': company.website,
                'is_verified': company.is_verified,
                'subscription': {
                    'status': active_subscription.status if active_subscription else None,
                    'plan': active_subscription.stripe_price.name if active_subscription and active_subscription.stripe_price else None,
                } if active_subscription else None
            }
            return Response(data)
            
        except (TeamMemberProfile.DoesNotExist, AttributeError):
            return Response(
                {'error': 'Team member profile not found'},
                status=status.HTTP_404_NOT_FOUND
            )
class TeamMemberListView(APIView):
    permission_classes = [IsAuthenticated, IsB2BUser]

    @extend_schema(
        summary="List team members",
        responses={200: TeamMemberProfileSerializer(many=True), 400: error_response_serializer, 404: error_response_serializer},
    )
    def get(self, request):
        try:
            if not hasattr(request.user, 'company_profile'):
                return Response(
                    {'error': 'No company profile found'},
                    status=status.HTTP_404_NOT_FOUND
                )
            
            company = request.user.company_profile.company
            team_members = TeamMemberProfile.objects.filter(
                company=company
            ).select_related('user').order_by('-created_at')
            
            serializer = TeamMemberProfileSerializer(team_members, many=True)
            return Response(serializer.data)
            
        except Exception as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )


class InviteTeamMemberView(APIView):
    permission_classes = [IsAuthenticated, IsB2BUser]

    @extend_schema(
        summary="Invite a team member",
        request=InviteTeamMemberSerializer,
        responses={
            201: inline_serializer(
                name="InviteTeamMemberResponse",
                fields={
                    "message": serializers.CharField(),
                    "invitation": serializers.JSONField(),
                },
            ),
            400: error_response_serializer,
            404: error_response_serializer,
        },
        examples=[
            OpenApiExample(
                "Invite team member example",
                value={
                    "email": "recruiter@example.com",
                    "first_name": "Liya",
                    "last_name": "Bekele",
                    "job_title": "Recruiter",
                    "department": "Talent",
                    "phone_number": "+251911000000",
                    "permissions": ["add_candidates", "set_evaluation"],
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = InviteTeamMemberSerializer(data=request.data)
        
        if serializer.is_valid():
            try:
                if not hasattr(request.user, 'company_profile'):
                    return Response(
                        {'error': 'No company profile found'},
                        status=status.HTTP_404_NOT_FOUND
                    )
                
                company = request.user.company_profile.company
                
                token = secrets.token_urlsafe(32)
                
                expires_at = timezone.now() + timedelta(days=7)
                
                invitation = TeamInvitation.objects.create(
                    company=company,
                    invited_by=request.user,
                    email=serializer.validated_data['email'],
                    first_name=serializer.validated_data['first_name'],
                    last_name=serializer.validated_data['last_name'],
                    job_title=serializer.validated_data['job_title'],
                    permissions=serializer.validated_data.get('permissions', []),
                    token=token,
                    expires_at=expires_at
                )
                
                try:
                    
                    send_team_invitation_email(invitation, request)
                    
                except Exception as email_error:
                    print(f"Email sending failed: {str(email_error)}")
                
                AuditLogService.log(
                    user=request.user,
                    action=AuditLogAction.TEAM_MEMBER_INVITED,
                    category=AuditLogCategory.TEAM,
                    description=f"Team member invited: {invitation.email} to {company.name}",
                    resource=invitation,
                    data={
                        'invited_email': invitation.email,
                        'job_title': invitation.job_title,
                        'permissions': invitation.permissions
                    },
                    request=request
                )
                
                return Response({
                    'message': 'Invitation sent successfully',
                    'invitation': TeamInvitationSerializer(invitation).data
                }, status=status.HTTP_201_CREATED)
                
            except Exception as e:
                return Response(
                    {'error': str(e)},
                    status=status.HTTP_400_BAD_REQUEST
                )
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class PendingInvitationsView(APIView):
    permission_classes = [IsAuthenticated, IsB2BUser]

    @extend_schema(
        summary="List pending invitations",
        responses={200: TeamInvitationSerializer(many=True), 400: error_response_serializer, 404: error_response_serializer},
    )
    def get(self, request):
        try:
            if not hasattr(request.user, 'company_profile'):
                return Response(
                    {'error': 'No company profile found'},
                    status=status.HTTP_404_NOT_FOUND
                )
            
            company = request.user.company_profile.company
            invitations = TeamInvitation.objects.filter(
                company=company,
                status='PENDING'
            ).order_by('-created_at')
            
            serializer = TeamInvitationSerializer(invitations, many=True)
            return Response(serializer.data)
            
        except Exception as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )


class CancelInvitationView(APIView):
    permission_classes = [IsAuthenticated, IsB2BUser]

    @extend_schema(
        summary="Cancel a pending invitation",
        request=None,
        responses={200: message_response_serializer, 400: error_response_serializer, 404: error_response_serializer},
    )
    def post(self, request, invitation_id):
        try:
            if not hasattr(request.user, 'company_profile'):
                return Response(
                    {'error': 'No company profile found'},
                    status=status.HTTP_404_NOT_FOUND
                )
            
            # Same public_id-vs-PK mismatch as TeamMemberDetailView below -
            # TeamInvitationSerializer (PublicIdModelSerializer) returns
            # "id" as the public_id UUID, not the raw PK.
            invitation = get_by_identifier(
                TeamInvitation.objects.filter(
                    company=request.user.company_profile.company,
                    status='PENDING',
                ),
                invitation_id,
            )
            
            invitation.status = 'CANCELLED'
            invitation.save()
            
            AuditLogService.log(
                user=request.user,
                action=AuditLogAction.TEAM_MEMBER_REMOVED,
                category=AuditLogCategory.TEAM,
                description=f"Team invitation cancelled for {invitation.email}",
                resource=invitation,
                data={'cancelled_by': request.user.email},
                request=request
            )
            
            return Response({'message': 'Invitation cancelled successfully'})
            
        except TeamInvitation.DoesNotExist:
            return Response(
                {'error': 'Invitation not found or cannot be cancelled'},
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {'error': str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )


class AcceptInvitationView(APIView):
    permission_classes = []
    authentication_classes = []

    @extend_schema(
        summary="Look up a team invitation by its token",
        description=(
            "Public: the invitation link's page uses it to show the inviting "
            "company's name and logo before the invitee sets a password. "
            "Only the holder of the secret token learns anything."
        ),
        responses={
            200: inline_serializer(
                name="InvitationDetailsResponse",
                fields={
                    "valid": serializers.BooleanField(),
                    "status": serializers.CharField(),
                    "company_name": serializers.CharField(),
                    "company_logo": serializers.CharField(allow_null=True),
                    "email": serializers.EmailField(),
                    "first_name": serializers.CharField(),
                    "last_name": serializers.CharField(),
                    "job_title": serializers.CharField(),
                },
            ),
            404: error_response_serializer,
        },
    )
    def get(self, request):
        token = (request.query_params.get('token') or '').strip()
        invitation = (
            TeamInvitation.objects.select_related('company').filter(token=token).first()
            if token else None
        )
        if invitation is None:
            return Response({'error': 'Invitation not found'}, status=status.HTTP_404_NOT_FOUND)

        company = invitation.company
        logo = None
        if company.logo:
            try:
                logo = request.build_absolute_uri(company.logo.url)
            except ValueError:
                logo = None
        state = invitation.status
        if state == 'PENDING' and not invitation.is_valid():
            state = 'EXPIRED'
        return Response({
            'valid': state == 'PENDING',
            'status': state,
            'company_name': company.name,
            'company_logo': logo,
            'email': invitation.email,
            'first_name': invitation.first_name,
            'last_name': invitation.last_name,
            'job_title': invitation.job_title,
        })

    @extend_schema(
        summary="Accept a team invitation",
        request=AcceptInvitationSerializer,
        responses={
            201: inline_serializer(
                name="AcceptInvitationResponse",
                fields={
                    "message": serializers.CharField(),
                    "email": serializers.EmailField(),
                },
            ),
            400: error_response_serializer,
        },
        examples=[
            OpenApiExample(
                "Accept invitation example",
                value={
                    "token": "invitation-token",
                    "password": "Password123!",
                    "confirm_password": "Password123!",
                },
                request_only=True,
            ),
        ],
    )
    def post(self, request):
        serializer = AcceptInvitationSerializer(data=request.data)
        
        if serializer.is_valid():
            token = serializer.validated_data['token']
            
            try:
                invitation = TeamInvitation.objects.get(
                    token=token,
                    status='PENDING'
                )
                
                if not invitation.is_valid():
                    return Response(
                        {'error': 'Invitation has expired'},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                
                user = User.objects.create_user(
                    email=invitation.email,
                    password=serializer.validated_data['password'],
                    first_name=invitation.first_name,
                    last_name=invitation.last_name,
                    role=Roles.B2B_TEAM_MEMBER,
                    is_verified=True,
                    company=invitation.company
                )
                
                team_profile = TeamMemberProfile.objects.create(
                    user=user,
                    company=invitation.company,
                    job_title=invitation.job_title,
                    permissions=invitation.permissions,
                    invitation_accepted_at=timezone.now(),
                    invited_by=invitation.invited_by
                )
                
                invitation.status = 'ACCEPTED'
                invitation.accepted_at = timezone.now()
                invitation.save()
                
                AuditLogService.log(
                    user=user,
                    action=AuditLogAction.TEAM_MEMBER_JOINED,
                    category=AuditLogCategory.TEAM,
                    description=f"Team member joined: {user.email} joined {invitation.company.name}",
                    resource=user,
                    data={
                        'company': invitation.company.name,
                        'job_title': invitation.job_title,
                        'invited_by': invitation.invited_by.email if invitation.invited_by else None
                    },
                    request=request
                )
                
                return Response({
                    'message': 'Invitation accepted successfully. You can now log in.',
                    'email': user.email
                }, status=status.HTTP_201_CREATED)
                
            except TeamInvitation.DoesNotExist:
                return Response(
                    {'error': 'Invalid invitation token'},
                    status=status.HTTP_400_BAD_REQUEST
                )
            except Exception as e:
                return Response(
                    {'error': str(e)},
                    status=status.HTTP_400_BAD_REQUEST
                )
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class TeamMemberDetailView(APIView):
    permission_classes = [IsAuthenticated, IsB2BUser]

    def get_object(self, member_id, user):
        try:
            if not hasattr(user, 'company_profile'):
                return None

            company = user.company_profile.company
            # TeamMemberProfileSerializer (PublicIdModelSerializer) returns
            # "id" as the public_id UUID, not the raw PK - a plain
            # TeamMemberProfile.objects.get(id=member_id) never matched
            # what the frontend actually sends back here, so this endpoint
            # 404'd on every edit/remove. get_by_identifier accepts either
            # form, matching the convention used everywhere else in the app.
            return get_by_identifier(
                TeamMemberProfile.objects.filter(company=company), member_id,
            )
        except TeamMemberProfile.DoesNotExist:
            return None
    
    @extend_schema(
        summary="Get a team member",
        responses={200: TeamMemberProfileSerializer, 404: error_response_serializer},
    )
    def get(self, request, member_id):
        member = self.get_object(member_id, request.user)
        if not member:
            return Response(
                {'error': 'Team member not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = TeamMemberProfileSerializer(member)
        return Response(serializer.data)

    @extend_schema(
        summary="Update a team member",
        request=TeamMemberUpdateSerializer,
        responses={200: TeamMemberProfileSerializer, 400: error_response_serializer, 404: error_response_serializer},
        examples=[
            OpenApiExample(
                "Team member update example",
                value={
                    "job_title": "Senior Recruiter",
                    "department": "Talent",
                    "phone_number": "+251911000001",
                    "permissions": ["add_candidates", "set_scores"],
                },
                request_only=True,
            ),
        ],
    )
    def patch(self, request, member_id):
        member = self.get_object(member_id, request.user)
        if not member:
            return Response(
                {'error': 'Team member not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        serializer = TeamMemberUpdateSerializer(member, data=request.data, partial=True)
        if serializer.is_valid():
            serializer.save()
            AuditLogService.log(
                user=request.user,
                action=AuditLogAction.TEAM_MEMBER_UPDATED,
                category=AuditLogCategory.TEAM,
                description=f"Team member updated: {member.user.email}",
                resource=member,
                data={'changes': request.data, 'updated_by': request.user.email},
                request=request
            )
            return Response(TeamMemberProfileSerializer(member).data)
        
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
    
    @extend_schema(
        summary="Remove a team member",
        request=None,
        responses={200: message_response_serializer, 404: error_response_serializer},
    )
    def delete(self, request, member_id):
        member = self.get_object(member_id, request.user)
        if not member:
            return Response(
                {'error': 'Team member not found'},
                status=status.HTTP_404_NOT_FOUND
            )
        
        user = member.user
        user.is_active = False
        user.save()
        
        member.delete()
        
        AuditLogService.log(
            user=request.user,
            action=AuditLogAction.TEAM_MEMBER_REMOVED,
            category=AuditLogCategory.TEAM,
            description=f"Team member removed: {user.email}",
            data={'removed_by': request.user.email},
            request=request
        )
        
        return Response({'message': 'Team member removed successfully'})

class TeamMemberPermissionsView(APIView):
    permission_classes = [IsAuthenticated, IsB2BUser]

    @extend_schema(
        summary="List available team permissions",
        responses={200: team_member_permissions_list_response_serializer},
    )
    def get(self, request):
        permissions = [
            {'key': p[0], 'label': p[1]}
            for p in CompanyTeamPermissions.CHOICES
        ]
        return Response({'results': permissions})
