import hashlib
import hmac
import json
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Cart, CartItem, Crop, Order, OrderItem, Payment, Profile, Transaction


@override_settings(
    RAZORPAY_KEY_ID="rzp_test_demo",
    RAZORPAY_KEY_SECRET="test_secret",
    RAZORPAY_WEBHOOK_SECRET="webhook_secret",
)
class MarketplaceFlowTests(TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user(username="buyer", password="correct-horse")
        Profile.objects.create(user=self.buyer, role=Profile.Role.BUYER, phone="9876543210")
        self.farmer = User.objects.create_user(username="farmer", password="correct-horse")
        Profile.objects.create(user=self.farmer, role=Profile.Role.FARMER, phone="9876543211")
        self.crop = Crop.objects.create(
            farmer=self.farmer,
            name="Tomatoes",
            price_per_kg="30.00",
            stock_kg=10,
        )

    def test_cart_rejects_quantity_above_current_stock(self):
        self.client.force_login(self.buyer)
        cart = Cart.objects.create(buyer=self.buyer)
        CartItem.objects.create(cart=cart, crop=self.crop, quantity_kg=2)

        response = self.client.post(
            reverse("update_cart_item", args=[cart.items.get().pk]),
            {"quantity_kg": 11},
        )

        self.assertRedirects(response, reverse("cart"))
        self.assertEqual(cart.items.get().quantity_kg, 2)

    def test_checkout_reserves_stock_and_creates_gateway_order(self):
        cart = Cart.objects.create(buyer=self.buyer)
        CartItem.objects.create(cart=cart, crop=self.crop, quantity_kg=3)
        self.client.force_login(self.buyer)
        gateway = patch("marketplace.views.razorpay_client").start()
        gateway.return_value.order.create.return_value = {
            "id": "order_test_123",
            "amount": 9000,
            "currency": "INR",
        }
        self.addCleanup(patch.stopall)

        response = self.client.post(
            reverse("checkout"),
            {"delivery_address": "12 Farm Road, Pune", "contact_number": "9876543210"},
        )

        order = Order.objects.get()
        self.assertRedirects(response, reverse("payment_page", args=[order.number]))
        self.assertEqual(order.total_amount, 90)
        self.assertEqual(order.payment.gateway_order_id, "order_test_123")
        self.assertEqual(self.crop.__class__.objects.get(pk=self.crop.pk).stock_kg, 7)
        self.assertFalse(cart.items.exists())

    def test_payment_signature_and_captured_amount_are_verified_server_side(self):
        order, payment = self.create_pending_order()
        self.client.force_login(self.buyer)
        gateway = patch("marketplace.payments.razorpay_client").start()
        gateway.return_value.payment.fetch.return_value = {
            "id": "pay_test_123",
            "order_id": payment.gateway_order_id,
            "amount": 9000,
            "currency": "INR",
            "status": "captured",
        }
        self.addCleanup(patch.stopall)
        signature = hmac.new(
            b"test_secret",
            f"{payment.gateway_order_id}|pay_test_123".encode(),
            hashlib.sha256,
        ).hexdigest()

        endpoint = reverse("verify_payment", args=[order.number])
        request_data = json.dumps(
            {
                "razorpay_order_id": payment.gateway_order_id,
                "razorpay_payment_id": "pay_test_123",
                "razorpay_signature": signature,
            }
        )
        response = self.client.post(endpoint, data=request_data, content_type="application/json")
        repeated_response = self.client.post(endpoint, data=request_data, content_type="application/json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(repeated_response.status_code, 200)
        payment.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.SUCCESSFUL)
        self.assertEqual(order.status, Order.Status.PAYMENT_SUCCESSFUL)
        self.assertEqual(Transaction.objects.filter(payment=payment).count(), 1)
        gateway.return_value.payment.fetch.assert_called_once_with("pay_test_123")

    def test_webhook_signature_and_event_id_make_capture_idempotent(self):
        order, payment = self.create_pending_order()
        payload = json.dumps(
            {
                "event": "payment.captured",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": "pay_webhook_123",
                            "order_id": payment.gateway_order_id,
                            "amount": 9000,
                            "currency": "INR",
                        }
                    }
                },
            }
        ).encode()
        signature = hmac.new(b"webhook_secret", payload, hashlib.sha256).hexdigest()
        url = reverse("razorpay_webhook")

        first = self.client.post(
            url,
            data=payload,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
            HTTP_X_RAZORPAY_EVENT_ID="evt_test_1",
        )
        second = self.client.post(
            url,
            data=payload,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
            HTTP_X_RAZORPAY_EVENT_ID="evt_test_1",
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(Transaction.objects.filter(payment=payment).count(), 1)
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.PAYMENT_SUCCESSFUL)

    def test_invalid_webhook_signature_is_rejected(self):
        response = self.client.post(
            reverse("razorpay_webhook"),
            data=b'{"event":"payment.captured"}',
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE="invalid",
        )
        self.assertEqual(response.status_code, 400)

    def test_payment_failure_webhook_marks_order_cancelled_and_releases_stock(self):
        order, payment = self.create_pending_order()
        self.crop.stock_kg = 7
        self.crop.save(update_fields=["stock_kg"])
        payload = json.dumps(
            {
                "event": "payment.failed",
                "payload": {
                    "payment": {
                        "entity": {
                            "id": "pay_failed_123",
                            "order_id": payment.gateway_order_id,
                        }
                    }
                },
            }
        ).encode()
        signature = hmac.new(b"webhook_secret", payload, hashlib.sha256).hexdigest()

        response = self.client.post(
            reverse("razorpay_webhook"),
            data=payload,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
            HTTP_X_RAZORPAY_EVENT_ID="evt_failed_1",
        )

        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        order.refresh_from_db()
        self.crop.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.FAILED)
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertEqual(self.crop.stock_kg, 10)

    def test_processed_refund_updates_payment_and_order(self):
        order, payment = self.create_pending_order()
        payment.status = Payment.Status.SUCCESSFUL
        payment.gateway_payment_id = "pay_refunded_123"
        payment.save()
        order.status = Order.Status.PAYMENT_SUCCESSFUL
        order.save()
        payload = json.dumps(
            {
                "event": "refund.processed",
                "payload": {
                    "refund": {
                        "entity": {
                            "id": "rfnd_test_123",
                            "payment_id": payment.gateway_payment_id,
                            "amount": 9000,
                            "status": "processed",
                        }
                    }
                },
            }
        ).encode()
        signature = hmac.new(b"webhook_secret", payload, hashlib.sha256).hexdigest()

        response = self.client.post(
            reverse("razorpay_webhook"),
            data=payload,
            content_type="application/json",
            HTTP_X_RAZORPAY_SIGNATURE=signature,
            HTTP_X_RAZORPAY_EVENT_ID="evt_refund_1",
        )

        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        order.refresh_from_db()
        self.assertEqual(payment.status, Payment.Status.REFUNDED)
        self.assertEqual(order.status, Order.Status.REFUNDED)
        self.assertEqual(Transaction.objects.filter(payment=payment, kind=Transaction.Kind.REFUND).count(), 1)

    def test_marketplace_and_both_dashboards_render(self):
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        self.client.force_login(self.buyer)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)
        self.client.force_login(self.farmer)
        self.assertEqual(self.client.get(reverse("dashboard")).status_code, 200)

    def test_checkout_payment_order_and_invoice_pages_render(self):
        cart = Cart.objects.create(buyer=self.buyer)
        CartItem.objects.create(cart=cart, crop=self.crop, quantity_kg=1)
        order, _ = self.create_pending_order()
        order.delivery_address = "<script>alert(1)</script>"
        order.save(update_fields=["delivery_address"])
        self.client.force_login(self.buyer)

        self.assertEqual(self.client.get(reverse("checkout")).status_code, 200)
        self.assertEqual(self.client.get(reverse("payment_page", args=[order.number])).status_code, 200)
        invoice_response = self.client.get(reverse("invoice", args=[order.number]))

        self.assertEqual(invoice_response.status_code, 200)
        self.assertIn("attachment;", invoice_response["Content-Disposition"])
        self.assertIn("&lt;script&gt;", invoice_response.content.decode())
        self.assertNotIn("<script>alert(1)</script>", invoice_response.content.decode())

    def test_buyer_cancellation_releases_reserved_inventory_once(self):
        order, _ = self.create_pending_order()
        self.crop.refresh_from_db()
        self.crop.stock_kg = 7
        self.crop.save(update_fields=["stock_kg"])
        self.client.force_login(self.buyer)

        response = self.client.post(reverse("cancel_order", args=[order.number]))

        self.assertRedirects(response, reverse("order_detail", args=[order.number]))
        order.refresh_from_db()
        self.crop.refresh_from_db()
        self.assertEqual(order.status, Order.Status.CANCELLED)
        self.assertTrue(order.stock_released)
        self.assertEqual(self.crop.stock_kg, 10)

    def create_pending_order(self):
        order = Order.objects.create(
            buyer=self.buyer,
            delivery_address="12 Farm Road, Pune",
            contact_number="9876543210",
            subtotal="90.00",
            total_amount="90.00",
        )
        OrderItem.objects.create(
            order=order,
            crop=self.crop,
            farmer=self.farmer,
            crop_name="Tomatoes",
            quantity_kg=3,
            price_per_kg="30.00",
            subtotal="90.00",
        )
        payment = Payment.objects.create(
            order=order,
            gateway_order_id=f"order_{order.number}",
            amount="90.00",
        )
        return order, payment
