"""Master "Storage & cleanup": see every uploaded media file with context, and delete files safely.

Media files only. Nothing here deletes a product, order, payment, ledger row or seller.

File fields this module knows about (the source of truth, see FILE_SOURCES):
- catalogue.ProductImage.file   -> MEDIA_ROOT          (hangs off a product, which hangs off a seller)
- seller.SellerDocument.file    -> PRIVATE_MEDIA_ROOT  (hangs off a seller; KYC, never served publicly)

A file is named by a key, "<prefix>:<pk>" (pi = product image, kd = KYC document). Orphans (files on disk with no
database row) are named "<root>:<relative path>", root being "media" or "private".

Cost: walking the disk is the only expensive step, so it is done once and cached (DISK_CACHE_SECONDS). The table
re-stats only the page it is showing. Everything that deletes re-checks the plan itself and never trusts a preview.
"""
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from accounts import seller_states as states
from audit.services import log_event
from catalogue import constants as c
from catalogue.models import ProductImage
from orders.models import OrderItem
from seller.models import SellerDocument

logger = logging.getLogger(__name__)

DISK_CACHE_KEY = 'master-storage-disk-index'
OVERVIEW_CACHE_KEY = 'master-storage-overview'
DISK_CACHE_SECONDS = 300

PRODUCT_IMAGE = 'product_image'
KYC_DOCUMENT = 'kyc_document'
OTHER = 'other'
KIND_LABELS = {PRODUCT_IMAGE: 'Product photos', KYC_DOCUMENT: 'KYC documents', OTHER: 'Other (orphan files)'}

MEDIA, PRIVATE = 'media', 'private'
PREFIX_IMAGE, PREFIX_DOCUMENT = 'pi', 'kd'

# Tags (shown as badges)
ORPHAN_DB = 'ORPHAN_DB'
ONLY_PHOTO_OF_LIVE = 'ONLY_PHOTO_OF_LIVE'
ON_LIVE = 'ON_LIVE'
ON_INACTIVE = 'ON_INACTIVE'
HAS_ORDERS = 'HAS_ORDERS'
SELLER_SUSPENDED = 'SELLER_SUSPENDED'
SELLER_REJECTED = 'SELLER_REJECTED'
KYC = 'KYC'
TAG_LABELS = {
    ORPHAN_DB: 'File missing on disk',
    ONLY_PHOTO_OF_LIVE: 'Only photo of a live product',
    ON_LIVE: 'Live product',
    ON_INACTIVE: 'Not live',
    HAS_ORDERS: 'Has orders',
    SELLER_SUSPENDED: 'Seller suspended',
    SELLER_REJECTED: 'Seller rejected',
    KYC: 'KYC document',
}
INACTIVE_STATUSES = {c.PRODUCT_DRAFT, c.PRODUCT_NEEDS_CHANGES, c.PRODUCT_REJECTED, c.PRODUCT_PAUSED}

# Extra tick-boxes. The master must tick each one that applies before the delete runs.
ACK_HAS_ORDERS = 'HAS_ORDERS'
ACK_KYC = 'KYC'
ACK_KYC_ACTIVE_SELLER = 'KYC_ACTIVE_SELLER'
ACK_LABELS = {
    ACK_HAS_ORDERS: 'I understand some of these photos belong to products that have been ordered.',
    ACK_KYC: 'I understand KYC documents are deleted for good and the seller may have to upload them again.',
    ACK_KYC_ACTIVE_SELLER: 'I understand some of these documents belong to sellers who are approved or under review.',
}

AUDIT_DELETE = 'MASTER_STORAGE_DELETE'
AUDIT_ORPHAN_DELETE = 'MASTER_STORAGE_ORPHAN_DELETE'
MAX_AUDIT_PATHS = 200


# --- roots and paths ---------------------------------------------------------------------------------------

def roots():
    """{'media': absolute root, 'private': absolute root}. Read on each call so tests can point them elsewhere."""
    return {MEDIA: os.path.abspath(str(settings.MEDIA_ROOT)), PRIVATE: os.path.abspath(str(settings.PRIVATE_MEDIA_ROOT))}


