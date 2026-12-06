# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

from flask import redirect, render_template, url_for, request, flash
from flask_login import current_user
from flask_wtf import FlaskForm
from wtforms import StringField, SubmitField, BooleanField
from wtforms.validators import InputRequired, Length, Optional
from app.domain.user_deletion import get_pending_deletion_error
from app.utils.models import add_audit_log, add_notification, get_system_user
from app.utils.misc import nonempty_or_none
from app.utils.user import rank_required, login_user_with_session, fresh_login_required, require_fresh_session
from app.utils.flask import get_int_or_abort
from sqlalchemy import func
from . import bp
from .actions import actions
from app.models import UserRank, Package, db, PackageState, PackageRelease, PackageScreenshot, User, AuditSeverity, NotificationType, PackageAlias, APIToken
from ...querybuilder import QueryBuilder


@bp.route("/admin/", methods=["GET", "POST"])
@rank_required(UserRank.EDITOR)
def admin_page():
	if request.method == "POST" and current_user.rank.at_least(UserRank.ADMIN):
		ret = require_fresh_session(url_for("admin.admin_page"))
		if ret:
			return ret

		action = request.form["action"]
		if action in actions:
			add_audit_log(AuditSeverity.MODERATION, current_user,
					"Started admin action: " + actions[action]["title"], url_for("admin.admin_page"))
			db.session.commit()

			ret = actions[action]["func"]()
			if ret:
				return ret

		else:
			flash("Unknown action: " + action, "danger")

	return render_template("admin/list.html", actions=actions)


class SwitchUserForm(FlaskForm):
	username = StringField("Username")
	submit = SubmitField("Switch")


@bp.route("/admin/switchuser/", methods=["GET", "POST"])
@rank_required(UserRank.ADMIN)
@fresh_login_required
def switch_user():
	form = SwitchUserForm(formdata=request.form)
	if form.validate_on_submit():
		user = User.query.filter_by(username=form.username.data).first()
		admin = current_user._get_current_object()
		if user is None:
			flash("Unable to find user", "danger")
		elif not user.is_active:
			flash("Unable to login as user", "danger")
		else:
			login_user_with_session(user, cancel_deletion=False, fresh=False, alert=False)

			add_audit_log(AuditSeverity.MODERATION, admin, f"Switched user to {user.username}",
					url_for("users.profile", username=user.username))
			db.session.commit()

			return redirect(url_for("users.profile", username=current_user.username))

	# Process GET or invalid POST
	return render_template("admin/switch_user.html", form=form)


class SendNotificationForm(FlaskForm):
	title = StringField("Title", [InputRequired(), Length(1, 300)])
	url = StringField("URL", [InputRequired(), Length(1, 100)], default="/")
	submit = SubmitField("Send")


@bp.route("/admin/send-notification/", methods=["GET", "POST"])
@rank_required(UserRank.ADMIN)
def send_bulk_notification():
	form = SendNotificationForm(request.form)
	if form.validate_on_submit():
		add_audit_log(AuditSeverity.MODERATION, current_user,
				"Sent bulk notification", url_for("admin.admin_page"), None, form.title.data)

		users = User.query.filter(User.rank >= UserRank.NEW_MEMBER).all()
		add_notification(users, get_system_user(), NotificationType.OTHER, form.title.data or "", form.url.data or "", None)
		db.session.commit()

		return redirect(url_for("admin.admin_page"))

	return render_template("admin/send_bulk_notification.html", form=form)


@bp.route("/admin/restore/", methods=["GET", "POST"])
@rank_required(UserRank.EDITOR)
def restore():
	if request.method == "POST":
		target = request.form["submit"]
		if "Review" in target:
			state = PackageState.READY_FOR_REVIEW
		elif "Changes" in target:
			state = PackageState.CHANGES_NEEDED
		else:
			state = PackageState.WIP

		package = Package.query.get(request.form["package"])
		if package is None:
			flash("Unknown package", "danger")
		else:
			package.state = state

			add_audit_log(AuditSeverity.EDITOR, current_user, f"Restored package to state {state.value}",
						  package.get_url("packages.view"), package)

			db.session.commit()
			return redirect(package.get_url("packages.view"))

	deleted_packages = Package.query \
		.filter(Package.state == PackageState.DELETED) \
		.join(Package.author) \
		.order_by(db.asc(User.username), db.asc(Package.name)) \
		.all()

	return render_template("admin/restore.html", deleted_packages=deleted_packages)


