"""Private storage for seller documents (PAN, bank proof, licences).

Seller documents must never live under MEDIA_ROOT, which is served publicly.
This storage has no URL. Files are served in Phase 2 through a permission-checked view.

The location is read from settings on each access, not captured at import
time, so tests can point it at a temporary directory.
"""
import os
import uuid

from django.conf import settings
from django.core.files.storage import FileSystemStorage

_EXTENSIONS = {
    'application/pdf': 'pdf',
    'image/jpeg': 'jpg',
    'image/png': 'png',
}


class PrivateFileStorage(FileSystemStorage):
    @property
    def base_location(self):
        return str(settings.PRIVATE_MEDIA_ROOT)

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    def url(self, name):
        raise NotImplementedError('Seller documents are private and have no public URL.')


def get_private_storage():
    return PrivateFileStorage()


def document_upload_path(instance, filename):
    """Path under PRIVATE_MEDIA_ROOT. The uploaded filename is never used."""
    extension = _EXTENSIONS.get(instance.content_type, 'bin')
    return f'sellers/{instance.seller_id}/{instance.document_type.code}/{uuid.uuid4().hex}.{extension}'
