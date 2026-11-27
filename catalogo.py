# -*- coding: utf-8 -*-
"""
Interpretación de las respuestas de los servicios de INEGI y armado de las
direcciones de descarga.  No depende de QGIS (sólo biblioteca estándar).

Servicios (los mismos que usa la aplicación oficial
https://www.inegi.org.mx/app/geo2/elevacionesmex/):

  * getFormato10k.do      índice de cartas 1:10 000 con cobertura
  * getF10KDescarga.do    productos (MDT/MDS de 1.5 m y 5 m) de una carta
  * api/versiones, api/resoluciones   configuración del CEM (15 m)
  * WCS de GeoServer (gaia.inegi.org.mx)   recorte del CEM por coordenadas

Catálogo de mapas (el de las pestañas «Descargas» de inegi.org.mx/temas/...):

  * componente/mapas/lista/resultados/   red hidrográfica y cartas topográficas
  * mapas/lista/resultados               catálogo alterno (Biblioteca digital de mapas)

Servicio de mapas de INEGI (GeoServer público, el del mapa de esas páginas):

  * WFS, capa Sitio_Inegi:Subcuencas     qué subcuencas tocan un rectángulo
"""

import math
import re

from . import claves

try:                                    # Python 3
    from urllib.parse import urlencode, urljoin
except ImportError:                     # pragma: no cover
    from urllib import urlencode
    from urlparse import urljoin

# --------------------------------------------------------------------------
# Direcciones base (se pueden cambiar con configurar_bases() para pruebas)
# --------------------------------------------------------------------------
BASES = {
    "elevaciones": "https://www.inegi.org.mx/app/geo2/elevacionesmex/",
    "biblioteca": "https://www.inegi.org.mx/app/api/productos/interna_v2/mapas/",
    "componente": "https://www.inegi.org.mx/app/api/productos/interna_v2/componente/mapas/",
    "sitio": "https://www.inegi.org.mx",
    "subcuencas": "https://mapas.inegi.org.mx/geoserver/ows",
}

# Configuración del CEM por si el servicio api/versiones no responde
CEM_PREDETERMINADO = {
    "4.0": {"version": "4.0", "id": 2,
            "urlWCS": "https://gaia.inegi.org.mx/geoserver/wcs?",
            "capaWCS": "cem4_workespace:cem15m_3857"},
    "3.0": {"version": "3.0", "id": 1,
            "urlWCS": "https://gaia.inegi.org.mx/geoserver/wcs?",
            "capaWCS": "cem30_workespace:cem3_r15"},
}

# Claves de formato que usa INEGI (campo cve_soft) y sufijo del archivo
FORMATOS = {
    "8": {"nombre": "TIFF", "sufijo": "_t.zip"},
    "3": {"nombre": "BIL", "sufijo": "_b.zip"},
    "20": {"nombre": "GRID", "sufijo": "_gr.zip"},
    "19": {"nombre": "ASCII", "sufijo": "_as.zip"},
}
_SUFIJO_A_CLAVE = {f["sufijo"]: cve for cve, f in FORMATOS.items()}
# Orden de preferencia al elegir qué archivo bajar de cada carta
PREFERENCIA_FORMATO = ["8", "3", "20", "19"]
MAX_ALTERNATIVAS = 3           # otros archivos de la misma carta que se intentan si falla el elegido
_EXTENSION_A_CLAVE = {"TIF": "8", "TIFF": "8", "GEOTIFF": "8", "BIL": "3",
                      "GRID": "20", "ASCII": "19", "XYZ": "19"}

ETIQUETA_TIPO = {"T": "MDT", "S": "MDS"}
NOMBRE_TIPO = {"T": "Terreno", "S": "Superficie"}

# CEM: malla de medio segundo de arco (15 m)
PASOS_POR_GRADO_CEM = 7200
RES_CEM_TXT = "0.0001388889"            # valor que envía la aplicación de INEGI
MAX_PIX_TESELA_CEM = 3600               # 0.5° por lado (≈ 2 900 km²; la app admite 11 664 km²)
COBERTURA_CEM = (-118.369, 14.531, -86.709, 32.720)
KM_POR_GRADO_APP = 108.0                # aproximación que usa la app de INEGI
LIMITE_KM2_APP = 11664.0


def configurar_bases(elevaciones=None, biblioteca=None, sitio=None, componente=None, subcuencas=None):
    """Cambia las direcciones base (se usa en las pruebas con un servidor local)."""
    if elevaciones:
        BASES["elevaciones"] = elevaciones
    if biblioteca:
        BASES["biblioteca"] = biblioteca
    if componente:
        BASES["componente"] = componente
    if sitio:
        BASES["sitio"] = sitio
    if subcuencas:
        BASES["subcuencas"] = subcuencas


# --------------------------------------------------------------------------
# Direcciones
# --------------------------------------------------------------------------
def url_indice_10k(res, mod):
    return BASES["elevaciones"] + "getFormato10k.do?" + urlencode({"res": res, "mod": mod})


def url_productos_10k(clave, res, mod):
    return BASES["elevaciones"] + "getF10KDescarga.do?" + urlencode(
        {"res": res, "mod": mod, "cve": clave})


def datos_post_productos_10k(clave, res, mod):
    """La aplicación de INEGI envía estos datos por POST (respaldo del GET)."""
    return (BASES["elevaciones"] + "getF10KDescarga.do",
            urlencode({"res": res, "mod": mod, "cve": clave}))


def url_versiones_cem():
    return BASES["elevaciones"] + "api/versiones"


def url_resoluciones_cem(id_version):
    return BASES["elevaciones"] + "api/resoluciones?" + urlencode({"version": id_version})


