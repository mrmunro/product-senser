from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    gemini_api_key: str = ""
    gemini_stt_model: str = "gemini-3.5-flash-lite"
    gemini_router_model: str = "gemini-3.5-flash-lite"
    gemini_interviewer_model: str = "gemini-3.5-flash"
    gemini_evaluator_model: str = "gemini-3.5-flash"

    # Gemini 3.5 / 4 thinking levels (MINIMAL | LOW | MEDIUM | HIGH | XHIGH)
    gemini_stt_thinking_level: str = "MINIMAL"
    gemini_router_thinking_level: str = "MINIMAL"
    gemini_interviewer_thinking_level: str = "LOW"
    gemini_deepdive_thinking_level: str = "MEDIUM"
    gemini_evaluator_thinking_level: str = "HIGH"

    # Legacy Gemini 2.5 thinking budgets (used only if a 2.5 model is explicitly configured)
    gemini_interviewer_thinking_budget: int = 0
    gemini_deepdive_thinking_budget: int = 512
    gemini_evaluator_thinking_budget: int = 2048
    stt_timeout_seconds: float = 10.0
    llm_timeout_seconds: float = 20.0

    otel_enabled: bool = True
    otel_exporter_otlp_endpoint: str = "http://localhost:6006"
    phoenix_project_name: str = "product-sense-harness"

    elevenlabs_api_key: str = ""
    elevenlabs_voice_id: str = "JBFqnCBsd6RMkjVDRZzb"
    elevenlabs_model_id: str = "eleven_flash_v2_5"
    backend_host: str = "127.0.0.1"
    backend_port: int = 8000

    cases_dir: Path = PROJECT_ROOT / "cases"
    sessions_dir: Path = PROJECT_ROOT / "sessions"

    @property
    def demo_mode(self) -> bool:
        return not bool(self.gemini_api_key and self.gemini_api_key.strip())

    @property
    def elevenlabs_configured(self) -> bool:
        return bool(self.elevenlabs_api_key and self.elevenlabs_api_key.strip())


settings = Settings()
