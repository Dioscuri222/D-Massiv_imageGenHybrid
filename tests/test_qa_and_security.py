"""
Automated QA & Security Audit Test Suite for D-Massiv ImageGen Hybrid.
Runs in-process against FastAPI ASGI without requiring a GPU or downloading model weights.

Run:
    python -m unittest discover -s tests -v
"""
import asyncio
import base64
import inspect
import io
import json
import os
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image


PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = PROJECT_ROOT / "Backend"
FRONTEND_DIR = PROJECT_ROOT / "frontend"


def _ensure_mock_ml_modules():
    """Install lightweight mocks for torch and diffusers if not installed locally."""
    if "torch" not in sys.modules:
        torch_mod = types.ModuleType("torch")

        class OutOfMemoryError(RuntimeError):
            pass

        class _NullContext:
            def __enter__(self):
                return None

            def __exit__(self, exc_type, exc, tb):
                return False

        class _Generator:
            def __init__(self, device="cpu"):
                self.device = device
                self.seed = None

            def manual_seed(self, seed):
                self.seed = seed
                return self

        class _DeviceProps:
            total_memory = 4 * (1024 ** 3)

        cuda_mod = types.ModuleType("torch.cuda")
        cuda_mod.OutOfMemoryError = OutOfMemoryError
        cuda_mod.is_available = lambda: False
        cuda_mod.empty_cache = MagicMock()
        cuda_mod.synchronize = MagicMock()
        cuda_mod.memory_allocated = lambda idx=0: int(1.5 * (1024 ** 3))
        cuda_mod.memory_reserved = lambda idx=0: int(2.0 * (1024 ** 3))
        cuda_mod.get_device_properties = lambda idx=0: _DeviceProps()
        cuda_mod.get_device_name = lambda idx=0: "Mock RTX 2050 4GB"

        torch_mod.cuda = cuda_mod
        torch_mod.float16 = "float16"
        torch_mod.float32 = "float32"
        torch_mod.inference_mode = lambda: _NullContext()
        torch_mod.Generator = _Generator

        sys.modules["torch"] = torch_mod
        sys.modules["torch.cuda"] = cuda_mod

    if "diffusers" not in sys.modules:
        diffusers_mod = types.ModuleType("diffusers")

        class _DummyPipeline:
            @classmethod
            def from_pretrained(cls, *args, **kwargs):
                return MagicMock()

        class _DummyScheduler:
            @classmethod
            def from_config(cls, config):
                return MagicMock()

        diffusers_mod.StableDiffusionPipeline = _DummyPipeline
        diffusers_mod.DPMSolverMultistepScheduler = _DummyScheduler
        sys.modules["diffusers"] = diffusers_mod


_ensure_mock_ml_modules()

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import torch  # noqa: E402
import pipeline  # noqa: E402
import server  # noqa: E402


def asgi_request(app, method: str, path: str, headers=None, json_body=None):
    """Minimal zero-dependency in-process ASGI HTTP requester."""
    raw_headers = []
    body_bytes = b""
    if json_body is not None:
        body_bytes = json.dumps(json_body).encode("utf-8")
        raw_headers.append((b"content-type", b"application/json"))
        raw_headers.append((b"content-length", str(len(body_bytes)).encode("ascii")))

    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 8000),
    }

    sent = {"body_sent": False}
    response_status = None
    response_headers = {}
    response_body = bytearray()

    async def receive():
        if not sent["body_sent"]:
            sent["body_sent"] = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal response_status
        if message["type"] == "http.response.start":
            response_status = message["status"]
            for hk, hv in message.get("headers", []):
                response_headers[hk.decode("latin-1").lower()] = hv.decode("latin-1")
        elif message["type"] == "http.response.body":
            response_body.extend(message.get("body", b""))

    asyncio.run(app(scope, receive, send))

    text = response_body.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text) if text else None
    except json.JSONDecodeError:
        parsed = None

    return {
        "status": response_status,
        "headers": response_headers,
        "text": text,
        "json": parsed,
    }


class MockDiffusersPipe:
    """Fake StableDiffusionPipeline that produces a real PIL Image of requested size."""

    def __init__(self, side_effect=None):
        self.side_effect = side_effect
        self.calls = []

    def __call__(self, prompt, negative_prompt=None, num_inference_steps=20,
                 guidance_scale=7.0, width=512, height=512, generator=None):
        self.calls.append({
            "prompt": prompt,
            "negative_prompt": negative_prompt,
            "steps": num_inference_steps,
            "cfg_scale": guidance_scale,
            "width": width,
            "height": height,
        })
        if self.side_effect:
            raise self.side_effect
        img = Image.new("RGB", (width, height), color=(42, 128, 200))
        return types.SimpleNamespace(images=[img])