def url_biblioteca_resultados():
    return BASES["biblioteca"] + "lista/resultados"


def cuerpo_biblioteca(clave, pagina=0, tamano=100):
    """Cuerpo JSON de la búsqueda por clave en la Biblioteca digital de mapas."""
    return {
        "enti": "", "muni": "", "loca": "", "tema": "", "titg": "", "esca": "",
        "edic": "", "form": "", "prog": "", "busc": clave, "tipoB": 2, "adv": False,
        "rango": "", "sens": "", "uedo": "", "reso": "", "point": "", "malla": "",
        "poligono": "", "buscAG": None, "orden": 4, "desc": True,
        "pag": pagina, "tam": tamano,
    }


def url_componente_resultados():
    return BASES["componente"] + "lista/resultados/"


def cuerpo_componente(busc="", tema="", frase=False, pagina=0, tamano=100, escala="", clave=""):
    """
    Cuerpo JSON de una consulta al catálogo de mapas tal como la arma el componente
    de las páginas de tema de INEGI (pestaña «Descargas»): 'tema' es el identificador
    del tema (186 topografía, 196 hidrografía), 'busc' el texto del buscador y
    'tipoB' 2 = cualquier palabra, 1 = frase completa.  Orden 4 descendente = por
    edición, la más reciente primero.
    """
    return {
        "enti": "", "muni": "", "loca": "", "tema": str(tema or ""), "titg": "",
        "esca": str(escala or ""), "form": "", "edic": "", "seri": "", "prog": "",
        "clave": str(clave or ""), "rango": "", "busc": busc, "tipoB": 1 if frase else 2,
        "adv": False, "wordag": "", "mkeys": "", "mageo": "", "formIncl": "", "formExcl": "",
        "orden": 4, "desc": True, "pag": pagina, "tam": tamano,
    }


def url_de_formato(formato):
    """
    Liga de descarga de un elemento de «formatos» del catálogo: el sitio la arma
    como absoluto + url.valor.  Cadena vacía si el elemento no trae liga.
    """
    if not isinstance(formato, dict):
        return ""
    url = formato.get("url")
    valor = url.get("valor") if isinstance(url, dict) else url
    valor = str(valor or "").strip()
    if not valor:
        return ""
    absoluto = formato.get("absoluto")
    absoluto = absoluto.strip() if isinstance(absoluto, str) else ""
    if absoluto and not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", valor):
        valor = absoluto + valor
    return urljoin(BASES["sitio"] + "/", valor)


# --------------------------------------------------------------------------
# Utilerías
# --------------------------------------------------------------------------
def tam_a_mb(texto):
    """'25.63 MB' -> 25.63 ; '512 KB' -> 0.5 ; texto ilegible -> None."""
    if not texto:
        return None
    m = re.search(r"([\d.,]+)\s*([KMGT]?)I?B", str(texto).upper())
    if not m:
        return None
    try:
        valor = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    factor = {"": 1.0 / (1024 * 1024), "K": 1.0 / 1024, "M": 1.0, "G": 1024.0,
              "T": 1024.0 * 1024}[m.group(2)]
    return valor * factor


def _normaliza_res(valor):
    """'1.5', 1.5, '5', '5.0', '1,5' -> '1.5' / '5'."""
    texto = str(valor).strip().replace(",", ".")
    try:
        numero = float(texto)
    except ValueError:
        return texto
    if abs(numero - round(numero)) < 1e-9:
        return str(int(round(numero)))
    return ("%.3f" % numero).rstrip("0").rstrip(".")


def _entero(valor):
    try:
        return int(str(valor).strip())
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# Respuestas del servicio de elevaciones
# --------------------------------------------------------------------------
def parsear_indice(datos):
    """Respuesta de getFormato10k.do -> {clave: (x, y)} (centroides EPSG:3857)."""
    if not isinstance(datos, list):
        raise ValueError("El índice de cartas no tiene el formato esperado")
    indice = {}
    for d in datos:
        if not isinstance(d, dict):
            continue
        cve = str(d.get("cve") or "").strip().upper()
        if not cve:
            continue
        try:
            indice[cve] = (float(d.get("x")), float(d.get("y")))
        except (TypeError, ValueError):
            indice[cve] = (None, None)
    return indice


def parsear_productos(datos):
    """Respuesta de getF10KDescarga.do -> lista de productos normalizados."""
    if datos is None:
        return []
    if not isinstance(datos, list):
        raise ValueError("La lista de productos no tiene el formato esperado")
    productos = []
    for d in datos:
        if not isinstance(d, dict):
            continue
        base = str(d.get("url_descarga") or "").strip()
        if not base:
            continue
        # «archivo» trae lo que en verdad se puede bajar: "sufijo,tamaño|sufijo,tamaño"
        pares = []
        for parte in str(d.get("archivo") or "").split("|"):
            if "," in parte:
                sufijo, tam = parte.split(",", 1)
                if sufijo.strip():
                    pares.append((sufijo.strip(), tam.strip()))
        formatos, vistos = [], set()
        for sufijo, tam_txt in pares:
            cve = _SUFIJO_A_CLAVE.get(sufijo.lower())
            if cve:
                nombre = FORMATOS[cve]["nombre"]
            elif sufijo.lower().endswith(".zip"):          # formato que este complemento no conoce
                cve, nombre = "", (sufijo[:-4].strip("_").upper() or "ZIP")
            else:
                continue
            if sufijo.lower() in vistos:
                continue
            vistos.add(sufijo.lower())
            formatos.append({
                "id": cve, "nombre": nombre, "sufijo": sufijo, "url": base + sufijo,
                "tam_txt": tam_txt, "tam_mb": tam_a_mb(tam_txt), "listado": True,
            })
        # formatos declarados en cve_soft que «archivo» no listó: se dejan al final
        for cve in str(d.get("cve_soft") or "").split(","):
            f = FORMATOS.get(cve.strip())
            if not f or f["sufijo"] in vistos:
                continue
            vistos.add(f["sufijo"])
            formatos.append({
                "id": cve.strip(), "nombre": f["nombre"], "sufijo": f["sufijo"],
                "url": base + f["sufijo"], "tam_txt": "", "tam_mb": None, "listado": False,
            })
        if not formatos:
            continue
        productos.append({
            "clave": re.sub(r"[^A-Z0-9]", "", str(d.get("cve_carta") or "").upper()),
            "res": _normaliza_res(d.get("res")),
            "mod": str(d.get("mod") or "").strip().upper(),
            "titulo": str(d.get("titulo") or "").strip(),
            "edicion": _entero(d.get("edicion")),
            "upc": str(d.get("upc") or "").strip(),
            "datum": str(d.get("datum") or "").strip(),
            "formatos": formatos,
            "origen": "elevacionesmex",
        })
    return productos


