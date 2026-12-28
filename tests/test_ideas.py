"""An agent's ideas: who is asked to leave them, what tlon takes from the agent's file, the
"New ideas" run and where it doesn't show, the ready-made ones, and the routes. The harnesses
are fakes: a script on PATH that notes its arguments and does what a test says."""

import json
import os
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.test_actions import call, chats, finished  # noqa: F401
from tests.test_changes import git
from tests.test_cli import TAU_EVENTS
from tests.test_remote import here, mac, on, send  # noqa: F401
from tests.test_threads import assistant, chain, result, user
from tests.test_threads import call as tool
from tlon import (
    AgentError,
    agenthome,
    cli,
    create,
    harnesses,
    ideas,
    manifest,
    mentions,
    paths,
    registry,
    runs,
    search,
    server,
    status,
    threads,
)

GOOD = [{"prompt": "Plan next week's posts", "reason": "Nothing is scheduled after Thursday."},
        {"prompt": "Show me which file was missing", "reason": ""}]
JOB = '\n[jobs.posts]\nschedule = "daily 09:00"\nprompt = "Write a post."\n'
CLAUDE_EVENTS = [
    {"type": "assistant", "message": {"model": "sonnet", "content": [
        {"type": "text", "text": "Hello"}]}},
    {"type": "result", "result": "Hello", "usage": {"output_tokens": 1500}}]


class World:
    """An agent in a new tlon home, and fake harnesses that do what `does` says (shell)."""

    def __init__(self, tmp_path, monkeypatch):
        self.agent, _ = create.create("demo", mission="Write posts.", dream=False)
        self.root, self.bin = self.agent.path, tmp_path / "bin"
        self.file = self.root / ".tlon" / "ideas.json"
        self.bin.mkdir()
        for name in harnesses.NAMES:
            events = CLAUDE_EVENTS if name == "claude" else TAU_EVENTS
            (self.bin / f"{name}.jsonl").write_text(
                "".join(json.dumps(e) + "\n" for e in events))
            script = self.bin / name
            script.write_text(
                f'#!/bin/sh\nbin="{self.bin}"\n'
                'for a in "$@"; do printf "%s\\0" "$a"; done >> "$bin/argv"\n'
                'printf "\\1" >> "$bin/argv"\n'
                f'cat "$bin/{name}.jsonl"\n'
                '[ -f "$bin/ideas.json" ] && cp "$bin/ideas.json" .tlon/ideas.json\n'
                '[ -f "$bin/do" ] && . "$bin/do"\nexit 0\n')
            script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{self.bin}:/usr/bin:/bin")
        monkeypatch.setattr(cli, "RETRY_DELAY_SECONDS", 0)
        self.toml(JOB)

    def toml(self, extra: str = "", top: str = "") -> manifest.Agent:
        file = self.root / "agent.toml"
        file.write_text(top + file.read_text() + extra)
        git(paths.home(), "add", "-A")
        git(paths.home(), "commit", "-q", "--allow-empty", "-m", "demo: settings")
        self.agent = registry.get("demo")
        return self.agent

    def writes(self, content) -> None:
        """What the harness writes to `.tlon/ideas.json`."""
        text = content if isinstance(content, str) else json.dumps(content)
        (self.bin / "ideas.json").write_text(text)

    def does(self, shell: str) -> None:
        (self.bin / "do").write_text(shell + "\n")

    def argv(self) -> list[list[str]]:
        """The arguments of each harness started so far."""
        file = self.bin / "argv"
        found = file.read_text().split("\1")[:-1] if file.exists() else []
        return [one.split("\0")[:-1] for one in found]

    def view(self, now: datetime | None = None) -> dict:
        return ideas.view(registry.get("demo"), now)

    def prompts(self) -> list[str]:
        return [i["prompt"] for i in self.view()["items"]]

    def session(self, session_id: str, *items) -> None:
        folder = Path(os.environ["HOME"]) / ".tau" / "sessions" / "proj"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{session_id}.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in chain(*items)))


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def job(*args: str) -> int:
    return cli.main(["run", "demo", "--job", "posts", *args])


def new(*args: str) -> int:
    return cli.main(["run", "demo", "--ideas", *args])


# Who is asked


