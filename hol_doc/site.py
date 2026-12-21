"""The whole site: index the project, render every page, write the search
index and the front page."""

from __future__ import annotations

import html
import json
import logging
import multiprocessing
import os
import re
import shutil
import subprocess
import time
from collections import Counter
from dataclasses import dataclass, field
from importlib import resources

from hol_language_server_core.config import Settings
from hol_language_server_core.parser import CustomCommands, Definition, DefinitionType, Module
from hol_language_server_core.service import HolLanguageService

from hol_doc.helpdocs import ENTRIES_URL, read_manual
from hol_doc.index import build_service
from hol_doc.render import FileResult, LineIndex, PageRenderer, SearchEntry
from hol_doc.resolve import FileResolver, Stats

logger = logging.getLogger(__name__)

HOL_DOC_URL = "https://github.com/hol-light-family/hol-doc"
# HOL Light is linked to the upstream repository, whatever the checkout's
# remote (often a fork). Its commit must be there for the links to work.
HOL_LIGHT_GITHUB = "https://github.com/jrh13/hol-light"


@dataclass
class Project:
    title: str
    workspace: str
    hol_path: str
    roots: list[str] = field(default_factory=lambda: [".", "{hol}", "{workspace}"])
    load_path: list[str] = field(default_factory=list)
    custom_imports: list[str] = field(default_factory=list)
    custom_prove_commands: list[str] = field(default_factory=list)
    custom_definitions: list[str] = field(default_factory=list)
    # hol-language-server's --extra-dependencies: a JSON file of loads the
    # sources do not write (absolute path).
    extra_dependencies: str = ""
    # The project's GitHub repository (https://github.com/owner/repo).
    # Default: the checkout's `origin`, when it is on GitHub.
    github: str | None = None
    # Link to the upstream source: {path}, {line} and {commit} are replaced.
    # Default: the file at the checked-out commit on GitHub.
    source_url: str | None = None
    # The checked-out commits, read at build time.
    commit: str | None = None
    hol_commit: str | None = None
    commit_date: str | None = None
    hol_commit_date: str | None = None
    # The reference manual's entries.js, a URL or a file (default: the
    # published manual's).
    reference_manual: str | None = None
    # Files bigger than this are highlighted without cross-references.
    max_xref_bytes: int = 2_000_000
    # Directories of the workspace not to render (relative paths).
    exclude: list[str] = field(default_factory=list)


