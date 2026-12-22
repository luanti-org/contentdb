# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

import datetime
import re
from unittest.mock import MagicMock

import pytest

from flask import url_for, g

from app import app

from app.blueprints.users import account
from app.models import User, UserEmailVerification, UserRank, UserSession, db
from app.tasks.usertasks import delete_expired_sessions
from app.utils.misc import hash_token
from app.utils.user import make_flask_login_password
from ..utils import login, logout, is_logged_in
from ..factories import create_user, login_as, get_user, client_request, DEFAULT_PASSWORD


def test_login_logout(client):
	rv = client.get("/")
	assert not is_logged_in(rv)

	assert b"Sign out" not in rv.data
	rv = login(client, "rubenwardy", "tuckfrump")
	assert b"Sign out" in rv.data
	assert is_logged_in(rv)

	rv = client.get("/")
	assert is_logged_in(rv)

	rv = logout(client)
	assert not is_logged_in(rv)

	rv = login(client, "rubenwardy", "wrongpass")
	assert b"Incorrect password. Did you set one?" in rv.data
	assert not is_logged_in(rv)

	rv = login(client, "badname", "wrongpass")
	assert b"User badname does not exist" in rv.data
	assert not is_logged_in(rv)

	rv = login(client, "bad@email.com", "wrongpass")
	assert b"Incorrect email or password" in rv.data
	assert not is_logged_in(rv)


def register(client, username, display_name, password, email, question):
	return client.post("/user/register/", data=dict(
			username=username,
			display_name=display_name,
			email=email,
			password=password,
			question=question,
			agree=True
	), follow_redirects=True)


def test_register(client):
	username = "testuser123"
	password = "VYjNnjdDPhCVUZx"
	assert User.query.filter_by(username=username).first() is None

	rv = register(client, username, "Test User", "password", "test@example.com", "13")
	assert b"Field must be between 12 and 100 characters long." in rv.data

	rv = register(client, username, "Test User", password, "test@example.com", "13")
	assert b"Incorrect captcha answer" in rv.data

	rv = register(client, "££££!!!", "Test User", password, "test@example.com", "13")
	assert b"invalid-feedback" in rv.data
	assert b"Only alphabetic letters (A-Za-z), numbers (0-9), underscores (_), minuses (-), and periods (.) allowed</p>" in rv.data


def test_register_flow(client, monkeypatch):
	send_verify_email = MagicMock()
	monkeypatch.setattr(account, "send_verify_email", send_verify_email)

	username = "testuser123"
	password = "VYjNnjdDPhCVUZx"

	assert User.query.filter_by(username=username).first() is None

	rv = register(client, username, "Test User", password, "test@example.com", "19")
	assert b"We've sent an email to the address you specified" in rv.data

	user = User.query.filter_by(username=username).first()
	assert user is not None
	assert user.username == username
	assert user.display_name == "Test User"
	assert not user.is_active
	assert user.email_confirmed_at is None
	assert user.email == "test@example.com"

	rv = login(client, username, password)
	assert b"You need to confirm the registration email" in rv.data
	assert not is_logged_in(rv)

	email = UserEmailVerification.query.filter_by(user_id=user.id).first()
	assert email is not None

	# Only the hash is stored, the token is sent by email
	send_verify_email.delay.assert_called_once()
	token = send_verify_email.delay.call_args.args[1]
	assert email.token_hash == hash_token(token)
	assert token not in email.token_hash

	rv = client.get(url_for('users.verify_email', token="wrong" + token), follow_redirects=True)
	assert b"Unknown verification token!" in rv.data

	rv = client.get(url_for('users.verify_email', token=token), follow_redirects=True)
	assert b"Confirm email for " + username.encode() in rv.data
	assert not User.query.filter_by(username=username).one().is_active

	rv = client.post(url_for('users.verify_email', token=token), follow_redirects=True)
	assert b"You may now log in" in rv.data

	assert b"Sign out" not in rv.data
	rv = login(client, username, password)
	assert b"Sign out" in rv.data
	assert is_logged_in(rv)


def set_password(client, password):
	return client.post("/user/set-password/", data=dict(
			password=password,
			password2=password,
	), follow_redirects=True)


