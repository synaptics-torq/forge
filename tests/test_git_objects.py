from pathlib import Path
import json
import os
import subprocess
import pytest

from torq.forge import _common

from .support import (
    _source_hash,
    _commit,
    _create_repo,
    _git,
    components,
)


def test_repository_root_uses_git_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    _create_repo(root)
    nested = root / "nested"
    nested.mkdir()
    monkeypatch.chdir(nested)

    assert _common._repository_root() == root


@pytest.mark.parametrize("include_nested", [False, True])
@pytest.mark.parametrize("pin_behind_tip", [False, True])
def test_only_declared_submodules_are_checked_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    include_nested: bool,
    pin_behind_tip: bool,
) -> None:
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    root = tmp_path / "root"
    parent = tmp_path / "parent"
    nested = tmp_path / "nested"
    for repo in (root, parent, nested):
        _create_repo(repo)

    (nested / "history.txt").write_text("pinned\n")
    _commit(nested, "add nested history")
    _git(parent, "submodule", "add", nested.as_uri(), "deps/wanted")
    _git(parent, "submodule", "add", nested.as_uri(), "deps/unlisted")
    _commit(parent, "add nested submodules")
    _git(root, "submodule", "add", parent.as_uri(), "vendor/parent")
    if pin_behind_tip:
        for repo in (parent, nested):
            (repo / "history.txt").write_text("unpinned\n")
            _commit(repo, "advance remote beyond pinned commit")

    base = root / "build/components/base"
    manifest = (
        "type: archive\nartifact: base-output\n"
        "docker_image:\n  type: hub\n  tag: ubuntu:24.04\n"
        "submodules:\n"
    )
    if include_nested:
        # Listing the child first must still initialize its parent first.
        manifest += "  - vendor/parent/deps/wanted\n"
    manifest += "  - vendor/parent\n"
    manifest += "sources:\n  - vendor/parent/.gitmodules\n"
    if include_nested:
        manifest += "  - vendor/parent/deps/wanted/history.txt\n"
    (base / "manifest.yml").write_text(manifest)
    (base / "build.sh").write_text(
        'set -e\n'
        'test -f vendor/parent/.gitmodules\n'
        'test ! -e vendor/parent/.git\n'
        'test ! -e vendor/parent/deps/unlisted/.git\n'
        'test ! -e vendor/parent/deps/wanted/.git\n'
        'if test -f vendor/parent/deps/wanted/history.txt; then\n'
        '    test "$(cat vendor/parent/deps/wanted/history.txt)" = pinned\n'
        '    printf present > base-output\n'
        'else\n'
        '    printf absent > base-output\n'
        'fi\n'
    )
    _commit(root, "declare component submodules")

    project = components.Project(root, tmp_path / "cache", "HEAD")
    resolved = project.build(["base"])["base"]
    artifact = project.cache.artifact_path(
        resolved.component, resolved.artifact_hash
    )
    assert artifact.read_text() == ("present" if include_nested else "absent")
    assert _source_hash(project, "base") == resolved.source_hash
    worktree = next((tmp_path / "cache/worktrees").glob("*/checkout"))
    assert (worktree / "vendor/parent/.git").is_file()
    assert not (worktree / "vendor/parent/deps/unlisted/.git").exists()
    assert (worktree / "vendor/parent/deps/wanted/.git").is_file() == include_nested


def test_submodule_hash_only_tracks_listed_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    root = tmp_path / "root"
    submodule = tmp_path / "submodule"
    for repo in (root, submodule):
        _create_repo(repo)

    (submodule / "selected.txt").write_text("first\n")
    _commit(submodule, "add selected source")
    _git(root, "submodule", "add", str(submodule), "vendor/source")
    (root / "build/components/base/manifest.yml").write_text(
        "type: archive\nartifact: base-output\n"
        "docker_image:\n  type: hub\n  tag: ubuntu:24.04\n"
        "submodules:\n  - vendor/source\n"
        "sources:\n  - vendor/source/selected.txt\n"
    )
    _commit(root, "declare selected source")
    cache = tmp_path / "cache"
    original = components.Project(root, cache, "HEAD")
    source_hash = original.build(["base"])["base"].source_hash
    assert original.check() == {"app": [], "base": []}

    (submodule / "unlisted.txt").write_text("unlisted change\n")
    _commit(submodule, "change unlisted source")
    _git(root / "vendor/source", "pull", "--ff-only")
    _commit(root, "advance submodule for unlisted change")
    unlisted = components.Project(root, cache, "HEAD")
    assert _source_hash(unlisted, "base") == source_hash
    assert all(unlisted.check_caches(["base"]).values())
    capsys.readouterr()
    original.compare(unlisted)
    assert "vendor/source/selected.txt: changed" not in capsys.readouterr().out

    (submodule / "selected.txt").write_text("second\n")
    _commit(submodule, "change selected source")
    _git(root / "vendor/source", "pull", "--ff-only")
    _commit(root, "advance submodule for selected change")
    selected = components.Project(root, cache, "HEAD")
    assert _source_hash(selected, "base") != source_hash
    assert not all(selected.check_caches(["base"]).values())
    assert _source_hash(original, "base") == source_hash
    original.compare(selected)
    assert "vendor/source/selected.txt: changed" in capsys.readouterr().out


