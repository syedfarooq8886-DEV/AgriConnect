from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User

from .models import Crop, Profile


class RegistrationForm(UserCreationForm):
    email = forms.EmailField()
    role = forms.ChoiceField(choices=Profile.Role.choices)
    phone = forms.CharField(max_length=20)

    class Meta:
        model = User
        fields = ["username", "email", "role", "phone", "password1", "password2"]


class CheckoutForm(forms.Form):
    delivery_address = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}))
    contact_number = forms.CharField(max_length=20)


class CartQuantityForm(forms.Form):
    quantity_kg = forms.IntegerField(min_value=0)


class CropForm(forms.ModelForm):
    class Meta:
        model = Crop
        fields = ["name", "description", "price_per_kg", "stock_kg", "is_available"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}
