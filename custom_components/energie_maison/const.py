"""Constantes de l'intégration Énergie Maison."""
from __future__ import annotations

DOMAIN = "energie_maison"
NAME = "Énergie Maison"

# Configuration
CONF_ENEDIS_TOKEN = "enedis_token"
CONF_ENEDIS_PRM = "enedis_prm"
CONF_GRDF_USERNAME = "grdf_username"
CONF_GRDF_PASSWORD = "grdf_password"
CONF_GRDF_PCE = "grdf_pce"

# Options
CONF_HC_RANGES = "heures_creuses"
# Anciennes options (MyElectricalData, retiré en 1.5.0) : effacées au démarrage
OBSOLETE_OPTIONS = ("med_client_id", "med_client_secret")
CONF_HC_BY_CURVE = "hc_hp_par_courbe"  # calcul HP/HC par la courbe de charge au lieu des index
CONF_PRICE_HP = "prix_hp"
CONF_PRICE_HC = "prix_hc"
CONF_PRICE_GAS = "prix_gaz"
CONF_TREND_THRESHOLD = "seuil_tendance"
CONF_CURVE_HISTORY_MONTHS = "historique_courbe_mois"

DEFAULT_HC_RANGES = ""  # vide = détection automatique via les index Enedis
DEFAULT_TREND_THRESHOLD = 5.0
DEFAULT_CURVE_HISTORY_MONTHS = 12
MAX_CURVE_HISTORY_MONTHS = 24

# Conso API (passerelle vers l'API Enedis « Mesure synchrone V2 »)
CONSO_API_URL = "https://conso.boris.sh/api"
ENEDIS_DAILY_HISTORY_DAYS = 3 * 365  # Enedis garde ~36 mois de quotidien
ENEDIS_DAILY_CHUNK_DAYS = 90
ENEDIS_CURVE_CHUNK_DAYS = 7  # max 7 jours par appel pour la courbe de charge
ENEDIS_CURVE_CHUNKS_PER_UPDATE = 20  # rattrapage progressif de l'historique

GRDF_HISTORY_DAYS = 3 * 365
LIGHT_HISTORY_DAYS = 400  # premier chargement : de quoi comparer à l'an dernier

# Rafraîchissement
UPDATE_INTERVAL_HOURS = 1  # vérification locale ; les appels Enedis sont plafonnés à part
GRDF_MIN_HOURS_BETWEEN_LOGINS = 8
GRDF_MAX_LOGINS_PER_DAY = 2  # connexions à l'espace client GRDF, réessais compris

# Séries stockées (kWh par jour, clé = date ISO)
SERIES_ELEC = "electricite"
SERIES_HP = "electricite_hp"
SERIES_HC = "electricite_hc"
SERIES_GAS = "gaz"
SERIES_TOTAL = "total"
SERIES_COST = "cout"

SERIES_LABELS = {
    SERIES_ELEC: "Électricité",
    SERIES_HP: "Heures pleines",
    SERIES_HC: "Heures creuses",
    SERIES_GAS: "Gaz",
    SERIES_TOTAL: "Électricité + gaz",
    SERIES_COST: "Coût",
}

# Comparaisons
CMP_MONTH = "mois_vs_mois_precedent"
CMP_MONTH_YOY = "mois_vs_annee_precedente"
CMP_WEEK = "7j_vs_7j_precedents"
CMP_LAST_MONTH_YOY = "mois_dernier_vs_annee_precedente"
CMP_YEAR = "annee_vs_annee_precedente"

COMPARISON_LABELS = {
    CMP_MONTH: "Mois en cours vs même période du mois dernier",
    CMP_MONTH_YOY: "Mois en cours vs même période l'an dernier",
    CMP_WEEK: "7 derniers jours vs 7 jours précédents",
    CMP_LAST_MONTH_YOY: "Mois dernier vs même mois l'an dernier",
    CMP_YEAR: "Depuis le 1er janvier vs même période l'an dernier",
}

TREND_UP = "hausse"
TREND_DOWN = "baisse"
TREND_STABLE = "stable"

CARD_URL = f"/{DOMAIN}/energie-maison-card.js"

# Conso API : règles d'usage (https://conso.boris.sh/blocage-ip)
MAX_CALLS_PER_DAY = 3  # tous types confondus, réessais compris
FIRST_ATTEMPT_HOUR = 10  # Enedis publie la veille dans la matinée
RETRY_DELAY_HOURS = 5  # un seul réessai dans la journée si la veille manque
FIRST_HISTORY_DAYS = 365  # première installation : une seule requête d'un an
