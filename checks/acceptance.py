import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
PROBE = "checks/probe.py"
ON_WINDOWS = os.name == "nt"
DEFAULT_BINARY = ROOT / "target" / "release" / ("python-runner-mcp.exe" if ON_WINDOWS else "python-runner-mcp")
LOG_DIRECTORY = Path(tempfile.gettempdir()) / "codex-runs" / "python-runner-mcp"


def rpc(port, method, params=None, *, headers=None):
    request = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        request["params"] = params
    merged_headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    merged_headers.update(headers or {})
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=90)
    try:
        conn.request("POST", "/mcp", json.dumps(request).encode("utf-8"), merged_headers)
        response = conn.getresponse()
        data = response.read()
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}: {data.decode(errors='replace')}")
        assert response.headers.get_content_type() == "application/json", response.headers
        assert response.getheader("Mcp-Session-Id") is None, response.headers
        return json.loads(data)
    finally:
        conn.close()


def run_batch(port, jobs):
    response = rpc(port, "tools/call", {"name": "run_python", "arguments": {"jobs": jobs}})
    assert "result" in response and not response["result"].get("isError"), response
    return response["result"]["structuredContent"]["results"]


def job(identifier, *args, **overrides):
    return {"id": identifier, "script": PROBE, "cwd": str(ROOT), "args": list(args)} | overrides


def inline_job(identifier, code, *args, **overrides):
    return {"id": identifier, "code": code, "cwd": str(ROOT), "args": list(args)} | overrides


def health(port):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", "/health")
        response = conn.getresponse()
        assert response.status == 200, response.status
        return json.loads(response.read())
    finally:
        conn.close()


@contextmanager
def server(binary, slots, log_name, log_directory=LOG_DIRECTORY):
    log_directory.mkdir(parents=True, exist_ok=True)
    log = log_directory / f"{log_name}.log"
    env = os.environ | {
        "PYTHON_MCP_EXECUTABLE": sys.executable,
        "PYTHON_MCP_PORT": "0",
        "PYTHON_MCP_SLOTS": str(slots),
    }
    started = time.perf_counter_ns()
    with log.open("wb") as stream, subprocess.Popen(
        [binary], env=env, stdout=stream, stderr=stream,
        creationflags=subprocess.CREATE_NO_WINDOW if ON_WINDOWS else 0,
    ) as process:
        try:
            until = time.monotonic() + 10
            while time.monotonic() < until:
                contents = log.read_text(encoding="utf-8", errors="replace")
                if process.poll() is not None:
                    raise RuntimeError(f"Server exited {process.returncode}: {contents}")
                match = re.search(r"address=127\.0\.0\.1:(\d+)", contents)
                if match:
                    port = int(match.group(1))
                    assert health(port) == {"status": "ok", "pid": process.pid, "slots": slots}
                    break
                time.sleep(0.005)
            else:
                raise TimeoutError(f"Server failed readiness. See {log}")
            yield port, process.pid, (time.perf_counter_ns() - started) / 1_000_000
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)


def peak_overlap(results):
    assert all(item["status"] == "ok" for item in results), results
    events = []
    for item in results:
        output = json.loads(item["stdout"])
        events.extend(((output["start_ns"], 1), (output["end_ns"], -1)))
    peak, active = 0, 0
    for _, change in sorted(events):
        active += change
        peak = max(peak, active)
    return peak


def process_stopped(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        return ctypes.get_last_error() == 87
    try:
        return kernel.WaitForSingleObject(handle, 0) == 0
    finally:
        kernel.CloseHandle(handle)


def check_contract(port, server_pid):
    listed = rpc(port, "tools/list", {})["result"]["tools"]
    assert [tool["name"] for tool in listed] == ["run_python"], listed
    initialized = rpc(port, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "python-runner-acceptance", "version": "1"},
    })["result"]
    assert initialized["serverInfo"]["name"] == "python-runner-mcp", initialized
    for headers in ({"Host": "example.com"}, {"Origin": "https://example.com"}):
        try:
            rpc(port, "tools/list", {}, headers=headers)
        except RuntimeError as err:
            assert "HTTP 403" in str(err), err
        else:
            raise AssertionError(f"Unexpected request acceptance: {headers}")

    args = ["two words", 'кавычки "внутри"', "trailing slash\\", "", "с пробелом"]
    valid = job("first", "--", *args)
    timeout_probe_args = ["--sleep-ms", "60000"]
    if ON_WINDOWS:
        timeout_probe_args.append("--tree")
    results = run_batch(port, [
        valid,
        job("exit", "--exit-code", "17", script=str(ROOT / PROBE)),
        job("spawn", cwd=str(ROOT / "directory-that-does-not-exist")),
        job("missing-script", script="missing.py"),
        job("timeout", *timeout_probe_args, timeout_ms=800),
        job("large", "--flood"),
        job("next"),
    ])
    first, exit_job, spawner, missing, timed, large, successor = results
    assert [item["id"] for item in results] == ["first", "exit", "spawn", "missing-script", "timeout", "large", "next"]
    payload = json.loads(first["stdout"])
    assert first["status"] == "ok" and first["exit_code"] == 0 and first["run_ms"] > 0, first
    assert payload["args"] == args and payload["sample"] == "проверка", payload
    assert Path(payload["cwd"]) == ROOT and Path(payload["executable"]) == Path(sys.executable), payload
    assert payload["parent_pid"] == server_pid, payload
    assert exit_job["status"] == "exit_error" and exit_job["exit_code"] == 17, exit_job
    assert spawner["status"] == "spawn_error" and "exit_code" not in spawner and spawner["stderr"], spawner
    assert missing["status"] == "exit_error" and missing["exit_code"] != 0, missing
    assert timed["status"] == "timeout" and "exit_code" not in timed and 750 <= timed["run_ms"] < 3000, timed
    if ON_WINDOWS:
        assert process_stopped(json.loads(timed["stdout"])["child_pid"]), timed
    assert "probe started" in timed["stderr"], timed
    for name in ("stdout", "stderr"):
        assert "[output truncated after 65536 bytes]" in large[name], name
        assert len(large[name].encode("utf-8")) < 65600, name
    assert large["exit_code"] == 0 and successor["status"] == "ok" and successor["queue_ms"] >= 750, successor
    for invalid in ([], [valid, valid], [job(" ")], [job("cwd", cwd="relative")],
                    [job("ext", script="sample.exe")], [job("timeout", timeout_ms=0)]):
        answer = rpc(port, "tools/call", {"name": "run_python", "arguments": {"jobs": invalid}})
        assert answer.get("error", {}).get("code") == -32602, answer
    return {"first": first, "exit": exit_job, "spawn": spawner, "timeout": timed, "next": successor}


