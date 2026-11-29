import json
import subprocess
import sys
from datetime import timedelta

from model_router import clock, limits
from model_router.hook import PLUGIN_AGENT, decide, handle
from model_router.paths import write_config


def agent_event(**tool_input):
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "session_id": "s1",
        "cwd": "/tmp",
        "tool_input": {"description": "task", "prompt": "Review this SQL script before production", **tool_input},
    }


def routed(event) -> dict:
    out = handle(event)
    assert out is not None
    return out


def decided(tool_input, chat_model=None) -> tuple[dict, dict]:
    updated, record = decide(tool_input, chat_model)
    assert updated is not None
    return updated, record


def test_fills_model_and_effort_for_general_purpose_subagent(state):
    out = routed(agent_event())
    updated = out["hookSpecificOutput"]["updatedInput"]
    assert out["hookSpecificOutput"]["hookEventName"] == "PreToolUse"
    assert updated["model"] == "opus" and updated["effort"] == "medium"  # review x high -> opus/medium
    assert updated["prompt"].startswith("Review")
    assert out["systemMessage"].startswith("router: opus/medium")
    log = (state / "hook.jsonl").read_text().strip().splitlines()
    assert len(log) == 1 and json.loads(log[0])["cell"] == "opus/medium"


def test_keeps_an_explicit_model_and_skips_custom_agents(state):
    assert handle(agent_event(model="sonnet")) is None
    assert handle(agent_event(subagent_type="fork")) is None
    assert handle(agent_event(subagent_type="Explore")) is None
    assert handle(agent_event(subagent_type="migration-curator-g3w")) is None
    assert not (state / "hook.jsonl").exists()


def test_only_model_is_set_when_claude_chose_an_effort():
    updated, record = decided({"prompt": "classify these tickets", "effort": "high"})
    assert updated["model"] == "haiku" and updated["effort"] == "high" and record["set"] == ["model"]


def test_session_start_adds_context_and_other_events_are_silent():
    out = routed({"hook_event_name": "SessionStart", "source": "startup"})
    context = out["hookSpecificOutput"]["additionalContext"]
    assert "Model router active" in context and "two or three steps" in context and len(context) < 1600
    assert handle({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}}) is None
    assert handle({"hook_event_name": "PostToolUse", "tool_name": "Agent"}) is None


def test_session_context_names_connectors_only_when_they_are_set_up(state):
    def context() -> str:
        return routed({"hook_event_name": "SessionStart", "source": "startup"})["hookSpecificOutput"]["additionalContext"]

    assert "Other providers" not in context() and "router delegate" not in context()
    write_config(connectors={"gemini": {}})
    proactive = context()
    assert "use them first" in proactive and "router ask auto" in proactive and "router delegate" not in proactive
    write_config(connectors={"codex": {"command": "codex"}})
    assert "router delegate auto" in context() and "high or critical" in context()
    write_config(delegation="nudge")
    assert "on request only" in context() and "router delegate codex" in context()
    write_config(delegation="off")
    assert "Other providers" not in context()
    write_config(delegation=None)
    until = clock.now() + timedelta(hours=3)
    limits.record_failure("codex", limits.Probe("rejected", until=until, window="codex"))
    text = context()
    assert "codex is over its quota until" in text and "Usage limits" not in text


