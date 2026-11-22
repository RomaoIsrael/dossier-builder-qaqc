# Dossier Builder QA/QC

Generador de dossiers de calidad (QA/QC) en PDF: toma una **plantilla** con
portada, índice, páginas separadoras y bookmarks, permite insertar los
documentos de cada sección (agregarlos, reordenarlos, eliminarlos), aplana
de forma segura los documentos con firma digital/electrónica, y genera el
PDF final reconstruyendo automáticamente los bookmarks — sin tener que
imprimir manualmente los PDF firmados y volver a armar el dossier a mano.

100% offline: no se envía ningún documento a internet ni a servicios en la
nube. Todo el procesamiento ocurre en el equipo local.

## Estado del proyecto: MVP

Esta es la primera versión funcional (MVP), tal como se pidió: cargar
plantilla, ver secciones (árbol de bookmarks), agregar/reordenar/eliminar
documentos por sección, marcar tratamiento de firma, generar el dossier
final con bookmarks reconstruidos, guardar/abrir proyecto y validación
básica con barra de progreso. Ver [Roadmap](#roadmap--fase-2) para lo que
falta.

---

## Índice

- [Cómo funciona (resumen del flujo)](#cómo-funciona-resumen-del-flujo)
- [Firmas digitales: qué hace y qué NO hace esta herramienta](#firmas-digitales-qué-hace-y-qué-no-hace-esta-herramienta)
- [Arquitectura](#arquitectura)
- [Decisiones técnicas](#decisiones-técnicas)
- [Instalación (Windows)](#instalación-windows)
- [Ejecutar](#ejecutar)
- [Compilar a .exe](#compilar-a-exe)
- [Estructura de carpetas de salida](#estructura-de-carpetas-de-salida-al-generar-un-dossier)
- [Proyecto de ejemplo](#proyecto-de-ejemplo)
- [Tests](#tests)
- [Roadmap / Fase 2](#roadmap--fase-2)
- [Limitaciones conocidas del MVP](#limitaciones-conocidas-del-mvp)

---

## Cómo funciona (resumen del flujo)

1. **Cargar plantilla**: se selecciona el PDF de plantilla (portada + índice
   + páginas separadoras). La aplicación lee sus bookmarks existentes
   (`Document.get_toc()` de PyMuPDF) y construye el árbol de secciones y
   subsecciones a partir de ellos — **no asume una cantidad fija de
   páginas**, se adapta a cualquier plantilla que tenga bookmarks.
2. **Agregar documentos** a cada sección desde el árbol lateral: se
   detectan automáticamente páginas, tamaño y presencia de firma digital.
3. **Reordenar / eliminar** documentos dentro de cada sección (arrastrar
   con el mouse o botones Subir/Bajar).
4. **Marcar tratamiento de firma** por documento: Conservar original /
   Aplanar para dossier / Automático (según se haya detectado firma).
5. **Validar dossier**: revisa plantilla, archivos faltantes/dañados/con
   contraseña, secciones vacías, nombres duplicados, documentos firmados,
   etc. Clasifica cada hallazgo como OK / Advertencia / Error. Con errores
   críticos, no se puede generar.
6. **Generar dossier**: en un hilo aparte (no congela la interfaz),
   - aplana (rasteriza) los documentos marcados para aplanado, guardando
     antes una copia de respaldo del original firmado;
   - ensambla el PDF final insertando cada documento inmediatamente
     después de la página separadora de su sección;
   - reconstruye los bookmarks calculando la nueva página de cada sección
     tras las inserciones;
   - aplica metadatos (título, autor, código, pozo, etc.);
   - guarda el PDF final, un `manifest.json` con SHA-256 de cada archivo
     (trazabilidad) y un reporte de generación en PDF.

## Firmas digitales: qué hace y qué NO hace esta herramienta

Esto es importante y se pidió explícitamente que quedara claro:

- Una **firma digital criptográfica** (PAdES, PKCS#7 con `/ByteRange`,
  certificado, etc.) es válida solo mientras los bytes exactos del PDF
  firmado no cambien. Al combinar/insertar ese PDF dentro de otro documento,
  esa validez criptográfica **se pierde siempre**, la haga quien la haga y
  con la herramienta que sea. Esto no es una limitación de esta aplicación:
  es cómo funciona la firma digital en PDF.
- Lo que **sí** se puede preservar es la **apariencia visual** de la firma
  (el sello/imagen/texto que se ve en la página). Para eso, el "aplanado"
  (`app/core/flattener.py`) renderiza cada página del PDF firmado a una
  imagen de alta resolución (150/200/300/400 DPI configurable) y reconstruye
  un PDF nuevo, visualmente idéntico, ya sin objetos de firma ni texto
  editable. Esto reemplaza el paso manual de "imprimir a PDF" que se hacía
  antes, con el mismo resultado pero automático y con mejor trazabilidad.
- **El PDF original firmado nunca se modifica ni se sobrescribe.** Cuando
  un documento se marca para aplanar, la aplicación guarda una copia intacta
  del original en `00_ORIGINALES_FIRMADOS/` antes de generar la versión
  plana en `01_DOCUMENTOS_PROCESADOS/`. Si alguna vez se necesita verificar
  la firma criptográfica original, debe hacerse sobre ese archivo de
  respaldo, con una herramienta de validación de firmas PDF (Adobe Acrobat,
  DSS de la UE, etc.) — esta aplicación **no valida** la firma
  criptográficamente, solo **detecta su presencia** para decidir si conviene
  aplanar (`app/core/signature_detector.py`: busca widgets `/FT /Sig`,
  objetos con `/ByteRange`, etc.).
- Antes de aplanar, la interfaz muestra siempre el aviso: *"Este documento
  contiene una firma digital. Para incluirlo en el dossier se generará una
  representación plana. El archivo original firmado permanecerá sin
  modificaciones."*

## Arquitectura

```
app/
    main.py                 Punto de entrada (crea QApplication + MainWindow)

    ui/
        main_window.py       Ventana principal: arbol de secciones, lista de
                              documentos, toolbar, generacion en QThread
        dialogs.py            Metadatos, configuracion, preferencias, resultados
                              de validacion, nueva subseccion, vista previa PDF/
                              estructural/miniaturas, distribucion automatica
        widgets.py            SectionTreeWidget, DocumentListWidget (drag&drop)
        theme.py               Hoja de estilos QSS para el tema oscuro/claro

    core/
        project.py            Crear/guardar/abrir/duplicar proyectos (JSON)
        pdf_engine.py          Apertura de PDF, TOC/bookmarks, insercion de
                              paginas, guardado (envoltorio sobre PyMuPDF)
        bookmark_manager.py    Construccion del arbol desde bookmarks y
                              reconstruccion de la TOC del dossier final
        signature_detector.py  Deteccion de firmas (widgets /Sig, ByteRange)
        flattener.py           Aplanado/rasterizado de PDF firmados
        validator.py           Validacion previa (OK / Advertencia / Error)
        section_suggester.py    Sugerencia de seccion por nombre de archivo
        dossier_builder.py      Orquestador: ensambla, aplana, reconstruye
                              bookmarks, guarda, genera manifest y reporte;
                              tambien la vista previa estructural rapida

    models/
        project_model.py       Project, ProjectMetadata, ProjectSettings
        section_model.py        SectionNode (arbol de secciones)
        document_model.py       DocumentItem, SignatureTreatment, DocumentStatus

    services/
        database.py            Indice SQLite de proyectos recientes/generaciones
        settings.py             Configuracion global de la app (JSON en AppData)
        logger.py               Logging a archivo (dossierbuilder.log) + consola

    utils/
        paths.py                Rutas estandar (AppData, temporales)
        hashing.py               SHA-256 por bloques
        tempfiles.py             Carpeta temporal de una generacion
        naming.py                Renderizado del patron de nombre de salida

tests/                          Pruebas (pytest) de cada modulo de app/core
examples/
    build_example_project.py    Genera un proyecto de ejemplo end-to-end
    example_project/             (se crea al ejecutar el script anterior)
```

### Flujo de datos de una generación

```
Project (plantilla + arbol de secciones con documentos)
    -> validator.validate_project()            -> ValidationReport
    -> DossierBuilder.generate()
        -> flattener.flatten_pdf() por cada doc marcado para aplanar
        -> pdf_engine: copia plantilla + inserta cada documento en orden
        -> bookmark_manager.build_toc_for_document()  -> nueva TOC
        -> pdf_engine.set_toc() / set_metadata() / save_document()
        -> manifest.json + Reporte_Generacion.pdf (SHA-256, totales, avisos)
```

## Decisiones técnicas

- **PyMuPDF (fitz) como única librería de manipulación de PDF en el MVP.**
  Cubre todo lo necesario (lectura/escritura, TOC/bookmarks, inserción de
  páginas, render a imagen de alta resolución, metadatos, detección de
  widgets de firma) con una sola dependencia binaria, de instalación simple
  en Windows (wheel precompilado) y buen rendimiento con documentos grandes.
  `pikepdf`/`qpdf` quedan documentados como dependencia opcional de una fase
  posterior para reparación/validación estructural avanzada de PDF, que no
  es necesaria para el flujo del MVP.
- **Proyectos como archivo JSON portable (`.dossierproj`), no como blobs en
  SQLite.** Así el proyecto se puede copiar, versionar con git, revisar a
  mano o enviar por correo sin depender de la base de datos local. Nunca se
  guarda el contenido binario de los PDF, solo referencias (rutas) — tal
  como pide el requerimiento.
- **SQLite como índice local**, no como almacén principal: guarda la lista
  de proyectos recientes y el historial de generaciones (para trazabilidad:
  qué se generó, cuándo, con qué SHA-256), pero el archivo `.dossierproj` es
  siempre la fuente de verdad del proyecto.
- **PySide6** para la interfaz: bindings oficiales de Qt para Python,
  licencia LGPL (a diferencia de PyQt6, GPL/comercial), soporte activo y
  buen resultado en Windows con PyInstaller.
- **QThread** para la generación (no `threading` puro): se integra de forma
  nativa con las señales de Qt (`progress`, `finished_ok`, `failed`) sin
  necesidad de polling ni timers para actualizar la interfaz.
- **Sin dependencias comerciales ni servicios web**: todo el procesamiento
  es local, con librerías open source.

## Instalación (Windows)

Requisitos: Python 3.10 o superior ([python.org](https://www.python.org/downloads/)).

```bat
install.bat
```

Esto crea un entorno virtual en `.venv` e instala las dependencias de
`requirements.txt` (PySide6, PyMuPDF, pytest, pyinstaller).

## Ejecutar

```bat
run.bat
```

o, con el entorno virtual ya activado:

```bat
python main.py
```

## Compilar a .exe

```bat
build_exe.bat
```

Genera `dist\DossierBuilderQAQC.exe`, un único ejecutable que **no requiere
Python instalado** en el equipo destino. Usa PyInstaller con
`--collect-all PySide6` (para incluir los plugins de Qt, como las
plataformas de ventana) y `--collect-submodules fitz`.

## Generar un instalador (Setup.exe)

El `.exe` de arriba es "portable" (se copia y se ejecuta directamente, sin
instalación). Si en cambio se prefiere un instalador de verdad —con
asistente, acceso directo en el Escritorio/Menú Inicio y un desinstalador en
"Agregar o quitar programas"— se puede generar con
[Inno Setup](https://jrsoftware.org/isdl.php) (gratuito, ~10 MB), usando el
script `installer.iss` ya incluido en el proyecto.

1. Instalar Inno Setup (una sola vez, en la computadora donde se compila).
2. Correr `build_exe.bat` normalmente: si detecta que Inno Setup ya está
   instalado, compila el instalador automáticamente después del `.exe`.
   Si no lo detecta, no falla: solo deja el `.exe` portable y muestra el
   enlace de descarga de Inno Setup.
3. El instalador queda en
   `installer_output\DossierBuilderQAQC_Setup.exe`.

El instalador **no requiere permisos de administrador**: instala en la
carpeta del usuario actual (`%LocalAppData%\Programs\DossierBuilderQAQC`),
así que se puede usar en un equipo corporativo sin necesitar aprobación de
TI para el paso de instalación en sí. La casilla para crear un acceso
directo en el Escritorio aparece desmarcada por defecto (se puede activar
durante la instalación); el acceso directo en el Menú Inicio y el
desinstalador se crean siempre.

## Estructura de carpetas de salida (al generar un dossier)

```
<carpeta de salida elegida>/<Nombre del proyecto>/
    00_ORIGINALES_FIRMADOS/     Copias intactas de los PDF firmados originales
                                 renombradas como "pag {N}_{nombre_original}.pdf"
                                 (N = pagina donde ese documento empieza en el
                                 dossier final; ver mas abajo)
    01_DOCUMENTOS_PROCESADOS/   Versiones aplanadas (rasterizadas) de esos PDF,
                                 con el MISMO nombre que el archivo original
                                 (sin prefijo ni sufijo: solo cambia el
                                 contenido, no el nombre del archivo)
    02_DOSSIER_FINAL/           El PDF final del dossier
    03_REPORTES/
        manifest.json            SHA-256 de cada archivo, totales, avisos,
                                 numero de generacion, pagina de inicio y
                                 rutas (backup/aplanado) de cada documento
        Reporte_Generacion.pdf   Reporte legible de la generacion, incluye
                                 el numero de generacion/revision y el
                                 listado "pag. N  NOMBRE_ARCHIVO.pdf" de
                                 todos los documentos originales
    04_GRAFICAS_DE_TORQUE/      Copias de TODOS los documentos de una
                                 seccion de "Graficas de Torque" (tengan
                                 firma o no), con el mismo prefijo
                                 "pag {N}_" que 00_ORIGINALES_FIRMADOS/
```

El prefijo `pag {N}_` solo puede calcularse **despues** de armar el dossier
completo (recien ahi se sabe en que pagina termino cada documento), asi que
el renombrado ocurre como ultimo paso de la generacion, no al aplanar. Se
aplica a la copia de respaldo de `00_ORIGINALES_FIRMADOS/` y a la de
`04_GRAFICAS_DE_TORQUE/`: la version aplanada de `01_DOCUMENTOS_PROCESADOS/`
siempre conserva el nombre original tal cual.

## Proyecto de ejemplo

No se incluyen documentos reales del dossier de referencia del cliente (por
confidencialidad). En su lugar, hay un script que genera una plantilla y
documentos **sintéticos** con la misma estructura del caso descrito
(Conciliación de materiales, Certificados de calidad, Anexos):

```bat
python examples\build_example_project.py
```

Esto crea `examples/example_project/proyecto_ejemplo.dossierproj`, listo
para abrirse desde la aplicación (`Abrir proyecto`) y generar el dossier de
ejemplo.

## Tests

```bat
pytest
```

Cubren: extracción y reconstrucción de bookmarks, inserción de páginas,
aplanado (incluyendo páginas rotadas), detección de firma, validación
(archivos faltantes/dañados/con contraseña, secciones vacías, nombres
duplicados), guardado/apertura de proyectos, y una prueba de integración
completa de `DossierBuilder` que arma un dossier con secciones anidadas y
una subsección dinámica, y verifica que cada bookmark quede apuntando a la
página exacta tras las inserciones.

> **Nota sobre este repositorio**: el entorno en el que se generó este
> código no tenía salida a internet para instalar PyMuPDF/PySide6 (política
> de red de la organización), así que los tests no se pudieron ejecutar ahí.
> Están escritos para correr con `pytest` en cualquier máquina con las
> dependencias instaladas (por ejemplo, tras `install.bat`).

## Ya implementado (Fase 2, sobre el MVP inicial)

- **Carga de carpetas completas**: botón "+ Agregar carpeta" busca
  recursivamente todos los `*.pdf` dentro de la carpeta elegida y los agrega
  a la sección seleccionada (`MainWindow.add_documents_from_folder`).
- **Sugerencia automática de sección por nombre de archivo**
  (`app/core/section_suggester.py`): compara palabras clave del nombre del
  archivo contra el título de cada sección (con sinónimos de jerga QA/QC:
  MTR/CERT → certificado, GR/REMISION → guía, etc.). Acción de toolbar
  "Distribuir documentos (auto)": se eligen varios PDF sin preasignar
  sección, se muestra una tabla con la sección sugerida por archivo
  (editable con un combo), y solo al confirmar se agregan. La decisión
  final siempre es del usuario — nunca se asigna nada automáticamente sin
  confirmación.
- **Vista previa estructural del dossier** (`DossierBuilder.build_preview_outline`
  + acción de toolbar "Vista previa del dossier"): antes de generar, muestra
  el orden final de páginas de plantilla y documentos con la página
  estimada de inicio de cada uno, **sin abrir ni aplanar ningún PDF** (usa
  el número de páginas ya detectado al agregar cada documento), por lo que
  es instantánea incluso en dossiers de cientos de páginas.

## Ya implementado (Fase 3)

- **Índice automático con paginación** (`DossierBuilder._insert_automatic_index`,
  opción "Generar índice automático" en Configuración del proyecto): genera
  una página de índice (sección/subsección + número de página) y la inserta
  al comienzo del dossier final, **además** del índice existente de la
  plantilla (que no se toca). Resuelve la referencia circular
  "el índice necesita los números de página finales, pero insertarlo cambia
  esos números" calculando primero cuántas páginas de índice se necesitan
  (depende solo de la cantidad de entradas, no de los números en sí),
  desplazando las posiciones ya calculadas por esa cantidad, y recién ahí
  dibujando el índice con los números definitivos — con una salvaguarda que
  re-renderiza si la estimación llegara a no coincidir con el resultado real.
- **Vista previa con miniaturas reales** (acción de toolbar "Vista previa con
  miniaturas", `DossierThumbnailPreviewDialog`): renderiza una imagen por
  cada página de la plantilla y por la primera página de cada documento, en
  el orden final del dossier — sin ensamblar ni renderizar el dossier
  completo página por página (inviable en dossiers de cientos de páginas).
- **Tema oscuro / claro** (`app/ui/theme.py`, acción de toolbar
  "Preferencias"): se guarda en la configuración global de la aplicación y
  se aplica de inmediato al cambiarlo, sin reiniciar.

## Ya implementado (mejoras posteriores)

- **Interfaz modernizada**: `app/ui/theme.py` se reescribió con una hoja de
  estilos completa para ambos temas (claro y oscuro) — paleta de colores
  consistente, bordes redondeados, estados hover/focus/pressed, cabeceras de
  tabla diferenciadas, scrollbars finos, y toolbar con íconos nativos de Qt
  (sin depender de archivos de imagen externos).
- **Eliminar secciones y subsecciones**: botón "Eliminar sección" junto al
  árbol de secciones (`MainWindow.remove_section`). Al eliminar una
  subsección dinámica (creada por el usuario) se quita por completo, junto
  con sus documentos. Al eliminar una sección derivada de un bookmark de la
  plantilla, se muestra una advertencia explicando que su página separadora
  física seguirá apareciendo en el dossier final (la app nunca modifica el
  PDF de la plantilla), pero se elimina su marcador y sus documentos del
  proyecto.
- **Arrastrar y soltar archivos PDF** desde el Explorador de Windows: se
  pueden soltar directamente sobre la lista de documentos (se agregan a la
  sección seleccionada) o sobre cualquier sección del árbol (sin necesidad
  de seleccionarla primero). El reordenamiento interno de documentos
  arrastrándolos dentro de la lista se sigue comportando igual que antes.
- **Menú de clic derecho**: en la lista de documentos (vista previa, abrir,
  abrir ubicación, tratamiento de firma, subir/bajar, eliminar) y en el
  árbol de secciones (agregar subsección, **renombrar sección** — nuevo,
  eliminar sección).
- **Fix**: error `source object number out of range` de PyMuPDF al generar
  el dossier. Causa raíz confirmada con traceback real: PyMuPDF puede
  degradar su estado interno (cache de objetos/"graft map") después de
  **muchas llamadas seguidas a `insert_pdf()` sobre el mismo documento de
  destino** que va creciendo (típico en dossiers con varias decenas de
  documentos). Fix: el documento en construcción se guarda y reabre
  automáticamente cada 15 inserciones (`_FLUSH_EVERY_N_INSERTS` en
  `dossier_builder.py`), lo que resetea ese estado interno sin alterar el
  resultado final. Además, cualquier error de bajo nivel de PyMuPDF al
  insertar un documento ahora queda envuelto en un mensaje claro que nombra
  el archivo exacto que falló, en vez de un "Error inesperado" genérico.
  Con ese mensaje se identificó que, en un caso real, el fallo persistía
  para un archivo específico incluso con el flush activo — apuntando a que
  ese PDF en particular tiene una estructura interna dañada (típico en
  PDF escaneados o que ya pasaron por otras herramientas de combinación).
  Fix adicional: `insert_pdf_pages()` ahora reintenta automáticamente tras
  **reparar** (reescribir desde cero) una copia temporal del PDF de origen
  cuando la inserción directa falla, antes de darse por vencido — esto
  suele resolver estructuras xref/objetos rotos sin intervención manual.
- **Trazabilidad de página de inicio por documento**: cada documento
  original queda registrado con la página donde empieza en el dossier
  final:
  - En `manifest.json`, campo `start_page` por documento.
  - En `Reporte_Generacion.pdf`, una sección "Documentos originales (página
    de inicio en el dossier final)" con líneas `pág. 185  NOMBRE_ARCHIVO.pdf`.
  - Opcionalmente **dentro del dossier mismo**: con "Incluir documentos
    individuales en el índice" (en Configuración, junto a "Generar índice
    automático"), el índice automático lista cada documento anidado bajo su
    sección, con su página de inicio.
  - **Archivos originales firmados renombrados**: la copia de respaldo en
    `00_ORIGINALES_FIRMADOS/` queda como `pag {N}_{nombre_original}.pdf`
    (ej. `pag 56_Certificado_API.pdf`), calculado después de armar el
    dossier completo (`DossierBuilder._rename_signed_originals_with_page_numbers`).
    La versión aplanada en `01_DOCUMENTOS_PROCESADOS/` **no** se renombra:
    conserva exactamente el mismo nombre que el archivo original.
    `manifest.json` refleja ambas rutas en `backup_path` y `flattened_path`.
- **Fix: no inventar numeración para bookmarks sin número** (ej. "CONTENIDO",
  típicamente la raíz/matriz del índice de la plantilla, sin numeración
  propia). Antes, `renumber_sections()` — que corre cada vez que se agrega,
  renombra o elimina una sección — renumeraba **todas** las secciones sin
  distinción, pisando el título de nodos como "CONTENIDO" con un número que
  nunca tuvieron. Ahora `renumber_sections()` solo numera las secciones
  **dinámicas** (creadas por el usuario con "+ Agregar subsección"); las que
  vienen de un bookmark de la plantilla —tengan número o no— nunca se
  tocan. `build_section_tree_from_toc()` tampoco sintetiza numeración al
  leer la plantilla por primera vez: se respeta el índice/bookmarks tal
  como están, sin inventar nada.
- **Bookmarks por documento individual, ahora con checkbox**: en
  Configuración, "Crear un bookmark por cada documento insertado" (motor ya
  existente vía `settings.create_bookmarks_for_individual_docs`, nunca
  antes expuesto en la interfaz). Es independiente del índice automático:
  no crea ninguna página nueva, solo agrega una entrada de bookmark por
  documento (anidada bajo su sección) para poder saltar directo a él desde
  el panel de marcadores del lector de PDF.
- **Barra de herramientas en dos filas**: `MainWindow._build_toolbar()` ahora
  usa dos `QToolBar` (una fila para "Proyecto": nuevo/abrir/guardar/guardar
  como/metadatos/configuración/preferencias, y otra para "Dossier":
  distribuir/vista previa/miniaturas/validar/generar) en vez de una sola
  barra larga. Al achicar la ventana, cada fila se ajusta de forma
  independiente y es mucho menos probable que aparezca el botón de
  desborde "»". Cuando sí aparece (ventanas muy angostas), ahora tiene
  fondo y borde propios en `theme.py` (`QToolButton#qt_toolbar_ext_button`)
  para que se vea con claridad también en tema oscuro, en vez de la flecha
  casi invisible de antes.
- **Nombre/código del dossier al generar**: `generate_dossier()` ahora
  pregunta, justo antes de iniciar la generación, con qué nombre o código
  guardar el PDF final (prellenado con el nombre calculado según el patrón
  de nomenclatura configurado, pero editable). `DossierBuilder.generate()`
  acepta un nuevo parámetro opcional `output_filename` que, si se indica,
  reemplaza el nombre calculado automáticamente.
- **Mover o copiar documentos entre secciones**: en el menú de clic derecho
  de la lista de documentos, "Mover a sección..." y "Copiar a sección..."
  permiten reubicar uno o varios documentos seleccionados en cualquier otra
  sección del árbol sin tener que eliminarlos y volver a agregarlos desde
  cero. "Copiar" crea una copia independiente del documento (nuevo id) en
  la sección destino; "Mover" lo reubica conservando su configuración
  (tratamiento de firma, bookmarks, etc.).
- **Tecla Suprimir/Backspace para eliminar**: tanto la lista de documentos
  como el árbol de secciones responden ahora a la tecla Supr (o Retroceso)
  con la selección activa, sin necesidad de usar el botón o el menú
  contextual.
- **Mayor calidad de aplanado de firmas**: DPI por defecto subido de 300 a
  450 (50% mas de resolucion lineal) y calidad JPEG de 90% a 95%, tanto en
  `Configuracion` del proyecto como en `Preferencias` globales (con
  opciones de hasta 600 DPI para casos exigentes). Ahora tambien se puede
  ajustar la calidad JPEG desde la interfaz (antes estaba fija en el
  codigo). Un DPI mas alto produce firmas e imagenes visiblemente mas
  nitidas dentro del dossier final, a cambio de un PDF de salida algo mas
  pesado.
- **Panel "Acerca de"**: nuevo boton con icono de informacion (i) en la
  barra de herramientas que muestra el nombre de quien elaboro el programa
  y la version de la aplicacion (`AboutDialog` en `app/ui/dialogs.py`).
- **Confirmar guardado al cerrar**: la aplicacion ahora recuerda si hay
  cambios sin guardar en el proyecto actual (crear/editar secciones,
  agregar o mover documentos, cambiar configuracion, etc.). Al cerrar la
  ventana con cambios pendientes, pregunta si se desean guardar, descartar
  o cancelar el cierre, en vez de perderlos silenciosamente como antes.
- **Documentos procesados con su nombre original**: la version aplanada en
  `01_DOCUMENTOS_PROCESADOS/` ya no se renombra (antes quedaba como
  `nombre__flat.pdf` y luego `pag {N}_nombre__flat.pdf`); ahora conserva
  exactamente el mismo nombre de archivo que el documento original. Solo la
  copia de respaldo en `00_ORIGINALES_FIRMADOS/` sigue llevando el prefijo
  `pag {N}_`.
- **Fix: renombrado de originales firmados que fallaba en la 2da corrida**
  (y siguientes) sobre la misma carpeta de salida. En Windows,
  `Path.rename()` falla si el archivo destino ya existe (a diferencia de
  Linux/Mac); como el archivo `pag {N}_...` de una corrida anterior ya
  ocupaba ese nombre, el renombrado de la nueva corrida fallaba
  silenciosamente y el backup quedaba sin el prefijo de pagina. Cambiado a
  `Path.replace()`, que sobrescribe el destino de forma segura en
  cualquier sistema operativo.
- **Control de versiones/generaciones del dossier**: el proyecto ahora
  recuerda cuantas veces se genero (`generation_count`) y con que nombre
  se guardo la ultima vez (`last_output_filename`). Al generar un dossier
  que ya se genero antes, la aplicacion pregunta si se desea **mantener el
  mismo nombre** de la ultima generacion o **cambiarlo** (en vez de
  ofrecer directamente un campo de texto en blanco, como en la primera
  generacion). El numero de generacion/revision queda registrado en
  `manifest.json` (`generation_number`) y en `Reporte_Generacion.pdf`
  ("Generacion / revision N.° X de este proyecto"), ademas del historial
  ya existente en el indice SQLite local (`DatabaseService.list_generations`).
- **Copyright en "Acerca de"**: el dialogo de informacion (`AboutDialog`)
  ahora tambien muestra una linea de copyright con el nombre del autor y
  el año actual (calculado automaticamente).
- **Aviso "Elegir plantilla" al crear un proyecto**: despues de escribir el
  nombre del proyecto nuevo, antes de abrir el explorador de archivos, se
  muestra un aviso explicando que el PDF que hay que elegir es la
  *plantilla* del dossier (caratula + indice + paginas separadoras con
  bookmarks), no un documento cualquiera. Antes se abria el explorador
  directamente sin explicar que se esperaba seleccionar ahi.
- **Historial de cambios (quien modifico que)**: el proyecto ahora lleva
  un registro (`audit_log`, dentro del propio `.dossierproj`, asi que viaja
  con el proyecto a cualquier computadora) de cada accion que lo modifica:
  guardar, agregar/eliminar/mover/copiar/reordenar documentos, agregar/
  renombrar/eliminar secciones, cambiar tratamiento de firma, editar
  metadatos o configuracion, y generar el dossier. Cada entrada guarda
  fecha/hora, el **usuario de Windows** de quien hizo el cambio
  (`getpass.getuser()`, automatico, sin que la persona escriba nada) y un
  detalle especifico (ej. "2 documento(s) en '1.1 Certificados'"). Se
  revisa desde el nuevo boton **"Historial de cambios"** en la barra de
  herramientas (`AuditLogDialog`), como una tabla con la entrada mas
  reciente primero. Asi, si dos personas comparten el mismo proyecto desde
  computadoras distintas, cada una queda identificada por sus propios
  cambios, no solo la fecha de la ultima modificacion.
- **Manual de Usuario integrado**: nuevo boton **"Manual de Usuario"** en la
  barra de herramientas, junto a "Acerca de" (`UserManualDialog`). Abre una
  guia paso a paso, dentro de la misma aplicacion, que explica que hace cada
  boton, cada menu de clic derecho y cada dialogo (barra de herramientas,
  panel de secciones, panel de documentos, metadatos, configuracion,
  preferencias, historial de cambios y el flujo completo de generacion del
  dossier), sin necesidad de salir del programa ni leer este README.
- **Panel de miniaturas del dossier completo, por hoja**: nuevo panel fijo a
  la derecha del panel de documentos (`ThumbnailRailWidget`), con una
  miniatura de **cada hoja (pagina)** de cada documento de **todas** las
  secciones, en el orden final del dossier, con barra de desplazamiento
  vertical (un documento de varias paginas aparece como varias miniaturas
  seguidas, "Hoja 1 de 5", "Hoja 2 de 5", etc.). Un control deslizante
  "Tamano" agranda o achica las miniaturas segun la necesidad de la
  pantalla o la preferencia de quien lo usa, y esa preferencia se recuerda
  entre sesiones (`AppSettings.thumbnail_rail_zoom`); las miniaturas se
  renderizan una sola vez a buena resolucion y solo se reescalan al hacer
  zoom, sin volver a abrir los PDF. Al seleccionar una miniatura se
  sincroniza automaticamente la seccion (en el arbol) y el documento (en la
  lista central) correspondientes, y viceversa (seleccion en cascada entre
  los tres paneles).
- **Excluir hojas puntuales de un documento**: en un documento de varias
  paginas, desde el panel de miniaturas se puede excluir (o restaurar) una
  hoja especifica del dossier final sin modificar el archivo original ni
  usar otra herramienta (`DocumentItem.excluded_pages`, nuevo campo del
  modelo). Las hojas excluidas se muestran en gris en el panel y el
  documento en la lista central se marca con "N HOJA(S) EXCLUIDA(S)". Al
  generar, `pdf_engine.insert_pdf_pages` omite esas paginas (y las vistas
  previas del dossier tambien reflejan el conteo real de paginas
  resultante). Si un documento queda con una sola hoja, en su lugar se
  ofrece eliminar el documento completo. Desde el menu de clic derecho de
  una miniatura (o con la tecla Suprimir) tambien se puede eliminar el
  documento completo o agregar otro en la misma seccion.
- **Fix: excluir una hoja ya no borra el documento completo por error**: el
  calculo de "cuantas paginas tiene este documento" para decidir si se
  puede excluir una hoja (o si hay que eliminar el documento entero) ahora
  se toma del panel de miniaturas, que ya abrio el PDF real
  (`_rail_page_count_for_document`), en vez de `doc.page_count`, que podia
  no estar actualizado en documentos agregados de ciertas formas (por
  ejemplo, copiados a otra seccion) y hacia que se confundiera un documento
  de varias paginas con uno de una sola. Ademas, excluir una hoja ahora
  siempre pide confirmacion antes de hacerlo (restaurarla no, porque no
  quita nada del dossier).
- **Indicador de posicion "Hoja N de M"**: arriba del panel de miniaturas,
  igual que en Adobe Acrobat o Foxit, se muestra la posicion de la
  miniatura seleccionada sobre el total de hojas de todo el dossier,
  actualizandose con cada seleccion.
- **Pantalla de bienvenida al iniciar**: al abrir el programa aparece una
  breve pantalla de bienvenida (dibujada en el momento, sin depender de
  ningun archivo de imagen) mientras se prepara la interfaz, y el programa
  se abre automaticamente apenas termina (`app/main.py`, `_show_splash`).
- **Fix: el panel de miniaturas ahora incluye las paginas de la plantilla**
  (el archivo base elegido al crear el proyecto), no solo los documentos
  agregados. Antes el total de hojas que se mostraba ahi (y el indicador
  "Hoja N de M") no coincidia con el numero de paginas real del dossier
  final porque las paginas de la plantilla (caratula, indice, separadores)
  no se contaban. Ahora el panel recorre el dossier en su **orden real de
  ensamblado** (`DossierBuilder.build_blocks()`, expuesto como metodo
  publico reutilizando la misma logica de `generate()`), intercalando
  paginas de plantilla y hojas de documentos exactamente como quedaran en
  el PDF final. Las miniaturas de la plantilla se muestran solo como
  referencia (no se pueden excluir ni seleccionar en cascada, ya que no
  pertenecen a un documento propio).
- **Hojas excluidas ahora se ven en rojo**: ademas del texto "(excluida
  del dossier)", la miniatura de una hoja excluida ahora se tine de rojo
  semitransparente (antes solo se ponia en gris), para poder identificar
  de un vistazo cuales hojas no se van a contar en el dossier y decidir
  mas adelante si se vuelven a incluir.
- **El panel de miniaturas ya no congela la interfaz**: renderizar todas
  las hojas del dossier (abrir cada PDF y rasterizar cada pagina) ahora se
  hace en un hilo de fondo (`ThumbnailRailWorker`, `QThread`) en vez de
  bloquear la ventana principal. Se le pasan solo datos inmutables (rutas,
  ids, textos) armados de antemano en el hilo principal, nunca una
  referencia viva al proyecto, para que sea seguro que el usuario lo siga
  editando mientras tanto. Mientras el hilo trabaja se muestra una barra
  de progreso indeterminada arriba de las miniaturas. Tambien se agrego
  cursor de espera + mensaje de progreso en la barra de estado
  ("Agregando documentos... (N/M)") al agregar varios documentos a la vez.
- **Proyectos recientes**: nuevo boton en la barra de herramientas, junto a
  "Abrir proyecto", con un menu desplegable de los ultimos proyectos
  abiertos/guardados (hasta 10) para reabrirlos con un clic; marca cual es
  el proyecto actualmente abierto y permite limpiar el historial.
- **Boton "NO APLICA"**: nuevo boton de casilla en el panel central que,
  al marcarlo sobre una seccion/subseccion sin contenido, agrega
  automaticamente una hoja generica "NO APLICA" (un PDF de una sola
  pagina, configurable en Preferencias o al usarlo por primera vez) como
  contenido de esa seccion. Es reversible: desmarcar el boton quita esa
  hoja sin dejar rastro. Nuevo campo `DocumentItem.is_no_aplica_placeholder`
  y `AppSettings.default_no_aplica_template_path` para identificarla y
  recordar el archivo elegido.
- **Fix: el panel de secciones se achicaba solo y no se podia volver a
  ensanchar**: el titulo del panel central (`section_label`) no tenia
  ajuste de linea (`setWordWrap`), asi que un titulo de seccion largo (ej.
  "2.4 EQUIPO BES, CABLE ELECTRICO, PROTECTORES DE CABLE Y CONECTOR
  ELECTRICO DE SUPERFICIE.") pedia un ancho de una sola linea enorme, y el
  divisor entre paneles le quitaba ese espacio al arbol de secciones de la
  izquierda, angostandolo. Se agrego `setWordWrap(True)` a ese titulo,
  `setChildrenCollapsible(False)` en el divisor entre los tres paneles (para
  que ninguno pueda quedar "atascado" en un ancho casi nulo) y un ancho
  minimo fijo al panel de secciones, para que solo cambie de tamano cuando
  el usuario arrastra el divisor a proposito.
- **El panel de miniaturas se veia demasiado angosto con la ventana no
  maximizada**: al achicar la ventana, el divisor repartia el espacio que
  faltaba entre los tres paneles casi por igual, asi que el panel de
  secciones y el de miniaturas terminaban aplastados junto con el central.
  Ahora el divisor tiene factores de estiramiento (`setStretchFactor`) que
  hacen que, al agrandar o achicar la ventana, sea el **panel central**
  (la lista de documentos, que ya tiene su propia barra de desplazamiento)
  el que absorbe ese cambio, mientras el arbol de secciones y el panel de
  miniaturas mantienen su ancho. Ademas se subio el ancho minimo del panel
  de miniaturas (150 -> 220px) y se le puso un tamano minimo a toda la
  ventana (1000x650) para que nunca se pueda achicar tanto que los tres
  paneles dejen de verse bien. El panel de miniaturas sigue sin tener un
  ancho maximo: se puede arrastrar el divisor para agrandarlo tanto como
  se necesite.
- **Fix (raiz real del problema anterior): el panel de miniaturas seguia
  sin poder ensancharse en una ventana no maximizada**: las tres filas de
  botones del panel central (documentos/subseccion/NO APLICA, subir/bajar/
  eliminar/vista previa/tratamiento de firma, abrir documento/ubicacion)
  estaban en un `QHBoxLayout` normal, cuya suma de anchos minimos (5
  botones con texto largo) imponia un ancho minimo enorme a todo el panel
  central -- eso, aunque invisible, era lo que en realidad le dejaba muy
  poco espacio disponible al arbol de secciones y al panel de miniaturas
  para poder agrandarse, sin importar la ventana. Ahora cada fila de
  botones va dentro de un `QScrollArea` horizontal (`_wrap_button_row`):
  si no entran todos los botones, aparece una barra de desplazamiento en
  esa fila en particular en vez de forzar que toda la ventana sea mas
  ancha, liberando ese espacio para que el usuario ensanche el arbol de
  secciones o el panel de miniaturas a su gusto en cualquier tamano de
  ventana.
- **Icono propio de la aplicacion**: `assets/icon.ico` (16/32/48/256 px).
  `build_exe.bat` pasa `--icon assets\icon.ico` (icono del .exe en el
  Explorador de Windows) y `--add-data` para que tambien este disponible en
  tiempo de ejecucion; `app/main.py` lo carga con `app.setWindowIcon(...)`
  para que aparezca en la barra de tareas y la barra de titulo tanto
  corriendo desde el codigo fuente como ya compilado.
- **Instalador (Setup.exe) con Inno Setup**: `installer.iss` genera un
  instalador por usuario (`PrivilegesRequired=lowest`, no requiere ser
  administrador), con accesos en el Menu Inicio y, opcionalmente, en el
  Escritorio, y su propio desinstalador. `build_exe.bat` detecta `ISCC.exe`
  automaticamente si Inno Setup esta instalado y compila el instalador
  despues del `.exe`.
- **Autoguardado en segundo plano y recuperacion ante un cierre inesperado**:
  ademas de "Guardar" (explicito), el proyecto abierto se autoguarda solo
  (`ProjectService.autosave`, en `AppData/DossierBuilderQAQC/autosave/`,
  identificado por el id del proyecto, no por su ruta -- funciona incluso
  con un proyecto que todavia nunca se guardo en disco). Se dispara unos
  segundos despues de cada cambio (`MainWindow._schedule_autosave`, timer
  "debounce" de 3s) y, como red de seguridad adicional, al menos cada 30s si
  hay cambios sin guardar. Al abrir la aplicacion, `ProjectService.
  list_recoverable_autosaves()` detecta autoguardados mas nuevos que su
  archivo `.dossierproj` real (indicio de que la aplicacion se cerro antes
  de guardar manualmente) y ofrece recuperarlos; los que ya estan al dia se
  descartan en silencio. Al guardar manualmente o al descartar los cambios
  desde el dialogo de cierre, el autoguardado correspondiente se borra, para
  no volver a preguntar por el.
- **Mas resistencia a cierres silenciosos en el hilo de miniaturas**: el
  cuerpo completo de `ThumbnailRailWorker.run()` ahora esta protegido con un
  `try/except` amplio que nunca deja morir el hilo en silencio -- una
  excepcion en un `QThread` de PySide6 no llega al manejador global de
  errores de la ventana principal (eso solo cubre el hilo principal), asi
  que sin esta red el hilo terminaba sin avisar a nadie y el panel de
  miniaturas quedaba congelado sin explicacion. Ahora, ante cualquier error
  inesperado, se avisa en la barra de estado (nueva señal `failed`) y queda
  registrado en el log. Esto no puede evitar, en casos extremos, que un PDF
  severamente corrupto haga fallar a la libreria de PDF a un nivel que
  ningun programa puede interceptar -- para ese escenario esta el
  autoguardado descrito arriba, que limita la perdida a, como mucho, los
  ultimos segundos de trabajo.
- **Fecha y hora en "Proyectos recientes"**: cada entrada del historial
  (`AppSettings.recent_projects`, ahora `list[dict]` con `path` y
  `opened_at` en vez de solo texto, con migracion automatica de
  `settings.json` guardados por versiones anteriores) muestra entre
  parentesis cuando se abrio o guardo por ultima vez, en hora local
  (`dd/mm/aaaa hh:mm`).
- **Revertido: respaldo de originales por seccion para TUBERIA**. Se habia
  agregado un campo `SectionNode.always_backup_originals` para que, en
  secciones como TUBERIA, se copiara a `00_ORIGINALES_FIRMADOS/` **todo**
  documento de la seccion, firmado o no. Al probarlo en un proyecto real
  quedo claro que no era lo correcto: esa carpeta debe contener
  **unicamente** documentos con firma electronica real, y con ese campo
  activado tambien entraban ahi guias de remision sin firma. Se revirtio
  por completo (no queda ningun campo ni opcion de menu al respecto):
  `00_ORIGINALES_FIRMADOS/` vuelve a depender exclusivamente de
  `keep_backup_of_signed_originals` + que el documento tenga firma
  (`DocumentItem.will_be_flattened`), sin excepciones por seccion. Un
  documento firmado dentro de TUBERIA sigue respaldandose ahi con
  normalidad, como cualquier otro documento firmado en cualquier seccion;
  lo que ya no pasa es que se fuerce a los que no tienen firma.
- **Las secciones de "Guias de Remision" nunca se respaldan, ni firmadas**:
  pedido explicito de seguimiento al punto anterior. A diferencia de
  cualquier otra seccion (donde el respaldo en `00_ORIGINALES_FIRMADOS/`
  depende solo de si el documento tiene firma), una seccion cuyo titulo
  contenga "GUIA(S) DE REMISION" (TUBERIA, HERRAMIENTAS, EQUIPO BES, etc.,
  sin importar tildes/mayusculas: `DossierBuilder._is_guia_de_remision_section`)
  nunca copia sus documentos ahi, **aunque tengan firma y se vayan a
  aplanar con normalidad** -- esa carpeta es para los originales firmados
  de certificados/documentos tecnicos, no para guias de remision. Es la
  unica excepcion por titulo de seccion que existe sobre la regla general.
- **Fix: "Fallo al aplanar ...: code=5: Overly large image"**. Un PDF con
  una imagen incrustada de resolucion muy alta (un escaneo o captura de
  pantalla) puede hacer que MuPDF rechace renderizarla a la resolucion de
  aplanado configurada (450 DPI por defecto), por un limite de seguridad
  interno de la libreria contra imagenes desproporcionadas -- no un error
  del archivo. Antes, esto hacia fallar toda la generacion del dossier.
  Ahora `flatten_pdf()` reintenta automaticamente a una resolucion menor
  (`_DPI_FALLBACK_LADDER`: 300 -> 200 -> 150 -> 100 -> 72 DPI, solo los
  peldanos por debajo de lo configurado) hasta que el renderizado funcione,
  dejando registrado en el log que ese documento en particular se aplano a
  menor resolucion. Si incluso el peldano mas bajo falla (imagen
  excepcionalmente grande), el mensaje de error que ve el usuario ahora
  explica la causa real y sugiere una solucion (reducir la imagen en el
  PDF original, o usar "Conservar original" en vez de aplanar ese
  documento) en vez de mostrar solo el codigo de error crudo de MuPDF.
- **Plantilla LDSS generada automaticamente desde Word**: al crear un
  proyecto nuevo, en vez de subir siempre un PDF ya armado, se puede elegir
  **LDSS** (`ChooseTemplateTypeDialog`) y la plantilla (caratula, indice y
  caratula del CD) se genera sola:
  - `assets/templates/ldss.docx` es la plantilla Word versionada con la
    app, con sus secciones en estilos "Heading 1"/"Heading 2" (que Word
    convierte automaticamente en marcadores del PDF al exportar -- no hace
    falta construir bookmarks a mano) y 6 campos resaltados en amarillo
    como guia visual: N.&deg; de Reacondicionamiento, Codigo, PAD, Pozo,
    Locacion y Mes/Ano.
  - `app/core/template_filler.py` completa esos 6 campos con los datos del
    proyecto (pedidos en el mismo formulario de Metadatos, antes de crear
    el proyecto), tanto en la portada como en la caratula del CD -- esta
    ultima armada con cuadros de texto (`w:txbxContent`), que la API de
    alto nivel de `python-docx` no ve por defecto, asi que se recorren a
    mano via XML. El resto del documento (titulos, logos, Contrato,
    Bloque) no se toca.
  - `app/core/word_pdf_converter.py` convierte el Word ya completado a PDF
    usando **Microsoft Word instalado en la maquina** (automatizacion COM
    con `pywin32`, Windows unicamente) -- es el propio Word el que genera
    los marcadores del PDF a partir de los encabezados, con maxima
    fidelidad al diseno original (logos, resaltados, posicion exacta de
    los cuadros de texto). Si Word no esta disponible, se avisa con un
    mensaje claro y no se crea el proyecto (se puede reintentar o elegir
    "Subir mi propio PDF" en su lugar).
  - Nuevos campos en `ProjectMetadata`: `pad`, `locacion`, `mes`, `anio`
    (los dos ultimos separados de `fecha`, que sigue siendo texto libre de
    formato variable, para no mezclar usos).
  - Validado de punta a punta contra la plantilla real provista: los 6
    campos se completan correctamente en ambas paginas, los campos NO
    pedidos (Contrato, Bloque) quedan intactos, y una conversion de prueba
    a PDF (con LibreOffice, como verificacion estructural -- la app en si
    usa Microsoft Word) confirmo que los marcadores (`/Outlines`) se
    generan solos a partir de los encabezados.
- **Fix: la plantilla LDSS generada no traia indice y quedaba con el
  resaltado amarillo en el documento final**. Dos causas reales,
  reportadas al probarlo:
  1. `Word.ExportAsFixedFormat()` exporta el PDF SIN NINGUN marcador por
     defecto (`CreateBookmarks=wdExportCreateNoBookmarks=0`) si no se
     indica lo contrario, aunque el Word tenga encabezados "Heading
     1"/"Heading 2". `app/core/word_pdf_converter.py` ahora pasa
     `CreateBookmarks=wdExportCreateHeadingBookmarks(1)` explicitamente,
     que es todo el motivo de usar la conversion de Word en primer lugar.
  2. El resaltado amarillo de la plantilla original era solo una guia
     visual (que datos cambiar por pozo), pero quedaba intacto en el
     documento final. Ahora, despues de completar los campos, se recorre
     TODO el documento (cuerpo y cuadros de texto) y se quita el resaltado
     de cualquier run que todavia lo tenga.
- **Plantilla WO CAPEX, con el mismo mecanismo que LDSS, mas auto-llenado
  del Contrato**: segunda plantilla generada automaticamente
  (`assets/templates/wo_capex.docx`), reusando el mismo motor de
  reemplazo de `app/core/template_filler.py` (refactorizado para
  compartirse entre ambas plantillas, ya que usan la misma convencion de
  resaltado). Dos diferencias reales entre plantillas que el motor
  compartido ya contempla: el codigo del documento va "desnudo" (sin
  etiqueta "CODIGO:") tambien en la portada de WO CAPEX, y el numero de
  reacondicionamiento en su caratula del CD usa la etiqueta "CAPEX #" en
  vez de "REACONDICIONAMIENTO #" (`_REACONDICIONAMIENTO_PREFIXES` acepta
  ambas). Ademas, a pedido del usuario, el **Contrato** ahora tambien se
  completa (antes quedaba fijo en ambas plantillas, sin estar resaltado;
  se identifica por etiqueta "CONTRATO N.º:" en la portada y por su valor
  conocido en la linea suelta de la caratula del CD) y se recuerda como
  valor por defecto en `AppSettings.default_contrato`
  (`"O-02158-PAM-EP-2015"` de entrada), para precompletar el formulario de
  Metadatos al crear un proyecto nuevo y no tener que volver a escribirlo
  cada vez. Validado de punta a punta con valores de prueba distintos a
  los de la plantilla original, confirmando que cada campo realmente se
  sustituye (no solo que coincide por casualidad) -- suite completa de
  tests corrida con `pytest` real (95 pruebas, todas en verde).
- **Plantilla PCI (Perforacion y Completacion Inicial), tercera plantilla
  generada automaticamente**: mismo motor compartido en
  `app/core/template_filler.py` (`assets/templates/pci.docx`), con dos
  diferencias reales que el motor ya contempla:
  - PCI no tiene numero de reacondicionamiento/WO (es un evento unico, no
    repetido como LDSS/WO CAPEX): `_fill_template()` ahora recibe por
    plantilla que campos son realmente esperados
    (`expected_fields`/`_FIELDS_PCI` vs. `_FIELDS_LDSS_WO_CAPEX`), para no
    advertir por un campo que esa plantilla nunca tuvo.
  - El pozo tambien aparece resaltado **dentro del texto explicativo** de
    un par de subsecciones (citando el nombre de otro reporte, ej. "...Pozo
    ACAR-276WIW", sin ninguna etiqueta ni ser el parrafo entero resaltado)
    -- pedido explicito del usuario, confirmado en sus paginas 21 y 23.
    Nueva regla de "ultimo recurso" `_fill_inline_pozo_mention()`: si un
    parrafo tiene resaltado pero no coincidio con ninguna regla mas
    especifica, se asume que es una mencion del pozo dentro de una frase y
    se reemplaza solo esa parte, sin tocar el resto del texto.
  - Validado de punta a punta contra la plantilla real (incluye las dos
    menciones dentro del texto, en `tests/test_template_filler.py`).
- **Selector de tipo de plantilla rediseñado (mas visible)**: a pedido del
  usuario ("no es muy visible"), `ChooseTemplateTypeDialog` paso de una
  lista de radios sueltos a **tarjetas clickeables**
  (`_TemplateOptionCard`, en `app/ui/dialogs.py`): titulo en negrita,
  descripcion debajo, borde propio que se resalta con el color de acento
  del tema activo cuando esta seleccionada, y un clic en cualquier parte de
  la tarjeta (no solo el circulo chico del radio) la selecciona. La lista
  de opciones es ahora una tabla de datos (clave, titulo, detalle) en vez
  de un bloque de codigo por cada radio, para que agregar una plantilla
  nueva en el futuro sea una linea, no repetir la estructura entera.
- **Carpeta de salida `04_GRAFICAS_DE_TORQUE/`**: a pedido del usuario
  ("falta una carpeta que diga Graficas de Torque"), cualquier seccion de
  "Graficas de Torque" (presente, con nombre algo distinto, en las tres
  plantillas: "GRAFICAS DE TORQUE COMPUTARIZADO" en LDSS, "GRAFICAS DE
  TORQUE DE TUBERIA" en WO CAPEX y PCI) ahora respalda TODOS sus
  documentos en esta carpeta nueva, tengan firma o no -- a diferencia de
  `00_ORIGINALES_FIRMADOS/`, que solo es para documentos firmados. Mismo
  mecanismo que esa carpeta: copia intacta del original, renombrada al
  final con el prefijo `pag {N}_` segun donde termino en el dossier final
  (`DossierBuilder._is_graficas_de_torque_section`,
  `DocumentItem.torque_backup_path`;
  `_rename_signed_originals_with_page_numbers` se renombro a
  `_rename_backups_with_page_numbers`, ahora cubre ambas carpetas).
- **Editar metadatos ahora actualiza tambien la caratula generada**: antes,
  el boton "Metadatos" solo actualizaba el nombre de archivo de salida y
  las propiedades invisibles del PDF (Titulo/Autor/Asunto), pero la
  caratula (portada + indice + caratula de CD) de una plantilla generada
  automaticamente (LDSS, WO CAPEX o PCI) quedaba con los valores
  originales si se corregia algun dato despues de crear el proyecto. Ahora,
  al confirmar el dialogo de metadatos, si el proyecto se creo con una de
  esas plantillas se regenera la caratula (mismo Word, mismos datos
  nuevos) y se reemplaza en el mismo archivo, sin tocar el arbol de
  secciones ni los documentos ya agregados (la cantidad/orden de paginas
  de la plantilla no cambia, solo el texto). Si la regeneracion falla (ej.
  Word no disponible), los metadatos igual quedan guardados y se avisa que
  la caratula conserva los valores anteriores. Nuevo campo
  `Project.generated_template_kind` ("ldss"/"wo_capex"/"pci"/`None` si se
  subio un PDF propio) para saber cuando aplica
  (`MainWindow._regenerate_template_caratula_if_applicable`).

## Roadmap / Fase 4

No implementado todavía, pendiente para una siguiente iteración:

- Soporte multi-idioma (actualmente solo español).
- Validación estructural avanzada de PDF con `pikepdf`/`qpdf` (reparación
  de PDF dañados, análisis más profundo de PAdES).
- Reconocimiento y validación de vigencia de certificados en firmas PAdES.
- Miniaturas de TODAS las páginas de cada documento (hoy solo la primera),
  con carga diferida (lazy) para no saturar la memoria en dossiers enormes.

## Limitaciones conocidas del MVP

- La vista previa es por documento individual, no del dossier completo ya
  ensamblado.
- El reporte de generación en PDF es un resumen simple (texto), no incluye
  gráficos ni miniaturas.
