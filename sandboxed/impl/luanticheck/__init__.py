# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

from ...errors import LuantiCheckError
from ...types import ContentType
from .tree import PackageTreeNode, get_base_dir


def build_tree(path, expected_type=None, author=None, repo=None, name=None, strict: bool = True,
		include_children: bool = True):
	path = get_base_dir(path)

	root = PackageTreeNode(path, "/", author=author, repo=repo, name=name, strict=strict,
			include_children=include_children)
	assert root

	if expected_type:
		expected_type.validate_same(root.type)

	return root
