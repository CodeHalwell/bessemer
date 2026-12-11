# Container deployment

The images package Bessemer's current alpha runtime and examples. Their tests
qualify container behavior; they do not close the formal performance, 24-hour
soak or supported-platform gates in [production readiness](production-readiness.md).
The recipes below target CPython 3.12 on Linux x86_64. Nothing is deployed by
building an image or preparing these manifests.

## Build an inspectable artifact

The default Docker target, `runtime`, installs the framework and the basic
example without Pydantic. The optional `production` target adds the hash-pinned
Pydantic closure in [requirements-production.lock](../deploy/requirements-production.lock)
and defaults to [examples/production.py](../examples/production.py). That example
is a read-only demonstration; replace its catalog and host allowlist with your
application's configuration before using it as a service.

```sh
python3 deploy/build_image.py --target runtime --image bessemer:runtime-1.0.0 \
  --output work/container-runtime
python3 deploy/build_image.py --target production --image bessemer:production-1.0.0 \
  --output work/container-production
```

Use a new output directory for each build. The builder freezes the exact Docker
build inputs before building, hashes every file, labels the image with their
combined SHA-256 and the base Git revision, and records the immutable local
image ID. It also records whether the current working source still matches the
snapshot. `manifest.json`, `build.log`, `python-inventory.json` and
`os-packages.tsv` retain provenance and package inventory. A dirty Git tree is
identified explicitly; a Git revision alone is not proof of the built source.

Rust and Python base images are pinned by digest. Installer tools and the
optional Python closure are pinned by version and wheel SHA-256. Locks currently
contain the qualified x86_64 wheels; refresh and qualify them for another
architecture. Cargo uses `--locked`. Debian build packages still resolve from
their configured repositories, so this is not a bit-for-bit reproducible build.
Keep the inventories and vulnerability reports for the artifact you deploy.

The runtime uses the pinned Debian 13 Trixie image, while compilation retains
the pinned Debian 12 CPython image as an older glibc compatibility floor. Both
use CPython 3.12.16. The recorded [isolated base trial](../deploy/qualification/2026-11-04-trixie-trial.json)
kept all framework source and native payload bytes unchanged, and passed
hardened lifecycle and production HTTP checks. The newer runtime removes the
SQLite critical overflow and two FTS5 code-execution advisory matches present
in the older base. SQLite FTS5 CVE-2026-119373 remains an affected, unfixed high
advisory; the bundled examples execute no SQL. Other installed-package findings
and their deployment preconditions remain recorded rather than suppressed.

The builder explicitly selects the local Docker Unix socket and preserves
registry credentials and proxy settings. In the managed cloud environment it
passes `CODEX_PROXY_CERT` as the BuildKit `proxy_ca` secret. The certificate is
mounted only in networked build steps and is not copied into an image layer.
Outside that environment, normal Docker builds can omit the secret:

```sh
docker build --platform linux/amd64 --target runtime -t bessemer:runtime-1.0.0 .
docker build --platform linux/amd64 --target production -t bessemer:production-1.0.0 .
```

The container CI workflow also retains the tested image binaries in the
`tested-container-images-linux-amd64` artifact for 14 days. Its
`tested-images.json` records the archive SHA-256, source digest and both immutable
image IDs. After downloading and extracting the artifact, compare the archive
hash with that record before loading it:

```sh
sha256sum tested-images.tar
docker load --input tested-images.tar
```

Inspect and run the image IDs listed in the JSON. The separate
`container-qualification` artifact contains the build inventories, scenario
manifests and logs. The recorded CI evidence links each artifact to its source
revision; local image IDs and registry pull digests have different roles.

## Run with resource and shutdown bounds

