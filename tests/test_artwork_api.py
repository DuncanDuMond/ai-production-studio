import json
import struct
import time
import zlib

import httpx
import pytest
from fastapi.testclient import TestClient

from studio.app import create_app


def png_bytes(size=1024, color=(10, 20, 30)):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + bytes(color) * size for _ in range(size))
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 9))
        + chunk(b"IEND", b"")
    )


class FakeComfy:
    def __init__(self, image: bytes):
        self.image = image
        self.prompts = 0
        self._prompt_id = "0123456789abcdef-1234-5678-9abc-def012345678"
        self.captured: dict[str, str] = {}

    def transport(self):
        image = self.image

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/prompt":
                body = json.loads(request.content)
                prefix = body["prompt"]["9"]["inputs"]["filename_prefix"]
                job_id = prefix.removeprefix("studio_")
                self.captured["job_id"] = job_id
                # The provider requires the returned prompt id to match the job id.
                return httpx.Response(200, json={"prompt_id": job_id})
            if path == "/system_stats":
                return httpx.Response(200, json={"system": {}})
            if path == "/models/checkpoints":
                return httpx.Response(200, json=[{"name": "sd_xl_base_1.0.safetensors"}])
            if path.startswith("/history/"):
                job_id = path.rsplit("/", 1)[-1]
                entry = {
                    "status": {"status_str": "success", "completed": True},
                    "outputs": {
                        "9": {
                            "images": [
                                {"filename": f"studio_{job_id}_00001_.png", "subfolder": "", "type": "output"}
                            ]
                        }
                    },
                }
                return httpx.Response(200, json={job_id: entry})
            if path == "/view":
                return httpx.Response(200, content=image, headers={"content-type": "image/png"})
            return httpx.Response(404)

        return httpx.MockTransport(handler)


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(db_path=tmp_path / "db.sqlite")) as value:
        yield value
    # The artwork worker is a daemon thread; stop it so it cannot outlive the test.
    from studio.app import app as module_app

    service = getattr(module_app.state, "artwork", None)
    if service is not None and service._worker is not None:
        service._worker.join(timeout=1)


def test_artwork_preview_is_consent_bound_and_local_only(client):
    preview = client.post(
        "/api/artwork/preview",
        json={
            "kind": "chart",
            "style": "recommended",
            "purpose": "final",
            "provider": "comfyui",
        },
    ).json()
    assert preview["provider"] == "comfyui"
    assert preview["prompt_hash"]
    assert preview["reserved_cents"] == 0
    assert "symbolic artwork" in preview["prompt"]
    assert (
        client.post(
            "/api/artwork/preview",
            json={
                "kind": "chart",
                "provider": "openai_images",
            },
        ).status_code
        == 422
    )


def test_artwork_job_completes_with_fake_comfyui(client, monkeypatch):
    fake = FakeComfy(png_bytes())
    monkeypatch.setattr(
        "studio.artwork.ComfyUIProvider._client",
        lambda self: httpx.AsyncClient(base_url=self.url, transport=fake.transport(), timeout=5),
    )
    preview = client.post(
        "/api/artwork/preview",
        json={
            "kind": "chart",
            "style": "outrun",
            "purpose": "final",
            "provider": "comfyui",
        },
    ).json()
    response = client.post(
        "/api/artwork/jobs",
        json={
            **{
                key: preview[key] for key in ("kind", "style", "purpose", "provider", "prompt", "prompt_hash")
            },
            "idempotency_key": "test-job-0001",
            "consent": True,
        },
    )
    assert response.status_code == 202
    job_id = response.json()["id"]
    for _ in range(100):
        status = client.get(f"/api/artwork/jobs/{job_id}").json()
        if status["status"] == "completed":
            break
        time.sleep(0.05)
    assert status["status"] == "completed"
    assert status["provider"] == "comfyui"
    assert status["output_hash"]
    image = client.get(f"/api/artwork/jobs/{job_id}/image")
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/png"
    assert image.content.startswith(b"\x89PNG")


def test_artwork_job_requires_consent(client):
    preview = client.post(
        "/api/artwork/preview",
        json={
            "kind": "chart",
            "purpose": "final",
            "provider": "comfyui",
        },
    ).json()
    response = client.post(
        "/api/artwork/jobs",
        json={
            **{
                key: preview[key] for key in ("kind", "style", "purpose", "provider", "prompt", "prompt_hash")
            },
            "idempotency_key": "test-job-0002",
            "consent": False,
        },
    )
    assert response.status_code == 403


def test_artwork_usage_and_routing_are_public_but_paid_is_off(client):
    assert client.get("/api/artwork/routing").json()["automatic_fallback"] is False
    assert client.get("/api/artwork/usage").json()["invoice_verified"] is False


def test_library_status_requires_configuration(client, monkeypatch):
    monkeypatch.delenv("STUDIO_ESOTERIC_LIBRARY", raising=False)
    response = client.get("/api/library/status")
    assert response.status_code == 400
    assert "not configured" in response.text


def test_openai_fallback_requires_local_construction_and_consent(client):
    preview = client.post(
        "/api/artwork/preview",
        json={
            "kind": "chart",
            "purpose": "final",
            "provider": "openai_images",
            "fallback_for": "local-job-0001",
        },
    ).json()
    assert preview["provider"] == "openai_images"
    assert preview["fallback_for"] == "local-job-0001"
    response = client.post(
        "/api/artwork/jobs",
        json={
            **{
                key: preview[key] for key in ("kind", "style", "purpose", "provider", "prompt", "prompt_hash")
            },
            "idempotency_key": "test-job-0003",
            "consent": True,
        },
    )
    assert response.status_code == 422
    assert "disabled or consent is stale" in response.text
