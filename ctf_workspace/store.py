from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import filecmp
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import tempfile
from typing import Iterator


class WorkspaceError(RuntimeError):
    pass


def checked_name(value: str) -> str:
    name = value.strip()
    if (
        not name
        or name.startswith(".")
        or any(char in "/\\" or ord(char) < 32 or ord(char) == 127 for char in name)
        or len(os.fsencode(name)) > 180
    ):
        raise WorkspaceError("Enter a name without path separators or control characters.")
    return name


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def write_text(path: Path, value: str) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".ctf-", delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_json(path: Path, value: dict) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def contained(path: Path, parent: Path) -> Path:
    if not path.resolve().is_relative_to(parent.resolve()):
        raise WorkspaceError(f"Path leaves the workspace: {path}")
    return path


@dataclass(frozen=True)
class Session:
    contest: Path
    problem: str | None = None

    @property
    def directory(self) -> Path:
        if self.problem is None:
            return self.contest / "main_session"
        return self.contest / "problems" / self.problem

    @property
    def label(self) -> str:
        return f"{self.contest.name} / {self.problem or 'Main Session'}"

    def record(self, thread_id: str | None = None, history_path: str | None = None) -> dict:
        result = {
            "session_id": thread_id,
            "session_type": "main" if self.problem is None else "problem",
            "contest": self.contest.name,
            "cwd": str(self.directory.resolve()),
            "history_path": history_path,
        }
        if self.problem is not None:
            result["problem"] = self.problem
        return result


