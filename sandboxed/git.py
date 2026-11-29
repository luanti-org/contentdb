# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>


import contextlib
from typing import Collection, Dict, List, Optional, Set, Tuple

import git
import gitdb
import os
import re
import shutil
import secrets
import stat
import tempfile
import time
import zlib
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile, ZipInfo, ZIP_DEFLATED

from git import GitCommandError
from git.util import remove_password_if_present

from . import sandbox
from .errors import TaskError, MaliciousContentError
from .files import get_temp_dir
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

MAX_SUBMODULE_DEPTH = 5
MAX_SUBMODULES = 200
MAX_ARCHIVE_FILES = 50000

# 1980-01-01, the earliest time a zip can store
ZIP_MIN_TIME = 315532800
# 2107-12-31 23:59:58, the latest
ZIP_MAX_TIME = 4354819198

# Regular files, 0644 and 0755
ZIP_FILE_ATTRS = (0o100644 << 16, 0o100755 << 16)

# Seconds before a git network operation is killed
GIT_TIMEOUT = 15
GIT_FETCH_TIMEOUT = 300

# Limits for a git command. The container's memory limit applies on top, and mmap'd packs count to the address space.
GIT_MEMORY = 4 << 30
GIT_FILE_SIZE = 2 << 30
GIT_OUTPUT = 64 << 20

ARCHIVE_TIMEOUT = 300
ARCHIVE_FILE_SIZE = 400 << 20


# Runs git in a sandbox that can only write to work_dir and read read_dir, with network if asked for.
# Not isolated when `isolate` is False, but git's helper processes are still killed on timeout.
def _run_git(args: List[str], timeout: float, cwd: Optional[str] = None, input: Optional[str] = None, *,
		isolate: bool = False, network: bool = False, work_dir: Optional[str] = None, read_dir: Optional[str] = None) -> str:
	command = remove_password_if_present(["git"] + args)
	box = Sandbox(network=network, rw_paths=[work_dir] if work_dir else [], ro_paths=[read_dir] if read_dir else [],
			cwd=cwd,
			env={**GIT_ENV, "LANGUAGE": "C", "LC_ALL": "C"},
			limits=Limits(seconds=timeout, memory_bytes=GIT_MEMORY, file_bytes=GIT_FILE_SIZE, output_bytes=GIT_OUTPUT))
	stdin = b"" if input is None else input.encode("utf-8", "surrogateescape")
	result = sandbox.run(["git"] + args, box, stdin=stdin, isolate=isolate)

	stderr = result.stderr.decode("utf-8", "replace")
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


def _git_in(path: str) -> git.Git:
	g = git.Git(path)
	g.update_environment(**GIT_ENV)
	return g


def _read_gitmodules(repo_dir: str) -> Dict[str, Dict[str, str]]:
	if not os.path.isfile(os.path.join(repo_dir, ".gitmodules")):
		return {}

	try:
		output = _git_in(repo_dir).config("-f", ".gitmodules", "-z", "--get-regexp", r"^submodule\.")
	except GitCommandError as e:
		if e.status == 1:
			return {}
		raise

	modules: Dict[str, Dict[str, str]] = {}
	for entry in filter(None, output.split("\0")):
		key, _, value = entry.partition("\n")
		name, _, field = key[len("submodule."):].rpartition(".")
		modules.setdefault(name, {})[field] = value
	return modules


def _check_submodule_path(path: str):
	parts = path.split("/")
	if path.startswith("-") or any(part == ".." or part.lower() == ".git" for part in parts):
		raise MaliciousContentError(f"Submodule path is not allowed: {path!r}")

	if re.fullmatch(r"[A-Za-z0-9._/-]+", path) is None or any(part in ("", ".") for part in parts):
		raise TaskError(f"Submodule path is not allowed: {path!r}")


