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
 
## How to use

The tool is normally used as follows:

1. The user checks if one or more components are available in the cache using 
   the `torq-forge check` command:

   ```console
   $ torq-forge check --artifact-manifest results.json torq-host-build torq-astra-build
   ```

   If all the requested components are available in the cache, the `results.json`  
   will contain the cached artifact information for those components.

2. If any of the components are missing it launches the build for those components
   using the `torq-forge build` command:

   ```console
   $ torq-forge build --artifact-manifest results.json torq-host-build torq-astra-build
   ```

   After the build completes, `results.json` will contain the cached artifact
   information for those components (including cache hits and newly built artifacts).

3. The user now can use the artifact manifest to fetch the artifacts, either directly
   from the JSON or by using `torq-forge download-archive` and `torq-forge get-docker-image` 
   commands:

   ```console
   $ torq-forge download-archive --artifact-manifest results.json torq-host-build:compiler-wheel
   $ torq-forge get-docker-image --artifact-manifest results.json torq-build-image
   ```

## How it works

1. The selected root-repository commit (by default `HEAD`) supplies the component
   manifests and source tree. Component manifests live in
   `build/components/`, one directory per component.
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

Forge requires Python 3.12 or later and Git. Install Forge and its Python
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

These options are shared by repository commands (`list`, `check-components`,
`compare`, `build`, `check`, and `check-credentials`) unless noted.
Manifest-consuming commands do not use a checkout or these options:

| Option | Description |
| --- | --- |
| `--commit COMMIT` | Root repository commit to use; defaults to `HEAD`. Not used by `compare`, which takes two commits. |
| `--cache-dir DIR` | Local cache directory; defaults to `~/.cache/torq_components`. |
| `--parameters FILE` | JSON file mapping component names to string environment variables. These values are passed to the build and included in source hashes. |

### Commands

| Command | Arguments and command-specific options | Behavior |
| --- | --- | --- |
| `list` | Shared options | Print component names defined at the selected commit. |
| `check-components` | Shared options | Validate all component manifests, declared source paths, submodules, and dependency artifact references. Does not build or consult artifact caches. |
| `compare` | `OLD_COMMIT NEW_COMMIT`; `--cache-dir`, `--parameters` | Compare declared source paths and direct dependency source/output hashes between commits. Does not build or download artifacts. Output hashes can be `unknown` when unavailable in cache metadata and inputs differ; when all build inputs match, the output is marked `unchanged`. Statuses are colored in interactive terminals unless `NO_COLOR` is set. |
| `build` | `COMPONENT...`; shared options; `--artifact-manifest FILE` | Build requested components and their dependencies, reusing cached results. Prints component/artifact labels and hashes, or writes an artifact manifest and prints a completion summary. Requires a clean working tree unless `--ignore-dirty` is set. |
| `check` | `COMPONENT...`; shared options; `--pretty-summary FILE`, `--artifact-manifest FILE` | Check requested components and dependencies without building or pulling images. Prints one tab-delimited component/status line, or writes an artifact manifest and prints a summary with per-component statuses. Cache misses are results and do not cause a nonzero exit; errors still do. `--pretty-summary` writes a Markdown Mermaid dependency graph including transitive dependencies. |
| `check-credentials` | Shared options; no component argument | Check read-only access to configured S3 buckets and ECR registries. Does not upload cache data or perform Docker login. |
| `get-artifact-size` | `--artifact-manifest FILE`; optional `COMPONENT[:ARTIFACT]`; `-H`, `--human-readable` | Query the recorded S3/ECR locations and print tab-delimited artifact labels and sizes in bytes, or binary units with `-H`. Defaults to all artifacts; a component selector reports all its outputs. Does not download archives or pull images. |
| `download-archive` | `--artifact-manifest FILE`; `--output FILE`; optional `COMPONENT[:ARTIFACT]` | Download a recorded S3 archive and verify its SHA-256 hash before replacing the output. Infers the selector only when the manifest contains exactly one available archive artifact. |
| `get-docker-image` | `--artifact-manifest FILE`; optional `COMPONENT` | Print the recorded remote ECR image reference, never a local tag or ID. Infers the component only when the manifest contains exactly one available Docker image. Does not contact ECR, authenticate, or pull the image. |

`COMPONENT[:ARTIFACT]` selects an output from a component that declares named
artifacts. A plain component name is sufficient for single-artifact components.
`build` and `check` require at least one component; manifest output is optional.
The old `check` is now `check-components`, and `check-cache` is now `check`.
The old non-batch cache check and `--batch` flag are removed: `check` always
uses batch behavior. `--json-output` and `--manifest` are replaced by
`--artifact-manifest`. The `clean` and `get-source-hash` commands are removed.

### Examples

