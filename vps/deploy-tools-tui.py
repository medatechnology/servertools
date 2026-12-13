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
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
CORE_PATH = os.path.join(HERE, "deploy-tools.py")


def _load_core():
    if not os.path.isfile(CORE_PATH):
        print(f"✘ deploy-tools.py not found next to this file: {CORE_PATH}", file=sys.stderr)
        raise SystemExit(2)
    spec = importlib.util.spec_from_file_location("deploy_tools_core", CORE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["deploy_tools_core"] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    # The core uses PROG in copy-paste hints; when imported by the TUI,
    # sys.argv[0] is the TUI, so restore the CLI name.
    module.PROG = os.path.basename(CORE_PATH)
    return module


core = _load_core()

TEXTUAL_HELP = (
    "✘ the Textual UI framework is not available\n"
    "  needed : textual 8.2.x (Python >= 3.9)\n"
    "  fix    : python3 -m pip install -r requirements-tui.txt\n"
    "  or keep using the CLI: python3 deploy-tools.py --help"
)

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
    from textual.widgets.data_table import RowKey
except ImportError:
    print(TEXTUAL_HELP, file=sys.stderr)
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
    if include_git:
        for app in apps:
            app.git = core.git_info(app.service_root, include_status=False)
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
                     apply: bool) -> List[str]:
    argv = ["import", bundle]
    if rename:
        argv += ["--rename", rename]
    if start:
        argv.append("--start")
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
        if event.button.id == "cancel":
            self.dismiss(None)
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

    def action_cancel(self) -> None:
        self.dismiss(None)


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
        if event.button.id == "cancel":
            self.dismiss(None)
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

    def action_cancel(self) -> None:
        self.dismiss(None)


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
        if event.button.id == "cancel":
            self.dismiss(None)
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

    def action_cancel(self) -> None:
        self.dismiss(None)


