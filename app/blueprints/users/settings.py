# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

from flask import redirect, abort, render_template, request, flash, url_for
from flask_babel import gettext, get_locale, lazy_gettext
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from kombu import uuid
from sqlalchemy import or_
from wtforms import StringField, SubmitField, BooleanField, SelectField
from wtforms.validators import Length, Optional, Email, URL, InputRequired

from app.models import User, AuditSeverity, db, UserRank, UserDeletionReason, PackageAlias, EmailSubscription, UserNotificationPreferences, \
	UserEmailVerification, Permission, NotificationType, UserBan, Thread, ThreadReply
from app.tasks.emails import send_verify_email
from app.tasks.usertasks import update_github_user_id
from app.utils.misc import nonempty_or_none, random_string, hash_token
from app.utils.models import add_audit_log
from app.domain.user_deletion import delete_user, schedule_user_deletion, send_deletion_scheduled_email, \
	get_pending_deletion_error, DELETION_PERIODS
from app.utils.ratelimit import hit_email_ratelimit
from app.utils.user import rank_required, end_user_sessions, logout_current_session, require_fresh_session, \
	fresh_login_required, get_safe_next_url
from app.utils.flask import has_blocked_domains
from . import bp
from .account import confirm_email_verification
from app.domain.email_bounces import get_email_bounce


def get_setting_tabs(user):
	ret = [
		{
			"id": "edit_profile",
			"title": gettext("Edit Profile"),
			"url": url_for("users.profile_edit", username=user.username)
		},
		{
			"id": "account",
			"title": gettext("Account and Security"),
			"url": url_for("users.account", username=user.username)
		},
		{
			"id": "notifications",
			"title": gettext("Email and Notifications"),
			"url": url_for("users.email_notifications", username=user.username)
		},
		{
			"id": "api_tokens",
			"title": gettext("API Tokens"),
			"url": url_for("api.list_tokens", username=user.username)
		},
	]

	if user.check_perm(current_user, Permission.CREATE_OAUTH_CLIENT):
		ret.append({
			"id": "oauth_clients",
			"title": gettext("OAuth2 Applications"),
			"url": url_for("oauth.list_clients", username=user.username)
		})

	if current_user.rank.at_least(UserRank.MODERATOR):
		ret.append({
			"id": "modtools",
			"title": gettext("Moderator Tools"),
			"url": url_for("users.modtools", username=user.username)
		})

	return ret


class UserProfileForm(FlaskForm):
	display_name = StringField(lazy_gettext("Display Name"), [Optional(), Length(1, 20)], filters=[lambda x: nonempty_or_none(x.strip())])
	website_url = StringField(lazy_gettext("Website URL"), [Optional(), URL()], filters = [lambda x: x or None])
	donate_url = StringField(lazy_gettext("Donation URL"), [Optional(), URL()], filters = [lambda x: x or None])
	submit = SubmitField(lazy_gettext("Save"))


def handle_profile_edit(form: UserProfileForm, user: User, username: str):
	severity = AuditSeverity.NORMAL if current_user == user else AuditSeverity.MODERATION
	add_audit_log(severity, current_user, "Edited {}'s profile".format(user.display_name),
				  url_for("users.profile", username=username))

	display_name = form.display_name.data or user.username
	if user.check_perm(current_user, Permission.CHANGE_DISPLAY_NAME) and \
			user.display_name != display_name:

		if User.query.filter(User.id != user.id,
				or_(User.username == display_name,
						User.display_name.ilike(display_name))).count() > 0:
			db.session.rollback()
			flash(gettext("A user already has that name"), "danger")
			return None


		alias_by_name = PackageAlias.query.filter(or_(
				PackageAlias.author == display_name)).first()
		if alias_by_name:
			db.session.rollback()
			flash(gettext("A user already has that name"), "danger")
			return

		user.display_name = display_name

		severity = AuditSeverity.USER if current_user == user else AuditSeverity.MODERATION
		add_audit_log(severity, current_user, "Changed display name of {} to {}"
					  .format(user.username, user.display_name),
					  url_for("users.profile", username=username))

	if user.check_perm(current_user, Permission.CHANGE_PROFILE_URLS):
		if has_blocked_domains(form.website_url.data, current_user.username, f"{user.username}'s website_url") or \
				has_blocked_domains(form.donate_url.data, current_user.username, f"{user.username}'s donate_url"):
			db.session.rollback()
			flash(gettext("Linking to blocked sites is not allowed"), "danger")
			return

		user.website_url = form.website_url.data
		user.donate_url = form.donate_url.data

	db.session.commit()

	return redirect(url_for("users.profile", username=username))


