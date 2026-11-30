# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>
# Copyright (C) 2026 Zenon Seth <Zenon.Seth@gmail.com>

from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Optional

from .errors import LuantiCheckError


class ContentType(Enum):
	UNKNOWN = "unknown"
	MOD = "mod"
	MODPACK = "modpack"
	GAME = "game"
	TXP = "texture pack"

	def is_mod_like(self):
		return self == ContentType.MOD or self == ContentType.MODPACK

	def validate_same(self, other):
		"""
		Whether `other` is an acceptable type for this
		"""
		assert other

		if self == ContentType.MOD:
			if not other.is_mod_like():
				raise LuantiCheckError("Expected a mod or modpack, found " + other.value)

		elif self == ContentType.TXP:
			if other != ContentType.UNKNOWN and other != ContentType.TXP:
				raise LuantiCheckError("expected a " + self.value + ", found a " + other.value)

		elif other != self:
			raise LuantiCheckError("Expected a " + self.value + ", found a " + other.value)


# What post_release_check_update needs from a release's files.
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
