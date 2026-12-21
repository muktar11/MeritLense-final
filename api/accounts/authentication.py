from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import AuthenticationFailed
from api.core.constants import Roles
from api.core.permisssions import get_user_company


def has_approved_company_license(user):
    company = get_user_company(user)
    company_profile = getattr(company, "employer_profile", None) if company else None
    return bool(
        company
        and company.business_license_verified
        and company_profile
        and company_profile.resachetified_license
    )


def password_changed_claim(user):
    """password_changed_at as whole microseconds since the epoch, or 0 if never changed."""
    changed_at = getattr(user, "password_changed_at", None)
    if not changed_at:
        return 0
    return int(changed_at.timestamp()) * 1_000_000 + changed_at.microsecond


class PasswordChangeAwareJWTAuthentication(JWTAuthentication):
    """Rejects an access token issued before the user's most recent password
    change/reset.

    Without this, changing or resetting a password only stopped a *new*
    refresh from succeeding (via the token blacklist) - any access token
    already issued kept working for the rest of its lifetime regardless of
    the password change, contradicting the "please log in again" messaging
    shown to the user.
    """

    def get_user(self, validated_token):
        user = super().get_user(validated_token)

        password_changed_at = getattr(user, "password_changed_at", None)
        if not password_changed_at:
            return user

        token_pwc = validated_token.get("pwc")
        if token_pwc is not None:
            # Exact: the token is valid only if it was minted after the current
            # password was set. A token from the same wall-clock second as the
            # change is still rejected, while an immediate re-login is accepted.
            stale = int(token_pwc) < password_changed_claim(user)
        else:
            # Tokens minted before the "pwc" claim existed: fall back to "iat",
            # which has whole-second precision only. These expire within a day.
            issued_at = validated_token.get("iat")
            stale = issued_at is not None and issued_at < int(password_changed_at.timestamp())

        if stale:
            raise AuthenticationFailed(
                "This session is no longer valid because the password was changed. Please log in again.",
                code="password_changed",
            )

        return user

    def authenticate(self, request):
        result = super().authenticate(request)
        if result is None:
            return None

        user, token = result
        if user.role not in (Roles.B2B, Roles.B2B_TEAM_MEMBER):
            return result

        if has_approved_company_license(user):
            return result

        route_name = getattr(getattr(request, "resolver_match", None), "url_name", None)
        allowed_routes = {
            "profile-detail",
            "profile-picture",
            "company-profile",
            "profile-document-upload",
            "company-document-requests",
            "company-document-request-upload",
        }
        if route_name in allowed_routes:
            return result

        raise AuthenticationFailed(
            "Your company account is restricted until its trade license is approved. "
            "You may access your profile and document uploads.",
            code="company_verification_required",
        )
