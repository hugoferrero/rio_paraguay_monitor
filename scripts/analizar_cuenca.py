#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Monitor Río Paraguay - Formosa
Script de análisis diario de la cuenca (de lo macro a lo micro).

Qué hace este script (ejecutado cada 3 horas por GitHub Actions):
1. Escala Micro (Formosa): Obtiene la altura oficial del puerto Formosa desde
   Prefectura Naval Argentina, actualiza el historial sin duplicar fechas y
   proyecta la tendencia para los próximos 7 días.
2. Escala Meso (Río arriba): Consulta las lluvias de los últimos 30 días y el
   pronóstico a 14 días en 4 puntos clave (Pantanal, Norte de Paraguay,
   Asunción y Formosa) usando Open-Meteo, más los puertos vecinos Pilcomayo y
   Bermejo.
3. Escala Macro (Océano): Consulta la temperatura superficial del Pacífico
   central en la NOAA para traducir si El Niño está calmado, débil, moderado
   o fuerte, y qué implica para las lluvias de los próximos meses.
4. Genera `data/dashboard_data.json` listo para graficar y redactado en
   lenguaje cotidiano (cero jerga técnica).

Diseño resiliente:
- Si alguna web oficial tarda en responder o cambia su HTML, usa el último
  dato válido guardado localmente para que el workflow de GitHub nunca falle.
- Escritura atómica en CSV y JSON para evitar archivos corruptos.
"""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib3.util.retry import Retry

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

try:
    from zoneinfo import ZoneInfo

    AR_TZ = ZoneInfo("America/Argentina/Buenos_Aires")
except Exception:
    # Respaldo fijo UTC-3 para Argentina (no aplica horario de verano)
    AR_TZ = timezone(timedelta(hours=-3))


# ==============================================================================
# CONFIGURACIÓN GENERAL Y UMBRALES OFICIALES (PUERTO FORMOSA)
# ==============================================================================

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CSV_PATH = DATA_DIR / "historico_formosa.csv"
JSON_PATH = DATA_DIR / "dashboard_data.json"

NIVEL_ATENCION_M = 7.00
NIVEL_ALERTA_M = 7.80
NIVEL_EVACUACION_M = 8.30

GOOGLE_FLOOD_HUB_URL = "https://sites.research.google/floods/"

INA_SERIES_URL = "https://alerta.ina.gob.ar/pub/datos/series"
INA_DATOS_URL = "https://alerta.ina.gob.ar/pub/datos/datos"
INA_VAR_ALTURA = 2
INA_RED_PREFECTURA = 10
INA_SITIOS = {
    "formosa": 57,
    "pilcomayo": 55,
    "bermejo": 58,
}

PNA_URLS = [
    "https://contenidosweb.prefecturanaval.gob.ar/alturas/",
    "https://contenidosweb.prefecturanaval.gob.ar/alturas/mapa.php",
    "https://www.prefecturanaval.gob.ar/alturas/",
]

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

ANA_URL = "https://telemetriaws1.ana.gov.br/ServiceANA.asmx/DadosHidrometeorologicos"
ANA_ESTACIONES = [
    ("ladario", "66825000", "Ladário", "Brasil · Pantanal"),
    ("porto_murtinho", "67100000", "Porto Murtinho", "Brasil"),
]

NOAA_WKSST_URL = "https://www.cpc.ncep.noaa.gov/data/indices/wksst9120.for"
NOAA_SSTOI_URL = "https://www.cpc.ncep.noaa.gov/data/indices/sstoi.indices"
NOAA_ONI_URL = "https://www.cpc.ncep.noaa.gov/data/indices/oni.ascii.txt"

HTTP_TIMEOUT = 15
GOB_TIMEOUT = (4, 8)
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Zonas alineadas con los 5 puntos del mapa del Río Paraguay (de norte a sur)
ZONAS_LLUVIA = [
    {
        "id": "pantanal",
        "nombre": "Ladário (Pantanal, BR)",
        "nombre_corto": "Ladário",
        "etiqueta_llegada": "Tarda ~1 a 2 meses en llegar",
        "etiqueta_corta": "~1–2 meses",
        "dias_llegada": 45,
        "lat": -19.00,
        "lon": -57.60,
        "peso": 0.20,
    },
    {
        "id": "norte_py",
        "nombre": "Porto Murtinho (BR)",
        "nombre_corto": "P. Murtinho",
        "etiqueta_llegada": "Tarda ~3 a 4 semanas en llegar",
        "etiqueta_corta": "~3–4 sem",
        "dias_llegada": 24,
        "lat": -21.70,
        "lon": -57.88,
        "peso": 0.30,
    },
    {
        "id": "asuncion",
        "nombre": "Puerto Pilcomayo",
        "nombre_corto": "P. Pilcomayo",
        "etiqueta_llegada": "Tarda pocos días en llegar",
        "etiqueta_corta": "Pocos días",
        "dias_llegada": 5,
        "lat": -25.37,
        "lon": -57.65,
        "peso": 0.30,
    },
    {
        "id": "formosa",
        "nombre": "Formosa (Ciudad)",
        "nombre_corto": "Formosa",
        "etiqueta_llegada": "Impacto directo hoy",
        "etiqueta_corta": "Hoy",
        "dias_llegada": 0,
        "lat": -26.18,
        "lon": -58.17,
        "peso": 0.20,
    },
    {
        "id": "bermejo",
        "nombre": "Puerto Bermejo",
        "nombre_corto": "P. Bermejo",
        "etiqueta_llegada": "Aguas abajo de Formosa",
        "etiqueta_corta": "Aguas abajo",
        "dias_llegada": -2,
        "lat": -26.92,
        "lon": -58.50,
        "peso": 0.0,
    },
]

CSV_FIELDNAMES = [
    "fecha",
    "altura_formosa_m",
    "variacion_formosa_cm",
    "altura_pilcomayo_m",
    "variacion_pilcomayo_cm",
    "altura_bermejo_m",
    "variacion_bermejo_cm",
    "lluvia_formosa_mm",
    "lluvia_asuncion_mm",
    "lluvia_norte_py_mm",
    "lluvia_pantanal_mm",
    "nino_valor_c",
    "estado_pna",
]

DIAS_SEMANA_CORTOS = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]
MESES_CORTOS = [
    "ene",
    "feb",
    "mar",
    "abr",
    "may",
    "jun",
    "jul",
    "ago",
    "sep",
    "oct",
    "nov",
    "dic",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("monitor_rio_paraguay")


# ==============================================================================
# UTILIDADES DE RED, TEXTO Y ARCHIVOS
# ==============================================================================


def crear_sesion_http() -> requests.Session:
    """Crea una sesión HTTP con reintentos automáticos ante fallos temporales."""
    sesion = requests.Session()
    reintentos = Retry(
        total=0,
        read=0,
        connect=0,
        allowed_methods=("GET",),
    )
    adaptador = HTTPAdapter(max_retries=reintentos)
    sesion.mount("https://", adaptador)
    sesion.mount("http://", adaptador)
    sesion.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept-Language": "es-AR,es;q=0.9,en;q=0.7",
        }
    )
    return sesion


def normalizar_texto(texto: str) -> str:
    """Quita tildes, colapsa espacios y pasa a mayúsculas para comparar fácil."""
    sin_tildes = (
        unicodedata.normalize("NFKD", texto or "")
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return re.sub(r"\s+", " ", sin_tildes).strip().upper()


def parsear_numero(valor: Any) -> Optional[float]:
    """Convierte textos numéricos con coma o punto decimal a float seguro."""
    if valor is None:
        return None
    if isinstance(valor, (int, float)):
        fval = float(valor)
        return fval if math.isfinite(fval) else None
    texto = str(valor).strip()
    if not texto or texto in {"-", "--", "S/D", "SD", "N/D", "s/d"}:
        return None
    coincidencia = re.search(r"[-+]?\d+(?:[.,]\d+)?", texto.replace(" ", ""))
    if not coincidencia:
        return None
    num_str = coincidencia.group(0)
    # Si trae coma y punto, asumimos formato local "1.234,56"
    if "," in num_str and "." in num_str:
        num_str = num_str.replace(".", "").replace(",", ".")
    elif "," in num_str:
        num_str = num_str.replace(",", ".")
    try:
        resultado = float(num_str)
        return resultado if math.isfinite(resultado) else None
    except ValueError:
        return None


def formatear_m_es(valor: Optional[float]) -> str:
    """Formatea metros en estilo argentino (ej: 5,42 m)."""
    if valor is None:
        return "—"
    return f"{valor:.2f}".replace(".", ",") + " m"


def formatear_fecha_corta(fecha_iso: str) -> str:
    """Convierte 'YYYY-MM-DD' en etiqueta corta tipo 'Lun 28'."""
    try:
        dt = date.fromisoformat(fecha_iso)
        return f"{DIAS_SEMANA_CORTOS[dt.weekday()]} {dt.day}"
    except ValueError:
        return fecha_iso


def formatear_fecha_larga(fecha_iso: str) -> str:
    """Convierte 'YYYY-MM-DD' en '28 dic'."""
    try:
        dt = date.fromisoformat(fecha_iso)
        return f"{dt.day} {MESES_CORTOS[dt.month - 1]}"
    except ValueError:
        return fecha_iso


def escribir_texto_atomico(ruta: Path, contenido: str) -> None:
    """Escribe primero a un archivo temporal y luego reemplaza el destino."""
    ruta.parent.mkdir(parents=True, exist_ok=True)
    tmp = ruta.with_suffix(ruta.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        f.write(contenido)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, ruta)


def redondear_seguro(valor: Optional[float], decimales: int = 2) -> Optional[float]:
    if valor is None or not math.isfinite(valor):
        return None
    return round(float(valor), decimales)


# ==============================================================================
# HISTORIAL LOCAL CSV (SIN DUPLICAR FECHAS)
# ==============================================================================


def cargar_historico_csv() -> List[Dict[str, str]]:
    """Lee el CSV histórico si existe; devuelve una lista ordenada por fecha."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not CSV_PATH.exists():
        logger.info("No existe %s aún. Se creará uno nuevo.", CSV_PATH.name)
        return []

    filas: List[Dict[str, str]] = []
    try:
        with CSV_PATH.open("r", encoding="utf-8", newline="") as f:
            lector = csv.DictReader(f)
            for fila in lector:
                fecha = (fila.get("fecha") or "").strip()
                if fecha:
                    filas.append(fila)
    except Exception as exc:
        logger.warning("No se pudo leer el CSV histórico (%s). Se continúa.", exc)
        return []

    filas.sort(key=lambda r: r.get("fecha", ""))
    return filas


