"""Orquestación del informe, copia y generación de scripts."""

import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PureWindowsPath

from .reporting import (
    NO_AUTOMATIZADO_ALTERNATIVAS,
    OUTLOOK_OFFICE_VERSION_LABELS,
    OUTLOOK_PROFILE_REGISTRY_PATHS,
    _outlook_office_version,
    _offline_os_and_system,
    _windows_long_path,
    build_report,
    write_report,
)
from .support_scripts import (
    CHROMIUM_CACHE_DIRECTORIES,
    CHROMIUM_PROFILE_FILES,
    FIREFOX_CACHE_DIRECTORIES,
    FIREFOX_PROFILE_FILES,
    PROGRAMS_DIRECTORY_NAME,
    PROGRAM_INVENTORY_NAME,
    create_support_scripts,
)
from .transactions import remove_empty_directory


ROOT_EXCLUDES = {
    "windows", "program files", "program files (x86)", "programdata", "users",
    "usuarios", "$recycle.bin", "system volume information", "recovery",
    "perflogs", "documents and settings", "boot", "efi", "msocache", "config.msi",
    "$windows.~bt", "$windows.~ws",
    "archivos de programa", "archivos de programa (x86)", "windows.old",
    "pagefile.sys", "hiberfil.sys", "swapfile.sys", "bootmgr", "dumpstack.log.tmp",
}
PACKAGE_EXCLUDED_FILES = frozenset({"outlook.exe"})
OUTLOOK_PST_EXCLUDED_DIRS = {
    "windows", "windows.old", "$recycle.bin",
    "system volume information", "recovery", "perflogs", "config.msi",
    "cache", "cache2", "caches", "offlinecache", "startupcache", "code cache",
    "gpu cache", "gpucache", "shadercache", "shader-cache", "dawncache",
    "cachestorage", "crashes", "thumbnails", "crashpad", "temp", "tmp",
    "temporary internet files", "transactions", "transacciones", "transaction",
    "transacción", "migracionwindows11",
}
OUTLOOK_PST_EXCLUDED_RELATIVE_PATHS = (
    Path("ProgramData/Microsoft/Windows Defender Advanced Threat Protection"),
    Path("Program Files/Windows Defender Advanced Threat Protection"),
)
PROFILE_STANDARD = {
    "appdata", "application data", "cookies", "local settings", "ntuser.dat",
    "ntuser.dat.log1", "ntuser.dat.log2", "ntuser.ini", "sendto", "templates",
    "start menu", "recent", "print hood", "net hood",
    "configuración local", "datos de programa", "entorno de red", "impresoras",
    "menú inicio", "mis documentos", "plantillas", "reciente", "my documents",
}
PROFILE_UNLOCK_FOLDERS = (
    "Desktop", "Documents", "Downloads", "Pictures",
    "Music", "Videos", "Favorites",
)
LOCKED_SYSTEM_FILE_PATTERNS = (
    "NTUSER.DAT*", "USRCLASS.DAT*", "NTUSER.INI",
    "SAM", "SECURITY", "SYSTEM", "SOFTWARE", "DEFAULT", "COMPONENTS",
    "*.LOG1", "*.LOG2", "*.BLF", "*.REGTRANS-MS",
)
PROGRAM_EXCLUDES = {
    "common files", "windows", "windows defender", "windows mail",
    "windows media player", "windows nt", "microsoft", "microsoft shared",
    "internet explorer",
    "archivos comunes", "common files (x86)", "windowsapps",
    "windows defender advanced threat protection", "modifiablewindowsapps",
    "windows sidebar", "windows portable devices", "windows multimedia platform",
    "windows security", "dotnet", "msbuild", "reference assemblies",
}
PROGRAM_COPY_EXCLUDED_DIRS = frozenset({
    ".git", ".hg", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".venv", "__pycache__", "bower_components", "cache", "caches",
    "code cache", "crash reports", "crashpad", "env", "envs",
    "gpucache", "log", "logs", "node_modules", "shadercache", "temp",
    "tmp", "venv", "virtualenv",
})
COPY_BLOCKS = (
    ("root", "Carpetas de la raíz del disco"),
    ("programs", "Programas no Microsoft"),
    ("profile", "Perfil de usuario"),
    ("appdata", "AppData y marcadores"),
    ("outlook", "Outlook y certificados"),
)
APPDATA_SCOPES = ("Local", "Roaming", "LocalLow")
OUTLOOK_APPDATA_RELATIVE_PATHS = (
    Path("Local/Microsoft/Outlook"),
    Path("Roaming/Microsoft/Signatures"),
    Path("Roaming/Microsoft/Firmas"),
)
OUTLOOK_DOCUMENTS_DIRECTORY_NAMES = {
    "documents", "documentos",
}
APPDATA_VENDOR_GROUPS = {"microsoft", "google", "mozilla", "bravesoftware"}
APPDATA_IGNORED_DIRECTORY_NAMES = {
    "cache", "caches", "code cache", "crashpad", "gpucache",
    "packages", "shadercache", "temp", "tmp", "windows",
    "windowsapps", "connecteddevicesplatform", "credentials", "crypto",
    "protect", "vault", "oneauth", "identitycache", "identitycrl",
    "tokenbroker",
}
APPDATA_EXCLUDED_RELATIVE_PATHS = tuple(
    PureWindowsPath(path)
    for path in (
        r"Local\Google",
        r"Local\Thunderbird",
        r"Local\Microsoft\Outlook",
        r"Local\Microsoft\Edge",
        r"Roaming\Thunderbird",
        r"Roaming\Microsoft\Signatures",
        r"Roaming\Microsoft\Firmas",
        r"Roaming\Mozilla\Firefox",
        r"Local\BraveSoftware\Brave-Browser",
        r"Local\Opera Software",
        r"Roaming\Opera Software",
        r"Local\Vivaldi",
        r"Roaming\Vivaldi",
        r"Local\Yandex\YandexBrowser",
    )
)
APPDATA_EXTRA_EXCLUDED_FILES = (
    "Login Data*", "Cookies*", "logins.json", "logins-backup.json",
    "key4.db", "Local State", "credentials", "credentials.json", "token.json",
    "tokens.json", "passwords.csv",
)
CHROMIUM_CREDENTIAL_NOTICE = (
    "Chrome, Edge y Brave: se copian marcadores, historial, favicons, Web Data y Preferences; "
    "se excluyen Login Data (incluidos -wal/-journal), Cookies y cachés. Las contraseñas "
    "protegidas por DPAPI no se migran entre equipos; expórtelas a CSV o use la sincronización."
)
FIREFOX_CREDENTIAL_NOTICE = (
    "Firefox: se excluyen logins.json y key4.db porque sus claves no se pueden descifrar "
    "fiablemente en otro equipo/perfil. Use Firefox Sync o gestione las claves manualmente."
)
MIN_FREE_MARGIN_BYTES = 256 * 1024 * 1024
ROBOCOPY_CODE_DESCRIPTIONS = {
    0: "sin cambios ni archivos copiados",
    1: "se copiaron archivos",
    2: "se detectaron elementos adicionales en el destino",
    3: "se copiaron archivos y se detectaron elementos adicionales",
    4: "se detectaron discrepancias",
    5: "se copiaron archivos y se detectaron discrepancias",
    6: "se detectaron elementos adicionales y discrepancias",
    7: "se copiaron archivos, elementos adicionales y discrepancias",
}


def _is_reparse_point(path):
    try:
        info = os.lstat(path)
    except OSError:
        raise
    attributes = getattr(info, "st_file_attributes", 0)
    reparse_attribute = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & reparse_attribute)


def _appdata_candidate_is_excluded(relative):
    relative = PureWindowsPath(relative)
    parts = tuple(part.casefold() for part in relative.parts)
    if any(part in APPDATA_IGNORED_DIRECTORY_NAMES for part in parts):
        return True
    for excluded in APPDATA_EXCLUDED_RELATIVE_PATHS:
        excluded_parts = tuple(part.casefold() for part in excluded.parts)
        if (
            parts[:len(excluded_parts)] == excluded_parts
            or excluded_parts[:len(parts)] == parts
        ):
            return True
    return False


def _validated_appdata_extra_relative(relative):
    relative = PureWindowsPath(str(relative))
    if (
        relative.is_absolute()
        or relative.drive
        or len(relative.parts) < 2
        or relative.parts[0].casefold()
        not in {scope.casefold() for scope in APPDATA_SCOPES}
        or any(part in {".", ".."} for part in relative.parts)
        or _appdata_candidate_is_excluded(relative)
    ):
        raise MigrationError("La selección de AppData contiene una ruta no permitida.")
    return relative


def discover_appdata_folders(profile_path, on_error=None):
    appdata = Path(profile_path) / "AppData"
    try:
        if not appdata.is_dir() or _is_reparse_point(appdata):
            return []
    except OSError as exc:
        if on_error:
            on_error(appdata, exc)
        return []

    candidates = []
    for scope in APPDATA_SCOPES:
        scope_path = appdata / scope
        try:
            if not scope_path.is_dir() or _is_reparse_point(scope_path):
                continue
            folders = sorted(scope_path.iterdir(), key=lambda item: item.name.casefold())
        except OSError as exc:
            if on_error:
                on_error(scope_path, exc)
            continue
        for folder in folders:
            try:
                if not folder.is_dir() or _is_reparse_point(folder):
                    continue
            except OSError as exc:
                if on_error:
                    on_error(folder, exc)
                continue
            relative = PureWindowsPath(scope, folder.name)
            if folder.name.casefold() in APPDATA_VENDOR_GROUPS:
                try:
                    children = sorted(
                        folder.iterdir(), key=lambda item: item.name.casefold(),
                    )
                except OSError as exc:
                    if on_error:
                        on_error(folder, exc)
                    continue
                for child in children:
                    try:
                        child_is_directory = (
                            child.is_dir() and not _is_reparse_point(child)
                        )
                    except OSError as exc:
                        if on_error:
                            on_error(child, exc)
                        continue
                    child_relative = relative / child.name
                    if child_is_directory and not _appdata_candidate_is_excluded(
                        child_relative,
                    ):
                        candidates.append(str(child_relative))
            elif not _appdata_candidate_is_excluded(relative):
                candidates.append(str(relative))
    return candidates


def _normalize_diagnostic_message(value):
    message = str(value or "").strip()
    message = re.split(
        r"\s+causa probable\s*:", message, maxsplit=1, flags=re.IGNORECASE,
    )[0]
    message = re.sub(
        r"^\s*(?:(?:aviso informativo|aviso|warning|error)\s*:\s*)+",
        "",
        message,
        flags=re.IGNORECASE,
    )
    return " ".join(message.split()).casefold()


def _clean_warning_message(value):
    message = str(value or "").strip()
    message = re.sub(
        r"^\s*(?:aviso|warning)\s*:\s*",
        "",
        message,
        count=1,
        flags=re.IGNORECASE,
    )
    message = re.sub(
        r"\berror\s*:\s*",
        "Aviso informativo: ",
        message,
        flags=re.IGNORECASE,
    )
    message = re.sub(
        r"^(?:aviso informativo:\s*){2,}",
        "Aviso informativo: ",
        message,
        flags=re.IGNORECASE,
    )
    message = re.split(
        r"\s+causa probable\s*:", message, maxsplit=1, flags=re.IGNORECASE,
    )[0]
    return " ".join(message.split())


