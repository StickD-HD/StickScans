"""
Accès à la base SQLite.
- series                  : infos générales + métadonnées scrapées + miroir local AniList
- chapters                : un enregistrement par chapitre, statut lu/non-lu, date de lecture, date de découverte
- genres / series_genres  : genres du site (utilisés comme filtre)
- categories / series_categories : catégories créées par l'utilisateur (façon playlists)
- app_settings            : paramètres clé/valeur (jeton AniList, format de note, etc.)
"""
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .parse_series import LINK_RANK, number_to_float

DB_PATH = Path(__file__).parent.parent / "data" / "manhwa.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS series (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    url TEXT NOT NULL UNIQUE,
    title TEXT,
    cover_url TEXT,
    status TEXT,
    last_chapter_number TEXT,
    last_chapter_url TEXT,
    added_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_checked_at TEXT,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS chapters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    number TEXT NOT NULL,
    number_float REAL NOT NULL,
    url TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0,
    discovered_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(series_id, number)
);

CREATE TABLE IF NOT EXISTS genres (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS series_genres (
    series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    genre_id INTEGER NOT NULL REFERENCES genres(id) ON DELETE CASCADE,
    PRIMARY KEY (series_id, genre_id)
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    position INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS series_categories (
    series_id INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    PRIMARY KEY (series_id, category_id)
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS check_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    duration_seconds REAL,
    trigger TEXT NOT NULL DEFAULT 'auto',
    status TEXT NOT NULL DEFAULT 'en cours',
    total INTEGER NOT NULL DEFAULT 0,
    ok_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    new_chapters INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS check_run_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES check_runs(id) ON DELETE CASCADE,
    series_id INTEGER,
    series_title TEXT,
    duration_seconds REAL,
    ok INTEGER NOT NULL DEFAULT 1,
    new_chapters TEXT,
    error TEXT,
    source TEXT NOT NULL DEFAULT 'site'
);
CREATE INDEX IF NOT EXISTS idx_check_run_items_run ON check_run_items(run_id);
"""

NEW_SERIES_COLUMNS = {
    "chapter_list_synced": "INTEGER NOT NULL DEFAULT 0",
    "synopsis": "TEXT",
    "author": "TEXT",
    "year": "TEXT",
    "editor": "TEXT",
    "team": "TEXT",
    "popularity": "INTEGER",
    "category": "TEXT",
    "alt_names": "TEXT",
    "anilist_id": "INTEGER",
    "anilist_title": "TEXT",
    "anilist_last_error": "TEXT",
    "anilist_status": "TEXT",
    "anilist_progress": "INTEGER",
    "anilist_score": "REAL",
    "anilist_start_date": "TEXT",
    "anilist_end_date": "TEXT",
    "anilist_cover_url": "TEXT",
    "anilist_notes": "TEXT",
    "platform": "TEXT",        # plateforme officielle qui publie la série (ex. Webtoons)
    "main_team": "TEXT",       # team qui a publié le dernier chapitre (la team principale)
    "missing_since": "TEXT",   # fiche introuvable sur le site depuis cette date (UTC) ; vide = page trouvée
    "next_check_at": "TEXT",   # prochaine vérification automatique (UTC) ; vide = dès que possible
    "check_reason": "TEXT",    # raison de cet intervalle (voir schedule.REASONS)
    "reading_state": "TEXT",   # état de lecture choisi à la main (sinon calculé : voir reading_state)
}

NEW_CHAPTERS_COLUMNS = {
    "read_at": "TEXT",
    "is_initial_fetch": "INTEGER NOT NULL DEFAULT 0",
    "link_type": "TEXT NOT NULL DEFAULT 'site'",
}

NEW_CHECK_ITEMS_COLUMNS = {
    "source": "TEXT NOT NULL DEFAULT 'site'",  # site, copie d'une autre instance (cache) ou pause du site
}


@contextmanager
def get_conn():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15.0)  # attend jusqu'à 15 s qu'une autre écriture se termine
    conn.row_factory = sqlite3.Row
    # WAL : les lectures (l'interface) ne bloquent pas les écritures (les vérifications), et inversement.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# --- Mise à niveau de la base ---
#
# Deux mécanismes :
# 1. Colonnes : toute colonne absente (base ancienne, import, restauration) est ajoutée à chaque démarrage. Il suffit
#    d'en déclarer une nouvelle dans NEW_*_COLUMNS ci-dessus.
# 2. Migrations numérotées : ce qui ne doit se faire qu'UNE fois (corriger des données, retirer une colonne, créer un
#    index). Le numéro de la dernière migration appliquée est gardé dans la base (PRAGMA user_version). Pour en ajouter
#    une : nouvelle fonction en fin de MIGRATIONS, jamais modifier ni retirer une migration existante.


def _columns(conn, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_missing_columns(conn):
    for table, columns in (("series", NEW_SERIES_COLUMNS), ("chapters", NEW_CHAPTERS_COLUMNS),
                           ("check_run_items", NEW_CHECK_ITEMS_COLUMNS)):
        existing = _columns(conn, table)
        for col, coltype in columns.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {coltype}")
                if table == "chapters" and col == "is_initial_fetch":
                    # Colonne apparue après le premier import : les chapitres déjà là ne sont pas des nouveautés.
                    conn.execute("UPDATE chapters SET is_initial_fetch = 1")


def _m1_liens_externes(conn):
    """Les liens vers les plateformes officielles ne sont pas conservés : ces chapitres n'ont « pas de lien »."""
    conn.execute("UPDATE chapters SET link_type = 'aucun', url = '' WHERE link_type = 'externe'")


def _m2_sans_verrous(conn):
    """Titre et couverture modifiables à la main : fonction retirée. Les colonnes de verrou disparaissent ; les séries
    reprennent le titre et la couverture du site (ou d'AniList) dès leur prochaine vérification."""
    existing = _columns(conn, "series")
    for col in ("cover_locked", "title_locked"):
        if col in existing:
            conn.execute(f"ALTER TABLE series DROP COLUMN {col}")


def _m3_index_historique_nouveautes(conn):
    """Écrans Historique (read_at) et Nouveautés (discovered_at hors premier import)."""
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chapters_read_at ON chapters(read_at) WHERE read_at IS NOT NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_chapters_discovered ON chapters(discovered_at) "
                 "WHERE is_initial_fetch = 0")


MIGRATIONS = (_m1_liens_externes, _m2_sans_verrous, _m3_index_historique_nouveautes)


def schema_version(conn) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def init_db():
    with get_conn() as conn:
        conn.executescript(SCHEMA)
        _add_missing_columns(conn)
        version = schema_version(conn)
        # Une base venue d'une version plus récente de l'appli (retour en arrière) garde son numéro : rien n'est rejoué.
        for number, migrate in enumerate(MIGRATIONS, start=1):
            if number > version:
                migrate(conn)
                conn.execute(f"PRAGMA user_version = {number}")


# --- Journal des vérifications (durées, erreurs) ---

CHECK_LOG_RETENTION_DAYS = 30


def start_check_run(trigger: str, total: int) -> int:
    with get_conn() as conn:
        cur = conn.execute("INSERT INTO check_runs (trigger, total) VALUES (?, ?)", (trigger, total))
        return cur.lastrowid


def add_check_item(run_id: int, series_id: int, title: str | None, duration: float, ok: bool,
                   new_chapters: list[str], error: str | None, source: str = "site"):
    with get_conn() as conn:
        conn.execute(
            """
            INSERT INTO check_run_items (run_id, series_id, series_title, duration_seconds, ok, new_chapters, error, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (run_id, series_id, title, round(duration, 2), 1 if ok else 0, ", ".join(new_chapters) or None, error, source),
        )


def finish_check_run(run_id: int, duration: float, status: str = "terminée"):
    """status : « terminée », ou « interrompue » quand le site a refusé les requêtes en cours de route."""
    with get_conn() as conn:
        counts = conn.execute(
            """
            SELECT COALESCE(SUM(ok), 0) AS ok_count, COUNT(*) - COALESCE(SUM(ok), 0) AS error_count
            FROM check_run_items WHERE run_id = ?
            """,
            (run_id,),
        ).fetchone()
        new_total = sum(
            len(r["new_chapters"].split(", "))
            for r in conn.execute("SELECT new_chapters FROM check_run_items WHERE run_id = ? AND new_chapters IS NOT NULL", (run_id,))
        )
        conn.execute(
            """
            UPDATE check_runs
            SET finished_at = datetime('now'), duration_seconds = ?, status = ?,
                ok_count = ?, error_count = ?, new_chapters = ?
            WHERE id = ?
            """,
            (round(duration, 1), status, counts["ok_count"], counts["error_count"], new_total, run_id),
        )
        conn.execute(
            f"DELETE FROM check_runs WHERE started_at < datetime('now', '-{CHECK_LOG_RETENTION_DAYS} days')"
        )


def close_stale_check_runs():
    """Au démarrage : une vérification restée 'en cours' a été coupée par un redémarrage."""
    with get_conn() as conn:
        conn.execute("UPDATE check_runs SET status = 'interrompue' WHERE status = 'en cours'")


def list_check_runs(limit: int = 60) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM check_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]


def get_check_run(run_id: int) -> dict | None:
    with get_conn() as conn:
        run = conn.execute("SELECT * FROM check_runs WHERE id = ?", (run_id,)).fetchone()
        if not run:
            return None
        items = conn.execute(
            "SELECT * FROM check_run_items WHERE run_id = ? ORDER BY duration_seconds DESC", (run_id,)
        ).fetchall()
        return {**dict(run), "items": [dict(i) for i in items]}


def get_recent_check_errors(days: int = 7, limit: int = 30) -> list[dict]:
    """Erreurs des séries (page introuvable, illisible, réseau...) sur les derniers jours, les plus récentes d'abord.
    Les pauses du site n'en font pas partie : ce ne sont pas des erreurs des séries."""
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT i.series_id, i.series_title, i.error, r.started_at
            FROM check_run_items i JOIN check_runs r ON r.id = i.run_id
            WHERE i.ok = 0 AND i.source != 'pause' AND r.started_at >= datetime('now', ?)
            ORDER BY i.id DESC LIMIT ?
            """,
            (f"-{int(days)} days", limit),
        ).fetchall()
        return [dict(r) for r in rows]


# --- Genres (filtre, alimenté par le scraping) ---

def _upsert_genres(conn, series_id: int, genre_names: list[str]):
    conn.execute("DELETE FROM series_genres WHERE series_id = ?", (series_id,))
    for name in genre_names:
        name = name.strip()
        if not name:
            continue
        conn.execute("INSERT OR IGNORE INTO genres (name) VALUES (?)", (name,))
        genre_id = conn.execute("SELECT id FROM genres WHERE name = ?", (name,)).fetchone()[0]
        conn.execute(
            "INSERT OR IGNORE INTO series_genres (series_id, genre_id) VALUES (?, ?)",
            (series_id, genre_id),
        )


def get_all_genres() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT g.name FROM genres g
            JOIN series_genres sg ON sg.genre_id = g.id
            GROUP BY g.id
            ORDER BY g.name
            """
        ).fetchall()
        return [r["name"] for r in rows]


def get_genres_for_series(series_id: int) -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT g.name FROM genres g
            JOIN series_genres sg ON sg.genre_id = g.id
            WHERE sg.series_id = ?
            ORDER BY g.name
            """,
            (series_id,),
        ).fetchall()
        return [r["name"] for r in rows]


def get_all_statuses() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT status FROM series WHERE status IS NOT NULL AND status != '' ORDER BY status"
        ).fetchall()
        return [r["status"] for r in rows]


# --- Catégories (créées par l'utilisateur, façon playlists) ---

def get_all_categories() -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM categories ORDER BY position, id").fetchall()
        return [dict(r) for r in rows]


def create_category(name: str) -> int:
    with get_conn() as conn:
        max_pos = conn.execute("SELECT COALESCE(MAX(position), -1) FROM categories").fetchone()[0]
        cur = conn.execute("INSERT INTO categories (name, position) VALUES (?, ?)", (name, max_pos + 1))
        return cur.lastrowid


def rename_category(category_id: int, name: str):
    with get_conn() as conn:
        conn.execute("UPDATE categories SET name = ? WHERE id = ?", (name, category_id))


def delete_category(category_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))


def get_categories_for_series(series_id: int) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT c.* FROM categories c
            JOIN series_categories sc ON sc.category_id = c.id
            WHERE sc.series_id = ?
            ORDER BY c.position, c.id
            """,
            (series_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def add_series_to_category(series_id: int, category_id: int):
    with get_conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO series_categories (series_id, category_id) VALUES (?, ?)",
            (series_id, category_id),
        )


def get_category_series_ids(category_id: int) -> set[int]:
    with get_conn() as conn:
        rows = conn.execute("SELECT series_id FROM series_categories WHERE category_id = ?", (category_id,)).fetchall()
        return {r["series_id"] for r in rows}


def remove_series_from_category(series_id: int, category_id: int):
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM series_categories WHERE series_id = ? AND category_id = ?",
            (series_id, category_id),
        )


