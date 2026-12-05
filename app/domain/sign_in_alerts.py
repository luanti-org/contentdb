# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

"""
Emails users whose accounts are worth taking over when they sign in, so they notice if it wasn't them.
"""

from flask import render_template
from flask_babel import force_locale, gettext

from app.models import User, UserRank, UserSession, PackageState
from app.utils.flask import abs_url_for
from app.utils.sessions import describe_platform, describe_location, describe_os


def should_alert_sign_in(user: User) -> bool:
	"""
	Whether signing in should email the user: they have an email, and are Curator or above or maintain an approved
	package.
	"""
	if not user.email:
		return False

	return user.rank.at_least(UserRank.CURATOR) or \
		user.maintained_packages.filter_by(state=PackageState.APPROVED).count() > 0


def send_sign_in_alert(user: User, user_session: UserSession):
	"""
	Emails the user about a new sign in, with the device and approximate location shown on the sessions table.
	Must be called in a request, as the links are built from it.
	"""
	from app.tasks.emails import send_user_email

	locale = user.locale or "en"
	with force_locale(locale):
		os_name = describe_os(user_session.user_agent)
		if os_name:
			subject = gettext("New sign in from %(os)s", os=os_name)
		else:
			subject = gettext("New sign in to your ContentDB account")

		device = describe_platform(user_session.user_agent) or gettext("Unknown")
		location = describe_location(user_session.ip_address) or gettext("Unknown")
		time = user_session.created_at.strftime("%Y-%m-%d %H:%M UTC")
		change_password_url = abs_url_for("users.change_password")
		account_url = abs_url_for("users.account", username=user.username)

		text = "\n\n".join([
			gettext("Your ContentDB account %(username)s was just signed in to.", username=user.username),
			"\n".join([
				gettext("Device: %(device)s", device=device),
				gettext("Approximate location: %(location)s", location=location),
				gettext("Time: %(time)s", time=time),
			]),
			gettext("If this was you, you don't need to do anything."),
			gettext("If this wasn't you, log in and change your password now. This signs out all other sessions:") +
				"\n" + change_password_url,
			gettext("See where you're signed in: %(url)s", url=account_url),
		])

		html = render_template("emails/sign_in_alert.html", user=user, device=device, location=location, time=time,
				change_password_url=change_password_url, account_url=account_url)

	send_user_email.delay(user.email, locale, subject, text, html)
