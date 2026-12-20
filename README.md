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
3. Pour le découpage HC/HP : dans votre espace client Enedis, activez **l'enregistrement de la consommation horaire** (courbe de charge). Sans cela, vous aurez le total quotidien mais pas HC/HP.

Conso API utilise la nouvelle API Enedis « Mesure synchrone V2 ». L'ancienne a été coupée fin novembre 2026.

### Gaz (GRDF)
L'e-mail et le mot de passe de votre **espace client GRDF**, et votre numéro **PCE** (14 chiffres, sur la facture de gaz). La récupération passe par la bibliothèque [pygazpar](https://pypi.org/project/pygazpar/), installée automatiquement.

L'électricité et le gaz sont tous deux facultatifs : vous pouvez n'en configurer qu'un.

## Installation

**Avec HACS** : *HACS → ⋮ → Dépôts personnalisés*, ajoutez l'URL du dépôt (type *Intégration*), installez **Énergie Maison**, puis redémarrez.

**À la main** : copiez `custom_components/energie_maison` dans le dossier `custom_components` de votre configuration Home Assistant, puis redémarrez.

Ensuite : *Paramètres → Appareils et services → Ajouter une intégration → Énergie Maison*.

Home Assistant 2025.10 ou plus récent est nécessaire.

## Heures creuses

Indiquez vos plages telles qu'elles figurent sur votre facture :

| Contrat | Saisie |
|---|---|
| HC de nuit classique | `22:00-06:00` |
| HC en deux plages | `01:30-07:30; 12:30-14:30` |
| Option Base | *(laisser vide)* |

Si vous changez les plages dans les options, tout l'historique HC/HP est recalculé.

**Comment le calcul est fait.** Enedis fournit une courbe de charge par pas de 30 minutes. Chaque demi-heure est classée HC ou HP selon son heure de début. Ensuite, la proportion obtenue est appliquée au **relevé quotidien officiel**, si bien que HP + HC = total du jour. Un jour sans courbe complète garde son total, mais n'a pas de découpage HC/HP.

## Options

*Paramètres → Appareils et services → Énergie Maison → Configurer*

- **Prix HP, HC, gaz** (€/kWh TTC, hors abonnement). Ils activent les capteurs de coût. En option Base, seul le prix HP compte.
- **Seuil « stable »** (5 % par défaut). En dessous de cette variation, la tendance est *stable*.
- **Historique HC/HP** : de 1 à 24 mois. La courbe de charge se récupère par blocs de 7 jours, en douceur : environ 4 mois par mise à jour, toutes les 3 heures.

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

Autres capteurs : `<énergie>_dernier_jour`, `<énergie>_mois_en_cours`, `part_heures_creuses`, et `mise_a_jour` (diagnostic : erreurs, date de début de la courbe).

## Graphiques

### La carte
Elle est chargée automatiquement, sans ressource à ajouter :

```yaml
type: custom:energie-maison-card
title: Énergie
jours: 30   # facultatif, de 7 à 45
```

Elle comporte des onglets Électricité / Gaz / Total / Coût, les tendances, l'histogramme des derniers jours (HP et HC empilés) et les mois de l'année en cours face à l'année précédente. Survolez ou touchez une barre pour voir le détail.

### Tableau de bord complet
`dashboards/energie.yaml` contient un tableau de bord prêt à coller : la carte, les tendances, des graphiques natifs et un résumé.

### Tableau de bord Énergie de Home Assistant
Les statistiques `energie_maison:electricite_hp`, `energie_maison:electricite_hc` (ou `energie_maison:electricite`) et `energie_maison:gaz` peuvent être ajoutées dans *Paramètres → Tableaux de bord → Énergie*. Les valeurs étant quotidiennes, elles apparaissent sur l'heure de minuit.

## Service

`energie_maison.mettre_a_jour` relance la récupération. Options :
- `forcer_grdf: true` pour se reconnecter à GRDF tout de suite ;
- `recalculer_heures_creuses: true` pour tout re-télécharger.

## Bon à savoir

- Enedis publie la veille vers 8 h, parfois un peu plus tard. GRDF a souvent 2 à 3 jours de retard. L'intégration vérifie toutes les 3 heures, et se connecte à GRDF au plus une fois toutes les 8 heures.
- Au premier démarrage, environ 3 ans d'historique quotidien sont récupérés (électricité et gaz).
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
