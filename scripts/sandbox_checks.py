"""Throwaway Razorpay TEST-mode checks. Not part of the app. Never prints or stores keys.

Usage: ./.venv/bin/python scripts/sandbox_checks.py <check> [...]   (see CHECKS below)
Every call is appended, with the Authorization header never recorded, to the JSON-lines file named by
SANDBOX_LOG (default: scripts/.sandbox-log.jsonl, git-ignored). Refuses to run with a non-test key.
"""
import json
import os
import sys
import time
import uuid
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / '.env')
KEY_ID, KEY_SECRET = os.environ.get('RAZORPAY_KEY_ID', ''), os.environ.get('RAZORPAY_KEY_SECRET', '')
if not KEY_ID.startswith('rzp_test_') or not KEY_SECRET:
    sys.exit('Refusing to run: RAZORPAY_KEY_ID must be a rzp_test_ key and the secret must be set.')
LOG = Path(os.environ.get('SANDBOX_LOG', ROOT / 'scripts' / '.sandbox-log.jsonl'))
BASE = 'https://api.razorpay.com'
SESSION = requests.Session()


def call(label, method, path, body=None, params=None):
    response = SESSION.request(method, BASE + path, json=body, params=params, auth=(KEY_ID, KEY_SECRET), timeout=30)
    try:
        data = response.json()
    except ValueError:
        data = {'non_json': response.text[:300]}
    entry = {'label': label, 'request': f'{method} {path}', 'params': params, 'body': body,
             'status': response.status_code, 'response': data, 'at': time.strftime('%H:%M:%S')}
    with LOG.open('a') as handle:
        handle.write(json.dumps(entry) + '\n')
    print(f'[{label}] {method} {path} -> {response.status_code}')
    return response.status_code, data


def show(data, keys=None):
    if keys:
        data = {k: data.get(k) for k in keys if isinstance(data, dict)}
    print(json.dumps(data, indent=2)[:1500])


# Public Razorpay test values (documented sandbox values, not real people).
ADDRESS = {'street1': '507 Koramangala 1st Block', 'street2': 'MG Road', 'city': 'Bengaluru',
           'state': 'KARNATAKA', 'postal_code': '560034', 'country': 'IN'}


def account_body(tag, with_settlement=True):
    body = {
        'email': f'sandbox.{tag}@example.org', 'phone': '9000090000', 'type': 'route',
        'reference_id': f'gf-sbx-{tag}', 'legal_business_name': f'Sandbox Seller {tag}',
        'business_type': 'proprietorship', 'contact_name': 'Sandbox Owner',
        'profile': {'category': 'food', 'subcategory': 'food_and_beverage', 'addresses': {'registered': ADDRESS}},
        'legal_info': {'pan': 'AAACL1234C'},
    }
    if with_settlement:
        body['settlement_accounts'] = [{'beneficiary_name': 'Sandbox Owner', 'account_number': '1234567890',
                                        'ifsc_code': 'HDFC0000001'}]
    return body


def check_connect():
    status, data = call('connect', 'GET', '/v1/orders', params={'count': 1})
    show({'status': status, 'items': len(data.get('items', [])) if isinstance(data, dict) else None})


def check_route_enabled():
    status, data = call('route_enabled', 'POST', '/v2/accounts', body=account_body(uuid.uuid4().hex[:8], False))
    show(data)


def check_composite():
    tag = uuid.uuid4().hex[:8]
    status, data = call('composite', 'POST', '/v2/accounts', body=account_body(tag, True))
    show(data)


CHECKS = {'connect': check_connect, 'route_enabled': check_route_enabled, 'composite': check_composite}

def check_probes():
    """What else does a Route-less account say? Each probe is harmless."""
    call('fetch_unknown_account', 'GET', '/v2/accounts/acc_doesnotexist0')
    call('list_transfers', 'GET', '/v1/transfers', params={'count': 1})
    call('order_with_fake_transfer', 'POST', '/v1/orders', body={
        'amount': 10000, 'currency': 'INR', 'receipt': f'gf-sbx-{uuid.uuid4().hex[:8]}',
        'transfers': [{'account': 'acc_doesnotexist0', 'amount': 10000, 'currency': 'INR', 'on_hold': True}]})
    call('plain_order', 'POST', '/v1/orders', body={'amount': 10000, 'currency': 'INR',
                                                   'receipt': f'gf-sbx-{uuid.uuid4().hex[:8]}'})
    call('s2s_payment', 'POST', '/v1/payments/create/json', body={
        'amount': 10000, 'currency': 'INR', 'email': 'a@example.org', 'contact': '9000090000',
        'method': 'upi', 'vpa': 'success@razorpay', 'order_id': 'order_x'})


CHECKS['probes'] = check_probes


def check_wellformed_fake_account():
    call('order_with_wellformed_fake_account', 'POST', '/v1/orders', body={
        'amount': 10000, 'currency': 'INR', 'receipt': f'gf-sbx-{uuid.uuid4().hex[:8]}',
        'transfers': [{'account': 'acc_AAAAAAAAAAAAAA', 'amount': 10000, 'currency': 'INR', 'on_hold': True}]})
    call('direct_transfer', 'POST', '/v1/transfers', body={'account': 'acc_AAAAAAAAAAAAAA', 'amount': 100, 'currency': 'INR'})
    call('payment_links_probe', 'GET', '/v1/payments', params={'count': 1})
    call('settlements_probe', 'GET', '/v1/settlements', params={'count': 1})


CHECKS['wellformed'] = check_wellformed_fake_account


def check_composite_documented():
    """The body exactly as Razorpay's composite-account page documents it (bank account, test mode)."""
    tag = uuid.uuid4().hex[:8]
    body = {
        'type': 'route', 'tnc_accepted': True, 'reference_id': f'gf-sbx-{tag}',
        'legal_business_name': 'Priya Sharma', 'business_type': 'individual',
        'email': f'priya.{tag}@example.com', 'phone': '+919812345678',
        'legal_info': {'pan': 'BCEDP5678Q'},
        'settlement_accounts': [{'method': 'bank_account', 'bank_account': {
            'account_number': '1234567890123456', 'beneficiary_name': 'Priya Sharma', 'code_type': 'ifsc',
            'code': 'HDFC0000317', 'currency': 'INR', 'is_default': True}}],
    }
    status, data = call('composite_documented', 'POST', '/v2/accounts', body=body)
    show(data)


CHECKS['composite_documented'] = check_composite_documented


if __name__ == '__main__':
    for name in sys.argv[1:] or ['connect']:
        CHECKS[name]()
