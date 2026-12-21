"""Install the bundled Reins skills for each harness, and the shell startup hook."""
from __future__ import annotations

import argparse
import contextlib
import importlib.resources as resources
import json
import os
import shlex
import shutil
import sys
import uuid
from pathlib import Path
from ..harness.claude import session as claude_session
from ..harness.pi import channel as pi_channel
from .. import template_registration
from ..engine import claude_background
from ..store import install_record, layout
from .. import runtime as reins_runtime
from ..system import shell


SHELL_HOOK_BEGIN = "# >>> harness-reins pending status >>>"
SHELL_HOOK_END = "# <<< harness-reins pending status <<<"
SKILL_TARGETS = ("codex", "claude", "pi", "dsh", "agy", "default", "both", "all")
CLAUDE_HOOK_COMMAND = claude_session.HOOK_COMMAND
# Stop alone left a window deaf after a turn that ends without one (Esc, an API error): measured on 2.1.337,
# UserPromptSubmit also runs for a turn the hook itself woke, and a hook outlives the turn that started it.
# A second copy in the same window steps aside at once (hook_is_held), so one listens per window.
CLAUDE_HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "StopFailure")
CLAUDE_HOOK_TIMEOUT_SECONDS = claude_session.HOOK_TIMEOUT_SECONDS
# A choice dialog holds the turn open, so nothing the hook above delivers gets in: note the question (engine/asking.py).
CLAUDE_ASKING_EVENT, CLAUDE_ASKING_MATCHER, CLAUDE_ASKING_FLAG = "PreToolUse", "AskUserQuestion|EnterPlanMode", "--asking"
# A permission prompt would hold the turn open too: a Reins session gets an answer at once (engine/approvals.py).
CLAUDE_PERMISSION_EVENT, CLAUDE_PERMISSION_FLAG = "PermissionRequest", "--permission"


def install_skill_tree(target: Path, *, include_codex_plugin: bool, force: bool, keep_existing: bool = False,
                       focused: str | None = None, raise_busy: bool = False) -> int:
    """Install the bundled skill.

    Codex, Claude and Pi each get a focused SKILL.md for their own callback
    delivery plus the shared full text as REFERENCE.md. A registration lock
    that stays held is an error line and status 1, or ``RegistrationBusy``
    with ``raise_busy``.
    """
    if keep_existing and (target / "SKILL.md").is_file():
        print(f"Keeping existing harness-reins skill at {target}")
        return 0
    if target.exists() and not force:
        print(
            f"Skill already exists at {target}. Re-run with --force to overwrite.",
            file=sys.stderr,
        )
        return 1

    skills = resources.files("harness_reins").joinpath("assets").joinpath("skills")
    package_root = skills.joinpath("reference")
    try:
        return _install_tree(target, skills, package_root, include_codex_plugin=include_codex_plugin, focused=focused)
    except template_registration.RegistrationBusy as exc:
        if raise_busy:
            raise
        print(f"reins: error: could not install the skill at {target}: {exc}", file=sys.stderr)
        return 1


def _install_tree(target: Path, skills, package_root, *, include_codex_plugin: bool, focused: str | None) -> int:
    with template_registration.preserve_installed_index(target):
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True, exist_ok=True)

        for item in package_root.iterdir():
            if item.name == "agents" and not include_codex_plugin:
                continue  # agents/openai.yaml is Codex plugin metadata; other agents ignore it.
            destination = target / item.name
            with resources.as_file(item) as source:
                if item.is_dir():
                    shutil.copytree(source, destination)
                else:
                    shutil.copy2(source, destination)
        if focused:
            os.replace(target / "SKILL.md", target / "REFERENCE.md")
            with resources.as_file(skills.joinpath(focused).joinpath("SKILL.md")) as source:
                shutil.copy2(source, target / "SKILL.md")

    print(f"Installed harness-reins skill to {target}")
    return 0


