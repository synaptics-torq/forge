from pathlib import Path
import json
import os
import pytest
import subprocess
import sys
import tarfile
import yaml

from .support import (
    _write_image_component,
    _remove_from_local_cache,
    FORGE_ROOT,
    SOURCE_ROOT,
    _commit,
    _create_repo,
    components,
)


def test_source_launcher_help(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "torq.forge", "--help"],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(SOURCE_ROOT)},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    assert "Build repository components" in result.stdout


@pytest.mark.parametrize("argv", [
    ["clean", "base"],
    ["get-source-hash", "base"],
    ["check-cache", "base"],
    ["check", "--batch", "base"],
    ["build", "--json-output", "output.json", "base"],
    ["download-archive", "--manifest", "manifest.json", "--output", "file"],
])
def test_removed_commands_and_options_are_rejected(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        components._parse_args(argv)
    assert error.value.code == 2


def test_workingtree_check_only_runs_for_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks = []

    class FakeProject:
        def __init__(self, *args, **kwargs):
            pass

        def build(self, names):
            return {}

    monkeypatch.setattr(components, "Project", FakeProject)
    monkeypatch.setattr(
        components, "_check_workingtree", lambda: checks.append("checked")
    )

    assert components.main(
        ["build", "--cache-dir", str(tmp_path / "cache"), "base"]
    ) == 0
    assert checks == ["checked"]


def test_check_cache_batch_reports_status_and_reuses_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    original_lookup = project.cache.lookup_source_hash
    lookups: list[str] = []

    def lookup_source_hash(component):
        lookups.append(component.name)
        return original_lookup(component)

    monkeypatch.setattr(project.cache, "lookup_source_hash", lookup_source_hash)
    project.build(["app"])
    lookups.clear()
    assert all(project.check_caches(["app", "base"]).values())
    assert lookups.count("base") == 1

    _remove_from_local_cache(project, "base")
    lookups.clear()
    assert not any(project.check_caches(["app", "base"]).values())
    assert lookups.count("base") == 1


def test_check_cache_batch_cli_reports_misses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    monkeypatch.setattr(components, "REPO_ROOT", repo)

    assert components.main([
        "--ignore-dirty", "check", "--cache-dir",
        str(tmp_path / "cache"), "app", "base",
    ]) == 0
    assert capsys.readouterr().out == "app\tmiss\nbase\tmiss\n"


def test_cache_json_output_is_written_to_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "cache-results.json"

    assert components.main([
        "--ignore-dirty", "check", "--artifact-manifest", str(output),
        "--cache-dir", str(tmp_path / "cache"), "app", "base",
    ]) == 0

    assert json.loads(output.read_text()) == {
        "app": {"hit": False},
        "base": {"hit": False},
    }
    stdout = capsys.readouterr().out
    assert "Cache check complete: 0 hit(s), 2 miss(es)" in stdout
    assert "app: miss" in stdout
    assert not stdout.startswith("{")


def test_cache_pretty_summary_includes_all_descendants_and_reuses_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    for name in ("extra", "leaf", "unused"):
        directory = repo / "build/components" / name
        directory.mkdir()
        (directory / "manifest.yml").write_text(f"type: archive\nartifact: {name}-output\n")
    extra = repo / "build/components/extra/manifest.yml"
    extra.write_text(extra.read_text() + "dependencies: [leaf, base]\n")
    app = repo / "build/components/app/manifest.yml"
    app.write_text(app.read_text().replace("  - base\n", "  - extra\n  - base\n"))
    _commit(repo, "add shared and uncached dependencies")
    cache = tmp_path / "cache"
    project = components.Project(repo, cache, "HEAD")
    project.build(["base"])
    lookups: list[str] = []
    original_lookup = components.LocalCache.lookup_source_hash

    def lookup_source_hash(self, component):
        lookups.append(component.name)
        return original_lookup(self, component)

    monkeypatch.setattr(components.LocalCache, "lookup_source_hash", lookup_source_hash)
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "results.json"
    summary = tmp_path / "summary.md"
    capsys.readouterr()
    assert components.main([
        "check", "--cache-dir", str(cache),
        "--pretty-summary", str(summary), "--artifact-manifest", str(output), "app",
    ]) == 0
    manifest = json.loads(output.read_text())
    assert {name: entry["hit"] for name, entry in manifest.items()} == {
        "app": False, "extra": False, "leaf": False, "base": True,
    }
    text = summary.read_text()
    assert text.startswith("\nCache status: 1 hit, 3 misses across 4 components.\n")
    assert "Cache status: 1 hit, 3 misses across 4 components.\n" in text
    assert "<details>\n<summary>Dependency graph</summary>" in text
    assert "```mermaid\nflowchart TD\n" in text
    assert 'n0["app<br/>miss"]:::miss' in text
    assert 'n1["base<br/>hit"]:::hit' in text
    assert 'n2["extra<br/>miss"]:::miss' in text
    assert 'n3["leaf<br/>miss"]:::miss' in text
    for edge in ("n0 --> n1", "n0 --> n2", "n2 --> n1", "n2 --> n3"):
        assert edge in text
    assert "classDef hit fill:#dcfce7" in text
    assert "classDef miss fill:#fee2e2" in text
    assert text.endswith("</details>\n")
    assert text.count('["base<br/>') == 1
    assert "unused" not in text
    assert lookups.count("base") == 1
    assert lookups.count("leaf") == 1


@pytest.mark.parametrize("hit", [False, True])
def test_cache_pretty_summary_reports_per_component_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], hit: bool,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    cache = tmp_path / "cache"
    project = components.Project(repo, cache, "HEAD")
    if hit:
        project.build(["app"])
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    summary = tmp_path / "summary.md"
    capsys.readouterr()
    assert components.main([
        "check", "--cache-dir", str(cache),
        "--pretty-summary", str(summary), "app",
    ]) == 0
    status = "hit" if hit else "miss"
    assert capsys.readouterr().out == f"app\t{status}\n"
    for name in ("app", "base"):
        assert f'["{name}<br/>{status}"]:::{status}' in summary.read_text()


