# Current Configuration

Last refreshed December 20, 2026 after the Docker01 root-disk remediation, backup/logging hardening, Jellyfin cache relocation, and Caddy public-certificate renewal repair.

## Physical host

- Dell PowerEdge R515
- 2 × AMD Opteron 4284 CPUs
- 8 cores per socket / 16 physical cores total
- no SMT; 16 logical CPUs total
- ~64 GB RAM (62 GiB usable reported by Linux)
- NVIDIA Quadro P400 passed through to `docker01`
- Broadcom / LSI SAS2008 SAS-2 controller using the `mpt3sas` driver
- Broadcom NetXtreme II BCM5716 dual-port Gigabit Ethernet
  - `nic0`: active and bridged through `vmbr0`
  - `nic1`: currently down / unused

### Physical disks

| Device | Drive | Current role |
| --- | --- | --- |
| `/dev/sda` | SK hynix SC311 256 GB SATA SSD | Proxmox EFI + root + swap + local-LVM |
| `/dev/sdb` | Seagate ST330006CLAR3000 3 TB SAS HDD | active `bulk` storage, ext4 at `/mnt/pve/bulk` |
| `/dev/sdc` | Seagate ST9146853SS 146 GB SAS HDD | present; no active filesystem/mount shown |
| `/dev/sdd` | Seagate ST9146853SS 146 GB SAS HDD | present; retains DDF RAID metadata |

Scrutiny currently sees all four physical drives and reports them as passing SMART health checks.

### Proxmox system SSD layout

The 256 GB SSD contains:

- 1 GiB EFI partition mounted at `/boot/efi`
- `pve-root`: ~69.2 GiB ext4
- `pve-swap`: 8 GiB
- `pve-data` thin pool: ~140.9 GiB

Current Proxmox storage use:

| Storage | Type | Approx. capacity | Approx. used | Approx. available |
| --- | --- | ---: | ---: | ---: |
| `bulk` | dir/ext4 | 2.7 TiB | 1.4 TiB | 1.2 TiB |
| `local` | dir | 67.6 GiB | 8.0 GiB | 56 GiB |
| `local-lvm` | LVM-thin | 140.9 GiB | ~79.2 GiB (56.24%) | ~61.7 GiB |

Host root usage at the September 24 checkpoint was about 13%.

As of October 30, 2026, `pve/data` is actively monitored by `lvm2-monitor.service` with the per-LV metadata profile `r515-thin-autoextend`. The profile uses `thin_pool_autoextend_threshold=90` and `thin_pool_autoextend_percent=5`. The `pve` volume group retained 16 GiB of free extents after configuration. Prometheus remains the primary notification layer, with local-LVM warning/critical alerts before the pool reaches exhaustion.

## Network

| Item | Current value |
| --- | --- |
| Gateway/router | `192.168.10.1` |
| Proxmox host | `192.168.10.50` |
| Debian Docker VM | `192.168.10.135` |
| Docker VM name | `docker01` |
| HAOS VM | `192.168.10.127` |
| Raspberry Pi HA fallback | `192.168.10.190` |
| Public Jellyfin | `https://mediahubdaniel.duckdns.org` |
| Private namespace | `*.r515.allenfamhouse.com` |

`docker01` uses a UniFi reservation at `192.168.10.135`.

## UniFi / WAN

WAN forwards currently required for public Jellyfin:

| WAN port | Protocol | Destination |
| --- | --- | --- |
| `80` | TCP | `192.168.10.135:80` |
| `443` | TCP | `192.168.10.135:443` |

Do not forward Jellyfin `8096`, Quick Links `8070`, qBittorrent `8080`, Portainer `9443`, Proxmox `8006`, AdGuard `3002`, Byparr `8191`, or the other private service ports publicly.

UniFi Teleport is the preferred private remote-access path.

## Tailscale mesh

Status: **installed and end-to-end validated**.

Tailscale is a second private management path alongside UniFi Teleport. It is not a replacement for Mullvad and does not replace the existing public Jellyfin path.

Current design:

- dedicated unprivileged Debian LXC on Proxmox;
- CT ID `102`, hostname `r515-tailscale`;
- AMD64 architecture with `/dev/net/tun` passed through;
- advertises subnet `192.168.10.0/24`;
- exit-node mode disabled;
- autostart enabled;
- Windows PC and iPhone are joined to the same tailnet.

Server-side checks passed, including gateway access, Proxmox access, and Docker01/Prometheus access. Client-side tests from both the PC and iPhone also passed, proving remote access through the subnet router.

Jellyfin remains on the current public Caddy path. qBittorrent remains behind Gluetun/Mullvad and is intentionally separate from Tailscale.

See [`tailscale.md`](tailscale.md) for the detailed configuration, validation results, and the ARM64-template installation issue that was corrected.

