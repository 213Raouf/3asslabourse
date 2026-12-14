"""Empêche Windows de mettre le PC en veille pendant que le bot surveille les flux.

Constat du 27/11/2026 (journal Système de Windows) : « The system is entering sleep » à 13 h 49, réveil à 19 h 13, et
« Modern Standby » de 23 h 44 à 7 h 13 la nuit précédente. Pendant la veille, le bot ne lit rien et les flux RSS ne gardent
que leurs 20 derniers communiqués : tout ce qui est publié entre-temps est perdu.

SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) bloque la mise en veille AUTOMATIQUE (inactivité) tant que le
processus tourne. Une veille DEMANDÉE (capot fermé, bouton d'alimentation, menu Démarrer) reste possible : régler
« Lorsque je ferme le capot : Ne rien faire » dans les options d'alimentation si le portable reste fermé.
"""

from __future__ import annotations

import logging
import sys

log = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001


def prevent_sleep() -> bool:
    """True si la mise en veille automatique est bloquée (Windows uniquement ; sans effet ailleurs)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        return bool(ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED))
    except Exception as exc:  # noqa: BLE001 — l'anti-veille est un confort, jamais une cause d'arrêt
        log.warning("anti-veille indisponible : %r", exc)
        return False


def allow_sleep() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS)
    except Exception:  # noqa: BLE001
        pass