def test_cache_pretty_summary_includes_named_artifacts_and_build_image(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    (repo / "build/components/base/manifest.yml").write_text(
        "type: archive\nartifacts: {selected: base-output}\n"
    )
    (repo / "build/components/app/manifest.yml").write_text(
        "type: archive\nartifact: app-output\n"
        "dependencies: [base:selected]\n"
        "docker_image: {type: component, name: end}\n"
    )
    image = repo / "build/components/end"
    image.mkdir()
    _write_image_component(image, repo)
    _commit(repo, "declare named and implicit image dependencies")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    summary = tmp_path / "summary.md"
    assert project.check_caches(["app"], pretty_summary=summary) == {"app": None}
    text = summary.read_text()
    assert 'n0 -->|"selected"| n1' in text
    assert "n0 --> n2" in text
    assert 'n2["end<br/>miss"]:::miss' in text


def test_cache_pretty_summary_write_failure_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    assert components.main([
        "check", "--cache-dir", str(tmp_path / "cache"),
        "--pretty-summary", str(tmp_path), "app",
    ]) == 1
    assert "Unable to write pretty summary" in capsys.readouterr().err


def test_build_json_output_is_written_to_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "build-results.json"

    assert components.main([
        "--ignore-dirty", "build", "--artifact-manifest", str(output),
        "--cache-dir", str(tmp_path / "cache"), "app",
    ]) == 0

    result = json.loads(output.read_text())
    assert {"app", "base"} <= result.keys()
    assert all(component["source_hash"] for component in result.values())
    stdout = capsys.readouterr().out
    assert "Build complete:" in stdout
    assert not stdout.startswith("{")


def test_fetch_action_handles_archives_and_plain_files(tmp_path: Path) -> None:
    action = yaml.safe_load(
        (FORGE_ROOT / ".github/actions/fetch-forge-artifacts/action.yml").read_text()
    )
    run = action["runs"]["steps"][0]["run"]
    content = tmp_path / "content"
    content.write_text("artifact content")
    archive = tmp_path / "archive.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(content, arcname="unpacked")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    forge = bin_dir / "torq-forge"
    forge.write_text(
        "#!/bin/bash\n"
        "printf '%s\\n' \"$@\" >> \"$CALLS\"\n"
        "if [[ \"$1\" == download-archive ]]; then\n"
        "  if [[ \"$6\" == base:archive ]]; then cp \"$ARCHIVE\" \"$5\"; "
        "else cp \"$CONTENT\" \"$5\"; fi\n"
        "else exit 1; fi\n"
    )
    forge.chmod(0o755)
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    manifest = '{"base": {"hit": true}}'
    calls = tmp_path / "calls"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "TMPDIR": str(temporary),
        "ARTIFACTS": "base:archive extracted extract\nbase:file files name=result.bin",
        "MANIFEST": manifest,
        "CALLS": str(calls),
        "ARCHIVE": str(archive),
        "CONTENT": str(content),
    }
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", run], cwd=tmp_path,
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "extracted/unpacked").read_text() == "artifact content"
    assert (tmp_path / "files/result.bin").read_text() == "artifact content"
    recorded = calls.read_text().splitlines()
    assert recorded[0:3] == ["download-archive", "--artifact-manifest", manifest]
    assert recorded[6:9] == ["download-archive", "--artifact-manifest", manifest]
    assert list(temporary.iterdir()) == []


def test_fetch_action_removes_temporary_file_on_download_failure(tmp_path: Path) -> None:
    action = yaml.safe_load(
        (FORGE_ROOT / ".github/actions/fetch-forge-artifacts/action.yml").read_text()
    )
    forge = tmp_path / "torq-forge"
    forge.write_text("#!/bin/bash\nexit 1\n")
    forge.chmod(0o755)
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "TMPDIR": str(temporary),
        "ARTIFACTS": "base:archive extracted extract",
        "MANIFEST": "{}",
    }
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", action["runs"]["steps"][0]["run"]],
        cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "Forge artifact base:archive is not available" in result.stdout
    assert list(temporary.iterdir()) == []


def test_fetch_action_requires_manifest(tmp_path: Path) -> None:
    action = yaml.safe_load(
        (FORGE_ROOT / ".github/actions/fetch-forge-artifacts/action.yml").read_text()
    )
    assert action["inputs"]["manifest"]["required"] is True
    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", action["runs"]["steps"][0]["run"]],
        cwd=tmp_path, env={**os.environ, "ARTIFACTS": "", "MANIFEST": ""},
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "A Forge manifest is required" in result.stdout

