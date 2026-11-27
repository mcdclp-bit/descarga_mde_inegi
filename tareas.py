# -*- coding: utf-8 -*-
"""Tareas en segundo plano (QgsTask): consulta de disponibilidad y descarga."""

import os
import re
import traceback
from collections import OrderedDict

from qgis.core import QgsFeedback, QgsTask
from qgis.PyQt.QtCore import pyqtSignal

from . import catalogo, claves, procesamiento, red

MAX_CARTAS_CONSULTA = 400      # tope de cartas 1:10 000 por búsqueda
MAX_TESELAS_CEM = 16           # tope de peticiones WCS por descarga del CEM (≈ 2° x 2°)
MAX_SIN_RESPUESTA = 3          # consultas seguidas sin respuesta para dar por caído el servicio


def _bandera_cancelable():
    return red.enum(QgsTask, "Flag", "CanCancel")


def _distancia_txt(km):
    """0.25 -> '250 m' ; 2 -> '2 km'."""
    return "{:g} m".format(km * 1000.0) if km < 1 else "{:g} km".format(km)


def _epsg_geografico(productos):
    """
    SRC geográfico de INEGI según el datum que el catálogo declara para los productos:
    EPSG:6365 (ITRF2008) o, por omisión, EPSG:4483 (ITRF92).  Los SHP de la red
    hidrográfica vienen en grados sobre GRS80 sin decir el datum.
    """
    datum = " ".join(str(p.get("datum") or "") for p in productos).upper().replace(" ", "")
    return 6365 if ("ITRF08" in datum or "ITRF2008" in datum) and "ITRF92" not in datum else 4483


class _TareaBase(QgsTask):
    """Base con bitácora, cancelación y captura de errores."""

    mensaje = pyqtSignal(str)
    finalizada = pyqtSignal(bool)

    def __init__(self, descripcion, parametros):
        super().__init__(descripcion, _bandera_cancelable())
        self.p = parametros
        self.feedback = QgsFeedback()
        self.error = None
        self.detalle = None            # traza de Python, sólo si la falla no estaba prevista
        self.cancelada = False

    def msg(self, texto):
        self.mensaje.emit(texto)

    def cancel(self):
        self.cancelada = True
        self.feedback.cancel()
        super().cancel()

    def revisar_cancelacion(self):
        if self.isCanceled() or self.feedback.isCanceled():
            raise red.Cancelado()

    def trabajar(self):
        raise NotImplementedError

    def run(self):
        try:
            # mismo modo de errores de GDAL en cualquier QGIS (sólo en este hilo)
            with procesamiento.modo_gdal_clasico():
                self.trabajar()
            return True
        except red.Cancelado:
            self.cancelada = True
            return False
        except (red.ErrorRed, procesamiento.ErrorProceso) as e:
            self.error = str(e) or e.__class__.__name__       # falla prevista: el mensaje ya lo explica
            return False
        except Exception as e:                       # noqa: BLE001
            # falla no prevista (p. ej. INEGI cambió el formato de una respuesta): se guarda la traza
            if isinstance(e, ValueError) and str(e):
                self.error = str(e)                  # los ValueError del catálogo ya vienen redactados
            else:
                self.error = "{}: {}".format(e.__class__.__name__, e) if str(e) else e.__class__.__name__
            self.detalle = traceback.format_exc()
            return False

    def finished(self, ok):
        self.finalizada.emit(bool(ok))


