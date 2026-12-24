"""Windows-only, offline P0 lab gate. No external DB or Docker endpoint input."""

import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import tomllib

ROOT = Path(__file__).resolve().parents[1]
PIPE = "npipe:////./pipe/dockerDesktopLinuxEngine"
PG_IMAGE = "postgres:16-alpine"
RUST_IMAGE = "rust:1.93-bookworm"
LAB = "/p0"
PG_ROOT = "/p0-postgres"
PGDATA = "/var/lib/postgresql/data"
PG_LOG = "/tmp/p0-postgres.log"
DB = "p0_lab"
TARGET = "x86_64-unknown-linux-gnu"
INDEX = "index.crates.io-1949cf8c6b5b557f"
CID = re.compile(r"[0-9a-f]{64}")
RUST_TOTAL = re.compile(
    r"^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored; "
    r"\d+ measured; (\d+) filtered out;", re.M
)
TOOL_ENV = ("/usr/bin/env", "-i", "PATH=/usr/local/cargo/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "HOME=/tmp", "RUSTUP_HOME=/usr/local/rustup", f"CARGO_HOME={LAB}/cargo",
            "CARGO_NET_OFFLINE=true", "CARGO_TERM_COLOR=never", "NO_PROXY=*")


class GateError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise GateError(message)


def require_isolated(host, network, mounts, data):
    require(host.get("NetworkMode") == "none" and host.get("PublishAllPorts") is False
            and not host.get("PortBindings") and not any((network.get("Ports") or {}).values())
            and set(network.get("Networks") or {}) <= {"none"},
            "Docker container must use network none with no published ports")
    no_shares = ("Binds", "VolumesFrom", "Devices", "DeviceRequests", "Links", "Tmpfs")
    require(not any(host.get(key) for key in no_shares) and host.get("Privileged") is False
            and host.get("IpcMode") == "private" and not host.get("PidMode"),
            "unexpected Docker shares, devices, or privileged namespaces")
    require([(m.get("Type"), m.get("Target")) for m in (host.get("Mounts") or [])] == [("tmpfs", data)]
            and all(m.get("Type") == "tmpfs" and m.get("Destination") == data for m in (mounts or [])),
            "expected only PGDATA tmpfs; no host binds or Docker volumes")


def settle_rust(output):
    totals = [tuple(map(int, m.groups())) for m in RUST_TOTAL.finditer(output)]
    targets = re.split(r"(?m)^(?: +Running | +Doc-tests )", output)
    pg = [s for s in targets[1:] if re.match(r"tests[/\\]pg_tests\.rs \(", s)]
    pg_rows = RUST_TOTAL.findall(pg[0]) if len(pg) == 1 else []
    p_pass, p_fail, p_ignore, p_filter = map(int, pg_rows[0]) if len(pg_rows) == 1 else (0, 0, 0, 0)
    skipped = int(bool(pg and re.search(r"\bskipp(?:ing|ed)\b", pg[0], re.I)))
    passed, failed, ignored, filtered = (sum(row[i] for row in totals) for i in range(4))
    print(f"Rust workspace: passed={passed} failed={failed} ignored={ignored} filtered={filtered}")
    print(f"pg_tests: passed={p_pass} failed={p_fail} ignored={p_ignore} filtered={p_filter} skip_marker={skipped}")
    return len(pg_rows) == 1 and p_pass > 0 and not (failed or ignored or filtered or skipped)


def check():
    fixture = "     Running tests/pg_tests.rs (target/debug/deps/pg_tests-abc)\n"
    result = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s\n"
    for label, output, expected in (
        ("executed", fixture + result, True),
        ("silent skip", fixture + "PGRUST_TEST_DATABASE_URL not set; skipping pg_tests\n" + result, False),
        ("ignored", fixture + result.replace("0 ignored", "1 ignored"), False),
        ("filtered", fixture + result.replace("0 filtered", "1 filtered"), False),
        ("zero", fixture + result.replace("1 passed", "0 passed"), False),
        ("missing target", result, False),
    ):
        require(settle_rust(output) == expected, f"self-check failed: {label}")
    data = PG_ROOT + PGDATA
    host = {"NetworkMode": "none", "PublishAllPorts": False, "Privileged": False, "IpcMode": "private",
            "Mounts": [{"Type": "tmpfs", "Target": data}]}
    network = {"Networks": {"none": {}}, "Ports": {"5432/tcp": None}}
    for label, cfg, net, mounts, expected in (
        ("network none", host, network, [{"Type": "tmpfs", "Destination": data}], True),
        ("bridge", {**host, "NetworkMode": "bridge"}, network, [], False),
        ("extra attachment", host, {"Networks": {"none": {}, "bridge": {}}}, [], False),
        ("loopback publish", {**host, "PortBindings": {"5432/tcp": [{}]}}, network, [], False),
        ("unexpected binding", host, {**network, "Ports": {"5432/tcp": [{}]}}, [], False),
        ("host bind", {**host, "Binds": ["/secret:/secret"]}, network, [], False),
        ("unexpected volume", host, network, [{"Type": "volume", "Destination": data}], False),
        ("privileged", {**host, "Privileged": True}, network, [], False),
    ):
        try:
            require_isolated(cfg, net, mounts, data)
        except GateError:
            accepted = False
        else:
            accepted = True
        require(accepted == expected, f"self-check failed: {label}")
    print("CLI self-check only: 14 cases; no Docker or suites run")


