"""Sign-in with Entra ID: the redirect, every check on the callback, linking and roles.

Microsoft is replaced by FakeEntra: it hands back ID tokens signed with a key made for the test,
so the real signature, issuer, audience, tenant, expiry and nonce checks all run.
"""

import io
import json
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any, Self
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import httpx2
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from markupsafe import escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from conftest import BASE_URL, MakeUser
from larkspur_track import entra
from larkspur_track.audit import AuditAction
from larkspur_track.auth import session_cookie_name
from larkspur_track.config import Settings, get_settings
from larkspur_track.entra import (
    EntraClient,
    EntraSignInError,
    EntraUnavailable,
    entra_client,
    pkce_challenge,
)
from larkspur_track.entra_routes import (
    DEACTIVATED,
    NO_ROLE,
    SECURE_STATE_COOKIE,
    SIGN_IN_FAILED,
    UNAVAILABLE,
)
from larkspur_track.main import app
from larkspur_track.models import AuditEvent, EntraSignIn, User, UserSession
from larkspur_track.roles import UserRole

TENANT = str(uuid.uuid4())
CLIENT_ID = str(uuid.uuid4())
ADMINS = str(uuid.uuid4())
SUPERVISORS = str(uuid.uuid4())
CLERKS = str(uuid.uuid4())
IT_SUPPORT = str(uuid.uuid4())
SECRET = "test-client-secret-value"  # noqa: S105 (a test value)
REDIRECT = "https://testserver/auth/callback"
ISSUER = f"https://login.microsoftonline.com/{TENANT}/v2.0"

ENTRA_ENV = {
    "ENTRA_TENANT_ID": TENANT,
    "ENTRA_CLIENT_ID": CLIENT_ID,
    "ENTRA_CLIENT_SECRET": SECRET,
    "ENTRA_REDIRECT_URI": REDIRECT,
    "ENTRA_ADMIN_GROUP_ID": ADMINS,
    "ENTRA_SUPERVISOR_GROUP_ID": SUPERVISORS,
    "ENTRA_CLERK_GROUP_ID": CLERKS,
}


@pytest.fixture(scope="module")
def signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def other_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeEntra(EntraClient):
    """EntraClient with Microsoft's two network calls replaced."""

    def __init__(self, settings: Settings, public_key: Any) -> None:
        super().__init__(settings)
        self.public_key = public_key
        self.token: str | None = None
        self.failure: EntraSignInError | None = None
        self.redeemed: list[tuple[str, str]] = []

    def redeem_code(self, code: str, code_verifier: str) -> str:
        self.redeemed.append((code, code_verifier))
        if self.failure is not None:
            raise self.failure
        assert self.token is not None
        return self.token

    def signing_key(self, id_token: str) -> Any:
        return self.public_key


@pytest.fixture
def entra_settings(monkeypatch: pytest.MonkeyPatch, fresh_settings: None) -> Iterator[None]:
    for name, value in ENTRA_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("SESSION_COOKIE_SECURE", "true")
    yield


@pytest.fixture
def fake(entra_settings: None, use_test_session: None, signing_key: rsa.RSAPrivateKey) -> FakeEntra:
    client = FakeEntra(get_settings(), signing_key.public_key())
    app.dependency_overrides[entra_client] = lambda: client
    return client


@pytest.fixture
def browser(fake: FakeEntra) -> TestClient:
    return TestClient(app, base_url=BASE_URL, follow_redirects=False)


Claims = dict[str, Any]


def _claims(nonce: str, /, **changes: Any) -> Claims:
    now = int(time.time())
    claims: Claims = {
        "iss": ISSUER,
        "aud": CLIENT_ID,
        "tid": TENANT,
        "sub": "pairwise-subject",
        "oid": "11111111-2222-3333-4444-555555555555",
        "preferred_username": "Casey.Holloway@example.onmicrosoft.com",
        "name": "Casey Holloway",
        "groups": [CLERKS],
        "nonce": nonce,
        "iat": now,
        "nbf": now,
        "exp": now + 3600,
    }
    claims.update(changes)
    return {key: value for key, value in claims.items() if value is not None}


def _sign(claims: Claims, key: rsa.RSAPrivateKey) -> str:
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test-key"})


def _start(browser: TestClient, next_page: str = "/shipments") -> dict[str, str]:
    response = browser.get("/sign-in/entra", params={"next": next_page})
    assert response.status_code == 303
    query = parse_qs(urlsplit(response.headers["location"]).query)
    return {name: values[0] for name, values in query.items()}