def guardar_historico_csv(filas: List[Dict[str, str]]) -> None:
    """Guarda el CSV histórico deduplicando por fecha y ordenando cronológicamente."""
    por_fecha: Dict[str, Dict[str, str]] = {}
    for fila in filas:
        fecha = (fila.get("fecha") or "").strip()
        if not fecha:
            continue
        limpia = {campo: str(fila.get(campo, "") or "") for campo in CSV_FIELDNAMES}
        por_fecha[fecha] = limpia

    ordenadas = [por_fecha[k] for k in sorted(por_fecha.keys())]

    from io import StringIO

    buffer = StringIO()
    escritor = csv.DictWriter(buffer, fieldnames=CSV_FIELDNAMES)
    escritor.writeheader()
    escritor.writerows(ordenadas)
    escribir_texto_atomico(CSV_PATH, buffer.getvalue())
    logger.info("Historial CSV guardado (%d días registrados).", len(ordenadas))


def ultimo_valor_csv(
    filas: List[Dict[str, str]], columna: str
) -> Optional[float]:
    """Busca el valor numérico más reciente disponible para una columna."""
    for fila in reversed(filas):
        val = parsear_numero(fila.get(columna))
        if val is not None:
            return val
    return None


def valor_dia_anterior_csv(
    filas: List[Dict[str, str]], columna: str, fecha_hoy: str
) -> Optional[float]:
    """Devuelve el último valor registrado antes de `fecha_hoy`."""
    for fila in reversed(filas):
        f = (fila.get("fecha") or "").strip()
        if f and f < fecha_hoy:
            val = parsear_numero(fila.get(columna))
            if val is not None:
                return val
    return None


# ==============================================================================
# 1. EXTRACCIÓN DE ALTURAS - PREFECTURA NAVAL ARGENTINA
# ==============================================================================


def _extraer_variacion_fila(celdas: List[str], texto_fila: str) -> Optional[float]:
    """
    Intenta leer la variación diaria en centímetros desde una fila de Prefectura.
    Prefectura suele mostrar la variación en metros (+0,04) o un estado textual
    como 'S' (sube), 'B' (baja) o 'E' (estacionado).
    """
    for celda in celdas:
        limpia = normalizar_texto(celda)
        # Busca valores firmados tipo +0.05 o -0.12
        if re.fullmatch(r"[-+]\s*\d+[.,]\d+", celda.strip()):
            val = parsear_numero(celda)
            if val is not None and abs(val) < 5.0:
                return round(val * 100.0, 1)
    # Si la fila tiene columnas con signo explícito junto a la altura
    coincidencia = re.search(r"([+-]\s*\d+[.,]\d{1,2})\b", texto_fila)
    if coincidencia:
        val = parsear_numero(coincidencia.group(1))
        if val is not None and abs(val) < 5.0:
            return round(val * 100.0, 1)
    return None


def _mapear_columnas_pna(tabla: Any) -> Dict[str, int]:
    """Detecta índices de columnas por encabezado cuando Prefectura usa <th>/título."""
    mapa: Dict[str, int] = {}
    for tr in tabla.find_all("tr")[:3]:
        celdas = [normalizar_texto(c.get_text(" ", strip=True)) for c in tr.find_all(["th", "td"])]
        if len(celdas) < 3:
            continue
        if not any(k in " ".join(celdas) for k in ("PUERTO", "LOCALIDAD", "ESTACION")):
            continue
        for idx, txt in enumerate(celdas):
            if "PUERTO" in txt or "LOCALIDAD" in txt or "ESTACION" in txt:
                mapa.setdefault("puerto", idx)
            elif "RIO" in txt:
                mapa.setdefault("rio", idx)
            elif "VARIAC" in txt or "DIF" in txt:
                mapa.setdefault("variacion", idx)
            elif "ANTERIOR" in txt or "ANT." in txt or "REG. ANT" in txt:
                mapa.setdefault("anterior", idx)
            elif "ESTADO" in txt or "TENDENCIA" in txt:
                mapa.setdefault("estado", idx)
            elif "ALERTA" in txt or "EVAC" in txt or "FECHA" in txt or "HORA" in txt:
                continue
            elif "ALTURA" in txt or "ULTIMO" in txt or "REGISTRO" in txt or "ACTUAL" in txt:
                mapa.setdefault("altura", idx)
        if mapa:
            break
    return mapa


def _parsear_tabla_pna(html: str) -> Dict[str, Dict[str, Any]]:
    """
    Extrae Formosa, Pilcomayo y Bermejo desde las tablas HTML de
    https://contenidosweb.prefecturanaval.gob.ar/alturas/.
    Primero intenta mapear columnas por encabezado; si no hay encabezados claros,
    aplica detección flexible fila por fila.
    """
    soup = BeautifulSoup(html, "html.parser")
    puertos_encontrados: Dict[str, Dict[str, Any]] = {}

    objetivos = {
        "formosa": {"patron": r"\bFORMOSA\b", "rio": "PARAGUAY"},
        "pilcomayo": {"patron": r"\bPILCOMAYO\b", "rio": "PARAGUAY"},
        "bermejo": {"patron": r"\bBERMEJO\b", "rio": "PARAGUAY"},
    }

    tablas = soup.find_all("table")
    logger.info("Prefectura HTML: %d tabla(s) encontrada(s).", len(tablas))
    if not tablas:
        titulo = soup.title.get_text(" ", strip=True) if soup.title else "sin título"
        muestra = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))[:180]
        logger.warning(
            "Prefectura HTML sin tablas (título: %s | muestra: %s)",
            titulo,
            muestra,
        )

    for tabla in tablas:
        cols = _mapear_columnas_pna(tabla)
        for tr in tabla.find_all("tr"):
            celdas = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if len(celdas) < 3:
                continue

            celdas_norm = [normalizar_texto(c) for c in celdas]
            idx_puerto = cols.get("puerto", -1)
            if 0 <= idx_puerto < len(celdas_norm):
                texto_puerto = celdas_norm[idx_puerto]
            else:
                texto_puerto = " | ".join(celdas_norm[:2])
            texto_fila_norm = " | ".join(celdas_norm)

            # Ignorar fila de encabezados
            if any(h in texto_puerto for h in ("PUERTO /", "LOCALIDAD", "ESTACION")) and "FORMOSA" not in texto_puerto:
                continue

            for clave, regla in objetivos.items():
                if clave in puertos_encontrados:
                    continue
                if not re.search(regla["patron"], texto_puerto):
                    continue

                # Verificar río si la columna existe o si menciona otro río grande
                idx_rio = cols.get("rio", -1)
                texto_rio = celdas_norm[idx_rio] if 0 <= idx_rio < len(celdas_norm) else texto_fila_norm
                if any(r in texto_rio for r in ("PARANA", "URUGUAY", "PLATA", "IGUAZU")):
                    if regla["rio"] not in texto_rio and clave != "formosa":
                        continue

                # 1) Obtener altura actual (priorizando columna mapeada por encabezado)
                altura_m: Optional[float] = None
                idx_altura = -1
                if "altura" in cols and cols["altura"] < len(celdas):
                    val = parsear_numero(celdas[cols["altura"]])
                    if val is not None and -2.0 <= val <= 16.0:
                        altura_m = round(val, 2)
                        idx_altura = cols["altura"]

                if altura_m is None:
                    for idx, celda in enumerate(celdas):
                        if idx == idx_puerto or idx == idx_rio:
                            continue
                        c_txt = celda.strip()
                        if not c_txt:
                            continue
                        if "/" in c_txt or ":" in c_txt or (c_txt.count("-") >= 2 and len(c_txt) >= 8):
                            continue
                        c_norm = normalizar_texto(c_txt)
                        if c_norm in {"CRECE", "BAJA", "ESTAC", "ESTACIONADO", "PARAGUAY", "S/D", "SD"}:
                            continue
                        val = parsear_numero(c_txt)
                        if val is not None and -2.0 <= val <= 16.0:
                            altura_m = round(val, 2)
                            idx_altura = idx
                            break

                if altura_m is None:
                    continue

                # 2) Obtener variación diaria (cm) desde columna Variación, Anterior o texto firmado
                variacion_cm: Optional[float] = None
                if "variacion" in cols and cols["variacion"] < len(celdas):
                    v_raw = parsear_numero(celdas[cols["variacion"]])
                    if v_raw is not None and abs(v_raw) < 5.0:
                        variacion_cm = round(v_raw * 100.0, 1)
                if variacion_cm is None and "anterior" in cols and cols["anterior"] < len(celdas):
                    alt_ant = parsear_numero(celdas[cols["anterior"]])
                    if alt_ant is not None and -2.0 <= alt_ant <= 16.0:
                        variacion_cm = round((altura_m - alt_ant) * 100.0, 1)
                if variacion_cm is None and idx_altura + 1 < len(celdas):
                    variacion_cm = _extraer_variacion_fila(
                        celdas[idx_altura + 1 :], " ".join(celdas[idx_altura + 1 :])
                    )

                # 3) Detectar dirección textual (Crece / Baja / Estacionado)
                direccion_txt = ""
                idx_est = cols.get("estado", -1)
                txt_est = celdas_norm[idx_est] if 0 <= idx_est < len(celdas_norm) else texto_fila_norm
                if re.search(r"\b(CRECE|SUBE)\b", txt_est):
                    direccion_txt = "sube"
                elif re.search(r"\bBAJA\b", txt_est):
                    direccion_txt = "baja"
                elif re.search(r"\b(ESTAC|ESTACIONADO|ESTAC\.)\b", txt_est):
                    direccion_txt = "estacionado"

                puertos_encontrados[clave] = {
                    "altura_m": altura_m,
                    "variacion_cm": variacion_cm,
                    "tendencia_txt": direccion_txt,
                    "fila_cruda": " | ".join(celdas[:7]),
                    "fuente": "Prefectura",
                }
                logger.info(
                    "Prefectura OK %s: %.2f m (fila: %s)",
                    clave,
                    altura_m,
                    " | ".join(celdas[:6]),
                )

    return puertos_encontrados


