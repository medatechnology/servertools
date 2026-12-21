#!/usr/bin/env python3
"""Headless tests for deploy-tools-tui.py.

Run:
    python3 -m pip install -r requirements-tui.txt
    python3 deploy-tools-tui-check.py

No Docker daemon is required: a fake loader supplies inventory and a fake
runner records the exact CLI argv. The actual CLI runner is exercised only with
`search`, which needs no daemon.
"""
import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from typing import List

HERE = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.join(HERE, ".tui-libs")
if os.path.isdir(LIB):
    sys.path.insert(0, LIB)

TUI_PATH = os.path.join(HERE, "deploy-tools-tui.py")
fails = []
TMPROOT = os.path.join(HERE, ".tui-test-tmp")


def mkdtemp() -> str:
    os.makedirs(TMPROOT, exist_ok=True)
    path = os.path.join(TMPROOT, "t-" + uuid.uuid4().hex[:10])
    os.makedirs(path)
    return path


def check(name, cond, detail=""):
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        fails.append(name)


for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

try:
    spec = importlib.util.spec_from_file_location("deploy_tools_tui", TUI_PATH)
    tui = importlib.util.module_from_spec(spec)
    sys.modules["deploy_tools_tui"] = tui
    spec.loader.exec_module(tui)
except Exception as exc:  # noqa: BLE001
    print(f"cannot load {TUI_PATH}: {exc}")
    print("install first: python3 -m pip install -r requirements-tui.txt")
    raise SystemExit(1)

core = tui.core


def snap() -> "tui.Snapshot":
    ci = core.ContainerInfo(
        name="shop_fe_prod", service="fe", image="nginx:1.27",
        state="running", status_text="running",
        ports=["0.0.0.0:8080->80/tcp"], networks=["caddy_net"],
        domains=["shop.example.com"], health="healthy",
        named_volumes=[("shop_pg", "/var/lib/postgresql/data")],
    )
    app = core.AppInfo(
        name="shop", service_root="/opt/docker/shop",
        compose_file="/opt/docker/shop/compose.yml", project_name="shop",
        containers=[ci], domains=["shop.example.com"], state="RUNNING",
        networks=["caddy_net", "backend"],
    )
    app.compose_networks = {
        "caddy_net": {"key": "caddy_net", "name": "caddy_net",
                      "external": True, "services": ["fe"]},
        "backend": {"key": "backend", "name": "backend",
                    "external": False, "services": ["fe"]},
    }
    app.git = {"remote": "https://example.com/org/shop.git",
               "branch": "main", "commit": "1a2b3c4d", "dirty": 2,
               "root": "/opt/docker/shop"}

    api = core.AppInfo(name="api", service_root="/opt/docker/api",
                       compose_file="/opt/docker/api/compose.yml",
                       containers=[], state="DISABLED")
    blog = core.AppInfo(name="blog", service_root="/opt/deploy/blog",
                        compose_file="/opt/deploy/blog/docker-compose.yml",
                        containers=[], state="STOPPED")

    issues = [
        core.Issue("err", "EXT_NET_MISSING", "shop",
                   "external network 'caddy_net' does not exist",
                   "create: docker network create caddy_net",
                   "available: bridge, proxy"),
        core.Issue("warn", "CADDY_NOT_FOUND", "-",
                   "no Caddyfile found", "pass --caddy-root",
                   "searched: /opt/dockdata/caddy; /etc/caddy"),
        core.Issue("warn", "NAMED_VOLUME", "shop",
                   "shop_fe_prod stores data in volume 'shop_pg'",
                   "deploy-tools.py migrate-vol shop/shop_fe_prod",
                   "also used by: shop/shop_fe_prod"),
    ]
    ctx = {
        "docker_health": {"ok": True, "server": "24.0.7",
                          "compose": "2.24.5"},
        "docker_nets": ["bridge", "proxy", "backend"],
        "caddy_nets": ["proxy"],
        "caddyfile": "/opt/dockdata/caddy/Caddyfile",
        "caddy_searched": ["/opt/dockdata/caddy", "/etc/caddy"],
        "caddy_container": "caddy",
        "network_infos": [core.NetworkInfo("bridge", "bridge", "local"),
                          core.NetworkInfo("proxy", "bridge", "local"),
                          core.NetworkInfo("backend", "bridge", "local")],
        "services_roots": ["/opt/docker", "/opt/deploy"],
    }
    volumes = [{
        "app": "shop", "container": "shop_fe_prod", "volume": "shop_pg",
        "target": "/var/lib/postgresql/data",
        "suggested": "/opt/dockdata/shop/shop_fe_prod", "size": 1234567,
        "engine": "postgres", "used_by": ["shop/shop_fe_prod"],
        "blockers": [], "ready": True,
    }]
    return tui.Snapshot(apps=[app, api, blog], ctx=ctx, issues=issues,
                        volumes=volumes, loaded_at=time.time())


class FakeRunner:
    is_running = False

    def __init__(self):
        self.calls = []

    def run(self, argv, on_line=None):
        self.calls.append(list(argv))
        if on_line:
            on_line("fake command output")
        return tui.CliResult(argv=list(argv), rc=0)

    def cancel(self):
        pass


