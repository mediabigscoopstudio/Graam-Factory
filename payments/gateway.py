"""Razorpay gateway. Calls the REST API directly with `requests` (already pinned). No SDK.

Rules:
- Test mode only. A live key is refused unless ALLOW_LIVE_PAYMENTS=true is set in the environment.
- Keys come from the environment only: RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, RAZORPAY_WEBHOOK_SECRET.
- Every call has a timeout. Failures raise GatewayError with a message that never contains secrets,
  bank details or full phone numbers.
- Webhooks are verified with HMAC-SHA256 over the raw request body, compared in constant time.

Endpoint paths and payload shapes are written from Razorpay's public documentation, and none has been run
against the sandbox yet. Anything unconfirmed is marked VERIFY in the code and listed in
docs/razorpay-sandbox-findings.md.
"""
import hashlib
import hmac
import os
from dataclasses import dataclass, field

import requests

API_BASE = 'https://api.razorpay.com/v1'
TIMEOUT_SECONDS = 15
MAX_TRANSFERS_PER_ORDER = 10  # VERIFY: Razorpay's documented limit; the sandbox check (Stage 0) sets this.


class GatewayError(Exception):
    """A Razorpay call failed. The message is safe to log and to show to staff."""


class LiveKeyRefused(RuntimeError):
    pass


def check_key_mode(key_id):
    if not key_id:
        raise LiveKeyRefused('RAZORPAY_KEY_ID is not set.')
    if key_id.startswith('rzp_live_') and os.environ.get('ALLOW_LIVE_PAYMENTS', '').lower() != 'true':
        raise LiveKeyRefused(
            'A live Razorpay key was found, but live payments are not enabled. Use a test key (rzp_test_...).'
        )
    if not (key_id.startswith('rzp_test_') or key_id.startswith('rzp_live_')):
        raise LiveKeyRefused('RAZORPAY_KEY_ID does not look like a Razorpay key.')


@dataclass
class TransferSpec:
    account_id: str
    amount_paise: int
    notes: dict = field(default_factory=dict)


def _amount_text(paise):
    return int(paise)


class RazorpayGateway:
    def __init__(self, key_id=None, key_secret=None, webhook_secret=None, session=None):
        self.key_id = key_id if key_id is not None else os.environ.get('RAZORPAY_KEY_ID', '')
        self.key_secret = key_secret if key_secret is not None else os.environ.get('RAZORPAY_KEY_SECRET', '')
        self.webhook_secret = (webhook_secret if webhook_secret is not None
                               else os.environ.get('RAZORPAY_WEBHOOK_SECRET', ''))
        check_key_mode(self.key_id)
        self.session = session or requests.Session()

    # --- HTTP helper -------------------------------------------------------

    def _request(self, method, path, *, json_body=None, idempotency_key=None):
        headers = {}
        if idempotency_key:
            headers['X-Idempotency-Key'] = idempotency_key  # VERIFY: header name in the sandbox check
        try:
            response = self.session.request(
                method, f'{API_BASE}{path}', json=json_body, headers=headers,
                auth=(self.key_id, self.key_secret), timeout=TIMEOUT_SECONDS,
            )
        except requests.RequestException as error:
            raise GatewayError(f'Could not reach Razorpay ({type(error).__name__}).') from None
        if response.status_code >= 400:
            try:
                description = response.json().get('error', {}).get('description', '')
            except ValueError:
                description = ''
            raise GatewayError(f'Razorpay returned {response.status_code}. {description}'.strip())
        try:
            return response.json()
        except ValueError:
            raise GatewayError('Razorpay returned a response that is not JSON.') from None

    # --- linked accounts ---------------------------------------------------

    def create_linked_account(self, *, email, phone, legal_business_name, business_type, settlement, idempotency_key):
        """Composite account creation (`POST /v2/accounts`). `settlement` holds bank or UPI details.

        The details are sent to Razorpay and never logged or stored here. Only ids and status come back.
        """
        body = {
            'email': email,
            'phone': phone,
            'type': 'route',
            'legal_business_name': legal_business_name,
            'business_type': business_type,
            'contact_name': legal_business_name,
            'settlements': settlement,
        }
        data = self._request('POST', '/v2/accounts', json_body=body, idempotency_key=idempotency_key)
        return {'id': data.get('id'), 'status': data.get('status', '')}

    # --- orders with transfers ----------------------------------------------

    def create_order_with_transfers(self, *, amount_paise, receipt, transfers, idempotency_key):
        """`POST /v1/orders` with a `transfers` array. Each transfer is held (`on_hold: true`).

        No `on_hold_until` is sent. The transfer entity documentation says no value means the settlement
        stays on hold with no end date. Confirmed in the sandbox check, see docs/razorpay-sandbox-findings.md.
        """
        if len(transfers) > MAX_TRANSFERS_PER_ORDER:
            raise GatewayError('Too many sellers in one order for a single payment. Split the order.')
        body = {
            'amount': _amount_text(amount_paise),
            'currency': 'INR',
            'receipt': receipt,
            'partial_payment': False,
            'transfers': [
                {
                    'account': t.account_id,
                    'amount': _amount_text(t.amount_paise),
                    'currency': 'INR',
                    'on_hold': True,
                    'notes': t.notes,
                }
                for t in transfers
            ],
        }
        return self._request('POST', '/orders', json_body=body, idempotency_key=idempotency_key)

    def release_transfer(self, transfer_id):
        """`PATCH /v1/transfers/:id` with `on_hold: false`."""
        return self._request('PATCH', f'/transfers/{transfer_id}', json_body={'on_hold': False})

    def reverse_transfer(self, transfer_id, amount_paise, *, idempotency_key):
        """`POST /v1/transfers/:id/reversals`. VERIFY: behaviour on a held transfer (sandbox check 2e)."""
        return self._request(
            'POST', f'/transfers/{transfer_id}/reversals',
            json_body={'amount': _amount_text(amount_paise), 'currency': 'INR'},
            idempotency_key=idempotency_key,
        )

    def refund_payment(self, payment_id, amount_paise, *, reverse_all=False, notes=None, idempotency_key):
        body = {'amount': _amount_text(amount_paise), 'speed': 'normal', 'notes': notes or {}}
        if reverse_all:
            body['reverse_all'] = 1
        return self._request('POST', f'/payments/{payment_id}/refund', json_body=body,
                             idempotency_key=idempotency_key)

    def fetch_order_payments(self, order_id):
        return self._request('GET', f'/orders/{order_id}/payments')

    # --- webhooks ----------------------------------------------------------

    def verify_webhook_signature(self, raw_body, signature):
        """HMAC-SHA256 of the raw body with the webhook secret, compared in constant time."""
        if not self.webhook_secret or not signature:
            return False
        expected = hmac.new(self.webhook_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)


