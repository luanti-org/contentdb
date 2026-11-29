# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

"""Runs commands on untrusted content in a bubblewrap sandbox. See docs/sandbox.md."""

import json
import os
import resource
import shutil
import signal
import subprocess
import sys
import threading
from dataclasses import dataclass, field, replace
from typing import IO, Any, Mapping, Optional, Sequence

from .errors import MaliciousContentError, TaskError
from .luanticheck import LuantiCheckError

SYSTEM_DIRS = ["/usr", "/lib", "/bin", "/sbin", "/etc/ssl"]
NETWORK_FILES = ["/etc/resolv.conf", "/etc/hosts"]
DEVICES = ["/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"]
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
TMP = "/tmp"  # noqa: S108 - a new tmpfs in the sandbox

# The folder that holds the sandboxed package
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_ERROR_LENGTH = 2000


class SandboxError(Exception):
	pass


ERRORS = {"task_error": TaskError, "malicious": MaliciousContentError, "check_error": LuantiCheckError}


@dataclass
class Limits:
	seconds: float = 120
	memory_bytes: int = 2 << 30   # address space
	file_bytes: int = 1 << 30     # largest file it can write
	tmp_bytes: int = 64 << 20     # size of /tmp
	open_files: int = 256
	output_bytes: int = 1 << 20   # per stream, the rest is dropped


@dataclass
class Result:
	returncode: Optional[int]     # None if it was killed for taking too long
	stdout: bytes
	stderr: bytes
	timed_out: bool
	truncated: bool               # stdout or stderr went over output_bytes


@dataclass
class Sandbox:
	ro_paths: Sequence[str] = ()
	rw_paths: Sequence[str] = ()
	network: bool = False
	env: Mapping[str, str] = field(default_factory=dict)
	limits: Limits = field(default_factory=Limits)
	cwd: Optional[str] = None


def bwrap_path() -> str:
	path = shutil.which("bwrap")
	if not path:
		raise SandboxError("bubblewrap not found")
	return path


def bwrap_args(box: Sandbox) -> list[str]:
	args = [
		bwrap_path(),
		"--unshare-all", "--unshare-user", "--disable-userns",
		"--die-with-parent", "--new-session", "--cap-drop", "ALL",
		"--clearenv",
		"--proc", "/proc",
		# A small read-only /dev; bwrap's --dev would give an unlimited /dev/shm
		"--size", str(1 << 20), "--tmpfs", "/dev",
	]
	for dev in DEVICES:
		args += ["--dev-bind", dev, dev]
	args += [
		"--symlink", "/proc/self/fd", "/dev/fd",
		"--remount-ro", "/dev",
		"--size", str(box.limits.tmp_bytes), "--tmpfs", TMP,
	]
	for path in SYSTEM_DIRS:
		args += ["--ro-bind-try", path, path]
	if box.network:
		args.append("--share-net")
		for path in NETWORK_FILES:
			args += ["--ro-bind-try", path, path]
	for path in box.ro_paths:
		args += ["--ro-bind", path, path]
	for path in box.rw_paths:
		args += ["--bind", path, path]
	for key, value in sandbox_env(box).items():
		args += ["--setenv", key, value]
	args += ["--chdir", box.cwd or TMP, "--"]
	return args


def sandbox_env(box: Sandbox) -> dict[str, str]:
	return {"PATH": DEFAULT_PATH, "HOME": TMP, "LANG": "C.UTF-8", **box.env}


# Never above the current hard limit, which a command run inside a sandbox can't raise
def _lower_limit(kind: int, value: int):
	hard = resource.getrlimit(kind)[1]
	if hard != resource.RLIM_INFINITY:
		value = min(value, hard)
	resource.setrlimit(kind, (value, value))


def set_limits(limits: Limits):
	def apply():
		_lower_limit(resource.RLIMIT_AS, limits.memory_bytes)
		_lower_limit(resource.RLIMIT_FSIZE, limits.file_bytes)
		_lower_limit(resource.RLIMIT_NOFILE, limits.open_files)
		_lower_limit(resource.RLIMIT_CORE, 0)
	return apply


