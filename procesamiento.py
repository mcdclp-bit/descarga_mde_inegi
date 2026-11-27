# -*- coding: utf-8 -*-
"""
Proceso local de los archivos descargados: descompresión segura, localización
del ráster dentro del ZIP, conversión a GeoTIFF, mosaico, recorte y
reproyección.  Usa GDAL (el que trae QGIS).
"""

import contextlib
import logging
import os
import re
import shutil
import zipfile

from collections import OrderedDict

from osgeo import gdal, ogr, osr

from . import claves

_LOG = logging.getLogger(__name__)


class ErrorProceso(Exception):
    """Falla al procesar un archivo descargado."""


# extensión -> prioridad (menor = preferida) al buscar el ráster dentro del ZIP
_PRIORIDAD_EXT = {".tif": 0, ".tiff": 0, ".bil": 1, ".img": 3, ".flt": 3,
                  ".asc": 3, ".grd": 3, ".xyz": 4, ".txt": 5}
_PRIORIDAD_AIG = 2                        # carpeta de ESRI Grid (hdr.adf)
_SOSPECHOSOS = ("sombr", "hillsh", "shade", "preview", "vista", "thumb", "browse")
_INVALIDOS_WIN = re.compile(r'[<>:"|?*\x00-\x1f]')
MIN_PIXELES = 100                         # un MDE real tiene millones de celdas


# --------------------------------------------------------------------------
# Utilerías GDAL
# --------------------------------------------------------------------------
@contextlib.contextmanager
def modo_gdal_clasico():
    """
    Mientras dure el bloque, y sólo en este hilo, GDAL/OGR/OSR quedan en su modo
    clásico de errores: las funciones devuelven None o un código en vez de lanzar
    excepciones.  QGIS 3.44 y QGIS 4 arrancan con las excepciones de GDAL
    activadas (las pide su complemento de Procesos) y QGIS 3.34 no; con esto el
    complemento trabaja igual en todos, sin cambiarle nada al resto de QGIS.  Con
    versiones de GDAL que no permiten fijarlo por hilo (anteriores a 3.7) no hace
    nada: el código de este módulo funciona en cualquiera de los dos modos.
    """
    activos = []
    try:
        for modulo in (gdal, ogr, osr):
            clase = getattr(modulo, "ExceptionMgr", None)
            if clase is None or not hasattr(modulo, "_SetExceptionsLocal"):
                continue
            gestor = clase(useExceptions=False)
            try:
                gestor.__enter__()
            except Exception:                  # noqa: BLE001 - se sigue en el modo que haya
                _LOG.debug("GDAL no dejó fijar su modo de errores en este hilo", exc_info=True)
                _restablecer(gestor)           # el hilo queda como estaba
                continue
            activos.append(gestor)
        yield
    finally:
        for gestor in reversed(activos):
            _restablecer(gestor)


def _restablecer(gestor):
    """Devuelve al hilo el modo de errores de GDAL que tenía; si no se puede, sólo se anota."""
    try:
        gestor.__exit__(None, None, None)
    except Exception:                          # noqa: BLE001 - no debe interrumpir el trabajo
        _LOG.debug("GDAL no dejó restablecer su modo de errores en este hilo", exc_info=True)


def _borrar_virtual(ruta):
    """Borra un archivo de /vsimem; que no exista no es un error (con excepciones activadas, Unlink lanza)."""
    try:
        gdal.Unlink(ruta)
    except RuntimeError:
        pass


def _abrir(ruta):
    """gdal.Open() silencioso; None si no se puede abrir."""
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        try:
            return gdal.Open(ruta)
        except RuntimeError:              # por si alguien activó gdal.UseExceptions()
            return None
    finally:
        gdal.PopErrorHandler()


def _retrollamada(progreso):
    """Adapta progreso(fracción) -> bool a la retrollamada de GDAL."""
    if progreso is None:
        return None

    def _cb(fraccion, _mensaje, _datos):
        try:
            return 0 if progreso(float(fraccion)) is False else 1
        except Exception:                 # nunca propagar a GDAL
            return 1
    return _cb


def _ejecutar(funcion, *args, **kwargs):
    """Llama a una utilería de GDAL y convierte cualquier falla en ErrorProceso."""
    gdal.ErrorReset()
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        try:
            resultado = funcion(*args, **kwargs)
        except RuntimeError as e:
            raise ErrorProceso(str(e))
    finally:
        gdal.PopErrorHandler()
    if resultado is None:
        raise ErrorProceso(gdal.GetLastErrorMsg() or "GDAL no pudo completar la operación")
    return resultado


def opciones_gtiff(tipo_gdal):
    """Opciones de creación: GeoTIFF comprimido sin pérdida y por bloques."""
    flotante = tipo_gdal in (gdal.GDT_Float32, gdal.GDT_Float64)
    return ["COMPRESS=DEFLATE", "PREDICTOR={}".format(3 if flotante else 2),
            "TILED=YES", "BIGTIFF=IF_SAFER"]


def raster_valido(ruta):
    if not ruta or not os.path.exists(ruta):
        return False
    ds = _abrir(ruta)
    return bool(ds is not None and ds.RasterCount >= 1 and
                ds.RasterXSize > 0 and ds.RasterYSize > 0)