def parsear_biblioteca(datos, clave, mod):
    """
    Respuesta de la Biblioteca digital de mapas (catálogo alterno) -> productos
    de elevación de la carta 'clave' y del tipo 'mod' (T terreno, S superficie).
    """
    if not isinstance(datos, dict) or not datos.get("success"):
        raise ValueError("La Biblioteca digital de mapas no devolvió resultados válidos")
    lista = datos.get("list") or {}
    mapas = lista.get("mapas") if isinstance(lista, dict) else None
    productos = []
    for m in mapas or []:
        if not isinstance(m, dict):
            continue
        if str(m.get("clave_carta") or "").strip().upper() != clave.upper():
            continue
        titulo = str(m.get("titulo") or "").strip()
        bajo = titulo.lower()
        if "elevaci" not in bajo:
            continue
        if "terreno" in bajo:
            tipo = "T"
        elif "superficie" in bajo:
            tipo = "S"
        else:
            continue
        if tipo != mod:
            continue
        r = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:m\b|metros)", bajo)
        if not r:
            continue
        res = _normaliza_res(r.group(1))
        formatos = []
        upc = ""
        for f in m.get("formatos") or []:
            if not isinstance(f, dict):
                continue
            cve = _EXTENSION_A_CLAVE.get(str(f.get("extension") or "").strip().upper())
            valor = url_de_formato(f)
            if not cve or not valor.lower().endswith(".zip"):
                continue
            tam_txt = ("%s %s" % (f.get("peso") or "", f.get("siglas") or "")).strip()
            upc = upc or str(f.get("upc") or "")
            formatos.append({
                "id": cve, "nombre": FORMATOS[cve]["nombre"],
                "sufijo": FORMATOS[cve]["sufijo"],
                "url": valor,
                "tam_txt": tam_txt, "tam_mb": tam_a_mb(tam_txt),
            })
        if not formatos:
            continue
        productos.append({
            "clave": clave.upper(), "res": res, "mod": tipo, "titulo": titulo,
            "edicion": _entero(m.get("edicion")), "upc": upc,
            "datum": str(m.get("datum") or "").strip(),
            "formatos": formatos, "origen": "biblioteca",
        })
    return productos


def ordenar_opciones(productos, preferencia=None):
    """
    Todos los archivos descargables de UNA carta y UNA resolución, del mejor al
    peor: primero los que INEGI lista con tamaño, luego por formato
    (GeoTIFF > BIL > GRID > ASCII > otros) y, a igualdad, la edición más
    reciente.  Devuelve [(producto, formato), ...].
    """
    preferencia = preferencia or PREFERENCIA_FORMATO
    opciones = []
    for p in productos:
        for f in p["formatos"]:
            orden = preferencia.index(f["id"]) if f["id"] in preferencia else len(preferencia)
            opciones.append((0 if f.get("listado", True) else 1, orden,
                             -(p.get("edicion") or 0), len(opciones), p, f))
    opciones.sort(key=lambda o: o[:4])
    return [(o[4], o[5]) for o in opciones]


def elegir_mejor(productos, preferencia=None):
    """(producto, formato) preferido de una carta y resolución, o None si no hay nada."""
    opciones = ordenar_opciones(productos, preferencia)
    return opciones[0] if opciones else None


def nombre_archivo_carta(clave, mod, res):
    """Nombre del GeoTIFF por carta: G14C26A1_MDT_1_5m.tif"""
    return "{}_{}_{}m.tif".format(clave.upper(), ETIQUETA_TIPO.get(mod, mod),
                                  str(res).replace(".", "_"))


# --------------------------------------------------------------------------
# CEM (Continuo de Elevaciones Mexicano, 15 m) por WCS
# --------------------------------------------------------------------------
def parsear_versiones_cem(datos):
    """api/versiones -> {'4.0': {...}, '3.0': {...}} (sin la capa WCS todavía)."""
    if not isinstance(datos, list):
        raise ValueError("Lista de versiones del CEM no válida")
    versiones = {}
    for d in datos:
        if not isinstance(d, dict):
            continue
        version = str(d.get("version") or "").strip()
        url = str(d.get("urlWCS") or "").strip()
        if version and url:
            versiones[version] = {"version": version, "id": d.get("id"), "urlWCS": url}
    return versiones


def capa_wcs_15m(datos):
    """api/resoluciones -> nombre de la cobertura WCS de 15 m (o None)."""
    if not isinstance(datos, list):
        return None
    for d in datos:
        if isinstance(d, dict) and _entero(d.get("opcion")) == 15 and d.get("capaWCS"):
            return str(d["capaWCS"]).strip()
    return None


