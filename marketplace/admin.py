from django.contrib import admin

from .models import Cart, CartItem, Crop, Order, OrderItem, Payment, Profile, Refund, Transaction, WebhookEvent


@admin.register(Crop)
class CropAdmin(admin.ModelAdmin):
    list_display = ["name", "farmer", "price_per_kg", "stock_kg", "is_available"]
    list_filter = ["is_available"]
    search_fields = ["name", "farmer__username"]


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ["crop", "farmer", "crop_name", "quantity_kg", "price_per_kg", "subtotal"]


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ["number", "buyer", "status", "total_amount", "created_at"]
    list_filter = ["status", "created_at"]
    search_fields = ["number", "buyer__username"]
    inlines = [OrderItemInline]


admin.site.register([Profile, Cart, CartItem, OrderItem, Payment, Transaction, Refund, WebhookEvent])
