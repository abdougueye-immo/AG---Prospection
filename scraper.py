import json
import os
import re
import time
from datetime import datetime
from urllib.parse import quote

from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials
from playwright.sync_api import sync_playwright

# ==========================================
# CONFIGURATION STRICTE : VENTE + PARTICULIERS
# ==========================================
CODES_POSTAUX = ["4100", "4020", "4040", "4101", "4102", "4500", "4540"]
MAX_ANNONCES_PAR_SOURCE = 25
# Seuil strict : il faut des signaux clairs de particulier et zéro indice d'agence
SCORE_MINIMUM = 2

COMMUNES_PAR_CP = {
    "4100": ["seraing", "ougrée", "4100"],
    "4020": ["liège", "liege", "bressoux", "jupille", "wandre", "4020"],
    "4040": ["herstal", "milmort", "vottem", "liers", "4040"],
    "4101": ["jemeppe", "jemeppe-sur-meuse", "4101"],
    "4102": ["ougrée", "ougree", "sclidou", "4102"],
    "4500": ["huy", "ben-ahin", "tihange", "4500"],
    "4540": ["amay", "ampe", "flône", "jehay", "ombret", "4540"],
}

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

SIGNAUX_AGENCE_FORTS = [
    "agence",
    "immobilière",
    "immobilier",
    "immo ",
    "bureau",
    "ipi",
    "frais d'agence",
    "honoraires",
    "commission",
    "mandat",
    "estimation offerte",
    "notre équipe",
    "nos bureaux",
    "srl",
    "sprl",
    "sa ",
    "s.a.",
    "bv ",
    "vzw",
    "asbl",
    "real estate",
    "makelaar",
    "vastgoed",
    "immoweb",
    "zimmo",
    "immovlan",
]

SIGNAUX_LOCATION = [
    "à louer",
    "a louer",
    "loyer",
    "€/mois",
    "eur/mois",
    "garantie locative",
    "charges communes",
    "bail",
    "colocation",
    "kot",
    "te huur",
]

SIGNAUX_PARTICULIER = [
    "particulier",
    "privé",
    "prive",
    "propriétaire",
    "proprietaire",
    "je vends",
    "nous vendons",
    "vend sa maison",
    "vend son appartement",
    "vend maison",
    "vend appartement",
    "ma maison",
    "mon appartement",
    "notre maison",
    "notre appartement",
    "notre bien",
    "sans agence",
    "sans intermédiaire",
    "sans intermediaire",
    "de particulier à particulier",
    "particulier à particulier",
    "direct propriétaire",
    "direct proprietaire",
]


def get_sheet():
    creds_raw = os.environ.get("GOOGLE_CREDENTIALS")
    sheet_id = os.environ.get("SHEET_ID")
    if not creds_raw or not sheet_id:
        raise RuntimeError("GOOGLE_CREDENTIALS ou SHEET_ID manquant dans l'environnement.")

    creds_dict = json.loads(creds_raw)
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(sheet_id)
    return spreadsheet.sheet1


def nettoyer_telephone(texte: str) -> str:
    if not texte:
        return ""
    mobile = re.search(r"((?:\+32\s?|0)4\d[\d\s./-]{6,12}\d)", texte)
    if mobile:
        return re.sub(r"\s+", " ", mobile.group(1)).strip()
    match = re.search(r"(\+?\d[\d\s./-]{7,15}\d)", texte)
    return re.sub(r"\s+", " ", match.group(1)).strip() if match else ""


def extraire_prix(texte: str) -> str:
    if not texte:
        return ""
    match = re.search(r"(\d{2,3}[\s.]?\d{3}(?:[\s.]?\d{3})?)\s*€", texte)
    return f"{match.group(1).strip()} €" if match else ""


def detecter_statut(texte: str) -> str:
    t = texte.lower()
    if "sous option" in t or "option" in t or "onder optie" in t:
        return "Sous option"
    return "Disponible"


def correspond_au_secteur(texte: str, cp: str) -> bool:
    t = texte.lower()
    mots_secteur = COMMUNES_PAR_CP.get(cp, [cp])
    return any(mot in t for mot in mots_secteur)


def est_location(texte: str) -> bool:
    t = texte.lower()
    return any(mot in t for mot in SIGNAUX_LOCATION)


