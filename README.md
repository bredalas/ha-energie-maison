# Énergie Maison — Enedis + GRDF pour Home Assistant

Intégration Home Assistant qui rassemble l'**électricité** (compteur Linky, via Enedis) et le **gaz** (compteur Gazpar, via GRDF) :

- consommation quotidienne, découpage **heures pleines / heures creuses** ;
- **comparaisons en %** avec tendance *hausse / baisse / stable* ;
- coût estimé si vous indiquez vos prix ;
- **statistiques long terme** utilisables dans le tableau de bord Énergie ;
- une **carte avec graphiques**, chargée automatiquement.

![Aperçu de la carte (données fictives)](docs/apercu.png)

## Ce qu'il faut avant d'installer

### Électricité (Enedis)
1. Allez sur **https://conso.boris.sh**, connectez-vous avec votre compte Enedis et acceptez le partage. Vous obtenez un **jeton**.
2. Notez votre **PRM** (14 chiffres, sur la facture ou dans l'espace Enedis).

Rien à saisir pour les heures creuses : l'option tarifaire est détectée automatiquement (voir plus bas).

Conso API utilise la nouvelle API Enedis « Mesure synchrone V2 ». L'ancienne a été coupée fin novembre 2026.

### Gaz (GRDF)
L'e-mail et le mot de passe de votre **espace client GRDF**, et votre numéro **PCE** (14 chiffres, sur la facture de gaz). La récupération passe par la bibliothèque [pygazpar](https://pypi.org/project/pygazpar/), installée automatiquement.

L'électricité et le gaz sont tous deux facultatifs : vous pouvez n'en configurer qu'un.

## Installation

**Avec HACS** : *HACS → ⋮ → Dépôts personnalisés*, ajoutez l'URL du dépôt (type *Intégration*), installez **Énergie Maison**, puis redémarrez.

**À la main** : copiez `custom_components/energie_maison` dans le dossier `custom_components` de votre configuration Home Assistant, puis redémarrez.

Ensuite : *Paramètres → Appareils et services → Ajouter une intégration → Énergie Maison*.

Home Assistant 2025.10 ou plus récent est nécessaire.

## Heures creuses / heures pleines : automatique

Il n'y a **rien à saisir**. Chaque jour, Enedis relève les index de votre compteur pour chaque période de votre option tarifaire, selon le calendrier de votre fournisseur. C'est ce qui sert à la facturation. L'intégration récupère ces index (`index_consommation`) et en déduit :

- votre **option** : Base, Heures pleines / Heures creuses, Tempo… Elle s'affiche dans la carte et dans le capteur `mise_a_jour` ;
- la conso HP et HC **de chaque jour**, exactement comme sur la facture, même si vos plages changent en cours d'année. Pour Tempo, les trois HC sont regroupées en HC et les trois HP en HP.

L'heure de relevé des index n'est pas documentée. L'intégration teste les deux alignements possibles et garde celui qui retombe sur le total quotidien. Si l'index est relevé en début de journée, le découpage du dernier jour n'arrive que le lendemain.

En option Base, il n'y a pas de découpage, et les capteurs HP/HC ne sont pas créés.

### Horaires des heures creuses (affichage)
Ni Enedis (via Conso API) ni GRDF ne donnent les horaires des heures creuses. Indiquez-les dans *Énergie Maison → Configurer*, tels qu'ils figurent sur votre facture ou dans votre espace Enedis. Plusieurs créneaux sont possibles :

| Contrat | Saisie |
|---|---|
| Une plage la nuit | `22:00-06:00` |
| Deux plages | `01:30-07:30; 12:30-14:30` |
| Option Base | *(laisser vide)* |

Les créneaux qui se chevauchent ou se suivent sont regroupés. Si Enedis change vos plages (été / hiver), mettez-les à jour dans le même écran.

Ces plages ajoutent :
- `sensor.energie_maison_periode_tarifaire` : « Heures creuses » ou « Heures pleines », avec l'heure du prochain changement (`jusqu_a`) et la liste des plages ;
- `binary_sensor.energie_maison_heures_creuses_en_cours` : pratique pour lancer le lave-linge ou le chauffe-eau en heures creuses ;
- la carte « Heures creuses » (voir plus bas).

La répartition HP/HC de la consommation, elle, reste calculée automatiquement à partir des index Enedis.

### Calcul par la courbe de charge (secours)
Si la détection automatique ne fonctionne pas pour votre compteur, cochez « Calculer HP/HC avec la courbe de charge » dans les options. La répartition est alors calculée à partir de vos plages et de la courbe de charge à 30 minutes. Cette courbe doit être activée dans votre espace Enedis (« enregistrement de la consommation horaire »).

## Options

*Paramètres → Appareils et services → Énergie Maison → Configurer*

- **Prix HP, HC, gaz** (€/kWh TTC, hors abonnement). Ils activent les capteurs de coût. En option Base, seul le prix HP compte.
- **Seuil « stable »** (5 % par défaut). En dessous de cette variation, la tendance est *stable*.

## Comparaisons

Pour chaque énergie (électricité, HP, HC, gaz, total, coût) :

| Capteur `sensor.energie_maison_<énergie>_…` | Compare |
|---|---|
| `vs_mois_precedent` | du 1er du mois au dernier jour connu, contre les mêmes jours du mois précédent |
| `vs_annee_precedente` | la même période du mois, contre l'an dernier |
| `7j_vs_7j_precedents` | les 7 derniers jours, contre les 7 jours d'avant |
| `mois_dernier_vs_annee_precedente` | le dernier mois complet, contre le même mois l'an dernier |
| `annee_vs_annee_precedente` | du 1er janvier à aujourd'hui, contre la même période l'an dernier |

Les comparaisons se font **jour pour jour** : un jour manquant d'un côté est retiré des deux. On ne compare donc jamais 19 jours à 30. La valeur du capteur est le pourcentage. Les attributs donnent la tendance, les deux périodes, les deux totaux et le nombre de jours comparés. Sans assez d'historique, la valeur reste *inconnue*.

Autres capteurs : `<énergie>_dernier_jour`, `<énergie>_mois_en_cours`, `part_heures_creuses`, et `mise_a_jour` (diagnostic : option tarifaire détectée, mode, erreurs).

## Graphiques

### La carte
Elle est chargée automatiquement, sans ressource à ajouter :

```yaml
type: custom:energie-maison-card
title: Énergie
jours: 30   # facultatif, de 7 à 45
```

Elle comporte des onglets Électricité / Gaz / Total / Coût, les tendances, l'histogramme des derniers jours (HP et HC empilés) et les mois de l'année en cours face à l'année précédente. Survolez ou touchez une barre pour voir le détail.

### Carte « Heures creuses »
![Carte heures creuses](docs/apercu-heures-creuses.png)

```yaml
type: custom:energie-maison-hc-card
title: Heures creuses
```

Elle montre la période en cours avec le temps restant, une frise de la journée avec l'heure actuelle, et la liste des créneaux d'heures creuses et pleines. Le créneau en cours est mis en évidence.

### Tableau de bord complet
`dashboards/energie.yaml` contient un tableau de bord prêt à coller : la carte, les tendances, des graphiques natifs et un résumé.

### Tableau de bord Énergie de Home Assistant
Les statistiques `energie_maison:electricite_hp`, `energie_maison:electricite_hc` (ou `energie_maison:electricite`) et `energie_maison:gaz` peuvent être ajoutées dans *Paramètres → Tableaux de bord → Énergie*. Les valeurs étant quotidiennes, elles apparaissent sur l'heure de minuit.

## Service

`energie_maison.mettre_a_jour` relance la récupération, dans la limite de 3 requêtes Conso API par jour. Options :
- `forcer_grdf: true` pour se reconnecter à GRDF tout de suite ;
- `recalculer_heures_creuses: true` pour effacer le découpage HC/HP (les 7 derniers jours reviennent au prochain passage) ;
- `reessayer_enedis: true` pour autoriser de nouveau les requêtes après un blocage de Conso API.

## Bon à savoir

- Enedis publie la veille dans la matinée, parfois plus tard. GRDF a souvent 2 à 3 jours de retard.
- **Gaz** : une seule connexion réussie à l'espace GRDF par jour, puis plus rien jusqu'au lendemain, même avec « Forcer GRDF ». En cas d'échec : 2 tentatives par jour au maximum, à 8 heures d'intervalle. Si le mot de passe est refusé, l'intégration s'arrête aussitôt (pour ne pas risquer le verrouillage du compte) jusqu'à une relance avec « Forcer GRDF ».
- **Respect des règles de Conso API** ([blocage IP](https://conso.boris.sh/blocage-ip)) : Conso API repose sur des quotas Enedis partagés et bloque l'adresse IP des clients trop gourmands, parfois pour des mois. L'intégration envoie donc **au plus 3 requêtes par jour**. Le compteur est conservé même après un redémarrage, et une relance manuelle ne permet pas de le dépasser.
  - Un passage par jour à partir de 10 h : la consommation de la veille, puis les index HP/HC des 7 derniers jours.
  - Si la veille n'est pas encore publiée, un seul nouvel essai 5 heures plus tard. Sinon, ce sera le lendemain.
  - Jamais de requêtes en parallèle, ni de réessai immédiat.
- **Historique** : à l'installation, une seule requête récupère un an de consommation quotidienne. Les comparaisons « l'an dernier » sont complètes au bout d'un an. Il n'y a pas de rattrapage automatique au-delà, pour ne pas multiplier les requêtes.
- **Si Conso API bloque votre adresse IP** (erreur « HTTP 403 Attention Required | Cloudflare ») : l'intégration n'envoie **plus aucune requête** et affiche une alerte dans *Paramètres → Réparations*. Le gaz et les données déjà récupérées restent disponibles. Attendez plusieurs jours, puis lancez l'action *Énergie Maison : Mettre à jour* avec l'option **Réessayer Enedis**. Si votre fournisseur d'accès partage votre adresse IP entre plusieurs clients (CGNAT), le blocage peut venir d'un autre utilisateur.
- Si le jeton Conso API expire, Home Assistant demande d'en saisir un nouveau.
- La connexion à GRDF dépend de leur site : si GRDF le modifie, pygazpar peut cesser de fonctionner jusqu'à sa mise à jour.
- Pour voir les réponses brutes :
  ```yaml
  logger:
    logs:
      custom_components.energie_maison: debug
  ```

## Tests

```bash
pip install pytest-homeassistant-custom-component pygazpar
pytest
```
