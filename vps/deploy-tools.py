#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
deploy-tools.py (a.k.a. inventory) - Docker/Caddy inventory, drift detector, migrator.

One-file, stdlib-only (plus external `docker`, `docker compose`, `cp`).
Runs from anywhere. Never relies on sibling files. Every failure prints one
detailed problem card: what was tried, the command/cwd/exit/stderr, the
classified cause, and the exact fix. Network changes inspect first and never
create what already exists.

Optional: `deploy-tools-tui.py` (Textual) uses this core; config/audit are
additive and never required. See deploy-tools-spec.md and TUI.md.

Subcommands:
  list          Inventory every app found (multiple views)
  doctor        Drift report with fix suggestions
  fix           Interactive/--fix-all migration loop (volumes, networks, paths, renames)
  move          Move/rename an app to the standard layout
  export        Bundle one app (compose + data + caddy) into a single .tar.gz
  import        Import a bundle on another VPS in the standard layout; optionally
                re-point the app's domains through Cloudflare DNS
  migrate-vol   Migrate ANY named volume -> bind mount (DB, redis, object store, generic)
  migrate-db    Alias of migrate-vol that also runs a DB health probe
  unmigrate     Roll back a migrate-vol (restore compose, use the kept volume)
  prune         Delete volumes that migrate-vol replaced AND verified
  rename        Rename a service/container (+ rewrite caddy)
  add-network   Ensure external caddy_net (inspect -> reuse/create -> edit)
  search        Manual discovery roots
  help          Plain-language guide (what each command is for)

See deploy-tools-spec.md for the full design. Author: generated per user spec.
"""

import argparse
import copy
import difflib
import hashlib
import ipaddress
import json
import os
import posixpath
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# =============================================================================
# CONFIG  (edit here; env or CLI override most)
# =============================================================================

SERVICES_DIRS = [
    "/opt/docker",
    "/opt/deploy",
    "/home/*/deploy",
    "/root/docker",
    "/srv",
]

DATA_DIRS = [
    "/opt/dockdata",
    "/opt/deploy",
    "/home/*/deploy/data",
]

DEFAULT_NET = os.environ.get("INVENTORY_NET", "caddy_net")

COMPOSE_NAMES = [
    "compose.yml", "compose.yaml",
    "docker-compose.yml", "docker-compose.yaml",
]

DOCK_DATA_ENV = "DOCK_DATA"
STD_SERVICE_ROOT = "/opt/docker"
STD_DATA_ROOT = "/opt/dockdata"

CADDY_ROOT_DEFAULT = "/opt/dockdata/caddy"
CADDY_SITES_SUBDIRS = ["sites-enabled", "sites"]
CADDYFILE_NAMES = ["Caddyfile"]

# migrate-vol ledger: resumable, auditable, and what `prune` trusts
LEDGER_PATH = os.environ.get("INVENTORY_LEDGER",
                             os.path.expanduser("~/.inventory/migrations.json"))
LOW_DISK_PCT = 15
PRUNE_MIN_AGE_DAYS = 7

# ---- user-experience / speed defaults (all overridable in config) -----------
# TUI console split: percentage of the terminal height for the log/output pane.
LOG_HEIGHT_DEFAULT = 50
# Extra directories scanned for exported bundles (besides the cwd).
BUNDLE_SEARCH_DIRS = [
    "/opt/docker/backup",
    "~/bundles",
    "~/backup",
]
# Normalized-compose cache: makes repeated inventory passes (TUI refreshes,
# fix loops, one-shot CLI calls) skip `docker compose config` for unchanged
# apps. Keyed on the compose file + .env + compose version; safe by default.
CACHE_ENABLED = os.environ.get("INVENTORY_NO_CACHE", "") not in ("1", "true", "yes")
CACHE_ROOT = os.environ.get(
    "INVENTORY_CACHE_DIR",
    os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
                 "deploy-tools"))
COMPOSE_CACHE_DIR = os.path.join(CACHE_ROOT, "compose")
COMPOSE_CACHE_VERSION = 1

# A bind mount is only "app data" if it is writable and its host side is a
# real directory. This keeps /var/run/docker.sock, TLS certs, config dirs and
# other runtime plumbing out of `fix`/`move`/`export`.
SPECIAL_BIND_PREFIXES = (
    "/etc/", "/dev/", "/proc/", "/sys/", "/boot/", "/usr/", "/bin/", "/sbin/",
    "/lib/", "/lib32/", "/lib64/", "/run/", "/var/run/",
    "/var/lib/docker", "/var/lib/containerd",
)
SPECIAL_BIND_SUFFIXES = (".sock",)

# Daemon-wide log defaults: where to look for the effective default driver
# and rotation options. INVENTORY_DAEMON_CONFIG overrides.
DAEMON_CONFIG_CANDIDATES = [
    "/etc/docker/daemon.json",
    "~/.config/docker/daemon.json",
]
ROTATING_LOG_DRIVERS = ("local", "journald", "syslog", "fluentd", "gelf", "awslogs")

# Bundle inside the export tarball. Deliberately tool-specific: a generic
# `manifest.json` is a common filename and this tool must never squat on a
# name an app might already use. The file lives at the tarball root only; it
# is never written into the service directory.
BUNDLE_MANIFEST = "deploy-tools.bundle.json"
BUNDLE_MANIFEST_LEGACY = "manifest.json"

# Alpine is used as a throwaway copy/verify shell. Pinned so a moving
# `latest` cannot change behavior between runs; override if you mirror it.
ALPINE_IMAGE = os.environ.get("INVENTORY_ALPINE_IMAGE", "alpine:3.20")

# Program name used in every copy-pasteable hint. A symlink or `python3
# deploy-tools.py` should produce hints that actually work on this host.
PROG = os.path.basename(sys.argv[0]) or "deploy-tools.py"

# ---- optional config / audit / TUI defaults (additive) -----------------------
# Precedence: CLI > env > config file > these defaults.
DEFAULT_SERVICES_DIRS = list(SERVICES_DIRS)
DEFAULT_DATA_DIRS = list(DATA_DIRS)
DEFAULT_STD_DATA_ROOT = STD_DATA_ROOT
DEFAULT_CADDY_ROOT = CADDY_ROOT_DEFAULT

CONFIG_PATH = os.environ.get(
    "INVENTORY_CONFIG",
    os.path.join(os.environ.get("XDG_CONFIG_HOME",
                                os.path.expanduser("~/.config")),
                 "deploy-tools", "config.json"))
AUDIT_PATH = os.environ.get(
    "INVENTORY_AUDIT_LOG",
    os.path.join(os.environ.get("XDG_STATE_HOME",
                                os.path.expanduser("~/.local/state")),
                 "deploy-tools", "audit.jsonl"))
COMMAND_TIMEOUT = 900
LOG_LINES = 5000
TUI_THEME = "textual-dark"
DRY_RUN_DEFAULT = True
AUDIT_ENABLED = os.environ.get("INVENTORY_AUDIT", "1") not in ("0", "false", "no")
AUDIT_MAX_BYTES = 1024 * 1024
AUDIT_KEEP = 5

CONFIG_DEFAULTS: Dict[str, Any] = {
    "caddy_root": None,
    "services_dirs": [],
    "data_root": DEFAULT_STD_DATA_ROOT,
    "command_timeout": 900,
    "log_lines": 5000,
    "log_height": LOG_HEIGHT_DEFAULT,
    "bundle_dirs": [],
    "compose_cache": True,
    "theme": "textual-dark",
    "dry_run_default": True,
    "audit_log": True,
}

CONFIG_KEYS = set(CONFIG_DEFAULTS)

# Applied from config (kept as globals so the TUI and core agree).
LOG_HEIGHT = LOG_HEIGHT_DEFAULT
BUNDLE_DIRS: List[str] = []
COMPOSE_CACHE_ENABLED = CACHE_ENABLED

APP_TYPES = ["fe", "be", "db", "cache", "worker", "mq", "api", "web", "mobile"]
ENV_TOKENS = ["dev", "prod", "staging"]
# Docker-internal networks are never a "reuse" answer for an app.
BUILTIN_NETS = {"bridge", "host", "none"}

# UID/GID used by common DB images (fallback if image introspection fails)
DB_UID_GID = {
    "postgres": (999, 999), "postgis": (999, 999), "timescale": (999, 999),
    "pgvector": (999, 999), "mysql": (999, 999), "mariadb": (999, 999),
    "mongo": (999, 999), "mongodb": (999, 999),
}

# DB engines -> container data dir (default; overridable per container)
DB_ENGINE_PATHS = {
    "postgres": "/var/lib/postgresql/data",
    "mysql": "/var/lib/mysql",
    "mariadb": "/var/lib/mysql",
    "mongo": "/data/db",
}

# SQLite file globs (searched inside mounts)
SQLITE_GLOBS = ["*.sqlite3", "*.sqlite", "*.db", "db.sqlite3"]

# Search bounds
FIND_TIMEOUT_SEC = 45
MAX_DEPTH = 6

# =============================================================================
# UTIL
# =============================================================================

class C:
    R = "\033[0m"; B = "\033[1m"; DIM = "\033[2m"
    RED = "\033[31m"; GRN = "\033[32m"; YEL = "\033[33m"; BLU = "\033[34m"
    MAG = "\033[35m"; CYN = "\033[36m"
    @classmethod
    def off(cls):
        for k in list(vars(cls)):
            if k.startswith("_") or k == "off":
                continue
            setattr(cls, k, "")

def eprint(*a, **kw):
    print(*a, file=sys.stderr, **kw)


# =============================================================================
# DIAGNOSTICS  (one card for every failure: what / where / why / fix)
# =============================================================================

class ToolError(RuntimeError):
    """A failure with a human card attached. main() renders it, not a traceback."""

    def __init__(self, title: str, fields: List[Tuple[str, str]] = None,
                 cause: str = "", fixes: List[str] = None,
                 notes: List[str] = None, exit_code: int = 1):
        super().__init__(title)
        self.title = title
        self.fields = list(fields or [])
        self.cause = cause
        self.fixes = list(fixes or [])
        self.notes = list(notes or [])
        self.exit_code = exit_code


def problem_lines(title: str, fields=(), cause: str = "", fixes=(),
                  notes=()) -> List[str]:
    pairs = [(str(k), str(v)) for k, v in fields]
    width = max([len(k) for k, _ in pairs] + [5])
    lines = [f"✘ {title}"]

    def emit(key: str, value: str):
        raw = str(value).splitlines() or [""]
        if key:
            lines.append(f"  {key:<{width}} : {raw[0]}")
        else:
            lines.append(f"  {'':<{width}}   {raw[0]}")
        for ln in raw[1:]:
            lines.append(f"  {'':<{width}}   {ln}")

    for k, v in pairs:
        emit(k, v)
    if cause:
        emit("cause", cause)
    for i, f in enumerate(fixes):
        emit("fix" if i == 0 else "or", f)
    for n in notes:
        emit("note", n)
    return lines


def problem_text(title: str, fields=(), cause: str = "", fixes=(),
                 notes=()) -> str:
    """The standard card as plain text (the TUI and logs reuse this)."""
    return "\n".join(problem_lines(title, fields, cause, fixes, notes))


def report_problem(title: str, fields=(), cause: str = "", fixes=(),
                   notes=(), exit_code: int = 1) -> int:
    """Print the standard problem card. Returns exit_code for convenience."""
    lines = problem_lines(title, fields, cause, fixes, notes)
    if lines:
        eprint(f"{C.RED}{lines[0]}{C.R}")
        for ln in lines[1:]:
            eprint(ln)
    return exit_code


def report_warning(title: str, fields=(), cause: str = "", fixes=(),
                   notes=()) -> int:
    """Non-fatal warning with the same evidence shape as a problem card."""
    lines = problem_lines(title, fields, cause, fixes, notes)
    if lines:
        eprint(f"{C.YEL}⚠ {title}{C.R}")
        for ln in lines[1:]:
            eprint(ln)
    return 0


def redact_secrets(s: str) -> str:
    """Never print a PAT or a user:pass URL in a diagnostic."""
    if not s:
        return s
    s = re.sub(r"(https?://)([^/@\s]+)@", r"\1***@", s)
    s = re.sub(r"\b(?:github_pat_|ghp_|gho_|glpat-|xox[baprs]-)[A-Za-z0-9_\-]+",
               "***", s)
    s = re.sub(r"(?i)\b(token|password|secret|passwd)=([^&\s'\"]+)",
               r"\1=***", s)
    return s


def display_url(url: str) -> str:
    """URL without embedded credentials — still usable copy-paste."""
    return re.sub(r"^(https?://)[^/@\s]+@", r"\1", url or "")


def shq(s: str) -> str:
    return shlex.quote(str(s))


def first_line(text: str, limit: int = 500) -> str:
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if ln:
            return ln[:limit] + ("…" if len(ln) > limit else "")
    return ""


def first_lines(text: str, n: int = 12) -> str:
    lines = [ln.rstrip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    out = "\n".join(lines[:n])
    if len(lines) > n:
        out += f"\n… ({len(lines) - n} more line(s))"
    return out


def _os_release() -> str:
    try:
        return Path("/etc/os-release").read_text(errors="ignore").lower()
    except OSError:
        return ""


def install_hints(packages: str = "docker, docker compose v2, tar, coreutils") -> List[str]:
    txt = _os_release()
    if "ubuntu" in txt or "debian" in txt:
        return ["sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 tar coreutils",
                "sudo systemctl enable --now docker"]
    if any(x in txt for x in ("fedora", "rhel", "centos", "rocky", "almalinux")):
        return ["sudo dnf install -y docker docker-compose-plugin tar coreutils",
                "sudo systemctl enable --now docker"]
    if "suse" in txt or "opensuse" in txt:
        return ["sudo zypper install -y docker docker-compose tar coreutils",
                "sudo systemctl enable --now docker"]
    if "alpine" in txt:
        return ["sudo apk add docker docker-cli-compose tar coreutils",
                "sudo rc-update add docker default && sudo service docker start"]
    return [f"install {packages} for your distribution"]


def _docker_endpoint() -> str:
    ep = os.environ.get("DOCKER_HOST")
    if ep:
        return ep
    try:
        p = run(["docker", "context", "inspect", "--format",
                 "{{.Endpoints.docker.Host}}"], timeout=5)
        if p.returncode == 0 and p.stdout.strip():
            return p.stdout.strip()
    except ToolError:
        pass
    return "default context (usually unix:///var/run/docker.sock)"


def _classify_docker_error(err: str) -> Tuple[str, List[str]]:
    e = (err or "").lower()
    if "permission denied" in e or "got permission denied" in e:
        return ("your user is not allowed to talk to the Docker socket", [
            "sudo usermod -aG docker $USER && newgrp docker",
            "ls -l /var/run/docker.sock   # the group must be docker",
            "docker info   # verify; log out/in if newgrp is not enough"])
    if "dockerdesktoplinuxengine" in e or "docker desktop" in e:
        return ("Docker Desktop is not running", [
            "start Docker Desktop, wait for the whale icon to be steady",
            "docker context use desktop-linux",
            "docker info"])
    if "context" in e and ("does not exist" in e or "not found" in e):
        return ("the configured Docker context does not exist", [
            "docker context ls",
            "docker context use <name>   # or unset DOCKER_HOST"])
    if "operation not permitted" in e or "rootless" in e:
        return ("the rootless Docker daemon is not reachable", [
            "systemctl --user enable --now docker",
            "export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock",
            "docker info"])
    if "cannot connect" in e or "is the docker daemon running" in e \
            or "failed to connect" in e or "error during connect" in e \
            or "connection refused" in e:
        return ("the Docker daemon is not running or is not reachable", [
            "sudo systemctl enable --now docker",
            "sudo systemctl status docker --no-pager",
            "docker context ls   # are you pointing at the right daemon?",
            "docker info"])
    if "timeout" in e or "timed out" in e or "client.timeout" in e:
        return ("the Docker daemon accepted the connection but did not answer", [
            "docker info   # retry",
            "sudo systemctl restart docker   # if it stays hung",
            "check `journalctl -u docker -n 50 --no-pager`"])
    if "command not found" in e:
        return ("the docker CLI is not installed", install_hints())
    return ("docker rejected the request", ["docker info", "check the error above"])


def docker_health() -> Dict[str, Any]:
    """One authoritative check: is there a usable Docker CLI + daemon?"""
    global _DOCKER_COMPOSE_VERSION_CACHE, _DOCKER_COMPOSE_VERSION_AT
    h: Dict[str, Any] = {"ok": False, "server": "", "compose": "",
                         "endpoint": ""}
    if not shutil.which("docker"):
        h["problem"] = ToolError(
            "the docker command is not installed",
            fields=[("needed", "every inventory command except `search`")],
            cause="no `docker` executable on PATH",
            fixes=install_hints())
        return h
    # The context/endpoint lookup is only useful when docker info fails; doing
    # it on every healthy refresh used to add a whole extra docker subprocess.
    cached_compose = None
    if (_DOCKER_COMPOSE_VERSION_CACHE is not None
            and time.time() - _DOCKER_COMPOSE_VERSION_AT
            < DOCKER_COMPOSE_VERSION_TTL):
        cached_compose = _DOCKER_COMPOSE_VERSION_CACHE
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_info = ex.submit(run, ["docker", "info", "--format",
                                 "{{.ServerVersion}}"], timeout=10)
        f_compose = (None if cached_compose is not None
                     else ex.submit(run, ["docker", "compose", "version",
                                          "--short"], timeout=10))
        try:
            p = f_info.result()
        except ToolError as e:
            h["problem"] = e
            return h
        if p.returncode != 0:
            err = (p.stderr or "").strip()
            cause, fixes = _classify_docker_error(err)
            h["endpoint"] = _docker_endpoint()
            h["problem"] = ToolError(
                "cannot reach the Docker daemon — the inventory would be a lie",
                fields=[("tried", "docker info"),
                        ("endpoint", h["endpoint"]),
                        ("error", first_line(err) or f"exit {p.returncode}")],
                cause=cause, fixes=fixes,
                notes=["Nothing was listed and no files were changed."])
            return h
        h["ok"] = True
        h["server"] = (p.stdout or "").strip()
        if cached_compose is not None:
            h["compose"] = cached_compose
            return h
        try:
            c = f_compose.result()
        except ToolError:
            h["compose_problem"] = ToolError(
                "the docker compose v2 plugin is missing",
                fields=[("tried", "docker compose version")],
                cause="`docker compose` is not a docker subcommand on this host",
                fixes=install_hints("docker compose v2 plugin"))
            return h
        if c.returncode == 0:
            h["compose"] = (c.stdout or "").strip()
            if h["compose"]:
                _DOCKER_COMPOSE_VERSION_CACHE = h["compose"]
                _DOCKER_COMPOSE_VERSION_AT = time.time()
        else:
            h["compose_problem"] = ToolError(
                "the docker compose v2 plugin is missing",
                fields=[("tried", "docker compose version"),
                        ("error", first_line(c.stderr))],
                cause="`docker compose` is not a docker subcommand on this host",
                fixes=install_hints("docker compose v2 plugin"))
    return h


NEEDS_DOCKER = {"list", "doctor", "fix", "move", "export", "import",
                "migrate-vol", "migrate-db", "unmigrate", "prune",
                "rename", "add-network"}
NEEDS_FILE_TOOLS = {"export", "import"}


def ensure_deps(cmd: str) -> Dict[str, Any]:
    """Check only what this command actually needs."""
    global COMPOSE_VERSION
    if sys.version_info < (3, 9):
        raise ToolError("python3 is too old",
                        fields=[("needed", "python 3.9+"),
                                ("found", sys.version.split()[0])],
                        fixes=["install python 3.9 or newer"])
    health: Dict[str, Any] = {}
    if cmd in NEEDS_DOCKER:
        health = docker_health()
        if not health.get("ok"):
            raise health["problem"]
        COMPOSE_VERSION = health.get("compose") or ""
        if health.get("compose_problem"):
            raise health["compose_problem"]
    if cmd in NEEDS_FILE_TOOLS:
        missing = [t for t in ("cp",) if not shutil.which(t)]
        if missing:
            raise ToolError(
                f"missing required tool(s): {', '.join(missing)}",
                fields=[("needed by", f"`{cmd}`")],
                cause="this command copies a tree on disk (ownership-preserving cp -a)",
                fixes=install_hints())
    return health


def run(cmd, cwd=None, check=False, capture=True, timeout=None, env=None):
    try:
        p = subprocess.run(
            cmd, cwd=cwd, capture_output=capture, text=True,
            errors="replace", check=False, timeout=timeout,
            stdin=subprocess.DEVNULL,
            env={**os.environ, **(env or {})},
        )
        if check and p.returncode != 0:
            raise ToolError(
                f"command failed: {' '.join(shq(x) for x in cmd)}",
                fields=[("command", " ".join(shq(x) for x in cmd)),
                        ("cwd", cwd or os.getcwd()),
                        ("exit", str(p.returncode)),
                        ("stderr", first_line(p.stderr) or "(empty)")],
                fixes=["re-run the command above by hand to see the full output"])
        return p
    except FileNotFoundError:
        raise ToolError(
            f"command not found: {cmd[0]}",
            fields=[("command", " ".join(shq(x) for x in cmd))],
            cause=f"`{cmd[0]}` is not installed or not on PATH",
            fixes=install_hints(f"{cmd[0]}"))
    except subprocess.TimeoutExpired:
        raise ToolError(
            f"command timed out: {cmd[0]}",
            fields=[("command", " ".join(shq(x) for x in cmd)),
                    ("timeout", f"{timeout}s"),
                    ("cwd", cwd or os.getcwd())],
            cause="the daemon or network is not answering",
            fixes=["retry; if it persists check `docker info` / `systemctl status docker`"])


def run_json(cmd, cwd=None, timeout=None):
    p = run(cmd, cwd=cwd, timeout=timeout)
    if p.returncode != 0:
        raise ToolError(
            f"command failed: {cmd[0]}",
            fields=[("command", " ".join(shq(x) for x in cmd)),
                    ("cwd", cwd or os.getcwd()),
                    ("exit", str(p.returncode)),
                    ("stderr", first_line(p.stderr) or "(empty)")],
            cause="docker returned an error instead of JSON",
            fixes=["run the command above by hand; fix the reported problem and retry"])
    out = p.stdout.strip()
    if not out:
        return None
    # docker sometimes emits JSON lines
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        objs = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                objs.append(json.loads(line))
            except json.JSONDecodeError:
                raise ToolError(
                    "could not parse docker's JSON output",
                    fields=[("command", " ".join(shq(x) for x in cmd)),
                            ("output", first_line(line))],
                    cause="the docker CLI printed something other than JSON",
                    fixes=["re-run the command above to inspect its full output"])
        return objs


def docker(*args, cwd=None, check=False, timeout=None):
    return run(["docker", *args], cwd=cwd, check=check, timeout=timeout)


def compose(*args, cwd, check=False, timeout=None):
    # Prefer v2: `docker compose` (not docker-compose)
    return run(["docker", "compose", *args], cwd=cwd, check=check, timeout=timeout)


def read_text_file(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
        return f.read()


def write_text_file(path: str, text: str):
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)


def report_file_error(path: str, exc: OSError, action: str = "write") -> int:
    reason = getattr(exc, "strerror", None) or str(exc)
    fields = [("path", path), ("action", action), ("error", reason)]
    fixes = []
    if isinstance(exc, PermissionError):
        fixes = ["ls -ld " + shq(os.path.dirname(path)) + " " + shq(path),
                 "sudo chown -R $(id -u):$(id -g) " + shq(os.path.dirname(path)),
                 "or run this tool as root if the files are root-owned"]
    elif getattr(exc, "errno", None) == 28:
        fixes = ["df -h " + shq(os.path.dirname(path)),
                 "free space or point the tool at another --data-root / --out"]
    return report_problem(f"cannot {action} file", fields=fields, fixes=fixes)


# =============================================================================
# OPTIONAL CONFIG  (CLI > env > config file > defaults)
# =============================================================================

def _validate_config_values(raw: Dict[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
    cfg = copy.deepcopy(CONFIG_DEFAULTS)
    problems: List[str] = []
    if not isinstance(raw, dict):
        return cfg, ["config is not a JSON object"]
    for key, value in raw.items():
        if key not in CONFIG_KEYS:
            problems.append(f"unknown config key ignored: {key!r}")
            continue
        if key == "caddy_root":
            if value is not None and not isinstance(value, str):
                problems.append("caddy_root must be a path string or null")
                continue
        elif key == "services_dirs":
            if not isinstance(value, list) or not all(
                    isinstance(x, str) and x.strip() for x in value):
                problems.append("services_dirs must be a list of non-empty paths")
                continue
        elif key == "data_root":
            if not isinstance(value, str) or not value.strip():
                problems.append("data_root must be a non-empty path")
                continue
        elif key == "log_height":
            if not isinstance(value, int) or isinstance(value, bool) \
                    or not (10 <= value <= 90):
                problems.append("log_height must be an integer 10..90 (percent)")
                continue
        elif key == "bundle_dirs":
            if not isinstance(value, list) or not all(
                    isinstance(x, str) and x.strip() for x in value):
                problems.append("bundle_dirs must be a list of non-empty paths")
                continue
        elif key == "compose_cache":
            if not isinstance(value, bool):
                problems.append("compose_cache must be true or false")
                continue
        elif key == "command_timeout":
            if not isinstance(value, int) or isinstance(value, bool) \
                    or not (10 <= value <= 86400):
                problems.append("command_timeout must be an integer 10..86400")
                continue
        elif key == "log_lines":
            if not isinstance(value, int) or isinstance(value, bool) \
                    or not (100 <= value <= 200000):
                problems.append("log_lines must be an integer 100..200000")
                continue
        elif key == "theme":
            if not isinstance(value, str) or not value.strip():
                problems.append("theme must be a non-empty string")
                continue
        elif key in ("dry_run_default", "audit_log"):
            if not isinstance(value, bool):
                problems.append(f"{key} must be true or false")
                continue
        cfg[key] = value
    return cfg, problems


def _config_env_overrides(cfg: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(cfg)
    env_caddy = os.environ.get("INVENTORY_CADDY_ROOT")
    if env_caddy:
        out["caddy_root"] = env_caddy
    env_roots = os.environ.get("INVENTORY_SERVICES_DIRS")
    if env_roots:
        out["services_dirs"] = [x for x in re.split(r"[,\n]", env_roots) if x.strip()]
    env_data = os.environ.get("INVENTORY_DATA_ROOT")
    if env_data:
        out["data_root"] = env_data
    env_timeout = os.environ.get("INVENTORY_TIMEOUT")
    if env_timeout:
        try:
            out["command_timeout"] = int(env_timeout)
        except ValueError:
            pass
    env_audit = os.environ.get("INVENTORY_AUDIT")
    if env_audit is not None:
        out["audit_log"] = env_audit not in ("0", "false", "no")
    return out


def load_config(path: Optional[str] = None,
                use_config: bool = True) -> Tuple[Dict[str, Any], List[str]]:
    """Read the optional config. Never fails the command; returns warnings."""
    global CONFIG_PATH
    problems: List[str] = []
    explicit = bool(path or os.environ.get("INVENTORY_CONFIG"))
    cfg_path = path or os.environ.get("INVENTORY_CONFIG") or CONFIG_PATH
    CONFIG_PATH = cfg_path
    cfg = copy.deepcopy(CONFIG_DEFAULTS)
    if use_config and os.path.isfile(cfg_path):
        try:
            raw = json.loads(read_text_file(cfg_path))
            cfg, problems = _validate_config_values(raw)
        except (OSError, json.JSONDecodeError) as e:
            problems = [f"cannot read {cfg_path}: {e}"]
            cfg = copy.deepcopy(CONFIG_DEFAULTS)
        try:
            mode = os.stat(cfg_path).st_mode & 0o777
            if mode & 0o077:
                os.chmod(cfg_path, 0o600)
                problems.append(f"config permissions tightened to 0600: {cfg_path}")
        except OSError:
            pass
    elif use_config and explicit:
        problems.append(f"config not found: {cfg_path} (using defaults)")
    cfg = _config_env_overrides(cfg)
    return cfg, problems


def apply_config(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Apply validated config to the module globals used by discovery."""
    global SERVICES_DIRS, DATA_DIRS, STD_DATA_ROOT, CADDY_ROOT_DEFAULT
    global COMMAND_TIMEOUT, LOG_LINES, TUI_THEME, DRY_RUN_DEFAULT, AUDIT_ENABLED
    global LOG_HEIGHT, BUNDLE_DIRS, COMPOSE_CACHE_ENABLED
    cfg = {**copy.deepcopy(CONFIG_DEFAULTS), **(cfg or {})}
    SERVICES_DIRS = list(cfg.get("services_dirs") or DEFAULT_SERVICES_DIRS)
    STD_DATA_ROOT = cfg.get("data_root") or DEFAULT_STD_DATA_ROOT
    DATA_DIRS = [STD_DATA_ROOT, "/opt/deploy", "/home/*/deploy/data"]
    CADDY_ROOT_DEFAULT = cfg.get("caddy_root") or DEFAULT_CADDY_ROOT
    try:
        COMMAND_TIMEOUT = int(cfg.get("command_timeout") or 900)
    except (TypeError, ValueError):
        COMMAND_TIMEOUT = 900
    try:
        LOG_LINES = int(cfg.get("log_lines") or 5000)
    except (TypeError, ValueError):
        LOG_LINES = 5000
    try:
        LOG_HEIGHT = int(cfg.get("log_height") or LOG_HEIGHT_DEFAULT)
    except (TypeError, ValueError):
        LOG_HEIGHT = LOG_HEIGHT_DEFAULT
    BUNDLE_DIRS = [os.path.expanduser(x) for x in (cfg.get("bundle_dirs") or [])]
    COMPOSE_CACHE_ENABLED = bool(cfg.get("compose_cache", True)) and CACHE_ENABLED
    TUI_THEME = cfg.get("theme") or "textual-dark"
    DRY_RUN_DEFAULT = bool(cfg.get("dry_run_default", True))
    AUDIT_ENABLED = bool(cfg.get("audit_log", True))
    return cfg


def save_config(values: Dict[str, Any], path: Optional[str] = None) -> Tuple[str, List[str]]:
    """Validate + atomically write config 0600. Returns (path, problems)."""
    cfg, problems = _validate_config_values(values)
    if problems:
        return "", problems
    target = path or CONFIG_PATH
    parent = os.path.dirname(os.path.abspath(target))
    tmp = target + ".tmp"
    try:
        os.makedirs(parent, mode=0o700, exist_ok=True)
        write_text_file(tmp, json.dumps(cfg, indent=2) + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
        if json.loads(read_text_file(target)) != cfg:
            raise ToolError("config verification failed after write",
                            fields=[("path", target)],
                            fixes=["inspect the file and write it again"])
    except OSError as e:
        report_file_error(target, e, "write the config file")
        return "", [f"cannot write {target}: {e}"]
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    return target, []


# =============================================================================
# OPERATION AUDIT  (redacted JSONL, bounded)
# =============================================================================

def _audit_rotate() -> None:
    for i in range(AUDIT_KEEP - 1, 0, -1):
        src = f"{AUDIT_PATH}.{i}"
        dst = f"{AUDIT_PATH}.{i + 1}"
        if os.path.exists(src):
            try:
                os.replace(src, dst)
            except OSError:
                pass
    try:
        os.replace(AUDIT_PATH, AUDIT_PATH + ".1")
    except OSError:
        pass


def audit_write(action: str, argv, rc: Optional[int], started: float,
                app: str = "", summary: str = "") -> None:
    """Append one redacted audit line. Failure warns; it never fails a command."""
    global AUDIT_ENABLED
    if not AUDIT_ENABLED:
        return
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "action": action,
        "argv": [redact_secrets(str(x)) for x in (argv or [])],
        "cwd": os.getcwd(),
        "rc": rc,
        "duration_ms": int((time.time() - started) * 1000),
        "app": app or "",
        "summary": redact_secrets(summary or ""),
    }
    line = json.dumps(entry, separators=(",", ":"))
    try:
        parent = os.path.dirname(os.path.abspath(AUDIT_PATH))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if os.path.exists(AUDIT_PATH) and \
                os.path.getsize(AUDIT_PATH) + len(line) + 1 > AUDIT_MAX_BYTES:
            _audit_rotate()
        with open(AUDIT_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        try:
            os.chmod(AUDIT_PATH, 0o600)
        except OSError:
            pass
    except OSError as e:
        AUDIT_ENABLED = False
        report_warning(
            "cannot write the operation audit log — continuing",
            fields=[("path", AUDIT_PATH),
                    ("error", getattr(e, "strerror", str(e)))],
            fixes=["fix permissions/space, or disable with --no-audit"])


def is_tty():
    return sys.stdout.isatty()

def confirm(prompt, default=False, yes=False):
    if yes:
        return True
    if not is_tty():
        # non-interactive without --yes: never assume consent
        return False
    suffix = " [Y/n] " if default else " [y/N] "
    try:
        ans = input(prompt + suffix).strip().lower()
    except EOFError:
        eprint("")
        return default
    if not ans:
        return default
    return ans in ("y", "yes")


def prompt_input(prompt: str, default: str = "") -> str:
    try:
        return input(prompt)
    except EOFError:
        return default


def interactive_choice(title: str, explain: str,
                       options: List[Tuple[str, str, str]],
                       default_key: Optional[str] = None,
                       notes: Tuple[str, ...] = ()) -> Optional[str]:
    """Ask a plain-language question with numbered choices.

    Returns the chosen option key, or None when there is no interactive
    terminal (callers must then refuse safely instead of guessing).
    """
    if not is_tty() or not options:
        return None
    keys = [o[0] for o in options]
    if default_key not in keys:
        default_key = keys[0]
    default_no = keys.index(default_key) + 1
    print()
    print(f"{C.B}{title}{C.R}")
    for line in str(explain).splitlines():
        print(f"  {line}")
    for n in notes:
        print(f"  {C.DIM}{n}{C.R}")
    print()
    print("  Choose what to do:")
    for i, (key, label, detail) in enumerate(options, 1):
        mark = f" {C.GRN}(recommended){C.R}" if key == default_key else ""
        print(f"   [{i}] {label}{mark}")
        if detail:
            for ln in str(detail).splitlines():
                print(f"       {C.DIM}{ln}{C.R}")
    while True:
        try:
            ans = input(f"  type a number 1-{len(options)} "
                        f"(Enter = {default_no}): ").strip()
        except EOFError:
            print()
            return None
        if not ans:
            return default_key
        if ans.isdigit() and 1 <= int(ans) <= len(options):
            return options[int(ans) - 1][0]
        print(f"  {C.YEL}please type a number between 1 and {len(options)}{C.R}")

def expand_roots(roots):
    import glob as _g
    out = []
    seen = set()
    for r in roots:
        for m in _g.glob(os.path.expanduser(r)):
            if os.path.isdir(m):
                p = os.path.abspath(m)
                if p not in seen:
                    seen.add(p)
                    out.append(p)
    return out

def safe_rel(p, base):
    try:
        return os.path.relpath(p, base)
    except Exception:
        return p

def human_size(n):
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}P"


def is_plumbing_bind(host: str, dest: str = "") -> bool:
    """System/container plumbing that must never be moved or bundled."""
    if not host:
        return True
    h = os.path.normpath(host)
    for prefix in SPECIAL_BIND_PREFIXES:
        if h == prefix.rstrip("/") or h.startswith(prefix):
            return True
    if h.endswith(SPECIAL_BIND_SUFFIXES):
        return True
    if (dest or "").endswith(SPECIAL_BIND_SUFFIXES):
        return True
    return False


def is_special_bind(host: str, dest: str = "", rw: bool = True) -> bool:
    """True when this bind mount is plumbing/config, not application data.

    Plumbing: the docker socket, TLS certs, /etc/hosts, read-only config dirs,
    single-file mounts, other system paths. Moving/copying these is wrong and
    used to make `fix` offer to "fix" /var/run/docker.sock.
    """
    if not host:
        return True
    if not rw:
        return True
    if is_plumbing_bind(host, dest):
        return True
    try:
        if os.path.exists(host) and not os.path.isdir(host):
            return True
    except OSError:
        pass
    return False


def is_data_bind(host: str, dest: str = "", rw: bool = True) -> bool:
    return not is_special_bind(host, dest, rw)


def bind_skip_reason(host: str, dest: str = "", rw: bool = True) -> str:
    """Why a bind is NOT app data (empty string when it is app data).

    Mirrors is_special_bind(), which issue detection uses, and gives the
    export manifest's `skipped` list a human-readable reason.
    """
    if not host:
        return "mount has no host path"
    if is_plumbing_bind(host, dest):
        return "plumbing/system path"
    if not rw:
        return "read-only mount (config, not app data)"
    try:
        if os.path.exists(host) and not os.path.isdir(host):
            return "single-file/device mount (config, not app data)"
    except OSError:
        pass
    return ""


_DAEMON_LOG_CACHE: Optional[Dict[str, Any]] = None


def daemon_log_defaults(refresh: bool = False) -> Dict[str, Any]:
    """Effective daemon-wide logging defaults from daemon.json (best effort).

    `docker inspect` shows the per-container request, not daemon defaults, so
    a host with rotation configured in daemon.json otherwise produces a false
    LOG_NO_ROTATE warning for every container.
    """
    global _DAEMON_LOG_CACHE
    if _DAEMON_LOG_CACHE is not None and not refresh:
        return _DAEMON_LOG_CACHE
    out: Dict[str, Any] = {"found": False, "path": "", "driver": "",
                           "max_size": False, "rotates": False, "error": ""}
    candidates = []
    override = os.environ.get("INVENTORY_DAEMON_CONFIG")
    if override:
        candidates.append(override)
    candidates += DAEMON_CONFIG_CANDIDATES
    for cand in candidates:
        path = os.path.expanduser(cand)
        if not os.path.isfile(path):
            continue
        out["path"] = path
        try:
            data = json.loads(read_text_file(path) or "{}")
        except (OSError, json.JSONDecodeError) as e:
            out["error"] = str(e)
            continue
        if not isinstance(data, dict):
            out["error"] = "daemon.json is not a JSON object"
            continue
        out["found"] = True
        out["driver"] = str(data.get("log-driver") or data.get("log_driver") or "")
        opts = data.get("log-opts") or data.get("log_opts") or {}
        if isinstance(opts, dict):
            out["max_size"] = bool(opts.get("max-size") or opts.get("max_size"))
        break
    driver = out["driver"]
    out["rotates"] = bool(
        driver in ROTATING_LOG_DRIVERS
        or out["max_size"]
        or (driver == "json-file" and out["max_size"])
    )
    _DAEMON_LOG_CACHE = out
    return out

def du_size(path):
    try:
        total = 0
        for root, _dirs, files in os.walk(path):
            for f in files:
                fp = os.path.join(root, f)
                try:
                    total += os.path.getsize(fp)
                except OSError:
                    pass
        return total
    except Exception:
        return 0

# =============================================================================
# DATA MODEL
# =============================================================================

@dataclass
class ContainerInfo:
    name: str
    service: str
    image: str
    state: str                # running|exited|created|dead|unknown
    status_text: str
    ports: List[str] = field(default_factory=list)
    networks: List[str] = field(default_factory=list)
    bind_mounts: List[Tuple[str, str]] = field(default_factory=list)  # (host, container)
    bind_rw: Dict[str, bool] = field(default_factory=dict)  # host -> writable
    named_volumes: List[Tuple[str, str]] = field(default_factory=list)  # (volname, container)
    labels: Dict[str, str] = field(default_factory=dict)
    is_db: bool = False
    db_engine: Optional[str] = None
    sqlite_files: List[str] = field(default_factory=list)  # host paths
    started: str = ""          # ISO8601 from inspect
    finished: str = ""         # ISO8601, for exited containers
    exit_code: Optional[int] = None
    health: str = ""           # healthy|unhealthy|starting|""
    restarts: int = 0
    restart_policy: str = ""
    log_driver: str = ""
    log_opts: Dict[str, str] = field(default_factory=dict)
    user: str = ""             # Config.User
    domains: List[str] = field(default_factory=list)  # caddy domains for THIS container

@dataclass
class AppInfo:
    name: str
    service_root: Optional[str] = None
    compose_file: Optional[str] = None
    project_name: Optional[str] = None
    networks: List[str] = field(default_factory=list)
    containers: List[ContainerInfo] = field(default_factory=list)
    domains: List[str] = field(default_factory=list)
    caddy_site_files: List[str] = field(default_factory=list)
    caddy_inline: bool = False
    data_paths: List[str] = field(default_factory=list)  # host dirs (real app data)
    data_owners: Dict[str, List[str]] = field(default_factory=dict)  # host dir -> containers
    flags: List[str] = field(default_factory=list)
    state: str = "UNKNOWN"
    compose_services: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    compose_networks: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    compose_volumes: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    compose_error: Optional[Dict[str, Any]] = None
    git: Optional[Dict[str, Any]] = None

    def add_flag(self, f):
        if f not in self.flags:
            self.flags.append(f)

    @property
    def label(self) -> str:
        """Name for humans: orphan pseudo-apps show the bare container name."""
        return self.name.replace("__orphan__", "")

    @property
    def group(self) -> str:
        """Board section: what a human needs to distinguish at a glance."""
        if self.name.startswith("__orphan__") or self.state == "ORPHAN":
            return "UNMANAGED"
        if any(c.state in ("running", "restarting", "paused") for c in self.containers):
            return "RUNNING"
        if "BROKEN" in self.flags:
            return "BROKEN"
        if self.state == "DISABLED":
            return "DISABLED"
        if self.state in ("STOPPED", "UNKNOWN"):
            return "NOT RUNNING"
        return "NOT RUNNING"

@dataclass
class NetworkInfo:
    name: str
    driver: str = ""
    scope: str = ""


@dataclass
class NetworkStatus:
    state: str                 # exists | missing | unknown
    name: str
    id: str = ""
    driver: str = ""
    scope: str = ""
    members: List[str] = field(default_factory=list)
    error: str = ""


# =============================================================================
# DOCKER DISCOVERY
# =============================================================================

def _cmd_text(cmd) -> str:
    return " ".join(shq(x) for x in cmd)


def _docker_failure(title: str, p, cwd: Optional[str] = None,
                    extra_fixes=()) -> ToolError:
    err = (getattr(p, "stderr", "") or "").strip()
    cause, fixes = _classify_docker_error(err)
    return ToolError(
        title,
        fields=[("command", _cmd_text(getattr(p, "args", []))),
                ("cwd", cwd or os.getcwd()),
                ("exit", str(getattr(p, "returncode", "?"))),
                ("stderr", first_line(err) or "(empty)")],
        cause=cause, fixes=list(extra_fixes) + fixes)


def _compose_problem(title: str, p, cwd: str, extra_fixes=()) -> int:
    err = ((getattr(p, "stderr", "") or "") + "\n"
           + (getattr(p, "stdout", "") or "")).strip()
    cause, fixes = _classify_docker_error(err)
    if "yaml" in err.lower() or "compose" in err.lower():
        c2, f2, _ = classify_compose_error(
            {"command": "", "cwd": cwd, "stderr": err}, "")
        cause, fixes = c2, list(f2) + fixes
    return report_problem(
        title,
        fields=[("command", _cmd_text(getattr(p, "args", []))),
                ("cwd", cwd),
                ("exit", str(getattr(p, "returncode", "?"))),
                ("error", first_line(err) or "(empty)")],
        cause=cause, fixes=list(extra_fixes) + fixes)


def _parse_inspect(out: str) -> List[Dict[str, Any]]:
    data = json.loads(out)
    if isinstance(data, list):
        return [d for d in data if isinstance(d, dict)]
    return [data] if isinstance(data, dict) else []


def docker_containers_all() -> List[Dict[str, Any]]:
    p = docker("ps", "-a", "--format", "{{.ID}}")
    if p.returncode != 0:
        raise _docker_failure("cannot list containers", p)
    ids = [x.strip() for x in (p.stdout or "").splitlines() if x.strip()]
    if not ids:
        return []

    q = docker("inspect", *ids)
    if q.returncode == 0:
        try:
            return _parse_inspect(q.stdout or "")
        except json.JSONDecodeError as e:
            raise ToolError("could not parse `docker inspect` output",
                            fields=[("command", _cmd_text(["docker", "inspect", *ids])),
                                    ("error", str(e))],
                            cause="the docker CLI printed invalid JSON",
                            fixes=["re-run `docker inspect <id>` by hand"])
    # One vanished container must not hide every other container.
    out: List[Dict[str, Any]] = []
    vanished: List[str] = []
    for cid in ids:
        one = docker("inspect", cid)
        if one.returncode != 0:
            vanished.append(cid)
            continue
        try:
            out.extend(_parse_inspect(one.stdout or ""))
        except json.JSONDecodeError:
            vanished.append(cid)
    if not out:
        raise _docker_failure("cannot inspect any container", q)
    if vanished:
        eprint(f"{C.YEL}⚠ {len(vanished)} container(s) disappeared while being "
               f"inspected: {', '.join(vanished[:5])}{C.R}")
    return out


def docker_compose_projects() -> List[Dict[str, Any]]:
    p = compose("ls", "--all", "--format", "json", cwd=os.getcwd())
    if p.returncode != 0:
        raise _docker_failure("cannot list docker compose projects", p)
    try:
        data = json.loads(p.stdout or "[]")
    except json.JSONDecodeError:
        raise ToolError("could not parse `docker compose ls` output",
                        fields=[("command", "docker compose ls --all --format json"),
                                ("output", first_line(p.stdout))],
                        cause="the compose plugin printed something other than JSON",
                        fixes=["docker compose ls --all --format json"])
    return data if isinstance(data, list) else []


def docker_network_list() -> List["NetworkInfo"]:
    p = docker("network", "ls", "--format", "{{.Name}}\t{{.Driver}}\t{{.Scope}}")
    if p.returncode != 0:
        raise _docker_failure("cannot list docker networks", p)
    out: List[NetworkInfo] = []
    for line in (p.stdout or "").splitlines():
        parts = line.split("\t")
        if parts and parts[0].strip():
            out.append(NetworkInfo(name=parts[0].strip(),
                                   driver=parts[1].strip() if len(parts) > 1 else "",
                                   scope=parts[2].strip() if len(parts) > 2 else ""))
    return out


def network_status(name: str) -> "NetworkStatus":
    """Exact existence check. Never treats an error as 'missing'."""
    p = docker("network", "inspect", name, "--format", "{{json .}}")
    if p.returncode == 0:
        st = NetworkStatus(state="exists", name=name)
        try:
            d = json.loads(p.stdout or "{}")
            st.id = (d.get("Id") or "")[:12]
            st.driver = d.get("Driver") or ""
            st.scope = d.get("Scope") or ""
            st.members = sorted((d.get("Containers") or {}).keys())
        except json.JSONDecodeError:
            st.error = "inspect returned invalid JSON"
        return st
    err = (p.stderr or "").strip()
    low = err.lower()
    if ("no such network" in low or "no such object" in low
            or ("not found" in low and "network" in low)):
        return NetworkStatus(state="missing", name=name,
                             error=first_line(err))
    return NetworkStatus(state="unknown", name=name,
                         error=first_line(err) or f"exit {p.returncode}")


def _norm_net(n: str) -> str:
    return re.sub(r"[-_.\s]", "", (n or "").lower())


def nearest_network(name: str, existing: List[str],
                    caddy_nets=(), allow_caddy_fallback: bool = True) -> Optional[str]:
    """Closest existing network name, preferring the one caddy is on."""
    best, best_score = None, 0.0
    target = _norm_net(name)
    for cand in existing:
        if cand == name or cand in BUILTIN_NETS:
            continue
        c = _norm_net(cand)
        score = 1.0 if c == target else difflib.SequenceMatcher(None, c, target).ratio()
        if cand in caddy_nets:
            score += 0.15
        if score > best_score:
            best, best_score = cand, score
    if best_score >= 0.75:
        return best
    # A differently-named network that caddy is attached to is still the
    # obvious answer (e.g. "proxy"); never create a parallel network blindly.
    cn = [n for n in caddy_nets if n != name and n not in BUILTIN_NETS]
    if allow_caddy_fallback and len(cn) == 1:
        return cn[0]
    return None


def detect_db_engine(image: str, service_name: str) -> Optional[str]:
    img = image.lower()
    for engine in ("postgres", "postgis", "timescale", "pgvector"):
        if engine in img:
            return "postgres"
    if "mariadb" in img:
        return "mariadb"
    if "mysql" in img:
        return "mysql"
    if "mongo" in img:
        return "mongo"
    if "sqlite" in img or "litestream" in img:
        return "sqlite"
    return None

def find_sqlite_in_host_dir(path: str) -> List[str]:
    found = []
    try:
        for root, _d, files in os.walk(path):
            for f in files:
                low = f.lower()
                if low.endswith(".sqlite3") or low.endswith(".sqlite") or low.endswith(".db"):
                    found.append(os.path.join(root, f))
    except Exception:
        pass
    return found

def inspect_containers(raw: Optional[List[Dict[str, Any]]] = None) -> List[ContainerInfo]:
    if raw is None:
        raw = docker_containers_all()
    infos: List[ContainerInfo] = []
    for d in raw:
        name = (d.get("Name") or "").lstrip("/")
        cfg = d.get("Config", {}) or {}
        labels = cfg.get("Labels", {}) or {}
        state = (d.get("State", {}) or {}).get("Status", "unknown")
        status_text = (d.get("State", {}) or {}).get("Status", "")
        image = cfg.get("Image", "")
        svc = labels.get("com.docker.compose.service", name)
        nets = list(((d.get("NetworkSettings", {}) or {}).get("Networks", {}) or {}).keys())
        ports = []
        for p_, binds in ((d.get("NetworkSettings", {}) or {}).get("Ports", {}) or {}).items():
            if binds:
                for b in binds:
                    ports.append(f"{b.get('HostIp','')}:{b.get('HostPort','')}->{p_}")
            else:
                ports.append(p_)
        binds = []
        volumes_rw: Dict[str, bool] = {}
        vols = []
        for m in (d.get("Mounts", []) or []):
            t = m.get("Type")
            src = m.get("Source", "")
            dst = m.get("Destination", "")
            if t == "bind":
                binds.append((src, dst))
                volumes_rw[src] = bool(m.get("RW", True))
            elif t == "volume":
                vols.append((m.get("Name", ""), dst))
        engine = detect_db_engine(image, svc)
        st = d.get("State", {}) or {}
        hc = d.get("HostConfig", {}) or {}
        lc = hc.get("LogConfig", {}) or {}
        ci = ContainerInfo(
            name=name, service=svc, image=image, state=state,
            status_text=status_text, ports=ports, networks=nets,
            bind_mounts=binds, bind_rw=volumes_rw,
            named_volumes=vols, labels=labels,
            is_db=engine is not None, db_engine=engine,
            started=(st.get("StartedAt") or ""),
            finished=(st.get("FinishedAt") or ""),
            exit_code=st.get("ExitCode"),
            health=((st.get("Health") or {}).get("Status") or ""),
            restarts=int(d.get("RestartCount") or 0),
            restart_policy=((hc.get("RestartPolicy") or {}).get("Name") or ""),
            log_driver=(lc.get("Type") or ""),
            log_opts=(lc.get("Config") or {}),
            user=(cfg.get("User") or ""),
        )
        if engine == "sqlite":
            for host, _dst in binds:
                ci.sqlite_files.extend(find_sqlite_in_host_dir(host))
        infos.append(ci)
    return infos

# =============================================================================
# COMPOSE DISCOVERY
# =============================================================================

def find_compose_files(roots: List[str]) -> List[str]:
    found = []
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            # Don't descend too deep
            depth = safe_rel(dirpath, root).count(os.sep)
            if depth >= MAX_DEPTH:
                dirnames[:] = []
                continue
            # Skip hidden and dependency/venv noise (never holds a compose file)
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and d not in ("node_modules", "__pycache__",
                                         "site-packages", "venv", ".venv")]
            for fn in COMPOSE_NAMES:
                if fn in filenames:
                    found.append(os.path.join(dirpath, fn))
                    break
    return found

COMPOSE_VERSION = ""
DOCKER_COMPOSE_VERSION_TTL = 60.0
_DOCKER_COMPOSE_VERSION_CACHE: Optional[str] = None
_DOCKER_COMPOSE_VERSION_AT = 0.0
_COMPOSE_NORM_MEM: Dict[str, Dict[str, Any]] = {}
_COMPOSE_NORM_LOCK = threading.Lock()
COMPOSE_CACHE_MAX_FILES = 400


def compose_env_file_paths(text: str) -> List[str]:
    """Files referenced by `env_file:` (scalar, list, or object list)."""
    out: List[str] = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"^\s*env_file\s*:\s*(.*?)\s*$", line)
        if not m:
            continue
        rest = m.group(1)
        candidates: List[str] = []
        if rest.startswith("["):
            candidates = [p.strip() for p in rest.strip("[]").split(",")]
        elif rest:
            candidates = [rest]
        else:
            j = i + 1
            while j < len(lines):
                mm = re.match(r"^\s*-\s*(.+?)\s*$", lines[j])
                if not mm:
                    break
                candidates.append(mm.group(1))
                j += 1
        for cand in candidates:
            cand = cand.strip().strip('"').strip("'")
            mp = re.search(r"path\s*:\s*([^,}\s]+)", cand)
            if mp:
                cand = mp.group(1).strip('"').strip("'")
            if cand:
                out.append(cand)
    return out


def _compose_cache_key(compose_file: str) -> Optional[str]:
    """Stable key for an unchanged compose input, or None when caching is unsafe."""
    if not COMPOSE_CACHE_ENABLED:
        return None
    try:
        st = os.stat(compose_file)
    except OSError:
        return None                              # absent: never cache the error
    try:
        text = read_text_file(compose_file)
    except OSError:
        return None
    # include/extends pull in other files we cannot fingerprint cheaply.
    if re.search(r"^\s*-?\s*(include|extends)\s*:", text, re.M):
        return None
    workdir = os.path.dirname(os.path.abspath(compose_file)) or "."
    parts = [f"compose-cache-v{COMPOSE_CACHE_VERSION}",
             os.path.abspath(compose_file), COMPOSE_VERSION,
             str(st.st_mtime_ns), str(st.st_size)]
    env_files = [os.path.join(workdir, ".env")]
    for extra in compose_env_file_paths(text):
        env_files.append(extra if os.path.isabs(extra)
                         else os.path.join(workdir, os.path.expanduser(extra)))
    for env_path in env_files:
        try:
            est = os.stat(env_path)
            parts += [str(est.st_mtime_ns), str(est.st_size)]
        except OSError:
            parts.append("-")
    # Interpolation also reads the caller's environment; include only the
    # variables this file actually references (bounded, so unrelated env
    # changes do not bust the cache).
    for var in sorted(set(re.findall(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)", text)))[:80]:
        parts.append(f"{var}={os.environ.get(var, '')}")
    return hashlib.sha256("\0".join(parts).encode("utf-8", "replace")).hexdigest()


def _compose_cache_file(key: str) -> str:
    return os.path.join(COMPOSE_CACHE_DIR, key + ".json")


def _prune_compose_cache() -> None:
    try:
        names = [n for n in os.listdir(COMPOSE_CACHE_DIR) if n.endswith(".json")]
    except OSError:
        return
    if len(names) <= COMPOSE_CACHE_MAX_FILES:
        return
    paths = []
    for n in names:
        p = os.path.join(COMPOSE_CACHE_DIR, n)
        try:
            paths.append((os.path.getmtime(p), p))
        except OSError:
            pass
    for _mtime, p in sorted(paths)[:max(1, len(paths) - COMPOSE_CACHE_MAX_FILES + 50)]:
        try:
            os.unlink(p)
        except OSError:
            pass


def _compose_cache_read(compose_file: str) -> Optional[Dict[str, Any]]:
    key = _compose_cache_key(compose_file)
    if not key:
        return None
    with _COMPOSE_NORM_LOCK:
        hit = _COMPOSE_NORM_MEM.get(key)
    if hit is not None:
        return hit
    try:
        data = json.loads(read_text_file(_compose_cache_file(key)) or "{}")
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("key") != key:
        return None
    norm = data.get("norm")
    if not isinstance(norm, dict):
        return None
    with _COMPOSE_NORM_LOCK:
        _COMPOSE_NORM_MEM[key] = norm
    return norm


def _compose_cache_write(compose_file: str, norm: Dict[str, Any]) -> None:
    key = _compose_cache_key(compose_file)
    if not key:
        return
    with _COMPOSE_NORM_LOCK:
        _COMPOSE_NORM_MEM[key] = norm
    try:
        os.makedirs(COMPOSE_CACHE_DIR, mode=0o700, exist_ok=True)
        target = _compose_cache_file(key)
        tmp = target + f".{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"key": key, "norm": norm,
                       "at": time.strftime("%Y-%m-%dT%H:%M:%S")}, f)
        os.replace(tmp, target)
        _prune_compose_cache()
    except OSError:
        # a cache is an optimization; never fail the command for it
        pass


def normalize_compose(compose_file: str) -> Tuple[Optional[Dict[str, Any]],
                                                 Optional[Dict[str, Any]]]:
    """(normalized config, error dict). The error keeps docker's own words.

    Successful results are cached (in memory + on disk) keyed on the compose
    file, its .env and the compose plugin version, so an unchanged app costs
    zero subprocesses on the next refresh.
    """
    cached = _compose_cache_read(compose_file)
    if cached is not None:
        return cached, None
    workdir = os.path.dirname(compose_file)
    p = compose("-f", compose_file, "config", "--format", "json", cwd=workdir)
    if p.returncode != 0:
        return None, {
            "command": _cmd_text(["docker", "compose", "-f", compose_file,
                                  "config", "--format", "json"]),
            "cwd": workdir, "exit": p.returncode,
            "stdout": (p.stdout or "").strip(),
            "stderr": (p.stderr or "").strip(),
        }
    try:
        norm = json.loads(p.stdout or "{}")
    except json.JSONDecodeError as e:
        return None, {
            "command": _cmd_text(["docker", "compose", "-f", compose_file,
                                  "config", "--format", "json"]),
            "cwd": workdir, "exit": 0, "stdout": "",
            "stderr": f"invalid JSON: {e}",
        }
    if not isinstance(norm, dict):
        return None, {"command": "", "cwd": workdir, "exit": 0, "stdout": "",
                      "stderr": "compose config is not a JSON object"}
    _compose_cache_write(compose_file, norm)
    return norm, None


def compose_network_topology(norm: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """key -> {key, name, external, services, driver}. Effective name included."""
    out: Dict[str, Dict[str, Any]] = {}
    for key, d in (norm.get("networks") or {}).items():
        d = d or {}
        out[key] = {
            "key": key,
            "name": d.get("name") or key,
            "external": bool(d.get("external")),
            "driver": d.get("driver") or "",
            "services": [],
        }
    for svc, s in (norm.get("services") or {}).items():
        s = s or {}
        nets = s.get("networks")
        if isinstance(nets, dict):
            keys = list(nets)
        elif isinstance(nets, list):
            keys = list(nets)
        else:
            keys = []
        for k in keys:
            out.setdefault(k, {"key": k, "name": k, "external": False,
                               "driver": "", "services": []})
            out[k]["services"].append(svc)
    return out


def classify_compose_error(err: Dict[str, Any], compose_file: str = "") -> Tuple[str, List[str], str]:
    """(cause, fixes, extra detail) from docker compose config's stderr."""
    text = (err.get("stderr") or "") + "\n" + (err.get("stdout") or "")
    low = text.lower()
    if not compose_file:
        m = re.search(r"-f\s+(\S+)\s+config", err.get("command", ""))
        compose_file = m.group(1) if m else "<compose file>"
    fixes = [
        f"docker compose -f {shq(compose_file)} config   # reproduce",
        f"read {compose_file} around the reported line",
    ]
    m = re.search(r"yaml: line (\d+)", text)
    if m:
        return (f"YAML syntax error near line {m.group(1)}", fixes,
                f"check indentation, quotes and the `-` list markers near line {m.group(1)}")
    m = re.search(r"required variable ([A-Za-z_][A-Za-z0-9_]*) is missing a value", text)
    if m:
        var = m.group(1)
        envf = os.path.join(err.get("cwd") or ".", ".env")
        return (f"the compose file needs ${var} but it is not set",
                [f"add {var}=... to {envf} (never commit .env)",
                 f"or export {var}=... before running the tool",
                 *fixes],
                "compose reads the .env file next to the compose file")
    m = re.search(r"(?:network|Network) ([\w.-]+) declared as external, but could not be found", text)
    if m:
        return (f"external network '{m.group(1)}' does not exist",
                [f"docker network create {m.group(1)}",
                 f"{PROG} add-network <app>   # checks first, then fixes compose"],
                "this is a host prerequisite, not a YAML error")
    m = re.search(r"bind source path does not exist: (.+)", text)
    if m:
        return (f"bind mount source does not exist: {m.group(1).strip()}",
                [f"mkdir -p {shq(m.group(1).strip())}",
                 "or correct the host path in the compose file"], "")
    m = re.search(r"port is already allocated|address already in use", text, re.I)
    if m:
        return ("a host port is already in use",
                ["ss -ltnp | grep ':<port>'   # find the listener",
                 "change the published port or stop the other service"], "")
    m = re.search(r'depends on undefined service (["\w.-]+)', text)
    if m:
        return (f"depends_on references unknown service {m.group(1)}",
                ["fix the service name or add the missing service"], "")
    if "permission denied" in low:
        return ("a file or directory in the compose file is not readable",
                ["ls -l <the path named above>", "sudo chown -R ..."], "")
    if "no such file or directory" in low:
        return ("a referenced file is missing",
                ["check the paths in the compose file exist on this host"], "")
    return ("docker compose config rejected this file", fixes,
            "the raw stderr above is the authoritative message")

# =============================================================================
# CADDY DISCOVERY
# =============================================================================

def find_caddy_container(raw: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    for d in raw:
        image = ((d.get("Config") or {}).get("Image") or "").lower()
        if "caddy" in image:
            return d
    return None


def find_caddy_root(cli_root: Optional[str],
                    raw: Optional[List[Dict[str, Any]]] = None,
                    searched: Optional[List[str]] = None
                    ) -> Tuple[Optional[str], Optional[str]]:
    """Return (caddy_root, caddyfile_path); records every place it looked."""
    log = searched if searched is not None else []

    if cli_root:
        log.append(f"--caddy-root {cli_root}")
        cf = os.path.join(cli_root, "Caddyfile")
        return cli_root, cf if os.path.isfile(cf) else None

    raw = docker_containers_all() if raw is None else raw

    # 1. From a running caddy container's bind mounts (truth)
    for d in raw:
        image = ((d.get("Config") or {}).get("Image") or "").lower()
        if "caddy" not in image:
            continue
        cname = (d.get("Name") or "").lstrip("/")
        for m in (d.get("Mounts", []) or []):
            if m.get("Type") != "bind":
                continue
            src = m.get("Source", "")
            dst = m.get("Destination", "")
            if dst.endswith("Caddyfile") and src and os.path.isfile(src):
                # src is the file; the caddy root is its directory (not the
                # parent of the directory — that hid every sites-enabled file)
                root = os.path.dirname(src)
                log.append(f"caddy container {cname}: {src}")
                return root, src
            candidate = os.path.join(src, "Caddyfile") if src else ""
            if candidate and os.path.isfile(candidate):
                log.append(f"caddy container {cname}: {candidate}")
                return src, candidate
        log.append(f"caddy container {cname}: no bind-mounted Caddyfile")

    # 2. Standard location
    if os.path.isdir(CADDY_ROOT_DEFAULT):
        cf = os.path.join(CADDY_ROOT_DEFAULT, "Caddyfile")
        log.append(CADDY_ROOT_DEFAULT)
        if os.path.isfile(cf):
            return CADDY_ROOT_DEFAULT, cf

    # 3. Bounded find
    for root in ["/etc/caddy", *expand_roots(SERVICES_DIRS), *expand_roots(DATA_DIRS)]:
        if not os.path.isdir(root):
            continue
        log.append(f"{root} (recursive, depth 4)")
        for dirpath, dirnames, filenames in os.walk(root):
            depth = safe_rel(dirpath, root).count(os.sep)
            if depth >= 4:
                dirnames[:] = []
                continue
            if "Caddyfile" in filenames:
                return dirpath, os.path.join(dirpath, "Caddyfile")
    return None, None


def _caddy_lines(path: str) -> List[str]:
    try:
        text = read_text_file(path)
    except OSError:
        return []
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    out = []
    for line in text.splitlines():
        in_q = False
        q = ""
        keep = []
        for ch in line:
            if ch in ('"', "'"):
                if not in_q:
                    in_q, q = True, ch
                elif q == ch:
                    in_q = False
            if ch == "#" and not in_q:
                break
            keep.append(ch)
        out.append("".join(keep).strip())
    return out


_SKIP_BLOCK_WORDS = (
    "import ", "handle ", "route ", "reverse_proxy ", "respond ",
    "header ", "encode ", "root ", "try_files",
    "php_fastcgi", "tls ", "redir ", "rewrite ", "uri ",
    "request_body", "basic_auth", "basicauth", "bind ", "abort",
    "log ", "file_server ",
)


def parse_caddy_file(path: str) -> List[Tuple[str, str, str]]:
    """[(domain, upstream_host, port)] from simple site blocks.

    Skips global options, named snippets `(name)`, `import`, and directives
    so a snippet cannot masquerade as a site.
    """
    lines = _caddy_lines(path)
    result: List[Tuple[str, str, str]] = []
    seen = set()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line:
            i += 1
            continue
        low = line.lower()
        if line == "{" or line.startswith(("import ", "(", "@")) \
                or low == "log" or low == "file_server" \
                or low.startswith(_SKIP_BLOCK_WORDS):
            i += 1
            continue
        host = ""
        body_start = i + 1
        if line.endswith("{"):
            host = line[:-1].strip()
        elif body_start < len(lines) and lines[body_start] == "{":
            host = line
            body_start = i + 2
        if not host or "{" in host or "}" in host:
            i += 1
            continue
        # find the matching close brace for this block
        depth = 1
        j = body_start
        block: List[str] = []
        while j < len(lines) and depth > 0:
            ln = lines[j]
            depth += ln.count("{") - ln.count("}")
            if depth > 0:
                block.append(ln)
            j += 1
        domains = [h.strip().strip('"') for h in re.split(r"[,\s]+", host)
                   if h.strip()]
        for bl in block:
            if not bl.startswith("reverse_proxy"):
                continue
            rest = bl[len("reverse_proxy"):].strip()
            for tok in rest.split():
                if tok.startswith(("{", "/", "@", "{")):
                    continue
                target = tok.strip('"').strip("'")
                if target.startswith(("http://", "https://")):
                    target = re.sub(r"^https?://", "", target)
                if not target or "{" in target:
                    continue
                if ":" in target:
                    h, port = target.rsplit(":", 1)
                else:
                    h, port = target, "80"
                if not h or not port.isdigit():
                    continue
                for d_ in domains:
                    key = (d_, h, port)
                    if key not in seen:
                        seen.add(key)
                        result.append(key)
                break
        i = j
    return result


def collect_caddy_domains(caddy_root: Optional[str],
                          caddyfile: Optional[str]
                          ) -> List[Tuple[str, str, str, str, bool]]:
    """[(domain, upstream_host, upstream_port, source_file, inline)]."""
    entries: List[Tuple[str, str, str, str, bool]] = []
    if not caddyfile or not os.path.isfile(caddyfile):
        return entries

    try:
        top_text = read_text_file(caddyfile)
    except OSError:
        top_text = ""
    imports_sites = re.search(r"import\s+(?:\./)?(?:sites-enabled|sites)/\*",
                              top_text) is not None

    def add(domain, host, port, src, inline):
        key = (domain, host, port)
        if not any((e[0], e[1], e[2]) == key for e in entries):
            entries.append((domain, host, port, src, inline))

    if imports_sites and caddy_root:
        for sub in CADDY_SITES_SUBDIRS:
            d = os.path.join(caddy_root, sub)
            if not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                p = os.path.join(d, fn)
                if not os.path.isfile(p):
                    continue
                for d_, h, port in parse_caddy_file(p):
                    add(d_, h, port, p, False)
        # Site blocks may also live directly in the main Caddyfile.
        for d_, h, port in parse_caddy_file(caddyfile):
            add(d_, h, port, caddyfile, False)
    else:
        for d_, h, port in parse_caddy_file(caddyfile):
            add(d_, h, port, caddyfile, True)
    return entries

# =============================================================================
# RECONCILE
# =============================================================================

def build_inventory(caddy_root_cli: Optional[str], extra_services_roots: List[str]) -> Tuple[List[AppInfo], Dict[str, Any]]:
    ctx: Dict[str, Any] = {}
    # Discover (each of these raises a card on failure instead of pretending
    # the host is empty). They are independent reads, so run them together;
    # serial docker subprocesses were the largest fixed cost of a TUI refresh.
    services_roots = expand_roots(SERVICES_DIRS + extra_services_roots)
    with ThreadPoolExecutor(max_workers=6) as ex:
        f_projects = ex.submit(docker_compose_projects)
        f_networks = ex.submit(docker_network_list)
        f_compose_files = ex.submit(find_compose_files, services_roots)
        f_daemon = ex.submit(daemon_log_defaults)
        raw = docker_containers_all()

        def _search_caddy() -> Tuple[List[str], Optional[str], Optional[str],
                                     List[Tuple[str, str, str, str, bool]]]:
            found: List[str] = []
            root, cf = find_caddy_root(caddy_root_cli, raw, found)
            return found, root, cf, collect_caddy_domains(root, cf)

        f_caddy = ex.submit(_search_caddy)
        containers = inspect_containers(raw)
        projects = f_projects.result()
        net_infos = f_networks.result()
        compose_files = f_compose_files.result()
        daemon_log = f_daemon.result()
        searched, caddy_root, caddyfile, caddy_entries = f_caddy.result()
    caddy_ctr = find_caddy_container(raw)
    caddy_nets: List[str] = []
    caddy_mounts: List[str] = []
    caddy_name = ""
    caddy_state = ""
    if caddy_ctr:
        caddy_name = (caddy_ctr.get("Name") or "").lstrip("/")
        caddy_state = ((caddy_ctr.get("State") or {}).get("Status") or "")
        caddy_nets = list(((caddy_ctr.get("NetworkSettings") or {}).get("Networks") or {}).keys())
        caddy_mounts = [m.get("Destination") or "" for m in (caddy_ctr.get("Mounts") or [])]

    ctx.update({
        "caddy_root": caddy_root,
        "caddyfile": caddyfile,
        "caddy_entries": caddy_entries,
        "caddy_searched": searched,
        "caddy_container": caddy_name,
        "caddy_state": caddy_state,
        "caddy_nets": caddy_nets,
        "caddy_mounts": caddy_mounts,
        "network_infos": net_infos,
        "docker_nets": [n.name for n in net_infos],
        "resolved_upstreams": {},
        "compose_files": compose_files,
        "services_roots": services_roots,
        "daemon_log": daemon_log,
    })

    # Map upstream host -> domain(s) and source file
    upstream_map: Dict[str, List[Tuple[str, str, bool]]] = {}
    for d_, h, port, src, inline in caddy_entries:
        upstream_map.setdefault(h, []).append((d_, port, inline))

    # Build apps from compose projects first
    apps: Dict[str, AppInfo] = {}
    for pj in projects:
        name = pj.get("Name") or ""
        wd = pj.get("ConfigFiles", "")
        config_files = []
        if isinstance(wd, str):
            config_files = [x.strip() for x in wd.split(",") if x.strip()]
        elif isinstance(wd, list):
            config_files = wd
        workdir = os.path.dirname(config_files[0]) if config_files else None
        app = AppInfo(
            name=name,
            service_root=workdir,
            compose_file=config_files[0] if config_files else None,
            project_name=name,
        )
        apps[name] = app

    # Add compose files not covered by docker compose ls
    for cf in compose_files:
        workdir = os.path.dirname(cf)
        project = os.path.basename(workdir)
        # find by matching compose_file first
        if any(a.compose_file == cf for a in apps.values()):
            continue
        # If a project has same workdir, skip
        if any(a.service_root == workdir for a in apps.values()):
            continue
        apps[project] = AppInfo(
            name=project, service_root=workdir, compose_file=cf,
            project_name=project,
        )

    # Attach containers by project label
    for ci in containers:
        proj = ci.labels.get("com.docker.compose.project")
        workdir = ci.labels.get("com.docker.compose.project.working_dir")
        app = None
        if proj and proj in apps:
            app = apps[proj]
        elif workdir:
            for a in apps.values():
                if a.service_root == workdir:
                    app = a; break
        if app is None:
            # orphan container (project dir missing). Create a pseudo-app
            key = f"__orphan__{ci.name}"
            app = AppInfo(name=key, state="ORPHAN")
            apps[key] = app
        app.containers.append(ci)

    # Normalize compose per app (parallel: `docker compose config` is the
    # single most expensive read-only call; unchanged apps hit a cache).
    norm_targets = [a for a in apps.values()
                    if a.compose_file and os.path.isfile(a.compose_file)]
    norm_results: Dict[str, Tuple[Optional[Dict[str, Any]],
                                  Optional[Dict[str, Any]]]] = {}
    if len(norm_targets) > 1:
        workers = min(8, len(norm_targets))
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for target_app, res in zip(
                    norm_targets,
                    ex.map(lambda x: normalize_compose(x.compose_file or ""),
                           norm_targets)):
                norm_results[target_app.name] = res
    else:
        for target_app in norm_targets:
            norm_results[target_app.name] = normalize_compose(
                target_app.compose_file or "")

    for app in apps.values():
        if app.name in norm_results:
            norm, cerr = norm_results[app.name]
            if cerr:
                app.compose_error = cerr
                app.add_flag("BROKEN")
            else:
                nets = list((norm.get("networks") or {}).keys())
                app.networks = nets
                app.compose_services = (norm.get("services") or {})
                app.compose_networks = compose_network_topology(norm)
                app.compose_volumes = (norm.get("volumes") or {})
                declared = {v["name"] for v in app.compose_networks.values()}
                if DEFAULT_NET not in nets and DEFAULT_NET not in declared:
                    app.add_flag("NONSTD_NET")
        else:
            app.add_flag("NO_COMPOSE")

        # container-level net check (respect a compose network whose key is
        # caddy_net but whose effective name is something else)
        effective_default = DEFAULT_NET
        for v in (app.compose_networks or {}).values():
            if v.get("key") == DEFAULT_NET or v.get("name") == DEFAULT_NET:
                effective_default = v.get("name") or DEFAULT_NET
        for ci in app.containers:
            if effective_default not in ci.networks and DEFAULT_NET not in ci.networks:
                app.add_flag("NONSTD_NET")
                break

        # state derivation
        if not app.containers:
            if app.compose_file and os.path.isfile(app.compose_file):
                app.state = "DISABLED"
            else:
                app.state = "UNKNOWN"
        elif any(ci.state == "running" for ci in app.containers):
            app.state = "RUNNING"
        else:
            # exists but all exited
            app.state = "STOPPED"

        # data paths + DB/volume drift
        for ci in app.containers:
            for host, _dst in ci.bind_mounts:
                if not is_data_bind(host, _dst, ci.bind_rw.get(host, True)):
                    continue  # sockets, /etc, read-only config, files: not data
                if host and host not in app.data_paths:
                    app.data_paths.append(host)
                    if not host.startswith(STD_DATA_ROOT + os.sep) and host != STD_DATA_ROOT:
                        app.add_flag("DATA_OUTSIDE_DOCKDATA")
                if host:
                    owners = app.data_owners.setdefault(host, [])
                    if ci.name not in owners:
                        owners.append(ci.name)
            for vol, _dst in ci.named_volumes:
                app.add_flag(f"NAMED_VOLUME:{ci.name}:{vol}")
            if ci.is_db and ci.db_engine == "sqlite":
                if not ci.sqlite_files:
                    app.add_flag(f"SQLITE_UNKNOWN:{ci.name}")
                elif ci.named_volumes:
                    app.add_flag(f"SQLITE_IN_VOLUME:{ci.name}")

        # data inside project dir
        if app.service_root:
            for p in list(app.data_paths):
                if p.startswith(app.service_root + os.sep):
                    app.add_flag("DATA_INSIDE_PROJECT")

        # service dir nonstandard
        if app.service_root and not app.service_root.startswith(STD_SERVICE_ROOT + os.sep) and app.service_root != STD_SERVICE_ROOT:
            app.add_flag("NONSTD_DIR")

        # domains: match caddy upstream host -> container (truth) -> app
        host_map: Dict[str, Optional[ContainerInfo]] = {}
        for ci in app.containers:
            cs = app.compose_services.get(ci.service) or {}
            cands = {ci.name, ci.service, f"{app.name}_{ci.service}",
                     f"{app.name}-{ci.service}-1", f"{app.name}_{ci.service}_1",
                     str(cs.get("container_name") or "")}
            for c_ in cands:
                if c_:
                    host_map.setdefault(c_, ci)
        # compose service that has no container yet still counts as resolvable
        for svc in app.compose_services:
            host_map.setdefault(svc, None)

        for up, entries in upstream_map.items():
            if up not in host_map:
                continue
            ci = host_map[up]
            for d_, port, inline in entries:
                if d_ not in app.domains:
                    app.domains.append(d_)
                if ci is not None and d_ not in ci.domains:
                    ci.domains.append(d_)
                ctx["resolved_upstreams"][up] = (app.name, ci.name if ci else None, port)
                for entry in caddy_entries:
                    if entry[0] == d_ and entry[1] == up:
                        if entry[4]:
                            app.caddy_inline = True
                        if entry[3] not in app.caddy_site_files:
                            app.caddy_site_files.append(entry[3])
                        break

        if not app.domains and app.state == "RUNNING":
            app.add_flag("NO_DOMAIN")

    return list(apps.values()), ctx

# =============================================================================
# CHECKS  (read-only; feeds `list --problems` and `doctor`)
# =============================================================================

@dataclass
class Issue:
    sev: str        # "err" | "warn"
    code: str
    app: str
    msg: str
    hint: str = ""
    detail: str = ""

def _container_ports(ci: ContainerInfo) -> set:
    out = set()
    for p in ci.ports:
        right = p.split("->", 1)[1] if "->" in p else p
        num = right.split("/")[0]
        if num.isdigit():
            out.add(int(num))
    return out

def _host_ports(ci: ContainerInfo) -> List[int]:
    out = []
    if ci.state != "running":
        return out
    for p in ci.ports:
        if "->" not in p:
            continue
        host = p.split("->", 1)[0].rsplit(":", 1)[-1]
        if host.isdigit():
            out.append(int(host))
    return out

def _caddy_like(up: str) -> bool:
    """True if the upstream looks like a container name (not an external host)."""
    if not up or not re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", up):
        return False
    return "." not in up and up != "localhost"

def run_checks(apps: List[AppInfo], ctx: Dict[str, Any]) -> List[Issue]:
    issues: List[Issue] = []

    def add(sev: str, code: str, app: str, msg: str, hint: str = "",
            detail: str = ""):
        issues.append(Issue(sev, code, app, msg, hint, detail))

    entries = ctx.get("caddy_entries") or []
    resolved = ctx.get("resolved_upstreams") or {}
    caddy_nets = ctx.get("caddy_nets") or []
    docker_nets = ctx.get("docker_nets") or []
    ctr_index: Dict[str, ContainerInfo] = {ci.name: ci for a in apps for ci in a.containers}
    daemon_log = ctx.get("daemon_log") or {"rotates": False, "found": False,
                                           "driver": ""}

    # --- networks: compose-declared external networks, inspect-first ---
    available = ", ".join(sorted(docker_nets)) or "(none)"
    default_missing_handled = False
    for a in apps:
        topo = a.compose_networks or {}
        for key, n in topo.items():
            eff = n.get("name") or key
            if not n.get("external") or eff in docker_nets:
                continue
            svcs = n.get("services") or []
            near = nearest_network(eff, docker_nets, caddy_nets,
                                   allow_caddy_fallback=(eff == DEFAULT_NET))
            detail_lines = [
                f"compose key : {key}",
                f"services    : {', '.join(svcs) if svcs else '(no service names it explicitly)'}",
                f"available   : {available}",
            ]
            if near:
                detail_lines.append(
                    f"likely      : {near}"
                    + (" (caddy is attached)" if near in caddy_nets else ""))
            fixes = []
            if near:
                fixes.append(f"reuse: {PROG} add-network {a.name} --reuse {near}")
            fixes.append(f"create: docker network create {eff}")
            fixes.append(f"then: cd {shq(a.service_root or '.')} && docker compose up -d")
            add("err", "EXT_NET_MISSING", a.name,
                f"external network '{eff}' (compose key '{key}') does not exist",
                "  ·  ".join(fixes),
                detail="\n".join(detail_lines))
            if key == DEFAULT_NET or eff == DEFAULT_NET:
                default_missing_handled = True

    if DEFAULT_NET not in docker_nets and not default_missing_handled and entries:
        near = nearest_network(DEFAULT_NET, docker_nets, caddy_nets)
        fixes = []
        if near:
            fixes.append(f"reuse the existing '{near}' (set INVENTORY_NET={near}, or "
                         f"name it in compose)")
        fixes.append(f"create it: docker network create {DEFAULT_NET}")
        add("err", "NET_MISSING", "-",
            f"caddy config requires {DEFAULT_NET} but that network does not exist",
            "  ·  ".join(fixes),
            detail=f"available: {available}"
                   + (f"\nlikely: {near}" if near else ""))

    if caddy_nets and DEFAULT_NET not in caddy_nets:
        cname = ctx.get("caddy_container") or "<caddy-container>"
        add("err", "CADDY_NOT_ON_NET", "-",
            f"caddy container '{cname}' is on {', '.join(caddy_nets)} — not on {DEFAULT_NET}",
            f"docker network connect {DEFAULT_NET} {cname}",
            detail="caddy must share a network with every upstream it proxies")
    if caddy_nets and "/data" not in (ctx.get("caddy_mounts") or []):
        add("warn", "CADDY_DATA_VOLATILE", "-",
            "caddy has no /data mount — certificates are lost on recreate",
            "mount a bind dir at /data in the caddy compose service")

    if not ctx.get("caddyfile"):
        searched = ctx.get("caddy_searched") or []
        detail = "searched: " + ("; ".join(searched[:10]) if searched else "no paths recorded")
        cname = ctx.get("caddy_container")
        if cname:
            detail += (f"\ncaddy container '{cname}' is running but its /etc/caddy "
                       f"is not a host bind mount, so the file cannot be read")
        add("warn", "CADDY_NOT_FOUND", "-",
            "no Caddyfile found — domain / 502 checks are disabled",
            "pass --caddy-root /path/to/caddy (the dir containing the Caddyfile)",
            detail=detail)

    # --- caddy site <-> container ---
    known_upstreams = set(ctr_index)
    for a in apps:
        known_upstreams.update(a.compose_services or {})
    dom_count: Dict[str, int] = {}
    for d_, up, port, src, inline in entries:
        dom_count[d_] = dom_count.get(d_, 0) + 1
        hit = resolved.get(up)
        if hit:
            app_name, ctr_name, _p = hit
            ci = ctr_index.get(ctr_name or "")
            if ci is not None:
                if ci.networks and caddy_nets and not (set(ci.networks) & set(caddy_nets)):
                    add("err", "UPSTREAM_NOT_ON_CADDY_NET", app_name,
                        f"{d_} → {up}:{port} but {ci.name} is on {', '.join(ci.networks)}",
                        f"docker network connect {DEFAULT_NET} {ci.name}   "
                        f"# then persist it in the compose file",
                        detail=f"site file: {src}")
                cports = _container_ports(ci)
                if port.isdigit() and cports and int(port) not in cports:
                    add("warn", "PORT_MISMATCH", app_name,
                        f"{d_} → {up}:{port} but container listens on "
                        f"{', '.join(str(x) for x in sorted(cports))}",
                        f"fix {src} or the container port",
                        detail=f"published: {', '.join(ci.ports) or '(none)'}")
        elif _caddy_like(up):
            near = difflib.get_close_matches(up, sorted(known_upstreams), n=2,
                                             cutoff=0.6)
            hint = f"remove/repair {src}"
            if near:
                hint += f"  ·  did you mean: {', '.join(near)}?"
            add("err", "DANGLING_UPSTREAM", "-",
                f"{d_} → {up}:{port} — no such container or compose service",
                hint,
                detail=f"site file: {src}\nknown container/service names: "
                       f"{', '.join(sorted(known_upstreams)[:12]) or '(none)'}")

    for d_, n in dom_count.items():
        if n > 1:
            add("warn", "DUP_DOMAIN", "-",
                f"{d_} is declared {n} times (inline Caddyfile and/or sites-enabled)",
                "keep exactly one site block per domain")

    # --- per-app / per-container hygiene ---
    host_port_owner: Dict[int, str] = {}
    for a in apps:
        if a.compose_error:
            cause, fixes, extra = classify_compose_error(a.compose_error,
                                                         a.compose_file or "")
            add("err", "COMPOSE_INVALID", a.name,
                f"docker compose config failed: {a.compose_file}",
                "  ·  ".join(fixes[:3]),
                detail=cause + (f"\n{extra}" if extra else "")
                       + "\n\n" + first_lines(a.compose_error.get("stderr", ""), 12))
        running = [ci for ci in a.containers if ci.state == "running"]
        topo_default = next(
            (v for v in (a.compose_networks or {}).values()
             if v.get("key") == DEFAULT_NET or v.get("name") == DEFAULT_NET), None)
        if topo_default and running:
            eff = topo_default.get("name") or DEFAULT_NET
            not_on = [ci.name for ci in running
                      if eff not in ci.networks and DEFAULT_NET not in ci.networks]
            has_upstream = any(v[0] == a.name for v in resolved.values())
            if not_on and not has_upstream:
                add("err", "APP_NOT_ON_CADDY_NET", a.name,
                    f"{', '.join(not_on)} running but not attached to '{eff}'",
                    f"cd {shq(a.service_root or '.')} && docker compose up -d   "
                    f"# or: docker network connect {eff} {not_on[0]}",
                    detail="container networks: " + "; ".join(
                        f"{ci.name}={','.join(ci.networks) or '-'}"
                        for ci in a.containers))
        log_offenders: List[str] = []
        for ci in running:
            for hp in _host_ports(ci):
                if hp in host_port_owner and host_port_owner[hp] != ci.name:
                    add("err", "PORT_CONFLICT", a.name,
                        f"host port {hp} is bound by both {host_port_owner[hp]} and {ci.name}")
                host_port_owner[hp] = ci.name

            if ci.health == "unhealthy":
                add("err", "UNHEALTHY", a.name, f"{ci.name} reports unhealthy")
            st_t = _iso(ci.started) or 0
            young = st_t and (time.time() - st_t) < 300
            if ci.state == "restarting" or (ci.restarts and young):
                add("err", "RESTART_LOOP", a.name,
                    f"{ci.name} restarted {ci.restarts}x", "docker logs --tail 100 " + ci.name)
            if (ci.restart_policy or "no") == "no":
                add("warn", "NO_RESTART_POLICY", a.name,
                    f"{ci.name} has no restart policy — will not come back after reboot",
                    "add restart: unless-stopped")
            if ci.log_driver == "json-file" and "max-size" not in (ci.log_opts or {}):
                # Daemon-wide rotation makes a per-container warning wrong.
                if not daemon_log.get("rotates"):
                    log_offenders.append(ci.name)
            tag = ci.image.rsplit("/", 1)[-1]
            if "@sha256" not in ci.image and (":" not in tag or tag.endswith(":latest")):
                add("warn", "IMAGE_LATEST", a.name,
                    f"{ci.name} runs {ci.image} (unpinned tag)",
                    "pin a version tag or a digest")
            for v, _d in ci.named_volumes:
                add("warn", "NAMED_VOLUME", a.name,
                    f"{ci.name} stores data in volume '{v}'",
                    f"{PROG} migrate-vol {a.name}/{ci.name}")

        if log_offenders:
            where = (f"the daemon default ({daemon_log.get('driver') or 'json-file'}) "
                     f"has no max-size") if daemon_log.get("found") else \
                    "no daemon-wide rotation was found"
            add("warn", "LOG_NO_ROTATE", a.name,
                f"{len(log_offenders)} container(s) log via json-file without "
                f"rotation — can fill the disk",
                "set it once: daemon.json {\"log-driver\":\"json-file\","
                "\"log-opts\":{\"max-size\":\"10m\",\"max-file\":\"3\"}} "
                "(restart docker), or add logging.options.max-size per service",
                detail=f"containers: {', '.join(log_offenders)}\n"
                       f"daemon default: {where}\n"
                       f"daemon config: {daemon_log.get('path') or '(not found)'}")

        if running and not a.domains and any(_host_ports(ci) for ci in running):
            add("warn", "NO_SITE", a.name,
                "running with a published port but no caddy site",
                f"add sites-enabled/{a.label}.caddy")
        for svc, cfg_ in (a.compose_services or {}).items():
            if a.domains and not (cfg_ or {}).get("container_name"):
                add("warn", "NO_CONTAINER_NAME", a.name,
                    f"service '{svc}' has no container_name (caddy upstream relies on the "
                    f"default service alias)",
                    "set container_name to match the caddy upstream")

    free = free_space(STD_DATA_ROOT)
    total, used = 0, 0
    try:
        p = STD_DATA_ROOT if os.path.exists(STD_DATA_ROOT) else "/"
        du = shutil.disk_usage(p)
        total, used = du.total, du.used
    except Exception:
        pass
    if total:
        free_pct = 100.0 * (total - used) / total
        if free_pct < LOW_DISK_PCT:
            add("err", "LOW_DISK", "-",
                f"{STD_DATA_ROOT} is {free_pct:.0f}% free ({human_size(free)} left)")
    return issues

# =============================================================================
# RENDER
# =============================================================================

VIEW_ALIASES = {"full": "board", "compact": "board", "orphans": "stopped",
                "drift": "problems", "networks": "networks",
                "domains": "domains", "volumes": "volumes"}

def pick_view(args) -> str:
    if getattr(args, "view", None):
        return VIEW_ALIASES.get(args.view, args.view)
    for f in ("stopped", "problems", "volumes", "networks", "domains"):
        if getattr(args, f, False):
            return f
    return "board"

def render_list(apps: List[AppInfo], view: str, verbose: bool, ctx: Dict[str, Any],
                as_json: bool, wide: bool = False, issues: Optional[List["Issue"]] = None):
    issues = issues if issues is not None else run_checks(apps, ctx)
    apps = sorted(apps, key=lambda a: a.name.lower())
    measure = apps  # column widths come from the unfiltered set

    if view == "networks":
        return render_networks(apps, verbose, as_json, ctx)
    if view == "domains":
        return render_domains(apps, verbose, as_json)
    if view == "volumes":
        return render_volumes(apps, verbose, as_json)
    if view == "problems":
        bad = {i.app for i in issues if i.sev == "err"} | {i.app for i in issues if i.sev == "warn"}
        apps = [a for a in apps if a.name in bad or a.flags]
        issues = [i for i in issues if i.app in bad or i.app == "-"]
    if view == "stopped":
        apps = [a for a in apps if a.group != "RUNNING"]
        issues = [i for i in issues if i.app in {a.name for a in apps} or i.app == "-"]

    return render_apps(apps, view=view, verbose=verbose, as_json=as_json,
                       wide=wide, issues=issues, ctx=ctx, measure=measure)

def _iso(ts: str) -> Optional[float]:
    """Parse a docker inspect timestamp. docker always sends UTC with a Z;
    treat it as UTC or every uptime is off by the local offset."""
    if not ts or ts.startswith("0001-"):
        return None
    utc = ts.endswith("Z")
    s = re.sub(r"\.\d+", "", ts).rstrip("Z")
    try:
        import datetime
        dt = datetime.datetime.fromisoformat(s)
        if utc:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except Exception:
        return None

def _dur(sec: float) -> str:
    if sec < 60:
        return f"{int(sec)}s"
    if sec < 3600:
        return f"{int(sec // 60)}m"
    if sec < 86400:
        return f"{int(sec // 3600)}h"
    return f"{int(sec // 86400)}d"

def _uptime(ci: ContainerInfo) -> str:
    if ci.state == "running":
        t = _iso(ci.started)
        return f"up {_dur(time.time() - t)}" if t else "up"
    if ci.state == "restarting":
        return f"restarting x{ci.restarts}" if ci.restarts else "restarting"
    if ci.state == "paused":
        return "paused"
    if ci.state == "created":
        return "created"
    t = _iso(ci.finished)
    return f"{ci.state} {_dur(time.time() - t)}" if t else ci.state

def _health(ci: ContainerInfo) -> str:
    if ci.state != "running":
        return f"exit {ci.exit_code}" if ci.exit_code not in (None, 0) else "-"
    if ci.health:
        return {"healthy": "ok", "unhealthy": "unhealthy",
                "starting": "starting"}.get(ci.health, ci.health)
    return f"ok x{ci.restarts}" if ci.restarts else "-"

def _ports(ci: ContainerInfo) -> str:
    pub = [p for p in ci.ports if "->" in p]
    if not pub:
        return "-"
    p = pub[0]
    host, rest = p.split("->", 1)
    host = host.replace("0.0.0.0:", ":").replace("[::]:", ":").replace(":::", ":")
    out = f"{host}→{rest.split('/')[0]}"
    return out + (f" +{len(pub) - 1}" if len(pub) > 1 else "")

def _app_type(ci: ContainerInfo) -> str:
    for tok in reversed(ci.name.split("_")):
        if tok in APP_TYPES:
            return tok
    return ci.service

def _vol_cell(ci: ContainerInfo, verbose: bool) -> str:
    if ci.named_volumes:
        if verbose:
            return f"VOL {size_str(volume_size(ci.named_volumes[0][0]))} ⚠"
        return f"VOL{' +' + str(len(ci.named_volumes) - 1) if len(ci.named_volumes) > 1 else ''} ⚠"
    if ci.bind_mounts:
        return "bind"
    return "-"

def render_apps(apps: List[AppInfo], view: str, verbose: bool, as_json: bool,
                wide: bool = False, issues: Optional[List["Issue"]] = None,
                ctx: Optional[Dict[str, Any]] = None,
                measure: Optional[List[AppInfo]] = None):
    issues = issues or []
    if as_json:
        out = []
        for a in apps:
            out.append({
                "name": a.name,
                "state": a.state,
                "group": a.group,
                "service_root": a.service_root,
                "compose_file": a.compose_file,
                "networks": a.networks,
                "domains": a.domains,
                "caddy_site_files": a.caddy_site_files,
                "data": a.data_paths if view != "compact" else None,
                "flags": a.flags,
                "compose_error": a.compose_error,
                "compose_networks": a.compose_networks,
                "issues": [{"sev": i.sev, "code": i.code, "msg": i.msg,
                            "hint": i.hint, "detail": i.detail}
                           for i in issues if i.app == a.name],
                "containers": [
                    {
                        "name": ci.name, "service": ci.service, "image": ci.image,
                        "state": ci.state, "ports": ci.ports, "networks": ci.networks,
                        "bind_mounts": ci.bind_mounts,
                        "named_volumes": ci.named_volumes,
                        "is_db": ci.is_db, "db_engine": ci.db_engine,
                        "sqlite_files": ci.sqlite_files,
                        "health": ci.health, "restarts": ci.restarts,
                        "started": ci.started, "exit_code": ci.exit_code,
                        "restart_policy": ci.restart_policy,
                        "domains": ci.domains,
                    } for ci in a.containers
                ],
            })
        print(json.dumps(out, indent=2))
        return

    if not apps:
        print("(nothing to show)")
        return

    # ---- build rows (all apps) so columns align across the whole board ----
    groups: List[Tuple[str, List[AppInfo]]] = []
    order = ["RUNNING", "NOT RUNNING", "BROKEN", "DISABLED", "UNMANAGED"]
    for g in order:
        rows = [a for a in apps if a.group == g]
        if rows:
            groups.append((g, rows))

    def app_issues(a: AppInfo) -> List["Issue"]:
        return [i for i in issues if i.app == a.name]

    def app_sev(a: AppInfo) -> str:
        ii = app_issues(a)
        return "err" if any(i.sev == "err" for i in ii) else ("warn" if ii else "")

    cells = []
    for a in (measure if measure is not None else apps):
        for ci in a.containers:
            cells.append((a, ci))
    w = {"type": 4, "name": 8, "up": 5, "hl": 5, "ports": 5, "nets": 8, "caddy": 5, "vol": 3}
    for _a, ci in cells:
        nets = ",".join(ci.networks) or "-"
        cad = ",".join(ci.domains) or "-"
        w["type"] = max(w["type"], len(_app_type(ci)))
        w["name"] = max(w["name"], len(ci.name))
        w["up"] = max(w["up"], len(_uptime(ci)))
        w["hl"] = max(w["hl"], len(_health(ci)))
        w["ports"] = max(w["ports"], len(_ports(ci)))
        w["nets"] = max(w["nets"], len(nets) if wide else min(len(nets), 18))
        w["caddy"] = max(w["caddy"], len(cad) if wide else min(len(cad), 28))
        w["vol"] = max(w["vol"], len(_vol_cell(ci, verbose)))

    # ---- header ----
    total = len(apps)
    by = {g: len(r) for g, r in groups}
    counts = " · ".join(f"{by[g]} {g.lower()}" for g in order if g in by)
    print(f"{C.B}{total} apps · {counts}{C.R}")
    croot = (ctx or {}).get("caddy_root")
    cfile = (ctx or {}).get("caddyfile") or ""
    if cfile:
        nsite = len((ctx or {}).get("caddy_entries") or [])
        print(f"{C.DIM}caddy {cfile} · {nsite} sites · net {DEFAULT_NET}{C.R}")
    elif croot:
        print(f"{C.YEL}caddy root {croot} has no Caddyfile · net {DEFAULT_NET}{C.R}")
    else:
        looked = "; ".join((ctx or {}).get("caddy_searched") or [])[:160]
        print(f"{C.YEL}no Caddyfile found{C.R} {C.DIM}(looked at: {looked or 'no paths'}){C.R}")
        print(f"{C.DIM}  pass --caddy-root /path/to/caddy; domain/502 checks are off{C.R}")
    print()

    def trunc(s: str, n: int) -> str:
        return s if wide or len(s) <= n else s[:max(0, n - 1)] + "…"

    for g, rows in groups:
        gcol = {"RUNNING": C.GRN, "NOT RUNNING": C.YEL, "BROKEN": C.RED,
                "DISABLED": C.DIM, "UNMANAGED": C.MAG}.get(g, "")
        print(f"{gcol}{C.B}{g}{C.R} " + "─" * 40)
        for a in rows:
            sev = app_sev(a)
            dot = {"err": f"{C.RED}✘{C.R}", "warn": f"{C.YEL}⚠{C.R}", "": "·"}[sev]
            root = a.service_root or "-"
            print(f"  {dot} {C.B}{a.label}{C.R}  {C.DIM}{root}{C.R}")
            if not a.containers:
                why = "compose exists, never started" if a.group == "DISABLED" else a.state.lower()
                print(f"        {C.DIM}(no containers — {why}){C.R}")
            for ci in a.containers:
                nets = ",".join(ci.networks) or "-"
                eff = DEFAULT_NET
                for v in (a.compose_networks or {}).values():
                    if v.get("key") == DEFAULT_NET or v.get("name") == DEFAULT_NET:
                        eff = v.get("name") or DEFAULT_NET
                ncol = C.GRN if (DEFAULT_NET in ci.networks or eff in ci.networks) else C.YEL
                state_col = C.DIM if ci.state != "running" else ""
                print("    "
                      f"{_app_type(ci):<{w['type']}}  "
                      f"{state_col}{ci.name:<{w['name']}}{C.R}  "
                      f"{_uptime(ci):<{w['up']}}  "
                      f"{_health(ci):<{w['hl']}}  "
                      f"{_ports(ci):<{w['ports']}}  "
                      f"{ncol}{trunc(nets, w['nets']):<{w['nets']}}{C.R}  "
                      f"{trunc(','.join(ci.domains) or '-', w['caddy']):<{w['caddy']}}  "
                      f"{_vol_cell(ci, verbose)}".rstrip())
                if verbose:
                    print(f"        {C.DIM}{ci.image}{C.R}")
                    for h, d in ci.bind_mounts:
                        print(f"        bind  {h} → {d}")
                    for v, d in ci.named_volumes:
                        print(f"        {C.YEL}vol   {v} ({size_str(volume_size(v))}) → {d}{C.R}")
                    for sf in ci.sqlite_files:
                        print(f"        sqlite {sf}")
                    print(f"        {C.DIM}restart={ci.restart_policy or 'no'} log={ci.log_driver or '-'}{C.R}")
            # per-app notes: why it is not running / what is wrong
            for ci in a.containers:
                if ci.state != "running":
                    why = f"exit code {ci.exit_code}" if ci.exit_code not in (None, 0) else ci.state
                    why += " · no restart policy" if (ci.restart_policy or "no") == "no" else ""
                    print(f"        {C.DIM}↳ {ci.name}: {why}{C.R}")
            for i in app_issues(a)[:4]:
                col = C.RED if i.sev == "err" else C.YEL
                mark = "✘" if i.sev == "err" else "⚠"
                print(f"        {col}{mark} {i.code}{C.R}  {i.msg}")
                if i.hint:
                    hlines = i.hint.splitlines()
                    print(f"          {C.DIM}→ {hlines[0]}{C.R}")
                    for hl in hlines[1:]:
                        print(f"            {C.DIM}{hl}{C.R}")
        print()

    host = [i for i in issues if i.app == "-"]
    if host:
        print(f"{C.B}HOST{C.R} " + "─" * 36)
        for i in host:
            col = C.RED if i.sev == "err" else C.YEL
            mark = "✘" if i.sev == "err" else "⚠"
            print(f"  {col}{mark} {i.code}{C.R}  {i.msg}")
            if i.hint:
                hlines = i.hint.splitlines()
                print(f"      {C.DIM}→ {hlines[0]}{C.R}")
                for hl in hlines[1:]:
                    print(f"        {C.DIM}{hl}{C.R}")
            if verbose and i.detail:
                for dl in i.detail.splitlines():
                    print(f"      {C.DIM}{dl}{C.R}")
        print()


def color_state(s: str) -> str:
    m = {
        "RUNNING": C.GRN, "STOPPED": C.YEL, "DISABLED": C.DIM,
        "ORPHAN": C.MAG, "BROKEN": C.RED, "UNKNOWN": C.DIM,
    }
    return f"{m.get(s, '')}{s}{C.R}"

def render_networks(apps: List[AppInfo], verbose: bool, as_json: bool,
                    ctx: Optional[Dict[str, Any]] = None):
    data: Dict[str, List[str]] = {}
    for a in apps:
        for ci in a.containers:
            for n in ci.networks:
                data.setdefault(n, []).append(f"{a.name}/{ci.name}")
    ctx = ctx or {}
    caddy_nets = ctx.get("caddy_nets") or []
    docker_nets = ctx.get("docker_nets") or []
    drivers = {n.name: n.driver for n in (ctx.get("network_infos") or [])}
    declared: Dict[str, Dict[str, Any]] = {}
    for a in apps:
        for key, n in (a.compose_networks or {}).items():
            eff = n.get("name") or key
            d = declared.setdefault(eff, {"key": key, "external": n.get("external"),
                                          "services": [], "apps": []})
            for s in n.get("services") or []:
                d["services"].append(f"{a.name}/{s}")
            if a.name not in d["apps"]:
                d["apps"].append(a.name)
    missing = [n for n, d in declared.items()
               if d.get("external") and n not in docker_nets]
    if as_json:
        print(json.dumps({
            "caddy_on": caddy_nets,
            "available": [{"name": n, "driver": drivers.get(n, ""),
                           "exists": True} for n in docker_nets],
            "declared": declared,
            "missing": missing,
            "networks": data,
        }, indent=2))
        return
    print(f"{C.B}NETWORK → MEMBERS{C.R}")
    if caddy_nets:
        print(f"  {C.DIM}caddy container is on: {', '.join(caddy_nets)}{C.R}")
    elif ctx.get("caddy_container"):
        print(f"  {C.YEL}caddy container has no networks?{C.R}")
    if docker_nets:
        print(f"\n{C.B}AVAILABLE{C.R} {C.DIM}(docker network ls){C.R}")
        for n in sorted(docker_nets):
            tag = f" {C.GRN}[caddy]{C.R}" if n in caddy_nets else ""
            drv = f" {C.DIM}{drivers.get(n, '')}{C.R}" if drivers.get(n) else ""
            print(f"  - {C.B}{n}{C.R}{drv}{tag}")
    else:
        print(f"{C.YEL}(docker network ls returned no networks){C.R}")
    if declared:
        print(f"\n{C.B}DECLARED BY APPS{C.R}")
        for n in sorted(declared):
            d = declared[n]
            flag = f" {C.RED}MISSING{C.R}" if n in missing else f" {C.GRN}ok{C.R}"
            ext = "external" if d.get("external") else "project"
            print(f"  - {C.B}{n}{C.R} {C.DIM}({ext}; key {d['key']}){C.R}{flag}")
            print(f"      apps: {', '.join(d['apps'])}")
            if d["services"]:
                print(f"      services: {', '.join(d['services'])}")
            if n in missing:
                near = nearest_network(n, docker_nets, caddy_nets,
                                       allow_caddy_fallback=(n == DEFAULT_NET))
                print(f"      {C.YEL}fix: docker network create {n}{C.R}"
                      + (f"  {C.DIM}or reuse '{near}'{C.R}" if near else ""))
    if not data:
        print(f"\n{C.DIM}(no container networks — nothing is running){C.R}")
        return
    print(f"\n{C.B}MEMBERS{C.R}")
    for n in sorted(data):
        if n in caddy_nets:
            tag = f" {C.GRN}(reachable from caddy){C.R}"
        elif n == DEFAULT_NET:
            tag = f" {C.GRN}(caddy net){C.R}"
        else:
            tag = f" {C.YEL}(NOT reachable from caddy){C.R}"
        if n not in docker_nets:
            tag += f" {C.RED}(missing from docker network ls!){C.R}"
        print(f"- {C.B}{n}{C.R}{tag}")
        for m in sorted(data[n]):
            print(f"    {m}")
        if verbose:
            print(f"    {C.DIM}{len(data[n])} container(s){C.R}")

def render_domains(apps: List[AppInfo], verbose: bool, as_json: bool):
    rows = []
    for a in apps:
        for ci in a.containers:
            for d in ci.domains:
                rows.append((d, a.name, ci.name, ci.state, ci.networks))
        for d in a.domains:
            if not any(r[0] == d for r in rows):
                rows.append((d, a.name, "(no container)", a.state, []))
    if as_json:
        print(json.dumps([{"domain": d, "app": a, "container": c, "state": s}
                          for d, a, c, s, _n in rows], indent=2))
        return
    if not rows:
        print("(no domains found)")
        return
    print(f"{C.B}{'DOMAIN':<36} {'APP':<18} {'CONTAINER':<24} STATE{C.R}")
    for d, a, c, s, nets in sorted(rows):
        warn = "" if (DEFAULT_NET in nets or not nets) else f" {C.YEL}no {DEFAULT_NET}{C.R}"
        print(f"{d:<36} {a:<18} {c:<24} {color_state(s)}{warn}")
        if verbose:
            print(f"  {C.DIM}container nets: {', '.join(nets) or '-'}{C.R}")

def render_volumes(apps: List[AppInfo], verbose: bool, as_json: bool):
    rows = []
    seen: Dict[str, List[str]] = {}
    for a in apps:
        for ci in a.containers:
            for v, d in ci.named_volumes:
                seen.setdefault(v, []).append(f"{a.name}/{ci.name}")
    free = free_space(STD_DATA_ROOT)
    for a in apps:
        for ci in a.containers:
            for v, d in ci.named_volumes:
                size = volume_size(v)
                target = os.path.join(STD_DATA_ROOT, a.name, ci.name)
                blockers = []
                if len(seen.get(v, [])) > 1:
                    blockers.append("SHARED")
                if os.path.isdir(target) and os.listdir(target):
                    blockers.append("TARGET_NOT_EMPTY")
                if free and size and size > 0 and free < size * 1.15:
                    blockers.append("LOW_DISK")
                rows.append({
                    "app": a.name, "container": ci.name,
                    "volume": v, "target": d,
                    "size": size if size >= 0 else None,
                    "engine": ci.db_engine or "",
                    "suggested_target": target,
                    "used_by": seen.get(v, []),
                    "ready": not blockers, "blockers": blockers,
                })
    if as_json:
        print(json.dumps(rows, indent=2))
        return
    if not rows:
        print(f"{C.GRN}(no named volumes — everything is already a bind mount){C.R}")
        return
    print(f"{C.B}{'APP':<16} {'CONTAINER':<24} {'VOLUME':<26} {'SIZE':>8}  {'ENGINE':<9} {'READY':<6} BIND TO{C.R}")
    for r in rows:
        ok = f"{C.GRN}yes{C.R}" if r["ready"] else f"{C.YEL}no{C.R}"
        print(f"{r['app']:<16} {r['container']:<24} {r['volume']:<26} "
              f"{size_str(r['size']):>8}  {(r['engine'] or '-'):<9} {ok:<6} {r['suggested_target']}")
        if not r["ready"]:
            print(f"    {C.YEL}blocked: {', '.join(r['blockers'])}{C.R}")
            if len(r["used_by"]) > 1:
                print(f"    {C.DIM}used by: {', '.join(r['used_by'])}{C.R}")
        if verbose:
            print(f"    {C.DIM}currently at {r['target']} inside the container{C.R}")
    print(f"\n{C.DIM}convert: {PROG} migrate-vol <app>/<container> [--vol=NAME] --yes{C.R}")

def free_space(path: str) -> int:
    p = path or "/"
    while p and not os.path.exists(p):
        p = os.path.dirname(p)
    try:
        return shutil.disk_usage(p).free
    except Exception:
        return 0

def size_str(n: int) -> str:
    return "?" if n is None or n < 0 else human_size(n)


_VOL_SIZE_CACHE: Optional[Dict[str, int]] = None


def _parse_docker_size(s: str) -> int:
    m = re.match(r"^([0-9.]+)\s*([kKmMgGtTpP]?)[bB]?$", s.strip())
    if not m:
        return -1
    n = float(m.group(1))
    unit = m.group(2).lower()
    mult = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3,
            "t": 1024 ** 4, "p": 1024 ** 5}[unit]
    return int(n * mult)


def _volume_sizes_from_system_df() -> Dict[str, int]:
    global _VOL_SIZE_CACHE
    if _VOL_SIZE_CACHE is not None:
        return _VOL_SIZE_CACHE
    out: Dict[str, int] = {}
    try:
        p = docker("system", "df", "-v")
        in_vol = False
        for line in (p.stdout or "").splitlines():
            if line.startswith("Local Volumes space usage:"):
                in_vol = True
                continue
            if not in_vol:
                continue
            if not line.strip():
                break
            if line.startswith("VOLUME NAME"):
                continue
            parts = line.split()
            if len(parts) >= 2:
                out[parts[0]] = _parse_docker_size(parts[-1])
    except ToolError:
        pass
    _VOL_SIZE_CACHE = out
    return out


_VOL_SIZE_EXACT: Dict[str, int] = {}


def volume_size(volname: str, allow_pull: bool = False,
                exact: Optional[bool] = None) -> int:
    """Bytes used, or -1 when unknown.

    Cheap by default: one `docker system df -v` for every volume, no per-volume
    `docker volume inspect` and no host `du` walk. `exact=True` (implied by
    `allow_pull=True`) asks docker's mountpoint and walks it — only where a
    real number is required (migrate free-space check, export payload size).
    """
    if exact is None:
        exact = bool(allow_pull)
    if volname in _VOL_SIZE_EXACT:
        return _VOL_SIZE_EXACT[volname]
    df = _volume_sizes_from_system_df()
    if volname in df and df[volname] >= 0:
        _VOL_SIZE_EXACT[volname] = df[volname]
        return df[volname]
    if not exact:
        return -1
    try:
        p = docker("volume", "inspect", volname, "--format", "{{.Mountpoint}}")
        if p.returncode == 0:
            mp = p.stdout.strip()
            if mp and os.path.isdir(mp):
                n = du_size(mp)
                if n:
                    _VOL_SIZE_EXACT[volname] = n
                    return n
    except ToolError:
        pass
    if allow_pull and ensure_alpine():
        p = docker("run", "--rm", "-v", f"{volname}:/v:ro", ALPINE_IMAGE,
                   "du", "-sk", "/v")
        try:
            n = int((p.stdout or "0").split()[0]) * 1024
            _VOL_SIZE_EXACT[volname] = n
            return n
        except (ValueError, IndexError):
            return -1
    return -1

# =============================================================================
# DOCTOR
# =============================================================================

def _print_issue(i: "Issue", indent: str = "    "):
    col = C.RED if i.sev == "err" else C.YEL
    mark = "✘" if i.sev == "err" else "⚠"
    print(f"{indent}{col}{mark} {i.code}{C.R}  {i.msg}")
    if i.hint:
        hlines = i.hint.splitlines()
        print(f"{indent}   {C.DIM}→ {hlines[0]}{C.R}")
        for hl in hlines[1:]:
            print(f"{indent}     {C.DIM}{hl}{C.R}")
    if i.detail:
        for dl in i.detail.splitlines():
            print(f"{indent}     {C.DIM}{dl}{C.R}")


ISSUE_EXPLAIN: Dict[str, str] = {
    "DANGLING_UPSTREAM": "Caddy sends traffic to a name that no container or compose service answers — visitors get 502.",
    "UPSTREAM_NOT_ON_CADDY_NET": "Caddy and the app are on different Docker networks, so Caddy cannot reach it.",
    "CADDY_NOT_ON_NET": "The Caddy container is not attached to the shared network the rest of the apps use.",
    "NET_MISSING": "A network the compose/caddy setup expects does not exist on this host yet.",
    "EXT_NET_MISSING": "Compose declares an external (already-managed) network that is absent.",
    "APP_NOT_ON_CADDY_NET": "The app declares the shared network but its running containers are attached elsewhere.",
    "COMPOSE_INVALID": "docker compose config rejects this file; the app cannot start until the YAML/env problem is fixed.",
    "CADDY_NOT_FOUND": "No Caddyfile was found, so domain checks are skipped (Caddy may not be installed here).",
    "PORT_CONFLICT": "Two containers publish the same host port; the second one cannot start properly.",
    "UNHEALTHY": "Docker's health check for the container is failing — it is running but not ready.",
    "RESTART_LOOP": "The container keeps restarting, usually because of a bad config, missing data or a crashed process.",
    "LOW_DISK": "The data filesystem is nearly full; writes will start failing.",
    "CADDY_DATA_VOLATILE": "Caddy stores TLS certificates in the container filesystem; recreating it loses them.",
    "PORT_MISMATCH": "Caddy proxies a port the container does not seem to listen on.",
    "DUP_DOMAIN": "The same domain is declared twice; Caddy may pick the wrong site block.",
    "NO_SITE": "The app publishes a port but no Caddy site points a domain at it.",
    "NO_CONTAINER_NAME": "Caddy targets a fixed container name, but compose only creates a generated one.",
    "NO_RESTART_POLICY": "The container will not come back after a reboot or daemon restart.",
    "LOG_NO_ROTATE": "Logs grow forever and can eventually fill the disk; set max-size once (daemon or compose).",
    "IMAGE_LATEST": "An unpinned tag means a restart can silently pull a different version.",
    "NAMED_VOLUME": "Data lives inside a Docker volume, which is harder to back up/move than a normal folder.",
    "NO_DOMAIN": "The app is running but no domain is configured for it.",
    "NO_COMPOSE": "No compose file exists for this app; the tool cannot manage it safely.",
    "BROKEN": "The compose file is invalid (see COMPOSE_INVALID for the exact docker error).",
}


def cmd_doctor(args, ctx, apps):
    target = [a for a in apps if a.name == args.app] if args.app else apps
    if args.app and not target:
        return app_lookup_problem(apps, args.app, "doctor")
    issues = [i for i in run_checks(apps, ctx)
              if i.app in {a.name for a in target} | {"-"}]

    health = ctx.get("docker_health") or {}
    print(f"{C.B}== host =={C.R}")
    print(f"  docker : {health.get('server') or '(unknown)'}"
          f"   compose: {health.get('compose') or '(not found)'}")
    print(f"  caddy  : {ctx.get('caddyfile') or '(not found)'}")
    daemon_log = ctx.get("daemon_log") or daemon_log_defaults()
    if daemon_log.get("path"):
        print(f"  logs   : daemon default '{daemon_log.get('driver') or 'json-file'}'"
              + (" with rotation" if daemon_log.get("rotates") else " without rotation")
              + f"  ({daemon_log['path']})")
    if not ctx.get("caddyfile") and ctx.get("caddy_searched"):
        print(f"  looked : {'; '.join(ctx['caddy_searched'][:8])}")
    print(f"  nets   : {', '.join(ctx.get('docker_nets') or []) or '(none)'}")
    print()

    for a in target:
        print(f"{C.B}== {a.name} =={C.R}  state={color_state(a.state)}")
        if a.compose_file:
            print(f"  compose: {a.compose_file}")
        if a.service_root:
            print(f"  root:    {a.service_root}")
        if a.compose_error:
            cause, fixes, extra = classify_compose_error(a.compose_error,
                                                         a.compose_file or "")
            print(f"  {C.RED}compose config FAILED{C.R}: {cause}")
            for f in fixes:
                print(f"    → {f}")
            for ln in first_lines(a.compose_error.get("stderr", ""), 8).splitlines():
                print(f"    {C.DIM}{ln}{C.R}")
            if extra:
                print(f"    {C.DIM}{extra}{C.R}")
        if a.domains:
            print(f"  domains: {', '.join(a.domains)}")
        if a.caddy_site_files:
            print(f"  sites:   {', '.join(a.caddy_site_files)}")
        if a.data_paths:
            print("  data:")
            for p in a.data_paths:
                print(f"    - {p}")
        if a.service_root and os.path.isdir(a.service_root):
            gi = git_info(a.service_root)
            if gi:
                a.git = gi
                remote = display_url(gi.get("remote") or "(no origin)")
                dirty = (f"{gi.get('dirty')} changed file(s)"
                         if gi.get("dirty") is not None else "dirty: unknown")
                print(f"  git:     {remote}")
                print(f"           branch {gi.get('branch') or '?'} · "
                      f"commit {(gi.get('commit') or '?')[:12]} · {dirty}")
        mine = [i for i in issues if i.app == a.name]
        if mine or a.flags:
            print("  issues:")
            for i in mine:
                _print_issue(i, indent="    ")
            if not mine:
                for f in a.flags:
                    print(f"    {C.YEL}!{C.R} {f}  -> {suggest(f)}")
        else:
            print(f"  {C.GRN}no issues{C.R}")
        if getattr(args, "check_git", False) and a.git:
            print("  remote check:")
            ok = check_git_remote(a)
            print(f"    {C.GRN}reachable{C.R}" if ok else f"    {C.RED}unreachable{C.R}")
        print()
    host = [i for i in issues if i.app == "-"]
    if host and not args.app:
        print(f"{C.B}== host / caddy =={C.R}")
        for i in host:
            _print_issue(i, indent="    ")
        print()
    if getattr(args, "explain", False):
        seen = sorted({i.code for i in issues})
        if seen:
            print(f"{C.B}== what these issue codes mean =={C.R}")
            for code in seen:
                print(f"  {C.B}{code}{C.R}")
                print(f"    {ISSUE_EXPLAIN.get(code, 'no explanation recorded')}")
            print()
    if getattr(args, "strict", False) and any(i.sev == "err" for i in issues):
        return 1
    return 0

def suggest(flag: str) -> str:
    if flag.startswith("NAMED_VOLUME"):
        return f"run: {PROG} migrate-vol <app>/<container>  (verified volume -> bind)"
    if flag == "NONSTD_NET":
        return f"run: {PROG} add-network <app>"
    if flag == "NONSTD_DIR":
        return f"run: {PROG} move <app> --to=/opt/docker/<new>"
    if flag == "DATA_OUTSIDE_DOCKDATA":
        return f"run: {PROG} move <app> --data-to=/opt/dockdata/<app>"
    if flag == "DATA_INSIDE_PROJECT":
        return f"run: {PROG} move <app> --data-to=/opt/dockdata/<app>"
    if flag == "NO_DOMAIN":
        return f"add a caddy site or run `{PROG} add-network` + a caddy snippet"
    if flag == "NO_COMPOSE":
        return "add compose.yml to the project root"
    if flag == "BROKEN":
        return f"run `{PROG} doctor --app=<app>` for docker compose's own error"
    if flag.startswith("SQLITE_UNKNOWN"):
        return f"run: {PROG} migrate-vol <app>/<container>  (interactive)"
    if flag.startswith("SQLITE_IN_VOLUME"):
        return f"run: {PROG} migrate-vol <app>/<container>"
    return "(review manually)"


def app_lookup_problem(apps: List[AppInfo], name: str, action: str = "use") -> int:
    names = sorted(a.label for a in apps)
    close = difflib.get_close_matches(name, names, n=3, cutoff=0.5)
    fixes = []
    if close:
        fixes.append(f"did you mean: {', '.join(close)}?")
    fixes.append(f"{PROG} list --wide   # every app and its root")
    return report_problem(
        f"no app named '{name}'",
        fields=[("asked for", name),
                ("known apps", ", ".join(names[:20]) or "(none discovered)")],
        cause=f"'{name}' does not match any discovered docker compose project",
        fixes=fixes)


def container_lookup_problem(app: AppInfo, name: str) -> int:
    names = sorted(ci.name for ci in app.containers)
    close = difflib.get_close_matches(name, names, n=3, cutoff=0.5)
    fixes = []
    if close:
        fixes.append(f"did you mean: {', '.join(close)}?")
    fixes.append(f"{PROG} doctor --app={shq(app.name)}")
    return report_problem(
        f"no container named '{name}' in app '{app.name}'",
        fields=[("app", app.name),
                ("containers", ", ".join(names) or "(none — the app never started)")],
        fixes=fixes)

# =============================================================================
# FILE OPS / SAFETY
# =============================================================================

def backup_file(path: str) -> Optional[str]:
    if not path or not os.path.exists(path):
        return None
    base = f"{path}.bak.{int(time.time())}"
    bak = base
    i = 2
    while os.path.exists(bak):
        bak = f"{base}-{i}"
        i += 1
    try:
        shutil.copy2(path, bak)
    except OSError as e:
        report_file_error(path, e, "back up (the rewrite was refused)")
        raise ToolError("cannot create a backup — refusing to modify the file",
                        fields=[("path", path), ("backup", bak),
                                ("error", getattr(e, "strerror", str(e)))],
                        fixes=["check permissions / free space on the parent directory"])
    return bak


def restore_file(path: str, bak: str):
    if not bak or not os.path.exists(bak):
        raise ToolError("cannot restore a file: the backup is gone",
                        fields=[("path", path), ("backup", bak or "(none)")],
                        cause="the *.bak file was deleted or never written",
                        fixes=["restore it from your own copy / git",
                               f"then re-run `{PROG} doctor`"])
    try:
        shutil.copy2(bak, path)
    except OSError as e:
        raise ToolError("cannot restore the backup — the file is in a mixed state",
                        fields=[("path", path), ("backup", bak),
                                ("error", getattr(e, "strerror", str(e)))],
                        fixes=[f"cp -a {shq(bak)} {shq(path)}   # as root",
                               "inspect both files before continuing"])


def diff_unified(path: str, new_content: str) -> str:
    try:
        old = read_text_file(path).splitlines(keepends=True)
    except OSError:
        old = []
    new = new_content.splitlines(keepends=True)
    return "".join(difflib.unified_diff(old, new, fromfile=f"a/{path}", tofile=f"b/{path}"))


def write_file_confirm(path: str, new_content: str, yes: bool, dry_run: bool) -> bool:
    diff = diff_unified(path, new_content)
    if not diff.strip():
        return True
    print(f"{C.DIM}--- proposed change to {path} ---{C.R}")
    print(diff)
    if dry_run:
        return True
    if not confirm("Apply this change?", default=False, yes=yes):
        return False
    bak = backup_file(path)
    try:
        write_text_file(path, new_content)
    except OSError as e:
        if bak:
            try:
                restore_file(path, bak)
            except ToolError as re_err:
                eprint(f"{C.RED}{re_err.title}{C.R}")
        report_file_error(path, e, "write")
        return False
    print(f"  wrote {path}" + (f" (backup: {bak})" if bak else " (new file)"))
    return True

# =============================================================================
# MIGRATE DB
# =============================================================================

def alpine_available() -> bool:
    p = docker("image", "inspect", ALPINE_IMAGE)
    return p.returncode == 0


_ALPINE_TRIED: Optional[bool] = None
_ALPINE_OK: bool = False


def ensure_alpine(allow_pull: bool = True) -> bool:
    global _ALPINE_TRIED, _ALPINE_OK
    if _ALPINE_TRIED is not None:
        return _ALPINE_OK
    if alpine_available():
        _ALPINE_TRIED, _ALPINE_OK = True, True
        return True
    if not allow_pull:
        return False
    _ALPINE_TRIED = True
    p = docker("pull", ALPINE_IMAGE)
    if p.returncode != 0:
        report_problem(
            f"cannot pull the helper image {ALPINE_IMAGE}",
            fields=[("command", f"docker pull {ALPINE_IMAGE}"),
                    ("error", first_line(p.stderr))],
            cause="the copy/verify step needs a tiny shell image on this host",
            fixes=[f"docker pull {ALPINE_IMAGE}",
                   "fix registry access / `docker login` if it is private",
                   "or set INVENTORY_ALPINE_IMAGE=<a mirrored image>",
                   "without it, volume verification cannot run"])
        return False
    _ALPINE_OK = True
    return True


def copy_volume_to_host(volname: str, target_dir: str) -> bool:
    try:
        os.makedirs(target_dir, exist_ok=True)
    except OSError as e:
        report_file_error(target_dir, e, "create the bind directory")
        return False
    # Try alpine copy first
    if ensure_alpine():
        p = docker("run", "--rm",
                   "-v", f"{volname}:/from:ro",
                   "-v", f"{target_dir}:/to",
                   ALPINE_IMAGE,
                   "sh", "-c", "cp -a /from/. /to/ && sync")
        if p.returncode == 0:
            return True
        eprint(f"{C.YEL}alpine copy failed; falling back to docker cp{C.R}")
        eprint(f"  {C.DIM}{first_line(p.stderr)}{C.R}")
    # Fallback: create a temp container from the volume and docker cp
    p = docker("create", "--name", f"_inv_tmp_{int(time.time())}",
               "-v", f"{volname}:/from:ro", ALPINE_IMAGE, "true")
    if p.returncode != 0:
        report_problem(
            f"cannot copy volume '{volname}'",
            fields=[("from", volname), ("to", target_dir),
                    ("command", f"docker create -v {volname}:/from:ro {ALPINE_IMAGE}"),
                    ("error", first_line(p.stderr))],
            cause="neither the alpine copy nor the docker-cp fallback could start",
            fixes=[f"docker volume inspect {volname}",
                   f"docker pull {ALPINE_IMAGE}",
                   f"df -h {shq(os.path.dirname(target_dir))}"])
        return False
    cname = (p.stdout or "").strip()
    try:
        cp = docker("cp", f"{cname}:/from/.", target_dir)
        if cp.returncode != 0:
            report_problem(
                f"docker cp failed for volume '{volname}'",
                fields=[("container", cname), ("to", target_dir),
                        ("error", first_line(cp.stderr))],
                cause="the container could not be read, or the target is full/permission-denied",
                fixes=[f"docker cp {cname}:/from/. {shq(target_dir)}   # by hand",
                       f"df -h {shq(target_dir)}"])
            return False
    finally:
        docker("rm", "-f", cname)
    return True

def chown_recursive(path: str, uid: int, gid: int) -> bool:
    try:
        for root, dirs, files in os.walk(path):
            os.chown(root, uid, gid)
            for f in files:
                try:
                    os.chown(os.path.join(root, f), uid, gid)
                except OSError:
                    pass
        return True
    except PermissionError:
        # try via docker
        if ensure_alpine():
            p = docker("run", "--rm", "-v", f"{path}:/to",
                       ALPINE_IMAGE, "chown", "-R", f"{uid}:{gid}", "/to")
            return p.returncode == 0
        return False
    except Exception:
        return False

def _container_diag(container_name: str, tail: int = 30) -> str:
    parts = []
    try:
        p = docker("inspect", "--format",
                   "{{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}"
                   "{{else}}-{{end}} exit={{.State.ExitCode}} restarts={{.RestartCount}}",
                   container_name)
        parts.append("state: " + (p.stdout or "").strip())
    except ToolError:
        parts.append("state: (inspect failed)")
    try:
        p = docker("logs", "--tail", str(tail), container_name)
        out = ((p.stdout or "") + (p.stderr or "")).strip()
        if out:
            parts.append(f"last {tail} log lines:\n" + "\n".join(out.splitlines()[-tail:]))
    except ToolError:
        pass
    return "\n".join(parts)


def wait_healthy_detail(container_name: str, timeout: int = 90) -> Tuple[bool, str]:
    t0 = time.time()
    last = ""
    while time.time() - t0 < timeout:
        p = docker("inspect", "--format",
                   "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
                   container_name)
        if p.returncode != 0:
            last = first_line(p.stderr)
            time.sleep(2)
            continue
        s = (p.stdout or "").strip()
        last = s
        if s in ("healthy", "running"):
            return True, ""
        if s in ("unhealthy", "exited", "dead"):
            return False, _container_diag(container_name)
        time.sleep(2)
    return False, (f"still '{last or 'unknown'}' after {timeout}s\n"
                   + _container_diag(container_name))


def wait_healthy(container_name: str, timeout: int = 90) -> bool:
    return wait_healthy_detail(container_name, timeout)[0]


def db_probe_detail(engine: str, container_name: str) -> Tuple[bool, str]:
    cmd = None
    if engine == "postgres":
        cmd = ["docker", "exec", container_name, "pg_isready"]
    elif engine in ("mysql", "mariadb"):
        cmd = ["docker", "exec", container_name, "mysqladmin", "ping", "-h", "127.0.0.1"]
    elif engine == "mongo":
        cmd = ["docker", "exec", container_name, "mongosh", "--eval",
               "db.runCommand({ping:1}).ok", "--quiet"]
    elif engine == "sqlite":
        return True, ""
    if not cmd:
        return True, ""
    p = run(cmd)
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    if p.returncode == 0 and (engine != "mongo" or "1" in out):
        return True, ""
    return False, (f"command: {' '.join(shq(x) for x in cmd)}\n"
                   f"exit: {p.returncode}\n"
                   f"output: {first_line(out) or '(empty)'}\n"
                   + _container_diag(container_name, tail=15))


def db_probe(engine: str, container_name: str) -> bool:
    return db_probe_detail(engine, container_name)[0]

def find_named_volume_target(app: AppInfo, container_name: str) -> Optional[Tuple[ContainerInfo, str, str]]:
    for ci in app.containers:
        if ci.name != container_name:
            continue
        if not ci.named_volumes:
            return None
        # Prefer volume mounted at DB path
        target_path = DB_ENGINE_PATHS.get(ci.db_engine or "", None)
        if target_path:
            for v, d in ci.named_volumes:
                if d == target_path:
                    return ci, v, d
        v, d = ci.named_volumes[0]
        return ci, v, d
    return None

def _top_block_span(lines: List[str], name: str) -> Optional[Tuple[int, int]]:
    start = None
    for i, ln in enumerate(lines):
        if re.match(r"^" + re.escape(name) + r":\s*(#.*)?$", ln.rstrip("\n")):
            start = i
            break
    if start is None:
        return None
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].strip() and not lines[j][0].isspace():
            end = j
            break
    return start, end


def _drop_volume_decl(text: str, volname: str) -> str:
    lines = text.splitlines(keepends=True)
    span = _top_block_span(lines, "volumes")
    if not span:
        return text
    start, end = span
    key_start = None
    for k in range(start + 1, end):
        if re.match(r"^  [\"']?" + re.escape(volname) + r"[\"']?\s*:", lines[k]):
            key_start = k
            break
    if key_start is None:
        return text
    key_end = end
    for k in range(key_start + 1, end):
        if re.match(r"^  \S", lines[k]):
            key_end = k
            break
    del lines[key_start:key_end]
    # remove the whole volumes: block if no keys remain
    span2 = _top_block_span(lines, "volumes")
    if span2:
        s2, e2 = span2
        has_key = any(re.match(r"^  \S", ln) for ln in lines[s2 + 1:e2])
        if not has_key:
            del lines[s2]
            if s2 < len(lines) and not lines[s2].strip():
                del lines[s2]
    return "".join(lines)


def _short_volume_refs(text: str, volname: str) -> int:
    q = re.escape(volname)
    short = len(re.findall(r"^\s*-\s*[\"']?" + q + r"[\"']?\s*:", text, flags=re.M))
    long_ = len(re.findall(r"^\s+source:\s*[\"']?" + q + r"[\"']?\s*$", text, flags=re.M))
    return short + long_


def _compose_service_span(lines: List[str], service: str) -> Optional[Tuple[int, int]]:
    """(start, end) of one service block under top-level `services:`."""
    if not service:
        return None
    svc_start = None
    for i, line in enumerate(lines):
        if re.match(r"^services\s*:\s*$", line.rstrip("\r\n")):
            svc_start = i
            break
    if svc_start is None:
        return None
    for i in range(svc_start + 1, len(lines)):
        raw = lines[i].rstrip("\r\n")
        m = re.match(r"^(\s+)" + re.escape(service) + r"\s*:\s*$", raw)
        if not m:
            continue
        indent = len(m.group(1))
        end = len(lines)
        for j in range(i + 1, len(lines)):
            other = lines[j]
            if not other.strip():
                continue
            ind = len(other) - len(other.lstrip())
            if ind <= indent and not other.lstrip().startswith("#"):
                end = j
                break
        return i, end
    return None


def _compose_volume_decl_keys(text: str) -> Dict[str, str]:
    """Top-level `volumes:` key -> effective volume name (best effort)."""
    out: Dict[str, str] = {}
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if re.match(r"^volumes\s*:\s*$", line.rstrip()):
            start = i
            break
    if start is None:
        return out
    key = None
    child_indent: Optional[int] = None
    for line in lines[start + 1:]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line.startswith((" ", "\t")):
            break
        if child_indent is None:
            child_indent = len(line) - len(line.lstrip())
        key_re = (r"^" + " " * child_indent +
                  r"([\"']?)([A-Za-z0-9][A-Za-z0-9._-]*)\1\s*:\s*$")
        m = re.match(key_re, line) if child_indent is not None else None
        if m:
            key = m.group(2)
            out.setdefault(key, key)
            continue
        if key:
            mm = re.match(r"^\s+name\s*:\s*[\"']?([^\"'\s#]+)", line)
            if mm:
                out[key] = mm.group(1)
    return out


def edit_compose_bindmount(compose_file: str, service: str, target_inside: str,
                            volname: str, new_host_path: str, yes: bool, dry_run: bool,
                            vol_key: Optional[str] = None,
                            project: Optional[str] = None) -> bool:
    """Replace a service volume entry (short or long syntax) with a bind mount.

    Understands `- vol:/path`, `- /anonymous/path`, `:ro/rw/z/Z` flags,
    quoted values, and `type: volume / source: vol / target: /path`.
    `vol_key` is the compose top-level key (e.g. `data`) while `volname` is
    Docker's effective name (e.g. `myapp_data`); both are tried. On a miss it
    explains exactly what it looked for and leaves the file untouched.
    """
    try:
        text = read_text_file(compose_file)
    except OSError as e:
        report_file_error(compose_file, e, "read the compose file")
        return False
    lines = text.splitlines(keepends=True)
    span = _compose_service_span(lines, service)
    lo, hi = span if span else (0, len(lines))
    decl_keys = _compose_volume_decl_keys(text)

    candidates: List[str] = []

    def add_cand(value: Any) -> None:
        val = str(value or "").strip()
        if val and val not in candidates:
            candidates.append(val)

    add_cand(vol_key)
    add_cand(volname)
    if project and volname.startswith(str(project) + "_"):
        add_cand(volname[len(str(project)) + 1:])
    for key, eff in decl_keys.items():
        if key == volname or eff == volname:
            add_cand(key)

    flag_re = r"(?P<flags>(?:\s*:\s*(?:ro|rw|z|Z)(?:\s*,\s*(?:ro|rw|z|Z))*)?)"
    replaced = False

    def quoted_path(p: str) -> str:
        return f'"{p}"' if re.search(r"\s", p) else p

    for src in candidates:
        pat = re.compile(
            r"^(\s*-\s*)([\"']?)" + re.escape(src) + r"\2\s*:\s*"
            r"([\"']?)" + re.escape(target_inside) + r"\3" + flag_re + r"\s*$")
        # A whole-entry quote (`- "src:/target"`) is valid compose too.
        pat_q = re.compile(
            r"^(\s*-\s*)([\"'])" + re.escape(src) + r"\s*:\s*" +
            re.escape(target_inside) + flag_re + r"\2\s*$")
        for i in range(lo, hi):
            m = pat.match(lines[i].rstrip("\r\n"))
            whole_quoted = False
            if not m:
                m = pat_q.match(lines[i].rstrip("\r\n"))
                whole_quoted = bool(m)
            if not m:
                continue
            flags = m.group("flags") or ""
            ending = "\r\n" if lines[i].endswith("\r\n") else "\n"
            entry = f"{new_host_path}:{target_inside}{flags}"
            if whole_quoted:
                entry = f'{m.group(2)}{entry}{m.group(2)}'
            lines[i] = f"{m.group(1)}{entry}{ending}"
            replaced = True
    if replaced:
        _maybe_drop_volume_decls(lines, candidates, decl_keys)

    if not replaced:
        # long syntax: - type: volume / source: vol / target: /path
        for i in range(lo, hi):
            if not re.match(r"^\s*-\s*type:\s*[\"']?volume[\"']?\s*$",
                            lines[i].rstrip("\r\n")):
                continue
            item_indent = len(lines[i]) - len(lines[i].lstrip())
            src_line = tgt_line = None
            any_source = False
            j = i + 1
            while j < len(lines):
                raw = lines[j].rstrip("\r\n")
                if not raw.strip():
                    j += 1
                    continue
                ind = len(lines[j]) - len(lines[j].lstrip())
                if ind <= item_indent:
                    break
                if re.match(r"^\s+source\s*:", raw):
                    any_source = True
                for src in candidates:
                    if re.match(r"^\s+source:\s*[\"']?" + re.escape(src) +
                                r"[\"']?\s*$", raw):
                        src_line = j
                if re.match(r"^\s+target:\s*[\"']?" + re.escape(target_inside) +
                            r"[\"']?\s*$", raw):
                    tgt_line = j
                if tgt_line is not None and src_line is not None:
                    break
                j += 1
            if tgt_line is None:
                continue
            if src_line is not None:
                lines[i] = re.sub(r"type:\s*[\"']?volume[\"']?", "type: bind", lines[i])
                lines[src_line] = re.sub(
                    r"source:.*",
                    f"source: {quoted_path(new_host_path)}", lines[src_line])
                replaced = True
            elif not any_source:
                # anonymous volume long syntax: type: volume + target, no source
                lines[i] = re.sub(r"type:\s*[\"']?volume[\"']?", "type: bind", lines[i])
                indent = re.match(r"^(\s*)", lines[tgt_line]).group(1)
                ending = "\r\n" if lines[tgt_line].endswith("\r\n") else "\n"
                lines.insert(tgt_line + 1,
                             f"{indent}source: {quoted_path(new_host_path)}{ending}")
                replaced = True
            else:
                continue
            break
        if replaced:
            _maybe_drop_volume_decls(lines, candidates, decl_keys)

    if not replaced and span is not None:
        # anonymous volume, short syntax: - /path (target only)
        anon = re.compile(r"^(\s*-\s*)([\"']?)" + re.escape(target_inside) +
                          r"\2" + flag_re + r"\s*$")
        anon_q = re.compile(r"^(\s*-\s*)([\"'])" + re.escape(target_inside) +
                            flag_re + r"\2\s*$")
        for i in range(lo, hi):
            m = anon.match(lines[i].rstrip("\r\n"))
            whole_quoted = False
            if not m:
                m = anon_q.match(lines[i].rstrip("\r\n"))
                whole_quoted = bool(m)
            if m:
                ending = "\r\n" if lines[i].endswith("\r\n") else "\n"
                entry = f"{new_host_path}:{target_inside}{m.group('flags') or ''}"
                if whole_quoted:
                    entry = f'{m.group(2)}{entry}{m.group(2)}'
                lines[i] = f"{m.group(1)}{entry}{ending}"
                replaced = True

    if not replaced:
        hits = [ln.strip() for ln in lines
                if volname and volname in ln][:6]
        report_problem(
            f"cannot rewrite volume '{volname}' in {compose_file}",
            fields=[("service", service or "(unknown)"),
                    ("volume", volname or "(anonymous)"),
                    ("compose key", vol_key or "(none)"),
                    ("target", target_inside),
                    ("file", compose_file),
                    ("lines mentioning it", "\n".join(hits) or "(none)")],
            cause="the compose entry is not in a form this tool can safely rewrite "
                  "(unusual quoting, anchors, a generated override file, or the "
                  "service key is not the one Docker reports)",
            fixes=[f"docker compose -f {shq(compose_file)} config   # see the normalized form",
                   f"replace it by hand with: {new_host_path}:{target_inside}",
                   "then re-run the same command"],
            notes=["no files were changed"])
        return False

    new_text = "".join(lines)
    return write_file_confirm(compose_file, new_text, yes, dry_run)


def _maybe_drop_volume_decls(lines: List[str], candidates: List[str],
                             decl_keys: Dict[str, str]) -> None:
    """Drop a top-level volume key only when nothing references it anymore."""
    text = "".join(lines)
    for key in decl_keys:
        if key not in candidates:
            continue
        if _short_volume_refs(text, key) == 0:
            text = _drop_volume_decl(text, key)
    lines[:] = text.splitlines(keepends=True)

# =============================================================================
# MIGRATE VOLUME -> BIND MOUNT  (ledger-backed, verified, reversible)
# =============================================================================

def ledger_load() -> Dict[str, Any]:
    try:
        text = read_text_file(LEDGER_PATH)
    except FileNotFoundError:
        return {"migrations": []}
    except OSError as e:
        report_problem(
            "cannot read the migration ledger",
            fields=[("path", LEDGER_PATH),
                    ("error", getattr(e, "strerror", str(e)))],
            cause="prune/unmigrate trust this file; continuing with an empty ledger",
            fixes=["fix permissions/ownership of " + shq(os.path.dirname(LEDGER_PATH)),
                   "or point INVENTORY_LEDGER at a writable path"],
            notes=["no ledger data was modified by this read"])
        return {"migrations": []}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        corrupt = f"{LEDGER_PATH}.corrupt-{int(time.time())}"
        try:
            shutil.copy2(LEDGER_PATH, corrupt)
            saved = corrupt
        except OSError:
            saved = "(copy failed)"
        report_problem(
            "the migration ledger is corrupt — starting with an empty one",
            fields=[("path", LEDGER_PATH), ("error", str(e)),
                    ("saved as", saved)],
            cause="the JSON is invalid (interrupted write / manual edit / disk error)",
            fixes=["inspect the .corrupt file before trusting unmigrate/prune",
                   "if you have a backup, restore it as " + LEDGER_PATH])
        return {"migrations": []}
    if not isinstance(data, dict) or not isinstance(data.get("migrations"), list):
        report_problem(
            "the migration ledger has an unexpected shape",
            fields=[("path", LEDGER_PATH)],
            cause="expected {\"migrations\": [...]}",
            fixes=["inspect the file; the tool will not overwrite it until you add a run"])
        return {"migrations": []}
    return data


def ledger_save(data: Dict[str, Any]):
    try:
        Path(LEDGER_PATH).parent.mkdir(parents=True, exist_ok=True)
        write_text_file(LEDGER_PATH, json.dumps(data, indent=2))
    except OSError as e:
        report_file_error(LEDGER_PATH, e, "write the migration ledger")
        raise ToolError(
            "cannot write the migration ledger",
            fields=[("path", LEDGER_PATH),
                    ("error", getattr(e, "strerror", str(e)))],
            fixes=["chown/chmod the parent dir (or set INVENTORY_LEDGER=/writable/path)"])


def ledger_add(entry: Dict[str, Any]):
    data = ledger_load()

    def key(m):
        return (m.get("kind", "migrate"), m.get("app"), m.get("container"),
                m.get("volume"))

    entry_key = key(entry)
    data["migrations"] = [m for m in data["migrations"] if key(m) != entry_key]
    data["migrations"].append(entry)
    ledger_save(data)


def _in_tree(mounts: List[str], script: str) -> Optional[str]:
    """Run a shell script in the helper image with the tree at /from."""
    if not ensure_alpine():
        return None
    p = docker("run", "--rm", *mounts, ALPINE_IMAGE, "sh", "-c", script)
    if p.returncode != 0:
        eprint(f"{C.DIM}helper command failed: {first_line(p.stderr)}{C.R}")
        return None
    return (p.stdout or "").strip() or None


def _tree_sort_key(rel: str) -> bytes:
    return rel.encode("utf-8", "surrogateescape")


def dir_fingerprint(path: str, mode: str = "hash") -> Optional[str]:
    """Order-independent tree fingerprint for a directory.

    Sorted relative paths + type + permission bits + size + content hash
    (or symlink target). mtime/uid/gid are deliberately ignored: a faithful
    `cp -a` / tar copy on another filesystem must still produce the same
    fingerprint. The old implementation hashed a raw tar stream, whose member
    order depends on filesystem readdir order — a valid bundle could then
    look "corrupted" on the target host.
    """
    if mode == "none":
        return None
    if not os.path.isdir(path):
        return None
    records: List[Tuple[str, str, int, int, str]] = []
    files = 0
    total = 0
    try:
        st = os.lstat(path)
        records.append(("dir", ".", stat.S_IMODE(st.st_mode), 0, ""))
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            for name in list(dirnames) + list(filenames):
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, path)
                lst = os.lstat(full)
                perm = stat.S_IMODE(lst.st_mode)
                if stat.S_ISLNK(lst.st_mode):
                    records.append(("link", rel, perm, 0, os.readlink(full)))
                elif stat.S_ISDIR(lst.st_mode):
                    records.append(("dir", rel, perm, 0, ""))
                elif stat.S_ISREG(lst.st_mode):
                    files += 1
                    total += lst.st_size
                    if mode == "size":
                        continue
                    digest = file_sha256(full)
                    if digest is None:
                        return None
                    records.append(("file", rel, perm, lst.st_size, digest))
                else:
                    records.append(("other", rel, perm, 0, ""))
    except OSError:
        return None
    if mode == "size":
        return f"{files} files {total} B"
    records.sort(key=lambda r: _tree_sort_key(r[1]))
    h = hashlib.sha256()
    for rec in records:
        h.update(json.dumps(rec, separators=(",", ":")).encode(
            "utf-8", "surrogateescape") + b"\n")
    return h.hexdigest()


def legacy_tree_fingerprint(mounts: List[str], mode: str = "hash") -> Optional[str]:
    """The v1 fingerprint. Kept only to read bundles exported by older tools.

    It hashes a tar stream in filesystem order, so it is NOT stable across
    copies/filesystems. New exports use dir_fingerprint().
    """
    if mode == "none":
        return None
    if mode == "size":
        return _in_tree(mounts, "cd /from && "
                                "printf '%s files ' \"$(find . -type f | wc -l)\"; "
                                "tar -cf - . | wc -c")
    return _in_tree(mounts, "tar -C /from -cf - . | sha256sum | cut -d' ' -f1")


def legacy_dir_fingerprint(path: str, mode: str) -> Optional[str]:
    return legacy_tree_fingerprint(["-v", f"{path}:/from:ro"], mode)


def _file_fingerprint(path: str, mode: str) -> Optional[str]:
    if not os.path.isfile(path):
        return None
    if mode == "size":
        try:
            return f"1 file {os.path.getsize(path)}"
        except OSError:
            return None
    return file_sha256(path)


def legacy_path_fingerprint(path: str, mode: str) -> Optional[str]:
    if mode == "none":
        return None
    if os.path.isdir(path):
        return legacy_dir_fingerprint(path, mode)
    return _file_fingerprint(path, mode)


def verify_volume_copy(volname: str, target: str, mode: str = "hash"
                       ) -> Tuple[bool, str, str]:
    """(equal, detail, cause) for a named volume vs its host copy.

    The comparison happens inside one helper container, so it sees both
    trees with the same permissions. `diff -r` is order-independent.
    """
    if mode == "none":
        return True, "", ""
    if not ensure_alpine():
        return False, "", "the helper image is unavailable"
    if mode == "size":
        script = (
            'for d in /from /to; do '
            'n=$(cd "$d" && find . -type f | wc -l); '
            'b=$(cd "$d" && find . -type f -exec stat -c %s {} + '
            '| awk \'{s+=$1} END {print s+0}\'); '
            'printf "%s files %s B\\n" "$n" "$b"; done')
        p = docker("run", "--rm", "-v", f"{volname}:/from:ro",
                   "-v", f"{target}:/to:ro", ALPINE_IMAGE, "sh", "-c", script)
        if p.returncode != 0:
            return False, first_line(p.stderr), "the helper command failed"
        lines = [x for x in (p.stdout or "").splitlines() if x.strip()]
        if len(lines) != 2:
            return False, first_line(p.stdout), "unexpected helper output"
        return (lines[0] == lines[1], f"{lines[0]} vs {lines[1]}", "")
    p = docker("run", "--rm", "-v", f"{volname}:/from:ro",
               "-v", f"{target}:/to:ro", ALPINE_IMAGE,
               "sh", "-c", "diff -r /from /to")
    if p.returncode == 0:
        return True, "", ""
    detail = first_lines((p.stdout or "") + (p.stderr or ""), 8)
    if p.returncode == 1:
        return False, detail, "the copy is not byte-identical to the source"
    return False, detail or first_line(p.stderr), "the helper command failed"

def volume_users(apps: List[AppInfo], volname: str) -> List[str]:
    return [f"{a.name}/{ci.name}" for a in apps for ci in a.containers
            if any(v == volname for v, _d in ci.named_volumes)]

def cmd_migrate_vol(args, ctx, apps):
    """Move a named volume's data into a bind dir, verify, rewrite compose.

    The old volume is NEVER deleted here — it is the backup. `prune` removes it
    later, explicitly. Every step is recorded in the ledger for `unmigrate`.
    """
    spec = args.target  # <app>/<container>
    if "/" not in spec:
        return report_problem(
            "target must be <app>/<container>",
            fields=[("got", spec)],
            fixes=[f"{PROG} list --volumes   # shows app/container pairs",
                   f"{PROG} migrate-vol <app>/<container> --dry-run"])
    app_name, ctr_name = spec.split("/", 1)
    app = next((a for a in apps if a.name == app_name), None)
    if not app:
        return app_lookup_problem(apps, app_name, "migrate-vol")
    ci = next((c for c in app.containers if c.name == ctr_name), None)
    if ci is None:
        return container_lookup_problem(app, ctr_name)

    vols = list(ci.named_volumes)
    if getattr(args, "vol", None):
        vols = [x for x in vols if x[0] == args.vol]
        if not vols:
            return report_problem(
                f"container '{ctr_name}' does not mount volume '{args.vol}'",
                fields=[("mounted volumes",
                         ", ".join(v for v, _ in ci.named_volumes) or "(none)")],
                fixes=[f"{PROG} list --volumes --app={shq(app.name)}"])
    if not vols:
        print(f"{C.GRN}{app_name}/{ctr_name}: no named volumes "
              f"(already bind-mounted or no data mount).{C.R}")
        return 0

    compose_file = app.compose_file
    if not compose_file or not os.path.isfile(compose_file):
        return report_problem(
            f"no compose file for app '{app.name}' — cannot safely rewrite",
            fields=[("root", app.service_root or "(unknown)")],
            cause="the tool will not copy data without a file it can switch back to",
            fixes=[f"{PROG} list --wide", "add compose.yml to the project root"])

    engine = ci.db_engine or ""
    verify_mode = getattr(args, "verify", "hash") or "hash"
    base = os.path.abspath(args.data_target or
                           os.path.join(STD_DATA_ROOT, app.name, ci.name))

    def _plan_for(base_path: str) -> List[Tuple[str, str, str]]:
        out: List[Tuple[str, str, str]] = []
        for volname, target_inside in vols:
            target = base_path if len(vols) == 1 else os.path.join(
                base_path, target_inside.strip("/").replace("/", "_") or "data")
            out.append((volname, target_inside, target))
        return out

    def _preflight(plan_local: List[Tuple[str, str, str]]
                   ) -> Tuple[List[str], Dict[str, int]]:
        problems_local: List[str] = []
        sizes_local: Dict[str, int] = {}
        for volname, _target_inside, target in plan_local:
            users = volume_users(apps, volname)
            others = [u for u in users if u != f"{app.name}/{ci.name}"]
            size = volume_size(volname, allow_pull=True)
            sizes_local[volname] = size
            if others:
                problems_local.append(
                    f"{volname}: also used by {', '.join(others)} — refusing")
            if os.path.isdir(target):
                entries = os.listdir(target)
                if entries:
                    problems_local.append(
                        f"{target}: not empty ({len(entries)} entr(y/ies): "
                        f"{', '.join(entries[:5])}) — refusing (never merge data)")
            parent = os.path.dirname(target) or "/"
            anc = parent
            while anc and not os.path.isdir(anc):
                anc = os.path.dirname(anc)
            is_root = hasattr(os, "geteuid") and os.geteuid() == 0
            if anc and not os.access(anc, os.W_OK) and not is_root:
                problems_local.append(f"{anc}: not writable by this user")
            free = free_space(target)
            if size > 0 and free and free < size * 1.15:
                problems_local.append(
                    f"{volname}: needs {human_size(int(size * 1.15))}, "
                    f"only {human_size(free)} free on {target}")
            if verify_mode != "none" and not ensure_alpine():
                problems_local.append(
                    f"{volname}: cannot read the volume to verify it "
                    f"(helper image {ALPINE_IMAGE} unavailable?)")
        return problems_local, sizes_local

    while True:
        plan = _plan_for(base)
        problems, sizes = _preflight(plan)
        for volname, target_inside, target in plan:
            print(f"  {C.B}{volname}{C.R}  {size_str(sizes.get(volname, -1))}  "
                  f"{target_inside} → {target}")
        if not problems:
            break
        if args.dry_run or not is_tty():
            report_problem(
                "preflight failed — nothing was changed",
                fields=[("app", f"{app.name}/{ci.name}"),
                        ("compose", compose_file),
                        ("volume(s)", ", ".join(v for v, _t, _d in plan))],
                cause="one or more safety preconditions are not met",
                notes=problems,
                fixes=[f"{PROG} list --volumes --app={shq(app.name)}",
                       f"docker volume inspect {plan[0][0]}",
                       f"df -h {shq(plan[0][2])}"])
            return 1
        print()
        print(f"{C.B}I cannot start the migration yet — nothing was changed{C.R}")
        print("  What happened: these safety checks are not satisfied:")
        for p in problems:
            print(f"   - {p}")
        print()
        print("  If the problem is a shared volume or an unreadable volume, a")
        print("  different folder will not help — choose stop.")
        choice = interactive_choice(
            "How do you want to continue?",
            "No data has been copied or changed.",
            [("newbase", "copy the data into a different folder",
              "you choose the folder; all safety checks run again"),
             ("abort", "stop here and change nothing", "")],
            default_key="newbase")
        if choice != "newbase":
            print(f"{C.DIM}aborted: nothing was changed{C.R}")
            return 0
        ans = prompt_input(f"  New folder for the bind data [{base}]: ").strip()
        if not ans:
            print(f"{C.DIM}aborted: nothing was changed{C.R}")
            return 0
        base = os.path.abspath(os.path.expanduser(ans))
    if args.dry_run:
        print(f"{C.DIM}DRY RUN: would stop {ci.service}, copy {len(plan)} volume(s), "
              f"verify ({verify_mode}), rewrite {compose_file}, restart, probe.{C.R}")
        print(f"{C.DIM}The volume(s) stay behind as backup. Nothing changed.{C.R}")
        return 0

    app_dir = os.path.dirname(compose_file)
    try:
        compose_bak = backup_file(compose_file)
    except ToolError:
        return 1
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    results = []

    for volname, target_inside, target in plan:
        entry = {
            "app": app.name, "container": ci.name, "service": ci.service,
            "volume": volname, "target_inside": target_inside, "bind_dir": target,
            "compose_file": compose_file, "engine": engine,
            "verify": verify_mode, "started": started_at, "state": "STARTED",
        }
        ledger_add(entry)

        # 1. stop
        print(f"stopping {ci.service} ...")
        p = compose("-f", compose_file, "stop", ci.service, cwd=app_dir)
        if p.returncode != 0:
            ledger_add({**entry, "state": "FAILED_STOP"})
            return _compose_problem(
                f"could not stop service '{ci.service}' — nothing was changed",
                p, app_dir,
                extra_fixes=[f"docker compose -f {shq(compose_file)} ps",
                             "fix the compose/daemon error, then re-run"])

        # 2. copy
        print(f"copying {volname} → {target} ...")
        try:
            os.makedirs(target, exist_ok=True)
        except OSError as e:
            compose("-f", compose_file, "start", ci.service, cwd=app_dir)
            ledger_add({**entry, "state": "FAILED_COPY"})
            return report_file_error(target, e, "create the bind directory")
        if not copy_volume_to_host(volname, target):
            compose("-f", compose_file, "start", ci.service, cwd=app_dir)
            ledger_add({**entry, "state": "FAILED_COPY"})
            return report_problem(
                f"copy of volume '{volname}' failed — service restarted, volume untouched",
                fields=[("volume", volname), ("target", target),
                        ("compose", compose_file)],
                cause="see the copy error above",
                fixes=[f"docker volume inspect {volname}",
                       f"df -h {shq(os.path.dirname(target) or '/')}",
                       f"then retry: {PROG} migrate-vol {app.name}/{ci.name} --dry-run"])

        # 3. verify — byte-identical tree or we roll back
        ok, detail, cause = verify_volume_copy(volname, target, verify_mode)
        dst_fp = dir_fingerprint(target, verify_mode)
        if verify_mode != "none" and (not ok or not dst_fp):
            shutil.rmtree(target, ignore_errors=True)
            compose("-f", compose_file, "start", ci.service, cwd=app_dir)
            ledger_add({**entry, "state": "FAILED_VERIFY"})
            return report_problem(
                f"verification failed for volume '{volname}' — rolled back",
                fields=[("method", verify_mode),
                        ("detail", detail or "(no detail)"),
                        ("copy fingerprint", dst_fp or "(unreadable)"),
                        ("volume", volname), ("bind dir", target)],
                cause=cause or "the copy is not byte-identical to the source",
                fixes=[f"docker pull {ALPINE_IMAGE}   # if the helper image is missing",
                       f"docker volume inspect {volname}",
                       "the original volume was never modified; re-run when the copy is clean"],
                notes=[f"service '{ci.service}' was restarted on the original volume",
                       "the failed bind dir was deleted"])

        print(f"  {C.GRN}verified {verify_mode}: "
              f"{dst_fp or 'skipped (verify=none)'}{C.R}")

        # 4. ownership: cp -a already preserved uid/gid; only DB engines get a
        #    belt-and-braces chown to the image's expected uid/gid.
        if engine in DB_UID_GID:
            if not chown_recursive(target, *DB_UID_GID[engine]):
                print(f"{C.YEL}could not chown {target} to "
                      f"{DB_UID_GID[engine][0]}:{DB_UID_GID[engine][1]}; "
                      f"the DB may refuse to start{C.R}")

        # 5. rewrite compose (backup kept for unmigrate)
        bak = compose_bak
        print("rewriting compose ...")
        if not edit_compose_bindmount(compose_file, ci.service, target_inside,
                                      volname, target, yes=args.yes, dry_run=False):
            shutil.rmtree(target, ignore_errors=True)
            restore_file(compose_file, bak)
            compose("-f", compose_file, "start", ci.service, cwd=app_dir)
            ledger_add({**entry, "state": "FAILED_REWRITE"})
            return report_problem(
                f"compose rewrite failed for '{volname}' — rolled back",
                fields=[("compose", compose_file), ("backup", bak or "(none)"),
                        ("service", ci.service), ("volume", volname)],
                fixes=["edit the volume entry by hand, then re-run with --dry-run"],
                notes=[f"service '{ci.service}' was restarted on the original volume",
                       "the copied bind dir was deleted"])

        # 6. start + probe
        print("starting with bind mount ...")
        p = compose("-f", compose_file, "up", "-d", ci.service, cwd=app_dir)
        ok = p.returncode == 0
        detail = ""
        if ok:
            ok, detail = wait_healthy_detail(ci.name, timeout=120)
        if ok and engine:
            ok, detail = db_probe_detail(engine, ci.name)
        if not ok:
            if p.returncode != 0:
                detail = first_line(p.stderr) or first_line(p.stdout)
            restore_file(compose_file, bak)
            rp = compose("-f", compose_file, "up", "-d", ci.service, cwd=app_dir)
            ledger_add({**entry, "state": "FAILED_PROBE", "compose_bak": bak})
            return report_problem(
                f"service '{ci.service}' did not come back healthy — rolled back",
                fields=[("volume", volname), ("bind dir", target),
                        ("compose", compose_file),
                        ("rollback", "ok" if rp.returncode == 0
                         else f"FAILED: {first_line(rp.stderr)}")],
                cause="the app rejected the bind-mounted data (permissions, engine config, or a bad copy)",
                fixes=[detail or "(no detail)",
                       "the original volume is in use again; the bind dir was kept for inspection"],
                notes=[f"inspect: docker logs --tail 100 {ci.name}",
                       f"then: {PROG} migrate-vol {app.name}/{ci.name} --dry-run"])

        entry.update({"state": "MIGRATED", "compose_bak": bak,
                      "finished": time.strftime("%Y-%m-%dT%H:%M:%S"),
                      "fingerprint": dst_fp})
        ledger_add(entry)
        results.append(volname)
        print(f"{C.GRN}done: {ci.name} now bind-mounts {target}{C.R}")

    if results:
        print(f"\n{C.GRN}migrated {len(results)} volume(s).{C.R} The old volume(s) are kept "
              f"as backup — nothing was deleted.")
        print(f"{C.DIM}rollback: {PROG} unmigrate {app.name}/{ci.name}{C.R}")
        print(f"{C.DIM}cleanup : {PROG} prune   (deletes verified volumes after "
              f"{PRUNE_MIN_AGE_DAYS}d){C.R}")
    return 0

def cmd_migrate_db(args, ctx, apps):
    """Alias: same as migrate-vol, with the DB health probe (always on for DBs)."""
    return cmd_migrate_vol(args, ctx, apps)

def cmd_unmigrate(args, ctx, apps):
    spec = args.target
    if "/" not in spec:
        return report_problem(
            "target must be <app>/<container>",
            fields=[("got", spec)],
            fixes=[f"{PROG} list --volumes", f"{PROG} doctor"])
    app_name, ctr_name = spec.split("/", 1)
    data = ledger_load()
    entries = [m for m in data["migrations"]
               if m.get("app") == app_name and m.get("container") == ctr_name
               and m.get("state") == "MIGRATED"]
    if not entries:
        known = [f"{m.get('app')}/{m.get('container')} ({m.get('volume')})"
                 for m in data["migrations"] if m.get("state") == "MIGRATED"]
        return report_problem(
            f"no completed migration for {app_name}/{ctr_name}",
            fields=[("ledger", LEDGER_PATH),
                    ("migrated pairs", "\n".join(known) or "(none)")],
            cause="unmigrate needs the compose backup recorded by `migrate-vol`",
            fixes=[f"{PROG} list --volumes",
                   f"{PROG} migrate-vol {app_name}/{ctr_name} --dry-run"])
    entry = entries[-1]
    compose_file = entry.get("compose_file") or ""
    app_dir = os.path.dirname(compose_file)
    if not os.path.isfile(compose_file):
        return report_problem(
            "the compose file recorded in the ledger is gone",
            fields=[("compose", compose_file), ("app", app_name)],
            cause="the project was moved or deleted since the migration",
            fixes=[f"{PROG} list --wide", "edit " + LEDGER_PATH + " by hand if you moved it"])
    bak = entry.get("compose_bak")
    if not bak or not os.path.isfile(bak):
        return report_problem(
            "the compose backup for this migration is gone",
            fields=[("compose", compose_file), ("backup", bak or "(none)")],
            cause="cannot restore the original volume entry without the .bak file",
            fixes=[f"find {shq(app_dir)} -name 'compose.yml.bak.*' -o -name '*.bak.*'",
                   "edit the volume entry by hand to use the old volume name",
                   "the volume itself is untouched and still contains the data"])
    print(f"will restore {compose_file} from {bak} and go back to volume {entry['volume']}")
    print(f"bind dir {entry.get('bind_dir')} is kept (not deleted).")
    if not confirm("Roll back?", default=False, yes=args.yes):
        print(f"{C.YEL}aborted: nothing was changed{C.R}")
        return 0
    if args.dry_run:
        print("DRY RUN: nothing changed")
        return 0
    p = compose("-f", compose_file, "stop", entry.get("service") or "", cwd=app_dir)
    if p.returncode != 0:
        return _compose_problem(
            f"could not stop service '{entry.get('service')}' — nothing was changed",
            p, app_dir)
    try:
        restore_file(compose_file, bak)
    except ToolError as e:
        report_problem(e.title, fields=e.fields, cause=e.cause, fixes=e.fixes)
        return 1
    restored = read_text_file(compose_file)
    if restored != read_text_file(bak):
        return report_problem(
            "the compose file does not match the backup after restore",
            fields=[("compose", compose_file), ("backup", bak)],
            cause="the copy was partial; the file is in a mixed state",
            fixes=[f"cp -a {shq(bak)} {shq(compose_file)}", "inspect both files"])
    p = compose("-f", compose_file, "up", "-d", entry.get("service") or "", cwd=app_dir)
    if p.returncode != 0:
        return _compose_problem(
            "the service did not start on the restored compose file",
            p, app_dir,
            extra_fixes=[f"compose is restored; fix the error and run: "
                         f"docker compose -f {shq(compose_file)} up -d"])
    ok, detail = wait_healthy_detail(ctr_name, timeout=120)
    if not ok:
        return report_problem(
            f"service '{ctr_name}' is up but not healthy after rollback",
            fields=[("compose", compose_file), ("volume", entry["volume"]),
                    ("detail", detail)],
            cause="the original volume may need a manual check",
            fixes=[f"docker logs --tail 100 {ctr_name}",
                   "the compose file is restored; inspect the app before retrying"])
    ledger_add({**entry, "state": "ROLLED_BACK",
                "rolled_back": time.strftime("%Y-%m-%dT%H:%M:%S")})
    print(f"{C.GRN}rolled back: {ctr_name} uses volume {entry['volume']} again{C.R}")
    return 0

def cmd_prune(args, ctx, apps):
    data = ledger_load()
    now = time.time()
    candidates = []
    for m in data["migrations"]:
        if m.get("state") != "MIGRATED":
            continue
        vol = m.get("volume") or ""
        if not vol:
            continue
        p = docker("volume", "inspect", vol)
        if p.returncode != 0:
            err = (p.stderr or "").lower()
            if "no such volume" in err or "not found" in err:
                print(f"{C.DIM}{vol}: already gone{C.R}")
                continue
            raise _docker_failure(f"cannot inspect volume '{vol}'", p)
        p = docker("ps", "-a", "--filter", f"volume={vol}", "--format", "{{.Names}}")
        if p.returncode != 0:
            raise _docker_failure("cannot check which containers use the volume", p)
        users = [x.strip() for x in (p.stdout or "").splitlines() if x.strip()]
        if users:
            print(f"{C.YEL}{vol}: still mounted by {', '.join(users)} — skipped{C.R}")
            continue
        finished = _iso(m.get("finished") or "") or 0
        age_d = (now - finished) / 86400 if finished else 0
        if age_d < PRUNE_MIN_AGE_DAYS and not getattr(args, "force", False):
            print(f"{C.DIM}{vol}: verified {age_d:.1f}d ago, needs "
                  f"{PRUNE_MIN_AGE_DAYS}d (--force to override){C.R}")
            continue
        candidates.append((m, vol))

    if not candidates:
        print(f"{C.GRN}nothing to prune{C.R}")
        return 0
    for m, vol in candidates:
        print(f"  {vol}  {size_str(volume_size(vol))}  "
              f"({m.get('app')}/{m.get('container')}, bind dir verified)")
    if args.dry_run:
        print(f"{C.DIM}DRY RUN: would remove {len(candidates)} volume(s){C.R}")
        return 0
    if not confirm(f"Delete {len(candidates)} replaced volume(s)? The bind dirs keep the data.",
                   default=False, yes=args.yes):
        return 0
    failed = 0
    for m, vol in candidates:
        p = docker("volume", "rm", vol)
        if p.returncode == 0:
            ledger_add({**m, "state": "PRUNED"})
            print(f"{C.GRN}removed {vol}{C.R}")
        else:
            failed += 1
            eprint(f"{C.YEL}{vol}: {first_line(p.stderr) or 'remove failed'}{C.R}")
            eprint(f"  {C.DIM}is it still mounted? docker ps -a --filter volume={vol}{C.R}")
    if failed:
        eprint(f"{C.YEL}{failed} volume(s) were NOT removed; the ledger still marks them MIGRATED{C.R}")
        return 1
    return 0

# =============================================================================
# ADD NETWORK  (inspect -> reuse/create -> edit -> verify)
# =============================================================================

def _top_networks_span(lines: List[str]) -> Optional[Tuple[int, int]]:
    start = None
    for i, ln in enumerate(lines):
        if re.match(r"^networks:\s*(#.*)?$", ln.rstrip("\n")):
            start = i
            break
        if re.match(r"^networks:\s*[\{\[]", ln):
            return (-1, -1)  # flow style: cannot edit safely
    if start is None:
        return None
    end = len(lines)
    for j in range(start + 1, len(lines)):
        s = lines[j]
        if not s.strip() or s.lstrip().startswith("#"):
            continue
        if not s[0].isspace():
            end = j
            break
    return start, end


def _network_keys(lines: List[str], span: Optional[Tuple[int, int]]) -> List[str]:
    if not span or span[0] < 0:
        return []
    start, end = span
    keys = []
    for ln in lines[start + 1:end]:
        m = re.match(r"^  ([A-Za-z0-9][A-Za-z0-9._-]*):", ln)
        if m:
            keys.append(m.group(1))
    return keys


def _network_entry(lines: List[str], span: Tuple[int, int],
                   key: str) -> Optional[List[str]]:
    start, end = span
    inside = False
    block: List[str] = []
    for ln in lines[start + 1:end]:
        m = re.match(r"^  ([A-Za-z0-9][A-Za-z0-9._-]*):\s*(.*)$", ln)
        if m:
            if inside:
                break
            if m.group(1) == key:
                inside = True
                rest = m.group(2).strip()
                if rest.startswith("{"):
                    block.append(rest)
            continue
        if inside:
            block.append(ln.rstrip("\n"))
    return block if inside else None


def _net_attr(block: Optional[List[str]], name: str) -> Optional[str]:
    joined = " ".join(block or []).strip()
    if joined.startswith("{"):
        m = re.search(r"\b" + re.escape(name) + r"\s*:\s*([^,}]+)", joined)
        if m:
            return m.group(1).strip().strip('"').strip("'")
        return None
    for ln in block or []:
        m = re.match(r"^\s+" + re.escape(name) + r":\s*(.+?)\s*$", ln)
        if m:
            return m.group(1).strip().strip('"').strip("'")
    return None


def _render_net_block(key: str, eff: str) -> List[str]:
    return [f"  {key}:\n", "    external: true\n", f"    name: {eff}\n"]


def _set_network_decl(lines: List[str], key: str, eff: str
                      ) -> Tuple[List[str], bool, str]:
    """Ensure top-level networks.<key> exists with external:true and name:eff."""
    span = _top_networks_span(lines)
    if span and span[0] < 0:
        return lines, False, "the top-level `networks:` uses flow style ({...}); add the entry by hand"
    if span is None:
        new = list(lines)
        if new and not new[-1].endswith("\n"):
            new[-1] += "\n"
        if new and new[-1].strip():
            new.append("\n")
        new.append("networks:\n")
        new.extend(_render_net_block(key, eff))
        return new, True, ""
    keys = _network_keys(lines, span)
    if key not in keys:
        new = list(lines)
        new[span[0] + 1:span[0] + 1] = _render_net_block(key, eff)
        return new, True, ""
    block = _network_entry(lines, span, key)
    if block is None:
        return lines, False, f"networks.{key} exists but has an unexpected shape"
    ext = (_net_attr(block, "external") or "").lower()
    if ext not in ("true", "yes"):
        return lines, False, (f"networks.{key} is not `external: true`; this tool will "
                              f"not convert a project network into an external one")
    cur = _net_attr(block, "name")
    if cur == eff:
        return lines, False, ""
    # inline map: `  caddy_net: {external: true, name: old}` -> block form
    for idx in range(span[0] + 1, span[1]):
        if re.match(r"^  " + re.escape(key) + r":\s*\{", lines[idx]):
            lines[idx] = (f"  {key}:\n"
                          f"    external: true\n"
                          f"    name: {eff}\n")
            return lines, True, ""
    # rewrite the name: attribute inside this key's block
    start, end = span
    inside = False
    out = []
    done = False
    for idx, ln in enumerate(lines):
        if idx <= start or idx >= end:
            out.append(ln)
            continue
        m = re.match(r"^  ([A-Za-z0-9][A-Za-z0-9._-]*):", ln)
        if m:
            if inside and not done:
                out.append(f"    name: {eff}\n")
                done = True
            inside = m.group(1) == key
            out.append(ln)
            continue
        if inside and re.match(r"^\s+name:\s*", ln):
            continue
        if inside and re.match(r"^\s+external:\s*", ln):
            out.append(ln)
            if not done and cur is None:
                out.append(f"    name: {eff}\n")
                done = True
            continue
        out.append(ln)
    if inside and not done:
        out.append(f"    name: {eff}\n")
    return out, True, ""


def _compose_service_blocks(lines: List[str]) -> Dict[str, Tuple[int, int]]:
    start = None
    for i, ln in enumerate(lines):
        if re.match(r"^services:\s*(#.*)?$", ln.rstrip("\n")):
            start = i
            break
    if start is None:
        return {}
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].strip() and not lines[j][0].isspace():
            end = j
            break
    blocks: Dict[str, Tuple[int, int]] = {}
    cur = None
    cur_start = 0
    for i in range(start + 1, end):
        m = re.match(r"^  ([A-Za-z0-9][A-Za-z0-9._-]*):", lines[i])
        if m:
            if cur:
                blocks[cur] = (cur_start, i)
            cur = m.group(1)
            cur_start = i
    if cur:
        blocks[cur] = (cur_start, end)
    return blocks


def _add_service_network(lines: List[str], svc_span: Tuple[int, int],
                         key: str) -> Tuple[List[str], str]:
    """('added'|'present'|'no-networks'|'network-mode'|'manual')"""
    a, b = svc_span
    block = lines[a:b]
    if any(re.match(r"^\s+network_mode:\s*", ln) for ln in block):
        return lines, "network-mode"
    for i in range(a, b):
        raw = lines[i]
        m = re.match(r"^    networks:\s*(.*)$", raw.rstrip("\n"))
        if not m:
            continue
        rest = m.group(1).strip()
        if rest.startswith("["):
            inner = rest[1:rest.rfind("]")].strip() if "]" in rest else ""
            names = [x.strip().strip('"').strip("'") for x in inner.split(",") if x.strip()]
            if key in names:
                return lines, "present"
            joined = ", ".join([*names, key])
            lines[i] = re.sub(r"\[[^\]]*\]", f"[{joined}]", raw)
            return lines, "added"
        # block form; ensure the list contains key
        j = i + 1
        while j < b and (lines[j].strip().startswith("-") or not lines[j].strip()):
            nm = re.match(r"^\s*-\s*[\"']?([A-Za-z0-9][A-Za-z0-9._-]*)", lines[j])
            if nm and nm.group(1) == key:
                return lines, "present"
            j += 1
        indent = "      "
        lines.insert(i + 1, f"{indent}- {key}\n")
        return lines, "added"
    return lines, "no-networks"


def _ensure_network(name: str, yes: bool, dry_run: bool,
                    allow_prompt: bool = True) -> Tuple[bool, "NetworkStatus"]:
    st = network_status(name)
    if st.state == "exists":
        return True, st
    if st.state == "unknown":
        report_problem(
            f"cannot verify whether network '{name}' exists",
            fields=[("checked", f"docker network inspect {name}"),
                    ("error", st.error)],
            cause="docker could not answer, so the tool will not create or reuse anything",
            fixes=[f"docker network inspect {name}",
                   "docker info   # daemon reachable?"])
        return False, st
    if dry_run:
        print(f"{C.DIM}DRY RUN: would create network '{name}' (it does not exist){C.R}")
        return False, st
    if not yes and not is_tty():
        report_problem(
            f"refusing to create network '{name}' without confirmation",
            fields=[("checked", f"docker network inspect {name} → missing")],
            cause="non-interactive run without --yes",
            fixes=[f"{PROG} add-network <app> --yes",
                   f"or create it yourself: docker network create {name}"])
        return False, st
    if allow_prompt and not confirm(f"docker network create {name}?", default=True,
                                    yes=yes):
        print(f"{C.YEL}aborted: network '{name}' was not created{C.R}")
        return False, st
    p = docker("network", "create", name)
    if p.returncode != 0:
        err = (p.stderr or "").strip()
        if "already exists" in err.lower():
            st2 = network_status(name)
            if st2.state == "exists":
                print(f"{C.YEL}network '{name}' was created concurrently — reusing it{C.R}")
                return True, st2
        report_problem(
            f"could not create network '{name}'",
            fields=[("command", f"docker network create {name}"),
                    ("exit", str(p.returncode)),
                    ("error", first_line(err))],
            cause="docker refused to create the network",
            fixes=["docker network ls   # exact names",
                   "docker network create --subnet <cidr> " + name
                   + "   # if the default address pool is exhausted",
                   "sudo systemctl restart docker   # if the daemon is wedged"])
        return False, st
    st2 = network_status(name)
    if st2.state != "exists":
        report_problem(
            f"network '{name}' was created but cannot be inspected",
            fields=[("error", st2.error)],
            fixes=[f"docker network inspect {name}"])
        return False, st2
    print(f"{C.GRN}created network {name} ({st2.driver or 'bridge'}){C.R}")
    return True, st2


def cmd_add_network(args, ctx, apps):
    app = next((a for a in apps if a.name == args.app), None)
    if not app:
        return app_lookup_problem(apps, args.app, "add-network")
    if not app.compose_file or not os.path.isfile(app.compose_file):
        return report_problem(
            f"no compose file for app '{app.name}'",
            fields=[("root", app.service_root or "(unknown)")],
            cause="there is nothing to add a network to",
            fixes=[f"{PROG} list --wide", "add compose.yml to the project root"])
    compose_file = app.compose_file
    text = read_text_file(compose_file)
    lines = text.splitlines(keepends=True)
    span = _top_networks_span(lines)
    if span and span[0] < 0:
        return report_problem(
            "the compose `networks:` block uses flow style and cannot be edited safely",
            fields=[("file", compose_file)],
            fixes=["convert it to a normal block:",
                   "networks:\n  caddy_net:\n    external: true\n    name: caddy_net"])

    keys = _network_keys(lines, span)
    declared = DEFAULT_NET in keys
    entry = _network_entry(lines, span, DEFAULT_NET) if declared else None
    declared_name = _net_attr(entry, "name") if entry else None
    target = getattr(args, "reuse", None) or declared_name or DEFAULT_NET
    existing = ctx.get("docker_nets") or [n.name for n in docker_network_list()]
    caddy_nets = ctx.get("caddy_nets") or []

    # close-name check: never quietly create a second network next to an
    # obvious existing one
    if target == DEFAULT_NET and not declared \
            and not getattr(args, "reuse", None) \
            and not getattr(args, "create", False):
        near = nearest_network(DEFAULT_NET, existing, caddy_nets)
        if near:
            if getattr(args, "dry_run", False):
                print(f"{C.DIM}DRY RUN: '{DEFAULT_NET}' is missing and '{near}' looks "
                      f"like the caddy network — would need --reuse {near} or --create"
                      f"{C.R}")
                return 0
            if getattr(args, "yes", False) or not is_tty():
                return report_problem(
                    f"network '{DEFAULT_NET}' is missing, but '{near}' looks like your caddy network",
                    fields=[("available", ", ".join(sorted(existing))),
                            ("caddy on", ", ".join(caddy_nets) or "(no caddy container)")],
                    cause="creating a second network would isolate the app from caddy",
                    fixes=[f"{PROG} add-network {app.name} --reuse {near}",
                           f"{PROG} add-network {app.name} --create   # if {near} is unrelated"],
                    notes=["nothing was changed; choose reuse or create explicitly"])
            print(f"{C.YEL}network '{DEFAULT_NET}' is missing; '{near}' looks like the caddy network.{C.R}")
            print(f"  [1] reuse '{near}'   [2] create '{DEFAULT_NET}'   [3] cancel")
            choice = prompt_input("Choice [1]: ", "1").strip() or "1"
            if choice == "3":
                return 0
            if choice == "2":
                target = DEFAULT_NET
            else:
                target = near

    st = network_status(target)
    if getattr(args, "reuse", None) and st.state == "missing":
        return report_problem(
            f"--reuse network '{target}' does not exist",
            fields=[("requested", target),
                    ("available", ", ".join(sorted(existing)) or "(none)")],
            cause="reusing a network requires it to exist; this tool will not create it under another name",
            fixes=["docker network ls",
                   f"{PROG} add-network {app.name} --create   # create {DEFAULT_NET} instead"])
    if st.state == "unknown":
        return report_problem(
            f"cannot inspect network '{target}'",
            fields=[("checked", f"docker network inspect {target}"),
                    ("error", st.error)],
            cause="the tool will not create or edit anything until it knows the truth",
            fixes=[f"docker network inspect {target}", "docker info"])
    if st.state == "missing":
        if args.dry_run:
            print(f"{C.DIM}DRY RUN: would create '{target}' "
                  f"(checked: docker network inspect {target} → missing){C.R}")
        else:
            ok, st = _ensure_network(target, args.yes, args.dry_run)
            if not ok:
                return 1
    else:
        print(f"{C.DIM}network '{target}' already exists "
              f"({st.driver or 'bridge'}, {len(st.members)} container(s)); "
              f"not creating it{C.R}")

    # caddy must share the network or the app is still 502
    cname = ctx.get("caddy_container")
    if cname and st.state == "exists" and target not in caddy_nets:
        print(f"{C.YEL}caddy container '{cname}' is not on '{target}'.{C.R}")
        if args.dry_run:
            print(f"{C.DIM}DRY RUN: would run docker network connect {target} {cname}{C.R}")
        elif confirm(f"Attach '{cname}' to '{target}' now?", default=True, yes=args.yes):
            p = docker("network", "connect", target, cname)
            if p.returncode != 0:
                report_problem(
                    f"could not attach caddy to '{target}'",
                    fields=[("command", f"docker network connect {target} {cname}"),
                            ("error", first_line(p.stderr))],
                    fixes=[f"docker network connect {target} {cname}",
                           "add the network to the caddy compose file so it persists"])
            else:
                print(f"{C.GRN}attached {cname} to {target}{C.R}")
        print(f"{C.DIM}  persist it: add {target} to the caddy compose service's networks{C.R}")

    # compose: declare the network under a caddy_net key with the effective name
    new_lines, changed, err = _set_network_decl(lines, DEFAULT_NET, target)
    if err:
        return report_problem(
            f"cannot update {compose_file}",
            fields=[("file", compose_file), ("reason", err)],
            fixes=["edit the networks block by hand:",
                   f"networks:\n  {DEFAULT_NET}:\n    external: true\n    name: {target}"])
    lines = new_lines

    # attach the key to services that already declare explicit networks
    attached, manual, skip_mode = [], [], []
    for svc in list(_compose_service_blocks(lines).keys()):
        blocks = _compose_service_blocks(lines)
        sb = blocks.get(svc)
        if not sb:
            continue
        lines, status = _add_service_network(lines, sb, DEFAULT_NET)
        if status == "added":
            attached.append(svc)
        elif status == "no-networks":
            manual.append(svc)
        elif status == "network-mode":
            skip_mode.append(svc)

    new_text = "".join(lines)
    if new_text == text:
        print(f"{C.GRN}already correct: {compose_file} declares {DEFAULT_NET} "
              f"(name: {target}){C.R}")
    else:
        bak = backup_file(compose_file)
        if not write_file_confirm(compose_file, new_text, args.yes, args.dry_run):
            return 0
        if not args.dry_run:
            p = compose("-f", compose_file, "config", "-q", cwd=app.service_root or ".")
            if p.returncode != 0:
                if bak:
                    restore_file(compose_file, bak)
                cause, fixes, _ = classify_compose_error(
                    {"command": f"docker compose -f {compose_file} config",
                     "cwd": app.service_root or "", "exit": p.returncode,
                     "stderr": p.stderr, "stdout": p.stdout}, compose_file)
                return report_problem(
                    "the compose edit was rejected by docker compose; it was rolled back",
                    fields=[("file", compose_file), ("cause", cause),
                            ("error", first_line(p.stderr))],
                    fixes=fixes,
                    notes=["the original compose file is back in place"])
        if attached:
            print(f"{C.GRN}attached {DEFAULT_NET} to service(s): {', '.join(attached)}{C.R}")
        print(f"{C.GRN}declared {DEFAULT_NET} → {target} in {compose_file}{C.R}")

    if manual:
        print(f"{C.YEL}service(s) with no networks: key: {', '.join(manual)}{C.R}")
        print(f"  {C.DIM}they use the project-default network and will NOT be reachable "
              f"from caddy until they join {target}:{C.R}")
        print(f"  {C.DIM}add this by hand (keeps default connectivity):{C.R}")
        print("    services:")
        for s in manual:
            print(f"      {s}:")
            print(f"        networks: [default, {DEFAULT_NET}]")
    if skip_mode:
        print(f"{C.YEL}service(s) with network_mode (cannot join a network): "
              f"{', '.join(skip_mode)}{C.R}")
    print(f"{C.DIM}next: cd {shq(app.service_root or '.')} && docker compose up -d{C.R}")
    return 0

# =============================================================================
# MOVE
# =============================================================================

def same_fs(a: str, b: str) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(os.path.dirname(b) or b).st_dev
    except Exception:
        return False

def move_dir(src: str, dst: str, use_tar: bool):
    if os.path.exists(dst):
        raise RuntimeError(f"target exists: {dst}")
    os.makedirs(os.path.dirname(dst) or "/", exist_ok=True)
    if use_tar or not same_fs(src, dst):
        tmpd = tempfile.mkdtemp(prefix="inv_move_", dir=os.path.dirname(dst) or None)
        tar_path = os.path.join(tmpd, "data.tar")
        try:
            with tarfile.open(tar_path, "w") as t:
                t.add(src, arcname=".")
            os.makedirs(dst, exist_ok=True)
            with tarfile.open(tar_path, "r") as t:
                try:
                    t.extractall(dst, filter="fully_trusted")
                except TypeError:
                    t.extractall(dst)
            # a cross-filesystem move is copy-then-delete; the source is only
            # removed after the copy fully succeeded
            shutil.rmtree(src)
        except Exception:
            shutil.rmtree(dst, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)
    else:
        shutil.move(src, dst)

def rewrite_paths(app: AppInfo, replacements: Dict[str, str], yes: bool, dry_run: bool,
                  applied_out: Optional[List[Tuple[str, Optional[str]]]] = None) -> bool:
    """Rewrite string replacements in compose, .env, and caddy site files."""
    targets = []
    if app.compose_file:
        targets.append(app.compose_file)
    if app.service_root:
        envf = os.path.join(app.service_root, ".env")
        if os.path.isfile(envf):
            targets.append(envf)
    for cf in app.caddy_site_files:
        if os.path.isfile(cf):
            targets.append(cf)
    ok = True
    applied: List[Tuple[str, Optional[str]]] = []
    for t in targets:
        try:
            text = read_text_file(t)
        except OSError as e:
            report_file_error(t, e, "read")
            ok = False
            continue
        new_text = text
        for old, new in replacements.items():
            if old in new_text:
                new_text = new_text.replace(old, new)
        if new_text != text:
            bak = backup_file(t)
            if not write_file_confirm(t, new_text, yes, dry_run):
                ok = False
                break
            applied.append((t, bak))
    if applied_out is not None:
        applied_out.extend(applied)
    if not ok:
        for t, bak in reversed(applied):
            if bak:
                try:
                    restore_file(t, bak)
                    print(f"{C.YEL}rolled back path rewrite in {t}{C.R}")
                except ToolError as e:
                    eprint(f"{C.RED}{e.title}: {t}{C.R}")
    return ok

# --- data-move planning / rewrite helpers -----------------------------------
_SHORT_SRC_RE = re.compile(r'^(\s*-\s*)(["\']?)([^\s:][^:]*?)\2\s*:(\s*.+)?$')
_LONG_SRC_RE = re.compile(r'^(\s+source:\s*)(["\']?)(\S+?)\2\s*$')


def _read_env_values(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        text = read_text_file(path)
    except OSError:
        return out
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k or ""):
            out[k] = v
    return out


def _resolve_compose_token(token: str, root: str,
                           env: Dict[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """(absolute path, env var name) for a compose volume source token."""
    t = (token or "").strip().strip('"').strip("'")
    if not t:
        return None, None
    var = None
    m = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::?-[^}]*)?\}", t) or \
        re.fullmatch(r"\$([A-Za-z_][A-Za-z0-9_]*)", t)
    if m:
        var = m.group(1)
        val = env.get(var)
        if val is None:
            return None, var
        t = val
    if t.startswith("~"):
        t = os.path.expanduser(t)
    if not os.path.isabs(t):
        t = os.path.join(root, t)
    return os.path.normpath(t), var


def _iter_compose_sources(lines: List[str]):
    """Yield (index, newline, prefix, token, suffix, long_syntax) for sources."""
    for i, raw in enumerate(lines):
        nl = "\n" if raw.endswith("\n") else ""
        ln = raw[:-1] if nl else raw
        m = _SHORT_SRC_RE.match(ln)
        if m:
            yield i, nl, m.group(1), m.group(3), m.group(4) or "", False
            continue
        m = _LONG_SRC_RE.match(ln)
        if m:
            yield i, nl, m.group(1), m.group(3), "", True


def plan_data_moves(app: AppInfo, paths: List[str], dst_data: str,
                    container_subdirs: bool = False
                    ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
    """Return (moves, problems, skipped) for host data -> dst_data. Pure."""
    base = os.path.abspath(dst_data)
    moves: List[Dict[str, Any]] = []
    problems: List[Dict[str, Any]] = []
    skipped: List[str] = []
    for src in paths:
        if not os.path.isdir(src):
            skipped.append(src)
            continue
        owners = list(app.data_owners.get(src) or [])
        name = os.path.basename(src.rstrip("/")) or "data"
        sub = owners[0] if (container_subdirs and len(owners) == 1) else ""
        dst = os.path.join(base, sub, name) if sub else os.path.join(base, name)
        moves.append({"src": os.path.abspath(src), "dst": dst, "name": name,
                      "owners": owners})
    by_dst: Dict[str, List[Dict[str, Any]]] = {}
    for m in moves:
        by_dst.setdefault(os.path.normpath(m["dst"]), []).append(m)
    for dst, group in by_dst.items():
        if len(group) > 1:
            problems.append({"kind": "collision", "dst": dst,
                             "sources": [g["src"] for g in group],
                             "owners": [g["owners"] for g in group]})
        elif os.path.exists(dst):
            problems.append({"kind": "exists", "dst": dst, "src": group[0]["src"]})
        if os.path.abspath(group[0]["src"]) == os.path.abspath(dst):
            problems.append({"kind": "same", "dst": dst, "src": group[0]["src"]})
    return moves, problems, skipped


def _analyze_move_refs(app: AppInfo, moves: List[Dict[str, Any]],
                       old_root: str) -> Tuple[Dict[str, List[Dict[str, Any]]],
                                               List[Dict[str, Any]]]:
    """Which compose volume sources point at each move's source folder?"""
    try:
        text = read_text_file(app.compose_file or "")
    except OSError:
        return {}, list(moves)
    env = _read_env_values(os.path.join(old_root, ".env"))
    refs: Dict[str, List[Dict[str, Any]]] = {}
    for _i, _nl, _p, token, _s, _long in _iter_compose_sources(
            text.splitlines(keepends=True)):
        resolved, var = _resolve_compose_token(token, old_root, env)
        if not resolved:
            continue
        for m in moves:
            if os.path.normpath(resolved) == os.path.normpath(m["src"]):
                refs.setdefault(m["src"], []).append({"token": token, "var": var})
    unresolved = [m for m in moves if m["src"] not in refs]
    return refs, unresolved


def rewrite_compose_sources(app: AppInfo, moves: List[Dict[str, Any]],
                            old_root: str, yes: bool, dry_run: bool,
                            applied_out: Optional[List[Tuple[str, Optional[str]]]] = None
                            ) -> bool:
    """Rewrite compose volume sources pointing at moved folders."""
    compose_file = app.compose_file or ""
    try:
        text = read_text_file(compose_file)
    except OSError as e:
        report_file_error(compose_file, e, "read the compose file")
        return False
    env = _read_env_values(os.path.join(old_root, ".env"))
    mapping = {os.path.normpath(m["src"]): m["dst"] for m in moves}
    lines = text.splitlines(keepends=True)
    for idx, nl, prefix, token, suffix, long_syntax in list(
            _iter_compose_sources(lines)):
        resolved, _var = _resolve_compose_token(token, old_root, env)
        if not resolved:
            continue
        dst = mapping.get(os.path.normpath(resolved))
        if not dst:
            continue
        if long_syntax:
            lines[idx] = f"{prefix}{dst}{nl}"
        else:
            lines[idx] = f"{prefix}{dst}:{suffix}{nl}"
    new_text = "".join(lines)
    if new_text != text:
        bak = backup_file(compose_file)
        if not write_file_confirm(compose_file, new_text, yes, dry_run):
            if bak and not dry_run:
                try:
                    restore_file(compose_file, bak)
                except ToolError:
                    pass
            return False
        if applied_out is not None and not dry_run:
            applied_out.append((compose_file, bak))
    return True


def rewrite_env_refs(app: AppInfo, moves: List[Dict[str, Any]],
                     refs: Dict[str, List[Dict[str, Any]]], old_root: str,
                     yes: bool, dry_run: bool,
                     applied_out: Optional[List[Tuple[str, Optional[str]]]] = None,
                     env_path: Optional[str] = None) -> bool:
    """Rewrite `.env` values referenced by ${VAR} compose sources."""
    envf = env_path or os.path.join(old_root, ".env")
    if not os.path.isfile(envf):
        return True
    mapping = {os.path.normpath(m["src"]): m["dst"] for m in moves}
    try:
        text = read_text_file(envf)
    except OSError as e:
        report_file_error(envf, e, "read .env")
        return False
    lines = text.splitlines(keepends=True)
    changed = False
    for src, entries in refs.items():
        dst = mapping.get(os.path.normpath(src))
        if not dst:
            continue
        for ent in entries:
            var = ent.get("var")
            if not var:
                continue
            for i, raw in enumerate(lines):
                nl = "\n" if raw.endswith("\n") else ""
                ln = raw[:-1] if nl else raw
                m = re.match(r"^(\s*" + re.escape(str(var)) + r"\s*=\s*)(.*)$", ln)
                if not m:
                    continue
                value = m.group(2).strip().strip('"').strip("'")
                resolved, _v = _resolve_compose_token(value, old_root, {})
                if resolved and os.path.normpath(resolved) == os.path.normpath(src):
                    lines[i] = f"{m.group(1)}{dst}{nl}"
                    changed = True
    if not changed:
        return True
    bak = backup_file(envf)
    if not write_file_confirm(envf, "".join(lines), yes, dry_run):
        if bak and not dry_run:
            try:
                restore_file(envf, bak)
            except ToolError:
                pass
        return False
    if applied_out is not None and not dry_run:
        applied_out.append((envf, bak))
    return True


def _move_texts(app: AppInfo) -> List[str]:
    texts = []
    if app.compose_file and os.path.isfile(app.compose_file):
        try:
            texts.append(read_text_file(app.compose_file))
        except OSError:
            pass
    if app.service_root:
        envf = os.path.join(app.service_root, ".env")
        if os.path.isfile(envf):
            try:
                texts.append(read_text_file(envf))
            except OSError:
                pass
    return texts


def verify_move_rewrites(app: AppInfo, moves: List[Dict[str, Any]]) -> List[str]:
    """Problems when compose/.env still point at old paths or lost the new ones."""
    texts = _move_texts(app)
    problems = []
    for m in moves:
        old, new = m["src"], m["dst"]
        if any(old in t for t in texts):
            problems.append(f"{old} is still referenced after the rewrite")
        if not any(new in t for t in texts):
            problems.append(f"{new} is not referenced by compose/.env")
    return problems


def _print_move_problems(problems: List[Dict[str, Any]]) -> None:
    for p in problems:
        if p.get("kind") == "collision":
            print(f"   - {p.get('dst')} would receive both:")
            for src in p.get("sources") or []:
                print(f"       {src}")
        elif p.get("kind") == "exists":
            print(f"   - {p.get('dst')} already exists (from {p.get('src')})")
        else:
            print(f"   - {p.get('kind')}: {p.get('src')} -> {p.get('dst')}")


def _resolve_data_plan(args, app: AppInfo, paths: List[str], dst_data: str
                       ) -> Tuple[Optional[str], List[Dict[str, Any]], List[str],
                                  List[Dict[str, Any]], bool]:
    """Choose a safe destination for each data folder; ask when needed.

    Returns (dst_data, moves, skipped, problems, aborted). A None dst_data
    means "leave the data where it is".
    """
    base = os.path.abspath(dst_data)
    subdirs = False
    moves, problems, skipped = plan_data_moves(app, paths, base, subdirs)
    if not problems:
        return base, moves, skipped, [], False
    if all(p["kind"] == "collision" for p in problems) and \
            all(len(o) == 1 for p in problems for o in p["owners"]):
        subdirs = True
        moves, problems, skipped = plan_data_moves(app, paths, base, subdirs)
        if not problems:
            print(f"{C.DIM}note: identical folder names — using one folder per "
                  f"container under {base}{C.R}")
            return base, moves, skipped, [], False
    if not is_tty() or getattr(args, "yes", False):
        return base, moves, skipped, problems, True
    while True:
        print()
        print(f"{C.B}Data folders need a decision before I touch anything{C.R}")
        print("  I was about to move these host folders, but their new locations")
        print("  would land on each other or already contain something:")
        _print_move_problems(problems)
        choice = interactive_choice(
            "How should I place the data folders?",
            "Nothing has been changed yet. Choose 1 unless you know you want "
            "another layout.\n"
            "I will never merge two folders into one.",
            [("subdirs", "put each folder under its container's name",
              "safe default: <data-root>/<container>/<folder-name>"),
             ("newbase", "type a different data root folder",
              "for example /opt/dockdata (the default) or /srv/dockdata"),
             ("skip", "leave the data folders where they are",
              "only the app/compose files move; the app keeps using current paths"),
             ("abort", "stop and change nothing", "")],
            default_key="subdirs")
        if choice in (None, "abort"):
            return base, moves, skipped, problems, True
        if choice == "subdirs":
            subdirs = True
            moves, problems, skipped = plan_data_moves(app, paths, base, subdirs)
            if not problems:
                return base, moves, skipped, [], False
        elif choice == "newbase":
            ans = prompt_input(f"  New data root folder [{base}]: ").strip()
            if not ans:
                continue
            base = os.path.abspath(os.path.expanduser(ans))
            subdirs = False
            moves, problems, skipped = plan_data_moves(app, paths, base, subdirs)
            if not problems:
                return base, moves, skipped, [], False
        elif choice == "skip":
            return None, [], [], [], False


def cmd_move(args, ctx, apps):
    app = next((a for a in apps if a.name == args.app), None)
    if not app:
        return app_lookup_problem(apps, args.app, "move")
    if not app.service_root or not app.compose_file:
        return report_problem(
            f"no compose file/root for app '{app.name}' — refusing to move",
            fields=[("root", app.service_root or "(unknown)"),
                    ("compose", app.compose_file or "(unknown)")],
            fixes=[f"{PROG} list --wide", "add compose.yml to the project root"])

    new_name = args.rename or app.name
    dst_service = os.path.abspath(args.to or os.path.join(STD_SERVICE_ROOT, new_name))
    src_service = os.path.abspath(app.service_root)
    orig_compose = app.compose_file
    compose_name = os.path.basename(orig_compose)
    same_service = os.path.abspath(src_service) == dst_service
    renaming = bool(args.rename and args.rename != app.name)

    if not same_service:
        if dst_service.startswith(src_service + os.sep) or \
                src_service.startswith(dst_service + os.sep):
            return report_problem(
                "refusing to move a directory inside itself",
                fields=[("from", src_service), ("to", dst_service)],
                fixes=["choose a destination outside the current service dir"])
        if os.path.exists(dst_service):
            return report_problem(
                f"destination already exists: {dst_service}",
                fields=[("from", src_service), ("to", dst_service)],
                cause="the tool never merges two service directories",
                fixes=[f"ls -la {shq(dst_service)}",
                       f"{PROG} move {app.name} --to=<another path>"])

    # Project-internal data of a moving service travels with the service
    # directory; only data outside it is re-homed under the data root.
    external = [p for p in app.data_paths
                if same_service or not os.path.abspath(p).startswith(src_service + os.sep)]
    internal = [p for p in app.data_paths if p not in external]
    dst_data_arg = os.path.abspath(args.data_to or
                                   os.path.join(STD_DATA_ROOT, new_name))

    moves: List[Dict[str, Any]] = []
    skipped_data: List[str] = []
    problems: List[Dict[str, Any]] = []
    dst_data: Optional[str] = dst_data_arg
    if external:
        dst_data, moves, skipped_data, problems, aborted = _resolve_data_plan(
            args, app, external, dst_data_arg)
        if aborted:
            report_problem(
                "data placement needs a decision — nothing was changed",
                fields=[("app", app.name), ("data folders", "\n".join(external)),
                        ("wanted data root", dst_data_arg)],
                cause="two folders would share a destination, or the destination "
                      "already exists, and no safe choice could be made "
                      "non-interactively",
                fixes=[f"{PROG} move {app.name} --data-to=<a fresh empty folder>",
                       f"{PROG} list --wide",
                       "run interactively (no --yes) to choose a layout"],
                notes=["the tool never merges two folders into one"])
            return 1
    refs, unresolved = _analyze_move_refs(app, moves, src_service)
    if unresolved:
        if is_tty() and not args.yes:
            choice = interactive_choice(
                "Some data folders are not referenced by the compose file",
                "I could not find these host folders in the compose file, so I "
                "cannot update the app to use the new location. Moving them would "
                "leave the app pointing at nothing.\n"
                "Nothing has been changed yet.",
                [("skip", "leave these folders in place", "recommended"),
                 ("abort", "stop and change nothing", "")],
                default_key="skip")
            if choice in (None, "abort"):
                return 1
        for m in unresolved:
            skipped_data.append(m["src"])
        moves = [m for m in moves if m not in unresolved]
        if not moves and not same_service and not renaming:
            print(f"{C.YEL}nothing movable was found; leaving the app alone{C.R}")
            return 0

    print(f"app:      {app.name} -> {new_name}")
    print(f"service:  {src_service} -> {dst_service}")
    for m in moves:
        print(f"data:     {m['src']} -> {m['dst']}")
    for p in internal:
        print(f"data:     {p} {C.DIM}(travels with the service directory){C.R}")
    for s in skipped_data:
        print(f"{C.YEL}skip data {s} (left where it is){C.R}")

    if args.dry_run:
        if problems:
            _print_move_problems(problems)
            print(f"{C.DIM}DRY RUN: the apply step would ask you how to place "
                  f"the data folders. Nothing changed.{C.R}")
        else:
            print(f"{C.DIM}DRY RUN: no changes{C.R}")
        return 0

    if same_service and not renaming and not moves:
        print(f"{C.GRN}nothing to do: the app is already at {src_service} "
              f"and no data folder needs moving{C.R}")
        return 0

    replacements: Dict[str, str] = {}
    compose_backups: List[Tuple[str, Optional[str]]] = []
    down_done = False
    moved_service = False
    data_moves: List[Tuple[str, str]] = []
    def restart_original():
        if down_done and os.path.isfile(orig_compose):
            p = compose("-f", orig_compose, "up", "-d", cwd=src_service)
            if p.returncode != 0:
                eprint(f"{C.YEL}could not restart the original app: "
                       f"{first_line(p.stderr)}{C.R}")

    def rollback(reason: str, detail: str = ""):
        for f, bak in reversed(compose_backups):
            if bak:
                try:
                    restore_file(f, bak)
                    print(f"{C.YEL}rolled back {f}{C.R}")
                except ToolError as e:
                    eprint(f"{C.RED}{e.title}: {f}{C.R}")
        for src, dst in reversed(data_moves):
            try:
                if os.path.isdir(dst) and not os.path.exists(src):
                    move_dir(dst, src, use_tar=True)
            except Exception as e:  # noqa: BLE001
                eprint(f"{C.RED}rollback failed moving {dst} -> {src}: {e}{C.R}")
        if moved_service and os.path.isdir(dst_service) and not os.path.exists(src_service):
            try:
                move_dir(dst_service, src_service, use_tar=True)
            except Exception as e:  # noqa: BLE001
                eprint(f"{C.RED}rollback failed moving {dst_service} -> {src_service}: {e}{C.R}")
        restart_original()
        report_problem(
            f"move failed — {reason}",
            fields=[("from", src_service), ("to", dst_service),
                    ("compose", orig_compose),
                    ("state", detail or "see the messages above")],
            cause="the tool stopped at the first failing step and tried to undo the moves",
            fixes=[f"{PROG} doctor --app={shq(app.name)}",
                   f"check: ls -ld {shq(src_service)} {shq(dst_service)}",
                   "if a directory is stranded, move it back by hand before retrying"],
            notes=["the original containers are restarted when possible; no data is deleted"])

    if args.stop or app.state == "RUNNING":
        verb = "stop" if args.stop else "down"
        if not confirm(f"{verb} containers for {app.name}?", default=True, yes=args.yes):
            print("Aborted.")
            return 0
        p = compose("-f", orig_compose, verb, cwd=src_service)
        if p.returncode != 0:
            return _compose_problem(
                f"could not {verb} '{app.name}' — nothing was moved", p, src_service)
        down_done = True

    try:
        if not same_service:
            move_dir(src_service, dst_service, use_tar=args.tar)
            moved_service = True
            replacements[src_service] = dst_service

        # Data that belongs to the moved service directory comes along with it
        for p in internal:
            if os.path.isdir(p):
                # still at the old absolute path: it was moved outside the tree
                continue
            if moved_service and p.startswith(src_service + os.sep):
                carried = os.path.join(dst_service, os.path.relpath(p, src_service))
                if os.path.isdir(carried):
                    replacements[p] = carried
                    print(f"{C.DIM}data carried with the service: "
                          f"{p} -> {carried}{C.R}")
                    continue
            print(f"{C.YEL}skip missing data dir {p}{C.R}")

        if moves:
            for m in moves:
                src, dst = m["src"], m["dst"]
                if not os.path.isdir(src):
                    print(f"{C.YEL}skip missing data dir {src}{C.R}")
                    continue
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                except OSError as e:
                    raise RuntimeError(f"cannot create {os.path.dirname(dst)}: {e}")
                if os.path.exists(dst):
                    raise RuntimeError(f"data target exists: {dst}")
                move_dir(src, dst, use_tar=args.tar)
                data_moves.append((src, dst))
                replacements[src] = dst
                print(f"{C.GRN}moved data {src} -> {dst}{C.R}")

        if renaming:
            rename_map = rename_service_and_caddy(
                new_service_root=dst_service,
                old_project=app.name,
                new_project=new_name,
                yes=args.yes, dry_run=args.dry_run,
            )
            replacements.update(rename_map)

        if not same_service:
            app.compose_file = os.path.join(dst_service, compose_name)
            app.service_root = dst_service
        if replacements:
            if not rewrite_paths(app, replacements, yes=args.yes, dry_run=args.dry_run,
                                 applied_out=compose_backups):
                raise RuntimeError("path rewrite was declined or failed")
        if moves:
            if not rewrite_compose_sources(app, moves, src_service, yes=args.yes,
                                           dry_run=args.dry_run,
                                           applied_out=compose_backups):
                raise RuntimeError("compose volume rewrite failed")
            env_now = os.path.join(app.service_root or src_service, ".env")
            if not rewrite_env_refs(app, moves, refs, src_service, yes=args.yes,
                                    dry_run=args.dry_run,
                                    applied_out=compose_backups,
                                    env_path=env_now):
                raise RuntimeError(".env volume rewrite failed")
            verify = verify_move_rewrites(app, moves)
            if verify:
                raise RuntimeError("compose still points at old data: "
                                   + "; ".join(verify[:4]))
    except Exception as e:  # noqa: BLE001
        rollback(str(e))
        return 1

    if confirm(f"Start containers for {new_name} now?", default=True, yes=args.yes):
        p = compose("-f", app.compose_file, "up", "-d", cwd=dst_service)
        if p.returncode != 0:
            return report_problem(
                f"'{new_name}' was moved but did not start",
                fields=[("compose", app.compose_file),
                        ("cwd", dst_service),
                        ("error", first_line(p.stderr) or f"exit {p.returncode}")],
                cause="the app's own compose/config failed after the move",
                fixes=[f"docker compose -f {shq(app.compose_file)} config",
                       f"docker compose -f {shq(app.compose_file)} up -d",
                       "the files are in their new locations; nothing was deleted"],
                notes=["run `docker logs` on the failing service for the app error"])
    print(f"{C.GRN}move complete: {new_name}{C.R}")
    if moves:
        print(f"{C.DIM}rollback data: {PROG} move {new_name} --data-to=<old data root> "
              f"(or move the folders back by hand){C.R}")
    return 0

# =============================================================================
# RENAME
# =============================================================================

def rename_service_and_caddy(new_service_root: str, old_project: str, new_project: str,
                             yes: bool, dry_run: bool,
                             caddy_files: Optional[List[str]] = None) -> Dict[str, str]:
    """Rename old_project_* -> new_project_* in compose and matching caddy sites."""
    replacements: Dict[str, str] = {}
    compose_file = None
    for fn in COMPOSE_NAMES:
        p = os.path.join(new_service_root, fn)
        if os.path.isfile(p):
            compose_file = p
            break
    if not compose_file:
        report_problem(
            f"no compose file to rename in {new_service_root}",
            fields=[("looked for", ", ".join(COMPOSE_NAMES))],
            fixes=[f"{PROG} list --wide"])
        return replacements
    try:
        text = read_text_file(compose_file)
    except OSError as e:
        report_file_error(compose_file, e, "read")
        return replacements
    text2 = re.sub(r"(container_name:\s*)" + re.escape(old_project) + r"_",
                   r"\1" + new_project + "_", text)
    text2 = re.sub(r"^(\s{2})" + re.escape(old_project) + r"_", r"\1" + new_project + "_",
                   text2, flags=re.M)
    text2 = re.sub(r"\b" + re.escape(old_project) + r"_", new_project + "_", text2)
    if text2 != text:
        if write_file_confirm(compose_file, text2, yes, dry_run):
            replacements[f"{old_project}_"] = f"{new_project}_"

    for cf in caddy_files or []:
        if not os.path.isfile(cf):
            continue
        try:
            ctext = read_text_file(cf)
        except OSError as e:
            report_file_error(cf, e, "read")
            continue
        cnew = re.sub(r"\b" + re.escape(old_project) + r"_", new_project + "_", ctext)
        if cnew != ctext:
            if write_file_confirm(cf, cnew, yes, dry_run):
                print(f"  {C.DIM}rewrote caddy upstream(s) in {cf}{C.R}")
            else:
                print(f"{C.YEL}declined: caddy site {cf} still points at "
                      f"{old_project}_*{C.R}")
    return replacements


def cmd_rename(args, ctx, apps):
    spec_old, new = args.old, args.new
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", new or ""):
        return report_problem(
            f"invalid new name: {new!r}",
            fields=[("allowed", "letters, digits, . _ -")],
            fixes=["choose a name that is also a valid docker service/container name"])
    if "/" in spec_old:
        app_name, old_name = spec_old.split("/", 1)
        app = next((a for a in apps if a.name == app_name), None)
        if not app:
            return app_lookup_problem(apps, app_name, "rename")
        if not app.compose_file:
            return report_problem(
                f"no compose file for app '{app.name}'",
                fixes=[f"{PROG} list --wide"])
        try:
            text = read_text_file(app.compose_file)
        except OSError as e:
            return report_file_error(app.compose_file, e, "read")
        new_text = re.sub(r"\b" + re.escape(old_name) + r"\b", new, text)
        if new_text == text:
            return report_problem(
                f"'{old_name}' does not appear in {app.compose_file}",
                fields=[("app", app.name),
                        ("containers", ", ".join(ci.name for ci in app.containers) or "(none)")],
                fixes=[f"{PROG} doctor --app={shq(app.name)}",
                       f"{PROG} list --wide"])
        if not write_file_confirm(app.compose_file, new_text, args.yes, args.dry_run):
            return 0
        for cf in app.caddy_site_files:
            if not os.path.isfile(cf):
                continue
            try:
                t = read_text_file(cf)
            except OSError as e:
                report_file_error(cf, e, "read")
                continue
            nt = re.sub(r"\b" + re.escape(old_name) + r"\b", new, t)
            if nt != t:
                if not write_file_confirm(cf, nt, args.yes, args.dry_run):
                    print(f"{C.YEL}declined: {cf} still points at {old_name}{C.R}")
        print(f"{C.GRN}renamed {old_name} -> {new} in {app.name}{C.R}")
        print(f"{C.DIM}run the app: docker compose -f {shq(app.compose_file)} up -d{C.R}")
        return 0
    app = next((a for a in apps if a.name == spec_old), None)
    if not app:
        return app_lookup_problem(apps, spec_old, "rename")
    rename_service_and_caddy(app.service_root, spec_old, new,
                             yes=args.yes, dry_run=args.dry_run,
                             caddy_files=app.caddy_site_files)
    print(f"{C.GRN}rename issued for {spec_old} -> {new}{C.R}")
    return 0

# =============================================================================
# GIT AWARENESS (read-only; the tool never clones or pulls)
# =============================================================================

def _git_dir(path: str) -> Optional[str]:
    dot = os.path.join(path, ".git")
    if os.path.isdir(dot):
        return dot
    if os.path.isfile(dot):
        try:
            text = read_text_file(dot)
        except OSError:
            return None
        m = re.search(r"gitdir:\s*(.+)", text)
        if m:
            gd = m.group(1).strip()
            if not os.path.isabs(gd):
                gd = os.path.normpath(os.path.join(path, gd))
            return gd if os.path.isdir(gd) else None
    return None


def _git_config(gitdir: str) -> Dict[str, Dict[str, str]]:
    try:
        text = read_text_file(os.path.join(gitdir, "config"))
    except OSError:
        return {}
    remotes: Dict[str, Dict[str, str]] = {}
    cur: Optional[str] = None
    for line in text.splitlines():
        m = re.match(r'^\s*\[remote\s+"([^"]+)"\]', line)
        if m:
            cur = m.group(1)
            remotes.setdefault(cur, {})
            continue
        if line.strip().startswith("["):
            cur = None
            continue
        m = re.match(r"^\s*(\w+)\s*=\s*(.*)$", line)
        if m and cur:
            remotes[cur][m.group(1)] = m.group(2).strip()
    return remotes


def _git_head(gitdir: str) -> Tuple[str, str]:
    try:
        head = read_text_file(os.path.join(gitdir, "HEAD")).strip()
    except OSError:
        return "", ""
    if not head.startswith("ref: "):
        return "(detached)", head[:40]
    ref = head[5:].strip()
    branch = ref.rsplit("/", 1)[-1]
    for p in (os.path.join(gitdir, ref),
              os.path.join(gitdir, "refs", "heads", branch)):
        try:
            sha = read_text_file(p).strip().split()[0]
            if sha:
                return branch, sha
        except OSError:
            pass
    try:
        for line in read_text_file(os.path.join(gitdir, "packed-refs")).splitlines():
            if line.startswith(("#", "^")):
                continue
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref:
                return branch, parts[0]
    except OSError:
        pass
    return branch, ""


def git_info(path: Optional[str],
             include_status: bool = True) -> Optional[Dict[str, Any]]:
    """Read .git without requiring the git binary. Never touches the network.

    include_status=False skips all git subprocesses (config/HEAD only), which
    keeps a TUI selection instant; the default preserves full dirty state.
    """
    if not path or not os.path.isdir(path):
        return None
    gitdir = _git_dir(path)
    if not gitdir:
        return None
    remotes = _git_config(gitdir)
    origin = remotes.get("origin") or {}
    branch, commit = _git_head(gitdir)
    dirty: Optional[int] = None
    if include_status and shutil.which("git"):
        env = {"GIT_OPTIONAL_LOCKS": "0"}
        try:
            st = run(["git", "-C", path, "status", "--porcelain=v1"],
                     timeout=10, env=env)
            if st.returncode == 0:
                dirty = len([x for x in (st.stdout or "").splitlines() if x.strip()])
            br = run(["git", "-C", path, "rev-parse", "--abbrev-ref", "HEAD"],
                     timeout=5, env=env)
            if br.returncode == 0 and br.stdout.strip():
                branch = br.stdout.strip()
            sh = run(["git", "-C", path, "rev-parse", "HEAD"], timeout=5, env=env)
            if sh.returncode == 0 and sh.stdout.strip():
                commit = sh.stdout.strip()
        except ToolError:
            pass
    return {
        "root": path,
        "gitdir": gitdir,
        "remote": origin.get("url", ""),
        "remotes": {k: v.get("url", "") for k, v in remotes.items()},
        "branch": branch,
        "commit": commit,
        "dirty": dirty,
    }


def _git_auth_fixes(url: str) -> List[str]:
    return [
        "store the credential OUTSIDE the repo (never commit it):",
        "  option A — a one-off environment token:",
        "    GIT_TOKEN=... git -c credential.helper='' pull   # never commit it",
        "  option B — let git store it once:",
        "    git config --global credential.helper store",
        "    git pull   # then: chmod 600 ~/.git-credentials",
        "  option C — SSH instead of HTTPS:",
        "    git remote set-url origin git@github.com:<org>/<repo>.git",
        "verify: git -C <app-root> ls-remote --heads origin",
    ]


def check_git_remote(app: AppInfo) -> bool:
    """Opt-in network probe used by `doctor --check-git`."""
    gi = app.git or git_info(app.service_root)
    if not gi:
        return True
    app.git = gi
    remote = gi.get("remote") or ""
    if not remote:
        report_problem(
            f"app '{app.name}' has a git repo but no origin remote",
            fields=[("root", app.service_root or "?")],
            cause="this checkout cannot fetch updates; it is not linked to a repository",
            fixes=["git remote add origin <url>   # or re-clone it",
                   f"then: {PROG} doctor --app={app.name} --check-git"])
        return False
    if not shutil.which("git"):
        report_problem(
            "the git CLI is not installed — cannot check the remote",
            fields=[("repo", redact_secrets(remote)),
                    ("root", app.service_root or "?")],
            cause="the tool can read .git but needs `git` to test connectivity",
            fixes=install_hints("git") + [f"then: {PROG} doctor --app={app.name} --check-git"])
        return False
    env = {"GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never",
           "GIT_ASKPASS": "false", "SSH_ASKPASS": "false"}
    try:
        p = run(["git", "-C", app.service_root or ".", "ls-remote",
                 "--heads", "origin"], timeout=10, env=env)
    except ToolError as e:
        report_problem(f"cannot reach the git remote for app {app.name}",
                       fields=[("repo", redact_secrets(remote)),
                               ("root", app.service_root or "?"),
                               ("error", e.args[0] if e.args else "timeout")],
                       cause="git did not answer in time",
                       fixes=["check the network/proxy then retry",
                              f"git -C {shq(app.service_root or '.')} ls-remote --heads origin"])
        return False
    if p.returncode == 0:
        return True
    err = (p.stderr or "").strip()
    low = err.lower()
    cause = "git could not fetch the remote"
    fixes = _git_auth_fixes(remote)
    if any(x in low for x in ("could not read username", "authentication failed",
                              "terminal prompts disabled", "403", "401",
                              "invalid username or password")):
        cause = ("private repository and this host has no usable credential "
                 "(git prompts were disabled on purpose)")
    elif any(x in low for x in ("repository not found", "404", "not found")):
        cause = "the repository does not exist, or the token cannot see it (wrong org/scope)"
    elif any(x in low for x in ("could not resolve host", "name or service not known",
                                "temporary failure in name resolution")):
        cause = "DNS cannot resolve the git host"
        host = re.sub(r"^https?://([^/]+).*", r"\1", remote)
        fixes = ["check /etc/resolv.conf and outbound DNS",
                 f"curl -I https://{host}"]
    elif any(x in low for x in ("connection timed out", "failed to connect",
                                "connection refused", "network is unreachable")):
        cause = "the git host is unreachable from this VPS (firewall/proxy/egress)"
        fixes = ["curl -I " + shq(remote), "check the proxy: env | grep -i proxy",
                 "open outbound 443 (or 22 for SSH) in the firewall"]
    elif "ssl certificate" in low:
        cause = "TLS certificate verification failed"
        fixes = ["update ca-certificates",
                 "or set the corporate CA bundle (GIT_SSL_CAINFO)"]
    elif "host key verification failed" in low:
        cause = "the SSH host key is not trusted yet"
        fixes = ["ssh-keyscan github.com >> ~/.ssh/known_hosts   # verify the key first",
                 "ssh -T git@github.com"]
    elif "permission denied (publickey)" in low:
        cause = "the SSH key on this host is not authorized for the repository"
        fixes = ["ssh-add -l   # is the key loaded?",
                 "add ~/.ssh/id_ed25519.pub to the repo/org deploy keys",
                 "ssh -T git@github.com"]
    report_problem(
        f"cannot reach the git remote for app {app.name}",
        fields=[("repo", redact_secrets(remote)),
                ("root", app.service_root or "?"),
                ("branch", gi.get("branch") or "?"),
                ("commit", (gi.get("commit") or "?")[:12]),
                ("tried", "git ls-remote --heads origin  (10s, prompts disabled)"),
                ("error", first_line(err) or f"exit {p.returncode}")],
        cause=cause, fixes=fixes)
    return False


# =============================================================================
# CLOUDFLARE DNS  (optional: point the app's domains at the importing VPS)
# =============================================================================

# An API token (Dashboard -> My Profile -> API Tokens) needs Zone:Read and
# DNS:Edit for the zones it should touch. The token is never written into a
# bundle: the source host is exported; the target host has its own credential.
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"
CLOUDFLARE_TOKEN_FILE = os.path.expanduser("~/.cloudflarekey")
CLOUDFLARE_TIMEOUT = 15
CLOUDFLARE_DNS_TYPES = ("A", "AAAA", "CNAME")
PUBLIC_IPV4_URLS = [
    "https://api.ipify.org",
    "https://ipv4.icanhazip.com",
    "https://checkip.amazonaws.com",
]
PUBLIC_IPV6_URLS = [
    "https://api6.ipify.org",
    "https://ipv6.icanhazip.com",
]


class CloudflareError(RuntimeError):
    """Cloudflare/API/transport error with no secret in the message."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


def _norm_dns_name(name: Any) -> str:
    s = str(name or "").strip().lower()
    return s[:-1] if s.endswith(".") else s


def _is_dns_name(name: str) -> bool:
    """A plain FQDN usable as a CNAME target (no wildcard, no zone apex rules)."""
    n = _norm_dns_name(name)
    if not n or n.startswith("*.") or len(n) > 253:
        return False
    if normalize_ip(n):
        return False
    labels = n.split(".")
    if len(labels) < 2:
        return False
    return all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
               for label in labels)


def _dns_hostname(raw: Any) -> str:
    """The hostname part of a Caddy-style site address (scheme/port/path)."""
    s = str(raw or "").strip()
    if not s:
        return ""
    url = s if "://" in s else "//" + s
    try:
        host = urllib.parse.urlsplit(url).hostname
    except ValueError:
        host = None
    return _norm_dns_name(host or "")


def normalize_ip(value: Any, version: Optional[int] = None) -> Optional[str]:
    if value is None:
        return None
    try:
        ip = ipaddress.ip_address(str(value).strip().strip("[]"))
    except ValueError:
        return None
    if version is not None and ip.version != version:
        return None
    return str(ip)


def _cloudflare_token_from_text(text: str) -> Optional[str]:
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            obj = None
        if isinstance(obj, dict):
            for key in ("CLOUDFLARE_API_TOKEN", "cloudflare_api_token",
                        "api_token", "token"):
                val = obj.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.lower().startswith("export "):
            s = s[7:].strip()
        if "=" in s:
            key, val = s.split("=", 1)
            if key.strip().upper() in ("CLOUDFLARE_API_TOKEN", "CF_API_TOKEN",
                                       "API_TOKEN"):
                val = val.strip().strip("'\"").strip()
                if val:
                    return val
            continue
        val = s.strip("'\"").strip()
        if val:
            # A flat file may contain just the token.
            return val
    return None


def find_cloudflare_token() -> Tuple[Optional[str], str, List[str]]:
    """Token from CLOUDFLARE_API_TOKEN, then an explicit file, then
    ~/.cloudflarekey. The file may hold the bare token, KEY=value, or JSON."""
    notes: List[str] = []
    env_token = (os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
    if env_token:
        return env_token, "CLOUDFLARE_API_TOKEN", notes
    explicit = (os.environ.get("CLOUDFLARE_API_TOKEN_FILE") or "").strip()
    paths = ([os.path.expanduser(explicit)] if explicit
             else [os.path.expanduser(CLOUDFLARE_TOKEN_FILE)])
    for path in paths:
        if not os.path.isfile(path):
            if explicit:
                notes.append(f"Cloudflare token file not found: {path}")
            continue
        try:
            raw = read_text_file(path)
        except OSError as e:
            notes.append(f"cannot read Cloudflare token file {path}: "
                         f"{getattr(e, 'strerror', None) or e}")
            continue
        token = _cloudflare_token_from_text(raw)
        if token:
            try:
                if (os.stat(path).st_mode & 0o077):
                    notes.append(f"{path} is readable by other users; "
                                 f"run: chmod 600 {path}")
            except OSError:
                pass
            return token, path, notes
        notes.append(f"no API token found in {path}")
    return None, "", notes


def _cloudflare_error_text(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    parts = []
    for err in data.get("errors") or []:
        if isinstance(err, dict):
            code = err.get("code")
            msg = err.get("message") or ""
            parts.append(f"{code} {msg}".strip())
        else:
            parts.append(str(err))
    return "; ".join(p for p in parts if p)


def cf_api(method: str, path: str, token: str, payload: Any = None,
           query: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    qs = urllib.parse.urlencode(query) if query else ""
    url = CLOUDFLARE_API + path + (("?" + qs) if qs else "")
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "deploy-tools",
    }
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers,
                                 method=method.upper())
    raw = ""
    try:
        with urllib.request.urlopen(req, timeout=CLOUDFLARE_TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            raw = ""
        detail = ""
        try:
            detail = _cloudflare_error_text(json.loads(raw))
        except (json.JSONDecodeError, TypeError):
            detail = first_line(raw)
        raise CloudflareError(
            f"Cloudflare API {method.upper()} {path} failed "
            f"({e.code}): {detail or e.reason}", e.code)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        reason = getattr(e, "reason", None) or e
        raise CloudflareError(f"cannot reach Cloudflare: {reason}")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise CloudflareError("Cloudflare returned a non-JSON response")
    if not data.get("success"):
        raise CloudflareError(_cloudflare_error_text(data) or "request failed")
    return data


def cf_paged(path: str, token: str, query: Optional[Dict[str, Any]] = None,
             per_page: int = 100, max_pages: int = 500) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    page = 1
    while page <= max_pages:
        q = dict(query or {})
        q["page"] = page
        q["per_page"] = per_page
        data = cf_api("GET", path, token, query=q)
        out.extend(r for r in (data.get("result") or []) if isinstance(r, dict))
        try:
            total = int((data.get("result_info") or {}).get("total_pages") or 1)
        except (TypeError, ValueError):
            total = 1
        if page >= total:
            break
        page += 1
    return out


def _fetch_public_ip(urls: List[str], version: int,
                     timeout: float = 2.5) -> Optional[str]:
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "deploy-tools"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                text = resp.read(256).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - the next service may answer
            continue
        for line in text.splitlines():
            ip = normalize_ip(line.strip(), version)
            if ip:
                return ip
    return None


def detect_public_ips(ipv4: Any = None, ipv6: Any = None
                      ) -> Tuple[Optional[str], Optional[str], List[str]]:
    """Public IPv4/IPv6 of this host, with optional explicit overrides."""
    notes: List[str] = []
    v4 = normalize_ip(ipv4, 4)
    v6 = normalize_ip(ipv6, 6)
    if ipv4 and not v4:
        notes.append(f"ignoring invalid IPv4: {ipv4}")
    if ipv6 and not v6:
        notes.append(f"ignoring invalid IPv6: {ipv6}")
    if not v4:
        v4 = _fetch_public_ip(PUBLIC_IPV4_URLS, 4)
    if not v6:
        v6 = _fetch_public_ip(PUBLIC_IPV6_URLS, 6)
    return v4, v6, notes


@dataclass
class CloudflareDnsSnapshot:
    zones: List[Dict[str, Any]] = field(default_factory=list)
    records_by_name: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    notes: List[str] = field(default_factory=list)


def cloudflare_snapshot(token: str) -> CloudflareDnsSnapshot:
    snap = CloudflareDnsSnapshot()
    snap.zones = cf_paged("/zones", token, per_page=50)
    for zone in snap.zones:
        zid = str(zone.get("id") or "")
        zname = str(zone.get("name") or "")
        if not zid:
            continue
        try:
            records = cf_paged(f"/zones/{zid}/dns_records", token, per_page=100)
        except CloudflareError as e:
            snap.notes.append(f"zone {zname or zid}: cannot list DNS records "
                              f"({e}); its domains are skipped")
            continue
        for raw in records:
            rec = dict(raw)
            rec["_zone_id"] = zid
            rec["_zone_name"] = zname
            name = _norm_dns_name(rec.get("name"))
            if name:
                snap.records_by_name.setdefault(name, []).append(rec)
    return snap


def _zone_for_name(name: str, zones: List[Dict[str, Any]]
                   ) -> Optional[Dict[str, Any]]:
    n = _norm_dns_name(name)
    if n.startswith("*."):
        n = n[2:]
    best = None
    best_len = -1
    for zone in zones:
        zn = _norm_dns_name(zone.get("name"))
        if not zn:
            continue
        if n == zn or n.endswith("." + zn):
            if len(zn) > best_len:
                best = zone
                best_len = len(zn)
    return best


def _resolve_host_ips(host: str) -> set:
    try:
        infos = socket.getaddrinfo(host, None)
    except (OSError, UnicodeError):
        return set()
    out = set()
    for info in infos:
        try:
            raw = info[4][0]
        except (IndexError, TypeError):
            continue
        ip = normalize_ip(str(raw).split("%", 1)[0])
        if ip:
            out.add(ip)
    return out


def _resolve_origin_ips(name: str, snapshot: CloudflareDnsSnapshot,
                        cache: Dict[str, set], external_cache: Dict[str, set],
                        depth: int = 0) -> set:
    """IPs of a name using Cloudflare record content first (so proxying does
    not hide the origin), then public DNS for names outside the token's zones."""
    key = _norm_dns_name(name)
    if not key:
        return set()
    if key in cache:
        return cache[key]
    if depth > 10:
        return set()
    recs = snapshot.records_by_name.get(key) or []
    cnames = [r for r in recs if r.get("type") == "CNAME"]
    if cnames:
        target = _norm_dns_name(cnames[0].get("content"))
        if target and target in snapshot.records_by_name:
            ips = _resolve_origin_ips(target, snapshot, cache, external_cache,
                                      depth + 1)
        else:
            ips = external_cache.get(target)
            if ips is None:
                ips = _resolve_host_ips(target)
                external_cache[target] = ips
    else:
        ips = set()
        for rec in recs:
            if rec.get("type") in ("A", "AAAA"):
                ip = normalize_ip(rec.get("content"))
                if ip:
                    ips.add(ip)
        if not ips and not recs:
            ips = external_cache.get(key)
            if ips is None:
                ips = _resolve_host_ips(key)
                external_cache[key] = ips
    cache[key] = ips
    return ips


def _record_brief(rec: Dict[str, Any]) -> str:
    typ = str(rec.get("type") or "?")
    content = str(rec.get("content") or "")
    proxied = " (proxied)" if rec.get("proxied") else ""
    return f"{typ} {content}{proxied}"


def _web_summary(records: List[Dict[str, Any]]) -> str:
    web = [r for r in records if r.get("type") in CLOUDFLARE_DNS_TYPES]
    if not web:
        return "(none)"
    ordered = sorted(web, key=lambda r: (str(r.get("type") or ""),
                                         str(r.get("content") or "")))
    return ", ".join(_record_brief(r) for r in ordered)


def _records_match_source(records: List[Dict[str, Any]],
                          src4: Optional[str], src6: Optional[str],
                          snapshot: CloudflareDnsSnapshot,
                          cache: Dict[str, set],
                          external_cache: Dict[str, set]) -> Optional[bool]:
    results: List[Optional[bool]] = []
    for rec in records:
        typ = rec.get("type")
        if typ == "A":
            results.append(None if not src4 else
                           normalize_ip(rec.get("content"), 4) == src4)
        elif typ == "AAAA":
            results.append(None if not src6 else
                           normalize_ip(rec.get("content"), 6) == src6)
        elif typ == "CNAME":
            target = _norm_dns_name(rec.get("content"))
            wanted = {ip for ip in (src4, src6) if ip}
            if not target or not wanted:
                results.append(None)
            else:
                got = _resolve_origin_ips(target, snapshot, cache, external_cache)
                results.append(bool(got & wanted) if got else None)
        else:
            results.append(None)
    if not results:
        return None
    if any(r is False for r in results):
        return False
    if all(r is True for r in results):
        return True
    return None


def _find_target_candidates(snapshot: CloudflareDnsSnapshot,
                            target_ips: List[str],
                            exclude_names: set) -> List[Dict[str, Any]]:
    """Hostnames in the token's zones that already point at the new server."""
    wanted = {ip for ip in target_ips if ip}
    if not wanted:
        return []
    exclude = {_norm_dns_name(n) for n in exclude_names}
    cache: Dict[str, set] = {}
    external_cache: Dict[str, set] = {}
    found: Dict[str, Dict[str, Any]] = {}
    for name, recs in snapshot.records_by_name.items():
        if name.startswith("*.") or name in exclude:
            continue
        for rec in recs:
            typ = rec.get("type")
            if typ not in ("A", "AAAA"):
                continue
            ip = normalize_ip(rec.get("content"))
            if ip and ip in wanted:
                found[name] = {
                    "name": name,
                    "kind": typ,
                    "zone_id": rec.get("_zone_id"),
                    "zone_name": rec.get("_zone_name"),
                    "detail": f"{typ} {rec.get('content')}",
                }
                break
    for name, recs in snapshot.records_by_name.items():
        if name in found or name.startswith("*.") or name in exclude:
            continue
        cnames = [r for r in recs if r.get("type") == "CNAME"]
        if not cnames:
            continue
        if any(_norm_dns_name(r.get("content")).endswith(".cfargotunnel.com")
               for r in cnames):
            continue
        origin = _resolve_origin_ips(name, snapshot, cache, external_cache)
        if origin & wanted:
            rec = cnames[0]
            found[name] = {
                "name": name,
                "kind": "CNAME",
                "zone_id": rec.get("_zone_id"),
                "zone_name": rec.get("_zone_name"),
                "detail": f"CNAME {rec.get('content')}",
            }
    return sorted(found.values(), key=lambda c: c["name"])


def _record_restore_payload(rec: Dict[str, Any]) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "type": rec.get("type"),
        "name": rec.get("name"),
        "content": rec.get("content"),
        "ttl": rec.get("ttl") or 1,
        "proxied": bool(rec.get("proxied", False)),
    }
    return _with_record_meta(payload, rec)


def _with_record_meta(payload: Dict[str, Any],
                      base: Dict[str, Any]) -> Dict[str, Any]:
    for key in ("comment", "tags"):
        if base.get(key) is not None:
            payload[key] = base.get(key)
    return payload


def _new_record_payload(name: str, typ: str, content: str,
                        base: Optional[Dict[str, Any]] = None
                        ) -> Dict[str, Any]:
    base = base or {}
    proxied = bool(base.get("proxied", False))
    try:
        ttl = int(base.get("ttl") or 1)
    except (TypeError, ValueError):
        ttl = 1
    payload: Dict[str, Any] = {
        "type": typ, "name": name, "content": content,
        "ttl": 1 if proxied else ttl, "proxied": proxied,
    }
    return _with_record_meta(payload, base)


def _cf_record_model(records: List[Dict[str, Any]], typ: str
                     ) -> Optional[Dict[str, Any]]:
    matches = sorted((r for r in records if r.get("type") == typ),
                     key=lambda r: str(r.get("id") or ""))
    return matches[0] if matches else None


def _cf_current_records(token: str, zone_id: str,
                        name: str) -> List[Dict[str, Any]]:
    rows = cf_paged(f"/zones/{zone_id}/dns_records", token,
                    {"name": name}, per_page=100)
    return [r for r in rows if _norm_dns_name(r.get("name")) == name]


def _cf_change_ops(current: List[Dict[str, Any]],
                   change: Dict[str, Any]) -> List[Tuple[str, Any, Any]]:
    """(delete, record, None) / (patch, record, {"content": new}) /
    (create, payload, None), ordered so conflicting types are removed first."""
    name = change["name"]
    web = [r for r in current if r.get("type") in CLOUDFLARE_DNS_TYPES]
    other = [r for r in current if r.get("type") not in CLOUDFLARE_DNS_TYPES]
    mode = change.get("mode")
    ops: List[Tuple[str, Any, Any]] = []
    if mode == "direct":
        wanted: Dict[str, str] = {}
        for fam in change.get("families") or []:
            ip = (change.get("ips") or {}).get(fam)
            if ip:
                wanted[fam] = ip
        if not wanted:
            raise CloudflareError(
                f"no target IP is available for the requested record type(s) "
                f"of {name}")
        chosen: Dict[str, Dict[str, Any]] = {}
        for fam in wanted:
            rec = _cf_record_model(web, fam)
            if rec:
                chosen[fam] = rec
        # Keep proxy/TTL settings even when the only old record has a family
        # the new server no longer offers (AAAA-only -> IPv4-only).
        base = (chosen.get("A") or chosen.get("AAAA")
                or _cf_record_model(web, "CNAME")
                or _cf_record_model(web, "A")
                or _cf_record_model(web, "AAAA"))
        reused = {str(r.get("id")) for r in chosen.values() if r.get("id")}
        for rec in web:
            if str(rec.get("id")) not in reused:
                ops.append(("delete", rec, None))
        for fam, rec in chosen.items():
            if normalize_ip(rec.get("content"), 4 if fam == "A" else 6) \
                    != wanted[fam]:
                ops.append(("patch", rec, {"content": wanted[fam]}))
        for fam, content in wanted.items():
            if fam not in chosen:
                ops.append(("create",
                            _new_record_payload(name, fam, content, base), None))
        return ops
    if mode == "cname":
        target = _norm_dns_name(change.get("target"))
        if not target:
            raise CloudflareError(f"missing CNAME target for {name}")
        if target == name:
            raise CloudflareError(f"CNAME loop: {name} cannot point to itself")
        cnames = sorted((r for r in web if r.get("type") == "CNAME"),
                        key=lambda r: str(r.get("id") or ""))
        chosen_cname = cnames[0] if cnames else None
        if chosen_cname is None and other:
            conflict = ", ".join(sorted({str(r.get("type") or "?")
                                         for r in other}))
            raise CloudflareError(
                f"cannot add a CNAME for {name}: other records exist "
                f"({conflict}); a CNAME cannot coexist with them")
        base = (chosen_cname or _cf_record_model(web, "A")
                or _cf_record_model(web, "AAAA"))
        reused = {str(chosen_cname.get("id"))} if chosen_cname else set()
        for rec in web:
            if str(rec.get("id")) not in reused:
                ops.append(("delete", rec, None))
        if chosen_cname:
            if _norm_dns_name(chosen_cname.get("content")) != target:
                ops.append(("patch", chosen_cname, {"content": target}))
        else:
            ops.append(("create",
                        _new_record_payload(name, "CNAME", target, base), None))
        return ops
    raise CloudflareError(f"unknown DNS change mode: {mode!r}")


def _cf_execute_ops(token: str, zone_id: str,
                    ops: List[Tuple[str, Any, Any]]) -> List[Tuple[str, Any, Any]]:
    done: List[Tuple[str, Any, Any]] = []
    try:
        for kind, rec, extra in ops:
            if kind == "delete":
                cf_api("DELETE", f"/zones/{zone_id}/dns_records/{rec['id']}", token)
                done.append((kind, rec, extra))
            elif kind == "patch":
                cf_api("PATCH", f"/zones/{zone_id}/dns_records/{rec['id']}",
                       token, payload=extra)
                done.append((kind, rec, extra))
            elif kind == "create":
                data = cf_api("POST", f"/zones/{zone_id}/dns_records",
                              token, payload=rec)
                done.append((kind, dict(data.get("result") or {}), None))
            else:
                raise CloudflareError(f"unknown DNS operation: {kind}")
    except CloudflareError as e:
        rollback_errors: List[str] = []
        for kind, rec, extra in reversed(done):
            try:
                if kind == "create" and rec.get("id"):
                    cf_api("DELETE",
                           f"/zones/{zone_id}/dns_records/{rec['id']}", token)
                elif kind == "delete":
                    cf_api("POST", f"/zones/{zone_id}/dns_records",
                           token, payload=_record_restore_payload(rec))
                elif kind == "patch":
                    cf_api("PATCH",
                           f"/zones/{zone_id}/dns_records/{rec['id']}",
                           token, payload={"content": rec.get("content") or ""})
            except CloudflareError as rb:
                rollback_errors.append(str(rb))
        suffix = ("; rollback incomplete: " + "; ".join(rollback_errors[:3])
                  if rollback_errors else "; the changes for this name were rolled back")
        raise CloudflareError(str(e) + suffix, getattr(e, "status", None))
    return done


def _describe_ops(ops: List[Tuple[str, Any, Any]]) -> str:
    parts = []
    for kind, rec, extra in ops:
        if kind == "create":
            parts.append(f"create {rec.get('type')} {rec.get('content')}")
        elif kind == "delete":
            parts.append(f"remove {rec.get('type')} {rec.get('content')}")
        elif kind == "patch":
            parts.append(f"update {rec.get('type')} {rec.get('content')} -> "
                         f"{(extra or {}).get('content')}")
    return "; ".join(parts)


def _cf_apply_change(token: str, change: Dict[str, Any]) -> str:
    zone_id = str(change.get("zone_id") or "")
    name = _norm_dns_name(change.get("name"))
    if not zone_id or not name:
        raise CloudflareError("DNS change has no zone or name")
    current = _cf_current_records(token, zone_id, name)
    ops = _cf_change_ops(current, change)
    if not ops:
        return "already correct"
    text = _describe_ops(ops)
    _cf_execute_ops(token, zone_id, ops)
    return text


@dataclass
class CloudflareDnsPlan:
    token: str = ""
    token_source: str = ""
    changes: List[Dict[str, Any]] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    target_ips: Dict[str, Optional[str]] = field(default_factory=dict)
    source_ips: Dict[str, Optional[str]] = field(default_factory=dict)
    checked: bool = False


def _print_cloudflare_plan(plan: CloudflareDnsPlan) -> None:
    if not (plan.changes or plan.errors or plan.skipped or plan.notes
            or plan.checked):
        return
    print()
    head = f"{C.B}Cloudflare DNS{C.R}"
    if plan.token_source:
        head += f"  {C.DIM}token: {plan.token_source}{C.R}"
    print(head)
    if plan.checked:
        old = ", ".join([
            f"IPv4 {plan.source_ips.get('ipv4')}" if plan.source_ips.get("ipv4") else "",
            f"IPv6 {plan.source_ips.get('ipv6')}" if plan.source_ips.get("ipv6") else "",
        ]).strip(", ")
        new = ", ".join([
            f"IPv4 {plan.target_ips.get('ipv4')}" if plan.target_ips.get("ipv4") else "",
            f"IPv6 {plan.target_ips.get('ipv6')}" if plan.target_ips.get("ipv6") else "",
        ]).strip(", ")
        if old or new:
            print(f"  {C.DIM}old server: {old or '(unknown)'} · "
                  f"this server: {new or '(unknown)'}{C.R}")
    for err in plan.errors:
        print(f"  {C.YEL}{err}{C.R}")
    for note in plan.notes:
        print(f"  {C.DIM}{note}{C.R}")
    width = max([len(str(c.get("domain") or c.get("name") or ""))
                 for c in plan.changes] + [10])
    for change in plan.changes:
        label = str(change.get("domain") or change.get("name") or "")
        print(f"  {label:<{width}}  {change.get('summary') or ''}")
        for warning in change.get("warnings") or []:
            print(f"  {'':<{width}}  {C.YEL}! {warning}{C.R}")
    for skip in plan.skipped:
        print(f"  {C.DIM}skip: {skip}{C.R}")
    if plan.checked and not plan.changes and not plan.skipped and not plan.errors:
        print(f"  {C.DIM}no DNS changes needed{C.R}")


def apply_cloudflare_dns_plan(plan: Optional[CloudflareDnsPlan]) -> bool:
    if not plan or not plan.changes:
        return True
    all_ok = True
    failed_helpers = set()
    for change in plan.changes:
        helper = change.get("helper_name")
        if change.get("kind") == "service" and helper in failed_helpers:
            all_ok = False
            print(f"{C.YEL}DNS: {change.get('name')}: skipped because helper "
                  f"hostname {helper} could not be created{C.R}")
            continue
        try:
            detail = _cf_apply_change(plan.token, change)
        except CloudflareError as e:
            all_ok = False
            if change.get("kind") == "helper":
                failed_helpers.add(change.get("name"))
            report_warning(
                f"Cloudflare DNS update failed for {change.get('name')}",
                fields=[("zone", change.get("zone_name")
                         or change.get("zone_id") or "?"),
                        ("error", str(e))],
                fixes=["check the token has Zone:Read + DNS:Edit for this zone",
                       "fix the record in the Cloudflare dashboard, then re-run "
                       "the import's DNS step by hand"])
            continue
        print(f"{C.GRN}DNS:{C.R} {change.get('name')}: {detail}")
    return all_ok


def _direct_families(info: Dict[str, Any],
                     target_ips: Dict[str, Optional[str]]) -> List[str]:
    wanted = {fam for fam, key in (("A", "ipv4"), ("AAAA", "ipv6"))
              if target_ips.get(key)}
    web = info.get("web") or []
    if info.get("missing") or any(r.get("type") == "CNAME" for r in web):
        return sorted(wanted)
    present = {r.get("type") for r in web if r.get("type") in ("A", "AAAA")}
    common = present & wanted
    # Keep the families the domain already has when the new server supports
    # them. If none overlap (e.g. old AAAA-only -> new IPv4-only), replace the
    # family instead of leaving the domain pointing at the old server.
    return sorted(common) if common else sorted(wanted)


def _cname_allowed(info: Dict[str, Any]) -> bool:
    if not info.get("other"):
        return True
    return any(r.get("type") == "CNAME" for r in (info.get("web") or []))


def _target_set(plan: CloudflareDnsPlan) -> set:
    return {ip for ip in (plan.target_ips.get("ipv4"),
                          plan.target_ips.get("ipv6")) if ip}


def _service_change(info: Dict[str, Any], mode: str, target: Optional[str],
                    target_ips: Dict[str, Optional[str]],
                    source_note: str = "") -> Optional[Dict[str, Any]]:
    zone = info["zone"]
    domain = info["domain"]
    current = _web_summary(info.get("web") or [])
    warnings: List[str] = []
    if source_note:
        warnings.append(source_note)
    if mode == "direct":
        families = _direct_families(info, target_ips)
        if not families:
            return None
        ips = {"A": target_ips.get("ipv4") if "A" in families else None,
               "AAAA": target_ips.get("ipv6") if "AAAA" in families else None}
        pieces = []
        if ips.get("A"):
            pieces.append(f"A {ips['A']}")
        if ips.get("AAAA"):
            pieces.append(f"AAAA {ips['AAAA']}")
        summary = f"{current} -> {', '.join(pieces)}"
        if not info.get("missing"):
            present = {r.get("type") for r in (info.get("web") or [])
                       if r.get("type") in ("A", "AAAA")}
            dropped = sorted(present - set(families))
            if dropped:
                warnings.append(f"no new-server IP for {', '.join(dropped)}: "
                                f"existing {', '.join(dropped)} record(s) will be removed")
        change = {
            "kind": "service", "mode": "direct", "name": domain,
            "domain": domain, "zone_id": zone.get("id"),
            "zone_name": zone.get("name"), "families": families,
            "ips": {"A": target_ips.get("ipv4"), "AAAA": target_ips.get("ipv6")},
            "summary": summary, "warnings": warnings,
        }
        return change
    if mode == "cname":
        if not target:
            return None
        change = {
            "kind": "service", "mode": "cname", "name": domain,
            "domain": domain, "zone_id": zone.get("id"),
            "zone_name": zone.get("name"), "target": target,
            "summary": f"{current} -> CNAME {target}",
            "warnings": warnings,
        }
        return change
    return None


def _helper_base(name: str, zone: Dict[str, Any],
                 mode: str) -> Dict[str, Any]:
    return {
        "kind": "helper", "mode": mode, "name": name, "domain": name,
        "zone_id": zone.get("id"), "zone_name": zone.get("name"),
        "warnings": [],
    }


def _helper_change(name: str, target_ips: Dict[str, Optional[str]],
                   zone: Dict[str, Any]) -> Dict[str, Any]:
    families = [fam for fam, key in (("A", "ipv4"), ("AAAA", "ipv6"))
                if target_ips.get(key)]
    pieces = []
    if target_ips.get("ipv4"):
        pieces.append(f"A {target_ips['ipv4']}")
    if target_ips.get("ipv6"):
        pieces.append(f"AAAA {target_ips['ipv6']}")
    change = _helper_base(name, zone, "direct")
    change.update({
        "families": families,
        "ips": {"A": target_ips.get("ipv4"), "AAAA": target_ips.get("ipv6")},
        "summary": f"create hostname {name}: {', '.join(pieces)} (proxy off)",
    })
    return change


def _helper_cname_change(name: str, target: str,
                         zone: Dict[str, Any]) -> Dict[str, Any]:
    change = _helper_base(name, zone, "cname")
    change.update({
        "target": target,
        "summary": f"create hostname {name}: CNAME {target} "
                   f"(resolves to the new server)",
    })
    return change


def _check_target_resolves(name: str, plan_targets: set,
                           snapshot: CloudflareDnsSnapshot,
                           cache: Dict[str, set],
                           external_cache: Dict[str, set]) -> List[str]:
    got = _resolve_origin_ips(name, snapshot, cache, external_cache)
    return sorted(got & plan_targets)


def _target_name_problem(name: str, domain_set: set,
                         self_name: Optional[str] = None) -> str:
    if not _is_dns_name(name):
        return "  that is not a valid hostname"
    if self_name and name == _norm_dns_name(self_name):
        return "  a CNAME cannot point to itself"
    if name in domain_set:
        return f"  {name} is one of the domains being imported; that would loop"
    return ""


def _ask_cname_target(domain: str, plan_targets: set,
                      snapshot: CloudflareDnsSnapshot,
                      domain_set: set, cache: Dict[str, set],
                      external_cache: Dict[str, set]) -> Optional[str]:
    while True:
        raw = prompt_input(f"Hostname to CNAME {domain} to "
                           f"(blank to cancel): ").strip()
        if not raw:
            return None
        name = _norm_dns_name(raw)
        problem = _target_name_problem(name, domain_set, domain)
        if problem:
            print(problem)
            continue
        if _check_target_resolves(name, plan_targets, snapshot, cache,
                                  external_cache):
            return name
        ips = _resolve_origin_ips(name, snapshot, cache, external_cache)
        shown = ", ".join(sorted(ips)) or "nothing"
        print(f"  {name} resolves to {shown}, not the new server "
              f"({', '.join(sorted(plan_targets))}); pick another")


def _ask_new_hostname(domain: str, plan_targets: set,
                      snapshot: CloudflareDnsSnapshot, domain_set: set,
                      cache: Dict[str, set], external_cache: Dict[str, set]
                      ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Returns (target name, helper change or None). A new helper is either
    A/AAAA pointing at the new server or a CNAME to a name that resolves to it;
    a name that already resolves to the new server is simply reused."""
    while True:
        raw = prompt_input(f"New hostname for the new server to CNAME "
                           f"{domain} to (blank to cancel): ").strip()
        if not raw:
            return None, None
        name = _norm_dns_name(raw)
        problem = _target_name_problem(name, domain_set)
        if problem:
            print(problem)
            continue
        zone = _zone_for_name(name, snapshot.zones)
        if not zone:
            print(f"  {name} is not in a zone this Cloudflare token can edit")
            continue
        recs = snapshot.records_by_name.get(name, [])
        web = [r for r in recs if r.get("type") in CLOUDFLARE_DNS_TYPES]
        if web:
            if _check_target_resolves(name, plan_targets, snapshot, cache,
                                      external_cache):
                print(f"  {name} already points at the new server; using it")
                return name, None
            print(f"  {name} already exists ({_web_summary(web)}) and does not "
                  f"resolve to the new server; choose another name")
            continue
        target_ips = {
            "ipv4": next((ip for ip in plan_targets if ":" not in ip), None),
            "ipv6": next((ip for ip in plan_targets if ":" in ip), None),
        }
        other = [r for r in recs if r.get("type") not in CLOUDFLARE_DNS_TYPES]
        if other:
            kinds = ", ".join(sorted({str(r.get("type") or "?") for r in other}))
            print(f"  {name} already has {kinds} record(s); a CNAME cannot be "
                  f"added there, so using A/AAAA")
            return name, _helper_change(name, target_ips, zone)
        how = interactive_choice(
            f"How should {name} point at the new server?",
            f"The imported domains will be CNAME'd to {name}.",
            [
                ("a", f"A/AAAA records on {name}",
                 f"A = {target_ips['ipv4'] or '(none)'}, "
                 f"AAAA = {target_ips['ipv6'] or '(none)'}; proxy off."),
                ("cname", "CNAME to another hostname",
                 "You type a hostname that already resolves to the new server."),
                ("cancel", "Cancel", ""),
            ],
            default_key="a")
        if how is None or how == "cancel":
            return None, None
        if how == "a":
            return name, _helper_change(name, target_ips, zone)
        target = _ask_cname_target(name, plan_targets, snapshot, domain_set,
                                   cache, external_cache)
        if not target:
            return None, None
        return name, _helper_cname_change(name, target, zone)


def plan_cloudflare_dns(domains: List[str], source_ips: Any, args: Any,
                        interactive: bool) -> CloudflareDnsPlan:
    """Build (and, when interactive, ask for) the full set of DNS changes.
    Nothing is written here; apply_cloudflare_dns_plan() runs later."""
    plan = CloudflareDnsPlan()
    names: List[str] = []
    seen = set()
    for raw in domains or []:
        name = _dns_hostname(raw)
        if name and name not in seen:
            seen.add(name)
            names.append(name)
    if not names:
        return plan
    if getattr(args, "no_dns", False):
        plan.skipped.append("disabled by --no-dns")
        return plan
    if sum(1 for x in (getattr(args, "dns_direct", False),
                       getattr(args, "dns_target", None),
                       getattr(args, "dns_create_target", None)) if x) > 1:
        plan.errors.append("choose only one of --dns-direct, --dns-target, "
                           "--dns-create-target")
        return plan
    token, token_source, token_notes = find_cloudflare_token()
    plan.notes.extend(token_notes)
    if not token:
        plan.errors.append("not changed: no Cloudflare API token found (set "
                           "CLOUDFLARE_API_TOKEN or put it in ~/.cloudflarekey)")
        return plan
    plan.token = token
    plan.token_source = token_source
    try:
        snapshot = cloudflare_snapshot(token)
    except CloudflareError as e:
        plan.errors.append(f"not changed: {e}")
        return plan
    plan.notes.extend(snapshot.notes)
    if not snapshot.zones:
        plan.errors.append("not changed: the token cannot see any zones "
                           "(it needs Zone:Read and DNS:Edit)")
        return plan
    plan.checked = True
    plan.source_ips = {
        "ipv4": normalize_ip((source_ips or {}).get("ipv4"), 4)
        if isinstance(source_ips, dict) else None,
        "ipv6": normalize_ip((source_ips or {}).get("ipv6"), 6)
        if isinstance(source_ips, dict) else None,
    }
    source_set = {ip for ip in (plan.source_ips.get("ipv4"),
                                plan.source_ips.get("ipv6")) if ip}
    if not source_set:
        plan.notes.append("the bundle has no source IP; current DNS records "
                          "cannot be checked against the old server")
    infos: List[Dict[str, Any]] = []
    started_skipped = plan.skipped
    for name in names:
        zone = _zone_for_name(name, snapshot.zones)
        if not zone:
            started_skipped.append(f"{name}: not under this Cloudflare token")
            continue
        all_records = snapshot.records_by_name.get(name, [])
        web = [r for r in all_records
               if r.get("type") in CLOUDFLARE_DNS_TYPES]
        other = [r for r in all_records
                 if r.get("type") not in CLOUDFLARE_DNS_TYPES]
        if any(r.get("type") == "CNAME"
               and _norm_dns_name(r.get("content")).endswith(".cfargotunnel.com")
               for r in web):
            started_skipped.append(f"{name}: Cloudflare Tunnel CNAME; left unchanged")
            continue
        infos.append({
            "domain": name, "zone": zone, "web": web, "other": other,
            "missing": not web,
        })
    if not infos:
        if snapshot.notes:
            # Every candidate domain was skipped before we could look at its
            # records; do not end with a misleading "no DNS changes needed".
            plan.errors.extend(snapshot.notes)
            plan.notes = [n for n in plan.notes if n not in snapshot.notes]
        return plan

    target4 = normalize_ip(getattr(args, "dns_ipv4", None), 4)
    target6 = normalize_ip(getattr(args, "dns_ipv6", None), 6)
    if getattr(args, "dns_ipv4", None) and not target4:
        plan.notes.append(f"ignoring invalid --dns-ipv4: {getattr(args, 'dns_ipv4')}")
    if getattr(args, "dns_ipv6", None) and not target6:
        plan.notes.append(f"ignoring invalid --dns-ipv6: {getattr(args, 'dns_ipv6')}")
    target4, target6, ip_notes = detect_public_ips(target4, target6)
    plan.notes.extend(ip_notes)
    plan.target_ips = {"ipv4": target4, "ipv6": target6}
    plan_targets = _target_set(plan)
    if not plan_targets:
        plan.errors.append("not changed: could not detect this server's public "
                           "IP; pass --dns-ipv4 and/or --dns-ipv6, or --no-dns")
        return plan

    cache: Dict[str, set] = {}
    external_cache: Dict[str, set] = {}
    for info in infos:
        info["match"] = (None if info["missing"] else
                         _records_match_source(info["web"],
                                               plan.source_ips.get("ipv4"),
                                               plan.source_ips.get("ipv6"),
                                               snapshot, cache, external_cache))
        info["verify_note"] = ""
        if not info["missing"] and info["match"] is False:
            info["verify_note"] = ("currently does not point at the old server"
                                   + (f" (bundle IP "
                                      f"{plan.source_ips.get('ipv4') or plan.source_ips.get('ipv6')})"
                                      if source_set else ""))
        elif not info["missing"] and info["match"] is None and source_set:
            info["verify_note"] = "could not verify the current record against the old server"

    explicit_mode = None
    explicit_target = None
    if getattr(args, "dns_direct", False):
        explicit_mode = "direct"
    elif getattr(args, "dns_target", None):
        explicit_mode = "target"
        explicit_target = _norm_dns_name(getattr(args, "dns_target"))
    elif getattr(args, "dns_create_target", None):
        explicit_mode = "create-target"
        explicit_target = _norm_dns_name(getattr(args, "dns_create_target"))

    domain_set = set(names)
    if explicit_mode in ("target", "create-target"):
        if not _is_dns_name(explicit_target or ""):
            plan.errors.append(f"not changed: invalid DNS target "
                               f"{explicit_target!r}")
            return plan
        if explicit_target in domain_set:
            plan.errors.append(f"not changed: DNS target {explicit_target} is one "
                               f"of the imported domains (CNAME loop)")
            return plan

    if explicit_mode == "target":
        if not _check_target_resolves(explicit_target, plan_targets, snapshot,
                                      cache, external_cache):
            plan.errors.append(f"not changed: --dns-target {explicit_target} does "
                               f"not resolve to the new server IP(s) "
                               f"({', '.join(sorted(plan_targets))})")
            return plan
    if explicit_mode == "create-target":
        zone = _zone_for_name(explicit_target, snapshot.zones)
        if not zone:
            plan.errors.append(f"not changed: {explicit_target} is not in a zone "
                               f"this token can edit")
            return plan

    # Candidates are only needed when a CNAME choice can actually be offered.
    need_candidates = (interactive and explicit_mode is None) or (
        explicit_mode is None and any(
            any(r.get("type") == "CNAME" for r in (i.get("web") or []))
            for i in infos))
    candidates = (_find_target_candidates(snapshot, sorted(plan_targets),
                                          domain_set)
                  if need_candidates else [])

    pending_helpers: Dict[str, Dict[str, Any]] = {}
    service_changes: List[Dict[str, Any]] = []
    skipped_changes: List[str] = []

    def _helper_usable(name: str) -> List[str]:
        return _check_target_resolves(name, plan_targets, snapshot, cache,
                                      external_cache)

    def _add_helper(name: str) -> Optional[Dict[str, Any]]:
        zone = _zone_for_name(name, snapshot.zones)
        if not zone:
            return None
        if name in pending_helpers:
            return pending_helpers[name]
        change = _helper_change(name, plan.target_ips, zone)
        pending_helpers[name] = change
        return change

    def _queue_service(info: Dict[str, Any], mode: str,
                       target: Optional[str] = None,
                       helper: Optional[Dict[str, Any]] = None
                       ) -> Optional[Dict[str, Any]]:
        ch = _service_change(info, mode, target, plan.target_ips,
                             info.get("verify_note") or "")
        if ch is None:
            return None
        if helper is not None:
            ch["helper_name"] = helper["name"]
        service_changes.append(ch)
        return ch

    def _apply_explicit() -> None:
        assert explicit_mode is not None
        helper = None
        if explicit_mode == "create-target":
            assert explicit_target
            recs = snapshot.records_by_name.get(explicit_target, [])
            web = [r for r in recs if r.get("type") in CLOUDFLARE_DNS_TYPES]
            if web:
                if not _helper_usable(explicit_target):
                    plan.errors.append(
                        f"not changed: --dns-create-target {explicit_target} "
                        f"already exists ({_web_summary(web)}) and does not "
                        f"resolve to the new server")
                    return
            else:
                helper = _add_helper(explicit_target)
                if helper is None:
                    plan.errors.append(
                        f"not changed: cannot create {explicit_target} in an "
                        f"editable zone")
                    return
        for info in infos:
            domain = info["domain"]
            if explicit_mode == "direct":
                if _queue_service(info, "direct") is None:
                    skipped_changes.append(
                        f"{domain}: no new-server IP matches its existing "
                        f"record type(s)")
                continue
            if not _cname_allowed(info):
                skipped_changes.append(
                    f"{domain}: cannot switch to CNAME while other records "
                    f"exist at this name")
                continue
            if _queue_service(info, "cname", explicit_target, helper) is None:
                skipped_changes.append(f"{domain}: cannot build a CNAME change")

    if explicit_mode is not None:
        _apply_explicit()

    elif not interactive:
        for info in infos:
            domain = info["domain"]
            if info["missing"]:
                if _queue_service(info, "direct") is None:
                    skipped_changes.append(
                        f"{domain}: no target IP for the new record type(s)")
                continue
            if any(r.get("type") == "CNAME" for r in info["web"]):
                cands = sorted(
                    (c for c in candidates
                     if c.get("zone_id") == info["zone"]["id"]),
                    key=lambda c: c["name"])
                if not cands:
                    cands = sorted(candidates, key=lambda c: c["name"])
                if cands:
                    target = cands[0]["name"]
                    _queue_service(info, "cname", target)
                    if len(cands) > 1:
                        plan.notes.append(
                            f"{domain}: {len(cands)} hostnames resolve to the new "
                            f"server; using {target} (run without --yes to choose)")
                else:
                    if _queue_service(info, "direct") is None:
                        skipped_changes.append(f"{domain}: no usable target IP")
                continue
            if _queue_service(info, "direct") is None:
                skipped_changes.append(f"{domain}: no usable target IP")

    else:
        # Everything below is asked before the file import starts.
        pending = list(infos)
        mismatched = [i for i in pending if i.get("match") is False]
        if mismatched:
            label = ", ".join(i["domain"] for i in mismatched)
            if not confirm(f"These domains currently do not point at the old "
                           f"server: {label}. Update their DNS anyway?",
                           default=True):
                for i in mismatched:
                    plan.skipped.append(f"{i['domain']}: skipped by user "
                                        f"(does not point at the old server)")
                pending = [i for i in pending if i.get("match") is not False]
        missing = [i for i in pending if i["missing"]]
        if missing:
            label = ", ".join(i["domain"] for i in missing)
            if not confirm(f"No DNS record exists for: {label}. Create one "
                           f"pointing at the new server?", default=True):
                for i in missing:
                    plan.skipped.append(f"{i['domain']}: skipped by user "
                                        f"(no DNS record created)")
                pending = [i for i in pending if not i["missing"]]
        for info in pending:
            domain = info["domain"]
            direct = _direct_families(info, plan.target_ips)
            can_cname = _cname_allowed(info)
            cands = []
            if can_cname:
                zone_id = info["zone"].get("id")
                cands = sorted(candidates, key=lambda c: (
                    0 if c.get("zone_id") == zone_id else 1,
                    c["name"]))
            shown_cands = cands[:15]
            options: List[Tuple[str, str, str]] = []
            if direct:
                options.append((
                    "direct",
                    "Point directly at the new server (A/AAAA records)",
                    f"A = {plan.target_ips.get('ipv4') or '(none)'}, "
                    f"AAAA = {plan.target_ips.get('ipv6') or '(none)'}; "
                    f"existing proxy/TTL settings are kept for records that "
                    f"already exist."))
            for cand in shown_cands:
                options.append((
                    "cname:" + cand["name"],
                    f"CNAME to {cand['name']}",
                    f"{cand.get('detail') or ''} (resolves to the new server)"))
            if can_cname:
                options.append((
                    "cname-typed",
                    "CNAME to a hostname I type",
                    "The hostname must already resolve to the new server."))
                options.append((
                    "create-target",
                    "Create a new hostname for the new server, then CNAME to it",
                    "I will ask for the name and how it reaches the new server "
                    "(A/AAAA records, or a CNAME to a name that resolves there)."))
            options.append(("skip", "Leave this domain's DNS unchanged", ""))
            default_key = "direct" if direct else (
                "cname:" + shown_cands[0]["name"] if shown_cands else "skip")
            if (any(r.get("type") == "CNAME" for r in info["web"])
                    and shown_cands):
                default_key = "cname:" + shown_cands[0]["name"]
            explain = (f"zone: {info['zone'].get('name') or '?'}\n"
                       f"current: {_web_summary(info['web'])}")
            new_bits = ", ".join([
                f"IPv4 {plan.target_ips.get('ipv4')}" if plan.target_ips.get("ipv4") else "",
                f"IPv6 {plan.target_ips.get('ipv6')}" if plan.target_ips.get("ipv6") else "",
            ]).strip(", ")
            if new_bits:
                explain += f"\nnew server: {new_bits}"
            notes = [info["verify_note"]] if info.get("verify_note") else []
            if len(cands) > len(shown_cands):
                notes.append(f"showing the first {len(shown_cands)} of "
                             f"{len(cands)} hostnames that resolve to the new server")
            choice = interactive_choice(f"DNS for {domain}", explain, options,
                                        default_key=default_key,
                                        notes=tuple(notes))
            if choice is None or choice == "skip":
                if choice is None:
                    plan.skipped.append(f"{domain}: DNS was not chosen "
                                        f"(no interactive answer)")
                else:
                    plan.skipped.append(f"{domain}: skipped by user")
                continue
            helper = None
            target = None
            if choice == "direct":
                pass
            elif choice.startswith("cname:"):
                target = choice[len("cname:"):]
            elif choice == "cname-typed":
                target = _ask_cname_target(domain, plan_targets, snapshot,
                                           domain_set, cache, external_cache)
                if not target:
                    plan.skipped.append(f"{domain}: skipped (no CNAME target)")
                    continue
            elif choice == "create-target":
                target, helper = _ask_new_hostname(
                    domain, plan_targets, snapshot, domain_set, cache,
                    external_cache)
                if not target:
                    plan.skipped.append(f"{domain}: skipped (no new hostname)")
                    continue
                if helper is not None:
                    pending_helpers[helper["name"]] = helper
            else:
                plan.skipped.append(f"{domain}: skipped (unknown choice)")
                continue
            if choice == "direct":
                if _queue_service(info, "direct") is None:
                    plan.skipped.append(f"{domain}: no target IP for its "
                                        f"existing record type(s)")
            else:
                if _queue_service(
                        info, "cname", target,
                        helper if choice == "create-target" else None) is None:
                    plan.skipped.append(f"{domain}: cannot build a CNAME change")

    # Only create a helper hostname that an actual service change uses.
    for name in list(pending_helpers):
        if not any(c.get("helper_name") == name for c in service_changes):
            pending_helpers.pop(name, None)
    plan.changes = list(pending_helpers.values()) + service_changes
    plan.skipped.extend(skipped_changes)
    return plan


# =============================================================================
# EXPORT / IMPORT  (carry one app to another VPS as one file)
# =============================================================================

BUNDLE_FORMAT = "inventory-bundle"
BUNDLE_VERSION = 2
BUNDLE_LAYOUT = 2
# How payload checksums are computed. v1 bundles (no marker) used a raw tar
# stream whose member order depended on the source filesystem; v2 uses a
# sorted, metadata-stable tree fingerprint (dir_fingerprint).
BUNDLE_FINGERPRINT = "tree-v2"
BUNDLE_VERIFY_CHOICES = ["hash", "size", "none"]
# service-dir files worth path rewriting on import (never touch binaries)
REWRITE_SUFFIXES = (".yml", ".yaml", ".env", ".caddy", ".conf", ".json", ".toml", ".ini")


def _arcsafe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", (s or "").strip()) or "x"


def copy_any(src: str, dst: str) -> bool:
    """cp -a: dir contents into dst (dst created), or a single file to dst."""
    if os.path.isdir(src):
        os.makedirs(dst, exist_ok=True)
        p = run(["cp", "-a", src.rstrip("/") + "/.", dst])
    else:
        d = os.path.dirname(dst.rstrip("/"))
        if d:
            os.makedirs(d, exist_ok=True)
        p = run(["cp", "-a", src, dst])
    return p.returncode == 0


def path_fingerprint(path: str, mode: str) -> Optional[str]:
    """Fingerprint a directory tree or a single-file bind mount."""
    if mode == "none":
        return None
    if os.path.isdir(path):
        return dir_fingerprint(path, mode)
    return _file_fingerprint(path, mode)


def file_sha256(path: str) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def is_safe_rel(rel: str) -> bool:
    """A bundle payload path must stay inside the bundle."""
    if not rel or rel.startswith(("/", "\\")):
        return False
    if re.match(r"^[A-Za-z]:[\\/]", rel):
        return False
    parts = [p for p in re.split(r"[\\/]+", rel) if p not in ("", ".")]
    return bool(parts) and all(p != ".." for p in parts)


def validate_manifest(m: Any) -> List[str]:
    problems: List[str] = []
    if not isinstance(m, dict):
        return ["the bundle manifest is not an object"]
    if m.get("format") != BUNDLE_FORMAT:
        problems.append(f"not an {BUNDLE_FORMAT} bundle (format={m.get('format')!r})")
    try:
        ver = int(m.get("version") or 0)
    except (TypeError, ValueError):
        ver = 0
    if ver < 1:
        problems.append("bundle version is missing or invalid")
    if ver > BUNDLE_VERSION:
        problems.append(f"bundle version {ver} is newer than this tool ({BUNDLE_VERSION})")
    try:
        layout = int(m.get("layout") or 1)
    except (TypeError, ValueError):
        layout = 0
    if layout < 1 or layout > BUNDLE_LAYOUT:
        problems.append(f"unsupported bundle data layout: {m.get('layout')!r}")
    fp = m.get("fingerprint")
    if fp not in (None, "", BUNDLE_FINGERPRINT):
        problems.append(f"unknown payload checksum algorithm: {fp!r}")
    if ver >= 2 and (layout != BUNDLE_LAYOUT or fp != BUNDLE_FINGERPRINT):
        problems.append("a v2 bundle must declare layout 2 and the "
                        f"{BUNDLE_FINGERPRINT} fingerprint")
    if not m.get("app"):
        problems.append("manifest has no app name")
    domains = m.get("domains")
    if domains is not None and (
            not isinstance(domains, list)
            or not all(isinstance(d, str) and d.strip() for d in domains)):
        problems.append("manifest domains must be a list of non-empty strings")
    source_ips = m.get("source_ips")
    if source_ips is not None and not isinstance(source_ips, dict):
        problems.append("manifest source_ips must be an object")
    cf = m.get("compose_file")
    if not cf or not is_safe_rel(str(cf)):
        problems.append(f"manifest compose_file is missing or unsafe: {cf!r}")
    if not isinstance(m.get("containers"), list):
        problems.append("manifest has no containers list")
    for i, c in enumerate(m.get("containers") or []):
        if not isinstance(c, dict):
            problems.append(f"containers[{i}] is not an object")
            continue
        if not (c.get("name") or c.get("service")):
            problems.append(f"containers[{i}] has no name/service")
        for b in c.get("binds") or []:
            if not isinstance(b, dict) or not is_safe_rel(str(b.get("bundle") or "")):
                problems.append(f"containers[{i}] has an unsafe bind path: "
                                f"{(b or {}).get('bundle')!r}")
        for v in c.get("volumes") or []:
            if not isinstance(v, dict) or not is_safe_rel(str(v.get("bundle") or "")):
                problems.append(f"containers[{i}] has an unsafe volume path: "
                                f"{(v or {}).get('bundle')!r}")
            key = (v or {}).get("key") if isinstance(v, dict) else None
            if key and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(key)):
                problems.append(f"containers[{i}] has an unsafe volume key: {key!r}")
    for e in m.get("caddy") or []:
        if not isinstance(e, dict) or not is_safe_rel(str(e.get("bundle") or "")):
            problems.append(f"caddy entry has an unsafe bundle path: "
                            f"{(e or {}).get('bundle')!r}")
    for key in list((m.get("checksums") or {}).keys()) + list((m.get("sizes") or {}).keys()):
        if not is_safe_rel(str(key)):
            problems.append(f"unsafe payload path in manifest: {key!r}")
    return problems


def read_bundle_manifest(bundle: str) -> Tuple[Optional[Dict[str, Any]], List[str], bool]:
    try:
        with tarfile.open(bundle, "r:gz") as t:
            found = None
            used_legacy = False
            # New bundles put the manifest first, so this loop stops after the
            # first member. Old bundles put it last; the read is moved to a
            # worker in the TUI.
            for member in t:
                name = posixpath.normpath(member.name.replace("\\", "/"))
                if name not in (BUNDLE_MANIFEST, BUNDLE_MANIFEST_LEGACY):
                    continue
                f = t.extractfile(member)
                if f is None:
                    continue
                found = f.read().decode("utf-8", "replace")
                used_legacy = name == BUNDLE_MANIFEST_LEGACY
                break
            if found is None:
                return None, [f"no {BUNDLE_MANIFEST} in the bundle "
                              f"(legacy {BUNDLE_MANIFEST_LEGACY} is also accepted)"], False
            m = json.loads(found)
    except (tarfile.TarError, OSError, json.JSONDecodeError) as e:
        return None, [f"cannot read bundle: {e}"], False
    return m, validate_manifest(m), used_legacy


def _manifest_paths(m: Dict[str, Any]) -> List[str]:
    paths = [str(m.get("compose_file") or "")]
    for c in m.get("containers") or []:
        for b in c.get("binds") or []:
            paths.append(str(b.get("bundle") or ""))
        for v in c.get("volumes") or []:
            paths.append(str(v.get("bundle") or ""))
    for e in m.get("caddy") or []:
        paths.append(str(e.get("bundle") or ""))
    return paths


def bundle_layout(m: Dict[str, Any]) -> int:
    try:
        return int(m.get("layout") or 1)
    except (TypeError, ValueError):
        return 1


def _bundle_bind_special(m: Dict[str, Any], b: Dict[str, Any]) -> bool:
    """A bind the issue detector would NOT treat as app data.

    New exports mark `special_binds: data-only` and never include these, so
    this is a defensive check for hand-made/older bundles: plumbing paths are
    always left alone; read-only, single-file/device (and target-socket)
    config mounts are left alone for data-only bundles. Older v1 bundles keep
    the legacy behavior so they still deliver the files they carried.
    """
    orig = str(b.get("orig") or "")
    target = str(b.get("target") or "")
    if orig and is_plumbing_bind(orig, target):
        return True
    if m.get("special_binds") != "data-only":
        return False
    rw = bool(b.get("rw", True))
    kind = str(b.get("kind") or "dir")
    if not rw or kind == "file":
        return True
    return bool(orig and is_special_bind(orig, target, rw))


def _bundle_ctr_name(m: Dict[str, Any], name: str, raw: Any) -> str:
    """Container/service directory for a restored app, honouring --rename."""
    ctr = _arcsafe(str(raw or "")) or "ctr"
    old = str(m.get("app") or "")
    if name != old and old and ctr.startswith(old + "_"):
        ctr = name + "_" + ctr[len(old) + 1:]
    return ctr


def bundle_targets(m: Dict[str, Any], name: str, service_root: str,
                   data_root: str) -> Tuple[str, Dict[str, str]]:
    """(service dir, {bundle-relative path: absolute target}) — pure.

    v2 bundles store `data/<container>/<dir|volume>`; the target is
    `<data_root>/<app>/<container>/<dir|volume>` — exactly the same shape,
    so every container may have its own "data" without a collision.
    v1 bundles are still accepted; their flat `data/<name>` layout is mapped
    to the same target shape, with a deterministic `-2` suffix on collisions.
    """
    for rel in _manifest_paths(m):
        if rel and not is_safe_rel(rel):
            raise ToolError(
                "the bundle manifest contains an unsafe path",
                fields=[("path", rel), ("app", m.get("app") or "?")],
                cause="a payload path escapes the bundle directory",
                fixes=["delete this bundle; re-create it with this tool",
                       "do not import bundles from untrusted sources"])
    svc = os.path.join(service_root, name)
    layout = bundle_layout(m)
    dsts: Dict[str, str] = {}

    def assign(rel: str, dst: str) -> None:
        if not rel or rel in dsts:
            return
        candidate = dst
        n = 2
        while candidate in dsts.values():
            candidate = f"{dst}-{n}"
            n += 1
        dsts[rel] = candidate

    def assign_entry(rel: str, container: Any, fallback: str) -> None:
        if not rel:
            return
        if layout >= 2:
            parts = [p for p in rel.replace("\\", "/").split("/") if p]
            if len(parts) >= 3 and parts[0] == "data":
                assign(rel, os.path.join(
                    data_root, name, _bundle_ctr_name(m, name, parts[1]),
                    *parts[2:]))
                return
        assign(rel, os.path.join(
            data_root, name, _bundle_ctr_name(m, name, container),
            _arcsafe(fallback)))

    for c in m.get("containers") or []:
        ctr = c.get("name") or c.get("service")
        for b in c.get("binds") or []:
            rel = str(b.get("bundle") or "")
            if not rel:
                continue
            if _bundle_bind_special(m, b):
                continue
            base = os.path.basename((b.get("orig") or "").rstrip("/")) or "data"
            assign_entry(rel, ctr, base)
        for v in c.get("volumes") or []:
            rel = str(v.get("bundle") or "")
            if not rel:
                continue
            assign_entry(rel, ctr, v.get("name") or "vol")
    return svc, dsts


def bundle_rewrite_map(m: Dict[str, Any], name: str, service_root: str,
                       data_root: str) -> Dict[str, str]:
    """Old source path -> new absolute path on this host.

    Includes the relative spellings (`./data`, `../data`) of binds that lived
    inside the old service directory: export moves that data to
    `<data_root>/<app>/<container>/<dir>`, so leaving `./data` in compose
    would point the restored app at a deleted directory.
    """
    svc_dst, dsts = bundle_targets(m, name, service_root, data_root)
    rw: Dict[str, str] = {}
    old_svc = str(m.get("service_root") or "").rstrip("/")
    for c in m.get("containers") or []:
        for b in c.get("binds") or []:
            dst = dsts.get(b.get("bundle") or "")
            orig = str(b.get("orig") or "").rstrip("/")
            if not dst or not orig:
                continue
            rw[orig] = dst
            if old_svc and orig.startswith(old_svc + os.sep):
                rel = os.path.relpath(orig, old_svc).replace(os.sep, "/")
                if rel and rel != ".":
                    # `../data` is already an unambiguous path; `data` alone
                    # would be a named volume, so only the `./` form is safe.
                    rw[rel if rel.startswith("..") else "./" + rel] = dst
    if old_svc:
        rw[old_svc] = svc_dst
    return rw


def _member_escape(member: "tarfile.TarInfo", root: str) -> Optional[str]:
    name = member.name.replace("\\", "/")
    if name.startswith("/") or re.match(r"^[A-Za-z]:/", name):
        return f"absolute member path: {member.name}"
    norm = posixpath.normpath(name)
    if norm == ".." or norm.startswith("../"):
        return f"member escapes: {member.name}"
    if member.issym():
        link = member.linkname.replace("\\", "/")
        target = posixpath.normpath(posixpath.join(posixpath.dirname(norm), link))
        if target.startswith("../") or target == ".." or os.path.isabs(link):
            return f"symlink escapes: {member.name} -> {member.linkname}"
    if member.islnk():
        link = member.linkname.replace("\\", "/")
        if link.startswith("/") or posixpath.normpath(link).startswith("../"):
            return f"hardlink escapes: {member.name} -> {member.linkname}"
    if member.ischr() or member.isblk() or member.isfifo():
        return f"device/fifo member refused: {member.name}"
    return None


def extract_bundle(bundle: str, dest: str) -> None:
    """Extract after checking no member (or link) escapes dest. Keeps ownership."""
    root = os.path.abspath(dest)
    with tarfile.open(bundle, "r:gz") as t:
        for member in t.getmembers():
            problem = _member_escape(member, root)
            if problem:
                raise ToolError(
                    "refusing this bundle: it contains an unsafe path",
                    fields=[("member", problem), ("bundle", bundle)],
                    cause="a tar member or link points outside the extract directory",
                    fixes=["delete the bundle; re-create it with this tool",
                           "never import a bundle from an untrusted source"])
            p = os.path.abspath(os.path.join(root, member.name))
            if p != root and not p.startswith(root + os.sep):
                raise ToolError(
                    "refusing this bundle: a member escapes the extract dir",
                    fields=[("member", member.name), ("bundle", bundle)],
                    fixes=["delete the bundle and re-create it"])
        try:
            t.extractall(dest, filter="fully_trusted")  # py>=3.12: keep uid/gid
        except TypeError:
            t.extractall(dest)


def _caddy_sites_dir(ctx: Dict[str, Any], create: bool = False) -> Optional[str]:
    root = ctx.get("caddy_root")
    if not root or not os.path.isdir(root):
        return None
    for sub in CADDY_SITES_SUBDIRS:
        d = os.path.join(root, sub)
        if os.path.isdir(d):
            return d
    cf = os.path.join(root, "Caddyfile")
    try:
        imports = re.search(r"import\s+(?:\./)?(?:sites-enabled|sites)/\*",
                            read_text_file(cf)) is not None
    except OSError:
        imports = False
    if imports:
        d = os.path.join(root, "sites-enabled")
        if create:
            try:
                os.makedirs(d, exist_ok=True)
            except OSError as e:
                report_file_error(d, e, "create the caddy sites-enabled dir")
                return None
        return d
    return None


def caddy_reload_hint() -> str:
    try:
        p = docker("ps", "--format", "{{.Names}}\t{{.Image}}")
        for line in (p.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and "caddy" in parts[1].lower():
                return f"docker exec {parts[0]} caddy reload --config /etc/caddy/Caddyfile"
    except ToolError:
        pass
    return "sudo systemctl reload caddy"


def cmd_export(args, ctx, apps):
    """One file out of a running app. Read-only on the source: nothing is
    stopped, rewritten or deleted unless `--stop` is given (then restarted)."""
    app = next((a for a in apps if a.name == args.app), None)
    if not app:
        return app_lookup_problem(apps, args.app, "export")
    if not app.service_root or not os.path.isdir(app.service_root):
        return report_problem(
            f"no service directory for app '{app.name}' — cannot export",
            fields=[("root", app.service_root or "(not discovered)")],
            fixes=[f"{PROG} list --wide", f"{PROG} doctor --app={shq(app.name)}"])
    if not app.compose_file or not os.path.isfile(app.compose_file):
        return report_problem(
            f"no compose file for app '{app.name}' — cannot export",
            fields=[("root", app.service_root)],
            fixes=["add compose.yml to the project root",
                   f"{PROG} list --wide"])

    gi = git_info(app.service_root)
    app.git = gi
    with_git = bool(getattr(args, "with_git", False))
    verify = getattr(args, "verify", "hash") or "hash"
    out_dir = os.path.abspath(args.out or os.getcwd())
    try:
        os.makedirs(out_dir, exist_ok=True)
    except OSError as e:
        return report_file_error(out_dir, e, "create the output directory")
    bundle = os.path.join(
        out_dir, f"bundle-{_arcsafe(app.name)}-{time.strftime('%Y%m%d-%H%M')}.tar.gz")

    binds: List[Tuple[ContainerInfo, str, str]] = []
    vols: List[Tuple[ContainerInfo, str, str, Optional[str]]] = []
    skipped: List[Dict[str, str]] = []

    def _discard_partial() -> None:
        if os.path.exists(bundle):
            try:
                os.unlink(bundle)
            except OSError:
                pass

    def _skip(kind: str, ci: ContainerInfo, source: str, target: str,
              reason: str) -> None:
        skipped.append({"kind": kind,
                        "container": ci.name or ci.service or "",
                        "source": source, "target": target or "",
                        "reason": reason})

    def _volume_key(service: str, target: str) -> Optional[str]:
        """The compose top-level key for a named-volume mount (e.g. `data`)."""
        for entry in ((app.compose_services.get(service) or {}).get("volumes") or []):
            if (entry.get("type") == "volume"
                    and str(entry.get("target") or "") == target):
                return str(entry.get("source") or "") or None
        return None

    def _collect_bind(ci: ContainerInfo, host: str, target: str,
                      rw: bool, label: str) -> bool:
        reason = bind_skip_reason(host, target, rw)
        if reason:
            _skip("bind", ci, host, target, reason)
            return False
        if not os.path.exists(host):
            _skip("bind", ci, host, target, "source path is missing")
            eprint(f"{C.YEL}skip missing mount {host} ({label}){C.R}")
            return False
        binds.append((ci, host, target))
        return True

    for ci in app.containers:
        for host, target in ci.bind_mounts:
            rw = bool(ci.bind_rw.get(host, True))
            _collect_bind(ci, host, target, rw, ci.name)
        for vol, target in ci.named_volumes:
            vols.append((ci, vol, target, _volume_key(ci.service, target)))

    # Compose is the truth for services that have no container right now
    # (`docker compose down`, never started). Inspect is the truth for live
    # containers. Without this, an export of a stopped project carried the
    # compose file but silently no data.
    live_services = {ci.service for ci in app.containers}
    extra_containers: List[ContainerInfo] = []
    for svc, spec in (app.compose_services or {}).items():
        if svc in live_services:
            continue
        spec = spec or {}
        ctr_name = (_arcsafe(str(spec.get("container_name") or ""))
                    or _arcsafe(svc) or "ctr")
        ci = ContainerInfo(name=ctr_name, service=svc,
                           image=str(spec.get("image") or ""),
                           state="compose", status_text="compose")
        found = False
        for entry in spec.get("volumes") or []:
            typ = entry.get("type")
            target = str(entry.get("target") or "")
            if typ == "bind":
                host = str(entry.get("source") or "")
                if host and not os.path.isabs(host):
                    host = os.path.abspath(os.path.join(app.service_root or ".", host))
                rw = not bool(entry.get("read_only"))
                found = _collect_bind(ci, host, target, rw, svc) or found
            elif typ == "volume":
                key = str(entry.get("source") or "") or None
                eff = str(((app.compose_volumes.get(key or "") or {}).get("name"))
                          or key or "")
                if not eff:
                    _skip("volume", ci, "", target,
                          "anonymous volume has no name without a container")
                    continue
                if docker("volume", "inspect", eff).returncode != 0:
                    _skip("volume", ci, eff, target, "docker volume does not exist")
                    eprint(f"{C.YEL}skip missing volume {eff} ({svc}){C.R}")
                    continue
                vols.append((ci, eff, target, key))
                found = True
        if found:
            extra_containers.append(ci)
    export_containers = list(app.containers) + extra_containers

    # One copy per host path / volume, shared by every container that mounts
    # it. The bundle path is `data/<container>/<dir|volume>` so a second
    # container's "data" directory can never overwrite the first.
    used: set = set()

    def place(ci: ContainerInfo, base: str) -> str:
        ctr = _arcsafe(ci.name or ci.service) or "ctr"
        base = _arcsafe(base) or "data"
        rel = f"data/{ctr}/{base}"
        i = 2
        while rel in used:
            rel = f"data/{ctr}/{base}-{i}"
            i += 1
        used.add(rel)
        return rel

    bind_rel: Dict[str, str] = {}
    for ci, host, _t in binds:
        if host not in bind_rel:
            bind_rel[host] = place(
                ci, os.path.basename(host.rstrip("/")) or "data")
    vol_rel: Dict[str, str] = {}
    for ci, vol, _t, _k in vols:
        if vol not in vol_rel:
            vol_rel[vol] = place(ci, vol)

    def _sz(p: str) -> int:
        return du_size(p) if os.path.isdir(p) else (os.path.getsize(p) if os.path.exists(p) else 0)

    vsz = {v: volume_size(v, allow_pull=True) for v in vol_rel}
    need = du_size(app.service_root)
    need += sum(_sz(h) for h in bind_rel)
    need += sum(s for s in vsz.values() if s > 0)
    free = free_space(out_dir)
    if free and need and free < need * 2.2:
        return report_problem(
            f"not enough free space in {out_dir}",
            fields=[("needed", f"~{human_size(int(need * 2.2))} (copy + archive)"),
                    ("available", human_size(free))],
            cause="staging copy plus the archive both live in the output directory",
            fixes=[f"df -h {shq(out_dir)}",
                   f"{PROG} export {app.name} -o <bigger-dir>"])

    print(f"app:      {app.name}")
    print(f"service:  {app.service_root}  ({human_size(du_size(app.service_root))})")
    if gi:
        dirty = (f"{gi.get('dirty')} changed file(s)"
                 if gi.get("dirty") is not None else "dirty: unknown")
        print(f"git:      {display_url(gi.get('remote') or '(no origin)')}")
        print(f"          branch {gi.get('branch') or '?'} · "
              f"commit {(gi.get('commit') or '?')[:12]} · {dirty}")
        if with_git:
            print(f"  {C.YEL}.git/ included — check .git/config for embedded tokens!{C.R}")
        else:
            print(f"  {C.DIM}.git/ excluded; the target gets the remote+commit above{C.R}")
    for h, rel in bind_rel.items():
        print(f"data:     {h} -> {rel}  ({human_size(_sz(h))})")
    for v, rel in vol_rel.items():
        print(f"volume:   {v} -> {rel}  ({size_str(vsz.get(v, -1))})")
    if skipped:
        print(f"{C.YEL}not bundled:{C.R} {len(skipped)} mount(s) — "
              f"see the manifest's `skipped` list")
        for s in skipped[:8]:
            print(f"  - {s['kind']} {s['source'] or s['target']} "
                  f"({s['container']}): {s['reason']}")
        if len(skipped) > 8:
            print(f"  … and {len(skipped) - 8} more")
    print(f"caddy:    {', '.join(app.caddy_site_files) or '(none found)'}")
    print(f"bundle:   {bundle}")
    if getattr(args, "no_source_ip", False):
        src4 = normalize_ip(getattr(args, "source_ipv4", None), 4)
        src6 = normalize_ip(getattr(args, "source_ipv6", None), 6)
        src_notes = ([] if (src4 or src6)
                     else ["source IP recording skipped (--no-source-ip)"])
    else:
        src4, src6, src_notes = detect_public_ips(
            getattr(args, "source_ipv4", None),
            getattr(args, "source_ipv6", None))
    source_bits = ([f"IPv4 {src4}"] if src4 else []) + \
                  ([f"IPv6 {src6}"] if src6 else [])
    print(f"source IP: {', '.join(source_bits) if source_bits else '(not detected)'}")
    for note in src_notes:
        print(f"  {C.DIM}{note}{C.R}")
    if args.dry_run:
        print(f"{C.DIM}DRY RUN: would stage, verify ({verify}) and write the bundle. "
              f"The source is not touched.{C.R}")
        return 0

    try:
        stage = tempfile.mkdtemp(prefix=".inv_export_", dir=out_dir)
    except OSError as e:
        return report_file_error(out_dir, e, "create a staging directory")
    svc_stage = os.path.join(stage, "service")
    stopped = False
    try:
        if args.stop and app.state == "RUNNING":
            print(f"stopping {app.name} for a consistent snapshot ...")
            p = compose("-f", app.compose_file, "stop", cwd=app.service_root)
            if p.returncode != 0:
                raise ToolError(
                    f"could not stop '{app.name}' for the snapshot",
                    fields=[("command", f"docker compose -f {app.compose_file} stop"),
                            ("exit", str(p.returncode)),
                            ("error", first_line(p.stderr))],
                    fixes=["fix the compose/daemon error or export without --stop"])
            stopped = True

        # 1. service dir (data dirs living inside it are carried under data/)
        if not copy_any(app.service_root, svc_stage):
            raise ToolError(
                f"could not copy the service directory: {app.service_root}",
                fields=[("from", app.service_root), ("to", svc_stage)],
                fixes=[f"df -h {shq(out_dir)}", f"ls -ld {shq(app.service_root)}"])
        root_abs = os.path.abspath(app.service_root)
        for host in bind_rel:
            if host.startswith(root_abs + os.sep):
                victim = os.path.join(svc_stage, safe_rel(host, app.service_root))
                if os.path.isdir(victim):
                    shutil.rmtree(victim, ignore_errors=True)
                elif os.path.exists(victim):
                    os.unlink(victim)
        if gi and not with_git:
            git_path = os.path.join(svc_stage, ".git")
            if os.path.isdir(git_path):
                shutil.rmtree(git_path, ignore_errors=True)
            elif os.path.exists(git_path):
                os.unlink(git_path)
        if args.no_env:
            for fn in (".env", ".env.local"):
                p = os.path.join(svc_stage, fn)
                if os.path.exists(p):
                    os.unlink(p)

        checksums: Dict[str, Optional[str]] = {}

        # 2. bind mounts — same code path as migrate-vol's copy + verify
        for host, rel in bind_rel.items():
            dst = os.path.join(stage, rel)
            print(f"copying {host} ...")
            if not copy_any(host, dst):
                raise ToolError(f"could not copy bind mount {host}",
                                fields=[("from", host), ("to", dst)],
                                fixes=["check permissions and free space",
                                       "re-run with --stop for a frozen snapshot"])
            src_fp = path_fingerprint(host, verify)
            dst_fp = path_fingerprint(dst, verify)
            if verify != "none" and (not src_fp or src_fp != dst_fp):
                raise ToolError(
                    f"{host} changed while it was being copied",
                    fields=[("source", src_fp or "(unreadable)"),
                            ("copy", dst_fp or "(unreadable)")],
                    cause="a live writer touched the tree during the copy",
                    fixes=["re-run with --stop for a frozen snapshot",
                           "or stop that writer and retry"])
            checksums[rel] = src_fp

        # 3. named volumes — copied out, never migrated or deleted on the source
        for vol, rel in vol_rel.items():
            dst = os.path.join(stage, rel)
            print(f"copying volume {vol} ...")
            if not copy_volume_to_host(vol, dst):
                raise ToolError(f"could not copy volume {vol}",
                                fields=[("volume", vol), ("to", dst)],
                                fixes=[f"docker volume inspect {vol}",
                                       f"df -h {shq(out_dir)}"])
            ok, detail, cause = verify_volume_copy(vol, dst, verify)
            dst_fp = dir_fingerprint(dst, verify)
            if verify != "none" and (not ok or not dst_fp):
                raise ToolError(
                    f"volume {vol} does not match its copy",
                    fields=[("method", verify),
                            ("detail", detail or "(no detail)"),
                            ("copy fingerprint", dst_fp or "(unreadable)")],
                    cause=cause or "the volume is still being written to, "
                                   "or the helper image failed",
                    fixes=["re-run with --stop for a frozen snapshot",
                           f"docker pull {ALPINE_IMAGE}"])
            checksums[rel] = dst_fp

        checksums["service"] = path_fingerprint(svc_stage, verify)

        # 4. caddy: the app's site file, or the whole monolith for a manual merge
        caddy_entries = []
        caddy_dir = os.path.join(stage, "caddy")
        try:
            os.makedirs(caddy_dir, exist_ok=True)
        except OSError as e:
            raise ToolError("cannot create the caddy staging dir",
                            fields=[("path", caddy_dir),
                                    ("error", getattr(e, "strerror", str(e)))],
                            fixes=[f"df -h {shq(out_dir)}"])
        for cf in app.caddy_site_files:
            if not os.path.isfile(cf):
                continue
            inline = os.path.basename(cf) == "Caddyfile"
            rel = f"caddy/{'Caddyfile.inline' if inline else _arcsafe(os.path.basename(cf))}"
            if any(e["bundle"] == rel for e in caddy_entries):
                continue
            try:
                shutil.copy2(cf, os.path.join(stage, rel))
            except OSError as e:
                raise ToolError(
                    f"cannot copy caddy site {cf}",
                    fields=[("path", cf), ("error", getattr(e, "strerror", str(e)))],
                    fixes=[f"ls -l {shq(cf)}", "run the export as a user that can read it"])
            caddy_entries.append({"orig": cf, "bundle": rel, "inline": inline})

        containers = []
        for ci in export_containers:
            containers.append({
                "name": ci.name, "service": ci.service, "image": ci.image,
                "db_engine": ci.db_engine,
                "binds": [{"orig": h, "target": t, "bundle": bind_rel[h],
                           "rw": bool(getattr(c2, "bind_rw", {}).get(h, True)),
                           "kind": ("file" if (os.path.exists(h)
                                               and not os.path.isdir(h)) else "dir")}
                          for c2, h, t in binds if c2 is ci],
                "volumes": [{"name": v, "target": t, "bundle": vol_rel[v],
                             "key": k}
                            for c2, v, t, k in vols if c2 is ci],
            })

        manifest = {
            "format": BUNDLE_FORMAT, "version": BUNDLE_VERSION,
            "layout": BUNDLE_LAYOUT,
            "fingerprint": BUNDLE_FINGERPRINT,
            "special_binds": "data-only",
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "host": socket.gethostname(),
            "source_ips": {"ipv4": src4, "ipv6": src6},
            "app": app.name,
            "domains": list(app.domains),
            "service_root": app.service_root,
            "compose_file": safe_rel(app.compose_file, app.service_root),
            "caddy_inline": app.caddy_inline,
            "caddy": caddy_entries,
            "containers": containers,
            "skipped": skipped,
            "verify": verify,
            "env_included": not args.no_env,
            "checksums": checksums,
            "sizes": {rel: _sz(os.path.join(stage, rel)) for rel in checksums},
            "git": ({**{k: v for k, v in gi.items() if k != "remotes"},
                     "remote": display_url(gi.get("remote") or ""),
                     "included": with_git} if gi else None),
        }
        manifest_path = os.path.join(stage, BUNDLE_MANIFEST)
        try:
            write_text_file(manifest_path, json.dumps(manifest, indent=2))
        except OSError as e:
            raise ToolError("cannot write the bundle manifest",
                            fields=[("path", manifest_path),
                                    ("error", getattr(e, "strerror", str(e)))],
                            fixes=[f"df -h {shq(out_dir)}"])
        print(f"packing {bundle} ...")
        try:
            with tarfile.open(bundle, "w:gz") as t:
                # Manifest first: the picker can describe a multi-GB bundle
                # without decompressing the whole payload.
                t.add(manifest_path, arcname=BUNDLE_MANIFEST, recursive=False)
                for sub in ("caddy", "data", "service"):
                    sub_path = os.path.join(stage, sub)
                    if os.path.isdir(sub_path):
                        t.add(sub_path, arcname=sub)
        except (OSError, tarfile.TarError) as e:
            raise ToolError("cannot write the bundle archive",
                            fields=[("path", bundle),
                                    ("error", getattr(e, "strerror", str(e)))],
                            fixes=[f"df -h {shq(out_dir)}",
                                   "check that the output dir is writable"])
    except ToolError as e:
        report_problem(e.title, fields=e.fields, cause=e.cause,
                       fixes=e.fixes, notes=e.notes)
        _discard_partial()
        return 1
    except Exception as e:  # noqa: BLE001
        report_problem(
            "export failed",
            fields=[("app", app.name), ("error", f"{type(e).__name__}: {e}")],
            cause="an unexpected error; the half-written bundle was removed",
            fixes=[f"{PROG} export {app.name} -o {shq(out_dir)} --verify=size",
                   "re-run with --stop if the app is being written to"])
        _discard_partial()
        return 1
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if stopped:
            print(f"starting {app.name} again ...")
            p = compose("-f", app.compose_file, "up", "-d", cwd=app.service_root)
            if p.returncode != 0:
                eprint(f"{C.RED}could not restart {app.name}: "
                       f"{first_line(p.stderr)}{C.R}")

    try:
        os.chmod(bundle, 0o600)
    except OSError:
        pass
    print(f"{C.GRN}bundle: {bundle}  ({human_size(os.path.getsize(bundle))}){C.R}")
    print(f"sha256: {file_sha256(bundle)}")
    if not args.no_env:
        print(f"{C.YEL}note: the bundle contains .env (secrets). Keep it chmod 600, "
              f"never commit it.{C.R}")
    print(f"{C.DIM}import on the new host: {PROG} import {os.path.basename(bundle)}{C.R}")
    if gi and not with_git:
        print(f"{C.DIM}git: .git/ was excluded; the new host can restore it with:{C.R}")
        print(f"  {C.DIM}git init && git remote add origin "
              f"{display_url(gi.get('remote') or '<url>')}{C.R}")
        print(f"  {C.DIM}git fetch && git reset --hard {gi.get('commit') or '<sha>'}{C.R}")
    return 0


def bundle_search_dirs() -> List[str]:
    """Where a human usually keeps exported bundles (cwd first)."""
    dirs: List[str] = []
    raw = [os.getcwd()] + list(BUNDLE_DIRS) + list(BUNDLE_SEARCH_DIRS)
    for d in raw:
        p = os.path.abspath(os.path.expanduser(d))
        if p not in dirs:
            dirs.append(p)
    return dirs


def discover_bundles(paths: Optional[List[str]] = None,
                     limit: int = 100) -> List[Dict[str, Any]]:
    """Find *.tar.gz / *.tgz bundles in the given (or default) folders."""
    dirs = ([os.path.abspath(os.path.expanduser(p)) for p in paths]
            if paths else bundle_search_dirs())
    out: List[Dict[str, Any]] = []
    seen = set()
    for d in dirs:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for name in names:
            if not name.endswith((".tar.gz", ".tgz")):
                continue
            path = os.path.join(d, name)
            if not os.path.isfile(path):
                continue
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            try:
                st = os.stat(path)
            except OSError:
                continue
            m = re.match(r"bundle-(.+?)-(\d{8}-\d{4})\.(?:tar\.gz|tgz)$", name)
            out.append({
                "path": path, "name": name, "dir": d,
                "app": m.group(1) if m else "",
                "date": m.group(2) if m else "",
                "size": st.st_size, "mtime": st.st_mtime,
            })
    out.sort(key=lambda b: b["mtime"], reverse=True)
    return out[:limit]


def _print_bundles(candidates: List[Dict[str, Any]], dirs: List[str],
                   wanted: str = "") -> None:
    print(f"\n{C.B}Which bundle do you want to import?{C.R}")
    if wanted:
        print(f"  you gave : {wanted}")
    print(f"  looked in: {', '.join(dirs) or '(none)'}")
    if not candidates:
        print("  I found no *.tar.gz bundle files there.")
        return
    print(f"  found {len(candidates)} bundle(s), newest first:")
    for i, b in enumerate(candidates[:30], 1):
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(b["mtime"]))
        app = f"  [{b['app']}]" if b["app"] else ""
        print(f"   [{i}] {b['name']}{app}  {human_size(b['size'])}  {when}")
        print(f"       {b['path']}")
    if len(candidates) > 30:
        print(f"   … and {len(candidates) - 30} more")


def _pick_bundle(wanted: Optional[str],
                 explicit_dir: Optional[str] = None) -> Tuple[str, List[Dict[str, Any]], List[str]]:
    """(chosen path, candidates, searched dirs); empty path when not chosen."""
    dirs = ([os.path.abspath(os.path.expanduser(explicit_dir))] if explicit_dir
            else bundle_search_dirs())
    candidates = discover_bundles(dirs)
    if wanted:
        raw = os.path.abspath(os.path.expanduser(wanted))
        if os.path.isfile(raw):
            return raw, candidates, dirs
        base = os.path.basename(raw)
        exact = [c for c in candidates if c["name"] == base]
        if len(exact) == 1:
            return exact[0]["path"], candidates, dirs
    if not is_tty():
        return "", candidates, dirs
    _print_bundles(candidates, dirs, wanted or "")
    if not candidates:
        return "", candidates, dirs
    while True:
        try:
            ans = input("  type a number (or a path) — Enter cancels: ").strip()
        except EOFError:
            print()
            return "", candidates, dirs
        if not ans:
            return "", candidates, dirs
        if ans.isdigit() and 1 <= int(ans) <= min(30, len(candidates)):
            return candidates[int(ans) - 1]["path"], candidates, dirs
        path = os.path.abspath(os.path.expanduser(ans))
        if os.path.isfile(path):
            return path, candidates, dirs
        print(f"  {C.YEL}that is not a file: {path}{C.R}")


def cmd_import(args, ctx, apps):
    wanted = getattr(args, "bundle", None)
    bundle = ""
    searched: List[str] = []
    candidates: List[Dict[str, Any]] = []
    if wanted:
        raw = os.path.abspath(os.path.expanduser(str(wanted)))
        if os.path.isfile(raw):
            bundle = raw
        else:
            bundle, candidates, searched = _pick_bundle(
                str(wanted), raw if os.path.isdir(raw) else None)
    else:
        bundle, candidates, searched = _pick_bundle(None)
    if not bundle:
        return report_problem(
            "no bundle was selected — nothing was imported",
            fields=[("you gave", wanted or "(nothing)"),
                    ("folders searched", "\n".join(searched) or "(none)"),
                    ("bundles found", "\n".join(
                        f"{b['name']}  {human_size(b['size'])}  {b['path']}"
                        for b in candidates[:10]) or "(none)")],
            cause="import needs one exported bundle file (.tar.gz); the path "
                  "given did not exist and no bundle was picked",
            fixes=[f"{PROG} import <the bundle .tar.gz> --dry-run",
                   "put the bundle in /opt/docker/backup (or the current folder) "
                   "and run the command again",
                   f"{PROG} export <app> -o /opt/docker/backup   # on the old host"])
    bundle = os.path.abspath(bundle)
    if not os.path.isfile(bundle):
        here = os.getcwd()
        near = []
        try:
            near = [f for f in os.listdir(here)
                    if f.endswith((".tar.gz", ".tgz"))][:5]
        except OSError:
            pass
        return report_problem(
            "bundle not found",
            fields=[("path", bundle), ("cwd", here),
                    ("bundle files here", ", ".join(near) or "(none)")],
            fixes=["cd to the directory you copied the bundle to",
                   f"{PROG} import <bundle.tar.gz> --dry-run"])

    m, problems, legacy = read_bundle_manifest(bundle)
    if m is None or problems:
        return report_problem(
            "refusing this bundle — nothing was written",
            fields=[("bundle", bundle),
                    ("size", human_size(os.path.getsize(bundle)))],
            notes=problems or ["unreadable manifest"],
            fixes=["re-create the bundle with `export` from the source host",
                   "if it was edited, restore the original file"])
    if legacy:
        print(f"{C.YEL}note: this bundle uses the legacy {BUNDLE_MANIFEST_LEGACY}; "
              f"new exports use {BUNDLE_MANIFEST}{C.R}")

    name = (args.rename or m["app"]).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        return report_problem(
            f"invalid app name: {name!r}",
            fields=[("allowed", "letters, digits, . _ -")],
            fixes=[f"{PROG} import {shq(bundle)} --rename <valid-name> --dry-run"])
    service_root = os.path.abspath(args.service_root or STD_SERVICE_ROOT)
    data_root = os.path.abspath(args.data_root or STD_DATA_ROOT)
    try:
        svc_dst, data_dsts = bundle_targets(m, name, service_root, data_root)
        rw = bundle_rewrite_map(m, name, service_root, data_root)
    except ToolError as e:
        report_problem(e.title, fields=e.fields, cause=e.cause, fixes=e.fixes)
        return 1

    # ---- preflight: no merge, no overwrite, enough room ----
    blockers = []
    if os.path.isdir(svc_dst) and os.listdir(svc_dst):
        blockers.append(f"{svc_dst} exists and is not empty — refusing (never merge)")
    for rel, dst in data_dsts.items():
        if os.path.isdir(dst) and os.listdir(dst):
            blockers.append(f"{dst} exists and is not empty — refusing (never merge)")
    need = sum(int(v) for v in (m.get("sizes") or {}).values() if v)
    probe = data_root if os.path.isdir(data_root) else "/"
    free = free_space(probe)
    if free and need and free < need * 1.15:
        blockers.append(f"{probe}: needs ~{human_size(int(need * 1.15))}, "
                        f"have {human_size(free)}")
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    for dest in (service_root, data_root):
        anc = dest
        while anc and not os.path.isdir(anc):
            anc = os.path.dirname(anc)
        if anc and not os.access(anc, os.W_OK) and not is_root:
            blockers.append(f"{anc}: not writable by this user (run as root or chown)")

    sites_preview = _caddy_sites_dir(ctx, create=False)
    caddy_plan = []
    for ent in m.get("caddy") or []:
        if ent.get("inline"):
            caddy_plan.append((ent, os.path.join(svc_dst, "Caddyfile.bundled")))
        else:
            caddy_plan.append((ent, os.path.join(sites_preview or svc_dst,
                                                 f"{name}.caddy")))
    for ent, dst in caddy_plan:
        if not ent.get("inline") and os.path.exists(dst) and not args.yes:
            blockers.append(f"caddy site already exists: {dst} — refusing to overwrite "
                            f"(pass --yes only if you mean it)")

    print(f"bundle:   {bundle}")
    print(f"app:      {m['app']} -> {name}")
    print(f"service:  {svc_dst}")
    for rel, dst in data_dsts.items():
        print(f"data:     {rel} -> {dst}")
    left_alone = []
    for c in m.get("containers") or []:
        for b in c.get("binds") or []:
            if _bundle_bind_special(m, b):
                left_alone.append(f"{b.get('orig') or '?'} -> "
                                  f"{b.get('target') or '?'}")
    if left_alone:
        print(f"{C.DIM}left alone (config/plumbing, not imported): "
              f"{'; '.join(left_alone[:6])}"
              f"{' …' if len(left_alone) > 6 else ''}{C.R}")
    if m.get("domains"):
        print(f"domains:  {', '.join(m['domains'])}")
    for ent, dst in caddy_plan:
        print(f"caddy:    {dst}" + ("  (inline: merge by hand)" if ent.get("inline") else ""))
    if m.get("git"):
        git = m["git"]
        print(f"git:      {display_url(git.get('remote') or '(no origin)')} "
              f"@ {(git.get('commit') or '?')[:12]}"
              + ("  (.git included)" if git.get("included") else "  (.git not included)"))
    if blockers:
        report_problem(
            "preflight failed — nothing was changed",
            fields=[("bundle", bundle), ("app", name)],
            cause="the target layout is not safe to import into",
            notes=blockers,
            fixes=[f"{PROG} import {shq(bundle)} --rename <another-name> --dry-run",
                   f"ls -la {shq(svc_dst)}",
                   "never merge two apps into one directory"])
        return 1
    dns_plan = plan_cloudflare_dns(
        m.get("domains") or [], m.get("source_ips") or {}, args,
        interactive=is_tty() and not args.yes and not args.dry_run)
    _print_cloudflare_plan(dns_plan)
    if args.dry_run:
        print(f"{C.DIM}DRY RUN: would extract, verify ({m.get('verify') or 'hash'}), "
              f"rewrite paths and place the files. Nothing was written.{C.R}")
        return 0
    ask = f"Import {name} here?"
    if dns_plan.changes:
        ask = f"Import {name} here and apply the Cloudflare DNS changes above?"
    if not confirm(ask, default=True, yes=args.yes):
        print(f"{C.YEL}aborted: nothing was imported "
              f"(pass --yes for non-interactive){C.R}")
        return 0

    _caddy_sites_dir(ctx, create=True)
    parent = data_root if os.path.isdir(data_root) else None
    try:
        tmp = tempfile.mkdtemp(prefix=".inv_import_", dir=parent)
    except OSError as e:
        return report_file_error(parent or "/tmp", e, "create a staging directory")
    notes: List[str] = []
    created: List[str] = []
    site_backups: List[Tuple[str, str]] = []

    def rollback() -> bool:
        ok = True
        for dst, bak in reversed(site_backups):
            try:
                restore_file(dst, bak)
            except ToolError as e:
                ok = False
                eprint(f"{C.RED}{e.title}: {dst}{C.R}")
        for p in reversed(created):
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                elif os.path.exists(p):
                    os.unlink(p)
            except OSError:
                ok = False
        return ok

    compose_dst = ""
    try:
        extract_bundle(bundle, tmp)

        # verify the payload against the manifest before anything lands in /opt
        verify_mode = m.get("verify") or "hash"
        algo = str(m.get("fingerprint") or "")
        bad: List[str] = []
        legacy_bad: List[str] = []
        for rel, fp in (m.get("checksums") or {}).items():
            if not fp or verify_mode == "none":
                continue
            src = os.path.join(tmp, rel)
            if algo == BUNDLE_FINGERPRINT:
                got = path_fingerprint(src, verify_mode)
            else:
                # v1 bundles stored a raw-tar checksum, which depends on
                # filesystem readdir order. Try it, but never call a valid
                # bundle corrupt because of member order.
                got = legacy_path_fingerprint(src, verify_mode)
            if not got or got != fp:
                (bad if algo == BUNDLE_FINGERPRINT else legacy_bad).append(rel)
        if bad:
            raise ToolError(
                "the bundle payload does not match its manifest",
                fields=[("bundle", bundle), ("mismatched", ", ".join(bad[:8]))],
                cause="the file was corrupted in transit, or edited after export",
                fixes=["copy the bundle again (compare its sha256)",
                       f"sha256sum {shq(bundle)}"])
        if legacy_bad:
            notes.append(
                "legacy bundle checksum is order-sensitive and did not match "
                f"for {len(legacy_bad)} payload(s); the archive itself is intact. "
                "Re-export with this version for strict verification.")
            print(f"{C.YEL}note: legacy checksum order differs for "
                  f"{', '.join(legacy_bad[:4])} — continuing; re-export with "
                  f"this version for a strict check{C.R}")
        if verify_mode != "none":
            if legacy_bad:
                print(f"{C.YEL}verified payload by archive integrity "
                      f"(legacy checksum order differs){C.R}")
            else:
                print(f"{C.GRN}verified payload ({verify_mode}){C.R}")

        try:
            os.makedirs(os.path.dirname(svc_dst), exist_ok=True)
        except OSError as e:
            raise ToolError("cannot create the service parent directory",
                            fields=[("path", os.path.dirname(svc_dst)),
                                    ("error", getattr(e, "strerror", str(e)))],
                            fixes=["run as root or chown /opt/docker"])
        created.append(svc_dst)
        if not copy_any(os.path.join(tmp, "service"), svc_dst):
            raise ToolError(f"cannot copy the service dir to {svc_dst}",
                            fields=[("from", os.path.join(tmp, "service")),
                                    ("to", svc_dst)],
                            fixes=["check free space and permissions"])
        for rel, dst in data_dsts.items():
            src = os.path.join(tmp, rel)
            if not os.path.exists(src):
                notes.append(f"missing in bundle: {rel}")
                continue
            created.append(dst)
            if not copy_any(src, dst):
                raise ToolError(f"cannot copy {rel} to {dst}",
                                fields=[("from", src), ("to", dst)],
                                fixes=["check free space and permissions"])

        # rewrite the source's absolute paths to this host's layout
        if rw:
            for fn in sorted(os.listdir(svc_dst)):
                p = os.path.join(svc_dst, fn)
                if not os.path.isfile(p):
                    continue
                if not (fn == ".env" or fn.lower().endswith(REWRITE_SUFFIXES)):
                    continue
                text = read_text_file(p)
                new = text
                for old in sorted(rw, key=len, reverse=True):
                    new = new.replace(old, rw[old])
                # The one confirmation above covers every file this import
                # rewrites: no per-file prompts once the user said go.
                if new != text and not write_file_confirm(p, new, True, False):
                    notes.append(f"declined: {p} still has the old absolute paths")

        compose_dst = os.path.join(svc_dst, m.get("compose_file") or "compose.yml")

        # named volumes become host bind mounts on the target
        if os.path.isfile(compose_dst):
            for c in m.get("containers") or []:
                for v in c.get("volumes") or []:
                    dst = data_dsts.get(v.get("bundle") or "")
                    if not dst:
                        continue
                    if not edit_compose_bindmount(
                            compose_dst, c.get("service") or "", v.get("target") or "",
                            v.get("name") or "", dst, yes=True, dry_run=False,
                            vol_key=v.get("key"), project=m.get("app") or name):
                        raise ToolError(
                            f"cannot rewrite volume '{v.get('name')}' in the restored compose",
                            fields=[("compose", compose_dst),
                                    ("wanted", f"{dst}:{v.get('target')}")],
                            cause="left as a named volume, the app would start EMPTY",
                            fixes=["edit the volumes entry by hand, then run compose up"])
            if DEFAULT_NET not in read_text_file(compose_dst):
                notes.append(f"compose does not declare {DEFAULT_NET}: run "
                             f"`{PROG} add-network {name}`")

        # --rename: service keys / container_name / caddy upstreams follow the new name
        renamed = False
        if name != m["app"] and os.path.isfile(compose_dst):
            print(f"renaming {m['app']}_* -> {name}_* ...")
            rename_service_and_caddy(svc_dst, m["app"], name,
                                     yes=True, dry_run=False,
                                     caddy_files=[])
            renamed = True

        # caddy placement
        for ent, dst in caddy_plan:
            src = os.path.join(tmp, ent["bundle"])
            if not os.path.isfile(src):
                continue
            if ent.get("inline"):
                try:
                    shutil.copy2(src, dst)
                except OSError as e:
                    raise ToolError("cannot write the bundled Caddyfile",
                                    fields=[("path", dst),
                                            ("error", getattr(e, "strerror", str(e)))])
                notes.append(f"monolithic Caddyfile bundled as {dst}: merge the block for "
                             f"{', '.join(m.get('domains') or [])} into the target Caddyfile")
                continue
            text = read_text_file(src)
            for old in sorted(rw, key=len, reverse=True):
                text = text.replace(old, rw[old])
            if renamed:
                text = re.sub(r"\b" + re.escape(m["app"]) + r"_", name + "_", text)
            if os.path.exists(dst):
                bak = backup_file(dst)
                site_backups.append((dst, bak))
                if not write_file_confirm(dst, text, True, False):
                    notes.append(f"declined: existing caddy site {dst} was left unchanged")
                    continue
            else:
                try:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    write_text_file(dst, text)
                except OSError as e:
                    raise ToolError("cannot write the caddy site",
                                    fields=[("path", dst),
                                            ("error", getattr(e, "strerror", str(e)))],
                                    fixes=["run as root or chown the caddy sites dir"])
                created.append(dst)
                print(f"wrote {dst}")
            notes.append(f"caddy site placed at {dst}")
    except ToolError as e:
        cleaned = rollback()
        report_problem(
            e.title,
            fields=e.fields,
            cause=e.cause,
            fixes=e.fixes,
            notes=[*e.notes, *(notes if notes else []),
                   "rollback: " + ("removed everything this run created"
                                   if cleaned else
                                   "PARTIAL — inspect the paths above")])
        return 1
    except Exception as e:  # noqa: BLE001
        cleaned = rollback()
        report_problem(
            "import failed",
            fields=[("bundle", bundle), ("error", f"{type(e).__name__}: {e}")],
            cause="an unexpected error while placing the files",
            fixes=[f"{PROG} import {shq(bundle)} --dry-run",
                   "check free space / permissions on the target roots"],
            notes=["rollback: " + ("removed everything this run created"
                                   if cleaned else
                                   "PARTIAL — inspect the paths above")])
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    if not m.get("env_included", True):
        notes.append(".env was left out of this bundle — recreate it before starting")
    ledger_add({"app": name, "kind": "import", "bundle": bundle,
                "service_dir": svc_dst, "compose_file": compose_dst,
                "state": "IMPORTED", "finished": time.strftime("%Y-%m-%dT%H:%M:%S")})

    print(f"{C.GRN}imported {name}{C.R}")
    for n in notes:
        print(f"  {C.DIM}{n}{C.R}")
    if args.start and not os.path.isfile(compose_dst):
        return report_problem(
            "the bundle has no compose file at the expected path — cannot --start",
            fields=[("compose", compose_dst), ("bundle", bundle)],
            fixes=["inspect the bundle: tar tzf <bundle> | grep -i compose",
                   "import without --start and fix the layout by hand"])
    if args.start and os.path.isfile(compose_dst):
        print("starting ...")
        p = compose("-f", compose_dst, "up", "-d", cwd=svc_dst)
        if p.returncode != 0:
            return report_problem(
                f"'{name}' was imported but did not start",
                fields=[("compose", compose_dst),
                        ("error", first_line(p.stderr) or f"exit {p.returncode}")],
                fixes=[f"docker compose -f {shq(compose_dst)} config",
                       f"docker compose -f {shq(compose_dst)} up -d",
                       "the files are in place; nothing was deleted"],
                notes=["fix the app error, then start it again"])
    else:
        print("\nnext:")
        print(f"  cd {svc_dst} && docker compose up -d")
    dns_ok = apply_cloudflare_dns_plan(dns_plan)
    print(f"  {caddy_reload_hint()}")
    if not dns_ok:
        print(f"{C.YEL}imported {name}, but the Cloudflare DNS changes had "
              f"errors — see above{C.R}")
        return 1
    return 0


# =============================================================================
# FIX (interactive / fix-all loop)
# =============================================================================

def collect_fixables(apps: List[AppInfo]) -> List[Dict[str, Any]]:
    """Every repairable drift item, one per container/app, with plain wording.

    Sizes use the cheap batch lookup: no image pulls and no per-volume `du`
    just to render a menu.
    """
    items: List[Dict[str, Any]] = []
    for a in apps:
        for ci in a.containers:
            if not ci.named_volumes:
                continue
            vols = [v for v, _d in ci.named_volumes]
            targets = {v: d for v, d in ci.named_volumes}
            sizes = [volume_size(v) for v in vols]
            size = -1 if any(s < 0 for s in sizes) else sum(sizes)
            items.append({
                "kind": "volume",
                "app": a.name, "container": ci.name, "volume": vols[0],
                "volumes": vols, "targets": targets,
                "target_inside": targets[vols[0]], "engine": ci.db_engine,
                "size": size,
                "suggested": os.path.join(STD_DATA_ROOT, a.name, ci.name),
                "title": f"{ci.name}: move {len(vols)} Docker volume(s) to a folder",
                "description": (
                    f"The container stores its data inside {len(vols)} Docker "
                    f"named volume(s) ({', '.join(vols)}). This copies the data "
                    f"to {os.path.join(STD_DATA_ROOT, a.name, ci.name)} and "
                    f"switches the compose file to a normal bind mount. Verified "
                    f"before switching; the old volume is kept as a backup."),
            })
        if "NONSTD_NET" in a.flags:
            items.append({
                "kind": "network", "app": a.name,
                "title": f"{a.name}: join the caddy network",
                "description": (
                    "The app is not attached to the shared Docker network that "
                    "Caddy uses, so domains may return 502. This inspects the "
                    "host first, then declares the network in compose (reusing "
                    "an existing one when it clearly matches)."),
            })
        move_needed = any(f in a.flags for f in
                          ("NONSTD_DIR", "DATA_OUTSIDE_DOCKDATA", "DATA_INSIDE_PROJECT"))
        if move_needed:
            src_root = os.path.abspath(a.service_root or "")
            same_service = src_root == os.path.abspath(
                os.path.join(STD_SERVICE_ROOT, a.name))
            paths = [p for p in a.data_paths
                     if same_service or not os.path.abspath(p).startswith(src_root + os.sep)]
            preview, blockers, _skip = plan_data_moves(
                a, paths, os.path.join(STD_DATA_ROOT, a.name), False)
            items.append({
                "kind": "move", "app": a.name,
                "moves": preview, "blockers": blockers,
                "suggested": os.path.join(STD_DATA_ROOT, a.name),
                "title": f"{a.name}: move to the standard layout",
                "description": (
                    "Puts the app's compose folder under "
                    f"{os.path.join(STD_SERVICE_ROOT, a.name)} and its data "
                    "folders under the data root. Paths in compose/.env are "
                    "rewritten (including ./relative and ${VAR} forms), and the "
                    "result is verified before the app is started."),
            })
        if any(f.startswith("SQLITE_UNKNOWN") for f in a.flags):
            items.append({
                "kind": "sqlite_unknown", "app": a.name,
                "title": f"{a.name}: find the SQLite database file",
                "description": ("The container runs SQLite but the database file "
                                "was not found in a mounted folder. This asks you "
                                "for the path inside the container."),
            })
    return items

def _fix_item_key(i: Dict[str, Any]):
    return (i.get("kind"), i.get("app"), i.get("container"), i.get("volume"))


def cmd_fix(args, ctx, apps):
    only = args.only
    app_filter = getattr(args, "app", None)
    if app_filter and not any(a.name == app_filter or a.label == app_filter for a in apps):
        return app_lookup_problem(apps, app_filter, "fix")

    def select(items):
        if app_filter:
            items = [i for i in items
                     if i.get("app") == app_filter
                     or any(a.name == i.get("app") and a.label == app_filter for a in apps)]
        if only:
            allowed = set(only.split(","))
            items = [i for i in items if i["kind"] in allowed or
                     (i["kind"] == "volume" and "volumes" in allowed) or
                     (i["kind"] == "move" and "paths" in allowed)]
        return items

    items = select(collect_fixables(apps))
    if not items:
        print(f"{C.GRN}nothing to fix{C.R}")
        return 0

    if args.fix_all:
        results = []
        failed = 0
        for i in items:
            print(f"\n{C.B}>>> {i.get('title') or (i['kind'] + ' ' + str(i.get('app')))}{C.R}")
            if i.get("description"):
                for line in str(i["description"]).splitlines():
                    print(f"    {line}")
            try:
                rc = do_fix_item(i, ctx, apps, interactive=False,
                                 yes=args.yes, dry_run=args.dry_run)
                status = "OK" if rc == 0 else "FAILED_SAFE"
            except ToolError as e:
                report_problem(e.title, fields=e.fields, cause=e.cause,
                               fixes=e.fixes)
                status = "FAILED_SAFE"
                rc = 1
            except Exception as e:  # noqa: BLE001
                status = "FAILED"
                rc = 1
                eprint(f"{C.YEL}continuing after failure: {type(e).__name__}: {e}{C.R}")
            results.append((i, status))
            if rc != 0:
                failed += 1
        print(f"\n{C.B}summary{C.R}")
        for i, status in results:
            color = C.GRN if status == "OK" else C.YEL
            print(f"  {color}{status:<12}{C.R} {i['kind']:<8} {i.get('app')} "
                  f"{i.get('container', '')} {i.get('volume', '')}")
        return 1 if failed else 0

    # interactive: after each fix, refresh and continue offering the first item
    skipped = set()
    while True:
        apps2, _ctx2 = build_inventory(ctx.get("caddy_root"),
                                      getattr(args, "extra_services_dir", None) or [])
        apps = apps2
        items2 = [i for i in select(collect_fixables(apps2))
                  if _fix_item_key(i) not in skipped]
        if not items2:
            print(f"{C.GRN}no more fixable items{C.R}")
            break
        first = items2[0]
        print(f"\n{C.B}Detected ({len(items2)}): {first['kind']} — "
              f"{first.get('title') or first.get('app')}{C.R}")
        if first.get("description"):
            for line in str(first["description"]).splitlines():
                print(f"  {line}")
        if first["kind"] == "volume":
            print(f"  app:       {first['app']}")
            print(f"  container: {first['container']}")
            print(f"  volumes:   {', '.join(first.get('volumes') or [first['volume']])}"
                  f"  ({size_str(first['size'])})")
            for v, d in (first.get("targets") or {}).items():
                print(f"             {v} -> {d}")
            print(f"  target:    {first['suggested']}")
        elif first["kind"] == "move":
            print(f"  app:       {first['app']}")
            for m in first.get("moves") or []:
                print(f"  data:      {m['src']} -> {m['dst']}")
            for b in first.get("blockers") or []:
                print(f"  {C.YEL}! {b['kind']} at {b['dst']}{C.R}")
            print(f"  data root: {first['suggested']}")
        print("  [1] Fix this")
        print("  [2] Skip (next)")
        if first["kind"] == "volume":
            print("  [3] Change target path")
        elif first["kind"] == "move":
            print("  [3] Change data root")
        else:
            print("  [3] (not available for this item)")
        print("  [4] Show details")
        print("  [5] Quit")
        ch = (prompt_input("Choice [1]: ", "1").strip() or "1")
        if ch == "1":
            rc = do_fix_item(first, ctx, apps, interactive=True,
                             yes=args.yes, dry_run=args.dry_run)
            if rc != 0:
                skipped.add(_fix_item_key(first))
            continue
        if ch == "2":
            skipped.add(_fix_item_key(first))
            print(f"{C.DIM}skipped for this run{C.R}")
            continue
        if ch == "3":
            if first["kind"] == "volume":
                newp = prompt_input("New target path: ", "").strip()
                if newp:
                    sub = argparse.Namespace(
                        target=f"{first['app']}/{first['container']}",
                        data_target=newp, yes=False, dry_run=args.dry_run,
                    )
                    rc = cmd_migrate_db(sub, ctx, apps)
                    if rc != 0:
                        skipped.add(_fix_item_key(first))
            elif first["kind"] == "move":
                newp = prompt_input("New data root: ", "").strip()
                if newp:
                    override = dict(first)
                    override["data_to"] = os.path.abspath(os.path.expanduser(newp))
                    rc = do_fix_item(override, ctx, apps, interactive=True,
                                     yes=args.yes, dry_run=args.dry_run)
                    if rc != 0:
                        skipped.add(_fix_item_key(first))
            else:
                print(f"{C.DIM}this item has no target path to change{C.R}")
            continue
        if ch == "4":
            a = next((x for x in apps if x.name == first["app"]), None)
            if a:
                cmd_doctor(argparse.Namespace(app=a.name), ctx, [a])
            continue
        if ch == "5":
            break
    return 0

def do_fix_item(item, ctx, apps, interactive: bool, yes: bool, dry_run: bool) -> int:
    kind = item["kind"]
    if kind == "volume":
        sub = argparse.Namespace(
            target=f"{item['app']}/{item['container']}",
            data_target=None, yes=yes, dry_run=dry_run,
        )
        return cmd_migrate_db(sub, ctx, apps)
    if kind == "network":
        sub = argparse.Namespace(app=item["app"], yes=yes, dry_run=dry_run,
                                 reuse=None, create=False)
        return cmd_add_network(sub, ctx, apps)
    if kind == "move":
        app = next((x for x in apps if x.name == item["app"]), None)
        if not app:
            if interactive:
                report_problem(f"app '{item['app']}' vanished during the run",
                               fixes=[f"{PROG} list --wide"])
            return 1
        new_name = app.name
        sub = argparse.Namespace(
            app=app.name,
            to=os.path.join(STD_SERVICE_ROOT, new_name),
            data_to=item.get("data_to") or os.path.join(STD_DATA_ROOT, new_name),
            rename=None, stop=False, tar=False, yes=yes, dry_run=dry_run,
        )
        return cmd_move(sub, ctx, apps)
    if kind == "sqlite_unknown":
        print("SQLite file location not found. Provide the path inside the container or skip.")
        print("(e.g. /app/db.sqlite3 or /data/app.db)")
        ans = prompt_input("Path inside container or 'skip': ", "skip").strip()
        if ans == "skip" or not ans:
            return 1
        print(f"{C.YEL}Note: this is a manual hint; edit compose, then re-run "
              f"`{PROG} list --volumes`.{C.R}")
        return 1
    return 1

# =============================================================================
# SEARCH
# =============================================================================

def cmd_search(args, ctx, apps):
    roots = args.roots or ["/opt", "/srv", "/home", "/root"]
    print(f"{C.B}Searching: {', '.join(roots)}{C.R}")
    services_roots = expand_roots(roots)
    cfiles = find_compose_files(services_roots)
    if not cfiles:
        print("(no compose files found)")
    for c in cfiles:
        print(f"  compose: {c}")
    # caddy
    for root in services_roots:
        for dirpath, _d, filenames in os.walk(root):
            for fn in CADDYFILE_NAMES + ["Caddyfile.prod"]:
                if fn in filenames:
                    print(f"  caddy:   {os.path.join(dirpath, fn)}")
    return 0

# =============================================================================
# ENTRY
# =============================================================================

def print_help_guide() -> None:
    """Plain-language guide for humans (also shown in the TUI with `h`)."""
    p = PROG
    print(f"{C.B}{p} — what it can do for you{C.R}")
    print("""
It reads your Docker host (and Caddy) and tells you the truth about every app:
what is running, which domain goes where, where the data really lives, and what
will break. Commands that change something always show a plan first, and never
merge or overwrite data.

READ-ONLY FIRST
  list            the board: apps, containers, domains, volumes, problems
                  list --problems        only apps with a problem
                  list --volumes         which apps still use Docker volumes
                  list --networks        which apps Caddy can actually reach
  doctor          health check per app, with a suggested command per problem
                  doctor --check-git     also asks each app's git remote
                  doctor --explain       explains what each issue code means
  search          find compose files / Caddyfiles by hand

REPAIR (guided, preview-first)
  fix             walks the drift it found and offers to repair each item:
                  Docker volume -> normal folder, missing shared network,
                  non-standard paths, SQLite location. Fail-soft: one failed
                  item does not stop the rest. `fix --dry-run` shows the plan.
  move            put one app in the standard layout
                  (/opt/docker/<app> + /opt/dockdata/<app>/...), rewriting
                  compose/.env paths (absolute, ./relative and ${VAR} forms)
  migrate-vol     copy one container's named volume(s) into a normal folder,
                  verify the copy, switch compose, keep the old volume as a
                  backup. `unmigrate` reverses it; `prune` deletes backups.
  add-network     inspect caddy_net first, then declare it in compose
  rename          rename a service/container and update caddy upstreams

EXPORT / IMPORT (across hosts)
  export <app> -o DIR    one .tar.gz with compose, data, caddy site and manifest
                         (data is keyed app/container/dir or volume)
  import [file|folder]   import it; if you omit the file (or give a folder) it
                         lists the bundles it found and lets you pick one.
                         Data lands in /opt/dockdata/<app>/<container>/<dir>
                         and the compose paths are rewritten to match
                         Domains are re-pointed on Cloudflare when an API
                         token is available (DNS:Edit + Zone:Read):
                           $CLOUDFLARE_API_TOKEN, or a chmod 600
                           ~/.cloudflarekey holding the token
                         Every DNS question is asked before the import starts;
                         --no-dns leaves DNS unchanged, --dry-run shows the plan.

HOW TO READ THE OUTPUT
  problem cards say exactly what was tried, what happened, the likely cause,
  and the command that fixes it. `--json` is for scripts; `--debug` adds a
  traceback. The TUI (`deploy-tools-tui.py`) shows the same data: press `h`
  for this help, `d` health check, `f` fix, `e` export, `i` import.

SAFETY RULES
  * every mutation starts as a dry run; Apply is a separate confirmation
  * data destinations are never merged: collisions make the tool ask, or stop
  * a stopped/ambiguous plan aborts before anything is stopped or moved
  * only `prune` deletes a migrated Docker volume, and only after 7 days
""")
    print(f"{C.DIM}More detail: {p} --help, or deploy-tools-spec.md / TUI.md{C.R}")


def build_parser():
    ap = argparse.ArgumentParser(
        prog=PROG,
        description="Docker/Caddy inventory, health check and migrator",
        epilog="""WHAT THE COMMANDS ARE FOR (plain language)
  list     Read-only truth: every app, container, domain, volume and problem.
  doctor   Read-only health check with a suggested command for each problem.
           --check-git also asks each app's git remote if it still answers.
           --explain prints what each issue code means and why it matters.
  fix      Guided repair loop (preview first): named volumes -> normal folders,
           missing shared network, non-standard paths, SQLite location.
  move     Put one app (compose folder + data) in the standard layout.
  export   Pack one app (compose + data + caddy) into one .tar.gz for another
           host; records this VPS's public IPv4/IPv6 for the DNS check.
  import   Import a bundle made by export (pick one from a folder or a list)
           and optionally re-point its domains at the new VPS through
           Cloudflare (API token from CLOUDFLARE_API_TOKEN or ~/.cloudflarekey;
           --no-dns opts out; --dns-target/--dns-create-target/--dns-direct
           choose the record strategy).
  migrate-vol  Copy a named Docker volume into a bind-mount folder, verify it,
               switch compose, keep the old volume as a backup. migrate-db is an alias.
  unmigrate    Undo a migrate-vol; the old volume is used again.
  prune        Delete migrated volumes that were verified and are unused (7d+).
  add-network  Inspect caddy_net, then declare it in compose (never blind-creates).
  rename   Rename a service/container and update caddy upstreams.
  search   Find compose files and Caddyfiles by hand.

SAFETY
  Mutating commands print a plan first and only change files after you confirm.
  --dry-run means "show me, change nothing". --yes is for automation; a blocked
  or ambiguous plan refuses safely instead of guessing. Data is never merged:
  colliding destinations make the tool ask, or stop.

COMMON TASKS
  what is broken?                     {p} doctor
  back up one app                     {p} export myapp -o /opt/docker/backup
  move that backup to another VPS     copy it, then: {p} import
  stop using Docker volumes           {p} fix --only=volumes
  what will fix change?               {p} fix --dry-run

GLOBAL FLAGS
  --json / -v / --wide / --dry-run / --yes / --debug
  --config PATH         optional JSON config (default: XDG config)
  --no-config           ignore the config file
  --no-audit            do not write the operation audit log
  --no-cache            ignore the compose-config cache (fresh docker read)
  --data-root PATH      override the standard data root
  --services-dir PATH   extra root to scan for compose files (repeatable)
  --caddy-root PATH     where the Caddyfile lives, if auto-detect is wrong
""".format(p=PROG),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--verbose", "-v", action="store_true")
    ap.add_argument("--no-color", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--yes", "-y", action="store_true")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--no-cache", dest="no_cache", action="store_true",
                    help="ignore the compose-config cache and re-read docker")
    ap.add_argument("--config", default=None, help="optional JSON config path")
    ap.add_argument("--no-config", dest="no_config", action="store_true",
                    help="ignore the config file and use env/defaults")
    ap.add_argument("--no-audit", dest="no_audit", action="store_true",
                    help="disable the operation audit log")
    ap.add_argument("--data-root", dest="data_root_override", default=None,
                    help="override the standard data root")
    ap.add_argument("--caddy-root", default=None, help="Caddyfile directory (default: auto-detect)")
    ap.add_argument("--services-dir", action="append", default=[], dest="extra_services_dir",
                    help="extra root to scan for compose files (repeatable)")

    sp = ap.add_subparsers(dest="cmd", required=True)

    p = sp.add_parser("list", help="the board: running/stopped, compose, caddy, volumes, problems")
    p.add_argument("--app")
    p.add_argument("--view", default=None,
                   choices=["full", "compact", "orphans", "drift", "networks", "volumes", "domains"],
                   help="legacy names; prefer the --stopped/--problems/--volumes/... flags")
    p.add_argument("--wide", action="store_true", help="full paths inline")
    p.add_argument("--stopped", action="store_true", help="only what is not running")
    p.add_argument("--problems", action="store_true", help="only apps with an issue")
    p.add_argument("--volumes", action="store_true", help="named volumes → bind-mount readiness")
    p.add_argument("--networks", action="store_true", help="network → members, caddy reachability")
    p.add_argument("--domains", action="store_true", help="domain → container → site/state")

    p = sp.add_parser("doctor", help="read-only health check per app with suggested commands")
    p.add_argument("--app")
    p.add_argument("--check-git", dest="check_git", action="store_true",
                   help="probe each app's git remote (network, 10s timeout, prompts disabled)")
    p.add_argument("--explain", action="store_true",
                   help="explain what each issue code means and how to read it")
    p.add_argument("--strict", action="store_true",
                   help="exit 1 if any err-level issue is found (for CI)")

    p = sp.add_parser("fix", help="interactive migration loop (volumes, network, paths)")
    p.add_argument("--app")
    p.add_argument("--only", default=None, help="volumes,network,paths,renames")
    p.add_argument("--fix-all", action="store_true", help="apply everything, fail-soft")

    p = sp.add_parser("move", help="move/rename an app to the standard layout")
    p.add_argument("app")
    p.add_argument("--to", default=None, help="new service root (compose dir)")
    p.add_argument("--data-to", dest="data_to", default=None, help="new data root")
    p.add_argument("--rename", default=None, help="rename the app too")
    p.add_argument("--stop", action="store_true", help="use compose stop instead of compose down")
    p.add_argument("--tar", action="store_true", help="force tar copy across filesystems")

    p = sp.add_parser("export", help="bundle one app (compose + data + caddy) into one .tar.gz")
    p.add_argument("app")
    p.add_argument("-o", "--out", default=None, help="output directory (default: cwd)")
    p.add_argument("--no-env", dest="no_env", action="store_true",
                   help="leave .env out of the bundle (carry secrets yourself)")
    p.add_argument("--stop", action="store_true",
                   help="stop the app while copying for a consistent snapshot, then restart")
    p.add_argument("--verify", default="hash", choices=BUNDLE_VERIFY_CHOICES,
                   help="how the copy is proven equal (default: hash)")
    p.add_argument("--with-git", dest="with_git", action="store_true",
                   help="include .git/ (default: excluded; tokens may live in .git/config)")
    p.add_argument("--source-ipv4", dest="source_ipv4", default=None,
                   help="public IPv4 of this VPS to record in the bundle "
                        "(default: detect)")
    p.add_argument("--source-ipv6", dest="source_ipv6", default=None,
                   help="public IPv6 of this VPS to record in the bundle "
                        "(default: detect)")
    p.add_argument("--no-source-ip", dest="no_source_ip", action="store_true",
                   help="do not detect/record this VPS's public IP in the bundle")

    p = sp.add_parser("import", help="import a bundle into the standard layout")
    p.add_argument("bundle", nargs="?", default=None,
                   help="bundle .tar.gz file, OR a folder that contains bundles; "
                        "omit it to pick from the usual folders")
    p.add_argument("--rename", default=None, help="import under a different app name")
    p.add_argument("--service-root", dest="service_root", default=None,
                   help=f"default: {STD_SERVICE_ROOT}")
    p.add_argument("--data-root", dest="data_root", default=None,
                   help=f"default: {STD_DATA_ROOT}")
    p.add_argument("--start", action="store_true", help="run docker compose up -d after restoring")
    p.add_argument("--no-dns", dest="no_dns", action="store_true",
                   help="do not change Cloudflare DNS records during the import")
    p.add_argument("--dns-ipv4", dest="dns_ipv4", default=None,
                   help="public IPv4 of this (new) VPS (default: detect)")
    p.add_argument("--dns-ipv6", dest="dns_ipv6", default=None,
                   help="public IPv6 of this (new) VPS (default: detect)")
    dns_mode = p.add_mutually_exclusive_group()
    dns_mode.add_argument("--dns-direct", dest="dns_direct", action="store_true",
                          help="point the imported domains directly at this VPS "
                               "(A/AAAA records)")
    dns_mode.add_argument("--dns-target", dest="dns_target", default=None,
                          metavar="HOSTNAME",
                          help="CNAME the imported domains to this existing "
                               "hostname (it must resolve to this VPS)")
    dns_mode.add_argument("--dns-create-target", dest="dns_create_target",
                          default=None, metavar="HOSTNAME",
                          help="create HOSTNAME (A/AAAA to this VPS) and CNAME "
                               "the imported domains to it")

    for name in ("migrate-vol", "migrate-db"):
        p = sp.add_parser(name, help="move a named volume into a bind mount (verified, reversible)")
        p.add_argument("target", help="<app>/<container>")
        p.add_argument("--data-target", dest="data_target", default=None,
                       help=f"bind dir to copy into (default: {STD_DATA_ROOT}/<app>/<container>)")
        p.add_argument("--vol", default=None, help="only this volume (default: all of the container's)")
        p.add_argument("--verify", default="hash", choices=["hash", "size"],
                       help="hash: tree sha256 must match (default); size: file count+size")

    p = sp.add_parser("unmigrate", help="roll back a migrate-vol (restore compose, reuse volume)")
    p.add_argument("target", help="<app>/<container>")

    p = sp.add_parser("prune", help="delete volumes that migrate-vol replaced AND verified")
    p.add_argument("--force", action="store_true", help=f"ignore the {PRUNE_MIN_AGE_DAYS}d age gate")

    p = sp.add_parser("rename", help="rename a service/container (+ rewrite caddy upstreams)")
    p.add_argument("old"); p.add_argument("new")
    p.add_argument("--env", default=None)

    p = sp.add_parser("add-network", help=f"declare external {DEFAULT_NET} in compose (inspect first)")
    p.add_argument("app")
    p.add_argument("--reuse", default=None,
                   help="use an existing network name instead of creating caddy_net")
    p.add_argument("--create", action="store_true",
                   help="create caddy_net even if a same-looking network already exists")

    p = sp.add_parser("search", help="manual discovery of compose files and Caddyfiles")
    p.add_argument("roots", nargs="*")

    p = sp.add_parser("help", help="plain-language guide: what each command does")

    # Accept the global flags after the subcommand too (`list --json`, `fix -y`).
    # SUPPRESS keeps the parent value when the sub-flag is not given.
    for sub in sp.choices.values():
        for flag, kw in (("--json", {}), ("--verbose", {"aliases": ["-v"]}),
                         ("--no-color", {}), ("--dry-run", {}),
                         ("--debug", {}), ("--no-audit", {}),
                         ("--no-cache", {}),
                         ("--no-config", {}),
                         ("--yes", {"aliases": ["-y"]})):
            names = [flag] + kw.pop("aliases", [])
            try:
                sub.add_argument(*names, action="store_true", default=argparse.SUPPRESS,
                                 help=argparse.SUPPRESS)
            except argparse.ArgumentError:
                pass
        try:
            sub.add_argument("--config", default=argparse.SUPPRESS,
                             help=argparse.SUPPRESS)
            sub.add_argument("--data-root", dest="data_root_override",
                             default=argparse.SUPPRESS, help=argparse.SUPPRESS)
        except argparse.ArgumentError:
            pass

    return ap

def _empty_state(ctx: Dict[str, Any]):
    print("No docker compose projects found.")
    roots = ctx.get("services_roots") or []
    print(f"  scanned        : {', '.join(roots) or '(none — add --services-dir)'}")
    print(f"  compose on disk: {len(ctx.get('compose_files') or [])}")
    print(f"  docker networks: {', '.join(ctx.get('docker_nets') or []) or '(none)'}")
    print("  hints:")
    print("    docker compose ls --all")
    print(f"    {PROG} list --services-dir /path/to/apps")
    print(f"    {PROG} search /opt /srv /home")


def _host_issues_to_stderr(apps, ctx):
    for i in run_checks(apps, ctx):
        if i.app == "-":
            eprint(f"{i.sev.upper():4} {i.code}: {i.msg}")
            if i.hint:
                eprint(f"     → {i.hint}")


def _dispatch(args, apps, ctx) -> int:
    cmd = args.cmd
    if cmd == "help":
        print_help_guide()
        return 0
    if cmd == "list":
        if args.app:
            matched = [a for a in apps
                       if a.name == args.app or a.label == args.app]
            if not matched:
                return app_lookup_problem(apps, args.app, "list")
            apps = matched
        if not apps and not args.json:
            _empty_state(ctx)
            return 0
        if args.json:
            _host_issues_to_stderr(apps, ctx)
        render_list(apps, pick_view(args), args.verbose, ctx, args.json,
                    wide=getattr(args, "wide", False))
        return 0
    if cmd == "doctor":
        return cmd_doctor(args, ctx, apps)
    if cmd == "fix":
        return cmd_fix(args, ctx, apps)
    if cmd == "move":
        return cmd_move(args, ctx, apps)
    if cmd == "export":
        return cmd_export(args, ctx, apps)
    if cmd == "import":
        return cmd_import(args, ctx, apps)
    if cmd in ("migrate-vol", "migrate-db"):
        return cmd_migrate_vol(args, ctx, apps)
    if cmd == "unmigrate":
        return cmd_unmigrate(args, ctx, apps)
    if cmd == "prune":
        return cmd_prune(args, ctx, apps)
    if cmd == "rename":
        return cmd_rename(args, ctx, apps)
    if cmd == "add-network":
        return cmd_add_network(args, ctx, apps)
    print(f"{C.RED}no such command: {cmd}{C.R}")
    return 1


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    ap = build_parser()
    args = ap.parse_args()
    if args.no_color or not is_tty():
        C.off()
    cmd = args.cmd
    started = time.time()
    rc = 1
    try:
        cfg, cfg_problems = load_config(args.config,
                                        use_config=not args.no_config)
        if args.data_root_override:
            cfg["data_root"] = args.data_root_override
        if args.no_audit:
            cfg["audit_log"] = False
        if getattr(args, "no_cache", False):
            cfg["compose_cache"] = False
        apply_config(cfg)
        if cfg_problems:
            report_warning(
                "optional config could not be fully used — continuing",
                fields=[("path", CONFIG_PATH)],
                notes=cfg_problems,
                fixes=["fix the JSON file, or run with --no-config"])
        if cmd in ("search", "help"):
            rc = cmd_search(args, {}, []) if cmd == "search" else print_help_guide() or 0
        else:
            health = ensure_deps(cmd)
            apps, ctx = build_inventory(args.caddy_root,
                                        args.extra_services_dir)
            ctx["docker_health"] = health
            rc = _dispatch(args, apps, ctx)
    except ToolError as e:
        report_problem(e.title, fields=e.fields, cause=e.cause,
                       fixes=e.fixes, notes=e.notes)
        rc = e.exit_code
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        rc = 130
    except Exception as e:  # noqa: BLE001
        import traceback
        if getattr(args, "debug", False):
            traceback.print_exc()
        report_problem(
            "unexpected failure",
            fields=[("command", cmd),
                    ("error", f"{type(e).__name__}: {e}")],
            cause="an unhandled error; no further steps were attempted",
            fixes=["re-run with --debug to see the traceback",
                   f"{PROG} doctor   # is the environment healthy?"],
            notes=["check whether any file was partially written"])
        rc = 1
    finally:
        app_hint = getattr(args, "app", "") or ""
        if not app_hint:
            target = getattr(args, "target", "") or ""
            if "/" in target:
                app_hint = target.split("/", 1)[0]
        try:
            audit_write(cmd, sys.argv[1:], rc, started, app=app_hint,
                        summary=f"{cmd} {'ok' if rc == 0 else 'failed'}")
        except Exception:  # noqa: BLE001 - audit must never break a command
            pass
    return rc


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        sys.exit(130)