def install_skill(args: argparse.Namespace) -> int:
    if args.path:
        return install_skill_tree(
            Path(args.path).expanduser() / "harness-reins",
            include_codex_plugin=True,
            force=args.force,
            keep_existing=bool(getattr(args, "keep_existing", False)),
        )
    target_name = getattr(args, "target", None) or "default"
    keep = bool(getattr(args, "keep_existing", False))
    status = 0
    busy = False

    def install_one(target: Path, **options) -> int:
        # After one lock stayed busy, the rest try each lock once: setup should not wait 30 s per agent.
        nonlocal busy
        with template_registration.no_lock_wait() if busy else contextlib.nullcontext():
            try:
                return install_skill_tree(target, raise_busy=True, **options)
            except template_registration.RegistrationBusy as exc:
                busy = True
                print(f"reins: error: could not install the skill at {target}: {exc}", file=sys.stderr)
                return 1

    if target_name in ("codex", "default", "both", "all"):
        status |= install_one(layout.codex_home() / "skills" / "harness-reins", include_codex_plugin=True, force=args.force,
                              keep_existing=keep, focused="codex")
    if target_name in ("claude", "default", "both", "all"):
        status |= install_one(layout.claude_home() / "skills" / "harness-reins", include_codex_plugin=False, force=args.force,
                              keep_existing=keep, focused="claude")
        if getattr(args, "claude_hook", None):  # Only setup passes one; install-skill leaves settings alone.
            try:
                print(f"Installed the Reins hook in {configure_claude_hook(args.claude_hook)}")
            except (OSError, ValueError) as exc:
                print(f"reins: warning: could not add the Claude Code hook, so open windows need `reins wait`: {exc}",
                      file=sys.stderr)
            try:
                added = configure_claude_permissions(agent_command_names())
            except (OSError, ValueError) as exc:
                print(f"reins: warning: could not allow the Reins agent commands in Claude Code, so auto mode may "
                      f"refuse `reins ack`: {exc}", file=sys.stderr)
            else:
                if added:
                    print("Allowed these Reins commands in Claude Code's auto mode: " + ", ".join(added))
    if target_name in ("pi", "all"):
        status |= install_one(pi_channel.profile_dir() / "skills" / "harness-reins", include_codex_plugin=False,
                              force=args.force, keep_existing=keep, focused="pi")
    if target_name in ("dsh", "all"):
        status |= install_one(layout.dsh_home() / "skills" / "harness-reins", include_codex_plugin=False,
                              force=args.force, keep_existing=keep, focused="dsh")
    if target_name in ("agy", "default", "all"):
        status |= install_one(layout.agy_config_home() / "skills" / "harness-reins", include_codex_plugin=False,
                              force=args.force, keep_existing=keep, focused="agy")
    if target_name in ("default", "both") and getattr(args, "refresh_installed", False) and args.force and not keep:
        # Setup installs for Pi and DSH only when asked, but must not leave a copy from an earlier
        # version behind.
        for agent, home in (("pi", pi_channel.profile_dir()), ("dsh", layout.dsh_home())):
            target = home / "skills" / "harness-reins"
            if (target / "SKILL.md").is_file():
                status |= install_one(target, include_codex_plugin=False, force=True, focused=agent)
    return status


def shell_hook_text(command: str) -> str:
    quoted = shlex.quote(command)
    return "\n".join(
        [
            SHELL_HOOK_BEGIN,
            'if [[ -z "${CODEX_LONG_TASK_STATUS_SHOWN:-}" ]]; then',
            "    export CODEX_LONG_TASK_STATUS_SHOWN=1",
            "    if command -v timeout >/dev/null 2>&1; then",
            f"        timeout 2s {quoted} status --shell-hook --quiet-empty 2>/dev/null || true",
            "    else",
            f"        {quoted} status --shell-hook --quiet-empty 2>/dev/null || true",
            "    fi",
            "fi",
            SHELL_HOOK_END,
        ]
    )


def install_shell_hook(args: argparse.Namespace) -> int:
    rc_file = Path(args.rc_file or "~/.bashrc").expanduser()
    command = args.command or reins_runtime.console_script_path() or sys.argv[0]
    block = shell_hook_text(command)
    existing = rc_file.read_text(encoding="utf-8") if rc_file.exists() else ""

    start = existing.find(SHELL_HOOK_BEGIN)
    end = existing.find(SHELL_HOOK_END)
    if start >= 0 and end >= start:
        end += len(SHELL_HOOK_END)
        updated = existing[:start].rstrip() + "\n\n" + block + existing[end:]
    else:
        updated = existing.rstrip() + "\n\n" + block + "\n"

    rc_file.parent.mkdir(parents=True, exist_ok=True)
    mode = rc_file.stat().st_mode if rc_file.exists() else None
    tmp = rc_file.with_name(f".{rc_file.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(updated, encoding="utf-8")
    if mode is not None:
        tmp.chmod(mode)
    os.replace(tmp, rc_file)
    print(f"Installed long-task pending-status hook in {rc_file}")
    return 0


def _without_reins_hook(groups: object) -> list[object]:
    """A settings event's hook groups with Reins's entry gone and everything else untouched."""
    kept = []
    for group in groups if isinstance(groups, list) else []:
        entries = group.get("hooks") if isinstance(group, dict) else None
        if not isinstance(entries, list):
            kept.append(group)
            continue
        others = [entry for entry in entries
                  if not (isinstance(entry, dict) and CLAUDE_HOOK_COMMAND in str(entry.get("command", "")))]
        if others:
            kept.append({**group, "hooks": others})
    return kept


def configure_claude_hook(command: str | None, settings_path: Path | None = None) -> Path:
    """Add the delivery hook to Claude Code's user settings, or remove it when ``command`` is None."""
    path = settings_path or layout.claude_home() / "settings.json"
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict):
        raise ValueError(f"{path} does not hold a settings object")
    hooks = dict(settings.get("hooks", {}))
    for event in CLAUDE_HOOK_EVENTS:
        groups = _without_reins_hook(hooks.get(event, []))
        if command is not None:
            groups.append({"hooks": [{"type": "command", "command": command, "async": True, "asyncRewake": True,
                                      "timeout": CLAUDE_HOOK_TIMEOUT_SECONDS}]})
        if groups:
            hooks[event] = groups
        else:
            hooks.pop(event, None)
    groups = _without_reins_hook(hooks.get(CLAUDE_ASKING_EVENT, []))
    if command is not None:
        groups.append({"matcher": CLAUDE_ASKING_MATCHER,
                       "hooks": [{"type": "command", "command": f"{command} {CLAUDE_ASKING_FLAG}", "timeout": 10}]})
    if groups:
        hooks[CLAUDE_ASKING_EVENT] = groups
    else:
        hooks.pop(CLAUDE_ASKING_EVENT, None)
    groups = _without_reins_hook(hooks.get(CLAUDE_PERMISSION_EVENT, []))
    if command is not None:
        groups.append({"hooks": [{"type": "command", "command": f"{command} {CLAUDE_PERMISSION_FLAG}", "timeout": 10}]})
    if groups:
        hooks[CLAUDE_PERMISSION_EVENT] = groups
    else:
        hooks.pop(CLAUDE_PERMISSION_EVENT, None)
    if hooks:
        settings["hooks"] = hooks
    else:
        settings.pop("hooks", None)
    _write_settings(path, settings)
    return path