@bp.route("/users/<username>/settings/profile/", methods=["GET", "POST"])
@login_required
def profile_edit(username):
	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.can_see_edit_profile(current_user):
		abort(403)

	form = UserProfileForm(obj=user)
	if form.validate_on_submit():
		ret = handle_profile_edit(form, user, username)
		if ret:
			return ret

	# Process GET or invalid POST
	return render_template("users/profile_edit.html", user=user, form=form, tabs=get_setting_tabs(user), current_tab="edit_profile")


def make_settings_form():
	attrs = {
		"email": StringField(lazy_gettext("Email"), [Optional(), Email()]),
		"submit": SubmitField(lazy_gettext("Save"))
	}

	for notificationType in NotificationType:
		key = "pref_" + notificationType.to_name()
		attrs[key] = BooleanField("")
		attrs[key + "_digest"] = BooleanField("")

	return type("SettingsForm", (FlaskForm,), attrs)

SettingsForm = make_settings_form()


def handle_email_notifications(user, prefs: UserNotificationPreferences, is_new, form):
	for notificationType in NotificationType:
		field_email = getattr(form, "pref_" + notificationType.to_name()).data
		field_digest = getattr(form, "pref_" + notificationType.to_name() + "_digest").data or field_email
		prefs.set_can_email(notificationType, field_email)
		prefs.set_can_digest(notificationType, field_digest)

	if is_new:
		db.session.add(prefs)

	if user.check_perm(current_user, Permission.CHANGE_EMAIL):
		newEmail = (form.email.data or "").strip()
		if newEmail and user.has_email(newEmail):
			# Only the casing has changed, so there's no need to verify the address again
			if newEmail != user.email:
				severity = AuditSeverity.NORMAL if current_user == user else AuditSeverity.MODERATION
				add_audit_log(severity, current_user, f"Changed the casing of the email of {user.display_name}",
						url_for("users.profile", username=user.username))
				user.email = newEmail
		elif newEmail:
			ret = require_fresh_session(url_for("users.email_notifications", username=user.username))
			if ret:
				db.session.rollback()
				return ret

			if EmailSubscription.query_by_email(newEmail).filter_by(blacklisted=True).count() > 0:
				db.session.rollback()
				flash(gettext("That email address has been unsubscribed/blacklisted, and cannot be used"), "danger")
				return

			if not hit_email_ratelimit(newEmail):
				db.session.rollback()
				flash(gettext("Too many emails have been sent recently, please wait before trying again"), "danger")
				return

			token = random_string(32)

			severity = AuditSeverity.NORMAL if current_user == user else AuditSeverity.MODERATION

			msg = "Changed email of {}".format(user.display_name)
			add_audit_log(severity, current_user, msg, url_for("users.profile", username=user.username))

			ver = UserEmailVerification()
			ver.user = user
			ver.token_hash = hash_token(token)
			ver.email = newEmail
			db.session.add(ver)
			db.session.commit()

			send_verify_email.delay(newEmail, token, get_locale().language)
			return redirect(url_for("users.email_sent"))

	db.session.commit()
	return redirect(url_for("users.email_notifications", username=user.username))


@bp.route("/user/settings/email/")
@bp.route("/users/<username>/settings/email/", methods=["GET", "POST"])
@login_required
def email_notifications(username=None):
	if username is None:
		return redirect(url_for("users.email_notifications", username=current_user.username))

	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.check_perm(current_user, Permission.CHANGE_EMAIL):
		abort(403)

	is_new = False
	prefs = user.notification_preferences
	if prefs is None:
		is_new = True
		prefs = UserNotificationPreferences(user)

	data = {}
	types = []
	for notificationType in NotificationType:
		types.append(notificationType)
		data["pref_" + notificationType.to_name()] = prefs.get_can_email(notificationType)
		data["pref_" + notificationType.to_name() + "_digest"] = prefs.get_can_digest(notificationType)

	data["email"] = user.email

	form = SettingsForm(data=data)
	if form.validate_on_submit():
		ret = handle_email_notifications(user, prefs, is_new, form)
		if ret:
			return ret

	return render_template("users/settings_email.html",
			form=form, user=user, types=types, is_new=is_new, email_bounce=get_email_bounce(user.email),
			tabs=get_setting_tabs(user), current_tab="notifications")


