#!/usr/bin/env python3
"""Calcul automatisé des indicateurs clés de performance (KPI) du projet.

Le script lit les tickets Linear de l'équipe (projet = incrément, cycle =
itération, estimation, groupes de labels), les pull requests, les exécutions de
CI et le rapport de couverture, ajoute un relevé à l'historique, publie :

  - <sortie>/index.html           tableau de bord statique (GitHub Pages)
  - <sortie>/data/kpi.json        dernières valeurs calculées
  - <sortie>/data/historique.json relevés successifs (burn-up, engagements)
  - resume.md                     résumé pour le récapitulatif du workflow

puis commente ou ouvre le ticket Linear « Alerte KPI » si un indicateur est en alerte.

Uniquement la bibliothèque standard de Python : rien à installer.

Usage :
  python kpi/kpi.py --config kpi/config.json --sortie site
  python kpi/kpi.py --demo --sortie apercu      # données fictives, hors ligne
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import json
import os
import random
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://api.github.com"
API_LINEAR = "https://api.linear.app/graphql"
FUSEAU = ZoneInfo("Europe/Paris")
TITRE_ALERTE = "Alerte KPI"
JOURS_ITERATION = 14


# --------------------------------------------------------------------------
# Outils
# --------------------------------------------------------------------------

def jour(texte: str | None) -> dt.date | None:
    if not texte:
        return None
    return dt.date.fromisoformat(texte[:10])


def instant(texte: str | None) -> dt.datetime | None:
    if not texte:
        return None
    return dt.datetime.fromisoformat(texte.replace("Z", "+00:00"))


def pct(x: float | None) -> str:
    return "n.d." if x is None else f"{x * 100:.0f} %"


def mediane(valeurs: list[float]) -> float | None:
    return statistics.median(valeurs) if valeurs else None


# --------------------------------------------------------------------------
# Collecte GitHub
# --------------------------------------------------------------------------

class GitHub:
    def __init__(self, jeton: str):
        self.jeton = jeton

    def rest(self, chemin: str, **params):
        url = f"{API}{chemin}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url)
        req.add_header("Authorization", f"Bearer {self.jeton}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "suivi-kpi-projet")
        try:
            with urllib.request.urlopen(req, timeout=60) as rep:
                return json.load(rep)
        except urllib.error.HTTPError as err:
            message = err.read().decode(errors="replace")[:500]
            raise RuntimeError(f"GitHub {err.code} sur {url} : {message}") from err

    def rest_pages(self, chemin: str, cle: str | None = None, max_pages: int = 30, **params):
        resultats = []
        for page in range(1, max_pages + 1):
            rep = self.rest(chemin, per_page=100, page=page, **params)
            lot = rep[cle] if cle else rep
            resultats.extend(lot)
            if len(lot) < 100:
                break
        return resultats


def linear(cle: str, requete: str, variables: dict) -> dict:
    corps = json.dumps({"query": requete, "variables": variables}).encode()
    req = urllib.request.Request(API_LINEAR, data=corps, method="POST")
    req.add_header("Authorization", cle)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "suivi-kpi-projet")
    try:
        with urllib.request.urlopen(req, timeout=60) as rep:
            reponse = json.load(rep)
    except urllib.error.HTTPError as err:
        message = err.read().decode(errors="replace")[:500]
        raise RuntimeError(f"Linear {err.code} : {message}") from err
    if reponse.get("errors"):
        raise RuntimeError(f"Linear GraphQL : {reponse['errors']}")
    return reponse["data"]


REQUETE_CYCLES = """
query($equipe: String!) {
  teams(filter: {key: {eq: $equipe}}) {
    nodes { cycles(includeArchived: true, first: 100) { nodes { name number startsAt endsAt } } }
  }
}
"""

REQUETE_TICKETS = """
query($equipe: String!, $curseur: String) {
  issues(filter: {team: {key: {eq: $equipe}}}, includeArchived: true, first: 100, after: $curseur) {
    pageInfo { hasNextPage endCursor }
    nodes {
      id identifier url createdAt completedAt trashed estimate
      state { name type }
      project { name }
      cycle { name number }
      labels(first: 10) { nodes { name parent { name } } }
    }
  }
}
"""


def titre_cycle(cycle: dict) -> str:
    return cycle["name"] or f"Cycle {cycle['number']}"


def collecter_linear(cle: str, cfg: dict) -> tuple[list[dict], list[dict]]:
    equipe, champs = cfg["linear"]["equipe"], cfg["champs"]
    noms_inc = [i["nom"] for i in cfg["increments"]]
    equipes = linear(cle, REQUETE_CYCLES, {"equipe": equipe})["teams"]["nodes"]
    if not equipes:
        raise RuntimeError(f"Équipe Linear {equipe} introuvable")
    # Linear donne les bornes des cycles en UTC : minuit à Paris tombe la veille.
    iterations = sorted(({
        "titre": titre_cycle(c),
        "debut": instant(c["startsAt"]).astimezone(FUSEAU).date().isoformat(),
        "duree": round((instant(c["endsAt"]) - instant(c["startsAt"])).total_seconds() / 86400),
    } for c in equipes[0]["cycles"]["nodes"]), key=lambda i: i["debut"])

    items, curseur = [], None
    while True:
        page = linear(cle, REQUETE_TICKETS, {"equipe": equipe, "curseur": curseur})["issues"]
        for n in page["nodes"]:
            if n["trashed"] or n["state"]["type"] == "canceled":
                continue
            groupes = {l["parent"]["name"]: l["name"] for l in n["labels"]["nodes"] if l["parent"]}
            projet = (n["project"] or {}).get("name", "")
            items.append({
                "id": n["id"],
                "numero": n["identifier"],
                "url": n["url"],
                "ouvert_le": n["createdAt"],
                "ferme_le": n["completedAt"],
                "statut": n["state"]["name"],
                "priorite": groupes.get(champs["priorite"]),
                "increment": next((nom for nom in noms_inc if projet == nom or projet.startswith(nom + " ")), None),
                "iteration": titre_cycle(n["cycle"]) if n["cycle"] else None,
                "points": n["estimate"],
                "type": groupes.get(champs["type"]),
                "severite": groupes.get(champs["severite"]),
                "recette": groupes.get(champs["recette"]),
                "lot": groupes.get(champs["lot"]),
            })
        if not page["pageInfo"]["hasNextPage"]:
            break
        curseur = page["pageInfo"]["endCursor"]
    return items, iterations


REQUETE_ALERTE = """
query($equipe: String!, $titre: String!) {
  teams(filter: {key: {eq: $equipe}}) { nodes { id } }
  issues(first: 1, filter: {team: {key: {eq: $equipe}}, title: {eq: $titre},
                            state: {type: {nin: ["completed", "canceled"]}}}) { nodes { id } }
}
"""


def alerter_linear(cle: str, cfg: dict, alertes: str) -> None:
    equipe = cfg["linear"]["equipe"]
    data = linear(cle, REQUETE_ALERTE, {"equipe": equipe, "titre": TITRE_ALERTE})
    ouvert = data["issues"]["nodes"]
    if alertes and ouvert:
        linear(cle, "mutation($i: CommentCreateInput!) { commentCreate(input: $i) { success } }",
               {"i": {"issueId": ouvert[0]["id"], "body": alertes}})
    elif alertes:
        linear(cle, "mutation($i: IssueCreateInput!) { issueCreate(input: $i) { success } }",
               {"i": {"teamId": data["teams"]["nodes"][0]["id"], "title": TITRE_ALERTE, "description": alertes}})
    elif ouvert:
        linear(cle, "mutation($i: CommentCreateInput!) { commentCreate(input: $i) { success } }",
               {"i": {"issueId": ouvert[0]["id"],
                      "body": "Tous les indicateurs sont revenus dans leurs seuils. Ticket à fermer au point d'équipe."}})


def est_agent(pr: dict, cfg: dict) -> bool:
    a = cfg["agent"]
    auteur = pr["user"]["login"]
    etiquettes = {e["name"] for e in pr.get("labels", [])}
    return (pr["user"].get("type") == "Bot" or auteur in a["comptes"]
            or pr["head"]["ref"].startswith(a["prefixe_branche"]) or a["etiquette"] in etiquettes)


def collecter_prs(gh: GitHub, cfg: dict) -> list[dict]:
    depot = cfg["depot"]
    debut = jour(cfg["date_debut_projet"])
    resultat = []
    for pr in gh.rest_pages(f"/repos/{depot}/pulls", state="closed", sort="updated", direction="desc"):
        fusion = instant(pr.get("merged_at"))
        if not fusion or fusion.date() < debut:
            continue
        avis = gh.rest_pages(f"/repos/{depot}/pulls/{pr['number']}/reviews")
        relue = any(
            a["state"] == "APPROVED" and a.get("user") and a["user"].get("type") == "User"
            and a["user"]["login"] != pr["user"]["login"] and a["user"]["login"] not in cfg["agent"]["comptes"]
            for a in avis)
        resultat.append({
            "numero": pr["number"], "titre": pr["title"], "url": pr["html_url"],
            "ouverte_le": pr["created_at"], "fusionnee_le": pr["merged_at"],
            "relue_par_humain": relue, "agent": est_agent(pr, cfg),
        })
    return resultat


def collecter_ci(gh: GitHub, cfg: dict) -> list[dict]:
    depuis = (dt.date.today() - dt.timedelta(days=cfg["fenetre_jours"])).isoformat()
    runs = gh.rest_pages(f"/repos/{cfg['depot']}/actions/runs", cle="workflow_runs", max_pages=10,
                         created=f">={depuis}")
    resultat = []
    for r in runs:
        if r["name"] == cfg["workflow_kpi_nom"] or r["status"] != "completed":
            continue
        debut, fin = instant(r.get("run_started_at")), instant(r.get("updated_at"))
        resultat.append({
            "branche": r["head_branch"], "conclusion": r["conclusion"],
            "date": r["created_at"],
            "minutes": max(0.0, (fin - debut).total_seconds() / 60) if debut and fin else 0.0,
        })
    return resultat


def lire_couverture(dossier: str | None) -> float | None:
    """Accepte un rapport Cobertura (coverage.xml) ou Istanbul (coverage-summary.json)."""
    if not dossier or not Path(dossier).exists():
        return None
    for f in Path(dossier).rglob("*"):
        if f.name.endswith(".xml"):
            try:
                taux = ET.parse(f).getroot().get("line-rate")
                if taux is not None:
                    return float(taux)
            except ET.ParseError:
                continue
        if f.name == "coverage-summary.json":
            return json.loads(f.read_text())["total"]["lines"]["pct"] / 100
    return None


def lire_saisie(chemin: str | None) -> list[dict]:
    if not chemin or not Path(chemin).exists():
        return []
    with open(chemin, encoding="utf-8") as f:
        return [l for l in csv.DictReader(f) if l.get("date") and not l["date"].startswith("#")]


# --------------------------------------------------------------------------
# Calcul des indicateurs
# --------------------------------------------------------------------------

def statut_haut(valeur, seuil):  # plus c'est haut, mieux c'est
    if valeur is None:
        return "nd"
    return "ok" if valeur >= seuil["ok"] else ("alerte" if valeur < seuil["alerte"] else "attention")


def statut_bas(valeur, seuil):  # plus c'est bas, mieux c'est
    if valeur is None:
        return "nd"
    return "ok" if valeur <= seuil["ok"] else ("alerte" if valeur >= seuil["alerte"] else "attention")


def calculer(d: dict, cfg: dict, historique: list[dict], aujourd_hui: dt.date) -> dict:
    v, s = cfg["valeurs"], cfg["seuils"]
    termine = set(v["statut_termine"])
    noms_inc = [i["nom"] for i in cfg["increments"]]
    items = d["items"]
    for i in items:
        i["termine"] = i["statut"] in termine

    anomalies = [i for i in items if i["type"] == v["type_anomalie"]]
    perimetre = [i for i in items if i["type"] != v["type_anomalie"] and i["increment"] in noms_inc
                 and i["priorite"] != v["priorite_hors_perimetre"]]
    sans_estimation = [i for i in perimetre if not i["points"]]
    pts = lambda lst: sum(i["points"] or 0 for i in lst)
    total, fait = pts(perimetre), pts([i for i in perimetre if i["termine"]])
    indisp = [i for i in perimetre if i["priorite"] == v["priorite_indispensable"]]

    # Planifié à date : chaque incrément contribue au prorata du temps écoulé.
    prevu = 0.0
    for inc in cfg["increments"]:
        debut, fin = jour(inc["debut"]), jour(inc["fin"])
        part = min(1.0, max(0.0, ((aujourd_hui - debut).days + 1) / ((fin - debut).days + 1)))
        prevu += part * pts([i for i in perimetre if i["increment"] == inc["nom"]])
    tenue = fait / prevu if prevu else None

    # Vélocité par itération terminée.
    iterations = d["iterations"]
    velocites = []
    for it in iterations:
        fin_it = jour(it["debut"]) + dt.timedelta(days=it["duree"] - 1)
        if fin_it >= aujourd_hui:
            continue
        faits = [i for i in perimetre if i["termine"] and i["iteration"] == it["titre"]]
        # Fiabilité d'engagement : tickets prévus au premier relevé de l'itération.
        releves = [h for h in historique if jour(it["debut"]) <= jour(h["date"]) <= fin_it]
        if releves:
            engages = {k: p for k, (iteration, _, p) in releves[0]["items"].items() if iteration == it["titre"]}
        else:
            engages = {i["id"]: i["points"] or 0 for i in perimetre if i["iteration"] == it["titre"]}
        par_id = {i["id"]: i for i in perimetre}
        tenus = sum(p for k, p in engages.items() if k in par_id and par_id[k]["termine"]
                    and (not par_id[k]["ferme_le"] or jour(par_id[k]["ferme_le"]) <= fin_it))
        velocites.append({"iteration": it["titre"], "debut": it["debut"], "fin": fin_it.isoformat(),
                          "points": pts(faits), "engages": sum(engages.values()),
                          "fiabilite": (tenus / sum(engages.values())) if sum(engages.values()) else None})
    recentes = [x["points"] for x in velocites[-3:]]
    vel_moy = statistics.mean(recentes) if recentes else None
    fin_projet = max(jour(i["fin"]) for i in cfg["increments"])
    reste = total - fait
    projection = None
    if vel_moy:
        projection = (aujourd_hui + dt.timedelta(days=round(reste / vel_moy * JOURS_ITERATION))).isoformat()
    fiab = [x["fiabilite"] for x in velocites[-3:] if x["fiabilite"] is not None]
    fiab_moy = statistics.mean(fiab) if fiab else None

    # Dérive du périmètre par rapport à la référence (premier relevé ou valeur fixée).
    debut_projet = jour(cfg["date_debut_projet"])
    reference = cfg.get("points_reference") or next(
        (h["total"] for h in historique if h["total"] and jour(h["date"]) >= debut_projet), total)
    derive = (total - reference) / reference if reference else None

    # Qualité.
    fenetre = aujourd_hui - dt.timedelta(days=cfg["fenetre_jours"])
    ci_main = [r for r in d["ci"] if r["branche"] == cfg["branche_principale"]
               and r["conclusion"] in ("success", "failure") and jour(r["date"]) >= fenetre]
    reussite_ci = (sum(r["conclusion"] == "success" for r in ci_main) / len(ci_main)) if ci_main else None
    minutes_ci = sum(r["minutes"] for r in d["ci"] if jour(r["date"]) >= fenetre)

    ordre = v["severite_ordre"]
    ouvertes = [a for a in anomalies if not a["termine"]]
    par_severite = {sev: sum(a["severite"] == sev for a in ouvertes) for sev in ordre}
    par_severite["Non qualifiée"] = sum(a["severite"] not in ordre for a in ouvertes)
    bloquantes = par_severite.get(ordre[0], 0)
    delais = [(instant(a["ferme_le"]) - instant(a["ouvert_le"])).total_seconds() / 86400
              for a in anomalies if a["ferme_le"] and jour(a["ferme_le"]) >= fenetre]
    delai_correction = mediane(delais)

    # Gouvernance des pull requests.
    prs = d["prs"]
    relues = (sum(p["relue_par_humain"] for p in prs) / len(prs)) if prs else None
    non_relues = [p for p in prs if not p["relue_par_humain"]]
    recentes_pr = [p for p in prs if jour(p["fusionnee_le"]) >= fenetre]
    delai_pr = mediane([(instant(p["fusionnee_le"]) - instant(p["ouverte_le"])).total_seconds() / 3600
                        for p in recentes_pr])
    part_agent = (sum(p["agent"] for p in prs) / len(prs)) if prs else None

    # Client et budget.
    ok_rec = sum(i["recette"] == v["recette_validee"] for i in items)
    ko_rec = sum(i["recette"] == v["recette_refusee"] for i in items)
    validation = ok_rec / (ok_rec + ko_rec) if ok_rec + ko_rec else None
    derniere = lambda ind: next((float(l["valeur"]) for l in reversed(d["saisie"]) if l["indicateur"] == ind), None)
    satisfaction = derniere("satisfaction")
    prevu_jh, conso_jh = derniere("charge_prevue_jh"), derniere("charge_consommee_jh")
    ecart_budget = (conso_jh - prevu_jh) / prevu_jh if prevu_jh and conso_jh is not None else None

    k = []

    def ajoute(fam, code, nom, valeur, brut, cible, statut, detail=""):
        k.append({"famille": fam, "code": code, "nom": nom, "valeur": valeur, "brut": brut,
                  "cible": cible, "statut": statut, "detail": detail})

    F1, F2, F3, F4 = "Périmètre et délais", "Qualité", "Développement et revue", "Client et budget"
    av_ind = pts([i for i in indisp if i["termine"]]) / pts(indisp) if pts(indisp) else None
    ajoute(F1, "K1", "Avancement du périmètre engagé", pct(fait / total if total else None), fait / total if total else None,
           "100 % à la fin de l'incrément 4", "info",
           f"{fait:g} / {total:g} points terminés ; fonctionnalités indispensables : {pct(av_ind)}"
           + (f" ; {len(sans_estimation)} ticket(s) sans estimation" if sans_estimation else ""))
    ajoute(F1, "K2", "Tenue du planning", f"{tenue:.2f}".replace(".", ",") if tenue is not None else "n.d.", tenue, "≥ 0,90",
           statut_haut(tenue, s["tenue_planning"]), f"{fait:g} points faits pour {prevu:.0f} prévus à date")
    ajoute(F1, "K3", "Vélocité et date d'achèvement projetée",
           f"{vel_moy:.0f} pts/itération" if vel_moy else "n.d.", vel_moy, f"achèvement ≤ {fin_projet:%d/%m/%Y}",
           "nd" if not projection else ("ok" if jour(projection) <= fin_projet else "alerte"),
           f"reste {reste:g} points ; achèvement projeté le {jour(projection):%d/%m/%Y}" if projection else "pas encore d'itération terminée")
    ajoute(F1, "K4", "Fiabilité des engagements d'itération", pct(fiab_moy), fiab_moy, "≥ 80 %",
           statut_haut(fiab_moy, s["fiabilite_iteration"]), "moyenne des 3 dernières itérations")
    ajoute(F1, "K5", "Dérive du périmètre", f"{derive * 100:+.0f} %" if derive is not None else "n.d.", derive,
           "≤ +10 %, tout ajout arbitré", statut_bas(derive, s["derive_perimetre"]),
           f"{total:g} points aujourd'hui contre {reference:g} en référence")
    ajoute(F2, "K6", "Réussite de l'intégration continue", pct(reussite_ci), reussite_ci, "≥ 90 %",
           statut_haut(reussite_ci, s["reussite_ci"]), f"{len(ci_main)} exécutions sur la branche principale, {cfg['fenetre_jours']} j")
    ajoute(F2, "K7", "Couverture des tests", pct(d["couverture"]), d["couverture"], "≥ 70 %",
           statut_haut(d["couverture"], s["couverture"]), "lignes couvertes, dernier rapport de CI")
    ajoute(F2, "K8", "Anomalies bloquantes ouvertes", str(bloquantes), bloquantes, "0",
           statut_bas(bloquantes, s["anomalies_bloquantes"]),
           " ; ".join(f"{k_}: {n}" for k_, n in par_severite.items()))
    ajoute(F2, "K9", "Délai médian de correction", f"{delai_correction:.1f} j".replace(".", ",") if delai_correction is not None else "n.d.",
           delai_correction, "≤ 5 jours", statut_bas(delai_correction, s["delai_correction_jours"]),
           f"{len(delais)} anomalies fermées sur {cfg['fenetre_jours']} j")
    ajoute(F3, "K10", "Pull requests relues par un humain", pct(relues), relues, "100 %",
           statut_haut(relues, s["pr_relues"]),
           (f"{len(non_relues)} fusionnée(s) sans approbation : " + ", ".join(f"#{p['numero']}" for p in non_relues[:10]))
           if non_relues else f"{len(prs)} PR fusionnées depuis le début ; part de l'agent : {pct(part_agent)}")
    ajoute(F3, "K11", "Délai médian de revue", f"{delai_pr:.0f} h" if delai_pr is not None else "n.d.", delai_pr,
           "≤ 48 h", statut_bas(delai_pr, s["delai_pr_heures"]), f"{len(recentes_pr)} PR fusionnées sur {cfg['fenetre_jours']} j")
    ajoute(F4, "K12", "Validation en recette client", pct(validation), validation, "≥ 80 %",
           statut_haut(validation, s["validation_recette"]), f"{ok_rec} validée(s), {ko_rec} refusée(s)")
    ajoute(F4, "K13", "Satisfaction des référents adhérents", f"{satisfaction:.1f} / 5".replace(".", ",") if satisfaction is not None else "n.d.",
           satisfaction, "≥ 4 / 5", statut_haut(satisfaction, s["satisfaction"]), "saisie manuelle, suivi interne non publié")
    ajoute(F4, "K14", "Écart de charge", f"{ecart_budget * 100:+.0f} %" if ecart_budget is not None else "n.d.",
           ecart_budget, "≤ +10 %", statut_bas(ecart_budget, s["ecart_budget"]),
           f"{conso_jh:g} j·h consommés pour {prevu_jh:g} prévus" if ecart_budget is not None else "saisie manuelle, suivi interne non publié")
    ajoute(F4, "K15", "Minutes de CI consommées", f"{minutes_ci:.0f} min", minutes_ci, "suivi de tendance (sobriété)",
           "info", f"toutes les exécutions sur {cfg['fenetre_jours']} j, durée approchée")

    releve = {
        "date": aujourd_hui.isoformat(), "total": total, "fait": fait, "prevu": round(prevu, 1),
        "items": {i["id"]: [i["iteration"], i["termine"], i["points"] or 0] for i in perimetre},
    }
    return {
        "date": aujourd_hui.isoformat(), "kpi": k, "velocites": velocites, "releve": releve,
        "fin_projet": fin_projet.isoformat(), "anomalies_ouvertes": [
            {"numero": a["numero"], "url": a["url"], "severite": a["severite"] or "Non qualifiée"}
            for a in sorted(ouvertes, key=lambda a: ordre.index(a["severite"]) if a["severite"] in ordre else 99)],
        "increments": cfg["increments"],
    }


# --------------------------------------------------------------------------
# Restitution
# --------------------------------------------------------------------------

LIBELLES = {"ok": "Conforme", "attention": "À surveiller", "alerte": "Alerte", "nd": "Non disponible", "info": "Suivi"}
ICONES = {"ok": "✓", "attention": "!", "alerte": "✕", "nd": "–", "info": "•"}


def resume_markdown(r: dict) -> str:
    lignes = [f"## Indicateurs du projet au {jour(r['date']):%d/%m/%Y}", "",
              "| Code | Indicateur | Valeur | Cible | État |", "|---|---|---|---|---|"]
    for k in r["kpi"]:
        lignes.append(f"| {k['code']} | {k['nom']} | {k['valeur']} | {k['cible']} | {ICONES[k['statut']]} {LIBELLES[k['statut']]} |")
    return "\n".join(lignes) + "\n"


def alertes_markdown(r: dict) -> str:
    hors = [k for k in r["kpi"] if k["statut"] == "alerte"]
    if not hors:
        return ""
    lignes = [f"Relevé du {jour(r['date']):%d/%m/%Y} : {len(hors)} indicateur(s) en alerte.", ""]
    for k in hors:
        lignes.append(f"- **{k['code']} {k['nom']}** : {k['valeur']} (cible {k['cible']}). {k['detail']}")
    lignes += ["", "À traiter au prochain point d'équipe : cause, action corrective, responsable."]
    return "\n".join(lignes) + "\n"


def svg_burnup(hist: list[dict], r: dict) -> str:
    if len(hist) < 2:
        return '<p class="vide">Le burn-up s\'affichera après deux relevés hebdomadaires.</p>'
    L, H, g, d_, h_, b = 760, 280, 48, 24, 16, 32
    d0 = jour(hist[0]["date"])
    dfin = max(jour(r["fin_projet"]), jour(hist[-1]["date"]))
    vmax = max(max(x["total"] for x in hist), 1) * 1.1
    X = lambda d: g + (jour(d) - d0).days / max((dfin - d0).days, 1) * (L - g - d_)
    Y = lambda v: H - b - v / vmax * (H - b - h_)
    ligne = lambda cle: " ".join(f"{X(x['date']):.1f},{Y(x[cle]):.1f}" for x in hist)
    parties = [f'<svg viewBox="0 0 {L} {H}" class="graphe" role="img" aria-label="Burn-up du périmètre">']
    for i in range(5):
        v = vmax / 1.1 * i / 4
        parties.append(f'<line x1="{g}" x2="{L - d_}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="grille"/>'
                       f'<text x="{g - 6}" y="{Y(v) + 4:.1f}" class="axe" text-anchor="end">{v:.0f}</text>')
    for inc in r["increments"]:
        x = X(inc["fin"])
        parties.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{h_}" y2="{H - b}" class="jalon"/>'
                       f'<text x="{x:.1f}" y="{H - 12}" class="axe" text-anchor="middle">fin {html.escape(inc["nom"].replace("Incrément ", "inc. "))}</text>')
    parties.append(f'<polyline points="{ligne("prevu")}" class="s-prevu"/>')
    parties.append(f'<polyline points="{ligne("total")}" class="s-total"/>')
    parties.append(f'<polyline points="{ligne("fait")}" class="s-fait"/>')
    for x in hist:
        parties.append(f'<g class="pt"><rect x="{X(x["date"]) - 8:.1f}" y="{h_}" width="16" height="{H - b - h_}" fill="transparent"/>'
                       f'<circle cx="{X(x["date"]):.1f}" cy="{Y(x["fait"]):.1f}" r="4" class="m-fait"/>'
                       f'<title>{jour(x["date"]):%d/%m} : {x["fait"]:g} faits, {x["prevu"]:g} prévus, {x["total"]:g} au périmètre</title></g>')
    der = hist[-1]
    parties.append(f'<text x="{X(der["date"]) + 6:.1f}" y="{Y(der["fait"]) + 4:.1f}" class="etiq">Terminé</text>')
    parties.append(f'<text x="{X(der["date"]) + 6:.1f}" y="{Y(der["total"]) - 6:.1f}" class="etiq">Périmètre</text>')
    parties.append("</svg>")
    return "".join(parties)


def svg_velocite(vel: list[dict]) -> str:
    if not vel:
        return '<p class="vide">La vélocité s\'affichera à la fin de la première itération.</p>'
    L, H, g, b, h_ = 760, 240, 48, 40, 16
    vmax = max(max(max(x["points"], x["engages"]) for x in vel), 1) * 1.15
    larg = (L - g - 16) / len(vel)
    Y = lambda v: H - b - v / vmax * (H - b - h_)
    parties = [f'<svg viewBox="0 0 {L} {H}" class="graphe" role="img" aria-label="Vélocité par itération">']
    for i in range(4):
        v = vmax / 1.15 * i / 3
        parties.append(f'<line x1="{g}" x2="{L - 16}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="grille"/>'
                       f'<text x="{g - 6}" y="{Y(v) + 4:.1f}" class="axe" text-anchor="end">{v:.0f}</text>')
    for i, x in enumerate(vel):
        cx = g + i * larg + larg / 2
        w = min(28, larg * 0.32)
        fiab = pct(x["fiabilite"])
        parties.append(
            f'<g class="pt"><rect x="{cx - w - 1:.1f}" y="{Y(x["engages"]):.1f}" width="{w:.1f}" height="{H - b - Y(x["engages"]):.1f}" rx="3" class="b-engage"/>'
            f'<rect x="{cx + 1:.1f}" y="{Y(x["points"]):.1f}" width="{w:.1f}" height="{H - b - Y(x["points"]):.1f}" rx="3" class="b-fait"/>'
            f'<text x="{cx:.1f}" y="{H - b + 16}" class="axe" text-anchor="middle">{html.escape(x["iteration"])}</text>'
            f'<title>{html.escape(x["iteration"])} : {x["engages"]:g} points engagés, {x["points"]:g} terminés (engagements tenus {fiab})</title></g>')
    parties.append("</svg>")
    return "".join(parties)


def page_html(r: dict, hist: list[dict], depot: str) -> str:
    familles: dict[str, list] = {}
    for k in r["kpi"]:
        familles.setdefault(k["famille"], []).append(k)
    blocs = []
    for fam, ks in familles.items():
        tuiles = "".join(
            f'<article class="tuile"><header><span class="code">{k["code"]}</span>'
            f'<span class="etat e-{k["statut"]}">{ICONES[k["statut"]]} {LIBELLES[k["statut"]]}</span></header>'
            f'<h3>{html.escape(k["nom"])}</h3><p class="valeur">{html.escape(k["valeur"])}</p>'
            f'<p class="cible">Cible : {html.escape(k["cible"])}</p><p class="detail">{html.escape(k["detail"])}</p></article>'
            for k in ks)
        blocs.append(f'<section><h2>{html.escape(fam)}</h2><div class="grille-tuiles">{tuiles}</div></section>')
    anomalies = "".join(
        f'<tr><td>{html.escape(a["severite"])}</td><td>'
        + (f'<a href="{html.escape(a["url"])}">{html.escape(str(a["numero"]))}</a>' if a["url"] else html.escape(str(a["numero"])))
        + '</td></tr>' for a in r["anomalies_ouvertes"][:20]) or '<tr><td colspan="2">Aucune anomalie ouverte.</td></tr>'
    table_hist = "".join(f'<tr><td>{jour(x["date"]):%d/%m/%Y}</td><td>{x["fait"]:g}</td><td>{x["prevu"]:g}</td><td>{x["total"]:g}</td></tr>'
                         for x in reversed(hist))
    return f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Indicateurs du projet</title>
<style>
:root {{ color-scheme: light; --fond:#f7f7f5; --surface:#fff; --texte:#191919; --texte2:#666; --trait:#e3e3e0;
  --s1:#257de0; --s2:#f47230; --neutre:#9c9c9c; --ok:#0aac23; --att:#fbb315; --grave:#f18a59; --crit:#dc3c3d; }}
@media (prefers-color-scheme: dark) {{ :root {{ color-scheme: dark; --fond:#111; --surface:#191919; --texte:#efefef;
  --texte2:#9c9c9c; --trait:#2e2e2e; --s1:#338ced; --s2:#e76624; --neutre:#6b6b6b; }} }}
* {{ box-sizing: border-box; }}
body {{ margin:0; font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif; background:var(--fond); color:var(--texte); }}
main {{ max-width:1120px; margin:0 auto; padding:32px 20px 60px; }}
h1 {{ font-size:26px; margin:0 0 4px; }} h2 {{ font-size:18px; margin:36px 0 12px; }}
.sous {{ color:var(--texte2); margin:0; }}
.grille-tuiles {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(250px,1fr)); gap:12px; }}
.tuile {{ background:var(--surface); border:1px solid var(--trait); border-radius:10px; padding:14px 16px; }}
.tuile header {{ display:flex; justify-content:space-between; font-size:12px; color:var(--texte2); }}
.tuile h3 {{ font-size:14px; font-weight:600; margin:6px 0 2px; }}
.valeur {{ font-size:28px; font-weight:650; margin:2px 0; font-variant-numeric:tabular-nums; }}
.cible,.detail {{ font-size:12.5px; color:var(--texte2); margin:2px 0; }}
.etat {{ font-weight:600; padding:1px 8px; border-radius:99px; border:1px solid currentColor; }}
.e-ok {{ color:var(--ok); }} .e-attention {{ color:#b07a00; }} .e-alerte {{ color:var(--crit); }} .e-nd,.e-info {{ color:var(--texte2); }}
@media (prefers-color-scheme: dark) {{ .e-attention {{ color:var(--att); }} }}
.carte {{ background:var(--surface); border:1px solid var(--trait); border-radius:10px; padding:16px; }}
.graphe {{ width:100%; height:auto; display:block; }}
.grille {{ stroke:var(--trait); stroke-width:1; }} .jalon {{ stroke:var(--trait); stroke-dasharray:3 4; }}
.axe {{ fill:var(--texte2); font-size:11px; }} .etiq {{ fill:var(--texte); font-size:12px; }}
polyline {{ fill:none; stroke-width:2; stroke-linejoin:round; }}
.s-fait {{ stroke:var(--s1); }} .s-total {{ stroke:var(--s2); }} .s-prevu {{ stroke:var(--neutre); stroke-dasharray:5 4; }}
.m-fait {{ fill:var(--s1); stroke:var(--surface); stroke-width:2; }}
.b-fait {{ fill:var(--s1); }} .b-engage {{ fill:var(--neutre); opacity:.55; }}
.pt:hover circle {{ r:6; }} .pt:hover rect.b-fait,.pt:hover rect.b-engage {{ opacity:.8; }}
.legende {{ display:flex; gap:18px; font-size:12.5px; color:var(--texte2); margin:0 0 8px; flex-wrap:wrap; }}
.legende i {{ display:inline-block; width:14px; height:3px; vertical-align:middle; margin-right:6px; }}
table {{ width:100%; border-collapse:collapse; font-size:13.5px; }}
td,th {{ text-align:left; padding:6px 8px; border-bottom:1px solid var(--trait); }}
th {{ color:var(--texte2); font-weight:600; }} a {{ color:var(--s1); }}
.vide {{ color:var(--texte2); }} details summary {{ cursor:pointer; color:var(--texte2); margin-top:10px; }}
</style></head><body><main>
<h1>Indicateurs du projet</h1>
<p class="sous">Relevé automatique du {jour(r["date"]):%d/%m/%Y} · dépôt {html.escape(depot)} · fin prévue le {jour(r["fin_projet"]):%d/%m/%Y}</p>
{"".join(blocs)}
<h2>Burn-up du périmètre engagé (points)</h2>
<div class="carte"><p class="legende"><span><i style="background:var(--s1)"></i>Terminé</span>
<span><i style="background:var(--s2)"></i>Périmètre total</span><span><i style="background:var(--neutre)"></i>Prévu à date</span></p>
{svg_burnup(hist, r)}
<details><summary>Voir les relevés en tableau</summary><table><tr><th>Date</th><th>Terminé</th><th>Prévu à date</th><th>Périmètre</th></tr>{table_hist}</table></details></div>
<h2>Vélocité par itération (points)</h2>
<div class="carte"><p class="legende"><span><i style="background:var(--neutre);opacity:.55;height:10px"></i>Engagés en début d'itération</span>
<span><i style="background:var(--s1);height:10px"></i>Terminés</span></p>{svg_velocite(r["velocites"])}</div>
<h2>Anomalies ouvertes</h2>
<div class="carte"><table><tr><th>Sévérité</th><th>Ticket</th></tr>{anomalies}</table></div>
</main></body></html>
"""