def ajustar_bbox_cem(bbox):
    """Ajusta el rectángulo hacia afuera a la malla de 0.5\" -> índices enteros."""
    xmin, ymin, xmax, ymax = bbox
    n = PASOS_POR_GRADO_CEM
    ix0 = int(math.floor(xmin * n + 1e-7))
    iy0 = int(math.floor(ymin * n + 1e-7))
    ix1 = int(math.ceil(xmax * n - 1e-7))
    iy1 = int(math.ceil(ymax * n - 1e-7))
    if ix1 <= ix0:
        ix1 = ix0 + 1
    if iy1 <= iy0:
        iy1 = iy0 + 1
    return ix0, iy0, ix1, iy1


def teselas_cem(bbox, max_pix=MAX_PIX_TESELA_CEM):
    """
    Divide el rectángulo (grados) en teselas alineadas a la malla de 0.5\" que
    no rebasan el límite de área por petición de la aplicación de INEGI.
    Devuelve [{'bbox': (x0, y0, x1, y1), 'ancho': px, 'alto': px}, ...].
    """
    ix0, iy0, ix1, iy1 = ajustar_bbox_cem(bbox)
    n = float(PASOS_POR_GRADO_CEM)
    teselas = []
    y = iy0
    while y < iy1:
        y2 = min(y + max_pix, iy1)
        x = ix0
        while x < ix1:
            x2 = min(x + max_pix, ix1)
            teselas.append({"bbox": (x / n, y / n, x2 / n, y2 / n),
                            "ancho": x2 - x, "alto": y2 - y})
            x = x2
        y = y2
    return teselas


def url_cem(url_wcs, capa, bbox):
    """Petición GetCoverage idéntica a la que arma la aplicación de INEGI."""
    base = url_wcs
    if not base.endswith("?") and not base.endswith("&"):
        base += "&" if "?" in base else "?"
    return (base + "request=GetCoverage&service=WCS&version=1.0.0&coverage=" + capa +
            "&crs=epsg:4326&bbox={:.10f},{:.10f},{:.10f},{:.10f}".format(*bbox) +
            "&resx=" + RES_CEM_TXT + "&resy=" + RES_CEM_TXT + "&format=GeoTIFF")


def estimar_mb_cem(bbox):
    """Tamaño aproximado (MB) del GeoTIFF sin comprimir de 16 bits."""
    ix0, iy0, ix1, iy1 = ajustar_bbox_cem(bbox)
    return (ix1 - ix0) * (iy1 - iy0) * 2.0 / (1024.0 * 1024.0)


def area_km2_app(bbox):
    """Área aproximada como la calcula la aplicación de INEGI (108 km por grado)."""
    xmin, ymin, xmax, ymax = bbox
    return KM_POR_GRADO_APP * abs(xmax - xmin) * KM_POR_GRADO_APP * abs(ymax - ymin)


def dentro_de_cobertura_cem(bbox):
    xmin, ymin, xmax, ymax = bbox
    cx0, cy0, cx1, cy1 = COBERTURA_CEM
    return not (xmax < cx0 or xmin > cx1 or ymax < cy0 or ymin > cy1)


# --------------------------------------------------------------------------
# Red hidrográfica escala 1:50 000 edición 2.0
#
# INEGI la publica por subcuenca (clave RH24Bf: región 24, cuenca B, subcuenca f),
# por cuenca (RH24B) y por región hidrológica (RH24), en SHP dentro de un ZIP.
# El catálogo de mapas la entrega por clave, pero no dice dónde queda cada
# subcuenca: no trae coordenadas y la entidad viene equivocada.  Qué subcuencas
# tocan un área se le pregunta al servicio de mapas de INEGI, que publica los
# polígonos de las 976 subcuencas con esas mismas claves.
# --------------------------------------------------------------------------
FRASE_RED = "Red hidrográfica"
NIVELES_RED = ("subcuenca", "cuenca", "region")
ETIQUETA_NIVEL_RED = {"subcuenca": "subcuenca", "cuenca": "cuenca", "region": "región hidrológica"}
_RE_CLAVE_RED = re.compile(r"^(?:R\.?\s*H\.?)?\s*0*(\d{1,2})\s*[-_ ]?\s*([A-Za-z])?\s*[-_ ]?\s*([A-Za-z])?$",
                           re.IGNORECASE)
_RE_CLAVE_EN_TEXTO = re.compile(r"\bRH\s?(\d{2})([A-Z])([a-z])?\b")

# Servicio WFS con los polígonos de las subcuencas
CAPA_SUBCUENCAS = "Sitio_Inegi:Subcuencas"
CAMPOS_SUBCUENCAS = ("CVE_SUBCUE", "SUBCUENCA", "CVE_CUENCA", "CUENCA", "CVE_RH", "RH", "AREA_KM2")
LADO_MINIMO_SUBCUENCAS = 0.0002        # grados (≈ 20 m): a un rectángulo sin tamaño el servicio no le devuelve nada
AMPLIACIONES_SUBCUENCA_KM = (2, 5, 10, 25, 50, 100)   # para dar con la más cercana si el área no cae en ninguna
MAX_SUBCUENCAS = 30                    # más que esto: el área es demasiado grande para bajarla por subcuenca
# si dentro del área no hay corrientes, la ventana de la red se amplía hasta incluir las más cercanas
AMPLIACIONES_RED_KM = (0.25, 0.5, 1, 2, 3, 5, 10, 20, 50)