def info_raster(ruta):
    """Resumen de un ráster para la bitácora."""
    ds = _abrir(ruta)
    if ds is None:
        raise ErrorProceso("No se pudo abrir {}".format(ruta))
    gt = ds.GetGeoTransform()
    banda = ds.GetRasterBand(1)
    srs = osr.SpatialReference()
    nombre_srs, epsg = "sin SRC", None
    if ds.GetProjection():
        srs.ImportFromWkt(ds.GetProjection())
        nombre_srs = srs.GetName() or "SRC desconocido"
        try:
            srs.AutoIdentifyEPSG()
        except RuntimeError:
            pass
        codigo = srs.GetAuthorityCode(None)
        epsg = int(codigo) if codigo and str(codigo).isdigit() else None
    return {"ancho": ds.RasterXSize, "alto": ds.RasterYSize,
            "res_x": abs(gt[1]), "res_y": abs(gt[5]), "srs": nombre_srs, "epsg": epsg,
            "tipo": gdal.GetDataTypeName(banda.DataType), "nodata": banda.GetNoDataValue()}


def ruta_normal(ruta):
    """La ruta de un archivo escrita siempre igual, para compararla con otras."""
    return os.path.normcase(os.path.abspath(str(ruta)))


def ruta_libre(ruta, en_uso=()):
    """
    Devuelve una ruta en la que sí se puede escribir.  Si el archivo existe y no se
    puede borrar (Windows no deja borrar lo que QGIS tiene abierto), o es uno de los
    'en_uso' (archivos de las capas cargadas en el proyecto, pasados por
    ruta_normal), se le agrega un consecutivo: lo que está cargado no se pisa.
    """
    base, ext = os.path.splitext(ruta)
    candidato, n = ruta, 1
    while os.path.exists(candidato):
        if ruta_normal(candidato) not in en_uso:
            try:
                os.remove(candidato)
                for extra in (".aux.xml", ".ovr"):
                    if os.path.exists(candidato + extra):
                        os.remove(candidato + extra)
                break
            except OSError:
                pass
        n += 1
        candidato = "{}_{}{}".format(base, n, ext)
    return candidato


def limpiar_carpeta(carpeta):
    shutil.rmtree(carpeta, ignore_errors=True)


# --------------------------------------------------------------------------
# Archivos descargados
# --------------------------------------------------------------------------
def es_zip(ruta):
    try:
        return zipfile.is_zipfile(ruta)
    except OSError:
        return False


def es_tiff(ruta):
    try:
        with open(ruta, "rb") as f:
            cabecera = f.read(4)
    except OSError:
        return False
    return cabecera in (b"II*\x00", b"MM\x00*", b"II+\x00", b"MM\x00+")