def _parsear_serie_ina(payload: Any) -> Dict[str, float]:
    """
    Convierte la respuesta JSON de la API abierta del INA (SIyAH) en un
    diccionario {YYYY-MM-DD: altura_m}, conservando la última lectura del día.
    """
    if isinstance(payload, list):
        registros = payload
    elif isinstance(payload, dict):
        registros = (
            payload.get("data")
            or payload.get("datos")
            or payload.get("observaciones")
            or payload.get("results")
            or payload.get("registros")
            or payload.get("rows")
            or payload.get("values")
            or []
        )
    else:
        return {}

    if not isinstance(registros, list):
        return {}

    por_fecha: Dict[str, Tuple[str, float]] = {}
    for item in registros:
        if not isinstance(item, dict):
            continue
        ts_raw = (
            item.get("timestart")
            or item.get("time")
            or item.get("fecha")
            or item.get("timeend")
            or item.get("date")
            or ""
        )
        val_raw = (
            item.get("valor")
            if item.get("valor") is not None
            else item.get("value")
            if item.get("value") is not None
            else item.get("dato")
        )
        val = parsear_numero(val_raw)
        if val is None or not (-2.0 <= val <= 16.0):
            continue

        ts_str = str(ts_raw).strip()
        coinc = re.search(r"(\d{4}-\d{2}-\d{2})", ts_str)
        if not coinc:
            continue
        fecha_iso = coinc.group(1)

        previo = por_fecha.get(fecha_iso)
        if previo is None or ts_str >= previo[0]:
            por_fecha[fecha_iso] = (ts_str, round(val, 2))

    return {k: v[1] for k, v in sorted(por_fecha.items())}


def _extraer_series_id_ina(payload: Any) -> List[int]:
    """
    Extrae y ordena los `seriesId` de altura hidrométrica (varId=2) desde
    `/pub/datos/series`, priorizando la red de escalas de Prefectura (redId=10).
    """
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = (
            payload.get("data")
            or payload.get("series")
            or payload.get("results")
            or payload.get("rows")
            or []
        )
    else:
        return []

    if not isinstance(items, list):
        return []

    candidatos: List[Tuple[int, int]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sid_raw = (
            item.get("seriesId")
            or item.get("series_id")
            or item.get("id")
        )
        sid = parsear_numero(sid_raw)
        if sid is None or sid <= 0:
            continue

        var_id_raw = item.get("varId") if item.get("varId") is not None else item.get("var_id")
        var_id = parsear_numero(var_id_raw)
        var_txt = normalizar_texto(
            str(item.get("var_name") or item.get("variable") or item.get("nombre") or item.get("descripcion") or "")
        )
        if var_id is not None and int(var_id) != INA_VAR_ALTURA:
            continue
        if var_id is None and var_txt and "ALTURA" not in var_txt and "NIVEL" not in var_txt:
            continue

        red_id_raw = item.get("redId") if item.get("redId") is not None else item.get("red_id")
        red_id = parsear_numero(red_id_raw)
        meta_txt = normalizar_texto(
            str(
                item.get("red_name")
                or item.get("tabla")
                or item.get("fuente")
                or item.get("procedimiento")
                or item.get("proc_name")
                or ""
            )
        )
        prioridad = 0
        if red_id is not None and int(red_id) == INA_RED_PREFECTURA:
            prioridad = 3
        elif "PREFE" in meta_txt or "ALTURAS_PREFE" in meta_txt:
            prioridad = 2
        elif "SIMUL" in meta_txt or "PRONO" in meta_txt:
            prioridad = -1
        else:
            prioridad = 1

        candidatos.append((prioridad, int(sid)))

    candidatos.sort(key=lambda x: (-x[0], x[1]))
    vistos: List[int] = []
    for _, sid in candidatos:
        if sid not in vistos:
            vistos.append(sid)
    return vistos


def _resumen_json_ina(payload: Any) -> str:
    """Resumen breve y seguro de una respuesta JSON del INA para diagnóstico."""
    try:
        if isinstance(payload, dict):
            resumen = {
                "keys": list(payload.keys())[:8],
                "status": payload.get("status"),
                "title": payload.get("title"),
                "mensaje": payload.get("mensaje") or payload.get("message"),
            }
            if isinstance(payload.get("data"), list):
                resumen["data_len"] = len(payload["data"])
            return json.dumps(resumen, ensure_ascii=False)[:220]
        return repr(payload)[:220]
    except Exception:
        return "sin detalle"


def _descubrir_series_ina(sesion: requests.Session, clave: str, site_code: int) -> List[int]:
    """Consulta `/pub/datos/series` para obtener los `seriesId` vigentes del puerto."""
    params = {"siteCode": site_code, "format": "json"}
    try:
        resp = sesion.get(INA_SERIES_URL, params=params, timeout=GOB_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json()
        sids = _extraer_series_id_ina(payload)
        if sids:
            logger.info("INA series de altura para %s (siteCode=%s): %s", clave, site_code, sids[:5])
        else:
            logger.warning(
                "INA /series sin seriesId de altura para %s (siteCode=%s) | %s",
                clave,
                site_code,
                _resumen_json_ina(payload),
            )
        return sids
    except (requests.exceptions.Timeout, requests.exceptions.ConnectionError):
        raise
    except Exception as exc:
        logger.warning("No se pudo listar series INA para %s (%s).", clave, exc)
        return []


def obtener_series_ina(
    sesion: requests.Session,
    fecha_hoy: str,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, float]]]:
    """
    Consulta la API pública del Instituto Nacional del Agua (INA - SIyAH),
    que sincroniza las escalas oficiales de Prefectura Naval Argentina.
    Descubre automáticamente el `seriesId` de cada puerto y devuelve el último
    dato más el historial reciente (últimos 20 días).
    """
    hoy_dt = date.fromisoformat(fecha_hoy)
    inicio_iso = (hoy_dt - timedelta(days=20)).isoformat()
    fin_iso = (hoy_dt + timedelta(days=1)).isoformat()

    encontrados: Dict[str, Dict[str, Any]] = {}
    historial_por_fecha: Dict[str, Dict[str, float]] = {}

    for clave, site_code in INA_SITIOS.items():
        try:
            logger.info("Consultando API oficial INA (%s, siteCode=%s)...", clave, site_code)
            series_ids = _descubrir_series_ina(sesion, clave, site_code)

            consultas: List[Tuple[str, Dict[str, Any]]] = [
                (
                    f"seriesId={sid}",
                    {
                        "seriesId": sid,
                        "timeStart": inicio_iso,
                        "timeEnd": fin_iso,
                        "format": "json",
                    },
                )
                for sid in series_ids[:4]
            ]
            # Respaldos directos por si /series no devuelve coincidencias
            consultas.append(
                (
                    f"siteCode={site_code}&redId={INA_RED_PREFECTURA}",
                    {
                        "siteCode": site_code,
                        "varId": INA_VAR_ALTURA,
                        "redId": INA_RED_PREFECTURA,
                        "timeStart": inicio_iso,
                        "timeEnd": fin_iso,
                        "format": "json",
                    },
                )
            )
            consultas.append(
                (
                    f"siteCode={site_code}&varId={INA_VAR_ALTURA}",
                    {
                        "siteCode": site_code,
                        "varId": INA_VAR_ALTURA,
                        "timeStart": inicio_iso,
                        "timeEnd": fin_iso,
                        "format": "json",
                    },
                )
            )

            serie: Dict[str, float] = {}
            ultimo_resumen = ""
            etiqueta_ok = ""
            for etiqueta_q, params in consultas:
                resp = sesion.get(INA_DATOS_URL, params=params, timeout=GOB_TIMEOUT)
                resp.raise_for_status()
                payload = resp.json()
                serie = _parsear_serie_ina(payload)
                if serie:
                    etiqueta_ok = etiqueta_q
                    break
                ultimo_resumen = f"{etiqueta_q} -> {_resumen_json_ina(payload)}"

            if not serie:
                logger.warning(
                    "INA respondió vacío para %s (siteCode=%s) | último intento: %s",
                    clave,
                    site_code,
                    ultimo_resumen,
                )
                continue

            fechas_ord = sorted(serie.keys())
            ultima_fecha = fechas_ord[-1]
            altura_m = serie[ultima_fecha]
            variacion_cm: Optional[float] = None
            if len(fechas_ord) >= 2:
                prev_fecha = fechas_ord[-2]
                variacion_cm = round((altura_m - serie[prev_fecha]) * 100.0, 1)

            tendencia_txt = ""
            if variacion_cm is not None:
                if variacion_cm >= 2.0:
                    tendencia_txt = "sube"
                elif variacion_cm <= -2.0:
                    tendencia_txt = "baja"
                else:
                    tendencia_txt = "estacionado"

            encontrados[clave] = {
                "altura_m": altura_m,
                "variacion_cm": variacion_cm,
                "tendencia_txt": tendencia_txt,
                "fecha_lectura": ultima_fecha,
                "fuente": "INA",
            }
            for f_iso, alt in serie.items():
                historial_por_fecha.setdefault(f_iso, {})[clave] = alt
            logger.info(
                "INA OK %s (%s): %.2f m (%s, %d días).",
                clave,
                etiqueta_ok,
                altura_m,
                ultima_fecha,
                len(serie),
            )
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            logger.warning("INA no responde (%s). Se omite el resto de INA para no demorar.", exc)
            break
        except Exception as exc:
            logger.warning("No se pudo obtener %s desde INA (%s).", clave, exc)

    return encontrados, historial_por_fecha