## AdGuard DNS

AdGuard Home runs on `docker01`:

```text
DNS:       192.168.10.135:53
Admin UI:  http://192.168.10.135:3002
Clean UI:  https://adguard.r515.allenfamhouse.com
```

Main/default LAN DHCP DNS points clients to `192.168.10.135`.

Private rewrites:

```text
*.r515.allenfamhouse.com -> 192.168.10.135
r515.allenfamhouse.com   -> 192.168.10.135
```

Byparr and Caddy are intentional exceptions for container-level public DNS. They use:

```text
1.1.1.1
8.8.8.8
```

This prevents browser/ACME functionality from depending on Docker01's own AdGuard instance. On December 20, 2026, Caddy certificate renewal had failed because Docker's embedded resolver had no usable external upstream while the host resolver pointed back to `192.168.10.135`. Adding explicit DNS to Caddy restored ACME resolution and renewal immediately.

## Caddy

Caddy runs from Compose in `/srv/docker/docker-compose.yml` with a local Compose override in `/srv/docker/docker-compose.override.yml` for explicit DNS:

```yaml
services:
  caddy:
    dns:
      - 1.1.1.1
      - 8.8.8.8
```

Base service:

```text
container: caddy
image:     caddy:latest
ports:     80/tcp, 443/tcp
config:    /srv/docker/caddy/Caddyfile -> /etc/caddy/Caddyfile
```

Caddy is launched with `admin off`, so configuration reloads use:

```bash
sudo docker kill --signal=USR1 caddy
```

Do not use `caddy reload` unless the admin endpoint is intentionally re-enabled.

### Public certificate renewal checkpoint

On December 20, 2026, `mediahubdaniel.duckdns.org` was serving an expired Let's Encrypt certificate that had expired December 8, 2026. Jellyfin itself remained healthy and both local HTTP and public HTTPS with certificate verification disabled returned HTTP 302.

Root cause: Caddy could not resolve Let's Encrypt ACME hosts through Docker's embedded DNS. After adding explicit public DNS only to the Caddy service and recreating Caddy, the production Let's Encrypt TLS-ALPN-01 challenge succeeded and the certificate renewed successfully.

Verified replacement certificate:

```text
subject: CN=mediahubdaniel.duckdns.org
issuer:  Let's Encrypt YE2
notBefore: Dec 20 07:48:30 2026 GMT
notAfter:  Mar 20 07:48:29 2027 GMT
```

Public Jellyfin then returned HTTP 302 with normal certificate validation.

### Private gate

Every private R515 hostname imports:

```caddyfile
(private_only) {
    @denied not remote_ip private_ranges
    abort @denied
}
```

The public Jellyfin hostname does not import this matcher.

### Important Caddy bind-mount note

The Caddyfile is a **single-file bind mount**. Avoid edits that replace the host file inode (for example `sed -i` or replacing it with `mv`) while the container is running, because the container can remain bound to the old inode.

Safe pattern:

1. build/validate a candidate file separately;
2. overwrite the live file contents in-place with `tee`;
3. validate from inside Caddy;
4. reload with `SIGUSR1`.

A stale inode issue was repaired by recreating only the Caddy Compose service. The host and container Caddyfile SHA-256 hashes were confirmed identical afterward.

## Private service URLs

| Service | Preferred URL | Direct fallback |
| --- | --- | --- |
| Quick Links | `https://links.r515.allenfamhouse.com` | `http://192.168.10.135:8070` |
| Homarr | `https://homarr.r515.allenfamhouse.com` | `http://192.168.10.135:7575` |
| Homarr legacy/base | `https://r515.allenfamhouse.com` | `http://192.168.10.135:7575` |
| Seerr | `https://seerr.r515.allenfamhouse.com` | `http://192.168.10.135:5055` |
| Radarr | `https://radarr.r515.allenfamhouse.com` | `http://192.168.10.135:7878` |
| Sonarr | `https://sonarr.r515.allenfamhouse.com` | `http://192.168.10.135:8989` |
| qBittorrent | `https://qbittorrent.r515.allenfamhouse.com` | `http://192.168.10.135:8080` |
| Uptime Kuma | `https://uptime.r515.allenfamhouse.com` | `http://192.168.10.135:3001` |
| Prowlarr | `https://prowlarr.r515.allenfamhouse.com` | `http://192.168.10.135:9696` |
| Portainer | `https://portainer.r515.allenfamhouse.com` | `https://192.168.10.135:9443` |
| AdGuard | `https://adguard.r515.allenfamhouse.com` | `http://192.168.10.135:3002` |
| Proxmox | `https://proxmox.r515.allenfamhouse.com` | `https://192.168.10.50:8006` |
| Home Assistant | `https://ha.r515.allenfamhouse.com` | `http://192.168.10.127:8123` |
| Jellyfin internal | `https://jellyfin.r515.allenfamhouse.com` | `http://192.168.10.135:8096` |