@pytest.mark.parametrize("name", harnesses.NAMES)
def test_only_a_jobs_run_and_its_retries_get_the_instruction(world, name, capsys):
    text = harnesses.IDEAS_PROMPT.read_text().strip()
    harness, agent = harnesses.get(name), world.agent

    def asked(cmd: list[str]) -> bool:
        """The instruction is in a command, once, as this harness takes it."""
        given = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--append-system-prompt"]
        hits = [g for g in given if g == str(harnesses.IDEAS_PROMPT) or text in g]
        assert len(hits) <= 1
        assert name != "claude" or len(given) == 1  # Claude Code keeps only the last one
        return bool(hits)

    assert asked(harness.run(agent, "s", "task", [], ideas=True))
    assert asked(harness.resume(agent, "s", "more", [], ideas=True))
    plain = [harness.run(agent, "s", "task", []), harness.resume(agent, "s", "more", []),
             harness.resume(agent, "s", None, []), harness.chat(agent, "s", []),
             harness.rpc(agent, "s") or []]
    assert not any(asked(cmd) for cmd in plain)
    # With the switch off, a job's command is the one it was before ideas existed.
    off = world.toml(top="ideas = false\n")
    assert harness.run(off, "s", "task", [], ideas=True) == plain[0]
    assert harness.resume(off, "s", "more", [], ideas=True) == plain[1]


@pytest.mark.parametrize("name", harnesses.NAMES)
def test_what_the_cli_really_starts(world, name, capfd):
    text = harnesses.IDEAS_PROMPT.read_text().strip()
    harness = ["--harness", name]
    world.does("exit 3")
    assert job(*harness, "--retries", "1") == 3
    assert cli.main(["run", "demo", "-p", "Hi", *harness]) == 3
    assert cli.main(["run", "demo", "-p", "Hi", "--job", "posts", "--retries", "0", *harness]) == 3
    assert cli.main(["resume", "last", "-p", "More"]) == 3
    asked = [any(a == str(harnesses.IDEAS_PROMPT) or text in a for a in argv)
             for argv in world.argv()]
    assert asked == [True, True, False, False, False]
    assert cli.main(["retry", runs.history()[0]["run_id"]]) == 3  # the job again, as it is now
    assert any(a == str(harnesses.IDEAS_PROMPT) or text in a for a in world.argv()[5])


def test_a_dry_run_makes_nothing(world, capsys):
    assert job("--dry-run") == 0 and new("--dry-run") == 0
    assert not (world.root / ".tlon").exists() and runs.history(ideas=True) == []


def test_the_instruction_says_what_it_must():
    text = harnesses.IDEAS_PROMPT.read_text()
    for words in ("`.tlon/ideas.json`", '"prompt"', '"reason"', "at most 3", "`[]`", "120", "140",
                  "very last step", "Never do any", "Don't mention", "private figures"):
        assert words in text, words
    example = json.loads(text.split("```json\n")[1].split("```")[0])
    assert ideas._parse(json.dumps(example).encode())[0]["reason"] == example[0]["reason"]


def test_the_switch_must_be_a_bool(world):
    with pytest.raises(AgentError, match="`ideas` must be true or false"):
        manifest.load(world.root, text='name = "demo"\nideas = "no"\n')


# What tlon takes from the agent's file


def test_a_job_leaves_ideas_and_no_trace(world, capfd):
    world.writes(GOOD)
    assert job() == 0
    assert capfd.readouterr().out == "Hello there\n"
    found = world.view()
    assert found["on"] and not found["making"] and found["error"] is None
    assert found["source"] == "agent" and datetime.fromisoformat(found["at"])
    assert [{k: i[k] for k in ("prompt", "reason")} for i in found["items"]] == GOOD
    assert all(ideas.ID.fullmatch(i["id"]) for i in found["items"])
    assert not world.file.exists()
    assert (world.root / ".tlon" / ".gitignore").read_text().endswith("*\n")
    assert status.git_status(world.root)["uncommitted"] == []
    assert not any(".tlon/" in f.removeprefix("agents/")  # so `tlon remove` doesn't mind it
                   for f in registry.uncommitted("demo"))
    assert paths.cache_dir() / "ideas.json" in paths.cache_dir().iterdir()


def test_new_ones_replace_the_old_ones_and_none_is_an_answer(world, capfd):
    world.writes(GOOD)
    job()
    world.writes(GOOD[1:])
    job()
    assert world.prompts() == [GOOD[1]["prompt"]]
    world.writes([])
    assert job() == 0
    assert world.view()["source"] == "ready"  # nothing of its own to show