# --- Séries ---

# État de lecture d'une série, simple à suivre :
# - choisi à la main (colonne reading_state) : il l'emporte ;
# - sinon, pour une série liée à AniList en pause / abandonnée / terminée là-bas : ce statut AniList ;
# - sinon, déduit de ta lecture : rien lu = à lire ; des chapitres restent = en cours ; tout lu = terminé si la série
#   est finie sur le site, en cours sinon (tu es à jour, la suite arrivera).
READING_STATES = ("reading", "planning", "paused", "completed", "dropped")
ANILIST_TO_STATE = {"PAUSED": "paused", "DROPPED": "dropped", "COMPLETED": "completed"}
FINISHED_SITE_STATUSES = {"terminé", "terminée", "completed", "fini", "achevé"}


def auto_reading_state(series: dict) -> str:
    total = series.get("total_chapters") or 0
    unread = series.get("unread_count") or 0
    if total == 0 or unread == total:
        return "planning"
    if unread > 0:
        return "reading"
    return "completed" if (series.get("status") or "").strip().lower() in FINISHED_SITE_STATUSES else "reading"


def reading_state(series: dict) -> str:
    if series.get("reading_state") in READING_STATES:
        return series["reading_state"]
    if series.get("anilist_id") and series.get("anilist_status") in ANILIST_TO_STATE:
        return ANILIST_TO_STATE[series["anilist_status"]]
    return auto_reading_state(series)


