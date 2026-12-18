"""Ventana principal de Dossier Builder QA/QC."""
from __future__ import annotations

import getpass
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import fitz  # PyMuPDF
from PySide6.QtCore import QSize, QThread, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSlider,
    QSplitter,
    QStatusBar,
    QStyle,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.core import pdf_engine, template_filler
from app.core.bookmark_manager import build_section_tree_from_toc, renumber_sections
from app.core.dossier_builder import CancelledError, DossierBuilder, DossierGenerationError, GenerationResult
from app.core.project import ProjectError, ProjectService
from app.core.signature_detector import detect_signatures
from app.core.validator import validate_project
from app.core.word_pdf_converter import WordConversionError
from app.models.document_model import DocumentItem, DocumentStatus, SignatureTreatment
from app.models.project_model import ProjectMetadata
from app.models.section_model import SectionNode
from app.services.database import DatabaseService
from app.services.logger import get_logger
from app.services.settings import SettingsService
from app.ui.dialogs import (
    AboutDialog,
    AuditLogDialog,
    AutoDistributeDialog,
    ChooseTemplateTypeDialog,
    DossierOutlinePreviewDialog,
    DossierThumbnailPreviewDialog,
    MetadataDialog,
    NewSectionDialog,
    PdfPreviewDialog,
    PreferencesDialog,
    SettingsDialog,
    UserManualDialog,
    ValidationResultsDialog,
    flatten_section_options,
    render_pdf_page_image,
)
from app.ui.theme import apply_theme
from app.ui.widgets import DocumentListWidget, RailEntry, SectionTreeWidget, ThumbnailRailWidget
from app.utils.naming import render_naming_pattern

# Relaciona project.generated_template_kind con la plantilla Word que lo
# genero (ver app.core.template_filler): permite, al editar los metadatos de
# un proyecto ya creado, volver a generar su caratula (portada + indice +
# caratula de CD) con los datos corregidos en vez de dejarla desactualizada
# (ver MainWindow.edit_metadata). Un proyecto creado subiendo su propio PDF
# ya armado no tiene entrada aqui (generated_template_kind es None).
_GENERATED_TEMPLATE_KINDS: dict[str, tuple[str, Callable]] = {
    "ldss": ("LDSS", template_filler.generate_ldss_template_pdf),
    "wo_capex": ("WO CAPEX", template_filler.generate_wo_capex_template_pdf),
    "pci": ("PCI", template_filler.generate_pci_template_pdf),
}

logger = get_logger("ui.main_window")


class GenerationWorker(QThread):
    """Ejecuta DossierBuilder.generate() en un hilo aparte para no congelar la UI."""

    progress = Signal(int, int, str)
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, project, output_root: str, output_filename: Optional[str] = None):
        super().__init__()
        self.project = project
        self.output_root = output_root
        self.output_filename = output_filename
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def run(self) -> None:  # noqa: D102 - metodo estandar de QThread
        builder = DossierBuilder(self.project)
        try:
            result = builder.generate(
                self.output_root,
                output_filename=self.output_filename,
                progress_cb=lambda cur, total, msg: self.progress.emit(cur, total, msg),
                cancel_check=lambda: self._cancelled,
            )
            self.finished_ok.emit(result)
        except CancelledError as exc:
            self.failed.emit(str(exc))
        except DossierGenerationError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001 - no debe tumbar la aplicacion
            logger.exception("Error inesperado generando el dossier")
            self.failed.emit(f"Error inesperado: {exc}")


class ThumbnailRailWorker(QThread):
    """Renderiza en un hilo aparte todas las miniaturas del panel lateral,
    para no congelar la interfaz mientras se abren y rasterizan los PDF.

    Recibe ``specs`` ya armados por la ventana principal (rutas de archivo,
    ids, textos -- datos inmutables de solo lectura) en vez de una
    referencia viva al proyecto: asi el hilo de fondo nunca toca el modelo
    del proyecto mientras el usuario lo sigue editando desde la interfaz.
    Usa ``QImage`` (seguro entre hilos) en vez de ``QPixmap`` (que solo debe
    crearse en el hilo principal); la conversion final a QPixmap la hace
    quien reciba la señal ``finished_ok``.
    """

    finished_ok = Signal(list)
    # Emitida si algo salio mal de forma inesperada (no un PDF puntual danado,
    # eso ya se maneja arriba sin interrumpir el resto): permite que la
    # ventana principal se entere y avise, en vez de que el hilo muera en
    # silencio y el panel de miniaturas quede congelado sin explicacion.
    failed = Signal(str)

    def __init__(self, specs: list[tuple], render_width: int):
        super().__init__()
        self._specs = specs
        self._render_width = render_width

    def run(self) -> None:  # noqa: D102 - metodo estandar de QThread
        # Todo el cuerpo esta protegido con un try/except amplio a proposito:
        # una excepcion sin capturar dentro de un QThread no llega al
        # "sys.excepthook" de la ventana principal (eso solo cubre el hilo
        # principal), asi que sin esta red el hilo simplemente terminaria sin
        # avisar a nadie -- exactamente el tipo de "se cierra sin
        # notificacion" que no se debe permitir.
        try:
            rendered: list[tuple] = []
            template_doc: Optional[fitz.Document] = None
            template_open_failed = False

            for spec in self._specs:
                kind = spec[0]
                if kind == "template":
                    _, template_path, page_index = spec
                    if template_doc is None and not template_open_failed and template_path:
                        try:
                            template_doc = fitz.open(template_path)
                        except Exception:  # noqa: BLE001 - una plantilla danada no debe romper el panel
                            template_open_failed = True
                    image = None
                    if template_doc is not None:
                        image = render_pdf_page_image(template_doc, page_index, self._render_width)
                    rendered.append((None, None, page_index, f"Plantilla\nPagina {page_index + 1}", image, False))
                elif kind == "doc":
                    _, document_id, section_id, section_label, name, source_path, excluded = spec
                    if not source_path or not Path(source_path).exists():
                        caption = f"{section_label}\n{name}\n(archivo no disponible)"
                        rendered.append((document_id, section_id, 0, caption, None, False))
                        continue
                    try:
                        source_doc = fitz.open(source_path)
                    except Exception:  # noqa: BLE001 - un archivo danado no debe romper el panel
                        caption = f"{section_label}\n{name}\n(no se pudo abrir)"
                        rendered.append((document_id, section_id, 0, caption, None, False))
                        continue
                    try:
                        total_pages = source_doc.page_count
                        for page_index in range(total_pages):
                            is_excluded = page_index in excluded
                            image = render_pdf_page_image(source_doc, page_index, self._render_width)
                            caption = f"{section_label}\n{name}"
                            if total_pages > 1:
                                caption += f"\nHoja {page_index + 1} de {total_pages}"
                            if is_excluded:
                                caption += "\n(excluida del dossier)"
                            rendered.append((document_id, section_id, page_index, caption, image, is_excluded))
                    except Exception:  # noqa: BLE001 - una pagina puntual danada no debe romper el panel
                        logger.exception("Fallo al renderizar paginas de '%s'", name)
                    finally:
                        source_doc.close()

            if template_doc is not None:
                template_doc.close()

            self.finished_ok.emit(rendered)
        except Exception as exc:  # noqa: BLE001 - nunca debe matar el hilo en silencio
            logger.exception("Error inesperado generando miniaturas")
            self.failed.emit(f"No se pudieron generar las miniaturas: {exc}")


