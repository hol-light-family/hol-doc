"""HTML for one source file."""

from __future__ import annotations

import bisect
import html
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field

from hol_language_server_core.database import Database, FileIndex
from hol_language_server_core.parser import DEFINITION_TYPE_NAMES, Definition, DefinitionType, Module

from hol_doc.resolve import FileResolver, Span, Stats, Target


@dataclass
class SearchEntry:
    name: str
    full_name: str
    kind: str
    # Page URL relative to the site root, with the line anchor.
    url: str
    # Display path of the file.
    file: str


@dataclass
class FileResult:
    page: str
    stats: Stats
    entries: list[SearchEntry] = field(default_factory=list)
    unresolved: dict[str, int] = field(default_factory=dict)
    ambiguous: dict[str, int] = field(default_factory=dict)
    type_variables: dict[str, int] = field(default_factory=dict)


# Tags of spans; others are plain text unless linked. Not HTML's own tags
# (which have meanings and default styles): browsers show these as plain
# inline text, and style.css styles them.
_TAG = {"comment": "c", "string": "g", "term": "t", "keyword": "k", "def": "d", "var": "v"}


class LineIndex:
    """Line numbers of offsets, per file, read once."""

    def __init__(self, read: Callable[[str], str]) -> None:
        self._read = read
        self._starts: dict[str, list[int]] = {}

    def line(self, path: str, offset: int) -> int:
        starts = self._starts.get(path)
        if starts is None:
            text = self._read(path)
            starts = [0] + [i + 1 for i, c in enumerate(text) if c == "\n"]
            self._starts[path] = starts
        return bisect.bisect_right(starts, offset)  # 1-based


def symbol_kind(item: Definition | Module) -> str:
    if isinstance(item, Module):
        return "module"
    return DEFINITION_TYPE_NAMES[item.def_type]


def symbol_info(item: Definition | Module, display: str, line: int) -> list[str]:
    """[kind, full name, statement, where] for hover text."""
    if isinstance(item, Module):
        return ["module", item.full_name, "", f"{display}:{line}"]
    content = item.content or ""
    if item.def_type in (DefinitionType.theorem, DefinitionType.definition, DefinitionType.constant):
        content = "|- " + content if content else ""
    elif item.def_type == DefinitionType.other and content:
        content = item.name + " : " + content
    kind = DEFINITION_TYPE_NAMES[item.def_type]
    where = f"{display}:{line}"
    if item.def_type == DefinitionType.constant and item.defined_by:
        where = f"defined by {item.defined_by}, {where}"
    return [kind, item.full_name, content, where]