async def wait_for(pilot, predicate, timeout=4.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        await pilot.pause(0.05)
    return predicate()


def _has(screen, selector):
    try:
        screen.query_one(selector)
        return True
    except Exception:  # noqa: BLE001
        return False


async def click(pilot, app, selector):
    deadline = time.time() + 4
    while time.time() < deadline:
        if _has(app.screen, selector):
            widget = app.screen.query_one(selector)
            region = getattr(widget, "region", None)
            if region is not None and region.width > 0 and region.height > 0:
                await pilot.pause(0.02)
                await pilot.click(selector)
                return
        await pilot.pause(0.05)
    await pilot.click(selector)


async def press(pilot, app, key):
    await pilot.pause(0.1)
    await pilot.press(key)


def bundle_file(tmp: str, app_name: str = "shop") -> str:
    stage = os.path.join(tmp, "stage")
    os.makedirs(os.path.join(stage, "service"))
    os.makedirs(os.path.join(stage, "caddy"))
    with open(os.path.join(stage, "service", "compose.yml"), "w") as f:
        f.write("services:\n  fe:\n    image: nginx:1.27\n")
    with open(os.path.join(stage, "caddy", app_name + ".caddy"), "w") as f:
        f.write("shop.example.com {\n  reverse_proxy shop_fe_prod:80\n}\n")
    manifest = {
        "format": core.BUNDLE_FORMAT, "version": core.BUNDLE_VERSION,
        "layout": core.BUNDLE_LAYOUT, "fingerprint": core.BUNDLE_FINGERPRINT,
        "app": app_name, "service_root": "/old/" + app_name,
        "compose_file": "compose.yml", "domains": ["shop.example.com"],
        "verify": "none", "env_included": True, "containers": [],
        "caddy": [{"orig": "/old/caddy/shop.caddy",
                   "bundle": "caddy/shop.caddy", "inline": False}],
    }
    with open(os.path.join(stage, core.BUNDLE_MANIFEST), "w") as f:
        f.write(json.dumps(manifest))
    path = os.path.join(tmp, "bundle.tar.gz")
    with tarfile.open(path, "w:gz") as t:
        t.add(stage, arcname=".")
    return path


def test_pure():
    print("pure: commands are preview-first")
    argv = tui.build_add_network_cmd("shop", "reuse", "proxy", False)
    check("add preview has --dry-run", "--dry-run" in argv and "--yes" not in argv, argv)
    argv = tui.build_add_network_cmd("shop", "create", "", True)
    check("add apply has --yes", "--yes" in argv and "--dry-run" not in argv, argv)
    try:
        tui.build_add_network_cmd("shop", "reuse", "", True)
        check("reuse without network refused", False)
    except ValueError:
        check("reuse without network refused", True)

    argv = tui.build_migrate_cmd("shop", "db", "pg", "/data/x", "hash", True)
    check("migrate argv", argv[:4] == ["migrate-vol", "shop/db", "--vol", "pg"]
          and "--data-target" in argv and "--yes" in argv and "--dry-run" not in argv, argv)
    argv = tui.build_export_cmd("shop", "/out", "hash", True, True, True, False)
    check("export argv flags", "--stop" in argv and "--no-env" in argv
          and "--with-git" in argv and "--dry-run" in argv and "--yes" not in argv, argv)
    argv = tui.build_import_cmd("/b.tar.gz", "shop2", True, True)
    check("import argv", argv[1] == "/b.tar.gz" and "--rename" in argv
          and "--start" in argv and "--yes" in argv, argv)
    check("import updates DNS by default", "--no-dns" not in argv, argv)
    argv = tui.build_import_cmd("/b.tar.gz", None, False, True, dns=False)
    check("import DNS opt-out", "--no-dns" in argv and "--yes" in argv, argv)
    argv = tui.build_fix_cmd("shop", False)
    check("fix preview", argv[:2] == ["fix", "--fix-all"] and "--dry-run" in argv, argv)
    argv = tui.build_palette_cmd("doctor", "--app shop --yes", True, apply=False)
    check("palette strips user --yes", "--yes" not in argv and "--dry-run" in argv, argv)
    argv = tui.build_palette_cmd("doctor", "--app shop --yes", False, apply=True)
    check("palette apply adds --yes", "--yes" in argv and "--dry-run" not in argv, argv)

    print("pure: safe text / errors")
    check("ansi stripped", tui.safe_text("\x1b[31mred\x1b[0m") == "red")
    check("control stripped", "\x07" not in tui.safe_text("a\x07b"))
    card = tui.exception_card(core.ToolError(
        "boom", fields=[("app", "shop")], cause="why", fixes=["do it"]))
    check("exception card title", "boom" in card and "app" in card and "do it" in card, card)
    check("duration text", tui.duration_text(72.4) == "1m12s", tui.duration_text(72.4))
    check("confirm default focuses cancel",
          tui.ConfirmScreen("t", "b", default=False).FOCUS_ID == "#cancel")
    check("confirm apply default focuses ok",
          tui.ConfirmScreen("t", "b", default=True).FOCUS_ID == "#ok")
    check("confirm typed-name focuses input",
          tui.ConfirmScreen("t", "b", require_text="shop").FOCUS_ID
          == "#confirm-text")


async def test_app():
    print("app: boot / table / detail / filter")
    runner = FakeRunner()
    app = tui.InventoryApp(loader=lambda c, e, g: snap(), runner=runner,
                           config=core.CONFIG_DEFAULTS,
                           config_path=os.path.join(TMPROOT, "config.json"),
                           no_audit=True)
    async with app.run_test(size=(120, 40)) as pilot:
        check("snapshot loaded", await wait_for(pilot, lambda: app.snapshot is not None))
        table = app.query_one("#apps", tui.DataTable)
        check("three rows", table.row_count == 3, table.row_count)
        check("detail selected", app.selected_name in {"shop", "api", "blog"},
              app.selected_name)
        app.selected_name = "shop"
        app._update_detail()
        check("containers tab row", app.query_one("#containers", tui.DataTable).row_count == 1)
        check("volumes tab row", app.query_one("#volumes", tui.DataTable).row_count == 1)
        check("domains tab row", app.query_one("#domains", tui.DataTable).row_count >= 1)

        filt = app.query_one("#filter", tui.Input)
        filt.value = "blog"
        check("filter narrows", await wait_for(pilot, lambda: table.row_count == 1),
              table.row_count)
        filt.value = ""
        check("filter clears", await wait_for(pilot, lambda: table.row_count == 3),
              table.row_count)

        app.action_toggle_problems()
        await pilot.pause(0.1)
        check("problems filter", table.row_count >= 1, table.row_count)
        app.action_toggle_problems()
        await pilot.pause(0.1)

        runner.calls.clear()
        app.selected_name = "shop"
        app.action_doctor()
        check("doctor called", await wait_for(pilot, lambda: bool(runner.calls)))
        check("doctor argv", runner.calls[-1][0] == "doctor"
              and "--app" in runner.calls[-1], runner.calls[-1])

        print("app: add-network modal (dry-run then apply)")
        runner.calls.clear()
        app.action_add_network()
        check("add modal opens", await wait_for(
            pilot, lambda: isinstance(app.screen, tui.AddNetworkScreen)))
        await click(pilot, app, "#dry")
        check("add preview run", await wait_for(pilot, lambda: bool(runner.calls)))
        check("add preview args", "--dry-run" in runner.calls[-1]
              and "--yes" not in runner.calls[-1], runner.calls[-1])

        runner.calls.clear()
        app.action_add_network()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.AddNetworkScreen))
        await click(pilot, app, "#apply")
        check("add apply run", await wait_for(pilot, lambda: bool(runner.calls)))
        check("add apply args", "--yes" in runner.calls[-1]
              and "--dry-run" not in runner.calls[-1], runner.calls[-1])

        print("app: migrate modal (confirm on apply)")
        runner.calls.clear()
        app.action_migrate()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.MigrateScreen))
        await click(pilot, app, "#dry")
        check("migrate preview run", await wait_for(pilot, lambda: bool(runner.calls)))
        check("migrate preview args", "--dry-run" in runner.calls[-1], runner.calls[-1])

        runner.calls.clear()
        app.action_migrate()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.MigrateScreen))
        await click(pilot, app, "#apply")
        check("migrate confirm opens", await wait_for(
            pilot, lambda: isinstance(app.screen, tui.ConfirmScreen)))
        await click(pilot, app, "#ok")
        check("migrate apply run", await wait_for(pilot, lambda: bool(runner.calls)))
        check("migrate apply yes", "--yes" in runner.calls[-1], runner.calls[-1])

        print("app: export / fix / palette / help / settings")
        runner.calls.clear()
        app.action_export()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.ExportScreen))
        await click(pilot, app, "#dry")
        check("export preview run", await wait_for(pilot, lambda: bool(runner.calls)))
        check("export preview args", "export" in runner.calls[-1]
              and "--dry-run" in runner.calls[-1], runner.calls[-1])

        old_fix = core.collect_fixables
        core.collect_fixables = lambda apps: [{"kind": "network", "app": "shop"}]
        try:
            runner.calls.clear()
            app.action_fix()
            check("fix modal opens", await wait_for(
                pilot, lambda: isinstance(app.screen, tui.FixScreen)))
            await click(pilot, app, "#dry")
            check("fix preview run", await wait_for(pilot, lambda: bool(runner.calls)))
            check("fix preview args", runner.calls[-1][:2] == ["fix", "--fix-all"],
                  runner.calls[-1])
        finally:
            core.collect_fixables = old_fix

        runner.calls.clear()
        app.action_palette()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.CommandPaletteScreen))
        await wait_for(pilot, lambda: _has(app.screen, "#args"))
        app.screen.query_one("#args", tui.Input).value = "--app shop"
        await click(pilot, app, "#run")
        check("palette run", await wait_for(pilot, lambda: bool(runner.calls)))
        check("palette command", runner.calls[-1][0] == "doctor"
              and "--dry-run" in runner.calls[-1], runner.calls[-1])

        app.action_help()
        check("help opens", await wait_for(
            pilot, lambda: isinstance(app.screen, tui.HelpScreen)))
        await press(pilot, app, "escape")
        await pilot.pause(0.1)

        app.action_settings()
        check("settings opens", await wait_for(
            pilot, lambda: isinstance(app.screen, tui.SettingsScreen)))
        await wait_for(pilot, lambda: _has(app.screen, "#data-root"))
        app.screen.query_one("#data-root", tui.Input).value = os.path.join(
            TMPROOT, "data-root")
        await wait_for(pilot, lambda: _has(app.screen, "#save"))
        app.screen.query_one("#save", tui.Button).press()
        check("settings closes after save", await wait_for(
            pilot, lambda: not isinstance(app.screen, tui.SettingsScreen)))
        check("settings wrote config", os.path.isfile(
            os.path.join(TMPROOT, "config.json")))

        svg = app.export_screenshot()
        check("headless screenshot", svg.lstrip().startswith("<svg"), svg[:40])


