import os
import shutil
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings


class PrivateMediaMixin:
    """Points PRIVATE_MEDIA_ROOT and MEDIA_ROOT at temporary directories for one test."""

    def setUp(self):
        super().setUp()
        self.tmp_root = tempfile.mkdtemp(prefix='gf-test-')
        self.private_root = os.path.join(self.tmp_root, 'private')
        self.public_root = os.path.join(self.tmp_root, 'public')
        override = override_settings(PRIVATE_MEDIA_ROOT=self.private_root, MEDIA_ROOT=self.public_root)
        override.enable()
        self.addCleanup(override.disable)
        self.addCleanup(shutil.rmtree, self.tmp_root, True)


PDF_BYTES = b'%PDF-1.4\n%test document\n'
PNG_BYTES = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
JPEG_BYTES = b'\xff\xd8\xff\xe0' + b'\x00' * 32


def pdf_upload(name='kyc.pdf', payload=PDF_BYTES):
    return SimpleUploadedFile(name, payload, content_type='application/pdf')


def png_upload(name='scan.png', payload=PNG_BYTES):
    return SimpleUploadedFile(name, payload, content_type='image/png')
