"""Multi-user authentication and encrypted Angel One credential vault router."""

from collections import deque
import math
import os
import secrets
import threading
import time
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel

from app.api.deps import _SessionLocal, require_api_key
from app.core.database import UserBrokerCredentialRecord, UserRecord, utc_now
from app.core.security import (
    SecurityConfigError,
    create_access_token,
    encrypt_broker_credentials,
    hash_password,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["Authentication & Vault"])
SESSION_COOKIE_NAME = "alphatrade_session"


def _cookie_security_attrs(request: Request) -> tuple[bool, str]:
  """Return (secure, samesite) for local PAPER vs cross-site HTTPS production."""
  host = (request.url.hostname or "").lower()
  is_local_paper = (
      os.environ.get("ALPHATRADE_EXECUTION_MODE", "PAPER").strip().upper() == "PAPER"
      and host in ("localhost", "127.0.0.1", "testserver")
  )
  if is_local_paper:
    return False, "lax"
  return True, "none"


def _set_session_cookie(response: Response, request: Request, token: str) -> None:
  """Attach signed JWT in an HttpOnly cookie (SameSite=Lax locally, SameSite=None; Secure in prod)."""
  secure, samesite = _cookie_security_attrs(request)
  response.set_cookie(
      key=SESSION_COOKIE_NAME,
      value=token,
      httponly=True,
      secure=secure,
      samesite=samesite,
      path="/",
      max_age=86400,
  )


class RegisterRequest(BaseModel):
  email: str
  password: str


class LoginRequest(BaseModel):
  email: str
  password: str


class BrokerCredentialsRequest(BaseModel):
  client_code: str
  api_key: str
  pin: str
  totp_secret: str
  broker: str = "ANGEL_ONE"


_DUMMY_PASSWORD_HASH = hash_password("alphatrade-timing-dummy-password")


class _SlidingWindowRateLimiter:
  """Thread-safe in-memory per-IP sliding-window rate limiter."""

  def __init__(self, window_sec: float = 60.0):
    self.window_sec = window_sec
    self._buckets: dict[str, deque[float]] = {}
    self._lock = threading.Lock()

  def check_and_record(self, key: str, max_requests: int) -> tuple[bool, int]:
    if max_requests <= 0:
      return True, 0
    now = time.monotonic()
    cutoff = now - self.window_sec
    with self._lock:
      bucket = self._buckets.get(key)
      if bucket is None:
        bucket = deque()
        self._buckets[key] = bucket
      while bucket and bucket[0] <= cutoff:
        bucket.popleft()
      if len(bucket) >= max_requests:
        retry_after = max(1, math.ceil(self.window_sec - (now - bucket[0])))
        return False, retry_after
      bucket.append(now)
      return True, 0

  def clear(self) -> None:
    with self._lock:
      self._buckets.clear()


_auth_rate_limiter = _SlidingWindowRateLimiter(window_sec=60.0)


def reset_auth_rate_limiter() -> None:
  """Clear all in-memory auth rate-limit buckets (used by tests)."""
  _auth_rate_limiter.clear()


def _get_client_ip(request: Request) -> str:
  xff = request.headers.get("X-Forwarded-For", "").strip()
  if xff:
    return xff.split(",")[0].strip() or "unknown"
  if request.client and request.client.host:
    return request.client.host
  return "unknown"


def _enforce_auth_rate_limit(request: Request, action: str, env_var: str, default_limit: int) -> None:
  raw = os.environ.get(env_var, str(default_limit)).strip()
  try:
    limit = int(raw)
  except ValueError:
    limit = default_limit
  if limit <= 0:
    return
  ip = _get_client_ip(request)
  allowed, retry_after = _auth_rate_limiter.check_and_record(f"{action}:{ip}", limit)
  if not allowed:
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many authentication attempts. Please retry later.",
        headers={"Retry-After": str(retry_after)},
    )


@router.post("/register", status_code=status.HTTP_201_CREATED)
def register_user(payload: RegisterRequest, request: Request, response: Response):
  """Register a new user in PAPER mode; OWNER role requires ALPHATRADE_OWNER_EMAIL + bootstrap secret."""
  _enforce_auth_rate_limit(request, "register", "ALPHATRADE_AUTH_RATE_LIMIT_REGISTER", 5)
  email_norm = (payload.email or "").strip().lower()
  if "@" not in email_norm or len(email_norm) < 5:
    raise HTTPException(status_code=400, detail="Valid email address is required.")
  if not payload.password or len(payload.password) < 8:
    raise HTTPException(status_code=400, detail="Password must be at least 8 characters.")
  if len(payload.password) > 128:
    raise HTTPException(status_code=400, detail="Password must be at most 128 characters.")

  with _SessionLocal() as db:
    existing = db.query(UserRecord).filter(UserRecord.email == email_norm).first()
    if existing is not None:
      raise HTTPException(status_code=409, detail="An account with this email already exists.")

    owner_email = os.environ.get("ALPHATRADE_OWNER_EMAIL", "").strip().lower()
    expected_bootstrap = os.environ.get("ALPHATRADE_API_KEY", "").strip()
    supplied_bootstrap = (
        request.headers.get("X-Bootstrap-Secret")
        or request.headers.get("X-API-Key")
        or ""
    ).strip()
    assigned_role = "USER"
    if (
        owner_email
        and email_norm == owner_email
        and expected_bootstrap
        and supplied_bootstrap
        and secrets.compare_digest(supplied_bootstrap.encode(), expected_bootstrap.encode())
    ):
      existing_owner = db.query(UserRecord).filter(UserRecord.role == "OWNER").first()
      if existing_owner is None:
        assigned_role = "OWNER"

    user = UserRecord(
        email=email_norm,
        password_hash=hash_password(payload.password),
        role=assigned_role,
        execution_mode="PAPER",
        is_active=True,
        created_at_utc=utc_now(),
    )
    db.add(user)
    db.commit()
    try:
      token = create_access_token(user_id=int(user.id), email=user.email, role=user.role)
      _set_session_cookie(response, request, token)
    except SecurityConfigError:
      pass
    return {
        "id": user.id,
        "email": user.email,
        "role": user.role,
        "execution_mode": user.execution_mode,
    }


