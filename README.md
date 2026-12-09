# torq-forge

`torq-forge` is a tool for setting up build environments and managing build
artifacts. It describes the sources and environment configuration required 
by a build, provisions that environment, caches the resulting artifacts, 
and retrieves them when needed.

In CI/CD pipelines, especially where job runners start with a clean state,
Forge helps configure build jobs concisely and reuse artifacts across runs. It
uses Git and cached build artifacts to reduce both network traffic and redundant
builds.

It relies on a git repository (potentially with submodules) as the source of truth 
and on a list of component manifests that describe individual builds and their 
build dependencies (environment and dependencies). 

The tool provides a way to cache build artifacts locally and optionally in
remote caches, reducing redundant builds and network traffic.

The tool can automatically build dependencies when needed but it has no 
sophisticated scheduling, builds are performed sequentially as dependencies 
are resolved. If you need proper parallel builds you can call the tool to build individual
components from a full-featured build system that can orchestrate parallel builds 
(e.g. GitHub Actions).

 
## How it works

1. The selected root-repository commit (by default `HEAD`) supplies the component
   manifests and source tree. Component manifests live in
   [`components/`](components/), one directory per component.
2. Forge resolves each requested component's dependencies, including a selected
   artifact when a dependency has multiple outputs. It processes dependencies
   before their consumers.
3. It computes a source hash from the component directory, declared source paths,
   dependency artifact hashes, and any supplied build parameters. A matching
   cached result is reused.
4. On a cache miss, Forge checks out the selected commit in a reusable,
   separate Git worktree, checks out only declared submodules, and runs the
   component's `build.sh` or Dockerfile. Scripts run in a declared native runner
   or a Docker build image.
5. Forge hashes the outputs and records them in the local cache and, when
   configured, publishes them to remote caches. Archive artifacts are files;
   Docker-image artifacts are kept in the Docker image store and identified by
   their image configuration digest.

Builds use the selected commit, not uncommitted source edits. By default,
`build` requires a clean working tree; `--ignore-dirty` bypasses that check but
does not make uncommitted files part of the build.

## Installation

Forge requires Python 3.10 or later and Git. Install Forge and its Python
dependencies from this directory:

```sh
python3 -m pip install .
```

This installs the `torq-forge` command.

- Docker is needed for components that build or run in containers; native
  runner components require the corresponding host OS.
- AWS credentials with suitable permissions when using S3 or ECR caches.

Run Forge from the repository containing the component manifests:

```sh
torq-forge list
torq-forge build torq-host-build
```

## Command-line options

```text
torq-forge [global-options] COMMAND [command-options]
```

Global options go before the command:

| Option | Description |
| --- | --- |
| `-h`, `--help` | Show help. Use `torq-forge COMMAND --help` for command help. |
| `--verbose` | Enable info logging. |
| `--debug` | Enable debug logging and timing details. |
| `-i`, `--ignore-dirty` | Allow `build` from a dirty working tree. |

These options are shared by commands unless noted:

| Option | Description |
| --- | --- |
| `--commit COMMIT` | Root repository commit to use; defaults to `HEAD`. Not used by `compare`, which takes two commits. |
| `--cache-dir DIR` | Local cache directory; defaults to `~/.cache/torq_components`. |
| `--parameters FILE` | JSON file mapping component names to string environment variables. These values are passed to the build and included in source hashes. |

### Commands

