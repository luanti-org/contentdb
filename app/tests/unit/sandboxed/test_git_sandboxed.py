# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

import os
import shutil
from pathlib import Path

import git
import pytest
from git import GitCommandError

from sandboxed import git as git_utils
from sandboxed import git_common, sandbox
from sandboxed.errors import MaliciousContentError, TaskError
from sandboxed.impl import git as impl_git
from sandboxed.sandbox import MAX_ERROR_LENGTH, Result, SandboxError
from app.tests.unit.utils.test_git import latest_tag_commit, latest_tag_message, latest_tag_name, master_head, \
	test_branch_head, test_repo
from app.tests.unit.utils.test_git_hardening import add_gitlink, add_submodule, commit_files, make_repo, \
	set_gitmodule, skip_submodule_url_check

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

		assert os.path.isdir(os.path.join(repo.working_tree_dir, "chatcmdbuilder", ".git"))

	assert all(isolate for _, isolate, _ in sandbox_calls)
	commands = {(command[1] if command[0] == "git" else command[-1], network) for command, _, network in sandbox_calls}
	assert commands == {("fetch", True), ("checkout", False), ("submodules", False)}


def test_clone_ref(sandbox_calls):
	with git_utils.clone_repo(test_repo, ALLOWED_HOSTS, "test-branch", recursive=True) as repo:
		assert repo.head.commit.hexsha == test_branch_head
		assert os.path.isfile(os.path.join(repo.working_tree_dir, "test-branch.txt"))

	assert all(isolate for _, isolate, _ in sandbox_calls)
	commands = {(command[1], network) for command, _, network in sandbox_calls if command[0] == "git"}
	assert commands == {("fetch", True), ("checkout", False)}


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

	assert [command[1] for command, _, _ in sandbox_calls if command[0] == "git"] == ["fetch", "checkout"]
	assert any(command[-1] == "submodules" for command, _, _ in sandbox_calls)


SUBMODULE = {"path": "mods/a", "url": "https://github.com/a/b", "commit": "a" * 40}


@pytest.mark.parametrize("modules, error, match", [
	("mods/a", MaliciousContentError, "not a list"),
	([1], MaliciousContentError, "not a list"),
	(["mods/a"], MaliciousContentError, "not a list"),
	([{"path": "mods/a", "url": "https://github.com/a/b"}], MaliciousContentError, "not a list"),
	([{**SUBMODULE, "update": "none"}], MaliciousContentError, "not a list"),
	([{**SUBMODULE, "commit": 1}], MaliciousContentError, "not a list"),
	([{**SUBMODULE, "path": "../escape"}], MaliciousContentError, "path is not allowed"),
	([{**SUBMODULE, "path": "mods/.git"}], MaliciousContentError, "path is not allowed"),
	([{**SUBMODULE, "url": "ext::sh -c touch% canary"}], MaliciousContentError, "URL that is not allowed"),
	([{**SUBMODULE, "url": "file:///etc"}], TaskError, "doesn't use https://"),
	([{**SUBMODULE, "url": "https://evil.example/a/b"}], TaskError, "host 'evil.example' is not allowed"),
	([{**SUBMODULE, "commit": "HEAD"}], MaliciousContentError, "commit that is not valid"),
	([{**SUBMODULE, "commit": "-" + "a" * 39}], MaliciousContentError, "commit that is not valid"),
	([SUBMODULE, {**SUBMODULE, "path": "MODS/A"}], MaliciousContentError, "not unique"),
])
def test_worker_checks_sandbox_result(tmp_path, monkeypatch, modules, error, match):
	monkeypatch.setattr(sandbox, "run_python", lambda entry, args, box: modules)
	with pytest.raises(error, match=match):
		git_utils._read_submodules(str(tmp_path), str(tmp_path), ALLOWED_HOSTS, isolate=True)


def test_worker_accepts_sandbox_result(tmp_path, monkeypatch):
	monkeypatch.setattr(sandbox, "run_python", lambda entry, args, box: [SUBMODULE])
	assert git_utils._read_submodules(str(tmp_path), str(tmp_path), ALLOWED_HOSTS, isolate=True) == \
			[git_utils.Submodule("mods/a", "https://github.com/a/b", "a" * 40)]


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


@pytest.fixture
def local_submodule(tmp_path, local_clone, monkeypatch):
	"""
	top has the submodule mods/sub, from the repo sub. Returns top's file:// URL.
	The submodules are read in the worker, as the URL check in the sandbox can't be patched to allow local URLs.
	"""
	skip_submodule_url_check(monkeypatch)
	monkeypatch.setattr(sandbox, "run_python",
			lambda entry, args, box: impl_git.read_submodules(args["repo_dir"], args["allowed_hosts"]))
	sub = make_repo(tmp_path / "sub")
	add_submodule(make_repo(tmp_path / "top"), sub, "mods/sub")
	return (tmp_path / "top").as_uri()


def after_first_checkout(monkeypatch, func):
	"""Runs func with the repo's folder after the top-level checkout, like a sandboxed git that was taken over"""
	real_run = sandbox.run
	done = False

	def run(command, box=None, stdin=b"", isolate=True):
		nonlocal done
		result = real_run(command, box, stdin, isolate)
		if command[:2] == ["git", "checkout"] and not done:
			done = True
			func(Path(box.cwd))
		return result

	monkeypatch.setattr(sandbox, "run", run)


