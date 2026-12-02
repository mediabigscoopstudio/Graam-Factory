"""Login throttling for the master dashboard.

Failures are counted per (client IP, email) pair in the cache. After
MAX_FAILURES within WINDOW_SECONDS, that pair is locked until the window ends.
A successful login clears the count. The IP is hashed before it is used in a
key, so the raw address is not kept in the cache either.
"""
import hashlib

from django.conf import settings
from django.core.cache import cache

MAX_FAILURES = 5
WINDOW_SECONDS = 15 * 60


def client_ip(request):
    return request.META.get('REMOTE_ADDR', '')


def _key(request, email, scope='master-login'):
    raw = f'{client_ip(request)}|{(email or "").strip().lower()}|{settings.SECRET_KEY}'
    return f'{scope}:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()


def is_locked(request, email, scope='master-login'):
    return (cache.get(_key(request, email, scope)) or 0) >= MAX_FAILURES


def record_failure(request, email, scope='master-login'):
    key = _key(request, email, scope)
    cache.add(key, 0, WINDOW_SECONDS)
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, WINDOW_SECONDS)


def clear_failures(request, email, scope='master-login'):
    cache.delete(_key(request, email, scope))
