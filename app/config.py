from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, SecretStr, StringConstraints, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$"
WorkspaceId = Annotated[str, StringConstraints(pattern=WORKSPACE_ID_PATTERN)]


class WorkspaceMember(BaseModel):
    token: SecretStr
    workspaces: set[WorkspaceId] = Field(min_length=1)
    roles: set[Literal["user", "admin", "curator", "reviewer"]] = Field(default_factory=lambda: {"user"}, min_length=1)


class Settings(BaseSettings):
    # 对应 Spring Boot 的 application.yml；环境变量优先于 .env。
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    deepseek_api_key: SecretStr = SecretStr("")
    deepseek_model: str = "deepseek-chat"
    model_timeout_seconds: float = Field(default=60, gt=0)
    agent_recursion_limit: int = Field(default=10, ge=2, le=100)
    require_approved_medical_sources: bool = False
    retrieval_mode: Literal["baseline", "hybrid", "hybrid-rerank"] = "baseline"
    retrieval_embedding_model: str = "BAAI/bge-small-zh-v1.5"
    retrieval_reranker_model: str = "BAAI/bge-reranker-v2-m3-int8"
    retrieval_model_cache_dir: Path | None = None
    retrieval_min_vector_score: float = Field(default=0.25, ge=-1, le=1)
    # Empty keeps the starter usable on an explicitly local development bind.
    # Set this before exposing the service beyond localhost.
    app_access_token: SecretStr = SecretStr("")
    default_workspace_id: WorkspaceId = "default"
    app_workspace_members: dict[str, WorkspaceMember] = Field(default_factory=dict)
    auth_database_path: Path = PROJECT_ROOT / "data/accounts.db"
    auth_cookie_secure: bool = False
    auth_allow_registration: bool = True
    auth_session_seconds: int = Field(default=43200, ge=300, le=604800)
    documents_database_path: Path = PROJECT_ROOT / "data/documents.db"
    runtime_database_path: Path = PROJECT_ROOT / "data/runtime.db"
    ingestion_directory: Path = PROJECT_ROOT / "data/ingestion"

    @model_validator(mode="after")
    def validate_workspace_tokens(self) -> Self:
        tokens = [member.token.get_secret_value().strip() for member in self.app_workspace_members.values()]
        default_token = self.app_access_token.get_secret_value().strip()
        if any(not token for token in tokens):
            raise ValueError("工作区成员令牌不能为空。")
        if len(set(tokens)) != len(tokens) or default_token in tokens:
            raise ValueError("工作区成员和默认令牌必须各不相同。")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
