# Descarga MDE INEGI (complemento de QGIS)

## In English

**Descarga MDE INEGI** is a QGIS plugin (QGIS 3.22 or later and QGIS 4) that downloads data
published by INEGI, Mexico's national institute of statistics and geography, for the area
covered by a vector layer:

- **Digital elevation models**: 1.5 m and 5 m (high-resolution models by 1:10,000 tile,
  bare-earth or surface; partial coverage) and 15 m (Mexican Elevation Continuum, CEM 4.0
  or 3.0; nationwide). The tiles are converted to GeoTIFF, merged, clipped to the area and
  added to the project.
- **1:50,000 hydrographic network** (edition 2.0) of the sub-basin where the area lies: streams
  with their order and condition, drainage points, water bodies, river and stream names and the
  sub-basin polygon, in a GeoPackage loaded with styling.
- **1:50,000 and 1:20,000 topographic maps** of the sheets that touch the area: the
  georeferenced image (TIF) and/or the vector dataset (SHP) in a GeoPackage.

Coverage: Mexico only. It needs an internet connection and no external Python libraries. The
user interface and the rest of this README are in Spanish. Install it from the QGIS plugin
manager, or with *Plugins ▸ Manage and Install Plugins ▸ Install from ZIP*. Bugs and
suggestions: <https://github.com/mcdclp-bit/descarga_mde_inegi/issues>.

## En español

A partir de una capa vectorial —el shape de un predio, una cuenca, un trazo— consulta qué
modelos digitales de elevación publica el INEGI para esa zona, los descarga, los convierte a
GeoTIFF, une las cartas, recorta al área y agrega el resultado al proyecto. También baja la
red hidrográfica 1:50 000 de la subcuenca donde cae el área (corrientes, cuerpos de agua y
nombres de ríos y arroyos) y las cartas topográficas 1:50 000 y 1:20 000, como imagen
georreferenciada o como datos vectoriales.

| Resolución | Producto de INEGI | Cobertura | Cómo se obtiene |
|---|---|---|---|
| 1.5 m | MDE de alta resolución, terreno o superficie, por carta 1:10 000 | Parcial (sobre todo zonas urbanas) | ZIP por carta (GeoTIFF) |
| 5 m | MDE LiDAR, terreno o superficie, por carta 1:10 000 | Parcial | ZIP por carta (GeoTIFF, BIL, GRID o ASCII, lo que exista) |
| 15 m | Continuo de Elevaciones Mexicano (CEM) 4.0 o 3.0 | Todo el país | Recorte exacto del área por el servicio WCS |
| 1:50 000 | Red hidrográfica edición 2.0 (corrientes, puntos de drenaje, cuerpos de agua, nombres de ríos y arroyos, subcuenca) | Todo el país (algunas islas quedan fuera) | ZIP con SHP por subcuenca |
| 1:50 000 | Carta topográfica: imagen (TIF) y conjunto de datos vectoriales (SHP) | Todo el país | ZIP por hoja (clave G14C26) |
| 1:20 000 | Carta topográfica: imagen (TIF) y datos vectoriales (SHP) | Parcial | ZIP por carta (clave G14C26d) |

Funciona en QGIS 3 (3.22 o posterior) y en QGIS 4 (Qt6). No necesita instalar nada más.
El flujo completo —instalar desde el ZIP en un perfil limpio, buscar, descargar y cargar las
capas— se corrió en QGIS 3.34, QGIS 3.44 y QGIS 4.2 (Linux, con un servidor que imita a INEGI);
ver «Qué se ha probado» al final.

## Instalación

1. En QGIS: **Complementos ▸ Administrar e instalar complementos ▸ Instalar a partir de ZIP**.
2. Elige `descarga_mde_inegi.zip` y pulsa **Instalar complemento**.
3. Queda en los menús **Ráster** y **Complementos**, en ambos como **Descarga MDE INEGI ▸
   Descargar MDE de INEGI…**, y como botón en la barra de complementos.

