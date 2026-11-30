"""Start a run: open the coordination session for an issue, as an operator does by hand.

The operator opens Claude Code in the coordinator clone and gives it the workspace and the issue
("Workspace autoflow-sandbox, issue #2."). The IDE does the same in a new tmux window: a shell in the
clone, then `claude "<instruction>"`, which starts an interactive session with that first prompt. The
coordinator starts its work sessions the same way (tools/launch.sh types `claude ... "$(cat prompt)"` into
a shell), and the coordination session presents the workflow for approval before it prepares the run.
"""
import asyncio
import json
import os
import re
import shlex
import shutil
import stat
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence


class StartError(Exception):
    """The run could not be started; the message is shown to the operator."""


async def run(*args: str) -> str:
    """The stdout of `args`; on failure, the first line of stderr as a StartError."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except FileNotFoundError as e:
        raise StartError(f"{args[0]} is not installed") from e
    out, err = await proc.communicate()
    if proc.returncode != 0:
        lines = [line.strip() for line in err.decode(errors="replace").splitlines() if line.strip()]
        name = Path(args[1]).name if args[0] == sys.executable else args[0]
        raise StartError(lines[0] if lines else f"{name} exited with status {proc.returncode}")
    return out.decode()


async def workspace_base(coordinator: str) -> Path:
    """The coordinator's base, which holds a workspace per repository, from its tools/config.py."""
    script = Path(coordinator).expanduser() / "tools" / "config.py"
    if not script.is_file():
        raise StartError(f"no {script}")
    return Path((await run(sys.executable, str(script), "base")).strip())


@dataclass
class Setting:
    """A coordinator setting as its tools/config.py prints it: the value, and the settings file that set it, or
    None for the coordinator's built-in default."""
    value: str
    source: Optional[str]


def parse_config(text: str) -> Dict[str, Setting]:
    """The settings in the output of the coordinator's tools/config.py run without a key: a line per setting,
    `key<TAB>value<TAB>(source)`, the source a file path or `default`. The places under the root that follow
    (`key<TAB>path`, no source) are not settings and are left out."""
    found: Dict[str, Setting] = {}
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or not (fields[2].startswith("(") and fields[2].endswith(")")):
            continue
        source = fields[2][1:-1]
        found[fields[0]] = Setting(fields[1], None if source == "default" else source)
    return found


# The coordinator's settings files, by name (its SETTINGS.md): one at the root of the clone, one in ~/.autoflow.
SETTINGS_FILES = {"coordination.local.json": "local settings", "coordination.json": "global settings"}


def setting_source(source: Optional[str]) -> str:
    """Where a coordinator setting was set, as the operator reads it: which settings file, or the built-in default;
    the file's path when its name is not one of the coordinator's."""
    if source is None:
        return "built-in default"
    return SETTINGS_FILES.get(Path(source).name, source)


async def coordinator_base(coordinator: str) -> Setting:
    """The coordinator's base and where it was set, from its tools/config.py."""
    script = Path(coordinator).expanduser() / "tools" / "config.py"
    if not script.is_file():
        raise StartError(f"no {script}")
    settings = parse_config(await run(sys.executable, str(script)))
    if "base" not in settings:
        raise StartError(f"{script} printed no base")
    return settings["base"]


@dataclass
class Workspace:
    """A coordinator workspace, from its repo.json (the coordinator's WORKSPACE.md): `clone` is the repository's
    clone and `base_branch` the branch runs start from; either is None when repo.json does not give it."""
    name: str
    github: str
    clone: Optional[str] = None
    base_branch: Optional[str] = None
    # The workspace's folder in the base, where its gh-token is (#74).
    folder: Optional[Path] = field(default=None, compare=False)


def list_workspaces(base: Path) -> List[Workspace]:
    """Every workspace in `base`, in name order: a folder whose repo.json has a `github` value. A repo.json that
    cannot be read, or has no `github` string, is skipped."""
    found: List[Workspace] = []
    for repo_json in sorted(base.glob("*/repo.json")):
        try:
            values = json.loads(repo_json.read_text())
            github = values.get("github")
        except (OSError, ValueError, AttributeError):
            continue
        if not isinstance(github, str):
            continue
        clone, branch = values.get("clone"), values.get("base_branch")
        found.append(Workspace(repo_json.parent.name, github, clone if isinstance(clone, str) else None,
                               branch if isinstance(branch, str) else None, folder=repo_json.parent))
    return found


# A workspace's GitHub token (the coordinator's WORKSPACE.md > gh-token, autoflow-coordinator#71): a file in the
# workspace's folder, the caller's own with no group or other permission, holding the token alone on one line. The
# coordinator starts a run only when the coordination session's GH_TOKEN is that token (#74).
TOKEN_FILE = "gh-token"


class TokenError(Exception):
    """A workspace's gh-token cannot be used; the message names the file, never the token."""