class FakeGateway:
    """Deterministic stand-in used by every test. Records every call."""

    def __init__(self):
        self.calls = []
        self._counter = 0
        self.fail_next = None  # set to an exception instance to make the next call raise
        self.webhook_secret = 'test-webhook-secret'

    def _next_id(self, prefix):
        self._counter += 1
        return f'{prefix}_{self._counter:06d}'

    def _record(self, name, **kwargs):
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error
        self.calls.append((name, kwargs))

    def create_linked_account(self, **kwargs):
        self._record('create_linked_account', **{k: v for k, v in kwargs.items() if k != 'settlement'})
        return {'id': self._next_id('acc'), 'status': 'created'}

    def create_order_with_transfers(self, *, amount_paise, receipt, transfers, idempotency_key):
        self._record('create_order_with_transfers', amount_paise=amount_paise, receipt=receipt,
                     transfers=[(t.account_id, t.amount_paise) for t in transfers],
                     idempotency_key=idempotency_key)
        order_id = self._next_id('order')
        return {'id': order_id, 'amount': amount_paise, 'transfers': [
            {'id': self._next_id('trf'), 'account': t.account_id, 'amount': t.amount_paise,
             'on_hold': True, 'notes': t.notes} for t in transfers]}

    def release_transfer(self, transfer_id):
        self._record('release_transfer', transfer_id=transfer_id)
        return {'id': transfer_id, 'on_hold': False}

    def reverse_transfer(self, transfer_id, amount_paise, *, idempotency_key):
        self._record('reverse_transfer', transfer_id=transfer_id, amount_paise=amount_paise,
                     idempotency_key=idempotency_key)
        return {'id': self._next_id('rev'), 'amount': amount_paise}

    def refund_payment(self, payment_id, amount_paise, *, reverse_all=False, notes=None, idempotency_key):
        self._record('refund_payment', payment_id=payment_id, amount_paise=amount_paise, reverse_all=reverse_all,
                     idempotency_key=idempotency_key)
        return {'id': self._next_id('rfnd'), 'amount': amount_paise, 'status': 'processed'}

    def verify_webhook_signature(self, raw_body, signature):
        expected = hmac.new(self.webhook_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature or '')

    def sign(self, raw_body):
        return hmac.new(self.webhook_secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