class StepTracer:
    """Escribe trazas JSONL y un resumen diagnóstico sin interferir con la migración."""

    def __init__(self, trace_enabled=None):
        self.trace_enabled = (
            trace_enabled if trace_enabled is not None
            else os.environ.get("TRASPASO_TRACE", "").casefold() in {"1", "true", "yes", "on"}
        )
        self._lock = threading.RLock()
        self._local = threading.local()
        self._issues = []
        self._issue_keys = {}
        self._last_diagnostic_counts = None
        self._output_errors = []
        self._closed = False
        self.source_root = None
        self.report_dir = None

        explicit_path = os.environ.get("TRASPASO_TRACE_PATH")
        session_id = "{}_{}".format(os.getpid(), time.time_ns())
        fallback_root = (
            Path(os.environ["LOCALAPPDATA"]) / "MigracionWindows11" / "Diagnosticos"
            if os.environ.get("LOCALAPPDATA")
            else Path(tempfile.gettempdir()) / "MigracionWindows11" / "Diagnosticos"
        )
        self.diagnostics_root = fallback_root
        self._persistence_disabled = False
        self.trace_path = (
            Path(explicit_path) if explicit_path
            else fallback_root / session_id / "traza_diagnostico.jsonl"
        )
        self._emergency_trace_path = (
            Path(tempfile.gettempdir()) / "MigracionWindows11" / "Diagnosticos"
            / session_id / "traza_diagnostico.jsonl"
        )
        self.diagnostic_path = self.trace_path.with_name("DIAGNOSTICO_FALLOS.txt")

    @property
    def current_step(self):
        return getattr(self._local, "step", "Aplicación")

    @property
    def current_path(self):
        return getattr(self._local, "path", None)

    def set_source_root(self, source_root):
        self.source_root = Path(source_root)

    def set_report_dir(self, report_dir):
        report_dir = Path(report_dir)
        try:
            report_dir.mkdir(parents=True, exist_ok=True)
            destination = report_dir / "traza_diagnostico.jsonl"
            if self.trace_path.resolve() != destination.resolve() and self.trace_path.exists():
                with self.trace_path.open("rb") as source, destination.open("ab") as target:
                    shutil.copyfileobj(source, target)
                self.trace_path.unlink()
            self.trace_path = destination
            self.diagnostic_path = report_dir / "DIAGNOSTICO_FALLOS.txt"
            self.report_dir = report_dir
        except OSError as exc:
            self._output_errors.append(
                "No se pudo mover la traza a {}: {}".format(report_dir, exc)
            )

    def _append_event(self, event):
        serialized = json.dumps(event, ensure_ascii=False) + "\n"
        if self.trace_enabled:
            try:
                sys.stdout.write(serialized)
                sys.stdout.flush()
            except (OSError, ValueError) as exc:
                self._output_errors.append(
                    "No se pudo mostrar el evento de traza en stdout: {}".format(exc)
                )
        if self._persistence_disabled:
            return
        try:
            trace_path = Path(_windows_long_path(self.trace_path))
            trace_path.parent.mkdir(parents=True, exist_ok=True)
            with trace_path.open("a", encoding="utf-8") as trace:
                trace.write(serialized)
        except OSError as exc:
            self._output_errors.append(
                "No se pudo escribir {}: {}".format(self.trace_path, exc)
            )
            if self.trace_path == self._emergency_trace_path:
                return
            previous = self.trace_path
            try:
                emergency = self._emergency_trace_path
                emergency_path = Path(_windows_long_path(emergency))
                emergency_path.parent.mkdir(parents=True, exist_ok=True)
                previous_path = Path(_windows_long_path(previous))
                if previous_path.exists():
                    with previous_path.open("rb") as source, emergency_path.open("ab") as target:
                        shutil.copyfileobj(source, target)
                self.trace_path = emergency
                self.diagnostic_path = emergency.with_name("DIAGNOSTICO_FALLOS.txt")
                with emergency_path.open("a", encoding="utf-8") as trace:
                    trace.write(serialized)
            except OSError as fallback_error:
                self._output_errors.append(
                    "Tampoco se pudo escribir la traza de emergencia: {}".format(fallback_error)
                )

    def record(
        self, step, status, operation=None, path=None, detail="", duration_ms=None,
        diagnosis=None, error=None, exit_code=None,
    ):
        event = {
            "timestamp": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "step": str(step),
            "operation": operation,
            "status": status,
            "duration_ms": duration_ms,
            "path": str(path) if path is not None else None,
            "detail": str(detail) if detail else "",
        }
        if diagnosis:
            event["diagnostico"] = diagnosis
        if exit_code is not None:
            event["exit_code"] = exit_code
        if error is not None:
            event["error_original"] = str(error)
            if self.trace_enabled and isinstance(error, BaseException):
                event["traceback"] = "".join(
                    traceback.format_exception(type(error), error, error.__traceback__)
                )
        with self._lock:
            self._append_event(event)
        return event

    @staticmethod
    def diagnose_failure(error=None, message="", path=None, operation=None, exit_code=None):
        original = " ".join(
            value for value in (str(error or ""), str(message or "")) if value
        )
        text = original.casefold()
        path_text = str(path or "")
        code = getattr(error, "winerror", None) or getattr(error, "errno", None)
        match = re.search(r"winerror\s+(\d+)", text, re.IGNORECASE)
        if code is None and match:
            code = int(match.group(1))

        if code == 5 or isinstance(error, PermissionError) or any(
            marker in text for marker in ("access is denied", "acceso denegado")
        ):
            cause = "Acceso denegado: la cuenta actual no puede leer o modificar la ruta."
            action = "Comprueba la elevación y los permisos NTFS; cierra la aplicación si mantiene la ruta abierta."
        elif code == 3:
            cause = "Windows no encuentra la ruta; el volumen pudo desconectarse o la ruta cambiar."
            action = "Reconecta el disco y verifica la ruta exacta antes de reintentar."
        elif code == 32 or any(
            marker in text for marker in (
                "sharing violation", "archivo en uso", "archivo está siendo usado",
                "archivo esta siendo usado", "archivo está siendo utilizado",
            )
        ):
            blocked_path = (path_text + " " + original).casefold()
            likely_processes = []
            for markers, process_name in (
                (("chrome",), "chrome.exe"),
                (("msedge", "microsoft\\edge", "\\edge\\"), "msedge.exe"),
                (("brave",), "brave.exe"),
                (("firefox",), "firefox.exe"),
                (("outlook",), "outlook.exe"),
                (("thunderbird",), "thunderbird.exe"),
                (("winword", "\\word\\", "microsoft word"), "winword.exe"),
                (("excel",), "excel.exe"),
                (("powerpnt", "powerpoint"), "powerpnt.exe"),
            ):
                if any(marker in blocked_path for marker in markers):
                    likely_processes.append(process_name)
            if likely_processes:
                process_list = ", ".join(likely_processes)
                cause = (
                    "Otro proceso mantiene el archivo abierto o bloqueado; por la ruta, "
                    "podría ser: {}.".format(process_list)
                )
                action = "Cierra {} y vuelve a ejecutar ese paso.".format(process_list)
            else:
                cause = "Otro proceso mantiene el archivo abierto o bloqueado."
                action = "Cierra la aplicación que usa el archivo y vuelve a ejecutar ese paso."
        elif code == 2 or isinstance(error, FileNotFoundError):
            cause = "El archivo o directorio ya no existe o no estaba disponible al recorrerlo."
            action = "Confirma que el origen sigue conectado; si fue un archivo temporal, puede omitirse."
        elif "cancel" in text:
            cause = "La operación se detuvo porque se solicitó su cancelación."
            action = "Si faltan datos, vuelve a iniciar el bloque correspondiente."
        elif any(
            marker in text for marker in (
                "unable to find", "could not find", "cannot find",
                "not found", "was not found",
                "no se encuentra", "no se encontró", "no se encontro",
                "no pudo encontrar", "no se pudo encontrar",
                "no ha podido encontrar", "no se ha podido encontrar",
                "no se pudo localizar", "no existe la clave",
                "the system was unable to find",
            )
        ) and any(marker in text for marker in ("registry", "registro", "clave", "value")):
            cause = "La clave de Registro no existe en esa versión de Office o no está en el hive consultado."
            action = "Comprueba el hive y la versión; se puede continuar sin exportar esa clave."
        elif "archivo de perfil no encontrado" in text:
            cause = (
                "El perfil no contiene ese archivo; puede ser normal si el navegador "
                "no lo ha creado o no se ha usado."
            )
            action = (
                "Comprueba si el perfil se utiliza; si no, no hace falta corregir nada. "
                "Si se esperaba ese dato, abre el navegador y vuelve a revisar el perfil."
            )
        elif any(
            marker in text for marker in (
                "no tiene letra ni punto de acceso",
                "sin letra ni punto de acceso",
                "no tiene letra asignada",
            )
        ):
            cause = "El volumen está detectado, pero Windows no ofrece una ruta de acceso directa."
            action = (
                "Asigna una letra o un punto de montaje desde Administración de discos "
                "si necesitas abrir o migrar ese volumen."
            )
        elif any(
            marker in text for marker in (
                "no se pudo acceder a su raíz",
                "no se pudo comprobar el acceso",
                "no accesible",
                "no se pudo consultar el espacio total/libre",
            )
        ):
            cause = (
                "El volumen aparece conectado, pero su raíz o sus datos de espacio "
                "no pudieron consultarse."
            )
            action = (
                "Comprueba que el disco esté conectado y desbloqueado, y que la cuenta "
                "tenga permisos; vuelve a consultar el inventario."
            )
        elif len(path_text) >= 240 or "max_path" in text or "path too long" in text:
            cause = "La ruta se acerca o supera el límite tradicional de longitud de Windows."
            action = "Acorta la ruta de origen/destino o usa una unidad con una ruta base más corta."
        elif "migracion_" in path_text.casefold() and any(
            marker in text for marker in ("paquete previo", "paquete anterior", "omitido")
        ):
            cause = "Se detectó un paquete previo dentro del origen y se omitió para no copiarlo otra vez."
            action = "Mantén los paquetes anteriores fuera de la raíz que se está migrando."
        elif any(
            marker in (path_text + " " + text).casefold()
            for marker in ("reparse", "junction", "punto de reanálisis", "unión")
        ):
            cause = "La ruta es un punto de reanálisis, enlace o unión que se omite para evitar recorridos inseguros."
            action = "Comprueba el destino real de la unión y copia su contenido de forma explícita si corresponde."
        elif exit_code is not None and exit_code != 0:
            is_robocopy = str(operation or "").casefold().startswith("robocopy")
            if is_robocopy and 0 < exit_code < 8:
                cause = "Robocopy devolvió un código informativo (0-7), no un fallo de copia."
                action = "No se requiere acción salvo que la interfaz indique archivos omitidos."
            elif is_robocopy and exit_code >= 8:
                cause = (
                    "Robocopy devolvió un código de fallo real (>= 8; código {})."
                    .format(exit_code)
                )
                action = (
                    "Consulta la ruta y los errores del bloque; revisa permisos, espacio y "
                    "si otra aplicación mantiene archivos abiertos."
                )
            else:
                cause = "El comando terminó con un código de salida distinto de cero."
                action = "Revisa la salida del comando y los permisos/ruta; corrige la causa y reintenta el paso."
        else:
            cause = "No se pudo identificar una causa específica automáticamente."
            action = "Revisa el error original, la ruta, los permisos y el espacio disponible."
        return {"causa_probable": cause, "accion_sugerida": action}

    def record_issue(
        self, status, message, step=None, path=None, error=None, operation=None,
        exit_code=None,
    ):
        step = step or self.current_step
        path = path if path is not None else self.current_path
        original_message = str(error if error is not None else message)
        if status == "aviso":
            original_message = _clean_warning_message(original_message)
        diagnosis = self.diagnose_failure(
            None if status == "aviso" else error,
            original_message if status == "aviso" else message,
            path, operation, exit_code,
        )
        key = (
            (
                status,
                str(step).casefold(),
                diagnosis["causa_probable"].casefold(),
            )
            if status == "aviso" else
            (
                status, step, str(path or "").casefold(),
                diagnosis["causa_probable"].casefold(),
            )
        )
        with self._lock:
            issue = self._issue_keys.get(key)
            if issue is not None:
                return issue
            issue = {
                "_key": key,
                "estado": status,
                "paso": str(step),
                "operacion": operation,
                "ruta": str(path) if path is not None else "",
                "error_original": original_message,
                **diagnosis,
            }
            self._issues.append(issue)
            self._issue_keys[key] = issue
            self.record(
                step, status, operation, path,
                detail=original_message if status == "aviso" else message,
                diagnosis=diagnosis,
                error=None if status == "aviso" else error,
                exit_code=exit_code,
            )
            return issue

    def begin_step(self, step, operation=None, path=None, detail=""):
        previous_step = self.current_step
        previous_path = self.current_path
        path = path if path is not None else previous_path
        token = {
            "step": str(step),
            "operation": operation,
            "path": path,
            "started": time.monotonic(),
            "previous_step": previous_step,
            "previous_path": previous_path,
        }
        self._local.step = token["step"]
        self._local.path = path
        self.record(step, "inicio", operation, path, detail=detail)
        if path is not None and len(str(path)) >= 240:
            self.record_issue(
                "aviso",
                "Ruta de {} con longitud de {} caracteres.".format(step, len(str(path))),
                step=step,
                path=path,
            )
        return token

    def end_step(
        self, token, status="ok", detail="", error=None, exit_code=None,
        record_issue=True,
    ):
        duration_ms = round((time.monotonic() - token["started"]) * 1000, 3)
        diagnosis = None
        if status in {"aviso", "error"}:
            if record_issue:
                issue = self.record_issue(
                    status,
                    str(error) if error is not None else detail or token["step"],
                    step=token["step"],
                    path=token["path"],
                    error=error,
                    operation=token["operation"],
                    exit_code=exit_code,
                )
                diagnosis = {
                    "causa_probable": issue["causa_probable"],
                    "accion_sugerida": issue["accion_sugerida"],
                }
        self.record(
            token["step"], status, token["operation"], token["path"],
            detail=_clean_warning_message(detail) if status == "aviso" else detail,
            duration_ms=duration_ms, diagnosis=diagnosis,
            error=_clean_warning_message(error) if status == "aviso" and error is not None else error,
            exit_code=exit_code,
        )
        self._local.step = token["previous_step"]
        self._local.path = token["previous_path"]

    @contextmanager
    def step(self, step, operation=None, path=None, detail=""):
        token = self.begin_step(step, operation, path, detail)
        try:
            yield token
        except Exception as exc:
            self.end_step(token, "error", str(exc), error=exc)
            raise
        else:
            self.end_step(token)

    def run_subprocess(
        self, command, step, path=None, nonzero_status="error",
        status_for_result=None, record_issue_for_result=None, **kwargs,
    ):
        operation = Path(str(command[0])).name
        token = self.begin_step(
            step, operation, path,
            detail="Comando: {}".format(subprocess.list2cmdline([str(part) for part in command])),
        )
        try:
            result = subprocess.run(command, **kwargs)
        except OSError as exc:
            self.end_step(token, "error", str(exc), error=exc)
            raise
        status = (
            status_for_result(result) if status_for_result
            else "ok" if result.returncode == 0 else nonzero_status
        )
        output = result.stderr.strip() or result.stdout.strip()
        detail = "Código de salida: {}".format(result.returncode)
        if output:
            detail += " | " + output
        self.end_step(
            token, status, detail,
            error=output or "Código de salida {}".format(result.returncode)
            if status != "ok" else None,
            exit_code=result.returncode,
            record_issue=(
                record_issue_for_result(result)
                if record_issue_for_result is not None else True
            ),
        )
        return result

    @staticmethod
    def _write_text_atomically(path, contents):
        path = Path(path)
        long_path = Path(_windows_long_path(path))
        long_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(long_path.parent),
                prefix=long_path.name + ".",
                suffix=".tmp",
                delete=False,
            ) as output:
                temporary_path = Path(output.name)
                output.write(contents)
                output.flush()
                os.fsync(output.fileno())
            os.replace(
                _windows_long_path(temporary_path),
                _windows_long_path(long_path),
            )
        except OSError as exc:
            if temporary_path is not None:
                try:
                    Path(_windows_long_path(temporary_path)).unlink(missing_ok=True)
                except OSError as cleanup_error:
                    raise OSError(
                        "{}; tampoco se pudo retirar el temporal {}: {}".format(
                            exc, temporary_path, cleanup_error,
                        )
                    ) from exc
            raise

    def write_diagnostics(self):
        if self._persistence_disabled:
            return self.diagnostic_path
        issues = self.issues()
        errors = [issue for issue in issues if issue["estado"] == "error"]
        warnings = [issue for issue in issues if issue["estado"] == "aviso"]
        counts = (len(errors), len(warnings))
        if counts != self._last_diagnostic_counts:
            self.record(
                "Conteo final del diagnóstico",
                "ok",
                operation="diagnostic_summary",
                detail="Fallos detectados: {}; avisos relevantes: {}.".format(*counts),
            )
            self._last_diagnostic_counts = counts
        lines = [
            "DIAGNÓSTICO AUTOMÁTICO DE FALLOS Y AVISOS",
            "=" * 44,
            "Traza detallada: {}".format(self.trace_path),
            "",
        ]
        if errors:
            lines.append("Fallos detectados: {}".format(len(errors)))
        else:
            lines.append("No se detectaron fallos.")
        lines.append("Avisos relevantes: {}".format(len(warnings)))
        for index, issue in enumerate(issues, 1):
            lines.extend([
                "",
                "{}. {} — {}".format(index, issue["estado"].upper(), issue["paso"]),
                "   Operación: {}".format(issue.get("operacion") or "no especificada"),
                "   Ruta: {}".format(issue.get("ruta") or "no disponible"),
                "   Error original: {}".format(issue["error_original"]),
                "   Causa probable: {}".format(issue["causa_probable"]),
                "   Acción sugerida: {}".format(issue["accion_sugerida"]),
            ])
        for output_error in self._output_errors:
            lines.extend(["", "AVISO DE SALIDA DE DIAGNÓSTICO: " + output_error])
        lines.append("")
        try:
            self._write_text_atomically(self.diagnostic_path, "\n".join(lines))
        except OSError as exc:
            self._output_errors.append(
                "No se pudo escribir {}: {}".format(self.diagnostic_path, exc)
            )
            emergency_trace = self._emergency_trace_path
            emergency_diagnostic = emergency_trace.with_name("DIAGNOSTICO_FALLOS.txt")
            try:
                current_trace = Path(_windows_long_path(self.trace_path))
                fallback_trace = Path(_windows_long_path(emergency_trace))
                if current_trace != fallback_trace and current_trace.exists():
                    fallback_trace.parent.mkdir(parents=True, exist_ok=True)
                    with current_trace.open("rb") as source, fallback_trace.open("ab") as target:
                        shutil.copyfileobj(source, target)
                self.trace_path = emergency_trace
                self.diagnostic_path = emergency_diagnostic
                lines[2] = "Traza detallada: {}".format(self.trace_path)
                lines.extend([
                    "",
                    "AVISO DE SALIDA DE DIAGNÓSTICO: {}".format(self._output_errors[-1]),
                ])
                self._write_text_atomically(self.diagnostic_path, "\n".join(lines))
            except OSError as fallback_error:
                self._output_errors.append(
                    "Tampoco se pudo escribir el diagnóstico de emergencia: {}".format(
                        fallback_error,
                    )
                )
                try:
                    sys.stderr.write(self._output_errors[-1] + "\n")
                    sys.stderr.flush()
                except (OSError, ValueError):
                    pass
                raise OSError(self._output_errors[-1]) from fallback_error
        return self.diagnostic_path

    def delete_diagnostics(self):
        with self._lock:
            root = self.diagnostics_root
            expected_parent = root.parent
            if (
                root.name.casefold() != "diagnosticos"
                or expected_parent.name.casefold() != "migracionwindows11"
            ):
                raise ValueError("La ruta de diagnósticos no es una carpeta administrada.")
            try:
                root.resolve().relative_to(expected_parent.resolve())
            except (OSError, RuntimeError, ValueError) as exc:
                raise ValueError("La ruta de diagnósticos no es segura para borrar.") from exc

            for directory in (expected_parent, root):
                try:
                    info = os.lstat(directory)
                except FileNotFoundError:
                    continue
                attributes = getattr(info, "st_file_attributes", 0)
                if stat.S_ISLNK(info.st_mode) or attributes & 0x400:
                    raise ValueError(
                        "Se rechazó borrar una carpeta de diagnóstico que es un punto de "
                        "reanálisis: " + str(directory)
                    )

            removed = root.exists()
            if removed:
                if not root.is_dir():
                    raise ValueError("La ruta de diagnósticos no es una carpeta.")
                shutil.rmtree(root)
            self._persistence_disabled = True
            remove_empty_directory(expected_parent)
            return removed

    def finalize(self):
        if not self._closed:
            self.record("Cierre de la aplicación", "ok", detail="La aplicación terminó.")
            self._closed = True
        return self.write_diagnostics()

    def output_paths(self):
        if self._persistence_disabled:
            return {
                "traza_diagnostico": "",
                "diagnostico_fallos": "",
            }
        return {
            "traza_diagnostico": str(self.trace_path),
            "diagnostico_fallos": str(self.diagnostic_path),
        }

    def issues(self):
        with self._lock:
            return [
                {key: value for key, value in issue.items() if key != "_key"}
                for issue in self._issues
            ]

    def clear_issues(self):
        with self._lock:
            self._issues.clear()
            self._issue_keys.clear()
            self._last_diagnostic_counts = None

    def synchronize_summary(self, summary):
        failures = list(summary.get("fallos", []))
        warnings = list(summary.get("avisos", []))

        def matches(issue, item, status):
            if issue["estado"] != status:
                return False
            issue_path = str(issue.get("ruta") or "").casefold()
            item_path = str(item.get("ruta") or "").casefold()
            if issue_path and item_path:
                return issue_path == item_path
            issue_step = str(issue.get("paso") or "").casefold()
            item_step = str(item.get("bloque") or "").casefold()
            original = str(issue.get("error_original") or "").casefold()
            cause = str(item.get("causa") or item.get("error_original") or "").casefold()
            return bool(
                issue_step and item_step and issue_step == item_step
                or original and cause and (original in cause or cause in original)
            )

        issues = self.issues()
        for failure in failures:
            if not any(matches(issue, failure, "error") for issue in issues):
                self.record_issue(
                    "error",
                    failure.get("causa", "Fallo sin descripción."),
                    step=failure.get("bloque", "Operación"),
                    path=failure.get("ruta"),
                )
                issues = self.issues()
        for warning in warnings:
            if not any(
                issue["estado"] == "aviso"
                and _normalize_diagnostic_message(issue["error_original"])
                == _normalize_diagnostic_message(warning)
                for issue in issues
            ):
                self.record_issue(
                    "aviso",
                    str(warning),
                    step="Resumen del traspaso",
                )
                issues = self.issues()

        reconciled_failures = []
        used_failures = set()
        for issue in issues:
            if issue["estado"] != "error":
                continue
            match_index = next((
                index for index, failure in enumerate(failures)
                if index not in used_failures and matches(issue, failure, "error")
            ), None)
            existing = failures[match_index] if match_index is not None else {}
            if match_index is not None:
                used_failures.add(match_index)
            reconciled_failures.append({
                **existing,
                "bloque": existing.get("bloque") or issue["paso"],
                "ruta": existing.get("ruta") or issue.get("ruta", ""),
                "causa": existing.get("causa") or issue["error_original"],
                "reintento": existing.get("reintento") or issue["accion_sugerida"],
                "causa_probable": issue["causa_probable"],
                "accion_sugerida": issue["accion_sugerida"],
            })

        summary["fallos"] = reconciled_failures
        summary["avisos"] = list(dict.fromkeys(
            "{} Causa probable: {} Acción sugerida: {}".format(
                issue["error_original"],
                issue["causa_probable"],
                issue["accion_sugerida"],
            )
            for issue in issues if issue["estado"] == "aviso"
        ))
        if reconciled_failures and summary.get("estado") != "Cancelado":
            summary["estado"] = "Fallido"


