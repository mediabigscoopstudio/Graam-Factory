import csv
from datetime import datetime

from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from audit.services import log_event

from . import selectors
from .access import master_required
from .forms import AuditFilterForm
from .pagination import paginate

AUDIT_PER_PAGE = 50
EXPORT_LIMIT = 5000


def _filters(request):
    form = AuditFilterForm(request.GET or None)
    return form, (dict(form.cleaned_data) if form.is_valid() else {})


@master_required
def audit_list_view(request):
    form, filters = _filters(request)
    rows, query = paginate(request, selectors.audit_list(filters), AUDIT_PER_PAGE)
    return render(request, 'master/audit/list.html', {
        'page_title': 'Audit log',
        'active_nav': 'audit',
        'form': form,
        'page_obj': rows,
        'query': query,
    })


@master_required
def audit_export_view(request):
    """CSV of the current filter, capped. The export itself is recorded in the audit log."""
    form, filters = _filters(request)
    rows = list(selectors.audit_list(filters)[:EXPORT_LIMIT])
    log_event(
        actor=request.user,
        action='MASTER_AUDIT_EXPORTED',
        app_label='audit',
        model='auditlog',
        object_id='export',
        note=f'rows={len(rows)} filter={request.GET.urlencode()}',
        request=request,
    )
    response = HttpResponse(content_type='text/csv; charset=utf-8')
    stamp = timezone.now().strftime('%Y%m%d-%H%M')
    response['Content-Disposition'] = f'attachment; filename="graam-audit-{stamp}.csv"'
    response['Cache-Control'] = 'private, no-store'
    writer = csv.writer(response)
    writer.writerow(['created_at', 'actor', 'action', 'object_app', 'object_model', 'object_id', 'note', 'before', 'after'])
    for row in rows:
        writer.writerow([
            row.created_at.isoformat(),
            row.actor.email if row.actor else '',
            row.action,
            row.target_app_label,
            row.target_model,
            row.target_id,
            row.note,
            row.before if row.before is not None else '',
            row.after if row.after is not None else '',
        ])
    return response
