"""Encrypted-by-default storage for user-supplied (BYOK) Gemini API keys.

Security properties
-------------------
* **AES-256-GCM** authenticated encryption with a fresh 96-bit nonce per save.
* The Additional Authenticated Data (AAD) binds every ciphertext to the user's
  anonymous subject hash, so a database attacker cannot move one user's
  encrypted key onto another account and have it decrypt.
* The master key lives only in ``BYOK_MASTER_KEY`` (environment/secret
  manager), never in MongoDB and never in a log line.
* Stored documents contain only ciphertext, tag, nonce, key id, a 4-character
  display hint and an HMAC fingerprint - never the plaintext key.
* **Key rotation** is supported: set the old key as
  ``BYOK_MASTER_KEY_PREVIOUS`` (comma-separated for multiple generations) and
  the store transparently decrypts old envelopes and re-encrypts them with the
  current key after successful use.
* Documents expire via ``BYOK_KEY_TTL_DAYS`` and a MongoDB TTL index; users can
  delete their stored key at any time through the API.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from config import Settings
from security import compute_fingerprint, key_hint, redact_secrets, utcnow

logger = logging.getLogger(__name__)

BYOK_COLLECTION = "byok_keys"
ALGORITHM = "AES-256-GCM"
KEY_BYTES = 32
NONCE_BYTES = 12
TAG_BYTES = 16


class KeyCipherError(RuntimeError):
    """Raised when an encrypted key cannot be decrypted or authenticated."""


class ByokStorageDisabled(RuntimeError):
    """Server-side key storage is disabled because no master key is configured."""


class ByokStorageUnavailable(RuntimeError):
    """MongoDB is currently unreachable."""


@dataclass(frozen=True, slots=True)
class StoredKeyInfo:
    stored: bool
    hint: Optional[str] = None
    model: Optional[str] = None
    updated_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None


@dataclass(frozen=True, slots=True)
class DecryptedKey:
    secret: str
    model: Optional[str]
    needs_rekey: bool


def decode_master_key(raw: str) -> bytes:
    """Decode a 32-byte master key from base64, base64url, hex or raw text."""
    value = (raw or "").strip()
    if not value:
        raise KeyCipherError("BYOK_MASTER_KEY is empty.")

    padded = value + "=" * (-len(value) % 4)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            decoded = decoder(padded.encode("ascii"))
        except (binascii.Error, ValueError, UnicodeEncodeError):
            continue
        if len(decoded) == KEY_BYTES:
            return decoded

    try:
        decoded_hex = bytes.fromhex(value)
    except ValueError:
        decoded_hex = b""
    if len(decoded_hex) == KEY_BYTES:
        return decoded_hex

    raw_bytes = value.encode("utf-8")
    if len(raw_bytes) == KEY_BYTES:
        return raw_bytes

    raise KeyCipherError(
        "BYOK_MASTER_KEY must be 32 bytes encoded as base64/base64url/hex "
        "or a 32-character raw string."
    )


def generate_master_key() -> str:
    """Convenience helper used by the README (not at runtime)."""
    return base64.urlsafe_b64encode(os.urandom(KEY_BYTES)).decode("ascii")


def _key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:12]


class KeyCipher:
    """AES-256-GCM envelope codec with current + previous key support."""

    def __init__(
        self,
        current_key: bytes,
        previous_keys: Optional[list[bytes]] = None,
    ) -> None:
        if len(current_key) != KEY_BYTES:
            raise KeyCipherError("The current master key must be exactly 32 bytes.")
        self._current_id = _key_id(current_key)
        self._keys: dict[str, bytes] = {self._current_id: current_key}
        for previous in previous_keys or []:
            if len(previous) != KEY_BYTES:
                raise KeyCipherError("A previous master key must be exactly 32 bytes.")
            self._keys[_key_id(previous)] = previous
        self._ciphers = {kid: AESGCM(key) for kid, key in self._keys.items()}
        self._fingerprint_key = current_key

    @classmethod
    def from_settings(cls, settings: Settings) -> Optional["KeyCipher"]:
        if not settings.byok_master_key:
            return None
        current = decode_master_key(settings.byok_master_key)
        previous: list[bytes] = []
        if settings.byok_master_key_previous:
            for chunk in settings.byok_master_key_previous.split(","):
                if chunk.strip():
                    previous.append(decode_master_key(chunk.strip()))
        return cls(current, previous)

    @property
    def current_key_id(self) -> str:
        return self._current_id

    @property
    def enabled(self) -> bool:
        return True

    @staticmethod
    def _aad(key_id: str, subject_hash: str) -> bytes:
        return f"byok:v1:{key_id}:{subject_hash}".encode("utf-8")

    def encrypt(self, plaintext: str, subject_hash: str) -> dict[str, Any]:
        key_id = self._current_id
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._ciphers[key_id].encrypt(
            nonce,
            plaintext.encode("utf-8"),
            self._aad(key_id, subject_hash),
        )
        return {
            "ciphertext": sealed[:-TAG_BYTES],
            "tag": sealed[-TAG_BYTES:],
            "nonce": nonce,
            "key_id": key_id,
            "algorithm": ALGORITHM,
        }

    def decrypt(
        self,
        *,
        ciphertext: Any,
        tag: Any,
        nonce: Any,
        key_id: str,
        subject_hash: str,
    ) -> str:
        cipher = self._ciphers.get(key_id)
        if cipher is None:
            raise KeyCipherError("The stored key was encrypted with an unknown key id.")
        try:
            ciphertext_bytes = bytes(ciphertext)
            tag_bytes = bytes(tag)
            nonce_bytes = bytes(nonce)
        except (TypeError, ValueError) as error:
            raise KeyCipherError("The stored key envelope is malformed.") from error

        if len(nonce_bytes) != NONCE_BYTES or len(tag_bytes) != TAG_BYTES:
            raise KeyCipherError("The stored key envelope has invalid nonce/tag lengths.")
        try:
            plaintext = cipher.decrypt(
                nonce_bytes,
                ciphertext_bytes + tag_bytes,
                self._aad(key_id, subject_hash),
            )
        except InvalidTag as error:
            raise KeyCipherError(
                "The stored key failed its integrity check (wrong master key or tampered data)."
            ) from error
        return plaintext.decode("utf-8")

    def fingerprint(self, api_key: str) -> str:
        return compute_fingerprint(self._fingerprint_key, api_key)


def _is_expired(value: Any, now: datetime) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value <= now


class ByokKeyStore:
    """MongoDB repository for encrypted BYOK keys."""

    def __init__(
        self,
        mongo_state: Any,
        cipher: Optional[KeyCipher],
        settings: Settings,
        *,
        collection_name: str = BYOK_COLLECTION,
    ) -> None:
        self._mongo = mongo_state
        self._cipher = cipher
        self._settings = settings
        self._collection_name = collection_name

    @property
    def enabled(self) -> bool:
        return self._cipher is not None

    @staticmethod
    def _doc_id(subject_hash: str) -> str:
        return f"byok:{subject_hash}"

    async def _db(self) -> Any:
        try:
            db = await self._mongo.get_db()
        except Exception as error:  # noqa: BLE001
            logger.warning("MongoDB BYOK lookup failed: %s", redact_secrets(str(error)))
            db = None
        if db is None:
            raise ByokStorageUnavailable("MongoDB is unavailable.")
        return db

    async def save(
        self,
        subject_hash: str,
        api_key: str,
        model: Optional[str],
    ) -> StoredKeyInfo:
        if self._cipher is None:
            raise ByokStorageDisabled(
                "Server-side BYOK storage is disabled because BYOK_MASTER_KEY is not set."
            )
        db = await self._db()
        now = utcnow()
        expires_at = now + timedelta(days=self._settings.byok_key_ttl_days)
        envelope = self._cipher.encrypt(api_key, subject_hash)
        document = {
            "ciphertext": envelope["ciphertext"],
            "tag": envelope["tag"],
            "nonce": envelope["nonce"],
            "key_id": envelope["key_id"],
            "algorithm": envelope["algorithm"],
            "hint": key_hint(api_key),
            "fingerprint": self._cipher.fingerprint(api_key),
            "model": model,
            "updated_at": now,
            "last_used_at": None,
            "expires_at": expires_at,
        }
        await db[self._collection_name].update_one(
            {"_id": self._doc_id(subject_hash)},
            {"$set": document, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        logger.info("Stored an encrypted BYOK key for subject %s", subject_hash[:8])
        return StoredKeyInfo(
            stored=True,
            hint=document["hint"],
            model=model,
            updated_at=now,
            last_used_at=None,
        )

    async def get(self, subject_hash: str) -> Optional[DecryptedKey]:
        db = await self._db()
        now = utcnow()
        doc = await db[self._collection_name].find_one(
            {"_id": self._doc_id(subject_hash)}
        )
        if not doc:
            return None
        if _is_expired(doc.get("expires_at"), now):
            await db[self._collection_name].delete_one({"_id": doc["_id"]})
            return None
        if self._cipher is None:
            raise ByokStorageDisabled(
                "This stored key cannot be decrypted because BYOK_MASTER_KEY is not configured."
            )

        secret = self._cipher.decrypt(
            ciphertext=doc.get("ciphertext"),
            tag=doc.get("tag"),
            nonce=doc.get("nonce"),
            key_id=str(doc.get("key_id", "")),
            subject_hash=subject_hash,
        )
        return DecryptedKey(
            secret=secret,
            model=doc.get("model"),
            needs_rekey=str(doc.get("key_id", "")) != self._cipher.current_key_id,
        )

    async def status(self, subject_hash: str) -> Optional[StoredKeyInfo]:
        db = await self._db()
        doc = await db[self._collection_name].find_one(
            {"_id": self._doc_id(subject_hash)},
            {"hint": 1, "model": 1, "updated_at": 1, "last_used_at": 1, "expires_at": 1},
        )
        if not doc:
            return None
        if _is_expired(doc.get("expires_at"), utcnow()):
            await db[self._collection_name].delete_one({"_id": doc["_id"]})
            return None
        return StoredKeyInfo(
            stored=True,
            hint=doc.get("hint"),
            model=doc.get("model"),
            updated_at=doc.get("updated_at"),
            last_used_at=doc.get("last_used_at"),
        )

    async def touch(self, subject_hash: str) -> None:
        """Extend the retention window after a successful use."""
        db = await self._db()
        now = utcnow()
        await db[self._collection_name].update_one(
            {"_id": self._doc_id(subject_hash)},
            {
                "$set": {
                    "last_used_at": now,
                    "expires_at": now
                    + timedelta(days=self._settings.byok_key_ttl_days),
                }
            },
        )

    async def reencrypt(
        self,
        subject_hash: str,
        api_key: str,
        model: Optional[str],
    ) -> None:
        """Re-wrap an old envelope with the current master key."""
        await self.save(subject_hash, api_key, model)

    async def delete(self, subject_hash: str) -> bool:
        db = await self._db()
        result = await db[self._collection_name].delete_one(
            {"_id": self._doc_id(subject_hash)}
        )
        return bool(result.deleted_count)
