"""Recoverable owner account closure, independent of personal-data erasure.

Closing an account never invokes User.delete(), anonymization, object-storage
purging or a retention countdown. Only a separately authenticated erasure
request starts the protected data-subject review workflow.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone

from audit.services import record_audit_event
from notifications.models import WebPushSubscription
from .models import AccountDeletionRequest, AccountRecoveryChallenge, User

logger = logging.getLogger(__name__)

CLOSED_BY_OWNER = "Account closed by owner"
CODE_TTL_MINUTES = 15
MAX_CODE_ATTEMPTS = 5


def _eligible(user) -> bool:
    return bool(
        user
        and not user.is_active
        and user.deactivated_at
        and user.deactivation_reason == CLOSED_BY_OWNER
        and user.email_verified_at
        and not user.suspended_at
        and not user.is_staff
        and not user.is_superuser
        and not AccountDeletionRequest.objects.filter(user=user).exists()
    )


def _code_digest(user_id, code: str) -> str:
    return hmac.new(
        settings.SECRET_KEY.encode(),
        f"account-recovery:{user_id}:{code}".encode(),
        hashlib.sha256,
    ).hexdigest()


def close_account(*, user, confirmation: str, current_password: str = "", request=None):
    """Close a customer's access without deleting any of their user details.

    Existing listings are hidden because public listing queries require an
    active owner; the seller and listing records remain unchanged for recovery.
    """
    if confirmation != "DELETE":
        raise ValidationError({"confirmation": 'Type "DELETE" to close your account.'})
    if user.is_staff or user.is_superuser:
        raise ValidationError("Administrator accounts require verified support handling.")
    if user.has_usable_password() and not user.check_password(current_password):
        raise ValidationError({"currentPassword": "Confirm your current password."})

    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        if (
            not locked.is_active
            or locked.is_staff
            or locked.is_superuser
            or locked.deactivated_at
            or locked.suspended_at
            or AccountDeletionRequest.objects.filter(user=locked).exists()
        ):
            raise ValidationError("This account is not eligible for recoverable closure.")
        locked.is_active = False
        locked.deactivated_at = timezone.now()
        locked.deactivation_reason = CLOSED_BY_OWNER
        locked.save(update_fields=(
            "is_active", "deactivated_at", "deactivation_reason", "updated_at",
        ))
        WebPushSubscription.objects.filter(
            user=locked, disabled_at__isnull=True
        ).update(disabled_at=timezone.now())
        # Keep all user contact, seller, listing, order and audit records intact.
        record_audit_event(
            actor=locked, action="account.closed_by_owner", target=locked,
            target_type="user", target_label="Recoverable account closure",
            request=None,
        )
        # Existing paid subscription periods are preserved, but stop upcoming
        # Stripe renewals while the account remains closed.
        from .tasks import stop_recurring_billing_for_closed_account
        transaction.on_commit(
            lambda: stop_recurring_billing_for_closed_account.delay(str(locked.pk)),
            robust=True,
        )
    if request is not None and hasattr(request, "session"):
        request.session.flush()
    return True


def request_account_recovery(*, identifier: str) -> dict:
    """Enumeration-safe recovery request: only eligible owners receive email."""
    email = str(identifier or "").strip()
    result = {"success": True}
    if not email or len(email) > 254:
        return result
    user = User.objects.filter(email__iexact=email).first()
    if not _eligible(user):
        return result

    code = f"{secrets.randbelow(900000) + 100000:06d}"
    with transaction.atomic():
        locked = User.objects.select_for_update().get(pk=user.pk)
        if not _eligible(locked):
            return result
        AccountRecoveryChallenge.objects.filter(
            user=locked, consumed_at__isnull=True
        ).update(consumed_at=timezone.now())
        AccountRecoveryChallenge.objects.create(
            user=locked,
            code_digest=_code_digest(locked.pk, code),
            expires_at=timezone.now() + timedelta(minutes=CODE_TTL_MINUTES),
        )
    try:
        send_mail(
            "Recover your Marketlift account",
            "You requested to recover a closed Marketlift account.\n\n"
            f"Your one-time recovery code is: {code}\n"
            f"It expires in {CODE_TTL_MINUTES} minutes.\n\n"
            "If you did not request recovery, ignore this message. "
            "Your account will remain closed.",
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
            fail_silently=False,
        )
    except Exception:
        # Never disclose account existence or provider delivery details via API.
        logger.warning("Account recovery email delivery failed", exc_info=False)
    return result


def confirm_account_recovery(*, identifier: str, code: str) -> bool:
    """Single-use, max-five-attempt email proof; no automatic sign-in."""
    invalid = "Invalid or expired account recovery code."
    email = str(identifier or "").strip()
    token = str(code or "").strip()
    if not email or len(email) > 254 or len(token) != 6 or not token.isascii() or not token.isdigit():
        raise ValidationError(invalid)

    completed = False
    with transaction.atomic():
        user = User.objects.select_for_update().filter(email__iexact=email).first()
        if not _eligible(user):
            # Do not reveal whether the email belongs to a closed account.
            completed = False
        else:
            row = (
                AccountRecoveryChallenge.objects.select_for_update()
                .filter(user=user, consumed_at__isnull=True)
                .order_by("-created_at")
                .first()
            )
            if row and row.expires_at > timezone.now() and row.attempts < MAX_CODE_ATTEMPTS:
                row.attempts += 1
                valid = hmac.compare_digest(
                    row.code_digest, _code_digest(user.pk, token)
                )
                row.consumed_at = timezone.now() if valid or row.attempts >= MAX_CODE_ATTEMPTS else None
                row.save(update_fields=("attempts", "consumed_at", "updated_at"))
                if valid:
                    user.is_active = True
                    user.deactivated_at = None
                    user.deactivation_reason = ""
                    user.save(update_fields=(
                        "is_active", "deactivated_at", "deactivation_reason", "updated_at",
                    ))
                    AccountRecoveryChallenge.objects.filter(
                        user=user, consumed_at__isnull=True,
                    ).update(consumed_at=timezone.now())
                    record_audit_event(
                        actor=user, action="account.recovered_by_owner", target=user,
                        target_type="user", target_label="Email-verified account recovery",
                        request=None,
                    )
                    completed = True

    if not completed:
        raise ValidationError(invalid)
    return True
