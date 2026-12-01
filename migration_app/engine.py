"""Orquestación del informe, copia y generación de scripts."""

import ctypes
import json
import os
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

from .reporting import (
    NO_AUTOMATIZADO_ALTERNATIVAS,
    _offline_os_and_system,
    build_report,
    write_report,
)
from .support_scripts import create_support_scripts


ROOT_EXCLUDES = {
    "windows", "program files", "program files (x86)", "programdata", "users",
    "usuarios", "$recycle.bin", "system volume information", "recovery",
    "perflogs", "documents and settings", "boot", "efi", "msocache", "config.msi",
    "$windows.~bt", "$windows.~ws",
    "archivos de programa", "archivos de programa (x86)", "windows.old",
    "pagefile.sys", "hiberfil.sys", "swapfile.sys", "bootmgr", "dumpstack.log.tmp",
}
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
COPY_BLOCKS = (
    ("root", "Carpetas de la raíz del disco"),
    ("programs", "Programas no Microsoft"),
    ("profile", "Perfil de usuario"),
    ("appdata", "AppData y marcadores"),
    ("outlook", "Outlook y certificados"),
)
CHROMIUM_CREDENTIAL_NOTICE = (
    "No se copian Login Data ni Cookies de Chrome, Edge y Brave: están protegidos por DPAPI "
    "del equipo de origen. Para migrar esas contraseñas, use la exportación CSV del navegador "
    "o la sincronización oficial."
)
CHROMIUM_PROFILE_FILES = ("Bookmarks", "History", "Favicons", "Web Data", "Preferences")
FIREFOX_PROFILE_FILES = {
    "places.sqlite", "favicons.sqlite", "formhistory.sqlite", "prefs.js",
    "key4.db", "logins.json",
}
MIN_FREE_MARGIN_BYTES = 256 * 1024 * 1024


class MigrationError(Exception):
    pass


def is_locked_system_file(path):
    """Indica si una ruta es una hive del Registro o un archivo de sistema bloqueado."""
    parts = tuple(part.casefold() for part in PureWindowsPath(str(path)).parts)
    if any(
        parts[index:index + 3] == ("windows", "system32", "config")
        for index in range(max(0, len(parts) - 2))
    ):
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


def unlock_profile_folder(profile_path, log):
    """Concede lectura administrativa solo al perfil offline y carpetas de usuario conocidas."""
    profile_path = Path(profile_path)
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


def _is_reparse_point(path):
    try:
        attributes = getattr(os.lstat(path), "st_file_attributes", 0)
    except OSError:
        return True
    return bool(attributes & 0x400)


