#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""deploy-tools-tui.py — the optional Textual TUI for deploy-tools.

The CLI is the source of truth: this app imports the core for read-only data and
runs the same CLI (`deploy-tools.py <command>`) for every mutation. It never
re-implements migration/export logic and never adds `--yes` without a modal.

Install:  python3 -m pip install -r requirements-tui.txt
Run:      python3 deploy-tools-tui.py
"""
import argparse
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Callable, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
CORE_PATH = os.path.join(HERE, "deploy-tools.py")


def _can_prompt() -> bool:
    return (sys.stdin.isatty() and sys.stdout.isatty()
            and "--version" not in sys.argv)


def _load_core():
    global CORE_PATH
    path = CORE_PATH
    if not os.path.isfile(path):
        if _can_prompt():
            print(f"✘ deploy-tools.py not found next to this file: {path}")
            for _ in range(3):
                try:
                    entered = input("Path to deploy-tools.py "
                                    "(blank = quit): ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                if not entered:
                    break
                candidate = os.path.abspath(os.path.expanduser(entered))
                if os.path.isfile(candidate):
                    path = candidate
                    break
                print(f"  not a file: {candidate}")
        if not os.path.isfile(path):
            print(f"✘ deploy-tools.py not found next to this file: {path}",
                  file=sys.stderr)
            raise SystemExit(2)
    CORE_PATH = path
    spec = importlib.util.spec_from_file_location("deploy_tools_core", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["deploy_tools_core"] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    # The core uses PROG in copy-paste hints; when imported by the TUI,
    # sys.argv[0] is the TUI, so restore the CLI name.
    module.PROG = os.path.basename(path)
    return module


core = _load_core()

TEXTUAL_HELP = (
    "✘ the Textual UI framework is not available\n"
    "  needed : textual 8.2.x (Python >= 3.9)\n"
    "  fix    : python3 -m pip install -r requirements-tui.txt\n"
    "  or keep using the CLI: python3 deploy-tools.py --help"
)


def _offer_install(requirements: List[str], label: str) -> bool:
    """Ask before installing a missing dependency; restart if it works."""
    if (os.environ.get("DEPLOY_TOOLS_TUI_REEXEC")
            or not _can_prompt()):
        return False
    try:
        answer = input(f"{label} Install now with pip? [y/N]: ")
    except (EOFError, KeyboardInterrupt):
        return False
    if answer.strip().lower() not in ("y", "yes"):
        return False
    cmd = [sys.executable, "-m", "pip", "install", *requirements]
    print("  running: " + " ".join(cmd))
    if subprocess.call(cmd) != 0:
        print("  install failed; see the output above", file=sys.stderr)
        return False
    print("  installed; restarting the TUI ...")
    env = {**os.environ, "DEPLOY_TOOLS_TUI_REEXEC": "1"}
    os.environ.update(env)
    os.execv(sys.executable, [sys.executable, os.path.abspath(__file__),
                              *sys.argv[1:]])


try:
    import textual
    from rich.table import Table
    from rich.text import Text
    from textual import work
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.screen import ModalScreen
    from textual.widgets import (
        Button,
        Checkbox,
        DataTable,
        Footer,
        Header,
        Input,
        Label,
        RichLog,
        Select,
        Static,
        TabbedContent,
        TabPane,
    )
except ImportError:
    print(TEXTUAL_HELP, file=sys.stderr)
    _offer_install(["-r", os.path.join(HERE, "requirements-tui.txt")],
                   "The Textual UI framework is missing.")
    raise SystemExit(2)


def _textual_version() -> Tuple[int, int]:
    raw = getattr(textual, "__version__", "0.0")
    parts = re.findall(r"\d+", raw)
    try:
        return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0
    except (IndexError, ValueError):
        return (0, 0)


_TVER = _textual_version()
if _TVER < (8, 2) or _TVER >= (9, 0):
    print(
        f"✘ unsupported Textual version {getattr(textual, '__version__', '?')}\n"
        f"  needed : >=8.2,<9\n"
        f"  found  : {getattr(textual, '__version__', '?')}\n"
        f"  fix    : python3 -m pip install 'textual>=8.2,<9'",
        file=sys.stderr,
    )
    _offer_install(["textual>=8.2,<9"], "The Textual version is unsupported.")
    raise SystemExit(2)


# =============================================================================
# SMALL PURE HELPERS  (tested without Textual lifecycle)
# =============================================================================

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_OSC = re.compile(r"\x1b\][^\x07]*(?:\x07|\x1b\\)")


def safe_text(value: Any) -> str:
    """Terminal-safe text: no ANSI escapes / control chars from files."""
    text = "" if value is None else str(value)
    text = _OSC.sub("", text)
    text = _ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("?", text)


def short(value: Any, limit: int = 80) -> str:
    text = safe_text(value)
    return text if len(text) <= limit else text[: max(0, limit - 1)] + "…"


def duration_text(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    return f"{int(seconds // 60)}m{int(seconds % 60):02d}s"


def exception_card(exc: Exception) -> str:
    if isinstance(exc, core.ToolError):
        return core.problem_text(exc.title, exc.fields, exc.cause,
                                 exc.fixes, exc.notes)
    return core.problem_text(
        "unexpected failure",
        fields=[("error", f"{type(exc).__name__}: {exc}")],
        cause="the app caught it so the TUI stays usable",
        fixes=["re-run the CLI with --debug for a traceback",
               "press r to retry the refresh"])


@dataclass
class Snapshot:
    apps: List[Any] = field(default_factory=list)
    ctx: Dict[str, Any] = field(default_factory=dict)
    issues: List[Any] = field(default_factory=list)
    volumes: List[Dict[str, Any]] = field(default_factory=list)
    loaded_at: float = 0.0

    # Derived once per snapshot. Rebuilding these on every row/filter/refresh
    # used to make 800 apps x 40k issues take ~3s in _populate_apps.
    issue_by_app: Dict[str, List[Any]] = field(default_factory=dict, repr=False)
    issue_counts: Dict[str, Tuple[int, int]] = field(default_factory=dict,
                                                     repr=False)
    host_issues: List[Any] = field(default_factory=list, repr=False)
    problem_apps: set = field(default_factory=set, repr=False)
    volumes_by_app: Dict[str, List[Dict[str, Any]]] = field(
        default_factory=dict, repr=False)
    domains_by_app: Dict[str, List[Tuple[Any, ...]]] = field(
        default_factory=dict, repr=False)
    all_domains: List[Tuple[Any, ...]] = field(default_factory=list,
                                               repr=False)
    search_blob: Dict[str, str] = field(default_factory=dict, repr=False)
    total_err: int = 0
    total_warn: int = 0

    def __post_init__(self) -> None:
        self.reindex()

    def reindex(self) -> None:
        """Build O(1) lookup tables once (no per-row scans in the UI loop)."""
        by_app: Dict[str, List[Any]] = {}
        for issue in self.issues:
            app = str(getattr(issue, "app", "") or "")
            by_app.setdefault(app, []).append(issue)
        counts: Dict[str, Tuple[int, int]] = {}
        total_err = total_warn = 0
        for app, items in by_app.items():
            err = warn = 0
            for issue in items:
                sev = getattr(issue, "sev", "")
                if sev == "err":
                    err += 1
                elif sev == "warn":
                    warn += 1
            counts[app] = (err, warn)
            total_err += err
            total_warn += warn
        self.issue_by_app = by_app
        self.issue_counts = counts
        self.host_issues = by_app.get("-", [])
        self.problem_apps = {app for app, (e, w) in counts.items() if e or w}
        self.total_err = total_err
        self.total_warn = total_warn

        vol_by_app: Dict[str, List[Dict[str, Any]]] = {}
        for row in self.volumes:
            vol_by_app.setdefault(str(row.get("app") or ""), []).append(row)
        self.volumes_by_app = vol_by_app

        domains_by_app: Dict[str, List[Tuple[Any, ...]]] = {}
        all_domains: List[Tuple[Any, ...]] = []
        for app in self.apps:
            rows: List[Tuple[Any, ...]] = []
            for ci in app.containers:
                for domain in ci.domains:
                    rows.append((domain, ci.name, ci.state,
                                 core.DEFAULT_NET in ci.networks,
                                 f"{ci.name}/{domain}"))
            for domain in app.domains:
                if not any(ci.domains and domain in ci.domains
                           for ci in app.containers):
                    rows.append((domain, "(no container)", app.state, None,
                                 f"{app.name}/{domain}"))
            domains_by_app[app.name] = rows
            all_domains.extend(rows)
        self.domains_by_app = domains_by_app
        self.all_domains = all_domains

        blobs: Dict[str, str] = {}
        for app in self.apps:
            parts = [app.name or "", str(getattr(app, "label", "") or ""),
                     app.state or "", app.service_root or ""]
            parts.extend(str(d) for d in (app.domains or []))
            blobs[app.name] = " ".join(parts).lower()
        self.search_blob = blobs


SNAPSHOT_CACHE_VERSION = 1
SNAPSHOT_CACHE_NAME = "tui-snapshot.json"
SNAPSHOT_CACHE_MAX_BYTES = 64 * 1024 * 1024


def _cache_git(git: Any) -> Any:
    """Keep the cache free of credentials embedded in git remote URLs."""
    if not isinstance(git, dict):
        return git
    out = dict(git)
    if out.get("remote"):
        out["remote"] = core.display_url(str(out["remote"]))
    remotes = out.get("remotes")
    if isinstance(remotes, dict):
        out["remotes"] = {k: core.display_url(str(v))
                          for k, v in remotes.items()}
    return out


def _snapshot_cache_payload(snapshot: Snapshot, scope: Dict[str, Any]
                            ) -> Dict[str, Any]:
    apps = []
    for app in snapshot.apps:
        data = asdict(app)
        if data.get("git"):
            data["git"] = _cache_git(data["git"])
        apps.append(data)
    ctx = snapshot.ctx
    network_infos = []
    for net in ctx.get("network_infos") or []:
        if hasattr(net, "__dataclass_fields__"):
            network_infos.append(asdict(net))
        elif isinstance(net, dict):
            network_infos.append(dict(net))
    return {
        "version": SNAPSHOT_CACHE_VERSION,
        "scope": scope,
        "saved_at": time.time(),
        "loaded_at": snapshot.loaded_at,
        "apps": apps,
        "issues": [asdict(issue) for issue in snapshot.issues],
        "volumes": snapshot.volumes,
        "ctx": {
            "services_roots": list(ctx.get("services_roots") or []),
            "compose_files": list(ctx.get("compose_files") or []),
            "caddy_root": ctx.get("caddy_root"),
            "caddyfile": ctx.get("caddyfile"),
            "caddy_searched": list(ctx.get("caddy_searched") or []),
            "caddy_container": ctx.get("caddy_container"),
            "caddy_state": ctx.get("caddy_state"),
            "caddy_mounts": list(ctx.get("caddy_mounts") or []),
            "caddy_nets": list(ctx.get("caddy_nets") or []),
            "docker_nets": list(ctx.get("docker_nets") or []),
            "daemon_log": ctx.get("daemon_log") or {},
            "docker_health": ctx.get("docker_health") or {},
            "network_infos": network_infos,
        },
    }


def _snapshot_from_cache(raw: Any) -> Optional[Snapshot]:
    if not isinstance(raw, dict):
        return None
    app_fields = {f.name for f in fields(core.AppInfo)}
    ctr_fields = {f.name for f in fields(core.ContainerInfo)}
    issue_fields = {f.name for f in fields(core.Issue)}
    apps = []
    for app_raw in raw.get("apps") or []:
        if not isinstance(app_raw, dict):
            continue
        data = {k: v for k, v in app_raw.items() if k in app_fields}
        containers = []
        for ctr_raw in data.get("containers") or []:
            if not isinstance(ctr_raw, dict):
                continue
            ctr = {k: v for k, v in ctr_raw.items() if k in ctr_fields}
            for key in ("bind_mounts", "named_volumes"):
                ctr[key] = [tuple(x) for x in ctr.get(key) or []]
            containers.append(core.ContainerInfo(**ctr))
        data["containers"] = containers
        apps.append(core.AppInfo(**data))
    issues = []
    for issue_raw in raw.get("issues") or []:
        if isinstance(issue_raw, dict):
            issues.append(core.Issue(**{k: v for k, v in issue_raw.items()
                                        if k in issue_fields}))
    ctx = dict(raw.get("ctx") or {})
    ctx["network_infos"] = [
        core.NetworkInfo(**n) for n in ctx.get("network_infos") or []
        if isinstance(n, dict)]
    return Snapshot(apps=apps, issues=issues,
                    volumes=list(raw.get("volumes") or []), ctx=ctx,
                    loaded_at=float(raw.get("loaded_at") or 0.0))


def read_snapshot_cache(path: str, scope: Dict[str, Any]) -> Optional[Snapshot]:
    try:
        if os.path.getsize(path) > SNAPSHOT_CACHE_MAX_BYTES:
            return None
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != SNAPSHOT_CACHE_VERSION:
        return None
    if data.get("scope") != scope:
        return None
    try:
        return _snapshot_from_cache(data)
    except (KeyError, TypeError, ValueError):
        return None


def write_snapshot_cache(path: str, snapshot: Snapshot,
                         scope: Dict[str, Any]) -> bool:
    tmp = ""
    try:
        payload = _snapshot_cache_payload(snapshot, scope)
        text = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
        if len(text.encode("utf-8")) > SNAPSHOT_CACHE_MAX_BYTES:
            return False
        folder = os.path.dirname(path) or "."
        os.makedirs(folder, mode=0o700, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


@dataclass
class CliResult:
    argv: List[str]
    rc: int
    canceled: bool = False
    timed_out: bool = False


def _volume_rows(apps: List[Any],
                 sizes: Optional[Dict[str, int]] = None) -> List[Dict[str, Any]]:
    """Volume/readiness rows. Sizes are filled later in a background worker.

    Computing `docker system df -v` / per-volume `du` on the refresh path is
    what made opening the TUI (and every refresh) slow on hosts with many
    volumes, so the snapshot starts with `size = -1` ("?") and the UI fills the
    numbers in afterwards without blocking input.
    """
    rows: List[Dict[str, Any]] = []
    sizes = sizes or {}
    seen: Dict[str, List[str]] = {}
    for app in apps:
        for ci in app.containers:
            for vol, _target in ci.named_volumes:
                seen.setdefault(vol, []).append(f"{app.name}/{ci.name}")
    free = core.free_space(core.STD_DATA_ROOT)
    for app in apps:
        for ci in app.containers:
            for vol, target in ci.named_volumes:
                size = sizes.get(vol, -1)
                suggested = os.path.join(core.STD_DATA_ROOT, app.name, ci.name)
                blockers: List[str] = []
                if len(seen.get(vol, [])) > 1:
                    blockers.append("SHARED")
                if os.path.isdir(suggested) and os.listdir(suggested):
                    blockers.append("TARGET_NOT_EMPTY")
                if free and 0 < size and free < size * 1.15:
                    blockers.append("LOW_DISK")
                rows.append({
                    "app": app.name, "container": ci.name, "volume": vol,
                    "target": target, "suggested": suggested, "size": size,
                    "engine": ci.db_engine or "", "used_by": seen.get(vol, []),
                    "blockers": blockers, "ready": not blockers,
                })
    return rows


def default_loader(caddy_root: Optional[str], extra_roots: List[str],
                   include_git: bool = True) -> Snapshot:
    """Read-only truth from the core; raises core.ToolError with a card."""
    health = core.docker_health()
    if not health.get("ok"):
        raise health.get("problem") or core.ToolError(
            "cannot reach the Docker daemon", fixes=["docker info"])
    if health.get("compose_problem"):
        raise health["compose_problem"]
    core.COMPOSE_VERSION = health.get("compose") or ""
    apps, ctx = core.build_inventory(caddy_root, extra_roots)
    ctx["docker_health"] = health
    if include_git and apps:
        # Local .git reads are independent; do them in parallel but keep the
        # result order stable (zip follows the input list).
        with ThreadPoolExecutor(max_workers=min(8, len(apps))) as ex:
            for app, info in zip(
                    apps,
                    ex.map(lambda a: core.git_info(a.service_root,
                                                   include_status=False), apps)):
                app.git = info
    issues = core.run_checks(apps, ctx)
    return Snapshot(apps=apps, ctx=ctx, issues=issues,
                    volumes=_volume_rows(apps), loaded_at=time.time())


# ---- command builders (pure; every mutation is preview-first) ---------------

def _apply_flag(apply: bool) -> str:
    return "--yes" if apply else "--dry-run"


def build_doctor_cmd(app: Optional[str], check_git: bool = False) -> List[str]:
    argv = ["doctor"]
    if app:
        argv += ["--app", app]
    if check_git:
        argv += ["--check-git"]
    return argv


def build_add_network_cmd(app: str, mode: str, network: str,
                          apply: bool) -> List[str]:
    argv = ["add-network", app]
    if mode == "reuse":
        if not network:
            raise ValueError("reuse mode needs an existing network name")
        argv += ["--reuse", network]
    elif mode == "create":
        argv += ["--create"]
    argv.append(_apply_flag(apply))
    return argv


def build_migrate_cmd(app: str, container: str, volume: str, target: str,
                      verify: str, apply: bool) -> List[str]:
    argv = ["migrate-vol", f"{app}/{container}", "--vol", volume,
            "--verify", verify or "hash"]
    if target:
        argv += ["--data-target", target]
    argv.append(_apply_flag(apply))
    return argv


def build_export_cmd(app: str, out_dir: str, verify: str, stop: bool,
                     no_env: bool, with_git: bool, apply: bool) -> List[str]:
    argv = ["export", app, "-o", out_dir, "--verify", verify or "hash"]
    if stop:
        argv.append("--stop")
    if no_env:
        argv.append("--no-env")
    if with_git:
        argv.append("--with-git")
    argv.append(_apply_flag(apply))
    return argv


def build_import_cmd(bundle: str, rename: Optional[str], start: bool,
                     apply: bool, dns: bool = True) -> List[str]:
    argv = ["import", bundle]
    if rename:
        argv += ["--rename", rename]
    if start:
        argv.append("--start")
    if not dns:
        argv.append("--no-dns")
    argv.append(_apply_flag(apply))
    return argv


def build_fix_cmd(app: Optional[str], apply: bool) -> List[str]:
    argv = ["fix", "--fix-all"]
    if app:
        argv += ["--app", app]
    argv.append(_apply_flag(apply))
    return argv


def build_palette_cmd(sub: str, extra: str, dry: bool,
                      apply: bool = False) -> List[str]:
    tokens = shlex.split(extra or "")
    tokens = [t for t in tokens if t not in ("--yes", "-y")]
    if dry or not apply:
        tokens = [t for t in tokens if t != "--dry-run"] + ["--dry-run"]
    else:
        tokens = [t for t in tokens if t != "--dry-run"] + ["--yes"]
    return [sub, *tokens]


# =============================================================================
# CLI RUNNER
# =============================================================================

class CliRunner:
    """Run the core CLI, streaming lines; never uses a shell."""

    def __init__(self, global_args: Optional[List[str]] = None,
                 timeout: Optional[int] = None):
        self.global_args = list(global_args or [])
        self.timeout = timeout
        self._proc: Optional[subprocess.Popen] = None
        self._cancel = threading.Event()
        self._timed_out = False
        self._lock = threading.Lock()

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None

    def cancel(self) -> None:
        self._cancel.set()
        self._kill()

    def _kill(self) -> None:
        with self._lock:
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass

    def _timeout(self) -> None:
        self._timed_out = True
        self._kill()

    def run(self, argv: List[str],
            on_line: Optional[Callable[[str], None]] = None) -> CliResult:
        self._cancel.clear()
        self._timed_out = False
        cmd = [sys.executable, CORE_PATH, *self.global_args, *argv, "--no-color"]
        env = {**os.environ, "PYTHONUNBUFFERED": "1"}
        timer: Optional[threading.Timer] = None
        try:
            proc = subprocess.Popen(
                cmd, cwd=os.getcwd(), env=env,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", bufsize=1,
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            if on_line:
                on_line(exception_card(exc))
            return CliResult(argv=argv, rc=127)
        with self._lock:
            self._proc = proc
        timeout = self.timeout or int(getattr(core, "COMMAND_TIMEOUT", 900))
        timer = threading.Timer(timeout, self._timeout)
        timer.daemon = True
        timer.start()
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    if self._cancel.is_set():
                        break
                    if on_line:
                        on_line(line.rstrip("\n"))
            rc = proc.wait()
        finally:
            if timer:
                timer.cancel()
            with self._lock:
                self._proc = None
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass
        return CliResult(argv=argv, rc=rc,
                         canceled=self._cancel.is_set(),
                         timed_out=self._timed_out)

# =============================================================================
# MODAL SCREENS
# =============================================================================

MODAL_CSS = """
ModalScreen {
    align: center middle;
    background: $background 60%;
}
#dialog {
    width: 76;
    max-width: 94%;
    height: auto;
    max-height: 92%;
    border: thick $primary;
    background: $surface;
    padding: 1 2;
}
#dialog.with-scroll { height: 90%; }
#dialog .scroll-body { height: 1fr; border: none; }
#dialog .title { text-style: bold; color: $text; }
#dialog .muted { color: $text-muted; }
#dialog .danger { color: $error; }
#dialog Input { margin: 0 0 1 0; }
#dialog Select { margin: 0 0 1 0; }
#dialog Checkbox { margin: 0 0 1 0; }
#dialog .buttons { height: auto; align-horizontal: right; }
#dialog Button { margin-left: 2; min-width: 12; }
#dialog .body { margin: 1 0; }
"""


class FocusModal(ModalScreen):
    """Modal base: deferred focus, click-outside close, and no key traps.

    Subclasses define their own escape binding. The App also has a last-resort
    escape handler and restores focus after every modal closes, so a dialog can
    never leave the UI without keyboard focus.
    """

    FOCUS_ID = ""

    def on_mount(self) -> None:
        if self.FOCUS_ID:
            self.call_after_refresh(self._focus_default)

    def _focus_default(self) -> None:
        # The screen may already be dismissed (fast Esc / fast click).
        if not getattr(self, "is_mounted", False):
            return
        try:
            widget = self.query_one(self.FOCUS_ID) if self.FOCUS_ID else None
            if widget is not None and widget.is_mounted:
                widget.focus()
        except Exception:  # noqa: BLE001 - focus is a convenience, never fatal
            pass

    def on_click(self, event: Any) -> None:
        """Clicking the dimmed area outside the dialog closes it (cancel)."""
        try:
            if getattr(event, "widget", None) is self:
                event.stop()
                self.dismiss(None)
        except Exception:  # noqa: BLE001
            pass

    def action_cancel(self) -> None:
        """Default: close a modal that does not carry a result."""
        self.dismiss(None)

    def _cancel_clicked(self, event: Button.Pressed) -> bool:
        if event.button.id == "cancel":
            self.dismiss(None)
            return True
        return False


class ConfirmScreen(FocusModal):
    """One explicit default; Enter never applies a dangerous action."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text(self.title_text), classes="title", markup=False)
            yield Static(Text(self.body_text), classes="body", markup=False)
            if self.require_text:
                yield Input(placeholder=f"type {self.require_text!r} to confirm",
                            id="confirm-text")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Confirm", id="ok",
                             variant="error" if self.danger else "primary")

    def __init__(self, title: str, body: str, default: bool = False,
                 danger: bool = False, require_text: Optional[str] = None):
        super().__init__()
        self.title_text = title
        self.body_text = body
        self.default = default
        self.danger = danger
        self.require_text = require_text
        self.FOCUS_ID = ("#confirm-text" if require_text else
                         "#ok" if default else "#cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ok":
            if self.require_text:
                got = self.query_one("#confirm-text", Input).value.strip()
                if got != self.require_text:
                    self.app.notify(f"type {self.require_text!r} exactly",
                                    severity="error")
                    return
            self.dismiss(True)
        else:
            self.dismiss(False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.require_text and event.input.id == "confirm-text":
            got = event.value.strip()
            if got == self.require_text:
                self.dismiss(True)
            else:
                self.app.notify(f"type {self.require_text!r} exactly",
                                severity="error")

    def action_cancel(self) -> None:
        self.dismiss(False)


class RecoveryScreen(FocusModal):
    """Ask the user what to do when something cannot be found.

    Never silently quits and never calls an unavailable thing "broken": the
    problem text is shown and the user chooses Retry, locate a path, open
    Settings, continue, or quit.
    """

    BINDINGS = [Binding("escape", "cancel", "Continue")]

    def __init__(self, title: str, body: str,
                 choices: List[Tuple[str, str, str]],
                 default: Optional[str] = None,
                 path_label: Optional[str] = None,
                 path_placeholder: str = "", path_value: str = ""):
        super().__init__()
        self.title_text = title
        self.body_text = body
        self.choices = list(choices or [("continue", "Continue", "default")])
        self.path_label = path_label
        self.path_placeholder = path_placeholder
        self.path_value = path_value
        if path_label:
            self.FOCUS_ID = "#recovery-path"
        else:
            self.FOCUS_ID = "#" + (default or self.choices[0][0])

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="with-scroll"):
            yield Static(Text(self.title_text), classes="title", markup=False)
            with VerticalScroll(classes="scroll-body"):
                yield Static(Text(self.body_text), classes="body",
                             markup=False)
                if self.path_label:
                    yield Label(self.path_label)
                    yield Input(value=self.path_value,
                                placeholder=self.path_placeholder,
                                id="recovery-path")
            with Horizontal(classes="buttons"):
                for choice_id, label, variant in self.choices:
                    yield Button(label, id=choice_id,
                                 variant=variant if variant else "default")

    def _result(self, choice: str) -> Dict[str, Any]:
        value = ""
        try:
            value = self.query_one("#recovery-path", Input).value.strip()
        except Exception:  # noqa: BLE001
            pass
        return {"choice": choice, "path": value}

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(self._result(event.button.id or "continue"))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if self.path_label and event.input.id == "recovery-path":
            choice = "locate"
            if not any(cid == "locate" for cid, _label, _v in self.choices):
                choice = self.choices[0][0]
            self.dismiss(self._result(choice))

    def action_cancel(self) -> None:
        self.dismiss({"choice": "continue", "path": ""})


class AddNetworkScreen(FocusModal):
    FOCUS_ID = "#dry"
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, app_name: str, status: str, available: List[str],
                 nearest: Optional[str], caddy_nets: List[str]):
        super().__init__()
        self.app_name = app_name
        self.status = status
        self.available = available
        self.nearest = nearest
        self.caddy_nets = caddy_nets

    def compose(self) -> ComposeResult:
        nets = [n for n in self.available if n not in core.BUILTIN_NETS]
        if self.status == "exists":
            modes = [("Check / attach now", "auto")]
            default_mode = "auto"
        else:
            modes = [("Reuse existing network", "reuse"),
                     ("Create caddy_net", "create")]
            default_mode = "reuse" if self.nearest else "create"
        options = [(n, n) for n in nets]
        with Vertical(id="dialog"):
            yield Static(Text(f"Add network — {self.app_name}"),
                         classes="title", markup=False)
            if self.status == "exists":
                checked = f"cached check: exists ({core.DEFAULT_NET})"
            else:
                checked = (f"cached check: {self.status}; creating is never "
                           f"automatic")
            yield Static(Text(checked), classes="muted", markup=False)
            yield Static(Text("Available: "
                              + (", ".join(self.available[:10]) or "(none)")),
                         classes="muted", markup=False)
            if self.nearest:
                yield Static(Text(f"Looks like the caddy network: {self.nearest}"),
                             classes="muted", markup=False)
            yield Label("Mode")
            yield Select(modes, id="mode", value=default_mode)
            yield Label("Existing network")
            yield Select(options, id="network",
                         value=self.nearest or (nets[0] if nets else Select.NULL),
                         disabled=(default_mode != "reuse"))
            with Horizontal(classes="buttons"):
                yield Button("Dry run", id="dry", variant="primary")
                yield Button("Apply", id="apply")
                yield Button("Cancel", id="cancel")

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "mode":
            net = self.query_one("#network", Select)
            net.disabled = (event.value != "reuse")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self._cancel_clicked(event):
            return
        mode = self.query_one("#mode", Select).value
        network = self.query_one("#network", Select).value
        if mode == "reuse" and not isinstance(network, str):
            self.app.notify("choose an existing network to reuse",
                            severity="error")
            return
        self.dismiss({
            "mode": str(mode),
            "network": network if isinstance(network, str) else "",
            "apply": event.button.id == "apply",
        })



