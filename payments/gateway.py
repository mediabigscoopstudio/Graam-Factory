"""Razorpay gateway. Calls the REST API directly with `requests` (already pinned). No SDK.

Rules:
- Test mode only. A live key is refused unless ALLOW_LIVE_PAYMENTS=true is set in the environment.
- Keys come from the environment only: RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET.
- Webhook verification needs only RAZORPAY_WEBHOOK_SECRET (see verify_webhook_signature), never API keys.
- Every endpoint has its own full URL (v1 and v2 differ). Every call has a timeout.
- Creates are looked up before they are made: an order by its receipt, a refund or reversal by our notes.
  We do not rely on an idempotency header.
- Errors never include the key secret, bank details or credentials.

Payload shapes and endpoints marked VERIFY are written from Razorpay's public documentation and are
checked in the sandbox (docs/razorpay-sandbox-findings.md). Nothing marked VERIFY has run against
Razorpay yet.
"""
import hashlib
import hmac
import os
from dataclasses import dataclass, field

import requests
from django.conf import settings

V1 = 'https://api.razorpay.com/v1'
V2 = 'https://api.razorpay.com/v2'
TIMEOUT_SECONDS = 15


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


def max_transfers_per_order():
    """None until the sandbox gives the real limit (see docs). None means: at most one seller per payment."""
    return getattr(settings, 'RAZORPAY_MAX_TRANSFERS_PER_ORDER', None)


def verify_webhook_signature(secret, raw_body, signature):
    """HMAC-SHA256 of the raw body with the webhook secret, compared in constant time. No API keys needed."""
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def webhook_secret_from_env():
    return os.environ.get('RAZORPAY_WEBHOOK_SECRET', '')


@dataclass
class TransferSpec:
    account_id: str
    amount_paise: int
    notes: dict = field(default_factory=dict)


def _items(response):
    """Razorpay list responses wrap their rows in `items`."""
    if isinstance(response, dict):
        return response.get('items', []) or []
    return []