def _stat(path):
    """The one place a file is stat'ed on behalf of a page. Tests count calls to this."""
    try:
        return os.stat(path, follow_symlinks=False)
    except OSError:
        return None


def safe_path(root_key, name):
    """The absolute path of `name` under that root, or None when it is not a plain file path inside the root.

    None for: empty names, names that climb out of the root, and names whose directory or file is a symlink that
    leaves the root. A symlink as the file itself is refused too, because deleting would be ambiguous.
    """
    base = roots().get(root_key)
    if not base or not name or '\x00' in name:
        return None
    full = os.path.normpath(os.path.join(base, name))
    if os.path.commonpath([base, full]) != base or full == base:
        return None
    real_base = os.path.realpath(base)
    real_parent = os.path.realpath(os.path.dirname(full))
    if os.path.commonpath([real_base, real_parent]) != real_base:
        return None
    if os.path.islink(full):
        return None
    return full


# --- disk index (cached) -----------------------------------------------------------------------------------

def _walk(root_key, base):
    """Yield (relative path, size, mtime) for every regular, non-dot file under `base`. Never follows symlinks."""
    stack = [base]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            if entry.name.startswith('.'):
                continue
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    yield os.path.relpath(entry.path, base), info.st_size, info.st_mtime
            except OSError:
                continue


def disk_index(refresh=False):
    """{(root_key, relative path): (size, mtime)} for every file on disk. Cached; one walk serves many screens."""
    if not refresh:
        cached = cache.get(DISK_CACHE_KEY)
        if cached is not None:
            return cached
    index = {}
    for key, base in roots().items():
        if os.path.isdir(base):
            for rel, size, mtime in _walk(key, base):
                index[(key, rel)] = (size, mtime)
    cache.set(DISK_CACHE_KEY, index, DISK_CACHE_SECONDS)
    return index


def forget_disk():
    cache.delete_many([DISK_CACHE_KEY, OVERVIEW_CACHE_KEY])


# --- rows --------------------------------------------------------------------------------------------------

@dataclass
class MediaRow:
    key: str
    kind: str
    model: str
    pk: int
    root: str
    name: str                      # path relative to its root
    size: int | None = None
    missing_on_disk: bool = False
    uploaded_at: datetime | None = None
    seller: object = None
    product: object = None
    product_status: str = ''
    is_primary: bool = False
    original_filename: str = ''
    document_status: str = ''
    document_type: str = ''
    tags: list = field(default_factory=list)

    @property
    def file_name(self):
        return self.original_filename or os.path.basename(self.name)

    @property
    def is_image(self):
        return self.kind == PRODUCT_IMAGE

    @property
    def tag_labels(self):
        return [(tag, TAG_LABELS[tag]) for tag in self.tags]

    @property
    def seller_name(self):
        seller = self.seller
        return (seller.business_name or seller.user.email) if seller else ''


def _context(rows):
    """Fill the tags of product-image and document rows using three bulk queries, not one per row."""
    product_ids = {row.product.pk for row in rows if row.product}
    ordered = set(OrderItem.objects.filter(variant__product_id__in=product_ids)
                  .values_list('variant__product_id', flat=True).distinct()) if product_ids else set()
    image_counts = {}
    for pid in product_ids:
        image_counts[pid] = 0
    for pid in ProductImage.objects.filter(product_id__in=product_ids).values_list('product_id', flat=True):
        image_counts[pid] += 1
    for row in rows:
        if row.missing_on_disk:
            row.tags.append(ORPHAN_DB)
        if row.kind == KYC_DOCUMENT:
            row.tags.append(KYC)
        if row.product:
            if row.product_status == c.PRODUCT_LIVE:
                row.tags.append(ON_LIVE)
                if image_counts.get(row.product.pk) == 1:
                    row.tags.append(ONLY_PHOTO_OF_LIVE)
            elif row.product_status in INACTIVE_STATUSES:
                row.tags.append(ON_INACTIVE)
            if row.product.pk in ordered:
                row.tags.append(HAS_ORDERS)
        status = getattr(row.seller, 'approval_status', '')
        if status == states.SUSPENDED:
            row.tags.append(SELLER_SUSPENDED)
        elif status == states.REJECTED:
            row.tags.append(SELLER_REJECTED)


