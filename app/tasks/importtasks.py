# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

import datetime
import json
import os
import sys
from json import JSONDecodeError
from typing import Any
from zipfile import ZipFile

import gitdb
from celery.exceptions import SoftTimeLimitExceeded
from flask import url_for
from git import GitCommandError
from kombu import uuid
from sqlalchemy import and_, or_
from sqlalchemy.dialects.postgresql import insert

from app.models import AuditSeverity, db, NotificationType, PackageRelease, MetaPackage, Dependency, PackageType, \
	LuantiRelease, Package, PackageState, User, PackageScreenshot, PackageUpdateTrigger, PackageUpdateConfig, \
	PackageGameSupport, PackageTranslation, Language, ReleaseState
from app.tasks import celery, TaskError, MaliciousContentError
from app.utils.files import get_temp_dir
from app.utils.misc import random_string, truncate_string
from app.utils.models import post_bot_message, add_system_notification, add_system_audit_log, \
	get_games_from_list, add_audit_log
from app.utils.git import clone_repo, create_archive, get_latest_tag, get_latest_commit, get_release_notes, \
	get_head_commit, sandbox_enabled
from sandboxed.errors import LuantiCheckError
from sandboxed.impl.luanticheck import build_tree
from sandboxed.release import ReleaseInfo, get_release_info
from sandboxed.sandbox import SandboxError, time_limit as sandbox_time_limit
from sandboxed.types import ContentType
from .webhooktasks import post_discord_webhook
from app import app
from app.domain.DomainError import DomainError
from app.domain.packages import do_edit_package, ALIASES
from app.domain.git_access import can_user_use_git, can_package_use_git, get_git_access, GitAccess
from app.domain.game_support import game_support_update, game_support_set, game_support_update_all, game_support_remove
from app.utils.image import get_image_size
from sandboxed.impl.zip import check_zip_file, safe_extract_zip
from app.domain.moderation import report_malicious_content, REJECTED_MESSAGE
from app.uploads import copy_to_uploads


# Soft limits raise inside the task so temp dirs are cleaned up, the hard limit is a backstop.
# Sandboxed commands are stopped SANDBOX_MARGIN before the soft limit, so that a slow step fails with its own error.
GIT_TASK_SOFT_LIMIT = 400
GIT_TASK_HARD_LIMIT = GIT_TASK_SOFT_LIMIT + 30
GIT_RELEASE_SOFT_LIMIT = 900
GIT_RELEASE_HARD_LIMIT = GIT_RELEASE_SOFT_LIMIT + 30
SANDBOX_MARGIN = 30

TIMED_OUT_MESSAGE = "Timed out whilst processing the Git repository"
SANDBOX_FAILED_MESSAGE = "Unable to read the package, please ask an admin"


@celery.task(soft_time_limit=GIT_TASK_SOFT_LIMIT, time_limit=GIT_TASK_HARD_LIMIT)
@sandbox_time_limit(GIT_TASK_SOFT_LIMIT - SANDBOX_MARGIN)
def get_meta(urlstr, author, user_id: int):
	if not can_user_use_git(User.query.get(user_id)):
		raise TaskError("Importing from Git is temporarily disabled")

	try:
		return get_meta_impl(urlstr, author)
	except SoftTimeLimitExceeded:
		raise TaskError(TIMED_OUT_MESSAGE) from None
	except SandboxError as err:
		app.logger.error("Sandbox failed whilst importing package metadata", exc_info=True)
		raise TaskError(SANDBOX_FAILED_MESSAGE) from err


def get_meta_impl(urlstr, author):
	with clone_repo(urlstr) as repo:
		try:
			tree = build_tree(repo.working_tree_dir, author=author, repo=urlstr, include_children=False)
		except LuantiCheckError as err:
			raise TaskError(str(err)) from err

		result = {"name": tree.name, "type": tree.type.name}

		for key in ["title", "repo", "issueTracker", "forumId", "description", "short_description"]:
			result[key] = tree.get(key)

		result["forums"] = result.get("forumId")

		readme_path = tree.get_readme_path()
		if readme_path:
			with open(readme_path, "r") as f:
				result["long_description"] = f.read()

		try:
			with open(os.path.join(tree.baseDir, ".cdb.json"), "r") as f:
				data = json.loads(f.read())
				for key, value in data.items():
					if key.startswith("$"):
						continue
					result[key] = value
		except JSONDecodeError as e:
			raise TaskError("Whilst reading .cdb.json: " + str(e)) from e
		except IOError:
			pass

		for alias, to in ALIASES.items():
			if alias in result:
				result[to] = result[alias]

		for key, value in result.items():
			if isinstance(value, set):
				result[key] = list(value)

		return result


