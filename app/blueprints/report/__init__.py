# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

import posixpath
from urllib.parse import unquote, urlsplit

from flask import Blueprint, current_app, request, render_template, url_for, abort, flash
from flask_babel import gettext, lazy_gettext
from flask_login import current_user, login_required
from flask_wtf import FlaskForm
from werkzeug.utils import redirect
from wtforms import TextAreaField, SubmitField, URLField, StringField, SelectField, FileField
from wtforms.validators import InputRequired, Length, Optional, DataRequired

from app.domain.DomainError import DomainError
from app.uploads import upload_file
from app.models import User, UserRank, Report, db, AuditSeverity, ReportCategory, Thread, Permission, ReportAttachment
from app.tasks.webhooktasks import post_discord_webhook
from app.utils.flask import abs_url_samesite, abs_url_for
from app.utils.misc import is_no, normalize_line_endings, random_string
from app.utils.models import add_audit_log, add_replies

bp = Blueprint("report", __name__)


def _parse_local_path_parts(url: str) -> list[str] | None:
	url = url.strip()
	if not url or "\\" in url or any(ord(c) < 0x20 or ord(c) == 0x7f for c in url):
		return None

	# Keep semicolon text in the path because Flask treats it as part of the username.
	parsed = urlsplit(url)
	if parsed.scheme or parsed.netloc:
		base = urlsplit(current_app.config["BASE_URL"])
		if parsed.scheme not in ("http", "https") or parsed.netloc.lower() != base.netloc.lower():
			return None

	path = posixpath.normpath(unquote(parsed.path))
	if not path.startswith("/"):
		return None

	return [part for part in path.split("/") if part]


def is_own_account_url(url: str, user: User) -> bool:
	parts = _parse_local_path_parts(url)
	if not parts:
		return False

	if parts[0] == "users" and len(parts) >= 2:
		return parts[1].lower() == user.username.lower()

	if parts[0] == "user" and len(parts) >= 3 and parts[1] == "forum":
		return bool(user.forums_username) and parts[2].lower() == user.forums_username.lower()

	return False


def _hide_account_deletion_if_needed(form: ReportForm, check_url: str | None, user: User):
	if check_url and not is_own_account_url(check_url, user):
		form.category.choices = [
			choice for choice in ReportCategory.choices(with_none=True)
			if choice[0] != ReportCategory.ACCOUNT_DELETION
		]


class ReportForm(FlaskForm):
	category = SelectField(lazy_gettext("Category"), [DataRequired()], choices=ReportCategory.choices(with_none=True), coerce=ReportCategory.coerce)

	url = URLField(lazy_gettext("URL"), [Optional()])
	title = StringField(lazy_gettext("Subject / Title"), [InputRequired(), Length(10, 300)])
	message = TextAreaField(lazy_gettext("Message"), [Optional(), Length(0, 10000)], filters=[normalize_line_endings])
	file_upload = FileField(lazy_gettext("Image Upload"), [Optional()])
	submit = SubmitField(lazy_gettext("Report"))


