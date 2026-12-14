"""Interfaz moderna de escritorio con Flet."""

import asyncio
import copy
import json
import os
import platform
import queue
import re
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import flet as ft

from .engine import (
    COPY_BLOCKS,
    MigrationEngine,
    MigrationError,
    StepTracer,
    current_profile,
    current_user_name,
    detect_volumes,
    discover_appdata_folders,
    has_windows_profile,
    is_admin,
    list_profiles,
    relaunch_as_admin,
    _strip_windows_long_path,
    _windows_long_path,
    valid_profile_path,
    validate_destination,
)
from .support_scripts import (
    RESTORE_PS,
    delete_generated_package,
    inspect_transfer_materials,
)
from .transactions import (
    count_journal_entries,
    delete_all_transactions,
    latest_transaction,
    revert_transaction,
)


_run_tracer = None


class MigrationApp:
    def __init__(self, page: ft.Page, tracer=None):
        self.page = page
        self.tracer = tracer or StepTracer()
        self.running = False
        self.cancel_event = threading.Event()
        self._active_transaction = None
        self._active_operation = None
        self._cleanup_target_profile = current_profile()
        self._cleanup_target_package = None
        self._exit_confirmation_open = False
        self._pending_log_messages = []
        self._pending_log_lock = threading.Lock()
        self._log_flush_scheduled = False
        self._ui_loop = None
        self._pending_progress_updates = {}
        self._pending_progress_lock = threading.Lock()
        self._progress_flush_scheduled = False
        self._restore_transfer_materials = {
            "documentos": [],
            "importaciones_navegador": [],
            "avisos": [],
        }
        self._progress_clock_id = 0
        self._operation_started_at = None
        self._estimated_total_seconds = None
        self._remaining_at_update = None
        self._remaining_updated_at = None
        self._elapsed_at_update = None
        self.file_picker = ft.FilePicker()
        self.page.services.append(self.file_picker)
        self.method = None
        self.action = "backup"
        self._intermediate_default_destination = ""
        self._docking_default_destination = ""
        self._build()
        self._refresh_restore_users()
        self._update_method_controls()
        self.refresh_volumes()
        self._log("Trazado de diagnóstico: " + str(self.tracer.trace_path))

    def _build(self):
        self.page.title = "Traspasos | Migración a Windows 11"
        self.page.theme_mode = ft.ThemeMode.LIGHT
        self.page.theme = ft.Theme(color_scheme_seed=ft.Colors.INDIGO, use_material3=True)
        self.page.bgcolor = ft.Colors.WHITE
        self.page.padding = 0
        self.page.window.width = 1000
        self.page.window.height = 720
        self.page.window.min_width = 760
        self.page.window.min_height = 600
        self.page.window.prevent_close = True
        self.page.window.on_event = self._on_window_event

        self.method_group = ft.RadioGroup(
            value=None,
            on_change=self._on_method_change,
            content=ft.Row(
                controls=[
                    ft.Radio(value="docking", label="Docking (disco antiguo en este PC)"),
                    ft.Radio(value="intermediate", label="Unidad intermedia (USB / disco externo)"),
                    ft.Radio(value="network", label="Carpeta compartida en red"),
                ],
                spacing=12,
                wrap=True,
            ),
        )
        self.method_card = self._card(
            "Método de trabajo",
            "Selecciona cómo conectarás el equipo antiguo y el paquete de migración.",
            self.method_group,
            ft.Icons.SWAP_HORIZ,
        )

        self.drive_dropdown = ft.Dropdown(
            label="Disco Windows antiguo",
            options=[],
            on_select=self._on_drive_change,
            expand=True,
        )
        self.profile_dropdown = ft.Dropdown(
            label="Perfil de usuario antiguo (elige uno si hay varios)",
            options=[],
            on_select=self._on_profile_change,
            expand=True,
        )
        self.profile_selection_note = ft.Text(
            "Se migra un perfil por paquete. Si hay varios, selecciona el usuario que quieras extraer.",
            size=11,
            color=ft.Colors.BLUE_GREY_600,
        )
        self.docking_source_section = ft.Column(
            controls=[
                ft.Row(
                    controls=[
                        self.drive_dropdown,
                        ft.IconButton(
                            icon=ft.Icons.REFRESH,
                            tooltip="Volver a detectar discos",
                            on_click=self._on_refresh,
                        ),
                    ],
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                self.profile_dropdown,
                self.profile_selection_note,
            ],
            spacing=8,
        )
        self.docking_package_dropdown = ft.Dropdown(
            label="Paquetes detectados en este equipo",
            options=[],
            on_select=self._on_docking_package_change,
            expand=True,
        )
        self.docking_package_status = ft.Text(
            "Al elegir Restaurar datos se buscarán paquetes en la raíz del disco del sistema.",
            size=11,
            color=ft.Colors.BLUE_GREY_600,
        )
        self.docking_restore_section = ft.Column(
            controls=[
                self.docking_package_dropdown,
                self.docking_package_status,
            ],
            spacing=6,
        )
        self.docking_destination_field = ft.TextField(
            label="El paquete se guardará en",
            hint_text="Se propone una carpeta en la raíz del Windows actual; puedes cambiarla.",
            expand=True,
            dense=True,
            on_change=self._on_docking_destination_change,
        )
        self.docking_destination_note = ft.Text(
            "El informe se guardará dentro del paquete, en 00_Informe_Equipo.",
            size=11,
            color=ft.Colors.BLUE_GREY_600,
        )
        self.docking_card = self._card(
            "Origen Docking",
            "Extrae del disco antiguo o restaura un paquete local en este equipo.",
            ft.Column(
                controls=[
                    self.docking_source_section,
                    self.docking_restore_section,
                    ft.Row(
                        controls=[
                            self.docking_destination_field,
                            ft.OutlinedButton(
                                content="Examinar",
                                icon=ft.Icons.FOLDER_OPEN,
                                on_click=self._browse_directory,
                            ),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    self.docking_destination_note,
                ],
                spacing=8,
            ),
            ft.Icons.COMPUTER,
        )

        self.intermediate_drive_dropdown = ft.Dropdown(
            label="Unidad intermedia",
            hint_text="Selecciona el USB o disco externo",
            options=[],
            on_select=self._on_intermediate_drive_change,
            expand=True,
        )
        self.intermediate_destination_field = ft.TextField(
            label="Carpeta del nuevo paquete en la unidad",
            hint_text="Se propone una carpeta Migracion_<Equipo>; puedes cambiarla.",
            expand=True,
            dense=True,
        )
        self.intermediate_source_text = ft.Text(
            "Origen: perfil actual ({})".format(current_profile()),
            color=ft.Colors.BLUE_GREY_700,
            selectable=True,
        )
        self.intermediate_output_section = ft.Column(
            controls=[
                self.intermediate_source_text,
                ft.Row(
                    controls=[
                        self.intermediate_destination_field,
                        ft.OutlinedButton(
                            content="Cambiar",
                            icon=ft.Icons.FOLDER_OPEN,
                            on_click=self._browse_directory,
                        ),
                    ],
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                ft.Text(
                    "La carpeta sugerida se crea automáticamente al iniciar la extracción.",
                    size=11,
                    color=ft.Colors.BLUE_GREY_600,
                ),
            ],
            spacing=6,
        )
        self.intermediate_package_dropdown = ft.Dropdown(
            label="Paquete detectado",
            hint_text="Selecciona un paquete para restaurar",
            options=[],
            on_select=lambda _: None,
            expand=True,
        )
        self.intermediate_package_status = ft.Text(
            "Selecciona una unidad para buscar paquetes.",
            size=12,
            color=ft.Colors.BLUE_GREY_600,
        )
        self.intermediate_restore_section = ft.Column(
            controls=[
                ft.Row(
                    controls=[
                        self.intermediate_package_dropdown,
                        ft.OutlinedButton(
                            content="Examinar otra carpeta",
                            icon=ft.Icons.FOLDER_OPEN,
                            on_click=self._browse_directory,
                        ),
                    ],
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                self.intermediate_package_status,
            ],
            spacing=6,
        )
        self.intermediate_card = self._card(
            "Unidad intermedia",
            "Usa un USB o disco externo para transportar el paquete entre equipos.",
            ft.Column(
                controls=[
                    ft.Row(
                        controls=[
                            self.intermediate_drive_dropdown,
                            ft.IconButton(
                                icon=ft.Icons.REFRESH,
                                tooltip="Actualizar unidades y paquetes",
                                on_click=self._on_refresh,
                            ),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    self.intermediate_output_section,
                    self.intermediate_restore_section,
                ],
                spacing=8,
            ),
            ft.Icons.USB,
        )

        self.action_dropdown = ft.Dropdown(
            label="Acción",
            value="backup",
            options=[
                ft.DropdownOption(key="backup", text="Extraer datos"),
                ft.DropdownOption(key="restore", text="Restaurar datos"),
            ],
            on_select=self._on_action_change,
            expand=True,
        )
        self.action_card = self._card(
            "Flujo",
            "Elige si crearás un paquete o restaurarás uno existente.",
            self.action_dropdown,
            ft.Icons.SWAP_HORIZ,
        )

        self.network_path_field = ft.TextField(
            label="Ruta UNC de la carpeta compartida",
            hint_text=r"Ejemplo: \\equipo\recurso",
            on_change=self._on_network_path_change,
            on_submit=self._on_network_path_submit,
            expand=True,
            dense=True,
        )
        self.network_share_dropdown = ft.Dropdown(
            label="Compartición detectada",
            hint_text="Selecciona una carpeta compartida encontrada",
            options=[],
            visible=False,
            on_select=self._on_network_share_select,
            expand=True,
        )
        self.network_discovery_button = ft.OutlinedButton(
            content="Buscar en red",
            icon=ft.Icons.SEARCH,
            on_click=self._on_discover_network,
        )
        self.network_discovery_status = ft.Text(
            "",
            size=11,
            color=ft.Colors.BLUE_GREY_600,
        )
        self.network_package_dropdown = ft.Dropdown(
            label="Paquete detectado en la carpeta compartida",
            hint_text="Selecciona el paquete que quieres restaurar",
            options=[],
            visible=False,
            on_select=self._on_network_package_select,
            expand=True,
        )
        self.network_package_status = ft.Text(
            "",
            size=11,
            color=ft.Colors.BLUE_GREY_600,
            visible=False,
        )
        self.network_path_note = ft.Text(
            "En restauración, indica la ruta UNC del paquete; en extracción, la carpeta compartida base.",
            size=11,
            color=ft.Colors.BLUE_GREY_600,
        )
        self.network_source_text = ft.Text(
            "Equipo de origen: este PC; perfil que se extraerá: {}".format(current_profile()),
            color=ft.Colors.BLUE_GREY_700,
            selectable=True,
        )
        self.network_card = self._card(
            "Carpeta compartida en red",
            "Para extraer, ejecuta el programa en el PC de origen. Ambos equipos deben acceder al recurso.",
            ft.Column(
                controls=[
                    ft.Row(
                        controls=[
                            self.network_path_field,
                            self.network_discovery_button,
                            ft.OutlinedButton(
                                content="Examinar",
                                icon=ft.Icons.FOLDER_OPEN,
                                on_click=self._browse_directory,
                            ),
                        ],
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    self.network_share_dropdown,
                    self.network_discovery_status,
                    self.network_package_dropdown,
                    self.network_package_status,
                    self.network_source_text,
                    self.network_path_note,
                ],
                spacing=4,
            ),
            ft.Icons.FOLDER_SHARED,
        )

        self.block_checks = {}
        block_controls = []
        for key, label in COPY_BLOCKS:
            checkbox = ft.Checkbox(label=label, value=True)
            self.block_checks[key] = checkbox
            block_controls.append(checkbox)
        self.block_checks["outlook"].on_change = self._on_export_availability_change
        self.block_checks["appdata"].on_change = self._on_appdata_availability_change
        self.appdata_extra_folder_checks = {}
        self.appdata_extra_list = ft.Column(controls=[], spacing=0)
        self.appdata_extra_status = ft.Text(
            "Aún no se han detectado carpetas adicionales.",
            size=11,
            color=ft.Colors.BLUE_GREY_600,
        )
        self.appdata_extra_scan_button = ft.OutlinedButton(
            content="Detectar carpetas adicionales de AppData",
            icon=ft.Icons.SEARCH,
            on_click=self._on_scan_appdata_folders,
        )
        self.appdata_extra_section = ft.Column(
            controls=[
                self.appdata_extra_scan_button,
                self.appdata_extra_status,
                ft.Container(
                    content=self.appdata_extra_list,
                    height=160,
                    padding=8,
                    border=ft.Border.all(1, ft.Colors.BLUE_GREY_200),
                    border_radius=6,
                ),
                ft.Text(
                    "Marca las carpetas de aplicaciones que quieras incluir. Se excluyen "
                    "cachés, ubicaciones conocidas de Windows y perfiles de navegador "
                    "ya tratados. Otras carpetas pueden contener credenciales o tokens; "
                    "revisa el paquete antes de compartirlo.",
                    size=11,
                    color=ft.Colors.BLUE_GREY_700,
                ),
            ],
            spacing=4,
        )
        self.appdata_extra_section.visible = False
        self.appdata_note = ft.Text(
            "Además de los datos habituales, puedes detectar y marcar carpetas de "
            "aplicaciones no pertenecientes a Windows para copiarlas también.",
            size=11,
            color=ft.Colors.BLUE_GREY_700,
        )
        self.export_pfx = ft.Checkbox(
            label="Exportar certificados PFX exportables",
            value=False,
            visible=False,
        )
        self.pfx_password = ft.TextField(
            label="Contraseña única para exportaciones (PFX)",
            password=True,
            can_reveal_password=True,
            visible=False,
            expand=True,
        )
        self.pfx_note = ft.Text(
            "Chrome/Edge/Brave: los marcadores se copian; las contraseñas requieren CSV manual o sincronización. "
            "Firefox: se omiten logins.json y key4.db; use Firefox Sync. "
            "Los PFX solo se exportan desde almacenes activos y claves exportables; Docking no puede "
            "acceder a las claves del Windows antiguo desconectado.",
            size=12,
            color=ft.Colors.BLUE_GREY_600,
        )
        self.backup_options = self._card(
            "03  Qué incluir",
            "El informe del equipo se genera siempre antes de cualquier copia.",
            ft.Column(
                controls=[
                    ft.ResponsiveRow(
                        controls=[
                            ft.Container(content=control, col={"sm": 12, "md": 6})
                            for control in block_controls
                        ],
                        run_spacing=2,
                    ),
                    self.export_pfx,
                    self.pfx_password,
                    self.pfx_note,
                    self.appdata_note,
                    self.appdata_extra_section,
                ],
                spacing=8,
            ),
            ft.Icons.CHECKLIST,
        )
        self.export_pfx.on_change = self._on_export_pfx_change

        self.restore_confirmation = ft.Checkbox(
            label="Entiendo que los archivos del paquete se copiarán en este equipo.",
            value=False,
        )
        self.restore_user_dropdown = ft.Dropdown(
            label="Usuario de destino",
            options=[],
            value=current_user_name(),
            on_select=self._on_restore_user_change,
            expand=True,
        )
        self.restore_user_note = ft.Text(
            "Por defecto se usa el usuario actual. Para otro perfil se recomienda ejecutar "
            "la aplicación como administrador; los certificados PFX solo se importan en "
            "la cuenta con sesión iniciada. La contraseña del correo no se transfiere: "
            "vuelve a iniciar sesión en el equipo de destino. Para importar PFX desde el "
            "paquete, consulta la guía manual y marca la clave como exportable si la opción aparece.",
            size=11,
            color=ft.Colors.BLUE_GREY_700,
        )
        self.restore_warning = ft.Container(
            content=ft.Row(
                controls=[
                    ft.Icon(ft.Icons.WARNING_AMBER, color=ft.Colors.AMBER_900),
                    ft.Text(
                        "La restauración combinará datos en el perfil seleccionado y puede importar "
                        "ajustes de Outlook. Revisa el usuario y cierra las aplicaciones.",
                        expand=True,
                        color=ft.Colors.AMBER_900,
                    ),
                ],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            bgcolor=ft.Colors.AMBER_50,
            border_radius=10,
            padding=12,
        )
        self.restore_controls = ft.Column(
            controls=[
                ft.Text(
                    "Cierra las aplicaciones que vayan a restaurarse. Si algún archivo sigue "
                    "bloqueado, la copia continuará y el informe indicará la ruta y el error.",
                    color=ft.Colors.BLUE_GREY_700,
                ),
                ft.Text(
                    "Carpeta de destino: {}".format(current_profile()),
                    selectable=True,
                ),
                self.restore_user_dropdown,
                self.restore_user_note,
                ft.Text(
                    "Se pueden elegir perfiles existentes en este equipo. La aplicación no crea cuentas "
                    "de Windows.",
                    size=11,
                    color=ft.Colors.BLUE_GREY_700,
                ),
                self.restore_warning,
                self.restore_confirmation,
            ],
            spacing=8,
        )
        self.restore_card = self._card(
            "Confirmar restauración",
            "Elige el perfil existente que recibirá los datos.",
            self.restore_controls,
            ft.Icons.RESTORE,
        )

        self.status_text = ft.Text(
            "Listo para empezar",
            size=13,
            color=ft.Colors.BLUE_GREY_700,
        )
        self.progress = ft.ProgressBar(visible=True, value=0, bar_height=5)
        self.transfer_time_text = ft.Text(
            "Duración total aprox.: — | transcurrido: 0 s | restante aprox.: —",
            size=11,
            color=ft.Colors.BLUE_GREY_700,
            visible=True,
        )
        self.start_button = ft.FilledButton(
            content="Crear paquete",
            icon=ft.Icons.PLAY_ARROW,
            on_click=self._on_start,
        )
        self.cancel_button = ft.OutlinedButton(
            content="Cancelar tarea",
            icon=ft.Icons.CANCEL,
            on_click=self._on_cancel_task,
            visible=False,
        )
        self.undo_button = ft.OutlinedButton(
            content="Deshacer última restauración",
            icon=ft.Icons.REPLAY,
            on_click=self._confirm_undo,
            visible=False,
        )
        self.generate_report_button = ft.OutlinedButton(
            content="Generar informe",
            icon=ft.Icons.DESCRIPTION_OUTLINED,
            on_click=self._open_report_dialog,
        )
        self.cleanup_button = ft.OutlinedButton(
            content="Borrar datos locales",
            icon=ft.Icons.DELETE_OUTLINE,
            on_click=self._confirm_data_cleanup,
        )
        self.action_buttons = ft.Row(
            controls=[
                self.start_button,
                self.cancel_button,
                self.undo_button,
                self.cleanup_button,
            ],
            alignment=ft.MainAxisAlignment.END,
            wrap=True,
        )
        self.progress_card = self._card(
            "Progreso",
            "El estado y la fase actual permanecen visibles durante la operación.",
            ft.Column(
                controls=[
                    self.status_text,
                    self.progress,
                    self.transfer_time_text,
                ],
                spacing=6,
            ),
            ft.Icons.PENDING_ACTIONS,
        )
        self.progress_card.visible = True
        self.progress_region = ft.Container(
            content=self.progress_card,
            padding=ft.Padding(left=18, right=18, top=4, bottom=4),
            visible=True,
        )
        self.log_text = ft.TextField(
            value="El registro de actividad y el resumen final aparecerán aquí.",
            multiline=True,
            read_only=True,
            min_lines=12,
            max_lines=12,
            expand=True,
            text_size=12,
            border_color=ft.Colors.BLUE_GREY_200,
        )
        self.log_card = self._card(
            "Actividad y resultado",
            "Registro detallado de la tarea.",
            ft.Container(content=self.log_text, height=260),
            ft.Icons.FACT_CHECK,
        )

        header = ft.Container(
            content=ft.Row(
                controls=[
                    ft.Container(
                        content=ft.Icon(ft.Icons.SWAP_HORIZ, size=34, color=ft.Colors.WHITE),
                        bgcolor=ft.Colors.INDIGO_600,
                        border_radius=14,
                        padding=12,
                    ),
                    ft.Column(
                        controls=[
                            ft.Text(
                                "Asistente de migración",
                                size=22,
                                weight=ft.FontWeight.BOLD,
                                color=ft.Colors.BLUE_GREY_900,
                            ),
                            ft.Text(
                                "Windows 7 / 8 / 10 → Windows 11",
                                size=14,
                                color=ft.Colors.BLUE_GREY_600,
                            ),
                        ],
                        spacing=2,
                        expand=True,
                    ),
                    self.generate_report_button,
                ],
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.Padding(left=18, right=18, top=14, bottom=6),
        )
        self.page.add(
            ft.Column(
                controls=[
                    header,
                    self.progress_region,
                    ft.Container(
                        content=ft.Column(
                            controls=[
                                self.method_card,
                                self.action_card,
                                self.docking_card,
                                self.intermediate_card,
                                self.network_card,
                                self.backup_options,
                                self.restore_card,
                                self.action_buttons,
                                self.log_card,
                            ],
                            spacing=8,
                            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                            scroll=ft.ScrollMode.AUTO,
                        ),
                        padding=ft.Padding(left=18, right=18, top=6, bottom=12),
                        expand=True,
                    ),
                ],
                spacing=0,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                expand=True,
            )
        )

    @staticmethod
    def _card(title: str, subtitle: str, content: ft.Control, icon):
        return ft.Card(
            content=ft.Container(
                content=ft.Column(
                    controls=[
                        ft.Row(
                            controls=[
                                ft.Icon(icon, color=ft.Colors.INDIGO_600, size=22),
                                ft.Column(
                                    controls=[
                                        ft.Text(title, size=16, weight=ft.FontWeight.BOLD),
                                        ft.Text(subtitle, size=12, color=ft.Colors.BLUE_GREY_600),
                                    ],
                                    spacing=2,
                                    expand=True,
                                ),
                            ],
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        ft.Divider(height=6, color=ft.Colors.TRANSPARENT),
                        content,
                    ],
                    spacing=4,
                ),
                padding=12,
            ),
            elevation=1,
            bgcolor=ft.Colors.WHITE,
        )

    def _on_method_change(self, event):
        self.method = event.control.value
        self._clear_appdata_extra_selection()
        self.action = "backup"
        self.action_dropdown.value = "backup"
        self.restore_confirmation.value = False
        self._set_action_options()
        self._update_method_controls()
        if self.method == "intermediate":
            self._refresh_intermediate_packages()
            self._suggest_intermediate_destination()
        elif self.method == "network":
            self._update_network_destination_note()
        self.page.update()

    def _on_action_change(self, event):
        self.action = event.control.value
        self.restore_confirmation.value = False
        self._update_method_controls()
        if self.method == "intermediate":
            if self.action == "restore":
                self._refresh_intermediate_packages()
            else:
                self._suggest_intermediate_destination()
        elif self.method == "docking":
            if self.action == "restore":
                self._refresh_docking_packages()
            else:
                self._update_docking_destination_note()
        elif self.method == "network":
            if self.action == "restore":
                self._refresh_network_packages()
            else:
                self._update_network_destination_note()
        self.page.update()

    def _set_action_options(self):
        if self.method == "intermediate":
            backup_text = "Extraer a unidad intermedia"
            restore_text = "Restaurar desde unidad intermedia"
        elif self.method == "docking":
            backup_text = "Extraer datos"
            restore_text = "Restaurar datos"
        else:
            backup_text = "Extraer a carpeta compartida"
            restore_text = "Restaurar desde carpeta compartida"
        self.action_dropdown.options = [
            ft.DropdownOption(key="backup", text=backup_text),
            ft.DropdownOption(key="restore", text=restore_text),
        ]

    def _update_method_controls(self):
        docking = self.method == "docking"
        intermediate = self.method == "intermediate"
        network = self.method == "network"
        restoring = self.action == "restore"
        extracting = self.action == "backup"
        self.action_card.visible = docking or intermediate or network
        self.docking_card.visible = docking
        self.intermediate_card.visible = intermediate
        self.network_card.visible = network
        self.docking_source_section.visible = docking and extracting
        self.docking_restore_section.visible = docking and restoring
        if docking:
            self.docking_destination_field.label = (
                "Carpeta del paquete para restaurar"
                if restoring else "El paquete se guardará en"
            )
            self.docking_destination_field.hint_text = (
                "Selecciona una carpeta de paquete existente."
                if restoring else
                "Se propone una carpeta en la raíz del Windows actual; puedes cambiarla."
            )
        self.intermediate_output_section.visible = intermediate and self.action == "backup"
        self.intermediate_restore_section.visible = intermediate and self.action == "restore"
        self.network_path_field.label = (
            "Carpeta compartida o paquete para restaurar"
            if restoring else "Ruta UNC de la carpeta compartida"
        )
        self.network_path_field.hint_text = (
            r"Indica la carpeta compartida y pulsa Intro para buscar paquetes"
            if restoring else r"Ejemplo: \\equipo\recurso"
        )
        self.network_discovery_button.visible = network
        self.network_share_dropdown.visible = network and bool(self.network_share_dropdown.options)
        self.network_discovery_status.visible = network and bool(self.network_discovery_status.value)
        self.network_package_dropdown.visible = (
            network and restoring and bool(self.network_package_dropdown.options)
        )
        self.network_package_status.visible = network and restoring and bool(
            self.network_package_status.value
        )
        self.network_source_text.visible = network and self.action == "backup"
        self.backup_options.visible = extracting
        self.restore_card.visible = restoring
        self.restore_confirmation.value = False if not restoring else self.restore_confirmation.value
        self.start_button.disabled = self.method is None or self.running
        self.start_button.content = (
            "Restaurar paquete" if restoring
            else "Crear paquete" if extracting
            else "Selecciona un método"
        )
        self.start_button.icon = ft.Icons.RESTORE if restoring else ft.Icons.PLAY_ARROW
        self.cancel_button.visible = self.running and self._active_operation != "undo"
        self.cancel_button.disabled = self.cancel_event.is_set()
        self._update_undo_availability()
        self._update_export_availability()
        if hasattr(self, "appdata_extra_section"):
            self._update_appdata_extra_availability()

    def _on_drive_change(self, _event):
        self._clear_appdata_extra_selection()
        self.refresh_profiles()

    def _on_profile_change(self, _event):
        self._clear_appdata_extra_selection()
        self._suggest_docking_destination()
        self.page.update()

    def _clear_appdata_extra_selection(self):
        if not hasattr(self, "appdata_extra_folder_checks"):
            return
        self.appdata_extra_folder_checks = {}
        self.appdata_extra_list.controls = []
        self.appdata_extra_status.value = "Aún no se han detectado carpetas adicionales."
        self.appdata_extra_status.color = ft.Colors.BLUE_GREY_600

    def _update_appdata_extra_availability(self):
        available = (
            self.action == "backup"
            and self.method in {"docking", "intermediate", "network"}
            and bool(self.block_checks["appdata"].value)
        )
        self.appdata_extra_section.visible = available
        self.appdata_extra_scan_button.disabled = self.running

    def _on_appdata_availability_change(self, _event):
        if not self.block_checks["appdata"].value:
            for checkbox in self.appdata_extra_folder_checks.values():
                checkbox.value = False
        self._update_appdata_extra_availability()
        self.page.update()

    def _on_scan_appdata_folders(self, _event):
        try:
            if self.method == "docking":
                volume = self.drive_dropdown.value
                profile_name = self.profile_dropdown.value
                if not volume or not profile_name:
                    raise MigrationError("Selecciona el disco y el perfil de origen.")
                profile_path = valid_profile_path(volume, profile_name, self._log)
            elif self.method in {"intermediate", "network"}:
                profile_path = current_profile()
            else:
                raise MigrationError("Selecciona primero el método de extracción.")
            candidates = discover_appdata_folders(profile_path)
        except (MigrationError, OSError) as exc:
            self.appdata_extra_folder_checks = {}
            self.appdata_extra_list.controls = []
            self.appdata_extra_status.value = (
                "No se pudieron detectar las carpetas: " + str(exc)
            )
            self.appdata_extra_status.color = ft.Colors.RED_700
            self.page.update()
            return

        self.appdata_extra_folder_checks = {
            relative: ft.Checkbox(label=relative, value=False)
            for relative in candidates
        }
        self.appdata_extra_list.controls = list(
            self.appdata_extra_folder_checks.values(),
        )
        self.appdata_extra_status.value = (
            "Marca las carpetas que quieras copiar."
            if candidates else "No se encontraron carpetas adicionales."
        )
        self.appdata_extra_status.color = ft.Colors.BLUE_GREY_600
        self.page.update()

    def _on_docking_destination_change(self, _event):
        self._update_docking_destination_note()

    def _on_intermediate_drive_change(self, _event):
        self._intermediate_default_destination = ""
        if self.action == "restore":
            self._refresh_intermediate_packages()
        else:
            self._suggest_intermediate_destination()
        self.page.update()

    def _on_refresh(self, _event):
        self.refresh_volumes()

    async def _on_discover_network(self, _event):
        self._ui_loop = asyncio.get_running_loop()
        self.network_discovery_button.disabled = True
        self.network_discovery_status.value = "Buscando equipos y carpetas compartidas visibles…"
        self.page.update()
        self.page.run_thread(self._discover_network_worker)

    @staticmethod
    def _parse_network_computers(output):
        computers = []
        seen = set()
        for line in output.splitlines():
            match = re.match(r"^\s*\\\\([^\s]+)", line)
            if match:
                computer = match.group(1).rstrip("\\")
                if computer and computer.casefold() not in seen:
                    computers.append(computer)
                    seen.add(computer.casefold())
        return computers

    @staticmethod
    def _parse_network_shares(output, computer):
        shares = []
        pattern = re.compile(r"^\s*([^\s]+)\s+(?:Disk|Disco(?:\s+duro)?)\b", re.IGNORECASE)
        for line in output.splitlines():
            match = pattern.match(line)
            if match:
                shares.append(r"\\{}\{}".format(computer, match.group(1)))
        return shares

    def _discover_network_worker(self):
        shares = []
        errors = []
        try:
            result = subprocess.run(
                ["net", "view"],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                detail = result.stderr.strip() or result.stdout.strip() or "net view terminó con error."
                errors.append(detail)
            else:
                computers = self._parse_network_computers(result.stdout)
                for computer in computers[:20]:
                    try:
                        share_result = subprocess.run(
                            ["net", "view", r"\\" + computer],
                            capture_output=True,
                            text=True,
                            errors="replace",
                            timeout=5,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        errors.append("{}: {}".format(computer, exc))
                        continue
                    if share_result.returncode:
                        detail = (
                            share_result.stderr.strip()
                            or share_result.stdout.strip()
                            or "no se pudieron listar las carpetas compartidas."
                        )
                        errors.append("{}: {}".format(computer, detail))
                        continue
                    shares.extend(self._parse_network_shares(share_result.stdout, computer))
                if len(computers) > 20:
                    errors.append(
                        "Se consultaron 20 de {} equipos; puedes escribir manualmente otra ruta UNC."
                        .format(len(computers))
                    )
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(str(exc))
        self._schedule_ui_task(self._complete_network_discovery, shares, errors)

    async def _complete_network_discovery(self, shares, errors):
        self.network_discovery_button.disabled = False
        unique_shares = sorted(set(shares), key=str.casefold)
        self.network_share_dropdown.options = [
            ft.DropdownOption(key=share, text=share) for share in unique_shares
        ]
        self.network_share_dropdown.value = (
            unique_shares[0] if len(unique_shares) == 1 else None
        )
        self.network_share_dropdown.visible = bool(unique_shares)
        if unique_shares:
            if len(unique_shares) == 1:
                self.network_path_field.value = unique_shares[0]
                if self.action == "restore":
                    self._refresh_network_packages()
                else:
                    self._update_network_destination_note()
                self.network_discovery_status.value = (
                    "Se seleccionó automáticamente la única carpeta compartida encontrada."
                )
            else:
                self.network_discovery_status.value = (
                    "{} carpetas compartidas encontradas. Selecciona una o escribe otra ruta UNC."
                    .format(len(unique_shares))
                )
            if errors:
                self.network_discovery_status.value += (
                    " Algunas no se pudieron consultar; el descubrimiento o el firewall pueden impedirlo."
                )
        elif errors:
            self.network_discovery_status.value = (
                "No se pudieron listar los recursos de red. El descubrimiento de red, el firewall "
                "o los permisos pueden impedirlo. Detalle: " + "; ".join(errors[:3])
            )
        else:
            self.network_discovery_status.value = (
                "No se encontraron carpetas compartidas. El descubrimiento de red o el firewall "
                "pueden impedir que se listen; también puedes escribir la ruta UNC manualmente."
            )
        self.network_discovery_status.visible = True
        self.page.update()

    def _on_network_share_select(self, event):
        self.network_path_field.value = event.control.value
        self.network_package_dropdown.options = []
        self.network_package_dropdown.value = None
        if self.action == "restore":
            self._refresh_network_packages()
        else:
            self._update_network_destination_note()
        self.page.update()

    def _on_network_path_change(self, _event):
        self.network_package_dropdown.options = []
        self.network_package_dropdown.value = None
        self.network_package_dropdown.visible = False
        if self.action == "restore":
            self.network_package_status.value = (
                "Pulsa Intro para buscar paquetes en esta carpeta compartida."
            )
            self.network_package_status.visible = True
        else:
            self._update_network_destination_note()
        self.page.update()

    def _on_network_path_submit(self, _event):
        if self.action == "restore":
            self._refresh_network_packages()
        else:
            self._update_network_destination_note()
        self.page.update()

    def _on_network_package_select(self, event):
        package = event.control.value
        if package:
            self.network_package_status.value = "Paquete seleccionado: {}".format(package)
            self.page.update()

    def _update_network_destination_note(self, destination=None):
        base = (self.network_path_field.value or "").strip()
        if self.action == "restore":
            self.network_path_note.value = (
                "Selecciona un paquete detectado o indica su carpeta UNC y pulsa Intro para buscar."
            )
        elif not base:
            self.network_path_note.value = (
                "Indica la carpeta compartida. Se creará dentro una carpeta única "
                "Migracion_<Equipo>."
            )
        else:
            target = destination or Path(base) / self._migration_folder_name()
            self.network_path_note.value = (
                "Se creará el paquete en {}. Si ya existe, se añadirá un sufijo "
                "para no sobrescribirlo."
                .format(target)
            )

    def _refresh_network_packages(self, base=None):
        base_value = (base or self.network_path_field.value or "").strip()
        if not base_value:
            self.network_package_dropdown.options = []
            self.network_package_dropdown.value = None
            self.network_package_dropdown.visible = False
            self.network_package_status.value = (
                "Selecciona una carpeta compartida o indica una ruta UNC."
            )
            self.network_package_status.visible = (
                self.method == "network" and self.action == "restore"
            )
            return
        self.network_package_dropdown.options = []
        self.network_package_dropdown.value = None
        self.network_package_dropdown.visible = False
        self.network_package_status.value = "Buscando paquetes en la carpeta compartida…"
        self.network_package_status.visible = (
            self.method == "network" and self.action == "restore"
        )
        self.page.run_thread(self._network_package_discovery_worker, base_value)

    def _network_package_discovery_worker(self, base_value):
        error = ""
        try:
            packages = self._discover_intermediate_packages(Path(base_value))
        except (OSError, ValueError) as exc:
            packages = []
            error = str(exc)
        self._schedule_ui_task(
            self._complete_network_package_discovery,
            base_value,
            packages,
            error,
        )

    async def _complete_network_package_discovery(self, base_value, packages, error):
        if self.method != "network" or self.action != "restore":
            return
        if Path(base_value) != Path((self.network_path_field.value or "").strip()):
            return
        if error:
            self.network_package_dropdown.options = []
            self.network_package_dropdown.value = None
            self.network_package_dropdown.visible = False
            self.network_package_status.value = (
                "No se pudo revisar la carpeta compartida: " + error
            )
            self.network_package_status.visible = True
            self.page.update()
            return
        root = Path(base_value)
        previous = self.network_package_dropdown.value
        paths = [str(package) for package in packages]
        detected_paths = set(paths)
        if previous and previous not in paths:
            try:
                Path(previous).relative_to(root)
                if self._is_migration_package(previous):
                    paths.append(previous)
            except (OSError, ValueError):
                pass
        options = []
        for path in paths:
            try:
                relative = Path(path).relative_to(root)
                label = str(relative) if relative.parts else "(raíz compartida)"
            except ValueError:
                label = path
            if previous == path and path not in detected_paths:
                label += " (selección manual)"
            options.append(ft.DropdownOption(key=path, text=label))
        self.network_package_dropdown.options = options
        if previous in paths:
            self.network_package_dropdown.value = previous
        elif len(paths) == 1:
            self.network_package_dropdown.value = paths[0]
        else:
            self.network_package_dropdown.value = None
        if paths:
            self.network_package_status.value = (
                "Paquete seleccionado automáticamente."
                if len(paths) == 1 else
                "{} paquetes encontrados; selecciona el que quieras restaurar.".format(
                    len(paths)
                )
            )
        else:
            self.network_package_status.value = (
                "No se encontraron paquetes en la raíz ni en los dos primeros niveles."
            )
        self.network_package_dropdown.visible = (
            self.method == "network" and self.action == "restore" and bool(paths)
        )
        self.network_package_status.visible = (
            self.method == "network" and self.action == "restore"
        )
        self.page.update()

    def _add_manual_network_package(self, package):
        package = Path(package)
        path = str(package)
        options = list(self.network_package_dropdown.options or [])
        if not any(option.key.casefold() == path.casefold() for option in options):
            options.append(
                ft.DropdownOption(
                    key=path,
                    text="{} (selección manual)".format(package.name),
                )
            )
        self.network_package_dropdown.options = options
        self.network_package_dropdown.value = path
        self.network_package_status.value = "Paquete seleccionado manualmente."

    def refresh_volumes(self):
        try:
            volumes = detect_volumes()
            options = [
                ft.DropdownOption(
                    key=volume,
                    text=(
                        "{} (Windows detectado)".format(volume)
                        if has_windows_profile(volume) else volume
                    ),
                )
                for volume in volumes
            ]
            previous_source = self.drive_dropdown.value
            previous_intermediate = self.intermediate_drive_dropdown.value
            self.drive_dropdown.options = options
            self.intermediate_drive_dropdown.options = options
            if volumes:
                if previous_source not in volumes:
                    self.drive_dropdown.value = volumes[0]
                if previous_intermediate in volumes:
                    self.intermediate_drive_dropdown.value = previous_intermediate
                else:
                    self.intermediate_drive_dropdown.value = None
            else:
                self.drive_dropdown.value = None
                self.intermediate_drive_dropdown.value = None
                self.profile_dropdown.options = []
                self._log("No se detectaron discos conectados distintos a la unidad del sistema.")
            self.refresh_profiles()
            if self.action == "restore":
                self._refresh_intermediate_packages()
            else:
                self._suggest_intermediate_destination()
            if self.page.controls:
                self.page.update()
        except Exception as exc:
            self._log("No se pudieron detectar las unidades: " + str(exc))

    def refresh_profiles(self):
        volume = self.drive_dropdown.value
        profiles = list_profiles(volume) if volume else []
        previous_profile = self.profile_dropdown.value
        self.profile_dropdown.options = [
            ft.DropdownOption(key=name, text=name) for name in profiles
        ]
        if previous_profile in profiles:
            self.profile_dropdown.value = previous_profile
        elif len(profiles) == 1:
            self.profile_dropdown.value = profiles[0]
        else:
            self.profile_dropdown.value = None
        self._suggest_docking_destination()
        if self.page.controls:
            self.page.update()

    def _refresh_restore_users(self):
        current_user = current_user_name()
        try:
            users = list_profiles(current_profile().anchor)
        except OSError as exc:
            users = []
            self._log("No se pudieron detectar otros perfiles de usuario: " + str(exc))
        users = set(users)
        users.add(current_user)
        users = sorted(
            users,
            key=lambda name: (name.casefold() != current_user.casefold(), name.casefold()),
        )
        self.restore_user_dropdown.options = [
            ft.DropdownOption(
                key=name,
                text="{} (usuario actual)".format(name)
                if name.casefold() == current_user.casefold() else name,
            )
            for name in users
        ]
        self.restore_user_dropdown.value = current_user
        self._update_restore_target_text()
        self._update_undo_availability()

    def _on_restore_user_change(self, _event):
        self._update_restore_target_text()
        self._update_undo_availability()
        self.page.update()

    def _restore_target_profile(self):
        username = (self.restore_user_dropdown.value or "").strip()
        if not username:
            raise MigrationError("Selecciona el usuario de destino.")
        if username.casefold() == current_user_name().casefold():
            return current_profile()
        return valid_profile_path(current_profile().anchor, username)

    def _update_restore_target_text(self):
        try:
            profile = self._restore_target_profile()
            message = "Carpeta de destino: {}".format(profile)
        except (MigrationError, OSError):
            message = "Carpeta de destino: perfil no disponible"
        for control in self.restore_controls.controls:
            if isinstance(control, ft.Text) and control.value.startswith("Carpeta de destino:"):
                control.value = message
                break

    def _update_undo_availability(self):
        undo_button = getattr(self, "undo_button", None)
        if undo_button is None:
            return
        if getattr(self, "restore_user_dropdown", None) is None:
            undo_button.visible = False
            undo_button.disabled = getattr(self, "running", False)
            return
        try:
            profile = self._restore_target_profile()
            transaction = latest_transaction(profile)
        except (MigrationError, OSError, ValueError) as exc:
            transaction = None
            page = getattr(self, "page", None)
            if page is not None and getattr(page, "controls", None):
                self._log("No se pudo leer el registro de deshacer: " + str(exc))
        undo_button.visible = (
            getattr(self, "action", None) == "restore"
            and not getattr(self, "running", False)
            and transaction is not None
        )
        undo_button.disabled = getattr(self, "running", False)

    @staticmethod
    def _is_migration_package(path):
        package = Path(_strip_windows_long_path(path))
        scripts = package / "06_Scripts_Windows11"
        try:
            return (
                stat.S_ISDIR(os.stat(_windows_long_path(package)).st_mode)
                and stat.S_ISDIR(os.stat(_windows_long_path(scripts)).st_mode)
                and stat.S_ISREG(os.stat(
                    _windows_long_path(scripts / "Restaurar_Windows11.ps1")
                ).st_mode)
                and stat.S_ISREG(os.stat(
                    _windows_long_path(scripts / "restauracion_config.json")
                ).st_mode)
            )
        except OSError:
            return False

    @staticmethod
    def _safe_path_component(value):
        forbidden = '<>:"/\\|?*'
        cleaned = "".join("_" if char in forbidden else char for char in str(value))
        return cleaned.strip(" .") or "Equipo"

    def _migration_folder_name(self):
        computer = self._safe_path_component(platform.node() or "Equipo")
        return "Migracion_" + computer

    def _unique_docking_destination(self, profile_name):
        computer = self._safe_path_component(platform.node() or "Equipo")
        profile = self._safe_path_component(profile_name)
        base = Path(current_profile().anchor)
        folder_name = "Migracion_{}_{}".format(computer, profile)
        candidate = base / folder_name
        suffix = 2
        while candidate.exists():
            candidate = base / "{}_{}".format(folder_name, suffix)
            suffix += 1
        return candidate

    def _suggest_docking_destination(self):
        profile_name = self.profile_dropdown.value
        current_value = (self.docking_destination_field.value or "").strip()
        if not profile_name:
            if not current_value or current_value == self._docking_default_destination:
                self.docking_destination_field.value = ""
                self._docking_default_destination = ""
            self._update_docking_destination_note()
            return
        if current_value and current_value != self._docking_default_destination:
            self._update_docking_destination_note()
            return
        suggested = str(self._unique_docking_destination(profile_name))
        self.docking_destination_field.value = suggested
        self._docking_default_destination = suggested
        self._update_docking_destination_note()

    def _update_docking_destination_note(self):
        destination = (self.docking_destination_field.value or "").strip()
        if self.action == "restore":
            self.docking_destination_note.value = (
                "Se restaurará el paquete seleccionado en el perfil de destino; "
                "puedes cambiarlo con Examinar."
            )
            return
        if destination:
            report_directory = Path(destination) / "00_Informe_Equipo"
            self.docking_destination_note.value = (
                "Paquete: {} | Informes: {}.".format(destination, report_directory)
            )
        else:
            self.docking_destination_note.value = (
                "Al elegir un perfil se propondrá una carpeta en la raíz del Windows actual. "
                "Los informes quedan dentro de esa carpeta, en 00_Informe_Equipo."
            )

    def _unique_package_directory(self, base):
        base = Path(base)
        folder_name = self._migration_folder_name()
        candidate = base / folder_name
        if not candidate.exists():
            return candidate
        username = self._safe_path_component(current_user_name())
        candidate = base / (folder_name + "_" + username)
        suffix = 2
        while candidate.exists():
            candidate = base / (folder_name + "_" + username + "_" + str(suffix))
            suffix += 1
        return candidate

    def _docking_package_search_root(self):
        system_root = Path(current_profile()).anchor or Path.home().anchor
        return Path(system_root)

    def _discover_docking_packages(self, root):
        root = Path(root)
        packages = []
        scan_errors = []
        self._docking_package_scan_error = ""
        try:
            children = list(Path(_windows_long_path(root)).iterdir())
        except OSError as exc:
            self._docking_package_scan_error = str(exc)
            self._log("No se pudo buscar paquetes Docking en {}: {}".format(root, exc))
            return packages

        for entry in children:
            candidate = Path(_strip_windows_long_path(entry))
            if not candidate.name.casefold().startswith("migracion_"):
                continue
            try:
                details = os.lstat(_windows_long_path(candidate))
                if getattr(details, "st_file_attributes", 0) & 0x400:
                    continue
                if (
                    stat.S_ISDIR(details.st_mode)
                    and self._is_migration_package(candidate)
                ):
                    packages.append(candidate)
            except OSError as exc:
                if len(scan_errors) < 3:
                    scan_errors.append("{} ({})".format(candidate, exc))
        if scan_errors:
            self._log(
                "AVISO: búsqueda de paquetes Docking omitió rutas inaccesibles. "
                "Ejemplos: " + "; ".join(scan_errors)
            )
        return sorted(packages, key=lambda package: str(package).casefold())

    def _refresh_docking_packages(self):
        root = self._docking_package_search_root()
        packages = self._discover_docking_packages(root)
        current_value = (self.docking_destination_field.value or "").strip()
        previous = self.docking_package_dropdown.value
        for value in (current_value, previous):
            if value and self._is_migration_package(value):
                if value.casefold() not in {str(path).casefold() for path in packages}:
                    packages.append(Path(value))
        packages.sort(key=lambda package: str(package).casefold())
        paths = [str(package) for package in packages]
        selected = next(
            (
                path for value in (previous, current_value)
                for path in paths if value and path.casefold() == value.casefold()
            ),
            None,
        )
        if selected is None and len(paths) == 1:
            selected = paths[0]

        self.docking_package_dropdown.options = [
            ft.DropdownOption(
                key=path,
                text="{} — {}".format(Path(path).name, path),
            )
            for path in paths
        ]
        self.docking_package_dropdown.value = selected
        self.docking_destination_field.value = selected or ""
        self._docking_default_destination = ""
        if selected:
            self.docking_package_status.value = (
                "Paquete seleccionado automáticamente."
                if len(paths) == 1 else
                "Se encontraron {} paquetes; puedes elegir otra copia si corresponde.".format(
                    len(paths)
                )
            )
        elif paths:
            self.docking_package_status.value = (
                "Se encontraron {} paquetes. Selecciona uno antes de restaurar.".format(len(paths))
            )
        elif self._docking_package_scan_error:
            self.docking_package_status.value = (
                "No se pudo revisar {}: {}. Usa Examinar para seleccionar el paquete."
                .format(root, self._docking_package_scan_error)
            )
        else:
            self.docking_package_status.value = (
                "No se encontraron paquetes Migracion_* en {}. Usa Examinar para elegir otro."
                .format(root)
            )
        self._update_docking_destination_note()

    def _on_docking_package_change(self, event):
        package = event.control.value
        if package:
            self.docking_destination_field.value = package
            self._docking_default_destination = ""
            self._update_docking_destination_note()
            self.page.update()

    def _add_manual_docking_package(self, package):
        package = Path(package)
        path = str(package)
        options = list(self.docking_package_dropdown.options or [])
        if not any(option.key.casefold() == path.casefold() for option in options):
            options.append(
                ft.DropdownOption(
                    key=path,
                    text="{} — {} (selección manual)".format(package.name, path),
                )
            )
        self.docking_package_dropdown.options = options
        self.docking_package_dropdown.value = path
        self.docking_destination_field.value = path
        self._docking_default_destination = ""
        self.docking_package_status.value = "Paquete seleccionado manualmente."

    def _suggest_intermediate_destination(self):
        volume = self.intermediate_drive_dropdown.value
        current_value = (self.intermediate_destination_field.value or "").strip()
        if not volume:
            if not current_value or current_value == self._intermediate_default_destination:
                self.intermediate_destination_field.value = ""
                self._intermediate_default_destination = ""
            return
        if current_value and current_value != self._intermediate_default_destination:
            return
        suggested = str(self._unique_package_directory(volume))
        self.intermediate_destination_field.value = suggested
        self._intermediate_default_destination = suggested

    def _discover_intermediate_packages(self, volume):
        root = Path(volume)
        candidates = [root]
        scan_errors = []

        def record_scan_error(path, error):
            if len(scan_errors) < 3:
                scan_errors.append("{} ({})".format(path, error))

        def child_directories(directory):
            try:
                entries = Path(_windows_long_path(directory)).iterdir()
                children = [
                    Path(_strip_windows_long_path(entry))
                    for entry in entries
                ]
            except OSError as exc:
                record_scan_error(directory, exc)
                return []
            directories = []
            for child in children:
                try:
                    details = os.lstat(_windows_long_path(child))
                    if getattr(details, "st_file_attributes", 0) & 0x400:
                        record_scan_error(child, "punto de reanálisis omitido")
                    elif stat.S_ISDIR(details.st_mode):
                        directories.append(child)
                except OSError as exc:
                    record_scan_error(child, exc)
            return directories

        for first_level in child_directories(root):
            candidates.append(first_level)
            if first_level.name.casefold().startswith("migracion_"):
                continue
            candidates.extend(child_directories(first_level))

        packages = []
        seen = set()
        for candidate in candidates:
            try:
                key = str(candidate.resolve()).casefold()
            except OSError as exc:
                record_scan_error(candidate, exc)
                key = str(candidate).casefold()
            if key in seen:
                continue
            seen.add(key)
            try:
                if self._is_migration_package(candidate):
                    packages.append(candidate)
            except OSError as exc:
                record_scan_error(candidate, exc)
        if scan_errors:
            self._log(
                "AVISO: búsqueda de paquetes omitió rutas inaccesibles o cambiantes. "
                "Ejemplos: " + "; ".join(scan_errors)
            )
        return sorted(
            packages,
            key=lambda package: (
                len(package.relative_to(root).parts),
                str(package.relative_to(root)).casefold(),
            ),
        )

    def _refresh_intermediate_packages(self):
        volume = self.intermediate_drive_dropdown.value
        if not volume:
            self.intermediate_package_dropdown.options = []
            self.intermediate_package_dropdown.value = None
            self.intermediate_package_status.value = "Selecciona una unidad para buscar paquetes."
            return
        previous = self.intermediate_package_dropdown.value
        packages = self._discover_intermediate_packages(volume)
        paths = [str(package) for package in packages]
        detected_paths = set(paths)
        if previous and previous not in paths:
            try:
                Path(previous).relative_to(Path(volume))
                if self._is_migration_package(previous):
                    paths.append(previous)
            except ValueError:
                pass
        options = []
        for path in paths:
            relative = Path(path).relative_to(Path(volume))
            label = str(relative) if relative.parts else "(raíz de la unidad)"
            if previous == path and path not in detected_paths:
                label += " (selección manual)"
            options.append(ft.DropdownOption(key=path, text=label))
        self.intermediate_package_dropdown.options = options
        if previous in paths:
            self.intermediate_package_dropdown.value = previous
        elif len(paths) == 1:
            self.intermediate_package_dropdown.value = paths[0]
        else:
            self.intermediate_package_dropdown.value = None
        if paths:
            self.intermediate_package_status.value = (
                "{} paquete(s) válido(s) encontrados. Selecciona uno o examina otra carpeta."
                .format(len(paths))
            )
        else:
            self.intermediate_package_status.value = (
                "No se encontraron paquetes en la raíz ni en los dos primeros niveles."
            )

    def _add_manual_intermediate_package(self, package):
        package = Path(package)
        path = str(package)
        options = list(self.intermediate_package_dropdown.options or [])
        if not any(option.key == path for option in options):
            options.append(
                ft.DropdownOption(
                    key=path,
                    text="{} (selección manual)".format(package.name),
                )
            )
        self.intermediate_package_dropdown.options = options
        self.intermediate_package_dropdown.value = path
        self.intermediate_package_status.value = "Paquete seleccionado manualmente."

    async def _browse_directory(self, _event):
        selected = await self.file_picker.get_directory_path(
            dialog_title="Seleccione una carpeta",
        )
        if selected:
            if self.method == "docking":
                if (
                    self.action == "restore"
                    and not self._is_migration_package(selected)
                ):
                    self._show_error(
                        "La carpeta elegida no es un paquete completo: debe contener "
                        "06_Scripts_Windows11\\Restaurar_Windows11.ps1 y restauracion_config.json.",
                    )
                    return
                if self.action == "restore":
                    self._add_manual_docking_package(selected)
                else:
                    self.docking_destination_field.value = selected
                    self._docking_default_destination = ""
                self._update_docking_destination_note()
            elif self.method == "intermediate":
                if self.action == "restore":
                    if not self._is_migration_package(selected):
                        self._show_error(
                            "La carpeta elegida no es un paquete completo: debe contener "
                            "06_Scripts_Windows11\\Restaurar_Windows11.ps1 y restauracion_config.json.",
                        )
                        return
                    self._add_manual_intermediate_package(selected)
                else:
                    self.intermediate_destination_field.value = selected
                    self._intermediate_default_destination = ""
            elif self.method == "network":
                if self.action == "restore" and self._is_migration_package(selected):
                    self._add_manual_network_package(selected)
                else:
                    self.network_path_field.value = selected
                    self.network_package_dropdown.options = []
                    self.network_package_dropdown.value = None
                    if self.action == "restore":
                        self._refresh_network_packages(selected)
                    else:
                        self._update_network_destination_note()
            self.page.update()

    def _on_export_pfx_change(self, _event):
        self._update_export_availability()
        self.page.update()

    def _on_export_availability_change(self, _event):
        self._update_export_availability()
        self.page.update()

    def _update_export_availability(self):
        available = self.method in {"intermediate", "network"} and self.action == "backup"
        self.export_pfx.visible = available and bool(self.block_checks["outlook"].value)
        self.pfx_password.visible = self.export_pfx.visible and bool(self.export_pfx.value)

    async def _on_start(self, _event):
        if self.running:
            return
        if self.method is None:
            self._show_error("Selecciona primero el método de trabajo.")
        elif self.action == "restore":
            self._start_restore()
        else:
            self._start_backup()

    def _start_backup(self, previous_summary=None):
        self.tracer.clear_issues()
        validation_token = self.tracer.begin_step(
            "Validación de parámetros de extracción",
            operation="_start_backup",
        )
        try:
            if self.method == "docking":
                destination = (self.docking_destination_field.value or "").strip()
                if not destination:
                    raise MigrationError("Indica la carpeta destino del paquete.")
                volume = self.drive_dropdown.value
                profile_name = self.profile_dropdown.value
                profile_path = valid_profile_path(
                    volume, profile_name, self._log, tracer=self.tracer,
                )
                source_root = Path(volume)
                offline = True
                if (
                    not destination
                    or (
                        destination == self._docking_default_destination
                        and Path(destination).exists()
                    )
                ):
                    destination = str(self._unique_docking_destination(profile_name))
                    self.docking_destination_field.value = destination
                    self._docking_default_destination = destination
                    self._update_docking_destination_note()
                    self.page.update()
                if not is_admin():
                    self._log(
                        "AVISO: permisos de administrador recomendados para leer NTUSER.DAT.",
                    )
            elif self.method == "intermediate":
                volume = self.intermediate_drive_dropdown.value
                if not volume:
                    raise MigrationError("Selecciona la unidad intermedia.")
                destination = (self.intermediate_destination_field.value or "").strip()
                if (
                    not destination
                    or (
                        destination == self._intermediate_default_destination
                        and Path(destination).exists()
                    )
                ):
                    destination = str(self._unique_package_directory(volume))
                    self.intermediate_destination_field.value = destination
                    self._intermediate_default_destination = destination
                    self.page.update()
                profile_path = current_profile()
                profile_name = current_user_name()
                source_root = Path(profile_path.anchor)
                offline = False
            else:
                base = (self.network_path_field.value or "").strip()
                if not base:
                    raise MigrationError("Indica la ruta UNC de la carpeta compartida.")
                unc_components = [part for part in base.split("\\") if part]
                if not base.startswith("\\\\") or len(unc_components) < 2:
                    raise MigrationError(
                        "La ruta de red debe tener formato UNC, por ejemplo \\\\equipo\\recurso."
                    )
                destination = str(self._unique_package_directory(base))
                self._update_network_destination_note(destination)
                self.page.update()
                profile_path = current_profile()
                profile_name = current_user_name()
                source_root = Path(profile_path.anchor)
                offline = False
            validate_destination(destination)
            blocks = {key: bool(control.value) for key, control in self.block_checks.items()}
            selected_appdata = [
                relative
                for relative, checkbox in getattr(
                    self, "appdata_extra_folder_checks", {},
                ).items()
                if checkbox.value
            ]
            if selected_appdata and not blocks.get("appdata"):
                raise MigrationError(
                    "Activa «AppData y marcadores» para copiar las carpetas adicionales seleccionadas."
                )
            blocks["appdata_extra"] = selected_appdata
            cert_password = ""
            if self.export_pfx.value and self.export_pfx.visible:
                cert_password = self.pfx_password.value
                if not cert_password:
                    raise MigrationError("Escribe una contraseña para cifrar los certificados PFX.")
        except (AttributeError, MigrationError, OSError) as exc:
            self.tracer.end_step(
                validation_token, "error", str(exc), error=exc,
            )
            self._show_error(str(exc))
            return

        self.tracer.end_step(validation_token, detail="Parámetros de extracción válidos.")
        if self.method == "intermediate":
            self._log("Paquete de extracción: " + destination)
        elif self.method == "network":
            self._log("Paquete de extracción: " + destination)
        params = (
            source_root,
            profile_path,
            profile_name,
            destination,
            offline,
            blocks,
            cert_password,
        )
        self._begin("Generando informe y copiando datos…")
        self._active_operation = "backup"
        self.page.run_thread(self._backup_worker, *params, previous_summary)

    def _open_report_dialog(self, _event=None):
        self.report_source_group = ft.RadioGroup(
            value="current",
            on_change=self._on_report_source_change,
            content=ft.Column(
                controls=[
                    ft.Radio(
                        value="current",
                        label="Este PC (Windows iniciado y conectado)",
                    ),
                    ft.Radio(
                        value="offline",
                        label="Disco conectado con una instalación de Windows (Docking)",
                    ),
                ],
                spacing=4,
            ),
        )
        self.report_drive_dropdown = ft.Dropdown(
            label="Disco Windows",
            options=[],
            on_select=self._on_report_drive_change,
            expand=True,
        )
        self.report_profile_dropdown = ft.Dropdown(
            label="Perfil de usuario",
            options=[],
            expand=True,
        )
        self.report_offline_note = ft.Text(
            "El informe leerá el Windows y perfil seleccionados sin copiar datos.",
            size=12,
            color=ft.Colors.BLUE_GREY_600,
        )
        self.report_offline_controls = ft.Column(
            controls=[
                self.report_drive_dropdown,
                self.report_profile_dropdown,
                self.report_offline_note,
            ],
            spacing=8,
            visible=False,
        )
        self._refresh_report_drives()
        self.page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text("Generar informe"),
                content=ft.Container(
                    content=ft.Column(
                        controls=[
                            ft.Text(
                                "Elige el equipo que se analizará. El informe incluirá "
                                "inventario del sistema, perfiles y limitaciones detectadas; "
                                "esta acción no copia ni restaura archivos.",
                                selectable=True,
                            ),
                            self.report_source_group,
                            self.report_offline_controls,
                        ],
                        tight=True,
                        spacing=12,
                    ),
                    width=560,
                ),
                actions=[
                    ft.TextButton(
                        content="Cancelar",
                        on_click=lambda _: self.page.pop_dialog(),
                    ),
                    ft.FilledButton(
                        content="Elegir carpeta y generar",
                        icon=ft.Icons.FOLDER_OPEN,
                        on_click=self._start_report_only,
                    ),
                ],
                actions_alignment=ft.MainAxisAlignment.END,
            )
        )

    def _refresh_report_drives(self):
        try:
            volumes = detect_volumes()
        except OSError as exc:
            volumes = []
            self.report_offline_note.value = (
                "No se pudieron detectar discos: {}".format(exc)
            )
        self.report_drive_dropdown.options = [
            ft.DropdownOption(
                key=volume,
                text=(
                    "{} (Windows detectado)".format(volume)
                    if has_windows_profile(volume) else volume
                ),
            )
            for volume in volumes
        ]
        if self.report_drive_dropdown.value not in volumes:
            self.report_drive_dropdown.value = volumes[0] if volumes else None
        self._refresh_report_profiles()

    def _refresh_report_profiles(self):
        volume = self.report_drive_dropdown.value
        try:
            profiles = list_profiles(volume) if volume else []
        except OSError as exc:
            profiles = []
            self.report_offline_note.value = (
                "No se pudieron leer los perfiles de {}: {}".format(volume, exc)
            )
        self.report_profile_dropdown.options = [
            ft.DropdownOption(key=name, text=name) for name in profiles
        ]
        if self.report_profile_dropdown.value not in profiles:
            self.report_profile_dropdown.value = (
                profiles[0] if len(profiles) == 1 else None
            )
        if not profiles and not self.report_offline_note.value.startswith("No se pudieron"):
            self.report_offline_note.value = (
                "No se encontraron perfiles de usuario en el disco seleccionado."
                if volume else "Conecta un disco con Users o Usuarios para usar el modo Docking."
            )

    def _on_report_source_change(self, event):
        offline = event.control.value == "offline"
        self.report_offline_controls.visible = offline
        self.page.update()

    def _on_report_drive_change(self, _event):
        self._refresh_report_profiles()
        self.page.update()

    async def _start_report_only(self, _event=None):
        if self.running:
            return
        try:
            if self.report_source_group.value == "offline":
                volume = (self.report_drive_dropdown.value or "").strip()
                profile_name = (self.report_profile_dropdown.value or "").strip()
                if not volume or not profile_name:
                    raise MigrationError(
                        "Selecciona un disco Windows y un perfil de usuario."
                    )
                profile_path = valid_profile_path(
                    volume, profile_name, self._log, tracer=self.tracer,
                )
                source_root = Path(volume)
                offline = True
            else:
                profile_path = current_profile()
                profile_name = current_user_name()
                source_root = Path(profile_path.anchor)
                offline = False
        except (MigrationError, OSError) as exc:
            self._show_error(str(exc))
            return

        self.page.pop_dialog()
        try:
            selected_directory = await self.file_picker.get_directory_path(
                dialog_title="Seleccione dónde guardar el informe",
            )
        except Exception as exc:
            self._show_error("No se pudo elegir la carpeta del informe: " + str(exc))
            return
        if not selected_directory:
            return

        report_parent = Path(selected_directory)
        report_name = "Informe_{}_{}".format(
            self._safe_path_component(platform.node() or "Equipo"),
            time.strftime("%Y%m%d_%H%M%S"),
        )
        report_dir = report_parent / report_name
        suffix = 2
        while report_dir.exists():
            report_dir = report_parent / "{}_{}".format(report_name, suffix)
            suffix += 1

        self.tracer.clear_issues()
        self._begin("Generando informe…")
        self._active_operation = "report"
        self.page.run_thread(
            self._report_worker,
            source_root,
            profile_path,
            profile_name,
            offline,
            report_dir,
        )

    def _report_worker(
        self, source_root, profile_path, profile_name, offline, report_dir,
    ):
        try:
            engine = MigrationEngine(
                source_root,
                profile_path,
                profile_name,
                report_dir,
                offline,
                {},
                "",
                self._log,
                self._transfer_progress,
                self.cancel_event,
                tracer=self.tracer,
                status_callback=self._step_progress,
            )
            engine.generate_report_only(report_dir)
            summary = {
                "estado": "Completado",
                "operacion": "report",
                "origen": str(source_root),
                "destino": str(report_dir),
                "bloques": [{
                    "bloque": "Informe del equipo",
                    "estado": "Completado",
                    "detalle": "Inventario guardado sin copiar datos.",
                }],
                "fallos": [],
                "avisos": [],
                "informe_html": str(report_dir / "INFORME_PC.html"),
                "informe_txt": str(report_dir / "INFORME_PC.txt"),
                "informe_json": str(report_dir / "INFORME_PC.json"),
                "recomendacion_general": "Revise el informe y sus limitaciones.",
            }
        except Exception as exc:
            issue = self.tracer.record_issue(
                "error",
                str(exc),
                step="Generación de informe independiente",
                path=report_dir,
                error=exc,
            )
            summary = self._fatal_summary(
                str(source_root),
                str(report_dir),
                str(exc),
                "Comprueba el disco, los permisos y la carpeta de destino del informe.",
            )
            summary["operacion"] = "report"
            summary["fallos"][0]["causa_probable"] = issue["causa_probable"]
            summary["fallos"][0]["accion_sugerida"] = issue["accion_sugerida"]
            try:
                self.tracer.write_diagnostics()
            except OSError as diagnostic_error:
                self._log(
                    "AVISO: no se pudo guardar el diagnóstico: {}".format(
                        diagnostic_error,
                    )
                )
        summary.update(self.tracer.output_paths())
        self._finish(summary)

    def _start_restore(self):
        self.tracer.clear_issues()
        validation_token = self.tracer.begin_step(
            "Validación de parámetros de restauración",
            operation="_start_restore",
        )
        try:
            if self.method == "intermediate":
                package_value = self.intermediate_package_dropdown.value
                if not package_value:
                    raise MigrationError("Selecciona un paquete detectado o examina otra carpeta.")
            elif self.method == "docking":
                package_value = self.docking_destination_field.value
                if not package_value:
                    raise MigrationError("Selecciona la carpeta del paquete que quieres restaurar.")
            elif self.method == "network":
                package_selector = getattr(self, "network_package_dropdown", None)
                selected_package = getattr(package_selector, "value", None)
                package_options = getattr(package_selector, "options", [])
                if not selected_package and package_options:
                    raise MigrationError(
                        "Selecciona uno de los paquetes encontrados en la carpeta compartida."
                    )
                package_value = selected_package or self.network_path_field.value
            else:
                raise MigrationError("La restauración está disponible para unidad intermedia o red.")
            package = Path((package_value or "").strip())
            if not package.is_absolute() or not package.is_dir():
                raise MigrationError("Selecciona una carpeta de paquete existente y con ruta absoluta.")
            if not self._is_migration_package(package):
                raise MigrationError(
                    "La carpeta elegida no es un paquete completo: falta el script de restauración "
                    "o restauracion_config.json.",
                )
            config_path = package / "06_Scripts_Windows11" / "restauracion_config.json"
            try:
                with config_path.open("r", encoding="utf-8-sig") as config_file:
                    config = json.load(config_file)
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise MigrationError(
                    "No se pudo leer la configuración del paquete de restauración: {}".format(exc)
                ) from exc
            if not isinstance(config, dict):
                raise MigrationError("La configuración del paquete de restauración no es válida.")
            browser_data = config.get("navegadores")
            if browser_data is None:
                browser_data = {}
            if not isinstance(browser_data, dict):
                raise MigrationError("La lista de perfiles de navegador del paquete no es válida.")
            if not self.restore_confirmation.value:
                raise MigrationError("Marca la confirmación antes de restaurar en este equipo.")
            target_profile = self._restore_target_profile()
            self._cleanup_target_profile = target_profile
            self._cleanup_target_package = package
        except (AttributeError, MigrationError, OSError) as exc:
            self.tracer.end_step(
                validation_token, "error", str(exc), error=exc,
            )
            self._show_error(str(exc))
            return

        self.tracer.end_step(validation_token, detail="Parámetros de restauración válidos.")
        self._restore_transfer_materials = {
            "documentos": [],
            "importaciones_navegador": [],
            "avisos": [],
        }
        transaction_id = uuid.uuid4().hex
        self._active_transaction = {
            "id": transaction_id,
            "profile": target_profile,
            "directory": target_profile / "AppData" / "Local" / "MigracionWindows11"
            / "Transacciones" / transaction_id,
        }
        self._begin("Restaurando el paquete en {}…".format(target_profile.name))
        self._active_operation = "restore"
        self.page.run_thread(
            self._restore_worker,
            package,
            target_profile,
            transaction_id,
        )

    def _restore_materials_controls(self):
        materials = getattr(self, "_restore_transfer_materials", {})
        controls = []
        documents = materials.get("documentos", [])
        if documents:
            controls.append(
                ft.Text("CORREO Y FICHA DE EQUIPO/RED", weight=ft.FontWeight.BOLD)
            )
            for document in documents:
                controls.extend([
                    ft.Text(
                        "{} — {}".format(
                            document.get("categoria", "Documento"),
                            document.get("ruta", ""),
                        ),
                        weight=ft.FontWeight.BOLD,
                        selectable=True,
                    ),
                    ft.Text(
                        document.get("contenido", ""),
                        selectable=True,
                        size=12,
                    ),
                ])
                if document.get("aviso"):
                    controls.append(
                        ft.Text(document["aviso"], color=ft.Colors.BLUE_GREY_700)
                    )
        imports = materials.get("importaciones_navegador", [])
        if imports:
            controls.append(
                ft.Text("IMPORTACIONES DE NAVEGADOR PREPARADAS", weight=ft.FontWeight.BOLD)
            )
            for item in imports:
                browser = item.get("navegador") or "navegador por identificar"
                if browser == "Firefox" and item.get("tipo") == "marcadores":
                    instruction = (
                        "Abra Firefox y use Ctrl+Shift+O > "
                        "Importar y respaldar > Importar marcadores desde HTML."
                    )
                elif item.get("tipo") == "contraseñas":
                    instruction = (
                        "El CSV permanece en el paquete. Abre la pantalla indicada y "
                        "elige Importar desde archivo/CSV en el gestor del navegador. "
                        "Después de verificarlo, elimina el CSV de forma segura."
                    )
                elif item.get("navegador") == "Chrome":
                    instruction = (
                        "En chrome://bookmarks/, abre el menú y elige Importar marcadores "
                        "desde HTML."
                    )
                elif item.get("navegador") == "Edge":
                    instruction = (
                        "En edge://favorites/, abre el menú y elige Importar favoritos."
                    )
                elif item.get("navegador") == "Brave":
                    instruction = (
                        "En brave://bookmarks/, abre el menú y elige Importar marcadores."
                    )
                else:
                    instruction = (
                        "El archivo permanece en la carpeta de traspaso; "
                        "confirme Importar desde HTML en el gestor de marcadores."
                    )
                controls.append(
                    ft.Text(
                        "{} — {} — {}\n{}".format(
                            browser,
                            item.get("tipo", ""),
                            item.get("ruta", ""),
                            "Pantalla: {}\n".format(
                                item.get("pagina") or "asociar el navegador manualmente"
                            ) + instruction,
                        ),
                        selectable=True,
                        size=12,
                    )
                )
        warnings = materials.get("avisos", [])
        if warnings:
            controls.append(
                ft.Text("AVISOS DE LECTURA", weight=ft.FontWeight.BOLD)
            )
            controls.extend(
                ft.Text(warning, selectable=True, size=12)
                for warning in warnings
            )
        return controls

    def _begin(self, message):
        try:
            self._ui_loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        self.cancel_event.clear()
        self.running = True
        self._operation_started_at = time.monotonic()
        self._estimated_total_seconds = None
        self._remaining_at_update = None
        self._remaining_updated_at = None
        self._elapsed_at_update = (
            None if message.casefold().startswith("generando informe") else 0
        )
        self._progress_clock_id += 1
        progress_clock_id = self._progress_clock_id
        self.start_button.disabled = True
        self.cancel_button.visible = True
        self.cancel_button.disabled = False
        self.undo_button.disabled = True
        if hasattr(self, "cleanup_button"):
            self.cleanup_button.disabled = True
        if hasattr(self, "generate_report_button"):
            self.generate_report_button.disabled = True
        self.progress_region.visible = True
        self.progress_card.visible = True
        self.progress.visible = True
        self.progress.value = None
        self.transfer_time_text.visible = True
        self.status_text.value = message
        self._render_progress_clock(update=False)
        self._log(message)
        self.page.update()
        self.page.run_task(self._progress_clock, progress_clock_id)

    def _backup_worker(
        self, source_root, profile_path, profile_name, destination,
        offline, blocks, cert_password, previous_summary=None,
    ):
        engine = None
        try:
            engine = MigrationEngine(
                source_root,
                profile_path,
                profile_name,
                destination,
                offline,
                blocks,
                cert_password,
                self._log,
                self._transfer_progress,
                self.cancel_event,
                tracer=self.tracer,
                status_callback=self._step_progress,
            )
            summary = engine.execute()
            summary["operacion"] = "backup"
            if self.cancel_event.is_set():
                summary["estado"] = "Cancelado"
        except Exception as exc:
            issue = self.tracer.record_issue(
                "error",
                str(exc),
                step="Worker de extracción",
                path=destination,
                error=exc,
            )
            summary = self._fatal_summary(
                str(source_root), destination, str(exc),
                "Comprueba las rutas, los permisos y el espacio disponible. El informe debe "
                "poder guardarse antes de empezar cualquier copia.",
            )
            summary["causa_probable"] = issue["causa_probable"]
            summary["accion_sugerida"] = issue["accion_sugerida"]
            summary["fallos"][0]["causa_probable"] = issue["causa_probable"]
            summary["fallos"][0]["accion_sugerida"] = issue["accion_sugerida"]
            try:
                self.tracer.write_diagnostics()
            except OSError as diagnostic_error:
                self._log(
                    "AVISO: no se pudo guardar el diagnóstico: {}".format(diagnostic_error)
                )
        if previous_summary is not None:
            summary = self._merge_retry_summary(previous_summary, summary)
            if engine is not None and engine.tracer.report_dir is not None:
                try:
                    engine._write_summary(summary, engine.tracer.report_dir)
                except OSError as exc:
                    self._log("AVISO: no se pudo actualizar el resumen del reintento: " + str(exc))
        summary.update(self.tracer.output_paths())
        self._finish(summary)

    @staticmethod
    def _merge_retry_summary(previous_summary, current_summary):
        previous_blocks = copy.deepcopy(previous_summary.get("bloques", []))
        current_blocks = copy.deepcopy(current_summary.get("bloques", []))
        retry_keys = {
            block.get("clave")
            for block in previous_blocks
            if block.get("estado") == "Fallido" and block.get("clave")
        }
        current_by_identity = {
            block.get("clave") or "label:" + block.get("bloque", ""): block
            for block in current_blocks
        }
        merged_blocks = []
        seen = set()
        for previous in previous_blocks:
            identity = previous.get("clave") or "label:" + previous.get("bloque", "")
            current = current_by_identity.get(identity)
            if previous.get("clave") in retry_keys or previous.get("estado") == "Fallido":
                merged = current or previous
            elif previous.get("estado") in {"Completado", "Completado con avisos", "Omitido"}:
                merged = previous
            else:
                merged = current or previous
            merged_blocks.append(merged)
            seen.add(identity)
        for current in current_blocks:
            identity = current.get("clave") or "label:" + current.get("bloque", "")
            if identity not in seen:
                merged_blocks.append(current)
                seen.add(identity)

        current_block_states = {
            block.get("bloque"): block.get("estado") for block in current_blocks
        }
        current_failures = copy.deepcopy(current_summary.get("fallos", []))
        current_failure_names = {failure.get("bloque") for failure in current_failures}
        merged_failures = [
            failure for failure in copy.deepcopy(previous_summary.get("fallos", []))
            if current_block_states.get(failure.get("bloque")) in (
                None, "Fallido", "Cancelado", "Omitido",
            )
            and failure.get("bloque") not in current_failure_names
        ]
        merged_failures.extend(current_failures)

        merged = copy.deepcopy(current_summary)
        merged["bloques"] = merged_blocks
        merged["fallos"] = merged_failures
        merged["avisos"] = list(dict.fromkeys(
            previous_summary.get("avisos", []) + current_summary.get("avisos", [])
        ))
        if merged_failures:
            merged["estado"] = "Fallido"
            failed_names = sorted({
                failure.get("bloque", "bloque sin nombre")
                for failure in merged_failures
            })
            merged["recomendacion_general"] = (
                "Quedan bloques fallidos: {}. Reintente únicamente esos bloques y "
                "conserve los archivos ya copiados.".format(", ".join(failed_names))
            )
        elif any(block.get("estado") == "Cancelado" for block in merged_blocks):
            merged["estado"] = "Cancelado"
        else:
            merged["estado"] = "Completado"
        return merged

    def _confirm_browser_process_termination(self, browser_names):
        if getattr(self, "page", None) is None:
            self._log(
                "AVISO: no se pudo mostrar la confirmación de cierre forzado. "
                "Se omitirán los perfiles del navegador."
            )
            return False
        response_ready = threading.Event()
        response = {"force_close": False}
        try:
            self._schedule_ui_task(
                self._show_browser_force_close_dialog,
                browser_names,
                response,
                response_ready,
            )
        except RuntimeError as exc:
            self._log(
                "AVISO: no se pudo mostrar la confirmación de cierre forzado: {}. "
                "Se omitirán los perfiles del navegador.".format(exc)
            )
            return False
        if not response_ready.wait(timeout=300):
            self._log(
                "AVISO: no se recibió respuesta para cerrar los navegadores. "
                "Se omitirán sus perfiles y no se forzará el cierre."
            )
            return False
        return response["force_close"]

    async def _show_browser_force_close_dialog(
        self, browser_names, response, response_ready,
    ):
        browser_labels = {
            "chrome": "Google Chrome",
            "msedge": "Microsoft Edge",
            "brave": "Brave",
            "firefox": "Firefox",
        }
        display_names = ", ".join(
            browser_labels.get(name.strip().casefold(), name.strip())
            for name in browser_names.split(",")
            if name.strip()
        ) or "procesos de navegador"

        def finish(force_close):
            response["force_close"] = force_close
            response_ready.set()
            self.page.pop_dialog()

        self.page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text("Navegadores todavía abiertos"),
                content=ft.Text(
                    "Chrome, Edge, Brave o Firefox siguen ejecutándose: {}.\n\n"
                    "La aplicación intentó cerrarlos normalmente y esperó 15 segundos. "
                    "Forzar el cierre puede perder sesiones o datos no guardados. "
                    "¿Quieres cerrar esos procesos y restaurar ahora los perfiles? "
                    "Si eliges no, el resto de la restauración se conservará y los perfiles "
                    "del navegador se omitirán.".format(display_names),
                    selectable=True,
                ),
                actions=[
                    ft.TextButton(
                        content="No forzar; omitir perfiles",
                        on_click=lambda _: finish(False),
                    ),
                    ft.FilledButton(
                        content="Forzar cierre y restaurar",
                        on_click=lambda _: finish(True),
                    ),
                ],
            )
        )

    def _restore_worker(
        self, package: Path, target_profile: Path, transaction_id="",
    ):
        start = time.monotonic()
        runtime_script = None
        runtime_directory = None
        process = None
        output_tail = []
        process_cleanup_warnings = []
        try:
            self._log("Analizando el paquete antes de iniciar la copia…")
            transfer_materials = inspect_transfer_materials(
                package,
                progress_callback=self._log,
            )
            self._restore_transfer_materials = transfer_materials
            if transfer_materials.get("documentos") or transfer_materials.get("importaciones_navegador"):
                self._log(
                    "Se detectaron {} documento(s) y {} importación(es) de navegador; "
                    "los detalles se mostrarán al terminar."
                    .format(
                        len(transfer_materials.get("documentos", [])),
                        len(transfer_materials.get("importaciones_navegador", [])),
                    )
                )
            self._log(
                "Restauración no interactiva: el progreso y los resultados aparecerán aquí. "
                "Los archivos duplicados se conservarán con un nombre alternativo."
            )
            runtime_directory = (
                target_profile
                / "AppData"
                / "Local"
                / "MigracionWindows11"
                / "Transacciones"
                / transaction_id
            )
            runtime_directory.mkdir(parents=True, exist_ok=True)
            runtime_script = runtime_directory / "Restaurar_Windows11.ps1"
            runtime_script.write_text(RESTORE_PS, encoding="utf-8-sig")
            process = subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(runtime_script),
                    "-TargetProfile",
                    str(target_profile),
                    "-TransactionId",
                    transaction_id,
                    "-PackageRoot",
                    str(package),
                    "-ConflictMode",
                    "CopyAll",
                    "-NonInteractive",
                    "-NoPause",
                ],
                cwd=str(package),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output_stream = getattr(process, "stdout", None)
            if output_stream is not None:
                output_queue = queue.Queue()

                def read_restore_output():
                    try:
                        for output_line in output_stream:
                            output_queue.put(output_line.rstrip("\r\n"))
                    except (OSError, UnicodeError) as exc:
                        output_queue.put(
                            "ERROR: No se pudo leer la salida de restauración: {}".format(exc)
                        )
                    finally:
                        output_queue.put(None)

                reader = threading.Thread(target=read_restore_output, daemon=True)
                reader.start()
                output_finished = False
                reader_joined = False
                reader_timeout_reported = False
                while not output_finished:
                    try:
                        output_line = output_queue.get(timeout=1)
                    except queue.Empty:
                        if process.poll() is not None and not reader_joined:
                            reader.join(timeout=5)
                            reader_joined = True
                            if reader.is_alive():
                                reader_timeout_reported = True
                                process_cleanup_warnings.append(
                                    "El lector de salida de restauración no terminó en 5 segundos; "
                                    "se continuó sin esperar al descriptor."
                                )
                                break
                        continue
                    if output_line is None:
                        output_finished = True
                        continue
                    force_close_prefix = "__TRASPASO_BROWSER_FORCE_CLOSE__:"
                    if output_line.startswith(force_close_prefix):
                        browser_names = output_line[len(force_close_prefix):].strip()
                        force_close = self._confirm_browser_process_termination(browser_names)
                        process_input = getattr(process, "stdin", None)
                        if process_input is None:
                            self._log(
                                "AVISO: no se pudo enviar la confirmación a PowerShell; "
                                "no se forzará el cierre de navegadores."
                            )
                            force_close = False
                        else:
                            try:
                                process_input.write("FORZAR\n" if force_close else "\n")
                                process_input.flush()
                            except (OSError, ValueError) as exc:
                                force_close = False
                                self._log(
                                    "AVISO: no se pudo enviar la confirmación a PowerShell: {}. "
                                    "Se omitirá la restauración de los perfiles del navegador."
                                    .format(exc)
                                )
                                try:
                                    process_input.close()
                                except (OSError, ValueError) as close_exc:
                                    self._log(
                                        "AVISO: no se pudo cerrar el canal de confirmación "
                                        "de PowerShell: {}".format(close_exc)
                                    )
                        if force_close:
                            self._log(
                                "Confirmado: se forzará el cierre de los procesos indicados "
                                "para restaurar los perfiles del navegador."
                            )
                        else:
                            self._log(
                                "No se forzará el cierre; se omitirán los perfiles del navegador."
                            )
                        continue
                    output_tail.append(output_line)
                    del output_tail[:-100]
                    normalized = output_line.lstrip().casefold()
                    if normalized.startswith(("warning:", "advertencia:")):
                        self._log("AVISO: " + output_line.split(":", 1)[-1].strip())
                    elif normalized.startswith("error:"):
                        self._log("ERROR: " + output_line.split(":", 1)[-1].strip())
                    elif output_line.strip():
                        self._log(output_line)
                if not reader_joined:
                    reader.join(timeout=5)
                if reader.is_alive() and not reader_timeout_reported:
                    process_cleanup_warnings.append(
                        "El lector de salida de restauración no terminó en 5 segundos; "
                        "se continuó sin esperar al descriptor."
                    )
            else:
                last_message = start
                while process.poll() is None:
                    time.sleep(1)
                    if time.monotonic() - last_message >= 15:
                        self._log("La restauración sigue en curso.")
                        last_message = time.monotonic()
            code = process.wait()
            process_input = getattr(process, "stdin", None)
            if process_input is not None and not getattr(process_input, "closed", False):
                try:
                    process_input.close()
                except OSError as exc:
                    process_cleanup_warnings.append(
                        "No se pudo cerrar el canal de entrada de PowerShell: {}".format(exc)
                    )
            status_data = {}
            status_path = (
                target_profile
                / "AppData"
                / "Local"
                / "MigracionWindows11"
                / "Transacciones"
                / transaction_id
                / "estado.json"
            )
            copied_files = 0
            try:
                status_data = json.loads(status_path.read_text(encoding="utf-8-sig"))
                if not isinstance(status_data, dict):
                    status_data = {}
                copied_files = int(status_data.get("archivos_copiados", 0))
            except (OSError, ValueError, TypeError) as exc:
                self._log("No se pudo leer el recuento final de archivos: " + str(exc))
            completed = code in (0, 1)
            interrupted = (int(code) & 0xFFFFFFFF) == 0xC000013A
            cancelled = code == 3 or interrupted
            status = (
                "Interrumpido" if interrupted else
                "Cancelado" if cancelled else
                "Completado" if code == 0 else
                "Completado con avisos" if code == 1 else
                "Fallido"
            )
            restoring_current_user = (
                str(target_profile).casefold() == str(current_profile()).casefold()
            )
            applied_items = status_data.get("aplicado", [])
            pending_items = status_data.get("pendiente", [])
            warning_details = status_data.get("avisos_detalle", [])
            failure_details = status_data.get("fallos_detalle", [])
            if isinstance(applied_items, str):
                applied_items = [applied_items]
            if isinstance(pending_items, str):
                pending_items = [pending_items]
            if isinstance(warning_details, str):
                warning_details = [warning_details]
            if not isinstance(warning_details, list):
                warning_details = []
            if isinstance(failure_details, dict):
                failure_details = [failure_details]
            if not isinstance(failure_details, list):
                failure_details = []
            restore_failures = []
            for failure in failure_details:
                if isinstance(failure, dict):
                    cause = str(failure.get("causa") or "Fallo de restauración sin detalle.")
                    path = str(failure.get("ruta") or "")
                else:
                    cause = str(failure)
                    path = ""
                restore_failures.append({
                    "bloque": "Restauración del paquete",
                    "ruta": path,
                    "causa": cause,
                    "reintento": (
                        "Revise la ruta y cierre la aplicación que pueda estar usando el archivo; "
                        "después vuelva a ejecutar la restauración."
                    ),
                })
            if restore_failures and status == "Completado":
                status = "Completado con avisos"
            transfer_materials = getattr(self, "_restore_transfer_materials", {})
            detail = (
                "Se copiaron {} archivo(s); {} archivo(s) no se pudieron restaurar. "
                "Consulte los fallos detallados y la traza."
                .format(copied_files, len(restore_failures))
                if restore_failures else
                "Se copiaron {} archivo(s). El script terminó sin avisos (código 0)."
                .format(copied_files)
                if code == 0 else
                "Se copiaron {} archivo(s). El script terminó con avisos/incidencias (código 1)."
                .format(copied_files)
                if code == 1 else
                "PowerShell se interrumpió (Ctrl+C o cierre de consola). Revise el destino antes de reintentar."
                if interrupted else
                "Cancelación solicitada; se copiaron {} archivo(s) antes de detenerse. "
                "El archivo que estaba en curso se dejó terminar.".format(copied_files)
                if cancelled else
                "PowerShell terminó con código {}.".format(code)
            )
            failures = restore_failures
            if not completed and not cancelled:
                failure_message = "PowerShell terminó con código {}.".format(code)
                if output_tail:
                    failure_message += " Últimos mensajes: " + " | ".join(
                        line for line in output_tail[-10:] if line.strip()
                    )
                failures.append({
                    "bloque": "Restauración del paquete",
                    "causa": failure_message,
                    "reintento": (
                        "Revise el detalle de la traza, compruebe el paquete y el perfil de destino "
                        "y vuelva a iniciar la restauración."
                    ),
                })
            summary = {
                "operacion": "restore",
                "transaction_id": transaction_id,
                "estado": status,
                "origen": str(package),
                "destino": str(target_profile),
                "bloques": [{
                    "bloque": "Restauración del paquete",
                    "estado": status,
                    "detalle": detail,
                }],
                "fallos": failures,
                "avisos": [str(item) for item in warning_details],
                "recomendacion_general": (
                    "PowerShell se interrumpió antes de confirmar el resultado. Revise los archivos "
                    "del destino y el registro de la transacción antes de reintentar; el paquete "
                    "original no se ha movido."
                    if interrupted else
                    "Se conservaron los archivos ya restaurados; elija Deshacer lo copiado para revertir "
                    "esta restauración o cierre el resumen para conservarlos."
                    if cancelled else
                    "Revise el usuario y las carpetas restauradas antes de usar el equipo."
                    if completed else
                    "Corrija la causa en PowerShell y ejecute de nuevo la restauración desde el mismo paquete."
                ),
                "aplicado": applied_items,
                "pendiente": pending_items,
            }
            summary["avisos"].extend(transfer_materials.get("avisos", []))
            pfx_count_value = status_data.get("pfx_encontrados", 0)
            pfx_count = (
                pfx_count_value
                if isinstance(pfx_count_value, int) and pfx_count_value >= 0
                else 0
            )
            if pfx_count and not restoring_current_user:
                summary["avisos"].append(
                    "Se encontraron {} PFX; la restauración desde la interfaz los deja en el "
                    "paquete para importarlos manualmente. Inicia sesión en la cuenta de destino y usa "
                    "Win+R > certmgr.msc > Personal > Certificados > Todas las tareas > Importar. "
                    "Escribe la contraseña del PFX y marca «Marcar esta clave como exportable» "
                    "si el asistente ofrece la opción.".format(pfx_count)
                )
            elif pfx_count:
                summary["avisos"].append(
                    "Se encontraron {} PFX; la restauración desde la interfaz los deja en el "
                    "paquete para importarlos manualmente. Usa Win+R > certmgr.msc > Personal > Certificados "
                    "> Todas las tareas > Importar. Escribe la contraseña del PFX y marca "
                    "«Marcar esta clave como exportable» si el asistente ofrece la opción."
                    .format(pfx_count)
                )
            if interrupted:
                summary["avisos"].append(
                    "PowerShell terminó con el código de interrupción 3221225786. "
                    "No se pudo confirmar si el archivo que estaba en curso terminó de copiarse."
                )
            elif cancelled:
                summary["avisos"].append(
                    "La restauración se canceló tras copiar {} archivo(s). Los archivos de origen "
                    "del paquete no se movieron ni eliminaron.".format(copied_files)
                )
            if code == 1:
                if not summary["avisos"] and not restore_failures:
                    summary["avisos"].append(
                        "La restauración terminó con incidencias; consulte la traza detallada."
                    )

            if summary["avisos"] and summary["estado"] == "Completado":
                summary["estado"] = "Completado con avisos"
                summary["bloques"][0]["estado"] = "Completado con avisos"
        except Exception as exc:
            summary = self._fatal_summary(
                str(package), str(target_profile), str(exc),
                "Asegúrese de que PowerShell está disponible, el paquete sigue conectado y "
                "el perfil de destino permite crear el registro de deshacer. "
                "Cierre aplicaciones que bloqueen archivos y vuelva a iniciar la restauración.",
            )
        finally:
            if process is not None:
                if process.poll() is None:
                    self.cancel_event.set()
                    if runtime_directory is not None:
                        try:
                            (runtime_directory / "cancel.requested").touch(exist_ok=True)
                        except OSError as exc:
                            process_cleanup_warnings.append(
                                "No se pudo solicitar la cancelación cooperativa de PowerShell: {}"
                                .format(exc)
                            )
                try:
                    process.wait()
                except OSError as exc:
                    process_cleanup_warnings.append(
                        "No se pudo esperar la finalización de PowerShell: {}".format(exc)
                    )
                    if process.poll() is None:
                        try:
                            process.terminate()
                            try:
                                process.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                process.kill()
                                process.wait()
                        except OSError as terminate_error:
                            process_cleanup_warnings.append(
                                "No se pudo terminar PowerShell tras el error de espera: {}"
                                .format(terminate_error)
                            )
            if runtime_script and runtime_script.exists():
                try:
                    runtime_script.unlink()
                except OSError as exc:
                    self._log("No se pudo retirar el script temporal de restauración: " + str(exc))
        if process_cleanup_warnings:
            summary.setdefault("avisos", []).extend(process_cleanup_warnings)
        if (
            summary.get("operacion") == "restore"
            and summary.get("estado") == "Completado"
            and not summary.get("fallos")
            and not summary.get("avisos")
        ):
            cleanup_errors = []
            try:
                if delete_all_transactions(target_profile):
                    self._log("Transacciones de AppData eliminadas.")
                else:
                    self._log("No había transacciones de AppData que eliminar.")
            except (OSError, ValueError) as exc:
                cleanup_errors.append("No se pudieron eliminar las transacciones: {}".format(exc))
            try:
                if self.tracer.delete_diagnostics():
                    self._log("Diagnósticos de AppData eliminados.")
                else:
                    self._log("No había diagnósticos de AppData que eliminar.")
            except (OSError, ValueError) as exc:
                cleanup_errors.append("No se pudieron eliminar los diagnósticos: {}".format(exc))
            if not cleanup_errors:
                try:
                    if package.exists():
                        if delete_generated_package(package):
                            self._log(
                                "Paquete de origen eliminado tras completar la restauración: "
                                + str(package)
                            )
                        else:
                            cleanup_errors.append(
                                "El paquete de origen no se eliminó porque no es una carpeta "
                                "Migracion_ válida."
                            )
                    else:
                        self._log("El paquete de origen ya no estaba disponible para eliminar.")
                except (OSError, ValueError) as exc:
                    cleanup_errors.append(
                        "No se pudo eliminar el paquete de origen: {}".format(exc)
                    )
            else:
                self._log(
                    "El paquete de origen se conserva porque no se completó la limpieza "
                    "de transacciones o diagnósticos."
                )
            if cleanup_errors:
                summary["estado"] = "Completado con avisos"
                summary["bloques"][0]["estado"] = "Completado con avisos"
                summary["bloques"][0]["detalle"] += (
                    " La restauración terminó, pero no se completó toda la limpieza."
                )
                summary["avisos"].extend(cleanup_errors)
                summary["recomendacion_general"] = (
                    "Revise los avisos de limpieza. Los archivos restaurados se conservaron; "
                    "el paquete de origen se mantiene si no pudo validarse o eliminarse."
                )
            else:
                summary["bloques"][0]["detalle"] += (
                    " Los datos se restauraron y se eliminó el paquete de origen, además de "
                    "las transacciones y los diagnósticos locales."
                )
        self._finish(summary)

    def _confirm_undo_from_summary(self, _event, profile):
        self.page.pop_dialog()
        self._restore_transfer_materials = {
            "documentos": [],
            "importaciones_navegador": [],
            "avisos": [],
        }
        self._confirm_undo(None, profile)

    def _confirm_undo(self, _event, profile=None):
        self.tracer.clear_issues()
        try:
            profile = Path(profile) if profile else self._restore_target_profile()
            transaction = latest_transaction(profile)
            if transaction is None:
                raise MigrationError("No hay una restauración disponible para deshacer.")
            file_count = count_journal_entries(
                transaction["journal"], "archivo",
            )
        except (MigrationError, OSError, ValueError, TypeError) as exc:
            self._show_error(str(exc))
            return

        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("Deshacer última restauración"),
            content=ft.Text(
                "Se revisarán {} archivo(s). Los archivos nuevos se eliminarán y los reemplazados "
                "se restaurarán desde su copia de seguridad. Si un archivo cambió después de la "
                "restauración, se conservará sin modificar. Esta operación no revierte la "
                "importación del registro de Outlook ni certificados PFX.".format(file_count),
                selectable=True,
            ),
            actions=[
                ft.TextButton(
                    content="No deshacer",
                    on_click=lambda _: self.page.pop_dialog(),
                ),
                ft.FilledButton(
                    content="Deshacer",
                    icon=ft.Icons.REPLAY,
                    on_click=lambda _: self._start_undo(profile),
                ),
            ],
        )
        self.page.show_dialog(dialog)

    def _start_undo(self, profile):
        self.page.pop_dialog()
        self.cancel_event.clear()
        self._active_operation = "undo"
        self._begin("Deshaciendo la última restauración…")
        self.cancel_button.visible = False
        self.page.update()
        self.page.run_thread(self._undo_worker, profile)

    def _undo_worker(self, profile):
        try:
            result = revert_transaction(profile)
            errors = result["errores"]
            skipped = result["omitidos"]
            completed = not errors and not skipped
            summary = {
                "operacion": "undo",
                "estado": "Deshecho" if completed else "Deshecho con avisos",
                "origen": result["directorio"],
                "destino": str(profile),
                "bloques": [{
                    "bloque": "Deshacer restauración",
                    "estado": "Completado" if completed else "Completado con avisos",
                    "detalle": (
                        "{} archivo(s) reemplazado(s) restaurados y {} archivo(s) nuevo(s) eliminados."
                        .format(result["restaurados"], result["eliminados"])
                    ),
                }],
                "fallos": [
                    {
                        "bloque": "Deshacer restauración",
                        "ruta": "",
                        "causa": error,
                        "reintento": "Compruebe los permisos y el estado de la ruta antes de volver a intentarlo.",
                    }
                    for error in errors
                ],
                "avisos": skipped,
                "recomendacion_general": (
                    "Se deshicieron los cambios de archivo registrados."
                    if completed else
                    "Los archivos que cambiaron después de la restauración se conservaron. "
                    "Revise los avisos antes de repetir el deshacer."
                ),
            }
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            summary = self._fatal_summary(
                str(profile),
                str(profile),
                str(exc),
                "Revise el registro de la transacción y los permisos del perfil de destino.",
            )
            summary["operacion"] = "undo"
        self._finish(summary)

    def _confirm_data_cleanup(self, _event):
        if self.running:
            return
        profile = Path(self._cleanup_target_profile)
        package = getattr(self, "_cleanup_target_package", None)
        discovered_packages = []
        if package is None:
            root = self._docking_package_search_root()
            discovered_packages = self._discover_docking_packages(root)
            if len(discovered_packages) == 1:
                package = discovered_packages[0]
                self._cleanup_target_package = package
        package_message = (
            "\nTambién se eliminará este paquete de migración si sigue siendo válido:\n{}"
            .format(package)
            if package else
            (
                "\nSe encontraron {} paquetes de migración en {}. No se eliminarán "
                "automáticamente para evitar borrar la copia equivocada."
                .format(len(discovered_packages), root)
                if discovered_packages else
                "\nNo se encontró un paquete de migración válido para eliminar."
            )
        )

        async def start_data_cleanup(_event):
            self._ui_loop = asyncio.get_running_loop()
            self._start_data_cleanup(profile)

        self.page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text("Borrar datos locales de la aplicación"),
                content=ft.Text(
                    "Se borrarán todos los diagnósticos guardados en AppData\\Local y todas "
                    "las transacciones guardadas para el perfil:\n{}\n\n"
                    "Esto elimina los registros y copias de seguridad y ya no permitirá "
                    "deshacer esas restauraciones. No se borrarán los archivos restaurados."
                    "{}".format(profile, package_message),
                    selectable=True,
                ),
                actions=[
                    ft.TextButton(
                        content="Conservar",
                        on_click=lambda _: self.page.pop_dialog(),
                    ),
                    ft.FilledButton(
                        content="Eliminar datos",
                        icon=ft.Icons.DELETE_OUTLINE,
                        on_click=start_data_cleanup,
                    ),
                ],
            )
        )

    def _start_data_cleanup(self, profile):
        page = getattr(self, "page", None)
        pop_dialog = getattr(page, "pop_dialog", None)
        if callable(pop_dialog):
            pop_dialog()
        self._cleanup_target_profile = Path(profile)
        self.cancel_event.clear()
        self._active_operation = "cleanup"
        self._begin("Eliminando transacciones, diagnósticos y paquete de migración…")
        self.cancel_button.visible = False
        self.page.update()
        self.page.run_thread(
            self._cleanup_worker,
            self._cleanup_target_profile,
            getattr(self, "_cleanup_target_package", None),
        )

    def _cleanup_worker(self, profile, package=None):
        errors = []
        transactions_removed = None
        diagnostics_removed = None
        package_removed = None
        self._step_progress("Eliminando registros de deshacer…")
        try:
            transactions_removed = delete_all_transactions(profile)
        except (OSError, ValueError) as exc:
            errors.append("Transacciones: " + str(exc))
        self._step_progress("Eliminando diagnósticos locales…")
        try:
            diagnostics_removed = self.tracer.delete_diagnostics()
        except (OSError, ValueError) as exc:
            errors.append("Diagnósticos: " + str(exc))
        if package is not None:
            self._step_progress("Eliminando el paquete de migración…")
            try:
                package_removed = delete_generated_package(package)
                if not package_removed and Path(package).exists():
                    errors.append(
                        "El paquete sigue existiendo, pero no se validó como carpeta Migracion_ segura."
                    )
            except (OSError, ValueError) as exc:
                errors.append("Paquete de migración: " + str(exc))
        self._schedule_ui_task(
            self._finish_data_cleanup,
            profile,
            transactions_removed,
            diagnostics_removed,
            package_removed,
            errors,
        )

    async def _finish_data_cleanup(
        self, profile, transactions_removed, diagnostics_removed,
        package_removed, errors,
    ):
        self.running = False
        self._active_operation = None
        self._progress_clock_id += 1
        self.start_button.disabled = False
        self.cancel_button.visible = False
        self.cancel_button.disabled = False
        self.cleanup_button.disabled = False
        self._active_transaction = None
        self._update_undo_availability()
        transactions_status = self._cleanup_status(transactions_removed)
        diagnostics_status = self._cleanup_status(diagnostics_removed)
        package_status = (
            "no seleccionado" if package_removed is None else
            "sí" if package_removed else
            "no existía o no era un paquete válido"
        )
        if package_removed:
            self._cleanup_target_package = None
        if errors:
            self.status_text.value = "Borrado incompleto"
            message = (
                "No se pudieron borrar todos los datos locales. Transacciones eliminadas: {}. "
                "Diagnósticos de AppData\\Local eliminados: {}. Paquete eliminado: {}. {}"
            ).format(
                transactions_status,
                diagnostics_status,
                package_status,
                " | ".join(errors),
            )
        else:
            self.status_text.value = "Borrado terminado"
            message = (
                "Datos locales eliminados. Transacciones eliminadas: {}. "
                "Diagnósticos de AppData\\Local eliminados: {}. Paquete eliminado: {}. "
                "Los archivos restaurados no se modificaron. "
                "Los diagnósticos no se guardarán de nuevo hasta reiniciar la aplicación."
            ).format(transactions_status, diagnostics_status, package_status)
        progress_control = getattr(self, "progress", None)
        if progress_control is not None:
            progress_control.value = 1.0
        self._remaining_at_update = 0
        self._remaining_updated_at = time.monotonic()
        if progress_control is not None or getattr(self, "transfer_time_text", None) is not None:
            self._render_progress_clock(update=False)
        await self._append_log(message)
        self.page.update()

    @staticmethod
    def _cleanup_status(removed):
        if removed is None:
            return "no se pudo eliminar"
        return "sí" if removed else "no había carpeta que borrar"

    def _on_cancel_task(self, _event):
        if (
            not self.running
            or self._active_operation in {"undo", "cleanup"}
            or self.cancel_event.is_set()
        ):
            return
        if self._active_operation == "restore" and self._active_transaction:
            cancel_path = self._active_transaction["directory"] / "cancel.requested"
            try:
                cancel_path.parent.mkdir(parents=True, exist_ok=True)
                cancel_path.touch(exist_ok=True)
            except OSError as exc:
                self._show_error("No se pudo solicitar la cancelación: " + str(exc))
                return
        self.cancel_event.set()
        self.cancel_button.disabled = True
        if self._active_operation == "restore":
            message = (
                "Cancelación solicitada: se terminará el archivo en curso y después se detendrá "
                "la restauración."
            )
        else:
            message = (
                "Cancelación solicitada: se terminará la carpeta en curso y no se iniciará la "
                "siguiente. El paquete parcial permanecerá en el destino."
            )
        self.status_text.value = message
        self._log(message)
        self.page.update()

    def _on_window_event(self, event):
        if (
            getattr(event, "type", None) == ft.WindowEventType.CLOSE
            or getattr(event, "data", None) == "close"
        ):
            self.page.window.prevent_close = True
            self._show_exit_confirmation()

    def _show_exit_confirmation(self):
        if self._exit_confirmation_open:
            return
        self._exit_confirmation_open = True
        if self.running:
            if self._active_operation == "cleanup":
                message = (
                    "Se están eliminando los datos locales. La aplicación permanecerá "
                    "abierta hasta que termine el borrado."
                )
            else:
                message = (
                    "Hay una tarea en curso. Puedes seguir trabajando o solicitar su cancelación. "
                    "La aplicación permanecerá abierta hasta que termine la carpeta o el archivo activo."
                )
            actions = [ft.TextButton(
                content="Seguir con la tarea",
                on_click=self._dismiss_exit_confirmation,
            )]
            if self._active_operation not in {"undo", "cleanup"}:
                actions.append(
                    ft.OutlinedButton(
                        content="Cancelar tarea",
                        on_click=self._cancel_from_exit_confirmation,
                    )
                )
        else:
            message = "¿Seguro que quieres salir de la aplicación?"
            actions = [
                ft.TextButton(
                    content="Seguir aquí",
                    on_click=self._dismiss_exit_confirmation,
                ),
                ft.FilledButton(
                    content="Salir",
                    on_click=self._close_application,
                ),
            ]
        self.page.show_dialog(
            ft.AlertDialog(
                modal=True,
                title=ft.Text("Confirmar salida"),
                content=ft.Text(message),
                actions=actions,
                actions_alignment=ft.MainAxisAlignment.END,
            )
        )

    def _dismiss_exit_confirmation(self, _event):
        self._exit_confirmation_open = False
        self.page.pop_dialog()

    def _cancel_from_exit_confirmation(self, _event):
        self._exit_confirmation_open = False
        self.page.pop_dialog()
        self._on_cancel_task(None)

    async def _close_application(self, _event):
        self._exit_confirmation_open = False
        self.page.pop_dialog()
        self.page.window.prevent_close = False
        self.page.update(self.page.window)
        token = self.tracer.begin_step(
            "Cierre de la aplicación",
            operation="window.close",
        )
        try:
            await self.page.window.close()
        except Exception as exc:
            self.tracer.end_step(token, "error", str(exc), error=exc)
            self.tracer.write_diagnostics()
            raise
        self.tracer.end_step(token, detail="Ventana cerrada.")
        self.tracer.write_diagnostics()

    @staticmethod
    def _format_duration(seconds):
        seconds = max(0, int(round(seconds)))
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        if hours:
            return "{} h {} min".format(hours, minutes)
        if minutes:
            return "{} min {} s".format(minutes, seconds)
        return "{} s".format(seconds)

    def _transfer_progress(self, elapsed, estimate):
        self._queue_progress_update("transfer", elapsed, estimate)

    async def _progress_clock(self, clock_id):
        while self.running and clock_id == self._progress_clock_id:
            self._render_progress_clock()
            await asyncio.sleep(1)

    def _render_progress_clock(self, update=True):
        time_control = getattr(self, "transfer_time_text", None)
        progress_control = getattr(self, "progress", None)
        if time_control is None and progress_control is None:
            return
        now = time.monotonic()
        elapsed = (
            max(0, now - self._operation_started_at)
            if getattr(self, "_operation_started_at", None) is not None else 0
        )
        remaining_at_update = getattr(self, "_remaining_at_update", None)
        elapsed_at_update = getattr(self, "_elapsed_at_update", None)
        if remaining_at_update is None:
            total_text = "calculando" if elapsed_at_update is None else "no disponible"
            remaining_text = total_text
        else:
            remaining = max(
                0,
                remaining_at_update
                - max(0, now - (getattr(self, "_remaining_updated_at", None) or now)),
            )
            total_text = self._format_duration(elapsed + remaining)
            remaining_text = self._format_duration(remaining)

        if time_control is not None:
            time_control.value = (
                "Duración total aprox.: {} | transcurrido: {} | restante aprox.: {}".format(
                    total_text,
                    self._format_duration(elapsed),
                    remaining_text,
                )
            )

        estimated_total = getattr(self, "_estimated_total_seconds", None)
        if (
            estimated_total is not None
            and estimated_total > 0
            and elapsed_at_update is not None
            and progress_control is not None
        ):
            operation_elapsed = elapsed_at_update + max(
                0, now - (getattr(self, "_remaining_updated_at", None) or now),
            )
            time_progress = min(
                0.99,
                operation_elapsed / estimated_total,
            )
            current_progress = progress_control.value
            progress_control.value = max(
                float(current_progress) if current_progress is not None else 0,
                time_progress,
            )
        page = getattr(self, "page", None)
        if update and page is not None:
            page.update()

    def _step_progress(self, message, value=None):
        self._queue_progress_update("step", message, value)

    def _queue_progress_update(self, kind, *values):
        lock = getattr(self, "_pending_progress_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._pending_progress_lock = lock
        with lock:
            updates = getattr(self, "_pending_progress_updates", None)
            if updates is None:
                updates = {}
                self._pending_progress_updates = updates
            updates[kind] = values
            if getattr(self, "_progress_flush_scheduled", False):
                return
            self._progress_flush_scheduled = True

        loop = getattr(self, "_ui_loop", None)
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError as exc:
                with lock:
                    self._progress_flush_scheduled = False
                raise RuntimeError(
                    "No está disponible el bucle de interfaz para actualizar el progreso."
                ) from exc
        loop.call_soon_threadsafe(self._flush_progress_updates)

    def _flush_progress_updates(self):
        lock = getattr(self, "_pending_progress_lock", None)
        if lock is None:
            return
        with lock:
            updates = getattr(self, "_pending_progress_updates", {})
            self._pending_progress_updates = {}
            self._progress_flush_scheduled = False
        if not updates or not getattr(self, "running", False):
            return
        for kind, values in updates.items():
            if kind == "step":
                self._update_step_progress(*values)
            elif kind == "transfer":
                self._update_transfer_progress(*values)
        self._render_progress_clock(update=False)
        page = getattr(self, "page", None)
        if page is not None:
            page.update()

    def _update_step_progress(self, message, value):
        status_control = getattr(self, "status_text", None)
        progress_control = getattr(self, "progress", None)
        if status_control is not None:
            status_control.value = str(message)
        if progress_control is not None:
            progress_control.value = value

    def _update_transfer_progress(self, elapsed, estimate):
        now = time.monotonic()
        self._elapsed_at_update = max(0, elapsed)
        self._estimated_total_seconds = estimate
        self._remaining_at_update = (
            max(0, estimate - elapsed) if estimate is not None else None
        )
        self._remaining_updated_at = now
        time_control = getattr(self, "transfer_time_text", None)
        if time_control is not None:
            time_control.visible = True

    @staticmethod
    def _fatal_summary(source, destination, error, retry):
        return {
            "estado": "Fallido",
            "origen": str(source),
            "destino": str(destination),
            "bloques": [{
                "bloque": "Preparación / ejecución",
                "estado": "Fallido",
                "detalle": error,
            }],
            "fallos": [{
                "bloque": "Preparación / ejecución",
                "causa": error,
                "reintento": retry,
            }],
            "avisos": [],
            "recomendacion_general": "Corrige el error indicado y vuelve a ejecutar.",
        }

    def _finish(self, summary):
        self._schedule_ui_task(self._finish_on_ui, summary)

    async def _finish_on_ui(self, summary):
        for failure in summary.get("fallos", []):
            if not failure.get("causa_probable"):
                issue = self.tracer.record_issue(
                    "error",
                    failure.get("causa", "Fallo sin descripción."),
                    step=failure.get("bloque", "Operación"),
                    path=failure.get("ruta"),
                )
                failure["causa_probable"] = issue["causa_probable"]
                failure["accion_sugerida"] = (
                    failure.get("reintento") or issue["accion_sugerida"]
                )
        self.tracer.synchronize_summary(summary)
        try:
            self.tracer.write_diagnostics()
        except OSError as exc:
            self._log("AVISO: no se pudo escribir el documento de diagnóstico: " + str(exc))
        summary.update(self.tracer.output_paths())
        self.running = False
        self._progress_clock_id = getattr(self, "_progress_clock_id", 0) + 1
        self._active_operation = None
        for control_name, attributes in (
            ("start_button", {"disabled": False}),
            ("generate_report_button", {"disabled": False}),
            ("cancel_button", {"visible": False, "disabled": False}),
            ("cleanup_button", {"disabled": False}),
        ):
            control = getattr(self, control_name, None)
            if control is not None:
                for attribute, value in attributes.items():
                    setattr(control, attribute, value)
        self._active_transaction = None
        completed = (
            summary.get("estado") in {"Completado", "Completado con avisos"}
            or str(summary.get("estado", "")).startswith("Deshecho")
        )
        if (
            summary.get("operacion") == "restore"
            and summary.get("estado") == "Completado"
        ):
            self._cleanup_target_package = None
        progress_control = getattr(self, "progress", None)
        if getattr(self, "_remaining_at_update", None) is None:
            self._elapsed_at_update = 0
        if completed:
            if progress_control is not None:
                progress_control.value = 1.0
            self._remaining_at_update = 0
            self._remaining_updated_at = time.monotonic()
        estado = str(summary.get("estado", "Fallido"))
        operation = summary.get("operacion")
        if estado == "Completado":
            status_message = {
                "backup": "Datos copiados",
                "restore": "Datos restaurados",
                "report": "Informe generado",
            }.get(operation, "Proceso completado")
        elif estado == "Completado con avisos":
            status_message = {
                "backup": "Copia terminada con avisos",
                "restore": "Restauración terminada con avisos",
                "report": "Informe generado con avisos",
            }.get(operation, "Proceso completado con avisos")
        elif estado == "Cancelado":
            status_message = "Tarea cancelada"
        elif estado.startswith("Deshecho"):
            status_message = estado
        else:
            status_message = "Proceso finalizado con errores"
        status_control = getattr(self, "status_text", None)
        if status_control is not None:
            status_control.value = status_message
        if progress_control is not None or getattr(self, "transfer_time_text", None) is not None:
            self._render_progress_clock(update=False)
        if getattr(self, "undo_button", None) is not None:
            self._update_undo_availability()
        await self._append_log(
            "Trazado de pasos: " + str(summary.get("traza_diagnostico", ""))
        )
        await self._append_log(
            "Diagnóstico de fallos: " + str(summary.get("diagnostico_fallos", ""))
        )
        await self._append_log(status_message)
        page = getattr(self, "page", None)
        if page is not None:
            page.update()
            self._show_summary(summary)

    def _show_summary(self, summary):
        page = getattr(self, "page", None)
        if page is None:
            return
        lines = [
            "Estado: {}".format(summary.get("estado", "Desconocido")),
            "Origen: {}".format(summary.get("origen", "")),
            "Destino: {}".format(summary.get("destino", "")),
            "Trazado: {}".format(summary.get("traza_diagnostico", "")),
            "Diagnóstico: {}".format(summary.get("diagnostico_fallos", "")),
            "",
            "RESULTADO POR BLOQUE",
            "--------------------",
        ]
        for block in summary.get("bloques", []):
            lines.append("- {}: {}".format(block.get("bloque", ""), block.get("estado", "")))
            lines.append("  " + block.get("detalle", ""))
        failures = summary.get("fallos", [])
        summary_controls = [ft.Text("\n".join(lines), selectable=True, size=13)]
        if failures:
            summary_controls.append(
                ft.Text("FALLOS Y REINTENTOS", size=14, weight=ft.FontWeight.BOLD)
            )
            for failure in failures:
                route = failure.get("ruta") or "Ruta no disponible"
                manual_guidance = (
                    "Si estaba en uso, cierre la aplicación correspondiente. Si sigue fallando, "
                    "copie manualmente la carpeta indicada al destino del bloque."
                )
                summary_controls.append(
                    ft.Container(
                        content=ft.Row(
                            controls=[
                                ft.Icon(
                                    ft.Icons.ERROR_OUTLINE,
                                    color=ft.Colors.RED_700,
                                ),
                                ft.Column(
                                    controls=[
                                        ft.Text(
                                            spans=[
                                                ft.TextSpan("Bloque: "),
                                                ft.TextSpan(
                                                    failure.get("bloque", ""),
                                                    style=ft.TextStyle(
                                                        weight=ft.FontWeight.BOLD,
                                                    ),
                                                ),
                                            ],
                                            color=ft.Colors.RED_900,
                                            size=13,
                                        ),
                                        ft.Text(
                                            spans=[
                                                ft.TextSpan("Ruta exacta: "),
                                                ft.TextSpan(
                                                    route,
                                                    style=ft.TextStyle(
                                                        weight=ft.FontWeight.BOLD,
                                                    ),
                                                ),
                                            ],
                                            color=ft.Colors.RED_900,
                                            size=13,
                                            selectable=True,
                                        ),
                                        ft.Text(
                                            "Motivo / código: " + failure.get("causa", ""),
                                            color=ft.Colors.RED_900,
                                            size=13,
                                            selectable=True,
                                        ),
                                        ft.Text(
                                            "Causa probable: "
                                            + failure.get("causa_probable", ""),
                                            color=ft.Colors.RED_900,
                                            size=13,
                                            selectable=True,
                                        ),
                                        ft.Text(
                                            "Solución: {}\n{}".format(
                                                failure.get("reintento", ""),
                                                manual_guidance,
                                            ),
                                            color=ft.Colors.RED_900,
                                            size=13,
                                            selectable=True,
                                        ),
                                        ft.Text(
                                            "Acción sugerida: "
                                            + failure.get("accion_sugerida", ""),
                                            color=ft.Colors.RED_900,
                                            size=13,
                                            selectable=True,
                                        ),
                                    ],
                                    spacing=4,
                                    expand=True,
                                ),
                            ],
                            spacing=10,
                            vertical_alignment=ft.CrossAxisAlignment.START,
                        ),
                        bgcolor=ft.Colors.RED_50,
                        border=ft.Border.all(1, ft.Colors.RED_400),
                        border_radius=8,
                        padding=10,
                    )
                )
        else:
            summary_controls.append(ft.Text("No se detectaron fallos.", size=13))
        for key, title in (
            ("aplicado", "APLICADO AUTOMÁTICAMENTE"),
            ("pendiente", "PENDIENTE / CONFIRMACIÓN MANUAL"),
        ):
            items = summary.get(key, [])
            if isinstance(items, str):
                items = [items]
            if items:
                summary_controls.append(
                    ft.Text(title, size=14, weight=ft.FontWeight.BOLD)
                )
                summary_controls.append(
                    ft.Text(
                        "\n".join("- " + str(item) for item in items),
                        selectable=True,
                        size=13,
                    )
                )
        transfer_materials = getattr(self, "_restore_transfer_materials", {})
        if any(transfer_materials.values()):
            summary_controls.append(
                ft.Text(
                    "INFORMACIÓN DEL PAQUETE (solo visible en pantalla)",
                    size=14,
                    weight=ft.FontWeight.BOLD,
                )
            )
            summary_controls.append(
                ft.Text(
                    "El contenido puede incluir credenciales y no se guarda en el resumen, "
                    "la traza ni el diagnóstico.",
                    color=ft.Colors.DEEP_ORANGE_800,
                    selectable=True,
                )
            )
            summary_controls.extend(self._restore_materials_controls())
        lines = []
        if summary.get("no_automatizado_y_alternativas"):
            lines.extend(["", "NO AUTOMATIZADO Y ALTERNATIVAS"])
            lines.extend(
                "- " + item
                for item in summary["no_automatizado_y_alternativas"]
            )
        if summary.get("avisos"):
            lines.extend(["", "AVISOS"])
            lines.extend("- " + warning for warning in summary["avisos"])
        lines.extend(["", "SIGUIENTE PASO", summary.get("recomendacion_general", "")])
        for key in ("informe_txt", "informe_json"):
            if summary.get(key):
                lines.append("Informe guardado: " + summary[key])
        if lines:
            summary_controls.append(
                ft.Text("\n".join(lines).lstrip(), selectable=True, size=13)
            )

        cancelled_restore_has_undo = False
        if summary.get("operacion") == "restore" and summary.get("estado") == "Cancelado":
            try:
                transaction = latest_transaction(Path(summary.get("destino", "")))
                cancelled_restore_has_undo = (
                    transaction is not None
                    and transaction["id"] == summary.get("transaction_id")
                )
            except (OSError, ValueError) as exc:
                self._log("No se pudo comprobar el deshacer de la restauración: " + str(exc))
        if summary.get("operacion") == "restore":
            actions = [
                ft.TextButton(content="Cerrar", on_click=self._close_summary_dialog),
            ]
            if cancelled_restore_has_undo:
                actions.insert(
                    0,
                    ft.OutlinedButton(
                        content="Deshacer lo copiado",
                        icon=ft.Icons.REPLAY,
                        on_click=lambda event: self._confirm_undo_from_summary(
                            event,
                            summary.get("destino"),
                        ),
                    ),
                )
        else:
            actions = [
                ft.TextButton(
                    content="Cerrar",
                    on_click=self._close_summary_dialog,
                ),
            ]
        if failures and summary.get("operacion") != "undo":
            actions.insert(
                0,
                ft.OutlinedButton(
                    content="Reintentar solo lo fallido",
                    icon=ft.Icons.REPLAY,
                    on_click=lambda _: self._retry_failed(summary),
                ),
            )
        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("Resumen del traspaso"),
            content=ft.Container(
                content=ft.Column(
                    controls=summary_controls,
                    spacing=8,
                    scroll=ft.ScrollMode.AUTO,
                ),
                width=700,
                height=480,
            ),
            actions=actions,
            actions_alignment=ft.MainAxisAlignment.END,
        )
        show_dialog = getattr(page, "show_dialog", None)
        if callable(show_dialog):
            show_dialog(dialog)

    def _close_summary_dialog(self, _event=None):
        page = getattr(self, "page", None)
        pop_dialog = getattr(page, "pop_dialog", None)
        if callable(pop_dialog):
            pop_dialog()
        self._restore_transfer_materials = {
            "documentos": [],
            "importaciones_navegador": [],
            "avisos": [],
        }

    def _retry_failed(self, summary):
        self.page.pop_dialog()
        self._restore_transfer_materials = {
            "documentos": [],
            "importaciones_navegador": [],
            "avisos": [],
        }
        if self.action == "restore":
            self._start_restore()
            return
        failed_keys = {
            block["clave"]
            for block in summary.get("bloques", [])
            if block.get("estado") == "Fallido"
            and block.get("clave") in self.block_checks
        }
        for key, checkbox in self.block_checks.items():
            checkbox.value = key in failed_keys
        self._start_backup(previous_summary=summary)

    def _show_error(self, message):
        tracer = getattr(self, "tracer", None)
        issue = None
        if tracer is not None:
            issue = tracer.record_issue(
                "error",
                message,
                step="Validación de la interfaz",
            )
            try:
                tracer.write_diagnostics()
            except OSError as exc:
                message += "\nNo se pudo guardar el diagnóstico: {}".format(exc)
        if issue is not None:
            message = "{}\n\nCausa probable: {}\nAcción sugerida: {}".format(
                message,
                issue.get("causa_probable", "No determinada."),
                issue.get("accion_sugerida", "Revise el detalle indicado."),
            )
        status_control = getattr(self, "status_text", None)
        if status_control is not None:
            status_control.value = "Revisa los datos indicados antes de continuar."
        self._log("ERROR: " + message)
        page = getattr(self, "page", None)
        if page is None:
            return
        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("No se puede iniciar"),
            content=ft.Text(message, selectable=True),
            actions=[
                ft.TextButton(content="Entendido", on_click=lambda _: self.page.pop_dialog())
            ],
        )
        show_dialog = getattr(page, "show_dialog", None)
        if callable(show_dialog):
            show_dialog(dialog)
        update = getattr(page, "update", None)
        if callable(update):
            update()

    def _log(self, message):
        message = str(message)
        normalized = message.lstrip().casefold()
        tracer = getattr(self, "tracer", None)
        if (
            normalized.startswith(("aviso:", "error"))
            and "causa probable:" not in normalized
            and tracer is not None
        ):
            status = "error" if normalized.startswith("error") else "aviso"
            issue = tracer.record_issue(status, message)
            message += "\nCausa probable: {} Acción sugerida: {}".format(
                issue["causa_probable"], issue["accion_sugerida"],
            )
        page = getattr(self, "page", None)
        lock = getattr(self, "_pending_log_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._pending_log_lock = lock
        with lock:
            pending = getattr(self, "_pending_log_messages", None)
            if pending is None:
                pending = []
                self._pending_log_messages = pending
            pending.append(message)
            log_control = getattr(self, "log_text", None)
            if log_control is None:
                log_control = getattr(self, "log_box", None)
            schedule_flush = (
                page is not None
                and log_control is not None
                and not getattr(self, "_log_flush_scheduled", False)
            )
            if schedule_flush:
                self._log_flush_scheduled = True
        if schedule_flush:
            self._schedule_ui_task(self._append_log)

    def _schedule_ui_task(self, handler, *args):
        page = getattr(self, "page", None)
        if page is None:
            return
        loop = getattr(self, "_ui_loop", None)
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if loop is not None and current_loop is not loop:
            if loop.is_closed():
                raise RuntimeError("El bucle de interfaz ya está cerrado.")
            loop.call_soon_threadsafe(page.run_task, handler, *args)
            return
        page.run_task(handler, *args)

    async def _append_log(self, message=None):
        lock = getattr(self, "_pending_log_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._pending_log_lock = lock
        if message is not None:
            with lock:
                pending = getattr(self, "_pending_log_messages", None)
                if pending is None:
                    pending = []
                    self._pending_log_messages = pending
                pending.append(str(message))
        await asyncio.sleep(0.05)
        log_control = getattr(self, "log_text", None)
        if log_control is None:
            log_control = getattr(self, "log_box", None)
        if log_control is None or not hasattr(log_control, "value"):
            with lock:
                self._log_flush_scheduled = False
            return
        with lock:
            pending_messages = getattr(self, "_pending_log_messages", [])
            if not pending_messages:
                self._log_flush_scheduled = False
                return
            self._pending_log_messages = []
            self._log_flush_scheduled = False
        lines = (log_control.value or "").splitlines()
        if lines == ["El registro de actividad y el resumen final aparecerán aquí."]:
            lines.clear()
        lines.extend(pending_messages)
        log_control.value = "\n".join(lines[-250:])
        page = getattr(self, "page", None)
        if page is not None:
            page.update()


def main(page: ft.Page):
    MigrationApp(page, tracer=_run_tracer)


def run():
    global _run_tracer
    trace_argument = "--trace" in sys.argv[1:]
    if trace_argument:
        sys.argv[:] = [argument for argument in sys.argv if argument != "--trace"]
    previous_trace_flag = os.environ.get("TRASPASO_TRACE")
    previous_trace_path = os.environ.get("TRASPASO_TRACE_PATH")
    trace_enabled = trace_argument or (
        (previous_trace_flag or "").casefold() in {"1", "true", "yes", "on"}
    )
    if trace_argument:
        os.environ["TRASPASO_TRACE"] = "1"
    tracer = StepTracer(trace_enabled=trace_enabled)
    os.environ["TRASPASO_TRACE_PATH"] = str(tracer.trace_path)
    _run_tracer = tracer
    try:
        with tracer.step("Comprobación de permisos de arranque", operation="is_admin"):
            is_windows = platform.system() == "Windows"
            admin = is_admin() if is_windows else None
        if is_windows and not admin:
            with tracer.step(
                "Solicitud de elevación UAC",
                operation="relaunch_as_admin",
            ):
                elevated = relaunch_as_admin()
            if elevated:
                tracer.record(
                    "Cierre del proceso original tras relanzamiento",
                    "ok",
                    operation="relaunch_as_admin",
                )
                return
            tracer.record_issue(
                "error",
                "No se pudo iniciar con privilegios de administrador; UAC pudo cancelarse "
                "o fallar la elevación. La aplicación no continuará para evitar una copia "
                "incompleta.",
                step="Solicitud de elevación UAC",
                operation="relaunch_as_admin",
            )
            return
        with tracer.step("Inicio de la interfaz Flet", operation="ft.run"):
            ft.run(
                main,
                name="Migración a Windows 11",
                view=ft.AppView.FLET_APP,
            )
    except Exception as exc:
        tracer.record_issue(
            "error",
            str(exc),
            step="Inicio de la aplicación",
            error=exc,
        )
        raise
    finally:
        try:
            tracer.finalize()
        except OSError as exc:
            sys.stderr.write("No se pudo guardar el diagnóstico: {}\n".format(exc))
        _run_tracer = None
        if previous_trace_flag is None:
            os.environ.pop("TRASPASO_TRACE", None)
        else:
            os.environ["TRASPASO_TRACE"] = previous_trace_flag
        if previous_trace_path is None:
            os.environ.pop("TRASPASO_TRACE_PATH", None)
        else:
            os.environ["TRASPASO_TRACE_PATH"] = previous_trace_path