class BaseAppTestCase(unittest.TestCase):
    def setUp(self):
        self.valid_key = server.DEFAULT_API_KEY
        self._orig_keys = dict(server.VALID_API_KEYS)
        server.VALID_API_KEYS.clear()
        server.VALID_API_KEYS[self.valid_key] = {
            "device_name": "test-default",
            "created_at": "2026-12-07T00:00:00",
        }
        self.mock_pipe = MockDiffusersPipe()
        pipeline.pipe = self.mock_pipe
        pipeline.current_model_key = "sd-1.5"
        pipeline.current_model_id = pipeline.MODEL_REGISTRY["sd-1.5"]["id"]
        pipeline.model_loading = False
        if pipeline.model_load_lock.locked():
            pipeline.model_load_lock.release()

    def tearDown(self):
        server.VALID_API_KEYS.clear()
        server.VALID_API_KEYS.update(self._orig_keys)
        pipeline.model_loading = False
        if pipeline.model_load_lock.locked():
            pipeline.model_load_lock.release()


class GroupAFunctionalQATests(BaseAppTestCase):
    """Grup A: Matriks QA Dasar (13 tests)."""

    def test_tc01_protected_endpoints_reject_missing_or_invalid_api_key(self):
        for method, path, body in [
            ("GET", "/api/status", None),
            ("POST", "/api/generate", {"prompt": "a cat"}),
            ("POST", "/api/switch-model", {"model_key": "sd-1.5"}),
        ]:
            r_missing = asgi_request(server.app, method, path, json_body=body)
            self.assertEqual(r_missing["status"], 401, f"{method} {path} should reject missing key")

            r_wrong = asgi_request(
                server.app, method, path, headers={"X-API-Key": "wrong-key"}, json_body=body
            )
            self.assertEqual(r_wrong["status"], 401, f"{method} {path} should reject wrong key")

    def test_tc01b_valid_api_key_via_x_api_key_and_bearer(self):
        r1 = asgi_request(server.app, "GET", "/api/status", headers={"X-API-Key": self.valid_key})
        self.assertEqual(r1["status"], 200)
        self.assertEqual(r1["json"]["status"], "healthy")

        r2 = asgi_request(
            server.app,
            "GET",
            "/api/status",
            headers={"Authorization": f"Bearer {self.valid_key}"},
        )
        self.assertEqual(r2["status"], 200)
        self.assertEqual(r2["json"]["status"], "healthy")

    def test_tc02_frontend_status_fetch_has_12s_abort_timeout(self):
        app_js = (FRONTEND_DIR / "app.js").read_text(encoding="utf-8")
        status_idx = app_js.index("/api/status")
        snippet = app_js[max(0, status_idx - 500):status_idx + 250]
        self.assertIn("AbortController", snippet)
        self.assertIn("12000", snippet)
        self.assertIn("signal", snippet)

    def test_tc03_generate_rejects_invalid_resolution(self):
        r_non_mult8 = asgi_request(
            server.app,
            "POST",
            "/api/generate",
            headers={"X-API-Key": self.valid_key},
            json_body={"prompt": "a cat", "width": 510, "height": 512},
        )
        self.assertEqual(r_non_mult8["status"], 400)

        r_over_max = asgi_request(
            server.app,
            "POST",
            "/api/generate",
            headers={"X-API-Key": self.valid_key},
            json_body={"prompt": "a cat", "width": 1024, "height": 1024},
        )
        self.assertEqual(r_over_max["status"], 400)
        self.assertEqual(len(self.mock_pipe.calls), 0)

    def test_tc04_generate_returns_503_when_loading_or_unloaded(self):
        pipeline.model_loading = True
        r_loading = asgi_request(
            server.app,
            "POST",
            "/api/generate",
            headers={"X-API-Key": self.valid_key},
            json_body={"prompt": "a cat"},
        )
        self.assertEqual(r_loading["status"], 503)

        pipeline.model_loading = False
        pipeline.pipe = None
        r_unloaded = asgi_request(
            server.app,
            "POST",
            "/api/generate",
            headers={"X-API-Key": self.valid_key},
            json_body={"prompt": "a cat"},
        )
        self.assertEqual(r_unloaded["status"], 503)

    def test_tc05_switch_model_returns_409_when_loading_or_locked(self):
        pipeline.model_loading = True
        r1 = asgi_request(
            server.app,
            "POST",
            "/api/switch-model",
            headers={"X-API-Key": self.valid_key},
            json_body={"model_key": "dreamshaper-8"},
        )
        self.assertEqual(r1["status"], 409)

        pipeline.model_loading = False
        pipeline.model_load_lock.acquire()
        try:
            r2 = asgi_request(
                server.app,
                "POST",
                "/api/switch-model",
                headers={"X-API-Key": self.valid_key},
                json_body={"model_key": "dreamshaper-8"},
            )
            self.assertEqual(r2["status"], 409)
        finally:
            pipeline.model_load_lock.release()

    def test_tc05b_switch_model_rejects_unknown_model_key(self):
        r = asgi_request(
            server.app,
            "POST",
            "/api/switch-model",
            headers={"X-API-Key": self.valid_key},
            json_body={"model_key": "nonexistent-model"},
        )
        self.assertEqual(r["status"], 400)

    def test_tc05c_switch_model_skips_reload_when_already_active(self):
        r = asgi_request(
            server.app,
            "POST",
            "/api/switch-model",
            headers={"X-API-Key": self.valid_key},
            json_body={"model_key": "sd-1.5"},
        )
        self.assertEqual(r["status"], 200)
        self.assertFalse(r["json"]["was_reloaded"])

    def test_tc06_cuda_oom_clears_cache_and_returns_500(self):
        pipeline.pipe = MockDiffusersPipe(side_effect=torch.cuda.OutOfMemoryError("CUDA OOM"))
        mock_empty_cache = MagicMock()
        with patch.object(torch.cuda, "is_available", return_value=True), \
             patch.object(torch.cuda, "empty_cache", mock_empty_cache):
            r = asgi_request(
                server.app,
                "POST",
                "/api/generate",
                headers={"X-API-Key": self.valid_key},
                json_body={"prompt": "a cybernetic cat"},
            )
        self.assertEqual(r["status"], 500)
        mock_empty_cache.assert_called_once()

    def test_fn01_root_endpoint(self):
        r = asgi_request(server.app, "GET", "/")
        self.assertEqual(r["status"], 200)
        self.assertEqual(r["json"]["status"], "online")
        self.assertEqual(r["json"]["current_model"], "sd-1.5")

    def test_fn02_list_models_returns_5_registered_models(self):
        r = asgi_request(server.app, "GET", "/api/models")
        self.assertEqual(r["status"], 200)
        self.assertEqual(r["json"]["total"], 5)
        self.assertEqual(len(r["json"]["models"]), 5)

    def test_fn03_generate_happy_path_returns_valid_base64_png_512x768(self):
        r = asgi_request(
            server.app,
            "POST",
            "/api/generate",
            headers={"X-API-Key": self.valid_key},
            json_body={"prompt": "cyberpunk rooftop", "width": 512, "height": 768, "steps": 15},
        )
        self.assertEqual(r["status"], 200)
        self.assertTrue(r["json"]["success"])
        raw_png = base64.b64decode(r["json"]["image_base64"])
        img = Image.open(io.BytesIO(raw_png))
        self.assertEqual(img.format, "PNG")
        self.assertEqual(img.size, (512, 768))

    def test_fn04_pydantic_bounds_validation(self):
        invalid_payloads = [
            {"prompt": "cat", "steps": 0},
            {"prompt": "cat", "steps": 51},
            {"prompt": "cat", "cfg_scale": 0.5},
            {"prompt": "cat", "cfg_scale": 21.0},
            {"prompt": "cat", "width": 128},
            {"prompt": "cat", "height": 2048},
        ]
        for payload in invalid_payloads:
            r = asgi_request(
                server.app,
                "POST",
                "/api/generate",
                headers={"X-API-Key": self.valid_key},
                json_body=payload,
            )
            self.assertEqual(r["status"], 422, f"Expected 422 for payload {payload}")


