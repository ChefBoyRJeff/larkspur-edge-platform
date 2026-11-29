"""Signing in with Microsoft Entra ID: OpenID Connect, authorization code flow with PKCE (ADR-0013).

1. begin_sign_in stores a pending sign-in (state, nonce, PKCE verifier) and the browser goes to
   Microsoft with the state, the nonce and the verifier's challenge.
2. Microsoft sends the browser back with a one-time code. take_sign_in finds the pending sign-in
   by its state (once only, within 10 minutes); the route has already checked that the browser's
   state cookie matches, so a code started in another browser is refused.
3. EntraClient.redeem_code swaps the code (with the client secret and the PKCE verifier) for an
   ID token, and verify_id_token checks its signature against Microsoft's published keys, the
   issuer, tenant, audience, expiry and nonce.
4. resolve_user finds or creates the app user and sets the role from the user's AD groups.

Nothing here commits; the route owns the transaction.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import jwt
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from larkspur_track.config import Settings, get_settings
from larkspur_track.models import EntraSignIn, User
from larkspur_track.passwords import hash_password
from larkspur_track.roles import UserRole
from larkspur_track.users import DISPLAY_NAME_MAX, USERNAME_PATTERN, find_user

AUTHORITY = "https://login.microsoftonline.com"
SCOPE = "openid profile"
SIGN_IN_WINDOW = timedelta(minutes=10)
# Seconds of clock difference allowed between the Pis and Microsoft when checking token times.
LEEWAY_SECONDS = 60
HTTP_TIMEOUT_SECONDS = 10
# A role for each group; a user in several groups gets the highest.
ROLE_ORDER = (UserRole.ADMIN, UserRole.SUPERVISOR, UserRole.CLERK)
_AADSTS = re.compile(r"AADSTS\d+")


class EntraSignInError(Exception):
    """The sign-in was refused. `detail` goes to the audit log, never to the browser."""

    def __init__(self, detail: str, *, username: str | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.username = username


class NoRoleError(EntraSignInError):
    """The user signed in at Microsoft but is in none of the Larkspur Track groups."""


class EntraUnavailable(EntraSignInError):
    """Microsoft could not be reached (for example, the internet is down)."""


@dataclass(frozen=True)
class PendingSignIn:
    state: str
    nonce: str
    code_verifier: str


@dataclass(frozen=True)
class Identity:
    """Who Microsoft says signed in, and the role their groups give them."""

    object_id: uuid.UUID
    username: str
    display_name: str
    role: UserRole


@dataclass
class Outcome:
    """What resolve_user changed, for the audit log."""

    user: User
    created: bool = False
    linked: bool = False
    previous_role: UserRole | None = None


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def pkce_challenge(verifier: str) -> str:
    """The S256 code challenge: base64url(SHA-256(verifier)) without padding (RFC 7636)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def begin_sign_in(session: Session, next_page: str, now: datetime) -> PendingSignIn:
    """Store a new pending sign-in and return the values the browser and Microsoft need."""
    session.execute(delete(EntraSignIn).where(EntraSignIn.created_at <= now - SIGN_IN_WINDOW))
    pending = PendingSignIn(
        state=secrets.token_urlsafe(32),
        nonce=secrets.token_urlsafe(32),
        code_verifier=secrets.token_urlsafe(64),
    )
    session.add(
        EntraSignIn(
            state_hash=_hash(pending.state),
            nonce=pending.nonce,
            code_verifier=pending.code_verifier,
            next_page=next_page,
            created_at=now,
        )
    )
    session.flush()
    return pending


def take_sign_in(session: Session, state: str, now: datetime) -> EntraSignIn | None:
    """The pending sign-in for this state, removed so it can be used only once.

    None when the state is unknown, already used or older than 10 minutes.
    """
    row = session.scalar(select(EntraSignIn).where(EntraSignIn.state_hash == _hash(state)))
    if row is None:
        return None
    session.delete(row)
    session.flush()
    if now - row.created_at >= SIGN_IN_WINDOW:
        return None
    return row