class AutosaveWorker(QThread):
    """Escribe el autoguardado a disco en un hilo aparte.

    ``wrapper`` ya viene armado (``ProjectService.build_autosave_wrapper``,
    hecho en el hilo principal: solo recorre estructuras en memoria, es
    practicamente instantaneo) -- este hilo solo hace la parte que puede
    demorar, la escritura a disco en si (``write_autosave_wrapper``), para
    que un disco lento, un antivirus escaneando o OneDrive sincronizando no
    congelen la interfaz mientras tanto.
    """

    failed = Signal(str)

    def __init__(self, project_service: ProjectService, wrapper: dict, path: Path):
        super().__init__()
        self._project_service = project_service
        self._wrapper = wrapper
        self._path = path

    def run(self) -> None:  # noqa: D102 - metodo estandar de QThread
        try:
            self._project_service.write_autosave_wrapper(self._wrapper, self._path)
        except Exception as exc:  # noqa: BLE001 - un fallo de autoguardado no debe tumbar nada
            logger.exception("Fallo al escribir el autoguardado en segundo plano")
            self.failed.emit(str(exc))


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Dossier Builder QA/QC")
        self.resize(1280, 820)
        # Con la ventana mas chica que esto, los tres paneles (secciones,
        # documentos, miniaturas) ya no entran con un ancho legible; mejor
        # no dejar achicar tanto la ventana que deje de verse bien.
        self.setMinimumSize(1000, 650)

        self.database = DatabaseService()
        self.project_service = ProjectService(database=self.database)
        self.settings_service = SettingsService()

        self.project = None
        self.current_section_id: Optional[str] = None
        self._generation_worker: Optional[GenerationWorker] = None
        self._progress_dialog: Optional[QProgressDialog] = None
        self._dirty = False  # True si hay cambios del proyecto sin guardar
        # Evita bucles al sincronizar la seleccion entre el arbol de
        # secciones, la lista de documentos y el panel de miniaturas.
        self._syncing_selection = False
        self._thumbnail_worker: Optional[ThumbnailRailWorker] = None
        self._autosave_worker: Optional[AutosaveWorker] = None
        # Cualquier hilo de fondo (miniaturas, generacion) que se haya
        # descartado/reemplazado mientras todavia seguia corriendo, se
        # mantiene vivo aqui hasta que realmente termine solo. Ver
        # _keep_worker_alive_until_finished para el motivo exacto (critico:
        # nunca se debe dejar que Python pierda la ultima referencia a un
        # QThread mientras su run() todavia esta activo).
        self._discarded_workers: list[QThread] = []

        # Autoguardado: ademas de "Guardar" (explicito), el proyecto se
        # respalda solo mientras se trabaja, para no perder avances si la
        # aplicacion llegara a cerrarse de forma inesperada. Un temporizador
        # "debounce" (se reinicia con cada cambio) autoguarda poco despues de
        # la ultima edicion, para que se sienta "en tiempo real" sin escribir
        # a disco en cada tecla; uno periodico de respaldo asegura que, aunque
        # se este editando sin pausa, nunca pasen mas de
        # _AUTOSAVE_PERIODIC_MS sin un autoguardado.
        self._AUTOSAVE_DEBOUNCE_MS = 3000
        self._AUTOSAVE_PERIODIC_MS = 30000
        self._autosave_timer = QTimer(self)
        self._autosave_timer.setSingleShot(True)
        self._autosave_timer.timeout.connect(self._perform_autosave)
        self._autosave_periodic_timer = QTimer(self)
        self._autosave_periodic_timer.setInterval(self._AUTOSAVE_PERIODIC_MS)
        self._autosave_periodic_timer.timeout.connect(self._perform_autosave)
        self._autosave_periodic_timer.start()

        self._build_toolbar()
        self._build_central_widget()
        self.setStatusBar(QStatusBar())

        self._refresh_ui()
        # Se pospone al proximo ciclo del loop de eventos (en vez de llamarse
        # aqui directamente) a proposito: este constructor corre ANTES de
        # que main.py muestre la ventana y cierre la pantalla de bienvenida
        # (que ademas queda siempre "encima" de todo). Si esta revision
        # encuentra un autoguardado pendiente y muestra su dialogo de
        # confirmacion aqui mismo, ese dialogo puede quedar tapado detras de
        # la pantalla de bienvenida -- la aplicacion parece "colgada" en el
        # splash, cuando en realidad esta esperando un clic en un dialogo que
        # no se ve. Con QTimer.singleShot(0, ...) la revision se hace recien
        # cuando el loop de eventos ya esta corriendo, con la ventana
        # principal visible y la pantalla de bienvenida ya cerrada.
        QTimer.singleShot(0, self._check_for_crash_recovery)

    def _log_action(self, action: str, details: str = "") -> None:
        """Registra en el historial del proyecto quien (usuario de Windows)
        hizo que accion, para poder saber que modifico cada persona que
        haya abierto el proyecto, aunque sea desde otra computadora."""
        if self.project is None:
            return
        self.project.log_action(getpass.getuser(), action, details)

    def _touch_project(self, action: str = "", details: str = "") -> None:
        """Marca el proyecto como modificado (fecha + estado 'sin guardar')
        y, si se indica una accion, la agrega al historial de cambios.

        Se usa en vez de llamar directamente a ``self.project.touch()`` para
        que la ventana sepa, ademas, que hay cambios pendientes y pregunte
        antes de cerrarse si el usuario no los guardo.
        """
        self.project.touch()
        self._dirty = True
        if action:
            self._log_action(action, details)
        self._schedule_autosave()

    def _schedule_autosave(self) -> None:
        if self.project is None:
            return
        self._autosave_timer.start(self._AUTOSAVE_DEBOUNCE_MS)

    def _perform_autosave(self) -> None:
        """Dispara un autoguardado en segundo plano (``AutosaveWorker``).

        La parte que recorre el proyecto (``build_autosave_wrapper``) se
        hace aqui mismo, en el hilo principal, porque es practicamente
        instantanea (solo arma diccionarios en memoria); la escritura a
        disco en si -- la parte que puede demorar si el disco esta lento,
        hay un antivirus escaneando, o la carpeta esta sincronizada con
        OneDrive -- se hace en un hilo aparte para que nunca congele la
        interfaz. Si ya hay un autoguardado en curso, este tick se saltea
        (el siguiente, 3 o 30 segundos despues, lo va a volver a intentar)
        en vez de acumular hilos.
        """
        if self.project is None or not self._dirty:
            return
        if self._autosave_worker is not None:
            return
        try:
            wrapper = self.project_service.build_autosave_wrapper(self.project)
            path = self.project_service.autosave_path(self.project)
        except Exception:  # noqa: BLE001 - un fallo de autoguardado no debe tumbar nada
            logger.exception("Fallo al preparar el autoguardado automatico del proyecto")
            return

        worker = AutosaveWorker(self.project_service, wrapper, path)
        worker.failed.connect(self._on_autosave_failed)
        worker.finished.connect(self._on_autosave_worker_finished)
        self._autosave_worker = worker
        worker.start()

    def _on_autosave_worker_finished(self) -> None:
        self._autosave_worker = None

    def _on_autosave_failed(self, message: str) -> None:
        # Un fallo puntual de autoguardado no debe molestar al usuario cada
        # vez (podria repetirse cada pocos segundos); queda en el log para
        # poder diagnosticarlo, y el proximo tick simplemente lo reintenta.
        logger.warning("Autoguardado en segundo plano fallo: %s", message)

    def _check_for_crash_recovery(self) -> None:
        """Al abrir la aplicacion, revisa si quedo algun autoguardado mas
        reciente que su archivo .dossierproj real (indicio de que la
        aplicacion se cerro antes de que el usuario llegara a guardar) y
        ofrece recuperarlo. Los autoguardados ya al dia se descartan en
        silencio dentro de ProjectService.list_recoverable_autosaves()."""
        try:
            recoverable = self.project_service.list_recoverable_autosaves()
        except Exception:  # noqa: BLE001 - esto nunca debe impedir que la ventana abra
            logger.exception("Fallo al revisar autoguardados pendientes")
            return

        for entry in recoverable:
            autosave_path = entry["autosave_path"]
            answer = QMessageBox.question(
                self,
                "Recuperacion automatica disponible",
                f"Se encontro un autoguardado de '{entry['project_name']}' "
                f"({entry['autosaved_at']}) que no llego a guardarse manualmente, "
                "probablemente porque la aplicacion se cerro de forma inesperada.\n\n"
                "Desea recuperarlo ahora?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.Yes,
            )
            if answer != QMessageBox.Yes:
                self.project_service.discard_autosave_at(autosave_path)
                continue
            try:
                project = self.project_service.load_autosave(autosave_path)
            except Exception as exc:  # noqa: BLE001 - un autoguardado corrupto no debe tumbar nada
                logger.exception("No se pudo recuperar el autoguardado '%s'", autosave_path)
                QMessageBox.warning(self, "Recuperacion automatica", f"No se pudo recuperar: {exc}")
                continue
            self.project = project
            self.current_section_id = None
            self._dirty = True  # recuperado: aun no coincide con el ultimo .dossierproj guardado
            self._refresh_ui()
            self.statusBar().showMessage(
                "Proyecto recuperado desde autoguardado. Revise y guarde cuando este listo.", 8000
            )
            # Solo se puede tener un proyecto abierto a la vez en esta ventana:
            # el resto de los autoguardados pendientes se preguntan la
            # proxima vez que se abra la aplicacion.
            break

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - nombre Qt
        if self.project is not None and self._dirty:
            answer = QMessageBox.question(
                self,
                "Cambios sin guardar",
                "Hay cambios sin guardar en el proyecto actual. Desea guardarlos antes de salir?",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
                QMessageBox.Save,
            )
            if answer == QMessageBox.Cancel:
                event.ignore()
                return
            if answer == QMessageBox.Save:
                self.save_project()
                if self._dirty:
                    # El usuario cancelo el dialogo de guardado (p. ej. "Guardar
                    # como" sin elegir ruta, o un error al escribir el archivo):
                    # no se cierra la aplicacion para no perder los cambios.
                    event.ignore()
                    return
            elif answer == QMessageBox.Discard:
                # El usuario eligio explicitamente no guardar: el autoguardado
                # tambien se descarta, para no ofrecer "recuperarlo" despues.
                self.project_service.discard_autosave(self.project)

        if not self._wait_for_background_workers():
            QMessageBox.information(
                self,
                "Operacion en curso",
                "Todavia hay una operacion en segundo plano en curso (generando el dossier, "
                "cargando miniaturas o autoguardando) que no termino dentro del tiempo de "
                "espera. Por seguridad, la aplicacion no se cierra todavia: espere unos "
                "segundos y vuelva a intentar cerrarla. Si estaba generando el dossier, "
                "tambien puede cancelarlo con el boton 'Cancelar' del cuadro de progreso.",
            )
            event.ignore()
            return
        event.accept()

    def _wait_for_background_workers(self) -> bool:
        """Ultimo paso antes de cerrar la aplicacion: si algun hilo de fondo
        (miniaturas, autoguardado o generacion) todavia estuviera corriendo
        en este preciso momento, se espera a que termine en vez de dejar que
        la ventana se destruya con el hilo todavia activo -- ver
        _cancel_thumbnail_worker para el motivo exacto por el que eso puede
        abortar toda la aplicacion de forma instantanea y silenciosa.

        Devuelve True si es seguro cerrar (nada seguia corriendo, o todo
        termino dentro de la espera). Devuelve False si algo seguia
        corriendo despues de esperar -- en ese caso NUNCA se debe cerrar la
        ventana de todas formas: eso recrearia el mismo riesgo que esta
        funcion existe para evitar. En la practica, la espera casi nunca se
        nota: la mayoria de estos hilos ya termino para cuando el usuario
        llega a cerrar la ventana."""
        candidates = list(self._discarded_workers)
        candidates.extend(
            w for w in (self._thumbnail_worker, self._autosave_worker, self._generation_worker) if w is not None
        )
        all_finished = True
        for worker in candidates:
            if worker.isRunning() and not worker.wait(5000):
                all_finished = False
        return all_finished

    # ------------------------------------------------------------------
    # Construccion de la interfaz
    # ------------------------------------------------------------------
    def _build_toolbar(self) -> None:
        # Se usan dos QToolBar en filas separadas (en vez de una sola barra
        # larga) para que quepan todas las acciones sin depender del boton
        # de desborde "»" de Qt, que ademas es dificil de ver en tema oscuro
        # (ver estilo de QToolButton#qt_toolbar_ext_button en theme.py).
        toolbar_top = QToolBar("Proyecto")
        toolbar_top.setObjectName("toolbarProyecto")
        toolbar_top.setMovable(False)
        toolbar_top.setFloatable(False)
        toolbar_top.setIconSize(QSize(18, 18))
        toolbar_top.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.addToolBar(toolbar_top)
        self.addToolBarBreak()

        toolbar_bottom = QToolBar("Dossier")
        toolbar_bottom.setObjectName("toolbarDossier")
        toolbar_bottom.setMovable(False)
        toolbar_bottom.setFloatable(False)
        toolbar_bottom.setIconSize(QSize(18, 18))
        toolbar_bottom.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        self.addToolBar(toolbar_bottom)

        style = self.style()

        def add_action(toolbar: QToolBar, text: str, handler, icon: Optional[QStyle.StandardPixmap] = None) -> QAction:
            action = QAction(text, self)
            if icon is not None:
                action.setIcon(style.standardIcon(icon))
            action.triggered.connect(handler)
            toolbar.addAction(action)
            return action

        # Fila 1: gestion del proyecto (archivo, metadatos, configuracion).
        add_action(toolbar_top, "Nuevo proyecto", self.new_project, QStyle.SP_FileIcon)
        add_action(toolbar_top, "Abrir proyecto", self.open_project, QStyle.SP_DialogOpenButton)

        self.recent_projects_menu = QMenu(self)
        self.recent_projects_menu.aboutToShow.connect(self._populate_recent_projects_menu)
        recent_button = QToolButton()
        recent_button.setText("Proyectos recientes")
        recent_button.setToolTip("Ver y abrir proyectos usados recientemente")
        recent_button.setIcon(style.standardIcon(QStyle.SP_DirOpenIcon))
        recent_button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        recent_button.setPopupMode(QToolButton.InstantPopup)
        recent_button.setMenu(self.recent_projects_menu)
        toolbar_top.addWidget(recent_button)

        add_action(toolbar_top, "Guardar", self.save_project, QStyle.SP_DialogSaveButton)
        add_action(toolbar_top, "Guardar como...", self.save_project_as, QStyle.SP_DriveFDIcon)
        toolbar_top.addSeparator()
        add_action(toolbar_top, "Metadatos", self.edit_metadata, QStyle.SP_FileDialogInfoView)
        add_action(toolbar_top, "Configuracion", self.edit_settings, QStyle.SP_FileDialogDetailedView)
        add_action(toolbar_top, "Preferencias", self.edit_preferences, QStyle.SP_ComputerIcon)
        add_action(toolbar_top, "Historial de cambios", self.show_audit_log, QStyle.SP_FileDialogListView)
        toolbar_top.addSeparator()
        add_action(toolbar_top, "Manual de Usuario", self.show_user_manual, QStyle.SP_DialogHelpButton)
        add_action(toolbar_top, "Acerca de", self.show_about_dialog, QStyle.SP_MessageBoxInformation)

        # Fila 2: flujo de trabajo del dossier (distribuir, revisar, generar).
        add_action(toolbar_bottom, "Distribuir documentos (auto)", self.auto_distribute_documents, QStyle.SP_FileDialogListView)
        add_action(toolbar_bottom, "Vista previa del dossier", self.preview_dossier_outline, QStyle.SP_FileDialogContentsView)
        add_action(toolbar_bottom, "Vista previa con miniaturas", self.preview_dossier_thumbnails, QStyle.SP_DirIcon)
        toolbar_bottom.addSeparator()
        add_action(toolbar_bottom, "Validar dossier", self.validate_dossier, QStyle.SP_DialogApplyButton)
        self.generate_action = add_action(toolbar_bottom, "Generar dossier", self.generate_dossier, QStyle.SP_MediaPlay)

    def _wrap_button_row(self, row: QHBoxLayout) -> QScrollArea:
        """Envuelve una fila de botones en un area con scroll horizontal.

        Sin esto, una fila con varios botones (ej. 5 botones de seccion)
        obliga a todo el panel central a pedir un ancho minimo grande (la
        suma del ancho de cada boton), lo que en una ventana no maximizada
        le dejaba muy poco espacio disponible al panel de secciones y al de
        miniaturas para poder ensancharse a gusto del usuario. Con la fila
        de botones dentro de un area con scroll, su ancho minimo deja de
        "contagiarse" hacia arriba: si no entran todos los botones, aparece
        una barra de desplazamiento horizontal en esa fila en vez de forzar
        que toda la ventana sea mas ancha."""
        container = QWidget()
        container.setLayout(row)
        scroll = QScrollArea()
        scroll.setWidget(container)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFixedHeight(container.sizeHint().height() + 6)
        return scroll

    def _build_central_widget(self) -> None:
        splitter = QSplitter(Qt.Horizontal)
        # Que ningun panel se pueda "colapsar" arrastrando el separador (a
        # veces quedaba practicamente en 0 de ancho y ya no se lo podia
        # volver a ensanchar arrastrando).
        splitter.setChildrenCollapsible(False)

        # -- Panel izquierdo: arbol de secciones ---------------------------
        self.tree = SectionTreeWidget()
        self.tree.section_selected.connect(self._on_section_selected)
        self.tree.files_dropped_on_section.connect(self._on_files_dropped_on_section)
        self.tree.customContextMenuRequested.connect(self._show_section_context_menu)
        self.tree.delete_requested.connect(self.remove_section)
        # Ancho minimo fijo: sin esto, el titulo de una seccion muy larga en
        # el panel central podia forzar que este panel se achicara solo
        # (ver nota en self.section_label mas abajo).
        self.tree.setMinimumWidth(220)
        splitter.addWidget(self.tree)

        # -- Panel central: documentos de la seccion seleccionada -----------
        center = QWidget()
        center_layout = QVBoxLayout(center)

        self.section_label = QLabel("Seleccione una seccion")
        self.section_label.setStyleSheet("font-weight: 600; font-size: 13pt; padding: 4px 2px;")
        # Titulos de seccion largos (ej. "2.4 EQUIPO BES, CABLE ELECTRICO,
        # PROTECTORES DE CABLE Y CONECTOR ELECTRICO DE SUPERFICIE.") sin
        # ajuste de linea forzaban a este QLabel a pedir un ancho enorme de
        # una sola linea, y el splitter le quitaba ese espacio al panel de
        # secciones (achicandolo solo, sin que se pudiera volver a
        # ensanchar). Con ajuste de linea, el titulo pasa a varias lineas en
        # vez de estirar el panel.
        self.section_label.setWordWrap(True)
        center_layout.addWidget(self.section_label)

        self.doc_list = DocumentListWidget()
        self.doc_list.order_changed.connect(self._on_documents_reordered)
        self.doc_list.itemDoubleClicked.connect(lambda _item: self.preview_selected_document())
        self.doc_list.files_dropped.connect(self._on_files_dropped_on_document_list)
        self.doc_list.customContextMenuRequested.connect(self._show_document_context_menu)
        self.doc_list.delete_requested.connect(self.remove_selected_documents)
        self.doc_list.itemSelectionChanged.connect(self._on_document_selection_changed)
        center_layout.addWidget(self.doc_list, stretch=1)

        buttons_row1 = QHBoxLayout()
        self.btn_add_docs = QPushButton("+ Agregar documento(s)")
        self.btn_add_docs.clicked.connect(self.add_documents)
        self.btn_add_folder = QPushButton("+ Agregar carpeta")
        self.btn_add_folder.clicked.connect(self.add_documents_from_folder)
        self.btn_add_subsection = QPushButton("+ Agregar subseccion")
        self.btn_add_subsection.clicked.connect(self.add_subsection)
        self.btn_no_aplica = QPushButton("NO APLICA")
        self.btn_no_aplica.setCheckable(True)
        self.btn_no_aplica.setToolTip(
            "Marcar esta seccion/subseccion como 'No aplica': se agrega una hoja generica que lo "
            "indica. Se puede desmarcar en cualquier momento para revertirlo."
        )
        self.btn_no_aplica.toggled.connect(self._on_no_aplica_toggled)
        self.btn_remove_section = QPushButton("Eliminar seccion")
        self.btn_remove_section.clicked.connect(self.remove_section)
        buttons_row1.addWidget(self.btn_add_docs)
        buttons_row1.addWidget(self.btn_add_folder)
        buttons_row1.addWidget(self.btn_add_subsection)
        buttons_row1.addWidget(self.btn_no_aplica)
        buttons_row1.addWidget(self.btn_remove_section)
        center_layout.addWidget(self._wrap_button_row(buttons_row1))

        buttons_row2 = QHBoxLayout()
        self.btn_move_up = QPushButton("Subir")
        self.btn_move_up.clicked.connect(lambda: self._move_selected(-1))
        self.btn_move_down = QPushButton("Bajar")
        self.btn_move_down.clicked.connect(lambda: self._move_selected(1))
        self.btn_remove = QPushButton("Eliminar")
        self.btn_remove.clicked.connect(self.remove_selected_documents)
        self.btn_preview = QPushButton("Vista previa")
        self.btn_preview.clicked.connect(self.preview_selected_document)
        self.btn_treatment = QPushButton("Tratamiento de firma...")
        self.btn_treatment.clicked.connect(self._show_treatment_menu)
        buttons_row2.addWidget(self.btn_move_up)
        buttons_row2.addWidget(self.btn_move_down)
        buttons_row2.addWidget(self.btn_remove)
        buttons_row2.addWidget(self.btn_preview)
        buttons_row2.addWidget(self.btn_treatment)
        center_layout.addWidget(self._wrap_button_row(buttons_row2))

        buttons_row3 = QHBoxLayout()
        self.btn_open_external = QPushButton("Abrir documento")
        self.btn_open_external.clicked.connect(self.open_selected_document_external)
        self.btn_open_folder = QPushButton("Abrir ubicacion")
        self.btn_open_folder.clicked.connect(self.open_selected_document_folder)
        buttons_row3.addWidget(self.btn_open_external)
        buttons_row3.addWidget(self.btn_open_folder)
        center_layout.addWidget(self._wrap_button_row(buttons_row3))

        splitter.addWidget(center)

        # -- Panel derecho: miniaturas de todo el dossier --------------------
        thumb_container = QWidget()
        thumb_layout = QVBoxLayout(thumb_container)

        thumb_header = QHBoxLayout()
        thumb_label = QLabel("Miniaturas del dossier")
        thumb_label.setStyleSheet("font-weight: 600; padding: 4px 2px;")
        thumb_header.addWidget(thumb_label, stretch=1)
        thumb_header.addWidget(QLabel("Tamano:"))
        self.thumbnail_zoom_slider = QSlider(Qt.Horizontal)
        self.thumbnail_zoom_slider.setRange(ThumbnailRailWidget.MIN_ZOOM, ThumbnailRailWidget.MAX_ZOOM)
        self.thumbnail_zoom_slider.setFixedWidth(90)
        self.thumbnail_zoom_slider.setToolTip("Agrandar o achicar las miniaturas")
        thumb_header.addWidget(self.thumbnail_zoom_slider)
        thumb_layout.addLayout(thumb_header)

        # Indicador de posicion estilo Acrobat/Foxit ("Hoja 45 de 230"),
        # siempre reflejando la miniatura actualmente seleccionada dentro
        # de todo el dossier.
        self.thumbnail_position_label = QLabel("")
        self.thumbnail_position_label.setAlignment(Qt.AlignCenter)
        self.thumbnail_position_label.setStyleSheet("color: palette(mid); font-size: 9pt; padding: 0 2px 4px 2px;")
        thumb_layout.addWidget(self.thumbnail_position_label)

        # Barra de progreso indeterminada: se muestra mientras el hilo de
        # fondo esta renderizando las miniaturas, para que quede claro que
        # el programa esta trabajando y no que se congelo.
        self.thumbnail_busy_bar = QProgressBar()
        self.thumbnail_busy_bar.setRange(0, 0)
        self.thumbnail_busy_bar.setTextVisible(False)
        self.thumbnail_busy_bar.setFixedHeight(4)
        self.thumbnail_busy_bar.setVisible(False)
        thumb_layout.addWidget(self.thumbnail_busy_bar)

        self.thumbnail_rail = ThumbnailRailWidget()
        initial_zoom = self.settings_service.settings.thumbnail_rail_zoom or ThumbnailRailWidget.DEFAULT_ZOOM
        self.thumbnail_zoom_slider.setValue(initial_zoom)
        self.thumbnail_rail.set_thumbnail_zoom(initial_zoom)
        self.thumbnail_zoom_slider.valueChanged.connect(self.thumbnail_rail.set_thumbnail_zoom)
        self.thumbnail_zoom_slider.sliderReleased.connect(self._save_thumbnail_zoom)
        self.thumbnail_rail.thumbnail_activated.connect(self._on_thumbnail_activated)
        self.thumbnail_rail.delete_requested.connect(self._on_thumbnail_delete_requested)
        self.thumbnail_rail.customContextMenuRequested.connect(self._show_thumbnail_context_menu)
        self.thumbnail_rail.currentItemChanged.connect(self._on_thumbnail_current_changed)
        thumb_layout.addWidget(self.thumbnail_rail, stretch=1)

        splitter.addWidget(thumb_container)
        splitter.setSizes([320, 780, 260])
        # Al agrandar o achicar la ventana, que el panel central (la lista
        # de documentos, que ya tiene su propia barra de desplazamiento) sea
        # el que absorbe ese cambio de espacio, y no el arbol de secciones
        # ni el panel de miniaturas -- asi estos dos mantienen un ancho
        # utilizable en vez de terminar aplastados en una ventana chica.
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)

        self.setCentralWidget(splitter)

    # ------------------------------------------------------------------
    # Gestion de proyectos
    # ------------------------------------------------------------------
    def new_project(self) -> None:
        name, ok = QInputDialog.getText(self, "Nuevo proyecto", "Nombre del proyecto:")
        if not ok or not name.strip():
            return

        choice_dialog = ChooseTemplateTypeDialog(self)
        if not choice_dialog.exec():
            return

        selected = choice_dialog.selected_type()
        if selected == ChooseTemplateTypeDialog.LDSS:
            self._new_project_with_ldss_template(name.strip())
        elif selected == ChooseTemplateTypeDialog.WO_CAPEX:
            self._new_project_with_wo_capex_template(name.strip())
        elif selected == ChooseTemplateTypeDialog.PCI:
            self._new_project_with_pci_template(name.strip())
        else:
            self._new_project_with_uploaded_template(name.strip())

    def _new_project_with_uploaded_template(self, name: str) -> None:
        """Flujo original: el PDF de plantilla (caratula + indice + paginas
        separadoras con bookmarks) ya viene armado y el usuario lo sube."""
        QMessageBox.information(
            self,
            "Elegir plantilla",
            "A continuacion, elegir plantilla: seleccione el PDF que se usara como plantilla "
            "del dossier (el que tiene la caratula, el indice y las paginas separadoras de cada "
            "seccion, con sus bookmarks).\n\n"
            "Los documentos individuales de cada seccion se agregan despues, ya con el "
            "proyecto creado.",
        )

        template_path, _ = QFileDialog.getOpenFileName(
            self, "Elegir plantilla del dossier (PDF)", "", "Archivos PDF (*.pdf)"
        )
        if not template_path:
            return

        project = self.project_service.new_project(name)
        try:
            self._load_template_into_project(project, template_path)
        except (pdf_engine.PDFOpenError, pdf_engine.PDFPasswordProtectedError) as exc:
            QMessageBox.critical(self, "Error al leer la plantilla", str(exc))
            return

        self.project = project
        self.current_section_id = None
        self._dirty = False
        self._refresh_ui()

    def _new_project_with_ldss_template(self, name: str) -> None:
        self._new_project_with_generated_template(
            name, "LDSS", "ldss", template_filler.generate_ldss_template_pdf
        )

    def _new_project_with_wo_capex_template(self, name: str) -> None:
        self._new_project_with_generated_template(
            name, "WO CAPEX", "wo_capex", template_filler.generate_wo_capex_template_pdf
        )

    def _new_project_with_pci_template(self, name: str) -> None:
        self._new_project_with_generated_template(
            name, "PCI", "pci", template_filler.generate_pci_template_pdf
        )

    def _new_project_with_generated_template(
        self, name: str, template_label: str, template_kind: str, generate_pdf_fn
    ) -> None:
        """La plantilla (caratula + indice + caratula de CD) se genera sola:
        se piden los datos del proyecto, se completan en la plantilla Word
        correspondiente (ver app.core.template_filler) y se convierte a PDF
        con Microsoft Word. Si algo falla, se avisa con un mensaje claro y
        no se crea el proyecto (el usuario puede reintentar o elegir
        "Subir mi propio PDF" en su lugar). Compartido entre LDSS y WO
        CAPEX, que solo difieren en la plantilla y el texto de los avisos.
        """
        metadata_dialog = MetadataDialog(
            ProjectMetadata(proyecto=name, contrato=self.settings_service.settings.default_contrato), self
        )
        metadata_dialog.setWindowTitle(f"Datos del proyecto (para completar la plantilla {template_label})")
        if not metadata_dialog.exec():
            return
        metadata = metadata_dialog.result_metadata()
        metadata.proyecto = metadata.proyecto or name

        # El contrato ingresado se recuerda como valor por defecto para la
        # proxima vez (pedido explicito: no volver a escribirlo cada vez).
        if metadata.contrato.strip():
            self.settings_service.settings.default_contrato = metadata.contrato.strip()
            self.settings_service.save()

        project = self.project_service.new_project(name)
        project.metadata = metadata
        project.generated_template_kind = template_kind

        self.statusBar().showMessage(
            f"Generando plantilla {template_label} (completando el Word y convirtiendo a PDF)..."
        )
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            template_pdf_path = generate_pdf_fn(metadata, project.id)
        except (template_filler.TemplateFillError, WordConversionError) as exc:
            QMessageBox.critical(
                self,
                f"No se pudo generar la plantilla {template_label}",
                f"{exc}\n\nPuede volver a intentarlo, o crear el proyecto de nuevo eligiendo "
                "'Subir mi propio PDF ya armado' en su lugar.",
            )
            return
        finally:
            # Pase lo que pase (exito, error esperado, o algo inesperado que
            # se escape sin capturar aqui), el cursor de espera y el aviso
            # en la barra de estado nunca deben quedar pegados.
            QApplication.restoreOverrideCursor()
            self.statusBar().clearMessage()

        try:
            self._load_template_into_project(project, template_pdf_path)
        except (pdf_engine.PDFOpenError, pdf_engine.PDFPasswordProtectedError) as exc:
            QMessageBox.critical(self, "Error al leer la plantilla generada", str(exc))
            return

        self.project = project
        self.current_section_id = None
        self._dirty = False
        self._refresh_ui()
        self.statusBar().showMessage(f"Plantilla {template_label} generada: {template_pdf_path}", 8000)

    def _load_template_into_project(self, project, template_path: str) -> None:
        toc = pdf_engine.extract_toc(template_path)
        project.template_path = template_path
        project.template_page_count = pdf_engine.get_page_count(template_path)

        if toc:
            project.sections = build_section_tree_from_toc(toc)
        else:
            # Sin bookmarks: se crea una unica seccion cubriendo todo el documento
            # para que el usuario pueda reorganizar manualmente.
            project.sections = [
                SectionNode(title="Documentos", numbering="1", level=1, template_page_index=0)
            ]
        logger.info("Plantilla cargada: %s (%d secciones detectadas)", template_path, len(project.sections))

    def open_project(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Abrir proyecto", "", "Proyecto Dossier Builder (*.dossierproj)"
        )
        if not path:
            return
        self._open_project_path(path)

    def _open_project_path(self, path: str) -> None:
        try:
            self.project = self.project_service.open(path)
        except ProjectError as exc:
            QMessageBox.critical(self, "Error al abrir proyecto", str(exc))
            return
        self.settings_service.add_recent_project(path)
        self.current_section_id = None
        self._dirty = False
        self._refresh_ui()

    def _populate_recent_projects_menu(self) -> None:
        """Reconstruye el menu "Proyectos recientes" cada vez que se va a
        mostrar, para que siempre refleje la lista actual y marque cual es
        el proyecto abierto ahora mismo (si esta entre los recientes)."""
        menu = self.recent_projects_menu
        menu.clear()
        recents = self.settings_service.settings.recent_projects
        if not recents:
            action = menu.addAction("(No hay proyectos recientes)")
            action.setEnabled(False)
            return

        current_path = None
        if self.project and self.project.project_file_path:
            current_path = str(Path(self.project.project_file_path).resolve())

        for entry in recents:
            path = entry.get("path", "")
            exists = Path(path).exists()
            label = Path(path).stem
            timestamp_label = self._format_recent_timestamp(entry.get("opened_at"))
            if timestamp_label:
                label += f"  ({timestamp_label})"
            if current_path and exists and str(Path(path).resolve()) == current_path:
                label += "  <- proyecto actual"
            if not exists:
                label += "  (no encontrado)"
            action = menu.addAction(label)
            action.setEnabled(exists)
            action.setToolTip(path)
            action.triggered.connect(lambda checked=False, p=path: self._open_recent_project(p))

        menu.addSeparator()
        clear_action = menu.addAction("Limpiar historial")
        clear_action.triggered.connect(self._clear_recent_projects)

    def _format_recent_timestamp(self, iso_value: Optional[str]) -> str:
        """Convierte la fecha/hora guardada (ISO, UTC) a hora local legible
        (dd/mm/aaaa HH:MM) para mostrarla en "Proyectos recientes". Devuelve
        texto vacio si no hay fecha (proyectos ya en el historial antes de
        que existiera este dato) en vez de fallar."""
        if not iso_value:
            return ""
        try:
            parsed = datetime.fromisoformat(iso_value)
        except ValueError:
            return ""
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%d/%m/%Y %H:%M")

    def _open_recent_project(self, path: str) -> None:
        if not Path(path).exists():
            QMessageBox.warning(
                self, "Proyectos recientes", f"No se encontro el archivo:\n{path}"
            )
            return
        self._open_project_path(path)

    def _clear_recent_projects(self) -> None:
        self.settings_service.settings.recent_projects = []
        self.settings_service.save()

    def save_project(self) -> None:
        if not self._require_project():
            return
        if self.project.project_file_path:
            self._save_to(self.project.project_file_path)
        else:
            self.save_project_as()

    def save_project_as(self) -> None:
        if not self._require_project():
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "Guardar proyecto como", f"{self.project.name}.dossierproj", "Proyecto (*.dossierproj)"
        )
        if not path:
            return
        self._save_to(path)

    def _save_to(self, path: str) -> None:
        try:
            saved_path = self.project_service.save(self.project, path)
        except ProjectError as exc:
            QMessageBox.critical(self, "Error al guardar", str(exc))
            return
        self.settings_service.add_recent_project(str(saved_path))
        self.statusBar().showMessage(f"Proyecto guardado en {saved_path}", 5000)
        self._dirty = False
        self.project_service.discard_autosave(self.project)
        self._log_action("Guardar proyecto", str(saved_path))
        self._refresh_ui()

    def edit_metadata(self) -> None:
        if not self._require_project():
            return
        dialog = MetadataDialog(self.project.metadata, self)
        if not dialog.exec():
            return
        self.project.metadata = dialog.result_metadata()

        # El campo "Proyecto" del formulario de Metadatos es, en la practica,
        # el nombre del proyecto (titulo de la ventana, nombre de la carpeta
        # de salida del dossier, nombre sugerido al hacer "Guardar como"):
        # si se cambia aqui, debe reflejarse tambien en Project.name, no
        # solo quedar en metadata.proyecto (antes no se actualizaba, pedido
        # explicito del usuario).
        new_name = self.project.metadata.proyecto.strip()
        if new_name and new_name != self.project.name:
            self.project.name = new_name

        self._touch_project("Editar metadatos")
        self._regenerate_template_caratula_if_applicable()
        self._refresh_ui()

    def _regenerate_template_caratula_if_applicable(self) -> None:
        """Si la plantilla del proyecto se genero sola desde un Word (LDSS,
        WO CAPEX o PCI), la vuelve a generar con los metadatos actuales, para
        que la caratula (portada + indice + caratula de CD) no quede
        desactualizada despues de editar los metadatos (pedido explicito del
        usuario). No hace nada si el proyecto se creo subiendo su propio PDF
        ya armado (``generated_template_kind`` es None).

        Reutiliza el mismo archivo de salida que la generacion original (la
        ruta depende solo del id del proyecto y el tipo de plantilla, ver
        ``template_filler._generate_template_pdf``), asi que no hace falta
        reconstruir el arbol de secciones ni tocar los documentos ya
        agregados: la cantidad y el orden de paginas de la plantilla no
        cambian, solo el texto de sus campos.
        """
        kind = self.project.generated_template_kind or self._infer_generated_template_kind()
        entry = _GENERATED_TEMPLATE_KINDS.get(kind) if kind else None
        if entry is None:
            return
        # Proyectos creados ANTES de que existiera generated_template_kind
        # (ver changelog) no lo tienen guardado en su .dossierproj: una vez
        # inferido a partir del nombre de archivo de la plantilla, se graba
        # para no tener que volver a inferirlo la proxima vez.
        self.project.generated_template_kind = kind
        template_label, generate_pdf_fn = entry

        self.statusBar().showMessage(
            f"Actualizando la caratula {template_label} con los metadatos nuevos..."
        )
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            template_pdf_path = generate_pdf_fn(self.project.metadata, self.project.id)
        except (template_filler.TemplateFillError, WordConversionError) as exc:
            QMessageBox.warning(
                self,
                f"No se pudo actualizar la caratula {template_label}",
                "Los metadatos se guardaron, pero no se pudo regenerar la caratula del "
                f"dossier con los datos nuevos:\n\n{exc}\n\nLa caratula conserva los "
                "valores anteriores; puede volver a intentarlo editando los metadatos "
                "de nuevo.",
            )
            return
        finally:
            QApplication.restoreOverrideCursor()
            self.statusBar().clearMessage()

        self.project.template_path = template_pdf_path
        self.project.template_page_count = pdf_engine.get_page_count(template_pdf_path)
        self._touch_project("Regenerar caratula de plantilla", template_pdf_path)
        self._refresh_ui()
        self.statusBar().showMessage(f"Caratula {template_label} actualizada con los nuevos datos.", 6000)

    def _infer_generated_template_kind(self) -> Optional[str]:
        """Proyectos LDSS/WO CAPEX/PCI creados ANTES de que existiera el
        campo ``generated_template_kind`` no lo tienen guardado en su
        .dossierproj (quedo en ``None`` al cargarlo). Se infiere aqui, por
        esta unica vez, a partir del nombre de archivo de la plantilla
        generada (``{project_id}_{ldss|wo_capex|pci}.pdf``, ver
        ``template_filler._generate_template_pdf``): si coincide, el
        llamador lo guarda en el proyecto para no tener que volver a
        inferirlo. Devuelve ``None`` para un proyecto con PDF propio
        subido (su nombre de archivo no sigue ese patron)."""
        stem = Path(self.project.template_path).stem
        prefix = f"{self.project.id}_"
        if not stem.startswith(prefix):
            return None
        kind = stem[len(prefix) :]
        return kind if kind in _GENERATED_TEMPLATE_KINDS else None

    def edit_settings(self) -> None:
        if not self._require_project():
            return
        dialog = SettingsDialog(self.project.settings, self)
        if dialog.exec():
            self.project.settings = dialog.apply_to(self.project.settings)
            self._touch_project("Editar configuracion")

    def edit_preferences(self) -> None:
        """Preferencias globales (tema, DPI/nombre/salida por defecto), no
        atadas a un proyecto en particular."""
        dialog = PreferencesDialog(self.settings_service.settings, self)
        if dialog.exec():
            dialog.apply_to(self.settings_service.settings)
            self.settings_service.save()
            app = QApplication.instance()
            if app is not None:
                apply_theme(app, self.settings_service.settings.theme)

    def show_about_dialog(self) -> None:
        AboutDialog(self).exec()

    def show_user_manual(self) -> None:
        UserManualDialog(self).exec()

    def show_audit_log(self) -> None:
        if not self._require_project():
            return
        AuditLogDialog(self.project.audit_log, self).exec()

    # ------------------------------------------------------------------
    # Secciones
    # ------------------------------------------------------------------
    def _on_section_selected(self, section_id: str) -> None:
        self.current_section_id = section_id
        self._refresh_document_list()
        if not self._syncing_selection:
            self.thumbnail_rail.scroll_to_section(section_id)

    def add_subsection(self) -> None:
        if not self._require_project():
            return
        parent = self._current_section()
        if parent is None:
            QMessageBox.information(self, "Subseccion", "Seleccione primero una seccion padre.")
            return

        dialog = NewSectionDialog(self)
        if not dialog.exec():
            return
        name = dialog.section_name()
        if not name:
            return

        child = SectionNode(
            title=name,
            level=parent.level + 1,
            order=len(parent.children),
            template_page_index=None,
            is_dynamic=True,
            parent_id=parent.id,
        )
        parent.children.append(child)
        renumber_sections(self.project.sections)
        parent_label = f"{parent.numbering} {parent.title}".strip()
        self._touch_project("Agregar subseccion", f"'{name}' bajo '{parent_label}'")
        self._refresh_ui()
        self.tree.select_section(child.id)

    def _resolve_no_aplica_template_path(self) -> Optional[str]:
        """Devuelve la ruta del PDF a usar para las hojas 'NO APLICA'. Si no
        hay una predeterminada (o el archivo ya no existe), pide elegir uno
        y ofrece recordarlo para la proxima vez."""
        configured = self.settings_service.settings.default_no_aplica_template_path
        if configured and Path(configured).exists():
            return configured

        chosen, _ = QFileDialog.getOpenFileName(
            self, "Elegir PDF para las paginas 'NO APLICA'", "", "Archivos PDF (*.pdf)"
        )
        if not chosen:
            return None

        remember = QMessageBox.question(
            self,
            "Pagina 'NO APLICA'",
            "¿Usar este archivo como pagina 'NO APLICA' predeterminada para futuras secciones "
            "(en este proyecto y en los nuevos)?",
        )
        if remember == QMessageBox.Yes:
            self.settings_service.settings.default_no_aplica_template_path = chosen
            self.settings_service.save()
        return chosen

    def _on_no_aplica_toggled(self, checked: bool) -> None:
        section = self._current_section()
        if section is None:
            self.btn_no_aplica.blockSignals(True)
            self.btn_no_aplica.setChecked(False)
            self.btn_no_aplica.blockSignals(False)
            if checked:
                QMessageBox.information(self, "NO APLICA", "Seleccione primero una seccion.")
            return
        if checked:
            self._mark_section_no_aplica(section)
        else:
            self._unmark_section_no_aplica(section)

    def _mark_section_no_aplica(self, section: SectionNode) -> None:
        if any(d.is_no_aplica_placeholder for d in section.documents):
            return  # ya estaba marcada
        template_path = self._resolve_no_aplica_template_path()
        if not template_path:
            self._refresh_document_list()  # revierte el boton (el usuario cancelo la eleccion del PDF)
            return

        doc = DocumentItem(
            source_path=template_path,
            display_name="NO APLICA.pdf",
            signature_treatment=SignatureTreatment.KEEP_ORIGINAL,
            is_no_aplica_placeholder=True,
            order=len(section.documents),
        )
        self._inspect_document(doc)
        section.documents.append(doc)
        section_label = f"{section.numbering} {section.title}".strip()
        self._touch_project("Marcar 'No aplica'", f"Seccion '{section_label}'")
        self._refresh_ui()
        self.tree.select_section(section.id)

    def _unmark_section_no_aplica(self, section: SectionNode) -> None:
        if not any(d.is_no_aplica_placeholder for d in section.documents):
            return
        section.documents = [d for d in section.documents if not d.is_no_aplica_placeholder]
        for index, doc in enumerate(section.documents):
            doc.order = index
        section_label = f"{section.numbering} {section.title}".strip()
        self._touch_project("Quitar marca 'No aplica'", f"Seccion '{section_label}'")
        self._refresh_ui()
        self.tree.select_section(section.id)

    def remove_section(self) -> None:
        if not self._require_project():
            return
        section = self._current_section()
        if section is None:
            QMessageBox.information(self, "Eliminar seccion", "Seleccione primero una seccion.")
            return

        label = f"{section.numbering} {section.title}".strip()
        doc_count = section.total_documents()
        child_count = len(section.children)

        if section.is_dynamic:
            message = f"Eliminar la subseccion '{label}'?"
            if doc_count or child_count:
                message += (
                    f"\n\nSe eliminaran tambien sus {doc_count} documento(s) "
                    f"y {child_count} subseccion(es)."
                )
        else:
            message = (
                f"'{label}' proviene de un bookmark de la plantilla.\n\n"
                "Al eliminarla se quita su marcador y se eliminan del proyecto sus "
                f"{doc_count} documento(s) y {child_count} subseccion(es), pero la pagina "
                "separadora fisica de la plantilla seguira apareciendo en el dossier final "
                "(esta aplicacion nunca modifica el PDF de la plantilla en si).\n\n"
                "Continuar?"
            )

        confirm = QMessageBox.question(self, "Eliminar seccion", message)
        if confirm != QMessageBox.Yes:
            return

        container = self._find_section_container(section.id)
        if container is None:
            return
        container.remove(section)

        renumber_sections(self.project.sections)
        self._touch_project(
            "Eliminar seccion", f"'{label}' ({doc_count} documento(s), {child_count} subseccion(es))"
        )
        self.current_section_id = None
        self._refresh_ui()

    def _find_section_container(self, section_id: str) -> Optional[list[SectionNode]]:
        """Devuelve la lista (raices del proyecto, o children de algun nodo)
        que contiene directamente al nodo con ``section_id``."""

        def search(nodes: list[SectionNode]) -> Optional[list[SectionNode]]:
            for node in nodes:
                if node.id == section_id:
                    return nodes
                found = search(node.children)
                if found is not None:
                    return found
            return None

        return search(self.project.sections)

    def _current_section(self) -> Optional[SectionNode]:
        if not self.project or not self.current_section_id:
            return None
        return self.project.find_section(self.current_section_id)

    # ------------------------------------------------------------------
    # Documentos
    # ------------------------------------------------------------------
    def _add_paths_to_section(self, paths: list[str], section: SectionNode) -> int:
        """Crea un DocumentItem por cada ruta, lo inspecciona (paginas,
        firma) y lo agrega al final de ``section``. Devuelve cuantos se
        agregaron. No toca el proyecto ni refresca la UI: eso queda a
        cargo del llamador, para poder agrupar varias inserciones.

        Inspeccionar cada PDF (abrirlo, contar paginas, detectar firmas)
        puede tardar un momento con archivos grandes o muchos a la vez; para
        que no parezca que el programa se congelo, se muestra un cursor de
        espera y un mensaje de progreso en la barra de estado (con varios
        documentos), procesando eventos de la interfaz entre uno y otro.
        """
        total = len(paths)
        show_progress = total > 2
        if show_progress:
            QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            for index, path in enumerate(paths, start=1):
                if show_progress:
                    self.statusBar().showMessage(f"Agregando documentos... ({index}/{total})")
                    QApplication.processEvents()
                doc = DocumentItem(source_path=path, order=len(section.documents))
                self._inspect_document(doc)
                section.documents.append(doc)
        finally:
            if show_progress:
                QApplication.restoreOverrideCursor()
        return len(paths)

    def add_documents(self) -> None:
        section = self._current_section()
        if section is None:
            QMessageBox.information(self, "Agregar documento", "Seleccione primero una seccion.")
            return

        paths, _ = QFileDialog.getOpenFileNames(self, "Agregar documentos PDF", "", "Archivos PDF (*.pdf)")
        if not paths:
            return

        self._add_paths_to_section(paths, section)
        section_label = f"{section.numbering} {section.title}".strip()
        self._touch_project("Agregar documentos", f"{len(paths)} documento(s) en '{section_label}'")
        self._refresh_ui()
        self.tree.select_section(section.id)

    def add_documents_from_folder(self) -> None:
        section = self._current_section()
        if section is None:
            QMessageBox.information(self, "Agregar carpeta", "Seleccione primero una seccion.")
            return

        folder = QFileDialog.getExistingDirectory(self, "Seleccionar carpeta con documentos PDF", "")
        if not folder:
            return

        pdf_paths = sorted(str(p) for p in Path(folder).rglob("*.pdf"))
        if not pdf_paths:
            QMessageBox.information(
                self, "Agregar carpeta", "No se encontraron archivos PDF en la carpeta seleccionada."
            )
            return

        self._add_paths_to_section(pdf_paths, section)
        section_label = f"{section.numbering} {section.title}".strip()
        self._touch_project(
            "Agregar documentos (carpeta)", f"{len(pdf_paths)} documento(s) desde '{folder}' en '{section_label}'"
        )
        self._refresh_ui()
        self.tree.select_section(section.id)
        self.statusBar().showMessage(f"{len(pdf_paths)} documento(s) agregado(s) desde la carpeta.", 5000)

    def _on_files_dropped_on_document_list(self, paths: list[str]) -> None:
        """Archivos PDF arrastrados desde fuera de la app (p. ej. el
        Explorador de Windows) y soltados sobre la lista de documentos."""
        if not self._require_project():
            return
        section = self._current_section()
        if section is None:
            QMessageBox.information(
                self, "Agregar documentos", "Seleccione primero una seccion antes de arrastrar archivos."
            )
            return
        count = self._add_paths_to_section(paths, section)
        section_label = f"{section.numbering} {section.title}".strip()
        self._touch_project("Agregar documentos (arrastrar y soltar)", f"{count} documento(s) en '{section_label}'")
        self._refresh_ui()
        self.tree.select_section(section.id)
        self.statusBar().showMessage(f"{count} documento(s) agregado(s) por arrastrar y soltar.", 5000)

    def _on_files_dropped_on_section(self, section_id: str, paths: list[str]) -> None:
        """Archivos PDF arrastrados y soltados directamente sobre una
        seccion del arbol (sin necesidad de seleccionarla primero)."""
        if not self._require_project():
            return
        section = self.project.find_section(section_id)
        if section is None:
            return
        count = self._add_paths_to_section(paths, section)
        section_label = f"{section.numbering} {section.title}".strip()
        self._touch_project("Agregar documentos (arrastrar y soltar)", f"{count} documento(s) en '{section_label}'")
        self._refresh_ui()
        self.tree.select_section(section.id)
        self.statusBar().showMessage(f"{count} documento(s) agregado(s) por arrastrar y soltar.", 5000)

    def auto_distribute_documents(self) -> None:
        if not self._require_project():
            return
        if not self.project.sections:
            QMessageBox.information(self, "Distribuir documentos", "Cargue primero una plantilla con secciones.")
            return

        paths, _ = QFileDialog.getOpenFileNames(
            self, "Seleccionar documentos a distribuir", "", "Archivos PDF (*.pdf)"
        )
        if not paths:
            return

        dialog = AutoDistributeDialog(paths, self.project.sections, self)
        if not dialog.exec():
            return

        assignments = dialog.result_assignments()
        touched_section_id = None
        added_count = 0
        for path, section_id in assignments.items():
            if not section_id:
                continue
            section = self.project.find_section(section_id)
            if section is None:
                continue
            doc = DocumentItem(source_path=path, order=len(section.documents))
            self._inspect_document(doc)
            section.documents.append(doc)
            touched_section_id = section_id
            added_count += 1

        if added_count == 0:
            return

        self._touch_project("Distribuir documentos (auto)", f"{added_count} documento(s) distribuidos")
        self._refresh_ui()
        if touched_section_id:
            self.tree.select_section(touched_section_id)
        self.statusBar().showMessage(f"{added_count} documento(s) distribuido(s) automaticamente.", 5000)

    def _compute_preview_rows(self):
        """Devuelve la lista de PreviewRow del dossier actual, o None si no
        se pudo calcular (y ya se mostro el mensaje de error correspondiente)."""
        if not self.project.template_path:
            QMessageBox.information(self, "Vista previa del dossier", "Cargue primero una plantilla.")
            return None
        try:
            builder = DossierBuilder(self.project)
            return builder.build_preview_outline()
        except pdf_engine.PDFOpenError as exc:
            QMessageBox.critical(self, "Vista previa del dossier", str(exc))
            return None

    def preview_dossier_outline(self) -> None:
        if not self._require_project():
            return
        rows = self._compute_preview_rows()
        if rows is None:
            return
        DossierOutlinePreviewDialog(rows, self).exec()

    def preview_dossier_thumbnails(self) -> None:
        if not self._require_project():
            return
        rows = self._compute_preview_rows()
        if rows is None:
            return
        DossierThumbnailPreviewDialog(rows, self).exec()

    def _inspect_document(self, doc: DocumentItem) -> None:
        """Completa metadatos basicos y deteccion de firma al agregar un documento."""
        path = Path(doc.source_path)
        try:
            doc.file_size_bytes = path.stat().st_size
        except OSError as exc:
            doc.status = DocumentStatus.MISSING
            doc.error_message = str(exc)
            return

        try:
            doc.page_count = pdf_engine.get_page_count(str(path))
        except pdf_engine.PDFPasswordProtectedError:
            doc.status = DocumentStatus.PASSWORD_PROTECTED
            doc.error_message = "El PDF esta protegido con contrasena."
            return
        except pdf_engine.PDFOpenError as exc:
            doc.status = DocumentStatus.CORRUPT
            doc.error_message = str(exc)
            return

        try:
            signature_info = detect_signatures(str(path))
            doc.has_signature = signature_info.has_signature
            doc.signature_details = signature_info.details
        except Exception as exc:  # noqa: BLE001 - la deteccion nunca debe bloquear el agregado
            logger.warning("No se pudo analizar firmas de '%s': %s", path, exc)
            doc.has_signature = None

        doc.status = DocumentStatus.OK

    def _refresh_document_list(self) -> None:
        section = self._current_section()
        if section is None:
            self.section_label.setText("Seleccione una seccion")
            self.doc_list.clear()
            self.btn_no_aplica.blockSignals(True)
            self.btn_no_aplica.setChecked(False)
            self.btn_no_aplica.blockSignals(False)
            return
        label = f"{section.numbering} {section.title}".strip()
        self.section_label.setText(f"{label}  ({len(section.documents)} documento(s))")
        self.doc_list.load_documents(section.documents)
        self.btn_no_aplica.blockSignals(True)
        self.btn_no_aplica.setChecked(any(d.is_no_aplica_placeholder for d in section.documents))
        self.btn_no_aplica.blockSignals(False)

    def _on_documents_reordered(self) -> None:
        section = self._current_section()
        if section is None:
            return
        by_id = {doc.id: doc for doc in section.documents}
        new_order = [by_id[doc_id] for doc_id in self.doc_list.ordered_document_ids() if doc_id in by_id]
        for index, doc in enumerate(new_order):
            doc.order = index
        section.documents = new_order
        section_label = f"{section.numbering} {section.title}".strip()
        self._touch_project("Reordenar documentos", f"Nuevo orden en '{section_label}'")
        self._refresh_thumbnail_rail()

    # ------------------------------------------------------------------
    # Panel de miniaturas (a la derecha): sincronizacion con seccion/documento
    # ------------------------------------------------------------------
    def _save_thumbnail_zoom(self) -> None:
        self.settings_service.settings.thumbnail_rail_zoom = self.thumbnail_zoom_slider.value()
        self.settings_service.save()

    def _find_document_and_section(self, document_id: str) -> tuple[Optional[SectionNode], Optional[DocumentItem]]:
        if not self.project:
            return None, None
        for section in self.project.iter_all_sections():
            for doc in section.documents:
                if doc.id == document_id:
                    return section, doc
        return None, None

    def _refresh_thumbnail_rail(self) -> None:
        """Reconstruye el panel de miniaturas con una imagen por cada HOJA
        del dossier completo, EN SU ORDEN REAL DE ENSAMBLADO: tanto las
        paginas de la plantilla (caratula, indice, separadores) como cada
        hoja de cada documento (un documento de varias paginas aparece como
        varias miniaturas consecutivas). Asi el total que se muestra aqui
        coincide con el del dossier final, y se puede ver el archivo
        completo, no solo los documentos agregados.

        El renderizado (abrir cada PDF y rasterizar cada pagina) se hace en
        un hilo aparte (``ThumbnailRailWorker``) para no congelar la
        interfaz: aqui solo se arma la lista de "que hay que renderizar"
        (rapido, sin abrir archivos de documentos) y se lanza el hilo.
        """
        specs = self._build_rail_specs()
        if not specs:
            self._cancel_thumbnail_worker()
            self.thumbnail_rail.clear()
            self._update_thumbnail_position_label()
            self._set_thumbnail_rail_busy(False)
            return

        self._cancel_thumbnail_worker()
        self._set_thumbnail_rail_busy(True)
        worker = ThumbnailRailWorker(specs, ThumbnailRailWidget.RENDER_WIDTH)
        worker.finished_ok.connect(self._on_thumbnail_worker_finished)
        worker.failed.connect(self._on_thumbnail_worker_failed)
        self._thumbnail_worker = worker
        worker.start()

    def _cancel_thumbnail_worker(self) -> None:
        """Desconecta el resultado del hilo de miniaturas anterior (si
        seguia corriendo) para que, cuando termine, no pise con datos
        viejos lo que se muestra ahora.

        CRITICO (causa real, confirmada, de cierres sin ningun aviso): antes,
        esta funcion simplemente hacia ``self._thumbnail_worker = None``. Si
        el hilo anterior TODAVIA estaba renderizando (muy posible: por eso
        existe este hilo de fondo, renderizar puede demorar), esa era la
        UNICA referencia de Python a ese ``QThread`` -- al perderla, el
        recolector de basura lo destruye de inmediato. Destruir un QThread de
        PySide6/Qt mientras su ``run()`` todavia esta corriendo aborta TODO
        el proceso al instante, a nivel C++, sin ninguna excepcion de Python
        que un ``try/except`` o el manejador global de errores puedan
        interceptar ni registrar: exactamente "se cierra sin ninguna
        notificacion". Pasa justo al cambiar rapido de seccion/documento
        mientras las miniaturas anteriores todavia se estaban generando.

        Ahora, si el hilo anterior sigue corriendo, se lo mantiene vivo en
        ``self._discarded_workers`` hasta que termine solo (señal
        ``finished``, la real de QThread, no la propia ``finished_ok``) y
        recien ahi se libera. El resultado de un hilo descartado de todas
        formas no importa: sus señales ya quedaron desconectadas abajo.
        """
        if self._thumbnail_worker is None:
            return
        worker = self._thumbnail_worker
        self._thumbnail_worker = None
        try:
            worker.finished_ok.disconnect(self._on_thumbnail_worker_finished)
        except (TypeError, RuntimeError):
            pass
        try:
            worker.failed.disconnect(self._on_thumbnail_worker_failed)
        except (TypeError, RuntimeError):
            pass
        self._keep_worker_alive_until_finished(worker)

    def _keep_worker_alive_until_finished(self, worker: QThread) -> None:
        """Generico para cualquier QThread (no solo miniaturas): ver el
        comentario en _cancel_thumbnail_worker para el motivo exacto por el
        que esto es necesario antes de soltar la ultima referencia a un
        hilo que todavia podria estar corriendo."""
        if not worker.isRunning():
            return
        self._discarded_workers.append(worker)
        worker.finished.connect(lambda w=worker: self._forget_discarded_worker(w))

    def _forget_discarded_worker(self, worker: QThread) -> None:
        try:
            self._discarded_workers.remove(worker)
        except ValueError:
            pass

    def _on_thumbnail_worker_failed(self, message: str) -> None:
        """El hilo de miniaturas no pudo terminar por un error inesperado
        (no un PDF puntual danado, eso ya se maneja sin llegar aqui). Se
        avisa en la barra de estado en vez de dejar el panel congelado sin
        explicacion, y queda registrado en el log para poder diagnosticarlo."""
        self._set_thumbnail_rail_busy(False)
        self.statusBar().showMessage(f"Aviso: {message}", 8000)

    def _build_rail_specs(self) -> list[tuple]:
        """Arma, en el hilo principal, la lista de especificaciones (rutas,
        ids, textos) que el hilo de fondo va a renderizar. No abre ningun
        PDF de documento (solo lee datos ya en memoria del proyecto), asi
        que es practicamente instantaneo incluso con muchos documentos."""
        if not self.project or not self.project.template_path:
            return []
        try:
            builder = DossierBuilder(self.project)
            blocks = builder.build_blocks()
        except pdf_engine.PDFOpenError:
            return []

        section_labels = {
            section.id: f"{section.numbering} {section.title}".strip()
            for section in self.project.iter_all_sections()
        }

        specs: list[tuple] = []
        for block in blocks:
            kind = block[0]
            if kind == "template":
                _, page_index = block
                specs.append(("template", self.project.template_path, page_index))
            elif kind == "doc":
                _, section_id, doc = block
                specs.append(
                    (
                        "doc",
                        doc.id,
                        section_id,
                        section_labels.get(section_id, ""),
                        doc.name,
                        doc.source_path,
                        frozenset(doc.excluded_pages),
                    )
                )
            # los bloques "bookmark" (secciones dinamicas) no ocupan hoja fisica.
        return specs

    def _on_thumbnail_worker_finished(self, rendered: list[tuple]) -> None:
        entries = [
            RailEntry(
                document_id=document_id,
                section_id=section_id,
                page_index=page_index,
                caption=caption,
                pixmap=(QPixmap.fromImage(image) if image is not None else None),
                excluded=excluded,
            )
            for document_id, section_id, page_index, caption, image, excluded in rendered
        ]
        self.thumbnail_rail.load_entries(entries)
        self._update_thumbnail_position_label()
        # Esta señal (finished_ok) se emite DESDE DENTRO de run(), antes de
        # que el metodo termine de retornar del todo: por seguridad, se
        # libera la referencia con el mismo camino seguro que usa
        # _cancel_thumbnail_worker en vez de un simple "= None" (ver ahi el
        # motivo exacto -- nunca se debe destruir un QThread mientras Qt
        # todavia pueda considerarlo en ejecucion).
        worker = self._thumbnail_worker
        self._thumbnail_worker = None
        if worker is not None:
            self._keep_worker_alive_until_finished(worker)
        self._set_thumbnail_rail_busy(False)

    def _set_thumbnail_rail_busy(self, busy: bool) -> None:
        self.thumbnail_busy_bar.setVisible(busy)

    def _on_thumbnail_current_changed(self, _current, _previous) -> None:
        self._update_thumbnail_position_label()

    def _update_thumbnail_position_label(self) -> None:
        """Indicador estilo Acrobat/Foxit: 'Hoja N de M' sobre el total de
        hojas del dossier completo, segun la miniatura actualmente
        seleccionada."""
        total = self.thumbnail_rail.count()
        if total == 0:
            self.thumbnail_position_label.setText("")
            return
        current_row = self.thumbnail_rail.currentRow()
        if current_row < 0:
            self.thumbnail_position_label.setText(f"{total} hoja(s) en total")
        else:
            self.thumbnail_position_label.setText(f"Hoja {current_row + 1} de {total}")

    def _on_thumbnail_activated(self, section_id: str, document_id: str, page_index: int) -> None:
        """Una miniatura fue seleccionada: llevar el arbol de secciones y la
        lista de documentos a esa misma seccion/documento (seleccion en
        cascada)."""
        if self._syncing_selection or self.project is None:
            return
        self._syncing_selection = True
        try:
            if section_id != self.current_section_id:
                self.tree.select_section(section_id)
            self.doc_list.select_document(document_id)
        finally:
            self._syncing_selection = False

    def _on_document_selection_changed(self) -> None:
        """Un documento fue seleccionado en la lista central: reflejar esa
        misma seleccion en el panel de miniaturas (en su primera hoja)."""
        if self._syncing_selection:
            return
        ids = self.doc_list.selected_document_ids()
        if len(ids) == 1 and self.current_section_id:
            self._syncing_selection = True
            try:
                self.thumbnail_rail.select_document(self.current_section_id, ids[0])
            finally:
                self._syncing_selection = False

    def _on_thumbnail_delete_requested(self) -> None:
        """Tecla Supr/Backspace sobre una miniatura: excluye esa hoja (o, si
        es la unica que queda, ofrece eliminar el documento completo)."""
        item = self.thumbnail_rail.currentItem()
        if item is None:
            return
        document_id = item.data(Qt.UserRole)
        page_index = item.data(Qt.UserRole + 2)
        if not document_id or page_index is None:
            return
        self._toggle_page_excluded(document_id, page_index, exclude=True)

    def _rail_page_count_for_document(self, document_id: str) -> int:
        """Cuenta cuantas hojas tiene ``document_id`` segun lo que el panel
        de miniaturas ya cargo (que abrio el PDF real), en vez de confiar en
        ``doc.page_count`` -- que puede no estar actualizado si el documento
        se agrego de una forma que no lo inspecciono (por ejemplo, al
        copiarlo a otra seccion) -- para no confundir "documento de 1 sola
        pagina" con "documento que todavia no registro su numero de
        paginas"."""
        count = sum(
            1
            for i in range(self.thumbnail_rail.count())
            if self.thumbnail_rail.item(i).data(Qt.UserRole) == document_id
        )
        return count or 1

    def _toggle_page_excluded(self, document_id: str, page_index: int, exclude: bool) -> None:
        section, doc = self._find_document_and_section(document_id)
        if doc is None:
            return
        excluded = set(doc.excluded_pages)

        if not exclude:
            excluded.discard(page_index)
            doc.excluded_pages = sorted(excluded)
            section_label = f"{section.numbering} {section.title}".strip() if section else ""
            self._touch_project(
                "Restaurar hoja", f"Hoja {page_index + 1} restaurada de '{doc.name}' en '{section_label}'"
            )
            self._refresh_thumbnail_rail()
            self._refresh_document_list()
            return

        if page_index in excluded:
            return  # ya estaba excluida: nada que hacer

        total_pages = self._rail_page_count_for_document(document_id)
        if (total_pages - len(excluded)) <= 1:
            confirm = QMessageBox.question(
                self,
                "Excluir hoja",
                "Esta es la unica hoja que queda de este documento. Para quitarla hay que "
                "eliminar el documento completo. Eliminarlo?",
            )
            if confirm == QMessageBox.Yes:
                self._syncing_selection = True
                try:
                    self.tree.select_section(section.id)
                    self.doc_list.select_document(document_id)
                finally:
                    self._syncing_selection = False
                self.remove_selected_documents()
            return

        confirm = QMessageBox.question(
            self,
            "Excluir hoja",
            f"Excluir la hoja {page_index + 1} de '{doc.name}' del dossier final?\n\n"
            "El archivo original no se modifica; la hoja se puede restaurar despues desde "
            "este mismo panel.",
        )
        if confirm != QMessageBox.Yes:
            return

        excluded.add(page_index)
        doc.excluded_pages = sorted(excluded)
        section_label = f"{section.numbering} {section.title}".strip() if section else ""
        self._touch_project("Excluir hoja", f"Hoja {page_index + 1} excluida de '{doc.name}' en '{section_label}'")
        self._refresh_thumbnail_rail()
        self._refresh_document_list()

    def _show_thumbnail_context_menu(self, pos) -> None:
        item = self.thumbnail_rail.itemAt(pos)
        if item is None:
            return
        if item is not self.thumbnail_rail.currentItem():
            self.thumbnail_rail.setCurrentItem(item)

        document_id = item.data(Qt.UserRole)
        page_index = item.data(Qt.UserRole + 2)

        menu = QMenu(self)
        if not document_id:
            action = menu.addAction("Pagina de la plantilla (no se puede modificar aqui)")
            action.setEnabled(False)
            menu.exec(self.thumbnail_rail.viewport().mapToGlobal(pos))
            return

        _section, doc = self._find_document_and_section(document_id)
        if doc is not None and self._rail_page_count_for_document(document_id) > 1:
            if page_index in set(doc.excluded_pages):
                menu.addAction(
                    "Restaurar esta hoja", lambda: self._toggle_page_excluded(document_id, page_index, exclude=False)
                )
            else:
                menu.addAction(
                    "Excluir esta hoja del dossier",
                    lambda: self._toggle_page_excluded(document_id, page_index, exclude=True),
                )
            menu.addSeparator()

        menu.addAction("Vista previa", self.preview_selected_document)
        menu.addAction("Abrir documento", self.open_selected_document_external)
        menu.addAction("Abrir ubicacion", self.open_selected_document_folder)
        menu.addSeparator()

        treatment_menu = menu.addMenu("Tratamiento de firma")
        treatment_menu.addAction(
            "Conservar original", lambda: self._apply_treatment_to_selected(SignatureTreatment.KEEP_ORIGINAL)
        )
        treatment_menu.addAction(
            "Aplanar para dossier", lambda: self._apply_treatment_to_selected(SignatureTreatment.FLATTEN)
        )
        treatment_menu.addAction(
            "Automatico (segun deteccion de firma)", lambda: self._apply_treatment_to_selected(SignatureTreatment.AUTO)
        )
        menu.addSeparator()
        menu.addAction("+ Agregar documento(s) en esta seccion", self.add_documents)
        menu.addSeparator()
        menu.addAction("Eliminar documento completo", self.remove_selected_documents)

        menu.exec(self.thumbnail_rail.viewport().mapToGlobal(pos))

    def _move_selected(self, direction: int) -> None:
        section = self._current_section()
        if section is None:
            return
        selected_ids = self.doc_list.selected_document_ids()
        if len(selected_ids) != 1:
            return
        doc_id = selected_ids[0]
        index = next((i for i, d in enumerate(section.documents) if d.id == doc_id), None)
        if index is None:
            return
        new_index = index + direction
        if not (0 <= new_index < len(section.documents)):
            return
        moved_doc = section.documents[index]
        section.documents[index], section.documents[new_index] = (
            section.documents[new_index],
            section.documents[index],
        )
        for i, doc in enumerate(section.documents):
            doc.order = i
        section_label = f"{section.numbering} {section.title}".strip()
        verb = "Subir" if direction < 0 else "Bajar"
        self._touch_project(f"{verb} documento", f"'{moved_doc.name}' en '{section_label}'")
        self._refresh_document_list()
        self._refresh_thumbnail_rail()

    def remove_selected_documents(self) -> None:
        section = self._current_section()
        if section is None:
            return
        selected_ids = set(self.doc_list.selected_document_ids())
        if not selected_ids:
            return
        confirm = QMessageBox.question(
            self, "Eliminar documentos", f"Eliminar {len(selected_ids)} documento(s) de la seccion?"
        )
        if confirm != QMessageBox.Yes:
            return
        removed_names = [d.name for d in section.documents if d.id in selected_ids]
        section.documents = [d for d in section.documents if d.id not in selected_ids]
        for i, doc in enumerate(section.documents):
            doc.order = i
        section_label = f"{section.numbering} {section.title}".strip()
        self._touch_project(
            "Eliminar documentos", f"{', '.join(removed_names)} de '{section_label}'"
        )
        self._refresh_ui()

    def _move_or_copy_selected_documents(self, copy: bool) -> None:
        """Mueve (o copia) los documentos seleccionados a otra seccion,
        sin tener que eliminarlos y volver a agregarlos desde cero."""
        section = self._current_section()
        if section is None:
            return
        selected_ids = set(self.doc_list.selected_document_ids())
        if not selected_ids:
            return
        selected_docs = [d for d in section.documents if d.id in selected_ids]
        if not selected_docs:
            return

        options = flatten_section_options(self.project.sections)
        if not options:
            return
        labels = [label for label, _ in options]
        current_label = next((label for label, sid in options if sid == section.id), labels[0])
        start_index = labels.index(current_label) if current_label in labels else 0

        title = "Copiar documento(s)" if copy else "Mover documento(s)"
        chosen_label, ok = QInputDialog.getItem(
            self, title, "Seccion destino:", labels, current=start_index, editable=False
        )
        if not ok:
            return
        target_id = next((sid for label, sid in options if label == chosen_label), None)
        if target_id is None:
            return
        if target_id == section.id:
            QMessageBox.information(self, title, "Esa ya es la seccion actual del documento.")
            return
        target_section = self.project.find_section(target_id)
        if target_section is None:
            return

        if copy:
            for doc in selected_docs:
                new_doc = DocumentItem.from_dict(doc.to_dict())
                new_doc.id = str(uuid.uuid4())
                new_doc.order = len(target_section.documents)
                target_section.documents.append(new_doc)
        else:
            section.documents = [d for d in section.documents if d.id not in selected_ids]
            for i, doc in enumerate(section.documents):
                doc.order = i
            for doc in selected_docs:
                doc.order = len(target_section.documents)
                target_section.documents.append(doc)

        verb = "copiado(s)" if copy else "movido(s)"
        doc_names = ", ".join(d.name for d in selected_docs)
        source_label = f"{section.numbering} {section.title}".strip()
        self._touch_project(
            "Copiar documentos" if copy else "Mover documentos",
            f"{doc_names} de '{source_label}' a '{chosen_label}'",
        )
        self._refresh_ui()
        self.tree.select_section(target_id)
        self.statusBar().showMessage(f"{len(selected_docs)} documento(s) {verb} a '{chosen_label}'.", 5000)

    def _selected_document(self) -> Optional[DocumentItem]:
        section = self._current_section()
        if section is None:
            return None
        ids = self.doc_list.selected_document_ids()
        if len(ids) != 1:
            return None
        return next((d for d in section.documents if d.id == ids[0]), None)

    def preview_selected_document(self) -> None:
        doc = self._selected_document()
        if doc is None:
            return
        path = doc.flattened_path or doc.source_path
        if not Path(path).exists():
            QMessageBox.warning(self, "Vista previa", f"El archivo no existe: {path}")
            return
        PdfPreviewDialog(path, self).exec()

    def open_selected_document_external(self) -> None:
        doc = self._selected_document()
        if doc is None:
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(doc.source_path))

    def open_selected_document_folder(self) -> None:
        doc = self._selected_document()
        if doc is None:
            return
        folder = str(Path(doc.source_path).parent)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _show_treatment_menu(self) -> None:
        if not self.doc_list.selected_document_ids():
            QMessageBox.information(self, "Tratamiento de firma", "Seleccione uno o mas documentos.")
            return

        menu = QMenu(self)
        act_keep = menu.addAction("Conservar original")
        act_flatten = menu.addAction("Aplanar para dossier")
        act_auto = menu.addAction("Automatico (segun deteccion de firma)")
        chosen = menu.exec(self.btn_treatment.mapToGlobal(self.btn_treatment.rect().bottomLeft()))
        if chosen is None:
            return
        value = {
            act_keep: SignatureTreatment.KEEP_ORIGINAL,
            act_flatten: SignatureTreatment.FLATTEN,
            act_auto: SignatureTreatment.AUTO,
        }[chosen]
        self._apply_treatment_to_selected(value)

    def _apply_treatment_to_selected(self, value: SignatureTreatment) -> None:
        section = self._current_section()
        if section is None:
            return
        selected_ids = set(self.doc_list.selected_document_ids())
        if not selected_ids:
            return

        if value == SignatureTreatment.FLATTEN:
            QMessageBox.information(
                self,
                "Aplanado de firma",
                "Este documento contiene (o podria contener) una firma digital. Para incluirlo en el "
                "dossier se generara una representacion plana (imagen de alta resolucion). El archivo "
                "original firmado permanecera sin modificaciones.",
            )

        treated_names = []
        for doc in section.documents:
            if doc.id in selected_ids:
                doc.signature_treatment = value
                treated_names.append(doc.name)
        treatment_labels = {
            SignatureTreatment.KEEP_ORIGINAL: "Conservar original",
            SignatureTreatment.FLATTEN: "Aplanar",
            SignatureTreatment.AUTO: "Automatico",
        }
        self._touch_project(
            "Cambiar tratamiento de firma",
            f"{', '.join(treated_names)} -> {treatment_labels.get(value, value.value)}",
        )
        self._refresh_document_list()

    def _show_document_context_menu(self, pos) -> None:
        if self._current_section() is None:
            return
        item = self.doc_list.itemAt(pos)
        if item is not None and item not in self.doc_list.selectedItems():
            self.doc_list.setCurrentItem(item)
        if not self.doc_list.selectedItems():
            return

        menu = QMenu(self)
        menu.addAction("Vista previa", self.preview_selected_document)
        menu.addAction("Abrir documento", self.open_selected_document_external)
        menu.addAction("Abrir ubicacion", self.open_selected_document_folder)
        menu.addSeparator()

        treatment_menu = menu.addMenu("Tratamiento de firma")
        treatment_menu.addAction(
            "Conservar original", lambda: self._apply_treatment_to_selected(SignatureTreatment.KEEP_ORIGINAL)
        )
        treatment_menu.addAction(
            "Aplanar para dossier", lambda: self._apply_treatment_to_selected(SignatureTreatment.FLATTEN)
        )
        treatment_menu.addAction(
            "Automatico (segun deteccion de firma)", lambda: self._apply_treatment_to_selected(SignatureTreatment.AUTO)
        )
        menu.addSeparator()

        menu.addAction("Subir", lambda: self._move_selected(-1))
        menu.addAction("Bajar", lambda: self._move_selected(1))
        menu.addSeparator()
        menu.addAction("Mover a seccion...", lambda: self._move_or_copy_selected_documents(copy=False))
        menu.addAction("Copiar a seccion...", lambda: self._move_or_copy_selected_documents(copy=True))
        menu.addSeparator()
        menu.addAction("Eliminar", self.remove_selected_documents)

        menu.exec(self.doc_list.viewport().mapToGlobal(pos))

    def _show_section_context_menu(self, pos) -> None:
        if not self._require_project():
            return
        item = self.tree.itemAt(pos)
        if item is None:
            return
        self.tree.setCurrentItem(item)
        section = self._current_section()
        if section is None:
            return

        menu = QMenu(self)
        menu.addAction("Agregar subseccion", self.add_subsection)
        menu.addAction("Renombrar seccion", self._rename_current_section)
        menu.addSeparator()
        menu.addAction("Eliminar seccion", self.remove_section)

        menu.exec(self.tree.viewport().mapToGlobal(pos))

    def _rename_current_section(self) -> None:
        section = self._current_section()
        if section is None:
            return
        new_title, ok = QInputDialog.getText(self, "Renombrar seccion", "Nuevo nombre:", text=section.title)
        if not ok or not new_title.strip():
            return
        old_title = section.title
        section.title = new_title.strip()
        self._touch_project("Renombrar seccion", f"'{old_title}' -> '{section.title}'")
        self._refresh_ui()
        self.tree.select_section(section.id)

    # ------------------------------------------------------------------
    # Validacion y generacion
    # ------------------------------------------------------------------
    def validate_dossier(self) -> None:
        if not self._require_project():
            return
        report = validate_project(self.project)
        ValidationResultsDialog(report, self).exec()

    def generate_dossier(self) -> None:
        if not self._require_project():
            return

        report = validate_project(self.project)
        if not report.can_generate:
            ValidationResultsDialog(report, self).exec()
            return
        if report.warnings:
            proceed = QMessageBox.question(
                self,
                "Advertencias encontradas",
                f"Se encontraron {len(report.warnings)} advertencia(s). Desea continuar de todas formas?",
            )
            if proceed != QMessageBox.Yes:
                return

        output_root = QFileDialog.getExistingDirectory(
            self, "Carpeta de salida del dossier", self.project.settings.output_dir or ""
        )
        if not output_root:
            return
        self.project.settings.output_dir = output_root

        suggested_name = render_naming_pattern(
            self.project.settings.output_naming_pattern, self.project.metadata.as_naming_context()
        )

        output_filename: Optional[str] = None
        if self.project.generation_count > 0 and self.project.last_output_filename:
            # Ya se genero antes: preguntar si se mantiene el mismo nombre o
            # se cambia, en vez de solo ofrecer un campo de texto en blanco.
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle("Nombre del dossier")
            box.setText(
                f"Este proyecto ya se genero antes (generacion N.° {self.project.generation_count}), "
                f"la ultima vez como:\n\n\"{self.project.last_output_filename}\"\n\n"
                "Desea mantener ese mismo nombre para esta nueva generacion, o cambiarlo?"
            )
            keep_btn = box.addButton("Mantener nombre", QMessageBox.AcceptRole)
            box.addButton("Cambiar nombre", QMessageBox.ActionRole)
            cancel_btn = box.addButton("Cancelar", QMessageBox.RejectRole)
            box.setDefaultButton(keep_btn)
            box.exec()
            clicked = box.clickedButton()
            if clicked == cancel_btn:
                return
            if clicked == keep_btn:
                output_filename = self.project.last_output_filename
            # "Cambiar nombre" (o cualquier otro caso): cae al dialogo de texto de abajo.

        if output_filename is None:
            output_filename, ok = QInputDialog.getText(
                self,
                "Nombre del dossier",
                "Nombre o codigo con el que se guardara el archivo generado:",
                text=suggested_name,
            )
            if not ok or not output_filename.strip():
                return

        self._progress_dialog = QProgressDialog("Preparando generacion...", "Cancelar", 0, 100, self)
        self._progress_dialog.setWindowTitle("Generando dossier")
        self._progress_dialog.setWindowModality(Qt.WindowModal)
        self._progress_dialog.setMinimumDuration(0)
        self._progress_dialog.canceled.connect(self._cancel_generation)

        # Igual que con las miniaturas (ver _cancel_thumbnail_worker): si por
        # alguna razon todavia quedara un hilo de generacion anterior sin
        # terminar del todo (p. ej. el usuario vuelve a generar apenas
        # despues de un fallo), no se debe perder su referencia mientras
        # Qt lo siga considerando en ejecucion.
        if self._generation_worker is not None:
            self._keep_worker_alive_until_finished(self._generation_worker)

        self._generation_worker = GenerationWorker(self.project, output_root, output_filename=output_filename)
        self._generation_worker.progress.connect(self._on_generation_progress)
        self._generation_worker.finished_ok.connect(self._on_generation_finished)
        self._generation_worker.failed.connect(self._on_generation_failed)
        self._generation_worker.start()

        self.generate_action.setEnabled(False)

    def _cancel_generation(self) -> None:
        if self._generation_worker:
            self._generation_worker.cancel()

    def _on_generation_progress(self, current: int, total: int, message: str) -> None:
        if not self._progress_dialog:
            return
        self._progress_dialog.setMaximum(max(total, 1))
        self._progress_dialog.setValue(min(current, total))
        self._progress_dialog.setLabelText(f"{message}  ({current}/{total})")

    def _on_generation_finished(self, result: GenerationResult) -> None:
        if self._progress_dialog:
            self._progress_dialog.close()
        self.generate_action.setEnabled(True)

        # DossierBuilder.generate() ya actualizo generation_count /
        # last_output_filename / last_generated_at en self.project (mismo
        # objeto usado por el hilo de generacion); solo falta marcar el
        # proyecto como modificado para que se ofrezca guardar ese estado.
        self._touch_project(
            "Generar dossier",
            f"Generacion N.° {result.generation_number}: {Path(result.output_pdf_path).name}",
        )

        self.database.record_generation(
            project_id=self.project.id,
            output_path=result.output_pdf_path,
            generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            total_pages=result.total_pages,
            total_documents=result.total_documents,
            flattened_count=result.flattened_count,
            sha256_final=result.sha256_final,
            had_errors=False,
        )

        answer = QMessageBox.information(
            self,
            "Dossier generado",
            f"Dossier generado correctamente (generacion N.° {result.generation_number} de este proyecto):\n"
            f"{result.output_pdf_path}\n\n"
            f"Paginas: {result.total_pages}\n"
            f"Documentos: {result.total_documents}\n"
            f"Documentos aplanados (firma): {result.flattened_count}\n"
            f"SHA-256: {result.sha256_final}\n\n"
            "Desea abrir la carpeta de salida?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(result.output_pdf_path).parent)))

    def _on_generation_failed(self, message: str) -> None:
        if self._progress_dialog:
            self._progress_dialog.close()
        self.generate_action.setEnabled(True)
        QMessageBox.critical(self, "Error al generar el dossier", message)

    # ------------------------------------------------------------------
    # Utilidades generales
    # ------------------------------------------------------------------
    def _require_project(self) -> bool:
        if self.project is None:
            QMessageBox.information(self, "Sin proyecto", "Cree o abra un proyecto primero.")
            return False
        return True

    def _refresh_ui(self) -> None:
        has_project = self.project is not None
        for widget in (
            self.btn_add_docs,
            self.btn_add_folder,
            self.btn_add_subsection,
            self.btn_no_aplica,
            self.btn_remove_section,
            self.btn_move_up,
            self.btn_move_down,
            self.btn_remove,
            self.btn_preview,
            self.btn_treatment,
            self.btn_open_external,
            self.btn_open_folder,
        ):
            widget.setEnabled(has_project)

        if not has_project:
            self.setWindowTitle("Dossier Builder QA/QC")
            self.tree.clear()
            self.doc_list.clear()
            self.thumbnail_rail.clear()
            self.section_label.setText("Cree o abra un proyecto para comenzar")
            self.statusBar().clearMessage()
            return

        self.setWindowTitle(f"Dossier Builder QA/QC - {self.project.name}")
        self.tree.load_sections(self.project.sections)
        self._refresh_document_list()
        self._refresh_thumbnail_rail()

        total_docs = self.project.total_documents()
        signed_docs = sum(
            1 for s in self.project.iter_all_sections() for d in s.documents if d.has_signature
        )
        self.statusBar().showMessage(
            f"{total_docs} documento(s) | {signed_docs} con firma detectada | "
            f"plantilla: {Path(self.project.template_path).name if self.project.template_path else '-'}"
        )
