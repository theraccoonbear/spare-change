"""Prompt and report templates: plain Markdown files with {placeholder} slots.

Files live in the repo's templates/ directory. The directory is found, in
order, from SPARE_CHANGE_TEMPLATES, /opt/spare-change/templates (the image),
and templates/ next to src/ (a source checkout). Only {name} with a lowercase
identifier is a placeholder; any other brace is literal text.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

ENV = "SPARE_CHANGE_TEMPLATES"
IMAGE_DIR = Path("/opt/spare-change/templates")
_PLACEHOLDER = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


class TemplateError(Exception):
    """A template file is missing, or its placeholders and values differ."""


def templates_dir() -> Path:
    env = os.environ.get(ENV)
    if env:
        return Path(env)
    if IMAGE_DIR.is_dir():
        return IMAGE_DIR
    return Path(__file__).resolve().parents[2] / "templates"


def render(name: str, **values: object) -> str:
    """Contents of templates/NAME with each {placeholder} replaced."""
    path = templates_dir() / name
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TemplateError(f"template {name} cannot be read ({path}): {exc}") from None
    wanted = set(_PLACEHOLDER.findall(text))
    unknown = sorted(wanted - values.keys())
    if unknown:
        raise TemplateError(f"template {name} has unknown placeholder(s): {', '.join(unknown)}")
    unused = sorted(values.keys() - wanted)
    if unused:
        raise TemplateError(f"template {name} does not use value(s): {', '.join(unused)}")
    return _PLACEHOLDER.sub(lambda m: str(values[m.group(1)]), text)


def message(name: str, **values: object) -> str:
    """Like render, without the file's final newline (for one-line prompts)."""
    return render(name, **values).removesuffix("\n")
