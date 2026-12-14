# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

from flask import Blueprint, request, render_template, abort, flash, redirect, url_for
from flask_babel import gettext, lazy_gettext
from sqlalchemy.orm import selectinload

from app.markdown import get_user_mentions, render_markdown
from app.tasks.webhooktasks import post_discord_webhook

bp = Blueprint("threads", __name__)

from flask_login import current_user, login_required
from app.models import Package, db, User, Permission, Thread, UserRank, AuditSeverity, \
	NotificationType, ThreadReply
from app.utils.models import add_notification, add_audit_log, get_system_user, get_package_by_info
from app.utils.misc import is_yes, normalize_line_endings
from app.utils.flask import has_blocked_domains, get_int_or_abort
from app.utils.idempotency import make_submission_token, claim_submission_token, \
	complete_submission_token, release_submission_token, peek_submission_token
from flask_wtf import FlaskForm
from wtforms import StringField, TextAreaField, SubmitField, BooleanField, HiddenField
from wtforms.validators import InputRequired, Length


@bp.route("/threads/")
@bp.route("/packages/<author>/<name>/threads/")
def list_all(author=None, name=None):
	query = Thread.query
	if not Permission.SEE_THREAD.check(current_user):
		query = query.filter_by(private=False)

	package = None
	if author and name:
		package = get_package_by_info(author, name)
		query = query.filter_by(package=package)

	query = query.filter_by(review_id=None)

	query = query.order_by(db.desc(Thread.created_at))

	page = get_int_or_abort(request.args.get("page"), 1)
	num = min(40, get_int_or_abort(request.args.get("n"), 100))

	pagination = query.paginate(page=page, per_page=num)

	return render_template("threads/list.html", pagination=pagination, threads=pagination.items,
			package=package, noindex=package is not None)


@bp.route("/threads/<int:id>/subscribe/", methods=["POST"])
@login_required
def subscribe(id):
	thread = Thread.query.get(id)
	if thread is None or not thread.check_perm(current_user, Permission.SEE_THREAD):
		abort(404)

	if current_user in thread.watchers:
		flash(gettext("Already subscribed!"), "success")
	else:
		flash(gettext("Subscribed to thread"), "success")
		thread.watchers.append(current_user)
		db.session.commit()

	return redirect(thread.get_view_url())


@bp.route("/threads/<int:id>/unsubscribe/", methods=["POST"])
@login_required
def unsubscribe(id):
	thread = Thread.query.get(id)
	if thread is None or not thread.check_perm(current_user, Permission.SEE_THREAD):
		abort(404)

	if current_user in thread.watchers:
		flash(gettext("Unsubscribed!"), "success")
		thread.watchers.remove(current_user)
		db.session.commit()
	else:
		flash(gettext("Already not subscribed!"), "success")

	return redirect(thread.get_view_url())


@bp.route("/threads/<int:id>/set-lock/", methods=["POST"])
@login_required
def set_lock(id):
	thread = Thread.query.get(id)
	if thread is None or not thread.check_perm(current_user, Permission.LOCK_THREAD):
		abort(404)

	thread.locked = is_yes(request.args.get("lock"))
	if thread.locked is None:
		abort(400)

	if thread.locked:
		msg = "Locked thread '{}'".format(thread.title)
		flash(gettext("Locked thread"), "success")
	else:
		msg = "Unlocked thread '{}'".format(thread.title)
		flash(gettext("Unlocked thread"), "success")

	add_notification(thread.watchers, current_user, NotificationType.OTHER, msg, thread.get_view_url(), thread.package)
	add_audit_log(AuditSeverity.MODERATION, current_user, msg, thread.get_view_url(), thread.package)

	db.session.commit()

	return redirect(thread.get_view_url())


@bp.route("/threads/<int:id>/set-private/", methods=["POST"])
@login_required
def set_private(id):
	thread = Thread.query.get(id)
	if thread is None or not thread.check_perm(current_user, Permission.SET_THREAD_PRIVATE):
		abort(404)

	thread.private = is_yes(request.args.get("private"))
	if thread.private is None:
		abort(400)

	if thread.private:
		msg = "Made thread '{}' private".format(thread.title)
		flash(gettext("Made thread private"), "success")
	else:
		msg = "Made thread '{}' public".format(thread.title)
		flash(gettext("Made thread public"), "success")

	add_notification(thread.watchers, current_user, NotificationType.OTHER, msg, thread.get_view_url(), thread.package)
	add_audit_log(AuditSeverity.MODERATION, current_user, msg, thread.get_view_url(), thread.package)

	db.session.commit()

	return redirect(thread.get_view_url())