def test_a_failed_run_keeps_the_old_ones_and_its_retry_can_leave_new_ones(world, capfd):
    world.writes(GOOD)
    job()
    world.writes([{"prompt": "Half done"}])
    world.does("exit 3")
    assert job("--retries", "0") == 3
    assert world.prompts() == [i["prompt"] for i in GOOD] and not world.file.exists()
    world.does('case " $* " in *" --session "*) exit 0 ;; esac\nexit 3')
    assert job("--retries", "1") == 0
    assert world.prompts() == ["Half done"]


BIG = json.dumps([{"prompt": "Big", "reason": "x" * ideas.SIZE_LIMIT}])


@pytest.mark.parametrize("content", [
    "", "not json", "{}", '"text"', "null", '[1, "two", null, {}]', '[{"prompt": ""}]',
    '[{"prompt": 7}]', '[{"prompt": "a", "reason": 7}]', '[{"prompt": "two\\nlines"}]',
    '[{"prompt": "a\\u0007b"}]', '[{"prompt": "a", "reason": "\\u001b[31mred"}]',
    '[{"prompt": "a\\u202eb"}]', '[{"prompt": "a\\ud800"}]', '[{"prompt": "a\\u2028b"}]',
    json.dumps([{"prompt": "x" * 121}]), BIG, "[" * 9000,
])
def test_a_bad_file_changes_nothing(world, capfd, content):
    world.writes(GOOD)
    job()
    before = capfd.readouterr().out
    world.writes(content)
    assert job() == 0 and capfd.readouterr().out == before
    assert world.prompts() == [i["prompt"] for i in GOOD]
    assert not world.file.exists()


def test_no_file_changes_nothing(world, capfd):
    world.writes(GOOD)
    job()
    (world.bin / "ideas.json").unlink()
    assert job() == 0
    assert world.prompts() == [i["prompt"] for i in GOOD]


def test_only_the_good_ones_are_kept(world, capfd):
    world.writes([{"prompt": "  First  ", "reason": "y" * 200, "more": 1}, {"prompt": "x" * 121},
                  "text", {"prompt": "first."}, {"prompt": "Second"},
                  {"prompt": "Third", "reason": None}, {"prompt": "Fourth"}])
    assert job() == 0
    first, second, third = world.view()["items"]
    assert first["prompt"] == "First" and first["reason"] == "y" * 139 + "…"
    assert (second["prompt"], third["prompt"], third["reason"]) == ("Second", "Third", "")


def test_a_leftover_is_cleared_first(world, capfd):
    ideas.prepare(world.agent)
    world.file.write_text(json.dumps(GOOD))
    assert job() == 0
    assert world.view()["source"] == "ready" and not world.file.exists()


def test_links_are_never_followed(world, tmp_path, capfd):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "ideas.json").write_text(json.dumps(GOOD))
    # `.tlon` is a link: nothing is made, read or removed through it.
    (world.root / ".tlon").symlink_to(outside)
    assert job() == 0
    assert sorted(f.name for f in outside.iterdir()) == ["ideas.json"]
    assert world.view()["source"] == "ready"
    # The file is a link, or another file's second name: not read; only that name goes.
    (world.root / ".tlon").unlink()
    for link in ("ln -s", "ln"):
        world.does(f'{link} "{outside}/ideas.json" .tlon/ideas.json')
        assert job() == 0
        assert world.view()["source"] == "ready" and not os.path.lexists(world.file)
    assert json.loads((outside / "ideas.json").read_text()) == GOOD


def test_odd_files_in_its_place(world, capfd):
    world.does("mkfifo .tlon/ideas.json")  # reading it would wait forever
    assert job() == 0 and not world.file.exists()
    world.does("mkdir .tlon/ideas.json")
    assert job() == 0 and job() == 0
    assert world.view()["source"] == "ready"
    world.file.rmdir()
    (world.root / ".tlon" / ".gitignore").write_text("mine\n")
    world.does("")
    job()
    assert (world.root / ".tlon" / ".gitignore").read_text() == "mine\n"


def test_a_store_that_cannot_be_written_never_fails_a_run(world, monkeypatch, capfd):
    def broken(data):
        raise OSError("disk full")

    monkeypatch.setattr(ideas, "_write", broken)
    world.writes(GOOD)
    assert job() == 0 and "disk full" not in "".join(capfd.readouterr())


