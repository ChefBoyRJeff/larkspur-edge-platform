"""Sign-in with Microsoft Entra ID: the redirect to Microsoft and the callback (ADR-0013).

Password sign-in stays available: when the internet is down, Microsoft cannot be reached, and
users who have a password (or are already signed in) keep working.
"""

import hmac
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response

from larkspur_track.audit import AuditAction, client_address, record
from larkspur_track.auth import (
    SessionDep,
    safe_next,
    session_cookie_name,
    set_session_cookie,
)
from larkspur_track.config import get_settings
from larkspur_track.entra import (
    SIGN_IN_WINDOW,
    EntraClient,
    EntraSignInError,
    EntraUnavailable,
    NoRoleError,
    begin_sign_in,
    entra_client,
    identity_from,
    resolve_user,
    take_sign_in,
    verify_id_token,
)
from larkspur_track.metrics import SIGN_INS
from larkspur_track.sessions import end_session, start_session
from larkspur_track.templating import render

router = APIRouter()
ClientDep = Annotated[EntraClient | None, Depends(entra_client)]

# The state cookie ties the callback to the browser that started the sign-in. SameSite=Lax is
# enough: Microsoft sends the browser back with a top-level GET, which carries Lax cookies.
SECURE_STATE_COOKIE = "__Host-larkspur_entra_state"
LOCAL_STATE_COOKIE = "larkspur_entra_state"
SIGN_IN_FAILED = "Signing in with your Larkspur account didn't work. Please try again."
NO_ROLE = "Your account isn't in a Larkspur Track group yet. Ask an admin to add you."
UNAVAILABLE = (
    "Microsoft can't be reached right now. If the internet is down, sign in with your "
    "username and password."
)
DEACTIVATED = "This account is deactivated. Ask an admin."
NEXT_PAGE_MAX = 500


def _state_cookie_name() -> str:
    return SECURE_STATE_COOKIE if get_settings().session_cookie_secure else LOCAL_STATE_COOKIE


def _clear_state_cookie(response: Response) -> None:
    response.delete_cookie(
        _state_cookie_name(),
        path="/",
        secure=get_settings().session_cookie_secure,
        httponly=True,
        samesite="lax",
    )


@router.get("/sign-in/entra")
def start_entra_sign_in(
    session: SessionDep,
    client: ClientDep,
    next_page: Annotated[str, Query(alias="next")] = "",
) -> Response:
    if client is None:
        raise HTTPException(status_code=404)
    target = safe_next(next_page)
    if len(target) > NEXT_PAGE_MAX:
        target = safe_next(None)
    pending = begin_sign_in(session, target, datetime.now(UTC))
    session.commit()
    response = RedirectResponse(client.authorize_url(pending), status_code=303)
    response.set_cookie(
        _state_cookie_name(),
        pending.state,
        max_age=int(SIGN_IN_WINDOW.total_seconds()),
        path="/",
        secure=get_settings().session_cookie_secure,
        httponly=True,
        samesite="lax",
    )
    return response


def _refuse(
    request: Request, session: SessionDep, problem: EntraSignInError, message: str, status: int
) -> Response:
    """Record the refusal, show the sign-in page with a message, and forget the state cookie."""
    record(
        session,
        AuditAction.SIGN_IN_FAILED,
        actor_username=problem.username,
        detail=f"entra: {problem.detail}",
        client_ip=client_address(request),
    )
    session.commit()  # keep the audit entry and the removal of the pending sign-in
    SIGN_INS.labels("failure").inc()
    context = {
        "next": safe_next(None),
        "username": "",
        "error": message,
        "entra_enabled": True,
    }
    response = render(request, "sign_in.html", context, status)
    _clear_state_cookie(response)
    return response


@router.get("/auth/callback")
def finish_entra_sign_in(
    request: Request,
    session: SessionDep,
    client: ClientDep,
    state: str = "",
    code: str = "",
    error: str = "",
) -> Response:
    if client is None:
        raise HTTPException(status_code=404)
    now = datetime.now(UTC)
    pending = take_sign_in(session, state, now) if state else None
    cookie = request.cookies.get(_state_cookie_name(), "")
    if not state or not cookie or not hmac.compare_digest(state.encode(), cookie.encode()):
        # Started in another browser, or the cookie expired: never use someone else's code.
        problem = EntraSignInError("state does not match this browser")
        return _refuse(request, session, problem, SIGN_IN_FAILED, 400)
    if pending is None:
        problem = EntraSignInError("sign-in expired or already used")
        return _refuse(request, session, problem, SIGN_IN_FAILED, 400)
    if error or not code:
        # For example access_denied when the user cancels at Microsoft.
        problem = EntraSignInError(f"microsoft returned {error[:40] or 'no code'}")
        return _refuse(request, session, problem, SIGN_IN_FAILED, 400)
    verifier, nonce, next_page = pending.code_verifier, pending.nonce, pending.next_page
    # The pending sign-in is gone for good before Microsoft is called, so a failure below
    # (rolled back) can never bring it back for a second try.
    session.commit()
    try:
        id_token = client.redeem_code(code, verifier)
        claims = verify_id_token(client, id_token, nonce)
        outcome = resolve_user(session, identity_from(claims, get_settings()))
    except EntraUnavailable as problem:
        session.rollback()
        return _refuse(request, session, problem, UNAVAILABLE, 503)
    except NoRoleError as problem:
        session.rollback()
        return _refuse(request, session, problem, NO_ROLE, 403)
    except EntraSignInError as problem:
        session.rollback()
        message = DEACTIVATED if problem.detail == "account deactivated" else SIGN_IN_FAILED
        return _refuse(request, session, problem, message, 403)

    user = outcome.user
    ip = client_address(request)

    def audit(action: AuditAction, detail: str) -> None:
        record(
            session,
            action,
            actor_id=user.id,
            actor_username=user.username,
            target_type="user",
            target_id=user.id,
            detail=detail,
            client_ip=ip,
        )

    if outcome.created:
        audit(AuditAction.USER_CREATED, f"{user.username} as {user.role} (Entra)")
    if outcome.linked:
        audit(AuditAction.USER_LINKED_TO_ENTRA, user.username)
    if outcome.previous_role is not None:
        audit(
            AuditAction.USER_ROLE_CHANGED,
            f"{user.username}: {outcome.previous_role} → {user.role} (Entra groups)",
        )
    # A new token at every sign-in, so a token planted before sign-in is never reused.
    old_token = request.cookies.get(session_cookie_name())
    if old_token:
        end_session(session, old_token)
    token, _ = start_session(session, user, now)
    record(
        session,
        AuditAction.SIGNED_IN,
        actor_id=user.id,
        actor_username=user.username,
        detail="entra",
        client_ip=ip,
    )
    session.commit()
    SIGN_INS.labels("success").inc()
    response = RedirectResponse(next_page, status_code=303)
    set_session_cookie(response, token)
    _clear_state_cookie(response)
    return response
