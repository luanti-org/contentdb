# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>


from flask import redirect, abort, render_template, flash, request, url_for
from werkzeug import Response
from flask_babel import gettext, get_locale, lazy_gettext
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from sqlalchemy import or_
from wtforms import StringField, SubmitField, BooleanField, PasswordField, validators
from wtforms.validators import InputRequired, Length, Regexp, Optional, Email, EqualTo

from app.tasks.emails import send_verify_email, send_anon_email, send_unsubscribe_verify, send_user_email
from app.utils.misc import random_string, nonempty_or_none, hash_token
from app.utils.tokens import load_unsubscribe_token
from app.utils.models import add_audit_log
from app.utils.ratelimit import RateLimit, get_client_ip_key, hit_email_ratelimit, can_send_email
from app.utils.user import make_flask_login_password, is_safe_url, check_password_hash, post_login, \
	login_user_with_session, logout_current_session, end_user_sessions, mark_session_fresh, is_session_fresh, \
	require_fresh_session, get_safe_next_url
from . import bp
from app.models import User, AuditSeverity, db, EmailSubscription, UserEmailVerification
from app.domain.users import create_user
from app.domain.email_bounces import clear_bounce, get_email_bounce


class LoginForm(FlaskForm):
	username = StringField(lazy_gettext("Username or email"), [InputRequired()])
	password = PasswordField(lazy_gettext("Password"), [InputRequired(), Length(6, 100)])
	remember_me = BooleanField(lazy_gettext("Remember me"), default=True)
	submit = SubmitField(lazy_gettext("Sign in"))


def handle_login(form):
	def show_safe_err(err):
		if "@" in username:
			flash(gettext("Incorrect email or password"), "danger")
		else:
			flash(err, "danger")

	username = form.username.data.strip()

	ip = get_client_ip_key()

	# Every attempt on an account from this IP is counted, and recorded before the password is checked, so that
	# requests made at the same time can't all get past the limit. There's deliberately no limit on an account
	# alone, as that would let anyone lock someone out of their account.
	attempt_limit = RateLimit(f"login/ip:{ip}/user:{username.lower()}", ["10 per 15 minutes", "20 per hour"])

	# Only failed attempts are counted per IP, so that many people signing in from one shared IP aren't limited
	failed_limit = RateLimit(f"login-failed/ip:{ip}", ["30 per hour", "100 per day"])

	if not failed_limit.test() or not attempt_limit.hit():
		flash(gettext("Too many failed sign in attempts, please wait before trying again"), "danger")
		return

	def fail(err):
		# Already checked above, so this only needs to record
		failed_limit.record()
		return show_safe_err(err)

	user = User.query.filter(or_(User.username == username, User.email == username)).first()
	if user is None:
		return fail(gettext(u"User %(username)s does not exist", username=username))

	if user.is_password_login_blocked:
		if not check_password_hash(user.old_password, form.password.data):
			return fail(gettext(u"Incorrect password. Did you set one?"))

		if not user.email:
			return redirect(url_for("flatpage", path="help/password_reset"))

		# The correct password was given, so it's safe to say that an email wasn't sent
		if not hit_email_ratelimit(user.email):
			flash(gettext("Too many emails have been sent recently, please wait before trying again"), "danger")
			return redirect(url_for("flatpage", path="help/password_reset"))

		send_password_reset_email(user, user.email)
		return redirect(url_for("users.email_sent"))

	if not check_password_hash(user.password, form.password.data):
		return fail(gettext(u"Incorrect password. Did you set one?"))

	if not user.is_active:
		flash(gettext("You need to confirm the registration email"), "danger")
		return

	add_audit_log(AuditSeverity.USER, user, "Logged in using password",
				  url_for("users.profile", username=user.username))
	db.session.commit()

	if not login_user_with_session(user, remember=form.remember_me.data):
		flash(gettext("Login failed"), "danger")
		return

	return post_login(user, request.args.get("next"))


@bp.route("/user/login/", methods=["GET", "POST"])
def login():
	next = request.args.get("next")
	if next and not is_safe_url(next):
		abort(400)

	if current_user.is_authenticated:
		return redirect(next or url_for("homepage.home"))

	form = LoginForm(request.form)
	if form.validate_on_submit():
		ret = handle_login(form)
		if ret:
			return ret

	if request.method == "GET":
		form.remember_me.data = True

	return render_template("users/login.html", form=form, next=next)


class ReauthenticateForm(FlaskForm):
	password = PasswordField(lazy_gettext("Password"), [InputRequired(), Length(6, 100)])
	submit = SubmitField(lazy_gettext("Confirm"))


