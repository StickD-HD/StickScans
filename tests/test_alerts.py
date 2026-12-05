"""Bandeau d'alertes de la bibliothèque (app/alerts.py, route /api/alerts)."""
import time

from app import alerts, site_guard
from app.routes import verifications


def _checks(db, results, source="site"):
    """results : liste de (ok, erreur) dans l'ordre chronologique."""
    run = db.start_check_run("auto", len(results))
    for ok, error in results:
        db.add_check_item(run, 1, "Série", 1.0, ok, [], error, source)
    db.finish_check_run(run, 1.0)


def test_aucune_alerte_par_defaut(db):
    assert verifications.get_alerts() == []


def test_pause_du_site(db):
    site_guard.record_block("HTTP 403")
    [alert] = alerts.current()
    assert alert["level"] == "error" and alert["action"] == "checks"
    assert "pause" in alert["text"]


def test_verifications_toutes_en_echec(db):
    _checks(db, [(True, None)] + [(False, "Page reçue (12 octets) sans titre de série : structure du site changée ?")] * 3)
    [alert] = alerts.current()
    assert alert["action"] == "checks" and "Les 3 dernières vérifications ont toutes échoué" in alert["text"]


def test_une_reussite_recente_suffit(db):
    _checks(db, [(False, "HTTP 500")] * 3 + [(True, None)])
    assert alerts.current() == []


def test_trop_peu_d_echecs(db):
    _checks(db, [(False, "HTTP 500")] * 2)
    assert alerts.current() == []


def test_fiches_introuvables_et_copies_ignorees(db):
    _checks(db, [(False, "HTTP 404 : fiche introuvable (adresse changée ?)")] * 4)
    _checks(db, [(False, "copie illisible")] * 4, source="cache")
    assert alerts.current() == []


def test_meme_alerte_meme_cle(db):
    _checks(db, [(False, "HTTP 500")] * 3)
    assert alerts.current()[0]["key"] == alerts.current()[0]["key"]


def test_jeton_anilist(db):
    now = time.time()
    assert alerts._anilist_alerts(now) == []  # pas de jeton : rien à signaler
    db.set_setting("anilist_token", "jeton")
    db.set_setting("anilist_token_expires", str(int(now + 60 * 86400)))
    assert alerts._anilist_alerts(now) == []
    db.set_setting("anilist_token_expires", str(int(now + 5 * 86400 + 60)))
    [soon] = alerts._anilist_alerts(now)
    assert soon["level"] == "warning" and "dans 5 jours" in soon["text"] and soon["action"] == "anilist"
    db.set_setting("anilist_token_expires", str(int(now - 1)))
    assert alerts._anilist_alerts(now)[0]["level"] == "error"
    db.set_setting("anilist_token_error", "Jeton refusé")
    assert "Jeton refusé" in alerts._anilist_alerts(now)[0]["text"]
