# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

import datetime
import re
from functools import wraps
from typing import Optional

from flask_babel import gettext
from flask_login import login_user, logout_user, current_user
from passlib.handlers.bcrypt import bcrypt
from flask import redirect, url_for, abort, flash, g, request
from werkzeug import Response
from sqlalchemy.orm import joinedload
from werkzeug.local import LocalProxy

from app.utils.flask import is_safe_url
from app.utils.misc import random_string, hash_token
from app.models import User, UserRank, UserNotificationPreferences, UserSession, db
from app.domain.email_bounces import get_email_bounce


def is_username_valid(username: str) -> bool:
	return username is not None and len(username) >= 2 and \
			bool(re.match(r"^[A-Za-z0-9._-]*$", username)) and not re.match(r"^\.*$", username)


def make_valid_username(username: str) -> str:
	return re.sub(r"[^A-Za-z0-9._-]+", "_", username)


def _request_client_info() -> tuple[str | None, str | None]:
	"""
	Returns the IP address and user agent of the current request, for recording on its UserSession.
	"""
	user_agent = request.user_agent.string or None
	return request.remote_addr, user_agent[:UserSession.USER_AGENT_MAX_LENGTH] if user_agent else None


def _unwrap_user(user: User) -> User:
	if isinstance(user, LocalProxy):
		return user._get_current_object()
	return user


def login_user_with_session(user: User, remember: bool = False, force: bool = False, cancel_deletion: bool = True,
		fresh: bool = True, alert: bool = True) -> bool:
	"""
	Starts a new login session and logs the user into it.
	Use this instead of flask_login.login_user.
	Logging in cancels a pending account deletion, unless cancel_deletion is False (such as when an admin switches user).
	The session is fresh, allowing sensitive actions for UserSession.FRESH_FOR, unless fresh is False.
	Emails some users about the sign in (see should_alert_sign_in), unless alert is False.
	Commits the database session.
	"""
	user = _unwrap_user(user)
	if not force and not user.is_active:
		return False

	# End current sessions, as they're being replaced
	if current_user.is_authenticated and current_user._session_id is not None:
		UserSession.query.filter_by(id=current_user._session_id).delete(synchronize_session=False)

	token = random_string(64)
	user_session = UserSession()
	user_session.user = user
	user_session.token_hash = hash_token(token)
	user_session.reauthenticated_at = datetime.datetime.utcnow() if fresh else None
	user_session.ip_address, user_session.user_agent = _request_client_info()
	db.session.add(user_session)

	if cancel_deletion:
		from app.domain.user_deletion import cancel_user_deletion
		if cancel_user_deletion(user, user):
			flash(gettext("Your account deletion has been cancelled"), "success")

	db.session.commit()

	if alert:
		from app.domain.sign_in_alerts import should_alert_sign_in, send_sign_in_alert
		if should_alert_sign_in(user):
			send_sign_in_alert(user, user_session)

	user._session_token = token
	user._session_id = user_session.id
	user._session_reauthenticated_at = user_session.reauthenticated_at
	return login_user(user, remember=remember, force=force)


def load_user_from_session_token(token: str | None) -> User | None:
	"""
	Flask-Login user_loader. The token comes from the session or remember cookie.
	"""
	if not token:
		return None

	user_session = UserSession.query.options(joinedload(UserSession.user)) \
		.filter_by(token_hash=hash_token(token)).first()
	if user_session is None:
		return None

	# The loader can run part way through a request, so leave the writes to update_user_session()
	if user_session.is_expired:
		g.expired_user_session_id = user_session.id
		return None

	if user_session.last_used_at < datetime.datetime.utcnow() - UserSession.LAST_USED_RESOLUTION:
		g.stale_user_session_id = user_session.id

	user = user_session.user
	user._session_token = token
	user._session_id = user_session.id
	user._session_reauthenticated_at = user_session.reauthenticated_at
	return user


def update_user_session():
	"""
	Deletes the current session if it expired, or updates its last_used_at.
	Must be the first before_request hook. At that point the request has only
	read from the database, so committing can't save changes that a view
	meant to discard.
	"""
	# Runs the user loader
	if not current_user.is_authenticated:
		expired_id = g.pop("expired_user_session_id", None)
		if expired_id is not None:
			UserSession.query.filter_by(id=expired_id).delete(synchronize_session=False)
			db.session.commit()
		return

	stale_id = g.pop("stale_user_session_id", None)
	if stale_id is not None:
		ip_address, user_agent = _request_client_info()
		UserSession.query.filter_by(id=stale_id).update({
			"last_used_at": datetime.datetime.utcnow(),
			"ip_address": ip_address,
			"user_agent": user_agent,
		}, synchronize_session=False)
		db.session.commit()


