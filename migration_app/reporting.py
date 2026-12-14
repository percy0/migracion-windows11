"""Equipo y perfil de origen: inventario no secreto en formato JSON."""

import base64
import configparser
import ctypes
import html
import json
import os
import platform
import re
import stat
import subprocess
import winreg
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from .support_scripts import (
    PROGRAMS_DIRECTORY_NAME,
    PROGRAM_INVENTORY_NAME,
    WINGET_INSTALLER_NAME,
    _is_default_offline_users_share,
)


OUTLOOK_PROFILE_REGISTRY_PATHS = tuple(
    (
        r"Software\Microsoft\Office\{}\Outlook\Profiles".format(version),
        "Outlook_{}.reg".format(version.split(".")[0]),
    )
    for version in ("16.0", "15.0", "14.0", "12.0", "11.0", "10.0", "9.0", "8.0")
) + (
    (
        r"Software\Microsoft\Windows NT\CurrentVersion\Windows Messaging Subsystem\Profiles",
        "Perfiles_Messaging_Subsystem.reg",
    ),
)
OUTLOOK_OFFICE_VERSION_LABELS = {
    "16.0": "Office 2016/2019/2021 o Microsoft 365",
    "15.0": "Office 2013",
    "14.0": "Office 2010",
    "12.0": "Office 2007",
    "11.0": "Office 2003",
    "10.0": "Office XP",
    "9.0": "Office 2000",
    "8.0": "Office 97",
}


def _windows_version_label(product, display_version, build, ubr="", installation_type=""):
    product = " ".join(str(product or "").split())
    display_version = str(display_version or "").strip()
    build = str(build or "").strip()
    ubr = str(ubr or "").strip()
    installation_type = str(installation_type or "").strip()
    try:
        build_number = int(build)
    except (TypeError, ValueError):
        build_number = 0

    is_server = (
        "server" in product.casefold()
        or installation_type.casefold() == "server"
    )
    if build_number >= 10240 and not is_server:
        detected_name = "Windows 11" if build_number >= 22000 else "Windows 10"
        if re.match(r"^(?:Microsoft\s+)?Windows\s+(?:10|11)\b", product, re.IGNORECASE):
            product = re.sub(
                r"^(?:Microsoft\s+)?Windows\s+(?:10|11)\b",
                detected_name,
                product,
                count=1,
                flags=re.IGNORECASE,
            )
        elif not product:
            product = detected_name
    elif not product and is_server:
        product = "Windows Server"

    label_parts = [product] if product else []
    if display_version and display_version.casefold() not in product.casefold():
        label_parts.append(display_version)
    if build:
        build_label = build + ("." + ubr if ubr else "")
        label_parts.append("(compilación {})".format(build_label))
    return " ".join(label_parts)


def _windows_version_from_registry(key):
    values = {}
    for name in (
        "ProductName", "DisplayVersion", "ReleaseId", "CurrentBuildNumber",
        "CurrentBuild", "UBR", "InstallationType",
    ):
        try:
            values[name] = winreg.QueryValueEx(key, name)[0]
        except OSError:
            continue
    return _windows_version_label(
        values.get("ProductName"),
        values.get("DisplayVersion") or values.get("ReleaseId"),
        values.get("CurrentBuildNumber") or values.get("CurrentBuild"),
        values.get("UBR", ""),
        values.get("InstallationType", ""),
    )


def _outlook_office_version(registry_path):
    normalized_path = registry_path.casefold()
    for path, _ in OUTLOOK_PROFILE_REGISTRY_PATHS:
        normalized_root = path.casefold()
        if (
            normalized_path == normalized_root
            or normalized_path.startswith(normalized_root + "\\")
        ):
            components = path.split("\\")
            if len(components) > 3 and components[2].casefold() == "office":
                return components[3]
    return None