@lru_cache(maxsize=4)
def _jwks_client(uri: str) -> jwt.PyJWKClient:
    """One key cache per tenant. Unknown key IDs make it fetch the keys again."""
    return jwt.PyJWKClient(uri, cache_keys=True, lifespan=3600, timeout=HTTP_TIMEOUT_SECONDS)


class EntraClient:
    """Talks to Microsoft's endpoints for one tenant and one app registration."""

    def __init__(self, settings: Settings) -> None:
        secret = settings.entra_client_secret
        if not settings.entra_enabled or secret is None:
            raise ValueError("Entra sign-in is not configured")
        self.tenant_id = str(settings.entra_tenant_id).strip().lower()
        self.client_id = str(settings.entra_client_id).strip()
        self._secret = secret
        self.redirect_uri = str(settings.entra_redirect_uri).strip()
        base = f"{AUTHORITY}/{self.tenant_id}"
        self.authorize_endpoint = f"{base}/oauth2/v2.0/authorize"
        self.token_endpoint = f"{base}/oauth2/v2.0/token"
        self.keys_endpoint = f"{base}/discovery/v2.0/keys"
        self.issuer = f"{base}/v2.0"

    def authorize_url(self, pending: PendingSignIn) -> str:
        query = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": self.redirect_uri,
            "response_mode": "query",
            "scope": SCOPE,
            "state": pending.state,
            "nonce": pending.nonce,
            "code_challenge": pkce_challenge(pending.code_verifier),
            "code_challenge_method": "S256",
            # Always show Microsoft's account picker. Without it, a browser that is still signed
            # in to Microsoft (a shared warehouse PC) signs the next person in as the last one.
            "prompt": "select_account",
        }
        return f"{self.authorize_endpoint}?{urlencode(query)}"

    def redeem_code(self, code: str, code_verifier: str) -> str:
        """Swap the one-time code for an ID token. Raises EntraUnavailable or EntraSignInError."""
        form = {
            "client_id": self.client_id,
            "client_secret": self._secret.get_secret_value(),
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": code_verifier,
            "scope": SCOPE,
        }
        request = Request(  # noqa: S310 (a fixed https:// URL)
            self.token_endpoint,
            data=urlencode(form).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310
                body = json.load(response)
        except HTTPError as error:
            # The error is also the response; close it, or Python 3.14 warns when it is collected.
            try:
                summary = _error_summary(error)
            finally:
                error.close()
            raise EntraSignInError(f"token endpoint: {summary}") from None
        except (URLError, TimeoutError, OSError) as error:
            raise EntraUnavailable(f"token endpoint unreachable: {type(error).__name__}") from None
        token = body.get("id_token") if isinstance(body, dict) else None
        if not isinstance(token, str):
            raise EntraSignInError("token endpoint: no id_token in the response")
        return token

    def signing_key(self, id_token: str) -> Any:
        """The public key that signed the token, from Microsoft's published keys."""
        try:
            return _jwks_client(self.keys_endpoint).get_signing_key_from_jwt(id_token).key
        except jwt.PyJWKClientConnectionError:
            raise EntraUnavailable("signing keys unreachable") from None
        except jwt.PyJWKClientError as error:
            raise EntraSignInError(f"signing key: {error}") from None


def _error_summary(error: HTTPError) -> str:
    """The OAuth error code and any AADSTS code, e.g. "HTTP 401 invalid_client AADSTS7000215".

    Only these codes are kept: the description can quote request values.
    """
    parts = [f"HTTP {error.code}"]
    try:
        body = json.loads(error.read() or b"{}")
    except ValueError:
        body = {}
    if isinstance(body, dict):
        if isinstance(body.get("error"), str):
            parts.append(body["error"][:40])
        found = _AADSTS.search(str(body.get("error_description", "")))
        if found:
            parts.append(found.group())
    return " ".join(parts)


def entra_client() -> EntraClient | None:
    """FastAPI dependency: the client, or None when Entra sign-in is not configured."""
    settings = get_settings()
    return EntraClient(settings) if settings.entra_enabled else None


def verify_id_token(client: EntraClient, id_token: str, nonce: str) -> dict[str, Any]:
    """The token's claims after every check; raises EntraSignInError when any check fails."""
    key = client.signing_key(id_token)
    try:
        claims = jwt.decode(
            id_token,
            key,
            algorithms=["RS256"],
            audience=client.client_id,
            issuer=client.issuer,
            leeway=LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "aud", "iss", "sub", "nonce"]},
        )
    except jwt.InvalidTokenError as error:
        raise EntraSignInError(f"id token: {type(error).__name__}") from None
    if str(claims.get("tid", "")).lower() != client.tenant_id:
        raise EntraSignInError("id token: wrong tenant")
    if not hmac.compare_digest(str(claims["nonce"]).encode(), nonce.encode()):
        raise EntraSignInError("id token: nonce does not match")
    return claims


