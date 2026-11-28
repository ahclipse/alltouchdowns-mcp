"""The export-and-push scripts for the website's machine, run for real under bash.

docker, ssh, timeout and sudo are replaced by a stand-in at the front of PATH that writes down
how it was called. No container is started and no connection is opened.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

EXPORTER = Path(__file__).parent.parent / "deploy" / "exporter"
SCRIPTS = ("export.sh", "push.sh")

pytestmark = pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")

TARGET = "mcp-push@mcp.example.com"

# Not a real database: the scripts never look inside. Every byte value is here, so a push that
# mangled binary data on the way to ssh would show.
MCP_DB = b"SQLite format 3\x00" + bytes(range(256)) * 4 + b"\r\n\n"

LOG_LINE = re.compile(r"\[mcp-export \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\] \S")

# Every -o setting the push must pass, apart from the pinned known_hosts file. The test compares
# the whole set, so a setting that is dropped, changed or added fails it.
SSH_SETTINGS = {
    "IdentitiesOnly": "yes",
    "IdentityAgent": "none",
    "BatchMode": "yes",
    "StrictHostKeyChecking": "yes",
    "GlobalKnownHostsFile": "/dev/null",
    "UpdateHostKeys": "no",
    "CheckHostIP": "no",
    "ForwardAgent": "no",
    "ForwardX11": "no",
    "ClearAllForwardings": "yes",
    "PermitLocalCommand": "no",
    "ControlMaster": "no",
    "ControlPath": "none",
    "PreferredAuthentications": "publickey",
    "PasswordAuthentication": "no",
    "KbdInteractiveAuthentication": "no",
    "ConnectTimeout": "10",
    "ServerAliveInterval": "15",
    "ServerAliveCountMax": "3",
    "Compression": "no",
    "LogLevel": "ERROR",
}

# One script stands in for all four commands and tells them apart by the name it was run as.
# It records its arguments, then exits with the code the test left in <name>.exit, or 0.
#   docker   also records where it was run and whether its standard input was /dev/null
#   ssh      also records its standard input, and says what the test left in ssh.says
#   timeout  runs the command it was given, unless the test wants the time to run out
#   sudo     runs the command it was given with a clean environment, as the real one does:
#            only the variables --preserve-env names are carried across
STAND_IN = r"""#!/usr/bin/env bash
name=${0##*/}
calls=$STAND_IN_CALLS
if [ "$#" -gt 0 ]; then printf '%s\0' "$@" > "$calls/$name.args"; else : > "$calls/$name.args"; fi
code=0
if [ -f "$calls/$name.exit" ]; then code=$(cat "$calls/$name.exit"); fi

case $name in
  docker)
    pwd > "$calls/docker.cwd"
    if [ /dev/stdin -ef /dev/null ]; then : > "$calls/docker.stdin-is-dev-null"; fi
    ;;
  ssh)
    cat > "$calls/ssh.stdin"
    if [ -f "$calls/ssh.says" ]; then cat "$calls/ssh.says"; fi
    ;;
  timeout)
    if [ "$code" -eq 0 ]; then
      shift 3
      exec "$@"
    fi
    ;;
  sudo)
    if [ "$code" -eq 0 ]; then
      kept=("PATH=$PATH" "STAND_IN_CALLS=$calls")
      while [ "$#" -gt 0 ]; do
        case $1 in
          --)
            shift
            break
            ;;
          -u) shift ;;
          --preserve-env=*)
            IFS=, read -r -a names <<< "${1#--preserve-env=}"
            for var in "${names[@]}"; do
              if value=$(printenv "$var"); then kept+=("$var=$value"); fi
            done
            ;;
        esac
        shift
      done
      exec env -i "${kept[@]}" "$@"
    fi
    ;;
