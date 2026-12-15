from functools import lru_cache
from pathlib import Path
from tempfile import NamedTemporaryFile

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

CISCO_ISE_ACCOUNTING = "cisco-ise-jsonl"
CISCO_ISE_ANC = "cisco-ise-anc"
ISE_ENDPOINTS_CHECKPOINT = "cisco-ise-endpoints"
MAX_ISE_ENDPOINT_TIMEOUT_MINUTES = 1440


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str = "postgresql+psycopg://bandwidth:bandwidth@127.0.0.1:5432/bandwidth"
    cookie_secure: bool = True
    session_hours: int = Field(default=8, ge=1, le=24)
    admin_api_token: str = ""
    accounting_source: str = "mock"
    accounting_file: str = ""
    accounting_poll_interval_seconds: int | None = Field(default=None, ge=1, le=3600)
    ise_endpoint_timeout_minutes: int = Field(default=90, ge=1, le=MAX_ISE_ENDPOINT_TIMEOUT_MINUTES)
    ise_mode: str = "mock"
    ise_live_adapter: str = "contract"
    ise_base_url: str = ""
    ise_connect_ip: str = ""
    ise_username: str = ""
    ise_password: str = ""
    ise_credentials_file: str = "data/ise-credentials.json"
    ise_ca_bundle: str = ""
    ise_contract_file: str = ""
    ise_timeout_seconds: float = Field(default=5, gt=0, le=30)
    ise_manage_syslog: bool = False
    ise_syslog_bind: str = ""
    worker_interval_seconds: int = Field(default=5, ge=1, le=3600)
    enforcement_max_attempts: int = Field(default=5, ge=1, le=10)

    @property
    def accounting_poll_seconds(self) -> int:
        return self.accounting_poll_interval_seconds or self.worker_interval_seconds

    @property
    def enforcement_adapter(self) -> str:
        if self.ise_mode == "live" and self.ise_live_adapter == CISCO_ISE_ANC:
            return CISCO_ISE_ANC
        return self.ise_mode


@lru_cache
def settings() -> Settings:
    return Settings()


def write_private_file(path: Path, content: bytes, *, replace: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(content)
        if replace:
            temp_path.replace(path)
        else:
            path.hardlink_to(temp_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
