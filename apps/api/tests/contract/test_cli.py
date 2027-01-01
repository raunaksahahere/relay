"""The `relay` program against a real server: sign-in, reads, a first request and signing out.

Needs the built program: `cargo build` in apps/cli. RELAY_CLI_BIN names another one.
"""

import asyncio
import contextlib
import json
import os
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import uvicorn

from tests.conftest import ROOT, Tenant, free_port, only_python

CLI = Path(os.environ.get("RELAY_CLI_BIN", ROOT.parent / "cli/target/debug/relay"))
# The Python engine serves /v1 and /api on one port, which stands in for the edge proxy.
pytestmark = [only_python, pytest.mark.skipif(not CLI.exists(), reason="the CLI is not built")]


@pytest.fixture
async def server(app) -> AsyncIterator[str]:
    port = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="error")
    running = uvicorn.Server(config)
    task = asyncio.create_task(running.serve())
    while not running.started:
        await asyncio.sleep(0.01)
    yield f"http://127.0.0.1:{port}"
    running.should_exit = True
    await task


class Cli:
    def __init__(self, server: str, home: Path) -> None:
        self.home = home
        self.env = {
            "PATH": f"{home}/bin:/usr/bin:/bin",
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / "config"),
            "RELAY_URL": server,
            "RELAY_CREDENTIAL_STORE": "file",
        }

    async def start(self, *args: str, **env: str) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            CLI, "--json", *args, cwd=self.home, env={**self.env, **env},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip

    async def run(self, *args: str, expect: int = 0, stdin: str = "", **env: str):
        process = await self.start(*args, **env)
        out, err = await asyncio.wait_for(process.communicate(stdin.encode()), 30)
        assert process.returncode == expect, (out, err)
        return json.loads(out)


@pytest.fixture
def cli(server: str, tmp_path: Path) -> Cli:
    return Cli(server, tmp_path)


async def approve(tenant: Tenant, process: asyncio.subprocess.Process, **grant) -> str:
    seen = ""
    while not (code := re.search(r"show the code ([A-Z]{4}-[A-Z]{4})", seen)):
        seen += (await asyncio.wait_for(process.stderr.readline(), 10)).decode()
    await tenant.call("POST", f"/cli-logins/{code[1]}/approve", json=grant)
    return seen


async def test_from_sign_in_to_the_first_request_and_out(tenant: Tenant, cli: Cli):
    assert (await cli.run("whoami", expect=4))["error"]["code"] == "signed_out"
    process = await cli.start("login", "--no-browser")
    shown = await approve(tenant, process, limit_usd="2")
    out, err = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 0, err
    saved = cli.home / "config/relay/logins.json"
    key = re.search(r"relay_sk_\w+[\w-]+", saved.read_text())[0]
    assert saved.stat().st_mode & 0o777 == 0o600
    assert key not in shown + out.decode() + err.decode()
    assert json.loads(out)["stored_in"] == "file"

    assert (await cli.run("whoami"))["budgets"][0]["limit_micro"] == 2_000_000
    assert (await cli.run("login", "--no-browser", expect=1))["error"]["code"] == "signed_in"
    assert any(m["id"] == "relay/auto" for m in await cli.run("models"))
    assert any(p["simulated"] for p in await cli.run("providers"))

    first = await cli.run("test")
    assert first["request"]["status"] == "success" and first["request"]["simulated"]
    assert first["inspect"].endswith(f"/app/requests?id={first['request']['id']}")
    assert (await cli.run("test", "--model", "no/such", expect=1))["error"]["code"] == (
        "model_not_callable"
    )
    used = await cli.run("usage", "--mine")
    assert used["requests"] == 1
    assert used["cost_micro"] == first["request"]["cost_micro"]
    costs = await cli.run("costs", "--by", "workload", "--range", "24h")
    assert costs["current"]["cost_micro"] == used["cost_micro"]
    assert [r["value"] for r in costs["breakdown"]["rows"]] == ["chat"]
    cache = await cli.run("cache", "--days", "7")
    assert cache["items"] == [] and cache["days"] == 7
    assert (await cli.run("forecast"))["month"]["state"] == "insufficient_history"

    # A key from the environment is used for calls, but signing out revokes the saved one only.
    other = await tenant.new_key(scopes=["chat", "models", "read"])
    assert (await cli.run("whoami", RELAY_API_KEY=other["key"]))["key"]["id"] == other["id"]
    await cli.run("logout", RELAY_API_KEY=other["key"])
    assert key not in saved.read_text()
    assert (await tenant.chat(key=key)).status_code == 401
    assert (await tenant.chat(key=other["key"])).status_code == 200
    assert (await cli.run("logout"))["status"] == "signed_out"


