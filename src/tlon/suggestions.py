"""Suggested next messages: after a reply, what you might send next, for apps to show in the
empty message box.

The chat's own model makes them (`Chat._suggest`): Tau when asked (`suggest_prompt`), Claude
Code by itself (`--prompt-suggestions`). One switch for every chat: `suggestions` in the
`[defaults]` table of config.toml, on unless it says false.
"""

from tlon import defaults

KEY = "suggestions"  # in config.toml's [defaults]
LIMIT = 200  # characters; a longer one is dropped
FULL = 85  # percent of the context in use above which none is made


def enabled() -> bool:
    from tlon import registry  # (registry imports what imports this)

    return registry.defaults().get(KEY) is not False


def set_enabled(on: bool) -> bool:
    """Set `suggestions` in config.toml and commit it (`defaults.write`)."""
    if not isinstance(on, bool):
        raise ValueError("`suggestions` must be true or false")
    return defaults.write(KEY, on, "true" if on else "false",
                          f"config: suggestions {'on' if on else 'off'}")


def plain(text) -> str | None:
    """A suggestion as one trimmed line; None for anything else (empty, longer, not text)."""
    text = text.strip() if isinstance(text, str) else ""
    return text if len(text) <= LIMIT and len(text.splitlines()) == 1 else None
