"""Evidence-backed change-impact analysis.

Design rule: an empty result is reported as *absence of static evidence*, never
as safety. Every relationship carries its extractor, location and confidence.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import subprocess
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

from .config import INDEX_DIR, safe_path
from .query import _doc_mentions, _classify_layer
from .store import Store

CAVEATS = [
    "This is a static analysis of statically resolvable relationships. Absence of a relationship is not evidence that a change is safe.",
    "Dynamic imports, reflection, runtime dependency injection, generated code and external consumers are not modeled.",
    "Test selection uses import edges and naming conventions, not execution traces; it can miss tests and include irrelevant ones.",
    "Route and database-model detection use framework-specific heuristics and may produce false positives or miss frameworks.",
    "Confidence levels describe extraction certainty, not the risk of the change itself.",
]

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _git(root: Path, *args: str, binary: bool = False) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", "-C", str(root), "-c", "core.quotepath=false", "-c", "core.fsmonitor=false", *args],
            capture_output=True, text=not binary,
            errors=None if binary else "surrogateescape", timeout=60, check=False,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            args=[str(a) for a in args], returncode=124, stdout=b"" if binary else "",
            stderr="git timed out after 60 seconds",
        )


def _diff_path(raw: str) -> str | None:
    """A path from a ``---``/``+++`` line, with git's C quoting undone."""
    p = raw.rstrip("\n")
    if p.startswith('"') and p.endswith('"') and len(p) >= 2:
        # core.quotepath=false keeps unicode raw; only control characters and
        # backslashes are quoted, and those fit JSON's escape set closely enough.
        try:
            p = json.loads(p)
        except ValueError:
            p = p[1:-1]
    return None if p == "/dev/null" else p


def git_changes(root: Path, base: str = "HEAD") -> dict:
    """Changed paths plus added-line ranges from the current worktree.

    Includes staged and unstaged edits against ``base`` and untracked files.
    Deleted files are reported separately because they have no current symbols.
    """
    probe = _git(root, "rev-parse", "--is-inside-work-tree")
    if probe.returncode != 0:
        error = ("git timed out after 60 seconds" if probe.returncode == 124
                 else "not a git repository")
        return {"available": False, "error": error, "paths": [], "lines": {},
                "deleted": [], "untracked": []}
    diff = _git(root, "diff", "--unified=0", "--no-color", "--no-prefix", "--relative",
                "--no-ext-diff", "--no-textconv",
                "--no-renames", base, "--")
    if diff.returncode != 0:
        return {"available": False, "error": diff.stderr.strip()[:300] or "git diff failed",
                "paths": [], "lines": {}, "deleted": [], "untracked": []}

    lines: dict[str, set[int]] = defaultdict(set)
    deleted: set[str] = set()
    changed: set[str] = set()
    current: str | None = None
    old_path: str | None = None
    in_hunks = False
    for raw in diff.stdout.split("\n"):
        if raw.startswith("diff --git "):
            in_hunks = False
            current = old_path = None
        elif not in_hunks and raw.startswith("--- "):
            old_path = _diff_path(raw[4:].split("\t", 1)[0])
        elif not in_hunks and raw.startswith("+++ "):
            current = _diff_path(raw[4:].split("\t", 1)[0])
            if current is None and old_path:
                deleted.add(old_path)
            elif current:
                changed.add(current)
        elif raw.startswith("@@ "):
            in_hunks = True
            m = _HUNK_RE.match(raw)
            if m and current:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) is not None else 1
                if count == 0:
                    # A pure-deletion hunk names no new lines. The enclosing or
                    # adjacent symbol still counts as changed.
                    lines[current].update({max(start, 1), start + 1})
                else:
                    for n in range(start, start + count):
                        lines[current].add(n)

    # Name-status also covers binary, mode-only and empty-file changes,
    # which may have no patch header or hunks.
    status = _git(root, "diff", "--name-status", "-z", "--relative", "--no-renames",
                  "--no-ext-diff", "--no-textconv", base, "--")
    others = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    failed = next((r for r in (status, others) if r.returncode), None)
    if failed is not None:
        return {"available": False, "error": failed.stderr.strip()[:300] or "git file listing failed",
                "paths": [], "lines": {}, "deleted": [], "untracked": []}
    files = iter(status.stdout.rstrip("\0").split("\0")) if status.stdout else iter(())
    for kind, path in zip(files, files):
        if kind == "D":
            deleted.add(path)
        else:
            changed.add(path)
    untracked = [p for p in others.stdout.split("\0") if p]
    # The index directory is our own artifact. Users who have not gitignored it
    # would otherwise see it reported as a changed file, and the SQLite WAL adds
    # a new path on every index run.
    own = (INDEX_DIR + "/", INDEX_DIR)
    untracked = [p for p in untracked if not p.startswith(own)]
    lines = {k: v for k, v in lines.items() if not k.startswith(own)}
    changed = {p for p in changed if not p.startswith(own)}
    paths = sorted(set(lines) | changed | set(untracked))
    return {
        "available": True,
        "paths": paths,
        "lines": {k: sorted(v) for k, v in lines.items()},
        "deleted": sorted(p for p in deleted - set(paths) if not p.startswith(own)),
        "untracked": untracked,
    }