SignIn = Callable[..., httpx2.Response]


@pytest.fixture
def sign_in(browser: TestClient, fake: FakeEntra, signing_key: rsa.RSAPrivateKey) -> SignIn:
    """Run the whole flow; keyword arguments change the ID token's claims."""

    def _run(
        *, key: rsa.RSAPrivateKey | None = None, next_page: str = "/shipments", **changes: Any
    ) -> httpx2.Response:
        params = _start(browser, next_page)
        fake.token = _sign(_claims(params["nonce"], **changes), key or signing_key)
        return browser.get("/auth/callback", params={"state": params["state"], "code": "code-1"})

    return _run


def _audit(session: Session, action: AuditAction) -> list[AuditEvent]:
    statement = select(AuditEvent).where(AuditEvent.action == action.value)
    return list(session.scalars(statement.order_by(AuditEvent.occurred_at)))


def _user(session: Session, username: str) -> User | None:
    return session.scalar(select(User).where(User.username == username))


# Configuration and the sign-in page


def test_entra_is_off_until_every_setting_is_present(
    monkeypatch: pytest.MonkeyPatch, fresh_settings: None
) -> None:
    for name, value in ENTRA_ENV.items():
        monkeypatch.setenv(name, value)
    assert get_settings().entra_enabled
    for name in ENTRA_ENV:
        monkeypatch.setenv(name, "")
        get_settings.cache_clear()
        assert not get_settings().entra_enabled, name
        monkeypatch.setenv(name, ENTRA_ENV[name])
        get_settings.cache_clear()


def test_no_button_and_no_route_without_configuration(
    anonymous_client: TestClient, fresh_settings: None
) -> None:
    assert "Sign in with your Larkspur account" not in anonymous_client.get("/sign-in").text
    assert anonymous_client.get("/sign-in/entra").status_code == 404
    assert anonymous_client.get("/auth/callback?state=x&code=y").status_code == 404


def test_sign_in_page_offers_entra_and_keeps_the_password_form(browser: TestClient) -> None:
    page = browser.get("/sign-in?next=/audit").text
    assert 'href="/sign-in/entra?next=/audit"' in page
    assert 'name="password"' in page


# The redirect to Microsoft


def test_start_sends_the_browser_to_microsoft_with_pkce(
    browser: TestClient, db_session: Session
) -> None:
    response = browser.get("/sign-in/entra", params={"next": "/audit"})

    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == (
        f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize"
    )
    params = {name: values[0] for name, values in parse_qs(location.query).items()}
    assert params["client_id"] == CLIENT_ID
    assert params["redirect_uri"] == REDIRECT
    assert params["response_type"] == "code"
    assert params["scope"] == "openid profile"
    assert params["code_challenge_method"] == "S256"
    # A shared PC still signed in to Microsoft must not pass the last person's account along.
    assert params["prompt"] == "select_account"
    row = db_session.scalars(select(EntraSignIn)).one()
    assert params["code_challenge"] == pkce_challenge(row.code_verifier)
    assert params["nonce"] == row.nonce
    assert row.next_page == "/audit"
    assert params["state"] not in (row.state_hash, row.nonce)  # only the state's hash is kept
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SECURE_STATE_COOKIE}={params['state']}")
    assert "HttpOnly" in cookie and "Secure" in cookie and "samesite=lax" in cookie.lower()


def test_start_never_sends_the_browser_to_another_site(
    browser: TestClient, db_session: Session
) -> None:
    browser.get("/sign-in/entra", params={"next": "https://evil.example/"})
    assert db_session.scalars(select(EntraSignIn)).one().next_page == "/shipments"


def test_pkce_challenge_matches_rfc_7636() -> None:
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


# A good sign-in


def test_first_sign_in_creates_the_user_with_the_role_from_their_group(
    sign_in: SignIn, browser: TestClient, fake: FakeEntra, db_session: Session
) -> None:
    response = sign_in(next_page="/audit")

    assert response.status_code == 303
    assert response.headers["location"] == "/audit"
    user = _user(db_session, "casey.holloway")
    assert user is not None
    assert user.role is UserRole.CLERK
    assert user.display_name == "Casey Holloway"
    assert user.entra_object_id == uuid.UUID("11111111-2222-3333-4444-555555555555")
    assert db_session.scalars(select(UserSession).where(UserSession.user_id == user.id)).one()
    assert session_cookie_name() in browser.cookies
    assert SECURE_STATE_COOKIE not in browser.cookies
    assert db_session.scalars(select(EntraSignIn)).all() == []
    assert fake.redeemed[0][0] == "code-1"
    assert [e.detail for e in _audit(db_session, AuditAction.USER_CREATED)] == [
        "casey.holloway as clerk (Entra)"
    ]
    assert [e.detail for e in _audit(db_session, AuditAction.SIGNED_IN)] == ["entra"]
    assert browser.get("/shipments").status_code == 200


