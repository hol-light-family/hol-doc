"""Cross-references of a source file, as hol-language-server resolves them.

Every name in the file is looked up the way the server's Go to Definition
looks it up. A name gets a link only when the lookup gives exactly one
target; a name the server cannot resolve, or resolves to several
candidates (such as an overloaded `+`), stays plain text.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field

from hol_language_server_core.parser import (HOL_TOKEN_RE, OCAML_KEYWORDS, Definition, Lexer, Module,
                                             TokenType)
from hol_language_server_core.service import HolLanguageService, term_type_names
from hol_language_server_core.service.scope import bound_names, local_binding
from hol_language_server_core.service.terms import _BINDER_RE, _binder_names  # pyright: ignore[reportPrivateUsage]
from hol_language_server_core.service.tokens import is_name_start


@dataclass(frozen=True)
class Target:
    """Where a link goes: a file and an offset in it."""
    path: str
    offset: int


@dataclass
class Span:
    """A highlighted piece of the source text: [start, end)."""
    start: int
    end: int
    # comment, string, term, keyword, number, ident, op, punct, def (a name
    # being defined); in a term: const, hol (no constant of the name), var
    # (bound), antiquote, tyname (a type) and tyvar (a type variable).
    cls: str
    # The link, if the name resolves to exactly one target.
    target: Target | None = None
    # The definition or module the target is, for hover text.
    symbol: Definition | Module | None = None
    # Whether the target is a local binding (no hover text).
    local: bool = False
    # Pieces of a term: names inside it, as spans with their own links.
    children: list[Span] = field(default_factory=list)
    # When the name resolves to several definitions: all of them.
    candidates: list[Definition | Module] = field(default_factory=list)


@dataclass
class Stats:
    resolved: int = 0
    ambiguous: int = 0
    unresolved: int = 0
    local: int = 0
    term_resolved: int = 0
    term_ambiguous: int = 0
    term_unresolved: int = 0
    term_bound: int = 0
    # Names in the types of terms: a type, several, or a type variable.
    type_resolved: int = 0
    type_ambiguous: int = 0
    type_variable: int = 0

    def add(self, other: Stats) -> None:
        for name in vars(self):
            setattr(self, name, getattr(self, name) + getattr(other, name))


_HOL_PUNCT = set("()[]{},;.")
_BINDING_KEYWORDS = {"let", "rec", "and"}
_NUMBER_RE = re.compile(r"\d")


class TermBinders:
    """The binders of one term, read once: bound(offset, word) answers as
    hol-language-server's bound_in_term(text, start, offset, word), which
    reads the binders from the term's start again on each call. On a long
    term (a generated one has thousands of names) that is quadratic."""

    def __init__(self, text: str, start: int, end: int) -> None:
        # (start, end of the binder up to its dot, its names, where its body ends).
        self.binders: list[tuple[int, int, set[str], int]] = []
        for m in _BINDER_RE.finditer(text, start + 1, end):
            names = set(_binder_names(m.group(1)))
            if names:
                self.binders.append((m.start(), m.end(), names, self._body_end(text, m.end(), end)))

    @staticmethod
    def _body_end(text: str, start: int, end: int) -> int:
        """Where the body from start ends, as bound_in_term's _in_scope: the
        bracket that closes around the binder, or a `;` of the list it is in."""
        depth = 0
        for i in range(start, end):
            char = text[i]
            if char in "([{":
                depth += 1
            elif char in ")]}":
                depth -= 1
                if depth < 0:
                    return i
            elif char == ";" and depth == 0:
                return i
        return len(text)

    def bound(self, offset: int, word: str) -> bool:
        for start, binder_end, names, body_end in self.binders:
            if start >= offset:
                break
            if word in names and (offset < binder_end or offset <= body_end):
                return True
        return False


class FileResolver:
    def __init__(self, service: HolLanguageService, path: str, xref: bool = True) -> None:
        # Without xref, only highlight: no lookups (for huge data files).
        self.xref = xref
        self.service = service
        self.db = service.database
        self.path = path
        self.doc = service.get_document(path)
        self.text = self.doc.text
        self.file = self.db.get_file_index(path)
        self.stats = Stats()
        self.unresolved_names: dict[str, int] = {}
        self.ambiguous_names: dict[str, int] = {}
        # Names in types that no type has: type variables, or types the index misses.
        self.type_variable_names: dict[str, int] = {}
        imports = ["needs", "loads", "loadt", *service._settings.custom_commands.imports]  # pyright: ignore[reportPrivateUsage]
        self.imports = set(imports)
        # Top-level items by start, to find the one holding an offset.
        items = sorted(
            {(d.source_start, d.source_end) for d in (self.file.definitions if self.file else [])
             if d.source_start is not None and d.source_end is not None}
        )
        self._item_starts = [s for s, _ in items]
        self._items = items
        self._bound: dict[tuple[int, int], set[str]] = {}
        self._def_at: dict[int, Definition] = (
            {d.offset: d for d in self.file.definitions} if self.file else {})
        self._const_at: dict[int, Definition] = (
            {c.offset: c for c in self.file.constants} if self.file else {})
        # Types, named in strings (`new_type_definition "real" ...`).
        self._types_by_offset = sorted(
            ((t.offset, t) for t in (self.file.types if self.file else [])), key=lambda x: x[0])
        self._type_offsets = [offset for offset, _ in self._types_by_offset]
        self._types_named: dict[str, list[Definition]] = {}
        self._constructors: dict[str, bool] = {}
        self._mod_at: dict[int, Module] = (
            {m.start: m for m in self.file.modules} if self.file else {})

    # -- lookups --------------------------------------------------------

    def _item_at(self, offset: int) -> tuple[int, int] | None:
        i = bisect.bisect_right(self._item_starts, offset) - 1
        while i >= 0:
            start, end = self._items[i]
            if start <= offset < end:
                return start, end
            # Items do not nest, but `let ... and ...` items share a range.
            if end <= offset:
                return None
            i -= 1
        return None

    def _local(self, word: str, offset: int) -> int | None:
        """As HolLanguageService.local_binding."""
        if "." in word or not is_name_start(word) or word in OCAML_KEYWORDS:
            return None
        item = self._item_at(offset)
        if item is None:
            return None
        # local_binding scans the item up to the offset, which is quadratic
        # over a long proof. Only names the item binds somewhere can be local.
        bound = self._bound.get(item)
        if bound is None:
            bound = self._bound[item] = bound_names(self.text, item[0], item[1])
        if word not in bound:
            return None
        found = local_binding(self.text, item[0], offset, word)
        if found is None or found in self._def_at:
            return None
        return found

    def _ocaml_name(self, word: str, offset: int) -> tuple[list[Definition], set[Module]]:
        return self.db.find_definitions_and_modules(word, self.path, offset)

    @staticmethod
    def _symbol_target(item: Definition | Module) -> Target:
        if isinstance(item, Definition):
            return Target(item.get_file_path(), item.offset)
        return Target(item.get_file_path(), item.start)

    # -- spans ------------------------------------------------------------

    def spans(self) -> list[Span]:
        lexer = Lexer(self.text)
        out: list[Span] = []
        prev_ident: str | None = None
        while True:
            tok = lexer.next_token()
            if tok.type == TokenType.eof:
                break
            start, end = tok.start_pos, tok.end_pos
            value = tok.get_value(self.text)
            if tok.type == TokenType.comment:
                out.append(Span(start, end, "comment"))
            elif tok.type == TokenType.string:
                span = Span(start, end, "string")
                # Types the string names, where the file makes them.
                i = bisect.bisect_left(self._type_offsets, start)
                while i < len(self._type_offsets) and self._type_offsets[i] < end:
                    offset, made = self._types_by_offset[i]
                    span.children.append(Span(offset, offset + len(made.name), "def", symbol=made))
                    i += 1
                if prev_ident in self.imports and value.startswith('"'):
                    dep = self.db.find_dependency(self.path, value[1:-1] if tok.closed else value[1:])
                    if dep is not None and dep.path is not None:
                        span.target = Target(dep.path, 0)
                out.append(span)
            elif tok.type == TokenType.term:
                out.append(self._term_span(start, end))
            elif tok.type == TokenType.identifier:
                if prev_ident in _BINDING_KEYWORDS and value not in OCAML_KEYWORDS and "." not in value:
                    # The name a `let`, `let rec` or `and` binds: never a link,
                    # also where the index does not see the binding as local.
                    out.append(self._binder_span(value, start))
                else:
                    out.extend(self._ident_spans(value, start))
            elif tok.type == TokenType.operator:
                out.append(self._name_span(value, start, "op"))
            elif value[:1].isdigit():
                out.append(Span(start, end, "number"))
            else:
                out.append(Span(start, end, "punct"))
            if tok.type != TokenType.comment:
                prev_ident = value if tok.type == TokenType.identifier else None
        return out

    def _binder_span(self, word: str, start: int) -> Span:
        span = Span(start, start + len(word), "ident")
        self._mark_defined(span, start)
        return span

    def _mark_defined(self, span: Span, offset: int) -> bool:
        """Make span a name being defined, if a definition or module starts at offset."""
        defined = self._def_at.get(offset) or self._mod_at.get(offset)
        if defined is not None:
            span.cls = "def"
            span.symbol = defined
        return defined is not None

    def _ident_spans(self, word: str, start: int) -> list[Span]:
        if word in OCAML_KEYWORDS:
            return [Span(start, start + len(word), "keyword")]
        if "." not in word.strip("."):
            return [self._name_span(word, start, "ident")]
        # `A.B.c`: link each module prefix to its module and the whole name
        # to its definition.
        parts = word.split(".")
        spans: list[Span] = []
        pos = start
        for i, part in enumerate(parts):
            if not part:
                pos += 1
                continue
            qualified = ".".join(parts[:i + 1])
            if i < len(parts) - 1:
                _, mods = self._ocaml_name(qualified, start)
                span = Span(pos, pos + len(part), "ident")
                self._link(span, list(mods))
            else:
                span = self._name_span(qualified, start, "ident", span_start=pos, span_len=len(part))
            spans.append(span)
            pos += len(part)
            if i < len(parts) - 1:
                spans.append(Span(pos, pos + 1, "punct"))
                pos += 1
        return spans

    def _name_span(self, word: str, offset: int, cls: str,
                   span_start: int | None = None, span_len: int | None = None) -> Span:
        s = offset if span_start is None else span_start
        span = Span(s, s + (len(word) if span_len is None else span_len), cls)
        if self._mark_defined(span, offset) or not self.xref:
            return span
        if cls == "ident":
            local = self._local(word, offset)
            if local == offset:
                # The binding itself (`x` of `let x = ... in`, `fun x ->`):
                # no link to itself.
                self.stats.local += 1
                return span
            if local is not None:
                span.target = Target(self.path, local)
                span.local = True
                self.stats.local += 1
                return span
        defs, mods = self._ocaml_name(word, offset)
        found: list[Definition | Module] = [*defs, *mods]
        if cls == "op" and not found:
            return span
        self._link(span, found)
        return span

    def _link(self, span: Span, found: list[Definition] | list[Module] | list[Definition | Module],
              term: bool = False) -> None:
        name = ("`" if term else "") + self.text[span.start:span.end]
        if len(found) != 1:
            counts = self.ambiguous_names if found else self.unresolved_names
            counts[name] = counts.get(name, 0) + 1
        if len(found) == 1:
            span.target = self._symbol_target(found[0])
            span.symbol = found[0]
            if term:
                self.stats.term_resolved += 1
            else:
                self.stats.resolved += 1
        elif found:
            span.candidates = list(found)
            if term:
                self.stats.term_ambiguous += 1
            else:
                self.stats.ambiguous += 1
        elif term:
            self.stats.term_unresolved += 1
        else:
            self.stats.unresolved += 1

    def _types(self, name: str) -> list[Definition]:
        found = self._types_named.get(name)
        if found is None:
            found = self._types_named[name] = self.db.find_types(name, self.path)
        return found

    def _is_constructor(self, name: str) -> bool:
        found = self._constructors.get(name)
        if found is None:
            found = self._constructors[name] = self.db.is_type_constructor(name, self.path)
        return found

    def _type_name_span(self, word: str, s: int, e: int) -> Span:
        """A name in a type of a term: a type, or else a type variable."""
        found = self._types(word)
        child = Span(s, e, "tyname")
        if len(found) == 1:
            child.target = self._symbol_target(found[0])
            child.symbol = found[0]
            self.stats.type_resolved += 1
        elif found:
            child.candidates = list(found)
            self.stats.type_ambiguous += 1
        else:
            child.cls = "tyvar"
            self.stats.type_variable += 1
            self.type_variable_names[word] = self.type_variable_names.get(word, 0) + 1
        return child

    def _term_span(self, start: int, end: int) -> Span:
        span = Span(start, end, "term")
        if not self.xref:
            return span
        body_start = start + 1
        body_end = end - 1 if self.text[end - 1:end] == "`" and end - 1 > start else end
        in_type = {s for s, _ in term_type_names(self.text, start, end, lambda name, _: self._is_constructor(name))}
        binders: TermBinders | None = None
        for m in HOL_TOKEN_RE.finditer(self.text, body_start, body_end):
            word = m.group(0)
            s, e = m.start(), m.end()
            if word in _HOL_PUNCT:
                continue
            if s in in_type:
                if not (_NUMBER_RE.match(word) and not self._types(word)):
                    span.children.append(self._type_name_span(word, s, e))
                continue
            if _NUMBER_RE.match(word):
                continue
            # `^x`, an antiquotation, names an OCaml value; not the `^` of `real^N`.
            if (self.text[s - 1:s] == "^" and s - 1 >= body_start
                    and not re.match(r"[\w']", self.text[s - 2:s - 1])) and is_name_start(word):
                child = self._name_span(word, s, "ident")
                child.cls = "antiquote"
                span.children.append(child)
                continue
            if binders is None:
                binders = TermBinders(self.text, start, end)
            if binders.bound(s, word):
                self.stats.term_bound += 1
                span.children.append(Span(s, e, "var"))
                continue
            child = Span(s, e, "const")
            if s in self._const_at:
                # A constant at its own definition.
                child.cls = "def"
                child.symbol = self._const_at[s]
            else:
                constants = self.db.find_constants(word, self.path)
                self._link(child, constants, term=True)
                if child.target is None and not constants:
                    child.cls = "hol"
            span.children.append(child)
        return span