| Command | Arguments and command-specific options | Behavior |
| --- | --- | --- |
| `list` | Shared options | Print component names defined at the selected commit. |
| `check` | Shared options | Validate all component manifests, declared source paths, submodules, and dependency artifact references. Does not build or consult artifact caches. |
| `compare` | `OLD_COMMIT NEW_COMMIT`; `--cache-dir`, `--parameters` | Compare declared source paths and direct dependency source/output hashes between commits. Does not build or download artifacts. Output hashes can be `unknown` when unavailable in cache metadata and inputs differ; when all build inputs match, the output is marked `unchanged`. Statuses are colored in interactive terminals unless `NO_COLOR` is set. |
| `build` | `COMPONENT...`; shared options; `--json-output FILE` | Build requested components and their dependencies, reusing cached results. Prints component/artifact labels and hashes, or writes JSON results to the given file. Requires a clean working tree unless `--ignore-dirty` is set. |
| `clean` | `COMPONENT...`; shared options | Remove the selected components' local cached artifacts and metadata. Does not remove remote cache entries. |
| `check-cache` | `COMPONENT...`; shared options; `--batch`, `--pretty-summary FILE`, `--json-output FILE` | Check requested components and dependencies without building. Normally prints `hit` or `miss` and exits nonzero on a miss. `--batch` prints one tab-delimited component/status line and treats misses as results, not command failures. `--pretty-summary` writes a Markdown Mermaid dependency graph. `--json-output` requires `--batch` and writes each component's hit status and hashes. |
| `check-credentials` | Shared options; no component argument | Check read-only access to configured S3 buckets and ECR registries. Does not upload cache data or perform Docker login. |
| `get-source-hash` | `COMPONENT`; shared options | Print the source hash, resolving dependency artifacts as needed. |
| `get-artifact-path` | `COMPONENT[:ARTIFACT]`; shared options; `--manifest JSON` | Print the local path of a cached file artifact. For a multi-artifact component, select an artifact by name. `--manifest` accepts JSON or `@FILE` containing JSON from a prior `--json-output`; it resolves the artifact by that recorded hash. |
| `get-docker-image` | `COMPONENT`; shared options | Print a usable registry reference, local tag, or image ID for a cached Docker image. Does not pull the image. |
| `get-artifact-size` | `COMPONENT[:ARTIFACT]`; shared options; `-H`, `--human-readable` | Print cached artifact sizes in bytes, or binary units with `-H`. A component name reports all its artifacts. Remote sizes can be queried without downloading artifacts. |
| `download-archive` | `COMPONENT[:ARTIFACT]`; `--manifest JSON`; `--output FILE` | Without a checkout, download a recorded S3 archive to a file and verify its SHA-256 hash. |
| `get-docker-image-name` | `COMPONENT`; `--manifest JSON` | Without a checkout, print the recorded ECR image reference. Does not pull the image. |

`COMPONENT[:ARTIFACT]` selects an output from a component that declares named
artifacts. A plain component name is sufficient for single-artifact components.

### Examples

```sh
# Inspect components and validate their manifests at HEAD.
torq-forge list
torq-forge check

# Build a component and its dependencies at a specific commit.
torq-forge build --commit 0123456789abcdef torq-host-build

# Check several components and produce machine-readable cache results.
torq-forge check-cache --batch --json-output /tmp/cache.json torq-host-build website

# Locate a named artifact using hashes from a previous JSON result.
torq-forge get-artifact-path --manifest @/tmp/cache.json torq-host-build:torq-compiler-wheel

# Use the result from any directory, without a source checkout.
torq-forge download-archive --manifest @/tmp/cache.json --output /tmp/compiler.whl torq-host-build:torq-compiler-wheel
torq-forge get-docker-image-name --manifest @/tmp/cache.json toolchain-image

# Compare component inputs between two commits.
torq-forge compare OLD_COMMIT NEW_COMMIT
```

## Component manifests

Each component has a YAML manifest at
`build/components/COMPONENT/manifest.yml`. For example, see
[`torq-host-build/manifest.yml`](components/torq-host-build/manifest.yml) and
[`website/manifest.yml`](components/website/manifest.yml). Paths in manifests
are repository-relative and must not escape the repository.

Common fields:

