import hashlib
import hmac


def valid_paystack_signature(*, body: bytes, signature: str, secret: str) -> bool:
    """Validate Paystack's x-paystack-signature HMAC-SHA512 header."""
    if not body or not signature or not secret:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, signature.strip())