def evaluer_particulier_strict(texte: str, telephone: str, source: str, cp: str) -> tuple[bool, int, str]:
    """
    Retourne (est_valide, score, motif).
    Rejette immédiatement toute location ou tout indice d'agence.
    """
    t = texte.lower()

    if est_location(t):
        return False, -99, "Rejeté (location détectée)"

    for mot in SIGNAUX_AGENCE_FORTS:
        if mot in t:
            return False, -10, f"Rejeté (indice agence : {mot.strip()})"

    if re.search(r"\bbe\s?[01]\d{3}[.\s]?\d{3}[.\s]?\d{3}\b", t):
        return False, -10, "Rejeté (numéro TVA entreprise BE)"

    score = 0
    indices = []

    if source == "2ememain":
        if "professionnel" in t:
            return False, -10, "Rejeté (vendeur professionnel 2ememain)"
        if "particulier" in t:
            score += 3
            indices.append("particulier 2ememain")

    if source == "Facebook Marketplace":
        score += 1
        indices.append("marketplace")

    for mot in SIGNAUX_PARTICULIER:
        if mot in t:
            score += 2
            indices.append(mot)

    if "à vendre" in t or "a vendre" in t or "vente" in t or "maison" in t or "appartement" in t:
        score += 1
        indices.append("vente/bien")

    if telephone and re.match(r"^(\+32\s?|0)4\d", telephone):
        score += 1
        indices.append("mobile")

    if correspond_au_secteur(t, cp):
        score += 1
        indices.append(f"CP {cp}")

    prix = extraire_prix(texte)
    resume = ", ".join(dict.fromkeys(indices)) if indices else "aucun signal particulier"
    notes_parties = [f"Score {score} ({resume})"]
    if prix:
        notes_parties.append(prix)

    est_valide = score >= SCORE_MINIMUM
    return est_valide, score, " | ".join(notes_parties)


def scraper_2ememain_vente(page, cp: str) -> list[dict]:
    """Recherche d'annonces immobilières à vendre de particuliers sur 2ememain.be"""
    resultats = []
    url = f"https://www.2ememain.be/q/{quote(cp)}/immobilier/#f:10884"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)
    except Exception as e:
        print(f"[2ememain] Erreur chargement {cp}: {e}")
        return resultats

    liens = []
    for a in page.locator("a[href*='/v/']").all()[:MAX_ANNONCES_PAR_SOURCE]:
        href = a.get_attribute("href")
        if href and "/v/" in href:
            full_url = href if href.startswith("http") else f"https://www.2ememain.be{href}"
            if full_url not in liens:
                liens.append(full_url)

    for lien in liens[:12]:
        try:
            page.goto(lien, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1500)

            for btn in page.locator("button, a").all():
                txt = (btn.inner_text() or "").lower()
                if "afficher" in txt and ("numéro" in txt or "téléphone" in txt or "toon" in txt):
                    try:
                        btn.click(timeout=2000)
                        page.wait_for_timeout(800)
                        break
                    except Exception:
                        pass

            html = page.content()
            soup = BeautifulSoup(html, "html.parser")
            body_text = soup.get_text(" ", strip=True)

            tel = nettoyer_telephone(body_text)
            valide, _, notes = evaluer_particulier_strict(body_text, tel, "2ememain", cp)
            if not valide:
                continue

            statut = detecter_statut(body_text)
            titre = soup.title.string.strip() if soup.title and soup.title.string else f"Secteur {cp}"
            adresse = f"{cp} - {titre[:80]}"

            resultats.append({
                "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "source": "2ememain",
                "adresse": adresse,
                "telephone": tel or "Non visible",
                "statut": statut,
                "lien": lien,
                "notes": notes,
            })
            time.sleep(0.8)
        except Exception as e:
            print(f"[2ememain] Erreur fiche {lien}: {e}")

    return resultats


def scraper_facebook_marketplace(page, cp: str) -> list[dict]:
    """Scan de Facebook Marketplace sur le secteur (vente + filtre anti-agence)."""
    resultats = []
    communes = COMMUNES_PAR_CP.get(cp, [cp])
    requete = f"maison appartement à vendre {communes[0]} {cp}"
    url = f"https://www.facebook.com/marketplace/search/?query={quote(requete)}"

    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3000)
        # Léger scroll pour charger davantage de cartes si la page est accessible
        for _ in range(2):
            page.mouse.wheel(0, 1200)
            page.wait_for_timeout(1200)
    except Exception as e:
        print(f"[Facebook Marketplace] Erreur chargement {cp}: {e}")
        return resultats

    current_url = page.url.lower()
    html = page.content()
    soup = BeautifulSoup(html, "html.parser")
    body_text = soup.get_text(" ", strip=True).lower()

    # Détection d'un écran de connexion ou blocage Facebook
    if "/login" in current_url or ("se connecter" in body_text and "marketplace" not in body_text):
        print(f"[Facebook Marketplace] Accès limité / connexion requise sur {cp}.")
        return resultats

    vus = set()
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "/marketplace/item/" in href:
            clean_href = href.split("?")[0]
            full_url = clean_href if clean_href.startswith("http") else f"https://www.facebook.com{clean_href}"
            if full_url in vus:
                continue
            vus.add(full_url)

            bloc_text = a.get_text(" ", strip=True)
            if not bloc_text and a.parent:
                bloc_text = a.parent.get_text(" ", strip=True)

            tel = nettoyer_telephone(bloc_text)
            valide, _, notes = evaluer_particulier_strict(bloc_text, tel, "Facebook Marketplace", cp)
            if not valide:
                continue

            resultats.append({
                "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "source": "Facebook Marketplace",
                "adresse": f"{cp} - {bloc_text[:80] or 'Bien Marketplace'}",
                "telephone": tel or "Messagerie FB",
                "statut": detecter_statut(bloc_text),
                "lien": full_url,
                "notes": notes,
            })
            if len(resultats) >= MAX_ANNONCES_PAR_SOURCE:
                break

    return resultats