class Workspace:
    def __init__(self, root: Path, state: Path, helper_command: str):
        self.root = root.expanduser().resolve()
        self.state = state.expanduser().resolve()
        self.helper_command = helper_command

    @staticmethod
    def _read_app_data(path: Path) -> dict:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, UnicodeError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def model_settings(self) -> dict:
        return self._selected_settings(self._read_app_data(self.state / "model.json"))

    @staticmethod
    def _selected_settings(data: dict) -> dict:
        cyber = data.get("cyber")
        return {
            "model": data.get("model") if isinstance(data.get("model"), str) else None,
            "effort": data.get("effort") if isinstance(data.get("effort"), str) else None,
            "cyber": cyber if isinstance(cyber, str) and cyber in {
                "standard", "daybreakBlue", "daybreakRed",
            } else None,
            "fast": data.get("fast") if isinstance(data.get("fast"), bool) else None,
        }

    def save_model_settings(
        self, model: str | None, effort: str | None,
        cyber: str | None = None, fast: bool | None = None,
    ) -> None:
        with file_lock(self.state / "settings.lock"):
            write_json(self.state / "model.json", {
                "model": model, "effort": effort, "cyber": cyber, "fast": fast,
            })

    def _session_settings_file(self, session: Session) -> Path:
        key = hashlib.sha256(os.fsencode(session.directory.resolve())).hexdigest()
        return self.state / "settings" / f"{key}.json"

    def session_settings(self, session: Session) -> dict | None:
        path = self._session_settings_file(session)
        return self._selected_settings(self._read_app_data(path)) if path.is_file() else None

    def save_session_settings(
        self, session: Session, model: str | None, effort: str | None,
        cyber: str | None, fast: bool | None,
    ) -> None:
        path = self._session_settings_file(session)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with file_lock(path.with_suffix(".lock")):
            write_json(path, {
                "model": model, "effort": effort, "cyber": cyber, "fast": fast,
            })

    def _usage_file(self, thread_id: str) -> Path:
        key = hashlib.sha256(thread_id.encode()).hexdigest()
        return self.state / "usage" / f"{key}.json"

    def read_usage(self, thread_id: str) -> dict:
        return self._read_app_data(self._usage_file(thread_id))

    def save_usage(self, thread_id: str, usage: dict) -> None:
        path = self._usage_file(thread_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        write_json(path, usage)

    def session_files(self, session: Session) -> dict[Path, tuple[int, int]]:
        directory = contained(session.directory, session.contest)
        files = {}
        for parent, folders, names in os.walk(directory, followlinks=False):
            folders[:] = [name for name in folders if not name.startswith(".") and name != "__pycache__"]
            for name in names:
                if name.startswith(".") or (parent == str(directory) and name == "session.json"):
                    continue
                path = Path(parent) / name
                try:
                    info = path.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    files[path.relative_to(directory)] = (info.st_mtime_ns, info.st_size)
        return files

    def contests(self) -> list[Path]:
        if not self.root.is_dir():
            return []
        return sorted(
            (
                folder for folder in self.root.iterdir()
                if not folder.name.startswith(".")
                and not folder.is_symlink()
                and folder.is_dir()
                and (folder / "contest.json").is_file()
            ),
            key=lambda folder: folder.name.casefold(),
        )

    def contest(self, name: str) -> Path:
        folder = contained(self.root / checked_name(name), self.root)
        if folder.is_symlink() or not (folder / "contest.json").is_file():
            raise WorkspaceError(f"Contest is not in this workspace: {name}")
        return folder

    def problems(self, contest: Path) -> list[Session]:
        parent = contained(contest / "problems", contest)
        if not parent.is_dir():
            return []
        return [
            Session(contest, folder.name)
            for folder in sorted(parent.iterdir(), key=lambda path: path.name.casefold())
            if not folder.name.startswith(".")
            and not folder.is_symlink()
            and folder.is_dir()
            and ((folder / "challenge.md").is_file() or (folder / "session.json").is_file())
        ]

    def create_contest(self, name: str) -> Path:
        name = checked_name(name)
        target = contained(self.root / name, self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        with file_lock(self.state / "layout.lock"):
            if not target.is_symlink() and (target / "contest.json").is_file():
                return target
            if target.exists() or target.is_symlink():
                raise WorkspaceError(f"A directory with that name already exists: {target}")
            with tempfile.TemporaryDirectory(prefix=".ctf-contest-", dir=self.root) as temp:
                draft = Path(temp) / name
                draft.mkdir()
                (draft / ".codex").mkdir()
                (draft / ".agents" / "skills").mkdir(parents=True)
                (draft / "main_session").mkdir()
                (draft / "problems").mkdir()
                write_json(draft / "contest.json", {"name": name})
                write_json(draft / "main_session" / "session.json", Session(target).record())
                write_text(draft / "main_session" / "progress.md", f"# {name} progress\n")
                write_text(draft / ".codex" / "config.toml", "# Codex settings for this contest.\n")
                write_text(
                    draft / "AGENTS.md",
                    "# Contest workspace\n\n"
                    "Keep problem descriptions in challenge.md and original files in attachments/. "
                    "Store work produced during a problem session in workspace/ and write notes in solution.md.\n",
                )
                write_text(
                    draft / "main_session" / "AGENTS.md",
                    "# Main session\n\n"
                    "Use workspace_inspect_page and workspace_collect_problem to read the open page, "
                    "follow requested problem links, and import their descriptions and original downloads. "
                    "The operator signs in using the browser.\n\n"
                    "Each import prepares material for an independent problem conversation. "
                    "Use workspace_problem_status to review progress. "
                    "The application records session status in progress.md.\n\n"
                    f"Browser commands: {self.helper_command} browser --help\n\n"
                    f"Problem import: {self.helper_command} collect {shlex.quote(name)} --help\n\n"
                    "Use the page URL and selectors from the page the operator can access. "
                    "Ask the operator to sign in in the browser when the page requests authentication.\n",
                )
                write_text(
                    draft / "problems" / "AGENTS.md",
                    "# Problem sessions\n\n"
                    "Use the selected problem directory as the working directory. "
                    "Keep original attachments intact and write working files in workspace/.\n",
                )
                draft.rename(target)
        return target

    def record_progress(self, contest: Path, problems: list[dict]) -> None:
        path = contained(Session(contest).directory / "progress.md", contest)
        start = "<!-- workspace-status:start -->"
        end = "<!-- workspace-status:end -->"
        rows = [f"- {problem['name']} ({problem['state']})" for problem in problems]
        section = "\n".join([start, "## Problem sessions", "", *rows, end])
        with file_lock(self.state / "progress.lock"):
            previous = path.read_text(encoding="utf-8") if path.is_file() else f"# {contest.name} progress\n"
            before, opening, rest = previous.partition(start)
            _, closing, after = rest.partition(end)
            if opening and closing:
                updated = before + section + after
            else:
                updated = previous.rstrip() + "\n\n" + section + "\n"
            if updated != previous:
                write_text(path, updated)

    def create_problem(self, contest: Path, name: str) -> Session:
        session, _ = self.save_problem(contest, name)
        return session

    def save_problem(
        self, contest: Path, name: str, description: str | None = None,
        downloads: list[tuple[str, Path]] | None = None,
    ) -> tuple[Session, list[str]]:
        problem_name = checked_name(name)
        session = Session(contest, problem_name)
        directory = contained(session.directory, contest)
        parent = contained(directory.parent, contest)
        parent.mkdir(exist_ok=True)
        with file_lock(self.state / "layout.lock"):
            if directory.exists():
                if not directory.is_dir() or directory.is_symlink():
                    raise WorkspaceError(f"Invalid problem directory: {directory}")
                if not ((directory / "challenge.md").is_file() or (directory / "session.json").is_file()):
                    raise WorkspaceError(f"A different directory already uses that problem name: {directory}")
                self._check_source(directory, description)
                saved = self._write_problem_files(directory, description, downloads or [])
                return session, saved
            with tempfile.TemporaryDirectory(prefix=".ctf-problem-", dir=parent) as temp:
                draft = Path(temp) / problem_name
                draft.mkdir()
                (draft / "attachments").mkdir()
                (draft / "workspace").mkdir()
                write_text(draft / "solution.md", f"# {problem_name}\n")
                write_text(draft / "challenge.md", f"# {problem_name}\n")
                write_json(draft / "session.json", session.record())
                saved = self._write_problem_files(draft, description, downloads or [])
                draft.rename(directory)
        return session, saved

    @staticmethod
    def _check_source(directory: Path, description: str | None) -> None:
        if description is None:
            return
        path = contained(directory / "challenge.md", directory)
        if not path.is_file():
            return
        with path.open(encoding="utf-8") as saved:
            prefix = saved.read(8192)
        previous = next((line for line in prefix.splitlines()[:4] if line.startswith("Source: ")), "")
        incoming = next((line for line in description.splitlines()[:4] if line.startswith("Source: ")), "")
        if previous and incoming and previous.partition("#")[0] != incoming.partition("#")[0]:
            raise WorkspaceError("That problem name belongs to another URL. Choose a different name.")

    def _write_problem_files(
        self, directory: Path, description: str | None, downloads: list[tuple[str, Path]]
    ) -> list[str]:
        attachments = contained(directory / "attachments", directory)
        attachments.mkdir(exist_ok=True)
        contained(directory / "workspace", directory).mkdir(exist_ok=True)
        added: list[Path] = []
        saved: list[str] = []
        try:
            for name, source in downloads:
                filename = Path(name.replace("\\", "/")).name
                if filename in {"", ".", ".."} or any(ord(char) < 32 for char in filename):
                    raise WorkspaceError("The browser returned an invalid attachment name.")
                destination = attachments / filename
                suffix = Path(filename).suffix
                stem = Path(filename).stem
                counter = 2
                while os.path.lexists(destination):
                    if (
                        not destination.is_symlink()
                        and destination.is_file()
                        and filecmp.cmp(source, destination, shallow=False)
                    ):
                        break
                    destination = attachments / f"{stem}-{counter}{suffix}"
                    counter += 1
                if not os.path.lexists(destination):
                    with tempfile.NamedTemporaryFile(dir=attachments, prefix=".ctf-", delete=False) as temp:
                        pending = Path(temp.name)
                        try:
                            with source.open("rb") as original:
                                shutil.copyfileobj(original, temp)
                            temp.flush()
                            os.fsync(temp.fileno())
                            os.replace(pending, destination)
                            added.append(destination)
                        finally:
                            pending.unlink(missing_ok=True)
                saved.append(destination.name)
            if description is not None:
                write_text(contained(directory / "challenge.md", directory), description)
        except BaseException:
            for path in added:
                path.unlink(missing_ok=True)
            raise
        return saved

    def session_lock(self, session: Session):
        key = hashlib.sha256(os.fsencode(session.directory.resolve())).hexdigest()
        return file_lock(self.state / "locks" / f"{key}.lock")

    def read_session(self, session: Session) -> dict:
        contained(session.directory, session.contest)
        path = contained(session.directory / "session.json", session.directory)
        if not path.exists():
            return session.record()
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            raise WorkspaceError(f"Cannot read {path}: {error}") from error
        if not isinstance(record, dict):
            raise WorkspaceError(f"Invalid session record: {path}")
        thread_id = record.get("session_id")
        if thread_id is not None and (not isinstance(thread_id, str) or not thread_id.strip()):
            raise WorkspaceError(f"Invalid session ID: {path}")
        return record

    def bind_thread(self, session: Session, thread: dict, cwd: str | None = None) -> dict:
        thread_id = thread.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise WorkspaceError("Codex did not return a thread ID.")
        reported_cwd = cwd or thread.get("cwd")
        if not isinstance(reported_cwd, str) or Path(reported_cwd).resolve() != session.directory.resolve():
            raise WorkspaceError("Codex returned a working directory outside the selected session.")
        existing = self.read_session(session)
        if existing.get("session_id") not in (None, thread_id):
            raise WorkspaceError("This session is already mapped to another Codex thread.")
        raw_path = thread.get("path") or existing.get("history_path")
        history_path = None
        if isinstance(raw_path, str):
            candidate = Path(raw_path)
            if candidate.is_absolute() and candidate.is_file():
                history_path = str(candidate)
        record = session.record(thread_id, history_path)
        if record != existing or not (session.directory / "session.json").is_file():
            write_json(session.directory / "session.json", record)
        return record