class TransferPackageForm(FlaskForm):
	old_username = StringField("Old Username", [InputRequired()])
	new_username = StringField("New Username", [InputRequired()])
	package = StringField("Package", [Optional()])
	remove_maintainer = BooleanField("Remove current owner from maintainers")
	submit = SubmitField("Transfer")


def perform_transfer(form: TransferPackageForm):
	query = Package.query.filter(Package.author.has(username=form.old_username.data))
	if nonempty_or_none(form.package.data):
		query = query.filter_by(name=form.package.data)

	packages = query.all()
	if len(packages) == 0:
		flash("Unable to find package(s)", "danger")
		return

	new_user = User.query.filter_by(username=form.new_username.data).first()
	if new_user is None:
		flash("Unable to find new user", "danger")
		return

	pending_error = get_pending_deletion_error(new_user)
	if pending_error:
		flash(pending_error, "danger")
		return

	names = [x.name for x in packages]
	already_existing = Package.query.filter(Package.author_id == new_user.id, Package.name.in_(names)).all()
	if len(already_existing) > 0:
		existing_names = [x.name for x in already_existing]
		flash("Unable to transfer packages as names exist at destination: " + ", ".join(existing_names), "danger")
		return

	for package in packages:
		# The old author's tokens stop working after a transfer, even if they stay a maintainer
		APIToken.query.filter_by(owner_id=package.author_id, package_id=package.id).delete()

		if form.remove_maintainer.data:
			package.maintainers.remove(package.author)
		package.author = new_user
		package.maintainers.append(new_user)
		package.aliases.append(PackageAlias(form.old_username.data, package.name))

		add_audit_log(AuditSeverity.MODERATION, current_user,
				f"Transferred {form.old_username.data}/{package.name} to {form.new_username.data}",
				package.get_url("packages.view"), package)

	db.session.commit()

	flash("Transferred " + ", ".join([x.name for x in packages]), "success")

	return redirect(url_for("admin.transfer"))


@bp.route("/admin/transfer/", methods=["GET", "POST"])
@rank_required(UserRank.MODERATOR)
def transfer():
	form = TransferPackageForm(formdata=request.form)
	if form.validate_on_submit():
		ret = perform_transfer(form)
		if ret is not None:
			return ret

	# Process GET or invalid POST
	return render_template("admin/transfer.html", form=form)


def sum_file_sizes(clazz):
	ret = {}
	for entry in (db.session
			.query(clazz.package_id, func.sum(clazz.file_size_bytes))
			.select_from(clazz)
			.group_by(clazz.package_id)
			.all()):
		ret[entry[0]] = entry[1]
	return ret


@bp.route("/admin/storage/")
@rank_required(UserRank.EDITOR)
def storage():
	qb = QueryBuilder(request.args, cookies=True)
	qb.only_approved = False
	packages = qb.build_package_query().all()

	show_all = len(packages) < 100
	min_size = get_int_or_abort(request.args.get("min_size"), 0 if show_all else 50)

	package_size_releases = sum_file_sizes(PackageRelease)
	package_size_screenshots = sum_file_sizes(PackageScreenshot)

	data = []
	for package in packages:
		size_releases = package_size_releases.get(package.id, 0)
		size_screenshots = package_size_screenshots.get(package.id, 0)
		size_total = size_releases + size_screenshots
		if size_total < min_size * 1024 * 1024:
			continue

		latest_release = package.releases.first()
		size_latest = latest_release.file_size_bytes if latest_release else 0
		data.append([package, size_total, size_releases, size_screenshots, size_latest])

	data.sort(key=lambda x: x[1], reverse=True)
	return render_template("admin/storage.html", data=data)