# Git stores the submodule at .git/modules/<name>, so ".." would escape that dir
def _check_submodule_name(name: str):
	if re.search(r"[\x00-\x1f\x7f]", name) is not None or name.startswith("-") or \
			any(part == ".." for part in re.split(r"[/\\]", name)):
		raise MaliciousContentError(f"Submodule name is not allowed: {name!r}")

	if "\\" in name or any(part == "" for part in name.split("/")):
		raise TaskError(f"Submodule name is not allowed: {name!r}")


def _check_submodule_url(path: str, url: str, allowed_hosts: Collection[str]):
	# Option injection and git's transport helpers such as ext::
	# file: URLs aren't included, as `git submodule add` with a local path makes one by accident
	if url.startswith("-") or re.match(r"[A-Za-z][A-Za-z0-9+.-]*::", url) is not None:
		raise MaliciousContentError(f"Submodule '{path}' has a URL that is not allowed: {url!r}")

	if not url.startswith("https://"):
		raise TaskError(f"Submodule '{path}' has a URL that doesn't use https://: {url!r}")

	expected = generate_git_url(url, allowed_hosts)
	if url != expected:
		raise TaskError(f"Submodule '{path}' has a URL that is not allowed: {url!r}. Please use {expected!r} instead.")


def _check_submodules(modules: Dict[str, Dict[str, str]], allowed_hosts: Collection[str]) -> List[str]:
	paths = []
	seen: Set[str] = set()
	for name, fields in modules.items():
		_check_submodule_name(name)
		path = fields.get("path")
		url = fields.get("url")
		if path is None or url is None:
			raise TaskError(f"Submodule {name!r} needs both a path and a url")

		_check_submodule_path(path)
		if path.lower() in seen:
			raise TaskError(f"Submodule path is used twice: {path!r}")
		seen.add(path.lower())

		_check_submodule_url(path, url, allowed_hosts)
		paths.append(path)

	return paths


def _ls_files(repo_dir: str) -> List[Tuple[str, str]]:
	ret = []
	for entry in filter(None, _git_in(repo_dir).ls_files("-z", "--stage").split("\0")):
		info, _, path = entry.partition("\t")
		ret.append((info.split(" ")[0], path))
	return ret


def _get_gitlinks(repo_dir: str) -> Set[str]:
	return {path for mode, path in _ls_files(repo_dir) if mode == "160000"}


# The paths of the submodules to fetch in repo_dir, after checking them. Runs in the sandbox, see __main__.py.
def read_submodule_paths(repo_dir: str, allowed_hosts: Collection[str]) -> List[str]:
	modules = _read_gitmodules(repo_dir)
	if len(modules) == 0:
		return []

	gitlinks = _get_gitlinks(repo_dir)
	return _check_submodules({name: fields for name, fields in modules.items()
			if fields.get("path") in gitlinks}, allowed_hosts)


def _submodule_paths(repo_dir: str, work_dir: str, allowed_hosts: Collection[str], isolate: bool) -> List[str]:
	if not isolate:
		return read_submodule_paths(repo_dir, allowed_hosts)

	paths = sandbox.run_python("submodule-paths", {"repo_dir": repo_dir, "allowed_hosts": list(allowed_hosts)},
			Sandbox(ro_paths=[work_dir]))

	# The sandbox may have been taken over, so check what it returns
	if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
		raise MaliciousContentError(f"Submodule paths are not a list of strings: {paths!r:.200}")
	for path in paths:
		_check_submodule_path(path)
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
		hash_ref_list = ref.split('\t')
		remote_refs[hash_ref_list[1]] = hash_ref_list[0]

	return remote_refs.get(ref_name)