async def test_import_flows(tmpdir):
    print("app: import apply requires the typed app name")
    runner = FakeRunner()
    app = tui.InventoryApp(loader=lambda c, e, g: snap(), runner=runner,
                           config=core.CONFIG_DEFAULTS,
                           config_path=os.path.join(TMPROOT, "config.json"),
                           no_audit=True)
    bundle = bundle_file(tmpdir)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        app.selected_name = "shop"
        app.action_import_()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.ImportScreen))
        await wait_for(pilot, lambda: _has(app.screen, "#bundle"))
        app.screen.query_one("#bundle", tui.Input).value = bundle
        await click(pilot, app, "#dry")
        check("import preview run", await wait_for(pilot, lambda: bool(runner.calls)))
        check("import preview args", "--dry-run" in runner.calls[-1]
              and "--yes" not in runner.calls[-1], runner.calls[-1])

        runner.calls.clear()
        app.action_import_()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.ImportScreen))
        await wait_for(pilot, lambda: _has(app.screen, "#bundle"))
        app.screen.query_one("#bundle", tui.Input).value = bundle
        await click(pilot, app, "#apply")
        check("import confirm opens", await wait_for(
            pilot, lambda: isinstance(app.screen, tui.ConfirmScreen)))
        await wait_for(pilot, lambda: _has(app.screen, "#confirm-text"))
        await click(pilot, app, "#ok")
        await pilot.pause(0.2)
        check("import refuses without the typed name", not runner.calls,
              runner.calls)
        app.screen.query_one("#confirm-text", tui.Input).value = "shop"
        await click(pilot, app, "#ok")
        check("import apply run", await wait_for(pilot, lambda: bool(runner.calls)))
        check("import apply yes", "--yes" in runner.calls[-1], runner.calls[-1])

        runner.calls.clear()
        app.action_import_()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.ImportScreen))
        await wait_for(pilot, lambda: _has(app.screen, "#bundle"))
        app.screen.query_one("#bundle", tui.Input).value = bundle
        check("import DNS checkbox defaults on",
              app.screen.query_one("#dns", tui.Checkbox).value is True)
        app.screen.query_one("#dns", tui.Checkbox).value = False
        await click(pilot, app, "#dry")
        check("import preview can skip DNS",
              await wait_for(pilot, lambda: bool(runner.calls))
              and "--no-dns" in runner.calls[-1], runner.calls[-1])