@bp.route("/threads/<int:id>/delete/", methods=["GET", "POST"])
@login_required
def delete_thread(id):
	thread = Thread.query.get(id)
	if thread is None or not thread.check_perm(current_user, Permission.DELETE_THREAD):
		abort(404)

	if request.method == "GET":
		return render_template("threads/delete_thread.html", thread=thread)

	summary = "\n\n".join([("<{}> {}".format(reply.author.display_name, reply.comment)) for reply in thread.replies])

	msg = "Deleted thread {} by {}".format(thread.title, thread.author.display_name)

	db.session.delete(thread)

	add_audit_log(AuditSeverity.MODERATION, current_user, msg, None, thread.package, summary)

	db.session.commit()

	return redirect(url_for("homepage.home"))


@bp.route("/threads/<int:id>/delete-reply/", methods=["GET", "POST"])
@login_required
def delete_reply(id):
	thread = Thread.query.get(id)
	if thread is None:
		abort(404)

	reply_id = request.args.get("reply")
	if reply_id is None:
		abort(404)

	reply = ThreadReply.query.get(reply_id)
	if reply is None or reply.thread != thread:
		abort(404)

	if thread.first_reply == reply:
		flash(gettext("Cannot delete thread opening post!"), "danger")
		return redirect(thread.get_view_url())

	if not reply.check_perm(current_user, Permission.DELETE_REPLY):
		abort(403)

	if request.method == "GET":
		return render_template("threads/delete_reply.html", thread=thread, reply=reply)

	msg = "Deleted reply by {}".format(reply.author.display_name)
	add_audit_log(AuditSeverity.MODERATION, current_user, msg, thread.get_view_url(), thread.package, reply.comment)

	db.session.delete(reply)
	db.session.commit()

	return redirect(thread.get_view_url())


class CommentForm(FlaskForm):
	submission_token = HiddenField(default=make_submission_token)
	comment = TextAreaField(lazy_gettext("Comment"), [InputRequired(), Length(2, 2000)], filters=[normalize_line_endings])
	btn_submit = SubmitField(lazy_gettext("Comment"))


@bp.route("/threads/<int:id>/edit/", methods=["GET", "POST"])
@login_required
def edit_reply(id):
	thread = Thread.query.get(id)
	if thread is None:
		abort(404)

	reply_id = request.args.get("reply")
	if reply_id is None:
		abort(404)

	reply = ThreadReply.query.get(reply_id)
	if reply is None or reply.thread != thread:
		abort(404)

	if not reply.check_perm(current_user, Permission.EDIT_REPLY):
		abort(403)

	form = CommentForm(formdata=request.form, obj=reply)
	if form.validate_on_submit():
		comment = form.comment.data
		if has_blocked_domains(comment, current_user.username, f"edit to reply {reply.get_url(True)}"):
			flash(gettext("Linking to blocked sites is not allowed"), "danger")
		else:
			msg = "Edited reply by {}".format(reply.author.display_name)
			severity = AuditSeverity.NORMAL if current_user == reply.author else AuditSeverity.MODERATION
			add_notification(reply.author, current_user, NotificationType.OTHER, msg, thread.get_view_url(), thread.package)
			add_audit_log(severity, current_user, msg, thread.get_view_url(), thread.package, reply.comment)

			reply.comment = comment

			db.session.commit()

			return redirect(thread.get_view_url())

	return render_template("threads/edit_reply.html", thread=thread, reply=reply, form=form)


