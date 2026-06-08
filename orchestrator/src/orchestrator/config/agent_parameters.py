"""Per-agent parameter dictionary store.

Each agent has a list of typed parameters that are injected into the
SingleTime Setup / Live Action steps (AGENT_SETUP_AND_LIVE_ACTION_DESIGN.md
§5/§6). A parameter is::

    {"datakey": "API_TOKEN", "datatype": "string",
     "issecret": true, "datavalue": "...."}

Storage: a gitignored JSON file (default sibling of the credentials JSON),
keyed by str(agent_id) -> list[param]. Secret values are NEVER returned to
the UI (read_masked replaces them with null + has_value); writes use
write-only semantics (a blank secret keeps the stored value).

This module does NOT store anything in the database — values live only in
the file, exactly like server passwords in the credentials JSON.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

DATAKEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DATATYPES = ("string", "int", "float", "bool")

# Keys auto-injected into the step environment that operators cannot define as
# dictionary params (the auto values would otherwise silently shadow them):
#   - the 5 credential keys: injected into where=orchestrator steps from the
#     target server's credentials (core/agent_installer_runner.RESERVED_ORCH_KEYS).
#   - MONITORED_DIRS_JSON: the agent's watched directories, injected into BOTH
#     target and orchestrator steps (core/agent_installer_runner.MONITORED_DIRS_ENV).
#   - file_archive_url: URL of the emulator source-file bundle, injected into BOTH
#     target and orchestrator steps (core/agent_installer_runner.FILE_ARCHIVE_URL_ENV).
RESERVED_DATAKEYS = frozenset({
    "target_host", "winrmuser", "winrmpassword", "linuxuser", "linuxpassword",
    "MONITORED_DIRS_JSON",
    "file_archive_url",
})


class AgentParameterError(ValueError):
    """Raised for malformed parameter input."""


def _coerce(value: Any, datatype: str) -> Any:
    """Cast a raw value to the declared datatype (raises on bad input)."""
    if datatype == "string":
        return "" if value is None else str(value)
    if datatype == "int":
        return int(value)
    if datatype == "float":
        return float(value)
    if datatype == "bool":
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        s = str(value).strip().lower()
        if s in ("true", "1", "yes", "on"):
            return True
        if s in ("false", "0", "no", "off", ""):
            return False
        raise ValueError(f"cannot parse bool from {value!r}")
    raise AgentParameterError(f"unknown datatype {datatype!r}")


def _validate_param(p: Any, seen_keys: set) -> Dict[str, Any]:
    if not isinstance(p, dict):
        raise AgentParameterError(f"parameter is not an object: {p!r}")
    datakey = p.get("datakey")
    if not isinstance(datakey, str) or not DATAKEY_RE.match(datakey):
        raise AgentParameterError(
            f"datakey {datakey!r} must match {DATAKEY_RE.pattern} (env-var-safe)"
        )
    if datakey in RESERVED_DATAKEYS:
        raise AgentParameterError(
            f"datakey {datakey!r} is reserved — it is auto-injected into the "
            f"step environment (target credentials for orchestrator-side steps; "
            f"MONITORED_DIRS_JSON for all steps). "
            f"Reserved names: {sorted(RESERVED_DATAKEYS)}"
        )
    if datakey in seen_keys:
        raise AgentParameterError(f"duplicate datakey {datakey!r}")
    datatype = p.get("datatype", "string")
    if datatype not in DATATYPES:
        raise AgentParameterError(
            f"datakey {datakey!r}: datatype must be one of {DATATYPES}"
        )
    issecret = bool(p.get("issecret", False))
    seen_keys.add(datakey)
    return {"datakey": datakey, "datatype": datatype, "issecret": issecret}


class AgentParameterStore:
    """File-backed per-agent parameter store."""

    def __init__(self, path: str):
        self._path = Path(path)

    # ---- low-level load / save -------------------------------------------
    def _load(self) -> Dict[str, List[Dict[str, Any]]]:
        if not self._path.exists():
            return {}
        try:
            with self._path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: Dict[str, List[Dict[str, Any]]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)

    # ---- reads ------------------------------------------------------------
    def get_raw(self, agent_id: int) -> List[Dict[str, Any]]:
        """Full params incl. secret values — for execution/injection only."""
        return list(self._load().get(str(agent_id), []))

    def read_masked(self, agent_id: int) -> List[Dict[str, Any]]:
        """Params for the UI: secret datavalue replaced by null + has_value."""
        out: List[Dict[str, Any]] = []
        for p in self.get_raw(agent_id):
            if p.get("issecret"):
                out.append({
                    "datakey": p.get("datakey"),
                    "datatype": p.get("datatype", "string"),
                    "issecret": True,
                    "datavalue": None,
                    "has_value": p.get("datavalue") not in (None, ""),
                })
            else:
                out.append({
                    "datakey": p.get("datakey"),
                    "datatype": p.get("datatype", "string"),
                    "issecret": False,
                    "datavalue": p.get("datavalue"),
                    "has_value": p.get("datavalue") not in (None, ""),
                })
        return out

    def env_map(self, agent_id: int) -> Tuple[Dict[str, str], Dict[str, Any], List[str]]:
        """Build (string env map, typed dict, secret-values-to-redact).

        - env map: {datakey: str(value)} for per-key env injection.
        - typed dict: {datakey: typed value} for AGENT_PARAMS_JSON.
        - redact: the secret string values, for log masking.
        """
        str_env: Dict[str, str] = {}
        typed: Dict[str, Any] = {}
        redact: List[str] = []
        for p in self.get_raw(agent_id):
            key = p.get("datakey")
            if not key:
                continue
            raw = p.get("datavalue")
            try:
                tval = _coerce(raw, p.get("datatype", "string"))
            except (ValueError, TypeError):
                tval = "" if raw is None else raw
            typed[key] = tval
            sval = "" if raw is None else (
                ("true" if tval else "false") if isinstance(tval, bool) else str(tval)
            )
            str_env[key] = sval
            if p.get("issecret") and sval:
                redact.append(sval)
        return str_env, typed, redact

    # ---- write (write-only secret semantics) ------------------------------
    def write(self, agent_id: int, incoming: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Replace an agent's params, honoring write-only secrets.

        For a secret param whose incoming datavalue is None/blank, the
        previously stored value is retained. Non-secret values are coerced
        to their datatype. Returns the masked view of the saved params.
        """
        if not isinstance(incoming, list):
            raise AgentParameterError("parameters must be a list")
        existing = {p.get("datakey"): p for p in self.get_raw(agent_id)}

        seen: set = set()
        saved: List[Dict[str, Any]] = []
        for raw in incoming:
            meta = _validate_param(raw, seen)
            key, datatype, issecret = meta["datakey"], meta["datatype"], meta["issecret"]
            value = raw.get("datavalue")
            if issecret:
                if value in (None, ""):
                    # keep stored value if it was a secret before
                    prev = existing.get(key)
                    value = prev.get("datavalue") if prev else None
                else:
                    value = str(value)
            else:
                try:
                    value = _coerce(value, datatype)
                except (ValueError, TypeError) as e:
                    raise AgentParameterError(
                        f"datakey {key!r}: value {value!r} is not a valid {datatype}: {e}"
                    )
            saved.append({"datakey": key, "datatype": datatype,
                          "issecret": issecret, "datavalue": value})

        data = self._load()
        if saved:
            data[str(agent_id)] = saved
        else:
            data.pop(str(agent_id), None)
        self._save(data)
        return self.read_masked(agent_id)


def default_store_path(credentials_path: str) -> str:
    """Sibling agent_parameters.json next to the credentials JSON."""
    return str(Path(credentials_path).resolve().parent / "agent_parameters.json")


def build_injection(store: "AgentParameterStore", agent_id: int):
    """Return (env, param_types, redact_values) for step injection.

    env = per-datakey string vars + AGENT_PARAMS_JSON (typed); param_types
    drives the script preamble; redact_values mask secrets in output.
    """
    str_env, typed, redact = store.env_map(agent_id)
    env = dict(str_env)
    env["AGENT_PARAMS_JSON"] = json.dumps(typed)
    param_types = {p["datakey"]: p.get("datatype", "string")
                   for p in store.get_raw(agent_id)}
    return env, param_types, redact
