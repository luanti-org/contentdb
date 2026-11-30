# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

import contextlib
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import zlib
from typing import Collection, List, NamedTuple, Optional, Set, Tuple
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

import git
import gitdb
from git import GitCommandError

from . import sandbox
from .errors import MaliciousContentError, TaskError
from .files import get_temp_dir
from .git_common import (
	GIT_ENV,
	GIT_FETCH_TIMEOUT,
	GIT_TIMEOUT,
	MAX_ARCHIVE_FILES,
	ZIP_FILE_ATTRS,
	check_submodule_path,
	check_submodule_url,
	generate_git_url,
	git_error_message,
	run_git as _run_git,
)
from .impl import git as impl_git
from .sandbox import Limits, Sandbox

MAX_SUBMODULE_DEPTH = 5
MAX_SUBMODULES = 200

ARCHIVE_TIMEOUT = 300
ARCHIVE_FILE_SIZE = 400 << 20

HASH = re.compile(r"[0-9a-f]{40}")


class Submodule(NamedTuple):
	path: str
	url: str
	commit: str


def _read_submodules(repo_dir: str, work_dir: str, allowed_hosts: Collection[str], isolate: bool) -> List[Submodule]:
	if isolate:
		modules = sandbox.run_python("submodules", {"repo_dir": repo_dir, "allowed_hosts": list(allowed_hosts)},
				Sandbox(ro_paths=[work_dir]))
	else:
		modules = impl_git.read_submodules(repo_dir, allowed_hosts)

	# Checked again in case the sandbox was taken over; accidental mistakes already raised TaskError inside it
	if not isinstance(modules, list) or not all(isinstance(module, dict) and set(module) == set(Submodule._fields) and
			all(isinstance(value, str) for value in module.values()) for module in modules):
		raise MaliciousContentError(f"Submodules are not a list of path, url and commit: {modules!r:.200}")
	ret = [Submodule(**module) for module in modules]
	for module in ret:
		check_submodule_path(module.path)
		check_submodule_url(module.path, module.url, allowed_hosts)
		if not HASH.fullmatch(module.commit):
			raise MaliciousContentError(f"Submodule '{module.path}' has a commit that is not valid: {module.commit!r:.100}")
	if len({module.path.lower() for module in ret}) != len(ret):
		raise MaliciousContentError("Submodule paths are not unique")
	return ret


# git checkout leaves an empty folder for each submodule, unless a link or a repo was planted there
def _submodule_dir(repo_dir: str, path: str) -> str:
	full_path = repo_dir
	for part in path.split("/"):
		full_path = os.path.join(full_path, part)
		try:
			is_dir = stat.S_ISDIR(os.lstat(full_path).st_mode)
		except FileNotFoundError:
			is_dir = False
		if not is_dir:
			raise MaliciousContentError(f"Submodule folder is not a folder: {path!r}")
	if len(os.listdir(full_path)) > 0:
		raise MaliciousContentError(f"Submodule folder is not empty: {path!r}")
	return full_path


# Made by the worker, so that what a sandboxed command writes can't change where the repo is or where it fetches from
def _init_repo(path: str, url: str) -> git.Repo:
	repo = git.Repo.init(path)
	repo.git.update_environment(**GIT_ENV)
	origin = repo.create_remote("origin", url=url)
	assert origin.exists()
	return repo


def _time_left(deadline: float) -> float:
	timeout = deadline - time.monotonic()
	if timeout <= 0:
		raise TaskError("Timed out fetching submodules")
	return timeout


# Fetches into a new repo that only it can write to, then checks out without network
def _fetch_submodule(sub_dir: str, module: Submodule, deadline: float, isolate: bool):
	_init_repo(sub_dir, module.url)
	try:
		_run_git(["fetch", "--depth=1", "origin", module.commit], _time_left(deadline), cwd=sub_dir, isolate=isolate,
				network=True, work_dir=sub_dir)
	except GitCommandError as e:
		if e.status == "timeout":
			raise
		# Servers that only speak git's protocol v0 refuse to fetch a commit by its hash
		_run_git(["fetch", "origin"], _time_left(deadline), cwd=sub_dir, isolate=isolate, network=True,
				work_dir=sub_dir)
	_run_git(["checkout", "--end-of-options", module.commit, "--"], _time_left(deadline), cwd=sub_dir,
			isolate=isolate, work_dir=sub_dir)


# The worker drives the loop: each level is checked without network before it is fetched
def _update_submodules(repo_dir: str, work_dir: str, allowed_hosts: Collection[str], deadline: float, isolate: bool,
		depth: int = 1, count: int = 0) -> int:
	modules = _read_submodules(repo_dir, work_dir, allowed_hosts, isolate)
	if len(modules) == 0:
		return count

	if depth > MAX_SUBMODULE_DEPTH:
		raise TaskError(f"Submodules are nested more than {MAX_SUBMODULE_DEPTH} levels deep")

	count += len(modules)
	if count > MAX_SUBMODULES:
		raise TaskError(f"Too many submodules, the limit is {MAX_SUBMODULES}")

	sub_dirs = [_submodule_dir(repo_dir, module.path) for module in modules]
	for sub_dir, module in zip(sub_dirs, modules, strict=True):
		_fetch_submodule(sub_dir, module, deadline, isolate)

	for sub_dir in sub_dirs:
		count = _update_submodules(sub_dir, work_dir, allowed_hosts, deadline, isolate, depth + 1, count)

	return count


