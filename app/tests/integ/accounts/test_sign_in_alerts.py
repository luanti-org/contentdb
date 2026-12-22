# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

"""
Signing in emails Curators and above, and users who maintain an approved package.
"""

from unittest.mock import MagicMock

import pytest
from flask import g

from app.models import PackageState, UserEmailVerification, UserRank, db
from app.tasks import emails
from app.utils import sessions
from app.utils.misc import hash_token
from ..factories import create_user, create_package, client_request, DEFAULT_PASSWORD
from ..utils import login


IP = "203.0.113.5"
FIREFOX_LINUX = "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0"


class FakeReader:
	def get(self, ip: str):
		if ip == IP:
			return {
				"city": {"names": {"en": "London"}},
				"country": {"names": {"en": "United Kingdom"}},
			}
		return None


@pytest.fixture
def send_user_email(monkeypatch):
	mock = MagicMock()
	monkeypatch.setattr(emails, "send_user_email", mock)
	return mock


@pytest.fixture
def geoip(monkeypatch):
	monkeypatch.setattr(sessions, "_get_reader", lambda: FakeReader())


def sign_in(client, username: str, user_agent: str = FIREFOX_LINUX):
	# The test stack trusts one proxy, so X-Forwarded-For gives the client's IP
	rv = client_request(client, "POST", "/user/login/", data={"username": username, "password": DEFAULT_PASSWORD},
			headers={"X-Forwarded-For": IP, "User-Agent": user_agent})
	assert rv.status_code == 302


def test_curator_is_alerted(client, send_user_email, geoip):
	create_user("curator", rank=UserRank.CURATOR)

	sign_in(client, "curator")

	send_user_email.delay.assert_called_once()
	email, locale, subject, text, html = send_user_email.delay.call_args.args
	assert email == "curator@example.com"
	assert locale == "en"
	assert subject == "New sign in from Linux"
	assert "Device: Firefox on Linux" in text
	assert "Approximate location: London, United Kingdom" in text
	assert "change your password" in text
	assert "/user/change-password/" in text
	assert "/users/curator/settings/account/" in text
	assert "Firefox on Linux" in html
	assert "London, United Kingdom" in html
	assert "/user/change-password/" in html
	# The raw IP is never shown
	assert IP not in text
	assert IP not in html


@pytest.mark.parametrize("rank", [UserRank.NEW_MEMBER, UserRank.MEMBER, UserRank.TRUSTED_MEMBER])
def test_lower_ranks_without_packages_are_not_alerted(client, send_user_email, rank):
	create_user("user", rank=rank)

	sign_in(client, "user")

	send_user_email.delay.assert_not_called()


# Ranks above Curator
@pytest.mark.parametrize("rank", [UserRank.EDITOR, UserRank.MODERATOR, UserRank.ADMIN])
def test_higher_ranks_are_alerted(client, send_user_email, rank):
	create_user("staff", rank=rank)

	sign_in(client, "staff")

	send_user_email.delay.assert_called_once()


def test_author_of_approved_package_is_alerted(client, send_user_email):
	author = create_user("author")
	create_package("Mod", author)

	sign_in(client, "author")

	send_user_email.delay.assert_called_once()
	assert send_user_email.delay.call_args.args[0] == "author@example.com"


def test_maintainer_of_approved_package_is_alerted(client, send_user_email):
	maintainer = create_user("maintainer")
	create_package("Mod", create_user("author"), maintainers=[maintainer])

	sign_in(client, "maintainer")

	send_user_email.delay.assert_called_once()
	assert send_user_email.delay.call_args.args[0] == "maintainer@example.com"


@pytest.mark.parametrize("state", [PackageState.WIP, PackageState.READY_FOR_REVIEW, PackageState.DELETED])
def test_author_of_unapproved_package_is_not_alerted(client, send_user_email, state):
	create_package("Mod", create_user("author"), state=state)

	sign_in(client, "author")

	send_user_email.delay.assert_not_called()


def test_user_without_email_is_not_alerted(client, send_user_email):
	create_user("curator", rank=UserRank.CURATOR, email=None)

	sign_in(client, "curator")

	send_user_email.delay.assert_not_called()


def test_unknown_device_and_location(client, send_user_email, geoip):
	create_user("curator", rank=UserRank.CURATOR)

	rv = client_request(client, "POST", "/user/login/", data={"username": "curator", "password": DEFAULT_PASSWORD},
			headers={"X-Forwarded-For": "198.51.100.1", "User-Agent": "not a browser"})
	assert rv.status_code == 302

	_, _, subject, text, _ = send_user_email.delay.call_args.args
	assert subject == "New sign in to your ContentDB account"
	assert "Device: Unknown" in text
	assert "Approximate location: Unknown" in text


def test_user_locale_is_used(client, send_user_email):
	user = create_user("curator", rank=UserRank.CURATOR)
	user.locale = "de"
	db.session.commit()

	sign_in(client, "curator")

	assert send_user_email.delay.call_args.args[1] == "de"


def test_admin_switching_user_does_not_alert(client, send_user_email):
	create_user("curator", rank=UserRank.CURATOR)
	login(client, "rubenwardy", "tuckfrump")
	send_user_email.reset_mock()

	g.pop("_login_user", None)
	rv = client.post("/admin/switchuser/", data=dict(username="curator"))
	assert rv.status_code == 302

	send_user_email.delay.assert_not_called()


def test_password_reset_link_does_not_alert(client, send_user_email):
	user = create_user("curator", rank=UserRank.CURATOR)
	ver = UserEmailVerification()
	ver.user = user
	ver.token_hash = hash_token("reset-token")
	ver.email = user.email
	ver.is_password_reset = True
	db.session.add(ver)
	db.session.commit()

	rv = client_request(client, "POST", "/user/verify/?token=reset-token")
	assert rv.headers["Location"].endswith("/user/set-password/")

	send_user_email.delay.assert_not_called()


def test_alert_is_delivered(client, eager_tasks, mailpit, geoip):
	create_user("curator", rank=UserRank.CURATOR)

	sign_in(client, "curator")

	message = mailpit.wait_for("curator@example.com")
	assert message["Subject"] == "New sign in from Linux"
	assert "Firefox on Linux" in mailpit.get_text(message)
	html = mailpit.get_html(message)
	assert "London, United Kingdom" in html
	assert "/user/change-password/" in html
