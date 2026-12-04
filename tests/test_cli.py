import json
import stat
from pathlib import Path

import pytest

from agents_cli import AgentError, cli, harnesses, manifest, registry, runs

TAU_EVENTS = [
    {"type": "agent_start"},
    {"type": "message_end", "message": {"role": "user", "content": "hi"}},
    {"type": "message_end",
     "message": {"role": "assistant", "content": [{"type": "text", "text": "draft"}]}},
    {"type": "message_end",
     "message": {"role": "assistant", "content": [
         {"type": "thinking", "thinking": "hmm"},
         {"type": "text", "text": "Hello "}, {"type": "text", "text": "there"}]}},
    {"type": "agent_settled"},
]


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))


def make_agent(root: Path, body: str | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "MISSION.md").write_text("mission")
    (root / "agent.toml").write_text(body or (
        'name = "demo"\n'
        'description = "Demo agent"\n'
        'context = ["MISSION.md"]\n'
        '[models]\n'
        'tau = "openai-codex/gpt-test"\n'
        '[jobs.dream]\n'
        'schedule = "daily 07:00"\n'
        'prompt = "Dream."\n'
    ))
    return root


def fake_tau(bin_dir: Path, monkeypatch, code: int = 0) -> Path:
    """A `tau` on PATH: records argv, prints sample events in print mode, and in TUI mode
    adds a session that `tau sessions` then lists (id, title, model, cwd)."""
    bin_dir.mkdir()
    script = bin_dir / "tau"
    events = "\n".join(json.dumps(e) for e in TAU_EVENTS)
    script.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = sessions ]; then cat "{bin_dir}/sessions" 2>/dev/null; exit 0; fi\n'
        f'printf "%s\\n" "$@" > "{bin_dir}/argv"\n'
        'case " $* " in\n'
        f"  *' -p '*) cat <<'EOF'\n{events}\nEOF\n  ;;\n"
        f'  *) printf "new-chat\\tTitle\\tmodel\\t%s\\n" "$(pwd -P)" >> "{bin_dir}/sessions" ;;\n'
        "esac\n"
        f"exit {code}\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    return bin_dir / "argv"


def test_manifest_loads_and_resolves_paths(tmp_path):
    agent = manifest.load(make_agent(tmp_path / "a"))
    assert agent.name == "demo"
    assert agent.harness == "tau"
    assert agent.context == ((tmp_path / "a" / "MISSION.md").resolve(),)
    assert agent.jobs["dream"]["prompt"] == "Dream."


@pytest.mark.parametrize("body, message", [
    ('name = "Bad Name"\n', "lowercase"),
    ('name = "x"\nharness = "nope"\n', "unknown harness"),
    ('name = "x"\ncolor = "red"\n', "unknown keys"),
    ('name = "x"\ncontext = ["missing.md"]\n', "context files not found"),
    ('name = "x"\n[jobs.dream]\nprompt = "Dream."\n', "schedule"),
])
def test_manifest_rejects_invalid(tmp_path, body, message):
    with pytest.raises(AgentError, match=message):
        manifest.load(make_agent(tmp_path / "a", body))


def test_registry_add_get_remove(tmp_path):
    folder = make_agent(tmp_path / "a")
    registry.add(folder)
    assert registry.get("demo").path == folder.resolve()
    registry.add(folder)  # same path again is fine
    with pytest.raises(AgentError, match="already registered"):
        registry.add(make_agent(tmp_path / "b"))
    registry.remove("demo")
    with pytest.raises(AgentError, match="unknown agent"):
        registry.get("demo")


