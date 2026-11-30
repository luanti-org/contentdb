# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

from zipfile import ZipFile

import pytest
from kombu import uuid

from app import app
from app.models import db, PackageRelease, ReleaseState, UserRank
from app.tasks import TaskError
from app.tasks.importtasks import make_vcs_release
from sandboxed import git as git_utils
from sandboxed import sandbox
from sandboxed.sandbox import SandboxError
from app.tests.unit.utils.test_git_hardening import commit_files, make_repo
from .test_git_access import setup_package


@pytest.fixture
def sandboxed_release(client, tmp_path, monkeypatch):
	"""A git release of mesecons from a local repo, with the sandbox on. Returns the files in its zip."""
	monkeypatch.setitem(app.config, "GIT_ACCESS", "all")
	monkeypatch.setitem(app.config, "ENABLE_SANDBOX", True)
	monkeypatch.setattr(sandbox, "SYSTEM_DIRS", [*sandbox.SYSTEM_DIRS, str(tmp_path)])
	monkeypatch.setitem(git_utils.GIT_ENV, "GIT_ALLOW_PROTOCOL", "file")
	monkeypatch.setattr(git_utils, "generate_git_url", lambda url, allowed_hosts: url)

	calls = []
	real_run = sandbox.run

	def spy(command, box=None, stdin=b"", isolate=True):
		calls.append((command[1] if command[0] == "git" else command[-1], isolate))
		return real_run(command, box, stdin, isolate)

	monkeypatch.setattr(sandbox, "run", spy)

	def make(files):
		repo = make_repo(tmp_path / "repo")
		commit_files(repo, files)

		package, _ = setup_package(UserRank.TRUSTED_MEMBER, UserRank.TRUSTED_MEMBER)
		package.repo = (tmp_path / "repo").as_uri()
		release = PackageRelease()
		release.package = package
		release.name = "1.0.0"
		release.title = "1.0.0"
		release.upload_path = ""
		release.task_id = uuid()
		db.session.add(release)
		db.session.commit()

		error = None
		try:
			make_vcs_release.apply(args=(release.id, "master"), throw=True)
		except TaskError as e:
			error = e
		db.session.refresh(release)
		return release, repo, calls, error

	return make


def test_git_release_in_sandbox(sandboxed_release):
	release, repo, calls, error = sandboxed_release({
		"mod.conf": "name = mesecons\noptional_depends = default\n",
		"LICENSE.txt": "MIT",
		"init.lua": "minetest.request_http_api()",
	})
	assert error is None
	assert release.state == ReleaseState.APPROVED
	assert release.commit_hash == repo.head.commit.hexsha
	assert release.uses_http_api and not release.uses_insecure_env
	assert [(dep.meta_package.name, dep.optional) for dep in release.package.dependencies] == [("default", True)]

	with ZipFile(release.file_path) as zf:
		assert sorted(zf.namelist()) == ["mesecons/LICENSE.txt", "mesecons/init.lua", "mesecons/mod.conf"]

	assert all(isolate for _, isolate in calls)
	names = [name for name, _ in calls]
	for name in ["fetch", "checkout", "rev-parse", "release-info", "archive"]:
		assert name in names


def test_git_release_check_fails_in_sandbox(sandboxed_release):
	release, _, calls, error = sandboxed_release({"mod.conf": "name = mesecons\n", "init.lua": ""})
	assert "LICENSE" in str(error)
	assert release.state == ReleaseState.FAILED
	assert "archive" not in [name for name, _ in calls]


def test_sandbox_crash_fails_release(sandboxed_release, monkeypatch):
	def crash(entry, args, box=None):
		raise SandboxError(f"{entry} failed with exit code 1: Traceback")

	monkeypatch.setattr(sandbox, "run_python", crash)
	release, _, _, error = sandboxed_release({"mod.conf": "name = mesecons\n", "init.lua": ""})
	assert "Unable to read the package" in str(error)
	assert "Traceback" not in str(error)
	assert release.state == ReleaseState.FAILED