# @returns (tag_name, commit_hash, tag_message)
def get_latest_tag(git_url, allowed_hosts: Collection[str], *, isolate: bool = True) \
		-> Tuple[Optional[str], Optional[str], Optional[str]]:
	git_url = generate_git_url(git_url, allowed_hosts)

	with get_temp_dir() as git_dir:
		repo = git.Repo.init(git_dir)
		repo.git.update_environment(**GIT_ENV)
		repo.create_remote("origin", url=git_url)
		_run_git(["fetch", "origin"], GIT_FETCH_TIMEOUT, cwd=git_dir, isolate=isolate, network=True, work_dir=git_dir)

		refs = repo.git.for_each_ref(sort="creatordate", format="%(objectname)\t%(refname)").split("\n")
		refs = [ref for ref in refs if "refs/tags/" in ref]
		if len(refs) == 0:
			return None, None, None

		last_ref = refs[-1]
		hash_ref_list = last_ref.split('\t')

		tag = hash_ref_list[1].replace("refs/tags/", "")
		# "^{}" means dereference the tag until an actual commit is found
		commit_hash = repo.git.rev_parse(tag + "^{}")

		# Get summary message of annotated tag from GitPython
		annotated_tag = repo.tag(tag).tag
		message: Optional[str] = None
		if annotated_tag:
			message = str(annotated_tag.message).replace("\r\n", "\n")
			if message == "":
				message = None

		return tag, commit_hash, message


def get_commit_list(git_url: str, allowed_hosts: Collection[str], start: str, end: str, *,
		isolate: bool = True) -> List[str]:
	git_url = generate_git_url(git_url, allowed_hosts)

	with (get_temp_dir() as git_dir):
		repo = git.Repo.init(git_dir)
		repo.git.update_environment(**GIT_ENV)
		repo.create_remote("origin", url=git_url)
		_run_git(["fetch", "origin"], GIT_FETCH_TIMEOUT, cwd=git_dir, isolate=isolate, network=True, work_dir=git_dir)

		commits = repo.iter_commits(f"{start}..{end}")
		ret = [str(commit.summary) for commit in commits]
		ret.reverse()
		return ret


def get_release_notes(git_url: str, allowed_hosts: Collection[str], start: str, end: str, *,
		isolate: bool = True) -> Optional[str]:
	commits = get_commit_list(git_url, allowed_hosts, start, end, isolate=isolate)
	commits = [x for x in commits if not x.startswith("Merge ")]
	if len(commits) == 0:
		return None

	text = "\n".join(map(lambda x: f"- {x}", commits)) + f"\n<!-- auto from {start[0:5]} to {end[0:5]} -->"
	return text.replace("\r\n", "\n")


# Dirs are queried with a trailing slash, as that is how `dir/` patterns match, like in git archive
def _get_export_ignored(repo_dir: str, entries: List[Tuple[str, str]]) -> Set[str]:
	def queries_for(mode: str, path: str) -> List[str]:
		parts = path.split("/")
		ret = [path] + ["/".join(parts[:i]) + "/" for i in range(1, len(parts))]
		if mode == "160000":
			ret.append(path + "/")
		return ret

	queries = {query for mode, path in entries for query in queries_for(mode, path)}
	if len(queries) == 0:
		return set()

	output = _run_git(["check-attr", "-z", "--stdin", "export-ignore"], GIT_TIMEOUT, cwd=repo_dir,
			input="\0".join(queries) + "\0").split("\0")
	ignored = {output[i] for i in range(0, len(output) - 2, 3) if output[i + 2] == "set"}

	return {path for mode, path in entries if any(query in ignored for query in queries_for(mode, path))}