@celery.task()
def update_all_game_support():
	game_support_update_all(db.session)
	db.session.commit()


@celery.task()
def update_package_game_support(package_id: int):
	package = Package.query.get(package_id)
	assert package is not None
	game_support_update(db.session, package, None)
	db.session.commit()


@celery.task()
def remove_package_game_support(package_id: int):
	package = Package.query.get(package_id)
	assert package is not None
	game_support_remove(db.session, package)
	db.session.commit()


@celery.task(bind=True)
def update_all_release_permissions(self):
	latest_release_for_each_package = db.session.query(PackageRelease.package_id, db.func.max(PackageRelease.id).label("release_id")) \
		.group_by(PackageRelease.package_id).filter(PackageRelease.state == ReleaseState.APPROVED).subquery()
	latest_releases = db.session.query(PackageRelease).join(
		latest_release_for_each_package,
		and_(
			PackageRelease.package_id == latest_release_for_each_package.c.package_id,
			PackageRelease.id == latest_release_for_each_package.c.release_id,
			or_(PackageRelease.uses_insecure_env.is_(None),
				PackageRelease.uses_http_api.is_(None)),
		)
	).all()

	total = len(latest_releases)
	self.update_state(state="PROGRESS", meta={"current": 0, "total": total})

	for i, release in enumerate(latest_releases):
		release.uses_insecure_env = False
		release.uses_http_api = False
		self.update_state(state="PROGRESS", meta={"current": i, "total": total})

		with ZipFile(release.file_path, 'r') as zf:
			lua_files = [name for name in zf.namelist() if name.endswith(".lua")]
			for lua_file in lua_files:
				with zf.open(lua_file) as f:
					content = f.read().decode("utf-8", errors="ignore")
					if "request_insecure_environment" in content:
						release.uses_insecure_env = True
					if "request_http_api" in content:
						release.uses_http_api = True

	db.session.commit()


def apply_cdb_json(package: Package, data: Any):
	# The repo URL is only set on ContentDB, as Git features clone it. The release's content isn't trusted to change
	# it, as it may have been uploaded by an untrusted maintainer
	if isinstance(data, dict):
		data.pop("repo", None)

	do_edit_package(package.author, package, False, False, data, "Post release hook")


def get_allowed_languages() -> set[str]:
	allowed_languages = set([x[0] for x in db.session.query(Language.id).all()])
	allowed_languages.discard("en")
	return allowed_languages


def read_release_files(path: str, package: Package, allowed_languages: set[str], *, strict: bool = True,
		isolate: bool) -> ReleaseInfo:
	return get_release_info(path, ContentType[package.type.name], author=package.author.username, name=package.name,
			strict=strict, allowed_languages=allowed_languages, fallback_title=package.title,
			fallback_desc=package.short_desc, isolate=isolate)