@bp.route("/user/email-bounced/")
@login_required
def email_bounced():
	"""
	Shown after logging in when email to the user's address bounces, asking them to confirm or change it
	"""
	next_url = get_safe_next_url(request.args.get("next"))

	email_bounce = get_email_bounce(current_user.email)
	if email_bounce is None:
		return redirect(next_url or url_for("homepage.home"))

	return render_template("users/email_bounced.html", email_bounce=email_bounce, next_url=next_url)


@bp.route("/users/<username>/settings/email/verify/", methods=["POST"])
@login_required
def email_reverify(username):
	"""
	Sends a verification email to the user's current address, such as to show that it works after it bounced.

	With `next` in the form, such as from the page shown after logging in, it goes on to that page afterwards.
	"""
	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.check_perm(current_user, Permission.CHANGE_EMAIL):
		abort(403)

	next_url = get_safe_next_url(request.form.get("next"))
	settings_url = url_for("users.email_notifications", username=user.username)

	if not user.email:
		flash(gettext("You don't have an email address"), "danger")
		return redirect(settings_url)

	if EmailSubscription.query_by_email(user.email).filter_by(blacklisted=True).count() > 0:
		flash(gettext("That email address has been unsubscribed/blacklisted, and cannot be used"), "danger")
		return redirect(settings_url)

	if not hit_email_ratelimit(user.email):
		flash(gettext("Too many emails have been sent recently, please wait before trying again"), "danger")
		return redirect(next_url or settings_url)

	token = random_string(32)

	ver = UserEmailVerification()
	ver.user = user
	ver.token_hash = hash_token(token)
	ver.email = user.email
	db.session.add(ver)
	db.session.commit()

	send_verify_email.delay(user.email, token, get_locale().language)

	if next_url:
		flash(gettext("We've sent a verification email to %(email)s. Click the link in it to confirm your address.",
				email=user.email), "success")
		return redirect(next_url)

	return redirect(url_for("users.email_sent"))


@bp.route("/users/<username>/settings/account/")
@login_required
def account(username):
	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.can_see_edit_profile(current_user):
		abort(403)

	return render_template("users/account.html", user=user, tabs=get_setting_tabs(user), current_tab="account")


@bp.route("/users/<username>/settings/account/disconnect-github/", methods=["POST"])
@fresh_login_required
def disconnect_github(username: str):
	user: User = User.query.filter_by(username=username).one_or_404()

	if not user.can_see_edit_profile(current_user):
		abort(403)

	if user.password and user.email:
		severity = AuditSeverity.USER if current_user == user else AuditSeverity.MODERATION
		add_audit_log(severity, current_user, "Removed GitHub account {} from {}".format(user.github_username, user.username),
				url_for("users.profile", username=user.username))

		user.github_user_id = None
		user.github_username = None
		db.session.commit()

		flash(gettext("Removed GitHub account"), "success")
	else:
		flash(gettext("You need to add an email address and password before you can remove your GitHub account"), "danger")

	return redirect(url_for("users.account", username=username))


class DeleteAccountForm(FlaskForm):
	username = StringField(lazy_gettext("Username"), [InputRequired(), Length(1, 100)])
	submit = SubmitField(lazy_gettext("Delete my account"))


@bp.route("/user/delete/", methods=["GET"])
@bp.route("/users/<username>/delete/", methods=["GET", "POST"])
@login_required
def delete(username=None):
	if username is None:
		return redirect(url_for("users.delete", username=current_user.username))

	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	is_admin = current_user.rank.at_least(UserRank.ADMIN)
	if user != current_user and not is_admin:
		abort(403)

	if user.rank.at_least(UserRank.MODERATOR):
		flash(gettext("Users with moderator rank or above cannot be deleted"), "danger")
		return redirect(url_for("users.account", username=username))

	ret = require_fresh_session(url_for("users.delete", username=username))
	if ret:
		return ret

	if user == current_user:
		return delete_own_account(user)

	if request.method == "GET":
		return render_template("users/delete.html", user=user, can_delete=user.can_delete())

	if "delete" in request.form and (user.can_delete() or current_user.rank.at_least(UserRank.ADMIN)):
		msg = "Deleted user {}".format(user.username)
		flash(msg, "success")
		add_audit_log(AuditSeverity.MODERATION, current_user, msg, None)
		delete_user(user)
	elif "deactivate" in request.form:
		for reply in user.replies.all():
			db.session.delete(reply)
		for thread in user.threads.all():
			db.session.delete(thread)
		for token in user.tokens.all():
			db.session.delete(token)
		user.profile_pic = None
		user.email = None
		end_user_sessions(user)

		if user.rank != UserRank.BANNED:
			user.rank = UserRank.NOT_JOINED

		msg = "Deactivated user {}".format(user.username)
		flash(msg, "success")
		add_audit_log(AuditSeverity.MODERATION, current_user, msg, None)
	else:
		raise AssertionError("Unreachable")

	db.session.commit()

	return redirect(url_for("homepage.home"))


