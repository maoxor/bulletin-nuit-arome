"""Bulletin AROME du soir de HL10 : prévision de la nuit au point d'une commune, envoyée par courriel (tâche 5896).

Chaque après-midi, hors du Mac (GitHub Actions du dépôt public `DEPOT_PUBLIC`, publié par `depot_public.py`) :
1. `calculer` cherche le réseau AROME 0,025° le plus récent de meteo.data.gouv.fr qui couvre la nuit (18 h à 9 h,
   heure de Paris), télécharge ses paquets SP1 et SP2 dans un dossier temporaire, lit au point de la commune l'air
   (2t), la surface (t), le point de rosée (2d), la pluie, la neige et le grésil (cumuls tp, tsnowp, tgrp), puis
   évalue la nuit (`evaluer`) et rédige le courriel (`rediger`) ;
2. `livrer` remet le courriel au service Apps Script de la boîte de l'activité (`apps-script/Code.gs`), qui l'envoie
   une seule fois par commune et par nuit à l'adresse de test inscrite dans ses propriétés (jamais dans le dépôt), puis
   vérifie que le texte complet est arrivé dans la boîte de test. URL et jeton : variables `HL10_SERVICE_URL` et
   `HL10_SERVICE_JETON` (secrets GitHub), jamais affichés.

Pourquoi pas une tâche Cron de Cloudflare : les champs AROME sont compressés en CCSDS (gabarit GRIB2 5.42) ; lire un
seul point exige de décompresser le champ entier, 113 ms de processeur par champ en C (eccodes, mesuré le 9/12),
contre 10 ms par passage sur l'offre gratuite de Workers. Le README du dossier donne le détail et le témoin.

Usage (eccodes : `uv pip install eccodes eccodeslib` ; aucun autre paquet) :
  python bulletin_hl10.py calculer [--commune loudes] [--nuit AAAA-MM-JJ] [--sortie bulletin.json]
  python bulletin_hl10.py livrer bulletin.json [--temoin temoin.json]   (HL10_SERVICE_URL, HL10_SERVICE_JETON)
  python bulletin_hl10.py ponctualite [--depuis AAAA-MM-JJ] [--exiger-cinq-jours]   (gh connecté ; 7095, 7376)
"""

import argparse
import html
import json
import math
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PARIS = ZoneInfo("Europe/Paris")
BASE = "https://files.data.gouv.fr/meteofrance-pnt/pnt"
AGENT = "bulletin-oskvarden"

# Une seule commune de test tant qu'aucune commune n'a demandé l'essai : Loudes, poste 43062001 de l'essai 4275.
COMMUNES = {"loudes": {"nom": "Loudes (Haute-Loire)", "lat": 45.0745, "lon": 3.764167}}

# Seuils de l'avis de nuit. [DR] : règle de l'agent, motivée ici ; à revoir avec les relevés d'une commune cliente.
SEUILS = {
    "surface_gel_c": {
        "valeur": 0.0,
        "source": "https://meteofrance.com/actualites-et-dossiers/comprendre-la-meteo/le-verglas",
        "note": "le verglas dépend d'abord de la température du sol ; le bulletin lit la température de surface du "
        "modèle AROME au point de la commune (pas une mesure de la chaussée, essai 4275) : à 0 °C ou moins, gel "
        "possible, risque routier estimé",
    },
    "pluie_verglas_mm_h": {
        "valeur": 0.1,
        "source": "[DR] règle du produit : 0,1 mm, plus petite hauteur relevée au pluviomètre, "
        "soit toute pluie mesurable",
        "note": "pluie ou bruine qui gèle au contact du sol froid (phénomène : page vigilance neige-verglas de "
        "Météo-France, https://vigilance.meteofrance.fr/fr/dangers-meteorologiques-neige-verglas, qui ne fixe pas de "
        "seuil) ; relecture du 9/12 : seuil d'abord attribué à tort à cette page",
    },
    "givre_rosee_moins_surface_c": {
        "valeur": 0.0,
        "source": "https://meteofrance.com/actualites-et-dossiers/comprendre-la-meteo/le-verglas",
        "note": "point de rosée au moins égal à la surface négative : dépôt de givre ou de glace par condensation",
    },
    "neige_nuit_kg_m2": {
        "valeur": 0.5,
        "source": "[DR] environ 0,5 cm de neige fraîche (densité 100 kg/m³) : une chute qui tient demande un passage",
        "note": "cumul de la nuit, neige seule (tsnowp)",
    },
    "couverture_pas_d_alerte": {
        "valeur": 1.0,
        "source": "[DR] « pas d'alerte » seulement si toutes les heures de la nuit sont lisibles : un trou peut cacher "
        "l'heure du gel (relecture du 9/12 : 14 heures sur 16 laissaient passer une valeur écartée)",
        "note": "heure lisible = air, surface, rosée, pluie et neige présents et plausibles ; 15, 16 ou 17 heures "
        "selon les changements d'heure",
    },
    "temperature_plausible_c": {
        "valeur": (-40.0, 40.0),
        "source": "[DR] hors de cet intervalle, une valeur de nuit en France est un défaut de donnée ou de décodage",
        "note": "air, surface, point de rosée",
    },
    "cumul_plausible_kg_m2": {
        "valeur": (0.0, 500.0),
        "source": "[DR] un cumul AROME (pluie, neige, grésil depuis le début du réseau, 51 h au plus) est positif ; "
        "au-delà de 500 kg/m², c'est un défaut de donnée (relecture 6100 : des cumuls à −100 toute la nuit donnaient "
        "des différences nulles, donc « Pas d'alerte »)",
        "note": "validé sur la valeur brute, AVANT le calcul des hauteurs horaires",
    },
    "precipitation_plausible_mm_h": {
        "valeur": (0.0, 50.0),
        "source": "[DR] une hauteur horaire négative ou au-delà de 50 mm est un défaut de cumul",
        "note": "pluie et neige par heure",
    },
}

