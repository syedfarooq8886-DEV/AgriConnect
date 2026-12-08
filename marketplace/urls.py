from django.urls import path

from . import views


urlpatterns = [
    path("", views.home, name="home"),
    path("register/", views.register, name="register"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("crops/<int:crop_id>/add/", views.add_to_cart, name="add_to_cart"),
    path("cart/", views.cart_view, name="cart"),
    path("cart/<int:item_id>/quantity/", views.update_cart_item, name="update_cart_item"),
    path("cart/<int:item_id>/remove/", views.remove_cart_item, name="remove_cart_item"),
    path("checkout/", views.checkout, name="checkout"),
    path("orders/<str:number>/payment/", views.payment_page, name="payment_page"),
    path("orders/<str:number>/verify-payment/", views.verify_payment, name="verify_payment"),
    path("orders/<str:number>/cancel/", views.cancel_order, name="cancel_order"),
    path("orders/<str:number>/", views.order_detail, name="order_detail"),
    path("orders/<str:number>/invoice/", views.invoice, name="invoice"),
    path("farmer/orders/<str:number>/status/", views.update_order_status, name="update_order_status"),
    path("payments/webhook/", views.razorpay_webhook, name="razorpay_webhook"),
]