async def test_modal_safety():
    print("app: Esc/clicks always leave the UI responsive")
    runner = FakeRunner()
    state = {"n": 0}

    def loader(c, e, g):
        state["n"] += 1
        return snap()

    app = tui.InventoryApp(loader=loader, runner=runner,
                           config=dict(core.CONFIG_DEFAULTS),
                           config_path=os.path.join(TMPROOT, "config.json"),
                           no_audit=True)

    def focus_is_live():
        f = app.focused
        return bool(f is not None and f.is_mounted and f.screen is app.screen)

    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        app.selected_name = "shop"
        app.query_one("#apps", tui.DataTable).focus()
        await pilot.pause(0.1)

        # help via the keyboard; Esc must close it and leave keys working
        await press(pilot, app, "h")
        check("help opens with h", await wait_for(
            pilot, lambda: isinstance(app.screen, tui.HelpScreen)))
        await wait_for(pilot, lambda: app.focused is not None)
        await pilot.press("escape")
        check("help closes with Esc", await wait_for(
            pilot, lambda: not isinstance(app.screen, tui.HelpScreen)))
        check("focus restored after help", focus_is_live(),
              type(app.focused).__name__ if app.focused else None)
        state["n"] = 0
        await pilot.press("r")
        check("app responsive after help", await wait_for(
            pilot, lambda: state["n"] > 0))

        # Close button
        app.action_help()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.HelpScreen))
        await wait_for(pilot, lambda: _has(app.screen, "#close"))
        await click(pilot, app, "#close")
        check("help closes with the Close button", await wait_for(
            pilot, lambda: not isinstance(app.screen, tui.HelpScreen)))

        # clicking the dimmed area outside the dialog
        app.action_help()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.HelpScreen))
        await wait_for(pilot, lambda: _has(app.screen, "#close"))
        await pilot.pause(0.2)
        await pilot.click(offset=(115, 35))
        check("help closes by clicking the dimmed area", await wait_for(
            pilot, lambda: not isinstance(app.screen, tui.HelpScreen)))
        check("focus restored after background click", focus_is_live())

        # a modal with no escape binding of its own: the App fallback closes it
        app.push_screen(tui.FocusModal())
        check("bare modal opens", await wait_for(
            pilot, lambda: isinstance(app.screen, tui.FocusModal)))
        await pilot.pause(0.2)
        await pilot.press("escape")
        check("bare modal closes via app fallback", await wait_for(
            pilot, lambda: not isinstance(app.screen, tui.FocusModal)))
        check("focus restored after fallback", focus_is_live())

        # every real modal: Escape dismisses it and focus comes back
        modals = [
            ("add-network", app.action_add_network, tui.AddNetworkScreen),
            ("export", app.action_export, tui.ExportScreen),
            ("import", app.action_import_, tui.ImportScreen),
            ("palette", app.action_palette, tui.CommandPaletteScreen),
            ("settings", app.action_settings, tui.SettingsScreen),
        ]
        for label, opener, screen_type in modals:
            app.selected_name = "shop"
            opener()
            opened = await wait_for(
                pilot, lambda: isinstance(app.screen, screen_type))
            await pilot.pause(0.2)
            await pilot.press("escape")
            closed = await wait_for(
                pilot, lambda: not isinstance(app.screen, screen_type))
            check(f"{label}: opens", opened)
            check(f"{label}: Esc closes", closed)
            check(f"{label}: focus restored", focus_is_live(),
                  type(app.focused).__name__ if app.focused else None)

        # screens that need constructor data
        app.push_screen(tui.ConfirmScreen("Quit?", "body", default=False))
        await wait_for(pilot, lambda: isinstance(app.screen, tui.ConfirmScreen))
        await pilot.press("escape")
        check("confirm: Esc cancels", await wait_for(
            pilot, lambda: not isinstance(app.screen, tui.ConfirmScreen)))
        app.push_screen(tui.FixScreen("shop", [{"kind": "network",
                                                "app": "shop", "title": "x"}]))
        await wait_for(pilot, lambda: isinstance(app.screen, tui.FixScreen))
        await pilot.press("escape")
        check("fix: Esc closes", await wait_for(
            pilot, lambda: not isinstance(app.screen, tui.FixScreen)))
        check("focus restored after direct screens", focus_is_live())

        state["n"] = 0
        await pilot.press("r")
        check("app responsive at the end", await wait_for(
            pilot, lambda: state["n"] > 0))


