from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
import hashlib
import json
import pytest

from .support import (
    _source_hash,
    _write_image_component,
    _artifact_path,
    _remove_from_local_cache,
    _commit,
    _create_repo,
    components,
)


def test_json_archives_can_be_downloaded_without_checkout(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    (base / "manifest.yml").write_text(
        "type: archive\nartifacts: {one: base-output, two: other-output}\n"
        "docker_image: {type: hub, tag: 'ubuntu:24.04'}\n"
    )
    (base / "build.sh").write_text("printf first > base-output\nprintf second > other-output\n")
    _commit(repo, "add named artifacts")
    config = tmp_path / "config.yml"
    config.write_text("s3_caches:\n  - rw:s3://first/prefix\n  - rw:s3://second\n")
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    manifest = tmp_path / "results.json"
    cache_dir = tmp_path / "cache"
    assert components.main([
        "build", "--cache-dir", str(cache_dir), "--artifact-manifest", str(manifest), "base",
    ]) == 0
    built = json.loads(manifest.read_text())["base"]
    assert built["artifact_type"] == "archive"
    assert built["named_artifacts"] is True
    one_hash = built["artifact_hashes"]["one"]
    assert built["archive_locations"]["one"] == [
        f"s3://first/prefix/artifacts/base/{one_hash}",
        f"s3://second/artifacts/base/{one_hash}",
    ]
    two_url = built["archive_locations"]["two"][0]
    del remote_storage.objects[two_url]
    del remote_storage.objects[built["archive_locations"]["two"][1]]
    assert components.main([
        "check", "--cache-dir", str(cache_dir),
        "--artifact-manifest", str(manifest), "base",
    ]) == 0
    result = json.loads(manifest.read_text())["base"]
    assert result["archive_locations"]["two"] == []

    # The first object disappears after the check; download falls back to the second.
    del remote_storage.objects[result["archive_locations"]["one"][0]]
    monkeypatch.setattr(components, "REPO_ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "downloaded"
    assert components.main([
        "download-archive", "--artifact-manifest", f"@{manifest}", "--output", str(output), "base:one",
    ]) == 0
    assert output.read_bytes() == b"first"
    assert components.main([
        "download-archive", "--artifact-manifest", f"@{manifest}", "--output", str(output), "base",
    ]) == 1
    assert "select an artifact" in capsys.readouterr().err
    assert components.main([
        "download-archive", "--artifact-manifest", f"@{manifest}", "--output", str(output), "base:two",
    ]) == 1
    assert "no remote archive" in capsys.readouterr().err
    remote_storage.objects[result["archive_locations"]["one"][1]] = b"corrupt"
    assert components.main([
        "download-archive", "--artifact-manifest", f"@{manifest}", "--output", str(output), "base:one",
    ]) == 1
    assert "hash mismatch" in capsys.readouterr().err
    assert output.read_bytes() == b"first"


def test_json_image_reference_without_checkout(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    image_dir = repo / "build/components/image"
    image_dir.mkdir()
    _write_image_component(image_dir, repo)
    _commit(repo, "add image")
    config = tmp_path / "config.yml"
    config.write_text(
        "s3_caches:\n  - rw:s3://metadata\n"
        "ecr_caches:\n  - rw:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images\n"
    )
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    s3, ecr, _, _ = components._configured_cache_settings()
    cache_dir = tmp_path / "cache"
    project = components.Project(repo, cache_dir, "HEAD", s3_caches=s3, ecr_caches=ecr)
    component = project.component("image")
    artifact_hash = "b" * 64
    project.cache.store(component, _source_hash(project, "image"), {
        "image": (artifact_hash, None),
    })
    manifest = tmp_path / "results.json"
    assert components.main([
        "check", "--cache-dir", str(cache_dir),
        "--artifact-manifest", str(manifest), "image",
    ]) == 0
    result = json.loads(manifest.read_text())["image"]
    assert result["artifact_type"] == "docker_image"
    expected = f"123456789012.dkr.ecr.eu-west-1.amazonaws.com/images:image-{artifact_hash}"
    assert result["image"] == expected
    del remote_storage.images[expected]
    monkeypatch.setattr(components, "REPO_ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    capsys.readouterr()
    remote_storage.calls.clear()
    assert components.main([
        "get-docker-image", "--artifact-manifest", str(manifest),
    ]) == 0
    assert capsys.readouterr().out == f"{expected}\n"
    assert remote_storage.calls == []
    description = project.describe(components.ResolvedComponent(
        component, "a" * 64, {"image": artifact_hash},
    ))
    assert "image" not in description


def test_manifest_sizes_query_recorded_locations_without_checkout(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    digest = "a" * 64
    key = f"artifacts/base/{digest}"
    remote_storage.objects[f"s3://second/{key}"] = b"x" * 2048
    manifest = tmp_path / "manifest.json"
    entries = {
        "base": {
            "hit": True, "artifact_type": "archive", "named_artifacts": True,
            "artifact_hashes": {"one": digest},
            "archive_locations": {"one": [f"s3://first/{key}", f"s3://second/{key}"]},
        },
        "image": {
            "hit": True, "artifact_type": "docker_image", "named_artifacts": False,
            "artifact_hashes": {"image": digest},
            "image": f"123456789012.dkr.ecr.eu-west-1.amazonaws.com/images:image-{digest}",
        },
    }
    manifest.write_text(json.dumps(entries))
    monkeypatch.chdir(tmp_path)

    def unexpected_project(*args, **kwargs):
        pytest.fail("Manifest queries must not construct a Project")

    def unexpected_run(*args, **kwargs):
        pytest.fail("Manifest queries must not run Git or Docker")

    def describe_images(**kwargs):
        assert kwargs == {
            "registryId": "123456789012", "repositoryName": "images",
            "imageIds": [{"imageTag": f"image-{digest}"}],
        }
        return {"imageDetails": [{"imageSizeInBytes": 4096}]}

    monkeypatch.setattr(components, "Project", unexpected_project)
    monkeypatch.setattr(components, "_run", unexpected_run)
    monkeypatch.setattr(
        components.Cache, "_get_ecr_client",
        lambda self, location: SimpleNamespace(describe_images=describe_images),
    )
    args = ["get-artifact-size", "--artifact-manifest", str(manifest)]
    assert components.main(args) == 0
    assert capsys.readouterr().out == "base:one\t2048\nimage\t4096\n"
    assert remote_storage.calls == [
        ["s3", "head_object", f"s3://first/{key}"],
        ["s3", "head_object", f"s3://second/{key}"],
    ]
    assert components.main([*args, "-H", "base"]) == 0
    assert capsys.readouterr().out == "base:one\t2.0 KiB\n"
    assert components.main([*args, "image:image"]) == 0
    assert capsys.readouterr().out == "image\t4096\n"
    del remote_storage.objects[f"s3://second/{key}"]
    assert components.main([*args, "base:one"]) == 1
    assert "no longer available" in capsys.readouterr().err


def test_manifest_download_infers_single_named_artifact(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    content = b"archive contents"
    digest = hashlib.sha256(content).hexdigest()
    url = f"s3://bucket/artifacts/base/{digest}"
    remote_storage.objects[url] = content
    entry = {
        "hit": True, "artifact_type": "archive", "named_artifacts": True,
        "artifact_hashes": {"one": digest},
        "archive_locations": {"one": [url]},
    }
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"base": entry, "missing": {"hit": False}}))
    output = tmp_path / "output"
    monkeypatch.chdir(tmp_path)
    args = [
        "download-archive", "--artifact-manifest", str(manifest),
        "--output", str(output),
    ]
    assert components.main(args) == 0
    assert output.read_bytes() == content
    manifest.write_text(json.dumps({"base": entry, "other": entry}))
    assert components.main(args) == 1
    assert "Multiple matching artifacts" in capsys.readouterr().err


def test_manifest_commands_report_unavailable_or_invalid_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(components, "REPO_ROOT", tmp_path)
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "output"
    archive = {
        "hit": True, "artifact_type": "archive", "named_artifacts": False,
        "artifact_hashes": {"base": "a" * 64}, "archive_locations": {"base": []},
    }
    cases = [
        ("download-archive", {"base": {"hit": False}}, "base", "not available"),
        ("download-archive", {"base": archive}, "base", "no remote archive"),
        ("download-archive", {"base": archive}, "base:", "Invalid artifact reference"),
        ("download-archive", {"base": {
            **archive, "archive_locations": {"base": ["s3://bucket/unrelated"]},
        }}, "base", "Invalid archive location"),
        ("get-artifact-size", {"base": {"hit": False}}, "base", "not available"),
        ("get-docker-image", {"base": archive}, "base", "not a docker_image"),
        ("get-docker-image", {"base": {
            "hit": True, "artifact_type": "docker_image",
        }}, "base", "no remote Docker image"),
        ("get-docker-image", {"base": {
            "hit": True, "artifact_type": "docker_image", "image": "local:tag",
        }}, "base", "invalid remote Docker image"),
    ]
    for action, manifest, reference, error in cases:
        args = [action, "--artifact-manifest", json.dumps(manifest)]
        if action == "download-archive":
            args.extend(["--output", str(output)])
        assert components.main([*args, reference]) == 1
        assert error in capsys.readouterr().err
    assert not output.exists()


def test_remote_archive_build_fanout_and_hydration(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    locations = [
        components._remote_location(value, kind="s3")
        for value in ("ro:s3://readonly", "rw:s3://first/prefix", "rw:s3://second")
    ]
    project = components.Project(repo, tmp_path / "cache", "HEAD", s3_caches=locations)
    built = project.build(["app"])
    for result in built.values():
        artifact_key = f"artifacts/{result.component.name}/{result.artifact_hash}"
        metadata_key = f"metadata/{result.component.name}/{result.source_hash}.json"
        for root in ("s3://first/prefix", "s3://second"):
            assert remote_storage.objects[f"{root}/{artifact_key}"] == b"first"
            assert json.loads(remote_storage.objects[f"{root}/{metadata_key}"]) == {
                "source_hash": result.source_hash, "artifact_hash": result.artifact_hash,
            }
    assert not any(url.startswith("s3://readonly/") for url in remote_storage.objects)
    writes = [call for call in remote_storage.calls if call[:2] == ["s3", "upload_file"]]
    # Fetch metadata from one cache and the bytes from another.
    for result in built.values():
        del remote_storage.objects[
            f"s3://first/prefix/artifacts/{result.component.name}/{result.artifact_hash}"
        ]
    fresh = components.Project(repo, tmp_path / "fresh", "HEAD", s3_caches=locations)

    def unexpected_build(*args):
        pytest.fail("A complete remote hit must not rebuild")

    monkeypatch.setattr(fresh, "_build_component", unexpected_build)
    assert fresh.build(["app"])["app"].artifact_hash == built["app"].artifact_hash
    assert _artifact_path(fresh, "app").read_bytes() == b"first"
    assert all(fresh.check_caches(["app"]).values())
    for result in built.values():
        key = f"metadata/{result.component.name}/{result.source_hash}.json"
        assert json.loads((fresh.cache.root / key).read_text()) == json.loads(
            remote_storage.objects[f"s3://first/prefix/{key}"]
        )
    assert writes == [
        call for call in remote_storage.calls if call[:2] == ["s3", "upload_file"]
    ]
    # Explicitly fetch the dependency before checking offline.
    assert _artifact_path(fresh, "base").read_bytes() == b"first"
    # Local hits do not need AWS.
    remote_storage.failures.update(("readonly", "first", "second"))
    assert all(fresh.check_caches(["app"]).values())


def test_check_and_cached_build_do_not_hydrate_archives(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    locations = [components._remote_location("rw:s3://cache", kind="s3")]
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=locations)
    built = writer.build(["app"])
    reader = components.Project(repo, tmp_path / "reader", "HEAD", s3_caches=locations)

    def unexpected_build(*args):
        pytest.fail("A complete remote hit must not rebuild")

    monkeypatch.setattr(reader, "_build_component", unexpected_build)
    remote_storage.calls.clear()
    assert reader.check_caches(["app"])["app"] is not None
    assert reader.build(["app"])["app"].artifact_hash == built["app"].artifact_hash
    assert not any(
        call[:2] == ["s3", "download_file"] and "/artifacts/" in call[2]
        for call in remote_storage.calls
    )
    assert not (tmp_path / "reader/artifacts").exists()


@pytest.mark.parametrize("action", ["check", "build"])
@pytest.mark.parametrize("app_index_missing", [False, True])
def test_manifest_reports_requested_hit_when_dependency_output_is_missing(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
    action: str, app_index_missing: bool,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    location = components._remote_location("rw:s3://cache", kind="s3")
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=[location])
    built = writer.build(["app"])
    del remote_storage.objects[f"s3://cache/artifacts/base/{built['base'].artifact_hash}"]
    if app_index_missing:
        del remote_storage.objects[f"s3://cache/{writer.cache.source_id_key(writer.component('app'))}"]
    config = tmp_path / "config.yml"
    config.write_text("s3_caches: [rw:s3://cache]\n")
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "manifest.json"
    summary = tmp_path / "summary.md"
    remote_storage.calls.clear()
    args = [
        action, "--cache-dir", str(tmp_path / "reader"),
        "--artifact-manifest", str(output), "app",
    ]
    if action == "check":
        args.extend(["--pretty-summary", str(summary)])
    assert components.main(args) == 0
    result = json.loads(output.read_text())
    assert result["app"]["hit"] is True
    assert result["app"]["artifact_hashes"]["app"] == built["app"].artifact_hash
    assert result["base"] == {"hit": False}
    assert not any(call[:2] == ["s3", "upload_file"] for call in remote_storage.calls)
    assert not any(
        call[:2] == ["s3", "download_file"] and "/artifacts/" in call[2]
        for call in remote_storage.calls
    )
    if action == "check":
        assert '["app<br/>hit"]:::hit' in summary.read_text()
        assert '["base<br/>miss"]:::miss' in summary.read_text()


@pytest.mark.parametrize("action", ["check", "build"])
def test_manifest_uses_requested_index_without_dependency_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    cache = tmp_path / "cache"
    writer = components.Project(repo, cache, "HEAD")
    built = writer.build(["app"])
    _remove_from_local_cache(writer, "base")
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "manifest.json"
    assert components.main([
        action, "--cache-dir", str(cache), "--artifact-manifest", str(output), "app",
    ]) == 0
    result = json.loads(output.read_text())
    assert result["app"]["artifact_hashes"]["app"] == built["app"].artifact_hash
    assert result["base"] == {"hit": False}
    assert not (cache / "artifacts/base").exists()


@pytest.mark.parametrize("action", ["check", "build"])
def test_manifest_checks_each_explicitly_requested_component(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    location = components._remote_location("rw:s3://cache", kind="s3")
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=[location])
    built = writer.build(["app"])
    del remote_storage.objects[f"s3://cache/artifacts/base/{built['base'].artifact_hash}"]
    config = tmp_path / "config.yml"
    config.write_text("s3_caches: [rw:s3://cache]\n")
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "manifest.json"
    assert components.main([
        action, "--cache-dir", str(tmp_path / "reader"),
        "--artifact-manifest", str(output), "app", "base",
    ]) == 0
    result = json.loads(output.read_text())
    assert result["app"]["hit"] is True
    assert result["base"]["hit"] is (action == "build")


@pytest.mark.parametrize("action", ["check", "build"])
def test_manifest_checks_requested_outputs_not_just_metadata(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch, action: str,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    location = components._remote_location("rw:s3://cache", kind="s3")
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=[location])
    built = writer.build(["app"])
    del remote_storage.objects[f"s3://cache/artifacts/app/{built['app'].artifact_hash}"]
    config = tmp_path / "config.yml"
    config.write_text("s3_caches: [rw:s3://cache]\n")
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "manifest.json"
    assert components.main([
        action, "--cache-dir", str(tmp_path / "reader"),
        "--artifact-manifest", str(output), "app",
    ]) == 0
    result = json.loads(output.read_text())
    assert result["app"]["hit"] is (action == "build")
    assert result["base"]["hit"] is True


@pytest.mark.parametrize("second", ["base", "other"])
def test_manifest_build_rechecks_requested_components_after_dependency_rebuild(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch, second: str,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    (base / "manifest.yml").write_text(
        (base / "manifest.yml").read_text() + "passthrough_environment: [DYNAMIC]\n"
    )
    (base / "build.sh").write_text('printf "%s" "$DYNAMIC" > base-output\n')
    other = repo / "build/components/other"
    other.mkdir()
    (other / "manifest.yml").write_text(
        "type: archive\nartifact: other-output\n"
        "docker_image: {type: hub, tag: ubuntu:24.04}\n"
        "dependencies: [base]\n"
    )
    (other / "build.sh").write_text('cat "$TORQ_COMPONENT_DEP_BASE" > other-output\n')
    _commit(repo, "use a shared dependency")
    location = components._remote_location("rw:s3://cache", kind="s3")
    monkeypatch.setenv("DYNAMIC", "old")
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=[location])
    built = writer.build(["app"])
    del remote_storage.objects[f"s3://cache/artifacts/base/{built['base'].artifact_hash}"]
    monkeypatch.setenv("DYNAMIC", "new")
    config = tmp_path / "config.yml"
    config.write_text("s3_caches: [rw:s3://cache]\n")
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "manifest.json"
    assert components.main([
        "build", "--cache-dir", str(tmp_path / "reader"),
        "--artifact-manifest", str(output), "app", second,
    ]) == 0
    result = json.loads(output.read_text())
    expected_hash = hashlib.sha256(b"new").hexdigest()
    assert result["base"]["artifact_hashes"]["base"] == expected_hash
    assert result["app"]["artifact_hashes"]["app"] == expected_hash
    assert result["app"]["source_hash"] != built["app"].source_hash
    assert result[second]["hit"] is True


def test_manifest_checks_all_named_outputs_without_downloading(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    manifest = base / "manifest.yml"
    manifest.write_text(manifest.read_text().replace(
        "artifact: base-output\n", "artifacts: {one: base-output, two: other-output}\n"
    ))
    (base / "build.sh").write_text("printf one > base-output\nprintf two > other-output\n")
    _commit(repo, "add outputs")
    location = components._remote_location("rw:s3://cache", kind="s3")
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=[location])
    built = writer.build(["base"])["base"]
    del remote_storage.objects[f"s3://cache/artifacts/base/{built.artifact_hashes['two']}"]
    config = tmp_path / "config.yml"
    config.write_text("s3_caches: [rw:s3://cache]\n")
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "manifest.json"
    remote_storage.calls.clear()
    assert components.main([
        "check", "--cache-dir", str(tmp_path / "reader"),
        "--artifact-manifest", str(output), "base",
    ]) == 0
    assert json.loads(output.read_text()) == {"base": {"hit": False}}
    assert not any(
        call[:2] == ["s3", "download_file"] and "/artifacts/" in call[2]
        for call in remote_storage.calls
    )


def test_manifest_checks_requested_image_availability(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    image = repo / "build/components/image"
    image.mkdir()
    _write_image_component(image, repo)
    _commit(repo, "add image")
    s3 = [components._remote_location("rw:s3://cache", kind="s3")]
    ecr = [components._remote_location(
        "rw:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images", kind="ecr"
    )]
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=s3, ecr_caches=ecr)
    component = writer.component("image")
    source_hash = _source_hash(writer, "image")
    assert source_hash is not None
    writer.cache.store_source_hash(component, source_hash, publish=True)
    writer.cache.store(component, source_hash, {"image": ("b" * 64, None)})
    config = tmp_path / "config.yml"
    config.write_text(
        "s3_caches: [rw:s3://cache]\n"
        "ecr_caches: [rw:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images]\n"
    )
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    output = tmp_path / "manifest.json"
    args = [
        "check", "--cache-dir", str(tmp_path / "reader"),
        "--artifact-manifest", str(output), "image",
    ]
    assert components.main(args) == 0
    assert json.loads(output.read_text())["image"]["hit"] is True
    remote_storage.images.clear()
    assert components.main(args) == 0
    assert json.loads(output.read_text()) == {"image": {"hit": False}}
    assert not any(call[:2] == ["docker", "pull"] for call in remote_storage.calls)


def test_build_hydrates_only_selected_dependency_output(
    tmp_path: Path, remote_storage,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    base = repo / "build/components/base"
    manifest = base / "manifest.yml"
    manifest.write_text(manifest.read_text().replace(
        "artifact: base-output\n", "artifacts: {selected: base-output, other: other-output}\n"
    ))
    (base / "build.sh").write_text("printf first > base-output\nprintf other > other-output\n")
    app = repo / "build/components/app"
    manifest = app / "manifest.yml"
    manifest.write_text(manifest.read_text().replace("- base\n", "- base:selected\n"))
    (app / "build.sh").write_text(
        'cat "$TORQ_COMPONENT_DEP_BASE_SELECTED" > app-output\n'
    )
    _commit(repo, "use named dependency")
    locations = [components._remote_location("rw:s3://cache", kind="s3")]
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=locations)
    built = writer.build(["app"])
    del remote_storage.objects[
        f"s3://cache/metadata/app/{built['app'].source_hash}.json"
    ]
    reader = components.Project(repo, tmp_path / "reader", "HEAD", s3_caches=locations)
    remote_storage.calls.clear()
    assert reader.build(["app"])["app"].artifact_hash == built["app"].artifact_hash
    downloads = [
        call[2] for call in remote_storage.calls
        if call[:2] == ["s3", "download_file"] and "/artifacts/" in call[2]
    ]
    assert downloads == [
        f"s3://cache/artifacts/base/{built['base'].artifact_hashes['selected']}"
    ]


def test_image_hydrated_only_when_needed_by_build(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    image = repo / "build/components/image"
    image.mkdir()
    _write_image_component(image, repo)
    app = repo / "build/components/app"
    manifest = app / "manifest.yml"
    manifest.write_text(manifest.read_text().replace("- base\n", "- image\n"))
    (app / "build.sh").write_text(
        'test -n "$TORQ_COMPONENT_DEP_IMAGE"\nprintf first > app-output\n'
    )
    _commit(repo, "use image dependency")
    s3 = [components._remote_location("rw:s3://cache", kind="s3")]
    ecr = [components._remote_location(
        "rw:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images", kind="ecr"
    )]
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=s3, ecr_caches=ecr)
    component = writer.component("image")
    source_hash = _source_hash(writer, "image")
    assert source_hash is not None
    artifact_hash = "b" * 64
    writer.cache.store_source_hash(component, source_hash, publish=True)
    writer.cache.store(component, source_hash, {"image": (artifact_hash, None)})
    remote_storage.local_images.clear()
    reader = components.Project(repo, tmp_path / "reader", "HEAD", s3_caches=s3, ecr_caches=ecr)
    exists = lambda value: f"sha256:{value}" in remote_storage.local_images
    monkeypatch.setattr(reader, "_docker_image_exists", exists)
    monkeypatch.setattr(reader.cache, "image_exists", exists)
    remote_storage.calls.clear()
    assert reader.check_caches(["image"])["image"] is not None
    assert reader.build(["image"])["image"].artifact_hash == artifact_hash
    assert not any(call[:2] == ["docker", "pull"] for call in remote_storage.calls)
    reader.build(["app"])
    assert len([call for call in remote_storage.calls if call[:2] == ["docker", "pull"]]) == 1


def test_remote_named_outputs_require_complete_verified_set(
    tmp_path: Path, remote_storage
) -> None:
    component = SimpleNamespace(
        name="named", named_artifacts=True, artifact_names=["one", "two"],
        artifact_type="archive",
    )
    source_hash = "a" * 64
    files = [tmp_path / name for name in ("one", "two")]
    outputs = {}
    for path in files:
        path.write_text(path.name)
        outputs[path.name] = (components._file_hash(path), path)
    location = components._remote_location("rw:s3://cache", kind="s3")
    cache = components.Cache(tmp_path / "writer", [location], [], lambda _: False)
    cache.store(component, source_hash, outputs)
    reader = components.Cache(tmp_path / "reader", [location], [], lambda _: False)
    second_key = f"s3://cache/artifacts/named/{outputs['two'][0]}"
    second = remote_storage.objects.pop(second_key)
    remote_storage.calls.clear()
    assert reader.lookup_available(component, source_hash) is None
    assert not any(
        call[:2] == ["s3", "download_file"] and "/artifacts/" in call[2]
        for call in remote_storage.calls
    )
    assert not (reader.metadata_dir / "named" / f"{source_hash}.json").exists()
    assert reader.fetch_artifact(component, outputs["two"][0]) is None
    remote_storage.objects[second_key] = b"corrupt"
    with pytest.raises(components.ComponentError, match="hash mismatch"):
        reader.fetch_artifact(component, outputs["two"][0])
    remote_storage.objects[second_key] = second
    assert reader.fetch_artifact(component, outputs["two"][0]).read_text() == "two"
    assert reader.lookup_available(component, source_hash) == {
        name: value[0] for name, value in outputs.items()
    }


def test_dependency_hydration_verifies_downloaded_archive(
    tmp_path: Path, remote_storage,
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    locations = [components._remote_location("rw:s3://cache", kind="s3")]
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=locations)
    built = writer.build(["base"])["base"]
    remote_storage.objects[f"s3://cache/artifacts/base/{built.artifact_hash}"] = b"corrupt"
    reader = components.Project(repo, tmp_path / "reader", "HEAD", s3_caches=locations)
    assert reader.check_caches(["base"])["base"] is not None
    with pytest.raises(components.ComponentError, match="hash mismatch"):
        reader.build(["app"])


def test_remote_publication_errors_attempt_other_writers(
    tmp_path: Path, remote_storage
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    locations = [
        components._remote_location(value, kind="s3")
        for value in ("rw:s3://broken", "rw:s3://healthy")
    ]
    remote_storage.failures.add("broken")
    project = components.Project(repo, tmp_path / "cache", "HEAD", s3_caches=locations)
    component = project.component("base")
    output = tmp_path / "output"
    output.write_bytes(b"new")
    with pytest.raises(components.ComponentError, match="publication failed"):
        project.cache.store(component, "a" * 64, {"base": (components._file_hash(output), output)})
    assert any(url.startswith("s3://healthy/artifacts/") for url in remote_storage.objects)
    assert not any("/metadata/" in url for url in remote_storage.objects)
    assert project.cache.metadata_hashes(component, "a" * 64) is None
    with pytest.raises(components.ComponentError, match="AccessDenied"):
        project.cache.lookup_hashes(component, "a" * 64)


def test_remote_ecr_fanout_pull_and_hash_verification(tmp_path: Path, remote_storage) -> None:
    s3 = [components._remote_location("rw:s3://metadata", kind="s3")]
    repos = [
        components._remote_location(
            f"{mode}:123456789012.dkr.ecr.eu-west-1.amazonaws.com/{name}", kind="ecr"
        )
        for mode, name in (("ro", "readonly"), ("rw", "first"), ("rw", "second"))
    ]
    component = SimpleNamespace(
        name="image", named_artifacts=False, artifact_names=["image"],
        artifact_type="docker_image",
    )
    source_hash, artifact_hash = "a" * 64, "b" * 64
    cache = components.Cache(
        tmp_path / "cache", s3, repos,
        lambda value: f"sha256:{value}" in remote_storage.local_images,
    )
    cache.store(component, source_hash, {"image": (artifact_hash, None)})
    references = [
        f"{location.location}:image-{artifact_hash}" for location in repos[1:]
    ]
    assert set(remote_storage.images) == set(references)
    assert len([call for call in remote_storage.calls if call[:2] == ["docker", "push"]]) == 2
    assert len([call for call in remote_storage.calls if call[:2] == ["docker", "login"]]) == 1
    # Pull an image again after it disappears from the daemon.
    assert cache._pull_image(component, artifact_hash)
    remote_storage.local_images.clear()
    del remote_storage.images[references[0]]
    fresh = components.Cache(
        tmp_path / "fresh", s3, repos,
        lambda value: f"sha256:{value}" in remote_storage.local_images,
    )
    assert fresh._pull_image(component, artifact_hash)
    remote_storage.local_images.clear()
    remote_storage.images[references[1]] = "sha256:" + "c" * 64
    with pytest.raises(components.ComponentError, match="image hash mismatch"):
        fresh._pull_image(component, artifact_hash)


@pytest.mark.parametrize("indexed", [False, True])
@pytest.mark.parametrize("config_digest", ["sha256:" + "b" * 64, "sha256:" + "c" * 64, None])
def test_ecr_pull_verifies_manifest_without_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, indexed: bool,
    config_digest: str | None,
) -> None:
    location = components._remote_location(
        "ro:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images", kind="ecr"
    )
    cache = components.Cache(tmp_path / "cache", [], [location], lambda _: False)
    digest = "sha256:" + "d" * 64
    manifest = {"config": {"digest": config_digest}} if config_digest else {}
    requests = []
    commands = []

    def batch_get_image(**kwargs):
        requests.append(kwargs["imageIds"][0])
        content = manifest
        if indexed and "imageTag" in kwargs["imageIds"][0]:
            content = {"manifests": [
                {"digest": digest, "platform": {"os": "linux", "architecture": "amd64"}},
                {"digest": "sha256:" + "e" * 64,
                 "platform": {"os": "unknown", "architecture": "unknown"}},
            ]}
        return {"images": [{
            "imageId": {"imageDigest": digest}, "imageManifest": json.dumps(content),
        }], "failures": []}

    def run(command, **kwargs):
        commands.append(command)
        if command[:2] == ["docker", "version"]:
            return "linux/amd64"
        assert command[:2] in (["docker", "pull"], ["docker", "tag"])
        return ""

    monkeypatch.setattr(cache, "_get_ecr_client", lambda _: SimpleNamespace(
        batch_get_image=batch_get_image
    ))
    monkeypatch.setattr(cache, "_authenticate", lambda _: None)
    monkeypatch.setattr(components, "_run", run)
    component = SimpleNamespace(name="image")
    if config_digest != "sha256:" + "b" * 64:
        message = "hash mismatch" if config_digest else "Invalid ECR manifest"
        with pytest.raises(components.ComponentError, match=message):
            cache._pull_image(component, "b" * 64)
        assert all(command[:2] != ["docker", "pull"] for command in commands)
    else:
        assert cache._pull_image(component, "b" * 64)
        reference = f"{location.location}@{digest}"
        assert ["docker", "pull", "--quiet", reference] in commands
        assert commands[-1] == [
            "docker", "tag", reference, components._local_image_tag("b" * 64),
        ]
    if indexed:
        assert requests[-1] == {"imageDigest": digest}


def test_remote_ecr_lookup_without_pull(tmp_path: Path, remote_storage) -> None:
    s3 = [components._remote_location("rw:s3://metadata", kind="s3")]
    repos = [components._remote_location(
        "rw:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images", kind="ecr"
    )]
    component = SimpleNamespace(
        name="image", named_artifacts=False, artifact_names=["image"],
        artifact_type="docker_image",
    )
    source_hash, artifact_hash = "a" * 64, "b" * 64
    exists = lambda value: f"sha256:{value}" in remote_storage.local_images
    components.Cache(tmp_path / "cache", s3, repos, exists).store(
        component, source_hash, {"image": (artifact_hash, None)}
    )
    remote_storage.local_images.clear()
    remote_storage.calls.clear()
    fresh = components.Cache(tmp_path / "fresh", s3, repos, exists, pull_images=False)
    assert fresh.lookup_available(component, source_hash) == {"image": artifact_hash}
    assert not any(call[:2] == ["docker", "pull"] for call in remote_storage.calls)
    remote_storage.images.clear()
    assert components.Cache(
        tmp_path / "missing", s3, repos, exists, pull_images=False
    ).lookup_available(component, source_hash) is None


def test_remote_metadata_failure_does_not_publish_local_hit(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    locations = [
        components._remote_location(f"rw:s3://{name}", kind="s3")
        for name in ("first", "second")
    ]
    project = components.Project(repo, tmp_path / "cache", "HEAD", s3_caches=locations)
    source_hash = _source_hash(project, "base")
    upload = project.cache._upload

    def fail_metadata(location, key, source):
        if location == locations[0] and key.startswith("metadata/"):
            raise components.ComponentError("metadata write failed")
        upload(location, key, source)

    monkeypatch.setattr(project.cache, "_upload", fail_metadata)
    with pytest.raises(components.ComponentError, match="metadata write failed"):
        project.build(["base"])
    key = f"metadata/base/{source_hash}.json"
    assert f"s3://second/{key}" in remote_storage.objects
    assert f"s3://first/{key}" not in remote_storage.objects
    assert project.cache.metadata_hashes(project.component("base"), source_hash) is None


def test_remote_cache_configuration_and_invalid_metadata(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = tmp_path / "config.yml"
    config.write_text(
        "s3_caches: [ro:s3://first/prefix, rw:s3://second]\n"
        "ecr_caches: [ro:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images]\n"
    )
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    s3, ecr = components._configured_cache_settings()[:2]
    assert [location.writable for location in s3] == [False, True]
    assert not ecr[0].writable
    for kind, value in (
        ("s3", "s3://missing-mode"), ("s3", "rw:https://wrong"),
        ("ecr", "ro:not-ecr/images"),
    ):
        with pytest.raises(components.argparse.ArgumentTypeError):
            components._remote_location(value, kind=kind)
    repo = tmp_path / "repo"
    _create_repo(repo)
    with pytest.raises(components.ComponentError, match="require an S3 cache"):
        components.Project(repo, tmp_path / "cache", "HEAD", ecr_caches=ecr)
    project = components.Project(repo, tmp_path / "cache", "HEAD", s3_caches=s3)
    source_hash = _source_hash(project, "base")
    remote_storage.objects[f"s3://first/prefix/metadata/base/{source_hash}.json"] = b"{}"
    with pytest.raises(components.ComponentError, match="Invalid cache metadata"):
        all(project.check_caches(["base"]).values())


def test_queries_never_pull_images(monkeypatch: pytest.MonkeyPatch) -> None:
    project_options = {}

    class FakeProject:
        def __init__(self, *args, **kwargs):
            project_options.update(kwargs)

        def check_caches(self, names, **kwargs):
            return {"base": None}

    monkeypatch.setattr(components, "Project", FakeProject)
    monkeypatch.setattr(components, "_check_workingtree", lambda: None)

    assert components.main(["check", "base"]) == 0
    assert project_options["pull_images"] is False


def test_cache_configuration_home_and_environment_precedence(
    tmp_path: Path, remote_storage, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _create_repo(repo)
    monkeypatch.setattr(components, "REPO_ROOT", repo)
    home_config = Path.home() / ".config" / "torq-forge" / "config.yml"
    home_config.parent.mkdir(parents=True)
    home_config.write_text("s3_caches:\n  - rw:s3://home-cache/prefix\n")

    assert components.main([
        "--ignore-dirty", "build", "--cache-dir", str(tmp_path / "home-cache"), "base",
    ]) == 0
    assert any(key.startswith("s3://home-cache/prefix/artifacts/") for key in remote_storage.objects)

    selected = tmp_path / "selected.yml"
    selected.write_text(
        "s3_caches:\n  - ro:s3://readonly\n  - rw:s3://first\n  - rw:s3://second\n"
        "ecr_caches:\n  - ro:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images\n"
    )
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(selected))
    s3, ecr = components._configured_cache_settings()[:2]
    assert [location.location for location in s3] == [
        "s3://readonly", "s3://first", "s3://second",
    ]
    assert [location.writable for location in s3] == [False, True, True]
    assert not ecr[0].writable
    remote_storage.objects.clear()
    assert components.main([
        "--ignore-dirty", "build", "--cache-dir", str(tmp_path / "env-cache"), "base",
    ]) == 0
    assert {key.split("/")[2] for key in remote_storage.objects} == {"first", "second"}

    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(tmp_path / "missing.yml"))
    remote_storage.objects.clear()
    remote_storage.calls.clear()
    assert components.main([
        "--ignore-dirty", "build", "--cache-dir", str(tmp_path / "missing-cache"), "base",
    ]) == 1
    assert not remote_storage.objects
    assert not remote_storage.calls


@pytest.mark.parametrize(
    ("option", "location"),
    [
        ("--s3-cache", "ro:s3://cache"),
        ("--ecr-cache", "ro:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images"),
    ],
)
def test_remote_cache_cli_options_are_rejected(option: str, location: str) -> None:
    with pytest.raises(SystemExit) as error:
        components._parse_args(["build", option, location, "base"])
    assert error.value.code == 2


def test_cache_configuration_optional_default_and_path_expansion(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    assert components._configured_cache_settings()[:2] == ([], [])
    config = Path.home() / "caches.yml"
    config.parent.mkdir(parents=True)
    config.write_text("s3_caches: [ro:s3://selected]\n")
    monkeypatch.setenv("TORQ_FORGE_CONFIG", "~/caches.yml")
    assert components._configured_cache_settings()[:2] == (
        [components.RemoteLocation(False, "s3://selected")], [],
    )
    monkeypatch.chdir(Path.home())
    monkeypatch.setenv("TORQ_FORGE_CONFIG", "caches.yml")
    assert components._configured_cache_settings()[:2][0][0].location == "s3://selected"
    config.write_text("{}\n")
    assert components._configured_cache_settings()[:2] == ([], [])


def test_cache_configuration_aws_credentials_are_used_for_remote_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.yml"
    config.write_text(
        "aws_credentials:\n"
        "  access_key_id: access-key\n"
        "  aws_secret_access_key: secret-key\n"
        "  aws_session_token: session-token\n"
        "s3_caches: [ro:s3://cache]\n"
        "ecr_caches: [ro:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images]\n"
    )
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    s3, ecr, credentials, _ = components._configured_cache_settings()
    assert credentials == {
        "aws_access_key_id": "access-key",
        "aws_secret_access_key": "secret-key",
        "aws_session_token": "session-token",
    }

    clients = []
    session = SimpleNamespace(
        client=lambda service, **kwargs: clients.append((service, kwargs)) or object()
    )
    sessions = []
    monkeypatch.setattr(
        components.boto3,
        "Session",
        lambda **kwargs: sessions.append(kwargs) or session,
    )
    cache = components.Cache(
        tmp_path / "cache", s3, ecr, lambda _: False, aws_credentials=credentials
    )
    cache._get_s3_client()
    cache._get_ecr_client(ecr[0])

    assert sessions == [credentials]
    assert clients == [("s3", {}), ("ecr", {"region_name": "eu-west-1"})]


def test_check_credentials_checks_remote_caches_without_docker_login(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    remote_storage,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = tmp_path / "config.yml"
    config.write_text(
        "s3_caches: [ro:s3://cache/prefix]\n"
        "ecr_caches: [ro:123456789012.dkr.ecr.eu-west-1.amazonaws.com/images]\n"
    )
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))

    assert components.main([
        "check-credentials", "--cache-dir", str(tmp_path / "cache"),
    ]) == 0

    output = capsys.readouterr()
    assert "s3://cache/prefix: valid" in output.out
    assert "123456789012.dkr.ecr.eu-west-1.amazonaws.com/images: valid" in output.out
    assert "2 valid, 0 invalid" in output.out
    assert ["s3", "head_bucket", "cache"] in remote_storage.calls
    assert ["ecr", "get_authorization_token", "eu-west-1", "123456789012"] in (
        remote_storage.calls
    )
    assert all(call[:2] != ["docker", "login"] for call in remote_storage.calls)

    remote_storage.calls.clear()
    remote_storage.failures.add("cache")
    assert components.main([
        "check-credentials", "--cache-dir", str(tmp_path / "cache"),
    ]) == 1
    output = capsys.readouterr()
    assert "s3://cache/prefix: invalid" in output.out
    assert "1 valid, 1 invalid" in output.out
    assert "AccessDenied" in output.err


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[", "Invalid YAML"),
        ("[]", "YAML mapping"),
        ("", "YAML mapping"),
        ("s3_cache: []", "Unknown cache configuration fields"),
        ("s3_caches: ro:s3://bucket", "must be a list"),
        ("ecr_caches: [42]", "must be a list"),
        ("s3_caches: [s3://bucket]", "must start with ro: or rw:"),
        ("ecr_caches: [rw:invalid/repo]", "Invalid ECR cache location"),
        ("aws_credentials: []", "aws_credentials must be a mapping"),
        ("aws_credentials: {access_key_id: key}", "must include non-empty"),
    ],
)
def test_cache_configuration_errors_are_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], text: str, message: str,
) -> None:
    config = tmp_path / "config.yml"
    config.write_text(text)
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(config))
    assert components.main(["--ignore-dirty", "list"]) == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("selection", ["missing.yml", "", "directory"])
def test_cache_configuration_explicit_path_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str
) -> None:
    path = tmp_path / selection
    if selection == "directory":
        path.mkdir()
    monkeypatch.setenv("TORQ_FORGE_CONFIG", str(path) if selection else "")
    with pytest.raises(components.ComponentError):
        components._configured_cache_settings()[:2]


