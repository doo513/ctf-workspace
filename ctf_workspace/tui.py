from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import curses
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
from queue import Empty, Queue
import re
import stat
from time import monotonic
import unicodedata
from typing import Callable
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from .browser import Browser, web_url
from .codex import AppServer, COLLECT_PROBLEM, Codex, INSPECT_PAGE, PROBLEM_STATUS
from .store import Session, Workspace, WorkspaceError


def char_width(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1


def plain(text: str) -> str:
    return "".join(char if char.isprintable() else " " for char in text)


def clip(text: str, width: int) -> str:
    result = []
    for char in plain(text):
        width -= char_width(char)
        if width < 0:
            break
        result.append(char)
    return "".join(result)


def input_view(text: str, position: int, width: int) -> tuple[str, int]:
    start = position
    column = 0
    while start > 0:
        size = char_width(text[start - 1])
        if column + size >= width:
            break
        start -= 1
        column += size
    return text[start:], column


def wrap(text: str, width: int) -> list[str]:
    lines = []
    for line in text.expandtabs(4).split("\n"):
        line = plain(line)
        if not line:
            lines.append("")
        while line:
            part = clip(line, width) or line[0]
            if len(part) < len(line):
                split = part.rfind(" ")
                if split > len(part) // 2:
                    part = part[:split]
            lines.append(part)
            line = line[len(part):].lstrip(" ")
    return lines


@dataclass(frozen=True)
class Row:
    label: str
    kind: str
    path: Path
    contest: Path
    session: Session | None = None

    @property
    def key(self) -> tuple[str, Path]:
        return self.kind, self.path


@dataclass
class Editor:
    label: str
    callback: Callable[[str], None]
    cancel: Callable[[], None] | None = None
    text: str = ""
    cursor: int = 0
    chat: Session | None = None
    site: Session | None = None


@dataclass
class Entry:
    label: str
    text: str


@dataclass
class Room:
    thread_id: str | None = None
    turn_id: str | None = None
    model: str | None = None
    effort: str | None = None
    last_status: str | None = None
    pending: bool = False
    finished: set[str] = field(default_factory=set)
    entries: list[Entry] = field(default_factory=list)
    by_item: dict[str, Entry] = field(default_factory=dict)
    prompt_in_flight: str | None = None
    draft: str = ""
    site_url: str = ""
    usage: dict = field(default_factory=dict)
    files: dict[Path, tuple[int, int]] | None = None
    changes: dict[Path, str] = field(default_factory=dict)
    lines: tuple[int, list[tuple[str, str]]] | None = None

    def put(self, label: str, text: str, key: str | None = None, delta: bool = False) -> None:
        if key is not None and key in self.by_item:
            entry = self.by_item[key]
            entry.text = entry.text + text if delta else text
        else:
            entry = Entry(label, text)
            self.entries.append(entry)
            if key is not None:
                self.by_item[key] = entry
        self.lines = None

    def rendered(self, width: int) -> list[tuple[str, str]]:
        if self.lines is None or self.lines[0] != width:
            lines = []
            for entry in self.entries:
                lines.append((entry.label, entry.label))
                lines.extend(("body", line) for line in wrap(entry.text, width))
                lines.append(("body", ""))
            self.lines = (width, lines)
        return self.lines[1]


class Tui:
    def __init__(self, screen, workspace: Workspace, browser: Browser, executable: str | None):
        self.screen = screen
        self.workspace = workspace
        self.browser = browser
        self.events: Queue = Queue()
        self.codex = Codex(workspace, executable, self.events)
        self.codex_jobs = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ctf-codex")
        self.browser_jobs = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ctf-browser")
        self.file_jobs = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ctf-files")
        self.scanning_files = False
        self.next_scan = 0.0
        self.browser_busy = False
        self.browser_open = False
        self.contests_open: set[Path] = set()
        self.files_open: set[Session] = set()
        self.folders_open: set[Path] = set()
        self.rows: list[Row] = []
        self.index = 0
        self.left_top = 0
        self.rooms: dict[Session, Room] = {}
        self.threads: dict[str, Session] = {}
        self.summary_pending: set[Path] = set()
        self.active: Session | None = None
        self.preview: tuple[str, str] | None = None
        self.file_preview: tuple[Row, str] | None = None
        self.scroll = 0
        self.file_scroll = 0
        self.editor: Editor | None = None
        self.settings = workspace.model_settings()
        self.login: tuple[str, str] | None = None
        self.account_limits: dict = {}
        self.requests: list[tuple[AppServer, dict]] = []
        self.message = ""
        self.running = True
        self.accent = curses.A_BOLD
        self.green = curses.A_BOLD
        self.alert = curses.A_BOLD

    def _settings_for(self, session: Session) -> dict:
        selected = self.workspace.session_settings(session)
        return selected if selected is not None else self.settings.copy()

    def run(self) -> None:
        self.screen.keypad(True)
        self.screen.timeout(100)
        if curses.has_colors():
            try:
                curses.start_color()
                curses.use_default_colors()
                for number, color in enumerate((curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_YELLOW), 1):
                    curses.init_pair(number, color, -1)
                self.accent = curses.color_pair(1) | curses.A_BOLD
                self.green = curses.color_pair(2) | curses.A_BOLD
                self.alert = curses.color_pair(3) | curses.A_BOLD
            except curses.error:
                pass
        try:
            contests = self.workspace.contests()
            if contests:
                self.contests_open.add(contests[0])
                self._rebuild()
                self._activate(Session(contests[0]))
            else:
                self._rebuild()
            while self.running:
                self._drain()
                self._flush_summaries()
                self._scan_files()
                self._draw()
                try:
                    key = self.screen.get_wch()
                except curses.error:
                    continue
                try:
                    self._key(key)
                except (OSError, WorkspaceError) as error:
                    self.message = str(error)
        finally:
            self.codex_jobs.shutdown(wait=False, cancel_futures=True)
            self.browser_jobs.shutdown(wait=False, cancel_futures=True)
            self.file_jobs.shutdown(wait=False)
            self.codex.close()

    def _submit(self, executor, work, done) -> None:
        future = executor.submit(work)
        future.add_done_callback(lambda result: self.events.put(("job", result, done)))

    def _rebuild(self, preferred: tuple[str, Path] | None = None) -> None:
        if preferred is None and self.rows:
            preferred = self.rows[self.index].key
        rows = []
        for contest in self.workspace.contests():
            opened = contest in self.contests_open
            rows.append(Row(f"{'▾' if opened else '▸'} {contest.name}", "contest", contest, contest))
            if not opened:
                continue
            for session in [Session(contest), *self.workspace.problems(contest)]:
                label = session.problem or "Main Session"
                rows.append(Row(f"  {'▾' if session in self.files_open else '·'} {label}",
                                "session", session.directory, contest, session))
                if session in self.files_open:
                    self._file_rows(rows, session, session.directory, 4)
        self.rows = rows
        self.index = next(
            (index for index, row in enumerate(rows) if row.key == preferred),
            min(self.index, max(0, len(rows) - 1)),
        )

    def _file_rows(self, rows: list[Row], session: Session, folder: Path, padding: int) -> None:
        if not folder.is_dir() or folder.is_symlink():
            return
        for child in sorted(folder.iterdir(), key=lambda item: (not item.is_dir(), item.name.casefold())):
            if child.name.startswith(".") or child.is_symlink():
                continue
            indent = " " * padding
            changed = self._room(session).changes.get(child.relative_to(session.directory))
            if child.is_dir():
                opened = child in self.folders_open
                rows.append(Row(f"{indent}{'▾' if opened else '▸'} {child.name}/",
                                "folder", child, session.contest, session))
                if opened:
                    self._file_rows(rows, session, child, padding + 2)
            elif child.is_file():
                label = f"{changed} {child.name}" if changed else child.name
                rows.append(Row(indent + label, "file", child, session.contest, session))

    def _room(self, session: Session) -> Room:
        return self.rooms.setdefault(session, Room())

    def _row(self) -> Row | None:
        return self.rows[self.index] if self.rows else None

    def _activate(self, session: Session, reload: bool = False, *, load: bool = True) -> None:
        if self.editor:
            editing = self.editor.chat or self.editor.site
            if editing is not None and editing != session:
                self._remember_editor(self.editor)
                self.editor = None
        self.active = session
        self.preview = None
        self.file_preview = None
        self.scroll = 0
        self.next_scan = 0.0
        self.contests_open.add(session.contest)
        self._rebuild(("session", session.directory))
        room = self._room(session)
        if not load:
            return
        if room.pending or room.turn_id:
            return
        has_thread = bool(self.workspace.read_session(session).get("session_id"))
        if not has_thread:
            self.message = "Tab to send the first instruction."
            return
        if room.thread_id is not None and not reload and self.codex.server and self.codex.server.alive:
            return
        room.pending = True
        self.message = "Resuming Codex session…"

        def done(future):
            room.pending = False
            if future.result():
                self.message = f"Resumed {session.label}"

        self._submit(self.codex_jobs, lambda: self.codex.resume(session, reload), done)

    def _send(self, text: str, session: Session | None = None) -> bool:
        session = session or self.active
        if session is None or not text.strip():
            return False
        room = self._room(session)
        if room.pending:
            self.message = "Codex is still accepting the previous message."
            return False
        steering = bool(room.turn_id)
        if steering and not room.thread_id:
            self.message = "The Codex session is still opening."
            return False
        room.pending = True
        room.prompt_in_flight = text
        room.put("You", text)
        if self.active == session:
            self.scroll = 0
        self.message = "Adding to the active turn…" if steering else "Sending instruction…"

        def done(future):
            room.pending = False
            room.prompt_in_flight = None
            try:
                future.result()
            except Exception:
                room.draft = text
                raise

        if steering:
            thread_id, turn_id = room.thread_id, room.turn_id
            self._submit(self.codex_jobs, lambda: self.codex.steer(thread_id, turn_id, text), done)
        else:
            settings = self._settings_for(session)
            self._submit(self.codex_jobs, lambda: self.codex.send(session, text, settings), done)
        return True

    def _scan_files(self) -> None:
        if self.active is None or self.scanning_files or monotonic() < self.next_scan:
            return
        session = self.active
        self.scanning_files = True

        def done(future):
            self.scanning_files = False
            self.next_scan = monotonic() + 1.0
            files = future.result()
            room = self._room(session)
            previous = room.files
            room.files = files
            if previous is None or files == previous:
                return
            for path in previous.keys() - files.keys():
                room.changes[path] = "−"
            for path, metadata in files.items():
                if path not in previous:
                    room.changes[path] = "+"
                elif previous[path] != metadata:
                    room.changes[path] = room.changes.get(path) or "~"
            if session in self.files_open:
                self._rebuild()
            if self.file_preview:
                row, _ = self.file_preview
                if row.session == session:
                    path = row.path.relative_to(session.directory)
                    if previous.get(path) != files.get(path):
                        if path in files:
                            self._show_file(row, reset_scroll=False)
                        else:
                            self.file_preview = (row, "This file was removed.")

        self._submit(self.file_jobs, lambda: self.workspace.session_files(session), done)

    def _browser_job(self, work, done) -> None:
        if self.browser_busy:
            self.message = "A browser command is still running."
            return
        self.browser_busy = True
        self.message = "Working with the browser…"

        def finish(future):
            self.browser_busy = False
            done(future.result())

        self._submit(self.browser_jobs, work, finish)

    def _open_browser(self, text: str) -> None:
        def done(_):
            self.browser_open = True
            self.message = "Sign in directly in the browser window, then press U for the problem URL."
        self._browser_job(lambda: self.browser.open(text.strip() or None), done)

    def _focus_site_url(self, session: Session) -> None:
        if self.editor:
            self._remember_editor(self.editor)
        self._close_preview()
        self._prompt(
            "Site URL", lambda value: self._open_site_url(session, value),
            text=self._room(session).site_url, site=session,
        )
        self.message = "Enter opens URL · Ctrl+U clears · Tab returns to chat"

    def _open_site_url(self, session: Session, value: str) -> None:
        address = value.strip()
        self._room(session).site_url = address
        self._focus_site_url(session)
        if address:
            address = web_url(address)

        def open_page():
            if address:
                return self.browser.access(address, show_browser=True)
            self.browser.open()
            return None

        def opened(page):
            self.browser_open = True
            if self.active != session:
                return
            focused = self.editor is not None and self.editor.site == session
            retry = "Enter retries this URL" if focused else "B, then Enter retries"
            if page is None:
                self.message = "Browser window open."
            elif page["access"] == "login_required":
                self.message = f"Sign in in Chromium · {retry}"
            elif page["access"] == "access_denied":
                self.message = "The site denied access. See the browser for details."
            else:
                status = page.get("httpStatus")
                if page["access"] == "ready" and not (isinstance(status, int) and status >= 400):
                    self.message = "Page opened · Tab for Codex chat"
                else:
                    self.message = f"Page unavailable · {retry}"

        self._browser_job(open_page, opened)

    def _imported(self, result: tuple[Session, list[str]], *, focus: bool = True) -> None:
        session, files = result
        self.browser_open = True
        self.files_open.add(session)
        self.folders_open.add(session.directory / "workspace")
        if focus:
            self._activate(session)
        else:
            self.contests_open.add(session.contest)
            self._rebuild()
        room = self._room(session)
        room.files = self.workspace.session_files(session)
        room.put("Workspace", f"Imported the problem with {len(files)} attachment(s).")
        self._room(Session(session.contest)).put(
            "Collection", f"{session.problem}: challenge.md and {len(files)} attachment(s) saved."
        )
        self._schedule_summary(session.contest)
        if focus:
            self.message = f"Materials ready in {session.label}."
            self._compose()

    def _problem_status(self, contest: Path) -> dict:
        problems = []
        for session in self.workspace.problems(contest):
            room = self._room(session)
            record = self.workspace.read_session(session)
            state = "working" if room.pending or room.turn_id else (
                room.last_status or ("ready" if record.get("session_id") else "collected")
            )
            messages = [entry.text for entry in room.entries if entry.label == "Codex" and entry.text]
            solution = session.directory / "solution.md"
            notes = ""
            if solution.is_file() and not solution.is_symlink():
                try:
                    notes = solution.read_text(encoding="utf-8", errors="replace")[:1600]
                except OSError:
                    notes = ""
            files = self.workspace.session_files(session)
            problems.append({
                "name": session.problem,
                "state": state,
                "session_id": record.get("session_id"),
                "latest_message": messages[-1][-1000:] if messages else "",
                "solution": notes,
                "workspace_files": [
                    str(path) for path in files if path.parts and path.parts[0] == "workspace"
                ][:30],
            })
        return {"contest": contest.name, "problems": problems}

    def _schedule_summary(self, contest: Path) -> None:
        self.summary_pending.add(contest)

    def _flush_summaries(self) -> None:
        for contest in tuple(self.summary_pending):
            self.summary_pending.remove(contest)
            try:
                status = self._problem_status(contest)
                self.workspace.record_progress(contest, status["problems"])
            except (OSError, WorkspaceError, ValueError) as error:
                self.message = f"Progress summary unavailable: {error}"

    def _problem_url(self, contest: Path | None) -> None:
        def inspect(address: str):
            if self.browser_busy:
                self.message = "A browser command is still running."
                return
            if address.strip():
                view = ("Review problem", "Reading the problem page…")
                self.preview = view
                self.scroll = 0

                def ready(page: dict):
                    self.browser_open = True
                    if self.preview is view:
                        preview_page(page)
                self._browser_job(lambda: self.browser.access(address), ready)

        def preview_page(page: dict):
            self.browser_open = True
            address = page.get("url")
            requested = page.get("requestedUrl")
            if not isinstance(address, str):
                raise WorkspaceError("The browser did not return the problem page URL.")
            if not isinstance(requested, str):
                requested = address
            state = page.get("access")
            if state != "ready":
                explanations = {
                    "login_required": "Login required. Sign in in the open browser, then press Enter to retry.",
                    "access_denied": "Access to this page was denied. Check participation or permissions.",
                    "unavailable": "The page content is unavailable. Wait for it to load, then retry.",
                }
                detail = explanations.get(state, "The page could not be checked.")
                self.preview = ("Problem page access", f"{detail}\n\nRequested: {requested}\nCurrent: {address}")
                self.scroll = 0
                self.message = detail
                self._prompt("Enter retries this URL · Esc cancels",
                             lambda _: inspect(requested), self._close_preview)
                return
            title = page.get("heading") or page.get("title") or ""
            slug = unquote(urlsplit(address).path.rstrip("/").rsplit("/", 1)[-1])
            label = str(title).split(" | ", 1)[0] or slug or "Problem"
            if slug.isascii() and slug.isdecimal() and slug != label:
                label += f" ({slug})"
            suggestion = re.sub(r'[\x00-\x1f\x7f/\\]', " ", label).strip(" .")
            suggestion = suggestion.encode("utf-8")[:160].decode("utf-8", errors="ignore") or "Problem"
            self.preview = (str(title) or "Review problem", f"{address}\n\n{page.get('text', '')}")
            self.scroll = 0

            def confirm(target: Path | None, contest_name: str = ""):
                def import_problem(name: str):
                    if not name.strip():
                        return
                    folder = target if target is not None else self.workspace.create_contest(contest_name)
                    self._queue_main_import(folder, name, address)

                self._prompt("Problem name · Enter asks the main session to collect", import_problem,
                             self._close_preview, text=suggestion)

            if contest is None:
                hostname = urlsplit(address).hostname or "Contest"
                self._prompt("Contest name for this page", lambda name: confirm(None, name), self._close_preview,
                             text=hostname.removeprefix("www."))
            else:
                confirm(contest)

        self._prompt("Problem URL", inspect)

    def _queue_main_import(
        self, contest: Path, name: str, url: str | None = None,
        description: str | None = None, download: str | None = None,
    ) -> None:
        main = Session(contest)
        request = {"name": name}
        if url:
            request["url"] = url
        if description:
            request["description"] = description
        if download:
            request["downloads"] = [download]
        prompt = (
            "접근이 확인된 문제 페이지를 메인 세션에서 수집해줘. "
            "workspace_collect_problem 도구에 다음 값을 전달해 설명과 원본 첨부를 저장해줘. "
            "수집 결과와 자료를 저장한 경로를 알려줘.\n\n"
            + json.dumps(request, ensure_ascii=False)
        )
        self._activate(main, load=False)
        if not self._send(prompt, main):
            self._room(main).draft = prompt
        self._compose()

    def _collect(self, contest: Path) -> None:
        def name_chosen(name: str):
            if not name.strip():
                return

            def description_chosen(selector: str):
                def download_chosen(download: str):
                    self._queue_main_import(
                        contest, name, description=selector.strip() or None,
                        download=download.strip() or None,
                    )

                self._prompt("Attachment CSS selector (blank: standard download links)", download_chosen)

            self._prompt("Description CSS selector (blank: main content)", description_chosen)

        self._prompt("Import the open page as problem", name_chosen)

    def _account(self) -> None:
        def open_pending(text: str):
            if self.login is None:
                return
            login_id, url = self.login
            if text.strip().lower() == "x":
                def cancelled(future):
                    future.result()
                    self.login = None
                    self.preview = None
                    self.message = "Codex sign-in cancelled."
                self._submit(self.codex_jobs, lambda: self.codex.cancel_login(login_id), cancelled)
            else:
                self._open_account_window(url, reopen=True)

        if self.login is not None:
            self.preview = ("Codex account", "Finish signing in in the Codex browser window.")
            self.scroll = 0
            self._prompt("Enter shows sign-in · X cancels", open_pending, self._close_preview)
            return
        view = ("Codex account", "Reading the account status…")
        self.preview = view
        self.scroll = 0

        def account_loaded(future):
            result = future.result()
            if self.preview is not view:
                return
            account = result.get("account")
            if isinstance(account, dict):
                parts = [str(account.get("email") or account.get("type") or "Codex account")]
                if account.get("planType"):
                    parts.append(str(account["planType"]))
                detail = "Signed in · " + " · ".join(parts)
            else:
                detail = "Codex is signed out."
            self.preview = ("Codex account", detail + "\n\nSign in through the official Codex browser window.")
            self.scroll = 0
            label = "Enter opens Codex sign-in" if account is None else "Enter opens sign-in for another account"
            self._prompt(label, self._start_codex_login, self._close_preview)
            self.message = ""

        self.message = "Reading Codex account…"
        self._submit(self.codex_jobs, self.codex.account, account_loaded)

    def _start_codex_login(self, _: str) -> None:
        view = ("Codex account", "Preparing the browser sign-in…")
        self.preview = view

        def started(future):
            result = future.result()
            login_id, url = result.get("loginId"), result.get("authUrl")
            if not isinstance(login_id, str) or not isinstance(url, str):
                raise WorkspaceError("Codex did not return a browser sign-in URL.")
            self.login = (login_id, url)
            if self.preview is not view:
                return
            self.preview = ("Codex account", "Complete sign-in in the Codex browser window. Press C to reopen it.")
            self.scroll = 0
            self._open_account_window(url)

        self.message = "Starting Codex sign-in…"
        self._submit(self.codex_jobs, self.codex.start_login, started)

    def _open_account_window(self, url: str, *, reopen: bool = False) -> None:
        def opened(_):
            self.message = "Finish signing in in the Codex browser window."

        self._browser_job(lambda: self.browser.open_account_login(url, reopen=reopen), opened)

    def _model_menu(self) -> None:
        if self.active is not None:
            self.preview = ("Execution settings",
                            f"1. {self.active.label}\n2. Defaults for future problem sessions")
            self.scroll = 0

            def target_chosen(value: str):
                if value.strip() in {"", "1"}:
                    self._edit_model(self.active)
                elif value.strip() == "2":
                    self._edit_model(None)
                else:
                    self.message = "Choose 1 or 2."
                    self._prompt("Settings target · 1 current · 2 defaults",
                                 target_chosen, self._close_preview)

            self._prompt("Settings target · 1 current · 2 defaults",
                         target_chosen, self._close_preview)
            return
        self._edit_model(None)

    def _edit_model(self, target: Session | None) -> None:
        view = ("Model and reasoning", "Loading available Codex models…")
        self.preview = view
        self.scroll = 0
        current_settings = self._settings_for(target) if target else self.settings

        def saved(model: str | None, effort: str | None, cyber: str | None, fast: bool | None):
            if target is None:
                self.workspace.save_model_settings(model, effort, cyber, fast)
                self.settings = self.workspace.model_settings()
            else:
                self.workspace.save_session_settings(target, model, effort, cyber, fast)
            self._close_preview()
            scope = target.label if target else "New problem defaults"
            self.message = f"{scope} · {model or 'Codex default'} · {effort or 'default effort'}"

        def models_loaded(future):
            models = future.result()
            if self.preview is not view:
                return
            current = current_settings.get("model")
            labels = ["0. Use Codex defaults"]
            for index, model in enumerate(models, 1):
                name = model.get("displayName") or model["model"]
                selected = "  ✓" if model["model"] == current else ""
                labels.append(f"{index}. {name} ({model['model']}){selected}")
            self.preview = ("Model and reasoning", "\n".join(labels))
            self.scroll = 0

            def choose(value: str):
                value = value.strip()
                if value == "0":
                    saved(None, None, None, None)
                    return
                if not value.isdecimal() or len(value) > 8 or not 1 <= int(value) <= len(models):
                    self.message = "Enter a model number from the list."
                    self._prompt("Model number", choose, self._close_preview)
                    return
                model = models[int(value) - 1]
                def choose_access(effort: str | None):
                    programs = model.get("availableAccessPrograms") or {}
                    available = programs.get("cyber") or []
                    choices = [("Automatic", None)]
                    if "standard" in available:
                        choices.append(("Standard", "standard"))
                    if "daybreakBlue" in available:
                        choices.append(("Daybreak Blue", "daybreakBlue"))
                    if "daybreakRed" in available:
                        choices.append(("Daybreak Red", "daybreakRed"))
                    self.preview = ("Daybreak", "\n".join(
                        f"{index}. {label}" for index, (label, _) in enumerate(choices)
                    ))
                    self.scroll = 0

                    def access_chosen(selection: str):
                        value = selection.strip() or "0"
                        if not value.isdecimal() or not 0 <= int(value) < len(choices):
                            self.message = "Choose an available access program."
                            self._prompt("Daybreak selection", access_chosen, self._close_preview)
                            return
                        cyber = choices[int(value)][1]
                        tiers = model.get("serviceTiers") or []
                        fast_available = any(
                            isinstance(tier, dict) and tier.get("id") in {"priority", "fast"}
                            for tier in tiers
                        )
                        if not fast_available:
                            saved(model["model"], effort, cyber, False)
                            return
                        self.preview = ("Speed", "0. Standard\n1. Fast")
                        self.scroll = 0

                        def speed_chosen(answer: str):
                            selection = answer.strip() or "0"
                            if selection not in {"0", "1"}:
                                self.message = "Choose Standard or Fast."
                                self._prompt("Speed · 0 Standard · 1 Fast",
                                             speed_chosen, self._close_preview)
                                return
                            saved(model["model"], effort, cyber, selection == "1")

                        self._prompt("Speed · 0 Standard · 1 Fast",
                                     speed_chosen, self._close_preview)

                    self._prompt("Daybreak selection · Enter uses automatic",
                                 access_chosen, self._close_preview)

                options = [
                    option for option in model.get("supportedReasoningEfforts", [])
                    if isinstance(option, dict) and isinstance(option.get("reasoningEffort"), str)
                ]
                default = model.get("defaultReasoningEffort")
                if not options:
                    choose_access(default if isinstance(default, str) else None)
                    return
                labels = [
                    f"{index}. {option['reasoningEffort']}"
                    f"{' (default)' if option['reasoningEffort'] == default else ''}  "
                    f"{option.get('description', '')}"
                    for index, option in enumerate(options, 1)
                ]
                self.preview = (f"Reasoning · {model.get('displayName') or model['model']}", "\n".join(labels))
                self.scroll = 0

                def choose_effort(selection: str):
                    value = selection.strip()
                    if not value:
                        choose_access(default if isinstance(default, str) else None)
                    elif value.isdecimal() and len(value) <= 8 and 1 <= int(value) <= len(options):
                        choose_access(options[int(value) - 1]["reasoningEffort"])
                    else:
                        self.message = "Enter a reasoning level number from the list."
                        self._prompt("Reasoning level · Enter uses model default", choose_effort, self._close_preview)

                self._prompt("Reasoning level · Enter uses model default", choose_effort, self._close_preview)

            self._prompt("Model number", choose, self._close_preview)
            self.message = ""

        self.message = "Loading available Codex models…"
        self._submit(self.codex_jobs, self.codex.models, models_loaded)

    def _usage_report(self, session: Session | None, account_note: str = "") -> str:
        lines = []
        if session is not None:
            lines.append(session.label)
            usage = self._room(session).usage
            for name, label in (("total", "Session total"), ("last", "Last request")):
                if not isinstance(values := usage.get(name), dict):
                    continue
                lines.append(f"\n{label}")
                for key, title in (
                    ("totalTokens", "Tokens"), ("inputTokens", "Input"),
                    ("cachedInputTokens", "Cached input"), ("outputTokens", "Output"),
                    ("reasoningOutputTokens", "Reasoning output"),
                ):
                    if isinstance(value := values.get(key), int):
                        lines.append(f"  {title}  {value:,}")
            if not usage:
                lines.append("Codex has not reported token usage for this session.")
            if isinstance(window := usage.get("modelContextWindow"), int):
                lines.append(f"\nModel context window  {window:,}")
        lines.append("\nCodex account limits")
        limits = self.account_limits.get("rateLimitsByLimitId")
        if not isinstance(limits, dict) or not limits:
            limit = self.account_limits.get("rateLimits")
            limits = {"codex": limit} if isinstance(limit, dict) else {}
        for name, limit in limits.items():
            if not isinstance(limit, dict):
                continue
            windows = []
            for key in ("primary", "secondary"):
                window = limit.get(key)
                if not isinstance(window, dict) or not isinstance(percent := window.get("usedPercent"), (int, float)):
                    continue
                description = f"  {percent:g}% used"
                if isinstance(minutes := window.get("windowDurationMins"), int):
                    description += f" over {minutes:,} min"
                if isinstance(reset := window.get("resetsAt"), int):
                    time = datetime.fromtimestamp(reset, ZoneInfo("Asia/Seoul"))
                    description += f" · resets {time:%m-%d %H:%M} KST"
                windows.append(description)
            if windows:
                lines.extend([str(limit.get("limitName") or name), *windows])
        if account_note:
            lines.append(account_note)
        elif not limits:
            lines.append("No account limits reported.")
        return "\n".join(lines)

    def _tokens(self) -> None:
        session = self.active
        view = ("Tokens and account limits", self._usage_report(session, "Refreshing account limits…"))
        self.preview = view
        self.scroll = 0

        def loaded(future):
            note = ""
            try:
                self.account_limits = future.result()
            except WorkspaceError:
                note = "Account limits unavailable. Press C to check the Codex sign-in status."
            if self.preview is view:
                self.preview = (view[0], self._usage_report(session, note))

        self._submit(self.codex_jobs, self.codex.rate_limits, loaded)

    def _close_preview(self) -> None:
        self.preview = None
        self.scroll = 0

    def _drain(self) -> None:
        while True:
            try:
                event = self.events.get_nowait()
            except Empty:
                return
            category, *values = event
            try:
                if category == "job":
                    future, done = values
                    done(future)
                elif category == "disconnect":
                    server, reason = values
                    if server is self.codex.server:
                        self.message = reason
                        self.login = None
                        self.requests = [(peer, msg) for peer, msg in self.requests if peer is not server]
                        for room in self.rooms.values():
                            room.turn_id = None
                elif category == "thread":
                    server, session, thread, model, effort = values
                    if server is self.codex.server:
                        self._load_thread(session, thread)
                        room = self._room(session)
                        room.model, room.effort = model, effort
                        room.usage = self.workspace.read_usage(room.thread_id) or room.usage
                elif category == "sent":
                    server, session, turn, _ = values
                    room = self._room(session)
                    if server is self.codex.server and turn["id"] not in room.finished:
                        room.turn_id = turn["id"]
                        self.message = "Codex is working…"
                elif category == "rpc":
                    server, message = values
                    if server is self.codex.server:
                        self._rpc(server, message)
            except Exception as error:
                self.message = str(error)

    def _load_thread(self, session: Session, thread: dict) -> None:
        room = self._room(session)
        room.thread_id = thread["id"]
        self.threads[room.thread_id] = session
        turns = thread.get("turns")
        if not isinstance(turns, list) or not turns:
            return
        room.entries.clear()
        room.by_item.clear()
        room.finished.clear()
        room.lines = None
        room.turn_id = None
        for turn in turns:
            if not isinstance(turn, dict):
                continue
            for item in turn.get("items", []):
                self._item(room, item, historical=True)
            turn_id = turn.get("id")
            if turn_id:
                if turn.get("status") == "inProgress":
                    room.turn_id = turn_id
                else:
                    room.finished.add(turn_id)
                    room.last_status = str(turn.get("status") or "completed")
        if room.prompt_in_flight:
            room.put("You", room.prompt_in_flight)

    def _item(self, room: Room, item: dict, *, historical: bool = False, running: bool = False) -> None:
        if not isinstance(item, dict):
            return
        kind, item_id = item.get("type"), item.get("id")
        if kind == "userMessage" and historical:
            text = "\n".join(part.get("text", "") for part in item.get("content", [])
                             if isinstance(part, dict) and part.get("type") == "text")
            if text:
                room.put("You", text, item_id)
        elif kind in {"agentMessage", "plan"} and isinstance(item.get("text"), str):
            if item["text"]:
                room.put("Codex" if kind == "agentMessage" else "Plan", item["text"], item_id)
        elif not historical and kind == "commandExecution":
            output = item.get("aggregatedOutput") or ""
            command = item.get("command") or "Command"
            status = item.get("status") or ("in progress" if running else "complete")
            details = f"{command}\n{status}"
            if output:
                details += "\n" + output[-4000:]
            room.put("Command", details, item_id)
        elif not historical and kind == "fileChange":
            paths = [str(change.get("path", "")) for change in item.get("changes", []) if isinstance(change, dict)]
            room.put("Files", "\n".join(paths) or "Workspace files changed.", item_id)

    def _rpc(self, server: AppServer, message: dict) -> None:
        method = message["method"]
        p = message.get("params") or {}
        if "id" in message:
            if method == "item/tool/call":
                self._browser_tool(server, message)
            elif method in {
                "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                "item/permissions/requestApproval", "item/tool/requestUserInput",
            }:
                self.requests.append((server, message))
                self.message = "Codex needs input. Press A to review."
            else:
                server.reject(message["id"], f"CTF Workspace does not handle {method}.")
            return
        if method == "serverRequest/resolved":
            self.requests = [(peer, req) for peer, req in self.requests
                             if peer is not server or req["id"] != p.get("requestId")]
            return
        if method == "account/login/completed" and self.login is not None and p.get("loginId") == self.login[0]:
            self.login = None
            self.message = "Codex signed in." if p.get("success") else str(p.get("error") or "Codex sign-in ended.")
            if self.preview and self.preview[0] == "Codex account":
                self.preview = ("Codex account", self.message)
                self.editor = None
            return
        if method == "account/rateLimits/updated":
            self.account_limits["rateLimits"] = p.get("rateLimits")
            return
        session = self.threads.get(p.get("threadId"))
        if session is None:
            return
        room = self._room(session)
        if method == "item/agentMessage/delta":
            room.put("Codex", p.get("delta", ""), p.get("itemId"), delta=True)
        elif method in {"item/started", "item/completed"}:
            self._item(room, p.get("item", {}), running=method == "item/started")
        elif method == "turn/started":
            room.turn_id = p.get("turn", {}).get("id")
            if session.problem is not None:
                self._schedule_summary(session.contest)
        elif method == "thread/tokenUsage/updated":
            usage = p.get("tokenUsage")
            if isinstance(usage, dict) and usage != room.usage and room.thread_id:
                room.usage = usage
                thread_id = room.thread_id
                self._submit(self.file_jobs, lambda: self.workspace.save_usage(thread_id, usage),
                             lambda future: future.result())
        elif method == "turn/completed":
            turn = p.get("turn", {})
            for item in turn.get("items", []):
                self._item(room, item)
            if turn_id := turn.get("id"):
                room.finished.add(turn_id)
                if room.turn_id == turn_id:
                    room.turn_id = None
            status = turn.get("status", "completed")
            room.last_status = str(status)
            error = turn.get("error")
            if isinstance(error, dict) and error.get("message"):
                room.put("Codex", error["message"])
            self.message = f"{session.label} · {status}"
            self.next_scan = 0.0
            self._rebuild()
            if session.problem is not None:
                self._schedule_summary(session.contest)
            if room.thread_id:
                thread_id = room.thread_id
                self._submit(self.codex_jobs, lambda: self.codex.sync_history(session, thread_id),
                             lambda future: future.result())

    def _browser_tool(self, server: AppServer, request: dict) -> None:
        params = request.get("params") or {}
        session = self.threads.get(params.get("threadId"))
        tool = params.get("tool")
        arguments = params.get("arguments")

        def reply(value, success: bool):
            server.respond(request["id"], {
                "success": success,
                "contentItems": [{"type": "inputText", "text": json.dumps(value, ensure_ascii=False)}],
            })

        if session is None or session.problem is not None or tool not in {
            INSPECT_PAGE, COLLECT_PROBLEM, PROBLEM_STATUS,
        }:
            reply("This browser tool is available in the contest main session.", False)
            return
        if not isinstance(arguments, dict) or any(
            key in arguments and not isinstance(arguments[key], str)
            for key in ("url", "selector", "name", "description")
        ):
            reply("Invalid browser tool arguments.", False)
            return
        downloads = arguments.get("downloads", [])
        if not isinstance(downloads, list) or any(not isinstance(value, str) for value in downloads):
            reply("Attachment locators must be strings.", False)
            return
        if tool == PROBLEM_STATUS:
            try:
                reply(self._problem_status(session.contest), True)
            except (OSError, WorkspaceError, ValueError) as error:
                reply(str(error), False)
            return
        if self.browser_busy:
            reply("The shared browser is busy. Wait for the current operation.", False)
            return

        def work():
            if tool == INSPECT_PAGE:
                return self.browser.inspect(arguments.get("url"), arguments.get("selector"))
            imported, files = self.browser.collect(
                self.workspace, session.contest, arguments.get("name", ""),
                url=arguments.get("url"), description_selector=arguments.get("description"),
                download_selectors=downloads,
            )
            return imported, files

        def done(future):
            self.browser_busy = False
            try:
                value = future.result()
            except (OSError, WorkspaceError, ValueError) as error:
                self.message = str(error)
                if server.alive:
                    reply(str(error), False)
                return
            self.browser_open = True
            if tool == COLLECT_PROBLEM:
                imported, files = value
                try:
                    self._imported((imported, files), focus=False)
                except (OSError, WorkspaceError, ValueError) as error:
                    if server.alive:
                        reply(str(error), False)
                    return
                self.message = f"Problem materials saved: {imported.problem}"
                if server.alive:
                    reply({
                        "problem": str(imported.directory),
                        "attachments": files,
                        "problem_session": "ready",
                    }, True)
                self._rebuild()
            else:
                self.message = "Browser page read."
                if server.alive:
                    reply(value, True)

        self.browser_busy = True
        self.message = "Working with the browser…"
        self._submit(self.browser_jobs, work, done)

    def _review(self) -> None:
        if not self.requests:
            self.message = "No Codex requests are waiting."
            return
        server, request = self.requests.pop(0)
        params = request.get("params", {})
        method = request["method"]
        request_id = request["id"]
        if method == "item/tool/requestUserInput":
            questions = params.get("questions") or []
            answers: dict = {}

            def next_question(index: int):
                if index == len(questions):
                    server.respond(request_id, {"answers": answers})
                    self.message = "Sent answers to Codex."
                    return
                question = questions[index]
                options = question.get("options") or []
                self.preview = (question.get("header", "Codex question"),
                                question.get("question", "") + "\n\n" + "\n".join(
                                    f"{i}. {option.get('label', '')}  {option.get('description', '')}"
                                    for i, option in enumerate(options, 1)))
                self.scroll = 0

                def reply(value: str):
                    value = value.strip()
                    if options and value.isdecimal() and 1 <= int(value) <= len(options):
                        value = options[int(value) - 1]["label"]
                    answers[question["id"]] = {"answers": [value] if value else []}
                    next_question(index + 1)

                self._prompt("Enter an answer or option number", reply,
                             lambda: server.respond(request_id, {"answers": answers}))

            next_question(0)
        else:
            relevant = {key: params[key] for key in (
                "command", "cwd", "reason", "networkApprovalContext", "grantRoot", "permissions"
            ) if key in params}
            self.preview = ("Codex approval", json.dumps(relevant, indent=2, ensure_ascii=False))
            self.scroll = 0

            def decide(text: str):
                approved = text.strip().lower() in {"y", "yes"}
                if method == "item/permissions/requestApproval":
                    response = {"permissions": params.get("permissions", {}) if approved else {}, "scope": "turn"}
                else:
                    response = {"decision": "accept" if approved else "decline"}
                server.respond(request_id, response)
                self.message = "Approved." if approved else "Declined."
                self.preview = None

            self._prompt("Approve this request? [y/N]", decide, lambda: decide(""))

    def _prompt(
        self, label: str, callback, cancel=None, *, text: str = "",
        chat: Session | None = None, site: Session | None = None,
    ) -> None:
        self.editor = Editor(label, callback, cancel, text, len(text), chat=chat, site=site)

    def _remember_editor(self, editor: Editor) -> None:
        if editor.chat is not None:
            self._room(editor.chat).draft = editor.text
        elif editor.site is not None:
            self._room(editor.site).site_url = editor.text

    def _compose(self) -> None:
        if self.active is None:
            self.message = "Open a main or problem session first."
            return
        session = self.active
        room = self._room(session)
        self._close_preview()

        def send(text: str):
            room.draft = text
            if self.active != session:
                return
            if self._send(text):
                room.draft = ""
            self._compose()

        self._prompt("Message · Enter send · Ctrl+N newline · Esc tree", send, text=room.draft, chat=session)

    def _edit_key(self, key) -> None:
        edit = self.editor
        if key in ("\n", "\r", curses.KEY_ENTER):
            self.editor = None
            edit.callback(edit.text)
        elif key == "\x1b" or (key == "\t" and (edit.chat is not None or edit.site is not None)):
            self.editor = None
            self._remember_editor(edit)
            if edit.cancel:
                edit.cancel()
            if key == "\t" and edit.site is not None:
                self._compose()
        elif key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            if edit.cursor:
                edit.text = edit.text[:edit.cursor - 1] + edit.text[edit.cursor:]
                edit.cursor -= 1
        elif key == curses.KEY_DC:
            edit.text = edit.text[:edit.cursor] + edit.text[edit.cursor + 1:]
        elif key == curses.KEY_LEFT:
            edit.cursor = max(0, edit.cursor - 1)
        elif key == curses.KEY_RIGHT:
            edit.cursor = min(len(edit.text), edit.cursor + 1)
        elif key in (curses.KEY_HOME, "\x01"):
            edit.cursor = edit.text.rfind("\n", 0, edit.cursor) + 1
        elif key in (curses.KEY_END, "\x05"):
            end = edit.text.find("\n", edit.cursor)
            edit.cursor = len(edit.text) if end == -1 else end
        elif key in (curses.KEY_UP, curses.KEY_DOWN) and edit.chat is not None:
            lines = edit.text.split("\n")
            before = edit.text[:edit.cursor]
            row, column = before.count("\n"), len(before.rsplit("\n", 1)[-1])
            adjacent = row + (-1 if key == curses.KEY_UP else 1)
            if 0 <= adjacent < len(lines):
                edit.cursor = sum(len(line) + 1 for line in lines[:adjacent]) + min(column, len(lines[adjacent]))
        elif key == "\x15":
            edit.text = "" if edit.site is not None else edit.text[edit.cursor:]
            edit.cursor = 0
        elif isinstance(key, str) and (key.isprintable() or (key == "\x0e" and edit.chat is not None)):
            value = "\n" if key == "\x0e" else key
            edit.text = edit.text[:edit.cursor] + value + edit.text[edit.cursor:]
            edit.cursor += len(value)

    def _new(self, contest: Path | None) -> None:
        def new_contest(name: str):
            folder = self.workspace.create_contest(name)
            self._activate(Session(folder))

        def new_problem(name: str):
            if contest is None:
                raise WorkspaceError("Choose a contest first.")
            self._activate(self.workspace.create_problem(contest, name))

        def pick(answer: str):
            if answer.strip().lower() in {"", "c", "contest"}:
                self._prompt("Contest name", new_contest)
            elif answer.strip().lower() in {"p", "problem"}:
                self._prompt(f"Problem name for {contest.name}", new_problem)
            else:
                self.message = "Choose C for contest or P for problem."

        if contest is None:
            self._prompt("Contest name", new_contest)
        else:
            self._prompt("New contest [C] or problem [P]", pick)

    def _show_file(self, row: Row, *, reset_scroll: bool = True) -> None:
        if row.session is None:
            return
        if not row.path.resolve().is_relative_to(row.session.directory.resolve()):
            raise WorkspaceError("The file leaves the selected problem directory.")
        with os.fdopen(os.open(row.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise WorkspaceError("This entry is not a regular file.")
            data = file.read(24_577)
        text = f"{info.st_size:,} bytes"
        if b"\x00" not in data[:24_576]:
            try:
                text = data[:24_576].decode("utf-8")
                if len(data) > 24_576:
                    text += "\n\n[Preview ends here]"
            except UnicodeDecodeError:
                pass
        self.file_preview = (row, text)
        if reset_scroll:
            self.file_scroll = 0
            self._close_preview()

    def _focus_files(self, session: Session) -> None:
        self.contests_open.add(session.contest)
        self.files_open.add(session)
        self.folders_open.add(session.directory / "workspace")
        self._rebuild(("session", session.directory))
        offset = self.index
        if offset + 1 < len(self.rows) and self.rows[offset + 1].session == session:
            self.index += 1
        self.message = "Choose a file or folder and press Enter."

    def _toggle(self, container: set, value) -> None:
        if value in container:
            container.remove(value)
        else:
            container.add(value)
        self._rebuild()

    def _key(self, key) -> None:
        main = self.active if self.active is not None and self.active.problem is None else None
        if key == "\x0c" and main is not None and (
            self.editor is None or self.editor.chat is not None or self.editor.site is not None
        ):
            self._focus_site_url(main)
            return
        if key in (curses.KEY_PPAGE, curses.KEY_NPAGE):
            change = -12 if key == curses.KEY_PPAGE else 12
            if self.file_preview and not self.preview:
                self.file_scroll = max(0, self.file_scroll + change)
            else:
                self.scroll = max(0, self.scroll + (change if self.preview else -change))
            return
        if self.editor is not None:
            self._edit_key(key)
            return
        row = self._row()
        selected = (row.session or Session(row.contest)) if row else self.active
        contest = row.contest if row else (self.active.contest if self.active else None)
        key = key.lower() if isinstance(key, str) else key
        if key in (curses.KEY_UP, "k"):
            self.index = max(0, self.index - 1)
        elif key in (curses.KEY_DOWN, "j"):
            self.index = min(max(0, len(self.rows) - 1), self.index + 1)
        elif key in ("\n", "\r", curses.KEY_ENTER) and row:
            if row.kind == "contest":
                self._toggle(self.contests_open, row.contest)
            elif row.kind == "session":
                self._activate(row.session)
            elif row.kind == "folder":
                self._toggle(self.folders_open, row.path)
            else:
                self._show_file(row)
        elif key == "\t":
            self._compose()
        elif key in ("r", "f") and selected:
            if key == "r":
                self._activate(selected, reload=True)
            else:
                self._focus_files(self.active or selected)
        elif key == "a":
            self._review()
        elif key == "b":
            if main is not None:
                self._focus_site_url(main)
            else:
                self._prompt("Site sign-in URL · blank shows the browser", self._open_browser)
        elif key == "u":
            self._problem_url(contest)
        elif key == "c":
            self._account()
        elif key == "m":
            self._model_menu()
        elif key == "t":
            self._tokens()
        elif key == "i" and contest:
            self._collect(contest)
        elif key == "n":
            self._new(contest)
        elif key == "x" and self.active:
            room = self._room(self.active)
            if room.thread_id and room.turn_id:
                thread, turn = room.thread_id, room.turn_id
                self._submit(self.codex_jobs, lambda: self.codex.interrupt(thread, turn),
                             lambda future: future.result())
        elif key == "\x1b":
            if self.preview:
                self._close_preview()
            else:
                self.file_preview = None
                self.file_scroll = 0
        elif key == "q":
            if self.browser_busy:
                self.message = "A browser command is still running."
            elif any(room.pending or room.turn_id for room in self.rooms.values()):
                self._prompt("A Codex operation is active. Quit? [y/N]",
                             lambda answer: setattr(self, "running", answer.strip().lower() not in {"yes", "y"}))
            else:
                self.running = False

    def _write(self, row: int, col: int, text: str, width: int, attribute: int = 0) -> None:
        if width <= 0:
            return
        try:
            self.screen.addstr(row, col, clip(text, width), attribute)
        except curses.error:
            pass

    def _draw_file_preview(self, column: int, width: int, bottom: int) -> None:
        if self.file_preview is None:
            return
        row, content = self.file_preview
        self._write(2, column, row.path.name, width, self.accent)
        self._write(3, column, "PgUp/PgDn · Esc close", width, curses.A_DIM)
        lines = wrap(content, width)
        count = max(1, bottom - 3)
        self.file_scroll = min(self.file_scroll, max(0, len(lines) - count))
        for line, value in enumerate(lines[self.file_scroll:self.file_scroll + count], 4):
            self._write(line, column, value, width)

    def _draw_files(self, column: int, width: int, bottom: int) -> None:
        if self.file_preview:
            self._draw_file_preview(column, width, bottom)
            return
        if self.active is None:
            return
        room = self._room(self.active)
        self._write(2, column, "SESSION FILES", width, self.accent)
        self._write(3, column, "F Browse  ·  + new  ~ changed", width, curses.A_DIM)
        files = room.files or {}
        paths = list(reversed(room.changes))
        paths.extend(path for path in sorted(files) if path not in room.changes)
        if not paths:
            self._write(4, column, "Files appear here as Codex works.", width, curses.A_DIM)
        for line, path in enumerate(paths[:bottom - 3], 4):
            marker = room.changes.get(path, " ")
            if marker != " ":
                label = f"{marker} {path}"
                attr = self.green if marker == "+" else self.alert
            else:
                label = f"  {path}"
                attr = 0
            self._write(line, column, label, width, attr)

    def _draw_editor(self, column: int, width: int, start: int, count: int) -> tuple[int, int] | None:
        editor = self.editor
        if editor is None or editor.site is not None:
            room = self._room(self.active) if self.active else None
            label = "Message · Tab to focus" if room else "Open a session to write a message"
            self._write(start - 1, column, label, width, self.accent)
            draft = room.draft if room else ""
            self._write(start, column, "❯ " + draft.split("\n")[0], width, curses.A_DIM)
            return
        if editor.chat and self._room(editor.chat).turn_id:
            label = "Message · Enter adds to active turn · Ctrl+N newline · Esc tree"
        else:
            label = editor.label if editor.chat else editor.label + " · Esc cancel"
        self._write(start - 1, column, label, width, self.accent)
        lines = editor.text.split("\n")
        before = editor.text[:editor.cursor]
        row, position = before.count("\n"), len(before.rsplit("\n", 1)[-1])
        first_row = max(0, row - count + 1)
        cursor_column = 2
        for index in range(first_row, min(len(lines), first_row + count)):
            line = lines[index]
            if index == row:
                line, offset = input_view(line, position, width - 2)
                cursor_column += offset
            self._write(start + index - first_row, column, "❯ " + line, width)
        return start + row - first_row, column + cursor_column

    def _draw_site_url(self, session: Session, row: int, width: int) -> tuple[int, int] | None:
        label = "Site URL [B]  "
        column = 1 + len(label)
        self._write(row, 1, label, width, self.accent)
        editor = self.editor
        if editor is not None and editor.site == session:
            visible, offset = input_view(editor.text, editor.cursor, width - len(label))
            self._write(row, column, visible, width - len(label), curses.A_UNDERLINE)
            return row, column + offset
        text = self._room(session).site_url or "Paste a page address"
        self._write(row, column, text, width - len(label), curses.A_DIM)
        return None

    def _draw(self) -> None:
        screen = self.screen
        height, width = screen.getmaxyx()
        screen.erase()
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        if height < 14 or width < 54:
            self._write(0, 0, "CTF Workspace · enlarge terminal to continue", width - 1, self.accent)
            screen.refresh()
            return
        left = min(30, max(17, width // 4))
        right = left + 2
        side = width - min(35, width // 4) if width >= 106 and self.active else None
        body_width = (side - 1 if side is not None else width) - right - 1
        status_line = height - 3
        input_rows = 2 if height >= 18 else 1
        input_line = status_line - input_rows
        bottom = input_line - 2
        main = self.active if self.active is not None and self.active.problem is None else None
        if main is not None:
            bottom -= 1
        self._write(0, 1, "CTF Workspace", left, self.accent)
        connected = bool(self.codex.server and self.codex.server.alive)
        status = f"Codex {'connected' if connected else 'idle'}"
        if self.active is not None and self._room(self.active).turn_id:
            status += "  ·  Working"
        if self.browser_open:
            status += "  ·  Browser ready"
        if self.requests:
            status += f"  ·  {len(self.requests)} approval/input"
        self._write(0, right, status, width - right - 1, self.green if connected else curses.A_DIM)
        screen.hline(1, 0, curses.ACS_HLINE, width - 1)
        screen.vline(2, left, curses.ACS_VLINE, bottom - 1)
        if side is not None:
            screen.vline(2, side - 1, curses.ACS_VLINE, bottom - 1)
            self._draw_files(side, width - side - 1, bottom)
        self._write(2, 1, "CONTESTS", left - 2, curses.A_BOLD)
        left_rows = bottom - 2
        if self.index < self.left_top:
            self.left_top = self.index
        elif self.index >= self.left_top + left_rows:
            self.left_top = self.index - left_rows + 1
        if not self.rows:
            self._write(4, 1, "N  Create contest", left - 2)
        for line, row in enumerate(self.rows[self.left_top:self.left_top + left_rows], 3):
            highlighted = line - 3 + self.left_top == self.index
            attribute = curses.A_REVERSE if highlighted else (self.accent if row.kind == "contest" else 0)
            self._write(line, 1, row.label, left - 2, attribute)

        if self.preview:
            title, detail = self.preview
            self._write(2, right, title, body_width, self.accent)
            lines = wrap(detail, body_width)
            count = max(1, bottom - 3)
            self.scroll = min(self.scroll, max(0, len(lines) - count))
            for line, value in enumerate(lines[self.scroll:self.scroll + count], 4):
                self._write(line, right, value, body_width)
        elif self.file_preview and side is None:
            self._draw_file_preview(right, body_width, bottom)
        elif self.active is None:
            self._write(3, right, "B  Site sign-in in the browser", body_width)
            self._write(4, right, "U  Open and confirm a problem URL", body_width)
            self._write(5, right, "N  Create a contest", body_width)
        else:
            room = self._room(self.active)
            self._write(2, right, self.active.label, body_width, self.accent)
            self._write(3, right, str(self.active.directory), body_width, curses.A_DIM)
            settings = self._settings_for(self.active)
            selection = "Next" if settings.get("model") else "Model"
            model = settings.get("model") or room.model or "Codex default"
            effort = settings.get("effort") or room.effort
            status = f"{selection} {model}" + (f" · {effort}" if effort else "")
            if settings.get("cyber") == "daybreakBlue":
                status += " · Daybreak Blue"
            elif settings.get("cyber") == "daybreakRed":
                status += " · Daybreak Red"
            if settings.get("fast") is True:
                status += " · Fast"
            usage = room.usage.get("total")
            count = usage.get("totalTokens") if isinstance(usage, dict) else None
            if isinstance(count, int):
                status += f" · {count:,} tokens"
            if side is None and room.changes:
                status += f" · {len(room.changes)} changed"
            self._write(4, right, status, body_width, curses.A_DIM)
            lines = room.rendered(body_width)
            count = max(1, bottom - 5)
            self.scroll = min(self.scroll, max(0, len(lines) - count))
            end = max(count, len(lines) - self.scroll)
            for line, (label, value) in enumerate(lines[max(0, end - count):end], 6):
                attr = self.accent if label == "You" else (self.green if label == "Codex" else 0)
                self._write(line, right, value, body_width, attr)

        cursor = self._draw_site_url(main, bottom + 1, width - 2) if main is not None else None
        message_cursor = self._draw_editor(1, width - 2, input_line, input_rows)
        cursor = cursor or message_cursor
        self._write(status_line, 1, self.message, width - 2, self.alert)
        self._write(height - 2, 1, "Tab Chat  F Files  B Site  U Import  C Codex  M Settings", width - 2, curses.A_BOLD)
        self._write(height - 1, 1, "Q Quit  T Tokens  N New  R Resume  A Review  X Stop  I Import", width - 2, curses.A_DIM)
        if cursor is not None:
            try:
                curses.curs_set(1)
                screen.move(*cursor)
            except curses.error:
                pass
        screen.refresh()