Images run as UID/GID `10001:10001`, with pinned Tini as PID 1 and Bessemer as
its direct child. Tini forwards signals and reaps adopted application orphans;
Bessemer supervises its workers. The exec-form entrypoint accepts an explicit
`run module:app` command without evaluating an application name in a shell.
The supplied image and manifests configure one supervised worker, adaptive
in-flight admission (with a 4,096-request safety ceiling), 256 connections, a
10-second handler deadline and a 20-second graceful deadline. The package
defaults outside these examples are 1,024 connections and 30-second request and
graceful deadlines. Explicit integer `max_in_flight` settings retain a fixed cap;
see [admission controls](production-controls.md#adaptive-request-admission).
`BESSEMER_*` environment settings can override those defaults, and explicit CLI
flags take precedence over environment settings.

```sh
docker run --rm --name bessemer \
  --cpus 1 --memory 512m --memory-swap 512m --pids-limit 128 \
  --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,size=16m \
  --cap-drop ALL --security-opt no-new-privileges:true \
  --stop-timeout 25 -p 127.0.0.1:8000:8000 \
  bessemer:runtime-1.0.0
```

The image health check probes native `/healthz` on loopback without using HTTP
proxy variables. An application that changes its health path or listening port
must supply a matching container health check. Put the service behind a trusted
TLS ingress, or mount a certificate and key read-only and pass `--tls-cert` and
`--tls-key` to terminate TLS natively (TLS 1.3 minimum; `--tls-min 1.2` opts
in to 1.2). The loopback publishing example exposes it only to the local host.
Size worker counts and bounds for the real workload, including memory for a
replacement worker overlapping its predecessor. Memory and PID limits belong
to the container/cgroup; the framework's RSS recycling setting is not a hard cap.

For a bind-mounted application, UID 10001 must be able to read the source files
and traverse mounted directories. A host file with mode `0600` owned by another
UID is correctly rejected. Prefer building application code into the image with
appropriate ownership and read permissions; test the same permissions and
read-only mounts you will deploy.

Allow at least the graceful timeout, one second for reaping, and a scheduling
margin before the container platform sends SIGKILL. The supplied 25-second
window accommodates the default 20-second graceful deadline. Tini handles PID 1
orphan adoption; the CLI supervisor handles TERM, worker recovery and its tracked
worker leaders. Running the unwrapped CLI as PID 1 does not reap arbitrary
adopted application grandchildren. See
[supervision](supervision.md) for cancellation, restart and descendant ownership.

## Authenticated example and orchestration

The production example requires `BESSEMER_EXAMPLE_API_KEY` from a secret manager.
Use a strong value of 16–4096 visible ASCII characters without spaces; never
bake it into the image or commit it into a manifest. Clients send it as
`X-API-Key`. `/healthz` and `/readyz` are explicitly public. API documentation is
disabled unless `BESSEMER_EXAMPLE_DOCS=1`; enabling it deliberately makes the
example's documentation paths public.

After building and verifying the production image, set `BESSEMER_IMAGE` to that
image and make the API key available to the deployment process, then run:

```sh
docker compose --file deploy/compose.yaml config --quiet
docker compose --file deploy/compose.yaml up --detach --no-build
```

[compose.yaml](../deploy/compose.yaml) sets CPU, memory, PID, filesystem,
capability, log rotation and stop bounds. Keep its secret environment value out
of generated configuration dumps. For a registry deployment, select the tested
immutable registry digest and verify that it corresponds to the recorded image.
Do not rely on a mutable tag to identify a qualified release.

[kubernetes.yaml](../deploy/kubernetes.yaml) is a preparation template, not an
applied deployment. Replace the image placeholder with a qualified registry
digest, configure the application's allowed host, and provision the referenced
`bessemer-api-key` Secret through your cluster's secret-management system. It
includes two replicas, rolling replacement, startup/readiness/liveness probes,
CPU and memory limits, a read-only root filesystem, dropped capabilities and a
memory-backed temporary directory. Probes explicitly use an allowed Host so a
Pod IP does not fail the application's host policy. Configure pod PID bounds in
the node/runtime policy and add network policy and ingress for your cluster.
The template has not been validated against a live Kubernetes cluster.

### Seccomp profile for io_uring

Docker's and containerd's default seccomp profiles (and so Kubernetes
`RuntimeDefault`) block `io_uring_setup`, so `io_backend="io_uring"` falls back
to epoll in a default container. [seccomp-io-uring.json](../deploy/seccomp-io-uring.json)
is Docker's default profile (from `moby/profiles`, `seccomp/default.json`, fetched
2026-11-05) with only `io_uring_setup`, `io_uring_enter` and
`io_uring_register` added to the allowed syscalls. It is opt-in; the shipped
compose and Kubernetes manifests keep the runtime default.

With Docker:

```sh
docker run --security-opt seccomp=deploy/seccomp-io-uring.json \
  --env BESSEMER_EVENT_LOOP=bessemer --env BESSEMER_IO_BACKEND=io_uring ...
```

With Kubernetes, copy the file to each node under the kubelet seccomp
directory (by default `/var/lib/kubelet/seccomp/`, for example as
`profiles/bessemer-io-uring.json`) and reference it relative to that
directory in the Pod or container `securityContext`:

```yaml
securityContext:
  seccompProfile:
    type: Localhost
    localhostProfile: profiles/bessemer-io-uring.json
```

The kernel must also allow io_uring (`sysctl kernel.io_uring_disabled` is 0)
and be Linux 6.1 or newer. Re-fetch and re-apply the three additions when
updating the base profile.

Configure proxy trust only for actual ingress addresses. Preserve the intended
Host and validate it through `allowed_hosts`. The example's health exemptions
and API key do not substitute for application authorization. See
[native controls](production-controls.md) for exact matching, secret rotation,
CORS, rate-limit and logging behavior. Rate quotas are per worker/replica. The
current metrics endpoint requires one worker per process and one scrape target
per replica.

## Qualification

