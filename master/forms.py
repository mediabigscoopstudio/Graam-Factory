from django import forms


class GFForm(forms.Form):
    """Gives every widget the design-system class, so inputs match the rest of the UI."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.Select):
                css = 'gf-select'
            elif isinstance(widget, forms.Textarea):
                css = 'gf-textarea'
            else:
                css = 'gf-input'
            widget.attrs['class'] = f"{widget.attrs.get('class', '')} {css}".strip()

from accounts.models import SellerProfile
from catalogue.models import Category
from audit.models import AuditLog


class ReasonForm(GFForm):
    """A free-text reason or message. `required` is set by the view for each action."""

    reason = forms.CharField(max_length=500, required=False, strip=True, label='Reason')

    def __init__(self, *args, reason_required=False, label='Reason', **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['reason'].required = reason_required
        self.fields['reason'].label = label
        self.fields['reason'].widget = forms.Textarea(attrs={'rows': 3})


class SellerFilterForm(GFForm):
    q = forms.CharField(required=False, label='Search', max_length=120)
    status = forms.ChoiceField(
        required=False,
        label='Status',
        choices=[('', 'All statuses')] + list(SellerProfile._meta.get_field('approval_status').choices),
    )
    category = forms.ModelChoiceField(
        required=False,
        queryset=Category.objects.order_by('name'),
        label='Category',
        empty_label='All categories',
    )


class ProductFilterForm(GFForm):
    status = forms.ChoiceField(required=False, label='Status', choices=[])
    category = forms.ModelChoiceField(
        required=False,
        queryset=Category.objects.order_by('name'),
        label='Category',
        empty_label='All categories',
    )
    q = forms.CharField(required=False, label='Seller or product', max_length=120)

    def __init__(self, *args, **kwargs):
        from catalogue.constants import PRODUCT_STATUS_CHOICES

        super().__init__(*args, **kwargs)
        self.fields['status'].choices = [('', 'All statuses')] + PRODUCT_STATUS_CHOICES


class AuditFilterForm(GFForm):
    actor = forms.CharField(required=False, label='Actor email', max_length=254)
    action = forms.CharField(required=False, label='Action', max_length=64)
    target = forms.CharField(required=False, label='Object type', max_length=64)
    date_from = forms.DateField(required=False, label='From', widget=forms.DateInput(attrs={'type': 'date'}))
    date_to = forms.DateField(required=False, label='To', widget=forms.DateInput(attrs={'type': 'date'}))


class OrderFilterForm(GFForm):
    q = forms.CharField(required=False, label='Order number, customer or seller', max_length=120)
    status = forms.ChoiceField(required=False, label='Order status', choices=[])
    seller_status = forms.ChoiceField(required=False, label='A seller part is', choices=[])

    def __init__(self, *args, **kwargs):
        from orders.models import Order, SellerOrder
        super().__init__(*args, **kwargs)
        self.fields['status'].choices = [('', 'Any')] + list(Order.STATUS_CHOICES)
        self.fields['seller_status'].choices = [('', 'Any')] + list(SellerOrder.STATUS_CHOICES)


class StatusFilterForm(GFForm):
    """A status dropdown and a search box. The view sets the choices and the search label."""
    q = forms.CharField(required=False, label='Search', max_length=120)
    status = forms.ChoiceField(required=False, label='Status', choices=[])

    def __init__(self, *args, choices=(), search_label='Search', **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['status'].choices = [('', 'All statuses')] + list(choices)
        self.fields['q'].label = search_label


class QualifyFilterForm(GFForm):
    q = forms.CharField(required=False, label='Seller or product', max_length=120)
    category = forms.ModelChoiceField(required=False, queryset=Category.objects.order_by('name'),
                                      label='Category', empty_label='All categories')
