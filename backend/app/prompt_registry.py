from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any, Optional

import yaml


DEFAULT_PROMPTS_DIR = Path(__file__).resolve().parents[1] / "prompts"


class PromptRegistry:
    """Loads, caches, hot-reloads, and renders versioned YAML prompt templates."""

    def __init__(self, prompts_dir: Optional[Path] = None) -> None:
        self.prompts_dir = Path(prompts_dir) if prompts_dir is not None else DEFAULT_PROMPTS_DIR
        self.prompts_dir.mkdir(parents=True, exist_ok=True)
        self._prompts: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> None:
        """Load all *.yaml / *.yml prompt files from prompts_dir into memory."""
        loaded: dict[str, dict[str, Any]] = {}
        for path in sorted(self.prompts_dir.glob("*.y*ml")):
            if path.suffix.lower() not in (".yaml", ".yml"):
                continue
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                loaded[path.stem] = raw
        self._prompts = loaded

    def _normalize_name(self, name: str) -> str:
        stem = name.strip()
        if stem.endswith(".yaml"):
            stem = stem[:-5]
        elif stem.endswith(".yml"):
            stem = stem[:-4]
        return stem

    def list_prompts(self) -> dict[str, dict[str, Any]]:
        """Return a copy of all loaded prompt templates keyed by prompt name."""
        return deepcopy(self._prompts)

    def get_prompt(self, name: str) -> dict[str, Any]:
        """Return a copy of a single prompt template by name."""
        key = self._normalize_name(name)
        if key not in self._prompts:
            raise KeyError(f"Prompt template '{key}' not found in {self.prompts_dir}")
        return deepcopy(self._prompts[key])

    def update_prompt(self, name: str, content: dict[str, Any]) -> dict[str, Any]:
        """Persist updated prompt YAML to disk and hot-reload it in memory."""
        if not isinstance(content, dict):
            raise TypeError("Prompt content must be a dictionary.")
        key = self._normalize_name(name)
        target = self.prompts_dir / f"{key}.yaml"
        serialized = yaml.safe_dump(
            content,
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
        )
        target.write_text(serialized, encoding="utf-8")
        self.reload()
        return self.get_prompt(key)

    def render_text(self, name: str, key: str, /, **kwargs: Any) -> str:
        """Render a template string field (`key`) from prompt `name` with kwargs."""
        prompt = self.get_prompt(name)
        if key not in prompt:
            raise KeyError(f"Key '{key}' not found in prompt '{name}'")
        template = prompt[key]
        if not isinstance(template, str):
            raise TypeError(f"Prompt '{name}' field '{key}' is not a string")
        return template.format(**kwargs)


prompt_registry = PromptRegistry()
