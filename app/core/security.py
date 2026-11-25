"""Cryptographic security, password hashing, JWT auth, and Fernet broker credential vault."""

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import os
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
import jwt
from jwt import InvalidTokenError

_MIN_JWT_SECRET_LEN = 32
_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


class SecurityConfigError(ValueError):
  """Raised when required cryptographic configuration is missing or invalid."""


def hash_password(password: str) -> str:
  """Hash a plaintext password using scrypt with a random 16-byte salt."""
  if not password:
    raise ValueError("Password must not be empty.")
  salt = os.urandom(16)
  digest = hashlib.scrypt(
      password.encode("utf-8"),
      salt=salt,
      n=_SCRYPT_N,
      r=_SCRYPT_R,
      p=_SCRYPT_P,
      dklen=_SCRYPT_DKLEN,
  )
  return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
  """Verify a plaintext password against a stored scrypt hash in constant time."""
  if not password or not stored_hash:
    return False
  try:
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
      return False
    n = int(parts[1])
    r = int(parts[2])
    p = int(parts[3])
    salt = bytes.fromhex(parts[4])
    expected = bytes.fromhex(parts[5])
    computed = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=len(expected),
    )
    return hmac.compare_digest(computed, expected)
  except Exception:
    return False


def _get_jwt_secret() -> str:
  secret = os.environ.get("ALPHATRADE_JWT_SECRET", "").strip()
  if not secret or len(secret) < _MIN_JWT_SECRET_LEN:
    raise SecurityConfigError(
        f"ALPHATRADE_JWT_SECRET must be set and at least {_MIN_JWT_SECRET_LEN} characters long."
    )
  return secret


def create_access_token(user_id: int, email: str, role: str, expires_hours: int = 24) -> str:
  """Create a signed HS256 JWT containing user identity, role, iat, and exp claims."""
  secret = _get_jwt_secret()
  now = datetime.now(timezone.utc)
  payload: dict[str, Any] = {
      "sub": str(user_id),
      "user_id": int(user_id),
      "email": email,
      "role": role,
      "iat": int(now.timestamp()),
      "exp": int((now + timedelta(hours=expires_hours)).timestamp()),
  }
  return jwt.encode(payload, secret, algorithm="HS256")


def decode_access_token(token: str) -> dict[str, Any]:
  """Verify signature and expiration of an HS256 JWT and return its claims."""
  if not token:
    raise InvalidTokenError("Missing access token.")
  secret = _get_jwt_secret()
  return jwt.decode(
      token,
      secret,
      algorithms=["HS256"],
      options={"require": ["exp", "iat", "sub", "role"]},
  )


def _get_fernet() -> Fernet:
  key = os.environ.get("ALPHATRADE_CREDENTIAL_KEY", "").strip()
  if not key:
    raise SecurityConfigError("ALPHATRADE_CREDENTIAL_KEY must be set.")
  try:
    return Fernet(key.encode("utf-8"))
  except Exception as exc:
    raise SecurityConfigError("ALPHATRADE_CREDENTIAL_KEY is not a valid Fernet key.") from exc


def encrypt_broker_credentials(payload: dict[str, Any]) -> str:
  """Encrypt broker credentials dict with Fernet; fails closed if key is missing/invalid."""
  fernet = _get_fernet()
  raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
  return fernet.encrypt(raw).decode("utf-8")


def decrypt_broker_credentials(token: str) -> dict[str, Any]:
  """Decrypt Fernet-encrypted broker credentials; fails closed on invalid key or ciphertext."""
  fernet = _get_fernet()
  try:
    decrypted = fernet.decrypt(token.encode("utf-8"))
    data = json.loads(decrypted.decode("utf-8"))
  except InvalidToken as exc:
    raise SecurityConfigError("Unable to decrypt broker credentials with configured key.") from exc
  if not isinstance(data, dict):
    raise SecurityConfigError("Decrypted broker credentials payload is malformed.")
  return data
