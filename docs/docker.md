# Hermes WebUI — Docker setup guide

This is the comprehensive Docker reference. For a 5-minute quickstart, see the [README Docker section](../README.md#docker).

## TL;DR — pick one

| Setup | When to use | File |
|---|---|---|
| **Single-container** (recommended) | You just want chat working. WebUI runs the agent in-process. | `docker-compose.yml` |
| **Two-container** | You want isolation between gateway (CLI/Telegram/cron) and chat UI. | `docker-compose.two-container.yml` |
| **Three-container** | Two-container PLUS the dashboard for monitoring. | `docker-compose.three-container.yml` |
| **All-in-one image** (community fork — third-party, not maintained by us) | Podman 3.4 / multi-arch / supervisord-style preference. | [sunnysktsang/hermes-suite](https://github.com/sunnysktsang/hermes-suite) — see [#1399](https://github.com/nesquena/hermes-webui/issues/1399) for the original discussion |

### Available Docker tags

The WebUI Docker image is published to `ghcr.io/nesquena/hermes-webui` with these tags:

| Tag | Channel | Description |
|---|---|---|
| `:latest` | stable | The most recent stable release (from `v*` tags). Suitable for production. |
| `:experimental` | experimental | The most recent experimental release (from `exp-v*` tags). For early testing; may include breaking changes or unfinished features. Do not run in production. |
| `:X.Y` / `:X.Y.Z` | stable | Pinned stable releases (e.g., `:1.5`, `:1.5.0`). |
| `:X.Y` / `:X.Y.Z` | experimental | Pinned experimental releases — same version numbers but pushed from `exp-v*` tags. The `:experimental` floating tag always points at the latest of these. |

To track experimental builds in Docker Compose, use the `:experimental` tag:

```yaml
services:
  hermes-webui:
    image: ghcr.io/nesquena/hermes-webui:experimental
```

> **Note:** updating between `:experimental` builds requires `docker compose pull` followed by `docker compose up -d` — the floating tag is updated only when a new `exp-v*` release is pushed. Experimental builds are not pushed on every commit to the default branch.
>
> When update checks are enabled, a Docker-installed WebUI compares its baked release tag with the selected stable or experimental channel. Settings shows the number of newer channel releases and the matching `docker pull` command even though the image does not contain `.git` history.

> **Note (v0.14+):** If you use `docker-compose.three-container.yml`, both
> `hermes-agent` and `hermes-dashboard` initialise from the same image and write
> to the same `hermes-home` volume simultaneously. This can cause overlapping lock
> files and stale `gateway_state.json` entries. The unified pattern described in
> [Three-service unified setup (v0.14+)](#three-service-unified-setup-v014) below
> avoids this by running a single `hermes-agent` process that serves both the
> gateway and the dashboard.

If something stops working, **start with the single-container setup** — it's the simplest path and fixes most permission/UID/path-mismatch issues by construction.

## Production image security model

The production Docker image is hardened for the normal single-tenant container threat model:
Hermes WebUI assumes one operator controls the container, mounted Hermes home, and workspace.
The image does **not** install `sudo`, does not add runtime users to a sudo group, and does not
grant `NOPASSWD` escalation. If an agent/tool process gains a shell as `hermeswebui`, it should
not be able to become root with a passwordless sudo command.

The entrypoint still starts as `root` for a narrow init phase because Docker bind mounts often need
UID/GID alignment and ownership preparation before the app can read `~/.hermes`, `/workspace`,
`/app`, and `/uv_cache`. After that setup, `docker_init.bash` re-execs itself as the unprivileged
`hermeswebui` user and starts the server there. Init scratch files under `/tmp/hermeswebui_init`
are owner-only (`0700` directory, `0600` files), not world-writable.

For multi-tenant or hostile-container environments, rebuild with your own runtime user, mount policy,
and supervisor assumptions. Development images that need package-manager convenience should add
those tools in a dev-only Dockerfile instead of reintroducing passwordless sudo to production.

## 5-minute quickstart (single container)

```bash
git clone https://github.com/nesquena/hermes-webui
cd hermes-webui
cp .env.docker.example .env
# Edit .env if needed (most users can skip this on Linux)
docker compose up -d
open http://localhost:8787
```

That's it for a real personal Docker install. Your existing `~/.hermes`
directory is mounted, your `~/workspace` is browsable, and the WebUI
auto-detects your UID/GID from the mounted volume.

The single-container setup runs the WebUI only. It can create cron jobs and run
them manually from the Tasks panel. In Docker, scheduled jobs require the Hermes gateway daemon
to tick while you are away. If System Settings shows `Gateway not configured`,
use `docker-compose.two-container.yml`,
`docker-compose.three-container.yml`, or run `hermes gateway` separately before
relying on offline scheduled runs. See [Scheduled jobs and the gateway daemon](#scheduled-jobs-and-the-gateway-daemon) below for the full background and verification steps.

If your mounted `~/.hermes/hermes-agent` is a git checkout that the Agent may re-launch from (Agent v0.21.6 or newer: a self-updating checkout installed by the official installer or `hermes update`, or a writable checkout the Agent can adopt as one), the WebUI runs the container's staged copy of that Agent instead, so the Agent never re-launches the WebUI into your host's Python. As a result, Settings' Agent update reports that the Agent is not a git repository: update the Agent on the host with `hermes update`, then recreate the container (`docker compose up -d --force-recreate`) so it stages the updated Agent. The mounted checkout still runs directly, `.git` and in-app update included, whenever that Agent would not re-launch anyway (#8581, #8593): with `HERMES_DISABLE_LAZY_INSTALLS=1` (or `true`/`yes`); when its `install-stamp.json` names an update mechanism other than exactly `self`; or, with no stamp, when the checkout is mounted read-only. If the WebUI cannot tell, it runs the staged copy. A writable checkout without `install-stamp.json` (a plain `git clone`) runs the staged copy wherever it is mounted, because the Agent may adopt it as self-updating after a profile switch; update it on the host and recreate the container, as above.

When opt-in auto-install is enabled (`HERMES_WEBUI_AUTO_INSTALL=1`), an already-selected staged Agent is used directly without a stage-copy warning. A different staged directory still has to pass the ownership, ancestry, source-identity, and freshness checks.

For troubleshooting, reinstall, or onboarding reproduction trials, do not mount
your real `~/.hermes` unless you intentionally want to test real state. Use an
isolated Hermes home and follow
[`docs/onboarding-agent-checklist.md`](onboarding-agent-checklist.md) instead.

> **Linux note**: run Compose as the user who owns the Hermes home. The command
> `sudo docker compose up -d` can make Compose expand `${HOME}` as `/root`, so
> the default `${HOME}/.hermes` bind mount becomes `/root/.hermes` instead of
> your user's real Hermes directory. Prefer adding your user to the `docker group`
> and running `docker compose up -d`; if you must preserve the caller environment
> for a one-off root run, use `sudo -E docker compose up -d` and verify the
> rendered mount with `docker compose config` first.

## Optional GPU runtime image

The default Hermes WebUI Docker image stays CPU-only. GPU user-space packages
are installed only when you build a custom image with the opt-in build arg:

```bash
docker build --build-arg INSTALL_GPU_LIBS=1 -t hermes-webui:gpu .
```

That build path installs VA-API basics (`libva2`, `vainfo`), AMD Mesa VA-API
drivers (`mesa-va-drivers`), and the Intel non-free media driver when that
package is available from the configured Debian repositories. NVIDIA host
runtime tooling is not installed into the app image; use the NVIDIA Container
Toolkit on the host and pass GPUs through at runtime.

GPU passthrough still depends on host drivers, Docker runtime support, and
device mappings. The commands below are configuration guidance for a suitable
Linux Docker host; they are not a claim that native GPU passthrough was verified
in this workspace.

### Intel and AMD VA-API

Expose the host render devices and add the runtime user to the common video and
render groups:

```bash
docker run --rm \
  --device /dev/dri:/dev/dri \
  --group-add video \
  --group-add render \
  hermes-webui:gpu vainfo
```

For Compose, add the same mapping to a custom service definition:

```yaml
services:
  hermes-webui:
    image: hermes-webui:gpu
    devices:
      - /dev/dri:/dev/dri
    group_add:
      - video
      - render
```

`vainfo` should list the VA-API driver and supported profiles when the host
driver stack and container permissions are correct. The container entrypoint
preserves Docker-provided supplemental groups before it drops privileges to the
`hermeswebui` runtime user, so the WebUI process keeps access to `/dev/dri`.

### NVIDIA

Install and configure the NVIDIA Container Toolkit on the host first, then use
Docker's GPU runtime flag:

```bash
docker run --rm --gpus all hermes-webui:gpu nvidia-smi
```

For Compose, use a custom service with GPU access enabled:

```yaml
services:
  hermes-webui:
    image: hermes-webui:gpu
    gpus: all
```

If `nvidia-smi` is unavailable or reports no devices, fix the host NVIDIA driver
and container toolkit setup before debugging Hermes WebUI. The container image
only supplies the WebUI plus optional user-space media libraries; it cannot
provide host kernel drivers or the NVIDIA runtime.

## Scheduled jobs and the gateway daemon

**Symptom**: Cron jobs created in the Tasks panel never fire. System Settings or Tasks shows:

- Orange "Gateway not configured", or
- Red "Gateway metadata stale" when runtime metadata is stale, or
- Red "Gateway endpoint not reachable" when WebUI has a gateway URL configured but cannot reach its health endpoint.

**Cause**: Scheduled cron ticks are not driven by the WebUI itself. The gateway daemon ticks the scheduler every 60 seconds; without one running, scheduled jobs sit idle. "Run now" / "Trigger" buttons still work because the WebUI handles those in-process.

The cron list itself is still read from the shared `HERMES_HOME` volume, not
from the gateway HTTP API. If the Tasks panel shows a gateway warning while the
job list loads, the warning is about scheduled ticking / gateway health, not
about the list endpoint.

In older gateway builds, or when the daemon runs in a separate container, `gateway_state.json` can become stale and WebUI may lose confidence even if the daemon is up. This is especially visible if the WebUI container has no gateway URL and can only inspect local state files from its own container.

**Fix**: Run a gateway container alongside the WebUI. The two-container compose file is the recommended path:

```bash
cp .env.docker.example .env
docker compose -f docker-compose.two-container.yml up -d
```

The compose files forward `API_SERVER_KEY` from `.env` into the `hermes-agent`
container. The agent only starts the gateway API listener (port 8642) when
`API_SERVER_KEY` is a usable value (>=16 chars) — `API_SERVER_ENABLED` alone
does nothing. Without a key, the gateway daemon still runs but port 8642 stays
unbound and the WebUI keeps showing **"Gateway endpoint not reachable"**. To
enable scheduled ticking and the green gateway pill, set a long random string
in `.env`:

```bash
echo "API_SERVER_KEY=$(openssl rand -hex 24)" >> .env
docker compose -f docker-compose.two-container.yml up -d --force-recreate
```

The compose file forwards the same value to the WebUI as
`HERMES_WEBUI_GATEWAY_API_KEY`, so the health probe authenticates automatically.

The three-container layout adds the dashboard but is otherwise the same shape. If you must stay single-container, you can run `hermes gateway` inside the container as a long-lived background process, but the compose split is sturdier.

If you maintain a custom compose file, make sure the **WebUI service** points at
the gateway service over the compose network:

```yaml
services:
  hermes-webui:
    environment:
      - HERMES_API_URL=http://hermes-agent:8642
      # HERMES_WEBUI_GATEWAY_BASE_URL=http://hermes-agent:8642 also works.
```

If WebUI browser chat is routed through that gateway and you expect approval prompts for guarded tools, set the gateway chat backend and opt into the runs API path in the **WebUI service**:

```yaml
services:
  hermes-webui:
    environment:
      - HERMES_WEBUI_CHAT_BACKEND=gateway
      - HERMES_WEBUI_GATEWAY_BASE_URL=http://hermes-agent:8642
      - HERMES_WEBUI_GATEWAY_USE_RUNS_API=true
      # HERMES_WEBUI_GATEWAY_API_KEY=... when the gateway requires API auth.
```

`HERMES_WEBUI_GATEWAY_USE_RUNS_API=true` is required for gateway approval cards because approval-capable gateway runs emit approval requests on the runs API transport. Leaving it unset keeps browser chat on the legacy chat-completions path.

Do not copy only `API_SERVER_ENABLED=true` / `API_SERVER_HOST=0.0.0.0` into the
agent service as a standalone fix. If you intentionally enable the agent API
server, the agent also requires a real `API_SERVER_KEY` (at least 8 characters),
and the WebUI still needs `HERMES_API_URL` or `HERMES_WEBUI_GATEWAY_BASE_URL` to
reach that service from its container.

**Verify**: Once the gateway is up, the System Settings pill should turn green and the Tasks banner disappear. From the host:

```bash
export GATEWAY_BASE_URL="${HERMES_API_URL:-${HERMES_WEBUI_GATEWAY_BASE_URL:-http://hermes-agent:8642}}"
docker compose -f docker-compose.two-container.yml exec hermes-agent hermes gateway status
curl -sS "${GATEWAY_BASE_URL%/}/health/detailed" | jq '.gateway_state, .state'
```

If the service name differs in your compose file, `docker compose -f docker-compose.two-container.yml ps` lists the running services.
For container-to-container diagnostics, set one of `HERMES_API_URL` or `HERMES_WEBUI_GATEWAY_BASE_URL` in the WebUI environment, then restart WebUI.

In these multi-container setups the Gateway runs in the `hermes-agent` service, not in the WebUI container, so WebUI reports it as managed outside WebUI (#8391): the Gateway card in System Settings shows a note instead of Start/Stop/Restart, the agent-health banner has no Restart button, and `POST /api/gateway/start|stop|restart` answers `409` with `code: gateway_externally_managed`. Restart the Gateway where it runs, for example `docker compose -f docker-compose.two-container.yml restart hermes-agent`. A WebUI that monitors this machine's own Gateway through a loopback URL (such as `HERMES_WEBUI_GATEWAY_BASE_URL=http://127.0.0.1:8642`) keeps these controls once it has seen that Gateway running for the active profile; if the Gateway is stopped and WebUI has not seen it running yet, the card says WebUI hasn't confirmed it runs on this machine, and starting it once with `hermes gateway start` (or `hermes --profile <name> gateway start` for a named profile; the card shows the exact command) lets WebUI manage it from then on.

Refs #2785, #4483.

## Three-service unified setup (v0.14+)

Since v0.14, `hermes-agent` can serve the gateway API and the built-in dashboard
from the same process by setting `HERMES_DASHBOARD_HOST` and
`HERMES_DASHBOARD_PORT`. Running agent and dashboard in one container means a
single writer to `hermes-home`, eliminating the concurrent-init write conflicts
that occur when `hermes-agent` and `hermes-dashboard` both start from the same
image against the same volume.

The three-service pattern uses two containers:

| Service | Image | Ports |
|---|---|---|
| `hermes-agent` | `nousresearch/hermes-agent:latest` | 8642 (gateway), 9119 (dashboard) |
| `hermes-webui` | `ghcr.io/nesquena/hermes-webui:latest` | 8787 (chat UI) |

Example compose snippet (save as `docker-compose.three-service.yml` or inline into your own file):

```yaml
services:
  hermes-agent:
    image: nousresearch/hermes-agent:latest
    container_name: hermes-agent
    command: gateway run
    ports:
      - "127.0.0.1:8642:8642"
      - "127.0.0.1:9119:9119"
    volumes:
      - hermes-home:/home/hermes/.hermes
      - hermes-agent-src:/opt/hermes
    environment:
      - HERMES_HOME=/home/hermes/.hermes
      - HERMES_WRITE_SAFE_ROOT=/home/hermes/.hermes
      - HERMES_UID=${UID:-1000}
      - HERMES_GID=${GID:-1000}
      - HERMES_DASHBOARD_HOST=0.0.0.0
      - HERMES_DASHBOARD_PORT=9119
    restart: unless-stopped
    networks:
      - hermes-net

  hermes-webui:
    image: ghcr.io/nesquena/hermes-webui:latest
    container_name: hermes-webui
    depends_on:
      - hermes-agent
    ports:
      - "127.0.0.1:8787:8787"
    volumes:
      - hermes-home:/home/hermeswebui/.hermes
      - hermes-agent-src:/home/hermeswebui/.hermes/hermes-agent:ro
      - ${HERMES_WORKSPACE:-${HOME}/workspace}:/workspace
    environment:
      - HERMES_WEBUI_HOST=0.0.0.0
      - HERMES_WEBUI_PORT=8787
      - HERMES_WEBUI_STATE_DIR=/home/hermeswebui/.hermes/webui
      - WANTED_UID=${UID:-1000}
      - WANTED_GID=${GID:-1000}
    restart: unless-stopped
    networks:
      - hermes-net

networks:
  hermes-net:
    driver: bridge

volumes:
  hermes-home:
  hermes-agent-src:
```

Open http://localhost:8787 for chat and http://localhost:9119 for the dashboard.
Check `hermes gateway run --help` for the exact flag names for your agent release —
the env-var equivalents shown above (`HERMES_DASHBOARD_HOST`, `HERMES_DASHBOARD_PORT`)
are available in recent releases alongside the CLI flags.

If you need the separate dashboard container (e.g. resource limits per service),
`docker-compose.three-container.yml` still works. Add a `depends_on` from
`hermes-dashboard` to `hermes-agent` with a `condition: service_healthy` healthcheck
so the dashboard waits for the gateway to finish initialising agent-home before it
starts its own init pass.

## What goes wrong (and how to fix it)

### Compatibility policy and version pinning

WebUI shows the version it is currently running, but that display does not in itself guarantee tested compatibility with your agent release.

Until the compatibility boundary work in [#1925](https://github.com/nesquena/hermes-webui/issues/1925) and [#2491](https://github.com/nesquena/hermes-webui/issues/2491) land, the WebUI and Hermes Agent deployment should be treated as a release pair: the WebUI release is tested against its matching agent release and should be upgraded/pinned together.

If you use `latest`, use it consistently on both sides and avoid mixing a fixed tag with `latest`:
- fixed WebUI tag + `hermes-agent:latest`
- `hermes-webui:latest` + fixed `hermes-agent` tag

In multi-container setups, if you must run a pinned pair, prefer the matching tag in `docker-compose.two-container.yml`/`docker-compose.three-container.yml` and perform the agent-volume refresh workflow in [Upgrading the agent container](#upgrading-the-agent-container) whenever you upgrade the agent image.

If you see behavior issues after a mixed-version upgrade, capture both WebUI and hermes-agent versions and the compose layout in the issue.

### 1. "Permission denied" at startup

**Symptom**: Container starts but immediately crashes, logs show:
```
PermissionError: [Errno 13] Permission denied: '/home/hermeswebui/.hermes/...'
```

**Cause**: The container's user (UID 1000 by default) can't read your bind-mounted directory because your host files are owned by a different UID.

**Fix**: Set `UID` and `GID` in `.env` to match your host:
```bash
echo "UID=$(id -u)" >> .env
echo "GID=$(id -g)" >> .env
docker compose down && docker compose up -d
```

On macOS, host UIDs start at 501. On Linux, the first interactive user is usually UID 1000.

> **macOS Docker Desktop**: if UID mapping still misbehaves after the env fix, try toggling **Settings → General → File sharing implementation** between VirtioFS and gRPC-FUSE. Different implementations preserve UIDs across the host/container boundary differently.

### 2. ".env file mode 0640 → permission denied" (#1389)

**Symptom**: You set `HERMES_HOME_MODE=0640` (or some other group-readable mode) on your host `.env` file, container starts, then errors out:
```
[security] fixed permissions on .env (0o640 -> 0600)
failed to load .env: open .env: permission denied
```

**Cause**: WebUI's `fix_credential_permissions()` startup hook enforces 0600 by default. This is the right thing for a clean install but conflicts with operator-set modes.

**Fix**: Set one of these env vars in your `.env`:
- `HERMES_SKIP_CHMOD=1` — bypass the fixer entirely
- `HERMES_HOME_MODE=0640` — allow group bits, only strip world-readable

Both are documented in `api/startup.py::fix_credential_permissions()`.

> ⚠️ **Multi-container warning**: `HERMES_HOME_MODE` has DIFFERENT semantics in the agent image vs. the WebUI:
> - **WebUI**: credential FILE mode threshold (`0640` allows group bits on `.env`)
> - **Agent**: `HERMES_HOME` *directory* mode (default `0700`)
>
> `0640` on a directory has no owner-execute bit, so the agent can't traverse its own home → bricked. For multi-container setups, use `HERMES_HOME_MODE=0750` (group-traversable) or `0701` (x-only). The compose files have per-service comments that match each side's semantics.

### 3. "Workspace appears empty even though my files are there"

**Symptom**: WebUI loads but `/workspace` shows no files.

**Cause**: Same as #1 — UID mismatch on the bind mount.

**Fix**: Same as #1 — match host UID/GID via `.env`.

### 4. "Two-container setup: WebUI can't find agent source" (#858)

**Symptom**: WebUI logs at startup:
```
!! WARNING: hermes-agent source not found.
!!   Looked in: /home/hermeswebui/.hermes/hermes-agent
!!              /opt/hermes
```

**Cause**: The agent's source (`/opt/hermes` inside the agent container) needs to be exposed to the WebUI container via a shared volume. The two-container compose file does this via `hermes-agent-src` named volume, but if you're using bind mounts incorrectly the path won't resolve.

**Fix**: Use the named volumes that ship with `docker-compose.two-container.yml` — don't replace them with bind mounts unless you know what you're doing. The agent container writes its source to `/opt/hermes`, and the WebUI mounts that volume at `/home/hermeswebui/.hermes/hermes-agent`.

If you must use a bind mount: pick a host path, then mount it to `/opt/hermes` in the agent container AND `/home/hermeswebui/.hermes/hermes-agent` in the WebUI container.

### 5. "Tools (git, node, etc.) missing in two-container setup" (#681)

**Symptom**: You ask the agent to run `git status` in chat and it errors with `command not found`.

**Cause**: This is **architectural, not a bug**. In the two-container setup, agent processes started by the WebUI run **inside the WebUI container**, not the agent container. The WebUI image doesn't include git/node by design (it's a UI image, not a tool host).

**Workarounds**:
- **Single-container setup** (`docker-compose.yml`) — everything in one container, no boundary
- **Custom WebUI image** — extend the `Dockerfile` to install the tools you need
- **Combined image** ([sunnysktsang/hermes-suite](https://github.com/sunnysktsang/hermes-suite)) — community fork that ships agent+webui+dashboard in one container

### 6. "config.yaml not loaded"

**Symptom**: You have a `config.yaml` in your host `~/.hermes/`, but the WebUI shows "no model configured" or doesn't pick up your custom providers.

**Cause**: Either the file isn't readable (UID/GID issue, see #1) or it's not in the expected path inside the container.

**Fix**:
- Verify: `docker exec hermes-webui ls -la /home/hermeswebui/.hermes/config.yaml`
- If it doesn't exist: your host bind mount is pointing at the wrong directory.
- If it exists but is unreadable: see #1 for the UID/GID fix.

### 7. "On Podman: can't share .hermes between containers"

**Symptom**: Two-container setup works on Docker but fails on Podman with permission errors no matter what UID/GID you set.

**Cause**: Podman 3.4 (Ubuntu 22.04 default) has limited support for `userns_mode: keep-id` across multiple containers — files written by one container appear with a different UID in the other.

**Fix**: Either upgrade to Podman 4+ (which fixes this), or use the [single-container setup](#5-minute-quickstart-single-container), or use the [community all-in-one image](https://github.com/sunnysktsang/hermes-suite).

### 8. "API base URL set to localhost fails from Docker" (#3012)

**Symptom**: A provider, local model server, webhook, or custom API works on the host at `http://localhost:<port>`, but fails when the same URL is configured in Hermes WebUI running in Docker.

**Cause**: Inside a container, `localhost` means *that container*, not your laptop/host. The WebUI process cannot reach host services through `127.0.0.1` unless the service is running inside the same container.

**Fix**: Point Docker-hosted WebUI at the host gateway name instead:

- Docker Desktop on macOS/Windows: `http://host.docker.internal:<port>`
- Podman: `http://host.containers.internal:<port>`
- Linux Docker Engine: either publish the host service on the Docker bridge address, or add a host-gateway alias to your compose service:

```yaml
services:
  hermes-webui:
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

Then configure the URL as `http://host.docker.internal:<port>`. Also ensure the host service binds to an address reachable from containers (not only a loopback interface the Docker bridge cannot reach) and that your host firewall allows the connection.

### 9. "Failed to verify state directory" / restart loop on a bind-mounted state dir (#7027)

**Symptom**: Single-container deploy with the state directory bind-mounted from a
host directory, no `WANTED_UID` set. The container exits 1 and restart-loops:

```
-- Auto-detected workspace UID: 1024 (from /workspace)
touch: cannot touch '/app/data/.testfile': Permission denied
!! ERROR: Failed to verify state directory at /app/data
```

**Cause**: UID auto-detection used to read `/workspace` before the configured
state directory. In a stock image `/workspace` exists and is owned by the
image's own build-time `1024:1024`, so detection returned a value that carries
no information about the host — and because `1024` is also the fallback default,
the log read as if detection had found nothing.

**Fix**: Fixed in the init script — the configured `HERMES_WEBUI_STATE_DIR` is
now probed first. The full order is:

1. `$HERMES_WEBUI_STATE_DIR` (default `/app/data`) — a bind mount by definition
   in a single-container deploy, so its owner is the host identity to match
2. `/home/hermeswebui/.hermes`, `$HERMES_HOME`, `/opt/data` — the hermes-home
   shared volume in two-container setups (#668)
3. `/workspace` — used only when nothing above resolves
4. `1024` — fallback default

Root-owned candidates (UID 0, e.g. a freshly created named volume) are skipped
at every step. An explicitly supplied `WANTED_UID`/`WANTED_GID` always wins and
is never overwritten by detection — including the value `1024`, which earlier
versions treated as "unset".

If you are on an older image, the workaround is to set the IDs explicitly:

```bash
docker run -e WANTED_UID=$(id -u) -e WANTED_GID=$(id -g) ...
```

### 10. Fresh WebUI container fails its first start, restart works (#8106)

**Symptom**: In the two- or three-container setup, a newly created WebUI
container exits during its first start while the agent is running. Restarting
the same container succeeds. Older images log one of:

```
usermod: Failed to change ownership of the home directory
!! ERROR: Failed to set UID of hermeswebui user
```

```
chown: cannot access '/home/hermeswebui/.hermes/...': No such file or directory
!! ERROR: Failed to set owner of /home/hermeswebui
```

**Cause**: The root init changes the `hermeswebui` UID and then walks
`/home/hermeswebui` to align ownership. `~/.hermes` is shared with the running
agent, which replaces files by writing a temp file and renaming it, so an
entry can disappear between being listed and being changed. A restart does not
hit this because the UID already matches.

**Fix**: Fixed in the init script. Both ownership walks skip only entries that
no longer exist; any other `chown` error still stops startup with
`Failed to set owner of /home/hermeswebui`. On a UID change, files still owned
by the old UID inside `.git` directories and inside a writable
`~/.hermes/hermes-agent` checkout move to the new UID, as `usermod -u` did
before. A read-only agent source mount is left untouched.

To reproduce the race against an image (Linux Docker, local or remote daemon):

```bash
scripts/docker_first_start_race.sh IMAGE [RACE_ROUNDS]
```

Exit code 0 means every case passed. CI runs it in `docker-smoke.yml`.

### 11. Opt-in Agent extras (firecrawl / exa / parallel-web) missing after a container recreation (#8849)

**Symptom**: With `web.backend: firecrawl` (or another opt-in provider) in
`config.yaml`, web search and extract fail from the WebUI in the two-container
setup, even though the same backend works in the agent container. Installing
`firecrawl-py` into `/app/venv` by hand fixes it until the WebUI container is
recreated — then it is gone again.

**Cause**: `docker_init.bash` installs the staged Agent with only its curated
`[all]` extra. Provider extras such as `firecrawl`, `exa` and `parallel-web`
are deliberately outside `[all]` (they are opt-in), and the Agent's lazy
install refuses to run from an interpreter outside its selected dependency
environment. The WebUI server runs from `/app/venv`, so it can never install
them itself, and container recreation drops anything installed by hand.

**Fix**: Name the extras you selected in the **WebUI service** environment and
recreate the container:

```yaml
services:
  hermes-webui:
    environment:
      # Comma-separated Agent extras. Each value must be an extra the staged
      # Agent declares in its own [project.optional-dependencies].
      - HERMES_WEBUI_AGENT_EXTRAS=firecrawl,exa
```

The init script installs the staged Agent as `[all,<selection>]` (for example
`[all,firecrawl,exa]`), carrying the Agent's `[tool.uv] override-dependencies`
exactly as a plain install does. **Supported values** are the extra names the
staged Agent itself declares — at Agent v0.22.5 that includes `firecrawl`,
`exa`, `parallel-web`, `ddgs`, `anthropic`, `fal` and `edge-tts`. Every name is
validated against that Agent's `pyproject.toml`: an unknown name, a pip
requirement such as `firecrawl==4.53.2`, whitespace, a comma-spliced extra or
a shell metacharacter is refused before uv runs, and the container exits with
`Failed to validate HERMES_WEBUI_AGENT_EXTRAS`. The selection is never a
channel for arbitrary pip packages. Leaving the variable empty (the default)
keeps the historical `[all]`-only install byte for byte, so the default image
does not grow every provider.

**Cached restarts and config changes**: the extras check runs outside the
`.deps_installed` fast-restart guard, like the Hindsight client dependency.
A successful install records its identity — the normalised selection plus a
digest of the staged Agent's `pyproject.toml` it resolved from — in
`/app/venv/.agent-extras-installed`. A cached restart whose recorded identity
matches the current selection and staged inputs skips the install entirely;
a changed selection, a changed staged Agent source, or a venv from an image
built before the selection existed reinstalls the selection. A bare
`uv pip show` probe is deliberately not used as evidence: an extra may name
the Agent's own root package (for example `termux-all` depends on
`hermes-agent[termux]`), whose distribution is always present while the nested
extras are missing. An extra you stop selecting is left installed (but
unused); removing packages is deliberately not part of the cached path. A
failed rebuild rolls back to the previous venv and keeps its reduced-mode
boot: the post-guard extras retry only warns there, so a selection that cannot
be installed never turns that boot into a failed start.

**Read-only agent source mounts**: nothing here needs the agent source mount
to be writable. The install reads the staged Agent's `pyproject.toml` and
installs into `/app/venv` from the writable staged copy
(`/app/hermes-agent-src`), exactly as the `[all]` install already does. Keep
the WebUI-side agent source volume/bind mount read-only as the compose
examples do; `HERMES_WEBUI_AGENT_EXTRAS` changes neither the mount nor the
Agent PM guard on the agent side.

**Verify** (the selected backend must import from the WebUI's own venv, and
survive a restart and a recreation):

```bash
docker compose -f docker-compose.two-container.yml exec hermes-webui \
  /app/venv/bin/python -c "import firecrawl"

# Cached restart and recreation must both keep the selection working.
docker compose -f docker-compose.two-container.yml restart hermes-webui
docker compose -f docker-compose.two-container.yml up -d --force-recreate
docker compose -f docker-compose.two-container.yml exec hermes-webui \
  /app/venv/bin/python -c "import firecrawl"
```

### 12. Agent cannot write into its own home (`HERMES_WRITE_SAFE_ROOT` mismatch) (#9053)

**Symptom**: In the two- or three-container setup, the agent runs fine but
background writers that touch the shared home fail silently. The clearest
case is auto-TTS: no audio appears and no error is surfaced, because the
underlying write is refused. The agent's file tools (`write_file`, `patch`)
are refused the same way for any path in `hermes-home`.

**Cause**: The agent image ships with **both** of these set to `/opt/data`:

```
HERMES_HOME=/opt/data
HERMES_WRITE_SAFE_ROOT=/opt/data
```

`HERMES_WRITE_SAFE_ROOT` is the safe-root part of the agent's file-write
guard: the file tools (`write_file`, `patch`), TTS audio output and the other
writers that use this guard may only write under one of its directory prefixes
(`agent/file_safety.py` → `get_safe_write_roots()`). It doesn't cover shell
commands or the Agent's internal state files. The multi-container
compose files move the agent home onto the shared `hermes-home` volume at
`/home/hermes/.hermes` and override `HERMES_HOME` accordingly — but they left
`HERMES_WRITE_SAFE_ROOT` at the image default of `/opt/data`.

So the home the agent actually uses (`/home/hermes/.hermes`) sits **outside**
the configured safe root (`/opt/data`), and every guarded write into the home
is denied with:

```
Write denied: '/home/hermes/.hermes/...' is outside HERMES_WRITE_SAFE_ROOT (/opt/data)
```

**Fix**: Override `HERMES_WRITE_SAFE_ROOT` **together with** `HERMES_HOME`,
pointing both at the mounted home. The compose files shipped in this repo
already do this for every service that runs the agent image (`hermes-agent`
in both files, plus `hermes-dashboard` in the three-container file):

```yaml
environment:
  - HERMES_HOME=/home/hermes/.hermes
  - HERMES_WRITE_SAFE_ROOT=/home/hermes/.hermes
```

**Rules when you override these yourself:**

1. **Always set both.** `HERMES_HOME` alone leaves the guard pointing at the
   old path.
2. **Keep the values identical.** `HERMES_WRITE_SAFE_ROOT` must equal
   `HERMES_HOME` (it may also list additional prefixes, separated by `:`).
3. **Do not set it to `/`.** That doesn't widen the guard:
   `HERMES_WRITE_SAFE_ROOT=/` makes the agent refuse every file-tool and TTS
   write, including into its own home.
4. **Do not remove or empty it.** Leaving the line out of the compose file
   lets the image default (`/opt/data`) apply again, which is the original
   bug. Setting it to an empty value (`HERMES_WRITE_SAFE_ROOT=`) turns the
   safe-root check off entirely.
5. Pairing keeps the safe-root check on and only moves it to the directory
   the agent actually writes to. The guard's separate list of protected
   credential files (such as `.env`) still applies. It doesn't protect every
   settings file in the home: `config.yaml` and `auth.json` stay writable by
   the file tools, as in the single-container setup.

If you moved the home to a different path, update both variables to that
path and recreate the containers with the compose file you use, for example
`docker compose -f docker-compose.two-container.yml up -d --force-recreate`
(or `-f docker-compose.three-container.yml`). Verify the rendered values with
`docker compose -f <file> config` and inside the container with
`docker exec hermes-agent env | grep HERMES_`.

## Multi-container architecture

The two- and three-container setups use **named Docker volumes** (not bind mounts) by default for a reason: named volumes solve the UID/GID problem by construction. Docker creates the volume's root directory with the correct ownership, all containers reading/writing to it see the same files, no host-side permission setup required.

```
                 ┌─────────────────────────────────┐
                 │      hermes-home (volume)       │
                 │  (config, sessions, state, ...)  │
                 └─────────────────────────────────┘
                          ↑              ↑
                          │ rw           │ rw
                          │              │
      ┌──────────────┐    │              │    ┌──────────────┐
      │ hermes-agent │────┘              └────│ hermes-webui │
      │  (port 8642) │                        │  (port 8787) │
      └──────────────┘                        └──────────────┘
              │                                       ↑
              │ rw                                    │ ro
              ↓                                       │
      ┌─────────────────────────┐                     │
      │ hermes-agent-src (vol)  │─────────────────────┘
      │ (agent's Python source) │
      └─────────────────────────┘
```

The WebUI container doesn't ship with the agent's Python deps. At startup it copies the agent source from the shared volume into a writable stage (`/app/hermes-agent-src`) and installs it with `uv pip install -e "/app/hermes-agent-src[all]"`, passing the agent's own `[tool.uv] override-dependencies` as `--overrides` (since agent v0.22.5 its requirements only resolve with them, #8524). Opt-in provider extras named by `HERMES_WEBUI_AGENT_EXTRAS` are appended to that install (`[all,<selection>]`; see [troubleshooting #11](#11-opt-in-agent-extras-firecrawl--exa--parallel-web-missing-after-a-container-recreation-8849)). The WebUI mount is read-only; the agent container is the only writer.

## Upgrading the agent container

The `hermes-agent-src` named volume is initialised from the agent image's `/opt/hermes` on first `up`. Docker reuses the volume verbatim on every subsequent `up` — **even after `docker pull` of a newer agent image**. The cached volume content masks the new image's source tree, so a fresh `docker pull` of `nousresearch/hermes-agent:latest` does not by itself give you the new agent code, dependencies, or entrypoint.

This is the root cause of [#1416](https://github.com/nesquena/hermes-webui/issues/1416): the symptom looked like a missing entrypoint, but the entrypoint was actually present in the new image and hidden behind the stale named volume.

To upgrade the agent image cleanly, drop the source volume before recreating:

```bash
# Two-container setup
docker compose -f docker-compose.two-container.yml down
docker volume rm <project>_hermes-agent-src
docker compose -f docker-compose.two-container.yml pull
docker compose -f docker-compose.two-container.yml up -d

# Three-container setup
docker compose -f docker-compose.three-container.yml down
docker volume rm <project>_hermes-agent-src
docker compose -f docker-compose.three-container.yml pull
docker compose -f docker-compose.three-container.yml up -d
```

Replace `<project>` with your Compose project name (the parent directory by default; check with `docker volume ls`). The `hermes-home` volume (config, sessions, state) is left untouched — only `hermes-agent-src` (the agent's installed Python source) is recreated.

> The single-container setup (`docker-compose.yml`) does not use `hermes-agent-src` and is not affected by this upgrade pattern — pulling a newer WebUI image and `docker compose up -d --force-recreate` is sufficient.

## What the multi-container setup isolates (and what it doesn't)

The two- and three-container setups give you **process, network, and resource isolation** between the gateway and the chat UI:

- Each service has its own PID namespace and lifecycle — the agent process can crash without taking down the chat UI and vice versa.
- The gateway API (port 8642) is bound by the agent service only; the WebUI cannot bind it. Other containers reach the gateway via the `hermes-net` Docker network.
- Resource limits (`deploy.resources.limits` in `docker-compose.three-container.yml`) apply per service, so you can cap the agent independently of the dashboard.
- Restart policies, log streams, and container health checks are scoped per service.

What multi-container does **not** isolate:

- **Filesystem boundary.** Both services share `hermes-home` (config, sessions, state), and the WebUI mounts the agent's installed source from `hermes-agent-src`. The WebUI mount is read-only (since v0.51.84), but the agent service still has write access, and both services share the home volume.
- **UID/GID boundary.** Both services default to `${UID:-1000}` so files written by one are readable by the other. If you align them to different UIDs you'll get permission errors on the shared volume.
- **Trust boundary on the agent source.** The WebUI installs Python dependencies from the shared `hermes-agent-src` volume at startup. The read-only mount means a compromised WebUI cannot rewrite the agent source, but it does run code from that volume.

If you need **filesystem isolation** between the chat UI and the agent (e.g. you don't trust the WebUI to read agent state), the multi-container setup is not enough — run the agent on a separate host and connect the WebUI to it via the gateway HTTP API. If you don't need any boundary, the single-container setup is simpler.

The direct source mount is a compatibility bridge, not the long-term API contract. The current source/API boundary inventory and decoupling task list live in [`docs/rfcs/agent-source-boundary.md`](rfcs/agent-source-boundary.md) for [#2453](https://github.com/nesquena/hermes-webui/issues/2453). If you customize the compose files with bind mounts, keep the WebUI-side agent source mount read-only unless you are intentionally doing local development; `docker_init.bash` warns at startup when that path is writable.

## Bind-mount migration (advanced)

If you really need to bind-mount an existing host `~/.hermes` (e.g. you're keeping config in dotfiles, sharing with a non-Docker `hermes` install, etc.):

```yaml
volumes:
  hermes-home:
    driver: local
    driver_opts:
      type: none
      o: bind
      device: /home/youruser/.hermes
  hermes-agent-src:
    driver: local
    driver_opts:
      type: none
      o: bind
      device: /opt/hermes-agent-source
```

**Critical requirements**:

1. The host directory MUST be readable by your container UID. Run `id -u` on the host and ensure `~/.hermes` is owned by that UID (or readable via group bits).
2. ALL containers sharing the volume must run as the SAME UID/GID. Set `UID=$(id -u)` and `GID=$(id -g)` in `.env`.
3. If you run Compose with sudo, do not rely on `${HOME}` defaults: `sudo` often changes `$HOME` to `/root`, so `${HERMES_HOME:-${HOME}/.hermes}` becomes `/root/.hermes`. Prefer running Docker as your user; otherwise pass absolute paths with `sudo -E`, for example `HERMES_HOME=/home/youruser/.hermes HERMES_WORKSPACE=/home/youruser/workspace sudo -E docker compose up -d`, and confirm the rendered bind mount with `docker compose config`.
4. If your host `.env` is mode 0640, set `HERMES_SKIP_CHMOD=1` or `HERMES_HOME_MODE=0640` so the startup hook doesn't try to enforce 0600.
5. If you also move `HERMES_HOME` inside the container (for example to a non-default path), override `HERMES_WRITE_SAFE_ROOT` to the same path in the same change — see [#9053 above](#12-agent-cannot-write-into-its-own-home-hermes_write_safe_root-mismatch-9053). The agent's write guard is a separate variable from the home path and does not follow `HERMES_HOME` on its own.

## Reference

- [`docker-compose.yml`](../docker-compose.yml) — single container (recommended)
- [`docker-compose.two-container.yml`](../docker-compose.two-container.yml) — agent + webui
- [`docker-compose.three-container.yml`](../docker-compose.three-container.yml) — agent + dashboard + webui
- [`.env.docker.example`](../.env.docker.example) — environment variable template
- [`Dockerfile`](../Dockerfile) — single-container build
- [`docker_init.bash`](../docker_init.bash) — container entrypoint script

## Related issues

- #1416 — agent-image upgrade requires removing `hermes-agent-src` named volume (see [Upgrading the agent container](#upgrading-the-agent-container))
- #1389 — `HERMES_HOME_MODE` override (fixed in v0.50.254 — agent honors `HERMES_SKIP_CHMOD` and `HERMES_HOME_MODE`)
- #1399 — UID alignment in compose files (fixed in v0.50.260 via PR #1428 + this guide)
- #3012 — host `localhost` API URLs fail from Docker containers (use `host.docker.internal` / `host.containers.internal`)
- #3006 — `sudo docker compose` can mount `/root/.hermes` instead of the user's Hermes home
- #3243 — optional GPU runtime image/docs for containerized acceleration workloads
- #858 — two-container `/opt/hermes` path confusion
- #681 — tools running in WebUI container, not agent container (architectural)
- #668 — auto-detect UID/GID from mounted volume
- #569 — UID/GID detection priority order
- #7027 — state dir probed before `/workspace` in UID/GID detection (see [#9 above](#9-failed-to-verify-state-directory--restart-loop-on-a-bind-mounted-state-dir-7027))
- #8106: first-start ownership walks survive files the agent replaces in the shared home (see [#10 above](#10-fresh-webui-container-fails-its-first-start-restart-works-8106))
- #9053 — compose overrode `HERMES_HOME` but not `HERMES_WRITE_SAFE_ROOT`, so the agent could not write into its own home (see [#12 above](#12-agent-cannot-write-into-its-own-home-hermes_write_safe_root-mismatch-9053))

If you hit a new failure mode not covered here, please [open an issue](https://github.com/nesquena/hermes-webui/issues/new) with:

1. Which compose file you used
2. The error from `docker logs hermes-webui`
3. `docker exec hermes-webui id` output
4. `docker exec hermes-webui ls -la /home/hermeswebui/.hermes` output