def set_reading_state(series_id: int, state: str | None):
    """state=None : revient au calcul automatique."""
    if state is not None and state not in READING_STATES:
        raise ValueError(state)
    with get_conn() as conn:
        conn.execute("UPDATE series SET reading_state = ? WHERE id = ?", (state, series_id))


def resume_reading_state(series_id: int):
    """Tu lis un chapitre d'une série « à lire », « en pause » ou « abandonnée » : le choix manuel s'efface, la série
    repasse en automatique (donc en cours)."""
    with get_conn() as conn:
        conn.execute("UPDATE series SET reading_state = NULL WHERE id = ? AND reading_state IN ('planning', 'paused', 'dropped')",
                     (series_id,))


def _apply_display_cover(series: dict) -> dict:
    """Couverture affichée : celle d'AniList quand la série y est liée, sinon celle du site."""
    if series.get("anilist_cover_url"):
        series["cover_url"] = series["anilist_cover_url"]
    series["cover_url"] = _local_cover(series.get("cover_url"))
    if "unread_count" in series:
        series["state"] = reading_state(series)
        series["auto_state"] = auto_reading_state(series)
    return series


def _local_cover(url):
    """Couverture servie par le serveur (petite copie) quand elle est en cache, sinon l'adresse d'origine."""
    from . import covers
    return covers.local_url(url)