def test_speed_paths():
    print("app: slow scans and volume sizes never block the UI")
    runner = FakeRunner()

    async def run_case():
        app = tui.InventoryApp(
            loader=lambda c, e, g: snap(), runner=runner,
            config=dict(core.CONFIG_DEFAULTS),
            config_path=os.path.join(TMPROOT, "config.json"),
            no_audit=True)
        async with app.run_test(size=(120, 40)) as pilot:
            await wait_for(pilot, lambda: app.snapshot is not None)
            old_discover = core.discover_bundles
            core.discover_bundles = lambda *a, **k: (
                time.sleep(1.5), [])[1]
            try:
                started = time.time()
                app.action_import_()
                opened = await wait_for(
                    pilot, lambda: isinstance(app.screen, tui.ImportScreen))
                took = time.time() - started
                check("import dialog opens before the scan finishes",
                      opened and took < 0.8, f"{took:.2f}s")
                await pilot.press("escape")
                check("import dialog closes while the scan runs",
                      await wait_for(pilot, lambda: not isinstance(
                          app.screen, tui.ImportScreen)))
            finally:
                core.discover_bundles = old_discover
            # let the discovery worker finish before the app closes
            await pilot.pause(1.7)

    asyncio.run(run_case())

    async def run_manifest_case():
        app = tui.InventoryApp(
            loader=lambda c, e, g: snap(), runner=runner,
            config=dict(core.CONFIG_DEFAULTS),
            config_path=os.path.join(TMPROOT, "config.json"),
            no_audit=True)
        bundle = bundle_file(mkdtemp())
        texts: List[str] = []
        old_info_text = tui.ImportScreen._info_text

        def spy_info_text(self, text):
            texts.append(str(text))
            return old_info_text(self, text)

        tui.ImportScreen._info_text = spy_info_text
        async with app.run_test(size=(120, 40)) as pilot:
            await wait_for(pilot, lambda: app.snapshot is not None)
            old_discover = core.discover_bundles
            old_manifest = core.read_bundle_manifest
            core.discover_bundles = lambda *a, **k: [{
                "path": bundle, "name": os.path.basename(bundle),
                "app": "shop", "size": 123, "mtime": time.time()}]

            def slow_manifest(path):
                time.sleep(1.2)
                return old_manifest(path)

            core.read_bundle_manifest = slow_manifest
            try:
                started = time.time()
                app.action_import_()
                opened = await wait_for(
                    pilot, lambda: isinstance(app.screen, tui.ImportScreen))

                def picked() -> bool:
                    if not isinstance(app.screen, tui.ImportScreen):
                        return False
                    if not _has(app.screen, "#bundle"):
                        return False
                    return app.screen.query_one(
                        "#bundle", tui.Input).value == bundle

                picked_ok = await wait_for(pilot, picked)
                took = time.time() - started
                check("manifest read never blocks the import picker",
                      opened and picked_ok and took < 1.5
                      and any("Reading the bundle manifest" in t for t in texts),
                      f"{took:.2f}s texts={texts[-3:]!r}")
                await pilot.press("escape")
                check("picker closes while the manifest is read",
                      await wait_for(pilot, lambda: not isinstance(
                          app.screen, tui.ImportScreen)))
            finally:
                core.discover_bundles = old_discover
                core.read_bundle_manifest = old_manifest
                tui.ImportScreen._info_text = old_info_text
            await pilot.pause(1.3)

    asyncio.run(run_manifest_case())

    # volume rows never compute sizes during the refresh
    vol_ci = core.ContainerInfo(name="c1", service="s", image="i",
                                state="running", status_text="",
                                named_volumes=[("v1", "/data")])
    vol_app = core.AppInfo(name="shop", containers=[vol_ci])
    old_row_size = core.volume_size

    def boom(*a, **k):
        raise AssertionError("_volume_rows must not compute sizes")

    core.volume_size = boom
    try:
        rows = tui._volume_rows([vol_app])
        check("volume rows do not compute sizes on the refresh path",
              rows and rows[0]["size"] == -1, rows[:1])
    finally:
        core.volume_size = old_row_size

    # volume sizes are filled in a worker, never on the refresh path
    calls = {"n": 0}
    old_size = core.volume_size

    def fake_size(vol, *a, **k):
        calls["n"] += 1
        return 424242

    def slow_snap():
        s = snap()
        s.volumes = [{
            "app": "shop", "container": "shop_fe_prod", "volume": "shop_pg",
            "target": "/data", "suggested": "/opt/dockdata/shop/shop_fe_prod",
            "size": -1, "engine": "", "used_by": ["shop/shop_fe_prod"],
            "blockers": [], "ready": True,
        }]
        return s

    async def size_case():
        app = tui.InventoryApp(
            loader=lambda c, e, g: slow_snap(), runner=runner,
            config=dict(core.CONFIG_DEFAULTS),
            config_path=os.path.join(TMPROOT, "config.json"),
            no_audit=True)
        async with app.run_test(size=(120, 40)) as pilot:
            await wait_for(pilot, lambda: app.snapshot is not None)
            filled = await wait_for(
                pilot, lambda: app.snapshot.volumes[0]["size"] == 424242)
            check("volume size filled in the background", filled,
                  app.snapshot.volumes[0])

    core.volume_size = fake_size
    try:
        asyncio.run(size_case())
    finally:
        core.volume_size = old_size