def _expiring_hits(tmp_path: Path, written: list[str], read: list[str]):
    """Builds app and base into the caches written; returns a project that reads the caches read."""
    repo = tmp_path / "repo"
    _create_repo(repo)
    writer = components.Project(repo, tmp_path / "writer", "HEAD", s3_caches=[
        components._remote_location(value, kind="s3") for value in written
    ])
    writer.build(["app"])
    reader = components.Project(repo, tmp_path / "reader", "HEAD", s3_caches=[
        components._remote_location(value, kind="s3") for value in read
    ])
    return reader


def _describe_hits(reader, remote_storage) -> tuple[dict[str, dict], list[list[str]]]:
    remote_storage.calls.clear()
    descriptions = {
        name: reader.describe(result)
        for name, result in reader.check_caches(["base", "app"]).items()
    }
    return descriptions, [call[2:] for call in remote_storage.calls if call[1] == "copy"]


def _age(remote_storage, days: float) -> None:
    for url in remote_storage.objects:
        remote_storage.modified[url] = datetime.now(timezone.utc) - timedelta(days=days)


def test_manifest_hits_restart_the_lifetime_of_expiring_objects(
    tmp_path: Path, remote_storage,
) -> None:
    reader = _expiring_hits(tmp_path, ["rw:s3://cache"], ["rw:s3://cache"])
    kept = sorted(
        url for url in remote_storage.objects if "/artifacts/" in url or "/metadata/" in url
    )
    assert len(kept) == 4
    _age(remote_storage, 5)
    assert _describe_hits(reader, remote_storage)[1] == []  # no lifecycle rule

    remote_storage.expire_days["cache"] = 7
    _age(remote_storage, 2)
    assert _describe_hits(reader, remote_storage)[1] == []  # in the first half of its lifetime

    _age(remote_storage, 5)
    old = remote_storage.modified[kept[0]]
    descriptions, copies = _describe_hits(reader, remote_storage)
    assert sorted(copies) == [[url, url] for url in kept]
    assert all(remote_storage.modified[url] > old for url in kept)
    assert descriptions["app"]["archive_locations"]["app"] == [
        url for url in kept if "/artifacts/app/" in url
    ]
    assert _describe_hits(reader, remote_storage)[1] == []


