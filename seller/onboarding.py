"""The seller's onboarding screens: profile, categories, documents, submit, and where approval stands."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts.models import SellerProfile
from audit.models import AuditLog

from . import selectors, services
from .access import seller_required
from .forms import ApplyCategoryForm, DeclarationForm, DocumentUploadForm, ProfileForm
from .models import SellerCategory


def _text(error):
    return ' '.join(error.messages) if isinstance(error, ValidationError) else str(error)


def _back():
    return redirect(reverse('onboarding'))


def _run(request, operation, success):
    try:
        operation()
        messages.success(request, success)
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _back()


def _profile_initial(seller):
    ship_from = seller.ship_from_addresses.filter(is_default=True).first()
    initial = {f: getattr(seller, f) for f in services.PROFILE_FIELDS}
    if ship_from:
        initial.update(address_line1=ship_from.line1, address_line2=ship_from.line2, city=ship_from.city)
    return initial


def onboarding_context(seller, *, profile_form=None):
    applications = []
    for application in SellerCategory.objects.filter(seller=seller).select_related('category__parent').order_by('pk'):
        applications.append({
            'application': application,
            'reason': selectors.latest_reason(application, statuses=['NEEDS_INFO', 'REJECTED', 'SUSPENDED'], key='status'),
            'missing': services.category_documents_missing(application),
            'can_send': application.status in (SellerCategory.PENDING_DOCS, SellerCategory.NEEDS_INFO),
        })
    rows = services.document_checklist(seller)
    gaps = services.profile_gaps(seller)
    status = seller.approval_status
    return {
        'page_title': 'Get approved', 'active_nav': 'onboarding', 'seller': seller,
        'profile_form': profile_form or ProfileForm(initial=_profile_initial(seller)), 'gaps': gaps,
        'applications': applications, 'apply_form': ApplyCategoryForm(available=selectors.open_categories(seller)),
        'rows': rows, 'upload_forms': {r['key']: DocumentUploadForm(initial={'row': r['key']}) for r in rows},
        'status_reason': selectors.latest_reason(seller, statuses=['NEEDS_INFO', 'REJECTED', 'SUSPENDED'],
                                                 key='approval_status'),
        'can_submit': status in (SellerProfile.APPROVAL_DRAFT, SellerProfile.APPROVAL_NEEDS_INFO),
        'can_reopen': status == SellerProfile.APPROVAL_REJECTED,
        'declaration': DeclarationForm(),
        'all_uploaded': bool(rows) and all(r['document'] is not None for r in rows),
        'timeline': AuditLog.objects.filter(target_app_label='accounts', target_model='sellerprofile',
                                            target_id=str(seller.pk)).select_related('actor')
        .order_by('-created_at', '-pk')[:12],
    }


@seller_required
def onboarding_view(request):
    return render(request, 'seller/onboarding.html', onboarding_context(request.seller))


@require_POST
@seller_required
def profile_save_view(request):
    form = ProfileForm(request.POST)
    if not form.is_valid():
        return render(request, 'seller/onboarding.html', onboarding_context(request.seller, profile_form=form))
    values, address = form.values()
    try:
        services.update_profile(request.seller, actor=request.user, values=values, address=address, request=request)
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
        return render(request, 'seller/onboarding.html', onboarding_context(request.seller, profile_form=form))
    messages.success(request, 'Profile saved.')
    return _back()


@require_POST
@seller_required
def category_apply_view(request):
    form = ApplyCategoryForm(request.POST, available=selectors.open_categories(request.seller))
    if not form.is_valid():
        messages.error(request, 'Choose a category from the list.')
        return _back()
    return _run(request, lambda: services.apply_for_category(
        request.seller, form.cleaned_data['category'], actor=request.user, request=request),
        'Application started. Upload the documents it needs, then send it for review.')


@require_POST
@seller_required
def category_submit_view(request, pk):
    application = get_object_or_404(SellerCategory, pk=pk, seller=request.seller)
    return _run(request, lambda: services.submit_category_for_review(application, actor=request.user, request=request),
                'Sent for review.')


@require_POST
@seller_required
def document_upload_view(request):
    form = DocumentUploadForm(request.POST, request.FILES)
    rows = {r['key']: r for r in services.document_checklist(request.seller)}
    if not form.is_valid() or form.cleaned_data['row'] not in rows:
        messages.error(request, 'Choose a document and a file.')
        return _back()
    row = rows[form.cleaned_data['row']]
    data = form.cleaned_data
    return _run(request, lambda: services.upload_document(
        request.seller, row['document_type'], data['file'], actor=request.user,
        seller_category=row['seller_category'], issued_on=data['issued_on'], expires_on=data['expires_on'],
        request=request), f'{row["document_type"].label} uploaded.')


@require_POST
@seller_required
def documents_submit_view(request):
    form = DeclarationForm(request.POST)
    accepted = form.is_valid() and form.cleaned_data['accept']
    return _run(request, lambda: services.submit_documents(
        request.seller, actor=request.user, declaration_accepted=accepted, require_profile=True, request=request),
        'Submitted. The Graam Factory team will review your documents.')


@require_POST
@seller_required
def reopen_view(request):
    return _run(request, lambda: services.reopen_application(request.seller, actor=request.user, request=request),
                'Your application is open again. Update it and submit.')