def test_the_redeemed_code_uses_the_stored_pkce_verifier(
    browser: TestClient, fake: FakeEntra, signing_key: rsa.RSAPrivateKey, db_session: Session
) -> None:
    params = _start(browser)
    verifier = db_session.scalars(select(EntraSignIn)).one().code_verifier
    fake.token = _sign(_claims(params["nonce"]), signing_key)

    browser.get("/auth/callback", params={"state": params["state"], "code": "code-1"})

    assert fake.redeemed == [("code-1", verifier)]
    assert pkce_challenge(verifier) == params["code_challenge"]


def test_a_password_user_is_linked_and_their_role_follows_their_groups(
    sign_in: SignIn, make_user: MakeUser, db_session: Session
) -> None:
    existing = make_user("casey.holloway", UserRole.CLERK)

    response = sign_in(groups=[CLERKS, ADMINS])

    assert response.status_code == 303
    assert existing.entra_object_id is not None
    assert existing.role is UserRole.ADMIN
    assert [e.detail for e in _audit(db_session, AuditAction.USER_LINKED_TO_ENTRA)] == [
        "casey.holloway"
    ]
    changes = [e.detail for e in _audit(db_session, AuditAction.USER_ROLE_CHANGED)]
    assert changes == ["casey.holloway: clerk → admin (Entra groups)"]
    assert _audit(db_session, AuditAction.USER_CREATED) == []


def test_the_highest_role_wins(sign_in: SignIn, db_session: Session) -> None:
    sign_in(groups=[IT_SUPPORT, CLERKS, SUPERVISORS])
    user = _user(db_session, "casey.holloway")
    assert user is not None and user.role is UserRole.SUPERVISOR


def test_group_ids_are_matched_without_regard_to_case(sign_in: SignIn, db_session: Session) -> None:
    sign_in(groups=[SUPERVISORS.upper()])
    user = _user(db_session, "casey.holloway")
    assert user is not None and user.role is UserRole.SUPERVISOR


def test_a_returning_user_is_found_by_object_id_even_after_a_rename(
    sign_in: SignIn, db_session: Session
) -> None:
    sign_in()
    sign_in(preferred_username="casey.h@example.onmicrosoft.com", groups=[SUPERVISORS])

    users = db_session.scalars(select(User).where(User.entra_object_id.is_not(None))).all()
    assert [(u.username, u.role) for u in users] == [("casey.holloway", UserRole.SUPERVISOR)]


# Refusals


def _refused(response: httpx2.Response, status: int, message: str) -> None:
    assert response.status_code == status
    assert str(escape(message)) in response.text
    assert session_cookie_name() not in response.cookies


def test_no_larkspur_group_means_no_account_and_no_session(
    sign_in: SignIn, db_session: Session
) -> None:
    _refused(sign_in(groups=[IT_SUPPORT]), 403, NO_ROLE)

    assert _user(db_session, "casey.holloway") is None
    failures = _audit(db_session, AuditAction.SIGN_IN_FAILED)
    assert [(e.actor_username, e.detail) for e in failures] == [
        ("casey.holloway", "entra: not in a Larkspur Track group")
    ]


def test_a_user_without_groups_is_refused(sign_in: SignIn) -> None:
    _refused(sign_in(groups=None), 403, NO_ROLE)


@pytest.mark.parametrize(
    ("changes", "detail"),
    [
        ({"aud": str(uuid.uuid4())}, "entra: id token: InvalidAudienceError"),
        (
            {"iss": "https://login.microsoftonline.com/common/v2.0"},
            "entra: id token: InvalidIssuerError",
        ),
        ({"tid": str(uuid.uuid4())}, "entra: id token: wrong tenant"),
        ({"nonce": "another-nonce"}, "entra: id token: nonce does not match"),
        ({"exp": int(time.time()) - 3600}, "entra: id token: ExpiredSignatureError"),
        ({"oid": "not-a-uuid"}, "entra: id token: no valid oid"),
        ({"preferred_username": "x@example.com"}, "entra: id token: username not usable"),
        (
            {"groups": None, "_claim_names": {"groups": "src1"}},
            "entra: id token: too many groups to list (group overage)",
        ),
    ],
)
def test_tokens_that_fail_a_check_are_refused(
    sign_in: SignIn, db_session: Session, changes: Claims, detail: str
) -> None:
    _refused(sign_in(**changes), 403, SIGN_IN_FAILED)

    assert db_session.scalars(select(User)).all() == []
    assert [e.detail for e in _audit(db_session, AuditAction.SIGN_IN_FAILED)] == [detail]


