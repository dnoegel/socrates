"""Model registry and configuration loading."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

CLI_KINDS = ("codex", "claude", "opencode", "fake")

# Optional user overrides, merged on top of the bundled registry (first match wins).
LOCAL_CONFIG_CANDIDATES = (
    Path("socrates.local.yaml"),
    Path.home() / ".socrates" / "config.yaml",
)


@dataclass
class CliProfile:
    """How to start one agent CLI. `binary` and `env` allow wrappers such as `claude-work`."""

    name: str
    kind: str
    binary: str
    env: dict[str, str] = field(default_factory=dict)
    args: list[str] = field(default_factory=list)


@dataclass
class Expert:
    name: str
    cli: str
    model: str
    family: str
    cost: str
    strengths: list[str]
    notes: str = ""
    effort: str | None = None
    price: dict[str, float] | None = None

    def summary(self) -> str:
        price = ""
        if self.price:
            price = f", ${self.price.get('in', '?')}/${self.price.get('out', '?')} per M tokens"
        return (
            f"- {self.name}: {self.family} via {self.cli} ({self.model}), cost {self.cost}{price}. "
            f"Strengths: {', '.join(self.strengths)}. {self.notes}".strip()
        )


@dataclass
class Settings:
    moderator: str
    max_rounds: int
    budget_usd: float
    timeout_s: int
    research_timeout_s: int
    parallel: int


@dataclass
class Registry:
    experts: dict[str, Expert]
    clis: dict[str, CliProfile]
    presets: dict[str, list[str]]
    settings: Settings
    sources: list[str]

    def expert(self, name: str) -> Expert:
        if name not in self.experts:
            known = ", ".join(sorted(self.experts))
            raise KeyError(f"Unknown expert '{name}'. Known experts: {known}")
        return self.experts[name]

    def cli_for(self, expert: Expert) -> CliProfile:
        if expert.cli not in self.clis:
            raise KeyError(f"Expert '{expert.name}' uses unknown cli '{expert.cli}'")
        return self.clis[expert.cli]

    def use_profiles(self, overrides: dict[str, str]) -> None:
        """Route a cli slot to another profile, e.g. {"claude": "claude-private"}."""
        for slot, profile in overrides.items():
            if profile not in self.clis:
                raise KeyError(f"Unknown cli profile '{profile}'. Known: {', '.join(sorted(self.clis))}")
            if self.clis[profile].kind != self.clis.get(slot, self.clis[profile]).kind:
                raise ValueError(f"Profile '{profile}' is not a {slot} profile")
            self.clis[slot] = self.clis[profile]

    def resolve_panel(self, spec: str) -> list[str]:
        """Accept a preset name or a comma separated list of expert names."""
        if spec in self.presets:
            names = self.presets[spec]
        else:
            names = [n.strip() for n in spec.split(",") if n.strip()]
        for n in names:
            self.expert(n)
        return list(dict.fromkeys(names))


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _expand(value: str) -> str:
    return os.path.expandvars(os.path.expanduser(value))


def load_registry(path: Path | None = None) -> Registry:
    sources: list[str] = []
    if path is None and os.environ.get("SOCRATES_REGISTRY"):
        path = Path(os.environ["SOCRATES_REGISTRY"])
    if path is not None:
        raw = yaml.safe_load(path.read_text())
        sources.append(str(path))
    else:
        raw = yaml.safe_load(resources.files("socrates").joinpath("models.yaml").read_text())
        sources.append("bundled models.yaml")

    for candidate in LOCAL_CONFIG_CANDIDATES:
        if candidate.is_file():
            raw = _deep_merge(raw, yaml.safe_load(candidate.read_text()) or {})
            sources.append(str(candidate))
            break

    clis: dict[str, CliProfile] = {}
    for name, spec in (raw.get("clis") or {}).items():
        spec = spec or {}
        kind = spec.get("kind", name)
        if kind not in CLI_KINDS:
            raise ValueError(f"cli '{name}' has unknown kind '{kind}'")
        clis[name] = CliProfile(
            name=name,
            kind=kind,
            binary=_expand(spec.get("binary", kind)),
            env={k: _expand(str(v)) for k, v in (spec.get("env") or {}).items()},
            args=list(spec.get("args") or []),
        )
    # Built-in defaults when a kind has no explicit profile.
    for kind in CLI_KINDS:
        clis.setdefault(kind, CliProfile(name=kind, kind=kind, binary=kind))

    experts = {}
    for name, spec in (raw.get("experts") or {}).items():
        experts[name] = Expert(
            name=name,
            cli=spec["cli"],
            model=spec["model"],
            family=spec.get("family", "unknown"),
            cost=spec.get("cost", "unknown"),
            strengths=list(spec.get("strengths") or []),
            notes=spec.get("notes", ""),
            effort=spec.get("effort"),
            price=spec.get("price"),
        )

    d = raw.get("defaults") or {}
    settings = Settings(
        moderator=d.get("moderator", "sol"),
        max_rounds=int(d.get("max_rounds", 3)),
        budget_usd=float(d.get("budget_usd", 10)),
        timeout_s=int(d.get("timeout_s", 1200)),
        research_timeout_s=int(d.get("research_timeout_s", 3600)),
        parallel=int(d.get("parallel", 4)),
    )
    reg = Registry(
        experts=experts,
        clis=clis,
        presets={k: list(v) for k, v in (raw.get("presets") or {}).items()},
        settings=settings,
        sources=sources,
    )
    for e in experts.values():
        reg.cli_for(e)
    for preset, names in reg.presets.items():
        for n in names:
            if n not in experts:
                raise ValueError(f"preset '{preset}' references unknown expert '{n}'")
    reg.expert(settings.moderator)
    return reg


def registry_as_dict(reg: Registry) -> dict[str, Any]:
    return {
        name: {"cli": e.cli, "model": e.model, "family": e.family, "cost": e.cost}
        for name, e in reg.experts.items()
    }