@router.post("/login")
def login_user(payload: LoginRequest, request: Request, response: Response):
  """Authenticate user credentials and issue a signed HS256 JWT."""
  _enforce_auth_rate_limit(request, "login", "ALPHATRADE_AUTH_RATE_LIMIT_LOGIN", 10)
  email_norm = (payload.email or "").strip().lower()
  pwd = payload.password or ""
  if len(pwd) > 128:
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")
  with _SessionLocal() as db:
    user = db.query(UserRecord).filter(UserRecord.email == email_norm).first()
    if user is None or not getattr(user, "is_active", True):
      verify_password(pwd, _DUMMY_PASSWORD_HASH)
      raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")
    if not verify_password(pwd, user.password_hash):
      raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid email or password.")

    try:
      token = create_access_token(user_id=int(user.id), email=user.email, role=user.role)
    except SecurityConfigError as exc:
      raise HTTPException(status_code=500, detail=str(exc)) from exc

    _set_session_cookie(response, request, token)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": {
            "id": user.id,
            "email": user.email,
            "role": user.role,
            "execution_mode": user.execution_mode,
        },
    }


@router.post("/logout")
def logout_session(response: Response, request: Request):
  """Clear the HttpOnly session cookie with matching SameSite/Secure attributes."""
  secure, samesite = _cookie_security_attrs(request)
  response.delete_cookie(key=SESSION_COOKIE_NAME, path="/", secure=secure, samesite=samesite)
  return {"status": "SIGNED_OUT"}


@router.get("/me", dependencies=[Depends(require_api_key)])
def get_current_user(request: Request):
  """Return the authenticated user profile and broker credential status."""
  principal = getattr(request.state, "auth_principal", None) or {}
  if principal.get("auth_type") != "jwt":
    return {
        "auth_type": principal.get("auth_type", "api_key"),
        "role": principal.get("role", "OPERATOR"),
        "execution_mode": os.environ.get("ALPHATRADE_EXECUTION_MODE", "PAPER"),
        "broker_configured": False,
    }

  user_id = principal.get("user_id")
  with _SessionLocal() as db:
    user = db.query(UserRecord).filter(UserRecord.id == user_id).first()
    if user is None:
      raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User account not found.")
    cred = db.query(UserBrokerCredentialRecord).filter(UserBrokerCredentialRecord.user_id == user_id).first()
    return {
        "id": user.id,
        "email": user.email,
        "role": user.role,
        "execution_mode": user.execution_mode,
        "broker_configured": cred is not None,
    }


@router.put("/broker-credentials", dependencies=[Depends(require_api_key)])
def save_broker_credentials(payload: BrokerCredentialsRequest, request: Request):
  """Encrypt and store per-user Angel One credentials without echoing plaintext secrets."""
  principal = getattr(request.state, "auth_principal", None) or {}
  if principal.get("auth_type") != "jwt" or principal.get("user_id") is None:
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="User JWT authentication is required to store broker credentials.",
    )

  fields = {
      "client_code": (payload.client_code or "").strip(),
      "api_key": (payload.api_key or "").strip(),
      "pin": (payload.pin or "").strip(),
      "totp_secret": (payload.totp_secret or "").strip(),
  }
  if any(not v for v in fields.values()):
    raise HTTPException(status_code=400, detail="client_code, api_key, pin, and totp_secret are all required.")

  try:
    encrypted = encrypt_broker_credentials(fields)
  except SecurityConfigError as exc:
    raise HTTPException(status_code=500, detail=str(exc)) from exc

  user_id = int(principal["user_id"])
  broker_norm = (payload.broker or "ANGEL_ONE").strip().upper()
  now = utc_now()

  with _SessionLocal() as db:
    existing = db.query(UserBrokerCredentialRecord).filter(UserBrokerCredentialRecord.user_id == user_id).first()
    if existing is not None:
      existing.broker = broker_norm
      existing.encrypted_blob = encrypted
      existing.updated_at_utc = now
    else:
      db.add(
          UserBrokerCredentialRecord(
              user_id=user_id,
              broker=broker_norm,
              encrypted_blob=encrypted,
              updated_at_utc=now,
          )
      )
    db.commit()

  return {
      "configured": True,
      "broker": broker_norm,
      "updated_at_utc": now.isoformat(),
  }
