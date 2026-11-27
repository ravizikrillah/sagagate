"""Contract Registry (x-saga-contract) for SagaGate."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

VALID_MODES = {"passthrough", "native_dry_run", "compensatable", "irreversible"}
_VAR_PATTERN = re.compile(r"\$\{(args|result|before)\.([a-zA-Z0-9_.-]+)\}")


@dataclass
class ToolContract:
    name: str
    mode: str = "passthrough"
    dry_run_args: dict[str, Any] = field(default_factory=dict)
    before_image_tool: str | None = None
    before_image_args: dict[str, Any] = field(default_factory=dict)
    fs_path_arg: str | None = None
    lock_key: str | None = None
    compensate_tool: str | None = None
    inverse_args: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(
                f"Invalid SagaGate mode '{self.mode}' for tool '{self.name}'. "
                f"Expected one of {sorted(VALID_MODES)}."
            )


class ContractRegistry:
    """Loads tool contracts from a YAML file and resolves execution policies."""

    def __init__(
        self,
        contracts: dict[str, ToolContract] | None = None,
        default_mode: str = "passthrough",
        auto_rollback_on_error: bool = True,
    ) -> None:
        if default_mode not in VALID_MODES:
            raise ValueError(f"Invalid default_mode '{default_mode}'")
        self.contracts = contracts or {}
        self.default_mode = default_mode
        self.auto_rollback_on_error = auto_rollback_on_error

    @classmethod
    def from_yaml(cls, path: str | Path) -> "ContractRegistry":
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        default_mode = raw.get("default_mode", "passthrough")
        auto_rollback = bool(raw.get("auto_rollback_on_error", True))
        tools_raw = raw.get("tools", {}) or {}
        contracts: dict[str, ToolContract] = {}
        for name, cfg in tools_raw.items():
            cfg = cfg or {}
            contracts[name] = ToolContract(
                name=name,
                mode=cfg.get("mode", default_mode),
                dry_run_args=cfg.get("dry_run_args", {}) or {},
                before_image_tool=cfg.get("before_image_tool"),
                before_image_args=cfg.get("before_image_args", {}) or {},
                fs_path_arg=cfg.get("fs_path_arg"),
                lock_key=cfg.get("lock_key"),
                compensate_tool=cfg.get("compensate_tool"),
                inverse_args=cfg.get("inverse_args", {}) or {},
            )
        return cls(
            contracts=contracts,
            default_mode=default_mode,
            auto_rollback_on_error=auto_rollback,
        )

    def get(self, tool_name: str) -> ToolContract:
        if tool_name in self.contracts:
            return self.contracts[tool_name]
        return ToolContract(name=tool_name, mode=self.default_mode)


def _lookup_path(root: dict[str, Any], path: str) -> Any:
    cur: Any = root
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def render_template(
    template: Any,
    args: dict[str, Any],
    result: dict[str, Any] | None = None,
    before: dict[str, Any] | None = None,
) -> Any:
    """Recursively resolves ${args.x}, ${result.x}, and ${before.x} placeholders."""
    contexts = {
        "args": args,
        "result": result or {},
        "before": before or {},
    }

    if isinstance(template, dict):
        return {
            k: render_template(v, args=args, result=result, before=before)
            for k, v in template.items()
        }
    if isinstance(template, list):
        return [
            render_template(v, args=args, result=result, before=before)
            for v in template
        ]
    if isinstance(template, str):
        exact = _VAR_PATTERN.fullmatch(template)
        if exact:
            val = _lookup_path(contexts[exact.group(1)], exact.group(2))
            return val
        return _VAR_PATTERN.sub(
            lambda m: str(_lookup_path(contexts[m.group(1)], m.group(2)) or ""),
            template,
        )
    return template
