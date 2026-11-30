"""Demo data for looking around the dashboards. DEBUG only. Everything is labelled DEMO.

Built through the real services with a fake gateway: no Razorpay calls. Demo users all use the email domain
@demo.graamfactory.test, which is how --reset finds exactly the demo rows and nothing else.

Audit log rows are append-only, so --reset leaves the audit trail of the demo actions in place.
"""
import base64
import datetime
import io
import json
import zlib
from uuid import uuid4

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.test.utils import override_settings
from django.utils import timezone

from accounts.models import CustomerProfile, SellerProfile, StaffProfile, User
from accounts.services import transition_seller
from catalogue import constants as c
from catalogue.models import Category, DocumentType, Product, ProductImage, ProductVariant
from catalogue.services import (CHECKLIST, create_product, publish_product, review_product, save_variant, stop_product,
                                submit_product)
from orders import fulfilment, returns
from orders.models import Order, OrderItem, ReturnCheck, ReturnRequest, SellerOrder, Shipment
from orders.services import create_order
from payments.gateway import FakeGateway
from payments.models import LedgerPosting, Payment, Refund, RefundLine, SellerPayoutAccount, Transfer, WebhookEvent
from payments.services import (approve_refund, ensure_transfer_ids, master_create_payout_account, release_transfer,
                               request_refund, start_payment)
from payments.webhooks import receive
from seller import services as seller_services
from seller.models import SellerCategory, SellerDocument, ShipFromAddress, Stock

DOMAIN = 'demo.graamfactory.test'
SECRET = 'test-webhook-secret'  # FakeGateway's webhook secret; no real secret is involved
PDF = b'%PDF-1.4\n%DEMO document, not a real record\n'
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==')
ADDRESS = {'name': 'DEMO Customer', 'line1': 'DEMO Ward 4', 'line2': '', 'city': 'Jhansi',
           'state': 'Uttar Pradesh', 'pincode': '284001', 'landmark': 'DEMO'}
LABEL = 'DEMO'


def email(name):
    return f'{name}@{DOMAIN}'


