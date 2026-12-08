import json
import logging
from decimal import Decimal

from django.contrib import messages
from django.conf import settings
from django.contrib.auth import login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.db import transaction
from django.db.models import F, Sum
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .forms import CartQuantityForm, CheckoutForm, CropForm, RegistrationForm
from .models import Cart, CartItem, Crop, Order, OrderItem, Payment, Profile, Transaction
from .payments import (
    GatewayConfigurationError,
    PaymentVerificationError,
    amount_in_paise,
    process_webhook,
    razorpay_client,
    release_order_stock,
    verify_checkout_payment,
)

logger = logging.getLogger(__name__)


def user_role(user):
    profile, _ = Profile.objects.get_or_create(user=user)
    return profile.role


def buyer_required(view_func):
    @login_required
    def wrapped(request, *args, **kwargs):
        if user_role(request.user) != Profile.Role.BUYER:
            messages.error(request, "This page is available to buyer accounts.")
            return redirect("dashboard")
        return view_func(request, *args, **kwargs)
    return wrapped


def farmer_required(view_func):
    @login_required
    def wrapped(request, *args, **kwargs):
        if user_role(request.user) != Profile.Role.FARMER:
            messages.error(request, "This page is available to farmer accounts.")
            return redirect("dashboard")
        return view_func(request, *args, **kwargs)
    return wrapped


def home(request):
    crops = Crop.objects.filter(is_available=True, stock_kg__gt=0).select_related("farmer", "farmer__profile")
    return render(request, "marketplace/home.html", {"crops": crops})


