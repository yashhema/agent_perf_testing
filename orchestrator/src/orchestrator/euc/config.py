"""EUC lab paths and constants."""

from pathlib import Path

# Repo root: <repo>/orchestrator/src/orchestrator/euc/config.py -> parents[4] = repo root
_REPO_ROOT = Path(__file__).resolve().parents[4]

EUC_DATA_ROOT = _REPO_ROOT / "data" / "euc_uploads"


def upload_dir(test_case: str, agent: str, version: str) -> Path:
    """Return the canonical folder for an EUC upload (test_case, agent, version)."""
    safe = lambda s: "".join(c if c.isalnum() or c in "._-" else "_" for c in s)
    return EUC_DATA_ROOT / safe(test_case) / safe(agent) / safe(version)


def raw_dir(test_case: str, agent: str, version: str) -> Path:
    return upload_dir(test_case, agent, version) / "raw"


def parsed_dir(test_case: str, agent: str, version: str) -> Path:
    return upload_dir(test_case, agent, version) / "parsed"