@bp.route("/report/", methods=["GET", "POST"])
def report():
	is_anon = not current_user.is_authenticated or not is_no(request.args.get("anon"))

	url = request.args.get("url")
	if url:
		if url.startswith("/report/"):
			abort(404)

		url = abs_url_samesite(url)

	form = ReportForm() if current_user.is_authenticated else None
	allow_account_deletion = not url or (current_user.is_authenticated and is_own_account_url(url, current_user))
	if form and request.method == "GET":
		try:
			category = ReportCategory.coerce(request.args.get("category"))
			if category != ReportCategory.ACCOUNT_DELETION or allow_account_deletion:
				form.category.data = category
		except KeyError:
			pass
		form.url.data = url
		form.title.data = request.args.get("title", "")

	if form and form.validate_on_submit():
		if form.category.data == ReportCategory.ACCOUNT_DELETION and form.url.data and \
				not is_own_account_url(form.url.data, current_user):
			form.url.errors = [*form.url.errors, gettext("Account deletion reports can only be created for your own account.")]
		else:
			# Upload the attachment first, so that an invalid file doesn't leave a report behind
			attachment_path = None
			if form.file_upload.data:
				try:
					attachment_path, _ = upload_file(form.file_upload.data, "image", lazy_gettext("a PNG, JPEG, or WebP image file"))
				except DomainError as e:
					flash(e.message, "danger")
					_hide_account_deletion_if_needed(form, form.url.data, current_user)
					return render_template("report/report.html", form=form, url=url, is_anon=is_anon)

			report = Report()
			report.id = random_string(8)
			report.user = current_user if current_user.is_authenticated else None
			form.populate_obj(report)
			if report.category == ReportCategory.ACCOUNT_DELETION and not report.url:
				report.url = abs_url_for("users.profile", username=current_user.username)

			if current_user.is_authenticated:
				title = f"Report: {form.title.data}"
				thread = Thread()
				thread.title = title if len(title) <= 100 else (title[:97] + "...")
				thread.author = current_user
				thread.private = True
				thread.watchers.extend(User.query.filter(User.rank >= UserRank.MODERATOR).all())
				db.session.add(thread)
				db.session.flush()

				report.thread = thread

				add_replies(thread, current_user, f"**{report.category.title} report created**\n\n{form.message.data}")
			else:
				ip_addr = request.remote_addr or ""
				report.message = ip_addr + "\n\n" + report.message

			db.session.add(report)
			db.session.flush()

			if attachment_path:
				atmt = ReportAttachment()
				report.attachments.add(atmt)
				atmt.upload_path = attachment_path
				db.session.add(atmt)

			if current_user.is_authenticated:
				add_audit_log(AuditSeverity.USER, current_user, f"New report: {report.title}",
						url_for("report.view", rid=report.id))

			db.session.commit()

			abs_url = abs_url_for("report.view", rid=report.id)
			msg = f"**New Report**\nReport on `{report.url}`\n\n{report.title}\n\nView: {abs_url}"
			post_discord_webhook.delay(None if is_anon else current_user.username, msg, True)

			return redirect(url_for("report.report_received", rid=report.id))

	if form:
		hide_url = form.url.data if request.method == "POST" else url
		_hide_account_deletion_if_needed(form, hide_url, current_user)

	return render_template("report/report.html", form=form, url=url, is_anon=is_anon)


@bp.route("/report/received/")
def report_received():
	rid = request.args.get("rid")
	report = Report.query.get_or_404(rid)
	return render_template("report/report_received.html", report=report)


@bp.route("/admin/reports/")
@login_required
def list_all():
	if not Permission.SEE_REPORT.check(current_user):
		abort(403)

	reports = Report.query.order_by(db.asc(Report.is_resolved), db.asc(Report.created_at)).all()
	return render_template("report/list.html", reports=reports)


@bp.route("/admin/reports/<rid>/", methods=["GET", "POST"])
def view(rid: str):
	report = Report.query.get_or_404(rid)
	if not report.check_perm(current_user, Permission.SEE_REPORT):
		abort(404)

	if request.method == "POST":
		if report.is_resolved:
			if "reopen" in request.form:
				report.is_resolved = False
				url = url_for("report.view", rid=report.id)
				add_audit_log(AuditSeverity.MODERATION, current_user, f"Reopened report \"{report.title}\"", url)

				if report.thread:
					add_replies(report.thread, current_user, "Reopened report", is_status_update=True)

				db.session.commit()
		else:
			if "completed" in request.form:
				outcome = "as completed"
			elif "removed" in request.form:
				outcome = "as content removed"
			elif "invalid" in request.form:
				outcome = "without action"
				if report.thread:
					flash("Make sure to comment why the report is invalid in the thread", "warning")
			else:
				abort(400)

			report.is_resolved = True
			url = url_for("report.view", rid=report.id)
			add_audit_log(AuditSeverity.MODERATION, current_user, f"Report closed {outcome} \"{report.title}\"", url)

			if report.thread:
				add_replies(report.thread, current_user, f"Closed report {outcome}", is_status_update=True)

			db.session.commit()

	return render_template("report/view.html", report=report)


@bp.route("/admin/reports/<rid>/edit/", methods=["GET", "POST"])
def edit(rid: str):
	report = Report.query.get_or_404(rid)
	if not report.check_perm(current_user, Permission.SEE_REPORT):
		abort(404)

	form = ReportForm(request.form, obj=report)
	form.submit.label.text = lazy_gettext("Save")
	if form.validate_on_submit():
		form.populate_obj(report)
		url = url_for("report.view", rid=report.id)
		add_audit_log(AuditSeverity.MODERATION, current_user, f"Edited report \"{report.title}\"", url)
		db.session.commit()

		return redirect(url_for("report.view", rid=report.id))

	return render_template("report/edit.html", report=report, form=form)
