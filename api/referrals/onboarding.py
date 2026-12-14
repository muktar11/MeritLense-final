"""Influencer onboarding and electronic agreement.

1. An admin invites the influencer (name, email, commission %). A personal,
   time-limited registration link is emailed. The rate is set only here.
2. The influencer submits identity, ID document and bank details through
   that link - no account, no dashboard. Status: PENDING_REVIEW.
3. A SuperAdmin approves, rejects or asks for changes to the identity and
   the bank section separately. Changes -> a new link; only those sections
   can be edited and resubmitted.
4. Both approved -> the agreement is generated from the approved details
   and the rate, with a unique reference and a PDF, and a signing link is
   emailed.
5. The influencer signs (typed full legal name + acceptance), then a
   SuperAdmin accepts for MeritLense OÜ. The fully signed PDF is stored and
   emailed to the influencer.
6. Only then is the referral link / QR code activated.

Every step is written to the audit log against the Influencer.
"""
import hashlib
import io
import logging
import re
import secrets
from datetime import timedelta
from datetime import timezone as dt_timezone
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from api.audit.request_context import get_client_ip
from api.audit.services import AuditLogService
from api.core.constants import AuditLogAction, AuditLogCategory

from .models import CommissionRateAmendment, Influencer, InfluencerAgreement, InfluencerLink, InfluencerProfile, format_rate, rates_display
from .secure_files import encrypt_text, read_decrypted, save_encrypted, sha256_hex

logger = logging.getLogger(__name__)

AGREEMENT_VERSION = "v1.1"
IDENTITY, BANK = "identity", "bank"
APPROVE, CHANGES, REJECT = "approve", "changes", "reject"


class OnboardingError(ValueError):
    pass


class LinkError(Exception):
    """code: invalid | expired | used | revoked"""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


def link_days(purpose):
    name = "REFERRAL_REGISTRATION_LINK_DAYS" if purpose == InfluencerLink.REGISTER else "REFERRAL_SIGNING_LINK_DAYS"
    return int(getattr(settings, name, 7))


def _hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _frontend(path):
    base = (settings.FRONTEND_URL or "https://meritlense.com").rstrip("/")
    return f"{base}/en{path}"


def commission_terms_text(b2b, b2c):
    """One sentence for emails, e.g. "10% for company (B2B) customers and 5%
    for individual (B2C) customers"."""
    parts = []
    if b2b is not None:
        parts.append(f"{format_rate(b2b)}% for company (B2B) customers")
    if b2c is not None:
        parts.append(f"{format_rate(b2c)}% for individual (B2C) customers")
    return " and ".join(parts) or "no customer type"


def agreement_rates(agreement):
    """The rates an agreement states: v1.1 per customer type, v1.0 one rate
    for every customer."""
    t = agreement.terms or {}
    if "coverage" in t:
        return t.get("commission_rates") or rates_display(agreement.b2b_commission_rate, agreement.b2c_commission_rate)
    return f"{t.get('commission_rate')}% (all customers)"


def _optional_rate(rate):
    return format_rate(rate) if rate is not None else None


def _long_date(value):
    local = timezone.localtime(value)
    return f"{local.day} {local:%B %Y}"


def _stamp(value):
    return f"{value.astimezone(dt_timezone.utc):%Y-%m-%d %H:%M} UTC" if value else ""


def _audit(influencer, action, description, *, actor=None, request=None, data=None):
    AuditLogService.log(
        user=actor,
        action=action,
        category=AuditLogCategory.BILLING,
        description=description,
        resource=influencer,
        data=data or {},
        request=request,
    )


# --- emails -------------------------------------------------------------------

def _send(influencer, subject, blocks, text, attachments=None, title=None):
    from api.accounts.utils import safe_send_mail
    from api.core.email_template import render_email

    html = render_email(
        title=title or subject, eyebrow="Referral programme", greeting=f"Hello {influencer.name},", blocks=blocks,
    )
    try:
        safe_send_mail(subject, text, [influencer.email], attachments=attachments, html_message=html, in_app=False)
    except Exception:
        logger.exception("Could not send '%s' to influencer %s", subject, influencer.code)


def _send_on_commit(*args, **kwargs):
    transaction.on_commit(lambda: _send(*args, **kwargs))


def _notify_admins(subject, message):
    from api.accounts.utils import notify_superadmins

    transaction.on_commit(lambda: notify_superadmins(subject, message, action="admin_referrals"))


