# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

CHECK = """
import importlib, pkgutil, sys
sys.path.insert(0, sys.argv[1])
import sandboxed
for info in pkgutil.walk_packages(sandboxed.__path__, "sandboxed."):
	importlib.import_module(info.name)
print(" ".join(sorted(name for name in sys.modules
		if name.split(".")[0] in ("app", "flask", "celery", "sqlalchemy", "redis"))))
"""


def test_sandboxed_does_not_import_app():
	env = {"PATH": os.environ.get("PATH", "")}
	result = subprocess.run([sys.executable, "-I", "-c", CHECK, ROOT], env=env, capture_output=True, text=True,
			timeout=60)
	assert result.returncode == 0, result.stderr
	assert result.stdout.strip() == ""
