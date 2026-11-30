# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

import datetime
import os
import tempfile
from urllib.parse import urlparse
import redis
import flask

from flask import redirect, url_for, render_template, flash, request, Flask, send_from_directory, make_response, render_template_string
from flask_babel import Babel, gettext
from flask_flatpages import FlatPages
from flask_github import GitHub
from flask_login import current_user, LoginManager
from flask_mail import Mail
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

from app.markdown import init_markdown, render_markdown

import sentry_sdk
from sentry_sdk.integrations.flask import FlaskIntegration


if os.getenv("SENTRY_DSN"):
	def before_send(event, hint):
		from app.tasks import TaskError
		if "exc_info" in hint:
			exc_type, exc_value, tb = hint["exc_info"]
			if isinstance(exc_value, TaskError):
				return None
		return event

	environment = os.getenv("SENTRY_ENVIRONMENT")
	assert environment is not None
	sentry_sdk.init(
		dsn=os.getenv("SENTRY_DSN"),
		environment=environment,

		integrations=[FlaskIntegration()],
		# Set traces_sample_rate to 1.0 to capture 100%
		# of transactions for performance monitoring.
		traces_sample_rate=0.1,
		# Set profiles_sample_rate to 1.0 to profile 100%
		# of sampled transactions.
		# We recommend adjusting this value in production.
		profiles_sample_rate=0.1,

		before_send=before_send,
	)


app: Flask = Flask(__name__, static_folder="public/static")


def my_flatpage_renderer(text):
	# Render with jinja first
	prerendered_body = render_template_string(text)
	return render_markdown(prerendered_body, clean=False)


app.config["FLATPAGES_ROOT"] = "flatpages"
app.config["FLATPAGES_EXTENSION"] = ".md"
app.config["FLATPAGES_HTML_RENDERER"] = my_flatpage_renderer
app.config["WTF_CSRF_TIME_LIMIT"] = None

app.config["BABEL_TRANSLATION_DIRECTORIES"] = "../translations"
app.config["LANGUAGES"] = {
	"en": "English",
	"cs": "čeština",
	"de": "Deutsch",
	"es": "Español",
	"fr": "Français",
	"gl": "Galician",
	"id": "Bahasa Indonesia",
	"it": "Italiano",
	"ms": "Bahasa Melayu",
	"pl": "Język Polski",
	"ru": "русский язык",
	"sk": "Slovenčina",
	"sl": "Slovenian",
	"sv": "Svenska",
	"ta": "தமிழ்",
	"tr": "Türkçe",
	"uk": "Українська",
	"vi": "tiếng Việt",
	"zh_CN": "汉语",
	"pt_BR": "Português brasileiro",
}

app.config.from_pyfile(os.environ["FLASK_CONFIG"])

if app.config.get("GIT_ACCESS", "none") not in ["none", "trusted", "trusted_or_approved", "all"]:
	raise Exception("Invalid config property: GIT_ACCESS must be one of 'none', 'trusted', 'trusted_or_approved', or 'all'")

if not app.config["ADMIN_CONTACT_URL"]:
	raise Exception("Missing config property: ADMIN_CONTACT_URL")

if not isinstance(app.config.get("ENABLE_SANDBOX"), bool):
	raise Exception("Missing or invalid config property: ENABLE_SANDBOX must be True or False, see docs/sandbox.md")

# Gets the client's IP from X-Forwarded-For, trusting only the values added by our own proxies.
# Without this, request.remote_addr is the proxy's IP. Reading the header directly would trust values sent by the client.
_proxy_count = app.config.get("TRUSTED_PROXY_COUNT", 1)
if _proxy_count > 0:
	app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_proxy_count)  # type: ignore[method-assign]

redis_client = redis.Redis.from_url(app.config["REDIS_URL"])

github = GitHub(app)
csrf = CSRFProtect(app)
mail = Mail(app)
pages = FlatPages(app)
babel = Babel()
init_markdown(app)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "users.login"


from .sass import init_app as sass
sass(app, cache_dir=os.path.join(tempfile.gettempdir(), "contentdb-sass"))


from . import models, template_filters


@login_manager.user_loader
def load_user(session_token):
	from app.utils.user import load_user_from_session_token
	return load_user_from_session_token(session_token)


from .blueprints import create_blueprints
create_blueprints(app)


@app.route("/<path:path>/")
def flatpage(path):
	page = pages.get_or_404(path)
	template = page.meta.get("template", "flatpage.html")
	return render_template(template, page=page)


