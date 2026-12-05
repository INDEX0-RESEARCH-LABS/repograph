"""Markdown rendering for an evidence-backed impact review."""

from __future__ import annotations

import re


def _code(value: str) -> str:
    value = value.replace("\r", r"\r").replace("\n", r"\n")
    fence = "`" * (1 + max((len(m) for m in re.findall(r"`+", value)), default=0))
    padding = " " if value.startswith(("`", " ")) or value.endswith(("`", " ")) else ""
    return f"{fence}{padding}{value}{padding}{fence}"


def render_review(data: dict) -> str:
    target = data["target"]
    rows = ["# RepoGraph impact review", ""]
    comparison = target["diff"]
    if comparison and "base_commit" in comparison:
        rows.extend([
            f"Base {_code(comparison['base'])} at {_code(comparison['base_commit'])}.",
            f"Worktree at HEAD {_code(comparison['head_commit'])}, including local changes.",
            "",
        ])
    elif comparison:
        rows.extend(["Worktree comparison against HEAD, including local changes.", ""])

    def section(title: str, entries: list[str], total: int | None = None) -> None:
        count = len(entries) if total is None else total
        rows.extend([f"## {title} ({count})", ""])
        rows.extend(entries[:12] or ["No static evidence to show in this section."])
        hidden = count - min(12, len(entries))
        if hidden:
            rows.append(f"- {hidden} additional entries omitted. Use JSON or narrow the scope.")
        rows.append("")

    removals = target["removed_symbols"]
    baseline_locations = {(s["path"], s["name"]): s["evidence"]["location"] for s in removals}
    removed_calls = []
    dependents = data["direct_dependents"]
    for dependent in dependents:
        for reason in dependent["reasons"]:
            if reason["relation"] != "references-removed-symbol":
                continue
            location = _code(reason["evidence"]["location"])
            symbol = _code(reason["symbol"])
            origin = _code(baseline_locations.get((reason["target"], reason["symbol"]), reason["target"]))
            removed_calls.append(f"- [{reason['confidence']}] {location} references {symbol}, defined at {origin} before the change.")
    section("References to removed symbols", removed_calls)
    if comparison and "base_commit" in comparison:
        section("Calls using removed keywords", [
            f"- [{c['confidence']}] {_code(c['evidence']['location'])} passes "
            f"{_code(c['parameter'] + '=')} to {_code(c['qualified_name'])} in {_code(c['target'])}."
            for c in data["removed_keyword_calls"]
        ], data["removed_keyword_calls_total"])
        keyword_notes = {
            "absorbed-by-kwargs": " The current signature still accepts arbitrary keywords.",
            "positional-only": " The name is positional-only in the current signature.",
            "removed": "",
        }
        section("Removed keyword parameters", [
            f"- [{p['confidence']}] {_code(p['qualified_name'])} lost explicit keyword "
            f"{_code(p['parameter'] + '=')} at {_code(p['evidence']['location'])} in the base. "
            f"Current definition {_code(p['current_evidence']['location'])}."
            + keyword_notes[p["change"]]
            for p in target["removed_keyword_parameters"]
        ], target["removed_keyword_parameters_total"])
    section("Removed symbols", [
        f"- {_code(s['qualified_name'])} at {_code(s['evidence']['location'])} before the change."
        for s in removals
    ], target["removed_symbols_total"])
    section("Affected routes", [
        f"- [{r['confidence']}] {_code(r['method'] + ' ' + r['path'])} at {_code(r['evidence']['location'])}"
        + (" via " + " → ".join(_code(step["evidence"]["location"]) for step in r["via"])
           + f" → {_code(r['via'][-1]['to'])}" if r.get("via") else "")
        for r in data["affected_routes"]
    ], data["affected_routes_total"])
    section("Tests to inspect", [
        f"- [{test['confidence']}] {_code(test['path'])} at {_code(test['evidence']['location'])}"
        + " (" + ", ".join(dict.fromkeys(rule["rule"] for rule in test["rules"])) + ")"
        for test in data["related_tests"]
    ], data["related_tests_total"])
    section("Changed files", [
        f"- {_code(path)}" for path in sorted(set(data["changed_files"]) |
                                             set(target["deleted"]) |
                                             set(target["missing_from_index"]))
    ])
    section("Direct dependents", [
        f"- [{d['confidence']}] {_code(d['path'])} at {_code(d['evidence']['location'])}"
        for d in dependents
    ])
    section("Transitive dependents", [
        f"- [{d['confidence']}] " + " → ".join(
            _code(f"{step['from']}:{step['line']}") for step in d["via"]
        ) + f" → {_code(d['via'][-1]['to'])}"
        for d in data["transitive_dependents"]
    ], data["transitive_dependents_total"])
    rows.extend(["## Blind spots", ""])
    for spot in data["blind_spots"]:
        rows.append(f"- **{spot['kind']}** ({spot['count']}). {spot['message']}")
        items = spot.get("items", [])
        if spot["kind"] == "ambiguous-removed-symbol-references":
            for item in items[:5]:
                rows.append(f"  - [{item['confidence']}] {_code(item['evidence']['location'])}"
                            f" may match {_code(item['qualified_name'])} in {_code(item['target'])}.")
            if spot["count"] > 5:
                rows.append(f"  - {spot['count'] - 5} additional sites omitted here.")
        if items and all(isinstance(item, str) for item in items):
            rows[-1] += " " + ", ".join(_code(item) for item in items[:5]) + "."
            omitted = spot["count"] - min(5, len(items))
            if omitted > 0:
                rows[-1] += f" {omitted} additional items omitted here."
    if any(d["reason_count"] > len(d["reasons"]) for d in dependents):
        hidden = sum(d["reason_count"] - len(d["reasons"]) for d in dependents)
        rows.append(f"- {hidden} additional direct-dependent reasons were capped by analysis.")
    rows.extend(["", "Absence of static evidence does not establish safety. Run the full suite.", ""])
    return "\n".join(rows)