class TareaBusqueda(_TareaBase):
    """
    Consulta qué publica INEGI para el rectángulo geográfico: modelos de elevación,
    red hidrográfica y cartas topográficas.

    parametros = {'bbox': (xmin, ymin, xmax, ymax), 'resoluciones': ['1.5', '5'],
                  'mod': 'T' | 'S', 'cem': bool, 'version_cem': '4.0' | '3.0',
                  'red': bool, 'claves_red': ['RH24Bf', ...],
                  'topo_escalas': ['50k', '20k'], 'topo_modos': ['imagen', 'vectorial']}
    """

    def __init__(self, parametros):
        super().__init__("Descarga MDE INEGI: consultando disponibilidad", parametros)
        self.resultado = {"claves": [], "cartas": [], "sin_cobertura": OrderedDict(),
                          "cem": None, "red": [], "red_automatica": True, "subcuencas": [],
                          "topo": [], "sin_topo": [], "avisos": []}

    def trabajar(self):
        bbox = self.p["bbox"]
        mod = self.p["mod"]
        resoluciones = list(self.p["resoluciones"])
        todas = []
        if resoluciones:
            n = claves.numero_de_cartas(*bbox)
            if n > MAX_CARTAS_CONSULTA:
                self.resultado["avisos"].append(
                    "El área toca {} cartas 1:10 000 (máximo {} por búsqueda). Para 1.5 m y 5 m "
                    "usa un área menor; para áreas grandes conviene el CEM de 15 m."
                    .format(n, MAX_CARTAS_CONSULTA))
                resoluciones = []
            else:
                todas = [c for c, _lim in claves.claves_en_extension(*bbox)]
        self.resultado["claves"] = todas
        escalas_topo = [e for e in catalogo.ESCALAS_TOPO if e in (self.p.get("topo_escalas") or [])]
        modos_topo = [m for m in catalogo.MODOS_TOPO if m in (self.p.get("topo_modos") or [])]
        hojas_topo = []
        if escalas_topo and modos_topo:
            n = claves.numero_de_cartas_escala(bbox[0], bbox[1], bbox[2], bbox[3], "50k")
            if n > catalogo.MAX_HOJAS_TOPO:
                self.resultado["avisos"].append(
                    "El área toca {} hojas 1:50 000 (máximo {} por búsqueda de cartas topográficas). "
                    "Usa un área menor.".format(n, catalogo.MAX_HOJAS_TOPO))
            else:
                hojas_topo = [c for c, _lim in
                              claves.cartas_en_extension(bbox[0], bbox[1], bbox[2], bbox[3], "50k")]
        pasos = max(1, len(todas) * len(resoluciones) + (1 if self.p.get("cem") else 0) +
                    (1 if self.p.get("red") else 0) + len(hojas_topo))
        hechos = 0
        sin_respuesta = 0          # consultas seguidas que INEGI no contestó

        for res in resoluciones:
            self.revisar_cancelacion()
            self.msg("{} de {} m: {} carta(s) 1:10 000 tocan el área.".format(
                catalogo.ETIQUETA_TIPO.get(mod, mod), res, len(todas)))
            indice = None
            try:
                indice = red.indice_10k(res, mod, self.feedback)
                sin_respuesta = 0
            except red.Cancelado:
                raise
            except (red.ErrorRed, ValueError) as e:
                sin_respuesta += 1
                self.msg("  No se pudo leer el índice de cobertura ({}); "
                         "se consulta carta por carta.".format(e))
            if indice is not None:
                candidatas = [c for c in todas if c in indice]
            else:
                candidatas = list(todas)
            encontradas = set()
            for clave in candidatas:
                self.revisar_cancelacion()
                try:
                    productos = red.productos_carta(clave, res, mod, self.feedback, self.msg)
                    sin_respuesta = 0
                except red.Cancelado:
                    raise
                except red.ErrorRed as e:
                    sin_respuesta += 1
                    limite = 2 if getattr(e, "conexion", False) else MAX_SIN_RESPUESTA
                    if sin_respuesta >= limite:
                        # sin internet o servicio caído: no tiene caso insistir carta por carta
                        raise red.ErrorRed("el servicio de INEGI no responde. {}".format(e))
                    self.resultado["avisos"].append(str(e))
                    productos = []
                productos = [p for p in productos
                             if p["res"] == res and p["clave"] in (clave, "") and p["mod"] in (mod, "")]
                opciones = catalogo.ordenar_opciones(productos)
                if opciones:
                    encontradas.add(clave)
                    self.resultado["cartas"].append({
                        "clave": clave, "res": res, "mod": mod,
                        "producto": opciones[0][0], "formato": opciones[0][1],
                        # otros archivos de la misma carta, por si el elegido no sirve
                        "alternativas": [{"producto": p, "formato": f} for p, f in
                                         opciones[1:1 + catalogo.MAX_ALTERNATIVAS]]})
                hechos += 1
                self.setProgress(100.0 * hechos / pasos)
            hechos += len(todas) - len(candidatas)
            self.setProgress(100.0 * hechos / pasos)
            self.resultado["sin_cobertura"][res] = [c for c in todas if c not in encontradas]
            self.msg("  Con cobertura: {} de {}.".format(len(encontradas), len(todas)))

        if self.p.get("cem"):
            self.revisar_cancelacion()
            if not catalogo.dentro_de_cobertura_cem(bbox):
                self.resultado["avisos"].append(
                    "El área queda fuera de la cobertura del CEM (territorio continental mexicano).")
            else:
                teselas = catalogo.teselas_cem(bbox)
                if len(teselas) > MAX_TESELAS_CEM:
                    self.resultado["avisos"].append(
                        "El área es demasiado grande para recortar el CEM de 15 m ({} peticiones; "
                        "máximo {}). Usa un área menor o la descarga por entidad del sitio de INEGI."
                        .format(len(teselas), MAX_TESELAS_CEM))
                else:
                    cfg = red.configuracion_cem(self.p.get("version_cem", "4.0"),
                                                self.feedback, self.msg)
                    self.resultado["cem"] = {
                        "version": cfg["version"], "urlWCS": cfg["urlWCS"],
                        "capaWCS": cfg["capaWCS"], "bbox": bbox, "teselas": teselas,
                        "mb": catalogo.estimar_mb_cem(bbox)}
                    self.msg("CEM {} de 15 m: disponible ({} petición(es) al servicio WCS).".format(
                        cfg["version"], len(teselas)))
            hechos += 1
            self.setProgress(100.0 * hechos / pasos)

        if self.p.get("red"):
            self.revisar_cancelacion()
            self._buscar_red(bbox)
            hechos += 1
            self.setProgress(100.0 * hechos / pasos)

        if hojas_topo:
            self.revisar_cancelacion()
            self._buscar_topo(bbox, hojas_topo, escalas_topo, modos_topo, hechos, pasos)
        self.setProgress(100.0)

    def _buscar_topo(self, bbox, hojas, escalas, modos, hechos, pasos):
        """Cartas topográficas 1:50 000 y 1:20 000 que tocan el área, en imagen y/o vectorial."""
        de20 = []
        if "20k" in escalas:
            de20 = [c for c, _lim in claves.cartas_en_extension(bbox[0], bbox[1], bbox[2], bbox[3], "20k")]
        totales = {"50k": len(hojas), "20k": len(de20)}
        self.msg("Cartas topográficas: {} tocan el área; consultando el catálogo de INEGI…".format(
            " y ".join("{} de {}".format(totales[e], claves.ETIQUETA_ESCALA[e]) for e in escalas)))
        halladas = OrderedDict(((e, m), 0) for e in escalas for m in modos)
        faltan = OrderedDict(((e, m), []) for e in escalas for m in modos)
        sin_respuesta = 0
        completa = True
        for k, hoja in enumerate(hojas):
            self.revisar_cancelacion()
            productos = None
            try:
                productos = red.topo_de_hoja(hoja, self.feedback, self.msg)
                sin_respuesta = 0
            except red.Cancelado:
                raise
            except red.ErrorRed as e:
                sin_respuesta += 1
                if getattr(e, "conexion", False) or sin_respuesta >= MAX_SIN_RESPUESTA:
                    self.resultado["avisos"].append(
                        "No se pudieron consultar las cartas topográficas en el catálogo de INEGI: {}"
                        .format(e))
                    completa = False
                    break
                self.resultado["avisos"].append(str(e))
            if productos is not None:
                deseadas = [hoja] if "50k" in escalas else []
                deseadas += [c for c in de20 if claves.clave_50k_de(c) == hoja]
                for clave in deseadas:
                    escala = claves.escala_de_clave(clave)
                    for modo in modos:
                        opciones = catalogo.opciones_topo(productos, clave, modo)
                        if not opciones:
                            faltan[(escala, modo)].append(claves.clave_como_inegi(clave))
                            continue
                        halladas[(escala, modo)] += 1
                        self.resultado["topo"].append({
                            "clave": clave, "escala": escala, "modo": modo,
                            "producto": opciones[0][0], "formato": opciones[0][1],
                            # otros archivos de la misma carta, por si el elegido no sirve
                            "alternativas": [{"producto": p, "formato": f} for p, f in
                                             opciones[1:1 + catalogo.MAX_ALTERNATIVAS]]})
            self.setProgress(100.0 * (hechos + k + 1) / pasos)
        if completa:
            for (escala, modo), n in halladas.items():
                self.msg("  {} ({}): {} de {} carta(s).".format(
                    claves.ETIQUETA_ESCALA[escala], modo, n, totales[escala]))
            if "50k" in escalas and not any(n for (e, _m), n in halladas.items() if e == "50k"):
                # la carta 1:50 000 cubre todo el país: que no haya ninguna no es normal
                self.resultado["avisos"].append(
                    "El catálogo de INEGI no devolvió ninguna carta topográfica 1:50 000 para {}. Compruébalo "
                    "en inegi.org.mx/temas/topografia (pestaña Descargas) buscando la clave; si ahí sí "
                    "aparece, INEGI cambió su servicio y el complemento necesita actualizarse."
                    .format(", ".join(hojas[:6]) + (" …" if len(hojas) > 6 else "")))
        self.resultado["sin_topo"] = [(e, m, lista) for (e, m), lista in faltan.items() if lista]

    def _buscar_red(self, bbox):
        """
        Productos de la Red hidrográfica 1:50 000 de las subcuencas que tocan el área
        (o, si el área no cae en ninguna, de la más cercana), o de las claves pedidas.
        """
        pedidas = list(self.p.get("claves_red") or [])
        encontrados = []
        subcuencas = []                    # lo que dijo el servicio de mapas: [{'clave', 'nombre', ...}]
        try:
            if pedidas:
                self.msg("Red hidrográfica 1:50 000: buscando {} en el catálogo de INEGI…".format(
                    ", ".join(pedidas)))
                por_buscar = pedidas
            else:
                por_buscar = self._subcuencas_del_area(bbox, subcuencas)
            nombres = {s["clave"]: s for s in subcuencas}
            for clave in por_buscar:
                self.revisar_cancelacion()
                hallados = red.red_hidro_por_clave(clave, self.feedback)
                if hallados:
                    producto = dict(hallados[0])
                    if clave in nombres:
                        producto["subcuenca"] = nombres[clave]["nombre"]
                        producto["cuenca"] = nombres[clave]["cuenca"]
                    encontrados.append(producto)
                else:
                    self.resultado["avisos"].append(
                        "El catálogo de INEGI no tiene la red hidrográfica con clave {}.".format(clave))
        except red.Cancelado:
            raise
        except (red.ErrorRed, ValueError) as e:
            self.resultado["avisos"].append(
                "No se pudo consultar la red hidrográfica en el catálogo de INEGI: {}".format(e))
        self.resultado["red"] = encontrados
        self.resultado["red_automatica"] = not pedidas
        self.resultado["subcuencas"] = subcuencas
        if encontrados:
            self.msg("  Red hidrográfica: {} {} ({}).".format(
                len(encontrados), "producto" if len(encontrados) == 1 else "productos",
                ", ".join("{} {}".format(p["clave"], p.get("tam_txt") or "").strip() for p in encontrados)))

    def _subcuencas_del_area(self, bbox, subcuencas):
        """
        Claves de las subcuencas que tocan el área según el servicio de mapas de INEGI
        (los datos completos se dejan en la lista 'subcuencas').  Si el servicio no
        contesta deja un aviso con lo que el usuario puede hacer y devuelve [].
        """
        self.msg("Red hidrográfica 1:50 000: consultando qué subcuencas tocan el área "
                 "(servicio de mapas de INEGI)…")
        try:
            halladas, km = red.subcuencas_cercanas(bbox, self.feedback)
        except red.ErrorRed as e:
            self.msg("  ✗ Servicio de subcuencas: {}".format(e))
            self.resultado["avisos"].append(
                "No se pudo consultar el servicio de mapas de INEGI para saber qué subcuenca cubre el área "
                "({}). Vuelve a buscar en unos minutos o escribe la clave de la subcuenca (por ejemplo RH24Bf) "
                "en «Subcuencas»; aparece en la columna «Clave» de inegi.org.mx/temas/hidrografia, pestaña "
                "Descargas.".format(str(e)[:200]))
            return []
        if not halladas:
            self.msg("  El área no cae en ninguna subcuenca ni hay alguna en un margen de {} km a su alrededor."
                     .format(catalogo.AMPLIACIONES_SUBCUENCA_KM[-1]))
            self.resultado["avisos"].append(
                "INEGI no tiene red hidrográfica para esta zona: el área no cae en ninguna subcuenca ni hay "
                "alguna en un margen de {} km a su alrededor.".format(catalogo.AMPLIACIONES_SUBCUENCA_KM[-1]))
            return []
        subcuencas.extend(halladas)
        descripcion = ", ".join(catalogo.describir_subcuenca(s) for s in halladas[:12]) + (
            " y {} más".format(len(halladas) - 12) if len(halladas) > 12 else "")
        if km:
            self.msg("  El área no cae dentro de ninguna subcuenca; la más cercana está dentro de un margen de "
                     "{:g} km a su alrededor: {}.".format(km, descripcion))
            self.resultado["avisos"].append(
                "El área no cae dentro de ninguna subcuenca de la red hidrográfica (isla o franja de costa). "
                "Se propone la más cercana, dentro de un margen de {:g} km alrededor del área: {}.".format(
                    km, descripcion))
        else:
            self.msg("  {} que {} el área: {}.".format(
                "Subcuenca" if len(halladas) == 1 else "Subcuencas",
                "toca" if len(halladas) == 1 else "tocan", descripcion))
        if len(halladas) > catalogo.MAX_SUBCUENCAS:
            cuencas = sorted({s["cve_cuenca"] for s in halladas})
            self.resultado["avisos"].append(
                "El área toca {} subcuencas; se listan las primeras {}. Para un área tan grande conviene bajar "
                "la red por cuenca: escribe en «Subcuencas» las claves {}.".format(
                    len(halladas), catalogo.MAX_SUBCUENCAS, ", ".join(cuencas[:12]) +
                    (" …" if len(cuencas) > 12 else "")))
            halladas = halladas[:catalogo.MAX_SUBCUENCAS]
        return [s["clave"] for s in halladas]


