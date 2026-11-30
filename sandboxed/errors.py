# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>


class TaskError(Exception):
	def __init__(self, value):
		self.value = value

	def __str__(self):
		return repr("TaskError: " + self.value)


class MaliciousContentError(Exception):
	"""
	Content that can't be made by accident.
	Deliberately not a TaskError, so the reason is never shown to the user.
	"""
	def __init__(self, reason: str):
		super().__init__(reason)
		self.reason = reason


class LuantiCheckError(Exception):
	def __init__(self, value):
		self.value = value

	def __str__(self):
		return repr("Error validating package: " + self.value)