def iter_media_files(index=None, *, with_context=True):
    """Every database row that holds a file, as MediaRow. Sizes come from the cached disk index, not from stat()."""
    index = disk_index() if index is None else index
    rows = []
    for image in ProductImage.objects.select_related('product', 'product__seller', 'product__seller__user'):
        name = image.file.name or ''
        found = index.get((MEDIA, os.path.normpath(name))) if name else None
        rows.append(MediaRow(
            key=f'{PREFIX_IMAGE}:{image.pk}', kind=PRODUCT_IMAGE, model='catalogue.productimage', pk=image.pk,
            root=MEDIA, name=name, size=found[0] if found else None, missing_on_disk=found is None,
            uploaded_at=(datetime.fromtimestamp(found[1], dt_timezone.utc) if found else image.product.created_at),
            seller=image.product.seller, product=image.product, product_status=image.product.status,
            is_primary=image.is_primary))
    for doc in SellerDocument.objects.select_related('seller', 'seller__user', 'document_type'):
        name = doc.file.name or ''
        found = index.get((PRIVATE, os.path.normpath(name))) if name else None
        rows.append(MediaRow(
            key=f'{PREFIX_DOCUMENT}:{doc.pk}', kind=KYC_DOCUMENT, model='seller.sellerdocument', pk=doc.pk,
            root=PRIVATE, name=name, size=found[0] if found else None, missing_on_disk=found is None,
            uploaded_at=doc.uploaded_at, seller=doc.seller, original_filename=doc.original_filename,
            document_status=doc.status, document_type=doc.document_type.code))
    if with_context:
        _context(rows)
    return rows


def restat(rows):
    """Fresh size and missing flag for exactly these rows (the visible page). One stat per row, no more."""
    for row in rows:
        path = safe_path(row.root, row.name)
        info = _stat(path) if path else None
        row.missing_on_disk = info is None
        row.size = info.st_size if info else None
        if info and row.kind == PRODUCT_IMAGE:
            row.uploaded_at = datetime.fromtimestamp(info.st_mtime, dt_timezone.utc)
        if row.missing_on_disk and ORPHAN_DB not in row.tags:
            row.tags.insert(0, ORPHAN_DB)
        if not row.missing_on_disk and ORPHAN_DB in row.tags:
            row.tags.remove(ORPHAN_DB)
    return rows


# --- orphans (files on disk that no row refers to) ---------------------------------------------------------

@dataclass
class OrphanFile:
    root: str
    name: str
    size: int
    mtime: datetime

    @property
    def key(self):
        return f'{self.root}:{self.name}'


def _referenced():
    referenced = set()
    for name in ProductImage.objects.exclude(file='').values_list('file', flat=True):
        referenced.add((MEDIA, os.path.normpath(name)))
    for name in SellerDocument.objects.exclude(file='').values_list('file', flat=True):
        referenced.add((PRIVATE, os.path.normpath(name)))
    return referenced


def scan_orphan_files(index=None):
    """Files under the two roots that no database row refers to, largest first."""
    index = disk_index(refresh=True) if index is None else index
    referenced = _referenced()
    found = [OrphanFile(root, rel, size, datetime.fromtimestamp(mtime, dt_timezone.utc))
             for (root, rel), (size, mtime) in index.items() if (root, rel) not in referenced]
    found.sort(key=lambda orphan: (-orphan.size, orphan.key))
    return found


# --- overview ----------------------------------------------------------------------------------------------

