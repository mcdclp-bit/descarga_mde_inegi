# -*- coding: utf-8 -*-
"""
Descarga MDE INEGI — complemento de QGIS.

Descarga los modelos digitales de elevación del INEGI (1.5 m, 5 m y CEM de
15 m), la red hidrográfica 1:50 000 y las cartas topográficas 1:50 000 y
1:20 000 que cubren una capa vectorial (por ejemplo, el shape de un predio o
de una cuenca).
"""


def classFactory(iface):
    """Punto de entrada que llama QGIS al cargar el complemento."""
    from .plugin import DescargaMdeInegi
    return DescargaMdeInegi(iface)