def _windows_long_path(path, force=False):
    value = os.fspath(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return value
    absolute = os.path.abspath(value)
    if not force and len(absolute) < 248:
        return absolute
    if absolute.startswith("\\\\"):
        return "\\\\?\\UNC\\" + absolute[2:]
    return "\\\\?\\" + absolute


PASSWORD_NOTE = (
    "Chrome, Edge y Brave: no se copian Login Data ni Cookies porque su protección "
    "DPAPI está ligada al equipo de origen; también se excluyen variantes -wal/-journal "
    "y cachés. Para migrar contraseñas Chromium, use la sincronización o exportación CSV "
    "oficial desde el navegador de origen y proteja el archivo exportado. Firefox: no se "
    "copian logins.json ni key4.db porque las claves no se pueden descifrar fiablemente "
    "en otro equipo/perfil; use Firefox Sync o gestione las claves manualmente. "
    "No se inspecciona el SAM ni se migran tokens."
)
NO_AUTOMATIZADO_ALTERNATIVAS = (
    "Contraseñas de Chrome, Edge y Brave: DPAPI las vincula al equipo de origen. "
    "Expórtelas e impórtelas mediante el CSV oficial del navegador o use sincronización. "
    "Firefox: logins.json y key4.db se excluyen; use Firefox Sync o gestione las claves manualmente.",
    "Contraseñas y tokens de correo, y rutas MAPI binarias de Outlook: pueden requerir "
    "autenticación de nuevo. Si cambia el nombre de usuario o la ruta, reasigne los archivos "
    ".pst en Outlook > Archivos de datos.",
    "Certificados con clave privada en modo Docking offline: no se exportan; la clave puede "
    "requerir el equipo/perfil original. Use un .pfx exportado previamente o el equipo original. "
    "En modo online, solo se exportan claves privadas exportables y se requiere la contraseña PFX elegida.",
    "Programas de terceros: reinstálelos en Windows 11 usando {}\\{} o el script "
    "orientativo {}\\{}; ".format(
        PROGRAMS_DIRECTORY_NAME,
        PROGRAM_INVENTORY_NAME,
        PROGRAMS_DIRECTORY_NAME,
        WINGET_INSTALLER_NAME,
    ) +
    "las carpetas copiadas son solo respaldo y consulta.",
    "No se extraen claves completas de Windows/Office ni se consulta el hive SAM. Para Windows, "
    "use la activación digital/OEM; para Office, inicie sesión con la cuenta asociada.",
    r"Descubrimiento de red con net view: firewall o permisos pueden impedir listar recursos. "
    r"Escriba directamente la ruta UNC, por ejemplo \\equipo\recurso.",
)
_CREDENTIAL_TYPE_NAMES = {
    1: "Genérica",
    2: "Contraseña de dominio",
    3: "Certificado de dominio",
    4: "Contraseña visible de dominio",
    5: "Certificado genérico",
    6: "Dominio extendido",
}
CRED_ENUMERATE_ALL_CREDENTIALS = 0x1


def _credential_metadata(credential):
    return {
        "destino": str(credential.TargetName or ""),
        "tipo": _CREDENTIAL_TYPE_NAMES.get(
            int(credential.Type), "Desconocido",
        ),
        "tipo_id": int(credential.Type),
        "usuario": str(credential.UserName or ""),
    }


def _powershell(script, timeout=45):
    executable = "powershell.exe"
    script = (
        "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)\n"
        + script
    )
    encoded_script = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    completed = subprocess.run(
        [
            executable,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded_script,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if completed.returncode:
        raise RuntimeError(completed.stderr.strip() or "PowerShell no pudo completar la consulta.")
    return completed.stdout.strip()


def _powershell_json(script, timeout=45):
    output = _powershell(script + "\nConvertTo-Json -InputObject $result -Depth 8 -Compress", timeout)
    if not output:
        return []
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Respuesta no válida al consultar Windows: " + output[:300]) from exc


def _outlook_profiles(registry_root):
    results = []
    for path, _filename in OUTLOOK_PROFILE_REGISTRY_PATHS:
        office_version = _outlook_office_version(path)
        office_version_name = OUTLOOK_OFFICE_VERSION_LABELS.get(office_version)
        try:
            with winreg.OpenKey(registry_root, path) as key:
                profiles = []
                index = 0
                while True:
                    try:
                        profile_name = winreg.EnumKey(key, index)
                        index += 1
                    except OSError:
                        break
                    profile_path = path + "\\" + profile_name
                    account_values = set()
                    pending = [(profile_path, 0)]
                    while pending:
                        current_path, depth = pending.pop()
                        try:
                            with winreg.OpenKey(registry_root, current_path) as profile_key:
                                value_index = 0
                                while True:
                                    try:
                                        value_name, value, _kind = winreg.EnumValue(profile_key, value_index)
                                        value_index += 1
                                    except OSError:
                                        break
                                    normalized_name = value_name.casefold()
                                    if (
                                        isinstance(value, str)
                                        and value.strip()
                                        and len(value) < 256
                                        and any(token in normalized_name for token in (
                                            "email", "smtp", "account name", "user name",
                                        ))
                                    ):
                                        account_values.add(value.strip())
                                if depth < 3:
                                    child_index = 0
                                    while True:
                                        try:
                                            child = winreg.EnumKey(profile_key, child_index)
                                            child_index += 1
                                            pending.append((current_path + "\\" + child, depth + 1))
                                        except OSError:
                                            break
                        except OSError:
                            continue
                    profiles.append({
                        "nombre": profile_name,
                        "ruta_registro": profile_path,
                        "version_office": office_version,
                        "version_office_nombre": office_version_name,
                        "cuentas_detectadas": sorted(account_values, key=str.casefold),
                    })
                if profiles:
                    results.append({
                        "registro": path,
                        "version_office": office_version,
                        "version_office_nombre": office_version_name,
                        "perfiles": profiles,
                    })
        except OSError:
            continue
    return results


def _mapped_drives(registry_root):
    results = []
    try:
        with winreg.OpenKey(registry_root, "Network") as key:
            index = 0
            while True:
                try:
                    letter = winreg.EnumKey(key, index)
                    index += 1
                except OSError:
                    break
                try:
                    with winreg.OpenKey(key, letter) as drive:
                        remote = winreg.QueryValueEx(drive, "RemotePath")[0]
                        results.append({"letra": letter + ":", "ruta_unc": remote})
                except OSError:
                    continue
    except OSError:
        pass
    return results


def _office_identity_accounts(registry_root):
    base = r"Software\Microsoft\Office\16.0\Common\Identity\Identities"
    pending = [(base, 0)]
    emails = set()
    while pending:
        current, depth = pending.pop()
        try:
            with winreg.OpenKey(registry_root, current) as key:
                index = 0
                while True:
                    try:
                        name, value, _kind = winreg.EnumValue(key, index)
                        index += 1
                    except OSError:
                        break
                    if name.casefold() == "emailaddress" and isinstance(value, str) and value.strip():
                        emails.add(value.strip())
                if depth < 3:
                    index = 0
                    while True:
                        try:
                            child = winreg.EnumKey(key, index)
                            index += 1
                            pending.append((current + "\\" + child, depth + 1))
                        except OSError:
                            break
        except OSError:
            continue
    return [{"email": email} for email in sorted(emails, key=str.casefold)]


def _is_file(path):
    try:
        return stat.S_ISREG(Path(_windows_long_path(path)).stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _is_directory(path):
    try:
        return stat.S_ISDIR(Path(_windows_long_path(path)).stat().st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _offline_share_path(data):
    if not isinstance(data, (list, tuple)):
        return None
    return next(
        (
            part[5:]
            for part in data
            if isinstance(part, str) and part.casefold().startswith("path=")
        ),
        "",
    )


def _offline_os_and_system(source_root, log=None, profile_registry_root=None, tracer=None):
    """Lee valores del registro offline sin iniciar el Windows del disco fuente."""
    errors = []
    config = Path(source_root) / "Windows" / "System32" / "config"
    try:
        if not _is_directory(config):
            config = Path(source_root) / "WINDOWS" / "System32" / "config"
    except OSError as exc:
        errors.append("No se pudo acceder a la carpeta de hives: " + str(exc))
        if log:
            log("AVISO: " + errors[-1])
    hives = {"software": config / "SOFTWARE", "system": config / "SYSTEM"}
    mounts = {}
    output = {
        "equipo": "", "version_windows": "", "adaptadores": [],
        "recursos_compartidos": [], "impresoras": [],
        "programas_no_microsoft": [],
        "office": {
            "instalaciones": [],
            "cuentas": [],
            "activacion": [{
                "estado": "No consultada",
                "detalle": "La activación requiere consultar el Windows en ejecución.",
            }],
        },
    }
    try:
        pid = os.getpid()
        for name, file_path in hives.items():
            mount = "Traspaso" + name.title() + str(pid)
            try:
                hive_exists = _is_file(file_path)
            except OSError as exc:
                detail = "No se pudo acceder al hive {}: {}".format(file_path, exc)
                errors.append(detail)
                if log:
                    log("AVISO: " + detail)
                continue
            if not hive_exists:
                errors.append("No se encontró el hive " + str(file_path))
                continue
            try:
                command = ["reg.exe", "load", "HKLM\\" + mount, str(file_path)]
                if tracer is not None:
                    result = tracer.run_subprocess(
                        command,
                        "Carga de hive del sistema",
                        path=file_path,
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
                detail = "No se pudo cargar {}: {}".format(name.upper(), exc)
                errors.append(detail)
                if log:
                    log("AVISO: " + detail)
                continue
            if result.returncode:
                errors.append("No se pudo cargar " + name.upper() + ": " +
                              (result.stderr.strip() or result.stdout.strip()))
            else:
                mounts[name] = mount
        handle_stack = ExitStack()
        software_root = None
        system_root = None
        try:
            if "software" in mounts:
                software_root = winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE, mounts["software"],
                )
                handle_stack.callback(software_root.Close)
            if "system" in mounts:
                system_root = winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE, mounts["system"],
                )
                handle_stack.callback(system_root.Close)
        except OSError:
            handle_stack.close()
            raise
        try:
            if software_root is not None:
                try:
                    with winreg.OpenKey(
                        software_root,
                        r"Microsoft\Office\ClickToRun\Configuration",
                    ) as key:
                        product_ids = winreg.QueryValueEx(key, "ProductReleaseIds")[0]
                        version = winreg.QueryValueEx(key, "VersionToReport")[0]
                    if isinstance(product_ids, (list, tuple)):
                        product_ids = ", ".join(str(item) for item in product_ids)
                    output["office"]["instalaciones"].append({
                        "producto": str(product_ids),
                        "version": str(version),
                        "origen": "Click-to-Run",
                    })
                except OSError:
                    pass

                current = r"Microsoft\Windows NT\CurrentVersion"
                try:
                    with winreg.OpenKey(software_root, current) as key:
                        output["version_windows"] = _windows_version_from_registry(key)
                except OSError:
                    pass

                try:
                    with winreg.OpenKey(software_root, current + r"\Print\Printers") as key:
                        index = 0
                        while True:
                            try:
                                name = winreg.EnumKey(key, index)
                                index += 1
                            except OSError:
                                break
                            output["impresoras"].append({
                                "nombre": name, "predeterminada": False,
                                "compartida": False, "puerto": "No disponible (offline)",
                            })
                except OSError:
                    pass

                if profile_registry_root is not None:
                    try:
                        with winreg.OpenKey(
                            profile_registry_root,
                            r"Software\Microsoft\Windows NT\CurrentVersion\Windows",
                        ) as key:
                            default_printer = str(winreg.QueryValueEx(key, "Device")[0]).split(",", 1)[0]
                        for printer in output["impresoras"]:
                            printer["predeterminada"] = printer["nombre"].casefold() == default_printer.casefold()
                    except OSError:
                        pass

                for uninstall in (
                    r"Microsoft\Windows\CurrentVersion\Uninstall",
                    r"Wow6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
                ):
                    try:
                        with winreg.OpenKey(software_root, uninstall) as key:
                            index = 0
                            while True:
                                try:
                                    subkey_name = winreg.EnumKey(key, index)
                                    index += 1
                                except OSError:
                                    break
                                try:
                                    with winreg.OpenKey(key, subkey_name) as app:
                                        name = winreg.QueryValueEx(app, "DisplayName")[0]
                                        try:
                                            publisher = str(winreg.QueryValueEx(app, "Publisher")[0])
                                        except OSError:
                                            publisher = ""
                                        if "microsoft" in publisher.casefold():
                                            if "office" in str(name).casefold() or "365" in str(name).casefold():
                                                def office_value(value_name):
                                                    try:
                                                        return str(winreg.QueryValueEx(app, value_name)[0])
                                                    except OSError:
                                                        return ""
                                                output["office"]["instalaciones"].append({
                                                    "producto": str(name),
                                                    "version": office_value("DisplayVersion"),
                                                    "origen": "Uninstall",
                                                })
                                            continue
                                        def read_value(value_name):
                                            try:
                                                return str(winreg.QueryValueEx(app, value_name)[0])
                                            except OSError:
                                                return ""
                                        output["programas_no_microsoft"].append({
                                            "nombre": str(name), "editor": publisher,
                                            "version": read_value("DisplayVersion"),
                                            "ruta": read_value("InstallLocation"),
                                        })
                                except OSError:
                                    continue
                    except OSError:
                        pass
            if profile_registry_root is not None:
                output["office"]["cuentas"] = _office_identity_accounts(profile_registry_root)

            if system_root is not None:
                try:
                    with winreg.OpenKey(system_root, r"Select") as key:
                        control_set = int(winreg.QueryValueEx(key, "Current")[0])
                    cs = "ControlSet%03d" % control_set
                except OSError:
                    cs = ""
                if cs:
                    try:
                        with winreg.OpenKey(system_root, cs + r"\Control\ComputerName\ComputerName") as key:
                            output["equipo"] = str(winreg.QueryValueEx(key, "ComputerName")[0])
                    except OSError:
                        pass

                    interfaces = cs + r"\Services\Tcpip\Parameters\Interfaces"
                    try:
                        with winreg.OpenKey(system_root, interfaces) as key:
                            index = 0
                            while True:
                                try:
                                    guid = winreg.EnumKey(key, index)
                                    index += 1
                                except OSError:
                                    break
                                try:
                                    with winreg.OpenKey(key, guid) as iface:
                                        def values(name):
                                            try:
                                                value = winreg.QueryValueEx(iface, name)[0]
                                                if isinstance(value, (list, tuple)):
                                                    return list(value)
                                                return [str(value)] if value else []
                                            except OSError:
                                                return []

                                        try:
                                            dhcp = bool(winreg.QueryValueEx(iface, "EnableDHCP")[0])
                                        except OSError:
                                            dhcp = False
                                        adapter_name = guid
                                        try:
                                            network_class = (
                                                cs + r"\Control\Network"
                                                + "\\{4D36E972-E325-11CE-BFC1-08002BE10318}\\"
                                                + guid + r"\Connection"
                                            )
                                            with winreg.OpenKey(system_root, network_class) as connection:
                                                adapter_name = str(winreg.QueryValueEx(connection, "Name")[0])
                                        except OSError:
                                            pass
                                        output["adaptadores"].append({
                                            "nombre": adapter_name,
                                            "dhcp": dhcp,
                                            "ips": values("DhcpIPAddress" if dhcp else "IPAddress"),
                                            "mascaras": values("DhcpSubnetMask" if dhcp else "SubnetMask"),
                                            "puertas_enlace": values("DhcpDefaultGateway" if dhcp else "DefaultGateway"),
                                            "dns": values("DhcpNameServer" if dhcp else "NameServer"),
                                        })
                                except OSError:
                                    continue
                    except OSError:
                        pass

                    shares_key = cs + r"\Services\LanmanServer\Shares"
                    try:
                        with winreg.OpenKey(system_root, shares_key) as key:
                            index = 0
                            while True:
                                try:
                                    name, data, _kind = winreg.EnumValue(key, index)
                                    index += 1
                                except OSError:
                                    break
                                path = _offline_share_path(data)
                                if path is None:
                                    errors.append(
                                        "El recurso compartido {} tiene una lista de valores no válida."
                                        .format(name)
                                    )
                                    path = ""
                                if _is_default_offline_users_share(name, path):
                                    continue
                                output["recursos_compartidos"].append({
                                    "nombre": name, "ruta": path,
                                    "descripcion": "Configuración del hive offline",
                                })
                    except OSError:
                        pass
        finally:
            handle_stack.close()
        if errors:
            output["limitaciones"] = errors
        return output
    except OSError as exc:
        detail = "No se pudo completar la lectura del Registro offline: " + str(exc)
        errors.append(detail)
        output["limitaciones"] = errors
        if log:
            log("AVISO: " + detail)
        return output
    finally:
        for name, mount in reversed(list(mounts.items())):
            try:
                command = ["reg.exe", "unload", "HKLM\\" + mount]
                if tracer is not None:
                    result = tracer.run_subprocess(
                        command,
                        "Descarga de hive del sistema",
                        path="HKLM\\" + mount,
                        nonzero_status="aviso",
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
                detail = (
                    "No se pudo descargar HKLM\\{}; si sigue montado, ejecute "
                    "`reg unload HKLM\\{}` manualmente: {}".format(mount, mount, exc)
                )
                errors.append(detail)
                output.setdefault("limitaciones", errors)
                if log:
                    log("AVISO: " + detail)
                continue
            if result.returncode:
                reason = result.stderr.strip() or result.stdout.strip() or (
                    "reg unload devolvió código {}.".format(result.returncode)
                )
                detail = (
                    "No se pudo descargar HKLM\\{}; si sigue montado, ejecute "
                    "`reg unload HKLM\\{}` manualmente. Detalle: {}".format(
                        mount, mount, reason,
                    )
                )
                errors.append(detail)
                output.setdefault("limitaciones", errors)
                if log:
                    log("AVISO: " + detail)


def _thunderbird_profiles(profile_path, warnings=None):
    base = profile_path / "AppData" / "Roaming" / "Thunderbird"
    ini = base / "profiles.ini"
    profiles = []

    def warn(path, error):
        if warnings is not None:
            warnings.append("No se pudo leer {} durante el inventario: {}".format(
                path, error,
            ))

    try:
        ini_exists = _is_file(ini)
    except OSError as exc:
        warn(ini, exc)
        return profiles
    if ini_exists:
        parser = configparser.ConfigParser()
        try:
            parser.read_string(
                Path(_windows_long_path(ini)).read_text(encoding="utf-8")
            )
            for section in parser.sections():
                if not section.lower().startswith("profile"):
                    continue
                relative = parser.get(section, "IsRelative", fallback="1") == "1"
                location = parser.get(section, "Path", fallback="")
                if location:
                    resolved = base / location if relative else Path(location)
                    prefs = resolved / "prefs.js"
                    accounts = []
                    try:
                        prefs_exists = _is_file(prefs)
                    except OSError as exc:
                        warn(prefs, exc)
                        prefs_exists = False
                    if prefs_exists:
                        try:
                            text = Path(_windows_long_path(prefs)).read_text(
                                encoding="utf-8",
                                errors="replace",
                            )
                            accounts = sorted(set(re.findall(
                                r'user_pref\("mail\.server\.[^"]+\.(?:hostname|userName)",\s*"([^"]+)"\)',
                                text,
                            )))
                        except OSError as exc:
                            warn(prefs, exc)
                    profiles.append({
                        "nombre": parser.get(section, "Name", fallback=section),
                        "ruta": str(resolved),
                        "cuentas_detectadas": accounts,
                    })
        except (OSError, configparser.Error) as exc:
            warn(ini, exc)
    return profiles


def _offline_certificate_files(profile_path, warnings=None):
    results = []
    cert_dir = profile_path / "AppData" / "Roaming" / "Microsoft" / "SystemCertificates" / "My" / "Certificates"

    def warn(path, error):
        if warnings is not None:
            warnings.append("No se pudo leer {} durante el inventario: {}".format(
                path, error,
            ))

    try:
        if not _is_directory(cert_dir):
            return results
        for item in Path(_windows_long_path(cert_dir)).iterdir():
            try:
                item_is_file = _is_file(item)
            except OSError as exc:
                warn(item, exc)
                continue
            if item_is_file:
                results.append({
                    "almacen": "Perfil offline: CurrentUser\\My",
                    "asunto": "Certificado detectado (metadatos no disponibles)",
                    "huella": item.name,
                    "tiene_clave_privada": "desconocido",
                    "exportable": False,
                    "nota": "La clave privada offline puede estar protegida por DPAPI.",
                })
    except OSError as exc:
        warn(cert_dir, exc)
    return results


def _certificate_inventory():
    script = r"""
$result = @()
foreach ($store in @('Cert:\CurrentUser\My','Cert:\LocalMachine\My')) {
  if (Test-Path $store) {
    foreach ($cert in (Get-ChildItem $store -ErrorAction SilentlyContinue)) {
      $exportable = $false
      if ($cert.HasPrivateKey) {
        try {
          $rsa = [System.Security.Cryptography.X509Certificates.RSACertificateExtensions]::GetRSAPrivateKey($cert)
          if ($rsa) { try { $null = $rsa.ExportParameters($true); $exportable = $true } finally { $rsa.Dispose() } }
          else {
            $ecdsa = [System.Security.Cryptography.X509Certificates.ECDsaCertificateExtensions]::GetECDsaPrivateKey($cert)
            if ($ecdsa) { try { $null = $ecdsa.ExportParameters($true); $exportable = $true } finally { $ecdsa.Dispose() } }
          }
        } catch { $exportable = $false }
      }
      $result += [pscustomobject]@{
        almacen=$store; asunto=$cert.Subject; emisor=$cert.Issuer
        huella=$cert.Thumbprint; vence=$cert.NotAfter.ToString('o')
        tiene_clave_privada=[bool]$cert.HasPrivateKey; exportable=$exportable
      }
    }
  }
}
"""
    try:
        inventory = _powershell_json(script, timeout=60)
        if not isinstance(inventory, list):
            raise RuntimeError("La consulta de certificados devolvió un formato no reconocido.")
        return inventory
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return [{"nota": "No se pudo consultar el almacén de certificados del equipo actual."}]


def _windows_inventory():
    script = r"""
$adapters = @()
try {
  foreach ($cfg in (Get-NetIPConfiguration -ErrorAction Stop)) {
    $iface = Get-NetIPInterface -InterfaceIndex $cfg.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue
    $gateway = @($cfg.IPv4DefaultGateway | ForEach-Object { $_.NextHop })
    $dns = @($cfg.DnsServer.ServerAddresses)
    $ips = @($cfg.IPv4Address | ForEach-Object { $_.IPAddress })
    $masks = @($cfg.IPv4Address | ForEach-Object {
      try { $p=[int]$_.PrefixLength; $b=[byte[]](0,0,0,0); for($i=0;$i -lt 4;$i++){ $n=[Math]::Min(8,[Math]::Max(0,$p-($i*8))); $b[$i]=[byte]($(if($n -eq 0){0}else{256-[Math]::Pow(2,8-$n)})) }; ([System.Net.IPAddress]::new($b)).ToString() } catch { '' }
    })
    $adapters += [pscustomobject]@{ nombre=$cfg.InterfaceAlias; dhcp=(@($iface)[0].Dhcp -eq 'Enabled'); ips=$ips; mascaras=$masks; puertas_enlace=$gateway; dns=$dns }
  }
} catch {
  try {
    foreach ($cfg in (Get-WmiObject Win32_NetworkAdapterConfiguration -Filter "IPEnabled=True" -ErrorAction Stop)) {
      $adapters += [pscustomobject]@{
        nombre=$cfg.Description; dhcp=[bool]$cfg.DHCPEnabled
        ips=@($cfg.IPAddress); mascaras=@($cfg.IPSubnet)
        puertas_enlace=@($cfg.DefaultIPGateway); dns=@($cfg.DNSServerSearchOrder)
      }
    }
  } catch {}
}
$mapped = @()
try { $mapped = @(Get-CimInstance Win32_NetworkConnection -ErrorAction Stop | Where-Object { $_.LocalName -or $_.RemoteName } | ForEach-Object { [pscustomobject]@{letra=$_.LocalName; ruta_unc=$_.RemoteName} }) }
catch { try { $mapped = @(Get-WmiObject Win32_NetworkConnection -ErrorAction Stop | Where-Object { $_.LocalName -or $_.RemoteName } | ForEach-Object { [pscustomobject]@{letra=$_.LocalName; ruta_unc=$_.RemoteName} }) } catch {} }
$shares = @()
try { $shares = @(Get-SmbShare -ErrorAction Stop | Where-Object { -not $_.Special } | ForEach-Object { [pscustomobject]@{nombre=$_.Name; ruta=$_.Path; descripcion=$_.Description} }) }
catch { try { $shares = @(Get-WmiObject Win32_Share -ErrorAction Stop | Where-Object { $_.Type -eq 0 } | ForEach-Object { [pscustomobject]@{nombre=$_.Name; ruta=$_.Path; descripcion=$_.Description} }) } catch {} }
$printers = @()
try {
  $printers = @(Get-CimInstance Win32_Printer -ErrorAction Stop | ForEach-Object {
    $port = [string]$_.PortName
    $connection = if ($_.Network -or $port.StartsWith('\\') -or $port -match '^WSD-') { 'Red' }
      elseif ($port -match 'USB') { 'USB' } else { 'Local/puerto' }
    [pscustomobject]@{nombre=$_.Name; predeterminada=[bool]$_.Default; compartida=[bool]$_.Shared; puerto=$port; tipo_conexion=$connection}
  })
} catch {
  try {
    $printers = @(Get-WmiObject Win32_Printer -ErrorAction Stop | ForEach-Object {
      $port = [string]$_.PortName
      $connection = if ($_.Network -or $port.StartsWith('\\') -or $port -match '^WSD-') { 'Red' }
        elseif ($port -match 'USB') { 'USB' } else { 'Local/puerto' }
      [pscustomobject]@{nombre=$_.Name; predeterminada=[bool]$_.Default; compartida=[bool]$_.Shared; puerto=$port; tipo_conexion=$connection}
    })
  } catch {}
}
$software = @()
foreach ($root in @('HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*')) {
  try { $software += @(Get-ItemProperty $root -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -and $_.Publisher -notmatch 'Microsoft' } | ForEach-Object { [pscustomobject]@{nombre=$_.DisplayName; editor=$_.Publisher; version=$_.DisplayVersion; ruta=$_.InstallLocation} }) } catch {}
}
$result = [pscustomobject]@{ adaptadores=$adapters; unidades_red=$mapped; carpetas_compartidas=$shares; impresoras=$printers; programas_no_microsoft=$software }
"""
    inventory = _powershell_json(script)
    if not isinstance(inventory, dict):
        raise RuntimeError("El inventario de Windows devolvió un formato no reconocido.")
    return inventory


def _connected_storage_inventory():
    if os.name != "nt":
        return {
            "volumenes": [],
            "discos_fisicos": [],
            "avisos": ["El inventario detallado de discos solo está disponible en Windows."],
        }

    script = r"""
$warnings = @()
$physicalDisks = @()
$partitions = @()
$usbLetters = @()
try {
  $diskRows = @(Get-Disk -ErrorAction Stop)
  $partitions = @(Get-Partition -ErrorAction Stop)
  foreach ($disk in $diskRows) {
    $diskPartitions = @($partitions | Where-Object { $_.DiskNumber -eq $disk.Number } | ForEach-Object {
      $letter = if ($_.DriveLetter) { "$($_.DriveLetter):" } else { '' }
      $accessPaths = @($_.AccessPaths | Where-Object { $_ })
      $partitionSize = if ($null -ne $_.Size) { [long]$_.Size } else { $null }
      $partitionType = [string]$_.Type
      $gptType = ([string]$_.GptType).Trim('{}')
      $isNonUserPartition = $partitionType -match '^(System|Reserved|Recovery)$' -or
        $gptType -in @(
          'c12a7328-f81f-11d2-ba4b-00a0c93ec93b',
          'e3c9e316-0b5c-4db8-817d-f92df00215ae',
          'de94bba4-06d1-4d40-a16a-bfd50179d6ac'
        )
      if (-not $letter -and $accessPaths.Count -eq 0 -and -not $isNonUserPartition) {
        $warnings += "La partición $($_.PartitionNumber) del disco $($disk.Number) no tiene letra ni punto de acceso."
      }
      [pscustomobject]@{
        numero = [int]$_.PartitionNumber
        letra = $letter
        'tamaño_bytes' = $partitionSize
        tipo = $partitionType
        gpt_tipo = $gptType
        es_particion_sistema = $isNonUserPartition
        puntos_acceso = $accessPaths
      }
    })
    if ($diskPartitions.Count -eq 0) {
      $warnings += "El disco $($disk.Number) no tiene particiones detectables ni letras asociadas."
    }
    $letters = @($diskPartitions | Where-Object { $_.letra } | ForEach-Object { $_.letra })
    if ([string]$disk.BusType -eq 'USB') { $usbLetters += $letters }
    $diskSize = if ($null -ne $disk.Size) { [long]$disk.Size } else { $null }
    $physicalDisks += [pscustomobject]@{
      numero = [int]$disk.Number
      modelo = [string]$disk.FriendlyName
      tipo_interfaz = [string]$disk.BusType
      'tamaño_bytes' = $diskSize
      estado = (@($disk.OperationalStatus) -join ', ')
      salud = [string]$disk.HealthStatus
      letras = $letters
      particiones = $diskPartitions
    }
  }
} catch {
  $warnings += "No se pudieron consultar discos y particiones con Get-Disk/Get-Partition: $($_.Exception.Message)"
  try {
    $physicalDisks = @(Get-CimInstance Win32_DiskDrive -ErrorAction Stop | ForEach-Object {
      $size = if ($null -ne $_.Size) { [long]$_.Size } else { $null }
      [pscustomobject]@{
        numero = [int]$_.Index
        modelo = [string]$_.Model
        tipo_interfaz = [string]$_.InterfaceType
        'tamaño_bytes' = $size
        estado = [string]$_.Status
        salud = 'No disponible'
        letras = @()
        particiones = @()
      }
    })
    if ($physicalDisks.Count -gt 0) {
      $warnings += 'Se consultaron los discos físicos mediante CIM, pero no se pudieron asociar sus particiones y letras.'
    }
  } catch {
    $physicalDisks = @()
    $warnings += "No se pudieron consultar discos físicos mediante CIM: $($_.Exception.Message)"
  }
}
if ($physicalDisks.Count -eq 0) {
  $warnings += 'No se detectaron discos físicos consultables.'
}

$volumes = @()
$logicalRows = @()
try {
  $logicalRows = @(Get-CimInstance Win32_LogicalDisk -ErrorAction Stop)
} catch {
  try {
    $logicalRows = @(Get-WmiObject Win32_LogicalDisk -ErrorAction Stop)
  } catch {
    $warnings += "No se pudieron consultar volúmenes con letra: $($_.Exception.Message)"
  }
}
foreach ($volume in $logicalRows) {
  $letter = [string]$volume.DeviceID
  $driveType = switch ([int]$volume.DriveType) {
    2 { 'Extraíble/USB'; break }
    3 { if ($usbLetters -contains $letter) { 'Extraíble/USB' } else { 'Fijo' }; break }
    4 { 'Red'; break }
    5 { 'Óptico'; break }
    6 { 'RAM'; break }
    default { 'Desconocido' }
  }
  $rootPath = "$letter\"
  $isOptical = [int]$volume.DriveType -eq 5
  $opticalWithoutMedia = $isOptical -and
    [string]::IsNullOrWhiteSpace([string]$volume.FileSystem) -and
    $null -eq $volume.Size
  $isAccessible = $driveType -eq 'Red' -and $null -ne $volume.Size
  if ($driveType -ne 'Red' -and -not $opticalWithoutMedia) {
    try { $isAccessible = Test-Path -LiteralPath $rootPath -PathType Container -ErrorAction Stop }
    catch { $warnings += "No se pudo comprobar el acceso a ${letter}: $($_.Exception.Message)" }
  }
  $profiles = @()
  if ($isAccessible -and $driveType -ne 'Red') {
    foreach ($folder in @('Users', 'Usuarios')) {
      try {
        if (Test-Path -LiteralPath (Join-Path $rootPath $folder) -PathType Container -ErrorAction Stop) {
          $profiles += $folder
        }
      } catch {}
    }
  }
  $total = if ($null -ne $volume.Size) { [long]$volume.Size } else { $null }
  $free = if ($null -ne $volume.FreeSpace) { [long]$volume.FreeSpace } else { $null }
  $used = if ($null -ne $total -and $null -ne $free) { [Math]::Max([long]0, [long]($total - $free)) } else { $null }
  $state = if ($opticalWithoutMedia) { 'Sin medio (óptico)' } elseif ($isAccessible) { 'Accesible' } else { 'No accesible' }
  if (-not $isAccessible -and -not $opticalWithoutMedia) {
    $warning = "El volumen $letter aparece conectado, pero no se pudo acceder a su raíz."
    if ($null -eq $total -or $null -eq $free) {
      $warning += " Tampoco se pudo consultar el espacio total/libre."
    }
    $warnings += $warning
  } elseif (($null -eq $total -or $null -eq $free) -and -not $opticalWithoutMedia) {
    $warnings += "No se pudo consultar el espacio total/libre del volumen $letter."
  }
  $volumeLabel = [string]$volume.VolumeName
  if ([string]::IsNullOrWhiteSpace($volumeLabel)) { $volumeLabel = '(sin etiqueta)' }
  $volumes += [pscustomobject]@{
    letra = $letter
    etiqueta = $volumeLabel
    sistema_archivos = [string]$volume.FileSystem
    tipo = $driveType
    perfiles_windows = $profiles
    total_bytes = $total
    libre_bytes = $free
    usado_bytes = $used
    puntos_acceso = @($rootPath)
    estado = $state
  }
}

try {
  $volumeRows = @(Get-Volume -ErrorAction Stop)
  foreach ($volume in $volumeRows) {
    if ($volume.DriveLetter) { continue }
    $volumePath = [string]$volume.Path
    $matchedPartitions = @($partitions | Where-Object {
      $volumePath -and @($_.AccessPaths) -contains $volumePath
    })
    $isNonUserPartition = @($matchedPartitions | Where-Object {
      ([string]$_.Type -match '^(System|Reserved|Recovery)$') -or
      (([string]$_.GptType).Trim('{}') -in @(
        'c12a7328-f81f-11d2-ba4b-00a0c93ec93b',
        'e3c9e316-0b5c-4db8-817d-f92df00215ae',
        'de94bba4-06d1-4d40-a16a-bfd50179d6ac'
      ))
    }).Count -gt 0
    $accessPaths = @($matchedPartitions | ForEach-Object { $_.AccessPaths } | Where-Object { $_ } | Select-Object -Unique)
    if ($volumePath -and $accessPaths -notcontains $volumePath) { $accessPaths += $volumePath }
    $profiles = @()
    foreach ($accessPath in $accessPaths) {
      foreach ($folder in @('Users', 'Usuarios')) {
        try {
          if (Test-Path -LiteralPath (Join-Path $accessPath $folder) -PathType Container -ErrorAction Stop) {
            $profiles += $folder
          }
        } catch {}
      }
    }
    $total = if ($null -ne $volume.Size) { [long]$volume.Size } else { $null }
    $free = if ($null -ne $volume.SizeRemaining) { [long]$volume.SizeRemaining } else { $null }
    $used = if ($null -ne $total -and $null -ne $free) { [Math]::Max([long]0, [long]($total - $free)) } else { $null }
    $state = if ($accessPaths.Count -gt 0) { 'Sin letra; punto de acceso disponible' } else { 'Sin letra ni punto de acceso' }
    $volumeType = [string]$volume.DriveType
    if ($volumeType -eq 'Fixed') { $volumeType = 'Fijo' }
    elseif ($volumeType -eq 'Removable') { $volumeType = 'Extraíble/USB' }
    elseif ($volumeType -eq 'Network') { $volumeType = 'Red' }
    elseif ($volumeType -match '^(CDRom|CD-ROM|Optical)$') { $volumeType = 'Óptico' }
    $volumeLabel = [string]$volume.FileSystemLabel
    if ([string]::IsNullOrWhiteSpace($volumeLabel)) { $volumeLabel = '(sin etiqueta)' }
    $volumes += [pscustomobject]@{
      letra = ''
      etiqueta = $volumeLabel
      sistema_archivos = [string]$volume.FileSystem
      tipo = $volumeType
      perfiles_windows = @($profiles | Select-Object -Unique)
      total_bytes = $total
      libre_bytes = $free
      usado_bytes = $used
      puntos_acceso = $accessPaths
      estado = $state
    }
    if ($accessPaths.Count -eq 0 -and -not $isNonUserPartition) {
      $warnings += "El volumen '$volumeLabel' no tiene letra ni punto de acceso; no se puede abrir directamente."
    } elseif ($accessPaths.Count -gt 0 -and -not $isNonUserPartition) {
      $warnings += "El volumen '$volumeLabel' no tiene letra asignada; revise sus puntos de acceso."
    }
  }
} catch {
  $warnings += "No se pudieron consultar volúmenes sin letra con Get-Volume: $($_.Exception.Message)"
}
$result = [pscustomobject]@{
  volumenes = @($volumes)
  discos_fisicos = @($physicalDisks)
  avisos = @($warnings | Select-Object -Unique)
}
"""
    inventory = _powershell_json(script, timeout=60)
    if not isinstance(inventory, dict):
        raise RuntimeError("El inventario de almacenamiento devolvió un formato no reconocido.")
    for key in ("volumenes", "discos_fisicos", "avisos"):
        if not isinstance(inventory.get(key), list):
            raise RuntimeError(
                "El inventario de almacenamiento no contiene una lista válida de {}.".format(key)
            )
    for volume in inventory.get("volumenes", []):
        if not isinstance(volume, dict):
            continue
        label = volume.get("etiqueta")
        if label is None or not str(label).strip():
            volume["etiqueta"] = "(sin etiqueta)"
        total = volume.get("total_bytes")
        free = volume.get("libre_bytes")
        if total is None or free is None:
            continue
        try:
            volume["usado_bytes"] = max(0, int(total) - int(free))
        except (TypeError, ValueError):
            continue
    return inventory


def _credential_inventory_online():
    if os.name != "nt":
        return {
            "estado": "No disponible",
            "usuario": os.environ.get("USERNAME", os.environ.get("USER", "")),
            "elementos": [],
            "nota": "Credential Manager solo se consulta desde Windows.",
        }

    from ctypes import wintypes

    class CredentialW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", wintypes.LPBYTE),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    credentials_pointer = ctypes.POINTER(ctypes.POINTER(CredentialW))
    count = wintypes.DWORD()
    credentials = credentials_pointer()
    advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
    enumerate_credentials = advapi32.CredEnumerateW
    enumerate_credentials.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(credentials_pointer),
    ]
    enumerate_credentials.restype = wintypes.BOOL
    cred_free = advapi32.CredFree
    cred_free.argtypes = [wintypes.LPVOID]
    cred_free.restype = None

    if not enumerate_credentials(
        None,
        CRED_ENUMERATE_ALL_CREDENTIALS,
        ctypes.byref(count),
        ctypes.byref(credentials),
    ):
        error_code = ctypes.get_last_error()
        if error_code == 1168:
            return {
                "estado": "Consultado",
                "usuario": os.environ.get("USERNAME", ""),
                "elementos": [],
                "nota": "No se encontraron credenciales registradas para el usuario actual.",
            }
        raise ctypes.WinError(error_code)

    try:
        elements = []
        for index in range(count.value):
            credential = credentials[index].contents
            elements.append(_credential_metadata(credential))
    finally:
        if credentials:
            cred_free(credentials)

    elements.sort(key=lambda item: (item["destino"].casefold(), item["tipo_id"]))
    note = (
        "Se enumeraron metadatos de Credential Manager del usuario actual. "
        "No se leyó ni guardó CredentialBlob ni ninguna contraseña."
    )
    if not elements:
        note = "No se encontraron credenciales registradas para el usuario actual."
    return {
        "estado": "Consultado",
        "usuario": os.environ.get("USERNAME", ""),
        "elementos": elements,
        "nota": note,
    }


def _office_inventory_online():
    installations = []
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Office\ClickToRun\Configuration",
        ) as key:
            product_ids = winreg.QueryValueEx(key, "ProductReleaseIds")[0]
            version = winreg.QueryValueEx(key, "VersionToReport")[0]
        if isinstance(product_ids, (list, tuple)):
            product_ids = ", ".join(str(item) for item in product_ids)
        installations.append({
            "producto": str(product_ids),
            "version": str(version),
            "origen": "Click-to-Run",
        })
    except OSError:
        pass

    for uninstall_path in (
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
        r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
    ):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, uninstall_path) as root:
                index = 0
                while True:
                    try:
                        subkey_name = winreg.EnumKey(root, index)
                        index += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(root, subkey_name) as app:
                            name = str(winreg.QueryValueEx(app, "DisplayName")[0])
                            try:
                                publisher = str(winreg.QueryValueEx(app, "Publisher")[0])
                            except OSError:
                                publisher = ""
                            normalized = name.casefold()
                            if "microsoft" not in publisher.casefold() or not (
                                normalized.startswith("microsoft office")
                                or "microsoft 365" in normalized
                            ):
                                continue
                            try:
                                version = str(winreg.QueryValueEx(app, "DisplayVersion")[0])
                            except OSError:
                                version = ""
                            installations.append({
                                "producto": name,
                                "version": version,
                                "origen": "Uninstall",
                            })
                    except OSError:
                        continue
        except OSError:
            continue

    activation = []
    ospp_candidates = []
    for variable in ("ProgramFiles", "ProgramFiles(x86)"):
        root = os.environ.get(variable)
        if not root:
            continue
        office_root = Path(root) / "Microsoft Office"
        for version in ("Office16", "Office15", "Office14"):
            ospp_candidates.extend((
                office_root / version / "OSPP.VBS",
                office_root / "root" / version / "OSPP.VBS",
            ))
    ospp_path = next((path for path in ospp_candidates if path.is_file()), None)
    if ospp_path is None:
        activation.append({
            "estado": "No disponible",
            "detalle": "No se encontró ospp.vbs para consultar la activación.",
        })
    else:
        try:
            result = subprocess.run(
                ["cscript.exe", "//Nologo", str(ospp_path), "/dstatus"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                activation.append({
                    "estado": "No disponible",
                    "detalle": "ospp.vbs no pudo devolver el estado de licencia.",
                })
            else:
                output = result.stdout + "\n" + result.stderr
                license_blocks = re.split(
                    r"(?im)(?=^\s*LICENSE NAME:)",
                    output,
                )
                for block in license_blocks:
                    values = {}
                    for label in ("LICENSE NAME", "LICENSE DESCRIPTION", "LICENSE STATUS"):
                        match = re.search(
                            r"(?im)^\s*" + re.escape(label) + r":\s*(.*?)\s*$",
                            block,
                        )
                        if match:
                            values[label] = match.group(1).strip()
                    if values:
                        activation.append({
                            "nombre": values.get("LICENSE NAME", ""),
                            "descripcion": values.get("LICENSE DESCRIPTION", ""),
                            "estado": values.get("LICENSE STATUS", "No indicado"),
                        })
                if not activation:
                    activation.append({
                        "estado": "No disponible",
                        "detalle": "ospp.vbs no devolvió estados de licencia reconocibles.",
                    })
        except (OSError, subprocess.TimeoutExpired):
            activation.append({
                "estado": "No disponible",
                "detalle": "No se pudo ejecutar ospp.vbs para consultar la activación.",
            })

    return {
        "instalaciones": installations,
        "cuentas": _office_identity_accounts(winreg.HKEY_CURRENT_USER),
        "activacion": activation,
    }


def build_report(source_root, profile_path, username, registry_root, is_offline,
                 offline_error=None, offline_system=None):
    offline_data = offline_system if isinstance(offline_system, dict) else {}

    def as_list(value):
        return value if isinstance(value, list) else []

    try:
        if is_offline:
            windows = {
                "adaptadores": as_list(offline_data.get("adaptadores")),
                "unidades_red": _mapped_drives(registry_root) if registry_root is not None else [],
                "carpetas_compartidas": as_list(offline_data.get("recursos_compartidos")),
                "impresoras": as_list(offline_data.get("impresoras")),
                "programas_no_microsoft": as_list(
                    offline_data.get("programas_no_microsoft")
                ),
            }
        else:
            windows = _windows_inventory()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        windows = {
            "adaptadores": [], "unidades_red": [], "carpetas_compartidas": [],
            "impresoras": [], "programas_no_microsoft": [],
            "error_consulta": str(exc),
        }
    try:
        storage = _connected_storage_inventory()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        storage = {
            "volumenes": [],
            "discos_fisicos": [],
            "avisos": ["No se pudo consultar el almacenamiento conectado: " + str(exc)],
        }
    if not isinstance(storage, dict):
        storage = {
            "volumenes": [],
            "discos_fisicos": [],
            "avisos": ["La consulta de almacenamiento devolvió un formato no reconocido."],
        }
    for key in ("volumenes", "discos_fisicos", "avisos"):
        value = storage.get(key)
        if key in {"volumenes", "discos_fisicos"}:
            storage[key] = (
                [item for item in value if isinstance(item, dict)]
                if isinstance(value, list) else []
            )
        elif value is None:
            storage[key] = []
        elif not isinstance(value, list):
            storage[key] = [value]
    if is_offline:
        offline_office = offline_data.get("office")
        office = dict(offline_office) if isinstance(offline_office, dict) else {
            "instalaciones": [],
            "cuentas": [],
            "activacion": [{
                "estado": "No consultada",
                "detalle": "La activación requiere consultar el Windows en ejecución.",
            }],
        }
        for key in ("instalaciones", "cuentas", "activacion"):
            office[key] = as_list(office.get(key))
    else:
        office = _office_inventory_online()

    limitations = [offline_error] if offline_error else []
    limitations.extend(
        "Almacenamiento conectado: " + str(warning)
        for warning in storage["avisos"]
    )
    if is_offline:
        credential_inventory = {
            "estado": "No consultado",
            "usuario": "",
            "elementos": [],
            "nota": (
                "No se accede a Credential Manager del equipo conectado en modo offline; "
                "las credenciales del disco de origen no están disponibles para este inventario."
            ),
        }
    else:
        try:
            credential_inventory = _credential_inventory_online()
        except OSError as exc:
            credential_inventory = {
                "estado": "No disponible",
                "usuario": os.environ.get("USERNAME", ""),
                "elementos": [],
                "nota": "No se pudo consultar Credential Manager: " + str(exc),
            }
            limitations.append(credential_inventory["nota"])
    os_info = {
        "equipo": offline_data.get("equipo") if is_offline else platform.node(),
        "usuario_ejecucion": os.environ.get("USERNAME", os.environ.get("USER", "")),
        "usuario_origen": username,
        "sistema_operativo": (
            offline_data.get("version_windows", "")
            if is_offline else platform.platform()
        ),
        "version_windows": offline_data.get("version_windows", "") if is_offline else "",
        "fecha_informe": datetime.now().astimezone().isoformat(),
        "modo_origen": "Disco conectado (offline)" if is_offline else "Equipo en ejecución",
        "raiz_origen": str(source_root),
    }
    if not os_info["version_windows"] and not is_offline:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
                os_info["version_windows"] = _windows_version_from_registry(key)
        except OSError:
            os_info["version_windows"] = platform.platform()
    if not os_info["sistema_operativo"]:
        os_info["sistema_operativo"] = os_info["version_windows"]
    if is_offline and not os_info["equipo"]:
        os_info["equipo"] = "No disponible desde el hive offline"
    if is_offline and not os_info["version_windows"]:
        os_info["version_windows"] = "No disponible desde el hive offline"

    outlook = _outlook_profiles(registry_root) if registry_root is not None else []
    if is_offline and registry_root is None:
        outlook_note = "No se pudo cargar NTUSER.DAT; no fue posible leer perfiles de Outlook offline."
    else:
        outlook_note = (
            "Se enumeran los perfiles y valores de cuenta legibles del registro; "
            "algunos datos de Outlook se almacenan en estructuras MAPI y pueden requerir reautenticación."
        )
        if any(
            profile.get("version_office") == "12.0"
            for entry in outlook for profile in entry.get("perfiles", [])
        ):
            outlook_note += (
                " Se detectó Office 2007 (12.0): en Microsoft 365 no se recomienda "
                "importar directamente su perfil .reg; configure un perfil moderno "
                "y agregue los archivos PST respaldados."
            )
    thunderbird = _thunderbird_profiles(profile_path, limitations)
    certificates = (
        _certificate_inventory() if not is_offline
        else _offline_certificate_files(profile_path, limitations)
    )
    if is_offline:
        certificates_note = (
            "En modo docking no se exportan certificados privados del perfil offline: "
            "la clave puede estar protegida por DPAPI y requerir el equipo/perfil original. "
            "Los almacenes y claves protegidos no son equivalentes a archivos PFX."
        )
    else:
        certificates_note = (
            "La exportabilidad se comprueba para las claves privadas visibles al usuario "
            "actual; la exportación PFX requiere la contraseña indicada antes de copiar."
        )
    printers = []
    for item in windows.get("impresoras", []):
        if not isinstance(item, dict):
            printers.append(item)
            continue
        printer = dict(item)
        if not printer.get("tipo_conexion"):
            port = str(printer.get("puerto", "") or "")
            if "no disponible" in port.casefold():
                printer["tipo_conexion"] = "No disponible"
            elif (
                printer.get("compartida")
                or port.startswith("\\\\")
                or port.casefold().startswith("wsd-")
            ):
                printer["tipo_conexion"] = "Red"
            elif "usb" in port.casefold():
                printer["tipo_conexion"] = "USB"
            else:
                printer["tipo_conexion"] = "Local/puerto"
        printers.append(printer)

    report = {
        "equipo": os_info,
        "red": {
            "adaptadores": windows.get("adaptadores", []),
            "unidades_mapeadas": windows.get("unidades_red", []),
        },
        "almacenamiento": storage,
        "recursos_compartidos": windows.get("carpetas_compartidas", []),
        "impresoras": printers,
        "programas_no_microsoft": windows.get("programas_no_microsoft", []),
        "office": office,
        "credenciales_windows": credential_inventory,
        "perfiles_correo": {
            "thunderbird": thunderbird,
            "outlook": outlook,
            "nota_outlook": outlook_note,
        },
        "certificados": {
            "inventario": certificates,
            "nota": certificates_note,
        },
        "notas_credenciales": PASSWORD_NOTE,
        "no_automatizado_y_alternativas": list(NO_AUTOMATIZADO_ALTERNATIVAS),
        "limitaciones": limitations,
    }
    if windows.get("error_consulta"):
        report["limitaciones"].append("Consultas de Windows: " + windows["error_consulta"])
    report["limitaciones"].extend(as_list(offline_data.get("limitaciones")))
    return report


def _format_report_value(value, indent=2):
    prefix = " " * indent
    if isinstance(value, dict):
        if not value:
            return [prefix + "(sin datos)"]
        lines = []
        for key, child in value.items():
            if isinstance(child, (dict, list)):
                lines.append(prefix + str(key) + ":")
                lines.extend(_format_report_value(child, indent + 2))
            else:
                lines.append(prefix + "{}: {}".format(key, child))
        return lines
    if isinstance(value, list):
        if not value:
            return [prefix + "(sin datos)"]
        lines = []
        for child in value:
            if isinstance(child, (dict, list)):
                lines.append(prefix + "-")
                lines.extend(_format_report_value(child, indent + 2))
            else:
                lines.append(prefix + "- " + str(child))
        return lines
    return [prefix + str(value)]


def _render_report_value(value):
    if isinstance(value, dict):
        if not value:
            return "<p class=\"empty\">Sin datos</p>"
        entries = []
        for key, child in value.items():
            entries.append(
                "<div class=\"entry\"><dt>{}</dt><dd>{}</dd></div>".format(
                    html.escape(str(key)),
                    _render_report_value(child),
                )
            )
        return "<dl>{}</dl>".format("".join(entries))
    if isinstance(value, list):
        if not value:
            return "<p class=\"empty\">Sin datos</p>"
        return "<ul>{}</ul>".format(
            "".join("<li>{}</li>".format(_render_report_value(child)) for child in value)
        )
    return html.escape(str(value))


def _format_storage_size(value):
    if value is None or value == "":
        return "No disponible"
    try:
        amount = max(0, int(value))
    except (TypeError, ValueError):
        if isinstance(value, (dict, list, tuple)):
            return _storage_text(value)
        return str(value).strip() or "No disponible"
    if amount < 1024:
        return "{} B".format(amount)
    amount = float(amount)
    for unit in ("KB", "MB", "GB", "TB"):
        amount /= 1024
        if amount < 1024 or unit == "TB":
            return "{:.1f} {}".format(amount, unit)


def _storage_text(value):
    if value is None:
        return "No disponible"
    if isinstance(value, str):
        return value.strip() or "No disponible"
    if isinstance(value, (list, tuple)):
        return (
            ", ".join(
                _storage_text(item) for item in value
                if item is not None and str(item).strip()
            )
            or "No detectado"
        )
    if isinstance(value, dict):
        if not value:
            return "No detectado"
        return "; ".join(
            "{}: {}".format(key, _storage_text(item))
            for key, item in value.items()
            if item is not None and str(item).strip()
        ) or "No detectado"
    return str(value)


def _volume_text_row(volume):
    return [
        _storage_text(volume.get("letra")) if volume.get("letra") else "(sin letra)",
        _storage_text(volume.get("etiqueta")),
        _storage_text(volume.get("sistema_archivos")),
        _storage_text(volume.get("tipo")),
        _storage_text(volume.get("perfiles_windows")),
        _format_storage_size(volume.get("total_bytes")),
        _format_storage_size(volume.get("libre_bytes")),
        _format_storage_size(volume.get("usado_bytes")),
        "{}; {}".format(
            _storage_text(volume.get("estado")),
            _storage_text(volume.get("puntos_acceso")),
        ),
    ]


def _disk_partitions_text(disk):
    partitions = disk.get("particiones", [])
    entries = []
    for partition in partitions:
        letter = partition.get("letra") or "(sin letra)"
        access_paths = _storage_text(partition.get("puntos_acceso"))
        detail = "Partición {} {}".format(
            _storage_text(partition.get("numero")), letter,
        )
        if partition.get("tipo"):
            detail += " ({})".format(partition["tipo"])
        if access_paths != "No detectado":
            detail += " [{}]".format(access_paths)
        entries.append(detail)
    if entries:
        return "; ".join(entries)
    letters = disk.get("letras", [])
    return _storage_text(letters) if letters else "No disponibles"


def _format_storage_text(storage):
    volumes = storage.get("volumenes", [])
    disks = storage.get("discos_fisicos", [])
    lines = [
        "Unidades y volúmenes:",
        "Letra | Etiqueta | Sistema de archivos | Tipo | Perfiles Windows | Total | Libre | Usado | Estado y acceso",
        "-" * 150,
    ]
    if volumes:
        for volume in volumes:
            lines.append(" | ".join(_volume_text_row(volume)))
    else:
        lines.append("No se pudieron consultar volúmenes.")
    lines.extend([
        "",
        "Discos físicos:",
        "N.º | Modelo | Tipo/interfaz | Tamaño | Estado | Particiones/letras asociadas",
        "-" * 110,
    ])
    if disks:
        for disk in disks:
            lines.append(" | ".join((
                _storage_text(disk.get("numero")),
                _storage_text(disk.get("modelo")),
                _storage_text(disk.get("tipo_interfaz")),
                _format_storage_size(disk.get("tamaño_bytes")),
                "{}; salud: {}".format(
                    _storage_text(disk.get("estado")),
                    _storage_text(disk.get("salud")),
                ),
                _disk_partitions_text(disk),
            )))
    else:
        lines.append("No se pudieron consultar discos físicos.")
    warnings = storage.get("avisos", [])
    lines.extend(["", "Avisos de almacenamiento:"])
    if warnings:
        lines.extend("- " + str(warning) for warning in warnings)
    else:
        lines.append("Sin avisos.")
    return lines


def _render_storage_table(headers, rows, empty_message):
    if not rows:
        return '<p class="empty">{}</p>'.format(html.escape(empty_message))
    header_html = "".join(
        "<th scope=\"col\">{}</th>".format(html.escape(str(header)))
        for header in headers
    )
    row_html = []
    for row in rows:
        cells = "".join(
            "<td>{}</td>".format(html.escape(str(value)))
            for value in row
        )
        row_html.append("<tr>{}</tr>".format(cells))
    return (
        '<div class="table-wrap"><table class="data-table"><thead><tr>{}</tr></thead>'
        "<tbody>{}</tbody></table></div>"
    ).format(header_html, "".join(row_html))


def _render_storage_tables(storage):
    volume_rows = [_volume_text_row(volume) for volume in storage.get("volumenes", [])]
    disk_rows = [
        [
            _storage_text(disk.get("numero")),
            _storage_text(disk.get("modelo")),
            _storage_text(disk.get("tipo_interfaz")),
            _format_storage_size(disk.get("tamaño_bytes")),
            "{}; salud: {}".format(
                _storage_text(disk.get("estado")),
                _storage_text(disk.get("salud")),
            ),
            _disk_partitions_text(disk),
        ]
        for disk in storage.get("discos_fisicos", [])
    ]
    sections = [
        "<h3>Unidades y volúmenes</h3>",
        _render_storage_table(
            (
                "Letra", "Etiqueta", "Sistema de archivos", "Tipo",
                "Perfiles Windows", "Total", "Libre", "Usado", "Estado y acceso",
            ),
            volume_rows,
            "No se pudieron consultar volúmenes.",
        ),
        "<h3>Discos físicos</h3>",
        _render_storage_table(
            ("N.º", "Modelo", "Tipo/interfaz", "Tamaño", "Estado", "Particiones/letras asociadas"),
            disk_rows,
            "No se pudieron consultar discos físicos.",
        ),
    ]
    warnings = storage.get("avisos", [])
    if warnings:
        sections.append(
            '<div class="notice"><strong>Avisos y limitaciones</strong><ul>{}</ul></div>'.format(
                "".join(
                    "<li>{}</li>".format(html.escape(str(warning)))
                    for warning in warnings
                )
            )
        )
    else:
        sections.append('<p class="empty">Sin avisos de almacenamiento.</p>')
    return '<div class="storage-inventory">{}</div>'.format("".join(sections))


def _manual_guide_steps(report, package_root=None):
    def show(value, fallback="no registrado"):
        if value is None or value == "":
            return fallback
        if isinstance(value, (list, tuple)):
            values = [str(item) for item in value if item not in (None, "")]
            return ", ".join(values) if values else fallback
        return str(value)

    equipment = report.get("equipo", {})
    source_user = str(equipment.get("usuario_origen") or "<usuario antiguo>")
    package_path = Path(package_root) if package_root else None
    profile_path = (
        str(package_path / "03_Perfil" / source_user)
        if package_path else "PAQUETE\\03_Perfil\\<usuario antiguo>"
    )
    browser_path = (
        str(package_path / "04_AppData" / source_user / "Navegadores")
        if package_path else "PAQUETE\\04_AppData\\<usuario antiguo>\\Navegadores"
    )

    network = report.get("red", {})
    adapter_details = []
    for adapter in network.get("adaptadores", []):
        if not isinstance(adapter, dict):
            continue
        dhcp = adapter.get("dhcp")
        mode = "automática (DHCP)" if dhcp is True else (
            "manual/estática" if dhcp is False else "no indicado"
        )
        adapter_details.append(
            "{} | modo: {} | IP: {} | máscara: {} | puerta de enlace: {} | DNS: {}".format(
                adapter.get("nombre", "Adaptador"),
                mode,
                show(adapter.get("ips")),
                show(adapter.get("mascaras")),
                show(adapter.get("puertas_enlace")),
                show(adapter.get("dns")),
            )
        )
    if not adapter_details:
        adapter_details = ["No hay adaptadores de red en el informe."]

    mapped_drives = network.get("unidades_mapeadas", [])
    network_details = [
        "Unidad {} -> ruta {}.".format(
            item.get("letra", "sin letra"),
            item.get("ruta_unc", "sin ruta"),
        )
        for item in mapped_drives if isinstance(item, dict)
    ]
    for share in report.get("recursos_compartidos", []):
        if isinstance(share, dict):
            network_details.append(
                "Carpeta compartida {} -> ruta {}; descripción: {}.".format(
                    share.get("nombre", "sin nombre"),
                    share.get("ruta", "sin ruta"),
                    share.get("descripcion") or "sin descripción",
                )
            )
    if not network_details:
        network_details = [
            "No se detectaron unidades mapeadas ni carpetas compartidas locales."
        ]

    credentials = report.get("credenciales_windows", {})
    credential_items = credentials.get("elementos", [])
    credential_details = [
        "Credencial guardada: destino {} | tipo {} | usuario {} (la contraseña no se transfiere).".format(
            item.get("destino", "no indicado"),
            item.get("tipo", "no indicado"),
            item.get("usuario") or "no indicado",
        )
        for item in credential_items if isinstance(item, dict)
    ]
    if not credential_details:
        credential_details = [
            credentials.get("nota")
            or "No hay credenciales de Windows para revisar en este informe."
        ]

    mail_profiles = report.get("perfiles_correo", {})
    mail_details = []
    for kind in ("outlook", "thunderbird"):
        entries = mail_profiles.get(kind, [])
        names = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            nested_profiles = entry.get("perfiles", [])
            if nested_profiles:
                names.extend(
                    "{} ({} {})".format(
                        profile.get("nombre") or "Perfil detectado",
                        profile.get("version_office_nombre")
                        or entry.get("version_office_nombre")
                        or "Office",
                        profile.get("version_office")
                        or entry.get("version_office")
                        or "",
                    ).strip()
                    for profile in nested_profiles if isinstance(profile, dict)
                )
            else:
                names.append(str(entry.get("nombre") or entry.get("perfil") or "Perfil detectado"))
        mail_details.append(
            "{} detectado: {}.".format(
                kind.capitalize(),
                ", ".join(names) if names else "ninguno",
            )
        )
    if any(
        profile.get("version_office") == "12.0"
        for entry in mail_profiles.get("outlook", [])
        if isinstance(entry, dict)
        for profile in entry.get("perfiles", [])
        if isinstance(profile, dict)
    ):
        mail_details.append(
            "Office 2007 (12.0): cree primero el perfil nuevo de Microsoft 365; "
            "no importe directamente el .reg antiguo y agregue después los archivos PST."
        )

    printer_details = []
    for item in report.get("impresoras", []):
        if not isinstance(item, dict):
            continue
        printer_details.append(
            "{} | predeterminada: {} | puerto/IP: {} | conexión: {} | controlador: {}.".format(
                item.get("nombre", "Impresora"),
                "sí" if item.get("predeterminada") else "no",
                item.get("puerto") or "no registrado",
                item.get("tipo_conexion") or "no registrada",
                item.get("controlador") or "no incluido en este informe",
            )
        )
    if not printer_details:
        printer_details = ["No se detectaron impresoras en el informe."]

    certificates = report.get("certificados", {})
    certificate_details = [
        "{} | almacén: {} | clave privada: {} | exportable: {}.".format(
            item.get("asunto", "Certificado"),
            item.get("almacen", "no indicado"),
            "sí" if item.get("tiene_clave_privada") else "no/no detectada",
            "sí" if item.get("exportable") else "no/no detectado",
        )
        for item in certificates.get("inventario", [])
        if isinstance(item, dict)
    ]
    if not certificate_details:
        certificate_details = [
            certificates.get("nota") or "No se detectaron certificados en el informe."
        ]

    programs = report.get("programas_no_microsoft", [])
    program_names = [
        str(item.get("nombre", "Programa"))
        for item in programs if isinstance(item, dict)
    ]
    program_details = (
        ["Programas detectados: " + ", ".join(program_names)]
        if program_names else
        ["Consulte {}\\{}; no se detectaron programas.".format(
            PROGRAMS_DIRECTORY_NAME,
            PROGRAM_INVENTORY_NAME,
        )]
    )
    machine_details = [
        "Equipo antiguo: {} | usuario: {} | Windows: {} | disco origen: {} | modo: {}.".format(
            equipment.get("equipo", "no indicado"),
            source_user,
            equipment.get("version_windows") or equipment.get("sistema_operativo", "no indicado"),
            equipment.get("raiz_origen", "no indicada"),
            equipment.get("modo_origen", "no indicado"),
        )
    ]
    package_details = (
        ["Carpeta del paquete: {}".format(package_path)]
        if package_path else
        ["Busque la carpeta que contiene 06_Scripts_Windows11 y 00_Informe_Equipo."]
    )

    return [
        {
            "titulo": "Antes de empezar: elegir paquete y perfil de destino",
            "instrucciones": machine_details + package_details + [
                "La restauración mueve al destino los archivos restaurados del paquete. Si necesita repetirla, conserve una copia adicional antes de empezar. En la aplicación elija Docking > Restaurar datos; seleccione el paquete detectado, el usuario de Windows de destino y marque la confirmación antes de pulsar Restaurar paquete.",
                "La búsqueda local muestra carpetas Migracion_* de la raíz del disco del sistema. Si no aparece, pulse Examinar y seleccione la carpeta que contiene 06_Scripts_Windows11\\Restaurar_Windows11.ps1 y restauracion_config.json.",
                "Durante la restauración no seleccione el disco antiguo ni el perfil de origen: elija el perfil de Windows nuevo donde deben quedar los datos.",
                "Si no puede usar la aplicación, abra el paquete en el Explorador de archivos y siga los pasos siguientes; copie solo los datos indicados, no toda la carpeta del sistema.",
            ],
        },
        {
            "titulo": "Archivos personales: Escritorio, Documentos y fotos",
            "instrucciones": [
                "En el paquete abra {}. En otra ventana abra la carpeta del usuario de destino, normalmente C:\\Users\\<usuario nuevo>.".format(profile_path),
                "Copie Escritorio a Escritorio, Documentos a Documentos, Descargas a Descargas, Imágenes a Imágenes, Música a Música y Vídeos a Vídeos. Si los nombres aparecen en inglés, use Desktop, Documents, Downloads, Pictures, Music y Videos.",
                "Si Windows pregunta qué hacer con un archivo que ya existe, elija conservar ambas versiones hasta comprobarlas; no reemplace carpetas completas sin revisar su contenido.",
                "No copie 01_Raiz_Disco\\Windows, Program Files ni todo el disco antiguo sobre C:. No copie AppData completo manualmente; use la restauración automática para los ajustes compatibles.",
            ],
        },
        {
            "titulo": "Navegadores: marcadores y contraseñas",
            "instrucciones": [
                "Los datos de perfil guardados por el programa están bajo {}. Abra Chrome, Edge, Brave o Firefox con la cuenta del usuario de destino y compruebe primero los marcadores.".format(browser_path),
                "Para importar marcadores HTML: Chrome -> chrome://bookmarks/ -> menú -> Importar marcadores; Edge -> edge://favorites/ -> menú -> Importar favoritos; Brave -> brave://bookmarks/ -> menú -> Importar; Firefox -> Ctrl+Shift+O -> Importar y respaldar -> Importar marcadores desde HTML.",
                "Para importar contraseñas CSV: Chrome -> chrome://password-manager/settings; Edge -> edge://wallet/passwords; Brave -> brave://password-manager/settings; Firefox -> about:logins. En el gestor del navegador, elija Importar desde archivo/CSV (el nombre puede variar según la versión).",
                "Si necesita exportar contraseñas en el PC de origen, use el gestor del navegador y elija Exportar a CSV. El CSV no se importa automáticamente a la base cifrada; no lo abra ni envíe por correo. Tras confirmar la importación, elimine el CSV del paquete de forma segura.",
                "No copie Login Data, Cookies, logins.json ni key4.db entre equipos; están protegidos por el navegador y el sistema.",
            ],
        },
        {
            "titulo": "Correo, Outlook y archivos PST",
            "instrucciones": [
                "En el equipo de destino, abra Outlook o Thunderbird e inicie sesión de nuevo con la contraseña actual; complete la verificación en dos pasos si se solicita. Las contraseñas y tokens no se transfieren.",
                "Después de configurar la cuenta, abra Archivo -> Abrir y exportar -> Abrir archivo de datos de Outlook y seleccione el .pst restaurado, normalmente en Documentos\\Outlook Files. También puede asignarlo en Archivo -> Configuración de la cuenta -> Archivos de datos.",
                "Si no encuentra el PST, abra el Explorador dentro del paquete y busque *.pst. Si hay un CORREO.txt, consulte sus datos de cuenta en privado; no lo importe como archivo de configuración ni comparta sus contraseñas.",
                "Los archivos .ost son cachés: normalmente se vuelven a crear al iniciar sesión y sincronizar. No los use como sustituto del .pst.",
                "Perfiles detectados: " + "; ".join(mail_details),
            ],
        },
        {
            "titulo": "Red, unidades mapeadas y carpetas compartidas",
            "instrucciones": [
                "Datos del equipo de origen: " + "; ".join(machine_details),
            ] + adapter_details + network_details + credential_details + [
                "Si el adaptador usaba DHCP/automático, deje la asignación automática en el equipo nuevo. Si era una IP manual, abra Configuración -> Red e Internet -> Ethernet/Wi-Fi -> Asignación de IP -> Editar -> Manual e introduzca IP, máscara, puerta de enlace y DNS de la línea correspondiente; confirme primero con el administrador de red que esos valores siguen libres.",
                "Para conectar una unidad: Explorador de archivos -> Este equipo -> … -> Conectar a unidad de red; elija la letra y escriba la ruta UNC indicada arriba, marque Volver a conectar al iniciar sesión e inicie sesión cuando se solicite.",
                "Para recrear una carpeta compartida, cree o localice la carpeta, clic derecho -> Propiedades -> Compartir -> Uso compartido avanzado -> Permisos. Revise también la pestaña Seguridad. El informe no guarda la lista de permisos; consúltela en el PC antiguo y conceda solo los accesos necesarios.",
                "Las credenciales guardadas solo identifican destinos y usuarios; escriba de nuevo las contraseñas en Windows cuando se soliciten.",
            ],
        },
        {
            "titulo": "Impresoras: puerto, controlador y predeterminada",
            "instrucciones": [
                "Impresoras detectadas: " + "; ".join(printer_details),
                "En el PC antiguo, si falta el controlador en el informe, abra Configuración -> Bluetooth y dispositivos -> Impresoras y escáneres -> impresora -> Propiedades de impresora -> Opciones avanzadas y anote el nombre del controlador.",
                "En el equipo nuevo, descargue el controlador solo desde Windows Update o el sitio oficial del fabricante. Para una impresora de red elija Agregar dispositivo -> Agregar manualmente -> Agregar mediante dirección TCP/IP e introduzca el puerto/IP del informe; para una impresora compartida escriba \\\\servidor\\impresora.",
                "Imprima una página de prueba. En Impresoras y escáneres abra la impresora correcta y elija Establecer como predeterminada si así se indica en el inventario.",
                "El inventario actual no captura el controlador ni los permisos de impresión; si el puerto aparece como no disponible, consúltelo en el equipo antiguo antes de desconectarlo.",
            ],
        },
        {
            "titulo": "Certificados PFX",
            "instrucciones": [
                "La restauración desde la interfaz deja los PFX en el paquete. Inicie sesión en la cuenta de destino y abra Win+R -> certmgr.msc -> Personal -> Certificados -> clic derecho -> Todas las tareas -> Importar.",
                "Seleccione el archivo .pfx y el almacén Personal (Usuario actual); escriba la contraseña del PFX. En Protección de clave privada, marque «Marcar esta clave como exportable» si el asistente ofrece la opción y necesita poder exportarla de nuevo.",
                "Marcar la clave como exportable aumenta el riesgo si alguien obtiene el PFX o el perfil. Proteja el archivo y elimine las copias temporales cuando termine. La opción solo está disponible si el PFX contiene una clave privada exportable.",
                "Los certificados sin PFX y las claves privadas de un Windows conectado en modo Docking offline no se pueden reconstruir desde el informe; use el PC/perfil original o solicite el PFX a quien lo emitió.",
                "Certificados detectados: " + "; ".join(certificate_details),
            ],
        },
        {
            "titulo": "Reinstalación de programas",
            "instrucciones": [
                "Instale cada programa con su instalador oficial; no copie su carpeta desde Program Files esperando que quede instalado.",
                "Consulte {}\\{} para nombres y versiones. El script {}\\{} es solo una referencia: revise cada comando antes de ejecutarlo.".format(
                    PROGRAMS_DIRECTORY_NAME,
                    PROGRAM_INVENTORY_NAME,
                    PROGRAMS_DIRECTORY_NAME,
                    WINGET_INSTALLER_NAME,
                ),
                "Compruebe licencias, complementos y preferencias al abrir cada programa.",
            ] + program_details,
        },
        {
            "titulo": "Activación de Windows y Office",
            "instrucciones": [
                "Compruebe la activación de Windows mediante Configuración -> Sistema -> Activación; use la licencia digital u OEM del equipo.",
                "Abra Office e inicie sesión con la cuenta asociada a la licencia; complete la activación si se solicita.",
                "Si la licencia no se reactiva automáticamente, contacte al administrador o proveedor de licencias. No busque ni copie claves desde archivos del sistema.",
            ],
        },
        {
            "titulo": "Revisión final y protección de datos",
            "instrucciones": [
                "Compruebe documentos, fotos, correo, marcadores, unidades, carpetas compartidas, impresoras, certificados y programas antes de borrar o reutilizar el disco antiguo.",
                "Abra CORREO.txt u otros documentos con datos de acceso solo en privado. No comparta el paquete ni el CSV de contraseñas; elimine copias temporales cuando termine y cambie cualquier contraseña que se haya expuesto.",
                "Anote las tareas que no se pudieron completar y conserve el informe hasta que el usuario confirme que puede trabajar con el equipo nuevo.",
            ],
        },
    ]


def _write_manual_guide(report, report_dir):
    steps = _manual_guide_steps(report, report_dir.parent)
    text_lines = [
        "GUÍA DE PASOS MANUALES PARA WINDOWS 11",
        "=" * 40,
        "Elija el paquete, restaure los datos y complete las comprobaciones siguientes.",
        "",
    ]
    for number, step in enumerate(steps, start=1):
        text_lines.append("{}. {}".format(number, step["titulo"]))
        text_lines.extend("   - " + instruction for instruction in step["instrucciones"])
        text_lines.append("")
    (report_dir / "GUIA_PASOS_MANUALES.txt").write_text(
        "\n".join(text_lines), encoding="utf-8",
    )

    steps_html = []
    for number, step in enumerate(steps, start=1):
        instructions = "".join(
            "<li>{}</li>".format(html.escape(instruction))
            for instruction in step["instrucciones"]
        )
        steps_html.append(
            '<li class="guide-step"><h2>{}. {}</h2><ul>{}</ul></li>'.format(
                number,
                html.escape(step["titulo"]),
                instructions,
            )
        )
    (report_dir / "GUIA_PASOS_MANUALES.html").write_text(
        "<!doctype html><html lang=\"es\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Guía de pasos manuales</title><style>"
        "body{{font:16px/1.55 Segoe UI,Arial,sans-serif;background:#f3f6fa;color:#1d2733;"
        "margin:0;padding:24px}}main{{max-width:1000px;margin:auto}}"
        "header,.guide-step{{background:#fff;border:1px solid #dce3eb;border-radius:10px;"
        "padding:20px 24px;margin:0 0 14px;box-shadow:0 2px 6px #1522380a}}"
        "h1,h2{{color:#164a75;margin-top:0}}ol{{padding-left:28px}}"
        ".guide-step{{padding-left:24px}}li{{margin:7px 0}}"
        "@media print{{body{{background:#fff;padding:0}}header,.guide-step{{box-shadow:none;"
        "break-inside:avoid}}}}</style></head><body><main>"
        "<header><h1>Guía de pasos manuales</h1>"
        "<p>Use esta lista para completar las tareas que Windows no puede transferir automáticamente.</p></header>"
        "<ol>{}</ol></main></body></html>".format("".join(steps_html)),
        encoding="utf-8",
    )


def write_report(report, report_dir):
    report_dir.mkdir(parents=True, exist_ok=True)
    json_path = report_dir / "INFORME_PC.json"
    text_path = report_dir / "INFORME_PC.txt"
    html_path = report_dir / "INFORME_PC.html"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    equipo = report["equipo"]
    lines = [
        "INFORME DE MIGRACIÓN DE EQUIPO",
        "=" * 32,
        "Equipo: " + equipo["equipo"],
        "Usuario de origen: " + equipo["usuario_origen"],
        "Usuario que ejecuta: " + equipo["usuario_ejecucion"],
        "Sistema operativo: " + (equipo["version_windows"] or equipo["sistema_operativo"]),
        "Modo: " + equipo["modo_origen"],
        "Raíz de origen: " + equipo["raiz_origen"],
        "Fecha: " + equipo["fecha_informe"],
        "",
    ]
    sections = [
        ("ADAPTADORES DE RED", report["red"]["adaptadores"]),
        ("UNIDADES DE RED MAPEADAS", report["red"]["unidades_mapeadas"]),
        (
            "DISCOS Y VOLÚMENES CONECTADOS",
            report.get("almacenamiento", {}),
        ),
        ("CARPETAS COMPARTIDAS LOCALES", report["recursos_compartidos"]),
        (
            "CREDENCIALES REGISTRADAS (SIN CONTRASEÑAS)",
            [report.get("credenciales_windows", {
                "estado": "No disponible",
                "nota": "El informe no contiene inventario de Credential Manager.",
                "elementos": [],
            })],
        ),
        ("IMPRESORAS", report["impresoras"]),
        ("PROGRAMAS NO MICROSOFT", report["programas_no_microsoft"]),
        ("OFFICE Y ACTIVACIÓN", [report["office"]]),
        ("PERFILES DE THUNDERBIRD", report["perfiles_correo"]["thunderbird"]),
        ("PERFILES DE OUTLOOK", report["perfiles_correo"]["outlook"]),
        ("CERTIFICADOS", report["certificados"]["inventario"]),
        ("LIMITACIONES", report["limitaciones"]),
        (
            "NO AUTOMATIZADO Y ALTERNATIVAS",
            report.get("no_automatizado_y_alternativas", list(NO_AUTOMATIZADO_ALTERNATIVAS)),
        ),
    ]
    for title, items in sections:
        lines.extend([title, "-" * len(title)])
        if title == "DISCOS Y VOLÚMENES CONECTADOS":
            lines.extend(_format_storage_text(items))
        elif not items:
            lines.append("No se detectaron elementos.")
        else:
            for item in items:
                lines.extend(_format_report_value(item))
        lines.append("")
    text_path.write_text("\n".join(lines), encoding="utf-8")

    metadata = (
        ("Equipo", equipo["equipo"]),
        ("Usuario de origen", equipo["usuario_origen"]),
        ("Usuario que ejecuta", equipo["usuario_ejecucion"]),
        ("Sistema operativo", equipo["version_windows"] or equipo["sistema_operativo"]),
        ("Modo", equipo["modo_origen"]),
        ("Raíz de origen", equipo["raiz_origen"]),
        ("Fecha", equipo["fecha_informe"]),
    )
    metadata_html = "".join(
        "<div class=\"meta\"><span>{}</span><strong>{}</strong></div>".format(
            html.escape(label), html.escape(str(value)),
        )
        for label, value in metadata
    )
    sections_html = []
    for title, items in sections:
        if title == "DISCOS Y VOLÚMENES CONECTADOS":
            contents = _render_storage_tables(items)
        else:
            contents = _render_report_value(items) if items else (
                "<p class=\"empty\">No se detectaron elementos.</p>"
            )
        sections_html.append(
            "<section><h2>{}</h2>{}</section>".format(
                html.escape(title),
                contents,
            )
        )
    html_path.write_text(
        "<!doctype html><html lang=\"es\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<title>Informe de migración - {}</title><style>"
        "body{{font:15px/1.5 Segoe UI,Arial,sans-serif;background:#f3f6fa;color:#1d2733;"
        "margin:0;padding:28px}}main{{max-width:1100px;margin:auto}}"
        "header,section{{background:#fff;border:1px solid #dce3eb;border-radius:10px;"
        "padding:20px 24px;margin:0 0 16px;box-shadow:0 2px 6px #1522380a}}"
        "h1{{margin:0 0 6px;color:#164a75}}h2{{margin:0 0 14px;font-size:19px;"
        "color:#164a75}}.metadata{{display:grid;grid-template-columns:repeat(auto-fit,"
        "minmax(210px,1fr));gap:10px;margin-top:18px}}.meta{{background:#f3f6fa;"
        "padding:10px 12px;border-radius:6px;overflow-wrap:anywhere}}.meta span,"
        ".meta strong{{display:block}}.meta span{{font-size:12px;color:#5a6877}}"
        "dl{{margin:0}}.entry{{display:grid;grid-template-columns:minmax(150px,25%) 1fr;"
        "gap:12px;padding:8px 0;border-top:1px solid #e8edf2}}dt{{font-weight:600}}"
        "dd{{margin:0;overflow-wrap:anywhere}}ul{{margin:0;padding-left:22px}}"
        "li{{margin:5px 0}}.empty{{color:#64748b;font-style:italic;margin:0}}"
        "h3{{margin:20px 0 10px;color:#285d82;font-size:16px}}"
        ".table-wrap{{overflow-x:auto;margin:8px 0 18px}}.data-table{{width:100%;"
        "border-collapse:collapse;font-size:13px;min-width:760px}}.data-table th,"
        ".data-table td{{padding:8px 10px;text-align:left;vertical-align:top;"
        "border:1px solid #dce3eb;overflow-wrap:anywhere}}.data-table th{{background:#164a75;"
        "color:#fff}}.data-table tbody tr:nth-child(even){{background:#f3f6fa}}"
        ".notice{{margin-top:14px;padding:12px 16px;background:#fff7e6;"
        "border-left:4px solid #d99100;border-radius:4px}}"
        "@media print{{body{{background:#fff;padding:0}}header,section{{box-shadow:none;"
        "break-inside:avoid}}}}</style></head><body><main><header><h1>Informe de migración</h1>"
        "<div>Inventario del equipo de origen</div><div class=\"metadata\">{}</div></header>{}"
        "</main></body></html>".format(
            html.escape(str(equipo["equipo"])),
            metadata_html,
            "".join(sections_html),
        ),
        encoding="utf-8",
    )
    _write_manual_guide(report, report_dir)
    return text_path, json_path