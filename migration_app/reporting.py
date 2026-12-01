"""Equipo y perfil de origen: inventario no secreto en formato JSON."""

import configparser
import html
import json
import os
import platform
import re
import stat
import subprocess
import winreg
from datetime import datetime
from pathlib import Path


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
    "DPAPI está ligada al equipo de origen. Para migrar esas contraseñas, use la "
    "sincronización o exportación CSV oficial desde el navegador de origen y proteja "
    "el archivo exportado. Firefox: se copian logins.json y key4.db como archivos "
    "cifrados del perfil, sin descifrarlos; su disponibilidad puede depender de la "
    "contraseña primaria de Firefox. No se inspecciona el SAM ni se migran tokens."
)
NO_AUTOMATIZADO_ALTERNATIVAS = (
    "Contraseñas de Chrome, Edge y Brave: DPAPI las vincula al equipo de origen. "
    "Expórtelas e impórtelas mediante el CSV oficial del navegador o use sincronización.",
    "Contraseñas y tokens de correo, y rutas MAPI binarias de Outlook: pueden requerir "
    "autenticación de nuevo. Si cambia el nombre de usuario o la ruta, reasigne los archivos "
    ".pst en Outlook > Archivos de datos.",
    "Certificados con clave privada en modo Docking offline: no se exportan; la clave puede "
    "requerir el equipo/perfil original. Use un .pfx exportado previamente o el equipo original. "
    "En modo online, solo se exportan claves privadas exportables y se requiere la contraseña PFX elegida.",
    r"Programas de terceros: reinstálelos en Windows 11 usando 02_Programas_No_Microsoft\inventario.json "
    r"o el script orientativo 02_Programas_No_Microsoft\instalar_winget_sugerido.ps1; "
    "las carpetas copiadas son solo respaldo y consulta.",
    "No se extraen claves completas de Windows/Office ni se consulta el hive SAM. Para Windows, "
    "use la activación digital/OEM; para Office, inicie sesión con la cuenta asociada.",
    r"Descubrimiento de red con net view: firewall o permisos pueden impedir listar recursos. "
    r"Escriba directamente la ruta UNC, por ejemplo \\equipo\recurso.",
)