@bp.route("/user/reauthenticate/", methods=["GET", "POST"])
@login_required
def reauthenticate():
	next = request.args.get("next")
	if not next or not is_safe_url(next):
		next = url_for("homepage.home")

	if is_session_fresh():
		return redirect(next)

	form = ReauthenticateForm(request.form)
	if current_user.password and form.validate_on_submit():
		attempt_limit = RateLimit(f"reauth/user:{current_user.id}", ["10 per 15 minutes", "20 per hour"])
		failed_limit = RateLimit(f"login-failed/ip:{get_client_ip_key()}", ["30 per hour", "100 per day"])
		if not failed_limit.test() or not attempt_limit.hit():
			flash(gettext("Too many failed attempts, please wait before trying again"), "danger")
		elif check_password_hash(current_user.password, form.password.data):
			mark_session_fresh()
			add_audit_log(AuditSeverity.USER, current_user, "Re-authenticated using password",
					url_for("users.profile", username=current_user.username))
			db.session.commit()
			return redirect(next)
		else:
			failed_limit.record()
			flash(gettext("Incorrect password"), "danger")

	return render_template("users/reauthenticate.html", form=form, next=next)


@bp.route("/user/logout/", methods=["GET", "POST"])
def logout():
	logout_current_session()
	return redirect(url_for("homepage.home"))


class RegisterForm(FlaskForm):
	display_name = StringField(lazy_gettext("Display Name"), [Optional(), Length(1, 20)], filters=[nonempty_or_none])
	username = StringField(lazy_gettext("Username"), [InputRequired(),
			Regexp("^[a-zA-Z0-9._-]+$", message=lazy_gettext(
				"Only alphabetic letters (A-Za-z), numbers (0-9), underscores (_), minuses (-), and periods (.) allowed"))])
	email    = StringField(lazy_gettext("Email"), [InputRequired(), Email()])
	password = PasswordField(lazy_gettext("Password"), [InputRequired(), Length(12, 100)])
	use_gravatar = BooleanField(lazy_gettext("Use Gravatar for my profile picture"), default=True)
	question  = StringField(lazy_gettext("What is the result of the above calculation?"), [InputRequired()])
	first_name = StringField("First name", [])
	submit   = SubmitField(lazy_gettext("Register"))


def handle_register(form):
	if form.question.data.strip().lower() != "19":
		flash(gettext("Incorrect captcha answer"), "danger")
		return

	# Only checked here, as the registration may still be rejected. It's recorded when an email is sent.
	if not can_send_email(form.email.data):
		flash(gettext("Too many emails have been sent recently, please wait before trying again"), "danger")
		return

	user = create_user(form.username.data, form.display_name.data, form.email.data)
	if isinstance(user, Response):
		return user
	elif user is None:
		return
	elif form.first_name.data:
		abort(500)

	user.password = make_flask_login_password(form.password.data)
	user.use_gravatar = bool(form.use_gravatar.data)

	add_audit_log(AuditSeverity.USER, user, "Registered with email, display name=" + user.display_name,
				  url_for("users.profile", username=user.username))

	token = random_string(32)

	ver = UserEmailVerification()
	ver.user = user
	ver.token_hash = hash_token(token)
	ver.email = form.email.data
	db.session.add(ver)
	db.session.commit()

	hit_email_ratelimit(form.email.data)
	send_verify_email.delay(form.email.data, token, get_locale().language)

	return redirect(url_for("users.email_sent"))


@bp.route("/user/register/", methods=["GET", "POST"])
def register():
	form = RegisterForm()
	if form.validate_on_submit():
		ret = handle_register(form)
		if ret:
			return ret

	return render_template("users/register.html", form=form)


class ForgotPasswordForm(FlaskForm):
	email = StringField(lazy_gettext("Email"), [InputRequired(), Email()])
	submit = SubmitField(lazy_gettext("Reset Password"))


def send_password_reset_email(user: User, email: str):
	token = random_string(32)

	add_audit_log(AuditSeverity.USER, user, "(Anonymous) requested a password reset",
				  url_for("users.profile", username=user.username), None)

	ver = UserEmailVerification()
	ver.user = user
	ver.token_hash = hash_token(token)
	ver.email = email
	ver.is_password_reset = True
	db.session.add(ver)
	db.session.commit()

	send_verify_email.delay(email, token, get_locale().language)


