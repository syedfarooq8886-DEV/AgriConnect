# AgriConnect

A Django-based farm marketplace with buyer and farmer accounts, crop listings, shopping carts, inventory-reserved orders and Razorpay Checkout.

## Requirements

- Python 3.10 or later
- A Razorpay account with **Test Mode** enabled

## Local setup (PowerShell)

From the project directory:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

In another PowerShell window, configure the test credentials from **Razorpay Dashboard → Account & Settings → API Keys**. Keep the key secret and webhook secret server-side; never paste them into templates or JavaScript:

```powershell
$env:RAZORPAY_KEY_ID = "rzp_test_..."
$env:RAZORPAY_KEY_SECRET = "..."
$env:RAZORPAY_WEBHOOK_SECRET = "..."
$env:DJANGO_SECRET_KEY = "replace-with-a-long-random-secret"
$env:DJANGO_DEBUG = "1"
python manage.py runserver
```

The public test key ID is provided to Razorpay Checkout at runtime. The secret key is only read by Django. Razorpay Checkout supplies UPI, debit/credit card and net banking options according to the payment methods enabled for the merchant account.

## Razorpay webhook

For local webhook testing, expose the local server with a trusted HTTPS tunnel. Add a Razorpay webhook pointing to `https://<your-host>/payments/webhook/`, use the exact same webhook secret in `RAZORPAY_WEBHOOK_SECRET`, and subscribe to `payment.captured`, `payment.failed`, and `refund.processed`. The endpoint validates Razorpay's HMAC signature and deduplicates event IDs.

The server validates the Checkout signature and then fetches the payment from Razorpay to verify its order, currency, full amount and captured state. The signed webhook independently records captures, failures and refunds. Card data, CVVs and UPI PINs are not stored by this application.

## Marketplace behaviour

- Registration creates a buyer or farmer account. Farmers can publish listings from their dashboard; buyers can browse, add crops, change quantities and check out.
- A cart is limited to one farmer at a time so that fulfillment status and farmer ownership stay unambiguous. Orders reserve stock in a database transaction when created; buyers may cancel while payment is pending, which releases the reservation.
- Farmers progress paid orders through confirmed, processing, ready for delivery, shipped and delivered. Buyers can see their orders and transaction history and download a self-contained HTML invoice.
- Refund status is recorded from Razorpay's `refund.processed` webhook. Refund initiation is performed in the Razorpay Dashboard; this application does not collect card or UPI credentials.
- Configure `DJANGO_DEBUG=0`, a strong `DJANGO_SECRET_KEY`, and `DJANGO_ALLOWED_HOSTS` for deployment. Serve behind HTTPS; secure cookies and HTTPS redirection are enabled when debug mode is off.

## Checks

```powershell
python manage.py test marketplace
python manage.py check
```