class PageRenderer:
    """Renders files to HTML pages. url_of maps a file path to its page,
    relative to the site root, or None when the file has no page."""

    def __init__(self, url_of: Callable[[str], str | None], display_of: Callable[[str], str],
                 lines: LineIndex, title: str, source_url: Callable[[str, int], str | None],
                 reference_of: Callable[[Definition | Module], tuple[str, str | None] | None]
                 = lambda _: None, file_id_of: Callable[[str], int | None] = lambda _: None) -> None:
        self.url_of = url_of
        # The number of a file with a page: its hover data is d/<number>.js.
        self.file_id_of = file_id_of
        self._def_numbers: dict[str, dict[int, int]] = {}
        # The index of the file being rendered (set by render).
        self._db: Database | None = None
        self.display_of = display_of
        self.lines = lines
        self.title = title
        self.source_url = source_url
        # (synopsis, reference manual URL) of a HOL Light function, if documented.
        self.reference_of = reference_of

    def render(self, resolver: FileResolver) -> tuple[FileResult, str]:
        path = resolver.path
        self._db = resolver.db
        page = self.url_of(path)
        assert page is not None
        root = os.path.relpath(".", os.path.dirname(page)) if os.path.dirname(page) else "."
        spans = resolver.spans()
        symbols: dict[tuple[str, int], int] = {}
        symbol_data: list[list[int]] = []
        text = resolver.text

        def href(target: Target) -> str | None:
            target_page = self.url_of(target.path)
            if target_page is None:
                return None
            anchor = f"#L{self.lines.line(target.path, target.offset)}" if target.offset else ""
            if target.path == path:
                return anchor or "#"
            return os.path.relpath(target_page, os.path.dirname(page)) + anchor

        # Files the page links to: [file number, page URL relative to this one].
        # This page is in it with an empty URL, so its links are `#L<n>`.
        file_slots: dict[str, int] = {}
        file_data: list[list[int | str]] = []

        def file_slot(target_path: str) -> int | None:
            if target_path not in file_slots:
                number = self.file_id_of(target_path)
                target_page = self.url_of(target_path)
                if number is None or target_page is None:
                    return None
                file_slots[target_path] = len(file_data)
                rel = "" if target_path == path else os.path.relpath(target_page, os.path.dirname(page))
                file_data.append([number, rel])
            return file_slots[target_path]

        def symbol_id(item: Definition | Module) -> int | None:
            """The page's number for the symbol: its entry [file slot, line,
            number in the file's hover data]. None when its file has no page."""
            target = FileResolver._symbol_target(item)  # pyright: ignore[reportPrivateUsage]
            key = (target.path, target.offset)
            if key not in symbols:
                slot = file_slot(target.path)
                number = self.def_number(target.path, item)
                if slot is None or number is None:
                    return None
                symbols[key] = len(symbol_data)
                symbol_data.append([slot, self.lines.line(target.path, target.offset), number])
            return symbols[key]

        # Candidate sets of ambiguous names, each stored once per page.
        sets: dict[tuple[int, ...], int] = {}
        set_data: list[list[int]] = []

        def set_id(items: list[Definition | Module]) -> int | None:
            ids = tuple(sorted({n for n in (symbol_id(i) for i in items) if n is not None}))
            if not ids:
                return None
            if ids not in sets:
                sets[ids] = len(set_data)
                set_data.append(list(ids))
            return sets[ids]

        out: list[str] = []

        def emit(span: Span) -> None:
            # Short tags, since a page has one per name: <k> keyword, <c>
            # comment, <g> string, <d> name being defined, <v> bound variable,
            # <m> name with several definitions, <a s=N> link to symbol N.
            body = html.escape(text[span.start:span.end], quote=False)
            tag = _TAG.get(span.cls)
            number = symbol_id(span.symbol) if span.symbol is not None and not span.local else None
            if number is not None:
                if span.cls == "def":
                    out.append(f"<d s={number}>{body}</d>")
                else:
                    # A link whose URL app.js makes from the symbol's entry.
                    out.append(f"<a s={number}>{body}</a>")
                return
            if span.candidates and (choice := set_id(span.candidates)) is not None:
                # Several definitions: no link, a menu of them (app.js).
                out.append(f"<m c={choice}>{body}</m>")
                return
            link = href(span.target) if span.target is not None and span.cls != "def" else None
            if link is not None:
                inner = f"<{tag}>{body}</{tag}>" if tag else body
                out.append(f'<a href="{html.escape(link)}">{inner}</a>')
            elif tag:
                out.append(f"<{tag}>{body}</{tag}>")
            else:
                out.append(body)

        pos = 0
        for span in spans:
            if span.start > pos:
                out.append(html.escape(text[pos:span.start], quote=False))
            if span.children:
                # A term with its names, or a string naming the types it makes.
                wrap = _TAG.get(span.cls, "t")
                out.append(f"<{wrap}>")
                inner = span.start
                for child in span.children:
                    if child.start > inner:
                        out.append(html.escape(text[inner:child.start], quote=False))
                    emit(child)
                    inner = child.end
                out.append(html.escape(text[inner:span.end], quote=False))
                out.append(f"</{wrap}>")
            else:
                emit(span)
            pos = span.end
        out.append(html.escape(text[pos:], quote=False))
        code = "".join(out)

        line_count = text.count("\n") + (0 if text.endswith("\n") else 1)

        # Outline and search entries: what the file defines.
        file = resolver.file
        entries: list[SearchEntry] = []
        outline: list[tuple[int, str, str, str]] = []
        display = self.display_of(path)
        for item in self.file_items(file) if file is not None else []:
            target = FileResolver._symbol_target(item)  # pyright: ignore[reportPrivateUsage]
            line = self.lines.line(path, target.offset)
            kind = symbol_kind(item)
            entries.append(SearchEntry(item.name, item.full_name, kind, f"{page}#L{line}", display))
            outline.append((line, kind, item.full_name, item.name))
        outline.sort()

        # Loads from the extra dependencies are not in the source: marked.
        extra_tag = ' <small class="extra" title="From the extra dependencies, not the source">(extra)</small>'
        loads: list[str] = []
        for dep in (file.dependencies if file is not None else []):
            dep_page = self.url_of(dep.path) if dep.path else None
            name = html.escape(self.display_of(dep.path) if dep.extra and dep.path else dep.name)
            tag = extra_tag if dep.extra else ""
            if dep_page is not None:
                rel = os.path.relpath(dep_page, os.path.dirname(page))
                loads.append(f'<li><a href="{html.escape(rel)}">{name}</a>{tag}</li>')
            else:
                loads.append(f'<li class="missing">{name}{tag}</li>')
        loaded_by: list[str] = []
        db = resolver.db
        for loader, index in sorted(set(db._loaders_of(path))):  # pyright: ignore[reportPrivateUsage]
            loader_page = self.url_of(loader)
            loader_file = db.get_file_index(loader)
            extra = loader_file is not None and loader_file.dependencies[index].extra
            if loader_page is not None:
                rel = os.path.relpath(loader_page, os.path.dirname(page))
                loaded_by.append(f'<li><a href="{html.escape(rel)}">{html.escape(self.display_of(loader))}</a>'
                                 f'{extra_tag if extra else ""}</li>')

        outline_html = "\n".join(
            f'<li class="k-{kind.split(",")[0]}"><a href="#L{line}" title="{html.escape(full)}">'
            f'{html.escape(name)}</a></li>'
            for line, kind, full, name in outline
        )
        source_link = self.source_url(path, 1)
        source_html = (f' <a class="upstream" href="{html.escape(source_link)}">source</a>'
                       if source_link else "")
        crumbs = html.escape(display)
        files_json = json.dumps(file_data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        symbols_json = json.dumps(symbol_data, separators=(",", ":"))
        sets_json = json.dumps(set_data, separators=(",", ":"))

        page_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>{crumbs} — {html.escape(self.title)}</title>
<link rel="stylesheet" href="{root}/static/style.css">
</head>
<body data-root="{root}">
<header>
<a class="home" href="{root}/index.html">{html.escape(self.title)}</a>
<span class="path">{crumbs}</span>{source_html}
<input id="search" type="search" placeholder="Search names…" autocomplete="off">
<div id="results"></div>
</header>
<div class="layout">
<nav class="side">
<details open><summary>Defined here ({len(outline)})</summary><ul class="outline">{outline_html}</ul></details>
<details{' open' if loads else ''}><summary>Loads ({len(loads)})</summary><ul>{''.join(loads)}</ul></details>
<details><summary>Loaded by ({len(loaded_by)})</summary><ul>{''.join(loaded_by)}</ul></details>
</nav>
<main><div class="code"><pre class="gutter" data-lines="{line_count}"></pre><pre class="src">{code}</pre></div></main>
</div>
<div id="tip" hidden></div>
<script>window.HOLDOC_FILES={files_json};window.HOLDOC_SYMBOLS={symbols_json};window.HOLDOC_SETS={sets_json};</script>
<script src="{root}/static/app.js"></script>
</body>
</html>
"""
        return FileResult(page, resolver.stats, entries, resolver.unresolved_names,
                          resolver.ambiguous_names, resolver.type_variable_names), page_html

    @staticmethod
    def file_items(file: FileIndex) -> list[Definition | Module]:
        """What a file defines, in the order of its hover data."""
        return [*file.modules, *file.definitions, *file.constants, *file.types]

    def def_number(self, path: str, item: Definition | Module) -> int | None:
        numbers = self._def_numbers.get(path)
        if numbers is None:
            file = self._db.get_file_index(path) if self._db is not None else None
            numbers = {id(x): i for i, x in enumerate(self.file_items(file))} if file is not None else {}
            self._def_numbers[path] = numbers
        return numbers.get(id(item))

    def hover_data(self, path: str) -> str:
        """d/<number>.js of the file: the hover text of everything it defines."""
        file = self._db.get_file_index(path) if self._db is not None else None
        display = self.display_of(path)
        rows: list[list[str]] = []
        for item in self.file_items(file) if file is not None else []:
            target = FileResolver._symbol_target(item)  # pyright: ignore[reportPrivateUsage]
            info = symbol_info(item, display, self.lines.line(path, target.offset))
            reference = self.reference_of(item)
            if reference is not None:
                info += [reference[0], reference[1] or ""]
            rows.append(info)
        number = self.file_id_of(path)
        data = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        return f"HOLDOC.defs({number},{data});\n"
