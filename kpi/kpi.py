#!/usr/bin/env python3
"""Calcul automatisé des indicateurs clés de performance (KPI) du projet.

Le script lit les tickets Linear de l'équipe (projet = incrément, cycle =
itération, estimation, groupes de labels), les pull requests, les exécutions de
CI et le rapport de couverture, ajoute un relevé à l'historique, publie :

  - <sortie>/index.html           tableau de bord statique (GitHub Pages)
  - <sortie>/data/kpi.json        dernières valeurs calculées
  - <sortie>/data/historique.json relevés successifs (burn-up, engagements)
  - resume.md                     résumé pour le récapitulatif du workflow

puis, au relevé planifié du mercredi seulement, commente ou ouvre le ticket Linear
« Alerte KPI » si un indicateur est en alerte.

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
                # L'URL Linear se termine par le titre du ticket, qui ne doit pas être publié.
                "url": f'{n["url"].split("/issue/")[0]}/issue/{n["identifier"]}',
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
        # Le relevé KPI et le déploiement de sa page ne comptent pas dans la CI du projet.
        if r["name"] in (cfg["workflow_kpi_nom"], "pages build and deployment") or r["status"] != "completed":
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

    # Itération du moment : la première qui n'est pas finie au jour du relevé.
    iteration = None
    for it in iterations:
        fin_it = jour(it["debut"]) + dt.timedelta(days=it["duree"] - 1)
        if fin_it >= aujourd_hui:
            du_cycle = [i for i in perimetre if i["iteration"] == it["titre"]]
            iteration = {"titre": it["titre"], "debut": it["debut"], "fin": fin_it.isoformat(),
                         "engages": pts(du_cycle), "faits": pts([i for i in du_cycle if i["termine"]])}
            break

    # Règle 1 du README : un ticket entre dans un cycle avec estimation, priorité et incrément.
    a_faire = [i for i in items if i["iteration"] and not i["termine"] and i["type"] != v["type_anomalie"]]
    a_completer = {"sans_estimation": sum(not i["points"] for i in a_faire),
                   "sans_priorite": sum(not i["priorite"] for i in a_faire),
                   "hors_increment": sum(i["increment"] not in noms_inc for i in a_faire)}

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
        "increments": cfg["increments"], "projection": projection,
        "iteration": iteration, "a_completer": a_completer,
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


JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
MOIS = ("janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre",
        "novembre", "décembre")
ICONES_SVG = {
    "alerte": '<circle cx="7" cy="7" r="7" fill="#d3302f"/><path d="M4.8 4.8l4.4 4.4M9.2 4.8l-4.4 4.4" stroke="#fff" stroke-width="1.6" stroke-linecap="round"/>',
    "attention": '<path d="M7 1l6.5 12H.5z" fill="#b95d00"/><path d="M7 5.5v3.2" stroke="#fff" stroke-width="1.5" stroke-linecap="round"/><circle cx="7" cy="10.8" r=".9" fill="#fff"/>',
    "ok": '<circle cx="7" cy="7" r="7" fill="#1c781a"/><path d="M4 7.2l2 2 4-4.2" stroke="#fff" stroke-width="1.6" fill="none" stroke-linecap="round" stroke-linejoin="round"/>',
    "info": '<circle cx="7" cy="7" r="6" fill="none" stroke="#606060" stroke-width="1.5"/><circle cx="7" cy="7" r="2" fill="#606060"/>',
    "nd": '<circle cx="7" cy="7" r="6" fill="none" stroke="#606060" stroke-width="1.5"/><path d="M4.5 7h5" stroke="#606060" stroke-width="1.5" stroke-linecap="round"/>',
}


def date_longue(d: dt.date) -> str:
    return f"{JOURS[d.weekday()]} {'1er' if d.day == 1 else d.day} {MOIS[d.month - 1]} {d.year}"


def icone(statut: str) -> str:
    return f'<svg class="icone" width="14" height="14" viewBox="0 0 14 14" aria-hidden="true">{ICONES_SVG[statut]}</svg>'


def svg_burnup(hist: list[dict], r: dict) -> str:
    if len(hist) < 2:
        return '<p class="vide">Le burn-up s\'affichera après deux relevés.</p>'
    L, H, g, d_, h_, b = 760, 300, 48, 24, 24, 36
    d0 = jour(hist[0]["date"])
    dfin = max(jour(r["fin_projet"]), jour(hist[-1]["date"]))
    vmax = max(max(x["total"] for x in hist), 1) * 1.1
    X = lambda d: g + (jour(d) - d0).days / max((dfin - d0).days, 1) * (L - g - d_)
    Y = lambda v: H - b - v / vmax * (H - b - h_)
    ligne = lambda cle: " ".join(f"{X(x['date']):.1f},{Y(x[cle]):.1f}" for x in hist)
    der = hist[-1]
    parties = [f'<svg viewBox="0 0 {L} {H}" class="graphe" role="img" aria-label="Burn-up : {der["fait"]:g} points '
               f'terminés sur {der["total"]:g} au {jour(der["date"]):%d/%m/%Y}, pour {der["prevu"]:g} prévus à date">']
    for i in range(5):
        v = vmax / 1.1 * i / 4
        parties.append(f'<line x1="{g}" x2="{L - d_}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="{"base" if i == 0 else "grille"}"/>'
                       f'<text x="{g - 8}" y="{Y(v) + 4:.1f}" class="axe" text-anchor="end">{v:.0f}</text>')
    for inc in r["increments"]:
        x = X(inc["fin"])
        parties.append(f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{h_}" y2="{H - b}" class="jalon"/>'
                       f'<text x="{x:.1f}" y="{H - 12}" class="axe" text-anchor="middle">fin {html.escape(inc["nom"].replace("Incrément ", "inc. "))}</text>')
    parties.append(f'<polyline points="{ligne("prevu")}" class="s-prevu"/>')
    parties.append(f'<polyline points="{ligne("total")}" class="s-total"/>')
    if r["projection"]:
        d_der, d_proj = jour(der["date"]), jour(r["projection"])
        fin_trait, v_fin = d_proj, der["total"]
        if d_proj > dfin:  # projection bornée à la fin de l'axe, sa date reste écrite
            fin_trait = dfin
            v_fin = der["fait"] + (der["total"] - der["fait"]) * (dfin - d_der).days / (d_proj - d_der).days
        x_fin = X(fin_trait.isoformat())
        # Date écrite à droite du trait, ou au-dessus quand il touche le bord du graphique.
        x_txt, y_txt, ancre = (x_fin - 4, Y(v_fin) - 10, "end") if x_fin > L - 180 else (x_fin + 8, Y(v_fin) + 4, "start")
        parties.append(f'<polyline points="{X(der["date"]):.1f},{Y(der["fait"]):.1f} {x_fin:.1f},{Y(v_fin):.1f}" class="s-projection"/>'
                       f'<text x="{x_txt:.1f}" y="{y_txt:.1f}" class="axe" text-anchor="{ancre}">projection : {d_proj:%d/%m/%Y}</text>')
    parties.append(f'<polyline points="{ligne("fait")}" class="s-fait"/>')
    # Un point par semaine (le relevé du mercredi) et le dernier, sinon les points quotidiens se chevauchent.
    for x in hist:
        if jour(x["date"]).weekday() != 2 and x is not der:
            continue
        parties.append(f'<g class="pt"><rect x="{X(x["date"]) - 8:.1f}" y="{h_}" width="16" height="{H - b - h_}" fill="transparent"/>'
                       f'<circle cx="{X(x["date"]):.1f}" cy="{Y(x["fait"]):.1f}" r="4" class="m-fait"/>'
                       f'<title>{jour(x["date"]):%d/%m} : {x["fait"]:g} faits, {x["prevu"]:g} prévus, {x["total"]:g} au périmètre</title></g>')
    a_droite = X(der["date"]) > L - 180
    ancre, dx = ("end", -10) if a_droite else ("start", 10)
    parties.append(f'<text x="{X(der["date"]) + dx:.1f}" y="{Y(der["fait"]) + 18:.1f}" class="etiq" text-anchor="{ancre}">{der["fait"]:g} terminés</text>')
    parties.append(f'<text x="{X(der["date"]) + dx:.1f}" y="{Y(der["total"]) - 8:.1f}" class="etiq" text-anchor="{ancre}">{der["total"]:g} au périmètre</text>')
    parties.append("</svg>")
    return "".join(parties)


def svg_velocite(vel: list[dict]) -> str:
    if not vel:
        return '<p class="vide">La vélocité s\'affichera à la fin de la première itération.</p>'
    L, H, g, b, h_ = 520, 200, 36, 32, 12
    vmax = max(max(max(x["points"], x["engages"]) for x in vel), 1) * 1.15
    larg = (L - g - 8) / len(vel)
    Y = lambda v: H - b - v / vmax * (H - b - h_)
    resume = ", ".join(f"{x['points']:g} points terminés sur {x['engages']:g} engagés à {x['iteration']}" for x in vel[-3:])
    parties = [f'<svg viewBox="0 0 {L} {H}" class="graphe etroit" role="img" aria-label="Vélocité : {html.escape(resume)}">']
    for i in range(4):
        v = vmax / 1.15 * i / 3
        parties.append(f'<line x1="{g}" x2="{L - 8}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" class="{"base" if i == 0 else "grille"}"/>'
                       f'<text x="{g - 6}" y="{Y(v) + 4:.1f}" class="axe" text-anchor="end">{v:.0f}</text>')
    for i, x in enumerate(vel):
        cx = g + i * larg + larg / 2
        w = min(16, larg * 0.32)
        numero = x["iteration"].rsplit(" ", 1)[-1]
        court = f"C{numero}" if numero.isdigit() else x["iteration"]
        parties.append(
            f'<g class="pt"><rect x="{cx - w - 1:.1f}" y="{Y(x["engages"]):.1f}" width="{w:.1f}" height="{H - b - Y(x["engages"]):.1f}" rx="3" class="b-engage"/>'
            f'<rect x="{cx + 1:.1f}" y="{Y(x["points"]):.1f}" width="{w:.1f}" height="{H - b - Y(x["points"]):.1f}" rx="3" class="b-fait"/>'
            f'<text x="{cx:.1f}" y="{H - b + 18}" class="axe" text-anchor="middle">{html.escape(court)}</text>'
            f'<title>{html.escape(x["iteration"])} : {x["engages"]:g} points engagés, {x["points"]:g} terminés (engagements tenus {pct(x["fiabilite"])})</title></g>')
    parties.append("</svg>")
    return "".join(parties)


def page_html(r: dict, hist: list[dict], depot: str, lien_maj: str) -> str:
    aujourd_hui = jour(r["date"])
    kpi = {k["code"]: k for k in r["kpi"]}
    compte = lambda statut: sum(k["statut"] == statut for k in r["kpi"])
    pluriel = lambda n, mot: f"{n} {mot}{'s' if n > 1 else ''}"

    # Bloc de gauche : ce qui est à traiter au point d'équipe.
    alertes = [k for k in r["kpi"] if k["statut"] == "alerte"]
    a_traiter = alertes + [k for k in r["kpi"] if k["statut"] == "attention"]
    if not alertes:
        titre = "Aucun indicateur en alerte"
    elif len(alertes) == 1:
        titre = "Un indicateur à traiter"
    else:
        titre = f"{len(alertes)} indicateurs à traiter"
    cartes = "".join(
        f'<div class="alerte">{icone("alerte")}<div><p class="alerte-titre">{html.escape(k["code"])} {html.escape(k["nom"])} : '
        f'{html.escape(k["valeur"])}, cible {html.escape(k["cible"])}</p><p class="sec">{html.escape(k["detail"])}</p></div></div>'
        for k in alertes)
    if alertes:
        cartes += '<p class="sec">Au point d\'équipe, pour chacun : cause, action, responsable, notés dans le ticket Linear « Alerte KPI ».</p>'
    synthese = ", ".join(t for n, t in [
        (compte("alerte"), f"{compte('alerte')} en alerte"),
        (compte("attention"), f"{compte('attention')} à surveiller"),
        (compte("ok"), pluriel(compte("ok"), "conforme")),
        (compte("info"), f"{compte('info')} en simple suivi"),
        (compte("nd"), pluriel(compte("nd"), "non disponible")),
    ] if n)
    ac = r["a_completer"]
    manques = ", ".join(t for n, t in [
        (ac["sans_estimation"], f"{ac['sans_estimation']} sans estimation"),
        (ac["sans_priorite"], f"{ac['sans_priorite']} sans priorité"),
        (ac["hors_increment"], f"{ac['hors_increment']} hors projet d'incrément"),
    ] if n)
    completer = (f'<p class="completer">{icone("attention")}<span>Tickets des cycles à compléter dans Linear : {manques}.</span></p>'
                 if manques else "")

    # Carte planning : frise des incréments sur une seule échelle calendaire.
    incs = r["increments"]
    d0 = min(jour(i["debut"]) for i in incs)
    d1 = max(jour(i["fin"]) for i in incs) + dt.timedelta(days=1)
    pos = lambda d: max(0.0, min(1.0, (d - d0).days / (d1 - d0).days)) * 100
    segments, etiquettes = [], []
    for inc in incs:
        deb, fin = jour(inc["debut"]), jour(inc["fin"]) + dt.timedelta(days=1)
        gauche, largeur = pos(deb), pos(fin) - pos(deb)
        ecoule = max(0.0, min(1.0, (aujourd_hui - deb).days / (fin - deb).days)) * 100
        segments.append(f'<div class="seg" style="left:{gauche:.2f}%;width:{largeur:.2f}%;background:linear-gradient('
                        f'90deg,var(--bleu) {ecoule:.1f}%,var(--bleu-clair) {ecoule:.1f}%)"></div>')
        prefixe, _, numero = inc["nom"].rpartition(" ")
        etroit = largeur < 12
        etiquettes.append(
            f'<div class="etiq-inc" style="left:{gauche:.2f}%;width:{largeur:.2f}%"><strong>'
            + ("" if etroit else f'<span class="long">{html.escape(prefixe)} </span>')
            + f'{html.escape(numero)}</strong>'
            + ("" if etroit else f'<span class="dates">{deb:%d/%m} au {jour(inc["fin"]):%d/%m}</span>') + '</div>')
    p_jour = pos(aujourd_hui)
    cote = " a-gauche" if p_jour < 12 else (" a-droite" if p_jour > 88 else "")
    if aujourd_hui < d0:
        semaines = -(-(d0 - aujourd_hui).days // 7)
        echeance = f"{html.escape(incs[0]['nom'])} le {date_longue(d0)}, dans {pluriel(semaines, 'semaine')}"
    elif aujourd_hui < d1:
        echeance = f"Semaine {(aujourd_hui - d0).days // 7 + 1} sur {-(-(d1 - d0).days // 7)}"
    else:
        echeance = f"Dernier incrément terminé le {date_longue(d1 - dt.timedelta(days=1))}"

    rel, k3 = r["releve"], kpi["K3"]
    if rel["total"]:
        avance = (pct(rel["fait"] / rel["total"]), f"du périmètre terminé, {rel['fait']:g} points sur {rel['total']:g}")
    else:
        avance = ("n.d.", "du périmètre terminé : aucun point estimé")
    if r["projection"]:
        ecart = (jour(r["fin_projet"]) - jour(r["projection"])).days
        fin = (f"{jour(r['projection']):%d/%m/%Y}",
               f"fin projetée, {pluriel(ecart, 'jour')} avant l'échéance" if ecart > 0 else
               f"fin projetée, {pluriel(-ecart, 'jour')} après l'échéance" if ecart < 0 else "fin projetée, le jour de l'échéance")
    else:
        fin = ("n.d.", "fin projetée : pas encore d'itération terminée")
    vitesse = ((f"{k3['brut']:.0f} points", "par itération, moyenne des 3 dernières") if k3["brut"]
               else ("n.d.", "vélocité : pas encore d'itération terminée"))
    chiffres = "".join(f'<div><p class="chiffre">{v}</p><p class="sec">{t}</p></div>' for v, t in (avance, fin, vitesse))

    it, cycle = r["iteration"], ""
    if it:
        deb_it, fin_it = jour(it["debut"]), jour(it["fin"])
        if deb_it > aujourd_hui:
            quand = "démarre demain" if deb_it == aujourd_hui + dt.timedelta(days=1) else f"démarre le {date_longue(deb_it)}"
        elif fin_it == aujourd_hui:
            quand = "se termine aujourd'hui"
        else:
            quand = f"en cours, se termine le {date_longue(fin_it)}"
        cycle = (f'<p class="cycle"><strong>{html.escape(it["titre"])}</strong>, {quand} : '
                 f'{it["engages"]:g} points engagés, {it["faits"]:g} terminés.</p>')

    # Tableau des indicateurs : ce qui est à traiter d'abord, le reste replié.
    ligne = lambda k: (
        f'<tr><td><span class="etat">{icone(k["statut"])}{LIBELLES[k["statut"]]}</span></td>'
        f'<th scope="row">{html.escape(k["code"])} {html.escape(k["nom"])}</th><td class="num">{html.escape(k["valeur"])}</td>'
        f'<td class="sec">{html.escape(k["cible"])}</td><td class="sec">{html.escape(k["detail"])}</td></tr>')
    tableau = lambda ks: (
        '<div class="defile"><table class="t indicateurs"><thead><tr><th scope="col">État</th><th scope="col">Indicateur</th>'
        '<th scope="col" class="num">Valeur</th><th scope="col">Cible</th><th scope="col">Détail</th></tr></thead>'
        f'<tbody>{"".join(ligne(k) for k in ks)}</tbody></table></div>')
    autres = [k for k in r["kpi"] if k not in a_traiter]
    if a_traiter:
        indicateurs = tableau(a_traiter) + (
            f'<details><summary>Afficher les {len(autres)} autres indicateurs</summary>{tableau(autres)}</details>' if autres else "")
    else:
        indicateurs = tableau(r["kpi"])

    anomalies = "".join(
        '<tr><th scope="row">'
        + (f'<a href="{html.escape(a["url"])}">{html.escape(str(a["numero"]))}</a>' if a["url"] else html.escape(str(a["numero"])))
        + f'</th><td>{html.escape(a["severite"])}</td></tr>' for a in r["anomalies_ouvertes"][:20]
    ) or '<tr><td colspan="2">Aucune anomalie ouverte.</td></tr>'
    k9 = kpi["K9"]
    table_hist = "".join(f'<tr><td>{jour(x["date"]):%d/%m/%Y}</td><td>{x["fait"]:g}</td><td>{x["prevu"]:g}</td><td>{x["total"]:g}</td></tr>'
                         for x in reversed(hist))
    legende_projection = ('<span><i style="border-top:2px dotted var(--bleu)"></i>Projection</span>'
                          if r["projection"] and len(hist) >= 2 else "")
    legende_velocite = ('<p class="legende"><span><i class="barre" style="background:#b9c2cb"></i>Engagés</span>'
                        '<span><i class="barre" style="background:var(--bleu)"></i>Terminés</span></p>' if r["velocites"] else "")
    return f"""<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Suivi du projet, relevé du {aujourd_hui:%d/%m/%Y}</title>
