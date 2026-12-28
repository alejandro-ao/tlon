import json
import stat
import subprocess
from pathlib import Path

import pytest

from tlon import AgentError, cli, harnesses, manifest, registry, runs

TAU_EVENTS = [
    {"type": "agent_start"},
    {"type": "message_end", "message": {"role": "user", "content": "hi"}},
    {"type": "message_end",
     "message": {"role": "assistant", "content": [{"type": "text", "text": "draft"}],
                 "model": "gpt-test", "usage": {"totalTokens": 300, "cost": {"total": 0.0}}}},
    {"type": "message_end",
     "message": {"role": "assistant", "content": [
         {"type": "thinking", "thinking": "hmm"},
         {"type": "text", "text": "Hello "}, {"type": "text", "text": "there"}],
         "model": "gpt-test", "usage": {"totalTokens": 1200, "cost": {"total": 0.012}}}},
    {"type": "agent_settled"},
]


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


def fake_tau(bin_dir: Path, monkeypatch, code: int = 0, resume_code: int | None = None) -> Path:
    """A `tau` on PATH: records argv, prints sample events in print mode, and in TUI mode
    adds a session that `tau sessions` then lists (id, title, model, cwd)."""
    bin_dir.mkdir()
    script = bin_dir / "tau"
    events = "\n".join(json.dumps(e) for e in TAU_EVENTS)
    resumed = code if resume_code is None else resume_code
    script.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = sessions ]; then cat "{bin_dir}/sessions" 2>/dev/null; exit 0; fi\n'
        f'printf "%s\\n" "$@" > "{bin_dir}/argv"\n'
        'case " $* " in\n'
        f"  *' -p '*) cat <<'EOF'\n{events}\nEOF\n  ;;\n"
        f'  *) printf "new-chat\\tTitle\\tmodel\\t%s\\n" "$(pwd -P)" >> "{bin_dir}/sessions" ;;\n'
        "esac\n"
        f"case \" $* \" in *' --session '*) exit {resumed} ;; esac\n"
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
    ('name = "x"\n[jobs.d]\nschedule = "daily 07:00"\nprompt = "D."\nretries = 9\n', "retries"),
])
def test_manifest_rejects_invalid(tmp_path, body, message):
    with pytest.raises(AgentError, match=message):
        manifest.load(make_agent(tmp_path / "a", body))


def test_registry_add_get_remove(tmp_path):
    folder = make_agent(tmp_path / "a")
    registry.add(folder)
    assert registry.get("demo").path == folder.resolve()
    registry.add(folder)  # same path again is fine
    with pytest.raises(AgentError, match="already exists"):
        registry.add(make_agent(tmp_path / "b"))
    registry.remove("demo")
    with pytest.raises(AgentError, match="unknown agent"):
        registry.get("demo")


def test_tau_commands(tmp_path):
    agent = manifest.load(make_agent(tmp_path / "a"))
    tau = harnesses.get("tau")
    base = ["tau", "--cwd", str(agent.path), "--provider", "openai-codex", "--model", "gpt-test",
            "--append-system-prompt", str(agent.context[0]),
            "--append-system-prompt", str(harnesses.WORKSPACE_PROMPT)]
    assert tau.chat(agent, "ignored", ["-t", "high"]) == [*base, "-t", "high"]
    assert tau.run(agent, "s1", "task", []) == [
        *base, "-p", "--mode", "json", "--session-id", "s1", "task"]
    assert tau.resume(agent, "s1", None, []) == [*base, "--session", "s1"]
    assert tau.resume(agent, "s1", "more", []) == [
        *base, "--session", "s1", "-p", "--mode", "json", "more"]


def test_tau_final_text_is_last_assistant_text():
    output = "\n".join(json.dumps(e) for e in TAU_EVENTS) + "\nnot json\n"
    assert harnesses.get("tau").final_text(output) == "Hello there"