class MigrateScreen(FocusModal):
    FOCUS_ID = "#dry"
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, app: Any, volumes: List[Tuple[str, str, str]],
                 default_target: str):
        super().__init__()
        self.app_obj = app
        self.volumes = volumes
        self.default_target = default_target

    def compose(self) -> ComposeResult:
        options = [(label, key) for key, label, _t in self.volumes]
        with Vertical(id="dialog"):
            yield Static(Text(f"Migrate volume — {self.app_obj.name}"),
                         classes="title", markup=False)
            yield Static(Text("Preview first. The old volume is never deleted."),
                         classes="muted", markup=False)
            yield Label("Volume")
            yield Select(options, id="volume", value=options[0][1])
            yield Label("Target bind directory")
            yield Input(value=self.default_target, id="target")
            yield Label("Verification")
            yield Select([("sha256 tree (default)", "hash"),
                          ("size + file count", "size")],
                         id="verify", value="hash")
            with Horizontal(classes="buttons"):
                yield Button("Dry run", id="dry", variant="primary")
                yield Button("Apply", id="apply")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self._cancel_clicked(event):
            return
        value = self.query_one("#volume", Select).value
        if not isinstance(value, str) or "|" not in value:
            self.app.notify("choose a volume", severity="error")
            return
        container, volume = value.split("|", 1)
        target = self.query_one("#target", Input).value.strip()
        verify = self.query_one("#verify", Select).value
        self.dismiss({
            "container": container, "volume": volume,
            "target": target, "verify": str(verify),
            "apply": event.button.id == "apply",
        })



