# ContentDB
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 rubenwardy <rw@rubenwardy>

import os
from dataclasses import asdict
from zipfile import ZipFile

import pytest

from sandboxed import git as git_utils
from sandboxed import sandbox
from sandboxed.errors import MaliciousContentError, TaskError
from sandboxed.luanticheck import ContentType, LuantiCheckError
from sandboxed.release import check_release_info, get_release_info
from sandboxed.sandbox import Result
from app.tests.unit.utils.test_git_hardening import commit_files, make_repo

MOD = {
	"mod.conf": "name = mymod\ntitle = My Mod\ndescription = Does things\ndepends = default, b\n"
			"optional_depends = c\nsupported_games = mtg, *\nunsupported_games = bad\n"
			"min_minetest_version = 5.4\n",
	"init.lua": "minetest.request_http_api()\n",
	"LICENSE.txt": "MIT",
	".cdb.json": '{"title": "From cdb"}',
	"locale/mymod.fr.tr": "# textdomain: mymod\nMy Mod=Mon Mod\nDoes things=Fait des choses\n",
	"locale/mymod.de.tr": "# textdomain: mymod\nMy Mod=Mein Mod\n",
	"locale/mymod.xx.tr": "# textdomain: mymod\nMy Mod=Ignored\n",
}

MODPACK = {
	"modpack.conf": "name = pack\n",
	"a/mod.conf": "name = a\ndepends = b\n",
	"a/depends.txt": "b\n",
	"a/init.lua": "",
	"b/mod.conf": "name = b\n",
	"b/init.lua": "minetest.request_insecure_environment()\n",
}


def make_dir(path, files):
	for name, content in files.items():
		(path / name).parent.mkdir(parents=True, exist_ok=True)
		(path / name).write_text(content)
	return str(path)


def read(path, expected_type=ContentType.MOD, isolate=True, **kwargs):
	return get_release_info(path, expected_type, allowed_languages={"fr", "de"}, fallback_title="Fallback",
			fallback_desc="Fallback desc", isolate=isolate, **kwargs)


@pytest.mark.parametrize("files, name", [
	(MOD, "mymod"),
	(MODPACK, None),
	({**MOD, ".cdb.json": "{bad", "locale/mymod.fr.tr": "My Mod=Mon Mod\n"}, "mymod"),
	({"mod.conf": "name = x\n", "init.lua": "", "description.txt": "old"}, "x"),
])
def test_same_in_sandbox(tmp_path, files, name):
	path = make_dir(tmp_path, files)
	assert read(path, isolate=True, name=name) == read(path, isolate=False, name=name)


def test_release_info(tmp_path):
	info = read(make_dir(tmp_path, MOD), name="mymod")
	assert info.type == "MOD"
	assert info.name == "mymod"
	assert info.mod_names == ["mymod"]
	assert info.depends == ["b", "default"]
	assert info.optional_depends == ["c"]
	assert info.legacy_error is None
	assert info.has_license
	assert info.min_version == "5.4"
	assert info.max_version is None
	assert info.supported_games == ["mtg", "*"]
	assert info.unsupported_games == ["bad"]
	assert info.languages == ["de", "fr"]
	assert sorted(info.translations) == [["de", "Mein Mod", None], ["fr", "Mon Mod", "Fait des choses"]]
	assert info.cdb_json == {"value": {"title": "From cdb"}}
	assert info.uses_http_api and not info.uses_insecure_env


def test_release_info_modpack(tmp_path):
	info = read(make_dir(tmp_path, MODPACK))
	assert info.type == "MODPACK"
	assert info.mod_names == ["a", "b"]
	assert info.depends == ["b"]
	assert "depends.txt" in info.legacy_error
	assert not info.has_license
	assert info.uses_insecure_env


def test_errors_kept_for_later(tmp_path):
	info = read(make_dir(tmp_path, {**MOD, ".cdb.json": "{bad", "locale/mymod.fr.tr": "My Mod=Mon Mod\n"}))
	assert info.cdb_json["error"].startswith("Expecting property name")
	assert "Missing `# textdomain: mymod`" in info.translations_error


@pytest.mark.parametrize("files, expected_type, match", [
	({"mod.conf": "name = bad name\n", "init.lua": ""}, ContentType.MOD, "Invalid base name"),
	({"mod.conf": "name = x\ndepends = a b\n", "init.lua": ""}, ContentType.MOD, "did you forget a comma"),
	({"game.conf": "name = g\n", "mods/x/init.lua": ""}, ContentType.MOD, "Expected a mod or modpack"),
])
def test_check_error_from_sandbox(tmp_path, files, expected_type, match):
	with pytest.raises(LuantiCheckError, match=match):
		read(make_dir(tmp_path, files), expected_type)


def test_sandbox_cant_see_outside(tmp_path):
	(tmp_path / "secret").write_text("x")
	path = make_dir(tmp_path / "pkg", {"mod.conf": "name = x\n", "init.lua": "dofile('../secret')"})
	os.symlink(tmp_path / "secret", tmp_path / "pkg" / "LICENSE.txt")
	assert read(path, isolate=False).has_license
	assert not read(path, isolate=True).has_license


