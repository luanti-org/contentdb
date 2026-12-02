# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2018-2025 rubenwardy <rw@rubenwardy>

from flask import Blueprint, redirect, render_template, abort
from sqlalchemy import func
from app.models import MetaPackage, Package, db, Dependency, PackageState, PackageType, ForumTopic
from app.querybuilder import package_tile_options

bp = Blueprint("modnames", __name__)


@bp.route("/metapackages/<path:path>")
def mp_redirect(path):
	return redirect("/modnames/" + path)


@bp.route("/modnames/")
def list_all():
	modnames = db.session.query(MetaPackage, func.count(Package.id)) \
			.select_from(MetaPackage).outerjoin(MetaPackage.packages) \
			.order_by(db.asc(MetaPackage.name)) \
			.group_by(MetaPackage.id).all()
	return render_template("modnames/list.html", modnames=modnames)


@bp.route("/modnames/<name>/")
def view(name):
	modname = MetaPackage.query.filter_by(name=name).first()
	if modname is None:
		abort(404)

	def get_dependers(optional: bool):
		return db.session.query(Package) \
			.select_from(MetaPackage) \
			.filter(MetaPackage.name==name) \
			.join(MetaPackage.dependencies) \
			.join(Dependency.depender) \
			.filter(Dependency.optional==optional, Package.state==PackageState.APPROVED) \
			.options(*package_tile_options()) \
			.all()

	def get_providers(type_: PackageType):
		return modname.packages \
			.filter_by(type=type_, state=PackageState.APPROVED) \
			.options(*package_tile_options()) \
			.all()

	# Popular mod names, like "default", have many dependers, so tiles are loaded in bulk
	dependers = get_dependers(False)
	optional_dependers = get_dependers(True)
	mod_providers = get_providers(PackageType.MOD)
	game_providers = get_providers(PackageType.GAME)
	review_summaries = Package.get_review_summaries(
			[x.id for x in dependers + optional_dependers + mod_providers + game_providers])

	similar_topics = ForumTopic.query \
		.filter_by(name=name) \
		.filter(~ db.exists().where(Package.forums == ForumTopic.topic_id)) \
		.order_by(db.asc(ForumTopic.name), db.asc(ForumTopic.title)) \
		.all()

	return render_template("modnames/view.html", modname=modname,
			mod_providers=mod_providers, game_providers=game_providers,
			dependers=dependers, optional_dependers=optional_dependers, review_summaries=review_summaries,
			similar_topics=similar_topics,
			noindex=len(dependers) + len(optional_dependers) < 2)
