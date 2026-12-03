"""One place to tell a seller something: a notice under the bell, and an email with a link back to the dashboard."""
from django.core.mail import send_mail
from django.db import transaction

from .models import Notification


def notify(user, title, body='', *, link_name='dashboard', email=True):
    """Add a bell notice for `user` and email the same message after the surrounding transaction commits."""
    Notification.objects.create(user=user, title=title, body=body)
    if not email or not user.email:
        return
    from .seller_auth import absolute_url
    message = (f'Hello {user.first_name or "there"},\n\n{title}.\n\n' + (f'{body}\n\n' if body else '')
               + f'Open your dashboard: {absolute_url(link_name)}\n')
    transaction.on_commit(lambda: send_mail(f'Graam Factory: {title}', message, None, [user.email]))
