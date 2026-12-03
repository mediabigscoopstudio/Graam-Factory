"""Permanent deletion of users, sellers and products from the Django admin (master superusers only).

The data model protects seller documents, products and orders on purpose, so the stock "Delete" button cannot remove a
seller. This does it in the right order inside one transaction, and also removes the uploaded files (KYC documents and
product photos). It refuses, with the reason shown, to delete anyone who has orders: orders and payments are financial
records. It also refuses to delete staff and master accounts, or your own.
"""
from django.contrib import messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import ProtectedError
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse

from audit.services import log_event

HAS_ORDERS = 'It has orders. Orders and payments are financial records, so it cannot be deleted.'


def _kind(obj):
    return obj._meta.model_name


def blocked_reason(obj, actor):
    """Why this object may not be deleted, or '' if it may."""
    from catalogue.models import Product
    from orders.models import Order, OrderItem, SellerOrder
    from .models import SellerProfile, User
    if isinstance(obj, User):
        if obj.pk == actor.pk:
            return 'You cannot delete the account you are signed in with.'
        if obj.is_superuser or obj.is_staff or obj.staff_role:
            return 'Staff and master accounts cannot be deleted here.'
        profile = getattr(obj, 'seller_profile', None)
        if Order.objects.filter(customer=obj).exists() or (
                profile is not None and SellerOrder.objects.filter(seller=profile).exists()):
            return HAS_ORDERS
    elif isinstance(obj, SellerProfile):
        if SellerOrder.objects.filter(seller=obj).exists():
            return HAS_ORDERS
    elif isinstance(obj, Product):
        if OrderItem.objects.filter(variant__product=obj).exists():
            return HAS_ORDERS
    return ''


def describe(obj):
    """A few lines saying what goes with this object."""
    from catalogue.models import Product
    from .models import SellerProfile, User
    if isinstance(obj, User):
        lines = ['The account and its sign-in, notifications and consent records.']
        profile = getattr(obj, 'seller_profile', None)
        return lines + (describe(profile) if profile else [])
    if isinstance(obj, SellerProfile):
        return [f'The seller profile, {obj.products.count()} product(s) with their variants, stock and photos, '
                f'{obj.documents.count()} uploaded document(s) and the files on disk, categories and pick-up addresses.']
    if isinstance(obj, Product):
        return ['The product with its variants, stock and photo files.']
    return []


def purge_seller(profile):
    from payments.models import SellerPayoutAccount
    from seller.models import SellerDocument
    with transaction.atomic():
        SellerDocument.objects.filter(seller=profile).delete()      # first: documents protect the seller and categories
        for product in profile.products.all():
            product.delete()
        SellerPayoutAccount.objects.filter(seller=profile).delete()
        profile.delete()


def purge(obj, *, actor, request=None):
    """Delete `obj` and everything of theirs. Raises ValidationError with a reason if something still protects it."""
    from catalogue.models import Product
    from .models import SellerProfile, User
    reason = blocked_reason(obj, actor)
    if reason:
        raise ValidationError(reason)
    kind, pk = _kind(obj), obj.pk
    try:
        with transaction.atomic():
            if isinstance(obj, User):
                profile = getattr(obj, 'seller_profile', None)
                if profile is not None:
                    purge_seller(profile)
                obj.delete()
            elif isinstance(obj, SellerProfile):
                purge_seller(obj)
            elif isinstance(obj, Product):
                obj.delete()
            else:
                raise ValidationError('This kind of record cannot be deleted here.')
    except ProtectedError:
        raise ValidationError('Other records still depend on it (orders, payments or returns), so it was kept.')
    log_event(actor=actor, action='ADMIN_PURGE', app_label=obj._meta.app_label, model=kind, object_id=pk, request=request)


class PurgeAdminMixin:
    """Replaces the admin's Delete button and "delete selected" action with a permanent delete that works."""

    purge_template = 'admin/purge_confirm.html'

    def has_delete_permission(self, request, obj=None):
        return bool(request.user.is_active and request.user.is_superuser)

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        if self.has_delete_permission(request):
            actions['purge_selected'] = (type(self).purge_selected, 'purge_selected',
                                         'Delete permanently (with all their data and files)')
        return actions

    def _purge_page(self, request, objs, *, bulk):
        items = [{'obj': o, 'blocked': blocked_reason(o, request.user), 'lines': describe(o)} for o in objs]
        context = dict(self.admin_site.each_context(request), title='Delete permanently', items=items, bulk=bulk,
                       opts=self.model._meta, can_go=any(not i['blocked'] for i in items))
        return TemplateResponse(request, self.purge_template, context)

    def _run_purge(self, request, objs):
        done = 0
        for obj in objs:
            try:
                purge(obj, actor=request.user, request=request)
                done += 1
            except ValidationError as error:
                self.message_user(request, f'{obj}: {" ".join(error.messages)}', messages.WARNING)
        if done:
            self.message_user(request, f'Deleted {done} record(s) permanently.', messages.SUCCESS)

    def purge_selected(self, request, queryset):
        objs = list(queryset)
        if request.POST.get('purge_confirm') == 'yes':
            self._run_purge(request, objs)
            return None
        return self._purge_page(request, objs, bulk=True)

    def delete_view(self, request, object_id, extra_context=None):
        obj = self.get_object(request, unquote(object_id))
        if obj is None or not self.has_delete_permission(request, obj):
            return super().delete_view(request, object_id, extra_context)
        if request.method == 'POST' and request.POST.get('purge_confirm') == 'yes':
            self._run_purge(request, [obj])
            return HttpResponseRedirect(reverse(f'admin:{obj._meta.app_label}_{obj._meta.model_name}_changelist'))
        return self._purge_page(request, [obj], bulk=False)