def delete_own_account(user: User):
	period_days = DELETION_PERIODS[UserDeletionReason.REQUESTED].days
	can_delete = user.can_delete()

	form = DeleteAccountForm(request.form)
	if can_delete and form.validate_on_submit():
		if (form.username.data or "").strip().lower() != user.username.lower():
			form.username.errors = [*form.username.errors, gettext("Enter your username to confirm")]
		else:
			schedule_user_deletion(user, UserDeletionReason.REQUESTED)
			delete_at = user.pending_deletion.delete_at
			db.session.commit()
			send_deletion_scheduled_email(user)
			logout_current_session()

			flash(gettext("Your account will be deleted on %(date)s. Sign in before then to cancel the deletion.",
					date=delete_at.strftime("%Y-%m-%d %H:%M UTC")), "success")
			return redirect(url_for("homepage.home"))

	# Report threads and the user's comments in them are kept, see delete_user
	thread_count = user.threads.filter(~Thread.report.any()).count()
	reply_count = user.replies.filter(~ThreadReply.thread.has(Thread.report.any())).count()

	return render_template("users/delete_own.html", user=user, form=form, can_delete=can_delete,
			period_days=period_days, thread_count=thread_count, reply_count=reply_count)


class ModToolsForm(FlaskForm):
	username = StringField(lazy_gettext("Username"), [Optional(), Length(1, 50)])
	display_name = StringField(lazy_gettext("Display name"), [Optional(), Length(2, 100)])
	forums_username = StringField(lazy_gettext("Forums Username"), [Optional(), Length(2, 50)])
	github_username = StringField(lazy_gettext("GitHub Username"), [Optional(), Length(2, 50)])
	rank = SelectField(lazy_gettext("Rank"), [Optional()], choices=UserRank.choices(), coerce=UserRank.coerce,
			default=UserRank.NEW_MEMBER)
	submit = SubmitField(lazy_gettext("Save"))


@bp.route("/users/<username>/modtools/", methods=["GET", "POST"])
@rank_required(UserRank.MODERATOR)
def modtools(username):
	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.check_perm(current_user, Permission.CHANGE_EMAIL):
		abort(403)

	form = ModToolsForm(obj=user)
	if form.validate_on_submit():
		if user.check_perm(current_user, Permission.CHANGE_RANK) and form.rank.data != user.rank:
			ret = require_fresh_session(url_for("users.modtools", username=username))
			if ret:
				return ret

		severity = AuditSeverity.NORMAL if current_user == user else AuditSeverity.MODERATION
		add_audit_log(severity, current_user, "Edited {}'s account".format(user.display_name),
					  url_for("users.profile", username=username))

		redirect_target = url_for("users.modtools", username=username)

		# Copy form fields to user_profile fields
		if user.check_perm(current_user, Permission.CHANGE_USERNAMES):
			if user.username != form.username.data:
				for package in user.packages:
					alias = PackageAlias(user.username, package.name)
					package.aliases.append(alias)
					db.session.add(alias)

				user.username = form.username.data

			user.display_name = form.display_name.data
			user.forums_username = nonempty_or_none(form.forums_username.data)
			github_username = nonempty_or_none(form.github_username.data)
			if github_username is None:
				user.github_username = None
				user.github_user_id = None
			else:
				task_id = uuid()
				update_github_user_id.apply_async((user.id, github_username), task_id=task_id)
				redirect_target = url_for("tasks.check", id=task_id, r=redirect_target)

		if user.check_perm(current_user, Permission.CHANGE_RANK):
			new_rank = form.rank.data
			# These ranks would stop a pending deletion
			blocks_deletion = new_rank != user.rank and \
				(new_rank == UserRank.BANNED or new_rank.at_least(UserRank.MODERATOR))
			pending_error = get_pending_deletion_error(user) if blocks_deletion else None
			if pending_error:
				flash(pending_error, "danger")
			elif current_user.rank.at_least(new_rank):
				if new_rank != user.rank:
					user.rank = form.rank.data
					if user.rank == UserRank.BANNED:
						end_user_sessions(user)
					msg = "Set rank of {} to {}".format(user.display_name, user.rank.title)
					add_audit_log(AuditSeverity.MODERATION, current_user, msg,
								  url_for("users.profile", username=username))
			else:
				flash(gettext("Can't promote a user to a rank higher than yourself!"), "danger")

		db.session.commit()

		return redirect(redirect_target)

	return render_template("users/modtools.html", user=user, form=form, tabs=get_setting_tabs(user), current_tab="modtools")