def _registry_key_missing(result):
    output = " ".join(
        value for value in (
            getattr(result, "stderr", "") or "",
            getattr(result, "stdout", "") or "",
        ) if value
    ).casefold()
    return any(
        marker in output for marker in (
            "unable to find", "could not find", "cannot find",
            "not found", "was not found",
            "no se encuentra", "no se encontró", "no se encontro",
            "no pudo encontrar", "no se pudo encontrar",
            "no ha podido encontrar", "no se ha podido encontrar",
            "no se pudo localizar", "no existe la clave",
            "el sistema no ha podido encontrar",
            "the system was unable to find",
        )
    )


class MigrationError(Exception):
    pass


def _is_windows_config_tree(path):
    parts = tuple(part.casefold() for part in PureWindowsPath(str(path)).parts)
    return any(
        parts[index:index + 3] == ("windows", "system32", "config")
        for index in range(max(0, len(parts) - 2))
    )


def is_locked_system_file(path):
    """Indica si una ruta es una hive del Registro o un archivo de sistema bloqueado."""
    if _is_windows_config_tree(path):
        return True

    name = Path(path).name.casefold()
    return (
        name.startswith(("ntuser.dat", "usrclass.dat"))
        or name == "ntuser.ini"
        or name in {
            "sam", "security", "system", "software", "default", "components",
        }
        or name.endswith((".log1", ".log2", ".blf", ".regtrans-ms"))
    )


def _is_missing_path_error(error):
    return (
        isinstance(error, (FileNotFoundError, NotADirectoryError))
        or getattr(error, "winerror", None) == 3
        or getattr(error, "errno", None) == 2
    )


def _strip_windows_long_path(path):
    value = os.fspath(path)
    if value[:8].casefold() == "\\\\?\\unc\\":
        return "\\\\" + value[8:]
    if value.startswith("\\\\?\\"):
        return value[4:]
    return value


def _path_key(path):
    value = _strip_windows_long_path(path)
    return os.path.normcase(os.path.abspath(value))


def unlock_profile_folder(profile_path, log, tracer=None):
    """Concede lectura administrativa solo al perfil offline y carpetas de usuario conocidas."""
    profile_path = Path(profile_path)
    if not is_admin():
        log(
            "AVISO: no se cambiarán permisos del perfil sin elevación; se continuará "
            "con las rutas accesibles."
        )
        return False
    if (
        profile_path.parent.name.casefold() not in {"users", "usuarios"}
        or is_locked_system_file(profile_path)
    ):
        log("AVISO: se omitió el desbloqueo por no ser una carpeta de perfil válida: "
            + str(profile_path))
        return False

    targets = [(profile_path, False)]
    targets.extend(
        (profile_path / name, True) for name in PROFILE_UNLOCK_FOLDERS
    )
    username = (os.environ.get("USERNAME") or "").strip()
    commands_succeeded = True
    for target, recursive in targets:
        if is_locked_system_file(target):
            continue
        try:
            attributes = getattr(os.lstat(target), "st_file_attributes", 0)
        except FileNotFoundError:
            continue
        except PermissionError:
            log(
                "AVISO: acceso restringido al comprobar {}; se intentará actualizar "
                "los permisos y se continuará con el resto del perfil.".format(target)
            )
            attributes = 0
        except OSError as exc:
            log("AVISO: no se pudo comprobar la carpeta de usuario {}: {}".format(
                target, exc,
            ))
            commands_succeeded = False
            continue
        if attributes & 0x400:
            continue
        if target != profile_path:
            try:
                details = target.stat()
            except FileNotFoundError:
                continue
            except PermissionError:
                log(
                    "AVISO: acceso restringido al inspeccionar {}; se continuará con el "
                    "intento de desbloqueo y con el resto del perfil.".format(target)
                )
                details = None
            except OSError as exc:
                log("AVISO: no se pudo comprobar la carpeta de usuario {}: {}".format(
                    target, exc,
                ))
                commands_succeeded = False
                continue
            if details is not None and not stat.S_ISDIR(details.st_mode):
                continue

        takeown = ["takeown.exe", "/F", str(target), "/A"]
        permission = "(OI)(CI)(RX)" if recursive else "RX"
        icacls_cmds = [
            ["icacls.exe", str(target), "/grant", "*S-1-5-32-544:" + permission],
        ]
        if username:
            icacls_cmds.append(
                ["icacls.exe", str(target), "/grant", "{}:{}".format(username, permission)]
            )
        if recursive:
            takeown.extend(["/R", "/D", "Y"])
            for cmd in icacls_cmds:
                cmd.append("/T")
        for cmd in icacls_cmds:
            cmd.extend(["/C", "/Q"])

        for command in [takeown] + icacls_cmds:
            try:
                if tracer is not None:
                    result = tracer.run_subprocess(
                        command,
                        "Preparación de permisos del perfil",
                        path=target,
                        nonzero_status="aviso",
                        capture_output=True,
                        text=True,
                        errors="replace",
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        check=False,
                    )
                else:
                    result = subprocess.run(
                        command,
                        capture_output=True,
                        text=True,
                        errors="replace",
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        check=False,
                    )
            except OSError as exc:
                log("AVISO: no se pudo ejecutar {} para {}: {}".format(
                    Path(command[0]).stem, target, exc,
                ))
                commands_succeeded = False
                continue
            if result.returncode:
                detail = result.stderr.strip() or result.stdout.strip()
                log("AVISO: {} no pudo actualizar permisos de {}{}.".format(
                    Path(command[0]).stem, target,
                    ": " + detail if detail else "",
                ))
                commands_succeeded = False

    if commands_succeeded:
        log("Permisos de lectura preparados para el perfil y las carpetas de usuario.")
    return commands_succeeded


def _is_reparse_point(path, details=None):
    if details is None:
        details = os.lstat(_windows_long_path(path))
    attributes = getattr(details, "st_file_attributes", 0)
    return bool(attributes & 0x400)


def detect_volumes():
    """Unidades accesibles, priorizando discos con un perfil de Windows."""
    drives = []
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.GetLogicalDrives.restype = ctypes.c_uint
        bitmask = kernel32.GetLogicalDrives()
        get_drive_type = kernel32.GetDriveTypeW
        get_drive_type.argtypes = [ctypes.c_wchar_p]
        get_drive_type.restype = ctypes.c_uint
    except (AttributeError, OSError):
        return []
    system_drive = os.path.normcase(os.environ.get("SystemDrive", "").rstrip("\\/"))
    for index in range(26):
        if not (bitmask & (1 << index)):
            continue
        letter = chr(ord("A") + index)
        root = letter + ":\\"
        try:
            drive_type = get_drive_type(root)
            if (
                drive_type not in (2, 3, 4)
                or os.path.normcase(root.rstrip("\\/")) == system_drive
                or not os.path.isdir(root)
            ):
                continue
        except OSError:
            continue
        try:
            has_profile = has_windows_profile(root)
        except OSError:
            has_profile = False
        drives.append((not has_profile, root))
    drives.sort(key=lambda drive: (drive[0], drive[1].casefold()))
    return [root for _, root in drives]


def _profiles_directory(volume):
    root = Path(volume)
    return next((p for p in (root / "Users", root / "Usuarios") if p.is_dir()), None)


def has_windows_profile(volume):
    """Indica si la unidad contiene la carpeta estándar de perfiles de Windows."""
    return _profiles_directory(volume) is not None


def list_profiles(volume):
    users_dir = _profiles_directory(volume)
    if users_dir is None:
        return []
    excluded = {"public", "default", "default user", "all users", "defaultuser0"}
    return sorted(
        (p.name for p in users_dir.iterdir() if p.is_dir() and p.name.lower() not in excluded),
        key=str.casefold,
    )


def current_profile():
    return Path(os.environ.get("USERPROFILE", str(Path.home())))


def current_user_name():
    return current_profile().name


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def relaunch_as_admin():
    """Relanza el proceso actual con privilegios de administrador mediante UAC."""
    if is_admin():
        return True
    if getattr(sys, "frozen", False):
        executable = sys.executable
        params = subprocess.list2cmdline(sys.argv[1:])
        cwd = os.getcwd()
    else:
        executable = sys.executable
        script_args = [os.path.abspath(sys.argv[0])] + sys.argv[1:]
        params = subprocess.list2cmdline(script_args)
        cwd = os.getcwd()
    try:
        rc = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", executable, params, cwd, 1,
        )
        return int(rc) > 32
    except (AttributeError, OSError):
        return False


def format_bytes(num_bytes):
    if num_bytes is None:
        return "no disponible"
    value = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return "{:.1f} {}".format(value, unit) if unit != "B" else "{} B".format(int(value))
        value /= 1024.0


def get_free_space_bytes(target_path):
    """Devuelve bytes libres o None si el volumen no se puede consultar."""
    try:
        probe = Path(target_path)
        while True:
            if probe.exists():
                break
            parent = probe.parent
            if parent == probe:
                return None
            probe = parent
        return shutil.disk_usage(str(probe)).free
    except (OSError, ValueError):
        return None