ANILIST_STATUSES = ("CURRENT", "PLANNING", "COMPLETED", "PAUSED", "DROPPED", "REPEATING")


def get_all_series(sort: str = "last_checked_at", hide_fully_read: bool = False,
                    genre: str | None = None, status: str | None = None,
                    search: str | None = None, category_id: int | None = None,
                    anilist: str | None = None) -> list[dict]:
    order_map = {
        # Trie par date du dernier chapitre réellement découvert après l'ajout
        # (pas juste "dernière vérification", qui bouge pour toutes les séries à chaque passage).
        "last_checked_at": "COALESCE(MAX(CASE WHEN c.is_initial_fetch = 0 THEN c.discovered_at END), s.added_at) DESC",
        "title": "s.title COLLATE NOCASE ASC",
        "popularity": "s.popularity DESC",
        "year": "s.year DESC",
        "added_at": "s.added_at DESC",
    }
    order_clause = order_map.get(sort, "s.last_checked_at DESC")

    conditions = []
    params: list = []
    if status:
        conditions.append("s.status = ?")
        params.append(status)
    if search:
        conditions.append("(s.title LIKE ? OR s.alt_names LIKE ?)")
        params.extend([f"%{search}%", f"%{search}%"])
    if genre:
        conditions.append(
            "s.id IN (SELECT sg.series_id FROM series_genres sg JOIN genres g ON g.id = sg.genre_id WHERE g.name = ?)"
        )
        params.append(genre)
    if category_id:
        conditions.append("s.id IN (SELECT series_id FROM series_categories WHERE category_id = ?)")
        params.append(category_id)
    # Suivi AniList : « linked » (liée), « unlinked » (pas liée) ou un statut AniList (CURRENT, COMPLETED…).
    if anilist == "linked":
        conditions.append("s.anilist_id IS NOT NULL")
    elif anilist == "unlinked":
        conditions.append("s.anilist_id IS NULL")
    elif anilist in ANILIST_STATUSES:
        conditions.append("s.anilist_id IS NOT NULL AND s.anilist_status = ?")
        params.append(anilist)

    where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    having_clause = "HAVING unread_count > 0" if hide_fully_read else ""

    query = f"""
        SELECT s.*,
               COUNT(c.id) AS total_chapters,
               COALESCE(SUM(CASE WHEN c.is_read = 0 THEN 1 ELSE 0 END), 0) AS unread_count
        FROM series s
        LEFT JOIN chapters c ON c.series_id = s.id
        {where_clause}
        GROUP BY s.id
        {having_clause}
        ORDER BY {order_clause}
    """
    with get_conn() as conn:
        rows = conn.execute(query, params).fetchall()
        return [_apply_display_cover(dict(r)) for r in rows]


def get_series_by_id(series_id: int) -> dict | None:
    with get_conn() as conn:
        row = conn.execute(
            """
            SELECT s.*,
                   COUNT(c.id) AS total_chapters,
                   COALESCE(SUM(CASE WHEN c.is_read = 0 THEN 1 ELSE 0 END), 0) AS unread_count
            FROM series s
            LEFT JOIN chapters c ON c.series_id = s.id
            WHERE s.id = ?
            GROUP BY s.id
            """,
            (series_id,),
        ).fetchone()
        if not row:
            return None
        result = _apply_display_cover(dict(row))
    result["genres"] = get_genres_for_series(series_id)
    result["categories"] = get_categories_for_series(series_id)
    return result


def get_series_by_url(url: str) -> dict | None:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM series WHERE url = ?", (url,)).fetchone()
        return dict(row) if row else None


def insert_series(url: str, parsed: dict) -> int:
    alt_names_str = ", ".join(parsed.get("alt_names") or []) or None
    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO series (url, title, alt_names, cover_url, status, last_chapter_number, last_chapter_url,
                                 synopsis, author, year, editor, team, platform, main_team, popularity, category,
                                 last_checked_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
            """,
            (
                url, parsed.get("title"), alt_names_str, parsed.get("cover_url"), parsed.get("status"),
                parsed.get("last_chapter_number"), parsed.get("last_chapter_url"),
                parsed.get("synopsis"), parsed.get("author"), parsed.get("year"),
                parsed.get("editor"), parsed.get("team"), parsed.get("platform"), parsed.get("main_team"),
                parsed.get("popularity"), parsed.get("category"),
            ),
        )
        series_id = cur.lastrowid
        _upsert_genres(conn, series_id, parsed.get("genres") or [])
        _upsert_chapters(conn, series_id, parsed.get("chapters") or [], is_initial=True)
        return series_id


def update_series_result(series_id: int, parsed: dict) -> list[dict]:
    alt_names_str = ", ".join(parsed.get("alt_names") or []) or None
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE series
            SET title = ?, cover_url = ?, status = ?, last_chapter_number = ?, last_chapter_url = ?, alt_names = ?,
                synopsis = ?, author = ?, year = ?, editor = ?, team = ?, platform = ?, main_team = ?,
                popularity = ?, category = ?, last_checked_at = datetime('now'), last_error = NULL,
                missing_since = NULL
            WHERE id = ?
            """,
            (
                parsed.get("title"), parsed.get("cover_url"), parsed.get("status"), parsed.get("last_chapter_number"),
                parsed.get("last_chapter_url"), alt_names_str, parsed.get("synopsis"), parsed.get("author"),
                parsed.get("year"), parsed.get("editor"), parsed.get("team"), parsed.get("platform"),
                parsed.get("main_team"), parsed.get("popularity"), parsed.get("category"), series_id,
            ),
        )

        _upsert_genres(conn, series_id, parsed.get("genres") or [])
        return _upsert_chapters(conn, series_id, parsed.get("chapters") or [], is_initial=False)