esac
exit "$code"
"""


class Machine:
    """A pretend website machine: copies of the two scripts with an .env beside them, the
    directory the export writes to, and what the stand-ins recorded."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.deploy = root / "deploy"
        self.out = root / "out"
        self.calls = root / "calls"
        self.bin = root / "bin"
        for directory in (self.deploy, self.out, self.calls, self.bin):
            directory.mkdir()

        # Copies, so that the .env these tests write never lands in the repository.
        for script in SCRIPTS:
            shutil.copy(EXPORTER / script, self.deploy / script)
            (self.deploy / script).chmod(0o755)
        for name in ("docker", "ssh", "timeout", "sudo"):
            (self.bin / name).write_text(STAND_IN)
            (self.bin / name).chmod(0o755)

        self.key = root / "push_key"
        self.key.write_text("not a real key\n")
        self.key.chmod(0o600)
        self.known_hosts = root / "known_hosts"
        self.known_hosts.write_text("mcp.example.com ssh-ed25519 not-a-real-host-key\n")

        self.push_settings: dict[str, str | None] = {
            "PUSH_TARGET": TARGET,
            "PUSH_KEY": str(self.key),
            "PUSH_KNOWN_HOSTS": str(self.known_hosts),
        }
        self.configure()

    # --- Setting the scene ---

    def configure(self, **changes: str | None) -> None:
        """Write .env with a working push configured, and these changes. None leaves a key out."""
        settings = {"EXPORT_OUT_DIR": str(self.out), **self.push_settings, **changes}
        self.env_file(
            "".join(f"{key}={value}\n" for key, value in settings.items() if value is not None)
        )

    def env_file(self, text: str) -> None:
        (self.deploy / ".env").write_text(text)

    def exported(self, data: bytes = MCP_DB) -> Path:
        """Leave an mcp.db where the export would."""
        file = self.out / "mcp.db"
        file.write_bytes(data)
        return file

    def exits(self, **codes: int) -> None:
        """Make a stand-in fail: exits(docker=75), exits(ssh=255)."""
        for name, code in codes.items():
            (self.calls / f"{name}.exit").write_text(f"{code}\n")

    # --- Running the scripts ---

    def export(self, stdin: str = "", **environment: str) -> subprocess.CompletedProcess[str]:
        return self._run("export.sh", [], stdin, environment)

    def push(self, *args: str | Path, **changes: str | None) -> subprocess.CompletedProcess[str]:
        """Run push.sh on its own, with a working set of settings and these changes."""
        settings = {**self.push_settings, **changes}
        environment = {key: value for key, value in settings.items() if value is not None}
        return self._run("push.sh", [str(arg) for arg in args], "", environment)

    def _run(
        self, script: str, args: list[str], stdin: str, environment: dict[str, str]
    ) -> subprocess.CompletedProcess[str]:
        # Nothing of the developer's own environment but PATH, so a PUSH_TARGET exported in
        # their shell cannot leak into a test.
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "STAND_IN_CALLS": str(self.calls),
            **environment,
        }
        # Run from somewhere else, as cron does: the scripts must find their own directory.
        return subprocess.run(
            [str(self.deploy / script), *args],
            env=env,
            cwd=self.root,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=60,
        )

    # --- What happened ---

    def called(self, name: str) -> list[str] | None:
        """The arguments a stand-in was last called with, or None if it never was."""
        record = self.calls / f"{name}.args"
        if not record.exists():
            return None
        return [arg.decode() for arg in record.read_bytes().split(b"\0")[:-1]]

    def sent(self) -> bytes:
        """What ssh was given on standard input."""
        return (self.calls / "ssh.stdin").read_bytes()

    def ssh(self) -> SshCall:
        args = self.called("ssh")
        assert args is not None, "ssh was never called"
        return SshCall.parse(args)

    def nothing_was_sent(self) -> bool:
        return all(self.called(name) is None for name in ("ssh", "timeout", "sudo"))


@dataclass
class SshCall:
    """An ssh command line, taken apart."""

    settings: dict[str, str]  # every -o Name=value
    options: dict[str, str | None]  # every other option, with its value if it takes one
    rest: list[str]  # the destination, then any remote command

    @classmethod
    def parse(cls, args: list[str]) -> SshCall:
        settings: dict[str, str] = {}
        options: dict[str, str | None] = {}
        position = 0
        while position < len(args) and args[position].startswith("-"):
            option = args[position]
            if option == "-o":
                name, _, value = args[position + 1].partition("=")
                assert name not in settings, f"{name} is set twice"
                settings[name] = value
                position += 2
            elif option in ("-F", "-i", "-p"):
                options[option] = args[position + 1]
                position += 2
            else:
                options[option] = None
                position += 1
        return cls(settings, options, args[position:])


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path)


