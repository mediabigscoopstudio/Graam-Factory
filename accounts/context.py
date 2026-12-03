from .models import Notification


def notifications(request):
    """How many unread notices the signed-in person has (the number on the bell)."""
    host = getattr(request, 'host', None)
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated or getattr(host, 'name', '') != 'seller':
        return {}
    return {'unread_notifications': Notification.objects.filter(user=user, read_at__isnull=True).count()}