def test_require_password_reset(client, monkeypatch):
	send_verify_email = MagicMock()
	monkeypatch.setattr(account, "send_verify_email", send_verify_email)

	old_password = "OldPasswordLeaked"
	new_password = "VYjNnjdDPhCVUZx"

	user = User.query.filter_by(username="rubenwardy").one()
	user.email = "rubenwardy@example.com"
	user.password = make_flask_login_password(old_password)
	db.session.commit()

	rv = login(client, "rubenwardy", old_password)
	assert is_logged_in(rv)

	rv = client.post("/admin/", data=dict(action="require_password_reset"), follow_redirects=True)
	assert b"Required 1 users to reset their password" in rv.data

	user = User.query.filter_by(username="rubenwardy").one()
	assert user.password is None
	assert user.old_password is not None
	assert user.is_password_reset_required

	# Existing sessions are forced to the set password page
	rv = client.get("/")
	assert rv.status_code == 302
	assert rv.headers["Location"].endswith("/user/set-password/")

	# Static files and stylesheets are still served
	assert client.get("/static/custom.css").status_code == 200
	assert client.get("/static/libs/bootstrap.min.css").status_code == 200

	# Help pages are still accessible
	assert client.get("/help/contact_us/").status_code == 200

	# An incorrect password gives the usual error, so a reset isn't leaked
	logout(client)
	rv = login(client, "rubenwardy", "IncorrectPassword")
	assert b"Incorrect password. Did you set one?" in rv.data
	assert b"You need to reset your password" not in rv.data
	assert not is_logged_in(rv)

	rv = login(client, user.email, "IncorrectPassword")
	assert b"Incorrect email or password" in rv.data
	assert b"You need to reset your password" not in rv.data
	assert UserEmailVerification.query.filter_by(user_id=user.id).count() == 0

	# Password login is blocked, even with the correct old password. A reset email is sent instead, whether the
	# username or email was used.
	for i, username in enumerate(["rubenwardy", user.email]):
		rv = client.post("/user/login/", data=dict(username=username, password=old_password))
		assert rv.status_code == 302
		assert rv.headers["Location"].endswith("/email_sent/")
		rv = client.get(rv.headers["Location"])
		assert rv.status_code == 200
		assert not is_logged_in(rv)
		assert UserEmailVerification.query.filter_by(user_id=user.id, is_password_reset=True).count() == i + 1
		assert send_verify_email.delay.call_count == i + 1
		assert send_verify_email.delay.call_args.args[0] == user.email

	token = send_verify_email.delay.call_args.args[1]
	ver = UserEmailVerification.query.filter_by(token_hash=hash_token(token)).one()
	assert ver.email == user.email
	assert ver.is_password_reset

	rv = client.post(url_for("users.verify_email", token=token))
	assert rv.status_code == 302
	assert rv.headers["Location"].endswith("/user/set-password/")

	rv = set_password(client, old_password)
	assert b"You cannot reuse your previous password" in rv.data
	assert User.query.filter_by(username="rubenwardy").one().is_password_reset_required

	rv = set_password(client, new_password)
	assert b"Your password has been changed successfully." in rv.data

	user = User.query.filter_by(username="rubenwardy").one()
	assert not user.is_password_reset_required
	assert user.old_password is not None

	rv = client.get("/")
	assert rv.status_code == 200

	logout(client)
	rv = login(client, "rubenwardy", new_password)
	assert is_logged_in(rv)


def test_set_password_shows_email_as_required(client):
	user = create_user("no_email", email=None, password=None)
	login_as(client, user)

	rv = client.get("/user/set-password/")
	assert rv.status_code == 200
	html = rv.data.decode("utf-8")
	email_label = html.index('<label for="email"')
	password_label = html.index('<label for="password"')
	assert "Required" in html[email_label:password_label]
	assert 'id="email" name="email" required' in html

	rv = set_password(client, "VYjNnjdDPhCVUZx")
	assert b"This field is required." in rv.data
	assert get_user("no_email").password is None


def test_set_password_email_is_optional_if_user_has_one(client):
	user = create_user("has_email", password=None)
	login_as(client, user)

	html = client.get("/user/set-password/").data.decode("utf-8")
	assert 'name="email"' not in html

	rv = set_password(client, "VYjNnjdDPhCVUZx")
	assert b"Your password has been changed successfully." in rv.data
	assert get_user("has_email").password is not None


