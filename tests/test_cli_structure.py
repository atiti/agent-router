"""The grouped CLI: sections, one account surface, and old names that keep working."""

import io
import json
import sys

import pytest
from typer.main import get_command
from typer.testing import CliRunner

from agentroute.approvals import AGENTROUTE_READ
from agentroute.cli import HELP_PANELS, app
from agentroute.cli_catalog import command_catalog
from agentroute.cli_compat import warn_deprecated
from agentroute.config import SubscriptionProfileConfig, default_config, load_config, save_config

runner = CliRunner()


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """A private config, AgentRoute home and Codex home, so no real account is touched."""
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("AGENTROUTE_CONFIG", str(path))
    monkeypatch.setenv("AGENTROUTE_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AGENTROUTE_HOME", str(tmp_path / "agentroute-home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    config = default_config()
    config.capacity.profiles["work"] = SubscriptionProfileConfig(
        credential_home=str(tmp_path / "codex" / "accounts" / "work")
    )
    save_config(config, path)
    return path


def _command_path(replacement: str) -> str:
    """The command words of a replacement such as `account add NAME --provider claude`."""
    words = []
    for word in replacement.split():
        if word.startswith("-") or word.isupper() or word == "...":
            break
        words.append(word)
    return " ".join(words)


def test_every_top_level_command_sits_in_a_help_section():
    sectioned = {name for names in HELP_PANELS.values() for name in names}
    visible = {name for name, command in get_command(app).commands.items() if not command.hidden}

    assert visible == sectioned


def test_old_names_are_hidden_and_point_at_real_commands():
    catalog = command_catalog(get_command(app), include_hidden=True)
    visible = {entry["command"] for entry in catalog if not entry["hidden"]}
    renamed = [entry for entry in catalog if entry["deprecated_for"]]

    assert len(renamed) > 30
    for entry in renamed:
        assert entry["hidden"], entry["command"]
        assert _command_path(entry["deprecated_for"]) in visible, entry["command"]
    by_name = {entry["command"]: entry["deprecated_for"] for entry in renamed}
    assert by_name["backend-add"] == "backend add"
    assert by_name["capacity account-login"] == "account login"
    assert by_name["bridge cache status"] == "claude cache status"
    assert by_name["bridge profile login"] == "account login NAME --provider claude"


def test_commands_json_lists_visible_commands_for_scripts(isolated):
    result = runner.invoke(app, ["commands", "--json"])

    assert result.exit_code == 0
    entries = {entry["command"]: entry for entry in json.loads(result.output)["commands"]}
    assert {"account list", "backend add", "classifier status", "claude install"} <= set(entries)
    assert "backend-add" not in entries
    flags = {flag for option in entries["account list"]["options"] for flag in option["flags"]}
    assert {"--json", "--provider", "--no-probe"} <= flags


def test_old_and_new_backend_commands_give_the_same_answer(isolated):
    new = runner.invoke(app, ["backend", "list", "--json"])
    old = runner.invoke(app, ["backend-status", "--json"])

    assert new.exit_code == old.exit_code == 0
    assert new.output == old.output
    assert "gpt" in {row["name"] for row in json.loads(new.output)["backends"]}


def test_account_list_shows_every_provider_and_can_filter(isolated):
    added = runner.invoke(app, ["account", "add", "second", "--provider", "claude"])
    everything = runner.invoke(app, ["account", "list", "--no-probe", "--json"])
    claude_only = runner.invoke(
        app, ["account", "list", "--no-probe", "--json", "--provider", "claude"]
    )

    assert added.exit_code == everything.exit_code == claude_only.exit_code == 0
    rows = json.loads(everything.output)["accounts"]
    assert {(row["provider"], row["name"]) for row in rows} >= {
        ("gpt", "work"),
        ("claude", "default"),
        ("claude", "second"),
    }
    assert {row["provider"] for row in json.loads(claude_only.output)["accounts"]} == {"claude"}


def test_account_commands_follow_a_claude_only_name_without_a_flag(isolated):
    runner.invoke(app, ["account", "add", "second", "--provider", "claude"])

    chosen = runner.invoke(app, ["account", "use", "second"])
    gpt = runner.invoke(app, ["account", "use", "work"])

    assert chosen.exit_code == 0
    assert load_config().claude_subscriptions.active_profile == "second"
    assert gpt.exit_code == 0
    assert load_config().capacity.active_profile == "work"
    assert load_config().claude_subscriptions.active_profile == "second"


def test_gpt_only_account_commands_refuse_claude(isolated):
    result = runner.invoke(app, ["account", "model", "default", "max", "x", "--provider", "claude"])

    assert result.exit_code != 0
    assert "GPT accounts only" in result.output


def test_old_account_commands_still_change_the_same_state(isolated):
    selected = runner.invoke(app, ["capacity", "profile-select", "work"])
    added = runner.invoke(app, ["bridge", "profile", "add", "second"])
    used = runner.invoke(app, ["bridge", "profile", "use", "second"])

    assert selected.exit_code == added.exit_code == used.exit_code == 0
    config = load_config()
    assert config.capacity.active_profile == "work"
    assert config.claude_subscriptions.active_profile == "second"


class _Terminal(io.StringIO):
    def isatty(self):
        return True


def test_deprecation_notice_reaches_terminals_but_not_scripts(monkeypatch):
    terminal = _Terminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    warn_deprecated("backend-add", "backend add")
    assert "`agentroute backend add`" in terminal.getvalue()

    script = io.StringIO()
    monkeypatch.setattr(sys, "stderr", script)
    warn_deprecated("backend-add", "backend add")
    assert script.getvalue() == ""


def test_routine_approvals_cover_the_renamed_read_only_classifier_status():
    assert ["classifier", "status"] in AGENTROUTE_READ
    assert ["classifier-status"] in AGENTROUTE_READ
