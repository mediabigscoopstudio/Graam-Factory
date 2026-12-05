"""The seller's onboarding, one page per step: profile, categories, documents, confirmation, email code.

After the code the application is with the team and the dashboard shows a waiting page. When the team asks for more,
the dashboard shows the update page (see `update_info_view`). Rules live in seller/services.py; views read the form,
call a service and show the result.
"""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.urls import reverse

from accounts.models import SellerProfile
from audit.models import AuditLog

from . import selectors, services, verification
from .access import seller_required
from .forms import ApplyCategoryForm, CodeForm, DeclarationForm, DocumentUploadForm, ProfileForm
from .models import SellerCategory

WELCOME_KEY = 'onboarding_welcome'

STEP_URLS = {
    services.STEP_PROFILE: 'onboarding_profile', services.STEP_CATEGORIES: 'onboarding_categories',
    services.STEP_DOCUMENTS: 'onboarding_documents', services.STEP_CONFIRM: 'onboarding_confirm',
    services.STEP_CODE: 'onboarding_verify',
}


def _text(error):
    return ' '.join(error.messages) if isinstance(error, ValidationError) else str(error)


def _go(name, *args):
    return redirect(reverse(name, args=args))


def _step_page(request, step, template, context=None):
    seller = request.seller
    names = services.STEP_NAMES
    base = {'step': step, 'step_name': names[step], 'step_count': len(names), 'seller': seller,
            'steps': [{'n': n, 'name': name, 'done': n < step, 'current': n == step} for n, name in names.items()]}
    return render(request, template, base | (context or {}))


def _guard(request, step):
    """None if the seller may open this step; otherwise the redirect that puts them where they belong.

    Only a draft application is filled in step by step. A sent one waits on the dashboard, and one the team sent back
    uses the update page. A step opens only when the steps before it are finished."""
    status = request.seller.approval_status
    if status == SellerProfile.APPROVAL_NEEDS_INFO:
        return _go('update_info')
    if status != SellerProfile.APPROVAL_DRAFT:
        return _go('dashboard')
    if step > services.current_step(request.seller):
        return _go(STEP_URLS[services.current_step(request.seller)])
    return None


def _after_edit(request, step_name, approved_to='dashboard'):
    """Where to go after saving: back to the update page when the team asked for changes, else the next step."""
    status = request.seller.approval_status
    if status == SellerProfile.APPROVAL_NEEDS_INFO:
        return _go('update_info')
    if status == SellerProfile.APPROVAL_APPROVED:
        return _go(approved_to)
    if status != SellerProfile.APPROVAL_DRAFT:
        return _go('dashboard')
    return _go(step_name)


def _profile_initial(seller):
    ship_from = seller.ship_from_addresses.filter(is_default=True).first()
    initial = {f: getattr(seller, f) for f in services.PROFILE_FIELDS}
    if ship_from:
        initial.update(address_line1=ship_from.line1, address_line2=ship_from.line2, city=ship_from.city)
    return initial


@seller_required
def onboarding_view(request):
    """The front door: sends the seller to the step they are on."""
    status = request.seller.approval_status
    if status == SellerProfile.APPROVAL_DRAFT:
        return _go(STEP_URLS[services.current_step(request.seller)])
    return _go('update_info' if status == SellerProfile.APPROVAL_NEEDS_INFO else 'dashboard')


# --- 1. profile ----------------------------------------------------------------------------------------------

@seller_required
def profile_view(request):
    seller = request.seller
    editable = seller.approval_status in (SellerProfile.APPROVAL_DRAFT, SellerProfile.APPROVAL_NEEDS_INFO,
                                          SellerProfile.APPROVAL_APPROVED)
    if not editable:
        return _go('dashboard')
    form = ProfileForm(request.POST) if request.method == 'POST' else ProfileForm(initial=_profile_initial(seller))
    if request.method == 'POST' and form.is_valid():
        values, address = form.values()
        try:
            services.update_profile(seller, actor=request.user, values=values, address=address, request=request)
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _text(error))
        else:
            messages.success(request, 'Profile saved.')
            return _after_edit(request, 'onboarding_categories')
    return _step_page(request, services.STEP_PROFILE, 'seller/onboarding/profile.html',
                      {'form': form, 'gaps': services.profile_gaps(seller)})


# --- 2. categories -------------------------------------------------------------------------------------------

