"""All limits and settings. Each value can come from an environment variable or the .env file."""

from functools import lru_cache
from typing import Literal

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    openai_api_key: SecretStr = SecretStr("")
    openai_model: str = "gpt-6-luna"
    openai_reasoning_effort: Literal["none", "minimal", "low", "medium", "high"] | None = "medium"
    openai_timeout_s: float = 30
    price_input_per_million: float = 0.10
    price_output_per_million: float = 0.50

    database_url: str = "postgresql://docpointer:docpointer@localhost:5433/docpointer"

    max_file_bytes: int = 5 * 1024 * 1024
    max_pages: int = 3
    max_pixels: int = 20_000_000
    max_fields: int = 20
    max_words: int = 3000  # a dense page has about 700
    check_below_score: float = 0.80
    ocr_threads: int = -1  # -1 = one for each processor. Set the real number in a container with a CPU limit.

    runs_per_ip_per_hour: int = 10
    runs_per_day: int = 100
    active_jobs_per_ip: int = 2
    uploads_per_ip: int = 2  # at the same time
    max_uploads: int = 8  # at the same time, for all clients
    upload_timeout_s: float = 30
    max_queued_jobs: int = 20
    allowed_origin: str = ""  # address of a web page on another host, for example https://name.github.io
    trusted_proxy_hops: int = 0  # number of proxies in front of the API that add to X-Forwarded-For

    job_timeout_s: int = 60
    file_timeout_s: int = 10  # to open the file and draw its pages
    max_attempts: int = 2  # each try can send two paid requests
    job_memory_mb: int = 600  # that one job can add to the pipeline process, on Linux. 0 = no limit
    retry_base_s: float = 2
    result_ttl_s: int = 3600

    @field_validator("allowed_origin")
    @classmethod
    def _without_slash(cls, value: str) -> str:
        return value.rstrip("/")  # a browser sends the origin without a slash


@lru_cache
def get_settings() -> Settings:
    return Settings()
