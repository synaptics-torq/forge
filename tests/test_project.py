from pathlib import Path
from types import SimpleNamespace
import pytest
import shutil

from .support import (
    _commit,
    _create_repo,
    components,
)


@pytest.mark.parametrize("output_change", ["unchanged", "changed", "unknown"])
def test_compare_sources_and_cached_dependency_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], output_change: str,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    cache = tmp_path / "cache"
    original = components.Project(repo, cache, "HEAD")
    original.build(["app"])
    build = repo / "build/components/base/build.sh"
    build.write_text(
        build.read_text() + "# source change\n"
        if output_change == "unchanged"
        else "#!/bin/bash\nset -e\nprintf second > base-output\n"
    )
    _commit(repo, "change dependency source")
    updated = components.Project(repo, cache, "HEAD")
    if output_change != "unknown":
        updated.build(["app"])

    # Metadata alone must suffice, even when no cached archive remains.
    for path in (cache / "artifacts").glob("*/*"):
        path.unlink()

    def unexpected_artifact_lookup(*args, **kwargs):
        pytest.fail("Comparisons must not fetch artifacts or inspect Docker images")

    monkeypatch.setattr(components.LocalCache, "lookup", unexpected_artifact_lookup)
    monkeypatch.setattr(
        components.Project, "_docker_image_exists", unexpected_artifact_lookup
    )
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    capsys.readouterr()
    assert components.main([
        "compare", original.commit, updated.commit, "--cache-dir", str(cache),
    ]) == 0
    assert capsys.readouterr().out == (
        f"Comparing {original.commit} -> {updated.commit}\n"
        "app:\n"
        "  sources: unchanged\n"
        f"  dependency base: sources=changed, output={output_change}\n"
        "base:\n"
        "  sources:\n"
        "    build/components/base: changed\n"
    )


def test_compare_status_colors_are_terminal_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("TERM", raising=False)
    monkeypatch.setattr(
        components.sys, "stdout", SimpleNamespace(isatty=lambda: False)
    )
    assert components._terminal_status("unchanged") == "unchanged"

    monkeypatch.setattr(
        components.sys, "stdout", SimpleNamespace(isatty=lambda: True)
    )
    assert components._terminal_status("unchanged") == "\033[32munchanged\033[0m"
    monkeypatch.setenv("NO_COLOR", "1")
    assert components._terminal_status("changed") == "changed"


@pytest.mark.parametrize(
    ("before_exists", "after_exists", "indexed"),
    [(False, False, False), (False, True, False), (True, False, False),
     (False, False, True)],
)
def test_compare_missing_declared_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    before_exists: bool, after_exists: bool, indexed: bool,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    manifest = repo / "build/components/base/manifest.yml"
    manifest.write_text(manifest.read_text() + "sources: [selected.txt]\n")
    source = repo / "selected.txt"
    if before_exists:
        source.write_text("source\n")
    _commit(repo, "declare possibly missing source")
    cache = tmp_path / "cache"
    original = components.Project(repo, cache, "HEAD")
    source.unlink(missing_ok=True)
    if after_exists:
        source.write_text("source\n")
    (repo / "unrelated.txt").write_text("new commit\n")
    _commit(repo, "update source availability")
    updated = components.Project(repo, cache, "HEAD")
    if indexed:
        for project in (original, updated):
            base = project.component("base")
            project.cache.store_source_hash(base, "a" * 64)
            project.cache.store_metadata(base, "a" * 64, {"base": ("b" * 64, None)})

    monkeypatch.setattr(components, "REPO_ROOT", repo)
    assert components.main([
        "compare", original.commit, updated.commit, "--cache-dir", str(cache),
    ]) == 0
    output = capsys.readouterr().out
    source_status = "unchanged" if before_exists == after_exists else "changed"
    output_status = "unchanged" if indexed else "unknown"
    assert f"dependency base: sources={source_status}, output={output_status}" in output
    if before_exists:
        assert "selected.txt: removed (missing at new commit)" in output
    elif after_exists:
        assert "selected.txt: added (missing at old commit)" in output
    else:
        assert "selected.txt: missing at both commits" in output
    invalid = original if not before_exists else updated
    # Comparisons must not weaken build validation or cache a hash for absent inputs.
    with pytest.raises(components.ComponentError, match="source path does not exist"):
        invalid.source_hash(invalid.component("base"), {})
    if not indexed:
        assert invalid.cache.lookup_source_hash(invalid.component("base")) is None