def post_release_check_update(self, release: PackageRelease, path, *, isolate: bool):
	allowed_languages = get_allowed_languages()
	info = read_release_files(path, release.package, allowed_languages, isolate=isolate)

	if info.name is not None and release.package.name != info.name and info.type == ContentType.MOD.name:
		raise LuantiCheckError(f"Package name ({release.package.name}) does not match the name of the content in "
							   f"the release ({info.name}). Either change the package name on ContentDB or the "
							   f"name in the .conf of the content. Then make a new release")

	cache: dict[str, MetaPackage] = {}
	def get_meta_packages(names):
		return [ MetaPackage.GetOrCreate(x, cache) for x in names ]

	provides = set(info.mod_names)

	package = release.package
	if not package.approved and info.legacy_error is not None:
		raise LuantiCheckError(info.legacy_error)

	old_provided_names = set([x.name for x in package.provides])
	package.provides.clear()

	# If new mods were added, add to audit log
	if package.state == PackageState.APPROVED:
		new_provides = []
		for modname in provides:
			if modname not in old_provided_names:
				new_provides.append(modname)

		if len(new_provides) > 0:
			msg = "Added mods: " + (", ".join(new_provides))
			add_audit_log(AuditSeverity.NORMAL, package.author, msg + " (Post release hook)", release.get_edit_url(), package)

			# Do any of these new mods exist elsewhere?
			new_names = get_meta_packages(new_provides)
			if any(map(lambda x: x.packages.filter(Package.state == PackageState.APPROVED).count() > 0, new_names)):
				discord_msg = (msg + " " + package.get_url("packages.similar", absolute=True) +
					"#" + new_provides[0] +
					"\nSome of these mods exist elsewhere, possible RTaN issue")
				post_discord_webhook.delay(package.author.display_name, discord_msg, True,
					package.title, package.short_desc, package.get_thumb_url(2, True, "png"))

	package.provides.extend(get_meta_packages(info.mod_names))

	# Delete all mod name dependencies
	package.dependencies.filter(Dependency.meta_package != None).delete()

	# Get raw dependencies
	depends = set(info.depends)
	optional_depends = set(info.optional_depends)

	# Filter out provides
	for mod in provides:
		depends.discard(mod)
		optional_depends.discard(mod)

	# Raise error on unresolved game dependencies
	if package.type == PackageType.GAME and len(depends) > 0:
		deps = ", ".join(depends)
		raise LuantiCheckError("Game has unresolved hard dependencies: " + deps)

	if package.state != PackageState.APPROVED and not info.has_license:
		raise LuantiCheckError(
			"You need to add a LICENSE.txt/.md file to your package. See the 'Copyright Guide' for more info")

	# Add dependencies
	for meta in get_meta_packages(depends):
		db.session.add(Dependency(package, meta=meta, optional=False))

	for meta in get_meta_packages(optional_depends):
		db.session.add(Dependency(package, meta=meta, optional=True))

	# Read translations
	update_translations(package, info, allowed_languages)

	# Update min/max
	if info.min_version:
		release.min_rel = LuantiRelease.get(info.min_version, None)

	if info.max_version:
		release.max_rel = LuantiRelease.get(info.max_version, None)

	if info.cdb_json is not None:
		if "error" in info.cdb_json:
			raise TaskError("Whilst reading .cdb.json: " + info.cdb_json["error"])
		try:
			apply_cdb_json(package, info.cdb_json["value"])
		except DomainError as e:
			raise TaskError("Whilst applying .cdb.json: " + e.message) from e

	# Build release notes from git log. Zip releases reach here too, with a commit hash given through the API, so
	# git access must be checked
	try:
		if release.commit_hash and release.release_notes is None and package.repo and can_package_use_git(package):
			previous_release = package.releases.filter(PackageRelease.id != release.id).first()
			if previous_release and previous_release.commit_hash:
				release.release_notes = get_release_notes(package.repo, previous_release.commit_hash, release.commit_hash)
	except SoftTimeLimitExceeded:
		raise
	except Exception:
		# Gracefully just skip making release notes
		app.logger.warning("Unable to make release notes", exc_info=True)

	release.uses_insecure_env = info.uses_insecure_env
	release.uses_http_api = info.uses_http_api

	# Update game support
	if package.type == PackageType.MOD or package.type == PackageType.TXP:
		game_is_supported = {}
		for game in get_games_from_list(db.session, info.supported_games):
			game_is_supported[game.id] = True

		has_star = any(map(lambda x: x.strip() == "*", info.supported_games))
		if has_star:
			if package.type == PackageType.TXP or \
				package.supported_games.filter(and_(
					PackageGameSupport.confidence == 1, PackageGameSupport.supports == True)).count() > 0:
				raise TaskError("The package depends on a game-specific mod, and so cannot support all games.")

			package.supports_all_games = True
		for game in get_games_from_list(db.session, info.unsupported_games):
			game_is_supported[game.id] = False

		game_support_set(db.session, package, game_is_supported, 10)
		if package.type == PackageType.MOD:
			errors = game_support_update(db.session, package, old_provided_names)
			if len(errors) != 0:
				raise TaskError("Error validating game support:\n\n" + "\n".join([f"- {x}" for x in errors]))

	return info