# --- links ----------------------------------------------------------------------

class LinkService:
    @staticmethod
    def issue(influencer, purpose, *, actor=None, agreement=None):
        now = timezone.now()
        InfluencerLink.objects.filter(
            influencer=influencer, purpose=purpose, used_at__isnull=True, revoked_at__isnull=True,
        ).update(revoked_at=now, updated_at=now)
        token = secrets.token_urlsafe(32)
        link = InfluencerLink.objects.create(
            influencer=influencer,
            purpose=purpose,
            token_hash=_hash(token),
            expires_at=now + timedelta(days=link_days(purpose)),
            agreement=agreement,
            created_by=actor,
        )
        return token, link

    @staticmethod
    def revoke_all(influencer, purpose=None):
        now = timezone.now()
        qs = InfluencerLink.objects.filter(influencer=influencer, used_at__isnull=True, revoked_at__isnull=True)
        if purpose:
            qs = qs.filter(purpose=purpose)
        qs.update(revoked_at=now, updated_at=now)

    @staticmethod
    def resolve(token, purpose):
        if not token or len(token) > 200:
            raise LinkError("invalid")
        link = (
            InfluencerLink.objects.select_related("influencer", "agreement")
            .filter(token_hash=_hash(token), purpose=purpose)
            .first()
        )
        if link is None:
            raise LinkError("invalid")
        if link.used_at is not None:
            raise LinkError("used")
        if link.revoked_at is not None:
            raise LinkError("revoked")
        if link.expires_at <= timezone.now():
            raise LinkError("expired")
        return link


# --- agreement document --------------------------------------------------------

def _agreement_reference():
    for _ in range(20):
        ref = f"ML-INF-{timezone.now().year}-{secrets.token_hex(3).upper()}"
        if not InfluencerAgreement.objects.filter(reference=ref).exists():
            return ref
    raise RuntimeError("Could not allocate an agreement reference")


def build_terms(influencer, profile, reference, issued_at):
    approved_at = max(d for d in (profile.identity_reviewed_at, profile.bank_reviewed_at) if d)
    return {
        "reference": reference,
        "version": AGREEMENT_VERSION,
        "issued_at": _stamp(issued_at),
        "full_legal_name": profile.full_legal_name,
        "country_of_residence": profile.country_of_residence,
        "nationality": profile.nationality,
        "email": influencer.email,
        "phone": profile.phone,
        "id_document_type": profile.get_id_document_type_display(),
        "verification_status": f"Approved ({_long_date(profile.identity_reviewed_at)})",
        "details_approved_at": _stamp(approved_at),
        "referral_code": influencer.code,
        "referral_link": influencer.referral_url,
        # v1.1: a rate per customer type; None = not covered.
        "b2b_commission_rate": _optional_rate(influencer.b2b_commission_rate),
        "b2c_commission_rate": _optional_rate(influencer.b2c_commission_rate),
        "coverage": influencer.coverage,
        "commission_rates": influencer.rates_display,
    }


def render_agreement_html(agreement, *, pdf=False):
    from api.payments.invoice_services import _logo_data_uri

    t = agreement.terms
    company_done = agreement.company_signed_at is not None
    influencer_done = agreement.influencer_signed_at is not None
    company_account = ""
    if agreement.company_signed_by_id:
        company_account = agreement.company_signed_by.email
    context = {
        "t": t,
        "pdf": pdf,
        "logo_data_uri": _logo_data_uri() if pdf else None,
        "is_draft": not (company_done and influencer_done),
        "effective_date": _long_date(agreement.company_signed_at) if company_done and influencer_done else None,
        "influencer_signature": (
            f"Signed electronically by {agreement.influencer_signature_name} on {_stamp(agreement.influencer_signed_at)}"
            if influencer_done else None
        ),
        "influencer_date": _long_date(agreement.influencer_signed_at) if influencer_done else None,
        "company_representative": agreement.company_representative_name or None,
        "company_position": agreement.company_representative_position or None,
        "company_acceptance": (
            f"Accepted electronically by {agreement.company_representative_name} on {_stamp(agreement.company_signed_at)}"
            if company_done else None
        ),
        "company_date": _long_date(agreement.company_signed_at) if company_done else None,
        "show_record": pdf and company_done and influencer_done,
        "record": {
            "draft_sha256": agreement.draft_pdf_sha256,
            "influencer_name": agreement.influencer_signature_name,
            "influencer_at": _stamp(agreement.influencer_signed_at),
            "influencer_ip": agreement.influencer_ip,
            "influencer_agent": (agreement.influencer_user_agent or "")[:300],
            "company_name": agreement.company_representative_name,
            "company_position": agreement.company_representative_position,
            "company_account": company_account,
            "company_at": _stamp(agreement.company_signed_at),
            "company_ip": agreement.company_ip,
        },
    }
    return render_to_string("referrals/influencer_agreement.html", context)