def test_off_means_off(world, capfd):
    world.writes(GOOD)
    job()
    world.toml(top="ideas = false\n")
    assert world.view() == {"on": False, "making": False, "error": None, "source": "ready",
                            "at": None, "items": []}
    assert job() == 0 and world.file.exists()  # nobody looked
    capfd.readouterr()
    assert new() == 1 and "ideas are off" in capfd.readouterr().err


# What tlon keeps


def test_a_broken_store_reads_as_none(world, capfd):
    store = paths.cache_dir() / "ideas.json"
    for text in ("", "[]", '{"demo": 3}', '{"demo": {"at": 1, "items": 2, "used": 3}}',
                 '{"demo": {"at": "soon", "items": [1], "used": [2]}}', "[" * 9000):
        store.write_text(text)
        assert world.view()["source"] == "ready"
    world.writes(GOOD)
    job()
    assert len(world.view()["items"]) == 2


def test_ideas_go_after_a_week(world, capfd):
    world.writes(GOOD)
    job()
    now = datetime.now(UTC)
    assert world.view(now + timedelta(days=6, hours=23))["source"] == "agent"
    assert world.view(now + timedelta(days=7, minutes=1))["source"] == "ready"


def test_a_used_one_stays_away(world, capfd):
    world.writes(GOOD)
    job()
    first = world.view()["items"][0]["id"]
    ideas.use("demo", first)
    assert world.prompts() == [GOOD[1]["prompt"]]
    world.writes([{"prompt": "plan  next week's POSTS."}, {"prompt": "Something else"}])
    job()
    assert world.prompts() == ["Something else"]
    for n in range(ideas.USED):  # only so many are remembered
        ideas.use("demo", f"{n:08x}")
    assert len(world.prompts()) == 2
    ideas.use("demo", "../../etc")  # not an id: nothing to remember
    assert "etc" not in (paths.cache_dir() / "ideas.json").read_text()


def test_writers_at_once_lose_nothing(world):
    script = ("import sys; from tlon import ideas\n"
              "for n in range(20): ideas.use(sys.argv[1], f'{n:08x}')\n")
    names = [f"agent-{n}" for n in range(4)]
    started = [subprocess.Popen([sys.executable, "-c", script, name]) for name in names]
    own = [threading.Thread(target=lambda n=n: [ideas.use(f"own-{n}", f"{i:08x}")
                                                for i in range(20)]) for n in range(3)]
    for t in own:
        t.start()
    for t in own:
        t.join()
    assert [p.wait() for p in started] == [0] * 4
    data = json.loads((paths.cache_dir() / "ideas.json").read_text())
    assert {name: len(data[name]["used"]) for name in data} == dict.fromkeys(
        [*names, "own-0", "own-1", "own-2"], 20)


def test_removing_an_agent_forgets_its_ideas(world, capfd):
    world.writes(GOOD)
    job()
    assert cli.main(["remove", "demo", "--yes", "--force"]) == 0, capfd.readouterr().err
    assert json.loads((paths.cache_dir() / "ideas.json").read_text()) == {}


# The "New ideas" run


def test_a_new_ideas_run(world, capfd):
    world.toml(top='thinking = "high"\n')
    world.writes(GOOD)
    assert new() == 0
    out, err = capfd.readouterr()
    assert GOOD[0]["prompt"] in out and GOOD[0]["reason"] in out and err == ""
    assert world.view()["source"] == "agent"
    argv = world.argv()[0]
    assert argv[argv.index("--thinking") + 1] == "low" and argv.count("--thinking") == 1
    assert argv[-1] == ideas.run_prompt() and "Change nothing else" in argv[-1]
    assert str(harnesses.IDEAS_PROMPT) not in argv  # it's in the prompt
    run = runs.history(ideas=True)[-1]
    assert (run["mode"], run["exit_code"], run.get("job")) == ("ideas", 0, None)
    assert run["usage"]["tokens"] == 1500 and "error" not in run


@pytest.mark.parametrize("name", ["pi", "claude"])
def test_a_new_ideas_run_on_the_other_harnesses(world, name, capfd):
    world.writes(GOOD)
    assert new("--harness", name) == 0
    assert "--thinking" not in world.argv()[0]
    assert runs.history(ideas=True)[-1]["usage"]["tokens"] == 1500


