import json
import os
import re
import time
from datetime import datetime
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup
import gspread
from google.oauth2.service_account import Credentials
from playwright.sync_api import sync_playwright

# ==========================================
# CONFIGURATION : VENTE + PARTICULIERS
# ==========================================
CODES_POSTAUX = ["4100", "4020", "4040", "4101", "4102", "4500", "4540"]
MAX_FICHES_2EMEMAIN_PAR_CP = 12
MAX_FICHES_PORTAIL_PAR_CP = 6
# 1 = garde les annonces avec au moins un indice particulier ou un numéro visible sans trace d'agence
SCORE_MINIMUM = 1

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

# Indices nets d'agence / professionnel (sans rejeter "bureau" tout seul)
SIGNAUX_AGENCE_NETS = [
    "agence immobilière",
    "agence immo",
    "bureau immobilier",
    "n° ipi",
    "ipi ",
    "frais d'agence",
    "honoraires",
    "estimation offerte",
    "notre équipe",
    "nos bureaux",
    "vendeur professionnel",
    "professionnel",
    "srl",
    "sprl",
    "s.a.",
    "makelaar",
    "vastgoed",
    "real estate",
]

SIGNAUX_LOCATION = [
    "à louer",
    "a louer",
    "loyer",
    "€/mois",
    "eur/mois",
    "garantie locative",
    "bail de location",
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


def formater_numero_belge(raw: str) -> str:
    chiffres = re.sub(r"[^\d+]", "", raw or "")
    if chiffres.startswith("0032"):
        chiffres = "+32" + chiffres[4:]
    digits_only = re.sub(r"\D", "", chiffres)
    if len(digits_only) < 9 or len(digits_only) > 12:
        return ""
    return chiffres


def extraire_telephone(soup: BeautifulSoup, texte: str) -> str:
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.lower().startswith("tel:"):
            num = formater_numero_belge(href[4:])
            if num:
                return num

    for match in re.finditer(r"((?:\+32\s?|0032\s?|0)4\d(?:[\s./-]?\d){6,8})", texte):
        num = formater_numero_belge(match.group(1))
        if num:
            return num

    for match in re.finditer(r"((?:\+32\s?|0032\s?|0)[1-9]\d(?:[\s./-]?\d){6,8})", texte):
        num = formater_numero_belge(match.group(1))
        if num:
            return num

    return ""


def extraire_prix(texte: str) -> str:
    if not texte:
        return ""
    match = re.search(r"(\d{2,3}[\s.]?\d{3}(?:[\s.]?\d{3})?)\s*€", texte)
    return f"{match.group(1).strip()} €" if match else ""


def detecter_statut(texte: str) -> str:
    t = (texte or "").lower()
    if "sous option" in t or "option" in t or "onder optie" in t:
        return "Sous option"
    return "Disponible"


def correspond_au_secteur(texte: str, cp: str) -> bool:
    t = (texte or "").lower()
    mots_secteur = COMMUNES_PAR_CP.get(cp, [cp])
    return any(mot in t for mot in mots_secteur)


def est_location(texte: str) -> bool:
    t = (texte or "").lower()
    return any(mot in t for mot in SIGNAUX_LOCATION)


def evaluer_fiche(texte: str, telephone: str, source: str, cp: str) -> tuple[bool, int, str]:
    t = (texte or "").lower()

    if est_location(t):
        return False, -99, "Location"

    for mot in SIGNAUX_AGENCE_NETS:
        if mot in t:
            return False, -10, f"Agence ({mot.strip()})"

    if re.search(r"\bbe\s?[01]\d{3}[.\s]?\d{3}[.\s]?\d{3}\b", t):
        return False, -10, "TVA entreprise BE"

    score = 0
    indices = []

    if source == "2ememain" and "particulier" in t:
        score += 3
        indices.append("particulier 2ememain")

    for mot in SIGNAUX_PARTICULIER:
        if mot in t:
            score += 2
            indices.append(mot)

    if "à vendre" in t or "a vendre" in t or "vente" in t:
        score += 1
        indices.append("vente")

    if telephone:
        score += 2
        indices.append("tél trouvé")

    if correspond_au_secteur(t, cp):
        score += 1
        indices.append(f"CP {cp}")

    prix = extraire_prix(texte)
    resume = ", ".join(dict.fromkeys(indices)) if indices else "peu d'indices"
    notes_parties = [f"Score {score} ({resume})"]
    if prix:
        notes_parties.append(prix)

    return score >= SCORE_MINIMUM, score, " | ".join(notes_parties)


def cliquer_affichage_telephone(page):
    for btn in page.locator("button, a").all():
        try:
            txt = (btn.inner_text() or "").lower()
            if any(mot in txt for mot in ["afficher le numéro", "afficher numéro", "voir le numéro", "toon nummer"]):
                btn.click(timeout=2000)
                page.wait_for_timeout(900)
                break
        except Exception:
            pass


def scraper_2ememain_vente(page, cp: str) -> list[dict]:
    resultats = []
    url = f"https://www.2ememain.be/q/{quote(cp)}/immobilier/#f:10884"
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)
    except Exception as e:
        print(f"[2ememain] Erreur chargement {cp}: {e}")
        return resultats

    liens = []
    for a in page.locator("a[href*='/v/']").all():
        href = a.get_attribute("href")
        if href and "/v/" in href:
            full_url = urljoin("https://www.2ememain.be", href)
            if full_url not in liens:
                liens.append(full_url)
        if len(liens) >= MAX_FICHES_2EMEMAIN_PAR_CP:
            break

    for lien in liens:
        try:
            page.goto(lien, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(1500)
            cliquer_affichage_telephone(page)

            html = page.content()
            soup = BeautifulSoup(html, "html.parser")
            body_text = soup.get_text(" ", strip=True)

            tel = extraire_telephone(soup, body_text)
            valide, _, notes = evaluer_fiche(body_text, tel, "2ememain", cp)
            if not valide:
                continue

            titre = soup.title.string.strip() if soup.title and soup.title.string else f"Secteur {cp}"
            resultats.append({
                "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "source": "2ememain",
                "adresse": f"{cp} - {titre[:80]}",
                "telephone": tel or "Non visible",
                "statut": detecter_statut(body_text),
                "lien": lien,
                "notes": notes,
            })
            time.sleep(0.8)
        except Exception as e:
            print(f"[2ememain] Erreur fiche {lien}: {e}")

    return resultats


def scraper_portail_approfondi(page, nom_source: str, base_url: str, url_recherche: str, cp: str) -> list[dict]:
    """Repère les liens de vente puis ouvre chaque fiche retenue pour vérifier le contenu et le numéro."""
    resultats = []
    try:
        page.goto(url_recherche, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(2500)
        html_liste = page.content()
        soup_liste = BeautifulSoup(html_liste, "html.parser")

        candidats = []
        vus = set()
        for a in soup_liste.find_all("a", href=True):
            href = a["href"]
            if any(mot in href.lower() for mot in ["annonce", "detail", "classified", "pand", "maison", "appartement", "immo"]):
                full_url = urljoin(base_url, href)
                if full_url in vus or not full_url.startswith("http"):
                    continue
                vus.add(full_url)

                bloc_text = a.parent.get_text(" ", strip=True) if a.parent else a.get_text(" ", strip=True)
                if est_location(bloc_text):
                    continue
                if any(mot in bloc_text.lower() for mot in SIGNAUX_AGENCE_NETS):
                    continue

                candidats.append(full_url)
                if len(candidats) >= MAX_FICHES_PORTAIL_PAR_CP:
                    break

        for lien in candidats:
            try:
                page.goto(lien, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(1500)
                cliquer_affichage_telephone(page)

                html_fiche = page.content()
                soup_fiche = BeautifulSoup(html_fiche, "html.parser")
                body_fiche = soup_fiche.get_text(" ", strip=True)

                tel = extraire_telephone(soup_fiche, body_fiche)
                valide, _, notes = evaluer_fiche(body_fiche, tel, nom_source, cp)
                if not valide:
                    continue

                titre = soup_fiche.title.string.strip() if soup_fiche.title and soup_fiche.title.string else "Bien repéré"
                resultats.append({
                    "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "source": nom_source,
                    "adresse": f"{cp} - {titre[:80]}",
                    "telephone": tel or "Non visible",
                    "statut": detecter_statut(body_fiche),
                    "lien": lien,
                    "notes": notes,
                })
                time.sleep(0.8)
            except Exception as e:
                print(f"[{nom_source}] Erreur fiche {lien}: {e}")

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
            time.sleep(1.0)

            portails = [
                ("Immoweb", "https://www.immoweb.be", f"https://www.immoweb.be/fr/recherche/maison-et-appartement/a-vendre/{cp}"),
                ("Zimmo", "https://www.zimmo.be", f"https://www.zimmo.be/fr/immobiliers/?q={cp}"),
                ("Immovlan", "https://immovlan.be", f"https://immovlan.be/fr/immobilier/a-vendre?postalCodes={cp}"),
            ]
            for nom, base_url, url_rech in portails:
                toutes.extend(scraper_portail_approfondi(page, nom, base_url, url_rech, cp))
                time.sleep(1.0)

        browser.close()

    avec_tel = sum(1 for x in toutes if x["telephone"] not in ("", "Non visible"))
    print(f"Annonces retenues : {len(toutes)} (dont {avec_tel} avec numéro détecté).")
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