@bp.route("/user/forgot-password/", methods=["GET", "POST"])
def forgot_password():
	form = ForgotPasswordForm(request.form)
	if form.validate_on_submit():
		email = form.email.data
		assert email is not None
		if not hit_email_ratelimit(email):
			flash(gettext("Too many emails have been sent recently, please wait before trying again"), "danger")
			return render_template("users/forgot_password.html", form=form)

		user = User.query.filter_by(email=email).first()
		if user:
			# Use the casing the user has set, rather than what was typed
			send_password_reset_email(user, user.email)
		else:
			html = render_template("emails/unable_to_find_account.html")
			send_anon_email.delay(email, get_locale().language, gettext("Unable to find account"),
					html, html)

		return redirect(url_for("users.email_sent"))

	return render_template("users/forgot_password.html", form=form)


class SetPasswordForm(FlaskForm):
	password = PasswordField(lazy_gettext("New password"), [InputRequired(), Length(12, 100)])
	password2 = PasswordField(lazy_gettext("Verify password"), [InputRequired(), Length(12, 100),
			EqualTo('password', message=lazy_gettext('Passwords must match'))])
	submit = SubmitField(lazy_gettext("Save"))


class SetPasswordWithEmailForm(SetPasswordForm):
	email = StringField(lazy_gettext("Email"), [InputRequired(), Email()])


class ChangePasswordForm(FlaskForm):
	old_password = PasswordField(lazy_gettext("Old password"), [InputRequired(), Length(6, 100)])
	password = PasswordField(lazy_gettext("New password"), [InputRequired(), Length(12, 100)])
	password2 = PasswordField(lazy_gettext("Verify password"), [InputRequired(), Length(12, 100),
			validators.EqualTo('password', message=lazy_gettext('Passwords must match'))])
	submit = SubmitField(lazy_gettext("Save"))


def handle_set_password(form, done_url: str | None = None):
	one = form.password.data
	two = form.password2.data
	if one != two:
		flash(gettext("Passwords do not match"), "danger")
		return

	if check_password_hash(current_user.old_password, one):
		flash(gettext("You cannot reuse your previous password"), "danger")
		return

	add_audit_log(AuditSeverity.USER, current_user, "Changed their password", url_for("users.profile", username=current_user.username))

	current_user.password = make_flask_login_password(form.password.data)
	end_user_sessions(current_user, keep_current=True)

	if hasattr(form, "email"):
		new_email = nonempty_or_none(form.email.data)
		if new_email:
			if EmailSubscription.query_by_email(new_email).filter_by(blacklisted=True).count() > 0:
				db.session.rollback()
				flash(gettext(u"That email address has been unsubscribed/blacklisted, and cannot be used"), "danger")
				return

			if not hit_email_ratelimit(new_email):
				db.session.rollback()
				flash(gettext("Too many emails have been sent recently, please wait before trying again"), "danger")
				return

			user_by_email = User.query.filter_by(email=new_email).first()
			if user_by_email:
				send_anon_email.delay(form.email.data, get_locale().language, gettext("Email already in use"),
					gettext(u"We were unable to create the account as the email is already in use by %(display_name)s. Try a different email address.",
							display_name=user_by_email.display_name))
			else:
				token = random_string(32)

				ver = UserEmailVerification()
				ver.user = current_user
				ver.token_hash = hash_token(token)
				ver.email = new_email
				db.session.add(ver)
				db.session.commit()

				send_verify_email.delay(form.email.data, token, get_locale().language)

			db.session.commit()
			flash(gettext("Your password has been changed successfully."), "success")
			return redirect(url_for("users.email_sent"))

	db.session.commit()
	flash(gettext("Your password has been changed successfully."), "success")
	return redirect(done_url or url_for("homepage.home"))


@bp.route("/user/change-password/", methods=["GET", "POST"])
@login_required
def change_password():
	form = ChangePasswordForm(request.form)

	if form.validate_on_submit():
		if check_password_hash(current_user.password, form.old_password.data):
			ret = handle_set_password(form)
			if ret:
				return ret
		else:
			flash(gettext("Old password is incorrect"), "danger")

	return render_template("users/change_set_password.html", form=form)


@bp.route("/user/set-password/", methods=["GET", "POST"])
@login_required
def set_password():
	if current_user.password and not current_user.is_password_reset_required:
		return redirect(url_for("users.change_password"))

	next_url = get_safe_next_url(request.args.get("next"))

	# Adding a password, or an email, adds a way to sign in
	ret = require_fresh_session(url_for("users.set_password", next=next_url))
	if ret:
		return ret

	form_class = SetPasswordWithEmailForm if current_user.email is None else SetPasswordForm
	form = form_class(request.form)

	if form.validate_on_submit():
		# Logging in asks users to set a password before asking about a bounced email
		done_url = next_url
		if get_email_bounce(current_user.email):
			done_url = url_for("users.email_bounced", next=next_url)

		ret = handle_set_password(form, done_url)
		if ret:
			return ret

	return render_template("users/change_set_password.html", form=form)


