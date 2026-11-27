# -*- coding: utf-8 -*-
"""Ventana del complemento: área, búsqueda de disponibilidad y descarga."""

import logging
import math
import os
import re
import sys

from qgis.core import (Qgis, QgsApplication, QgsCategorizedSymbolRenderer, QgsCoordinateReferenceSystem,
                       QgsCoordinateTransform, QgsLineSymbol, QgsMapLayerProxyModel, QgsPalLayerSettings,
                       QgsProject, QgsProperty, QgsRasterLayer, QgsRendererCategory, QgsSettings,
                       QgsTextBufferSettings, QgsTextFormat, QgsVectorLayer, QgsVectorLayerSimpleLabeling)
from qgis.gui import QgsFileWidget, QgsMapLayerComboBox
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox,
                                 QDialog, QDoubleSpinBox, QFileDialog, QFrame, QGridLayout,
                                 QGroupBox, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox,
                                 QPlainTextEdit, QProgressBar, QPushButton, QScrollArea,
                                 QSizePolicy, QTableWidget, QTableWidgetItem, QToolButton,
                                 QVBoxLayout, QWidget)

from . import catalogo, claves, red
from .tareas import TareaBusqueda, TareaDescarga

_LOG = logging.getLogger(__name__)

TITULO = "Descarga MDE INEGI"
CLAVE_AJUSTES = "descarga_mde_inegi/"
LIMITE_MEXICO = (-119.0, 14.0, -86.0, 33.5)      # lon/lat aproximados del territorio
MB_PARA_CONFIRMAR = 1024.0

# Simbología de las capas principales de un conjunto topográfico:
# (fragmentos del nombre de la capa, clase de geometría, color RGB, grosor o tamaño en mm)
ESTILOS_TOPO = (
    (("curva",), "linea", (176, 124, 72), 0.15),
    (("corriente", "canal", "acueducto"), "linea", (31, 120, 180), 0.3),
    (("cuerpo_agua", "cuerpo_de_agua", "presa", "estanque", "laguna"), "poligono", (166, 206, 227), None),
    (("carretera",), "linea", (200, 45, 45), 0.5),
    (("camino", "calle", "vialidad"), "linea", (110, 110, 110), 0.25),
    (("via_ferrea", "ferrocarril"), "linea", (30, 30, 30), 0.4),
    (("urbana", "manzana", "localidad"), "poligono", (236, 214, 190), None),
    (("localidad",), "punto", (50, 50, 50), 1.8),
)


def _filtro_capas_vectoriales():
    for obtener in (lambda: Qgis.LayerFilter.VectorLayer,                 # QGIS >= 3.34
                    lambda: QgsMapLayerProxyModel.Filter.VectorLayer):    # QGIS 3.22 - 3.32
        try:
            return obtener()
        except AttributeError:
            continue
    return None


def version_complemento():
    """Versión del complemento, leída de su metadata.txt ('' si no se puede leer)."""
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "metadata.txt"),
                  encoding="utf-8") as f:
            for linea in f:
                nombre, _igual, valor = linea.partition("=")
                if nombre.strip().lower() == "version":
                    return valor.strip()
    except (OSError, UnicodeDecodeError):
        pass
    return ""


def entorno():
    """
    Una línea con las versiones con que corre el complemento (QGIS, Qt, Python,
    GDAL y sistema), para la bitácora.  Es sólo informativa: lo que no se pueda
    averiguar se omite.
    """
    partes = ["{} {}".format(TITULO, version_complemento()).strip()]
    for etiqueta, obtener in (("QGIS", lambda: Qgis.QGIS_VERSION), ("Qt", _version_qt),
                              ("Python", lambda: sys.version.split()[0]), ("GDAL", _version_gdal),
                              ("", _sistema)):
        try:
            valor = str(obtener() or "").strip()
        except Exception:                          # noqa: BLE001
            valor = ""
        if valor:
            partes.append("{} {}".format(etiqueta, valor).strip())
    return " · ".join(partes)


def _version_qt():
    from qgis.PyQt.QtCore import qVersion
    return qVersion()


def _version_gdal():
    from osgeo import gdal
    return gdal.VersionInfo("RELEASE_NAME")


def _sistema():
    from qgis.PyQt.QtCore import QSysInfo
    return QSysInfo.prettyProductName()


def _nombre_seguro(texto):
    """Nombre apto para archivo a partir del nombre de la capa."""
    texto = re.sub(r"[^0-9A-Za-zÁÉÍÓÚÜÑáéíóúüñ_-]+", "_", str(texto)).strip("_")
    return (texto[:40].strip("_")) or "area"


class _EtiquetaFija(QLabel):
    """Etiqueta con ajuste de línea y alto fijo.

    Un QLabel con ajuste de línea mete «alto según ancho» al diseño; dentro de un área
    desplazable eso obliga al contenido a tomar su alto preferido y aparece la barra
    aunque sobre espacio. Aquí el alto no depende del ancho.
    """

    def __init__(self, texto="", lineas=2, parent=None):
        super().__init__(texto, parent)
        self.setWordWrap(True)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(lineas * self.fontMetrics().lineSpacing() + 2)

    def hasHeightForWidth(self):
        return False

    def heightForWidth(self, ancho):
        return -1