def scraper_portail_vente(page, nom_source: str, url: str, cp: str) -> list[dict]:
    """Scan des portails belges en vente avec contrôle strict particulier / anti-agence."""
    resultats = []
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)
        html = page.content()
        soup = BeautifulSoup(html, "html.parser")

        vus = set()
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if any(mot in href.lower() for mot in ["annonce", "detail", "classified", "pand", "maison", "appartement"]):
                full_url = href if href.startswith("http") else f"https://{nom_source.lower()}.be{href}"
                if full_url in vus or not full_url.startswith("http"):
                    continue
                vus.add(full_url)

                bloc_text = a.parent.get_text(" ", strip=True) if a.parent else a.get_text(" ", strip=True)
                valide, _, notes = evaluer_particulier_strict(bloc_text, "", nom_source, cp)
                if not valide:
                    continue

                resultats.append({
                    "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "source": nom_source,
                    "adresse": f"{cp} - {bloc_text[:80] or 'Bien repéré'}",
                    "telephone": "Voir fiche",
                    "statut": detecter_statut(bloc_text),
                    "lien": full_url,
                    "notes": notes,
                })
                if len(resultats) >= MAX_ANNONCES_PAR_SOURCE:
                    break
    except Exception as e:
        print(f"[{nom_source}] Erreur sur {cp}: {e}")

    return resultats


def collecter_annonces() -> list[dict]:
    toutes = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="fr-BE",
        )
        page = context.new_page()

        for cp in CODES_POSTAUX:
            toutes.extend(scraper_2ememain_vente(page, cp))
            time.sleep(1.2)

            toutes.extend(scraper_facebook_marketplace(page, cp))
            time.sleep(1.5)

            urls_portails = [
                ("Immoweb", f"https://www.immoweb.be/fr/recherche/maison-et-appartement/a-vendre/{cp}"),
                ("Zimmo", f"https://www.zimmo.be/fr/immobiliers/?q={cp}"),
                ("Immovlan", f"https://immovlan.be/fr/immobilier/a-vendre?postalCodes={cp}"),
            ]
            for nom, url in urls_portails:
                toutes.extend(scraper_portail_vente(page, nom, url, cp))
                time.sleep(1.2)

        browser.close()

    return toutes


def synchroniser_sheet(annonces: list[dict]):
    sheet = get_sheet()
    valeurs = sheet.get_all_values()

    entetes = ["Date", "Source", "Adresse / Secteur", "Téléphone", "Statut", "Lien", "Notes"]
    if not valeurs:
        sheet.append_row(entetes)
        valeurs = [entetes]

    index_par_lien = {}
    for idx, row in enumerate(valeurs[1:], start=2):
        if len(row) >= 6 and row[5].strip():
            index_par_lien[row[5].strip()] = idx

    ajouts = 0
    mises_a_jour = 0

    for item in annonces:
        lien = item["lien"].strip()
        if not lien:
            continue

        if lien in index_par_lien:
            num_ligne = index_par_lien[lien]
            if num_ligne - 1 < len(valeurs):
                ancienne_ligne = valeurs[num_ligne - 1]
                ancien_statut = ancienne_ligne[4] if len(ancienne_ligne) > 4 else ""
                if ancien_statut != item["statut"] and item["statut"] != "Disponible":
                    sheet.update_cell(num_ligne, 5, item["statut"])
                    while len(valeurs[num_ligne - 1]) < 5:
                        valeurs[num_ligne - 1].append("")
                    valeurs[num_ligne - 1][4] = item["statut"]
                    mises_a_jour += 1
        else:
            nouvelle_ligne = [
                item["date"],
                item["source"],
                item["adresse"],
                item["telephone"],
                item["statut"],
                lien,
                item.get("notes", ""),
            ]
            sheet.append_row(nouvelle_ligne)
            valeurs.append(nouvelle_ligne)
            index_par_lien[lien] = len(valeurs)
            ajouts += 1

    print(f"Terminé : {ajouts} ajout(s), {mises_a_jour} mise(s) à jour de statut.")


if __name__ == "__main__":
    annonces_trouvees = collecter_annonces()
    synchroniser_sheet(annonces_trouvees)