| Field | Meaning |
| --- | --- |
| `type` | `archive` (the default) or `docker_image`. |
| `artifact` | For an archive component with one output, the repository-relative path where `build.sh` must create it. Use either this or `artifacts`. |
| `artifacts` | For an archive component with named outputs, a non-empty mapping of artifact names to output paths. |
| `dependencies` | List of component names or `component:artifact` references. A dependency on a multi-artifact component must select its artifact. |
| `sources` | Additional repository paths whose Git contents affect the source hash. The component directory itself is included automatically. |
| `submodules` | Submodule paths required during source checking and build. List enclosing submodules as well as nested ones. |
| `runner` | Run `build.sh` natively on Linux (`ubuntu-24.04`) or macOS (`macos-26`) instead of in a Docker image. |
| `docker_image` | For an archive component, its build image: `{type: hub, tag: IMAGE}` for a registry image, or `{type: component, name: COMPONENT}` for a Docker-image component built by Forge. |
| `dockerfile` | For a `docker_image` component, the Dockerfile path. Forge builds it from declared sources and dependency artifacts. |
| `build_args` | Mapping of Docker build-argument names to values; requires `dockerfile`. |
| `secrets` | Mapping of Docker secret IDs to host environment-variable names. Only variables present in the environment are passed to Docker. |
| `passthrough_environment` | List of host environment-variable names to pass through to the build script. |
| `sccache` | Boolean enabling sccache for a `build.sh` build. It is not supported with a Dockerfile build. |

Archive components must declare exactly one of `artifact` or `artifacts`.
Their `build.sh` is run from the repository root in the selected build
environment. A `docker_image` component normally declares `dockerfile`; if it
uses `build.sh` instead, it must declare a native `runner` and create the image
named by `TORQ_COMPONENT_IMAGE`.

The build environment also provides `TORQ_COMPONENT`,
`TORQ_COMPONENT_SOURCE_HASH`, `TORQ_COMPONENT_DEPENDENCIES` (JSON), and one
`TORQ_COMPONENT_DEP_<NAME>` variable per dependency. Archive dependencies are
available as paths; Docker-image dependencies are available as local image tags.

For reproducible builds, declare all source paths and dependencies that affect
the output. A change to a declared source, selected submodule commit, dependency
artifact, or build parameter changes the source hash and therefore invalidates
the corresponding cache entry.

## Cache configuration

Remote caches are configured in `~/.config/torq-forge/config.yml`, or at the
path named by `TORQ_FORGE_CONFIG`. If the default file is absent, Forge uses
only the local cache. Example:

```yaml
s3_caches:
  - ro:s3://example-build-cache/torq
  - rw:s3://example-build-cache/torq
ecr_caches:
  - ro:123456789012.dkr.ecr.us-east-1.amazonaws.com/torq
sccache:
  SCCACHE_BUCKET: example-sccache
```

Cache locations start with `ro:` (read-only) or `rw:` (read/write). ECR caches
require an S3 cache for metadata. Forge uses the standard AWS credential
provider chain unless `aws_credentials` is supplied in the configuration:

```yaml
aws_credentials:
  access_key_id: YOUR_ACCESS_KEY_ID
  aws_secret_access_key: YOUR_SECRET_ACCESS_KEY
  # aws_session_token: YOUR_SESSION_TOKEN
```

Do not commit credentials. Prefer the AWS SDK's environment, profile, or role
credentials where possible.

## JSON manifests and output

`build --json-output FILE` writes a JSON object keyed by component name.
`check-cache --batch --json-output FILE` writes the same information for hits
and `{"hit": false}` for misses. Successful entries contain `hit`,
`source_hash`, `artifact_hashes`, `artifact_type`, and `named_artifacts`.
For archives, `archive_locations` maps each artifact name to a list of S3
object URIs. For Docker images, `image` is the ECR reference, when available.
Forge checks remote locations when producing JSON; a local-only hit has empty
archive lists or no `image`. An S3 object may disappear or change after the
check, so `download-archive` tries recorded locations in order and verifies the
downloaded bytes against the recorded hash before replacing the output file.

The JSON can be passed as `--manifest @FILE` (or inline as `--manifest JSON`)
to `download-archive` and `get-docker-image-name` from any directory, without
a Git checkout or the original cache configuration. Downloading requires AWS
credentials with S3 read access through the standard AWS credential provider
chain, or Forge's `aws_credentials` configuration. Pulling an ECR image
requires appropriate registry authentication. No credentials are included in
the results. `get-artifact-path --manifest @FILE` still requires a checkout
and locates an artifact by its recorded hash rather than recalculating it.