def test_a_token_signed_by_another_key_is_refused(
    sign_in: SignIn, other_key: rsa.RSAPrivateKey, db_session: Session
) -> None:
    _refused(sign_in(key=other_key), 403, SIGN_IN_FAILED)
    assert [e.detail for e in _audit(db_session, AuditAction.SIGN_IN_FAILED)] == [
        "entra: id token: InvalidSignatureError"
    ]


def test_a_token_without_a_nonce_is_refused(
    browser: TestClient, fake: FakeEntra, signing_key: rsa.RSAPrivateKey, db_session: Session
) -> None:
    params = _start(browser)
    claims = _claims(params["nonce"])
    del claims["nonce"]
    fake.token = _sign(claims, signing_key)

    response = browser.get("/auth/callback", params={"state": params["state"], "code": "c"})

    _refused(response, 403, SIGN_IN_FAILED)
    assert [e.detail for e in _audit(db_session, AuditAction.SIGN_IN_FAILED)] == [
        "entra: id token: MissingRequiredClaimError"
    ]


def test_a_callback_from_another_browser_is_refused(
    browser: TestClient, fake: FakeEntra, signing_key: rsa.RSAPrivateKey, db_session: Session
) -> None:
    params = _start(browser)
    fake.token = _sign(_claims(params["nonce"]), signing_key)
    victim = TestClient(app, base_url=BASE_URL, follow_redirects=False)

    response = victim.get("/auth/callback", params={"state": params["state"], "code": "c"})

    _refused(response, 400, SIGN_IN_FAILED)
    assert fake.redeemed == []
    # The attempt also used up the pending sign-in, so the real browser must start again.
    again = browser.get("/auth/callback", params={"state": params["state"], "code": "c"})
    _refused(again, 400, SIGN_IN_FAILED)
    details = [e.detail for e in _audit(db_session, AuditAction.SIGN_IN_FAILED)]
    assert details == [
        "entra: state does not match this browser",
        "entra: sign-in expired or already used",
    ]


def test_a_state_can_be_used_only_once(
    browser: TestClient, fake: FakeEntra, signing_key: rsa.RSAPrivateKey
) -> None:
    params = _start(browser)
    fake.token = _sign(_claims(params["nonce"]), signing_key)
    first = browser.get("/auth/callback", params={"state": params["state"], "code": "c"})
    assert first.status_code == 303

    browser.cookies.set(SECURE_STATE_COOKIE, params["state"])
    second = browser.get("/auth/callback", params={"state": params["state"], "code": "c"})

    _refused(second, 400, SIGN_IN_FAILED)
    assert len(fake.redeemed) == 1


def test_a_sign_in_older_than_ten_minutes_is_refused(
    browser: TestClient, fake: FakeEntra, signing_key: rsa.RSAPrivateKey, db_session: Session
) -> None:
    params = _start(browser)
    row = db_session.scalars(select(EntraSignIn)).one()
    row.created_at = datetime.now(UTC) - timedelta(minutes=11)
    db_session.flush()
    fake.token = _sign(_claims(params["nonce"]), signing_key)

    response = browser.get("/auth/callback", params={"state": params["state"], "code": "c"})

    _refused(response, 400, SIGN_IN_FAILED)
    assert fake.redeemed == []
    assert db_session.scalars(select(EntraSignIn)).all() == []


def test_cancelling_at_microsoft_is_refused_and_recorded(
    browser: TestClient, fake: FakeEntra, db_session: Session
) -> None:
    params = _start(browser)

    response = browser.get(
        "/auth/callback", params={"state": params["state"], "error": "access_denied"}
    )

    _refused(response, 400, SIGN_IN_FAILED)
    assert fake.redeemed == []
    assert [e.detail for e in _audit(db_session, AuditAction.SIGN_IN_FAILED)] == [
        "entra: microsoft returned access_denied"
    ]


