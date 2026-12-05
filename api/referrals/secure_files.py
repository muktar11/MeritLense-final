"""Encrypted, private storage for influencer onboarding data.

Identity documents, bank details and agreement PDFs must never be served by
the web server the way /media/ files are. They are written:

- outside MEDIA_ROOT (PRIVATE_MEDIA_ROOT, default <BASE_DIR>/private_media),
  so no URL maps to them - they are only returned by SuperAdmin endpoints;
- encrypted with Fernet (AES-128-CBC + HMAC-SHA256), so a copied file or a
  database dump does not expose them on its own.

Key: REFERRAL_DATA_ENCRYPTION_KEY (a Fernet key) when set; otherwise one is
derived from SECRET_KEY. Data written with the derived key stays readable
after REFERRAL_DATA_ENCRYPTION_KEY is introduced (MultiFernet tries both),
so the key can be moved out of SECRET_KEY later without a migration. If
SECRET_KEY itself is ever rotated while it is the only key, these files and
fields become unreadable - set REFERRAL_DATA_ENCRYPTION_KEY first.
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage


def private_storage():
    """Callable storage (re-evaluated per access) so tests can point
    PRIVATE_MEDIA_ROOT at a temporary folder with override_settings."""
    root = getattr(settings, "PRIVATE_MEDIA_ROOT", None) or (settings.BASE_DIR / "private_media")
    return FileSystemStorage(location=root, base_url=None, file_permissions_mode=0o600, directory_permissions_mode=0o700)


def _derived_key():
    digest = hashlib.sha256(f"meritlense-referral-data:{settings.SECRET_KEY}".encode()).digest()
    return base64.urlsafe_b64encode(digest)


def _cipher():
    keys = []
    configured = (getattr(settings, "REFERRAL_DATA_ENCRYPTION_KEY", "") or "").strip()
    if configured:
        keys.append(Fernet(configured.encode()))
    keys.append(Fernet(_derived_key()))
    return MultiFernet(keys)


def encrypt_bytes(data: bytes) -> bytes:
    return _cipher().encrypt(data)


def decrypt_bytes(token: bytes) -> bytes:
    return _cipher().decrypt(token)


def encrypt_text(value: str) -> str:
    if not value:
        return ""
    return _cipher().encrypt(value.encode()).decode()


def decrypt_text(value: str) -> str:
    if not value:
        return ""
    try:
        return _cipher().decrypt(value.encode()).decode()
    except InvalidToken:
        return ""


def save_encrypted(field, name: str, data: bytes):
    """Encrypt `data` and store it in a FileField that uses private_storage."""
    field.save(name, ContentFile(encrypt_bytes(data)), save=False)


def read_decrypted(field) -> bytes:
    field.open("rb")
    try:
        return decrypt_bytes(field.read())
    finally:
        field.close()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def mask_iban(iban: str) -> str:
    iban = (iban or "").replace(" ", "")
    if len(iban) <= 8:
        return "•" * len(iban)
    return f"{iban[:4]} •••• •••• {iban[-4:]}"
