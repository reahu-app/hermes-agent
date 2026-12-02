"""The ``hermes`` commands that run while ``--ignore-user-config`` (or ``--safe-mode``) is on.

Such a run's loaders serve the defaults and no config write lands, so a command that changes
settings would edit a view that is not the file, and most touch other files first (``.env``,
``auth.json``, an install). Only commands that read, run the agent or serve a UI (whose own write
gates refuse) are let through; a refused write inside one of them ends it with the refusal."""
import sys
from typing import Any

from hermes_cli.config_backend import ConfigIgnoredError, user_config_ignored

# command -> None (every form runs) or (the argparse dest of its action, the values that run).
_RUNS_IGNORING_CONFIG: dict[str, tuple[str, frozenset[Any]] | None] = {
    "chat": None, "acp": None, "status": None, "dump": None, "insights": None, "usage": None,
    "logs": None, "prompt-size": None, "completion": None, "serve": None,
    "dashboard": ("dashboard_subcommand", frozenset({None})),
    "doctor": ("fix", frozenset({False})),
    "config": ("config_command", frozenset({None, "show", "get", "path", "env-path", "check", "migrate"})),
    "gateway": ("gateway_command", frozenset({"run", "status"})),
    "sessions": ("sessions_action", frozenset({"list", "browse", "export"})),
}


def _runs_ignoring_config(args: Any) -> bool:
    if args.command not in _RUNS_IGNORING_CONFIG:
        return False
    rule = _RUNS_IGNORING_CONFIG[args.command]
    return rule is None or getattr(args, rule[0], None) in rule[1]


def run_command(args: Any) -> Any:
    """``args.func(args)``, unless the run ignores config.yaml and the command would change it."""
    try:
        if user_config_ignored() and not _runs_ignoring_config(args):
            raise ConfigIgnoredError()
        return args.func(args)
    except ConfigIgnoredError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