Public Jellyfin remains:

```text
https://mediahubdaniel.duckdns.org
```

## Verification checkpoint

December 2026 current health:

```text
Jellyfin          healthy; public HTTPS restored after Caddy DNS/ACME repair
Caddy             running; explicit public DNS for certificate renewal
Gluetun           healthy
qBittorrent       running behind Gluetun
Byparr            functional /health; metrics report healthy
Scrutiny web      healthy
Scrutiny InfluxDB healthy
Grafana           running
Homarr            running
Seerr             running
R515 metrics      collector_success=1
Storage metric    mounted=1
systemd failures  none at final root-disk checkpoint
```

## Docker VM

Current `docker01` VM configuration:

- VMID: `100`
- name: `Docker01`
- 4 vCPU
- 8192 MB RAM
- CPU type: `x86-64-v2-AES`
- 100 GB system disk on `local-lvm`
- 2700 GB QCOW2 bulk disk on Proxmox `bulk` storage
- VirtIO network on `vmbr0`
- NVIDIA Quadro P400 passed through as `hostpci0`
- QEMU guest agent enabled
- autostart enabled
- guest root filesystem: `/dev/sda1`, ext4, expanded online to ~99 GiB usable
- permanent guest swap: 4 GiB `/swapfile` (replaced the former swap partition)
- December 1 post-remediation root usage: about 48 GiB used / 46 GiB available (~51–52%)

The bulk-data path is:

```text
/dev/sdb1 (3 TB SAS HDD, ext4)
  -> Proxmox /mnt/pve/bulk
  -> Proxmox storage "bulk"
  -> bulk:100/vm-100-disk-0.qcow2 (2700 GB)
  -> docker01 scsi1
  -> Debian /mnt/storage
```

This distinction matters for recovery and migration: the bulk filesystem is a large virtual disk image stored on the host-side ext4 filesystem, not a direct physical-disk passthrough.

## Docker services

Known active services include:

- `jellyfin`
- `caddy`
- `portainer`
- `uptime-kuma`
- `gluetun`
- `qbittorrent`
- `prowlarr`
- `byparr`
- `radarr`
- `sonarr`
- `seerr`
- `smsbot`
- `adguardhome`
- `homarr`
- `quicklinks`

Quick Links is currently a standalone `nginx:alpine` container rather than a Compose-managed service.

### Docker log hardening

Docker daemon configuration now defines the future default:

```json
"log-driver": "local",
"log-opts": {
  "max-size": "20m",
  "max-file": "5",
  "compress": "true"
}
```

The daemon itself has not been restarted solely to apply this default globally. Existing containers retain their creation-time logging driver until recreated.

Persistent Compose overrides already place the highest-volume containers on the `local` driver with the same limits:

- `scrutiny-influxdb`
- `scrutiny-web`
- `homarr`
- `seerr`
- `grafana`

Those containers were recreated successfully and their old multi-hundred-megabyte / gigabyte JSON logs were removed.

## Power-outage / reboot recovery

Two enabled systemd oneshot services protect the Docker stack from boot-order failures:

```text
r515-postboot-recovery.service
r515-byparr-recovery.service
```

Scripts:

```text
/usr/local/sbin/r515-postboot-recovery.sh
/usr/local/sbin/r515-byparr-recovery.sh
```

The main post-boot service waits for `/mnt/storage`, verifies it is writable, recreates storage-dependent containers against the real mount, waits for Gluetun, and recreates qBittorrent only after storage and VPN readiness.

The Byparr/Prowlarr v5 service runs afterward. It uses the real `/health` endpoint, recreates Byparr at most once per boot if needed, and restarts Prowlarr only after Byparr is functionally healthy.

Expected successful state for both units:

```text
active (exited)
status=0/SUCCESS
```

See [`power-outage-recovery.md`](power-outage-recovery.md) for the detailed failure history, validation results, and recovery commands.

## qBittorrent / VPN

qBittorrent uses Gluetun's network namespace:

```text
qBittorrent -> Gluetun -> Mullvad WireGuard -> Internet
```

The Caddy clean hostname proxies to:

```text
gluetun:8080
```

Downloads are bind-mounted from:

```text
/mnt/storage/downloads -> /downloads
```

Keep qBittorrent bound to the VPN interface and treat it as offline if Gluetun becomes unhealthy.

Do not commit Mullvad keys or `/srv/docker/.env` secret values.

## Byparr / Prowlarr

Byparr endpoint:

```text
http://192.168.10.135:8191
```

Current Compose DNS for Byparr:

