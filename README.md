# CTF Workspace

WSL Ubuntu에서 대회별 문제 파일과 독립적인 Codex 대화를 관리하는 TUI입니다. 대회는 기본적으로 WSL 홈 디렉터리 아래에서 찾습니다.

## 실행

WSL Ubuntu에서 이 디렉터리로 이동해 실행합니다. Python 3.10 이상과 WSL용 Codex CLI가 필요합니다. 브라우저 창은 WSLg에서 열립니다.

```bash
python3 workspace.py
```

다른 WSL 환경에서 처음 준비할 때는 Node.js 20 이상으로 Playwright와 Chromium을 설치합니다. 설치 파일과 브라우저 프로필은 기본적으로 `~/.local/share/ctf-workspace/` 아래에 둡니다.

```bash
python3 workspace.py setup-browser
python3 workspace.py --root ~/contests
```

Codex의 기본 실행 파일은 `~/.local/bin/codex`입니다. 다른 WSL용 실행 파일은 `--codex /path/to/codex`, 별도 Playwright CLI는 `--playwright /path/to/playwright-cli`로 지정합니다.

## 브라우저 로그인과 재사용

Main 화면 하단에 `Site URL`과 대화 입력이 보입니다. `B`로 URL 입력줄에 들어갑니다. 대화를 쓰는 중에는 `Ctrl+L`로 주소 입력에 이동할 수 있습니다. `Ctrl+U`는 주소를 지우고 `Tab`은 대화 입력으로 돌아갑니다.

1. 주소를 붙여 넣고 `Enter`를 누릅니다. 앱이 Playwright가 연 Chromium 창에 페이지를 표시하고 접근 상태를 확인합니다.
2. 로그인이 필요하면 브라우저의 로그인 폼에 ID와 비밀번호를 입력합니다. TUI 주소 입력줄에서 `Enter`를 다시 누르면 같은 페이지를 확인합니다.
3. TUI를 다시 시작하면 기존 Chromium 프로필로 사이트에 접속합니다. 사이트가 로그인 세션을 만료시키면 브라우저에서 다시 로그인합니다.

터미널에서도 같은 브라우저를 사용할 수 있습니다.

```bash
python3 workspace.py browser open https://dreamhack.io/
python3 workspace.py browser status
python3 workspace.py browser close
```

## Codex 대화와 설정

- 메인 세션과 각 문제 세션은 서로 독립된 Codex 대화입니다. 각 창에서 평소처럼 지시를 입력하고 Codex의 도구 실행과 파일 변경을 확인할 수 있습니다.
- `Tab`으로 하단 대화 입력에 들어갑니다. `Enter`로 보내고 `Ctrl+N`으로 줄바꿈합니다. Codex의 응답 중에도 메시지를 보내면 활성 턴에 추가됩니다. `Esc`나 `Tab`으로 파일과 대회 트리로 돌아갑니다.
- `C`에서 WSL Codex 계정을 확인합니다. 로그인이 필요하면 별도로 열린 공식 Codex 로그인 창에서 인증을 완료합니다.
- `M`에서 현재 세션 또는 앞으로 만들 문제 세션의 기본 설정을 선택합니다. 설치된 Codex가 제공하는 모델, 추론 수준, Daybreak 사용 가능 여부, Fast 속도를 순서대로 고릅니다. 계정과 모델에 허용된 옵션이 표시됩니다. 선택값은 다음 요청부터 적용되고 TUI 재실행 후에도 유지됩니다.
- `T`에서 세션 누적 토큰, 마지막 요청의 토큰, 모델 컨텍스트 크기와 계정 사용 한도를 확인합니다. 세션 토큰은 Codex에서 전달한 수치를 표시합니다.
- `N`으로 대회나 문제를 만듭니다. 방향키와 `Enter`로 메인 세션, 문제 세션 또는 파일을 엽니다. `F`로 현재 세션의 파일 목록을 펼칩니다. 새 파일과 수정 파일은 `+`와 `~`로 표시됩니다. 창이 넓으면 오른쪽 파일 미리보기와 대화를 함께 볼 수 있습니다.
- 세션을 처음 열면 `session.json`에 Codex ID를 기록합니다. `R`로 기존 대화를 재개합니다. 기록은 WSL Codex에 저장하며, 확인한 기록 파일 경로만 `history_path`에 담습니다.
- Codex가 승인을 요청하면 `A`로 내용을 검토합니다. `X`는 현재 선택된 대화의 응답을 중단합니다. `PageUp`과 `PageDown`으로 대화와 파일 미리보기를 이동합니다.

대회 설정과 지침은 대회 루트의 `.codex/config.toml`, `AGENTS.md`와 `.agents/skills/`에 둡니다. 문제별 `attachments/`에 원본을 보존하고, 작업 파일은 `workspace/`, 정리는 `solution.md`에 둡니다.

메인 세션이 수집한 문제 파일은 해당 문제 폴더에서 함께 읽습니다. 문제 세션을 선택해 첫 메시지를 보내면 독립 Codex 대화가 시작됩니다. 앱은 세션 상태를 `main_session/progress.md`에 기록합니다.

## 문제 설명과 첨부 가져오기

수집할 문제 페이지를 브라우저에 열고 대회를 선택한 다음 `I`를 누릅니다. 문제 이름을 지정합니다. 기본값은 페이지의 본문과 해당 본문에 있는 표준 다운로드 링크입니다. 사이트에서 별도 요소를 쓰면 설명 영역과 다운로드 버튼의 CSS 선택자를 지정합니다.

메인 세션에 열어 둔 대회의 문제를 수집하라고 지시할 수 있습니다. 메인 세션의 수집 도구는 공유 브라우저에서 보이는 문제 링크를 읽고 문제별로 저장합니다. 터미널에서도 파일을 가져올 수 있습니다. 문제 페이지에서 브라우저 다운로드가 시작되는 파일은 `--download`로, 브라우저에서 직접 저장한 원본 파일은 `--file`로 지정할 수 있습니다.

```bash
python3 workspace.py collect '대회 이름' '문제 이름' --url "$problem_url" \
  --description '.problem-description' --download 'a.attachment'
```

가져온 설명은 `challenge.md`에 저장합니다. 같은 첨부를 다시 가져오면 기존 원본을 사용하고, 이름만 같고 내용이 다르면 번호를 붙입니다. TUI에서 가져온 문제를 연 뒤 대화를 시작하고, 재실행 후 `R`로 같은 대화를 이어갈 수 있습니다.
