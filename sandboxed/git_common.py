# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

import re
from typing import Collection, List, Optional
from urllib.parse import urlsplit

from git import GitCommandError
from git.util import remove_password_if_present

from . import sandbox
from .errors import MaliciousContentError, TaskError
from .sandbox import Limits, Sandbox

GIT_ENV = {
	"GIT_TERMINAL_PROMPT": "0",
	"GIT_CONFIG_NOSYSTEM": "1",
	"GIT_CONFIG_GLOBAL": "/dev/null",
	# Overrides any protocol.*.allow config, and is inherited by submodule clones
	"GIT_ALLOW_PROTOCOL": "https",
	"GIT_HTTP_LOW_SPEED_LIMIT": "1000",
	"GIT_HTTP_LOW_SPEED_TIME": "30",
	"GIT_ATTR_NOSYSTEM": "1",
	"GIT_CONFIG_COUNT": "3",
	"GIT_CONFIG_KEY_0": "core.symlinks",
	"GIT_CONFIG_VALUE_0": "false",
	# GIT_CONFIG_GLOBAL doesn't stop ~/.config/git/attributes being read
	"GIT_CONFIG_KEY_1": "core.attributesFile",
	"GIT_CONFIG_VALUE_1": "/dev/null",
	# Redirects could otherwise lead the worker to internal hosts
	"GIT_CONFIG_KEY_2": "http.followRedirects",
	"GIT_CONFIG_VALUE_2": "false",
}

MAX_ARCHIVE_FILES = 50000

# Regular files, 0644 and 0755
ZIP_FILE_ATTRS = (0o100644 << 16, 0o100755 << 16)

# Seconds before a git network operation is killed
GIT_TIMEOUT = 15
GIT_FETCH_TIMEOUT = 300

# Limits for a git command. The container's memory limit applies on top, and mmap'd packs count to the address space.
GIT_MEMORY = 4 << 30
GIT_FILE_SIZE = 2 << 30
GIT_OUTPUT = 64 << 20

# Kept out of error messages, which are shown to users and stored. The database rejects NUL.
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


# Runs git in a sandbox that can only write to work_dir and read read_dir, with network if asked for.
# Not isolated when `isolate` is False, but git's helper processes are still killed on timeout.
def run_git(args: List[str], timeout: float, cwd: Optional[str] = None, input: Optional[str] = None, *,
		isolate: bool, network: bool = False, work_dir: Optional[str] = None, read_dir: Optional[str] = None) -> str:
	command = remove_password_if_present(["git"] + args)
	box = Sandbox(network=network, rw_paths=[work_dir] if work_dir else [], ro_paths=[read_dir] if read_dir else [],
			cwd=cwd,
			env={**GIT_ENV, "LANGUAGE": "C", "LC_ALL": "C"},
			limits=Limits(seconds=timeout, memory_bytes=GIT_MEMORY, file_bytes=GIT_FILE_SIZE, output_bytes=GIT_OUTPUT))
	stdin = b"" if input is None else input.encode("utf-8", "surrogateescape")
	result = sandbox.run(["git"] + args, box, stdin=stdin, isolate=isolate)

	stderr = CONTROL_CHARS.sub("", result.stderr[-sandbox.MAX_ERROR_LENGTH:].decode("utf-8", "replace"))
	if result.timed_out:
		raise GitCommandError(command, "timeout", f"Timed out after {timeout:.0f} seconds")
	if result.returncode != 0:
		raise GitCommandError(command, result.returncode, stderr)
	if result.truncated:
		raise TaskError(f"Too much output from git {args[0]}")

	return result.stdout.decode("utf-8", "surrogateescape")


def git_error_message(e: GitCommandError) -> str:
	return str(e.stderr).replace("stderr: ", "").strip()


# Returns the https URL to fetch from, or throws `TaskError` if the host isn't allowed.
def generate_git_url(urlstr: str, allowed_hosts: Collection[str]) -> str:
	try:
		url = urlsplit(urlstr.strip())
	except ValueError:
		raise TaskError(f"Git URL is not valid: {urlstr!r}") from None

	if url.hostname is None or url.hostname not in {host.lower() for host in allowed_hosts}:
		raise TaskError(f"Git host '{url.hostname or urlstr}' is not allowed. Please ask an editor to add it.")

	return "https://" + url.hostname + url.path


def check_submodule_url(path: str, url: str, allowed_hosts: Collection[str]):
	# Option injection and git's transport helpers such as ext::
	# file: URLs aren't included, as `git submodule add` with a local path makes one by accident
	if url.startswith("-") or re.match(r"[A-Za-z][A-Za-z0-9+.-]*::", url) is not None:
		raise MaliciousContentError(f"Submodule '{path}' has a URL that is not allowed: {url!r}")

	if not url.startswith("https://"):
		raise TaskError(f"Submodule '{path}' has a URL that doesn't use https://: {url!r}")

	expected = generate_git_url(url, allowed_hosts)
	if url != expected:
		raise TaskError(f"Submodule '{path}' has a URL that is not allowed: {url!r}. Please use {expected!r} instead.")


def check_submodule_path(path: str):
	parts = path.split("/")
	if path.startswith("-") or any(part == ".." or part.lower() == ".git" for part in parts):
		raise MaliciousContentError(f"Submodule path is not allowed: {path!r}")

	if re.fullmatch(r"[A-Za-z0-9._/-]+", path) is None or any(part in ("", ".") for part in parts):
		raise TaskError(f"Submodule path is not allowed: {path!r}")
