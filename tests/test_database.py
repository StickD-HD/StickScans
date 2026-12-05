"""Chapitres, nouveautés, progression et historique (app/database.py)."""
from conftest import make_parsed, nolink_chapter, site_chapter


def _add_series(db, numbers, url="https://www.scan-manga.com/serie-test.html"):
    return db.insert_series(url, make_parsed([site_chapter(n) for n in numbers]))


def _chapters(db, series_id):
    return {c["number"]: c for c in db.get_chapters_for_series(series_id)}


def _history_numbers(db):
    return sorted(c["number"] for c in db.get_reading_history())


# --- Nouveaux chapitres ---

def test_ajout_sans_bruit(db):
    _add_series(db, [1, 2, 3])
    assert db.get_recent_updates() == []  # les chapitres trouvés à l'ajout ne sont pas des nouveautés


def test_nouveau_chapitre_avec_lien(db):
    sid = _add_series(db, [1, 2, 3])
    new = db.update_series_result(sid, make_parsed([site_chapter(n) for n in (1, 2, 3, 4)]))
    assert [c["number"] for c in new] == ["4"]
    assert [u["number"] for u in db.get_recent_updates()] == ["4"]


def test_chapitre_sans_lien_nouveau_seulement_au_dela_du_dernier_connu(db):
    sid = _add_series(db, [5, 6])
    db.update_series_result(sid, make_parsed([site_chapter(5), site_chapter(6)]))  # liste synchronisée
    new = db.update_series_result(sid, make_parsed([
        site_chapter(5), site_chapter(6),
        nolink_chapter(2),   # ancien chapitre qui apparaît : enregistré sans bruit
        nolink_chapter(7),   # au-delà du dernier connu : vraie nouveauté
    ]))
    assert [c["number"] for c in new] == ["7"]
    assert set(_chapters(db, sid)) == {"2", "5", "6", "7"}


def test_lien_de_lecture_qui_apparait_plus_tard(db):
    sid = db.insert_series("https://www.scan-manga.com/s.html", make_parsed([nolink_chapter(3)]))
    db.update_series_result(sid, make_parsed([site_chapter(3)]))
    chapter = _chapters(db, sid)["3"]
    assert chapter["link_type"] == "site" and chapter["url"]


# --- Lecture et historique ---

def test_premiere_lecture_seul_le_chapitre_atteint_entre_dans_l_historique(db):
    sid = _add_series(db, range(1, 11))
    db.mark_read_up_to(sid, 5.0)
    chapters = _chapters(db, sid)
    assert all(chapters[str(n)]["is_read"] for n in range(1, 6))
    assert not chapters["6"]["is_read"]
    assert _history_numbers(db) == ["5"]


def test_lecture_suivante_l_ecart_entre_dans_l_historique(db):
    sid = _add_series(db, range(1, 21))
    db.mark_read_up_to(sid, 5.0)
    db.mark_read_up_to(sid, 9.0)
    assert _history_numbers(db) == ["5", "6", "7", "8", "9"]


def test_rattrapage_de_plus_de_30_chapitres(db):
    sid = _add_series(db, range(1, 101))
    db.mark_read_up_to(sid, 1.0)
    db.mark_read_up_to(sid, 50.0)  # 49 chapitres d'un coup : rattrapage, pas une lecture
    assert _history_numbers(db) == ["1", "50"]
    assert db.get_series_by_id(sid)["unread_count"] == 50


def test_tout_marquer_lu_sans_historique(db):
    sid = _add_series(db, [1, 2, 3])
    db.mark_all_read(sid)
    assert db.get_series_by_id(sid)["unread_count"] == 0
    assert db.get_reading_history() == []


def test_alignement_anilist_sans_historique(db):
    sid = _add_series(db, [1, 2, 3, 4])
    assert db.mark_read_through(sid, 3.0) == 3
    assert db.get_series_by_id(sid)["unread_count"] == 1
    assert db.get_reading_history() == []


def test_retirer_de_l_historique_garde_le_chapitre_lu(db):
    sid = _add_series(db, [1, 2])
    db.mark_read_up_to(sid, 2.0)
    entry = db.get_reading_history()[0]
    db.remove_from_history([entry["chapter_id"]])
    assert db.get_reading_history() == []
    assert _chapters(db, sid)["2"]["is_read"] == 1


def test_reinitialiser_la_progression(db):
    sid = _add_series(db, [1, 2, 3])
    db.mark_read_up_to(sid, 3.0)
    db.mark_all_unread(sid)
    assert db.get_series_by_id(sid)["unread_count"] == 3
    assert db.get_reading_history() == []


def test_progression_anilist_est_le_plus_haut_chapitre_lu(db):
    sid = _add_series(db, [1, 2, 3])
    assert db.get_max_read_chapter_number(sid) is None
    db.set_chapter_read(_chapters(db, sid)["2"]["id"], True)
    assert db.get_max_read_chapter_number(sid) == 2


# --- Mise à niveau de la base (colonnes et migrations numérotées) ---

