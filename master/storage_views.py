"""Master "Storage & cleanup" screens. Master-only. Every change is a POST; no GET ever deletes anything.

The rules live in master.storage. These views collect the selection, show the plan, and call the service.
"""
from django import forms
from django.contrib import messages
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from accounts.models import SellerProfile
from catalogue import constants as c

from . import storage
from .access import master_required
from .forms import GFForm
from .pagination import paginate

PER_PAGE = 50
CONFIRM_WORD = 'DELETE'


class MediaFilterForm(GFForm):
    q = forms.CharField(required=False, label='Search', max_length=120)
    kind = forms.ChoiceField(required=False, label='Kind', choices=[
        ('', 'All kinds'), (storage.PRODUCT_IMAGE, 'Product photos'), (storage.KYC_DOCUMENT, 'KYC documents')])
    seller = forms.IntegerField(required=False, label='Seller id', min_value=1)
    product_status = forms.ChoiceField(required=False, label='Product status',
                                       choices=[('', 'Any status')] + list(c.PRODUCT_STATUS_CHOICES))
    min_size_mb = forms.FloatField(required=False, label='Min size (MB)', min_value=0)
    older_than_days = forms.IntegerField(required=False, label='Older than (days)', min_value=0)
    orphans_only = forms.BooleanField(required=False, label='Missing on disk only')
    inactive_photos = forms.BooleanField(required=False, label='Only photos on non-live products')
    sort = forms.ChoiceField(required=False, label='Sort', choices=[
        ('size', 'Largest first'), ('date', 'Newest first'), ('seller', 'Seller')])

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name in ('orphans_only', 'inactive_photos'):
            self.fields[name].widget.attrs['class'] = ''


def _filters(data):
    form = MediaFilterForm(data or None)
    cleaned = dict(form.cleaned_data) if form.is_valid() else {}
    return form, cleaned


def _mb(size):
    return round((size or 0) / (1024 * 1024), 2)


@master_required
def storage_overview_view(request):
    data = storage.overview()
    return render(request, 'master/storage/overview.html', {
        'page_title': 'Storage', 'active_nav': 'storage', 'data': data, 'total_mb': _mb(data['total_bytes'])})


@master_required
def media_list_view(request):
    form, cleaned = _filters(request.GET)
    rows = storage.filter_rows(storage.iter_media_files(), cleaned)
    page, query = paginate(request, rows, PER_PAGE)
    storage.restat(list(page.object_list))          # fresh size for the 50 on screen, nobody else
    sellers = SellerProfile.objects.filter(pk=cleaned.get('seller')).select_related('user') if cleaned.get(
        'seller') else []
    return render(request, 'master/storage/files.html', {
        'page_title': 'Media files', 'active_nav': 'storage', 'form': form, 'page_obj': page, 'query': query,
        'matching': len(rows), 'matching_mb': _mb(sum(row.size or 0 for row in rows)), 'sellers': sellers})


def _selection(request):
    """The keys the master chose: ticked rows, or every row matching the filter (resolved here, on the server)."""
    if request.POST.get('select_all_matching') == '1':
        _, cleaned = _filters(request.POST)
        return [row.key for row in storage.filter_rows(storage.iter_media_files(with_context=False), cleaned)]
    keys = list(request.POST.getlist('selected'))
    packed = request.POST.get('keys', '')
    if packed:
        keys += [k for k in packed.split(',') if k]
    return keys


def _plan_context(request, plan, **extra):
    context = {
        'page_title': 'Delete media files', 'active_nav': 'storage', 'plan': plan,
        'first_rows': plan.rows[:20], 'more': max(0, plan.count - 20), 'total_mb': _mb(plan.bytes),
        'keys': ','.join(plan.keys), 'acks': [(code, text) for code, text in plan.needs], 'word': CONFIRM_WORD}
    context.update(extra)
    return context


@master_required
@require_POST
def delete_preview_view(request):
    keys = _selection(request)
    if not keys:
        messages.error(request, 'Nothing was selected.')
        return redirect('storage_files')
    return render(request, 'master/storage/confirm.html', _plan_context(request, storage.plan_delete(keys)))


@master_required
@require_POST
def delete_confirm_view(request):
    keys = _selection(request)
    acks = request.POST.getlist('ack')
    if request.POST.get('confirm_text', '').strip() != CONFIRM_WORD:
        plan = storage.plan_delete(keys)
        storage._audit(request.user, storage.AUDIT_DELETE, 'refused', count=0, size=0,
                       ids=[r.key for r in plan.rows], paths=[], note='The word DELETE was not typed.',
                       request=request)
        messages.error(request, 'Type DELETE to confirm. Nothing was deleted.')
        return render(request, 'master/storage/confirm.html', _plan_context(request, plan, acked=acks))
    result = storage.delete_media(keys, request.user, acks, request=request)
    if result.refused:
        messages.error(request, f'Nothing was deleted. {result.reason}')
        return render(request, 'master/storage/confirm.html',
                      _plan_context(request, result.plan, acked=acks))
    messages.success(request, f'Deleted {result.deleted} files, freed {_mb(result.bytes)} MB.'
                     + (f' {result.already_gone} were already gone.' if result.already_gone else ''))
    if result.disk_failures:
        messages.warning(request, 'Row removed, file removal failed for: ' + '; '.join(result.disk_failures[:10])
                         + '. They will show up in the next orphan scan.')
    return redirect('storage_files')


@master_required
def orphans_view(request):
    if request.method == 'POST':
        if request.POST.get('confirm_text', '').strip() != CONFIRM_WORD:
            messages.error(request, 'Type DELETE to confirm. Nothing was deleted.')
            return redirect('storage_orphans')
        if request.POST.get('all') == '1':
            keys = [orphan.key for orphan in storage.scan_orphan_files()]
        else:
            keys = request.POST.getlist('selected')
        if not keys:
            messages.error(request, 'Nothing was selected.')
            return redirect('storage_orphans')
        done = storage.delete_orphan_files(keys, request.user, request=request)
        messages.success(request, f'Deleted {done["deleted"]} files, freed {_mb(done["bytes"])} MB.')
        if done['skipped']:
            messages.warning(request, f'{len(done["skipped"])} were skipped: no longer orphans, or outside the folders.')
        if done['failures']:
            messages.warning(request, 'Could not remove: ' + '; '.join(done['failures'][:10]))
        return redirect('storage_orphans')
    orphans = storage.scan_orphan_files()          # a fresh walk: this is the "scan" button's page
    storage.cache.delete(storage.OVERVIEW_CACHE_KEY)
    page, query = paginate(request, orphans, PER_PAGE)
    return render(request, 'master/storage/orphans.html', {
        'page_title': 'Orphan files', 'active_nav': 'storage', 'page_obj': page, 'query': query,
        'total': len(orphans), 'total_mb': _mb(sum(o.size for o in orphans)), 'word': CONFIRM_WORD})