class TareaDescarga(_TareaBase):
    """
    Descarga, convierte, une y recorta.

    parametros = {'cartas': [...], 'cem': {...} | None, 'carpeta': str, 'nombre': str,
                  'bbox': (xmin, ymin, xmax, ymax), 'unir': bool, 'recortar': bool,
                  'cem_utm': bool, 'conservar': bool,
                  'red': [...], 'recortar_red': bool,
                  'topo': [...], 'recortar_topo': bool,
                  'en_uso': [archivos de las capas cargadas en el proyecto: no se pisan]}
    """

    def __init__(self, parametros):
        super().__init__("Descarga MDE INEGI: descargando y procesando", parametros)
        self.salidas = []          # rásters: [(ruta, nombre de capa)]
        self.vectores = []         # capas vectoriales: [(uri, nombre de capa, clase de geometría)]
        self.grupos = []           # capas que van juntas en un grupo: [(grupo, [(uri, nombre, clase)])]
        self.documentos = []       # archivos que se guardan sin cargarse al proyecto (PDF)
        self.fallas = []
        self.dir_cartas = os.path.join(parametros["carpeta"], "cartas")
        self.dir_descargas = os.path.join(parametros["carpeta"], "descargas")
        self.en_uso = frozenset(procesamiento.ruta_normal(r) for r in parametros.get("en_uso") or ())
        self._total = 1.0
        self._base = 0.0

    def _libre(self, ruta):
        """Nombre de salida que no pisa un archivo abierto ni uno cargado en el proyecto."""
        return procesamiento.ruta_libre(ruta, self.en_uso)

    # ---- avance ---------------------------------------------------------
    def _avance(self, peso, fraccion):
        fraccion = min(1.0, max(0.0, fraccion))
        self.setProgress(min(100.0, 100.0 * (self._base + peso * fraccion) / self._total))
        return not (self.isCanceled() or self.feedback.isCanceled())

    def _cierra_paso(self, peso):
        self._base += peso
        self._avance(0.0, 0.0)

    @staticmethod
    def _peso_carta(item):
        return max(1.0, item["formato"].get("tam_mb") or 5.0)

    @staticmethod
    def _peso_topo(item):
        return max(1.0, item["formato"].get("tam_mb") or 10.0)

    # ---- trabajo --------------------------------------------------------
    def trabajar(self):
        cartas = list(self.p.get("cartas") or [])
        cem = self.p.get("cem")
        os.makedirs(self.p["carpeta"], exist_ok=True)
        grupos = OrderedDict()
        for item in cartas:
            grupos.setdefault((item["res"], item["mod"]), [])
        peso_mosaicos = sum(1.0 for _ in grupos) * 2.0 if self.p.get("unir") else 0.0
        peso_cem = (max(1.0, cem["mb"]) * 1.3) if cem else 0.0
        red_hidro = list(self.p.get("red") or [])
        peso_red = sum(max(1.0, i.get("tam_mb") or 10.0) for i in red_hidro) * 1.25
        topo = list(self.p.get("topo") or [])
        peso_union_topo = OrderedDict()      # escala -> peso de reunir sus SHP en un GeoPackage
        for item in topo:
            if item["modo"] == "vectorial":
                peso_union_topo[item["escala"]] = (peso_union_topo.get(item["escala"], 0.0) +
                                                   0.3 * self._peso_topo(item))
        for escala in peso_union_topo:
            peso_union_topo[escala] = max(1.0, peso_union_topo[escala])
        self._total = (sum(self._peso_carta(i) for i in cartas) + peso_mosaicos + peso_cem +
                       peso_red + sum(self._peso_topo(i) for i in topo) +
                       sum(peso_union_topo.values())) or 1.0

        if cartas:
            os.makedirs(self.dir_cartas, exist_ok=True)
            os.makedirs(self.dir_descargas, exist_ok=True)
        for n, item in enumerate(cartas, 1):
            self.revisar_cancelacion()
            peso = self._peso_carta(item)
            # el archivo elegido y, si no sirve, los demás formatos de la misma carta
            opciones = [item] + [dict(item, producto=a["producto"], formato=a["formato"])
                                 for a in item.get("alternativas") or []]
            for k, opcion in enumerate(opciones):
                self.revisar_cancelacion()
                try:
                    ruta = self._carta(opcion, peso, n, len(cartas))
                    grupos[(item["res"], item["mod"])].append(ruta)
                    break
                except red.Cancelado:
                    raise
                except (red.ErrorRed, procesamiento.ErrorProceso, OSError, RuntimeError) as e:
                    self.revisar_cancelacion()      # cancelar a medias no es falla del archivo
                    if k + 1 < len(opciones):
                        self.msg("  ✗ {} ({} m) en {}: {} Se intenta con {}.".format(
                            item["clave"], item["res"], opcion["formato"]["nombre"], e,
                            opciones[k + 1]["formato"]["nombre"]))
                    else:
                        self.fallas.append("{} ({} m): {}".format(item["clave"], item["res"], e))
                        self.msg("  ✗ {} ({} m): {}".format(item["clave"], item["res"], e))
            self._cierra_paso(peso)

        for (res, mod), rutas in grupos.items():
            self.revisar_cancelacion()
            if not rutas:
                continue
            etiqueta = "{}_INEGI_{}m".format(catalogo.ETIQUETA_TIPO.get(mod, mod),
                                             res.replace(".", "_"))
            if self.p.get("unir"):
                try:
                    self._mosaico(rutas, etiqueta, res)
                except red.Cancelado:
                    raise
                except (procesamiento.ErrorProceso, OSError, RuntimeError) as e:
                    self.fallas.append("Mosaico de {} m: {}".format(res, e))
                    self.msg("  ✗ Mosaico de {} m: {}".format(res, e))
                    for ruta in rutas:
                        self.salidas.append((ruta, os.path.splitext(os.path.basename(ruta))[0]))
                self._cierra_paso(2.0)
            else:
                for ruta in rutas:
                    self.salidas.append((ruta, os.path.splitext(os.path.basename(ruta))[0]))

        if cem:
            self.revisar_cancelacion()
            try:
                self._cem(cem, peso_cem)
            except red.Cancelado:
                raise
            except (red.ErrorRed, procesamiento.ErrorProceso, OSError, RuntimeError) as e:
                self.fallas.append("CEM de 15 m: {}".format(e))
                self.msg("  ✗ CEM de 15 m: {}".format(e))
            self._cierra_paso(peso_cem)

        if red_hidro:
            self.revisar_cancelacion()
            try:
                self._red(red_hidro, peso_red)
            except red.Cancelado:
                raise
            except (red.ErrorRed, procesamiento.ErrorProceso, OSError, RuntimeError) as e:
                self.revisar_cancelacion()
                self.fallas.append("Red hidrográfica: {}".format(e))
                self.msg("  ✗ Red hidrográfica: {}".format(e))
            self._cierra_paso(peso_red)

        if topo:
            self.revisar_cancelacion()
            self._topo(topo, peso_union_topo)

        if not self.p.get("conservar"):
            try:
                if os.path.isdir(self.dir_descargas) and not os.listdir(self.dir_descargas):
                    os.rmdir(self.dir_descargas)
            except OSError:
                pass
        self.setProgress(100.0)

    def _carta(self, item, peso, n, total):
        clave, res, mod = item["clave"], item["res"], item["mod"]
        formato = item["formato"]
        destino = os.path.join(self.dir_cartas, catalogo.nombre_archivo_carta(clave, mod, res))
        if procesamiento.raster_valido(destino):
            self.msg("[{}/{}] {} ({} m): ya estaba descargada, se reutiliza.".format(
                n, total, clave, res))
            return destino
        nombre_zip = os.path.splitext(os.path.basename(destino))[0] + formato["sufijo"]
        ruta_zip = os.path.join(self.dir_descargas, nombre_zip)
        if not procesamiento.es_zip(ruta_zip):
            self.msg("[{}/{}] {} ({} m): descargando {} {}…".format(
                n, total, clave, res, formato["nombre"],
                "(" + formato["tam_txt"] + ")" if formato.get("tam_txt") else ""))

            def progreso_red(recibidos, totales):
                if totales and totales > 0:
                    self._avance(peso, 0.8 * recibidos / float(totales))

            red.descargar(formato["url"], ruta_zip, self.feedback, progreso_red)
        else:
            self.msg("[{}/{}] {} ({} m): se usa el ZIP ya descargado.".format(n, total, clave, res))
        if not procesamiento.es_zip(ruta_zip):
            extracto = procesamiento.extracto_de_texto(ruta_zip)
            try:
                os.remove(ruta_zip)
            except OSError:
                pass
            raise procesamiento.ErrorProceso(
                "la descarga no es un ZIP válido. {}".format(extracto).strip())
        temporal = os.path.join(self.dir_descargas, "_tmp_" + os.path.splitext(nombre_zip)[0])
        procesamiento.limpiar_carpeta(temporal)
        parcial = destino[:-4] + "_parcial.tif"
        convertido = False
        try:
            procesamiento.extraer_zip(ruta_zip, temporal)
            raster = procesamiento.elegir_raster(temporal)
            if not raster:
                raise procesamiento.ErrorProceso(
                    "no se encontró un ráster de elevación dentro del ZIP (contiene: {})".format(
                        procesamiento.listado_zip(ruta_zip) or "nada legible"))
            hecho = procesamiento.normalizar_carta(
                raster, parcial, claves.zona_utm_de_clave(clave), item["producto"].get("datum", ""),
                lambda f: self._avance(peso, 0.8 + 0.2 * f))
            self.revisar_cancelacion()
            if os.path.exists(destino):
                os.remove(destino)
            os.replace(parcial, destino)
            convertido = True
        except (procesamiento.ErrorProceso, OSError, RuntimeError) as e:
            # el ZIP se conserva para poder revisarlo a mano
            raise procesamiento.ErrorProceso("{}. El ZIP quedó en {}.".format(
                str(e).rstrip("."), os.path.join("descargas", nombre_zip)))
        finally:
            procesamiento.limpiar_carpeta(temporal)
            if os.path.exists(parcial):
                try:
                    os.remove(parcial)
                except OSError:
                    pass
            if convertido and not self.p.get("conservar"):
                try:
                    os.remove(ruta_zip)
                except OSError:
                    pass
        info = procesamiento.info_raster(destino)
        notas = []
        if hecho["epsg_asignado"]:
            notas.append("se asignó EPSG:{} ({})".format(hecho["epsg_asignado"], hecho["motivo_epsg"]))
        if hecho["nodata_inferido"]:
            notas.append("valor nulo inferido {:g}".format(hecho["nodata"]))
        self.msg("      ✓ {} — {} x {} celdas de {:g} m, {}{}".format(
            os.path.basename(destino), info["ancho"], info["alto"], info["res_x"], info["srs"],
            " (" + "; ".join(notas) + ")" if notas else ""))
        return destino

    def _mosaico(self, rutas, etiqueta, res):
        nombre = "{}_{}".format(etiqueta, self.p["nombre"])
        salida = self._libre(os.path.join(self.p["carpeta"], nombre + ".tif"))
        self.msg("Uniendo {} carta(s) de {} m{}…".format(
            len(rutas), res, " y recortando al área" if self.p.get("recortar") else ""))
        recortado = procesamiento.mosaico(
            rutas, salida, self.p["bbox"] if self.p.get("recortar") else None,
            lambda f: self._avance(2.0, f))
        self.revisar_cancelacion()
        info = procesamiento.info_raster(salida)
        self.msg("  ✓ {} — {} x {} celdas de {:g} m, {}{}".format(
            os.path.basename(salida), info["ancho"], info["alto"], info["res_x"], info["srs"],
            "" if recortado or not self.p.get("recortar") else " (sin recorte: el área rebasa las cartas)"))
        self.salidas.append((salida, os.path.splitext(os.path.basename(salida))[0]))

    def _cem(self, cem, peso):
        os.makedirs(self.dir_descargas, exist_ok=True)
        version = str(cem["version"]).split(".")[0]
        base = "CEM{}_INEGI_15m_{}".format(version, self.p["nombre"])
        teselas = cem["teselas"]
        rutas = []
        self.msg("CEM {} de 15 m: {} petición(es) al servicio WCS de INEGI…".format(
            cem["version"], len(teselas)))
        try:
            for k, tesela in enumerate(teselas):
                self.revisar_cancelacion()
                ruta = os.path.join(self.dir_descargas, "{}_parte{:02d}.tif".format(base, k + 1))
                url = catalogo.url_cem(cem["urlWCS"], cem["capaWCS"], tesela["bbox"])

                def progreso_red(recibidos, totales, _k=k):
                    if totales and totales > 0:
                        self._avance(peso, 0.7 * (_k + recibidos / float(totales)) / len(teselas))

                red.descargar(url, ruta, self.feedback, progreso_red)
                if not procesamiento.es_tiff(ruta) or not procesamiento.raster_valido(ruta):
                    extracto = procesamiento.extracto_de_texto(ruta)
                    raise procesamiento.ErrorProceso(
                        "el servicio WCS no devolvió un GeoTIFF. {}".format(extracto).strip())
                rutas.append(ruta)
                self._avance(peso, 0.7 * (k + 1) / len(teselas))
            salida = self._libre(os.path.join(self.p["carpeta"], base + ".tif"))
            procesamiento.mosaico(rutas, salida, None,
                                  lambda f: self._avance(peso, 0.7 + 0.15 * f))
        finally:
            if not self.p.get("conservar"):
                for ruta in rutas:
                    try:
                        os.remove(ruta)
                    except OSError:
                        pass
        self.revisar_cancelacion()
        info = procesamiento.info_raster(salida)
        self.msg("  ✓ {} — {} x {} celdas de 0.5\" (≈15 m), coordenadas geográficas".format(
            os.path.basename(salida), info["ancho"], info["alto"]))
        if self.p.get("cem_utm"):
            xmin, _ymin, xmax, _ymax = cem["bbox"]
            zona = claves.zona_utm_de_lon((xmin + xmax) / 2.0)
            epsg = procesamiento.epsg_utm_mexico(zona, "ITRF92" if version == "3" else "")
            salida_utm = self._libre(os.path.join(self.p["carpeta"], "{}_UTM{}.tif".format(base, zona)))
            procesamiento.reproyectar(salida, salida_utm, epsg, 15.0,
                                      lambda f: self._avance(peso, 0.85 + 0.15 * f))
            self.revisar_cancelacion()
            info = procesamiento.info_raster(salida_utm)
            self.msg("  ✓ {} — {} x {} celdas de 15 m, {}".format(
                os.path.basename(salida_utm), info["ancho"], info["alto"], info["srs"]))
            self.salidas.append((salida_utm, os.path.splitext(os.path.basename(salida_utm))[0]))
        else:
            self.salidas.append((salida, os.path.splitext(os.path.basename(salida))[0]))

    def _red(self, productos, peso):
        """Descarga la red hidrográfica de cada subcuenca y la reúne en un GeoPackage."""
        dir_red = os.path.join(self.p["carpeta"], "red_hidrografica")
        os.makedirs(self.dir_descargas, exist_ok=True)
        fuentes, titulos = [], {}
        for k, producto in enumerate(productos):
            self.revisar_cancelacion()
            clave = producto["clave"]
            destino = os.path.join(dir_red, clave)
            try:
                capas = procesamiento.archivos_shp(destino) if os.path.isdir(destino) else []
                if capas:
                    self.msg("[red {}/{}] {}: ya estaba descargada, se reutiliza.".format(
                        k + 1, len(productos), clave))
                else:
                    capas = self._baja_red(producto, destino, peso, k, len(productos))
                for ruta in capas:
                    capa, titulo = catalogo.capa_de_archivo_red(os.path.basename(ruta), clave)
                    fuentes.append((ruta, capa))
                    titulos.setdefault(capa, titulo)
                self.msg("      ✓ {}: {} capa(s) en {}".format(
                    clave, len(capas), os.path.join("red_hidrografica", clave)))
            except red.Cancelado:
                raise
            except (red.ErrorRed, procesamiento.ErrorProceso, OSError, RuntimeError) as e:
                self.revisar_cancelacion()
                self.fallas.append("Red hidrográfica {}: {}".format(clave, e))
                self.msg("  ✗ Red hidrográfica {}: {}".format(clave, e))
            self._avance(peso, 0.8 * (k + 1) / len(productos))
        if not fuentes:
            return
        # Por omisión se entrega la red completa de la subcuenca: es la que deja ver las corrientes
        # de los alrededores.  Con «recortar_red» sólo queda lo que toca el área y, si por ella no
        # pasa ninguna corriente, las más cercanas.  En los dos casos se dice qué tan cerca están.
        recortar = bool(self.p.get("recortar_red"))
        area = self.p["bbox"]
        ventana = area if recortar else None
        margen = ""                        # texto del margen con que se amplió el área, si hizo falta
        lineas = [ruta for ruta, capa in fuentes if capa == catalogo.CAPA_LINEAS_RED]
        if lineas:
            hallada, km = procesamiento.ventana_con_objetos(lineas, area, catalogo.AMPLIACIONES_RED_KM)
            if hallada is None:
                ventana = None
                self.msg("  La red descargada no tiene corrientes en el rectángulo del área ni en un margen de "
                         "{:g} km a su alrededor{}.".format(catalogo.AMPLIACIONES_RED_KM[-1],
                                                           ": se entrega completa" if recortar else ""))
            elif km:
                margen = _distancia_txt(km)
                if recortar:
                    ventana = hallada
                self.msg("  Por el rectángulo del área no pasa ninguna corriente de la red hidrográfica; las "
                         "más cercanas están dentro de un margen de {} a su alrededor{}.".format(
                             margen, " y son las que se incluyen" if recortar else ""))
            else:
                self.msg("  Por el rectángulo del área pasa al menos una corriente de la red hidrográfica.")
        if ventana is None:
            alcance = "completa"
        elif ventana == area:
            alcance = "sólo lo que toca el área"
        else:
            alcance = "el área y un margen de {}".format(margen)
        # la red completa y la que sólo trae lo del área van en archivos distintos
        salida = self._libre(os.path.join(self.p["carpeta"], "RedHidrografica_INEGI_{}{}.gpkg".format(
            self.p["nombre"], "" if ventana is None else "_recorte")))
        self.msg("Reuniendo la red hidrográfica en un GeoPackage ({})…".format(alcance))
        avisos = []
        capas = procesamiento.unir_vectores(
            fuentes, salida, ventana, lambda f: self._avance(peso, 0.8 + 0.2 * f), avisos,
            epsg_si_generico=_epsg_geografico(productos))
        self.revisar_cancelacion()
        for aviso in avisos:
            self.msg("  ⚠ Red hidrográfica — {}".format(aviso))
        if not capas:
            self.msg("  ⚠ La red hidrográfica descargada no tiene rasgos dentro del área; los archivos "
                     "completos quedaron en la carpeta red_hidrografica.")
            return
        self.msg("  ✓ {} — {}".format(os.path.basename(salida), ", ".join(
            "{} ({})".format(titulos.get(c["capa"], c["capa"]), c["objetos"]) for c in capas)))
        for c in capas:
            self.vectores.append(("{}|layername={}".format(salida, c["capa"]),
                                  "{} ({})".format(titulos.get(c["capa"], c["capa"]), self.p["nombre"]),
                                  c["clase"]))

    def _baja_red(self, producto, destino, peso, k, total):
        """Baja y descomprime el ZIP de una subcuenca; devuelve las rutas de sus SHP."""
        clave = producto["clave"]
        nombre_zip = "RedHidrografica_{}.zip".format(clave)
        ruta_zip = os.path.join(self.dir_descargas, nombre_zip)
        if not procesamiento.es_zip(ruta_zip):
            self.msg("[red {}/{}] {}: descargando la red hidrográfica {}…".format(
                k + 1, total, clave,
                "(" + producto["tam_txt"] + ")" if producto.get("tam_txt") else ""))

            def progreso_red(recibidos, totales):
                if totales and totales > 0:
                    self._avance(peso, 0.8 * (k + recibidos / float(totales)) / total)

            red.descargar(producto["url"], ruta_zip, self.feedback, progreso_red)
        else:
            self.msg("[red {}/{}] {}: se usa el ZIP ya descargado.".format(k + 1, total, clave))
        if not procesamiento.es_zip(ruta_zip):
            extracto = procesamiento.extracto_de_texto(ruta_zip)
            try:
                os.remove(ruta_zip)
            except OSError:
                pass
            raise procesamiento.ErrorProceso(
                "la descarga no es un ZIP válido. {}".format(extracto).strip())
        procesamiento.limpiar_carpeta(destino)
        procesamiento.extraer_zip(ruta_zip, destino)
        capas = procesamiento.archivos_shp(destino)
        if not capas:
            raise procesamiento.ErrorProceso(
                "el ZIP no trae archivos SHP (contiene: {}). El ZIP quedó en {}.".format(
                    procesamiento.listado_zip(ruta_zip) or "nada legible",
                    os.path.join("descargas", nombre_zip)))
        if not self.p.get("conservar"):
            try:
                os.remove(ruta_zip)
            except OSError:
                pass
        return capas

    # ---- cartas topográficas ---------------------------------------------
    @staticmethod
    def _describe_topo(item):
        edicion = catalogo.etiqueta_edicion_topo(item["producto"])
        return "{}{}".format(item["formato"]["nombre"], " de " + edicion if edicion else "")

    def _topo(self, items, peso_union):
        """Descarga las cartas topográficas marcadas y reúne los SHP de cada escala en un GeoPackage."""
        os.makedirs(self.dir_descargas, exist_ok=True)
        vectoriales = OrderedDict()          # escala -> [(ruta del SHP, nombre de capa)]
        for n, item in enumerate(items, 1):
            self.revisar_cancelacion()
            peso = self._peso_topo(item)
            etiqueta = "Carta {} {} ({})".format(claves.clave_como_inegi(item["clave"]),
                                                 claves.ETIQUETA_ESCALA[item["escala"]], item["modo"])
            # el archivo elegido y, si no sirve, los demás de la misma carta
            opciones = [item] + [dict(item, producto=a["producto"], formato=a["formato"])
                                 for a in item.get("alternativas") or []]
            for k, opcion in enumerate(opciones):
                self.revisar_cancelacion()
                try:
                    self._baja_topo(opcion, peso, n, len(items), vectoriales)
                    break
                except red.Cancelado:
                    raise
                except (red.ErrorRed, procesamiento.ErrorProceso, OSError, RuntimeError) as e:
                    self.revisar_cancelacion()
                    if k + 1 < len(opciones):
                        self.msg("  ✗ {} en {}: {} Se intenta con {}.".format(
                            etiqueta, self._describe_topo(opcion), e,
                            self._describe_topo(opciones[k + 1])))
                    else:
                        self.fallas.append("{}: {}".format(etiqueta, e))
                        self.msg("  ✗ {}: {}".format(etiqueta, e))
            self._cierra_paso(peso)
        for escala, peso in peso_union.items():
            self.revisar_cancelacion()
            fuentes = vectoriales.get(escala)
            if fuentes:
                try:
                    self._une_topo(escala, fuentes, peso)
                except red.Cancelado:
                    raise
                except (procesamiento.ErrorProceso, OSError, RuntimeError) as e:
                    self.revisar_cancelacion()
                    self.fallas.append("Cartas {} (vectorial): {}".format(
                        claves.ETIQUETA_ESCALA[escala], e))
                    self.msg("  ✗ Cartas {} (vectorial): {}".format(claves.ETIQUETA_ESCALA[escala], e))
            self._cierra_paso(peso)

    def _baja_topo(self, item, peso, n, total, vectoriales):
        """Baja un archivo de una carta topográfica y lo deja listo (imagen, SHP o PDF)."""
        clave, escala, modo = item["clave"], item["escala"], item["modo"]
        producto, formato = item["producto"], item["formato"]
        txt = claves.clave_como_inegi(clave)
        escala_txt = claves.ETIQUETA_ESCALA[escala]
        edicion = catalogo.etiqueta_edicion_topo(producto)
        marca = "[carta {}/{}] {} {}".format(n, total, txt, escala_txt)
        tam = " (" + formato["tam_txt"] + ")" if formato.get("tam_txt") else ""
        # rutas cortas: en Windows una ruta de más de 260 caracteres no se puede descomprimir
        carpeta_carta = os.path.join(self.p["carpeta"], "cartas_topograficas", txt)
        es_documento = formato["nombre"] in ("GEOPDF", "PDF")
        extension = ".pdf" if es_documento else ".zip"
        archivo = re.sub(r"[^0-9A-Za-z._-]+", "_", formato.get("archivo") or "").strip("._")
        if not archivo.lower().endswith(extension):
            archivo = "{}_{}{}".format(producto.get("upc") or "carta", formato["nombre"].lower(), extension)

        def progreso_red(recibidos, totales):
            if totales and totales > 0:
                self._avance(peso, 0.85 * recibidos / float(totales))

        if es_documento:
            destino = os.path.join(carpeta_carta, "{}_{}".format(txt, archivo))
            if procesamiento.es_pdf(destino):
                self.msg("{}: el {} ya estaba descargado, se reutiliza.".format(marca, formato["nombre"]))
            else:
                self.msg("{}: descargando {}{}…".format(marca, self._describe_topo(item), tam))
                red.descargar(formato["url"], destino, self.feedback, progreso_red)
                if not procesamiento.es_pdf(destino):
                    extracto = procesamiento.extracto_de_texto(destino)
                    try:
                        os.remove(destino)
                    except OSError:
                        pass
                    raise procesamiento.ErrorProceso(
                        "la descarga no es un PDF válido. {}".format(extracto).strip())
            self.documentos.append(destino)
            self.msg("      ✓ {} — guardado en {}; los PDF no se cargan al proyecto.".format(
                os.path.basename(destino), os.path.relpath(carpeta_carta, self.p["carpeta"])))
            return

        subcarpeta = "{}_{}".format(formato["nombre"], re.sub(r"[^0-9A-Za-z]+", "_", edicion).strip("_") or
                                    producto.get("upc") or "carta")
        destino = os.path.join(carpeta_carta, subcarpeta)
        relativa = os.path.relpath(destino, self.p["carpeta"])

        def contenido():
            if not os.path.isdir(destino):
                return []
            if modo == "vectorial":
                return procesamiento.archivos_shp(destino)
            imagen = procesamiento.elegir_imagen(destino)
            return [imagen] if imagen else []

        hallado = contenido()
        if hallado:
            self.msg("{} ({}): ya estaba descargada, se reutiliza.".format(marca, modo))
        else:
            nombre_zip = "Carta_{}_{}".format(txt, archivo)
            ruta_zip = os.path.join(self.dir_descargas, nombre_zip)
            if not procesamiento.es_zip(ruta_zip):
                self.msg("{}: descargando {}{}…".format(marca, self._describe_topo(item), tam))
                red.descargar(formato["url"], ruta_zip, self.feedback, progreso_red)
            else:
                self.msg("{} ({}): se usa el ZIP ya descargado.".format(marca, modo))
            if not procesamiento.es_zip(ruta_zip):
                extracto = procesamiento.extracto_de_texto(ruta_zip)
                try:
                    os.remove(ruta_zip)
                except OSError:
                    pass
                raise procesamiento.ErrorProceso(
                    "la descarga no es un ZIP válido. {}".format(extracto).strip())
            procesamiento.limpiar_carpeta(destino)
            try:
                procesamiento.extraer_zip(ruta_zip, destino)
                hallado = contenido()
                if not hallado:
                    raise procesamiento.ErrorProceso("el ZIP no trae {} (contiene: {})".format(
                        "archivos SHP" if modo == "vectorial" else "una imagen que se pueda abrir",
                        procesamiento.listado_zip(ruta_zip) or "nada legible"))
            except (procesamiento.ErrorProceso, OSError, RuntimeError) as e:
                procesamiento.limpiar_carpeta(destino)
                # el ZIP se conserva para poder revisarlo a mano
                raise procesamiento.ErrorProceso("{}. El ZIP quedó en {}.".format(
                    str(e).rstrip("."), os.path.join("descargas", nombre_zip)))
            if not self.p.get("conservar"):
                try:
                    os.remove(ruta_zip)
                except OSError:
                    pass
        self._avance(peso, 0.9)

        if modo == "vectorial":
            fuentes = vectoriales.setdefault(escala, [])
            for ruta in hallado:
                fuentes.append((ruta, catalogo.capa_de_archivo_topo(os.path.basename(ruta), clave)))
            self.msg("      ✓ {} {}: {} capa(s) SHP{} en {}".format(
                txt, escala_txt, len(hallado), ", edición " + edicion if edicion else "", relativa))
            return

        imagen = hallado[0]
        ruta_capa, info = procesamiento.preparar_imagen(
            imagen, claves.zona_utm_de_clave(clave), producto.get("datum", ""))
        notas = []
        if info["epsg_asignado"]:
            notas.append("se asignó EPSG:{} por el datum del catálogo, «{}»".format(
                info["epsg_asignado"], producto.get("datum") or "sin dato"))
        if not info["georreferenciada"]:
            notas.append("no trae coordenadas: se guarda pero no se carga al proyecto")
            self.documentos.append(imagen)
        else:
            if not info["srs"]:
                notas.append("no declara sistema de referencia: asígnalo en QGIS (UTM zona {}, datum «{}»)"
                             .format(claves.zona_utm_de_clave(clave), producto.get("datum") or "ver ficha"))
            self.salidas.append((ruta_capa, "Carta {} {}{}".format(
                txt, escala_txt, " (" + edicion + ")" if edicion else "")))
        self.msg("      {} {} — {} x {} píxeles, {}{} — en {}".format(
            "✓" if info["georreferenciada"] else "⚠", os.path.basename(imagen), info["ancho"],
            info["alto"], info["srs"] or "sin SRC", " (" + "; ".join(notas) + ")" if notas else "",
            relativa))

    def _une_topo(self, escala, fuentes, peso):
        """Reúne los SHP de las cartas de una escala en un GeoPackage (una capa por tipo de rasgo)."""
        recortar = bool(self.p.get("recortar_topo"))
        escala_txt = claves.ETIQUETA_ESCALA[escala]
        salida = self._libre(os.path.join(
            self.p["carpeta"], "CartaTopografica_{}_INEGI_{}.gpkg".format(escala, self.p["nombre"])))
        self.msg("Reuniendo los datos vectoriales de las cartas {} en un GeoPackage{}…".format(
            escala_txt, " (sólo lo que toca el área)" if recortar else ""))
        avisos = []
        capas = procesamiento.unir_vectores(
            fuentes, salida, self.p["bbox"] if recortar else None,
            lambda f: self._avance(peso, f), avisos)
        self.revisar_cancelacion()
        for aviso in avisos:
            self.msg("  ⚠ Cartas {} — {}".format(escala_txt, aviso))
        if not capas:
            self.msg("  ⚠ Los datos vectoriales {} no tienen rasgos dentro del área; los SHP completos "
                     "quedaron en la carpeta cartas_topograficas.".format(escala_txt))
            return
        self.msg("  ✓ {} — {} capa(s), {} rasgo(s)".format(
            os.path.basename(salida), len(capas), sum(c["objetos"] for c in capas)))
        grupo = "Carta topográfica {} ({})".format(escala_txt, self.p["nombre"])
        self.grupos.append((grupo, [("{}|layername={}".format(salida, c["capa"]), c["capa"], c["clase"])
                                    for c in capas]))
