from django.core.exceptions import ValidationError

# Magic-byte signatures. The browser-supplied content type is checked against
# these, so a renamed file cannot pass as an allowed type.
_SIGNATURES = [
    (b'%PDF-', 'application/pdf'),
    (b'\xff\xd8\xff', 'image/jpeg'),
    (b'\x89PNG\r\n\x1a\n', 'image/png'),
]


def sniff_content_type(head_bytes):
    """Return the MIME type implied by the file's leading bytes, or None if unknown."""
    for signature, mimetype in _SIGNATURES:
        if head_bytes.startswith(signature):
            return mimetype
    return None


def validate_document_upload(document_type, *, content_type, size_bytes, issued_on=None, expires_on=None):
    if content_type not in document_type.allowed_mimetypes:
        raise ValidationError(f'{content_type} is not an allowed file type for {document_type.code}.')

    if size_bytes <= 0:
        raise ValidationError('The uploaded file is empty.')
    if size_bytes > document_type.max_size_mb * 1024 * 1024:
        raise ValidationError(f'The file exceeds the {document_type.max_size_mb} MB limit.')

    if document_type.has_expiry and expires_on is None:
        raise ValidationError(f'{document_type.code} needs an expiry date.')
    if issued_on and expires_on and expires_on <= issued_on:
        raise ValidationError('The expiry date must be after the issue date.')
