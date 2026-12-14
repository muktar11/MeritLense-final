"""A commission rate change for a live influencer is documented as a
numbered amendment to their signed agreement, with a PDF that is stored,
emailed to the influencer and listed in the agreement history (manager
request, 14 Dec 2026)."""
import shutil
import tempfile
from decimal import Decimal

from django.core import mail
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from api.accounts.models import User
from api.audit.models import AuditLog
from api.core.constants import Roles

from .models import CommissionRateAmendment, Influencer, InfluencerAgreement
from .secure_files import decrypt_bytes

ADMIN = "/api/v1/referrals/admin"


class RateAmendmentTests(APITestCase):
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

    def _influencer(self, status=Influencer.ACTIVE, code="LAYLA", b2b="10", b2c="5"):
        return Influencer.objects.create(
            name="Layla Hassan", email=f"{code.lower()}@creator.test", code=code, is_active=True,
            onboarding_status=status, activated_at=timezone.now(),
            b2b_commission_rate=Decimal(b2b), b2c_commission_rate=Decimal(b2c),
        )

    def _signed_agreement(self, influencer, reference="ML-INF-2026-ABC123"):
        now = timezone.now()
        return InfluencerAgreement.objects.create(
            influencer=influencer, reference=reference, version="v1.1", status=InfluencerAgreement.COMPLETED,
            terms={"reference": reference}, b2b_commission_rate=influencer.b2b_commission_rate,
            b2c_commission_rate=influencer.b2c_commission_rate, influencer_signed_at=now, company_signed_at=now,
        )

    def _change(self, influencer, **rates):
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(f"{ADMIN}/influencers/{influencer.public_id}", rates, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def test_rate_change_creates_an_amendment_to_the_signed_agreement(self):
        influencer = self._influencer()
        agreement = self._signed_agreement(influencer)

        self._change(influencer, b2b_commission_rate="12.5")

        amendment = CommissionRateAmendment.objects.get(influencer=influencer)
        self.assertEqual(amendment.agreement, agreement)
        self.assertEqual(amendment.reference, "ML-INF-2026-ABC123-AM01")
        self.assertEqual(amendment.sequence, 1)
        self.assertEqual(amendment.old_b2b_commission_rate, Decimal("10.00"))
        self.assertEqual(amendment.new_b2b_commission_rate, Decimal("12.50"))
        self.assertEqual(amendment.old_b2c_commission_rate, amendment.new_b2c_commission_rate)
        self.assertEqual(amendment.changed_by, self.superadmin)
        self.assertEqual(amendment.terms["agreement_reference"], agreement.reference)
        self.assertEqual((amendment.terms["old_b2b"], amendment.terms["new_b2b"]), ("10", "12.5"))

        # The PDF is stored encrypted, like the agreement.
        with open(amendment.pdf.path, "rb") as fh:
            stored = fh.read()
        self.assertFalse(stored.startswith(b"%PDF"))
        self.assertTrue(decrypt_bytes(stored).startswith(b"%PDF"))
        self.assertEqual(len(amendment.pdf_sha256), 64)

        # Emailed to the influencer with the amendment attached.
        sent = [m for m in mail.outbox if influencer.email in m.to]
        self.assertEqual(len(sent), 1)
        self.assertIn("ML-INF-2026-ABC123-AM01", sent[0].body)
        self.assertEqual([a[0] for a in sent[0].attachments],
                         ["MeritLense-rate-amendment-ML-INF-2026-ABC123-AM01.pdf"])

        # Audited with the amendment reference.
        self.assertTrue(AuditLog.objects.filter(resource_id=influencer.id,
                                                description__contains="ML-INF-2026-ABC123-AM01").exists())

    def test_amendments_appear_in_the_agreement_history_and_download(self):
        influencer = self._influencer()
        agreement = self._signed_agreement(influencer)
        self._change(influencer, b2b_commission_rate="12")
        self._change(influencer, b2c_commission_rate=None)

        listed = self.client.get(f"{ADMIN}/influencer-agreements", {"influencer": str(influencer.public_id)})
        self.assertEqual(listed.status_code, 200)
        rows = listed.data["results"] if isinstance(listed.data, dict) else listed.data
        amendments = rows[0]["amendments"]
        self.assertEqual([a["reference"] for a in amendments],
                         [f"{agreement.reference}-AM02", f"{agreement.reference}-AM01"])
        self.assertEqual(amendments[0]["old_rates"], "B2B 12% · B2C 5%")
        self.assertEqual(amendments[0]["new_rates"], "B2B 12% (B2C not covered)")
        self.assertTrue(CommissionRateAmendment.objects.get(sequence=2).terms["type_removed"])

        own = self.client.get(f"{ADMIN}/influencer-rate-amendments", {"influencer": str(influencer.public_id)})
        self.assertEqual(own.status_code, 200)
        own_rows = own.data["results"] if isinstance(own.data, dict) else own.data
        self.assertEqual(len(own_rows), 2)

        pdf = self.client.get(f"{ADMIN}/influencer-rate-amendments/{own_rows[0]['id']}/pdf")
        self.assertEqual(pdf.status_code, 200)
        self.assertTrue(pdf.content.startswith(b"%PDF"))

    def test_influencer_without_a_signed_agreement_still_gets_a_numbered_record(self):
        influencer = self._influencer(status=Influencer.DIRECT, code="DIRECT1")

        self._change(influencer, b2b_commission_rate="15")

        amendment = CommissionRateAmendment.objects.get(influencer=influencer)
        self.assertIsNone(amendment.agreement)
        self.assertEqual(amendment.reference, "ML-INF-DIRECT1-AM01")
        self.assertIsNone(amendment.terms["agreement_reference"])
        detail = self.client.get(f"{ADMIN}/influencers/{influencer.public_id}/onboarding")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual([a["reference"] for a in detail.data["rate_amendments"]], ["ML-INF-DIRECT1-AM01"])

    def test_no_amendment_when_rates_do_not_change_or_before_activation(self):
        influencer = self._influencer()
        self._signed_agreement(influencer)
        self._change(influencer, notes="just a note")
        self.assertFalse(CommissionRateAmendment.objects.exists())

        invited = self._influencer(status=Influencer.INVITED, code="INVITED1")
        self._change(invited, b2b_commission_rate="20")
        self.assertFalse(CommissionRateAmendment.objects.exists())

    def test_endpoints_are_superadmin_only(self):
        admin = User.objects.create_user(
            email="admin@meritlense.test", password="Password123!", first_name="A", last_name="B",
            role=Roles.ADMIN, is_staff=True, is_verified=True,
        )
        self.client.force_authenticate(admin)
        self.assertIn(self.client.get(f"{ADMIN}/influencer-rate-amendments").status_code, (403, 404))
