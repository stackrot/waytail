from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict

from . import __version__
from .backend import (
    WaytailError,
    clear_exit_node,
    connect,
    disconnect,
    load_full_status,
    refresh_waybar,
    set_exit_node,
    waybar_payload,
    waybar_signal,
)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="waytail")
    root.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("waybar")
    commands.add_parser("status")
    commands.add_parser("panel")
    commands.add_parser("connect")
    commands.add_parser("disconnect")
    commands.add_parser("clear-exit")
    exit_command = commands.add_parser("set-exit")
    exit_command.add_argument("ip")
    return root


def _run_panel() -> int:
    try:
        from .panel import run_panel
    # gi.require_version raises ValueError when a typelib is missing.
    except (ImportError, ValueError) as error:
        raise WaytailError(str(error)) from error
    return run_panel()


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    # Waybar polls this all day, and building the parser costs more than
    # parsing the status does.
    if arguments == ["waybar"]:
        args = argparse.Namespace(command="waybar")
    else:
        args = parser().parse_args(arguments)
    if args.command == "waybar":
        print(json.dumps(waybar_payload(), ensure_ascii=False))
        return 0
    try:
        if args.command == "panel":
            return _run_panel()
        if args.command == "status":
            print(json.dumps(asdict(load_full_status()), indent=2, ensure_ascii=False))
            return 0
        # Reject a bad signal offset before changing anything.
        waybar_signal()
        if args.command == "connect":
            connect()
        elif args.command == "disconnect":
            disconnect()
        elif args.command == "set-exit":
            set_exit_node(args.ip)
        elif args.command == "clear-exit":
            clear_exit_node()
        refresh_waybar()
        return 0
    except WaytailError as error:
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
