"""
Parseur pour une page série de scan-manga.com.
Extrait : titre, titres alternatifs, couverture, statut, synopsis, auteur, année, éditeur,
team, plateforme officielle, popularité, catégorie, genres, dernier chapitre, et la liste complète des chapitres.
Vérifié sur une vraie fiche (tests/fixtures/scan_manga_reelle.html, novembre 2026).
"""
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup

CHAPTER_LINK_RE = re.compile(
    r'(https://www\.scan-manga\.com/lecture-en-ligne/[^"\']*-Chapitre-([0-9]+(?:\.[0-9]+)?)-FR[^"\']*\.html)'
)
ALT_NAME_RE = re.compile(r"alternativeHeadline['\"]?>([^<]+)")


CHAPTER_NAME_RE = re.compile(r"Chapitre\s+([0-9]+(?:[.\-][0-9]+)?)", re.IGNORECASE)
LINK_RANK = {"aucun": 0, "site": 1}
SITE_HOSTS = {"scan-manga.com", "www.scan-manga.com", "m.scan-manga.com"}
SAFE_URL_RE = re.compile(r"https?://[^\s\"'<>]+")


def is_site_url(url: str) -> bool:
    """Vrai pour une URL http(s) propre de scan-manga.com (sans espace, guillemet ni chevron)."""
    return bool(SAFE_URL_RE.fullmatch(url or "")) and (urlparse(url).hostname or "").lower() in SITE_HOSTS


def safe_image_url(url: str | None) -> str | None:
    """Une couverture doit être une URL http(s) propre ; sinon on l'ignore."""
    url = (url or "").strip()
    return url if SAFE_URL_RE.fullmatch(url) else None


def number_to_float(number, strict: bool = False) -> float:
    """Valeur numérique d'un numéro de chapitre, pour trier. « 49-1 » (sous-chapitre) vaut 49,01."""
    text = str(number).strip()
    match = re.fullmatch(r"(\d+)-(\d+)", text)
    if match:
        return int(match.group(1)) + min(int(match.group(2)), 99) / 100
    try:
        return float(text)
    except ValueError:
        if strict:
            raise
        return 0.0


def extract_chapters(html: str) -> list[dict]:
    """Liste de TOUS les chapitres de la page, avec le type de lien :
    - "site"  : lien de lecture sur scan-manga.com ;
    - "aucun" : chapitre listé mais sans lien de lecture scan-manga (y compris les chapitres licenciés,
                dont le lien pointe vers une plateforme officielle : on ne le garde volontairement pas).
    """
    best: dict[str, dict] = {}

    def put(number: str, url: str, link_type: str):
        current = best.get(number)
        if current is None or LINK_RANK[link_type] > LINK_RANK[current["link_type"]]:
            best[number] = {"number": number, "url": url, "link_type": link_type}

    # 1) liens de lecture scan-manga (comportement d'origine)
    for full_url, number in CHAPTER_LINK_RE.findall(html):
        put(number, full_url, "site")

    # 2) la liste complète de la page, avec ou sans lien
    try:
        soup = BeautifulSoup(html, "html.parser")
        for li in soup.select("li.chapitre"):
            name = li.select_one(".chapitre_nom")
            match = CHAPTER_NAME_RE.search(name.get_text(" ", strip=True)) if name else None
            if not match:
                continue
            number = match.group(1)
            hrefs = [a["href"].strip() for a in li.find_all("a", href=True)]
            site = next((h for h in hrefs if "/lecture-en-ligne/" in h), None)
            full = (site if site.startswith("http") else "https://www.scan-manga.com" + site) if site else ""
            if full and is_site_url(full):
                put(number, full, "site")
            else:
                put(number, "", "aucun")
    except Exception:
        pass  # structure inattendue : on garde au moins les chapitres avec lien de lecture

    return sorted(best.values(), key=lambda c: number_to_float(c["number"]), reverse=True)


def extract_alt_names(html: str) -> list[str]:
    names = []
    for raw in ALT_NAME_RE.findall(html):
        name = raw.strip().strip(",").strip()
        if name and name not in names:
            names.append(name)
    return names


def _popularity(value_tag) -> int | None:
    """Nombre de « J'aime » de la série. La case Popularité contient aussi la note (4.9 sur 5) et le nombre de votes :
    lire tout son texte collait ces nombres (4.9, 5, 250 => 495250)."""
    likes = value_tag.select_one('[itemprop="interactionCount"][content^="UserLikes:"]')
    if likes:
        digits = re.sub(r"\D", "", likes["content"].split(":", 1)[1])
        if digits:
            return int(digits)
    votes = value_tag.select_one('[itemprop="ratingCount"]')
    if votes:
        digits = re.sub(r"\D", "", votes.get("content") or votes.get_text())
        if digits:
            return int(digits)
    text = value_tag.get_text(" ", strip=True)
    if re.fullmatch(r"[\d\s]+", text or ""):  # simple nombre (« 1 234 »)
        return int(re.sub(r"\D", "", text))
    return None


def _team_id(href: str) -> str:
    """Identifiant d'une team dans son adresse : /team-1206/Poseidon-Scans.html -> « 1206 »."""
    m = re.search(r"/team-(\d+)", href or "")
    return m.group(1) if m else (href or "")


