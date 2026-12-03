from __future__ import annotations

import hmac
import math
import secrets
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import column, delete, func, select, table, text, update

from ..config import get_settings
from ..deps import CSRF_COOKIE, DB, SESSION_COOKIE, Auth, revoke_access
from ..errors import api_error
from ..events import publish_auth_revoked
from ..migration_source import locked_pause, login_event, login_journal, logins_closed
from ..models import Session as WebSession
from ..models import Setting, User
from ..security import (
    MIN_PASSWORD_LENGTH,
    AttemptLimiter,
    HashBusy,
    dummy_verify_async,
    hash_password_async,
    lockout_seconds,
    new_recovery_code,
    new_token,
    normalize_recovery_code,
    token_hash,
    verify_password_async,
)
from ..store import audit, set_setting

router = APIRouter(prefix="/auth", tags=["auth"])

# Failed logins per client IP (request.client.host: the real client, as uvicorn derives it from
# X-Forwarded-For of the trusted proxy only). Per-username lockout lives in the database
# (users.failed_logins / locked_until), this map only throttles one address trying many usernames.
IP_ATTEMPT_FACTOR = 4
_attempts = AttemptLimiter(
    get_settings().login_max_attempts * IP_ATTEMPT_FACTOR, get_settings().login_window_s, max_keys=10_000
)

# One-time recovery code for the only admin (S-P3-730 point 2). Issued only by `shc-api herstelcode` in the
# app container's shell, so it appears only in that terminal. The settings row keeps the SHA-256 of the code.
RECOVERY_KEY = "admin_recovery"
RECOVERY_TTL = timedelta(minutes=15)
# Wrong codes (from any address) before the code is void: high, so nobody can block recovery by guessing;
# 50 tries against 80 bits is as safe as 5. Per address the in-memory limit (per API process) stays at 5.
RECOVERY_MAX_ATTEMPTS = 50
RECOVERY_IP_ATTEMPTS = 5
_recovery_attempts = AttemptLimiter(RECOVERY_IP_ATTEMPTS, get_settings().login_window_s, max_keys=10_000)


def user_view(u: User) -> dict:
    return {"id": u.id, "username": u.username, "role": u.role}


class Credentials(BaseModel):
    username: str = Field(min_length=2, max_length=64, pattern=r"^[A-Za-z0-9_.\-@]+$")
    password: str = Field(min_length=1, max_length=256)


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _minutes(seconds: float) -> str:
    m = max(1, math.ceil(seconds / 60))
    return "1 minuut" if m == 1 else f"{m} minuten"


def too_many(seconds: float, message: str | None = None) -> HTTPException:
    secs = max(1, math.ceil(seconds))
    return HTTPException(
        status_code=429,
        detail={
            "code": "rate_limited",
            "message": message or f"Te veel mislukte pogingen. Probeer het over {_minutes(secs)} opnieuw.",
        },
        headers={"Retry-After": str(secs)},
    )


def server_busy() -> HTTPException:
    return HTTPException(
        status_code=429,
        detail={
            "code": "rate_limited",
            "message": "De server is even druk. Probeer het over een paar seconden opnieuw.",
        },
        headers={"Retry-After": "2"},
    )


async def hash_new_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise api_error(422, "validation_error", f"Wachtwoord moet minimaal {MIN_PASSWORD_LENGTH} tekens zijn.")
    try:
        return await hash_password_async(password)
    except HashBusy:
        raise server_busy() from None


async def password_matches(db: DB, user: User, password: str, *, ip: str | None = None,
                           paused: bool = False) -> bool:
    """Lockout-aware password check, used by login, password change and admin-role pairing.

    Raises 429 while the account is locked (without checking the password) or when all hashing slots
    are busy. A wrong password counts towards the lockout; the caller must commit."""
    now = datetime.now(UTC)
    attempts = User.__table__
    failed, until = user.failed_logins, user.locked_until
    if paused:
        attempts = table("attempts", column("id"), column("failed_logins"), column("locked_until"), schema="shc_pause")
        await db.execute(text("""INSERT INTO shc_pause.attempts (id,failed_logins,locked_until)
            SELECT id,failed_logins,locked_until FROM users WHERE id=:id ON CONFLICT DO NOTHING"""), {"id": user.id})
        failed, until = (await db.execute(select(attempts.c.failed_logins, attempts.c.locked_until)
                                         .where(attempts.c.id == user.id).with_for_update())).one()
    if until and until > now:
        raise too_many((until - now).total_seconds())
    try:
        ok = await verify_password_async(user.password_hash, password)
    except HashBusy:
        raise server_busy() from None
    if ok:
        if failed or until:
            await db.execute(update(attempts).where(attempts.c.id == user.id)
                             .values(failed_logins=0, locked_until=None))
        return True
    failures = (
        await db.execute(
            update(attempts)
            .where(attempts.c.id == user.id)
            .values(failed_logins=attempts.c.failed_logins + 1)
            .returning(attempts.c.failed_logins)
        )
    ).scalar_one()
    lock = lockout_seconds(failures, get_settings().login_max_attempts)
    if lock:
        until = now + timedelta(seconds=lock)
        await db.execute(update(attempts).where(attempts.c.id == user.id).values(locked_until=until))
        record = login_event if paused else audit
        await record(db, user.username, "user_locked", user.username, failures=failures, seconds=lock, ip=ip)
    return False