class Command(BaseCommand):
    help = ('Create labelled DEMO sellers, products and orders for local viewing (DEBUG only). '
            'Run with --reset to remove only the demo rows. Safe to run twice.')

    def add_arguments(self, parser):
        parser.add_argument('--reset', action='store_true', help='Remove the demo rows and stop.')

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError('seed_demo_data only runs when DEBUG is true. It is for local viewing, never production.')
        if options['reset']:
            removed = self._reset()
            self.stdout.write(self.style.SUCCESS(f'Removed {removed} demo user(s) and everything they owned.'))
            return
        if User.objects.filter(email__endswith=f'@{DOMAIN}').exists():
            self.stdout.write('Demo data already exists. Nothing changed. Use --reset to remove it.')
            return
        call_command('seed_catalogue', stdout=io.StringIO())
        with override_settings(RAZORPAY_MAX_TRANSFERS_PER_ORDER=10):
            summary = self._seed()
        self.stdout.write(self.style.SUCCESS('Demo data created.'))
        for line in summary:
            self.stdout.write(f'  {line}')

    # ----------------------------------------------------------------------------------------------
    # reset
    # ----------------------------------------------------------------------------------------------

    def _reset(self):
        users = User.objects.filter(email__endswith=f'@{DOMAIN}')
        user_ids = list(users.values_list('pk', flat=True))
        if not user_ids:
            return 0
        sellers = SellerProfile.objects.filter(user_id__in=user_ids)
        orders = Order.objects.filter(customer_id__in=user_ids) | Order.objects.filter(seller_orders__seller__in=sellers)
        order_ids = list(orders.values_list('pk', flat=True).distinct())
        seller_orders = SellerOrder.objects.filter(order_id__in=order_ids)

        RefundLine.objects.filter(refund__order_id__in=order_ids).delete()
        Refund.objects.filter(order_id__in=order_ids).delete()
        ReturnCheck.objects.filter(return_request__seller_order__in=seller_orders).delete()
        ReturnRequest.objects.filter(seller_order__in=seller_orders).delete()
        LedgerPosting.objects.filter(order_id__in=order_ids).delete()
        Transfer.objects.filter(seller_order__in=seller_orders).delete()
        Payment.objects.filter(order_id__in=order_ids).delete()
        OrderItem.objects.filter(seller_order__in=seller_orders).delete()
        Shipment.objects.filter(seller_order__in=seller_orders).delete()
        seller_orders.delete()
        Order.objects.filter(pk__in=order_ids).delete()
        WebhookEvent.objects.filter(event_id__startswith='demo-').delete()

        products = Product.objects.filter(seller__in=sellers)
        Stock.objects.filter(variant__product__in=products).delete()
        for image in ProductImage.objects.filter(product__in=products):
            image.file.delete(save=False)
        ProductImage.objects.filter(product__in=products).delete()
        ProductVariant.objects.filter(product__in=products).delete()
        products.delete()
        for document in SellerDocument.objects.filter(seller__in=sellers):
            document.file.delete(save=False)
        SellerDocument.objects.filter(seller__in=sellers).delete()
        SellerCategory.objects.filter(seller__in=sellers).delete()
        ShipFromAddress.objects.filter(seller__in=sellers).delete()
        SellerPayoutAccount.objects.filter(seller__in=sellers).delete()
        sellers.delete()
        CustomerProfile.objects.filter(user_id__in=user_ids).delete()
        StaffProfile.objects.filter(user_id__in=user_ids).delete()
        users.delete()
        return len(user_ids)

    # ----------------------------------------------------------------------------------------------
    # seed
    # ----------------------------------------------------------------------------------------------

    def _seed(self):
        self.gateway = FakeGateway()
        self.now = timezone.now()
        self.master = self._make_master()
        self.pickles = Category.objects.get(slug='pickles-and-preserves')
        self.handloom = Category.objects.get(slug='handloom-and-textiles')
        self.doc_types = {d.code: d for d in DocumentType.objects.all()}

        sellers = {
            'draft': self._seller('draft', 'DEMO Draft Collective', 'PROPRIETOR', 'AAAPD1111A'),
            'review': self._seller('review', 'DEMO Review Weavers', 'ARTISAN_INDIVIDUAL', 'AAAPR2222B'),
            'needs_info': self._seller('needsinfo', 'DEMO Needs Info Spices', 'PROPRIETOR', 'AAAPN3333C'),
            'approved': self._seller('approved', 'DEMO Jhansi Pickles', 'PROPRIETOR', 'AAAPA4444D'),
            'rejected': self._seller('rejected', 'DEMO Rejected Traders', 'PROPRIETOR', 'AAAPJ5555E'),
            'suspended': self._seller('suspended', 'DEMO Bundelkhand Looms', 'ARTISAN_INDIVIDUAL', 'AAAPS6666F'),
        }
        self._submit_documents(sellers['review'])
        self._submit_documents(sellers['needs_info'])
        transition_seller(SellerProfile.objects.get(pk=sellers['needs_info'].pk), 'NEEDS_INFO',
                          actor=self.master, note='DEMO: please upload a clearer address proof.')
        self._submit_documents(sellers['rejected'])
        transition_seller(SellerProfile.objects.get(pk=sellers['rejected'].pk), 'REJECTED',
                          actor=self.master, note='DEMO: documents did not match the business name.')
        self._approve(sellers['approved'], self.pickles, with_licence=True, extra_category=self.handloom)
        self._approve(sellers['suspended'], self.handloom, with_licence=False)

        products = self._products(sellers['approved'], sellers['suspended'])
        orders = self._orders(sellers, products)

        seller_services.suspend_seller(SellerProfile.objects.get(pk=sellers['suspended'].pk), actor=self.master,
                                       reason='DEMO: suspended pending a complaint review.')
        return [
            f'{SellerProfile.objects.filter(user__email__endswith=DOMAIN).count()} sellers (draft, under review, '
            'needs info, approved, rejected, suspended)',
            f'{Product.objects.filter(seller__user__email__endswith=DOMAIN).count()} products in every status',
            f'{len(orders)} orders (pending, paid, accepted, packed, dispatched, delivered, cancelled)',
            f'{Refund.objects.filter(order__customer__email__endswith=DOMAIN).count()} refunds (processed, pending '
            'approval, processing), '
            f'{ReturnRequest.objects.filter(seller_order__order__customer__email__endswith=DOMAIN).count()} returns '
            '(requested, checking, approved, rejected, refunded)',
            'Needs attention: a stuck cancel, a processing refund, a failed and a review webhook, an overdue and a failed payout',
            f'Remove it all with: python manage.py seed_demo_data --reset',
        ]

    # --- people ------------------------------------------------------------------------------------

    def _make_master(self):
        user = User.objects.create_superuser(email=email('master'), password=None, first_name='DEMO', last_name='Master')
        user.set_unusable_password()
        user.save()
        StaffProfile.objects.create(user=user, role=StaffProfile.SUPER_ADMIN)
        return user

    def _seller(self, slug, name, entity, pan):
        user = User.objects.create_user(email=email(f'seller-{slug}'), password=None, first_name='DEMO', last_name=name)
        user.set_unusable_password()
        user.save()
        profile = SellerProfile.objects.create(
            user=user, business_name=name, legal_name=f'{name} (demo)', entity_type=entity, pan=pan,
            phone=f'+9198000{zlib.crc32(slug.encode()) % 100000:05d}',
            maker_story=f'DEMO: {name} is made up for local viewing. No real people or products.',
            state='Uttar Pradesh', pincode='284001',
        )
        ShipFromAddress.objects.create(
            seller=profile, label='DEMO Workshop', contact_name='DEMO Contact', phone='+919876543210',
            line1='DEMO Plot 1', city='Jhansi', state='Uttar Pradesh', pincode='284001', is_default=True,
        )
        return profile

    def _customer(self, n):
        user = User.objects.create_user(email=email(f'customer{n}'), password=None, first_name='DEMO',
                                        last_name=f'Customer {n}')
        user.set_unusable_password()
        user.save()
        CustomerProfile.objects.create(user=user)
        return user

    # --- documents and approval -------------------------------------------------------------------

    def _upload(self, seller, code, *, seller_category=None, expires_on=None):
        return seller_services.upload_document(
            seller, self.doc_types[code], SimpleUploadedFile(f'{LABEL}-{code}.pdf', PDF, content_type='application/pdf'),
            actor=seller.user, seller_category=seller_category, expires_on=expires_on,
        )

    def _submit_documents(self, seller):
        for code in ('PAN', 'BANK_PROOF', 'ADDRESS_PROOF'):
            self._upload(seller, code)
        seller_services.submit_documents(SellerProfile.objects.get(pk=seller.pk), actor=seller.user,
                                         declaration_accepted=True)

    def _approve(self, seller, category, *, with_licence, extra_category=None):
        self._submit_documents(seller)
        for document in SellerDocument.objects.filter(seller=seller):
            seller_services.review_document(document, actor=self.master, decision=SellerDocument.APPROVED)
        for cat in [category] + ([extra_category] if extra_category else []):
            seller_category = SellerCategory.objects.create(seller=seller, category=cat,
                                                            status=SellerCategory.UNDER_REVIEW)
            if cat.slug == 'pickles-and-preserves':
                licence = self._upload(seller, 'FSSAI_LICENCE', seller_category=seller_category,
                                       expires_on=timezone.localdate() + datetime.timedelta(days=365))
                seller_services.review_document(licence, actor=self.master, decision=SellerDocument.APPROVED)
            seller_services.set_seller_category_status(seller_category, SellerCategory.APPROVED, actor=self.master)
        transition_seller(SellerProfile.objects.get(pk=seller.pk), 'APPROVED', actor=self.master)
        details = dict(email=seller.user.email, phone='+919876543210', legal_name=seller.legal_name,
                       business_type='individual', category='food', subcategory='pickles',
                       address={'street1': 'DEMO Plot 1', 'city': 'Jhansi', 'state': 'UTTAR PRADESH',
                                'postal_code': '284001', 'country': 'IN'},
                       pan=seller.pan, gst=None, brand_name=seller.business_name,
                       settlement_accounts=[{'beneficiary_name': 'DEMO', 'account_number': '000000000000',
                                             'ifsc_code': 'DEMO0000000'}])
        account = master_create_payout_account(SellerProfile.objects.get(pk=seller.pk), actor=self.master,
                                               gateway=self.gateway, details=details)
        # Razorpay would activate the account by webhook; the demo does it directly.
        SellerPayoutAccount.objects.filter(pk=account.pk).update(
            activation_status=SellerPayoutAccount.ACTIVATED, activated_at=self.now,
            razorpay_account_id=f'acc_demo_{seller.pk}')

    # --- products ------------------------------------------------------------------------------------

    def _product(self, seller, category, title, price, *, status, stock=60):
        seller = SellerProfile.objects.get(pk=seller.pk)  # approval status changed since it was created
        user = seller.user
        product = create_product(seller, category, actor=user, title=title, origin_village='DEMO Village',
                                 origin_district='Jhansi', origin_state='Uttar Pradesh', origin_pincode='284001',
                                 story='DEMO product. Not a real listing.',
                                 regulatory_details=('DEMO FSSAI licence 10000000000000. Label lists ingredients.'
                                                     if category == self.pickles else ''))
        if status == 'DRAFT':
            return product
        variant = save_variant(product, actor=user, sku=f'DEMO-{uuid4().hex[:8].upper()}', label='250 g',
                               price_paise=price, gst_rate=5, hsn_code='20019900', weight_grams=300,
                               length_mm=120, width_mm=90, height_mm=60)
        image = ProductImage(product=product, alt_text=f'{title} photo', is_primary=True)
        image.file.save(f'demo-{uuid4().hex[:8]}.png', ContentFile(PNG), save=False)
        image.save()
        Stock.objects.create(variant=variant, ship_from=seller.ship_from_addresses.get(is_default=True),
                             quantity_on_hand=stock)
        submit_product(product, actor=user)
        if status == 'SUBMITTED':
            return product
        ticked = {key: True for key, _label in CHECKLIST}
        if status == 'NEEDS_CHANGES':
            review_product(product, actor=self.master, decision='needs_changes', reason='DEMO: the photo is too dark.',
                           checklist={**ticked, 'photos': False})
        elif status == 'REJECTED':
            review_product(product, actor=self.master, decision='reject', reason_code='MISSING_COMPLIANCE',
                           reason='DEMO: the label does not list ingredients.',
                           checklist={**ticked, 'licence_details': False})
        else:
            review_product(product, actor=self.master, decision='approve', checklist=ticked)
            if status in ('LIVE', 'PAUSED'):
                publish_product(product, actor=user)
            if status == 'PAUSED':
                stop_product(product, actor=self.master, reason='DEMO: stopped pending a label check.')
            if status == 'ARCHIVED':
                Product.objects.filter(pk=product.pk).update(status=c.PRODUCT_ARCHIVED)
        return product

    def _products(self, seller_a, seller_b):
        a, b = seller_a, seller_b
        made = {
            'mango': self._product(a, self.pickles, 'DEMO Mango Pickle', 24900, status='LIVE'),
            'lemon': self._product(a, self.pickles, 'DEMO Lemon Pickle', 19900, status='LIVE'),
            'stole': self._product(a, self.handloom, 'DEMO Cotton Stole', 129900, status='LIVE'),
            'dupatta': self._product(b, self.handloom, 'DEMO Handloom Dupatta', 89900, status='LIVE'),
        }
        self._product(a, self.pickles, 'DEMO Draft Jam', 0, status='DRAFT')
        self._product(a, self.pickles, 'DEMO Spiced Chutney', 17900, status='SUBMITTED')
        self._product(a, self.handloom, 'DEMO Chanderi Scarf', 79900, status='SUBMITTED')
        self._product(a, self.pickles, 'DEMO Green Chilli Pickle', 16900, status='SUBMITTED')
        self._product(a, self.pickles, 'DEMO Garlic Pickle', 18900, status='NEEDS_CHANGES')
        self._product(a, self.pickles, 'DEMO Amla Candy', 15900, status='APPROVED')
        self._product(a, self.pickles, 'DEMO Unlabelled Mix', 9900, status='REJECTED')
        self._product(a, self.pickles, 'DEMO Honey Jar', 34900, status='PAUSED')
        self._product(a, self.pickles, 'DEMO Old Batch Pickle', 12900, status='ARCHIVED')
        return made

    # --- orders --------------------------------------------------------------------------------------

    def _place(self, customer, lines, token):
        return create_order(
            client_token=f'demo-{token}', customer=customer, shipping_address=ADDRESS,
            contact_phone='+919876543210', now=self.now,
            lines=[{'variant': ProductVariant.objects.get(product=product), 'quantity': quantity}
                   for product, quantity in lines],
        )

    def _pay(self, order, n):
        start_payment(order, gateway=self.gateway)
        order.refresh_from_db()
        payload = {'payment': {'entity': {'id': f'pay_demo_{n}', 'order_id': order.razorpay_order_id,
                                          'amount': order.total_paise, 'method': 'upi'}}}
        raw = json.dumps({'event': 'payment.captured', 'payload': payload}).encode()
        receive(raw, signature=self.gateway.sign(raw), header_event_id=f'demo-{uuid4().hex}', secret=SECRET)
        order.refresh_from_db()
        ensure_transfer_ids(order, gateway=self.gateway)
        return order

    def _walk(self, order, to, *, now=None):
        """Move every seller order of `order` forward: accept, pack, dispatch, deliver."""
        order_stages = ['accept', 'pack', 'dispatch', 'deliver']
        for seller_order in order.seller_orders.select_related('seller__user'):
            user = seller_order.seller.user
            at = now or self.now
            for stage in order_stages[:order_stages.index(to) + 1]:
                if stage == 'accept':
                    fulfilment.accept_order(seller_order, actor=user, now=at)
                elif stage == 'pack':
                    fulfilment.pack_order(seller_order, actor=user, now=at)
                elif stage == 'dispatch':
                    fulfilment.dispatch_order(seller_order, actor=user, carrier_name='DEMO Courier',
                                              tracking_number=f'DEMO{uuid4().hex[:8].upper()}', now=at)
                else:
                    fulfilment.mark_delivered(seller_order, actor=user, now=at)

    def _orders(self, sellers, products):
        c1, c2, c3 = self._customer(1), self._customer(2), self._customer(3)
        mango, lemon, stole, dupatta = products['mango'], products['lemon'], products['stole'], products['dupatta']
        made = []

        def add(order):
            made.append(order)
            return order

        add(self._pay_pending(self._place(c1, [(mango, 1)], 'o01')))                                  # 1 pending, started
        add(self._place(c2, [(stole, 1)], 'o02'))                                                     # 2 pending, not started
        add(self._pay(self._place(c1, [(mango, 1), (dupatta, 1)], 'o03'), 3))                         # 3 paid, two sellers
        add(self._pay(self._place(c2, [(lemon, 1)], 'o04'), 4))                                       # 4 paid
        o5 = add(self._pay(self._place(c3, [(stole, 1)], 'o05'), 5)); self._walk(o5, 'accept')        # 5 accepted
        o6 = add(self._pay(self._place(c1, [(mango, 2)], 'o06'), 6)); self._walk(o6, 'pack')          # 6 packed
        o7 = add(self._pay(self._place(c2, [(lemon, 1)], 'o07'), 7)); self._walk(o7, 'dispatch')      # 7 dispatched

        o8 = add(self._pay(self._place(c3, [(lemon, 2)], 'o08'), 8)); self._walk(o8, 'deliver')       # 8 delivered, open return
        item8 = OrderItem.objects.get(seller_order__order=o8)
        returns.open_return_request(item8.seller_order, requested_by=c3, reason_code='DAMAGED',
                                    customer_note='DEMO: one jar arrived cracked.', lines=[(item8, 1)], now=self.now)

        o9 = add(self._pay(self._place(c1, [(mango, 2)], 'o09'), 9))                                  # 9 delivered, released,
        then = self.now - datetime.timedelta(days=5)                                                  #   partial refund
        self._walk(o9, 'deliver', now=then)
        for transfer in Transfer.objects.filter(seller_order__order=o9):
            release_transfer(transfer, gateway=self.gateway, actor=None)
        item9 = OrderItem.objects.get(seller_order__order=o9)
        approve_refund(request_refund(o9, lines=[(item9, 1)], reason_code='QUALITY_ISSUE',
                                      note='DEMO: partial refund for one unit.', requested_by=self.master),
                       approved_by=self.master, gateway=self.gateway)

        o10 = add(self._pay(self._place(c2, [(stole, 1), (dupatta, 1)], 'o10'), 10))                  # 10 delivered, full refund
        self._walk(o10, 'deliver')
        lines10 = [(item, item.quantity) for item in OrderItem.objects.filter(seller_order__order=o10)]
        approve_refund(request_refund(o10, lines=lines10, reason_code='NOT_AS_DESCRIBED',
                                      note='DEMO: full refund.', requested_by=self.master),
                       approved_by=self.master, gateway=self.gateway)

        o11 = add(self._pay(self._place(c3, [(mango, 1)], 'o11'), 11)); self._walk(o11, 'accept')     # 11 cancelled by seller
        fulfilment.cancel_seller_order(o11.seller_orders.get(), actor=o11.seller_orders.get().seller.user,
                                       reason='DEMO: ran out of raw mangoes.', gateway=self.gateway)

        o12 = add(self._pay(self._place(c1, [(lemon, 1)], 'o12'), 12))                                # 12 cancelled by the system
        SellerOrder.objects.filter(order=o12).update(accept_by=self.now - datetime.timedelta(hours=1))
        fulfilment.cancel_seller_order(o12.seller_orders.get(), actor=None, system=True, gateway=self.gateway,
                                       reason='DEMO: the seller did not accept in time.')
        self._stage_4_states(add, (c1, c2, c3), mango, lemon)
        return made

    def _delivered(self, add, n, customer, lines, *, days_ago=0):
        order = add(self._pay(self._place(customer, lines, f'o{n:02d}'), n))
        self._walk(order, 'deliver', now=self.now - datetime.timedelta(days=days_ago))
        return order

    def _open_return(self, order, customer, note):
        item = OrderItem.objects.get(seller_order__order=order)
        return returns.open_return_request(item.seller_order, requested_by=customer, reason_code='DAMAGED',
                                           customer_note=note, lines=[(item, 1)], now=self.now)

    def _stage_4_states(self, add, customers, mango, lemon):
        """One order for every state the master Orders, Returns, Refunds and Needs attention screens show."""
        c1, c2, c3 = customers
        # Returns: being checked, approved and waiting for its refund, rejected, refunded.
        rr = self._open_return(self._delivered(add, 13, c1, [(lemon, 1)]), c1, 'DEMO: lid was loose.')
        returns.start_check(rr, actor=self.master, note='DEMO: photos received, checking with the seller.')
        rr = self._open_return(self._delivered(add, 14, c2, [(mango, 1)]), c2, 'DEMO: wrong flavour.')
        returns.start_check(rr, actor=self.master, note='DEMO: confirmed against the packing photo.')
        returns.approve_return(rr, actor=self.master, note='DEMO: approved in full.')
        rr = self._open_return(self._delivered(add, 15, c3, [(lemon, 1)]), c3, 'DEMO: changed my mind.')
        returns.start_check(rr, actor=self.master, note='DEMO: item was opened and used.')
        returns.reject_return(rr, actor=self.master, reason='DEMO: used items cannot be returned.')
        rr = self._open_return(self._delivered(add, 16, c1, [(mango, 1)]), c1, 'DEMO: arrived crushed.')
        returns.start_check(rr, actor=self.master, note='DEMO: crushed box confirmed.')
        returns.approve_return(rr, actor=self.master, note='DEMO: approved in full.')
        returns.complete_refund(rr, actor=self.master, gateway=self.gateway, confirm_amount_paise=self._amount_of(rr))

        # Refunds: one waiting for approval, one stuck PROCESSING after the Razorpay refund call failed.
        order = self._delivered(add, 17, c2, [(lemon, 1)])
        item = OrderItem.objects.get(seller_order__order=order)
        request_refund(order, lines=[(item, 1)], reason_code='QUALITY_ISSUE', note='DEMO: waiting for approval.',
                       requested_by=self.master)
        order = self._delivered(add, 18, c3, [(mango, 1)])
        item = OrderItem.objects.get(seller_order__order=order)
        refund = request_refund(order, lines=[(item, 1)], reason_code='QUALITY_ISSUE',
                                note='DEMO: stuck while processing.', requested_by=self.master)
        self.gateway.fail_after = {'create_refund': 0}
        try:
            approve_refund(refund, approved_by=self.master, gateway=self.gateway,
                           confirm_amount_paise=refund.amount_paise)
        except Exception:
            pass   # expected: the refund stays PROCESSING and shows on Needs attention
        self.gateway.fail_after = {}

        # A cancellation that was claimed and never finished (its refund call failed).
        order = add(self._pay(self._place(c1, [(lemon, 1)], 'o19'), 19))
        seller_order = order.seller_orders.get()
        self.gateway.fail_after = {'create_refund': 0}
        try:
            fulfilment.cancel_seller_order(seller_order, actor=seller_order.seller.user, gateway=self.gateway,
                                           reason='DEMO: seller could not fulfil.',
                                           now=self.now - datetime.timedelta(minutes=30))
        except Exception:
            pass
        self.gateway.fail_after = {}

        # Payouts: one overdue (delivered 12 days ago, nothing in the way), one that failed at Razorpay.
        self._delivered(add, 20, c2, [(mango, 1)], days_ago=12)
        order = self._delivered(add, 21, c3, [(lemon, 1)], days_ago=1)
        Transfer.objects.filter(seller_order__order=order).update(
            status=Transfer.FAILED, rzp_status='failed', failure_reason='DEMO: the bank rejected the transfer.')

        # Webhooks: one failed, one that needs a person to decide.
        WebhookEvent.objects.create(event_id='demo-failed-webhook', event_type='refund.processed',
                                    status=WebhookEvent.FAILED, attempts=2, error='DEMO: KeyError: refund entity missing',
                                    payload={'event': 'refund.processed', 'payload': {}})
        WebhookEvent.objects.create(event_id='demo-review-webhook', event_type='payment.captured',
                                    status=WebhookEvent.NEEDS_REVIEW,
                                    error='DEMO: a second payment arrived for an order that is already paid.',
                                    payload={'event': 'payment.captured', 'payload': {}})

    def _amount_of(self, return_request):
        return ReturnRequest.objects.get(pk=return_request.pk).approved_amount_paise

    def _pay_pending(self, order):
        start_payment(order, gateway=self.gateway)
        return order