def _write_settings(path: Path, settings: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    if path.exists():
        tmp.chmod(path.stat().st_mode)
    os.replace(tmp, path)


def _is_reins_rule(rule: object) -> bool:
    """A rule Reins added: `Bash(<reins> <bookkeeping command> *)`, <reins> being `reins` or a path to it."""
    if not isinstance(rule, str) or not rule.startswith("Bash(") or not rule.endswith(" *)"):
        return False
    body = rule[len("Bash("):-len(" *)")]
    for mode in claude_background.AGENT_COMMANDS:
        command = body[:-len(mode) - 1] if body.endswith(f" {mode}") else None
        if command == "reins" or (command and " " not in command and command.endswith("/reins")):
            return True
    return False


def configure_claude_permissions(reins_commands: list[str] | None, settings_path: Path | None = None) -> list[str]:
    """Allow the agent commands in Claude Code's user settings, or take them out when ``reins_commands`` is None.

    Auto mode's classifier can refuse `reins ack` in a session nobody is
    watching (design 6.4); a specific allow rule is checked before it. Returns
    the rules added (or removed); other rules are left as they are.
    """
    path = settings_path or layout.claude_home() / "settings.json"
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    permissions = settings.get("permissions", {}) if isinstance(settings, dict) else None
    if not isinstance(settings, dict) or not isinstance(permissions, dict) or not isinstance(permissions.get("allow", []), list):
        raise ValueError(f"{path} does not hold a settings object with a permissions.allow list")
    allow = list(permissions.get("allow", []))
    if reins_commands is None:
        changed = [rule for rule in allow if _is_reins_rule(rule)]
        allow = [rule for rule in allow if not _is_reins_rule(rule)]
    else:
        changed = [rule for rule in claude_background.allow_rules(reins_commands) if rule not in allow]
        allow += changed
    if not changed:
        return []
    permissions = {**permissions, "allow": allow}
    if not allow:
        permissions.pop("allow")
    if permissions:
        settings["permissions"] = permissions
    else:
        settings.pop("permissions", None)
    _write_settings(path, settings)
    return changed


def agent_command_names() -> list[str]:
    """How sessions are told to run Reins: the installed launcher, and plain `reins`."""
    return [command for command in (install_record.launcher(), "reins") if command]


def claude_hook_command(executable: str | None, queue_dir: str | None) -> str:
    arguments = [CLAUDE_HOOK_COMMAND, *(["--queue-dir", str(queue_dir)] if queue_dir else [])]
    return shell.format_command([executable, *arguments]) if executable else reins_runtime.control_command(*arguments)


def install_claude_hook(args: argparse.Namespace) -> int:
    """`reins install-claude-hook [--remove]`."""
    try:
        command = None if args.remove else claude_hook_command(getattr(args, "command", None), args.queue_dir)
        path = configure_claude_hook(command)
    except (OSError, ValueError) as exc:
        print(f"reins: could not change the Claude Code hook: {exc}", file=sys.stderr)
        return 2
    try:
        rules = configure_claude_permissions(None if args.remove else agent_command_names())
    except (OSError, ValueError) as exc:
        rules = []
        print(f"reins: warning: the hook was {'removed' if args.remove else 'installed'}, but the Reins command "
              f"rules in Claude Code's permissions.allow were not changed: {exc}", file=sys.stderr)
    print(f"{'Removed the Reins hook from' if args.remove else 'Installed the Reins hook in'} {path}; "
          "windows that are already open pick the change up after their next turn")
    if rules:
        print(f"{'Removed' if args.remove else 'Allowed'} these Reins commands in auto mode: " + ", ".join(rules))
    return 0
