from __future__ import annotations

from collections import deque
from concurrent.futures import Future, TimeoutError as RequestTimeout
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import subprocess
from threading import Lock, Thread

from .store import Session, Workspace, WorkspaceError


INSPECT_PAGE = "workspace_inspect_page"
COLLECT_PROBLEM = "workspace_collect_problem"
PROBLEM_STATUS = "workspace_problem_status"
MAIN_TOOLS = [
    {
        "type": "function",
        "name": INSPECT_PAGE,
        "description": "Read visible text and links in the shared browser. Supply a URL if the operator asked to open it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "selector": {"type": "string", "description": "Optional locator for the visible content."},
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": COLLECT_PROBLEM,
        "description": "Import one requested problem page and its original downloads into this contest.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Name for the problem directory."},
                "url": {"type": "string", "description": "Problem page URL. Defaults to the open page."},
                "description": {"type": "string", "description": "Optional locator for the description."},
                "downloads": {"type": "array", "items": {"type": "string"},
                              "description": "Optional locators for visible attachment download controls."},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": PROBLEM_STATUS,
        "description": "List this contest's independent problem threads and their latest progress.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]


class AppServer:
    def __init__(self, executable: str, directory: Path, events: Queue):
        self.events = events
        self._pending: dict[int, Future] = {}
        self._requests = Lock()
        self._writer = Lock()
        self._next_id = 0
        self._stderr: deque[str] = deque(maxlen=8)
        self._closing = False
        self.process = subprocess.Popen(
            [executable, "-c", 'project_root_markers=["contest.json"]', "app-server",
             "--listen", "stdio://"],
            cwd=directory, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        Thread(target=self._read_errors, daemon=True, name="codex-stderr").start()
        Thread(target=self._read_messages, daemon=True, name="codex-stdout").start()

    @property
    def alive(self) -> bool:
        return not self._closing and self.process.poll() is None

    def _read_errors(self) -> None:
        for line in self.process.stderr:
            self._stderr.append(line.rstrip())

    def _read_messages(self) -> None:
        try:
            for line in self.process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(message, dict):
                    continue
                if "id" in message and "method" not in message:
                    with self._requests:
                        pending = self._pending.pop(message["id"], None)
                    if pending is not None:
                        pending.set_result(message)
                elif "method" in message:
                    self.events.put(("rpc", self, message))
        finally:
            detail = next((line for line in reversed(self._stderr) if line), "")
            reason = "The Codex App Server disconnected."
            if detail:
                reason += f" {detail[:500]}"
            with self._requests:
                for future in self._pending.values():
                    future.set_exception(WorkspaceError(reason))
                self._pending.clear()
            if not self._closing:
                self.events.put(("disconnect", self, reason))

    def _send(self, message: dict) -> None:
        with self._writer:
            if not self.alive:
                raise WorkspaceError("The Codex App Server is disconnected.")
            try:
                self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                self.process.stdin.flush()
            except (OSError, ValueError) as error:
                raise WorkspaceError("Could not send a message to Codex.") from error

    def request(self, method: str, params: dict, timeout: int = 60) -> dict:
        future: Future = Future()
        with self._requests:
            self._next_id += 1
            request_id = self._next_id
            self._pending[request_id] = future
        try:
            self._send({"id": request_id, "method": method, "params": params})
            result = future.result(timeout=timeout)
        except RequestTimeout as error:
            raise WorkspaceError(f"Codex did not respond to {method}.") from error
        finally:
            with self._requests:
                self._pending.pop(request_id, None)
        if error := result.get("error"):
            detail = error.get("message", error) if isinstance(error, dict) else error
            raise WorkspaceError(f"{method}: {detail}")
        response = result.get("result")
        if not isinstance(response, dict):
            raise WorkspaceError(f"Codex returned an unexpected response to {method}.")
        return response

    def notify(self, method: str) -> None:
        self._send({"method": method})

    def respond(self, request_id: str | int, result: dict) -> None:
        self._send({"id": request_id, "result": result})

    def reject(self, request_id: str | int, message: str) -> None:
        self._send({"id": request_id, "error": {"code": -32601, "message": message}})

    def close(self) -> None:
        with self._writer:
            self._closing = True
            try:
                self.process.stdin.close()
            except OSError:
                pass
        for stop in (self.process.terminate, self.process.kill):
            try:
                self.process.wait(timeout=2)
                return
            except subprocess.TimeoutExpired:
                stop()
        self.process.wait(timeout=2)


class Codex:
    def __init__(self, workspace: Workspace, executable: str | None, events: Queue):
        self.workspace = workspace
        self.executable = executable
        self.events = events
        self.server: AppServer | None = None
        self._loaded: dict[str, Session] = {}

    def _connect(self) -> AppServer:
        if self.server is not None and self.server.alive:
            return self.server
        if self.server is not None:
            self.server.close()
        default = Path.home() / ".local" / "bin" / "codex"
        choice = self.executable or (str(default) if os.access(default, os.X_OK) else "codex")
        binary = shutil.which(os.path.expanduser(choice))
        if not binary:
            raise WorkspaceError("Install the Codex CLI in WSL or set --codex to its executable.")
        self.workspace.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        server = AppServer(binary, self.workspace.state, self.events)
        try:
            server.request(
                "initialize",
                {"clientInfo": {"name": "ctf_workspace", "title": "CTF Workspace", "version": "0.1.0"},
                 "capabilities": {"experimentalApi": True}},
                timeout=20,
            )
            server.notify("initialized")
        except BaseException:
            server.close()
            raise
        self.server = server
        self._loaded.clear()
        return server

    def _session(
        self, session: Session, *, create: bool, reload: bool = False,
        settings: dict | None = None,
    ) -> tuple[AppServer, str] | None:
        with self.workspace.session_lock(session):
            current = self.workspace.read_session(session)
            thread_id = current.get("session_id")
            if thread_id is None and not create:
                return None
            server = self._connect()
            if thread_id is not None and self._loaded.get(thread_id) == session and not reload:
                return server, thread_id
            cwd = str(session.directory.resolve())
            if thread_id is None:
                params = {"cwd": cwd, "ephemeral": False}
                selected = settings or {}
                if selected.get("model"):
                    params["model"] = selected["model"]
                if selected.get("cyber") in {"standard", "daybreakBlue", "daybreakRed"}:
                    params["daybreakEnabled"] = selected["cyber"] != "standard"
                if selected.get("fast") is True:
                    params["serviceTier"] = "priority"
                if session.problem is None:
                    params["dynamicTools"] = MAIN_TOOLS
                reply = server.request("thread/start", params)
            else:
                reply = server.request("thread/resume", {"threadId": thread_id, "cwd": cwd, "excludeTurns": False})
            thread = reply.get("thread")
            if not isinstance(thread, dict):
                raise WorkspaceError("Codex did not return the selected thread.")
            if thread_id is not None and thread.get("id") != thread_id:
                raise WorkspaceError("Codex returned a different thread during resume.")
            record = self.workspace.bind_thread(session, thread, reply.get("cwd"))
            thread_id = record["session_id"]
            self._loaded[thread_id] = session
            self.events.put(("thread", server, session, thread, reply.get("model"), reply.get("reasoningEffort")))
            return server, thread_id

    def resume(self, session: Session, reload: bool = False) -> bool:
        return self._session(session, create=False, reload=reload) is not None

    def send(self, session: Session, text: str, settings: dict | None = None) -> None:
        selected = settings or {}
        server, thread_id = self._session(session, create=True, settings=selected)
        params = {"threadId": thread_id, "input": [{"type": "text", "text": text, "text_elements": []}]}
        for key in ("model", "effort"):
            if selected.get(key):
                params[key] = selected[key]
        if selected.get("cyber") in {"standard", "daybreakBlue", "daybreakRed"}:
            params["cyberAccessProgram"] = selected["cyber"]
        if selected.get("fast") is True:
            params["serviceTier"] = "priority"
        elif selected.get("fast") is False:
            params["serviceTierForTurn"] = "default"
        response = server.request("turn/start", params)
        turn = response.get("turn")
        if not isinstance(turn, dict) or not turn.get("id"):
            raise WorkspaceError("Codex did not return a turn ID.")
        self.events.put(("sent", server, session, turn, text))

    def steer(self, thread_id: str, turn_id: str, text: str) -> None:
        if self.server is None or not self.server.alive:
            raise WorkspaceError("The Codex App Server is disconnected.")
        result = self.server.request("turn/steer", {
            "threadId": thread_id,
            "expectedTurnId": turn_id,
            "input": [{"type": "text", "text": text, "text_elements": []}],
        })
        if result.get("turnId") != turn_id:
            raise WorkspaceError("Codex did not attach the message to the active turn.")

    def account(self) -> dict:
        return self._connect().request("account/read", {"refreshToken": False})

    def start_login(self) -> dict:
        return self._connect().request("account/login/start", {"type": "chatgpt"})

    def cancel_login(self, login_id: str) -> None:
        self._connect().request("account/login/cancel", {"loginId": login_id})

    def rate_limits(self) -> dict:
        return self._connect().request("account/rateLimits/read", {})

    def models(self) -> list[dict]:
        server = self._connect()
        models = []
        params = {"includeHidden": False}
        seen = set()
        while True:
            page = server.request("model/list", params)
            items = page.get("data")
            if not isinstance(items, list):
                raise WorkspaceError("Codex returned an invalid model list.")
            models.extend(
                item for item in items
                if isinstance(item, dict) and isinstance(item.get("model"), str) and not item.get("hidden")
            )
            cursor = page.get("nextCursor")
            if not cursor:
                return models
            if cursor in seen:
                raise WorkspaceError("Codex returned a repeated model list cursor.")
            seen.add(cursor)
            params["cursor"] = cursor

    def interrupt(self, thread_id: str, turn_id: str) -> None:
        if self.server is None or not self.server.alive:
            raise WorkspaceError("The Codex App Server is disconnected.")
        self.server.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})

    def sync_history(self, session: Session, thread_id: str) -> None:
        if self.server is None or not self.server.alive:
            return
        result = self.server.request("thread/read", {"threadId": thread_id, "includeTurns": False})
        thread = result.get("thread")
        if isinstance(thread, dict) and thread.get("id") == thread_id:
            with self.workspace.session_lock(session):
                self.workspace.bind_thread(session, thread)

    def close(self) -> None:
        if self.server is not None:
            self.server.close()