def obtener_alturas_pna(
    sesion: requests.Session,
    historico: List[Dict[str, str]],
    fecha_hoy: str,
) -> Tuple[Dict[str, Dict[str, Any]], str, Dict[str, Dict[str, float]]]:
    """
    Obtiene las alturas oficiales combinando:
    1) API abierta del INA (SIyAH), que replica escalas de Prefectura con
       historial reciente y responde rápido desde la nube.
    2) Scraping directo de https://contenidosweb.prefecturanaval.gob.ar/alturas/
       (y respaldos de Prefectura Naval Argentina) si falta algún puerto.
    3) Último registro válido guardado en el CSV local.
    """
    estado_fuente = "en_vivo"

    # Paso 1: API oficial del INA (SIyAH) con autodescubrimiento de seriesId
    encontrados, historial_ina = obtener_series_ina(sesion, fecha_hoy)

    # Paso 2: Si falta algún puerto, probar scraping directo de Prefectura Naval
    puertos_faltantes = [p for p in ("formosa", "pilcomayo", "bermejo") if p not in encontrados]
    if puertos_faltantes:
        pna_headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "es-AR,es;q=0.9,en;q=0.7",
            "Referer": "https://contenidosweb.prefecturanaval.gob.ar/alturas/",
            "Upgrade-Insecure-Requests": "1",
            "Cache-Control": "no-cache",
        }
        hosts_caidos = set()
        for url in PNA_URLS:
            host = url.split("/")[2] if "//" in url else url
            if host in hosts_caidos:
                continue
            try:
                logger.info("Consultando Prefectura Naval (scraping): %s", url)
                resp = sesion.get(url, headers=pna_headers, timeout=GOB_TIMEOUT)
                logger.info(
                    "Prefectura respondió HTTP %s (%d bytes) desde %s",
                    resp.status_code,
                    len(resp.text),
                    url,
                )
                resp.raise_for_status()
                resp.encoding = resp.apparent_encoding or "utf-8"
                parcial = _parsear_tabla_pna(resp.text)
                if parcial:
                    logger.info("Prefectura HTML OK (%s): %s", url, list(parcial.keys()))
                else:
                    logger.warning(
                        "Prefectura HTML sin coincidencias (%s, %d bytes).",
                        url,
                        len(resp.text),
                    )
                for k, v in parcial.items():
                    encontrados.setdefault(k, v)
                if all(p in encontrados for p in ("formosa", "pilcomayo", "bermejo")):
                    break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
                logger.warning("Host %s no responde (%s). Se omite.", host, exc)
                hosts_caidos.add(host)
            except Exception as exc:
                logger.warning("No se pudo obtener %s (%s).", url, exc)

    if not encontrados:
        estado_fuente = "ultimo_registro_guardado"
        logger.warning(
            "Ninguna fuente respondió con datos legibles de alturas. Se usa el último registro guardado."
        )
    elif "formosa" not in encontrados:
        estado_fuente = "parcial_con_respaldo"
        logger.warning(
            "No se encontró FORMOSA en las fuentes consultadas. Se respalda con CSV."
        )

    # Completar cada puerto (Formosa, Pilcomayo, Bermejo) y calcular variación diaria
    resultado: Dict[str, Dict[str, Any]] = {}
    config_puertos = [
        ("formosa", "Formosa", "altura_formosa_m", "variacion_formosa_cm"),
        ("pilcomayo", "Puerto Pilcomayo", "altura_pilcomayo_m", "variacion_pilcomayo_cm"),
        ("bermejo", "Puerto Bermejo", "altura_bermejo_m", "variacion_bermejo_cm"),
    ]

    for clave, nombre_visible, col_alt, col_var in config_puertos:
        dato = encontrados.get(clave)
        altura_m = dato["altura_m"] if dato else ultimo_valor_csv(historico, col_alt)
        variacion_cm = dato["variacion_cm"] if dato else None
        tendencia_txt = dato["tendencia_txt"] if dato else ""
        en_vivo = dato is not None

        # Si Prefectura no dio variación en cm, la calculamos contra el día anterior en CSV
        if variacion_cm is None and altura_m is not None:
            alt_ayer = valor_dia_anterior_csv(historico, col_alt, fecha_hoy)
            if alt_ayer is not None:
                variacion_cm = round((altura_m - alt_ayer) * 100.0, 1)
            else:
                # Como último recurso conservador, usar la última variación conocida si no es en vivo
                if not en_vivo:
                    variacion_cm = ultimo_valor_csv(historico, col_var)

        # Inferir tendencia verbal coherente
        if variacion_cm is not None:
            if variacion_cm >= 2.0:
                tendencia = "sube"
            elif variacion_cm <= -2.0:
                tendencia = "baja"
            else:
                tendencia = "estacionado"
        elif tendencia_txt:
            tendencia = tendencia_txt
        else:
            tendencia = "estacionado"

        resultado[clave] = {
            "nombre": nombre_visible,
            "altura_m": redondear_seguro(altura_m, 2),
            "altura_texto": formatear_m_es(altura_m),
            "variacion_cm": redondear_seguro(variacion_cm, 1),
            "tendencia": tendencia,
            "en_vivo": en_vivo,
        }

    return resultado, estado_fuente, historial_ina


# ==============================================================================
# 1B. ESTACIONES AGUAS ARRIBA EN BRASIL - ANA (Ladário y Porto Murtinho)
# ==============================================================================


def _nombre_tag_local(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def parsear_xml_ana(xml_text: str, fecha_hoy: str) -> Optional[Dict[str, Any]]:
    """
    Parsea la respuesta XML de ANA Brasil (ServiceANA.asmx/DadosHidrometeorologicos).
    Nivel viene expresado en centímetros y se convierte a metros.
    """
    if not xml_text or not xml_text.strip():
        return None
    root = ET.fromstring(xml_text)

    # Guardamos la última lectura válida por cada día
    por_dia: Dict[str, Tuple[str, float]] = {}
    for elem in root.iter():
        tag_local = _nombre_tag_local(elem.tag)
        if tag_local not in ("DadosHidrometereologicos", "DadosHidrometeorologicos"):
            continue

        data_hora_txt = ""
        nivel_txt = ""
        for child in elem:
            ctag = _nombre_tag_local(child.tag)
            if ctag == "DataHora" and child.text:
                data_hora_txt = child.text.strip()
            elif ctag == "Nivel" and child.text:
                nivel_txt = child.text.strip()

        if not data_hora_txt or not nivel_txt:
            continue

        nivel_cm = parsear_numero(nivel_txt)
        if nivel_cm is None or nivel_cm <= 0 or nivel_cm > 3000:
            continue

        # Formato típico: "2026-12-29 22:00:00"
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})", data_hora_txt)
        if not m:
            continue
        f_iso, hhmm = m.group(1), m.group(2)
        altura_m = round(nivel_cm / 100.0, 2)

        prev = por_dia.get(f_iso)
        if prev is None or hhmm >= prev[0]:
            por_dia[f_iso] = (hhmm, altura_m)

    if not por_dia:
        return None

    fechas_ord = sorted(por_dia.keys())
    ultimos = fechas_ord[-14:]
    serie_diaria: List[Dict[str, Any]] = []
    for f_iso in ultimos:
        _, alt = por_dia[f_iso]
        serie_diaria.append(
            {
                "fecha": f_iso,
                "etiqueta_dia": "Hoy" if f_iso == fecha_hoy else formatear_fecha_corta(f_iso),
                "etiqueta_fecha": formatear_fecha_larga(f_iso),
                "altura_m": alt,
            }
        )

    ultima_fecha = ultimos[-1]
    ultima_hora, ultima_alt = por_dia[ultima_fecha]

    variacion_cm: Optional[float] = None
    if len(ultimos) >= 2:
        prev_alt = por_dia[ultimos[-2]][1]
        variacion_cm = round((ultima_alt - prev_alt) * 100.0, 1)

    if variacion_cm is not None and variacion_cm >= 2.0:
        tendencia = "sube"
    elif variacion_cm is not None and variacion_cm <= -2.0:
        tendencia = "baja"
    else:
        tendencia = "estacionado"

    return {
        "altura_m": ultima_alt,
        "altura_texto": formatear_m_es(ultima_alt),
        "variacion_cm": variacion_cm,
        "tendencia": tendencia,
        "dateIso": ultima_fecha,
        "timeText": ultima_hora,
        "en_vivo": True,
        "fuente": "ANA Brasil",
        "serie_diaria": serie_diaria,
    }


def _cargar_puertos_brasil_previos() -> Dict[str, Dict[str, Any]]:
    if not JSON_PATH.exists():
        return {}
    try:
        prev = json.loads(JSON_PATH.read_text(encoding="utf-8"))
        return dict((prev.get("escala_meso_cuenca") or {}).get("puertos_brasil") or {})
    except Exception:
        return {}


