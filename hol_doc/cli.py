"""hol-doc: generate a static HTML code browser for a HOL Light project."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tomllib
from typing import Any

from hol_doc.site import Project, build_site


def load_project(config: str | None, args: argparse.Namespace) -> Project:
    data: dict[str, Any] = {}
    if config:
        with open(config, "rb") as f:
            data = tomllib.load(f)
    workspace = os.path.abspath(args.workspace or str(data.get("workspace", ".")))
    hol_path = args.hol_path or os.environ.get("HOL_LIGHT_DIR") or ""
    if not hol_path:
        sys.exit("hol-doc: pass --hol-path or set $HOL_LIGHT_DIR")
    project = Project(
        title=args.title or str(data.get("title", os.path.basename(workspace))),
        workspace=workspace,
        hol_path=os.path.abspath(hol_path),
    )
    for key in ("roots", "load_path", "custom_imports", "custom_definitions", "exclude"):
        if key in data:
            setattr(project, key, list(data[key]))
    # custom_theorems is the old name of custom_prove_commands; both are taken.
    for key in ("custom_prove_commands", "custom_theorems"):
        project.custom_prove_commands += list(data.get(key, []))
    for key in ("source_url", "github", "reference_manual"):
        if key in data:
            setattr(project, key, str(data[key]))
    if "max_xref_bytes" in data:
        project.max_xref_bytes = int(data["max_xref_bytes"])
    if "extra_dependencies" in data:
        # Relative to the configuration file.
        base = os.path.dirname(os.path.abspath(config)) if config else os.getcwd()
        project.extra_dependencies = os.path.join(base, str(data["extra_dependencies"]))
    return project


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="hol-doc", description=__doc__)
    parser.add_argument("--config", help="project configuration (TOML), see the README")
    parser.add_argument("--workspace", help="the project checkout")
    parser.add_argument("--hol-path", help="HOL Light checkout (default: $HOL_LIGHT_DIR)")
    parser.add_argument("--title", help="site title")
    parser.add_argument("-o", "--out", default="out", help="output directory (default: out)")
    parser.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 1,
                        help="worker processes (default: CPU count)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    # The server logs every statement it cannot parse; keep the summary only.
    logging.getLogger("hol_language_server_core").setLevel(logging.ERROR)
    project = load_project(args.config, args)
    build_site(project, os.path.abspath(args.out), args.jobs)


if __name__ == "__main__":
    main()
