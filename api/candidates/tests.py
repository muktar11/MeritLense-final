import json
import shutil
import tempfile
from unittest.mock import patch

import requests
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from rest_framework import status
from rest_framework.test import APITestCase

from api.accounts.models import Company, CompanyEmployerProfile, TeamMemberProfile, User
from api.candidates.models import Candidate
from api.core.constants import (
    CertificateStatus,
    CompanySize,
    CompanyTeamPermissions,
    EvaluationStatus,
    EvaluationType,
    Languages,
    Roles,
    SubscriptionStatus,
    candidateJobRoles,
)
from api.evaluations.models import Certificate, CertificateAccessGrant, Evaluation
from api.payments.models import BalanceTransaction, Customer, PackageBalance, Price, Subscription


def make_file(name="document.pdf", content=b"candidate-file", content_type="application/pdf"):
    return SimpleUploadedFile(name, content, content_type=content_type)


def make_image(name="photo.jpg"):
    from io import BytesIO
    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", (10, 10), color="red").save(buffer, format="JPEG")
    buffer.seek(0)
    return SimpleUploadedFile(name, buffer.read(), content_type="image/jpeg")


class CandidatesWeek2Tests(APITestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_dir = tempfile.mkdtemp(prefix="candidate-tests-")
        cls._override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        super().tearDownClass()

    def create_active_subscription(self, user, company=None, candidate_limit=50):
        suffix = f"{user.id}-{Subscription.objects.count()}"
        price = Price.objects.create(
            name=f"Candidate Test Plan {suffix}",
            stripe_price_id=f"price_candidate_test_{suffix}",
            stripe_product_id=f"prod_candidate_test_{suffix}",
            target_user_type="B2B" if company else "B2C",
            unit_amount=0,
            feature_limits={"candidate_limit": candidate_limit},
        )
        customer = Customer.objects.create(
            user=user,
            stripe_customer_id=f"cus_candidate_test_{suffix}",
            email=user.email,
            name=user.get_full_name(),
        )
        return Subscription.objects.create(
            user=user,
            company=company,
            customer=customer,
            stripe_subscription_id=f"sub_candidate_test_{suffix}",
            stripe_price=price,
            status=SubscriptionStatus.ACTIVE,
            current_period_start=timezone.now(),
            current_period_end=timezone.now() + timezone.timedelta(days=30),
            current_usage={"candidate_limit": 0},
        )

    def create_b2b_company(self, email, company_name, registration_number):
        user = User.objects.create_user(
            email=email,
            password="Password123!",
            first_name="Company",
            last_name="Admin",
            role=Roles.B2B,
            is_verified=True,
        )
        company = Company.objects.create(
            name=company_name,
            registration_number=registration_number,
            company_size=CompanySize.SMALL,
            industry="Technology",
            phone_number="+15550000000",
            country="US",
            city="New York",
            address="1 Company Way",
            website="https://example.com",
            admin_user=user,
            registration_certificate=make_file(f"{registration_number}-certificate.pdf"),
            is_verified=True,
            business_license_verified=True,
        )
        CompanyEmployerProfile.objects.create(
            user=user,
            company_name=company_name,
            company_registration_number=registration_number,
            company_size=CompanySize.SMALL,
            industry="Technology",
            phone_number="+15550000000",
            country="US",
            city="New York",
            address="1 Company Way",
            website="https://example.com",
            preferred_language=Languages.ENGLISH,
            registration_certificate=make_file(f"{registration_number}-profile-certificate.pdf"),
            resachetified_license=make_file(f"{registration_number}-license.pdf"),
            company=company,
        )
        self.create_active_subscription(user, company=company)
        return user, company

    def create_team_member(self, company, email):
        user = User.objects.create_user(
            email=email,
            password="Password123!",
            first_name="Team",
            last_name="Member",
            role=Roles.B2B_TEAM_MEMBER,
            is_verified=True,
            company=company,
        )
        profile = TeamMemberProfile.objects.create(
            user=user,
            company=company,
            job_title="Recruiter",
            department="Hiring",
            phone_number="+15557778888",
            permissions=[CompanyTeamPermissions.ADD_CANDIDATES],
            invited_by=company.admin_user,
        )
        self.create_active_subscription(user)
        return user, profile

    def create_b2c_user(self, email):
        user = User.objects.create_user(
            email=email,
            password="Password123!",
            first_name="Solo",
            last_name="Employer",
            role=Roles.B2C,
            is_verified=True,
        )
        self.create_active_subscription(user)
        return user

    def authenticate(self, user, password="Password123!"):
        response = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": password},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        return response

    def create_candidate(self, user, **overrides):
        defaults = {
            "first_name": "Jane",
            "last_name": "Candidate",
            "email": f"candidate-{User.objects.count()}@example.com",
            "passport_id": f"PASS-{Candidate.objects.count() + 1000}",
            "job_role": candidateJobRoles.NANNY,
            "core_skills": "communication, patience",
            "preferred_language": Languages.ENGLISH,
            "passport_document": make_file(f"passport-{Candidate.objects.count() + 1}.pdf"),
        }
        defaults.update(overrides)
        self.authenticate(user)
        response = self.client.post(
            "/api/v1/candidates/candidates",
            defaults,
            format="multipart",
        )
        self.client.credentials()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return Candidate.objects.get(email=defaults["email"])

    def test_unverified_b2b_company_cannot_create_candidates(self):
        """Company.business_license_verified gates candidate creation -
        this is the real enforcement of "B2B users need admin approval
        before they can fully use the system"; the frontend's own
        sign-agreements redirect was never backed by anything server-side."""
        company_admin, company = self.create_b2b_company(
            "unverified-admin@example.com", "PendingCo", "PENDING-1"
        )
        company.is_verified = False
        company.business_license_verified = False
        company.save(update_fields=["is_verified", "business_license_verified"])

        self.authenticate(company_admin)
        response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Jane",
                "last_name": "Candidate",
                "email": "blocked-candidate@example.com",
                "passport_id": "PASS-BLOCKED-1",
                "job_role": candidateJobRoles.NANNY,
                "core_skills": "communication, patience",
                "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("blocked-passport.pdf"),
            },
            format="multipart",
        )
        self.client.credentials()
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED, response.data)
        self.assertFalse(Candidate.objects.filter(email="blocked-candidate@example.com").exists())

    def test_verified_b2b_company_can_create_candidates(self):
        company_admin, company = self.create_b2b_company(
            "verified-admin@example.com", "ApprovedCo", "APPROVED-1"
        )
        self.assertTrue(company.is_verified, "create_b2b_company should default to an approved company for existing tests")
        candidate = self.create_candidate(company_admin, email="allowed-candidate@example.com")
        self.assertEqual(candidate.company_id, company.id)

    def test_all_22_roles_selectable_and_other_rejected(self):
        """23 Dec 2026 (manager): every assessed role can be chosen on Add
        Candidate, each maps to an interview configuration, and "Other" is
        no longer accepted for a new candidate."""
        self.assertEqual(len(candidateJobRoles.SELECTABLE), 22)
        self.assertNotIn(candidateJobRoles.OTHER, candidateJobRoles.SELECTABLE)
        for code in candidateJobRoles.SELECTABLE:
            self.assertTrue(candidateJobRoles.INTERVIEW_ROLE_NAME_MAP.get(code), code)

        company_admin, _company = self.create_b2b_company(
            "roles-admin@example.com", "RolesCo", "ROLES-1"
        )
        candidate = self.create_candidate(
            company_admin, email="cook@example.com", job_role=candidateJobRoles.COOKING
        )
        self.assertEqual(candidate.get_job_role_display(), "Cooking (Household)")

        self.authenticate(company_admin)
        response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Jane",
                "last_name": "Other",
                "email": "other-role@example.com",
                "passport_id": "PASS-OTHER-1",
                "job_role": candidateJobRoles.OTHER,
                "core_skills": "communication",
                "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("other-passport.pdf"),
            },
            format="multipart",
        )
        self.client.credentials()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("job_role", response.data)

    def test_candidate_creation_persists_location_localization_fields_when_supplied(self):
        # Country of residence, target market, and timezone are all optional
        # (client-side detected/suggested at add-time, never forced) - this
        # confirms they're accepted and actually persisted when supplied.
        company_admin, company = self.create_b2b_company(
            "location-admin@example.com", "LocationCo", "LOCATION-1"
        )
        self.authenticate(company_admin)
        response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Loc",
                "last_name": "Test",
                "email": "location-candidate@example.com",
                "passport_id": "LOC-100",
                "job_role": candidateJobRoles.NANNY,
                "core_skills": "communication, patience",
                "preferred_language": Languages.ENGLISH,
                "country_of_residence": "AE",
                "target_market": "SA",
                "timezone": "Asia/Dubai",
                "passport_document": make_file("location-candidate.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        candidate = Candidate.objects.get(passport_id="LOC-100")
        self.assertEqual(candidate.country_of_residence, "AE")
        self.assertEqual(candidate.target_market, "SA")
        self.assertEqual(candidate.timezone, "Asia/Dubai")

    def test_b2b_candidate_creation_is_company_scoped_and_duplicate_email_is_rejected(self):
        company_admin, company = self.create_b2b_company(
            "company-admin@example.com", "Acme", "ACME-1"
        )
        teammate, _ = self.create_team_member(company, "teammate@example.com")
        other_admin, _ = self.create_b2b_company(
            "other-admin@example.com", "OtherCo", "OTHER-1"
        )

        self.authenticate(company_admin)
        create_response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Jane",
                "last_name": "Doe",
                "email": "shared-scope@example.com",
                "passport_id": "COMP-100",
                "job_role": candidateJobRoles.NANNY,
                "core_skills": "communication, patience",
                "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("company-candidate.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED, create_response.data)

        self.client.credentials()
        self.authenticate(teammate)
        duplicate_response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "John",
                "last_name": "Smith",
                "email": "shared-scope@example.com",
                "passport_id": "COMP-101",
                "job_role": candidateJobRoles.DRIVER,
                "core_skills": "driving",
                "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("duplicate-company-candidate.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(duplicate_response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", duplicate_response.data)

        self.client.credentials()
        self.authenticate(other_admin)
        other_company_response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Other",
                "last_name": "Company",
                "email": "shared-scope@example.com",
                "passport_id": "OTHER-101",
                "job_role": candidateJobRoles.DRIVER,
                "core_skills": "driving",
                "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("other-company-candidate.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(other_company_response.status_code, status.HTTP_201_CREATED, other_company_response.data)

    def test_b2c_candidate_list_and_detail_are_limited_to_owner(self):
        owner = self.create_b2c_user("owner@example.com")
        other_user = self.create_b2c_user("other@example.com")
        owner_candidate = self.create_candidate(owner, email="owner-candidate@example.com", passport_id="OWNER-1")
        other_candidate = self.create_candidate(other_user, email="other-candidate@example.com", passport_id="OWNER-2")

        self.authenticate(owner)
        list_response = self.client.get("/api/v1/candidates/candidates")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK, list_response.data)
        self.assertEqual(len(list_response.data), 1)
        self.assertEqual(list_response.data[0]["id"], str(owner_candidate.public_id))

        forbidden_detail = self.client.get(
            f"/api/v1/candidates/candidates/{other_candidate.public_id}"
        )
        self.assertEqual(forbidden_detail.status_code, status.HTTP_404_NOT_FOUND)

    def test_team_member_can_access_all_candidates_registered_under_their_company(self):
        company_admin, company = self.create_b2b_company(
            "company-candidates-admin@example.com", "CompanyCandidatesCo", "COMP-CAND-1"
        )
        teammate, _ = self.create_team_member(company, "company-candidates-member@example.com")
        company_candidate = self.create_candidate(
            company_admin,
            email="original-company-candidate@example.com",
            passport_id="COMP-ORIGINAL-1",
        )
        other_admin, _ = self.create_b2b_company(
            "other-company-admin@example.com", "OtherCandidatesCo", "OTHER-CAND-1"
        )
        other_candidate = self.create_candidate(
            other_admin,
            email="other-company-candidate@example.com",
            passport_id="OTHER-COMP-CAND-1",
        )

        self.authenticate(teammate)
        list_response = self.client.get("/api/v1/candidates/candidates")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK, list_response.data)
        listed_ids = {item["id"] for item in list_response.data}
        self.assertIn(str(company_candidate.public_id), listed_ids)
        self.assertNotIn(str(other_candidate.public_id), listed_ids)

        detail_response = self.client.get(
            f"/api/v1/candidates/candidates/{company_candidate.public_id}"
        )
        self.assertEqual(detail_response.status_code, status.HTTP_200_OK, detail_response.data)

        other_company_detail = self.client.get(
            f"/api/v1/candidates/candidates/{other_candidate.public_id}"
        )
        self.assertEqual(other_company_detail.status_code, status.HTTP_404_NOT_FOUND)

    def test_candidate_permission_allows_team_member_to_update_and_delete_company_candidates(self):
        company_admin, company = self.create_b2b_company(
            "crud-admin@example.com", "CandidateCrudCo", "CAND-CRUD-1"
        )
        teammate, _ = self.create_team_member(company, "crud-member@example.com")
        candidate = self.create_candidate(
            company_admin,
            email="crud-candidate@example.com",
            passport_id="CAND-CRUD-1",
        )

        self.authenticate(teammate)
        update_response = self.client.patch(
            f"/api/v1/candidates/candidates/{candidate.public_id}",
            {"first_name": "Updated"},
            format="json",
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK, update_response.data)
        candidate.refresh_from_db()
        self.assertEqual(candidate.first_name, "Updated")

        delete_response = self.client.delete(
            f"/api/v1/candidates/candidates/{candidate.public_id}"
        )
        self.assertEqual(delete_response.status_code, status.HTTP_204_NO_CONTENT)
        missing_after_delete = self.client.get(
            f"/api/v1/candidates/candidates/{candidate.public_id}"
        )
        self.assertEqual(missing_after_delete.status_code, status.HTTP_404_NOT_FOUND)

    def test_score_permission_allows_team_member_crud_on_company_scores(self):
        company_admin, company = self.create_b2b_company(
            "scores-crud-admin@example.com", "ScoresCrudCo", "SCORES-CRUD-1"
        )
        teammate, _ = self.create_team_member(company, "scores-crud-member@example.com")
        teammate.team_member_profile.permissions = [CompanyTeamPermissions.SET_SCORES]
        teammate.team_member_profile.save(update_fields=["permissions"])
        candidate = self.create_candidate(
            company_admin,
            email="scores-crud-candidate@example.com",
            passport_id="SCORES-CRUD-1",
        )

        self.authenticate(teammate)
        create_set_response = self.client.post(
            "/api/v1/scores/sets",
            {
                "candidate_id": str(candidate.public_id),
                "scores": {"COMMUNICATION": 82},
                "notes": "Initial score",
            },
            format="json",
        )
        self.assertEqual(
            create_set_response.status_code, status.HTTP_201_CREATED, create_set_response.data
        )
        score_set_id = create_set_response.data["id"]

        list_response = self.client.get("/api/v1/scores/sets")
        self.assertEqual(list_response.status_code, status.HTTP_200_OK, list_response.data)
        self.assertIn(score_set_id, {item["id"] for item in list_response.data})

        update_response = self.client.patch(
            f"/api/v1/scores/sets/{score_set_id}",
            {"notes": "Updated by staff"},
            format="json",
        )
        self.assertEqual(update_response.status_code, status.HTTP_200_OK, update_response.data)
        self.assertEqual(update_response.data["notes"], "Updated by staff")

        delete_response = self.client.delete(f"/api/v1/scores/sets/{score_set_id}")
        self.assertEqual(delete_response.status_code, status.HTTP_204_NO_CONTENT)

    def test_candidate_sharing_was_removed(self):
        company_admin, company = self.create_b2b_company(
            "sharing-admin@example.com", "ShareCo", "SHARE-1"
        )
        teammate, teammate_profile = self.create_team_member(company, "share-member@example.com")
        candidate = self.create_candidate(
            company_admin,
            email="share-target@example.com",
            passport_id="SHARE-100",
        )

        self.authenticate(company_admin)
        for action in ("share", "unshare"):
            response = self.client.post(
                f"/api/v1/candidates/candidates/{candidate.public_id}/{action}",
                {"user_ids": [teammate_profile.id]},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, action)
        detail = self.client.get(f"/api/v1/candidates/candidates/{candidate.public_id}")
        self.assertNotIn("shared_with", detail.data)
        self.assertFalse(candidate.shared_with.exists())

        # The team member still sees the company's candidate list entry.
        self.client.credentials()
        self.authenticate(teammate)
        self.assertEqual(
            self.client.get(f"/api/v1/candidates/candidates/{candidate.public_id}").status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self.client.get("/api/v1/candidates/candidates/shared_with_me").status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_migration_clears_manual_shares_but_keeps_a_team_members_own_candidates(self):
        import importlib
        from django.apps import apps as django_apps

        migration = importlib.import_module("api.candidates.migrations.0009_clear_manual_candidate_shares")
        company_admin, company = self.create_b2b_company(
            "migration-admin@example.com", "MigCo", "MIG-1"
        )
        teammate, _ = self.create_team_member(company, "migration-member@example.com")
        shared = self.create_candidate(company_admin, email="mig-shared@example.com", passport_id="MIG-100")
        own = self.create_candidate(teammate, email="mig-own@example.com", passport_id="MIG-200")
        shared.shared_with.add(teammate)   # granted through the old Share button
        own.shared_with.add(teammate)      # the automatic link on a team member's own candidate

        migration.clear_manual_shares(django_apps, None)

        self.assertFalse(shared.shared_with.exists())
        self.assertEqual(list(own.shared_with.all()), [teammate])

    def test_team_member_created_candidate_is_attached_to_company_and_visible_to_creator(self):
        company_admin, company = self.create_b2b_company(
            "creator-admin@example.com", "CreatorCo", "CREATOR-1"
        )
        teammate, _ = self.create_team_member(company, "creator-member@example.com")

        self.authenticate(teammate)
        create_response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Owned",
                "last_name": "ByTeamMember",
                "email": "team-owned@example.com",
                "passport_id": "TEAM-OWN-1",
                "job_role": candidateJobRoles.HOUSEKEEPER,
                "core_skills": "cleaning, organization",
                "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("team-owned.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED, create_response.data)

        candidate = Candidate.objects.get(email="team-owned@example.com")
        self.assertEqual(candidate.company, company)
        self.assertEqual(candidate.created_by, teammate)
        self.assertIn(teammate, candidate.shared_with.all())

    def test_team_member_candidate_creation_uses_company_subscription(self):
        _, company = self.create_b2b_company(
            "subscription-admin@example.com", "SubscriptionCo", "SUBSCRIPTION-1"
        )
        teammate, _ = self.create_team_member(company, "subscription-member@example.com")
        Subscription.objects.filter(user=teammate).delete()
        company_subscription = Subscription.objects.get(company=company)

        self.authenticate(teammate)
        create_response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Company",
                "last_name": "Subscription",
                "email": "company-subscription-candidate@example.com",
                "passport_id": "COMPANY-SUBSCRIPTION-1",
                "job_role": candidateJobRoles.HOUSEKEEPER,
                "core_skills": "cleaning, organization",
                "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("company-subscription-candidate.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(create_response.status_code, status.HTTP_201_CREATED, create_response.data)
        company_subscription.refresh_from_db()
        self.assertEqual(company_subscription.current_usage["candidate_limit"], 1)

        candidate = Candidate.objects.get(email="company-subscription-candidate@example.com")
        delete_response = self.client.delete(
            f"/api/v1/candidates/candidates/{candidate.public_id}"
        )
        self.assertEqual(delete_response.status_code, status.HTTP_204_NO_CONTENT)
        company_subscription.refresh_from_db()
        self.assertEqual(company_subscription.current_usage["candidate_limit"], 0)

    def test_team_member_without_add_candidates_permission_is_blocked(self):
        company_admin, company = self.create_b2b_company(
            "no-perm-admin@example.com", "NoPermCo", "NOPERM-1"
        )
        teammate, _ = self.create_team_member(company, "no-perm-member@example.com")
        teammate.team_member_profile.permissions = []
        teammate.team_member_profile.save(update_fields=["permissions"])

        self.authenticate(teammate)
        response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Should",
                "last_name": "BeBlocked",
                "email": "blocked-team-member@example.com",
                "passport_id": "TEAM-BLOCKED-1",
                "job_role": candidateJobRoles.HOUSEKEEPER,
                "core_skills": "cleaning, organization",
                "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("blocked-team-member.pdf"),
            },
            format="multipart",
        )
        self.client.credentials()

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)
        self.assertFalse(Candidate.objects.filter(email="blocked-team-member@example.com").exists())

    def test_candidate_create_schema_uses_multipart_form_data(self):
        schema = SchemaGenerator().get_schema(request=None, public=True)
        operation = schema["paths"]["/api/v1/candidates/candidates"]["post"]
        content = operation["requestBody"]["content"]

        self.assertIn("multipart/form-data", content)
        self.assertNotIn("application/json", content)

    def test_candidate_detail_schema_uses_uuid_path_parameter(self):
        schema = SchemaGenerator().get_schema(request=None, public=True)
        operation = schema["paths"]["/api/v1/candidates/candidates/{id}"]["get"]
        parameter = next(param for param in operation["parameters"] if param["name"] == "id")

        self.assertEqual(parameter["schema"]["type"], "string")
        self.assertEqual(parameter["schema"]["pattern"], "^[0-9a-fA-F-]{36}$")