def test_manifest_hits_copy_expiring_read_only_objects_into_a_writable_cache(
    tmp_path: Path, remote_storage,
) -> None:
    reader = _expiring_hits(
        tmp_path, ["rw:s3://protected"], ["rw:s3://wip", "ro:s3://protected"],
    )
    remote_storage.expire_days.update(protected=7, wip=7)
    _age(remote_storage, 5)
    descriptions, copies = _describe_hits(reader, remote_storage)
    assert copies == []  # main runs refresh them: they expire in more than a day
    archive = descriptions["app"]["archive_locations"]["app"][0]
    assert archive.startswith("s3://protected/artifacts/app/")

    _age(remote_storage, 7)
    descriptions, copies = _describe_hits(reader, remote_storage)
    kept = sorted(
        url for url in remote_storage.objects
        if url.startswith("s3://protected/") and ("/artifacts/" in url or "/metadata/" in url)
    )
    assert sorted(copies) == [[url, url.replace("s3://protected/", "s3://wip/")] for url in kept]
    assert descriptions["app"]["archive_locations"]["app"] == [
        archive.replace("s3://protected/", "s3://wip/"), archive,
    ]


def test_a_failed_copy_of_an_expiring_object_is_a_warning(
    tmp_path: Path, remote_storage, caplog: pytest.LogCaptureFixture,
) -> None:
    reader = _expiring_hits(tmp_path, ["rw:s3://cache"], ["rw:s3://cache"])
    remote_storage.expire_days["cache"] = 7
    _age(remote_storage, 5)
    remote_storage.copy_failures.update(remote_storage.objects)
    descriptions, copies = _describe_hits(reader, remote_storage)
    assert len(copies) == 4
    assert descriptions["app"]["archive_locations"]["app"][0].startswith("s3://cache/")
    assert caplog.text.count("S3 copy failed") == 4
