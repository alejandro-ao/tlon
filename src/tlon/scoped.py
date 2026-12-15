"""Scoped models: a short list of Tau models the app offers first, and Ctrl+P steps through.

tlon's own lists, apart from Tau's (`/scoped-models` in Tau's terminal UI, kept in its
providers.json, which tlon never writes):

- For all agents: `scoped_models` in the `[defaults]` table of config.toml.
- Per agent: `scoped_models` in its agent.toml (`settings` edits it).

An agent with a list of its own uses only that; else the one for all agents. Models are
`provider/id`, as in `[models]`.
"""

from tlon import defaults, jobs, manifest

KEY = "scoped_models"  # in config.toml's [defaults], and in agent.toml


def for_all() -> list[str]:
    """config.toml's list for all agents (models that aren't `provider/id` left out)."""
    from tlon import registry  # (registry imports what imports this)

    value = registry.defaults().get(KEY)
    return [m for m in value if manifest.is_model(m)] if isinstance(value, list) else []


def resolved(agent: manifest.Agent | None) -> dict:
    """`{models, from}`: the list `agent` uses (`from`: `agent` for its own, `all` for the one
    for all agents, null when neither has any). Without an agent, the one for all agents."""
    if agent is not None and agent.scoped_models:
        return {"models": list(agent.scoped_models), "from": "agent"}
    shared = for_all()
    return {"models": shared, "from": "all" if shared else None}


def set_for_all(models: list[str]) -> list[str]:
    """Set the list for all agents in config.toml and commit it. ValueError if it isn't a
    list of `provider/id` models."""
    if not isinstance(models, list) or not all(manifest.is_model(m) for m in models):
        raise ValueError("`scoped_models` must be a list of `provider/id` models")
    models = list(dict.fromkeys(models))
    literal = "[" + ", ".join(jobs.toml_string(m) for m in models) + "]"
    return defaults.write(KEY, models, literal,
                          f"config: {len(models)} scoped model{'s' * (len(models) != 1)}")