def open_browser_password_manager(log):
    found_browser = False
    attempted = set()
    browser_specs = (
        ("Microsoft Edge", "msedge.exe", "edge://wallet/passwords", (
            ("PROGRAMFILES(X86)", "Microsoft", "Edge", "Application", "msedge.exe"),
            ("PROGRAMFILES", "Microsoft", "Edge", "Application", "msedge.exe"),
            ("LOCALAPPDATA", "Microsoft", "Edge", "Application", "msedge.exe"),
        )),
        ("Google Chrome", "chrome.exe", "chrome://password-manager/settings", (
            ("PROGRAMFILES", "Google", "Chrome", "Application", "chrome.exe"),
            ("PROGRAMFILES(X86)", "Google", "Chrome", "Application", "chrome.exe"),
            ("LOCALAPPDATA", "Google", "Chrome", "Application", "chrome.exe"),
        )),
        ("Brave", "brave.exe", "brave://password-manager/settings", (
            ("PROGRAMFILES", "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            ("PROGRAMFILES(X86)", "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
            ("LOCALAPPDATA", "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
        )),
    )
    for browser_name, executable_name, settings_url, locations in browser_specs:
        candidates = []
        executable = shutil.which(executable_name)
        if executable:
            candidates.append(Path(executable))
        for location in locations:
            base = os.environ.get(location[0])
            if base:
                candidates.append(Path(base).joinpath(*location[1:]))
        for candidate in candidates:
            candidate_key = os.path.normcase(str(candidate))
            if candidate_key in attempted:
                continue
            attempted.add(candidate_key)
            if not candidate.is_file():
                continue
            found_browser = True
            try:
                subprocess.Popen(
                    [str(candidate), settings_url],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except OSError as exc:
                log("AVISO: no se pudo abrir {}: {}".format(browser_name, exc))
                continue
            log("Ajustes de contraseñas abiertos en {}.".format(browser_name))
            return True
    if found_browser:
        log("AVISO: se detectaron navegadores compatibles, pero no se pudo abrir ninguno.")
    else:
        log("AVISO: no se encontró Chrome, Edge ni Brave para abrir los ajustes de contraseñas.")
    return False


def detect_volumes():
    """Unidades accesibles, priorizando discos con un perfil de Windows."""
    drives = []
    kernel32 = ctypes.windll.kernel32
    kernel32.GetLogicalDrives.restype = ctypes.c_uint
    bitmask = kernel32.GetLogicalDrives()
    get_drive_type = kernel32.GetDriveTypeW
    get_drive_type.argtypes = [ctypes.c_wchar_p]
    get_drive_type.restype = ctypes.c_uint
    system_drive = os.environ.get("SystemDrive", "").upper()
    for index in range(26):
        if not (bitmask & (1 << index)):
            continue
        letter = chr(ord("A") + index)
        root = letter + ":\\"
        drive_type = get_drive_type(root)
        if drive_type in (2, 3) and root.rstrip("\\").upper() != system_drive:
            if os.path.isdir(root):
                drives.append((not has_windows_profile(root), root))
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
    value = float(max(0, int(num_bytes)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return "{:.1f} {}".format(value, unit) if unit != "B" else "{} B".format(int(value))
        value /= 1024.0


def get_free_space_bytes(target_path):
    """Devuelve bytes libres en el volumen que aloja target_path."""
    probe = Path(target_path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(str(probe))
    return usage.free


@contextmanager
def offline_hive(profile_path, log):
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
        result = subprocess.run(
            ["reg.exe", "load", "HKU\\" + mount, str(hive)],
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
            unload = subprocess.run(
                ["reg.exe", "unload", "HKU\\" + mount],
                capture_output=True, text=True, errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            log("AVISO: no se pudo descargar el hive offline: " + str(exc))
            unload = None
        if unload is not None and unload.returncode:
            log("AVISO: reg unload falló; el hive temporal puede seguir montado: " +
                (unload.stderr.strip() or unload.stdout.strip()))
        elif unload is not None:
            log("NTUSER.DAT descargado correctamente.")


class MigrationEngine:
    def __init__(
        self, source_root, profile_path, profile_name, destination, offline, blocks,
        cert_password, log, open_password_manager=False, progress=None,
        cancel_event=None,
    ):
        self.source_root = Path(source_root)
        self.profile_path = Path(profile_path)
        self.profile_name = profile_name
        self.destination = Path(destination)
        self.offline = offline
        self.blocks = blocks
        self.cert_password = cert_password
        self.open_password_manager = open_password_manager
        self.log = log
        self.progress = progress
        self.cancel_event = cancel_event
        self.failures = []
        self.block_results = []
        self.current_block = "Informe"
        self.copy_stats = {}
        self.estimated_seconds = None
        self.transfer_started = None
        self.preparation_warnings = []
        self._profile_unlock_attempted = False

    def check_capacity_fits(self, required_bytes):
        """Comprueba si required_bytes + margen caben en el disco de destino."""
        needed = int(required_bytes) + MIN_FREE_MARGIN_BYTES
        free_bytes = get_free_space_bytes(self.destination)
        return free_bytes >= needed, free_bytes, needed

    def execute(self):
        if not is_admin():
            raise MigrationError(
                "La aplicación debe ejecutarse como administrador para acceder a perfiles, "
                "hives del Registro y permisos NTFS."
            )
        try:
            source_is_dir = stat.S_ISDIR(self.source_root.stat().st_mode)
        except FileNotFoundError:
            source_is_dir = False
        except OSError as exc:
            self.log("AVISO: no se pudo comprobar la unidad de origen: " + str(exc))
            source_is_dir = False
        if not source_is_dir:
            raise MigrationError("La raíz de origen no existe o no está accesible.")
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
        self.destination.mkdir(parents=True, exist_ok=True)
        report_dir = self.destination / "00_Informe_Equipo"
        report_dir.mkdir(parents=True, exist_ok=True)
        self._prepare_profile_access()

        self.log("PASO 0: recopilando inventario. No comenzará la copia hasta guardar TXT y JSON.")
        if self.offline:
            with offline_hive(self.profile_path, self.log) as (registry_root, offline_error):
                offline_system = _offline_os_and_system(
                    self.source_root, self.log, registry_root,
                )
                report = build_report(
                    self.source_root, self.profile_path, self.profile_name,
                    registry_root, True, offline_error, offline_system,
                )
                self._add_browser_credential_notice(report)
                write_report(report, report_dir)
                self.log("Informe completo guardado: INFORME_PC.txt e INFORME_PC.json.")
        else:
            import winreg
            report = build_report(
                self.source_root, self.profile_path, self.profile_name,
                winreg.HKEY_CURRENT_USER, False,
            )
            self._add_browser_credential_notice(report)
            write_report(report, report_dir)
            self.log("Informe completo guardado: INFORME_PC.txt e INFORME_PC.json.")
        self.block_results.append({
            "bloque": "Informe del equipo",
            "estado": "Completado",
            "detalle": "INFORME_PC.txt e INFORME_PC.json guardados antes de iniciar las copias.",
        })

        self.log("Calculando tamaño a traspasar y comprobando espacio libre en destino…")
        try:
            total_bytes = self._estimate_copy_bytes()
        except OSError as exc:
            total_bytes = 0
            self._record_preparation_warning(self.source_root, exc)
            self.log("AVISO: no se pudo medir el tamaño de los datos: " + str(exc))

        fits, free_bytes, needed_bytes = self.check_capacity_fits(total_bytes)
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
            write_report(report, report_dir)

        write_speed = self._measure_destination_write_speed() if total_bytes else None
        if total_bytes and write_speed:
            self.estimated_seconds = total_bytes / write_speed
            self.log(
                "Tiempo previsto aproximado: {}.".format(
                    self._format_duration(self.estimated_seconds),
                )
            )
        else:
            self.log(
                "No se pudo calcular una duración prevista fiable; se mostrará el tiempo transcurrido."
            )
        self.transfer_started = time.monotonic()
        self._report_progress()
        self._copy_all(report)
        elapsed = time.monotonic() - self.transfer_started
        self._report_progress()
        if self.estimated_seconds is not None:
            self.log(
                "Duración prevista: {} | duración real: {}.".format(
                    self._format_duration(self.estimated_seconds),
                    self._format_duration(elapsed),
                )
            )
        summary = self._build_summary(report)
        if self.open_password_manager and not (
            self.cancel_event and self.cancel_event.is_set()
        ):
            opened = open_browser_password_manager(self.log)
            if not opened:
                summary["avisos"].append(
                    "No se pudo abrir un navegador compatible; abra manualmente los ajustes de "
                    "contraseñas para gestionar el CSV."
                )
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

        def record_walk_error(error):
            unreadable[0] += 1
            if self.offline and isinstance(error, PermissionError):
                try:
                    relative = Path(error.filename).relative_to(self.profile_path)
                except (TypeError, ValueError):
                    relative = ()
                if relative and relative[0].casefold() in {
                    name.casefold() for name in PROFILE_UNLOCK_FOLDERS
                }:
                    self._request_profile_unlock()
            self._record_preparation_warning(
                getattr(error, "filename", None) or self.source_root,
                error,
            )

        def scan_is_dir(path):
            try:
                return stat.S_ISDIR(Path(path).stat().st_mode)
            except FileNotFoundError:
                return False
            except OSError as exc:
                unreadable[0] += 1
                self._record_preparation_warning(path, exc)
                return False

        def scan_is_reparse_point(path):
            try:
                attributes = getattr(os.lstat(path), "st_file_attributes", 0)
            except OSError as exc:
                unreadable[0] += 1
                self._record_preparation_warning(path, exc)
                return True
            return bool(attributes & 0x400)

        def tree_size(path, excluded_dirs=(), file_names=None, extensions=None,
                      excluded_paths=()):
            path = Path(path)
            excluded_names = {name.casefold() for name in excluded_dirs}
            allowed_names = (
                {name.casefold() for name in file_names} if file_names is not None else None
            )
            allowed_extensions = (
                {extension.casefold() for extension in extensions}
                if extensions is not None else None
            )
            excluded = {
                os.path.normcase(os.path.abspath(str(item)))
                for item in excluded_paths
            }
            if is_locked_system_file(path):
                return 0
            try:
                details = path.stat()
                if scan_is_reparse_point(path):
                    return 0
                path_is_file = stat.S_ISREG(details.st_mode)
                path_is_dir = stat.S_ISDIR(details.st_mode)
            except FileNotFoundError:
                return 0
            except OSError as exc:
                unreadable[0] += 1
                self._record_preparation_warning(path, exc)
                return 0
            if path_is_file:
                candidates = [path]
            elif path_is_dir:
                candidates = []
                for current, dirs, names in os.walk(
                    path,
                    onerror=record_walk_error,
                ):
                    dirs[:] = [
                        name for name in dirs
                        if name.casefold() not in excluded_names
                        and os.path.normcase(os.path.abspath(str(Path(current) / name))) not in excluded
                        and not is_locked_system_file(Path(current) / name)
                        and not scan_is_reparse_point(Path(current) / name)
                    ]
                    candidates.extend(
                        Path(current) / name for name in names
                        if not is_locked_system_file(Path(current) / name)
                    )
            else:
                return 0
            size = 0
            for item in candidates:
                try:
                    if os.path.normcase(os.path.abspath(str(item))) in excluded:
                        continue
                    if is_locked_system_file(item):
                        continue
                    if scan_is_reparse_point(item):
                        continue
                    if allowed_names is not None and item.name.casefold() not in allowed_names:
                        continue
                    if allowed_extensions is not None and item.suffix.casefold() not in allowed_extensions:
                        continue
                    size += item.stat().st_size
                except OSError as exc:
                    unreadable[0] += 1
                    self._record_preparation_warning(item, exc)
            return size

        total = 0
        if self.blocks.get("root"):
            for item in self._iterdir(self.source_root, warn_only=True):
                if (
                    not is_locked_system_file(item)
                    and item.name.casefold() not in ROOT_EXCLUDES
                ):
                    total += tree_size(item, excluded_paths=(self.destination,))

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
                        scan_is_dir(folder)
                        and not is_locked_system_file(folder)
                        and lower not in PROGRAM_EXCLUDES
                        and not lower.startswith("windows ")
                        and not lower.startswith("microsoft ")
                    ):
                        total += tree_size(folder, excluded_paths=(self.destination,))

        if self.blocks.get("profile"):
            for item in self._iterdir(self.profile_path, warn_only=True):
                lower = item.name.casefold()
                if not is_locked_system_file(item) and lower not in PROFILE_STANDARD:
                    total += tree_size(item, excluded_paths=(self.destination,))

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
                        google_root / "Chrome" / "User Data",
                    ),
                )
            for relative in (
                Path("Local/Thunderbird"),
                Path("Local/Microsoft/Outlook"),
                Path("Roaming/Thunderbird"),
                Path("Roaming/Microsoft/Signatures"),
                Path("Roaming/Microsoft/Firmas"),
            ):
                total += tree_size(appdata / relative, excluded_paths=(self.destination,))

            for browser_root in (
                appdata / "Local/Google/Chrome/User Data",
                appdata / "Local/Microsoft/Edge/User Data",
                appdata / "Local/BraveSoftware/Brave-Browser/User Data",
            ):
                if scan_is_dir(browser_root):
                    for profile in self._iterdir(browser_root, warn_only=True):
                        if scan_is_dir(profile):
                            total += tree_size(
                                profile,
                                file_names=CHROMIUM_PROFILE_FILES,
                                excluded_paths=(self.destination,),
                            )
            firefox_root = appdata / "Roaming/Mozilla/Firefox"
            total += tree_size(
                firefox_root,
                excluded_dirs={"cache", "startupcache", "crashes"},
                file_names=FIREFOX_PROFILE_FILES,
                excluded_paths=(self.destination,),
            )

        if self.blocks.get("outlook"):
            outlook_excluded = {
                "cache", "code cache", "temp", "temporary internet files", "windows",
            }
            total += tree_size(
                self.profile_path,
                excluded_dirs=outlook_excluded,
                extensions={".pst", ".ost"},
                excluded_paths=(self.destination,),
            )

        if unreadable[0]:
            self.log(
                "AVISO: {} elemento(s) no se pudieron medir; la previsión puede variar."
                .format(unreadable[0])
            )
        return total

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

    def _report_progress(self):
        if self.progress is None or self.transfer_started is None:
            return
        self.progress(
            time.monotonic() - self.transfer_started,
            self.estimated_seconds,
        )

    def _add_browser_credential_notice(self, report):
        report.setdefault(
            "no_automatizado_y_alternativas",
            list(NO_AUTOMATIZADO_ALTERNATIVAS),
        )
        self.log("AVISO: " + CHROMIUM_CREDENTIAL_NOTICE)

    def _copy_all(self, report):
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
                continue
            self._run_block(label, actions[key], key=key)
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
        scripts_result = self._run_block(
            "Scripts de restauración",
            lambda: create_support_scripts(self.destination, report, self.profile_name),
            detail="Scripts .bat, .ps1 y configuración creados en 06_Scripts_Windows11.",
            key="scripts",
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
        inventory_dir = self.destination / "02_Programas_No_Microsoft"
        inventory_dir.mkdir(parents=True, exist_ok=True)
        (inventory_dir / "inventario.json").write_text(
            json.dumps(report.get("programas_no_microsoft", []), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _run_block(self, label, action, detail=None, key=None):
        self.current_block = label
        failures_before = len(self.failures)
        stats_before = self.copy_stats.get(label, {"completadas": 0, "fallidas": 0}).copy()
        try:
            action()
            failure_count = len(self.failures) - failures_before
            failed = failure_count > 0
            stats = self.copy_stats.get(label, {"completadas": 0, "fallidas": 0})
            operations = stats["completadas"] - stats_before["completadas"]
            errors = stats["fallidas"] - stats_before["fallidas"]
            result = {
                "bloque": label,
                "clave": key,
                "estado": "Fallido" if failed else "Completado",
                "detalle": (
                    "Se registraron {} fallo(s); Robocopy: {} operación(es) completada(s) y "
                    "{} fallida(s).".format(
                        failure_count, operations, errors,
                    )
                    if failed else detail or (
                        "{} operación(es) Robocopy completada(s) sin errores.".format(operations)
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
            self.log("ERROR en " + label + ": " + str(exc))
            result = {"bloque": label, "clave": key, "estado": "Fallido", "detalle": str(exc)}
        self.block_results.append(result)
        self.log(label + ": " + result["estado"] + ".")
        return result

    @staticmethod
    def _failure(block, reason, retry, source=None):
        return {
            "bloque": block,
            "ruta": str(source) if source is not None else "",
            "causa": reason,
            "reintento": retry,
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
        self.log("ERROR de permisos al leer {}: {}".format(path, error))

    def _request_profile_unlock(self):
        if self.offline and not self._profile_unlock_attempted:
            self._profile_unlock_attempted = True
            unlock_profile_folder(self.profile_path, self.log)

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
        if warning not in self.preparation_warnings:
            self.preparation_warnings.append(warning)
            self.log("AVISO: " + warning)

    def _iterdir(self, path, warn_only=False):
        path = Path(path)
        try:
            entries = list(path.iterdir())
        except PermissionError as exc:
            if self.offline and path == self.profile_path:
                self._request_profile_unlock()
                try:
                    entries = list(path.iterdir())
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
        return {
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
            "recomendacion_general": (
                "La copia se detuvo de forma segura. Conserve o elimine manualmente el paquete parcial "
                "en el destino; los datos de origen permanecen intactos."
                if cancelled else
                "Para reintentar, vuelva a iniciar con el mismo origen y destino, "
                "desactive los bloques completados y active únicamente: {}. "
                "Robocopy conserva los archivos ya copiados y puede continuar la copia.".format(
                    ", ".join(failed_blocks) or "la tarea que aparece como fallida",
                )
                if self.failures else
                "No se detectaron fallos. Conserve juntos el informe, los datos y la carpeta de scripts."
            ),
        }

    def _write_summary(self, summary, report_dir):
        json_path = report_dir / "RESUMEN_TRASPASO.json"
        text_path = report_dir / "RESUMEN_TRASPASO.txt"
        summary["informe_txt"] = str(text_path)
        summary["informe_json"] = str(json_path)
        json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        lines = [
            "RESUMEN DEL TRASPASO",
            "=" * 20,
            "Estado: " + summary["estado"],
            "Origen: " + summary["origen"],
            "Destino: " + summary["destino"],
            "",
            "RESULTADO POR BLOQUE",
            "--------------------",
        ]
        for block in summary["bloques"]:
            lines.append("- {}: {}".format(block["bloque"], block["estado"]))
            lines.append("  " + block["detalle"])
        lines.extend(["", "FALLOS Y SOLUCIONES", "-------------------"])
        if summary["fallos"]:
            for failure in summary["fallos"]:
                lines.extend([
                    "- Bloque: " + failure["bloque"],
                    "  Ruta: " + failure.get("ruta", ""),
                    "  Causa: " + failure["causa"],
                    "  Reintento: " + failure["reintento"],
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
        lines.extend("- " + warning for warning in summary["avisos"])
        lines.extend(["", "RECOMENDACIÓN", "--------------", summary["recomendacion_general"], ""])
        text_path.write_text("\n".join(lines), encoding="utf-8")

    def _robocopy(self, source, target, exclude_dirs=None, files=None):
        if self.cancel_event and self.cancel_event.is_set():
            return
        source, target = Path(source), Path(target)
        if is_locked_system_file(source):
            self.log("Omitido archivo del sistema o hive del Registro: " + str(source))
            return
        try:
            source_is_dir = source.is_dir()
        except PermissionError as exc:
            self._record_permission_failure(source, exc)
            return
        if not source_is_dir:
            self.log("Omitido (no existe): " + str(source))
            return
        target.mkdir(parents=True, exist_ok=True)
        command = [
            "robocopy.exe", str(source), str(target), "/E", "/ZB", "/R:2", "/W:2",
            "/COPY:DAT", "/DCOPY:DAT", "/XJ", "/MT:8", "/NP", "/NFL", "/NDL",
        ]
        command.extend(["/XF"] + list(LOCKED_SYSTEM_FILE_PATTERNS))
        command.extend([
            "/XD",
            str(self.source_root / "Windows" / "System32" / "config"),
        ])
        try:
            source_resolved = source.resolve()
            target_resolved = target.resolve()
            if os.path.commonpath([str(source_resolved), str(target_resolved)]).lower() == str(source_resolved).lower():
                if target_resolved == source_resolved:
                    self.log("Omitido para evitar copiar una carpeta sobre sí misma: " + str(source))
                    return
                exclude_dirs = list(exclude_dirs or []) + [self.destination.resolve()]
        except (OSError, ValueError):
            pass
        if exclude_dirs:
            command.extend(["/XD"] + [str(p) for p in exclude_dirs])
        if files:
            command.extend(files)
        self.log("Copiando: " + str(source) + " -> " + str(target))
        try:
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            output_lines = queue.Queue()

            def read_output():
                for output_line in process.stdout:
                    output_lines.put(output_line)

            reader = threading.Thread(target=read_output, daemon=True)
            reader.start()
            last_report = time.monotonic()
            while process.poll() is None:
                try:
                    line = output_lines.get(timeout=1)
                    if line.strip():
                        self.log("  " + line.strip())
                except queue.Empty:
                    pass
                if time.monotonic() - last_report > 12:
                    self.log("  Robocopy sigue trabajando…")
                    last_report = time.monotonic()
                self._report_progress()
            reader.join()
            while not output_lines.empty():
                line = output_lines.get()
                if line.strip():
                    self.log("  " + line.strip())
            code = process.wait()
            if code >= 8:
                stats = self.copy_stats.setdefault(
                    self.current_block, {"completadas": 0, "fallidas": 0},
                )
                stats["fallidas"] += 1
                reason = (
                    "Robocopy informó un error grave (código 16)."
                    if code & 16 else
                    "Robocopy informó uno o más archivos que no pudo copiar (código {}).".format(code)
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
                ))
                self.log("ERROR Robocopy (" + str(code) + ") en " + str(source))
            else:
                stats = self.copy_stats.setdefault(
                    self.current_block, {"completadas": 0, "fallidas": 0},
                )
                stats["completadas"] += 1
                self.log("Robocopy completado (código " + str(code) + ").")
        except OSError as exc:
            stats = self.copy_stats.setdefault(
                self.current_block, {"completadas": 0, "fallidas": 0},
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
            ))
            self.log("ERROR al ejecutar Robocopy: " + str(exc))

    def _copy_root(self):
        target = self.destination / "01_Raiz_Disco"
        for item in self._iterdir(self.source_root):
            if self.cancel_event and self.cancel_event.is_set():
                break
            try:
                if _is_reparse_point(item):
                    self.log("Omitido punto de reanálisis: " + str(item))
                    continue
                if item.name.casefold() in ROOT_EXCLUDES:
                    continue
                if item.resolve() == self.destination.resolve():
                    self.log("Omitida la carpeta de destino.")
                    continue
                if item.is_dir():
                    self._robocopy(item, target / item.name)
                elif item.is_file():
                    target.mkdir(parents=True, exist_ok=True)
                    self._robocopy(item.parent, target, files=[item.name])
            except PermissionError as exc:
                self._record_permission_failure(item, exc)

    def _copy_programs(self):
        inventory_dir = self.destination / "02_Programas_No_Microsoft"
        inventory_dir.mkdir(parents=True, exist_ok=True)
        roots = [self.source_root / "Program Files", self.source_root / "Program Files (x86)"]
        roots += [self.source_root / "Archivos de programa", self.source_root / "Archivos de programa (x86)"]
        for root in roots:
            for folder in self._iterdir(root):
                if self.cancel_event and self.cancel_event.is_set():
                    return
                try:
                    if _is_reparse_point(folder):
                        self.log("Omitido punto de reanálisis: " + str(folder))
                        continue
                    lower = folder.name.casefold()
                    if (
                        folder.is_dir()
                        and lower not in PROGRAM_EXCLUDES
                        and not lower.startswith("windows ")
                        and not lower.startswith("microsoft ")
                    ):
                        self._robocopy(folder, inventory_dir / root.name / folder.name)
                except PermissionError as exc:
                    self._record_permission_failure(folder, exc)

    def _copy_profile(self):
        target = self.destination / "03_Perfil" / self.profile_name
        for item in self._iterdir(self.profile_path):
            if self.cancel_event and self.cancel_event.is_set():
                break
            try:
                if _is_reparse_point(item):
                    self.log("Omitido punto de reanálisis: " + str(item))
                    continue
                lower = item.name.casefold()
                if is_locked_system_file(item) or lower in PROFILE_STANDARD:
                    continue
                if self._path_inside_destination(item):
                    self.log("Omitida la carpeta de destino dentro del perfil: " + str(item))
                    continue
                if item.is_dir():
                    self._robocopy(item, target / item.name)
                elif item.is_file():
                    self._robocopy(item.parent, target, files=[item.name])
            except PermissionError as exc:
                self._record_permission_failure(item, exc)

    def _copy_appdata(self):
        appdata = self.profile_path / "AppData"
        target = self.destination / "04_AppData" / self.profile_name
        cache_names = [
            "Cache", "Code Cache", "GPUCache", "ShaderCache", "GrShaderCache",
            "DawnCache", "Crashpad", "CacheStorage",
        ]
        if (appdata / "Local" / "Google").is_dir():
            google_root = appdata / "Local" / "Google"
            google_excludes = cache_names + [
                google_root / "Chrome" / "User Data",
            ]
            self._robocopy(
                google_root, target / "Local" / "Google", google_excludes,
            )
        for relative in (
            Path("Local/Thunderbird"),
            Path("Local/Microsoft/Outlook"),
            Path("Roaming/Thunderbird"),
            Path("Roaming/Microsoft/Signatures"),
            Path("Roaming/Microsoft/Firmas"),
        ):
            if self.cancel_event and self.cancel_event.is_set():
                return
            source = appdata / relative
            if source.is_dir():
                self._robocopy(source, target / relative)
        self._copy_browser_data(appdata, target)

    def _copy_browser_data(self, appdata, target):
        chromium_roots = (
            ("Chrome", appdata / "Local" / "Google" / "Chrome" / "User Data"),
            ("Edge", appdata / "Local" / "Microsoft" / "Edge" / "User Data"),
            ("Brave", appdata / "Local" / "BraveSoftware" / "Brave-Browser" / "User Data"),
        )
        self.log("AVISO: " + CHROMIUM_CREDENTIAL_NOTICE)
        for browser, root in chromium_roots:
            if self.cancel_event and self.cancel_event.is_set():
                return
            copied = 0
            if root.is_dir():
                for profile in sorted(root.iterdir(), key=lambda item: item.name.casefold()):
                    if self.cancel_event and self.cancel_event.is_set():
                        return
                    if not profile.is_dir() or self._path_inside_destination(profile):
                        continue
                    profile_target = target / "Navegadores" / browser / profile.name
                    for filename in CHROMIUM_PROFILE_FILES:
                        source = profile / filename
                        if source.is_file() and not self._path_inside_destination(source):
                            self._robocopy(profile, profile_target, files=[filename])
                            copied += 1
            self.log("{}: {} archivo(s) de perfil copiados.".format(browser, copied))

        firefox_root = appdata / "Roaming" / "Mozilla" / "Firefox"
        firefox_target = target / "Navegadores" / "Firefox"
        firefox_copied = 0
        profiles_ini = firefox_root / "profiles.ini"
        if profiles_ini.is_file() and not self._path_inside_destination(profiles_ini):
            self._robocopy(firefox_root, firefox_target, files=["profiles.ini"])
            firefox_copied += 1
        if firefox_root.is_dir():
            for current, dirs, names in os.walk(firefox_root):
                if self.cancel_event and self.cancel_event.is_set():
                    break
                dirs[:] = [
                    name for name in dirs
                    if name.casefold() not in {"cache", "startupcache", "crashes"}
                    and not self._path_inside_destination(Path(current) / name)
                ]
                for name in names:
                    if name.casefold() not in FIREFOX_PROFILE_FILES:
                        continue
                    if self.cancel_event and self.cancel_event.is_set():
                        break
                    source = Path(current) / name
                    if self._path_inside_destination(source):
                        continue
                    relative_parent = source.parent.relative_to(firefox_root)
                    self._robocopy(
                        source.parent,
                        firefox_target / relative_parent,
                        files=[source.name],
                    )
                    firefox_copied += 1
        self.log("Firefox: {} archivo(s) de perfil copiados.".format(firefox_copied))

    def _copy_outlook(self, report):
        target = self.destination / "05_Outlook_Certificados"
        registry_dir = target / "Perfiles_Registro"
        registry_dir.mkdir(parents=True, exist_ok=True)
        registry_paths = {
            r"Software\Microsoft\Office\16.0\Outlook\Profiles": "Outlook_16.reg",
            r"Software\Microsoft\Office\15.0\Outlook\Profiles": "Outlook_15.reg",
            r"Software\Microsoft\Windows NT\CurrentVersion\Windows Messaging Subsystem\Profiles":
                "Perfiles_Messaging_Subsystem.reg",
        }
        hive = "HKU\\TraspasoOffline_" + str(os.getpid()) if self.offline else "HKCU"
        outlook_profiles = report.get("perfiles_correo", {}).get("outlook", [])
        exported_paths = {
            item.get("registro") for item in outlook_profiles if item.get("registro")
        }
        for key, filename in registry_paths.items():
            if self.cancel_event and self.cancel_event.is_set():
                return
            if key not in exported_paths:
                continue
            output = registry_dir / filename
            result = subprocess.run(
                ["reg.exe", "export", hive + "\\" + key, str(output), "/y"],
                capture_output=True, text=True, errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                reason = result.stderr.strip() or result.stdout.strip() or "reg export devolvió error."
                self.failures.append(self._failure(
                    self.current_block,
                    "No se pudo exportar la clave de registro {}: {}".format(key, reason),
                    "Ejecute como administrador, cierre Outlook y repita solo el bloque "
                    "«Outlook y certificados»; el perfil puede requerir reautenticación en Windows 11.",
                    source=output,
                ))
                self.log("Perfil de Outlook no exportado (" + key + "): " + reason)
                if output.exists():
                    output.unlink()
            elif self.offline:
                mount_prefix = ("HKEY_USERS\\TraspasoOffline_" + str(os.getpid())).encode("utf-16le")
                current_user_prefix = "HKEY_CURRENT_USER".encode("utf-16le")
                contents = output.read_bytes()
                if mount_prefix in contents:
                    output.write_bytes(contents.replace(mount_prefix, current_user_prefix))
                else:
                    self.log("AVISO: no se pudo normalizar la raíz del hive en " + filename)
        if not exported_paths:
            self.log("No se detectaron perfiles de Outlook que necesiten exportación del registro.")

        outlook_files = target / "Archivos_PST_OST"
        excluded = {"cache", "code cache", "temp", "temporary internet files", "windows"}
        found = 0
        for current, dirs, names in os.walk(self.profile_path):
            if self.cancel_event and self.cancel_event.is_set():
                break
            dirs[:] = [
                d for d in dirs
                if d.lower() not in excluded and not self._path_inside_destination(Path(current) / d)
            ]
            for name in names:
                if name.lower().endswith((".pst", ".ost")):
                    source = Path(current) / name
                    if self._path_inside_destination(source):
                        continue
                    self._robocopy(source.parent, outlook_files / source.parent.relative_to(self.profile_path),
                                   files=[source.name])
                    found += 1
        self.log("Archivos PST/OST localizados: " + str(found))
        if self.cancel_event and self.cancel_event.is_set():
            return
        if not self.offline and self.cert_password:
            self._export_certificates(target / "Certificados_PFX")
        elif self.offline:
            self.log("Certificados offline no exportados: la clave privada puede depender de DPAPI/perfil original.")

    def _export_certificates(self, output_dir):
        output_dir.mkdir(parents=True, exist_ok=True)
        script = r"""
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
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.log("No se pudo completar exportación de certificados: " + str(exc))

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
        if free_bytes < needed:
            raise MigrationError(
                "Espacio insuficiente en destino ({}): se requieren {} (incluyendo margen) "
                "y solo hay {} libres.".format(
                    path, format_bytes(needed), format_bytes(free_bytes),
                )
            )


def valid_profile_path(volume, profile_name, log=None):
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
        unlock_profile_folder(candidate, log or (lambda _message: None))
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