def obtener_puertos_brasil(
    sesion: requests.Session, fecha_hoy: str
) -> Tuple[Dict[str, Dict[str, Any]], bool]:
    """
    Descarga los últimos 14 días de Ladário y Porto Murtinho desde la API
    oficial de la Agência Nacional de Águas (ANA, Brasil).
    """
    hoy_dt = date.fromisoformat(fecha_hoy)
    inicio_dt = hoy_dt - timedelta(days=14)
    data_ini = inicio_dt.strftime("%d/%m/%Y")
    data_fim = hoy_dt.strftime("%d/%m/%Y")

    previos = _cargar_puertos_brasil_previos()
    resultado: Dict[str, Dict[str, Any]] = {}
    al_menos_uno_ok = False

    for clave, codigo, nombre, pais in ANA_ESTACIONES:
        try:
            logger.info("Consultando estación ANA Brasil %s (%s)...", nombre, codigo)
            resp = sesion.get(
                ANA_URL,
                params={
                    "codEstacao": codigo,
                    "dataInicio": data_ini,
                    "dataFim": data_fim,
                },
                timeout=HTTP_TIMEOUT,
            )
            resp.raise_for_status()
            parsed = parsear_xml_ana(resp.text, fecha_hoy)
            if parsed:
                parsed["nombre"] = nombre
                parsed["pais"] = pais
                parsed["codigo_ana"] = codigo
                resultado[clave] = parsed
                al_menos_uno_ok = True
                logger.info(
                    "ANA %s OK: %s (%s %s, %d días)",
                    nombre,
                    parsed["altura_texto"],
                    parsed["dateIso"],
                    parsed["timeText"],
                    len(parsed["serie_diaria"]),
                )
                continue
        except Exception as exc:
            logger.warning("No se pudo obtener %s desde ANA Brasil: %s", nombre, exc)

        if clave in previos and previos[clave].get("altura_m") is not None:
            fallback = dict(previos[clave])
            fallback["en_vivo"] = False
            resultado[clave] = fallback
        else:
            resultado[clave] = {
                "nombre": nombre,
                "pais": pais,
                "codigo_ana": codigo,
                "altura_m": None,
                "altura_texto": "—",
                "variacion_cm": None,
                "tendencia": "estacionado",
                "dateIso": "",
                "timeText": "",
                "en_vivo": False,
                "fuente": "ANA Brasil",
                "serie_diaria": [],
            }

    return resultado, al_menos_uno_ok


# ==============================================================================
# 2. EXTRACCIÓN DE LLUVIAS - OPEN-METEO (5 PUNTOS DE LA CUENCA)
# ==============================================================================


