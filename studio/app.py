import os
import threading
import time
from collections import deque
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from studio import library
from studio.agents import AgentError, AgentNotFound, AgentStore
from studio.artwork import ArtworkService
from studio.artwork import preview as artwork_preview
from studio.artwork import provider_options as artwork_provider_options
from studio.artwork import routing_status as artwork_routing
from studio.knowledge import KnowledgeError, KnowledgeStore
from studio.models import (
    AgentEvaluateInput,
    AgentInput,
    AgentVersionInput,
    ArtworkJobInput,
    ArtworkPreviewInput,
    DocumentInput,
    KnowledgeDocumentInput,
    ProjectInput,
    RollbackInput,
    RunInput,
)
from studio.security import SecurityMiddleware
from studio.store import Store, timestamp
from studio.telemetry import export_enabled


def provider_options_for(provider: str, purpose: str) -> dict:
    from studio.artwork import provider_options

    return provider_options(provider, purpose)


def create_app(db_path=None, runner=None, knowledge_db=None, agents_db=None):
    token = os.getenv("STUDIO_API_TOKEN", "")
    if os.getenv("STUDIO_ENV", "local") == "production" and len(token) < 32:
        raise ValueError("Production requires STUDIO_API_TOKEN with at least 32 characters.")
    app = FastAPI(title="AI Production Studio", version="0.1.0", docs_url=None, redoc_url=None)
    app.add_middleware(SecurityMiddleware, token=token)
    hosts = ["localhost", "127.0.0.1", "[::1]", "testserver"]
    hosts.extend(h.strip() for h in os.getenv("STUDIO_ALLOWED_HOSTS", "").split(",") if h.strip())
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)
    store = Store(db_path or os.getenv("STUDIO_DB_PATH", "data/studio.db"))
    app.state.store = store
    if knowledge_db is None:
        knowledge_db = (
            str(Path(db_path).with_name("knowledge.db"))
            if db_path
            else os.getenv("STUDIO_KNOWLEDGE_DB", "data/knowledge.db")
        )
    app.state.knowledge = KnowledgeStore(knowledge_db)
    if agents_db is None:
        agents_db = (
            str(Path(db_path).with_name("agents.db"))
            if db_path
            else os.getenv("STUDIO_AGENTS_DB", "data/agents.db")
        )
    app.state.agents = AgentStore(agents_db)
    app.state.artwork = ArtworkService()
    app.state.run_slots = threading.BoundedSemaphore(2)
    run_times = deque()
    rate_lock = threading.Lock()

    @app.get("/api/health")
    def health():
        return {
            "status": "ok",
            "mode": "live-enabled" if settings()["live_enabled"] else "local",
            "version": "0.1.0",
        }

    @app.get("/api/settings")
    def settings():
        return {
            "live_enabled": os.getenv("STUDIO_ENABLE_LIVE", "false").lower() == "true",
            "model": os.getenv("STUDIO_MODEL", "studio-default"),
            "telemetry_enabled": export_enabled(),
            "authentication_required": bool(token),
        }

    @app.get("/api/projects")
    def projects():
        return {"items": store.projects()}

    @app.post("/api/projects", status_code=201)
    def create_project(body: ProjectInput):
        return store.create_project(body.name, body.description)

    def require_project(project_id):
        if not store.project_exists(project_id):
            raise HTTPException(404, "Workspace not found.")

    @app.get("/api/projects/{project_id}/documents")
    def documents(project_id: str):
        require_project(project_id)
        return {"items": store.documents(project_id)}

    @app.post("/api/projects/{project_id}/documents", status_code=201)
    def create_document(project_id: str, body: DocumentInput):
        require_project(project_id)
        try:
            return store.create_document(project_id, body.title, body.content)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.delete("/api/projects/{project_id}/documents/{document_id}", status_code=204)
    def delete_document(project_id: str, document_id: str):
        require_project(project_id)
        if not store.delete_document(project_id, document_id):
            raise HTTPException(404, "Document not found.")
        return Response(status_code=204)

    @app.get("/api/projects/{project_id}/runs")
    def runs(project_id: str):
        require_project(project_id)
        return {"items": store.runs(project_id)}

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str):
        item = store.run(run_id)
        if item is None:
            raise HTTPException(404, "Run not found.")
        return item

    @app.get("/api/runs/{run_id}/export")
    def export_run(run_id: str):
        item = get_run(run_id)
        return JSONResponse(
            item, headers={"Content-Disposition": f'attachment; filename="run-{item["id"]}.json"'}
        )

    @app.post("/api/projects/{project_id}/runs", status_code=201)
    def create_run(project_id: str, body: RunInput):
        require_project(project_id)
        if body.mode == "live" and (not settings()["live_enabled"] or not body.allow_paid):
            raise HTTPException(
                403, "Live calls require STUDIO_ENABLE_LIVE=true and explicit paid-call consent."
            )
        if not app.state.run_slots.acquire(blocking=False):
            raise HTTPException(429, "Two runs are already active. Retry after they finish.")
        try:
            with rate_lock:
                now = time.monotonic()
                while run_times and run_times[0] < now - 60:
                    run_times.popleft()
                if len(run_times) >= 30:
                    raise HTTPException(429, "Run limit reached: 30 per minute for this studio.")
                run_times.append(now)
            executor = runner
            if executor is None:
                from studio.engine import execute_run

                knowledge_db = str(app.state.knowledge.path)

                def executor(prompt, documents, **kwargs):
                    kwargs["knowledge_db"] = knowledge_db
                    return execute_run(prompt, documents, **kwargs)

            started = time.perf_counter()
            try:
                result = executor(
                    body.prompt,
                    store.documents(project_id),
                    mode=body.mode,
                    engine=body.engine,
                    top_k=body.top_k,
                    reference=body.reference,
                    allow_paid=body.allow_paid,
                )
            except Exception:
                # Exception text can contain provider credentials or submitted content.
                result = {
                    "status": "failed",
                    "output": None,
                    "evaluations": [],
                    "guardrails": {"passed": False, "detail": "Execution failed."},
                    "steps": [],
                    "trace_id": None,
                    "error": "Execution failed. Check server dependency/configuration diagnostics.",
                }
            item = {
                **result,
                "id": uuid4().hex,
                "project_id": project_id,
                "prompt": body.prompt,
                "mode": body.mode,
                "engine": body.engine,
                "created_at": timestamp(),
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            }
            return store.save_run(item)
        finally:
            app.state.run_slots.release()

    @app.get("/api/local/models")
    def local_models():
        from . import ollama

        try:
            return {"reachable": True, **ollama.list_models()}
        except ollama.OllamaError as exc:
            return {"reachable": False, "models": [], "running": [], "error": str(exc)}

    @app.get("/api/knowledge/documents")
    def knowledge_documents():
        return {"items": app.state.knowledge.documents()}

    @app.post("/api/knowledge/documents", status_code=201)
    def create_knowledge_document(body: KnowledgeDocumentInput):
        source_ref = body.source_ref or str(uuid4())
        try:
            return app.state.knowledge.index_document(body.source_type, source_ref, body.title, body.text)
        except KnowledgeError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/knowledge/search")
    def knowledge_search(
        query: str = Query(min_length=1),
        top_k: int = Query(5, ge=1, le=50),
        mode: str = "hybrid",
    ):
        try:
            return app.state.knowledge.search(query, top_k=top_k, mode=mode)
        except KnowledgeError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/knowledge/stats")
    def knowledge_stats():
        return app.state.knowledge.stats()

    @app.delete("/api/knowledge/documents/{document_id}", status_code=204)
    def delete_knowledge_document(document_id: str):
        if not app.state.knowledge.delete_document(document_id):
            raise HTTPException(404, "Document not found.")
        return Response(status_code=204)

    def _agent_error(exc: AgentError) -> HTTPException:
        if isinstance(exc, AgentNotFound):
            return HTTPException(404, str(exc))
        return HTTPException(400, str(exc))

    @app.get("/api/agents")
    def agents():
        return {"items": app.state.agents.list_agents()}

    @app.post("/api/agents", status_code=201)
    def create_agent(body: AgentInput):
        try:
            return app.state.agents.create_agent(
                body.name,
                description=body.description,
                responsibility=body.responsibility,
                system_prompt=body.system_prompt,
                personality=body.personality,
                model_config=body.model_settings,
                tools=body.tools,
                knowledge_sources=body.knowledge_sources,
                evaluation_datasets=body.evaluation_datasets,
            )
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.get("/api/agents/{agent_id}")
    def show_agent(agent_id: str):
        try:
            return app.state.agents.get_agent(agent_id)
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.get("/api/agents/{agent_id}/versions")
    def agent_versions(agent_id: str):
        try:
            return {"items": app.state.agents.versions(agent_id)}
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.post("/api/agents/{agent_id}/versions", status_code=201)
    def propose_agent_version(agent_id: str, body: AgentVersionInput):
        try:
            return app.state.agents.propose_version(
                agent_id,
                system_prompt=body.system_prompt,
                personality=body.personality,
                model_config=body.model_settings,
                tools=body.tools,
                knowledge_sources=body.knowledge_sources,
                notes=body.notes,
            )
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.post("/api/agents/{agent_id}/versions/{version_id}/approve")
    def approve_agent_version(agent_id: str, version_id: str):
        try:
            return app.state.agents.approve_version(agent_id, version_id)
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.post("/api/agents/{agent_id}/rollback")
    def rollback_agent_version(agent_id: str, body: RollbackInput):
        try:
            return app.state.agents.rollback(agent_id, body.version_id)
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.post("/api/agents/{agent_id}/archive")
    def archive_agent(agent_id: str):
        try:
            return app.state.agents.archive_agent(agent_id)
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.post("/api/agents/{agent_id}/evaluate", status_code=201)
    def evaluate_agent(agent_id: str, body: AgentEvaluateInput):
        try:
            return app.state.agents.evaluate(
                agent_id,
                body.dataset,
                engine=body.engine,
                mode=body.mode,
                top_k=body.top_k,
                knowledge_db=str(app.state.knowledge.path),
                allow_paid=body.allow_paid,
            )
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.get("/api/agents/{agent_id}/runs")
    def agent_runs(agent_id: str):
        try:
            return {"items": app.state.agents.runs(agent_id)}
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.get("/api/agent-runs/{run_id}")
    def agent_run(run_id: str):
        try:
            return app.state.agents.get_run(run_id)
        except AgentError as exc:
            raise _agent_error(exc) from None

    @app.delete("/api/agents/{agent_id}", status_code=204)
    def delete_agent(agent_id: str):
        try:
            if not app.state.agents.delete_agent(agent_id):
                raise AgentNotFound("Agent not found.")
        except AgentError as exc:
            raise _agent_error(exc) from None
        return Response(status_code=204)

    @app.get("/api/summary")
    def summary():
        return store.summary()

    @app.get("/api/integrations")
    def integrations():
        from studio.engine import integration_catalog

        items = integration_catalog()
        return {"items": items, "total": len(items)}

    @app.get("/api/artwork/routing")
    def artwork_routes() -> dict:
        return artwork_routing()

    @app.post("/api/artwork/preview")
    def artwork_preview_route(body: ArtworkPreviewInput) -> dict:
        try:
            return artwork_preview(
                kind=body.kind,
                style=body.style,
                purpose=body.purpose,
                provider=body.provider,
                owner="studio-local",
                fallback_for=body.fallback_for,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.post("/api/artwork/jobs", status_code=202)
    def artwork_jobs_create(body: ArtworkJobInput) -> dict:
        if not body.consent:
            raise HTTPException(403, "Explicit image-generation consent is required")
        payload = {
            "kind": body.kind,
            "style": body.style,
            "purpose": body.purpose,
            "provider": body.provider,
            "fallback_for": body.fallback_for,
            "prompt": body.prompt,
            "template": "studio-image-preview-1",
            "prompt_hash": body.prompt_hash,
            **artwork_provider_options(body.provider, body.purpose),
        }
        try:
            return app.state.artwork.enqueue(
                owner="studio-local",
                payload=payload,
                idempotency_key=body.idempotency_key,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None

    @app.get("/api/artwork/jobs/{job_id}")
    def artwork_job_status(job_id: str) -> dict | None:
        result = app.state.artwork.get("studio-local", job_id)
        if result is None:
            raise HTTPException(404, "Artwork job not found.")
        return result

    @app.get("/api/artwork/jobs/{job_id}/image")
    def artwork_job_image(job_id: str) -> Response:
        data = app.state.artwork.asset("studio-local", job_id)
        if data is None:
            raise HTTPException(404, "Artwork image is not available yet.")
        return Response(
            content=data,
            media_type="image/png",
            headers={"Content-Disposition": f'attachment; filename="studio-{job_id}.png"'},
        )

    @app.get("/api/artwork/usage")
    def artwork_usage() -> dict:
        return app.state.artwork.usage()

    @app.get("/api/library/status")
    def library_status() -> dict:
        try:
            return library.status()
        except library.LibraryError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/library/search")
    def library_search(query: str = "", limit: int = 10) -> dict:
        try:
            return library.search(query, limit=limit)
        except library.LibraryError as exc:
            raise HTTPException(400, str(exc)) from None

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static, check_dir=False), name="static")

    @app.get("/")
    def index():
        return FileResponse(static / "index.html")

    return app


app = create_app()
