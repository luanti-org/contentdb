# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

"""Runs inside the sandbox: `python -m sandboxed <entry>`, with JSON arguments on stdin. See sandbox.run_python."""

import json
import sys
from typing import Any, Callable, Dict

from git import GitCommandError

from . import git
from .errors import MaliciousContentError, TaskError

ENTRIES: Dict[str, Callable[[Dict[str, Any]], Any]] = {
	"submodule-paths": lambda args: git.read_submodule_paths(args["repo_dir"], args["allowed_hosts"]),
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
	except GitCommandError as e:
		output = {"task_error": git.git_error_message(e)}
	json.dump(output, sys.stdout)


if __name__ == "__main__":
	main()
