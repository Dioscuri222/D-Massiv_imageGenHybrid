"""
Backend API Server Module
Menangani HTTP API endpoint, autentikasi API Key, dan koneksi CORS untuk Frontend (Hugging Face).
"""
import os
import io
import sys
import time
import base64
import secrets
import traceback
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Optional, Dict, Any

# Set utf-8 encoding for Windows console compatibility
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

# Pastikan folder Backend ada di sys.path saat dijalankan dari root project
BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from fastapi import FastAPI, HTTPException, Security, Header, status
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
import pipeline

# ==============================================================================
# ENVIRONMENT & SERVER CONFIGURATION (NETWORK ENGINEER)
# ==============================================================================
_env_api_key = os.getenv("LOCAL_API_KEY", "").strip()
DEFAULT_API_KEY = _env_api_key or f"sk-local-{secrets.token_urlsafe(24)}"
MAX_API_KEYS = int(os.getenv("MAX_API_KEYS", 20))
PORT = int(os.getenv("PORT", 8000))
ENABLE_DOCS = os.getenv("ENABLE_DOCS", "false").strip().lower() in ("1", "true", "yes")
startup_time = time.time()

_default_origins = (
    "http://localhost:3000,http://localhost:5500,http://localhost:7860,"
    "http://localhost:8000,http://127.0.0.1:3000,http://127.0.0.1:5500,"
    "http://127.0.0.1:7860,http://127.0.0.1:8000"
)
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", _default_origins).split(",")
    if origin.strip() and origin.strip() != "*"
]
# Dukungan untuk *.vercel.app
ALLOWED_ORIGIN_REGEX = os.getenv(
    "ALLOWED_ORIGIN_REGEX",
    r"^https://[a-zA-Z0-9-]+\.(hf\.space|vercel\.app)$"
)

# Registered API Keys store
VALID_API_KEYS: Dict[str, Dict[str, Any]] = {
    DEFAULT_API_KEY: {
        "device_name": "default-local-key",
        "created_at": datetime.now().isoformat()
    }
}


# ==============================================================================
# STARTUP LIFESPAN (BACKEND ENGINEER)
# ==============================================================================
def load_initial_pipeline() -> None:
    """Load model default saat server pertama kali start."""
    print("🚀 Initializing Local Inference Engine v2.0...")
    print(f"🔑 Active API Key: {DEFAULT_API_KEY}")
    success = pipeline.init_default_model()
    if not success:
        print("⚠️ Initial model load failed. Server is running but generation is unavailable.")
        print("   Use POST /api/switch-model to try loading a different model.")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_initial_pipeline()
    yield


app = FastAPI(
    title="D-Massiv ImageGen Hybrid API",
    description="Backend inferensi lokal berbasis GPU untuk WebUI Hugging Face Spaces — mendukung hot-swap model",
    version="2.0.0",
    docs_url="/docs" if ENABLE_DOCS else None,
    redoc_url="/redoc" if ENABLE_DOCS else None,
    openapi_url="/openapi.json" if ENABLE_DOCS else None,
    lifespan=lifespan,
)

# Izinkan akses terbatas dari Frontend Hugging Face Spaces & localhost (tanpa credentials wildcard)
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_origin_regex=ALLOWED_ORIGIN_REGEX,
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "Authorization", "ngrok-skip-browser-warning"],
)


# ==============================================================================
# AUTH (NETWORK ENGINEER)
# ==============================================================================
def verify_api_key(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    authorization: Optional[str] = Header(None)
) -> str:
    """Verifikasi Custom API Key dari Header X-API-Key atau Authorization Bearer (constant-time)."""
    token = x_api_key
    if not token and authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            token = parts[1]

    is_valid = bool(token) and any(
        secrets.compare_digest(token, registered_key)
        for registered_key in list(VALID_API_KEYS.keys())
    )
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="401 Unauthorized: Invalid or missing API Key"
        )
    return token


# ==============================================================================
# REQUEST / RESPONSE MODELS (NETWORK & BACKEND ENGINEER)
# ==============================================================================
class ApiKeyRequest(BaseModel):
    device_name: str = Field("remote-client", min_length=1, max_length=64)


class GenerationRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000, description="Prompt teks untuk pembuatan gambar")
    negative_prompt: str = Field("", max_length=1000, description="Teks negatif prompt")
    steps: int = Field(20, ge=1, le=50, description="Jumlah langkah inferensi")
    cfg_scale: float = Field(7.0, ge=1.0, le=20.0, description="Guidance scale")
    width: int = Field(512, ge=256, le=1024, description="Lebar gambar")
    height: int = Field(512, ge=256, le=1024, description="Tinggi gambar")
    seed: Optional[int] = Field(None, description="Random seed untuk reproduksibilitas")

    @field_validator("prompt")
    @classmethod
    def prompt_must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Prompt tidak boleh kosong atau hanya berisi spasi.")
        return cleaned