class ImportScreen(FocusModal):
    FOCUS_ID = "#bundle"
    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, bundles: Optional[List[Dict[str, Any]]] = None,
                 scanning: bool = False):
        super().__init__()
        self.bundles = list(bundles or [])
        self.scanning = scanning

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
            yield Static(Text("Import a bundle (restore)"), classes="title",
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
            with Horizontal(classes="buttons"):
                yield Button("Preview", id="dry", variant="primary")
                yield Button("Apply", id="apply")
                yield Button("Cancel", id="cancel")

    def _update_info(self, path: str) -> None:
        try:
            self.query_one("#bundle-info", Static).update(
                Text(self._describe(path), markup=False))
        except Exception:  # noqa: BLE001
            pass

    def set_bundles(self, bundles: List[Dict[str, Any]]) -> None:
        """Called from the discovery worker; safe if the dialog is gone."""
        if not getattr(self, "is_mounted", False):
            return
        self.bundles = list(bundles or [])
        self.scanning = False
        try:
            self.query_one("#bundle-select", Select).set_options(self._options())
        except Exception:  # noqa: BLE001
            pass
        first = self.bundles[0]["path"] if len(self.bundles) == 1 else ""
        if first:
            try:
                self.query_one("#bundle", Input).value = first
            except Exception:  # noqa: BLE001
                pass
        self._update_info(first)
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
        self._update_info(str(value))

    def on_mount(self) -> None:
        super().on_mount()
        if self.scanning:
            self._update_info("")
            return
        first = self.bundles[0]["path"] if len(self.bundles) == 1 else ""
        if first:
            try:
                self.query_one("#bundle", Input).value = first
            except Exception:  # noqa: BLE001
                pass
        self._update_info(first)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self.dismiss(None)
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
            self._update_info(bundle)
            self.app.notify("that bundle file does not exist", severity="error")
            return
        self.dismiss({
            "bundle": os.path.abspath(bundle),
            "rename": self.query_one("#rename", Input).value.strip() or None,
            "start": self.query_one("#start", Checkbox).value,
            "apply": event.button.id == "apply",
        })

    def action_cancel(self) -> None:
        self.dismiss(None)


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
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        self.dismiss({"apply": event.button.id == "apply"})

    def action_cancel(self) -> None:
        self.dismiss(None)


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
        if event.button.id == "cancel":
            self.dismiss(None)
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

    def action_cancel(self) -> None:
        self.dismiss(None)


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
  e  backup: pack this app into one .tar.gz bundle
  i  import: pick a bundle and restore it on this host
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
  Backup/Restore     one file carries compose + data + caddy site. Restore finds
                     bundles in /opt/docker/backup, ~/bundles and the cwd.
  Repair (f)         walks the drift it detected, one item at a time. Preview
                     runs the same command with --dry-run; Apply asks again.

SAFETY
  Every mutation starts as a dry run. Apply is a second, explicit confirmation.
  Restore additionally asks you to type the app name. Data destinations are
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
        if event.button.id == "cancel":
            self.dismiss(None)
            return
        sub = self.query_one("#sub", Select).value
        self.dismiss({
            "sub": str(sub),
            "args": self.query_one("#args", Input).value,
            "dry": self.query_one("#dry", Checkbox).value,
        })

    def action_cancel(self) -> None:
        self.dismiss(None)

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
        Binding("e", "export", "Backup"),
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
                 data_root_override: Optional[str] = None):
        super().__init__()
        self.loader = loader or default_loader
        self.config = dict(config or core.CONFIG_DEFAULTS)
        self.config_path = config_path or core.CONFIG_PATH
        self.config_problems = list(config_problems or [])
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
            self.query_one("#apps", DataTable).focus()
        except Exception:  # noqa: BLE001
            pass

    def on_click(self, event: Any) -> None:
        """A click on the main background recovers keyboard focus."""
        try:
            if len(self.screen_stack) != 1:
                return
            if getattr(event, "widget", None) is self:
                self.query_one("#apps", DataTable).focus()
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
                self.query_one("#apps", DataTable).focus()
        except Exception:  # noqa: BLE001
            pass

    def _setup_tables(self) -> None:
        apps = self.query_one("#apps", DataTable)
        apps.add_columns("App", "State", "Containers", "Issues", "Root")
        containers = self.query_one("#containers", DataTable)
        containers.add_columns("Name", "Service", "Image", "State", "Health",
                                 "Ports", "Networks")
        volumes = self.query_one("#volumes", DataTable)
        volumes.add_columns("Volume", "Container", "Size", "Engine", "Ready",
                            "Blockers")
        domains = self.query_one("#domains", DataTable)
        domains.add_columns("Domain", "Container", "State", "Caddy net")

    # ---- data loading ---------------------------------------------------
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
        self.stale = False
        self.error_text = ""
        self.last_loaded = snapshot.loaded_at or time.time()
        self.busy = False
        if not self.small_terminal:
            self._set_banner("")
        self._update_health()
        self._populate_apps(select_name=self.selected_name)
        err = sum(1 for i in snapshot.issues if i.sev == "err")
        warn = sum(1 for i in snapshot.issues if i.sev == "warn")
        took = f" in {elapsed:.2f}s" if elapsed else ""
        self._set_status(f"refreshed {time.strftime('%H:%M:%S')}{took} · "
                         f"{len(snapshot.apps)} apps · {err} err · {warn} warn")
        self._log(f"refresh: {len(snapshot.apps)} apps, {err} err, {warn} warn{took}")
        if not snapshot.apps and not self.small_terminal:
            roots = snapshot.ctx.get("services_roots") or []
            self._set_banner(
                "No apps found. Scanned: " + (", ".join(roots) or "(none)") +
                " — press s to add a service root, or run `search`.", False)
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
        self.notify("refresh failed; see the log", severity="error")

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
            self.query_one("#health", Static).update(
                Text("docker: unreachable · no inventory loaded"))
            return
        ctx = self.snapshot.ctx
        health = ctx.get("docker_health") or {}
        err = sum(1 for i in self.snapshot.issues if i.sev == "err")
        warn = sum(1 for i in self.snapshot.issues if i.sev == "warn")
        caddy = ctx.get("caddyfile") or "not found"
        prefix = "STALE · " if self.stale else ""
        self.query_one("#health", Static).update(Text(
            f"{prefix}docker {health.get('server') or '?'} · "
            f"compose {health.get('compose') or '?'} · "
            f"caddy {caddy} · {len(self.snapshot.apps)} apps · "
            f"{err} err · {warn} warn"))

    def _set_banner(self, text: str, error: bool = False) -> None:
        banner = self.query_one("#banner", Static)
        if not text:
            banner.display = False
            return
        banner.display = True
        banner.update(Text(text, style="bold red" if error else "bold yellow"))

    def _set_status(self, text: str) -> None:
        self.query_one("#status", Static).update(Text(short(text, 180)))

    def _apply_log_height(self, height: Any = None) -> None:
        try:
            pct = int(height if height is not None
                      else self.config.get("log_height", 50))
        except (TypeError, ValueError):
            pct = 50
        self.log_height = max(10, min(90, pct))
        try:
            self.query_one("#log", RichLog).styles.height = f"{self.log_height}%"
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
        for line in text.splitlines() or [""]:
            entry = f"[{stamp}] {line}"
            self.log_history.append(entry)
            self.query_one("#log", RichLog).write(Text(entry))
        cap = max(100, int(core.LOG_LINES))
        if len(self.log_history) > cap:
            self.log_history = self.log_history[-cap:]

    # ---- app table ------------------------------------------------------
    def _filtered_apps(self) -> List[Any]:
        if not self.snapshot:
            return []
        apps = list(self.snapshot.apps)
        text = self.filter_text.strip().lower()
        if self.mode == "problems":
            bad = {i.app for i in self.snapshot.issues}
            apps = [a for a in apps if a.name in bad or a.flags]
        elif self.mode == "running":
            apps = [a for a in apps if a.group == "RUNNING"]
        elif self.mode == "stopped":
            apps = [a for a in apps if a.group != "RUNNING"]
        if text:
            apps = [a for a in apps
                    if text in a.name.lower()
                    or text in (a.label or "").lower()
                    or text in (a.state or "").lower()
                    or text in (a.service_root or "").lower()
                    or any(text in d.lower() for d in (a.domains or []))]
        if self.sort_mode == 1:
            order = {"RUNNING": 0, "BROKEN": 1, "NOT RUNNING": 2,
                     "DISABLED": 3, "UNMANAGED": 4}
            apps.sort(key=lambda a: (order.get(a.group, 9), a.label.lower()))
        elif self.sort_mode == 2:
            def sev(a):
                mine = [i for i in self.snapshot.issues if i.app == a.name]
                return (0 if any(i.sev == "err" for i in mine) else
                        1 if mine else 2, a.label.lower())
            apps.sort(key=sev)
        else:
            apps.sort(key=lambda a: a.label.lower())
        return apps

    def _populate_apps(self, select_name: Optional[str] = None) -> None:
        table = self.query_one("#apps", DataTable)
        table.clear()
        apps = self._filtered_apps()
        if select_name:
            self.selected_name = select_name
        for app in apps:
            mine = [i for i in (self.snapshot.issues if self.snapshot else [])
                    if i.app == app.name]
            err = sum(1 for i in mine if i.sev == "err")
            warn = sum(1 for i in mine if i.sev == "warn")
            issue_cell = Text()
            if err:
                issue_cell.append(f"{err} ✘", style="bold red")
            if warn:
                issue_cell.append(("  " if err else "") + f"{warn} ⚠",
                                  style="bold yellow")
            if not err and not warn:
                issue_cell.append("·", style="dim")
            table.add_row(
                Text(app.label or app.name),
                Text(app.state),
                Text(str(len(app.containers))),
                issue_cell,
                Text(short(app.service_root or "-", 60)),
                key=app.name,
            )
        visible = {a.name for a in apps}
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
        self._update_detail()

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

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "apps" and event.row_key.value:
            self.selected_name = str(event.row_key.value)
            self._update_detail(only_active=True)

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
            self.query_one("#apps", DataTable).focus()

    # ---- detail views ---------------------------------------------------
    def _active_tab(self) -> str:
        try:
            return str(self.query_one("#tabs", TabbedContent).active or "")
        except Exception:  # noqa: BLE001
            return ""

    def _update_detail(self, only_active: bool = False) -> None:
        # A queued row-highlight can arrive while the screen is shutting down.
        try:
            self.query_one("#overview", Static)
        except Exception:  # noqa: BLE001
            return
        app = self._selected_app()
        if not only_active:
            self._render_overview(app)
            self._render_containers(app)
            self._render_issues(app)
            self._render_networks()
            self._render_volumes(app)
            self._render_domains(app)
            self._render_git(app)
            return
        # Moving the cursor only needs the visible tab; rendering all seven
        # tabs on every keystroke is what made the app feel sluggish.
        renderers = {
            "tab-overview": lambda: self._render_overview(app),
            "tab-containers": lambda: self._render_containers(app),
            "tab-issues": lambda: self._render_issues(app),
            "tab-networks": lambda: self._render_networks(),
            "tab-volumes": lambda: self._render_volumes(app),
            "tab-domains": lambda: self._render_domains(app),
            "tab-git": lambda: self._render_git(app),
        }
        renderer = renderers.get(self._active_tab())
        if renderer:
            renderer()

    def on_tabbed_content_tab_activated(self, event: Any) -> None:
        self._update_detail(only_active=True)

    def _render_overview(self, app: Optional[Any]) -> None:
        view = self.query_one("#overview", Static)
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
        table = self.query_one("#containers", DataTable)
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

    def _write_issue(self, issue: Any) -> None:
        log = self.query_one("#issues", RichLog)
        line = Text()
        mark = "✘" if issue.sev == "err" else "⚠"
        line.append(f"{mark} {issue.code}", style="bold red" if issue.sev == "err"
                    else "bold yellow")
        line.append(f"  {issue.msg}")
        log.write(line)
        if issue.hint:
            for hl in safe_text(issue.hint).splitlines():
                log.write(Text(f"   → {hl}", style="dim"))
        if issue.detail:
            for dl in safe_text(issue.detail).splitlines():
                log.write(Text(f"     {dl}", style="dim"))

    def _render_issues(self, app: Optional[Any]) -> None:
        log = self.query_one("#issues", RichLog)
        log.clear()
        if not self.snapshot:
            log.write(Text("No inventory loaded."))
            return
        host = [i for i in self.snapshot.issues if i.app == "-"]
        if host:
            log.write(Text("HOST / CADDY", style="bold"))
            for issue in host:
                self._write_issue(issue)
        if not app:
            log.write(Text("Select an app to see its issues.", style="dim"))
            return
        mine = [i for i in self.snapshot.issues if i.app == app.name]
        if not mine:
            log.write(Text(f"No issues for {app.name}.", style="green"))
        for issue in mine:
            self._write_issue(issue)

    def _render_networks(self) -> None:
        log = self.query_one("#networks", RichLog)
        log.clear()
        if not self.snapshot:
            log.write(Text("No inventory loaded."))
            return
        ctx = self.snapshot.ctx
        apps = self.snapshot.apps
        available = ctx.get("docker_nets") or []
        caddy_nets = ctx.get("caddy_nets") or []
        drivers = {n.name: n.driver for n in (ctx.get("network_infos") or [])}
        log.write(Text(f"Caddyfile: {ctx.get('caddyfile') or 'not found'}",
                       style="bold"))
        if ctx.get("caddy_searched"):
            log.write(Text("looked: " + "; ".join(ctx["caddy_searched"][:8]),
                           style="dim"))
        log.write(Text("AVAILABLE", style="bold"))
        if not available:
            log.write(Text("  (none)", style="yellow"))
        for name in sorted(available):
            tag = " [caddy]" if name in caddy_nets else ""
            log.write(Text(f"  - {name} {drivers.get(name, '')}{tag}"))
        declared: Dict[str, Dict[str, Any]] = {}
        for app in apps:
            for key, net in (app.compose_networks or {}).items():
                eff = net.get("name") or key
                entry = declared.setdefault(eff, {"external": net.get("external"),
                                                  "services": [], "apps": []})
                entry["services"].extend(f"{app.name}/{s}"
                                         for s in (net.get("services") or []))
                if app.name not in entry["apps"]:
                    entry["apps"].append(app.name)
        log.write(Text("DECLARED BY APPS", style="bold"))
        if not declared:
            log.write(Text("  (none)", style="yellow"))
        for name in sorted(declared):
            entry = declared[name]
            missing = entry.get("external") and name not in available
            flag = " MISSING" if missing else " ok"
            log.write(Text(f"  - {name} ({'external' if entry.get('external') else 'project'}){flag}",
                           style="red" if missing else "green"))
            log.write(Text(f"      apps: {', '.join(entry['apps'])}", style="dim"))
            if entry["services"]:
                log.write(Text("      services: " + ", ".join(entry["services"]),
                               style="dim"))
            if missing:
                near = core.nearest_network(name, available, caddy_nets)
                fix = f"      docker network create {name}"
                if near:
                    fix += f"   or reuse '{near}'"
                log.write(Text(fix, style="yellow"))
        log.write(Text("MEMBERS", style="bold"))
        members: Dict[str, List[str]] = {}
        for app in apps:
            for ci in app.containers:
                for net in ci.networks:
                    members.setdefault(net, []).append(f"{app.name}/{ci.name}")
        if not members:
            log.write(Text("  (no container networks)", style="dim"))
        for name in sorted(members):
            tag = " [caddy]" if name in caddy_nets else ""
            log.write(Text(f"  - {name}{tag}: " + ", ".join(sorted(members[name]))))

    def _render_volumes(self, app: Optional[Any]) -> None:
        table = self.query_one("#volumes", DataTable)
        table.clear()
        if not self.snapshot:
            return
        rows = [r for r in self.snapshot.volumes if not app or r["app"] == app.name]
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
        table = self.query_one("#domains", DataTable)
        table.clear()
        if not self.snapshot:
            return
        apps = [app] if app else self.snapshot.apps
        for a in apps:
            for ci in a.containers:
                for domain in ci.domains:
                    table.add_row(
                        Text(domain), Text(ci.name), Text(ci.state),
                        Text("yes" if core.DEFAULT_NET in ci.networks else "no"),
                        key=f"{ci.name}/{domain}")
            for domain in a.domains:
                if not any(ci.domains and domain in ci.domains for ci in a.containers):
                    table.add_row(Text(domain), Text("(no container)"),
                                  Text(a.state), Text("-"),
                                  key=f"{a.name}/{domain}")

    def _render_git(self, app: Optional[Any]) -> None:
        view = self.query_one("#git", Static)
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
                    self.query_one("#apps", DataTable).focus()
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
                          require_text: Optional[str] = None) -> None:
        body = (core.PROG + " " + " ".join(core.shq(x) for x in argv)
                + "\n\nThis is the Apply step; it can change files/data.")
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
            argv = build_import_cmd(bundle, result["rename"],
                                    result["start"], bool(result["apply"]))
            if not result["apply"]:
                self._run_command(argv, "import preview", False)
                return
            try:
                manifest, problems, _legacy = core.read_bundle_manifest(bundle)
            except Exception as exc:  # noqa: BLE001
                self._log(exception_card(exc))
                self.notify("cannot read the bundle manifest", severity="error")
                return
            if manifest is None or problems:
                self._log(core.problem_text(
                    "refusing this bundle",
                    fields=[("bundle", bundle)], notes=problems or ["unreadable"]))
                self.notify("bundle refused; see the log", severity="error")
                return
            target = result["rename"] or manifest.get("app") or ""
            self._confirm_then_run(argv, "import", danger=True,
                                   require_text=target)

        screen = ImportScreen([], scanning=True)
        self.push_screen(screen, done)
        self._discover_bundles(screen)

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
            if hasattr(self.runner, "global_args"):
                self.runner.global_args = self._global_args()
            self._apply_theme(self.config.get("theme") or "textual-dark")
            self._apply_log_height(self.config.get("log_height"))
            try:
                self.query_one("#log", RichLog).max_lines = int(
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
        mine = [i for i in self.snapshot.issues if i.app == app.name]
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
        self.query_one("#filter", Input).focus()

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
        self.selected_name = None
        self.query_one("#apps", DataTable).clear()
        self.query_one("#containers", DataTable).clear()
        self.query_one("#volumes", DataTable).clear()
        self.query_one("#domains", DataTable).clear()
        self._update_detail()
        self.query_one("#overview", Static).update(Text(card))
        issues = self.query_one("#issues", RichLog)
        issues.clear()
        issues.write(Text(card))
        self.query_one("#git", Static).update(Text("no data"))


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
