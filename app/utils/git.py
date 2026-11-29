# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

from typing import List, Optional, Tuple

from app import app
from sandboxed import git as sandboxed_git
from sandboxed.git import create_archive as create_archive


def _allowed_hosts() -> List[str]:
	return app.config["ALLOWED_GIT_HOSTS"]


def _isolate() -> bool:
	return app.config.get("ENABLE_SANDBOX", False)


def clone_repo(url_str, ref=None, recursive=False):
	return sandboxed_git.clone_repo(url_str, _allowed_hosts(), ref=ref, recursive=recursive, isolate=_isolate())


def get_latest_commit(git_url, ref_name=None):
	return sandboxed_git.get_latest_commit(git_url, _allowed_hosts(), ref_name, isolate=_isolate())


def get_latest_tag(git_url) -> Tuple[Optional[str], Optional[str], Optional[str]]:
	return sandboxed_git.get_latest_tag(git_url, _allowed_hosts(), isolate=_isolate())


def get_commit_list(git_url: str, start: str, end: str) -> List[str]:
	return sandboxed_git.get_commit_list(git_url, _allowed_hosts(), start, end, isolate=_isolate())


def get_release_notes(git_url: str, start: str, end: str) -> Optional[str]:
	return sandboxed_git.get_release_notes(git_url, _allowed_hosts(), start, end, isolate=_isolate())