def _powershell(script, timeout=45):
    executable = "powershell.exe"
    completed = subprocess.run(
        [executable, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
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
    paths = [
        r"Software\Microsoft\Office\16.0\Outlook\Profiles",
        r"Software\Microsoft\Office\15.0\Outlook\Profiles",
        r"Software\Microsoft\Windows NT\CurrentVersion\Windows Messaging Subsystem\Profiles",
    ]
    for path in paths:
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
                        "cuentas_detectadas": sorted(account_values, key=str.casefold),
                    })
                if profiles:
                    results.append({"registro": path, "perfiles": profiles})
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
        software_root = (
            winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, mounts["software"])
            if "software" in mounts else None
        )
        system_root = (
            winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, mounts["system"])
            if "system" in mounts else None
        )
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
                        product = str(winreg.QueryValueEx(key, "ProductName")[0])
                        version = ""
                        for value_name in ("DisplayVersion", "ReleaseId", "CurrentBuildNumber"):
                            try:
                                version = str(winreg.QueryValueEx(key, value_name)[0])
                                break
                            except OSError:
                                continue
                        output["version_windows"] = " ".join(filter(None, (product, version)))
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
                                path = next(
                                    (part[5:] for part in data if part.lower().startswith("path=")),
                                    "",
                                )
                                output["recursos_compartidos"].append({
                                    "nombre": name, "ruta": path,
                                    "descripcion": "Configuración del hive offline",
                                })
                    except OSError:
                        pass
        finally:
            if software_root is not None:
                software_root.Close()
            if system_root is not None:
                system_root.Close()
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
                        path=mount,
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
                if log:
                    log("AVISO: no se pudo descargar el hive offline {}: {}".format(
                        mount, exc,
                    ))
                continue
            if result.returncode and log:
                log("AVISO: no se pudo descargar el hive offline " + mount + ": " +
                    (result.stderr.strip() or result.stdout.strip()))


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
        return _powershell_json(script, timeout=60)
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
    $adapters += [pscustomobject]@{ nombre=$cfg.InterfaceAlias; dhcp=($iface.Dhcp -eq 'Enabled'); ips=$ips; mascaras=$masks; puertas_enlace=$gateway; dns=$dns }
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
try { $printers = @(Get-CimInstance Win32_Printer -ErrorAction Stop | ForEach-Object { [pscustomobject]@{nombre=$_.Name; predeterminada=[bool]$_.Default; compartida=[bool]$_.Shared; puerto=$_.PortName} }) }
catch { try { $printers = @(Get-WmiObject Win32_Printer -ErrorAction Stop | ForEach-Object { [pscustomobject]@{nombre=$_.Name; predeterminada=[bool]$_.Default; compartida=[bool]$_.Shared; puerto=$_.PortName} }) } catch {} }
$software = @()
foreach ($root in @('HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall\*','HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*')) {
  try { $software += @(Get-ItemProperty $root -ErrorAction SilentlyContinue | Where-Object { $_.DisplayName -and $_.Publisher -notmatch 'Microsoft' } | ForEach-Object { [pscustomobject]@{nombre=$_.DisplayName; editor=$_.Publisher; version=$_.DisplayVersion; ruta=$_.InstallLocation} }) } catch {}
}
$result = [pscustomobject]@{ adaptadores=$adapters; unidades_red=$mapped; carpetas_compartidas=$shares; impresoras=$printers; programas_no_microsoft=$software }
"""
    return _powershell_json(script)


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
    try:
        if is_offline:
            offline_system = offline_system or {}
            windows = {
                "adaptadores": offline_system.get("adaptadores", []),
                "unidades_red": _mapped_drives(registry_root) if registry_root is not None else [],
                "carpetas_compartidas": offline_system.get("recursos_compartidos", []),
                "impresoras": offline_system.get("impresoras", []),
                "programas_no_microsoft": offline_system.get("programas_no_microsoft", []),
            }
        else:
            windows = _windows_inventory()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        windows = {
            "adaptadores": [], "unidades_red": [], "carpetas_compartidas": [],
            "impresoras": [], "programas_no_microsoft": [],
            "error_consulta": str(exc),
        }
    if is_offline:
        office = (offline_system or {}).get("office", {
            "instalaciones": [],
            "cuentas": [],
            "activacion": [{
                "estado": "No consultada",
                "detalle": "La activación requiere consultar el Windows en ejecución.",
            }],
        })
    else:
        office = _office_inventory_online()

    limitations = [offline_error] if offline_error else []
    os_info = {
        "equipo": (offline_system or {}).get("equipo") if is_offline else platform.node(),
        "usuario_ejecucion": os.environ.get("USERNAME", os.environ.get("USER", "")),
        "usuario_origen": username,
        "sistema_operativo": platform.platform(),
        "version_windows": (offline_system or {}).get("version_windows", "") if is_offline else "",
        "fecha_informe": datetime.now().astimezone().isoformat(),
        "modo_origen": "Disco conectado (offline)" if is_offline else "Equipo en ejecución",
        "raiz_origen": str(source_root),
    }
    if not os_info["version_windows"] and not is_offline:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows NT\CurrentVersion") as key:
                product = winreg.QueryValueEx(key, "ProductName")[0]
                display_version = ""
                for name in ("DisplayVersion", "ReleaseId", "CurrentBuild"):
                    try:
                        display_version = str(winreg.QueryValueEx(key, name)[0])
                        break
                    except OSError:
                        continue
                os_info["version_windows"] = " ".join(filter(None, [product, display_version]))
        except OSError:
            os_info["version_windows"] = platform.platform()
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
    report = {
        "equipo": os_info,
        "red": {
            "adaptadores": windows.get("adaptadores", []),
            "unidades_mapeadas": windows.get("unidades_red", []),
        },
        "recursos_compartidos": windows.get("carpetas_compartidas", []),
        "impresoras": windows.get("impresoras", []),
        "programas_no_microsoft": windows.get("programas_no_microsoft", []),
        "office": office,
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
    report["limitaciones"].extend((offline_system or {}).get("limitaciones", []))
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
        ("CARPETAS COMPARTIDAS LOCALES", report["recursos_compartidos"]),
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
        if not items:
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
        sections_html.append(
            "<section><h2>{}</h2>{}</section>".format(
                html.escape(title),
                _render_report_value(items) if items else
                "<p class=\"empty\">No se detectaron elementos.</p>",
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
    return text_path, json_path