def read_token(folder: Path) -> Optional[str]:
    """The token of the workspace in `folder`, or None when it has no gh-token. A gh-token the coordinator would
    refuse (its tools/prepare.py read_token) raises TokenError."""
    path = folder / TOKEN_FILE
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise TokenError(f"{path}: {e.strerror}") from e
    if not stat.S_ISREG(st.st_mode):
        raise TokenError(f"{path} is not a regular file")
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise TokenError(f"{path} must be yours and readable by you only: chmod 600 {path}")
    try:
        with open(path, newline="") as f:
            content = f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise TokenError(f"{path}: cannot be read") from e
    token = content[:-1] if content.endswith("\n") else content
    if not token:
        raise TokenError(f"{path} is empty")
    if re.search(r"\s", token):
        raise TokenError(f"{path}: not one token alone on one line")
    return token


def token_file(workspace: Workspace) -> Optional[Path]:
    """The workspace's gh-token when it has a usable one, None when it has none; TokenError when it has one that
    cannot be used."""
    if workspace.folder is None or read_token(workspace.folder) is None:
        return None
    return workspace.folder / TOKEN_FILE


# The coordination session's model and effort (#91): `{"model": ..., "effort": ...}`, each key optional. The IDE ships
# this file and copies it into the folder of a workspace made from the IDE, once, when that workspace appears; a later
# change to a workspace's copy holds for that workspace alone, and the IDE does not track it.
COORDINATION_FILE = "coordination.json"
SHIPPED_COORDINATION = Path(__file__).parent / COORDINATION_FILE
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # claude --effort


def copy_coordination(folder: Path) -> None:
    """Copy the IDE's coordination.json into the workspace folder `folder`."""
    shutil.copyfile(SHIPPED_COORDINATION, folder / COORDINATION_FILE)


def coordination_flags(folder: Optional[Path]) -> List[str]:
    """The `claude` flags for the model and effort the workspace in `folder` sets in its coordination.json, in that
    order; none when it has no such file or the file sets neither. A file that cannot be used raises StartError."""
    if folder is None:
        return []
    path = folder / COORDINATION_FILE
    try:
        values = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise StartError(f"{path}: cannot be read as JSON") from e
    if not isinstance(values, dict):
        raise StartError(f"{path}: not a JSON object")
    flags: List[str] = []
    for key in ("model", "effort"):
        value = values.get(key)
        if value is None:
            continue
        # One word of printable characters: typed into the shell, it reaches claude as it is (#85).
        if not isinstance(value, str) or not re.fullmatch(r"\S+", value) or not value.isprintable():
            raise StartError(f"{path}: {key} is not one word of printable characters")
        if key == "effort" and value not in EFFORTS:
            raise StartError(f"{path}: effort {value} is not one of {' '.join(EFFORTS)}")
        flags += [f"--{key}", value]
    return flags


def find_workspace_entry(base: Path, repository: str) -> Workspace:
    """The workspace in `base` whose repo.json has `repository` as its github value."""
    found = [w for w in list_workspaces(base) if w.github == repository]
    if not found:
        raise StartError(f"no workspace for {repository} in {base}")
    if len(found) > 1:
        raise StartError(f"several workspaces for {repository} in {base}: {', '.join(w.name for w in found)}")
    return found[0]


def find_workspace(base: Path, repository: str) -> str:
    """The name of the workspace in `base` whose repo.json has `repository` as its github value."""
    return find_workspace_entry(base, repository).name


def instruction(workspace: str, issue: int, text: str = "") -> str:
    """The operator's first instruction to the coordination session, with the operator's instructions for the run
    (its focus or approach) after it, as given."""
    return f"Workspace {workspace}, issue #{issue}." + (f" {text}" if text else "")


def printable(text: str) -> str:
    """`text` with each whitespace character (tab, line breaks, no-break and other spaces) as a plain space, and
    without its control and other non-printable characters. They would reach the line editor of the shell the line
    is typed into, which acts on them (Ctrl-U erases the line typed so far), whatever the quoting; a space keeps
    the words apart (#85)."""
    return "".join(" " if c.isspace() else c for c in text if c.isspace() or c.isprintable())


def window_name(workspace: str, issue: int) -> str:
    return f"{workspace}#{issue}"


# The pane option that keeps the session id a coordination session was started with, so its transcript is found
# again after the IDE restarts (#86).
SESSION_ID_OPTION = "@autoflow-session-id"


def clone_path(coordinator: str) -> Path:
    """The coordinator clone as its physical path: the one Claude Code names its project folder after (#86)."""
    return Path(coordinator).expanduser().resolve()


