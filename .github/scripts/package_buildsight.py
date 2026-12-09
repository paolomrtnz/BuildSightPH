"""Package the BuildSight runtime for the UST production host."""

import argparse
import io
import json
import os
from pathlib import Path
import re
import stat
import tarfile


ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ID = "1454149240"
PRODUCTION_REF = "refs/heads/main"
MAX_COMPRESSED = 100 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024
MAX_MEMBERS = 10_000


def release_manifest():
    revision = os.environ["GITHUB_SHA"]
    run_id = os.environ["GITHUB_RUN_ID"]
    run_attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    if (
        os.environ["GITHUB_REPOSITORY_ID"] != REPOSITORY_ID
        or os.environ["GITHUB_REF"] != PRODUCTION_REF
        or not re.fullmatch(r"[0-9a-f]{40}", revision)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", run_id)
        or not re.fullmatch(r"[1-9][0-9]{0,9}", run_attempt)
    ):
        raise SystemExit("Invalid BuildSight release identity")

    return {
        "format": 1,
        "project": "buildsightph",
        "repository_id": REPOSITORY_ID,
        "revision": revision,
        "ref": PRODUCTION_REF,
        "run_id": run_id,
        "run_attempt": run_attempt,
    }


def runtime_files(vendor):
    for path in sorted((ROOT / "backend").glob("*.py")):
        yield path, path.relative_to(ROOT).as_posix()
    yield ROOT / "backend/requirements.txt", "backend/requirements.txt"

    for folder, prefix in ((ROOT / "frontend/dist", "frontend/dist"), (vendor, "vendor")):
        for path in sorted(folder.rglob("*")):
            relative = path.relative_to(folder)
            if prefix == "vendor" and relative.parts[0] == "bin":
                continue
            if any(part.startswith(".") or part == "__pycache__" for part in relative.parts):
                continue
            if stat.S_ISDIR(path.lstat().st_mode) or path.suffix.lower() in {".pyc", ".pyo"}:
                continue
            yield path, f"{prefix}/{relative.as_posix()}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    manifest = json.dumps(release_manifest(), sort_keys=True).encode()
    required = {"backend/main.py", "backend/requirements.txt", "frontend/dist/index.html"}
    has_vendor_files = False
    total = len(manifest)
    count = 1

    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(args.out, "w:gz") as archive:
        member = tarfile.TarInfo("manifest.json")
        member.size = len(manifest)
        member.mode = 0o644
        archive.addfile(member, io.BytesIO(manifest))

        for path, name in runtime_files(args.vendor):
            file_stat = path.lstat()
            if (
                not stat.S_ISREG(file_stat.st_mode)
                or not re.fullmatch(r"[A-Za-z0-9_+.-]+(?:/[A-Za-z0-9_+.-]+)*", name)
                or path.suffix.lower() in {".sql", ".db", ".sqlite", ".sqlite3"}
            ):
                raise SystemExit(f"Unexpected release file: {name}")
            count += 1
            total += file_stat.st_size
            if count > MAX_MEMBERS or total > MAX_EXPANDED:
                raise SystemExit("Expanded release exceeds limits")

            member = tarfile.TarInfo(name)
            member.mode = 0o644
            member.size = file_stat.st_size
            with path.open("rb") as stream:
                archive.addfile(member, stream)
            required.discard(name)
            has_vendor_files |= name.startswith("vendor/")

    compressed = args.out.stat().st_size
    if required or not has_vendor_files:
        raise SystemExit("Release is missing required runtime files")
    if compressed > MAX_COMPRESSED:
        raise SystemExit("Compressed release exceeds limits")

    print(f"Packaged {count} files ({total} bytes expanded, {compressed} bytes compressed)")


if __name__ == "__main__":
    main()
