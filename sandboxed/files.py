# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

import contextlib
import os
import secrets
import shutil
import tempfile


@contextlib.contextmanager
def get_temp_dir():
	temp = os.path.join(tempfile.gettempdir(), secrets.token_hex(5))
	os.makedirs(temp, exist_ok=True)
	try:
		yield temp
	finally:
		shutil.rmtree(temp, ignore_errors=True)