@seller_required
def categories_view(request):
    if (blocked := _guard(request, services.STEP_CATEGORIES)):
        return blocked
    applications = SellerCategory.objects.filter(seller=request.seller).select_related('category__parent').order_by('pk')
    return _step_page(request, services.STEP_CATEGORIES, 'seller/onboarding/categories.html', {
        'applications': applications,
        'apply_form': ApplyCategoryForm(available=selectors.open_categories(request.seller))})


@require_POST
@seller_required
def category_apply_view(request):
    form = ApplyCategoryForm(request.POST, available=selectors.open_categories(request.seller))
    if not form.is_valid():
        messages.error(request, 'Choose a category from the list.')
    else:
        try:
            services.apply_for_category(request.seller, form.cleaned_data['category'], actor=request.user,
                                        request=request)
            messages.success(request, 'Category added.')
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _text(error))
    return _after_edit(request, 'onboarding_categories', approved_to='seller_documents')


# --- 3. documents --------------------------------------------------------------------------------------------

@seller_required
def documents_view(request):
    if (blocked := _guard(request, services.STEP_DOCUMENTS)):
        return blocked
    rows = services.document_checklist(request.seller)
    return _step_page(request, services.STEP_DOCUMENTS, 'seller/onboarding/documents.html', {
        'rows': rows, 'all_uploaded': bool(rows) and all(r['document'] is not None for r in rows),
        'next_step': services.current_step(request.seller) > services.STEP_DOCUMENTS})


@require_POST
@seller_required
def document_upload_view(request):
    form = DocumentUploadForm(request.POST, request.FILES)
    rows = {r['key']: r for r in services.document_checklist(request.seller)}
    if not form.is_valid() or form.cleaned_data['row'] not in rows:
        messages.error(request, 'Choose a document and a file.')
    else:
        row, data = rows[form.cleaned_data['row']], form.cleaned_data
        try:
            services.upload_document(
                request.seller, row['document_type'], data['file'], actor=request.user,
                seller_category=row['seller_category'], issued_on=data['issued_on'], expires_on=data['expires_on'],
                request=request)
            messages.success(request, f'{row["document_type"].label} uploaded.')
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _text(error))
    return _after_edit(request, 'onboarding_documents', approved_to='seller_documents')


# --- 4. confirmation and 5. email code -----------------------------------------------------------------------

@seller_required
def confirm_view(request):
    if (blocked := _guard(request, services.STEP_CONFIRM)):
        return blocked
    seller = request.seller
    form = DeclarationForm(request.POST or None)
    if request.method == 'POST':
        if form.is_valid() and form.cleaned_data['accept']:
            verification.record_declaration(request)
            try:
                verification.send_code(request, request.user)
            except ValidationError as error:
                if not verification.has_live_code(request):
                    messages.error(request, _text(error))
            return _go('onboarding_verify')
        messages.error(request, 'Please read the declaration and tick the box to continue.')
    return _step_page(request, services.STEP_CONFIRM, 'seller/onboarding/confirm.html', {
        'declaration': form, 'rows': services.document_checklist(seller),
        'applications': SellerCategory.objects.filter(seller=seller).select_related('category'),
        'ship_from': seller.ship_from_addresses.filter(is_default=True).first(), 'email': request.user.email})


def _code_state(request):
    """Seconds left on the live code, making a fresh one if it has run out. Returns (seconds, problem_text)."""
    problem = ''
    if not verification.has_live_code(request):
        try:
            verification.send_code(request, request.user)
        except ValidationError as error:
            problem = _text(error)
    return verification.seconds_left(request), problem


@seller_required
def verify_view(request):
    if (blocked := _guard(request, services.STEP_CODE - 1)):
        return blocked
    if not verification.declaration_recorded(request):
        return _go('onboarding_confirm')
    form = CodeForm(request.POST or None)
    problem = ''
    if request.method == 'POST' and form.is_valid():
        try:
            verification.check_code(request, request.user, form.cleaned_data['code'])
            services.submit_application(request.seller, actor=request.user, request=request)
        except verification.CodeExpired:
            messages.error(request, 'That code has run out, so we emailed you a new one. Only the newest code works.')
            form = CodeForm()
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, _text(error))
        else:
            request.session[WELCOME_KEY] = True
            return _go('onboarding_welcome')
    left, problem = _code_state(request)
    return _step_page(request, services.STEP_CODE, 'seller/onboarding/verify.html', {
        'form': form, 'email': request.user.email, 'left': left, 'problem': problem,
        'lifetime': verification.CODE_LIFETIME})