# Returns (full path, path in archive, git mode) for each file in the repo and its checked out submodules
def _list_archive_files(root: str, repo_dir: str, base: str) -> List[Tuple[str, str, str]]:
	entries = _ls_files(repo_dir)
	for _, path in entries:
		try:
			path.encode("utf-8")
		except UnicodeEncodeError:
			raise TaskError(f"File name is not valid UTF-8: {base + path!r}") from None
	ignored = _get_export_ignored(repo_dir, entries)

	ret = []
	for mode, path in entries:
		if path in ignored:
			continue

		name = base + path
		full_path = os.path.join(repo_dir, path)
		if re.search(r"[\x00-\x1f\x7f\\]", path):
			raise TaskError(f"File name contains a backslash or control character: {name!r}")
		if os.path.commonpath([root, os.path.realpath(full_path)]) != root:
			raise MaliciousContentError(f"File is outside the repository: {name!r}")

		if mode == "160000":
			if os.path.exists(os.path.join(full_path, ".git")):
				ret.extend(_list_archive_files(root, full_path, name + "/"))
		elif mode == "120000":
			raise TaskError(f"Symlinks are not supported: {name!r}")
		elif mode in ("100644", "100755"):
			ret.append((full_path, name, mode))
		else:
			raise TaskError(f"Unsupported file type {mode}: {name!r}")

	return ret


def _check_case_collisions(names: List[str]):
	seen: Dict[str, str] = {}
	dirs: Dict[str, str] = {}
	for name in names:
		parts = name.split("/")
		for i in range(1, len(parts)):
			dirs.setdefault("/".join(parts[:i]).lower(), "/".join(parts[:i]))

	for name in names:
		other = seen.get(name.lower()) or dirs.get(name.lower())
		if other is not None:
			raise TaskError(f"File names only differ by case: {other!r} and {name!r}")
		seen[name.lower()] = name


def get_head_commit(repo_dir: str, *, isolate: bool = True) -> str:
	commit = _run_git(["rev-parse", "--verify", "HEAD^{commit}"], GIT_TIMEOUT, cwd=repo_dir, isolate=isolate,
			read_dir=repo_dir).strip()
	if not re.fullmatch(r"[0-9a-f]{40}", commit):
		raise TaskError(f"Unexpected commit hash: {commit!r:.100}")
	return commit


# Zips the repo and its checked out submodules, like git archive.
# Throws `TaskError` on failure, without leaving a file at dest_path.
def create_archive(repo_dir: str, prefix: str, dest_path: str, max_size: int):
	root = os.path.realpath(repo_dir)
	files = _list_archive_files(root, root, "")
	if len(files) > MAX_ARCHIVE_FILES:
		raise TaskError(f"Too many files, the limit is {MAX_ARCHIVE_FILES}")
	_check_case_collisions([name for _, name, _ in files])

	# Commit time rather than checkout time, so the same commit gives the same zip
	commit_time = int(_git_in(root).show("-s", "--format=%ct", "HEAD"))
	date_time = time.gmtime(min(max(commit_time, ZIP_MIN_TIME), ZIP_MAX_TIME))[:6]

	total_size = 0
	zf = ZipFile(dest_path, "x", ZIP_DEFLATED)
	try:
		with zf:
			for full_path, name, mode in files:
				try:
					# O_NONBLOCK so a FIFO can't block the open before the fstat check
					fd = os.open(full_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
				except OSError as e:
					raise TaskError(f"Unable to read {name!r}: {e.strerror}") from None

				with os.fdopen(fd, "rb") as f:
					st = os.fstat(f.fileno())
					if not stat.S_ISREG(st.st_mode):
						raise TaskError(f"Not a regular file: {name!r}")

					info = ZipInfo(prefix + "/" + name, date_time)
					info.compress_type = ZIP_DEFLATED
					info.external_attr = ZIP_FILE_ATTRS[1] if mode == "100755" else ZIP_FILE_ATTRS[0]

					with zf.open(info, "w") as out:
						while chunk := f.read(1024 * 1024):
							total_size += len(chunk)
							if total_size > max_size:
								raise TaskError(f"The files from Git are too large - needs to be less than {max_size // (1024 * 1024)}MB")
							out.write(chunk)
	except BaseException:
		with contextlib.suppress(FileNotFoundError):
			os.remove(dest_path)
		raise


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
		create_archive(repo_dir, prefix, dest_path, max_size)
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
