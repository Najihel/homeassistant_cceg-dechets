"""Client ArcGIS pour la collecte des déchets CCEG Erdre & Gesvres."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta

import aiohttp

from .holidays import effective_collection_date

_LOGGER = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Endpoints ArcGIS (service public, pas de token nécessaire)
#
# Depuis la refonte 2025 du service par la CCEG (plan de collecte PAVE),
# le FeatureServer public est organisé ainsi :
#   - layer 0 : « Communes » (limites, nom, code INSEE)
#   - layer 1 : « Secteurs de collecte » (jour de collecte, rotation, PDF)
#   - layer 2 : « bati » (non utilisé)
#
# Les géométries sont stockées en Lambert-93 (EPSG:2154), mais les requêtes
# spatiales acceptent directement des coordonnées WGS84 (inSR=4326) :
# c'est le service qui fait la reprojection.
#
# À noter : le service ne couvre actuellement que les communes du nouveau
# plan de collecte (12 communes au lancement).
# ──────────────────────────────────────────────────────────────────────────────
_ARCGIS_BASE = (
    "https://services3.arcgis.com/lJakwtA2QJJ4gJs4/arcgis/rest/services"
    "/CCEG_EPCI_DECHETS_COLLECTE_2025_PAVE_grand_public/FeatureServer"
)
_SECTEURS_URL = f"{_ARCGIS_BASE}/1/query"
_COMMUNES_URL = f"{_ARCGIS_BASE}/0/query"

_HEADERS = {
    "Referer": "https://experience.arcgis.com/",
    "Origin": "https://experience.arcgis.com",
    "User-Agent": "Mozilla/5.0 (compatible; HomeAssistant/cceg_dechets)",
    "Accept": "application/json",
}

# Tous les champs utiles du layer « Secteurs de collecte »
_OUT_FIELDS = (
    "FID,Ccodep,Codcomm,Nom,JourCol,SemPaire,SemImpaire,SemVerte,SemRouge,pdf"
)

# ──────────────────────────────────────────────────────────────────────────────
# Mapping jourcol → Python weekday (Monday = 0)
# ──────────────────────────────────────────────────────────────────────────────
JOURCOL_WEEKDAY: dict[str, int] = {
    "Lundi": 0,
    "Mardi": 1,
    "Mercredi": 2,
    "Jeudi": 3,
    "Vendredi": 4,
}


# ──────────────────────────────────────────────────────────────────────────────
# Dataclass zone
# ──────────────────────────────────────────────────────────────────────────────
@dataclass
class CollecteZone:
    """Représente une zone de collecte des déchets CCEG."""

    fid: int
    nom: str
    ccodep: str
    codcomm: str
    jourcol: str                  # "Lundi" … "Vendredi" ou "Apport volontaire"
    weekday: int | None           # None si apport volontaire
    om_semaine: str | None        # "paire" | "impaire" | None
    jj_semaine: str | None        # "paire" | "impaire" | None
    sempaire: str                 # description semaine paire
    semimpaire: str               # description semaine impaire
    url_calendrier: str           # URL du calendrier PDF (champ « pdf »)

    @property
    def is_apport_volontaire(self) -> bool:
        return self.jourcol == "Apport volontaire" or self.weekday is None

    def __str__(self) -> str:
        return self.nom or f"Zone {self.fid}"


# ──────────────────────────────────────────────────────────────────────────────
# Exceptions
# ──────────────────────────────────────────────────────────────────────────────
class CcegApiError(Exception):
    """Erreur générique lors de l'appel à l'API ArcGIS."""


class CcegZoneNotFoundError(CcegApiError):
    """Aucune zone trouvée pour les critères donnés."""


# ──────────────────────────────────────────────────────────────────────────────
# Parsing
# ──────────────────────────────────────────────────────────────────────────────
def _parse_semaine(sempaire: str, semimpaire: str) -> tuple[str | None, str | None]:
    """
    Déduit quelle semaine correspond à OM et laquelle à JJ.

    Retourne (om_semaine, jj_semaine) avec valeurs "paire" | "impaire" | None.
    """
    s_paire = (sempaire or "").lower()
    s_impaire = (semimpaire or "").lower()

    if "ordures" in s_paire or "om" in s_paire:
        return "paire", "impaire"
    if "ordures" in s_impaire or "om" in s_impaire:
        return "impaire", "paire"
    if "jaune" in s_paire or "recyclable" in s_paire:
        return "impaire", "paire"
    if "jaune" in s_impaire or "recyclable" in s_impaire:
        return "paire", "impaire"
    return None, None


def _str_field(value) -> str:
    """
    Convertit un champ ArcGIS en chaîne utilisable.

    ArcGIS peut renvoyer None, 0 (entier), "0" (chaîne sentinelle), ou une
    chaîne vide pour les champs textuels non renseignés.
    """
    if value is None:
        return ""
    if not isinstance(value, str):
        return ""  # ignore les entiers (0, etc.)
    stripped = value.strip()
    if stripped == "0":
        return ""  # "0" est la valeur sentinelle ArcGIS pour "non renseigné"
    return stripped


def _field(attrs: dict, name: str):
    """Récupère un attribut ArcGIS de façon insensible à la casse."""
    if name in attrs:
        return attrs[name]
    target = name.lower()
    for key, val in attrs.items():
        if isinstance(key, str) and key.lower() == target:
            return val
    return None


def _attrs_to_zone(attrs: dict) -> CollecteZone:
    """Convertit un dict d'attributs ArcGIS en CollecteZone."""
    # Log des valeurs brutes pour diagnostiquer les cas imprévus
    _LOGGER.debug("ArcGIS raw attrs — %s", attrs)

    jourcol = _str_field(_field(attrs, "JourCol"))
    sempaire = _str_field(_field(attrs, "SemPaire"))
    semimpaire = _str_field(_field(attrs, "SemImpaire"))

    # Fallback : la CCEG a rebaptisé les semaines de rotation « semaine
    # verte » / « semaine rouge » dans le nouveau service. Si les champs
    # SemPaire/SemImpaire sont vides, on se rabat sur SemVerte/SemRouge
    # (observation 2026 : semaine verte = semaine paire, rouge = impaire).
    if not sempaire:
        sempaire = _str_field(_field(attrs, "SemVerte"))
    if not semimpaire:
        semimpaire = _str_field(_field(attrs, "SemRouge"))

    om_semaine, jj_semaine = _parse_semaine(sempaire, semimpaire)

    _LOGGER.debug(
        "ArcGIS parsed — sempaire=%r semimpaire=%r → om_semaine=%r jj_semaine=%r",
        sempaire, semimpaire, om_semaine, jj_semaine,
    )

    return CollecteZone(
        fid=attrs.get("FID", 0),
        nom=_str_field(_field(attrs, "Nom")),
        ccodep=_str_field(_field(attrs, "Ccodep")),
        codcomm=_str_field(_field(attrs, "Codcomm")),
        jourcol=jourcol,
        weekday=JOURCOL_WEEKDAY.get(jourcol),
        om_semaine=om_semaine,
        jj_semaine=jj_semaine,
        sempaire=sempaire,
        semimpaire=semimpaire,
        url_calendrier=_str_field(_field(attrs, "pdf")) or _str_field(_field(attrs, "url")),
    )


