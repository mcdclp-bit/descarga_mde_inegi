# -*- coding: utf-8 -*-
"""
Acceso a la red con el administrador de QGIS (respeta el proxy y los
certificados configurados en QGIS) y consultas a los servicios de INEGI.
"""

import json
import os
import time

from qgis.core import QgsBlockingNetworkRequest
from qgis.PyQt.QtCore import QByteArray, QFile, QIODevice, QUrl
from qgis.PyQt.QtNetwork import QNetworkRequest

from . import catalogo, claves


class ErrorRed(Exception):
    """Falla de comunicación o respuesta inesperada del servidor."""

    conexion = False        # True si no hubo respuesta alguna (sin internet, tiempo agotado...)


class Cancelado(Exception):
    """El usuario canceló la operación."""


def enum(clase, grupo, miembro):
    """Valor de enumeración válido tanto en Qt5/QGIS 3 como en Qt6/QGIS 4."""
    g = getattr(clase, grupo, None)
    if g is not None and hasattr(g, miembro):
        return getattr(g, miembro)
    return getattr(clase, miembro)


def sin_http2(solicitud):
    """
    Pide que la petición viaje por HTTP/1.1.  Qt6 (QGIS 4) negocia HTTP/2 cuando
    el servidor lo ofrece y Qt5 (QGIS 3) no; con esto el complemento habla con
    INEGI de la misma manera en los dos.  Devuelve True si quedó indicado.
    """
    for nombre in ("Http2AllowedAttribute", "HTTP2AllowedAttribute"):     # Qt >= 5.15 / Qt 5.9 a 5.14
        try:
            solicitud.setAttribute(enum(QNetworkRequest, "Attribute", nombre), False)
            return True
        except (AttributeError, TypeError):
            continue
    return False


def pedir(url, feedback=None, progreso=None, post=None, tipo_contenido=None, acepta=None):
    """
    GET (o POST si se pasa 'post') bloqueante.  Devuelve el QByteArray de la
    respuesta.  Se puede llamar desde un hilo secundario (QgsTask).
    """
    solicitud = QNetworkRequest(QUrl(url))
    sin_http2(solicitud)
    if acepta:
        solicitud.setRawHeader(b"Accept", acepta)
    peticion = QgsBlockingNetworkRequest()
    if progreso is not None:
        peticion.downloadProgress.connect(progreso)
    if post is None:
        error = peticion.get(solicitud, True, feedback)
    else:
        solicitud.setHeader(enum(QNetworkRequest, "KnownHeaders", "ContentTypeHeader"),
                            tipo_contenido or "application/x-www-form-urlencoded")
        if not isinstance(post, (bytes, bytearray)):
            post = str(post).encode("utf-8")
        error = peticion.post(solicitud, QByteArray(bytes(post)), True, feedback)
    if feedback is not None and feedback.isCanceled():
        raise Cancelado()
    respuesta = peticion.reply()
    estado = respuesta.attribute(enum(QNetworkRequest, "Attribute", "HttpStatusCodeAttribute"))
    try:
        estado = int(estado) if estado is not None else None
    except (TypeError, ValueError):
        estado = None
    if error != enum(QgsBlockingNetworkRequest, "ErrorCode", "NoError"):
        falla = ErrorRed(peticion.errorMessage() or "Error de red al consultar {}".format(url))
        falla.conexion = estado is None         # el servidor ni siquiera contestó
        raise falla
    if estado is not None and estado >= 400:
        raise ErrorRed("El servidor respondió HTTP {} ({})".format(estado, url))
    return respuesta.content()


def pedir_json(url, feedback=None, post=None, tipo_contenido=None):
    contenido = bytes(pedir(url, feedback, None, post, tipo_contenido,
                            b"application/json, text/plain, */*"))
    for codificacion in ("utf-8", "latin-1"):
        try:
            return json.loads(contenido.decode(codificacion))
        except (UnicodeDecodeError, ValueError):
            continue
    raise ErrorRed("El servidor no devolvió JSON ({}): {!r}".format(url, contenido[:120]))


def descargar(url, destino, feedback=None, progreso=None):
    """Descarga 'url' al archivo 'destino'.  Devuelve el tamaño en bytes."""
    contenido = pedir(url, feedback, progreso)
    carpeta = os.path.dirname(destino)
    if carpeta:
        os.makedirs(carpeta, exist_ok=True)
    parcial = destino + ".part"
    archivo = QFile(parcial)
    if not archivo.open(enum(QIODevice, "OpenModeFlag", "WriteOnly")):
        raise ErrorRed("No se pudo escribir {}".format(parcial))
    try:
        escritos = archivo.write(contenido)
    finally:
        archivo.close()
    if escritos < 0 or escritos != contenido.size():
        raise ErrorRed("Escritura incompleta de {}".format(parcial))
    if os.path.exists(destino):
        os.remove(destino)
    os.replace(parcial, destino)
    return int(escritos)


