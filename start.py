import argparse
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parent


def main():
    name = "python-runner-mcp.exe" if os.name == "nt" else "python-runner-mcp"
    bundled = ROOT / "bin" / name
    default_binary = bundled if bundled.is_file() else ROOT / "target" / "release" / name
    parser = argparse.ArgumentParser(description="Start the local Python MCP server.")
    parser.add_argument("--binary", type=Path, default=default_binary)
    parser.add_argument("--port", type=int, default=8060)
    parser.add_argument("--slots", type=int, default=8)
    args = parser.parse_args()

    binary = args.binary.resolve()
    if not binary.is_file():
        parser.error(f"Server binary missing: {binary}. Extract a release archive or build with cargo build --release --locked.")

    env = os.environ | {
        "PYTHON_MCP_EXECUTABLE": sys.executable,
        "PYTHON_MCP_PORT": str(args.port),
        "PYTHON_MCP_SLOTS": str(args.slots),
    }
    try:
        return subprocess.run([binary], env=env, shell=False).returncode
    except KeyboardInterrupt:
        return 130
    except OSError as error:
        parser.exit(1, f"Could not start {binary}: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