def _upsert_chapters(conn, series_id: int, chapters: list[dict], is_initial: bool = False) -> list[dict]:
    """Enregistre les chapitres vus sur la page et renvoie ceux qui sont VRAIMENT nouveaux.

    Un chapitre avec lien de lecture scan-manga est nouveau dès qu'il apparaît (comportement d'origine).
    Un chapitre sans lien de lecture scan-manga n'est nouveau que s'il dépasse le
    dernier chapitre connu ; les anciens chapitres qui apparaissent d'un coup (premier import de la
    liste complète) sont enregistrés sans bruit, pour ne pas inonder les Nouveautés.
    """
    row = conn.execute("SELECT chapter_list_synced FROM series WHERE id = ?", (series_id,)).fetchone()
    already_synced = bool(row["chapter_list_synced"]) if row else False
    stored = {
        r["number"]: (r["link_type"] or "site", r["url"] or "")
        for r in conn.execute("SELECT number, link_type, url FROM chapters WHERE series_id = ?", (series_id,))
    }
    frontier = conn.execute("SELECT MAX(number_float) FROM chapters WHERE series_id = ?", (series_id,)).fetchone()[0]

    new_chapters = []
    for chap in chapters:
        number = chap["number"]
        url = chap.get("url") or ""
        link_type = chap.get("link_type") or ("site" if url else "aucun")
        number_float = number_to_float(number)

        if number in stored:
            old_type, old_url = stored[number]
            # Un lien de meilleure qualité est apparu (ex. le chapitre devient lisible sur scan-manga), ou le lien de
            # lecture a changé d'adresse (série déplacée sur le site) : on garde le nouveau. L'état lu/non lu reste.
            better = LINK_RANK.get(link_type, 0) > LINK_RANK.get(old_type, 0)
            moved = link_type == old_type == "site" and url and url != old_url
            if better or moved:
                conn.execute(
                    "UPDATE chapters SET url = ?, link_type = ? WHERE series_id = ? AND number = ?",
                    (url, link_type, series_id, number),
                )
            continue

        silent = is_initial
        if not is_initial and link_type != "site":
            silent = (not already_synced) or frontier is None or number_float <= frontier
        cur = conn.execute(
            "INSERT OR IGNORE INTO chapters (series_id, number, number_float, url, link_type, is_initial_fetch) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (series_id, number, number_float, url, link_type, 1 if silent else 0),
        )
        if cur.rowcount > 0 and not silent:
            new_chapters.append({"number": number, "url": url})

    conn.execute("UPDATE series SET chapter_list_synced = 1 WHERE id = ?", (series_id,))
    return new_chapters


def set_series_missing(series_id: int):
    """La fiche est introuvable : on note depuis quand (la date de la première fois est gardée)."""
    with get_conn() as conn:
        conn.execute("UPDATE series SET missing_since = COALESCE(missing_since, datetime('now')) WHERE id = ?", (series_id,))


def update_series_url(series_id: int, url: str):
    """Nouvelle adresse de la fiche. sqlite3.IntegrityError si une autre série a déjà cette adresse."""
    with get_conn() as conn:
        conn.execute("UPDATE series SET url = ? WHERE id = ?", (url, series_id))


def update_series_error(series_id: int, error: str):
    with get_conn() as conn:
        conn.execute(
            "UPDATE series SET last_checked_at = datetime('now'), last_error = ? WHERE id = ?",
            (error, series_id),
        )