@bp.route("/threads/<int:id>/", methods=["GET", "POST"])
def view(id):
	thread = Thread.query.get(id)
	if thread is None or not thread.check_perm(current_user, Permission.SEE_THREAD):
		abort(404)

	form = CommentForm(formdata=request.form) if thread.check_perm(current_user, Permission.COMMENT_THREAD) else None

	# Check that title is none to load comments into textarea if redirected from new thread page
	if form and form.validate_on_submit() and request.form.get("title") is None:
		comment = form.comment.data

		if has_blocked_domains(comment, current_user.username, f"reply to {thread.get_view_url(True)}"):
			flash(gettext("Linking to blocked sites is not allowed"), "danger")
			return render_template("threads/view.html", thread=thread, form=form)

		token_scope = f"comment:{thread.id}"
		token = form.submission_token.data
		claimed, existing_url = claim_submission_token(token_scope, current_user.id, token)
		if not claimed:
			if not existing_url:
				flash(gettext("Your comment is still being posted"), "info")
			return redirect(thread.get_view_url())

		if not current_user.get_comment_ratelimit().hit():
			release_submission_token(token_scope, current_user.id, token)
			flash(gettext("Please wait before commenting again"), "danger")
			return redirect(thread.get_view_url())

		try:
			reply = ThreadReply()
			reply.author = current_user
			reply.comment = comment
			db.session.add(reply)

			thread.replies.append(reply)
			if current_user not in thread.watchers:
				thread.watchers.append(current_user)

			for mentioned_username in get_user_mentions(render_markdown(comment)):
				mentioned = User.query.filter_by(username=mentioned_username).first()
				if mentioned is None:
					continue

				if not thread.check_perm(mentioned, Permission.SEE_THREAD):
					continue

				msg = "Mentioned by {} in '{}'".format(current_user.display_name, thread.title)
				add_notification(mentioned, current_user, NotificationType.THREAD_REPLY,
								 msg, thread.get_view_url(), thread.package)

				if mentioned not in thread.watchers:
					thread.watchers.append(mentioned)

			msg = "New comment on '{}'".format(thread.title)
			add_notification(thread.watchers, current_user, NotificationType.THREAD_REPLY, msg, thread.get_view_url(), thread.package)
			add_audit_log(AuditSeverity.NORMAL, current_user, msg, thread.get_view_url(), thread.package)

			if thread.author == get_system_user():
				post_discord_webhook.delay(current_user.display_name,
						"Replied to bot messages: {}".format(thread.get_view_url(absolute=True)), True)

			if thread.package and thread.package.review_thread_id == thread.id:
				thread.package.approval_thread_stale = False

			db.session.commit()
		except Exception:
			release_submission_token(token_scope, current_user.id, token)
			raise

		complete_submission_token(token_scope, current_user.id, token, thread.get_view_url())

		return redirect(thread.get_view_url())

	return render_template("threads/view.html", thread=thread, form=form)


def _redirect_duplicate_thread(existing_url, package):
	if existing_url:
		return redirect(existing_url)

	flash(gettext("Your thread is still being posted"), "info")
	if package:
		return redirect(package.get_url("packages.view"))
	return redirect(url_for("threads.list_all"))


class ThreadForm(FlaskForm):
	submission_token = HiddenField(default=make_submission_token)
	title	= StringField(lazy_gettext("Title"), [InputRequired(), Length(3,100)])
	comment = TextAreaField(lazy_gettext("Comment"), [InputRequired(), Length(10, 2000)], filters=[normalize_line_endings])
	private = BooleanField(lazy_gettext("Private"))
	btn_submit  = SubmitField(lazy_gettext("Open Thread"))