def render_agreement_pdf(agreement):
    from weasyprint import HTML

    return HTML(string=render_agreement_html(agreement, pdf=True)).write_pdf()


def agreement_pdf_bytes(agreement):
    """The fully signed PDF once completed, otherwise the review copy."""
    field = agreement.signed_pdf if agreement.signed_pdf else agreement.draft_pdf
    return read_decrypted(field)


def render_rate_amendment_pdf(amendment):
    from weasyprint import HTML

    from api.payments.invoice_services import _logo_data_uri

    html = render_to_string("referrals/rate_amendment.html", {
        "t": amendment.terms, "pdf": True, "logo_data_uri": _logo_data_uri(),
    })
    return HTML(string=html).write_pdf()


def issue_rate_amendment(influencer, old_b2b, old_b2c, *, actor=None):
    """Records a rate change for a live influencer as a numbered amendment to
    their signed agreement, with its own PDF (stored encrypted, like the
    agreement). Returns (amendment, pdf_bytes)."""
    now = timezone.now()
    agreement = (
        influencer.agreements.filter(status=InfluencerAgreement.COMPLETED).order_by("-company_signed_at").first()
    )
    sequence = influencer.rate_amendments.count() + 1
    base = agreement.reference if agreement else f"ML-INF-{influencer.code}"
    reference = f"{base}-AM{sequence:02d}"
    while CommissionRateAmendment.objects.filter(reference=reference).exists():
        sequence += 1
        reference = f"{base}-AM{sequence:02d}"
    new_b2b, new_b2c = influencer.b2b_commission_rate, influencer.b2c_commission_rate
    profile = InfluencerProfile.objects.filter(influencer=influencer).first()
    terms = {
        "reference": reference,
        "sequence": sequence,
        "issued_at": _stamp(now),
        "effective_at": _stamp(now),
        "agreement_reference": agreement.reference if agreement else None,
        "agreement_version": agreement.version if agreement else None,
        "agreement_signed_on": _long_date(agreement.company_signed_at) if agreement and agreement.company_signed_at else None,
        "influencer_name": (profile.full_legal_name if profile else "") or influencer.name,
        "referral_code": influencer.code,
        "old_b2b": _optional_rate(old_b2b),
        "old_b2c": _optional_rate(old_b2c),
        "new_b2b": _optional_rate(new_b2b),
        "new_b2c": _optional_rate(new_b2c),
        "old_rates": rates_display(old_b2b, old_b2c),
        "new_rates": rates_display(new_b2b, new_b2c),
        "type_removed": (old_b2b is not None and new_b2b is None) or (old_b2c is not None and new_b2c is None),
    }
    amendment = CommissionRateAmendment(
        influencer=influencer, agreement=agreement, reference=reference, sequence=sequence,
        old_b2b_commission_rate=old_b2b, old_b2c_commission_rate=old_b2c,
        new_b2b_commission_rate=new_b2b, new_b2c_commission_rate=new_b2c,
        effective_at=now, changed_by=actor, terms=terms,
    )
    pdf = render_rate_amendment_pdf(amendment)
    amendment.pdf_sha256 = sha256_hex(pdf)
    save_encrypted(amendment.pdf, f"{reference}.pdf.bin", pdf)
    amendment.save()
    return amendment, pdf


def referral_qr_png(influencer):
    import qrcode

    img = qrcode.make(influencer.referral_url, box_size=12, border=3)
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


# --- the workflow ----------------------------------------------------------------

def _normalise_name(value):
    return re.sub(r"\s+", " ", (value or "").strip()).casefold()