def read_capped(fd: int, cap: int, out: list[bytes], truncated: list[bool]):
	size = 0
	while chunk := os.read(fd, 65536):
		if size + len(chunk) > cap:
			chunk = chunk[:cap - size]
			truncated[0] = True
		size += len(chunk)
		if chunk:
			out.append(chunk)


def write_input(stream: IO[bytes], data: bytes):
	try:
		stream.write(data)
	except BrokenPipeError:
		pass
	finally:
		try:
			stream.close()
		except BrokenPipeError:
			pass


def run(command: Sequence[str], box: Optional[Sandbox] = None, stdin: bytes = b"", isolate: bool = True) -> Result:
	"""With `isolate` False, runs with the same environment and limits but no isolation, for dev and tests."""
	box = box or Sandbox()
	if isolate:
		args = bwrap_args(box) + list(command)
		env: dict[str, str] = {}
		cwd = None
	else:
		args = list(command)
		env = sandbox_env(box)
		cwd = box.cwd

	limits = box.limits
	proc = subprocess.Popen(args, env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,  # noqa: S603 - argument list, no shell
			stderr=subprocess.PIPE, preexec_fn=set_limits(limits), start_new_session=True)
	assert proc.stdin and proc.stdout and proc.stderr

	outputs: list[list[bytes]] = [[], []]
	truncated = [False]
	threads = [threading.Thread(target=read_capped, args=(stream.fileno(), limits.output_bytes, out, truncated),
			daemon=True) for stream, out in zip((proc.stdout, proc.stderr), outputs, strict=True)]
	threads.append(threading.Thread(target=write_input, args=(proc.stdin, stdin), daemon=True))
	for thread in threads:
		thread.start()

	timed_out = False
	try:
		proc.wait(timeout=limits.seconds)
	except subprocess.TimeoutExpired:
		timed_out = True
		# Inside the sandbox, killing bwrap is enough: --die-with-parent then ends its pid namespace
		try:
			os.killpg(proc.pid, signal.SIGKILL)
		except ProcessLookupError:
			pass
		proc.wait()

	for thread in threads:
		thread.join(timeout=5)
	proc.stdout.close()
	proc.stderr.close()

	return Result(
		returncode=None if timed_out else proc.returncode,
		stdout=b"".join(outputs[0]),
		stderr=b"".join(outputs[1]),
		timed_out=timed_out,
		truncated=truncated[0],
	)


def run_python(entry: str, args: Mapping[str, Any], box: Optional[Sandbox] = None) -> Any:
	"""Runs `python -m sandboxed <entry>` in the sandbox, and returns its result. See sandboxed/__main__.py."""
	box = box or Sandbox()
	box = replace(box, ro_paths=[*box.ro_paths, sys.prefix, os.path.join(PACKAGE_ROOT, "sandboxed")], cwd=PACKAGE_ROOT)
	result = run([sys.executable, "-B", "-s", "-m", "sandboxed", entry], box, stdin=json.dumps(args).encode())
	if result.timed_out:
		raise TaskError("Timed out reading the package")

	try:
		if result.returncode != 0 or result.truncated:
			raise ValueError()
		output = json.loads(result.stdout)
		if not isinstance(output, dict) or len(output) != 1:
			raise ValueError()
		[(kind, value)] = output.items()
	except (ValueError, RecursionError):
		raise SandboxError(f"{entry} failed with exit code {result.returncode}: " +
				result.stderr[-MAX_ERROR_LENGTH:].decode(errors="replace")) from None

	if kind == "result":
		return value
	elif kind in ERRORS and isinstance(value, str):
		raise ERRORS[kind](value[:MAX_ERROR_LENGTH])
	raise SandboxError(f"{entry} returned an unknown result: {kind!r}")
