#!/usr/bin/env python3
# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

"""
Makes sandbox-seccomp.json: Docker's default seccomp profile, plus what bubblewrap needs to set up its
namespaces without CAP_SYS_ADMIN. See docs/sandbox.md.

	curl -fsSL https://raw.githubusercontent.com/moby/moby/docker-v29.1.3/vendor/github.com/moby/profiles/seccomp/default.json \\
		| python3 utils/sandbox_seccomp.py > sandbox-seccomp.json
"""

import json
import sys

BWRAP_SYSCALLS = ["clone", "clone3", "mount", "pivot_root", "setns", "umount2", "unshare"]


def main():
	profile = json.load(sys.stdin)
	rules = []
	for rule in profile["syscalls"]:
		names = rule.get("names", [])
		if not any(name in BWRAP_SYSCALLS for name in names):
			rules.append(rule)
			continue

		# Rules that only allow these for CAP_SYS_ADMIN, or block them without it, are replaced below
		names = [name for name in names if name not in BWRAP_SYSCALLS]
		if names and rule["action"] == "SCMP_ACT_ALLOW":
			rules.append({**rule, "names": names})

	rules.append({"names": BWRAP_SYSCALLS, "action": "SCMP_ACT_ALLOW", "comment": "bubblewrap, see docs/sandbox.md"})
	profile["syscalls"] = rules
	json.dump(profile, sys.stdout, indent="\t")
	sys.stdout.write("\n")


if __name__ == "__main__":
	main()