<style>
:root {{ color-scheme: light; --bleu:#0066cc; --bleu-survol:#0059b3; --bleu-nuit:#0a3561; --bleu-clair:#cce0f5; --orange:#ff6633;
  --texte:#212529; --texte2:#606060; --filet:#e7e7e7; --fond:#f6f6f6; --blanc:#fff; --gris:#8a8f94; --rayon:6px; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; font:15px/1.5 "Roboto", Arial, sans-serif; background:var(--fond); color:var(--texte); }}
a {{ color:var(--bleu); }} a:hover {{ color:var(--bleu-survol); }}
p, h1, h2 {{ margin:0; }}
h1 {{ font-size:32px; line-height:1.1; font-weight:700; letter-spacing:-.01em; }}
h2 {{ font-size:18px; font-weight:700; }}
.sec {{ color:var(--texte2); font-size:14px; }}
.entete {{ background:var(--blanc); border-bottom:1px solid var(--filet); }}
.entete > div {{ max-width:1180px; margin:0 auto; padding:14px 20px; display:flex; flex-wrap:wrap; gap:4px 32px; justify-content:space-between; align-items:center; }}
.releve {{ display:flex; flex-wrap:wrap; gap:8px 16px; align-items:center; }}
.maj {{ display:inline-flex; align-items:center; gap:6px; min-height:40px; padding:0 14px; border:1px solid var(--bleu); border-radius:var(--rayon); font-size:14px; font-weight:500; text-decoration:none; }}
.maj:hover {{ background:var(--bleu); color:var(--blanc); }}
.maj:focus-visible {{ outline:2px solid var(--bleu-nuit); outline-offset:2px; }}
main {{ max-width:1180px; margin:0 auto; padding:28px 20px 48px; display:flex; flex-direction:column; gap:28px; }}
.ligne {{ display:flex; flex-direction:column; gap:24px; }}
.resume {{ display:flex; flex-direction:column; gap:16px; }}
.carte {{ background:var(--blanc); border-radius:var(--rayon); padding:20px; display:flex; flex-direction:column; gap:16px; min-width:0; }}
.tete {{ display:flex; flex-wrap:wrap; justify-content:space-between; gap:4px 16px; align-items:baseline; }}
.alerte {{ background:var(--blanc); border-radius:var(--rayon); padding:16px 18px; display:flex; gap:12px; align-items:flex-start; box-shadow:inset 0 0 0 1px #f3c9c8; }}
.alerte .icone {{ width:22px; height:22px; }}
.alerte-titre {{ font-weight:700; font-size:16px; margin-bottom:2px; }}
.completer {{ display:flex; gap:8px; align-items:flex-start; font-size:14px; }}
.completer .icone {{ margin-top:3px; }}
.icone {{ flex:none; }}
.frise {{ position:relative; padding-top:30px; }}
.repere {{ position:absolute; top:0; height:84px; width:2px; margin-left:-1px; background:var(--bleu-nuit); z-index:1; }}
.repere span {{ position:absolute; top:0; left:50%; transform:translateX(-50%); background:var(--bleu-nuit); color:#fff; font-size:12px; font-weight:700; padding:2px 8px; border-radius:4px; white-space:nowrap; }}
.repere.a-gauche span {{ left:0; transform:none; }} .repere.a-droite span {{ left:auto; right:0; transform:none; }}
.bandeau {{ position:relative; height:48px; }}
.seg {{ position:absolute; top:0; bottom:0; }}
.seg:first-child {{ border-radius:var(--rayon) 0 0 var(--rayon); }} .seg:last-child {{ border-radius:0 var(--rayon) var(--rayon) 0; }}
.etiquettes {{ position:relative; height:40px; margin-top:8px; font-size:13px; line-height:1.4; }}
.etiq-inc {{ position:absolute; top:0; white-space:nowrap; overflow:hidden; }}
.etiq-inc strong {{ display:block; }} .etiq-inc .dates {{ color:var(--texte2); }}
.chiffres {{ display:flex; flex-wrap:wrap; gap:16px 36px; border-top:1px solid var(--filet); padding-top:16px; }}
.chiffre {{ font-size:26px; font-weight:700; font-variant-numeric:tabular-nums; }}
.chiffres .sec {{ font-size:13px; max-width:24ch; }}
.cycle {{ font-size:14px; border-top:1px solid var(--filet); padding-top:14px; }}
.legende {{ display:flex; flex-wrap:wrap; gap:6px 18px; font-size:13px; color:var(--texte2); }}
.legende span {{ display:inline-flex; align-items:center; gap:6px; }}
.legende i {{ display:inline-block; width:16px; border-top:2px solid; }}
.legende i.barre {{ width:10px; height:10px; border:0; border-radius:2px; }}
.defile {{ overflow-x:auto; max-width:100%; }}
.graphe {{ display:block; width:100%; min-width:640px; height:auto; }} .graphe.etroit {{ min-width:440px; }}
.grille {{ stroke:var(--filet); }} .base {{ stroke:#c9ced3; }} .jalon {{ stroke:#d5d9dd; stroke-dasharray:3 4; }}
.axe {{ fill:var(--texte2); font-size:12px; }} .etiq {{ fill:var(--texte); font-size:13px; font-weight:700; }}
polyline {{ fill:none; stroke-linejoin:round; }}
.s-fait {{ stroke:var(--bleu); stroke-width:2.5; }} .s-total {{ stroke:var(--orange); stroke-width:2; }}
.s-prevu {{ stroke:var(--gris); stroke-width:1.5; stroke-dasharray:6 4; }}
.s-projection {{ stroke:var(--bleu); stroke-width:1.5; stroke-dasharray:2 5; stroke-linecap:round; }}
.m-fait {{ fill:var(--bleu); stroke:var(--blanc); stroke-width:2; }}
.b-fait {{ fill:var(--bleu); }} .b-engage {{ fill:#b9c2cb; }}
.pt:hover circle {{ r:6; }} .pt:hover rect {{ opacity:.8; }}
.t {{ width:100%; border-collapse:collapse; font-size:14px; }}
.t th, .t td {{ text-align:left; padding:11px 12px; border-bottom:1px solid var(--filet); vertical-align:top; }}
.t thead th {{ font-weight:500; color:var(--texte2); padding-top:0; }}
.t tbody th {{ font-weight:500; }}
.t tbody tr:last-child > * {{ border-bottom:0; }}
.t .num {{ text-align:right; font-weight:700; font-variant-numeric:tabular-nums; }}
.indicateurs {{ min-width:720px; table-layout:fixed; }}
.indicateurs thead th:nth-child(1) {{ width:15%; }} .indicateurs thead th:nth-child(2) {{ width:31%; }}
.indicateurs thead th:nth-child(3) {{ width:12%; }} .indicateurs thead th:nth-child(4) {{ width:16%; }}
.indicateurs thead th:nth-child(5) {{ width:26%; }}
.etat {{ display:inline-flex; gap:6px; align-items:center; font-weight:500; }}
details summary {{ cursor:pointer; color:var(--bleu); font-size:14px; padding:12px 12px 4px; }}
details[open] summary {{ margin-bottom:8px; }}
.vide {{ color:var(--texte2); }}
footer {{ font-size:13px; color:var(--texte2); border-top:1px solid var(--filet); padding-top:16px; }}
@media (min-width:760px) {{
  .entete > div {{ padding:16px 32px; }}
  main {{ padding:40px 32px 64px; gap:36px; }}
  .carte {{ padding:28px; }}
  h1 {{ font-size:44px; }}
  .ligne {{ flex-direction:row; align-items:stretch; }}
  .ligne > * {{ flex:1 1 0; }} .ligne > .large {{ flex-grow:1.4; }} .planning {{ align-self:flex-start; }}
}}
@media (max-width:599px) {{ .etiq-inc .long, .etiq-inc .dates {{ display:none; }} }}
</style></head><body>
<header class="entete"><div><p><strong>Plateforme décisionnelle, suivi du projet</strong></p>
<div class="releve"><p class="sec">Relevé du {date_longue(aujourd_hui)}, {html.escape(depot)}</p>
<a class="maj" href="{html.escape(lien_maj)}" target="_blank" rel="noopener"><svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 4v6h-6"/><path d="M20.5 15a9 9 0 1 1-2.1-9.4L23 10"/></svg>Mettre à jour</a></div></div></header>
<main>
<section class="ligne">
<div class="resume"><h1>{titre}</h1>{cartes}
<p class="sec">Sur les {len(r["kpi"])} indicateurs : {synthese}.</p>{completer}</div>
<div class="carte large planning"><div class="tete"><h2>Où en est le planning</h2><p class="sec">{echeance}</p></div>
<div class="frise"><div class="repere{cote}" style="left:{p_jour:.2f}%"><span>Aujourd'hui</span></div>
<div class="bandeau">{"".join(segments)}</div><div class="etiquettes">{"".join(etiquettes)}</div></div>
<div class="chiffres">{chiffres}</div>{cycle}</div>
</section>
<section class="carte"><div class="tete"><h2>Burn-up du périmètre engagé (points)</h2>
<p class="legende"><span><i style="border-color:var(--bleu)"></i>Terminé</span><span><i style="border-color:var(--orange)"></i>Périmètre</span>
<span><i style="border-top:2px dashed var(--gris)"></i>Prévu à date</span>{legende_projection}</p></div>
<div class="defile">{svg_burnup(hist, r)}</div>
<details><summary>Voir les relevés en tableau</summary><div class="defile"><table class="t"><thead><tr><th scope="col">Date</th>
<th scope="col">Terminé</th><th scope="col">Prévu à date</th><th scope="col">Périmètre</th></tr></thead><tbody>{table_hist}</tbody></table></div></details>
</section>
<section class="carte"><h2>Les {len(r["kpi"])} indicateurs</h2>{indicateurs}</section>
<section class="ligne">
<div class="carte large"><div class="tete"><h2>Vélocité par itération (points)</h2>
{legende_velocite}</div>
<div class="defile">{svg_velocite(r["velocites"])}</div></div>
<div class="carte"><h2>Anomalies ouvertes</h2>
<div class="defile"><table class="t"><thead><tr><th scope="col">Ticket</th><th scope="col">Sévérité</th></tr></thead><tbody>{anomalies}</tbody></table></div>
<p class="sec">Délai médian de correction : {html.escape(k9["valeur"])}, cible {html.escape(k9["cible"])}.</p></div>
</section>
<footer>Relevé automatique chaque matin, du lundi au vendredi, à partir de Linear et de GitHub. Pour des chiffres plus frais dans la journée : « Mettre à jour » ouvre GitHub, cliquer sur Run workflow (accès en écriture au dépôt requis), puis recharger cette page deux minutes plus tard. Les titres des tickets, la satisfaction des référents et la charge ne sont pas publiés.</footer>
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

    # Historique des jours de semaine reconstitué à partir des dates de clôture.
    hist, d = [], debut - dt.timedelta(days=1)
    while (d := d + dt.timedelta(days=1)) < aujourd_hui:
        if d.weekday() > 4:
            continue
        etat = []
        for i in items:
            ferme = jour(i["ferme_le"]) if i["ferme_le"] else None
            etat.append(dict(i, statut="Done" if ferme and ferme <= d else "En cours", ferme_le=i["ferme_le"] if ferme and ferme <= d else None))
        releve = calculer(dict(donnees, items=etat), cfg, hist, d)["releve"]
        hist.append(releve)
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
        aujourd_hui = jour(args.date) if args.date else dt.date(2027, 5, 26)
        donnees, historique = donnees_demo(cfg, aujourd_hui)
        depot = "démonstration (données fictives)"
    else:
        aujourd_hui = jour(args.date) if args.date else dt.datetime.now(FUSEAU).date()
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
    (sortie / "index.html").write_text(page_html(resultat, historique, depot,
                                                     f"https://github.com/{cfg['depot']}/actions/workflows/kpi.yml"),
                                           encoding="utf-8")
    Path("resume.md").write_text(resume_markdown(resultat), encoding="utf-8")
    # Le ticket « Alerte KPI » se traite au point d'équipe : seul le relevé planifié du mercredi y écrit.
    if not args.demo and os.environ.get("GITHUB_EVENT_NAME") == "schedule" and aujourd_hui.weekday() == 2:
        alerter_linear(cle, cfg, alertes_markdown(resultat))
    print(resume_markdown(resultat))
    return 0


if __name__ == "__main__":
    sys.exit(main())
