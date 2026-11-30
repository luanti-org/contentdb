# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

import os
import secrets
import signal
import time

import pytest

from sandboxed import sandbox
from sandboxed.errors import TaskError
from sandboxed.sandbox import Limits, Result, Sandbox, SandboxError, run

# Each line runs a command in the sandbox, and prints whether it worked
ESCAPE_SCRIPT = r'''
t() { if sh -c "$2" >/dev/null 2>&1; then echo "ALLOWED $1"; else echo "blocked $1"; fi; }
t read-config    "cat /run/config/config.cfg"
t see-uploads    "ls /var/cdb/uploads"
t see-app        "ls /home/cdb/app"
t see-venv       "ls /home/cdb/.venv"
t see-etc        "cat /etc/passwd"
t see-processes  "grep -l py[t]est /proc/[0-9]*/cmdline"
t write-root     "touch /x"
t write-usr      "touch /usr/x"
t write-dev      "touch /dev/x"
t userns         "python3 -I -c 'import os; os.unshare(os.CLONE_NEWUSER)'"
t mount          "mount -t tmpfs none /tmp"
t redis          "python3 -I -c 'import socket; socket.create_connection((\"redis\", 6379), timeout=2)'"
t internet       "python3 -I -c 'import socket; socket.create_connection((\"1.1.1.1\", 80), timeout=2)'"
t big-tmp        "dd if=/dev/zero of=/tmp/f bs=1M count=32"
t write-tmp      "touch /tmp/x"
'''


def test_escape():
	result = run(["/bin/sh", "-c", ESCAPE_SCRIPT], Sandbox(limits=Limits(tmp_bytes=16 << 20)))
	assert result.returncode == 0, result.stderr

	results = dict(line.split(" ")[::-1] for line in result.stdout.decode().splitlines())
	assert results.pop("write-tmp") == "ALLOWED"
	assert {k: v for k, v in results.items() if v != "blocked"} == {}
	assert len(results) == 14


