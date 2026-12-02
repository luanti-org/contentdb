# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

import pytest
import json
from contextlib import contextmanager
from sqlalchemy import event, text

from app.models import db, User, License, Package, PackageState, PackageType
from app.default_data import populate


def clear_data(session):
	db_name = db.engine.url.database
	if not db_name or not db_name.endswith("_test"):
		pytest.exit(f"Refusing to wipe database '{db_name}': its name must end in _test. "
				"Run the tests with utils/tests.sh, which uses a throwaway database.", returncode=1)

	# One TRUNCATE of every table, rather than disabling triggers and deleting from each table, which took three
	# statements per table for every test. Truncating them all together handles the foreign keys between them, cycles
	# included. Sequences aren't restarted, as before, so ids keep increasing between tests.
	tables = ", ".join(f'"{table.name}"' for table in db.metadata.sorted_tables)
	session.execute(text(f"TRUNCATE {tables}"))


def recreate_db():
	clear_data(db.session)
	populate(db.session)
	db.session.commit()


def make_package(name: str, author: User | None = None) -> Package:
	"""Adds an approved mod to the session, without committing"""
	license = License.query.filter_by(name="MIT").one()

	package = Package()
	package.state = PackageState.APPROVED
	package.name = name.lower()
	package.title = name
	package.license = license
	package.media_license = license
	package.type = PackageType.MOD
	package.author = author or User.query.first()
	package.short_desc = "The content library should not be used yet as it is still in alpha"
	package.desc = "This is the long desc"
	db.session.add(package)
	return package


def parse_json(b):
	return json.loads(b.decode("utf8"))


def is_type(t, v):
	return v and isinstance(v, t)


def is_optional(t, v):
	return not v or isinstance(v, t)


def is_str(v):
	return is_type(str, v)


def is_int(v):
	return is_type(int, v)


def validate_package_list(packages, strict=False):
	valid_keys = {
		"author", "name", "release",
		"short_description", "thumbnail",
		"title", "type"
	}

	for package in packages:
		assert set(package.keys()).issubset(valid_keys)

		assert is_str(package.get("author"))
		assert is_str(package.get("name"))
		if strict:
			assert is_int(package.get("release"))
		else:
			assert is_optional(int, package.get("release"))
		assert is_str(package.get("short_description"))
		assert is_optional(str, package.get("thumbnail"))
		assert is_str(package.get("title"))
		assert is_str(package.get("type"))


def login(client, username, password):
	return client.post("/user/login/", data=dict(
			username=username,
			password=password,
	), follow_redirects=True)


def logout(client):
	return client.post("/user/logout/", follow_redirects=True)


def is_logged_in(rv):
	return b"/user/login/" not in rv.data and b"/user/logout/" in rv.data


@contextmanager
def count_queries():
	"""
	Records the SQL statements run inside the block. Call `db.session.expire_all()` first, so objects already loaded
	by the test don't hide lazy loads.
	"""
	queries: list[str] = []

	def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
		queries.append(statement)

	event.listen(db.engine, "before_cursor_execute", before_cursor_execute)
	try:
		yield queries
	finally:
		event.remove(db.engine, "before_cursor_execute", before_cursor_execute)