# sufijo del archivo dentro del ZIP -> (nombre de capa, título legible)
CAPA_LINEAS_RED = "red_hidrografica"
CAPAS_RED = {
    "hl": (CAPA_LINEAS_RED, "Red hidrográfica"),            # líneas de flujo
    "subc": ("subcuenca", "Subcuenca"),
    "dr": ("puntos_de_drenaje", "Puntos de drenaje"),
    "ha": ("cuerpos_de_agua", "Cuerpos de agua"),
    "to": ("toponimos", "Topónimos"),
    # otros nombres, por si INEGI cambia los de sus archivos
    "hp": ("puntos_de_drenaje", "Puntos de drenaje"),
    "hi": ("islas", "Islas"),
    "sc": ("subcuenca", "Subcuenca"),
    "sub": ("subcuenca", "Subcuenca"),
    "cu": ("cuenca", "Cuenca"),
    "cuenca": ("cuenca", "Cuenca"),
    "rh": ("region_hidrologica", "Región hidrológica"),
    "tp": ("toponimos", "Topónimos"),
    "top": ("toponimos", "Topónimos"),
}


def normalizar_clave_red(texto):
    """'rh24bf', 'RH24-B-f', '24Bf' -> 'RH24Bf'; 'RH24B' -> 'RH24B'; no válida -> None."""
    m = _RE_CLAVE_RED.match(str(texto or "").strip())
    if not m:
        return None
    numero, cuenca, sub = m.groups()
    if sub and not cuenca:
        return None
    return "RH{:02d}{}{}".format(int(numero), (cuenca or "").upper(), (sub or "").lower())


def nivel_de_clave_red(clave):
    """'subcuenca', 'cuenca' o 'region' según el largo de la clave normalizada."""
    clave = normalizar_clave_red(clave)
    if not clave:
        return None
    return {6: "subcuenca", 5: "cuenca", 4: "region"}.get(len(clave))


def claves_red_de_texto(texto):
    """Texto libre del usuario ('RH24Bf, rh24be') -> (claves válidas sin repetir, fragmentos no válidos)."""
    validas, invalidas = [], []
    for parte in re.split(r"[,;\s]+", str(texto or "").strip()):
        if not parte:
            continue
        clave = normalizar_clave_red(parte)
        if clave and len(clave) >= 5:
            if clave not in validas:
                validas.append(clave)
        else:
            invalidas.append(parte)
    return validas, invalidas


def cuerpo_mapas(busc="", frase=False, punto=None, pagina=0, tamano=100, rectangulo=None):
    """
    Cuerpo JSON de una consulta al catálogo de mapas: por texto y, si se dan, por
    punto (lon, lat) o por rectángulo (lon_min, lat_min, lon_max, lat_max), que son
    las herramientas de marcador y de recuadro del mapa de la Biblioteca digital.
    """
    cuerpo = cuerpo_biblioteca(busc, pagina, tamano)
    cuerpo["tipoB"] = 1 if frase else 2
    if punto:
        cuerpo["point"] = "{:.6f}|{:.6f}".format(punto[0], punto[1])
    if rectangulo:
        x0, y0, x1, y1 = rectangulo
        minimo = 0.01                                   # el recuadro no puede ser un punto
        if x1 - x0 < minimo:
            x0, x1 = (x0 + x1 - minimo) / 2.0, (x0 + x1 + minimo) / 2.0
        if y1 - y0 < minimo:
            y0, y1 = (y0 + y1 - minimo) / 2.0, (y0 + y1 + minimo) / 2.0
        cuerpo["poligono"] = "{:.6f}|{:.6f}|{:.6f}|{:.6f}".format(x1, y1, x0, y0)   # NE y luego SO
    return cuerpo


def mapas_de_respuesta(datos):
    """
    Lista de mapas de una respuesta del catálogo.  La forma conocida es
    {"success": true, "list": {"mapas": [...]}}; se aceptan variantes cercanas
    (la lista directa, o bajo "mapas" o "list").  ValueError con un extracto de
    la respuesta si no se reconoce, para poder diagnosticarlo.
    """
    candidatos = []
    if isinstance(datos, dict):
        if datos.get("success") is False:
            raise ValueError("el catálogo de mapas de INEGI respondió que la consulta no fue válida")
        lista = datos.get("list")
        if isinstance(lista, dict):
            candidatos.append(lista.get("mapas"))
        candidatos += [datos.get("mapas"), lista]
    else:
        candidatos.append(datos)
    for candidato in candidatos:
        if isinstance(candidato, list):
            return [m for m in candidato if isinstance(m, dict)]
    raise ValueError("respuesta inesperada del catálogo de mapas de INEGI: {}".format(
        str(datos)[:160].replace("\n", " ")))


def _sin_acentos(texto):
    return (str(texto or "").lower().replace("á", "a").replace("é", "e").replace("í", "i")
            .replace("ó", "o").replace("ú", "u"))


def _texto_plano(texto):
    """Título sin etiquetas HTML (el catálogo a veces resalta la palabra buscada) ni espacios dobles."""
    limpio = re.sub(r"<[^>]{0,200}>", "", str(texto or ""))
    return re.sub(r"\s+", " ", limpio).strip()


_RE_NOMBRE_RED = {
    # «... Subcuenca hidrográfica RH24Bf R. Monterrey. Cuenca R. Bravo - San Juan. RH Bravo Conchos»
    "subcuenca": re.compile(r"Subcuenca\s+hidrogr[aá]fica\s+(?:RH\s?\d{2}[A-Z][a-z]\s+)?(.+?)\.\s*Cuenca\b",
                            re.IGNORECASE),
    # «Red hidrográfica edición 2.0. Cuenca R. Bravo - San Juan. Región H. Bravo Conchos»
    "cuenca": re.compile(r"\bCuenca\s+(.+?)\.\s*Regi[oó]n\b", re.IGNORECASE),
    # «Red hidrográfica edición 2.0. Región H. Bravo Conchos»
    "region": re.compile(r"\bRegi[oó]n\s+H\.\s*(.+?)\s*$", re.IGNORECASE),
}


