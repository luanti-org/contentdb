# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

import ast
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

PUBLIC_SANDBOXED_MODULES = {
	"sandboxed.errors",
	"sandboxed.files",
	"sandboxed.git",
	"sandboxed.release",
	"sandboxed.sandbox",
	"sandboxed.types",
}

ALLOWED_IMPL_IMPORTS = {
	# Deferred to follow-up PRs: get_meta and zip uploads still run in the worker
	("app/tasks/importtasks.py", "sandboxed.impl.luanticheck.build_tree"),
	("app/tasks/importtasks.py", "sandboxed.impl.zip.check_zip_file"),
	("app/tasks/importtasks.py", "sandboxed.impl.zip.safe_extract_zip"),
}


def test_sandboxed_does_not_import_app():
	env = {"PATH": os.environ.get("PATH", "")}
	result = subprocess.run([sys.executable, "-I", "-c", CHECK, ROOT], env=env, capture_output=True, text=True,
			timeout=60)
	assert result.returncode == 0, result.stderr
	assert result.stdout.strip() == ""


def test_app_only_imports_sandboxed_entrypoints():
	app_dir = os.path.join(ROOT, "app")
	disallowed: set[tuple[str, str]] = set()
	used_allowlist: set[tuple[str, str]] = set()

	for dirpath, dirs, files in os.walk(app_dir):
		if dirpath == app_dir:
			dirs[:] = [d for d in dirs if d != "tests"]
		for filename in files:
			if not filename.endswith(".py"):
				continue
			full_path = os.path.join(dirpath, filename)
			rel_path = os.path.relpath(full_path, ROOT).replace(os.sep, "/")
			with open(full_path, "r", encoding="utf-8") as f:
				tree = ast.parse(f.read(), filename=rel_path)

			for node in ast.walk(tree):
				if isinstance(node, ast.Import):
					for alias in node.names:
						if alias.name == "sandboxed" or alias.name.startswith("sandboxed."):
							if alias.name not in PUBLIC_SANDBOXED_MODULES:
								disallowed.add((rel_path, alias.name))
				elif isinstance(node, ast.ImportFrom) and node.module:
					if node.module == "sandboxed":
						for alias in node.names:
							target = f"sandboxed.{alias.name}"
							if target not in PUBLIC_SANDBOXED_MODULES:
								disallowed.add((rel_path, target))
					elif node.module.startswith("sandboxed."):
						if node.module in PUBLIC_SANDBOXED_MODULES:
							continue
						for alias in node.names:
							entry = (rel_path, f"{node.module}.{alias.name}")
							if entry in ALLOWED_IMPL_IMPORTS:
								used_allowlist.add(entry)
							else:
								disallowed.add(entry)

	assert disallowed == set()
	assert used_allowlist == ALLOWED_IMPL_IMPORTS