def delete_series(series_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM series WHERE id = ?", (series_id,))


# --- Chapitres ---

def get_chapters_for_series(series_id: int) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM chapters WHERE series_id = ? ORDER BY number_float DESC",
            (series_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def set_chapter_read(chapter_id: int, is_read: bool):
    with get_conn() as conn:
        if is_read:
            conn.execute(
                "UPDATE chapters SET is_read = 1, read_at = COALESCE(read_at, datetime('now')) WHERE id = ?",
                (chapter_id,),
            )
        else:
            conn.execute("UPDATE chapters SET is_read = 0, read_at = NULL WHERE id = ?", (chapter_id,))


def set_chapters_read(chapter_ids: list[int], is_read: bool):
    if not chapter_ids:
        return
    with get_conn() as conn:
        placeholders = ",".join("?" for _ in chapter_ids)
        if is_read:
            conn.execute(
                f"UPDATE chapters SET is_read = 1, read_at = COALESCE(read_at, datetime('now')) WHERE id IN ({placeholders})",
                chapter_ids,
            )
        else:
            conn.execute(
                f"UPDATE chapters SET is_read = 0, read_at = NULL WHERE id IN ({placeholders})",
                chapter_ids,
            )


# Au-delà de ce nombre de chapitres d'un coup, c'est un rattrapage et non une lecture : seul le dernier
# chapitre entre alors dans l'historique (sinon les statistiques de lecture seraient faussées).
HISTORY_GAP_MAX = 30


def mark_read_up_to(series_id: int, number_float: float):
    """Marque comme lus tous les chapitres jusqu'à number_float inclus.

    Historique : si la série avait déjà des chapitres lus, tous ceux qui séparent la dernière lecture du
    chapitre atteint y entrent (ex. 6 à 12 après avoir lu jusqu'au 5). Sans lecture antérieure, ou pour un
    écart de plus de HISTORY_GAP_MAX chapitres (rattrapage), seul le chapitre atteint y est noté."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT MAX(number_float) AS m FROM chapters WHERE series_id = ? AND is_read = 1", (series_id,)
        ).fetchone()
        previous_max = row["m"] if row else None
        gap_ids = []
        if previous_max is not None:
            gap_ids = [
                r["id"] for r in conn.execute(
                    "SELECT id FROM chapters WHERE series_id = ? AND is_read = 0 "
                    "AND number_float > ? AND number_float <= ?",
                    (series_id, previous_max, number_float),
                )
            ]
            if len(gap_ids) > HISTORY_GAP_MAX:
                gap_ids = []
        # Chapitres précédents : marqués lus (pour la progression), sans entrée dans l'historique...
        conn.execute(
            "UPDATE chapters SET is_read = 1 WHERE series_id = ? AND number_float < ?",
            (series_id, number_float),
        )
        # ... sauf le chapitre atteint, toujours noté dans l'historique...
        conn.execute(
            """
            UPDATE chapters
            SET is_read = 1, read_at = COALESCE(read_at, datetime('now'))
            WHERE series_id = ? AND number_float = ?
            """,
            (series_id, number_float),
        )
        # ... et ceux de l'écart avec la dernière lecture.
        if gap_ids:
            placeholders = ",".join("?" for _ in gap_ids)
            conn.execute(
                f"UPDATE chapters SET read_at = COALESCE(read_at, datetime('now')) WHERE id IN ({placeholders})",
                gap_ids,
            )


def mark_read_through(series_id: int, number_float: float) -> int:
    """Marque comme lus, SANS toucher à l'historique, tous les chapitres jusqu'à number_float inclus
    (alignement sur AniList : ce ne sont pas des lectures faites aujourd'hui). Renvoie le nombre de chapitres changés."""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE chapters SET is_read = 1 WHERE series_id = ? AND is_read = 0 AND number_float <= ?",
            (series_id, number_float),
        )
        return cur.rowcount


def mark_all_read(series_id: int):
    with get_conn() as conn:
        # "Tout marquer comme lu" = rattrapage : pas d'entrées dans l'historique.
        conn.execute("UPDATE chapters SET is_read = 1 WHERE series_id = ?", (series_id,))


def mark_all_unread(series_id: int) -> int:
    """Réinitialise la progression : tous les chapitres redeviennent non lus et quittent l'historique
    (comme « marquer non lu » sur un chapitre). Renvoie le nombre de chapitres concernés."""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE chapters SET is_read = 0, read_at = NULL WHERE series_id = ? AND (is_read = 1 OR read_at IS NOT NULL)",
            (series_id,),
        )
        return cur.rowcount


# --- Mises à jour / Historique ---

def get_recent_updates(limit: int = 100, offset: int = 0) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT c.id AS chapter_id, c.number, c.number_float, c.url, c.discovered_at,
                   s.id AS series_id, s.title AS series_title, COALESCE(NULLIF(s.anilist_cover_url, ''), s.cover_url) AS series_cover
            FROM chapters c
            JOIN series s ON s.id = c.series_id
            WHERE c.is_initial_fetch = 0
            ORDER BY c.discovered_at DESC, c.number_float DESC, c.id DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
        return [{**dict(r), "series_cover": _local_cover(r["series_cover"])} for r in rows]


def get_reading_history(limit: int = 200, offset: int = 0) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT c.id AS chapter_id, c.number, c.number_float, c.url, c.read_at,
                   s.id AS series_id, s.title AS series_title, COALESCE(NULLIF(s.anilist_cover_url, ''), s.cover_url) AS series_cover
            FROM chapters c
            JOIN series s ON s.id = c.series_id
            WHERE c.read_at IS NOT NULL
            ORDER BY c.read_at DESC, c.number_float DESC, c.id DESC
            LIMIT ? OFFSET ?
            """,
            (limit, offset),
        ).fetchall()
        return [{**dict(r), "series_cover": _local_cover(r["series_cover"])} for r in rows]


def remove_from_history(chapter_ids: list[int]):
    """Retire des entrées de l'historique. Les chapitres restent marqués comme lus."""
    if not chapter_ids:
        return
    with get_conn() as conn:
        placeholders = ",".join("?" for _ in chapter_ids)
        conn.execute(f"UPDATE chapters SET read_at = NULL WHERE id IN ({placeholders})", chapter_ids)


def clear_reading_history():
    with get_conn() as conn:
        conn.execute("UPDATE chapters SET read_at = NULL WHERE read_at IS NOT NULL")


def get_reading_stats(tz_offset_minutes: int = 0) -> dict:
    # tz_offset_minutes : décalage de l'utilisateur par rapport à UTC (Paris en été : +120),
    # pour que les "jours" correspondent à ses vraies journées.
    with get_conn() as conn:
        modifier = f"{tz_offset_minutes:+d} minutes"
        day_rows = conn.execute(
            "SELECT date(read_at, ?) AS d, COUNT(*) AS n FROM chapters WHERE read_at IS NOT NULL GROUP BY d",
            (modifier,),
        ).fetchall()
        per_day = {r["d"]: r["n"] for r in day_rows}
        today = (datetime.now(UTC) + timedelta(minutes=tz_offset_minutes)).date()
        last_7_days = [
            {"date": (today - timedelta(days=i)).isoformat(), "count": per_day.get((today - timedelta(days=i)).isoformat(), 0)}
            for i in range(6, -1, -1)
        ]
        # Jours d'affilée : on compte en arrière depuis aujourd'hui (ou hier si rien n'est encore lu aujourd'hui).
        day = today if per_day.get(today.isoformat()) else today - timedelta(days=1)
        streak_days = 0
        while per_day.get(day.isoformat()):
            streak_days += 1
            day -= timedelta(days=1)

        chapters_this_week = conn.execute(
            "SELECT COUNT(*) FROM chapters WHERE read_at >= datetime('now', '-7 days')"
        ).fetchone()[0]
        chapters_this_month = conn.execute(
            "SELECT COUNT(*) FROM chapters WHERE read_at >= datetime('now', '-30 days')"
        ).fetchone()[0]
        total_read = conn.execute("SELECT COUNT(*) FROM chapters WHERE is_read = 1").fetchone()[0]
        top_series = conn.execute(
            """
            SELECT s.title, COUNT(*) AS read_count
            FROM chapters c JOIN series s ON s.id = c.series_id
            WHERE c.is_read = 1
            GROUP BY s.id
            ORDER BY read_count DESC
            LIMIT 1
            """
        ).fetchone()
        return {
            "chapters_this_week": chapters_this_week,
            "chapters_this_month": chapters_this_month,
            "total_read": total_read,
            "top_series_title": top_series["title"] if top_series else None,
            "top_series_count": top_series["read_count"] if top_series else 0,
            "streak_days": streak_days,
            "last_7_days": last_7_days,
        }


READING_PERIOD_DAYS = {"week": 7, "month": 30, "all": None}


def get_reading_summary(period: str = "week", tz_offset_minutes: int = 0, minutes_per_chapter: int = 5,
                        limit: int = 12) -> dict:
    """Temps passé à lire sur une période (« week » : 7 jours, « month » : 30 jours, « all » : depuis le début),
    avec le classement des séries, à raison de `minutes_per_chapter` minutes par chapitre.

    Seuls les chapitres de l'historique (read_at renseigné) comptent : ceux marqués lus en rattrapage ou alignés
    sur AniList n'ont pas été lus ici. Les jours sont ceux de l'utilisateur (tz_offset_minutes : Paris en été = +120)."""
    mpc = max(1, int(minutes_per_chapter))
    if period not in READING_PERIOD_DAYS:
        period = "week"
    days = READING_PERIOD_DAYS[period]
    modifier = f"{tz_offset_minutes:+d} minutes"
    today = (datetime.now(UTC) + timedelta(minutes=tz_offset_minutes)).date()
    start_day = (today - timedelta(days=days - 1)).isoformat() if days else "0000-01-01"
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.title, s.url, COALESCE(NULLIF(s.anilist_cover_url, ''), s.cover_url) AS cover_url, COUNT(*) AS n
            FROM chapters c JOIN series s ON s.id = c.series_id
            WHERE c.read_at IS NOT NULL AND date(c.read_at, ?) >= ?
            GROUP BY s.id
            ORDER BY n DESC, s.title
            """,
            (modifier, start_day),
        ).fetchall()
        since = conn.execute(
            "SELECT MIN(date(read_at, ?)) FROM chapters WHERE read_at IS NOT NULL", (modifier,)
        ).fetchone()[0]
    chapters = sum(r["n"] for r in rows)
    return {
        "period": period,
        "minutes_per_chapter": mpc,
        "total_minutes": chapters * mpc,
        "chapters": chapters,
        "series_count": len(rows),
        "since": since,
        "series": [
            {"series_id": r["id"], "title": r["title"] or r["url"], "cover_url": _local_cover(r["cover_url"]),
             "count": r["n"], "minutes": r["n"] * mpc}
            for r in rows[:limit]
        ],
        "more": max(0, len(rows) - limit),
    }


# --- Paramètres généraux (clé/valeur) ---

def get_setting(key: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def set_setting(key: str, value: str):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def delete_setting(key: str):
    with get_conn() as conn:
        conn.execute("DELETE FROM app_settings WHERE key = ?", (key,))


# --- AniList ---

def set_series_anilist_link(series_id: int, anilist_id: int | None, title: str | None):
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE series
            SET anilist_id = ?, anilist_title = ?, anilist_last_error = NULL,
                anilist_status = NULL, anilist_progress = NULL, anilist_score = NULL,
                anilist_start_date = NULL, anilist_end_date = NULL, anilist_cover_url = NULL,
                anilist_notes = NULL
            WHERE id = ?
            """,
            (anilist_id, title, series_id),
        )