# ──────────────────────────────────────────────────────────────────────────────
# Requêtes ArcGIS
# ──────────────────────────────────────────────────────────────────────────────
async def _query(
    session: aiohttp.ClientSession,
    params: dict,
    url: str = _SECTEURS_URL,
) -> list[dict]:
    """Effectue une requête query et retourne la liste des attributs."""
    base_params = {
        "f": "json",
        "outFields": _OUT_FIELDS,
        "returnGeometry": "false",
    }
    base_params.update(params)

    try:
        async with session.get(
            url,
            params=base_params,
            headers=_HEADERS,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            resp.raise_for_status()
            data = await resp.json(content_type=None)
    except aiohttp.ClientError as err:
        raise CcegApiError(f"Erreur réseau ArcGIS : {err}") from err

    if "error" in data:
        raise CcegApiError(f"Erreur ArcGIS : {data['error']}")

    return [f["attributes"] for f in data.get("features", [])]


async def fetch_zones_by_commune(
    session: aiohttp.ClientSession,
    codcomm: str,
) -> list[CollecteZone]:
    """
    Retourne toutes les zones de collecte d'une commune (par code commune).
    Exclut les zones "Apport volontaire".
    """
    attrs_list = await _query(
        session,
        {
            "where": f"Codcomm='{codcomm}' AND JourCol<>'Apport volontaire'",
            "orderByFields": "Nom ASC",
        },
    )
    if not attrs_list:
        raise CcegZoneNotFoundError(f"Aucune zone trouvée pour Codcomm='{codcomm}'")
    return [_attrs_to_zone(a) for a in attrs_list]


async def fetch_zone_by_gps(
    session: aiohttp.ClientSession,
    latitude: float,
    longitude: float,
) -> CollecteZone:
    """
    Retourne la zone de collecte correspondant aux coordonnées GPS.

    Utilise une requête spatiale intersects avec le polygone de la zone.
    Les coordonnées WGS84 sont envoyées telles quelles avec inSR=4326 :
    le service ArcGIS fait la reprojection vers le Lambert-93.
    """
    attrs_list = await _query(
        session,
        {
            "geometry": f"{longitude},{latitude}",
            "geometryType": "esriGeometryPoint",
            "spatialRel": "esriSpatialRelIntersects",
            "inSR": "4326",
            "where": "1=1",
        },
    )
    if not attrs_list:
        raise CcegZoneNotFoundError(
            f"Aucune zone trouvée aux coordonnées ({latitude}, {longitude}). "
            "Le nouveau plan de collecte CCEG ne couvre que certaines communes."
        )
    return _attrs_to_zone(attrs_list[0])


async def fetch_zone_by_fid(
    session: aiohttp.ClientSession,
    fid: int,
) -> CollecteZone:
    """Retourne une zone par son FID (après sélection manuelle)."""
    attrs_list = await _query(
        session,
        {"where": f"FID={fid}"},
    )
    if not attrs_list:
        raise CcegZoneNotFoundError(f"Zone FID={fid} introuvable")
    return _attrs_to_zone(attrs_list[0])


async def fetch_communes(
    session: aiohttp.ClientSession,
) -> list[dict]:
    """
    Retourne la liste des communes couvertes par le service CCEG.
    Chaque entrée : {"nom": str, "codcomm": str}.

    S'appuie sur le layer « Communes » (layer 0) du service, qui fournit
    le code INSEE (5 chiffres) et le nom complet de chaque commune.
    Le code commune (codcomm, 6 chiffres) utilisé par le layer des secteurs
    est le code INSEE avec le numéro communal complété à 4 chiffres :
    44027 (Casson) → 440027.
    """
    attrs_list = await _query(
        session,
        {
            "where": "1=1",
            "outFields": "insee,nom_compl,commune",
            "orderByFields": "nom_compl ASC",
        },
        url=_COMMUNES_URL,
    )

    communes: list[dict] = []
    seen: set[str] = set()
    for a in attrs_list:
        insee = _str_field(a.get("insee"))
        if len(insee) < 5 or insee in seen:
            continue
        seen.add(insee)
        nom = _str_field(a.get("nom_compl")) or _str_field(a.get("commune"))
        if not nom:
            continue
        communes.append({
            "nom": nom,
            "codcomm": f"{insee[:2]}{insee[2:].zfill(4)}",
        })

    return sorted(communes, key=lambda c: c["nom"])


# ──────────────────────────────────────────────────────────────────────────────
# Calcul des prochaines dates
# ──────────────────────────────────────────────────────────────────────────────
def is_even_week(d: date | None = None) -> bool:
    """Retourne True si la semaine ISO de `d` est paire."""
    return (d or date.today()).isocalendar()[1] % 2 == 0


def next_collection_dates(
    zone: CollecteZone,
    from_date: date | None = None,
) -> dict[str, date]:
    """
    Calcule les prochaines dates de collecte déchets ménagers (om) et
    déchets recyclables (jj), en tenant compte des reports liés aux jours fériés.

    Retourne {"om": date_effective, "jj": date_effective}.
    Clé absente si non déterminable.
    """
    if zone.is_apport_volontaire or zone.weekday is None:
        return {}

    today = from_date or date.today()
    results: dict[str, date] = {}

    for flux, semaine_type in [
        ("om", zone.om_semaine),
        ("jj", zone.jj_semaine),
    ]:
        if semaine_type is None:
            continue
        # On cherche sur 21 jours (14 + marge pour les reports en fin de semaine)
        for delta in range(21):
            nominal = today + timedelta(days=delta)
            if nominal.weekday() != zone.weekday:
                continue
            week_even = is_even_week(nominal)
            if semaine_type == "paire" and not week_even:
                continue
            if semaine_type == "impaire" and week_even:
                continue
            # Bonne semaine de parité → appliquer le report éventuel
            effective, shifted = effective_collection_date(nominal)
            # La date effective doit être >= today
            if effective >= today:
                results[flux] = effective
                break
            # Si le report a repoussé la date à demain alors qu'on était aujourd'hui,
            # on continue pour trouver la prochaine occurrence non passée

    return results