def test_microsoft_unreachable_points_to_password_sign_in(
    browser: TestClient, fake: FakeEntra, db_session: Session
) -> None:
    params = _start(browser)
    fake.failure = EntraUnavailable("token endpoint unreachable: URLError")

    response = browser.get("/auth/callback", params={"state": params["state"], "code": "c"})

    _refused(response, 503, UNAVAILABLE)
    assert 'name="password"' in response.text
    assert db_session.scalars(select(EntraSignIn)).all() == []


def test_a_deactivated_user_is_refused(
    sign_in: SignIn, make_user: MakeUser, db_session: Session
) -> None:
    user = make_user("casey.holloway", UserRole.CLERK, is_active=False)

    _refused(sign_in(), 403, DEACTIVATED)

    assert user.entra_object_id is None  # not linked either


def test_a_username_linked_to_another_entra_account_is_refused(
    sign_in: SignIn, make_user: MakeUser, db_session: Session
) -> None:
    user = make_user("casey.holloway", UserRole.CLERK)
    user.entra_object_id = uuid.uuid4()
    db_session.flush()

    _refused(sign_in(), 403, SIGN_IN_FAILED)
    assert [e.detail for e in _audit(db_session, AuditAction.SIGN_IN_FAILED)] == [
        "entra: username is linked to another Entra account"
    ]


def test_a_refused_sign_in_changes_nothing_about_the_user(
    sign_in: SignIn, make_user: MakeUser, db_session: Session
) -> None:
    user = make_user("casey.holloway", UserRole.SUPERVISOR)

    _refused(sign_in(groups=[ADMINS], nonce="wrong"), 403, SIGN_IN_FAILED)

    db_session.refresh(user)
    assert user.role is UserRole.SUPERVISOR
    assert user.entra_object_id is None


def test_the_users_page_shows_how_each_user_signs_in(
    sign_in: SignIn, make_user: MakeUser, sign_in_as: Callable[[User], TestClient]
) -> None:
    sign_in()
    admin = sign_in_as(make_user("ada.admin", UserRole.ADMIN))

    page = admin.get("/admin/users").text

    assert "<td>Entra</td>" in page
    assert "<td>password</td>" in page


# The calls to Microsoft (no network: urlopen is replaced)


def _http_error(status: int, body: dict[str, str]) -> tuple[HTTPError, io.BytesIO]:
    data = io.BytesIO(json.dumps(body).encode())
    url = "https://login.microsoftonline.com/x"
    return HTTPError(url, status, "error", {}, data), data  # type: ignore[arg-type]


def test_a_rejected_code_keeps_only_the_error_codes(
    entra_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    description = f"AADSTS7000215: Invalid client secret provided. Secret: {SECRET}"
    error, body = _http_error(401, {"error": "invalid_client", "error_description": description})

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(entra, "urlopen", refuse)
    with pytest.raises(EntraSignInError) as raised:
        EntraClient(get_settings()).redeem_code("code", "verifier")

    assert raised.value.detail == "token endpoint: HTTP 401 invalid_client AADSTS7000215"
    assert SECRET not in raised.value.detail
    assert body.closed  # an unclosed error response makes Python 3.14 warn (CI, 11-29-2026)


def test_no_network_means_unavailable(
    entra_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(*args: Any, **kwargs: Any) -> Any:
        raise URLError("name resolution failed")

    monkeypatch.setattr(entra, "urlopen", offline)
    with pytest.raises(EntraUnavailable):
        EntraClient(get_settings()).redeem_code("code", "verifier")


def test_the_code_is_redeemed_with_the_secret_and_verifier(
    entra_settings: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: dict[str, Any] = {}

    class Reply(io.BytesIO):
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            self.close()

    def answer(request: Any, timeout: float) -> Reply:
        sent["url"] = request.full_url
        sent["form"] = parse_qs(request.data.decode())
        sent["timeout"] = timeout
        return Reply(json.dumps({"id_token": "header.payload.signature"}).encode())

    monkeypatch.setattr(entra, "urlopen", answer)
    token = EntraClient(get_settings()).redeem_code("the-code", "the-verifier")

    assert token == "header.payload.signature"  # noqa: S105 (a test value)
    assert sent["url"] == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    form = {name: values[0] for name, values in sent["form"].items()}
    assert form == {
        "client_id": CLIENT_ID,
        "client_secret": SECRET,
        "grant_type": "authorization_code",
        "code": "the-code",
        "redirect_uri": REDIRECT,
        "code_verifier": "the-verifier",
        "scope": "openid profile",
    }
    assert sent["timeout"] == 10
