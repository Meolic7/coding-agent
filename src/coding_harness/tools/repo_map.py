"""Static repository outlines over bounded, caller-supplied source bytes."""

import ast
import importlib
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from functools import lru_cache
from pathlib import PurePosixPath
from typing import Any

_LANG = {
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
}
_DECL = re.compile(
    r"^(?:(?:export|default|declare|async|pub(?:\(crate\))?|public|private|protected|"
    r"abstract|static|final|unsafe)\s+)*(?:(?:function|class|interface|enum|struct|fn|trait|"
    r"type|func)\s+|(?:const|let)\s+\w+\s*=.*=>)"
)
_IMPORT = re.compile(r"""(?:from\s+|import\s*(?:\(\s*)?|require\(\s*)["']([^"']+)""")
_KINDS = {
    "function_declaration",
    "method_declaration",
    "class_declaration",
    "interface_declaration",
    "struct_item",
    "trait_item",
    "function_item",
    "type_declaration",
    "enum_declaration",
    "type_alias_declaration",
    "lexical_declaration",
}


@lru_cache(maxsize=8)
def _parser(lang: str) -> Any:
    try:
        api = importlib.import_module("tree_sitter")
        mod = importlib.import_module("tree_sitter_" + ("typescript" if lang == "tsx" else lang))
        name = {"typescript": "language_typescript", "tsx": "language_tsx"}.get(lang, "language")
        return api.Parser(api.Language(getattr(mod, name)()))
    except (ImportError, AttributeError, ValueError, TypeError, OSError):
        return None


def _outline(path: str, raw: bytes) -> tuple[list[str], set[str]]:
    source = raw.decode("utf-8-sig")
    lines = source.splitlines()
    suffix = PurePosixPath(path).suffix.lower()
    symbols: list[str] = []
    imports: set[str] = set()
    if suffix in {".py", ".pyi"}:
        root = ast.parse(source)
        for node in root.body:
            if isinstance(node, (ast.ImportFrom, ast.Import)):
                if isinstance(node, ast.ImportFrom) and node.module:
                    imports.add(node.module)
                imports.update(a.name for a in node.names)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                declarations = [node]
                if isinstance(node, ast.ClassDef):
                    declarations.extend(
                        n
                        for n in node.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    )
                for decl in declarations:
                    if isinstance(decl, ast.ClassDef):
                        signature = "class " + decl.name
                    else:
                        signature = (
                            ("async " if isinstance(decl, ast.AsyncFunctionDef) else "")
                            + "def "
                            + decl.name
                            + "("
                            + ast.unparse(decl.args)
                            + ")"
                        )
                        if decl.returns is not None:
                            signature += " -> " + ast.unparse(decl.returns)
                    symbols.append(f"  {decl.lineno} {signature[:160]}")
    else:
        imports.update(_IMPORT.findall(source))
        parser = _parser(_LANG[suffix])
        if parser:
            stack = [parser.parse(raw).root_node]
            while stack and len(symbols) < 256:
                part = stack.pop()
                if part.type in _KINDS:
                    i = part.start_point[0]
                    symbols.append(f"  {i + 1} {lines[i].strip()[:160]}")
                if part.type not in {"block", "statement_block", "function_body"}:
                    stack.extend(reversed(part.named_children))
        else:
            for i, line in enumerate(lines, 1):
                clean = line.strip()
                if _DECL.match(clean) or re.match(r"^type\s+\w+\s+struct\b", clean):
                    symbols.append(f"  {i} {clean[:160]}")
    return symbols, imports


def repo_outline(
    entries: Iterable[tuple[str, int]],
    read: Callable[[str], bytes],
    path: str,
    max_tokens: int,
    include: Callable[[str], bool],
) -> tuple[str, bool]:
    outlines: dict[str, list[str]] = {}
    refs: dict[str, set[str]] = {}
    aliases: dict[str, set[str]] = defaultdict(set)
    partial = False
    used = 0
    for name, size in sorted(entries):
        p = PurePosixPath(name)
        if p.suffix.lower() not in {".py", ".pyi", *_LANG} or not include(name):
            continue
        if path != "." and name != path and not name.startswith(path + "/"):
            continue
        if size > 256 * 1024 or used + size > 8 * 1024 * 1024 or len(outlines) >= 1024:
            partial = True
            continue
        used += size
        try:
            symbols, imports = _outline(name, read(name))
        except (SyntaxError, RecursionError, UnicodeError, ValueError):
            symbols, imports = [], set()
            partial = True
        outlines[name], refs[name] = symbols, imports
        aliases[p.stem].add(name)
        aliases[str(p.with_suffix(""))].add(name)
        if p.stem == "__init__":
            aliases[str(p.parent)].add(name)
    inbound: Counter[str] = Counter()
    for origin, imports in refs.items():
        targets = set()
        for ref in imports:
            key = ref.strip("./").replace(".", "/")
            matches = aliases.get(key) or aliases.get(key.split("/")[-1])
            if matches and len(matches) == 1:
                targets.update(matches)
        inbound.update(targets - {origin})
    result: list[str] = []
    remaining = max_tokens  # UTF-8 bytes conservatively bound byte-fallback tokenizers.
    for name in sorted(outlines, key=lambda n: (-inbound[n], n.count("/"), n)):
        for line in [name, *outlines[name]]:
            cost = len(line.encode()) + bool(result)
            if cost > remaining:
                return "\n".join(result), True
            result.append(line)
            remaining -= cost
    return "\n".join(result), partial