async def test_a_declined_sign_in_leaves_nothing(tenant: Tenant, cli: Cli):
    process = await cli.start("login", "--no-browser")
    seen = ""
    while not (code := re.search(r"code ([A-Z]{4}-[A-Z]{4})", seen)):
        seen += (await process.stderr.readline()).decode()
    await tenant.call("POST", f"/cli-logins/{code[1]}/deny")
    out, _ = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 1 and json.loads(out)["error"]["code"] == "login_denied"
    assert not (cli.home / "config/relay/logins.json").exists()


async def test_a_key_from_standard_input(tenant: Tenant, cli: Cli):
    made = await tenant.new_key(scopes=["chat"])
    await cli.run("login", "--with-key", stdin="relay_sk_wrong", expect=4)
    await cli.run("login", "--with-key", stdin=made["key"] + "\n")
    # The key works, but was not given the right to read.
    assert (await cli.run("models", expect=4))["error"]["code"] == "scope_missing"


FAKE_KEYRING = """#!/bin/sh
echo "$*" >> "$HOME/keyring-args"
case "$1" in
  store) cat > "$HOME/keyring" ;;
  lookup) cat "$HOME/keyring" ;;
  clear) rm "$HOME/keyring" ;;
esac
"""


async def test_the_system_keyring_is_preferred(tenant: Tenant, cli: Cli):
    """Simulated: shows how the tool is called, not that a real keyring works."""
    (cli.home / "bin").mkdir()
    tool = cli.home / "bin/secret-tool"
    tool.write_text(FAKE_KEYRING)
    tool.chmod(0o755)
    del cli.env["RELAY_CREDENTIAL_STORE"]
    made = await tenant.new_key(scopes=["read"])
    done = await cli.run("login", "--with-key", stdin=made["key"])
    assert done["stored_in"] == "secret_service"
    assert (cli.home / "keyring").read_text() == made["key"]
    assert made["key"] not in (cli.home / "keyring-args").read_text()
    assert made["key"] not in (cli.home / "config/relay/logins.json").read_text()
    await cli.run("providers")
    await cli.run("logout")
    assert not (cli.home / "keyring").exists()


async def test_an_unreachable_server_has_its_own_exit_code(tmp_path: Path):
    cli = Cli(f"http://127.0.0.1:{free_port()}", tmp_path)
    found = await cli.run("login", "--no-browser", expect=5)
    assert found["error"]["code"] == "unreachable"
    with contextlib.suppress(FileNotFoundError):
        assert not list((tmp_path / "config/relay").iterdir())


FAKE_AGENT = """#!/bin/sh
if [ "$1" = --version ]; then echo "$FAKE_VERSION"; exit; fi
env > "$HOME/agent-env"
for a in "$@"; do echo "$a"; done > "$HOME/agent-args"
exit 7
"""


def agent(cli: Cli, name: str) -> None:
    (cli.home / "bin").mkdir(exist_ok=True)
    program = cli.home / "bin" / name
    program.write_text(FAKE_AGENT)
    program.chmod(0o755)


