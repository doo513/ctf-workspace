from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from urllib.parse import urlsplit

from .store import Session, Workspace, WorkspaceError, file_lock


PLAYWRIGHT_CLI = "@playwright/cli@0.1.25"
SESSION = "ctf-workspace"
ACCOUNT_SESSION = "ctf-workspace-account"

READ_PAGE = r"""
async (page) => {
  const options = __OPTIONS__;
  const response = options.url
    ? await page.goto(options.url, { waitUntil: "domcontentloaded", timeout: 30000 })
    : null;
  const area = options.selector
    ? page.locator(options.selector).first()
    : page.locator("main:visible, article:visible, [role=main]:visible").first();
  const content = (options.selector || await area.count()) ? area : page.locator("body");
  const details = await content.evaluate(element => {
    const visible = node => !!node.getClientRects().length;
    const label = node => (node.innerText || node.getAttribute("aria-label") || "").trim();
    const links = Array.from(element.querySelectorAll("a[href]"))
      .filter(link => visible(link) && /^https?:\/\//.test(link.href))
      .map(link => ({ label: label(link), url: link.href, download: link.hasAttribute("download") }));
    const buttons = Array.from(element.querySelectorAll("button, [role=button]"))
      .filter(visible).map(label).filter(Boolean);
    const heading = Array.from(element.querySelectorAll("h1")).find(visible);
    const passwordForm = Array.from(document.querySelectorAll("input[type=password]")).some(visible);
    const text = (element.innerText || element.textContent || "").slice(0, 10000);
    return { url: location.href, title: document.title, heading: heading ? label(heading) : "",
      text, links, buttons, passwordForm };
  });
  return JSON.stringify({
    ...details,
    httpStatus: response ? response.status() : null,
  });
}
"""

READ_AND_DOWNLOAD = r"""
async (page) => {
  const options = __OPTIONS__;
  const url = page.url();
  if (!/^https?:\/\//.test(url))
    throw new Error("Open the problem page in the browser first.");
  if (options.expected && url !== options.expected)
    throw new Error("The page changed after preview. Open the problem URL again.");

  const selection = options.description
    ? page.locator(options.description).first()
    : page.locator("main article:visible, article:visible, main:visible, [role=main]:visible").first();
  const content = (options.description || await selection.count())
    ? selection
    : page.locator("body");
  const description = (await content.innerText({ timeout: 8000 })).trim();
  if (!description)
    throw new Error("The selected element has no visible description.");

  const names = [];
  const groups = options.downloads.length
    ? options.downloads.map(selector => page.locator(selector))
    : [content.locator("a[download]:visible")];
  for (const group of groups) {
    const count = await group.count();
    if (!count && options.downloads.length)
      throw new Error("An attachment selector did not match any controls.");
    for (let index = 0; index < count; index++) {
      const [download] = await Promise.all([
        page.waitForEvent("download", { timeout: 30000 }),
        group.nth(index).click({ timeout: 10000 }),
      ]);
      await download.saveAs(options.directory + "/" + names.length);
      names.push(download.suggestedFilename());
    }
  }
  return JSON.stringify({ url, description, names });
}
"""


def web_url(value: str) -> str:
    url = value.strip()
    if not url:
        raise WorkspaceError("Enter a page address.")
    if "://" not in url:
        url = "https://" + url
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            raise ValueError()
        _ = parsed.port
        if parsed.username is not None or parsed.password is not None:
            raise ValueError()
        if any(char.isspace() for char in url):
            raise ValueError()
    except ValueError as error:
        raise WorkspaceError("Enter an HTTP or HTTPS page address without embedded credentials.") from error
    return url


