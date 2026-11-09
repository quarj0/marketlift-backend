import json
from decimal import Decimal
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from categories.models import Category
from commerce.models import CommercePayment, Order, SellerPaymentAccount, Settlement
from commerce.policy_models import CategoryCommercePolicy, ListingCommerceSettings
from commerce.providers.base import CommerceProviderError
from commerce.stripe_runtime import (
    activate_seller_payments,
    create_checkout_order,
    sync_seller_payment_account_from_stripe,
    withdraw_available_balance,
)
from commerce.stripe_webhooks import process_stripe_connect_event, process_stripe_event
from listings.models import Listing
from sellers.models import SellerProfile


@override_settings(MARKETLIFT_COMMERCE_ENABLED=True, STRIPE_SECRET_KEY="sk_test_stub", STRIPE_WEBHOOK_SECRET="whsec_stub", STRIPE_CONNECT_WEBHOOK_SECRET="whsec_connect_stub")
class StripeCommerceTests(TestCase):
    @patch("commerce.stripe_runtime.get_commerce_provider")
    def test_corrected_account_request_reuses_versioned_key_after_link_failure(self, factory):
        provider = factory.return_value
        provider.code = "stripe"
        provider.create_recipient.return_value = {"id": "acct_retry"}
        provider.create_kyc_link.side_effect = [
            CommerceProviderError("simulated timeout"),
            {"url": "https://connect.stripe.com/setup/test"},
        ]
        with self.assertRaises(CommerceProviderError):
            activate_seller_payments(seller=self.seller)
        account = activate_seller_payments(seller=self.seller)
        self.assertEqual(account.provider_recipient_id, "acct_retry")
        keys = [call.kwargs["idempotency_key"] for call in provider.create_recipient.call_args_list]
        self.assertEqual(keys, [f"stripe-connect-account:recipient-only-v2:{self.seller.id}"] * 2)

    def setUp(self):
        User = get_user_model()
        self.seller_user = User.objects.create_user(
            email="stripe-seller@example.com",
            password="testpass123",
            full_name="Stripe Seller",
        )
        self.buyer = User.objects.create_user(
            email="stripe-buyer@example.com",
            password="testpass123",
            full_name="Stripe Buyer",
        )
        self.seller = SellerProfile.objects.create(
            user=self.seller_user,
            display_name="Stripe Shop",
            verified_at=timezone.now(),
            payment_verified_at=timezone.now(),
            country_code="BR",
        )
        self.category = Category.objects.create(
            slug="stripe-commerce-test",
            name="Stripe Commerce Test",
            pricing_mode="required",
            condition_enabled=False,
        )
        CategoryCommercePolicy.objects.create(
            category=self.category,
            mode=CategoryCommercePolicy.Mode.ENABLED,
            requires_verified_seller=True,
            pickup_allowed=True,
        )
        self.listing = Listing.objects.create(
            seller=self.seller,
            category=self.category,
            title="Stripe checkout item",
            description="Test item",
            price=Decimal("100.00"),
            state="SP",
            state_code="SP",
            city="Sao Paulo",
            status=Listing.Status.PUBLISHED,
        )
        ListingCommerceSettings.objects.create(
            listing=self.listing,
            checkout_enabled=True,
            stock_quantity=2,
            pickup_enabled=True,
        )

    def _activate_with_stripe_webhook(self):
        provider = Mock()
        provider.code = "stripe"
        provider.create_recipient.return_value = {
            "id": "acct_test_seller",
            "configuration": {
                "recipient": {
                    "capabilities": {
                        "stripe_balance": {
                            "stripe_transfers": {"status": "pending"}
                        }
                    }
                }
            },
            "requirements": {
                "summary": {
                    "minimum_deadline": {"status": "currently_due"}
                }
            },
        }
        provider.create_kyc_link.return_value = {
            "url": "https://connect.stripe.test/onboarding"
        }
        with patch("commerce.stripe_runtime.get_commerce_provider", return_value=provider):
            account = activate_seller_payments(
                seller=self.seller,
                recipient_payload={},
                payout_method="bank_account",
            )

        self.assertEqual(account.provider, "stripe")
        self.assertEqual(account.provider_recipient_id, "acct_test_seller")
        self.assertEqual(account.status, SellerPaymentAccount.Status.PENDING)
        self.assertFalse(account.payouts_enabled)
        self.assertIn("connect.stripe.test", account.kyc_url)

        account_data = {
            "id": "acct_test_seller",
            "configuration": {
                "recipient": {
                    "capabilities": {
                        "stripe_balance": {
                            "stripe_transfers": {"status": "active"}
                        }
                    }
                }
            },
            "requirements": {
                "summary": {
                    "minimum_deadline": {"status": "eventually_due"}
                }
            },
        }
        raw = json.dumps(account_data, sort_keys=True).encode("utf-8")
        self.assertTrue(
            process_stripe_connect_event(
                event_id="evt_account_requirements_updated",
                event_type="v2.core.account[requirements].updated",
                account_data=account_data,
                raw=raw,
            )
        )

        account.refresh_from_db()
        self.seller.refresh_from_db()
        self.assertEqual(account.status, SellerPaymentAccount.Status.ACTIVE)
        self.assertTrue(account.payouts_enabled)
        self.assertIsNotNone(self.seller.verified_at)
        return account

    def test_connect_approval_does_not_grant_marketlift_identity_tiers(self):
        from commerce.stripe_runtime import _apply_stripe_account_snapshot

        self.seller.verified_at = None
        self.seller.payment_verified_at = None
        self.seller.save(update_fields=("verified_at", "payment_verified_at"))
        account = SellerPaymentAccount.objects.create(
            seller=self.seller, provider="stripe"
        )
        _apply_stripe_account_snapshot(
            account,
            {
                "configuration": {
                    "recipient": {
                        "capabilities": {
                            "stripe_balance": {"stripe_transfers": {"status": "active"}}
                        }
                    }
                },
                "requirements": {"summary": {"minimum_deadline": {"status": "none"}}},
            },
        )
        self.seller.refresh_from_db()
        self.assertIsNone(self.seller.verified_at)
        self.assertIsNone(self.seller.payment_verified_at)

    def test_live_connect_status_is_refreshed_from_stripe(self):
        account = self._activate_with_stripe_webhook()
        provider = Mock()
        provider.code = "stripe"
        provider.get_recipient.return_value = {
            "id": account.provider_recipient_id,
            "configuration": {
                "recipient": {
                    "capabilities": {
                        "stripe_balance": {
                            "stripe_transfers": {"status": "restricted"}
                        }
                    }
                }
            },
            "requirements": {
                "summary": {
                    "minimum_deadline": {"status": "past_due"}
                }
            },
        }

        with patch(
            "commerce.stripe_runtime.get_commerce_provider",
            return_value=provider,
        ):
            synced = sync_seller_payment_account_from_stripe(seller=self.seller)

        self.assertEqual(synced.status, SellerPaymentAccount.Status.RESTRICTED)
        self.assertFalse(synced.payouts_enabled)
        provider.get_recipient.assert_called_once_with("acct_test_seller")

    def test_hosted_checkout_and_payment_intent_webhook_approve_order(self):
        self._activate_with_stripe_webhook()
        provider = Mock()
        provider.code = "stripe"
        provider.create_order.return_value = {
            "id": "cs_test_marketlift",
            "object": "checkout.session",
            "status": "open",
            "payment_status": "unpaid",
            "url": "https://checkout.stripe.com/c/pay/cs_test_marketlift",
            "payment_intent": None,
        }

        with patch("commerce.stripe_runtime.get_commerce_provider", return_value=provider):
            order, payment = create_checkout_order(
                buyer=self.buyer,
                listing_id=self.listing.id,
                quantity=1,
                fulfillment_method=Order.FulfillmentMethod.PICKUP,
                shipping_address={},
                payment_method=CommercePayment.Method.CARD,
                customer_document="",
                customer_phone="",
                card_id=None,
                idempotency_key="stripe-hosted-checkout",
            )

        self.assertEqual(payment.provider, "stripe")
        self.assertEqual(payment.provider_order_id, "cs_test_marketlift")
        self.assertEqual(
            payment.checkout_data["checkout_url"],
            "https://checkout.stripe.com/c/pay/cs_test_marketlift",
        )
        sent = provider.create_order.call_args.kwargs["payload"]
        self.assertEqual(sent["payment_method"], "card")
        self.assertEqual(sent["metadata"]["marketlift_order_id"], str(order.id))
        self.assertEqual(sum(i["amount"] * i["quantity"] for i in sent["items"]), 10000)

        webhook = {
            "id": "evt_payment_intent_succeeded",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "object": "payment_intent",
                    "id": "pi_marketlift",
                    "status": "succeeded",
                    "latest_charge": "ch_marketlift",
                    "metadata": {"marketlift_order_id": str(order.id)},
                }
            },
        }
        raw = json.dumps(webhook, sort_keys=True).encode("utf-8")
        self.assertTrue(process_stripe_event(webhook, raw))

        order.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(order.status, Order.Status.AWAITING_SELLER)
        self.assertEqual(payment.status, CommercePayment.Status.APPROVED)
        self.assertEqual(payment.provider_transaction_id, "pi_marketlift")
        self.assertEqual(payment.provider_charge_id, "ch_marketlift")


    def test_card_decline_webhook_keeps_hosted_checkout_retryable(self):
        self._activate_with_stripe_webhook()
        provider = Mock()
        provider.code = "stripe"
        provider.create_order.return_value = {
            "id": "cs_retryable",
            "object": "checkout.session",
            "status": "open",
            "payment_status": "unpaid",
            "url": "https://checkout.stripe.com/c/pay/cs_retryable",
            "payment_intent": "pi_retryable",
        }
        with patch("commerce.stripe_runtime.get_commerce_provider", return_value=provider):
            order, payment = create_checkout_order(
                buyer=self.buyer,
                listing_id=self.listing.id,
                quantity=1,
                fulfillment_method=Order.FulfillmentMethod.PICKUP,
                shipping_address={},
                payment_method=CommercePayment.Method.CARD,
                customer_document="",
                customer_phone="",
                card_id=None,
                idempotency_key="stripe-retryable-card",
            )

        payload = {
            "id": "evt_retryable_decline",
            "type": "payment_intent.payment_failed",
            "data": {
                "object": {
                    "object": "payment_intent",
                    "id": "pi_retryable",
                    "status": "requires_payment_method",
                    "metadata": {"marketlift_order_id": str(order.id)},
                    "last_payment_error": {"message": "Your card was declined."},
                }
            },
        }
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.assertTrue(process_stripe_event(payload, raw))

        order.refresh_from_db()
        payment.refresh_from_db()
        self.listing.commerce_settings.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PENDING_PAYMENT)
        self.assertEqual(payment.status, CommercePayment.Status.PENDING)
        self.assertEqual(payment.provider_status, "payment_failed_retryable")
        self.assertEqual(self.listing.commerce_settings.stock_quantity, 1)

    def test_definitive_stripe_transfer_failure_requeues_available_balance(self):
        self._activate_with_stripe_webhook()
        order = Order.objects.create(
            reference="ML-STRIPE-REJECTED-PAYOUT",
            buyer=self.buyer,
            seller=self.seller,
            listing=self.listing,
            status=Order.Status.COMPLETED,
            fulfillment_method=Order.FulfillmentMethod.PICKUP,
            quantity=1,
            unit_price_cents=10000,
            subtotal_cents=10000,
            total_cents=10000,
            marketplace_fee_cents=500,
            seller_proceeds_cents=9500,
            currency="BRL",
            shipping_address={},
            listing_snapshot={"title": self.listing.title},
            paid_at=timezone.now(),
            delivered_at=timezone.now(),
            completed_at=timezone.now(),
        )
        settlement = Settlement.objects.create(
            order=order,
            seller=self.seller,
            status=Settlement.Status.AVAILABLE,
            amount_cents=9500,
            release_after=timezone.now(),
        )
        provider = Mock()
        provider.code = "stripe"
        provider.get_recipient.return_value = {
            "configuration": {
                "recipient": {
                    "capabilities": {
                        "stripe_balance": {"stripe_transfers": {"status": "active"}}
                    }
                }
            },
            "requirements": {"summary": {"minimum_deadline": {"status": "none"}}},
        }
        provider.create_transfer.side_effect = CommerceProviderError(
            "destination is not ready",
            retryable=False,
            status_code=400,
        )

        with patch("commerce.stripe_runtime.get_commerce_provider", return_value=provider):
            with self.assertRaises(CommerceProviderError):
                withdraw_available_balance(seller=self.seller)

        settlement.refresh_from_db()
        self.assertEqual(settlement.status, Settlement.Status.AVAILABLE)
        self.assertEqual(settlement.payout_idempotency_key, "")
        self.assertIsNone(settlement.payout_requested_at)

    def test_withdrawal_refreshes_restricted_stripe_account_before_transfer(self):
        account = self._activate_with_stripe_webhook()
        self.assertEqual(account.status, SellerPaymentAccount.Status.ACTIVE)
        provider = Mock()
        provider.code = "stripe"
        provider.get_recipient.return_value = {
            "configuration": {
                "recipient": {
                    "capabilities": {
                        "stripe_balance": {"stripe_transfers": {"status": "restricted"}}
                    }
                }
            },
            "requirements": {"summary": {"minimum_deadline": {"status": "past_due"}}},
        }
        with patch("commerce.stripe_runtime.get_commerce_provider", return_value=provider):
            with self.assertRaises(ValidationError):
                withdraw_available_balance(seller=self.seller)
        account.refresh_from_db()
        self.assertEqual(account.status, SellerPaymentAccount.Status.RESTRICTED)
        self.assertFalse(account.payouts_enabled)
        provider.get_recipient.assert_called_once_with(account.provider_recipient_id)
        provider.create_transfer.assert_not_called()

    def test_release_transfers_only_available_settlements_to_connected_account(self):
        self._activate_with_stripe_webhook()
        order = Order.objects.create(
            reference="ML-STRIPE-PAYOUT",
            buyer=self.buyer,
            seller=self.seller,
            listing=self.listing,
            status=Order.Status.COMPLETED,
            fulfillment_method=Order.FulfillmentMethod.PICKUP,
            quantity=1,
            unit_price_cents=10000,
            subtotal_cents=10000,
            total_cents=10000,
            marketplace_fee_cents=500,
            seller_proceeds_cents=9500,
            currency="BRL",
            shipping_address={},
            listing_snapshot={"title": self.listing.title},
            paid_at=timezone.now(),
            delivered_at=timezone.now(),
            completed_at=timezone.now(),
        )
        settlement = Settlement.objects.create(
            order=order,
            seller=self.seller,
            status=Settlement.Status.AVAILABLE,
            amount_cents=9500,
            release_after=timezone.now(),
        )

        provider = Mock()
        provider.code = "stripe"
        provider.get_recipient.return_value = {
            "configuration": {
                "recipient": {
                    "capabilities": {
                        "stripe_balance": {"stripe_transfers": {"status": "active"}}
                    }
                }
            },
            "requirements": {"summary": {"minimum_deadline": {"status": "none"}}},
        }
        provider.create_transfer.return_value = {
            "id": "tr_marketlift",
            "status": "succeeded",
        }
        with patch("commerce.stripe_runtime.get_commerce_provider", return_value=provider):
            result = withdraw_available_balance(seller=self.seller)

        settlement.refresh_from_db()
        self.assertEqual(result["transfer_id"], "tr_marketlift")
        self.assertEqual(settlement.status, Settlement.Status.PAID)
        self.assertEqual(settlement.provider_transfer_id, "tr_marketlift")
        self.assertIsNotNone(settlement.paid_at)
        provider.get_recipient_balance.assert_not_called()
        provider.create_transfer.assert_called_once()