_UNSET = object()


def set_series_anilist_data(series_id: int, status=None, progress=None, score=None,
                             start_date=None, end_date=None, cover_url=_UNSET, notes=_UNSET):
    """cover_url : couverture AniList ; notes : texte du champ « Notes » de la liste AniList.
    Si l'un de ces deux arguments est absent, la valeur déjà enregistrée est conservée."""
    with get_conn() as conn:
        conn.execute(
            """
            UPDATE series
            SET anilist_status = ?, anilist_progress = ?, anilist_score = ?,
                anilist_start_date = ?, anilist_end_date = ?, anilist_last_error = NULL
            WHERE id = ?
            """,
            (status, progress, score, start_date, end_date, series_id),
        )
        if cover_url is not _UNSET:
            conn.execute("UPDATE series SET anilist_cover_url = ? WHERE id = ?", (cover_url, series_id))
        if notes is not _UNSET:
            conn.execute("UPDATE series SET anilist_notes = ? WHERE id = ?", (notes, series_id))


def set_series_anilist_error(series_id: int, error: str | None):
    with get_conn() as conn:
        conn.execute("UPDATE series SET anilist_last_error = ? WHERE id = ?", (error, series_id))


def get_max_read_chapter_number(series_id: int) -> int | None:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT MAX(number_float) AS m FROM chapters WHERE series_id = ? AND is_read = 1",
            (series_id,),
        ).fetchone()
        return int(row["m"]) if row and row["m"] is not None else None


