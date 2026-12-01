"""
backend/field_crypto.py - encryption of personal data stored in MariaDB ("PII encryption at rest").

Encrypted fields (see README "Encryption of personal data"):
    suppliers.tin     the supplier's Tax Identification Number
    users.email       staff e-mail addresses   (plus users.email_hash, a keyed hash used to find / compare e-mails)

How it works
  * Fernet (AES-128-CBC + HMAC-SHA256, from the `cryptography` package). Each value gets its own random IV, so the
    same TIN is stored as a different token every time. Stored form:  enc:v1:<token>
  * The key is NOT in the database. Set the environment variable BAC_FIELD_KEY (preferred) or FIELD_ENCRYPTION_KEY in
    backend/config.py. Create a key once with:   python backend\\field_crypto.py genkey
    KEEP A COPY OF THE KEY OFF THE SERVER. Without it the encrypted fields cannot be read, and backups of the database
    are useless for those fields.
  * No key configured = encryption is OFF: values are stored and shown as plain text (the system still works).
  * Reading is always tolerant: a value that does not start with "enc:v1:" is plain text (rows saved before encryption
    was switched on). `python backend\\migrate_round5.py` encrypts the existing rows.
  * Uniqueness / lookup of e-mails: blind_index() = HMAC-SHA256 of the lower-cased e-mail with a key derived from the
    field key. It reveals nothing without the key and is stable, so "is this e-mail already used?" still works.
"""

import base64
import hashlib
import hmac
import os
import sys

PREFIX = "enc:v1:"
UNREADABLE = "(cannot be decrypted - check BAC_FIELD_KEY)"

_cache = {"key": None, "fernet": None}


class FieldCryptoError(Exception):
    pass


def _configured_key():
    key = os.environ.get("BAC_FIELD_KEY", "").strip()
    if not key:
        try:
            import config
            key = str(getattr(config, "FIELD_ENCRYPTION_KEY", "") or "").strip()
        except Exception:
            key = ""
    return key


def _fernet():
    key = _configured_key()
    if not key:
        return None
    if _cache["key"] == key and _cache["fernet"] is not None:
        return _cache["fernet"]
    try:
        from cryptography.fernet import Fernet
    except ImportError as exc:
        raise FieldCryptoError("A field-encryption key is set but the 'cryptography' package is not installed. "
                               "Run: pip install -r requirements.txt") from exc
    try:
        f = Fernet(key.encode())
    except Exception as exc:
        raise FieldCryptoError("BAC_FIELD_KEY is not a valid key. Create one with: "
                               "python backend\\field_crypto.py genkey") from exc
    _cache.update(key=key, fernet=f)
    return f


def enabled():
    """True when a key is configured (new and updated values are then stored encrypted)."""
    return bool(_configured_key())


def is_encrypted(value):
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt(value):
    """Plain text -> stored form. None / '' stay as they are; an already-encrypted value is returned unchanged;
    with no key configured the plain text is returned (encryption OFF)."""
    if value is None or value == "":
        return value
    value = str(value)
    if is_encrypted(value):
        return value
    f = _fernet()
    if f is None:
        return value
    return PREFIX + f.encrypt(value.encode("utf-8")).decode("ascii")


def decrypt(value):
    """Stored form -> plain text. Plain (legacy) values pass through. Raises FieldCryptoError on a wrong key."""
    if value is None or not is_encrypted(value):
        return value
    f = _fernet()
    if f is None:
        raise FieldCryptoError("This value is encrypted but no key is configured (BAC_FIELD_KEY).")
    try:
        return f.decrypt(value[len(PREFIX):].encode("ascii")).decode("utf-8")
    except Exception as exc:
        raise FieldCryptoError("Could not decrypt a stored value: wrong key or damaged data.") from exc


def safe_decrypt(value):
    """decrypt() for display: never raises (a wrong key shows UNREADABLE instead of breaking the page)."""
    try:
        return decrypt(value)
    except FieldCryptoError:
        return UNREADABLE


def blind_index(value):
    """Keyed hash (hex) for equality lookups of an encrypted field, or None when encryption is OFF."""
    key = _configured_key()
    if not key or value is None:
        return None
    derived = hashlib.sha256(b"bac-blind-index|" + key.encode()).digest()
    return hmac.new(derived, str(value).strip().lower().encode("utf-8"), hashlib.sha256).hexdigest()


def mask_tin(tin):
    """123-456-789-000 -> ***-***-789-000 (what BAC Members and the lists show)."""
    if not tin:
        return tin
    parts = str(tin).split("-")
    if len(parts) >= 3:
        return "-".join(["***"] * (len(parts) - 2) + parts[-2:])
    return "***" + str(tin)[-3:]


def generate_key():
    from cryptography.fernet import Fernet
    return Fernet.generate_key().decode("ascii")


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "genkey":
        print(generate_key())
        print("\nSave it ONCE as the BAC_FIELD_KEY environment variable on the server and keep a copy off the server.\n"
              "Then run: python backend\\migrate_round5.py   (encrypts the rows that already exist).", file=sys.stderr)
    else:
        print("usage: python backend\\field_crypto.py genkey")
