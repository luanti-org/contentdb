# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

"""/modnames/<name>/, which lists the packages providing and depending on a mod name"""

from app.models import db, Dependency, MetaPackage, PackageType
from ..factories import create_user, create_package, create_screenshot, create_review, client_request
from ..utils import count_queries


def get_meta(name: str) -> MetaPackage:
	meta = MetaPackage.query.filter_by(name=name).first()
	if meta is None:
		meta = MetaPackage(name)
		db.session.add(meta)
	return meta


def make_dependers(start: int, count: int):
	author = create_user(f"author{start}")
	reviewer = create_user(f"reviewer{start}")
	for i in range(start, start + count):
		package = create_package(f"pkg{i}", author)
		create_screenshot(package)
		create_review(reviewer, package, rating=5)
		db.session.add(Dependency(package, meta=get_meta("default"), optional=i % 2 == 0))
	db.session.commit()


def get_query_count(client) -> int:
	db.session.expire_all()
	with count_queries() as queries:
		rv = client_request(client, "GET", "/modnames/default/")
		assert rv.status_code == 200
	return len(queries)


def test_view(client):
	author = create_user("author")
	game = create_package("Game", author, type=PackageType.GAME)
	game.provides.append(get_meta("default"))
	reviewer = create_user("reviewer")
	create_review(reviewer, game, rating=5)
	db.session.commit()
	make_dependers(0, 2)

	html = client_request(client, "GET", "/modnames/default/").data.decode("utf-8")
	assert "/packages/author/game/" in html
	assert "/packages/author0/pkg0/" in html
	assert "/packages/author0/pkg1/" in html
	assert "+1 / 0 / -0" in html


def test_queries_dont_grow_with_dependers(client):
	make_dependers(0, 2)
	few = get_query_count(client)

	make_dependers(2, 10)
	many = get_query_count(client)

	assert many == few
