"""Plages d'heures creuses du compteur, lues dans le contrat Enedis via MyElectricalData.

La nouvelle API Enedis de mesures (utilisée par Conso API) ne contient pas les
plages d'heures creuses : elles sont dans les données contractuelles
(« comptage » -> « relais » -> « plageHeuresCreuses »), que la passerelle
communautaire MyElectricalData expose après un consentement Enedis.

    POST https://www.v2.myelectricaldata.fr/api/accounts/token   (client_credentials)
    GET  https://www.v2.myelectricaldata.fr/api/enedis/contract/{prm}
         en-tête X-MED-Format: 2026
"""
from __future__ import annotations

import asyncio
import re
import unicodedata
from datetime import date
from typing import Any

import aiohttp

MED_URL = "https://www.v2.myelectricaldata.fr/api"
_RANGE = re.compile(r"(\d{1,2})\s*[hH:]\s*(\d{2})?\s*(?:-|à|a)\s*(\d{1,2})\s*[hH:]\s*(\d{2})?")


class MedError(Exception):
    """Erreur MyElectricalData."""


class MedAuthError(MedError):
    """Identifiants MyElectricalData refusés."""


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().lower()


def _strings(raw: Any) -> list[str]:
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, dict):
        return [s for v in raw.values() for s in _strings(v)]
    if isinstance(raw, (list, tuple)):
        return [s for v in raw for s in _strings(v)]
    return []


def _ranges_in(text: str) -> list[str]:
    out = []
    for h1, m1, h2, m2 in _RANGE.findall(text):
        item = f"{int(h1) % 24:02d}:{m1 or '00'}-{int(h2) % 24:02d}:{m2 or '00'}"
        if item not in out:
            out.append(item)
    return out


def winter(day: date) -> bool:
    """Saison Enedis : hiver du 1er novembre au 31 mars."""
    return day.month in (11, 12, 1, 2, 3)


def offpeak_from_value(raw: Any, today: date) -> str | None:
    """Valeur « plageHeuresCreuses » -> « 22:00-06:00; 12:30-14:30 ».

    Formats rencontrés : « HC (22H00-6H00) », « HC (00H50-06H50;14H20-16H20) »,
    listes, ou dictionnaires (y compris par saison hiver / été).
    """
    if not raw:
        return None
    if isinstance(raw, dict) and len(raw) > 1:
        want = ("hiver", "winter") if winter(today) else ("ete", "summer")
        for key, value in raw.items():
            if any(w in _norm(key) for w in want):
                found = offpeak_from_value(value, today)
                if found:
                    return found
    for text in _strings(raw):
        ranges = _ranges_in(text)
        if ranges:
            return "; ".join(ranges)
    return None


def _find_key(obj: Any, key: str) -> Any:
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        for value in obj.values():
            found = _find_key(value, key)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for value in obj:
            found = _find_key(value, key)
            if found is not None:
                return found
    return None


def offpeak_from_contract(payload: Any, today: date) -> tuple[str | None, Any]:
    """Contrat MyElectricalData -> (plages normalisées, valeur brute)."""
    if isinstance(payload, dict) and "data" in payload and len(payload) <= 3:
        payload = payload["data"]
    raw = _find_key(payload, "plageHeuresCreuses")
    if raw is None:
        raw = _find_key(payload, "offpeak_hours")  # ancien format v5
    return offpeak_from_value(raw, today), raw


class MedClient:
    def __init__(self, session: aiohttp.ClientSession, client_id: str, client_secret: str) -> None:
        self._session = session
        self._id = client_id.strip()
        self._secret = client_secret.strip()
        self._token: str | None = None

    async def _send(self, method: str, path: str, **kwargs: Any) -> Any:
        try:
            async with self._session.request(
                method, f"{MED_URL}{path}", timeout=aiohttp.ClientTimeout(total=30), **kwargs
            ) as resp:
                text = await resp.text()
                if resp.status in (401, 403):
                    raise MedAuthError(f"HTTP {resp.status}")
                if resp.status >= 400:
                    raise MedError(f"HTTP {resp.status} : {text[:150]}")
                try:
                    return await resp.json(content_type=None)
                except ValueError as err:
                    raise MedError("Réponse MyElectricalData illisible") from err
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            raise MedError(f"MyElectricalData injoignable : {err}") from err

    async def _get_token(self) -> str:
        data = await self._send(
            "post",
            "/accounts/token",
            data={"grant_type": "client_credentials", "client_id": self._id, "client_secret": self._secret},
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise MedAuthError("Pas de jeton renvoyé")
        self._token = str(token)
        return self._token

    async def contract(self, prm: str) -> Any:
        for attempt in range(2):
            token = self._token or await self._get_token()
            try:
                return await self._send(
                    "get",
                    f"/enedis/contract/{prm}",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                        "X-MED-Format": "2026",
                        "User-Agent": "home-assistant-energie-maison",
                    },
                )
            except MedAuthError:
                self._token = None  # jeton expiré : on en redemande un, une fois
                if attempt:
                    raise
        raise MedAuthError("Authentification impossible")
