"""Settings for the app, read from the environment or a
.env file at the repository root."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


@dataclass
class Settings:
    meko_api_key: str = field(default_factory=lambda: _env("MEKO_API_KEY"))
    meko_url: str = field(default_factory=lambda: _env("MEKO_URL", "https://mcp.mekodata.ai/mcp"))
    # "cloud" | "local" | "" (auto: cloud when a key is present)
    meko_mode: str = field(default_factory=lambda: _env("MEKO_MODE"))
    # Decision traces for every app go to one datapack, kept apart from the
    # datapacks agents search: hosted Meko auto-extracts memories from stored
    # conversation turns, and those would otherwise bury real knowledge.
    trace_datapack: str = field(default_factory=lambda: _env("MEKO_TRACE_DATAPACK", "glassbox-traces"))
    # Optional prefix so several people can share one Meko account
    datapack_prefix: str = field(default_factory=lambda: _env("MEKO_DATAPACK_PREFIX", ""))
    data_dir: str = field(default_factory=lambda: _env("DATA_DIR", _env("CONTEXTCON_DATA", str(ROOT / "data"))))
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL"))

    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    model: str = field(default_factory=lambda: _env("LLM_MODEL", "claude-sonnet-5-5"))

    @property
    def use_cloud_meko(self) -> bool:
        if self.meko_mode:
            return self.meko_mode == "cloud"
        return bool(self.meko_api_key)

    @property
    def use_llm(self) -> bool:
        return bool(self.anthropic_api_key) and _env("NO_LLM") != "1"

    def local_meko_path(self) -> str:
        return str(Path(self.data_dir) / "meko_local.db")