```sh
python3 tests/deploy/qualify_container.py --image bessemer:runtime-1.0.0 \
  --expected-version 1.0.0 --output work/container-tests
```

The harness pins each run to the inspected immutable image ID, checks the
configured resource limits inside the container, and saves its manifest and
logs. It checks the untouched default application, native and Python HTTP,
non-root execution, worker crash recovery, in-flight graceful shutdown, hard
termination of a blocked loop, and container teardown after PID 1 is killed.
During rolling reload, the fixture keeps a request on the old worker until
the harness observes the replacement serving requests, the drain marker and
both worker PIDs. The harness releases that request through the container's
private tmpfs and checks the old worker's response and request tag. Both
the hold and the supervisor's grace period are bounded. The final shutdown
test uses a separate in-flight request.
Qualification fixtures are mounted read-only for tests and are not included in
the runtime image. Its generated manifest is the evidence for the tested image;
the presence of the harness alone does not establish a pass.

The historical [pre-init a3 qualification record](../deploy/qualification/2026-11-04-a3.json)
ties the tested runtime and production images to source digest
`6e1c4f077e4f75238484c1fb0ec2192cb3ca67c0b5904819ec8108029a4f4742`.
Both 512/256 MiB lifecycle runs and the production HTTP/authentication checks
passed. Exact-image Python dependency audits found no known advisories. The
OS reports retain 45 high package findings representing nine unique CVEs, with
the scoped component analysis; zero critical matches is not a clean-image
claim. That image is superseded: a later subprocess regression found adopted
zombies when the CLI itself was PID 1. The pinned-init replacement is undergoing
fresh lifecycle/orphan qualification; its image identity and scope must be used
for deployment. Both planned production-image soak runs were deliberately stopped
early at the user's request and are incomplete.

The [replacement init-image record](../deploy/qualification/2026-11-04-a3-init.json)
uses source digest `8fa1e5d46b617d851220c61bb4cc001e49cc55f159694f0d972284115dfee80d`.
Both 512/256 MiB runs passed all five lifecycle cases, including adopted-child
reaping while init and the supervisor remained alive. Its 15-second production
smoke passed all contracts. The planned 90-minute production-image soak was
deliberately cut short at 2914.713 seconds (48m35s), with 2908 successful checks,
at the user's request. It is
incomplete and does not establish soak acceptance. The earlier no-init two-hour
production run was also stopped early at 6247.529 seconds (1h44m8s), with
6233 successful checks, and remains historical/incomplete. Both containers
exited0 on TERM and were removed. The [partial results](../deploy/qualification/2026-11-04-production-partial.json)
and exact evidence archive retain the deliberate cancellation and cleanup.
Completed lifecycle, OS/Python audits and the separate core-wheel two-hour run
retain their own evidence and scope.
Tini `0.19.0-3+b8` is downloaded from signed Debian metadata and its archive
SHA-256 is enforced before installation. The image retains package/InRelease
receipts and records the independently observed executed-binary hash. Only Tini
was added to the OS package inventory; Python/Rust source and native payload
bytes match the preceding a3 candidate.

For an optional low-rate production-image soak, use the immutable image ID from
the build record and a fresh output directory:

```sh
python3 tests/deploy/qualify_production.py \
  --image "$(cat work/container-production/image-id.txt)" \
  --expected-version 1.0.0 --soak-duration 7200 \
  --output work/container-production-soak
```

The workload rotates the exact authentication/model/readiness contracts at no
more than one request per second, samples actual resource/process/health state,
and checks the complete bounded log stream for errors and secret disclosure.
A pass requires at least 97% of scheduled work to be delivered. This smoke
profile does not replace representative load or the specified 24-hour soak.

The recorded [4 November a2 qualification](../deploy/qualification/2026-11-04-a2.json)
contains the image IDs, exact source-file hashes, package inventories and full
test manifests. Both 512 MiB and 256 MiB runs passed native/Python HTTP, worker
crash recovery, live SIGHUP replacement, normal lifespan cleanup, hard deadlines
and PID 1 teardown. The observed approximately 58.6 MiB overlap peak applies to
that small fixture. The production image passed authentication, model, host,
missing-secret and shutdown checks. These historical a2 results must not be
applied to a later image without rerunning qualification.

OS advisory scanning is separate from Python dependency auditing. The pinned
Trivy scanner in `deploy/scan_image.py` scans a read-only exported image without
access to the Docker socket and records its database timestamp and SHA-256.
Its database and temporary downloads need several GiB of free disk space.
`completed_with_findings` is a report status, not a release pass. Preserve
affected components, available fixes and applicability analysis rather than
treating an absent fix as a dismissal. Pip and Debian-package scans do not
establish vulnerability coverage of the official image's `/usr/local` CPython
interpreter, arbitrary application code or newly disclosed vulnerabilities.
