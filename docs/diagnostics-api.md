# R515 Read-Only Diagnostics API

Status: feature branch implementation, not yet installed on Docker01.

## Goal

Give an external troubleshooting agent enough current R515 state to diagnose failures without giving that agent SSH, a shell, the Docker socket, filesystem write access, or any remediation action.

The design deliberately separates **privileged collection** from **unprivileged serving**:

1. a root-owned systemd collector reads local diagnostic state and writes sanitized JSON snapshots;
2. a separate unprivileged `r515diag` service serves only those snapshot files through a GET-only HTTP API;
3. the API process cannot invoke Docker, systemd, shell commands, or write back to the server.

This means an API client can inspect what the collector already recorded, but cannot make the collector run and cannot turn a diagnostic request into a server-side command.

## Components

### Quick collector

`r515-diagnostics-collector.timer` runs about once per minute and records:

- hostname, uptime, load and memory;
- root and `/mnt/storage` capacity/inodes;
- IP addresses, routes, listening TCP ports and host resolver state;
- exact safe Docker fields: container name, image, state, health, restart count, logging driver, Compose project/service, mounts and networks;
- Docker disk-usage summary;
- selected systemd unit states plus failed-unit summary;
- functional HTTP checks for Jellyfin, public Jellyfin, Prometheus, Grafana, Uptime Kuma, AdGuard and Byparr;
- public Jellyfin certificate details and remaining lifetime;
- active Prometheus alerts and active-target health;
- selected recent Docker/systemd logs with best-effort secret redaction.

The collector intentionally does **not** read Docker environment variables, Compose env files, auth files, ntfy topics, Healthchecks URLs, Mullvad credentials, Twilio credentials, or unrestricted configuration files.

### Deep collector

`r515-diagnostics-deep.timer` runs about every 15 minutes with lower CPU/I/O priority and records:

- root-disk directory sizes under `/srv/docker`, `/var/lib/docker` and `/var/lib/containerd`;
- root-backed files larger than 100 MB in those diagnostic areas;
- recent R515 backup files and sizes;
- root/bulk filesystem usage;
- Caddy's effective resolver file;
- an actual HTTPS/DNS probe from inside Caddy to the Let's Encrypt ACME directory.

This is intended to make incidents like the December root-disk alert and expired Caddy certificate diagnosable from one API without an interactive SSH session.

## API

Default bind:

```text
http://192.168.10.135:8765
```

The API is intentionally not added to the public Caddy configuration by the installer.

Endpoints:

| Method | Path | Authentication | Purpose |
| --- | --- | --- | --- |
| GET | `/healthz` | none | API liveness and snapshot age only |
| GET | `/v1/summary` | Bearer token | compact first-pass triage |
| GET | `/v1/snapshot` | Bearer token | full current diagnostic snapshot |
| GET | `/v1/deep` | Bearer token | storage/large-file/backup/Caddy deep snapshot |
| GET | `/openapi.json` | Bearer token | OpenAPI 3.1 schema for agent tools |

`HEAD` and `OPTIONS` are supported. `POST`, `PUT`, `PATCH` and `DELETE` always return HTTP 405.

There is no `/actions` route.

## Authentication

The installer creates a random 256-bit bearer token with:

```bash
openssl rand -hex 32
```

It is stored only on Docker01:

```text
/etc/r515-diagnostics-api.env
```

Permissions:

```text
root:r515diag 0640
```

The token is not committed to GitHub and the installer does not print the token by default.

When intentionally connecting an agent, retrieve it locally with:

```bash
grep '^R515_DIAG_TOKEN=' /etc/r515-diagnostics-api.env
```

Rotate by replacing that value with a new random token and restarting only `r515-diagnostics-api.service`.

## Service privilege model

### Collector

The collector runs as root because Docker and systemd diagnostics require privileged local reads.

Important boundary: it has **no HTTP listener**. An agent cannot pass commands, paths, service names, URLs or shell text to it. The collector's commands and allowlists are static source code.

It writes only:

```text
/var/lib/r515-diagnostics/snapshot.json
/var/lib/r515-diagnostics/deep.json
```

### API server

The HTTP process runs as the dedicated system account:

```text
r515diag
```

The systemd unit applies:

- `NoNewPrivileges=true`;
- `PrivateTmp=true`;
- `PrivateDevices=true`;
- `ProtectSystem=strict`;
- `ProtectHome=true`;
- kernel/control-group protections;
- namespace restrictions;
- empty capability bounding/ambient sets;
- read-only paths for the state, environment and application directories.

The API source itself imports no subprocess module and has no Docker/systemd interface.

## Installation

After review/merge, run the repository installer as root:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/DanielA9619/R515-Server/main/scripts/install-r515-diagnostics-api.sh)
```

The installer:

1. creates the unprivileged `r515diag` account;
2. installs the collector/API source;
3. preserves an existing token on reinstall;
4. installs the two collector timers and API systemd service;
5. runs Python and shell syntax validation;
6. seeds both snapshots;
7. starts the API;
8. tests `/healthz` and an authenticated `/v1/summary`.

No Caddy route, firewall change, SSH configuration, Docker Compose change or public exposure is performed.

## Local validation

```bash
source /etc/r515-diagnostics-api.env
curl -sS "http://$R515_DIAG_BIND:$R515_DIAG_PORT/healthz" | python3 -m json.tool
curl -sS -H "Authorization: Bearer $R515_DIAG_TOKEN" "http://$R515_DIAG_BIND:$R515_DIAG_PORT/v1/summary" | python3 -m json.tool
```

A write-method check should return 405:

```bash
curl -i -X POST -H "Authorization: Bearer $R515_DIAG_TOKEN" "http://$R515_DIAG_BIND:$R515_DIAG_PORT/v1/snapshot"
```

## Agent integration

For an agent with LAN/Tailscale reachability, give it:

- base URL;
- bearer token;
- `/openapi.json`.

Suggested operating instruction:

> Use the R515 Diagnostics API only for observation. Start with /v1/summary. If the cause is unclear, inspect /v1/snapshot and /v1/deep. Correlate functional checks, active alerts, container state, systemd state, certificate status, network/DNS state and recent logs. Do not claim a fix was applied; this API cannot modify the server. Return the likely root cause, supporting evidence, confidence, and a proposed fix for Daniel to approve separately.

A cloud-only agent cannot reach the default private address. Public exposure is intentionally a separate design decision. Do not add a WAN Caddy route merely to make integration convenient; use an authenticated private connector/tunnel or another explicitly reviewed access layer.

## Known privacy limits

The collector aggressively avoids known secret-bearing sources and applies redaction to selected logs. Diagnostic logs can still contain:

- client IP addresses;
- hostnames;
- usernames;
- media titles;
- other application-provided non-secret context.

Treat API access as sensitive even though it is read-only.

## CI contract

The feature includes CI checks that:

- compile both Python files;
- shell-parse the installer;
- assert all mutating HTTP verbs map to the 405 handler;
- assert the API process has no subprocess/Docker-socket/action surface;
- guard the collector from known R515 secret sources.

CI is a guardrail, not proof of security; review is still required before installation.
