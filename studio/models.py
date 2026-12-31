from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool


class ProjectInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)


class DocumentInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=50000)


class KnowledgeDocumentInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=200000)
    source_type: str = Field(default="text", min_length=1, max_length=50)
    source_ref: str | None = Field(default=None, max_length=500)


class RunInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    prompt: str = Field(min_length=1, max_length=8000)
    mode: Literal["local", "live"] = "local"
    engine: Literal["pydantic-ai", "instructor", "ollama"] = "pydantic-ai"
    top_k: int = Field(default=3, ge=1, le=10)
    reference: str = Field(default="", max_length=8000)
    allow_paid: StrictBool = False


class AgentInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=1000)
    responsibility: str = Field(default="", max_length=1000)
    system_prompt: str = Field(default="", max_length=20000)
    personality: str = Field(default="", max_length=2000)
    model_settings: dict[str, Any] = Field(default_factory=dict)
    tools: list[str] = Field(default_factory=list)
    knowledge_sources: list[str] = Field(default_factory=list)
    evaluation_datasets: list[str] = Field(default_factory=list)


class AgentVersionInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    system_prompt: str | None = Field(default=None, max_length=20000)
    personality: str | None = Field(default=None, max_length=2000)
    model_settings: dict[str, Any] | None = None
    tools: list[str] | None = None
    knowledge_sources: list[str] | None = None
    notes: str = Field(default="", max_length=1000)


class AgentEvaluateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dataset: dict[str, Any]
    engine: Literal["pydantic-ai", "instructor", "ollama"] = "pydantic-ai"
    mode: Literal["local", "live"] = "local"
    top_k: int = Field(default=3, ge=1, le=10)
    allow_paid: StrictBool = False


class RollbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: str = Field(min_length=1)


class ArtworkPreviewInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    kind: str = Field(min_length=1, max_length=2000)
    style: Literal["recommended", "outrun"] = "recommended"
    purpose: Literal["final", "preview"] = "final"
    provider: Literal["comfyui", "openai_images"] = "comfyui"
    fallback_for: str | None = Field(default=None, max_length=64)


class ArtworkJobInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    kind: str = Field(min_length=1, max_length=2000)
    style: Literal["recommended", "outrun"] = "recommended"
    purpose: Literal["final", "preview"] = "final"
    provider: Literal["comfyui", "openai_images"] = "comfyui"
    fallback_for: str | None = Field(default=None, max_length=64)
    prompt: str = Field(min_length=1, max_length=12000)
    prompt_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    idempotency_key: str = Field(min_length=12, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    consent: StrictBool