@override_settings(
    STRIPE_SECRET_KEY="sk_test_placeholder",
    MARKETLIFT_FRONTEND_URL="https://marketlift.example",
)
class StripeProviderSdkTests(TestCase):
    @patch("requests.Session.request")
    def test_real_onboarding_sdk_timeout_is_retryable_without_hidden_retries(self, request):
        import requests
        from commerce.providers.stripe import StripeCommerceProvider

        request.side_effect = requests.exceptions.Timeout("simulated transport timeout")
        provider = StripeCommerceProvider()
        with self.assertRaises(CommerceProviderError) as raised:
            provider.create_recipient(
                payload={"email": "seller@example.invalid"},
                idempotency_key="stable-seller-account-key",
            )
        self.assertTrue(raised.exception.retryable)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.kwargs["timeout"], (3.0, 6.0))
        self.assertEqual(request.call_args.kwargs["headers"]["Idempotency-Key"], "stable-seller-account-key")

    @patch("commerce.providers.stripe.StripeClient")
    def test_onboarding_uses_bounded_requests_without_automatic_retries(self, factory):
        from commerce.providers.stripe import StripeCommerceProvider

        main, interactive = Mock(), Mock()
        factory.side_effect = [main, interactive]
        interactive.v2.core.accounts.create.return_value = {"id": "acct_test"}
        interactive.v2.core.account_links.create.return_value = {
            "url": "https://connect.stripe.com/setup/test"
        }
        provider = StripeCommerceProvider()
        provider.create_recipient(
            payload={"email": "seller@example.invalid"},
            idempotency_key="seller-stable-key",
        )
        provider.create_kyc_link("acct_test")
        interactive_options = factory.call_args_list[1].kwargs
        self.assertEqual(interactive_options["max_network_retries"], 0)
        self.assertEqual(interactive_options["http_client"]._timeout, (3.0, 6.0))
        main.v2.core.accounts.create.assert_not_called()
        self.assertEqual(
            interactive.v2.core.accounts.create.call_args.args[1]["idempotency_key"],
            "seller-stable-key",
        )

    @patch("commerce.providers.stripe.StripeClient")
    def test_onboarding_failure_logs_only_safe_operation_and_status(self, factory):
        import stripe
        from commerce.providers.stripe import StripeCommerceProvider

        factory.return_value.v2.core.accounts.create.side_effect = (
            stripe.InvalidRequestError(
                "private applicant details",
                "identity",
                code="account_invalid",
                http_status=400,
            )
        )
        provider = StripeCommerceProvider()
        with self.assertLogs("commerce.providers.stripe", level="WARNING") as logs:
            with self.assertRaises(CommerceProviderError):
                provider.create_recipient(
                    payload={"email": "seller@example.invalid"},
                    idempotency_key="stable",
                )
        output = " ".join(logs.output)
        self.assertIn("operation=create_recipient_only_account", output)
        self.assertIn("http_status=400", output)
        self.assertIn("code=account_invalid", output)
        self.assertNotIn("private applicant", output)
        self.assertNotIn("seller@example", output)

    @patch("commerce.providers.stripe.StripeClient")
    def test_accounts_v2_creation_uses_recipient_configuration_without_legacy_type(
        self,
        stripe_client_cls,
    ):
        stripe_client = stripe_client_cls.return_value
        stripe_client.v2.core.accounts.create.return_value = {
            "id": "acct_v2_marketlift"
        }

        from commerce.providers.stripe import StripeCommerceProvider

        provider = StripeCommerceProvider()
        result = provider.create_recipient(
            payload={
                "display_name": "Marketlift Seller",
                "email": "seller@example.com",
                "country": "BR",
            },
            idempotency_key="seller-account:test",
        )

        self.assertEqual(result["id"], "acct_v2_marketlift")
        params = stripe_client.v2.core.accounts.create.call_args.args[0]
        options = stripe_client.v2.core.accounts.create.call_args.args[1]
        self.assertNotIn("type", params)
        self.assertEqual(params["dashboard"], "express")
        self.assertEqual(params["identity"], {"country": "br"})
        # Recipient-only is the preferred Stripe Accounts v2 configuration.
        # A merchant configuration is requested only after an explicit provider
        # capability dependency error.
        self.assertNotIn("defaults", params)
        self.assertNotIn("merchant", params["configuration"])
        self.assertTrue(
            params["configuration"]["recipient"]["capabilities"][
                "stripe_balance"
            ]["stripe_transfers"]["requested"]
        )
        self.assertEqual(options["idempotency_key"], "seller-account:test")
        stripe_client.v2.core.accounts.retrieve.return_value = {
            "configuration": {"recipient": {}}
        }
        stripe_client.v2.core.account_links.create.return_value = {
            "url": "https://connect.stripe.com/setup/test"
        }
        provider.create_kyc_link(result["id"])
        onboarding = stripe_client.v2.core.account_links.create.call_args.args[0]
        self.assertEqual(
            onboarding["use_case"]["account_onboarding"]["configurations"],
            ["recipient"],
        )

    @patch("commerce.providers.stripe.StripeClient")
    def test_checkout_keeps_seller_transfer_out_of_initial_charge(
        self,
        stripe_client_cls,
    ):
        stripe_client = stripe_client_cls.return_value
        stripe_client.v1.checkout.sessions.create.return_value = {
            "id": "cs_marketlift",
            "url": "https://checkout.stripe.test/cs_marketlift",
        }

        from commerce.providers.stripe import StripeCommerceProvider

        provider = StripeCommerceProvider()
        provider.create_order(
            payload={
                "currency": "BRL",
                "payment_method": "card",
                "buyer_email": "buyer@example.com",
                "items": [
                    {
                        "amount": 10000,
                        "description": "Phone",
                        "quantity": 1,
                    }
                ],
                "success_url": "https://marketlift.example/success",
                "cancel_url": "https://marketlift.example/cancel",
                "code": "ML-123",
                "metadata": {
                    "marketlift_order_id": "order-123",
                    "marketlift_seller_account_id": "acct_seller",
                },
            },
            idempotency_key="checkout:test",
        )

        params = stripe_client.v1.checkout.sessions.create.call_args.args[0]
        self.assertNotIn("transfer_data", params["payment_intent_data"])
        self.assertNotIn("application_fee_amount", params["payment_intent_data"])
        self.assertEqual(
            params["payment_intent_data"]["transfer_group"],
            "ML-123",
        )
