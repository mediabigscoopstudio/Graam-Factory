"""Every gateway method: the request it sends (method, full URL, params, body keys), checked with a recording session."""
from django.test import SimpleTestCase, override_settings

from payments.gateway import GatewayError, RazorpayGateway, TransferSpec


class FakeResponse:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {}

    def json(self):
        return self._body


class RecordingSession:
    def __init__(self, responses=None):
        self.requests = []
        self.responses = list(responses or [])

    def request(self, method, url, params=None, json=None, auth=None, timeout=None, headers=None):
        self.requests.append({'method': method, 'url': url, 'params': params or {}, 'json': json,
                              'auth': auth, 'timeout': timeout})
        if self.responses:
            return self.responses.pop(0)
        return FakeResponse(200, {})

    @property
    def last(self):
        return self.requests[-1]


def gateway(*responses):
    session = RecordingSession(list(responses))
    return RazorpayGateway(key_id='rzp_test_KEY123', key_secret='SECRET', session=session), session


@override_settings(RAZORPAY_MAX_TRANSFERS_PER_ORDER=10)
class GatewayRequestTests(SimpleTestCase):
    def test_linked_account_uses_v2_and_composite_body(self):
        gw, session = gateway(FakeResponse(200, {'id': 'acc_1', 'status': 'created'}))
        gw.create_linked_account(
            email='s@example.com', phone='+919876543210', legal_name='Our SHG', business_type='individual',
            category='food', subcategory='pickles', address={'street1': 'Ward 4', 'city': 'Jhansi'},
            pan='ABCDE1234F', gst='27ABCDE1234F1Z5', brand_name='Jhansi Pickles',
            settlement_accounts=[{'beneficiary_name': 'Asha', 'account_number': '1234567890', 'ifsc_code': 'SBIN0000001'}],
        )
        request = session.last
        self.assertEqual(request['method'], 'POST')
        self.assertEqual(request['url'], 'https://api.razorpay.com/v2/accounts')
        self.assertEqual(set(request['json']), {'email', 'phone', 'type', 'legal_business_name', 'business_type',
                                                'profile', 'legal_info', 'brand', 'settlement_accounts'})
        self.assertNotIn('settlements', request['json'])
        self.assertEqual(request['json']['profile']['addresses']['registered']['city'], 'Jhansi')
        self.assertEqual(request['auth'], ('rzp_test_KEY123', 'SECRET'))

    def test_find_order_by_receipt_is_a_lookup_before_create(self):
        gw, session = gateway(FakeResponse(200, {'items': [{'id': 'order_9', 'receipt': 'GF-261129-ABCDEF'}]}))
        found = gw.find_order_by_receipt('GF-261129-ABCDEF')
        self.assertEqual(found['id'], 'order_9')
        self.assertEqual(session.last['method'], 'GET')
        self.assertEqual(session.last['url'], 'https://api.razorpay.com/v1/orders')
        self.assertEqual(session.last['params']['receipt'], 'GF-261129-ABCDEF')

    def test_create_order_with_transfers_holds_each_transfer_and_sends_no_hold_until(self):
        gw, session = gateway(FakeResponse(200, {'id': 'order_1'}))
        gw.create_order_with_transfers(amount_paise=325000, receipt='GF-1', transfers=[
            TransferSpec('acc_a', 38000, {'seller_order_id': 'so-a'}),
            TransferSpec('acc_b', 285000, {'seller_order_id': 'so-b'}),
        ])
        request = session.last
        self.assertEqual(request['method'], 'POST')
        self.assertEqual(request['url'], 'https://api.razorpay.com/v1/orders')
        self.assertEqual(set(request['json']), {'amount', 'currency', 'receipt', 'partial_payment', 'transfers'})
        self.assertEqual(request['json']['partial_payment'], False)
        for transfer in request['json']['transfers']:
            self.assertEqual(set(transfer), {'account', 'amount', 'currency', 'on_hold', 'notes'})
            self.assertIs(transfer['on_hold'], True)
            self.assertNotIn('on_hold_until', transfer)

    @override_settings(RAZORPAY_MAX_TRANSFERS_PER_ORDER=None)
    def test_multi_seller_order_is_refused_until_the_limit_is_known(self):
        gw, session = gateway()
        with self.assertRaises(GatewayError):
            gw.create_order_with_transfers(amount_paise=10, receipt='GF-2', transfers=[
                TransferSpec('acc_a', 5), TransferSpec('acc_b', 5)])
        self.assertEqual(session.requests, [])

    @override_settings(RAZORPAY_MAX_TRANSFERS_PER_ORDER=1)
    def test_configured_limit_is_enforced(self):
        gw, session = gateway()
        with self.assertRaises(GatewayError):
            gw.create_order_with_transfers(amount_paise=10, receipt='GF-3', transfers=[
                TransferSpec('acc_a', 5), TransferSpec('acc_b', 5)])

    def test_fetch_order_transfers_expands_transfers(self):
        gw, session = gateway(FakeResponse(200, {'id': 'order_1', 'transfers': {'items': [{'id': 'trf_1'}]}}))
        rows = gw.fetch_order_transfers('order_1')
        self.assertEqual(rows, [{'id': 'trf_1'}])
        self.assertEqual(session.last['method'], 'GET')
        self.assertEqual(session.last['url'], 'https://api.razorpay.com/v1/orders/order_1')
        self.assertEqual(session.last['params'], {'expand[]': 'transfers'})

    def test_fetch_transfer(self):
        gw, session = gateway(FakeResponse(200, {'id': 'trf_1'}))
        gw.fetch_transfer('trf_1')
        self.assertEqual((session.last['method'], session.last['url']),
                         ('GET', 'https://api.razorpay.com/v1/transfers/trf_1'))

    def test_release_transfer_patches_on_hold_false(self):
        gw, session = gateway(FakeResponse(200, {'id': 'trf_1', 'on_hold': False}))
        gw.release_transfer('trf_1')
        self.assertEqual((session.last['method'], session.last['url']),
                         ('PATCH', 'https://api.razorpay.com/v1/transfers/trf_1'))
        self.assertEqual(session.last['json'], {'on_hold': False})

    def test_find_reversal_by_note_lists_reversals(self):
        gw, session = gateway(FakeResponse(200, {'items': [{'id': 'rev_1', 'notes': {'gf_key': 'r1:so1'}}]}))
        found = gw.find_reversal_by_note('trf_1', 'r1:so1')
        self.assertEqual(found['id'], 'rev_1')
        self.assertEqual((session.last['method'], session.last['url']),
                         ('GET', 'https://api.razorpay.com/v1/transfers/trf_1/reversals'))

    def test_create_reversal_is_explicit_and_noted(self):
        gw, session = gateway(FakeResponse(200, {'id': 'rev_2'}))
        gw.create_reversal('trf_1', 95000, note='r1:so1')
        request = session.last
        self.assertEqual((request['method'], request['url']),
                         ('POST', 'https://api.razorpay.com/v1/transfers/trf_1/reversals'))
        self.assertEqual(set(request['json']), {'amount', 'currency', 'notes'})
        self.assertEqual(request['json']['amount'], 95000)
        self.assertEqual(request['json']['notes'], {'gf_key': 'r1:so1'})

    def test_find_refund_by_note_lists_refunds_on_the_payment(self):
        gw, session = gateway(FakeResponse(200, {'items': [{'id': 'rfnd_1', 'notes': {'gf_refund_id': 'R-1'}}]}))
        found = gw.find_refund_by_note('pay_1', 'R-1')
        self.assertEqual(found['id'], 'rfnd_1')
        self.assertEqual((session.last['method'], session.last['url']),
                         ('GET', 'https://api.razorpay.com/v1/payments/pay_1/refunds'))

    def test_create_refund_is_plain_with_our_id_in_notes(self):
        gw, session = gateway(FakeResponse(200, {'id': 'rfnd_2', 'status': 'pending'}))
        response = gw.create_refund('pay_1', 285000, note='R-1')
        request = session.last
        self.assertEqual((request['method'], request['url']),
                         ('POST', 'https://api.razorpay.com/v1/payments/pay_1/refund'))
        self.assertEqual(set(request['json']), {'amount', 'speed', 'notes'})
        self.assertNotIn('reverse_all', request['json'])
        self.assertEqual(request['json']['notes'], {'gf_refund_id': 'R-1'})
        self.assertEqual(response['status'], 'pending')

    def test_error_response_raises_without_the_secret(self):
        error_body = {'error': {'description': 'Authentication failed'}}
        gw, _ = gateway(FakeResponse(401, error_body))
        with self.assertRaises(GatewayError) as ctx:
            gw.release_transfer('trf_1')
        self.assertNotIn('SECRET', str(ctx.exception))
        self.assertIn('401', str(ctx.exception))