# --------------------------------------------------------------------------
# Consultas a INEGI
# --------------------------------------------------------------------------
_INDICES = {}                    # url -> (momento, índice)
_VIGENCIA_INDICE = 6 * 3600.0    # segundos


def indice_10k(res, mod, feedback=None):
    """
    {clave: (x, y)} de las cartas 1:10 000 con cobertura para esa resolución.
    El índice de 5 m pesa unos 2 MB, así que se guarda en memoria y se reutiliza
    en las búsquedas siguientes de la misma sesión.
    """
    url = catalogo.url_indice_10k(res, mod)
    previo = _INDICES.get(url)
    if previo and time.time() - previo[0] < _VIGENCIA_INDICE:
        return previo[1]
    indice = catalogo.parsear_indice(pedir_json(url, feedback))
    _INDICES[url] = (time.time(), indice)
    return indice


def productos_carta(clave, res, mod, feedback=None, bitacora=None):
    """
    Productos de elevación de una carta.  Usa el servicio de la aplicación de
    elevaciones (GET; si falla, POST como la propia aplicación) y, como último
    recurso, el catálogo de la Biblioteca digital de mapas.
    """
    errores = []
    try:
        return catalogo.parsear_productos(
            pedir_json(catalogo.url_productos_10k(clave, res, mod), feedback))
    except Cancelado:
        raise
    except (ErrorRed, ValueError) as e:
        if getattr(e, "conexion", False):
            # sin respuesta del servidor: los caminos alternos tampoco van a contestar
            falla = ErrorRed("No se pudo consultar la carta {} — {}".format(clave, e))
            falla.conexion = True
            raise falla
        errores.append("GET: {}".format(e))
    try:
        url, datos = catalogo.datos_post_productos_10k(clave, res, mod)
        return catalogo.parsear_productos(pedir_json(url, feedback, post=datos))
    except Cancelado:
        raise
    except (ErrorRed, ValueError) as e:
        errores.append("POST: {}".format(e))
    try:
        cuerpo = json.dumps(catalogo.cuerpo_biblioteca(clave))
        datos = pedir_json(catalogo.url_biblioteca_resultados(), feedback,
                           post=cuerpo, tipo_contenido="application/json")
        productos = catalogo.parsear_biblioteca(datos, clave, mod)
        pedidas = set(str(res).split(","))
        if bitacora:
            bitacora("  {}: se usó el catálogo alterno (Biblioteca digital de mapas).".format(clave))
        return [p for p in productos if p["res"] in pedidas]
    except Cancelado:
        raise
    except (ErrorRed, ValueError) as e:
        errores.append("Biblioteca: {}".format(e))
    raise ErrorRed("No se pudo consultar la carta {} — {}".format(clave, " | ".join(errores)))


def configuracion_cem(version, feedback=None, bitacora=None):
    """
    {'version', 'urlWCS', 'capaWCS'} del CEM de 15 m.  Se consulta a INEGI por
    si cambian el servidor o el nombre de la cobertura; si no responde se usan
    los valores conocidos.
    """
    try:
        versiones = catalogo.parsear_versiones_cem(
            pedir_json(catalogo.url_versiones_cem(), feedback))
        cfg = versiones.get(version)
        if cfg:
            capa = catalogo.capa_wcs_15m(
                pedir_json(catalogo.url_resoluciones_cem(cfg["id"]), feedback))
            if capa:
                cfg = dict(cfg)
                cfg["capaWCS"] = capa
                return cfg
    except Cancelado:
        raise
    except (ErrorRed, ValueError) as e:
        if bitacora:
            bitacora("  No se pudo leer la configuración del CEM ({}); "
                     "se usan los valores conocidos.".format(e))
    cfg = catalogo.CEM_PREDETERMINADO.get(version)
    if not cfg:
        raise ErrorRed("Versión del CEM desconocida: {}".format(version))
    return dict(cfg)


# --------------------------------------------------------------------------
# Red hidrográfica 1:50 000 (catálogo de mapas de INEGI, consultas POST)
# --------------------------------------------------------------------------
_PAGINAS = {"inicial": 0, "sondeada": False}