async def _start_session(db: DB, user: User, request: Request, response: Response) -> dict:
    s = get_settings()
    secure = s.cookie_secure_for(request.url.scheme)
    token = new_token()
    csrf = secrets.token_urlsafe(24)
    db.add(
        WebSession(
            id=token_hash(token),
            user_id=user.id,
            csrf_token=csrf,
            expires_at=datetime.now(UTC) + timedelta(hours=s.session_hours),
        )
    )
    await db.execute(delete(WebSession).where(WebSession.expires_at < datetime.now(UTC)))
    await db.commit()
    max_age = s.session_hours * 3600
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=max_age,
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/",
    )
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        max_age=max_age,
        httponly=False,
        secure=secure,
        samesite="strict",
        path="/",
    )
    return {"user": user_view(user), "csrf_token": csrf}


@router.get("/status")
async def status(request: Request, db: DB) -> dict:
    count = (await db.execute(select(func.count()).select_from(User))).scalar_one()
    user = None
    try:
        from ..deps import current_principal

        p = await current_principal(request, db)
        user = user_view(p.user)
    except Exception:  # not logged in
        user = None
    return {"setup_required": count == 0, "user": user}


@router.post("/setup")
async def setup(body: Credentials, request: Request, response: Response, db: DB) -> dict:
    # Serialize concurrent setup attempts.
    await db.execute(select(func.pg_advisory_xact_lock(42_4242)))
    if (await db.execute(select(func.count()).select_from(User))).scalar_one() > 0:
        raise api_error(409, "setup_done", "Er bestaat al een beheerder. Log in.")
    user = User(
        username=body.username,
        password_hash=await hash_new_password(body.password),
        role="admin",
        password_changed_at=datetime.now(UTC),
    )
    db.add(user)
    await db.flush()
    await audit(db, body.username, "setup_admin", ip=client_ip(request))
    return await _start_session(db, user, request, response)


@router.post("/login")
async def login(body: Credentials, request: Request, response: Response, db: DB) -> dict:
    pause = await locked_pause(db, shared=True)
    if logins_closed(pause):
        raise api_error(409, "source_stopped", "De bronregistratie is afgesloten voor de overstap.")
    if pause and not await db.scalar(text("SELECT to_regclass('shc_pause.attempts') IS NOT NULL")):
        await login_journal(db)
    record = login_event if pause else audit
    ip = client_ip(request)
    if _attempts.blocked(ip):
        raise too_many(_attempts.retry_after(ip))
    user = (await db.execute(select(User).where(User.username == body.username))).scalar_one_or_none()
    ok = False
    if user is None or user.disabled:
        try:
            await dummy_verify_async()  # same cost as a real check: do not reveal which usernames exist
        except HashBusy:
            raise server_busy() from None
    else:
        ok = await password_matches(db, user, body.password, ip=ip, paused=bool(pause))
    if not ok:
        _attempts.hit(ip)
        await record(db, body.username, "login_failed", ip=ip)
        await db.commit()
        raise api_error(401, "auth_required", "Gebruikersnaam of wachtwoord klopt niet.")
    assert user is not None
    await record(db, user.username, "login", ip=ip)
    return await _start_session(db, user, request, response)


async def sole_admin(db: DB) -> User | None:
    """The only admin account, or None when there are zero or several (disabled admins count too)."""
    admins = (await db.execute(select(User).where(User.role == "admin").limit(2))).scalars().all()
    return admins[0] if len(admins) == 1 and not admins[0].disabled else None


async def issue_recovery_code(db: DB) -> str:
    """New one-time code for the only admin; replaces an earlier one. The caller commits and shows the
    code only to the person at the terminal. Raises LookupError without exactly one active admin."""
    await db.execute(select(func.pg_advisory_xact_lock(42_4243)))
    user = await sole_admin(db)
    if user is None:
        raise LookupError("not exactly one admin")
    code = new_recovery_code()
    expires = datetime.now(UTC) + RECOVERY_TTL
    # Upsert, not merge: an issue during a redeem must not fail on a row the redeem just deleted.
    await set_setting(db, RECOVERY_KEY, {
        "hash": token_hash(code), "user_id": str(user.id), "expires": expires.isoformat(), "failed": 0})
    await audit(db, "shell", "recovery_code_issued", user.username, expires=expires.isoformat())
    return code


