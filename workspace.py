#!/usr/bin/env python3
from __future__ import annotations

import argparse
import locale
import os
from pathlib import Path
import shlex
import subprocess
import sys


def parser() -> argparse.ArgumentParser:
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    root = argparse.ArgumentParser(prog="workspace.py", description="CTF Workspace for WSL.")
    root.add_argument("--root", type=Path, default=Path.home(), help="directory containing contest folders")
    root.add_argument("--state-dir", type=Path, default=data / "ctf-workspace",
                      help="WSL directory for the shared browser profile and application state")
    root.add_argument("--codex", help="WSL Codex CLI executable")
    root.add_argument("--playwright", help="use a compatible Playwright CLI executable")
    commands = root.add_subparsers(dest="command")
    commands.add_parser("tui", help="start the workspace TUI (default)")
    commands.add_parser("setup-browser", help="install the managed Playwright CLI and Chromium")
    browser = commands.add_parser("browser", help="control the shared browser")
    actions = browser.add_subparsers(dest="action", required=True)
    opened = actions.add_parser("open", help="open an address or show the existing browser")
    opened.add_argument("url", nargs="?", help="HTTP or HTTPS page URL")
    inspected = actions.add_parser("inspect", help="read visible text and links from a page")
    inspected.add_argument("--url", help="open an address first")
    inspected.add_argument("--selector", help="locator for the visible content")
    actions.add_parser("status", help="show whether the shared browser is running")
    actions.add_parser("close", help="close the shared browser and keep its profile")
    collect = commands.add_parser("collect", help="import one problem from a page in the shared browser")
    collect.add_argument("contest", help="existing contest name")
    collect.add_argument("problem", help="problem name in the contest tree")
    collect.add_argument("--url", help="open this page first; otherwise use the current browser page")
    collect.add_argument("--description", help="CSS selector for the visible problem description")
    collect.add_argument("--download", action="append", default=[],
                         help="CSS selector for attachment download controls (repeatable)")
    collect.add_argument("--file", action="append", type=Path, default=[],
                         help="include an original file already saved locally (repeatable)")
    return root


def main() -> int:
    args = parser().parse_args()
    if not sys.platform.startswith("linux"):
        print("Run workspace.py with Python inside WSL Ubuntu.", file=sys.stderr)
        return 1

    from ctf_workspace.browser import Browser
    from ctf_workspace.store import Workspace, WorkspaceError

    root = args.root.expanduser().resolve()
    state = args.state_dir.expanduser().resolve()
    command = [
        sys.executable, str(Path(__file__).resolve()), "--root", str(root), "--state-dir", str(state),
    ]
    if args.playwright:
        executable = os.path.expanduser(args.playwright)
        if "/" in executable:
            executable = str(Path(executable).resolve())
        command.extend(["--playwright", executable])
    else:
        executable = None
    workspace = Workspace(root, state, shlex.join(command))
    browser = Browser(state, executable)
    try:
        if args.command == "setup-browser":
            browser.setup()
            print("Playwright CLI and Chromium are ready.")
        elif args.command == "browser":
            if args.action == "open":
                browser.open(args.url)
                print("Browser ready.")
            elif args.action == "close":
                browser.close()
                print("Browser closed. Profile retained.")
            elif args.action == "inspect":
                import json
                print(json.dumps(browser.inspect(args.url, args.selector), ensure_ascii=False, indent=2))
            else:
                print("Browser running." if browser.status() else "Browser closed.")
        elif args.command == "collect":
            session, files = browser.collect(
                workspace, workspace.contest(args.contest), args.problem,
                url=args.url, description_selector=args.description,
                download_selectors=args.download, files=args.file,
            )
            print(f"Problem: {session.directory}")
            for name in files:
                print(f"Attachment: {session.directory / 'attachments' / name}")
        else:
            import curses
            from ctf_workspace.tui import Tui
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise WorkspaceError("Start the TUI in an interactive WSL terminal.")
            locale.setlocale(locale.LC_ALL, "")
            curses.wrapper(lambda screen: Tui(screen, workspace, browser, args.codex).run())
    except KeyboardInterrupt:
        return 130
    except (OSError, WorkspaceError, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
