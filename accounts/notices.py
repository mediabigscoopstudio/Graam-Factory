"""One place to tell a seller something: a notice under the bell, and a branded email with a link to the dashboard."""
from django.db import transaction

from .emailing import send_branded_email
from .models import Notification


def notify(user, title, body='', *, link_name='dashboard', email=True):
    """Add a bell notice for `user` and email the same message after the surrounding transaction commits."""
    Notification.objects.create(user=user, title=title, body=body)
    if not email or not user.email:
        return
    from .seller_auth import absolute_url
    link = absolute_url(link_name)
    address, first_name = user.email, user.first_name
    transaction.on_commit(lambda: send_branded_email(
        address, f'Graam Factory: {title}', name=first_name, heading=title, lines=[body] if body else [],
        button=('Open my dashboard', link), preheader=title))