# --- Export, then push ---------------------------------------------------------------------------


def test_a_good_export_is_pushed_byte_for_byte(machine: Machine) -> None:
    machine.exported()
    (machine.calls / "ssh.says").write_text("[receive-export 2026-11-16T09:00:00Z] published\n")

    result = machine.export()

    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.sent() == MCP_DB
    assert machine.called("sudo") is None  # only when PUSH_AS asks for it
    # The server host's one-line answer ends up in the cron log.
    assert "[receive-export 2026-11-16T09:00:00Z] published" in result.stdout


def test_the_export_is_one_compose_job_that_reads_no_input(machine: Machine) -> None:
    """Fed over ssh, the script arrives on standard input, and docker must not eat the rest."""
    machine.exported()

    result = machine.export(stdin="echo the rest of the script\n")

    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.called("docker") == ["compose", "run", "--rm", "--no-deps", "-T", "export"]
    assert (machine.calls / "docker.stdin-is-dev-null").exists()
    # Compose finds compose.yaml and .env in the directory it is run from.
    assert Path((machine.calls / "docker.cwd").read_text().strip()).samefile(machine.deploy)


def test_ssh_gets_every_required_setting_and_one_fixed_command_word(machine: Machine) -> None:
    machine.exported()

    assert machine.export().returncode == 0
    call = machine.ssh()

    assert call.settings == {**SSH_SETTINGS, "UserKnownHostsFile": str(machine.known_hosts)}
    assert call.options == {"-F": "/dev/null", "-T": None, "-i": str(machine.key), "-p": "22"}
    # The server host decides what the key runs, whatever is asked for here. The one fixed
    # word is for a server host whose forced command has gone missing: it then fails on a
    # command it cannot run, where with nothing here it would start a shell and feed it the file.
    assert call.rest == [TARGET, "receive-export"]


@pytest.mark.parametrize(("configured", "seconds"), [(None, "120"), ("45", "45")])
def test_the_push_runs_under_timeout(
    machine: Machine, configured: str | None, seconds: str
) -> None:
    machine.configure(PUSH_TIMEOUT=configured)
    machine.exported()

    assert machine.export().returncode == 0
    timeout = machine.called("timeout")

    assert timeout is not None
    assert timeout[:4] == ["-k", "10", seconds, "ssh"]
    assert timeout[4:] == machine.called("ssh")


@pytest.mark.parametrize("code", [2, 3, 75])
def test_a_failed_export_still_pushes_the_file_it_left_and_keeps_its_exit_code(
    machine: Machine, code: int
) -> None:
    """The file is the previous good one. Sending it again is how a failed push is retried."""
    machine.exported()
    machine.exits(docker=code)

    result = machine.export()

    assert result.returncode == code
    assert machine.sent() == MCP_DB
    assert f"FAILED: export exited with {code}" in result.stdout


@pytest.mark.parametrize(
    ("stand_in", "code"), [("ssh", 255), ("ssh", 3), ("ssh", 75), ("timeout", 124), ("sudo", 1)]
)
def test_a_failed_push_after_a_good_export_exits_76(
    machine: Machine, stand_in: str, code: int
) -> None:
    machine.configure(PUSH_AS="pusher" if stand_in == "sudo" else None)
    machine.exported()
    machine.exits(**{stand_in: code})

    result = machine.export()

    assert result.returncode == 76
    assert f"FAILED: push exited with {code}" in result.stdout


def test_an_export_failure_wins_over_a_push_failure(machine: Machine) -> None:
    machine.exported()
    machine.exits(docker=75, ssh=255)

    assert machine.export().returncode == 75


@pytest.mark.parametrize("code", [0, 75])
@pytest.mark.parametrize("target", [None, "", '""'])
def test_without_a_push_target_nothing_is_sent(
    machine: Machine, code: int, target: str | None
) -> None:
    machine.configure(PUSH_TARGET=target)
    machine.exported()
    machine.exits(docker=code)

    result = machine.export()

    assert result.returncode == code
    assert machine.nothing_was_sent()
    assert "push is not configured" in result.stdout