def obtener_lluvias_cuenca(sesion: requests.Session) -> Tuple[List[Dict[str, Any]], bool]:
    """
    Consulta Open-Meteo (past_days=30, forecast_days=14) para los 5 puntos
    del mapa del Río Paraguay ordenados de norte a sur.
    """
    hoy_iso = datetime.now(AR_TZ).date().isoformat()
    resultados: List[Dict[str, Any]] = []
    al_menos_una_ok = False

    for zona in ZONAS_LLUVIA:
        params = {
            "latitude": zona["lat"],
            "longitude": zona["lon"],
            "daily": "precipitation_sum",
            "past_days": 30,
            "forecast_days": 14,
            "timezone": "America/Argentina/Buenos_Aires",
        }
        try:
            logger.info("Consultando lluvias Open-Meteo para %s...", zona["nombre"])
            resp = sesion.get(OPEN_METEO_URL, params=params, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            payload = resp.json()
            diario = payload.get("daily") or {}
            fechas: List[str] = diario.get("time") or []
            valores_raw: List[Any] = diario.get("precipitation_sum") or []

            pasada_30d = 0.0
            pasada_7d = 0.0
            pronostico_7d = 0.0
            pronostico_14d = 0.0
            lluvia_hoy = 0.0
            pronostico_diario_7d: List[Dict[str, Any]] = []

            fecha_hoy_dt = date.fromisoformat(hoy_iso)
            hace_7_dt = fecha_hoy_dt - timedelta(days=7)
            en_7_dt = fecha_hoy_dt + timedelta(days=7)

            for f_str, v_raw in zip(fechas, valores_raw):
                mm = parsear_numero(v_raw) or 0.0
                if mm < 0:
                    mm = 0.0
                try:
                    f_dt = date.fromisoformat(f_str)
                except ValueError:
                    continue

                if f_dt < fecha_hoy_dt:
                    pasada_30d += mm
                    if f_dt >= hace_7_dt:
                        pasada_7d += mm
                elif f_dt == fecha_hoy_dt:
                    lluvia_hoy = mm
                    pronostico_7d += mm
                    pronostico_14d += mm
                    pronostico_diario_7d.append(
                        {"fecha": f_str, "dia": formatear_fecha_corta(f_str), "mm": round(mm, 1)}
                    )
                else:
                    pronostico_14d += mm
                    if f_dt < en_7_dt:
                        pronostico_7d += mm
                        pronostico_diario_7d.append(
                            {
                                "fecha": f_str,
                                "dia": formatear_fecha_corta(f_str),
                                "mm": round(mm, 1),
                            }
                        )

            al_menos_una_ok = True
            resultados.append(
                {
                    **zona,
                    "disponible": True,
                    "lluvia_hoy_mm": round(lluvia_hoy, 1),
                    "pasada_7d_mm": round(pasada_7d, 1),
                    "pasada_30d_mm": round(pasada_30d, 1),
                    "pronostico_7d_mm": round(pronostico_7d, 1),
                    "pronostico_14d_mm": round(pronostico_14d, 1),
                    "total_44d_mm": round(pasada_30d + pronostico_14d, 1),
                    "pronostico_diario_7d": pronostico_diario_7d[:7],
                }
            )
        except Exception as exc:
            logger.warning("Error consultando lluvias de %s (%s).", zona["nombre"], exc)
            resultados.append(
                {
                    **zona,
                    "disponible": False,
                    "lluvia_hoy_mm": 0.0,
                    "pasada_7d_mm": 0.0,
                    "pasada_30d_mm": 0.0,
                    "pronostico_7d_mm": 0.0,
                    "pronostico_14d_mm": 0.0,
                    "total_44d_mm": 0.0,
                    "pronostico_diario_7d": [],
                }
            )

    return resultados, al_menos_una_ok


# ==============================================================================
# 3. EXTRACCIÓN DEL CLIMA GLOBAL (EL NIÑO) - NOAA
# ==============================================================================


def _parsear_wksst9120(texto: str) -> Optional[Tuple[float, str]]:
    """
    Lee el archivo semanal `wksst9120.for` de la NOAA y extrae el último
    valor de diferencia térmica del Pacífico central.
    """
    ultimo_valor: Optional[float] = None
    ultima_fecha = ""
    patron = re.compile(
        r"^\s*(\d{2}[A-Za-z]{3}\d{4})\s+"
        r"[-\d.]+\s+[-\d.]+\s+"  # Región 1+2
        r"[-\d.]+\s+[-\d.]+\s+"  # Región 3
        r"([-\d.]+)\s+([-\d.]+)"  # Región 3.4 (SST, diferencia)
    )
    for linea in texto.splitlines():
        coinc = patron.match(linea)
        if coinc:
            val = parsear_numero(coinc.group(3))
            if val is not None:
                ultimo_valor = val
                ultima_fecha = coinc.group(1)
    if ultimo_valor is None:
        return None
    return ultimo_valor, ultima_fecha


def _parsear_sstoi_indices(texto: str) -> Optional[Tuple[float, str]]:
    """Lee el índice mensual `sstoi.indices` de la NOAA como respaldo."""
    ultimo_valor: Optional[float] = None
    ultima_fecha = ""
    for linea in texto.splitlines():
        partes = linea.split()
        if len(partes) >= 10 and partes[0].isdigit() and partes[1].isdigit():
            val = parsear_numero(partes[9])  # Columna ANOM de la región 3.4
            if val is not None:
                ultimo_valor = val
                ultima_fecha = f"{partes[0]}-{int(partes[1]):02d}"
    if ultimo_valor is None:
        return None
    return ultimo_valor, ultima_fecha


def _parsear_oni_ascii(texto: str) -> Optional[Tuple[float, str]]:
    """Lee el archivo `oni.ascii.txt` de la NOAA como segundo respaldo."""
    ultimo_valor: Optional[float] = None
    ultima_fecha = ""
    for linea in texto.splitlines():
        partes = linea.split()
        if len(partes) >= 4 and partes[1].isdigit():
            val = parsear_numero(partes[3])
            if val is not None:
                ultimo_valor = val
                ultima_fecha = f"{partes[0]} {partes[1]}"
    if ultimo_valor is None:
        return None
    return ultimo_valor, ultima_fecha


def obtener_estado_el_nino(
    sesion: requests.Session,
    historico: List[Dict[str, str]],
) -> Dict[str, Any]:
    """
    Obtiene el estado actual del océano Pacífico (El Niño / Neutro / La Niña)
    y lo traduce a un termómetro visual (0 a 100%) y frases cotidianas.
    """
    valor: Optional[float] = None
    periodo_fuente = ""
    en_vivo = False

    fuentes = [
        (NOAA_WKSST_URL, _parsear_wksst9120, "NOAA semanal"),
        (NOAA_SSTOI_URL, _parsear_sstoi_indices, "NOAA mensual"),
        (NOAA_ONI_URL, _parsear_oni_ascii, "NOAA trimestral"),
    ]

    for url, parser, etiqueta in fuentes:
        try:
            logger.info("Consultando datos del océano en %s...", etiqueta)
            resp = sesion.get(url, timeout=HTTP_TIMEOUT)
            resp.raise_for_status()
            parsed = parser(resp.text)
            if parsed is not None:
                valor, periodo_fuente = parsed
                en_vivo = True
                break
        except Exception as exc:
            logger.warning("Falló %s (%s).", etiqueta, exc)

    if valor is None:
        valor = ultimo_valor_csv(historico, "nino_valor_c")
        periodo_fuente = "último registro guardado"

    if valor is None:
        valor = 0.0
        periodo_fuente = "sin datos recientes"

    valor = round(float(valor), 2)

    # Clasificación cotidiana (cero términos académicos)
    if valor >= 1.5:
        estado = "fuerte"
        etiqueta = "El Niño Fuerte"
        color = "#ef4444"
        emoji = "🔴"
        descripcion = (
            "El océano Pacífico está mucho más caliente de lo normal. "
            "En los próximos meses pueden darse lluvias más intensas y seguidas en la región."
        )
    elif valor >= 1.0:
        estado = "moderado"
        etiqueta = "El Niño Moderado"
        color = "#f97316"
        emoji = "🟠"
        descripcion = (
            "El calentamiento del océano está activo y suele favorecer "
            "tormentas más frecuentes sobre el norte de Paraguay y Formosa."
        )
    elif valor >= 0.5:
        estado = "debil"
        etiqueta = "El Niño Débil"
        color = "#f59e0b"
        emoji = "🟡"
        descripcion = (
            "El océano está algo más tibio que lo habitual. Puede traer "
            "algunos días extra de lluvia, aunque sin un empuje extremo por ahora."
        )
    elif valor <= -0.5:
        estado = "calmado_frio"
        etiqueta = "Calmado (más fresco)"
        color = "#38bdf8"
        emoji = "🔵"
        descripcion = (
            "El océano está más fresco de lo normal. En general eso frena "
            "las lluvias muy seguidas y ayuda a que el río se mantenga bajo o estable."
        )
    else:
        estado = "calmado"
        etiqueta = "Calmado (Neutro)"
        color = "#22c55e"
        emoji = "🟢"
        descripcion = (
            "El océano está tranquilo. Por ahora el clima global no está "
            "empujando tormentas extraordinarias hacia nuestra zona."
        )

    # Escala visual del termómetro: -2.0 °C -> 0%, 0.0 °C -> 44%, +2.5 °C -> 100%
    porcentaje = int(round(((valor - (-2.0)) / (2.5 - (-2.0))) * 100))
    porcentaje = max(0, min(100, porcentaje))

    signo = "+" if valor > 0 else ""
    diferencia_texto = f"{signo}{valor:.2f} °C".replace(".", ",")

    return {
        "valor_diferencia_c": valor,
        "diferencia_texto": diferencia_texto,
        "estado": estado,
        "etiqueta": etiqueta,
        "color": color,
        "emoji": emoji,
        "porcentaje_termometro": porcentaje,
        "descripcion": descripcion,
        "actualizado_referencia": periodo_fuente,
        "en_vivo": en_vivo,
        "escala_marcas": [
            {"etiqueta": "Calmado", "porcentaje": 44},
            {"etiqueta": "Débil", "porcentaje": 56},
            {"etiqueta": "Moderado", "porcentaje": 67},
            {"etiqueta": "Fuerte", "porcentaje": 82},
        ],
    }


# ==============================================================================
# 4. MODELO SIMPLE DE PROYECCIÓN A 7 DÍAS Y REDACCIÓN ESTILO THE WEATHER CHANNEL
# ==============================================================================


def clasificar_semaforo(altura_m: Optional[float]) -> Dict[str, str]:
    """Devuelve color, emoji y etiqueta según los niveles oficiales de Formosa."""
    if altura_m is None:
        return {
            "nivel": "sin_datos",
            "etiqueta": "Sin lectura",
            "color": "#94a3b8",
            "emoji": "⚪",
        }
    if altura_m >= NIVEL_EVACUACION_M:
        return {
            "nivel": "evacuacion",
            "etiqueta": "Evacuación",
            "color": "#ef4444",
            "emoji": "🔴",
        }
    if altura_m >= NIVEL_ALERTA_M:
        return {
            "nivel": "alerta",
            "etiqueta": "Alerta",
            "color": "#f97316",
            "emoji": "🟠",
        }
    if altura_m >= NIVEL_ATENCION_M:
        return {
            "nivel": "atencion",
            "etiqueta": "Atención",
            "color": "#f59e0b",
            "emoji": "🟡",
        }
    return {
        "nivel": "normal",
        "etiqueta": "Normal",
        "color": "#22c55e",
        "emoji": "🟢",
    }


def texto_distancia_nivel(altura_actual: Optional[float], umbral: float, nombre: str) -> str:
    """Frase clara sobre cuánto falta o cuánto superó una marca."""
    if altura_actual is None:
        return f"Marca oficial de {nombre}: {formatear_m_es(umbral)}"
    diff = round(umbral - altura_actual, 2)
    if diff > 0:
        return f"Faltan {formatear_m_es(diff)} para {nombre}"
    if diff == 0:
        return f"Está justo en el nivel de {nombre}"
    return f"Superó {nombre} por {formatear_m_es(abs(diff))}"


def calcular_ritmo_base_m_dia(
    puertos: Dict[str, Dict[str, Any]],
    historico: List[Dict[str, str]],
) -> float:
    """
    Calcula el ritmo de subida o bajada diario (en m/día) combinando la
    variación de hoy y los últimos 3 días registrados en el CSV.
    """
    var_hoy_cm = puertos["formosa"].get("variacion_cm")
    ritmo_hoy = (var_hoy_cm / 100.0) if var_hoy_cm is not None else 0.0

    recientes: List[Tuple[date, float]] = []
    for fila in historico[-5:]:
        f = fila.get("fecha", "")
        alt = parsear_numero(fila.get("altura_formosa_m"))
        if f and alt is not None:
            try:
                recientes.append((date.fromisoformat(f), alt))
            except ValueError:
                pass

    if len(recientes) >= 2:
        d0, a0 = recientes[0]
        d1, a1 = recientes[-1]
        dias = (d1 - d0).days
        if dias > 0:
            ritmo_hist = (a1 - a0) / dias
            ritmo = (ritmo_hoy * 0.65) + (ritmo_hist * 0.35)
        else:
            ritmo = ritmo_hoy
    else:
        ritmo = ritmo_hoy

    # Evitar valores extremos por errores puntuales de lectura
    return max(-0.28, min(0.32, ritmo))


def proyectar_proximos_7_dias(
    fecha_hoy_iso: str,
    puertos: Dict[str, Dict[str, Any]],
    zonas_lluvia: List[Dict[str, Any]],
    historico: List[Dict[str, str]],
) -> List[Dict[str, Any]]:
    """
    Estima la altura diaria del río en Formosa para los próximos 7 días.
    Combina: ritmo actual de Formosa + aviso previo de Pilcomayo + efecto
    freno de Bermejo + lluvia local + lluvia reciente/esperada en Asunción.
    """
    altura_actual = puertos["formosa"].get("altura_m")
    if altura_actual is None:
        return []

    ritmo_base = calcular_ritmo_base_m_dia(puertos, historico)

    var_pilcomayo_cm = puertos["pilcomayo"].get("variacion_cm") or 0.0
    var_bermejo_cm = puertos["bermejo"].get("variacion_cm") or 0.0
    alt_bermejo = puertos["bermejo"].get("altura_m") or 0.0

    mapa_zonas = {z["id"]: z for z in zonas_lluvia}
    lluvia_formosa_diaria = (mapa_zonas.get("formosa") or {}).get(
        "pronostico_diario_7d", []
    )
    lluvia_asuncion_7d = (mapa_zonas.get("asuncion") or {}).get("pasada_7d_mm", 0.0)
    lluvia_asuncion_pron = (mapa_zonas.get("asuncion") or {}).get("pronostico_7d_mm", 0.0)

    # Señal de Pilcomayo: avisa 2-3 días antes
    empuje_pilcomayo = max(-0.08, min(0.14, (var_pilcomayo_cm / 100.0) * 0.45))

    # Señal de Bermejo: si está alto (> 7 m) o creciendo, frena un poco la bajada
    freno_bermejo = 0.0
    if alt_bermejo >= 7.0 or var_bermejo_cm >= 8.0:
        freno_bermejo = 0.02

    # Señal de Asunción: el agua de lluvia tarda ~5 días en llegar a Formosa
    empuje_asuncion = min(0.09, max(0.0, (lluvia_asuncion_7d - 20.0) / 800.0))
    empuje_asuncion_pron = min(0.05, max(0.0, (lluvia_asuncion_pron - 30.0) / 900.0))

    fecha_base = date.fromisoformat(fecha_hoy_iso)
    nivel_proy = float(altura_actual)
    proyeccion: List[Dict[str, Any]] = []

    for dia in range(1, 8):
        fecha_dia = (fecha_base + timedelta(days=dia)).isoformat()

        # Atenuación gradual del ritmo inicial con el paso de los días
        amortiguador = max(0.32, 1.0 - (dia - 1) * 0.11)
        cambio = ritmo_base * amortiguador

        # Impacto de Pilcomayo más fuerte entre el día 2 y el 5
        if 2 <= dia <= 5:
            cambio += empuje_pilcomayo * 0.65
        elif dia == 1:
            cambio += empuje_pilcomayo * 0.20

        # Impacto de lluvia local en Formosa (si supera 10 mm)
        if dia < len(lluvia_formosa_diaria):
            mm_dia = float(lluvia_formosa_diaria[dia].get("mm", 0.0))
            if mm_dia > 10.0:
                cambio += min(0.05, (mm_dia - 10.0) / 700.0)

        # Impacto del agua que baja desde Asunción (días 4 a 7)
        if dia >= 4:
            cambio += empuje_asuncion
        if dia >= 6:
            cambio += empuje_asuncion_pron

        # Si está bajando pero Bermejo viene alto, la bajada se hace más lenta
        if cambio < 0 and freno_bermejo > 0:
            cambio += min(abs(cambio) * 0.4, freno_bermejo)

        nivel_proy = max(0.20, min(12.50, nivel_proy + cambio))
        proyeccion.append(
            {
                "fecha": fecha_dia,
                "etiqueta_dia": formatear_fecha_corta(fecha_dia),
                "etiqueta_fecha": formatear_fecha_larga(fecha_dia),
                "altura_m": round(nivel_proy, 2),
                "tipo": "proyeccion",
            }
        )

    return proyeccion


def evaluar_presion_lluvias(zonas_lluvia: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Calcula cuánta agua viene bajando río arriba (Baja, Moderada, Alta, Muy Alta)
    y redacta una explicación sencilla de 2 líneas.
    """
    indice_ponderado = 0.0
    peso_usado = 0.0
    for z in zonas_lluvia:
        if not z.get("disponible"):
            continue
        # Damos más peso al último mes + próximos 7 días (lo que define la próxima semana)
        carga_zona = z["pasada_7d_mm"] * 1.2 + z["pronostico_7d_mm"] * 1.0 + z["pasada_30d_mm"] * 0.18
        indice_ponderado += carga_zona * z["peso"]
        peso_usado += z["peso"]

    puntaje = (indice_ponderado / peso_usado) if peso_usado > 0 else 0.0

    mapa = {z["id"]: z for z in zonas_lluvia}
    asuncion_pron = (mapa.get("asuncion") or {}).get("pronostico_7d_mm", 0.0)
    norte_py_7d = (mapa.get("norte_py") or {}).get("pasada_7d_mm", 0.0) + (
        mapa.get("norte_py") or {}
    ).get("pronostico_7d_mm", 0.0)
    pantanal_30d = (mapa.get("pantanal") or {}).get("pasada_30d_mm", 0.0)

    if puntaje >= 135:
        nivel = "muy_alta"
        etiqueta = "Muy Alta"
        color = "#ef4444"
        resumen = (
            "Se juntaron lluvias muy fuertes río arriba en Paraguay y el Pantanal. "
            "En las próximas semanas conviene seguir de cerca el río porque bajará mucha agua."
        )
    elif puntaje >= 85:
        nivel = "alta"
        etiqueta = "Alta"
        color = "#f97316"
        resumen = (
            "Lluvias abundantes en Paraguay y se esperan más tormentas en los próximos días. "
            "Esa agua irá llegando de a poco hacia Formosa entre 5 y 15 días."
        )
    elif puntaje >= 45:
        nivel = "moderada"
        etiqueta = "Moderada"
        color = "#f59e0b"
        resumen = (
            "Hay lluvias normales para la época en la parte alta del río. "
            "Puede provocar subidas suaves pasajeras, sin señales de golpe de agua por ahora."
        )
    else:
        nivel = "baja"
        etiqueta = "Baja"
        color = "#22c55e"
        resumen = (
            "Llovió poco tanto en Paraguay como en el Pantanal. "
            "Con este panorama, el agua que viene bajando en las próximas semanas es escasa."
        )

    # Detalle extra si una zona puntual destaca
    aviso_zona = ""
    if asuncion_pron >= 50:
        aviso_zona = "Se esperan lluvias fuertes cerca de Puerto Pilcomayo (llegan en pocos días)."
    elif norte_py_7d >= 70:
        aviso_zona = "Lluvia importante cerca de Porto Murtinho (su efecto llega en 3 a 4 semanas)."
    elif pantanal_30d >= 200:
        aviso_zona = "Ladário (Pantanal) acumuló bastante lluvia (su efecto tarda entre 1 y 2 meses)."

    return {
        "nivel": nivel,
        "etiqueta": etiqueta,
        "color": color,
        "puntaje_visual": min(100, int(round((puntaje / 160.0) * 100))),
        "explicacion": resumen,
        "aviso_destacado": aviso_zona,
    }


def redactar_puertos_vecinos(puertos: Dict[str, Dict[str, Any]]) -> str:
    """Explica Pilcomayo y Bermejo en lenguaje cotidiano."""
    pil = puertos["pilcomayo"]
    ber = puertos["bermejo"]

    partes: List[str] = []

    if pil["altura_m"] is not None:
        v_pil = pil["variacion_cm"]
        if v_pil is not None and v_pil >= 5:
            partes.append(
                f"Puerto Pilcomayo viene subiendo ({formatear_m_es(pil['altura_m'])}), "
                "lo que suele adelantarnos más agua en 2 o 3 días."
            )
        elif v_pil is not None and v_pil <= -5:
            partes.append(
                f"Puerto Pilcomayo está bajando ({formatear_m_es(pil['altura_m'])}), "
                "buena señal para los próximos días en Formosa."
            )
        else:
            partes.append(
                f"Puerto Pilcomayo se mantiene estable en {formatear_m_es(pil['altura_m'])}."
            )

    if ber["altura_m"] is not None:
        if ber["altura_m"] >= 7.0:
            partes.append(
                f"Puerto Bermejo está alto ({formatear_m_es(ber['altura_m'])}), "
                "y eso frena un poco el desagüe frente a Formosa."
            )
        elif (ber["variacion_cm"] or 0) >= 8:
            partes.append(
                f"Puerto Bermejo está subiendo ({formatear_m_es(ber['altura_m'])}), "
                "algo que podría hacer más lenta la bajada del río."
            )
        else:
            partes.append(
                f"Puerto Bermejo ({formatear_m_es(ber['altura_m'])}) deja correr el agua con normalidad."
            )

    return " ".join(partes) if partes else "Todavía no hay lecturas recientes de los puertos vecinos."


def redactar_frase_principal(
    puertos: Dict[str, Dict[str, Any]],
    zonas_lluvia: List[Dict[str, Any]],
    proyeccion_7d: List[Dict[str, Any]],
    semaforo: Dict[str, str],
) -> Tuple[str, str]:
    """
    Genera el titular y la frase estilo pronóstico del tiempo para la tarjeta
    superior de la pantalla.
    """
    formosa = puertos["formosa"]
    altura = formosa["altura_m"]
    var_cm = formosa["variacion_cm"]

    if altura is None:
        return (
            "Esperando lectura del puerto",
            "Por el momento no pudimos actualizar la altura oficial. "
            "Mientras tanto, revisá las lluvias río arriba.",
        )

    # Descripción del movimiento actual
    if var_cm is None:
        movimiento = "El río se mantiene sin cambios recientes"
        ritmo_corto = "Estable hoy"
    elif var_cm >= 10:
        movimiento = f"El río sube con fuerza hoy (+{int(round(var_cm))} cm)"
        ritmo_corto = f"Subiendo +{int(round(var_cm))} cm"
    elif var_cm >= 2:
        movimiento = f"El río sube despacio hoy (+{int(round(var_cm))} cm)"
        ritmo_corto = f"Sube despacio (+{int(round(var_cm))} cm)"
    elif var_cm <= -10:
        movimiento = f"El río baja a buen ritmo hoy ({int(round(var_cm))} cm)"
        ritmo_corto = f"Bajando {int(round(var_cm))} cm"
    elif var_cm <= -2:
        movimiento = f"El río baja despacio hoy ({int(round(var_cm))} cm)"
        ritmo_corto = f"Baja despacio ({int(round(var_cm))} cm)"
    else:
        movimiento = "El río está quieto hoy"
        ritmo_corto = "Estable hoy"

    # Señal corta de lo que viene en camino
    mapa = {z["id"]: z for z in zonas_lluvia}
    asuncion_lluvia = (mapa.get("asuncion") or {}).get("pasada_7d_mm", 0.0) + (
        mapa.get("asuncion") or {}
    ).get("pronostico_7d_mm", 0.0)
    pil_var = puertos["pilcomayo"].get("variacion_cm") or 0.0

    delta_7d = 0.0
    if proyeccion_7d:
        delta_7d = proyeccion_7d[-1]["altura_m"] - altura

    if semaforo["nivel"] == "evacuacion":
        segunda_parte = (
            "Se superó la marca de evacuación; seguí siempre las indicaciones "
            "oficiales de Defensa Civil."
        )
    elif semaforo["nivel"] == "alerta":
        segunda_parte = (
            "Estamos en nivel de alerta. Revisá el mapa de zonas bajas y seguí "
            "atento la evolución de esta semana."
        )
    elif asuncion_lluvia >= 55:
        segunda_parte = (
            "pero llovió fuerte cerca de Puerto Pilcomayo y esa agua llegará en pocos días."
        )
    elif pil_var >= 6:
        segunda_parte = (
            "y Puerto Pilcomayo ya viene subiendo, así que podría llegar más agua en 2 o 3 días."
        )
    elif delta_7d >= 0.25:
        segunda_parte = (
            "y durante la semana se espera que siga creciendo de a poco."
        )
    elif delta_7d <= -0.25:
        segunda_parte = (
            "y el pronóstico indica que continuaría bajando en los próximos días."
        )
    else:
        segunda_parte = (
            "y por ahora no se esperan cambios bruscos durante esta semana."
        )

    if segunda_parte.startswith(("pero ", "y ")):
        frase = f"{movimiento}, {segunda_parte}"
    else:
        frase = f"{movimiento}. {segunda_parte}"

    return ritmo_corto, frase


# ==============================================================================
# ORQUESTACIÓN PRINCIPAL
# ==============================================================================


def construir_dashboard() -> Dict[str, Any]:
    """Ejecuta toda la recolección, actualiza el CSV y arma el JSON final."""
    ahora = datetime.now(AR_TZ)
    fecha_hoy = ahora.date().isoformat()
    hora_texto = ahora.strftime("%H:%M")

    sesion = crear_sesion_http()
    historico = cargar_historico_csv()

    # 1. Puertos oficiales: INA (JSON con historial) + respaldo Prefectura Naval
    puertos, estado_pna, historial_ina = obtener_alturas_pna(sesion, historico, fecha_hoy)

    # 1B. Estaciones aguas arriba en Brasil: ANA (Ladário y Porto Murtinho)
    puertos_brasil, brasil_ok = obtener_puertos_brasil(sesion, fecha_hoy)

    # 2. Lluvias en los 5 puntos del mapa (Meso)
    zonas_lluvia, lluvias_ok = obtener_lluvias_cuenca(sesion)

    # 3. Estado global del océano (Macro)
    el_nino = obtener_estado_el_nino(sesion, historico)

    # Actualizar CSV histórico sin duplicar la fecha de hoy
    mapa_lluvias = {z["id"]: z for z in zonas_lluvia}
    nueva_fila = {
        "fecha": fecha_hoy,
        "altura_formosa_m": (
            f"{puertos['formosa']['altura_m']:.2f}"
            if puertos["formosa"]["altura_m"] is not None
            else ""
        ),
        "variacion_formosa_cm": (
            f"{puertos['formosa']['variacion_cm']:.1f}"
            if puertos["formosa"]["variacion_cm"] is not None
            else ""
        ),
        "altura_pilcomayo_m": (
            f"{puertos['pilcomayo']['altura_m']:.2f}"
            if puertos["pilcomayo"]["altura_m"] is not None
            else ""
        ),
        "variacion_pilcomayo_cm": (
            f"{puertos['pilcomayo']['variacion_cm']:.1f}"
            if puertos["pilcomayo"]["variacion_cm"] is not None
            else ""
        ),
        "altura_bermejo_m": (
            f"{puertos['bermejo']['altura_m']:.2f}"
            if puertos["bermejo"]["altura_m"] is not None
            else ""
        ),
        "variacion_bermejo_cm": (
            f"{puertos['bermejo']['variacion_cm']:.1f}"
            if puertos["bermejo"]["variacion_cm"] is not None
            else ""
        ),
        "lluvia_formosa_mm": f"{(mapa_lluvias.get('formosa') or {}).get('lluvia_hoy_mm', 0.0):.1f}",
        "lluvia_asuncion_mm": f"{(mapa_lluvias.get('asuncion') or {}).get('lluvia_hoy_mm', 0.0):.1f}",
        "lluvia_norte_py_mm": f"{(mapa_lluvias.get('norte_py') or {}).get('lluvia_hoy_mm', 0.0):.1f}",
        "lluvia_pantanal_mm": f"{(mapa_lluvias.get('pantanal') or {}).get('lluvia_hoy_mm', 0.0):.1f}",
        "nino_valor_c": f"{el_nino['valor_diferencia_c']:.2f}",
        "estado_pna": estado_pna,
    }

    # Combinar historial real descargado del INA (para mostrar curva desde el día 1)
    mapa_historico: Dict[str, Dict[str, str]] = {
        f["fecha"]: dict(f) for f in historico if f.get("fecha")
    }
    for f_iso, lecturas in sorted(historial_ina.items()):
        if f_iso >= fecha_hoy:
            continue
        existente = mapa_historico.get(f_iso, {"fecha": f_iso})
        for clave, col_alt in (
            ("formosa", "altura_formosa_m"),
            ("pilcomayo", "altura_pilcomayo_m"),
            ("bermejo", "altura_bermejo_m"),
        ):
            if clave in lecturas and not (existente.get(col_alt) or "").strip():
                existente[col_alt] = f"{lecturas[clave]:.2f}"
        mapa_historico[f_iso] = existente

    mapa_historico[fecha_hoy] = nueva_fila
    historico_actualizado = [mapa_historico[k] for k in sorted(mapa_historico.keys())]
    guardar_historico_csv(historico_actualizado)

    # Historial reciente (últimos 14 días reales registrados) para graficar
    serie_historica: List[Dict[str, Any]] = []
    for fila in historico_actualizado[-14:]:
        alt = parsear_numero(fila.get("altura_formosa_m"))
        f_iso = fila.get("fecha", "")
        if alt is not None and f_iso:
            serie_historica.append(
                {
                    "fecha": f_iso,
                    "etiqueta_dia": (
                        "Hoy" if f_iso == fecha_hoy else formatear_fecha_corta(f_iso)
                    ),
                    "etiqueta_fecha": formatear_fecha_larga(f_iso),
                    "altura_m": round(alt, 2),
                    "tipo": "real",
                }
            )

    # Proyección a 7 días y explicaciones cotidianas
    proyeccion_7d = proyectar_proximos_7_dias(
        fecha_hoy, puertos, zonas_lluvia, historico_actualizado
    )
    altura_formosa = puertos["formosa"]["altura_m"]
    semaforo = clasificar_semaforo(altura_formosa)
    ritmo_corto, frase_pronostico = redactar_frase_principal(
        puertos, zonas_lluvia, proyeccion_7d, semaforo
    )
    presion_lluvias = evaluar_presion_lluvias(zonas_lluvia)
    frase_vecinos = redactar_puertos_vecinos(puertos)

    # Promedio y pico esperado para los próximos 7 días (útil en tarjetas)
    alturas_proy = [p["altura_m"] for p in proyeccion_7d]
    pico_7d_m = max(alturas_proy) if alturas_proy else altura_formosa
    tendencia_7d_texto = "Estable esta semana"
    if altura_formosa is not None and alturas_proy:
        diff_sem = round(alturas_proy[-1] - altura_formosa, 2)
        if diff_sem >= 0.15:
            tendencia_7d_texto = f"Podría subir unos {int(round(diff_sem * 100))} cm en 7 días"
        elif diff_sem <= -0.15:
            tendencia_7d_texto = f"Podría bajar unos {int(round(abs(diff_sem) * 100))} cm en 7 días"

    # Serie unificada lista para dibujar la línea continua en Chart.js
    serie_grafico_semana = serie_historica[-7:] + proyeccion_7d

    # Resumen compacto de lluvias para gráfico de barras
    grafico_barras_lluvias = [
        {
            "id": z["id"],
            "zona": z["nombre"],
            "zona_corta": z["nombre_corto"],
            "etiqueta_llegada": z["etiqueta_llegada"],
            "etiqueta_corta": z["etiqueta_corta"],
            "dias_llegada": z["dias_llegada"],
            "llovio_30d_mm": z["pasada_30d_mm"],
            "llovio_7d_mm": z["pasada_7d_mm"],
            "llovera_14d_mm": z["pronostico_14d_mm"],
            "llovera_7d_mm": z["pronostico_7d_mm"],
            "total_mm": z["total_44d_mm"],
            "disponible": z["disponible"],
        }
        for z in zonas_lluvia
    ]

    # Armado del JSON final orientado 100% al usuario final (sin jerga técnica)
    dashboard: Dict[str, Any] = {
        "meta": {
            "app": "Monitor Río Paraguay - Formosa",
            "actualizado_iso": ahora.isoformat(),
            "actualizado_texto": f"Actualizado hoy {formatear_fecha_larga(fecha_hoy)} a las {hora_texto} hs",
            "fecha_hoy": fecha_hoy,
            "estado_fuentes": {
                "prefectura": estado_pna,
                "brasil_ana_ok": brasil_ok,
                "lluvias_ok": lluvias_ok,
                "oceano_en_vivo": el_nino["en_vivo"],
            },
            "enlace_mapa_inundaciones": GOOGLE_FLOOD_HUB_URL,
        },
        "resumen_principal": {
            "ciudad": "Puerto Formosa",
            "rio": "Río Paraguay",
            "altura_actual_m": altura_formosa,
            "altura_actual_texto": formatear_m_es(altura_formosa),
            "variacion_diaria_cm": puertos["formosa"]["variacion_cm"],
            "variacion_texto": ritmo_corto,
            "tendencia_hoy": puertos["formosa"]["tendencia"],
            "estado_nivel": semaforo["nivel"],
            "estado_etiqueta": semaforo["etiqueta"],
            "estado_color": semaforo["color"],
            "estado_emoji": semaforo["emoji"],
            "frase_pronostico": frase_pronostico,
            "tendencia_7d_texto": tendencia_7d_texto,
            "pico_estimado_7d_m": redondear_seguro(pico_7d_m, 2),
            "umbrales": {
                "atencion_m": NIVEL_ATENCION_M,
                "alerta_m": NIVEL_ALERTA_M,
                "evacuacion_m": NIVEL_EVACUACION_M,
                "distancia_alerta_m": (
                    redondear_seguro(NIVEL_ALERTA_M - altura_formosa, 2)
                    if altura_formosa is not None
                    else None
                ),
                "distancia_evacuacion_m": (
                    redondear_seguro(NIVEL_EVACUACION_M - altura_formosa, 2)
                    if altura_formosa is not None
                    else None
                ),
                "texto_alerta": texto_distancia_nivel(
                    altura_formosa, NIVEL_ALERTA_M, "Alerta"
                ),
                "texto_evacuacion": texto_distancia_nivel(
                    altura_formosa, NIVEL_EVACUACION_M, "Evacuación"
                ),
            },
        },
        "escala_micro_formosa": {
            "titulo": "¿Cómo viene el río esta semana en Formosa?",
            "subtitulo": "Altura de los últimos días y estimación para los próximos 7 días",
            "historial_dias": serie_historica,
            "proyeccion_7d": proyeccion_7d,
            "serie_combinada": serie_grafico_semana,
            "nota": (
                "La estimación toma el ritmo actual de Formosa, el movimiento en "
                "Puerto Pilcomayo y las lluvias previstas en la zona."
            ),
            "lluvia_hoy_formosa_mm": (mapa_lluvias.get("formosa") or {}).get(
                "lluvia_hoy_mm", 0.0
            ),
            "lluvia_proxima_semana_formosa_mm": (mapa_lluvias.get("formosa") or {}).get(
                "pronostico_7d_mm", 0.0
            ),
        },
        "escala_meso_cuenca": {
            "titulo": "¿Cuánto llovió y cuánto va a llover río arriba?",
            "subtitulo": "El agua que cae lejos tarda días o semanas en llegar a Formosa",
            "presion_lluvias": presion_lluvias,
            "zonas_lluvia": grafico_barras_lluvias,
            "puertos_brasil": puertos_brasil,
            "puertos_vecinos": {
                "pilcomayo": puertos["pilcomayo"],
                "bermejo": puertos["bermejo"],
                "explicacion": frase_vecinos,
            },
        },
        "escala_macro_clima": {
            "titulo": "¿Cómo está el clima global en los próximos meses?",
            "subtitulo": "El calentamiento del océano Pacífico influye en las lluvias de nuestra región",
            "el_nino": el_nino,
        },
    }

    return dashboard


def main() -> int:
    try:
        datos = construir_dashboard()
        contenido_json = json.dumps(
            datos,
            ensure_ascii=False,
            indent=2,
            allow_nan=False,
        )
        escribir_texto_atomico(JSON_PATH, contenido_json)
        resumen = datos["resumen_principal"]
        logger.info(
            "Listo: %s | Formosa: %s (%s) | Presión lluvias: %s | El Niño: %s",
            JSON_PATH.name,
            resumen["altura_actual_texto"],
            resumen["estado_etiqueta"],
            datos["escala_meso_cuenca"]["presion_lluvias"]["etiqueta"],
            datos["escala_macro_clima"]["el_nino"]["etiqueta"],
        )
        return 0
    except Exception as exc:
        logger.exception("Error inesperado al generar el tablero: %s", exc)
        # Si ya existe un JSON previo válido, no rompemos el flujo automático
        if JSON_PATH.exists():
            logger.warning("Se conserva el archivo %s anterior.", JSON_PATH.name)
            return 0
        return 1


if __name__ == "__main__":
    sys.exit(main())
