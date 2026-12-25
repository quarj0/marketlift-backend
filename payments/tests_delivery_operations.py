from datetime import timedelta
from uuid import uuid4

from django.test import Client, override_settings
from django.utils import timezone

from commerce.delivery_services import set_delivery_rider_access
from commerce.delivery_operations import purge_delivery_locations
from commerce.models import (
    CommercePayment,
    DeliveryAssignment,
    DeliveryConfirmationAttempt,
    Order,
    Settlement,
    Shipment,
)
from payments.delivery_models import DeliveryDispatchHistory
from marketlift.admin_test_helpers import enable_admin_client_session
from .tests_delivery_security import RiderDeliverySecurityTests


@override_settings(ALLOWED_HOSTS=["testserver"])
class DeliveryOperationsTests(RiderDeliverySecurityTests):
    def client_for(self, user=None, *, admin=False):
        client = Client(enforce_csrf_checks=True)
        if admin:
            enable_admin_client_session(client, user)
            client.defaults["HTTP_X_MARKETLIFT_SURFACE"] = "admin"
        elif user:
            client.force_login(user)
        client.defaults["HTTP_X_CSRFTOKEN"] = client.get("/api/v1/auth/csrf/").json()[
            "csrfToken"
        ]
        return client

    def api(self, client, path, *, method="get", data=None, expected=200, **kwargs):
        url = "/api/v1/delivery/" + path
        call = getattr(client, method)
        resp = (
            call(
                url,
                data=data or {} if method != "get" else None,
                content_type="application/json",
                **kwargs,
            )
            if method != "get"
            else call(url, **kwargs)
        )
        self.assertEqual(resp.status_code, expected, resp.content[:500])
        self.assertEqual(resp.headers.get("Cache-Control"), "private, no-store")
        return resp.json()

    def prep(self):
        order, shipment = self.make_local_order()
        rider = self.assign(order)
        assignment = DeliveryAssignment.objects.get(shipment=shipment)
        return order, shipment, rider, assignment.dispatch_id

    def mutate(self, client, dispatch_id, action, *, data=None, expected=200, **kwargs):
        return self.api(
            client,
            f"assignments/{dispatch_id}/{action}/",
            method="post",
            data=data,
            expected=expected,
            **kwargs,
        )

    def test_onboarding_cannot_elevate_and_admin_scope(self):
        anon, buyer = self.client_for(), self.client_for(self.buyer)
        self.api(anon, "me/", expected=401)
        self.assertEqual(self.api(buyer, "me/")["onboarding_status"], "not_started")
        self.assertFalse(
            self.api(buyer, "onboarding/", method="post", expected=201)["active"]
        )
        self.api(buyer, "assignments/", expected=403)
        self.api(
            buyer,
            "availability/",
            method="patch",
            data={"available": True},
            expected=403,
        )
        self.api(
            buyer,
            f"admin/riders/{self.buyer.pk}/activate/",
            method="post",
            data={"active": True},
            expected=403,
        )
        ordinary_admin = self.client_for(self.admin)
        self.api(ordinary_admin, "admin/riders/", expected=403)
        staff = self.client_for(self.admin, admin=True)
        self.assertTrue(
            self.api(
                staff,
                f"admin/riders/{self.rider_user.pk}/activate/",
                method="post",
                data={"active": True},
            )["active"]
        )
        rider = self.client_for(self.rider_user)
        self.assertTrue(
            self.api(rider, "availability/", method="patch", data={"available": True})[
                "available"
            ]
        )
        self.assertTrue(
            self.api(staff, "admin/riders/")["results"][0]["active"]
            or any(x["active"] for x in self.api(staff, "admin/riders/")["results"])
        )
        self.api(staff, "assignments/", expected=403)
        self.api(
            staff,
            f"admin/riders/{self.buyer.pk}/activate/",
            method="post",
            data={"active": False},
        )
        self.assertEqual(self.api(buyer, "me/")["onboarding_status"], "inactive")
        self.assertEqual(
            self.api(buyer, "onboarding/", method="post")["onboarding_status"],
            "inactive",
        )

    def test_csrf_scope_least_privilege_and_legacy_graphql(self):
        order, _, _, dispatch_id = self.prep()
        CommercePayment.objects.filter(order=order).update(
            checkout_data={"access_code": "synthetic-secret"}
        )
        set_delivery_rider_access(user=self.other_user, actor=self.admin, active=True)
        rider, other = self.client_for(self.rider_user), self.client_for(
            self.other_user
        )
        self.api(other, f"assignments/{dispatch_id}/", expected=404)
        self.mutate(other, dispatch_id, "accept", expected=404)
        response = self.api(rider, "assignments/?limit=1&offset=0")
        self.assertEqual(response["count"], 1)
        row = response["results"][0]
        self.assertEqual(row["id"], str(dispatch_id))
        self.assertEqual(row["shipping_address"]["street"], "Rua Segura")
        for key in (
            "payment",
            "settlement",
            "delivery_pin",
            "marketplace_fee_cents",
            "buyer_id",
        ):
            self.assertNotIn(key, row)
        self.assertEqual(
            self.api(rider, "assignments/?limit=1&offset=1")["results"], []
        )
        self.api(rider, "assignments/?limit=101", expected=400)
        bad = rider.post(
            f"/api/v1/delivery/assignments/{dispatch_id}/accept/",
            {},
            content_type="application/json",
            HTTP_X_CSRFTOKEN="",
        )
        self.assertEqual(bad.status_code, 403)
        gql = rider.post(
            "/graphql/",
            {
                "query": "{myDeliveryOrders { payment { checkoutData } settlement {amountCents} marketplaceFeeCents buyerId listingSnapshot shipment{deliveryPin}}}"
            },
            content_type="application/json",
        ).json()
        self.assertNotIn("errors", gql, gql)
        legacy = gql["data"]["myDeliveryOrders"][0]
        self.assertIsNone(legacy["payment"])
        self.assertIsNone(legacy["settlement"])
        self.assertIsNone(legacy["shipment"]["deliveryPin"])
        self.assertEqual(legacy["marketplaceFeeCents"], 0)
        self.assertEqual(legacy["buyerId"], "")
        self.assertEqual(legacy["listingSnapshot"], {"title": "Delivered item"})

    def test_lifecycle_pin_and_location_scope_and_retention(self):
        order, shipment, _, dispatch_id = self.prep()
        rider, buyer, seller, foreign = [
            self.client_for(x)
            for x in (self.rider_user, self.buyer, self.seller_user, self.other_user)
        ]
        path = f"orders/{order.id}/progress/"
        self.api(foreign, path, expected=404)
        self.mutate(rider, dispatch_id, "start", expected=409)
        self.mutate(rider, dispatch_id, "location", data={}, expected=409)
        self.assertEqual(self.mutate(rider, dispatch_id, "accept")["state"], "accepted")
        self.assertEqual(self.mutate(rider, dispatch_id, "accept")["state"], "accepted")
        self.assertEqual(
            self.mutate(rider, dispatch_id, "start")["state"], "out_for_delivery"
        )
        self.assertEqual(
            self.mutate(rider, dispatch_id, "start")["state"], "out_for_delivery"
        )
        stamp = timezone.now()
        loc = {
            "latitude": -14.85,
            "longitude": -40.84,
            "recorded_at": stamp.isoformat(),
        }
        self.mutate(rider, dispatch_id, "location", data=loc)
        self.mutate(rider, dispatch_id, "location", data=loc)
        self.mutate(
            rider, dispatch_id, "location", data={**loc, "latitude": 95}, expected=409
        )
        self.mutate(
            rider,
            dispatch_id,
            "location",
            data={**loc, "latitude": 10**500},
            expected=409,
        )
        self.mutate(
            rider,
            dispatch_id,
            "location",
            data={**loc, "recorded_at": (stamp - timedelta(hours=2)).isoformat()},
            expected=409,
        )
        self.assertIsNone(self.api(seller, path)["latest_location"])
        self.assertEqual(self.api(buyer, path)["latest_location"]["latitude"], -14.85)
        DeliveryAssignment.objects.filter(dispatch_id=dispatch_id).update(
            latest_location_at=stamp - timedelta(hours=2)
        )
        self.assertIsNone(self.api(buyer, path)["latest_location"])
        self.assertEqual(purge_delivery_locations(), 1)
        key = str(uuid4())
        self.mutate(
            rider,
            dispatch_id,
            "complete",
            data={"pin": "000000"},
            expected=409,
            HTTP_IDEMPOTENCY_KEY=key,
        )
        self.mutate(
            rider,
            dispatch_id,
            "complete",
            data={"pin": "000000"},
            expected=409,
            HTTP_IDEMPOTENCY_KEY=key,
        )
        self.assertEqual(
            DeliveryConfirmationAttempt.objects.filter(
                assignment__dispatch_id=dispatch_id, success=False
            ).count(),
            1,
        )
        self.assertEqual(
            self.mutate(rider, dispatch_id, "complete", data={"pin": "123456"})[
                "state"
            ],
            "delivered",
        )
        self.assertEqual(
            self.mutate(rider, dispatch_id, "complete", data={"pin": "123456"})[
                "state"
            ],
            "delivered",
        )
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.assertEqual(order.status, Order.Status.DELIVERED)
        self.assertIsNotNone(Settlement.objects.get(order=order).release_after)
        self.assertEqual(
            DeliveryConfirmationAttempt.objects.filter(
                assignment__shipment=shipment, success=True
            ).count(),
            1,
        )
        self.assertIsNone(self.api(buyer, path)["latest_location"])
        history = self.api(rider, "assignments/?history=1")["results"]
        self.assertEqual(history[0]["state"], "delivered")
        self.assertEqual(history[0]["shipping_address"], {})
        self.assertEqual(history[0]["allowed_actions"], [])
        self.mutate(rider, dispatch_id, "location", data=loc, expected=409)

    def test_return_reassignment_stale_dispatch_and_no_settlement(self):
        order, shipment, rider, old_dispatch = self.prep()
        courier, admin = self.client_for(self.rider_user), self.client_for(
            self.admin, admin=True
        )
        self.mutate(courier, old_dispatch, "accept")
        self.mutate(courier, old_dispatch, "start")
        self.mutate(
            courier, old_dispatch, "exception", data={"reason": "recipient_unavailable"}
        )
        self.mutate(
            courier, old_dispatch, "complete", data={"pin": "123456"}, expected=409
        )
        self.api(
            admin,
            "admin/assign/",
            method="post",
            data={"order_id": str(order.pk), "rider_id": str(rider.pk)},
            expected=409,
        )
        self.api(admin, f"admin/assignments/{old_dispatch}/resume/", method="post")
        self.mutate(
            courier, old_dispatch, "exception", data={"reason": "address_problem"}
        )
        self.assertEqual(
            self.mutate(courier, old_dispatch, "return")["state"], "returned"
        )
        self.assertEqual(
            self.mutate(courier, old_dispatch, "return")["state"], "returned"
        )
        order.refresh_from_db()
        shipment.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PROCESSING)
        self.assertEqual(shipment.status, Shipment.Status.FAILED)
        self.assertIsNone(Settlement.objects.get(order=order).release_after)
        new = self.api(
            admin,
            "admin/assign/",
            method="post",
            data={"order_id": str(order.pk), "rider_id": str(rider.pk)},
        )
        self.assertNotEqual(new["id"], str(old_dispatch))
        self.mutate(courier, old_dispatch, "accept", expected=404)
        self.assertEqual(
            self.api(courier, f"assignments/{old_dispatch}/")["state"], "returned"
        )
        self.assertEqual(
            self.api(courier, f"assignments/{old_dispatch}/")["shipping_address"], {}
        )
        self.assertEqual(
            DeliveryDispatchHistory.objects.filter(dispatch_id=old_dispatch).count(), 1
        )
        self.assertEqual(
            self.mutate(courier, new["id"], "decline")["state"], "declined"
        )

    def test_admin_archive_and_payment_dispute_custody(self):
        from commerce.services import release_due_settlements

        order, shipment, rider_model, old_dispatch = self.prep()
        courier = self.client_for(self.rider_user)
        admin = self.client_for(self.admin, admin=True)
        self.mutate(courier, old_dispatch, "accept")
        self.mutate(courier, old_dispatch, "start")
        self.mutate(
            courier, old_dispatch, "exception", data={"reason": "vehicle_problem"}
        )
        from commerce.graphql.mappers import order_to_type

        order.refresh_from_db()
        self.assertIsNone(order_to_type(order, buyer_view=True).shipment.delivery_pin)
        # A dispute/refund may happen while physical custody still exists.
        Order.objects.filter(pk=order.pk).update(status=Order.Status.DISPUTED)
        Settlement.objects.filter(order=order).update(
            release_after=timezone.now() - timedelta(minutes=1)
        )
        self.assertEqual(release_due_settlements(), 0)
        self.assertEqual(
            Settlement.objects.get(order=order).status, Settlement.Status.HELD
        )
        self.api(
            admin,
            f"admin/riders/{self.rider_user.pk}/activate/",
            method="post",
            data={"active": False},
            expected=409,
        )
        self.assertEqual(
            self.api(courier, f"assignments/{old_dispatch}/")["allowed_actions"],
            ["return"],
        )
        self.assertEqual(
            self.api(courier, f"assignments/{old_dispatch}/")["shipping_address"], {}
        )
        self.api(
            admin,
            f"admin/assignments/{old_dispatch}/confirm_return/",
            method="post",
            data={"reason": "Parcel physically returned to seller."},
        )
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.DISPUTED)
        self.assertEqual(release_due_settlements(), 0)
        historic = self.api(admin, "admin/assignments/?history=1")["results"][0]
        self.assertEqual(historic["id"], str(old_dispatch))
        self.assertEqual(historic["exception_reason"], "vehicle_problem")
        self.assertEqual(historic["state"], "returned")
        self.assertEqual(historic["shipping_address"], {})
        self.assertEqual(historic["rider_id"], str(rider_model.id))

    def test_explicit_pickup_address_rotates_dispatch_and_is_scrubbed(self):
        order, _, rider, old_dispatch = self.prep()
        admin = self.client_for(self.admin, admin=True)
        courier = self.client_for(self.rider_user)
        data = {
            "order_id": str(order.pk),
            "rider_id": str(rider.pk),
            "pickup_address": "Rua Pickup 42",
        }
        updated = self.api(admin, "admin/assign/", method="post", data=data)
        self.assertNotEqual(updated["id"], str(old_dispatch))
        replay = self.api(admin, "admin/assign/", method="post", data=data)
        self.assertEqual(updated["id"], replay["id"])
        self.assertEqual(
            self.api(courier, f"assignments/{updated['id']}/")["pickup_address"],
            "Rua Pickup 42",
        )
        self.assertIsNone(
            self.api(courier, f"assignments/{old_dispatch}/")["pickup_address"]
        )
        self.mutate(courier, updated["id"], "accept")
        self.assertIsNone(
            self.mutate(courier, updated["id"], "start")["pickup_address"]
        )
        self.assertEqual(
            DeliveryAssignment.objects.get(dispatch_id=updated["id"]).pickup_address, ""
        )

    def test_fences_own_order_revoked_unpaid_and_settlement(self):
        order, shipment, _, dispatch_id = self.prep()
        admin = self.client_for(self.admin, admin=True)
        buyer_rider = set_delivery_rider_access(
            user=self.buyer, actor=self.admin, active=True
        )
        seller_rider = set_delivery_rider_access(
            user=self.seller_user, actor=self.admin, active=True
        )
        for actor in (buyer_rider, seller_rider):
            self.api(
                admin,
                "admin/assign/",
                method="post",
                data={"order_id": str(order.pk), "rider_id": str(actor.pk)},
                expected=409,
            )
        rider = self.client_for(self.rider_user)
        Settlement.objects.filter(order=order).update(status=Settlement.Status.BLOCKED)
        self.mutate(rider, dispatch_id, "accept", expected=409)
        self.assertEqual(
            self.api(rider, f"assignments/{dispatch_id}/")["shipping_address"], {}
        )
        Settlement.objects.filter(order=order).update(status=Settlement.Status.HELD)
        CommercePayment.objects.filter(order=order).update(
            status=CommercePayment.Status.PENDING
        )
        self.mutate(rider, dispatch_id, "accept", expected=409)
        self.assertEqual(self.api(rider, "assignments/")["count"], 0)
        CommercePayment.objects.filter(order=order).update(
            status=CommercePayment.Status.APPROVED
        )
        set_delivery_rider_access(user=self.rider_user, actor=self.admin, active=False)
        self.mutate(rider, dispatch_id, "accept", expected=403)
        self.api(rider, f"assignments/{dispatch_id}/", expected=403)


