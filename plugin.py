# -*- coding: utf-8 -*-
"""Registro del complemento en la interfaz de QGIS (menús Ráster y Complementos, y barra de herramientas)."""

import os

from qgis.PyQt.QtGui import QIcon

try:                                           # Qt6 (QGIS 4) y QGIS 3 recientes
    from qgis.PyQt.QtGui import QAction
except ImportError:                            # Qt5
    from qgis.PyQt.QtWidgets import QAction

MENU = "&Descarga MDE INEGI"


class DescargaMdeInegi:
    def __init__(self, iface):
        self.iface = iface
        self.accion = None
        self.dialogo = None

    def initGui(self):
        icono = QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))
        self.accion = QAction(icono, "Descargar MDE de INEGI…", self.iface.mainWindow())
        self.accion.setObjectName("descarga_mde_inegi_accion")
        self.accion.setStatusTip("Descarga los modelos de elevación de INEGI (1.5 m, 5 m y 15 m), la red "
                                 "hidrográfica 1:50 000 y las cartas topográficas 1:50 000 y 1:20 000 que "
                                 "cubren una capa vectorial")
        self.accion.triggered.connect(self.mostrar)
        self.iface.addToolBarIcon(self.accion)
        self.iface.addPluginToRasterMenu(MENU, self.accion)
        self.iface.addPluginToMenu(MENU, self.accion)        # también en Complementos: es donde se suele buscar

    def unload(self):
        if self.accion is not None:
            self.iface.removePluginMenu(MENU, self.accion)
            self.iface.removePluginRasterMenu(MENU, self.accion)
            self.iface.removeToolBarIcon(self.accion)
            self.accion = None
        if self.dialogo is not None:
            if self.dialogo.tarea is not None:
                self.dialogo.tarea.cancel()
            self.dialogo.hide()
            self.dialogo.deleteLater()
            self.dialogo = None

    def mostrar(self):
        if self.dialogo is None:
            from .dialogo import DialogoDescarga
            self.dialogo = DialogoDescarga(self.iface)
        self.dialogo.show()
        self.dialogo.raise_()
        self.dialogo.activateWindow()