class GroupBSecurityAuditTests(BaseAppTestCase):
    """Grup B: Temuan Security Audit (5 tests)."""

    def test_sec01_api_key_creation_must_require_authentication(self):
        r_unauth = asgi_request(
            server.app,
            "POST",
            "/api/key",
            json_body={"device_name": "attacker"},
        )
        self.assertEqual(r_unauth["status"], 401)

        r_auth = asgi_request(
            server.app,
            "POST",
            "/api/key",
            headers={"X-API-Key": self.valid_key},
            json_body={"device_name": "trusted-client"},
        )
        self.assertEqual(r_auth["status"], 200)
        self.assertTrue(r_auth["json"]["api_key"].startswith("sk-local-"))

    def test_sec02_frontend_must_not_hardcode_api_key_secret(self):
        app_js = (FRONTEND_DIR / "app.js").read_text(encoding="utf-8")
        self.assertNotIn("HybridCloud", app_js)
        server_py = (BACKEND_DIR / "server.py").read_text(encoding="utf-8")
        self.assertNotIn('"HybridCloud"', server_py)

    def test_sec03_cors_must_not_allow_arbitrary_origin_with_credentials(self):
        r = asgi_request(
            server.app,
            "OPTIONS",
            "/api/status",
            headers={
                "Origin": "https://evil-attacker.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        acao = r["headers"].get("access-control-allow-origin", "")
        acac = r["headers"].get("access-control-allow-credentials", "").lower()
        self.assertNotEqual(acao, "https://evil-attacker.example")
        self.assertNotEqual(acac, "true")

        r_hf = asgi_request(
            server.app,
            "OPTIONS",
            "/api/status",
            headers={
                "Origin": "https://dmassiv-demo.hf.space",
                "Access-Control-Request-Method": "GET",
            },
        )
        self.assertEqual(
            r_hf["headers"].get("access-control-allow-origin"),
            "https://dmassiv-demo.hf.space",
        )
        self.assertNotEqual(r_hf["headers"].get("access-control-allow-credentials", "").lower(), "true")

    def test_sec04_generate_error_must_not_leak_internal_exception_details(self):
        secret_path = r"C:\Users\SecretAdmin\AppData\Local\secret_weights.bin"
        pipeline.pipe = MockDiffusersPipe(side_effect=RuntimeError(f"Failed reading {secret_path}"))
        r = asgi_request(
            server.app,
            "POST",
            "/api/generate",
            headers={"X-API-Key": self.valid_key},
            json_body={"prompt": "a cat"},
        )
        self.assertEqual(r["status"], 500)
        self.assertNotIn(secret_path, r["text"])
        self.assertNotIn("SecretAdmin", r["text"])

    def test_sec05_verify_api_key_uses_constant_time_compare(self):
        src = inspect.getsource(server.verify_api_key)
        self.assertIn("compare_digest", src)


class GroupCQualityMaintainabilityTests(BaseAppTestCase):
    """Grup C: Temuan Quality Assurance, Concurrency & Maintainability (4 tests)."""

    def test_qa01_generate_rejects_empty_and_whitespace_prompt(self):
        for bad_prompt in ["", "   ", "\t\n  "]:
            r = asgi_request(
                server.app,
                "POST",
                "/api/generate",
                headers={"X-API-Key": self.valid_key},
                json_body={"prompt": bad_prompt},
            )
            self.assertIn(r["status"], (400, 422), f"Blank prompt {bad_prompt!r} must be rejected")
        self.assertEqual(len(self.mock_pipe.calls), 0)

    def test_qa02_generate_respects_model_load_lock(self):
        pipeline.model_load_lock.acquire()
        try:
            r = asgi_request(
                server.app,
                "POST",
                "/api/generate",
                headers={"X-API-Key": self.valid_key},
                json_body={"prompt": "a cat"},
            )
            self.assertIn(r["status"], (409, 503))
            self.assertEqual(len(self.mock_pipe.calls), 0)
        finally:
            pipeline.model_load_lock.release()

    def test_qa03_frontend_generate_fetch_has_abort_timeout(self):
        app_js = (FRONTEND_DIR / "app.js").read_text(encoding="utf-8")
        gen_idx = app_js.index("/api/generate")
        snippet = app_js[max(0, gen_idx - 400):gen_idx + 450]
        self.assertIn("AbortController", snippet)
        self.assertIn("signal", snippet)
        self.assertTrue(
            re.search(r"data\.latency_seconds\s*\?\?\s*totalClientSeconds", app_js),
            "Should use nullish coalescing (??) for latency_seconds",
        )

    def test_qa04_server_delegates_to_pipeline_public_api(self):
        server_py = (BACKEND_DIR / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("pipeline._load_pipeline", server_py)
        for fn_name in [
            "pipeline.init_default_model",
            "pipeline.get_pipeline_status",
            "pipeline.get_registered_models",
            "pipeline.switch_model_pipeline",
            "pipeline.run_inference",
        ]:
            self.assertIn(fn_name, server_py, f"server.py should delegate to {fn_name}")


if __name__ == "__main__":
    unittest.main()