def test_set_password_with_email_in_use(client):
	password = "VYjNnjdDPhCVUZx"

	other = User("other_user", active=True, email="taken@example.com")
	other.rank = UserRank.MEMBER
	db.session.add(other)

	user = User.query.filter_by(username="rubenwardy").one()
	user.password = make_flask_login_password("tuckfrump")
	db.session.commit()

	login(client, "rubenwardy", "tuckfrump")
	user.password = None
	db.session.commit()

	rv = client.post("/user/set-password/", data=dict(
			email="taken@example.com",
			password=password,
			password2=password,
	), follow_redirects=True)
	assert b"Your password has been changed successfully." in rv.data

	# Discard anything that wasn't committed
	db.session.rollback()

	user = User.query.filter_by(username="rubenwardy").one()
	assert user.password is not None
	assert user.email is None


def get_fresh(client, url):
	# The client fixture keeps one app context for the whole test, so Flask-Login's cached user in g would
	# otherwise survive between requests
	g.pop("_login_user", None)
	return client.get(url)


def login_fresh(client, username, password):
	g.pop("_login_user", None)
	return login(client, username, password)


def copy_session(source, dest):
	with source.session_transaction() as source_sess:
		data = dict(source_sess)
	with dest.session_transaction() as dest_sess:
		dest_sess.update(data)


def get_session_token(client):
	with client.session_transaction() as sess:
		return sess["_user_id"]


def test_session_token_is_hashed(client):
	user = User.query.filter_by(username="rubenwardy").one()

	login_fresh(client, "rubenwardy", "tuckfrump")
	token = get_session_token(client)

	user_session = UserSession.query.filter_by(user_id=user.id).one()
	assert user_session.token_hash == hash_token(token)
	assert token not in user_session.token_hash

	# Knowing SECRET_KEY lets you forge a session, but the username or the stored hash isn't enough
	for forged in [user.username, user_session.token_hash]:
		with client.session_transaction() as sess:
			sess["_user_id"] = forged
		assert not is_logged_in(get_fresh(client, "/"))


def test_logout_ends_copied_session(client):
	login_fresh(client, "rubenwardy", "tuckfrump")

	copy = app.test_client()
	copy_session(client, copy)
	assert is_logged_in(get_fresh(copy, "/"))

	logout(client)
	assert UserSession.query.count() == 0
	assert not is_logged_in(get_fresh(copy, "/"))


def test_each_login_has_its_own_session(client):
	other = app.test_client()
	login_fresh(other, "rubenwardy", "tuckfrump")
	login_fresh(client, "rubenwardy", "tuckfrump")
	assert UserSession.query.count() == 2
	assert get_session_token(client) != get_session_token(other)

	assert is_logged_in(get_fresh(client, "/"))
	assert is_logged_in(get_fresh(other, "/"))


def test_change_password_ends_other_sessions(client):
	other = app.test_client()
	login_fresh(other, "rubenwardy", "tuckfrump")
	assert is_logged_in(get_fresh(other, "/"))

	login_fresh(client, "rubenwardy", "tuckfrump")
	rv = client.post("/user/change-password/", data=dict(
			old_password="tuckfrump", password="VYjNnjdDPhCVUZx", password2="VYjNnjdDPhCVUZx"),
			follow_redirects=True)
	assert b"Your password has been changed successfully." in rv.data

	assert UserSession.query.count() == 1
	assert is_logged_in(get_fresh(client, "/"))
	assert not is_logged_in(get_fresh(other, "/"))


def test_require_password_reset_ends_other_sessions(client):
	other = app.test_client()
	login_fresh(other, "rubenwardy", "tuckfrump")
	assert is_logged_in(get_fresh(other, "/"))

	login_fresh(client, "rubenwardy", "tuckfrump")
	rv = client.post("/admin/", data=dict(action="require_password_reset"), follow_redirects=True)
	assert b"Required 1 users to reset their password" in rv.data

	# The admin who ran the action keeps their session, and is sent to set a new password
	rv = get_fresh(client, "/")
	assert rv.status_code == 302
	assert rv.headers["Location"].endswith("/user/set-password/")

	# Other sessions can't be used to set a new password.
	# Their Anubis bypass cookie is no longer valid, so is deleted first
	rv = get_fresh(other, "/user/set-password/")
	assert rv.status_code == 307
	rv = get_fresh(other, "/user/set-password/")
	assert rv.status_code == 302
	assert "/user/login/" in rv.headers["Location"]


