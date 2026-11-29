"""Streams a seller's private document to a master user. There is no public or signed URL."""
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404

from audit.services import log_event
from seller.models import SellerDocument

from .access import master_required

EXTENSIONS = {'application/pdf': 'pdf', 'image/jpeg': 'jpg', 'image/png': 'png'}


@master_required
def document_file_view(request, pk):
    document = get_object_or_404(SellerDocument.objects.select_related('document_type'), pk=pk)
    try:
        handle = document.file.open('rb')
    except (FileNotFoundError, OSError):
        raise Http404('File not found.')

    log_event(
        actor=request.user,
        action='SELLER_DOCUMENT_VIEWED',
        app_label='seller',
        model='sellerdocument',
        object_id=document.pk,
        after={'document_type': document.document_type.code},
        request=request,
    )
    extension = EXTENSIONS.get(document.content_type, 'bin')
    # A generated name: the stored name and the seller's own filename are never shown.
    filename = f'GF-{document.document_type.code}-{document.pk}.{extension}'
    response = FileResponse(handle, content_type=document.content_type)
    response['Content-Disposition'] = f'inline; filename="{filename}"'
    response['Cache-Control'] = 'private, no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response