# Relecture 6100 : la grandeur lue est la température de surface du modèle AROME au point de la commune (essai 4275 :
# l'offre se limite à elle), jamais une température de chaussée ; le risque routier en est une estimation dérivée.
MOTIFS = {
    "verglas": "Risque de verglas estimé : pluie prévue alors que la surface du modèle AROME est à 0 °C ou moins",
    "givre": "Risque de givre ou de verglas estimé : condensation prévue sur une surface du modèle AROME à 0 °C ou "
    "moins",
    "neige": "Chute de neige prévue",
    "gel": "Gel estimé : surface du modèle AROME à 0 °C ou moins, sans pluie ni neige",
}
GRANDEUR = ("« Surface » est la température de surface du modèle AROME au point de la commune : une sortie du modèle, "
            "pas une mesure de la chaussée ; les risques routiers en sont une estimation dérivée.")  # fmt: skip
JOURS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MOIS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre",
        "décembre"]  # fmt: skip


# --- Calendrier de la nuit et des réseaux ---------------------------------------------------------------------------


def heures_de_nuit(nuit):
    """Instants UTC de 18 h le jour `nuit` à 9 h le lendemain compris, heure de Paris : 16 heures
    d'ordinaire, 15 la nuit du passage à l'heure d'été, 17 celle du retour à l'heure d'hiver. Parcourus en UTC : ajouter
    des heures en temps local doublait 3 h en mars et omettait la seconde occurrence de 2 h en octobre (relecture)."""
    debut = datetime.combine(nuit, time(18), PARIS).astimezone(UTC)
    fin = datetime.combine(nuit + timedelta(days=1), time(9), PARIS).astimezone(UTC)
    return [debut + timedelta(hours=i) for i in range(int((fin - debut).total_seconds() // 3600) + 1)]


def nuit_de(instant):
    """Date du soir de la nuit qui contient cet instant (heure de Paris)."""
    local = instant.astimezone(PARIS)
    return local.date() if local.hour >= 12 else local.date() - timedelta(days=1)


def echeances_de_nuit(reseau, nuit):
    return [int((h - reseau).total_seconds() // 3600) for h in heures_de_nuit(nuit)]


def paquets(echeances):
    """Noms des paquets AROME 0,025° (00H06H, 07H12H… 49H51H) qui portent ces échéances."""
    noms = []
    for e in sorted(set(echeances)):
        if e <= 6:
            nom = "00H06H"
        else:
            debut = 7 + (e - 7) // 6 * 6
            nom = f"{debut:02d}H{51 if debut == 49 else debut + 5:02d}H"
        if nom not in noms:
            noms.append(nom)
    return noms


def reseaux_candidats(maintenant):
    """Réseaux toutes les 3 h, du plus récent possible au plus ancien, sur les 24 dernières heures."""
    t = maintenant.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    t -= timedelta(hours=t.hour % 3)
    return [t - timedelta(hours=3 * i) for i in range(8)]


# --- Évaluation de la nuit ------------------------------------------------------------------------------------------


def horaires_depuis_cumuls(cumuls):
    """Cumuls depuis le début du réseau -> hauteur de chaque heure ; None si l'heure d'avant manque ou si le cumul
    baisse (défaut de donnée)."""
    sortie = {}
    for e in sorted(cumuls)[1:]:
        avant, ici = cumuls.get(e - 1), cumuls[e]
        sortie[e] = None if avant is None or ici is None or ici < avant else round(ici - avant, 3)
    return sortie


def _plausible(valeur, intervalle):
    return valeur is not None and math.isfinite(valeur) and intervalle[0] <= valeur <= intervalle[1]


def _lisible(valeur):
    """Valeur écrite dans le JSON du bulletin : NaN et infinis en texte (JSON strict)."""
    return valeur if valeur is None or math.isfinite(valeur) else str(valeur)


CHAMPS = ("air", "surface", "rosee", "pluie_mm", "neige_kg_m2")


def evaluer(heures, nuit=None):
    """Avis de la nuit : `alerte` (verglas, givre, neige), `vigilance` (gel seul), `rien`, ou `incomplet`.

    Une heure n'est lisible que si ses cinq champs sont présents et plausibles ; une valeur hors bornes est écartée
    (jamais lue, jamais affichée). « Rien » exige toutes les heures de la nuit lisibles ; une alerte ou un gel vu sur
    une heure partielle reste dite (le gel seul, sur une nuit incomplète, est cité dans les motifs)."""
    temp = SEUILS["temperature_plausible_c"]["valeur"]
    prec = SEUILS["precipitation_plausible_mm_h"]["valeur"]
    gel = SEUILS["surface_gel_c"]["valeur"]
    bornes = {"air": temp, "surface": temp, "rosee": temp, "pluie_mm": prec, "neige_kg_m2": prec}
    attendues = heures_de_nuit(nuit or (nuit_de(heures[0]["heure"]) if heures else date.today()))
    ecartees, propres, valides, codes = [], [], [], {}
    for ligne in heures:
        propre = dict(ligne)
        brutes = ligne.get("ecartees_brutes", {})  # écartées avant conversion (`construire_heures`)
        for champ in CHAMPS:
            v = ligne.get(champ)
            if champ in brutes:
                ecartees.append({"heure": ligne["heure"], "champ": champ, "valeur": brutes[champ]})
            elif v is not None and not _plausible(v, bornes[champ]):
                ecartees.append({"heure": ligne["heure"], "champ": champ, "valeur": _lisible(v)})
            if champ in brutes or v is None or not _plausible(v, bornes[champ]):
                propre[champ] = None
        propres.append(propre)
        if all(propre[c] is not None for c in CHAMPS) and propre["heure"] in attendues:
            valides.append(propre)
        froid = propre["surface"] is not None and propre["surface"] <= gel
        if froid:
            codes.setdefault("gel", propre["heure"])
        if froid and propre["pluie_mm"] is not None and propre["pluie_mm"] >= SEUILS["pluie_verglas_mm_h"]["valeur"]:
            codes.setdefault("verglas", propre["heure"])
        seuil_givre = SEUILS["givre_rosee_moins_surface_c"]["valeur"]
        if froid and propre["rosee"] is not None and propre["rosee"] - propre["surface"] >= seuil_givre:
            codes.setdefault("givre", propre["heure"])
    neige = round(sum(x["neige_kg_m2"] or 0 for x in propres), 3)
    if neige >= SEUILS["neige_nuit_kg_m2"]["valeur"]:
        codes["neige"] = next(x["heure"] for x in propres if (x["neige_kg_m2"] or 0) > 0)
    alertes = [c for c in ("verglas", "givre", "neige") if c in codes]
    motifs = [
        {"code": c, "texte": MOTIFS[c], "des": codes[c]} for c in (alertes or (["gel"] if "gel" in codes else []))
    ]
    incomplet = len(valides) < SEUILS["couverture_pas_d_alerte"]["valeur"] * len(attendues)
    niveau = "alerte" if alertes else "incomplet" if incomplet else "vigilance" if motifs else "rien"
    return {
        "niveau": niveau, "motifs": motifs, "incomplet": incomplet, "heures_valides": len(valides),
        "heures_attendues": len(attendues), "ecartees": ecartees, "premiere_heure_gel": codes.get("gel"),
        "surface_min": min((x["surface"] for x in propres if x["surface"] is not None), default=None),
        "air_min": min((x["air"] for x in propres if x["air"] is not None), default=None),
        "neige_totale_kg_m2": neige,
    }  # fmt: skip


# --- Rédaction ------------------------------------------------------------------------------------------------------


def _heure(h):
    return f"{h.astimezone(PARIS).hour} h"


def _nombre(v, unite, decimales=1):
    if v is None:
        return "—"
    texte = f"{v:.{decimales}f}".replace(".", ",").replace("-", "−")
    return f"{'−0,0' if texte == '−0,0' else texte} {unite}"


def _titre_nuit(nuit):
    lendemain = nuit + timedelta(days=1)
    mois = "" if lendemain.month == nuit.month else f" {MOIS[nuit.month - 1]}"
    return (f"nuit du {JOURS[nuit.weekday()]} {nuit.day}{mois} au {JOURS[lendemain.weekday()]} {lendemain.day} "
            f"{MOIS[lendemain.month - 1]}")  # fmt: skip


def rediger(commune, nuit, avis, heures, reseau):
    """Courriel du bulletin : objet, texte brut et HTML (même contenu ; valeurs écartées jamais affichées)."""
    titre = _titre_nuit(nuit)
    if avis["niveau"] == "alerte":
        noms = {"verglas": "verglas", "givre": "givre", "neige": "neige"}
        tete = "Alerte " + " et ".join(noms[m["code"]] for m in avis["motifs"])
    elif avis["niveau"] == "vigilance":
        tete = "Vigilance gel"
    elif avis["niveau"] == "rien":
        tete = "Pas d'alerte"
    else:
        tete = "Prévision incomplète"
    objet = f"{tete} – {titre} – {commune['nom']}"
    resume = []
    for m in avis["motifs"]:
        detail = f"{m['texte']}, dès {_heure(m['des'])}"
        if m["code"] == "neige":
            detail += f" (environ {_nombre(avis['neige_totale_kg_m2'], 'cm')} sur la nuit)"
        resume.append(detail + ".")
    if avis["niveau"] == "rien":
        resume.append("Ni verglas, ni givre, ni neige estimés, et surface du modèle AROME au-dessus de 0 °C toute la "
                      "nuit.")  # fmt: skip
    if avis["incomplet"]:
        lisibles = f"{avis['heures_valides']} heures lisibles sur {avis['heures_attendues']}"
        resume.append(
            f"Prévision incomplète : {lisibles}. Ce bulletin ne permet pas de conclure à l'absence de risque."
        )
    if avis["ecartees"]:
        n = len(avis["ecartees"])
        pl = "s" if n > 1 else ""
        resume.append(f"{n} valeur{pl} du modèle écartée{pl} comme invraisemblable{pl} (défaut de donnée), "
                      "notée « écartée » ci-dessous.")  # fmt: skip
    if avis["surface_min"] is not None:
        resume.append(f"Surface du modèle AROME la plus basse : {_nombre(avis['surface_min'], '°C')} ; "
                      f"air le plus bas : {_nombre(avis['air_min'], '°C')}.")  # fmt: skip
    par_heure = {x["heure"]: x for x in heures}
    ecartees = {(x["heure"], x["champ"]) for x in avis["ecartees"]}
    instants = heures_de_nuit(nuit)
    bruts = [_heure(h) for h in instants]
    libelles = [  # retour à l'heure d'hiver : deux « 2 h », distinguées
        f"{x} ({'été' if h.astimezone(PARIS).dst() else 'hiver'})" if bruts.count(x) > 1 else x
        for x, h in zip(bruts, instants, strict=True)
    ]

    def cellule(x, champ, unite):
        return "écartée" if (x.get("heure"), champ) in ecartees else _nombre(x.get(champ), unite)

    lignes = []
    for libelle, h in zip(libelles, instants, strict=True):
        x = par_heure.get(h, {})
        lignes.append([libelle, cellule(x, "air", "°C"), cellule(x, "surface", "°C"), cellule(x, "pluie_mm", "mm"),
                       cellule(x, "neige_kg_m2", "cm")])  # fmt: skip
    reseau_local = reseau.astimezone(PARIS)
    source = (f"Source : Météo-France, modèle AROME (maille de 2,5 km), prévision du {reseau_local.day} "
              f"{MOIS[reseau_local.month - 1]} à {reseau_local.hour} h, données publiques sous Licence Ouverte 2.0 "
              "(meteo.data.gouv.fr). Neige en équivalent approximatif de neige fraîche.")  # fmt: skip
    lecture = (f"{GRANDEUR} Ce bulletin donne la prévision du modèle au point de la commune : aucun capteur n'est "
               "posé sur vos routes et la prévision n'est pas calée sur vos relevés. Il aide à décider des patrouilles "
               "sans les remplacer, et n'engage pas notre responsabilité sur l'état des routes.")  # fmt: skip
    entete = ["Heure", "Air", "Surface", "Pluie", "Neige"]
    largeurs = [max(6, *(len(x) + 1 for x in libelles)), 9, 9, 8, 8]
    tableau = [" ".join(c.ljust(n) for c, n in zip(entete, largeurs, strict=True)).rstrip()]
    tableau += [" ".join(c.ljust(n) for c, n in zip(ligne, largeurs, strict=True)).rstrip() for ligne in lignes]
    texte = "\n".join(
        [f"{tete} – {titre} – {commune['nom']}", "", *resume, "", "Prévision heure par heure (heure de Paris) :", "",
         *tableau, "", lecture, "", source, "", "L'équipe Oskvarden"]
    )  # fmt: skip
    e = lambda s: html.escape(str(s), quote=False)  # noqa: E731
    couleur = {"alerte": "#b42318", "vigilance": "#b54708", "rien": "#067647", "incomplet": "#475467"}[avis["niveau"]]
    cellules = "".join(
        "<tr>" + "".join(f'<td style="padding:4px 10px;border-top:1px solid #eaecf0">{e(c)}</td>' for c in ligne)
        + "</tr>" for ligne in lignes
    )  # fmt: skip
    entetes = "".join(f'<th style="padding:4px 10px;text-align:left;color:#475467">{e(c)}</th>' for c in entete)
    html_ = (
        '<div style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;color:#101828;max-width:620px">'
        f'<p style="font-size:18px;font-weight:600;color:{couleur};margin:0 0 4px">{e(tete)}</p>'
        f'<p style="margin:0 0 16px;color:#475467">{e(titre)} – {e(commune["nom"])}</p>'
        + "".join(f'<p style="margin:0 0 8px">{e(r)}</p>' for r in resume)
        + '<p style="margin:16px 0 6px;font-weight:600">Prévision heure par heure (heure de Paris)</p>'
        f'<table style="border-collapse:collapse;font-variant-numeric:tabular-nums"><tr>{entetes}</tr>{cellules}'
        "</table>"
        f'<p style="margin:16px 0 8px;color:#475467">{e(lecture)}</p>'
        f'<p style="margin:0 0 16px;color:#475467;font-size:13px">{e(source)}</p>'
        "<p>L'équipe Oskvarden</p></div>"
    )  # fmt: skip
    return {"objet": objet, "texte": texte, "html": html_}


# --- Données AROME et envoi (réseau, eccodes) -----------------------------------------------------------------------


def url_paquet(reseau, sous_paquet, nom):
    r = reseau.strftime("%Y-%m-%dT%H") + "%3A00%3A00Z"
    return f"{BASE}/{r}/arome/0025/{sous_paquet}/arome__0025__{sous_paquet}__{nom}__{r}.grib2"


def _existe(url):
    requete = urllib.request.Request(url, method="HEAD", headers={"User-Agent": AGENT})
    try:
        with urllib.request.urlopen(requete, timeout=60) as r:
            return r.status == 200
    except urllib.error.HTTPError:
        return False


def choisir_reseau(nuit, maintenant):
    """Réseau le plus récent dont tous les paquets de la nuit sont publiés (premier et dernier vérifiés)."""
    for reseau in reseaux_candidats(maintenant):
        echeances = echeances_de_nuit(reseau, nuit)
        if echeances[0] - 1 < 1 or echeances[-1] > 51:
            continue
        noms = paquets(range(echeances[0] - 1, echeances[-1] + 1))
        if all(_existe(url_paquet(reseau, sp, n)) for sp in ("SP1", "SP2") for n in (noms[0], noms[-1])):
            return reseau, noms
    return None, []


def lire_point(reseau, noms, commune, dossier):
    import eccodes  # seulement pour le calcul réel

    voulus = {"2t", "t", "2d", "tp", "tsnowp", "tgrp"}
    valeurs = {}
    for sp in ("SP1", "SP2"):
        for nom in noms:
            fichier = Path(dossier) / f"{sp}_{nom}.grib2"
            requete = urllib.request.Request(url_paquet(reseau, sp, nom), headers={"User-Agent": AGENT})
            with urllib.request.urlopen(requete, timeout=300) as r, open(fichier, "wb") as f:
                while bloc := r.read(1 << 20):
                    f.write(bloc)
            with open(fichier, "rb") as f:
                while (g := eccodes.codes_grib_new_from_file(f)) is not None:
                    court = eccodes.codes_get(g, "shortName")
                    if court in voulus and eccodes.codes_get(g, "typeOfLevel") in {"surface", "heightAboveGround"}:
                        pas = int(str(eccodes.codes_get(g, "stepRange")).split("-")[-1])
                        point = eccodes.codes_grib_find_nearest(g, commune["lat"], commune["lon"])[0]
                        valeurs.setdefault(court, {})[pas] = point["value"]
                    eccodes.codes_release(g)
            fichier.unlink()
    return valeurs


def hauteur_horaire(cumuls, e):
    """Hauteur de l'heure `e` depuis les cumuls BRUTS : (valeur, None), (None, None) si une valeur manque, ou
    (None, valeur brute fautive) si un cumul est hors bornes, non fini, ou baisse (relecture 6100 : valider avant de
    soustraire ; des cumuls à −100 toute la nuit donnaient des hauteurs nulles)."""
    bornes = SEUILS["cumul_plausible_kg_m2"]["valeur"]
    avant, ici = cumuls.get(e - 1), cumuls.get(e)
    for v in (avant, ici):
        if v is not None and not _plausible(v, bornes):
            return None, _lisible(v)
    if avant is None or ici is None:
        return None, None
    if ici < avant:
        return None, f"cumul en baisse ({avant} puis {ici})"
    return round(ici - avant, 3), None


def construire_heures(reseau, nuit, valeurs):
    """Valeurs brutes au point (K, kg/m² cumulés) -> heures de nuit en °C et en hauteurs horaires.

    Chaque valeur brute est validée avant conversion ; une valeur fautive est notée dans `ecartees_brutes` (champ ->
    valeur), qu'`evaluer` compte comme écartée et qui rend l'heure illisible. Une valeur absente reste None."""

    def kelvin(champ, e):
        v = valeurs.get(champ, {}).get(e)
        if v is None:
            return None, None
        return (round(v - 273.15, 2), None) if math.isfinite(v) else (None, _lisible(v))

    heures = []
    for h, e in zip(heures_de_nuit(nuit), echeances_de_nuit(reseau, nuit), strict=True):
        ligne, fautes = {"heure": h}, {}
        for champ, court in (("air", "2t"), ("surface", "t"), ("rosee", "2d")):
            ligne[champ], faute = kelvin(court, e)
            if faute is not None:
                fautes[champ] = faute
        (total, f_tp), (solide, f_neige) = (hauteur_horaire(valeurs.get(c, {}), e) for c in ("tp", "tsnowp"))
        grains, f_gresil = hauteur_horaire(valeurs["tgrp"], e) if "tgrp" in valeurs else (0.0, None)
        faute_pluie = next((f for f in (f_tp, f_neige, f_gresil) if f is not None), None)
        if f_neige is not None:
            fautes["neige_kg_m2"] = f_neige
        if faute_pluie is not None:
            fautes["pluie_mm"] = faute_pluie
        liquide = None if None in (total, solide, grains) else round(max(total - solide - grains, 0), 3)
        ligne |= {"pluie_mm": liquide, "neige_kg_m2": solide}
        if fautes:
            ligne["ecartees_brutes"] = fautes
        heures.append(ligne)
    return heures


def _serialiser(objet):
    if isinstance(objet, datetime):
        return objet.isoformat()
    raise TypeError(type(objet))


def calculer(commune_id, nuit, maintenant):
    commune = COMMUNES[commune_id]
    reseau, noms = choisir_reseau(nuit, maintenant)
    if reseau is None:
        raise SystemExit("aucun réseau AROME publié ne couvre la nuit : rien n'est envoyé")
    with tempfile.TemporaryDirectory(prefix="arome-") as dossier:
        echeances = echeances_de_nuit(reseau, nuit)
        valeurs = lire_point(reseau, noms, commune, dossier)
    valeurs = {c: {e: v for e, v in s.items() if echeances[0] - 1 <= e <= echeances[-1]} for c, s in valeurs.items()}
    heures = construire_heures(reseau, nuit, valeurs)
    avis = evaluer(heures, nuit)
    courriel = rediger(commune, nuit, avis, heures, reseau)
    return {
        "tache": 5896, "commune": commune_id, "nuit": nuit.isoformat(), "reseau": reseau.isoformat(),
        "calcule_le": maintenant.isoformat(), "paquets": noms, "avis": avis, "heures": heures, **courriel,
    }  # fmt: skip


# --- Livraison : service d'envoi Apps Script de la boîte de l'activité (apps-script/Code.gs) ------------------------
#
# Voie Jira du 9/12 retirée : la notification JSM de l'offre Free arrivait sans le texte du bulletin. Le service
# Apps Script envoie le courriel complet par MailApp depuis la boîte de l'activité, une seule fois par clé
# `commune:nuit` (verrou et registre du script : deux passages qui se chevauchent ou une relance après un échec de
# publication n'envoient pas deux fois), puis retrouve le message dans la boîte de test et compare son texte.
# Trois témoins distincts, dans le nom de l'artefact : `-execute`, `-transmis`, `-recu` (seul jour livré).


def appeler_service(url, corps, ouvrir=urllib.request.urlopen):
    """POST JSON à l'Application Web (le jeton est dans le corps : une Application Web ne lit pas les en-têtes).
    La redirection 302 d'Apps Script vers sa réponse est suivie en GET par urllib, comme le service l'attend."""
    requete = urllib.request.Request(
        url, data=json.dumps(corps, ensure_ascii=False).encode(), method="POST",
        headers={"Content-Type": "application/json", "User-Agent": AGENT},
    )  # fmt: skip
    with ouvrir(requete, timeout=120) as r:
        return json.loads(r.read().decode())


def livrer(bulletin, url, jeton, ouvrir=urllib.request.urlopen, dormir=None, essais=10, pause=30):
    """Envoie le bulletin une fois par nuit et vérifie sa réception complète ; rend le témoin du passage."""
    import time as horloge

    dormir = dormir or horloge.sleep
    commun = {"jeton": jeton, "cle": f"{bulletin['commune']}:{bulletin['nuit']}", "objet": bulletin["objet"],
              "texte": bulletin["texte"]}  # fmt: skip
    envoi = appeler_service(url, {**commun, "action": "envoyer", "html": bulletin["html"]}, ouvrir)
    if not envoi.get("ok"):
        return {"execution": True, "transport": "echec", "reception": "absent", "erreur": envoi.get("erreur", "?")}
    temoin = {"execution": True, "transport": "deja" if envoi.get("deja") else "envoye", "reception": "absent"}
    # Relecture 6100 : au créneau de rattrapage, le bulletin recalculé peut différer de celui déjà envoyé (réseau AROME
    # plus récent). Le service vérifie avec le bulletin enregistré à l'envoi et rend sa référence : le témoin la garde.
    objet_envoye = (envoi.get("reference") or {}).get("objet") or bulletin["objet"]
    temoin |= {"objet_envoye": objet_envoye, "bulletin_recalcule_differe": objet_envoye != bulletin["objet"]}
    # Tâche 7095 (relecture Codex) : heure de l'envoi initial de la nuit, rendue par le service même en « deja » ; c'est
    # elle que mesure la ponctualité, jamais l'heure de l'artefact d'une revérification.
    if envoye_le := (envoi.get("reference") or {}).get("envoye_le"):
        temoin["envoye_le"] = envoye_le
    for _ in range(essais):
        dormir(pause)
        try:
            verif = appeler_service(url, {**commun, "action": "verifier"}, ouvrir)
        except (OSError, ValueError) as erreur:  # l'envoi a été accepté : seul le témoin de réception manque
            temoin["erreur"] = f"verifier : {type(erreur).__name__}"
            continue
        if verif.get("recu"):
            temoin["reception"] = "complet" if verif.get("complet") else "tronque"
            if verif.get("complet"):
                break
    return temoin


PREFIXE_ARTEFACT = "bulletin-hl10-"
RELEVE = Path(__file__).resolve().parent / "releves" / "bulletin-livre.json"
# Tâche 6217 : le workflow tourne dans un dépôt PUBLIC minimal (coureurs standard gratuits), construit et publié par
# `depot_public.py` ; le dépôt privé n'a plus de workflow du bulletin (aucune minute du forfait du compte).
DEPOT_PUBLIC = "maoxor/bulletin-nuit-arome"
CRON = (
    f"40 12 * * * et 10 14 * * * (UTC), GitHub Actions du dépôt public {DEPOT_PUBLIC}, "
    ".github/workflows/bulletin-hl10.yml ; actif seulement si la variable du dépôt HL10_BULLETIN vaut « actif »"
)
_NOM = re.compile(r"^bulletin-hl10-(\d{4}-\d{2}-\d{2})-(recu|transmis|execute)$")


def nom_artefact(jour, temoin):
    if temoin.get("reception") == "complet" and temoin.get("transport") in ("envoye", "deja"):
        etape = "recu"
    elif temoin.get("transport") in ("envoye", "deja"):
        etape = "transmis"
    else:
        etape = "execute"
    return f"{PREFIXE_ARTEFACT}{jour.isoformat()}-{etape}"


def releve_livraisons(artefacts, aujourd_hui, adresse_masquee="", preuve="", *, executions_planifiees):
    """Jours livrés = jours dont un passage PLANIFIÉ de `main` a retrouvé le bulletin complet dans la boîte de test.

    Relecture 6100 : un artefact `-recu` d'un lancement manuel ou d'une autre branche ne prouve pas que la tâche
    planifiée tourne seule ; seuls comptent ceux dont l'exécution figure dans `executions_planifiees` (numéros des
    exécutions `schedule` de `bulletin-hl10.yml` sur `main`) et dont la branche est `main`. Les autres sont listés dans
    `hors_preuve`, jamais comptés.

    Écrit aussi les champs que lit `defaut_preuve_bulletin` d'`envoi.py` (contre-vérification 5809) : `adresse_test`
    (masquée, jamais en clair), `preuve` (copie reçue, dans `releves/`), `cron` et `livraisons` (jour et justificatif,
    tâche 6024)."""
    etapes, executions, hors_preuve = {}, {}, []
    for a in artefacts:
        m = _NOM.match(a["name"])
        if not m or a.get("expired"):
            continue
        run = a.get("workflow_run") or {}
        if run.get("id") not in executions_planifiees or run.get("head_branch") != "main":
            hors_preuve.append(a["name"])
            continue
        etapes.setdefault(m.group(1), set()).add(m.group(2))
        if m.group(2) == "recu":
            executions.setdefault(m.group(1), run["id"])
    jours = sorted(j for j, e in etapes.items() if "recu" in e and date.fromisoformat(j) <= aujourd_hui)
    transmis = sorted(j for j, e in etapes.items() if "transmis" in e and "recu" not in e)
    veille = (aujourd_hui - timedelta(days=1)).isoformat() in jours
    # Relecture Codex de 5809 (tâche 6024) : chaque livraison porte son justificatif (le témoin `-recu` du jour), et le
    # lot n'est prêt qu'avec 3 jours reçus consécutifs finissant la veille ou le jour même (`defaut_preuve_bulletin`).
    livres = {date.fromisoformat(j) for j in jours}
    fin = aujourd_hui if aujourd_hui in livres else aujourd_hui - timedelta(days=1)
    suite = all(fin - timedelta(days=n) in livres for n in range(3))
    return {
        "tache": 5896, "releve_le": aujourd_hui.isoformat(), "jours": jours, "jours_livres": len(jours),
        "veille_livree": veille, "transmis_sans_reception": transmis,
        "voie": "Apps Script de la boîte de l'activité (MailApp), réception vérifiée dans la boîte de test",
        "adresse_test": adresse_masquee, "preuve": preuve, "cron": CRON,
        "livraisons": [{"jour": j, "justificatif": f"{PREFIXE_ARTEFACT}{j}-recu", "execution": executions[j]}
                       for j in jours],
        "hors_preuve": sorted(hors_preuve),
        "pret_pour_un_lot": suite and "@" in adresse_masquee and bool(preuve),
    }  # fmt: skip


# --- Ponctualité (tâche 7095) -----------------------------------------------------------------------------------------
# Constat du 12/12/2026 : les créneaux planifiés de 12:40 et 14:10 UTC sont partis vers 06:06 et 07:03 UTC le lendemain,
# deux jours de suite. La sonde de disponibilité lance désormais le workflow à 13:45 (Paris) par `workflow_dispatch`,
# entrée `origine: sonde`, que le titre de l'exécution porte (« Bulletin HL10 (sonde) »). Relecture Codex de 7095 : le
# titre seul ne prouve rien (un lancement manuel peut porter `origine=sonde`) ; une exécution n'est « de la sonde » que
# si son identifiant est celui que GitHub a rendu à la sonde au lancement (`execution` des `declenchements` de son
# /api/etat, tâche 7376), et l'heure de livraison est celle de l'ENVOI INITIAL rendue par le service d'envoi
# (`envoye_le`), jamais celle de l'artefact d'une revérification. Avant le premier lot (6368) : cinq jours consécutifs
# à l'heure après activation, jours sans départ comptés comme des échecs (`pret_pour_lot`, tâche 7376).
CRENEAU = time(13, 45)  # lancement de la sonde (`heure_declenchement` du témoin HL10-BULLETIN)
# Premier contrôle de la sonde (`heure_debut` du témoin HL10-BULLETIN) ; aussi la fin de la fenêtre réservée à la
# sonde : une exécution planifiée partie avant n'envoie rien quand la sonde lance (garde du workflow, `1500`, 7376).
LIMITE_PONCTUELLE = time(15, 0)
JOURS_EXIGES = 5  # jours consécutifs à l'heure après activation avant le premier lot (6368)
SONDE_ETAT = "https://sonde-disponibilite.portefeuille-ia.workers.dev/api/etat"
RELEVE_PONCTUALITE = RELEVE.parent / "ponctualite-bulletin.json"


def _paris(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(PARIS)


def lancement_de_la_sonde(runs, declenchement):
    """Exécution `workflow_dispatch` de main dont l'identifiant est celui que GitHub a rendu à la sonde au lancement
    (`execution`, `return_run_details`). Tâche 7376 (relecture Codex) : le titre et la fenêtre ne suffisent pas, un
    lancement manuel titré « (sonde) » une seconde avant le vrai était retenu ; sans identifiant, rien n'est
    attribué."""
    if not declenchement or not declenchement.get("ok") or not declenchement.get("execution"):
        return None
    for r in runs:
        if (r["id"] == declenchement["execution"] and r.get("event") == "workflow_dispatch"
                and r.get("head_branch") == "main"):  # fmt: skip
            return r
    return None


def executions_automatiques(runs, declenchements):
    """Exécutions de `main` lancées sans personne : planifiées, ou rapprochées d'un lancement de la sonde."""
    planifiees = {r["id"] for r in runs if r.get("head_branch") == "main" and r.get("event") == "schedule"}
    sonde = {r["id"] for d in declenchements if (r := lancement_de_la_sonde(runs, d))}
    return planifiees | sonde


def ponctualite(runs, temoins, declenchements, debut, fin):
    """Par jour de Paris de `debut` à `fin` : lancement de la sonde (création, démarrage, retard au démarrage depuis
    13:45), exécutions planifiées parties avant (créneaux retardés), heure de l'envoi initial du bulletin de la nuit
    (service d'envoi) et réception complète. À l'heure : démarré et envoyé entre 13:45 et 15:00, réception vue."""
    par_jour = {d["jour"]: d for d in declenchements if d.get("ok")}
    jours, jour = [], debut
    while jour <= fin:
        creneau, limite = datetime.combine(jour, CRENEAU, PARIS), datetime.combine(jour, LIMITE_PONCTUELLE, PARIS)
        declenchement = par_jour.get(jour.isoformat())
        r = lancement_de_la_sonde(runs, declenchement)
        lancement = None
        if r:
            demarre = _paris(r.get("run_started_at") or r["created_at"])
            lancement = {"execution": r["id"], "declenche_a": _paris(declenchement["le"]).strftime("%H:%M"),
                         "cree_a": _paris(r["created_at"]).strftime("%H:%M"), "demarre_a": demarre.strftime("%H:%M"),
                         "retard_min": max(0, int((demarre - creneau).total_seconds() // 60))}  # fmt: skip
        planifiees = [(x, _paris(x.get("run_started_at") or x["created_at"])) for x in runs
                      if x.get("event") == "schedule" and x.get("head_branch") == "main"]  # fmt: skip
        matin = [{"execution": x["id"], "origine": "schedule", "demarre_a": h.strftime("%H:%M")}
                 for x, h in sorted(planifiees, key=lambda xh: xh[1]) if h.date() == jour and h < creneau]  # fmt: skip
        du_jour = [t for t in temoins if t.get("jour") == jour.isoformat()]
        envois = [datetime.fromtimestamp(t["envoye_le"] / 1000, PARIS) for t in du_jour if t.get("envoye_le")]
        envoi = min(envois) if envois else None
        recu = any(t.get("reception") == "complet" for t in du_jour)
        a_l_heure = bool(lancement and envoi and recu and creneau <= demarre <= limite and creneau <= envoi <= limite)
        jours.append({"jour": jour.isoformat(), "declenchement": lancement and lancement["declenche_a"],
                      "lancement": lancement, "matin": matin,
                      "envoi_initial_a": envoi.strftime("%H:%M") if envoi else None, "recu": recu,
                      "a_l_heure": a_l_heure})  # fmt: skip
        jour += timedelta(days=1)
    activation = next((i for i, j in enumerate(jours) if j["lancement"]), None)
    serie = 0
    if activation is not None:
        for j in reversed(jours[activation:]):
            if not j["a_l_heure"]:
                break
            serie += 1
    return {"tache": 7095, "creneau": CRENEAU.strftime("%H:%M"), "limite": LIMITE_PONCTUELLE.strftime("%H:%M"),
            "jours_mesures": len(jours), "lancements_sonde": sum(bool(j["lancement"]) for j in jours),
            "a_l_heure": sum(j["a_l_heure"] for j in jours),
            "activation": jours[activation]["jour"] if activation is not None else None,
            "jours_depuis_activation": len(jours) - activation if activation is not None else 0,
            "serie_a_l_heure": serie, "jours_exiges": JOURS_EXIGES, "pret_pour_lot": serie >= JOURS_EXIGES,
            "jours": jours}  # fmt: skip


def dernier_jour_clos(maintenant):
    """Dernier jour de Paris dont la fenêtre de la sonde est close (15:00) : le jour courant n'est jugé qu'après."""
    maintenant = maintenant.astimezone(PARIS)
    return maintenant.date() if maintenant.time() >= LIMITE_PONCTUELLE else maintenant.date() - timedelta(days=1)


def code_de_sortie(mesure, exiger):
    """`--exiger-cinq-jours` (condition du premier lot 6368) : 1 tant que la série n'est pas atteinte."""
    return 1 if exiger and not mesure["pret_pour_lot"] else 0


def lire_declenchements(adresse=SONDE_ETAT, ouvrir=urllib.request.urlopen):
    """Lancements de la sonde (`declenchements` de /api/etat, témoin HL10-BULLETIN) ; liste vide si la sonde ne répond
    pas : aucun lancement n'est alors compté comme automatique (jamais un faux positif)."""
    try:
        with ouvrir(urllib.request.Request(adresse, headers={"User-Agent": AGENT}), timeout=30) as r:
            etat = json.loads(r.read().decode())
    except (OSError, ValueError) as erreur:
        print(f"sonde injoignable ({type(erreur).__name__}) : lancements de la sonde non comptés", file=sys.stderr)
        return []
    return [d for d in etat.get("declenchements") or [] if d.get("controle") == "HL10-BULLETIN"]


def temoin_de_l_artefact(artefact):
    """Témoin (`temoin.json`) d'un artefact du dépôt public : nuit, transport, réception, `envoye_le` s'il est connu."""
    import io
    import subprocess
    import zipfile

    brut = subprocess.run(["gh", "api", f"repos/{DEPOT_PUBLIC}/actions/artifacts/{artefact['id']}/zip"],
                          check=True, capture_output=True).stdout  # fmt: skip
    with zipfile.ZipFile(io.BytesIO(brut)) as z:
        if "temoin.json" not in z.namelist():
            return None
        t = json.loads(z.read("temoin.json"))
    return {
        "execution": (artefact.get("workflow_run") or {}).get("id"),
        "jour": t.get("nuit"),
        "transport": t.get("transport"),
        "reception": t.get("reception"),
        "envoye_le": t.get("envoye_le"),
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sous = p.add_subparsers(dest="commande", required=True)
    c = sous.add_parser("calculer")
    c.add_argument("--commune", default="loudes", choices=sorted(COMMUNES))
    c.add_argument("--nuit", type=date.fromisoformat, default=None, help="date du soir, heure de Paris")
    c.add_argument("--sortie", type=Path, default=Path("bulletin.json"))
    s = sous.add_parser("livrer", help="envoie par le service Apps Script et vérifie la réception")
    s.add_argument("bulletin", type=Path)
    s.add_argument("--temoin", type=Path, default=Path("temoin.json"))
    r = sous.add_parser(
        "releve", help="écrit releves/bulletin-livre.json depuis les artefacts du dépôt public (gh connecté)"
    )
    r.add_argument("--adresse-masquee", default="", help="adresse de test masquée (e…@…), jamais en clair")
    r.add_argument("--preuve", default="", help="copie reçue du bulletin, fichier de releves/")
    t = sous.add_parser("ponctualite", help="écrit releves/ponctualite-bulletin.json (lancement et livraison par jour)")
    t.add_argument(
        "--depuis",
        type=date.fromisoformat,
        default=None,
        help="premier jour mesuré (défaut : dernier jour clos moins 13 jours)",
    )
    t.add_argument(
        "--exiger-cinq-jours",
        action="store_true",
        help="sortie 1 tant que manquent cinq jours consécutifs à l'heure après activation (lot 6368)",
    )
    a = p.parse_args(argv)
    if a.commande in ("releve", "ponctualite"):
        import subprocess  # seulement pour le relevé

        def gh(chemin, filtre):
            sortie = subprocess.run(["gh", "api", "--paginate", chemin, "--jq", filtre], check=True,
                                    capture_output=True, text=True).stdout  # fmt: skip
            return [json.loads(ligne) for ligne in sortie.splitlines() if ligne.strip()]

        artefacts = gh(f"repos/{DEPOT_PUBLIC}/actions/artifacts?per_page=100",
                       f'.artifacts[] | select(.name | startswith("{PREFIXE_ARTEFACT}")) | {{id, name, expired, '
                       "created_at, workflow_run}")  # fmt: skip
        runs = gh(
            f"repos/{DEPOT_PUBLIC}/actions/workflows/bulletin-hl10.yml/runs?branch=main&per_page=100",
            ".workflow_runs[] | {id, event, display_title, head_branch, created_at, run_started_at, conclusion}",
        )
        declenchements = lire_declenchements()
        if a.commande == "ponctualite":
            fin = dernier_jour_clos(datetime.now(PARIS))
            debut = a.depuis or fin - timedelta(days=13)
            temoins = [t for art in artefacts if not art.get("expired") and (m := _NOM.match(art["name"]))
                       and debut.isoformat() <= m.group(1) <= fin.isoformat()
                       and (t := temoin_de_l_artefact(art))]  # fmt: skip
            mesure = ponctualite(runs, temoins, declenchements, debut, fin)
            RELEVE_PONCTUALITE.write_text(json.dumps(mesure, ensure_ascii=False, indent=1) + "\n")
            print(json.dumps(mesure, ensure_ascii=False))
            return code_de_sortie(mesure, a.exiger_cinq_jours)
        releve = releve_livraisons(artefacts, datetime.now(PARIS).date(), a.adresse_masquee, a.preuve,
                                   executions_planifiees=executions_automatiques(runs, declenchements))  # fmt: skip
        RELEVE.write_text(json.dumps(releve, ensure_ascii=False, indent=1) + "\n")
        print(json.dumps(releve, ensure_ascii=False))
        return 0
    if a.commande == "calculer":
        maintenant = datetime.now(UTC)
        nuit = a.nuit or maintenant.astimezone(PARIS).date()
        resultat = calculer(a.commune, nuit, maintenant)
        a.sortie.write_text(json.dumps(resultat, ensure_ascii=False, indent=1, default=_serialiser) + "\n")
        print(resultat["objet"])
        print(f"réseau {resultat['reseau']}, {resultat['avis']['heures_valides']} heures valides")
        return 0
    url, jeton = os.environ.get("HL10_SERVICE_URL"), os.environ.get("HL10_SERVICE_JETON")
    if not url or not jeton:
        print("HL10_SERVICE_URL ou HL10_SERVICE_JETON absent : rien n'est envoyé", file=sys.stderr)
        return 2
    bulletin = json.loads(a.bulletin.read_text())
    try:
        temoin = livrer(bulletin, url, jeton)
    except (OSError, ValueError) as erreur:  # réseau ou réponse illisible : le témoin le dit, sans secret
        temoin = {"execution": True, "transport": "echec", "reception": "absent", "erreur": type(erreur).__name__}
    nom = nom_artefact(date.fromisoformat(bulletin["nuit"]), temoin)
    a.temoin.write_text(json.dumps({**temoin, "artefact": nom, "nuit": bulletin["nuit"]}, ensure_ascii=False) + "\n")
    if sortie_github := os.environ.get("GITHUB_OUTPUT"):
        with open(sortie_github, "a") as f:
            f.write(f"artefact={nom}\n")
    print(json.dumps(temoin, ensure_ascii=False))
    return 0 if nom.endswith("-recu") else 1


if __name__ == "__main__":
    sys.exit(main())