def _raise(err: OSError):
	raise err


# A compromised sandboxed git could plant links for the worker to follow. With core.symlinks off, git makes none.
def _check_tree(root: str):
	for dir_path, dir_names, file_names in os.walk(root, onerror=_raise):
		for name in dir_names + file_names:
			path = os.path.join(dir_path, name)
			mode = os.lstat(path).st_mode
			if not stat.S_ISREG(mode) and not stat.S_ISDIR(mode):
				raise MaliciousContentError("Not a regular file or folder: " + os.path.relpath(path, root))


# Clones a repo from an unvalidated URL.
# Returns a tuple of path and repo on sucess.
# Throws `TaskError` on failure.
@contextlib.contextmanager
def clone_repo(url_str, allowed_hosts: Collection[str], ref=None, recursive=False, *, isolate: bool = True):
	git_dir = os.path.join(tempfile.gettempdir(), secrets.token_hex(5))

	try:
		git_url = generate_git_url(url_str, allowed_hosts)
		print("Cloning from " + git_url)
		os.makedirs(git_dir)

		assert ref != ""

		repo = _init_repo(git_dir, git_url)
		if ref is None:
			_run_git(["fetch", "--depth=1", "origin", "HEAD"], GIT_FETCH_TIMEOUT, cwd=git_dir, isolate=isolate,
					network=True, work_dir=git_dir)
		else:
			_run_git(["fetch", "origin"], GIT_FETCH_TIMEOUT, cwd=git_dir, isolate=isolate, network=True,
					work_dir=git_dir)
		_run_git(["checkout", "--end-of-options", ref or "FETCH_HEAD", "--"], GIT_FETCH_TIMEOUT, cwd=git_dir,
				isolate=isolate, work_dir=git_dir)

		if recursive:
			_update_submodules(git_dir, git_dir, allowed_hosts, time.monotonic() + GIT_FETCH_TIMEOUT, isolate)

		_check_tree(git_dir)

		yield repo
		return

	except GitCommandError as e:
		# This is needed to stop the backtrace being weird
		err = git_error_message(e)

	except gitdb.exc.BadName as e:
		err = "Unable to find the reference " + (ref or "?") + "\n" + str(e)

	finally:
		shutil.rmtree(git_dir, ignore_errors=True)

	raise TaskError(err.strip())


def get_latest_commit(git_url, allowed_hosts: Collection[str], ref_name=None, *, isolate: bool = True):
	git_url = generate_git_url(git_url, allowed_hosts)

	if ref_name:
		ref_name = "refs/heads/" + ref_name
	else:
		ref_name = "HEAD"

	remote_refs = {}
	for ref in _run_git(["ls-remote", "--", git_url], GIT_TIMEOUT, isolate=isolate, network=True).splitlines():
		commit_hash, _, name = ref.partition("\t")
		remote_refs[name] = commit_hash

	commit = remote_refs.get(ref_name)
	if commit is not None and not HASH.fullmatch(commit):
		raise TaskError(f"Unexpected commit hash: {commit!r:.100}")
	return commit


# Read-only git in the sandbox, as a compromised fetch could have planted config for git in the worker to act on
def _query_git(args: List[str], git_dir: str, isolate: bool) -> str:
	output = _run_git(args, GIT_TIMEOUT, cwd=git_dir, isolate=isolate, read_dir=git_dir)
	return output.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


# @returns (tag_name, commit_hash, tag_message)
def get_latest_tag(git_url, allowed_hosts: Collection[str], *, isolate: bool = True) \
		-> Tuple[Optional[str], Optional[str], Optional[str]]:
	git_url = generate_git_url(git_url, allowed_hosts)

	with get_temp_dir() as git_dir:
		repo = git.Repo.init(git_dir)
		repo.git.update_environment(**GIT_ENV)
		repo.create_remote("origin", url=git_url)
		_run_git(["fetch", "origin"], GIT_FETCH_TIMEOUT, cwd=git_dir, isolate=isolate, network=True, work_dir=git_dir)

		refs = _query_git(["for-each-ref", "--sort=creatordate", "--format=%(objectname)\t%(objecttype)\t%(refname)",
				"refs/tags"], git_dir, isolate).split("\n")
		refs = [ref for ref in refs if ref != ""]
		if len(refs) == 0:
			return None, None, None

		fields = refs[-1].split("\t", 2)
		if len(fields) != 3 or not HASH.fullmatch(fields[0]) or not fields[2].startswith("refs/tags/"):
			raise TaskError(f"Unexpected tag from git: {refs[-1]!r:.200}")
		object_hash, object_type, ref_name = fields
		tag = ref_name.removeprefix("refs/tags/")

		# "^{}" means dereference the tag until an actual commit is found
		commit_hash = _query_git(["rev-parse", "--verify", ref_name + "^{}"], git_dir, isolate).strip()
		if not HASH.fullmatch(commit_hash):
			raise TaskError(f"Unexpected commit hash: {commit_hash!r:.100}")

		message: Optional[str] = None
		if object_type == "tag":
			raw_tag = _query_git(["cat-file", "tag", object_hash], git_dir, isolate)
			message = "\n".join(raw_tag.partition("\n\n")[2].splitlines()) or None

		return tag, commit_hash, message