class SwitchModelRequest(BaseModel):
    model_key: str = Field(..., min_length=1, max_length=64, description="Key model dari registry (misal: 'sd-1.5', 'dreamshaper-8')")


# ==============================================================================
# ENDPOINTS (NETWORK & BACKEND ENGINEER)
# ==============================================================================
@app.get("/")
def root():
    return {
        "service": "Hybrid Image Generation - Local GPU Backend",
        "version": "2.0.0",
        "status": "online",
        "current_model": pipeline.current_model_key or "none",
        "model_loading": pipeline.model_loading,
        "uptime_seconds": round(time.time() - startup_time, 2),
        "docs_url": "/docs" if ENABLE_DOCS else None
    }


@app.post("/api/key")
def generate_api_key(
    request: ApiKeyRequest,
    api_key: str = Security(verify_api_key)
):
    """Menghasilkan Custom API Key baru untuk client (wajib autentikasi API Key aktif)."""
    if len(VALID_API_KEYS) >= MAX_API_KEYS:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Batas maksimum API Key aktif ({MAX_API_KEYS}) telah tercapai."
        )

    new_key = f"sk-local-{secrets.token_urlsafe(16)}"
    VALID_API_KEYS[new_key] = {
        "device_name": request.device_name.strip(),
        "created_at": datetime.now().isoformat()
    }
    return {
        "success": True,
        "api_key": new_key,
        "message": f"API Key created for {request.device_name.strip()}"
    }


@app.get("/api/status")
def get_status(api_key: str = Security(verify_api_key)):
    """Cek kesehatan backend, ketersediaan GPU, status model, dan VRAM (Wajib API Key valid)."""
    status_data = pipeline.get_pipeline_status()
    return {
        "status": "healthy",
        **status_data,
        "active_api_keys": len(VALID_API_KEYS),
    }


@app.get("/api/models")
def list_models():
    """
    Daftar semua model yang tersedia di registry, beserta info mana yang sedang aktif.
    Endpoint ini bersifat publik (tanpa API key) agar mudah di-query.
    """
    models = pipeline.get_registered_models()
    return {
        "models": models,
        "current_model_key": pipeline.current_model_key,
        "total": len(models),
    }


@app.post("/api/switch-model")
def switch_model(
    request: SwitchModelRequest,
    api_key: str = Security(verify_api_key),
):
    """
    Hot-swap model inferensi melalui modul pipeline.
    """
    try:
        return pipeline.switch_model_pipeline(request.model_key)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": str(e),
                "available_models": list(pipeline.MODEL_REGISTRY.keys()),
                "hint": "Gunakan GET /api/models untuk melihat daftar lengkap.",
            }
        )
    except pipeline.PipelineBusyError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e)
        )
    except MemoryError:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={
                "error": "Gagal memuat model yang diminta.",
                "hint": "Periksa log konsol backend untuk detail error. "
                        "Kemungkinan VRAM tidak cukup atau model tidak tersedia.",
            }
        )


@app.post("/api/generate")
def generate_image(
    request: GenerationRequest,
    api_key: str = Security(verify_api_key)
):
    """
    Endpoint utama inferensi gambar dengan GPU lokal.
    Mengembalikan gambar dalam format Base64 PNG beserta metrik latensi.
    """
    try:
        image, metadata = pipeline.run_inference(
            prompt=request.prompt,
            negative_prompt=request.negative_prompt,
            steps=request.steps,
            cfg_scale=request.cfg_scale,
            width=request.width,
            height=request.height,
            seed=request.seed,
        )

        # Konversi output gambar ke Base64 PNG
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        img_str = base64.b64encode(buffer.getvalue()).decode("utf-8")

        return JSONResponse({
            "success": True,
            "image_base64": img_str,
            **metadata,
            "timestamp": datetime.now().isoformat()
        })

    except pipeline.PipelineNotReadyError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(e)
        )
    except pipeline.PipelineBusyError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e)
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e)
        )
    except MemoryError as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(e)
        )
    except Exception:
        traceback.print_exc()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal inference error. Check backend logs."
        )


if __name__ == "__main__":
    import uvicorn
    print(f"Starting server on http://0.0.0.0:{PORT}")
    uvicorn.run(app, host="0.0.0.0", port=PORT)