def with_skills(folder: Path, model_line: str) -> Path:
    """Give the demo manifest a skills folder and a model for another harness."""
    file = folder / "agent.toml"
    file.write_text(file.read_text()
                    .replace('tau = "openai-codex/gpt-test"', model_line)
                    .replace("context =", 'skills = ".agents/skills"\ncontext ='))
    return folder


def test_pi_commands(tmp_path):
    folder = make_agent(tmp_path / "a")
    (folder / ".agents" / "skills").mkdir(parents=True)
    agent = manifest.load(with_skills(folder, 'pi = "openai-codex/gpt-pi"'))
    pi = harnesses.get("pi")
    base = ["pi", "--model", "openai-codex/gpt-pi", "--append-system-prompt",
            str(agent.context[0]), "--append-system-prompt", str(harnesses.WORKSPACE_PROMPT),
            "--skill", str(agent.skills)]
    assert pi.presets_chat_session
    assert pi.chat(agent, "s1", []) == [*base, "--session-id", "s1"]
    assert pi.run(agent, "s1", "task", []) == [
        *base, "-p", "--mode", "json", "--session-id", "s1", "--", "task"]
    assert pi.resume(agent, "s1", "more", []) == [
        *base, "--session-id", "s1", "-p", "--mode", "json", "--", "more"]
    output = "\n".join(json.dumps(e) for e in TAU_EVENTS)
    assert pi.final_text(output) == "Hello there"


def test_claude_commands(tmp_path):
    folder = make_agent(tmp_path / "a")
    (folder / "AGENTS.md").write_text("Commit every change.")
    skills = folder / ".agents" / "skills"
    (skills / "hello").mkdir(parents=True)
    agent = manifest.load(with_skills(folder, 'claude = "sonnet"'))
    claude = harnesses.get("claude")

    cmd = claude.run(agent, "s1", "task", ["--effort", "high"])
    assert cmd[:5] == ["claude", "--permission-mode", "bypassPermissions", "--model", "sonnet"]
    context = cmd[cmd.index("--append-system-prompt") + 1]
    workspace = harnesses.WORKSPACE_PROMPT.read_text().strip()
    assert context == (
        f"# AGENTS.md\n\nCommit every change.\n\n# MISSION.md\n\nmission\n\n{workspace}")
    plugin = Path(cmd[cmd.index("--plugin-dir") + 1])
    assert json.loads((plugin / ".claude-plugin" / "plugin.json").read_text())["name"] == "demo"
    assert (plugin / "skills").resolve() == skills.resolve()
    assert cmd[-10:] == ["-p", "--output-format", "stream-json", "--verbose", "--session-id",
                         "s1", "--effort", "high", "--", "task"]
    assert claude.resume(agent, "s1", None, [])[-2:] == ["--resume", "s1"]
    assert claude.resume(agent, "s1", "more", [])[-2:] == ["--", "more"]
    assert claude.chat(agent, "s1", [])[-2:] == ["--session-id", "s1"]

    # A CLAUDE.md is read by Claude Code itself, so AGENTS.md isn't added.
    (folder / "CLAUDE.md").write_text("@AGENTS.md")
    cmd = claude.run(agent, "s1", "task", [])
    assert cmd[cmd.index("--append-system-prompt") + 1] == f"# MISSION.md\n\nmission\n\n{workspace}"

    events = [{"type": "system", "subtype": "init"},
              {"type": "assistant", "message": {"content": [{"type": "text", "text": "draft"}]}},
              {"type": "result", "subtype": "success", "result": "Done."}]
    assert claude.final_text("\n".join(json.dumps(e) for e in events)) == "Done."
    assert claude.final_text("\n".join(json.dumps(e) for e in events[:2])) == "draft"