def check_slots(port, slots):
    batches = [[job(f"{label}-{index}", "--sleep-ms", "300") for index in range(10)] for label in "ab"]
    first_peak = peak_overlap(run_batch(port, batches[0]))
    with ThreadPoolExecutor(max_workers=2) as pool:
        both = list(pool.map(lambda jobs: run_batch(port, jobs), batches))
    joint_peak = peak_overlap(both[0] + both[1])
    assert (first_peak, joint_peak) == (slots, slots), (slots, first_peak, joint_peak)
    return {"slots": slots, "one_batch_peak": first_peak, "two_batches_peak": joint_peak}


def check_inline(port, server_pid):
    from_file = job("mixed-file")
    args = ["two words", 'кавычки "внутри"', "trailing slash\\", ""]
    code = f"#{'x' * 90_000}\n" + (
        "import json, os, sys\n"
        "print(json.dumps(dict(source=__file__, args=sys.argv, cwd=os.getcwd(), "
        "parent=os.getppid(), text='проверка'), ensure_ascii=False))\n"
        "print('отдельный поток', file=sys.stderr)\n"
    )
    results = run_batch(port, [
        inline_job("inline", code, *args),
        from_file,
        inline_job("inline-syntax", "def invalid syntax"),
        inline_job("inline-deadline", "import time\nprint('started', flush=True)\ntime.sleep(60)", timeout_ms=800),
        inline_job("inline-after-timeout", "print('successor')"),
    ])
    assert [item["id"] for item in results] == [
        "inline", "mixed-file", "inline-syntax", "inline-deadline", "inline-after-timeout",
    ], results
    inline, file_result, syntax, timed, successor = results
    assert inline["status"] == "ok" and inline["exit_code"] == 0, inline
    payload = json.loads(inline["stdout"])
    assert payload["source"] == "<stdin>" and payload["parent"] == server_pid, payload
    assert payload["args"] == ["-", *args] and Path(payload["cwd"]) == ROOT, payload
    assert payload["text"] == "проверка" and inline["stderr"].strip() == "отдельный поток", inline
    assert file_result["status"] == "ok", file_result
    assert syntax["status"] == "exit_error" and "SyntaxError" in syntax["stderr"], syntax
    assert timed["status"] == "timeout" and timed["stdout"].strip() == "started", timed
    assert successor["status"] == "ok" and successor["stdout"].strip() == "successor", successor
    for invalid in (from_file | {"code": "print(1)"}, {"id": "neither", "cwd": str(ROOT)},
                    inline_job("empty-code", " \n\t")):
        answer = rpc(port, "tools/call", {"name": "run_python", "arguments": {"jobs": [invalid]}})
        assert answer.get("error", {}).get("code") == -32602, answer
    return {"source_bytes": len(code.encode("utf-8")), "results": results, "invalid_inputs_rejected": 3}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", type=Path, default=DEFAULT_BINARY)
    parser.add_argument("--log-dir", type=Path, default=LOG_DIRECTORY)
    args = parser.parse_args()
    report = {"parallelism": []}
    invalid_env = os.environ | {"PYTHON_MCP_EXECUTABLE": sys.executable, "PYTHON_MCP_SLOTS": "0"}
    binary = args.binary.resolve()
    invalid = subprocess.run([binary], env=invalid_env, capture_output=True, timeout=10)
    assert invalid.returncode != 0 and b"PYTHON_MCP_SLOTS must be a positive integer" in invalid.stderr, invalid
    report["invalid_config"] = invalid.stderr.decode().strip()
    for slots in (1, 4, 8):
        with server(binary, slots, f"acceptance-{slots}", args.log_dir) as (port, pid, startup_ms):
            if slots == 1:
                report["contract"] = check_contract(port, pid)
                report["inline"] = check_inline(port, pid)
            report["parallelism"].append(check_slots(port, slots) | {"startup_to_health_ms": startup_ms})
    result_path = args.log_dir / "acceptance.json"
    result_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(result_path)
    print(json.dumps(report["parallelism"], ensure_ascii=False))


if __name__ == "__main__":
    main()