def is_session_fresh() -> bool:
	"""
	Whether the current user logged in or re-authenticated within UserSession.FRESH_FOR.
	"""
	if not current_user.is_authenticated:
		return False

	reauthenticated_at = current_user._session_reauthenticated_at
	return reauthenticated_at is not None and \
		reauthenticated_at > datetime.datetime.utcnow() - UserSession.FRESH_FOR


def mark_session_fresh():
	"""
	Records that the current user has just re-authenticated. The caller must commit.
	"""
	now = datetime.datetime.utcnow()
	UserSession.query.filter_by(id=current_user._session_id) \
		.update({"reauthenticated_at": now}, synchronize_session=False)
	current_user._session_reauthenticated_at = now


def require_fresh_session(next_url: Optional[str] = None) -> Optional[Response]:
	"""
	Returns a redirect to the re-authentication page if the session isn't fresh, otherwise None.
	Use this before sensitive actions, such as changing the email address.

	`next_url` is where to return to afterwards. It defaults to the current page for GET requests. For other
	requests, it defaults to the page the form was submitted from, as a POST can't be redirected back to.
	"""
	if is_session_fresh():
		return None

	if next_url is None:
		if request.method == "GET":
			next_url = request.full_path.rstrip("?")
		elif request.referrer and is_safe_url(request.referrer):
			next_url = request.referrer
		else:
			next_url = url_for("homepage.home")

	return redirect(url_for("users.reauthenticate", next=next_url))


def fresh_login_required(f):
	"""
	Like login_required, but also requires a fresh session. See require_fresh_session.
	"""
	@wraps(f)
	def decorated_function(*args, **kwargs):
		if not current_user.is_authenticated:
			return redirect(url_for("users.login", next=request.full_path.rstrip("?")))

		ret = require_fresh_session()
		if ret:
			return ret

		return f(*args, **kwargs)

	return decorated_function


def logout_current_session():
	"""
	Ends the current login session, so that copies of the cookie stop working too.
	Use this instead of flask_login.logout_user.
	Commits the database session.
	"""
	if current_user.is_authenticated and current_user._session_id is not None:
		UserSession.query.filter_by(id=current_user._session_id).delete()
		db.session.commit()

	logout_user()


def end_user_sessions(user: User, keep_current: bool = False):
	"""
	Ends the user's login sessions on all devices.
	With keep_current, the session making this request continues if
	it belongs to the user. The caller must commit.
	"""
	query = UserSession.query.filter_by(user_id=user.id)
	if keep_current and current_user.is_authenticated and current_user.id == user.id and \
			current_user._session_id is not None:
		query = query.filter(UserSession.id != current_user._session_id)

	query.delete(synchronize_session=False)


def check_password_hash(stored, given):
	if stored is None or stored == "":
		return False

	return bcrypt.verify(given.encode("UTF-8"), stored)


def make_flask_login_password(plaintext):
	return bcrypt.hash(plaintext.encode("UTF-8"))


def get_safe_next_url(next_url: Optional[str]) -> Optional[str]:
	return next_url if next_url and is_safe_url(next_url) else None


def post_login(user: User, next_url):
	next_url = get_safe_next_url(next_url)

	# These come before next_url, and go on to it when done
	if not current_user.password:
		return redirect(url_for("users.set_password", next=next_url))

	if get_email_bounce(user.email):
		return redirect(url_for("users.email_bounced", next=next_url))

	if next_url:
		return redirect(next_url)

	notif_count = user.notifications.filter_by(read_at=None).count()
	if notif_count > 0:
		if notif_count >= 10:
			flash(gettext("You have a lot of notifications, you should either read or clear them"), "info")
		return redirect(url_for("notifications.list_all"))

	if user.notification_preferences is None:
		flash(gettext("Please consider enabling email notifications, you can customise how much is sent"), "info")
		return redirect(url_for("users.email_notifications", username=user.username))

	return redirect(url_for("homepage.home"))


def login_user_set_active(user: User, next_url: Optional[str] = None, *args, **kwargs):
	if user.rank == UserRank.NOT_JOINED and user.email is None:
		user.rank = UserRank.NEW_MEMBER
		if user.notification_preferences is None:
			# Added explicitly, as setting the relationship from the other side doesn't add it to the session
			db.session.add(UserNotificationPreferences(user))
		user.is_active = True
		db.session.commit()

	if login_user_with_session(user, *args, **kwargs):
		return post_login(user, next_url)

	return None


def rank_required(rank):
	def decorator(f):
		@wraps(f)
		def decorated_function(*args, **kwargs):
			if not current_user.is_authenticated:
				return redirect(url_for("users.login"))
			if not current_user.rank.at_least(rank):
				abort(403)

			return f(*args, **kwargs)

		return decorated_function
	return decorator
