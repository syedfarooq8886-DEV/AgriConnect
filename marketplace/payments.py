import hashlib
import hmac
import json
from decimal import Decimal

import razorpay
from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .models import Order, Payment, Refund, Transaction, WebhookEvent


class GatewayConfigurationError(Exception):
    pass


class PaymentVerificationError(Exception):
    pass


def razorpay_client():
    if not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET:
        raise GatewayConfigurationError("Razorpay test credentials are not configured on the server.")
    return razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))


def amount_in_paise(amount):
    return int(Decimal(amount) * 100)


def release_order_stock(order):
    if order.stock_released:
        return
    for item in order.items.select_related("crop"):
        item.crop.__class__.objects.filter(pk=item.crop_id).update(stock_kg=F("stock_kg") + item.quantity_kg)
    order.stock_released = True
    order.save(update_fields=["stock_released", "updated_at"])


def _record_successful_payment(payment, provider_payment_id):
    payment.gateway_payment_id = provider_payment_id
    payment.status = Payment.Status.SUCCESSFUL
    payment.save(update_fields=["gateway_payment_id", "status", "updated_at"])
    if payment.order.status == Order.Status.PENDING_PAYMENT:
        payment.order.status = Order.Status.PAYMENT_SUCCESSFUL
        payment.order.save(update_fields=["status", "updated_at"])
    Transaction.objects.get_or_create(
        provider_transaction_id=provider_payment_id,
        defaults={
            "payment": payment,
            "kind": Transaction.Kind.PAYMENT,
            "amount": payment.amount,
            "status": "successful",
        },
    )


def verify_checkout_payment(order, provider_order_id, provider_payment_id, signature):
    if not settings.RAZORPAY_KEY_SECRET:
        raise GatewayConfigurationError("Razorpay credentials are not configured on the server.")
    if provider_order_id != order.payment.gateway_order_id:
        raise PaymentVerificationError("Payment does not belong to this order.")

    signed_payload = f"{provider_order_id}|{provider_payment_id}".encode("utf-8")
    expected_signature = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode("utf-8"), signed_payload, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_signature, signature):
        raise PaymentVerificationError("Razorpay payment signature is invalid.")

    if order.payment.status == Payment.Status.SUCCESSFUL:
        if order.payment.gateway_payment_id == provider_payment_id:
            return order.payment
        raise PaymentVerificationError("A different payment has already been recorded for this order.")

    try:
        provider_payment = razorpay_client().payment.fetch(provider_payment_id)
    except Exception as exc:
        raise PaymentVerificationError("Razorpay could not confirm the payment. Please try again.") from exc

    if (
        provider_payment.get("order_id") != provider_order_id
        or int(provider_payment.get("amount", -1)) != amount_in_paise(order.total_amount)
        or provider_payment.get("currency") != "INR"
        or provider_payment.get("status") != "captured"
    ):
        raise PaymentVerificationError("Razorpay has not confirmed a captured payment for the full order amount.")

    with transaction.atomic():
        locked_payment = Payment.objects.select_for_update().select_related("order").get(pk=order.payment.pk)
        if locked_payment.status != Payment.Status.SUCCESSFUL:
            _record_successful_payment(locked_payment, provider_payment_id)
        elif locked_payment.gateway_payment_id != provider_payment_id:
            raise PaymentVerificationError("A different payment has already been recorded for this order.")
        return locked_payment


def process_webhook(raw_body, signature, event_id):
    if not settings.RAZORPAY_WEBHOOK_SECRET:
        raise GatewayConfigurationError("Razorpay webhook secret is not configured on the server.")
    expected_signature = hmac.new(
        settings.RAZORPAY_WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_signature, signature or ""):
        raise PaymentVerificationError("Razorpay webhook signature is invalid.")

    payload = json.loads(raw_body)
    event_type = payload.get("event", "")
    if not event_id:
        event_id = hashlib.sha256(raw_body).hexdigest()

    with transaction.atomic():
        event, created = WebhookEvent.objects.get_or_create(
            event_id=event_id, defaults={"event_type": event_type}
        )
        if not created:
            return

        if event_type in ("payment.captured", "payment.failed"):
            entity = payload.get("payload", {}).get("payment", {}).get("entity", {})
            gateway_order_id = entity.get("order_id")
            provider_payment_id = entity.get("id")
            if not gateway_order_id or not provider_payment_id:
                raise PaymentVerificationError("Webhook payment payload is missing its order or payment ID.")
            try:
                payment = Payment.objects.select_for_update().select_related("order").get(
                    gateway_order_id=gateway_order_id
                )
            except Payment.DoesNotExist:
                return

            if event_type == "payment.captured":
                if (
                    int(entity.get("amount", -1)) != amount_in_paise(payment.amount)
                    or entity.get("currency") != payment.currency
                ):
                    raise PaymentVerificationError("Webhook payment amount does not match the order.")
                _record_successful_payment(payment, provider_payment_id)
            elif payment.status == Payment.Status.PENDING:
                payment.status = Payment.Status.FAILED
                payment.save(update_fields=["status", "updated_at"])
                payment.order.status = Order.Status.CANCELLED
                payment.order.save(update_fields=["status", "updated_at"])
                release_order_stock(payment.order)

        elif event_type == "refund.processed":
            entity = payload.get("payload", {}).get("refund", {}).get("entity", {})
            try:
                payment = Payment.objects.select_for_update().select_related("order").get(
                    gateway_payment_id=entity.get("payment_id")
                )
            except Payment.DoesNotExist:
                return
            refund_id = entity.get("id")
            refund_amount = Decimal(entity.get("amount", 0)) / 100
            Refund.objects.get_or_create(
                gateway_refund_id=refund_id,
                defaults={"payment": payment, "amount": refund_amount, "status": entity.get("status", "processed")},
            )
            Transaction.objects.get_or_create(
                provider_transaction_id=refund_id,
                defaults={
                    "payment": payment,
                    "kind": Transaction.Kind.REFUND,
                    "amount": refund_amount,
                    "status": entity.get("status", "processed"),
                },
            )
            refunded_total = sum(payment.refunds.values_list("amount", flat=True), Decimal("0.00"))
            if refunded_total >= payment.amount:
                payment.status = Payment.Status.REFUNDED
                payment.save(update_fields=["status", "updated_at"])
                payment.order.status = Order.Status.REFUNDED
                payment.order.save(update_fields=["status", "updated_at"])

        event.processed_at = timezone.now()
        event.save(update_fields=["processed_at"])
