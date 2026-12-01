import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time

from acceptance import LOG_DIRECTORY, ROOT, job, run_batch, server
from memory import peak_working_set
from workload import CHECKS


def ps_literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def subprocess_job(request, powershell=None):
    command = [sys.executable, str(ROOT / request["script"]), *request["args"]]
    if powershell is not None:
        invocation = "& " + " ".join(map(ps_literal, command))
        command = [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", invocation]
    env = os.environ | {"PYTHONIOENCODING": "utf-8"}
    result = subprocess.run(command, cwd=request["cwd"], env=env, capture_output=True,
                            timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, (result.returncode, result.stderr.decode(errors="replace"))
    return json.loads(result.stdout)["peak_working_set_bytes"]


def mcp_job(port, jobs):
    results = run_batch(port, jobs)
    assert all(item["status"] == "ok" for item in results), results
    return [json.loads(item["stdout"])["peak_working_set_bytes"] for item in results]


def sample(invoke, jobs):
    start = time.perf_counter_ns()
    children = invoke(jobs)
    return {"batch_ms": (time.perf_counter_ns() - start) / 1_000_000,
            "children_peak_working_set_bytes": children}


def summarize(samples):
    elapsed = [entry["batch_ms"] for entry in samples]
    return {"runs": len(samples), "median_batch_ms": statistics.median(elapsed),
            "p95_batch_ms": sorted(elapsed)[math.ceil(0.95 * len(elapsed)) - 1],
            "total_sampled_ms": sum(elapsed),
            "max_child_peak_working_set_bytes": max(max(e["children_peak_working_set_bytes"]) for e in samples),
            "samples": samples}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, default=ROOT / "target/release/python-runner-mcp.exe")
    parser.add_argument("--powershell", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=20)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be positive")
    jobs_by_workload = {
        "single": [job("single", "--measure-memory")],
        "project_checks": [job(name, name, str(args.binary.resolve()), script="checks/workload.py") for name in CHECKS],
    }
    report = {"python": sys.executable, "powershell": str(args.powershell), "cwd": str(ROOT),
              "workloads": jobs_by_workload, "slot_results": {}}
    for slots in (1, 4, 8):
        startup_samples = []
        for index in range(5):
            with server(args.binary, slots, f"cold-{slots}-{index}") as (_, _, startup_ms):
                startup_samples.append({"batch_ms": startup_ms, "children_peak_working_set_bytes": [0]})
        startup = summarize(startup_samples)
        del startup["max_child_peak_working_set_bytes"]
        startup["samples"] = [entry["batch_ms"] for entry in startup_samples]
        with server(args.binary, slots, f"benchmark-{slots}") as (port, pid, _), ThreadPoolExecutor(slots) as pool:
            modes = {
                "direct": lambda jobs: list(pool.map(subprocess_job, jobs)),
                "powershell": lambda jobs: list(pool.map(partial(subprocess_job, powershell=args.powershell), jobs)),
                "mcp": partial(mcp_job, port),
            }
            samples = {name: {mode: [] for mode in modes} for name in jobs_by_workload}
            for workload, jobs in jobs_by_workload.items():
                for invoke in modes.values():
                    invoke(jobs)
                names = list(modes)
                for index in range(args.runs):
                    offset = index % len(names)
                    for name in names[offset:] + names[:offset]:
                        samples[workload][name].append(sample(modes[name], jobs))
            report["slot_results"][slots] = {
                "startup_to_health_ms": startup,
                "server_peak_working_set_bytes": peak_working_set(pid),
                "warmed": {workload: {mode: summarize(values) for mode, values in cases.items()}
                           for workload, cases in samples.items()},
            }
        print(f"Completed benchmark for {slots} slots", flush=True)
    target = LOG_DIRECTORY / "benchmark.json"
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(target)


if __name__ == "__main__":
    main()