class ExportScreen(FocusModal):
    FOCUS_ID = "#dry"
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, app_name: str, out_dir: str):
        super().__init__()
        self.app_name = app_name
        self.out_dir = out_dir

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text(f"Export — {self.app_name}"), classes="title",
                         markup=False)
            yield Static(Text("Preview first; the source is not stopped unless chosen."),
                         classes="muted", markup=False)
            yield Label("Output directory")
            yield Input(value=self.out_dir, id="out")
            yield Label("Verification")
            yield Select([("sha256 tree (default)", "hash"),
                          ("size + file count", "size"),
                          ("none (fast, unsafe)", "none")],
                         id="verify", value="hash")
            yield Checkbox("stop the app for a frozen snapshot", id="stop")
            yield Checkbox("leave .env out of the bundle", id="no-env")
            yield Checkbox("include .git/ (may contain a token in .git/config)",
                           id="with-git")
            with Horizontal(classes="buttons"):
                yield Button("Dry run", id="dry", variant="primary")
                yield Button("Apply", id="apply")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self._cancel_clicked(event):
            return
        out = self.query_one("#out", Input).value.strip()
        if not out:
            self.app.notify("choose an output directory", severity="error")
            return
        verify = self.query_one("#verify", Select).value
        self.dismiss({
            "out": out, "verify": str(verify),
            "stop": self.query_one("#stop", Checkbox).value,
            "no_env": self.query_one("#no-env", Checkbox).value,
            "with_git": self.query_one("#with-git", Checkbox).value,
            "apply": event.button.id == "apply",
        })



class ImportScreen(FocusModal):
    FOCUS_ID = "#bundle"
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, bundles: Optional[List[Dict[str, Any]]] = None,
                 scanning: bool = False):
        super().__init__()
        self.bundles = list(bundles or [])
        self.scanning = scanning
        self._info_seq = 0
        self._info_path = ""

    def _options(self) -> List[Tuple[str, str]]:
        opts: List[Tuple[str, str]] = []
        for b in self.bundles[:50]:
            app = f"{b['app']} · " if b.get("app") else ""
            when = time.strftime("%Y-%m-%d %H:%M",
                                 time.localtime(b.get("mtime", time.time())))
            opts.append((f"{app}{b['name']} · {core.human_size(b.get('size', 0))} · {when}",
                         b["path"]))
        if not opts:
            if self.scanning:
                opts.append(("(scanning the usual folders…)", ""))
            else:
                opts.append(("(no bundles found — type a path below)", ""))
        return opts

    def _describe(self, path: str) -> str:
        if self.scanning and not path:
            return "Looking for bundles in /opt/docker/backup, ~/bundles, ~/backup and the current folder…"
        if not path:
            return ("Pick a bundle above, or type the full path to a .tar.gz "
                    "exported by this tool.")
        if not os.path.isfile(path):
            return f"That path is not a file: {path}"
        try:
            manifest, problems, _legacy = core.read_bundle_manifest(path)
        except Exception:  # noqa: BLE001
            manifest, problems = None, ["cannot read the bundle"]
        if not manifest:
            return ("This file does not look like a bundle: "
                    + (problems[0] if problems else "unreadable"))
        containers = manifest.get("containers") or []
        return (f"Bundle app: {manifest.get('app') or '?'} · "
                f"{len(containers)} container(s) · "
                f"verify {manifest.get('verify') or 'hash'} · "
                f"{core.human_size(os.path.getsize(path))}")

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text("Import a bundle"), classes="title",
                         markup=False)
            yield Static(Text(
                "I look in /opt/docker/backup, ~/bundles, ~/backup and the "
                "current folder. Preview first; Apply asks you to type the app "
                "name again."), classes="muted", markup=False)
            yield Label("Found bundles (newest first)")
            yield Select(self._options(), id="bundle-select")
            yield Label("or type the bundle path")
            yield Input(placeholder="/opt/docker/backup/bundle-shop-….tar.gz",
                        id="bundle")
            yield Static(Text(""), id="bundle-info", classes="muted",
                         markup=False)
            yield Label("Import under a new name (optional)")
            yield Input(placeholder="leave empty to keep the bundle name",
                        id="rename")
            yield Checkbox("start with docker compose up -d after import",
                           id="start")
            yield Checkbox("update Cloudflare DNS for the imported domains "
                           "(if a token is configured)", value=True, id="dns")
            with Horizontal(classes="buttons"):
                yield Button("Preview", id="dry", variant="primary")
                yield Button("Apply", id="apply")
                yield Button("Cancel", id="cancel")

    def _info_text(self, text: str) -> None:
        try:
            self.query_one("#bundle-info", Static).update(
                Text(text, markup=False))
        except Exception:  # noqa: BLE001
            pass

    def set_info(self, path: str, seq: int, text: str) -> None:
        """Worker result; ignored when the dialog moved on to another path."""
        if not getattr(self, "is_mounted", False):
            return
        if seq != self._info_seq or path != self._info_path:
            return
        self._info_text(text)

    def request_info(self, path: str) -> None:
        """Show the picker immediately; read the manifest off the UI thread.

        A multi-GB bundle stores its manifest after the payload in v1 exports;
        reading it used to freeze the dialog for ~15s. The placeholder is
        painted first and the worker fills in the summary when it has it.
        """
        self._info_seq += 1
        self._info_path = path
        seq = self._info_seq
        if not path:
            self._info_text(self._describe(path))
            return
        if not os.path.isfile(path):
            self._info_text(f"That path is not a file: {path}")
            return
        self._info_text("Reading the bundle manifest… the list is ready; "
                        "this can take a moment for a big bundle.")
        worker = getattr(self.app, "describe_bundle", None)
        if worker is None:
            self._info_text(self._describe(path))
            return
        worker(self, path, seq)

    def set_bundles(self, bundles: List[Dict[str, Any]]) -> None:
        """Called from the discovery worker; safe before/after mount."""
        self.bundles = list(bundles or [])
        self.scanning = False
        self._render_bundles()

    def _render_bundles(self) -> None:
        try:
            select = self.query_one("#bundle-select", Select)
        except Exception:  # noqa: BLE001 - not mounted yet; on_mount retries
            return
        try:
            select.set_options(self._options())
        except Exception:  # noqa: BLE001
            pass
        first = self.bundles[0]["path"] if len(self.bundles) == 1 else ""
        if first:
            try:
                self.query_one("#bundle", Input).value = first
            except Exception:  # noqa: BLE001
                pass
        self.request_info(first)
        if not self.bundles:
            try:
                self.app.notify("no bundles found in the usual folders",
                               severity="warning")
            except Exception:  # noqa: BLE001
                pass

    def on_select_changed(self, event: Any) -> None:
        value = getattr(event, "value", "") or ""
        if not value:
            return
        try:
            self.query_one("#bundle", Input).value = str(value)
        except Exception:  # noqa: BLE001
            pass
        self.request_info(str(value))

    def on_mount(self) -> None:
        super().on_mount()
        if self.scanning:
            self.request_info("")
            return
        self._render_bundles()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self._cancel_clicked(event):
            return
        typed = self.query_one("#bundle", Input).value.strip()
        selected = self.query_one("#bundle-select", Select).value
        bundle = typed or (str(selected) if selected else "")
        if not bundle:
            self.app.notify("pick a bundle in the list, or type its path",
                            severity="error")
            return
        bundle = os.path.expanduser(bundle)
        if not os.path.isfile(bundle):
            self.request_info(bundle)
            self.app.notify("that bundle file does not exist", severity="error")
            return
        self.dismiss({
            "bundle": os.path.abspath(bundle),
            "rename": self.query_one("#rename", Input).value.strip() or None,
            "start": self.query_one("#start", Checkbox).value,
            "dns": self.query_one("#dns", Checkbox).value,
            "apply": event.button.id == "apply",
        })



