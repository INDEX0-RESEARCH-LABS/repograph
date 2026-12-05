from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path


def run_cli(repo: Path, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("REPOGRAPH_ROOT", None)
    return subprocess.run(
        [sys.executable, "-m", "repograph", *args],
        cwd=repo, capture_output=True, text=True, timeout=120, env=env,
    )


def test_version_and_init(repo: Path):
    from repograph import __version__

    out = run_cli(repo, "version")
    assert out.returncode == 0
    assert out.stdout.strip() == __version__
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)

    out = run_cli(repo, "init", str(repo))
    assert out.returncode == 0
    assert (repo / ".repograph" / "config.json").exists()


def test_index_status_search_json(repo: Path):
    out = run_cli(repo, "index", str(repo), "--json")
    assert out.returncode == 0, out.stderr
    stats = json.loads(out.stdout)
    assert stats["files_scanned"] == 20
    assert stats["added"] == 20
    assert stats["parse_errors"] == 1

    out = run_cli(repo, "status", str(repo), "--json")
    assert out.returncode == 0, out.stderr
    status = json.loads(out.stdout)
    assert status["files"] == 20
    assert status["symbols"] > 0

    out = run_cli(repo, "search", "cancel", "--root", str(repo), "--json")
    assert out.returncode == 0, out.stderr
    data = json.loads(out.stdout)
    names = {s["name"] for s in data["symbols"]}
    assert "cancel" in names
    assert data["text"]


def test_impact_refs_graph_arch_json(repo: Path):
    assert run_cli(repo, "index", str(repo)).returncode == 0

    out = run_cli(repo, "impact", "src/shop/services/subscription.py",
                  "--root", str(repo), "--json")
    assert out.returncode == 0, out.stderr
    impact = json.loads(out.stdout)
    assert impact["summary"]["changed_files"] == 1
    assert impact["direct_dependents"]

    out = run_cli(repo, "refs", "cancel", "--root", str(repo), "--json")
    assert out.returncode == 0, out.stderr
    refs = json.loads(out.stdout)
    assert refs["definitions"]

    out = run_cli(repo, "graph", "--cycles", "--root", str(repo), "--json")
    assert out.returncode == 0, out.stderr
    cycles = json.loads(out.stdout)["cycles"]
    assert any(any("billing.py" in p for p in c) and any("subscription.py" in p for p in c)
               for c in cycles)

    out = run_cli(repo, "arch", "--root", str(repo), "--json")
    assert out.returncode == 0, out.stderr
    arch = json.loads(out.stdout)
    assert arch["files"] == 20
    assert arch["database_models"]
    # Architecture counts must disclose what the edge count omits.
    assert arch["dynamic_imports"] == 2
    assert arch["unresolved_imports"] == 0
    assert any("not a census" in line for line in arch["limitations"])


def test_missing_index_fails_cleanly(repo: Path):
    out = run_cli(repo, "status", str(repo))
    assert out.returncode == 1
    assert "no index found" in out.stderr
    assert "run: repograph index" in out.stderr


def test_impact_ambiguous_symbol_exits_2(repo: Path):
    extra = repo / "src" / "shop" / "extra.py"
    extra.write_text("class Subscription:\n    pass\n", encoding="utf-8")
    assert run_cli(repo, "index", str(repo)).returncode == 0
    out = run_cli(repo, "impact", "--symbol", "Subscription", "--root", str(repo), "--json")
    assert out.returncode == 2
    assert "ambiguous" in json.loads(out.stdout)["error"]