@pytest.mark.parametrize(("export_code", "expected"), [(75, 75), (0, 76)])
def test_without_a_file_nothing_is_sent(machine: Machine, export_code: int, expected: int) -> None:
    """After a failed first export that is all there is to it. After a good one, the settings
    point somewhere the export did not write, and saying 0 would hide that."""
    machine.exits(docker=export_code)

    result = machine.export()

    assert result.returncode == expected
    assert machine.nothing_was_sent()
    assert "nothing to push" in result.stdout


def test_without_an_output_directory_nothing_is_sent(machine: Machine) -> None:
    machine.configure(EXPORT_OUT_DIR=None)

    result = machine.export()

    assert result.returncode == 76
    assert machine.nothing_was_sent()


def test_push_as_runs_the_push_as_that_user_through_sudo(machine: Machine) -> None:
    machine.configure(PUSH_AS="pusher", PUSH_PORT="2200", PUSH_TIMEOUT="45")
    file = machine.exported()

    result = machine.export()
    sudo = machine.called("sudo")
    timeout = machine.called("timeout")

    assert result.returncode == 0, result.stdout + result.stderr
    assert sudo is not None and timeout is not None
    assert sudo[:3] == ["-n", "-u", "pusher"]
    # Absolute paths: the command must mean the same thing whoever runs it, from anywhere.
    assert sudo[-3:] == ["--", str(machine.deploy / "push.sh"), str(file)]
    assert all(extra.startswith("--preserve-env=") for extra in sudo[3:-3])
    # sudo starts push.sh with a clean environment, and every setting still arrived.
    assert machine.sent() == MCP_DB
    assert timeout[:3] == ["-k", "10", "45"]
    assert machine.ssh().options["-p"] == "2200"
    assert machine.ssh().rest == [TARGET, "receive-export"]


# --- Reading .env --------------------------------------------------------------------------------


def test_env_file_comments_quotes_and_spacing_are_understood(machine: Machine) -> None:
    machine.env_file(
        "# A comment, then a blank line.\n"
        "\n"
        "   # An indented comment.\n"
        f'EXPORT_OUT_DIR="{machine.out}"\n'
        f"export PUSH_TARGET='{TARGET}'\n"
        f"PUSH_KEY={machine.key}   # the only credential\n"
        f'  PUSH_KNOWN_HOSTS = "{machine.known_hosts}"  # pinned\r\n'
        "#PUSH_TIMEOUT=45\n"
        "A line that is not a setting\n"
        "PUSH_PORT=2200 # not the usual one, and no newline ends the file"
    )
    machine.exported()

    result = machine.export()
    call = machine.ssh()
    timeout = machine.called("timeout")

    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.sent() == MCP_DB
    assert call.rest == [TARGET, "receive-export"]
    assert call.options["-i"] == str(machine.key)
    assert call.options["-p"] == "2200"
    assert call.settings["UserKnownHostsFile"] == str(machine.known_hosts)
    assert timeout is not None and timeout[2] == "120"  # the commented-out 45 was not read


def test_env_file_last_line_for_a_key_wins(machine: Machine) -> None:
    machine.env_file(
        "PUSH_TARGET=someone@old.example.com\n"
        "PUSH_PORT=2200\n"
        f"EXPORT_OUT_DIR={machine.out}\n"
        f"PUSH_KEY={machine.key}\n"
        f"PUSH_KNOWN_HOSTS={machine.known_hosts}\n"
        f"PUSH_TARGET={TARGET}\n"
        "PUSH_PORT=2222\n"
    )
    machine.exported()

    assert machine.export().returncode == 0
    assert machine.ssh().rest == [TARGET, "receive-export"]
    assert machine.ssh().options["-p"] == "2222"


