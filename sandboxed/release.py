# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

import re
from dataclasses import fields
from typing import Any, Collection, Dict, Optional

from . import sandbox
from .errors import MaliciousContentError
from .impl import release as impl_release
from .sandbox import Limits, Sandbox
from .types import ContentType, ReleaseInfo

RELEASE_TIMEOUT = 300

NAME_PATTERN = re.compile(r"[a-z0-9_]+")
GAME_PATTERN = re.compile(r"[a-z0-9_]+|\*")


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
		return impl_release.read_release(**args)

	data = sandbox.run_python("release-info", args, Sandbox(ro_paths=[path], limits=Limits(seconds=RELEASE_TIMEOUT)))
	return check_release_info(data)