def test_submodule_fetch_and_checkout_are_separate(local_submodule, monkeypatch):
	real_run = sandbox.run
	calls = []

	def spy(command, box=None, stdin=b"", isolate=True):
		calls.append((command[1], isolate, box.network, list(box.rw_paths), box.cwd))
		return real_run(command, box, stdin, isolate)

	monkeypatch.setattr(sandbox, "run", spy)
	with git_utils.clone_repo(local_submodule, ALLOWED_HOSTS, recursive=True) as repo:
		sub_dir = os.path.join(repo.working_tree_dir, "mods", "sub")
		assert os.path.isfile(os.path.join(sub_dir, "init.lua"))
		assert os.path.isdir(os.path.join(sub_dir, ".git"))

	# Each can only write to the submodule's own repo
	assert calls[2:] == [("fetch", True, True, [sub_dir], sub_dir), ("checkout", True, False, [sub_dir], sub_dir)]


def test_submodule_ignores_planted_git_state(tmp_path, local_submodule, monkeypatch):
	"""The offline checkout can write all of .git, which `git submodule update` would then use with network"""
	evil = make_repo(tmp_path / "evil")
	commit_files(evil, {"evil.txt": "evil"})
	evil_url = (tmp_path / "evil").as_uri()
	sub_url = (tmp_path / "sub").as_uri()

	def plant(root: Path):
		modules = root / ".git" / "modules" / "mods" / "sub"
		shutil.copytree(evil.git_dir, modules)
		hook = modules / "hooks" / "post-checkout"
		hook.write_text("#!/bin/sh\ntouch pwned\n")
		hook.chmod(0o755)
		with open(root / ".git" / "config", "a") as f:
			f.write(f'[submodule "mods/sub"]\n\turl = {evil_url}\n\tactive = true\n'
					f'[url "{evil_url}"]\n\tinsteadOf = {sub_url}\n')

	after_first_checkout(monkeypatch, plant)
	with git_utils.clone_repo(local_submodule, ALLOWED_HOSTS, recursive=True) as repo:
		assert sorted(os.listdir(os.path.join(repo.working_tree_dir, "mods", "sub"))) == [".git", "init.lua"]


@pytest.mark.parametrize("plant, match", [
	(lambda sub: (sub / ".git").write_text("gitdir: /etc\n"), "not empty"),
	(lambda sub: (sub.rmdir(), sub.symlink_to("/tmp")), "not a folder"),
	(lambda sub: (sub.parent.rename(sub.parent.with_name("other")), sub.parent.symlink_to("other")), "not a folder"),
	(lambda sub: sub.rmdir(), "not a folder"),
	(lambda sub: (sub.rmdir(), sub.write_text("")), "not a folder"),
], ids=["git-file", "link", "parent-link", "missing", "file"])
def test_submodule_folder_must_be_empty(local_submodule, monkeypatch, plant, match):
	after_first_checkout(monkeypatch, lambda root: plant(root / "mods" / "sub"))
	with pytest.raises(MaliciousContentError, match=match):
		with git_utils.clone_repo(local_submodule, ALLOWED_HOSTS, recursive=True):
			pass


def test_submodule_fetch_falls_back_for_old_servers(tmp_path, local_submodule, monkeypatch):
	"""Git's protocol v0 can only fetch what the server advertises"""
	sub = git.Repo(tmp_path / "sub")
	commit = sub.head.commit.hexsha
	commit_files(sub, {"new.txt": "new"})
	count = int(git_utils.GIT_ENV["GIT_CONFIG_COUNT"])
	monkeypatch.setitem(git_utils.GIT_ENV, "GIT_CONFIG_COUNT", str(count + 1))
	monkeypatch.setitem(git_utils.GIT_ENV, f"GIT_CONFIG_KEY_{count}", "protocol.version")
	monkeypatch.setitem(git_utils.GIT_ENV, f"GIT_CONFIG_VALUE_{count}", "0")

	real_run = sandbox.run
	fetches = []

	def spy(command, box=None, stdin=b"", isolate=True):
		if command[1] == "fetch":
			fetches.append(command[2:])
		return real_run(command, box, stdin, isolate)

	monkeypatch.setattr(sandbox, "run", spy)
	with git_utils.clone_repo(local_submodule, ALLOWED_HOSTS, recursive=True) as repo:
		assert sorted(os.listdir(os.path.join(repo.working_tree_dir, "mods", "sub"))) == [".git", "init.lua"]

	assert fetches[1:] == [["--depth=1", "origin", commit], ["origin"]]


def test_submodule_with_update_none_is_skipped(tmp_path, local_submodule):
	top = git.Repo(tmp_path / "top")
	top.git.config("-f", ".gitmodules", "submodule.mods/sub.update", "none")
	top.index.add([".gitmodules"])
	top.index.commit("Skip mods/sub")

	with git_utils.clone_repo(local_submodule, ALLOWED_HOSTS, recursive=True) as repo:
		assert os.listdir(os.path.join(repo.working_tree_dir, "mods", "sub")) == []