class FixScreen(FocusModal):
    FOCUS_ID = "#dry"
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, app_name: Optional[str], items: List[Dict[str, Any]]):
        super().__init__()
        self.app_name = app_name
        self.items = items

    def compose(self) -> ComposeResult:
        lines: List[str] = []
        for i in self.items[:12]:
            lines.append(f"• {i.get('title') or i['kind']}")
            desc = (i.get("description") or "").strip()
            if desc:
                lines.append(f"   {desc.splitlines()[0]}")
            for b in i.get("blockers") or []:
                lines.append(f"   ! {b['kind']} at {b['dst']}")
        if len(self.items) > 12:
            lines.append(f"… and {len(self.items) - 12} more items")
        with Vertical(id="dialog"):
            yield Static(Text("Repair — guided, fail-soft, preview first"),
                         classes="title", markup=False)
            yield Static(Text("\n".join(lines) or "nothing to fix"),
                         classes="body", markup=False)
            yield Static(Text("Dry run only reads and prints the plan. Apply can "
                              "move files/data and asks for confirmation; blockers "
                              "make it stop safely instead of guessing."),
                         classes="muted", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Dry run", id="dry", variant="primary")
                yield Button("Apply", id="apply", variant="error")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self._cancel_clicked(event):
            return
        self.dismiss({"apply": event.button.id == "apply"})



class SettingsScreen(FocusModal):
    FOCUS_ID = "#cancel"
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, config: Dict[str, Any], path: str):
        super().__init__()
        self.config = dict(config or {})
        self.path = path

    def compose(self) -> ComposeResult:
        cfg = {**core.CONFIG_DEFAULTS, **self.config}
        roots = ", ".join(cfg.get("services_dirs") or [])
        with VerticalScroll(id="dialog"):
            yield Static(Text("Settings"), classes="title", markup=False)
            yield Static(Text(f"Config: {self.path}"), classes="muted",
                         markup=False)
            yield Label("Caddy root (empty = auto-detect)")
            yield Input(value=cfg.get("caddy_root") or "", id="caddy-root")
            yield Label("Extra service roots (comma separated)")
            yield Input(value=roots, id="service-roots")
            yield Label("Data root")
            yield Input(value=cfg.get("data_root") or core.STD_DATA_ROOT,
                        id="data-root")
            yield Label("Command timeout (seconds)")
            yield Input(value=str(cfg.get("command_timeout", 900)),
                        id="timeout", type="integer")
            yield Label("Log lines kept")
            yield Input(value=str(cfg.get("log_lines", 5000)),
                        id="log-lines", type="integer")
            yield Label("Log pane height (percent of screen)")
            yield Input(value=str(cfg.get("log_height", 50)),
                        id="log-height", type="integer")
            yield Label("Extra bundle folders (comma separated)")
            yield Input(value=", ".join(cfg.get("bundle_dirs") or []),
                        id="bundle-dirs")
            yield Checkbox("cache `docker compose config` (much faster refreshes)",
                           value=bool(cfg.get("compose_cache", True)),
                           id="compose-cache")
            yield Label("Theme")
            yield Select([("Dark", "textual-dark"), ("Light", "textual-light")],
                         id="theme",
                         value=cfg.get("theme") if cfg.get("theme") in
                         ("textual-dark", "textual-light") else "textual-dark")
            yield Checkbox("preview (dry-run) is the default",
                           value=bool(cfg.get("dry_run_default", True)),
                           id="dry-default")
            yield Checkbox("write the operation audit log",
                           value=bool(cfg.get("audit_log", True)), id="audit")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Reset", id="reset")
                yield Button("Save", id="save", variant="primary")

    def _collect(self) -> Optional[Dict[str, Any]]:
        try:
            timeout = int(self.query_one("#timeout", Input).value or "900")
            lines = int(self.query_one("#log-lines", Input).value or "5000")
            height = int(self.query_one("#log-height", Input).value or "50")
        except ValueError:
            self.app.notify("timeout, log lines and log height must be integers",
                            severity="error")
            return None
        if not 10 <= height <= 90:
            self.app.notify("log height must be 10..90 (percent)", severity="error")
            return None
        root_text = self.query_one("#service-roots", Input).value
        roots = [x.strip() for x in re.split(r"[,;\n]", root_text) if x.strip()]
        bundle_text = self.query_one("#bundle-dirs", Input).value
        bundle_dirs = [x.strip() for x in re.split(r"[,;\n]", bundle_text) if x.strip()]
        caddy = self.query_one("#caddy-root", Input).value.strip()
        theme = self.query_one("#theme", Select).value
        return {
            "caddy_root": caddy or None,
            "services_dirs": roots,
            "data_root": self.query_one("#data-root", Input).value.strip()
                         or core.DEFAULT_STD_DATA_ROOT,
            "command_timeout": timeout,
            "log_lines": lines,
            "log_height": height,
            "bundle_dirs": bundle_dirs,
            "compose_cache": self.query_one("#compose-cache", Checkbox).value,
            "theme": str(theme),
            "dry_run_default": self.query_one("#dry-default", Checkbox).value,
            "audit_log": self.query_one("#audit", Checkbox).value,
        }

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self._cancel_clicked(event):
            return
        if event.button.id == "reset":
            cfg = core.CONFIG_DEFAULTS
            self.query_one("#caddy-root", Input).value = cfg["caddy_root"] or ""
            self.query_one("#service-roots", Input).value = ""
            self.query_one("#data-root", Input).value = cfg["data_root"]
            self.query_one("#timeout", Input).value = str(cfg["command_timeout"])
            self.query_one("#log-lines", Input).value = str(cfg["log_lines"])
            self.query_one("#log-height", Input).value = str(cfg["log_height"])
            self.query_one("#bundle-dirs", Input).value = ""
            self.query_one("#compose-cache", Checkbox).value = bool(cfg["compose_cache"])
            self.query_one("#theme", Select).value = cfg["theme"]
            self.query_one("#dry-default", Checkbox).value = cfg["dry_run_default"]
            self.query_one("#audit", Checkbox).value = cfg["audit_log"]
            self.app.notify("defaults loaded; press Save to persist")
            return
        values = self._collect()
        if values is None:
            return
        path, problems = core.save_config(values, self.path)
        if problems:
            self.app.notify("; ".join(problems[:2]), severity="error", timeout=8)
            return
        self.dismiss({"path": path, "config": values})



class HelpScreen(FocusModal):
    FOCUS_ID = "#close"
    # Multiple ways out: some terminals send Escape oddly, and a user can
    # never be trapped in the help page.
    BINDINGS = [
        Binding("escape", "close", "Close"),
        Binding("q", "close", "Close", show=False),
        Binding("h", "close", "Close", show=False),
        Binding("question_mark", "close", "Close", show=False),
        Binding("enter", "close", "Close", show=False),
    ]

    HELP = """\
WHAT THIS SCREEN IS
  A live, read-only picture of your Docker host. Select an app on the left and
  the right side shows its containers, volumes, domains and issues. Nothing is
  changed until you open an action and press Apply (and confirm).

KEYS
  r  refresh the picture (reads Docker again)
  d  health check for the selected app (read-only: what is wrong + how to fix)
  g  git check: asks the app's git remote if it still answers (network, 10s)
  a  network: inspect caddy_net, then declare it in the compose file
  m  volume → folder: move a Docker volume to a normal folder (verified)
  e  export: pack this app into one .tar.gz bundle
  i  import: pick a bundle and import it on this host
  f  repair: guided fix loop (volumes, network, paths, sqlite); preview first
  s  settings: caddy root, data root, log height, theme, audit
  p/u/o  filter: problems / running / stopped (press again to clear)
  v  sort  |  /  filter text  |  c  copy fix  |  y  copy log
  h or ?  this help  |  :  command palette  |  x  cancel a running command
  Ctrl+↑ / Ctrl+↓  make the log pane bigger / smaller (saved in settings)

WHAT THE ACTIONS MEAN
  Health check (d)   reads only. Shows compose errors, caddy/domain wiring,
                     network reachability, ports, restarts, log/image policy.
  Git check (g)      also verifies each app's git remote URL still answers.
  Network (a)        never creates blindly: it inspects existing networks and
                     can reuse a similarly named one before touching compose.
  Volume→folder (m)  copies a named volume into a folder, verifies the copy,
                     switches compose to a bind mount and keeps the old volume
                     as a backup. `Repair` can do this for all apps at once.
  Export/Import      one file carries compose + data + caddy site. Import finds
                     bundles in /opt/docker/backup, ~/bundles and the cwd.
  Repair (f)         walks the drift it detected, one item at a time. Preview
                     runs the same command with --dry-run; Apply asks again.

SAFETY
  When something cannot be found (Docker, apps, Caddyfile, an app's compose
  files), a recovery dialog asks you to locate it, open Settings, retry, or
  continue; the TUI does not silently quit.
  Every mutation starts as a dry run. Apply is a second, explicit confirmation.
  Import additionally asks you to type the app name. Data destinations are
  never merged: a collision makes the tool ask you, or refuse safely.

FILES
  config : ~/.config/deploy-tools/config.json  (or --config)
  audit  : ~/.local/state/deploy-tools/audit.jsonl
  cache  : ~/.cache/deploy-tools/compose/  (safe to delete; speeds up refresh)

CLOSING THIS PAGE
  Esc, q or h closes it. You can also click "Close" or click the dimmed area
  outside this box. If keys ever stop responding, click the dark background
  once and they come back.
"""

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog", classes="with-scroll"):
            yield Static(Text("deploy-tools — help"), classes="title",
                         markup=False)
            with VerticalScroll(classes="scroll-body"):
                yield Static(Text(self.HELP), classes="body", markup=False)
            with Horizontal(classes="buttons"):
                yield Button("Close", id="close", variant="primary",
                             tooltip="Close help (Esc)")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "close":
            self.action_close()

    def action_close(self) -> None:
        # Safe when called twice (e.g. Enter on the Close button plus the
        # screen's own Enter binding) and safe when already dismissed.
        try:
            if self.is_mounted:
                self.dismiss(None)
        except Exception:  # noqa: BLE001
            pass