class RazorpayGateway:
    def __init__(self, key_id=None, key_secret=None, session=None):
        self.key_id = key_id if key_id is not None else os.environ.get('RAZORPAY_KEY_ID', '')
        self.key_secret = key_secret if key_secret is not None else os.environ.get('RAZORPAY_KEY_SECRET', '')
        check_key_mode(self.key_id)
        self.session = session or requests.Session()

    def _request(self, method, url, *, params=None, json_body=None):
        try:
            response = self.session.request(
                method, url, params=params, json=json_body,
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

    # --- linked accounts (composite, v2) -----------------------------------

    def create_linked_account(self, *, email, phone, legal_name, business_type, category, subcategory,
                              address, pan, gst, brand_name, settlement_accounts):
        """POST https://api.razorpay.com/v2/accounts. Composite: account, Route product and settlement together.

        VERIFY: the exact field names (profile, legal_info, settlement_accounts). Bank or UPI details go to
        Razorpay only; nothing here logs or stores them.
        """
        body = {
            'email': email,
            'phone': phone,
            'type': 'route',
            'legal_business_name': legal_name,
            'business_type': business_type,
            'profile': {
                'category': category,
                'subcategory': subcategory,
                'addresses': {'registered': address},
            },
            'legal_info': {'pan': pan, 'gst': gst} if gst else {'pan': pan},
            'brand': {'name': brand_name},
            'settlement_accounts': settlement_accounts,
        }
        data = self._request('POST', f'{V2}/accounts', json_body=body)
        return {'id': data.get('id'), 'status': data.get('status', '')}

    def fetch_linked_account(self, account_id):
        return self._request('GET', f'{V2}/accounts/{account_id}')

    # --- orders with transfers ----------------------------------------------

    def find_order_by_receipt(self, receipt):
        """GET https://api.razorpay.com/v1/orders?receipt=... Returns the matching order or None. VERIFY the filter."""
        data = self._request('GET', f'{V1}/orders', params={'receipt': receipt, 'count': 10})
        for order in _items(data):
            if order.get('receipt') == receipt:
                return order
        return None

    def create_order_with_transfers(self, *, amount_paise, receipt, transfers):
        """POST https://api.razorpay.com/v1/orders with a `transfers` array. Each transfer is held.

        `on_hold_until` is not sent: no value means the settlement stays on hold with no end date
        (Razorpay transfer entity documentation; confirmed in the sandbox, check 2c).
        """
        limit = max_transfers_per_order()
        if limit is None and len(transfers) > 1:
            raise GatewayError('Multi-seller payments are blocked until the Razorpay transfer limit is verified.')
        if limit is not None and len(transfers) > limit:
            raise GatewayError('Too many sellers in one order for a single payment. Split the order.')
        body = {
            'amount': int(amount_paise),
            'currency': 'INR',
            'receipt': receipt,
            'partial_payment': False,
            'transfers': [
                {'account': t.account_id, 'amount': int(t.amount_paise), 'currency': 'INR',
                 'on_hold': True, 'notes': t.notes}
                for t in transfers
            ],
        }
        return self._request('POST', f'{V1}/orders', json_body=body)

    def fetch_order_transfers(self, order_id):
        """GET https://api.razorpay.com/v1/orders/:id?expand[]=transfers. Returns the transfer dicts (VERIFY shape)."""
        data = self._request('GET', f'{V1}/orders/{order_id}', params={'expand[]': 'transfers'})
        transfers = data.get('transfers', {})
        return _items(transfers) if isinstance(transfers, dict) else list(transfers or [])

    def fetch_transfer(self, transfer_id):
        return self._request('GET', f'{V1}/transfers/{transfer_id}')

    def release_transfer(self, transfer_id):
        """PATCH https://api.razorpay.com/v1/transfers/:id with on_hold false."""
        return self._request('PATCH', f'{V1}/transfers/{transfer_id}', json_body={'on_hold': False})

    # --- reversals (per transfer) ---------------------------------------------

    def find_reversal_by_note(self, transfer_id, note):
        """GET https://api.razorpay.com/v1/transfers/:id/reversals. Returns the reversal whose notes match, or None."""
        data = self._request('GET', f'{V1}/transfers/{transfer_id}/reversals')
        for reversal in _items(data):
            if (reversal.get('notes') or {}).get('gf_key') == note:
                return reversal
        return None

    def create_reversal(self, transfer_id, amount_paise, *, note):
        """POST https://api.razorpay.com/v1/transfers/:id/reversals. Explicit amount, our note for lookup."""
        body = {'amount': int(amount_paise), 'currency': 'INR', 'notes': {'gf_key': note}}
        return self._request('POST', f'{V1}/transfers/{transfer_id}/reversals', json_body=body)

    # --- refunds ----------------------------------------------------------------

    def find_refund_by_note(self, payment_id, note):
        """GET https://api.razorpay.com/v1/payments/:id/refunds. Returns the refund whose notes match, or None. VERIFY."""
        data = self._request('GET', f'{V1}/payments/{payment_id}/refunds')
        for refund in _items(data):
            if (refund.get('notes') or {}).get('gf_refund_id') == note:
                return refund
        return None

    def create_refund(self, payment_id, amount_paise, *, note):
        """POST https://api.razorpay.com/v1/payments/:id/refund. A plain refund; transfers are reversed separately."""
        body = {'amount': int(amount_paise), 'speed': 'normal', 'notes': {'gf_refund_id': note}}
        return self._request('POST', f'{V1}/payments/{payment_id}/refund', json_body=body)


class FakeGateway:
    """Deterministic, in-memory stand-in for RazorpayGateway. Used by every test. Records every call.

    `fail_after[method] = n` lets the first n calls of `method` succeed and the next one raise GatewayError.
    """

    def __init__(self):
        self.calls = []
        self.store = {'orders': {}, 'transfers': {}, 'reversals': {}, 'refunds': {}, 'accounts': {}}
        self.fail_after = {}
        self._counter = 0
        self._seen = {}

    def _id(self, prefix):
        self._counter += 1
        return f'{prefix}_{self._counter:06d}'

    def _check(self, method):
        seen = self._seen.get(method, 0)
        limit = self.fail_after.get(method)
        self._seen[method] = seen + 1
        if limit is not None and seen >= limit:
            raise GatewayError(f'Razorpay returned 500. ({method} failed in test)')

    def _record(self, name, **kwargs):
        self._check(name)
        self.calls.append((name, kwargs))

    def create_linked_account(self, **kwargs):
        self._record('create_linked_account', email=kwargs['email'], phone=kwargs['phone'])
        account_id = self._id('acc')
        self.store['accounts'][account_id] = {'id': account_id, 'status': 'created'}
        return {'id': account_id, 'status': 'created'}

    def find_order_by_receipt(self, receipt):
        self._record('find_order_by_receipt', receipt=receipt)
        return next((o for o in self.store['orders'].values() if o['receipt'] == receipt), None)

    def create_order_with_transfers(self, *, amount_paise, receipt, transfers):
        self._record('create_order_with_transfers', amount_paise=amount_paise, receipt=receipt,
                     transfers=[(t.account_id, t.amount_paise, t.notes.get('seller_order_id')) for t in transfers])
        limit = max_transfers_per_order()
        if limit is None and len(transfers) > 1:
            raise GatewayError('Multi-seller payments are blocked until the Razorpay transfer limit is verified.')
        order_id = self._id('order')
        order = {'id': order_id, 'receipt': receipt, 'amount': amount_paise, 'transfers': []}
        for t in transfers:
            transfer_id = self._id('trf')
            row = {'id': transfer_id, 'account': t.account_id, 'amount': t.amount_paise, 'on_hold': True,
                   'notes': t.notes, 'status': 'created', 'order_id': order_id}
            self.store['transfers'][transfer_id] = row
            order['transfers'].append(row)
        self.store['orders'][order_id] = order
        return {'id': order_id, 'receipt': receipt, 'amount': amount_paise}

    def fetch_order_transfers(self, order_id):
        self._record('fetch_order_transfers', order_id=order_id)
        order = self.store['orders'].get(order_id)
        return list(order['transfers']) if order else []

    def fetch_transfer(self, transfer_id):
        self._record('fetch_transfer', transfer_id=transfer_id)
        return self.store['transfers'][transfer_id]

    def release_transfer(self, transfer_id):
        self._record('release_transfer', transfer_id=transfer_id)
        self.store['transfers'][transfer_id]['on_hold'] = False
        return self.store['transfers'][transfer_id]

    def find_reversal_by_note(self, transfer_id, note):
        self._record('find_reversal_by_note', transfer_id=transfer_id, note=note)
        return next((r for r in self.store['reversals'].values()
                     if r['transfer_id'] == transfer_id and r['notes'].get('gf_key') == note), None)

    def create_reversal(self, transfer_id, amount_paise, *, note):
        self._record('create_reversal', transfer_id=transfer_id, amount_paise=amount_paise, note=note)
        reversal_id = self._id('rev')
        row = {'id': reversal_id, 'transfer_id': transfer_id, 'amount': amount_paise, 'notes': {'gf_key': note}}
        self.store['reversals'][reversal_id] = row
        return row

    def find_refund_by_note(self, payment_id, note):
        self._record('find_refund_by_note', payment_id=payment_id, note=note)
        return next((r for r in self.store['refunds'].values()
                     if r['payment_id'] == payment_id and r['notes'].get('gf_refund_id') == note), None)

    def create_refund(self, payment_id, amount_paise, *, note):
        self._record('create_refund', payment_id=payment_id, amount_paise=amount_paise, note=note)
        refund_id = self._id('rfnd')
        row = {'id': refund_id, 'payment_id': payment_id, 'amount': amount_paise, 'status': 'processed',
               'notes': {'gf_refund_id': note}}
        self.store['refunds'][refund_id] = row
        return row

    def sign(self, raw_body, secret='test-webhook-secret'):
        return hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