def test_environment_is_cleared():
	result = run(["/usr/bin/env"], Sandbox(env={"FOO": "bar"}))
	assert result.returncode == 0, result.stderr
	env = dict(line.split("=", 1) for line in result.stdout.decode().splitlines())
	assert env == {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8", "FOO": "bar", "PWD": "/tmp"}


def test_paths(tmp_path):
	ro = tmp_path / "ro"
	rw = tmp_path / "rw"
	ro.mkdir()
	rw.mkdir()
	(ro / "in.txt").write_text("hello")

	script = f"cat {ro}/in.txt > {rw}/out.txt && ! touch {ro}/x 2>/dev/null"
	result = run(["/bin/sh", "-c", script], Sandbox(ro_paths=[str(ro)], rw_paths=[str(rw)], cwd=str(rw)))
	assert result.returncode == 0, result.stderr
	assert (rw / "out.txt").read_text() == "hello"
	assert not (ro / "x").exists()


def test_network():
	script = "import socket; socket.getaddrinfo('redis', 6379)"
	assert run(["python3", "-I", "-c", script], Sandbox(network=True)).returncode == 0
	assert run(["python3", "-I", "-c", script], Sandbox(network=False)).returncode != 0


def test_stdin_and_returncode():
	result = run(["/bin/sh", "-c", "cat; exit 3"], stdin=b"some input")
	assert result.returncode == 3
	assert result.stdout == b"some input"
	assert not result.timed_out


def processes_with(marker: str) -> list[str]:
	found = []
	for pid in filter(str.isdigit, os.listdir("/proc")):
		try:
			with open(f"/proc/{pid}/cmdline", "rb") as f:
				if marker.encode() in f.read():
					found.append(pid)
		except OSError:
			pass
	return found


@pytest.mark.parametrize("isolate", [True, False])
def test_timeout_kills_everything(isolate: bool):
	marker = "sandbox-test-" + secrets.token_hex(4)
	sleeper = f"python3 -I -c 'import time; time.sleep(60)' {marker}"
	start = time.monotonic()
	result = run(["/bin/sh", "-c", f"{sleeper} & {sleeper}"], Sandbox(limits=Limits(seconds=1)), isolate=isolate)
	assert result.timed_out
	assert result.returncode is None
	assert time.monotonic() - start < 10

	deadline = time.monotonic() + 5
	while processes_with(marker) and time.monotonic() < deadline:
		time.sleep(0.1)
	assert processes_with(marker) == []


class Interrupted(Exception):
	pass


@pytest.mark.parametrize("isolate", [True, False])
def test_interrupt_kills_everything(isolate: bool):
	marker = "sandbox-test-" + secrets.token_hex(4)
	sleeper = f"python3 -I -c 'import time; time.sleep(60)' {marker}"

	def interrupt(signum, frame):
		raise Interrupted()

	old_handler = signal.signal(signal.SIGALRM, interrupt)
	try:
		signal.setitimer(signal.ITIMER_REAL, 1)
		with pytest.raises(Interrupted):
			run(["/bin/sh", "-c", f"{sleeper} & {sleeper}"], isolate=isolate)
	finally:
		signal.setitimer(signal.ITIMER_REAL, 0)
		signal.signal(signal.SIGALRM, old_handler)

	deadline = time.monotonic() + 5
	while processes_with(marker) and time.monotonic() < deadline:
		time.sleep(0.1)
	assert processes_with(marker) == []


def test_time_limit_caps_commands():
	start = time.monotonic()
	with sandbox.time_limit(1):
		assert run(["sleep", "60"], Sandbox(limits=Limits(seconds=60))).timed_out
		# A longer inner limit doesn't extend it, and once it has passed commands are stopped at once
		with sandbox.time_limit(60):
			assert run(["sleep", "60"]).timed_out
	assert time.monotonic() - start < 10
	assert run(["sleep", "2"]).returncode == 0


def test_output_is_capped():
	result = run(["python3", "-I", "-c", "print('x' * 100000)"], Sandbox(limits=Limits(output_bytes=1000)))
	assert result.returncode == 0
	assert result.stdout == b"x" * 1000
	assert result.truncated


def test_memory_limit():
	result = run(["python3", "-I", "-c", "bytearray(512 << 20)"], Sandbox(limits=Limits(memory_bytes=256 << 20)))
	assert result.returncode != 0
	assert b"MemoryError" in result.stderr


def test_file_size_limit(tmp_path):
	script = f"dd if=/dev/zero of={tmp_path}/f bs=1M count=4"
	result = run(["/bin/sh", "-c", script], Sandbox(rw_paths=[str(tmp_path)], limits=Limits(file_bytes=1 << 20)))
	assert result.returncode != 0
	assert os.path.getsize(tmp_path / "f") <= 1 << 20


def test_not_isolated_keeps_worker_environment(monkeypatch):
	monkeypatch.setenv("https_proxy", "http://proxy.example:3128")
	monkeypatch.setenv("FOO", "from worker")
	result = run(["/usr/bin/env"], Sandbox(env={"FOO": "bar"}), isolate=False)
	assert result.returncode == 0, result.stderr
	env = dict(line.split("=", 1) for line in result.stdout.decode().splitlines())
	assert env == {**os.environ, "FOO": "bar"}


def test_stderr_over_limit_keeps_stdout():
	script = "import sys; print('ok'); sys.stderr.write('x' * 100000)"
	result = run(["python3", "-I", "-c", script], Sandbox(limits=Limits(output_bytes=1000)))
	assert result.returncode == 0
	assert result.stdout == b"ok\n"
	assert len(result.stderr) == 1000
	assert not result.truncated


def test_children_left_holding_pipes_are_killed():
	marker = "sandbox-test-" + secrets.token_hex(4)
	sleeper = f"python3 -I -c 'import time; time.sleep(60)' {marker}"
	start = time.monotonic()
	result = run(["/bin/sh", "-c", f"{sleeper} & echo done"], isolate=False)
	assert result.returncode == 0
	assert result.stdout == b"done\n"
	assert time.monotonic() - start < 20

	deadline = time.monotonic() + 5
	while processes_with(marker) and time.monotonic() < deadline:
		time.sleep(0.1)
	assert processes_with(marker) == []


@pytest.mark.parametrize("command, box", [
	(["/no/such/command"], Sandbox()),
	(["/bin/true"], Sandbox(ro_paths=["/no/such/path"])),
])
def test_bwrap_failure(command, box):
	with pytest.raises(SandboxError, match="bwrap failed"):
		run(command, box)


def test_command_failure_is_not_bwrap_failure():
	result = run(["/bin/sh", "-c", "echo 'bwrap: fake' >&2; exit 1"])
	assert result.returncode == 1
	assert result.stderr == b"bwrap: fake\n"


def test_run_python_cleans_strings(monkeypatch):
	def fake_output(output):
		monkeypatch.setattr(sandbox, "run", lambda *args, **kwargs: Result(0, output, b"", False, False))

	fake_output(b'{"result": {"a\\ud800": ["x\\u0000y", "\\udce9"]}}')
	assert sandbox.run_python("release-info", {}) == {"a\ufffd": ["x\ufffdy", "\ufffd"]}

	fake_output(b'{"task_error": "bad \\udce9 name"}')
	with pytest.raises(TaskError) as e:
		sandbox.run_python("release-info", {})
	assert e.value.value == "bad \ufffd name"


def test_run_python_output_over_limit_is_task_error(monkeypatch):
	monkeypatch.setattr(sandbox, "run", lambda *args, **kwargs: Result(0, b'{"result": "x', b"", False, True))
	with pytest.raises(TaskError, match="too much metadata"):
		sandbox.run_python("release-info", {})

	monkeypatch.setattr(sandbox, "run", lambda *args, **kwargs: Result(1, b'{"result": "x', b"crash", False, True))
	with pytest.raises(SandboxError, match="exit code 1: crash"):
		sandbox.run_python("release-info", {})
