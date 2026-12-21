"""Google Antigravity CLI (agy) argument construction and session routing.

An Antigravity conversation is a callback parent hosted on Antigravity's shared
local CLI server (`agy server` / `--server`, agy 1.6+). Reins delivers callbacks
and messages directly through the shared server without `reins wait` or headless
`agy -p` fallbacks. If a conversation is open in an external standalone
`--no-server` window, Reins never writes concurrently and waits for it to close
or reconnect via `agy --server` (see ``server.standalone_window_open``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from ..base import ChildOptions, resume_target

AGY_BIN_ENV = "REINS_AGY_BIN"
AGY_CONVERSATION_ENV = "ANTIGRAVITY_CONVERSATION_ID"
AGY_MARKER_ENV = "ANTIGRAVITY_AGENT"
AGY_MARKER_VALUES = frozenset({"1", "true", "yes", "on"})
# What agy sets in the shell of each command its agent runs. All of it belongs
# to that one conversation and its language server, and the CSRF token is a
# credential: none of it may reach a child agent or a stored resume environment.
# ANTIGRAVITY_APP_DATA_DIR only says where agy keeps its data, so it is kept.
# Credentials among them: never written to disk or given to a task or a resumed process, not even as part of
# an environment that otherwise passes on whole.
AGY_SECRET_ENV_NAMES = ("ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_SIDECAR_UI_TOKEN")
AGY_SESSION_ENV_NAMES = (
    AGY_CONVERSATION_ENV,
    AGY_MARKER_ENV,
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_SOURCE_METADATA",
    "ANTIGRAVITY_CSRF_TOKEN",
    "ANTIGRAVITY_LS_ADDRESS",
    "ANTIGRAVITY_LS_VERSION",
    "ANTIGRAVITY_PROJECT_ID",
    "ANTIGRAVITY_AGENTAPI_EXE",
    "ANTIGRAVITY_SIDECAR_UI_TOKEN",
    "ANTIGRAVITY_SIDECAR_WEB_PORT",
    "ANTIGRAVITY_PERM_GRANTS",
    "ANTIGRAVITY_PLUGIN_SHIM_DIR",
    "ANTIGRAVITY_CONTROL_OUT",
)


class AgyAdapter:
    name = "agy"
    display_name = "Antigravity"
    session_id_env = AGY_CONVERSATION_ENV
    parent_env_names = AGY_SESSION_ENV_NAMES
    secret_env_names = AGY_SECRET_ENV_NAMES
    # Between Claude Code (10) and DSH (30): a shell agy started inside another
    # agent's session carries that agent's markers too, and agy's are the newest.
    detection_priority = 20
    child_result_mode: Literal["file", "stdout"] = "stdout"
    supports_model = False
    supports_reasoning_effort = False
    reasoning_efforts: tuple[str, ...] = ()
    supports_system_prompt_file = False
    supports_report_file = False
    # agy's print mode takes its prompt only as an argument or as stream-json whose answer
    # needs parsing; until that is built, `reins agent agy` is refused as an unknown child.
    runs_as_child = False

    @property
    def callback_delivery(self) -> Literal["resume", "live"]:
        return "resume"

    def matches_environment(self, environment: Mapping[str, str]) -> bool:
        if environment.get(AGY_CONVERSATION_ENV, "").strip():
            return True
        return environment.get(AGY_MARKER_ENV, "").strip().lower() in AGY_MARKER_VALUES

    def executable(self, environment: Mapping[str, str]) -> str:
        return environment.get(AGY_BIN_ENV, "agy")

    def resume_command(
        self, request: Mapping[str, object], environment: Mapping[str, str]
    ) -> list[str]:
        # Actual delivery runs through `agy_server.deliver()`; this command reflects the shared-server target.
        cmd = [self.executable(environment), "--server", "--resume", resume_target(request)]
        for key in ("queue_dir", "link_dir"):
            if isinstance(request.get(key), str) and request[key]:
                cmd.extend(["--add-dir", request[key]])
        return cmd

    def child_command(
        self, options: ChildOptions, environment: Mapping[str, str]
    ) -> list[str]:
        raise ValueError("Antigravity child agents are not supported yet; use claude, codex, pi or dsh")