def update_translations(package: Package, info: ReleaseInfo, allowed_languages: set[str]):
	conn = db.session.connection()
	for language in info.languages:
		if language not in allowed_languages:
			continue

		values = {
			"package_id": package.id,
			"language_id": language,
		}
		stmt = insert(PackageTranslation).values(**values)
		stmt = stmt.on_conflict_do_nothing(
			index_elements=[PackageTranslation.package_id, PackageTranslation.language_id],
		)
		conn.execute(stmt)

	if info.translations_error is not None:
		raise LuantiCheckError(info.translations_error)

	for lang, title, short_desc in info.translations:
		if lang not in allowed_languages:
			continue

		to_update: dict[Any, Any] = {
			"title": truncate_string(title, 100),
			"short_desc": truncate_string(short_desc, 200),
		}

		PackageTranslation.query \
			.filter_by(package_id=package.id, language_id=lang) \
			.update(to_update)


def fail_release(task_id: str, release: PackageRelease, error_message: str) -> TaskError:
	"""
	Rolls back the session, marks the release as failed, and tells the maintainers why.
	Returns an error for the caller to raise.
	"""
	db.session.rollback()

	task_url = url_for('tasks.check', id=task_id)
	msg = f"{error_message}\n\n[View Release]({release.get_edit_url()}) | [View Task]({task_url})"
	post_bot_message(release.package, f"Release {release.title} validation failed", msg)

	release.task_id = task_id
	release.state = ReleaseState.FAILED
	db.session.commit()

	return TaskError(error_message)


def alert_staff_of_malicious_release(release: PackageRelease, causer_id: int | None, reason: str):
	"""
	Records malicious content in the audit log and posts it to the staff queue. Commits.
	"""
	causer = User.query.get(causer_id) if causer_id is not None else None
	discord_message = report_malicious_content(causer, release, reason)
	db.session.commit()

	post_discord_webhook.delay("ContentDB", discord_message, True)


def handle_malicious_release(self, release: PackageRelease, causer_id: int | None, reason: str) -> TaskError:
	"""
	Fails the release and reports it to staff.
	Returns an error to raise, which doesn't include the reason so that the checks can't be probed.
	"""
	error = fail_release(self.request.id, release, REJECTED_MESSAGE)
	alert_staff_of_malicious_release(release, causer_id, reason)
	return error


@celery.task(bind=True)
def check_zip_release(self, id, causer_id: int | None = None):
	release = PackageRelease.query.get(id)
	if release is None:
		raise TaskError("No such release!")
	elif release.package is None:
		raise TaskError("No package attached to release")

	try:
		path = release.file_path
		with get_temp_dir() as temp:
			safe_extract_zip(temp, path)
			post_release_check_update(self, release, temp, isolate=False)

			release.task_id = None
			release.calculate_file_size_bytes()
			release.calculate_file_sha256()
			release.state = ReleaseState.UNAPPROVED
			release.approve(release.package.author)
			db.session.commit()
	except MaliciousContentError as err:
		raise handle_malicious_release(self, release, causer_id, err.reason) from err
	except (LuantiCheckError, TaskError, DomainError) as err:
		error_message = err.value if hasattr(err, "value") else str(err)
		raise fail_release(self.request.id, release, error_message) from err


@celery.task()
def check_all_zip_files():
	result = []

	releases = PackageRelease.query.all()
	for release in releases:
		with ZipFile(release.file_path, 'r') as zf:
			try:
				check_zip_file("/tmp/example", zf)  # noqa: S108 - only used to resolve paths, nothing is written
			except (TaskError, MaliciousContentError) as e:
				print(f"Unsafe zip file for {release.package.get_id()} at {release.file_path}: {e}", file=sys.stderr)
				result.append({
					"package": release.package.get_id(),
					"file": release.file_path,
				})

	return json.dumps(result)


@celery.task(bind=True)
def import_languages(self, id, path):
	release = PackageRelease.query.get(id)
	if release is None:
		raise TaskError("No such release!")
	elif release.package is None:
		raise TaskError("No package attached to release")

	with get_temp_dir() as temp:
		try:
			safe_extract_zip(temp, path)
		except MaliciousContentError as err:
			# This is an admin action on a stored release, rather than a new upload, so the release and its
			# maintainers are left alone. Staff should still know the release has it.
			db.session.rollback()
			alert_staff_of_malicious_release(release, None, f"Found by Import Translations: {err.reason}")
			raise TaskError("Release contains malicious content, reported to staff") from err

		try:
			allowed_languages = get_allowed_languages()
			info = read_release_files(temp, release.package, allowed_languages, strict=False, isolate=False)
			update_translations(release.package, info, allowed_languages)
			db.session.commit()
		except (LuantiCheckError, TaskError, DomainError) as err:
			db.session.rollback()

			task_url = url_for('tasks.check', id=self.request.id)
			msg = f"{err}\n\n[View Release]({release.get_edit_url()}) | [View Task]({task_url})"
			post_bot_message(release.package, f"Release {release.title} validation failed", msg)
			db.session.commit()

			raise TaskError(str(err)) from err