class Recovery(BaseModel):
    code: str = Field(min_length=1, max_length=64)
    new_password: str = Field(min_length=1, max_length=256)


def _bad_code() -> HTTPException:
    return api_error(401, "recovery_invalid", "De herstelcode klopt niet of is verlopen. Maak zo nodig een nieuwe.")


@router.post("/recover")
async def recover(body: Recovery, request: Request, db: DB) -> dict:
    """Set a new password for the only admin with the one-time code from `shc-api herstelcode`. The code
    works once, for 15 minutes and for 50 wrong tries (5 per address); all sessions and phones of the admin
    are revoked."""
    ip = client_ip(request)
    if _recovery_attempts.blocked(ip):
        raise too_many(_recovery_attempts.retry_after(ip))
    if len(body.new_password) < MIN_PASSWORD_LENGTH:
        raise api_error(422, "validation_error", f"Wachtwoord moet minimaal {MIN_PASSWORD_LENGTH} tekens zijn.")
    row = await db.get(Setting, RECOVERY_KEY, with_for_update=True)
    state = row.value.get("v") if row else None
    if not state or datetime.fromisoformat(state["expires"]) <= datetime.now(UTC):
        _recovery_attempts.hit(ip)
        if row:
            await db.delete(row)
            await db.commit()
        raise _bad_code()
    if not hmac.compare_digest(token_hash(normalize_recovery_code(body.code)), state["hash"]):
        _recovery_attempts.hit(ip)
        failed = state["failed"] + 1
        if failed >= RECOVERY_MAX_ATTEMPTS:
            await db.delete(row)
        else:
            row.value = {"v": {**state, "failed": failed}}
        await audit(db, "herstelcode", "recovery_failed", failures=failed, ip=ip)
        await db.commit()
        raise _bad_code()
    user = await sole_admin(db)
    await db.delete(row)  # one use, also when refused below
    if user is None or str(user.id) != state["user_id"]:
        await audit(db, "herstelcode", "recovery_refused", ip=ip)
        await db.commit()
        raise api_error(409, "recovery_not_sole_admin",
                        "Herstel met een herstelcode kan alleen bij precies één beheerder.")
    user.password_hash = await hash_new_password(body.new_password)
    user.password_changed_at = datetime.now(UTC)
    user.failed_logins, user.locked_until = 0, None
    ended, revoked = await revoke_access(db, user.id, reason="password_recovered")
    await audit(db, "herstelcode", "password_recovered", user.username, sessions=ended, phones_revoked=revoked, ip=ip)
    await db.commit()
    return {"sessions_ended": ended, "phones_revoked": revoked}


@router.post("/logout", status_code=204)
async def logout(request: Request, response: Response, db: DB, p: Auth) -> Response:
    cookie = request.cookies.get(SESSION_COOKIE)
    if cookie:
        sid = token_hash(cookie)
        await db.execute(delete(WebSession).where(WebSession.id == sid))
        await publish_auth_revoked(db, reason="logout", session_ids=[sid])
        await db.commit()
    response.status_code = 204
    secure = get_settings().cookie_secure_for(request.url.scheme)
    response.delete_cookie(SESSION_COOKIE, path="/", secure=secure, httponly=True, samesite="strict")
    response.delete_cookie(CSRF_COOKIE, path="/", secure=secure, samesite="strict")
    return response


@router.get("/me")
async def me(p: Auth) -> dict:
    return {
        **user_view(p.user),
        "via": p.via,
        "client_role": p.client_role,
        "is_admin": p.is_admin,
        "can_control": p.can_control,
        "password_changed_at": p.user.password_changed_at,
    }


class PasswordChange(BaseModel):
    old_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)
    keep_phones: bool = False


@router.post("/password")
async def change_password(body: PasswordChange, request: Request, db: DB, p: Auth) -> dict:
    """Change your own password. Logs out all your other web sessions and revokes your paired phones
    (unless ``keep_phones``); the session or phone making the change stays signed in."""
    user = await db.get(User, p.user.id, with_for_update=True)
    assert user is not None
    if not await password_matches(db, user, body.old_password, ip=client_ip(request)):
        await db.commit()  # keep the failure count
        raise api_error(403, "wrong_password", "Je huidige wachtwoord klopt niet.")
    if body.new_password == body.old_password:
        raise api_error(422, "validation_error", "Kies een ander wachtwoord dan je huidige.")
    user.password_hash = await hash_new_password(body.new_password)
    user.password_changed_at = datetime.now(UTC)
    user.failed_logins, user.locked_until = 0, None
    ended, revoked = await revoke_access(
        db,
        user.id,
        reason="password_changed",
        sessions=True,
        phones=not body.keep_phones,
        keep_session=p.session_id,
        keep_client=p.client_id,
    )
    await audit(db, p.actor, "password_changed", user.username, sessions=ended, phones_revoked=revoked)
    await db.commit()
    return {"sessions_ended": ended, "phones_revoked": revoked}
