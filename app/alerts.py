"""
Alertes affichées en bandeau en haut de la bibliothèque : ce qui empêche l'appli de faire son travail sans que ça se
voie ailleurs. Aucune requête réseau ici : seulement l'état déjà connu (garde du site, journal des vérifications,
réglages AniList).

Chaque alerte : {"key", "level" ("error" ou "warning"), "text", "action" ("checks" ou "anilist")}.
« key » change quand la situation change : une alerte masquée par l'utilisateur réapparaît si elle n'est plus la même.
"""
import time

from . import database, site_guard
from .fetcher import format_wait

# Vérifications toutes en échec : les FAILING_MIN dernières requêtes vers le site (ou plus), sur les FAILING_DAYS
# derniers jours, ont toutes échoué, sans aucune réussite depuis. Une fiche introuvable ne compte pas : c'est la série
# qui a bougé, pas le site qui a changé.
FAILING_WINDOW = 20
FAILING_MIN = 3
FAILING_DAYS = 2
MISSING_MARKERS = ("fiche introuvable", "n'existe plus à cette adresse")

ANILIST_WARN_DAYS = 14


def _site_alerts() -> list[dict]:
    st = site_guard.status()
    if st["blocked"]:
        return [{
            "key": f"site-pause:{st['blocked_until']}",
            "level": "error",
            "text": f"Scan-Manga a refusé les requêtes : vérifications en pause encore {format_wait(st['remaining_seconds'])}.",
            "action": "checks",
        }]
    return []


def _failing_checks_alert() -> list[dict]:
    with database.get_conn() as conn:
        rows = conn.execute(
            """
            SELECT i.id, i.ok, i.error FROM check_run_items i JOIN check_runs r ON r.id = i.run_id
            WHERE i.source = 'site' AND r.started_at >= datetime('now', ?)
            ORDER BY i.id DESC LIMIT ?
            """,
            (f"-{FAILING_DAYS} days", FAILING_WINDOW),
        ).fetchall()
    streak = []  # échecs consécutifs, du plus récent au plus ancien, jusqu'à la dernière réussite
    for r in rows:
        if any(m in (r["error"] or "") for m in MISSING_MARKERS):
            continue
        if r["ok"]:
            break
        streak.append(r)
    if len(streak) < FAILING_MIN:
        return []
    count = f"{len(streak)}{'+' if len(streak) == FAILING_WINDOW else ''}"
    return [{
        "key": f"echecs:{streak[-1]['id']}",  # premier échec de la série : la clé ne bouge pas tant qu'elle dure
        "level": "error",
        # Le détail de l'erreur est dans l'écran Vérifications (bouton « Voir ») : le bandeau reste court sur téléphone.
        "text": f"Les {count} dernières vérifications ont toutes échoué : le site a peut-être changé.",
        "action": "checks",
    }]


def _anilist_alerts(now: float | None = None) -> list[dict]:
    if not database.get_setting("anilist_token"):
        return []
    now = time.time() if now is None else now
    error = database.get_setting("anilist_token_error")
    if error:
        return [{"key": f"anilist-erreur:{error}", "level": "error", "text": f"AniList : {error}", "action": "anilist"}]
    try:
        expires = int(database.get_setting("anilist_token_expires") or 0)
    except ValueError:
        expires = 0
    if not expires:
        return []
    days = int((expires - now) // 86400)
    if expires <= now:
        return [{"key": f"anilist-expire:{expires}", "level": "error",
                 "text": "Le jeton AniList a expiré : la synchronisation est arrêtée.", "action": "anilist"}]
    if days < ANILIST_WARN_DAYS:
        when = "aujourd'hui" if days == 0 else f"dans {days} jour{'s' if days > 1 else ''}"
        return [{"key": f"anilist-bientot:{expires}", "level": "warning",
                 "text": f"Le jeton AniList expire {when} : pense à en générer un nouveau.", "action": "anilist"}]
    return []


def current() -> list[dict]:
    return _site_alerts() + _failing_checks_alert() + _anilist_alerts()