QGIS 3 y QGIS 4 guardan sus complementos en carpetas distintas: si tienes los dos, instala el
ZIP desde cada uno.

Para actualizar, instala el ZIP nuevo encima del anterior de la misma manera. En QGIS 3.40 o
posterior y en QGIS 4 queda activo al momento. QGIS 3.34 deja sin activar cualquier complemento
que se reinstala desde ZIP: reinicia QGIS (o vuelve a marcarlo en **Complementos ▸ Administrar
e instalar complementos ▸ Instalados**).

## Uso

1. **Área de interés.** Elige la capa (o «Abrir shape…»). Se usa su extensión más el margen
   indicado; con «Sólo objetos seleccionados» se limita a la selección. La capa puede estar en
   cualquier sistema de coordenadas.
2. **Buscar disponibilidad en INEGI.** Marca las resoluciones, la red hidrográfica y las cartas
   topográficas que quieras (y si éstas van como imagen, vectorial o ambas) y pulsa el botón. La
   tabla lista cada carta con cobertura (clave, edición, formato y tamaño), el recorte del CEM,
   la subcuenca de la red hidrográfica (con su nombre) y las cartas topográficas. Lo que no tiene
   cobertura se anota en la bitácora.
3. **Descargar lo marcado.** Desmarca lo que no quieras y descarga.

### Qué queda en la carpeta de salida

```
MDT_INEGI_1_5m_<capa>.tif        mosaico de 1.5 m recortado al área
MDT_INEGI_5m_<capa>.tif          mosaico de 5 m recortado al área
CEM4_INEGI_15m_<capa>.tif        CEM en coordenadas geográficas (como lo entrega INEGI)
CEM4_INEGI_15m_<capa>_UTM14.tif  CEM reproyectado a UTM con celda de 15 m
cartas/G14C26A1_MDT_5m.tif       cada carta completa, en GeoTIFF
RedHidrografica_INEGI_<capa>.gpkg  red hidrográfica de la subcuenca (una capa por tipo de rasgo)
RedHidrografica_INEGI_<capa>_recorte.gpkg  la misma, sólo con lo del área (si se pide así)
red_hidrografica/RH24Bf/         los SHP originales de cada subcuenca, como los entrega INEGI
CartaTopografica_50k_INEGI_<capa>.gpkg  datos vectoriales de las cartas 1:50 000 reunidos
CartaTopografica_20k_INEGI_<capa>.gpkg  ídem de las cartas 1:20 000
cartas_topograficas/G14C26/TIF_2023/    imagen de la carta 1:50 000, como la entrega INEGI
cartas_topograficas/G14C26/SHP_2021/    sus SHP originales
cartas_topograficas/G14C26d/TIF_2009/   imagen de la carta 1:20 000
```

Los modelos de superficie se nombran `MDS_…`. Si vuelves a descargar la misma zona, las cartas
que ya están en `cartas/` se reutilizan sin bajarlas otra vez. Un archivo de salida que está
cargado en el proyecto no se pisa: el nuevo se guarda con un consecutivo (`…_2.tif`, `…_2.gpkg`).

### Opciones

- **Unir las cartas en un mosaico**: un GeoTIFF por resolución. Si se desmarca se cargan las
  cartas sueltas.
- **Recortar al área**: los mosaicos se recortan al rectángulo de la capa más el margen. De los
  datos vectoriales de las cartas sólo se dejan los rasgos que tocan ese rectángulo, enteros,
  sin cortarlos. Las imágenes de las cartas se entregan completas. La red hidrográfica tiene su
  propia casilla.
- **Red hidrográfica de toda la subcuenca** (marcada de inicio): se entrega la red completa de
  la subcuenca, que es la que deja ver las corrientes de los alrededores y hacia dónde escurren.
  Si la desmarcas sólo quedan los tramos que tocan el rectángulo del área y, cuando por él no
  pasa ninguna corriente, los más cercanos: el rectángulo se amplía 250 m, 500 m, 1, 2, 3, 5,
  10, 20 y 50 km hasta alcanzar alguna.
