from .models import Notification


def notifications(request):
    """How many unread notices the signed-in person has (the number on the bell)."""
    host = getattr(request, 'host', None)
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated or getattr(host, 'name', '') != 'seller':
        return {}
    context = {'unread_notifications': Notification.objects.filter(user=user, read_at__isnull=True).count()}
    seller = getattr(user, 'seller_profile', None) if user.is_seller else None
    # Until the team approves the account, the menu is faded and only the dashboard opens.
    context['seller_locked'] = seller is not None and seller.approval_status != 'APPROVED'
    return context