@pytest.fixture
def good_info(tmp_path):
	return asdict(read(make_dir(tmp_path, MOD), isolate=False))


@pytest.mark.parametrize("key, value", [
	("type", "PLUGIN"),
	("name", 1),
	("mod_names", ["ok", "Bad"]),
	("mod_names", ["ok\n"]),
	("depends", "default"),
	("optional_depends", [None]),
	("supported_games", ["**"]),
	("unsupported_games", ["*"]),
	("has_license", 1),
	("languages", [1]),
	("translations", [["fr", "a"]]),
	("translations", [[None, "a", "b"]]),
	("cdb_json", {"error": 1}),
	("cdb_json", {"value": 1, "error": "x"}),
	("uses_http_api", "yes"),
])
def test_worker_checks_release_info(good_info, key, value):
	check_release_info(good_info)
	with pytest.raises(MaliciousContentError, match=f"bad {key}"):
		check_release_info({**good_info, key: value})


@pytest.mark.parametrize("data", [None, [], {}, {"extra": 1}])
def test_worker_checks_release_info_fields(good_info, data):
	if data == {"extra": 1}:
		data = {**good_info, **data}
	with pytest.raises(MaliciousContentError, match="wrong fields"):
		check_release_info(data)


@pytest.fixture
def repo(tmp_path):
	repo = make_repo(tmp_path / "repo")
	commit_files(repo, {"mod.conf": "name = pkg\n", "textures/a.png": b"\x89PNG", "big.txt": "x" * 100000,
			".gitattributes": "big.txt export-ignore\n"})
	return repo


def zip_contents(path):
	with ZipFile(path) as zf:
		return {info.filename: (info.date_time, info.external_attr, zf.read(info)) for info in zf.infolist()}


def test_archive_same_in_sandbox(tmp_path, repo):
	git_utils.archive_repo(repo.working_dir, "pkg", str(tmp_path / "a.zip"), 1 << 20, isolate=False)
	(tmp_path / "out").mkdir()
	git_utils.archive_repo(repo.working_dir, "pkg", str(tmp_path / "out" / "b.zip"), 1 << 20, isolate=True)
	contents = zip_contents(tmp_path / "out" / "b.zip")
	assert contents == zip_contents(tmp_path / "a.zip")
	assert sorted(contents) == ["pkg/.gitattributes", "pkg/init.lua", "pkg/mod.conf", "pkg/textures/a.png"]


def test_archive_error_from_sandbox(tmp_path, repo):
	(tmp_path / "out").mkdir()
	dest = tmp_path / "out" / "a.zip"
	with pytest.raises(TaskError, match="too large"):
		git_utils.archive_repo(repo.working_dir, "pkg", str(dest), 10, isolate=True)
	assert not dest.exists()


def evil_symlink(dest, secret):
	os.symlink(secret, dest)


def evil_hardlink(dest, secret):
	os.link(secret, dest)


def evil_outside_prefix(dest, secret):
	with ZipFile(dest, "w") as zf:
		zf.writestr("pkg/ok.txt", "")
		zf.writestr("other/x.txt", "")


def evil_traversal(dest, secret):
	with ZipFile(dest, "w") as zf:
		zf.writestr("pkg/../../x.txt", "")


def evil_not_zip(dest, secret):
	dest.write_text("not a zip")


def evil_missing(dest, secret):
	pass


@pytest.mark.parametrize("make_evil, match", [
	(evil_symlink, "not a regular file"),
	(evil_hardlink, "not a regular file"),
	(evil_outside_prefix, "outside pkg/"),
	(evil_traversal, "path traversal"),
	(evil_not_zip, "not valid"),
	(evil_missing, "missing"),
])
def test_worker_checks_archive(tmp_path, monkeypatch, make_evil, match):
	secret = tmp_path / "secret"
	secret.write_text("secret")
	dest = tmp_path / "a.zip"
	monkeypatch.setattr(sandbox, "run_python", lambda entry, args, box: make_evil(dest, secret))
	with pytest.raises(MaliciousContentError, match=match):
		git_utils.archive_repo(str(tmp_path), "pkg", str(dest), 1 << 20, isolate=True)
	assert not os.path.lexists(dest)
	assert secret.read_text() == "secret"


def test_head_commit(repo):
	assert git_utils.get_head_commit(repo.working_dir, isolate=True) == repo.head.commit.hexsha
	assert git_utils.get_head_commit(repo.working_dir, isolate=False) == repo.head.commit.hexsha


def test_head_commit_checked(repo, monkeypatch):
	monkeypatch.setattr(sandbox, "run", lambda *args, **kwargs: Result(0, b"../../x\n", b"", False, False))
	with pytest.raises(TaskError, match="Unexpected commit hash"):
		git_utils.get_head_commit(repo.working_dir, isolate=True)
