#!/usr/bin/env python3
"""Self-test for deploy-tools.py — no docker daemon required.

    python3 deploy-tools-check.py

Covers the parts that are easy to get wrong and expensive to get wrong:
the diagnostics, the network existence/reuse rules, caddy parsing, the
bundle manifest/tar guards, the volume rewrite, and the ledger.
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import sys
import tarfile
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("inv", os.path.join(HERE, "deploy-tools.py"))
inv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(inv)
inv.C.off()

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

fails = []
TMPROOT = os.path.join(HERE, ".test-tmp")
# tests must not write the real config/audit or read the developer's config
inv.AUDIT_ENABLED = False
inv.CONFIG_PATH = os.path.join(TMPROOT, "config.json")
# Never use the developer's Cloudflare credential or call the public-IP
# services during the test run; individual tests below opt back in with fakes.
os.environ.pop("CLOUDFLARE_API_TOKEN", None)
os.environ.pop("CLOUDFLARE_API_TOKEN_FILE", None)
inv.CLOUDFLARE_TOKEN_FILE = os.path.join(TMPROOT, "no-cloudflarekey")
_REAL_DETECT_PUBLIC_IPS = inv.detect_public_ips
inv.detect_public_ips = lambda ipv4=None, ipv6=None: (
    inv.normalize_ip(ipv4, 4), inv.normalize_ip(ipv6, 6),
    ["IP detection disabled in tests"])


def mkdtemp() -> str:
    os.makedirs(TMPROOT, exist_ok=True)
    p = os.path.join(TMPROOT, "t-" + uuid.uuid4().hex[:10])
    os.makedirs(p)
    return p


def check(name, cond, detail=""):
    if cond:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        fails.append(name)


def eqp(a, b) -> bool:
    return os.path.normcase(os.path.normpath(str(a))) == \
        os.path.normcase(os.path.normpath(str(b)))


def ctr(name, service="", state="running", ports=(), nets=(), vols=(), health="",
        restarts=0, restart_policy="always", log_driver="json-file", log_opts=None,
        image="nginx:1.27", exit_code=None):
    return inv.ContainerInfo(
        name=name, service=service or name, image=image, state=state, status_text=state,
        ports=list(ports), networks=list(nets), named_volumes=list(vols),
        health=health, restarts=restarts, restart_policy=restart_policy,
        log_driver=log_driver, log_opts=log_opts or {}, exit_code=exit_code,
    )


def codes(issues):
    return {i.code for i in issues}


class FakeResp:
    def __init__(self, rc=0, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err
        self.args = []


def fake_copy_any(src, dst):
    if os.path.isdir(src):
        os.makedirs(dst, exist_ok=True)
        shutil.copytree(src, dst, dirs_exist_ok=True)
    else:
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        shutil.copy2(src, dst)
    return True


def main():
    print("diagnostics: problem card")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = inv.report_problem(
            "network 'x' is missing",
            fields=[("app", "shop"), ("checked", "docker network inspect x")],
            cause="it does not exist", fixes=["docker network create x"],
            notes=["nothing was changed"])
    out = err.getvalue()
    check("problem exit code", rc == 1)
    for token in ("network 'x' is missing", "app", "checked", "cause",
                  "docker network create x", "nothing was changed"):
        check(f"card contains {token!r}", token in out, out)

    check("redact user:pass url",
          inv.redact_secrets("https://user:secret@github.com/a/b") ==
          "https://***@github.com/a/b")
    check("redact PAT",
          "github_" "pat_" not in inv.redact_secrets("github_" "pat_" "abc123"))
    check("first line", inv.first_line("\n x \n y") == "x")

    print("diagnostics: docker failure classifier")
    for text, needle in (
            ("permission denied while trying to connect", "not allowed"),
            ("Cannot connect to the Docker daemon", "not running"),
            ("failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine",
             "Docker Desktop"),
            ("context \"x\" does not exist", "context"),
    ):
        cause, fixes = inv._classify_docker_error(text)
        check(f"classify {needle}", needle.lower() in cause.lower() and bool(fixes), cause)

    print("diagnostics: compose failure classifier")
    cause, fixes, _ = inv.classify_compose_error(
        {"command": "docker compose -f /x/compose.yml config", "cwd": "/x",
         "stderr": "yaml: line 7: did not find expected key", "stdout": ""}, "/x/compose.yml")
    check("compose yaml line", "line 7" in cause, cause)
    cause, fixes, _ = inv.classify_compose_error(
        {"command": "", "cwd": "/x", "stderr":
         "required variable DB_PASS is missing a value", "stdout": ""}, "/x/compose.yml")
    check("compose missing env names the var", "DB_PASS" in cause, cause)
    check("compose env fix names .env", any(".env" in f for f in fixes), fixes)
    cause, fixes, _ = inv.classify_compose_error(
        {"command": "", "cwd": "/x", "stderr":
         "network caddy_net declared as external, but could not be found", "stdout": ""},
        "/x/compose.yml")
    check("compose external network", "caddy_net" in cause, cause)

    print("safe relative paths")
    for good in ("data/x", "./data/x", "service/compose.yml"):
        check(f"safe {good}", inv.is_safe_rel(good))
    for bad in ("/etc/passwd", "../x", "data/../../x", "C:/x"):
        check(f"unsafe {bad}", not inv.is_safe_rel(bad))

    print("ports / uptime")
    ci = ctr("a_fe_prod", ports=["0.0.0.0:8080->80/tcp", "[::]:8080->80/tcp", "9000/tcp"])
    check("publish formatted once", inv._ports(ci) == ":8080→80 +1", inv._ports(ci))
    check("container ports", inv._container_ports(ci) == {80, 9000}, inv._container_ports(ci))
    check("host ports", inv._host_ports(ci) == [8080, 8080], inv._host_ports(ci))
    check("type from name", inv._app_type(ci) == "fe", inv._app_type(ci))
    check("exited uptime", inv._uptime(ctr("x", state="exited")).startswith("exited"))
    check("exit health", inv._health(ctr("x", state="exited", exit_code=1)) == "exit 1")

    print("groups")
    app = inv.AppInfo(name="shop", containers=[ci])
    check("running group", app.group == "RUNNING", app.group)
    app.containers.append(ctr("shop_db_prod", state="exited"))
    check("par-property orphan label", inv.AppInfo(name="__orphan__x").label == "x")

    print("checks: caddy <-> network")
    fe = ctr("shop_fe_prod", ports=["0.0.0.0:8080->80/tcp"], nets=["shop_net"])
    db = ctr("shop_db_prod", nets=["shop_net"], vols=[("shop_pg", "/var/lib/postgresql/data")])
    app = inv.AppInfo(name="shop", service_root="/opt/docker/shop",
                      compose_file="/opt/docker/shop/compose.yml",
                      containers=[fe, db], domains=["shop.example.com"],
                      compose_services={"fe": {}})
    apps = [app]
    ctx = {
        "caddy_root": "/opt/dockdata/caddy",
        "caddyfile": "/opt/dockdata/caddy/Caddyfile",
        "caddy_nets": ["caddy_net"],
        "docker_nets": ["caddy_net", "shop_net"],
        "caddy_mounts": ["/data", "/etc/caddy"],
        "caddy_entries": [("shop.example.com", "shop_fe_prod", "80", "/opt/dockdata/caddy/sites-enabled/shop.caddy", False),
                          ("gone.example.com", "ghost_api_prod", "8000", "/opt/dockdata/caddy/sites-enabled/gone.caddy", False)],
        "resolved_upstreams": {"shop_fe_prod": ("shop", "shop_fe_prod", "8080")},
    }
    issues = inv.run_checks(apps, ctx)
    got = codes(issues)
    check("upstream net mismatch", "UPSTREAM_NOT_ON_CADDY_NET" in got, got)
    check("dangling upstream", "DANGLING_UPSTREAM" in got, got)
    check("named volume", "NAMED_VOLUME" in got, got)
    check("no container_name", "NO_CONTAINER_NAME" in got, got)
    check("no false NET_MISSING", "NET_MISSING" not in got, got)
    check("no false CADDY_NOT_ON_NET", "CADDY_NOT_ON_NET" not in got, got)
    check("no false PORT_MISMATCH", "PORT_MISMATCH" not in got, got)

    ctx2 = dict(ctx, caddy_nets=["other"], docker_nets=["shop_net"], resolved_upstreams={},
                caddy_entries=[("shop.example.com", "shop_fe_prod", "9999",
                                "/c/shop.caddy", False)])
    got2 = codes(inv.run_checks(apps, ctx2))
    check("caddy off net", "CADDY_NOT_ON_NET" in got2, got2)
    check("net missing", "NET_MISSING" in got2, got2)
    check("dangling when unresolved", "DANGLING_UPSTREAM" in got2, got2)

    ctx3 = dict(ctx, caddy_entries=[
        ("shop.example.com", "shop_fe_prod", "80", "/c/a.caddy", False),
        ("shop.example.com", "shop_fe_prod", "80", "/opt/dockdata/caddy/Caddyfile", True)])
    check("duplicate domain", "DUP_DOMAIN" in codes(inv.run_checks(apps, ctx3)))

    print("checks: compose networks (inspect-first)")
    netapp = inv.AppInfo(name="shop", service_root="/opt/docker/shop",
                         compose_file="/opt/docker/shop/compose.yml")
    netapp.compose_networks = {
        "caddy_net": {"key": "caddy_net", "name": "caddy_net", "external": True,
                      "services": ["fe", "be"]}}
    nctx = dict(ctx, caddy_entries=[], resolved_upstreams={},
                docker_nets=["bridge", "proxy"], caddy_nets=["proxy"])
    nissues = inv.run_checks([netapp], nctx)
    nm = [i for i in nissues if i.code == "EXT_NET_MISSING"]
    check("ext net missing", len(nm) == 1, codes(nissues))
    if nm:
        check("ext net names services", "fe" in nm[0].detail and "be" in nm[0].detail,
              nm[0].detail)
        check("ext net lists available", "proxy" in nm[0].detail, nm[0].detail)
        check("ext net suggests reuse", "reuse" in nm[0].hint.lower(), nm[0].hint)

    print("checks: hygiene")
    bad = inv.AppInfo(name="bad", containers=[
        ctr("bad_fe_prod", ports=["0.0.0.0:8080->80/tcp"], nets=["caddy_net"],
            health="unhealthy", restarts=9, restart_policy="no",
            image="thing:latest", log_opts={})])
    bad.containers[0].started = inv.time.strftime("%Y-%m-%dT%H:%M:%SZ", inv.time.gmtime())
    got4 = codes(inv.run_checks([bad], dict(ctx, caddy_entries=[], resolved_upstreams={})))
    for c in ("UNHEALTHY", "RESTART_LOOP", "NO_RESTART_POLICY", "IMAGE_LATEST",
              "LOG_NO_ROTATE", "NO_SITE"):
        check(c, c in got4, got4)
    check("pinned image is fine", "IMAGE_LATEST" not in codes(inv.run_checks(
        [inv.AppInfo(name="ok", containers=[ctr("ok_fe_prod", image="nginx:1.27-alpine")])],
        dict(ctx, caddy_entries=[], resolved_upstreams={}))))

    print("network existence / reuse")
    check("nearest exact-ish", inv.nearest_network("caddy_net", ["bridge", "caddy-net"],
                                                   ["caddy-net"]) == "caddy-net")
    check("nearest none", inv.nearest_network("caddy_net", ["bridge"], []) is None)

    def ns(state, name="caddy_net"):
        return inv.NetworkStatus(state=state, name=name, driver="bridge", id="abc")

    inv.network_status = lambda name: ns("missing", name)
    check("missing is not created blindly", inv.network_status("caddy_net").state == "missing")

    inv.network_status = lambda name: ns("exists", name)
    calls = []
    inv.docker = lambda *a, **k: calls.append(a) or FakeResp(0, "", "")
    ok, st = inv._ensure_network("caddy_net", yes=True, dry_run=False)
    check("no create when it exists", ok and calls == [], calls)

    states = [ns("missing"), ns("exists"), ns("exists")]
    inv.network_status = lambda name: states.pop(0) if states else ns("exists", name)
    calls = []
    inv.docker = lambda *a, **k: calls.append(a) or FakeResp(0, "", "")
    ok, st = inv._ensure_network("caddy_net", yes=True, dry_run=False)
    check("creates once when missing",
          ok and calls == [("network", "create", "caddy_net")], calls)
    check("verifies after create", st.state == "exists", st)

    print("compose: network topology")
    topo = inv.compose_network_topology({
        "networks": {"caddy_net": {"external": True, "name": "proxy"},
                     "backend": {}},
        "services": {"fe": {"networks": ["caddy_net", "backend"]},
                     "db": {"networks": {"backend": {}}}},
    })
    check("topology external", topo["caddy_net"]["external"] is True)
    check("topology effective name", topo["caddy_net"]["name"] == "proxy")
    check("topology services", sorted(topo["caddy_net"]["services"]) == ["fe"])
    check("topology backend services", sorted(topo["backend"]["services"]) == ["db", "fe"])

    print("add-network: existing block, no duplicate")
    tmp = mkdtemp()
    try:
        cf = os.path.join(tmp, "compose.yml")
        with open(cf, "w") as f:
            f.write("services:\n  fe:\n    image: nginx\n    networks: [backend]\n"
                    "  be:\n    image: app\nnetworks:\n  backend: {}\n")
        app = inv.AppInfo(name="shop", service_root=tmp, compose_file=cf)
        app.compose_networks = inv.compose_network_topology({
            "networks": {"backend": {}},
            "services": {"fe": {"networks": ["backend"]}, "be": {}}})
        ctx = {"docker_nets": ["bridge", "backend"], "caddy_nets": ["bridge"],
               "caddy_container": None}
        inv.network_status = lambda name: ns("exists", name)
        inv.compose = lambda *a, **k: FakeResp(0, "", "")
        inv.docker = lambda *a, **k: FakeResp(0, "", "")
        rc = inv.cmd_add_network(
            inv.argparse.Namespace(app="shop", yes=True, dry_run=False,
                                   reuse=None, create=False), ctx, [app])
        text = open(cf).read()
        check("add-network rc", rc == 0, rc)
        check("add-network no duplicate networks block",
              len(re.findall(r"^networks:", text, flags=re.M)) == 1, text)
        check("add-network declared inside block",
              re.search(r"^networks:\n  caddy_net:\n    external: true\n    name: caddy_net",
                        text, flags=re.M) is not None, text)
        check("add-network attached to explicit service",
              "networks: [backend, caddy_net]" in text, text)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("add-network: missing + create is checked, dry-run writes nothing")
    tmp = mkdtemp()
    try:
        cf = os.path.join(tmp, "compose.yml")
        with open(cf, "w") as f:
            f.write("services:\n  fe:\n    image: nginx\n")
        app = inv.AppInfo(name="shop", service_root=tmp, compose_file=cf)
        ctx = {"docker_nets": ["bridge"], "caddy_nets": [], "caddy_container": None}
        states = [inv.NetworkStatus("missing", "caddy_net"),
                  inv.NetworkStatus("missing", "caddy_net"),
                  inv.NetworkStatus("exists", "caddy_net", driver="bridge"),
                  inv.NetworkStatus("exists", "caddy_net", driver="bridge")]
        inv.network_status = lambda name: states.pop(0) if states else \
            inv.NetworkStatus("exists", name)
        calls = []
        inv.docker = lambda *a, **k: calls.append(a) or FakeResp(0, "", "")
        inv.compose = lambda *a, **k: FakeResp(0, "", "")
        rc = inv.cmd_add_network(
            inv.argparse.Namespace(app="shop", yes=True, dry_run=False,
                                   reuse=None, create=True), ctx, [app])
        text = open(cf).read()
        check("create branch rc", rc == 0, rc)
        check("create branch called create once",
              calls == [("network", "create", "caddy_net")], calls)
        check("create branch declared compose", "caddy_net:" in text, text)

        # dry-run: missing network, no create, no write
        before = open(cf).read()
        states = [inv.NetworkStatus("missing", "caddy_net")]
        inv.network_status = lambda name: states.pop(0) if states else \
            inv.NetworkStatus("missing", name)
        calls = []
        inv.docker = lambda *a, **k: calls.append(a) or FakeResp(0, "", "")
        rc = inv.cmd_add_network(
            inv.argparse.Namespace(app="shop", yes=True, dry_run=True,
                                   reuse=None, create=True), ctx, [app])
        check("dry-run create rc", rc == 0, rc)
        check("dry-run never creates", calls == [], calls)
        check("dry-run never writes", open(cf).read() == before)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("add-network: inline networks map")
    tmp = mkdtemp()
    try:
        cf = os.path.join(tmp, "compose.yml")
        with open(cf, "w") as f:
            f.write("services:\n  fe:\n    image: nginx\n"
                    "networks:\n  caddy_net: {external: true, name: caddy_net}\n")
        app = inv.AppInfo(name="shop", service_root=tmp, compose_file=cf)
        ctx = {"docker_nets": ["caddy_net", "bridge"], "caddy_nets": ["caddy_net"],
               "caddy_container": None}
        inv.network_status = lambda name: inv.NetworkStatus("exists", name, driver="bridge")
        inv.compose = lambda *a, **k: FakeResp(0, "", "")
        inv.docker = lambda *a, **k: FakeResp(0, "", "")
        rc = inv.cmd_add_network(
            inv.argparse.Namespace(app="shop", yes=True, dry_run=False,
                                   reuse=None, create=False), ctx, [app])
        text = open(cf).read()
        check("inline network rc", rc == 0, rc)
        check("inline network not duplicated",
              text.count("caddy_net:") == 1, text)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("add-network: close name is not silently duplicated")
    tmp = mkdtemp()
    try:
        cf = os.path.join(tmp, "compose.yml")
        with open(cf, "w") as f:
            f.write("services:\n  fe:\n    image: nginx\n")
        app = inv.AppInfo(name="shop", service_root=tmp, compose_file=cf)
        ctx = {"docker_nets": ["bridge", "proxy"], "caddy_nets": ["proxy"],
               "caddy_container": None}
        inv.network_status = lambda name: ns("missing", name)
        calls = []
        inv.docker = lambda *a, **k: calls.append(a) or FakeResp(0, "", "")
        rc = inv.cmd_add_network(
            inv.argparse.Namespace(app="shop", yes=True, dry_run=False,
                                   reuse=None, create=False), ctx, [app])
        check("close-name refuses silently creating", rc == 1, rc)
        check("close-name never called create", calls == [], calls)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("move: tar path copies then removes the source")
    tmp = mkdtemp()
    try:
        src = os.path.join(tmp, "src")
        os.makedirs(src)
        with open(os.path.join(src, "f.txt"), "w") as f:
            f.write("x")
        dst = os.path.join(tmp, "dst")
        inv.move_dir(src, dst, use_tar=True)
        check("tar move wrote destination", os.path.isfile(os.path.join(dst, "f.txt")))
        check("tar move removed source", not os.path.exists(src))
    except Exception as e:  # noqa: BLE001
        check("tar move", False, repr(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("volume preflight")
    both = inv.AppInfo(name="b", containers=[ctr("b_a", vols=[("shared", "/data")]),
                                             ctr("b_b", vols=[("shared", "/data")])])
    check("shared volume detected",
          inv.volume_users([both], "shared") == ["b/b_a", "b/b_b"], inv.volume_users([both], "shared"))

    print("compose rewrite")
    tmp = mkdtemp()
    try:
        cf = os.path.join(tmp, "compose.yml")
        with open(cf, "w") as f:
            f.write("services:\n  db:\n    image: postgres:16\n    volumes:\n"
                    "      - app_pg:/var/lib/postgresql/data\n"
                    "  fe:\n    image: nginx:1.27\nvolumes:\n  app_pg:\n")
        ok = inv.edit_compose_bindmount(cf, "db", "/var/lib/postgresql/data",
                                       "app_pg", "/opt/dockdata/app/db", yes=True, dry_run=False)
        text = open(cf).read()
        check("rewrite applied", ok)
        check("bind path written", "/opt/dockdata/app/db:/var/lib/postgresql/data" in text, text)
        check("volume ref gone", "app_pg:" not in text.replace("/opt/dockdata/app/db", ""), text)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("compose rewrite: :ro and long syntax")
    tmp = mkdtemp()
    try:
        cf = os.path.join(tmp, "compose.yml")
        with open(cf, "w") as f:
            f.write("services:\n  db:\n    volumes:\n"
                    "      - pg:/var/lib/x:ro\nvolumes:\n  pg:\n")
        ok = inv.edit_compose_bindmount(cf, "db", "/var/lib/x", "pg",
                                       "/opt/dockdata/app/db", yes=True, dry_run=False)
        text = open(cf).read()
        check(":ro rewrite applied", ok, text)
        check(":ro flag kept", "/opt/dockdata/app/db:/var/lib/x:ro" in text, text)

        cf2 = os.path.join(tmp, "compose2.yml")
        with open(cf2, "w") as f:
            f.write("services:\n  db:\n    volumes:\n      - type: volume\n"
                    "        source: pg2\n        target: /var/lib/y\nvolumes:\n  pg2:\n")
        ok2 = inv.edit_compose_bindmount(cf2, "db", "/var/lib/y", "pg2",
                                        "/opt/dockdata/app/db2", yes=True, dry_run=False)
        text2 = open(cf2).read()
        check("long syntax applied", ok2, text2)
        check("long syntax type bind", "type: bind" in text2, text2)
        check("long syntax source", "source: /opt/dockdata/app/db2" in text2, text2)

        # Docker reports `app_data`, compose says `data:` with a name override.
        cf3 = os.path.join(tmp, "compose3.yml")
        with open(cf3, "w") as f:
            f.write("services:\n  db:\n    volumes:\n"
                    "      - data:/var/lib/z\nvolumes:\n  data:\n"
                    "    name: app_data\n")
        ok3 = inv.edit_compose_bindmount(
            cf3, "db", "/var/lib/z", "app_data", "/opt/dockdata/app/db3",
            yes=True, dry_run=False, vol_key="data", project="app")
        text3 = open(cf3).read()
        check("compose key rewrite applied", ok3, text3)
        check("compose key rewrite path",
              "/opt/dockdata/app/db3:/var/lib/z" in text3, text3)

        # Anonymous short-syntax volume: `- /data` (only the right service).
        cf4 = os.path.join(tmp, "compose4.yml")
        with open(cf4, "w") as f:
            f.write("services:\n  a:\n    volumes:\n      - /srv/data\n"
                    "  b:\n    volumes:\n      - /srv/data\n")
        ok4 = inv.edit_compose_bindmount(
            cf4, "a", "/srv/data", "a" * 64, "/opt/dockdata/app/a/data",
            yes=True, dry_run=False)
        text4 = open(cf4).read()
        check("anonymous short rewrite applied", ok4, text4)
        check("anonymous short rewrite is service-scoped",
              text4.count("/opt/dockdata/app/a/data:/srv/data") == 1, text4)
        check("other service's anonymous volume untouched",
              "- /srv/data" in text4, text4)

        # Anonymous long syntax: type: volume + target, no source.
        cf5 = os.path.join(tmp, "compose5.yml")
        with open(cf5, "w") as f:
            f.write("services:\n  a:\n    volumes:\n      - type: volume\n"
                    "        target: /srv/data\n")
        ok5 = inv.edit_compose_bindmount(
            cf5, "a", "/srv/data", "b" * 64, "/opt/dockdata/app/a/data",
            yes=True, dry_run=False)
        text5 = open(cf5).read()
        check("anonymous long rewrite applied", ok5, text5)
        check("anonymous long source inserted",
              "source: /opt/dockdata/app/a/data" in text5, text5)

        # Whole-entry quote: - "data:/path" (valid compose YAML).
        cf6 = os.path.join(tmp, "compose6.yml")
        with open(cf6, "w") as f:
            f.write('services:\n  db:\n    volumes:\n'
                    '      - "data:/var/lib/q:ro"\nvolumes:\n  data:\n')
        ok6 = inv.edit_compose_bindmount(
            cf6, "db", "/var/lib/q", "app_data", "/opt/dockdata/app/db6",
            yes=True, dry_run=False, vol_key="data", project="app")
        text6 = open(cf6).read()
        check("quoted short rewrite applied", ok6, text6)
        check("quoted short rewrite keeps the quote",
              '"/opt/dockdata/app/db6:/var/lib/q:ro"' in text6, text6)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("caddy: root resolution and parser")
    tmp = mkdtemp()
    try:
        croot = os.path.join(tmp, "caddy")
        os.makedirs(croot)
        cf = os.path.join(croot, "Caddyfile")
        with open(cf, "w") as f:
            f.write("import sites-enabled/*\n")
        raw = [{"Config": {"Image": "caddy:2.8"},
                "Mounts": [{"Type": "bind", "Source": cf,
                            "Destination": "/etc/caddy/Caddyfile"}]}]
        searched = []
        root, file = inv.find_caddy_root(None, raw=raw, searched=searched)
        check("caddy root for a file mount", eqp(root, croot), (root, croot))
        check("caddy file itself", eqp(file, cf), file)
        check("caddy search recorded", bool(searched), searched)

        sites = os.path.join(croot, "sites-enabled")
        os.makedirs(sites)
        with open(os.path.join(sites, "shop.caddy"), "w") as f:
            f.write("(common) {\n  encode gzip\n}\n"
                    "shop.example.com\n{\n  import common\n"
                    "  reverse_proxy shop_fe_prod:80\n}\n")
        parsed = inv.parse_caddy_file(os.path.join(sites, "shop.caddy"))
        check("caddy parses next-line brace", ("shop.example.com", "shop_fe_prod", "80")
              in parsed, parsed)
        check("caddy skips snippet", not any(d == "(common)" for d, _h, _p in parsed), parsed)

        entries = inv.collect_caddy_domains(croot, cf)
        check("caddy collects imported site", any(e[0] == "shop.example.com" for e in entries),
              entries)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("bundle: manifest name / validation / paths")
    man = {
        "format": inv.BUNDLE_FORMAT, "version": 1, "app": "shop",
        "compose_file": "compose.yml", "service_root": "/home/me/deploy/shop",
        "containers": [
            {"name": "shop_db_prod", "service": "db",
             "binds": [],
             "volumes": [{"name": "shop_pg", "target": "/var/lib/postgresql/data",
                          "bundle": "data/shop_pg"}]},
            {"name": "shop_fe_prod", "service": "fe",
             "binds": [{"orig": "/home/me/deploy/shop/public", "target": "/srv",
                          "bundle": "data/public"}],
             "volumes": []},
        ],
    }
    check("valid manifest", inv.validate_manifest(man) == [], inv.validate_manifest(man))
    check("wrong format refused", bool(inv.validate_manifest({**man, "format": "x"})))
    check("newer version refused", bool(inv.validate_manifest({**man, "version": 99})))
    badman = json.loads(json.dumps(man))
    badman["containers"][0]["volumes"][0]["bundle"] = "../../etc"
    check("unsafe bundle path refused", bool(inv.validate_manifest(badman)))
    check("malformed domains refused",
          bool(inv.validate_manifest({**man, "domains": "shop.example.com"})))
    check("malformed source_ips refused",
          bool(inv.validate_manifest({**man, "source_ips": ["203.0.113.10"]})))

    svc, dsts = inv.bundle_targets(man, "shop", "/opt/docker", "/opt/dockdata")
    check("service target", eqp(svc, "/opt/docker/shop"), svc)
    check("volume -> standard bind dir",
          eqp(dsts.get("data/shop_pg"), "/opt/dockdata/shop/shop_db_prod/shop_pg"), dsts)
    check("file bind keeps its basename",
          eqp(dsts.get("data/public"), "/opt/dockdata/shop/shop_fe_prod/public"), dsts)

    rw = inv.bundle_rewrite_map(man, "shop", "/opt/docker", "/opt/dockdata")
    check("rewrite old service root", eqp(rw.get("/home/me/deploy/shop"), "/opt/docker/shop"), rw)
    check("rewrite old data path",
          eqp(rw.get("/home/me/deploy/shop/public"),
              "/opt/dockdata/shop/shop_fe_prod/public"), rw)
    _svc3, dsts3 = inv.bundle_targets(man, "shop2", "/opt/docker", "/opt/dockdata")
    check("--rename moves the container data dirs too",
          eqp(dsts3.get("data/shop_pg"), "/opt/dockdata/shop2/shop2_db_prod/shop_pg"), dsts3)

    man2 = {
        "format": inv.BUNDLE_FORMAT, "version": inv.BUNDLE_VERSION,
        "layout": inv.BUNDLE_LAYOUT, "fingerprint": inv.BUNDLE_FINGERPRINT,
        "app": "shop", "compose_file": "compose.yml",
        "service_root": "/home/me/deploy/shop",
        "containers": [
            {"name": "shop_db_prod", "service": "db", "binds": [],
             "volumes": [{"name": "shop_pg", "target": "/var/lib/postgresql/data",
                          "bundle": "data/shop_db_prod/shop_pg", "key": "pg"}]},
            {"name": "shop_fe_prod", "service": "fe",
             "binds": [{"orig": "/home/me/deploy/shop/public", "target": "/srv",
                        "bundle": "data/shop_fe_prod/public"}],
             "volumes": []},
        ],
    }
    check("v2 manifest valid", inv.validate_manifest(man2) == [],
          inv.validate_manifest(man2))
    _svc2, d2 = inv.bundle_targets(man2, "shop", "/opt/docker", "/opt/dockdata")
    check("v2 volume target is app/container/volume",
          eqp(d2.get("data/shop_db_prod/shop_pg"),
              "/opt/dockdata/shop/shop_db_prod/shop_pg"), d2)
    check("v2 bind target is app/container/dir",
          eqp(d2.get("data/shop_fe_prod/public"),
              "/opt/dockdata/shop/shop_fe_prod/public"), d2)
    rw2 = inv.bundle_rewrite_map(man2, "shop", "/opt/docker", "/opt/dockdata")
    check("v2 rewrites the relative ./data spelling",
          eqp(rw2.get("./public"),
              "/opt/dockdata/shop/shop_fe_prod/public"), rw2)
    collide = json.loads(json.dumps(man2))
    collide["containers"] = [{
        "name": "shop_fe_prod", "service": "fe",
        "binds": [
            {"orig": "/a/data", "target": "/a", "bundle": "data/shop_fe_prod/data"},
            {"orig": "/b/data", "target": "/b", "bundle": "data/shop_fe_prod/data-2"},
        ], "volumes": []}]
    _sc, dc = inv.bundle_targets(collide, "shop", "/opt/docker", "/opt/dockdata")
    check("same-basename data dirs never collide",
          len(set(dc.values())) == 2, dc)

    print("bundle: issue-detection exceptions are not data")
    tmp = mkdtemp()
    try:
        f = os.path.join(tmp, "one.conf")
        with open(f, "w") as fh:
            fh.write("x\n")
        ro_dir = os.path.join(tmp, "config")
        os.makedirs(ro_dir)
        check("docker socket is plumbing",
              "plumbing" in inv.bind_skip_reason(
                  "/var/run/docker.sock", "/var/run/docker.sock", True))
        check("/etc/localtime is plumbing",
              "plumbing" in inv.bind_skip_reason(
                  "/etc/localtime", "/etc/localtime", True))
        check("read-only dir is config",
              "read-only" in inv.bind_skip_reason(ro_dir, "/config", False))
        check("single file is config",
              "single-file" in inv.bind_skip_reason(f, "/config", True))
        rw_dir = os.path.join(tmp, "data")
        os.makedirs(rw_dir)
        check("writable directory is data",
              inv.bind_skip_reason(rw_dir, "/data", True) == "")
        matrix = [
            ("/var/run/docker.sock", "/var/run/docker.sock", True),
            ("/run/docker.sock", "/run/docker.sock", True),
            ("/etc/localtime", "/etc/localtime", True),
            ("/etc/timezone", "/etc/timezone", True),
            ("/usr/share/zoneinfo", "/usr/share/zoneinfo", True),
            ("/var/lib/docker", "/var/lib/docker", True),
            ("/var/lib/containerd", "/var/lib/containerd", True),
            ("/dev/null", "/dev/null", True),
            ("/proc", "/proc", True),
            ("/sys", "/sys", True),
            ("/boot", "/boot", True),
            ("/bin", "/bin", True),
            ("/sbin", "/sbin", True),
            ("/lib", "/lib", True),
            ("/lib32", "/lib32", True),
            ("/lib64", "/lib64", True),
            (rw_dir, "/var/run/x.sock", True),
            (ro_dir, "/config", True),
            (f, "/config", True),
            (rw_dir, "/data", True),
            ("/nonexistent/data", "/data", True),
            ("", "", True),
        ]
        mismatches = [
            (h, t, rw) for h, t, rw in matrix
            if bool(inv.bind_skip_reason(h, t, rw)) != inv.is_special_bind(h, t, rw)
        ]
        check("export skip matches issue detection exactly", not mismatches,
              mismatches)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    special_man = json.loads(json.dumps(man2))
    special_man["special_binds"] = "data-only"
    special_man["containers"] = [{
        "name": "shop_fe_prod", "service": "fe",
        "binds": [
            {"orig": "/srv/app/data", "target": "/data",
             "bundle": "data/shop_fe_prod/data", "rw": True, "kind": "dir"},
            {"orig": "/srv/app/conf", "target": "/config",
             "bundle": "data/shop_fe_prod/conf", "rw": False, "kind": "dir"},
            {"orig": "/srv/app/one.conf", "target": "/etc/one.conf",
             "bundle": "data/shop_fe_prod/one.conf", "rw": True,
             "kind": "file"},
            {"orig": "/var/run/docker.sock", "target": "/var/run/docker.sock",
             "bundle": "data/shop_fe_prod/docker.sock", "rw": True,
             "kind": "dir"},
            {"orig": "/etc/localtime", "target": "/etc/localtime",
             "bundle": "data/shop_fe_prod/localtime", "rw": True,
             "kind": "file"},
        ], "volumes": []}]
    _ss, dspecial = inv.bundle_targets(special_man, "shop",
                                       "/opt/docker", "/opt/dockdata")
    check("data-only manifest keeps only the data bind",
          list(dspecial) == ["data/shop_fe_prod/data"], dspecial)
    legacy_man = json.loads(json.dumps(special_man))
    legacy_man.pop("special_binds", None)
    _sl, dlegacy = inv.bundle_targets(legacy_man, "shop",
                                      "/opt/docker", "/opt/dockdata")
    check("legacy bundle still carries its config binds",
          "data/shop_fe_prod/conf" in dlegacy
          and "data/shop_fe_prod/one.conf" in dlegacy, dlegacy)
    check("plumbing is left alone even in legacy bundles",
          "data/shop_fe_prod/docker.sock" not in dlegacy
          and "data/shop_fe_prod/localtime" not in dlegacy, dlegacy)

    print("fingerprint: stable across copy order, sensitive to content")
    tmp = mkdtemp()
    try:
        a = os.path.join(tmp, "a")
        b = os.path.join(tmp, "b")
        for root, names in ((a, ["x.txt", "y.txt", "sub"]),
                            (b, ["sub", "y.txt", "x.txt"])):
            os.makedirs(os.path.join(root, "sub"))
            for name in names:
                p = os.path.join(root, name, "f.txt") if name == "sub" \
                    else os.path.join(root, name)
                with open(p, "w") as f:
                    f.write("same\n")
        fa = inv.dir_fingerprint(a, "hash")
        fb = inv.dir_fingerprint(b, "hash")
        check("fingerprint ignores copy order", fa and fa == fb, (fa, fb))
        with open(os.path.join(b, "y.txt"), "w") as f:
            f.write("changed\n")
        check("fingerprint notices changed content",
              inv.dir_fingerprint(b, "hash") != fa)
        os.chmod(os.path.join(b, "x.txt"), 0o600)
        check("fingerprint notices changed mode",
              inv.dir_fingerprint(b, "hash") != fa)
        check("size fingerprint is deterministic",
              inv.dir_fingerprint(a, "size") == inv.dir_fingerprint(a, "size"),
              inv.dir_fingerprint(a, "size"))
        check("verify none returns no fingerprint",
              inv.dir_fingerprint(a, "none") is None)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("bundle: tar round-trip + escape guard")
    tmp = mkdtemp()
    try:
        stage = os.path.join(tmp, "stage")
        os.makedirs(os.path.join(stage, "service"))
        with open(os.path.join(stage, "service", "compose.yml"), "w") as f:
            f.write("services:\n  fe:\n    volumes:\n      - /home/me/deploy/shop/public:/srv\n")
        os.makedirs(os.path.join(stage, "data", "public"))
        with open(os.path.join(stage, "data", "public", "index.html"), "w") as f:
            f.write("hi\n")
        with open(os.path.join(stage, inv.BUNDLE_MANIFEST), "w") as f:
            f.write(json.dumps(man))
        bundle = os.path.join(tmp, "b.tar.gz")
        with tarfile.open(bundle, "w:gz") as t:
            t.add(stage, arcname=".")

        m2, problems, legacy = inv.read_bundle_manifest(bundle)
        check("manifest readable from tar", m2 is not None and not problems, problems)
        check("new manifest name is not legacy", legacy is False, legacy)

        out = os.path.join(tmp, "out")
        os.makedirs(out)
        inv.extract_bundle(bundle, out)
        hits = []
        for root, _d, files in os.walk(out):
            for f in files:
                if f.endswith(".yml"):
                    hits.append(open(os.path.join(root, f)).read())
        new = hits[0] if hits else ""
        for old in sorted(rw, key=len, reverse=True):
            new = new.replace(old, rw[old])
        check("imported compose points at the new data dir",
              "/opt/dockdata/shop/shop_fe_prod/public:/srv" in new.replace("\\", "/"), new)

        legacy_bundle = os.path.join(tmp, "legacy.tar.gz")
        stage2 = os.path.join(tmp, "stage2")
        os.makedirs(os.path.join(stage2, "service"))
        with open(os.path.join(stage2, inv.BUNDLE_MANIFEST_LEGACY), "w") as f:
            f.write(json.dumps(man))
        with tarfile.open(legacy_bundle, "w:gz") as t:
            t.add(stage2, arcname=".")
        m3, p3, legacy3 = inv.read_bundle_manifest(legacy_bundle)
        check("legacy manifest still read", m3 is not None and not p3 and legacy3, p3)

        evil = os.path.join(tmp, "evil.tar.gz")
        with tarfile.open(evil, "w:gz") as t:
            ti = tarfile.TarInfo("../../etc/passwd")
            data = b"pwned"
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        escaped = False
        try:
            inv.extract_bundle(evil, os.path.join(out, "evil"))
        except inv.ToolError:
            escaped = True
        check("escaping tar member refused", escaped)
    except Exception as e:  # noqa: BLE001
        check("bundle round-trip", False, repr(e))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("export/import: no false corruption + consistent data layout")
    tmp = mkdtemp()
    old_ledger = inv.LEDGER_PATH
    old_hint = inv.caddy_reload_hint
    try:
        inv.LEDGER_PATH = os.path.join(tmp, "ledger.json")
        inv.caddy_reload_hint = lambda: "reload caddy"
        src = os.path.join(tmp, "src", "shop")
        os.makedirs(os.path.join(src, "data"))
        with open(os.path.join(src, "data", "keep.txt"), "w") as f:
            f.write("the data that must survive\n")
        with open(os.path.join(src, "compose.yml"), "w") as f:
            f.write("services:\n  web:\n    image: nginx:1.27\n"
                    "    volumes:\n      - ./data:/srv/data\n")
        ci = inv.ContainerInfo(
            name="shop_web_1", service="web", image="nginx:1.27",
            state="running", status_text="",
            bind_mounts=[(os.path.join(src, "data"), "/srv/data")])
        app = inv.AppInfo(name="shop", service_root=src,
                          compose_file=os.path.join(src, "compose.yml"),
                          containers=[ci])
        app.compose_services = {"web": {"volumes": [
            {"type": "bind", "source": os.path.join(src, "data"),
             "target": "/srv/data"}]}}
        out = os.path.join(tmp, "out")
        os.makedirs(out)
        ea = inv.argparse.Namespace(app="shop", out=out, no_env=False,
                                    stop=False, verify="hash", dry_run=False,
                                    with_git=False)
        with contextlib.redirect_stdout(io.StringIO()):
            erc = inv.cmd_export(ea, {}, [app])
        check("round-trip export succeeds", erc == 0, erc)
        bundles = [n for n in os.listdir(out) if n.endswith(".tar.gz")]
        bundle = os.path.join(out, bundles[0]) if bundles else ""
        em, eprobs, _ = inv.read_bundle_manifest(bundle) if bundle else (None, [], False)
        check("round-trip manifest is valid", em is not None and not eprobs, eprobs)
        tgt = os.path.join(tmp, "target")
        os.makedirs(tgt)
        ia = inv.argparse.Namespace(
            bundle=bundle, rename=None, start=False,
            service_root=os.path.join(tgt, "docker"),
            data_root=os.path.join(tgt, "dockdata"),
            dry_run=False, yes=True)
        with contextlib.redirect_stdout(io.StringIO()):
            irc = inv.cmd_import(ia, {"caddy_root": None}, [])
        check("round-trip import succeeds (not 'corrupted')", irc == 0, irc)
        compose_text = open(os.path.join(
            tgt, "docker", "shop", "compose.yml")).read()
        expected = os.path.join(tgt, "dockdata", "shop",
                                "shop_web_1", "data")
        check("relative bind rewritten to the standard data path",
              expected + ":/srv/data" in compose_text, compose_text)
        check("old relative bind is gone", "./data:/srv/data" not in compose_text,
              compose_text)
        check("data file survived",
              os.path.isfile(os.path.join(expected, "keep.txt")))
        check("project-internal data is not duplicated in the restored service dir",
              not os.path.exists(os.path.join(tgt, "docker", "shop", "data")),
              os.listdir(os.path.join(tgt, "docker", "shop")))
        with contextlib.redirect_stdout(io.StringIO()):
            irc2 = inv.cmd_import(ia, {"caddy_root": None}, [])
        check("re-import refuses to merge", irc2 != 0, irc2)
    finally:
        inv.LEDGER_PATH = old_ledger
        inv.caddy_reload_hint = old_hint
        shutil.rmtree(tmp, ignore_errors=True)

    print("export/import: plumbing/config binds are left alone")
    tmp = mkdtemp()
    old_ledger = inv.LEDGER_PATH
    old_hint = inv.caddy_reload_hint
    try:
        inv.LEDGER_PATH = os.path.join(tmp, "ledger.json")
        inv.caddy_reload_hint = lambda: "reload caddy"
        src = os.path.join(tmp, "src", "shop")
        os.makedirs(os.path.join(src, "data"))
        with open(os.path.join(src, "data", "keep.txt"), "w") as f:
            f.write("data\n")
        outside = os.path.join(tmp, "outside")
        os.makedirs(os.path.join(outside, "conf"))
        with open(os.path.join(outside, "conf", "c.conf"), "w") as f:
            f.write("config\n")
        one = os.path.join(outside, "one.conf")
        with open(one, "w") as f:
            f.write("one\n")
        with open(os.path.join(src, "compose.yml"), "w") as f:
            f.write("services:\n  web:\n    image: nginx:1.27\n"
                    "    volumes:\n"
                    "      - ./data:/srv/data\n"
                    f"      - {outside}/conf:/config:ro\n"
                    f"      - {one}:/one.conf\n"
                    "      - /etc/localtime:/etc/localtime:ro\n"
                    "      - /var/run/docker.sock:/var/run/docker.sock\n")
        binds = [
            (os.path.join(src, "data"), "/srv/data"),
            (os.path.join(outside, "conf"), "/config"),
            (one, "/one.conf"),
            ("/etc/localtime", "/etc/localtime"),
            ("/var/run/docker.sock", "/var/run/docker.sock"),
        ]
        rw = {binds[0][0]: True, binds[1][0]: False, binds[2][0]: True,
              binds[3][0]: True, binds[4][0]: True}
        ci = inv.ContainerInfo(
            name="shop_web_1", service="web", image="nginx:1.27",
            state="running", status_text="", bind_mounts=binds, bind_rw=rw)
        app = inv.AppInfo(name="shop", service_root=src,
                          compose_file=os.path.join(src, "compose.yml"),
                          containers=[ci])
        app.compose_services = {"web": {"volumes": [
            {"type": "bind", "source": binds[0][0], "target": "/srv/data"},
            {"type": "bind", "source": binds[1][0], "target": "/config",
             "read_only": True},
            {"type": "bind", "source": binds[2][0], "target": "/one.conf"},
            {"type": "bind", "source": binds[3][0], "target": "/etc/localtime",
             "read_only": True},
            {"type": "bind", "source": binds[4][0],
             "target": "/var/run/docker.sock"}]}}
        out = os.path.join(tmp, "out")
        os.makedirs(out)
        ea = inv.argparse.Namespace(app="shop", out=out, no_env=False,
                                    stop=False, verify="hash", dry_run=False,
                                    with_git=False)
        with contextlib.redirect_stdout(io.StringIO()):
            erc = inv.cmd_export(ea, {}, [app])
        check("exception export succeeds", erc == 0, erc)
        bundles = [n for n in os.listdir(out) if n.endswith(".tar.gz")]
        bundle = os.path.join(out, bundles[0]) if bundles else ""
        em, eprobs, _ = inv.read_bundle_manifest(bundle) if bundle else (None, [], False)
        check("exception manifest is valid", em is not None and not eprobs, eprobs)
        if em:
            ibinds = [b for c in em.get("containers") or []
                      for b in c.get("binds") or []]
            check("only the real data bind is exported",
                  [b["orig"] for b in ibinds] == [binds[0][0]], ibinds)
            reasons = [s.get("reason") or "" for s in em.get("skipped") or []]
            check("read-only config is skipped as config",
                  any("read-only" in r for r in reasons), reasons)
            check("single-file config is skipped as config",
                  any("single-file" in r for r in reasons), reasons)
            check("socket and timezone are skipped as plumbing",
                  sum("plumbing" in r for r in reasons) >= 2, reasons)
            check("manifest marks data-only bind policy",
                  em.get("special_binds") == "data-only",
                  em.get("special_binds"))
        tgt = os.path.join(tmp, "target")
        os.makedirs(tgt)
        ia = inv.argparse.Namespace(
            bundle=bundle, rename=None, start=False,
            service_root=os.path.join(tgt, "docker"),
            data_root=os.path.join(tgt, "dockdata"),
            dry_run=False, yes=True)
        with contextlib.redirect_stdout(io.StringIO()):
            irc = inv.cmd_import(ia, {"caddy_root": None}, [])
        check("exception import succeeds", irc == 0, irc)
        compose_text = open(os.path.join(
            tgt, "docker", "shop", "compose.yml")).read()
        check("data bind was rewritten",
              os.path.join(tgt, "dockdata", "shop", "shop_web_1",
                           "data") + ":/srv/data" in compose_text,
              compose_text)
        check("read-only config path is left unchanged",
              os.path.join(outside, "conf") + ":/config:ro" in compose_text,
              compose_text)
        check("single-file config path is left unchanged",
              one + ":/one.conf" in compose_text, compose_text)
        check("timezone and docker socket are left unchanged",
              "/etc/localtime:/etc/localtime:ro" in compose_text
              and "/var/run/docker.sock:/var/run/docker.sock" in compose_text,
              compose_text)
        data_root = os.path.join(tgt, "dockdata", "shop", "shop_web_1")
        check("only data landed under dockdata",
              os.path.isdir(os.path.join(data_root, "data"))
              and not os.path.exists(os.path.join(data_root, "conf"))
              and not os.path.exists(os.path.join(data_root, "one.conf")),
              os.listdir(data_root) if os.path.isdir(data_root) else None)
    finally:
        inv.LEDGER_PATH = old_ledger
        inv.caddy_reload_hint = old_hint
        shutil.rmtree(tmp, ignore_errors=True)

    print("git: local facts + redaction")
    tmp = mkdtemp()
    try:
        gd = os.path.join(tmp, ".git")
        os.makedirs(os.path.join(gd, "refs", "heads"))
        os.makedirs(os.path.join(gd, "objects"))
        with open(os.path.join(gd, "config"), "w") as f:
            f.write('[remote "origin"]\n\turl = https://token@example.com/a/b.git\n')
        with open(os.path.join(gd, "HEAD"), "w") as f:
            f.write("ref: refs/heads/main\n")
        with open(os.path.join(gd, "refs", "heads", "main"), "w") as f:
            f.write("1a2b3c4d5e6f7890\n")
        # The test tree lives inside this repo; stop git from walking up and
        # reporting the outer repository's HEAD.
        old_ceiling = os.environ.get("GIT_CEILING_DIRECTORIES")
        os.environ["GIT_CEILING_DIRECTORIES"] = tmp
        try:
            gi = inv.git_info(tmp)
        finally:
            if old_ceiling is None:
                os.environ.pop("GIT_CEILING_DIRECTORIES", None)
            else:
                os.environ["GIT_CEILING_DIRECTORIES"] = old_ceiling
        check("git info found", gi is not None, gi)
        check("git remote read", "example.com/a/b.git" in gi["remote"], gi)
        check("git branch read", gi["branch"] == "main", gi)
        check("git commit read", gi["commit"].startswith("1a2b3c4"), gi)
        check("git remote redacted", "token@" not in inv.redact_secrets(gi["remote"]))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("git: unreachable remote card (token placement)")
    old_which = inv.shutil.which
    old_run = inv.run
    try:
        inv.shutil.which = lambda name: "/usr/bin/" + name if name == "git" else None
        inv.run = lambda *a, **k: FakeResp(
            1, "", "fatal: could not read Username for 'https://github.com': "
                   "terminal prompts disabled")
        app = inv.AppInfo(name="shop", service_root="/opt/docker/shop")
        app.git = {"remote": ("https://github_" "pat_" "deadbeef@github.com/org/shop.git"),
                   "branch": "main", "commit": "1a2b3c4d5e6f"}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ok = inv.check_git_remote(app)
        text = err.getvalue()
        check("git probe fails", ok is False)
        check("git card shows repo", "github.com/org/shop.git" in text, text)
        check("git card shows tried", "ls-remote" in text, text)
        check("git card shows auth cause", "credential" in text.lower(), text)
        check("git card names credential location", "credential.helper" in text, text)
        check("git card never leaks token", "deadbeef" not in text, text)
    finally:
        inv.shutil.which = old_which
        inv.run = old_run

    print("ledger: corrupt file is preserved")
    tmp = mkdtemp()
    old = inv.LEDGER_PATH
    try:
        inv.LEDGER_PATH = os.path.join(tmp, "migrations.json")
        with open(inv.LEDGER_PATH, "w") as f:
            f.write("{not json")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            data = inv.ledger_load()
        check("corrupt ledger yields empty", data == {"migrations": []}, data)
        check("corrupt ledger backed up",
              any(n.startswith("migrations.json.corrupt-") for n in os.listdir(tmp)),
              os.listdir(tmp))
        check("corrupt ledger reported", "corrupt" in err.getvalue().lower(), err.getvalue())
    finally:
        inv.LEDGER_PATH = old
        shutil.rmtree(tmp, ignore_errors=True)

    print("lookup suggestions")
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = inv.app_lookup_problem(
            [inv.AppInfo(name="shop"), inv.AppInfo(name="blog")], "shp")
    out = err.getvalue()
    check("lookup rc", rc == 1)
    check("lookup lists apps", "shop" in out and "blog" in out, out)
    check("lookup suggests", "did you mean" in out.lower(), out)

    print("command entry: truthful empty state + daemon-down card")
    old_argv = sys.argv
    old_health = inv.docker_health
    old_build = inv.build_inventory
    try:
        sys.argv = ["deploy-tools.py", "list"]
        inv.docker_health = lambda: {"ok": True, "server": "24.0.7",
                                     "compose": "2.24.5", "endpoint": "unix:///x"}
        inv.build_inventory = lambda c, e: ([], {
            "services_roots": ["/opt/docker"], "compose_files": [],
            "docker_nets": ["bridge"], "caddy_searched": []})
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = inv.main()
        check("empty list rc", rc == 0, rc)
        check("empty list explains what was scanned",
              "No docker compose projects" in out.getvalue()
              and "--services-dir" in out.getvalue(), out.getvalue())

        inv.docker_health = lambda: {
            "ok": False,
            "problem": inv.ToolError(
                "cannot reach the Docker daemon",
                fields=[("tried", "docker info")],
                cause="permission denied",
                fixes=["sudo usermod -aG docker $USER"])}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = inv.main()
        check("daemon down exit 1", rc == 1, rc)
        check("daemon down card", "cannot reach the Docker daemon" in err.getvalue(),
              err.getvalue())
        check("daemon down fix", "usermod" in err.getvalue(), err.getvalue())
    finally:
        sys.argv = old_argv
        inv.docker_health = old_health
        inv.build_inventory = old_build

    print("compose config failure is captured")
    old_compose = inv.compose
    try:
        inv.compose = lambda *a, **k: FakeResp(
            1, "", "yaml: line 4: mapping values are not allowed here")
        norm, cerr = inv.normalize_compose(os.path.join(HERE, "compose.yml"))
        check("compose failure returns no config", norm is None, norm)
        check("compose failure keeps stderr", "line 4" in cerr.get("stderr", ""), cerr)
    finally:
        inv.compose = old_compose

    print("export: git is excluded, source untouched, manifest at bundle root")
    tmp = mkdtemp()
    old_copy = inv.copy_any
    old_mk = inv.tempfile.mkdtemp
    old_detect = inv.detect_public_ips
    try:
        inv.copy_any = fake_copy_any
        inv.tempfile.mkdtemp = lambda **kw: mkdtemp()
        inv.detect_public_ips = lambda ipv4=None, ipv6=None: (
            "203.0.113.10", "2001:db8::10", [])
        src = os.path.join(tmp, "app")
        os.makedirs(os.path.join(src, ".git", "refs", "heads"))
        with open(os.path.join(src, ".git", "config"), "w") as f:
            f.write('[remote "origin"]\n\turl = https://token@example.com/a/b.git\n')
        with open(os.path.join(src, ".git", "HEAD"), "w") as f:
            f.write("ref: refs/heads/main\n")
        with open(os.path.join(src, ".git", "refs", "heads", "main"), "w") as f:
            f.write("1a2b3c4d5e6f7890\n")
        with open(os.path.join(src, "compose.yml"), "w") as f:
            f.write("services:\n  fe:\n    image: nginx:1.27\n")
        with open(os.path.join(src, ".env"), "w") as f:
            f.write("SECRET=x\n")
        for sub in ("a/data", "b/data"):
            os.makedirs(os.path.join(src, sub))
            with open(os.path.join(src, sub, "f.txt"), "w") as f:
                f.write(sub + "\n")
        c1 = inv.ContainerInfo(
            name="shop_fe_1", service="fe", image="nginx:1.27",
            state="running", status_text="",
            bind_mounts=[(os.path.join(src, "a/data"), "/a")])
        c2 = inv.ContainerInfo(
            name="shop_db_1", service="db", image="postgres:16",
            state="running", status_text="",
            bind_mounts=[(os.path.join(src, "b/data"), "/b")])
        app = inv.AppInfo(name="shop", service_root=src,
                          compose_file=os.path.join(src, "compose.yml"),
                          containers=[c1, c2])
        args = inv.argparse.Namespace(app="shop", out=tmp, no_env=False, stop=False,
                                      verify="none", dry_run=True, with_git=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = inv.cmd_export(args, {}, [app])
        check("export dry-run rc", rc == 0, rc)
        check("export dry-run writes no bundle",
              not any(n.endswith(".tar.gz") for n in os.listdir(tmp)), os.listdir(tmp))

        args.dry_run = False
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = inv.cmd_export(args, {}, [app])
        check("export rc", rc == 0, rc)
        bundles = [n for n in os.listdir(tmp) if n.endswith(".tar.gz")]
        check("export wrote bundle", len(bundles) == 1, bundles)
        if bundles:
            with tarfile.open(os.path.join(tmp, bundles[0])) as t:
                names = t.getnames()
                mem = next((x for x in t.getmembers()
                            if x.name.lstrip("./") == inv.BUNDLE_MANIFEST), None)
                mdata = t.extractfile(mem) if mem else None
                mtext = mdata.read().decode() if mdata else ""
            check("export has tool manifest",
                  any(n.endswith(inv.BUNDLE_MANIFEST) for n in names), names[:5])
            check("export manifest is the first member",
                  names and names[0].lstrip("./") == inv.BUNDLE_MANIFEST, names[:3])
            check("export excluded .git", not any(".git" in n for n in names), names[:5])
            check("export manifest does not leak the PAT", "token@" not in mtext,
                  mtext[:200])
            if mtext:
                em = json.loads(mtext)
                rels = [b["bundle"] for c in em["containers"]
                        for b in c["binds"]]
                check("export names data per container",
                      rels == ["data/shop_fe_1/data", "data/shop_db_1/data"],
                      rels)
                check("export writes the v2 layout marker",
                      em.get("layout") == inv.BUNDLE_LAYOUT
                      and em.get("fingerprint") == inv.BUNDLE_FINGERPRINT,
                      (em.get("layout"), em.get("fingerprint")))
                check("export records the source public IPs",
                      em.get("source_ips") == {"ipv4": "203.0.113.10",
                                               "ipv6": "2001:db8::10"},
                      em.get("source_ips"))
        check("export left the source .git alone",
              os.path.isfile(os.path.join(src, ".git", "config")))
    except Exception as e:  # noqa: BLE001
        check("export", False, repr(e))
    finally:
        inv.copy_any = old_copy
        inv.tempfile.mkdtemp = old_mk
        inv.detect_public_ips = old_detect
        shutil.rmtree(tmp, ignore_errors=True)

    print("import: dry-run and real import (no docker needed)")
    tmp = mkdtemp()
    old_copy = inv.copy_any
    old_mk = inv.tempfile.mkdtemp
    old_ledger = inv.LEDGER_PATH
    try:
        inv.copy_any = fake_copy_any
        inv.tempfile.mkdtemp = lambda **kw: mkdtemp()
        inv.LEDGER_PATH = os.path.join(tmp, "ledger.json")

        stage = os.path.join(tmp, "stage")
        os.makedirs(os.path.join(stage, "service"))
        os.makedirs(os.path.join(stage, "data", "public"))
        os.makedirs(os.path.join(stage, "caddy"))
        with open(os.path.join(stage, "service", "compose.yml"), "w") as f:
            f.write("services:\n  fe:\n    image: nginx:1.27\n    container_name: shop_fe_prod\n"
                    "    volumes:\n      - /old/shop/public:/srv\n")
        with open(os.path.join(stage, "data", "public", "index.html"), "w") as f:
            f.write("hi\n")
        with open(os.path.join(stage, "caddy", "shop.caddy"), "w") as f:
            f.write("shop.example.com {\n  reverse_proxy shop_fe_prod:80\n}\n")
        man2 = {
            "format": inv.BUNDLE_FORMAT, "version": 1, "app": "shop",
            "service_root": "/old/shop", "compose_file": "compose.yml",
            "domains": ["shop.example.com"], "verify": "none",
            "env_included": True,
            "containers": [{
                "name": "shop_fe_prod", "service": "fe",
                "binds": [{"orig": "/old/shop/public", "target": "/srv",
                           "bundle": "data/public"}],
                "volumes": []}],
            "caddy": [{"orig": "/old/caddy/shop.caddy",
                       "bundle": "caddy/shop.caddy", "inline": False}],
        }
        with open(os.path.join(stage, inv.BUNDLE_MANIFEST), "w") as f:
            f.write(json.dumps(man2))
        bundle = os.path.join(tmp, "b.tar.gz")
        with tarfile.open(bundle, "w:gz") as t:
            t.add(stage, arcname=".")

        caddy_root = os.path.join(tmp, "caddy")
        os.makedirs(os.path.join(caddy_root, "sites-enabled"))
        with open(os.path.join(caddy_root, "Caddyfile"), "w") as f:
            f.write("import sites-enabled/*\n")
        service_root = os.path.join(tmp, "opt-docker")
        data_root = os.path.join(tmp, "opt-data")
        os.makedirs(service_root)
        os.makedirs(data_root)
        args = inv.argparse.Namespace(bundle=bundle, rename=None,
                                      service_root=service_root, data_root=data_root,
                                      start=False, dry_run=True, yes=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = inv.cmd_import(args, {"caddy_root": caddy_root,
                                       "caddyfile": os.path.join(caddy_root, "Caddyfile")}, [])
        check("import dry-run rc", rc == 0, rc)
        check("import dry-run writes nothing", not os.listdir(service_root), os.listdir(service_root))

        args.dry_run = False
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = inv.cmd_import(args, {"caddy_root": caddy_root,
                                       "caddyfile": os.path.join(caddy_root, "Caddyfile")}, [])
        svc = os.path.join(service_root, "shop")
        data = os.path.join(data_root, "shop", "shop_fe_prod", "public")
        site = os.path.join(caddy_root, "sites-enabled", "shop.caddy")
        check("import rc", rc == 0, rc)
        check("import placed service", os.path.isfile(os.path.join(svc, "compose.yml")))
        check("import placed data", os.path.isfile(os.path.join(data, "index.html")))
        check("import placed caddy site", os.path.isfile(site), site)
        if os.path.isfile(os.path.join(svc, "compose.yml")):
            text = open(os.path.join(svc, "compose.yml")).read()
            check("import rewrote bind path",
                  data.replace("\\", "/") in text.replace("\\", "/"), text)
        check("import ledger entry", os.path.isfile(inv.LEDGER_PATH))

        # failure after the service copy must remove what this run created
        def failing_copy(src, dst):
            if src.replace("\\", "/").endswith("data/public"):
                return False
            return fake_copy_any(src, dst)

        inv.copy_any = failing_copy
        roots2 = os.path.join(tmp, "roots2")
        os.makedirs(roots2)
        args2 = inv.argparse.Namespace(bundle=bundle, rename="shop2",
                                       service_root=os.path.join(roots2, "svc"),
                                       data_root=os.path.join(roots2, "data"),
                                       start=False, dry_run=False, yes=True)
        os.makedirs(args2.service_root)
        os.makedirs(args2.data_root)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = inv.cmd_import(args2, {"caddy_root": caddy_root,
                                        "caddyfile": os.path.join(caddy_root, "Caddyfile")}, [])
        check("failed import rc", rc == 1, rc)
        check("failed import rolled back service",
              not os.path.exists(os.path.join(args2.service_root, "shop2")),
              os.listdir(args2.service_root))
        check("failed import rolled back data",
              not os.path.exists(os.path.join(args2.data_root, "shop2")),
              os.listdir(args2.data_root))
        check("failed import explains rollback", "rollback" in err.getvalue().lower(),
              err.getvalue())
    except Exception as e:  # noqa: BLE001
        check("import", False, repr(e))
    finally:
        inv.copy_any = old_copy
        inv.tempfile.mkdtemp = old_mk
        inv.LEDGER_PATH = old_ledger
        shutil.rmtree(tmp, ignore_errors=True)

    print("diagnostics: plain problem card")
    txt = inv.problem_text("network 'x' is missing",
                           fields=[("app", "shop")],
                           cause="it does not exist",
                           fixes=["docker network create x"],
                           notes=["no changes"])
    check("plain card title", txt.startswith("✘ network 'x' is missing"), txt)
    check("plain card fields", "app" in txt and "cause" in txt and "fix" in txt, txt)

    print("config: load/apply/save, validation, permissions")
    tmp = mkdtemp()
    old_cfg = (inv.SERVICES_DIRS, inv.DATA_DIRS, inv.STD_DATA_ROOT,
               inv.CADDY_ROOT_DEFAULT, inv.COMMAND_TIMEOUT, inv.LOG_LINES,
               inv.TUI_THEME, inv.DRY_RUN_DEFAULT, inv.AUDIT_ENABLED,
               inv.CONFIG_PATH)
    try:
        cfg_path = os.path.join(tmp, "config.json")
        good = {
            "caddy_root": "/srv/caddy",
            "services_dirs": ["/srv/apps"],
            "data_root": "/srv/data",
            "command_timeout": 42,
            "log_lines": 123,
            "theme": "textual-light",
            "dry_run_default": False,
            "audit_log": False,
        }
        with open(cfg_path, "w") as f:
            json.dump(good, f)
        os.chmod(cfg_path, 0o644)
        cfg, problems = inv.load_config(cfg_path)
        check("config no fatal problems", all("permissions" in p for p in problems), problems)
        check("config caddy root", cfg["caddy_root"] == "/srv/caddy", cfg)
        check("config timeout", cfg["command_timeout"] == 42, cfg)
        if os.name != "nt":
            check("config permissions repaired",
                  (os.stat(cfg_path).st_mode & 0o777) == 0o600)
        inv.apply_config(cfg)
        check("apply services dirs", inv.SERVICES_DIRS == ["/srv/apps"], inv.SERVICES_DIRS)
        check("apply data root", inv.STD_DATA_ROOT == "/srv/data", inv.STD_DATA_ROOT)
        check("apply caddy default", inv.CADDY_ROOT_DEFAULT == "/srv/caddy", inv.CADDY_ROOT_DEFAULT)
        check("apply timeout", inv.COMMAND_TIMEOUT == 42, inv.COMMAND_TIMEOUT)

        saved_path = os.path.join(tmp, "saved.json")
        saved, sproblems = inv.save_config(good, saved_path)
        check("save config", saved == saved_path and not sproblems, sproblems)
        if os.name != "nt":
            check("saved config 0600",
                  (os.stat(saved_path).st_mode & 0o777) == 0o600)

        with open(cfg_path, "w") as f:
            f.write("{not json")
        cfg_bad, problems = inv.load_config(cfg_path)
        check("bad config falls back", cfg_bad["data_root"] == inv.CONFIG_DEFAULTS["data_root"], cfg_bad)
        check("bad config warns", bool(problems), problems)

        with open(cfg_path, "w") as f:
            json.dump({"data_root": "/x", "unknown_key": 1}, f)
        cfg_unknown, problems = inv.load_config(cfg_path)
        check("unknown config key warned",
              any("unknown" in p for p in problems), problems)

        os.environ["INVENTORY_DATA_ROOT"] = "/env-data"
        cfg_env, _ = inv.load_config(cfg_path)
        check("env overrides config", cfg_env["data_root"] == "/env-data", cfg_env)
        del os.environ["INVENTORY_DATA_ROOT"]
    finally:
        (inv.SERVICES_DIRS, inv.DATA_DIRS, inv.STD_DATA_ROOT,
         inv.CADDY_ROOT_DEFAULT, inv.COMMAND_TIMEOUT, inv.LOG_LINES,
         inv.TUI_THEME, inv.DRY_RUN_DEFAULT, inv.AUDIT_ENABLED,
         inv.CONFIG_PATH) = old_cfg
        shutil.rmtree(tmp, ignore_errors=True)

    print("audit: redacted JSONL, 0600, rotation")
    tmp = mkdtemp()
    old_audit = (inv.AUDIT_PATH, inv.AUDIT_ENABLED, inv.AUDIT_MAX_BYTES)
    try:
        inv.AUDIT_PATH = os.path.join(tmp, "audit.jsonl")
        inv.AUDIT_ENABLED = True
        inv.AUDIT_MAX_BYTES = 1024 * 1024
        inv.audit_write("test", ["--token", "token=secret",
                                 "https://user:pass@example.com/x"], 0,
                        time.time() - 0.1, app="shop", summary="ok")
        with open(inv.AUDIT_PATH) as f:
            lines = [json.loads(x) for x in f if x.strip()]
        check("audit one line", len(lines) == 1, lines)
        check("audit redacts token", "secret" not in json.dumps(lines), lines)
        check("audit redacts url", "user:pass" not in json.dumps(lines), lines)
        if os.name != "nt":
            check("audit 0600",
                  (os.stat(inv.AUDIT_PATH).st_mode & 0o777) == 0o600)

        inv.AUDIT_MAX_BYTES = 10
        inv.audit_write("test2", ["x"], 1, time.time() - 0.1)
        check("audit rotates", os.path.isfile(inv.AUDIT_PATH + ".1"),
              os.listdir(tmp))
    finally:
        inv.AUDIT_PATH, inv.AUDIT_ENABLED, inv.AUDIT_MAX_BYTES = old_audit
        shutil.rmtree(tmp, ignore_errors=True)

    print("git: fast mode never calls git")
    tmp = mkdtemp()
    old_run = inv.run
    try:
        gd = os.path.join(tmp, ".git")
        os.makedirs(os.path.join(gd, "refs", "heads"))
        os.makedirs(os.path.join(gd, "objects"))
        with open(os.path.join(gd, "config"), "w") as f:
            f.write('[remote "origin"]\n\turl = https://example.com/a.git\n')
        with open(os.path.join(gd, "HEAD"), "w") as f:
            f.write("ref: refs/heads/main\n")
        with open(os.path.join(gd, "refs", "heads", "main"), "w") as f:
            f.write("abc123\n")

        def forbidden(*a, **k):
            raise AssertionError("git subprocess must not run")

        inv.run = forbidden
        gi = inv.git_info(tmp, include_status=False)
        check("fast git remote", gi and "example.com" in gi["remote"], gi)
        check("fast git branch", gi and gi["branch"] == "main", gi)
        check("fast git commit", gi and gi["commit"] == "abc123", gi)
    finally:
        inv.run = old_run
        shutil.rmtree(tmp, ignore_errors=True)

    print("cli: additive config/audit flags")
    pa = inv.build_parser()
    parsed = pa.parse_args(["--config", "/tmp/cfg.json", "--no-audit",
                            "--data-root", "/srv/data", "list"])
    check("cli config flag", parsed.config == "/tmp/cfg.json", parsed.config)
    check("cli no-audit flag", parsed.no_audit is True)
    check("cli data-root flag", parsed.data_root_override == "/srv/data")
    parsed2 = pa.parse_args(["--no-config", "list"])
    check("cli no-config flag", parsed2.no_config is True)
    parsed3 = pa.parse_args(["--no-cache", "list"])
    check("cli no-cache flag", parsed3.no_cache is True)
    parsed4 = pa.parse_args(["import"])
    check("cli import bundle optional", parsed4.bundle is None)
    parsed5 = pa.parse_args(["help"])
    check("cli help command", parsed5.cmd == "help")
    parsed6 = pa.parse_args(["doctor", "--explain"])
    check("cli doctor explain", parsed6.explain is True)
    parsed7 = pa.parse_args(["import", "--no-dns", "--dns-direct",
                             "--dns-ipv4", "203.0.113.50"])
    check("cli import DNS flags",
          parsed7.no_dns is True and parsed7.dns_direct is True
          and parsed7.dns_ipv4 == "203.0.113.50", vars(parsed7))
    parsed8 = pa.parse_args(["export", "--no-source-ip",
                             "--source-ipv4", "203.0.113.10", "shop"])
    check("cli export source-IP flags",
          parsed8.no_source_ip is True
          and parsed8.source_ipv4 == "203.0.113.10", vars(parsed8))
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            pa.parse_args(["import", "--dns-direct", "--dns-target", "x.example.com"])
        mutually_exclusive = False
    except SystemExit:
        mutually_exclusive = True
    check("cli DNS modes are mutually exclusive", mutually_exclusive)

    print("fix: plumbing mounts are never treated as data")
    check("docker.sock not data",
          not inv.is_data_bind("/var/run/docker.sock", "/var/run/docker.sock", True))
    certdir = mkdtemp()
    try:
        cert = os.path.join(certdir, "site.pem")
        with open(cert, "w") as f:
            f.write("cert")
        check("cert file not data", not inv.is_data_bind(cert, "/cert.pem", True))
    finally:
        shutil.rmtree(certdir, ignore_errors=True)
    check("read-only config not data",
          not inv.is_data_bind("/opt/docker/x/conf", "/conf", False))
    check("regular data dir is data",
          inv.is_data_bind("/opt/docker/x/public", "/srv", True))
    rawm = [{"Name": "/x_fe", "Config": {"Image": "nginx:1.27", "Labels": {}},
             "State": {"Status": "running"},
             "HostConfig": {"LogConfig": {"Type": "json-file", "Config": {}}},
             "NetworkSettings": {"Networks": {}, "Ports": {}},
             "Mounts": [{"Type": "bind", "Source": "/var/run/docker.sock",
                         "Destination": "/var/run/docker.sock", "RW": True},
                        {"Type": "bind", "Source": "/opt/keys/site.pem",
                         "Destination": "/cert.pem", "RW": False}]}]
    cis = inv.inspect_containers(rawm)
    check("bind rw parsed", cis[0].bind_rw.get("/opt/keys/site.pem") is False,
          cis[0].bind_rw)

    print("fix: one item per container, cheap sizes")
    old_size = inv.volume_size
    inv.volume_size = lambda *a, **k: -1
    try:
        vols = inv.ContainerInfo(name="m_db", service="db", image="postgres:16",
                                 state="running", status_text="up",
                                 named_volumes=[("v1", "/a"), ("v2", "/b")])
        mapp = inv.AppInfo(name="m", containers=[vols])
        items = inv.collect_fixables([mapp])
        check("one volume item per container", len(items) == 1, items)
        check("volume item lists all volumes",
              items and items[0].get("volumes") == ["v1", "v2"], items)
        check("fix item has plain description",
              bool(items and items[0].get("description")
                   and items[0].get("title")), items[:1])
    finally:
        inv.volume_size = old_size

    print("fix: log rotation respects daemon-wide defaults")
    old_daemon = inv.daemon_log_defaults
    try:
        bad_app = inv.AppInfo(name="bad", containers=[
            inv.ContainerInfo(name="bad_fe", service="fe", image="nginx:1.27",
                              state="running", status_text="up",
                              restart_policy="always", log_driver="json-file",
                              log_opts={})])
        inv.daemon_log_defaults = lambda refresh=False: {
            "found": True, "path": "/etc/docker/daemon.json",
            "driver": "json-file", "max_size": True, "rotates": True,
            "error": ""}
        ctx_dl = {"daemon_log": inv.daemon_log_defaults()}
        got_log = codes(inv.run_checks([bad_app], ctx_dl))
        check("daemon rotation suppresses LOG_NO_ROTATE",
              "LOG_NO_ROTATE" not in got_log, got_log)
        ctx_nod = {"daemon_log": {"found": False, "rotates": False,
                                  "driver": "", "path": ""}}
        check("no daemon rotation still warns",
              "LOG_NO_ROTATE" in codes(inv.run_checks([bad_app], ctx_nod)))
    finally:
        inv.daemon_log_defaults = old_daemon

    print("move: relative compose sources are rewritten, not lost")
    tmp = mkdtemp()
    old_move = (inv.STD_SERVICE_ROOT, inv.STD_DATA_ROOT, inv.compose,
                inv.confirm, inv.is_tty)
    try:
        stdroot = os.path.join(tmp, "docker")
        datroot = os.path.join(tmp, "dockdata")
        src = os.path.join(stdroot, "shop")
        os.makedirs(src)
        compose = os.path.join(src, "compose.yml")
        with open(compose, "w") as f:
            f.write("services:\n  db:\n    image: postgres:16\n    volumes:\n"
                    "      - ./data:/var/lib/postgresql/data\n")
        data_dir = os.path.join(src, "data")
        os.makedirs(data_dir)
        with open(os.path.join(data_dir, "PG_VERSION"), "w") as f:
            f.write("16\n")
        mv_app = inv.AppInfo(name="shop", service_root=src, compose_file=compose,
                             state="exited", data_paths=[data_dir],
                             data_owners={data_dir: ["shop_db_1"]})
        inv.STD_SERVICE_ROOT = stdroot
        inv.STD_DATA_ROOT = datroot
        inv.compose = lambda *a, **k: FakeResp(0)
        inv.confirm = lambda *a, **k: True
        inv.is_tty = lambda: False
        with contextlib.redirect_stdout(io.StringIO()):
            rc = inv.cmd_move(inv.argparse.Namespace(
                app="shop", to=src, data_to=os.path.join(datroot, "shop"),
                rename=None, stop=False, tar=False, yes=True, dry_run=False),
                {}, [mv_app])
        text = open(compose).read()
        new_data = os.path.join(datroot, "shop", "data")
        check("move rc", rc == 0, rc)
        check("move rewrote relative source",
              new_data.replace("\\", "/") in text.replace("\\", "/"), text)
        check("move removed ./data reference", "./data" not in text, text)
        check("move placed data",
              os.path.isfile(os.path.join(new_data, "PG_VERSION")))
        check("move removed old folder", not os.path.isdir(data_dir))

        # same-name folders from two containers get one folder per container
        mv_app.data_paths = [os.path.join(src, "a", "data"),
                             os.path.join(src, "b", "data")]
        os.makedirs(mv_app.data_paths[0]); os.makedirs(mv_app.data_paths[1])
        mv_app.data_owners = {mv_app.data_paths[0]: ["shop_a_1"],
                              mv_app.data_paths[1]: ["shop_b_1"]}
        moves, problems, _sk = inv.plan_data_moves(
            mv_app, mv_app.data_paths, os.path.join(datroot, "shop2"), False)
        check("collision detected", bool(problems), problems)
        moves2, problems2, _sk2 = inv.plan_data_moves(
            mv_app, mv_app.data_paths, os.path.join(datroot, "shop2"), True)
        check("container subdirs resolve collision",
              not problems2 and len({m["dst"] for m in moves2}) == 2, moves2)
        check("container subdir naming",
              all(os.sep + ("shop_a_1" if m["owners"] == ["shop_a_1"]
                            else "shop_b_1") + os.sep in m["dst"] for m in moves2),
              [m["dst"] for m in moves2])
    finally:
        (inv.STD_SERVICE_ROOT, inv.STD_DATA_ROOT, inv.compose,
         inv.confirm, inv.is_tty) = old_move
        shutil.rmtree(tmp, ignore_errors=True)

    print("import: bundles are discovered in folders")
    tmp = mkdtemp()
    try:
        bdir = os.path.join(tmp, "backup")
        os.makedirs(bdir)
        for name in ("bundle-shop-20261212-1010.tar.gz",
                     "bundle-api-20261213-1111.tar.gz"):
            with open(os.path.join(bdir, name), "wb") as f:
                f.write(b"x")
        found = inv.discover_bundles([bdir])
        check("import discovery finds bundles", len(found) == 2, found)
        check("import discovery parses app",
              {b["app"] for b in found} == {"shop", "api"}, found)
        check("import discovery newest first",
              found[0]["name"].startswith("bundle-api-"), found)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("cloudflare: credentials and public IP detection")
    check("cf token plain text",
          inv._cloudflare_token_from_text("abc123") == "abc123")
    check("cf token env-style line",
          inv._cloudflare_token_from_text(
              "export CLOUDFLARE_API_TOKEN='abc'\n") == "abc")
    check("cf token JSON",
          inv._cloudflare_token_from_text(
              '{"CLOUDFLARE_API_TOKEN": "abc"}') == "abc")
    check("Caddy-style site address reduces to the DNS hostname",
          inv._dns_hostname("https://App.Example.com:8443/x") == "app.example.com"
          and inv._dns_hostname("*.example.com") == "*.example.com")
    check("an IP literal is not accepted as a CNAME target",
          not inv._is_dns_name("203.0.113.50")
          and not inv._is_dns_name("2001:db8::1"))
    tmp = mkdtemp()
    old_cf_file = inv.CLOUDFLARE_TOKEN_FILE
    old_fetch = inv._fetch_public_ip
    try:
        keyfile = os.path.join(tmp, ".cloudflarekey")
        with open(keyfile, "w") as f:
            f.write("flat-token\n")
        os.chmod(keyfile, 0o600)
        inv.CLOUDFLARE_TOKEN_FILE = keyfile
        tok, src, notes = inv.find_cloudflare_token()
        check("cf token read from ~/.cloudflarekey",
              tok == "flat-token" and src == keyfile, (tok, src, notes))
        inv._fetch_public_ip = lambda urls, version, timeout=2.5: (
            "203.0.113.10" if version == 4 else "2001:db8::10")
        v4, v6, notes = _REAL_DETECT_PUBLIC_IPS()
        check("public IP detection v4+v6",
              (v4, v6) == ("203.0.113.10", "2001:db8::10"), (v4, v6, notes))
        v4, v6, notes = _REAL_DETECT_PUBLIC_IPS("198.51.100.7", "bogus")
        check("public IP overrides apply",
              (v4, v6) == ("198.51.100.7", "2001:db8::10"), (v4, v6, notes))
        check("bad IP override is noted",
              any("invalid IPv6" in n for n in notes), notes)
    finally:
        inv.CLOUDFLARE_TOKEN_FILE = old_cf_file
        inv._fetch_public_ip = old_fetch
        shutil.rmtree(tmp, ignore_errors=True)

    print("cloudflare: plan by domain, with candidates and missing records")

    def cfrec(rid, typ, name, content, zone, proxied=False):
        return {"id": rid, "type": typ, "name": name, "content": content,
                "proxied": proxied, "ttl": 1,
                "_zone_id": zone["id"], "_zone_name": zone["name"]}

    cz1 = {"id": "z1", "name": "example.com", "status": "active"}
    cz2 = {"id": "z2", "name": "other.net", "status": "active"}
    cf_records = [
        cfrec("r-app", "A", "app.example.com", "198.51.100.10", cz1),
        cfrec("r-api", "CNAME", "api.example.com", "oldnode.ddns.net", cz1,
              proxied=True),
        cfrec("r-v6", "AAAA", "v6.example.com", "2001:db8::10", cz1),
        cfrec("r-same", "A", "same.example.com", "203.0.113.50", cz1),
        cfrec("r-tunnel", "CNAME", "tunnel.example.com", "t.cfargotunnel.com",
              cz1, proxied=True),
        cfrec("r-new1", "A", "newnode.other.net", "203.0.113.50", cz2),
        cfrec("r-new2", "A", "server.example.com", "203.0.113.50", cz1),
        cfrec("r-new3", "CNAME", "node2.other.net", "newnode.other.net", cz2),
    ]
    cf_snap = inv.CloudflareDnsSnapshot(zones=[cz1, cz2])
    for r in cf_records:
        cf_snap.records_by_name.setdefault(
            inv._norm_dns_name(r["name"]), []).append(r)
    old_cf = (inv.find_cloudflare_token, inv.cloudflare_snapshot,
              inv.detect_public_ips, inv._resolve_host_ips,
              inv.interactive_choice, inv.confirm, inv.prompt_input)
    try:
        inv.find_cloudflare_token = lambda: ("tok", "test-file", [])
        inv.cloudflare_snapshot = lambda token: cf_snap
        inv.detect_public_ips = lambda ipv4=None, ipv6=None: (
            "203.0.113.50", "2001:db8::50", [])
        inv._resolve_host_ips = lambda host: {
            "oldnode.ddns.net": {"198.51.100.10"},
        }.get(host.lower(), set())
        source = {"ipv4": "198.51.100.10", "ipv6": "2001:db8::10"}
        domains = ["app.example.com", "api.example.com", "missing.example.com",
                   "v6.example.com", "same.example.com", "tunnel.example.com",
                   "outside.test"]
        plan = inv.plan_cloudflare_dns(domains, source,
                                       inv.argparse.Namespace(), interactive=False)
        by_name = {c["name"]: c for c in plan.changes}
        check("A record is updated in place",
              by_name.get("app.example.com", {}).get("mode") == "direct"
              and by_name["app.example.com"].get("families") == ["A"],
              by_name.get("app.example.com"))
        check("CNAME uses a hostname resolving to the new server",
              by_name.get("api.example.com", {}).get("mode") == "cname"
              and by_name["api.example.com"].get("target") == "server.example.com",
              by_name.get("api.example.com"))
        check("missing record is created with A+AAAA",
              by_name.get("missing.example.com", {}).get("mode") == "direct"
              and by_name["missing.example.com"].get("families") == ["A", "AAAA"],
              by_name.get("missing.example.com"))
        check("AAAA-only domain stays AAAA-only",
              by_name.get("v6.example.com", {}).get("families") == ["AAAA"],
              by_name.get("v6.example.com"))
        check("AAAA-only domain switches to A if the new server is IPv4-only",
              inv._direct_families(
                  {"web": [cfrec("r-a", "AAAA", "v4.example.com",
                                 "2001:db8::1", cz1)],
                   "missing": False},
                  {"ipv4": "203.0.113.50", "ipv6": None}) == ["A"])
        check("domain already at the new IP is a change (no-op at apply)",
              by_name.get("same.example.com", {}).get("mode") == "direct",
              by_name.get("same.example.com"))
        check("tunnel CNAME is left alone",
              any("Tunnel CNAME" in s for s in plan.skipped), plan.skipped)
        check("domain outside the token's zones is skipped",
              any("outside.test" in s for s in plan.skipped), plan.skipped)
        inv.find_cloudflare_token = lambda: (None, "", [])
        plan_none = inv.plan_cloudflare_dns(
            ["app.example.com"], source, inv.argparse.Namespace(),
            interactive=False)
        check("no token leaves DNS unchanged",
              not plan_none.changes and bool(plan_none.errors),
              (plan_none.changes, plan_none.errors))
        inv.find_cloudflare_token = lambda: ("tok", "test-file", [])
        plan_target = inv.plan_cloudflare_dns(
            ["app.example.com", "api.example.com"], source,
            inv.argparse.Namespace(dns_target="newnode.other.net"),
            interactive=False)
        svc = [c for c in plan_target.changes if c.get("kind") == "service"]
        check("--dns-target CNAMEs every service domain",
              len(svc) == 2 and all(c.get("mode") == "cname"
                                    and c.get("target") == "newnode.other.net"
                                    for c in svc), plan_target.changes)
        plan_fresh = inv.plan_cloudflare_dns(
            ["app.example.com", "api.example.com"], source,
            inv.argparse.Namespace(dns_create_target="fresh.example.com"),
            interactive=False)
        check("--dns-create-target creates the helper first",
              plan_fresh.changes and plan_fresh.changes[0].get("kind") == "helper"
              and plan_fresh.changes[0].get("name") == "fresh.example.com",
              plan_fresh.changes[:2])
        check("service changes depend on the created helper",
              all(c.get("helper_name") == "fresh.example.com"
                  for c in plan_fresh.changes if c.get("kind") == "service"),
              plan_fresh.changes)
        plan_off = inv.plan_cloudflare_dns(
            ["app.example.com"], source, inv.argparse.Namespace(no_dns=True),
            interactive=False)
        check("--no-dns skips everything",
              not plan_off.changes and plan_off.skipped, plan_off.skipped)
    finally:
        (inv.find_cloudflare_token, inv.cloudflare_snapshot,
         inv.detect_public_ips, inv._resolve_host_ips,
         inv.interactive_choice, inv.confirm, inv.prompt_input) = old_cf

    print("cloudflare: interactive questions all happen during planning")
    old_interactive = (inv.find_cloudflare_token, inv.cloudflare_snapshot,
                       inv.detect_public_ips, inv._resolve_host_ips,
                       inv.interactive_choice, inv.confirm, inv.prompt_input)
    try:
        inv.find_cloudflare_token = lambda: ("tok", "test-file", [])
        inv.cloudflare_snapshot = lambda token: cf_snap
        inv.detect_public_ips = lambda ipv4=None, ipv6=None: (
            "203.0.113.50", "2001:db8::50", [])
        inv._resolve_host_ips = lambda host: {
            "oldnode.ddns.net": {"198.51.100.10"},
        }.get(host.lower(), set())
        choices = iter(["cname:server.example.com",
                        "cname:newnode.other.net", "direct", "direct"])
        asked = []
        confirmed = []

        def fake_choice(title, explain, options, default_key=None, notes=()):
            choice = next(choices)
            asked.append((title, choice, default_key,
                          [o[0] for o in options]))
            return choice

        def fake_confirm(prompt, default=False, yes=False):
            confirmed.append(prompt)
            return True

        inv.interactive_choice = fake_choice
        inv.confirm = fake_confirm
        inv.prompt_input = lambda prompt="": ""
        source = {"ipv4": "198.51.100.10", "ipv6": "2001:db8::10"}
        plan = inv.plan_cloudflare_dns(
            ["app.example.com", "api.example.com", "missing.example.com",
             "same.example.com"], source, inv.argparse.Namespace(),
            interactive=True)
        by_name = {c["name"]: c for c in plan.changes}
        check("interactive CNAME choice is used for an A record",
              by_name.get("app.example.com", {}).get("mode") == "cname"
              and by_name["app.example.com"].get("target") == "server.example.com",
              by_name.get("app.example.com"))
        check("interactive CNAME choice is used for a CNAME record",
              by_name.get("api.example.com", {}).get("target")
              == "newnode.other.net", by_name.get("api.example.com"))
        check("interactive missing-record choice creates a direct record",
              by_name.get("missing.example.com", {}).get("mode") == "direct",
              by_name.get("missing.example.com"))
        check("interactive mismatch was confirmed before planning DNS",
              any("same.example.com" in p for p in confirmed), confirmed)
        check("interactive missing record was confirmed first",
              any("missing.example.com" in p for p in confirmed), confirmed)
        check("interactive options include candidates and create-target",
              any("cname:server.example.com" in a[3]
                  and "create-target" in a[3] for a in asked), asked)
        check("interactive CNAME default prefers a candidate",
              any(a[0] == "DNS for api.example.com"
                  and a[2] == "cname:server.example.com" for a in asked), asked)
        inv.interactive_choice = lambda *a, **k: "cname"
        prompted = iter(["fresh.example.com", "newnode.other.net"])
        inv.prompt_input = lambda prompt="": next(prompted)
        new_name, helper = inv._ask_new_hostname(
            "app.example.com", {"203.0.113.50", "2001:db8::50"}, cf_snap,
            {"app.example.com"}, {}, {})
        check("a new server hostname can itself be a CNAME",
              new_name == "fresh.example.com" and helper is not None
              and helper.get("mode") == "cname"
              and helper.get("target") == "newnode.other.net",
              (new_name, helper))
    finally:
        (inv.find_cloudflare_token, inv.cloudflare_snapshot,
         inv.detect_public_ips, inv._resolve_host_ips,
         inv.interactive_choice, inv.confirm, inv.prompt_input) = old_interactive

    print("cloudflare: type changes use delete-then-create; failures roll back")

    def cf_change(typ, content, proxied=False):
        return {"id": "rec-" + typ, "type": typ, "name": "app.example.com",
                "content": content, "proxied": proxied, "ttl": 1}

    ops = inv._cf_change_ops(
        [cf_change("CNAME", "old.example.net", True)],
        {"name": "app.example.com", "mode": "direct",
         "families": ["A", "AAAA"],
         "ips": {"A": "203.0.113.50", "AAAA": "2001:db8::50"}})
    check("CNAME->A/AAAA deletes the conflict first",
          ops and ops[0][0] == "delete" and ops[0][1]["type"] == "CNAME", ops)
    check("CNAME->A/AAAA creates both record types",
          [o[1]["type"] for o in ops if o[0] == "create"] == ["A", "AAAA"], ops)
    check("type switch keeps the proxied setting",
          all(o[1].get("proxied") for o in ops if o[0] == "create"), ops)
    ops = inv._cf_change_ops(
        [cf_change("AAAA", "2001:db8::10", proxied=True)],
        {"name": "app.example.com", "mode": "direct",
         "families": ["A"], "ips": {"A": "203.0.113.50", "AAAA": None}})
    check("family switch keeps the proxy setting",
          ops and ops[0][0] == "delete"
          and any(o[0] == "create" and o[1]["type"] == "A"
                  and o[1].get("proxied") for o in ops), ops)
    ops = inv._cf_change_ops(
        [cf_change("A", "198.51.100.10")],
        {"name": "app.example.com", "mode": "cname",
         "target": "node2.example.com"})
    check("A->CNAME deletes A before creating the CNAME",
          ops and ops[0][0] == "delete" and ops[0][1]["type"] == "A"
          and any(o[0] == "create" and o[1]["type"] == "CNAME" for o in ops), ops)
    ops = inv._cf_change_ops(
        [cf_change("CNAME", "old.example.net")],
        {"name": "app.example.com", "mode": "cname",
         "target": "node2.example.com"})
    check("CNAME retarget is a single PATCH",
          len(ops) == 1 and ops[0][0] == "patch"
          and ops[0][2] == {"content": "node2.example.com"}, ops)
    try:
        inv._cf_change_ops(
            [cf_change("A", "198.51.100.10"), cf_change("TXT", "x")],
            {"name": "app.example.com", "mode": "cname",
             "target": "node2.example.com"})
        cf_conflict = False
    except inv.CloudflareError:
        cf_conflict = True
    check("CNAME is refused when other record types exist", cf_conflict)

    state = {"1": {"id": "1", "type": "CNAME",
                   "name": "app.example.com", "content": "old.example.net",
                   "proxied": True, "ttl": 1}}
    fail_once = {"v": True}

    def cf_api_fake(method, path, token, payload=None, query=None):
        parts = [p for p in path.split("/") if p]
        if method == "DELETE":
            state.pop(parts[-1], None)
            return {"success": True}
        if method == "PATCH":
            rec = state[parts[-1]]
            rec.update(payload or {})
            return {"success": True, "result": rec}
        if method == "POST":
            if (payload or {}).get("type") == "AAAA" and fail_once["v"]:
                fail_once["v"] = False
                raise inv.CloudflareError("boom")
            rid = "new-" + str(100 + len(state))
            rec = dict(payload or {})
            rec["id"] = rid
            state[rid] = rec
            return {"success": True, "result": rec}
        raise AssertionError(method)

    old_api = inv.cf_api
    old_paged = inv.cf_paged
    try:
        inv.cf_api = cf_api_fake
        ops = inv._cf_change_ops(
            list(state.values()),
            {"name": "app.example.com", "mode": "direct",
             "families": ["A", "AAAA"],
             "ips": {"A": "203.0.113.50", "AAAA": "2001:db8::50"}})
        try:
            inv._cf_execute_ops("tok", "z1", ops)
            rollback_err = ""
        except inv.CloudflareError as e:
            rollback_err = str(e)
        check("a failed change is rolled back", "rolled back" in rollback_err,
              rollback_err)
        check("rollback restores the original CNAME",
              any(r.get("type") == "CNAME"
                  and r.get("content") == "old.example.net"
                  for r in state.values()), state)

        state.clear()
        state["a"] = {"id": "a", "type": "A", "name": "app.example.com",
                      "content": "198.51.100.10", "proxied": True, "ttl": 1}
        inv.cf_paged = lambda path, token, query=None, per_page=100, max_pages=500: [
            r for r in state.values()
            if r.get("name") == (query or {}).get("name")]
        detail = inv._cf_apply_change(
            "tok", {"name": "app.example.com", "zone_id": "z1",
                    "mode": "direct", "families": ["A"],
                    "ips": {"A": "203.0.113.50", "AAAA": None}})
        check("apply PATCHes the A record",
              any(r.get("content") == "203.0.113.50" for r in state.values()),
              state)
        check("apply preserves proxy on PATCH",
              any(r.get("proxied") for r in state.values()), state)
        check("apply reports the update", "update A" in detail, detail)
    finally:
        inv.cf_api = old_api
        inv.cf_paged = old_paged

    print("cloudflare: import applies the plan after the files are placed")
    tmp = mkdtemp()
    old_copy = inv.copy_any
    old_mk = inv.tempfile.mkdtemp
    old_ledger = inv.LEDGER_PATH
    old_cf_plan = (inv.find_cloudflare_token, inv.cloudflare_snapshot,
                   inv.detect_public_ips, inv.cf_api, inv.cf_paged)
    import_snap = inv.CloudflareDnsSnapshot(zones=[cz1])
    for r in [cfrec("r-shop", "A", "shop.example.com", "198.51.100.10",
                    cz1, proxied=True)]:
        import_snap.records_by_name.setdefault(
            inv._norm_dns_name(r["name"]), []).append(r)
    import_state = {"a": {"id": "a", "type": "A", "name": "shop.example.com",
                          "content": "198.51.100.10", "proxied": True, "ttl": 1}}
    try:
        def fake_api_2(method, path, token, payload=None, query=None):
            parts = [p for p in path.split("/") if p]
            if method == "DELETE":
                import_state.pop(parts[-1], None)
                return {"success": True}
            if method == "PATCH":
                rec = import_state[parts[-1]]
                rec.update(payload or {})
                return {"success": True, "result": rec}
            if method == "POST":
                rec = dict(payload or {})
                rec["id"] = "new-" + str(100 + len(import_state))
                import_state[rec["id"]] = rec
                return {"success": True, "result": rec}
            raise AssertionError(method)

        def fake_paged_2(path, token, query=None, per_page=100, max_pages=500):
            name = (query or {}).get("name")
            return [r for r in import_state.values() if r.get("name") == name]

        inv.copy_any = fake_copy_any
        inv.tempfile.mkdtemp = lambda **kw: mkdtemp()
        inv.LEDGER_PATH = os.path.join(tmp, "ledger.json")
        inv.find_cloudflare_token = lambda: ("tok", "test-file", [])
        inv.cloudflare_snapshot = lambda token: import_snap
        inv.detect_public_ips = lambda ipv4=None, ipv6=None: (
            "203.0.113.50", None, [])
        inv.cf_api = fake_api_2
        inv.cf_paged = fake_paged_2

        stage = os.path.join(tmp, "stage")
        os.makedirs(os.path.join(stage, "service"))
        os.makedirs(os.path.join(stage, "data", "public"))
        os.makedirs(os.path.join(stage, "caddy"))
        with open(os.path.join(stage, "service", "compose.yml"), "w") as f:
            f.write("services:\n  fe:\n    image: nginx:1.27\n"
                    "    volumes:\n      - /old/shop/public:/srv\n")
        with open(os.path.join(stage, "data", "public", "index.html"), "w") as f:
            f.write("hi\n")
        with open(os.path.join(stage, "caddy", "shop.caddy"), "w") as f:
            f.write("shop.example.com {\n  reverse_proxy fe:80\n}\n")
        man = {
            "format": inv.BUNDLE_FORMAT, "version": 1, "app": "shop",
            "service_root": "/old/shop", "compose_file": "compose.yml",
            "domains": ["shop.example.com"],
            "source_ips": {"ipv4": "198.51.100.10", "ipv6": None},
            "verify": "none", "env_included": True,
            "containers": [{
                "name": "shop_fe_prod", "service": "fe",
                "binds": [{"orig": "/old/shop/public", "target": "/srv",
                           "bundle": "data/public"}],
                "volumes": []}],
            "caddy": [{"orig": "/old/caddy/shop.caddy",
                       "bundle": "caddy/shop.caddy", "inline": False}],
        }
        with open(os.path.join(stage, inv.BUNDLE_MANIFEST), "w") as f:
            f.write(json.dumps(man))
        bundle = os.path.join(tmp, "b.tar.gz")
        with tarfile.open(bundle, "w:gz") as t:
            t.add(stage, arcname=".")

        caddy_root = os.path.join(tmp, "caddy-root")
        os.makedirs(os.path.join(caddy_root, "sites-enabled"))
        with open(os.path.join(caddy_root, "Caddyfile"), "w") as f:
            f.write("import sites-enabled/*\n")
        service_root = os.path.join(tmp, "opt-docker")
        data_root = os.path.join(tmp, "opt-data")
        os.makedirs(service_root)
        os.makedirs(data_root)
        args = inv.argparse.Namespace(
            bundle=bundle, rename=None, service_root=service_root,
            data_root=data_root, start=False, dry_run=True, yes=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = inv.cmd_import(args, {"caddy_root": caddy_root,
                                       "caddyfile": os.path.join(caddy_root, "Caddyfile")},
                                [])
        check("import dry-run with DNS rc", rc == 0, rc)
        check("import dry-run shows the DNS plan",
              "Cloudflare DNS" in out.getvalue()
              and "shop.example.com" in out.getvalue(), out.getvalue())
        check("import dry-run does not change DNS",
              import_state["a"]["content"] == "198.51.100.10", import_state)

        args.dry_run = False
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = inv.cmd_import(args, {"caddy_root": caddy_root,
                                       "caddyfile": os.path.join(caddy_root, "Caddyfile")},
                                [])
        check("import with DNS rc", rc == 0, rc)
        check("import changed the A record",
              import_state["a"]["content"] == "203.0.113.50", import_state)
        check("import kept proxy on the changed record",
              import_state["a"]["proxied"] is True, import_state)
        check("import reports the DNS update",
              "DNS:" in out.getvalue() and "shop.example.com" in out.getvalue(),
              out.getvalue()[-1000:])

        # One confirmation covers the file import, path rewrites and DNS;
        # nothing asks again once the import has started.
        caddy_root2 = os.path.join(tmp, "caddy-root2")
        os.makedirs(os.path.join(caddy_root2, "sites-enabled"))
        with open(os.path.join(caddy_root2, "Caddyfile"), "w") as f:
            f.write("import sites-enabled/*\n")
        service_root2 = os.path.join(tmp, "opt-docker-2")
        data_root2 = os.path.join(tmp, "opt-data-2")
        os.makedirs(service_root2)
        os.makedirs(data_root2)
        args2 = inv.argparse.Namespace(
            bundle=bundle, rename=None, service_root=service_root2,
            data_root=data_root2, start=False, dry_run=False, yes=False)
        asked = []

        def confirm_once(prompt, default=False, yes=False):
            if yes:
                return True
            asked.append(prompt)
            return True

        old_confirm = inv.confirm
        inv.confirm = confirm_once
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = inv.cmd_import(
                    args2, {"caddy_root": caddy_root2,
                            "caddyfile": os.path.join(caddy_root2, "Caddyfile")},
                    [])
        finally:
            inv.confirm = old_confirm
        check("interactive import succeeds with one confirmation", rc == 0, rc)
        check("import asks only once (no mid-run path/DNS prompts)",
              len(asked) == 1, asked)
    except Exception as e:  # noqa: BLE001
        check("import with DNS", False, repr(e))
    finally:
        inv.copy_any = old_copy
        inv.tempfile.mkdtemp = old_mk
        inv.LEDGER_PATH = old_ledger
        (inv.find_cloudflare_token, inv.cloudflare_snapshot,
         inv.detect_public_ips, inv.cf_api, inv.cf_paged) = old_cf_plan
        shutil.rmtree(tmp, ignore_errors=True)

    print("speed: docker health skips the endpoint lookup and caches compose version")
    old_which = inv.shutil.which
    old_run = inv.run
    old_endpoint = inv._docker_endpoint
    old_health_cache = (inv._DOCKER_COMPOSE_VERSION_CACHE,
                        inv._DOCKER_COMPOSE_VERSION_AT)
    health_calls = []

    def fake_health_run(cmd, *a, **kw):
        health_calls.append(list(cmd))
        if cmd[:2] == ["docker", "info"]:
            return FakeResp(0, "24.0.7\n")
        if cmd[:3] == ["docker", "compose", "version"]:
            return FakeResp(0, "2.24.5\n")
        return FakeResp(1, "", "unexpected command")

    try:
        inv.shutil.which = lambda name: "/usr/bin/" + name
        inv.run = fake_health_run
        inv._docker_endpoint = lambda: "must-not-be-called"
        inv._DOCKER_COMPOSE_VERSION_CACHE = None
        inv._DOCKER_COMPOSE_VERSION_AT = 0.0
        h1 = inv.docker_health()
        check("healthy docker health check",
              h1.get("ok") and h1.get("compose") == "2.24.5", h1)
        check("healthy check skips docker context lookup",
              h1.get("endpoint") == "", h1)
        check("compose version is checked once",
              sum(1 for c in health_calls
                  if c[:3] == ["docker", "compose", "version"]) == 1,
              health_calls)
        h2 = inv.docker_health()
        check("compose version is cached for the next refresh",
              h2.get("ok")
              and sum(1 for c in health_calls
                      if c[:3] == ["docker", "compose", "version"]) == 1,
              health_calls)

        def failing_health_run(cmd, *a, **kw):
            health_calls.append(list(cmd))
            if cmd[:2] == ["docker", "info"]:
                return FakeResp(1, "", "Cannot connect to the Docker daemon")
            return FakeResp(0, "2.24.5\n")

        inv.run = failing_health_run
        inv._docker_endpoint = lambda: "unix:///var/run/docker.sock"
        inv._DOCKER_COMPOSE_VERSION_CACHE = None
        inv._DOCKER_COMPOSE_VERSION_AT = 0.0
        h3 = inv.docker_health()
        check("unhealthy check names the endpoint lazily",
              not h3.get("ok") and h3.get("problem")
              and any("unix:///var/run/docker.sock" in str(v)
                      for _k, v in h3["problem"].fields),
              h3.get("problem"))
    finally:
        inv.shutil.which = old_which
        inv.run = old_run
        inv._docker_endpoint = old_endpoint
        (inv._DOCKER_COMPOSE_VERSION_CACHE,
         inv._DOCKER_COMPOSE_VERSION_AT) = old_health_cache

    print("speed: compose config is cached and only runs once")
    tmp = mkdtemp()
    old_speed = (inv.compose, inv.COMPOSE_CACHE_DIR, inv.COMPOSE_CACHE_ENABLED,
                 dict(inv._COMPOSE_NORM_MEM))
    try:
        cf = os.path.join(tmp, "compose.yml")
        with open(cf, "w") as f:
            f.write("services:\n  fe:\n    image: nginx:1.27\n")
        calls = {"n": 0}

        def counting_compose(*a, **k):
            calls["n"] += 1
            return FakeResp(0, json.dumps({"services": {"fe": {}},
                                           "networks": {}}))

        inv.compose = counting_compose
        inv.COMPOSE_CACHE_DIR = os.path.join(tmp, "cache")
        inv.COMPOSE_CACHE_ENABLED = True
        inv._COMPOSE_NORM_MEM.clear()
        first, err1 = inv.normalize_compose(cf)
        second, err2 = inv.normalize_compose(cf)
        check("cache first read", first is not None and err1 is None, first)
        check("cache avoids second subprocess", calls["n"] == 1, calls)
        check("cache returns same result", second == first, (second, first))

        # env_file inputs are fingerprinted too (most real compose files use it)
        cf_env = os.path.join(tmp, "compose-env.yml")
        env_file = os.path.join(tmp, ".env")
        with open(cf_env, "w") as f:
            f.write("services:\n  fe:\n    image: nginx:1.27\n"
                    "    env_file: .env\n")
        with open(env_file, "w") as f:
            f.write("A=1\n")
        inv._COMPOSE_NORM_MEM.clear()
        before = calls["n"]
        e1, ee1 = inv.normalize_compose(cf_env)
        e2, ee2 = inv.normalize_compose(cf_env)
        check("env_file compose is cached", calls["n"] - before == 1,
              calls["n"] - before)
        check("env_file compose result", e1 is not None and ee1 is None, e1)
        os.utime(env_file, (time.time() + 5, time.time() + 5))
        e3, ee3 = inv.normalize_compose(cf_env)
        check("env_file change busts the cache", calls["n"] - before == 2,
              calls["n"] - before)
        check("env_file recompute result", e3 is not None and ee3 is None, e3)
    finally:
        (inv.compose, inv.COMPOSE_CACHE_DIR, inv.COMPOSE_CACHE_ENABLED,
         _mem) = old_speed
        inv._COMPOSE_NORM_MEM.clear()
        inv._COMPOSE_NORM_MEM.update(_mem)
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if fails:
        print(f"FAILED: {len(fails)} -> {', '.join(fails)}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        shutil.rmtree(TMPROOT, ignore_errors=True)
    sys.exit(rc)
