"""Unit tests for multi-user JWT auth, Fernet broker vault, and OWNER-only LIVE guard."""

from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import jwt
import pytest

from app.api import deps
from app.core.database import init_db
from app.core.security import (
    SecurityConfigError,
    create_access_token,
    decrypt_broker_credentials,
    decode_access_token,
    encrypt_broker_credentials,
    hash_password,
    verify_password,
)
from app.main import app


def test_password_hashing_and_jwt_claims(monkeypatch):
  hashed = hash_password("StrongPass123!")
  assert hashed.startswith("scrypt$")
  assert verify_password("StrongPass123!", hashed) is True
  assert verify_password("WrongPass!", hashed) is False

  # Fail closed when ALPHATRADE_JWT_SECRET is missing or < 32 chars
  monkeypatch.delenv("ALPHATRADE_JWT_SECRET", raising=False)
  with pytest.raises(SecurityConfigError):
    create_access_token(1, "u@example.com", "USER")

  monkeypatch.setenv("ALPHATRADE_JWT_SECRET", "too_short_secret")
  with pytest.raises(SecurityConfigError):
    create_access_token(1, "u@example.com", "USER")

  secret = "0123456789abcdef0123456789abcdef_secret"
  monkeypatch.setenv("ALPHATRADE_JWT_SECRET", secret)
  token = create_access_token(7, "trader@example.com", "USER", expires_hours=24)
  claims = decode_access_token(token)
  assert claims["sub"] == "7"
  assert claims["email"] == "trader@example.com"
  assert claims["role"] == "USER"
  assert "iat" in claims and "exp" in claims
  assert claims["exp"] > claims["iat"]

  # Expired token must be rejected
  expired = jwt.encode(
      {
          "sub": "7",
          "role": "USER",
          "iat": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
          "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
      },
      secret,
      algorithm="HS256",
  )
  with pytest.raises(jwt.ExpiredSignatureError):
    decode_access_token(expired)


def test_fernet_credential_encryption_roundtrip_and_fail_closed(monkeypatch):
  monkeypatch.delenv("ALPHATRADE_CREDENTIAL_KEY", raising=False)
  with pytest.raises(SecurityConfigError):
    encrypt_broker_credentials({"client_code": "A1"})

  monkeypatch.setenv("ALPHATRADE_CREDENTIAL_KEY", "not-a-valid-fernet-key")
  with pytest.raises(SecurityConfigError):
    encrypt_broker_credentials({"client_code": "A1"})

  key1 = Fernet.generate_key().decode("utf-8")
  key2 = Fernet.generate_key().decode("utf-8")
  monkeypatch.setenv("ALPHATRADE_CREDENTIAL_KEY", key1)

  payload = {
      "client_code": "C12345",
      "api_key": "angel_api_secret",
      "pin": "9876",
      "totp_secret": "JBSWY3DPEHPK3PXP",
  }
  blob = encrypt_broker_credentials(payload)
  assert "angel_api_secret" not in blob
  assert "9876" not in blob
  assert decrypt_broker_credentials(blob) == payload

  monkeypatch.setenv("ALPHATRADE_CREDENTIAL_KEY", key2)
  with pytest.raises(SecurityConfigError):
    decrypt_broker_credentials(blob)


def test_multi_user_registration_vault_and_owner_live_guard(monkeypatch):
  monkeypatch.setenv("ALPHATRADE_TESTING", "1")
  monkeypatch.setenv("ALPHATRADE_JWT_SECRET", "a_very_strong_test_jwt_secret_at_least_32_bytes")
  monkeypatch.setenv("ALPHATRADE_CREDENTIAL_KEY", Fernet.generate_key().decode("utf-8"))
  monkeypatch.setenv("ALPHATRADE_OWNER_EMAIL", "owner@alphatrade.in")
  monkeypatch.setenv("ALPHATRADE_API_KEY", "legacy_operator_key")

  _, TestSessionLocal = init_db("sqlite:///:memory:")
  monkeypatch.delitem(app.dependency_overrides, deps.require_api_key, raising=False)
  monkeypatch.delitem(app.dependency_overrides, deps.require_owner, raising=False)
  monkeypatch.setattr(deps, "_SessionLocal", TestSessionLocal)
  import app.api.auth as auth_mod
  monkeypatch.setattr(auth_mod, "_SessionLocal", TestSessionLocal)

  client = TestClient(app)

  # 1. Register regular USER
  r_user = client.post("/auth/register", json={"email": "user1@example.com", "password": "Password123!"})
  assert r_user.status_code == 201
  assert r_user.json()["role"] == "USER"
  assert r_user.json()["execution_mode"] == "PAPER"

  # 2. Register OWNER (matches ALPHATRADE_OWNER_EMAIL + bootstrap secret)
  r_owner = client.post(
      "/auth/register",
      headers={"X-Bootstrap-Secret": "legacy_operator_key"},
      json={"email": "OWNER@alphatrade.in", "password": "OwnerPass123!"},
  )
  assert r_owner.status_code == 201
  assert r_owner.json()["role"] == "OWNER"

  # 3. Login as USER and save broker credentials (must never echo plaintext secrets)
  login_user = client.post("/auth/login", json={"email": "user1@example.com", "password": "Password123!"})
  assert login_user.status_code == 200
  user_token = login_user.json()["access_token"]
  user_headers = {"Authorization": f"Bearer {user_token}"}

  vault_resp = client.put(
      "/auth/broker-credentials",
      headers=user_headers,
      json={
          "client_code": "U1001",
          "api_key": "secret_smartapi_key",
          "pin": "4321",
          "totp_secret": "TOTPSECRET123456",
      },
  )
  assert vault_resp.status_code == 200
  vault_data = vault_resp.json()
  assert vault_data["configured"] is True
  assert vault_data["broker"] == "ANGEL_ONE"
  vault_text = str(vault_data)
  assert "secret_smartapi_key" not in vault_text
  assert "4321" not in vault_text
  assert "TOTPSECRET123456" not in vault_text

  # 4. USER attempting LIVE_CASH must fail closed with 403 Forbidden
  live_attempt = client.post(
      "/system/execution-mode",
      headers=user_headers,
      json={"mode": "LIVE_CASH", "confirmation": "LIVE CASH"},
  )
  assert live_attempt.status_code == 403
  assert (
      "Owner or operator privileges" in live_attempt.json()["detail"]
      or "Non-owner accounts are restricted to PAPER mode" in live_attempt.json()["detail"]
  )

  # 5. OWNER passes the role check (reaches runtime execution-mode switch)
  login_owner = client.post("/auth/login", json={"email": "owner@alphatrade.in", "password": "OwnerPass123!"})
  assert login_owner.status_code == 200
  owner_token = login_owner.json()["access_token"]
  owner_headers = {"Authorization": f"Bearer {owner_token}"}

  called: dict[str, str] = {}

  def _fake_set_mode(mode: str):
    called["mode"] = mode
    return {"execution_mode": mode}

  import app.api.system as system_mod
  monkeypatch.setattr(system_mod, "set_runtime_execution_mode", _fake_set_mode)

  owner_attempt = client.post(
      "/system/execution-mode",
      headers=owner_headers,
      json={"mode": "LIVE_CASH", "confirmation": "LIVE CASH"},
  )
  assert owner_attempt.status_code == 200
  assert called["mode"] == "LIVE_CASH"