# --------------------------------------------------------------------------
# Données fictives (mode --demo)
# --------------------------------------------------------------------------

def donnees_demo(cfg: dict, aujourd_hui: dt.date) -> tuple[dict, list[dict]]:
    alea = random.Random(42)
    iterations, debut = [], jour(cfg["increments"][0]["debut"])
    for n in range(10):
        iterations.append({"titre": f"Itération {n + 1}", "debut": (debut + dt.timedelta(days=14 * n)).isoformat(), "duree": 14})
    inc_de_it = lambda n: 0 if n == 0 else min(4, (n + 1) // 2)
    items = []
    for n in range(70):
        it = min(9, n // 7)
        points = alea.choice([1, 2, 3, 5, 8])
        fin_it = jour(iterations[it]["debut"]) + dt.timedelta(days=13)
        retard = alea.random() < 0.15
        ferme = fin_it - dt.timedelta(days=alea.randint(0, 9)) + (dt.timedelta(days=10) if retard else dt.timedelta())
        termine = ferme < aujourd_hui
        items.append({"id": f"I{n}", "numero": n + 1, "titre": f"F{n + 1:02d}", "url": None,
                      "ouvert_le": f"{debut}T09:00:00Z", "ferme_le": f"{ferme}T16:00:00Z" if termine else None,
                      "statut": "Done" if termine else ("En cours" if ferme < aujourd_hui + dt.timedelta(days=14) else "Backlog"),
                      "priorite": alea.choice(["Indispensable"] * 3 + ["Souhaitable"]),
                      "increment": cfg["increments"][inc_de_it(it)]["nom"],
                      "iteration": iterations[it]["titre"], "points": points, "type": "Fonctionnalité",
                      "severite": None, "recette": ("Validée" if alea.random() < 0.85 else "Refusée") if termine and it < 6 else None,
                      "lot": None})
    for n in range(14):
        ouvert = debut + dt.timedelta(days=alea.randint(10, (aujourd_hui - debut).days - 1))
        ferme = ouvert + dt.timedelta(days=alea.randint(1, 9))
        items.append({"id": f"A{n}", "numero": 100 + n, "titre": f"Anomalie de démonstration {n + 1}", "url": None,
                      "ouvert_le": f"{ouvert}T09:00:00Z", "ferme_le": f"{ferme}T16:00:00Z" if ferme < aujourd_hui else None,
                      "statut": "Done" if ferme < aujourd_hui else "En cours", "priorite": None, "increment": None,
                      "iteration": None, "points": None, "type": "Anomalie",
                      "severite": alea.choice(["Bloquante", "Majeure", "Mineure", "Mineure"]), "recette": None, "lot": None})
    prs = []
    for n in range(90):
        o = dt.datetime.combine(debut + dt.timedelta(days=alea.randint(0, (aujourd_hui - debut).days - 2)), dt.time(9), dt.timezone.utc)
        prs.append({"numero": 200 + n, "titre": "", "url": None, "ouverte_le": o.isoformat(),
                    "fusionnee_le": (o + dt.timedelta(hours=alea.randint(2, 70))).isoformat(),
                    "relue_par_humain": n != 17, "agent": alea.random() < 0.35})
    ci = [{"branche": cfg["branche_principale"], "conclusion": "failure" if alea.random() < 0.08 else "success",
           "date": f"{aujourd_hui - dt.timedelta(days=alea.randint(0, 29))}T10:00:00Z", "minutes": alea.uniform(3, 9)}
          for _ in range(80)]
    saisie = [{"date": "2027-03-12", "indicateur": "charge_prevue_jh", "valeur": "25"},
              {"date": "2027-03-12", "indicateur": "charge_consommee_jh", "valeur": "27"},
              {"date": "2027-04-09", "indicateur": "charge_prevue_jh", "valeur": "95"},
              {"date": "2027-04-09", "indicateur": "charge_consommee_jh", "valeur": "101"},
              {"date": "2027-03-12", "indicateur": "satisfaction", "valeur": "3.6"},
              {"date": "2027-04-09", "indicateur": "satisfaction", "valeur": "4.2"}]
    donnees = {"items": items, "iterations": iterations, "prs": prs, "ci": ci, "couverture": 0.66, "saisie": saisie}

    # Historique hebdomadaire reconstitué à partir des dates de clôture.
    hist, d = [], debut
    while d < aujourd_hui:
        etat = []
        for i in items:
            ferme = jour(i["ferme_le"]) if i["ferme_le"] else None
            etat.append(dict(i, statut="Done" if ferme and ferme <= d else "En cours", ferme_le=i["ferme_le"] if ferme and ferme <= d else None))
        releve = calculer(dict(donnees, items=etat), cfg, hist, d)["releve"]
        hist.append(releve)
        d += dt.timedelta(days=7)
    return donnees, hist


# --------------------------------------------------------------------------
# Programme principal
# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="kpi/config.json")
    ap.add_argument("--sortie", default="site", help="dossier publié (branche gh-pages)")
    ap.add_argument("--couverture", help="dossier contenant le rapport de couverture téléchargé")
    ap.add_argument("--saisie", help="CSV de charge et satisfaction, tenu hors du dépôt (jamais publié)")
    ap.add_argument("--demo", action="store_true", help="données fictives, sans appel réseau")
    ap.add_argument("--date", help="date du relevé (AAAA-MM-JJ), par défaut aujourd'hui")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    sortie = Path(args.sortie)
    (sortie / "data").mkdir(parents=True, exist_ok=True)
    fichier_hist = sortie / "data" / "historique.json"

    if args.demo:
        aujourd_hui = jour(args.date) if args.date else dt.date(2027, 5, 24)
        donnees, historique = donnees_demo(cfg, aujourd_hui)
        depot = "démonstration (données fictives)"
    else:
        aujourd_hui = jour(args.date) if args.date else dt.date.today()
        jeton, cle = os.environ.get("GITHUB_TOKEN"), os.environ.get("LINEAR_API_KEY")
        if not jeton or not cle:
            print("GITHUB_TOKEN ou LINEAR_API_KEY manquant.", file=sys.stderr)
            return 2
        gh = GitHub(jeton)
        items, iterations = collecter_linear(cle, cfg)
        donnees = {"items": items, "iterations": iterations, "prs": collecter_prs(gh, cfg),
                   "ci": collecter_ci(gh, cfg), "couverture": lire_couverture(args.couverture),
                   "saisie": lire_saisie(args.saisie)}
        historique = json.loads(fichier_hist.read_text()) if fichier_hist.exists() else []
        depot = cfg["depot"]

    resultat = calculer(donnees, cfg, historique, aujourd_hui)
    historique = [h for h in historique if h["date"] != resultat["releve"]["date"]] + [resultat["releve"]]
    fichier_hist.write_text(json.dumps(historique, ensure_ascii=False))
    (sortie / "data" / "kpi.json").write_text(json.dumps({k: v for k, v in resultat.items() if k != "releve"},
                                                          ensure_ascii=False, indent=1))
    (sortie / "index.html").write_text(page_html(resultat, historique, depot), encoding="utf-8")
    Path("resume.md").write_text(resume_markdown(resultat), encoding="utf-8")
    if not args.demo:
        alerter_linear(cle, cfg, alertes_markdown(resultat))
    print(resume_markdown(resultat))
    return 0


if __name__ == "__main__":
    sys.exit(main())
