from pathlib import Path
import pytest
import shutil

from .support import (
    _commit,
    _create_repo,
    components,
)


def test_check_validates_pinned_commit_without_artifact_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    (base / "manifest.yml").write_text(
        "type: docker_image\ndockerfile: build/components/base/Dockerfile\n"
        "sources: [selected.txt]\n"
    )
    (base / "Dockerfile").write_text("FROM scratch\n")
    (repo / "selected.txt").write_text("source\n")
    _commit(repo, "declare valid inputs")
    cache = tmp_path / "cache"
    original = components.Project(repo, cache, "HEAD")
    (base / "manifest.yml").write_text("invalid YAML: [\n")
    (repo / "selected.txt").unlink()
    _commit(repo, "invalidate manifest and source")

    def unexpected_cache_lookup(*args, **kwargs):
        pytest.fail("Manifest validation must not build or consult artifact caches")

    for method in ("lookup_available", "lookup_hashes", "lookup_source_hash"):
        monkeypatch.setattr(components.Cache, method, unexpected_cache_lookup)
    monkeypatch.setattr(components.Project, "_build_component", unexpected_cache_lookup)
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    args = ["check-components", "--commit", original.commit, "--cache-dir", str(cache)]
    assert components.main(args) == 0
    assert capsys.readouterr().out == (
        "app: valid\nbase: valid\n"
        "Checked 2 component manifest(s): 2 valid, 0 invalid\n"
    )
    # Uncommitted edits must not affect the selected commit either.
    (repo / "build/components/app/manifest.yml").write_text("not a mapping\n")
    assert components.main(args) == 0
    assert "2 valid, 0 invalid" in capsys.readouterr().out
    assert not cache.exists()


def test_check_reports_all_invalid_manifests_and_missing_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    shutil.copytree(base, repo / "build/components/valid")
    (base / "manifest.yml").write_text(
        "type: archive\nartifact: base-output\n"
        "sources: [missing-one.txt, missing-two.txt]\n"
        "submodules: [missing-module]\n"
    )
    (repo / "build/components/app/manifest.yml").write_text("sources: [\n")
    image = repo / "build/components/image"
    image.mkdir()
    (image / "manifest.yml").write_text(
        "type: docker_image\ndockerfile: missing/Dockerfile\n"
    )
    _commit(repo, "declare multiple invalid manifests")
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    assert components.main(["check-components", "--cache-dir", str(tmp_path / "cache")]) == 1
    output = capsys.readouterr()
    assert output.out == (
        "app: invalid\nbase: invalid\nimage: invalid\nvalid: valid\n"
        "Checked 4 component manifest(s): 1 valid, 3 invalid\n"
    )
    for error in (
        "Invalid YAML", "missing-one.txt", "missing-two.txt",
        "missing-module", "missing/Dockerfile",
    ):
        assert error in output.err


@pytest.mark.parametrize(
    ("reference", "error"),
    [
        ("base:selected", None),
        ("missing", "Manifest not found"),
        ("base:missing", "unknown dependency artifact"),
        ("base", "must select an artifact"),
    ],
)
def test_check_dependency_references(
    tmp_path: Path, reference: str, error: str | None,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    (repo / "build/components/base/manifest.yml").write_text(
        "type: archive\nartifacts: {selected: base-output}\n"
    )
    (repo / "build/components/app/manifest.yml").write_text(
        f"type: archive\nartifact: app-output\ndependencies: [{reference}]\n"
    )
    _commit(repo, "declare dependency reference")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    results = project.check()
    assert results["base"] == []
    if error is None:
        assert results["app"] == []
    else:
        assert len(results["app"]) == 1
        assert error in results["app"][0]


@pytest.mark.parametrize(
    ("reference", "error"),
    [("base", "must select an artifact"), ("base:missing", "unknown dependency artifact")],
)
def test_invalid_named_dependency(tmp_path: Path, reference: str, error: str) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    manifest = repo / "build/components/base/manifest.yml"
    manifest.write_text(manifest.read_text().replace(
        "artifact: base-output\n", "artifacts: {one: base-output, two: other-output}\n"
    ))
    app = repo / "build/components/app/manifest.yml"
    app.write_text(app.read_text().replace("- base\n", f"- {reference}\n"))
    _commit(repo, "add invalid named dependency")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    with pytest.raises(components.ComponentError, match=error):
        all(project.check_caches(["app"]).values())
    with pytest.raises(components.ComponentError, match=error):
        project.compare(project)


def test_missing_named_output_does_not_publish_cache_metadata(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    manifest = base / "manifest.yml"
    manifest.write_text(manifest.read_text().replace(
        "artifact: base-output\n", "artifacts: {one: base-output, missing: missing-output}\n"
    ))
    _commit(repo, "omit one declared artifact")
    cache = tmp_path / "cache"
    project = components.Project(repo, cache, "HEAD")
    with pytest.raises(components.ComponentError, match="artifact missing at missing-output"):
        project.build(["base"])
    assert not (cache / "metadata/base").exists()
    assert not (cache / "artifacts/base").exists()
    assert not all(project.check_caches(["base"]).values())


@pytest.mark.parametrize(
    ("declaration", "error"),
    [
        ("", "must declare either artifact or artifacts"),
        ("artifact: base-output\nartifacts: {one: other-output}", "must declare either"),
        ("artifacts: [one, two]", "non-empty mapping"),
        ("artifact: /tmp/output", "must stay within the repository"),
        ("artifact: ../output", "must stay within the repository"),
    ],
)
def test_invalid_artifact_declaration(tmp_path: Path, declaration: str, error: str) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    manifest = repo / "build/components/base/manifest.yml"
    manifest.write_text(f"type: archive\n{declaration}\n")
    _commit(repo, "declare invalid output paths")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    with pytest.raises(components.ComponentError, match=error):
        project.component("base")


def test_artifact_symlink_cannot_escape_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    external = tmp_path / "external"
    external.write_text("outside")
    (repo / "build/components/base/build.sh").write_text(
        f'ln -s "{external}" base-output\n'
    )
    _commit(repo, "point artifact outside worktree")
    project = components.Project(repo, tmp_path / "cache", "HEAD")
    with pytest.raises(components.ComponentError, match="outside the worktree"):
        project.build(["base"])