async def open_coordination(coordinator: str, name: str, text: str, token: Optional[Path] = None,
                            detached: bool = False, flags: Sequence[str] = ()) -> str:
    """Open a tmux window named `name` with a shell in the coordinator clone, start Claude Code there with
    `text` as its first prompt, each whitespace character in it as a plain space and its other non-printable
    characters dropped, and return the new pane's id. tmux moves to the new window, unless `detached`, which
    leaves the current window as it is (#86).
    With `token` (a workspace's gh-token), Claude Code starts with that token as GH_TOKEN: the typed line reads
    the file, as the coordinator's tools/launch.sh does, so the token is neither typed nor in tmux's arguments.
    `flags` (coordination_flags) come before the first prompt, each one quoted word (#91).
    Claude Code starts with a session id made here and kept on the pane (SESSION_ID_OPTION); when it cannot be
    kept, the window is closed and nothing is typed (#86)."""
    if not os.environ.get("TMUX"):
        raise StartError("not inside tmux")
    clone = str(clone_path(coordinator))
    pane = (await run("tmux", "new-window", *(["-d"] if detached else []), "-c", clone, "-n", name,
                      "-P", "-F", "#{pane_id}")).strip()
    if not pane.startswith("%"):
        raise StartError(f"tmux new-window: no pane id ({pane!r})")
    session_id = str(uuid.uuid4())
    try:
        await run("tmux", "set-option", "-p", "-t", pane, SESSION_ID_OPTION, session_id)
    except StartError:
        try:
            await run("tmux", "kill-window", "-t", pane)
        except StartError:
            pass  # the start fails with set-option's message either way (#86)
        raise
    # As the coordinator's tmux terminal types a line: literal keys, then Enter; printable characters only (#85).
    line = " ".join(["claude", "--session-id", session_id, *map(shlex.quote, flags), shlex.quote(printable(text))])
    if token is not None:
        line = f"GH_TOKEN=$(cat {shlex.quote(str(token))}) {line}"
    await run("tmux", "send-keys", "-t", pane, "-l", "--", line)
    await run("tmux", "send-keys", "-t", pane, "Enter")
    return pane


async def coordinator_workspace(coordinator: str, repository: str) -> str:
    """The name of the coordinator's workspace for `repository`."""
    return find_workspace(await workspace_base(coordinator), repository)


async def coordinator_workspaces(coordinator: str) -> List[Workspace]:
    """Every workspace in the coordinator's base."""
    return list_workspaces(await workspace_base(coordinator))


async def coordinator_workspace_entry(coordinator: str, repository: str) -> Workspace:
    """The coordinator's workspace for `repository`."""
    return find_workspace_entry(await workspace_base(coordinator), repository)


async def start_run(coordinator: str, repository: str, issue: int, instructions: str = "",
                    detached: bool = False) -> str:
    """Open a coordination session for `issue` of `repository`, with its workspace's token when it has one and
    `instructions` after the first prompt, on the model and effort its coordination.json sets (#91); returns its
    pane id. Nothing is opened when the workspace's gh-token or coordination.json cannot be used. The line is typed
    into tmux's default shell, which must be a POSIX shell: the prompt is one word quoted by shlex.quote. With
    `detached`, the operator's tmux window stays current (#86)."""
    workspace = await coordinator_workspace_entry(coordinator, repository)
    try:
        token = token_file(workspace)
    except TokenError as e:
        raise StartError(str(e)) from e
    flags = coordination_flags(workspace.folder)
    return await open_coordination(coordinator, window_name(workspace.name, issue),
                                   instruction(workspace.name, issue, instructions), token, detached=detached,
                                   flags=flags)


# Adding a workspace: the operator gives the repository; the coordination session asks for the rest (the clone, the
# base branch) and writes the workspace (the coordinator's WORKSPACE.md, "Creating").

# A GitHub repository, given as the operator has it at hand: owner/name, the web address
# (https://github.com/owner/name) or a clone address (git@github.com:owner/name.git, https://github.com/owner/name.git).
OWNER = r"(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)"
NAME = r"(?P<name>[A-Za-z0-9._-]+?)"
ADDRESSES = [re.compile(p) for p in (
    rf"{OWNER}/{NAME}(?:\.git)?",
    rf"(?:https?://)?(?:www\.)?github\.com/{OWNER}/{NAME}(?:\.git)?/?",
    rf"(?:ssh://)?git@github\.com[:/]{OWNER}/{NAME}(?:\.git)?",
)]


def repository_of(address: str) -> Optional[str]:
    """owner/name of the GitHub repository `address` names, or None when it names none."""
    for pattern in ADDRESSES:
        match = pattern.fullmatch(address.strip())
        if match and match["name"] not in (".", ".."):
            return f"{match['owner']}/{match['name']}"
    return None


def workspace_instruction(address: str) -> str:
    """The operator's first instruction to a coordination session that makes a workspace: the repository, and the
    address it was given as when that is more than owner/name, so the clone is made the way the operator gave it."""
    repository = repository_of(address) or address
    if address.strip() == repository:
        return f"Create a workspace for {repository}."
    return f"Create a workspace for {repository}, cloned from {address.strip()}."


def workspace_window_name(repository: str) -> str:
    """Not `<workspace>#<issue>`, so the IDE does not take it for an issue's window and close it."""
    return f"workspace:{repository}"


async def create_workspace(coordinator: str, address: str) -> str:
    """Open a coordination session that makes a workspace for the repository `address` names (see repository_of) in
    the coordinator's base; returns its pane id. Nothing is opened when a workspace of the base already names that
    repository."""
    repository = repository_of(address)
    if repository is None:
        raise StartError(f"{address} is not a GitHub repository")
    found = [w.name for w in await coordinator_workspaces(coordinator) if w.github == repository]
    if found:
        raise StartError(f"{repository} already has a workspace: {', '.join(found)}")
    return await open_coordination(coordinator, workspace_window_name(repository), workspace_instruction(address))
