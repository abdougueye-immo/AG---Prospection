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
# CONFIGURATION À ADAPTER À TES SECTEURS
# ==========================================
CODES_POSTAUX = ["4100", "4020", "4040", "4101", "4102", "4500", "4540"]
TRANSACTION = "vente"  # "vente" ou "location"
MAX_ANNONCES_PAR_SOURCE = 20

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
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
    match = re.search(r"(\+?\d[\d\s./-]{7,15}\d)", texte)
    return match.group(1).strip() if match else ""


def detecter_statut(texte: str) -> str:
    t = texte.lower()
    if "sous option" in t or "option" in t or "onder optie" in t:
        return "Sous option"
    return "Disponible"


def scraper_2ememain(page, cp: str) -> list[dict]:
    """Recherche d'annonces immobilières de particuliers sur 2ememain.be"""
    resultats = []
    url = f"https://www.2ememain.be/q/{quote(cp)}/immobilier/"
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

    for lien in liens[:10]:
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

            if "professionnel" in body_text.lower() and "particulier" not in body_text.lower():
                continue

            tel = nettoyer_telephone(body_text)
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
                "notes": "",
            })
            time.sleep(0.8)
        except Exception as e:
            print(f"[2ememain] Erreur fiche {lien}: {e}")

    return resultats


def scraper_portail_generique(page, nom_source: str, url: str, cp: str) -> list[dict]:
    """Scan léger des portails belges (Immoweb, Zimmo, Immovlan) pour repérer les liens et statuts."""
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
                full_url = href if href.startswith("http") else f"https://www.{nom_source.lower()}.be{href}"
                if full_url in vus or not full_url.startswith("http"):
                    continue
                vus.add(full_url)

                bloc_text = a.parent.get_text(" ", strip=True) if a.parent else a.get_text(" ", strip=True)
                if "agence" in bloc_text.lower() or "immo " in bloc_text.lower():
                    continue

                resultats.append({
                    "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "source": nom_source,
                    "adresse": f"{cp} - {bloc_text[:80] or 'Bien repéré'}",
                    "telephone": "Voir fiche",
                    "statut": detecter_statut(bloc_text),
                    "lien": full_url,
                    "notes": "",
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
            toutes.extend(scraper_2ememain(page, cp))
            time.sleep(1.2)

            urls_portails = [
                ("Immoweb", f"https://www.immoweb.be/fr/recherche/maison-et-appartement/a-{TRANSACTION}/{cp}"),
                ("Zimmo", f"https://www.zimmo.be/fr/immobiliers/?q={cp}"),
                ("Immovlan", f"https://immovlan.be/fr/immobilier/a-{TRANSACTION}?postalCodes={cp}"),
            ]
            for nom, url in urls_portails:
                toutes.extend(scraper_portail_generique(page, nom, url, cp))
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