@pytest.mark.parametrize(
    ("name", "version"),
    [("claude", "2.1.358 (Claude Code)"), ("codex", "codex-cli 0.179.0"),
     ("opencode", "1.18.34"), ("pi", "0.90.0")],
)  # fmt: skip
async def test_agents_start_with_settings_of_their_own(
    tenant: Tenant, cli: Cli, name: str, version: str
):
    """The agents are simulated: this shows what they are given, not that they work with it."""
    made = await tenant.new_key(scopes=["chat", "read"])
    await cli.run("login", "--with-key", stdin=made["key"])
    agent(cli, name)
    own = {"claude": ".claude/settings.json", "codex": ".codex/config.toml",
           "opencode": ".config/opencode/opencode.json", "pi": ".pi/agent/models.json"}[name]  # fmt: skip
    mine = cli.home / own
    mine.parent.mkdir(parents=True)
    mine.write_text("mine")
    model = "openai-sim/sim-gpt-small"
    env = {"FAKE_VERSION": version, "ANTHROPIC_API_KEY": "the-users-own"}

    before = sorted(cli.home.rglob("*"))
    shown = await cli.run("launch", name, "--model", model, "--preview", **env)
    assert made["key"] not in json.dumps(shown) and shown["model"] == model
    assert sorted(cli.home.rglob("*")) == before

    process = await asyncio.create_subprocess_exec(
        CLI, "launch", name, "--model", model, "--", "--flag", "a b", cwd=cli.home,
        env={**cli.env, **env}, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    out, err = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 7, err  # the agent's own exit code
    assert b"sent no request" in err and made["key"].encode() not in out + err
    given = (cli.home / "agent-env").read_text()
    args = (cli.home / "agent-args").read_text()
    assert given.count(made["key"]) == 1 and made["key"] not in args
    assert args.endswith("--flag\na b\n") and model in given + args
    assert mine.read_text() == "mine"
    if name == "claude":
        assert "the-users-own" not in given
        assert f"ANTHROPIC_BASE_URL={cli.env['RELAY_URL']}\n" in given
    for file in (cli.home / "config/relay").rglob("*"):
        assert file.name == "logins.json" or file.is_dir() or made["key"] not in file.read_text()
    await cli.run("logout")
    assert (await tenant.chat(key=made["key"])).status_code == 401


async def test_a_launch_gets_a_key_of_its_own(tenant: Tenant, cli: Cli):
    made = await tenant.new_key(scopes=["chat", "keys", "read"])
    await cli.run("login", "--with-key", stdin=made["key"])
    agent(cli, "claude")
    model = "openai-sim/sim-gpt-small"
    # The agent looks at what it may do while its key still works.
    (cli.home / "bin/claude").write_text(
        FAKE_AGENT.replace(
            "exit 7", 'curl -s -H "Authorization: Bearer $ANTHROPIC_AUTH_TOKEN" '
            '"$RELAY_URL/api/client/me" > "$HOME/agent-me"\nexit 7',
        )
    )  # fmt: skip
    process = await asyncio.create_subprocess_exec(
        CLI, "launch", "claude", "--model", model, cwd=cli.home,
        env={**cli.env, "FAKE_VERSION": "2.1.358"}, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )  # fmt: skip
    _, err = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 7 and b"for this launch only" in err, err
    me = json.loads((cli.home / "agent-me").read_text())["key"]
    assert me["temporary"] and me["scopes"] == ["chat"] and me["allowed_models"] == [model]
    given = (cli.home / "agent-env").read_text()
    assert made["key"] not in given
    key = re.search(r"ANTHROPIC_AUTH_TOKEN=(\S+)", given)
    assert key and (await tenant.chat(model, key[1])).status_code == 401  # it ended with it
    assert (await tenant.chat(model, made["key"])).status_code == 200


async def test_agents_that_cannot_start_say_why(tenant: Tenant, cli: Cli):
    made = await tenant.new_key(scopes=["chat", "read"])
    login = {"RELAY_API_KEY": made["key"]}

    async def refusal(*args: str, expect: int, **env: str) -> str:
        process = await asyncio.create_subprocess_exec(
            CLI, "launch", *args, cwd=cli.home, env={**cli.env, **env},
            stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        _, err = await asyncio.wait_for(process.communicate(), 30)
        assert process.returncode == expect, err
        return err.decode()

    assert "relay login" in await refusal("claude", expect=4)
    assert "not installed" in await refusal("claude", expect=3, **login)
    agent(cli, "claude")
    old = await refusal("claude", expect=3, FAKE_VERSION="2.0.5", **login)
    assert "claude update" in old
    narrow = await tenant.new_key(scopes=["read"])
    said = await refusal("claude", expect=4, RELAY_API_KEY=narrow["key"])
    assert "may not send requests" in said
    assert not (cli.home / "agent-env").exists()


async def test_usage_from_elsewhere(tenant: Tenant, cli: Cli):
    made = await tenant.new_key(scopes=["read", "import"])
    login = {"RELAY_API_KEY": made["key"]}
    head = "id,created_at,provider,model,input_tokens,output_tokens,cost_usd,prompt\n"
    # The dashboard shows the last 30 days.
    at = f"{datetime.now(UTC) - timedelta(days=2):%Y-%m-%dT10:00:00Z}"
    rows = "".join(f"r{i},{at},other,m,10,5,0.001,SECRET\n" for i in range(2100))
    (cli.home / "export.csv").write_text(head + rows)
    args = ("import-usage", "export.csv", "--source", "other")
    tried = await cli.run(*args, "--dry-run", **login)
    assert (tried["added"], tried["ignored_columns"]) == (2100, ["prompt"])
    assert (await tenant.call("GET", "/imported-usage"))["records"] == 0
    assert (await cli.run(*args, **login))["added"] == 2100  # more than one call can carry
    assert (await cli.run(*args, **login))["duplicates"] == 2100
    found = await tenant.call("GET", "/imported-usage")
    assert found["cost_micro"] == 2_100_000 and len(found["files"]) == 1
    (cli.home / "broken.csv").write_text(head + "x,SECRET\n")
    said = await cli.run("import-usage", "broken.csv", "--source", "other", expect=1, **login)
    assert said["error"]["code"] == "file_invalid" and "SECRET" not in json.dumps(said)


async def test_one_request_followed_from_the_terminal(tenant: Tenant, cli: Cli):
    made = await tenant.new_key(scopes=["chat", "read"])
    login = {"RELAY_API_KEY": made["key"]}
    asked = await cli.run("test", **login)
    found = await cli.run("request", asked["request"]["id"], **login)
    assert found["attempts"][0]["status"] == "success" and found["inspect"] == asked["inspect"]
    assert await cli.run("sessions", **login) == []
    missing = await cli.run("sessions", "a/../b", expect=1, **login)
    assert missing["error"]["code"] == "not_found"