async def test_import_preview_keeps_keys():
    print("app: import preview finishes and keys keep working")
    state = {"n": 0}

    def loader(c, e, g):
        state["n"] += 1
        return snap()

    bundle = bundle_file(TMPROOT)
    app = tui.InventoryApp(loader=loader,
                           config=dict(core.CONFIG_DEFAULTS),
                           config_path=os.path.join(TMPROOT, "config.json"),
                           no_audit=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        app.selected_name = "shop"
        app.query_one("#apps", tui.DataTable).focus()
        app.action_import_()
        await wait_for(pilot, lambda: isinstance(app.screen, tui.ImportScreen))
        await wait_for(pilot, lambda: _has(app.screen, "#bundle"))
        app.screen.query_one("#bundle", tui.Input).value = bundle
        await pilot.pause(0.2)
        await click(pilot, app, "#dry")
        closed = await wait_for(
            pilot, lambda: not isinstance(app.screen, tui.ImportScreen))
        check("import preview dialog closes", closed)
        finished = await wait_for(pilot, lambda: not app.runner.is_running,
                                  timeout=60)
        check("import preview command finishes", finished)
        await pilot.pause(0.3)
        check("import preview logged",
              any("import preview" in line for line in app.log_history),
              app.log_history[-4:])
        state["n"] = 0
        await pilot.press("r")
        check("app responsive after import preview", await wait_for(
            pilot, lambda: state["n"] > 0))
        await pilot.press("i")
        check("import opens again after preview", await wait_for(
            pilot, lambda: isinstance(app.screen, tui.ImportScreen)))
        await pilot.press("escape")
        await pilot.pause(0.2)
        check("escape still works after import preview",
              not isinstance(app.screen, tui.ImportScreen))


async def test_recovery_prompts():
    print("app: missing things ask the user instead of breaking/quitting")
    runner = FakeRunner()
    cfg_path = os.path.join(TMPROOT, "recovery-config.json")
    health = {"ok": True, "server": "24.0.7", "compose": "2.24.5"}

    # No apps found -> ask for a folder / settings / retry / continue.
    empty = tui.Snapshot(
        apps=[], issues=[], volumes=[],
        ctx={"docker_health": health, "caddyfile": None,
             "services_roots": ["/opt/docker"], "caddy_searched": []})
    app = tui.InventoryApp(
        loader=lambda c, e, g: empty, runner=runner,
        config=dict(core.CONFIG_DEFAULTS), config_path=cfg_path,
        no_audit=True)
    async with app.run_test(size=(120, 40)) as pilot:
        check("no apps asks the user",
              await wait_for(pilot, lambda: isinstance(
                  app.screen, tui.RecoveryScreen)))
        check("no-apps prompt offers a folder and settings",
              _has(app.screen, "#locate")
              and _has(app.screen, "#recovery-path")
              and _has(app.screen, "#settings"))
        await pilot.press("escape")
        await wait_for(pilot, lambda: not isinstance(
            app.screen, tui.RecoveryScreen))
        app.action_refresh()
        await pilot.pause(0.2)
        check("no-apps prompt does not nag every refresh",
              not isinstance(app.screen, tui.RecoveryScreen))

    # Missing Caddyfile with apps -> ask; locating it applies immediately.
    app_dir = mkdtemp()
    with open(os.path.join(app_dir, "compose.yml"), "w") as f:
        f.write("services:\n  web:\n    image: nginx:1.27\n")
    caddy_dir = mkdtemp()
    with open(os.path.join(caddy_dir, "Caddyfile"), "w") as f:
        f.write(":80 { respond \"ok\" }\n")
    shop = core.AppInfo(name="shop", service_root=app_dir,
                        compose_file=os.path.join(app_dir, "compose.yml"),
                        containers=[], state="STOPPED")

    def caddy_loader(c, e, g):
        return tui.Snapshot(
            apps=[shop], issues=[], volumes=[],
            ctx={"docker_health": health,
                 "caddyfile": (os.path.join(c, "Caddyfile") if c else None),
                 "caddy_searched": ["/opt/dockdata/caddy"]})

    app2 = tui.InventoryApp(
        loader=caddy_loader, runner=runner,
        config=dict(core.CONFIG_DEFAULTS), config_path=cfg_path,
        no_audit=True)
    async with app2.run_test(size=(120, 40)) as pilot:
        check("missing Caddyfile asks the user",
              await wait_for(pilot, lambda: isinstance(
                  app2.screen, tui.RecoveryScreen)))
        check("Caddy prompt has a path input",
              _has(app2.screen, "#recovery-path")
              and _has(app2.screen, "#locate"))
        await pilot.pause(0.2)
        app2.screen.query_one("#recovery-path", tui.Input).value = caddy_dir
        await click(pilot, app2, "#locate")
        check("located Caddy root is used immediately",
              await wait_for(pilot, lambda: app2.caddy_root == caddy_dir))
        check("Caddy prompt closes after locating it",
              await wait_for(pilot, lambda: not isinstance(
                  app2.screen, tui.RecoveryScreen)))
        saved = {}
        try:
            with open(cfg_path) as f:
                saved = json.load(f)
        except Exception:  # noqa: BLE001
            pass
        check("located Caddy root is saved", saved.get("caddy_root") == caddy_dir,
              saved)

    # An app the inventory marked NO_COMPOSE asks where its files are.
    gone = core.AppInfo(name="gone", service_root="/missing/gone",
                        compose_file="/missing/gone/compose.yml",
                        flags=["NO_COMPOSE"], state="UNKNOWN")
    gone_snap = tui.Snapshot(
        apps=[gone], issues=[], volumes=[],
        ctx={"docker_health": health, "caddyfile": "/caddy/Caddyfile",
             "services_roots": ["/missing"]})
    app3 = tui.InventoryApp(
        loader=lambda c, e, g: gone_snap, runner=runner,
        config=dict(core.CONFIG_DEFAULTS), config_path=cfg_path,
        no_audit=True)
    async with app3.run_test(size=(120, 40)) as pilot:
        check("missing compose asks the user",
              await wait_for(pilot, lambda: isinstance(
                  app3.screen, tui.RecoveryScreen)))
        check("missing-compose prompt can locate a folder",
              _has(app3.screen, "#locate")
              and _has(app3.screen, "#recovery-path"))
        await pilot.press("escape")
        await wait_for(pilot, lambda: not isinstance(
            app3.screen, tui.RecoveryScreen))


async def test_lazy_tabs():
    print("app: hidden detail tabs render when first opened")
    app = tui.InventoryApp(
        loader=lambda c, e, g: snap(), runner=FakeRunner(),
        config=dict(core.CONFIG_DEFAULTS),
        config_path=os.path.join(TMPROOT, "lazy-config.json"),
        no_audit=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        app.selected_name = "shop"
        app._populate_apps()
        await pilot.pause(0.1)
        containers = app.query_one("#containers", tui.DataTable)
        check("hidden tab is not built on load", containers.row_count == 0,
              containers.row_count)
        app.query_one("#tabs", tui.TabbedContent).active = "tab-containers"
        check("tab renders when activated",
              await wait_for(pilot, lambda: containers.row_count == 1),
              containers.row_count)


async def test_large_inventory_speed():
    print("app: large inventory hot paths stay O(1) per app")
    N = 600
    apps = []
    issues = []
    for i in range(N):
        a = core.AppInfo(name=f"app{i}", service_root=f"/opt/docker/app{i}",
                         compose_file=f"/opt/docker/app{i}/compose.yml",
                         containers=[], state="RUNNING")
        apps.append(a)
        for j in range(40):
            issues.append(core.Issue("warn", f"C{j}", a.name,
                                     f"message {j}", f"fix {j}", ""))
    snap = tui.Snapshot(
        apps=apps, issues=issues, volumes=[],
        ctx={"docker_health": {"ok": True}, "caddyfile": "/caddy/Caddyfile",
             "services_roots": ["/opt/docker"]})
    app = tui.InventoryApp(
        loader=lambda c, e, g: snap, runner=FakeRunner(),
        config=dict(core.CONFIG_DEFAULTS),
        config_path=os.path.join(TMPROOT, "speed-config.json"),
        no_audit=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        await pilot.pause(0.1)
        started = time.perf_counter()
        app._populate_apps()
        took = time.perf_counter() - started
        check("600 apps / 24k issues populate quickly", took < 1.0,
              f"{took:.3f}s")
        table = app.query_one("#apps", tui.DataTable)
        check("all large-inventory rows present", table.row_count == N,
              table.row_count)
        # Incremental update: same order, one row's issue count changes.
        more = list(issues) + [core.Issue("err", "NEW", "app0", "boom", "", "")]
        snap2 = tui.Snapshot(
            apps=apps, issues=more, volumes=[],
            ctx={"docker_health": {"ok": True},
                 "caddyfile": "/caddy/Caddyfile",
                 "services_roots": ["/opt/docker"]})
        app._refresh_ok(snap2, 0.0)
        cell = table.get_row("app0")[3]
        plain = getattr(cell, "plain", str(cell))
        check("incremental row update shows the new issue count",
              "1 ✘" in plain and "40 ⚠" in plain, plain)


def test_snapshot_cache_roundtrip():
    print("cache: snapshot round-trip and git credential redaction")
    tmp = mkdtemp()
    try:
        path = os.path.join(tmp, "snapshot.json")
        scope = {"config_path": "cfg", "caddy_root": "/caddy",
                 "extra_roots": [], "data_root": "/data",
                 "services_dirs": ["/srv"]}
        cached = snap()
        cached.apps[0].git["remote"] = "https://token@example.com/org/shop.git"
        check("snapshot cache writes", tui.write_snapshot_cache(path, cached, scope))
        raw = open(path, encoding="utf-8").read()
        check("snapshot cache redacts git credentials", "token@" not in raw)
        loaded = tui.read_snapshot_cache(path, scope)
        check("snapshot cache reads", loaded is not None)
        if loaded:
            check("snapshot cache keeps apps and containers",
                  [a.name for a in loaded.apps] == ["shop", "api", "blog"]
                  and loaded.apps[0].containers[0].named_volumes
                  == [("shop_pg", "/var/lib/postgresql/data")],
                  [a.name for a in loaded.apps])
            check("snapshot cache keeps issues and indexes",
                  len(loaded.issues) == 3 and loaded.total_err == 1
                  and loaded.issue_counts.get("shop") == (1, 1),
                  (len(loaded.issues), loaded.total_err))
            check("snapshot cache keeps volumes and network info",
                  loaded.volumes[0]["volume"] == "shop_pg"
                  and [n.name for n in loaded.ctx["network_infos"]]
                  == ["bridge", "proxy", "backend"], loaded.ctx)
        check("snapshot cache rejects a different scope",
              tui.read_snapshot_cache(path, {**scope, "caddy_root": "/other"})
              is None)
        check("snapshot cache file is private",
              os.stat(path).st_mode & 0o777 == 0o600,
              oct(os.stat(path).st_mode & 0o777))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def test_cached_snapshot_startup():
    print("app: cached inventory shows immediately while the refresh runs")
    def one(name: str, loaded_at: float) -> "tui.Snapshot":
        app = core.AppInfo(name=name, state="RUNNING",
                           service_root=f"/opt/docker/{name}")
        return tui.Snapshot(
            apps=[app], issues=[], volumes=[],
            ctx={"docker_health": {"ok": True, "server": "24.0.7",
                                   "compose": "2.24.5"},
                 "docker_nets": [], "caddy_nets": [],
                 "caddyfile": "/caddy/Caddyfile", "network_infos": [],
                 "services_roots": ["/opt/docker"]},
            loaded_at=loaded_at)

    cached = one("cached", time.time())
    fresh = one("fresh", time.time())
    tmp = mkdtemp()
    path = os.path.join(tmp, "snapshot.json")
    cfg_path = os.path.join(TMPROOT, "cache-scope-config.json")
    helper = tui.InventoryApp(
        loader=lambda c, e, g: cached, runner=FakeRunner(),
        config=dict(core.CONFIG_DEFAULTS), config_path=cfg_path,
        no_audit=True, snapshot_cache=path)
    scope = helper._snapshot_scope()
    check("startup cache fixture writes",
          tui.write_snapshot_cache(path, cached, scope))

    def slow_loader(c, e, g):
        time.sleep(1.5)
        return fresh

    app = tui.InventoryApp(
        loader=slow_loader, runner=FakeRunner(),
        config=dict(core.CONFIG_DEFAULTS), config_path=cfg_path,
        no_audit=True, snapshot_cache=path)
    async with app.run_test(size=(120, 40)) as pilot:
        started = time.perf_counter()
        shown = await wait_for(pilot, lambda: app.snapshot is not None,
                               timeout=0.9)
        took = time.perf_counter() - started
        check("cached inventory appears before the slow refresh",
              shown and took < 0.9, f"{took:.2f}s")
        if shown:
            names = [a.name for a in app.snapshot.apps]
            check("first snapshot is the cached one", names == ["cached"], names)
            check("cached snapshot is marked stale", app.stale is True,
                  app.stale)
        replaced = await wait_for(
            pilot,
            lambda: app.snapshot is not None and app.snapshot.apps
            and app.snapshot.apps[0].name == "fresh",
            timeout=3.5)
        check("fresh refresh replaces the cached snapshot", replaced,
              [a.name for a in (app.snapshot.apps if app.snapshot else [])])
        resaved = await wait_for(
            pilot,
            lambda: (lambda cached_now: bool(
                cached_now and cached_now.apps
                and cached_now.apps[0].name == "fresh"))(
                    tui.read_snapshot_cache(path, scope)),
            timeout=2.5)
        check("fresh inventory is cached for the next start", resaved)

    plain = tui.InventoryApp(
        loader=lambda c, e, g: cached, runner=FakeRunner(),
        config=dict(core.CONFIG_DEFAULTS), config_path=cfg_path, no_audit=True)
    check("custom loaders do not touch the user's cache by default",
          plain._snapshot_cache_path is None, plain._snapshot_cache_path)
    shutil.rmtree(tmp, ignore_errors=True)


async def test_error_and_stale():
    print("app: error card and stale-on-failure")
    runner = FakeRunner()
    calls = {"n": 0}

    def loader(c, e, g):
        calls["n"] += 1
        if calls["n"] == 1:
            return snap()
        raise core.ToolError("cannot reach the Docker daemon",
                             fields=[("tried", "docker info")],
                             cause="daemon down", fixes=["start docker"])

    app = tui.InventoryApp(loader=loader, runner=runner,
                           config=core.CONFIG_DEFAULTS,
                           config_path=os.path.join(TMPROOT, "config.json"),
                           no_audit=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await wait_for(pilot, lambda: app.snapshot is not None)
        app.action_refresh()
        check("stale flag", await wait_for(pilot, lambda: app.stale))
        check("stale keeps rows",
              app.query_one("#apps", tui.DataTable).row_count == 3,
              app.query_one("#apps", tui.DataTable).row_count)
        check("stale banner", app.query_one("#banner", tui.Static).display)
        check("stale log", any("cannot reach" in line for line in app.log_history),
              app.log_history[-3:])

    def bad_loader(c, e, g):
        raise core.ToolError("cannot reach the Docker daemon",
                             cause="daemon down", fixes=["start docker"])

    app2 = tui.InventoryApp(loader=bad_loader, runner=runner,
                            config=core.CONFIG_DEFAULTS,
                            config_path=os.path.join(TMPROOT, "config.json"),
                            no_audit=True)
    async with app2.run_test(size=(120, 40)) as pilot:
        check("error state", await wait_for(pilot, lambda: bool(app2.error_text)))
        check("error state empty table",
              app2.query_one("#apps", tui.DataTable).row_count == 0)
        check("error state banner", app2.query_one("#banner", tui.Static).display)
        check("startup failure asks the user",
              await wait_for(pilot, lambda: isinstance(
                  app2.screen, tui.RecoveryScreen)))
        check("startup recovery offers retry/settings/quit",
              _has(app2.screen, "#retry") and _has(app2.screen, "#settings")
              and _has(app2.screen, "#quit"))
        await pilot.press("escape")
        check("startup recovery closes",
              await wait_for(pilot, lambda: not isinstance(
                  app2.screen, tui.RecoveryScreen)))

    print("app: tiny terminal shows a warning, not a crash")
    app3 = tui.InventoryApp(loader=lambda c, e, g: snap(), runner=runner,
                            config=core.CONFIG_DEFAULTS,
                            config_path=os.path.join(TMPROOT, "config.json"),
                            no_audit=True)
    async with app3.run_test(size=(60, 20)) as pilot:
        await wait_for(pilot, lambda: app3.snapshot is not None)
        check("small terminal flagged", app3.small_terminal)
        check("small terminal banner", app3.query_one("#banner", tui.Static).display)


def test_cli_runner():
    print("runner: real subprocess streaming (search only)")
    runner = tui.CliRunner(global_args=["--no-config", "--no-audit"],
                           timeout=60)
    lines = []
    result = runner.run(["search", HERE], lines.append)
    check("real runner rc", result.rc == 0, result.rc)
    check("real runner streamed", any("Searching:" in line for line in lines),
          lines[:5])

    print("entry: missing Textual gives a card, not a traceback")
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    proc = subprocess.run(
        [sys.executable, "-S", TUI_PATH, "--version"],
        capture_output=True, text=True, errors="replace", env=env, timeout=30)
    check("missing textual exit 2", proc.returncode == 2, proc.returncode)
    check("missing textual card",
          "Textual UI framework is not available" in (proc.stdout + proc.stderr),
          (proc.stdout + proc.stderr)[:200])

    tmp = mkdtemp()
    try:
        lone = os.path.join(tmp, "deploy-tools-tui.py")
        shutil.copy2(TUI_PATH, lone)
        proc2 = subprocess.run(
            [sys.executable, "-S", lone, "--version"],
            capture_output=True, text=True, errors="replace", env=env,
            timeout=30)
        check("missing core exits with a card",
              proc2.returncode == 2
              and "deploy-tools.py not found" in (proc2.stdout + proc2.stderr),
              (proc2.returncode, (proc2.stdout + proc2.stderr)[:200]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    if os.path.isdir(TMPROOT):
        shutil.rmtree(TMPROOT, ignore_errors=True)
    os.makedirs(TMPROOT)
    try:
        test_pure()
        asyncio.run(test_app())
        asyncio.run(test_recovery_prompts())
        asyncio.run(test_lazy_tabs())
        asyncio.run(test_large_inventory_speed())
        test_snapshot_cache_roundtrip()
        asyncio.run(test_cached_snapshot_startup())
        tmp = mkdtemp()
        try:
            asyncio.run(test_import_flows(tmp))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        asyncio.run(test_error_and_stale())
        asyncio.run(test_modal_safety())
        asyncio.run(test_import_preview_keeps_keys())
        test_speed_paths()
        test_cli_runner()
    finally:
        shutil.rmtree(TMPROOT, ignore_errors=True)
    print()
    if fails:
        print(f"FAILED: {len(fails)} -> {', '.join(fails)}")
        return 1
    print("all TUI checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