def access_status(page: dict, requested_url: str) -> str:
    current = str(page.get("url") or "")
    if not current.startswith(("http://", "https://")):
        return "unavailable"
    if page.get("httpStatus") in (401, 407):
        return "login_required"
    if page.get("httpStatus") == 403:
        return "access_denied"
    if page.get("passwordForm"):
        return "login_required"

    current_parts = urlsplit(current)
    requested_parts = urlsplit(requested_url)
    path = current_parts.path.lower().rstrip("/")
    redirected = (
        current_parts.netloc.lower() != requested_parts.netloc.lower()
        or path != requested_parts.path.lower().rstrip("/")
    )
    login_routes = ("login", "log-in", "signin", "sign-in", "authenticate", "oauth", "authorize", "sso")
    if redirected and any(part in login_routes for part in path.split("/")):
        return "login_required"

    body = str(page.get("text") or "").strip()
    title = str(page.get("title") or "").lower()
    login_labels = ("login", "log in", "sign in", "로그인")
    controls = [*page.get("buttons", []), *(link.get("label", "") for link in page.get("links", []))]
    if redirected and (
        any(label in title for label in login_labels)
        or any(
            str(control).strip().lower() in login_labels
            for control in controls
        )
    ):
        return "login_required"
    if len(body) < 2000:
        normalized = " ".join(body.lower().split())
        login_messages = (
            "로그인이 필요", "로그인 후 이용", "로그인 후 확인",
            "login required", "log in to view", "sign in to view",
        )
        if len(body) < 400 and any(message in normalized for message in login_messages):
            return "login_required"
        denied_messages = ("access denied", "403 forbidden", "권한이 없습니다", "접근 권한이 없습니다")
        if any(message in normalized for message in denied_messages):
            return "access_denied"
    return "ready" if body else "unavailable"