def test_chat_with_preset_session(tmp_path, monkeypatch, capsys):
    fake_tau(tmp_path / "bin", monkeypatch)
    pi = tmp_path / "bin" / "pi"
    pi.write_text("#!/bin/sh\nexit 0\n")
    pi.chmod(0o755)
    registry.add(make_agent(tmp_path / "a"))
    assert cli.main(["chat", "demo", "--harness", "pi"]) == 0
    chat = runs.find("last")
    assert chat["harness"] == "pi" and chat["session_id"] == chat["run_id"]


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


@pytest.mark.parametrize("resume_code", [0, 3])
def test_failed_job_resumes_once(tmp_path, monkeypatch, capsys, resume_code):
    argv_file = fake_tau(tmp_path / "bin", monkeypatch, code=3, resume_code=resume_code)
    monkeypatch.setattr(cli, "RETRY_DELAY_SECONDS", 0)
    registry.add(make_agent(tmp_path / "a"))

    assert cli.main(["run", "demo", "--job", "dream", "-p", "Dream."]) == resume_code
    first, retry = runs.history()[-2:]
    assert first["exit_code"] == 3 and first["job"] == "dream"
    assert retry["retry"] and retry["job"] == "dream" and retry["exit_code"] == resume_code
    assert retry["resumed_from"] == first["run_id"] and retry["session_id"] == first["run_id"]
    # The failed run said a retry was coming, then which run it was.
    assert first["retry_at"] and first["retried_by"] == retry["run_id"]
    sent = argv_file.read_text().splitlines()
    assert sent[sent.index("--session") + 1] == first["run_id"]
    assert "exited with 3" in sent[-1]
    assert "resuming run" in capsys.readouterr().err
    assert cli.main(["runs"]) == 0
    assert "dream (retry)" in capsys.readouterr().out


def test_retries_default_and_override(tmp_path, monkeypatch):
    fake_tau(tmp_path / "bin", monkeypatch, code=3)
    monkeypatch.setattr(cli, "RETRY_DELAY_SECONDS", 0)
    registry.add(make_agent(tmp_path / "a"))
    assert cli.main(["run", "demo", "-p", "task"]) == 3
    assert len(runs.history()) == 1
    assert cli.main(["run", "demo", "--job", "dream", "--retries", "2", "-p", "x"]) == 3
    assert len(runs.history()) == 4


