"""The PseudoCo Assistant's own rules, loaded from its checkout, unchanged.

Four of its modules are pure: they read only their arguments and the client
pack on disk, and import nothing of the app's configuration:

- ``backend.services.client_pack``: the client registry (clients.json) and the
  pack's manifest of SharePoint files;
- ``backend.services.client_scope``: which client a question names, whether
  the consultant is assigned to it, whether it is off topic, the kind of
  question, and the session memory that carries a client to a follow-up;
- ``backend.services.sharepoint_workspace``: the five file tools, scoped to
  the sites they are given, and the retrieval caps;
- ``backend.services.steer_corrections``: how a steered answer's figures are
  withheld, with the Control's message under it.

The checkout's root goes at the END of the import path, so nothing it holds
can stand in for a module the gateway itself imports. ``backend`` has no
``__init__.py`` there: these load as namespace packages and nothing else of
the app runs.
"""
from __future__ import annotations

import importlib
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Optional

_MODULES = ("client_pack", "client_scope", "sharepoint_workspace", "steer_corrections")
_lock = threading.Lock()
_loaded: Dict[str, "Assistant"] = {}


class AssistantUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class Assistant:
    root: Path
    client_pack: ModuleType
    client_scope: ModuleType
    sharepoint_workspace: ModuleType
    steer_corrections: ModuleType

    @property
    def pack_dir(self) -> Path:
        return self.root / "backend" / "data" / "client_sites"

    def registry(self) -> Any:
        return self.client_pack.registry(self.pack_dir)

    def display_name(self, key: str) -> str:
        client = self.registry().get(key)
        return client.display_name if client else key

    def site_title(self, key: str) -> str:
        for f in self.client_pack.manifest(self.pack_dir).get("files") or []:
            if isinstance(f, dict) and f.get("client") == key and f.get("site"):
                return str(f["site"])
        return key

    def site_titles(self) -> Dict[str, str]:
        titles: Dict[str, str] = {}
        for f in self.client_pack.manifest(self.pack_dir).get("files") or []:
            if isinstance(f, dict) and f.get("client") and f.get("site"):
                titles.setdefault(str(f["client"]), str(f["site"]))
        return titles

    def trace_module(self) -> ModuleType:
        """The assistant's ``backend.agent_observability``: its ``_build_turn``
        builds a turn's spans from the turn's event, with no network and no
        configuration (its imports are the standard library). Its one lookup
        that would load the app's themes, the site titles of the client pack,
        is answered from the pack here instead."""
        with _lock:
            module = importlib.import_module("backend.agent_observability")
            origin = Path(getattr(module, "__file__", "") or "").resolve()
            if (self.root / "backend").resolve() not in origin.parents:
                raise AssistantUnavailable(f"backend.agent_observability came from {origin}, not from {self.root}")
            titles = self.site_titles()
            module._site_titles = lambda log_data: dict(titles)  # noqa: ARG005
            return module


def load(root: str) -> Assistant:
    """The assistant's modules from the checkout at ``root``. Raises
    ``AssistantUnavailable`` when it is missing or is not the assistant."""
    path = Path(root).expanduser().resolve()
    key = str(path)
    with _lock:
        if key in _loaded:
            return _loaded[key]
        services = path / "backend" / "services"
        missing = [m for m in _MODULES if not (services / f"{m}.py").is_file()]
        if missing:
            raise AssistantUnavailable(f"{path} is not a PseudoCo Assistant checkout (missing {', '.join(missing)})")
        if not (path / "backend" / "data" / "client_sites" / "clients.json").is_file():
            raise AssistantUnavailable(f"{path} has no Client Value pack (backend/data/client_sites/clients.json)")
        loaded_from = _backend_origin()
        if loaded_from is not None and loaded_from != path:
            raise AssistantUnavailable(f"another checkout's 'backend' is already loaded ({loaded_from})")
        if key not in sys.path:
            sys.path.append(key)
        try:
            modules = {m: importlib.import_module(f"backend.services.{m}") for m in _MODULES}
        except Exception as exc:  # noqa: BLE001 - any import failure means the rules are unavailable
            raise AssistantUnavailable(f"cannot load the assistant's rules: {type(exc).__name__}: {exc}") from exc
        for name, module in modules.items():
            origin = Path(getattr(module, "__file__", "") or "").resolve()
            if services.resolve() not in origin.parents:
                raise AssistantUnavailable(f"backend.services.{name} came from {origin}, not from {path}")
        assistant = Assistant(root=path, **modules)
        _loaded[key] = assistant
        return assistant


def _backend_origin() -> Optional[Path]:
    module = sys.modules.get("backend.services.client_scope")
    if module is None or not getattr(module, "__file__", None):
        return None
    return Path(module.__file__).resolve().parents[2]
