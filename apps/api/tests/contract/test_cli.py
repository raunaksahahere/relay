"""The `relay` program against a real server: sign-in, reads, a first request and signing out.

Needs the built program: `cargo build` in apps/cli. RELAY_CLI_BIN names another one.
"""

import asyncio
import contextlib
import json
import os
import re
from collections.abc import AsyncIterator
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