def test_env_file_value_may_contain_an_equals_sign(machine: Machine) -> None:
    key = machine.root / "key=push"
    shutil.copy(machine.key, key)
    known_hosts = machine.root / "known=hosts"
    shutil.copy(machine.known_hosts, known_hosts)
    machine.configure(PUSH_KEY=str(key), PUSH_KNOWN_HOSTS=str(known_hosts))
    machine.exported()

    assert machine.export().returncode == 0
    assert machine.ssh().options["-i"] == str(key)
    assert machine.ssh().settings["UserKnownHostsFile"] == str(known_hosts)


def test_env_file_is_read_as_text_and_never_run(machine: Machine) -> None:
    """Sourcing the file would run these lines, as the user that runs cron and Docker."""
    pwned = machine.root / "pwned"
    # A directory whose name is itself a command substitution. The export's file is in it, so
    # the push only works if the value was copied character for character.
    out = machine.root / "out $(touch pwned-by-value)"
    out.mkdir()
    (out / "mcp.db").write_bytes(MCP_DB)
    machine.configure(EXPORT_OUT_DIR=f'"{out}"')
    with (machine.deploy / ".env").open("a") as env_file:
        env_file.write(
            f"X=$(touch {pwned})\n"
            f"Y=`touch {pwned}`\n"
            f"$(touch {pwned})\n"
            f"`touch {pwned}`\n"
            f"Z=1; touch {pwned}\n"
            f"touch {pwned}\n"
            f"PUSH_AS=\n"
        )

    result = machine.export()

    assert result.returncode == 0, result.stdout + result.stderr
    assert machine.sent() == MCP_DB
    assert not pwned.exists()
    assert not list(machine.root.rglob("pwned-by-value"))


def test_an_environment_variable_wins_over_the_env_file(machine: Machine) -> None:
    machine.configure(PUSH_PORT="2200", PUSH_TIMEOUT="45")
    machine.exported()

    assert machine.export(PUSH_PORT="2222").returncode == 0
    timeout = machine.called("timeout")

    assert machine.ssh().options["-p"] == "2222"
    assert timeout is not None and timeout[2] == "45"  # the file still supplies the rest


def test_an_empty_environment_variable_switches_the_push_off_for_one_run(machine: Machine) -> None:
    machine.exported()

    result = machine.export(PUSH_TARGET="")

    assert result.returncode == 0
    assert machine.nothing_was_sent()
    assert "push is not configured" in result.stdout


# --- push.sh on its own --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stand_in", "code"), [("ssh", 0), ("ssh", 3), ("ssh", 75), ("ssh", 255), ("timeout", 124)]
)
def test_push_exits_with_what_ssh_or_timeout_said(
    machine: Machine, stand_in: str, code: int
) -> None:
    machine.exits(**{stand_in: code})

    result = machine.push(machine.exported())

    assert result.returncode == code, result.stderr


def test_push_sends_the_file_with_default_port_and_time_limit(machine: Machine) -> None:
    result = machine.push(machine.exported())
    timeout = machine.called("timeout")

    assert result.returncode == 0, result.stderr
    assert machine.sent() == MCP_DB
    assert timeout is not None and timeout[:4] == ["-k", "10", "120", "ssh"]
    assert machine.ssh().options["-p"] == "22"


def test_push_cuts_the_answer_to_a_few_lines_of_plain_characters(machine: Machine) -> None:
    """The answer is the one thing the server host can send to this machine. A server host that
    has been taken over must not be able to fill the log with it, forge the look of a terminal,
    or hide what came before. (100 KB stands in for a flood: enough to pass the limit fifty
    times over, and no more.)"""
    escapes = "\x1b]0;a new window title\x07\x1b[2J\x00\x08"
    (machine.calls / "ssh.says").write_bytes(
        (escapes + "[receive-export 2026-11-16T09:00:00Z] published\n").encode() + b"x" * 100_000
    )

    result = machine.push(machine.exported())

    # Cut to 2,048 bytes first, then the five control characters among them are dropped.
    assert len(result.stdout) == 2048 - 5
    assert result.stdout.startswith("]0;a new window title[2J[receive-export 2026-11-16T09:00:00Z]")
    assert all(character == "\n" or " " <= character <= "~" for character in result.stdout)


