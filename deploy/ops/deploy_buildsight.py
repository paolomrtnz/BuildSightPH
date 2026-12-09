#!/usr/bin/python3
"""Privileged BuildSight release runner, installed independently of CI artifacts."""

import fcntl
import gzip
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import syslog
import tarfile
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote


BASE = Path("/srv/buildsightph")
RELEASES = BASE / "releases"
CURRENT = BASE / "current"
STATE = BASE / ".deploy-state.json"
MARKER = ".buildsight-managed-v1"
PYTHON = "/usr/bin/python3"
SERVICE = "buildsightph.service"
APP_USER = "buildsightph"
CREDENTIAL = "/etc/buildsightph/app.json"
PRODUCTION_PORT = 18186
CANARY_PORT = 18196
BUCKET = "msi-ust-paid-sites-173677044880-us-east-1"
PREFIX = "paid-sites/buildsightph/1454149240/releases"
REPOSITORY = "https://github.com/paolomrtnz/BuildSightPH.git"
REF = "refs/heads/main"

MIB = 1024 * 1024
MAX_COMPRESSED = 100 * MIB
MAX_EXPANDED = 256 * MIB
MAX_TAR = MAX_EXPANDED + 32 * MIB
MAX_MEMBERS = 10_000
MAX_JSON = 16 * 1024
MAX_RESPONSE = 8 * MIB
CANARY_MEMORY_MIB = 144

SHA = r"[0-9a-f]{40}"
RUN = r"[1-9][0-9]{0,19}"
ATTEMPT = r"[1-9][0-9]{0,9}"
MANAGED_NAME = re.compile(rf"ci-{SHA}-{RUN}-{ATTEMPT}")
SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,179}")
ENV = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/root",
    "LANG": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_TERMINAL_PROMPT": "0",
}


class DeploymentError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise DeploymentError(message)


def log(error):
    # Only our own fixed messages leave the runner's implementation boundary.
    detail = str(error) if isinstance(error, DeploymentError) else type(error).__name__
    syslog.syslog(syslog.LOG_ERR, detail)


@contextmanager
def phase(name):
    try:
        yield
    except Exception as error:
        if not hasattr(error, "deploy_phase"):
            error.deploy_phase = name
        raise


def command(*args, timeout=15, check=True):
    return subprocess.run(
        args,
        cwd="/",
        env=ENV,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=check,
    )


def arguments(positional):
    require(len(positional) == 5, "Expected artifact key, digest, revision, run ID and attempt")
    key, digest, revision, run_id, attempt = positional
    require(re.fullmatch(r"[0-9a-f]{64}", digest), "Invalid SHA-256 digest")
    require(re.fullmatch(SHA, revision), "Invalid revision")
    require(re.fullmatch(RUN, run_id), "Invalid run ID")
    require(re.fullmatch(ATTEMPT, attempt), "Invalid run attempt")
    require(key == f"{PREFIX}/{revision}/{run_id}-{attempt}.tar.gz", "Unexpected S3 artifact key")
    return key, digest, {
        "format": 1,
        "project": "buildsightph",
        "repository_id": "1454149240",
        "revision": revision,
        "ref": REF,
        "run_id": run_id,
        "run_attempt": attempt,
    }


def trusted_stat(path, expected_type):
    info = path.lstat()
    require(
        expected_type(info.st_mode) and info.st_uid == 0 and info.st_mode & 0o022 == 0,
        "Deployment path is not root-owned and protected",
    )
    return info


@contextmanager
def host_lock():
    with phase("lock"):
        require(os.geteuid() == 0, "The host runner requires root")
        for path in (BASE.parent, BASE, RELEASES):
            trusted_stat(path, stat.S_ISDIR)
        fd = os.open(BASE / "deploy.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            require(
                stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_mode & 0o022 == 0,
                "Deployment lock is not a protected file",
            )
            deadline = time.monotonic() + 60
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    require(time.monotonic() < deadline, "Deployment lock timed out")
                    time.sleep(0.5)
        except BaseException:
            os.close(fd)
            raise
    try:
        yield
    finally:
        os.close(fd)


