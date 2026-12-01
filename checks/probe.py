import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sleep-ms", type=int, default=0)
    parser.add_argument("--exit-code", type=int, default=0)
    parser.add_argument("--flood", action="store_true")
    parser.add_argument("--tree", action="store_true")
    parser.add_argument("--measure-memory", action="store_true")
    parser.add_argument("args", nargs="*")
    options = parser.parse_args()
    start_ns = time.perf_counter_ns()
    print("probe started", file=sys.stderr, flush=True)
    if options.flood:
        sys.stdout.write("я" * 300_000)
        sys.stderr.write("ж" * 300_000)
    if options.tree:
        child = subprocess.Popen([sys.executable, __file__, "--sleep-ms", "60000"])
        print(json.dumps({"child_pid": child.pid}), flush=True)
    time.sleep(options.sleep_ms / 1000)
    memory = {}
    if options.measure_memory:
        from memory import peak_working_set

        memory["peak_working_set_bytes"] = peak_working_set()
    print(json.dumps({
        "args": options.args,
        "cwd": str(Path.cwd()),
        "executable": sys.executable,
        "pid": os.getpid(),
        "parent_pid": os.getppid(),
        "start_ns": start_ns,
        "end_ns": time.perf_counter_ns(),
        "sample": "проверка",
    } | memory, ensure_ascii=False))
    return options.exit_code


if __name__ == "__main__":
    sys.exit(main())
