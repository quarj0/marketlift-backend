"""Ghana marketplace Paystack adapter (separate from seller plan billing).

All monetary amounts are integer pesewas. Never send seller identity scans or
bank details to logs/metadata. The provider's final webhook, not a browser
redirect or transfer-initiation response, is authoritative.
"""
from __future__ import annotations

import re
from urllib.parse import quote

import httpx
from django.conf import settings

from .base import CommerceProviderError


class GhanaPaystackClient:
    code = "paystack"

    def __init__(self):
        self.secret = str(getattr(settings, "PAYSTACK_SECRET_KEY", "") or "").strip()
        if not self.secret:
            raise CommerceProviderError("Paystack is not configured.", retryable=False)

    def request(self, method: str, path: str, payload: dict | None = None) -> dict:
        base = str(getattr(settings, "PAYSTACK_API_BASE_URL", "https://api.paystack.co")).rstrip("/")
        try:
            with httpx.Client(timeout=18, follow_redirects=False) as client:
                response = client.request(
                    method, f"{base}{path}",
                    headers={
                        "Authorization": f"Bearer {self.secret}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                )
                response.raise_for_status()
                result = response.json()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            raise CommerceProviderError(
                "Paystack could not process this request. Please retry or contact support.",
                retryable=status >= 500 or status == 429,
                status_code=status,
            ) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise CommerceProviderError(
                "Unable to confirm the Paystack request. Please try again.",
                retryable=True,
            ) from exc
        if not isinstance(result, dict) or result.get("status") is not True:
            raise CommerceProviderError(
                "Paystack could not complete this operation.",
                retryable=False,
            )
        data = result.get("data")
        if not isinstance(data, dict):
            raise CommerceProviderError(
                "Paystack returned an incomplete response.", retryable=True
            )
        return data

    def list_institutions(self, *, payout_method: str) -> list[dict]:
        if payout_method not in {"bank_account", "mobile_money"}:
            raise CommerceProviderError("Unsupported payout method.", retryable=False)
        kind = "ghipss" if payout_method == "bank_account" else "mobile_money"
        base = str(getattr(settings, "PAYSTACK_API_BASE_URL", "https://api.paystack.co")).rstrip("/")
        try:
            with httpx.Client(timeout=12, follow_redirects=False) as client:
                response = client.get(
                    f"{base}/bank",
                    headers={"Authorization": f"Bearer {self.secret}"},
                    params={"currency": "GHS", "type": kind, "perPage": 100},
                )
                response.raise_for_status()
                envelope = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CommerceProviderError("Could not load Ghana payout providers.") from exc
        if not isinstance(envelope, dict) or envelope.get("status") is not True:
            raise CommerceProviderError("Paystack payout providers are unavailable.")
        rows = envelope.get("data")
        if not isinstance(rows, list):
            raise CommerceProviderError("Paystack returned invalid payout providers.")
        return [
            {"code": str(row.get("code")), "name": str(row.get("name"))}
            for row in rows if isinstance(row, dict)
            and row.get("active", True) is not False
            and str(row.get("currency") or "GHS") == "GHS"
            and isinstance(row.get("code"), str)
            and isinstance(row.get("name"), str)
        ]

    def create_recipient(self, *, name: str, account_number: str,
                         bank_code: str, payout_method: str) -> dict:
        if payout_method not in {"bank_account", "mobile_money"}:
            raise CommerceProviderError("Unsupported Ghana payout method.", retryable=False)
        if not re.fullmatch(r"[0-9]{9,20}", account_number):
            raise CommerceProviderError("Enter a valid payout account number.", retryable=False)
        if not re.fullmatch(r"[A-Za-z0-9_-]{2,32}", bank_code):
            raise CommerceProviderError("Choose a valid bank or mobile money provider.", retryable=False)
        return self.request("POST", "/transferrecipient", {
            "type": "ghipss" if payout_method == "bank_account" else "mobile_money",
            "name": name[:100],
            "account_number": account_number,
            "bank_code": bank_code,
            "currency": "GHS",
        })

    def get_recipient(self, code: str) -> dict:
        return self.request("GET", f"/transferrecipient/{quote(code, safe='')}")

    def initialize_checkout(self, *, reference: str, email: str,
                            amount_cents: int, channel: str, order_id: str,
                            callback_url: str) -> dict:
        if channel not in {"card", "mobile_money"}:
            raise CommerceProviderError("Unsupported Ghana payment method.", retryable=False)
        if amount_cents <= 0:
            raise CommerceProviderError("Checkout amount must be positive.", retryable=False)
        return self.request("POST", "/transaction/initialize", {
            "reference": reference,
            "email": email,
            "amount": amount_cents,
            "currency": "GHS",
            "channels": [channel],
            "callback_url": callback_url,
            "metadata": {"marketlift_order_id": order_id, "purpose": "marketplace_order"},
        })

    def verify_checkout(self, reference: str) -> dict:
        return self.request("GET", f"/transaction/verify/{quote(reference, safe='')}")

    def initiate_transfer(self, *, recipient: str, amount_cents: int,
                          reference: str) -> dict:
        if not re.fullmatch(r"[a-z0-9_-]{16,50}", reference):
            raise CommerceProviderError("Invalid transfer reference.", retryable=False)
        if amount_cents <= 0:
            raise CommerceProviderError("Transfer amount must be positive.", retryable=False)
        return self.request("POST", "/transfer", {
            "source": "balance",
            "amount": amount_cents,
            "recipient": recipient,
            "reference": reference,
            "currency": "GHS",
            "reason": "Marketlift seller proceeds",
        })

    def verify_transfer(self, reference: str) -> dict:
        return self.request("GET", f"/transfer/verify/{quote(reference, safe='')}")

    def get_refund(self, refund_id: str) -> dict:
        return self.request("GET", f"/refund/{quote(str(refund_id), safe='')}")

    def request_refund(self, *, transaction: str, amount_cents: int, reason: str) -> dict:
        return self.request("POST", "/refund", {
            "transaction": transaction,
            "amount": amount_cents,
            "currency": "GHS",
            "merchant_note": reason[:200],
        })