def _main_team(team_links: list[tuple[str, str]], latest_team: tuple[str, str] | None) -> str | None:
    """Team principale : celle qui a publié le dernier chapitre. Son nom complet est pris dans la case « Plateforme »
    (le dernier chapitre l'abrège parfois : « Poséidon » pour « Poséidon Scans »). None si le site ne l'indique pas."""
    if not latest_team:
        return None
    name, team_id = latest_team
    for full_name, other_id in team_links:
        if other_id == team_id and full_name:
            return full_name
    return name or None


def _clean_synopsis(tag):
    if not tag:
        return None
    for hidden in tag.select('[style*="visibility:hidden"], [style*="display:none"]'):
        hidden.decompose()
    for br in tag.find_all("br"):
        br.replace_with("\n")
    text = tag.get_text().strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = text.removesuffix("£").rstrip()  # marqueur parasite observé en fin de synopsis
    return text or None


def parse_series_page(html: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    title_tag = soup.select_one('h2[itemprop*="headline"]')
    title = title_tag.get_text(strip=True) if title_tag else None

    alt_names = extract_alt_names(html)

    cover_tag = soup.select_one('meta[property="og:image"]')
    cover_url = safe_image_url(cover_tag.get("content")) if cover_tag else None

    synopsis = _clean_synopsis(soup.select_one('p[itemprop="description"]'))

    status = author = category = year = editor = team = platform = None
    popularity = None
    genres = []
    team_links: list[tuple[str, str]] = []  # (nom, adresse) des teams de la case « Plateforme »
    latest_team: tuple[str, str] | None = None  # team qui a publié le dernier chapitre (case « Dernier chapitre »)

    labels = soup.select(".contenu_titres_fiche_technique li")
    values = soup.select(".contenu_texte_fiche_technique li")
    for label_tag, value_tag in zip(labels, values, strict=False):  # tolérant : une ligne en trop sur le site ne casse pas la lecture
        label_text = label_tag.get_text(strip=True).lower()

        if "auteur" in label_text:
            authors = [a.get_text(strip=True) for a in value_tag.select("a")]
            author = " et ".join(authors) if authors else (value_tag.get_text(strip=True) or None)
        elif "genre" in label_text:
            for a in value_tag.select("a.infoBulle"):
                span = a.find("span")
                if span:
                    span.extract()
                name = a.get_text(strip=True)
                if name:
                    genres.append(name)
        elif "gorie" in label_text:
            category = value_tag.get_text(strip=True) or None
        elif label_text in ("année", "annee"):
            year = value_tag.get_text(strip=True) or None
        elif "diteur" in label_text:
            editor = value_tag.get_text(strip=True) or None
        elif "statut" in label_text:
            status = value_tag.get_text(strip=True) or None
        elif label_text == "team":
            # Une team par lien (ou par morceau de texte) : sans séparateur, elles se collaient en un seul mot.
            names = [a.get_text(strip=True) for a in value_tag.select("a")]
            names = [n for n in names if n] or list(value_tag.stripped_strings)
            team = ", ".join(names) or None
        elif "plateforme" in label_text:
            # Case « Plateforme » : la ou les teams de traduction (liens /team-…) et la plateforme officielle
            # qui publie la série (liens /plateforme-…, ex. Webtoons).
            links = value_tag.select("a[href]")
            teams = [a.get_text(strip=True) for a in links if "/team-" in a["href"]]
            team_links = [(a.get_text(strip=True), _team_id(a["href"])) for a in links if "/team-" in a["href"]]
            platforms = [a.get_text(strip=True) for a in links if "/plateforme-" in a["href"]]
            team = ", ".join(n for n in teams if n) or team
            platform = ", ".join(n for n in platforms if n) or None
        elif "popularit" in label_text:
            popularity = _popularity(value_tag)
        elif "dernier chapitre" in label_text:
            # « Webtoon Ch 127 (Poséidon) » : la team entre parenthèses est celle qui traduit la série en ce moment.
            link = value_tag.select_one('a[href*="/team-"]')
            if link:
                latest_team = (link.get_text(strip=True), _team_id(link["href"]))

    if labels and not values:
        # Page tronquée côté site : on refuse plutôt que d'écraser les données déjà en base par du vide.
        raise ValueError("Fiche technique tronquée (libellés sans valeurs) : page ignorée, données conservées")

    last_chapter_url = None
    last_chapter_number = None
    match = re.search(r"\$\('\.ReadLast'\)\.prop\('href',\s*'([^']+)'\)", html)
    if match:
        last_chapter_url = match.group(1)
        num_match = re.search(r"-Chapitre-([0-9]+(?:\.[0-9]+)?)-", last_chapter_url)
        if num_match:
            last_chapter_number = num_match.group(1)

    chapters = extract_chapters(html)

    # Séries sans bouton « dernier chapitre » : on prend le chapitre le plus élevé de la liste
    if last_chapter_number is None and chapters:
        top = chapters[0]
        last_chapter_number = top["number"]
        last_chapter_url = top["url"] or None

    return {
        "title": title,
        "alt_names": alt_names,
        "cover_url": cover_url,
        "synopsis": synopsis,
        "status": status,
        "author": author,
        "category": category,
        "year": year,
        "editor": editor,
        "team": team,
        "platform": platform,
        "main_team": _main_team(team_links, latest_team),
        "popularity": popularity,
        "genres": genres,
        "last_chapter_number": last_chapter_number,
        "last_chapter_url": last_chapter_url,
        "chapters": chapters,
    }
