"""Seller forms. They only read and shape input; every rule is in seller/services.py and catalogue/services.py."""
import decimal

from django import forms

from accounts.models import SellerProfile
from catalogue.claims import CLAIMS
from catalogue.models import Category, Product


class GFForm(forms.Form):
    """Gives every widget the design-system class."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                continue
            css = 'gf-select' if isinstance(widget, forms.Select) else (
                'gf-textarea' if isinstance(widget, forms.Textarea) else 'gf-input')
            widget.attrs['class'] = f"{widget.attrs.get('class', '')} {css}".strip()


def rupees_to_paise(value):
    """Decimal rupees to integer paise. Rejects part-paise amounts."""
    if value is None:
        return None
    paise = value * 100
    if paise != paise.to_integral_value():
        raise forms.ValidationError('Use at most two decimal places.')
    return int(paise)


def category_label(category):
    return f'{category.parent.name} › {category.name}' if category.parent_id else category.name


class CategoryChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return category_label(obj)


class ProfileForm(GFForm):
    business_name = forms.CharField(max_length=150, label='Business or group name')
    entity_type = forms.ChoiceField(label='Type of seller', choices=[('', 'Choose…')] + list(SellerProfile.ENTITY_TYPE_CHOICES))
    phone = forms.CharField(max_length=16, label='Phone', help_text='With country code, for example +919876543210.')
    maker_story = forms.CharField(label='Your story', widget=forms.Textarea(attrs={'rows': 4}),
                                  help_text='Who makes the products and how. The reviewer reads this.')
    state = forms.CharField(max_length=80, label='State')
    pincode = forms.CharField(max_length=6, label='Pincode')
    address_line1 = forms.CharField(max_length=200, label='Pick-up address: street')
    address_line2 = forms.CharField(max_length=200, required=False, label='Pick-up address: area (optional)')
    city = forms.CharField(max_length=120, label='City or town')

    def values(self):
        data = self.cleaned_data
        return ({k: data[k] for k in ('business_name', 'entity_type', 'phone', 'maker_story', 'state', 'pincode')},
                {'line1': data['address_line1'], 'line2': data['address_line2'], 'city': data['city']})


class ApplyCategoryForm(GFForm):
    category = CategoryChoiceField(queryset=Category.objects.none(), label='Category to sell in', empty_label='Choose…')

    def __init__(self, *args, available=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['category'].queryset = available if available is not None else Category.objects.none()


class DocumentUploadForm(GFForm):
    row = forms.CharField(widget=forms.HiddenInput)
    file = forms.FileField(label='File (PDF, JPEG or PNG)')
    issued_on = forms.DateField(required=False, label='Issued on', widget=forms.DateInput(attrs={'type': 'date'}))
    expires_on = forms.DateField(required=False, label='Expires on', widget=forms.DateInput(attrs={'type': 'date'}))


class DeclarationForm(forms.Form):
    accept = forms.BooleanField(required=False, label='I declare that the documents and details I gave are true.')


class CodeForm(GFForm):
    code = forms.CharField(min_length=6, max_length=6, label='6-digit code',
                           widget=forms.TextInput(attrs={'inputmode': 'numeric', 'autocomplete': 'one-time-code',
                                                         'pattern': '[0-9]{6}'}))




CLAIM_CHOICES = [(code, code.replace('_', ' ').title()) for code in CLAIMS]


class ProductBasicsForm(GFForm):
    """Step 1: what it is and where it comes from. This is all a draft needs to exist."""
    category = CategoryChoiceField(queryset=Category.objects.none(), label='Category', empty_label='Choose…')
    title = forms.CharField(max_length=200, label='Product name', help_text='The name shoppers see, for example "Mango Pickle".')
    origin_village = forms.CharField(max_length=120, label='Village or town')
    origin_district = forms.CharField(max_length=120, label='District')
    origin_state = forms.CharField(max_length=80, label='State')
    origin_pincode = forms.CharField(max_length=6, label='Pincode')

    def __init__(self, *args, categories=None, with_category=True, **kwargs):
        super().__init__(*args, **kwargs)
        if with_category:
            self.fields['category'].queryset = categories if categories is not None else Category.objects.none()
        else:
            del self.fields['category']             # a product keeps its category once it exists

    def values(self):
        d = self.cleaned_data
        return {k: d[k] for k in ('title', 'origin_village', 'origin_district', 'origin_state', 'origin_pincode')}


class ProductDetailsForm(GFForm):
    """Step 2: how it is described, what it claims, and the licence details a regulated product needs."""
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={'rows': 5}), label='Description',
                                  help_text='What it is, how it tastes or feels, how to use it.')
    story = forms.CharField(required=False, label='Maker story or origin', widget=forms.Textarea(attrs={'rows': 4}),
                            help_text='Who makes it and how. Shoppers love this part.')
    claims = forms.MultipleChoiceField(required=False, choices=CLAIM_CHOICES, widget=forms.CheckboxSelectMultiple,
                                       label='Claims', help_text='Organic and GI tagged need a certificate on file.')
    regulatory_details = forms.CharField(
        required=False, widget=forms.Textarea(attrs={'rows': 3}), label='Licence and label details',
        help_text='Required for food, cosmetics, kids and any product with claims: licence number, ingredients, '
                  'batch and expiry information as printed on the label.')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['claims'].widget.attrs.pop('class', None)

    def values(self):
        d = self.cleaned_data
        return {'description': d['description'], 'story': d['story'], 'regulatory_details': d['regulatory_details'],
                'claims': list(d['claims'])}


class VariantForm(GFForm):
    variant = forms.IntegerField(required=False, widget=forms.HiddenInput)
    sku = forms.CharField(max_length=64, label='SKU')
    label = forms.CharField(max_length=120, label='Size or pack')
    price = forms.DecimalField(max_digits=10, decimal_places=2, min_value=decimal.Decimal('0.01'), label='Price (₹)')
    mrp = forms.DecimalField(max_digits=10, decimal_places=2, required=False, min_value=decimal.Decimal('0.01'), label='MRP (₹)')
    stock = forms.IntegerField(min_value=0, label='In stock')
    gst_rate = forms.IntegerField(min_value=0, max_value=40, initial=5, label='GST %')
    hsn_code = forms.CharField(max_length=8, label='HSN code')
    weight_grams = forms.IntegerField(min_value=1, label='Weight (g)')
    length_mm = forms.IntegerField(min_value=1, initial=100, label='Length (mm)')
    width_mm = forms.IntegerField(min_value=1, initial=100, label='Width (mm)')
    height_mm = forms.IntegerField(min_value=1, initial=100, label='Height (mm)')

    def clean_price(self):
        return self._paise('price')

    def clean_mrp(self):
        return self._paise('mrp')

    def _paise(self, name):
        return rupees_to_paise(self.cleaned_data.get(name))

    def fields_for_service(self):
        d = self.cleaned_data
        return {'sku': d['sku'], 'label': d['label'], 'price_paise': d['price'], 'mrp_paise': d['mrp'],
                'gst_rate': d['gst_rate'], 'hsn_code': d['hsn_code'], 'weight_grams': d['weight_grams'],
                'length_mm': d['length_mm'], 'width_mm': d['width_mm'], 'height_mm': d['height_mm']}


class ImageForm(GFForm):
    file = forms.FileField(label='Photo (JPEG, PNG or WebP, up to 5 MB)')
    alt_text = forms.CharField(max_length=200, label='Describe the photo')
    is_primary = forms.BooleanField(required=False, label='Use as the main photo')
