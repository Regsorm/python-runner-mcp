import argparse
import json
from pathlib import Path


def result_jobs(response):
    structured = response.get("structuredContent") or response.get("structured_content")
    if not isinstance(structured, dict):
        for block in response.get("content", []):
            if block.get("type") != "text":
                continue
            try:
                decoded = json.loads(block.get("text", ""))
            except (ValueError, TypeError):
                continue
            if isinstance(decoded, dict) and isinstance(decoded.get("results"), list):
                structured = decoded
                break
    return structured.get("results", []) if isinstance(structured, dict) else []


def call_record(item, event):
    response = item.get("result") or {}
    arguments = item.get("arguments") or {}
    duration = item.get("duration")
    duration_ms = None if duration is None else duration["secs"] * 1000 + duration["nanos"] / 1_000_000
    return {
        "id": item.get("id"),
        "started_at_ms": event.get("started_at_ms"),
        "duration_ms": duration_ms,
        "status": item.get("status"),
        "is_error": response.get("isError", False) or item.get("status") != "completed",
        "job_ids": [job.get("id") for job in arguments.get("jobs", [])],
        "results": [{key: job[key] for key in ("id", "status", "exit_code", "queue_ms", "run_ms") if key in job}
                    for job in result_jobs(response)],
    }


def collect(lines):
    turns = {}
    for line in lines:
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            if not line.endswith("\n"):
                break  # A live session may still be writing the last record.
            raise
        if message.get("type") != "event_msg":
            continue
        event = message.get("payload", {})
        turn_id = event.get("turn_id")
        if not turn_id:
            continue
        turn = turns.setdefault(turn_id, {"turn_id": turn_id, "duration_ms": None, "calls": []})
        if event.get("type") == "task_complete":
            turn["duration_ms"] = event.get("duration_ms")
        if event.get("type") != "item_completed":
            continue
        item = event.get("item", {})
        if (item.get("type"), item.get("server"), item.get("tool")) == (
            "McpToolCall", "python-runner-mcp", "run_python",
        ):
            turn["calls"].append(call_record(item, event))
    return [turn for turn in turns.values() if turn["calls"]]


def main():
    parser = argparse.ArgumentParser(description="Summarize MCP Python calls from a Codex Desktop session log.")
    parser.add_argument("rollout", type=Path)
    args = parser.parse_args()
    with args.rollout.open(encoding="utf-8") as lines:
        turns = collect(lines)
    print(json.dumps({
        "turn_count": len(turns),
        "call_count": sum(len(turn["calls"]) for turn in turns),
        "turns": turns,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