class OnboardingService:
    # 1. Invitation -------------------------------------------------------------
    @classmethod
    def invite(cls, influencer, *, actor, request=None, resend=False):
        if influencer.onboarding_status not in (Influencer.INVITED, Influencer.CHANGES_REQUESTED):
            raise OnboardingError("A registration link can only be sent before the details are submitted, or when changes were requested.")
        with transaction.atomic():
            token, link = LinkService.issue(influencer, InfluencerLink.REGISTER, actor=actor)
            _audit(
                influencer, AuditLogAction.INFLUENCER_INVITED,
                f"Registration link {'re-sent' if resend else 'sent'} to {influencer.email} ({influencer.code}, {influencer.rates_display})",
                actor=actor, request=request,
                data={"email": influencer.email, "expires_at": link.expires_at.isoformat(), "resend": resend},
            )
        cls._email_registration_link(influencer, token, link)
        return link

    @classmethod
    def _email_registration_link(cls, influencer, token, link):
        url = _frontend(f"/influencer/register?token={token}")
        expires = _long_date(link.expires_at)
        if influencer.onboarding_status == Influencer.CHANGES_REQUESTED:
            profile = influencer.profile
            notes = []
            if profile.identity_status == InfluencerProfile.SECTION_CHANGES:
                notes.append(f"Identity details: {profile.identity_note or 'please review and resubmit.'}")
            if profile.bank_status == InfluencerProfile.SECTION_CHANGES:
                notes.append(f"Bank details: {profile.bank_note or 'please review and resubmit.'}")
            subject = "Please update your MeritLense Influencer / Referral Partner registration"
            intro = "We have reviewed your registration. Before we can continue, please update the following:"
            blocks = [("p", intro), ("list", notes), ("button", ("Update my details", url)),
                      ("p", f"This link is personal to you and expires on {expires}. Do not forward it.")]
            text = "\n".join([intro, *notes, "", url, "", f"This link is personal to you and expires on {expires}."])
        else:
            subject = "Your MeritLense Influencer / Referral Partner registration"
            intro = (
                f"MeritLense has invited you to join its referral programme. You will earn a commission of "
                f"{commission_terms_text(influencer.b2b_commission_rate, influencer.b2c_commission_rate)} on the "
                f"first qualifying purchase of each customer you refer (the amount paid after any discount, excluding VAT)."
            )
            steps = [
                "Complete the registration form: your identity details, a clear copy of your passport or identity document, and your bank details.",
                "We review your details. Once they are approved, we email you the Influencer Referral & Commission Agreement to sign electronically.",
                "After both parties have signed, your personal referral link and QR code are activated and sent to you.",
            ]
            blocks = [("p", intro), ("list", steps), ("button", ("Complete my registration", url)),
                      ("p", f"This link is personal to you and expires on {expires}. Do not forward it. "
                            f"If it expires, reply to this email and we will send a new one.")]
            text = "\n".join([intro, "", *steps, "", url, "", f"This link is personal to you and expires on {expires}."])
        _send_on_commit(influencer, subject, blocks, text)

    # 2. Submission ---------------------------------------------------------------
    @classmethod
    def editable_sections(cls, influencer):
        profile = getattr(influencer, "profile", None)
        if influencer.onboarding_status == Influencer.INVITED or profile is None:
            return {IDENTITY: True, BANK: True}
        if influencer.onboarding_status == Influencer.CHANGES_REQUESTED:
            return {
                IDENTITY: profile.identity_status == InfluencerProfile.SECTION_CHANGES,
                BANK: profile.bank_status == InfluencerProfile.SECTION_CHANGES,
            }
        return {IDENTITY: False, BANK: False}

    @classmethod
    def submit(cls, link, data, document, *, request=None):
        """`data` is validated by RegistrationSubmitSerializer. `document`
        is (bytes, filename, content_type) or None."""
        influencer = link.influencer
        editable = cls.editable_sections(influencer)
        if not any(editable.values()):
            raise OnboardingError("These details have already been submitted.")
        profile = getattr(influencer, "profile", None)
        first = profile is None
        if first:
            profile = InfluencerProfile(influencer=influencer)
        if editable[IDENTITY] and document is None and (first or not profile.id_document):
            raise OnboardingError("Please upload a copy of your passport or identity document.")

        now = timezone.now()
        with transaction.atomic():
            changed = []
            if editable[IDENTITY]:
                for field in ("full_legal_name", "nationality", "country_of_residence", "phone", "id_document_type"):
                    setattr(profile, field, data[field])
                profile.email = influencer.email
                if document is not None:
                    content, name, content_type = document
                    if profile.id_document:
                        profile.id_document.delete(save=False)
                    save_encrypted(profile.id_document, "identity.bin", content)
                    profile.id_document_name = name[:255]
                    profile.id_document_content_type = content_type
                    profile.id_document_size = len(content)
                    profile.id_document_sha256 = sha256_hex(content)
                profile.identity_status = InfluencerProfile.SECTION_PENDING
                profile.identity_note = ""
                changed.append(IDENTITY)
            if editable[BANK]:
                profile.bank_account_holder = data["bank_account_holder"]
                profile.bank_name = data["bank_name"]
                profile.bank_country = data["bank_country"]
                profile.iban_encrypted = encrypt_text(data["iban"])
                profile.swift_bic = data.get("swift_bic", "")
                profile.payment_details_encrypted = encrypt_text(data.get("payment_details", ""))
                profile.bank_status = InfluencerProfile.SECTION_PENDING
                profile.bank_note = ""
                changed.append(BANK)
            profile.submitted_at = now
            profile.submission_count += 1
            profile.submitted_ip = get_client_ip(request) if request is not None else None
            profile.save()

            influencer.phone = profile.phone
            influencer.onboarding_status = Influencer.PENDING_REVIEW
            influencer.save(update_fields=["phone", "onboarding_status", "updated_at"])
            link.used_at = now
            link.save(update_fields=["used_at", "updated_at"])
            _audit(
                influencer, AuditLogAction.INFLUENCER_DETAILS_SUBMITTED,
                f"Onboarding details {'submitted' if first else 'resubmitted'} by {influencer.name} ({', '.join(changed)})",
                request=request,
                data={"sections": changed, "submission": profile.submission_count,
                      "id_document_sha256": profile.id_document_sha256 if IDENTITY in changed else None},
            )
        _notify_admins(
            f"Influencer details to review: {influencer.name}",
            f"{influencer.name} ({influencer.email}) has {'submitted' if first else 'resubmitted'} their "
            f"{' and '.join('identity' if s == IDENTITY else 'bank' for s in changed)} details.\n\n"
            f"Review them in Admin Panel > Influencers. The agreement is generated once both the identity and the bank "
            f"details are approved.",
        )
        return profile

    # 3. Review ---------------------------------------------------------------------
    @classmethod
    def review(cls, influencer, *, section, decision, note, actor, request=None):
        if influencer.onboarding_status != Influencer.PENDING_REVIEW:
            raise OnboardingError("There are no submitted details waiting for review.")
        profile = influencer.profile
        if decision in (CHANGES, REJECT) and not (note or "").strip():
            raise OnboardingError("Add a message for the influencer explaining what is needed or why.")
        status = {
            APPROVE: InfluencerProfile.SECTION_APPROVED,
            CHANGES: InfluencerProfile.SECTION_CHANGES,
            REJECT: InfluencerProfile.SECTION_REJECTED,
        }[decision]
        now = timezone.now()
        with transaction.atomic():
            setattr(profile, f"{section}_status", status)
            setattr(profile, f"{section}_note", (note or "").strip() if decision != APPROVE else "")
            setattr(profile, f"{section}_reviewed_at", now)
            setattr(profile, f"{section}_reviewed_by", actor)
            profile.save()
            label = dict(InfluencerProfile.SECTION_CHOICES)[status].lower()
            _audit(
                influencer, AuditLogAction.INFLUENCER_DETAILS_REVIEWED,
                f"{'Identity' if section == IDENTITY else 'Bank'} details {label}: {influencer.name}",
                actor=actor, request=request,
                data={"section": section, "decision": decision, "note": note or ""},
            )
            cls._after_review(influencer, profile, actor=actor, request=request)
        return influencer

    @classmethod
    def _after_review(cls, influencer, profile, *, actor, request):
        statuses = (profile.identity_status, profile.bank_status)
        if InfluencerProfile.SECTION_REJECTED in statuses:
            influencer.onboarding_status = Influencer.REJECTED
            influencer.is_active = False
            influencer.save(update_fields=["onboarding_status", "is_active", "updated_at"])
            LinkService.revoke_all(influencer)
            reasons = [n for n in (profile.identity_note, profile.bank_note) if n]
            intro = "Thank you for your interest in the MeritLense referral programme. We are unable to approve your registration."
            blocks = [("p", intro)] + ([("details", [("Reason", " ".join(reasons))])] if reasons else []) + [
                ("p", "If you have any questions, reply to this email.")]
            _send_on_commit(influencer, "Your MeritLense Influencer / Referral Partner registration", blocks,
                            "\n\n".join([intro, *reasons]))
            return
        if InfluencerProfile.SECTION_PENDING in statuses:
            return  # wait for the other section's decision
        if InfluencerProfile.SECTION_CHANGES in statuses:
            influencer.onboarding_status = Influencer.CHANGES_REQUESTED
            influencer.save(update_fields=["onboarding_status", "updated_at"])
            token, link = LinkService.issue(influencer, InfluencerLink.REGISTER, actor=actor)
            cls._email_registration_link(influencer, token, link)
            return
        # Both approved.
        cls.issue_agreement(influencer, actor=actor, request=request)

    # 4. Agreement --------------------------------------------------------------------
    @classmethod
    def issue_agreement(cls, influencer, *, actor, request=None, reason=""):
        profile = influencer.profile
        if not (profile.identity_status == profile.bank_status == InfluencerProfile.SECTION_APPROVED):
            raise OnboardingError("The identity and bank details must both be approved first.")
        now = timezone.now()
        with transaction.atomic():
            for open_agreement in influencer.agreements.filter(
                status__in=[InfluencerAgreement.AWAITING_INFLUENCER, InfluencerAgreement.AWAITING_COMPANY]
            ):
                open_agreement.status = InfluencerAgreement.SUPERSEDED
                open_agreement.superseded_reason = reason or "Replaced by a newer agreement."
                open_agreement.save(update_fields=["status", "superseded_reason", "updated_at"])
            LinkService.revoke_all(influencer, InfluencerLink.SIGN)

            reference = _agreement_reference()
            agreement = InfluencerAgreement(
                influencer=influencer,
                reference=reference,
                version=AGREEMENT_VERSION,
                terms=build_terms(influencer, profile, reference, now),
                b2b_commission_rate=influencer.b2b_commission_rate,
                b2c_commission_rate=influencer.b2c_commission_rate,
            )
            pdf = render_agreement_pdf(agreement)
            agreement.draft_pdf_sha256 = sha256_hex(pdf)
            save_encrypted(agreement.draft_pdf, f"{reference}-for-signature.pdf.bin", pdf)
            agreement.save()

            influencer.onboarding_status = Influencer.AWAITING_INFLUENCER_SIGNATURE
            influencer.save(update_fields=["onboarding_status", "updated_at"])
            token, link = LinkService.issue(influencer, InfluencerLink.SIGN, actor=actor, agreement=agreement)
            _audit(
                influencer, AuditLogAction.INFLUENCER_AGREEMENT_ISSUED,
                f"Agreement {reference} generated and sent for signature ({agreement_rates(agreement)})"
                + (f" - {reason}" if reason else ""),
                actor=actor, request=request,
                data={"reference": reference, "version": AGREEMENT_VERSION,
                      "b2b_commission_rate": agreement.terms.get("b2b_commission_rate"),
                      "b2c_commission_rate": agreement.terms.get("b2c_commission_rate"),
                      "sha256": agreement.draft_pdf_sha256, "reason": reason},
            )
        cls._email_signing_link(influencer, agreement, token, link, reason=reason)
        return agreement

    @classmethod
    def _email_signing_link(cls, influencer, agreement, token, link, reason=""):
        url = _frontend(f"/influencer/sign?token={token}")
        expires = _long_date(link.expires_at)
        intro = (
            "Your details have been approved. Please review and sign your Influencer Referral & Commission Agreement."
            if not reason else
            "We have issued an updated Influencer Referral & Commission Agreement. It replaces the one sent earlier, "
            "which can no longer be signed. Please review and sign the new version."
        )
        rows = [("Agreement reference", agreement.reference), ("Commission rates", agreement_rates(agreement))]
        if reason:
            rows.append(("What changed", reason))
        blocks = [("p", intro), ("details", rows), ("button", ("Review and sign", url)),
                  ("p", f"This signing link is personal to you and expires on {expires}. After you sign, MeritLense "
                        f"countersigns and you receive the completed agreement and your referral link by email.")]
        text = "\n".join([intro, "", f"Agreement reference: {agreement.reference}", url, "",
                          f"This signing link expires on {expires}."])
        _send_on_commit(influencer, "Please sign your MeritLense referral agreement", blocks, text)

    @classmethod
    def resend_signing_link(cls, influencer, *, actor, request=None):
        agreement = influencer.agreements.filter(status=InfluencerAgreement.AWAITING_INFLUENCER).first()
        if agreement is None or influencer.onboarding_status != Influencer.AWAITING_INFLUENCER_SIGNATURE:
            raise OnboardingError("No agreement is waiting for the influencer's signature.")
        with transaction.atomic():
            token, link = LinkService.issue(influencer, InfluencerLink.SIGN, actor=actor, agreement=agreement)
            _audit(influencer, AuditLogAction.INFLUENCER_AGREEMENT_ISSUED,
                   f"Signing link for {agreement.reference} re-sent to {influencer.email}",
                   actor=actor, request=request, data={"reference": agreement.reference, "resend": True})
        cls._email_signing_link(influencer, agreement, token, link)
        return link

    @classmethod
    def rates_changed(cls, influencer, old_b2b, old_b2c, *, actor, request=None):
        """A change of the B2B and/or B2C rate. An agreement out for
        signature states the old rates: it is replaced. An influencer whose
        link is already live is told the new rates; they apply to purchases
        from now on - commission already earned keeps its rate."""
        change = (f"Commission rates changed from {rates_display(old_b2b, old_b2c)} "
                  f"to {influencer.rates_display}.")
        if influencer.onboarding_status in (Influencer.AWAITING_INFLUENCER_SIGNATURE, Influencer.AWAITING_COMPANY_SIGNATURE):
            cls.issue_agreement(influencer, actor=actor, request=request, reason=change)
        elif influencer.is_activated:
            amendment, pdf = issue_rate_amendment(influencer, old_b2b, old_b2c, actor=actor)
            _audit(influencer, AuditLogAction.INFLUENCER_SAVED,
                   f"{change} Recorded as amendment {amendment.reference}"
                   + (f" to agreement {amendment.agreement.reference}." if amendment.agreement_id else "."),
                   actor=actor, request=request,
                   data={"from": {"b2b": _optional_rate(old_b2b), "b2c": _optional_rate(old_b2c)},
                         "to": {"b2b": _optional_rate(influencer.b2b_commission_rate),
                                "b2c": _optional_rate(influencer.b2c_commission_rate)},
                         "amendment": amendment.reference,
                         "agreement": amendment.agreement.reference if amendment.agreement_id else None,
                         "sha256": amendment.pdf_sha256})
            intro = ("Your commission rates under the MeritLense Influencer Referral & Commission Agreement have been "
                     "updated. The attached amendment forms part of your agreement.")
            rows = [("Amendment reference", amendment.reference),
                    ("Previous rates", rates_display(old_b2b, old_b2c)),
                    ("New rates", influencer.rates_display),
                    ("Applies to", f"first purchases made from {amendment.terms['effective_at']} onwards")]
            if amendment.agreement_id:
                rows.insert(1, ("Amends agreement", amendment.agreement.reference))
            blocks = [("p", intro), ("details", rows),
                      ("p", "Commission already earned keeps the rate that applied when the purchase was made. "
                            "Please keep the attached amendment with your agreement.")]
            text = "\n".join([intro, "", *(f"{k}: {v}" for k, v in rows)])
            attachments = [(f"MeritLense-rate-amendment-{amendment.reference}.pdf", pdf, "application/pdf")]
            _send_on_commit(influencer, "Your MeritLense commission rates have changed", blocks, text,
                            attachments=attachments)

    # 5. Signatures ------------------------------------------------------------------
    @classmethod
    def sign(cls, link, *, signature_name, request=None):
        agreement = link.agreement
        influencer = link.influencer
        if agreement is None or agreement.status != InfluencerAgreement.AWAITING_INFLUENCER:
            raise LinkError("revoked")
        expected = agreement.terms.get("full_legal_name", "")
        if _normalise_name(signature_name) != _normalise_name(expected):
            raise OnboardingError("Type your full legal name exactly as it appears in the agreement.")
        now = timezone.now()
        with transaction.atomic():
            agreement.influencer_signature_name = re.sub(r"\s+", " ", signature_name.strip())
            agreement.influencer_signed_at = now
            agreement.influencer_ip = get_client_ip(request) if request is not None else None
            agreement.influencer_user_agent = (request.META.get("HTTP_USER_AGENT", "") if request is not None else "")[:500]
            agreement.status = InfluencerAgreement.AWAITING_COMPANY
            agreement.save()
            link.used_at = now
            link.save(update_fields=["used_at", "updated_at"])
            influencer.onboarding_status = Influencer.AWAITING_COMPANY_SIGNATURE
            influencer.save(update_fields=["onboarding_status", "updated_at"])
            _audit(
                influencer, AuditLogAction.INFLUENCER_AGREEMENT_SIGNED,
                f"Agreement {agreement.reference} signed by the influencer ({agreement.influencer_signature_name})",
                request=request,
                data={"reference": agreement.reference, "party": "influencer", "ip": agreement.influencer_ip,
                      "document_sha256": agreement.draft_pdf_sha256},
            )
        _notify_admins(
            f"Agreement to countersign: {influencer.name}",
            f"{influencer.name} has signed agreement {agreement.reference} ({agreement_rates(agreement)}).\n\n"
            f"Accept it for MeritLense OÜ in Admin Panel > Influencers. The referral link is activated as soon as "
            f"MeritLense has signed.",
        )
        intro = (f"Thank you - we have received your signature on agreement {agreement.reference}. MeritLense will now "
                 f"countersign it. You will then receive the completed agreement and your referral link and QR code.")
        _send_on_commit(influencer, "We have received your signed agreement", [("p", intro)], intro)
        return agreement

    @classmethod
    def countersign(cls, agreement, *, representative_name, position, actor, request=None):
        influencer = agreement.influencer
        if agreement.status != InfluencerAgreement.AWAITING_COMPANY:
            raise OnboardingError("This agreement is not waiting for MeritLense's signature.")
        profile = influencer.profile
        now = timezone.now()
        with transaction.atomic():
            agreement.company_representative_name = representative_name.strip()
            agreement.company_representative_position = position.strip()
            agreement.company_signed_by = actor
            agreement.company_signed_at = now
            agreement.company_ip = get_client_ip(request) if request is not None else None
            agreement.status = InfluencerAgreement.COMPLETED
            pdf = render_agreement_pdf(agreement)
            agreement.signed_pdf_sha256 = sha256_hex(pdf)
            save_encrypted(agreement.signed_pdf, f"{agreement.reference}-signed.pdf.bin", pdf)
            agreement.save()
            _audit(
                influencer, AuditLogAction.INFLUENCER_AGREEMENT_SIGNED,
                f"Agreement {agreement.reference} accepted for MeritLense OÜ by {agreement.company_representative_name} "
                f"({agreement.company_representative_position})",
                actor=actor, request=request,
                data={"reference": agreement.reference, "party": "company", "sha256": agreement.signed_pdf_sha256},
            )
            cls._activate(influencer, profile, agreement, actor=actor, request=request, pdf=pdf)
        return agreement

    # 6. Activation --------------------------------------------------------------------
    @classmethod
    def _activate(cls, influencer, profile, agreement, *, actor, request, pdf):
        checks = {
            "identity approved": profile.identity_status == InfluencerProfile.SECTION_APPROVED,
            "bank details approved": profile.bank_status == InfluencerProfile.SECTION_APPROVED,
            "signed by the influencer": agreement.influencer_signed_at is not None,
            "signed by MeritLense": agreement.company_signed_at is not None,
        }
        missing = [name for name, ok in checks.items() if not ok]
        if missing:
            raise OnboardingError(f"The referral link cannot be activated yet: not {', '.join(missing)}.")
        influencer.onboarding_status = Influencer.ACTIVE
        influencer.is_active = True
        influencer.activated_at = timezone.now()
        influencer.save(update_fields=["onboarding_status", "is_active", "activated_at", "updated_at"])
        _audit(
            influencer, AuditLogAction.INFLUENCER_ACTIVATED,
            f"Referral link activated: {influencer.referral_url}",
            actor=actor, request=request, data={"code": influencer.code, "agreement": agreement.reference},
        )
        intro = ("Your Influencer Referral & Commission Agreement has been signed by both parties, and your referral "
                 "link is now active.")
        rows = [("Referral link", influencer.referral_url), ("Referral code", influencer.code),
                ("Commission rates", f"{agreement_rates(agreement)} of each referred customer's first purchase"),
                ("Agreement reference", agreement.reference)]
        blocks = [("p", intro), ("details", rows),
                  ("p", "Your QR code and the completed agreement (PDF) are attached. Please keep a copy of the agreement "
                        "for your records.")]
        text = "\n".join([intro, "", *(f"{k}: {v}" for k, v in rows)])
        attachments = [
            (f"MeritLense-agreement-{agreement.reference}.pdf", pdf, "application/pdf"),
            (f"meritlense-referral-{influencer.code}.png", referral_qr_png(influencer), "image/png"),
        ]
        _send_on_commit(influencer, "Your MeritLense referral link is active", blocks, text, attachments=attachments)