```sh
# Inspect components and validate their manifests at HEAD.
torq-forge list
torq-forge check-components

# Build a component and its dependencies at a specific commit.
torq-forge build --commit 0123456789abcdef --artifact-manifest /tmp/build.json torq-host-build

# Check several components and produce machine-readable cache results.
torq-forge check --artifact-manifest /tmp/cache.json torq-host-build website

# Use the result from any directory, without a source checkout.
torq-forge get-artifact-size --artifact-manifest /tmp/cache.json -H
torq-forge download-archive --artifact-manifest /tmp/cache.json --output /tmp/compiler.whl torq-host-build:torq-compiler-wheel
torq-forge get-docker-image --artifact-manifest /tmp/cache.json build-image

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

## Artifact manifest JSON

`build --artifact-manifest FILE` and `check --artifact-manifest FILE` write
a UTF-8 JSON object keyed by component name. This is a result manifest, not
the YAML component definition. There is no enclosing metadata or version field.

- `build` includes requested components and dependencies resolved during the
  build. Every entry is a hit, including newly built components.
- `check` includes only explicitly requested components, although it checks
  their dependencies too. A dependency miss also makes its consumer a miss.
  The optional pretty summary includes the full dependency graph but does
  not add dependency entries to the JSON.
- A miss is exactly `{"hit": false}`; no hashes or locations are known.
  Inspect `hit` in the JSON rather than the exit status to detect misses.

### Entry fields

| Field | JSON type | Meaning |
| --- | --- | --- |
| `hit` | boolean | Required on every entry. `true` means Forge resolved the component and its dependencies from a build or cache. It does **not** guarantee remote availability. |
| `source_hash` | string | Present on hits. A 64-character lowercase hexadecimal hash identifying build inputs: declared sources, dependency artifact hashes, and parameters. It is not the Git commit ID or the output hash. |
| `artifact_type` | string | Present on hits: `archive` or `docker_image`. |
| `named_artifacts` | boolean | Present on hits. `true` for the YAML `artifacts` mapping; `false` for a single `artifact` or Docker image. Determines artifact keys and selector syntax. |
| `artifact_hashes` | object of strings | Present on hits. Maps each artifact name to its 64-character lowercase hexadecimal content hash. For a single unnamed archive or Docker image the key is the component name. Named archives use the YAML artifact names. Archive hashes are SHA-256 of the file bytes; Docker hashes identify the image configuration, not its registry manifest digest. |
| `archive_locations` | object of string arrays | Present only for archive hits. The same keys as `artifact_hashes`, each mapping to an ordered list of S3 object URIs found when generating the manifest. Each URI ends in `/artifacts/COMPONENT/ARTIFACT_HASH`. An empty list means no configured remote copy was found, even if a local copy exists. |
| `image` | string | Present only for Docker-image hits with a discovered remote image. An ECR reference of the form `REGISTRY/REPOSITORY:COMPONENT-ARTIFACT_HASH`. Omitted for local-only images. This is a Docker registry reference, without an `https://` prefix. |

Example (hashes and locations are illustrative):

```json
{
  "compiler": {
    "hit": true,
    "source_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "artifact_hashes": {
      "wheel": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "tools": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    },
    "artifact_type": "archive",
    "named_artifacts": true,
    "archive_locations": {
      "wheel": [
        "s3://example-build-cache/torq/artifacts/compiler/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
      ],
      "tools": []
    }
  },
  "build-image": {
    "hit": true,
    "source_hash": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
    "artifact_hashes": {
      "build-image": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
    },
    "artifact_type": "docker_image",
    "named_artifacts": false,
    "image": "123456789012.dkr.ecr.us-east-1.amazonaws.com/torq:build-image-eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
  },
  "website": {
    "hit": false
  }
}
```

In this example, `compiler:wheel` can be downloaded, `compiler:tools` has no
remote copy, and `website` cannot be consumed. A single unnamed archive instead
has `named_artifacts: false` and uses its component name as the key in both
`artifact_hashes` and `archive_locations`.

### Consuming a manifest

All three consumers accept `--artifact-manifest FILE` from any directory,
without a Git checkout, component YAML, or the original cache configuration.
Inline JSON objects and `@FILE` are also accepted, for integrations such as
the fetch-artifacts GitHub action.

```sh
torq-forge get-artifact-size --artifact-manifest results.json compiler:wheel
torq-forge download-archive --artifact-manifest results.json --output compiler.whl compiler:wheel
torq-forge get-docker-image --artifact-manifest results.json build-image
```

`get-artifact-size` queries current remote sizes: S3 object byte lengths for
archives and ECR compressed image sizes for Docker images. It does not sum
sizes or use the local cache. Without a selector, it requires every manifest
entry and artifact to be available remotely; use a selector to inspect a
subset of a manifest containing misses or local-only outputs. All consumers
exit nonzero for invalid selections or missing remote locations.

Locations are a snapshot, not an availability guarantee. Size queries and
downloads try recorded S3 locations in order if an object has disappeared.
Downloads verify the recorded hash before atomically replacing the destination;
a corrupt object causes an error and leaves any existing destination unchanged.
`get-docker-image` simply returns the recorded reference, even if that image
has since disappeared.

Downloads and size queries require AWS read permissions for the recorded
S3 objects or ECR images, through the standard AWS credential provider chain
or Forge's `aws_credentials` configuration. Remote cache lists in configuration
are not used to select locations for these commands. Returning an image
reference needs no credentials; pulling it separately requires registry
authentication. No credentials or local filesystem paths are included in
the artifact manifest.