def nombre_en_titulo_red(titulo, nivel):
    """Nombre de la subcuenca, cuenca o región que trae el título del producto ('' si no se reconoce)."""
    patron = _RE_NOMBRE_RED.get(nivel)
    m = patron.search(str(titulo or "")) if patron else None
    return re.sub(r"\s+", " ", m.group(1)).strip() if m else ""


def parsear_red_hidro(datos):
    """
    Respuesta del catálogo -> productos de la Red hidrográfica 1:50 000 que traen un ZIP:
    [{'clave', 'nivel', 'nombre', 'titulo', 'edicion', 'upc', 'datum', 'url', 'tam_txt', 'tam_mb'}, ...]
    ('nombre' es el de la subcuenca, cuenca o región, tomado del título: «R. Monterrey»).
    """
    productos = []
    for m in mapas_de_respuesta(datos):
        titulo = _texto_plano(m.get("titulo"))
        if "red hidrografica" not in _sin_acentos(titulo):
            continue
        clave = normalizar_clave_red(m.get("clave_carta"))
        if not clave:
            en_titulo = _RE_CLAVE_EN_TEXTO.search(titulo)
            clave = normalizar_clave_red(en_titulo.group(0)) if en_titulo else None
        nivel = nivel_de_clave_red(clave)
        if not nivel:
            continue
        elegido = None
        for f in m.get("formatos") or []:
            if not isinstance(f, dict):
                continue
            valor = url_de_formato(f)
            if not valor.lower().endswith(".zip"):
                continue
            es_shp = "SHP" in str(f.get("extension") or "").upper() or valor.lower().endswith("_s.zip")
            if elegido is None or (es_shp and not elegido[0]):
                elegido = (es_shp, f, valor)
        if elegido is None:
            continue
        _es_shp, f, valor = elegido
        tam_txt = ("%s %s" % (f.get("peso") or "", f.get("siglas") or "")).strip()
        productos.append({
            "clave": clave, "nivel": nivel, "nombre": nombre_en_titulo_red(titulo, nivel), "titulo": titulo,
            "edicion": _entero(m.get("edicion")), "upc": str(f.get("upc") or m.get("upc") or ""),
            "datum": str(m.get("datum") or "").strip(),
            "url": valor,
            "tam_txt": tam_txt, "tam_mb": tam_a_mb(tam_txt),
        })
    return productos


def url_subcuencas(rectangulo):
    """
    Consulta al servicio de mapas de INEGI (WFS): subcuencas que tocan el rectángulo
    geográfico (lon_min, lat_min, lon_max, lat_max).  Se piden sólo los atributos,
    sin la geometría, así que la respuesta ocupa unos cientos de bytes.
    """
    x0, y0, x1, y1 = rectangulo
    minimo = LADO_MINIMO_SUBCUENCAS
    if x1 - x0 < minimo:
        x0, x1 = (x0 + x1 - minimo) / 2.0, (x0 + x1 + minimo) / 2.0
    if y1 - y0 < minimo:
        y0, y1 = (y0 + y1 - minimo) / 2.0, (y0 + y1 + minimo) / 2.0
    return ("{}?service=WFS&version=1.0.0&request=GetFeature&typename={}&outputFormat=application/json"
            "&propertyName={}&BBOX={:.6f},{:.6f},{:.6f},{:.6f}".format(
                BASES["subcuencas"], CAPA_SUBCUENCAS, ",".join(CAMPOS_SUBCUENCAS), x0, y0, x1, y1))


def _numero(valor):
    try:
        return float(valor)
    except (TypeError, ValueError):
        return None


def parsear_subcuencas(datos):
    """
    Respuesta del servicio de subcuencas (GeoJSON) -> [{'clave', 'nombre', 'cve_cuenca',
    'cuenca', 'cve_rh', 'rh', 'area_km2'}, ...] sin repetir y en orden de clave.
    ValueError, con un extracto de la respuesta, si no es una colección de objetos.
    """
    objetos = datos.get("features") if isinstance(datos, dict) else None
    if not isinstance(objetos, list):
        raise ValueError("respuesta inesperada del servicio de subcuencas de INEGI: {}".format(
            str(datos)[:160].replace("\n", " ")))
    subcuencas = {}
    for objeto in objetos:
        propiedades = objeto.get("properties") if isinstance(objeto, dict) else None
        if not isinstance(propiedades, dict):
            continue
        p = {str(k).upper(): v for k, v in propiedades.items()}
        clave = normalizar_clave_red(p.get("CVE_SUBCUE"))
        if not clave or len(clave) != 6 or clave in subcuencas:
            continue
        subcuencas[clave] = {
            "clave": clave, "nombre": _texto_plano(p.get("SUBCUENCA")),
            "cve_cuenca": normalizar_clave_red(p.get("CVE_CUENCA")) or clave[:5],
            "cuenca": _texto_plano(p.get("CUENCA")),
            "cve_rh": normalizar_clave_red(p.get("CVE_RH")) or clave[:4], "rh": _texto_plano(p.get("RH")),
            "area_km2": _numero(p.get("AREA_KM2")),
        }
    return [subcuencas[clave] for clave in sorted(subcuencas)]