def es_pdf(ruta):
    try:
        with open(ruta, "rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def extracto_de_texto(ruta, largo=300):
    """Primeros caracteres legibles de un archivo (para mostrar errores del servidor)."""
    try:
        with open(ruta, "rb") as f:
            datos = f.read(4096)
    except OSError:
        return ""
    texto = datos.decode("utf-8", "replace")
    texto = re.sub(r"<[^>]+>", " ", texto)
    texto = re.sub(r"\s+", " ", texto).strip()
    return texto[:largo]


def listado_zip(ruta_zip, maximo=12):
    """Nombres de los archivos de un ZIP, para explicar por qué no sirvió."""
    try:
        with zipfile.ZipFile(ruta_zip) as z:
            nombres = [m.filename.replace("\\", "/") for m in z.infolist()
                       if not m.filename.endswith("/")]
    except (zipfile.BadZipFile, OSError, RuntimeError):
        return ""
    texto = ", ".join(nombres[:maximo])
    if len(nombres) > maximo:
        texto += " … ({} archivos en total)".format(len(nombres))
    return texto


def _nombre_en_zip(miembro):
    """
    Nombre de un archivo del ZIP.  Si no está marcado como UTF-8, Python lo lee como
    CP437 y los acentos salen cambiados («Edici≤n»): varios ZIP de INEGI los guardan
    en UTF-8 sin marca o en Latin-1, así que se recupera el texto original.
    """
    nombre = miembro.filename
    if miembro.flag_bits & 0x800 or all(ord(c) < 128 for c in nombre):
        return nombre
    try:
        crudo = nombre.encode("cp437")
    except UnicodeEncodeError:
        return nombre
    for codificacion in ("utf-8", "cp1252", "latin-1"):
        try:
            return crudo.decode(codificacion)
        except UnicodeDecodeError:
            continue
    return nombre


def extraer_zip(ruta_zip, destino, _nivel=0):
    """
    Descomprime de forma segura: normaliza separadores ('\\' en algunos ZIP de
    INEGI), ignora rutas absolutas o con '..' y descomprime ZIP anidados.
    Devuelve la lista de archivos extraídos.
    """
    os.makedirs(destino, exist_ok=True)
    base = os.path.realpath(destino)
    extraidos = []
    try:
        with zipfile.ZipFile(ruta_zip) as z:
            for miembro in z.infolist():
                nombre = _nombre_en_zip(miembro).replace("\\", "/")
                if nombre.endswith("/"):
                    continue
                partes = []
                for p in nombre.split("/"):
                    p = _INVALIDOS_WIN.sub("_", p).strip()
                    if p in ("", ".", ".."):
                        continue
                    partes.append(p)
                if not partes:
                    continue
                ruta = os.path.realpath(os.path.join(base, *partes))
                if not ruta.startswith(base + os.sep):
                    continue
                os.makedirs(os.path.dirname(ruta), exist_ok=True)
                with z.open(miembro) as origen, open(ruta, "wb") as salida:
                    shutil.copyfileobj(origen, salida, 1024 * 1024)
                extraidos.append(ruta)
    except (zipfile.BadZipFile, OSError, RuntimeError) as e:
        raise ErrorProceso("No se pudo descomprimir {}: {}".format(os.path.basename(ruta_zip), e))
    if _nivel < 2:
        for ruta in list(extraidos):
            if ruta.lower().endswith(".zip") and es_zip(ruta):
                extraidos += extraer_zip(ruta, ruta[:-4] + "_zip", _nivel + 1)
                try:
                    os.remove(ruta)
                    extraidos.remove(ruta)
                except (OSError, ValueError):
                    pass
    return extraidos


def elegir_raster(directorio):
    """
    Localiza el modelo de elevación dentro de una carpeta descomprimida, sin
    suponer una estructura fija: GeoTIFF, BIL, ESRI Grid (carpeta con hdr.adf),
    ASCII/XYZ...  Devuelve la ruta que GDAL puede abrir, o None.
    """
    candidatos = []
    for raiz, _dirs, archivos in os.walk(directorio):
        if any(a.lower() == "hdr.adf" for a in archivos):
            candidatos.append((_PRIORIDAD_AIG, raiz))
        for a in archivos:
            ext = os.path.splitext(a)[1].lower()
            if ext in _PRIORIDAD_EXT:
                candidatos.append((_PRIORIDAD_EXT[ext], os.path.join(raiz, a)))
    evaluados = []
    for prioridad, ruta in candidatos:
        ds = _abrir(ruta)
        if ds is None or ds.RasterCount < 1:
            continue
        pixeles = ds.RasterXSize * ds.RasterYSize
        if pixeles < MIN_PIXELES:
            continue
        banda = ds.GetRasterBand(1)
        nombre = os.path.basename(ruta).lower()
        no_es_mde = ((ds.RasterCount >= 3 and banda.DataType == gdal.GDT_Byte) or
                     any(t in nombre for t in _SOSPECHOSOS))
        es_byte = banda.DataType == gdal.GDT_Byte
        evaluados.append((no_es_mde, es_byte, prioridad, -pixeles, ruta))
        ds = None
    if not evaluados:
        return None
    evaluados.sort()
    return evaluados[0][4]


def detectar_nodata(ds):
    """
    (valor, inferido).  Si el archivo no declara valor nulo se infiere cuando el
    mínimo o el máximo son imposibles como elevación en México (-10 m a 5 636 m).
    """
    banda = ds.GetRasterBand(1)
    declarado = banda.GetNoDataValue()
    if declarado is not None:
        return declarado, False
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        try:
            minimo, maximo = banda.ComputeRasterMinMax(False)
        except RuntimeError:
            return None, False
    finally:
        gdal.PopErrorHandler()
    if minimo is None or maximo is None:
        return None, False
    if minimo <= -500:
        return minimo, True
    if maximo >= 9000:
        return maximo, True
    return None, False


def epsg_utm_mexico(zona, datum=""):
    """
    EPSG de la proyección UTM oficial en México para la zona dada:
    ITRF92 (4484-4489) si el producto declara ese datum; si no, ITRF2008
    (6366-6371).  Fuera de las zonas 11-16 se usa WGS 84 / UTM.
    """
    zona = int(zona)
    if 11 <= zona <= 16:
        if "92" in str(datum or ""):
            return 4484 + (zona - 11)
        return 6366 + (zona - 11)
    return 32600 + zona


def _zona_utm_sin_epsg(wkt):
    """
    Zona (11 a 16) si el SRC es una UTM norte sobre GRS80/WGS84 que no trae
    código EPSG; None en cualquier otro caso (incluido cuando sí trae código).
    """
    srs = osr.SpatialReference()
    try:
        if srs.ImportFromWkt(wkt) != 0:
            return None
        if not srs.IsProjected() or srs.GetAuthorityCode(None):
            return None
        zona = srs.GetUTMZone()
        if not 11 <= zona <= 16:
            return None
        if abs(srs.GetSemiMajor() - 6378137.0) > 0.5:
            return None
        if abs(srs.GetInvFlattening() - 298.2572) > 0.001:
            return None
        return zona
    except RuntimeError:
        return None


def normalizar_carta(origen, destino, zona=None, datum="", progreso=None):
    """
    Convierte el ráster de una carta a GeoTIFF comprimido de una banda.  Si el
    archivo no trae sistema de referencia se le asigna la UTM de la carta, y si
    no declara valor nulo se infiere.  Devuelve un dict con lo que se hizo.
    """
    ds = _abrir(origen)
    if ds is None:
        raise ErrorProceso("GDAL no pudo abrir {}".format(origen))
    gt = ds.GetGeoTransform(can_return_null=True)
    if gt is None:
        raise ErrorProceso("El archivo {} no está georreferenciado".format(os.path.basename(origen)))
    banda = ds.GetRasterBand(1)
    opciones = {"format": "GTiff", "bandList": [1],
                "creationOptions": opciones_gtiff(banda.DataType),
                "callback": _retrollamada(progreso)}
    hecho = {"epsg_asignado": None, "motivo_epsg": "", "nodata": None, "nodata_inferido": False}
    if not ds.GetProjection():
        hecho["motivo_epsg"] = "el archivo no traía SRC"
        if abs(gt[0]) > 1000 and zona:
            hecho["epsg_asignado"] = epsg_utm_mexico(zona, datum)
        elif abs(gt[0]) <= 180 and abs(gt[3]) <= 90:
            hecho["epsg_asignado"] = 4326
    else:
        # SRC sin código EPSG (típico de los .prj de ESRI): si es una UTM mexicana
        # sobre GRS80/WGS84 se etiqueta con el código oficial; no se reproyecta nada.
        zona_utm = _zona_utm_sin_epsg(ds.GetProjection())
        if zona_utm:
            hecho["epsg_asignado"] = epsg_utm_mexico(zona_utm, datum)
            hecho["motivo_epsg"] = "el SRC del archivo no tenía código EPSG"
    if hecho["epsg_asignado"]:
        opciones["outputSRS"] = "EPSG:{}".format(hecho["epsg_asignado"])
    nodata, inferido = detectar_nodata(ds)
    if nodata is not None:
        opciones["noData"] = nodata
        hecho["nodata"], hecho["nodata_inferido"] = nodata, inferido
    salida = _ejecutar(gdal.Translate, destino, ds, **opciones)
    salida.FlushCache()
    salida = None
    ds = None
    return hecho


# --------------------------------------------------------------------------
# Imagen de las cartas topográficas
# --------------------------------------------------------------------------
_EXT_IMAGEN = {".tif": 0, ".tiff": 0, ".gif": 1, ".png": 2, ".jpg": 2, ".jpeg": 2,
               ".jp2": 2, ".sid": 3, ".ecw": 3, ".img": 3}


def _georreferenciado(ds):
    gt = ds.GetGeoTransform(can_return_null=True)
    return gt is not None and tuple(gt) != (0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def elegir_imagen(directorio):
    """
    Imagen de la carta dentro de una carpeta descomprimida.  Entre los archivos
    que GDAL abre se prefiere uno georreferenciado, luego TIF sobre GIF y los
    demás, y el de más píxeles (los ZIP suelen traer también vistas previas).
    Devuelve la ruta o None.
    """
    evaluados = []
    for raiz, _dirs, archivos in os.walk(directorio):
        for a in archivos:
            ext = os.path.splitext(a)[1].lower()
            if ext not in _EXT_IMAGEN:
                continue
            ruta = os.path.join(raiz, a)
            ds = _abrir(ruta)
            if ds is None or ds.RasterCount < 1:
                continue
            pixeles = ds.RasterXSize * ds.RasterYSize
            if pixeles >= MIN_PIXELES:
                evaluados.append((0 if _georreferenciado(ds) else 1, _EXT_IMAGEN[ext], -pixeles, ruta))
            ds = None
    if not evaluados:
        return None
    evaluados.sort()
    return evaluados[0][3]


def epsg_utm_por_datum(zona, datum):
    """
    EPSG de la proyección UTM de esa zona para el datum que declara el catálogo de
    INEGI ('ITRF08 época 2010.0', 'ITRF92 ÉPOCA 1988.0', 'NAD27', 'WGS84').  None
    si el datum no se reconoce: asignar uno equivocado desplazaría la carta.
    """
    texto = re.sub(r"[^A-Z0-9]", "", str(datum or "").upper())
    try:
        zona = int(zona)
    except (TypeError, ValueError):
        return None
    if not 1 <= zona <= 60:
        return None
    if "WGS84" in texto:
        return 32600 + zona
    if not 11 <= zona <= 16:
        return None
    if "NAD27" in texto or "NORTEAMERICANO1927" in texto:
        return 26700 + zona
    if "ITRF92" in texto:
        return 4484 + (zona - 11)
    if "ITRF08" in texto or "ITRF2008" in texto:
        return 6366 + (zona - 11)
    return None


def preparar_imagen(ruta, zona=None, datum=""):
    """
    Revisa la imagen de una carta y la deja lista para cargarse.  Si trae
    coordenadas pero no sistema de referencia (TIF o GIF con archivo de mundo) se
    crea a su lado un VRT que le asigna la UTM de la carta con el datum que declara
    el catálogo; el archivo original no se toca.

    Devuelve (ruta que conviene cargar, info) con info = {'georreferenciada',
    'srs', 'epsg_asignado', 'ancho', 'alto', 'bandas'}.
    """
    ds = _abrir(ruta)
    if ds is None:
        raise ErrorProceso("GDAL no pudo abrir {}".format(os.path.basename(ruta)))
    info = {"georreferenciada": _georreferenciado(ds), "srs": "", "epsg_asignado": None,
            "ancho": ds.RasterXSize, "alto": ds.RasterYSize, "bandas": ds.RasterCount}
    if ds.GetProjection():
        srs = osr.SpatialReference()
        srs.ImportFromWkt(ds.GetProjection())
        info["srs"] = srs.GetName() or "SRC sin nombre"
        return ruta, info
    if not info["georreferenciada"]:
        return ruta, info
    gt = ds.GetGeoTransform()
    epsg = None
    if abs(gt[0]) > 1000 and zona:
        epsg = epsg_utm_por_datum(zona, datum)
    elif abs(gt[0]) <= 180 and abs(gt[3]) <= 90:
        epsg = 4326
    if not epsg:
        return ruta, info
    ruta_vrt = os.path.splitext(ruta)[0] + "_georef.vrt"
    salida = _ejecutar(gdal.Translate, ruta_vrt, ds, format="VRT", outputSRS="EPSG:{}".format(epsg))
    salida.FlushCache()
    salida = None
    ds = None
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    info["srs"] = srs.GetName() or "EPSG:{}".format(epsg)
    info["epsg_asignado"] = epsg
    return ruta_vrt, info


# --------------------------------------------------------------------------
# Mosaico, recorte y reproyección
# --------------------------------------------------------------------------
def _srs_de_wkt(wkt):
    if not wkt:
        return None
    srs = osr.SpatialReference()
    srs.ImportFromWkt(wkt)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return srs


def bbox_geo_a_srs(bbox, srs):
    """Transforma un rectángulo geográfico (grados) al SRC dado; devuelve su envolvente."""
    xmin, ymin, xmax, ymax = bbox
    geo = osr.SpatialReference()
    geo.ImportFromEPSG(4326)
    geo.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    transformacion = osr.CoordinateTransformation(geo, srs)
    n = 12
    xs, ys = [], []
    for k in range(n + 1):
        t = k / float(n)
        for lon, lat in ((xmin + t * (xmax - xmin), ymin), (xmin + t * (xmax - xmin), ymax),
                         (xmin, ymin + t * (ymax - ymin)), (xmax, ymin + t * (ymax - ymin))):
            x, y, _z = transformacion.TransformPoint(lon, lat)
            xs.append(x)
            ys.append(y)
    return min(xs), min(ys), max(xs), max(ys)


def _tipo_comun(tipos):
    """Tipo de dato capaz de representar a todos los de la lista."""
    tipos = set(tipos)
    if len(tipos) == 1:
        return tipos.pop()
    if gdal.GDT_Float64 in tipos:
        return gdal.GDT_Float64
    if tipos & {gdal.GDT_Float32, gdal.GDT_Int32, gdal.GDT_UInt32}:
        return gdal.GDT_Float32 if gdal.GDT_Float32 in tipos else gdal.GDT_Float64
    if gdal.GDT_UInt16 in tipos:
        return gdal.GDT_Int32
    return gdal.GDT_Int16


def mosaico(rutas, salida, bbox_geo=None, progreso=None):
    """
    Une varios GeoTIFF en uno solo y, si se da 'bbox_geo' (lon/lat), lo recorta
    a ese rectángulo.  Si las cartas están en zonas UTM distintas se reproyectan
    a la zona de la mayoría.  Devuelve True si se aplicó el recorte.
    """
    elementos = []
    for ruta in rutas:
        ds = _abrir(ruta)
        if ds is None:
            continue
        elementos.append({"ruta": ruta, "srs": _srs_de_wkt(ds.GetProjection()),
                          "gt": ds.GetGeoTransform(),
                          "tipo": ds.GetRasterBand(1).DataType,
                          "nodata": ds.GetRasterBand(1).GetNoDataValue()})
        ds = None
    if not elementos:
        raise ErrorProceso("No hay rásters válidos para formar el mosaico")

    grupos = []
    for e in elementos:
        for g in grupos:
            mismo = (g["srs"] is None and e["srs"] is None) or (
                g["srs"] is not None and e["srs"] is not None and g["srs"].IsSame(e["srs"]))
            if mismo:
                g["elementos"].append(e)
                break
        else:
            grupos.append({"srs": e["srs"], "elementos": [e]})
    grupos.sort(key=lambda g: -len(g["elementos"]))
    referencia = grupos[0]["srs"]
    limites = bbox_geo_a_srs(bbox_geo, referencia) if (bbox_geo and referencia) else None
    tipo = _tipo_comun([e["tipo"] for e in elementos])
    creacion = opciones_gtiff(tipo)
    recortado = False

    if len(grupos) == 1:
        prefijo = "/vsimem/mde_inegi_{}_{}".format(os.getpid(), abs(hash(salida)))
        ruta_vrt = prefijo + ".vrt"
        auxiliares = []
        fuentes = []
        try:
            # gdalbuildvrt descarta las fuentes cuyo tipo de dato difiere del de la
            # primera: se envuelven en un VRT que las presenta con el tipo común.
            for k, e in enumerate(elementos):
                if e["tipo"] == tipo:
                    fuentes.append(e["ruta"])
                    continue
                envoltorio = "{}_f{}.vrt".format(prefijo, k)
                _ejecutar(gdal.Translate, envoltorio, e["ruta"], format="VRT", outputType=tipo)
                auxiliares.append(envoltorio)
                fuentes.append(envoltorio)
            vrt = _ejecutar(gdal.BuildVRT, ruta_vrt, fuentes, resolution="highest")
            opciones = {"format": "GTiff", "creationOptions": creacion,
                        "callback": _retrollamada(progreso)}
            if limites:
                gt = vrt.GetGeoTransform()
                ext = (gt[0], gt[3] + gt[5] * vrt.RasterYSize,
                       gt[0] + gt[1] * vrt.RasterXSize, gt[3])
                x0, y0 = max(limites[0], ext[0]), max(limites[1], ext[1])
                x1, y1 = min(limites[2], ext[2]), min(limites[3], ext[3])
                if x1 - x0 >= abs(gt[1]) and y1 - y0 >= abs(gt[5]):
                    if (x0, y0, x1, y1) != ext:
                        opciones["projWin"] = [x0, y1, x1, y0]
                        recortado = True
            resultado = _ejecutar(gdal.Translate, salida, vrt, **opciones)
            resultado.FlushCache()
            resultado = None
        finally:
            vrt = None
            for auxiliar in [ruta_vrt] + auxiliares:
                _borrar_virtual(auxiliar)
    else:
        res = min(abs(e["gt"][1]) for e in grupos[0]["elementos"])
        opciones = {"format": "GTiff", "dstSRS": referencia.ExportToWkt(),
                    "xRes": res, "yRes": res, "resampleAlg": "bilinear",
                    "outputType": tipo,
                    "creationOptions": creacion, "multithread": True,
                    "callback": _retrollamada(progreso)}
        if elementos[0]["nodata"] is not None:
            opciones["dstNodata"] = elementos[0]["nodata"]
        if limites:
            opciones["outputBounds"] = limites
            recortado = True
        resultado = _ejecutar(gdal.Warp, salida, [e["ruta"] for e in elementos], **opciones)
        resultado.FlushCache()
        resultado = None
    return recortado


def reproyectar(origen, salida, epsg, res, progreso=None):
    """Reproyecta (bilineal) a 'EPSG:epsg' con tamaño de celda 'res' en metros."""
    ds = _abrir(origen)
    if ds is None:
        raise ErrorProceso("No se pudo abrir {}".format(origen))
    banda = ds.GetRasterBand(1)
    nodata = banda.GetNoDataValue()
    if nodata is None:
        nodata = -32768 if banda.DataType in (gdal.GDT_Int16, gdal.GDT_Int32) else -9999
    opciones = {"format": "GTiff", "dstSRS": "EPSG:{}".format(int(epsg)),
                "xRes": res, "yRes": res, "targetAlignedPixels": True,
                "resampleAlg": "bilinear", "dstNodata": nodata,
                "creationOptions": opciones_gtiff(banda.DataType),
                "multithread": True, "callback": _retrollamada(progreso)}
    resultado = _ejecutar(gdal.Warp, salida, ds, **opciones)
    resultado.FlushCache()
    resultado = None
    ds = None


# --------------------------------------------------------------------------
# Capas vectoriales (red hidrográfica y conjuntos de datos topográficos)
# --------------------------------------------------------------------------
def archivos_shp(directorio):
    """Rutas de los .shp que hay en una carpeta (también en subcarpetas), ordenadas."""
    rutas = []
    for raiz, _dirs, archivos in os.walk(directorio):
        for a in archivos:
            if a.lower().endswith(".shp"):
                rutas.append(os.path.join(raiz, a))
    return sorted(rutas)


def _clase_geometria(tipo):
    plano = ogr.GT_Flatten(tipo)
    if plano in (ogr.wkbPoint, ogr.wkbMultiPoint):
        return "punto"
    if plano in (ogr.wkbLineString, ogr.wkbMultiLineString):
        return "linea"
    if plano in (ogr.wkbPolygon, ogr.wkbMultiPolygon):
        return "poligono"
    return "otro"


def _tipo_coleccion(tipo):
    """Punto/línea/polígono -> su variante múltiple (conserva Z y M)."""
    if ogr.GT_Flatten(tipo) in (ogr.wkbPoint, ogr.wkbLineString, ogr.wkbPolygon):
        return ogr.GT_GetCollection(tipo)
    return tipo


def codificacion_shp(ruta):
    """
    Codificación de los textos de un SHP cuando el archivo no la declara (sin
    .cpg y sin marca en el .dbf, como muchos de INEGI): 'ISO-8859-1' si hay
    acentos que no son UTF-8 válido, 'UTF-8' si lo son, None si el archivo sí la
    declara o no hay nada que decidir.
    """
    base = os.path.splitext(ruta)[0]
    if not ruta.lower().endswith(".shp"):
        return None
    carpeta, nombre = os.path.split(base)
    hermanos = {a.lower(): a for a in os.listdir(carpeta or ".")}
    if (nombre + ".cpg").lower() in hermanos:
        return None
    dbf = hermanos.get((nombre + ".dbf").lower())
    if not dbf:
        return None
    try:
        with open(os.path.join(carpeta, dbf), "rb") as f:
            datos = f.read(4 * 1024 * 1024)
    except OSError:
        return None
    if len(datos) < 32 or datos[29] != 0:          # el .dbf trae su marca de idioma
        return None
    cuerpo = datos[32:]
    if not any(b >= 0x80 for b in cuerpo):
        return None
    try:
        cuerpo.decode("utf-8")
        return "UTF-8"
    except UnicodeDecodeError as e:
        return "UTF-8" if e.start >= len(cuerpo) - 4 else "ISO-8859-1"


def _abrir_vector(ruta):
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        try:
            codificacion = codificacion_shp(ruta)
            if codificacion:
                return gdal.OpenEx(ruta, gdal.OF_VECTOR, open_options=["ENCODING=" + codificacion])
            return gdal.OpenEx(ruta, gdal.OF_VECTOR)
        except (RuntimeError, OSError):
            return None
    finally:
        gdal.PopErrorHandler()


def hay_objetos_en(rutas, bbox_geo):
    """True si algún objeto de esas capas toca el rectángulo geográfico."""
    for ruta in rutas:
        ds = _abrir_vector(ruta)
        if ds is None or ds.GetLayerCount() == 0:
            continue
        capa = ds.GetLayer(0)
        gdal.PushErrorHandler("CPLQuietErrorHandler")
        try:
            try:
                srs = capa.GetSpatialRef()
                rectangulo = bbox_geo
                if srs is not None:
                    srs = srs.Clone()
                    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
                    rectangulo = bbox_geo_a_srs(bbox_geo, srs)
                capa.SetSpatialFilterRect(*rectangulo)
                capa.ResetReading()
                if capa.GetNextFeature() is not None:
                    return True
            except RuntimeError:
                continue
        finally:
            gdal.PopErrorHandler()
    return False


def ventana_con_objetos(rutas, bbox_geo, ampliaciones_km):
    """
    El rectángulo más chico, entre 'bbox_geo' y sus ampliaciones sucesivas (en km por
    lado), que toca algún objeto de las capas dadas: sirve para incluir lo más
    cercano cuando dentro del área no hay nada.  Devuelve (rectángulo, km de
    ampliación), con km = 0 si el área misma ya toca algo, o (None, None) si ni la
    mayor ampliación alcanza (o no hay capas que leer).
    """
    rutas = list(rutas)
    if not rutas:
        return None, None
    for km in [0] + list(ampliaciones_km):
        rectangulo = claves.ampliar_rectangulo(bbox_geo, km) if km else tuple(bbox_geo)
        if hay_objetos_en(rutas, rectangulo):
            return rectangulo, km
    return None, None


def _es_geografico_sin_datum(srs):
    """
    True para un SRC en grados sobre el elipsoide GRS80 que no dice su datum: es el
    .prj «GCS_GRS_1980» de varios productos de INEGI, que GDAL lee como EPSG:4019.
    """
    try:
        if not srs.IsGeographic():
            return False
        datum = (srs.GetAttrValue("DATUM") or "").lower()
        if srs.GetAuthorityCode(None) != "4019" and not any(
                t in datum for t in ("not_specified", "not specified", "unknown", "d_grs_1980")):
            return False
        return abs(srs.GetSemiMajor() - 6378137.0) < 0.5 and abs(srs.GetInvFlattening() - 298.257222101) < 1e-6
    except RuntimeError:
        return False


def unir_vectores(fuentes, destino, bbox_geo=None, progreso=None, avisos=None, epsg_si_generico=None):
    """
    Copia capas vectoriales a un GeoPackage; las que comparten nombre de capa se
    juntan en una sola.  fuentes = [(ruta, nombre_de_capa), ...].

    Con 'bbox_geo' (lon/lat) sólo pasan los objetos que tocan ese rectángulo; se
    copian enteros, sin cortarlos.  Un objeto con la misma geometría que otro ya
    copiado se omite (al juntar una cuenca con una de sus subcuencas, o dos
    ediciones de una carta, los mismos tramos vendrían dos veces).

    'epsg_si_generico': SRC geográfico (código EPSG) que se anota cuando el archivo
    viene en grados sobre GRS80 sin decir su datum; las coordenadas no se tocan.

    Un objeto que no se puede transformar o escribir, o un archivo que no se
    puede abrir o leer completo, no detiene la unión: se anota en la lista
    'avisos' (si se pasa) y se sigue con lo demás.

    Devuelve [{'capa', 'objetos', 'clase'}] de las capas que quedaron con datos;
    si ninguna, no deja archivo.
    """
    if avisos is None:
        avisos = []
    if os.path.exists(destino):
        os.remove(destino)
    gdal.PushErrorHandler("CPLQuietErrorHandler")
    try:
        try:
            capas = _unir_vectores(fuentes, destino, bbox_geo, progreso, avisos, epsg_si_generico)
        except RuntimeError as e:
            raise ErrorProceso(str(e))
    finally:
        gdal.PopErrorHandler()
    if not capas and os.path.exists(destino):
        try:
            os.remove(destino)
        except OSError:
            pass
    return capas


def _fallo(resultado):
    """True si una función de OGR que devuelve código de error indicó una falla (modo clásico)."""
    return resultado not in (None, 0)


def _unir_vectores(fuentes, destino, bbox_geo, progreso, avisos, epsg_si_generico=None):
    salida = ogr.GetDriverByName("GPKG").CreateDataSource(destino)
    if salida is None:
        raise ErrorProceso("No se pudo crear {}".format(destino))
    capas = OrderedDict()
    for k, (ruta, nombre) in enumerate(fuentes):
        archivo = os.path.basename(ruta)
        ds = _abrir_vector(ruta)
        if ds is None or ds.GetLayerCount() == 0:
            avisos.append("{}: no se pudo abrir".format(archivo))
            continue
        origen = ds.GetLayer(0)
        srs = origen.GetSpatialRef()
        if srs is not None:
            if epsg_si_generico and _es_geografico_sin_datum(srs):
                srs = osr.SpatialReference()
                srs.ImportFromEPSG(int(epsg_si_generico))      # mismo elipsoide: sólo se le pone nombre
            else:
                srs = srs.Clone()
            srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        else:
            try:
                x0, x1, y0, y1 = origen.GetExtent()
            except RuntimeError:
                x0 = x1 = y0 = y1 = 1e9
            if -180 <= x0 <= x1 <= 180 and -90 <= y0 <= y1 <= 90:       # sin .prj y en grados
                srs = osr.SpatialReference()
                srs.ImportFromEPSG(4326)
                srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        info = capas.get(nombre)
        if info is None:
            tipo = _tipo_coleccion(origen.GetGeomType())
            capa = salida.CreateLayer(nombre, srs, tipo, ["SPATIAL_INDEX=YES"])
            if capa is None:
                raise ErrorProceso("No se pudo crear la capa {} en {}".format(
                    nombre, os.path.basename(destino)))
            info = capas[nombre] = {"capa": capa, "srs": srs, "tipo": tipo, "campos": set(),
                                    "sin_campo": [], "vistos": set(), "n": 0, "omitidos": 0}
        destino_capa = info["capa"]
        definicion = origen.GetLayerDefn()
        for i in range(definicion.GetFieldCount()):
            campo = definicion.GetFieldDefn(i)
            clave = campo.GetName().lower()
            if clave in info["campos"] or campo.GetName() in info["sin_campo"]:
                continue
            try:
                fallo = _fallo(destino_capa.CreateField(campo))
            except RuntimeError:
                fallo = True
            if fallo:
                info["sin_campo"].append(campo.GetName())
            else:
                info["campos"].add(clave)
        try:
            transformacion = None
            if srs is not None and info["srs"] is not None and not srs.IsSame(info["srs"]):
                transformacion = osr.CoordinateTransformation(srs, info["srs"])
            if bbox_geo and srs is not None:
                origen.SetSpatialFilterRect(*bbox_geo_a_srs(bbox_geo, srs))
            esperados = max(1, origen.GetFeatureCount())
        except RuntimeError as e:
            avisos.append("{}: no se pudo preparar la lectura ({})".format(archivo, str(e)[:160]))
            continue
        definicion_salida = destino_capa.GetLayerDefn()
        destino_capa.StartTransaction()
        try:
            try:
                for j, objeto in enumerate(origen):
                    if progreso is not None and j % 400 == 0:
                        fraccion = (k + min(1.0, j / float(esperados))) / float(len(fuentes))
                        if progreso(fraccion) is False:
                            raise ErrorProceso("operación cancelada")
                    geometria = objeto.GetGeometryRef()
                    if geometria is None:
                        continue
                    try:
                        geometria = geometria.Clone()
                        if transformacion is not None and _fallo(geometria.Transform(transformacion)):
                            raise RuntimeError("no se pudo transformar")
                        huella = hash(bytes(geometria.ExportToWkb()))
                        if huella in info["vistos"]:
                            continue
                        nuevo = ogr.Feature(definicion_salida)
                        nuevo.SetFrom(objeto)
                        nuevo.SetGeometry(ogr.ForceTo(geometria, info["tipo"]))
                        if _fallo(destino_capa.CreateFeature(nuevo)):
                            raise RuntimeError("no se pudo escribir")
                    except RuntimeError:
                        info["omitidos"] += 1          # ese objeto no pasa; los demás sí
                        continue
                    info["vistos"].add(huella)
                    info["n"] += 1
            except RuntimeError as e:
                # con las excepciones de GDAL activadas, un registro ilegible corta la lectura
                avisos.append("{}: la lectura se interrumpió ({})".format(archivo, str(e)[:160]))
        finally:
            try:
                destino_capa.CommitTransaction()
            except RuntimeError:
                pass
        origen = None
        ds = None
    resultado = []
    vacias = []
    for nombre, info in capas.items():
        if info["omitidos"]:
            avisos.append("capa {}: {} objeto(s) no se pudieron copiar".format(nombre, info["omitidos"]))
        if info["sin_campo"]:
            avisos.append("capa {}: sin los campos {}".format(nombre, ", ".join(info["sin_campo"])))
        if info["n"]:
            resultado.append({"capa": nombre, "objetos": info["n"],
                              "clase": _clase_geometria(info["tipo"])})
        else:
            vacias.append(nombre)
    for i in range(salida.GetLayerCount() - 1, -1, -1):
        if salida.GetLayer(i).GetName() in vacias:
            try:
                salida.DeleteLayer(i)
            except RuntimeError:
                pass
    capas.clear()
    salida.FlushCache()
    salida = None
    if progreso is not None:
        progreso(1.0)
    return resultado
