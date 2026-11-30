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
from typing import Collection, List, Optional, Set, Tuple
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


def _submodule_paths(repo_dir: str, work_dir: str, allowed_hosts: Collection[str], isolate: bool) -> List[str]:
	if not isolate:
		return impl_git.read_submodule_paths(repo_dir, allowed_hosts)

	paths = sandbox.run_python("submodule-paths", {"repo_dir": repo_dir, "allowed_hosts": list(allowed_hosts)},
			Sandbox(ro_paths=[work_dir]))

	# Re-validate sandbox output; accidental duplicates already raised TaskError inside the sandbox
	if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
		raise MaliciousContentError(f"Submodule paths are not a list of strings: {paths!r:.200}")
	for path in paths:
		check_submodule_path(path)
	if len({path.lower() for path in paths}) != len(paths):
		raise MaliciousContentError("Submodule paths are not unique")
	return paths


# The worker drives the loop: each level is checked without network before it is fetched
def _update_submodules(repo_dir: str, work_dir: str, allowed_hosts: Collection[str], deadline: float, isolate: bool,
		depth: int = 1, count: int = 0) -> int:
	paths = _submodule_paths(repo_dir, work_dir, allowed_hosts, isolate)
	if len(paths) == 0:
		return count

	if depth > MAX_SUBMODULE_DEPTH:
		raise TaskError(f"Submodules are nested more than {MAX_SUBMODULE_DEPTH} levels deep")

	count += len(paths)
	if count > MAX_SUBMODULES:
		raise TaskError(f"Too many submodules, the limit is {MAX_SUBMODULES}")

	timeout = deadline - time.monotonic()
	if timeout <= 0:
		raise TaskError("Timed out fetching submodules")

	_run_git(["submodule", "update", "--init", "--"] + paths, timeout, cwd=repo_dir, isolate=isolate, network=True,
			work_dir=work_dir)

	for path in paths:
		count = _update_submodules(os.path.join(repo_dir, path), work_dir, allowed_hosts, deadline, isolate, depth + 1,
				count)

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

		# Made before anything is fetched, so that what the fetch writes can't change where the repo is
		repo = git.Repo.init(git_dir)
		repo.git.update_environment(**GIT_ENV)
		origin = repo.create_remote("origin", url=git_url)
		assert origin.exists()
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
