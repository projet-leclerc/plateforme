# Suivi automatisé des KPI

Chaque matin du lundi au vendredi, le workflow « Suivi des KPI » calcule
les indicateurs du projet à partir de Linear (équipe LEC) et de GitHub, puis publie un
tableau de bord sur la branche `gh-pages`. Personne n'a de tableau à remplir : il suffit que les tickets Linear soient
tenus à jour.

| Fichier | Rôle |
|---|---|
| `.github/workflows/kpi.yml` | Workflow planifié (du lundi au vendredi à 5 h 17 UTC, soit 6 h 17 à Paris en hiver et 7 h 17 en été) et lançable à la main |
| `kpi/kpi.py` | Script de calcul, Python standard, aucune dépendance |
| `kpi/config.json` | Équipe Linear, dates des incréments, noms des groupes de labels, seuils |

Aperçu avec des données fictives :
`python3 kpi/kpi.py --demo --sortie apercu`, puis ouvrir `apercu/index.html`.

## Ce que le tableau de bord publie

Le dépôt est public, donc la branche `gh-pages`, le résumé de chaque exécution et la
page Pages le sont aussi. Le script ne publie ni titre de ticket (seulement
l'identifiant, par exemple LEC-31) ni la satisfaction des référents (K13) ni l'écart
de charge (K14).

## Correspondance avec Linear

| Notion du suivi | Dans Linear | KPI |
|---|---|---|
| Incrément | Projet dont le nom commence par « Incrément N », par exemple « Incrément 0 : Cadrage et lancement » | K1, K2, burn-up |
| Itération | Cycle de 2 semaines, du jeudi au mercredi | K3, K4 |
| Estimation | Estimation Fibonacci (1, 2, 3, 5, 8) | K1 à K5 |
| Terminé | Statut Done ; Canceled et Duplicate sortent du calcul | K1 à K4, K8 |
| Priorité | Groupe de labels Priorité : Indispensable, Souhaitable, Optionnelle, Hors périmètre | K1 |
| Type | Groupe de labels Type : Fonctionnalité, Technique, Documentation, Anomalie | séparer anomalies et périmètre |
| Sévérité | Groupe de labels Sévérité : Bloquante, Majeure, Mineure | K8 |
| Recette client | Groupe de labels Recette client : À présenter, Validée, Refusée | K12 |
| Lot | Groupe de labels Lot (optionnel, à créer quand les lots du CDC seront fixés) | aucun pour l'instant |

Les noms doivent être identiques à ceux de `config.json` (`increments`, `champs`, `valeurs`).

Règles d'équipe qui conditionnent la fiabilité des chiffres :

1. Un ticket du périmètre a toujours une estimation, un projet d'incrément et une priorité avant d'entrer dans un cycle (le tableau de bord signale les tickets sans estimation).
2. Le cycle suivant est préparé au point d'équipe du mercredi, la veille de son démarrage.
3. Une anomalie porte le label Type « Anomalie » et une sévérité.
4. Après chaque démonstration, le responsable qualité pose le label « Recette client » sur chaque fonctionnalité présentée.

## Mise en service (une fois)

1. Clé API Linear : Linear > Settings > Security & access > Personal API keys > New key.
   Permissions **Read**, **Create issues** et **Create comments**, accès limité à l'équipe
   LeclercProject (LEC). Le workflow s'exécute avec les droits de cette personne : la créer de
   préférence sur le compte du chef de projet.
2. Dépôt > Settings > Secrets and variables > Actions > *New repository secret*,
   nom `LINEAR_API_KEY`. Fixer une expiration au-delà de fin juillet 2027 et noter la
   date de renouvellement dans le planning.
3. Après la fusion dans `develop` : onglet Actions > « Suivi des KPI » > *Run workflow*.
4. Settings > Pages > *Deploy from a branch* > `gh-pages` / racine. Le tableau de bord
   est alors à l'adresse `https://projet-leclerc.github.io/plateforme/`.

## Fonctionnement au quotidien

- Pour des chiffres plus frais dans la journée : bouton « Mettre à jour » du tableau de bord, qui ouvre « Suivi des KPI » dans l'onglet Actions, puis *Run workflow*. Il faut un accès en écriture au dépôt. Ce relevé met la page à jour et entre dans l'historique, sans écrire dans Linear.
- Chaque jour de semaine, le workflow ajoute un relevé à `data/historique.json` (branche `gh-pages`) : c'est cet historique qui trace le burn-up et mesure la fiabilité des engagements. Ne pas supprimer cette branche. Il n'y a qu'une entrée par date : un relevé lancé à la main remplace celui du matin, y compris la photo d'engagement prise le jeudi, premier jour du cycle (K4).
- La référence du périmètre (K5) est le premier relevé à partir de `date_debut_projet` qui compte des points ; on peut aussi la fixer avec `points_reference`.
- Au relevé planifié du mercredi, si un indicateur est en alerte, le ticket Linear « Alerte KPI » est commenté, ou créé s'il n'existe pas. Les autres relevés n'écrivent pas dans Linear. Si le relevé du mercredi a échoué, le relancer avec *Re-run jobs*, qui garde son caractère planifié ; un nouveau *Run workflow* n'écrirait pas dans Linear. Quand tout revient dans les seuils, le ticket reçoit un commentaire mais reste ouvert : il est traité puis fermé au point d'équipe du mercredi (cause, action, responsable).
- K13 et K14 se suivent hors du dépôt. Le chef de projet tient un CSV local (`date,indicateur,valeur,commentaire`, avec les indicateurs `charge_prevue_jh`, `charge_consommee_jh` en cumul et `satisfaction` sur 5) et le lit avec `--saisie <fichier>` lors d'un calcul local, qui ne publie rien.
- K6 compte les exécutions de CI sur `develop`, aujourd'hui uniquement le workflow garde-fous. K7 (couverture) reste « n.d. » tant qu'aucune CI de tests ne publie de rapport.
- Les seuils se règlent dans `config.json` (section `seuils`) ; tout changement passe par une pull request, donc reste tracé.

## Dépannage

| Symptôme | Cause probable |
|---|---|
| `GITHUB_TOKEN ou LINEAR_API_KEY manquant` | secret `LINEAR_API_KEY` absent |
| `Linear 401` ou `Linear 400` | clé expirée, révoquée ou sans accès à l'équipe LEC |
| `Équipe Linear LEC introuvable` | clé sans accès à l'équipe, ou clé d'équipe changée dans Linear |
| Tous les indicateurs de périmètre à 0 | projets, labels ou statuts nommés autrement que dans `config.json` |
| Planning « n.d. » | aucun ticket n'a de projet d'incrément ou d'estimation |