def git(directory: str, *args: str) -> str | None:
    try:
        out = subprocess.run(["git", "-C", directory, *args], capture_output=True, text=True,
                             check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None


def github_of_remote(directory: str) -> str | None:
    """https://github.com/owner/repo for an `origin` on GitHub, else None."""
    url = git(directory, "remote", "get-url", "origin")
    m = re.match(r"(?:git@github\.com:|https://github\.com/|ssh://git@github\.com/)([^/]+/[^/]+?)(?:\.git)?/?$",
                 url or "")
    return f"https://github.com/{m.group(1)}" if m else None


def resolve_repositories(project: Project) -> None:
    """Fill in commits, GitHub repositories and source links."""
    project.commit = git(project.workspace, "rev-parse", "HEAD")
    project.hol_commit = git(project.hol_path, "rev-parse", "HEAD")
    project.commit_date = git(project.workspace, "log", "-1", "--format=%cs", "HEAD")
    project.hol_commit_date = git(project.hol_path, "log", "-1", "--format=%cs", "HEAD")
    project.github = project.github or github_of_remote(project.workspace)
    if project.source_url is None and project.github and project.commit:
        project.source_url = project.github + "/blob/{commit}/{path}#L{line}"


def settings_of(project: Project) -> Settings:
    return Settings(
        hol_path=project.hol_path,
        workspace=project.workspace,
        root_paths=project.roots,
        load_path=project.load_path,
        index_workspace=True,
        extra_dependencies=project.extra_dependencies,
        custom_commands=CustomCommands(
            imports=project.custom_imports,
            prove_commands=project.custom_prove_commands,
            definitions=project.custom_definitions,
        ),
    )


# -- rendering, in worker processes (set before they fork) ---------------------------------------------

_service: HolLanguageService | None = None
_renderer: PageRenderer | None = None
_out: str = ""
_max_xref_bytes = 2_000_000


def _render_one(path: str) -> FileResult | None:
    assert _service is not None and _renderer is not None
    try:
        resolver = FileResolver(_service, path, xref=os.path.getsize(path) <= _max_xref_bytes)
        result, page_html = _renderer.render(resolver)
    except Exception:
        logger.exception("failed to render %s", path)
        return None
    out = os.path.join(_out, result.page)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(page_html)
    # The hover text of what the file defines, shared by every page linking to it.
    with open(os.path.join(_out, "d", f"{_renderer.file_id_of(path)}.js"), "w", encoding="utf-8") as f:
        f.write(_renderer.hover_data(path))
    return result


def shard_key(name: str) -> str:
    key = name[:2].lower()
    return "".join(c if c.isascii() and (c.isalnum() or c == "_") else "~" for c in key).ljust(2, "_")


def build_site(project: Project, out_dir: str, jobs: int) -> None:
    global _service, _renderer, _out, _max_xref_bytes
    t0 = time.time()
    resolve_repositories(project)
    service = build_service(settings_of(project))
    db = service.database
    workspace = os.path.normpath(project.workspace)
    hol = os.path.normpath(project.hol_path)
    excluded = [os.path.join(workspace, e) + os.sep for e in project.exclude]

    def in_dir(path: str, directory: str) -> bool:
        return path.startswith(directory + os.sep)

    def url_of(path: str) -> str | None:
        if in_dir(path, workspace) and not any(path.startswith(e) for e in excluded):
            return "src/" + os.path.relpath(path, workspace) + ".html"
        if in_dir(path, hol):
            return "hol-light/" + os.path.relpath(path, hol) + ".html"
        return None

    def display_of(path: str) -> str:
        if in_dir(path, workspace):
            return os.path.relpath(path, workspace)
        if in_dir(path, hol):
            return "HOL Light: " + os.path.relpath(path, hol)
        return path

    def source_url(path: str, line: int) -> str | None:
        if in_dir(path, workspace) and project.source_url:
            return project.source_url.format(path=os.path.relpath(path, workspace), line=line,
                                             commit=project.commit or "HEAD")
        if in_dir(path, hol) and project.hol_commit:
            return f"{HOL_LIGHT_GITHUB}/blob/{project.hol_commit}/{os.path.relpath(path, hol)}#L{line}"
        return None

    paths = sorted(p for p in db._file_index if url_of(p) is not None)  # pyright: ignore[reportPrivateUsage]
    # Each page's number: its hover data is d/<number>.js.
    numbers = {p: i for i, p in enumerate(paths)}
    logger.warning("indexed %d files in %.0fs; rendering %d", len(db._file_index),  # pyright: ignore[reportPrivateUsage]
                   time.time() - t0, len(paths))

    if os.path.isdir(out_dir):
        for sub in ("src", "hol-light", "search", "static", "d"):
            shutil.rmtree(os.path.join(out_dir, sub), ignore_errors=True)
    os.makedirs(os.path.join(out_dir, "d"), exist_ok=True)

    _service = service
    try:
        manual = read_manual(project.reference_manual or ENTRIES_URL)
    except (OSError, ValueError) as err:
        logger.warning("no HOL Light reference manual (%s): tooltips without it", err)
        manual = {}

    def reference_of(item: Definition | Module) -> tuple[str, str | None] | None:
        # Only HOL Light's own top-level functions are in its manual. A HOL
        # constant is not an OCaml function, even with the name of one (`--`
        # is negation in a term, a range function in OCaml), and neither is a HOL type.
        if (isinstance(item, Module) or item.module is not None
                or item.def_type in (DefinitionType.constant, DefinitionType.hol_type)
                or not in_dir(item.get_file_path(), hol)):
            return None
        entry = manual.get(item.name)
        if entry is None:
            return None
        url, synopsis = entry
        return synopsis, url

    _renderer = PageRenderer(url_of, display_of, LineIndex(lambda p: service.get_document(p).text), project.title,
                             source_url, reference_of, numbers.get)
    _out = out_dir
    _max_xref_bytes = project.max_xref_bytes
    results: list[FileResult] = []
    # Biggest first, so one large file does not finish last.
    paths.sort(key=lambda p: -os.path.getsize(p))
    if jobs > 1:
        # Fork: the workers share the index built above.
        with multiprocessing.get_context("fork").Pool(jobs) as pool:
            for result in pool.imap_unordered(_render_one, paths, chunksize=1):
                if result is not None:
                    results.append(result)
    else:
        for path in paths:
            result = _render_one(path)
            if result is not None:
                results.append(result)
    logger.warning("rendered %d pages in %.0fs", len(results), time.time() - t0)

    write_search(out_dir, [e for r in results for e in r.entries])
    write_static(out_dir)
    write_front_page(out_dir, project, results, display_of)
    write_report(out_dir, results)
    logger.warning("done in %.0fs: %s", time.time() - t0, os.path.join(out_dir, "index.html"))


def write_search(out_dir: str, entries: list[SearchEntry]) -> None:
    """Search shards, one per first two letters of a name, as scripts: a page
    loads only the shard for what is typed, and scripts load from file://
    where fetch() of JSON does not."""
    shards: dict[str, list[list[str]]] = {}
    for e in entries:
        shards.setdefault(shard_key(e.name), []).append([e.name, e.full_name, e.kind, e.url, e.file])
    directory = os.path.join(out_dir, "search")
    os.makedirs(directory, exist_ok=True)
    for key, rows in shards.items():
        rows.sort(key=lambda r: (r[0].lower(), r[0], r[4]))
        data = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        with open(os.path.join(directory, key + ".js"), "w", encoding="utf-8") as f:
            f.write(f"HOLDOC.shard({json.dumps(key)},{data});\n")


def write_static(out_dir: str) -> None:
    directory = os.path.join(out_dir, "static")
    os.makedirs(directory, exist_ok=True)
    for name in ("style.css", "app.js"):
        data = resources.files("hol_doc").joinpath("static", name).read_text(encoding="utf-8")
        with open(os.path.join(directory, name), "w", encoding="utf-8") as f:
            f.write(data)


def write_front_page(out_dir: str, project: Project, results: list[FileResult], display_of) -> None:  # type: ignore[no-untyped-def]
    by_page = {r.page: r for r in results}

    def tree(prefix: str, title: str) -> str:
        pages = sorted(p for p in by_page if p.startswith(prefix))
        dirs: dict[str, list[str]] = {}
        for p in pages:
            rel = p[len(prefix):-len(".html")]
            dirs.setdefault(os.path.dirname(rel), []).append(p)
        parts = [f"<h2>{html.escape(title)} <small>({len(pages)} files)</small></h2>"]
        for d in sorted(dirs):
            rows = []
            for p in dirs[d]:
                name = os.path.basename(p[:-len(".html")])
                rows.append(f'<li><a href="{html.escape(p)}">{html.escape(name)}</a></li>')
            parts.append(f"<details open><summary>{html.escape(d or '.')}/"
                         f" <small>({len(dirs[d])})</small></summary><ul>{''.join(rows)}</ul></details>")
        return "\n".join(parts)

    def commit_link(name: str, repo: str | None, commit: str | None, date: str | None) -> str:
        if commit is None:
            return f"{html.escape(name)}: unknown commit"
        short = html.escape(commit[:12])
        when = f" ({html.escape(date)})" if date else ""
        if repo is None:
            return f"{html.escape(name)} commit {short}{when}"
        url = html.escape(f"{repo}/tree/{commit}")
        return (f'{html.escape(name)} commit <a href="{url}" title="{html.escape(commit)}">'
                f"<code>{short}</code></a>{when}")

    versions_html = ", ".join([
        commit_link(project.title, project.github, project.commit, project.commit_date),
        commit_link("HOL Light", HOL_LIGHT_GITHUB, project.hol_commit, project.hol_commit_date)])
    github_html = (f' (<a href="{html.escape(project.github)}">GitHub</a>)' if project.github else "")
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{html.escape(project.title)}</title>
<link rel="stylesheet" href="static/style.css">
</head>
<body data-root=".">
<header>
<span class="home">Documentation for <a href="index.html">{html.escape(project.title)}</a>{github_html}</span>
<input id="search" type="search" placeholder="Search names…" autocomplete="off" autofocus>
<div id="results"></div>
</header>
<main class="front">
<p>Source browser generated by <a href="{HOL_DOC_URL}">hol-doc</a>.<br>
{versions_html}</p>
{tree("src/", project.title)}
{tree("hol-light/", "HOL Light files")}
</main>
<script src="static/app.js"></script>
</body>
</html>
"""
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(page)


def write_report(out_dir: str, results: list[FileResult]) -> None:
    """Coverage of the links, for checking what the index misses."""
    total = Stats()
    unresolved: Counter[str] = Counter()
    ambiguous: Counter[str] = Counter()
    type_variables: Counter[str] = Counter()
    for r in results:
        if not r.page.startswith("src/"):
            continue
        total.add(r.stats)
        unresolved.update(r.unresolved)
        ambiguous.update(r.ambiguous)
        type_variables.update(r.type_variables)
    report = {
        "stats": vars(total),
        "unresolved": unresolved.most_common(200),
        "ambiguous": ambiguous.most_common(200),
        "type_variables": type_variables.most_common(200),
    }
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1)
