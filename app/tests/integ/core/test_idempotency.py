# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

import re

from redis.exceptions import RedisError

from app import app
from app.default_data import populate_test_data
from app.models import db, User, UserRank, Thread, ThreadReply
from app.utils import idempotency
from app.utils.user import make_flask_login_password
from ..utils import login


def _login_user(client, username: str = "poster", rank: UserRank = UserRank.NEW_MEMBER) -> User:
	user = User(username, True)
	user.rank = rank
	user.password = make_flask_login_password("password")
	db.session.add(user)
	db.session.commit()
	login(client, username, "password")
	return user


def _make_thread() -> Thread:
	thread = Thread()
	thread.title = "Existing thread"
	thread.author = User.query.filter_by(username="rubenwardy").one()
	db.session.add(thread)

	first_reply = ThreadReply()
	first_reply.thread = thread
	first_reply.author = thread.author
	first_reply.comment = "Opening post"
	db.session.add(first_reply)
	db.session.commit()
	return thread


def _extract_submission_token(html: bytes) -> str:
	match = re.search(rb'name="submission_token"[^>]*value="([^"]+)"', html)
	if not match:
		match = re.search(rb'value="([^"]+)"[^>]*name="submission_token"', html)
	assert match is not None, "submission_token hidden input not found"
	return match.group(1).decode("utf-8")


def test_duplicate_comment_prevented(client):
	populate_test_data(db.session)
	user = _login_user(client)
	thread = _make_thread()
	url = f"/threads/{thread.id}/"

	token = _extract_submission_token(client.get(url).data)

	for _ in range(3):
		rv = client.post(url, data=dict(comment="Hello world", submission_token=token))
		assert rv.status_code == 302
		assert rv.headers["Location"].endswith(url)

	assert ThreadReply.query.filter_by(author=user).count() == 1

	# Duplicate attempts did not consume the 2/minute new-member rate limit
	token2 = _extract_submission_token(client.get(url).data)
	assert token2 != token
	rv = client.post(url, data=dict(comment="Second comment", submission_token=token2))
	assert rv.status_code == 302
	assert ThreadReply.query.filter_by(author=user).count() == 2


def test_duplicate_new_thread_prevented(client):
	populate_test_data(db.session)
	user = _login_user(client)
	url = "/packages/Jeija/mesecons/threads/new/"

	token = _extract_submission_token(client.get(url).data)

	locations = []
	for _ in range(3):
		rv = client.post(url, data=dict(
			title="My new thread",
			comment="This is a long enough opening post",
			submission_token=token,
		))
		assert rv.status_code == 302
		locations.append(rv.headers["Location"])

	threads = Thread.query.filter_by(author=user).all()
	assert len(threads) == 1
	expected_url = f"/threads/{threads[0].id}/"
	assert all(loc.endswith(expected_url) for loc in locations)

	# Duplicate attempts did not consume the 2/hour new-member rate limit
	token2 = _extract_submission_token(client.get(url).data)
	rv = client.post(url, data=dict(
		title="Another thread",
		comment="Another long enough opening post",
		submission_token=token2,
	))
	assert rv.status_code == 302
	assert Thread.query.filter_by(author=user).count() == 2


def test_fresh_token_allows_identical_comment(client):
	populate_test_data(db.session)
	user = _login_user(client)
	thread = _make_thread()
	url = f"/threads/{thread.id}/"

	for _ in range(2):
		token = _extract_submission_token(client.get(url).data)
		rv = client.post(url, data=dict(comment="Identical text", submission_token=token))
		assert rv.status_code == 302

	assert ThreadReply.query.filter_by(author=user).count() == 2


def test_blocked_domain_does_not_burn_token(client, monkeypatch):
	monkeypatch.setitem(app.config, "BLOCKED_DOMAINS", ["blocked.example"])
	populate_test_data(db.session)
	user = _login_user(client)
	thread = _make_thread()
	url = f"/threads/{thread.id}/"

	token = _extract_submission_token(client.get(url).data)

	rv = client.post(url, data=dict(comment="See https://blocked.example/x", submission_token=token))
	assert b"Linking to blocked sites is not allowed" in rv.data
	assert ThreadReply.query.filter_by(author=user).count() == 0

	rv = client.post(url, data=dict(comment="Fixed comment without link", submission_token=token))
	assert rv.status_code == 302
	assert ThreadReply.query.filter_by(author=user).count() == 1


def test_idempotency_fails_open_when_redis_down(client, monkeypatch):
	populate_test_data(db.session)
	user = _login_user(client)
	thread = _make_thread()
	url = f"/threads/{thread.id}/"

	token = _extract_submission_token(client.get(url).data)

	def fail(*args, **kwargs):
		raise RedisError("Redis is down")

	monkeypatch.setattr(idempotency.redis_client, "set", fail)

	rv = client.post(url, data=dict(comment="Posted while Redis is down", submission_token=token))
	assert rv.status_code == 302
	assert ThreadReply.query.filter_by(author=user).count() == 1


def test_duplicate_new_thread_at_rate_limit_redirects_to_thread(client):
	populate_test_data(db.session)
	user = _login_user(client)
	url = "/packages/Jeija/mesecons/threads/new/"

	token = _extract_submission_token(client.get(url).data)
	rv = client.post(url, data=dict(title="First thread", comment="This is a long enough opening post", submission_token=token))
	assert rv.status_code == 302

	# Second thread uses the last of the 2/hour new-member slots
	token = _extract_submission_token(client.get(url).data)
	locations = []
	for _ in range(2):
		rv = client.post(url, data=dict(title="Second thread", comment="Another long enough opening post", submission_token=token))
		assert rv.status_code == 302
		locations.append(rv.headers["Location"])

	second = Thread.query.filter_by(author=user, title="Second thread").one()
	assert all(loc.endswith(f"/threads/{second.id}/") for loc in locations)
	assert b"Please wait before opening another thread" not in client.get(locations[1]).data


def test_pending_duplicate_comment_shows_message(client):
	populate_test_data(db.session)
	user = _login_user(client)
	thread = _make_thread()
	url = f"/threads/{thread.id}/"

	token = _extract_submission_token(client.get(url).data)
	claimed, _ = idempotency.claim_submission_token(f"comment:{thread.id}", user.id, token)
	assert claimed

	rv = client.post(url, data=dict(comment="Hello world", submission_token=token), follow_redirects=True)
	assert b"Your comment is still being posted" in rv.data
	assert ThreadReply.query.filter_by(author=user).count() == 0


def test_pending_token_has_short_ttl():
	key_args = ("comment:1", 1, idempotency.make_submission_token())
	claimed, _ = idempotency.claim_submission_token(*key_args)
	assert claimed
	key = idempotency._make_key(*key_args)
	assert key is not None
	assert 0 < idempotency.redis_client.ttl(key) <= 60

	idempotency.complete_submission_token(*key_args, "/threads/1/")
	assert idempotency.redis_client.ttl(key) > 60