def describir_subcuenca(subcuenca):
    """'RH24Bf R. Monterrey' (o sólo la clave si el servicio no dio el nombre)."""
    return "{} {}".format(subcuenca["clave"], subcuenca.get("nombre") or "").strip()


def mensaje_de_excepcion_ogc(texto):
    """
    Los servicios de mapas avisan sus errores con un XML (ServiceExceptionReport) y
    estado 200: devuelve el mensaje que trae, o '' si el texto no es uno de esos.
    """
    m = re.search(r"<(?:\w+:)?ServiceException\b[^>]*>(.*?)</(?:\w+:)?ServiceException>", str(texto or ""),
                  re.DOTALL)
    return re.sub(r"\s+", " ", m.group(1)).strip()[:300] if m else ""


def capa_de_archivo_red(nombre_archivo, clave=""):
    """
    Nombre de capa y título para un SHP del ZIP: 'RH24Bf_hl.shp' -> ('red_hidrografica',
    'Red hidrográfica').  Lo que no se reconoce conserva el nombre del archivo.  En el ZIP
    de una cuenca cada archivo lleva la clave de su subcuenca, no la del producto.
    """
    base = nombre_archivo.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    base = base.rsplit(".", 1)[0]
    # primero la clave que trae el propio archivo (RH24Bc_to), luego la del producto
    resto = re.sub(r"^rh\d{2}[a-z]{0,2}(?=[_\-. ]|$)", "", base, flags=re.IGNORECASE)
    if resto == base and clave and base.lower().startswith(clave.lower()):
        resto = base[len(clave):]
    resto = resto.strip("_- .")
    if resto.lower() in CAPAS_RED:
        return CAPAS_RED[resto.lower()]
    limpio = re.sub(r"[^0-9a-z_]+", "_", (resto or base).lower()).strip("_") or "capa"
    return limpio, (resto or base)


# --------------------------------------------------------------------------
# Cartas topográficas 1:50 000 y 1:20 000 (tema «Topografía» del catálogo de mapas)
#
# INEGI publica por cada hoja 1:50 000 (clave G14C26) la imagen de la carta
# («Información Topográfica G14C26 Monterrey escala 1:50 000»: TIF, GIF y GeoPDF)
# y, aparte, el conjunto de datos vectoriales (SHP), cada uno en varias ediciones.
# Las cartas 1:20 000 (clave G14C26d) traen todo en un solo producto: PDF, GIF,
# TIF y SHP.  El buscador del catálogo con la clave de la hoja 1:50 000 devuelve
# también sus seis cartas 1:20 000.
# --------------------------------------------------------------------------
TEMA_TOPOGRAFIA = "186"
TEMA_HIDROGRAFIA = "196"
MODOS_TOPO = ("imagen", "vectorial")
ESCALAS_TOPO = ("50k", "20k")
DENOMINADOR_ESCALA = {"50k": 50000, "20k": 20000}
# formato -> (modo, preferencia dentro del modo)
FORMATOS_TOPO = {"TIF": ("imagen", 0), "GIF": ("imagen", 1), "GEOPDF": ("imagen", 2),
                 "PDF": ("imagen", 3), "SHP": ("vectorial", 0)}
RASTER_TOPO = ("TIF", "GIF")            # los que se cargan al proyecto como capa ráster
MAX_HOJAS_TOPO = 30                     # hojas 1:50 000 por búsqueda (una consulta al catálogo por hoja)
MAX_PAGINAS_TOPO = 3
_SUFIJOS_TOPO = (("_geo.pdf", "GEOPDF"), ("_t.zip", "TIF"), ("_g.zip", "GIF"),
                 ("_s.zip", "SHP"), (".pdf", "PDF"))
_ETIQUETAS_TOPO = {"TIF": "TIF", "TIFF": "TIF", "GEOTIFF": "TIF", "GIF": "GIF", "GEOPDF": "GEOPDF",
                   "PDF": "PDF", "SHP": "SHP", "SHAPE": "SHP", "SHAPEFILE": "SHP"}
_RE_CLAVE_CARTA_EN_TEXTO = re.compile(r"(?<![0-9A-Za-z])([A-Q]\d{2}[A-D][1-8][1-9][A-Fa-f]?)(?![0-9A-Za-z])")
_RE_ANIO = re.compile(r"(?<!\d)(19[4-9]\d|20[0-4]\d)(?!\d)")
_RE_SERIE = re.compile(r"\bserie\s+(VII|VI|IV|V|III|II|I)\b", re.IGNORECASE)
_SERIES = ("I", "II", "III", "IV", "V", "VI", "VII")


def _anio(texto):
    """Año más reciente escrito en el texto ('2023', 'Edición 2021', '2019-2021') o None."""
    hallados = _RE_ANIO.findall(str(texto if texto is not None else ""))
    return max(int(a) for a in hallados) if hallados else None


def _formato_topo(etiqueta, url):
    """Nombre del formato ('TIF', 'SHP'...) según la etiqueta del catálogo o el final de la liga."""
    nombre = _ETIQUETAS_TOPO.get(re.sub(r"[^A-Z0-9]", "", str(etiqueta or "").upper()))
    if nombre:
        return nombre
    bajo = url.lower().split("?", 1)[0]
    for sufijo, nombre in _SUFIJOS_TOPO:
        if bajo.endswith(sufijo):
            return nombre
    return ""


def _denominador(texto):
    """'1:50 000', '1:20,000' -> 50000, 20000; None si no se entiende."""
    m = re.search(r"1\s*:\s*([\d][\d\s.,]*)", str(texto or ""))
    if not m:
        return None
    digitos = re.sub(r"\D", "", m.group(1))
    return int(digitos) if digitos else None


