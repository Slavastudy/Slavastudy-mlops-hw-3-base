"""Content fingerprints; no environment files, credentials or Git configuration are read."""

from pathlib import Path
from .core import digest

ROOT = Path(__file__).resolve().parents[1]


def source_digest():
    paths = sorted(
        list((ROOT / "nimbus").glob("*.py"))
        + list((ROOT / "tests").glob("*.py"))
        + list((ROOT / "scripts").glob("*.sh"))
        + list((ROOT / "configs").glob("*.yaml"))
        + list((ROOT / "prompts").glob("*.md"))
        + [
            ROOT / "infra/schema.sql",
            ROOT / "pyproject.toml",
            ROOT / "uv.lock",
            ROOT / "compose.yaml",
            ROOT / "compose.test.yaml",
            ROOT / "Dockerfile",
            ROOT / "Makefile",
        ]
    )
    return digest({p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in paths})