@bp.route("/threads/new/", methods=["GET", "POST"])
@bp.route("/packages/<author>/<name>/threads/new/", methods=["GET", "POST"])
@login_required
def new(author=None, name=None):
	form = ThreadForm(formdata=request.form)

	package = None
	if author or name:
		package = get_package_by_info(author, name)
		if package is None:
			abort(404)

	if package is None and not current_user.rank.at_least(UserRank.EDITOR):
		abort(404)

	is_review_thread = package and not package.approved
	can_set_private = not is_review_thread and current_user.rank.at_least(UserRank.EDITOR)
	is_private_thread = is_review_thread or (can_set_private and form.private.data)

	if not can_set_private:
		del form.private

	token_scope = f"thread:{package.id if package else 0}"
	token = form.submission_token.data

	# Before the checks below, so a resubmit of an opened thread isn't reported as failing them
	if request.method == "POST":
		seen, existing_url = peek_submission_token(token_scope, current_user.id, token)
		if seen:
			return _redirect_duplicate_thread(existing_url, package)

	# Check that user can make the thread
	if package and not package.check_perm(current_user, Permission.CREATE_THREAD):
		flash(gettext("Unable to create thread!"), "danger")
		return redirect(url_for("homepage.home"))

	# Only allow creating one thread when not approved
	elif is_review_thread and package is not None and package.review_thread is not None:
		# Redirect submit to `view` page, which checks for `title` in the form data and so won't commit the reply
		flash(gettext("An approval thread already exists! Consider replying there instead"), "danger")
		return redirect(package.review_thread.get_view_url(), code=307)

	elif not current_user.can_open_thread_ratelimit():
		flash(gettext("Please wait before opening another thread"), "danger")

		if package:
			return redirect(package.get_url("packages.view"))
		else:
			return redirect(url_for("homepage.home"))

	# Set default values
	elif request.method == "GET":
		form.title.data   = request.args.get("title") or ""

	# Validate and submit
	elif form.validate_on_submit():
		if has_blocked_domains(form.comment.data, current_user.username, "new thread"):
			flash(gettext("Linking to blocked sites is not allowed"), "danger")
		else:
			claimed, existing_url = claim_submission_token(token_scope, current_user.id, token)
			if not claimed:
				return _redirect_duplicate_thread(existing_url, package)

			if not current_user.get_open_thread_ratelimit().hit():
				release_submission_token(token_scope, current_user.id, token)
				flash(gettext("Please wait before opening another thread"), "danger")
			else:
				try:
					thread = Thread()
					thread.author  = current_user
					thread.title   = form.title.data
					thread.private = is_private_thread
					thread.package = package
					db.session.add(thread)

					thread.watchers.append(current_user)
					if package and package.author != current_user:
						thread.watchers.append(package.author)

					reply = ThreadReply()
					reply.thread  = thread
					reply.author  = current_user
					reply.comment = form.comment.data
					db.session.add(reply)

					thread.replies.append(reply)

					db.session.commit()
				except Exception:
					release_submission_token(token_scope, current_user.id, token)
					raise

				complete_submission_token(token_scope, current_user.id, token, thread.get_view_url())

				if is_review_thread:
					assert package is not None
					package.review_thread = thread

				for mentioned_username in get_user_mentions(render_markdown(form.comment.data)):
					mentioned = User.query.filter_by(username=mentioned_username).first()
					if mentioned is None:
						continue

					msg = "Mentioned by {} in new thread '{}'".format(current_user.display_name, thread.title)
					add_notification(mentioned, current_user, NotificationType.NEW_THREAD,
									 msg, thread.get_view_url(), thread.package)

					if mentioned not in thread.watchers:
						thread.watchers.append(mentioned)

				notif_msg = "New thread '{}'".format(thread.title)
				if package is not None:
					add_notification(package.maintainers, current_user, NotificationType.NEW_THREAD, notif_msg, thread.get_view_url(), package)
				add_audit_log(AuditSeverity.NORMAL, current_user, notif_msg, thread.get_view_url(), package)

				if is_review_thread:
					post_discord_webhook.delay(current_user.display_name,
							"Opened approval thread: {}".format(thread.get_view_url(absolute=True)), True)
				else:
					post_discord_webhook.delay(current_user.display_name,
							"New thread: {}".format(thread.get_view_url(absolute=True)), True)

				db.session.commit()

				return redirect(thread.get_view_url())

	return render_template("threads/new.html", form=form, package=package)


@bp.route("/users/<username>/comments/")
def user_comments(username):
	user = User.query.filter_by(username=username).first()
	if user is None:
		abort(404)

	page = get_int_or_abort(request.args.get("page"), 1)
	num = min(40, get_int_or_abort(request.args.get("n"), 40))

	# Filter replies the current user can see
	query = ThreadReply.query.options(selectinload(ThreadReply.thread)).filter_by(author=user)
	only_public = False
	if current_user != user and not Permission.SEE_THREAD.check(current_user):
		query = query.filter(ThreadReply.thread.has(private=False))
		only_public = True

	pagination = query.order_by(db.desc(ThreadReply.created_at)).paginate(page=page, per_page=num)

	return render_template("threads/user_comments.html", user=user, pagination=pagination, only_public=only_public)
