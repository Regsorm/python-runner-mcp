import argparse
import ast
import json
from pathlib import Path
import re
import struct
import subprocess
import tomllib

from memory import peak_working_set


def manifest(binary):
    content = tomllib.loads(Path("Cargo.toml").read_text(encoding="utf-8"))
    assert content["package"]["name"] == binary.stem
    assert {"rmcp", "tokio", "axum"} <= content["dependencies"].keys()


def lockfile(binary):
    lock = tomllib.loads(Path("Cargo.lock").read_text(encoding="utf-8"))
    packages = lock["package"]
    assert any(package["name"] == binary.stem for package in packages)
    assert all(re.fullmatch(r"[a-f0-9]{64}", package["checksum"]) for package in packages if "source" in package)


def release_binary(binary):
    with binary.open("rb") as stream:
        assert stream.read(2) == b"MZ"
        stream.seek(0x3C)
        offset, = struct.unpack("<I", stream.read(4))
        stream.seek(offset)
        assert stream.read(4) == b"PE\0\0"


def specification(_binary):
    lines = Path("SPEC.md").read_text(encoding="utf-8-sig")
    block = lines.split("```json", 1)[1].split("```", 1)[0]
    jobs = json.loads(block)["jobs"]
    assert jobs and len({job["id"] for job in jobs}) == len(jobs)
    assert all(Path(job["cwd"]).is_absolute() and Path(job["script"]).suffix == ".py" for job in jobs)


def python_syntax(_binary):
    sources = list(Path("checks").glob("*.py"))
    assert sources
    for source in sources:
        ast.parse(source.read_text(encoding="utf-8"), filename=str(source))


def executable_startup(binary):
    # A deliberately invalid configuration verifies the binary's startup diagnostics.
    import os

    environment = os.environ | {"PYTHON_MCP_SLOTS": "0"}
    child = subprocess.run([binary], capture_output=True, env=environment, timeout=10)
    assert child.returncode != 0 and b"PYTHON_MCP_SLOTS must be a positive integer" in child.stderr


CHECKS = {
    check.__name__: check for check in
    (manifest, lockfile, release_binary, specification, python_syntax, executable_startup)
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("check", choices=CHECKS)
    parser.add_argument("binary", type=Path)
    args = parser.parse_args()
    CHECKS[args.check](args.binary)
    print(json.dumps({"check": args.check, "peak_working_set_bytes": peak_working_set()}))


if __name__ == "__main__":
    main()
