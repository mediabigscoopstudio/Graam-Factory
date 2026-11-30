"""The seller portal's access helpers. The middleware already limits the seller host to users with a seller profile;
these decorators repeat the check so no view relies on the middleware alone, and give each view its own seller."""
from functools import wraps

from django.core.exceptions import PermissionDenied

from accounts.permissions import SELLER, has_role


def seller_required(view):
    """403 unless the user is a signed-in seller. The view receives `request.seller`: their own profile only."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not has_role(request.user, SELLER):
            raise PermissionDenied
        request.seller = request.user.seller_profile
        return view(request, *args, **kwargs)

    return wrapped