def test_setup_records_a_working_command(repo: Path, tmp_path: Path):
    out = run_cli(repo, "setup", str(repo), "--yes")
    assert out.returncode == 0, out.stderr

    entry = json.loads((repo / ".mcp.json").read_text())["mcpServers"]["repograph"]
    assert "serve" in entry["args"]
    assert str(repo.resolve()) in entry["args"]
    assert (repo / ".claude" / "skills" / "repograph" / "SKILL.md").is_file()

    # The recorded launch must work from any working directory.
    check = subprocess.run(
        [entry["command"], *entry["args"], "--help"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60,
    )
    assert check.returncode == 0, check.stderr

    again = run_cli(repo, "setup", str(repo), "--yes")
    assert "already configured" in again.stdout


def test_impact_reviews_committed_removal_from_a_fresh_checkout(tmp_path: Path):
    repo = tmp_path / "project"
    repo.mkdir()

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", "-c", "user.name=Reviewer", "-c", "user.email=review@example.invalid",
             *args], cwd=repo, text=True,
        ).strip()

    git("init", "-q")
    (repo / "service.py").write_text(
        "def keep():\n    return 1\n\ndef removed():\n    return 2\n", encoding="utf-8")
    (repo / "client").mkdir()
    (repo / "client" / "__init__.py").touch()
    (repo / "client" / "worker.py").write_text(
        "from service import removed\n\ndef run():\n    return removed()\n", encoding="utf-8")
    (repo / "api.py").write_text(
        'from client.worker import run\n\n@app.post("/jobs")\ndef jobs():\n    return run()\n',
        encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "base")
    baseline = git("rev-parse", "HEAD")
    git("branch", "review-base")
    (repo / "service.py").write_text("def keep():\n    return 1\n", encoding="utf-8")
    git("add", "service.py")
    git("commit", "-qm", "remove service function")

    args = ("impact", "--base", "review-base")
    first = run_cli(repo, *args, "--markdown")
    assert first.returncode == 0, first.stderr
    assert baseline in first.stdout
    assert "[confirmed] `client/worker.py:4`" in first.stdout
    assert "`service.py:4`" in first.stdout
    assert "[heuristic] `POST /jobs`" in first.stdout
    assert "`api.py:1` → `client/worker.py:1`" in first.stdout
    assert "Blind spots" in first.stdout

    assert run_cli(repo, "index", "--force").returncode == 0
    assert run_cli(repo, *args, "--markdown").stdout == first.stdout
    result = run_cli(repo, *args, "--json")
    assert result.returncode == 0, result.stderr
    data = json.loads(result.stdout)
    assert data["schema_version"] == 1
    assert data["target"]["diff"]["base_commit"] == baseline
    assert data["target"]["removed_symbols"][0]["name"] == "removed"
    assert any(r["relation"] == "references-removed-symbol" and r["confidence"] == "confirmed"
               and r["evidence"]["location"] == "client/worker.py:4"
               for d in data["direct_dependents"] for r in d["reasons"])


def test_review_discloses_unparseable_target_and_handles_empty_diff(tmp_path: Path):
    repo = tmp_path
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    service = repo / "service.py"
    service.write_text("def keep():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Reviewer", "-c", "user.email=review@example.invalid",
         "commit", "-qm", "base"], cwd=repo, check=True,
    )

    empty = run_cli(repo, "impact", "--base", "HEAD", "--markdown")
    assert empty.returncode == 0, empty.stderr
    assert "## Changed files (0)" in empty.stdout
    assert "Absence of static evidence does not establish safety." in empty.stdout

    service.write_text("def keep(:\n", encoding="utf-8")
    partial = run_cli(repo, "impact", "--base", "HEAD", "--json")
    assert partial.returncode == 0, partial.stderr
    data = json.loads(partial.stdout)
    assert data["target"]["removed_symbols"] == []
    assert next(b for b in data["blind_spots"]
                if b["kind"] == "baseline-symbols-unavailable")["items"] == ["service.py"]

    invalid = run_cli(repo, "impact", "--base=--help", "--json")
    assert invalid.returncode == 2
    assert "cannot resolve base commit" in json.loads(invalid.stdout)["error"]