def register(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    form = RegistrationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        Profile.objects.create(user=user, role=form.cleaned_data["role"], phone=form.cleaned_data["phone"])
        login(request, user)
        return redirect("dashboard")
    return render(request, "marketplace/register.html", {"form": form})


def login_view(request):
    if request.user.is_authenticated:
        return redirect("dashboard")
    form = AuthenticationForm(request, data=request.POST or None)
    if request.method == "POST" and form.is_valid():
        login(request, form.get_user())
        next_url = request.POST.get("next") or request.GET.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            return redirect(next_url)
        return redirect("dashboard")
    return render(request, "marketplace/login.html", {"form": form})


@login_required
def logout_view(request):
    if request.method == "POST":
        logout(request)
    return redirect("home")


@login_required
def dashboard(request):
    if user_role(request.user) == Profile.Role.FARMER:
        return farmer_dashboard(request)
    return buyer_dashboard(request)


def buyer_dashboard(request):
    orders = Order.objects.filter(buyer=request.user).prefetch_related("items", "items__farmer", "payment").order_by("-created_at")
    payments = Payment.objects.filter(order__buyer=request.user).prefetch_related("transactions").order_by("-created_at")
    return render(request, "marketplace/buyer_dashboard.html", {"orders": orders, "payments": payments})


def farmer_dashboard(request):
    if request.method == "POST":
        form = CropForm(request.POST)
        if form.is_valid():
            crop = form.save(commit=False)
            crop.farmer = request.user
            crop.save()
            messages.success(request, "Crop listing added.")
            return redirect("dashboard")
    else:
        form = CropForm()

    items = OrderItem.objects.filter(farmer=request.user).select_related("order", "order__buyer", "crop").order_by("-order__created_at")
    order_ids = items.values_list("order_id", flat=True).distinct()
    orders = Order.objects.filter(pk__in=order_ids).prefetch_related("items", "payment").order_by("-created_at")
    completed = Order.objects.filter(pk__in=order_ids, status=Order.Status.DELIVERED)
    total_sales = completed.aggregate(total=Sum("total_amount"))["total"] or Decimal("0.00")
    new_order_count = Order.objects.filter(
        pk__in=order_ids, status=Order.Status.PAYMENT_SUCCESSFUL
    ).count()
    accepted_order_count = Order.objects.filter(
        pk__in=order_ids,
        status__in=[
            Order.Status.CONFIRMED,
            Order.Status.PROCESSING,
            Order.Status.READY_FOR_DELIVERY,
            Order.Status.SHIPPED,
        ],
    ).count()
    payments = Payment.objects.filter(order_id__in=order_ids).prefetch_related("transactions").order_by("-created_at")
    crops = Crop.objects.filter(farmer=request.user)
    return render(
        request,
        "marketplace/farmer_dashboard.html",
        {
            "form": form,
            "orders": orders,
            "payments": payments,
            "crops": crops,
            "total_sales": total_sales,
            "new_order_count": new_order_count,
            "accepted_order_count": accepted_order_count,
            "completed_order_count": completed.count(),
        },
    )


@buyer_required
@require_POST
def add_to_cart(request, crop_id):
    crop = get_object_or_404(Crop, pk=crop_id, is_available=True)
    try:
        quantity = int(request.POST.get("quantity", "1"))
    except (TypeError, ValueError):
        messages.error(request, "Enter a valid quantity.")
        return redirect("home")
    if quantity < 1:
        messages.error(request, "Quantity must be at least 1 kg.")
        return redirect("home")
    cart, _ = Cart.objects.get_or_create(buyer=request.user)
    with transaction.atomic():
        cart_item = CartItem.objects.select_for_update().filter(cart=cart, crop=crop).first()
        new_quantity = quantity + (cart_item.quantity_kg if cart_item else 0)
        if new_quantity > crop.stock_kg:
            messages.error(request, "That quantity is not currently available.")
            return redirect("home")
        if cart_item:
            cart_item.quantity_kg = new_quantity
            cart_item.save(update_fields=["quantity_kg"])
        else:
            has_different_farmer = CartItem.objects.filter(cart=cart).exclude(crop__farmer=crop.farmer).exists()
            if has_different_farmer:
                messages.error(request, "Your cart can contain crops from one farm at a time. Empty it before choosing another farmer.")
                return redirect("cart")
            CartItem.objects.create(cart=cart, crop=crop, quantity_kg=quantity)
    messages.success(request, "Crop added to your cart.")
    return redirect("cart")


@buyer_required
def cart_view(request):
    cart, _ = Cart.objects.get_or_create(buyer=request.user)
    items = list(cart.items.select_related("crop", "crop__farmer"))
    subtotal = sum((item.subtotal for item in items), Decimal("0.00"))
    return render(request, "marketplace/cart.html", {"cart": cart, "items": items, "subtotal": subtotal})


@buyer_required
@require_POST
def update_cart_item(request, item_id):
    cart_item = get_object_or_404(CartItem, pk=item_id, cart__buyer=request.user)
    form = CartQuantityForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter a valid quantity.")
    else:
        quantity = form.cleaned_data["quantity_kg"]
        if quantity == 0:
            cart_item.delete()
            messages.success(request, "Crop removed from your cart.")
        elif quantity > cart_item.crop.stock_kg:
            messages.error(request, f"Only {cart_item.crop.stock_kg} kg is currently available.")
        else:
            cart_item.quantity_kg = quantity
            cart_item.save(update_fields=["quantity_kg"])
            messages.success(request, "Cart updated.")
    return redirect("cart")


@buyer_required
@require_POST
def remove_cart_item(request, item_id):
    get_object_or_404(CartItem, pk=item_id, cart__buyer=request.user).delete()
    messages.success(request, "Crop removed from your cart.")
    return redirect("cart")


@buyer_required
def checkout(request):
    cart = Cart.objects.filter(buyer=request.user).first()
    items = list(cart.items.select_related("crop", "crop__farmer") if cart else [])
    if not items:
        messages.info(request, "Your cart is empty.")
        return redirect("cart")
    total = sum((item.subtotal for item in items), Decimal("0.00"))
    profile, _ = Profile.objects.get_or_create(user=request.user)
    form = CheckoutForm(request.POST or None, initial={"contact_number": profile.phone})
    if request.method == "POST" and form.is_valid():
        if len({item.crop.farmer_id for item in items}) != 1:
            form.add_error(None, "Please keep crops from one farm in your cart and try again.")
            return render(request, "marketplace/checkout.html", {"form": form, "items": items, "total": total})
        try:
            client = razorpay_client()
            with transaction.atomic():
                locked_cart = Cart.objects.select_for_update().get(pk=cart.pk)
                locked_items = list(locked_cart.items.select_for_update().select_related("crop"))
                if not locked_items:
                    raise ValueError("Your cart is empty.")
                amount = sum((item.crop.price_per_kg * item.quantity_kg for item in locked_items), Decimal("0.00"))
                order = Order.objects.create(
                    buyer=request.user,
                    delivery_address=form.cleaned_data["delivery_address"],
                    contact_number=form.cleaned_data["contact_number"],
                    subtotal=amount,
                    total_amount=amount,
                )
                for item in locked_items:
                    reserved = Crop.objects.filter(pk=item.crop_id, is_available=True, stock_kg__gte=item.quantity_kg).update(
                        stock_kg=F("stock_kg") - item.quantity_kg
                    )
                    if not reserved:
                        raise ValueError(f"{item.crop.name} no longer has {item.quantity_kg} kg available.")
                    OrderItem.objects.create(
                        order=order,
                        crop=item.crop,
                        farmer=item.crop.farmer,
                        crop_name=item.crop.name,
                        quantity_kg=item.quantity_kg,
                        price_per_kg=item.crop.price_per_kg,
                        subtotal=item.crop.price_per_kg * item.quantity_kg,
                    )
                gateway_order = client.order.create(
                    data={
                        "amount": amount_in_paise(amount),
                        "currency": "INR",
                        "receipt": order.number,
                        "notes": {"order_number": order.number},
                    }
                )
                if (
                    gateway_order.get("amount") != amount_in_paise(amount)
                    or gateway_order.get("currency") != "INR"
                    or not gateway_order.get("id")
                ):
                    raise ValueError("Razorpay returned an order with an unexpected amount or currency.")
                Payment.objects.create(order=order, gateway_order_id=gateway_order["id"], amount=amount)
                locked_cart.items.all().delete()
            return redirect("payment_page", number=order.number)
        except GatewayConfigurationError as exc:
            form.add_error(None, str(exc))
        except (ValueError, KeyError) as exc:
            form.add_error(None, str(exc))
        except Exception:
            logger.exception("Could not create Razorpay order for buyer %s", request.user.pk)
            form.add_error(None, "We could not start a Razorpay payment. No order was placed; please try again.")
    return render(request, "marketplace/checkout.html", {"form": form, "items": items, "total": total})


@buyer_required
def payment_page(request, number):
    order = get_object_or_404(Order.objects.select_related("payment"), number=number, buyer=request.user)
    return render(
        request,
        "marketplace/payment.html",
        {
            "order": order,
            "key_id": settings.RAZORPAY_KEY_ID,
            "verify_url": reverse("verify_payment", kwargs={"number": order.number}),
        },
    )


@buyer_required
@require_POST
def verify_payment(request, number):
    order = get_object_or_404(Order.objects.select_related("payment"), number=number, buyer=request.user)
    try:
        data = json.loads(request.body)
        verify_checkout_payment(
            order,
            data.get("razorpay_order_id", ""),
            data.get("razorpay_payment_id", ""),
            data.get("razorpay_signature", ""),
        )
    except (json.JSONDecodeError, PaymentVerificationError, GatewayConfigurationError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    return JsonResponse({"redirect": reverse("order_detail", kwargs={"number": order.number})})


@csrf_exempt
@require_POST
def razorpay_webhook(request):
    try:
        process_webhook(
            request.body,
            request.headers.get("X-Razorpay-Signature", ""),
            request.headers.get("X-Razorpay-Event-Id", ""),
        )
    except GatewayConfigurationError as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    except (PaymentVerificationError, json.JSONDecodeError) as exc:
        return HttpResponseBadRequest(str(exc))
    return HttpResponse(status=200)


@login_required
def order_detail(request, number):
    order = get_object_or_404(
        Order.objects.prefetch_related("items", "items__farmer", "payment", "payment__transactions"),
        number=number,
    )
    is_buyer = order.buyer_id == request.user.id
    is_farmer = order.items.filter(farmer=request.user).exists()
    if not (is_buyer or is_farmer or request.user.is_staff):
        return HttpResponseForbidden("Forbidden")
    return render(
        request,
        "marketplace/order_detail.html",
        {"order": order, "can_cancel": is_buyer and order.status == Order.Status.PENDING_PAYMENT},
    )


@buyer_required
@require_POST
def cancel_order(request, number):
    with transaction.atomic():
        order = get_object_or_404(Order.objects.select_for_update(), number=number, buyer=request.user)
        if order.status != Order.Status.PENDING_PAYMENT:
            messages.error(request, "Only orders awaiting payment can be cancelled.")
        else:
            order.status = Order.Status.CANCELLED
            order.save(update_fields=["status", "updated_at"])
            release_order_stock(order)
            messages.success(request, "Order cancelled and reserved stock released.")
    return redirect("order_detail", number=number)


@farmer_required
@require_POST
def update_order_status(request, number):
    order = get_object_or_404(Order, number=number)
    if not order.items.filter(farmer=request.user).exists():
        return HttpResponseForbidden("Forbidden")
    allowed = {
        Order.Status.PAYMENT_SUCCESSFUL: Order.Status.CONFIRMED,
        Order.Status.CONFIRMED: Order.Status.PROCESSING,
        Order.Status.PROCESSING: Order.Status.READY_FOR_DELIVERY,
        Order.Status.READY_FOR_DELIVERY: Order.Status.SHIPPED,
        Order.Status.SHIPPED: Order.Status.DELIVERED,
    }
    new_status = request.POST.get("status")
    if allowed.get(order.status) != new_status:
        messages.error(request, "That status transition is not permitted.")
    else:
        order.status = new_status
        order.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Order updated to {order.get_status_display()}.")
    return redirect("order_detail", number=number)


@login_required
def invoice(request, number):
    order = get_object_or_404(Order.objects.prefetch_related("items", "items__farmer", "payment"), number=number)
    if order.buyer_id != request.user.id and not order.items.filter(farmer=request.user).exists() and not request.user.is_staff:
        return HttpResponseForbidden("Forbidden")
    rows = "".join(
        f"<tr><td>{escape(item.crop_name)}</td><td>{escape(item.farmer.get_username())}</td><td>{item.quantity_kg} kg</td>"
        f"<td>INR {item.price_per_kg}</td><td>INR {item.subtotal}</td></tr>"
        for item in order.items.all()
    )
    payment_id = order.payment.gateway_payment_id or "Payment pending"
    html = (
        "<!doctype html><html><head><meta charset='utf-8'><title>AgriConnect invoice</title>"
        "<style>body{font:16px Arial;max-width:850px;margin:40px auto;color:#234}table{width:100%;border-collapse:collapse}"
        "td,th{padding:10px;border-bottom:1px solid #ddd;text-align:left}h1{color:#287747}</style></head><body>"
        f"<h1>AgriConnect invoice</h1><p>Order {escape(order.number)} · {order.created_at:%d %b %Y}</p>"
        f"<p>Buyer: {escape(order.buyer.get_username())}<br>Delivery: {escape(order.delivery_address)}<br>Contact: {escape(order.contact_number)}</p>"
        f"<table><thead><tr><th>Crop</th><th>Farmer</th><th>Quantity</th><th>Price/kg</th><th>Subtotal</th></tr></thead>"
        f"<tbody>{rows}</tbody></table><h2>Total: INR {order.total_amount}</h2>"
        f"<p>Payment transaction: {escape(payment_id)}</p></body></html>"
    )
    response = HttpResponse(html, content_type="text/html; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="AgriConnect-invoice-{order.number}.html"'
    return response