class CommandPaletteScreen(FocusModal):
    FOCUS_ID = "#args"
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    SUBCOMMANDS = [
        ("list", "list"), ("doctor", "doctor"), ("fix", "fix"),
        ("move", "move"), ("export", "export"), ("import", "import"),
        ("migrate-vol", "migrate-vol"), ("unmigrate", "unmigrate"),
        ("prune", "prune"), ("rename", "rename"),
        ("add-network", "add-network"), ("search", "search"),
    ]

    def __init__(self, default_dry: bool = True):
        super().__init__()
        self.default_dry = default_dry

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static(Text("Run a CLI command"), classes="title", markup=False)
            yield Static(Text("Arguments are split into argv; no shell is used. "
                              "Dry run is the default."), classes="muted",
                         markup=False)
            yield Label("Subcommand")
            yield Select(self.SUBCOMMANDS, id="sub", value="doctor")
            yield Label("Arguments (after the subcommand)")
            yield Input(placeholder="--app shop   or   --help", id="args")
            yield Checkbox("dry run / preview",
                           value=self.default_dry, id="dry")
            with Horizontal(classes="buttons"):
                yield Button("Run", id="run", variant="primary")
                yield Button("Cancel", id="cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if self._cancel_clicked(event):
            return
        sub = self.query_one("#sub", Select).value
        self.dismiss({
            "sub": str(sub),
            "args": self.query_one("#args", Input).value,
            "dry": self.query_one("#dry", Checkbox).value,
        })


# =============================================================================
# THE APP
# =============================================================================

APP_CSS = """
Screen { layout: vertical; }
#health {
    height: 1;
    background: $panel;
    padding: 0 1;
    color: $text;
}
#banner {
    height: auto;
    padding: 0 1;
    display: none;
}
#body {
    height: 1fr;
    layout: horizontal;
}
#left {
    width: 44%;
    min-width: 34;
    height: 1fr;
    border-right: solid $primary;
}
#right {
    width: 1fr;
    height: 1fr;
}
#filter {
    dock: top;
}
#apps {
    height: 1fr;
}
#tabs {
    height: 1fr;
}
#log {
    height: 50%;
    min-height: 6;
    border-top: solid $primary;
}
#status {
    height: 1;
    background: $panel;
    padding: 0 1;
    color: $text-muted;
}
TabPane { padding: 0 1; }
DataTable { height: 1fr; }
VerticalScroll { height: 1fr; }
"""


class InventoryApp(App[None]):
    CSS = APP_CSS + MODAL_CSS
    TITLE = "deploy-tools"
    BINDINGS = [
        Binding("r", "refresh", "Refresh"),
        Binding("d", "doctor", "Health check"),
        Binding("g", "git_probe", "Git check"),
        Binding("a", "add_network", "Network"),
        Binding("m", "migrate", "Volume→folder"),
        Binding("e", "export", "Export"),
        Binding("i", "import_", "Import"),
        Binding("f", "fix", "Repair"),
        Binding("s", "settings", "Settings"),
        Binding("p", "toggle_problems", "Problems"),
        Binding("u", "toggle_running", "Running"),
        Binding("o", "toggle_stopped", "Stopped"),
        Binding("v", "sort", "Sort"),
        Binding("c", "copy_fix", "Copy fix"),
        Binding("y", "copy_log", "Copy log"),
        Binding("t", "theme", "Theme"),
        Binding("slash", "filter", "Filter"),
        Binding("h", "help", "Help"),
        Binding("question_mark", "help", "Help", show=False),
        Binding("ctrl+up", "log_bigger", "Bigger log", show=False),
        Binding("ctrl+down", "log_smaller", "Smaller log", show=False),
        Binding("colon", "palette", "Command"),
        Binding("x", "cancel", "Cancel cmd"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, loader: Optional[Callable] = None,
                 runner: Optional[Any] = None,
                 config: Optional[Dict[str, Any]] = None,
                 config_path: Optional[str] = None,
                 config_problems: Optional[List[str]] = None,
                 caddy_root: Optional[str] = None,
                 extra_roots: Optional[List[str]] = None,
                 no_config: bool = False,
                 no_audit: bool = False,
                 data_root_override: Optional[str] = None,
                 snapshot_cache: Optional[str] = None):
        super().__init__()
        if snapshot_cache is None:
            snapshot_cache = (
                os.path.join(core.CACHE_ROOT, SNAPSHOT_CACHE_NAME)
                if loader is None and core.CACHE_ENABLED else "")
        self._snapshot_cache_path = snapshot_cache or None
        self.loader = loader or default_loader
        self.config = dict(config or core.CONFIG_DEFAULTS)
        self.config_path = config_path or core.CONFIG_PATH
        self.config_problems = list(config_problems or [])
        self._caddy_root_cli = caddy_root
        self.caddy_root = caddy_root
        self.extra_roots = list(extra_roots or [])
        self.no_config = no_config
        self.no_audit = no_audit
        self.data_root_override = data_root_override
        self.runner = runner or CliRunner(global_args=self._global_args())
        self.snapshot: Optional[Snapshot] = None
        self.selected_name: Optional[str] = None
        self.filter_text = ""
        self.mode = "all"
        self.sort_mode = 0
        self.stale = False
        self.busy = False
        self.error_text = ""
        self.log_history: List[str] = []
        self.last_loaded = 0.0
        self.small_terminal = False
        self.size_warning_shown = False
        self._suppress_highlight = False
        self._detail_cache: set = set()
        self._app_columns: List[Any] = []
        self._app_order: List[str] = []
        self._app_row_sig: Dict[str, tuple] = {}
        self._recovery_open = False
        self._no_apps_prompted = False
        self._caddy_prompted = False
        self._missing_apps_prompted: set = set()
        self._widget_cache: Dict[str, Any] = {}
        try:
            self.log_height = max(10, min(90, int(self.config.get("log_height", 50))))
        except (TypeError, ValueError):
            self.log_height = 50

    # ---- lifecycle ------------------------------------------------------
    def _global_args(self) -> List[str]:
        argv: List[str] = []
        if self.no_config:
            argv.append("--no-config")
        elif self.config_path and os.path.isfile(self.config_path):
            argv += ["--config", self.config_path]
        if self.no_audit:
            argv.append("--no-audit")
        if self.caddy_root:
            argv += ["--caddy-root", self.caddy_root]
        for root in self.extra_roots:
            argv += ["--services-dir", root]
        if self.data_root_override:
            argv += ["--data-root", self.data_root_override]
        return argv

    def _snapshot_scope(self) -> Dict[str, Any]:
        return {
            "config_path": self.config_path or "",
            "caddy_root": self.caddy_root or "",
            "extra_roots": list(self.extra_roots),
            "data_root": core.STD_DATA_ROOT,
            "services_dirs": list(core.SERVICES_DIRS),
        }

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(Text("starting…"), id="health", markup=False)
        yield Static(Text(""), id="banner", markup=False)
        with Horizontal(id="body"):
            with Vertical(id="left"):
                yield Input(placeholder="filter apps…  ( / )", id="filter")
                yield DataTable(id="apps", cursor_type="row",
                                zebra_stripes=True, show_row_labels=False)
            with Vertical(id="right"):
                with TabbedContent(id="tabs"):
                    with TabPane("Overview", id="tab-overview"):
                        yield VerticalScroll(Static(Text("loading…"), id="overview",
                                                    markup=False))
                    with TabPane("Containers", id="tab-containers"):
                        yield DataTable(id="containers", zebra_stripes=True,
                                        show_row_labels=False)
                    with TabPane("Issues", id="tab-issues"):
                        yield RichLog(id="issues", max_lines=2000,
                                      markup=False, wrap=True)
                    with TabPane("Networks", id="tab-networks"):
                        yield RichLog(id="networks", max_lines=1000,
                                      markup=False, wrap=True)
                    with TabPane("Volumes", id="tab-volumes"):
                        yield DataTable(id="volumes", zebra_stripes=True,
                                        show_row_labels=False)
                    with TabPane("Domains", id="tab-domains"):
                        yield DataTable(id="domains", zebra_stripes=True,
                                        show_row_labels=False)
                    with TabPane("Git", id="tab-git"):
                        yield VerticalScroll(Static(Text("loading…"), id="git",
                                                    markup=False))
        yield RichLog(id="log", max_lines=int(core.LOG_LINES), markup=False,
                      wrap=True)
        yield Static(Text(""), id="status", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self._setup_tables()
        self._apply_theme(core.TUI_THEME)
        self._apply_log_height(self.log_height)
        self._check_size()
        self._log(f"deploy-tools TUI · config {self.config_path}")
        if self.config_problems:
            self._set_banner("config: " + "; ".join(self.config_problems[:3]), True)
            for problem in self.config_problems:
                self._log("⚠ config: " + problem)
        self.set_interval(1.0, self._ensure_focus)
        if self._snapshot_cache_path:
            self.load_cached_snapshot()
        self.refresh_data()

    def on_key(self, event: Any) -> None:
        """Last-resort Escape for modals (never leave the UI feeling frozen).

        Normally the modal's own binding handles Escape. If a focused widget
        swallowed it, or a terminal delivered it in an odd way, this closes the
        current modal instead of leaving the user stuck behind it.
        """
        try:
            if getattr(event, "key", "") != "escape":
                return
            screen = self.screen
            if isinstance(screen, ModalScreen):
                event.stop()
                event.prevent_default()
                screen.dismiss(None)
        except Exception:  # noqa: BLE001 - never let a key handler crash the UI
            pass

    def on_screen_resume(self, event: Any) -> None:
        """After a modal closes, put focus back on the app table.

        A focus target that no longer exists (or the filter input, where letters
        are typed instead of triggering shortcuts) is exactly what makes every
        key press look ignored. The app table always understands the shortcuts.
        """
        try:
            if len(self.screen_stack) != 1:
                return
            self._q("#apps", DataTable).focus()
        except Exception:  # noqa: BLE001
            pass

    def on_click(self, event: Any) -> None:
        """A click on the main background recovers keyboard focus."""
        try:
            if len(self.screen_stack) != 1:
                return
            if getattr(event, "widget", None) is self:
                self._q("#apps", DataTable).focus()
        except Exception:  # noqa: BLE001
            pass

    def _ensure_focus(self) -> None:
        """Watchdog: a dead focus target must not make the UI look frozen."""
        try:
            if len(self.screen_stack) != 1:
                return
            focus = self.focused
            if (focus is None or not getattr(focus, "is_mounted", False)
                    or getattr(focus, "screen", None) is not self.screen):
                self._q("#apps", DataTable).focus()
        except Exception:  # noqa: BLE001
            pass

    def _q(self, selector: str, cls: Any = None) -> Any:
        """Cached main-screen widget lookup (avoids a DOM query per row)."""
        widget = self._widget_cache.get(selector)
        if widget is not None and getattr(widget, "is_mounted", False):
            return widget
        widget = self.query_one(selector, cls) if cls else self.query_one(selector)
        self._widget_cache[selector] = widget
        return widget

    def _setup_tables(self) -> None:
        apps = self._q("#apps", DataTable)
        self._app_columns = list(apps.add_columns(
            "App", "State", "Containers", "Issues", "Root"))
        containers = self._q("#containers", DataTable)
        containers.add_columns("Name", "Service", "Image", "State", "Health",
                                 "Ports", "Networks")
        volumes = self._q("#volumes", DataTable)
        volumes.add_columns("Volume", "Container", "Size", "Engine", "Ready",
                            "Blockers")
        domains = self._q("#domains", DataTable)
        domains.add_columns("Domain", "Container", "State", "Caddy net")

    # ---- data loading ---------------------------------------------------
    @work(thread=True, group="snapshot-cache-load", exclusive=True)
    def load_cached_snapshot(self) -> None:
        path = self._snapshot_cache_path
        if not path:
            return
        try:
            snapshot = read_snapshot_cache(path, self._snapshot_scope())
        except Exception:  # noqa: BLE001 - a cache must never break startup
            snapshot = None
        if snapshot is None:
            return
        try:
            self.call_from_thread(self._apply_cached_snapshot, snapshot)
        except Exception:  # noqa: BLE001 - app may be closing
            pass

    def _apply_cached_snapshot(self, snapshot: Snapshot) -> None:
        # A fast refresh may already have produced the real snapshot.
        if self.snapshot is not None:
            return
        self.snapshot = snapshot
        self.stale = True
        self._detail_cache.clear()
        self._update_health()
        self._populate_apps(select_name=self.selected_name)
        when = time.strftime("%H:%M:%S",
                             time.localtime(snapshot.loaded_at or time.time()))
        if self.error_text:
            self._set_banner(f"CACHED {when} — refresh failed; press r to retry",
                             True)
        elif not self.small_terminal:
            self._set_banner(f"CACHED {when} — showing the last inventory "
                             f"while a fresh scan runs", False)
        self._set_status(f"cached inventory from {when} — refreshing…")

    @work(thread=True, group="snapshot-cache-write", exclusive=True)
    def save_cached_snapshot(self) -> None:
        path = self._snapshot_cache_path
        snapshot = self.snapshot
        if not path or snapshot is None:
            return
        try:
            write_snapshot_cache(path, snapshot, self._snapshot_scope())
        except Exception:  # noqa: BLE001 - cache is only an optimization
            pass

    @work(thread=True, exclusive=True, group="refresh")
    def refresh_data(self) -> None:
        self.call_from_thread(self._begin_refresh)
        started = time.time()
        try:
            snapshot = self.loader(self.caddy_root, self.extra_roots, True)
        except Exception as exc:  # noqa: BLE001 - rendered as a card
            self.call_from_thread(self._refresh_failed, exc)
            return
        self.call_from_thread(self._refresh_ok, snapshot, time.time() - started)

    def _begin_refresh(self) -> None:
        self.busy = True
        self._set_status("refreshing inventory…")
        if not self.small_terminal:
            self._set_banner("")

    def _refresh_ok(self, snapshot: Snapshot, elapsed: float = 0.0) -> None:
        self.snapshot = snapshot
        self._detail_cache.clear()
        self.stale = False
        self.error_text = ""
        self.last_loaded = snapshot.loaded_at or time.time()
        self.busy = False
        if not self.small_terminal:
            self._set_banner("")
        self._update_health()
        self._populate_apps(select_name=self.selected_name)
        if self._snapshot_cache_path:
            self.save_cached_snapshot()
        err, warn = snapshot.total_err, snapshot.total_warn
        took = f" in {elapsed:.2f}s" if elapsed else ""
        self._set_status(f"refreshed {time.strftime('%H:%M:%S')}{took} · "
                         f"{len(snapshot.apps)} apps · {err} err · {warn} warn")
        self._log(f"refresh: {len(snapshot.apps)} apps, {err} err, {warn} warn{took}")
        roots = snapshot.ctx.get("services_roots") or []
        if not snapshot.apps:
            if not self.small_terminal:
                self._set_banner(
                    "No apps found. Scanned: " + (", ".join(roots) or "(none)") +
                    " — press s to add a service root, or run `search`.", False)
            if not self._no_apps_prompted:
                self._no_apps_prompted = True
                self._ask_recovery(
                    "No apps found",
                    "I scanned these folders for compose files:\n  "
                    + ("\n  ".join(roots) or "(none)")
                    + "\n\nAdd the folder that contains them, open Settings, "
                      "or continue browsing. You can also press r to scan again.",
                    [("locate", "Locate folder", "primary"),
                     ("settings", "Open Settings", "default"),
                     ("retry", "Retry", "default"),
                     ("continue", "Continue", "default")],
                    default="locate",
                    path_label="Folder that contains your compose files",
                    path_placeholder="/opt/docker",
                    on_path=self._locate_service_root)
        else:
            self._no_apps_prompted = False
        caddy = snapshot.ctx.get("caddyfile")
        if snapshot.apps and not caddy:
            if not self._caddy_prompted:
                self._caddy_prompted = True
                searched = snapshot.ctx.get("caddy_searched") or []
                self._ask_recovery(
                    "Caddyfile not found",
                    "Apps were found, but no Caddyfile was found.\n"
                    "Searched:\n  "
                    + ("\n  ".join(searched) or "(no caddy roots)")
                    + "\n\nPoint me at the Caddyfile (or its folder), open "
                      "Settings, or continue without Caddy data.",
                    [("locate", "Locate Caddyfile", "primary"),
                     ("settings", "Open Settings", "default"),
                     ("continue", "Continue", "default")],
                    default="locate",
                    path_label="Caddyfile folder (or the Caddyfile path)",
                    path_placeholder="/opt/dockdata/caddy",
                    on_path=self._locate_caddy_root)
        elif caddy:
            self._caddy_prompted = False
        self._maybe_ask_missing_app()
        if any((row.get("size", -1) < 0) for row in snapshot.volumes):
            self.refresh_volume_sizes()

    # ---- volume sizes (never on the refresh critical path) --------------
    @work(thread=True, group="sizes", exclusive=True)
    def refresh_volume_sizes(self) -> None:
        snapshot = self.snapshot
        if not snapshot or not snapshot.volumes:
            return
        wanted: List[str] = []
        for row in snapshot.volumes:
            if row.get("size", -1) >= 0:
                continue
            vol = row.get("volume") or ""
            if vol and vol not in wanted:
                wanted.append(vol)
        if not wanted:
            return
        sizes: Dict[str, int] = {}
        for vol in wanted:
            try:
                sizes[vol] = core.volume_size(vol)
            except Exception:  # noqa: BLE001
                sizes[vol] = -1
        try:
            self.call_from_thread(self._apply_volume_sizes, sizes)
        except Exception:  # noqa: BLE001 - app may be closing
            pass

    def _apply_volume_sizes(self, sizes: Dict[str, int]) -> None:
        if not self.snapshot:
            return
        self._detail_cache.clear()
        free = core.free_space(core.STD_DATA_ROOT)
        for row in self.snapshot.volumes:
            size = sizes.get(row.get("volume") or "", row.get("size", -1))
            row["size"] = size
            blockers = [b for b in (row.get("blockers") or [])
                        if b != "LOW_DISK"]
            if free and size and size > 0 and free < size * 1.15:
                blockers.append("LOW_DISK")
            row["blockers"] = blockers
            row["ready"] = not blockers
        try:
            self._render_volumes(self._selected_app())
        except Exception:  # noqa: BLE001
            pass
        if self._snapshot_cache_path:
            self.save_cached_snapshot()

    def _refresh_failed(self, exc: Exception) -> None:
        self.busy = False
        card = exception_card(exc)
        self.error_text = card
        self._log(card)
        if self.snapshot:
            self.stale = True
            self._set_banner(
                f"STALE — last good refresh {time.strftime('%H:%M:%S', time.localtime(self.last_loaded))}; "
                f"refresh failed. Press r to retry.", True)
            self._update_health()
            self._set_status("refresh failed — showing last good data")
        else:
            self._set_banner("No data — refresh failed. Press r to retry.", True)
            self._show_error_state(card)
            self._set_status("refresh failed — no data")
            self._ask_recovery(
                "Cannot load the inventory", card,
                [("retry", "Retry", "primary"),
                 ("settings", "Open Settings", "default"),
                 ("quit", "Quit", "error")],
                default="retry")
        self.notify("refresh failed; see the log", severity="error")

    # ---- recovery prompts (never silently quit / call it "broken") -----
    def _ask_recovery(self, title: str, body: str,
                      choices: List[Tuple[str, str, str]],
                      default: Optional[str] = None,
                      path_label: Optional[str] = None,
                      path_placeholder: str = "", path_value: str = "",
                      on_path: Optional[Callable[[str], bool]] = None) -> bool:
        """Ask the user; returns False when another prompt is already open."""
        if self._recovery_open:
            return False
        path_handler = on_path

        def ask() -> None:
            self._recovery_open = True

            def done(result: Optional[Dict[str, Any]]) -> None:
                self._recovery_open = False
                if not result:
                    return
                choice = str(result.get("choice") or "continue")
                if choice == "retry":
                    self.refresh_data()
                elif choice == "settings":
                    self.action_settings()
                elif choice == "quit":
                    self.exit()
                elif choice == "locate" and path_handler:
                    ok = False
                    try:
                        ok = path_handler(str(result.get("path") or "").strip())
                    except Exception as exc:  # noqa: BLE001
                        self.notify(short(exc), severity="error")
                    if not ok:
                        ask()

            try:
                self.push_screen(RecoveryScreen(
                    title, body, choices, default=default,
                    path_label=path_label, path_placeholder=path_placeholder,
                    path_value=path_value), done)
            except Exception:  # noqa: BLE001
                self._recovery_open = False
                raise

        ask()
        return True

    def _save_config_patch(self, patch: Dict[str, Any]) -> List[str]:
        cfg = dict(self.config)
        cfg.update(patch)
        path, problems = core.save_config(cfg, self.config_path)
        if not problems:
            self.config = cfg
            if path:
                self.config_path = path
            core.apply_config(self.config)
        return problems

    def _locate_service_root(self, raw: str) -> bool:
        if not raw:
            self.notify("enter a folder path", severity="warning")
            return False
        path = os.path.abspath(os.path.expanduser(raw))
        if not os.path.isdir(path):
            self.notify(f"not a folder: {path}", severity="error")
            return False
        if path not in self.extra_roots:
            self.extra_roots.append(path)
        roots = list(self.config.get("services_dirs") or [])
        if path not in roots:
            roots.append(path)
            problems = self._save_config_patch({"services_dirs": roots})
            if problems:
                self.notify("using this folder for the session only: "
                           + problems[0], severity="warning", timeout=6)
        if hasattr(self.runner, "global_args"):
            self.runner.global_args = self._global_args()
        self._no_apps_prompted = False
        self.refresh_data()
        return True

    def _locate_caddy_root(self, raw: str) -> bool:
        if not raw:
            self.notify("enter the Caddyfile folder or path",
                        severity="warning")
            return False
        path = os.path.abspath(os.path.expanduser(raw))
        if os.path.isfile(path) and os.path.basename(path) == "Caddyfile":
            root = os.path.dirname(path)
        elif (os.path.isdir(path)
              and os.path.isfile(os.path.join(path, "Caddyfile"))):
            root = path
        else:
            self.notify(f"no Caddyfile found at {path}", severity="error")
            return False
        self.caddy_root = root
        problems = self._save_config_patch({"caddy_root": root})
        if problems:
            self.notify("using this Caddy root for the session only: "
                        + problems[0], severity="warning", timeout=6)
        if hasattr(self.runner, "global_args"):
            self.runner.global_args = self._global_args()
        self._caddy_prompted = False
        self.refresh_data()
        return True

    def _locate_compose_folder(self, raw: str) -> bool:
        if not raw:
            self.notify("enter a folder path", severity="warning")
            return False
        path = os.path.abspath(os.path.expanduser(raw))
        if os.path.isfile(path):
            if os.path.basename(path) in core.COMPOSE_NAMES:
                path = os.path.dirname(path)
            else:
                self.notify("that file is not a compose file", severity="error")
                return False
        return self._locate_service_root(path)

    def _maybe_ask_missing_app(self) -> None:
        snap = self.snapshot
        app = self._selected_app()
        if not snap or not app:
            return
        if ("NO_COMPOSE" not in (app.flags or [])
                or app.name.startswith("__orphan__")):
            # Only apps the inventory already marked as having no compose file
            # are "not found"; fake/partial snapshots are left alone.
            self._missing_apps_prompted.discard(app.name)
            return
        missing: List[str] = []
        if not app.compose_file or not os.path.isfile(app.compose_file):
            missing.append("compose file")
        if not app.service_root or not os.path.isdir(app.service_root):
            missing.append("service folder")
        if not missing:
            self._missing_apps_prompted.discard(app.name)
            return
        if app.name in self._missing_apps_prompted:
            return
        body = (
            f"App '{app.label or app.name}' cannot be managed because the "
            f"{' and '.join(missing)} cannot be found.\n\n"
            f"root    : {app.service_root or '(not discovered)'}\n"
            f"compose : {app.compose_file or '(not discovered)'}\n\n"
            "Locate the folder that contains its compose file, open Settings "
            "to add a service root, or continue browsing.")
        shown = self._ask_recovery(
            "Cannot find this app's files", body,
            [("locate", "Locate folder", "primary"),
             ("settings", "Open Settings", "default"),
             ("continue", "Continue", "default")],
            default="locate",
            path_label="Folder containing the compose file",
            path_placeholder="/opt/docker/<app>",
            path_value=app.service_root or "",
            on_path=self._locate_compose_folder)
        if shown:
            self._missing_apps_prompted.add(app.name)

    # ---- health / banner / status --------------------------------------
    def on_resize(self, _event: Any) -> None:
        self._check_size()

    def _check_size(self) -> None:
        small = self.size.width < 80 or self.size.height < 24
        self.small_terminal = small
        if small:
            self.size_warning_shown = True
            self._set_banner(
                f"Terminal too small ({self.size.width}x{self.size.height}); "
                f"resize to at least 80x24 for a usable layout.", True)
        elif getattr(self, "size_warning_shown", False) and not self.error_text:
            self.size_warning_shown = False
            self._set_banner("")

    def _update_health(self) -> None:
        if not self.snapshot:
            self._q("#health", Static).update(
                Text("docker: unreachable · no inventory loaded"))
            return
        ctx = self.snapshot.ctx
        health = ctx.get("docker_health") or {}
        err, warn = self.snapshot.total_err, self.snapshot.total_warn
        caddy = ctx.get("caddyfile") or "not found"
        prefix = "STALE · " if self.stale else ""
        self._q("#health", Static).update(Text(
            f"{prefix}docker {health.get('server') or '?'} · "
            f"compose {health.get('compose') or '?'} · "
            f"caddy {caddy} · {len(self.snapshot.apps)} apps · "
            f"{err} err · {warn} warn"))

    def _set_banner(self, text: str, error: bool = False) -> None:
        banner = self._q("#banner", Static)
        if not text:
            banner.display = False
            return
        banner.display = True
        banner.update(Text(text, style="bold red" if error else "bold yellow"))

    def _set_status(self, text: str) -> None:
        self._q("#status", Static).update(Text(short(text, 180)))

    def _apply_log_height(self, height: Any = None) -> None:
        try:
            pct = int(height if height is not None
                      else self.config.get("log_height", 50))
        except (TypeError, ValueError):
            pct = 50
        self.log_height = max(10, min(90, pct))
        try:
            self._q("#log", RichLog).styles.height = f"{self.log_height}%"
        except Exception:  # noqa: BLE001 - before mount or without a log pane
            pass

    def _bump_log(self, delta: int) -> None:
        if self._typing():
            return
        self._apply_log_height(getattr(self, "log_height", 50) + delta)
        cfg = dict(self.config)
        cfg["log_height"] = self.log_height
        path, problems = core.save_config(cfg, self.config_path)
        if problems:
            self.notify("log size changed for this session only", severity="warning")
        else:
            self.config = cfg
            self.notify(f"log pane {self.log_height}% (saved)", timeout=2)

    def action_log_bigger(self) -> None:
        self._bump_log(5)

    def action_log_smaller(self) -> None:
        self._bump_log(-5)

    def _log(self, text: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        text = core.redact_secrets(safe_text(text))
        out = Text()
        for line in text.splitlines() or [""]:
            entry = f"[{stamp}] {line}"
            self.log_history.append(entry)
            if out.plain:
                out.append("\n")
            out.append(entry)
        # One widget write per call (multi-line problem cards used to be one
        # write per line), and trim in batches instead of copying the list on
        # every single streamed line.
        self._q("#log", RichLog).write(out)
        cap = max(100, int(core.LOG_LINES))
        if len(self.log_history) > cap + 256:
            del self.log_history[:len(self.log_history) - cap]

    # ---- app table ------------------------------------------------------
    def _filtered_apps(self) -> List[Any]:
        if not self.snapshot:
            return []
        snap = self.snapshot
        apps = list(snap.apps)
        text = self.filter_text.strip().lower()
        if self.mode == "problems":
            bad = snap.problem_apps
            apps = [a for a in apps if a.name in bad or a.flags]
        elif self.mode == "running":
            apps = [a for a in apps if a.group == "RUNNING"]
        elif self.mode == "stopped":
            apps = [a for a in apps if a.group != "RUNNING"]
        if text:
            blobs = snap.search_blob
            apps = [a for a in apps if text in blobs.get(a.name, "")]
        if self.sort_mode == 1:
            order = {"RUNNING": 0, "BROKEN": 1, "NOT RUNNING": 2,
                     "DISABLED": 3, "UNMANAGED": 4}
            apps.sort(key=lambda a: (order.get(a.group, 9), a.label.lower()))
        elif self.sort_mode == 2:
            counts = snap.issue_counts

            def sev(a):
                err, warn = counts.get(a.name, (0, 0))
                return (0 if err else 1 if warn else 2, a.label.lower())
            apps.sort(key=sev)
        else:
            apps.sort(key=lambda a: a.label.lower())
        return apps

    def _app_sig(self, app: Any, err: int, warn: int) -> Tuple[Any, ...]:
        root = short(app.service_root or "-", 60)
        label = app.label or app.name
        return (label, app.state, len(app.containers), err, warn, root)

    def _app_cells(self, app: Any, err: int, warn: int) -> List[Text]:
        issue_cell = Text()
        if err:
            issue_cell.append(f"{err} ✘", style="bold red")
        if warn:
            issue_cell.append(("  " if err else "") + f"{warn} ⚠",
                              style="bold yellow")
        if not err and not warn:
            issue_cell.append("·", style="dim")
        return [Text(app.label or app.name), Text(app.state),
                Text(str(len(app.containers))), issue_cell,
                Text(short(app.service_root or "-", 60))]

    def _populate_apps(self, select_name: Optional[str] = None) -> None:
        table = self._q("#apps", DataTable)
        apps = self._filtered_apps()
        if select_name:
            self.selected_name = select_name
        counts = self.snapshot.issue_counts if self.snapshot else {}
        order = [a.name for a in apps]
        sigs: Dict[str, tuple] = {}
        for app in apps:
            sigs[app.name] = self._app_sig(app, *counts.get(app.name, (0, 0)))

        same_rows = order == self._app_order and bool(self._app_columns)
        if same_rows:
            # Same rows: do no work when nothing changed; otherwise update only
            # the cells whose content actually changed. Text() objects are
            # created only for those rows.
            changed = [a for a in apps
                       if self._app_row_sig.get(a.name) != sigs[a.name]]
            try:
                for app in changed:
                    cells = self._app_cells(
                        app, *counts.get(app.name, (0, 0)))
                    for col, cell in zip(self._app_columns, cells):
                        table.update_cell(app.name, col, cell)
            except Exception:  # noqa: BLE001 - fall back to a clean rebuild
                same_rows = False
        if not same_rows:
            table.clear()
            for app in apps:
                table.add_row(*self._app_cells(
                    app, *counts.get(app.name, (0, 0))), key=app.name)
            order = [a.name for a in apps]
        self._app_order = order
        self._app_row_sig = sigs

        visible = set(order)
        if self.selected_name not in visible:
            self.selected_name = apps[0].name if apps else None
        if apps and self.selected_name:
            try:
                index = next(i for i, a in enumerate(apps)
                             if a.name == self.selected_name)
                self._suppress_highlight = True
                table.move_cursor(row=index)
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._suppress_highlight = False
        # Only the visible tab needs to be built now; hidden tabs render when
        # the user opens them (or when a full update is requested explicitly).
        self._update_detail(only_active=True)

    def _selected_app(self) -> Optional[Any]:
        if not self.snapshot or not self.selected_name:
            return None
        return next((a for a in self.snapshot.apps
                     if a.name == self.selected_name), None)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if self._suppress_highlight:
            return
        if event.data_table.id == "apps" and event.row_key.value:
            self.selected_name = str(event.row_key.value)
            self._update_detail(only_active=True)
            self._maybe_ask_missing_app()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "apps" and event.row_key.value:
            self.selected_name = str(event.row_key.value)
            self._update_detail(only_active=True)
            self._maybe_ask_missing_app()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "filter":
            self.filter_text = event.value
            # Debounce: rebuilding the table on every keystroke is slow on
            # hosts with many apps, and most people type faster than that.
            try:
                old = getattr(self, "_filter_timer", None)
                if old is not None:
                    old.stop()
            except Exception:  # noqa: BLE001
                pass
            self._filter_timer = self.set_timer(0.06, self._populate_apps)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "filter":
            self._q("#apps", DataTable).focus()

    # ---- detail views ---------------------------------------------------
    def _active_tab(self) -> str:
        try:
            return str(self._q("#tabs", TabbedContent).active or "")
        except Exception:  # noqa: BLE001
            return ""

    def _render_detail(self, tab: str, app: Optional[Any], fn: Callable,
                       depends_app: bool = True) -> None:
        # Cache identical renders. Networks are global, so moving the cursor
        # must not rebuild them; filter typing usually keeps the same app.
        key = (tab, app.name if (depends_app and app) else "")
        if key in self._detail_cache:
            return
        self._detail_cache.add(key)
        fn()

    def _update_detail(self, only_active: bool = False) -> None:
        # A queued row-highlight can arrive while the screen is shutting down.
        try:
            self._q("#overview", Static)
        except Exception:  # noqa: BLE001
            return
        app = self._selected_app()
        tabs = {
            "tab-overview": (self._render_overview, app, True),
            "tab-containers": (self._render_containers, app, True),
            "tab-issues": (self._render_issues, app, True),
            "tab-networks": (self._render_networks, None, False),
            "tab-volumes": (self._render_volumes, app, True),
            "tab-domains": (self._render_domains, app, True),
            "tab-git": (self._render_git, app, True),
        }
        if only_active:
            entry = tabs.get(self._active_tab())
            if entry:
                fn, target, depends = entry
                self._render_detail(
                    self._active_tab(), target,
                    (lambda: fn(target)) if depends else fn, depends)
            return
        for name, (fn, target, depends) in tabs.items():
            self._render_detail(
                name, target,
                (lambda fn=fn, target=target: fn(target)) if depends else fn,
                depends)

    def on_tabbed_content_tab_activated(self, event: Any) -> None:
        self._update_detail(only_active=True)

    def _render_overview(self, app: Optional[Any]) -> None:
        view = self._q("#overview", Static)
        if not app:
            view.update(Text("Select an app on the left."))
            return
        table = Table.grid(padding=(0, 1))
        table.add_column(style="bold", no_wrap=True)
        table.add_column()
        table.add_row("state", Text(app.state))
        table.add_row("root", Text(app.service_root or "-"))
        table.add_row("compose", Text(app.compose_file or "-"))
        table.add_row("project", Text(app.project_name or "-"))
        table.add_row("networks", Text(", ".join(app.networks or []) or "-"))
        table.add_row("domains", Text(", ".join(app.domains or []) or "-"))
        table.add_row("sites", Text(", ".join(app.caddy_site_files or []) or "-"))
        table.add_row("data", Text("\n".join(app.data_paths or []) or "-"))
        if app.git:
            dirty = ("unknown" if app.git.get("dirty") is None
                     else f"{app.git.get('dirty')} changed")
            table.add_row("git", Text(
                f"{core.display_url(app.git.get('remote') or '(no origin)')}\n"
                f"{app.git.get('branch') or '?'} @ "
                f"{(app.git.get('commit') or '?')[:12]} · {dirty}"))
        else:
            table.add_row("git", Text("not a git checkout"))
        if app.compose_error:
            cause, _fixes, _extra = core.classify_compose_error(
                app.compose_error, app.compose_file or "")
            table.add_row("compose error", Text(
                cause + "\n" + core.first_lines(
                    app.compose_error.get("stderr", ""), 6),
                style="red"))
        view.update(table)

    def _render_containers(self, app: Optional[Any]) -> None:
        table = self._q("#containers", DataTable)
        table.clear()
        if not app:
            return
        for ci in app.containers:
            table.add_row(
                Text(ci.name), Text(ci.service), Text(short(ci.image, 40)),
                Text(ci.state), Text(core._health(ci)),
                Text(core._ports(ci)),
                Text(", ".join(ci.networks or []) or "-"),
                key=ci.name,
            )

    def _issue_text(self, issue: Any) -> Text:
        line = Text()
        mark = "✘" if issue.sev == "err" else "⚠"
        line.append(f"{mark} {issue.code}", style="bold red" if issue.sev == "err"
                    else "bold yellow")
        line.append(f"  {issue.msg}")
        if issue.hint:
            for hl in safe_text(issue.hint).splitlines():
                line.append(f"\n   → {hl}", style="dim")
        if issue.detail:
            for dl in safe_text(issue.detail).splitlines():
                line.append(f"\n     {dl}", style="dim")
        return line

    def _render_issues(self, app: Optional[Any]) -> None:
        log = self._q("#issues", RichLog)
        log.clear()
        snapshot = self.snapshot
        if not snapshot:
            log.write(Text("No inventory loaded."))
            return
        out = Text()
        if snapshot.host_issues:
            out.append("HOST / CADDY", style="bold")
            for issue in snapshot.host_issues:
                out.append("\n")
                out.append(self._issue_text(issue))
        if not app:
            out.append("\n" if out.plain else "")
            out.append("Select an app to see its issues.", style="dim")
            log.write(out)
            return
        mine = snapshot.issue_by_app.get(app.name, [])
        if not mine:
            if out.plain:
                out.append("\n")
            out.append(f"No issues for {app.name}.", style="green")
            log.write(out)
            return
        for issue in mine:
            if out.plain:
                out.append("\n")
            out.append(self._issue_text(issue))
        log.write(out)

    def _render_networks(self) -> None:
        log = self._q("#networks", RichLog)
        log.clear()
        snapshot = self.snapshot
        if not snapshot:
            log.write(Text("No inventory loaded."))
            return
        ctx = snapshot.ctx
        apps = snapshot.apps
        available = ctx.get("docker_nets") or []
        caddy_nets = ctx.get("caddy_nets") or []
        drivers = {n.name: n.driver for n in (ctx.get("network_infos") or [])}
        lines: List[Tuple[str, str]] = []

        def put(text: str, style: str = "") -> None:
            lines.append((text, style))

        put(f"Caddyfile: {ctx.get('caddyfile') or 'not found'}", "bold")
        if ctx.get("caddy_searched"):
            put("looked: " + "; ".join(ctx["caddy_searched"][:8]), "dim")
        put("AVAILABLE", "bold")
        if not available:
            put("  (none)", "yellow")
        for name in sorted(available):
            tag = " [caddy]" if name in caddy_nets else ""
            put(f"  - {name} {drivers.get(name, '')}{tag}")
        declared: Dict[str, Dict[str, Any]] = {}
        for app in apps:
            for key, net in (app.compose_networks or {}).items():
                eff = net.get("name") or key
                entry = declared.setdefault(eff, {
                    "external": net.get("external"), "services": [], "apps": []})
                entry["services"].extend(f"{app.name}/{s}"
                                         for s in (net.get("services") or []))
                if app.name not in entry["apps"]:
                    entry["apps"].append(app.name)
        put("DECLARED BY APPS", "bold")
        if not declared:
            put("  (none)", "yellow")
        for name in sorted(declared):
            entry = declared[name]
            missing = entry.get("external") and name not in available
            flag = " MISSING" if missing else " ok"
            put(f"  - {name} ({'external' if entry.get('external') else 'project'})"
                f"{flag}", "red" if missing else "green")
            put(f"      apps: {', '.join(entry['apps'])}", "dim")
            if entry["services"]:
                put("      services: " + ", ".join(entry["services"]), "dim")
            if missing:
                near = core.nearest_network(name, available, caddy_nets)
                fix = f"      docker network create {name}"
                if near:
                    fix += f"   or reuse '{near}'"
                put(fix, "yellow")
        put("MEMBERS", "bold")
        members: Dict[str, List[str]] = {}
        for app in apps:
            for ci in app.containers:
                for net in ci.networks:
                    members.setdefault(net, []).append(f"{app.name}/{ci.name}")
        if not members:
            put("  (no container networks)", "dim")
        for name in sorted(members):
            tag = " [caddy]" if name in caddy_nets else ""
            put(f"  - {name}{tag}: " + ", ".join(sorted(members[name])))
        out = Text()
        for i, (text, style) in enumerate(lines):
            if i:
                out.append("\n")
            out.append(text, style=style)
        log.write(out)

    def _render_volumes(self, app: Optional[Any]) -> None:
        table = self._q("#volumes", DataTable)
        table.clear()
        snapshot = self.snapshot
        if not snapshot:
            return
        rows = (snapshot.volumes_by_app.get(app.name, []) if app
                else snapshot.volumes)
        for row in rows:
            table.add_row(
                Text(row["volume"]), Text(row["container"]),
                Text(core.size_str(row["size"])),
                Text(row["engine"] or "-"),
                Text("yes" if row["ready"] else "no"),
                Text(", ".join(row["blockers"]) or "-"),
                key=f"{row['app']}/{row['container']}/{row['volume']}",
            )

    def _render_domains(self, app: Optional[Any]) -> None:
        table = self._q("#domains", DataTable)
        table.clear()
        snapshot = self.snapshot
        if not snapshot:
            return
        rows = (snapshot.domains_by_app.get(app.name, []) if app
                else snapshot.all_domains)
        for domain, container, state, caddy_net, key in rows:
            net_text = "-" if caddy_net is None else ("yes" if caddy_net else "no")
            table.add_row(Text(domain), Text(container), Text(state),
                          Text(net_text), key=key)

    def _render_git(self, app: Optional[Any]) -> None:
        view = self._q("#git", Static)
        if not app:
            view.update(Text("Select an app."))
            return
        git = app.git
        if not git:
            view.update(Text("Not a git checkout."))
            return
        dirty = ("unknown (not probed)" if git.get("dirty") is None
                 else f"{git.get('dirty')} changed file(s)")
        view.update(Text(
            f"remote : {core.display_url(git.get('remote') or '(no origin)')}\n"
            f"branch : {git.get('branch') or '?'}\n"
            f"commit : {git.get('commit') or '?'}\n"
            f"status : {dirty}\n"
            f"root   : {git.get('root') or '-'}\n"
            f"\nRun `g` for the opt-in remote probe (git ls-remote, 10s)."))

    # ---- operations -----------------------------------------------------
    def _begin_op(self, label: str) -> None:
        self.busy = True
        self._set_status(label + " …")
        self._log(f"▶ {label}")

    def _end_op(self, result: CliResult, label: str, refresh_after: bool) -> None:
        self.busy = False
        # A finished command must not leave the keyboard without a live focus
        # target; that is indistinguishable from a frozen app.
        try:
            if len(self.screen_stack) == 1:
                focus = self.focused
                if (focus is None or not getattr(focus, "is_mounted", False)
                        or getattr(focus, "screen", None) is not self.screen):
                    self._q("#apps", DataTable).focus()
        except Exception:  # noqa: BLE001
            pass
        if result.timed_out:
            self._log(core.problem_text(
                f"{label} timed out",
                fields=[("command", core.PROG + " " + " ".join(result.argv))],
                cause=f"command_timeout={core.COMMAND_TIMEOUT}s",
                fixes=["increase command_timeout in Settings or retry"]))
            self.notify(f"{label}: timed out", severity="error")
        elif result.canceled:
            self._log(f"■ {label} canceled")
            self.notify(f"{label}: canceled", severity="warning")
        elif result.rc != 0:
            self._log(core.problem_text(
                f"{label} failed (exit {result.rc})",
                fields=[("command", core.PROG + " " + " ".join(result.argv))],
                fixes=["read the log above",
                       "press d for doctor or r to refresh"]))
            self.notify(f"{label}: failed (exit {result.rc})", severity="error")
        else:
            self._log(f"✔ {label} completed")
            self.notify(f"{label}: done", severity="information")
        self._set_status(f"{label} finished")
        if refresh_after and result.rc == 0 and not result.canceled:
            self.refresh_data()

    @work(thread=True, group="cli", exclusive=True)
    def _run_cli_worker(self, argv: List[str], label: str,
                        refresh_after: bool) -> None:
        self.call_from_thread(self._begin_op, label)
        try:
            result = self.runner.run(
                argv, lambda line: self.call_from_thread(self._log, line))
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(self._log, exception_card(exc))
            result = CliResult(argv=argv, rc=1)
        self.call_from_thread(self._end_op, result, label, refresh_after)

    def _run_command(self, argv: List[str], label: str,
                     refresh_after: bool = False) -> None:
        self._log("$ " + core.PROG + " " + " ".join(core.shq(x) for x in argv))
        self._run_cli_worker(argv, label, refresh_after)

    def _confirm_then_run(self, argv: List[str], label: str,
                          danger: bool = True,
                          require_text: Optional[str] = None,
                          extra: str = "") -> None:
        body = (core.PROG + " " + " ".join(core.shq(x) for x in argv)
                + "\n\nThis is the Apply step; it can change files/data."
                + (extra or ""))
        body = core.redact_secrets(body)
        self.push_screen(
            ConfirmScreen(f"Confirm {label}", body, default=False,
                          danger=danger, require_text=require_text),
            lambda ok: self._run_command(argv, label, True) if ok else None)

    def action_cancel(self) -> None:
        if self.runner.is_running:
            self.runner.cancel()
            self._log("requested cancel of the running command")
            self.notify("cancel requested", severity="warning")
        else:
            self._log("nothing is running")

    # ---- actions --------------------------------------------------------
    def _typing(self) -> bool:
        widget = self.focused
        if not isinstance(widget, (Input, Select)):
            return False
        try:
            return bool(widget.is_mounted) and widget.screen is self.screen
        except Exception:  # noqa: BLE001
            return bool(getattr(widget, "is_mounted", False))

    def action_refresh(self) -> None:
        if self._typing():
            return
        self.refresh_data()

    def action_doctor(self) -> None:
        if self._typing():
            return
        app = self._selected_app()
        argv = build_doctor_cmd(app.name if app else None)
        self._run_command(argv, "doctor", False)

    def action_git_probe(self) -> None:
        if self._typing():
            return
        app = self._selected_app()
        if not app:
            self.notify("select an app first", severity="warning")
            return
        self._run_command(build_doctor_cmd(app.name, check_git=True),
                          "doctor --check-git", False)

    def action_add_network(self) -> None:
        if self._typing():
            return
        app = self._selected_app()
        if not app or not self.snapshot:
            self.notify("select an app first", severity="warning")
            return
        ctx = self.snapshot.ctx
        available = list(ctx.get("docker_nets") or [])
        caddy_nets = list(ctx.get("caddy_nets") or [])
        status = "exists" if core.DEFAULT_NET in available else "missing"
        nearest = core.nearest_network(core.DEFAULT_NET, available, caddy_nets)

        def done(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            try:
                argv = build_add_network_cmd(app.name, result["mode"],
                                             result["network"],
                                             bool(result["apply"]))
            except ValueError as exc:
                self.notify(str(exc), severity="error")
                return
            self._run_command(argv, "add-network", bool(result["apply"]))

        self.push_screen(AddNetworkScreen(app.name, status, available,
                                          nearest, caddy_nets), done)

    def action_migrate(self) -> None:
        if self._typing():
            return
        app = self._selected_app()
        if not app:
            self.notify("select an app first", severity="warning")
            return
        vols: List[Tuple[str, str, str]] = []
        for ci in app.containers:
            for vol, target in ci.named_volumes:
                vols.append((f"{ci.name}|{vol}",
                             f"{ci.name} · {vol} · {target}",
                             os.path.join(core.STD_DATA_ROOT, app.name, ci.name)))
        if not vols:
            self.notify("this app has no named volumes", severity="warning")
            return
        default_target = os.path.join(core.STD_DATA_ROOT, app.name,
                                      app.containers[0].name)

        def done(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            argv = build_migrate_cmd(app.name, result["container"],
                                     result["volume"], result["target"],
                                     result["verify"], bool(result["apply"]))
            if result["apply"]:
                self._confirm_then_run(argv, "migrate volume", danger=True)
            else:
                self._run_command(argv, "migrate volume", False)

        self.push_screen(MigrateScreen(app, vols, default_target), done)

    def action_export(self) -> None:
        if self._typing():
            return
        app = self._selected_app()
        if not app:
            self.notify("select an app first", severity="warning")
            return

        def done(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            argv = build_export_cmd(app.name, result["out"], result["verify"],
                                    result["stop"], result["no_env"],
                                    result["with_git"], bool(result["apply"]))
            self._run_command(argv, "export", bool(result["apply"]))

        self.push_screen(ExportScreen(app.name, os.getcwd()), done)

    def action_import_(self) -> None:
        if self._typing():
            return

        def done(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            bundle = result["bundle"]
            dns = bool(result.get("dns", True))
            if not result["apply"]:
                argv = build_import_cmd(bundle, result["rename"],
                                        result["start"], False, dns=dns)
                self._run_command(argv, "import preview", False)
                return
            self._precheck_import(bundle, result)

        screen = ImportScreen([], scanning=True)
        self.push_screen(screen, done)
        self._discover_bundles(screen)

    @work(thread=True, group="bundle-info", exclusive=True)
    def describe_bundle(self, screen: ImportScreen, path: str, seq: int) -> None:
        """Read a bundle manifest off the UI thread and fill the picker."""
        try:
            text = screen._describe(path)
        except Exception:  # noqa: BLE001
            text = "cannot read the bundle manifest"
        try:
            self.call_from_thread(screen.set_info, path, seq, text)
        except Exception:  # noqa: BLE001 - dialog may have been closed
            pass

    @work(thread=True, group="import-check", exclusive=True)
    def _precheck_import(self, bundle: str, result: Dict[str, Any]) -> None:
        """Read/validate the manifest before opening the confirm dialog."""
        self.call_from_thread(self._log, f"reading {bundle} ...")
        self.call_from_thread(self.notify, "reading the bundle manifest…",
                              severity="information")
        try:
            manifest, problems, _legacy = core.read_bundle_manifest(bundle)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(self._log, exception_card(exc))
            self.call_from_thread(self.notify, "cannot read the bundle manifest",
                                  severity="error")
            return
        if manifest is None or problems:
            self.call_from_thread(self._log, core.problem_text(
                "refusing this bundle",
                fields=[("bundle", bundle)], notes=problems or ["unreadable"]))
            self.call_from_thread(self.notify, "bundle refused; see the log",
                                  severity="error")
            return
        argv = build_import_cmd(bundle, result["rename"], result["start"], True,
                                dns=bool(result.get("dns", True)))
        target = result["rename"] or manifest.get("app") or ""
        extra = ""
        if result.get("dns", True) and manifest.get("domains"):
            extra = (
                "\n\nCloudflare DNS: after the files are restored, the imported "
                "domains are re-pointed at this VPS when CLOUDFLARE_API_TOKEN or "
                "~/.cloudflarekey is available. " + core.PROG + " import --dry-run "
                "prints the exact plan first; untick the DNS box to skip.")
        self.call_from_thread(self._confirm_then_run, argv, "import", True,
                              target, extra)

    @work(thread=True, group="bundles", exclusive=True)
    def _discover_bundles(self, screen: ImportScreen) -> None:
        """Scan for bundles off the UI thread; the dialog opens immediately."""
        try:
            bundles = core.discover_bundles()
        except Exception:  # noqa: BLE001 - a picker is a convenience, not a gate
            bundles = []
        try:
            self.call_from_thread(screen.set_bundles, bundles)
        except Exception:  # noqa: BLE001 - dialog may have been closed
            pass

    def action_fix(self) -> None:
        if self._typing():
            return
        if not self.snapshot:
            self.notify("refresh first", severity="warning")
            return
        app = self._selected_app()
        self._prepare_fix(app.name if app else None)

    @work(thread=True, group="fix", exclusive=True)
    def _prepare_fix(self, app_name: Optional[str]) -> None:
        try:
            apps = ([a for a in self.snapshot.apps if a.name == app_name]
                    if app_name else list(self.snapshot.apps))
            items = core.collect_fixables(apps)
        except Exception as exc:  # noqa: BLE001
            self.call_from_thread(self._log, exception_card(exc))
            self.call_from_thread(self.notify, "cannot collect fixable items",
                                  severity="error")
            return
        if not items:
            self.call_from_thread(self.notify, "nothing to fix",
                                  severity="information")
            return
        self.call_from_thread(self._open_fix, app_name, items)

    def _open_fix(self, app_name: Optional[str],
                  items: List[Dict[str, Any]]) -> None:
        def done(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            argv = build_fix_cmd(app_name, bool(result["apply"]))
            if result["apply"]:
                self._confirm_then_run(argv, "fix --fix-all", danger=True)
            else:
                self._run_command(argv, "fix preview", False)

        self.push_screen(FixScreen(app_name, items), done)

    def action_settings(self) -> None:
        if self._typing():
            return

        def done(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            self.config = dict(result["config"])
            self.config_path = result["path"]
            core.apply_config(self.config)
            if not self._caddy_root_cli:
                # Let config/CADDY_ROOT_DEFAULT + auto-detection decide, so a
                # cleared or changed Caddy root takes effect immediately.
                self.caddy_root = None
            self._no_apps_prompted = False
            self._caddy_prompted = False
            self._missing_apps_prompted.clear()
            if hasattr(self.runner, "global_args"):
                self.runner.global_args = self._global_args()
            self._apply_theme(self.config.get("theme") or "textual-dark")
            self._apply_log_height(self.config.get("log_height"))
            try:
                self._q("#log", RichLog).max_lines = int(
                    self.config.get("log_lines") or 5000)
            except Exception:  # noqa: BLE001
                pass
            self._log(f"settings saved to {self.config_path}")
            self.refresh_data()

        self.push_screen(SettingsScreen(self.config, self.config_path), done)

    def action_help(self) -> None:
        if self._typing():
            return
        self.push_screen(HelpScreen())

    def action_palette(self) -> None:
        if self._typing():
            return

        def done(result: Optional[Dict[str, Any]]) -> None:
            if not result:
                return
            try:
                argv = build_palette_cmd(result["sub"], result["args"],
                                         bool(result["dry"]),
                                         apply=not bool(result["dry"]))
            except ValueError as exc:
                self.notify(str(exc), severity="error")
                return
            if result["dry"]:
                self._run_command(argv, f"preview {result['sub']}", False)
            else:
                self._confirm_then_run(argv, result["sub"], danger=True)

        self.push_screen(CommandPaletteScreen(core.DRY_RUN_DEFAULT), done)

    def action_toggle_problems(self) -> None:
        if self._typing():
            return
        self.mode = "all" if self.mode == "problems" else "problems"
        self._populate_apps()
        self._set_status(f"filter: {self.mode}")

    def action_toggle_running(self) -> None:
        if self._typing():
            return
        self.mode = "all" if self.mode == "running" else "running"
        self._populate_apps()
        self._set_status(f"filter: {self.mode}")

    def action_toggle_stopped(self) -> None:
        if self._typing():
            return
        self.mode = "all" if self.mode == "stopped" else "stopped"
        self._populate_apps()
        self._set_status(f"filter: {self.mode}")

    def action_sort(self) -> None:
        if self._typing():
            return
        names = ["name", "state", "severity"]
        self.sort_mode = (self.sort_mode + 1) % len(names)
        self._populate_apps()
        self._set_status(f"sort: {names[self.sort_mode]}")

    def action_copy_fix(self) -> None:
        if self._typing():
            return
        app = self._selected_app()
        if not app or not self.snapshot:
            return
        mine = self.snapshot.issue_by_app.get(app.name, [])
        if not mine:
            self.notify("no issue to copy", severity="information")
            return
        first = mine[0]
        self.copy_to_clipboard(safe_text(first.hint or first.msg))
        self.notify("fix copied to clipboard")

    def action_copy_log(self) -> None:
        if self._typing():
            return
        self.copy_to_clipboard("\n".join(self.log_history))
        self.notify("log copied to clipboard")

    def action_theme(self) -> None:
        if self._typing():
            return
        self._apply_theme("textual-light" if self.theme == "textual-dark"
                          else "textual-dark")
        self._set_status(f"theme: {self.theme}")

    def _apply_theme(self, name: str) -> None:
        try:
            self.theme = name
        except Exception:  # noqa: BLE001
            self.theme = "textual-dark"

    def action_filter(self) -> None:
        self._q("#filter", Input).focus()

    def action_quit(self) -> None:
        if self._typing():
            return
        if self.runner.is_running:
            self.push_screen(
                ConfirmScreen("Quit while a command is running?",
                              "The child process will be canceled.",
                              default=False, danger=True),
                lambda ok: self.exit() if ok else None)
        else:
            self.exit()

    # ---- error state ----------------------------------------------------
    def _show_error_state(self, card: str) -> None:
        self._detail_cache.clear()
        self._app_order = []
        self._app_row_sig = {}
        self.selected_name = None
        self._q("#apps", DataTable).clear()
        self._q("#containers", DataTable).clear()
        self._q("#volumes", DataTable).clear()
        self._q("#domains", DataTable).clear()
        self._update_detail()
        self._q("#overview", Static).update(Text(card))
        issues = self._q("#issues", RichLog)
        issues.clear()
        issues.write(Text(card))
        self._q("#git", Static).update(Text("no data"))


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="deploy-tools-tui.py",
        description="Textual TUI for deploy-tools (optional; CLI is the core).")
    ap.add_argument("--caddy-root", default=None)
    ap.add_argument("--services-dir", action="append", default=[],
                    dest="extra_services_dir")
    ap.add_argument("--config", default=None)
    ap.add_argument("--no-config", dest="no_config", action="store_true")
    ap.add_argument("--no-audit", dest="no_audit", action="store_true")
    ap.add_argument("--data-root", dest="data_root_override", default=None)
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args()
    if args.version:
        print(f"deploy-tools-tui · Textual {getattr(textual, '__version__', '?')} · "
              f"core {core.PROG}")
        return 0
    cfg, problems = core.load_config(args.config,
                                     use_config=not args.no_config)
    if args.data_root_override:
        cfg["data_root"] = args.data_root_override
    if args.no_audit:
        cfg["audit_log"] = False
    core.apply_config(cfg)
    app = InventoryApp(
        config=cfg, config_path=core.CONFIG_PATH, config_problems=problems,
        caddy_root=args.caddy_root, extra_roots=args.extra_services_dir,
        no_config=args.no_config, no_audit=args.no_audit,
        data_root_override=args.data_root_override,
    )
    try:
        app.run()
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001
        print(exception_card(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