def consulta_mapas(cuerpo, feedback=None):
    """Consulta al catálogo de mapas de INEGI; devuelve la respuesta JSON tal cual."""
    return pedir_json(catalogo.url_biblioteca_resultados(), feedback,
                      post=json.dumps(cuerpo), tipo_contenido="application/json")


def consulta_componente(cuerpo, feedback=None):
    """
    Consulta al catálogo como la hace el buscador de las páginas de tema de INEGI
    (pestaña «Descargas»); devuelve la respuesta JSON tal cual.
    """
    return pedir_json(catalogo.url_componente_resultados(), feedback,
                      post=json.dumps(cuerpo), tipo_contenido="application/json")


def red_hidro(busc, frase=False, feedback=None, pagina=None, tamano=100):
    """
    Productos de la red hidrográfica que el catálogo alterno devuelve para un texto.
    Devuelve (productos, mapas en la página).
    """
    inicial = _PAGINAS["inicial"]
    pagina = inicial if pagina is None else pagina
    datos = consulta_mapas(catalogo.cuerpo_mapas(busc, frase, None, pagina, tamano), feedback)
    mapas = catalogo.mapas_de_respuesta(datos)
    if not mapas and pagina == 0 and not _PAGINAS["sondeada"]:
        # una sola vez: por si el servicio numera las páginas desde 1
        _PAGINAS["sondeada"] = True
        otra = consulta_mapas(catalogo.cuerpo_mapas(busc, frase, None, 1, tamano), feedback)
        if catalogo.mapas_de_respuesta(otra):
            _PAGINAS["inicial"] = 1
            datos, mapas = otra, catalogo.mapas_de_respuesta(otra)
    elif mapas:
        _PAGINAS["sondeada"] = True
    return catalogo.parsear_red_hidro(datos), len(mapas)


def subcuencas_en(rectangulo, feedback=None):
    """
    Subcuencas de la red hidrográfica que tocan el rectángulo geográfico (lon_min,
    lat_min, lon_max, lat_max), según el servicio de mapas de INEGI:
    [{'clave', 'nombre', 'cve_cuenca', 'cuenca', 'cve_rh', 'rh', 'area_km2'}, ...].
    ErrorRed si el servicio no contesta o contesta otra cosa.
    """
    url = catalogo.url_subcuencas(rectangulo)
    texto = bytes(pedir(url, feedback, None, None, None,
                        b"application/json, text/plain, */*")).decode("utf-8", "replace")
    try:
        datos = json.loads(texto)
    except ValueError:
        motivo = catalogo.mensaje_de_excepcion_ogc(texto) or "no devolvió JSON ({!r})".format(texto[:100])
        raise ErrorRed("El servicio de subcuencas de INEGI respondió: {}".format(motivo))
    try:
        return catalogo.parsear_subcuencas(datos)
    except ValueError as e:
        raise ErrorRed(str(e))


def subcuencas_cercanas(rectangulo, feedback=None):
    """
    Subcuencas que tocan el rectángulo y, si no hay ninguna (una isla, la costa),
    las más cercanas: se amplía la búsqueda por pasos hasta dar con alguna.
    Devuelve (subcuencas, km de ampliación); ([], None) si ni a 100 km hay.
    """
    subcuencas = subcuencas_en(rectangulo, feedback)
    if subcuencas:
        return subcuencas, 0
    for km in catalogo.AMPLIACIONES_SUBCUENCA_KM:
        if feedback is not None and feedback.isCanceled():
            raise Cancelado()
        subcuencas = subcuencas_en(claves.ampliar_rectangulo(rectangulo, km), feedback)
        if subcuencas:
            return subcuencas, km
    return [], None


def red_hidro_por_clave(clave, feedback=None):
    """
    Productos de la red hidrográfica con esa clave exacta (RH24Bf, RH24B...).
    Primero con el buscador de la página de Hidrografía de INEGI; si no contesta
    o no la trae, con el catálogo alterno.
    """
    try:
        datos = consulta_componente(
            catalogo.cuerpo_componente(clave, catalogo.TEMA_HIDROGRAFIA), feedback)
        productos = [p for p in catalogo.parsear_red_hidro(datos) if p["clave"] == clave]
        if productos:
            return productos
    except Cancelado:
        raise
    except (ErrorRed, ValueError) as e:
        if getattr(e, "conexion", False):
            raise                               # sin respuesta: el catálogo alterno tampoco va a contestar
    productos = red_hidro(clave, False, feedback)[0]
    return [p for p in productos if p["clave"] == clave]


