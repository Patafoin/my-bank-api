# My Bank API

🇬🇧 [Read in English](https://github.com/Patafoin/my-bank-api/blob/main/README.md)

Serveur auto-hébergé, sans interface, de gestion de finances personnelles, sur le modèle des logiciels de comptes sur ordinateur comme MS Comptes Bancaires. Son client principal est l'intégration Home Assistant [My Bank](https://github.com/Patafoin/ha-my-bank/blob/main/README.fr.md).

Python 3.13 · FastAPI · SQLAlchemy 2 + Alembic · SQLite (WAL). Environ 60 à 100 Mo de RAM.

## Installation

### Application Home Assistant (add-on)

Nécessite Home Assistant OS ou une installation Supervised (amd64 ou aarch64) ; testé sur Home Assistant OS 18.3 avec Home Assistant 2026.10.0. Paramètres → **Applications** → **Installer une application** → ⋮ → **Dépôts**, ajoutez `https://github.com/Patafoin/ha-addons`, puis installez **My Bank API** (les versions plus anciennes de Home Assistant appellent les applications *modules complémentaires*). L'application crée un jeton pour Home Assistant et s'annonce d'elle-même : l'intégration My Bank se configure en un clic. Voir la documentation de l'application.

### Docker

```bash
curl -O https://raw.githubusercontent.com/Patafoin/my-bank-api/main/compose.example.yaml
openssl rand -hex 32   # génère un jeton : collez-le dans MYBANK_API_TOKEN du fichier, gardez-le pour Home Assistant
docker compose -f compose.example.yaml up -d
curl http://localhost:9931/api/v1/health
```

Image multi-architecture (amd64, arm64) : `ghcr.io/patafoin/my-bank-api:<version>` ou `:latest`. Les migrations de schéma sont appliquées automatiquement au démarrage.

**Gardez l'API sur votre réseau local.** Ne l'exposez jamais sur Internet. Si Home Assistant tourne sur la même machine en `network_mode: host`, publiez le port sur l'interface locale seulement : `"127.0.0.1:9931:8000"` au lieu de `"9931:8000"`, et indiquez `http://127.0.0.1:9931` dans l'intégration. Gardez `9931:8000` si Home Assistant tourne sur une autre machine ou dans un conteneur sur un autre réseau Docker.

## Réglages

| Variable | Défaut | Rôle |
|---|---|---|
| `MYBANK_API_TOKEN` | — | Jeton accepté par l'API (créé ou mis à jour au démarrage, stocké haché). Le moyen le plus simple de donner l'accès à Home Assistant. Supprimer la variable le révoque au démarrage suivant |
| `MYBANK_DATA_DIR` | `/data` | Dossier de la base `my_bank.sqlite` |
| `MYBANK_BACKUP_DIR` | `/backups` (`/data/backups` dans l'application Home Assistant) | Dossier des sauvegardes nocturnes |
| `MYBANK_BACKUP_HOUR` | `3` | Heure locale de la sauvegarde nocturne |
| `MYBANK_BACKUP_KEEP_DAILY` / `_MONTHLY` | `14` / `12` | Rotation |
| `MYBANK_JOBS_ENABLED` | `true` | Tâches quotidiennes (génération des opérations planifiées, sauvegarde) |
| `MYBANK_DOCS` | `false` | Documentation interactive `/docs`, `/redoc` et `/openapi.json`. Coupée par défaut car ces pages se lisent sans jeton (elles décrivent l'API, pas vos données). Mettre `true` pour les consulter |

Le conteneur abandonne lui-même les privilèges root (utilisateur `mybank`, uid 1000) ; `user: "1000:1000"` dans le compose fonctionne aussi.

## Ligne de commande

```bash
docker exec my-bank-api my-bank token create ha     # affiche le jeton une seule fois
docker exec my-bank-api my-bank token list
docker exec my-bank-api my-bank token revoke ha
docker exec my-bank-api my-bank backup              # instantané SQLite cohérent, immédiat
```

Sauvegardes : un instantané cohérent (API de sauvegarde SQLite) au démarrage s'il n'y en a pas encore pour la journée, puis chaque nuit ; 14 quotidiennes + 1 par mois pendant 12 mois. Copiez le dossier `backups`, pas la base en cours d'utilisation.

## Concepts

- **Montants** : chaînes décimales dans l'API (`"-14.80"`, la virgule est acceptée en entrée), centimes entiers dans la base.
- **État d'une opération** : `0` non pointée, `1` pointée, `2` rapprochée.
- **Profils** (`/profiles`) : des jeux séparés de comptes, rubriques, classes et tiers (aucune notion de droits, juste des vues séparées). Toute base en a au moins un ; les données existantes vont au premier (`Default`, renommable). Les créations acceptent un `profile_id` facultatif (par défaut le premier profil, par `position` puis identifiant), les listes un filtre `profile_id` (aussi sur les opérations, planifications, échéances à venir et budgets, par leur compte). Une opération, planification, un virement ou un budget ne peut référencer que des tiers, rubriques, classes et comptes du profil de son compte (422 sinon). Noms uniques par profil. Un profil se supprime vide, ou avec toutes ses données (`DELETE /profiles/{id}?with_data=true` : comptes, opérations rapprochées comprises, justificatifs, planifications, budgets, rubriques, classes, tiers) ; jamais le dernier. `GET /profiles` donne les nombres de chaque profil, opérations comprises. Modes de règlement et comptes partagés communs à tous les profils.
- **Comptes** : une devise (ISO 4217, ex. EUR, USD, GBP ; EUR par défaut), un par profil peut être `is_default` (présélectionné partout où un compte se choisit ; en définir un nouveau efface le précédent).
- **Trois soldes par compte** : `total` (toutes les opérations, y compris à date future, sauf si `date` est fourni), `pointed` (états 1 et 2), `reconciled` (état 2). Le solde initial est inclus dans les trois.
- **Les opérations rapprochées restent modifiables** (montant, date, compte, ventilation compris : le solde rapproché suit) ; seule leur suppression est refusée (409) tant que l'opération n'est pas dé-rapprochée.
- **Ventilations** : chaque opération a au moins une ligne ; leur somme est égale au montant.
- **Virements** : deux opérations jumelles (`transfer_peer_id`) ; le montant et la date se reportent d'une jambe à l'autre, l'état de pointage reste propre à chaque jambe. Refusé (422) entre deux comptes de devises différentes : l'application ne convertit jamais.
- **Catégories** : arborescence illimitée, typée `income` / `expense` / `savings` (hérité de la racine). **Classes** : un second axe de classement, lui aussi arborescent.
- **Opérations planifiées** (`/schedules`) : une règle de répétition (première date, tous les N jours / semaines / mois / trimestres / ans, sans fin / jusqu'à une date / après N échéances) et un modèle d'opération (tiers, moyen de paiement, catégorie, classe, ou virement vers un autre compte). Mode `periodic` (montant fixe) ou `installments` (échéancier fini, un montant — et éventuellement une date — par échéance, `PUT /schedules/{id}/occurrences`). Les dates sont calculées à partir de la première échéance (31 janvier → 28/29 février → 31 mars). Les échéances sont générées au démarrage, chaque nuit et à la création, quand leur date ≤ aujourd'hui + `lead_days`, jamais avant `generate_from` ; chacune une seule fois. Une échéance peut être sautée, rétablie ou saisie en avance à la main. `due_days` facultatif : chaque opération générée reçoit une date limite de paiement égale à sa date + `due_days` jours (0 = le jour même).
- **Mois** (`/periods`) : les mois d'un profil peuvent commencer un autre jour que le 1er, par exemple le jour de paie. `PATCH /periods/settings` règle la règle (`start_day`, `previous_month` : janvier du 25 décembre au 24 janvier), `PUT /periods/starts/{month}` donne à un mois sa propre date de début (`start: null` la retire), `GET /periods` renvoie la règle, ces dates et les mois précédent, en cours et suivant. Les rapports de budget suivent ; par défaut, mois du calendrier.
- **Budgets** (`/budgets`) : un budget par compte et par plage de mois (sans chevauchement), une grille catégories × mois (`PUT /budgets/{id}/lines`), copie vers une nouvelle période, rapport prévu / réalisé / écart. Les montants prévus sont positifs dans le sens naturel de la catégorie ; les chiffres d'une catégorie incluent ses sous-catégories ; un écart positif est favorable.
- **Déplacement en masse** (`POST /{accounts|categories|classes|payees}/{id}/move`, `{"target_id": …}`) : toutes les opérations et planifications d'un élément passent sur un autre. Les comptes et les tiers exposent un `transaction_count`.
- **Dépenses partagées** (`/shared-accounts`, indépendantes des comptes bancaires) : participants (au moins deux), dépenses (qui a payé, montant positif, date, libellé). Part de chacun = total ÷ participants, les centimes restants allant aux plus gros payeurs ; prochain payeur = celui qui a le moins payé ; équilibrage = au plus n − 1 remboursements. La clôture (`PATCH {"closed": true}`) fige le compte ; il peut être rouvert.
- **Date limite de paiement** (`due_date`, facultative, nulle par défaut) : une opération dont la date limite est dépassée et qui n'est pas pointée est impayée ; `GET /transactions?due_before=…&state=0` liste les impayées dues au plus tard à cette date.
- **Justificatifs** (`PUT`/`DELETE /transactions/{id}/attachment`, `GET .../attachment/content`) : un par opération, soit un lien, soit un fichier (base64 en entrée, 10 Mio au maximum, stocké en base) ; le remplacer retire le précédent.

## API

Préfixe `/api/v1`, en-tête `Authorization: Bearer <jeton>` partout sauf sur `/health`. Documentation interactive : `/docs` (descriptions en français), avec `MYBANK_DOCS=true` (option **docs** dans l'application Home Assistant).

Les messages d'erreur suivent l'en-tête `Accept-Language` : `en`, `fr` ou `de` (anglais pour toute autre langue, français en l'absence d'en-tête). L'intégration Home Assistant envoie la langue de Home Assistant. Les traductions se trouvent dans `src/my_bank_api/i18n_messages.py`, indexées par le texte français passé à `tr()` ; un test vérifie que chaque message a une version anglaise et une version allemande.

## Import depuis MS Comptes Bancaires

`POST /api/v1/import/ms` avec les exports QIF et le CSV des tiers, encodés en base64 ; `dry_run` vaut `true` par défaut (le rapport est calculé, rien n'est enregistré). Uniquement dans des comptes vides. Équivalent en ligne de commande :

```bash
docker cp tiers.csv my-bank-api:/tmp/ && docker cp courant.qif my-bank-api:/tmp/
docker exec my-bank-api my-bank import-ms --payees /tmp/tiers.csv "Courant=/tmp/courant.qif"            # essai à blanc
docker exec my-bank-api my-bank import-ms --apply --payees /tmp/tiers.csv "Courant=/tmp/courant.qif"    # pour de vrai
```

## Import de relevés bancaires

Dans un compte **existant**, autant de fois qu'on veut (contrairement à l'import MS Comptes Bancaires ci-dessus, une migration dans des comptes vides).

- **Formats** : CSV (séparateur, en-tête, format de date, séparateur décimal et colonnes devinés — date, montant signé ou colonnes débit/crédit ou colonne de sens comme `D`/`C` ou `Af`/`Bij`, libellé, tiers, référence de la banque — ou donnés dans `csv` ; la correspondance utilisée est retenue pour le compte), OFX/QFX, CAMT.053 (ISO 20022, écritures comptabilisées seulement), MT940 (détails `/NAME/…/REMI/…` et `?20…?32` reconnus) et QIF. Le format est reconnu d'après le contenu et le nom du fichier. Un XML avec DTD ou entités est refusé.
- **`POST /import/bank/preview`** (`account_id`, `content_base64`, et au besoin `filename`, `format`, `csv`, `match_days`) : rien n'est enregistré. Chaque ligne reçoit un statut : `duplicate` (déjà importée dans ce compte : reconnue par la référence de la banque, sinon par une empreinte date, montant et libellé, les lignes identiques d'un même fichier étant numérotées), `match` (une opération saisie à la main — jamais importée — de même montant, datée au plus `match_days` jours avant ou après : elle sera complétée et pointée au lieu d'être dupliquée ; les autres candidates sont listées) ou `new`, avec un tiers et une rubrique proposés. Une ligne de même montant qu'une opération déjà importée depuis **un autre fichier** (par exemple l'OFX puis le CSV d'un même relevé, dont les identifiants diffèrent), datée au plus `match_days` jours avant ou après, est un doublon probable : `duplicate` avec `probable: true`, ignorée par défaut mais créable quand même. Pour toute ligne qui correspond à une opération existante, `match` la donne (libellé, tiers, rubrique). Quand les colonnes d'un CSV ne se devinent pas, l'aperçu répond avec `error` et les colonnes lues, pour les choisir.
- **Propositions** : le libellé de la banque est gardé sur chaque opération importée (`bank_label`), avec une clé qui retire les mots contenant un chiffre (dates, numéros de facture ou de carte) et les mots ajoutés par les banques (`CB`, `PRLV`, `SEPA`, `VIR`, `PAYPAL`…) : `PRLV SEPA ACME ENERGIE FAC 12345` et `… FAC 98765` ont la même clé, `ACME ENERGIE`. Une nouvelle ligne reprend le tiers et la rubrique de la dernière opération de même clé, sinon d'une clé proche (même premier mot, ou la plupart des mots en commun), sinon d'un tiers existant dont le nom figure dans le libellé ; à défaut, le nom de la contrepartie donné par la banque devient un nouveau tiers. Une opération importée corrigée sert donc au prochain import.
- **`POST /import/bank`** : mêmes champs, plus `decisions` (par ligne : `create` avec `payee_id`/`payee_name`, `category_id`, `label` ; `match` avec `transaction_id` ; `skip`) et `state` (des opérations créées, pointées par défaut). Les lignes non citées suivent l'aperçu. Renvoie le lot d'import.
- **`GET /import/batches`**, **`DELETE /import/batches/{id}`** : liste et annulation des imports (opérations créées supprimées, opérations complétées remises dans leur état d'avant ; refusée dès que l'une d'elles a été rapprochée).
- **`GET`/`PATCH /import/settings`** : `match_days` (7 par défaut, de 0 à 60).
- Si le fichier donne un solde de fin (OFX, CAMT.053, MT940), l'aperçu le compare au solde pointé qu'aura le compte après l'import.
- L'aperçu liste aussi, dans `unmatched`, les opérations du compte entre la première et la dernière date du relevé qu'aucune ligne du fichier ne reconnaît (un doublon saisi à la main, une opération pointée avant que la banque ne la passe, un montant mal saisi) : quand tout le relevé est déjà dans le compte mais que le solde ne correspond pas, l'écart est là.

## Ajustement de solde

`POST /api/v1/accounts/{id}/adjust-balance` (`balance`, et au besoin `date` — aujourd'hui par défaut —, `basis` `total` ou `pointed`, `label`, `state`, `category_id`, `payee_name`) : enregistre une opération de l'écart entre le solde constaté (relevé, appli de la banque) et le solde calculé à cette date. Rien n'est créé s'ils sont déjà égaux. Pour un compte dont on ne peut pas importer les opérations (carte prépayée, espèces), ou un dernier écart que rien n'explique.

## Données de démonstration

`scripts/demo_data.py` remplit une instance **vide** avec des données fictives (comptes, quatre mois d'opérations, planifications, un budget, des dépenses partagées), en anglais, français ou allemand. Bibliothèque standard uniquement :

```bash
python3 scripts/demo_data.py --url http://localhost:9931 --token <jeton> --lang fr
```

## Développement

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q             # tests rapides
.venv/bin/python -m pytest -q -m slow -s  # test de charge, 100 000 opérations
.venv/bin/ruff check src tests scripts
```

Nouvelle migration de schéma (après modification de `models.py`) :

```bash
.venv/bin/python -c "from alembic import command; from my_bank_api.migrate import alembic_config; \
command.upgrade(c := alembic_config('sqlite:////tmp/gen.sqlite'), 'head'); \
command.revision(c, message='description', autogenerate=True, rev_id='0004')"
```

Publication : augmentez la version dans `pyproject.toml` et `src/my_bank_api/__init__.py`, puis posez le tag `vX.Y.Z` : GitHub Actions publie l'image ; reportez ensuite la même version dans le `config.yaml` de l'application ([ha-addons](https://github.com/Patafoin/ha-addons)).

## Licence

MIT
