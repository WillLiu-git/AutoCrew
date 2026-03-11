"""
persistence.py - session and workspace persistence with atomic writes.
"""

import json
import os
import tempfile
import threading

SESSION_FILE = "session_state.json"
WORKSPACE_FILE = "workspace_snapshot.json"
_WRITE_LOCK = threading.Lock()

_DEFAULT_SESSION = {
    "status": "idle",
    "project_brief": None,
    "crew_plan": None,
    "draft": None,
    "final": None,
}


def save_session(session: dict) -> None:
    try:
        _atomic_write_json(SESSION_FILE, dict(session))
    except Exception as e:
        print(f"[Persistence] save_session failed: {e}")


def load_session() -> dict:
    try:
        if os.path.exists(SESSION_FILE) or os.path.exists(f"{SESSION_FILE}.bak"):
            data = _load_json_with_backup(SESSION_FILE)
            if data.get("status") == "executing":
                data["status"] = "interrupted"
            return {**_DEFAULT_SESSION, **data}
    except Exception as e:
        print(f"[Persistence] load_session failed: {e}")
    return dict(_DEFAULT_SESSION)


def save_workspace(workspace) -> None:
    try:
        data = {
            "files": workspace.files,
            "metadata": workspace.metadata,
            "logs": workspace.logs,
        }
        _atomic_write_json(WORKSPACE_FILE, data)
    except Exception as e:
        print(f"[Persistence] save_workspace failed: {e}")


def load_workspace(workspace) -> bool:
    try:
        if os.path.exists(WORKSPACE_FILE) or os.path.exists(f"{WORKSPACE_FILE}.bak"):
            data = _load_json_with_backup(WORKSPACE_FILE)
            workspace.files = data.get("files", {})
            workspace.metadata = data.get("metadata", {})
            workspace.logs = data.get("logs", [])
            return True
    except Exception as e:
        print(f"[Persistence] load_workspace failed: {e}")
    return False


def clear_state() -> None:
    """Delete all persisted state files."""
    for path in (SESSION_FILE, WORKSPACE_FILE, f"{SESSION_FILE}.bak", f"{WORKSPACE_FILE}.bak"):
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass


def _atomic_write_json(path: str, data: dict) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    backup_path = f"{path}.bak"

    with _WRITE_LOCK:
        fd, temp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())

            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as src:
                        existing = src.read()
                    if existing.strip():
                        with open(backup_path, "w", encoding="utf-8") as bak:
                            bak.write(existing)
                            bak.flush()
                            os.fsync(bak.fileno())
                except Exception:
                    pass

            os.replace(temp_path, path)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass


def _load_json_with_backup(path: str) -> dict:
    for candidate in (path, f"{path}.bak"):
        if not os.path.exists(candidate):
            continue
        try:
            with open(candidate, "r", encoding="utf-8") as f:
                content = f.read().strip()
            if not content:
                continue
            return json.loads(content)
        except Exception:
            continue
    raise ValueError(f"Unable to load valid JSON from {path} or its backup")