class Browser:
    def __init__(self, state: Path, executable: str | None):
        self.state = state
        self.directory = state / "browser"
        self.profile = self.directory / "profile"
        self.managed = state / "tools" / "node_modules" / ".bin" / "playwright-cli"
        self.executable = executable

    def environment(self) -> dict[str, str]:
        env = os.environ.copy()
        if self.executable is None:
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(self.state / "browsers")
            env["PLAYWRIGHT_SKIP_BROWSER_GC"] = "1"
        return env

    def setup(self) -> None:
        if self.executable is not None:
            raise WorkspaceError("Set up the Playwright CLI installation selected with --playwright.")
        npm = shutil.which("npm")
        if not npm:
            raise WorkspaceError("Install Node.js 20 or newer and npm in WSL.")
        with file_lock(self.state / "browser.lock"):
            self.managed.parents[2].mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [npm, "install", "--prefix", str(self.managed.parents[2]), "--no-audit",
                 "--no-fund", "--no-package-lock", "--no-save", PLAYWRIGHT_CLI],
                check=True, env=self.environment(),
            )
            subprocess.run(
                [str(self.managed), "install-browser", "chromium", "--no-shell"],
                check=True, env=self.environment(),
            )

    def _command(self, *arguments: str, raw: bool = False, timeout: int = 45, session: str = SESSION):
        executable = self.executable or str(self.managed)
        binary = shutil.which(os.path.expanduser(executable))
        if binary is None:
            raise WorkspaceError("Playwright CLI is missing. Run workspace.py setup-browser in WSL.")
        (self.directory / ".playwright").mkdir(parents=True, exist_ok=True, mode=0o700)
        options = ["--raw"] if raw else ["--json"]
        try:
            result = subprocess.run(
                [binary, f"-s={session}", *options, *arguments],
                cwd=self.directory, env=self.environment(), capture_output=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired as error:
            raise WorkspaceError("The browser command timed out.") from error
        output = result.stdout.strip()
        if result.returncode:
            detail = output or result.stderr.strip()
            if not raw:
                try:
                    response = json.loads(detail)
                    detail = response.get("error", detail) if isinstance(response, dict) else detail
                except ValueError:
                    pass
            raise WorkspaceError(str(detail)[:1500] or f"Playwright CLI exited with {result.returncode}.")
        if raw:
            return output
        try:
            response = json.loads(output)
        except ValueError as error:
            raise WorkspaceError("Playwright CLI returned an unreadable response.") from error
        if not isinstance(response, dict):
            raise WorkspaceError("Playwright CLI returned an unexpected response.")
        if response.get("isError"):
            raise WorkspaceError(str(response.get("error", "Browser command failed.")))
        return response

    def _alive(self, session: str = SESSION) -> bool:
        browsers = self._command("list").get("browsers")
        if not isinstance(browsers, list):
            raise WorkspaceError("The Playwright CLI session list is unavailable.")
        return any(
            isinstance(entry, dict) and entry.get("name") == session and entry.get("status") == "open"
            for entry in browsers
        )

    def status(self) -> bool:
        with file_lock(self.state / "browser.lock"):
            return self._alive()

    def _navigate(self, url: str | None) -> None:
        if self._alive():
            try:
                if url is None:
                    self._command("run-code", "async page => { await page.bringToFront(); return ''; }")
                else:
                    self._command("goto", url)
                return
            except WorkspaceError:
                if self._alive():
                    raise
        self.profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._command(
            "open", url or "about:blank", "--headed", "--browser=chromium",
            f"--profile={self.profile}",
        )

    def open(self, url: str | None = None) -> None:
        address = web_url(url) if url else None
        with file_lock(self.state / "browser.lock"):
            self._navigate(address)

    def open_account_login(self, url: str, *, reopen: bool = False) -> None:
        address = web_url(url)
        if urlsplit(address).scheme != "https":
            raise WorkspaceError("The Codex sign-in address must use HTTPS.")
        with file_lock(self.state / "browser.lock"):
            if reopen and self._alive(ACCOUNT_SESSION):
                self._command("run-code", "async page => { await page.bringToFront(); return ''; }",
                              session=ACCOUNT_SESSION)
            else:
                self._command("open", address, "--headed", "--browser=chromium", session=ACCOUNT_SESSION)

    def close(self) -> None:
        with file_lock(self.state / "browser.lock"):
            if self._alive():
                self._command("close")

    def _page_script(self, source: str, options: dict, timeout: int = 45) -> dict:
        snippet = source.replace("__OPTIONS__", json.dumps(options, ensure_ascii=True))
        text = self._command("run-code", snippet, raw=True, timeout=timeout)
        try:
            response = json.loads(text)
            if isinstance(response, str):
                response = json.loads(response)
        except ValueError as error:
            raise WorkspaceError("The browser did not return readable page data.") from error
        if not isinstance(response, dict):
            raise WorkspaceError("The browser did not return a page object.")
        return response

    def _require_page(self, address: str | None) -> None:
        if address:
            self._navigate(address)
        elif not self._alive():
            raise WorkspaceError("Open the page in the shared browser first.")

    def inspect(self, url: str | None = None, selector: str | None = None) -> dict:
        address = web_url(url) if url else None
        with file_lock(self.state / "browser.lock"):
            self._require_page(address)
            return self._page_script(READ_PAGE, {"selector": selector})

    def access(self, url: str, *, show_browser: bool = False) -> dict:
        address = web_url(url)
        with file_lock(self.state / "browser.lock"):
            if show_browser:
                self._navigate(None)
            else:
                self._require_page(None)
            page = self._page_script(READ_PAGE, {"selector": None, "url": address})
        page["access"] = access_status(page, address)
        page["requestedUrl"] = address
        return page

    def collect(
        self, workspace: Workspace, contest: Path, name: str, *,
        url: str | None = None,
        description_selector: str | None = None,
        download_selectors: list[str] | None = None,
        files: list[Path] | None = None,
        expected_url: str | None = None,
    ) -> tuple[Session, list[str]]:
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        address = web_url(url) if url else None
        with tempfile.TemporaryDirectory(prefix="ctf-download-", dir=self.state) as temp:
            with file_lock(self.state / "browser.lock"):
                self._require_page(address)
                current = self._page_script(READ_PAGE, {"selector": None})
                state = access_status(current, address or str(current.get("url") or ""))
                if state != "ready":
                    raise WorkspaceError(f"Problem page is {state.replace('_', ' ')}.")
                page = self._page_script(
                    READ_AND_DOWNLOAD,
                    {"description": description_selector, "downloads": download_selectors or [],
                     "directory": temp, "expected": expected_url},
                    timeout=300,
                )
            if (
                not isinstance(page.get("description"), str)
                or not isinstance(page.get("url"), str)
                or not isinstance(page.get("names"), list)
                or any(not isinstance(item, str) for item in page["names"])
            ):
                raise WorkspaceError("The browser returned incomplete problem data.")
            downloads = [
                (filename, Path(temp) / str(index))
                for index, filename in enumerate(page["names"])
            ]
            downloads.extend((path.name, path.expanduser().resolve()) for path in files or [])
            markdown = f"# {name.strip()}\n\nSource: {page['url']}\n\n{page['description']}\n"
            return workspace.save_problem(contest, name, markdown, downloads)
