"""Admin artifacts that hold secrets are owner-only, and the database password
never rides on a child process's command line.

- pre_dump's .pgdump and export's bundle carry every private scope (and, for the
  dump, the api_tokens hashes); they are created 0600 before anything is written.
- pg_dump / pg_restore get the password through PGPASSWORD and dbmate through
  DATABASE_URL, never argv, which any local user can read from /proc.
"""
import os
import pathlib
import stat
import subprocess
import sys

import pytest

from engraphy.admin import migrate, verify_restore

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits")

URL = "postgres://postgres:s3cret-pw@db.example:5432/engraphy?sslmode=disable"


def test_conninfo_and_env_moves_the_password_out_of_a_url():
    safe, env = migrate.libpq_conninfo_and_env(URL)
    assert "s3cret-pw" not in safe
    assert env["PGPASSWORD"] == "s3cret-pw"
    import psycopg
    parsed = psycopg.conninfo.conninfo_to_dict(safe)
    assert parsed["host"] == "db.example" and parsed["dbname"] == "engraphy"
    assert parsed["user"] == "postgres" and parsed["sslmode"] == "disable"


def test_conninfo_and_env_handles_keyword_form():
    safe, env = migrate.libpq_conninfo_and_env("host=h dbname=d user=u password='p w'")
    assert "p w" not in safe and env["PGPASSWORD"] == "p w"


def test_conninfo_without_password_is_unchanged(monkeypatch):
    monkeypatch.delenv("PGPASSWORD", raising=False)
    safe, env = migrate.libpq_conninfo_and_env("host=h dbname=d user=u")
    assert safe == "host=h dbname=d user=u"
    assert "PGPASSWORD" not in env


@posix_only
def test_create_private_file_is_owner_only_even_over_a_wider_file(tmp_path):
    p = tmp_path / "x"
    p.write_text("old")
    os.chmod(p, 0o644)
    migrate.create_private_file(p)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert p.read_text() == ""


@posix_only
def test_pre_dump_creates_a_private_file_and_keeps_the_password_off_argv(tmp_path, monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env") or {}
        seen["mode"] = stat.S_IMODE(pathlib.Path(argv[argv.index("--file") + 1]).stat().st_mode)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(migrate.shutil, "which", lambda _: "/usr/bin/pg_dump")
    monkeypatch.setattr(migrate.subprocess, "run", fake_run)
    migrate.pre_dump(URL, tmp_path)
    assert not any("s3cret-pw" in a for a in seen["argv"])
    assert seen["env"]["PGPASSWORD"] == "s3cret-pw"
    assert seen["mode"] == 0o600


def test_dbmate_up_passes_the_url_through_env(tmp_path, monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env") or {}
        return subprocess.CompletedProcess(argv, 0, "ok", "")

    monkeypatch.setattr(migrate.shutil, "which", lambda _: "/usr/bin/dbmate")
    monkeypatch.setattr(migrate.subprocess, "run", fake_run)
    migrate.dbmate_up(URL, tmp_path)
    assert not any("s3cret-pw" in a for a in seen["argv"])
    assert "--url" not in seen["argv"]
    assert seen["env"]["DATABASE_URL"] == URL


def test_restore_keeps_the_password_off_argv(tmp_path, monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"], seen["env"] = argv, kw.get("env") or {}
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(verify_restore.shutil, "which", lambda _: "/usr/bin/pg_restore")
    monkeypatch.setattr(verify_restore.subprocess, "run", fake_run)
    verify_restore._restore(tmp_path / "d.pgdump", URL)
    assert not any("s3cret-pw" in a for a in seen["argv"])
    assert seen["env"]["PGPASSWORD"] == "s3cret-pw"