def local_path(path):
    require(re.fullmatch(r"[A-Za-z]:", path.drive) and ctypes.windll.kernel32.GetDriveTypeW(str(path.anchor)) == 3,
            f"path must be on a fixed local drive: {path}")
    for part in (path, *path.parents):
        attrs = part.lstat().st_file_attributes
        require(not attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT, f"refusing reparse point: {part}")
    return path


def stage_files():
    def select(base, ext):
        local_path(ROOT / base)
        paths = []
        for folder, dirs, names in os.walk(ROOT / base):
            dirs[:] = sorted(d for d in dirs if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", d)
                             and d != "__pycache__")
            for directory in dirs:
                local_path(Path(folder) / directory)
            paths.extend((Path(folder) / n).relative_to(ROOT) for n in names
                         if re.fullmatch(rf"[A-Za-z0-9_][A-Za-z0-9_-]*\.{ext}", n))
        return sorted(paths)

    migrations = select(Path("migrations"), "sql")
    require(migrations and all(p.parent == Path("migrations") and re.fullmatch(r"\d{4}_[a-z0-9_]+\.sql", p.name)
                               for p in migrations) and len({p.name[:4] for p in migrations}) == len(migrations),
            "missing or ambiguous numbered migrations")
    rust = [Path("Cargo.toml"), Path("Cargo.lock"), *migrations]
    for crate in ("domain", "control_plane", "worker_sdk", "media", "discovery", "providers", "delivery", "ai_engines"):
        base = Path("crates") / crate
        rust += [base / "Cargo.toml", *select(base / "src", "rs"), *select(base / "tests", "rs")]
    sdk = Path("python_worker_sdk")
    python = [sdk / f"{name}.py" for name in ("__init__", "client", "models", "runner")]
    python += select(sdk / "tests", "py")
    return rust, migrations, python


def seed_cache(source, lock, dest=None):
    # Copy only locked public registry data; never read user Cargo config or credentials.
    index = Path("registry/index") / INDEX
    cache = Path("registry/cache") / INDEX
    local_path(source / index / ".cache")
    packages = tomllib.loads(local_path(lock).read_text(encoding="utf-8"))["package"]
    archived = indexed = 0
    missing = []
    for package in packages:
        if "source" not in package:
            continue
        require(package["source"] == "registry+https://github.com/rust-lang/crates.io-index",
                "Cargo.lock contains a non-crates.io dependency")
        name, version = package["name"], package["version"]
        require(re.fullmatch(r"[a-z0-9_-]+", name) and re.fullmatch(r"[0-9A-Za-z.+-]+", version),
                "invalid package name or version in Cargo.lock")
        prefix = (str(len(name)) if len(name) < 3 else f"3/{name[0]}" if len(name) == 3
                  else f"{name[:2]}/{name[2:4]}")
        for kind, path in (("sparse", index / ".cache" / prefix / name),
                           ("archive", cache / f"{name}-{version}.crate")):
            if not (source / path).is_file():
                missing.append(f"{name}@{version} ({kind})")
                continue
            src = local_path(source / path)
            if dest is not None:
                (dest / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest / path)
            archived += kind == "archive"
            indexed += kind == "sparse"
    print(f"Offline lock cache: archives={archived} sparse_entries={indexed}; absent: {', '.join(missing) or 'none'}")
    if dest is not None:
        (dest / index).mkdir(parents=True, exist_ok=True)
        (dest / index / "config.json").write_text('{"dl":"https://static.crates.io/crates"}\n', encoding="utf-8")