def role_for(claims: dict[str, Any], settings: Settings) -> UserRole | None:
    """The highest role the user's groups give, or None for no Larkspur Track group."""
    names = claims.get("_claim_names")
    if isinstance(names, dict) and "groups" in names:
        # Over 200 groups: Entra sends a link to Microsoft Graph instead of the list.
        raise EntraSignInError("id token: too many groups to list (group overage)")
    groups = claims.get("groups") or []
    if not isinstance(groups, list):
        raise EntraSignInError("id token: groups claim is not a list")
    member_of = {str(group).lower() for group in groups}
    wanted = {
        UserRole.ADMIN: settings.entra_admin_group_id,
        UserRole.SUPERVISOR: settings.entra_supervisor_group_id,
        UserRole.CLERK: settings.entra_clerk_group_id,
    }
    for role in ROLE_ORDER:
        group_id = wanted[role]
        if group_id and group_id.strip().lower() in member_of:
            return role
    return None


def identity_from(claims: dict[str, Any], settings: Settings) -> Identity:
    """The user's object ID, app username, display name and role from verified claims."""
    username = str(claims.get("preferred_username", "")).split("@", 1)[0].strip().lower()
    try:
        object_id = uuid.UUID(str(claims.get("oid", "")))
    except ValueError:
        raise EntraSignInError("id token: no valid oid", username=username or None) from None
    if not USERNAME_PATTERN.fullmatch(username):
        raise EntraSignInError("id token: username not usable", username=username[:40] or None)
    role = role_for(claims, settings)
    if role is None:
        raise NoRoleError("not in a Larkspur Track group", username=username)
    display_name = str(claims.get("name") or "").strip()[:DISPLAY_NAME_MAX] or username
    return Identity(object_id, username, display_name, role)


def resolve_user(session: Session, identity: Identity) -> Outcome:
    """Find the app user for this identity, link or create them, and apply the role.

    Matched by Entra object ID first. Otherwise a password user with the same username is linked
    (only Active Directory admins can create that name in the directory). A username already
    linked to a different Entra account is refused.
    """
    user = session.scalar(select(User).where(User.entra_object_id == identity.object_id))
    outcome: Outcome
    if user is None:
        user = find_user(session, identity.username)
        if user is not None and user.entra_object_id is not None:
            raise EntraSignInError(
                "username is linked to another Entra account", username=identity.username
            )
        if user is None:
            # Nobody knows this password: the user signs in with Entra until an admin sets one.
            user = User(
                username=identity.username,
                display_name=identity.display_name,
                role=identity.role,
                password_hash=hash_password(secrets.token_urlsafe(32)),
                entra_object_id=identity.object_id,
            )
            session.add(user)
            session.flush()
            return Outcome(user, created=True)
        if not user.is_active:
            raise EntraSignInError("account deactivated", username=user.username)
        user.entra_object_id = identity.object_id
        outcome = Outcome(user, linked=True)
    else:
        if not user.is_active:
            raise EntraSignInError("account deactivated", username=user.username)
        outcome = Outcome(user)
    if user.role != identity.role:
        outcome.previous_role = user.role
        user.role = identity.role
    if user.display_name != identity.display_name:
        user.display_name = identity.display_name
    session.flush()
    return outcome