def test_dockerfile_context_limits_submodule_to_declared_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    root = tmp_path / "root"
    submodule = tmp_path / "submodule"
    _create_repo(root)
    _create_repo(submodule)
    (submodule / "selected.txt").write_text("selected\n")
    (submodule / "unlisted.txt").write_text("unlisted\n")
    _commit(submodule, "add inputs")
    _git(root, "submodule", "add", submodule.as_uri(), "vendor/source")
    image = root / "build/components/image"
    image.mkdir()
    (image / "manifest.yml").write_text(
        "type: docker_image\n"
        "dockerfile: build/components/image/Dockerfile\n"
        "submodules: [vendor/source]\n"
        "sources: [vendor/source/selected.txt]\n"
    )
    (image / "Dockerfile").write_text("FROM scratch\n")
    _commit(root, "add image")
    project = components.Project(root, tmp_path / "cache", "HEAD")
    project.build(["image"])
    files = json.loads(Path(os.environ["FAKE_DOCKER_STATE"]).read_text())["build_files"]
    assert files["vendor/source/selected.txt"] == "selected\n"
    assert "vendor/source/unlisted.txt" not in files
    assert not any(".git" in Path(path).parts for path in files)


def test_submodule_hash_fetches_only_listed_path_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    root = tmp_path / "root"
    submodule = tmp_path / "submodule"
    for repo in (root, submodule):
        _create_repo(repo)
    (submodule / "src/listed").mkdir(parents=True)
    (submodule / "src/listed/file.txt").write_text("listed\n")
    (submodule / "src/unlisted.txt").write_text("unlisted\n")
    (submodule / "docs").mkdir()
    (submodule / "docs/readme.txt").write_text("docs\n")
    _commit(submodule, "add sources")
    _git(submodule, "config", "uploadpack.allowFilter", "true")
    _git(submodule, "config", "uploadpack.allowAnySHA1InWant", "true")

    _git(root, "submodule", "add", "../submodule", "vendor/source")
    (root / "build/components/base/manifest.yml").write_text(
        "type: archive\nartifact: base-output\n"
        "submodules:\n  - vendor/source\n"
        "sources:\n  - vendor/source/src/listed\n"
    )
    _commit(root, "declare listed source")
    expected = _source_hash(components.Project(root, tmp_path / "cache", "HEAD"), "base")

    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(root), str(clone))
    cache = tmp_path / "clone-cache"
    project = components.Project(clone, cache, "HEAD")
    assert _source_hash(project, "base") == expected
    assert not any((clone / "vendor/source").iterdir())
    assert not list(clone.glob(".git/worktrees/*"))

    [cache_repo] = (cache / "git").iterdir()

    def cached(revision: str) -> bool:
        object_id = subprocess.run(
            ["git", "rev-parse", revision],
            cwd=submodule,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        return (
            subprocess.run(
                ["git", f"--git-dir={cache_repo}", "cat-file", "-e", object_id],
                env={**components.os.environ, "GIT_NO_LAZY_FETCH": "1"},
                capture_output=True,
            ).returncode
            == 0
        )

    assert cached("HEAD")
    assert not cached("HEAD^")
    assert cached("HEAD^{tree}")
    assert cached("HEAD:src")
    assert not cached("HEAD:src/listed")
    assert not cached("HEAD:src/listed/file.txt")
    assert not cached("HEAD:src/unlisted.txt")
    assert not cached("HEAD:docs")
    assert not cached("HEAD:build")