def overview():
    """Totals per kind, plus the orphan count. Cached together with the disk index."""
    cached = cache.get(OVERVIEW_CACHE_KEY)
    if cached is not None:
        return cached
    index = disk_index()
    totals = {kind: {'label': label, 'count': 0, 'bytes': 0, 'missing': 0} for kind, label in KIND_LABELS.items()}
    for row in iter_media_files(index, with_context=False):
        bucket = totals[row.kind]
        bucket['count'] += 1
        bucket['bytes'] += row.size or 0
        bucket['missing'] += 1 if row.missing_on_disk else 0
    orphans = scan_orphan_files(index)
    totals[OTHER]['count'] = len(orphans)
    totals[OTHER]['bytes'] = sum(orphan.size for orphan in orphans)
    result = {'kinds': list(totals.items()), 'orphan_count': len(orphans),
              'total_bytes': sum(bucket['bytes'] for bucket in totals.values()),
              'total_files': len(index), 'computed_at': timezone.now()}
    cache.set(OVERVIEW_CACHE_KEY, result, DISK_CACHE_SECONDS)
    return result


# --- planning a delete -------------------------------------------------------------------------------------

@dataclass
class Plan:
    rows: list = field(default_factory=list)          # MediaRow that would be deleted
    already_gone: int = 0                             # keys whose row no longer exists (idempotent)
    unknown: list = field(default_factory=list)       # malformed keys
    bytes: int = 0
    blocks: list = field(default_factory=list)        # [(code, message)]; cannot be overridden
    needs: list = field(default_factory=list)         # [(ack code, message)]; each needs its tick-box
    keys: list = field(default_factory=list)

    @property
    def count(self):
        return len(self.rows)

    @property
    def blocked(self):
        return bool(self.blocks)

    @property
    def needed_acks(self):
        return [code for code, _ in self.needs]

    def missing_acks(self, confirmed):
        return [code for code in self.needed_acks if code not in set(confirmed or ())]


def parse_key(key):
    prefix, _, rest = str(key).partition(':')
    if prefix in (PREFIX_IMAGE, PREFIX_DOCUMENT) and rest.isdigit():
        return prefix, int(rest)
    return None


def plan_delete(selection):
    """A dry run: what would be deleted, how many bytes, and what stands in the way. No side effects."""
    plan = Plan()
    keys, seen = [], set()
    for key in selection or ():
        if key in seen:
            continue
        seen.add(key)
        if parse_key(key) is None:
            plan.unknown.append(key)
        else:
            keys.append(key)
    plan.keys = keys
    image_ids = [parse_key(k)[1] for k in keys if parse_key(k)[0] == PREFIX_IMAGE]
    doc_ids = [parse_key(k)[1] for k in keys if parse_key(k)[0] == PREFIX_DOCUMENT]
    rows = _rows_for(image_ids, doc_ids)
    restat(rows)
    plan.already_gone = len(keys) - len(rows)
    plan.rows = rows
    plan.bytes = sum(row.size or 0 for row in rows)

    outside = [row for row in rows if safe_path(row.root, row.name) is None]
    for row in outside:
        plan.blocks.append(('OUTSIDE_ROOTS', f'{row.key} points outside the storage folders and will not be touched.'))

    # A live product must keep at least one photo.
    by_product = {}
    for row in rows:
        if row.kind == PRODUCT_IMAGE and row.product_status == c.PRODUCT_LIVE:
            by_product.setdefault(row.product.pk, []).append(row)
    if by_product:
        totals = {}
        for pid in by_product:
            totals[pid] = ProductImage.objects.filter(product_id=pid).count()
        for pid, chosen in by_product.items():
            if len(chosen) >= totals[pid]:
                plan.blocks.append(('ONLY_PHOTO_OF_LIVE',
                                    f'"{chosen[0].product.title}" is live and this would remove all of its photos. '
                                    'Keep at least one.'))

    ordered_titles = sorted({row.product.title for row in rows if HAS_ORDERS in row.tags})
    if ordered_titles:
        plan.needs.append((ACK_HAS_ORDERS, ACK_LABELS[ACK_HAS_ORDERS] + ' (' + ', '.join(ordered_titles[:5]) + ')'))
    kyc_rows = [row for row in rows if row.kind == KYC_DOCUMENT]
    if kyc_rows:
        plan.needs.append((ACK_KYC, ACK_LABELS[ACK_KYC]))
        active = [row for row in kyc_rows
                  if getattr(row.seller, 'approval_status', '') in (states.APPROVED, states.UNDER_REVIEW)]
        if active:
            plan.needs.append((ACK_KYC_ACTIVE_SELLER, ACK_LABELS[ACK_KYC_ACTIVE_SELLER]))
    return plan


