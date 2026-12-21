import re

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenObtainPairSerializer
from .models import BusinessAddress, Company, TeamInvitation, TeamMemberProfile, User, IndividualEmployerProfile, CompanyEmployerProfile, AdminProfile
from api.core.constants import AdminPermissions, CompanyTeamPermissions, Roles
from api.core.serializers import PublicIdModelSerializer
import random

class CustomTokenObtainPairSerializer(TokenObtainPairSerializer):
    username_field = "email"

    @classmethod
    def get_token(cls, user):
        """Every login (password, OAuth, invitation) mints its tokens here.

        The "pwc" claim records which password the token was issued under, to the
        microsecond; PasswordChangeAwareJWTAuthentication rejects it once the
        password changes. Access tokens made from this refresh token inherit it.
        """
        from .authentication import password_changed_claim

        token = super().get_token(user)
        token["pwc"] = password_changed_claim(user)
        return token

    def validate(self, attrs):
        data = super().validate(attrs)

        if not self.user.is_verified:
            raise AuthenticationFailed("Email verification is required before login.")
        
        data['user_id'] = str(self.user.public_id)
        data['role'] = self.user.role
        data['is_superuser'] = self.user.is_superuser
        data['is_staff'] = self.user.is_staff
        data['is_verified'] = self.user.is_verified
        data['documents_verified'] = self.user.documents_verified
        data['full_name'] = self.user.get_full_name()

        return data


class UserRegistrationSerializer(serializers.Serializer):
    email = serializers.EmailField()
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    password = serializers.CharField(write_only=True, min_length=8)
    confirm_password = serializers.CharField(write_only=True, min_length=8)
    # The registration checkbox (unchecked by default, required). Recorded
    # as a PRIVACY_TERMS acceptance of the current version, in the language
    # the documents were shown in.
    terms_accepted = serializers.BooleanField(write_only=True)
    terms_language = serializers.ChoiceField(choices=["en", "ar"], required=False, default="en", write_only=True)

    TERMS_REQUIRED_MESSAGE = "Please accept the Terms and Privacy Policy to create an account."

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # An admin creating an account on someone's behalf can't tick the
        # box for them: no checkbox is required and none is recorded.
        if self.context.get("created_by_admin"):
            self.fields["terms_accepted"].required = False

    def validate_terms_accepted(self, value):
        if value is not True and not self.context.get("created_by_admin"):
            raise serializers.ValidationError(self.TERMS_REQUIRED_MESSAGE)
        return value

    def validate_email(self, value):
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError("User with this email already exists.")
        return value
    
    def validate(self, data):
        if data['password'] != data['confirm_password']:
            raise serializers.ValidationError({"confirm_password": "Passwords do not match."})
        return data
    
    def record_terms_acceptance(self, user, *, statement):
        """Store the registration checkbox as a PRIVACY_TERMS acceptance -
        the same record the signed-in acceptance flow writes - plus an
        audit entry with the exact statement the user ticked."""
        from django.utils import timezone

        from api.audit.services import AuditLogService
        from api.contracts.constants import CURRENT_VERSIONS
        from api.contracts.models import Agreement
        from api.core.constants import (
            AgreementMethod, AgreementStatus, AgreementType, AuditLogAction, AuditLogCategory,
        )

        from api.audit.request_context import get_client_ip

        request = self.context.get("request")
        meta = getattr(request, "META", {}) if request is not None else {}
        version = CURRENT_VERSIONS[AgreementType.PRIVACY_TERMS]
        agreement = Agreement.objects.create(
            user=user,
            agreement_type=AgreementType.PRIVACY_TERMS,
            version=version,
            method=AgreementMethod.CHECKBOX,
            status=AgreementStatus.SIGNED,
            language=self.validated_data.get("terms_language") or "en",
            accepted_at=timezone.now(),
            ip_address=get_client_ip(request),
            user_agent=meta.get("HTTP_USER_AGENT", ""),
        )
        AuditLogService.log(
            user=user,
            action=AuditLogAction.AGREEMENT_ACCEPTED,
            category=AuditLogCategory.DOCUMENT,
            description=f"Accepted PRIVACY_TERMS v{version} via registration checkbox",
            resource=agreement,
            data={"agreement_type": AgreementType.PRIVACY_TERMS, "version": version,
                  "statement": statement, "language": agreement.language},
            request=request,
        )
        return agreement

    def create_user(self, role, **kwargs):
        verification_code = ''.join([str(random.randint(0, 9)) for _ in range(5)])
        
        user = User.objects.create_user(
            email=kwargs['email'],
            password=kwargs['password'],
            first_name=kwargs['first_name'],
            last_name=kwargs['last_name'],
            role=role,
            is_active=True,
            is_verified=False,
            email_verification_code=verification_code,
            email_verification_code_sent_at=timezone.now(),
        )
        return user