@celery.task(bind=True, soft_time_limit=GIT_RELEASE_SOFT_LIMIT, time_limit=GIT_RELEASE_HARD_LIMIT)
@sandbox_time_limit(GIT_RELEASE_SOFT_LIMIT - SANDBOX_MARGIN)
def make_vcs_release(self, id, branch, causer_id: int | None = None):
	release = PackageRelease.query.get(id)
	if release is None:
		raise TaskError("No such release!")
	elif release.package is None:
		raise TaskError("No package attached to release")

	try:
		if not can_package_use_git(release.package):
			raise TaskError("Creating releases from Git is temporarily disabled")

		with get_temp_dir() as tmp_dir:
			with clone_repo(release.package.repo, ref=branch, recursive=True) as repo:
				release.commit_hash = get_head_commit(repo.working_tree_dir)
				post_release_check_update(self, release, repo.working_tree_dir, isolate=sandbox_enabled())

				filename = random_string(10) + ".zip"
				dest_path = os.path.join(tmp_dir, filename)

				assert not os.path.isfile(dest_path)

				create_archive(repo.working_tree_dir, release.package.name, dest_path, 300 * 1024 * 1024)
				assert os.path.isfile(dest_path)

				file_stats = os.stat(dest_path)
				if file_stats.st_size / (1024 * 1024) > 100:
					os.remove(dest_path)
					raise TaskError("The .zip file created from Git is too large - needs to be less than 100MB")

				url = copy_to_uploads(dest_path)

				release.upload_path = url
				release.task_id = None
				release.calculate_file_size_bytes()
				release.calculate_file_sha256()
				release.state = ReleaseState.UNAPPROVED
				release.approve(release.package.author)
				db.session.commit()

				return release.upload_path
	except MaliciousContentError as err:
		raise handle_malicious_release(self, release, causer_id, f"Git: {err.reason}") from err
	except SandboxError as err:
		app.logger.error("Sandbox failed whilst making a release", exc_info=True)
		raise fail_release(self.request.id, release, SANDBOX_FAILED_MESSAGE) from err
	except (LuantiCheckError, TaskError, DomainError, SoftTimeLimitExceeded) as err:
		if isinstance(err, SoftTimeLimitExceeded):
			error_message = TIMED_OUT_MESSAGE
		else:
			error_message = err.value if hasattr(err, "value") else str(err)

		raise fail_release(self.request.id, release, error_message) from err


@celery.task(soft_time_limit=GIT_TASK_SOFT_LIMIT, time_limit=GIT_TASK_HARD_LIMIT)
@sandbox_time_limit(GIT_TASK_SOFT_LIMIT - SANDBOX_MARGIN)
def import_repo_screenshot(id):
	package = Package.query.get(id)
	if package is None or package.state == PackageState.DELETED:
		raise Exception("Unexpected none package")

	if not can_package_use_git(package):
		return None

	try:
		with clone_repo(package.repo) as repo:
			for ext in ["png", "jpg", "jpeg"]:
				sourcePath = repo.working_tree_dir + "/screenshot." + ext
				if os.path.isfile(sourcePath):
					url = copy_to_uploads(sourcePath)

					ss = PackageScreenshot()
					ss.approved = True
					ss.package = package
					ss.title = "screenshot.png"
					ss.upload_path = url
					ss.width, ss.height = get_image_size(sourcePath)
					if ss.is_too_small():
						return None

					db.session.add(ss)
					db.session.commit()

					return url

	except (TaskError, SoftTimeLimitExceeded) as e:
		# ignore download errors
		print(e)
		pass
	except SandboxError:
		app.logger.error("Sandbox failed whilst importing a screenshot", exc_info=True)

	print("screenshot.png does not exist")
	return None