# --------------------------------------------------------------------------
# Cartas topográficas 1:50 000 y 1:20 000
# --------------------------------------------------------------------------
_TOPO = {}                       # clave de la hoja 1:50 000 -> (momento, productos)
_VIGENCIA_TOPO = 1800.0          # segundos


def _topo_por_componente(clave, feedback, tema):
    """
    Productos topográficos cuya clave empieza con la de la hoja (ella y sus 1:20 000)
    y cuántos mapas devolvió el catálogo en total.
    """
    productos, tamano, recibidos = [], 100, 0
    for pagina in range(catalogo.MAX_PAGINAS_TOPO):
        datos = consulta_componente(
            catalogo.cuerpo_componente(clave, tema, pagina=pagina, tamano=tamano), feedback)
        mapas = catalogo.mapas_de_respuesta(datos)
        nuevos = catalogo.parsear_topo(datos)
        for p in nuevos:
            p["orden"] += pagina * tamano
        productos += nuevos
        recibidos += len(mapas)
        if len(mapas) < tamano:
            break
    return productos, recibidos


def _topo_por_biblioteca(clave, feedback, tema):
    """Lo mismo con el catálogo alterno (Biblioteca digital de mapas)."""
    productos, tamano, recibidos = [], 100, 0
    inicial = _PAGINAS["inicial"]
    for k in range(catalogo.MAX_PAGINAS_TOPO):
        cuerpo = catalogo.cuerpo_mapas(clave, False, None, inicial + k, tamano)
        cuerpo["tema"] = tema
        datos = consulta_mapas(cuerpo, feedback)
        mapas = catalogo.mapas_de_respuesta(datos)
        nuevos = catalogo.parsear_topo(datos)
        for p in nuevos:
            p["orden"] += k * tamano
        productos += nuevos
        recibidos += len(mapas)
        if len(mapas) < tamano:
            break
    return productos, recibidos


def topo_de_hoja(clave, feedback=None, bitacora=None):
    """
    Productos de cartas topográficas de una hoja 1:50 000 (p. ej. G14C26) y de las
    cartas 1:20 000 que contiene, tal como los lista el catálogo de INEGI.

    Se pregunta como lo hace el buscador de la página de Topografía de INEGI.  Si
    falla o no trae nada se prueba el catálogo alterno y, al final, el buscador sin
    el filtro de tema (por si INEGI cambia el identificador del tema).  Lo hallado
    se guarda un rato para no repetir la consulta.
    """
    clave = str(clave).upper()
    previo = _TOPO.get(clave)
    if previo and time.time() - previo[0] < _VIGENCIA_TOPO:
        return previo[1]
    tema = catalogo.TEMA_TOPOGRAFIA
    intentos = (("buscador de Topografía", _topo_por_componente, tema),
                ("catálogo alterno", _topo_por_biblioteca, tema),
                ("buscador sin filtro de tema", _topo_por_componente, ""))
    errores = []
    vistos = []                 # qué contestó cada camino, para diagnosticar si INEGI cambia el catálogo
    productos = None
    for k, (origen, consulta, filtro) in enumerate(intentos):
        try:
            hallados, recibidos = consulta(clave, feedback, filtro)
        except Cancelado:
            raise
        except (ErrorRed, ValueError) as e:
            if getattr(e, "conexion", False):
                falla = ErrorRed("No se pudo consultar la carta {} — {}".format(clave, e))
                falla.conexion = True
                raise falla
            errores.append("{}: {}".format(origen, e))
            continue
        hallados = [p for p in hallados if claves.clave_50k_de(p["clave"]) == clave]
        vistos.append("{}: {} mapa(s), {} de cartas topográficas de la hoja".format(
            origen, recibidos, len(hallados)))
        if productos is None:
            productos = hallados
        if hallados:
            productos = hallados
            if k and bitacora:
                bitacora("  {}: se usó el {}{}.".format(
                    clave, origen, " (" + errores[0] + ")" if errores else ""))
            break
    if productos is None:
        raise ErrorRed("No se pudo consultar la carta {} — {}".format(clave, " | ".join(errores)))
    if productos:                               # un «no hay» no se guarda: puede ser pasajero
        _TOPO[clave] = (time.time(), productos)
    elif bitacora:
        bitacora("  {}: el catálogo no devolvió cartas topográficas ({}).".format(
            clave, "; ".join(vistos + errores)))
    return productos
