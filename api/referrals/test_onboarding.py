import re
import shutil
import tempfile
from decimal import Decimal

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.test import APITestCase

from api.accounts.models import User
from api.audit.models import AuditLog
from api.core.constants import AuditLogAction, JobRoles, Languages, Nationalities, Roles

from .models import Influencer, InfluencerAgreement, InfluencerLink, InfluencerProfile, Referral
from .secure_files import decrypt_bytes
from .serializers import iban_is_valid

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
VALID_IBAN = "EE38 2200 2210 2014 5685"

ADMIN = "/api/v1/referrals/admin"
PUBLIC = "/api/v1/referrals/onboarding"


def _token_from_mail(kind):
    """The last emailed link of that kind (register|sign)."""
    for message in reversed(mail.outbox):
        bodies = [message.body] + [alt[0] for alt in getattr(message, "alternatives", [])]
        for body in bodies:
            found = re.search(rf"/influencer/{kind}\?token=([A-Za-z0-9_\-]+)", body)
            if found:
                return found.group(1)
    raise AssertionError(f"No {kind} link emailed")


class OnboardingFlowTests(APITestCase):
    def setUp(self):
        self.private_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.private_root, ignore_errors=True)
        overrides = override_settings(PRIVATE_MEDIA_ROOT=self.private_root, FRONTEND_URL="https://meritlense.test")
        overrides.enable()
        self.addCleanup(overrides.disable)
        self.superadmin = User.objects.create_user(
            email="root@meritlense.test", password="Password123!", first_name="Root", last_name="Admin",
            role=Roles.SUPERADMIN, is_staff=True, is_verified=True,
        )
        self.client.force_authenticate(self.superadmin)

    # helpers ------------------------------------------------------------------
    def _invite(self, rate="12.5"):
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{ADMIN}/influencers", {
                "name": "Layla Hassan", "email": "layla@creator.test", "b2b_commission_rate": rate, "b2c_commission_rate": rate,
            }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return Influencer.objects.get(public_id=response.data["id"]), _token_from_mail("register")

    def _submit(self, token, **overrides):
        data = {
            "token": token, "full_legal_name": "Layla  Hassan Ali", "nationality": "Egypt",
            "country_of_residence": "United Arab Emirates", "phone": "+971 50 123 4567",
            "id_document_type": "PASSPORT", "bank_account_holder": "Layla Hassan Ali", "bank_name": "Emirates NBD",
            "bank_country": "United Arab Emirates", "iban": VALID_IBAN, "swift_bic": "ebiladae",
            "payment_details": "Branch: Dubai Mall", "confirm_accuracy": "true",
            "id_document": SimpleUploadedFile("passport.png", PNG, content_type="image/png"),
        }
        data.update(overrides)
        data = {k: v for k, v in data.items() if v is not None}
        self.client.force_authenticate(None)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{PUBLIC}/register/submit", data, format="multipart")
        self.client.force_authenticate(self.superadmin)
        return response

    def _review(self, influencer, section, decision, note=""):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(f"{ADMIN}/influencers/{influencer.public_id}/review",
                                    {"section": section, "decision": decision, "note": note}, format="json")

    def _sign(self, token, name="layla hassan ali"):
        self.client.force_authenticate(None)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{PUBLIC}/sign/submit",
                                        {"token": token, "signature_name": name, "accept": True}, format="json")
        self.client.force_authenticate(self.superadmin)
        return response

    def _register_customer(self, code):
        self.client.force_authenticate(None)
        email = f"cust{User.objects.count()}@example.test"
        payload = {
            "email": email, "first_name": "New", "last_name": "Customer", "password": "Password123!",
            "confirm_password": "Password123!", "terms_accepted": True, "passport_id": f"P-{email}",
            "job_role": JobRoles.SOFTWARE_ENGINEER, "nationality": Nationalities.US,
            "preferred_language": Languages.ENGLISH, "phone_number": f"+1555{User.objects.count():07d}",
            "referral_code": code,
        }
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post("/api/v1/auth/register/b2c", payload, format="multipart")
        self.assertEqual(response.status_code, 201, response.data)
        self.client.force_authenticate(self.superadmin)
        return User.objects.get(email=email)

    # tests -----------------------------------------------------------------------
    def test_full_workflow_activates_the_link_only_after_both_signatures(self):
        influencer, token = self._invite()
        self.assertFalse(influencer.is_active)
        # The reserved code does nothing yet.
        self.assertFalse(Referral.objects.filter(user=self._register_customer(influencer.code)).exists())

        self.client.force_authenticate(None)
        context = self.client.post(f"{PUBLIC}/register/context", {"token": token}, format="json")
        self.assertEqual(context.status_code, 200, context.data)
        self.assertEqual((context.data["b2b_commission_rate"], context.data["b2c_commission_rate"]), ("12.5", "12.5"))
        self.assertTrue(context.data["sections"]["identity"]["editable"])

        # The influencer cannot set the rate: the field is simply ignored.
        response = self._submit(token, b2b_commission_rate="90")
        self.assertEqual(response.status_code, 201, response.data)
        influencer.refresh_from_db()
        self.assertEqual(influencer.onboarding_status, Influencer.PENDING_REVIEW)
        self.assertEqual(influencer.b2b_commission_rate, Decimal("12.50"))
        self.assertTrue(any("details to review" in m.subject for m in mail.outbox))

        # Sensitive data is encrypted at rest.
        profile = InfluencerProfile.objects.get(influencer=influencer)
        self.assertNotIn("EE38", profile.iban_encrypted)
        self.assertEqual(profile.iban, VALID_IBAN.replace(" ", ""))
        self.assertEqual(profile.full_legal_name, "Layla Hassan Ali")
        with open(profile.id_document.path, "rb") as fh:
            stored = fh.read()
        self.assertFalse(stored.startswith(b"\x89PNG"))
        self.assertEqual(decrypt_bytes(stored), PNG)

        # The registration link is single use.
        self.assertEqual(self._submit(token).status_code, 410)

        # Admin sees the details (decrypted), opens the document; both are audited.
        detail = self.client.get(f"{ADMIN}/influencers/{influencer.public_id}/onboarding")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["profile"]["iban"], "EE382200221020145685")
        document = self.client.get(f"{ADMIN}/influencers/{influencer.public_id}/id-document")
        self.assertEqual(document.status_code, 200)
        self.assertEqual(document.content, PNG)
        self.assertEqual(document["Content-Type"], "image/png")
        self.assertEqual(AuditLog.objects.filter(action=AuditLogAction.INFLUENCER_DATA_VIEWED).count(), 2)

        # Approving one section waits for the other.
        mail.outbox.clear()
        self.assertEqual(self._review(influencer, "identity", "approve").status_code, 200)
        influencer.refresh_from_db()
        self.assertEqual(influencer.onboarding_status, Influencer.PENDING_REVIEW)
        self.assertEqual(self._review(influencer, "bank", "approve").status_code, 200)
        influencer.refresh_from_db()
        self.assertEqual(influencer.onboarding_status, Influencer.AWAITING_INFLUENCER_SIGNATURE)

        agreement = InfluencerAgreement.objects.get(influencer=influencer)
        self.assertRegex(agreement.reference, r"^ML-INF-\d{4}-[0-9A-F]{6}$")
        self.assertEqual((agreement.terms["b2b_commission_rate"], agreement.terms["b2c_commission_rate"]), ("12.5", "12.5"))
        self.assertEqual(agreement.terms["coverage"], "BOTH")
        self.assertEqual(agreement.terms["full_legal_name"], "Layla Hassan Ali")
        self.assertEqual(agreement.terms["referral_code"], influencer.code)
        sign_token = _token_from_mail("sign")

        self.client.force_authenticate(None)
        sign_context = self.client.post(f"{PUBLIC}/sign/context", {"token": sign_token}, format="json")
        self.assertEqual(sign_context.status_code, 200)
        self.assertIn("12.5%", sign_context.data["html"])
        self.assertIn(agreement.reference, sign_context.data["html"])
        pdf = self.client.post(f"{PUBLIC}/sign/pdf", {"token": sign_token}, format="json")
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b"%PDF"))
        self.client.force_authenticate(self.superadmin)

        # The typed name must match the legal name.
        self.assertEqual(self._sign(sign_token, name="Someone Else").status_code, 400)
        response = self._sign(sign_token)
        self.assertEqual(response.status_code, 200, response.data)
        influencer.refresh_from_db()
        agreement.refresh_from_db()
        self.assertEqual(influencer.onboarding_status, Influencer.AWAITING_COMPANY_SIGNATURE)
        self.assertFalse(influencer.link_is_live)
        self.assertEqual(self._sign(sign_token).status_code, 410)
        # Admin cannot switch the link on by hand before MeritLense signs.
        patch = self.client.patch(f"{ADMIN}/influencers/{influencer.public_id}", {"is_active": True}, format="json")
        self.assertEqual(patch.status_code, 400)

        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            countersign = self.client.post(f"{ADMIN}/influencer-agreements/{agreement.public_id}/countersign", {
                "representative_name": "Ahmed Admin", "position": "Managing Director", "confirm": True,
            }, format="json")
        self.assertEqual(countersign.status_code, 200, countersign.data)
        influencer.refresh_from_db()
        agreement.refresh_from_db()
        self.assertEqual(agreement.status, InfluencerAgreement.COMPLETED)
        self.assertEqual(influencer.onboarding_status, Influencer.ACTIVE)
        self.assertTrue(influencer.link_is_live)
        self.assertTrue(agreement.signed_pdf_sha256)

        activation = [m for m in mail.outbox if "layla@creator.test" in m.to and "is active" in m.subject]
        self.assertEqual(len(activation), 1)
        names = [a[0] for a in activation[0].attachments]
        self.assertTrue(any(n.endswith(".pdf") for n in names) and any(n.endswith(".png") for n in names))

        signed = self.client.get(f"{ADMIN}/influencer-agreements/{agreement.public_id}/pdf")
        self.assertEqual(signed.status_code, 200)
        self.assertTrue(signed.content.startswith(b"%PDF"))
        self.assertEqual(self.client.get(f"{ADMIN}/influencers/{influencer.public_id}/qr").status_code, 200)

        # Now the link credits sign-ups.
        customer = self._register_customer(influencer.code)
        self.assertEqual(Referral.objects.get(user=customer).influencer, influencer)

        actions = set(AuditLog.objects.filter(resource_id=influencer.id).values_list("action", flat=True))
        for expected in (AuditLogAction.INFLUENCER_INVITED, AuditLogAction.INFLUENCER_DETAILS_SUBMITTED,
                         AuditLogAction.INFLUENCER_DETAILS_REVIEWED, AuditLogAction.INFLUENCER_AGREEMENT_ISSUED,
                         AuditLogAction.INFLUENCER_AGREEMENT_SIGNED, AuditLogAction.INFLUENCER_ACTIVATED):
            self.assertIn(expected, actions)
        # Never log the IBAN.
        self.assertFalse(AuditLog.objects.filter(data__icontains="EE382200").exists())

    def test_changes_requested_reopens_only_that_section(self):
        influencer, token = self._invite()
        self._submit(token)
        self._review(influencer, "identity", "approve")
        mail.outbox.clear()
        response = self._review(influencer, "bank", "changes", "The IBAN belongs to another person.")
        self.assertEqual(response.status_code, 200)
        influencer.refresh_from_db()
        self.assertEqual(influencer.onboarding_status, Influencer.CHANGES_REQUESTED)
        new_token = _token_from_mail("register")
        self.assertIn("another person", mail.outbox[-1].body)

        self.client.force_authenticate(None)
        context = self.client.post(f"{PUBLIC}/register/context", {"token": new_token}, format="json").data
        self.assertFalse(context["sections"]["identity"]["editable"])
        self.assertTrue(context["sections"]["bank"]["editable"])
        self.assertIn("•", context["values"]["iban_masked"])

        # Identity values sent now are ignored; the document is not needed again.
        response = self._submit(new_token, full_legal_name="Changed Name", id_document=None,
                                iban="GB82 WEST 1234 5698 7654 32")
        self.assertEqual(response.status_code, 201, response.data)
        profile = InfluencerProfile.objects.get(influencer=influencer)
        self.assertEqual(profile.full_legal_name, "Layla Hassan Ali")
        self.assertEqual(profile.identity_status, InfluencerProfile.SECTION_APPROVED)
        self.assertEqual(profile.bank_status, InfluencerProfile.SECTION_PENDING)
        self.assertEqual(profile.iban, "GB82WEST12345698765432")
        self.assertEqual(profile.submission_count, 2)

    def test_reject_closes_the_registration(self):
        influencer, token = self._invite()
        self._submit(token)
        self.assertEqual(self._review(influencer, "identity", "reject").status_code, 400)  # message required
        self._review(influencer, "identity", "reject", "The document could not be verified.")
        influencer.refresh_from_db()
        self.assertEqual(influencer.onboarding_status, Influencer.REJECTED)
        self.assertFalse(InfluencerAgreement.objects.filter(influencer=influencer).exists())

    def test_rate_change_while_out_for_signature_replaces_the_agreement(self):
        influencer, token = self._invite(rate="10")
        self._submit(token)
        self._review(influencer, "identity", "approve")
        self._review(influencer, "bank", "approve")
        old_token = _token_from_mail("sign")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(f"{ADMIN}/influencers/{influencer.public_id}", {"b2b_commission_rate": "15"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        agreements = list(InfluencerAgreement.objects.filter(influencer=influencer).order_by("created_at"))
        self.assertEqual([a.status for a in agreements], [InfluencerAgreement.SUPERSEDED, InfluencerAgreement.AWAITING_INFLUENCER])
        self.assertEqual(agreements[1].terms["b2b_commission_rate"], "15")
        self.assertEqual(agreements[1].terms["b2c_commission_rate"], "10")
        self.assertEqual(self._sign(old_token).status_code, 410)
        self.assertEqual(self._sign(_token_from_mail("sign")).status_code, 200)

        # The code is in the agreement now: it is locked.
        response = self.client.patch(f"{ADMIN}/influencers/{influencer.public_id}", {"code": "NEWCODE"}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_links_are_validated(self):
        influencer, token = self._invite()
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post(f"{PUBLIC}/register/context", {"token": "nope"}, format="json").status_code, 404)
        InfluencerLink.objects.filter(influencer=influencer).update(expires_at="2020-01-01T00:00:00Z")
        response = self.client.post(f"{PUBLIC}/register/context", {"token": token}, format="json")
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.data["code"], "expired")

        # A re-sent invitation replaces the older link.
        self.client.force_authenticate(self.superadmin)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"{ADMIN}/influencers/{influencer.public_id}/resend-invitation")
        fresh = _token_from_mail("register")
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post(f"{PUBLIC}/register/context", {"token": fresh}, format="json").status_code, 200)

    def test_upload_and_field_validation(self):
        influencer, token = self._invite()
        bad_file = SimpleUploadedFile("passport.exe", b"MZ\x90\x00", content_type="image/png")
        self.assertEqual(self._submit(token, id_document=bad_file).status_code, 400)
        response = self._submit(token, iban="EE38 2200 2210 2014 5684", phone="call me", confirm_accuracy="false")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.data) >= {"iban", "phone", "confirm_accuracy"}, True, response.data)
        self.assertEqual(self._submit(token, id_document=None).status_code, 400)
        # Nothing was stored by the failed attempts, and the link still works.
        self.assertFalse(InfluencerProfile.objects.filter(influencer=influencer).exists())
        self.assertEqual(self._submit(token).status_code, 201)

    def test_onboarding_endpoints_are_superadmin_only(self):
        influencer, _ = self._invite()
        self.client.force_authenticate(User.objects.create_user(
            email="ops@meritlense.test", password="Password123!", first_name="O", last_name="P", role=Roles.ADMIN,
            is_verified=True,
        ))
        for url in (f"{ADMIN}/influencers/{influencer.public_id}/onboarding",
                    f"{ADMIN}/influencers/{influencer.public_id}/id-document",
                    f"{ADMIN}/influencer-agreements"):
            self.assertEqual(self.client.get(url).status_code, 403, url)

    def test_iban_check(self):
        self.assertTrue(iban_is_valid("EE382200221020145685"))
        self.assertTrue(iban_is_valid("GB82WEST12345698765432"))
        self.assertFalse(iban_is_valid("EE382200221020145684"))
        self.assertTrue(iban_is_valid("021000021123456"))  # a non-IBAN account number