def _rows_for(image_ids, doc_ids):
    """Rows (with tags) for exactly these ids, using the same builders as the table."""
    rows = []
    if image_ids:
        for image in ProductImage.objects.filter(pk__in=image_ids).select_related(
                'product', 'product__seller', 'product__seller__user'):
            rows.append(MediaRow(
                key=f'{PREFIX_IMAGE}:{image.pk}', kind=PRODUCT_IMAGE, model='catalogue.productimage', pk=image.pk,
                root=MEDIA, name=image.file.name or '', seller=image.product.seller, product=image.product,
                product_status=image.product.status, is_primary=image.is_primary,
                uploaded_at=image.product.created_at))
    if doc_ids:
        for doc in SellerDocument.objects.filter(pk__in=doc_ids).select_related(
                'seller', 'seller__user', 'document_type'):
            rows.append(MediaRow(
                key=f'{PREFIX_DOCUMENT}:{doc.pk}', kind=KYC_DOCUMENT, model='seller.sellerdocument', pk=doc.pk,
                root=PRIVATE, name=doc.file.name or '', seller=doc.seller, uploaded_at=doc.uploaded_at,
                original_filename=doc.original_filename, document_status=doc.status,
                document_type=doc.document_type.code))
    _context(rows)
    order = {key: i for i, key in enumerate([f'{PREFIX_IMAGE}:{i}' for i in image_ids] +
                                            [f'{PREFIX_DOCUMENT}:{i}' for i in doc_ids])}
    rows.sort(key=lambda row: order.get(row.key, 0))
    return rows


# --- deleting ----------------------------------------------------------------------------------------------

@dataclass
class DeleteResult:
    refused: bool = False
    reason: str = ''
    deleted: int = 0
    bytes: int = 0
    already_gone: int = 0
    disk_failures: list = field(default_factory=list)     # paths whose row went but whose file would not
    plan: Plan | None = None


def _remove_file(path):
    """Remove one file. A file that is already gone is fine. Returns None or the error text."""
    try:
        os.remove(path)
    except FileNotFoundError:
        return None
    except OSError as error:
        return str(error) or error.__class__.__name__
    return None


def _audit(actor, action, outcome, *, count, size, ids, paths, note='', request=None, failures=()):
    log_event(
        actor=actor, action=action, app_label='master', model='storage', object_id='media',
        after={'outcome': outcome, 'count': count, 'bytes': size, 'ids': list(ids)[:5000],
               'paths': list(paths)[:MAX_AUDIT_PATHS], 'paths_truncated': len(paths) > MAX_AUDIT_PATHS,
               'disk_failures': list(failures)[:MAX_AUDIT_PATHS]},
        note=note[:500], request=request)


def delete_media(selection, acting_user, confirmed_warnings=(), request=None):
    """Delete the selected files. Re-plans first; refuses (and audits the refusal) on a block or a missing tick-box.

    The rows go in one transaction and the primary photo is promoted if it was removed. The files leave the disk
    only after that transaction commits, and a disk error is reported, not raised.
    """
    plan = plan_delete(selection)
    result = DeleteResult(plan=plan, already_gone=plan.already_gone)
    ids = [row.key for row in plan.rows]
    paths = [f'{row.root}:{row.name}' for row in plan.rows]

    refusal = ''
    if plan.blocked:
        refusal = plan.blocks[0][1]
    elif plan.missing_acks(confirmed_warnings):
        refusal = 'A required confirmation box was not ticked.'
    if refusal:
        result.refused, result.reason = True, refusal
        _audit(acting_user, AUDIT_DELETE, 'refused', count=0, size=0, ids=ids, paths=paths, note=refusal,
               request=request)
        return result

    failures = []
    removed_bytes = {row.key: row.size or 0 for row in plan.rows}
    to_remove = [(row.key, safe_path(row.root, row.name)) for row in plan.rows]

    def remove_files():
        for key, path in to_remove:
            error = _remove_file(path) if path else None
            if error:
                logger.warning('storage cleanup: row removed but file would not go: %s (%s)', path, error)
                failures.append(f'{key}: {error}')
        forget_disk()

    with transaction.atomic():
        touched = set()
        for row_key in ids:
            prefix, pk = parse_key(row_key)
            model = ProductImage if prefix == PREFIX_IMAGE else SellerDocument
            instance = model.objects.filter(pk=pk).first()
            if instance is None:
                result.already_gone += 1
                continue
            instance._file_removal_handled = True        # this function removes the file itself, after commit
            if prefix == PREFIX_IMAGE:
                touched.add(instance.product_id)
            instance.delete()
            result.deleted += 1
            result.bytes += removed_bytes[row_key]
        for product_id in touched:
            if not ProductImage.objects.filter(product_id=product_id, is_primary=True).exists():
                first = ProductImage.objects.filter(product_id=product_id).order_by('sort_order', 'pk').first()
                if first:
                    ProductImage.objects.filter(pk=first.pk).update(is_primary=True)
        transaction.on_commit(remove_files)
        _audit(acting_user, AUDIT_DELETE, 'ok', count=result.deleted, size=result.bytes, ids=ids, paths=paths,
               request=request)

    result.disk_failures = failures        # filled in by remove_files, which runs at commit
    return result