def test_tau_commands(tmp_path):
    agent = manifest.load(make_agent(tmp_path / "a"))
    tau = harnesses.get("tau")
    base = ["tau", "--cwd", str(agent.path), "--provider", "openai-codex", "--model", "gpt-test",
            "--append-system-prompt", str(agent.context[0])]
    assert tau.chat(agent, ["-t", "high"]) == [*base, "-t", "high"]
    assert tau.run(agent, "s1", "task", []) == [
        *base, "-p", "--mode", "json", "--session-id", "s1", "task"]
    assert tau.resume(agent, "s1", None, []) == [*base, "--session", "s1"]
    assert tau.resume(agent, "s1", "more", []) == [
        *base, "--session", "s1", "-p", "--mode", "json", "more"]


def test_tau_final_text_is_last_assistant_text():
    output = "\n".join(json.dumps(e) for e in TAU_EVENTS) + "\nnot json\n"
    assert harnesses.get("tau").final_text(output) == "Hello there"


def test_unimplemented_harness():
    with pytest.raises(AgentError, match="isn't implemented yet"):
        harnesses.get("claude")


def test_run_records_and_resume_reuses_session(tmp_path, monkeypatch, capsys):
    argv_file = fake_tau(tmp_path / "bin", monkeypatch)
    registry.add(make_agent(tmp_path / "a"))

    assert cli.main(["run", "demo", "-p", "write a post", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["text"] == "Hello there"
    assert result["session_id"] == result["run_id"]
    first = runs.find("last")
    assert first["exit_code"] == 0 and first["mode"] == "run"
    assert Path(first["log"]).read_text().count("\n") == len(TAU_EVENTS)
    assert argv_file.read_text().splitlines()[-1] == "write a post"

    assert cli.main(["resume", first["run_id"][:8], "-p", "shorter"]) == 0
    assert capsys.readouterr().out == "Hello there\n"
    second = runs.find("last")
    assert second["resumed_from"] == first["run_id"]
    assert second["session_id"] == first["run_id"]
    sent = argv_file.read_text().splitlines()
    assert sent[sent.index("--session") + 1] == first["run_id"]

    assert cli.main(["runs", "demo"]) == 0
    table = capsys.readouterr().out
    assert first["run_id"][:8] in table and "resume" in table


def test_chat_records_the_session_it_created(tmp_path, monkeypatch, capsys):
    bin_dir = tmp_path / "bin"
    fake_tau(bin_dir, monkeypatch)
    folder = make_agent(tmp_path / "a").resolve()
    (bin_dir / "sessions").write_text(
        f"old-chat\tOld\tmodel\t{folder}\nother\tElsewhere\tmodel\t/somewhere/else\n")
    registry.add(folder)

    assert cli.main(["chat", "demo"]) == 0
    chat = runs.find("last")
    assert chat["mode"] == "chat" and chat["session_id"] == "new-chat"
    assert cli.main(["resume", "last", "--dry-run"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("--session new-chat")


def test_resume_without_session_fails(tmp_path, monkeypatch, capsys):
    runs.start("abc", agent="demo", harness="tau", session_id=None, mode="chat")
    runs.end("abc", 0)
    registry.add(make_agent(tmp_path / "a"))
    assert cli.main(["resume", "abc"]) == 1
    assert "no recorded session" in capsys.readouterr().err


def test_failed_run_reports_exit_code(tmp_path, monkeypatch, capsys):
    fake_tau(tmp_path / "bin", monkeypatch, code=3)
    registry.add(make_agent(tmp_path / "a"))
    assert cli.main(["run", "demo", "-p", "task"]) == 3
    assert runs.find("last")["exit_code"] == 3
    assert "exited with 3" in capsys.readouterr().err


def test_dry_run_and_passthrough(tmp_path, capsys):
    registry.add(make_agent(tmp_path / "a"))
    assert cli.main(["chat", "demo", "--dry-run", "--", "-t", "high"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("tau --cwd") and out.rstrip().endswith("-t high")
    assert runs.history() == []


def test_errors_are_one_line(tmp_path, capsys):
    assert cli.main(["run", "ghost", "-p", "x"]) == 1
    assert capsys.readouterr().err.startswith("agents: unknown agent 'ghost'")
