# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

import os

import pytest

from git import GitCommandError

from sandboxed import git as git_utils
from sandboxed import git_common, sandbox
from sandboxed.errors import MaliciousContentError, TaskError
from sandboxed.sandbox import MAX_ERROR_LENGTH, Result, SandboxError
from app.tests.unit.utils.test_git import latest_tag_commit, latest_tag_message, latest_tag_name, master_head, \
	test_branch_head, test_repo
from app.tests.unit.utils.test_git_hardening import add_gitlink, commit_files, make_repo, set_gitmodule

ALLOWED_HOSTS = ["github.com", "codeberg.org"]


@pytest.fixture
def sandbox_calls(monkeypatch):
	"""Records the commands run through the sandbox, and whether each was isolated and had network."""
	calls = []
	real_run = sandbox.run

	def spy(command, box=None, stdin=b"", isolate=True):
		calls.append((list(command), isolate, box.network if box else False))
		return real_run(command, box, stdin, isolate)

	monkeypatch.setattr(sandbox, "run", spy)
	return calls


def test_clone_recursive(sandbox_calls):
	with git_utils.clone_repo(test_repo, ALLOWED_HOSTS, recursive=True) as repo:
		assert repo.head.commit.hexsha == master_head
		assert os.path.isfile(os.path.join(repo.working_tree_dir, "chatcmdbuilder", "init.lua"))

	assert all(isolate for _, isolate, _ in sandbox_calls)
	commands = {command[1] if command[0] == "git" else command[-1]: network for command, _, network in sandbox_calls}
	assert commands == {"fetch": True, "checkout": False, "submodule": True, "submodule-paths": False}


def test_clone_ref(sandbox_calls):
	with git_utils.clone_repo(test_repo, ALLOWED_HOSTS, "test-branch", recursive=True) as repo:
		assert repo.head.commit.hexsha == test_branch_head
		assert os.path.isfile(os.path.join(repo.working_tree_dir, "test-branch.txt"))

	assert all(isolate for _, isolate, _ in sandbox_calls)
	networks = {command[1]: network for command, _, network in sandbox_calls if command[0] == "git"}
	assert networks == {"fetch": True, "checkout": False, "submodule": True}


def test_remote_queries(sandbox_calls):
	assert git_utils.get_latest_commit(test_repo, ALLOWED_HOSTS) == master_head
	assert git_utils.get_latest_tag(test_repo, ALLOWED_HOSTS) == \
			(latest_tag_name, latest_tag_commit, latest_tag_message)
	assert git_utils.get_commit_list(test_repo, ALLOWED_HOSTS, test_branch_head, test_branch_head) == []
	assert [(command[1], isolate, network) for command, isolate, network in sandbox_calls] == [
		("ls-remote", True, True),
		("fetch", True, True), ("for-each-ref", True, False), ("rev-parse", True, False), ("cat-file", True, False),
		("fetch", True, True), ("log", True, False),
	]


@pytest.fixture
def local_clone(tmp_path, monkeypatch):
	"""Lets the sandbox clone repos from tmp_path. Submodule URLs are still checked."""
	monkeypatch.setattr(sandbox, "SYSTEM_DIRS", [*sandbox.SYSTEM_DIRS, str(tmp_path)])
	monkeypatch.setitem(git_utils.GIT_ENV, "GIT_ALLOW_PROTOCOL", "file")
	monkeypatch.setattr(git_utils, "generate_git_url", lambda url, allowed_hosts: url)

	def clone(ref=None):
		with git_utils.clone_repo((tmp_path / "top").as_uri(), ALLOWED_HOSTS, ref, recursive=True):
			pass
	return clone


@pytest.mark.parametrize("ref", [None, "master"])
def test_clone_ignores_planted_worktree(tmp_path, local_clone, monkeypatch, ref):
	make_repo(tmp_path / "top")
	real_run = sandbox.run
	planted = []

	def plant(command, box=None, stdin=b"", isolate=True):
		result = real_run(command, box, stdin, isolate)
		if command[:2] == ["git", "checkout"]:
			planted.append(box.cwd)
			with open(os.path.join(box.cwd, ".git", "config"), "a") as f:
				f.write("[core]\n\tworktree = /etc\n")
		return result

	monkeypatch.setattr(sandbox, "run", plant)
	with git_utils.clone_repo((tmp_path / "top").as_uri(), ALLOWED_HOSTS, ref) as repo:
		assert planted != []
		assert repo.working_tree_dir == planted[0]


