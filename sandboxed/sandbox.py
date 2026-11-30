# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

"""Runs commands on untrusted content in a bubblewrap sandbox. See docs/sandbox.md."""

import contextlib
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import IO, Any, Mapping, Optional, Sequence

from .errors import LuantiCheckError, MaliciousContentError, TaskError

SYSTEM_DIRS = ["/usr", "/lib", "/lib64", "/bin", "/sbin", "/etc/ssl"]
NETWORK_FILES = ["/etc/resolv.conf", "/etc/hosts"]
DEVICES = ["/dev/null", "/dev/zero", "/dev/random", "/dev/urandom"]
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
TMP = "/tmp"  # noqa: S108 - a new tmpfs in the sandbox

# The folder that holds the sandboxed package
PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_ERROR_LENGTH = 2000

# JSON can carry lone surrogates and NUL, which the database rejects
UNSTORABLE = re.compile(r"[\ud800-\udfff\x00]")


class SandboxError(Exception):
	pass


ERRORS = {"task_error": TaskError, "malicious": MaliciousContentError, "check_error": LuantiCheckError}

_deadline: ContextVar[Optional[float]] = ContextVar("sandbox_deadline", default=None)


@contextlib.contextmanager
def time_limit(seconds: float):
	"""Commands run within are killed once `seconds` have passed, even if their own limit is longer."""
	deadline = time.monotonic() + seconds
	outer = _deadline.get()
	token = _deadline.set(deadline if outer is None else min(outer, deadline))
	try:
		yield
	finally:
		_deadline.reset(token)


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
	truncated: bool               # stdout went over output_bytes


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


def bwrap_args(box: Sandbox, status_fd: Optional[int] = None) -> list[str]:
	args = [
		bwrap_path(),
		"--unshare-all", "--unshare-user", "--disable-userns",
		"--die-with-parent", "--new-session", "--cap-drop", "ALL",
		"--clearenv",
	]
	if status_fd is not None:
		args += ["--json-status-fd", str(status_fd)]
	args += [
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
	# bwrap's root is a tmpfs with no size limit
	args += ["--remount-ro", "/", "--chdir", box.cwd or TMP, "--"]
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


# Closes the stream itself, so its fd number can't be reused while this still reads from it
def read_capped(stream: IO[bytes], cap: int, out: list[bytes], truncated: list[bool]):
	try:
		fd = stream.fileno()
		size = 0
		while chunk := os.read(fd, 65536):
			if size + len(chunk) > cap:
				chunk = chunk[:cap - size]
				truncated[0] = True
			size += len(chunk)
			if chunk:
				out.append(chunk)
	finally:
		stream.close()


def write_input(stream: IO[bytes], data: bytes):
	try:
		with stream:
			stream.write(data)
	except BrokenPipeError:
		pass


def _kill_group(pid: int):
	try:
		os.killpg(pid, signal.SIGKILL)
	except ProcessLookupError:
		pass


def _read_available(fd: int) -> bytes:
	os.set_blocking(fd, False)
	chunks = []
	try:
		while chunk := os.read(fd, 65536):
			chunks.append(chunk)
	except BlockingIOError:
		pass
	return b"".join(chunks)


# bwrap only reports an exit code for a command it started, not when its own setup failed
def _command_started(status: bytes) -> bool:
	for line in status.splitlines():
		try:
			if "exit-code" in json.loads(line):
				return True
		except (ValueError, TypeError):
			pass
	return False


def run(command: Sequence[str], box: Optional[Sandbox] = None, stdin: bytes = b"", isolate: bool = True) -> Result:
	"""
	With `isolate` False, runs with the same limits but no isolation, for when the sandbox is disabled. It then keeps
	the worker's environment, such as proxy settings, under the box's.

	:raises SandboxError: if bwrap couldn't start the command
	"""
	box = box or Sandbox()
	limits = box.limits
	timeout = limits.seconds
	deadline = _deadline.get()
	if deadline is not None:
		timeout = max(0.0, min(timeout, deadline - time.monotonic()))
	status_r, status_w = os.pipe()
	try:
		if isolate:
			args = bwrap_args(box, status_w) + list(command)
			env: dict[str, str] = {}
			cwd = None
		else:
			args = list(command)
			env = {**os.environ, **box.env}
			cwd = box.cwd

		try:
			proc = subprocess.Popen(args, env=env, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,  # noqa: S603 - argument list, no shell
					stderr=subprocess.PIPE, preexec_fn=set_limits(limits), start_new_session=True,
					pass_fds=(status_w,) if isolate else ())
		finally:
			os.close(status_w)
		assert proc.stdin and proc.stdout and proc.stderr

		try:
			outputs: list[list[bytes]] = [[], []]
			truncated = [[False], [False]]
			threads = [threading.Thread(target=read_capped, args=(stream, limits.output_bytes, out, flag), daemon=True)
					for stream, out, flag in zip((proc.stdout, proc.stderr), outputs, truncated, strict=True)]
			threads.append(threading.Thread(target=write_input, args=(proc.stdin, stdin), daemon=True))
			for thread in threads:
				thread.start()

			timed_out = False
			try:
				proc.wait(timeout=timeout)
			except subprocess.TimeoutExpired:
				timed_out = True
				# Inside the sandbox, killing bwrap is enough: --die-with-parent then ends its pid namespace
				_kill_group(proc.pid)
				proc.wait()

			for thread in threads:
				thread.join(timeout=5)
			if any(thread.is_alive() for thread in threads):
				# Children that outlived it hold its pipes open, and are still in its process group
				_kill_group(proc.pid)
				for thread in threads:
					thread.join(timeout=5)
		except BaseException:
			# Such as a Celery soft time limit, which leaves the worker running
			_kill_group(proc.pid)
			proc.wait()
			raise

		status = _read_available(status_r)
	finally:
		os.close(status_r)

	stderr = b"".join(outputs[1])
	if isolate and not timed_out and not _command_started(status):
		raise SandboxError("bwrap failed: " + stderr[-MAX_ERROR_LENGTH:].decode(errors="replace"))

	return Result(
		returncode=None if timed_out else proc.returncode,
		stdout=b"".join(outputs[0]),
		stderr=stderr,
		timed_out=timed_out,
		truncated=truncated[0][0],
	)


def _clean_strings(value: Any) -> Any:
	if isinstance(value, str):
		return UNSTORABLE.sub("\ufffd", value)
	if isinstance(value, list):
		return [_clean_strings(x) for x in value]
	if isinstance(value, dict):
		return {_clean_strings(k): _clean_strings(v) for k, v in value.items()}
	return value


def run_python(entry: str, args: Mapping[str, Any], box: Optional[Sandbox] = None) -> Any:
	"""Runs `python -m sandboxed <entry>` in the sandbox, and returns its result. See sandboxed/__main__.py."""
	box = box or Sandbox()
	# A venv's python can be a symlink into the base install
	prefixes = {sys.prefix, sys.base_prefix}
	box = replace(box, ro_paths=[*box.ro_paths, *sorted(prefixes), os.path.join(PACKAGE_ROOT, "sandboxed")],
			cwd=PACKAGE_ROOT)
	result = run([sys.executable, "-B", "-s", "-m", "sandboxed", entry], box, stdin=json.dumps(args).encode())
	if result.timed_out:
		raise TaskError("Timed out reading the package")
	if result.returncode == 0 and result.truncated:
		raise TaskError(f"The package has too much metadata to read, such as a large .cdb.json. The limit is "
				f"{box.limits.output_bytes // 1024} KB")

	try:
		if result.returncode != 0:
			raise ValueError()
		output = _clean_strings(json.loads(result.stdout))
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