class DialogoDescarga(QDialog):
    def __init__(self, iface, parent=None):
        super().__init__(parent if parent is not None else iface.mainWindow())
        self.iface = iface
        self.tarea = None
        self.resultado = None          # resultado de la última búsqueda
        self.contexto = None           # bbox y nombre con que se buscó
        self.items = []                # elementos listados en la tabla
        self._llenando = False
        self._ajustado = False         # el tamaño inicial se calcula al mostrarse por primera vez
        self._entorno_anotado = False  # las versiones se anotan en la bitácora una vez por sesión
        self.setWindowTitle("{} {}".format(TITULO, version_complemento()).strip())
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMinimizeButtonHint)
        self._construir()
        self._restaurar()
        self._estado(False)

    # ------------------------------------------------------------------ UI
    def _construir(self):
        # Todo va dentro de un área desplazable: en pantallas bajas (portátiles con escala
        # de 150 %) la ventana cabe completa y el contenido se recorre con la barra.
        exterior = QVBoxLayout(self)
        exterior.setContentsMargins(0, 0, 0, 0)
        self.area = QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setFrameShape(QFrame.Shape.NoFrame)
        contenido = QWidget()
        raiz = QVBoxLayout(contenido)
        self.area.setWidget(contenido)
        exterior.addWidget(self.area)

        # --- 1. área
        g_area = QGroupBox("1. Área de interés")
        l_area = QGridLayout(g_area)
        self.cmb_capa = QgsMapLayerComboBox()
        filtro = _filtro_capas_vectoriales()
        if filtro is not None:
            self.cmb_capa.setFilters(filtro)
        self.cmb_capa.setToolTip("Capa vectorial (shape del predio, cuenca, trazo…) que define el área")
        self.btn_abrir = QToolButton()
        self.btn_abrir.setText("Abrir shape…")
        self.btn_abrir.setToolTip("Cargar un archivo vectorial que todavía no está en el proyecto")
        self.btn_abrir.clicked.connect(self._abrir_archivo)
        self.chk_seleccion = QCheckBox("Sólo objetos seleccionados")
        self.spn_margen = QDoubleSpinBox()
        self.spn_margen.setRange(0.0, 50000.0)
        self.spn_margen.setDecimals(0)
        self.spn_margen.setSingleStep(50.0)
        self.spn_margen.setValue(100.0)
        self.spn_margen.setSuffix(" m")
        self.spn_margen.setToolTip("Franja adicional alrededor de la extensión de la capa")
        l_area.addWidget(QLabel("Capa:"), 0, 0)
        l_area.addWidget(self.cmb_capa, 0, 1, 1, 3)
        l_area.addWidget(self.btn_abrir, 0, 4)
        l_area.addWidget(self.chk_seleccion, 1, 1)
        l_area.addWidget(QLabel("Margen:"), 1, 2, Qt.AlignmentFlag.AlignRight)
        l_area.addWidget(self.spn_margen, 1, 3)
        l_area.setColumnStretch(1, 1)
        raiz.addWidget(g_area)

        # --- 2. modelos
        g_mod = QGroupBox("2. Qué buscar en INEGI")
        l_mod = QGridLayout(g_mod)
        self.chk_15 = QCheckBox("1.5 m")
        self.chk_5 = QCheckBox("5 m")
        self.chk_cem = QCheckBox("15 m (CEM)")
        self.chk_15.setToolTip("Modelo de alta resolución por carta 1:10 000 (cobertura parcial, zonas urbanas)")
        self.chk_5.setToolTip("Modelo LiDAR por carta 1:10 000 (cobertura parcial)")
        self.chk_cem.setToolTip("Continuo de Elevaciones Mexicano: cubre todo el país; se recorta al área")
        for chk in (self.chk_15, self.chk_5, self.chk_cem):
            chk.setChecked(True)
        self.cmb_tipo = QComboBox()
        self.cmb_tipo.addItem("Terreno (MDT)", "T")
        self.cmb_tipo.addItem("Superficie (MDS)", "S")
        self.cmb_tipo.setToolTip("Aplica a 1.5 m y 5 m. El CEM es siempre de terreno.")
        self.cmb_cem = QComboBox()
        self.cmb_cem.addItem("CEM 4.0", "4.0")
        self.cmb_cem.addItem("CEM 3.0", "3.0")
        self.chk_red = QCheckBox("Red hidrográfica 1:50 000")
        self.chk_red.setChecked(True)
        self.chk_red.setToolTip("Red hidrográfica escala 1:50 000 edición 2.0 de la subcuenca (o subcuencas) "
                                "donde cae el área: corrientes, puntos de drenaje, cuerpos de agua, nombres de "
                                "ríos y arroyos y el polígono de la subcuenca.\nSi el área no cae en ninguna "
                                "subcuenca (islas, franja de costa) se propone la más cercana.")
        self.txt_claves = QLineEdit()
        self.txt_claves.setPlaceholderText("Subcuencas (opcional): RH24Bf, RH24Be")
        self.txt_claves.setToolTip("Déjalo vacío: el servicio de mapas de INEGI dice en qué subcuenca cae el "
                                   "área.\nSi quieres otra, escribe aquí su clave (RH24Bf) o la de una cuenca "
                                   "completa (RH24B), separadas por comas.")
        self.chk_red.toggled.connect(self.txt_claves.setEnabled)
        self.chk_topo50 = QCheckBox("Carta topográfica 1:50 000")
        self.chk_topo20 = QCheckBox("1:20 000")
        self.chk_topo50.setChecked(True)
        self.chk_topo20.setChecked(True)
        self.chk_topo50.setToolTip("Carta topográfica escala 1:50 000 de las hojas que tocan el área "
                                   "(la edición más reciente del catálogo de INEGI)")
        self.chk_topo20.setToolTip("Carta topográfica escala 1:20 000 (cobertura parcial: sólo algunas zonas "
                                   "del país)")
        self.cmb_topo = QComboBox()
        self.cmb_topo.addItem("Imagen (TIF)", "imagen")
        self.cmb_topo.addItem("Vectorial (SHP)", "vectorial")
        self.cmb_topo.addItem("Imagen y vectorial", "ambos")
        self.cmb_topo.setToolTip("Imagen: la carta georreferenciada, como capa ráster.\n"
                                 "Vectorial: el conjunto de datos (curvas de nivel, hidrografía, vías, "
                                 "localidades…) reunido en un GeoPackage.")
        self.chk_topo50.toggled.connect(self._activa_topo)
        self.chk_topo20.toggled.connect(self._activa_topo)
        self.btn_buscar = QPushButton("Buscar disponibilidad en INEGI")
        self.btn_buscar.clicked.connect(self.buscar)
        l_mod.addWidget(self.chk_15, 0, 0)
        l_mod.addWidget(self.chk_5, 0, 1)
        l_mod.addWidget(self.chk_cem, 0, 2)
        l_mod.addWidget(self.cmb_cem, 0, 3)
        l_mod.addWidget(QLabel("Tipo:"), 0, 4, Qt.AlignmentFlag.AlignRight)
        l_mod.addWidget(self.cmb_tipo, 0, 5)
        l_mod.addWidget(self.chk_red, 1, 0, 1, 3)
        l_mod.addWidget(self.txt_claves, 1, 3, 1, 3)
        l_mod.addWidget(self.chk_topo50, 2, 0, 1, 3)
        l_mod.addWidget(self.chk_topo20, 2, 3)
        l_mod.addWidget(self.cmb_topo, 2, 4, 1, 2)
        l_mod.addWidget(self.btn_buscar, 3, 0, 1, 6)
        l_mod.setColumnStretch(4, 1)
        raiz.addWidget(g_mod)

        # --- tabla de resultados
        self.tabla = QTableWidget(0, 5)
        self.tabla.setHorizontalHeaderLabels(["Producto", "Clave", "Edición", "Formato", "Tamaño"])
        self.tabla.verticalHeader().setVisible(False)
        self.tabla.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.tabla.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.tabla.setAlternatingRowColors(True)
        self.tabla.setMinimumHeight(104)
        self.tabla.verticalHeader().setDefaultSectionSize(self.fontMetrics().height() + 10)
        cab = self.tabla.horizontalHeader()
        cab.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3, 4):
            cab.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.tabla.itemChanged.connect(self._actualiza_resumen)
        raiz.addWidget(self.tabla, 3)

        fila = QHBoxLayout()
        self.lbl_resumen = _EtiquetaFija("Aún no se ha buscado.", 2)
        self.btn_todo = QToolButton()
        self.btn_todo.setText("Marcar todo")
        self.btn_todo.clicked.connect(lambda: self._marcar(True))
        self.btn_nada = QToolButton()
        self.btn_nada.setText("Desmarcar")
        self.btn_nada.clicked.connect(lambda: self._marcar(False))
        fila.addWidget(self.lbl_resumen, 1)
        fila.addWidget(self.btn_todo)
        fila.addWidget(self.btn_nada)
        raiz.addLayout(fila)

        # --- 3. salida
        g_sal = QGroupBox("3. Salida")
        l_sal = QGridLayout(g_sal)
        self.w_carpeta = QgsFileWidget()
        self.w_carpeta.setStorageMode(red.enum(QgsFileWidget, "StorageMode", "GetDirectory"))
        self.w_carpeta.setDialogTitle("Carpeta donde se guardan las descargas")
        self.chk_unir = QCheckBox("Unir las cartas en un mosaico")
        self.chk_recortar = QCheckBox("Recortar al área")
        self.chk_utm = QCheckBox("CEM también en UTM (15 m)")
        self.chk_cargar = QCheckBox("Agregar al proyecto")
        self.chk_conservar = QCheckBox("Conservar los ZIP descargados")
        self.chk_red_completa = QCheckBox("Red hidrográfica de toda la subcuenca")
        self.chk_unir.setToolTip("Un GeoTIFF por resolución. Las cartas sueltas quedan en la subcarpeta «cartas».")
        self.chk_recortar.setToolTip("Mosaicos: se recortan al rectángulo de la capa más el margen (requiere "
                                     "«Unir las cartas»).\nCartas vectoriales: sólo se dejan los rasgos que tocan "
                                     "ese rectángulo, sin cortarlos.\nLas imágenes de las cartas topográficas se "
                                     "entregan completas, y la red hidrográfica tiene su propia casilla.")
        self.chk_red_completa.setToolTip("Marcada: la red completa de la subcuenca donde cae el área, para ver las "
                                         "corrientes de los alrededores y hacia dónde escurren.\nSin marcar: sólo "
                                         "los tramos que tocan el área y, si por ella no pasa ninguna corriente, "
                                         "los más cercanos.")
        self.chk_utm.setToolTip("El CEM se entrega en coordenadas geográficas; además se reproyecta a la zona UTM "
                                "del área (ITRF2008 para el CEM 4.0, ITRF92 para el 3.0)")
        for chk in (self.chk_unir, self.chk_recortar, self.chk_utm, self.chk_cargar, self.chk_red_completa):
            chk.setChecked(True)
        l_sal.addWidget(QLabel("Carpeta:"), 0, 0)
        l_sal.addWidget(self.w_carpeta, 0, 1, 1, 3)
        l_sal.addWidget(self.chk_unir, 1, 1)
        l_sal.addWidget(self.chk_recortar, 1, 2)
        l_sal.addWidget(self.chk_cargar, 1, 3)
        l_sal.addWidget(self.chk_utm, 2, 1)
        l_sal.addWidget(self.chk_conservar, 2, 2, 1, 2)
        l_sal.addWidget(self.chk_red_completa, 3, 1, 1, 3)
        l_sal.setColumnStretch(1, 1)
        l_sal.setColumnStretch(2, 1)
        l_sal.setColumnStretch(3, 1)
        raiz.addWidget(g_sal)

        # --- botones y avance
        fila = QHBoxLayout()
        self.btn_descargar = QPushButton("Descargar lo marcado")
        self.btn_descargar.clicked.connect(self.descargar)
        self.btn_cancelar = QPushButton("Cancelar")
        self.btn_cancelar.clicked.connect(self.cancelar)
        self.btn_cerrar = QPushButton("Cerrar")
        self.btn_cerrar.clicked.connect(self.close)
        for boton in (self.btn_buscar, self.btn_descargar, self.btn_cancelar, self.btn_cerrar):
            boton.setAutoDefault(False)        # Intro en un campo no dispara botones
        fila.addWidget(self.btn_descargar, 1)
        fila.addWidget(self.btn_cancelar)
        fila.addWidget(self.btn_cerrar)
        raiz.addLayout(fila)

        self.barra = QProgressBar()
        self.barra.setRange(0, 100)
        self.barra.setValue(0)
        raiz.addWidget(self.barra)

        self.bitacora = QPlainTextEdit()
        self.bitacora.setReadOnly(True)
        self.bitacora.setMaximumBlockCount(3000)
        self.bitacora.setMinimumHeight(64)
        self.bitacora.setPlaceholderText("Aquí aparece el detalle de la consulta y de la descarga.")
        raiz.addWidget(self.bitacora, 2)

        pie = QLabel('Datos: <a href="https://www.inegi.org.mx/">INEGI</a> (elevaciones, red hidrográfica y '
                     'cartas topográficas). Cita la fuente al usarlos.')
        pie.setOpenExternalLinks(True)
        pie.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        raiz.addWidget(pie)
        self.resize(600, 680)

        # si cambia lo que define la búsqueda, los resultados dejan de valer
        self.cmb_capa.layerChanged.connect(self._invalidar)
        self.chk_seleccion.toggled.connect(self._invalidar)
        self.spn_margen.valueChanged.connect(self._invalidar)
        self.cmb_tipo.currentIndexChanged.connect(self._invalidar)
        self.cmb_cem.currentIndexChanged.connect(self._invalidar)
        for chk in (self.chk_15, self.chk_5, self.chk_cem, self.chk_red, self.chk_topo50, self.chk_topo20):
            chk.toggled.connect(self._invalidar)
        self.txt_claves.textChanged.connect(self._invalidar)
        self.cmb_topo.currentIndexChanged.connect(self._invalidar)

    def _activa_topo(self, *_args):
        self.cmb_topo.setEnabled(self.tarea is None and
                                 (self.chk_topo50.isChecked() or self.chk_topo20.isChecked()))

    def showEvent(self, evento):
        if not self._ajustado:
            self._ajustado = True
            self._tamano_inicial()
        super().showEvent(evento)          # QDialog centra la ventana con el tamaño ya definido

    def _tamano_inicial(self):
        """Alto para verlo todo sin barra de desplazamiento, sin pasarse de la pantalla."""
        contenido = self.area.widget()
        contenido.ensurePolished()
        raiz = contenido.layout()
        raiz.activate()
        minimo = raiz.minimumSize()
        ancho = max(600, minimo.width())
        alto = minimo.height() + 110       # holgura para la tabla y la bitácora
        pantalla = None
        try:
            pantalla = self.iface.mainWindow().screen()
        except Exception:
            pantalla = None
        if pantalla is None:
            pantalla = QApplication.primaryScreen()
        if pantalla is not None:
            disponible = pantalla.availableGeometry()
            ancho = min(ancho, max(320, disponible.width() - 24))
            alto = min(alto, max(320, disponible.height() - 48))     # sitio para la barra de título
        self.resize(ancho, alto)

    # ----------------------------------------------------------- ajustes
    def _restaurar(self):
        s = QgsSettings()
        carpeta = s.value(CLAVE_AJUSTES + "carpeta", "", type=str)
        if not carpeta:
            base = QgsProject.instance().homePath() or os.path.expanduser("~")
            carpeta = os.path.join(base, "MDE_INEGI")
        self.w_carpeta.setFilePath(carpeta)
        self.spn_margen.setValue(s.value(CLAVE_AJUSTES + "margen", 100.0, type=float))
        for nombre, chk in self._casillas().items():
            chk.setChecked(s.value(CLAVE_AJUSTES + nombre, chk.isChecked(), type=bool))
        self.txt_claves.setText(s.value(CLAVE_AJUSTES + "claves_red", "", type=str))
        self.txt_claves.setEnabled(self.chk_red.isChecked())
        posicion = self.cmb_topo.findData(s.value(CLAVE_AJUSTES + "topo_modo", "imagen", type=str))
        self.cmb_topo.setCurrentIndex(max(0, posicion))
        self._activa_topo()

    def _guardar(self):
        s = QgsSettings()
        s.setValue(CLAVE_AJUSTES + "carpeta", self.w_carpeta.filePath())
        s.setValue(CLAVE_AJUSTES + "margen", self.spn_margen.value())
        for nombre, chk in self._casillas().items():
            s.setValue(CLAVE_AJUSTES + nombre, chk.isChecked())
        s.setValue(CLAVE_AJUSTES + "claves_red", self.txt_claves.text().strip())
        s.setValue(CLAVE_AJUSTES + "topo_modo", self.cmb_topo.currentData())

    def _casillas(self):
        return {"res_1_5": self.chk_15, "res_5": self.chk_5, "res_15": self.chk_cem, "red": self.chk_red,
                "topo_50k": self.chk_topo50, "topo_20k": self.chk_topo20, "unir": self.chk_unir,
                "recortar": self.chk_recortar, "cem_utm": self.chk_utm, "cargar": self.chk_cargar,
                "conservar": self.chk_conservar, "red_completa": self.chk_red_completa}

    # ------------------------------------------------------------ apoyo
    def _log(self, texto):
        self.bitacora.appendPlainText(texto)

    def _estado(self, ocupado):
        """Habilita o bloquea controles según haya una tarea en curso."""
        for w in (self.cmb_capa, self.btn_abrir, self.chk_seleccion, self.spn_margen, self.chk_15,
                  self.chk_5, self.chk_cem, self.cmb_tipo, self.cmb_cem, self.btn_buscar,
                  self.w_carpeta, self.chk_unir, self.chk_recortar, self.chk_utm, self.chk_cargar,
                  self.chk_conservar, self.chk_red_completa, self.btn_todo, self.btn_nada, self.tabla,
                  self.chk_red, self.chk_topo50, self.chk_topo20):
            w.setEnabled(not ocupado)
        self.txt_claves.setEnabled(not ocupado and self.chk_red.isChecked())
        self.cmb_topo.setEnabled(not ocupado and (self.chk_topo50.isChecked() or self.chk_topo20.isChecked()))
        self.btn_descargar.setEnabled(not ocupado and bool(self.items))
        self.btn_cancelar.setEnabled(ocupado)

    def _invalidar(self, *_args):
        """Descarta los resultados cuando cambian la capa, el margen o lo que se busca."""
        if self.tarea is not None or not (self.items or self.resultado):
            return
        self.items = []
        self.resultado = None
        self.contexto = None
        self._llenando = True
        self.tabla.setRowCount(0)
        self._llenando = False
        self.lbl_resumen.setText("Cambiaron los datos de la búsqueda: vuelve a buscar.")
        self.btn_descargar.setEnabled(False)

    def _abrir_archivo(self):
        ruta, _filtro = QFileDialog.getOpenFileName(
            self, "Abrir capa vectorial", QgsSettings().value(CLAVE_AJUSTES + "ultima_capa", "", type=str),
            "Vectoriales (*.shp *.gpkg *.kml *.kmz *.geojson *.json *.dxf *.tab *.gml);;Todos los archivos (*)")
        if not ruta:
            return
        QgsSettings().setValue(CLAVE_AJUSTES + "ultima_capa", os.path.dirname(ruta))
        capa = self.iface.addVectorLayer(ruta, os.path.splitext(os.path.basename(ruta))[0], "ogr")
        if capa is None or not capa.isValid():
            QMessageBox.warning(self, TITULO, "No se pudo abrir el archivo:\n{}".format(ruta))
            return
        self.cmb_capa.setLayer(capa)

    def _area(self):
        """Rectángulo geográfico (con margen) y nombre base a partir de la capa elegida."""
        capa = self.cmb_capa.currentLayer()
        if capa is None or not capa.isValid():
            raise ValueError("Elige una capa vectorial (o usa «Abrir shape…»).")
        if not capa.crs().isValid():
            raise ValueError("La capa no tiene sistema de referencia de coordenadas definido.")
        if self.chk_seleccion.isChecked():
            if capa.selectedFeatureCount() == 0:
                raise ValueError("La capa no tiene objetos seleccionados.")
            ext = capa.boundingBoxOfSelected()
        else:
            if capa.featureCount() == 0:
                raise ValueError("La capa está vacía.")
            capa.updateExtents()
            ext = capa.extent()
        valores = [ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()]
        if not all(math.isfinite(v) for v in valores) or ext.xMinimum() > ext.xMaximum():
            raise ValueError("La capa no tiene una extensión válida.")
        geo = QgsCoordinateReferenceSystem("EPSG:4326")
        if capa.crs() != geo:
            transformacion = QgsCoordinateTransform(capa.crs(), geo, QgsProject.instance())
            try:
                ext = transformacion.transformBoundingBox(ext)
            except Exception as e:                 # QgsCsException
                raise ValueError("No se pudo transformar la extensión de la capa a "
                                 "coordenadas geográficas: {}".format(e))
        xmin, ymin, xmax, ymax = ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()
        if not all(math.isfinite(v) for v in (xmin, ymin, xmax, ymax)):
            raise ValueError("La extensión de la capa no se pudo convertir a longitud/latitud.")
        if (xmax < LIMITE_MEXICO[0] or xmin > LIMITE_MEXICO[2] or
                ymax < LIMITE_MEXICO[1] or ymin > LIMITE_MEXICO[3]):
            raise ValueError("El área queda fuera de México ({:.4f}, {:.4f}). Revisa el sistema de "
                             "referencia de la capa.".format((xmin + xmax) / 2, (ymin + ymax) / 2))
        margen = self.spn_margen.value()
        latitud = (ymin + ymax) / 2.0
        dlat = margen / 111320.0
        dlon = margen / (111320.0 * max(0.2, math.cos(math.radians(latitud))))
        return (xmin - dlon, ymin - dlat, xmax + dlon, ymax + dlat), _nombre_seguro(capa.name())

    def _avance(self, porcentaje):
        self.barra.setValue(int(porcentaje))

    def _lanzar(self, tarea, al_terminar):
        self.tarea = tarea
        tarea.mensaje.connect(self._log)
        tarea.progressChanged.connect(self._avance)
        tarea.finalizada.connect(al_terminar)
        self.barra.setValue(0)
        self._estado(True)
        QgsApplication.taskManager().addTask(tarea)

    # ---------------------------------------------------------- búsqueda
    def buscar(self):
        if self.tarea is not None:
            return
        try:
            bbox, nombre = self._area()
        except ValueError as e:
            QMessageBox.warning(self, TITULO, str(e))
            return
        resoluciones = [r for r, chk in (("1.5", self.chk_15), ("5", self.chk_5)) if chk.isChecked()]
        con_red = self.chk_red.isChecked()
        escalas_topo = [e for e, chk in (("50k", self.chk_topo50), ("20k", self.chk_topo20)) if chk.isChecked()]
        modo_topo = self.cmb_topo.currentData()
        modos_topo = list(catalogo.MODOS_TOPO) if modo_topo == "ambos" else [modo_topo]
        if not resoluciones and not self.chk_cem.isChecked() and not con_red and not escalas_topo:
            QMessageBox.warning(self, TITULO, "Marca al menos una resolución, la red hidrográfica o una "
                                              "carta topográfica.")
            return
        claves_red, no_validas = catalogo.claves_red_de_texto(self.txt_claves.text()) if con_red else ([], [])
        if no_validas:
            QMessageBox.warning(self, TITULO, "No reconozco estas claves de subcuenca: {}.\n\nVan como RH24Bf "
                                "(región 24, cuenca B, subcuenca f) o RH24B para la cuenca completa."
                                .format(", ".join(no_validas)))
            return
        self._guardar()
        self.items = []
        self.resultado = None
        self.contexto = {"bbox": bbox, "nombre": nombre}
        self._llenando = True
        self.tabla.setRowCount(0)
        self._llenando = False
        self.lbl_resumen.setText("Consultando a INEGI…")
        if not self._entorno_anotado:
            self._entorno_anotado = True
            self._log(entorno())
        self._log("— Búsqueda para «{}»: lon {:.5f} a {:.5f}, lat {:.5f} a {:.5f} (margen {:.0f} m)".format(
            nombre, bbox[0], bbox[2], bbox[1], bbox[3], self.spn_margen.value()))
        self._lanzar(TareaBusqueda({"bbox": bbox, "resoluciones": resoluciones,
                                    "mod": self.cmb_tipo.currentData(),
                                    "cem": self.chk_cem.isChecked(),
                                    "version_cem": self.cmb_cem.currentData(),
                                    "red": con_red, "claves_red": claves_red,
                                    "topo_escalas": escalas_topo,
                                    "topo_modos": modos_topo if escalas_topo else []}),
                     self._fin_busqueda)

    def _fin_busqueda(self, ok):
        tarea, self.tarea = self.tarea, None
        self.barra.setValue(100 if ok else 0)
        if not ok:
            self._estado(False)
            if tarea.cancelada and not tarea.error:
                self._log("Búsqueda cancelada.")
                self.lbl_resumen.setText("Búsqueda cancelada.")
            elif tarea.detalle:                    # falla no prevista: no es la conexión
                self._log("✗ {}".format(tarea.error))
                self._log(tarea.detalle.rstrip())
                self.lbl_resumen.setText("La búsqueda se interrumpió.")
                QMessageBox.warning(self, TITULO, "La búsqueda se interrumpió por una falla inesperada:\n\n{}"
                                    "\n\nEl detalle quedó en la bitácora, al pie de esta ventana."
                                    .format(tarea.error))
            else:
                self._log("✗ {}".format(tarea.error))
                self.lbl_resumen.setText("No se pudo consultar a INEGI.")
                QMessageBox.warning(self, TITULO, "No se pudo consultar a INEGI:\n\n{}\n\nRevisa tu conexión "
                                    "a internet (o el proxy configurado en QGIS) e inténtalo de nuevo."
                                    .format(tarea.error))
            return
        self.resultado = tarea.resultado
        for aviso in self.resultado["avisos"]:
            self._log("⚠ {}".format(aviso))
        for res, faltantes in self.resultado["sin_cobertura"].items():
            if faltantes:
                self._log("Sin cobertura de {} m en: {}".format(res, ", ".join(faltantes)))
        for escala, modo, faltantes in self.resultado.get("sin_topo") or []:
            self._log("Sin carta topográfica {} ({}) en: {}".format(
                claves.ETIQUETA_ESCALA.get(escala, escala), modo, ", ".join(faltantes)))
        self._llenar_tabla()
        self._estado(False)
        if not self.items:
            mensaje = "INEGI no tiene, para esta área, nada de lo que marcaste."
            if self.resultado["avisos"]:
                mensaje += "\n\n" + "\n".join(self.resultado["avisos"])
            QMessageBox.information(self, TITULO, mensaje)

    def _llenar_tabla(self):
        self.items = []
        cartas = sorted(self.resultado["cartas"], key=lambda c: (float(c["res"]), c["clave"]))
        for c in cartas:
            formato, producto = c["formato"], c["producto"]
            self.items.append({
                "tipo": "carta", "dato": c, "mb": formato.get("tam_mb") or 0.0,
                "celdas": ["{} {} m".format(catalogo.ETIQUETA_TIPO.get(c["mod"], c["mod"]), c["res"]),
                           c["clave"], str(producto.get("edicion") or ""), formato["nombre"],
                           formato.get("tam_txt") or "—"],
                "ayuda": producto.get("titulo") or ""})
        cem = self.resultado.get("cem")
        if cem:
            self.items.append({
                "tipo": "cem", "dato": cem, "mb": cem["mb"],
                "celdas": ["CEM {} · 15 m".format(cem["version"]), "recorte del área", "", "GeoTIFF",
                           "≈ {:.1f} MB".format(cem["mb"])],
                "ayuda": "Continuo de Elevaciones Mexicano {} (15 m), recortado al área por el servicio "
                         "WCS de INEGI".format(cem["version"])})
        for p in self.resultado.get("red") or []:
            nombre = p.get("subcuenca") or p.get("nombre") or ""
            self.items.append({
                "tipo": "red", "dato": p, "mb": p.get("tam_mb") or 0.0,
                "celdas": ["Red hidrográfica" + (" · " + nombre if nombre else ""), p["clave"],
                           str(p.get("edicion") or ""), "SHP", p.get("tam_txt") or "—"],
                "ayuda": p.get("titulo") or ""})
        for c in self.resultado.get("topo") or []:
            formato, producto = c["formato"], c["producto"]
            self.items.append({
                "tipo": "topo", "dato": c, "mb": formato.get("tam_mb") or 0.0,
                "celdas": ["Carta topográfica {} · {}".format(
                               claves.ETIQUETA_ESCALA.get(c["escala"], c["escala"]), c["modo"]),
                           claves.clave_como_inegi(c["clave"]), catalogo.etiqueta_edicion_topo(producto),
                           formato["nombre"], formato.get("tam_txt") or "—"],
                "ayuda": producto.get("titulo") or ""})
        self._llenando = True
        self.tabla.setRowCount(len(self.items))
        for fila, item in enumerate(self.items):
            for col, texto in enumerate(item["celdas"]):
                celda = QTableWidgetItem(texto)
                celda.setToolTip(item["ayuda"])
                banderas = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                if col == 0:
                    banderas |= Qt.ItemFlag.ItemIsUserCheckable
                    celda.setFlags(banderas)
                    celda.setCheckState(Qt.CheckState.Checked)
                else:
                    celda.setFlags(banderas)
                    if col == 4:
                        celda.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.tabla.setItem(fila, col, celda)
        self._llenando = False
        self._actualiza_resumen()

    def _marcados(self):
        marcados = []
        for fila, item in enumerate(self.items):
            celda = self.tabla.item(fila, 0)
            if celda is not None and celda.checkState() == Qt.CheckState.Checked:
                marcados.append(item)
        return marcados

    def _marcar(self, valor):
        self._llenando = True
        estado = Qt.CheckState.Checked if valor else Qt.CheckState.Unchecked
        for fila in range(self.tabla.rowCount()):
            self.tabla.item(fila, 0).setCheckState(estado)
        self._llenando = False
        self._actualiza_resumen()

    def _actualiza_resumen(self, *_args):
        if self._llenando:
            return
        if not self.items:
            self.lbl_resumen.setText("Sin datos disponibles para el área." if self.resultado
                                     else "Aún no se ha buscado.")
            self.btn_descargar.setEnabled(False)
            return
        marcados = self._marcados()
        cartas = [i for i in marcados if i["tipo"] == "carta"]
        partes = []
        for res in ("1.5", "5"):
            n = len([i for i in cartas if i["dato"]["res"] == res])
            if n:
                partes.append("MDE {} m ({})".format(res, n))
        if any(i["tipo"] == "cem" for i in marcados):
            partes.append("CEM 15 m")
        n_red = len([i for i in marcados if i["tipo"] == "red"])
        if n_red:
            partes.append("red hidrográfica ({})".format(n_red))
        n_topo = len([i for i in marcados if i["tipo"] == "topo"])
        if n_topo:
            partes.append("cartas topográficas ({})".format(n_topo))
        total = sum(i["mb"] for i in marcados)
        if partes:
            texto = "Marcado: {} — ≈ {:.0f} MB".format(", ".join(partes), total)
        else:
            texto = "Nada marcado."
        self.lbl_resumen.setText(texto)
        self.lbl_resumen.setToolTip(texto)
        self.btn_descargar.setEnabled(bool(marcados) and self.tarea is None)

    # ---------------------------------------------------------- descarga
    def descargar(self):
        if self.tarea is not None or not self.contexto:
            return
        marcados = self._marcados()
        if not marcados:
            QMessageBox.information(self, TITULO, "Marca en la tabla lo que quieres descargar.")
            return
        carpeta = self.w_carpeta.filePath().strip()
        if not carpeta:
            QMessageBox.warning(self, TITULO, "Indica la carpeta de salida.")
            return
        try:
            os.makedirs(carpeta, exist_ok=True)
        except OSError as e:
            QMessageBox.warning(self, TITULO, "No se pudo crear la carpeta de salida:\n{}".format(e))
            return
        total = sum(i["mb"] for i in marcados)
        if total > MB_PARA_CONFIRMAR:
            respuesta = QMessageBox.question(
                self, TITULO, "La descarga es de aproximadamente {:.1f} GB. ¿Continuar?".format(total / 1024.0),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if respuesta != QMessageBox.StandardButton.Yes:
                return
        self._guardar()
        cem = next((i["dato"] for i in marcados if i["tipo"] == "cem"), None)
        self._log("— Descarga a {}".format(carpeta))
        self._lanzar(TareaDescarga({
            "cartas": [i["dato"] for i in marcados if i["tipo"] == "carta"], "cem": cem,
            "carpeta": carpeta, "nombre": self.contexto["nombre"], "bbox": self.contexto["bbox"],
            "unir": self.chk_unir.isChecked(),
            "recortar": self.chk_unir.isChecked() and self.chk_recortar.isChecked(),
            "cem_utm": self.chk_utm.isChecked(), "conservar": self.chk_conservar.isChecked(),
            "red": [i["dato"] for i in marcados if i["tipo"] == "red"],
            "recortar_red": not self.chk_red_completa.isChecked(),
            "topo": [i["dato"] for i in marcados if i["tipo"] == "topo"],
            "recortar_topo": self.chk_recortar.isChecked(),
            "en_uso": self._archivos_en_uso()}),
            self._fin_descarga)

    @staticmethod
    def _archivos_en_uso():
        """Archivos de las capas cargadas en el proyecto: una descarga nueva no debe pisarlos."""
        rutas = set()
        for capa in QgsProject.instance().mapLayers().values():
            try:
                fuente = str(capa.source()).split("|")[0]
                if fuente and os.path.isfile(fuente):
                    rutas.add(fuente)
            except Exception:                      # noqa: BLE001 - una capa rara no impide descargar
                _LOG.debug("No se pudo leer el archivo de una capa del proyecto", exc_info=True)
                continue
        return sorted(rutas)

    def _fin_descarga(self, ok):
        tarea, self.tarea = self.tarea, None
        self._estado(False)
        self._actualiza_resumen()
        if not ok:
            self.barra.setValue(0)
            if tarea.cancelada and not tarea.error:
                self._log("Descarga cancelada. Lo ya descargado queda en la carpeta de salida.")
            else:
                self._log("✗ {}".format(tarea.error))
                mensaje = "La descarga se interrumpió:\n\n{}".format(tarea.error)
                if tarea.detalle:                  # falla no prevista
                    self._log(tarea.detalle.rstrip())
                    mensaje += "\n\nEl detalle quedó en la bitácora, al pie de esta ventana."
                QMessageBox.critical(self, TITULO, mensaje)
            return
        self.barra.setValue(100)
        cargadas = 0
        cargar = self.chk_cargar.isChecked()
        # Directo al proyecto: con iface.addRasterLayer / addVectorLayer QGIS detiene todo para
        # preguntar qué transformación de datum usar (ITRF92 contra el SRC del proyecto).
        if cargar:
            for ruta, nombre in tarea.salidas:
                capa = QgsRasterLayer(ruta, nombre)
                if capa.isValid():
                    QgsProject.instance().addMapLayer(capa)
                    cargadas += 1
                else:
                    self._log("⚠ No se pudo cargar {} al proyecto.".format(ruta))
        vectores = list(tarea.vectores)
        if cargar and vectores:
            cargadas += self._cargar_red(vectores)
        grupos = list(getattr(tarea, "grupos", None) or [])
        if cargar:
            for nombre_grupo, capas in grupos:
                cargadas += self._cargar_grupo(nombre_grupo, capas)
        documentos = list(getattr(tarea, "documentos", None) or [])
        if documentos:
            self._log("Guardado(s) sin cargar al proyecto: {} archivo(s) — {}".format(
                len(documentos), ", ".join(os.path.basename(d) for d in documentos[:6]) +
                (" …" if len(documentos) > 6 else "")))
        listos = len(tarea.salidas) + len(vectores) + sum(len(capas) for _g, capas in grupos)
        self._log("Listo: {} capa(s) en {}".format(listos, self.w_carpeta.filePath()))
        if tarea.fallas:
            self._log("Con {} falla(s):".format(len(tarea.fallas)))
            for falla in tarea.fallas:
                self._log("  • {}".format(falla))
            nivel = red.enum(Qgis, "MessageLevel", "Warning")
            texto = "{} capa(s) listas, {} con falla (ver detalle en la ventana).".format(
                listos, len(tarea.fallas))
        else:
            nivel = red.enum(Qgis, "MessageLevel", "Success")
            texto = "{} capa(s) listas{}".format(listos, " y agregadas al proyecto" if cargadas else "")
            if documentos:
                texto += "; {} archivo(s) guardado(s) sin cargar".format(len(documentos))
            texto += "."
        self.iface.messageBar().pushMessage(TITULO, texto, nivel, 8)

    def _cargar_red(self, capas):
        """
        Agrega al proyecto las capas de la red hidrográfica dentro de un grupo: nombres
        de ríos y arroyos y puntos arriba, corrientes en medio y polígonos abajo.
        """
        proyecto = QgsProject.instance()
        raiz = proyecto.layerTreeRoot()
        grupo = raiz.insertGroup(0, "Red hidrográfica ({})".format(self.contexto["nombre"])
                                 if self.contexto else "Red hidrográfica")
        orden = {"punto": 0, "linea": 1, "poligono": 2}
        cargadas = 0
        for uri, nombre, clase in sorted(capas, key=lambda c: (orden.get(c[2], 3), "topon" not in c[0].lower())):
            capa = QgsVectorLayer(uri, nombre, "ogr")
            if not capa.isValid():
                self._log("⚠ No se pudo cargar {} al proyecto.".format(uri))
                continue
            self._estilo_red(capa, uri, clase)
            proyecto.addMapLayer(capa, False)
            grupo.addLayer(capa)
            cargadas += 1
        if not cargadas:
            raiz.removeChildNode(grupo)
        return cargadas

    def _cargar_grupo(self, nombre_grupo, capas):
        """
        Agrega al proyecto, dentro de un grupo, las capas de un conjunto topográfico
        (puntos arriba, polígonos abajo).  Quedan visibles las principales (curvas de
        nivel, hidrografía, vías, localidades); las demás se cargan apagadas.
        """
        proyecto = QgsProject.instance()
        raiz = proyecto.layerTreeRoot()
        grupo = raiz.insertGroup(0, nombre_grupo)
        orden = {"punto": 0, "linea": 1, "poligono": 2}
        nodos = []
        for uri, nombre, clase in sorted(capas, key=lambda c: (orden.get(c[2], 3), c[1])):
            capa = QgsVectorLayer(uri, nombre, "ogr")
            if not capa.isValid():
                self._log("⚠ No se pudo cargar {} al proyecto.".format(uri))
                continue
            principal = self._estilo_topo(capa, nombre, clase)
            proyecto.addMapLayer(capa, False)
            nodos.append((grupo.addLayer(capa), principal))
        if not nodos:
            raiz.removeChildNode(grupo)
            return 0
        if len([1 for _nodo, principal in nodos if principal]) >= 2:
            for nodo, principal in nodos:
                if not principal:
                    nodo.setItemVisibilityChecked(False)
        grupo.setExpanded(False)
        return len(nodos)

    @staticmethod
    def _estilo_topo(capa, nombre, clase):
        """Simbología de las capas principales de una carta; True si la capa es una de ellas."""
        nombre = str(nombre).lower()
        for fragmentos, clase_regla, rgb, medida in ESTILOS_TOPO:
            if clase_regla != clase or not any(f in nombre for f in fragmentos):
                continue
            try:
                simbolo = capa.renderer().symbol()
                simbolo.setColor(QColor(*rgb))
                if clase == "linea" and medida:
                    simbolo.setWidth(medida)
                elif clase == "punto" and medida:
                    simbolo.setSize(medida)
                capa.triggerRepaint()
            except Exception:                  # noqa: BLE001 - la simbología nunca debe tumbar la carga
                _LOG.debug("No se pudo aplicar la simbología a %s", nombre, exc_info=True)
            return True
        return False

    @staticmethod
    def _estilo_corrientes(capa):
        """
        Líneas de flujo de la red hidrográfica de INEGI: el grosor crece con el orden de
        la corriente (campo ORDER_1, de Strahler) y el color separa perennes,
        intermitentes y flujo virtual, que es el eje de la corriente dentro de un
        cuerpo de agua (campo CONDICION).  False si faltan esos campos.
        """
        campos = {campo.name().upper(): campo.name() for campo in capa.fields()}
        if "ORDER_1" not in campos or "CONDICION" not in campos:
            return False
        grosor = QgsProperty.fromExpression(
            '0.10 + 0.13 * max(1, coalesce("{}", 1))'.format(campos["ORDER_1"]))
        categorias = []
        for valor, etiqueta, rgb in (("PERENNE", "Corriente perenne", "8,69,148"),
                                     ("INTERMITENTE", "Corriente intermitente", "49,130,189"),
                                     ("FLUJO VIRTUAL", "Flujo virtual", "158,202,225"),
                                     ("", "Otras", "107,174,214")):
            simbolo = QgsLineSymbol.createSimple({"color": rgb, "width": "0.26", "capstyle": "round",
                                                  "joinstyle": "round"})
            simbolo.setDataDefinedWidth(grosor)
            categorias.append(QgsRendererCategory(valor, simbolo, etiqueta))
        capa.setRenderer(QgsCategorizedSymbolRenderer(campos["CONDICION"], categorias))
        return True

    @staticmethod
    def _etiquetas_toponimos(capa):
        """
        Rotula los topónimos de la red hidrográfica con su nombre completo («RÍO LA
        SILLA» se muestra «Río La Silla»).  False si la capa no trae el nombre.
        """
        campos = {campo.name().upper(): campo.name() for campo in capa.fields()}
        campo = campos.get("NOMBRE_COM") or campos.get("NOMBRE")
        if not campo:
            return False
        ajustes = QgsPalLayerSettings()
        ajustes.fieldName = ("replace(replace(replace(title(\"{}\"), ' De ', ' de '), ' Del ', ' del '), "
                             "' Y ', ' y ')".format(campo))
        ajustes.isExpression = True
        formato = QgsTextFormat()
        fuente = formato.font()
        fuente.setItalic(True)
        formato.setFont(fuente)
        formato.setSize(8)
        formato.setColor(QColor(8, 69, 148))
        halo = QgsTextBufferSettings()
        halo.setEnabled(True)
        halo.setSize(0.8)
        halo.setColor(QColor(255, 255, 255))
        formato.setBuffer(halo)
        ajustes.setFormat(formato)
        capa.setLabeling(QgsVectorLayerSimpleLabeling(ajustes))
        capa.setLabelsEnabled(True)
        return True

    @classmethod
    def _estilo_red(cls, capa, uri, clase):
        """Simbología de la red hidrográfica; si algo no cuadra se deja la de QGIS."""
        try:
            nombre = uri.rsplit("layername=", 1)[-1]
            if clase == "linea" and cls._estilo_corrientes(capa):
                capa.triggerRepaint()
                return
            simbolo = capa.renderer().symbol()
            if clase == "linea":
                simbolo.setColor(QColor(31, 120, 180))
                simbolo.setWidth(0.3)
            elif clase == "punto" and nombre.startswith("toponimos"):
                simbolo.setColor(QColor(8, 69, 148))
                simbolo.setSize(1.0)
                cls._etiquetas_toponimos(capa)
            elif clase == "punto":
                simbolo.setColor(QColor(8, 48, 107))
                simbolo.setSize(2.2)
            elif clase == "poligono" and "agua" in nombre:
                simbolo.setColor(QColor(166, 206, 227))
                relleno = simbolo.symbolLayer(0)
                relleno.setStrokeColor(QColor(49, 130, 189))
                relleno.setStrokeWidth(0.2)
            elif clase == "poligono":                  # la subcuenca: sólo su parteaguas, en línea de trazos
                relleno = simbolo.symbolLayer(0)
                relleno.setBrushStyle(Qt.BrushStyle.NoBrush)
                relleno.setStrokeColor(QColor(60, 60, 60))
                relleno.setStrokeWidth(0.5)
                relleno.setStrokeStyle(Qt.PenStyle.DashLine)
            capa.triggerRepaint()
        except Exception:                      # noqa: BLE001 - la simbología nunca debe tumbar la carga
            _LOG.debug("No se pudo aplicar la simbología a %s", uri, exc_info=True)

    # ------------------------------------------------------ cancelación
    def cancelar(self):
        if self.tarea is not None:
            self._log("Cancelando…")
            self.btn_cancelar.setEnabled(False)
            self.tarea.cancel()

    def closeEvent(self, evento):
        if self.tarea is not None:
            respuesta = QMessageBox.question(
                self, TITULO, "Hay una operación en curso. ¿Cancelarla y cerrar?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if respuesta != QMessageBox.StandardButton.Yes:
                evento.ignore()
                return
            self.tarea.cancel()
        self._guardar()
        super().closeEvent(evento)