# Must be the first before_request hook, see update_user_session
@app.before_request
def update_user_session():
	from app.utils.user import update_user_session
	update_user_session()


@app.before_request
def check_for_ban():
	if current_user.is_authenticated:
		if current_user.ban and current_user.ban.has_expired:
			models.db.session.delete(current_user.ban)
			if current_user.rank == models.UserRank.BANNED:
				current_user.rank = models.UserRank.MEMBER
			models.db.session.commit()
		elif current_user.is_banned:
			if current_user.ban and current_user.ban.expires_at:
				flash(gettext("Banned until %(date)s:", date=current_user.ban.expires_at.strftime("%Y-%m-%d")) +
					  " " + current_user.ban.message, "danger")
			elif current_user.ban:
				flash(gettext("Banned:") + " " + current_user.ban.message, "danger")
			else:
				flash(gettext("You have been banned."), "danger")
			from app.utils.user import logout_current_session
			logout_current_session()
			return redirect(url_for("users.login"))
		elif current_user.rank == models.UserRank.NOT_JOINED:
			current_user.rank = models.UserRank.NEW_MEMBER
			models.db.session.commit()


# After check_for_ban, so banned users see why they've been logged out
@app.before_request
def reject_invalid_bot_check_bypass():
	from app.utils.bot_check_bypass import reject_invalid_cookie
	return reject_invalid_cookie()


@app.after_request
def update_bot_check_bypass(response):
	from app.utils.bot_check_bypass import update_cookie
	return update_cookie(response)


PASSWORD_RESET_ALLOWED_ENDPOINTS = {
	"users.set_password", "users.logout", "users.verify_email", "users.email_sent",
	"users.reauthenticate", "vcs.github_start", "vcs.github_callback",
	"static", "sass", "send_upload",
}


@app.before_request
def check_for_password_reset():
	if request.endpoint in PASSWORD_RESET_ALLOWED_ENDPOINTS or request.blueprint == "thumbnails" or \
			request.path.startswith("/api/") or request.path.startswith("/help/"):
		return

	if current_user.is_authenticated and current_user.is_password_reset_required:
		return redirect(url_for("users.set_password"))


from app.utils.flask import is_safe_url, no_index
from app.utils.models import clear_notifications, create_session


@app.before_request
def check_for_notifications():
	clear_notifications(request.path)


@app.after_request
def make_sessions_private(response):
	if response.headers.get("Cache-Control"):
		return response

	if flask.session or current_user.is_authenticated or request.headers.get("Authorization"):
		response.cache_control.private = True
		response.cache_control.public = False
	else:
		response.cache_control.private = False
		response.cache_control.public = True
	response.cache_control.no_cache = True

	return response


@app.after_request
def no_index_login_redirects(response):
	# Search engines keep the source URL of a temporary redirect in their index, showing the login page's content
	if 300 <= response.status_code < 400 and response.location and \
			urlparse(response.location).path == url_for("users.login"):
		no_index(response)
	return response


@app.errorhandler(404)
def page_not_found(e):
	return render_template("404.html"), 404


@app.errorhandler(500)
def server_error(e):
	return render_template("500.html"), 500


def get_locale():
	if not request:
		return None

	locales = app.config["LANGUAGES"].keys()

	if current_user.is_authenticated and current_user.locale in locales:
		return current_user.locale

	locale = request.cookies.get("locale")
	if locale not in locales:
		locale = request.accept_languages.best_match(locales)

	if locale and current_user.is_authenticated:
		with create_session() as new_session:
			new_session.query(models.User) \
				.filter(models.User.username == current_user.username) \
				.update({"locale": locale})
			new_session.commit()

	return locale


babel.init_app(app, locale_selector=get_locale)


@app.route("/set-locale/", methods=["POST"])
@csrf.exempt
def set_locale():
	locale = request.form.get("locale")
	if locale not in app.config["LANGUAGES"].keys():
		flash("Unknown locale {}".format(locale), "danger")
		locale = None

	next_url = request.form.get("r")
	if next_url and is_safe_url(next_url):
		resp = make_response(redirect(next_url))
	else:
		resp = make_response(redirect(url_for("homepage.home")))

	if locale:
		expire_date = datetime.datetime.now()
		expire_date = expire_date + datetime.timedelta(days=5*365)
		resp.set_cookie("locale", locale, expires=expire_date, secure=True, samesite="Lax")

		if current_user.is_authenticated:
			current_user.locale = locale
			models.db.session.commit()

	return resp