def test_why_it_failed(world, capfd):
    def error() -> str:
        return world.view()["error"]

    assert new() == 1  # it wrote no file
    assert "without leaving any ideas" in error()
    world.writes("nope")
    assert new() == 1 and "without leaving any ideas" in error()
    world.does('echo "some noise" >&2; echo "Not signed in: run /login" >&2; exit 4')
    assert new() == 4 and error() == "Not signed in: run /login"
    assert "Not signed in" in capfd.readouterr().err
    failed = {"type": "message_end", "message": {"role": "assistant", "content": [],
              "stopReason": "error", "errorMessage": "Rate\tlimited " + "x" * 300 + "\nmore"}}
    world.does(f"cat <<'EOF'\n{json.dumps(failed)}\nEOF\nexit 5")
    assert new() == 5 and error().startswith("Rate limited x")
    assert len(error()) == ideas.ERROR_LIMIT and "\n" not in error()
    world.does("exit 6")
    assert new() == 6 and error() == "tau exited with 6"
    world.writes([])  # nothing good is an answer
    world.does("")
    assert new() == 0 and error() is None


def box(*lines: str) -> str:
    """A usage error as Tau 0.5 prints it."""
    return "\n".join(["Usage: tau [OPTIONS] [prompt_args]... COMMAND [ARGS]...",
                      "Try 'tau --help' for help.", "╭─ Error " + "─" * 69 + "╮",
                      *(f"│ {line:<76} │" for line in lines), "╰" + "─" * 78 + "╯", ""])


def refuses(world, wanted: str, *lines: str) -> None:
    """Tau stops at once, before any output, when its arguments have `wanted`; its session is
    made by then, and Tau takes each session id once."""
    script = world.bin / "tau"
    (world.bin / "box").write_text(box(*lines))
    head, rest = script.read_text().split('cat "$bin/tau.jsonl"\n')
    head += ('id=$(printf "%s\\n" "$@" | grep -A1 "^--session-id$" | tail -1)\n'
             'if [ -e "$bin/$id" ]; then echo "Session already exists" >&2; exit 2; fi\n'
             'touch "$bin/$id"\n')
    script.write_text(f'{head}case " $* " in *" {wanted} "*) cat "$bin/box" >&2; exit 2 ;; esac\n'
                      f'cat "$bin/tau.jsonl"\n{rest}')


def test_a_model_without_thinking_levels(world, capfd):
    world.toml(top='thinking = "high"\n')
    refuses(world, "--thinking", "Invalid value: Thinking modes are unavailable for mock:m1")
    world.writes(GOOD)
    assert new() == 0 and world.view()["source"] == "agent"
    first, second = world.argv()
    at = first.index("--thinking")
    run, = runs.history(ideas=True)  # one run, with nothing of the first try in it
    assert run["session_id"] != run["run_id"] and first[at + 1] == "low"
    assert second == [run["session_id"] if a == run["run_id"] else a
                      for a in first[:at] + first[at + 2:]]
    assert run["exit_code"] == 0 and run["usage"]["tokens"] == 1500 and "error" not in run
    assert "unavailable" not in capfd.readouterr().err


def test_an_error_in_a_box_reads_as_its_sentence(world, capfd):
    refuses(world, "-p", "Invalid value: Unknown provider mock: add it in Tau's settings, or pick",
            "another one")
    assert new() == 2 and len(world.argv()) == 2  # tried once more, not forever
    assert world.view()["error"] == ("Invalid value: Unknown provider mock: add it in Tau's "
                                     "settings, or pick another one")
    world.does('printf "╰──╯\\n\\n" >&2; exit 4')  # nothing to read in it
    script = world.bin / "tau"
    script.write_text(script.read_text().replace("exit 2", ":"))
    (world.bin / "box").write_text("")
    assert new() == 4 and world.view()["error"] == "tau exited with 4"


def test_only_a_refusal_to_start_is_tried_again(world, capfd):
    world.does("exit 2")  # after some output: it did start
    assert new() == 2 and len(world.argv()) == 1


def test_both_tries_share_the_five_minutes(world, monkeypatch, capfd):
    limits = []

    def limited(cmd, limit, **options):
        limits.append(limit)
        time.sleep(0.2)
        return 2 if "--thinking" in cmd else None

    monkeypatch.setattr(cli, "_limited", limited)
    assert new() == 124 and "so it was stopped" in world.view()["error"]
    assert limits[0] == 300 and 290 < limits[1] <= 299.8


