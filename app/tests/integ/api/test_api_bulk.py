# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

"""
API endpoints that list many packages or reviews. These timed out in production when they ran queries per item.
"""

from typing import Any

from app.models import db, CollectionPackage
from ..factories import create_user, create_package, create_release, create_screenshot, create_review, \
	create_collection, client_request
from ..utils import count_queries


def get_json(client, url: str) -> Any:
	rv = client_request(client, "GET", url)
	assert rv.status_code == 200, rv.data
	return rv.json


def get_query_count(client, url: str) -> int:
	db.session.expire_all()
	with count_queries() as queries:
		rv = client_request(client, "GET", url)
		assert rv.status_code == 200, rv.data
	return len(queries)


def make_packages(start: int, count: int):
	author = create_user(f"author{start}")
	reviewer = create_user(f"reviewer{start}")
	packages = []
	for i in range(start, start + count):
		package = create_package(f"pkg{i}", author)
		create_release(package, "1.0")
		create_screenshot(package)
		create_review(reviewer, package, rating=5)
		packages.append(package)
	return packages


def test_scores_review_counts(client):
	author = create_user("author")
	package = create_package("pkg", author)
	create_package("empty", author)
	create_review(create_user("a"), package, rating=5)
	create_review(create_user("b"), package, rating=4)
	create_review(create_user("c"), package, rating=3)
	create_review(create_user("d"), package, rating=1)
	create_review(create_user("e"), package, rating=5, approved=False)

	data = get_json(client, "/api/scores/")
	by_name = {x["name"]: x for x in data}
	assert by_name["pkg"]["reviews"] == {"positive": 2, "neutral": 1, "negative": 1}
	assert by_name["empty"]["reviews"] == {"positive": 0, "neutral": 0, "negative": 0}


def test_scores_queries_dont_grow_with_packages(client):
	make_packages(0, 2)
	few = get_query_count(client, "/api/scores/")

	make_packages(2, 10)
	many = get_query_count(client, "/api/scores/")

	assert many == few


def test_collection_view_queries_dont_grow_with_packages(client):
	owner = create_user("owner")
	collection = create_collection(owner, make_packages(0, 2))
	few = get_query_count(client, "/api/collections/owner/favorites/")

	collection = db.session.merge(collection)
	for package in make_packages(2, 10):
		item = CollectionPackage()
		item.package = package
		item.collection = collection
		db.session.add(item)
	db.session.commit()
	many = get_query_count(client, "/api/collections/owner/favorites/")

	assert many == few


def test_collection_view_release(client):
	"""Each item has its package's latest approved release, or None"""
	owner = create_user("owner")
	with_releases = create_package("withreleases", owner)
	create_release(with_releases, "1.0")
	latest = create_release(with_releases, "2.0")
	create_release(with_releases, "3.0", approved=False)
	without_release = create_package("withoutrelease", owner)
	create_release(without_release, "1.0", approved=False)
	create_collection(owner, [with_releases, without_release])

	data = get_json(client, "/api/collections/owner/favorites/")
	releases = {x["package"]["name"]: x["package"]["release"] for x in data["items"]}
	assert releases == {"withreleases": latest.id, "withoutrelease": None}


def test_dependencies_with_limit(client):
	"""`limit` caps the page size, as paginate() can't count a query with a LIMIT"""
	make_packages(0, 3)

	data = get_json(client, "/api/dependencies/?limit=2")
	assert data["per_page"] == 2
	assert data["total"] == 3
	assert len(data["items"]) == 2

	data = get_json(client, "/api/dependencies/?lucky=1")
	assert len(data["items"]) == 1


def test_reviews_skip_review_without_thread(client):
	author = create_user("author")
	package = create_package("pkg", author)
	create_review(create_user("kept"), package)
	orphan = create_review(create_user("orphan"), package)
	orphan.thread.review = None
	db.session.commit()

	data = get_json(client, "/api/reviews/")
	assert [x["user"]["username"] for x in data["items"]] == ["kept"]
	assert data["total"] == 1

	data = get_json(client, "/api/packages/author/pkg/reviews/")
	assert [x["user"]["username"] for x in data] == ["kept"]