def test_push_folds_what_ssh_itself_says_into_the_same_answer(machine: Machine) -> None:
    """ssh's own complaints (no route, wrong key) are part of what a person needs to read, and
    are cut and cleaned the same way."""
    (machine.calls / "ssh.says").write_text("[receive-export 2026-11-16T09:00:00Z] published\n")

    result = machine.push(machine.exported())

    assert result.stdout == "[receive-export 2026-11-16T09:00:00Z] published\n"
    assert result.stderr == ""


def test_push_refuses_a_link_in_place_of_the_file(machine: Machine, tmp_path: Path) -> None:
    """The export's container owns the output directory. A link left there must not make the
    push, which may run as a more trusted user, send some other file."""
    elsewhere = tmp_path / "something-else"
    elsewhere.write_bytes(b"not for sending")
    (machine.out / "mcp.db").symlink_to(elsewhere)

    result = machine.push(machine.out / "mcp.db")

    assert refused(machine, result)
    assert "symbolic link" in result.stderr


def test_a_link_in_place_of_the_export_is_never_sent(machine: Machine, tmp_path: Path) -> None:
    elsewhere = tmp_path / "something-else"
    elsewhere.write_bytes(b"not for sending")
    (machine.out / "mcp.db").symlink_to(elsewhere)

    result = machine.export()

    assert result.returncode == 76
    assert machine.called("ssh") is None
    assert "symbolic link" in result.stdout + result.stderr


def refused(machine: Machine, result: subprocess.CompletedProcess[str]) -> bool:
    """push.sh said no, said why in a log line, and went nowhere near ssh."""
    return (
        result.returncode == 78
        and LOG_LINE.match(result.stderr) is not None
        and "FAILED: push not attempted" in result.stderr
        and machine.nothing_was_sent()
    )


def test_push_refuses_a_missing_file(machine: Machine) -> None:
    assert refused(machine, machine.push(machine.out / "mcp.db"))


def test_push_refuses_an_empty_file(machine: Machine) -> None:
    assert refused(machine, machine.push(machine.exported(b"")))


@pytest.mark.parametrize("arguments", [[], ["mcp.db", "extra"]])
def test_push_refuses_anything_but_one_file(machine: Machine, arguments: list[str]) -> None:
    machine.exported()

    assert refused(machine, machine.push(*[machine.out / name for name in arguments]))


@pytest.mark.parametrize("setting", ["PUSH_TARGET", "PUSH_KEY", "PUSH_KNOWN_HOSTS"])
@pytest.mark.parametrize("value", [None, ""])
def test_push_refuses_a_missing_setting(machine: Machine, setting: str, value: str | None) -> None:
    result = machine.push(machine.exported(), **{setting: value})

    assert refused(machine, result)
    assert setting in result.stderr


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644, 0o660, 0o601])
def test_push_refuses_a_key_open_to_group_or_others(machine: Machine, mode: int) -> None:
    machine.key.chmod(mode)

    result = machine.push(machine.exported())

    assert refused(machine, result)
    assert "group or others" in result.stderr


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_push_accepts_a_key_only_its_owner_can_use(machine: Machine, mode: int) -> None:
    machine.key.chmod(mode)

    assert machine.push(machine.exported()).returncode == 0
    assert machine.sent() == MCP_DB


def test_push_refuses_a_missing_key(machine: Machine) -> None:
    """Left to itself, ssh would carry on with whatever keys the user running it has."""
    machine.key.unlink()

    assert refused(machine, machine.push(machine.exported()))


@pytest.mark.parametrize("content", [None, ""])
def test_push_refuses_a_missing_or_empty_known_hosts_file(
    machine: Machine, content: str | None
) -> None:
    machine.known_hosts.unlink()
    if content is not None:
        machine.known_hosts.write_text(content)

    assert refused(machine, machine.push(machine.exported()))


@pytest.mark.parametrize(
    "target",
    [
        "mcp.example.com",  # no user: ssh would sign in as whoever runs the push
        "-oProxyCommand=id@mcp.example.com",
        "mcp-push@mcp.example.com id",
        "mcp-push@",
        "@mcp.example.com",
        "a@b@mcp.example.com",
    ],
)
def test_push_refuses_a_target_that_is_not_user_at_host(machine: Machine, target: str) -> None:
    assert refused(machine, machine.push(machine.exported(), PUSH_TARGET=target))


