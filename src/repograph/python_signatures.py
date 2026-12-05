"""Static evidence for Python keyword parameters and written keyword arguments."""

from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass


@dataclass
class _Signature:
    line: int
    keywords: dict[str, int]
    positional_only: set[str]
    accepts_extra_keywords: bool

    @property
    def keyword_shape(self) -> tuple[frozenset[str], frozenset[str], bool]:
        return (frozenset(self.keywords), frozenset(self.positional_only),
                self.accepts_extra_keywords)


class _Signatures(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scope: list[str] = []
        self.definitions: dict[str, list[_Signature]] = defaultdict(list)

    def _visit_scope(self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.scope.append(node.name)
        for child in node.body:
            self.visit(child)
        self.scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node)

    def visit_FunctionDef(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        args = node.args
        name = ".".join([*self.scope, node.name])
        self.definitions[name].append(_Signature(
            node.lineno, {arg.arg: arg.lineno for arg in args.args + args.kwonlyargs},
            {arg.arg for arg in args.posonlyargs}, args.kwarg is not None,
        ))
        self._visit_scope(node)

    visit_AsyncFunctionDef = visit_FunctionDef


def compare_keywords(
    path: str, base: bytes, current: bytes, commit: str,
) -> tuple[list[dict], list[str]]:
    """Compare explicitly accepted keyword names on surviving Python definitions."""
    old = _Signatures()
    new = _Signatures()
    old.visit(ast.parse(base, filename=path))
    new.visit(ast.parse(current, filename=path))
    removed = []
    ambiguous = []
    for name in sorted(old.definitions.keys() & new.definitions.keys()):
        previous, remaining = old.definitions[name], new.definitions[name]
        if len(previous) != 1 or len(remaining) != 1:
            if [s.keyword_shape for s in previous] != [s.keyword_shape for s in remaining]:
                ambiguous.append(name)
            continue
        before, after = previous[0], remaining[0]
        for keyword in sorted(before.keywords.keys() - after.keywords.keys()):
            if after.accepts_extra_keywords:
                change = "absorbed-by-kwargs"
            elif keyword in after.positional_only:
                change = "positional-only"
            else:
                change = "removed"
            removed.append({
                "qualified_name": name, "parameter": keyword, "path": path,
                "change": change, "method": "python-signature-diff", "confidence": "confirmed",
                "evidence": {"location": f"{path}:{before.keywords[keyword]}", "commit": commit},
                "current_evidence": {"location": f"{path}:{after.line}"},
            })
    return removed, ambiguous


def written_keyword_calls(source: bytes, path: str) -> dict[tuple[int, int, str], dict[str, int]]:
    """Collect explicit keywords of bare calls using local names from named imports."""
    tree = ast.parse(source, filename=path)
    nodes = list(ast.walk(tree))
    from_imports = {
        alias.asname or alias.name for node in nodes if isinstance(node, ast.ImportFrom)
        for alias in node.names if alias.name != "*"
    }
    return {
        (node.lineno, node.func.col_offset, node.func.id):
            {arg.arg: arg.lineno for arg in node.keywords if arg.arg is not None}
        for node in nodes if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in from_imports and node.keywords
    }