def get_commit_list(git_url: str, allowed_hosts: Collection[str], start: str, end: str, *,
		isolate: bool = True) -> List[str]:
	git_url = generate_git_url(git_url, allowed_hosts)

	with (get_temp_dir() as git_dir):
		repo = git.Repo.init(git_dir)
		repo.git.update_environment(**GIT_ENV)
		repo.create_remote("origin", url=git_url)
		_run_git(["fetch", "origin"], GIT_FETCH_TIMEOUT, cwd=git_dir, isolate=isolate, network=True, work_dir=git_dir)

		output = _query_git(["log", "-z", "--reverse", "--format=%B", "--end-of-options", f"{start}..{end}", "--"],
				git_dir, isolate)
		return [message.split("\n", 1)[0] for message in output.split("\0")[:-1]]


def get_release_notes(git_url: str, allowed_hosts: Collection[str], start: str, end: str, *,
		isolate: bool = True) -> Optional[str]:
	commits = get_commit_list(git_url, allowed_hosts, start, end, isolate=isolate)
	commits = [x for x in commits if not x.startswith("Merge ")]
	if len(commits) == 0:
		return None

	text = "\n".join(map(lambda x: f"- {x}", commits)) + f"\n<!-- auto from {start[0:5]} to {end[0:5]} -->"
	return text.replace("\r\n", "\n")


def get_head_commit(repo_dir: str, *, isolate: bool = True) -> str:
	commit = _run_git(["rev-parse", "--verify", "HEAD^{commit}"], GIT_TIMEOUT, cwd=repo_dir, isolate=isolate,
			read_dir=repo_dir).strip()
	if not HASH.fullmatch(commit):
		raise TaskError(f"Unexpected commit hash: {commit!r:.100}")
	return commit


# The sandbox may have been taken over, so check the zip it made before it is used
def _check_archive(dest_path: str, prefix: str, max_size: int):
	try:
		st = os.lstat(dest_path)
	except FileNotFoundError:
		raise MaliciousContentError("The zip made from Git is missing") from None
	if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
		raise MaliciousContentError("The zip made from Git is not a regular file")

	# Only what create_archive makes. Names are checked as text, as the sandbox could plant symlinks next to the zip.
	try:
		with ZipFile(dest_path) as zf:
			infos = zf.infolist()
			if len(infos) > MAX_ARCHIVE_FILES:
				raise MaliciousContentError(f"The zip made from Git has too many files: {len(infos)}")

			seen: Set[str] = set()
			total_size = 0
			for info in infos:
				name = info.filename
				parts = name.split("/")
				if parts[0] != prefix or len(parts) < 2:
					raise MaliciousContentError(f"The zip made from Git has a file outside {prefix}/: {name!r:.200}")
				if re.search(r"[\x00-\x1f\x7f\\]", name) or any(part in ("", ".", "..") for part in parts):
					raise MaliciousContentError(f"The zip made from Git has a bad file name: {name!r:.200}")
				if name.lower() in seen:
					raise MaliciousContentError(f"The zip made from Git has a file twice: {name!r:.200}")
				seen.add(name.lower())
				if info.external_attr not in ZIP_FILE_ATTRS or info.compress_type != ZIP_DEFLATED or \
						info.flag_bits & 0x1:
					raise MaliciousContentError(f"The zip made from Git has a bad file type: {name!r:.200}")

				# Reading checks the CRCs, and counts what was actually stored rather than the sizes it claims
				with zf.open(info) as f:
					while chunk := f.read(1024 * 1024):
						total_size += len(chunk)
						if total_size > max_size:
							raise MaliciousContentError("The zip made from Git is larger than its limit")
	except (BadZipFile, zlib.error, EOFError) as e:
		raise MaliciousContentError(f"The zip made from Git is not valid: {e}") from e


# Like create_archive, in a sandbox that can only read the repo and write next to dest_path if `isolate`
def archive_repo(repo_dir: str, prefix: str, dest_path: str, max_size: int, *, isolate: bool = True):
	if not isolate:
		impl_git.create_archive(repo_dir, prefix, dest_path, max_size)
		return

	try:
		sandbox.run_python("archive",
				{"repo_dir": repo_dir, "prefix": prefix, "dest_path": dest_path, "max_size": max_size},
				Sandbox(ro_paths=[repo_dir], rw_paths=[os.path.dirname(dest_path)],
						limits=Limits(seconds=ARCHIVE_TIMEOUT, file_bytes=ARCHIVE_FILE_SIZE)))
		_check_archive(dest_path, prefix, max_size)
	except BaseException:
		with contextlib.suppress(OSError):
			os.remove(dest_path)
		raise
