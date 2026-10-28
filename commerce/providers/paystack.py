"""Ghana marketplace checkout and recipient/transfer transport for Paystack.

Distinct from service billing: all monetary amounts are integer pesewas.
No provider response can mark an order paid without a fresh, server-side
transaction verification and matching reference, amount and currency.
"""
from __future__ import annotations

import hashlib
import re

import httpx
from django.conf import settings

from .base import CommerceProvider, CommerceProviderError


class PaystackCommerceProvider(CommerceProvider):
    code = "paystack"

    def __init__(self):
        self.secret = str(getattr(settings, "PAYSTACK_SECRET_KEY", "")).strip()
        if not self.secret:
            raise CommerceProviderError(
                "Paystack marketplace checkout is not configured.",
                retryable=False, code="NOT_CONFIGURED",
            )
        self.base_url = str(getattr(
            settings, "PAYSTACK_API_BASE_URL", "https://api.paystack.co"
        )).rstrip("/")

    def _request(self, method: str, path: str, *, payload=None, params=None) -> dict:
        try:
            with httpx.Client(timeout=20, follow_redirects=False) as client:
                response = client.request(
                    method, self.base_url + path,
                    headers={
                        "Authorization": f"Bearer {self.secret}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    json=payload,
                    params=params,
                )
                if response.status_code >= 400:
                    raise CommerceProviderError(
                        "The payment provider could not complete this request.",
                        status_code=response.status_code,
                        retryable=response.status_code >= 500 or response.status_code == 429,
                        code="PROVIDER_REJECTED",
                    )
                data = response.json()
        except CommerceProviderError:
            raise
        except (httpx.HTTPError, ValueError) as exc:
            raise CommerceProviderError(
                "The payment provider is currently unavailable.",
                retryable=True, code="PROVIDER_UNAVAILABLE",
            ) from exc
        if not isinstance(data, dict) or data.get("status") is not True:
            raise CommerceProviderError(
                "The payment provider rejected the request.",
                retryable=False, code="PROVIDER_REJECTED",
            )
        return data.get("data") if isinstance(data.get("data"), dict) else data

    def list_banks(self, *, payout_method: str) -> list[dict]:
        recipient_type = {
            "bank_account": "ghipss",
            "mobile_money": "mobile_money",
        }.get(payout_method)
        if not recipient_type:
            raise CommerceProviderError("Unsupported payment destination.", retryable=False)
        # Paystack's List Banks returns an array in data, not a dict.
        try:
            with httpx.Client(timeout=15, follow_redirects=False) as client:
                res = client.get(
                    self.base_url + "/bank",
                    params={"currency": "GHS", "type": recipient_type, "perPage": 100},
                    headers={"Authorization": f"Bearer {self.secret}"},
                )
                res.raise_for_status()
                data = res.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise CommerceProviderError("Could not load payout destinations.") from exc
        if not isinstance(data, dict) or data.get("status") is not True or not isinstance(data.get("data"), list):
            raise CommerceProviderError("Could not load payout destinations.")
        return [
            {"code": str(row.get("code") or ""), "name": str(row.get("name") or "")}
            for row in data["data"]
            if isinstance(row, dict) and row.get("code") and row.get("name")
        ]

    def create_recipient(self, *, payload: dict, idempotency_key: str) -> dict:
        method = str(payload.get("payout_method") or "")
        recipient_type = {"bank_account": "ghipss", "mobile_money": "mobile_money"}.get(method)
        number = re.sub(r"[\s-]", "", str(payload.get("account_number") or ""))
        code = str(payload.get("bank_code") or "").strip()
        name = str(payload.get("name") or "").strip()
        if (
            recipient_type is None or not number.isdigit()
            or not 8 <= len(number) <= 20
            or not code or len(code) > 20 or not re.fullmatch(r"[A-Za-z0-9_-]+", code)
            or not 2 <= len(name) <= 120
        ):
            raise CommerceProviderError(
                "Enter a valid payout name, bank or network, and account number.",
                retryable=False, code="INVALID_RECIPIENT",
            )
        valid_banks = {row["code"] for row in self.list_banks(payout_method=method)}
        if code not in valid_banks:
            raise CommerceProviderError("Select a supported payout destination.", retryable=False)
        return self._request(
            "POST", "/transferrecipient",
            payload={
                "type": recipient_type,
                "name": name,
                "account_number": number,
                "bank_code": code,
                "currency": "GHS",
                "description": "Marketlift seller proceeds",
            },
        )

    def get_recipient(self, recipient_id: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]{5,120}", str(recipient_id or "")):
            raise CommerceProviderError("Invalid recipient.", retryable=False)
        return self._request("GET", f"/transferrecipient/{recipient_id}")

    def create_kyc_link(self, recipient_id: str) -> dict:
        return {}

    def create_customer(self, *, payload: dict, idempotency_key: str) -> dict:
        return {}

    def create_card(self, *, customer_id: str, token: str, idempotency_key: str) -> dict:
        raise CommerceProviderError("Use Paystack hosted checkout.", retryable=False)

    def create_order(self, *, payload: dict, idempotency_key: str) -> dict:
        method = payload.get("payment_method")
        if method not in {"card", "mobile_money"}:
            raise CommerceProviderError("Unsupported Ghana payment method.", retryable=False)
        res = self._request(
            "POST", "/transaction/initialize",
            payload={
                "email": payload["buyer_email"],
                "amount": int(payload["amount_cents"]),
                "currency": "GHS",
                "reference": payload["reference"],
                "channels": [method],
                "callback_url": payload["callback_url"],
                "metadata": {
                    "purpose": "marketlift_marketplace_order",
                    "marketlift_order_id": str(payload["order_id"]),
                },
            },
        )
        return {
            "id": res.get("reference") or payload["reference"],
            "checkout_url": res.get("authorization_url") or "",
            "access_code": res.get("access_code") or "",
            "status": "pending",
        }

    def verify_order(self, reference: str) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", str(reference or "")):
            raise CommerceProviderError("Invalid transaction reference.", retryable=False)
        return self._request("GET", f"/transaction/verify/{reference}")

    def get_recipient_balance(self, recipient_id: str) -> dict:
        return {}

    def create_transfer(self, *, recipient_id: str, amount_cents: int, idempotency_key: str) -> dict:
        # Stable Paystack reference, <= 50 chars, reused for all retries.
        reference = "ml_" + hashlib.sha256(idempotency_key.encode()).hexdigest()[:40]
        return self._request(
            "POST", "/transfer",
            payload={
                "source": "balance",
                "amount": int(amount_cents),
                "recipient": recipient_id,
                "reference": reference,
                "currency": "GHS",
                "reason": "Marketlift seller withdrawal",
            },
        )

    def verify_transfer(self, reference: str) -> dict:
        if not re.fullmatch(r"[a-z0-9_-]{8,50}", str(reference or "")):
            raise CommerceProviderError("Invalid transfer reference.", retryable=False)
        return self._request("GET", f"/transfer/verify/{reference}")

    def get_refund(self, refund_id: str) -> dict:
        if not re.fullmatch(r"[0-9]{1,20}", str(refund_id or "")):
            raise CommerceProviderError("Invalid refund reference.", retryable=False)
        return self._request("GET", f"/refund/{refund_id}")

    def cancel_charge(self, charge_id: str, *, amount_cents: int | None = None) -> dict:
        # An accepted refund request is NOT a completed refund. Callers must
        # await and verify Paystack's final status before updating ledgers.
        payload = {"transaction": charge_id}
        if amount_cents is not None:
            payload["amount"] = int(amount_cents)
        return self._request("POST", "/refund", payload=payload)
