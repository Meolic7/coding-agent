"""Static Python source navigation. This module is also shipped to protocol-v1 workers.

Only workspace source is parsed. No project modules are imported. The two passes keep
at most one file's AST alive at a time, and both use the worker's guarded file reader.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterable
from pathlib import PurePosixPath
from typing import Any

Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


def module_name(path: str) -> str:
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts[0] == "src" and len(parts) > 1:
        parts.pop(0)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def qualified(parent: str, name: str) -> str:
    return f"{parent}.{name}" if parent else name


def imported_names(node: ast.Import | ast.ImportFrom, package: str) -> Iterable[tuple[str, str]]:
    if isinstance(node, ast.Import):
        for alias in node.names:
            head = alias.name.split(".")[0]
            yield alias.asname or head, alias.name if alias.asname else head
    else:
        prefix = node.module or ""
        if node.level:
            parts = package.split(".") if package else []
            if node.level > len(parts):
                return
            prefix = ".".join([*parts[: len(parts) - node.level + 1], *prefix.split(".")]).strip(
                "."
            )
        for alias in node.names:
            if alias.name != "*":
                yield alias.asname or alias.name, qualified(prefix, alias.name)


class Bindings(ast.NodeVisitor):
    """Collect lexical bindings without leaking nested locals into the enclosing scope."""

    def __init__(self, scope: str, package: str) -> None:
        self.scope = scope
        self.package = package
        self.names: dict[str, str | None] = {}

    def bind(self, name: str, target: str | None) -> None:
        # Conflicting bindings (including conditional imports) are ambiguous.
        self.names[name] = target if self.names.get(name, target) == target else None

    def visit_FunctionDef(self, node: Definition) -> None:
        self.bind(node.name, qualified(self.scope, node.name))

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Import(self, node: ast.Import | ast.ImportFrom) -> None:
        for name, target in imported_names(node, self.package):
            self.bind(name, target)

    visit_ImportFrom = visit_Import

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bind(node.id, None)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.name:
            self.bind(node.name, None)
        self.generic_visit(node)

    def visit_Lambda(self, node: ast.AST) -> None:
        pass

    visit_ListComp = visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_Lambda


class Occurrences(ast.NodeVisitor):
    def __init__(self, module: str, package: str, record: Callable[[str, str, int], None]) -> None:
        self.scope = module
        self.package = package
        self.record = record
        self.names: dict[str, str | None] = {}
        self.outer: dict[str, str | None] = {}
        self.in_class = False

    def body(self, nodes: list[ast.stmt], local: dict[str, str | None]) -> None:
        bindings = Bindings(self.scope, self.package)
        bindings.names.update(local)
        for stmt in nodes:
            bindings.visit(stmt)
        self.names = {**self.names, **bindings.names}
        for stmt in nodes:
            self.visit(stmt)

    def visit_FunctionDef(self, node: Definition) -> None:
        target = qualified(self.scope, node.name)
        self.record("definition", target, node.lineno)
        for deco in node.decorator_list:
            self.visit(deco)
        local: dict[str, str | None] = {}
        if isinstance(node, ast.ClassDef):
            for expr in [*node.bases, *node.keywords]:
                self.visit(expr)
        else:
            for arg in ast.walk(node.args):
                if isinstance(arg, ast.arg):
                    local[arg.arg] = None
            positional = [*node.args.posonlyargs, *node.args.args]
            is_static = any(
                isinstance(d, ast.Name) and d.id == "staticmethod" for d in node.decorator_list
            )
            if self.in_class and positional and not is_static:
                local[positional[0].arg] = self.scope
            self.visit(node.args)
            if node.returns:
                self.visit(node.returns)
        scope, names, outer = self.scope, self.names, self.outer
        self.scope = target
        # Methods close over enclosing function/module bindings, not the class namespace.
        if not isinstance(node, ast.ClassDef) and self.in_class:
            self.names = self.outer
        was_class = self.in_class
        self.in_class = isinstance(node, ast.ClassDef)
        self.outer = self.names
        self.body(node.body, local)
        self.scope, self.names, self.outer, self.in_class = scope, names, outer, was_class

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Import(self, node: ast.Import | ast.ImportFrom) -> None:
        for _, target in imported_names(node, self.package):
            self.record("import", target, node.lineno)

    visit_ImportFrom = visit_Import

    def target(self, node: ast.expr) -> str | None:
        if isinstance(node, ast.Name):
            return self.names.get(node.id)
        if isinstance(node, ast.Attribute) and (parent := self.target(node.value)):
            return qualified(parent, node.attr)
        return None

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load) and (target := self.target(node)):
            self.record("reference", target, node.lineno)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load) and (target := self.target(node)):
            self.record("reference", target, node.lineno)
        self.visit(node.value)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self.visit(node.args)
        names = self.names
        self.names = {
            **names,
            **{a.arg: None for a in ast.walk(node.args) if isinstance(a, ast.arg)},
        }
        self.visit(node.body)
        self.names = names

    def visit_ListComp(
        self, node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp
    ) -> None:
        names = self.names
        self.names = names.copy()
        for generator in node.generators:
            self.visit(generator.iter)
            for item in ast.walk(generator.target):
                if isinstance(item, ast.Name):
                    self.names[item.id] = None
            for cond in generator.ifs:
                self.visit(cond)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        self.names = names

    visit_SetComp = visit_DictComp = visit_GeneratorExp = visit_ListComp


def symbol_search(
    inventory: Iterable[tuple[str, int]],
    read: Callable[[str], bytes],
    query: str,
    mode: str,
    path: str,
    limit: int,
    context_lines: int,
) -> tuple[dict[str, Any], bool]:
    import io
    import tokenize

    definitions: set[str] = set()
    exports: dict[str, str] = {}
    skipped: set[str] = set()
    candidates: list[str] = []
    used = 0
    for file, size in sorted(inventory):
        if not file.endswith(".py"):
            continue
        if size > 2 * 1024**2 or len(candidates) >= 2500 or used + size > 24 * 1024**2:
            skipped.add(file)
            continue
        candidates.append(file)
        used += size

    def modules(files: list[str]) -> Iterable[tuple[str, str, str, ast.Module, str]]:
        for file in files:
            try:
                raw = read(file)
                encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
                source = raw.decode(encoding)
                tree = ast.parse(source, filename=file)
            except (SyntaxError, UnicodeError, LookupError, RecursionError, ValueError, OSError):
                skipped.add(file)
                continue
            module = module_name(file)
            package = module if file.endswith("/__init__.py") else module.rpartition(".")[0]
            yield file, module, package, tree, source

    matches: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str, str]] = set()

    def collect(file: str, lines: list[str], kind: str, symbol: str, line: int) -> None:
        if symbol != query and ("." in query or symbol.split(".")[-1] != query):
            return
        key = (file, line, symbol, kind)
        if key in seen or len(seen) > limit:
            return
        seen.add(key)
        if len(matches) >= limit:
            return
        hit = dict(path=file, line=line, symbol=symbol, kind=kind, text=lines[line - 1][:240])
        if context_lines:
            hit.update(
                before=[s[:200] for s in lines[max(0, line - 1 - context_lines) : line - 1]],
                after=[s[:200] for s in lines[line : line + context_lines]],
            )
        matches.append(hit)

    def in_scope(file: str) -> bool:
        return path == "." or path == file or file.startswith(path + "/")

    for file, module, package, tree, source in modules(candidates):
        bindings = Bindings(module, package)
        for stmt in tree.body:
            bindings.visit(stmt)
        for name, target in bindings.names.items():
            key = qualified(module, name)
            if target and target != key:
                exports[key] = target
        lines = source.splitlines()

        def definition(
            kind: str, target: str, line: int, file: str = file, lines: list[str] = lines
        ) -> None:
            if kind == "definition":
                definitions.add(target)
                if mode == "definition" and in_scope(file):
                    collect(file, lines, kind, target, line)

        try:
            Occurrences(module, package, definition).body(tree.body, {})
        except RecursionError:
            skipped.add(file)

    def resolve(symbol: str) -> str | None:
        visited: set[str] = set()
        while symbol not in definitions and symbol not in visited:
            visited.add(symbol)
            parts = symbol.split(".")
            for n in range(len(parts), 0, -1):
                prefix = ".".join(parts[:n])
                if prefix in exports:
                    symbol = ".".join([exports[prefix], *parts[n:]])
                    break
            else:
                return None
            if len(visited) >= 32:
                return None
        return symbol if symbol in definitions else None

    if mode == "references":
        for file, module, package, tree, source in modules(
            [f for f in candidates if in_scope(f) and f not in skipped]
        ):
            lines = source.splitlines()

            def reference(
                kind: str, target: str, line: int, file: str = file, lines: list[str] = lines
            ) -> None:
                if kind != "definition" and (symbol := resolve(target)):
                    collect(file, lines, kind, symbol, line)

            try:
                Occurrences(module, package, reference).body(tree.body, {})
            except RecursionError:
                skipped.add(file)

    matches.sort(key=lambda m: (m["path"], m["line"], m["symbol"]))
    data: dict[str, Any] = {"matches": matches}
    if skipped:
        data.update(skipped_files=len(skipped), skipped_examples=sorted(skipped)[:5])
    return data, bool(skipped) or len(seen) > limit
