from django import forms

from accounts.models import SellerProfile
from catalogue.models import Category
from audit.models import AuditLog


class ReasonForm(forms.Form):
    """A free-text reason or message. `required` is set by the view for each action."""

    reason = forms.CharField(max_length=500, required=False, strip=True, label='Reason')

    def __init__(self, *args, reason_required=False, label='Reason', **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['reason'].required = reason_required
        self.fields['reason'].label = label


class SellerFilterForm(forms.Form):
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


class ProductFilterForm(forms.Form):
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


class AuditFilterForm(forms.Form):
    actor = forms.CharField(required=False, label='Actor email', max_length=254)
    action = forms.CharField(required=False, label='Action', max_length=64)
    target = forms.CharField(required=False, label='Object type', max_length=64)
    date_from = forms.DateField(required=False, label='From', widget=forms.DateInput(attrs={'type': 'date'}))
    date_to = forms.DateField(required=False, label='To', widget=forms.DateInput(attrs={'type': 'date'}))
