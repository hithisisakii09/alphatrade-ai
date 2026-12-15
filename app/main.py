"""FastAPI entrypoint for AlphaTrade AI v2.0."""

from contextlib import asynccontextmanager
import os
from pathlib import Path
import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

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
# CORS
# ---------------------------------------------------------------------------
_raw_origins = os.environ.get(
    "ALPHATRADE_CORS_ORIGINS",
    "http://localhost:8000,http://127.0.0.1:8000,http://localhost:8080,http://127.0.0.1:8080",
)
_allowed_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()]
if "*" in _allowed_origins:
  raise RuntimeError("Wildcard '*' in ALPHATRADE_CORS_ORIGINS is prohibited when allow_credentials=True.")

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
    allow_methods=["GET", "POST", "PUT"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)

app.include_router(router)

_assets_dir = Path(__file__).resolve().parents[1] / "frontend" / "assets"
if _assets_dir.is_dir():
  app.mount("/assets", StaticFiles(directory=str(_assets_dir)), name="frontend-assets")

if __name__ == "__main__":
  port = int(os.environ.get("PORT", "8000"))
  host = os.environ.get("HOST", "127.0.0.1")
  uvicorn.run("app.main:app", host=host, port=port, reload=False)