def parsear_topo(datos):
    """
    Respuesta del catálogo -> productos de cartas topográficas 1:50 000 y 1:20 000:
    [{'clave' (en mayúsculas: G14C26, G14C26D), 'escala' ('50k' | '20k'), 'titulo',
      'edicion' (año o None), 'serie', 'upc', 'datum', 'entidad', 'orden',
      'formatos': [{'nombre', 'modo', 'url', 'archivo', 'tam_txt', 'tam_mb'}]}, ...]
    en el orden en que los devuelve el catálogo (edición más reciente primero).
    """
    productos = []
    for orden, m in enumerate(mapas_de_respuesta(datos)):
        titulo = _texto_plano(m.get("titulo"))
        if "topograf" not in _sin_acentos(titulo):
            continue
        clave = claves.normalizar_clave_carta(m.get("clave_carta"))
        if not clave:
            en_titulo = _RE_CLAVE_CARTA_EN_TEXTO.search(titulo)
            clave = claves.normalizar_clave_carta(en_titulo.group(1)) if en_titulo else None
        escala = claves.escala_de_clave(clave) if clave else None
        if escala not in ESCALAS_TOPO:
            continue
        declarada = _denominador(m.get("escala"))
        if declarada and declarada != DENOMINADOR_ESCALA[escala]:
            continue                                    # misma clave, producto de otra escala
        formatos, vistos, upc = [], set(), ""
        for f in m.get("formatos") or []:
            url = url_de_formato(f)
            if not url:
                continue
            nombre = _formato_topo(f.get("extension"), url)
            if nombre not in FORMATOS_TOPO or nombre in vistos:
                continue
            vistos.add(nombre)
            tam_txt = ("%s %s" % (f.get("peso") or "", f.get("siglas") or "")).strip()
            archivo = url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
            upc = upc or re.sub(r"\D", "", str(f.get("upc") or ""))
            formatos.append({"nombre": nombre, "modo": FORMATOS_TOPO[nombre][0], "url": url,
                             "archivo": archivo, "tam_txt": tam_txt, "tam_mb": tam_a_mb(tam_txt)})
        if not formatos:
            continue
        if not upc:
            en_ficha = re.search(r"upc=(\d{6,})", str(m.get("url") or ""))
            en_archivo = re.match(r"(\d{9,})", formatos[0]["archivo"])
            upc = en_ficha.group(1) if en_ficha else (en_archivo.group(1) if en_archivo else "")
        serie = str(m.get("serie") or "").strip()
        if serie.upper() not in _SERIES:
            en_titulo = _RE_SERIE.search(titulo)
            serie = en_titulo.group(1) if en_titulo else ""
        productos.append({
            "clave": clave, "escala": escala, "titulo": titulo,
            "edicion": _anio(m.get("edicion")) or _anio(m.get("serie")) or _anio(titulo),
            "serie": serie.upper(), "upc": upc, "datum": str(m.get("datum") or "").strip(),
            "entidad": str(m.get("entidad") or "").strip(), "formatos": formatos, "orden": orden,
        })
    return productos


def opciones_topo(productos, clave, modo):
    """
    Archivos descargables de UNA carta para el modo pedido ('imagen' o 'vectorial'),
    del mejor al peor, como [(producto, formato), ...].

    Imagen: primero lo que QGIS carga como ráster (TIF y, si no, GIF) de la edición
    más reciente; al final GeoPDF y PDF, que sólo se guardan.  Vectorial: el SHP de
    la edición más reciente.  A igualdad se respeta el orden del catálogo.
    """
    clave = str(clave or "").upper()
    opciones = []
    for p in productos:
        if p["clave"] != clave:
            continue
        for f in p["formatos"]:
            if f["modo"] != modo:
                continue
            se_carga = 0 if (modo == "vectorial" or f["nombre"] in RASTER_TOPO) else 1
            opciones.append((se_carga, -(p.get("edicion") or 0), p.get("orden", 0),
                             FORMATOS_TOPO[f["nombre"]][1], len(opciones), p, f))
    opciones.sort(key=lambda o: o[:5])
    return [(o[5], o[6]) for o in opciones]


def etiqueta_edicion_topo(producto):
    """Texto corto de la edición para la tabla: '2023', 'serie III' o ''."""
    if producto.get("edicion"):
        return str(producto["edicion"])
    if producto.get("serie"):
        return "serie " + producto["serie"]
    return ""


def capa_de_archivo_topo(nombre_archivo, clave=""):
    """
    Nombre de capa para un SHP de un conjunto topográfico: el del archivo, en
    minúsculas y sin la clave de la carta, para que al reunir varias cartas los
    rasgos del mismo tipo queden en una sola capa ('G14C26_curva_nivel_l.shp' y
    'curva_nivel_l.shp' -> 'curva_nivel_l').
    """
    base = nombre_archivo.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].rsplit(".", 1)[0]
    base = _sin_acentos(base).replace("ñ", "n").replace("ü", "u")
    clave = str(clave or "").lower()
    quitar = [clave]
    if len(clave) > 6:
        quitar.append(clave[:6])                         # la hoja 1:50 000 de una carta 1:20 000
    resto = base
    for texto in quitar:
        if not texto:
            continue
        resto = re.sub(r"(^|[_\-. ])" + re.escape(texto) + r"(?=$|[_\-. ])", r"\1", resto)
    limpio = re.sub(r"[^0-9a-z_]+", "_", resto)
    limpio = re.sub(r"_+", "_", limpio).strip("_")
    if not limpio:
        limpio = re.sub(r"[^0-9a-z_]+", "_", base).strip("_") or "capa"
    if limpio[0].isdigit():
        limpio = "c_" + limpio
    return limpio
