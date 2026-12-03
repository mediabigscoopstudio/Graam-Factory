"""Google OAuth 2.0 Authorization Code flow (hand-rolled: no allauth), so
that account creation/linking follows the exact Phase 1 spec rules.

Never log tokens or other sensitive identity fields from this module.
"""
import logging
import os
import secrets

from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from google_auth_oauthlib.flow import Flow

logger = logging.getLogger(__name__)

DEFAULT_SCOPES = ['openid', 'email', 'profile']


# Google answers with the long names for "email" and "profile". Asking with the short ones makes the library stop with
# "Scope has changed", so the short names are turned into the long ones before the request.
SCOPE_NAMES = {
    'email': 'https://www.googleapis.com/auth/userinfo.email',
    'profile': 'https://www.googleapis.com/auth/userinfo.profile',
}


def _scopes():
    raw = os.environ.get('GOOGLE_OAUTH_SCOPES')
    names = raw.split() if raw else DEFAULT_SCOPES
    return [SCOPE_NAMES.get(name, name) for name in names]


class GoogleOAuthError(Exception):
    pass


def _client_config():
    client_id = os.environ.get('GOOGLE_OAUTH_CLIENT_ID')
    client_secret = os.environ.get('GOOGLE_OAUTH_CLIENT_SECRET')
    redirect_uri = os.environ.get('GOOGLE_OAUTH_REDIRECT_URI')
    if not (client_id and client_secret and redirect_uri):
        raise GoogleOAuthError('Google OAuth is not configured.')
    return {
        'web': {
            'client_id': client_id,
            'client_secret': client_secret,
            'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
            'token_uri': 'https://oauth2.googleapis.com/token',
            'redirect_uris': [redirect_uri],
        }
    }, redirect_uri


# PKCE is switched off on purpose: the library keeps its code verifier on the Flow object, but the callback builds a new
# Flow, so Google rejected the exchange with "Missing code verifier". This is a server-side client with a secret and a state check.
def build_authorization_url():
    """Returns (authorization_url, state)."""
    config, redirect_uri = _client_config()
    flow = Flow.from_client_config(config, scopes=_scopes(), redirect_uri=redirect_uri,
                                    autogenerate_code_verifier=False)
    state = secrets.token_urlsafe(32)
    authorization_url, _ = flow.authorization_url(
        access_type='online',
        include_granted_scopes='true',
        prompt='select_account',
        state=state,
    )
    return authorization_url, state


def exchange_code_for_identity(code):
    """Exchanges an authorization code for the verified Google identity.

    Returns a dict with: sub, email, email_verified, first_name, last_name, picture.
    """
    config, redirect_uri = _client_config()
    flow = Flow.from_client_config(config, scopes=_scopes(), redirect_uri=redirect_uri,
                                    autogenerate_code_verifier=False)
    try:
        flow.fetch_token(code=code)
    except Exception as exc:
        # The kind of failure only (never the code or a token), so the server log says why sign-in failed.
        logger.warning('Google sign-in: token exchange failed: %s: %s', type(exc).__name__, str(exc)[:300])
        raise GoogleOAuthError('Could not exchange the authorization code.') from exc

    client_id = config['web']['client_id']
    try:
        claims = google_id_token.verify_oauth2_token(
            flow.credentials.id_token, google_requests.Request(), client_id
        )
    except ValueError as exc:
        logger.warning('Google sign-in: identity token not accepted: %s', str(exc)[:300])
        raise GoogleOAuthError('Could not verify the Google identity token.') from exc

    return {
        'sub': claims.get('sub'),
        'email': claims.get('email'),
        'email_verified': bool(claims.get('email_verified')),
        'first_name': claims.get('given_name', ''),
        'last_name': claims.get('family_name', ''),
        'picture': claims.get('picture', ''),
    }


def login_start_url(intent, *, fallback):
    """Where the "Continue with Google" button points.

    The login state is kept in the session, and a session cookie belongs to one host. Google sends the person back to the
    host in GOOGLE_OAUTH_REDIRECT_URI, so the flow must start on that same host. `fallback` is used when it is not set.
    """
    from urllib.parse import urlparse
    redirect_uri = os.environ.get('GOOGLE_OAUTH_REDIRECT_URI', '')
    parsed = urlparse(redirect_uri)
    if parsed.scheme and parsed.netloc:
        return f'{parsed.scheme}://{parsed.netloc}/accounts/google/login/?intent={intent}'
    return f'{fallback}?intent={intent}'