def test_review_separates_ambiguous_removed_methods_from_named_imports(tmp_path: Path):
    repo = tmp_path

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=Reviewer", "-c", "user.email=review@example.invalid",
             *args], cwd=repo, check=True, capture_output=True,
        )

    git("init", "-q")
    service = repo / "service.py"
    service.write_text(
        "class OldStack:\n    def pop(self):\n        return 1\n\n"
        "session = {}\n\ndef gone():\n    return 2\n", encoding="utf-8",
    )
    (repo / "caller.py").write_text(
        "from service import session, gone as alias\n\n"
        "def run():\n    session.pop('key')\n    alias()\n", encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-qm", "base")
    service.write_text("class OldStack:\n    pass\n\nsession = {}\n", encoding="utf-8")

    output = run_cli(repo, "impact", "--base", "HEAD", "--json")
    assert output.returncode == 0, output.stderr
    data = json.loads(output.stdout)
    caller = next(d for d in data["direct_dependents"] if d["path"] == "caller.py")
    removed_refs = {
        reason["evidence"]["location"] for reason in caller["reasons"]
        if reason["relation"] == "references-removed-symbol"
    }
    assert removed_refs == {"caller.py:5"}
    spot = next(b for b in data["blind_spots"] if b["kind"] == "ambiguous-removed-symbol-references")
    assert spot["count"] == 1
    assert spot["items"][0]["evidence"]["location"] == "caller.py:4"
    assert spot["items"][0]["qualified_name"] == "OldStack.pop"

    markdown = run_cli(repo, "impact", "--base", "HEAD", "--markdown")
    assert markdown.returncode == 0, markdown.stderr
    findings, blind_spots = markdown.stdout.split("## Blind spots", 1)
    assert "caller.py:5" in findings
    assert "caller.py:4" not in findings
    assert "caller.py:4" in blind_spots


def test_review_reports_removed_python_keywords_and_surviving_named_call(tmp_path: Path):
    repo = tmp_path

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=Reviewer", "-c", "user.email=review@example.invalid",
             *args], cwd=repo, check=True, capture_output=True,
        )

    git("init", "-q")
    service = repo / "service.py"
    service.write_text(
        "class Parameter:\n"
        "    def __init__(self, label, *, autocompletion=None, other=None):\n"
        "        pass\n\n"
        "def render(pos, /, stale=None, *, kept=None):\n    pass\n\n"
        "def wrapper(*, legacy=None):\n    pass\n", encoding="utf-8",
    )
    (repo / "client.py").write_text(
        "from service import render as show\n\n"
        "show(1,\n     stale=True)\n"
        "def other(*, stale):\n    pass\n"
        "other(stale=True)\n", encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-qm", "base")
    service.write_text(
        "class Parameter:\n"
        "    def __init__(self, label, *, other=None):\n"
        "        pass\n\n"
        "def render(stale, /, *, kept=None):\n    pass\n\n"
        "def wrapper(**kwargs):\n    pass\n", encoding="utf-8",
    )

    output = run_cli(repo, "impact", "--base", "HEAD", "--json")
    assert output.returncode == 0, output.stderr
    data = json.loads(output.stdout)
    parameters = data["target"]["removed_keyword_parameters"]
    assert [(p["qualified_name"], p["parameter"], p["change"]) for p in parameters] == [
        ("Parameter.__init__", "autocompletion", "removed"),
        ("render", "stale", "positional-only"),
        ("wrapper", "legacy", "absorbed-by-kwargs"),
    ]
    assert parameters[0]["confidence"] == "confirmed"
    assert parameters[0]["evidence"]["location"] == "service.py:2"
    assert parameters[0]["current_evidence"]["location"] == "service.py:2"
    assert [c["evidence"]["location"] for c in data["removed_keyword_calls"]] == ["client.py:4"]
    assert data["removed_keyword_calls"][0]["confidence"] == "inferred"
    assert any(s["kind"] == "removed-keyword-call-coverage" for s in data["blind_spots"])

    markdown = run_cli(repo, "impact", "--base", "HEAD", "--markdown")
    assert markdown.returncode == 0, markdown.stderr
    assert "`Parameter.__init__` lost explicit keyword `autocompletion=`" in markdown.stdout
    assert "`client.py:4`" in markdown.stdout
    assert "still accepts arbitrary keywords" in markdown.stdout