def test_switch_user_ends_admin_session(client):
	target = User("target_user", active=True)
	target.rank = UserRank.MEMBER
	db.session.add(target)
	db.session.commit()

	login_fresh(client, "rubenwardy", "tuckfrump")
	admin_copy = app.test_client()
	copy_session(client, admin_copy)

	rv = client.post("/admin/switchuser/", data=dict(username="target_user"), follow_redirects=True)
	assert b"target_user" in rv.data

	admin = User.query.filter_by(username="rubenwardy").one()
	assert UserSession.query.filter_by(user_id=admin.id).count() == 0
	assert UserSession.query.filter_by(user_id=target.id).count() == 1
	assert not is_logged_in(get_fresh(admin_copy, "/"))


@pytest.mark.parametrize("field,age", [
	("last_used_at", UserSession.IDLE_TIMEOUT),
	("created_at", UserSession.MAX_AGE),
])
def test_expired_session(client, field, age):
	login_fresh(client, "rubenwardy", "tuckfrump")
	user_session = UserSession.query.one()
	setattr(user_session, field, datetime.datetime.utcnow() - age - datetime.timedelta(minutes=1))
	db.session.commit()

	assert not is_logged_in(get_fresh(client, "/"))
	db.session.expire_all()
	assert UserSession.query.count() == 0


def test_last_used_at_is_updated(client):
	login_fresh(client, "rubenwardy", "tuckfrump")
	user_session = UserSession.query.one()

	# Recent sessions aren't written to on every request
	recent = datetime.datetime.utcnow() - datetime.timedelta(minutes=1)
	user_session.last_used_at = recent
	db.session.commit()
	get_fresh(client, "/")
	db.session.expire_all()
	assert UserSession.query.one().last_used_at == recent

	old = datetime.datetime.utcnow() - datetime.timedelta(days=1)
	UserSession.query.one().last_used_at = old
	db.session.commit()
	assert is_logged_in(get_fresh(client, "/"))
	db.session.expire_all()
	assert UserSession.query.one().last_used_at > recent


def test_delete_expired_sessions(client):
	user = User.query.filter_by(username="rubenwardy").one()
	now = datetime.datetime.utcnow()
	for i, (created_at, last_used_at) in enumerate([
		(now, now),
		(now - UserSession.MAX_AGE - datetime.timedelta(days=1), now),
		(now, now - UserSession.IDLE_TIMEOUT - datetime.timedelta(days=1)),
	]):
		user_session = UserSession()
		user_session.user = user
		user_session.token_hash = hash_token(str(i))
		user_session.created_at = created_at
		user_session.last_used_at = last_used_at
		db.session.add(user_session)
	db.session.commit()

	delete_expired_sessions()
	db.session.expire_all()
	assert [x.token_hash for x in UserSession.query.all()] == [hash_token("0")]


def test_login_again_ends_previous_session(client):
	target = User("target_user", active=True, email="target@example.com")
	target.rank = UserRank.MEMBER
	db.session.add(target)
	ver = UserEmailVerification()
	ver.user = target
	ver.token_hash = hash_token("reset-token")
	ver.email = target.email
	ver.is_password_reset = True
	db.session.add(ver)
	db.session.commit()

	login_fresh(client, "rubenwardy", "tuckfrump")
	old_copy = app.test_client()
	copy_session(client, old_copy)

	# Opening a password reset link logs in as that user, replacing the current session
	g.pop("_login_user", None)
	rv = client.post(url_for("users.verify_email", token="reset-token"))
	assert rv.headers["Location"].endswith("/user/set-password/")

	admin = User.query.filter_by(username="rubenwardy").one()
	assert UserSession.query.filter_by(user_id=admin.id).count() == 0
	assert not is_logged_in(get_fresh(old_copy, "/"))