def copy_snapshot(paths, dest):
    digest = hashlib.sha256()
    for relative in sorted(paths):
        source = local_path(ROOT / relative)
        require(source.is_file(), f"missing staged source: {relative}")
        contents = source.read_bytes()
        path = dest / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        digest.update(relative.as_posix().encode("ascii") + b"\0" + hashlib.sha256(contents).digest())
    return digest.hexdigest()


def verify(preflight):
    started = time.monotonic()
    require(sys.platform == "win32", "Windows host with Docker Desktop Linux engine required")
    local_path(ROOT)
    source = local_path(Path.home() / ".cargo")
    docker_exe = local_path(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Docker/Docker/resources/bin/docker.exe")
    require(docker_exe.is_file(), f"missing dependency: {docker_exe}")
    rust_files, migrations, python_files = stage_files()
    password = secrets.token_hex(24)
    # No DB, proxy, provider, Docker, Cargo or Python settings pass to host children.
    names = ("SystemRoot", "SystemDrive", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432")
    env = {name: os.environ[name] for name in names if name in os.environ}
    run_dir = Path(__file__).parent

    def run(argv, *, child_env=None, data=None, stdin=None, stdout=subprocess.PIPE, timeout=60, allowed=(0,), show=False,
            evidence=None):
        print(f"$ {evidence or subprocess.list2cmdline(argv)}", flush=True)
        tick = time.monotonic()
        try:
            proc = subprocess.run(argv, cwd=run_dir, env=env if child_env is None else child_env, input=data,
                                  stdin=stdin if stdin is not None or data is not None else subprocess.DEVNULL,
                                  stdout=stdout, stderr=subprocess.STDOUT if stdout == subprocess.PIPE else subprocess.PIPE,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            print("exit=timeout", flush=True)
            raise GateError(f"command exceeded {timeout}s") from None
        except OSError as exc:
            print("exit=launch-error", flush=True)
            raise GateError(f"cannot launch {Path(argv[0]).name}: {exc.strerror}") from None
        out = (proc.stdout or proc.stderr or b"").decode("utf-8", errors="replace").replace("\r\n", "\n")
        print(f"exit={proc.returncode} elapsed={time.monotonic() - tick:.2f}s", flush=True)
        if (show or (allowed is not None and proc.returncode not in allowed)) and out:
            print(out.replace(password, "[redacted]"), end="" if out.endswith("\n") else "\n", flush=True)
        require(allowed is None or proc.returncode in allowed, f"{Path(argv[0]).name} exit {proc.returncode}")
        return proc.returncode, out

    # Under a regular file, Docker cannot find a user config or create one.
    docker = (str(docker_exe), "--config", str(Path(__file__) / "docker"), "--host", PIPE)
    _, engine = run((*docker, "version", "--format", "{{.Server.Os}} {{.Server.Version}}"), show=True)
    require(re.fullmatch(r"linux \d+\.\S+", engine.strip()), "Docker Desktop Linux Engine required")

    def image_id(tag):
        _, image = run((*docker, "image", "inspect", "--format", "{{.Id}} {{.Os}} {{.Architecture}}", tag), show=True)
        match = re.fullmatch(r"(sha256:[0-9a-f]{64}) linux amd64", image.strip())
        require(match, f"missing local Linux amd64 image {tag}")
        return match[1]

    pg_image, rust_image = image_id(PG_IMAGE), image_id(RUST_IMAGE)
    if preflight:
        seed_cache(source, ROOT / "Cargo.lock")
        print("Read-only preflight: no staging, containers or suites run; Linux dependency resolution untested")
        return

    temp = local_path(Path(tempfile.gettempdir()))
    with tempfile.TemporaryDirectory(prefix="pgrust-local-p0-", dir=temp) as tmp:
        work = Path(tmp)
        run_dir = work
        env.update(dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "TMP", "TEMP", "TMPDIR"), tmp))
        env["NO_PROXY"] = "*"
        sdk = work / "sdk"
        stage = work / "stage"
        snapshot = stage / "workspace"
        print(f"Rust and migration snapshot sha256={copy_snapshot(rust_files, snapshot)}")
        print(f"Python SDK snapshot sha256={copy_snapshot(python_files, sdk)}")
        seed_cache(source, snapshot / "Cargo.lock", stage / "cargo")
        verify_lab(run, docker, pg_image, rust_image, work, sdk, migrations, env, password)
    print(f"Local P0 gate passed in {time.monotonic() - started:.2f}s", flush=True)


def verify_lab(run, docker, pg_image, rust_image, work, sdk, migrations, env, password):
    token = secrets.token_hex(16)
    label = "pgrust.local.p0"
    owned = {}

    def create(role, image, data, *flags):
        _, out = run((*docker, "create", "--name", f"pgrust-local-p0-{token}-{role}",
                      "--label", f"{label}={token}-{role}", "--pull=never", "--network=none", "--ipc=private",
                      "--no-healthcheck", "--mount", f"type=tmpfs,destination={data},tmpfs-size=536870912",
                      *flags, image, "infinity"))
        cid = out.strip()
        require(CID.fullmatch(cid), "invalid Docker container ID")
        owned[role] = cid
        inspect(cid, data)
        return cid

    def inspect(cid, data):
        # Never inspect Config.Env (lab credentials).
        fmt = ('{"host":{{json .HostConfig}},"network":{{json .NetworkSettings}},'
               '"mounts":{{json .Mounts}}}')
        _, out = run((*docker, "inspect", "--type=container", "--format", fmt, cid), show=True)
        config = json.loads(out)
        require_isolated(config["host"], config["network"], config["mounts"], data)

    def cleanup(role):
        cid = owned.get(role)
        if not cid:
            _, out = run((*docker, "container", "ls", "--all", "--no-trunc", "--filter",
                          f"label={label}={token}-{role}", "--format", "{{.ID}}"))
            cid = out.strip()
            require(not cid or CID.fullmatch(cid), "cleanup blocked: expected at most one owned container ID")
        if cid:
            code, out = run((*docker, "rm", "--force", "--volumes", cid), allowed=None, show=True)
            require(code == 0 or f"No such container: {cid}" in out, f"cleanup failed for container {cid}")
        owned.pop(role, None)

    data = PG_ROOT + PGDATA
    try:
        cid = create("lab", rust_image, data, "--entrypoint", "/bin/sleep", "--rm",
                     "--security-opt", "no-new-privileges=true")
        run((*docker, "start", cid))
        inspect(cid, data)
        execute = (*docker, "exec", cid)
        _, devices = run((*execute, "ls", "-1", "/sys/class/net"), show=True)
        require(devices.strip() == "lo", "runtime namespace must contain only loopback")
        _, fs = run((*execute, "stat", "-f", "-c", "%T", data), show=True)
        require(fs.strip() == "tmpfs", "PGDATA is not on tmpfs")
        run((*execute, "mkdir", "-p", LAB, PG_ROOT))
        run((*docker, "cp", str(work / "stage") + "/.", f"{cid}:{LAB}"), timeout=180)
        run((*execute, "chown", "-R", "65534:65534", LAB))
        cargo = (*docker, "exec", "--user=65534:65534", "--workdir", f"{LAB}/workspace", cid, *TOOL_ENV)
        run((*cargo, "/usr/local/cargo/bin/rustc", "--version"), show=True)
        run((*cargo, "/usr/local/cargo/bin/cargo", "metadata", "--offline", "--locked", "--format-version", "1",
             "--filter-platform", TARGET), timeout=180)

        # Donor never starts. Its local rootfs provides PostgreSQL and musl without a Docker build or a network.
        donor = create("pg-files", pg_image, PGDATA, "--entrypoint", "/bin/false")
        archive = work / "postgres-rootfs.tar"
        with archive.open("wb") as output:
            run((*docker, "export", donor), stdout=output, timeout=180)
        cleanup("pg-files")
        with archive.open("rb") as input_file:
            run((*docker, "exec", "-i", cid, "tar", "-xf", "-", "-C", PG_ROOT), stdin=input_file, timeout=180)
        archive.unlink()
        # A Docker export has an empty /dev. PostgreSQL uses null and urandom during initdb.
        run((*execute, "sh", "-ec", f"mknod -m 666 {PG_ROOT}/dev/null c 1 3; "
                                     f"mknod -m 666 {PG_ROOT}/dev/urandom c 1 9"))
        # Direct initdb avoids the image entrypoint's gosu and /dev/fd dependency on /proc.
        run((*execute, "chown", "70:70", data, f"{PG_ROOT}/var/run/postgresql"))
        pg_server = (f'/usr/bin/env -i PATH=/usr/local/bin:/usr/bin:/bin /usr/sbin/chroot '
                     f'--userspec=70:70 {PG_ROOT} /usr/local/bin/')
        pwfile = "/tmp/p0-password"
        init = (f'umask 077; trap \'rm -f {PG_ROOT}{pwfile}\' EXIT; '
                f'printf "%s\\n" "$POSTGRES_PASSWORD" >{PG_ROOT}{pwfile}; chown 70:70 {PG_ROOT}{pwfile}; '
                f'{pg_server}initdb -D {PGDATA} -U {DB} --auth-local=trust --auth-host=scram-sha-256 '
                f'--pwfile={pwfile} --encoding=UTF8 --no-locale')
        run((*docker, "exec", "--env", "POSTGRES_PASSWORD", cid, "/bin/sh", "-ec", init),
            child_env={**env, "POSTGRES_PASSWORD": password}, timeout=90, show=True)
        launch = (f'exec {pg_server}postgres -D {PGDATA} -c listen_addresses=127.0.0.1 '
                  f'-c dynamic_shared_memory_type=sysv >{PG_LOG} 2>&1')
        run((*docker, "exec", "-d", cid, "/bin/sh", "-ec", launch))

        def pg_exec(tool):
            return "/usr/sbin/chroot", PG_ROOT, f"/usr/local/bin/{tool}"
        deadline = time.monotonic() + 60
        try:
            while True:
                code, _ = run((*execute, *pg_exec("pg_isready"), "-h", "127.0.0.1",
                               "-p", "5432", "-U", DB, "-d", "postgres"), timeout=10, allowed=(0, 1, 2))
                if code == 0:
                    break
                require(time.monotonic() < deadline, "Postgres not ready within 60s")
                time.sleep(1)
            psql = (*docker, "exec", "-i", cid, *pg_exec("psql"), "-X", "-w", "-v", "ON_ERROR_STOP=1",
                    "-h", "/var/run/postgresql", "-p", "5432", "-U", DB)
            run((*psql, "-d", "postgres", "-c", f"CREATE DATABASE {DB}"))
            psql = (*psql, "-d", DB)
            _, version = run((*psql, "-Atc", "SHOW server_version_num"), show=True)
            require(re.fullmatch(r"16\d{4}", version.strip()), "Postgres server must be major 16")
            for migration in migrations:
                argv = (*psql, "--single-transaction", "--file=-")
                run(argv, data=(work / "stage/workspace" / migration).read_bytes(),
                    evidence=f"{subprocess.list2cmdline(argv)} [stdin: {migration.as_posix()}]")
        finally:
            run((*execute, "cat", PG_LOG), show=True, allowed=None)

        # Pass only the generated URL, never host DB settings; avoid printing even the lab password.
        test_prefix = (*docker, "exec", "--user=65534:65534", "--workdir", f"{LAB}/workspace",
                       "--env", "PGRUST_TEST_DATABASE_URL", cid)
        db_url = f"postgres://{DB}:{password}@127.0.0.1:5432/{DB}?sslmode=disable"
        test = ('exec "$@" PGRUST_TEST_DATABASE_URL="$PGRUST_TEST_DATABASE_URL" '
                '/usr/local/cargo/bin/cargo test --workspace --offline --locked -- --test-threads=1 --show-output')
        rust_exit, rust_out = run((*test_prefix, "/bin/sh", "-ec", test, "lab", *TOOL_ENV),
                                  child_env={**env, "PGRUST_TEST_DATABASE_URL": db_url},
                                  timeout=1800, allowed=None, show=True)
        rust_ok = settle_rust(rust_out)
        py_exit, py_out = run((sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s",
                               str(sdk / "python_worker_sdk/tests"), "-v"), timeout=180, allowed=None, show=True)
        count = re.search(r"^Ran (\d+) tests? in ", py_out, re.M)
        tests = int(count[1]) if count else 0
        print(f"Python SDK: tests={tests}", flush=True)
        require(rust_exit == 0 and rust_ok and py_exit == 0 and tests > 0 and re.search(r"^OK$", py_out, re.M),
                "suite gate failed: check exits, test totals, skips and pg_tests output above")
    finally:
        try:
            cleanup("pg-files")
        finally:
            cleanup("lab")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="self-check runner only; no dependencies or container")
    mode.add_argument("--preflight", action="store_true", help="read-only dependency checks; no container or suites")
    args = parser.parse_args()
    try:
        check() if args.check else verify(args.preflight)
    except (GateError, OSError, ValueError, KeyError, KeyboardInterrupt) as exc:
        print(f"Local P0 gate failed: {str(exc) or type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