from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from django.core.exceptions import ValidationError
from django.db import connection, close_old_connections
from django.test import TransactionTestCase
from commerce.delivery_services import start_rider_delivery, confirm_rider_delivery_pin


class DeliveryConcurrencyTests(TransactionTestCase):
    setUp = RiderDeliverySecurityTests.setUp
    make_local_order = RiderDeliverySecurityTests.make_local_order
    assign = RiderDeliverySecurityTests.assign

    def race(self, *operations):
        if connection.vendor != "postgresql":
            self.skipTest("Row-lock correctness requires PostgreSQL")
        barrier = Barrier(len(operations))

        def worker(operation):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                operation()
                return True
            except ValidationError:
                return False
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            futures = [pool.submit(worker, operation) for operation in operations]
            return [future.result(timeout=30) for future in futures]

    def test_concurrent_revoke_and_start_never_leave_inactive_custodian(self):
        order, _ = self.make_local_order()
        rider = self.assign(order)
        result = self.race(
            lambda: start_rider_delivery(order=order, rider_user=self.rider_user),
            lambda: set_delivery_rider_access(
                user=self.rider_user, actor=self.admin, active=False
            ),
        )
        self.assertEqual(sum(result), 1)
        order.refresh_from_db()
        rider.refresh_from_db()
        if order.status == Order.Status.OUT_FOR_DELIVERY:
            self.assertTrue(rider.active)
        else:
            self.assertFalse(rider.active)

    def test_concurrent_pin_replay_creates_one_confirmation(self):
        order, shipment = self.make_local_order()
        self.assign(order)
        start_rider_delivery(order=order, rider_user=self.rider_user)
        key = uuid4()

        def invalid():
            confirm_rider_delivery_pin(
                order=order,
                rider_user=self.rider_user,
                delivery_pin="000000",
                request_id=key,
            )

        self.assertEqual(self.race(invalid, invalid), [False, False])
        self.assertEqual(
            DeliveryConfirmationAttempt.objects.filter(
                assignment__shipment=shipment, success=False
            ).count(),
            1,
        )

        def valid():
            confirm_rider_delivery_pin(
                order=order, rider_user=self.rider_user, delivery_pin="123456"
            )

        self.assertEqual(self.race(valid, valid), [True, True])
        self.assertEqual(
            DeliveryConfirmationAttempt.objects.filter(
                assignment__shipment=shipment, success=True
            ).count(),
            1,
        )
        self.assertEqual(
            DeliveryDispatchHistory.objects.filter(
                order=order, state="delivered"
            ).count(),
            1,
        )

    def test_populated_migration_preserves_dispatch_identity_and_unknown_times(self):
        from django.db.migrations.executor import MigrationExecutor

        first, _ = self.make_local_order()
        second, _ = self.make_local_order()
        self.assign(first)
        self.assign(second)
        start_rider_delivery(order=second, rider_user=self.rider_user)
        ids = list(
            DeliveryAssignment.objects.filter(
                shipment__order__in=[first, second]
            ).values_list("pk", flat=True)
        )
        executor = MigrationExecutor(connection)
        executor.migrate([("payments", "0008_ghana_commerce_methods")])
        try:
            executor = MigrationExecutor(connection)
            executor.migrate([("payments", "0009_delivery_dispatch_operations")])
            rows = DeliveryAssignment.objects.filter(pk__in=ids).order_by("dispatch_id")
            self.assertEqual({row.dispatch_id for row in rows}, set(ids))
            self.assertEqual(
                {row.state for row in rows}, {"assigned", "out_for_delivery"}
            )
            self.assertTrue(all(row.started_at is None for row in rows))
        finally:
            MigrationExecutor(connection).migrate(
                [("payments", "0009_delivery_dispatch_operations")]
            )