def test_password_reset_link_needs_confirming(client):
	target = create_user("target_user")
	ver = UserEmailVerification()
	ver.user = target
	ver.token_hash = hash_token("reset-token")
	ver.email = target.email
	ver.is_password_reset = True
	db.session.add(ver)
	db.session.commit()

	other = app.test_client()
	login_fresh(other, "target_user", DEFAULT_PASSWORD)

	app.config["WTF_CSRF_ENABLED"] = True
	url = url_for("users.verify_email", token="reset-token")
	g.pop("csrf_token", None)

	# Opening the link, such as by a link scanner in an email client, changes nothing
	rv = client_request(client, "GET", url)
	assert rv.status_code == 200
	assert b"Reset password for target_user" in rv.data
	assert not is_logged_in(rv)

	# A POST without the CSRF token from that page doesn't count
	rv = client_request(client, "POST", url)
	assert rv.status_code == 400
	assert not is_logged_in(rv)

	user = get_user("target_user")
	assert user.password is not None
	assert UserEmailVerification.query.filter_by(user_id=user.id).count() == 1
	assert is_logged_in(get_fresh(other, "/"))

	match = re.search(r'name="csrf_token" type="hidden" value="([^"]+)"', client_request(client, "GET", url).data.decode())
	assert match
	rv = client_request(client, "POST", url, data={"csrf_token": match.group(1)})
	assert rv.status_code == 302
	assert rv.headers["Location"].endswith("/user/set-password/")

	user = get_user("target_user")
	assert user.password is None
	assert UserEmailVerification.query.filter_by(user_id=user.id).count() == 0
	assert not is_logged_in(get_fresh(other, "/"))


@pytest.mark.parametrize("active, email", [
	(False, "target@example.com"),
	(True, "new@example.com"),
	(True, "target@example.com"),
])
def test_email_verification_link_needs_confirming(client, active, email):
	target = create_user("target_user", email="target@example.com", active=active)
	ver = UserEmailVerification()
	ver.user = target
	ver.token_hash = hash_token("verify-token")
	ver.email = email
	db.session.add(ver)
	db.session.commit()

	app.config["WTF_CSRF_ENABLED"] = True
	url = url_for("users.verify_email", token="verify-token")
	g.pop("csrf_token", None)

	# Opening the link, such as by a link scanner in an email client, changes nothing
	rv = client_request(client, "GET", url)
	assert rv.status_code == 200
	assert b"Confirm email for target_user" in rv.data

	rv = client_request(client, "POST", url)
	assert rv.status_code == 400

	user = get_user("target_user")
	assert user.is_active == active
	assert user.email == "target@example.com"
	assert UserEmailVerification.query.filter_by(user_id=user.id).count() == 1

	match = re.search(r'name="csrf_token" type="hidden" value="([^"]+)"', client_request(client, "GET", url).data.decode())
	assert match
	rv = client_request(client, "POST", url, data={"csrf_token": match.group(1)})
	assert rv.status_code == 302

	user = get_user("target_user")
	assert user.is_active
	assert user.email == email
	assert UserEmailVerification.query.filter_by(user_id=user.id).count() == 0


def test_modtools_rank_banned_ends_sessions(client):
	target = User("target_user", active=True)
	target.rank = UserRank.MEMBER
	target.password = make_flask_login_password("password123")
	db.session.add(target)
	db.session.commit()

	other = app.test_client()
	login_fresh(other, "target_user", "password123")
	assert UserSession.query.filter_by(user_id=target.id).count() == 1

	login_fresh(client, "rubenwardy", "tuckfrump")
	client.post("/users/target_user/modtools/", data=dict(
			username="target_user", display_name="target_user", rank="BANNED"), follow_redirects=True)

	db.session.expire_all()
	assert User.query.filter_by(username="target_user").one().rank == UserRank.BANNED
	assert UserSession.query.filter_by(user_id=target.id).count() == 0