def test_dry_run_and_passthrough(tmp_path, capsys):
    registry.add(make_agent(tmp_path / "a"))
    assert cli.main(["chat", "demo", "--dry-run", "--", "-t", "high"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("tau --cwd") and out.rstrip().endswith("-t high")
    assert runs.history() == []


def test_errors_are_one_line(tmp_path, capsys):
    assert cli.main(["run", "ghost", "-p", "x"]) == 1
    assert capsys.readouterr().err.startswith("tlon: unknown agent 'ghost'")


def test_workspace_prompt_tells_agents_to_keep_files_in_their_folder():
    text = harnesses.WORKSPACE_PROMPT.read_text()
    assert "inside it" in text and "outputs/" in text and "relative to your folder" in text


def test_workspace_job_example_previews_without_installing(tmp_path, capsys, isolated):
    text = harnesses.WORKSPACE_PROMPT.read_text()
    example = text.split("```toml\n", 1)[1].split("```", 1)[0]
    registry.add(make_agent(tmp_path / "a", 'name = "demo"\n' + example))
    assert "tlon schedule --dry-run" in text and "all agents" in text
    assert cli.main(["schedule", "--dry-run"]) == 0
    assert "add: demo digest (daily 08:00)" in capsys.readouterr().out
    assert not isolated  # no launchctl calls


def test_workspace_prompt_can_be_turned_off(tmp_path):
    folder = make_agent(tmp_path / "a")
    toml = folder / "agent.toml"
    toml.write_text("workspace_prompt = false\n" + toml.read_text())
    before = sorted(p.name for p in folder.iterdir())
    agent = manifest.load(folder)
    assert not agent.workspace_prompt
    for name in ("tau", "pi"):
        cmd = harnesses.get(name).chat(agent, "s1", [])
        assert str(harnesses.WORKSPACE_PROMPT) not in cmd
        assert cmd.count("--append-system-prompt") == len(agent.context)
    context = harnesses.get("claude").run(agent, "s1", "task", [])
    assert context[context.index("--append-system-prompt") + 1] == "# MISSION.md\n\nmission"
    # Nothing is written to the agent's folder, CLAUDE.md included.
    assert sorted(p.name for p in folder.iterdir()) == before


def test_workspace_prompt_must_be_a_bool(tmp_path):
    folder = make_agent(tmp_path / "a")
    toml = folder / "agent.toml"
    toml.write_text('workspace_prompt = "no"\n' + toml.read_text())
    with pytest.raises(AgentError, match="workspace_prompt"):
        manifest.load(folder)


def test_workspace_prompt_reaches_every_command_and_writes_nothing(tmp_path, monkeypatch):
    folder = make_agent(tmp_path / "a")
    before = sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))
    agent = manifest.load(folder)
    prompt = str(harnesses.WORKSPACE_PROMPT)
    for name in ("tau", "pi"):
        harness = harnesses.get(name)
        for cmd in (harness.chat(agent, "s1", []), harness.run(agent, "s1", "task", []),
                    harness.resume(agent, "s1", "more", [])):
            assert cmd[cmd.index(prompt) - 1] == "--append-system-prompt"
    assert prompt in harnesses.get("tau").rpc(agent, "s1")
    assert sorted(str(p.relative_to(folder)) for p in folder.rglob("*")) == before

    # A file that isn't there is left out: Tau and pi would read the path as the prompt.
    monkeypatch.setattr(harnesses, "WORKSPACE_PROMPT", tmp_path / "gone.md")
    assert str(tmp_path / "gone.md") not in harnesses.get("tau").chat(agent, "s1", [])
    assert "--append-system-prompt" not in harnesses.get("claude").chat(
        manifest.load(make_agent(tmp_path / "b", 'name = "bare"\n')), "s1", [])


def test_claude_agent_with_no_context_gets_only_the_workspace_prompt(tmp_path):
    agent = manifest.load(make_agent(tmp_path / "a", 'name = "bare"\n'))
    cmd = harnesses.get("claude").chat(agent, "s1", [])
    assert cmd[cmd.index("--append-system-prompt") + 1] == (
        harnesses.WORKSPACE_PROMPT.read_text().strip())


def test_prepare_makes_an_ignored_outputs_folder_once(tmp_path):
    folder = make_agent(tmp_path / "a")
    subprocess.run(["git", "init", "-q", str(folder)], check=True)
    agent = manifest.load(folder)
    harnesses.prepare(agent)
    (folder / "outputs" / "plot.png").write_bytes(b"png")
    ignored = subprocess.run(["git", "-C", str(folder), "check-ignore", "-q",
                              "outputs/plot.png"])
    assert ignored.returncode == 0
    status = subprocess.run(["git", "-C", str(folder), "status", "--porcelain"],
                            capture_output=True, text=True, check=True).stdout
    assert "outputs" not in status

    # An outputs/ that's there is left alone, its .gitignore deleted on purpose included.
    (folder / "outputs" / ".gitignore").unlink()
    harnesses.prepare(agent)
    assert not (folder / "outputs" / ".gitignore").exists()


def test_prepare_leaves_the_folder_alone_when_off_or_taken(tmp_path):
    folder = make_agent(tmp_path / "a")
    toml = folder / "agent.toml"
    toml.write_text("workspace_prompt = false\n" + toml.read_text())
    harnesses.prepare(manifest.load(folder))
    assert not (folder / "outputs").exists()

    other = make_agent(tmp_path / "b")
    (other / "outputs").write_text("a file, not a folder")
    harnesses.prepare(manifest.load(other))  # no error
    assert (other / "outputs").read_text() == "a file, not a folder"