- **CEM también en UTM (15 m)**: zona UTM del área, ITRF2008 para el CEM 4.0 e ITRF92 para el 3.0.
- **Conservar los ZIP descargados**: los deja en `descargas/`.

## Red hidrográfica

- INEGI la publica por subcuenca (976 en el país). La clave se lee así: `RH24Bf` es la región
  hidrológica 24, cuenca B, subcuenca f; `RH24B` es la cuenca completa.
- **Cómo se sabe qué subcuenca corresponde.** El catálogo de descargas de INEGI no dice dónde
  queda cada subcuenca (sus productos no traen coordenadas), así que el complemento se lo
  pregunta al servicio de mapas de INEGI (`mapas.inegi.org.mx/geoserver`, capa
  `Sitio_Inegi:Subcuencas`): le manda el rectángulo del área y recibe las subcuencas que lo
  tocan, con clave y nombre. Con la clave localiza el archivo en el catálogo de la página de
  [Hidrografía](https://www.inegi.org.mx/temas/hidrografia/). El centro de Monterrey, por
  ejemplo, cae en `RH24Bf` «R. Monterrey».
- **Si el área no cae en ninguna subcuenca** (una isla, la franja de costa) se propone la más
  cercana: el rectángulo se amplía 2, 5, 10, 25, 50 y 100 km hasta tocar alguna, y se avisa.
- Si el servicio de mapas no contesta, escribe la clave en **Subcuencas** y vuelve a buscar: con
  la clave escrita ya no se consulta ese servicio. La clave aparece en el SIATL de INEGI y en la
  columna «Clave» de la pestaña Descargas de la página de Hidrografía. En esa misma casilla
  puedes escribir la clave de una cuenca completa (`RH24B`), que conviene cuando el área toca
  más de 30 subcuencas.
- Lo que trae cada subcuenca, reunido en un GeoPackage y cargado en un grupo del proyecto:

  | Capa | Qué es | Campos útiles |
  |---|---|---|
  | Topónimos | Puntos con el nombre de ríos, arroyos y cañadas | `NOMBRE_COM` («RÍO SANTA CATARINA»), `TERMINO_GE` |
  | Puntos de drenaje | Puntos donde termina el flujo de la red, entre ellos la salida de la subcuenca | `CONDICION` |
  | Red hidrográfica | Corrientes (líneas de flujo), conectadas y con dirección | `CONDICION` (perenne, intermitente, flujo virtual), `ORDER_1` (orden de Strahler), `LENGTHM` |
  | Cuerpos de agua | Polígonos de los cuerpos de agua, perennes o intermitentes | `CONDICION` |
  | Subcuenca | Polígono de la subcuenca | `SUBCUENCA`, `AREA_KM2`, `DRENAJE1` (a cuál descarga) |

- **Simbología**: las corrientes van más gruesas mientras mayor es su orden y en tres azules
  (perenne, intermitente y flujo virtual, que es el eje dentro de un cuerpo de agua); los
  topónimos van rotulados con su nombre; la subcuenca, sólo con su contorno. Cámbiala a tu gusto.
- La bitácora dice si por el rectángulo del área (la extensión de la capa más el margen) pasa
  alguna corriente de la red y, si no, dentro de qué margen a su alrededor están las más cercanas.
- **Sistema de coordenadas**: los SHP de INEGI vienen en grados sobre el elipsoide GRS80 sin
  nombrar el datum (QGIS los leería como «datum desconocido»). El catálogo declara ITRF92 época
  1988.0, así que el GeoPackage se etiqueta EPSG:4483 (México ITRF92, geográficas). Las
  coordenadas no se tocan.
- Los textos con acentos se leen bien aunque el SHP no declare su codificación. Si algún objeto
  no se puede copiar (o un archivo no se puede leer), se omite, lo demás sigue y la bitácora dice
  cuántos fueron. Al reunir una cuenca con una de sus subcuencas, los tramos repetidos se copian
  una sola vez.
- Los SHP originales, el documento técnico de INEGI (PDF) y los demás archivos del ZIP quedan
  en `red_hidrografica/<clave>/`. Si vuelves a pedir la misma subcuenca no se descarga otra vez.

## Cartas topográficas

- Se calculan las hojas 1:50 000 (clave `G14C26`) y las cartas 1:20 000 (`G14C26d`: la hoja más
  una letra de la `a` a la `f`) que tocan el área y se busca cada hoja en el catálogo de mapas de
  INEGI, igual que en la pestaña Descargas de
  [inegi.org.mx/temas/topografia](https://www.inegi.org.mx/temas/topografia/).
- De cada carta se toma la **edición más reciente**. La columna «Edición» de la tabla dice cuál
  es; las anteriores (series III, II, I) sólo se usan si el archivo de la más nueva no sirve, y
  la bitácora lo avisa.
- **Imagen**: se baja el TIF (si no hay o falla, el GIF) y se carga como capa ráster, completa,
  con su información marginal. Si la imagen trae coordenadas pero no sistema de referencia, se
  le asigna la UTM de la carta con el datum que declara el catálogo (ITRF2008, ITRF92 o NAD27)
  mediante un archivo `_georef.vrt` al lado; el original no se toca. Si el datum no se
  reconoce no se inventa: la capa queda sin sistema de referencia y la bitácora lo dice. Cuando
  de una carta sólo existe PDF o GeoPDF, se guarda en su carpeta pero no se carga.
- **Vectorial**: los SHP de todas las cartas de una misma escala se reúnen en un GeoPackage,
  una capa por tipo de rasgo (curvas de nivel, corrientes, cuerpos de agua, vías, localidades…),
  con el nombre del archivo de INEGI. Se cargan dentro de un grupo plegado; quedan encendidas
  las capas principales y las demás apagadas, listas para prenderlas.
- La cobertura 1:20 000 es parcial: las cartas que no existen se anotan en la bitácora.
- Límite: 30 hojas 1:50 000 por búsqueda (una consulta al catálogo por hoja).

## Detalles técnicos

- Sistema de coordenadas de 1.5 m y 5 m: el del archivo de INEGI (UTM). Si el archivo no trae
  sistema de referencia, o lo trae sin código EPSG, se le asigna la UTM oficial de la zona de la
  carta: ITRF92 (EPSG:4484–4489) cuando INEGI declara ese datum, ITRF2008 (EPSG:6366–6371) en
  otro caso. Sólo se etiqueta; las celdas no se mueven.
- Si un archivo no declara valor nulo y contiene elevaciones imposibles (≤ −500 m o ≥ 9 000 m),
  ese valor se toma como nulo para que no tape a la carta vecina en el mosaico.
- Si el área toca cartas de dos zonas UTM, el mosaico se reproyecta a la zona de la mayoría.
- De cada carta se baja el formato más cómodo que exista (GeoTIFF, luego BIL, GRID y ASCII). Si
  ese archivo no sirve —liga rota, ZIP sin ráster— se intenta con el siguiente formato de la
  misma carta, y el ZIP que falló se conserva en `descargas/` para revisarlo.
- Límites: 400 cartas 1:10 000 por búsqueda; el CEM se pide en bloques de 0.5° y hasta 16
  bloques (≈ 2° × 2°). Para áreas mayores usa la descarga por entidad del sitio de INEGI.
- La red pasa por el administrador de QGIS, así que respeta el proxy configurado en
  **Configuración ▸ Opciones ▸ Red**.
- Las peticiones viajan por HTTP/1.1 en QGIS 3 y también en QGIS 4. Qt6 (QGIS 4) negociaría
  HTTP/2 por su cuenta cuando el servidor lo ofrece; el complemento lo evita para hablar con
  INEGI de la misma manera en las dos versiones.

## Si algo no funciona

- El título de la ventana trae la versión del complemento, y la primera línea de la bitácora
  dice con qué corre: versión del complemento, QGIS, Qt, Python, GDAL y sistema operativo.
- Una falla de comunicación con INEGI se avisa como tal («No se pudo consultar a INEGI…»).
- Una falla que el complemento no tenía prevista se avisa aparte («…falla inesperada…») y deja
  su detalle técnico en la bitácora. Con ese texto se localiza el problema: clic derecho en la
  bitácora ▸ Seleccionar todo ▸ Copiar.

## Qué se ha probado

| QGIS | Qt / PyQt | Python | GDAL | Resultado |
|---|---|---|---|---|
| 3.34.4 | Qt 5.15 / PyQt5 | 3.12 | 3.8 | Instalación desde ZIP y flujo completo |
| 3.44.14 (última de la serie 3) | Qt 5.15 / PyQt5 | 3.14 | 3.13 | Instalación desde ZIP y flujo completo |
| 4.2.3 | Qt 6.11 / PyQt6 | 3.12 y 3.13 | 3.13 | Instalación desde ZIP y flujo completo |

«Flujo completo» es: instalar el ZIP con el instalador de QGIS en un perfil limpio, abrir un
shape, buscar, cancelar una descarga, descargar todo, revisar las capas cargadas, desactivar y
volver a activar el complemento. Se corrió por HTTP y también por HTTPS a través de un servidor
intermedio que ofrece HTTP/2.

Las pruebas se hicieron en Linux y contra un servidor local que imita los servicios de INEGI
(mismas direcciones, mismos formatos de respuesta, archivos sintéticos). No se ha corrido en
Windows ni contra los servidores reales de INEGI desde estas pruebas; si algo falla ahí, la
bitácora de la ventana dice en qué paso y con qué respuesta (ver «Si algo no funciona»).

Para la red hidrográfica (versión 1.3.0) el servidor de pruebas copia lo que INEGI contestó el
17 de noviembre de 2026: la respuesta del servicio de subcuencas, la del catálogo y la
estructura del ZIP de la subcuenca RH24Bf (carpetas, nombres de archivo, campos y sistema de
coordenadas). Las consultas tal como las arma el complemento se enviaron ese día a los
servidores de INEGI desde un navegador y devolvieron lo esperado; desde QGIS no se han corrido
contra INEGI en estas pruebas.

Diferencia entre versiones que el complemento ya absorbe: QGIS 3.44 y QGIS 4 arrancan con las
excepciones de GDAL activadas (las pide su complemento de Procesos) y QGIS 3.34 no. El
complemento fija su propio modo de trabajo, sólo en su hilo y sólo mientras descarga, así que
se comporta igual en todos y no le cambia nada al resto de QGIS.

## Fuente de los datos

Los datos son del INEGI y se obtienen de los mismos servicios que usa su aplicación
[Continuo de elevaciones mexicano y modelos digitales de elevación](https://www.inegi.org.mx/app/geo2/elevacionesmex/)
y del catálogo de mapas de las páginas de [Hidrografía](https://www.inegi.org.mx/temas/hidrografia/)
y [Topografía](https://www.inegi.org.mx/temas/topografia/). La subcuenca de cada lugar la da el
servicio de mapas de INEGI (`mapas.inegi.org.mx/geoserver`).
Cita la fuente al usarlos (por ejemplo: «INEGI. Modelo digital de elevación de tipo terreno con
resolución de 5 m, carta G14C26A1»). Este complemento es independiente y no tiene relación
oficial con el INEGI; si INEGI cambia sus servicios puede requerir actualización.

## Autores

HIDRODAEL Ingeniería: M.C. David Clemente López Pérez, M.C. Eliud Ricardo Fernández Enríquez y Dr. Adrián Leonardo Ferriño Fierro.

## Código y reporte de fallas

- Código fuente: <https://github.com/mcdclp-bit/descarga_mde_inegi>
- Fallas y sugerencias: <https://github.com/mcdclp-bit/descarga_mde_inegi/issues>

## Licencia

GPL versión 2 o posterior (ver `LICENSE`).
