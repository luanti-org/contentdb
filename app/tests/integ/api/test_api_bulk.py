# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

"""
API endpoints that list many packages or reviews. These timed out in production when they ran queries per item.
"""

from typing import Any

from app.models import db
from ..factories import create_user, create_package, create_release, create_screenshot, create_review, \
	client_request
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