class B2CRegistrationSerializer(UserRegistrationSerializer):
    TERMS_STATEMENT = (
        "I confirm that I am 18 years or older and agree to the applicable Terms and Privacy Policy."
    )
    TERMS_REQUIRED_MESSAGE = (
        "Please confirm you are 18 years or older and accept the Terms and Privacy Policy."
    )

    passport_id = serializers.CharField(max_length=50)
    # Job Title is no longer asked at registration (improvement deck, B2C).
    job_role = serializers.ChoiceField(choices=[], required=False, allow_blank=True)
    nationality = serializers.ChoiceField(choices=[])
    preferred_language = serializers.ChoiceField(choices=[])
    phone_number = serializers.CharField(max_length=20)
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    address = serializers.CharField(required=False, allow_blank=True, max_length=255)

    # Location & Localization - all optional, detected/suggested client-side
    # and confirmed by the user, never forced (see location-detection.ts).
    country_of_residence = serializers.ChoiceField(choices=[], required=False, allow_null=True, allow_blank=True)
    target_market = serializers.ChoiceField(choices=[], required=False, allow_null=True, allow_blank=True)
    timezone = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=64)
    # Required when the matching list value is "OT" (Other).
    nationality_other = serializers.CharField(required=False, allow_blank=True, max_length=100)
    country_of_residence_other = serializers.CharField(required=False, allow_blank=True, max_length=100)
    target_city = serializers.CharField(required=False, allow_blank=True, max_length=100)

    # No longer collected at registration - the upload UI is hidden on the
    # frontend's candidate/page.tsx; can be uploaded later from the profile.
    id_document = serializers.FileField(required=False, allow_null=True)
    resume_document = serializers.FileField(required=False, allow_null=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from api.core.constants import JobRoles, Nationalities, Languages, Countries
        self.fields['job_role'].choices = JobRoles.CHOICES
        self.fields['nationality'].choices = Nationalities.CHOICES
        self.fields['preferred_language'].choices = Languages.CHOICES
        self.fields['country_of_residence'].choices = Countries.CHOICES
        self.fields['target_market'].choices = Countries.CHOICES

    def validate(self, data):
        data = super().validate(data)
        errors = {}
        if data.get("nationality") == "OT" and not (data.get("nationality_other") or "").strip():
            errors["nationality_other"] = "Please enter your nationality."
        if data.get("country_of_residence") == "OT" and not (data.get("country_of_residence_other") or "").strip():
            errors["country_of_residence_other"] = "Please enter your country of residence."
        if errors:
            raise serializers.ValidationError(errors)
        return data

    def validate_passport_id(self, value):
        if IndividualEmployerProfile.objects.filter(passport_id=value).exists():
            raise serializers.ValidationError("Passport ID already exists.")
        return value

    def create(self, validated_data):
        profile_data = {
            'passport_id': validated_data.pop('passport_id'),
            'job_role': validated_data.pop('job_role', '') or '',
            'nationality': validated_data.pop('nationality'),
            'preferred_language': validated_data.pop('preferred_language'),
            'phone_number': validated_data.pop('phone_number'),
            'date_of_birth': validated_data.pop('date_of_birth', None),
            'address': validated_data.pop('address', ''),
            'country_of_residence': validated_data.pop('country_of_residence', None) or None,
            'target_market': validated_data.pop('target_market', None) or None,
            'timezone': validated_data.pop('timezone', None) or None,
            'nationality_other': (validated_data.pop('nationality_other', '') or '').strip(),
            'country_of_residence_other': (validated_data.pop('country_of_residence_other', '') or '').strip(),
            'target_city': (validated_data.pop('target_city', '') or '').strip(),
            'id_document': validated_data.pop('id_document', None),
            'resume_document': validated_data.pop('resume_document', None),
        }

        validated_data_terms = validated_data.pop('terms_accepted', False) and not self.context.get("created_by_admin")
        validated_data.pop('terms_language', None)
        user = self.create_user(Roles.B2C, **validated_data)
        if validated_data_terms:
            self.record_terms_acceptance(user, statement=self.TERMS_STATEMENT)
        self.context['profile_data'] = profile_data
        self.context['user'] = user
        return user


class B2BRegistrationSerializer(UserRegistrationSerializer):
    TERMS_STATEMENT = "I have read and agree to the applicable Terms and Privacy Policy."

    company_name = serializers.CharField(max_length=255)
    company_registration_number = serializers.CharField(max_length=100)
    company_size = serializers.ChoiceField(choices=[])
    country = serializers.CharField(max_length=100)
    city = serializers.CharField(max_length=100)
    preferred_language = serializers.ChoiceField(choices=[])
    phone_number = serializers.CharField(max_length=20)
    website = serializers.URLField(required=False, allow_blank=True, allow_null=True)
    industry = serializers.CharField(required=False, allow_blank=True, max_length=100)
    address = serializers.CharField(required=False, allow_blank=True, max_length=255)

    # Location & Localization - `country` above already serves as this
    # account's country of residence/registration. target_market/timezone
    # are new, optional, detected/suggested client-side, never forced.
    target_market = serializers.ChoiceField(choices=[], required=False, allow_null=True, allow_blank=True)
    timezone = serializers.CharField(required=False, allow_null=True, allow_blank=True, max_length=64)

    # All three are now collected later from Company Profile, not at
    # signup - see the "Document Uploads" removal from the registration
    # form and the matching null=True/blank=True on the two models below.
    registration_certificate = serializers.FileField(required=False, allow_null=True)
    resachetified_license = serializers.FileField(required=False, allow_null=True)
    tax_id_document = serializers.FileField(required=False, allow_null=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from api.core.constants import CompanySize, Languages, Countries
        self.fields['company_size'].choices = CompanySize.CHOICES
        self.fields['preferred_language'].choices = Languages.CHOICES
        self.fields['target_market'].choices = Countries.CHOICES

    def validate_company_registration_number(self, value):
        if CompanyEmployerProfile.objects.filter(company_registration_number=value).exists():
            raise serializers.ValidationError("Company registration number already exists.")
        if Company.objects.filter(registration_number=value).exists():
            raise serializers.ValidationError("Company registration number already exists.")
        return value
    
    def create(self, validated_data):
        profile_data = {
            'company_name': validated_data.pop('company_name'),
            'company_registration_number': validated_data.pop('company_registration_number'),
            'company_size': validated_data.pop('company_size'),
            'country': validated_data.pop('country'),
            'city': validated_data.pop('city'),
            'preferred_language': validated_data.pop('preferred_language'),
            'phone_number': validated_data.pop('phone_number'),
            'website': validated_data.pop('website', ''),
            'industry': validated_data.pop('industry', ''),
            'address': validated_data.pop('address', ''),
            'target_market': validated_data.pop('target_market', None) or None,
            'timezone': validated_data.pop('timezone', None) or None,
            'registration_certificate': validated_data.pop('registration_certificate', None),
            'resachetified_license': validated_data.pop('resachetified_license', None),
            'tax_id_document': validated_data.pop('tax_id_document', None),
        }
        
        validated_data_terms = validated_data.pop('terms_accepted', False) and not self.context.get("created_by_admin")
        validated_data.pop('terms_language', None)
        user = self.create_user(Roles.B2B, **validated_data)
        if validated_data_terms:
            self.record_terms_acceptance(user, statement=self.TERMS_STATEMENT)
        self.context['profile_data'] = profile_data
        self.context['user'] = user
        return user


class EmailVerificationSerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.CharField(max_length=6)


class ResendVerificationSerializer(serializers.Serializer):
    email = serializers.EmailField()



class ForgotPasswordSerializer(serializers.Serializer):
    email = serializers.EmailField()
    
    def validate_email(self, value):
        try:
            user = User.objects.get(email=value, is_active=True)
            self.context['user'] = user
        except User.DoesNotExist:
            pass
        return value


class ResetPasswordSerializer(serializers.Serializer):
    token = serializers.CharField()
    password = serializers.CharField(write_only=True, min_length=8)
    confirm_password = serializers.CharField(write_only=True, min_length=8)
    
    def validate(self, data):
        if data['password'] != data['confirm_password']:
            raise serializers.ValidationError({"confirm_password": "Passwords do not match."})
        return data


class ChangePasswordSerializer(serializers.Serializer):
    current_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, min_length=8)
    confirm_new_password = serializers.CharField(write_only=True, min_length=8)

    def validate_current_password(self, value):
        user = self.context['request'].user
        if not user.check_password(value):
            raise serializers.ValidationError("Current password is incorrect.")
        return value

    def validate_new_password(self, value):
        # Mirrors the policy the frontend displays and gates submission on -
        # min_length=8 alone let a password through that satisfies neither
        # of the two other requirements shown to the user.
        if not re.search(r'\d', value):
            raise serializers.ValidationError("Password must contain at least one number.")
        if not re.search(r'[!@#$%^&*(),.?":{}|<>]', value):
            raise serializers.ValidationError('Password must contain at least one symbol.')

        try:
            validate_password(value, user=self.context['request'].user)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(list(exc.messages))

        return value

    def validate(self, data):
        if data['new_password'] != data['confirm_new_password']:
            raise serializers.ValidationError({"confirm_new_password": "New passwords do not match."})

        if data['current_password'] == data['new_password']:
            raise serializers.ValidationError({"new_password": "New password must be different from current password."})

        return data

class IndividualProfileSerializer(PublicIdModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    first_name = serializers.CharField(source='user.first_name')
    last_name = serializers.CharField(source='user.last_name')
    full_name = serializers.SerializerMethodField()
    role = serializers.CharField(source='user.role', read_only=True)

    class Meta:
        model = IndividualEmployerProfile
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name', 'role',
            'passport_id', 'phone_number', 'date_of_birth', 'address',
            'job_role', 'nationality', 'preferred_language',
            'country_of_residence', 'target_market', 'timezone',
            'id_document', 'resume_document', 'additional_documents',
            'documents_verified', 'verified_at', 'verification_notes',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['documents_verified', 'verified_at', 'verification_notes', 'created_at', 'updated_at']
    
    def get_full_name(self, obj):
        return obj.user.get_full_name()
    
    def update(self, instance, validated_data):
        user_data = validated_data.pop('user', {})
        if user_data:
            user = instance.user
            if 'first_name' in user_data:
                user.first_name = user_data['first_name']
            if 'last_name' in user_data:
                user.last_name = user_data['last_name']
            user.save()
        
        return super().update(instance, validated_data)

class CompanyProfileSerializer(PublicIdModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    first_name = serializers.CharField(source='user.first_name')
    last_name = serializers.CharField(source='user.last_name')
    admin_full_name = serializers.SerializerMethodField()
    role = serializers.CharField(source='user.role', read_only=True)
    trade_license_uploaded = serializers.SerializerMethodField()
    company_is_verified = serializers.SerializerMethodField()
    business_license_verified = serializers.SerializerMethodField()
    documents_verification_status = serializers.CharField(
        source='user.documents_verification_status', read_only=True
    )

    class Meta:
        model = CompanyEmployerProfile
        fields = [
            'id', 'email', 'first_name', 'last_name', 'admin_full_name', 'role',
            'company_name', 'company_registration_number', 'company_size',
            'industry', 'phone_number', 'country', 'city', 'address',
            'target_market', 'timezone',
            'website', 'preferred_language', 'notification_preference',
            'registration_certificate', 'resachetified_license',
            'trade_license_uploaded', 'company_is_verified', 'business_license_verified',
            'documents_verification_status',
            'tax_id_document', 'additional_documents',
            'documents_verified', 'verified_at', 'verification_notes',
            'created_at', 'updated_at'
        ]
        read_only_fields = [
            'resachetified_license', 'trade_license_uploaded', 'company_is_verified',
            'business_license_verified',
            'documents_verification_status', 'documents_verified', 'verified_at',
            'verification_notes', 'created_at', 'updated_at',
        ]
    
    def get_admin_full_name(self, obj):
        return obj.user.get_full_name()

    def get_trade_license_uploaded(self, obj):
        return bool(obj.resachetified_license)

    def get_company_is_verified(self, obj):
        return bool(obj.company and obj.company.is_verified)

    def get_business_license_verified(self, obj):
        return bool(
            obj.company
            and obj.company.business_license_verified
            and obj.resachetified_license
        )
    
    def update(self, instance, validated_data):
        user_data = validated_data.pop('user', {})
        if user_data:
            user = instance.user
            if 'first_name' in user_data:
                user.first_name = user_data['first_name']
            if 'last_name' in user_data:
                user.last_name = user_data['last_name']
            user.save()
        
        return super().update(instance, validated_data)


class AdminProfileSerializer(PublicIdModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    first_name = serializers.CharField(source='user.first_name')
    last_name = serializers.CharField(source='user.last_name')
    role = serializers.CharField(source='user.role', read_only=True)
    
    class Meta:
        model = AdminProfile
        fields = [
            'id', 'email', 'first_name', 'last_name', 'role',
            'department', 'phone_number',
            'created_at', 'updated_at'
        ]
        read_only_fields = ['created_at', 'updated_at']
    
    def update(self, instance, validated_data):
        user_data = validated_data.pop('user', {})
        
        if user_data:
            user = instance.user
            if 'first_name' in user_data:
                user.first_name = user_data['first_name']
            if 'last_name' in user_data:
                user.last_name = user_data['last_name']
            user.save()
        
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        
        instance.save()
        return instance
    
class TeamMemberProfileSerializer(PublicIdModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    first_name = serializers.CharField(source='user.first_name', read_only=True)
    last_name = serializers.CharField(source='user.last_name', read_only=True)
    full_name = serializers.SerializerMethodField()
    company_name = serializers.CharField(source='company.name', read_only=True)
    company_id = serializers.IntegerField(source='company.id', read_only=True)
    invited_by_name = serializers.SerializerMethodField()
    permissions_display = serializers.SerializerMethodField()
    
    class Meta:
        model = TeamMemberProfile
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name',
            'company_id', 'company_name', 'job_title', 'department',
            'phone_number', 'permissions', 'permissions_display',
            'invited_by_name', 'invitation_accepted_at',
            'created_at', 'updated_at'
        ]
    
    def get_full_name(self, obj):
        return obj.user.get_full_name()
    
    def get_invited_by_name(self, obj):
        if obj.invited_by:
            return obj.invited_by.get_full_name()
        return None
    
    def get_permissions_display(self, obj):
        from api.core.constants import CompanyTeamPermissions
        perm_dict = dict(CompanyTeamPermissions.CHOICES)
        return [perm_dict.get(p, p) for p in obj.permissions]
class ProfileSerializer(serializers.Serializer):

    def to_representation(self, instance):
        user = instance
        # profile_picture lives on User, not any of the per-role profile
        # models below, so it's injected here once rather than duplicated
        # as a field on every branch's serializer.
        picture_url = user.profile_picture.url if user.profile_picture else None

        if user.role == Roles.B2C:
            profile = getattr(user, 'individual_profile', None)
            if profile:
                data = IndividualProfileSerializer(profile).data
                data['profile_picture'] = picture_url
                return data
        elif user.role == Roles.B2B:
            profile = getattr(user, 'company_profile', None)
            if profile:
                data = CompanyProfileSerializer(profile).data
                data['profile_picture'] = picture_url
                return data
        elif user.role in [Roles.ADMIN, Roles.SUPERADMIN]:
            profile = getattr(user, 'admin_profile', None)
            if profile:
                data = AdminProfileSerializer(profile).data
                data['profile_picture'] = picture_url
                return data
        elif user.role == Roles.B2B_TEAM_MEMBER:
            profile = getattr(user, 'team_member_profile', None)
            if profile:
                data = TeamMemberProfileSerializer(profile).data
                data['profile_picture'] = picture_url
                owner = profile.company.admin_user
                company_profile = getattr(owner, 'company_profile', None)
                data['company_is_verified'] = profile.company.is_verified
                data['business_license_verified'] = bool(
                    profile.company.business_license_verified
                    and company_profile
                    and company_profile.resachetified_license
                )
                data['trade_license_uploaded'] = bool(
                    company_profile and company_profile.resachetified_license
                )
                data['documents_verification_status'] = owner.documents_verification_status
                return data
            else:
                return {
                    'id': str(user.public_id),
                    'email': user.email,
                    'first_name': user.first_name,
                    'last_name': user.last_name,
                    'role': user.role,
                    'is_verified': user.is_verified,
                    'business_license_verified': False,
                    'department': '',
                    'phone_number': '',
                    'profile_picture': picture_url,
                }

        return {
            'id': str(user.public_id),
            'email': user.email,
            'first_name': user.first_name,
            'last_name': user.last_name,
            'role': user.role,
            'is_verified': user.is_verified,
            'profile_picture': picture_url,
        }

class AdminUserSerializer(PublicIdModelSerializer):
    full_name = serializers.SerializerMethodField()
    profile_type = serializers.SerializerMethodField()
    admin_permissions = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name',
            'role', 'is_active', 'is_verified', 'is_staff',
            'admin_permissions', 'profile_type',
            'created_at', 'updated_at', 'last_login'
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'last_login']

    def get_full_name(self, obj):
        return obj.get_full_name()

    def get_admin_permissions(self, obj):
        # Super Admins have every permission implicitly (see
        # User.has_admin_permission) rather than an explicit stored list -
        # admin_permissions is never populated for them (create_superuser
        # doesn't set it), so surface the full set here instead of showing
        # "No permissions" for an account that actually has all of them.
        if obj.role == Roles.SUPERADMIN:
            return [key for key, _ in AdminPermissions.CHOICES]
        return obj.admin_permissions or []
    
    def get_profile_type(self, obj):
        if obj.role == Roles.SUPERADMIN:
            return "Super Admin"
        elif obj.role == Roles.ADMIN:
            return "Admin"
        return "User"


class CreateAdminSerializer(serializers.Serializer):
    """Serializer for creating admin users"""
    email = serializers.EmailField()
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    password = serializers.CharField(write_only=True, min_length=8, required=False, allow_blank=True)
    confirm_password = serializers.CharField(write_only=True, min_length=8, required=False, allow_blank=True)
    permissions = serializers.ListField(
        child=serializers.ChoiceField(choices=AdminPermissions.CHOICES),
        required=False,
        default=list
    )
    department = serializers.CharField(required=False, allow_blank=True, max_length=100)
    phone_number = serializers.CharField(required=False, allow_blank=True, max_length=20)
    
    def validate_email(self, value):
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError(
                "A user with this email already exists. Admin accounts cannot be created over an existing account."
            )
        return value

    def validate(self, data):
        if not data.get('password'):
            raise serializers.ValidationError({"password": "Password is required for new users."})
        if data['password'] != data['confirm_password']:
            raise serializers.ValidationError({"confirm_password": "Passwords do not match."})
        return data

    def create(self, validated_data):
        permissions = validated_data.pop('permissions', [])
        department = validated_data.pop('department', '')
        phone_number = validated_data.pop('phone_number', '')
        validated_data.pop('confirm_password', None)
        password = validated_data.pop('password', None)

        user = User.objects.create_user(
            **validated_data,
            role=Roles.ADMIN,
            is_staff=True,
            is_verified=True,
            admin_permissions=permissions
        )

        if password:
            user.set_password(password)
            user.save()

        from api.accounts.models import AdminProfile
        AdminProfile.objects.create(
            user=user,
            department=department,
            phone_number=phone_number
        )

        return user

class EmployerListSerializer(PublicIdModelSerializer):
    full_name = serializers.SerializerMethodField()
    profile_details = serializers.SerializerMethodField()
    documents_status = serializers.SerializerMethodField()
    
    class Meta:
        model = User
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name',
            'role', 'is_active', 'is_verified', 'documents_verified',
            'documents_verification_status', 'profile_details',
            'documents_status', 'created_at'
        ]
    
    def get_full_name(self, obj):
        return obj.get_full_name()
    
    def get_profile_details(self, obj):
        profile = obj.get_profile()
        if not profile:
            return {}
        
        if obj.role == Roles.B2C:
            return {
                'passport_id': profile.passport_id,
                'phone_number': profile.phone_number,
                'nationality': profile.nationality,
                'job_role': profile.job_role
            }
        elif obj.role == Roles.B2B:
            return {
                'company_name': profile.company_name,
                'company_registration_number': profile.company_registration_number,
                'company_size': profile.company_size,
                'country': profile.country,
                'city': profile.city
            }
        return {}
    
    def get_documents_status(self, obj):
        profile = obj.get_profile()
        if not profile:
            return {}
        
        if obj.role == Roles.B2C:
            return {
                'id_document': bool(profile.id_document),
                'resume_document': bool(profile.resume_document),
                'verified': profile.documents_verified
            }
        elif obj.role == Roles.B2B:
            return {
                'registration_certificate': bool(profile.registration_certificate),
                'resachetified_license': bool(profile.resachetified_license),
                'tax_id_document': bool(profile.tax_id_document),
                'verified': profile.documents_verified
            }
        return {}

    def _absolute_file_url(self, file_field):
        if not file_field:
            return None
        url = file_field.url
        request = self.context.get('request')
        return request.build_absolute_uri(url) if request else url

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.role != Roles.B2B:
            return data

        profile = instance.get_profile()
        if not profile:
            data['documents'] = {}
            data['requested_documents'] = []
            return data

        data['documents'] = {
            'registration_certificate': self._absolute_file_url(profile.registration_certificate),
            'resachetified_license': self._absolute_file_url(profile.resachetified_license),
            'tax_id_document': self._absolute_file_url(profile.tax_id_document),
        }
        company = getattr(profile, 'company', None)
        requests = company.document_requests.all() if company else []
        data['requested_documents'] = [
            {
                'id': document_request.id,
                'name': document_request.document_name,
                'status': document_request.status,
                'document_url': self._absolute_file_url(document_request.document),
                'requested_at': document_request.created_at,
                'uploaded_at': document_request.uploaded_at,
            }
            for document_request in requests
        ]
        return data


class UserStatusUpdateSerializer(serializers.Serializer):
    is_active = serializers.BooleanField(required=False)
    is_verified = serializers.BooleanField(required=False)
    rejection_reason = serializers.CharField(required=False, allow_blank=True)
    
    def validate(self, data):
        if 'is_verified' in data and not data['is_verified']:
            if 'rejection_reason' not in data or not data['rejection_reason']:
                raise serializers.ValidationError(
                    "Rejection reason is required when rejecting verification."
                )
        return data


class DocumentVerificationSerializer(serializers.Serializer):
    user_id = serializers.CharField()
    status = serializers.ChoiceField(choices=['APPROVED', 'REJECTED'])
    rejection_reason = serializers.CharField(required=False, allow_blank=True)
    verification_notes = serializers.CharField(required=False, allow_blank=True)
    
    def validate(self, data):
        if data['status'] == 'REJECTED' and not data.get('rejection_reason'):
            raise serializers.ValidationError(
                "Rejection reason is required when rejecting documents."
            )
        return data

class BusinessAddressSerializer(PublicIdModelSerializer):
    class Meta:
        model = BusinessAddress
        fields = ['id', 'label', 'address_type', 'country', 'city', 'street', 'created_at', 'updated_at']
        read_only_fields = ['id', 'created_at', 'updated_at']

    def validate_country(self, value):
        value = (value or '').strip()
        if not value:
            raise serializers.ValidationError("Country is required.")
        return value

    def validate(self, attrs):
        company = self.context['company']
        address_type = attrs.get('address_type', getattr(self.instance, 'address_type', None))
        if address_type == BusinessAddress.TYPE_MAIN:
            others = company.business_addresses.filter(address_type=BusinessAddress.TYPE_MAIN)
            if self.instance is not None:
                others = others.exclude(pk=self.instance.pk)
            if others.exists():
                raise serializers.ValidationError(
                    {'address_type': "A company has one Main Office. Change the current one first."}
                )
        return attrs


class CompanySerializer(PublicIdModelSerializer):
    admin_name = serializers.SerializerMethodField()
    team_member_count = serializers.SerializerMethodField()
    admin_user_email = serializers.EmailField(source='admin_user.email', read_only=True)
    trade_license_uploaded = serializers.SerializerMethodField()
    business_license_verified = serializers.SerializerMethodField()
    
    class Meta:
        model = Company
        fields = [
            'id', 'name', 'registration_number', 'company_size',
            'industry', 'phone_number', 'country', 'city',
            'address', 'website', 'admin_user', 'admin_user_email', 'admin_name',
            'is_verified', 'verified_at', 'trade_license_uploaded', 'business_license_verified',
            'team_member_count', 'stamp_image', 'logo', 'roles', 'created_at', 'updated_at',
            'legal_name', 'company_type', 'description', 'business_addresses',
        ]
        read_only_fields = [
            'id', 'admin_user', 'is_verified', 'business_license_verified',
            'verified_at', 'created_at', 'updated_at', 'business_addresses',
        ]

    business_addresses = serializers.SerializerMethodField()

    def get_business_addresses(self, obj):
        return BusinessAddressSerializer(obj.business_addresses.all(), many=True).data

    def get_admin_name(self, obj):
        if obj.admin_user:
            return obj.admin_user.get_full_name()
        return None

    def get_team_member_count(self, obj):
        from api.accounts.models import User
        return User.objects.filter(company=obj, role=Roles.B2B_TEAM_MEMBER).count()

    def get_trade_license_uploaded(self, obj):
        profile = getattr(obj, 'employer_profile', None)
        return bool(profile and profile.resachetified_license)

    def get_business_license_verified(self, obj):
        profile = getattr(obj, 'employer_profile', None)
        return bool(
            obj.business_license_verified
            and profile
            and profile.resachetified_license
        )

    def validate_roles(self, value):
        if not isinstance(value, list):
            raise serializers.ValidationError("roles must be a list of strings.")
        if len(value) > 8:
            raise serializers.ValidationError("A company can have at most 8 roles.")
        cleaned = []
        for role in value:
            if not isinstance(role, str) or not role.strip():
                raise serializers.ValidationError("Each role must be a non-empty string.")
            role = role.strip()
            if len(role) > 30:
                raise serializers.ValidationError("Each role must be 30 characters or fewer.")
            if role not in cleaned:
                cleaned.append(role)
        return cleaned


class TeamMemberProfileSerializer(PublicIdModelSerializer):
    email = serializers.EmailField(source='user.email', read_only=True)
    first_name = serializers.CharField(source='user.first_name', read_only=True)
    last_name = serializers.CharField(source='user.last_name', read_only=True)
    full_name = serializers.SerializerMethodField()
    company_name = serializers.CharField(source='company.name', read_only=True)
    is_active = serializers.BooleanField(source='user.is_active', read_only=True)
    
    class Meta:
        model = TeamMemberProfile
        fields = [
            'id', 'email', 'first_name', 'last_name', 'full_name',
            'company', 'company_name', 'job_title', 'department',
            'phone_number', 'permissions', 'is_active',
            'invitation_accepted_at', 'created_at', 'updated_at'
        ]
        read_only_fields = ['id', 'company', 'invitation_accepted_at', 'created_at', 'updated_at']
    
    def get_full_name(self, obj):
        return obj.user.get_full_name()
    
    def to_representation(self, instance):
        data = super().to_representation(instance)
        perm_dict = dict(CompanyTeamPermissions.CHOICES)
        data['permissions_display'] = [perm_dict.get(p, p) for p in instance.permissions]
        return data


class InviteTeamMemberSerializer(serializers.Serializer):
    email = serializers.EmailField()
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    job_title = serializers.CharField(max_length=100)
    department = serializers.CharField(required=False, allow_blank=True, max_length=100)
    phone_number = serializers.CharField(max_length=20)
    permissions = serializers.ListField(
        child=serializers.ChoiceField(choices=CompanyTeamPermissions.CHOICES),
        required=False,
        default=list
    )
    
    def validate_email(self, value):
        if User.objects.filter(email=value).exists():
            raise serializers.ValidationError("User with this email already exists.")
        return value


class TeamInvitationSerializer(PublicIdModelSerializer):
    company_name = serializers.CharField(source='company.name', read_only=True)
    invited_by_name = serializers.SerializerMethodField()
    
    class Meta:
        model = TeamInvitation
        fields = [
            'id', 'company', 'company_name', 'invited_by', 'invited_by_name',
            'email', 'first_name', 'last_name', 'job_title',
            'permissions', 'token', 'status', 'expires_at',
            'created_at'
        ]
        read_only_fields = ['id', 'token', 'status', 'created_at']
    
    def get_invited_by_name(self, obj):
        if obj.invited_by:
            return obj.invited_by.get_full_name()
        return None


class AcceptInvitationSerializer(serializers.Serializer):
    token = serializers.CharField()
    password = serializers.CharField(write_only=True, min_length=8)
    confirm_password = serializers.CharField(write_only=True, min_length=8)
    
    def validate(self, data):
        if data['password'] != data['confirm_password']:
            raise serializers.ValidationError({"confirm_password": "Passwords do not match."})
        return data


class TeamMemberUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = TeamMemberProfile
        fields = ['job_title', 'department', 'phone_number', 'permissions']
    
    def validate_permissions(self, value):
        valid_permissions = [p[0] for p in CompanyTeamPermissions.CHOICES]
        for perm in value:
            if perm not in valid_permissions:
                raise serializers.ValidationError(f"Invalid permission: {perm}")
        return value
