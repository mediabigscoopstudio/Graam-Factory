from django.conf import settings
from django.http import HttpResponseForbidden
from django.shortcuts import redirect
from django.template import loader
from django_hosts.resolvers import reverse

from .permissions import SELLER, SUPPORT_AGENT, SUPPORT_MANAGER, has_role, is_master_session, is_master_user

# Roles allowed on each staff/seller-only host. 'www' is the public
# marketplace and isn't gated here; 'payments' is out of scope for Phase 1.
# 'master' is not role-based: it is superuser-only (see accounts.permissions.is_master_user).
PORTAL_ROLES = {
    'seller': (SELLER,),
    'support': (SUPPORT_AGENT, SUPPORT_MANAGER),
}

# Path prefixes reachable without holding the portal's role (login, logout,
# the safe unauthorized page, Django admin's own auth, and static assets).
# '/' itself is public too — it just redirects anonymous visitors to login.
PUBLIC_PATHS = {'/'}
PUBLIC_PREFIXES = ('/login/', '/signup/', '/logout/', '/unauthorized/', '/admin/', '/static/', '/media/')


class PortalAccessMiddleware:
    """Backend enforcement of domain-aware access: a user without the right
    role for a portal host can never reach it, no matter the URL."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        host_name = getattr(request, 'host', None) and request.host.name
        is_public = request.path in PUBLIC_PATHS or any(
            request.path.startswith(p) for p in PUBLIC_PREFIXES
        )
        if not is_public:
            if host_name == 'master':
                if not is_master_session(request):
                    # Anonymous visitors, and superusers who did not sign in with the master
                    # password form, go to the master login. Other signed-in users get 403.
                    if not request.user.is_authenticated or is_master_user(request.user):
                        return redirect(reverse('login', host='master'))
                    return self._forbidden(request)
            else:
                required_roles = PORTAL_ROLES.get(host_name)
                if required_roles and not has_role(request.user, *required_roles):
                    return self._forbidden(request)
        return self.get_response(request)

    def _forbidden(self, request):
        template = loader.get_template('403.html')
        return HttpResponseForbidden(template.render({}, request))


MASTER_SESSION_COOKIE = 'gf_master_sessionid'


class MasterSessionCookieMiddleware:
    """Gives the master dashboard its own login cookie, so it never shares a session with the seller or customer sites.

    The normal session cookie is shared by every subdomain, which means one browser holds one login at a time: signing
    in as a seller on seller.* would end the master login on master.*, and the master (a superuser, not a seller) opening
    a seller link would be turned away. On the master host this renames the cookie on the way in and again on the way
    out, and keeps it to that one host. It must sit after HostsRequestMiddleware and before SessionMiddleware.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        host = getattr(request, 'host', None)
        if not (host and host.name == 'master'):
            return self.get_response(request)
        name = settings.SESSION_COOKIE_NAME
        request.COOKIES.pop(name, None)                  # the shared cookie is never read on the master host
        if MASTER_SESSION_COOKIE in request.COOKIES:
            request.COOKIES[name] = request.COOKIES[MASTER_SESSION_COOKIE]
        response = self.get_response(request)
        if name in response.cookies:
            morsel = response.cookies.pop(name)
            response.cookies[MASTER_SESSION_COOKIE] = morsel.value
            renamed = response.cookies[MASTER_SESSION_COOKIE]
            for key, value in morsel.items():
                renamed[key] = value
            renamed['domain'] = ''                       # this host only
        return response