@contextmanager
def offline_hive(profile_path, log, tracer=None):
    hive = profile_path / "NTUSER.DAT"
    try:
        hive_exists = stat.S_ISREG(hive.stat().st_mode)
    except FileNotFoundError:
        hive_exists = False
    except OSError as exc:
        detail = "No se pudo acceder a NTUSER.DAT: {}".format(exc)
        log("AVISO: " + detail)
        yield None, detail
        return
    if not hive_exists:
        log("No se encontró NTUSER.DAT; el informe señalará las consultas offline no disponibles.")
        yield None, "No se encontró NTUSER.DAT en el perfil seleccionado."
        return
    mount = "TraspasoOffline_" + str(os.getpid())
    try:
        command = ["reg.exe", "load", "HKU\\" + mount, str(hive)]
        if tracer is not None:
            result = tracer.run_subprocess(
                command,
                "Carga del hive offline",
                path=hive,
                capture_output=True,
                text=True,
                errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            result = subprocess.run(
                command,
                capture_output=True, text=True, errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
    except OSError as exc:
        detail = "No se pudo cargar NTUSER.DAT: " + str(exc)
        log("AVISO: " + detail)
        yield None, detail
        return
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "reg load falló."
        log("No se pudo cargar NTUSER.DAT: " + detail)
        yield None, "No se pudo cargar NTUSER.DAT: " + detail
        return
    log("NTUSER.DAT cargado temporalmente para consultar el perfil offline.")
    try:
        import winreg
        root = winreg.OpenKey(winreg.HKEY_USERS, mount)
        try:
            yield root, None
        finally:
            root.Close()
    finally:
        try:
            command = ["reg.exe", "unload", "HKU\\" + mount]
            if tracer is not None:
                unload = tracer.run_subprocess(
                    command,
                    "Descarga del hive offline",
                    path=command[-1],
                    nonzero_status="aviso",
                    capture_output=True,
                    text=True,
                    errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                unload = subprocess.run(
                    command,
                    capture_output=True, text=True, errors="replace",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
        except OSError as exc:
            log("AVISO: no se pudo descargar el hive offline: " + str(exc))
            unload = None
        if unload is not None and unload.returncode:
            detail = unload.stderr.strip() or unload.stdout.strip() or "reg unload devolvió error."
            log(
                "AVISO: no se pudo descargar {}. Si sigue montado, ejecute manualmente "
                "`reg unload {}`. Detalle: {}".format(command[-1], command[-1], detail)
            )
        elif unload is not None:
            log("NTUSER.DAT descargado correctamente.")


class MigrationEngine:
    def __init__(
        self, source_root, profile_path, profile_name, destination, offline, blocks,
        cert_password, log, progress=None, cancel_event=None, tracer=None,
        status_callback=None,
    ):
        self.source_root = Path(source_root)
        self.profile_path = Path(profile_path)
        self.profile_name = profile_name
        self.destination = Path(destination)
        self.offline = offline
        self.blocks = blocks
        self.cert_password = cert_password
        self.tracer = tracer or StepTracer()
        self.tracer.set_source_root(self.source_root)
        self._log_callback = log
        self.log = self._log_with_diagnostics
        self.progress = progress
        self.status_callback = status_callback
        self.cancel_event = cancel_event
        self.failures = []
        self.block_results = []
        self.current_block = "Informe"
        self.copy_stats = {}
        self.estimated_seconds = None
        self.operation_started = None
        self.preparation_warnings = []
        self._profile_unlock_attempted = False
        self.appdata_extra_paths = None

    def _log_with_diagnostics(self, message):
        message = str(message)
        normalized = message.lstrip().casefold()
        if (
            normalized.startswith(("aviso:", "error"))
            and "causa probable:" not in normalized
        ):
            status = "error" if normalized.startswith("error") else "aviso"
            issue = self.tracer.record_issue(
                status,
                message,
                step=self.tracer.current_step,
                path=self.tracer.current_path,
            )
            message += "\nCausa probable: {} Acción sugerida: {}".format(
                issue["causa_probable"], issue["accion_sugerida"],
            )
        self._log_callback(message)

    def _notify_status(self, message, progress_value=None):
        if self.status_callback is not None:
            self.status_callback(message, progress_value)

    def check_capacity_fits(self, required_bytes):
        """Comprueba si required_bytes + margen caben en el disco de destino."""
        needed = (
            int(required_bytes) + MIN_FREE_MARGIN_BYTES
            if required_bytes is not None else None
        )
        free_bytes = get_free_space_bytes(self.destination)
        if free_bytes is None or needed is None:
            return True, free_bytes, needed
        return free_bytes >= needed, free_bytes, needed

    def execute(self):
        self.operation_started = time.monotonic()
        token = self.tracer.begin_step(
            "Ejecución de migración",
            operation="MigrationEngine.execute",
            path=self.destination,
        )
        try:
            summary = self._execute_inner()
        except Exception as exc:
            exception_text = str(exc).strip().casefold()
            existing_error = any(
                issue["estado"] == "error"
                and bool(exception_text)
                and bool(str(issue["error_original"]).strip())
                and (
                    exception_text
                    in str(issue["error_original"]).strip().casefold()
                    or str(issue["error_original"]).strip().casefold()
                    in exception_text
                )
                for issue in self.tracer.issues()
            )
            self.tracer.end_step(
                token,
                "error",
                str(exc),
                error=exc,
                record_issue=not existing_error,
            )
            self._write_diagnostics_safely()
            raise
        self.tracer.end_step(token, detail="Proceso de extracción finalizado.")
        self._write_diagnostics_safely()
        summary.update(self.tracer.output_paths())
        if self.tracer.report_dir is not None:
            self._write_summary(summary, self.tracer.report_dir)
        return summary

    def _write_diagnostics_safely(self):
        try:
            self.tracer.write_diagnostics()
        except OSError as exc:
            self._log_callback(
                "AVISO: no se pudo guardar el documento de diagnóstico: {}".format(exc)
            )

    def generate_report_only(self, report_dir):
        report_dir = Path(report_dir)
        report_dir.mkdir(parents=True, exist_ok=True)
        self.destination = report_dir
        self.tracer.set_report_dir(report_dir)
        try:
            report = self._generate_report(report_dir)
        except Exception:
            self._write_diagnostics_safely()
            raise
        self._write_diagnostics_safely()
        return report

    def _generate_report(self, report_dir):
        with self.tracer.step(
            "Generación del informe del equipo",
            operation="build_report/write_report",
            path=report_dir,
        ):
            self.log(
                "PASO 0: recopilando inventario. No comenzará la copia hasta guardar "
                "INFORME_PC.html/.txt/.json y la guía manual."
            )
            if self.offline:
                with offline_hive(
                    self.profile_path, self.log, tracer=self.tracer,
                ) as (registry_root, offline_error):
                    with self.tracer.step(
                        "Inventario del sistema offline",
                        operation="_offline_os_and_system",
                        path=self.source_root,
                    ):
                        offline_system = _offline_os_and_system(
                            self.source_root, self.log, registry_root,
                            tracer=self.tracer,
                        )
                    with self.tracer.step(
                        "Construcción del informe",
                        operation="build_report",
                        path=self.source_root,
                    ):
                        report = build_report(
                            self.source_root, self.profile_path, self.profile_name,
                            registry_root, True, offline_error, offline_system,
                        )
                    self._add_browser_credential_notice(report)
                    with self.tracer.step(
                        "Escritura de informes",
                        operation="write_report",
                        path=report_dir,
                    ):
                        write_report(report, report_dir)
            else:
                import winreg
                with self.tracer.step(
                    "Construcción del informe",
                    operation="build_report",
                    path=self.source_root,
                ):
                    report = build_report(
                        self.source_root, self.profile_path, self.profile_name,
                        winreg.HKEY_CURRENT_USER, False,
                    )
                self._add_browser_credential_notice(report)
                with self.tracer.step(
                    "Escritura de informes",
                    operation="write_report",
                    path=report_dir,
                ):
                    write_report(report, report_dir)
            self.log(
                "Informes guardados: INFORME_PC.html (lectura fácil), "
                "INFORME_PC.txt, INFORME_PC.json y "
                "GUIA_PASOS_MANUALES.html/.txt."
            )
            return report

    def _execute_inner(self):
        self._notify_status("Comprobando permisos y preparando el perfil de origen…")
        with self.tracer.step(
            "Comprobación de privilegios",
            operation="is_admin",
        ):
            admin = is_admin()
        if self.offline and not admin:
            self.log(
                "AVISO: la extracción continuará sin privilegios elevados; las rutas "
                "protegidas y el Registro offline podrían quedar incompletos."
            )
        source_token = self.tracer.begin_step(
            "Comprobación de unidad de origen",
            operation="stat",
            path=self.source_root,
        )
        try:
            source_is_dir = stat.S_ISDIR(self.source_root.stat().st_mode)
        except FileNotFoundError:
            source_is_dir = False
        except OSError as exc:
            self.log("AVISO: no se pudo comprobar la unidad de origen: " + str(exc))
            source_is_dir = False
        if not source_is_dir:
            self.tracer.end_step(
                source_token, "error", "La raíz no existe o no está accesible.",
            )
            raise MigrationError("La raíz de origen no existe o no está accesible.")
        self.tracer.end_step(source_token)
        try:
            source_resolved = self.source_root.resolve()
            destination_resolved = self.destination.resolve()
            if source_resolved == destination_resolved:
                raise MigrationError("El destino no puede ser la raíz del disco de origen.")
            if self.offline:
                if os.path.commonpath([str(source_resolved), str(destination_resolved)]).lower() == str(source_resolved).lower():
                    raise MigrationError("El destino no puede estar dentro del disco de origen.")
        except ValueError:
            pass
        with self.tracer.step(
            "Preparación del destino",
            operation="mkdir",
            path=self.destination,
        ):
            self.destination.mkdir(parents=True, exist_ok=True)
            report_dir = self.destination / "00_Informe_Equipo"
            report_dir.mkdir(parents=True, exist_ok=True)
        self.tracer.set_report_dir(report_dir)
        with self.tracer.step(
            "Preparación del perfil offline",
            operation="unlock_profile_folder",
            path=self.profile_path,
        ):
            self._prepare_profile_access()

        self._notify_status("Generando el informe e inventariando el equipo…")
        report = self._generate_report(report_dir)
        self.block_results.append({
            "bloque": "Informe del equipo",
            "estado": "Completado",
            "detalle": (
                "INFORME_PC.html, INFORME_PC.txt, INFORME_PC.json y "
                "GUIA_PASOS_MANUALES.html/.txt guardados "
                "antes de iniciar las copias."
            ),
        })

        self._notify_status("Estimando el tamaño y comprobando el espacio disponible…")
        self.log("Calculando tamaño a traspasar y comprobando espacio libre en destino…")
        with self.tracer.step(
            "Estimación del tamaño y espacio disponible",
            operation="_estimate_copy_bytes",
            path=self.source_root,
        ):
            try:
                total_bytes = self._estimate_copy_bytes()
            except OSError as exc:
                total_bytes = None
                self._record_preparation_warning(self.source_root, exc)
                self.log("AVISO: no se pudo medir el tamaño de los datos: " + str(exc))

        fits, free_bytes, needed_bytes = self.check_capacity_fits(total_bytes)
        if free_bytes is None:
            self.log(
                "AVISO: no se pudo consultar el espacio libre del destino; "
                "se comprobó el acceso de escritura, pero no se pudo validar la capacidad."
            )
        self.log(
            "Tamaño estimado: {} | Necesario (con margen): {} | Libre en destino: {}.".format(
                format_bytes(total_bytes),
                format_bytes(needed_bytes),
                format_bytes(free_bytes),
            )
        )
        if not fits:
            raise MigrationError(
                "No hay espacio suficiente en el disco de destino. "
                "Estimado a copiar: {} (necesario con margen: {}), libre: {}.".format(
                    format_bytes(total_bytes),
                    format_bytes(needed_bytes),
                    format_bytes(free_bytes),
                )
            )

        if self.preparation_warnings:
            report["limitaciones"] = list(dict.fromkeys(
                report.get("limitaciones", []) + self.preparation_warnings,
            ))
            with self.tracer.step(
                "Actualización del informe con avisos",
                operation="write_report",
                path=report_dir,
            ):
                write_report(report, report_dir)

        write_speed = self._measure_destination_write_speed() if total_bytes else None
        if total_bytes and write_speed:
            self.estimated_seconds = self._estimate_total_duration(
                total_bytes / write_speed,
            )
            self.log(
                "Duración total prevista aproximada: {}.".format(
                    self._format_duration(self.estimated_seconds),
                )
            )
        else:
            self.log(
                "No se pudo calcular una duración prevista fiable; se mostrará el tiempo transcurrido."
            )
        self._report_progress()

        self._notify_status("Preparando la copia de datos…")
        self._copy_all(report)
        elapsed = time.monotonic() - self.operation_started
        self._report_progress()
        if self.estimated_seconds is not None:
            self.log(
                "Duración total prevista: {} | duración real hasta completar las copias: {}.".format(
                    self._format_duration(self.estimated_seconds),
                    self._format_duration(elapsed),
                )
            )
        summary = self._build_summary(report)
        self._write_summary(summary, report_dir)
        self.log("Proceso finalizado." + (
            " Se detectaron fallos; consulte el resumen final." if self.failures
            else " Todas las tareas seleccionadas terminaron."
        ))
        return summary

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

    def _estimate_copy_bytes(self):
        unreadable = [0]
        unreadable_examples = []
        walk_errors = []

        def record_unreadable(path, error, include_missing=False):
            if _is_missing_path_error(error):
                if not include_missing:
                    return
            unreadable[0] += 1
            if len(unreadable_examples) < 3:
                unreadable_examples.append("{} ({})".format(path, error))

        def record_walk_error(error):
            path = getattr(error, "filename", None) or self.source_root
            if _is_missing_path_error(error):
                return
            walk_errors.append((path, error))
            if self.offline and isinstance(error, PermissionError):
                try:
                    relative = Path(
                        _strip_windows_long_path(error.filename)
                    ).relative_to(Path(_strip_windows_long_path(self.profile_path)))
                except (TypeError, ValueError):
                    relative = ()
                if relative and relative[0].casefold() in {
                    name.casefold() for name in PROFILE_UNLOCK_FOLDERS
                }:
                    self._request_profile_unlock()
            record_unreadable(
                path,
                error,
            )

        def scan_is_reparse_point(path, include_missing=False):
            try:
                attributes = getattr(
                    os.lstat(_windows_long_path(path)), "st_file_attributes", 0,
                )
            except (FileNotFoundError, NotADirectoryError) as exc:
                if include_missing:
                    record_unreadable(path, exc, include_missing=True)
                return None
            except OSError as exc:
                record_unreadable(path, exc)
                return None
            return bool(attributes & 0x400)

        def scan_is_dir(path, include_missing=False):
            if scan_is_reparse_point(path, include_missing=include_missing) is not False:
                return False
            try:
                return stat.S_ISDIR(os.stat(_windows_long_path(path)).st_mode)
            except (FileNotFoundError, NotADirectoryError) as exc:
                if include_missing:
                    record_unreadable(path, exc, include_missing=True)
                return False
            except OSError as exc:
                record_unreadable(path, exc)
                return False

        def tree_size(path, excluded_dirs=(), file_names=None, extensions=None,
                      excluded_paths=(), report_missing=False,
                      top_level_files_only=False, excluded_extensions=()):
            path = Path(_windows_long_path(path, force=True))
            excluded_names = {name.casefold() for name in excluded_dirs}
            allowed_names = (
                {name.casefold() for name in file_names} if file_names is not None else None
            )
            allowed_extensions = (
                {extension.casefold() for extension in extensions}
                if extensions is not None else None
            )
            blocked_extensions = {
                extension.casefold() for extension in excluded_extensions
            }
            excluded = {
                _path_key(item)
                for item in excluded_paths
            }
            if scan_is_reparse_point(path, include_missing=report_missing) is not False:
                return 0
            try:
                details = os.stat(_windows_long_path(path))
                path_is_file = stat.S_ISREG(details.st_mode)
                path_is_dir = stat.S_ISDIR(details.st_mode)
            except (FileNotFoundError, NotADirectoryError) as exc:
                if report_missing:
                    record_unreadable(path, exc, include_missing=True)
                return 0
            except OSError as exc:
                record_unreadable(path, exc)
                return 0
            if path_is_file:
                if (
                    is_locked_system_file(path)
                    or path.name.casefold() in PACKAGE_EXCLUDED_FILES
                ):
                    return 0
                candidates = [path]
            elif path_is_dir:
                candidates = []
                for current, dirs, names in os.walk(
                    _windows_long_path(path, force=True),
                    onerror=record_walk_error,
                ):
                    dirs[:] = [
                        name for name in dirs
                        if name.casefold() not in excluded_names
                        and not name.casefold().startswith("migracion_")
                        and _path_key(Path(current) / name) not in excluded
                        and scan_is_reparse_point(Path(current) / name) is False
                    ]
                    candidates.extend(
                        Path(current) / name for name in names
                        if (
                            name.casefold() not in PACKAGE_EXCLUDED_FILES
                            and not is_locked_system_file(Path(current) / name)
                            and (
                                not top_level_files_only
                                or _path_key(current) == _path_key(path)
                            )
                        )
                    )
            else:
                return 0
            size = 0
            for item in candidates:
                try:
                    if _path_key(item) in excluded:
                        continue
                    if (
                        is_locked_system_file(item)
                        or item.name.casefold() in PACKAGE_EXCLUDED_FILES
                    ):
                        continue
                    if scan_is_reparse_point(item) is not False:
                        continue
                    if allowed_names is not None and item.name.casefold() not in allowed_names:
                        continue
                    if allowed_extensions is not None and item.suffix.casefold() not in allowed_extensions:
                        continue
                    if item.suffix.casefold() in blocked_extensions:
                        continue
                    size += os.stat(_windows_long_path(item)).st_size
                except OSError as exc:
                    record_unreadable(item, exc, include_missing=True)
            return size

        total = 0
        if self.blocks.get("root"):
            for item in self._iterdir(self.source_root, warn_only=True):
                if item.name.casefold().startswith("migracion_"):
                    self.tracer.record_issue(
                        "aviso",
                        "Paquete previo omitido durante la estimación.",
                        step="Estimación del tamaño y espacio disponible",
                        path=item,
                        operation="skip previous package",
                    )
                    continue
                if (
                    not is_locked_system_file(item)
                    and item.name.casefold() not in PACKAGE_EXCLUDED_FILES
                    and item.name.casefold() not in ROOT_EXCLUDES
                ):
                    total += tree_size(
                        item,
                        excluded_paths=(self.destination,),
                        report_missing=True,
                    )

        if self.blocks.get("programs"):
            for root_name in (
                "Program Files", "Program Files (x86)",
                "Archivos de programa", "Archivos de programa (x86)",
            ):
                root = self.source_root / root_name
                if not scan_is_dir(root):
                    continue
                for folder in self._iterdir(root, warn_only=True):
                    lower = folder.name.casefold()
                    if (
                        scan_is_dir(folder, include_missing=True)
                        and not is_locked_system_file(folder)
                        and lower not in PROGRAM_EXCLUDES
                        and lower not in PROGRAM_COPY_EXCLUDED_DIRS
                        and not lower.startswith("windows ")
                        and not lower.startswith("microsoft ")
                        and not lower.startswith("migracion_")
                    ):
                        total += tree_size(
                            folder,
                            excluded_dirs=PROGRAM_COPY_EXCLUDED_DIRS,
                            excluded_paths=(self.destination,),
                            report_missing=True,
                        )

        if self.blocks.get("profile"):
            for item in self._iterdir(self.profile_path, warn_only=True):
                lower = item.name.casefold()
                if lower.startswith("migracion_") and scan_is_dir(item):
                    continue
                if not is_locked_system_file(item) and lower not in PROFILE_STANDARD:
                    total += tree_size(
                        item,
                        excluded_paths=(self.destination,),
                        report_missing=True,
                    )

        if self.blocks.get("appdata"):
            appdata = self.profile_path / "AppData"
            cache_names = {
                "cache", "code cache", "gpu cache", "shadercache",
                "grshadercache", "dawncache", "crashpad", "cachestorage",
            }
            google_root = appdata / "Local" / "Google"
            if scan_is_dir(google_root):
                total += tree_size(
                    google_root,
                    excluded_dirs=cache_names,
                    excluded_paths=(
                        self.destination,
                        google_root / "Chrome",
                    ),
                )
            for relative in (
                Path("Local/Thunderbird"),
                Path("Roaming/Thunderbird"),
            ):
                total += tree_size(appdata / relative, excluded_paths=(self.destination,))

            for selected in self._ensure_extra_appdata_paths():
                relative = _validated_appdata_extra_relative(selected)
                total += tree_size(
                    appdata.joinpath(*relative.parts),
                    excluded_dirs=cache_names,
                    excluded_paths=(self.destination,),
                    report_missing=True,
                )

            for browser_root in (
                appdata / "Local/Google/Chrome",
                appdata / "Local/Microsoft/Edge",
                appdata / "Local/BraveSoftware/Brave-Browser",
            ):
                if scan_is_dir(browser_root):
                    total += tree_size(
                        browser_root,
                        excluded_dirs=CHROMIUM_CACHE_DIRECTORIES | {
                            "application", "installer", "setupmetrics",
                        },
                        file_names=CHROMIUM_PROFILE_FILES,
                        excluded_paths=(self.destination,),
                    )
            firefox_root = appdata / "Roaming/Mozilla/Firefox"
            total += tree_size(
                firefox_root / "profiles.ini",
                excluded_paths=(self.destination,),
            )
            total += tree_size(
                firefox_root,
                excluded_dirs=FIREFOX_CACHE_DIRECTORIES,
                file_names=FIREFOX_PROFILE_FILES,
                excluded_paths=(self.destination,),
            )

        if self.blocks.get("outlook"):
            pst_excluded_paths = (
                self.destination,
                self.profile_path / "AppData" / OUTLOOK_APPDATA_RELATIVE_PATHS[0],
                *(
                    self.profile_path / name
                    for name in OUTLOOK_DOCUMENTS_DIRECTORY_NAMES
                    if self.blocks.get("profile")
                ),
                *(
                    self.source_root / relative
                    for relative in OUTLOOK_PST_EXCLUDED_RELATIVE_PATHS
                ),
            )
            total += tree_size(
                self.source_root,
                excluded_dirs=OUTLOOK_PST_EXCLUDED_DIRS,
                extensions={".pst"},
                excluded_paths=pst_excluded_paths,
                report_missing=True,
            )
            for relative in OUTLOOK_APPDATA_RELATIVE_PATHS:
                total += tree_size(
                    self.profile_path / "AppData" / relative,
                    excluded_paths=(self.destination,),
                )

        if walk_errors:
            self._record_warning_summary(
                "Estimación del tamaño",
                len(walk_errors),
                [
                    "{} ({})".format(path, error)
                    for path, error in walk_errors[:3]
                ],
                "se omitieron rutas durante os.walk; revise los errores originales indicados.",
            )
        if unreadable[0]:
            self._record_warning_summary(
                "Estimación del tamaño",
                unreadable[0],
                unreadable_examples,
                "no se pudieron leer algunos elementos durante el cálculo.",
            )
            self.log(
                "AVISO: {} elemento(s) no se pudieron medir; la previsión puede variar."
                .format(unreadable[0])
            )
        return total

    def _ensure_extra_appdata_paths(self):
        if self.appdata_extra_paths is None:
            self.appdata_extra_paths = [
                str(_validated_appdata_extra_relative(path))
                for path in self.blocks.get("appdata_extra", [])
            ]
            self.log(
                "Se copiarán {} carpetas adicionales de AppData seleccionadas."
                .format(len(self.appdata_extra_paths))
            )
        return self.appdata_extra_paths

    def _measure_destination_write_speed(self):
        probe_path = None
        chunks = [os.urandom(1024 * 1024) for _ in range(4)]
        started = time.monotonic()
        try:
            with tempfile.NamedTemporaryFile(
                prefix=".migration_speed_test_",
                dir=str(self.destination),
                delete=False,
            ) as probe:
                probe_path = Path(probe.name)
                for chunk in chunks:
                    probe.write(chunk)
                probe.flush()
                os.fsync(probe.fileno())
            elapsed = max(time.monotonic() - started, 0.001)
            return (4 * 1024 * 1024) / elapsed
        except OSError as exc:
            self.log("AVISO: no se pudo medir la velocidad del destino: " + str(exc))
            return None
        finally:
            if probe_path is not None:
                try:
                    probe_path.unlink(missing_ok=True)
                except OSError as exc:
                    self.log(
                        "AVISO: no se pudo eliminar el archivo temporal de medición {}: {}"
                        .format(probe_path, exc)
                    )

    def _estimate_total_duration(self, remaining_seconds):
        if self.operation_started is None:
            return remaining_seconds
        elapsed = max(0, time.monotonic() - self.operation_started)
        return elapsed + remaining_seconds

    def _report_progress(self):
        if self.progress is None or self.operation_started is None:
            return
        self.progress(
            time.monotonic() - self.operation_started,
            self.estimated_seconds,
        )

    def _add_browser_credential_notice(self, report):
        report.setdefault(
            "no_automatizado_y_alternativas",
            list(NO_AUTOMATIZADO_ALTERNATIVAS),
        )
        self.log("Información: " + CHROMIUM_CREDENTIAL_NOTICE)
        self.log("Información: " + FIREFOX_CREDENTIAL_NOTICE)

    def _copy_all(self, report):
        progress_total = len(COPY_BLOCKS) + 1
        with self.tracer.step(
            "Generación del inventario de programas",
            operation=PROGRAM_INVENTORY_NAME,
            path=self.destination / PROGRAMS_DIRECTORY_NAME / PROGRAM_INVENTORY_NAME,
        ):
            self._write_program_inventory(report)
        actions = {
            "root": self._copy_root,
            "programs": self._copy_programs,
            "profile": self._copy_profile,
            "appdata": self._copy_appdata,
            "outlook": lambda: self._copy_outlook(report),
        }
        for index, (key, label) in enumerate(COPY_BLOCKS):
            if self.cancel_event and self.cancel_event.is_set():
                self._mark_cancelled_blocks(COPY_BLOCKS[index:])
                return
            if not self.blocks.get(key):
                self.block_results.append({
                    "bloque": label, "estado": "Omitido",
                    "clave": key,
                    "detalle": "Desactivado en las opciones antes de ejecutar.",
                })
                self.log(label + ": omitido por selección.")
                self._notify_status(
                    label + ": omitido.",
                    (index + 1) / progress_total,
                )
                continue
            self._notify_status("Copiando bloque: " + label + "…")
            self._run_block(label, actions[key], key=key)
            self._notify_status(
                label + ": " + self.block_results[-1]["estado"] + ".",
                (index + 1) / progress_total,
            )
            if self.cancel_event and self.cancel_event.is_set():
                if self.block_results and self.block_results[-1]["bloque"] == label:
                    self.block_results[-1]["estado"] = "Cancelado"
                    self.block_results[-1]["detalle"] = (
                        "La cancelación se aplicó al terminar la carpeta que estaba copiándose."
                    )
                self._mark_cancelled_blocks(COPY_BLOCKS[index + 1:])
                return
        if self.cancel_event and self.cancel_event.is_set():
            return
        self._notify_status("Generando scripts de restauración…")
        scripts_result = self._run_block(
            "Scripts de restauración",
            lambda: create_support_scripts(
                self.destination,
                report,
                self.profile_name,
                source_profile_path=_strip_windows_long_path(self.profile_path),
                extra_appdata_paths=self.appdata_extra_paths or [],
            ),
            detail="Scripts .bat, .ps1 y configuración creados en 06_Scripts_Windows11.",
            key="scripts",
        )
        self._notify_status(
            "Scripts de restauración: " + scripts_result["estado"] + ".",
            1.0,
        )
        if scripts_result["estado"] == "Completado":
            self.log("Scripts de restauración y remapeo guardados en 06_Scripts_Windows11.")

    def _mark_cancelled_blocks(self, blocks):
        for key, label in blocks:
            if self.blocks.get(key):
                self.block_results.append({
                    "bloque": label,
                    "clave": key,
                    "estado": "Cancelado",
                    "detalle": "No se inició porque se solicitó cancelar la tarea.",
                })
        self.block_results.append({
            "bloque": "Scripts de restauración",
            "clave": "scripts",
            "estado": "Cancelado",
            "detalle": "No se generaron porque se solicitó cancelar la tarea.",
        })

    def _write_program_inventory(self, report):
        inventory_dir = self.destination / PROGRAMS_DIRECTORY_NAME
        inventory_dir.mkdir(parents=True, exist_ok=True)
        (inventory_dir / PROGRAM_INVENTORY_NAME).write_text(
            json.dumps(report.get("programas_no_microsoft", []), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _run_block(self, label, action, detail=None, key=None):
        self.current_block = label
        failures_before = len(self.failures)
        stats_before = self.copy_stats.get(
            label, {"completadas": 0, "fallidas": 0, "codigos": []},
        ).copy()
        stats_before["codigos"] = list(stats_before.get("codigos", []))
        token = self.tracer.begin_step(
            "Copia del bloque: " + label,
            operation=key or label,
            path=self.source_root,
        )
        try:
            action()
            failure_count = len(self.failures) - failures_before
            failed = failure_count > 0
            stats = self.copy_stats.get(label, {"completadas": 0, "fallidas": 0})
            operations = stats["completadas"] - stats_before["completadas"]
            errors = stats["fallidas"] - stats_before["fallidas"]
            codes = stats.get("codigos", [])[len(stats_before["codigos"]):]
            code_details = []
            for code in sorted(set(codes)):
                meaning = ROBOCOPY_CODE_DESCRIPTIONS.get(
                    code, "fallo real de Robocopy (código >= 8)",
                )
                code_details.append("{}: {}".format(code, meaning))
            robocopy_detail = (
                "Robocopy: {} operación(es) completada(s) y {} fallida(s).".format(
                    operations, errors,
                )
            )
            if code_details:
                robocopy_detail += " Códigos: " + "; ".join(code_details) + "."
            result = {
                "bloque": label,
                "clave": key,
                "estado": "Fallido" if failed else "Completado",
                "detalle": (
                    "Se registraron {} fallo(s). {}".format(
                        failure_count, robocopy_detail,
                    )
                    if failed else detail or (
                        robocopy_detail
                        if operations else
                        "No se encontraron elementos aplicables o no se necesitó ejecutar Robocopy."
                    )
                ),
            }
        except Exception as exc:
            failure = self._failure(
                label, str(exc),
                "Compruebe que el disco de origen y el destino siguen conectados, "
                "que tiene permisos y espacio libre. Vuelva a ejecutar la migración "
                "marcando solo este bloque.",
                source=self.source_root,
            )
            self.failures.append(failure)
            self.log("Falló el bloque " + label + ": " + str(exc))
            result = {"bloque": label, "clave": key, "estado": "Fallido", "detalle": str(exc)}
        self.tracer.end_step(
            token,
            "error" if result["estado"] == "Fallido" else "ok",
            detail=result["detalle"],
            record_issue=result["estado"] != "Fallido",
        )
        self.block_results.append(result)
        self.log(label + ": " + result["estado"] + ".")
        return result

    def _failure(self, block, reason, retry, source=None, record_issue=True):
        diagnosis = self.tracer.diagnose_failure(
            message=reason,
            path=source,
            operation=block,
        )
        if record_issue:
            self.tracer.record_issue(
                "error",
                reason,
                step=block,
                path=source,
                operation=block,
            )
        return {
            "bloque": block,
            "ruta": str(source) if source is not None else "",
            "causa": reason,
            "reintento": retry,
            **diagnosis,
        }

    def _record_permission_failure(self, path, error):
        path = Path(path)
        failure = self._failure(
            self.current_block,
            "Falta de permisos (WinError 5) al leer la carpeta: {}. {}".format(path, error),
            "Cierre la aplicación que pueda estar usando la carpeta y vuelva a intentarlo. "
            "Si el acceso sigue denegado, copie manualmente esta ruta al destino del bloque.",
            source=path,
        )
        self.failures.append(failure)
        self.log("Acceso denegado al leer {}: {}".format(path, error))

    def _request_profile_unlock(self):
        if self.offline and not self._profile_unlock_attempted:
            self._profile_unlock_attempted = True
            unlock_profile_folder(self.profile_path, self.log, self.tracer)

    def _prepare_profile_access(self):
        if not self.offline:
            return
        list(self._iterdir(self.profile_path, warn_only=True))
        for name in PROFILE_UNLOCK_FOLDERS:
            folder = self.profile_path / name
            try:
                details = folder.stat()
                if not stat.S_ISDIR(details.st_mode):
                    continue
                with os.scandir(folder):
                    pass
            except FileNotFoundError:
                continue
            except PermissionError:
                self._request_profile_unlock()
                try:
                    with os.scandir(folder):
                        pass
                except OSError as retry_exc:
                    self._record_preparation_warning(folder, retry_exc)
            except OSError as exc:
                self._record_preparation_warning(folder, exc)

    def _record_preparation_warning(self, path, error):
        warning = "Se omitió la ruta {} durante el inventario: {}".format(path, error)
        self._record_warning(warning)

    def _record_warning(self, warning):
        if warning not in self.preparation_warnings:
            self.preparation_warnings.append(warning)
            self.log("AVISO: " + warning)

    def _record_warning_summary(self, category, count, examples, detail):
        if not count:
            return
        message = "{}: se omitieron {} ruta(s). {}".format(category, count, detail)
        if examples:
            message += " Ejemplos: " + ", ".join(examples) + "."
        self._record_warning(message)

    def _iterdir(self, path, warn_only=False):
        path = Path(path)
        try:
            entries = list(Path(_windows_long_path(path)).iterdir())
        except PermissionError as exc:
            if self.offline and path == self.profile_path:
                self._request_profile_unlock()
                try:
                    entries = list(Path(_windows_long_path(path)).iterdir())
                except OSError as retry_exc:
                    self._record_preparation_warning(path, retry_exc)
                    if not warn_only and isinstance(retry_exc, PermissionError):
                        self._record_permission_failure(path, retry_exc)
                    return
            else:
                self._record_preparation_warning(path, exc)
                if not warn_only:
                    self._record_permission_failure(path, exc)
                return
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as exc:
            if _is_missing_path_error(exc):
                return
            self._record_preparation_warning(path, exc)
            return

        for entry in entries:
            if is_locked_system_file(entry):
                self.log("Omitido archivo del sistema o hive del Registro: " + str(entry))
                continue
            yield entry

    def _build_summary(self, report):
        warnings = list(dict.fromkeys(
            report.get("limitaciones", []) + self.preparation_warnings,
        ))
        cancelled = bool(self.cancel_event and self.cancel_event.is_set())
        if cancelled:
            warnings.append(
                "La copia parcial del paquete permanece en {} y no se puede restaurar hasta "
                "completar otra extracción. El origen no se ha movido ni "
                "eliminado; no hay cambios en el PC de destino que deshacer.".format(
                    self.destination,
                )
            )
        failed_blocks = [
            result["bloque"] for result in self.block_results
            if result.get("estado") == "Fallido"
        ]
        summary = {
            "estado": (
                "Cancelado" if cancelled else
                "Fallido" if self.failures else
                "Completado"
            ),
            "equipo_origen": self.profile_name,
            "origen": str(self.source_root),
            "destino": str(self.destination),
            "bloques": self.block_results,
            "fallos": self.failures,
            "avisos": [warning for warning in warnings if warning],
            "no_automatizado_y_alternativas": list(
                report.get(
                    "no_automatizado_y_alternativas",
                    NO_AUTOMATIZADO_ALTERNATIVAS,
                )
            ),
            "recomendacion_general": "",
        }
        self.tracer.synchronize_summary(summary)
        failed_blocks.extend(
            failure["bloque"] for failure in summary["fallos"]
            if failure.get("bloque") and failure["bloque"] not in failed_blocks
        )
        summary["recomendacion_general"] = (
            "La copia se detuvo de forma segura. Conserve o elimine manualmente el paquete parcial "
            "en el destino; los datos de origen permanecen intactos."
            if cancelled else
            "Para reintentar, vuelva a iniciar con el mismo origen y destino, "
            "desactive los bloques completados y active únicamente: {}. "
            "Robocopy conserva los archivos ya copiados y puede continuar la copia.".format(
                ", ".join(failed_blocks) or "la tarea que aparece como fallida",
            )
            if summary["fallos"] else
            "No se detectaron fallos. Conserve juntos el informe, los datos y la carpeta de scripts."
        )
        return summary

    def _write_summary(self, summary, report_dir):
        json_path = report_dir / "RESUMEN_TRASPASO.json"
        text_path = report_dir / "RESUMEN_TRASPASO.txt"
        summary["informe_txt"] = str(text_path)
        summary["informe_json"] = str(json_path)
        summary.update(self.tracer.output_paths())
        json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        lines = [
            "RESUMEN DEL TRASPASO",
            "=" * 20,
            "Estado: " + summary["estado"],
            "Origen: " + summary["origen"],
            "Destino: " + summary["destino"],
            "Traza de diagnóstico: " + summary["traza_diagnostico"],
            "Documento de fallos: " + summary["diagnostico_fallos"],
            "",
            "RESULTADO POR BLOQUE",
            "--------------------",
        ]
        for block in summary["bloques"]:
            lines.append("- {}: {}".format(block["bloque"], block["estado"]))
            lines.append("  " + block["detalle"])
        lines.extend(["", "FALLOS Y SOLUCIONES", "-------------------"])
        lines.append("Fallos detectados: {}".format(len(summary["fallos"])))
        if summary["fallos"]:
            for failure in summary["fallos"]:
                lines.extend([
                    "- Bloque: " + failure["bloque"],
                    "  Ruta: " + failure.get("ruta", ""),
                    "  Causa: " + failure["causa"],
                    "  Causa probable: " + failure.get("causa_probable", ""),
                    "  Reintento: " + failure["reintento"],
                    "  Acción sugerida: " + failure.get("accion_sugerida", ""),
                ])
        else:
            lines.append("No se detectaron fallos.")
        lines.extend(["", "NO AUTOMATIZADO Y ALTERNATIVAS", "-----------------------------"])
        lines.extend(
            "- " + item
            for item in summary.get(
                "no_automatizado_y_alternativas",
                NO_AUTOMATIZADO_ALTERNATIVAS,
            )
        )
        lines.extend(["", "AVISOS", "------"])
        lines.append("Avisos relevantes: {}".format(len(summary["avisos"])))
        lines.extend("- " + warning for warning in summary["avisos"])
        lines.extend(["", "RECOMENDACIÓN", "--------------", summary["recomendacion_general"], ""])
        text_path.write_text("\n".join(lines), encoding="utf-8")

    def _robocopy(
        self, source, target, exclude_dirs=None, files=None, exclude_files=None,
        include_outlook_files=False,
    ):
        if self.cancel_event and self.cancel_event.is_set():
            return
        source, target = Path(source), Path(target)
        if _is_windows_config_tree(source):
            self.log("Omitido archivo del sistema o hive del Registro: " + str(source))
            return
        try:
            source_is_dir = stat.S_ISDIR(
                os.stat(_windows_long_path(source, force=True)).st_mode
            )
        except (FileNotFoundError, NotADirectoryError):
            self.log("Omitido (no existe): " + str(source))
            return
        except PermissionError as exc:
            self._record_permission_failure(source, exc)
            return
        except OSError as exc:
            if _is_missing_path_error(exc):
                self.log("Omitido (no existe): " + str(source))
                return
            self._record_permission_failure(source, exc)
            return
        if not source_is_dir:
            if is_locked_system_file(source):
                self.log("Omitido archivo del sistema o hive del Registro: " + str(source))
            else:
                self.log("Omitido (no existe): " + str(source))
            return
        Path(_windows_long_path(target, force=True)).mkdir(parents=True, exist_ok=True)
        copy_mode = "/ZB" if is_admin() else "/Z"
        command = [
            "robocopy.exe",
            _strip_windows_long_path(_windows_long_path(source, force=True)),
            _strip_windows_long_path(_windows_long_path(target, force=True)),
        ]
        if files:
            command.extend(files)
        command.extend([
            "/E", copy_mode, "/R:2", "/W:2",
            "/COPY:DAT", "/DCOPY:DAT", "/XJ", "/MT:8", "/NP", "/NFL", "/NDL",
        ])
        excluded_files = list(LOCKED_SYSTEM_FILE_PATTERNS)
        excluded_files.extend(sorted(PACKAGE_EXCLUDED_FILES))
        if not include_outlook_files:
            excluded_files.extend(["*.pst", "*.ost"])
        excluded_files.extend(exclude_files or [])
        command.extend(["/XF"] + excluded_files)
        command.extend([
            "/XD",
            _strip_windows_long_path(
                _windows_long_path(
                    self.source_root / "Windows" / "System32" / "config",
                    force=True,
                )
            ),
        ])
        try:
            source_key = _path_key(source)
            target_key = _path_key(target)
            if os.path.commonpath([source_key, target_key]) == source_key:
                if target_key == source_key:
                    self.log("Omitido para evitar copiar una carpeta sobre sí misma: " + str(source))
                    return
                exclude_dirs = list(exclude_dirs or []) + [
                    Path(_windows_long_path(self.destination, force=True))
                ]
        except (OSError, ValueError):
            pass
        if exclude_dirs:
            command.extend(["/XD"] + [
                _strip_windows_long_path(_windows_long_path(path, force=True))
                if Path(path).is_absolute() else os.fspath(path)
                for path in exclude_dirs
            ])
        self.log("Copiando: " + str(source) + " -> " + str(target))
        trace_token = self.tracer.begin_step(
            "Ejecución de Robocopy",
            operation="robocopy.exe",
            path=source,
            detail=subprocess.list2cmdline(command),
        )
        process = None
        reader = None
        reader_started = False
        reader_joined = False
        reader_timeout_reported = False
        cancelled = False
        captured_output = []
        try:
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output_lines = queue.Queue()
            reader_errors = []

            def read_output():
                try:
                    if process.stdout is not None:
                        for output_line in process.stdout:
                            output_lines.put(output_line)
                except OSError as exc:
                    reader_errors.append(exc)

            reader = threading.Thread(target=read_output, daemon=True)
            reader.start()
            reader_started = True
            last_report = time.monotonic()
            while process.poll() is None:
                if (
                    not cancelled
                    and self.cancel_event
                    and self.cancel_event.is_set()
                    and process.poll() is None
                ):
                    cancelled = True
                    self.log("AVISO: cancelación solicitada; deteniendo Robocopy en " + str(source))
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                try:
                    line = output_lines.get(timeout=1)
                    if line.strip():
                        captured_output.append(line.strip())
                        self.log("  " + line.strip())
                except queue.Empty:
                    pass
                if time.monotonic() - last_report > 12:
                    self.log("  Robocopy sigue trabajando…")
                    last_report = time.monotonic()
                self._report_progress()
            reader.join(timeout=5)
            reader_joined = True
            if reader.is_alive():
                reader_timeout_reported = True
                reader_errors.append(
                    TimeoutError("El lector de salida de Robocopy superó los 5 segundos.")
                )
            while not output_lines.empty():
                line = output_lines.get()
                if line.strip():
                    captured_output.append(line.strip())
                    self.log("  " + line.strip())
            code = process.wait()
            if process.stdout is not None and not reader.is_alive():
                process.stdout.close()
            if reader_errors:
                self._record_warning_summary(
                    "Salida de Robocopy",
                    len(reader_errors),
                    ["{}: {}".format(source, reader_errors[0])],
                    "no se pudo leer toda la salida del proceso.",
                )
            if cancelled:
                detail = "Robocopy se detuvo tras recibir la solicitud de cancelación."
                self.tracer.end_step(
                    trace_token, "aviso", detail, exit_code=code,
                )
                self._record_warning(detail + " Ruta: " + str(source))
                return
            stats = self.copy_stats.setdefault(
                self.current_block,
                {"completadas": 0, "fallidas": 0, "codigos": []},
            )
            stats.setdefault("codigos", []).append(code)
            if code >= 8:
                stats["fallidas"] += 1
                reason = (
                    "Robocopy informó un error grave (código 16)."
                    if code & 16 else
                    "Robocopy informó un fallo real (código >= 8; código {}).".format(code)
                )
                if captured_output:
                    reason += " Salida de Robocopy: {}".format(
                        " | ".join(captured_output),
                    )
                self.failures.append(self._failure(
                    self.current_block,
                    "{} Origen: {}. Destino: {}.".format(reason, source, target),
                    "Compruebe que el disco está conectado y desbloqueado, que el usuario tiene "
                    "permiso de lectura/escritura y que el destino tiene espacio. Cierre los "
                    "programas que puedan bloquear archivos; si el acceso sigue denegado, copie "
                    "manualmente la carpeta indicada y vuelva a intentarlo en el bloque «{}».".format(
                        self.current_block,
                    ),
                    source=source,
                    record_issue=False,
                ))
                self.tracer.end_step(
                    trace_token,
                    "error",
                    detail=reason,
                    error=reason,
                    exit_code=code,
                )
                self.log("Robocopy devolvió un código de error ({}) en {}".format(code, source))
            else:
                stats["completadas"] += 1
                code_detail = ROBOCOPY_CODE_DESCRIPTIONS.get(
                    code, "resultado informativo fuera del rango estándar 0-7",
                )
                self.tracer.end_step(
                    trace_token,
                    detail="Robocopy finalizó con código informativo {}: {}.".format(
                        code, code_detail,
                    ),
                    exit_code=code,
                )
                self.log(
                    "Robocopy completado con código informativo {}: {}.".format(
                        code, code_detail,
                    )
                )
        except OSError as exc:
            self.tracer.end_step(
                trace_token, "error", str(exc), error=exc,
            )
            stats = self.copy_stats.setdefault(
                self.current_block,
                {"completadas": 0, "fallidas": 0, "codigos": []},
            )
            stats["fallidas"] += 1
            self.failures.append(self._failure(
                self.current_block,
                "No se pudo iniciar Robocopy: {}. Origen: {}. Destino: {}.".format(exc, source, target),
                "Confirme que Robocopy está disponible (Windows), que ambas rutas existen "
                "y que el destino admite escritura; vuelva a marcar solo el bloque «{}».".format(
                    self.current_block,
                ),
                source=source,
                record_issue=False,
            ))
            self.log("No se pudo iniciar Robocopy: " + str(exc))
        finally:
            if process is not None:
                try:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                except OSError as cleanup_error:
                    self.tracer.record_issue(
                        "aviso",
                        "No se pudo detener limpiamente Robocopy: {}".format(cleanup_error),
                        step="Cierre de Robocopy",
                        path=source,
                        operation="robocopy.exe",
                        error=cleanup_error,
                    )
                if reader is not None and reader_started and not reader_joined:
                    reader.join(timeout=5)
                    reader_joined = True
                if (
                    reader is not None
                    and reader.is_alive()
                    and not reader_timeout_reported
                ):
                    self.tracer.record_issue(
                        "aviso",
                        "El lector de salida de Robocopy no terminó en 5 segundos.",
                        step="Cierre de Robocopy",
                        path=source,
                        operation="robocopy.exe",
                    )
                if (
                    process.stdout is not None
                    and not process.stdout.closed
                    and (reader is None or not reader.is_alive())
                ):
                    try:
                        process.stdout.close()
                    except OSError as close_error:
                        self.tracer.record_issue(
                            "aviso",
                            "No se pudo cerrar la salida de Robocopy: {}".format(close_error),
                            step="Cierre de Robocopy",
                            path=source,
                            operation="robocopy.exe",
                            error=close_error,
                        )

    def _copy_root(self):
        target = self.destination / "01_Raiz_Disco"
        for item in self._iterdir(self.source_root):
            if self.cancel_event and self.cancel_event.is_set():
                break
            try:
                if item.name.casefold() in PACKAGE_EXCLUDED_FILES:
                    self.log("Omitido archivo excluido del paquete: " + str(item))
                    continue
                if item.name.casefold() in {
                    "program files", "program files (x86)",
                    "archivos de programa", "archivos de programa (x86)",
                }:
                    continue
                details = os.lstat(_windows_long_path(item))
                if _is_reparse_point(item, details):
                    self.log("Omitido punto de reanálisis: " + str(item))
                    continue
                if item.name.casefold() in ROOT_EXCLUDES:
                    continue
                if item.name.casefold().startswith("migracion_"):
                    self.tracer.record_issue(
                        "aviso",
                        "Paquete previo omitido dentro del origen.",
                        step="Copia de raíz del disco",
                        path=item,
                        operation="skip previous package",
                    )
                    self.log("AVISO: paquete previo omitido: " + str(item))
                    continue
                item_path = Path(_windows_long_path(item))
                if _path_key(item_path) == _path_key(self.destination):
                    self.log("Omitida la carpeta de destino.")
                    continue
                item_mode = details.st_mode
                if stat.S_ISDIR(item_mode):
                    self._robocopy(item_path, target / item.name)
                elif stat.S_ISREG(item_mode):
                    Path(_windows_long_path(target)).mkdir(parents=True, exist_ok=True)
                    self._robocopy(item.parent, target, files=[item.name])
            except OSError as exc:
                self._record_preparation_warning(item, exc)

    def _copy_programs(self):
        inventory_dir = self.destination / PROGRAMS_DIRECTORY_NAME
        Path(_windows_long_path(inventory_dir)).mkdir(parents=True, exist_ok=True)
        excluded_program_dirs = sorted(PROGRAM_COPY_EXCLUDED_DIRS)
        self.log(
            "En las carpetas de programas se omiten cachés, logs, entornos temporales "
            "(venv, node_modules) y metadatos de desarrollo."
        )
        roots = [self.source_root / "Program Files", self.source_root / "Program Files (x86)"]
        roots += [self.source_root / "Archivos de programa", self.source_root / "Archivos de programa (x86)"]
        unreadable = 0
        examples = []

        def record_unreadable(path, error):
            nonlocal unreadable
            unreadable += 1
            if len(examples) < 3:
                examples.append("{} ({})".format(path, error))

        for root in roots:
            if (
                root.name.casefold() in {
                    "archivos de programa", "archivos de programa (x86)",
                }
                and (self.source_root / "Program Files").exists()
            ):
                continue
            try:
                root_details = os.lstat(_windows_long_path(root))
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError as exc:
                record_unreadable(root, exc)
                continue
            if _is_reparse_point(root, root_details):
                self.tracer.record_issue(
                    "aviso",
                    "Se omite la raíz de Program Files por ser un punto de reanálisis.",
                    step="Copia de programas",
                    path=root,
                    operation="reparse point",
                )
                self.log("Se omitió una unión o punto de reanálisis de Program Files: " + str(root))
                continue
            try:
                root_mode = os.stat(_windows_long_path(root)).st_mode
            except OSError as exc:
                record_unreadable(root, exc)
                continue
            if not stat.S_ISDIR(root_mode):
                continue
            for folder in self._iterdir(root, warn_only=True):
                if self.cancel_event and self.cancel_event.is_set():
                    self._record_warning_summary(
                        "Carpetas de programas", unreadable, examples,
                        "se omitieron elementos inaccesibles; consulte {}.".format(
                            PROGRAM_INVENTORY_NAME,
                        ),
                    )
                    return
                lower = folder.name.casefold()
                if (
                    lower in PROGRAM_EXCLUDES
                    or lower in PROGRAM_COPY_EXCLUDED_DIRS
                    or lower.startswith("windows ")
                    or lower.startswith("microsoft ")
                    or lower.startswith("migracion_")
                ):
                    continue
                try:
                    folder_details = os.lstat(_windows_long_path(folder))
                    if _is_reparse_point(folder, folder_details):
                        self.tracer.record_issue(
                            "aviso",
                            "Se omite una carpeta de Program Files por ser un punto de reanálisis.",
                            step="Copia de programas",
                            path=folder,
                            operation="reparse point",
                        )
                        self.log("Omitido punto de reanálisis de Program Files: " + str(folder))
                        continue
                    folder_mode = os.stat(_windows_long_path(folder)).st_mode
                    if (
                        stat.S_ISDIR(folder_mode)
                        and lower not in PROGRAM_EXCLUDES
                        and lower not in PROGRAM_COPY_EXCLUDED_DIRS
                        and not lower.startswith("windows ")
                        and not lower.startswith("microsoft ")
                        and not lower.startswith("migracion_")
                    ):
                        self._robocopy(
                            folder,
                            inventory_dir / root.name / folder.name,
                            exclude_dirs=excluded_program_dirs,
                        )
                except OSError as exc:
                    record_unreadable(folder, exc)
        self._record_warning_summary(
            "Carpetas de programas", unreadable, examples,
            "se omitieron elementos inaccesibles; consulte {}.".format(
                PROGRAM_INVENTORY_NAME,
            ),
        )

    def _copy_profile(self):
        target = self.destination / "03_Perfil" / self.profile_name
        for item in self._iterdir(self.profile_path):
            if self.cancel_event and self.cancel_event.is_set():
                break
            try:
                details = os.lstat(_windows_long_path(item))
                if _is_reparse_point(item, details):
                    self.log("Omitido punto de reanálisis: " + str(item))
                    continue
                lower = item.name.casefold()
                if lower in PACKAGE_EXCLUDED_FILES:
                    self.log("Omitido archivo excluido del paquete: " + str(item))
                    continue
                if is_locked_system_file(item) or lower in PROFILE_STANDARD:
                    continue
                if lower.startswith("migracion_") and stat.S_ISDIR(details.st_mode):
                    self.log("Omitido paquete de migración anterior dentro del perfil: " + str(item))
                    continue
                if self._path_inside_destination(item):
                    self.log("Omitida la carpeta de destino dentro del perfil: " + str(item))
                    continue
                include_outlook_files = (
                    lower in OUTLOOK_DOCUMENTS_DIRECTORY_NAMES
                    or item.suffix.casefold() in {".pst", ".ost"}
                )
                if stat.S_ISDIR(details.st_mode):
                    excluded_migration_dirs = self._migration_package_directories(item)
                    self._robocopy(
                        item,
                        target / item.name,
                        exclude_dirs=excluded_migration_dirs,
                        include_outlook_files=include_outlook_files,
                    )
                elif stat.S_ISREG(details.st_mode):
                    self._robocopy(
                        item.parent,
                        target,
                        files=[item.name],
                        include_outlook_files=include_outlook_files,
                    )
            except PermissionError as exc:
                self._record_permission_failure(item, exc)
            except OSError as exc:
                self._record_preparation_warning(item, exc)

    def _migration_package_directories(self, root):
        excluded = []

        def on_walk_error(error):
            path = getattr(error, "filename", None) or root
            self._record_preparation_warning(path, error)

        for current, directories, _ in os.walk(
            _windows_long_path(root, force=True),
            topdown=True,
            onerror=on_walk_error,
        ):
            for name in list(directories):
                path = Path(current) / name
                try:
                    details = os.lstat(_windows_long_path(path, force=True))
                except FileNotFoundError:
                    directories.remove(name)
                    continue
                except OSError as exc:
                    self._record_preparation_warning(path, exc)
                    directories.remove(name)
                    continue
                if stat.S_ISLNK(details.st_mode) or _is_reparse_point(path, details):
                    directories.remove(name)
                    continue
                if name.casefold().startswith("migracion_"):
                    excluded.append(path)
                    directories.remove(name)
        return excluded

    def _copy_appdata(self):
        appdata = self.profile_path / "AppData"
        target = self.destination / "04_AppData" / self.profile_name
        cache_names = [
            "Cache", "Code Cache", "GPUCache", "ShaderCache", "GrShaderCache",
            "DawnCache", "Crashpad", "CacheStorage",
        ]
        if (appdata / "Local" / "Google").is_dir():
            google_root = appdata / "Local" / "Google"
            google_exclusions = cache_names + [
                google_root / "Chrome",
            ]
            excluded_names = {name.casefold() for name in cache_names}
            excluded_chrome_root = _path_key(google_root / "Chrome")
            has_copyable_files = False

            def on_google_walk_error(error):
                path = getattr(error, "filename", None) or google_root
                self._record_preparation_warning(path, error)

            for current, directories, filenames in os.walk(
                _windows_long_path(google_root, force=True),
                topdown=True,
                onerror=on_google_walk_error,
            ):
                current_path = Path(_strip_windows_long_path(current))
                kept_directories = []
                for name in directories:
                    child = current_path / name
                    if name.casefold() in excluded_names:
                        continue
                    if _path_key(child) == excluded_chrome_root:
                        continue
                    kept_directories.append(name)
                directories[:] = kept_directories
                if any(
                    not is_locked_system_file(current_path / name)
                    for name in filenames
                ):
                    has_copyable_files = True
                    break
            if has_copyable_files:
                self._robocopy(
                    google_root,
                    target / "Local" / "Google",
                    google_exclusions,
                )
        for relative in (
            Path("Local/Thunderbird"),
            Path("Roaming/Thunderbird"),
        ):
            if self.cancel_event and self.cancel_event.is_set():
                return
            source = appdata / relative
            if source.is_dir():
                self._robocopy(source, target / relative)
        self._copy_browser_data(appdata, target)
        for selected in self._ensure_extra_appdata_paths():
            if self.cancel_event and self.cancel_event.is_set():
                return
            relative = _validated_appdata_extra_relative(selected)
            source = appdata.joinpath(*relative.parts)
            if not source.is_dir() or _is_reparse_point(source):
                self.log(
                    "Omitida carpeta AppData adicional no disponible o enlazada: "
                    + str(source)
                )
                continue
            extra_target = target / "AppData_Adicional" / Path(*relative.parts)
            self._robocopy(
                source,
                extra_target,
                exclude_dirs=cache_names + ["Credentials", "Crypto", "Protect", "Vault"],
                exclude_files=APPDATA_EXTRA_EXCLUDED_FILES,
            )

    def _copy_browser_data(self, appdata, target):
        scan_issue_count = [0]
        scan_issue_examples = []

        def record_scan_issue(path, error):
            if _is_missing_path_error(error):
                return
            if isinstance(error, PermissionError):
                self._request_profile_unlock()
                return
            reason = str(error).casefold()
            if any(marker in reason for marker in (
                "archivo de perfil no encontrado",
                "archivo de perfil firefox no encontrado",
                "punto de reanálisis omitido",
                "no se encontraron perfiles compatibles",
            )):
                return
            scan_issue_count[0] += 1
            if len(scan_issue_examples) < 3:
                scan_issue_examples.append("{} ({})".format(path, error))

        def scan_directory(path):
            try:
                details = os.lstat(_windows_long_path(path))
            except OSError as exc:
                if not _is_missing_path_error(exc):
                    record_scan_issue(path, exc)
                return False
            if _is_reparse_point(path, details):
                record_scan_issue(path, "punto de reanálisis omitido")
                return False
            return stat.S_ISDIR(details.st_mode)

        def scan_file(path, report_missing=False):
            try:
                details = os.lstat(_windows_long_path(path))
            except OSError as exc:
                if _is_missing_path_error(exc):
                    if report_missing:
                        record_scan_issue(path, "archivo de perfil no encontrado")
                    return False
                elif getattr(exc, "errno", None) == 32 or getattr(exc, "winerror", None) == 32:
                    return True
                elif isinstance(exc, PermissionError):
                    self._request_profile_unlock()
                    try:
                        details = os.lstat(_windows_long_path(path))
                    except OSError:
                        return False
                else:
                    record_scan_issue(path, exc)
                    return False
            if _is_reparse_point(path, details):
                record_scan_issue(path, "punto de reanálisis omitido")
                return False
            if not stat.S_ISREG(details.st_mode):
                record_scan_issue(path, "no es un archivo regular")
                return False
            return True

        def scan_children(path):
            try:
                return [
                    Path(_strip_windows_long_path(item))
                    for item in Path(_windows_long_path(path)).iterdir()
                ]
            except OSError as exc:
                if not _is_missing_path_error(exc):
                    record_scan_issue(path, exc)
                return []

        def record_walk_error(error):
            record_scan_issue(
                getattr(error, "filename", None) or appdata,
                error,
            )

        chromium_roots = (
            (
                "Chrome",
                appdata / "Local" / "Google" / "Chrome",
                appdata / "Local" / "Google" / "Chrome" / "User Data",
            ),
            (
                "Edge",
                appdata / "Local" / "Microsoft" / "Edge",
                appdata / "Local" / "Microsoft" / "Edge" / "User Data",
            ),
            (
                "Brave",
                appdata / "Local" / "BraveSoftware" / "Brave-Browser",
                appdata / "Local" / "BraveSoftware" / "Brave-Browser" / "User Data",
            ),
        )
        chromium_scan_excluded = CHROMIUM_CACHE_DIRECTORIES | {
            "application", "installer", "setupmetrics",
        }

        def copy_chromium_profile(profile, browser_target, seen_targets):
            if (
                profile.name.casefold().startswith("migracion_")
                or not scan_directory(profile)
                or self._path_inside_destination(profile)
            ):
                return 0
            profile_files = {
                item.name.casefold(): item
                for item in scan_children(profile)
            }
            safe_files = {name.casefold() for name in CHROMIUM_PROFILE_FILES}
            if not safe_files.intersection(profile_files):
                return 0
            profile_target_name = profile.name
            target_base_name = profile_target_name
            suffix = 2
            while profile_target_name.casefold() in seen_targets:
                if suffix == 2:
                    profile_target_name = "{}_{}".format(
                        profile.parent.name, target_base_name,
                    )
                else:
                    profile_target_name = "{}_{}_{}".format(
                        profile.parent.name, target_base_name, suffix,
                    )
                suffix += 1
            seen_targets.add(profile_target_name.casefold())
            profile_target = browser_target / profile_target_name
            copied_files = 0
            for filename in CHROMIUM_PROFILE_FILES:
                source = profile_files.get(filename.casefold())
                if source is None:
                    record_scan_issue(
                        profile / filename,
                        "archivo de perfil no encontrado",
                    )
                    continue
                if scan_file(source) and not self._path_inside_destination(source):
                    self._robocopy(profile, profile_target, files=[filename])
                    copied_files += 1
            return copied_files

        for browser, app_root, user_data_root in chromium_roots:
            if self.cancel_event and self.cancel_event.is_set():
                break
            copied = 0
            seen_targets = set()
            browser_target = target / "Navegadores" / browser
            if scan_directory(user_data_root):
                local_state = user_data_root / "Local State"
                if scan_file(local_state):
                    self._robocopy(
                        user_data_root,
                        browser_target,
                        files=["Local State"],
                    )
                    copied += 1
                for profile in sorted(
                    scan_children(user_data_root),
                    key=lambda item: item.name.casefold(),
                ):
                    if self.cancel_event and self.cancel_event.is_set():
                        break
                    copied += copy_chromium_profile(
                        profile, browser_target, seen_targets,
                    )
            if copied == 0 and scan_directory(app_root):
                for current, dirs, names in os.walk(
                    _windows_long_path(app_root, force=True),
                    onerror=record_walk_error,
                ):
                    if self.cancel_event and self.cancel_event.is_set():
                        break
                    current_path = Path(_strip_windows_long_path(current))
                    kept_dirs = []
                    for name in dirs:
                        child = current_path / name
                        if (
                            name.casefold() in chromium_scan_excluded
                            or name.casefold().startswith("migracion_")
                            or not scan_directory(child)
                        ):
                            continue
                        kept_dirs.append(name)
                    dirs[:] = kept_dirs
                    if not set(name.casefold() for name in CHROMIUM_PROFILE_FILES).intersection(
                        name.casefold() for name in names
                    ):
                        continue
                    copied += copy_chromium_profile(
                        current_path, browser_target, seen_targets,
                    )
            if copied == 0:
                if scan_directory(app_root):
                    record_scan_issue(
                        app_root,
                        "no se encontraron perfiles Chromium compatibles",
                    )
                else:
                    self.log(
                        "{}: no se encontró el directorio de datos {}."
                        .format(browser, user_data_root)
                    )
            self.log("{}: {} archivo(s) de perfil copiados.".format(browser, copied))

        if self.cancel_event and self.cancel_event.is_set():
            if scan_issue_count[0]:
                self._record_warning_summary(
                    "Datos de navegadores",
                    scan_issue_count[0],
                    scan_issue_examples,
                    "se omitieron archivos ausentes o inaccesibles, puntos de reanálisis "
                    "o paquetes previos.",
                )
            return

        firefox_root = appdata / "Roaming" / "Mozilla" / "Firefox"
        firefox_target = target / "Navegadores" / "Firefox"
        firefox_copied = 0
        profiles_ini = firefox_root / "profiles.ini"
        firefox_profiles = {}
        if scan_directory(firefox_root):
            if scan_file(profiles_ini, report_missing=True):
                if not self._path_inside_destination(profiles_ini):
                    self._robocopy(firefox_root, firefox_target, files=["profiles.ini"])
                    firefox_copied += 1
            for current, dirs, names in os.walk(
                _windows_long_path(firefox_root, force=True),
                onerror=record_walk_error,
            ):
                if self.cancel_event and self.cancel_event.is_set():
                    break
                current_path = Path(_strip_windows_long_path(current))
                kept_dirs = []
                for name in dirs:
                    child = current_path / name
                    if name.casefold() in FIREFOX_CACHE_DIRECTORIES:
                        continue
                    if name.casefold() == "background tasks profiles":
                        continue
                    if name.casefold().startswith("migracion_"):
                        record_scan_issue(child, "paquete de migración previo omitido")
                        continue
                    if self._path_inside_destination(child):
                        continue
                    if scan_directory(child):
                        kept_dirs.append(name)
                dirs[:] = kept_dirs
                profile_names = {
                    name.casefold() for name in names
                    if name.casefold() in FIREFOX_PROFILE_FILES
                }
                if profile_names:
                    firefox_profiles[current_path] = profile_names
                for name in names:
                    if name.casefold() not in FIREFOX_PROFILE_FILES:
                        continue
                    if self.cancel_event and self.cancel_event.is_set():
                        break
                    source = current_path / name
                    if self._path_inside_destination(source):
                        continue
                    if not scan_file(source):
                        continue
                    relative_parent = source.parent.relative_to(firefox_root)
                    self._robocopy(
                        source.parent,
                        firefox_target / relative_parent,
                        files=[source.name],
                    )
                    firefox_copied += 1
            for profile_path, profile_names in firefox_profiles.items():
                for filename in sorted(FIREFOX_PROFILE_FILES):
                    if filename.casefold() not in profile_names:
                        record_scan_issue(
                            profile_path / filename,
                            "archivo de perfil Firefox no encontrado",
                        )
            if not firefox_profiles:
                self.log(
                    "Firefox: no se encontraron perfiles compatibles; "
                    "se omitió la copia."
                )
        self.log("Firefox: {} archivo(s) de perfil copiados.".format(firefox_copied))
        if scan_issue_count[0]:
            self._record_warning_summary(
                "Datos de navegadores",
                scan_issue_count[0],
                scan_issue_examples,
                "se omitieron archivos ausentes o inaccesibles, puntos de reanálisis "
                "o paquetes previos.",
            )

    def _export_outlook_registry_profiles(self, registry_dir, outlook_profiles):
        detected_entries = {}
        for item in outlook_profiles:
            detected_path = item.get("registro")
            if not detected_path:
                continue
            entry = detected_entries.setdefault(
                detected_path.casefold(),
                {
                    "path": detected_path,
                    "version": item.get("version_office")
                    or _outlook_office_version(detected_path),
                    "profile_paths": [],
                    "profile_names": [],
                },
            )
            for profile in item.get("perfiles", []):
                profile_name = profile.get("nombre")
                if profile_name:
                    entry["profile_names"].append(str(profile_name))
                    profile_path = profile.get("ruta_registro") or (
                        detected_path + "\\" + str(profile_name)
                    )
                    entry["profile_paths"].append(profile_path)

        if not detected_entries:
            self.log("No se detectaron perfiles de Outlook que necesiten exportación del registro.")
            return

        def remove_partial_export(path):
            try:
                Path(_windows_long_path(path)).unlink(missing_ok=True)
            except OSError as exc:
                self._record_warning(
                    "No se pudo retirar la exportación incompleta {}: {}".format(path, exc)
                )

        def filename_for_path(registry_path):
            normalized_path = registry_path.casefold()
            for root_path, root_filename in OUTLOOK_PROFILE_REGISTRY_PATHS:
                normalized_root = root_path.casefold()
                if normalized_path == normalized_root:
                    return root_filename
                prefix = normalized_root + "\\"
                if normalized_path.startswith(prefix):
                    profile_name = registry_path[len(root_path) + 1:].split("\\", 1)[0]
                    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", profile_name).strip("._")
                    stem, extension = root_filename.rsplit(".", 1)
                    return "{}_{}.{}".format(stem, safe_name or "Perfil", extension)
            return "Outlook_Profiles.reg"

        def export_from_hive(hive):
            exported_paths = set()
            for entry in detected_entries.values():
                detected_path = entry["path"]
                profile_paths = list(dict.fromkeys(entry["profile_paths"]))
                profile_names = list(dict.fromkeys(entry["profile_names"]))
                candidates = [detected_path] + profile_paths
                for alternate_path, _ in OUTLOOK_PROFILE_REGISTRY_PATHS:
                    if alternate_path.casefold() == detected_path.casefold():
                        continue
                    candidates.append(alternate_path)
                    candidates.extend(
                        alternate_path + "\\" + profile_name
                        for profile_name in profile_names
                    )
                candidates = list(dict.fromkeys(candidates))
                attempts = []
                resolved = False
                blocked = False
                for key in candidates:
                    if self.cancel_event and self.cancel_event.is_set():
                        return
                    if key.casefold() in exported_paths:
                        resolved = True
                        break
                    registry_path = hive + "\\" + key
                    office_version = (
                        _outlook_office_version(key) or entry["version"]
                    )
                    office_version_name = OUTLOOK_OFFICE_VERSION_LABELS.get(
                        office_version,
                        "Office " + office_version if office_version else "versión no identificada",
                    )
                    attempt_token = self.tracer.begin_step(
                        "Intento de exportación del perfil de Outlook",
                        operation="outlook_registry_candidate",
                        path=registry_path,
                        detail="Versión: {} ({}); hive: {}; ruta detectada/alternativa: {}"
                        .format(
                            office_version_name,
                            office_version or "desconocida",
                            hive,
                            key,
                        ),
                    )
                    try:
                        query = self.tracer.run_subprocess(
                            ["reg.exe", "query", registry_path],
                            "Consulta de clave de Outlook",
                            path=registry_path,
                            status_for_result=lambda result: (
                                "ok" if result.returncode == 0 else
                                "aviso" if _registry_key_missing(result) else "error"
                            ),
                            record_issue_for_result=lambda result: not _registry_key_missing(result),
                            capture_output=True,
                            text=True,
                            errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    except OSError as exc:
                        self.tracer.end_step(
                            attempt_token, "error", str(exc), error=exc,
                        )
                        raise
                    if query.returncode:
                        reason = query.stderr.strip() or query.stdout.strip()
                        if _registry_key_missing(query):
                            attempts.append("{}: clave ausente".format(key))
                            self.tracer.end_step(
                                attempt_token,
                                "aviso",
                                "La ruta no existe en el hive consultado.",
                                record_issue=False,
                            )
                            continue
                        reason = reason or "reg query devolvió error."
                        self.tracer.end_step(
                            attempt_token,
                            "error",
                            "La consulta falló: {}".format(reason),
                            record_issue=False,
                        )
                        failure = self._failure(
                            self.current_block,
                            "No se pudo consultar la clave de registro {}: {}".format(
                                key, reason,
                            ),
                            "Compruebe el acceso al hive montado, ejecute como Administrador y "
                            "revise que Outlook esté cerrado; después reintente el bloque.",
                            source=registry_path,
                            record_issue=False,
                        )
                        self.failures.append(failure)
                        self.log("Falló la consulta de la clave de Outlook {}: {}".format(key, reason))
                        blocked = True
                        break

                    filename = filename_for_path(key)
                    output = registry_dir / filename
                    try:
                        result = self.tracer.run_subprocess(
                            ["reg.exe", "export", registry_path, _windows_long_path(output), "/y"],
                            "Exportación de clave de Outlook",
                            path=registry_path,
                            status_for_result=lambda command_result: (
                                "ok" if command_result.returncode == 0 else
                                "aviso" if self.offline or _registry_key_missing(command_result)
                                else "error"
                            ),
                            record_issue_for_result=lambda command_result: (
                                not _registry_key_missing(command_result)
                            ),
                            capture_output=True,
                            text=True,
                            errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    except OSError as exc:
                        self.tracer.end_step(
                            attempt_token, "error", str(exc), error=exc,
                        )
                        raise
                    if result.returncode:
                        reason = (
                            result.stderr.strip() or result.stdout.strip()
                            or "reg export devolvió error."
                        )
                        if _registry_key_missing(result):
                            attempts.append("{}: desapareció antes de exportar".format(key))
                            self.tracer.end_step(
                                attempt_token,
                                "aviso",
                                "La ruta desapareció antes de exportar: {}".format(reason),
                                record_issue=False,
                            )
                            remove_partial_export(output)
                            continue
                        self.tracer.end_step(
                            attempt_token,
                            "error",
                            "La exportación falló: {}".format(reason),
                            record_issue=False,
                        )
                        self.failures.append(self._failure(
                            self.current_block,
                            "No se pudo exportar la clave de registro {}: {}".format(key, reason),
                            "Ejecute como administrador, cierre Outlook y repita solo el bloque "
                            "«Outlook y certificados»; el perfil puede requerir reautenticación en Windows 11.",
                            source=output,
                            record_issue=False,
                        ))
                        self.log("Falló la exportación del perfil de Outlook (" + key + "): " + reason)
                        remove_partial_export(output)
                        blocked = True
                        break
                    if self.offline:
                        mount_prefix = (
                            "HKEY_USERS\\TraspasoOffline_" + str(os.getpid())
                        ).encode("utf-16le")
                        current_user_prefix = "HKEY_CURRENT_USER".encode("utf-16le")
                        try:
                            output_path = Path(_windows_long_path(output))
                            contents = output_path.read_bytes()
                            if mount_prefix in contents:
                                output_path.write_bytes(
                                    contents.replace(mount_prefix, current_user_prefix)
                                )
                            else:
                                self.log("AVISO: no se pudo normalizar la raíz del hive en " + filename)
                        except OSError as exc:
                            self._record_warning(
                                "No se pudo normalizar la exportación {}: {}".format(output, exc)
                            )
                    exported_paths.add(key.casefold())
                    self.tracer.end_step(
                        attempt_token,
                        detail="Versión {} ({}); ruta exportada correctamente a {}."
                        .format(office_version_name, office_version or "desconocida", output),
                    )
                    trace_token = self.tracer.begin_step(
                        "Resultado de exportación del perfil de Outlook",
                        operation="outlook_registry_export",
                        path=output,
                        detail="Versión: {} ({}); clave de Registro: {}".format(
                            office_version_name,
                            office_version or "desconocida",
                            registry_path,
                        ),
                    )
                    self.tracer.end_step(
                        trace_token,
                        detail="Clave de Registro exportada: {} -> {}".format(
                            registry_path, output,
                        ),
                    )
                    self.log(
                        "Perfil de Outlook exportado del Registro: {} ({}), {} -> {}".format(
                            office_version_name,
                            office_version or "desconocida",
                            registry_path,
                            output,
                        )
                    )
                    attempts.append("{}: exportada".format(key))
                    resolved = True
                    break
                if not resolved and not blocked:
                    self._record_warning(
                        "No se exportó el perfil de Registro de Outlook detectado en {}. "
                        "Rutas comprobadas: {}.".format(
                            detected_path, "; ".join(attempts) or "ninguna",
                        )
                    )

        if self.offline:
            with offline_hive(self.profile_path, self.log, tracer=self.tracer) as (
                registry_root, offline_error,
            ):
                if registry_root is None:
                    failure = self._failure(
                        self.current_block,
                        "No se pudo volver a cargar el hive NTUSER.DAT para exportar Outlook: "
                        + str(offline_error or "reg load no devolvió un hive accesible."),
                        "Compruebe que NTUSER.DAT sigue accesible y vuelva a ejecutar la copia "
                        "del bloque «Outlook y certificados».",
                        source=self.profile_path / "NTUSER.DAT",
                    )
                    self.failures.append(failure)
                    return
                export_from_hive("HKU\\TraspasoOffline_" + str(os.getpid()))
        else:
            export_from_hive("HKCU")

    def _outlook_pst_scan_roots(self):
        return [self.source_root]

    def _copy_outlook(self, report):
        target = self.destination / "05_Outlook_Certificados"
        registry_dir = target / "Perfiles_Registro"
        try:
            Path(_windows_long_path(registry_dir)).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._record_warning(
                "No se pudo preparar la carpeta de exportación del Registro {}: {}"
                .format(registry_dir, exc)
            )
        self._export_outlook_registry_profiles(
            registry_dir,
            report.get("perfiles_correo", {}).get("outlook", []),
        )

        for relative in OUTLOOK_APPDATA_RELATIVE_PATHS:
            if self.cancel_event and self.cancel_event.is_set():
                return
            source = self.profile_path / "AppData" / relative
            if source.is_dir():
                self._robocopy(
                    source,
                    target / "Datos_Outlook" / relative,
                    include_outlook_files=relative == Path("Local/Microsoft/Outlook"),
                    exclude_files=(
                        ["*.ost"]
                        if relative == Path("Local/Microsoft/Outlook")
                        else None
                    ),
                )

        outlook_files = target / "Archivos_PST"
        excluded = OUTLOOK_PST_EXCLUDED_DIRS
        pst_scan_root = self.source_root
        pst_scan_roots = self._outlook_pst_scan_roots()
        excluded_paths = {
            _path_key(self.source_root / relative)
            for relative in OUTLOOK_PST_EXCLUDED_RELATIVE_PATHS
        }
        found = 0
        selected_for_copy = 0
        walk_issues = []
        seen_pst_names = set()
        seen_pst_hashes = set()

        def record_walk_error(error):
            if _is_missing_path_error(error):
                return
            if isinstance(error, PermissionError):
                try:
                    Path(_strip_windows_long_path(error.filename)).relative_to(
                        self.profile_path,
                    )
                except (TypeError, ValueError):
                    pass
                else:
                    self._request_profile_unlock()
                    return
            walk_issues.append((
                getattr(error, "filename", None) or pst_scan_root,
                error,
            ))

        def is_safe_walk_directory(path):
            try:
                details = os.lstat(_windows_long_path(path))
            except OSError as exc:
                if _is_missing_path_error(exc):
                    return False
                walk_issues.append((path, exc))
                return False
            if _is_reparse_point(path, details):
                return False
            return stat.S_ISDIR(details.st_mode)

        def is_safe_data_file(path):
            try:
                details = os.lstat(_windows_long_path(path))
            except OSError as exc:
                if _is_missing_path_error(exc):
                    return False
                if getattr(exc, "errno", None) == 32 or getattr(exc, "winerror", None) == 32:
                    return True
                if isinstance(exc, PermissionError):
                    try:
                        Path(_strip_windows_long_path(path)).relative_to(
                            self.profile_path,
                        )
                    except (TypeError, ValueError):
                        walk_issues.append((path, exc))
                        return False
                    else:
                        self._request_profile_unlock()
                    try:
                        details = os.lstat(_windows_long_path(path))
                    except OSError:
                        return False
                else:
                    walk_issues.append((path, exc))
                    return False
            if _is_reparse_point(path, details):
                return False
            return stat.S_ISREG(details.st_mode)

        preserved_pst_hashes = set()
        preserved_pst_roots = [
            target / "Datos_Outlook" / OUTLOOK_APPDATA_RELATIVE_PATHS[0],
        ]
        if self.blocks.get("profile"):
            preserved_pst_roots.extend(
                self.destination / "03_Perfil" / self.profile_name / name
                for name in OUTLOOK_DOCUMENTS_DIRECTORY_NAMES
            )
        for preserved_root in preserved_pst_roots:
            if not preserved_root.is_dir():
                continue
            for current, dirs, names in os.walk(
                _windows_long_path(preserved_root, force=True),
                onerror=record_walk_error,
            ):
                current_path = Path(_strip_windows_long_path(current))
                dirs[:] = [
                    name for name in dirs
                    if is_safe_walk_directory(current_path / name)
                ]
                for name in names:
                    preserved_file = current_path / name
                    if (
                        preserved_file.suffix.casefold() != ".pst"
                        or not is_safe_data_file(preserved_file)
                    ):
                        continue
                    try:
                        preserved_hash = hashlib.sha256()
                        with open(
                            _windows_long_path(preserved_file, force=True), "rb",
                        ) as stream:
                            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                preserved_hash.update(chunk)
                    except OSError as exc:
                        walk_issues.append((preserved_file, exc))
                        continue
                    preserved_pst_hashes.add(preserved_hash.hexdigest())

        def iter_pst_walk_roots():
            for scan_root in pst_scan_roots:
                yield from os.walk(
                    _windows_long_path(scan_root, force=True),
                    onerror=record_walk_error,
                )

        for current, dirs, names in iter_pst_walk_roots():
            if self.cancel_event and self.cancel_event.is_set():
                break
            current_path = Path(_strip_windows_long_path(current))
            kept_dirs = []
            for directory in dirs:
                child = current_path / directory
                directory_key = directory.casefold()
                if directory_key.startswith("migracion_"):
                    walk_issues.append((child, "paquete de migración previo omitido"))
                    continue
                if _path_key(child) in excluded_paths:
                    continue
                if directory_key in excluded:
                    continue
                if self._path_inside_destination(child):
                    continue
                if is_safe_walk_directory(child):
                    kept_dirs.append(directory)
            dirs[:] = kept_dirs
            for name in names:
                if name.casefold() in PACKAGE_EXCLUDED_FILES:
                    continue
                if name.casefold().endswith(".pst"):
                    source = current_path / name
                    if self._path_inside_destination(source):
                        continue
                    if not is_safe_data_file(source):
                        continue
                    try:
                        source_hash = hashlib.sha256()
                        with open(_windows_long_path(source, force=True), "rb") as stream:
                            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                source_hash.update(chunk)
                        digest = source_hash.hexdigest()
                    except OSError as exc:
                        walk_issues.append((source, exc))
                        continue
                    if digest in preserved_pst_hashes:
                        if digest not in seen_pst_hashes:
                            seen_pst_hashes.add(digest)
                            found += 1
                        continue
                    if digest in seen_pst_hashes:
                        continue
                    filename_key = source.name.casefold()
                    duplicate_name = filename_key in seen_pst_names
                    seen_pst_names.add(filename_key)
                    target_name = (
                        "{}_{}{}".format(
                            source.stem, digest[:8], source.suffix,
                        )
                        if duplicate_name else source.name
                    )
                    try:
                        Path(_windows_long_path(outlook_files, force=True)).mkdir(
                            parents=True, exist_ok=True,
                        )
                        target_file = outlook_files / target_name
                        suffix_length = 8
                        while target_file.is_file():
                            target_hash = hashlib.sha256()
                            with open(
                                _windows_long_path(target_file, force=True), "rb",
                            ) as stream:
                                for chunk in iter(
                                    lambda: stream.read(1024 * 1024), b"",
                                ):
                                    target_hash.update(chunk)
                            if target_hash.hexdigest() == digest:
                                target_file = None
                                break
                            target_name = "{}_{}{}".format(
                                source.stem, digest[:suffix_length], source.suffix,
                            )
                            if suffix_length < len(digest):
                                suffix_length = min(suffix_length + 4, len(digest))
                            else:
                                target_name = "{}_{}_{}{}".format(
                                    source.stem, digest, suffix_length, source.suffix,
                                )
                                suffix_length += 1
                            target_file = outlook_files / target_name
                        if target_file is None:
                            seen_pst_hashes.add(digest)
                            found += 1
                            continue
                        if target_name.casefold() != source.name.casefold():
                            with tempfile.TemporaryDirectory(
                                prefix=".pst-stage-", dir=outlook_files,
                            ) as staging:
                                self._robocopy(
                                    source.parent,
                                    Path(staging),
                                    files=[source.name],
                                    include_outlook_files=True,
                                )
                                staged_file = Path(staging) / source.name
                                if not staged_file.is_file():
                                    raise OSError(
                                        "Robocopy no dejó el PST en la carpeta temporal."
                                    )
                                shutil.move(
                                    str(staged_file),
                                    _windows_long_path(target_file, force=True),
                                )
                        else:
                            self._robocopy(
                                source.parent,
                                outlook_files,
                                files=[source.name],
                                include_outlook_files=True,
                            )
                        if not target_file.is_file():
                            raise OSError(
                                "Robocopy no dejó el PST en la carpeta del paquete."
                            )
                        copied_hash = hashlib.sha256()
                        with open(
                            _windows_long_path(target_file, force=True), "rb",
                        ) as stream:
                            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                                copied_hash.update(chunk)
                        if copied_hash.hexdigest() != digest:
                            raise OSError(
                                "El PST copiado no coincide con el archivo de origen."
                            )
                    except OSError as exc:
                        if target_file is not None and target_file.is_file():
                            try:
                                target_file.unlink()
                            except OSError as cleanup_error:
                                exc = OSError(
                                    "{} Además, no se pudo retirar la copia parcial: {}"
                                    .format(exc, cleanup_error)
                                )
                        walk_issues.append((source, exc))
                        continue
                    seen_pst_hashes.add(digest)
                    found += 1
                    selected_for_copy += 1
        self.log(
            "Archivos PST recopilados para importación: {}. Los PST de Documentos "
            "y de AppData\\Local\\Microsoft\\Outlook se conservan en su ruta "
            "relativa; los demás se guardan en Archivos_PST.".format(found)
        )
        trace_token = self.tracer.begin_step(
            "Resultado de archivos PST de Outlook",
            operation="outlook_data_file_copy",
            path=outlook_files,
        )
        self.tracer.end_step(
            trace_token,
            detail=(
                "Archivos PST seleccionados para copia mediante Robocopy: {}. "
                "Los PST ya conservados en Documentos o AppData no se duplican "
                "en Archivos_PST."
            ).format(selected_for_copy),
        )
        self.log(
            "Archivos PST seleccionados para copia mediante Robocopy: {}; "
            "la exportación del perfil de Registro se informa por separado.".format(
                selected_for_copy,
            )
        )
        if walk_issues:
            self._record_warning_summary(
                "Archivos PST",
                len(walk_issues),
                [
                    "{} ({})".format(path, error)
                    for path, error in walk_issues[:3]
                ],
                "se omitieron rutas inaccesibles, puntos de reanálisis o paquetes previos.",
            )
        if self.cancel_event and self.cancel_event.is_set():
            return
        if not self.offline and self.cert_password:
            self._export_certificates(target / "Certificados_PFX")
        elif self.offline:
            self.log("Certificados offline no exportados: la clave privada puede depender de DPAPI/perfil original.")

    def _export_certificates(self, output_dir):
        if not self.cert_password:
            message = (
                "No se exportaron certificados PFX: hace falta una contraseña no vacía "
                "elegida por el usuario."
            )
            self.log("AVISO: " + message)
            self.failures.append(self._failure(
                self.current_block,
                message,
                "Vuelva a iniciar la extracción, active la exportación PFX e indique una "
                "contraseña segura antes de repetir el bloque de certificados.",
                source=output_dir,
            ))
            return
        output_dir.mkdir(parents=True, exist_ok=True)
        script = r"""
if ([string]::IsNullOrEmpty($env:TRASPASO_PFX_PASSWORD)) {
  throw 'No se exportan certificados PFX con contraseña vacía.'
}
$password = ConvertTo-SecureString $env:TRASPASO_PFX_PASSWORD -AsPlainText -Force
$rows = @()
foreach ($store in @('Cert:\CurrentUser\My','Cert:\LocalMachine\My')) {
  if (Test-Path $store) {
    foreach ($cert in Get-ChildItem $store -ErrorAction SilentlyContinue) {
      if (-not $cert.HasPrivateKey) { continue }
      try {
        $path = Join-Path $env:TRASPASO_PFX_DIR ($cert.Thumbprint + '.pfx')
        Export-PfxCertificate -Cert $cert -FilePath $path -Password $password -ErrorAction Stop | Out-Null
        $rows += [pscustomobject]@{huella=$cert.Thumbprint; archivo=$path; exportado=$true}
      } catch {
        $rows += [pscustomobject]@{huella=$cert.Thumbprint; archivo=''; exportado=$false; error=$_.Exception.Message}
      }
    }
  }
}
$rows | ConvertTo-Json -Depth 4 -Compress
"""
        env = os.environ.copy()
        env["TRASPASO_PFX_PASSWORD"] = self.cert_password
        env["TRASPASO_PFX_DIR"] = str(output_dir)
        try:
            result = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                self.log("No se pudo consultar/exportar certificados: " + result.stderr.strip())
                self.failures.append(self._failure(
                    self.current_block,
                    "Falló la consulta/exportación de certificados: " +
                    (result.stderr.strip() or result.stdout.strip() or "PowerShell devolvió error."),
                    "Ejecute como administrador y como el usuario propietario del certificado. "
                    "Compruebe que la clave privada es exportable y repita el bloque «Outlook y certificados».",
                    source=output_dir,
                ))
                return
            output = result.stdout.strip()
            rows = json.loads(output) if output else []
            if rows is None:
                rows = []
            if isinstance(rows, dict):
                rows = [rows]
            if not isinstance(rows, list) or any(
                not isinstance(item, dict) for item in rows
            ):
                raise ValueError("PowerShell devolvió un inventario PFX con formato no válido.")
            failures = [item for item in rows if not item.get("exportado")]
            for item in failures:
                self.failures.append(self._failure(
                    self.current_block,
                    "Certificado {} no exportable: {}".format(
                        item.get("huella", "sin huella"),
                        item.get("error", "clave privada no exportable o acceso denegado"),
                    ),
                    "Compruebe los permisos de la clave privada. Si no es exportable, contacte con la "
                    "entidad emisora o vuelva a emitir el certificado; después repita este bloque.",
                    source=item.get("archivo") or output_dir,
                ))
            exported = len(rows) - len(failures)
            self.log("Certificados PFX exportados: {}; no exportados: {}.".format(exported, len(failures)))
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            message = "No se pudo completar exportación de certificados: " + str(exc)
            self.log("AVISO: " + message)
            self.failures.append(self._failure(
                self.current_block,
                message,
                "Compruebe que PowerShell y los almacenes de certificados están accesibles; "
                "después vuelva a ejecutar la exportación con una contraseña PFX.",
                source=output_dir,
            ))

    def _path_inside_destination(self, path):
        try:
            candidate = Path(path).resolve()
            destination = self.destination.resolve()
            return os.path.commonpath([str(candidate), str(destination)]).lower() == str(destination).lower()
        except (OSError, ValueError):
            return False


def validate_destination(destination, required_bytes=None):
    if not str(destination).strip():
        raise MigrationError("Indique una carpeta de destino.")
    path = Path(destination)
    if not path.is_absolute():
        raise MigrationError("La ruta de destino debe ser absoluta.")
    try:
        if path.exists() and not path.is_dir():
            raise MigrationError("El destino existe y no es una carpeta.")
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(prefix=".migration_write_test_", dir=path):
            pass
    except OSError as exc:
        raise MigrationError(
            "No se puede acceder o escribir en la ruta de destino {!s}: {}".format(path, exc)
        ) from exc
    if required_bytes is not None:
        needed = int(required_bytes) + MIN_FREE_MARGIN_BYTES
        free_bytes = get_free_space_bytes(path)
        if free_bytes is not None and free_bytes < needed:
            raise MigrationError(
                "Espacio insuficiente en destino ({}): se requieren {} (incluyendo margen) "
                "y solo hay {} libres.".format(
                    path, format_bytes(needed), format_bytes(free_bytes),
                )
            )


def valid_profile_path(volume, profile_name, log=None, tracer=None):
    if not profile_name or Path(profile_name).name != profile_name:
        raise MigrationError("Seleccione un perfil válido.")
    root = Path(volume)
    users = next((p for p in (root / "Users", root / "Usuarios") if p.is_dir()), None)
    if users is None:
        raise MigrationError("No se encontró Users ni Usuarios en la unidad elegida.")
    candidate = users / profile_name
    try:
        candidate_is_dir = stat.S_ISDIR(candidate.stat().st_mode)
    except PermissionError:
        current_drive = os.path.normcase(os.path.abspath(str(current_profile().anchor)))
        selected_drive = os.path.normcase(os.path.abspath(str(root)))
        if selected_drive == current_drive:
            raise MigrationError("El perfil seleccionado no está accesible.")
        unlock = unlock_profile_folder
        if tracer is not None:
            unlock(candidate, log or (lambda _message: None), tracer)
        else:
            unlock(candidate, log or (lambda _message: None))
        try:
            candidate_is_dir = stat.S_ISDIR(candidate.stat().st_mode)
        except OSError as exc:
            raise MigrationError(
                "El perfil seleccionado no está accesible: {}".format(exc)
            ) from exc
    except FileNotFoundError:
        candidate_is_dir = False
    except OSError as exc:
        raise MigrationError(
            "No se pudo comprobar el perfil seleccionado: {}".format(exc)
        ) from exc
    if not candidate_is_dir:
        raise MigrationError("El perfil seleccionado ya no está disponible.")
    return candidate