def check_update_config_impl(package) -> tuple[PackageRelease, str] | None:
	"""
	Returns a release to import from the given commit, which the caller must queue with make_vcs_release once it
	has committed, so that the task can find the release.
	"""
	config = package.update_config

	if config.trigger == PackageUpdateTrigger.COMMIT:
		tag = None
		commit = get_latest_commit(package.repo, package.update_config.ref)
		release_notes = None
	elif config.trigger == PackageUpdateTrigger.TAG:
		tag, commit, release_notes = get_latest_tag(package.repo)
	else:
		raise TaskError("Unknown update trigger")

	if commit is None:
		return None

	if config.last_commit == commit:
		if tag and config.last_tag != tag:
			config.last_tag = tag
		return None

	if not config.last_commit:
		config.last_commit = commit
		config.last_tag = tag
		return None

	if package.releases.filter_by(commit_hash=commit).count() > 0:
		return None

	to_import: tuple[PackageRelease, str] | None = None
	if config.make_release:
		rel = PackageRelease()
		rel.package = package
		rel.name = tag if tag else datetime.datetime.utcnow().strftime("%Y-%m-%d")
		rel.title = rel.name
		rel.release_notes = release_notes
		rel.upload_path = ""
		rel.task_id = uuid()
		db.session.add(rel)

		msg = "Created release {} (Git Update Detection)".format(rel.title)
		add_system_audit_log(AuditSeverity.NORMAL, msg, package.get_url("packages.view"), package)

		to_import = (rel, commit)

	elif config.outdated_at is None:
		config.set_outdated()

		if config.trigger == PackageUpdateTrigger.COMMIT:
			msg_last = ""
			if config.last_commit:
				msg_last = " The last commit was {}".format(config.last_commit[0:5])

			msg = "New commit {} found on the Git repo, is the package outdated?{}" \
				.format(commit[0:5], msg_last)
		else:
			msg_last = ""
			if config.last_tag:
				msg_last = " The last tag was {}".format(config.last_tag)

			msg = "New tag {} found on the Git repo.{}" \
				.format(tag, msg_last)

		for user in package.maintainers:
			add_system_notification(user, NotificationType.BOT,
					msg, url_for("todo.view_user", username=user.username, _external=False), package)

	config.last_commit = commit
	config.last_tag = tag

	return to_import


@celery.task(bind=True, rate_limit="60/m", soft_time_limit=GIT_TASK_SOFT_LIMIT, time_limit=GIT_TASK_HARD_LIMIT)
@sandbox_time_limit(GIT_TASK_SOFT_LIMIT - SANDBOX_MARGIN)
def check_update_config(self, package_id, causer_id: int | None = None):
	"""
	:param causer_id: the user who triggered the check, if any. Passed to make_vcs_release for malicious content alerts
	"""
	package = Package.query.get(package_id)
	if package is None:
		raise TaskError("No such package!")
	elif package.update_config is None:
		raise TaskError("No update config attached to package")

	err = None
	try:
		if not can_package_use_git(package):
			raise TaskError("Git update detection is temporarily disabled")

		to_import = check_update_config_impl(package)

		package.update_config.task_id = None
		package.update_config.last_checked_at = datetime.datetime.now()
		db.session.commit()

		if to_import:
			release, commit = to_import
			make_vcs_release.apply_async((release.id, commit, causer_id), task_id=release.task_id)
	except GitCommandError as e:
		# This is needed to stop the backtrace being weird
		err = e.stderr
	except gitdb.exc.BadName as e:
		err = "Unable to find the reference " + (package.update_config.ref or "?") + "\n" + e.stderr
	except TaskError as e:
		err = e.value
	except SoftTimeLimitExceeded:
		err = TIMED_OUT_MESSAGE
	except SandboxError:
		app.logger.error("Sandbox failed whilst checking for updates", exc_info=True)
		err = SANDBOX_FAILED_MESSAGE

	if err:
		err = err.replace("stderr: ", "") \
			.replace("Cloning into '/tmp/", "Cloning into '") \
			.strip()

		db.session.rollback()
		package.update_config.task_id = self.request.id
		db.session.commit()
		raise TaskError(err)


@celery.task
def check_for_updates():
	if not app.config.get("ENABLE_GIT_UPDATE_DETECTION", True) or get_git_access() == GitAccess.NONE:
		return

	for update_config in PackageUpdateConfig.query.all():
		if not update_config.package.approved or not can_package_use_git(update_config.package):
			continue

		if update_config.package.repo is None:
			db.session.delete(update_config)
			continue

		check_update_config.delay(update_config.package_id)

	db.session.commit()
