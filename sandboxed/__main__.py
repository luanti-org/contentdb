# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

"""Runs inside the sandbox: `python -m sandboxed <entry>`, with JSON arguments on stdin. See sandbox.run_python."""

import json
import sys
from typing import Any, Callable, Dict

from git import GitCommandError

from .errors import LuantiCheckError, MaliciousContentError, TaskError
from .git_common import git_error_message
from .impl import git, release

ENTRIES: Dict[str, Callable[[Dict[str, Any]], Any]] = {
	"submodule-paths": lambda args: git.read_submodule_paths(args["repo_dir"], args["allowed_hosts"]),
	"release-info": release.read_release_json,
	"archive": lambda args: git.create_archive(args["repo_dir"], args["prefix"], args["dest_path"], args["max_size"]),
}


def main():
	entry = ENTRIES[sys.argv[1]]
	args = json.load(sys.stdin)
	try:
		output = {"result": entry(args)}
	except TaskError as e:
		output = {"task_error": str(e.value)}
	except MaliciousContentError as e:
		output = {"malicious": e.reason}
	except LuantiCheckError as e:
		output = {"check_error": str(e.value)}
	except GitCommandError as e:
		output = {"task_error": git_error_message(e)}
	json.dump(output, sys.stdout)


if __name__ == "__main__":
	main()
