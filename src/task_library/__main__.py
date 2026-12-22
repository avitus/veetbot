"""Run released JSON tasks in the ordinary offline sandbox."""

import argparse
import json
import sys
from dataclasses import asdict

from task_library import catalogue, lookup


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("run").add_argument("name")
    args = parser.parse_args()
    if args.command == "list":
        print(json.dumps([asdict(task) for task in catalogue()]))
        return
    task = lookup(args.name)
    if task.inputs != "json.v1" or task.outputs != "json.v1":
        parser.error("This task requires its domain adapter. Use analyze_range for video.")
    payload = sys.stdin.buffer.read(1_048_577)
    if len(payload) > 1_048_576:
        parser.error("Task input exceeds 1 MiB.")
    print(json.dumps(task.run(json.loads(payload)), allow_nan=False))


if __name__ == "__main__":
    main()
