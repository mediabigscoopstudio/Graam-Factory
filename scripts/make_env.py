#!/usr/bin/env python3
"""Make .env complete and correct for this server. Safe to run again.

    python scripts/make_env.py --domain graamfactory.com   # the VPS (production)
    python scripts/make_env.py --local                      # your laptop (localhost)
    python scripts/make_env.py --domain X --file /tmp/test.env   # try it on a copy first

Every run:
  1. Backs up the current file to <file>.bak-<time>.
  2. Adds every key from .env.example that is missing (with the template's value).
  3. Keeps every value you already set (SMTP, Google secret, Razorpay, database) and never prints one.
  4. Removes duplicate lines. Only the last value of a name counts, as Django reads it, so the file ends up with one line per name.
  5. Sets the host and security switches for the chosen mode. A missing or development SECRET_KEY is replaced with a new random one.
  6. Lists the names that are still empty, so you know what to type in. It never prints values.
"""
import argparse
import os
import secrets
import shutil
import stat
import sys
import time
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
DEV_KEY_PREFIX = 'django-insecure-'

# Filled from the mode. Anything not listed here is left as the person set it.
REQUIRED_FOR_PRODUCTION = [
    'DJANGO_SECRET_KEY', 'DJANGO_DB_NAME', 'DJANGO_DB_USER', 'DJANGO_DB_PASSWORD', 'DJANGO_DB_HOST', 'DJANGO_DB_PORT',
    'GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET',
    'DJANGO_EMAIL_HOST', 'DJANGO_EMAIL_HOST_USER', 'DJANGO_EMAIL_HOST_PASSWORD',
    'RAZORPAY_KEY_ID', 'RAZORPAY_KEY_SECRET', 'RAZORPAY_WEBHOOK_SECRET',
]


def production(domain):
    return {
        'DJANGO_DEBUG': 'False',
        'DJANGO_ALLOWED_HOSTS': f'.{domain}',
        'DJANGO_PARENT_HOST': domain,
        'DJANGO_SESSION_COOKIE_DOMAIN': f'.{domain}',
        'DJANGO_CSRF_TRUSTED_ORIGINS': ','.join(f'https://{h}.{domain}' for h in
                                                ('www', 'seller', 'master', 'support', 'payments')),
        'DJANGO_BEHIND_PROXY': 'true',
        'DJANGO_URL_SCHEME': 'https',
        'GOOGLE_OAUTH_REDIRECT_URI': f'https://www.{domain}/accounts/google/callback/',
    }


def local():
    return {
        'DJANGO_DEBUG': 'True',
        'DJANGO_ALLOWED_HOSTS': 'localhost,127.0.0.1,.localhost',
        'DJANGO_PARENT_HOST': 'localhost:8000',
        'DJANGO_SESSION_COOKIE_DOMAIN': '',
        'DJANGO_CSRF_TRUSTED_ORIGINS': '',
        'DJANGO_BEHIND_PROXY': 'false',
        'DJANGO_URL_SCHEME': 'http',
        'GOOGLE_OAUTH_REDIRECT_URI': 'http://localhost:8000/accounts/google/callback/',
    }


def template_defaults():
    """Every key in .env.example, in order, with its example value."""
    example = ROOT / '.env.example'
    if not example.exists():
        sys.exit('.env.example not found next to this script. Run git pull first.')
    return list(dotenv_values(example).items())


def fresh_secret():
    return secrets.token_urlsafe(60)


def render(values):
    lines = []
    for key, value in values.items():
        value = '' if value is None else str(value)
        if any(c in value for c in ' #"\'') and value:
            value = '"' + value.replace('"', '\\"') + '"'
        lines.append(f'{key}={value}')
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--domain', help='production: the bare domain, for example graamfactory.com')
    mode.add_argument('--local', action='store_true', help='development on this machine')
    parser.add_argument('--file', default=str(ROOT / '.env'), help='the file to fix (default: .env)')
    args = parser.parse_args()

    target = Path(args.file)
    current = dotenv_values(target) if target.exists() else {}   # last value of a name wins, same as Django
    if target.exists():
        backup = target.with_name(f'{target.name}.bak-{time.strftime("%Y%m%d-%H%M%S")}')
        shutil.copy2(target, backup)
        print(f'Backed up the old file to {backup.name}')

    forced = production(args.domain) if args.domain else local()
    merged = {}
    for key, example_value in template_defaults():
        merged[key] = current.get(key) if current.get(key) not in (None, '') else example_value
    for key, value in current.items():                      # keep anything extra the person added
        merged.setdefault(key, value)

    changed = []
    for key, value in forced.items():
        if merged.get(key) != value:
            changed.append(key)
        merged[key] = value

    secret = merged.get('DJANGO_SECRET_KEY') or ''
    if not secret or secret.startswith(DEV_KEY_PREFIX):
        merged['DJANGO_SECRET_KEY'] = fresh_secret()
        changed.append('DJANGO_SECRET_KEY (new random value)')

    if args.domain:
        merged.setdefault('DJANGO_DEFAULT_FROM_EMAIL', f'Graam Factory <no-reply@{args.domain}>')
        if not merged.get('DJANGO_DEFAULT_FROM_EMAIL'):
            merged['DJANGO_DEFAULT_FROM_EMAIL'] = f'Graam Factory <no-reply@{args.domain}>'

    target.write_text(render(merged))
    os.chmod(target, stat.S_IRUSR | stat.S_IWUSR)           # readable by the owner only
    print(f'Wrote {target} (permissions: owner only)')

    print('\nSet by this run:' if changed else '\nNothing needed changing.')
    for name in changed:
        print(f'  - {name}')

    empty = [k for k in (REQUIRED_FOR_PRODUCTION if args.domain else ['DJANGO_SECRET_KEY'])
             if not merged.get(k)]
    if empty:
        print('\nStill empty. Fill these in (open the file with nano; values are never printed here):')
        for name in empty:
            print(f'  - {name}')
    else:
        print('\nEvery required name has a value.')
    print('\nNext: python manage.py migrate, then python manage.py check --deploy')


if __name__ == '__main__':
    main()
