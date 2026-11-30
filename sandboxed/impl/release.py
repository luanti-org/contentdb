# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

import json
import os
from dataclasses import asdict
from json import JSONDecodeError
from typing import Any, Collection, Dict, List, Optional

from ..errors import LuantiCheckError
from ..types import ContentType, ReleaseInfo
from .luanticheck import build_tree


def _read_cdb_json(base_dir: str) -> Optional[Dict[str, Any]]:
	try:
		with open(os.path.join(base_dir, ".cdb.json"), "r") as f:
			return {"value": json.loads(f.read())}
	except JSONDecodeError as e:
		return {"error": str(e)}
	except IOError:
		return None


def read_release(path: str, expected_type: str, author: Optional[str], name: Optional[str], strict: bool,
		allowed_languages: Collection[str], fallback_title: str, fallback_desc: str) -> ReleaseInfo:
	tree = build_tree(path, expected_type=ContentType[expected_type], author=author, name=name, strict=strict)

	legacy_error = None
	try:
		tree.check_for_legacy_files()
	except LuantiCheckError as e:
		legacy_error = e.value

	allowed = set(allowed_languages)
	translations: List[List[Optional[str]]] = []
	translations_error = None
	try:
		for translation in tree.get_translations(tree.get("textdomain", tree.name), allowed_languages=allowed):
			translations.append([translation.language, translation.entries.get(tree.get("title", fallback_title)),
					translation.entries.get(tree.get("description", fallback_desc))])
	except LuantiCheckError as e:
		translations_error = e.value

	return ReleaseInfo(
		type=tree.type.name,
		name=tree.name,
		mod_names=sorted(tree.get_mod_names()),
		depends=sorted(tree.fold("meta", "depends")),
		optional_depends=sorted(tree.fold("meta", "optional_depends")),
		legacy_error=legacy_error,
		has_license=tree.find_license_file() is not None,
		min_version=tree.meta.get("min_minetest_version") or None,
		max_version=tree.meta.get("max_minetest_version") or None,
		supported_games=tree.meta["supported_games"],
		unsupported_games=tree.meta["unsupported_games"],
		languages=sorted(tree.get_supported_languages() & allowed),
		translations=translations,
		translations_error=translations_error,
		cdb_json=_read_cdb_json(tree.baseDir),
		uses_insecure_env=tree.lua_includes_string("request_insecure_environment"),
		uses_http_api=tree.lua_includes_string("request_http_api"),
	)


def read_release_json(args: Dict[str, Any]) -> Dict[str, Any]:
	return asdict(read_release(**args))