def get_series_id_for_chapter(chapter_id: int) -> int | None:
    with get_conn() as conn:
        row = conn.execute("SELECT series_id FROM chapters WHERE id = ?", (chapter_id,)).fetchone()
        return row["series_id"] if row else None


def get_series_ids_for_chapters(chapter_ids: list[int]) -> set:
    if not chapter_ids:
        return set()
    with get_conn() as conn:
        placeholders = ",".join("?" for _ in chapter_ids)
        rows = conn.execute(
            f"SELECT DISTINCT series_id FROM chapters WHERE id IN ({placeholders})", chapter_ids
        ).fetchall()
        return {r["series_id"] for r in rows}


# --- Planification des vérifications (voir schedule.py) ---

def get_discovery_times(series_id: int, limit: int = 60) -> list[datetime]:
    """Dates (UTC, sans fuseau) des chapitres découverts après l'ajout de la série, de la plus récente à la plus ancienne."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT discovered_at FROM chapters WHERE series_id = ? AND is_initial_fetch = 0 "
            "ORDER BY discovered_at DESC LIMIT ?",
            (series_id, limit),
        ).fetchall()
    return [parse_utc(r["discovered_at"]) for r in rows if r["discovered_at"]]


def set_next_check(series_id: int, when: datetime | None, reason: str | None):
    with get_conn() as conn:
        conn.execute(
            "UPDATE series SET next_check_at = ?, check_reason = ? WHERE id = ?",
            (format_utc(when) if when else None, reason, series_id),
        )


def get_due_series(now: datetime) -> list[dict]:
    """Séries dont la vérification est due, de la plus en retard à la moins en retard (jamais planifiées d'abord)."""
    limit = format_utc(now)
    due = [s for s in get_all_series() if not s.get("next_check_at") or s["next_check_at"] <= limit]
    return sorted(due, key=lambda s: s.get("next_check_at") or "")


def auto_checks_enabled() -> bool:
    return get_setting("auto_checks_enabled") != "0"


def parse_utc(text: str) -> datetime:
    """'2026-11-21 12:00:00' (format SQLite, UTC) -> datetime sans fuseau."""
    return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")


def format_utc(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%S")


# --- Réglages des mises à jour (quelles séries une vérification groupée doit ignorer) ---

UPDATE_SETTING_DEFAULTS = {"skip_completed": True, "skip_unread": False, "skip_never_read": False,
                           "skip_paused": False, "skip_planning": False, "skip_dropped": False}


def get_update_settings() -> dict:
    values = {}
    for key, default in UPDATE_SETTING_DEFAULTS.items():
        raw = get_setting(f"update_{key}")
        values[key] = default if raw is None else raw == "1"
    return values


def set_update_settings(values: dict) -> dict:
    """Enregistre les réglages fournis (les autres restent inchangés) et renvoie l'ensemble."""
    for key in UPDATE_SETTING_DEFAULTS:
        if values.get(key) is not None:
            set_setting(f"update_{key}", "1" if values[key] else "0")
    return get_update_settings()


# --- Stockage ---

def get_storage_counts() -> dict:
    with get_conn() as conn:
        def one(query: str) -> int:
            return conn.execute(query).fetchone()[0]

        return {
            "series": one("SELECT COUNT(*) FROM series"),
            "chapters": one("SELECT COUNT(*) FROM chapters"),
            "read_chapters": one("SELECT COUNT(*) FROM chapters WHERE is_read = 1"),
            "history_entries": one("SELECT COUNT(*) FROM chapters WHERE read_at IS NOT NULL"),
            "categories": one("SELECT COUNT(*) FROM categories"),
            "check_runs": one("SELECT COUNT(*) FROM check_runs"),
            "check_items": one("SELECT COUNT(*) FROM check_run_items"),
        }


def clear_check_history() -> dict:
    """Supprime le détail des vérifications passées (page « Vérifications »). Les séries et les chapitres ne sont pas touchés."""
    with get_conn() as conn:
        items = conn.execute("SELECT COUNT(*) FROM check_run_items").fetchone()[0]
        conn.execute("DELETE FROM check_run_items")
        runs = conn.execute("DELETE FROM check_runs").rowcount
    return {"runs": runs, "items": items}
