"""Interfaz moderna de escritorio con Flet."""

import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import flet as ft

from .engine import (
    COPY_BLOCKS,
    MIN_FREE_MARGIN_BYTES,
    MigrationEngine,
    MigrationError,
    current_profile,
    current_user_name,
    detect_volumes,
    format_bytes,
    get_free_space_bytes,
    has_windows_profile,
    is_admin,
    list_profiles,
    open_browser_password_manager,
    relaunch_as_admin,
    valid_profile_path,
    validate_destination,
)
from .support_scripts import RESTORE_PS
from .transactions import latest_transaction, revert_transaction


class MigrationApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.running = False
        self.cancel_event = threading.Event()
        self._active_transaction = None
        self._active_operation = None
        self._exit_confirmation_open = False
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
        if not is_admin():
            self._log(
                "AVISO: la aplicación no se está ejecutando como administrador. "
                "Al iniciar una operación se solicitará elevación UAC."
            )

    def _build(self):
        self.page.title = "Traspasos | Migración a Windows 11"
        self.page.theme_mode = ft.ThemeMode.LIGHT
        self.page.theme = ft.Theme(color_scheme_seed=ft.Colors.INDIGO, use_material3=True)
        self.page.bgcolor = ft.Colors.GREY