def confirm_email_verification(ver: UserEmailVerification, proves_delivery: bool = True) -> bool:
	"""
	Applies a verification. `proves_delivery` is False when staff verify on the user's behalf, as then nobody has
	shown that email to the address can be delivered.
	"""
	user = ver.user
	if ver.email and not user.has_email(ver.email):
		if User.query.filter(User.email == ver.email, User.id != user.id).count() > 0:
			flash(gettext("Another user is already using that email"), "danger")
			return False

		flash(gettext("Confirmed email change"), "success")

		if user.email:
			send_user_email.delay(user.email,
					user.locale or "en",
					gettext("Email address changed"),
					gettext("Your email address has changed. If you didn't request this, please contact an administrator."))

	user.is_active = True
	user.email = ver.email

	# Following the link shows that email to the address can be delivered
	if proves_delivery and ver.email and clear_bounce(ver.email):
		flash(gettext("Your email address has been confirmed, so emails will be sent to it again"), "success")

	db.session.delete(ver)
	db.session.commit()
	return True


class ConfirmEmailVerificationForm(FlaskForm):
	submit = SubmitField(lazy_gettext("Confirm"))


@bp.route("/user/verify/", methods=["GET", "POST"])
def verify_email():
	token = request.args.get("token")
	ver = UserEmailVerification.query.filter_by(token_hash=hash_token(token)).first() if token else None
	if ver is None:
		flash(gettext("Unknown verification token!"), "danger")
		return redirect(url_for("homepage.home"))

	if ver.is_expired:
		flash(gettext("Token has expired"), "danger")
		db.session.delete(ver)
		db.session.commit()
		return redirect(url_for("homepage.home"))

	user = ver.user

	form = ConfirmEmailVerificationForm()
	if not form.validate_on_submit():
		return render_template("users/verify_email.html", form=form, user=user, ver=ver, noindex=True)

	add_audit_log(AuditSeverity.USER, user, "Confirmed their email",
				  url_for("users.profile", username=user.username))

	was_activating = not user.is_active

	if not confirm_email_verification(ver):
		db.session.rollback()
		return redirect(url_for("homepage.home"))

	if ver.is_password_reset:
		end_user_sessions(user)
		user.password = None
		# The user has just shown they have the email, so emailing them about it isn't useful
		login_user_with_session(user, alert=False)

		return redirect(url_for("users.set_password"))

	if current_user.is_authenticated:
		return redirect(url_for("users.profile", username=current_user.username))
	elif was_activating:
		flash(gettext("You may now log in"), "success")
		return redirect(url_for("users.login"))
	else:
		return redirect(url_for("homepage.home"))


class UnsubscribeForm(FlaskForm):
	email = StringField(lazy_gettext("Email"), [InputRequired(), Email()])
	submit = SubmitField(lazy_gettext("Send"))


def unsubscribe_verify():
	form = UnsubscribeForm(request.form)
	if form.validate_on_submit():
		email = form.email.data
		assert email is not None
		if not hit_email_ratelimit(email):
			flash(gettext("Too many emails have been sent recently, please wait before trying again"), "danger")
			return render_template("users/unsubscribe.html", form=form)

		sub = EmailSubscription.query_by_email(email).first()
		if not sub:
			sub = EmailSubscription(email)
			db.session.add(sub)
			db.session.commit()

		send_unsubscribe_verify.delay(form.email.data, get_locale().language)

		return redirect(url_for("users.email_sent"))

	return render_template("users/unsubscribe.html", form=form)


def unsubscribe_manage(sub: EmailSubscription):
	user = sub.find_user()

	if request.method == "POST":
		if user:
			user.email = None
			add_audit_log(AuditSeverity.USER, user, "(Anonymous) blacklisted their email using an unsubscribe link",
					url_for("users.profile", username=user.username))

		sub.blacklisted = True
		db.session.commit()

		flash(gettext("That email is now blacklisted. Please contact an admin if you wish to undo this."), "success")
		return redirect(url_for("homepage.home"))

	return render_template("users/unsubscribe.html", user=user)


@bp.route("/unsubscribe/", methods=["GET", "POST"])
def unsubscribe():
	token = request.args.get("token")
	if token:
		sub_id = load_unsubscribe_token(token)
		sub = EmailSubscription.query.get(sub_id) if sub_id is not None else None
		if sub:
			return unsubscribe_manage(sub)

		if request.method == "GET":
			flash(gettext("This unsubscribe link is invalid or has expired. Enter your email address to get a new one."), "danger")

	return unsubscribe_verify()


@bp.route("/email_sent/")
def email_sent():
	return render_template("users/email_sent.html")