def _normalize_path(root: Path, path: str) -> str:
    p = Path(path)
    if p.is_absolute():
        resolved = safe_path(root, p)
        return resolved.relative_to(root.resolve()).as_posix()
    rel = posixpath.normpath(path.replace("\\", "/"))
    if rel.startswith("../"):
        raise PermissionError(f"path escapes repository root: {path}")
    # normpath already removes a leading "./"; lstrip("./") would strip the
    # characters, turning ".storybook/main.ts" into "storybook/main.ts".
    return rel


def _target_stale(root: Path, settings, row) -> bool:
    """True when the indexed row no longer describes the file on disk."""
    import hashlib

    from .scanner import read_source

    try:
        st = (root / row["path"]).stat()
    except OSError:
        return False
    if st.st_size != row["size"] or st.st_mtime != row["mtime"]:
        return True
    data = read_source(root, row["path"], settings)
    return data is not None and hashlib.sha256(data).hexdigest() != row["sha256"]


def _stem(path: str) -> str:
    base = posixpath.basename(path)
    for ext in (".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".prisma"):
        if base.endswith(ext):
            base = base[: -len(ext)]
            break
    for prefix in ("test_",):
        if base.startswith(prefix):
            base = base[len(prefix):]
    for suffix in ("_test", ".test", ".spec", "_spec", "-test"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base


# Stems that carry no location signal: nearly every package has an index.ts or
# a main.py, so a stem-only match pairs unrelated modules across the repo.
_GENERIC_STEMS = frozenset({
    "index", "__init__", "main", "mod", "app", "utils", "util", "types",
    "config", "constants", "client", "server", "setup", "conftest", "helpers",
})


def _shares_scope(a: str, b: str) -> bool:
    """True when one path's directory contains the other's."""
    da, db = posixpath.dirname(a), posixpath.dirname(b)
    return da == db or da.startswith(db + "/") or db.startswith(da + "/")


def _paths_by_stem(paths: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = defaultdict(list)
    for p in paths:
        out[_stem(p)].append(p)
    return out


def _name_match_in(test_path: str, by_stem: dict[str, list[str]]) -> bool:
    """Whether a test file's name covers any of the grouped paths.

    Grouping by stem keeps this linear in files: a per-test scan of every
    dependent made impact analysis 12x slower on fastapi.
    """
    stem = _stem(test_path)
    candidates = by_stem.get(stem)
    if not candidates:
        return False
    # A generic stem such as `index` only counts inside the same directory
    # subtree; otherwise every `index.test.ts` would be selected for every
    # `index.ts`. A distinctive stem still matches across trees, because
    # `tests/test_billing.py` for `src/shop/services/billing.py` is the norm.
    return stem not in _GENERIC_STEMS or any(
        _shares_scope(test_path, other) for other in candidates)


def _tokens(text: str) -> set[str]:
    """Lowercase alphanumeric tokens, for matching module names to a change."""
    return {t for t in re.split(r"[^a-z0-9]+", text.lower()) if t}


def _is_test_module(path: str) -> bool:
    """True only for a runnable test module, not every file under `tests/`.

    `is_test_path` treats fixture apps such as `tests/test_apps/cliapp/app.py`
    as tests; those are application code that pytest does not collect.
    """
    base = posixpath.basename(path)
    if base == "conftest.py":
        return True
    if base.startswith("test_") or base.endswith("_test" + posixpath.splitext(base)[1]):
        return True
    return any(f".{kind}." in base for kind in ("test", "spec"))


def _find_symbol(store: Store, name: str) -> tuple[dict | None, list[dict]]:
    rows = [dict(r) for r in store.conn.execute(
        """SELECT s.*, f.path FROM symbols s JOIN files f ON f.id=s.file_id
           WHERE s.qualified_name=? OR s.name=?""",
        (name, name),
    ).fetchall()]
    if not rows:
        return None, []
    # A bare name also matches nested symbols (a test-local `class View` has the
    # qualified name `test_x.View`). Prefer a top-level definition so a fixture or
    # test class cannot shadow the real one; several top-level matches stay
    # ambiguous.
    exact = [r for r in rows if r["qualified_name"] == name]
    if len(exact) == 1:
        return exact[0], []
    candidates = exact or rows
    if len(candidates) == 1:
        return candidates[0], []
    return None, [{"name": r["name"], "qualified_name": r["qualified_name"], "path": r["path"],
                   "kind": r["kind"]} for r in candidates][:20]


# SQLite builds before 3.32 allow only 999 bound variables per statement.
# Stay below that floor so a large change set works on stock system SQLite.
_MAX_IN_VARS = 900


def _query_in(store: Store, sql: str, paths: list[str]) -> list:
    """Run an ``IN ({marks})`` query in chunks of at most ``_MAX_IN_VARS``."""
    rows = []
    for start in range(0, len(paths), _MAX_IN_VARS):
        chunk = paths[start:start + _MAX_IN_VARS]
        marks = ",".join("?" * len(chunk))
        rows.extend(store.conn.execute(sql.replace("{marks}", marks), chunk).fetchall())
    return rows


def _symbols_in_files(store: Store, paths: list[str]) -> list[dict]:
    if not paths:
        return []
    rows = _query_in(
        store,
        """SELECT s.*, f.path FROM symbols s JOIN files f ON f.id=s.file_id
           WHERE f.path IN ({marks}) ORDER BY f.path, s.start_line""",
        paths,
    )
    rows.sort(key=lambda r: (r["path"], r["start_line"]))
    return [dict(r) for r in rows]


def _importers(store: Store, path: str) -> list[dict]:
    rows = store.conn.execute(
        """SELECT s.path AS src, i.line, i.method, i.confidence, i.module, i.kind
           FROM imports i JOIN files s ON s.id=i.file_id JOIN files t ON t.id=i.target_file_id
           WHERE t.path=? AND s.path != t.path ORDER BY s.path, i.line""",
        (path,),
    ).fetchall()
    return [dict(r) for r in rows]


def _ref_sites(store: Store, path: str, symbol_names: set[str] | None) -> list[dict]:
    rows = store.conn.execute(
        """SELECT r.name, r.target_name, r.line, r.col, r.kind, r.confidence, r.method, s.path AS src
           FROM refs r JOIN files s ON s.id=r.file_id JOIN files t ON t.id=r.target_file_id
           WHERE t.path=? AND s.path != t.path ORDER BY s.path, r.line""",
        (path,),
    ).fetchall()
    out = []
    for r in rows:
        if symbol_names is not None and r["target_name"] not in symbol_names:
            continue
        out.append(dict(r))
    return out


def _baseline_removals(
    store: Store, root: Path, commit: str, paths: list[str], deleted: list[str],
    current_names: dict[str, set[str]],
) -> tuple[list[dict], list[str], list[dict], list[str]]:
    from .extract import extract
    from .python_signatures import compare_keywords
    from .scanner import detect_language, read_source

    languages = {
        path: lang for path in sorted(set(paths) | set(deleted))
        if not store.settings.is_excluded(path) and (lang := detect_language(path))
    }
    if not languages:
        return [], [], [], []
    tree = _git(root, "ls-tree", "-r", "-l", "-z", commit)
    if tree.returncode:
        return [], list(languages), [], []

    deleted_paths = set(deleted)
    parse_errors = {row["path"] for row in store.all_files() if not row["parsed"]}
    removed = []
    unavailable = []
    keywords = []
    signature_unavailable = []
    for entry in tree.stdout.split("\0"):
        if not entry:
            continue
        metadata, path = entry.split("\t", 1)
        if path not in languages:
            continue
        mode, kind, oid, size = metadata.split()
        if (mode not in {"100644", "100755"} or kind != "blob"
                or int(size) > store.settings.max_file_bytes
                or (path not in deleted_paths and path in parse_errors)):
            unavailable.append(path)
            continue
        if path not in current_names and path not in deleted_paths:
            unavailable.append(path)
            continue
        blob = _git(root, "cat-file", "blob", oid, binary=True)
        if blob.returncode:
            unavailable.append(path)
            continue
        parsed = extract(path, languages[path], blob.stdout)
        if parsed.errors:
            unavailable.append(path)
            continue
        seen = set(current_names.get(path, ()))
        for symbol in sorted(parsed.symbols, key=lambda s: s.qualified_name != s.name):
            if symbol.name in seen:
                continue
            seen.add(symbol.name)
            removed.append({
                "name": symbol.name, "qualified_name": symbol.qualified_name, "path": path,
                "evidence": {"location": f"{path}:{symbol.start_line}", "commit": commit},
            })
        if languages[path] == "python" and path not in deleted_paths:
            current = read_source(root, path, store.settings)
            if current is None:
                signature_unavailable.append(path)
                continue
            try:
                changes, ambiguous = compare_keywords(path, blob.stdout, current, commit)
            except (SyntaxError, ValueError, RecursionError):
                signature_unavailable.append(path)
            else:
                keywords.extend(changes)
                signature_unavailable.extend(f"{path}:{name}" for name in ambiguous)
    removed.sort(key=lambda item: (item["path"], item["name"]))
    keywords.sort(key=lambda item: (item["path"], item["qualified_name"], item["parameter"]))
    return removed, sorted(unavailable), keywords, sorted(signature_unavailable)


def _removed_keyword_calls(store: Store, root: Path, parameters: list[dict]) -> list[dict]:
    from .python_signatures import written_keyword_calls
    from .scanner import read_source

    changes: dict[str, dict[str, dict[str, dict]]] = defaultdict(lambda: defaultdict(dict))
    for item in parameters:
        name = item["qualified_name"]
        # Method dispatch and re-exports do not identify an exact receiver.
        if "." not in name:
            changes[item["path"]][name][item["parameter"]] = item
    parsed: dict[str, dict] = {}
    results = []
    for target, functions in sorted(changes.items()):
        for ref in _ref_sites(store, target, set(functions)):
            if ref["method"] != "import-binding" or ref["kind"] != "call":
                continue
            path = ref["src"]
            if path not in parsed:
                parsed[path] = {}
                data = read_source(root, path, store.settings)
                if data is not None:
                    try:
                        parsed[path] = written_keyword_calls(data, path)
                    except (SyntaxError, ValueError, RecursionError):
                        continue
            keywords = parsed[path].get((ref["line"], ref["col"], ref["name"]), {})
            affected = functions[ref["target_name"]]
            for keyword in sorted(keywords.keys() & affected.keys()):
                results.append({
                    "path": path, "qualified_name": ref["target_name"], "target": target,
                    "parameter": keyword, "change": affected[keyword]["change"],
                    "relation": "uses-removed-keyword", "confidence": "inferred",
                    "method": "python-named-import-keyword",
                    "evidence": {"location": f"{path}:{keywords[keyword]}"},
                    "parameter_evidence": affected[keyword]["evidence"],
                })
    return results


def analyze_impact(
    store: Store,
    root: Path,
    *,
    paths: list[str] | None = None,
    symbol: str | None = None,
    diff: bool = False,
    base: str | None = None,
    depth: int = 2,
    include_tests: bool = True,
    auto_index: bool = True,
) -> dict:
    depth = max(1, min(int(depth), 5))
    source = "files"
    changed_lines: dict[str, list[int]] = {}
    deleted: list[str] = []
    diff_info: dict | None = None
    target_paths: list[str] = []

    if base is not None and (paths or symbol):
        return {"error": "--base requires a Git diff without explicit paths or symbol", "caveats": CAVEATS}
    comparison = {}
    if diff or base is not None:
        source = "git-diff"
        if base is not None:
            revision = _git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}")
            if revision.returncode:
                return {"error": f"cannot resolve base commit: {base}", "caveats": CAVEATS}
            head = _git(root, "rev-parse", "--verify", "HEAD")
            if head.returncode:
                return {"error": "cannot resolve HEAD", "caveats": CAVEATS}
            comparison = {"base": base, "base_commit": revision.stdout.strip(),
                          "head_commit": head.stdout.strip(), "target": "worktree"}
        diff_info = git_changes(root, comparison.get("base_commit", "HEAD"))
        if not diff_info["available"]:
            return {"error": diff_info["error"], "caveats": CAVEATS}
        target_paths = list(diff_info["paths"])
        changed_lines = diff_info["lines"]
        deleted = diff_info["deleted"]
    elif symbol:
        source = "symbol"
        found, candidates = _find_symbol(store, symbol)
        if not found:
            if candidates:
                return {"error": f"ambiguous symbol: {symbol}", "candidates": candidates,
                        "caveats": CAVEATS}
            return {"error": f"symbol not found in index: {symbol}", "caveats": CAVEATS}
        target_paths = [found["path"]]
    elif paths:
        try:
            target_paths = [_normalize_path(root, p) for p in paths]
        except (PermissionError, ValueError) as exc:
            return {"error": str(exc), "caveats": CAVEATS}
    else:
        return {"error": "provide paths, a symbol, or --diff", "caveats": CAVEATS}

    indexed = {r["path"]: r for r in store.all_files()}
    previous_symbols: dict[str, dict[str, str]] = defaultdict(dict)
    if source == "git-diff" and auto_index:
        refresh = [
            p for p in target_paths
            if p not in deleted
            and (p not in indexed or _target_stale(root, store.settings, indexed[p]))
        ]
        if refresh:
            from .indexer import index_repository

            if base is None:
                old_symbols = _symbols_in_files(store, [p for p in refresh if p in indexed])
                for s in sorted(old_symbols, key=lambda s: s["qualified_name"] != s["name"]):
                    previous_symbols[s["path"]].setdefault(s["name"], s["qualified_name"])
            index_repository(root, settings=store.settings, only=set(refresh))
            indexed = {r["path"]: r for r in store.all_files()}
    missing = [p for p in target_paths if p not in indexed]
    stale = [p for p in target_paths
             if p in indexed and _target_stale(root, store.settings, indexed[p])]
    target_paths = [p for p in target_paths if p in indexed]

    symbols_in_targets = _symbols_in_files(store, target_paths)
    changed_symbols = symbols_in_targets
    if source == "symbol":
        # Only the requested symbol is the change; siblings in the same file
        # are not, and their references are not evidence about it.
        changed_symbols = [s for s in symbols_in_targets if s["id"] == found["id"]]
    elif changed_lines:
        changed_symbols = [
            s for s in symbols_in_targets
            if any(s["start_line"] <= n <= s["end_line"] for n in changed_lines.get(s["path"], []))
        ]
    changed_ids = {s["id"] for s in changed_symbols}
    changed_symbol_names: dict[str, set[str]] = defaultdict(set)
    for s in changed_symbols:
        changed_symbol_names[s["path"]].add(s["name"])
    current_names: dict[str, set[str]] = {p: set() for p in set(target_paths) - set(stale)}
    for s in symbols_in_targets:
        if s["path"] in current_names:
            current_names[s["path"]].add(s["name"])
    baseline_unavailable: list[str] = []
    removed_keywords: list[dict] = []
    unverified_signatures: list[str] = []
    if comparison:
        removed_symbols, baseline_unavailable, removed_keywords, unverified_signatures = _baseline_removals(
            store, root, comparison["base_commit"], target_paths + missing, deleted, current_names,
        )
    else:
        removed_symbols = [
            {"name": name, "qualified_name": names[name], "path": p, "evidence": {"location": p}}
            for p, names in sorted(previous_symbols.items()) if p in current_names
            for name in sorted(names.keys() - current_names[p])
        ]
    keyword_calls = _removed_keyword_calls(store, root, removed_keywords)
    removed_by_path: dict[str, dict[str, dict]] = defaultdict(dict)
    for item in removed_symbols:
        removed_by_path[item["path"]][item["name"]] = item

    # Direct dependents: static importers plus resolved reference sites.
    direct: dict[str, dict] = {}
    ambiguous_removed_refs: list[dict] = []
    for p in target_paths:
        for imp in _importers(store, p):
            entry = direct.setdefault(imp["src"], {"path": imp["src"], "reasons": [],
                                                   "confidences": set()})
            entry["reasons"].append({
                "relation": "imports-changed-file", "target": p,
                "line": imp["line"], "module": imp["module"],
                "method": imp["method"], "confidence": imp["confidence"],
                "evidence": {"location": f"{imp['src']}:{imp['line']}"},
            })
            entry["confidences"].add(imp["confidence"])
        names = changed_symbol_names.get(p) if (changed_lines or source == "symbol") else None
        gone = removed_by_path.get(p, {})
        if names is not None:
            names = set(names) | gone.keys()
        for ref in _ref_sites(store, p, names):
            removed = gone.get(ref["target_name"])
            evidence = {"location": f"{ref['src']}:{ref['line']}"}
            if removed and (
                ref["method"] != "import-binding" or ref["kind"] != "call"
                or removed["qualified_name"] != removed["name"]
            ):
                # A module-level import can bind an object whose attributes
                # dispatch elsewhere. The module path and member spelling alone
                # do not connect the call to a deleted definition.
                ambiguous_removed_refs.append({
                    "target": p, "symbol": removed["name"],
                    "qualified_name": removed["qualified_name"], "method": ref["method"],
                    "reference_kind": ref["kind"], "confidence": "inferred", "evidence": evidence,
                })
                continue
            entry = direct.setdefault(ref["src"], {"path": ref["src"], "reasons": [],
                                                   "confidences": set()})
            conf = ref["confidence"]
            entry["reasons"].append({
                "relation": "references-removed-symbol" if removed else "references-changed-symbol",
                "target": p, "symbol": ref["target_name"],
                "line": ref["line"], "reference_kind": ref["kind"],
                "method": ref["method"], "confidence": conf,
                "evidence": evidence,
            })
            entry["confidences"].add(conf)

    def _conf(confidences: set[str]) -> str:
        return "confirmed" if confidences and confidences <= {"confirmed"} else "inferred"

    direct_list = []
    for entry in sorted(direct.values(), key=lambda e: e["path"]):
        if comparison:
            entry["reasons"].sort(key=lambda r: r["relation"] != "references-removed-symbol")
        direct_list.append({
            "path": entry["path"],
            "confidence": _conf(entry["confidences"]),
            "reasons": entry["reasons"][:12],
            "reason_count": len(entry["reasons"]),
            "evidence": entry["reasons"][0]["evidence"],
        })

    # Transitive dependents: reverse-import BFS. A path's confidence is the
    # weakest hop on it, and `via` is the whole chain back to a changed file,
    # not just the edge that happened to discover the node.
    edges = store.file_edges()
    if comparison:
        edges.sort(key=lambda e: (e["src"], e["dst"], e["line"], e["method"], e["module"]))
    reverse: dict[str, list[dict]] = defaultdict(list)
    for e in edges:
        reverse[e["dst"]].append(e)
    seen_depth = {p: 0 for p in target_paths}
    transitive: dict[str, dict] = {}
    queue = deque((p, 0, [], True) for p in target_paths)
    while queue:
        cur, d, path, all_confirmed = queue.popleft()
        if d >= depth:
            continue
        for e in reverse.get(cur, []):
            src = e["src"]
            if src in target_paths:
                continue
            hop_confirmed = all_confirmed and e["confidence"] == "confirmed"
            step = {"from": src, "to": cur, "line": e["line"], "method": e["method"],
                    "confidence": e["confidence"]}
            new_path = [step, *path]
            new_depth = d + 1
            previous = seen_depth.get(src)
            if previous is not None:
                if previous < new_depth:
                    continue
                # Same depth: an equal-length path with stronger confidence
                # replaces the recorded one and propagates the improvement.
                if previous == new_depth:
                    entry = transitive.get(src)
                    if entry is None or entry["all_confirmed"] or not hop_confirmed:
                        continue
                    entry["all_confirmed"] = hop_confirmed
                    entry["chain"] = new_path
                    queue.append((src, new_depth, new_path, hop_confirmed))
                    continue
            seen_depth[src] = new_depth
            transitive[src] = {"path": src, "depth": new_depth, "chain": new_path,
                               "all_confirmed": hop_confirmed}
            queue.append((src, new_depth, new_path, hop_confirmed))

    transitive_list = [{
        "path": v["path"], "depth": v["depth"],
        "confidence": "confirmed" if v["all_confirmed"] else "inferred",
        "via": v["chain"],
        "evidence": {"location": f"{v['chain'][-1]['from']}:{v['chain'][-1]['line']}"},
    } for v in sorted(transitive.values(), key=lambda x: (x["depth"], x["path"]))]
    transitive_list = [t for t in transitive_list if t["path"] not in direct]
    transitive_total = len(transitive_list)

    related_tests: list[dict] = []
    selected_test_paths: set[str] = set()
    reach: dict[str, dict] = {}
    if include_tests:
        test_rows = [dict(r) for r in store.conn.execute(
            "SELECT path FROM files WHERE is_test=1 ORDER BY path"
        ).fetchall()]
        test_rows = [r for r in test_rows if _is_test_module(r["path"])]
        included: dict[str, dict] = {}
        changed_by_stem = _paths_by_stem(target_paths)
        dependent_by_stem = _paths_by_stem([d["path"] for d in direct_list])
        importer_map: dict[str, list[dict]] = defaultdict(list)
        for e in edges:
            importer_map[e["dst"]].append(e)
        test_paths = {row["path"] for row in test_rows}
        # A test often reaches a changed file through intermediate modules: the
        # test imports the package, the package imports the changed file. Direct
        # import rules miss that. Follow importers up to a bounded depth for test
        # files only: tests are the leaves a user runs, and --depth controls the
        # dependent listing, not test discovery.
        seen_reach = set(target_paths)
        frontier = list(target_paths)
        for hop in range(1, 6):
            next_frontier: list[str] = []
            for dst in frontier:
                for e in importer_map.get(dst, []):
                    src = e["src"]
                    if src in test_paths and src not in reach:
                        reach[src] = {"depth": hop, "line": e["line"], "via": dst}
                    if src not in seen_reach:
                        seen_reach.add(src)
                        next_frontier.append(src)
            frontier = next_frontier
            if not frontier:
                break
        for row in test_rows:
            tp = row["path"]
            entry = included.setdefault(tp, {"path": tp, "rules": [], "confidences": set()})
            for p in target_paths:
                for e in importer_map.get(p, []):
                    if e["src"] == tp:
                        entry["rules"].append({
                            "rule": "test-imports-changed-file", "target": p,
                            "line": e["line"], "method": e["method"],
                            "confidence": "confirmed",
                            "evidence": {"location": f"{tp}:{e['line']}"},
                        })
                        entry["confidences"].add("confirmed")
            if _name_match_in(tp, changed_by_stem):
                entry["rules"].append({
                    "rule": "test-name-matches-changed-file",
                    "confidence": "inferred",
                    "evidence": {"location": tp, "method": "path-name-convention"},
                })
                entry["confidences"].add("inferred")
            if _name_match_in(tp, dependent_by_stem):
                entry["rules"].append({
                    "rule": "test-name-matches-dependent",
                    "confidence": "inferred",
                    "evidence": {"location": tp, "method": "path-name-convention"},
                })
                entry["confidences"].add("inferred")
        related_tests = [{
            "path": v["path"],
            "confidence": _conf(v["confidences"]),
            "rules": v["rules"],
            "evidence": v["rules"][0]["evidence"],
        } for v in sorted(included.values(), key=lambda x: x["path"]) if v["rules"]]
    related_tests_total = len(related_tests)
    selected_test_paths = {t["path"] for t in related_tests}
    related_tests = related_tests[:50]

    affected = target_paths + [d["path"] for d in direct_list] + [t["path"] for t in transitive_list]
    route_rows = _query_in(
        store,
        """SELECT r.method,r.path,r.handler,r.line,r.framework,f.path AS file
           FROM routes r JOIN files f ON f.id=r.file_id
           WHERE f.path IN ({marks})""",
        affected,
    )
    route_rows.sort(key=lambda r: (r["file"], r["line"]))
    affected_routes = [{
        "method": r["method"], "path": r["path"], "handler": r["handler"],
        "file": r["file"], "line": r["line"],
        "confidence": "heuristic",
        "reason": "route-defined-in-changed-or-dependent-file",
        "evidence": {"extractor": r["framework"], "location": f"{r['file']}:{r['line']}"},
    } for r in route_rows]
    if comparison:
        for route in affected_routes:
            chain = transitive.get(route["file"], {}).get("chain", [])
            route["via"] = [
                {**step, "evidence": {"location": f"{step['from']}:{step['line']}"}}
                for step in chain
            ]
    routes_total = len(affected_routes)
    affected_routes = affected_routes[:100]

    model_rows = _query_in(
        store,
        """SELECT s.name,s.qualified_name,s.kind,f.path,s.start_line
           FROM symbols s JOIN files f ON f.id=s.file_id
           WHERE s.tags LIKE '%db_model%' AND f.path IN ({marks})""",
        affected,
    )
    model_rows.sort(key=lambda m: (m["path"], m["start_line"]))
    related_models = [{
        "name": m["name"], "qualified_name": m["qualified_name"], "kind": m["kind"],
        "path": m["path"], "line": m["start_line"],
        "confidence": "heuristic",
        "reason": "model-defined-in-changed-or-dependent-file",
        "evidence": {"method": "base-class-name-heuristic",
                     "location": f"{m['path']}:{m['start_line']}"},
    } for m in model_rows]
    models_total = len(related_models)
    related_models = related_models[:100]

    # Explicit blind spots, not silent omissions.
    blind: list[dict] = []
    if missing:
        blind.append({
            "kind": "changed-files-not-indexed",
            "count": len(missing),
            "message": ("Changed files are absent from the index, so their symbols and "
                        "dependents are unknown."),
            "items": missing[:50],
        })
    if stale:
        blind.append({
            "kind": "index-stale",
            "count": len(stale),
            "message": ("Changed files differ from their indexed row, so symbol ranges and "
                        "edges may be out of date. Re-run `repograph index .`."),
            "items": stale[:50],
        })
    symbols_total = len(changed_symbols)
    truncated_lists = [
        name for name, total, cap in (
            ("symbols", symbols_total, 200),
            ("removed_keyword_parameters", len(removed_keywords), 50),
            ("removed_keyword_calls", len(keyword_calls), 100),
            ("transitive_dependents", transitive_total, 200),
            ("related_tests", related_tests_total, 50),
            ("affected_routes", routes_total, 100),
            ("related_models", models_total, 100),
        ) if total > cap
    ]
    if truncated_lists:
        blind.append({
            "kind": "output-truncated",
            "count": len(truncated_lists),
            "message": ("One or more lists are capped for output; the summary reports the "
                        "true totals. Narrow the target or raise --depth before trusting "
                        "the list as complete."),
            "items": truncated_lists,
        })
    if target_paths:
        related_names: set[str] = set()
        for p in target_paths:
            related_names |= _tokens(_stem(p))
        for s in changed_symbols:
            related_names |= _tokens(s["name"])

        unres = _query_in(
            store,
            """SELECT f.path, i.line, i.module, i.note FROM imports i JOIN files f ON f.id=i.file_id
               WHERE f.path IN ({marks}) AND i.kind='unresolved'""",
            target_paths,
        )
        unres.sort(key=lambda r: (r["path"], r["line"]))
        dyn = _query_in(
            store,
            """SELECT f.path, i.line, i.module FROM imports i JOIN files f ON f.id=i.file_id
               WHERE f.path IN ({marks}) AND i.kind='dynamic'""",
            target_paths,
        )
        dyn.sort(key=lambda r: (r["path"], r["line"]))
        ext_rows = _query_in(
            store,
            """SELECT DISTINCT i.module FROM imports i JOIN files f ON f.id=i.file_id
               WHERE f.path IN ({marks}) AND i.kind='external'""",
            target_paths,
        )
        ext = sorted({r["module"] for r in ext_rows})[:30]
        errs = _query_in(
            store,
            "SELECT path, parse_error FROM files WHERE parsed=0 AND path IN ({marks})",
            target_paths,
        )
        errs.sort(key=lambda r: r["path"])
        if unres:
            unres_items = [{
                "file": r["path"], "line": r["line"], "module": r["module"],
                "note": r["note"],
                "related": bool(_tokens(r["module"]) & related_names),
            } for r in unres]
            # Plausibly-related unknowns first: they are the ones most likely to
            # hide a dependency on this change.
            unres_items.sort(key=lambda i: not i["related"])
            blind.append({"kind": "unresolved-internal-imports", "count": len(unres_items),
                          "message": "Imports in the changed files that look internal but could not be resolved; dependencies through them are unknown.",
                          "items": unres_items[:20]})
        if dyn:
            dyn_items = [{
                "file": r["path"], "line": r["line"], "module": r["module"],
                "related": bool(_tokens(r["module"]) & related_names),
            } for r in dyn]
            dyn_items.sort(key=lambda i: not i["related"])
            blind.append({"kind": "dynamic-imports", "count": len(dyn_items),
                          "message": "Dynamic imports in the changed files were resolved syntactically but their runtime targets may differ.",
                          "items": dyn_items[:20]})
        if ext:
            blind.append({"kind": "external-imports", "count": len(ext),
                          "message": "External packages were not analyzed; only their local import sites are known.",
                          "items": ext})
        if errs:
            blind.append({"kind": "parse-errors", "count": len(errs),
                          "message": "Files that failed to parse contribute no symbols or edges.",
                          "items": [{"file": r["path"], "error": r["parse_error"]} for r in errs]})
        unreached_tests = sorted(set(reach) - selected_test_paths)
        if unreached_tests:
            blind.append({
                "kind": "test-selection-reachability",
                "count": len(unreached_tests),
                "message": ("Test files reachable through dependent modules but not in the "
                            "selected list. The list is a selection, not the full impact; run "
                            "these or the suite before trusting it."),
                "items": unreached_tests[:50],
            })
        no_dep = [p for p in target_paths if not _importers(store, p)]
        if no_dep:
            blind.append({"kind": "no-static-dependents", "count": len(no_dep),
                          "message": "No static dependents were found. The code may still be used dynamically, as an entry point, or outside this repository.",
                          "items": no_dep})
    repo_counts = dict(store.conn.execute(
        "SELECT kind, COUNT(*) FROM imports WHERE kind IN ('unresolved','dynamic') GROUP BY kind"
    ).fetchall())
    repo_parse_errors = store.conn.execute(
        "SELECT COUNT(*) FROM files WHERE parsed=0"
    ).fetchone()[0]
    if repo_parse_errors:
        blind.append({"kind": "repo-parse-errors", "count": repo_parse_errors,
                      "message": "Files with parse errors contribute no symbols or edges anywhere in the index."})
    if deleted:
        blind.append({"kind": "deleted-files", "count": len(deleted),
                      "message": ("Deleted files have no current symbols or resolved current edges. "
                                  "Inspect unresolved imports and remaining call sites manually."
                                  if comparison else
                                  "Deleted files have no current symbols; impact is based on remaining importers only."),
                      "items": deleted[:20]})
    if baseline_unavailable:
        blind.append({
            "kind": "baseline-symbols-unavailable",
            "count": len(baseline_unavailable),
            "message": "RepoGraph could not compare symbols in these files across both sides.",
            "items": baseline_unavailable[:50],
        })
    if removed_symbols:
        blind.append({
            "kind": "removed-symbols",
            "count": len(removed_symbols),
            "message": ("Names present at the base commit are absent from their current file. "
                        "Resolved surviving references are listed as references-removed-symbol."
                        if comparison else
                        "Symbols present in the previous index of a changed file are gone after "
                        "refresh. Remaining call sites are listed as references-removed-symbol."),
            "items": [{"name": s["name"], "path": s["path"]} for s in removed_symbols[:50]],
        })
    if unverified_signatures:
        blind.append({
            "kind": "keyword-signatures-unavailable",
            "count": len(unverified_signatures),
            "message": "Python signatures could not be compared where parsing or definition identity was ambiguous.",
            "items": unverified_signatures[:50],
        })
    if removed_keywords:
        blind.append({
            "kind": "removed-keyword-call-coverage",
            "count": len(removed_keywords),
            "message": ("Keyword call checks cover written keywords in direct named-import calls. "
                        "Method dispatch, inherited constructors, re-exports, same-file calls, "
                        "unpacked keyword dictionaries and external callers may go unreported."),
        })
    if ambiguous_removed_refs:
        blind.append({
            "kind": "ambiguous-removed-symbol-references",
            "count": len(ambiguous_removed_refs),
            "message": ("These sites share a name and module with a removed definition. "
                        "Their binding to that definition could not be established statically."),
            "items": ambiguous_removed_refs[:50],
        })

    needles = {_stem(p) for p in target_paths if _stem(p)}
    needles |= {s["name"] for s in changed_symbols[:5]}
    docs = _doc_mentions(root, needles, limit=10)

    by_layer = defaultdict(int)
    for p in target_paths:
        by_layer[_classify_layer(p)] += 1

    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source": source,
        "target": {
            "paths": target_paths,
            "symbols": [{
                "name": s["name"], "qualified_name": s["qualified_name"], "kind": s["kind"],
                "path": s["path"], "lines": [s["start_line"], s["end_line"]],
                "changed_by_hunk": s["id"] in changed_ids,
                "evidence": {"location": f"{s['path']}:{s['start_line']}"},
            } for s in changed_symbols[:200]],
            "symbols_total": symbols_total,
            "symbols_truncated": symbols_total > 200,
            "changed_lines": changed_lines,
            "removed_symbols": removed_symbols[:50],
            "removed_symbols_total": len(removed_symbols),
            "removed_keyword_parameters": removed_keywords[:50],
            "removed_keyword_parameters_total": len(removed_keywords),
            "deleted": deleted,
            "missing_from_index": missing,
            "diff": {"untracked": diff_info["untracked"], **comparison} if diff_info else None,
        },
        "changed_files": target_paths,
        "removed_keyword_calls": keyword_calls[:100],
        "removed_keyword_calls_total": len(keyword_calls),
        "direct_dependents": direct_list,
        "transitive_dependents": transitive_list[:200],
        "transitive_dependents_total": transitive_total,
        "transitive_dependents_truncated": transitive_total > 200,
        "related_tests": related_tests,
        "related_tests_total": related_tests_total,
        "related_tests_truncated": related_tests_total > 50,
        "affected_routes": affected_routes,
        "affected_routes_total": routes_total,
        "affected_routes_truncated": routes_total > 100,
        "related_models": related_models,
        "related_models_total": models_total,
        "related_models_truncated": models_total > 100,
        "architecture": {
            "layers": dict(by_layer),
            "documentation_mentions": docs,
            "note": "Documentation matches are lexical and only point to where a concept is discussed.",
        },
        "blind_spots": blind,
        "repo_health": {
            "unresolved_imports": repo_counts.get("unresolved", 0),
            "dynamic_imports": repo_counts.get("dynamic", 0),
            "note": "Repository-wide counts; they are not scoped to this change.",
        },
        "caveats": CAVEATS,
        "summary": {
            "changed_files": len(target_paths),
            "changed_symbols": len(changed_symbols),
            "direct_dependents": len(direct_list),
            "transitive_dependents": transitive_total,
            "related_tests": related_tests_total,
            "affected_routes": routes_total,
            "related_models": models_total,
            "completeness": "partial" if blind else "partial-static",
            "confidence_counts": {
                "confirmed": sum(1 for d in direct_list if d["confidence"] == "confirmed"),
                "inferred": sum(1 for d in direct_list if d["confidence"] == "inferred"),
            },
        },
    }
