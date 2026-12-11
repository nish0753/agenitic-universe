"""Webhook authenticity: X-AU-Signature = hex HMAC-SHA256 of the RAW body.

Verify over the exact bytes received, before parsing. Re-serialising parsed JSON and
signing that would accept a body the provider never signed (and reject ones it did).
"""
from __future__ import annotations

import hashlib
import hmac


def sign(secret: str, raw_body: bytes) -> str:
    return hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()


def verify(secret: str, raw_body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    return hmac.compare_digest(sign(secret, raw_body), signature.strip().lower())
