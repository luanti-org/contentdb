# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

import json
import os
import re
from dataclasses import asdict, dataclass, fields
from json import JSONDecodeError
from typing import Any, Collection, Dict, List, Optional

from . import sandbox
from .errors import MaliciousContentError
from .luanticheck import ContentType, LuantiCheckError, build_tree
from .sandbox import Limits, Sandbox

RELEASE_TIMEOUT = 300

NAME_PATTERN = re.compile(r"[a-z0-9_]+")
GAME_PATTERN = re.compile(r"[a-z0-9_]+|\*")


# What post_release_check_update needs from a release's files. Errors that it raises after its own checks are kept,
# so that the same error is shown first.
@dataclass
class ReleaseInfo:
	type: str
	name: Optional[str]
	mod_names: List[str]
	depends: List[str]
	optional_depends: List[str]
	legacy_error: Optional[str]
	has_license: bool
	min_version: Optional[str]
	max_version: Optional[str]
	supported_games: List[str]
	unsupported_games: List[str]
	languages: List[str]
	# [language, title, short description]
	translations: List[List[Optional[str]]]
	translations_error: Optional[str]
	cdb_json: Optional[Dict[str, Any]]  # {"value": ...} or {"error": message}, or None if there isn't one
	uses_insecure_env: bool
	uses_http_api: bool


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


def _is_str_list(value: Any, pattern: Optional[re.Pattern] = None) -> bool:
	return isinstance(value, list) and \
		all(isinstance(x, str) and (pattern is None or pattern.fullmatch(x)) for x in value)


def _is_optional_str(value: Any) -> bool:
	return value is None or isinstance(value, str)


def _is_translation(value: Any) -> bool:
	return isinstance(value, list) and len(value) == 3 and isinstance(value[0], str) and \
		_is_optional_str(value[1]) and _is_optional_str(value[2])


def _is_cdb_json(value: Any) -> bool:
	if value is None:
		return True
	if not isinstance(value, dict) or len(value) != 1:
		return False
	return "value" in value or ("error" in value and isinstance(value["error"], str))


CHECKS = {
	"type": lambda x: isinstance(x, str) and x in ContentType.__members__,
	"name": _is_optional_str,
	"mod_names": lambda x: _is_str_list(x, NAME_PATTERN),
	"depends": lambda x: _is_str_list(x, NAME_PATTERN),
	"optional_depends": lambda x: _is_str_list(x, NAME_PATTERN),
	"legacy_error": _is_optional_str,
	"has_license": lambda x: isinstance(x, bool),
	"min_version": _is_optional_str,
	"max_version": _is_optional_str,
	"supported_games": lambda x: _is_str_list(x, GAME_PATTERN),
	"unsupported_games": lambda x: _is_str_list(x, NAME_PATTERN),
	"languages": _is_str_list,
	"translations": lambda x: isinstance(x, list) and all(_is_translation(t) for t in x),
	"translations_error": _is_optional_str,
	"cdb_json": _is_cdb_json,
	"uses_insecure_env": lambda x: isinstance(x, bool),
	"uses_http_api": lambda x: isinstance(x, bool),
}
assert set(CHECKS) == {f.name for f in fields(ReleaseInfo)}


# The sandbox may have been taken over, so the worker checks the shape of what it returns.
# Sizes are limited by the sandbox's output limit.
def check_release_info(data: Any) -> ReleaseInfo:
	if not isinstance(data, dict) or set(data) != set(CHECKS):
		raise MaliciousContentError(f"Release info has the wrong fields: {data!r:.200}")
	for key, check in CHECKS.items():
		if not check(data[key]):
			raise MaliciousContentError(f"Release info has a bad {key}: {data[key]!r:.200}")
	return ReleaseInfo(**data)


# Reads the release at path, in the sandbox if `isolate`.
# Throws `LuantiCheckError` or `TaskError` if it isn't valid.
def get_release_info(path: str, expected_type: ContentType, *, author: Optional[str] = None,
		name: Optional[str] = None, strict: bool = True, allowed_languages: Collection[str], fallback_title: str,
		fallback_desc: str, isolate: bool) -> ReleaseInfo:
	args: Dict[str, Any] = {
		"path": path,
		"expected_type": expected_type.name,
		"author": author,
		"name": name,
		"strict": strict,
		"allowed_languages": sorted(allowed_languages),
		"fallback_title": fallback_title,
		"fallback_desc": fallback_desc,
	}
	if not isolate:
		return read_release(**args)

	data = sandbox.run_python("release-info", args, Sandbox(ro_paths=[path], limits=Limits(seconds=RELEASE_TIMEOUT)))
	return check_release_info(data)