def test_entry_point_never_fails_on_garbage(tmp_path, monkeypatch):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"}
    for payload in ("not json", "{}", json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_input": None})):
        proc = subprocess.run([sys.executable, "-m", "model_router.hook"], input=payload, text=True, capture_output=True, env=env)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout == ""


def test_entry_point_routes_a_real_payload(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"}
    payload = json.dumps(agent_event(prompt="Write a LinkedIn post about data migrations"))
    proc = subprocess.run([sys.executable, "-m", "model_router.hook"], input=payload, text=True, capture_output=True, env=env)
    out = json.loads(proc.stdout)
    assert out["hookSpecificOutput"]["updatedInput"]["model"] == "sonnet"  # write x medium -> sonnet/medium


def test_hook_env_switch_disables_it_without_uninstalling(tmp_path):
    env = {"CLAUDE_CONFIG_DIR": str(tmp_path), "MODEL_ROUTER_HOOK": "0", "PATH": "/usr/bin:/bin"}
    proc = subprocess.run(
        [sys.executable, "-m", "model_router.hook"], input=json.dumps(agent_event()), text=True, capture_output=True, env=env
    )
    assert proc.returncode == 0 and proc.stdout == ""


def _transcript(tmp_path, *lines):
    path = tmp_path / "session.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    return str(path)


def test_main_model_reads_last_non_sidechain_assistant_entry(tmp_path):
    from model_router.hook import main_model

    path = _transcript(
        tmp_path,
        {"type": "user", "message": {"role": "user", "content": "hello"}},
        {"type": "assistant", "message": {"model": "claude-opus-5-5", "role": "assistant"}},
        {"type": "assistant", "isSidechain": True, "message": {"model": "claude-fable-5-2"}},
    )
    assert main_model(path) == "opus"
    assert main_model(str(tmp_path / "missing.jsonl")) is None
    assert main_model(None) is None


def test_critical_review_crosses_to_another_model_than_the_chat(tmp_path, state):
    prompt = "risk: critical. Review this design of the payments migration before running it"
    event = agent_event(prompt=prompt)
    event["transcript_path"] = _transcript(tmp_path, {"type": "assistant", "message": {"model": "claude-opus-5-5"}})
    out = routed(event)
    updated = out["hookSpecificOutput"]["updatedInput"]
    # review x critical = opus/high, crossed to the strongest model at its recommended effort
    assert (updated["model"], updated["effort"]) == ("fable", "high")
    assert out["systemMessage"].endswith("cross-checked against the chat")
    record = json.loads((state / "hook.jsonl").read_text().strip().splitlines()[-1])
    assert record["cell"] == "fable/high" and "another model than the chat (opus)" in record["cross"]


def test_a_strange_transcript_line_does_not_stop_the_routing(tmp_path):
    from model_router.hook import main_model

    path = _transcript(
        tmp_path,
        {"type": "assistant", "message": {"model": "claude-opus-5-5"}},
        {"type": "assistant", "message": "assistant"},
        ["assistant"],
    )
    assert main_model(path) == "opus"  # the odd lines are skipped, the last good one counts
    event = agent_event()
    event["transcript_path"] = path
    assert routed(event)["hookSpecificOutput"]["updatedInput"]["model"] == "opus"


def test_a_log_that_cannot_be_written_does_not_stop_the_routing(tmp_path, monkeypatch, capsys):
    (tmp_path / "model-router").write_text("not a directory")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    out = routed(agent_event())
    assert out["hookSpecificOutput"]["updatedInput"]["model"] == "opus"
    assert "not logged" in capsys.readouterr().err


def test_review_stays_put_when_chat_is_another_model_or_risk_is_not_critical(tmp_path):
    critical = "risk: critical. Review this design of the payments migration"
    updated, record = decided({"prompt": critical}, chat_model="fable")
    assert updated["model"] == "opus" and updated["effort"] == "high" and "cross" not in record
    updated, record = decided({"prompt": critical}, chat_model=None)
    assert updated["model"] == "opus" and "cross" not in record
    updated, record = decided({"prompt": "Review this SQL script before production"}, chat_model="opus")
    assert updated["model"] == "opus" and updated["effort"] == "medium" and "cross" not in record


def test_a_judge_setting_the_router_cannot_resolve_never_stops_the_routing(state):
    (state / "config.json").write_text(
        json.dumps(
            {  # an older version's config: a judge and a model it does not know
                "judge": "vendor/high",
                "models": ["haiku", "sonnet", "opus", "fable", "vendor"],
            }
        )
    )
    updated, record = decided({"prompt": "risk: critical. Review this design of the payments migration"}, chat_model="opus")
    assert updated["model"] in ("opus", "fable") and record["cell"].split("/")[0] in ("opus", "fable")


def test_without_fable_the_hook_stays_on_available_models():
    write_config(models=["haiku", "sonnet", "opus"])
    updated, record = decided({"prompt": "risk: critical. Analyse the design of the payments migration"})
    assert updated["model"] == "opus" and record["cell"] == "opus/xhigh"  # fable/low: opus at the effort that makes up for it
    updated, record = decided({"prompt": "risk: critical. Review this design of the payments migration"}, chat_model="opus")
    assert updated["model"] == "opus" and "cross" not in record  # no other model can take the cross-check


def test_the_hook_never_names_a_model_claude_code_cannot_run():
    write_config(models=["haiku", "sonnet", "opus", "fable"])
    for prompt in ("Write the release notes for 2.0", "risk: critical. Analyse the outage", "classify these tickets"):
        updated, record = decide({"subagent_type": "general-purpose", "prompt": prompt})
        assert updated is not None and updated["model"] in ("haiku", "sonnet", "opus", "fable"), prompt


def test_reading_work_goes_to_the_plugin_s_read_only_agent_only_when_declared(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_PLUGIN_ROOT", raising=False)
    review = {"subagent_type": "general-purpose", "prompt": "kind: review, risk: medium, access: read\nReview the parser"}
    updated, record = decided(review)
    assert updated["subagent_type"] == "general-purpose" and "agent" not in record  # not from the plugin: unchanged
    root = tmp_path / "plugin"
    (root / PLUGIN_AGENT).parent.mkdir(parents=True)
    (root / PLUGIN_AGENT).write_text("---\nname: reader\n---\n")
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(root))
    updated, record = decided(review)
    assert updated["subagent_type"] == "model-router:reader" and "subagent_type" in record["set"]
    updated, record = decided({**review, "prompt": "kind: review\nReview the parser"})
    assert updated["subagent_type"] == "general-purpose" and "not declared" in record["lean"]  # no guessing
    updated, _ = decided({"subagent_type": "general-purpose", "prompt": "Implement the parser"})
    assert updated["subagent_type"] == "general-purpose"
    updated, record = decided(
        {
            "subagent_type": "general-purpose",
            "description": "Typos in docs",
            "prompt": "kind: review, risk: medium\naccess: write\nReview the docs and their typos.",
        }
    )
    assert updated["subagent_type"] == "general-purpose" and record["lean"] == "declared access: write"
    write_config(lean=False)
    updated, _ = decided(review)
    assert updated["subagent_type"] == "general-purpose"  # `router config --lean off`


def _agent_file(folder, name, frontmatter):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.md").write_text(f"---\nname: {name}\n{frontmatter}description: x\n---\nYou curate.\n")


def test_custom_agents_without_a_fixed_model_get_a_model_and_keep_their_type(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(tmp_path / "plugin"))
    (tmp_path / "plugin" / PLUGIN_AGENT).parent.mkdir(parents=True)
    (tmp_path / "plugin" / PLUGIN_AGENT).write_text("---\nname: reader\n---\n")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    agents_dir = repo / ".claude" / "agents"
    _agent_file(agents_dir, "curator", "")
    _agent_file(agents_dir, "heir", "model: inherit\n")
    _agent_file(agents_dir, "careful", "effort: xhigh\n")
    _agent_file(agents_dir, "pinned", "model: opus\n")
    brief = "kind: review, risk: medium, access: read\nReview the parser"
    for name in ("curator", "heir"):
        updated, record = decide({"subagent_type": name, "prompt": brief}, cwd=str(repo))
        assert updated is not None and updated["subagent_type"] == name and record["agent"] == name
        assert set(record["set"]) == {"model", "effort"} and not record["router_chose"]
    updated, record = decide({"subagent_type": "careful", "prompt": brief}, cwd=str(repo))
    assert updated is not None and "effort" not in updated and record["set"] == ["model"]
    for name in ("pinned", "Explore", "Plan", "model-router:reader", "some-plugin:curator", "missing"):
        assert decide({"subagent_type": name, "prompt": brief}, cwd=str(repo))[0] is None, name
    assert decide({"subagent_type": "curator", "prompt": brief, "model": "haiku"}, cwd=str(repo))[0] is None
    assert decide({"subagent_type": "curator", "prompt": brief}, cwd=str(tmp_path))[0] is None  # not this repo's


def test_a_profile_agent_without_a_model_is_routed_too(tmp_path):
    from model_router.paths import claude_profile

    _agent_file(claude_profile() / "agents", "helper", "")
    updated, _ = decide({"subagent_type": "helper", "prompt": "Write the release notes"}, cwd=str(tmp_path))
    assert updated is not None and updated["subagent_type"] == "helper" and updated["model"]


def test_a_custom_agent_is_found_by_the_name_in_its_frontmatter(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    folder = repo / ".claude" / "agents"
    folder.mkdir(parents=True)
    (folder / "data-reviewer-v2.md").write_text("---\nname: data-reviewer\ndescription: x\n---\nReview.\n")
    (folder / "data-reviewer.md").write_text("---\nname: something-else\nmodel: opus\n---\n")
    updated, record = decide({"subagent_type": "data-reviewer", "prompt": "Review the SQL"}, cwd=str(repo))
    assert updated is not None and updated["subagent_type"] == "data-reviewer" and record["agent"] == "data-reviewer"
    assert decide({"subagent_type": "something-else", "prompt": "Review the SQL"}, cwd=str(repo))[0] is None  # pinned


def test_frontmatter_ends_only_at_a_line_of_dashes():
    from model_router.agents import frontmatter

    text = "---\nname: strict\ndescription: strict review --- no style\nmodel: opus\n---\nBody --- here\n"
    assert frontmatter(text) == {"model": "opus"}


def test_agent_files_that_are_links_or_fifos_are_never_read(tmp_path):
    import os

    repo = tmp_path / "repo"
    folder = repo / ".claude" / "agents"
    folder.mkdir(parents=True)
    (tmp_path / "elsewhere.md").write_text("---\nname: linked\n---\n")
    (folder / "linked.md").symlink_to(tmp_path / "elsewhere.md")
    os.mkfifo(folder / "pipe.md")
    for name in ("linked", "pipe"):
        assert decide({"subagent_type": name, "prompt": "Review it"}, cwd=str(repo))[0] is None


def test_agents_of_a_folder_without_git_are_found(tmp_path):
    _agent_file(tmp_path / "notes" / ".claude" / "agents", "summariser", "")
    updated, _ = decide({"subagent_type": "summariser", "prompt": "Summarise it"}, cwd=str(tmp_path / "notes"))
    assert updated is not None and updated["subagent_type"] == "summariser"


def test_the_hook_honours_the_configured_minimum_effort(state):
    write_config(min_effort="medium")
    out = routed(agent_event(prompt="kind: search, risk: medium, access: write\nFind every portal with alerts"))
    updated = out["hookSpecificOutput"]["updatedInput"]
    assert updated["model"] == "sonnet" and updated["effort"] == "medium"  # search x medium is sonnet/low by the table
