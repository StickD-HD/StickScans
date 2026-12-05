"""Correctifs de décembre 2026 : secrets hors des fichiers téléchargés, un seul chemin de base, lecture de l'état du
site sans réécriture, index des écrans Historique et Nouveautés, User-Agent honnête pour les couvertures."""
import asyncio
import sqlite3

from app import backup, covers, fetcher, site_guard
from app.routes import sauvegardes


def _settings_of(response) -> dict:
    """Réglages contenus dans le fichier envoyé (avant que la tâche de fond ne le supprime)."""
    with sqlite3.connect(response.path) as conn:
        return dict(conn.execute("SELECT key, value FROM app_settings"))


def _cleanup(response):
    asyncio.run(response.background())


def test_sauvegarde_telechargee_sans_jeton_anilist(db):
    db.set_setting("anilist_token", "secret-anilist")
    db.set_setting("anilist_user_name", "moi")
    name = backup.create_manual_backup().name

    response = sauvegardes.download_backup(name)
    try:
        settings = _settings_of(response)
        assert "anilist_token" not in settings
        assert settings["anilist_user_name"] == "moi"
        assert b"secret-anilist" not in open(response.path, "rb").read()
    finally:
        _cleanup(response)
    # La sauvegarde gardée sur le serveur, elle, est intacte (une restauration garde AniList connecté).
    with sqlite3.connect(backup.backup_path(name)) as conn:
        assert conn.execute("SELECT value FROM app_settings WHERE key = 'anilist_token'").fetchone() == ("secret-anilist",)


def test_base_telechargee_sans_jeton_anilist(db):
    db.set_setting("anilist_token", "secret-anilist")
    response = sauvegardes.download_database()
    try:
        assert "anilist_token" not in _settings_of(response)
        assert b"secret-anilist" not in open(response.path, "rb").read()
    finally:
        _cleanup(response)


def test_sauvegardes_a_cote_de_la_base_de_l_instance(db):
    path = backup.create_manual_backup()
    assert path.parent == db.DB_PATH.parent / "backups"


def test_lire_l_etat_du_site_ne_reecrit_pas_le_fichier(db):
    site_guard.record_success()
    state_file = site_guard.state_dir() / site_guard.STATE_FILE
    before = state_file.stat().st_mtime_ns
    content = state_file.read_bytes()
    site_guard.status()
    site_guard.history()
    assert state_file.stat().st_mtime_ns == before
    assert state_file.read_bytes() == content


def test_index_historique_et_nouveautes(db):
    with db.get_conn() as conn:
        plans = {
            "historique": conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM chapters WHERE read_at IS NOT NULL ORDER BY read_at DESC").fetchall(),
            "nouveautes": conn.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM chapters WHERE is_initial_fetch = 0 "
                "ORDER BY discovered_at DESC").fetchall(),
        }
    assert "idx_chapters_read_at" in str([tuple(r) for r in plans["historique"]])
    assert "idx_chapters_discovered" in str([tuple(r) for r in plans["nouveautes"]])


def test_couvertures_sous_le_user_agent_de_l_appli():
    assert covers.USER_AGENT == fetcher.USER_AGENT
    assert "Mozilla" not in covers.USER_AGENT