def test_a_job_that_leaves_ideas_makes_up_for_a_failed_run(world, capfd):
    world.does("exit 4")
    new()
    assert world.view()["error"]
    world.does("")
    world.writes(GOOD)
    job()
    assert world.view()["error"] is None


def test_a_harness_that_is_not_there(world, capfd):
    (world.bin / "tau").unlink()
    assert new() == 127 and world.view()["error"] == "tau not found on PATH"


def test_it_is_stopped_with_everything_it_started(world, monkeypatch, capfd):
    monkeypatch.setattr(ideas, "TIMEOUT", 3)
    monkeypatch.setattr(cli, "STOP_SECONDS", 0.5)
    world.does('trap "" TERM\nsleep 60 & echo $! > "$bin/child"\n'
               'echo $$ > "$bin/self"\nwhile :; do sleep 0.1; done')
    bystander = subprocess.Popen(["sleep", "60"])
    began = time.monotonic()
    assert new() == 124 and time.monotonic() - began < 10
    assert "so it was stopped" in world.view()["error"] and not world.view()["making"]
    deadline = time.monotonic() + 5
    for name in ("self", "child"):
        pid = int((world.bin / name).read_text())
        while runs.process_start(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert runs.process_start(pid) is None
    assert bystander.poll() is None
    bystander.kill()
    bystander.wait()


def test_the_limit_is_five_minutes():
    assert ideas.TIMEOUT == 300


def test_one_at_a_time_and_a_dead_one_does_not_count(world, capfd):
    gone = subprocess.Popen(["true"])
    gone.wait()
    runs.start("mine", agent="demo", harness="tau", session_id="mine", mode="ideas")
    assert world.view()["making"] and world.view()["error"] is None
    assert new() == 1 and "already looking" in capfd.readouterr().err
    runs.note("mine", pid=gone.pid)  # its process died, or the machine restarted
    found = world.view()
    assert not found["making"] and found["error"] == "It stopped before it was done."
    world.writes(GOOD)
    assert new() == 0 and world.view()["error"] is None


@pytest.mark.parametrize("args", [["-p", "Hi"], ["--job", "posts"], ["--retries", "1"]])
def test_it_takes_no_task(world, args, capfd):
    assert new(*args) == 1 and "a run of its own" in capfd.readouterr().err


# Where it doesn't show


def test_a_new_ideas_run_shows_nowhere_but_in_the_history(world, capfd):
    before = status.collect("demo")["agents"][0]
    world.does("exit 4")
    new()
    run = runs.history(ideas=True)[-1]
    world.session(run["run_id"], (0, user("quokka")), (1, assistant(
        {"type": "text", "text": "quokka"}, stop="stop")))
    assert runs.history() == []
    agent = status.collect("demo")["agents"][0]
    assert (agent["health"], agent["problems"]) == (before["health"], before["problems"])
    assert agent["last_run"] is None and agent["recent_runs"] == []
    assert agent["week"] == {"runs": 0, "failed": 0, "tokens": 1500, "cost_usd": 0.012}
    assert server.agent_threads("demo") == [] and server.agent_runs("demo") == []
    assert search.search("quokka")["results"] == []
    page = agenthome.page("demo", world.root)
    assert (page["conversations"], page["did"], page["made"]) == (0, [], [])
    assert page["ideas"]["error"]
    with pytest.raises(server.NotFound):
        server.thread(run["run_id"])
    capfd.readouterr()
    for args in (["resume", "last", "-p", "x"], ["retry", "last"]):
        assert cli.main(args) == 1 and "no runs recorded" in capfd.readouterr().err
    assert cli.main(["resume", run["run_id"], "-p", "x"]) == 1
    assert "only asked for ideas" in capfd.readouterr().err
    assert cli.main(["runs"]) == 0 and "ideas" in capfd.readouterr().out


def test_a_chat_in_the_terminal_does_not_take_its_session(world, monkeypatch, capfd):
    def sessions(self, agent):
        return ["ideas-1", "chat-1"] if world.argv() else []

    monkeypatch.setattr(harnesses.Tau, "sessions", sessions)
    runs.start("ideas-1", agent="demo", harness="tau", session_id="ideas-1", mode="ideas")
    assert cli.main(["chat", "demo"]) == 0
    assert [r["session_id"] for r in runs.history()] == ["chat-1"]


def test_one_that_is_going_does_not_make_the_agent_busy(world, call):  # noqa: F811
    runs.start("mine", agent="demo", harness="tau", session_id="mine", mode="ideas")
    assert status.collect("demo")["agents"][0]["health"] != "running"
    code, data = call("POST", "/agents/demo/jobs/posts/run", {})
    assert code == 202 and finished(data["run_id"])["exit_code"] == 0


def test_the_file_is_not_one_the_agent_changed(world):
    path = str(world.root / ".tlon" / "ideas.json")
    steps = [user("Go"), assistant(tool("a", "write", path=path, content="[]")),
             result("a", "write", "ok"),
             assistant(tool("b", "write", path="./.tlon/ideas.json", content="[]")),
             result("b", "write", "ok"),
             assistant(tool("c", "write", path="posts/one.md", content="x")),
             result("c", "write", "ok"), assistant({"type": "text", "text": "Done"}, stop="stop")]
    text = "".join(json.dumps(e) + "\n" for e in chain(*enumerate(steps)))
    turn = threads.turns(harnesses.get("tau").messages(text), world.root)[0]
    assert [f["path"] for f in turn["files"]] == ["posts/one.md"]
    (world.root / ".tlon").mkdir()
    world.file.write_text("[]")
    assert ".tlon" not in json.dumps(mentions.search(world.root, "ideas"))


# Ready-made ones


def test_a_new_agent_offers_an_interview(world, capfd):
    create.create("fresh", dream=False)
    found = ideas.view(registry.get("fresh"))
    assert found["source"] == "ready" and found["at"] is None and len(found["items"]) == 3
    assert found["items"][0] == {
        "id": found["items"][0]["id"], "prompt": "Interview me about what you should do",
        "reason": "Five short questions, then I write my mission."}
    ideas.use("fresh", found["items"][0]["id"])
    again = ideas.view(registry.get("fresh"))["items"]
    assert again == found["items"][1:]  # the same ids each time


def test_ready_made_ones_come_from_facts(world, capfd):
    # A job that never ran, all in git, no skills: only the one that always holds.
    always, = world.view()["items"]
    assert (always["prompt"], always["reason"]) == (
        "Suggest three things you could do for me this week",
        "Based on my mission and what I know so far.")
    world.does("exit 3")
    job("--retries", "0")
    (world.root / "draft.md").write_text("x")
    found = world.view()["items"]
    assert [i["prompt"] for i in found] == [
        "Find out why your posts job failed, and how to fix it",
        "Go through your changes that aren't in git, and commit the ones to keep"]
    assert found[1]["reason"] == "1 file has changes that aren't committed."
    world.does("")
    job()
    assert "Sum up what your last posts job did" in world.prompts()
    assert not any("failed" in p for p in world.prompts())
    skill = world.root / "skills" / "charts"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: charts\n---\n")
    file = world.root / "agent.toml"
    file.write_text(file.read_text().replace(JOB, "").replace(
        'skills = ".agents/skills"', 'skills = "skills"'))
    git(paths.home(), "add", "-A")
    git(paths.home(), "commit", "-q", "-m", "demo: a skill")
    assert world.prompts() == ["Suggest a job you could do for me on a schedule",
                               "Show me what your charts skill is good for"]


def test_the_one_that_always_holds_can_be_used_too(world):
    ideas.use("demo", world.view()["items"][0]["id"])
    assert world.prompts() == []
    (world.root / "MISSION.md").unlink()
    git(paths.home(), "commit", "-q", "-a", "-m", "demo: no mission file")
    paths.cache_dir().joinpath("ideas.json").unlink()
    file = world.root / "agent.toml"
    file.write_text(file.read_text().replace('"MISSION.md", ', ""))
    git(paths.home(), "commit", "-q", "-a", "-m", "demo: context")
    assert world.view()["items"][0]["reason"] == "Based on what I know so far."


def test_every_ready_made_one_can_be_shown(world, monkeypatch):
    seen = []
    monkeypatch.setattr(ideas, "_check", lambda entry: seen.append(entry))
    ideas.ready(world.agent, [], datetime.now(UTC), [])
    monkeypatch.undo()
    assert all(ideas._check(entry) for entry in seen)


# Routes


def test_the_routes(world, call):  # noqa: F811
    world.writes(GOOD)
    code, page = call("GET", "/agents/demo/home")
    assert code == 200 and page["ideas"]["on"] and page["ideas"]["source"] == "ready"
    code, data = call("POST", "/agents/demo/ideas", {})
    assert code == 202 and data["making"] and data["error"] is None and set(data) == {
        "on", "making", "error", "source", "at", "items"}
    until_done()
    found = call("GET", "/agents/demo/home")[1]["ideas"]
    assert (found["making"], found["source"], len(found["items"])) == (False, "agent", 2)
    for _ in range(2):  # one that's gone already is fine
        code, data = call("POST", f"/agents/demo/ideas/{found['items'][0]['id']}/used", {})
        assert code == 200 and [i["prompt"] for i in data["items"]] == [GOOD[1]["prompt"]]
    assert call("POST", "/agents/demo/ideas/nonsense/used", {})[0] == 200
    assert call("POST", "/agents/nobody/ideas", {})[0] == 404
    assert call("POST", "/agents/nobody/ideas/00000000/used", {})[0] == 404


def until_done() -> dict:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        run = runs.history(ideas=True)[-1]
        if "exit_code" in run:
            return run
        time.sleep(0.05)
    raise AssertionError("it didn't end")


def test_the_route_refuses_a_second_one_and_an_agent_that_is_off(world, call):  # noqa: F811
    runs.start("mine", agent="demo", harness="tau", session_id="mine", mode="ideas")
    code, data = call("POST", "/agents/demo/ideas", {})
    assert (code, data["reason"]) == (409, "busy")
    assert call("GET", "/agents/demo/home")[1]["ideas"]["making"]
    runs.end("mine", 0)
    world.toml(top="ideas = false\n")
    code, data = call("POST", "/agents/demo/ideas", {})
    assert (code, data["reason"]) == (409, "off")


def test_two_requests_at_once_start_one(world, call):  # noqa: F811
    world.does("sleep 1")
    codes = []
    both = [threading.Thread(target=lambda: codes.append(
        call("POST", "/agents/demo/ideas", {})[0])) for _ in range(2)]
    for t in both:
        t.start()
    for t in both:
        t.join()
    assert sorted(codes) == [202, 409]
    until_done()


def test_an_error_names_no_folders(world, call):  # noqa: F811
    world.does(f'echo "can\'t read {world.root}/x, try /login" >&2; exit 4')
    call("POST", "/agents/demo/ideas", {})
    until_done()
    assert call("GET", "/agents/demo/home")[1]["ideas"]["error"] \
        == "can't read demo/x, try /login"


def test_the_part_is_null_when_it_cannot_be_worked_out(world, call, monkeypatch):  # noqa: F811
    def broken(*args):
        raise RuntimeError

    monkeypatch.setattr(ideas, "view", broken)
    code, page = call("GET", "/agents/demo/home")
    assert code == 200 and page["ideas"] is None and page["did"] == []


def test_a_paired_phone_may_use_both(world, on):  # noqa: F811
    _, token = on.pair()
    world.writes(GOOD)
    code, data, _ = send(on.port, "POST", "/api/v1/agents/demo/ideas", token, {})
    assert code == 202 and data["making"]
    until_done()
    idea = world.view()["items"][0]["id"]
    code, data, _ = send(on.port, "POST", f"/api/v1/agents/demo/ideas/{idea}/used", token, {})
    assert code == 200 and len(data["items"]) == 1
    assert send(on.port, "POST", "/api/v1/agents/demo/ideas", None, {})[0] == 401


@pytest.mark.parametrize("harness", ["tau", "claude"])
def test_the_setting(world, call, harness):  # noqa: F811
    file = world.root / "agent.toml"
    file.write_text(file.read_text().replace('harness = "tau"', f'harness = "{harness}"'))
    assert world.toml().harness == harness
    data = call("GET", "/agents/demo/settings")[1]
    assert data["ideas"] is True
    code, data = call("PUT", "/agents/demo/settings", {"base": data["hash"], "ideas": False})
    assert code == 200 and data["changes"] == ["ideas"]
    assert "ideas = false\n" in (world.root / "agent.toml").read_text()
    assert not registry.get("demo").ideas
    data = call("GET", "/agents/demo/settings")[1]
    assert data["ideas"] is False
    code, data = call("PUT", "/agents/demo/settings", {"base": data["hash"], "ideas": True})
    assert code == 200 and "ideas" not in (world.root / "agent.toml").read_text()
    code, data = call("PUT", "/agents/demo/settings", {"base": data["hash"], "ideas": "no"})
    assert (code, data["reason"]) == (400, "bad_args")