def current_release():
    require(CURRENT.is_symlink() and CURRENT.lstat().st_uid == 0, "Unexpected active pointer")
    active = CURRENT.resolve(strict=True)
    require(
        active.parent == RELEASES and SAFE_NAME.fullmatch(active.name),
        "Active pointer is outside the release directory",
    )
    trusted_stat(active, stat.S_ISDIR)
    return active


def preflight():
    require(sys.version_info[:3] == (3, 14, 4), "Unexpected host Python version")
    require(sys.flags.isolated, "The runner must start in isolated Python mode")
    require(
        shutil.disk_usage(BASE).free >= MAX_COMPRESSED + MAX_TAR + MAX_EXPANDED + 64 * MIB,
        "Insufficient free disk space to stage a release",
    )
    memory_line = next(
        line for line in Path("/proc/meminfo").read_text().splitlines()
        if line.startswith("MemAvailable:")
    )
    require(
        int(memory_line.split()[1]) >= (CANARY_MEMORY_MIB + 48) * 1024,
        "Insufficient available memory for the canary",
    )


def github_head():
    output = command("/usr/bin/git", "ls-remote", "--exit-code", REPOSITORY, REF).stdout
    matched = re.fullmatch(rb"([0-9a-f]{40})\trefs/heads/main\n", output)
    require(matched, "GitHub returned an unexpected production ref")
    return matched[1].decode("ascii")