@pytest.mark.parametrize(
    "changes",
    [
        {"PUSH_PORT": "ssh"},
        {"PUSH_PORT": "22 -oProxyCommand=id"},
        {"PUSH_TIMEOUT": "soon"},
        {"PUSH_TIMEOUT": "0"},  # timeout reads 0 as no limit at all
        {"PUSH_KEY": "push_key"},  # relative: its meaning would depend on where cron starts
        {"PUSH_KNOWN_HOSTS": "~/known_hosts"},
    ],
)
def test_push_refuses_a_setting_ssh_or_timeout_would_misread(
    machine: Machine, changes: dict[str, str]
) -> None:
    assert refused(machine, machine.push(machine.exported(), **changes))


@pytest.mark.parametrize("setting", ["PUSH_KEY", "PUSH_KNOWN_HOSTS"])
@pytest.mark.parametrize("directory", ["with space", "100%", "$HOME", 'a"b'])
def test_push_refuses_a_path_ssh_would_not_read_literally(
    machine: Machine, setting: str, directory: str
) -> None:
    """The file is really there, with the right permissions: only its name is the problem."""
    original = Path(machine.push_settings[setting] or "")
    odd = machine.root / directory / original.name
    odd.parent.mkdir()
    shutil.copy(original, odd)

    assert refused(machine, machine.push(machine.exported(), **{setting: str(odd)}))


# --- Logging -------------------------------------------------------------------------------------


@pytest.mark.parametrize("failing", [{"docker": 3}, {"ssh": 255}, {}])
def test_every_line_the_scripts_log_carries_the_prefix_and_a_utc_time(
    machine: Machine, failing: dict[str, int]
) -> None:
    machine.exported()
    machine.exits(**failing)

    result = machine.export()
    lines = (result.stdout + result.stderr).splitlines()

    assert lines
    assert [line for line in lines if not LOG_LINE.match(line)] == []


def test_a_run_without_a_push_logs_with_the_prefix_too(machine: Machine) -> None:
    machine.configure(PUSH_TARGET=None)
    machine.exits(docker=75)

    lines = machine.export().stdout.splitlines()

    assert len(lines) == 2
    assert all(LOG_LINE.match(line) for line in lines)


# --- The files themselves ------------------------------------------------------------------------


@pytest.mark.parametrize("script", SCRIPTS)
def test_the_scripts_are_executable(script: str) -> None:
    """cron and sudo run them by path. Without the bit, the nightly run fails before it starts."""
    assert os.access(EXPORTER / script, os.X_OK)
    assert (EXPORTER / script).read_text().startswith("#!/usr/bin/env bash\n")


def test_the_example_settings_give_compose_every_value_it_requires() -> None:
    """CI checks compose.yaml against .env.example, and Compose stops at an empty ${NAME:?}."""
    required = set(re.findall(r"\$\{([A-Z_]+):\?\}", (EXPORTER / "compose.yaml").read_text()))
    example: dict[str, str] = {}
    for line in (EXPORTER / ".env.example").read_text().splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            example[name] = value

    assert "EXPORT_OUT_DIR" in required
    assert sorted(name for name in required if not example.get(name)) == []
    # Nothing is pushed anywhere until someone fills this in on purpose.
    assert "PUSH_TARGET" not in example


def test_the_compose_file_holds_the_export_job_and_nothing_that_listens() -> None:
    """The server must not run on the website's machine, so this file must not be able to
    start one."""
    compose = re.sub(r"#.*", "", (EXPORTER / "compose.yaml").read_text())
    services = re.search(r"^services:\n(.*?)^(?=\S)", compose, re.MULTILINE | re.DOTALL)

    assert services is not None
    assert re.findall(r"^  ([\w-]+):", services.group(1), re.MULTILINE) == ["export"]
    assert "profiles: [job]" in compose
    assert "network_mode: none" in compose
    assert not re.search(r"^\s*(ports|expose|networks|env_file):", compose, re.MULTILINE)