def delete_orphan_files(keys, acting_user, request=None):
    """Delete disk-only orphans. Each path is re-validated: inside a root, a plain file, and still unreferenced."""
    referenced = _referenced()
    deleted, size, skipped, failures, done = 0, 0, [], [], []
    for key in dict.fromkeys(keys or ()):
        root, _, name = str(key).partition(':')
        path = safe_path(root, name)
        if path is None or (root, os.path.normpath(name)) in referenced or not os.path.isfile(path):
            skipped.append(key)
            continue
        info = _stat(path)
        error = _remove_file(path)
        if error:
            failures.append(f'{key}: {error}')
            logger.warning('storage cleanup: orphan would not go: %s (%s)', path, error)
            continue
        deleted += 1
        size += info.st_size if info else 0
        done.append(key)
    forget_disk()
    _audit(acting_user, AUDIT_ORPHAN_DELETE, 'ok' if deleted or not skipped else 'refused', count=deleted, size=size,
           ids=done, paths=done, note=f'{len(skipped)} skipped' if skipped else '', request=request,
           failures=failures)
    return {'deleted': deleted, 'bytes': size, 'skipped': skipped, 'failures': failures}


# --- table filters -----------------------------------------------------------------------------------------

def filter_rows(rows, params):
    """Apply the table's filters, search and sort. `params` is a dict of already-cleaned values."""
    kind = params.get('kind')
    seller = params.get('seller')
    status = params.get('product_status')
    min_size = params.get('min_size_mb')
    older = params.get('older_than_days')
    query = (params.get('q') or '').strip().lower()
    result = []
    cutoff = timezone.now() - timedelta(days=older) if older else None
    for row in rows:
        if kind and row.kind != kind:
            continue
        if seller and (not row.seller or row.seller.pk != seller):
            continue
        if status and row.product_status != status:
            continue
        if min_size and (row.size or 0) < int(min_size * 1024 * 1024):
            continue
        if cutoff and (not row.uploaded_at or row.uploaded_at > cutoff):
            continue
        if params.get('orphans_only') and not row.missing_on_disk:
            continue
        if params.get('inactive_photos') and not (row.kind == PRODUCT_IMAGE and row.product_status != c.PRODUCT_LIVE):
            continue
        if query:
            haystack = ' '.join([row.file_name, row.name, row.product.title if row.product else '',
                                 row.seller_name, row.seller.user.email if row.seller else '']).lower()
            if query not in haystack:
                continue
        result.append(row)
    sort = params.get('sort') or 'size'
    if sort == 'date':
        result.sort(key=lambda r: r.uploaded_at or timezone.now(), reverse=True)
    elif sort == 'seller':
        result.sort(key=lambda r: (r.seller_name.lower(), -(r.size or 0)))
    else:
        result.sort(key=lambda r: (-(r.size or 0), r.key))
    return result