@pytest.mark.parametrize("plant", [
	lambda path: os.symlink("/run/config/config.cfg", path),
	lambda path: os.symlink("/etc", path),
	os.mkfifo,
], ids=["file-link", "dir-link", "fifo"])
def test_clone_rejects_planted_links(tmp_path, local_clone, monkeypatch, plant):
	make_repo(tmp_path / "top")
	real_run = sandbox.run

	def plant_after_checkout(command, box=None, stdin=b"", isolate=True):
		result = real_run(command, box, stdin, isolate)
		if command[:2] == ["git", "checkout"]:
			os.makedirs(os.path.join(box.cwd, "mods"))
			plant(os.path.join(box.cwd, "mods", "README.md"))
		return result

	monkeypatch.setattr(sandbox, "run", plant_after_checkout)
	with pytest.raises(MaliciousContentError, match="mods/README.md"):
		local_clone()


def evil_name(top):
	set_gitmodule(top, "../../modules/evil", "evil", "https://github.com/a/b")
	add_gitlink(top, "evil")


def evil_path(top):
	set_gitmodule(top, "x", "$(touch pwned)", "https://github.com/a/b")
	add_gitlink(top, "$(touch pwned)")


def corrupt(top):
	commit_files(top, {".gitmodules": "[broken\n"})


@pytest.mark.parametrize("ref", [None, "master"])
@pytest.mark.parametrize("make_evil, error, match", [
	(evil_name, MaliciousContentError, "name is not allowed"),
	(evil_path, TaskError, "path is not allowed"),
	(corrupt, TaskError, "bad config"),
])
def test_submodule_checks_run_in_sandbox(tmp_path, local_clone, sandbox_calls, ref, make_evil, error, match):
	make_evil(make_repo(tmp_path / "top"))
	with pytest.raises(error, match=match):
		local_clone(ref)

	assert not any(command[:2] == ["git", "submodule"] for command, _, _ in sandbox_calls)
	assert any(command[-1] == "submodule-paths" for command, _, _ in sandbox_calls)


@pytest.mark.parametrize("paths, match", [
	("mods/a", "not a list"),
	([1], "not a list"),
	(["../escape"], "path is not allowed"),
	(["mods/.git"], "path is not allowed"),
	(["mods/a", "MODS/A"], "not unique"),
])
def test_worker_checks_sandbox_result(tmp_path, monkeypatch, paths, match):
	monkeypatch.setattr(sandbox, "run_python", lambda entry, args, box: paths)
	with pytest.raises(MaliciousContentError, match=match):
		git_utils._submodule_paths(str(tmp_path), str(tmp_path), ALLOWED_HOSTS, isolate=True)


def test_run_python_crash():
	with pytest.raises(SandboxError, match="exit code 1"):
		sandbox.run_python("no-such-entry", {})


def test_git_error_is_capped_and_cleaned(monkeypatch):
	stderr = b"x" * (2 * MAX_ERROR_LENGTH) + b"fatal: bad\x00\x1b[31m thing\r\n"
	monkeypatch.setattr(sandbox, "run", lambda *args, **kwargs: Result(128, b"", stderr, False, False))
	with pytest.raises(GitCommandError) as e:
		git_common.run_git(["fetch"], 10, isolate=True)
	message = git_common.git_error_message(e.value)
	assert "fatal: bad[31m thing\n" in message
	assert not any(c in message for c in "\x00\x1b\r")
	# GitPython quotes it
	assert len(message) <= MAX_ERROR_LENGTH + 2


@pytest.mark.parametrize("output", [
	b"not-a-hash\tHEAD\n",
	b"A" * 40 + b"\tHEAD\n",
	b"a" * 41 + b"\tHEAD\n",
])
def test_latest_commit_must_be_a_hash(monkeypatch, output):
	monkeypatch.setattr(sandbox, "run", lambda *args, **kwargs: Result(0, output, b"", False, False))
	with pytest.raises(TaskError, match="Unexpected commit hash"):
		git_utils.get_latest_commit(test_repo, ALLOWED_HOSTS)


def test_latest_commit_ignores_lines_without_a_tab(monkeypatch):
	output = b"garbage\n" + b"a" * 40 + b"\tHEAD\n"
	monkeypatch.setattr(sandbox, "run", lambda *args, **kwargs: Result(0, output, b"", False, False))
	assert git_utils.get_latest_commit(test_repo, ALLOWED_HOSTS) == "a" * 40

