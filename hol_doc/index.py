"""Building the hol-language-server index of a project."""

from __future__ import annotations

import os

from hol_language_server_core import database
from hol_language_server_core.config import Settings
from hol_language_server_core.service import HolLanguageService

_resolve = database._resolve_dependency_path  # pyright: ignore[reportPrivateUsage]


def _normalized(*args, **kwargs):  # type: ignore[no-untyped-def]
    # The server keeps `a/../b` as written, so a file reached through `..`
    # is indexed twice and its definitions look ambiguous. Normalize.
    path = _resolve(*args, **kwargs)
    return os.path.normpath(path) if path is not None else None


database._resolve_dependency_path = _normalized  # pyright: ignore[reportPrivateUsage]


def build_service(settings: Settings) -> HolLanguageService:
    service = HolLanguageService(settings)
    service.database.index_base_hol_light_files(settings.hol_path, settings.custom_commands)
    service.index_workspace()
    return service
