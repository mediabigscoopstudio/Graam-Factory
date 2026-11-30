"""Master category management. The rules live in catalogue.services; these views collect input and show the result."""
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from audit.models import AuditLog
from catalogue import services
from catalogue.models import Category

from . import selectors
from .access import master_required
from .sellers import _message_text


def _back():
    return redirect(reverse('categories_list'))


def _run(request, operation, success):
    try:
        operation()
        messages.success(request, success)
    except (ValidationError, PermissionDenied) as error:
        messages.error(request, _message_text(error))
    return _back()


def _parent_from(request, field='parent'):
    value = request.POST.get(field, '')
    return get_object_or_404(Category, pk=value) if value else None


@master_required
def categories_list_view(request):
    rows = selectors.category_tree()
    top_level = [row['category'] for row in rows if row['depth'] == 0]
    for row in rows:
        category = row['category']
        row['move_targets'] = [] if row['has_children'] else [t for t in top_level if t.pk != category.pk]
    timeline = AuditLog.objects.filter(target_app_label='catalogue', target_model='category') \
        .select_related('actor').order_by('-created_at', '-pk')[:15]
    return render(request, 'master/categories/list.html', {
        'page_title': 'Categories', 'active_nav': 'categories', 'rows': rows, 'top_level': top_level,
        'risk_choices': Category.RISK_CHOICES, 'timeline': timeline})


@require_POST
@master_required
def category_create_view(request):
    return _run(request, lambda: services.create_category(
        actor=request.user, name=request.POST.get('name', ''), parent=_parent_from(request),
        slug=request.POST.get('slug', ''), risk_tier=request.POST.get('risk_tier', Category.RISK_LOW),
        request=request), 'Category created.')


@require_POST
@master_required
def category_rename_view(request, pk):
    category = get_object_or_404(Category, pk=pk)
    return _run(request, lambda: services.rename_category(
        category, actor=request.user, name=request.POST.get('name', ''), slug=request.POST.get('slug', ''),
        request=request), 'Category saved.')


@require_POST
@master_required
def category_move_view(request, pk):
    category = get_object_or_404(Category, pk=pk)
    return _run(request, lambda: services.move_category(
        category, actor=request.user, parent=_parent_from(request), request=request), 'Category moved.')


@require_POST
@master_required
def category_reorder_view(request, pk):
    category = get_object_or_404(Category, pk=pk)
    return _run(request, lambda: services.reorder_category(
        category, actor=request.user, direction=request.POST.get('direction', ''), request=request), 'Order saved.')


@require_POST
@master_required
def category_visibility_view(request, pk):
    category = get_object_or_404(Category, pk=pk)
    show = request.POST.get('visible') == '1'
    return _run(request, lambda: services.set_category_visibility(
        category, actor=request.user, visible=show, request=request),
        'Category is now shown.' if show else 'Category is now hidden.')


@require_POST
@master_required
def category_delete_view(request, pk):
    category = get_object_or_404(Category, pk=pk)
    return _run(request, lambda: services.delete_category(category, actor=request.user, request=request),
                'Category deleted.')
