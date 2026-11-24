"""FastAPI entrypoint for AlphaTrade AI v2.0."""

from contextlib import asynccontextmanager
import os
import uvicorn
from fastapi import FastAPI, Security, HTTPException, status
from fastapi.security import APIKeyHeader
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router, startup_lifespan, shutdown_lifespan
from app.core.execution_guard import assert_safe_execution_mode

assert_safe_execution_mode()


@asynccontextmanager
async def lifespan(app: FastAPI):
  """FastAPI Lifespan: Handles system startup and shutdown cleanly."""
  startup_lifespan()
  yield
  shutdown_lifespan()


# ---------------------------------------------------------------------------
# API Key Authentication
# ---------------------------------------------------------------------------
_API_KEY = os.environ.get("ALPHATRADE_API_KEY", "").strip()
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(api_key: str | None = Security(_api_key_header)) -> None:
  """FastAPI dependency: rejects requests without a valid API key.

  If ALPHATRADE_API_KEY is not configured, the dependency is a no-op
  (open access) so local dev without secrets still works. In any
  deployment that exposes port 8000 externally, set the env var.
  """
  if not _API_KEY:
    return  # API key not configured: open access (dev/local)
  if api_key != _API_KEY:
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or missing API key. Supply X-API-Key header.",
    )


# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------
_raw_origins = os.environ.get(
    "ALPHATRADE_CORS_ORIGINS",
    "http://localhost:8000,http://127.0.0.1:8000,http://localhost:8080,http://127.0.0.1:8080",
)
_allowed_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()]

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(
    title="AlphaTrade AI v2.0 - NSE Intraday ORB Research & Paper Trading Engine",
    version="2.0.0",
    description="Deterministic quantitative research and paper-trading engine for NSE India cash equities.",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

app.include_router(router)

if __name__ == "__main__":
  port = int(os.environ.get("PORT", "8000"))
  uvicorn.run("app.main:app", host="0.0.0.0", port=port, reload=False)