@require_POST
@seller_required
def resend_code_view(request):
    """Used by the page when the countdown ends (it asks for JSON), and as a plain form."""
    wants_json = request.headers.get('X-Requested-With') == 'fetch'
    if (blocked := _guard(request, services.STEP_CODE - 1)):
        return JsonResponse({'ok': False, 'message': 'Please reload the page.'}, status=409) if wants_json else blocked
    try:
        verification.send_code(request, request.user)
        ok, message = True, 'A new code was emailed. Only the newest code works.'
    except ValidationError as error:
        ok, message = False, _text(error)
    left = verification.seconds_left(request)
    if wants_json:
        return JsonResponse({'ok': ok, 'message': message, 'left': left})
    (messages.success if ok else messages.error)(request, message)
    return _go('onboarding_verify')


# --- after the team asks for more ----------------------------------------------------------------------------

@seller_required
def update_info_view(request):
    """The dashboard page shown while the team is waiting on the seller: what they asked, and where to fix it."""
    seller = request.seller
    requests = services.information_requests(seller)
    if not requests['open']:
        return _go('dashboard')
    rows = services.document_checklist(seller)
    gaps = services.profile_gaps(seller)
    return render(request, 'seller/update_info.html', {
        'page_title': 'Update your information', 'active_nav': 'dashboard', 'seller': seller, 'asked': requests,
        'rows': rows, 'gaps': gaps, 'declaration': DeclarationForm(),
        'can_resend': not gaps and not requests['documents'] and all(r['document'] is not None for r in rows),
        'timeline': AuditLog.objects.filter(target_app_label='accounts', target_model='sellerprofile',
                                            target_id=str(seller.pk)).select_related('actor')
        .order_by('-created_at', '-pk')[:8]})


@require_POST
@seller_required
def resubmit_view(request):
    form = DeclarationForm(request.POST)
    if not (form.is_valid() and form.cleaned_data['accept']):
        messages.error(request, 'Please tick the declaration to send your answers.')
        return _go('update_info')
    try:
        services.resubmit_information(request.seller, actor=request.user, request=request)
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
        return _go('update_info')
    messages.success(request, 'Sent. The team will look at it again.')
    return _go('dashboard')


@require_POST
@seller_required
def reopen_view(request):
    try:
        services.reopen_application(request.seller, actor=request.user, request=request)
        messages.success(request, 'Your application is open again. Update it and submit.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _go('onboarding')


@require_POST
@seller_required
def category_submit_view(request, pk):
    application = get_object_or_404(SellerCategory, pk=pk, seller=request.seller)
    try:
        services.submit_category_for_review(application, actor=request.user, request=request)
        messages.success(request, 'Sent for review.')
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _text(error))
    return _go('update_info')


# --- after the code: the welcome page, then the dashboard -----------------------------------------------------

@seller_required
def welcome_view(request):
    """A celebration page shown once after the application is sent. "Get started" opens the dashboard."""
    if not request.session.get(WELCOME_KEY) or request.seller.approval_status not in (
            SellerProfile.APPROVAL_DOCS_SUBMITTED, SellerProfile.APPROVAL_UNDER_REVIEW):
        return _go('dashboard')
    return render(request, 'seller/onboarding/welcome.html', {
        'seller': request.seller, 'confetti': range(28), 'email': request.user.email})


@seller_required
def welcome_start_view(request):
    request.session.pop(WELCOME_KEY, None)
    return _go('dashboard')


# --- documents for a seller who is already approved ---------------------------------------------------------

@seller_required
def seller_documents_view(request):
    """Upload or replace documents, and apply for another category, after approval. New categories bring new documents."""
    seller = request.seller
    if seller.approval_status != SellerProfile.APPROVAL_APPROVED:
        return _go('dashboard')
    rows = services.document_checklist(seller)
    return render(request, 'seller/documents.html', {
        'page_title': 'Documents', 'active_nav': 'documents', 'seller': seller, 'rows': rows,
        'applications': SellerCategory.objects.filter(seller=seller).select_related('category').order_by('pk'),
        'apply_form': ApplyCategoryForm(available=selectors.open_categories(seller)),
        'waiting': [r for r in rows if r['document'] is None or r['document'].status != 'APPROVED']})