@pytest.mark.parametrize("indexed", [False, True])
def test_compare_remote_metadata_only_and_reuses_dependency_results(
    tmp_path: Path, remote_storage,
    capsys: pytest.CaptureFixture[str], indexed: bool,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    top = repo / "build/components/top"
    top.mkdir()
    (top / "manifest.yml").write_text(
        "type: archive\nartifact: top-output\ndependencies: [app, base]\n"
    )
    _commit(repo, "add shared dependencies")
    locations = [components._remote_location("rw:s3://cache", kind="s3")]
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=locations)
    writer.build(["app"])
    build = repo / "build/components/app/build.sh"
    build.write_text(build.read_text() + "# changed\n")
    _commit(repo, "change intermediate source")
    newer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=locations)
    newer.build(["app"])
    for key in list(remote_storage.objects):
        if "/artifacts/" in key or (not indexed and "/source-ids/" in key):
            del remote_storage.objects[key]
        # An indexed app must not need its base's metadata to find its output.
        if indexed and "/metadata/base/" in key:
            del remote_storage.objects[key]
    remote_storage.calls.clear()
    first = components.Project(repo, tmp_path / "reader", writer.commit, s3_caches=locations)
    second = components.Project(repo, tmp_path / "reader", newer.commit, s3_caches=locations)
    capsys.readouterr()
    first.compare(second)
    output = capsys.readouterr().out
    assert "dependency app: sources=changed, output=unchanged" in output
    base_status = "unchanged"
    assert output.count(
        f"dependency base: sources=unchanged, output={base_status}"
    ) == 2
    calls = remote_storage.calls
    assert all(call[:2] == ["s3", "download_file"] for call in calls)
    assert not any("/artifacts/" in call[2] for call in calls)
    metadata_requests = [call[2] for call in calls if "/metadata/" in call[2]]
    if not indexed:
        # Equal inputs at two root commits reuse the locally retained metadata.
        assert len(metadata_requests) == len(set(metadata_requests))
    assert not (tmp_path / "reader/artifacts").exists()
    if not indexed:
        # Legacy metadata can reconstruct and persist source IDs without artifacts.
        for project in (first, second):
            assert project.cache.lookup_source_hash(project.component("app")) is not None


def test_compare_added_removed_sources_components_and_dependencies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    manifest = repo / "build/components/app/manifest.yml"
    manifest.write_text(manifest.read_text() + "sources: [old.txt, selected.txt]\n")
    (repo / "old.txt").write_text("old\n")
    (repo / "selected.txt").write_text("first\n")
    _commit(repo, "declare sources")
    original = components.Project(repo, tmp_path / "cache", "HEAD")
    manifest.write_text(
        "type: archive\nartifact: app-output\n"
        "sources: [new.txt, selected.txt]\ndependencies: [new]\n"
    )
    (repo / "old.txt").unlink()
    (repo / "new.txt").write_text("new\n")
    (repo / "selected.txt").write_text("second\n")
    shutil.copytree(repo / "build/components/base", repo / "build/components/new")
    shutil.rmtree(repo / "build/components/base")
    _commit(repo, "replace sources and dependency")
    updated = components.Project(repo, tmp_path / "cache", "HEAD")
    original.compare(updated)
    output = capsys.readouterr().out
    assert "    old.txt: removed\n" in output
    assert "    new.txt: added\n" in output
    assert "    selected.txt: changed\n" in output
    assert "base (removed):\n" in output
    assert "new (added):\n" in output
    assert "dependency base (removed): sources=removed, output=unknown\n" in output
    assert "dependency new (added): sources=added, output=unknown\n" in output