def _old_base(db):
    """Base telle que l'a laissée une version d'avant les migrations : numéro 0, colonnes de verrou présentes."""
    sid = _add_series(db, [1])
    with db.get_conn() as conn:
        conn.execute("ALTER TABLE series ADD COLUMN cover_locked INTEGER NOT NULL DEFAULT 0")
        conn.execute("ALTER TABLE series ADD COLUMN title_locked INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE series SET title = 'Titre manuel', title_locked = 1, cover_locked = 1 WHERE id = ?", (sid,))
        conn.execute("INSERT INTO chapters (series_id, number, number_float, url, link_type) "
                     "VALUES (?, '2', 2, 'https://www.webtoons.com/x', 'externe')", (sid,))
        conn.execute("PRAGMA user_version = 0")
    return sid


def test_base_ancienne_mise_a_niveau(db):
    sid = _old_base(db)
    db.init_db()
    with db.get_conn() as conn:
        assert db.schema_version(conn) == len(db.MIGRATIONS)
        assert not {"cover_locked", "title_locked"} & db._columns(conn, "series")
    assert _chapters(db, sid)["2"]["link_type"] == "aucun"
    # Plus aucun verrou : le titre du site s'applique à la vérification suivante.
    db.update_series_result(sid, make_parsed([site_chapter(1)], title="Titre du site"))
    assert db.get_series_by_id(sid)["title"] == "Titre du site"


def test_migrations_jouees_une_seule_fois(db, monkeypatch):
    calls = []
    monkeypatch.setattr(db, "MIGRATIONS", db.MIGRATIONS + (lambda conn: calls.append(1),))
    db.init_db()
    db.init_db()
    assert calls == [1]
    with db.get_conn() as conn:
        assert db.schema_version(conn) == len(db.MIGRATIONS)


def test_base_d_une_version_plus_recente_gardee(db):
    with db.get_conn() as conn:
        conn.execute("PRAGMA user_version = 999")
    db.init_db()
    with db.get_conn() as conn:
        assert db.schema_version(conn) == 999


def test_colonne_manquante_ajoutee(db):
    with db.get_conn() as conn:
        conn.execute("ALTER TABLE series DROP COLUMN reading_state")
    db.init_db()
    with db.get_conn() as conn:
        assert "reading_state" in db._columns(conn, "series")


def test_couverture_anilist_affichee(db):
    sid = _add_series(db, [1])
    db.set_series_anilist_data(sid, cover_url="https://s4.anilist.co/cover.jpg")
    assert db.get_series_by_id(sid)["cover_url"] == "https://s4.anilist.co/cover.jpg"


# --- Journal des vérifications ---

def test_verification_interrompue(db):
    run = db.start_check_run("auto", 3)
    db.finish_check_run(run, 12.0, status="interrompue")
    assert db.get_check_run(run)["status"] == "interrompue"


def test_verification_terminee_par_defaut(db):
    run = db.start_check_run("auto", 0)
    db.finish_check_run(run, 1.0)
    assert db.get_check_run(run)["status"] == "terminée"


# --- Réglages des mises à jour ---

def test_reglages_mises_a_jour(db):
    off = {"skip_unread": False, "skip_never_read": False, "skip_paused": False, "skip_planning": False,
           "skip_dropped": False}
    assert db.get_update_settings() == {"skip_completed": True, **off}
    db.set_update_settings({"skip_unread": True, "skip_paused": True, "skip_completed": None})
    assert db.get_update_settings() == {"skip_completed": True, **off, "skip_unread": True, "skip_paused": True}


def test_plateforme_et_popularite_enregistrees(db):
    sid = db.insert_series("https://www.scan-manga.com/p.html", make_parsed([site_chapter(1)], platform="Webtoons", popularity=245))
    db.update_series_result(sid, make_parsed([site_chapter(1)], platform="Webtoons", popularity=250, team="Poséidon Scans"))
    s = db.get_series_by_id(sid)
    assert (s["platform"], s["popularity"], s["team"]) == ("Webtoons", 250, "Poséidon Scans")


def test_pages_sans_trou_ni_doublon(db):
    """Beaucoup d'entrées à la même seconde (lecture de plusieurs chapitres d'un coup) : les pages s'enchaînent sans
    sauter ni répéter d'entrée, grâce au tri stable."""
    sid = db.insert_series("https://www.scan-manga.com/longue.html", make_parsed([site_chapter(n) for n in range(1, 251)]))
    with db.get_conn() as conn:
        conn.execute("UPDATE chapters SET read_at = '2026-11-21 10:00:00', is_initial_fetch = 0, "
                     "discovered_at = '2026-11-20 08:00:00' WHERE series_id = ?", (sid,))
    for fetch, total in ((db.get_reading_history, 250), (db.get_recent_updates, 250)):
        seen = []
        for offset in range(0, 300, 70):
            seen += [c["chapter_id"] for c in fetch(limit=70, offset=offset)]
        assert len(seen) == total and len(set(seen)) == total