@bp.route("/users/<username>/modtools/set-email/", methods=["POST"])
@rank_required(UserRank.MODERATOR)
@fresh_login_required
def modtools_set_email(username):
	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.check_perm(current_user, Permission.CHANGE_EMAIL):
		abort(403)

	email = request.form["email"].strip()
	if User.query.filter(User.email == email, User.id != user.id).count() > 0:
		flash("Another user is already using that email", "danger")
		return redirect(url_for("users.modtools", username=username))

	user.email = email
	user.is_active = False
	end_user_sessions(user)

	token = random_string(32)
	add_audit_log(AuditSeverity.MODERATION, current_user, f"Set email and sent a password reset on {user.username}",
				  url_for("users.profile", username=user.username), None)

	ver = UserEmailVerification()
	ver.user = user
	ver.token_hash = hash_token(token)
	ver.email = user.email
	ver.is_password_reset = True
	db.session.add(ver)
	db.session.commit()

	send_verify_email.delay(user.email, token, user.locale or "en")

	flash(f"Set email and sent a password reset on {user.username}", "success")
	return redirect(url_for("users.modtools", username=username))


@bp.route("/users/<username>/modtools/unblock-password/", methods=["POST"])
@rank_required(UserRank.MODERATOR)
@fresh_login_required
def modtools_unblock_password(username):
	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.check_perm(current_user, Permission.CHANGE_EMAIL):
		abort(403)

	if not user.is_password_login_blocked:
		flash(f"{user.username} doesn't have a forced password reset", "danger")
		return redirect(url_for("users.modtools", username=username))

	user.password = user.old_password
	add_audit_log(AuditSeverity.MODERATION, current_user, f"Unblocked password login on {user.username}",
			url_for("users.profile", username=user.username), None)
	db.session.commit()

	flash(f"Unblocked password login on {user.username}", "success")
	return redirect(url_for("users.modtools", username=username))


@bp.route("/users/<username>/modtools/verify-email/<int:ver_id>/", methods=["POST"])
@rank_required(UserRank.MODERATOR)
@fresh_login_required
def modtools_verify_email(username, ver_id):
	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.check_perm(current_user, Permission.CHANGE_EMAIL):
		abort(403)

	ver = UserEmailVerification.query.get(ver_id)
	if ver is None or ver.user != user or ver.is_expired:
		abort(404)

	if confirm_email_verification(ver, proves_delivery=False):
		add_audit_log(AuditSeverity.MODERATION, current_user, f"Confirmed email for {user.username}",
				url_for("users.profile", username=user.username), None)
		db.session.commit()

	return redirect(url_for("users.modtools", username=username))


@bp.route("/users/<username>/modtools/ban/", methods=["POST"])
@rank_required(UserRank.MODERATOR)
def modtools_ban(username):
	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.check_perm(current_user, Permission.CHANGE_RANK):
		abort(403)

	pending_error = get_pending_deletion_error(user)
	if pending_error:
		flash(pending_error, "danger")
		return redirect(url_for("users.modtools", username=username))

	message = request.form["message"]
	expires_at = request.form.get("expires_at")

	user.ban = UserBan()
	user.ban.banned_by = current_user
	user.ban.message = message

	if expires_at and expires_at != "":
		user.ban.expires_at = expires_at
	else:
		user.rank = UserRank.BANNED

	end_user_sessions(user)

	add_audit_log(AuditSeverity.MODERATION, current_user, f"Banned {user.username}, expires {user.ban.expires_at or '-'}, message: {message}",
				  url_for("users.profile", username=user.username), None)
	db.session.commit()

	flash(f"Banned {user.username}", "success")
	return redirect(url_for("users.modtools", username=username))


@bp.route("/users/<username>/modtools/unban/", methods=["POST"])
@rank_required(UserRank.MODERATOR)
def modtools_unban(username):
	user = User.query.filter_by(username=username).first()
	if not user:
		abort(404)

	if not user.check_perm(current_user, Permission.CHANGE_RANK):
		abort(403)

	if user.ban:
		db.session.delete(user.ban)

	if user.rank == UserRank.BANNED:
		user.rank = UserRank.MEMBER

	add_audit_log(AuditSeverity.MODERATION, current_user, f"Unbanned {user.username}",
				  url_for("users.profile", username=user.username), None)
	db.session.commit()

	flash(f"Unbanned {user.username}", "success")
	return redirect(url_for("users.modtools", username=username))