def sha256(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def download(key, digest, destination):
    import boto3
    from botocore.config import Config

    config = Config(
        region_name="us-east-1", connect_timeout=5, read_timeout=15,
        retries={"mode": "standard", "total_max_attempts": 3},
    )
    client = boto3.client("s3", config=config, endpoint_url="https://s3.us-east-1.amazonaws.com")
    with closing(client) as s3:
        response = s3.get_object(Bucket=BUCKET, Key=key, ExpectedBucketOwner="173677044880")
        with response["Body"] as source:
            size = response["ContentLength"]
            require(type(size) is int and 0 < size <= MAX_COMPRESSED, "Invalid S3 artifact size")
            with destination.open("xb") as output:
                limit = time.monotonic() + 120
                require(copy_bounded(source, output, size, limit) == size, "Downloaded artifact size mismatch")
    require(sha256(destination) == digest, "Downloaded artifact digest mismatch")


def copy_bounded(source, output, limit, deadline=None):
    remaining = limit
    while chunk := source.read(min(remaining + 1, MIB)):
        require(deadline is None or time.monotonic() <= deadline, "Artifact transfer timed out")
        require(len(chunk) <= remaining, "File or stream exceeds size limit")
        output.write(chunk)
        remaining -= len(chunk)
    return limit - remaining


def json_object(pairs):
    result = {}
    for name, value in pairs:
        require(name not in result, "Repeated key in JSON object")
        result[name] = value
    return result


def read_json(path):
    info = trusted_stat(path, stat.S_ISREG)
    require(info.st_size <= MAX_JSON, "Deployment metadata exceeds size limit")
    return json.loads(path.read_bytes(), object_pairs_hook=json_object)


def artifact_member(member):
    # Tar records use POSIX names. Check the raw components before building a path.
    name = member.name
    parts = name.split("/")
    require(
        0 < len(name) <= 512 and len(parts) <= 24
        and all(part not in ("", ".", "..") and len(part.encode("utf-8")) <= 255 for part in parts)
        and "\\" not in name and name.isprintable(),
        "Unsafe artifact member path",
    )
    directory = member.type == tarfile.DIRTYPE
    require(
        member.sparse is None and member.type in {tarfile.DIRTYPE, tarfile.REGTYPE, tarfile.AREGTYPE}
        and member.size >= 0 and (not directory or member.size == 0),
        "Unsupported artifact member type",
    )

    if name == "manifest.json":
        require(not directory and member.size <= MAX_JSON, "Invalid manifest member")
    elif parts[0] == "backend":
        require(
            (directory and len(parts) == 1)
            or (not directory and len(parts) == 2 and (parts[1].endswith(".py") or parts[1] == "requirements.txt")),
            "Unexpected backend artifact member",
        )
    elif parts[0] == "frontend":
        require(
            (directory and name in ("frontend", "frontend/dist"))
            or (len(parts) > 2 and parts[1] == "dist"),
            "Unexpected frontend artifact member",
        )
    else:
        require(
            parts[0] == "vendor" and (directory or len(parts) > 1)
            and (len(parts) == 1 or parts[1] != "bin")
            and "__pycache__" not in parts and not name.endswith((".pyc", ".pyo")),
            "Unexpected runtime dependency artifact member",
        )
    return name, directory


def unpack(downloaded, uncompressed, candidate, manifest):
    # Bound the entire tar stream, including extended headers and padding.
    with gzip.open(downloaded, "rb") as source, uncompressed.open("xb") as output:
        copy_bounded(source, output, MAX_TAR)
    with tarfile.open(uncompressed, "r:", stream=True) as archive:
        seen = set()
        expanded = 0
        for member in archive:
            name, directory = artifact_member(member)
            require(len(seen) < MAX_MEMBERS, "Artifact contains too many members")
            require(name not in seen, "Repeated path in artifact")
            seen.add(name)
            expanded += member.size
            require(expanded <= MAX_EXPANDED, "Artifact exceeds expanded size limit")
            destination = candidate / name
            if directory:
                destination.mkdir(mode=0o755, parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            with archive.extractfile(member) as source, destination.open("xb") as output:
                size = copy_bounded(source, output, member.size)
            require(size == member.size, "Artifact member is truncated")

        # A malformed next header can also end tarfile iteration after valid members.
        # Verify the remaining raw bytes begin with the two POSIX end-of-archive blocks.
        require(uncompressed.stat().st_size - archive.offset >= 1024, "Missing end of tar archive")
        archive.fileobj.seek(archive.offset)
        while chunk := archive.fileobj.read(MIB):
            require(not chunk.strip(b"\0"), "Unexpected trailing data in artifact")

    reported = read_json(candidate / "manifest.json")
    require(
        isinstance(reported, dict) and type(reported.get("format")) is int and reported == manifest,
        "Artifact manifest does not match this deployment",
    )
    for path in (
        "backend/main.py", "backend/requirements.txt", "frontend/dist/index.html",
        "vendor/fastapi/__init__.py", "vendor/uvicorn/__init__.py", "vendor/pymysql/__init__.py",
    ):
        require((candidate / path).is_file(), "Artifact is missing a required runtime file")
    downloaded.unlink()
    uncompressed.unlink()


class ModuleScripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and attrs.get("type") == "module":
            src = attrs.get("src") or ""
            require(
                re.fullmatch(r"/assets/[A-Za-z0-9_./-]+\.js", src)
                and all(part not in ("", ".", "..") for part in src[1:].split("/")),
                "Unexpected frontend module path",
            )
            self.paths.append(src)


def frontend_proof(release):
    dist = release / "frontend" / "dist"
    index = dist / "index.html"
    require(0 < index.stat().st_size <= MAX_RESPONSE, "Unexpected index size")
    scripts = ModuleScripts()
    scripts.feed(index.read_text(encoding="utf-8"))
    require(scripts.paths, "Frontend index is missing its module script")
    proof = {"/": sha256(index)}
    for src in scripts.paths:
        asset = dist / src[1:]
        require(0 < asset.stat().st_size <= MAX_RESPONSE, "Unexpected frontend module size")
        proof[src] = sha256(asset)
    return proof


def response(port, path):
    budget = 36 if path.startswith("/api/") else 8
    route = path.split("?", 1)[0]
    if route.startswith("/assets/"):
        route = "frontend module"
    try:
        result = command(
            "/usr/bin/curl", "-q", "--silent", "--fail", "--noproxy", "*",
            "--proto", "=http", "--max-redirs", "0", "--connect-timeout", "1",
            "--max-time", str(budget), "--max-filesize", str(MAX_RESPONSE), "--write-out", "\n%{response_code}",
            f"http://127.0.0.1:{port}{quote(path, safe='/?=_-')}", timeout=budget + 2,
        ).stdout
    except subprocess.CalledProcessError as error:
        raise DeploymentError(f"HTTP health check failed for {route} (curl {error.returncode})") from None
    require(result.endswith(b"\n200") and len(result) <= MAX_RESPONSE + 4, "Unexpected HTTP response")
    return result[:-4]


def check_app(port, proof):
    deadline = time.monotonic() + 30
    while True:
        try:
            require(json.loads(response(port, "/healthz")) == {"status": "ok"}, "Health check failed")
            break
        except (ValueError, DeploymentError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise DeploymentError("Service did not become healthy")
            time.sleep(0.5)

    overview = json.loads(response(port, "/api/overview"))
    require(
        isinstance(overview, dict) and type(overview.get("total_contracts")) is int
        and overview["total_contracts"] > 0,
        "Overview did not return live data",
    )
    projects = json.loads(response(port, "/api/projects?page_size=1"))
    require(
        isinstance(projects, dict) and projects.get("page_size") == 1
        and type(projects.get("total")) is int and projects["total"] > 0
        and isinstance(projects.get("items"), list) and len(projects["items"]) == 1,
        "Projects did not return live data",
    )
    for path, digest in proof.items():
        require(hashlib.sha256(response(port, path)).hexdigest() == digest, "Frontend content mismatch")


def stage(candidate):
    venv = candidate / ".venv"
    command(PYTHON, "-I", "-m", "venv", "--without-pip", str(venv), timeout=30)
    site_packages = venv / "lib" / "python3.14" / "site-packages"
    site_packages.rmdir()
    (candidate / "vendor").rename(site_packages)
    (candidate / MARKER).touch(exist_ok=False)
    candidate.chmod(0o755)


def run_canary(candidate, proof):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", CANARY_PORT))

    unit = f"buildsightph-canary-{uuid.uuid4().hex}.service"
    try:
        command(
            "/usr/bin/systemd-run", "--quiet", "--collect", f"--unit={unit}", f"--uid={APP_USER}",
            f"--working-directory={candidate}", "--property=Type=exec",
            f"--property=LoadCredential=mysql.json:{CREDENTIAL}",
            "--property=NoNewPrivileges=yes", "--property=ProtectSystem=strict",
            "--property=ProtectHome=yes", "--property=PrivateTmp=yes", "--property=TimeoutStopSec=5s",
            "--property=RuntimeMaxSec=120s", f"--property=MemoryMax={CANARY_MEMORY_MIB}M",
            "--property=CPUQuota=100%", "--property=TasksMax=32",
            f"--setenv=BUILDSIGHT_MYSQL_CONFIG=/run/credentials/{unit}/mysql.json",
            "--setenv=PYTHONDONTWRITEBYTECODE=1",
            str(candidate / ".venv" / "bin" / "python"),
            "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(CANARY_PORT),
        )
        check_app(CANARY_PORT, proof)
        command("/usr/bin/systemctl", "is-active", "--quiet", unit)
    finally:
        stopped = command("/usr/bin/systemctl", "stop", unit, timeout=15, check=False)
        if stopped.returncode:
            active = command("/usr/bin/systemctl", "is-active", "--quiet", unit, check=False)
            require(active.returncode in (3, 4), "Canary service could not be stopped")


def fsync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare_state(previous=None, pending=None):
    location = BASE / f".deploy-state-{uuid.uuid4().hex}.tmp"
    try:
        with location.open("x", encoding="utf-8") as output:
            os.fchmod(output.fileno(), 0o600)
            json.dump({"previous": previous, "pending": pending}, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(location, STATE)
        fsync_directory(BASE)
    finally:
        location.unlink(missing_ok=True)


def load_state():
    state = read_json(STATE) if STATE.exists() or STATE.is_symlink() else {"previous": None, "pending": None}
    require(isinstance(state, dict) and state.keys() == {"previous", "pending"}, "Invalid deployment state")
    previous = state["previous"]
    pending = state["pending"]
    require(
        previous is None or isinstance(previous, str) and SAFE_NAME.fullmatch(previous),
        "Invalid previous release in state",
    )
    if pending is not None:
        require(
            isinstance(pending, dict) and pending.keys() == {"original", "candidate"}
            and isinstance(pending["original"], str) and SAFE_NAME.fullmatch(pending["original"])
            and isinstance(pending["candidate"], str) and MANAGED_NAME.fullmatch(pending["candidate"])
            and pending["original"] != pending["candidate"],
            "Invalid pending release in state",
        )
    return state


def replace_current(candidate):
    link = BASE / f".deploy-current-{uuid.uuid4().hex}.tmp"
    try:
        link.symlink_to(candidate)
        os.replace(link, CURRENT)
        fsync_directory(BASE)
    finally:
        link.unlink(missing_ok=True)


def restart_and_check(proof):
    command("/usr/bin/systemctl", "restart", SERVICE, timeout=30)
    check_app(PRODUCTION_PORT, proof)
    command("/usr/bin/systemctl", "is-active", "--quiet", SERVICE)


def managed(path):
    if not MANAGED_NAME.fullmatch(path.name):
        return False
    try:
        trusted_stat(path, stat.S_ISDIR)
        trusted_stat(path / MARKER, stat.S_ISREG)
    except (OSError, DeploymentError):
        return False
    return True


def retain(active_name, previous_name):
    for path in RELEASES.iterdir():
        if path.name not in (active_name, previous_name) and managed(path):
            shutil.rmtree(path)


def recover_pending():
    with phase("rollback"):
        state = load_state()
        pending = state["pending"]
        if pending is None:
            return
        active = current_release()
        require(active.name in pending.values(), "Active pointer changed during pending deployment")
        original = RELEASES / pending["original"]
        trusted_stat(original, stat.S_ISDIR)
        proof = frontend_proof(original)
        if active != original:
            replace_current(original)
        restart_and_check(proof)
        prepare_state(previous=state["previous"])


def deploy(key, digest, manifest):
    with host_lock():
        recover_pending()
        with phase("preflight"):
            active = current_release()
            trusted_stat(active, stat.S_ISDIR)
            active_proof = frontend_proof(active)
            state = load_state()
        with phase("head"):
            if github_head() != manifest["revision"]:
                return "stale"
        if managed(active) and read_json(active / "manifest.json").get("revision") == manifest["revision"]:
            with phase("activate"):
                check_app(PRODUCTION_PORT, active_proof)
            with phase("cleanup"):
                retain(active.name, state["previous"])
            return "already-active"

        with phase("preflight"):
            preflight()
        name = f'ci-{manifest["revision"]}-{manifest["run_id"]}-{manifest["run_attempt"]}'
        candidate = RELEASES / name
        if candidate.exists() or candidate.is_symlink():
            with phase("cleanup"):
                require(
                    managed(candidate) and name not in (active.name, state["previous"]),
                    "Release path is already in use",
                )
                shutil.rmtree(candidate)

        try:
            with tempfile.TemporaryDirectory(prefix=".deploy-", dir=BASE) as temporary:
                staging = Path(temporary)
                downloaded = staging / "release.tar.gz"
                with phase("download"):
                    download(key, digest, downloaded)
                payload = staging / "payload"
                payload.mkdir(mode=0o700)
                with phase("artifact"):
                    unpack(downloaded, staging / "release.tar", payload, manifest)
                    proof = frontend_proof(payload)
                with phase("stage"):
                    stage(payload)
                    payload.rename(candidate)
                    fsync_directory(RELEASES)
            with phase("canary"):
                run_canary(candidate, proof)
            with phase("head"):
                if github_head() != manifest["revision"]:
                    return "stale"
            with phase("activate"):
                require(current_release() == active, "Active pointer changed while staging")
                prepare_state(previous=state["previous"], pending={"original": active.name, "candidate": name})
                try:
                    replace_current(candidate)
                    restart_and_check(proof)
                    prepare_state(previous=active.name)
                except Exception:
                    recover_pending()
                    raise
            with phase("cleanup"):
                retain(name, active.name)
            return "activated"
        finally:
            with phase("cleanup"):
                pending = load_state()["pending"]
                # Preserve the candidate while an incomplete switch could still refer to it.
                if pending is None and managed(candidate) and current_release() != candidate:
                    shutil.rmtree(candidate)


def interrupted(_signum, _frame):
    raise DeploymentError("Deployment command was interrupted")


def main():
    os.umask(0o022)
    syslog.openlog("buildsightph-deploy", syslog.LOG_PID, syslog.LOG_DAEMON)
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    try:
        with phase("input"):
            inputs = arguments(sys.argv[1:])
        status = deploy(*inputs)
    except Exception as error:
        log(error)
        status = f"failed-{getattr(error, 'deploy_phase', 'preflight')}"
    print(f"DEPLOY_STATUS={status}", flush=True)
    return 1 if status.startswith("failed-") else 0


if __name__ == "__main__":
    sys.exit(main())
