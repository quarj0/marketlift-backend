from datetime import timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from categories.models import Category
from listings.graphql.mappers import listing_to_type
from listings.graphql.queries import ListingQuery
from listings.models import Listing
from listings.search import apply_listing_sort
from marketlift.api.search.serializers import serialize_search_listing
from payments.models import Payment
from payments.providers.base import PaymentProviderError, ProviderResult
from payments.services import refresh_payment
from payments.tasks import reconcile_pending_payments
from sellers.models import SellerProfile
from subscriptions.stripe_billing import process_billing_event
from .models import ListingPromotion, PromotionProduct


class PromotionPurchaseLifecycleTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(email="promotions@example.com", password="testpass123", full_name="Seller")
        self.seller = SellerProfile.objects.create(user=self.user)
        self.category = Category.objects.create(slug="promotion-goods", name="Goods", pricing_mode="required", condition_enabled=False)
        self.listing = self.make_listing("Promoted item")
        self.products = {code: PromotionProduct.objects.create(code=code, name=code, duration_days=3, price=Decimal("19.90")) for code in ("featured", "top_search", "urgent", "homepage")}

    def make_listing(self, title, **kwargs):
        return Listing.objects.create(seller=self.seller, category=self.category, title=title, description="Item", price=100, country_code="BR", city="São Paulo", state="São Paulo", state_code="SP", status=kwargs.pop("status", "published"), **kwargs)

    def payment(self, code="featured", reference="purchase"):
        return Payment.objects.create(user=self.user, seller=self.seller, purpose="promotion", listing=self.listing, promotion_product=self.products[code], method="card", amount=Decimal("19.90"), currency="BRL", country_code="BR", provider="stripe", provider_order_id="cs_" + reference, reference=reference, idempotency_key=reference)

    def snapshot(self, payment, status="success", **kwargs):
        return ProviderResult(order_id=payment.provider_order_id, status=status, amount=Decimal("19.90"), currency="BRL", **kwargs)

    def promote(self, listing, code, **kwargs):
        now = timezone.now()
        return ListingPromotion.objects.create(listing=listing, product=self.products[code], starts_at=kwargs.pop("starts_at", now - timedelta(minutes=1)), ends_at=kwargs.pop("ends_at", now + timedelta(days=3)), **kwargs)

    def test_all_four_paid_products_activate_once_and_expose_persisted_badges(self):
        for code in self.products:
            with self.subTest(code=code):
                payment = self.payment(code, code)
                with patch("payments.services.get_payment_provider") as provider:
                    provider.return_value.get_order.return_value = self.snapshot(payment)
                    refresh_payment(payment=payment)
                    refresh_payment(payment=payment)
                self.assertEqual(payment.status, "paid")
                self.assertEqual(ListingPromotion.objects.filter(product=self.products[code]).count(), 1)
        public = listing_to_type(Listing.objects.get(pk=self.listing.pk))
        self.assertTrue(all([public.featured, public.top_search, public.urgent, public.homepage]))
        summary = serialize_search_listing(self.listing)
        self.assertTrue(all(summary[key] for key in ["featured", "topSearch", "urgent", "homepage"]))

    def test_unpaid_or_amount_mismatch_never_activates(self):
        payment = self.payment()
        with patch("payments.services.get_payment_provider") as provider:
            provider.return_value.get_order.return_value = self.snapshot(payment, "pending")
            refresh_payment(payment=payment)
            provider.return_value.get_order.return_value = ProviderResult(order_id=payment.provider_order_id, status="success", amount=Decimal("1.00"), currency="BRL")
            with self.assertRaises(ValidationError):
                refresh_payment(payment=payment)
        self.assertFalse(ListingPromotion.objects.exists())

    def test_checkout_and_payment_intent_webhooks_reconcile_same_checkout_once(self):
        payment = self.payment()
        with patch("payments.services.get_payment_provider") as provider:
            provider.return_value.get_order.return_value = self.snapshot(payment)
            for kind, remote_id in [("checkout.session.completed", payment.provider_order_id), ("payment_intent.succeeded", "pi_test")]:
                with transaction.atomic():
                    self.assertTrue(process_billing_event(event_id="evt_" + kind, event_type=kind, data={"id": remote_id, "metadata": {"marketlift_billing_payment_id": str(payment.pk)}}, raw=b"verified-event"))
        payment.refresh_from_db()
        self.assertEqual(payment.provider_order_id, "cs_purchase")
        self.assertEqual(payment.status, "paid")
        self.assertEqual(ListingPromotion.objects.count(), 1)

    def test_homepage_product_is_prioritized_deduplicated_and_market_scoped(self):
        ordinary = self.make_listing("Ordinary featured")
        self.promote(ordinary, "featured")
        self.promote(self.listing, "homepage")
        self.promote(self.listing, "featured")
        foreign = self.make_listing("Other market")
        Listing.objects.filter(pk=foreign.pk).update(country_code="GH")
        self.promote(foreign, "homepage")
        hidden = self.make_listing("Draft", status="draft")
        self.promote(hidden, "homepage")
        result = ListingQuery().featured_listings(limit=8, country_code="BR")
        self.assertEqual([str(item.id) for item in result], [str(self.listing.pk), str(ordinary.pk)])
        self.assertEqual(str(ListingQuery().featured_listings(limit=1, country_code="BR")[0].id), str(self.listing.pk))

    def test_expired_cancelled_and_future_promotions_have_no_badges_or_homepage_placement(self):
        now = timezone.now()
        self.promote(self.listing, "homepage", ends_at=now - timedelta(seconds=1))
        self.promote(self.listing, "featured", cancelled_at=now)
        self.promote(self.listing, "urgent", starts_at=now + timedelta(days=1))
        self.promote(self.listing, "top_search", ends_at=now - timedelta(seconds=1))
        public = listing_to_type(self.listing)
        self.assertFalse(any([public.homepage, public.featured, public.urgent, public.top_search]))
        self.assertEqual(ListingQuery().featured_listings(country_code="BR"), [])

    def test_top_search_boost_respects_expiry_and_explicit_sort(self):
        ordinary = self.make_listing("Newest ordinary")
        self.promote(self.listing, "top_search")
        qs = Listing.objects.filter(pk__in=[ordinary.pk, self.listing.pk])
        self.assertEqual(apply_listing_sort(qs).first().pk, self.listing.pk)
        self.assertEqual(apply_listing_sort(qs, "newest").first().pk, ordinary.pk)
        ListingPromotion.objects.update(ends_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(apply_listing_sort(qs).first().pk, ordinary.pk)

    def test_one_bad_checkout_does_not_block_other_paid_promotions(self):
        first, second = self.payment(reference="first"), self.payment("urgent", "second")
        provider = Mock()
        provider.get_order.side_effect = lambda order: (_ for _ in ()).throw(PaymentProviderError("Unavailable")) if order == first.provider_order_id else self.snapshot(second)
        with patch("payments.tasks.get_payment_provider", return_value=provider):
            result = reconcile_pending_payments()
        second.refresh_from_db()
        self.assertEqual(result, {"checked": 1, "failed": 1})
        self.assertEqual(second.status, "paid")
        self.assertEqual(ListingPromotion.objects.count(), 1)

    def test_signed_async_checkout_failure_is_terminal_without_activating_promotion(self):
        payment = self.payment(reference="async-failed")
        provider = Mock()
        provider.get_order.return_value = ProviderResult(
            order_id=payment.provider_order_id, status="pending", amount=payment.amount, currency=payment.currency,
        )
        with patch("payments.services.get_payment_provider", return_value=provider):
            process_billing_event(event_id="evt_async_failed", event_type="checkout.session.async_payment_failed", raw=b"signed-failure", data={
                "id": payment.provider_order_id, "status": "complete", "payment_status": "unpaid",
                "metadata": {"marketlift_billing_payment_id": str(payment.pk)},
            })
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertFalse(ListingPromotion.objects.exists())
        provider.create_order.assert_not_called()

    def test_old_failure_event_cannot_downgrade_a_current_paid_checkout(self):
        payment = self.payment(reference="async-paid")
        provider = Mock()
        provider.get_order.return_value = self.snapshot(payment)
        with patch("payments.services.get_payment_provider", return_value=provider):
            process_billing_event(event_id="evt_old_async_failed", event_type="checkout.session.async_payment_failed", raw=b"old-signed-failure", data={
                "id": payment.provider_order_id, "status": "complete", "payment_status": "unpaid",
                "metadata": {"marketlift_billing_payment_id": str(payment.pk)},
            })
        payment.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.PAID)
        self.assertEqual(ListingPromotion.objects.count(), 1)

    def test_terminal_checkout_is_not_reopened_by_a_pending_snapshot(self):
        for status in (Payment.Status.FAILED, Payment.Status.CANCELLED):
            with self.subTest(status=status):
                payment = self.payment(reference=f"terminal-{status}")
                payment.status = status
                payment.save()
                provider = Mock()
                provider.get_order.return_value = self.snapshot(payment, "pending")
                with patch("payments.services.get_payment_provider", return_value=provider):
                    refresh_payment(payment=payment)
                payment.refresh_from_db()
                self.assertEqual(payment.status, status)
        self.assertFalse(ListingPromotion.objects.exists())
