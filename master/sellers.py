"""Sellers: list, detail and the staff actions. Every action calls an existing service."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from accounts import seller_states as states
from accounts.models import SellerProfile
from accounts.services import transition_seller
from audit.models import AuditLog
from seller import services as seller_services
from seller.services import SELLER_CATEGORY_TRANSITIONS
from seller.models import SellerCategory, SellerDocument

from . import selectors
from .access import master_required
from .forms import ReasonForm, SellerFilterForm
from .pagination import paginate

SELLERS_PER_PAGE = 25

# Target statuses that the staff must explain in writing.
SELLER_NOTE_REQUIRED = {states.NEEDS_INFO, states.REJECTED, states.SUSPENDED}
SELLER_ACTION_LABELS = {
    states.NEEDS_INFO: 'Ask seller for information',
    states.APPROVED: 'Approve seller',
    states.REJECTED: 'Reject seller',
    states.SUSPENDED: 'Suspend seller',
}
SELLER_ACTION_TONES = {states.NEEDS_INFO: 'pink', states.APPROVED: 'lime', states.REJECTED: 'ink', states.SUSPENDED: 'ink'}

CATEGORY_ACTION_LABELS = {
    SellerCategory.UNDER_REVIEW: 'Send to review',
    SellerCategory.NEEDS_INFO: 'Ask for information',
    SellerCategory.APPROVED: 'Approve category',
    SellerCategory.REJECTED: 'Reject category',
    SellerCategory.SUSPENDED: 'Suspend category',
}
CATEGORY_NOTE_REQUIRED = {SellerCategory.NEEDS_INFO, SellerCategory.REJECTED, SellerCategory.SUSPENDED}
CATEGORY_TONES = {
    SellerCategory.UNDER_REVIEW: 'cream',
    SellerCategory.NEEDS_INFO: 'pink',
    SellerCategory.APPROVED: 'lime',
    SellerCategory.REJECTED: 'ink',
    SellerCategory.SUSPENDED: 'ink',
}


def _message_text(error):
    if isinstance(error, ValidationError):
        return ' '.join(error.messages)
    return str(error)


def _staff_targets(from_status):
    """Targets a staff member may choose from this approval status, per the transition table."""
    return [
        to_status
        for (frm, to_status), driver in states.TRANSITIONS.items()
        if frm == from_status and driver == states.STAFF
    ]


def _category_targets(from_status):
    return [to for (frm, to) in SELLER_CATEGORY_TRANSITIONS if frm == from_status]


def _group_documents(documents):
    """One row per document type: the current version, plus older versions behind it."""
    groups = {}
    for document in documents:
        code = document.document_type.code
        group = groups.setdefault(
            code, {'document_type': document.document_type, 'current': None, 'history': []}
        )
        if document.is_current and group['current'] is None:
            group['current'] = document
        else:
            group['history'].append(document)
    return sorted(groups.values(), key=lambda group: group['document_type'].code)


def _seller_timeline(profile, document_ids, category_ids):
    query = Q(target_app_label='accounts', target_model='sellerprofile', target_id=str(profile.pk))
    query |= Q(target_app_label='accounts', target_model='user', target_id=str(profile.user_id))
    query |= Q(target_app_label='seller', target_model='sellerdocument',
               target_id__in=[str(pk) for pk in document_ids])
    query |= Q(target_app_label='seller', target_model='sellercategory',
               target_id__in=[str(pk) for pk in category_ids])
    return AuditLog.objects.filter(query).select_related('actor').order_by('-created_at', '-pk')[:60]


@master_required
def seller_list_view(request):
    form = SellerFilterForm(request.GET or None)
    filters = dict(form.cleaned_data) if form.is_valid() else {}
    filters['queue'] = request.GET.get('queue', '')
    sellers, query = paginate(request, selectors.seller_list(filters), SELLERS_PER_PAGE)
    context = {
        'page_title': 'Sellers',
        'active_nav': 'sellers',
        'form': form,
        'page_obj': sellers,
        'query': query,
        'queue': filters['queue'],
    }
    return render(request, 'master/sellers/list.html', context)


@master_required
def seller_detail_view(request, pk):
    profile = get_object_or_404(SellerProfile.objects.select_related('user', 'approved_by'), pk=pk)
    categories = list(profile.seller_categories.select_related('category').order_by('category__name'))
    documents = list(
        SellerDocument.objects.filter(seller=profile)
        .select_related('document_type', 'seller_category__category')
        .order_by('document_type__code', '-uploaded_at', '-pk')
    )
    timeline = _seller_timeline(
        profile,
        document_ids=[doc.pk for doc in documents],
        category_ids=[cat.pk for cat in categories],
    )
    context = {
        'page_title': profile.business_name or profile.user.email,
        'active_nav': 'sellers',
        'seller': profile,
        'categories': categories,
        'category_rows': [
            {
                'sc': sc,
                'actions': [
                    {'to': to, 'label': CATEGORY_ACTION_LABELS[to], 'tone': CATEGORY_TONES[to],
                     'note_required': to in CATEGORY_NOTE_REQUIRED}
                    for to in _category_targets(sc.status) if to in CATEGORY_ACTION_LABELS
                ],
            }
            for sc in categories
        ],
        'document_groups': _group_documents(documents),
        'addresses': profile.ship_from_addresses.order_by('-is_default', 'label'),
        'seller_actions': [
            {'to': to, 'label': SELLER_ACTION_LABELS[to], 'note_required': to in SELLER_NOTE_REQUIRED,
             'tone': SELLER_ACTION_TONES[to]}
            for to in _staff_targets(profile.approval_status) if to in SELLER_ACTION_LABELS
        ],
        'timeline': timeline,
        'pan_masked': profile.pan_masked,
    }
    return render(request, 'master/sellers/detail.html', context)


@master_required
@require_POST
def seller_status_action_view(request, pk):
    profile = get_object_or_404(SellerProfile, pk=pk)
    to_status = request.POST.get('to_status', '')
    was_suspended = profile.approval_status == states.SUSPENDED
    if states.TRANSITIONS.get((profile.approval_status, to_status)) != states.STAFF:
        messages.error(request, 'That change is not allowed from the seller\'s current status.')
        return redirect(reverse('seller_detail', args=[profile.pk]))

    form = ReasonForm(request.POST, reason_required=to_status in SELLER_NOTE_REQUIRED,
                      label='Message to the seller' if to_status == states.NEEDS_INFO else 'Reason')
    if not form.is_valid():
        messages.error(request, 'A reason is required for this change.')
        return redirect(reverse('seller_detail', args=[profile.pk]))
    note = form.cleaned_data['reason']

    try:
        if to_status == states.SUSPENDED:
            seller_services.suspend_seller(profile, actor=request.user, reason=note, request=request)
        else:
            transition_seller(profile, to_status, actor=request.user, note=note, request=request)
        if was_suspended and to_status == states.APPROVED:
            messages.success(request, 'Seller reinstated.')
        else:
            messages.success(request, f'Seller is now {dict(states.APPROVAL_STATUS_CHOICES)[to_status]}.')
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
    return redirect(reverse('seller_detail', args=[profile.pk]))


@master_required
@require_POST
def seller_category_action_view(request, pk, sc_pk):
    profile = get_object_or_404(SellerProfile, pk=pk)
    seller_category = get_object_or_404(SellerCategory.objects.select_related('category'), pk=sc_pk, seller=profile)
    to_status = request.POST.get('to_status', '')
    detail_url = reverse('seller_detail', args=[profile.pk])
    if to_status not in _category_targets(seller_category.status):
        messages.error(request, 'That change is not allowed from the category\'s current status.')
        return redirect(detail_url)

    form = ReasonForm(request.POST, reason_required=to_status in CATEGORY_NOTE_REQUIRED,
                      label='Message or reason')
    if not form.is_valid():
        messages.error(request, 'A message or reason is required for this change.')
        return redirect(detail_url)
    try:
        seller_services.set_seller_category_status(
            seller_category, to_status, actor=request.user, note=form.cleaned_data['reason'], request=request,
        )
        messages.success(request, f'{seller_category.category.name} is now {dict(SellerCategory.STATUS_CHOICES)[to_status]}.')
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
    return redirect(detail_url)


@master_required
@require_POST
def document_review_action_view(request, pk, doc_pk):
    profile = get_object_or_404(SellerProfile, pk=pk)
    document = get_object_or_404(SellerDocument.objects.select_related('document_type'), pk=doc_pk, seller=profile)
    decision = request.POST.get('decision', '')
    detail_url = reverse('seller_detail', args=[profile.pk])
    try:
        if decision == 'pickup':
            seller_services.start_document_review(document, actor=request.user, request=request)
            messages.success(request, f'{document.document_type.label} is now under review.')
        elif decision in (SellerDocument.APPROVED, SellerDocument.REJECTED):
            form = ReasonForm(request.POST, reason_required=decision == SellerDocument.REJECTED)
            if not form.is_valid():
                messages.error(request, 'A reason is required to reject a document.')
                return redirect(detail_url)
            seller_services.review_document(
                document, actor=request.user, decision=decision,
                reason=form.cleaned_data['reason'], request=request,
            )
            messages.success(request, f'{document.document_type.label} {decision.lower()}.')
        else:
            messages.error(request, 'Unknown review decision.')
    except (PermissionDenied, ValidationError) as error:
        messages.error(request, _message_text(error))
    return redirect(detail_url)
