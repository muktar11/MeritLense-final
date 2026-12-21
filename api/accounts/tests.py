import shutil
import tempfile
from unittest.mock import patch

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from api.accounts.models import Company, CompanyEmployerProfile, IndividualEmployerProfile, User
from api.core.constants import AdminPermissions, CompanySize, JobRoles, Languages, Nationalities, Roles, SubscriptionStatus
from api.payments.models import Customer, Subscription


def make_file(name="document.pdf", content=b"test-file", content_type="application/pdf"):
    return SimpleUploadedFile(name, content, content_type=content_type)


class AccountsWeek2Tests(APITestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_dir = tempfile.mkdtemp(prefix="accounts-tests-")
        cls._override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        super().tearDownClass()

    def create_verified_b2c_user(self, email="verified@example.com", password="Password123!"):
        user = User.objects.create_user(
            email=email,
            password=password,
            first_name="Verified",
            last_name="User",
            role=Roles.B2C,
            is_verified=True,
        )
        IndividualEmployerProfile.objects.create(
            user=user,
            passport_id=f"PASS-{user.id}",
            phone_number="+15550000001",
            job_role=JobRoles.SOFTWARE_ENGINEER,
            nationality=Nationalities.US,
            preferred_language=Languages.ENGLISH,
            id_document=make_file(f"id-{user.id}.pdf"),
            resume_document=make_file(f"resume-{user.id}.pdf"),
        )
        return user

    def create_verified_b2b_owner(self, email="owner@example.com", password="Password123!"):
        user = User.objects.create_user(
            email=email,
            password=password,
            first_name="Company",
            last_name="Owner",
            role=Roles.B2B,
            is_verified=True,
        )
        profile = CompanyEmployerProfile.objects.create(
            user=user,
            company_name="Test Company",
            company_registration_number=f"REG-{user.id}",
            company_size=CompanySize.SMALL,
            country="United States",
            city="San Francisco",
            preferred_language=Languages.ENGLISH,
            phone_number="+15550000002",
            registration_certificate=make_file(f"cert-{user.id}.pdf"),
            resachetified_license=make_file(f"license-{user.id}.pdf"),
        )
        company = Company.objects.create(
            name=profile.company_name,
            registration_number=profile.company_registration_number,
            company_size=profile.company_size,
            phone_number=profile.phone_number,
            country=profile.country,
            city=profile.city,
            admin_user=user,
            registration_certificate=make_file(f"company-cert-{user.id}.pdf"),
            business_license_verified=True,
        )
        profile.company = company
        profile.save(update_fields=["company"])
        return user, company

    def authenticate(self, email, password):
        login_response = self.client.post(
            "/api/v1/auth/login",
            {"email": email, "password": password},
            format="json",
        )
        self.assertEqual(login_response.status_code, status.HTTP_200_OK, login_response.data)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {login_response.data['access']}"
        )
        return login_response

    @patch("api.accounts.views.send_welcome_email")
    def test_b2c_registration_requires_verification_before_login_and_supports_refresh(self, send_welcome_email):
        registration_payload = {
            "email": "new-b2c@example.com",
            "first_name": "New",
            "last_name": "Candidate",
            "password": "Password123!",
            "confirm_password": "Password123!",
            "terms_accepted": True,
            "passport_id": "REG-1001",
            "job_role": JobRoles.SOFTWARE_ENGINEER,
            "nationality": Nationalities.US,
            "preferred_language": Languages.ENGLISH,
            "phone_number": "+15551112222",
            "date_of_birth": "1993-04-05",
            "address": "123 Main Street",
            "id_document": make_file("registration-id.pdf"),
            "resume_document": make_file("registration-resume.pdf"),
        }

        response = self.client.post(
            "/api/v1/auth/register/b2c",
            registration_payload,
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        user = User.objects.get(email=registration_payload["email"])
        self.assertEqual(user.role, Roles.B2C)
        self.assertFalse(user.is_verified)
        self.assertTrue(user.email_verification_code)
        self.assertTrue(
            IndividualEmployerProfile.objects.filter(user=user, passport_id="REG-1001").exists()
        )

        login_before_verification = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": registration_payload["password"]},
            format="json",
        )
        self.assertEqual(login_before_verification.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertIn("verification", str(login_before_verification.data).lower())

        verify_response = self.client.post(
            "/api/v1/auth/verify-email",
            {"email": user.email, "code": user.email_verification_code},
            format="json",
        )
        self.assertEqual(verify_response.status_code, status.HTTP_200_OK, verify_response.data)
        self.assertEqual(verify_response.data["role"], Roles.B2C)
        self.assertIn("access", verify_response.data)
        self.assertIn("refresh", verify_response.data)
        send_welcome_email.assert_called_once()

        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertTrue(user.is_verified)
        self.assertIsNotNone(user.email_verified_at)

        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {verify_response.data['access']}"
        )
        profile_response = self.client.get("/api/v1/auth/me")
        self.assertEqual(profile_response.status_code, status.HTTP_200_OK, profile_response.data)
        self.client.credentials()

        login_response = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": registration_payload["password"]},
            format="json",
        )
        self.assertEqual(login_response.status_code, status.HTTP_200_OK, login_response.data)
        self.assertEqual(login_response.data["role"], Roles.B2C)
        self.assertTrue(login_response.data["is_verified"])
        self.assertIn("access", login_response.data)
        self.assertIn("refresh", login_response.data)

        refresh_response = self.client.post(
            "/api/v1/auth/refresh",
            {"refresh": login_response.data["refresh"]},
            format="json",
        )
        self.assertEqual(refresh_response.status_code, status.HTTP_200_OK, refresh_response.data)
        self.assertIn("access", refresh_response.data)

    def test_b2c_registration_succeeds_without_id_document_or_resume(self):
        # The upload UI for these is hidden on the registration form (see
        # auth/register/candidate/page.tsx) - registration must succeed
        # without them, and the profile is created with both left blank.
        registration_payload = {
            "email": "new-b2c-no-docs@example.com",
            "first_name": "New",
            "last_name": "Candidate",
            "password": "Password123!",
            "confirm_password": "Password123!",
            "terms_accepted": True,
            "passport_id": "REG-NO-DOCS-1001",
            "job_role": JobRoles.SOFTWARE_ENGINEER,
            "nationality": Nationalities.US,
            "preferred_language": Languages.ENGLISH,
            "phone_number": "+15551112222",
        }

        response = self.client.post(
            "/api/v1/auth/register/b2c",
            registration_payload,
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        profile = IndividualEmployerProfile.objects.get(passport_id="REG-NO-DOCS-1001")
        self.assertFalse(bool(profile.id_document))
        self.assertFalse(bool(profile.resume_document))

    def test_b2c_registration_persists_location_localization_fields_when_supplied(self):
        # Country of residence, target market, and timezone are all optional
        # (client-side detected/suggested, never forced) - this confirms
        # they're not just accepted but actually persisted when a caller
        # does supply them, since the registration view picks fields
        # explicitly off profile_data rather than splatting it wholesale.
        registration_payload = {
            "email": "new-b2c-location@example.com",
            "first_name": "New",
            "last_name": "Candidate",
            "password": "Password123!",
            "confirm_password": "Password123!",
            "terms_accepted": True,
            "passport_id": "REG-LOC-1001",
            "job_role": JobRoles.SOFTWARE_ENGINEER,
            "nationality": Nationalities.US,
            "preferred_language": Languages.ENGLISH,
            "phone_number": "+15551112222",
            "date_of_birth": "1993-04-05",
            "address": "123 Main Street",
            "country_of_residence": "AE",
            "target_market": "SA",
            "timezone": "Asia/Dubai",
            "id_document": make_file("registration-id.pdf"),
            "resume_document": make_file("registration-resume.pdf"),
        }

        response = self.client.post(
            "/api/v1/auth/register/b2c",
            registration_payload,
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        profile = IndividualEmployerProfile.objects.get(passport_id="REG-LOC-1001")
        self.assertEqual(profile.country_of_residence, "AE")
        self.assertEqual(profile.target_market, "SA")
        self.assertEqual(profile.timezone, "Asia/Dubai")

    def test_b2c_registration_rejects_duplicate_passport_id_without_creating_user(self):
        existing_user = User.objects.create_user(
            email="existing-b2c@example.com",
            password="Password123!",
            first_name="Existing",
            last_name="User",
            role=Roles.B2C,
            is_verified=False,
        )
        IndividualEmployerProfile.objects.create(
            user=existing_user,
            passport_id="DUPLICATE-PASS-ID",
            phone_number="+15550000001",
            job_role=JobRoles.SOFTWARE_ENGINEER,
            nationality=Nationalities.US,
            preferred_language=Languages.ENGLISH,
            id_document=make_file("existing-id.pdf"),
            resume_document=make_file("existing-resume.pdf"),
        )

        response = self.client.post(
            "/api/v1/auth/register/b2c",
            {
                "email": "new-b2c-duplicate@example.com",
                "first_name": "New",
                "last_name": "Candidate",
                "password": "Password123!",
                "confirm_password": "Password123!",
                "terms_accepted": True,
                "passport_id": "DUPLICATE-PASS-ID",
                "job_role": JobRoles.SOFTWARE_ENGINEER,
                "nationality": Nationalities.US,
                "preferred_language": Languages.ENGLISH,
                "phone_number": "+15551112222",
                "id_document": make_file("duplicate-id.pdf"),
                "resume_document": make_file("duplicate-resume.pdf"),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("passport_id", response.data)
        self.assertFalse(User.objects.filter(email="new-b2c-duplicate@example.com").exists())

    def test_b2b_registration_rejects_duplicate_company_registration_number_without_creating_user(self):
        existing_user = User.objects.create_user(
            email="existing-b2b@example.com",
            password="Password123!",
            first_name="Existing",
            last_name="Admin",
            role=Roles.B2B,
            is_verified=False,
        )
        existing_profile = CompanyEmployerProfile.objects.create(
            user=existing_user,
            company_name="Existing Company",
            company_registration_number="COMP-REG-001",
            company_size="1-10",
            industry="Tech",
            phone_number="+15550000002",
            country="Ethiopia",
            city="Addis Ababa",
            address="Bole",
            website="https://existing.example.com",
            preferred_language=Languages.ENGLISH,
            registration_certificate=make_file("existing-company-cert.pdf"),
            resachetified_license=make_file("existing-company-license.pdf"),
        )
        company = Company.objects.create(
            name=existing_profile.company_name,
            registration_number=existing_profile.company_registration_number,
            company_size=existing_profile.company_size,
            industry=existing_profile.industry,
            phone_number=existing_profile.phone_number,
            country=existing_profile.country,
            city=existing_profile.city,
            address=existing_profile.address,
            website=existing_profile.website,
            admin_user=existing_user,
            registration_certificate=existing_profile.registration_certificate,
            is_verified=False,
        )
        existing_profile.company = company
        existing_profile.save()

        response = self.client.post(
            "/api/v1/auth/register/b2b",
            {
                "email": "new-b2b-duplicate@example.com",
                "first_name": "New",
                "last_name": "Company",
                "password": "Password123!",
                "confirm_password": "Password123!",
                "terms_accepted": True,
                "company_name": "New Company",
                "company_registration_number": "COMP-REG-001",
                "company_size": "1-10",
                "country": "Ethiopia",
                "city": "Addis Ababa",
                "preferred_language": Languages.ENGLISH,
                "phone_number": "+15553334444",
                "website": "https://new.example.com",
                "industry": "Services",
                "address": "Kazanchis",
                "registration_certificate": make_file("new-company-cert.pdf"),
                "resachetified_license": make_file("new-company-license.pdf"),
            },
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("company_registration_number", response.data)
        self.assertFalse(User.objects.filter(email="new-b2b-duplicate@example.com").exists())

    def test_b2b_registration_persists_target_market_and_timezone_when_supplied(self):
        # `country` itself already doubles as country-of-residence for B2B
        # accounts and stays a plain free-text field for backward
        # compatibility (see CompanyEmployerProfile.country's choices=-only
        # migration) - this test covers the two genuinely new fields.
        response = self.client.post(
            "/api/v1/auth/register/b2b",
            {
                "email": "new-b2b-location@example.com",
                "first_name": "New",
                "last_name": "Company",
                "password": "Password123!",
                "confirm_password": "Password123!",
                "terms_accepted": True,
                "company_name": "Location Test Co",
                "company_registration_number": "COMP-REG-LOC-001",
                "company_size": "1-10",
                "country": "United Arab Emirates",
                "city": "Dubai",
                "preferred_language": Languages.ENGLISH,
                "phone_number": "+15553334444",
                "target_market": "SA",
                "timezone": "Asia/Dubai",
                "registration_certificate": make_file("new-company-cert.pdf"),
                "resachetified_license": make_file("new-company-license.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        profile = CompanyEmployerProfile.objects.get(company_registration_number="COMP-REG-LOC-001")
        self.assertEqual(profile.target_market, "SA")
        self.assertEqual(profile.timezone, "Asia/Dubai")

    def test_b2b_registration_succeeds_with_no_documents_uploaded(self):
        # Document Uploads was removed from the registration form entirely -
        # registration_certificate, resachetified_license and
        # tax_id_document are now all collected later from Company Profile,
        # not at signup. Registration must succeed with none of the three.
        response = self.client.post(
            "/api/v1/auth/register/b2b",
            {
                "email": "no-documents-b2b@example.com",
                "first_name": "No",
                "last_name": "Documents",
                "password": "Password123!",
                "confirm_password": "Password123!",
                "terms_accepted": True,
                "company_name": "No Documents Co",
                "company_registration_number": "COMP-REG-NODOC-001",
                "company_size": "1-10",
                "country": "United States",
                "city": "Austin",
                "preferred_language": Languages.ENGLISH,
                "phone_number": "+15557778888",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        profile = CompanyEmployerProfile.objects.get(company_registration_number="COMP-REG-NODOC-001")
        self.assertFalse(profile.registration_certificate)
        self.assertFalse(profile.resachetified_license)
        self.assertFalse(profile.tax_id_document)
        company = Company.objects.get(registration_number="COMP-REG-NODOC-001")
        self.assertFalse(company.registration_certificate)

    def test_b2b_registration_resend_verification_and_login_flow(self):
        registration_payload = {
            "email": "company-admin@example.com",
            "first_name": "Company",
            "last_name": "Admin",
            "password": "Password123!",
            "confirm_password": "Password123!",
            "terms_accepted": True,
            "company_name": "Acme Staffing",
            "company_registration_number": "ACME-REG-100",
            "company_size": "1-10",
            "country": "Ethiopia",
            "city": "Addis Ababa",
            "preferred_language": Languages.ENGLISH,
            "phone_number": "+251911223344",
            "website": "https://acme.example.com",
            "industry": "Recruitment",
            "address": "Bole",
            "registration_certificate": make_file("acme-cert.pdf"),
            "resachetified_license": make_file("acme-license.pdf"),
            "tax_id_document": make_file("acme-tax.pdf"),
        }

        response = self.client.post(
            "/api/v1/auth/register/b2b",
            registration_payload,
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        user = User.objects.get(email=registration_payload["email"])
        profile = CompanyEmployerProfile.objects.get(user=user)
        company = Company.objects.get(admin_user=user)
        self.assertEqual(user.role, Roles.B2B)
        self.assertFalse(user.is_verified)
        self.assertEqual(profile.company, company)
        self.assertEqual(company.registration_number, registration_payload["company_registration_number"])

        original_code = user.email_verification_code
        resend_response = self.client.post(
            "/api/v1/auth/resend-verification",
            {"email": user.email},
            format="json",
        )
        self.assertEqual(resend_response.status_code, status.HTTP_200_OK, resend_response.data)

        user.refresh_from_db()
        self.assertTrue(user.email_verification_code)
        self.assertNotEqual(user.email_verification_code, original_code)

        verify_response = self.client.post(
            "/api/v1/auth/verify-email",
            {"email": user.email, "code": user.email_verification_code},
            format="json",
        )
        self.assertEqual(verify_response.status_code, status.HTTP_200_OK, verify_response.data)

        login_response = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": registration_payload["password"]},
            format="json",
        )
        self.assertEqual(login_response.status_code, status.HTTP_200_OK, login_response.data)
        self.assertEqual(login_response.data["role"], Roles.B2B)
        self.assertTrue(login_response.data["is_verified"])
        self.assertIn("access", login_response.data)
        self.assertIn("refresh", login_response.data)

    def test_resend_verification_unknown_email_returns_generic_success_message(self):
        response = self.client.post(
            "/api/v1/auth/resend-verification",
            {"email": "missing@example.com"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn("message", response.data)

    def test_b2b_profile_me_patch_and_document_upload_work_after_login(self):
        user = User.objects.create_user(
            email="b2b-profile@example.com",
            password="Password123!",
            first_name="B2B",
            last_name="Owner",
            role=Roles.B2B,
            is_verified=True,
        )
        company = Company.objects.create(
            name="Profile Co",
            registration_number="PROFILE-CO-1",
            company_size="1-10",
            industry="Technology",
            phone_number="+15550001111",
            country="Ethiopia",
            city="Addis Ababa",
            address="Kazanchis",
            website="https://profile.example.com",
            admin_user=user,
            registration_certificate=make_file("profile-company-cert.pdf"),
            is_verified=False,
        )
        CompanyEmployerProfile.objects.create(
            user=user,
            company_name=company.name,
            company_registration_number=company.registration_number,
            company_size=company.company_size,
            industry=company.industry,
            phone_number=company.phone_number,
            country=company.country,
            city=company.city,
            address=company.address,
            website=company.website,
            preferred_language=Languages.ENGLISH,
            registration_certificate=make_file("profile-employer-cert.pdf"),
            resachetified_license=make_file("profile-license.pdf"),
            company=company,
        )

        self.authenticate(user.email, "Password123!")

        get_response = self.client.get("/api/v1/auth/me")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK, get_response.data)
        self.assertEqual(get_response.data["email"], user.email)

        patch_response = self.client.patch(
            "/api/v1/auth/me",
            {
                "company_name": "Profile Co Updated",
                "phone_number": "+15550002222",
                "city": "Hawassa",
                "website": "https://updated.example.com",
            },
            format="json",
        )
        self.assertEqual(patch_response.status_code, status.HTTP_200_OK, patch_response.data)
        self.assertEqual(patch_response.data["company_name"], "Profile Co Updated")
        self.assertEqual(patch_response.data["city"], "Hawassa")

        user.refresh_from_db()
        user.company_profile.refresh_from_db()
        self.assertEqual(user.company_profile.company_name, "Profile Co Updated")
        self.assertEqual(user.company_profile.phone_number, "+15550002222")
        self.assertEqual(user.company_profile.city, "Hawassa")

        upload_response = self.client.post(
            "/api/v1/auth/documents/upload",
            {
                "document_type": "tax",
                "document": make_file("updated-tax.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(upload_response.status_code, status.HTTP_403_FORBIDDEN, upload_response.data)

        user.company_profile.refresh_from_db()
        self.assertFalse(bool(user.company_profile.tax_id_document))
        license_response = self.client.post(
            "/api/v1/auth/documents/upload",
            {
                "document_type": "license",
                "document": make_file("updated-license.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(license_response.status_code, status.HTTP_200_OK, license_response.data)
        user.refresh_from_db()
        self.assertEqual(user.documents_verification_status, "PENDING")

    def test_password_reset_validate_reset_and_change_password_flow(self):
        user = self.create_verified_b2c_user()

        forgot_response = self.client.post(
            "/api/v1/auth/forgot-password",
            {"email": user.email},
            format="json",
        )
        self.assertEqual(forgot_response.status_code, status.HTTP_200_OK, forgot_response.data)

        user.refresh_from_db()
        self.assertTrue(user.password_reset_token)

        validate_response = self.client.post(
            "/api/v1/auth/validate-reset-token",
            {"token": user.password_reset_token},
            format="json",
        )
        self.assertEqual(validate_response.status_code, status.HTTP_200_OK, validate_response.data)
        self.assertTrue(validate_response.data["valid"])

        mail.outbox.clear()
        reset_response = self.client.post(
            "/api/v1/auth/reset-password",
            {
                "token": user.password_reset_token,
                "password": "NewPassword123!",
                "confirm_password": "NewPassword123!",
            },
            format="json",
        )
        self.assertEqual(reset_response.status_code, status.HTTP_200_OK, reset_response.data)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [user.email])
        self.assertIn("Password Has Been Changed", mail.outbox[0].subject)

        invalidated_response = self.client.post(
            "/api/v1/auth/validate-reset-token",
            {"token": user.password_reset_token},
            format="json",
        )
        self.assertEqual(invalidated_response.status_code, status.HTTP_400_BAD_REQUEST)

        login_after_reset = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": "NewPassword123!"},
            format="json",
        )
        self.assertEqual(login_after_reset.status_code, status.HTTP_200_OK, login_after_reset.data)

        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {login_after_reset.data['access']}"
        )
        change_response = self.client.post(
            "/api/v1/auth/change-password",
            {
                "current_password": "NewPassword123!",
                "new_password": "NewestPassword123!",
                "confirm_new_password": "NewestPassword123!",
            },
            format="json",
        )
        self.assertEqual(change_response.status_code, status.HTTP_200_OK, change_response.data)

        relogin_response = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": "NewestPassword123!"},
            format="json",
        )
        self.assertEqual(relogin_response.status_code, status.HTTP_200_OK, relogin_response.data)

    @patch("api.accounts.views.send_password_reset_email")
    def test_forgot_password_returns_generic_success_even_when_email_sending_fails(self, mock_send):
        """An SMTP/infra failure (e.g. the mail server rejecting the
        connection) must never surface as a raw 500 - that would also leak
        that this address belongs to a real account, defeating the whole
        point of the generic response. Regression guard for a real bug:
        send_password_reset_email used to be called with no try/except at
        all."""
        mock_send.side_effect = Exception("SMTP connection refused")
        user = self.create_verified_b2c_user()

        response = self.client.post(
            "/api/v1/auth/forgot-password",
            {"email": user.email},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            response.data["message"],
            "If an account exists with this email, you will receive a password reset link.",
        )
        mock_send.assert_called_once()

    @patch("api.accounts.views.send_password_reset_confirmation_email")
    def test_reset_password_succeeds_even_when_confirmation_email_fails(self, mock_send):
        """The password reset itself has already succeeded by the time the
        confirmation email is sent - an SMTP/infra failure there must not be
        reported back as a failed reset (same reasoning as the forgot-
        password request step above)."""
        from api.accounts.utils import generate_password_reset_token

        mock_send.side_effect = Exception("SMTP connection refused")
        user = self.create_verified_b2c_user()
        generate_password_reset_token(user)

        response = self.client.post(
            "/api/v1/auth/reset-password",
            {
                "token": user.password_reset_token,
                "password": "NewPassword123!",
                "confirm_password": "NewPassword123!",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        mock_send.assert_called_once()

        user.refresh_from_db()
        self.assertTrue(user.check_password("NewPassword123!"))

    def test_change_password_enforces_number_and_symbol_requirement(self):
        """Regression test: ChangePasswordSerializer only enforced min_length=8
        server-side while the frontend displayed (and gated submission on) a
        stricter policy requiring a digit and a symbol - a direct API call
        could set a password satisfying neither."""
        user = self.create_verified_b2c_user()
        self.authenticate(user.email, "Password123!")

        no_digit_or_symbol = self.client.post(
            "/api/v1/auth/change-password",
            {
                "current_password": "Password123!",
                "new_password": "aaaaaaaa",
                "confirm_new_password": "aaaaaaaa",
            },
            format="json",
        )
        self.assertEqual(no_digit_or_symbol.status_code, status.HTTP_400_BAD_REQUEST)

        no_symbol = self.client.post(
            "/api/v1/auth/change-password",
            {
                "current_password": "Password123!",
                "new_password": "aaaaaaaa1",
                "confirm_new_password": "aaaaaaaa1",
            },
            format="json",
        )
        self.assertEqual(no_symbol.status_code, status.HTTP_400_BAD_REQUEST)

        valid_change = self.client.post(
            "/api/v1/auth/change-password",
            {
                "current_password": "Password123!",
                "new_password": "aaaaaaaa1!",
                "confirm_new_password": "aaaaaaaa1!",
            },
            format="json",
        )
        self.assertEqual(valid_change.status_code, status.HTTP_200_OK, valid_change.data)

    def test_change_password_invalidates_every_prior_session(self):
        """Regression test: previously, changing a password only stopped
        future logins - any access/refresh token already issued (from this
        session or any other device) kept working for its full remaining
        lifetime, contradicting the "please log in again" message."""
        user = self.create_verified_b2c_user()

        session_a = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": "Password123!"},
            format="json",
        )
        self.assertEqual(session_a.status_code, status.HTTP_200_OK)

        other_client = APIClient()
        session_b = other_client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": "Password123!"},
            format="json",
        )
        self.assertEqual(session_b.status_code, status.HTTP_200_OK)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {session_a.data['access']}")
        change_response = self.client.post(
            "/api/v1/auth/change-password",
            {
                "current_password": "Password123!",
                "new_password": "BrandNewPassword1!",
                "confirm_new_password": "BrandNewPassword1!",
            },
            format="json",
        )
        self.assertEqual(change_response.status_code, status.HTTP_200_OK, change_response.data)

        # The very token used to make the change is itself invalidated for
        # any subsequent request...
        stale_a_response = self.client.get("/api/v1/auth/me")
        self.assertEqual(stale_a_response.status_code, status.HTTP_401_UNAUTHORIZED)

        # ...and so is a completely separate session's access token...
        other_client.credentials(HTTP_AUTHORIZATION=f"Bearer {session_b.data['access']}")
        stale_b_response = other_client.get("/api/v1/auth/me")
        self.assertEqual(stale_b_response.status_code, status.HTTP_401_UNAUTHORIZED)

        # ...and its refresh token can no longer mint a fresh access token.
        stale_refresh_response = other_client.post(
            "/api/v1/auth/refresh",
            {"refresh": session_b.data["refresh"]},
            format="json",
        )
        self.assertEqual(stale_refresh_response.status_code, status.HTTP_401_UNAUTHORIZED)

        # A fresh login with the new password works normally.
        relogin = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": "BrandNewPassword1!"},
            format="json",
        )
        self.assertEqual(relogin.status_code, status.HTTP_200_OK)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {relogin.data['access']}")
        fresh_me_response = self.client.get("/api/v1/auth/me")
        self.assertEqual(fresh_me_response.status_code, status.HTTP_200_OK)

    def test_token_without_password_claim_is_still_rejected_after_a_password_change(self):
        """Tokens minted before the "pwc" claim existed fall back to the "iat" check."""
        from datetime import timedelta

        from rest_framework_simplejwt.tokens import AccessToken

        from api.accounts.utils import invalidate_user_sessions

        user = self.create_verified_b2c_user(email="legacy-token@example.com")
        legacy = AccessToken.for_user(user)  # no "pwc" claim, like a pre-deploy token
        legacy["iat"] = int((timezone.now() - timedelta(minutes=5)).timestamp())
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {legacy}")
        self.assertEqual(self.client.get("/api/v1/auth/me").status_code, status.HTTP_200_OK)

        invalidate_user_sessions(user)
        self.assertEqual(self.client.get("/api/v1/auth/me").status_code, status.HTTP_401_UNAUTHORIZED)

    def test_profile_me_get_and_patch_updates_user_and_profile_fields(self):
        user = self.create_verified_b2c_user(email="profile@example.com")
        self.authenticate(user.email, "Password123!")

        get_response = self.client.get("/api/v1/auth/me")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK, get_response.data)
        self.assertEqual(get_response.data["email"], user.email)

        patch_response = self.client.patch(
            "/api/v1/auth/me",
            {
                "first_name": "Updated",
                "last_name": "Name",
                "phone_number": "+15559990000",
                "address": "Updated Address",
            },
            format="json",
        )
        self.assertEqual(patch_response.status_code, status.HTTP_200_OK, patch_response.data)

        user.refresh_from_db()
        user.individual_profile.refresh_from_db()
        self.assertEqual(user.first_name, "Updated")
        self.assertEqual(user.last_name, "Name")
        self.assertEqual(user.individual_profile.phone_number, "+15559990000")
        self.assertEqual(user.individual_profile.address, "Updated Address")

    def test_b2b_profile_patch_accepts_full_country_name_not_just_an_iso_code(self):
        # Regression test: CompanyEmployerProfile.country stores full names
        # like "United States" (see create_verified_b2b_owner), not ISO
        # codes - it must never gain a `choices=Countries.CHOICES`
        # constraint again, since DRF's ModelSerializer auto-derives a
        # ChoiceField from model `choices` and would reject every save
        # (including one that just re-submits the existing, unchanged
        # value) with "is not a valid choice".
        user, _company = self.create_verified_b2b_owner(email="b2b-country-patch@example.com")
        self.authenticate(user.email, "Password123!")

        patch_response = self.client.patch(
            "/api/v1/auth/me",
            {"country": "United Arab Emirates", "target_market": "SA", "timezone": "Asia/Dubai"},
            format="json",
        )
        self.assertEqual(patch_response.status_code, status.HTTP_200_OK, patch_response.data)

        user.company_profile.refresh_from_db()
        self.assertEqual(user.company_profile.country, "United Arab Emirates")
        self.assertEqual(user.company_profile.target_market, "SA")
        self.assertEqual(user.company_profile.timezone, "Asia/Dubai")

    def test_document_verification_admin_permission_uses_admin_permissions_json(self):
        target_user = self.create_verified_b2c_user(email="pending-docs@example.com")
        target_user.documents_verification_status = "PENDING"
        target_user.save(update_fields=["documents_verification_status"])

        admin_without_permission = User.objects.create_user(
            email="limited-admin@example.com",
            password="Password123!",
            first_name="Limited",
            last_name="Admin",
            role=Roles.ADMIN,
            is_verified=True,
            is_staff=True,
            admin_permissions=[],
        )
        limited_login = self.authenticate(admin_without_permission.email, "Password123!")
        self.assertEqual(limited_login.data["role"], Roles.ADMIN)

        denied_response = self.client.get("/api/v1/auth/admin/employers/pending-verification")
        self.assertEqual(denied_response.status_code, status.HTTP_403_FORBIDDEN)

        self.client.credentials()

        admin_with_permission = User.objects.create_user(
            email="review-admin@example.com",
            password="Password123!",
            first_name="Review",
            last_name="Admin",
            role=Roles.ADMIN,
            is_verified=True,
            is_staff=True,
            admin_permissions=[AdminPermissions.DOCUMENT_VERIFICATION],
        )
        self.authenticate(admin_with_permission.email, "Password123!")

        allowed_response = self.client.get("/api/v1/auth/admin/employers/pending-verification")
        self.assertEqual(allowed_response.status_code, status.HTTP_200_OK, allowed_response.data)

    def test_verify_documents_approval_sets_company_is_verified(self):
        """Company.is_verified previously had no writer anywhere in the
        codebase - approving a B2B company's documents must now actually
        approve the company itself, since IsCompanyApproved (candidates/
        evaluations/interviews permission gate) reads this exact field."""
        superadmin = self.create_verified_superadmin()
        b2b_user, company = self.create_verified_b2b_owner(email="approve-me@example.com")
        self.assertFalse(company.is_verified)

        self.authenticate(superadmin.email, "Password123!")
        response = self.client.post(
            "/api/v1/auth/admin/employers/verify-documents",
            {"user_id": str(b2b_user.public_id), "status": "APPROVED"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        company.refresh_from_db()
        self.assertTrue(company.is_verified)
        self.assertTrue(company.business_license_verified)
        self.assertIsNotNone(company.verified_at)
        self.assertEqual(company.verified_by_id, superadmin.id)

    def test_verify_documents_rejection_unsets_company_is_verified(self):
        superadmin = self.create_verified_superadmin()
        b2b_user, company = self.create_verified_b2b_owner(email="reject-me@example.com")
        company.is_verified = True
        company.save(update_fields=["is_verified"])

        self.authenticate(superadmin.email, "Password123!")
        response = self.client.post(
            "/api/v1/auth/admin/employers/verify-documents",
            {"user_id": str(b2b_user.public_id), "status": "REJECTED", "rejection_reason": "Bad scan"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        company.refresh_from_db()
        self.assertFalse(company.is_verified)
        self.assertFalse(company.business_license_verified)
        self.assertIsNone(company.verified_at)

    @patch("google.oauth2.id_token.verify_oauth2_token")
    def test_google_login_logs_in_existing_verified_user(self, mock_verify):
        user = self.create_verified_b2c_user(email="googler@example.com")
        mock_verify.return_value = {"email": "googler@example.com", "email_verified": True}

        with self.settings(GOOGLE_OAUTH_CLIENT_ID="test-client-id"):
            response = self.client.post(
                "/api/v1/auth/oauth/google", {"id_token": "fake-token"}, format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["user_id"], str(user.public_id))
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)

    @patch("google.oauth2.id_token.verify_oauth2_token")
    def test_google_login_auto_verifies_a_previously_unverified_account(self, mock_verify):
        user = User.objects.create_user(
            email="unverified-googler@example.com",
            password="Password123!",
            first_name="Not",
            last_name="Verified",
            role=Roles.B2C,
            is_verified=False,
        )
        mock_verify.return_value = {"email": user.email, "email_verified": True}

        with self.settings(GOOGLE_OAUTH_CLIENT_ID="test-client-id"):
            response = self.client.post(
                "/api/v1/auth/oauth/google", {"id_token": "fake-token"}, format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        user.refresh_from_db()
        self.assertTrue(user.is_verified)

    @patch("google.oauth2.id_token.verify_oauth2_token")
    def test_google_login_rejects_unknown_email_without_creating_an_account(self, mock_verify):
        mock_verify.return_value = {"email": "nobody-here@example.com", "email_verified": True}

        with self.settings(GOOGLE_OAUTH_CLIENT_ID="test-client-id"):
            response = self.client.post(
                "/api/v1/auth/oauth/google", {"id_token": "fake-token"}, format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(User.objects.filter(email="nobody-here@example.com").exists())

    @patch("google.oauth2.id_token.verify_oauth2_token")
    def test_google_login_rejects_unverified_google_email(self, mock_verify):
        self.create_verified_b2c_user(email="shaky-email@example.com")
        mock_verify.return_value = {"email": "shaky-email@example.com", "email_verified": False}

        with self.settings(GOOGLE_OAUTH_CLIENT_ID="test-client-id"):
            response = self.client.post(
                "/api/v1/auth/oauth/google", {"id_token": "fake-token"}, format="json",
            )

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_google_login_returns_503_when_not_configured(self):
        with self.settings(GOOGLE_OAUTH_CLIENT_ID=""):
            response = self.client.post(
                "/api/v1/auth/oauth/google", {"id_token": "fake-token"}, format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    def create_verified_superadmin(self, email="superadmin@example.com"):
        return User.objects.create_user(
            email=email,
            password="Password123!",
            first_name="Super",
            last_name="Admin",
            role=Roles.SUPERADMIN,
            is_verified=True,
            is_staff=True,
        )

    def test_create_admin_rejects_email_of_an_existing_user_instead_of_taking_it_over(self):
        """Regression test: CreateAdminSerializer used to silently promote
        ANY existing user (any role) to ADMIN on email match - including
        overwriting their name/permissions. It must now reject instead."""
        superadmin = self.create_verified_superadmin()
        self.authenticate(superadmin.email, "Password123!")

        existing_b2c = self.create_verified_b2c_user(email="targetable@example.com")

        response = self.client.post(
            "/api/v1/auth/admin/users/create",
            {
                "email": existing_b2c.email,
                "first_name": "Hijacked",
                "last_name": "Name",
                "password": "Password123!",
                "confirm_password": "Password123!",
                "permissions": [AdminPermissions.USER_MANAGEMENT],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)

        existing_b2c.refresh_from_db()
        self.assertEqual(existing_b2c.role, Roles.B2C)
        self.assertEqual(existing_b2c.first_name, "Verified")
        self.assertFalse(existing_b2c.is_staff)

    def test_admin_cannot_disable_own_account_via_patch(self):
        superadmin = self.create_verified_superadmin()
        self.authenticate(superadmin.email, "Password123!")

        response = self.client.patch(
            f"/api/v1/auth/admin/users/{superadmin.public_id}",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        superadmin.refresh_from_db()
        self.assertTrue(superadmin.is_active)

    def test_admin_can_disable_a_different_admin(self):
        superadmin = self.create_verified_superadmin()
        self.authenticate(superadmin.email, "Password123!")

        other_admin = User.objects.create_user(
            email="other-admin@example.com",
            password="Password123!",
            first_name="Other",
            last_name="Admin",
            role=Roles.ADMIN,
            is_verified=True,
            is_staff=True,
        )

        response = self.client.patch(
            f"/api/v1/auth/admin/users/{other_admin.public_id}",
            {"is_active": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        other_admin.refresh_from_db()
        self.assertFalse(other_admin.is_active)

    def test_employer_detail_resolves_by_public_id(self):
        """Regression test: EmployerListSerializer returns public_id as `id`,
        but the detail route used to require an integer PK and 404 on any
        UUID - making the detail endpoint unreachable from the frontend."""
        superadmin = self.create_verified_superadmin()
        self.authenticate(superadmin.email, "Password123!")

        employer = self.create_verified_b2c_user(email="employer-detail@example.com")

        response = self.client.get(f"/api/v1/auth/admin/employers/{employer.public_id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["email"], employer.email)

    def test_employer_list_verification_status_filter_matches_lowercase_input(self):
        """Regression test: the frontend sends lowercase values (pending/
        approved/rejected) but the stored status is uppercase - the filter
        used to be an exact case-sensitive match and always returned zero
        results."""
        superadmin = self.create_verified_superadmin()
        self.authenticate(superadmin.email, "Password123!")

        employer = self.create_verified_b2c_user(email="pending-filter@example.com")
        employer.documents_verification_status = "PENDING"
        employer.save(update_fields=["documents_verification_status"])

        response = self.client.get("/api/v1/auth/admin/employers?verification_status=pending")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        returned_emails = [row["email"] for row in response.data["results"]]
        self.assertIn(employer.email, returned_emails)

    def test_profile_picture_upload_replace_and_remove(self):
        user = self.create_verified_b2c_user()
        self.authenticate(user.email, "Password123!")

        # 1x1 transparent PNG - ImageField validates real decodable image
        # bytes via Pillow, not just an extension, so a fake payload would
        # fail even with a ".png" filename.
        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
            b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )

        get_response = self.client.get("/api/v1/auth/me")
        self.assertIsNone(get_response.data["profile_picture"])

        upload_response = self.client.post(
            "/api/v1/auth/me/profile-picture",
            {"profile_picture": make_file("avatar.png", png_bytes, "image/png")},
            format="multipart",
        )
        self.assertEqual(upload_response.status_code, status.HTTP_200_OK, upload_response.data)
        self.assertIn("avatar", upload_response.data["profile_picture"])

        user.refresh_from_db()
        self.assertTrue(bool(user.profile_picture))
        first_name = user.profile_picture.name

        get_after_upload = self.client.get("/api/v1/auth/me")
        self.assertIsNotNone(get_after_upload.data["profile_picture"])

        # Uploading again replaces the old file rather than accumulating one
        # per upload.
        second_upload = self.client.post(
            "/api/v1/auth/me/profile-picture",
            {"profile_picture": make_file("avatar2.png", png_bytes, "image/png")},
            format="multipart",
        )
        self.assertEqual(second_upload.status_code, status.HTTP_200_OK, second_upload.data)
        user.refresh_from_db()
        self.assertNotEqual(user.profile_picture.name, first_name)

        delete_response = self.client.delete("/api/v1/auth/me/profile-picture")
        self.assertEqual(delete_response.status_code, status.HTTP_200_OK, delete_response.data)
        user.refresh_from_db()
        self.assertFalse(bool(user.profile_picture))

    def test_profile_picture_rejects_unsupported_extension(self):
        user = self.create_verified_b2c_user()
        self.authenticate(user.email, "Password123!")

        response = self.client.post(
            "/api/v1/auth/me/profile-picture",
            {"profile_picture": make_file("resume.pdf", b"not-an-image", "application/pdf")},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)

        user.refresh_from_db()
        self.assertFalse(bool(user.profile_picture))

    def test_company_logo_upload_by_owner(self):
        user, company = self.create_verified_b2b_owner()
        self.authenticate(user.email, "Password123!")

        png_bytes = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
            b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )

        get_response = self.client.get("/api/v1/auth/companies/profile")
        self.assertEqual(get_response.status_code, status.HTTP_200_OK, get_response.data)
        self.assertIsNone(get_response.data["logo"])

        upload_response = self.client.patch(
            "/api/v1/auth/companies/profile",
            {"logo": make_file("logo.png", png_bytes, "image/png")},
            format="multipart",
        )
        self.assertEqual(upload_response.status_code, status.HTTP_200_OK, upload_response.data)
        self.assertIn("logo", upload_response.data["logo"])

        company.refresh_from_db()
        self.assertTrue(bool(company.logo))

        get_after_upload = self.client.get("/api/v1/auth/companies/profile")
        self.assertIsNotNone(get_after_upload.data["logo"])

    def test_company_profile_does_not_report_license_approved_without_license(self):
        user, company = self.create_verified_b2b_owner()
        profile = user.company_profile
        profile.resachetified_license = ""
        profile.save(update_fields=["resachetified_license"])
        company.business_license_verified = True
        company.save(update_fields=["business_license_verified"])
        self.authenticate(user.email, "Password123!")

        response = self.client.get("/api/v1/auth/companies/profile")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["trade_license_uploaded"])
        self.assertFalse(response.data["business_license_verified"])

    def test_company_logo_upload_rejected_for_team_member(self):
        _owner, company = self.create_verified_b2b_owner()
        team_member = User.objects.create_user(
            email="teammate@example.com",
            password="Password123!",
            first_name="Team",
            last_name="Member",
            role=Roles.B2B_TEAM_MEMBER,
            is_verified=True,
            company=company,
        )
        self.authenticate(team_member.email, "Password123!")

        response = self.client.patch(
            "/api/v1/auth/companies/profile",
            {"logo": make_file("logo.png", b"fake-bytes", "image/png")},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)

        company.refresh_from_db()
        self.assertFalse(bool(company.logo))

    def test_company_roles_add_and_remove(self):
        user, company = self.create_verified_b2b_owner()
        self.authenticate(user.email, "Password123!")

        self.assertEqual(company.roles, [])

        add_response = self.client.patch(
            "/api/v1/auth/companies/profile",
            {"roles": ["Agency", "Staffing"]},
            format="json",
        )
        self.assertEqual(add_response.status_code, status.HTTP_200_OK, add_response.data)
        self.assertEqual(add_response.data["roles"], ["Agency", "Staffing"])

        company.refresh_from_db()
        self.assertEqual(company.roles, ["Agency", "Staffing"])

        remove_response = self.client.patch(
            "/api/v1/auth/companies/profile",
            {"roles": ["Agency"]},
            format="json",
        )
        self.assertEqual(remove_response.status_code, status.HTTP_200_OK, remove_response.data)
        company.refresh_from_db()
        self.assertEqual(company.roles, ["Agency"])

    def test_company_roles_rejects_more_than_eight(self):
        user, company = self.create_verified_b2b_owner()
        self.authenticate(user.email, "Password123!")

        response = self.client.patch(
            "/api/v1/auth/companies/profile",
            {"roles": [f"Role {i}" for i in range(9)]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)

        company.refresh_from_db()
        self.assertEqual(company.roles, [])

    def test_delete_account_rejects_wrong_password_without_changing_anything(self):
        user = self.create_verified_b2c_user()
        self.authenticate(user.email, "Password123!")

        response = self.client.post(
            "/api/v1/auth/me/delete",
            {"password": "WrongPassword!"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)

        user.refresh_from_db()
        self.assertTrue(user.is_active)

    def test_delete_account_rejects_non_b2c_role(self):
        user = User.objects.create_user(
            email="admin-delete@example.com",
            password="Password123!",
            first_name="Admin",
            last_name="User",
            role=Roles.ADMIN,
            is_verified=True,
            is_staff=True,
        )
        self.authenticate(user.email, "Password123!")

        response = self.client.post(
            "/api/v1/auth/me/delete",
            {"password": "Password123!"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)

        user.refresh_from_db()
        self.assertTrue(user.is_active)

    @patch("stripe.Subscription.modify")
    def test_delete_account_cancels_subscription_deactivates_user_and_blocks_reuse(self, mock_modify):
        user = self.create_verified_b2c_user()

        customer = Customer.objects.create(
            user=user,
            stripe_customer_id=f"cus_{user.id}",
            email=user.email,
        )
        subscription = Subscription.objects.create(
            user=user,
            customer=customer,
            stripe_subscription_id=f"sub_{user.id}",
            status=SubscriptionStatus.ACTIVE,
            current_period_start=timezone.now(),
            current_period_end=timezone.now() + timezone.timedelta(days=30),
        )

        login = self.authenticate(user.email, "Password123!")
        access_token = login.data["access"]

        response = self.client.post(
            "/api/v1/auth/me/delete",
            {"password": "Password123!"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        mock_modify.assert_called_once()

        user.refresh_from_db()
        self.assertFalse(user.is_active)

        user.individual_profile.refresh_from_db()
        self.assertTrue(user.individual_profile.is_deleted)

        subscription.refresh_from_db()
        self.assertEqual(subscription.status, SubscriptionStatus.CANCELED)

        # Login is blocked going forward...
        login_after_delete = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": "Password123!"},
            format="json",
        )
        self.assertEqual(login_after_delete.status_code, status.HTTP_401_UNAUTHORIZED)

        # ...and the access token issued before deletion stops working too,
        # since SimpleJWT re-checks is_active from the DB on every request.
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
        stale_token_response = self.client.get("/api/v1/auth/me")
        self.assertEqual(stale_token_response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_b2b_registration_notifies_superadmins(self):
        """Business requirement: admins get an automatic alert on new
        registrations, so they know to expect a pending review."""
        self.create_verified_superadmin(email="notify-superadmin@example.com")
        mail.outbox = []

        response = self.client.post(
            "/api/v1/auth/register/b2b",
            {
                "email": "notify-b2b@example.com",
                "first_name": "New",
                "last_name": "Company",
                "password": "Password123!",
                "confirm_password": "Password123!",
                "terms_accepted": True,
                "company_name": "Notify Co",
                "company_registration_number": "REG-NOTIFY-1",
                "company_size": "1-10",
                "country": "Ethiopia",
                "city": "Addis Ababa",
                "preferred_language": Languages.ENGLISH,
                "phone_number": "+15559990000",
                "website": "https://notify.example.com",
                "industry": "Services",
                "address": "Kazanchis",
                "registration_certificate": make_file("notify-cert.pdf"),
                "resachetified_license": make_file("notify-license.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        admin_alert = [m for m in mail.outbox if "notify-superadmin@example.com" in m.to]
        self.assertEqual(len(admin_alert), 1)
        self.assertIn("Notify Co", admin_alert[0].subject + admin_alert[0].body)

    def test_verifying_email_sends_welcome_email(self):
        user = User.objects.create_user(
            email="welcome-me@example.com", password="Password123!",
            first_name="Welcome", last_name="Me", role=Roles.B2C, is_verified=False,
            email_verification_code="12345", email_verification_code_sent_at=timezone.now(),
        )
        mail.outbox = []

        response = self.client.post(
            "/api/v1/auth/verify-email",
            {"email": user.email, "code": "12345"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        welcome_emails = [m for m in mail.outbox if user.email in m.to]
        self.assertEqual(len(welcome_emails), 1)
        self.assertIn("Welcome", welcome_emails[0].subject)

    def test_verification_code_expires_after_24_hours_and_a_resent_code_works(self):
        user = User.objects.create_user(
            email="late@example.com", password="Password123!", first_name="Late", last_name="Me",
            role=Roles.B2C, is_verified=False, email_verification_code="12345",
            email_verification_code_sent_at=timezone.now() - timezone.timedelta(hours=24, minutes=1),
        )

        expired = self.client.post("/api/v1/auth/verify-email", {"email": user.email, "code": "12345"},
                                   format="json")
        self.assertEqual(expired.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(expired.data["code_expired"])
        self.assertIn("expired", expired.data["error"])
        user.refresh_from_db()
        self.assertFalse(user.is_verified)

        self.client.post("/api/v1/auth/resend-verification", {"email": user.email}, format="json")
        user.refresh_from_db()
        self.assertNotEqual(user.email_verification_code, None)
        self.assertTrue(user.is_email_verification_code_valid())
        fresh = self.client.post("/api/v1/auth/verify-email",
                                 {"email": user.email, "code": user.email_verification_code}, format="json")
        self.assertEqual(fresh.status_code, status.HTTP_200_OK, fresh.data)

    def test_verification_code_is_accepted_just_inside_24_hours(self):
        user = User.objects.create_user(
            email="ontime@example.com", password="Password123!", first_name="On", last_name="Time",
            role=Roles.B2C, is_verified=False, email_verification_code="54321",
            email_verification_code_sent_at=timezone.now() - timezone.timedelta(hours=23, minutes=59),
        )
        response = self.client.post("/api/v1/auth/verify-email", {"email": user.email, "code": "54321"},
                                    format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        user.refresh_from_db()
        self.assertIsNone(user.email_verification_code_sent_at)

    def test_verify_documents_approval_emails_the_user(self):
        superadmin = self.create_verified_superadmin(email="approve-notify-admin@example.com")
        b2b_user, _company = self.create_verified_b2b_owner(email="approve-notify-me@example.com")

        self.authenticate(superadmin.email, "Password123!")
        mail.outbox = []
        response = self.client.post(
            "/api/v1/auth/admin/employers/verify-documents",
            {"user_id": str(b2b_user.public_id), "status": "APPROVED"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        approved_emails = [m for m in mail.outbox if b2b_user.email in m.to]
        self.assertEqual(len(approved_emails), 1)
        self.assertIn("Approved", approved_emails[0].subject)

    def test_verify_documents_rejection_emails_the_user_with_reason(self):
        superadmin = self.create_verified_superadmin(email="reject-notify-admin@example.com")
        b2b_user, _company = self.create_verified_b2b_owner(email="reject-notify-me@example.com")

        self.authenticate(superadmin.email, "Password123!")
        mail.outbox = []
        response = self.client.post(
            "/api/v1/auth/admin/employers/verify-documents",
            {"user_id": str(b2b_user.public_id), "status": "REJECTED", "rejection_reason": "Blurry scan"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        rejected_emails = [m for m in mail.outbox if b2b_user.email in m.to]
        self.assertEqual(len(rejected_emails), 1)
        self.assertIn("Blurry scan", rejected_emails[0].body)

    def test_contact_applicant_emails_a_custom_message_without_changing_verification_status(self):
        """ContactApplicantView is a lighter alternative to rejecting - it
        must never touch documents_verified / company.is_verified, only
        send the message."""
        superadmin = self.create_verified_superadmin(email="contact-notify-admin@example.com")
        b2b_user, company = self.create_verified_b2b_owner(email="contact-notify-me@example.com")
        documents_verified_before = b2b_user.documents_verified
        company_verified_before = company.is_verified

        self.authenticate(superadmin.email, "Password123!")
        mail.outbox = []
        response = self.client.post(
            "/api/v1/auth/admin/employers/contact-applicant",
            {"user_id": str(b2b_user.public_id), "message": "Could you re-upload a clearer registration certificate?"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        contact_emails = [m for m in mail.outbox if b2b_user.email in m.to]
        self.assertEqual(len(contact_emails), 1)
        self.assertIn("Could you re-upload a clearer registration certificate?", contact_emails[0].body)

        b2b_user.refresh_from_db()
        company.refresh_from_db()
        self.assertEqual(b2b_user.documents_verified, documents_verified_before)
        self.assertEqual(company.is_verified, company_verified_before)

    def test_contact_applicant_requires_a_message(self):
        superadmin = self.create_verified_superadmin(email="contact-empty-admin@example.com")
        b2b_user, _company = self.create_verified_b2b_owner(email="contact-empty-me@example.com")

        self.authenticate(superadmin.email, "Password123!")
        response = self.client.post(
            "/api/v1/auth/admin/employers/contact-applicant",
            {"user_id": str(b2b_user.public_id), "message": ""},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_contact_applicant_denied_for_non_admin(self):
        b2b_user, company = self.create_verified_b2b_owner(email="contact-denied-me@example.com")
        company.is_verified = True
        company.save(update_fields=["is_verified"])

        self.authenticate(b2b_user.email, "Password123!")
        response = self.client.post(
            "/api/v1/auth/admin/employers/contact-applicant",
            {"user_id": str(b2b_user.public_id), "message": "hello"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class TeamMemberAndInvitationLookupTests(APITestCase):
    """Regression guard for a real bug: TeamMemberProfileSerializer and
    TeamInvitationSerializer both extend PublicIdModelSerializer, which
    returns "id" as the public_id UUID, not the raw PK - but
    TeamMemberDetailView/CancelInvitationView looked members/invitations
    up by raw PK (id=member_id against an <int:...> URL converter). Every
    edit, removal, and invitation cancellation initiated from the frontend
    (which only ever has the serialized public_id "id" to send back) 404'd,
    silently, for as long as these two serializers have used public_id -
    there was no test coverage of either endpoint at all before this."""

    def setUp(self):
        self.owner = User.objects.create_user(
            email="lookup-owner@example.com", password="Password123!",
            first_name="Lookup", last_name="Owner", role=Roles.B2B, is_verified=True,
        )
        self.company = Company.objects.create(
            name="Lookup Co", registration_number=f"LOOKUP-{self.owner.id}",
            company_size=CompanySize.SMALL, phone_number="+15550000099",
            country="United States", city="San Francisco", admin_user=self.owner,
            business_license_verified=True,
        )
        CompanyEmployerProfile.objects.create(
            user=self.owner, company_name=self.company.name,
            company_registration_number=self.company.registration_number,
            company_size=self.company.company_size, company=self.company,
            country=self.company.country, city=self.company.city,
            preferred_language=Languages.ENGLISH, phone_number=self.company.phone_number,
            resachetified_license="approved-license.pdf",
        )

        login = self.client.post(
            "/api/v1/auth/login", {"email": self.owner.email, "password": "Password123!"}, format="json",
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {login.data['access']}")

    def _create_team_member(self):
        from api.accounts.models import TeamMemberProfile

        member_user = User.objects.create_user(
            email="lookup-member@example.com", password="Password123!",
            first_name="Team", last_name="Member", role=Roles.B2B_TEAM_MEMBER, is_verified=True,
        )
        return TeamMemberProfile.objects.create(
            user=member_user, company=self.company, job_title="Recruiter",
            phone_number="+15550000098", permissions=[],
        )

    def _create_invitation(self):
        from api.accounts.models import TeamInvitation

        return TeamInvitation.objects.create(
            company=self.company, invited_by=self.owner, email="invitee@example.com",
            first_name="Invitee", last_name="Person", job_title="Recruiter",
            permissions=[], token="test-token-lookup-1",
            expires_at=timezone.now() + timezone.timedelta(days=7),
        )

    def test_update_team_member_by_their_serialized_public_id(self):
        profile = self._create_team_member()

        response = self.client.patch(
            f"/api/v1/auth/companies/team/members/{profile.public_id}",
            {"job_title": "Senior Recruiter"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        profile.refresh_from_db()
        self.assertEqual(profile.job_title, "Senior Recruiter")

    def test_remove_team_member_by_their_serialized_public_id(self):
        profile = self._create_team_member()
        from api.accounts.models import TeamMemberProfile

        response = self.client.delete(f"/api/v1/auth/companies/team/members/{profile.public_id}")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(TeamMemberProfile.objects.filter(pk=profile.pk).exists())

    def test_cancel_invitation_by_its_serialized_public_id(self):
        invitation = self._create_invitation()

        response = self.client.post(
            f"/api/v1/auth/companies/team/invitations/{invitation.public_id}/cancel",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, "CANCELLED")

    def test_update_team_member_from_a_different_company_is_not_found(self):
        other_owner = User.objects.create_user(
            email="lookup-other-owner@example.com", password="Password123!",
            first_name="Other", last_name="Owner", role=Roles.B2B, is_verified=True,
        )
        other_company = Company.objects.create(
            name="Other Co", registration_number=f"LOOKUP-OTHER-{other_owner.id}",
            company_size=CompanySize.SMALL, phone_number="+15550000097",
            country="United States", city="San Francisco", admin_user=other_owner,
        )
        from api.accounts.models import TeamMemberProfile

        other_user = User.objects.create_user(
            email="lookup-other-member@example.com", password="Password123!",
            first_name="Other", last_name="Member", role=Roles.B2B_TEAM_MEMBER, is_verified=True,
        )
        other_profile = TeamMemberProfile.objects.create(
            user=other_user, company=other_company, job_title="Recruiter",
            phone_number="+15550000096", permissions=[],
        )

        response = self.client.patch(
            f"/api/v1/auth/companies/team/members/{other_profile.public_id}",
            {"job_title": "Hijacked"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class InvitationDetailsTests(APITestCase):
    """The invitation link's page shows the inviting company's name and logo,
    looked up with the link's secret token (public GET)."""

    URL = "/api/v1/auth/companies/team/accept-invitation"

    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        self.owner = User.objects.create_user(
            email="logo-owner@example.com", password="Password123!",
            first_name="Logo", last_name="Owner", role=Roles.B2B, is_verified=True,
        )
        self.company = Company.objects.create(
            name="Logo Institute", registration_number=f"LOGO-{self.owner.id}",
            company_size=CompanySize.SMALL, phone_number="+15550000077",
            country="United States", city="Austin", admin_user=self.owner,
            business_license_verified=True,
        )

    def _invitation(self, token="tok-logo-1", **extra):
        from api.accounts.models import TeamInvitation

        fields = dict(
            company=self.company, invited_by=self.owner, email="joiner@example.com",
            first_name="Jo", last_name="Iner", job_title="Evaluator", permissions=[],
            token=token, expires_at=timezone.now() + timezone.timedelta(days=7),
        )
        fields.update(extra)
        return TeamInvitation.objects.create(**fields)

    def test_returns_company_name_and_logo_url(self):
        with override_settings(MEDIA_ROOT=self.media):
            self.company.logo.save("logo.png", SimpleUploadedFile("logo.png", b"png", content_type="image/png"))
            self._invitation()
            response = self.client.get(self.URL, {"token": "tok-logo-1"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["valid"])
        self.assertEqual(response.data["status"], "PENDING")
        self.assertEqual(response.data["company_name"], "Logo Institute")
        self.assertEqual(response.data["email"], "joiner@example.com")
        self.assertTrue(response.data["company_logo"].startswith("http"))
        self.assertIn("companies/logos/", response.data["company_logo"])

    def test_company_without_logo_returns_null(self):
        self._invitation()
        response = self.client.get(self.URL, {"token": "tok-logo-1"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["company_logo"])

    def test_expired_and_accepted_invitations_are_not_valid(self):
        self._invitation(token="tok-old", expires_at=timezone.now() - timezone.timedelta(days=1))
        self._invitation(token="tok-used", email="used@example.com", status="ACCEPTED")

        old = self.client.get(self.URL, {"token": "tok-old"})
        used = self.client.get(self.URL, {"token": "tok-used"})

        self.assertEqual((old.data["valid"], old.data["status"]), (False, "EXPIRED"))
        self.assertEqual((used.data["valid"], used.data["status"]), (False, "ACCEPTED"))

    def test_unknown_or_missing_token_is_404(self):
        self._invitation()
        self.assertEqual(self.client.get(self.URL, {"token": "nope"}).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.client.get(self.URL).status_code, status.HTTP_404_NOT_FOUND)