```yaml
dns:
  - 1.1.1.1
  - 8.8.8.8
```

Functional health check:

```bash
curl -i --max-time 15 http://127.0.0.1:8191/health
```

Do not use `/docs` alone as proof that Byparr is healthy.

## Quick Links

Quick Links content:

```text
/srv/docker/quicklinks/index.html
```

Container:

```text
name: quicklinks
image: nginx:alpine
host port: 8070
container port: 80
mount: /srv/docker/quicklinks -> /usr/share/nginx/html:ro
```

## Home Assistant

HAOS VM:

```text
VMID: 101
name: haos
IP:   192.168.10.127
```

Caddy route:

```text
https://ha.r515.allenfamhouse.com
```

Working reverse-proxy configuration in `/config/configuration.yaml`:

```yaml
http:
  use_x_forwarded_for: true
  trusted_proxies:
    - 192.168.10.135
```

## Storage

The physical 3 TB SAS disk is mounted on Proxmox as:

```text
/mnt/pve/bulk
```

Proxmox defines that mount as directory storage named `bulk`. `docker01` receives a 2700 GB QCOW2 virtual disk from that storage as `scsi1`.

Inside `docker01`, the main application/data filesystem is mounted at:

```text
/mnt/storage
```

Known folders include:

```text
/mnt/storage/media
/mnt/storage/media/movies
/mnt/storage/media/tv
/mnt/storage/media/music
/mnt/storage/photos
/mnt/storage/backups
/mnt/storage/downloads
/mnt/storage/shared
/mnt/storage/jellyfin-cache
```

On October 30, 2026, an ~8 GiB `Baby Driver` MKV that had been stored under the Docker01 root filesystem at `/mnt/media-systemdrive/movies` was copied to `/mnt/storage/media/movies`, verified, and the root-filesystem duplicate was removed.

### Jellyfin cache relocation

In December 2026, Jellyfin's root-backed cache grew to ~22 GiB due to stale transcode segments, contributing to a >90% root filesystem alert.

The Jellyfin cache mount was changed from:

```text
/srv/docker/jellyfin/cache -> /cache
```

to:

```text
/mnt/storage/jellyfin-cache -> /cache
```

Jellyfin was recreated and verified healthy before stale root-disk transcodes were removed. Root usage fell from roughly 78% to roughly 54%, and later to ~51–52% after Docker log cleanup.

## Samba

Windows share:

```text
\\192.168.10.135\media
```

Share points to `/mnt/storage`.

## NVIDIA / Jellyfin transcoding

- NVIDIA Quadro P400 is passed through from Proxmox to `docker01`.
- NVIDIA drivers and Container Toolkit work in Debian.
- Jellyfin uses the NVIDIA runtime.
- Hardware transcoding was confirmed with Jellyfin ffmpeg appearing in `nvidia-smi` during a forced transcode.

## Backups

Backups are stored under:

```text
/mnt/storage/backups
```

The nightly R515 config backup runs at 03:30 America/Denver and is validated by `/usr/local/sbin/r515-config-backup-runner.sh`.

The backup script now excludes regenerable/live runtime data including:

- Jellyfin cache/transcodes;
- Prometheus TSDB data;
- AdGuard query-history files;
- Uptime Kuma runtime socket directory;
- qBittorrent IPC sockets;
- the old Jellyfin backup tarball.

December 1 validation checkpoint:

- previous failed archive: ~33.4 GB and ~51 minutes;
- hardened test archive: ~201 MB and ~5 minutes;
- gzip and tar integrity checks passed;
- service exited `0/SUCCESS`;
- a Grafana live-file change warning was accepted by the validating runner after archive integrity checks.

A Windows pull workflow also copies server backups off the R515.

## Media notifications

Status: **installed and tested**.

A separate hosted ntfy topic named **R515 Media** is used so routine media events do not bury infrastructure alerts. The underlying random topic string is treated as a secret and is stored locally.

Infrastructure Alertmanager notifications pass through the local `notification-bridge` formatter on Docker01 before publishing to the existing R515 Alerts ntfy topic.

Healthchecks.io remains external and independent of Docker01. Scrutiny SMART notifications are also enabled on the R515 Alerts topic.

## Safety

- Never commit passwords, API keys, DuckDNS tokens, Mullvad keys, webhook tokens, or private keys.
- Keep private R515 service hostnames LAN/UniFi Teleport only.
- Keep the Caddy `private_only` gate on all private `r515` sites.
- Keep qBittorrent behind Gluetun/Mullvad.
- Keep Byparr port `8191` private/LAN-only.
- Keep explicit public DNS on Caddy and Byparr so they do not depend on Docker01's local AdGuard resolver for ACME/browser access.
- Keep a DNS rollback plan for AdGuard.