def test_unblock_password_reset(client, monkeypatch):
	monkeypatch.setattr(account, "send_verify_email", MagicMock())
	old_password = "OldPasswordLeaked"
	new_password = "VYjNnjdDPhCVUZx"

	target = User("target_user", active=True)
	target.rank = UserRank.MEMBER
	target.old_password = make_flask_login_password(old_password)
	target.password = None
	target.email = "target@example.com"
	db.session.add(target)
	db.session.commit()
	assert target.is_password_login_blocked

	rv = client.post("/user/login/", data=dict(username="target_user", password=old_password))
	assert rv.headers["Location"].endswith("/email_sent/")

	# A moderator unblocks password login
	rv = login(client, "rubenwardy", "tuckfrump")
	assert is_logged_in(rv)
	rv = client.get("/users/target_user/modtools/")
	assert b"Unblock" in rv.data

	rv = client.post("/users/target_user/modtools/unblock-password/", follow_redirects=True)
	assert b"Unblocked password login on target_user" in rv.data

	target = User.query.filter_by(username="target_user").one()
	assert not target.is_password_login_blocked
	assert target.is_password_reset_required
	assert target.password == target.old_password

	# Unblocking again does nothing
	rv = client.post("/users/target_user/modtools/unblock-password/", follow_redirects=True)
	assert b"doesn&#39;t have a forced password reset" in rv.data
	logout(client)

	# The user can sign in with the old password, but must set a new one before doing anything else
	rv = client.post("/user/login/", data=dict(username="target_user", password=old_password))
	assert rv.status_code == 302
	rv = client.get("/")
	assert rv.status_code == 302
	assert rv.headers["Location"].endswith("/user/set-password/")
	assert client.get("/user/change-password/").headers["Location"].endswith("/user/set-password/")
	assert client.get("/user/set-password/").status_code == 200

	rv = set_password(client, old_password)
	assert b"You cannot reuse your previous password" in rv.data
	assert User.query.filter_by(username="target_user").one().is_password_reset_required

	rv = set_password(client, new_password)
	assert b"Your password has been changed successfully." in rv.data

	target = User.query.filter_by(username="target_user").one()
	assert not target.is_password_reset_required
	assert client.get("/").status_code == 200

	logout(client)
	assert is_logged_in(login(client, "target_user", new_password))


def make_blocked_user(email: str | None) -> User:
	user = User("target_user", active=True, email=email)
	user.rank = UserRank.MEMBER
	user.old_password = make_flask_login_password("OldPasswordLeaked")
	db.session.add(user)
	db.session.commit()
	assert user.is_password_login_blocked
	return user


def test_blocked_login_without_email_shows_help(client, monkeypatch):
	send_verify_email = MagicMock()
	monkeypatch.setattr(account, "send_verify_email", send_verify_email)
	user = make_blocked_user(None)

	rv = client.post("/user/login/", data=dict(username="target_user", password="OldPasswordLeaked"))
	assert rv.status_code == 302
	assert rv.headers["Location"].endswith("/help/password_reset/")
	rv = client.get(rv.headers["Location"])
	assert b"Password Reset Required" in rv.data
	assert b"Too many emails" not in rv.data
	assert not is_logged_in(rv)
	assert UserEmailVerification.query.filter_by(user_id=user.id).count() == 0
	send_verify_email.delay.assert_not_called()


def test_blocked_login_rate_limited_shows_help(client, monkeypatch):
	send_verify_email = MagicMock()
	monkeypatch.setattr(account, "send_verify_email", send_verify_email)
	monkeypatch.setattr(account, "hit_email_ratelimit", lambda email: False)
	user = make_blocked_user("target@example.com")

	rv = client.post("/user/login/", data=dict(username="target_user", password="OldPasswordLeaked"))
	assert rv.status_code == 302
	assert rv.headers["Location"].endswith("/help/password_reset/")
	rv = client.get(rv.headers["Location"])
	assert b"Password Reset Required" in rv.data
	assert b"Too many emails have been sent recently" in rv.data
	assert not is_logged_in(rv)
	assert UserEmailVerification.query.filter_by(user_id=user.id).count() == 0
	send_verify_email.delay.assert_not_called()


def test_unblock_password_reset_requires_permission(client):
	target = User("target_user", active=True)
	target.rank = UserRank.MEMBER
	target.old_password = make_flask_login_password("OldPasswordLeaked")
	db.session.add(target)

	moderator = User("moderator_user", active=True)
	moderator.rank = UserRank.MODERATOR
	moderator.password = make_flask_login_password("VYjNnjdDPhCVUZx")
	db.session.add(moderator)
	db.session.commit()

	# Moderators can't unblock someone of the same rank or above
	rv = login(client, "moderator_user", "VYjNnjdDPhCVUZx")
	assert is_logged_in(rv)
	assert client.post("/users/rubenwardy/modtools/unblock-password/").status_code == 403
	logout(client)

	# Members aren't moderators
	moderator.rank = UserRank.MEMBER
	db.session.commit()
	login(client, "moderator_user", "VYjNnjdDPhCVUZx")
	rv = client.post("/users/target_user/modtools/unblock-password/")
	assert rv.status_code in (302, 403)
	assert User.query.filter_by(username="target_user").one().is_password_login_blocked