class CandidateVerificationPhotoStalenessTests(APITestCase):
    """A candidate's verification_photo (the identity-verification
    reference image) always wins over profile_photo when both are set
    (InterviewSessionPrecheckService.resolve_reference_image_file). If an
    edit replaces profile_photo without also supplying a fresh
    verification_photo, the old one becomes a stale photo of the candidate
    that interview-time matching would keep using indefinitely - reported
    directly by a real user (mengedco@gmail.com): "I changed the photo...
    the system still shows the previous photo for matching."

    Deliberately NOT a subclass of CandidatesWeek2Tests - unittest discovers
    every inherited test_* method too, which would silently re-run that
    entire class's suite a second time under this name. Helper methods are
    duplicated instead."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_dir = tempfile.mkdtemp(prefix="candidate-photo-tests-")
        cls._override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        super().tearDownClass()

    def create_active_subscription(self, user, company=None, candidate_limit=50):
        suffix = f"{user.id}-{Subscription.objects.count()}"
        price = Price.objects.create(
            name=f"Candidate Photo Test Plan {suffix}",
            stripe_price_id=f"price_candidate_photo_test_{suffix}",
            stripe_product_id=f"prod_candidate_photo_test_{suffix}",
            target_user_type="B2B" if company else "B2C",
            unit_amount=0,
            feature_limits={"candidate_limit": candidate_limit},
        )
        customer = Customer.objects.create(
            user=user,
            stripe_customer_id=f"cus_candidate_photo_test_{suffix}",
            email=user.email,
            name=user.get_full_name(),
        )
        return Subscription.objects.create(
            user=user,
            company=company,
            customer=customer,
            stripe_subscription_id=f"sub_candidate_photo_test_{suffix}",
            stripe_price=price,
            status=SubscriptionStatus.ACTIVE,
            current_period_start=timezone.now(),
            current_period_end=timezone.now() + timezone.timedelta(days=30),
            current_usage={"candidate_limit": 0},
        )

    def create_b2b_company(self, email, company_name, registration_number):
        user = User.objects.create_user(
            email=email,
            password="Password123!",
            first_name="Company",
            last_name="Admin",
            role=Roles.B2B,
            is_verified=True,
        )
        company = Company.objects.create(
            name=company_name,
            registration_number=registration_number,
            company_size=CompanySize.SMALL,
            industry="Technology",
            phone_number="+15550000000",
            country="US",
            city="New York",
            address="1 Company Way",
            website="https://example.com",
            admin_user=user,
            registration_certificate=make_file(f"{registration_number}-certificate.pdf"),
            is_verified=True,
            business_license_verified=True,
        )
        CompanyEmployerProfile.objects.create(
            user=user,
            company_name=company_name,
            company_registration_number=registration_number,
            company_size=CompanySize.SMALL,
            industry="Technology",
            phone_number="+15550000000",
            country="US",
            city="New York",
            address="1 Company Way",
            website="https://example.com",
            preferred_language=Languages.ENGLISH,
            registration_certificate=make_file(f"{registration_number}-profile-certificate.pdf"),
            resachetified_license=make_file(f"{registration_number}-license.pdf"),
            company=company,
        )
        self.create_active_subscription(user, company=company)
        return user, company

    def authenticate(self, user, password="Password123!"):
        response = self.client.post(
            "/api/v1/auth/login",
            {"email": user.email, "password": password},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        return response

    def create_candidate(self, user, **overrides):
        defaults = {
            "first_name": "Jane",
            "last_name": "Candidate",
            "email": f"candidate-{User.objects.count()}@example.com",
            "passport_id": f"PASS-{Candidate.objects.count() + 1000}",
            "job_role": candidateJobRoles.NANNY,
            "core_skills": "communication, patience",
            "preferred_language": Languages.ENGLISH,
            "passport_document": make_file(f"passport-{Candidate.objects.count() + 1}.pdf"),
        }
        defaults.update(overrides)
        self.authenticate(user)
        response = self.client.post(
            "/api/v1/candidates/candidates",
            defaults,
            format="multipart",
        )
        self.client.credentials()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return Candidate.objects.get(email=defaults["email"])

    def test_updating_profile_photo_alone_clears_the_stale_verification_photo(self):
        company_admin, company = self.create_b2b_company(
            "stale-photo-admin@example.com", "StalePhotoCo", "STALE-1"
        )
        candidate = self.create_candidate(company_admin)
        candidate.verification_photo = make_image("old-verification.jpg")
        candidate.save(update_fields=["verification_photo"])
        old_verification_photo_name = candidate.verification_photo.name

        self.authenticate(company_admin)
        response = self.client.patch(
            f"/api/v1/candidates/candidates/{candidate.public_id}",
            {"profile_photo": make_image("new-profile.jpg")},
            format="multipart",
        )
        self.client.credentials()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        candidate.refresh_from_db()
        self.assertTrue(candidate.profile_photo)
        self.assertNotEqual(candidate.profile_photo.name, "")
        self.assertFalse(candidate.verification_photo)
        self.assertNotEqual(candidate.verification_photo.name if candidate.verification_photo else "", old_verification_photo_name)

    def test_updating_profile_photo_with_a_fresh_verification_photo_keeps_the_new_one(self):
        company_admin, company = self.create_b2b_company(
            "fresh-photo-admin@example.com", "FreshPhotoCo", "FRESH-1"
        )
        candidate = self.create_candidate(company_admin)
        candidate.verification_photo = make_image("old-verification.jpg")
        candidate.save(update_fields=["verification_photo"])
        old_verification_photo_name = candidate.verification_photo.name

        self.authenticate(company_admin)
        response = self.client.patch(
            f"/api/v1/candidates/candidates/{candidate.public_id}",
            {
                "profile_photo": make_image("new-profile.jpg"),
                "verification_photo": make_image("new-verification.jpg"),
            },
            format="multipart",
        )
        self.client.credentials()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        candidate.refresh_from_db()
        self.assertTrue(candidate.verification_photo)
        self.assertNotEqual(candidate.verification_photo.name, old_verification_photo_name)

    def test_updating_unrelated_fields_does_not_touch_verification_photo(self):
        company_admin, company = self.create_b2b_company(
            "unrelated-admin@example.com", "UnrelatedCo", "UNREL-1"
        )
        candidate = self.create_candidate(company_admin)
        candidate.verification_photo = make_image("old-verification.jpg")
        candidate.save(update_fields=["verification_photo"])
        old_verification_photo_name = candidate.verification_photo.name

        self.authenticate(company_admin)
        response = self.client.patch(
            f"/api/v1/candidates/candidates/{candidate.public_id}",
            {"core_skills": "communication, patience, teamwork"},
            format="multipart",
        )
        self.client.credentials()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        candidate.refresh_from_db()
        self.assertEqual(candidate.verification_photo.name, old_verification_photo_name)


class CertificateReuseTests(APITestCase):
    """Candidate.passport_id is globally unique across the whole platform
    (not scoped per company), so a second employer adding a candidate the
    platform has already certified elsewhere can't create their own
    duplicate Candidate row - see api/candidates/certificate_reuse_services.py.
    These tests cover the resulting three-way branch: same-scope duplicate
    (unchanged, ordinary 400), a different account's candidate with no
    certificate to offer (clear 409, not a raw IntegrityError 500), and a
    different account's already-certified candidate (409 with a reuse
    offer, then a separate confirm endpoint that actually spends a Slot)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_dir = tempfile.mkdtemp(prefix="cert-reuse-tests-")
        cls._override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        # Company A already evaluated and certified this candidate.
        self.owner_admin, self.owner_company = self._create_b2b_company(
            "owner-admin@example.com", "OwnerCo", "OWNER-CO-1"
        )
        self.owner_candidate = Candidate.objects.create(
            first_name="Shared", last_name="Person", email="shared-person@example.com",
            passport_id="SHARED-PASSPORT-1", job_role=candidateJobRoles.DRIVER,
            company=self.owner_company, created_by=self.owner_admin,
            passport_document=make_file("owner-passport.pdf"),
        )
        evaluation = Evaluation.objects.create(
            candidate=self.owner_candidate,
            created_by=self.owner_admin,
            evaluation_type=EvaluationType.INTERVIEW,
            status=EvaluationStatus.COMPLETED,
            scheduled_date=timezone.now(),
            candidate_first_name="Shared", candidate_last_name="Person",
            candidate_email="shared-person@example.com",
            candidate_passport_id="SHARED-PASSPORT-1",
            candidate_job_role=candidateJobRoles.DRIVER,
            certificate_status=CertificateStatus.ISSUED,
            certificate_issued_at=timezone.now(),
        )
        self.certificate = Certificate.objects.create(
            evaluation=evaluation, candidate=self.owner_candidate,
            certificate_id="CERT-REUSE-TEST-1", issued_at=timezone.now(),
            pdf_file=make_file("certificate.pdf"),
        )

        # Company B is the one trying to add the same real person.
        self.requester_admin, self.requester_company = self._create_b2b_company(
            "requester-admin@example.com", "RequesterCo", "REQ-CO-1", slot_grant=3
        )

    def _create_b2b_company(self, email, company_name, registration_number, slot_grant=None):
        user = User.objects.create_user(
            email=email, password="Password123!", first_name="Company", last_name="Admin",
            role=Roles.B2B, is_verified=True,
        )
        company = Company.objects.create(
            name=company_name, registration_number=registration_number, company_size=CompanySize.SMALL,
            industry="Technology", phone_number="+15550000000", country="US", city="New York",
            address="1 Company Way", website="https://example.com", admin_user=user,
            registration_certificate=make_file(f"{registration_number}-certificate.pdf"), is_verified=True,
            business_license_verified=True,
        )
        CompanyEmployerProfile.objects.create(
            user=user, company_name=company_name, company_registration_number=registration_number,
            company_size=CompanySize.SMALL, industry="Technology", phone_number="+15550000000",
            country="US", city="New York", address="1 Company Way", website="https://example.com",
            preferred_language=Languages.ENGLISH,
            registration_certificate=make_file(f"{registration_number}-profile-certificate.pdf"),
            resachetified_license=make_file(f"{registration_number}-license.pdf"),
            company=company,
        )
        price = Price.objects.create(
            name=f"Candidate Test Plan {registration_number}", stripe_price_id=f"price_{registration_number}",
            stripe_product_id=f"prod_{registration_number}", target_user_type="B2B", unit_amount=0,
            feature_limits={"candidate_limit": 50}, slot_grant=slot_grant,
        )
        customer = Customer.objects.create(
            user=user, stripe_customer_id=f"cus_{registration_number}", email=user.email, name=user.get_full_name(),
        )
        Subscription.objects.create(
            user=user, company=company, customer=customer, stripe_subscription_id=f"sub_{registration_number}",
            stripe_price=price, status=SubscriptionStatus.ACTIVE, current_period_start=timezone.now(),
            current_period_end=timezone.now() + timezone.timedelta(days=30), current_usage={"candidate_limit": 0},
        )
        return user, company

    def _authenticate(self, user):
        response = self.client.post(
            "/api/v1/auth/login", {"email": user.email, "password": "Password123!"}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")

    def test_adding_a_candidate_with_another_companys_certified_passport_id_offers_reuse(self):
        self._authenticate(self.requester_admin)
        response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Shared", "last_name": "Person", "email": "new-email@example.com",
                "passport_id": "SHARED-PASSPORT-1", "job_role": candidateJobRoles.DRIVER,
                "core_skills": "driving", "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("requester-passport.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        self.assertEqual(response.data["code"], "candidate_certificate_available")
        self.assertEqual(response.data["certificate"]["candidate_name"], "Shared Person")
        self.assertFalse(
            Candidate.objects.filter(email="new-email@example.com").exists(),
            "no duplicate Candidate row should be created",
        )

    def test_passport_id_taken_elsewhere_without_a_certificate_is_a_clear_error_not_a_500(self):
        no_cert_candidate = Candidate.objects.create(
            first_name="NoCert", last_name="Person", email="no-cert-person@example.com",
            passport_id="NO-CERT-PASSPORT", job_role=candidateJobRoles.DRIVER,
            company=self.owner_company, created_by=self.owner_admin,
            passport_document=make_file("no-cert-passport.pdf"),
        )
        Evaluation.objects.create(
            candidate=no_cert_candidate,
            created_by=self.owner_admin,
            evaluation_type=EvaluationType.INTERVIEW,
            status=EvaluationStatus.SCHEDULED,
            scheduled_date=timezone.now(),
            candidate_first_name="NoCert", candidate_last_name="Person",
            candidate_email="no-cert-person@example.com",
            candidate_passport_id="NO-CERT-PASSPORT",
            candidate_job_role=candidateJobRoles.DRIVER,
        )

        self._authenticate(self.requester_admin)
        response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "NoCert", "last_name": "Person", "email": "another-email@example.com",
                "passport_id": "NO-CERT-PASSPORT", "job_role": candidateJobRoles.DRIVER,
                "core_skills": "driving", "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("requester-nocert-passport.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        self.assertEqual(response.data["code"], "passport_id_taken_elsewhere")

    def test_same_company_passport_id_duplicate_still_uses_the_ordinary_scoped_error(self):
        # A same-company re-add is the pre-existing, unrelated scoped
        # duplicate check (CandidateCreateSerializer.validate) - must stay
        # a plain 400, not the new cross-company reuse flow.
        self._authenticate(self.owner_admin)
        response = self.client.post(
            "/api/v1/candidates/candidates",
            {
                "first_name": "Shared", "last_name": "Person", "email": "same-company-dup@example.com",
                "passport_id": "SHARED-PASSPORT-1", "job_role": candidateJobRoles.DRIVER,
                "core_skills": "driving", "preferred_language": Languages.ENGLISH,
                "passport_document": make_file("same-company-passport.pdf"),
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertIn("passport_id", response.data)

    def test_reuse_certificate_deducts_one_slot_and_records_the_grant(self):
        self._authenticate(self.requester_admin)
        response = self.client.post(
            "/api/v1/candidates/candidates/reuse-certificate",
            {"passport_id": "SHARED-PASSPORT-1"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["certificate_id"], "CERT-REUSE-TEST-1")
        self.assertIsNotNone(response.data["pdf_url"])
        self.assertEqual(response.data["slots_remaining"], 2)

        balance = PackageBalance.objects.get(owner_company=self.requester_company, balance_type=PackageBalance.SLOTS)
        self.assertEqual(balance.current_balance, 2)
        self.assertTrue(
            BalanceTransaction.objects.filter(balance=balance, transaction_type=BalanceTransaction.CERT_REUSE).exists()
        )

        grant = CertificateAccessGrant.objects.get(certificate=self.certificate)
        self.assertEqual(grant.granted_to_company, self.requester_company)
        self.assertEqual(grant.requested_by, self.requester_admin)

    def test_reuse_certificate_without_slots_is_rejected_and_grants_nothing(self):
        depleted_admin, depleted_company = self._create_b2b_company(
            "depleted-admin@example.com", "DepletedCo", "DEP-CO-1", slot_grant=1
        )
        PackageBalance.objects.create(
            owner_company=depleted_company, balance_type=PackageBalance.SLOTS,
            fixed_amount=1, current_balance=0,
        )

        self._authenticate(depleted_admin)
        response = self.client.post(
            "/api/v1/candidates/candidates/reuse-certificate",
            {"passport_id": "SHARED-PASSPORT-1"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_402_PAYMENT_REQUIRED, response.data)
        self.assertEqual(response.data["code"], "no_slots_available")
        self.assertFalse(CertificateAccessGrant.objects.filter(certificate=self.certificate).exists())


class PassportFieldExtractionServiceTests(APITestCase):
    """Unit coverage for the pure extraction function - no HTTP layer, no
    fixtures, just the OpenAI-call-and-parse contract."""

    def _fake_openai_response(self, content_dict):
        class FakeResponse:
            status_code = 200
            headers = {}

            def json(self):
                return {"choices": [{"message": {"content": json.dumps(content_dict)}}]}

            def raise_for_status(self):
                pass

        return FakeResponse()

    @override_settings(OPENAI_API_KEY="test-key", OPENAI_INTERPRETATION_MODEL="gpt-4o-mini")
    def test_extracts_fields_from_a_successful_response(self):
        from api.candidates.document_extraction_services import extract_passport_fields

        fake_response = self._fake_openai_response(
            {"first_name": "Selam", "last_name": "Tesfaye", "passport_id": "EP1234567"}
        )
        with patch("api.candidates.document_extraction_services.requests.post", return_value=fake_response):
            result = extract_passport_fields(make_image("passport.jpg"))

        self.assertEqual(result, {"first_name": "Selam", "last_name": "Tesfaye", "passport_id": "EP1234567"})

    @override_settings(OPENAI_API_KEY="test-key", OPENAI_INTERPRETATION_MODEL="gpt-4o-mini")
    def test_missing_fields_come_back_as_none_not_omitted(self):
        from api.candidates.document_extraction_services import extract_passport_fields

        fake_response = self._fake_openai_response({"first_name": "Selam", "last_name": None, "passport_id": None})
        with patch("api.candidates.document_extraction_services.requests.post", return_value=fake_response):
            result = extract_passport_fields(make_image("passport.jpg"))

        self.assertEqual(result, {"first_name": "Selam", "last_name": None, "passport_id": None})

    @override_settings(OPENAI_API_KEY="", OPENAI_INTERPRETATION_MODEL="gpt-4o-mini")
    def test_no_api_key_configured_returns_empty_without_calling_out(self):
        from api.candidates.document_extraction_services import extract_passport_fields

        with patch("api.candidates.document_extraction_services.requests.post") as mock_post:
            result = extract_passport_fields(make_image("passport.jpg"))

        mock_post.assert_not_called()
        self.assertEqual(result, {"first_name": None, "last_name": None, "passport_id": None})

    @override_settings(OPENAI_API_KEY="test-key", OPENAI_INTERPRETATION_MODEL="gpt-4o-mini")
    def test_provider_error_is_swallowed_not_raised(self):
        """A failed/unreachable vision call must never surface as an error
        to the candidate-creation flow - it's a convenience pre-fill, not a
        required step."""
        from api.candidates.document_extraction_services import extract_passport_fields

        with patch("api.candidates.document_extraction_services.requests.post", side_effect=requests.ConnectionError("boom")):
            result = extract_passport_fields(make_image("passport.jpg"))

        self.assertEqual(result, {"first_name": None, "last_name": None, "passport_id": None})

    @override_settings(OPENAI_API_KEY="test-key", OPENAI_INTERPRETATION_MODEL="gpt-4o-mini")
    def test_malformed_json_content_is_swallowed_not_raised(self):
        from api.candidates.document_extraction_services import extract_passport_fields

        class FakeResponse:
            status_code = 200
            headers = {}

            def json(self):
                return {"choices": [{"message": {"content": "not valid json"}}]}

            def raise_for_status(self):
                pass

        with patch("api.candidates.document_extraction_services.requests.post", return_value=FakeResponse()):
            result = extract_passport_fields(make_image("passport.jpg"))

        self.assertEqual(result, {"first_name": None, "last_name": None, "passport_id": None})


class CandidateDocumentExtractionEndpointTests(APITestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._media_dir = tempfile.mkdtemp(prefix="candidate-extract-tests-")
        cls._override = override_settings(MEDIA_ROOT=cls._media_dir)
        cls._override.enable()

    @classmethod
    def tearDownClass(cls):
        cls._override.disable()
        shutil.rmtree(cls._media_dir, ignore_errors=True)
        super().tearDownClass()

    def authenticate(self, user, password="Password123!"):
        response = self.client.post(
            "/api/v1/auth/login", {"email": user.email, "password": password}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")

    def test_requires_a_document_file(self):
        user = User.objects.create_user(
            email="extract-nodoc@example.com", password="Password123!",
            first_name="No", last_name="Doc", role=Roles.B2C, is_verified=True,
        )
        self.authenticate(user)

        response = self.client.post("/api/v1/candidates/candidates/extract-document", {}, format="multipart")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("api.candidates.views.extract_passport_fields")
    def test_b2c_user_can_extract_fields_from_an_uploaded_document(self, mock_extract):
        mock_extract.return_value = {"first_name": "Selam", "last_name": "Tesfaye", "passport_id": "EP1234567"}
        user = User.objects.create_user(
            email="extract-b2c@example.com", password="Password123!",
            first_name="Extract", last_name="User", role=Roles.B2C, is_verified=True,
        )
        self.authenticate(user)

        response = self.client.post(
            "/api/v1/candidates/candidates/extract-document",
            {"document": make_image("passport.jpg")},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data, {"first_name": "Selam", "last_name": "Tesfaye", "passport_id": "EP1234567"})
        mock_extract.assert_called_once()

    def test_unauthenticated_request_is_rejected(self):
        response = self.client.post(
            "/api/v1/candidates/candidates/extract-document",
            {"document": make_image("passport.jpg")},
            format="multipart",
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