def test_compare_selects_named_dependency_output(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    manifest = repo / "build/components/base/manifest.yml"
    manifest.write_text(manifest.read_text().replace(
        "artifact: base-output", "artifacts: {selected: base-output, other: other-output}"
    ))
    app = repo / "build/components/app/manifest.yml"
    app.write_text(app.read_text().replace(
        "  - base\n", "  - base:selected\n  - base:other\n"
    ))
    _commit(repo, "declare named dependency outputs")
    original = components.Project(repo, tmp_path / "cache", "HEAD")
    build = repo / "build/components/base/build.sh"
    build.write_text(build.read_text() + "# changed\n")
    _commit(repo, "change sources")
    updated = components.Project(repo, tmp_path / "cache", "HEAD")
    for project, other_hash in ((original, "b" * 64), (updated, "c" * 64)):
        base = project.component("base")
        source_hash = project.source_hash(base, {})
        project.cache.store_metadata(
            base, source_hash, {"selected": ("a" * 64, None), "other": (other_hash, None)}
        )
    original.compare(updated)
    output = capsys.readouterr().out
    assert "dependency base:other: sources=changed, output=changed\n" in output
    assert "dependency base:selected: sources=changed, output=unchanged\n" in output


def test_compare_docker_dependency_without_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    manifest = repo / "build/components/base/manifest.yml"
    manifest.write_text("type: docker_image\n")
    _commit(repo, "use image dependency")
    original = components.Project(repo, tmp_path / "cache", "HEAD")
    build = repo / "build/components/base/build.sh"
    build.write_text("# changed image build\n")
    _commit(repo, "change image dependency")
    updated = components.Project(repo, tmp_path / "cache", "HEAD")
    for project, image_hash in ((original, "a" * 64), (updated, "b" * 64)):
        base = project.component("base")
        source_hash = project.source_hash(base, {})
        project.cache.store_metadata(base, source_hash, {"base": (image_hash, None)})

    def unexpected_docker_query(*args, **kwargs):
        pytest.fail("Docker metadata comparison must not contact the daemon")

    monkeypatch.setattr(components.Project, "_docker_image_exists", unexpected_docker_query)
    original.compare(updated)
    assert (
        "dependency base: sources=changed, output=changed\n"
        in capsys.readouterr().out
    )


def test_dependency_build_cache_and_invalidation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    project = components.Project(repo, tmp_path / "cache", "HEAD")

    assert len(project.source_hash_for("base")) == 64
    assert project.source_hash_for("app") is None

    initial = project.build(["app"])
    assert list(initial) == ["base", "app"]
    assert initial["app"].component.artifact_type == "archive"
    app_artifact = project.cache.artifact_path(
        initial["app"].component, initial["app"].artifact_hash
    )
    assert app_artifact.read_text() == "first"
    assert project.check_cache(["app"])

    base_build = repo / "build/components/base/build.sh"
    base_build.write_text("#!/bin/bash\nset -e\nprintf second > base-output\n")
    _commit(repo, "change base build input")
    updated = components.Project(repo, tmp_path / "cache", "HEAD")

    assert not updated.check_cache(["app"])
    rebuilt = updated.build(["app"])
    assert rebuilt["base"].source_hash != initial["base"].source_hash
    assert rebuilt["app"].source_hash != initial["app"].source_hash
    assert updated.check_cache(["app"])
    assert len(list((tmp_path / "cache" / "worktrees").glob("*/checkout"))) == 1


@pytest.mark.parametrize("remote", [False, True])
def test_source_ids_reused_without_reading_source_trees(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch, remote: bool
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    locations = (
        [components._remote_location("rw:s3://cache", kind="s3")] if remote else []
    )
    writer = components.Project(repo, tmp_path / "cache", "HEAD", s3_caches=locations)
    built = writer.build(["app"])
    writes = [call for call in remote_storage.calls if call[:2] == ["s3", "upload_file"]]
    previous_calls = len(remote_storage.calls)
    reader = components.Project(
        repo, tmp_path / ("fresh" if remote else "cache"), writer.commit,
        s3_caches=locations,
    )

    def unexpected_source_read(*args):
        pytest.fail("Cached source IDs must not traverse source trees")

    def unexpected_dependencies(*args, **kwargs):
        pytest.fail("Source ID and artifact retrieval must not resolve dependencies")

    monkeypatch.setattr(reader, "_source_object_id", unexpected_source_read)
    with monkeypatch.context() as direct_lookup:
        direct_lookup.setattr(reader, "_resolve_dependencies", unexpected_dependencies)
        assert reader.source_hash_for("app") == built["app"].source_hash
        assert reader.artifact_path_for("app").read_text() == "first"
    if remote:
        assert not any(
            "/base/" in call[2]
            for call in remote_storage.calls[previous_calls:]
            if call[:2] == ["s3", "download_file"]
        )
    assert reader.check_cache(["app"])
    assert reader.build(["app"])["app"].source_hash == built["app"].source_hash
    assert writes == [
        call for call in remote_storage.calls if call[:2] == ["s3", "upload_file"]
    ]


def test_source_id_cache_tracks_transitive_parameters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    top = repo / "build/components/top"
    top.mkdir()
    (top / "manifest.yml").write_text(
        "type: archive\nartifact: top-output\n"
        "docker_image:\n  type: hub\n  tag: ubuntu:24.04\n"
        "dependencies:\n  - app\n"
    )
    (top / "build.sh").write_text(
        '#!/bin/bash\nset -e\ncat "$TORQ_COMPONENT_DEP_APP" > top-output\n'
    )
    (repo / "build/components/base/build.sh").write_text(
        '#!/bin/bash\nset -e\nprintf "%s" "${VERSION:-first}" > base-output\n'
    )
    _commit(repo, "add transitive parameterized dependency")
    cache = tmp_path / "cache"
    project = components.Project(repo, cache, "HEAD")
    first = project.build(["top"])["top"]
    changed = components.Project(repo, cache, "HEAD", parameters={"base": {"VERSION": "2"}})
    second = changed.build(["top"])["top"]
    assert first.source_hash != second.source_hash
    unchanged = components.Project(repo, cache, "HEAD", parameters={"top": {"VERSION": "3"}})

    def unexpected_dependencies(*args, **kwargs):
        pytest.fail("Parameter variants must be readable without dependency artifacts")

    for reader in (project, changed, unchanged):
        monkeypatch.setattr(reader, "_resolve_dependencies", unexpected_dependencies)
    assert project.source_hash_for("top") == first.source_hash
    assert changed.source_hash_for("top") == second.source_hash
    # Parameters for a dependent do not invalidate its producer's index.
    assert unchanged.source_hash_for("app") == project.source_hash_for("app")


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("invalid", ['{}', '{"key": "wrong", "source_hash": "bad"}'])
def test_invalid_cached_source_ids_are_errors(
    tmp_path: Path, remote_storage, remote: bool, invalid: str
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    locations = (
        [components._remote_location("ro:s3://cache", kind="s3")] if remote else []
    )
    project = components.Project(repo, tmp_path / "cache", "HEAD", s3_caches=locations)
    key = project.cache.source_id_key(project.component("base"))
    if remote:
        remote_storage.objects[f"s3://cache/{key}"] = invalid.encode()
    else:
        path = project.cache.root / key
        path.parent.mkdir(parents=True)
        path.write_text(invalid)
    with pytest.raises(components.ComponentError, match="Invalid cached source ID"):
        project.source_hash_for("base")
    with pytest.raises(components.ComponentError, match="Invalid cached source ID"):
        project.compare(project)


def test_legacy_remote_cache_computes_and_caches_missing_source_ids(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    locations = [components._remote_location("rw:s3://cache", kind="s3")]
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=locations)
    built = writer.build(["app"])
    for key in list(remote_storage.objects):
        if "/source-ids/" in key:
            del remote_storage.objects[key]
    reader = components.Project(repo, tmp_path / "reader", "HEAD", s3_caches=locations)
    assert reader.artifact_path_for("app").read_text() == "first"

    def unexpected_source_read(*args):
        pytest.fail("Legacy lookups must populate the local source ID cache")

    monkeypatch.setattr(reader, "_source_object_id", unexpected_source_read)
    assert reader.source_hash_for("app") == built["app"].source_hash
    assert not any("/source-ids/" in key for key in remote_storage.objects)


def test_source_id_publication_failure_can_be_retried(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    locations = [components._remote_location("rw:s3://cache", kind="s3")]
    project = components.Project(repo, tmp_path / "cache", "HEAD", s3_caches=locations)
    source_hash = project.source_hash_for("base")
    upload = project.cache._upload

    def fail_source_id(location, key, source):
        if key.startswith("source-ids/"):
            raise components.ComponentError("Source ID upload failed")
        upload(location, key, source)

    monkeypatch.setattr(project.cache, "_upload", fail_source_id)
    with pytest.raises(components.ComponentError, match="Remote source ID publication failed"):
        project.build(["base"])
    assert project.cache.metadata_hashes(project.component("base"), source_hash) is None
    monkeypatch.setattr(project.cache, "_upload", upload)
    built = project.build(["base"])["base"]
    reader = components.Project(repo, tmp_path / "reader", "HEAD", s3_caches=locations)

    def unexpected_source_read(*args):
        pytest.fail("Retry must publish the source ID to the remote cache")

    monkeypatch.setattr(reader, "_source_object_id", unexpected_source_read)
    assert reader.source_hash_for("base") == built.source_hash


def test_build_logs_component_boundaries(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="components")
    repo = tmp_path / "repo"
    _create_repo(repo)

    project = components.Project(repo, tmp_path / "cache", "HEAD")
    project.build(["app"])

    messages = [record.message for record in caplog.records]
    assert "========== BEGIN BUILD: base ==========" in messages
    assert "========== END BUILD: base ==========" in messages
    assert "========== BEGIN BUILD: app ==========" in messages
    assert "========== END BUILD: app ==========" in messages
    assert any(message.startswith("Checking out commit ") for message in messages)
    assert any(message.startswith("Cleaning worktree ") for message in messages)
    assert messages.index("========== END BUILD: base ==========") < messages.index(
        "========== BEGIN BUILD: app =========="
    )


def test_build_logs_failed_component(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="components")
    repo = tmp_path / "repo"
    _create_repo(repo)
    (repo / "build/components/base/build.sh").write_text("exit 1\n")
    _commit(repo, "make component build fail")
    project = components.Project(repo, tmp_path / "cache", "HEAD")

    with pytest.raises(components.ComponentError):
        project.build(["base"])

    messages = [record.message for record in caplog.records]
    assert "========== BEGIN BUILD: base ==========" in messages
    assert "========== FAILED BUILD: base ==========" in messages
    assert "========== END BUILD: base ==========" not in messages


def test_debug_logging_is_limited_to_forge_logger(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    root_logger = components.logging.getLogger()
    original_root_level = root_logger.level
    original_forge_level = components.logger.level

    class FakeProject:
        def __init__(self, *args, **kwargs):
            pass

        def component_names(self) -> list[str]:
            components.logger.debug("Forge debug message")
            components.logging.getLogger("botocore").debug("Boto debug message")
            return ["base"]

    monkeypatch.setattr(components, "Project", FakeProject)
    caplog.set_level("DEBUG", logger="components")
    try:
        assert components.main(["--ignore-dirty", "--debug", "list"]) == 0
        assert "Forge debug message" in caplog.text
        assert "Boto debug message" not in caplog.text
    finally:
        root_logger.setLevel(original_root_level)
        components.logger.setLevel(original_forge_level)


def test_clean_removes_only_selected_component_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    cache = tmp_path / "cache"
    project = components.Project(repo, cache, "HEAD")
    built = project.build(["app"])
    app_artifact = project.cache.artifact_path(
        built["app"].component, built["app"].artifact_hash
    )
    assert app_artifact.is_file()
    assert (cache / "metadata/app" / f"{built['app'].source_hash}.json").is_file()

    monkeypatch.setattr(components, "REPO_ROOT", repo)
    assert components.main(
        ["--ignore-dirty", "clean", "--cache-dir", str(cache), "base"]
    ) == 0
    assert capsys.readouterr().out == "Cleaned cache for component: base\n"

    assert not (cache / "artifacts/base").exists()
    assert not (cache / "metadata/base").exists()
    assert not (cache / "source-ids/base").exists()
    assert (cache / "source-ids/app").is_dir()
    assert app_artifact.is_file()
    assert (cache / "metadata/app" / f"{built['app'].source_hash}.json").is_file()
    assert project.source_hash_for("app") == built["app"].source_hash
    assert project.artifact_path_for("app") == app_artifact
    assert not project.check_cache(["app"])
    rebuilt = project.build(["app"])
    assert rebuilt["app"].artifact_hash == built["app"].artifact_hash


def test_named_artifacts_build_cache_and_dependency_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    cache = tmp_path / "cache"
    base = repo / "build/components/base"
    app = repo / "build/components/app"
    manifest = base / "manifest.yml"
    manifest.write_text(manifest.read_text().replace(
        "artifact: base-output\n", "artifacts:\n  selected: base-output\n  other: other-output\n"
    ))
    (base / "build.sh").write_text(
        '#!/bin/bash\nset -eu\ntest "$#" -eq 0\ntest ! -e base-output\n'
        "printf selected > base-output\nprintf other > other-output\n"
    )
    app_manifest = app / "manifest.yml"
    app_manifest.write_text(
        app_manifest.read_text().replace("- base\n", "- base:selected\n")
    )
    (app / "build.sh").write_text(
        '#!/bin/bash\nset -eu\ncat "$TORQ_COMPONENT_DEP_BASE_SELECTED" > app-output\n'
    )
    both = repo / "build/components/both"
    shutil.copytree(app, both)
    with (both / "manifest.yml").open("a") as manifest:
        manifest.write("  - base:other\n")
    (both / "build.sh").write_text(
        '#!/bin/bash\nset -eu\n'
        'cat "$TORQ_COMPONENT_DEP_BASE_SELECTED" "$TORQ_COMPONENT_DEP_BASE_OTHER" > app-output\n'
    )
    _commit(repo, "declare named artifacts")
    project = components.Project(repo, cache, "HEAD")
    built = project.build(["app", "both"])
    producer = built["base"]
    assert set(producer.artifact_hashes) == {"selected", "other"}
    for name in ("selected", "other"):
        assert project.cache.artifact_path(
            producer.component, producer.artifact_hashes[name]
        ).read_text() == name
    for name, contents in (("app", "selected"), ("both", "selectedother")):
        result = built[name]
        assert project.cache.artifact_path(
            result.component, result.artifact_hash
        ).read_text() == contents
        assert project.source_hash_for(name) == result.source_hash
    assert project.check_cache(["app", "both"])

    monkeypatch.setattr(components, "REPO_ROOT", repo)
    assert components.main(["build", "--cache-dir", str(cache), "base"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"base:{name}\t{producer.source_hash}\t{producer.artifact_hashes[name]}"
        for name in ("selected", "other")
    ]
    selected_path = project.cache.artifact_path(
        producer.component, producer.artifact_hashes["selected"]
    ).resolve()
    assert components.main(
        ["get-artifact-path", "--cache-dir", str(cache), "base:selected"]
    ) == 0
    assert capsys.readouterr().out == f"{selected_path}\n"
    assert components.main(
        ["get-artifact-path", "--cache-dir", str(cache), "base"]
    ) == 1
    assert "select an artifact" in capsys.readouterr().err

    project.cache.artifact_path(
        producer.component, producer.artifact_hashes["other"]
    ).unlink()
    assert not project.check_cache(["base"])
    assert components.main(
        ["get-artifact-path", "--cache-dir", str(cache), "base:other"]
    ) == 1
    assert "not in the local cache" in capsys.readouterr().err
    assert project.build(["base"])["base"].artifact_hashes == producer.artifact_hashes

    build = base / "build.sh"
    build.write_text(build.read_text().replace("printf other", "printf changed"))
    _commit(repo, "change only the other artifact")
    updated = components.Project(repo, cache, "HEAD").build(["app", "both"])
    assert updated["base"].artifact_hashes["other"] != producer.artifact_hashes["other"]
    assert updated["app"].source_hash == built["app"].source_hash
    assert updated["both"].source_hash != built["both"].source_hash


def test_dependency_cycles_are_reported(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    (repo / "build/components/base/manifest.yml").write_text(
        "type: archive\nartifact: base-output\ndependencies:\n  - app\n"
    )
    _commit(repo, "add dependency cycle")
    project = components.Project(repo, tmp_path / "cache", "HEAD")

    with pytest.raises(components.ComponentError, match="dependency cycle"):
        project.check_cache(["app"])
