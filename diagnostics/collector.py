#!/usr/bin/env python3
"""R515 read-only diagnostic snapshot collector.

Runs as root from systemd timers because it needs to *read* Docker/systemd state.
It writes sanitized JSON snapshots for the unprivileged API process. It accepts
no network input and has no remediation/action mode.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

STATE_DIR = Path(os.environ.get("R515_DIAG_STATE", "/var/lib/r515-diagnostics"))
SCHEMA_VERSION = 1

DOCKER_LOG_ALLOWLIST = [
    "caddy", "jellyfin", "docker-byparr-1", "byparr", "gluetun",
    "prometheus", "alertmanager", "grafana", "scrutiny-web", "scrutiny-influxdb",
]
SYSTEMD_ALLOWLIST = [
    "docker.service",
    "r515-config-backup.service",
    "r515-custom-metrics.service",
    "r515-postboot-recovery.service",
    "r515-byparr-recovery.service",
    "r515-external-heartbeat.service",
    "r515-mullvad-expiry-check.service",
]

REDACTIONS = [
    (re.compile(r"(?i)(authorization\\s*[:=]\\s*(?:bearer|basic)?\\s*)\\S+"), r"\\1[REDACTED]"),
    (re.compile(r"(?i)\\b(api[_-]?key|token|secret|password|passwd|cookie|set-cookie)\\b(\\s*[:=]\\s*|\\s+)([^,;\\s]+)"), r"\\1\\2[REDACTED]"),
    (re.compile(r"(?i)(https?://)[^/\\s:@]+:[^/\\s@]+@"), r"\\1[REDACTED]@"),
    (re.compile(r"(?i)(access_token|auth_token|refresh_token|client_secret)=([^&\\s]+)"), r"\\1=[REDACTED]"),
]

def iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()

def redact(value: object, limit: int = 20000) -> str:
    text = "" if value is None else str(value)
    text = text.replace("\x00", "")
    for pattern, repl in REDACTIONS:
        text = pattern.sub(repl, text)
    if len(text) > limit:
        text = "[TRUNCATED]\n" + text[-limit:]
    return text

def run(argv: list[str], timeout: int = 12) -> dict:
    try:
        p = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout, check=False,
            env={**os.environ, "LC_ALL": "C", "LANG": "C"},
        )
        return {"ok": p.returncode == 0, "rc": p.returncode,
                "stdout": redact(p.stdout.strip()), "stderr": redact(p.stderr.strip())}
    except subprocess.TimeoutExpired:
        return {"ok": False, "rc": None, "stdout": "", "stderr": f"timeout after {timeout}s"}
    except Exception as exc:
        return {"ok": False, "rc": None, "stdout": "", "stderr": redact(repr(exc))}

def atomic_write(name: str, payload: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    target = STATE_DIR / name
    fd, tmp = tempfile.mkstemp(prefix=f".{name}.", dir=str(STATE_DIR))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o640)
        try:
            shutil.chown(tmp, user="root", group="r515diag")
        except Exception:
            pass
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def filesystem(path: str) -> dict:
    try:
        s = os.statvfs(path)
        total = s.f_blocks * s.f_frsize
        free = s.f_bavail * s.f_frsize
        used = total - free
        return {
            "path": path, "total_bytes": total, "used_bytes": used, "free_bytes": free,
            "used_percent": round((used / total * 100) if total else 0, 2),
            "inodes_total": s.f_files, "inodes_free": s.f_favail,
        }
    except Exception as exc:
        return {"path": path, "error": redact(repr(exc))}

def meminfo() -> dict:
    out = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if ":" not in line:
                continue
            key, raw = line.split(":", 1)
            fields = raw.strip().split()
            if not fields:
                continue
            value = int(fields[0])
            if len(fields) > 1 and fields[1].lower() == "kb":
                value *= 1024
            out[key] = value
    except Exception as exc:
        out["error"] = redact(repr(exc))
    return out

def http_check(name: str, url: str, timeout: int = 6) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "r515-diagnostics/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return {"name": name, "url": url, "ok": True,
                    "status": response.status, "final_url": response.geturl()}
    except urllib.error.HTTPError as exc:
        return {"name": name, "url": url, "ok": 200 <= exc.code < 500,
                "status": exc.code, "error": redact(str(exc))}
    except Exception as exc:
        return {"name": name, "url": url, "ok": False, "status": None,
                "error": redact(repr(exc))}

def certificate(host: str) -> dict:
    cmd = (
        f"echo | timeout 8 openssl s_client -connect {host}:443 -servername {host} "
        "2>/dev/null | openssl x509 -noout -subject -issuer -serial -dates -fingerprint -sha256"
    )
    result = run(["bash", "-lc", cmd], timeout=12)
    parsed = {"host": host, "ok": result["ok"], "raw": result["stdout"]}
    if not result["ok"]:
        parsed["error"] = result["stderr"]
        return parsed
    for line in result["stdout"].splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        parsed[key.strip().lower().replace(" ", "_")] = value.strip()
    not_after = parsed.get("notafter")
    if not_after:
        expiry = run(["date", "-d", not_after, "+%s"], timeout=3)
        if expiry["ok"] and expiry["stdout"].isdigit():
            seconds = int(expiry["stdout"]) - int(dt.datetime.now(dt.timezone.utc).timestamp())
            parsed["days_remaining"] = round(seconds / 86400, 2)
    return parsed

def docker_inventory() -> dict:
    names = run(["docker", "ps", "-a", "--format", "{{.Names}}"], timeout=12)
    if not names["ok"]:
        return {"ok": False, "error": names["stderr"], "containers": []}
    rows = []
    fmt = (
        '{{.Name}}|{{.Config.Image}}|{{.State.Status}}|'
        '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|'
        '{{.RestartCount}}|{{.HostConfig.LogConfig.Type}}|'
        '{{index .Config.Labels "com.docker.compose.project"}}|'
        '{{index .Config.Labels "com.docker.compose.service"}}|'
        '{{range .Mounts}}{{.Source}}=>{{.Destination}}({{.RW}}),{{end}}|'
        '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}={{$v.IPAddress}},{{end}}'
    )
    for name in [x for x in names["stdout"].splitlines() if x]:
        r = run(["docker", "inspect", name, "--format", fmt], timeout=8)
        if not r["ok"]:
            rows.append({"name": name, "error": r["stderr"]})
            continue
        parts = r["stdout"].split("|", 9) + [""] * 10
        rows.append({
            "name": parts[0].lstrip("/"), "image": parts[1], "status": parts[2],
            "health": parts[3], "restart_count": parts[4], "log_driver": parts[5],
            "compose_project": parts[6] or None, "compose_service": parts[7] or None,
            "mounts": [x for x in parts[8].split(",") if x],
            "networks": [x for x in parts[9].split(",") if x],
        })
    return {"ok": True, "containers": rows}

def docker_logs() -> dict:
    names = run(["docker", "ps", "-a", "--format", "{{.Names}}"], timeout=10)
    existing = set(names["stdout"].splitlines()) if names["ok"] else set()
    logs = {}
    for name in DOCKER_LOG_ALLOWLIST:
        if name not in existing:
            continue
        r = run(["docker", "logs", "--since", "20m", "--tail", "100", name], timeout=10)
        logs[name] = redact("\n".join(x for x in (r["stdout"], r["stderr"]) if x), 16000)
    return logs

def systemd_state() -> dict:
    units = {}
    for unit in SYSTEMD_ALLOWLIST:
        r = run(["systemctl", "show", unit,
                 "--property=Id,LoadState,ActiveState,SubState,Result,ExecMainStatus,NRestarts,ActiveEnterTimestamp"], 5)
        values = {}
        for line in r["stdout"].splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                values[k] = v
        units[unit] = values or {"error": r["stderr"] or "not found"}
    failed = run(["systemctl", "--failed", "--no-legend", "--plain"], 6)
    return {"units": units, "failed_units_text": failed["stdout"],
            "failed_count": len([x for x in failed["stdout"].splitlines() if x]) if failed["ok"] else None}

def systemd_logs() -> dict:
    logs = {}
    for unit in SYSTEMD_ALLOWLIST:
        r = run(["journalctl", "-u", unit, "--since", "-20 min", "-n", "80",
                 "--no-pager", "-o", "short-iso"], 8)
        if r["stdout"]:
            logs[unit] = redact(r["stdout"], 14000)
    return logs

def prometheus(path: str) -> dict:
    try:
        req = urllib.request.Request("http://192.168.10.135:9090" + path,
                                     headers={"User-Agent": "r515-diagnostics/1"})
        with urllib.request.urlopen(req, timeout=6) as response:
            return json.load(response)
    except Exception as exc:
        return {"status": "error", "error": redact(repr(exc))}

def prometheus_summary() -> dict:
    raw_alerts = prometheus("/api/v1/alerts")
    raw_targets = prometheus("/api/v1/targets?state=active")
    alerts = []
    if raw_alerts.get("status") == "success":
        for item in raw_alerts.get("data", {}).get("alerts", []):
            alerts.append({"state": item.get("state"), "activeAt": item.get("activeAt"),
                           "labels": item.get("labels", {}), "annotations": item.get("annotations", {})})
    targets = []
    if raw_targets.get("status") == "success":
        for item in raw_targets.get("data", {}).get("activeTargets", []):
            targets.append({"scrapePool": item.get("scrapePool"), "health": item.get("health"),
                            "lastError": redact(item.get("lastError", "")),
                            "lastScrape": item.get("lastScrape"), "labels": item.get("labels", {})})
    return {"alerts": alerts, "targets": targets,
            "alerts_error": raw_alerts.get("error"), "targets_error": raw_targets.get("error")}

def network_state() -> dict:
    resolv = ""
    try:
        resolv = Path("/etc/resolv.conf").read_text()
    except Exception:
        pass
    return {
        "addresses": run(["ip", "-brief", "address"], 5),
        "routes": run(["ip", "route"], 5),
        "listeners": run(["ss", "-ltnH"], 5),
        "resolv_conf": redact(resolv),
        "acme_dns": run(["getent", "ahosts", "acme-v02.api.letsencrypt.org"], 5),
    }

def snapshot() -> dict:
    mem = meminfo()
    try:
        uptime = float(Path("/proc/uptime").read_text().split()[0])
    except Exception:
        uptime = None
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except Exception:
        load = None
    checks = [
        http_check("jellyfin_local", "http://127.0.0.1:8096/"),
        http_check("jellyfin_public", "https://mediahubdaniel.duckdns.org/"),
        http_check("prometheus", "http://192.168.10.135:9090/-/ready"),
        http_check("grafana", "http://127.0.0.1:3003/api/health"),
        http_check("uptime_kuma", "http://127.0.0.1:3001/"),
        http_check("adguard", "http://127.0.0.1:3002/"),
        http_check("byparr", "http://127.0.0.1:8191/health"),
    ]
    return {
        "schema_version": SCHEMA_VERSION, "generated_at": iso_now(),
        "mode": "read-only diagnostic snapshot",
        "host": {"hostname": socket.gethostname(), "uptime_seconds": uptime, "load_1_5_15": load,
                 "memory_bytes": {"total": mem.get("MemTotal"), "available": mem.get("MemAvailable"),
                                  "swap_total": mem.get("SwapTotal"), "swap_free": mem.get("SwapFree")}},
        "filesystems": [filesystem("/"), filesystem("/mnt/storage")],
        "network": network_state(),
        "docker": {"inventory": docker_inventory(), "disk_usage": run(["docker", "system", "df"], 20)},
        "systemd": systemd_state(),
        "checks": checks,
        "certificate": certificate("mediahubdaniel.duckdns.org"),
        "prometheus": prometheus_summary(),
        "recent_logs": {"docker": docker_logs(), "systemd": systemd_logs()},
        "privacy": {
            "secrets": "Docker environment variables, env files, auth files and unrestricted config dumps are intentionally excluded",
            "logs": "best-effort redaction is applied; diagnostic logs may still contain IPs, hostnames, usernames or media titles",
        },
    }

def du_children(path: str, depth: int, timeout: int = 90) -> dict:
    r = run(["du", "-x", "-B1", f"--max-depth={depth}", path], timeout)
    rows = []
    for line in r["stdout"].splitlines():
        try:
            size, p = line.split(None, 1)
            rows.append({"path": p, "bytes": int(size)})
        except Exception:
            continue
    rows.sort(key=lambda x: x["bytes"], reverse=True)
    return {"ok": r["ok"], "error": r["stderr"] or None, "entries": rows[:80]}

def large_root_files() -> list:
    rows = []
    for root in ("/srv/docker", "/var/lib/docker/containers", "/var/lib/containerd"):
        if not os.path.exists(root):
            continue
        r = run(["find", root, "-xdev", "-type", "f", "-size", "+100M", "-printf", "%s\\t%p\\n"], 120)
        for line in r["stdout"].splitlines():
            try:
                size, path = line.split("\t", 1)
                rows.append({"path": path, "bytes": int(size)})
            except Exception:
                continue
    rows.sort(key=lambda x: x["bytes"], reverse=True)
    return rows[:60]

def backups() -> list:
    root = Path("/mnt/storage/backups")
    if not root.exists():
        return []
    rows = []
    try:
        for path in root.rglob("*"):
            if path.is_file():
                st = path.stat()
                rows.append({"path": str(path), "bytes": st.st_size,
                             "mtime": dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc).isoformat()})
    except Exception as exc:
        return [{"error": redact(repr(exc))}]
    rows.sort(key=lambda x: x.get("mtime", ""), reverse=True)
    return rows[:50]

def caddy_dns() -> dict:
    resolv = run(["docker", "exec", "caddy", "cat", "/etc/resolv.conf"], 5)
    probe = run(["docker", "exec", "caddy", "wget", "-qO-", "--timeout=8",
                 "https://acme-v02.api.letsencrypt.org/directory"], 12)
    return {"resolv_conf": resolv["stdout"], "acme_https_ok": probe["ok"],
            "error": probe["stderr"] if not probe["ok"] else None}

def deep_snapshot() -> dict:
    return {
        "schema_version": SCHEMA_VERSION, "generated_at": iso_now(),
        "mode": "read-only deep diagnostic snapshot",
        "filesystems": [filesystem("/"), filesystem("/mnt/storage")],
        "directory_sizes": {
            "srv_docker": du_children("/srv/docker", 2),
            "var_lib_docker": du_children("/var/lib/docker", 1),
            "var_lib_containerd": du_children("/var/lib/containerd", 2),
        },
        "large_root_files": large_root_files(),
        "recent_backups": backups(),
        "caddy_dns": caddy_dns(),
    }

def main() -> None:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--snapshot", action="store_true")
    group.add_argument("--deep", action="store_true")
    args = parser.parse_args()
    if args.snapshot:
        atomic_write("snapshot.json", snapshot())
    else:
        atomic_write("deep.json", deep_snapshot())

if __name__ == "__main__":
    main()
