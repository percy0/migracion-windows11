"""Scripts parametrizados para restaurar el paquete en Windows 11."""

import hashlib
import json
import os
import re
import shutil
import stat
from pathlib import Path, PureWindowsPath


def _is_default_offline_users_share(name, path):
    return (
        str(name or "").casefold() == "users"
        and re.fullmatch(
            r"[a-z]:\\(?:users|usuarios)\\?",
            str(path or "").strip(),
            re.IGNORECASE,
        ) is not None
    )


CHROMIUM_PROFILE_FILES = (
    "Bookmarks", "History", "Favicons", "Web Data", "Preferences",
    "Secure Preferences", "Top Sites", "Shortcuts",
    "Network Action Predictor",
)
PROGRAMS_DIRECTORY_NAME = "02_Programas_No_Microsoft"
PROGRAM_INVENTORY_NAME = "inventario.json"
WINGET_INSTALLER_NAME = "instalar_winget_sugerido.ps1"
FIREFOX_PROFILE_FILES = frozenset({
    "places.sqlite", "favicons.sqlite", "formhistory.sqlite", "prefs.js",
})
FIREFOX_CACHE_DIRECTORIES = frozenset({
    "cache", "cache2", "offlinecache", "startupcache", "crashes", "thumbnails",
    "shadercache", "shader-cache",
})
CHROMIUM_CACHE_DIRECTORIES = frozenset({
    "cache", "code cache", "gpu cache", "shadercache", "grshadercache",
    "dawncache", "crashpad", "cachestorage",
})
TRANSFER_INFO_TERMS = re.compile(
    r"correo|e[\s_-]?mail|equipo|usuario|network|red|ficha|"
    r"(?:^|[^a-z0-9])pc(?:$|[^a-z0-9])",
    re.IGNORECASE,
)
TRANSFER_REPORT_FILENAMES = frozenset({
    "diagnostico_fallos.txt",
    "guia_pasos_manuales.txt",
    "resumen_traspaso.json",
    "resumen_traspaso.txt",
})
BROWSER_IMPORT_TERMS = {
    ".html": re.compile(r"bookmark|marcador|favorit", re.IGNORECASE),
    ".csv": re.compile(
        r"password|contrase|clave|logins?|credential|credencial",
        re.IGNORECASE,
    ),
}
BROWSER_HINTS = {
    "Chrome": re.compile(r"\b(?:google\s+)?chrome\b", re.IGNORECASE),
    "Edge": re.compile(r"\b(?:microsoft\s+)?edge\b", re.IGNORECASE),
    "Brave": re.compile(r"\bbrave\b", re.IGNORECASE),
    "Firefox": re.compile(r"\b(?:mozilla\s+)?firefox\b", re.IGNORECASE),
}
BROWSER_IMPORT_PAGES = {
    "Chrome": {
        "marcadores": "chrome://bookmarks/",
        "contraseñas": "chrome://password-manager/settings",
    },
    "Edge": {
        "marcadores": "edge://favorites/",
        "contraseñas": "edge://wallet/passwords",
    },
    "Brave": {
        "marcadores": "brave://bookmarks/",
        "contraseñas": "brave://password-manager/settings",
    },
    "Firefox": {
        "marcadores": "about:blank",
        "contraseñas": "about:logins",
    },
}
TRANSFER_PREVIEW_LIMIT = 65536
TRANSFER_SCAN_PATH_LIMIT = 240
TRANSFER_SCAN_EXCLUDED_DIRECTORIES = frozenset({
    "01_raiz_disco",
    "02_programas_no_microsoft",
    "06_scripts_windows11",
})


def _browser_import_kind(path):
    extension = Path(path).suffix.casefold()
    pattern = BROWSER_IMPORT_TERMS.get(extension)
    if pattern is None or not pattern.search(Path(path).name):
        return None
    return "marcadores" if extension == ".html" else "contraseñas"


def _is_missing_transfer_path_error(error):
    return (
        isinstance(error, (FileNotFoundError, NotADirectoryError))
        or getattr(error, "winerror", None) in {2, 3}
        or getattr(error, "errno", None) == 2
    )


def inspect_transfer_materials(package_root, progress_callback=None):
    root = Path(package_root)
    documents = []
    browser_imports = []
    warnings = []
    walk_errors = {"count": 0, "examples": []}
    skipped_packages = 0
    skipped_long = 0

    def on_walk_error(error):
        if _is_missing_transfer_path_error(error):
            return
        walk_errors["count"] += 1
        if len(walk_errors["examples"]) < 5:
            walk_errors["examples"].append(
                "No se pudo revisar {}: {}".format(
                    getattr(error, "filename", root), error,
                )
            )

    def is_reparse_point(path):
        try:
            details = os.lstat(path)
        except FileNotFoundError:
            return True
        except OSError as error:
            on_walk_error(error)
            return True
        return stat.S_ISLNK(details.st_mode) or bool(
            getattr(details, "st_file_attributes", 0) & 0x400
        )

    for directory_count, (current, directories, filenames) in enumerate(
        os.walk(root, onerror=on_walk_error), 1,
    ):
        if progress_callback and directory_count % 100 == 0:
            progress_callback(
                "Analizando documentos e importaciones del paquete: "
                "{} carpetas revisadas.".format(directory_count)
            )
        current_path = Path(current)
        kept_directories = []
        for name in directories:
            path = current_path / name
            if is_reparse_point(path):
                continue
            if name.casefold() in TRANSFER_SCAN_EXCLUDED_DIRECTORIES:
                continue
            if name.casefold().startswith("migracion_"):
                skipped_packages += 1
                continue
            if len(str(path)) > TRANSFER_SCAN_PATH_LIMIT:
                skipped_long += 1
                continue
            kept_directories.append(name)
        directories[:] = kept_directories
        for filename in filenames:
            if filename.casefold() == "outlook.exe":
                continue
            path = current_path / filename
            if len(str(path)) > TRANSFER_SCAN_PATH_LIMIT:
                skipped_long += 1
                continue
            if is_reparse_point(path) or not path.is_file():
                continue
            relative = path.relative_to(root)
            if path.name.casefold() in TRANSFER_REPORT_FILENAMES:
                continue
            kind = _browser_import_kind(path)
            if kind:
                normalized_path = re.sub(
                    r"[^a-z0-9]+", " ", str(relative).casefold(),
                )
                matches = [
                    browser
                    for browser, pattern in BROWSER_HINTS.items()
                    if pattern.search(normalized_path)
                ]
                browser = matches[0] if len(matches) == 1 else None
                browser_imports.append({
                    "navegador": browser,
                    "tipo": kind,
                    "ruta": str(path),
                    "pagina": BROWSER_IMPORT_PAGES[browser][kind] if browser else "",
                })

            if not TRANSFER_INFO_TERMS.search(str(relative)):
                continue
            if (
                path.stem.casefold() == "informe_pc"
                and path.suffix.casefold() in {".html", ".json"}
            ):
                continue
            if path.suffix.casefold() in {".html", ".htm"}:
                documents.append({
                    "ruta": str(path),
                    "categoria": "Correo o ficha de equipo/red",
                    "contenido": "Formato HTML detectado. Ábralo desde esta ruta para consultar su contenido.",
                    "aviso": "El contenido HTML no se muestra en el resumen.",
                })
                continue
            if path.suffix.casefold() not in {
                ".txt", ".md", ".csv", ".json", ".pdf", ".doc", ".docx",
            }:
                continue
            if path.suffix.casefold() in {".pdf", ".doc", ".docx"}:
                documents.append({
                    "ruta": str(path),
                    "categoria": "Correo o ficha de equipo/red",
                    "contenido": "Documento detectado; este formato no se previsualiza dentro de la aplicación.",
                    "aviso": "Abra el documento desde la ruta indicada.",
                })
                continue
            try:
                raw = path.read_bytes()
            except OSError as exc:
                documents.append({
                    "ruta": str(path),
                    "categoria": "Correo o ficha de equipo/red",
                    "contenido": "No se pudo leer el documento: {}".format(exc),
                    "aviso": "Revise permisos y disponibilidad del archivo.",
                })
                continue
            truncated = len(raw) > TRANSFER_PREVIEW_LIMIT
            raw = raw[:TRANSFER_PREVIEW_LIMIT]
            try:
                content = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                content = raw.decode("cp1252", errors="replace")
            if truncated:
                content += "\n\n[Vista previa truncada; abra el archivo original para ver el resto.]"
            documents.append({
                "ruta": str(path),
                "categoria": "Correo o ficha de equipo/red",
                "contenido": content or "(Documento vacío.)",
                "aviso": "",
            })
    if walk_errors["count"]:
        warnings.append(
            "No se pudieron revisar {} rutas del paquete. Ejemplos: {}".format(
                walk_errors["count"],
                "; ".join(walk_errors["examples"]),
            )
        )
    if skipped_packages:
        warnings.append(
            "Se omitieron {} carpeta(s) de paquetes de migración anidados "
            "(Migracion_*) del análisis.".format(skipped_packages)
        )
    if skipped_long:
        warnings.append(
            "Se omitieron {} ruta(s) de más de {} caracteres del análisis.".format(
                skipped_long,
                TRANSFER_SCAN_PATH_LIMIT,
            )
        )
    return {
        "documentos": documents,
        "importaciones_navegador": browser_imports,
        "avisos": warnings,
    }


def delete_generated_package(package):
    package = Path(package)
    if not package.name.casefold().startswith("migracion_"):
        return False
    try:
        details = os.lstat(package)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise OSError("No se pudo comprobar el paquete {}: {}".format(package, exc)) from exc
    if (
        not stat.S_ISDIR(details.st_mode)
        or getattr(details, "st_file_attributes", 0) & 0x400
    ):
        raise ValueError("Se rechazó borrar una ruta que no es una carpeta de paquete segura.")
    try:
        resolved_package = package.resolve(strict=True)
        details = os.lstat(resolved_package)
    except (OSError, RuntimeError) as exc:
        raise ValueError("No se pudo resolver la ruta del paquete de migración.") from exc
    if (
        not stat.S_ISDIR(details.st_mode)
        or getattr(details, "st_file_attributes", 0) & 0x400
    ):
        raise ValueError("Se rechazó borrar una ruta que no es una carpeta de paquete segura.")
    if resolved_package.parent == resolved_package:
        raise ValueError("Se rechazó borrar una raíz de unidad como paquete.")
    if not (
        (
            resolved_package
            / "06_Scripts_Windows11"
            / "Restaurar_Windows11.ps1"
        ).is_file()
        and (
            resolved_package
            / "06_Scripts_Windows11"
            / "restauracion_config.json"
        ).is_file()
    ):
        raise ValueError("La carpeta ya no contiene un paquete completo de migración.")
    try:
        for current, directories, filenames in os.walk(
            resolved_package, topdown=True, followlinks=False,
        ):
            for name in directories + filenames:
                child = Path(current) / name
                details = os.lstat(child)
                if (
                    stat.S_ISLNK(details.st_mode)
                    or getattr(details, "st_file_attributes", 0) & 0x400
                ):
                    raise ValueError(
                        "Se rechazó borrar un paquete con puntos de reanálisis: "
                        + str(child)
                    )
    except OSError as exc:
        raise OSError("No se pudo comprobar el contenido del paquete: {}".format(exc)) from exc

    def remove_readonly(function, path, error_info):
        error = error_info[1]
        if not isinstance(error, PermissionError):
            raise error
        os.chmod(path, stat.S_IWRITE)
        function(path)

    shutil.rmtree(resolved_package, onerror=remove_readonly)
    return True


def _is_supported_browser_package_file(browser, relative_path):
    parts = tuple(part.casefold() for part in relative_path.parts)
    if browser in {"Chrome", "Edge", "Brave"}:
        if len(parts) == 1 and parts[0] == "local state":
            return True
        return (
            len(parts) == 2
            and (
                parts[0] == "default"
                or re.fullmatch(r"profile \d+", parts[0]) is not None
            )
            and parts[-1] in {name.casefold() for name in CHROMIUM_PROFILE_FILES}
            and not any(part in CHROMIUM_CACHE_DIRECTORIES for part in parts[:-1])
        )
    if browser != "Firefox":
        return False
    if len(parts) == 1:
        return parts[0] == "profiles.ini"
    return (
        len(parts) >= 2
        and parts[-1] in FIREFOX_PROFILE_FILES
        and not any(part in FIREFOX_CACHE_DIRECTORIES for part in parts[:-1])
    )


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _collect_pst_package_items(destination, outlook_data_dir):
    entries = []
    used_hashes = set()
    used_names = set()
    excluded_names = {
        "cache", "cache2", "caches", "offlinecache", "startupcache",
        "code cache", "gpucache", "shadercache", "shader-cache",
        "dawncache", "cachestorage", "crashes", "thumbnails",
        "crashpad", "temp", "tmp", "windows", "windows.old",
        "system volume information", "$recycle.bin", "migracion_windows",
    }
    for item in sorted(destination.rglob("*"), key=lambda path: str(path).casefold()):
        if (
            not item.is_file()
            or item.is_symlink()
            or item.suffix.casefold() != ".pst"
        ):
            continue
        relative = item.relative_to(destination)
        if any(part.casefold().startswith("migracion_") for part in relative.parts):
            continue
        if any(part.casefold() in excluded_names for part in relative.parts):
            continue
        digest = _file_sha256(item)
        if digest in used_hashes:
            continue
        used_hashes.add(digest)
        target_name = item.name
        if target_name.casefold() in used_names:
            target_name = "{}_{}{}".format(
                item.stem, digest[:8], item.suffix,
            )
            if target_name.casefold() in used_names:
                target_name = "{}_{}{}".format(
                    item.stem, digest, item.suffix,
                )
        used_names.add(target_name.casefold())
        entries.append({
            "origen": str(relative),
            "destino_relativo": target_name,
            "sha256": digest,
        })
    return entries


RESTORE_PS = r'''param(
  [string]$TargetProfile = $env:USERPROFILE,
  [string]$TransactionId = '',
  [string]$PackageRoot = '',
  [ValidateSet('Ask','OverwriteAll','SkipAll','CopyAll')]
  [string]$ConflictMode = 'Ask',
  [switch]$NonInteractive,
  [switch]$NoPause
)
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Continue'
$script:WarningCount = 0
$script:CopiedFileCount = 0
$script:WarningMessages = [System.Collections.Generic.List[string]]::new()
$script:FailureMessages = [System.Collections.Generic.List[object]]::new()
$script:Cancelled = $false
$script:ConflictMode = $ConflictMode
$script:AppliedItems = [System.Collections.Generic.List[string]]::new()
$script:PendingItems = [System.Collections.Generic.List[string]]::new()
$script:CopyCounts = @{}
$script:CurrentCopyCategory = 'Archivos del paquete'
$script:PfxFoundCount = 0
function Add-RestoreWarning([string]$Message) {
  $script:WarningCount++
  $script:WarningMessages.Add($Message)
  Write-Warning $Message
}
function Add-RestoreFailure([string]$Message, [string]$Path) {
  $script:WarningCount++
  $script:FailureMessages.Add([pscustomobject]@{
    ruta = $Path
    causa = $Message
  })
  Write-Warning $Message
}
function Add-RestoreApplied([string]$Message) {
  if ($Message) { $script:AppliedItems.Add($Message) }
}
function Add-RestorePending([string]$Message) {
  if (-not $Message) { return }
  $script:PendingItems.Add($Message)
  Add-RestoreWarning $Message
}
function Get-OpenBrowserProcesses {
  @(
    Get-Process -Name chrome, msedge, brave, firefox, thunderbird -ErrorAction SilentlyContinue
  )
}
function Close-OutlookBeforeRestore {
  $processes = @(Get-Process -Name outlook -ErrorAction SilentlyContinue)
  if ($processes.Count -eq 0) { return }
  foreach ($process in $processes) {
    try { [void]$process.CloseMainWindow() } catch {}
  }
  Start-Sleep -Milliseconds 500
  $processes = @(Get-Process -Name outlook -ErrorAction SilentlyContinue)
  if ($processes.Count -gt 0) {
    foreach ($process in $processes) {
      try { Stop-Process -Id $process.Id -Force -ErrorAction Stop } catch {
        Add-RestoreWarning "No se pudo cerrar Outlook (PID $($process.Id)): $_"
      }
    }
  }
}
$activeProfile = [IO.Path]::GetFullPath($env:USERPROFILE).TrimEnd('\')
try {
  $TargetProfile = [IO.Path]::GetFullPath($TargetProfile).TrimEnd('\')
} catch {
  Write-Error "La ruta del usuario de destino no es válida: $_"
  exit 2
}
if (-not (Test-Path -LiteralPath $TargetProfile -PathType Container)) {
  Write-Error "No existe la carpeta del usuario de destino: $TargetProfile"
  exit 2
}
$parsedTransactionId = [guid]::Empty
if (-not [guid]::TryParse($TransactionId, [ref]$parsedTransactionId)) {
  $parsedTransactionId = [guid]::NewGuid()
}
$TransactionId = $parsedTransactionId.ToString('N')
$transactionRoot = Join-Path $TargetProfile 'AppData\Local\MigracionWindows11\Transacciones'
$script:TransactionDirectory = Join-Path $transactionRoot $TransactionId
$script:JournalPath = Join-Path $script:TransactionDirectory 'journal.jsonl'
$script:CancelPath = Join-Path $script:TransactionDirectory 'cancel.requested'
$script:TransactionRegistered = $false
$transactionPointer = Join-Path $transactionRoot 'ultima.json'
$transactionHistoryPath = Join-Path $transactionRoot 'historial.json'
try {
  New-Item -ItemType Directory -Force -Path $script:TransactionDirectory -ErrorAction Stop | Out-Null
} catch {
  Write-Error "No se pudo preparar el registro para deshacer la restauración: $_"
  exit 2
}
function Register-RestoreTransaction {
  if ($script:TransactionRegistered) { return }
  $transactionHistory = @()
  if (Test-Path -LiteralPath $transactionHistoryPath -PathType Leaf) {
    $transactionHistory = @(
      Get-Content -LiteralPath $transactionHistoryPath -Raw -Encoding UTF8 -ErrorAction Stop |
        ConvertFrom-Json -ErrorAction Stop
    )
  }
  $transactionHistory = @($transactionHistory | Where-Object { $_ -ne $TransactionId })
  $transactionHistory += $TransactionId
  ConvertTo-Json -InputObject ([string[]]$transactionHistory) -Compress |
    Set-Content -LiteralPath $transactionHistoryPath -Encoding UTF8 -ErrorAction Stop
  @{ id = $TransactionId; estado = 'en_curso' } |
    ConvertTo-Json -Compress |
    Set-Content -LiteralPath $transactionPointer -Encoding UTF8 -ErrorAction Stop
  $script:TransactionRegistered = $true
}
function Write-TransactionEntry($Entry) {
  Register-RestoreTransaction
  $line = $Entry | ConvertTo-Json -Compress
  [IO.File]::AppendAllText(
    $script:JournalPath,
    $line + [Environment]::NewLine,
    [Text.UTF8Encoding]::new($false)
  )
}
function Ensure-RestoreDirectory([string]$Path) {
  $Path = [IO.Path]::GetFullPath($Path)
  $current = $Path
  while ($current -and (Test-Path -LiteralPath $current)) {
    $currentItem = Get-Item -LiteralPath $current -Force -ErrorAction Stop
    if (($currentItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
      throw "Se rechazó una carpeta de destino que es un punto de reanálisis: $current"
    }
    $parent = Split-Path -Parent $current
    if (-not $parent -or $parent -ieq $current) { break }
    $current = $parent
  }
  if (-not (Test-Path -LiteralPath $Path -PathType Container)) {
    $parent = Split-Path -Parent $Path
    if ($parent -and -not (Test-Path -LiteralPath $parent -PathType Container)) {
      Ensure-RestoreDirectory $parent
    }
    Write-TransactionEntry @{ tipo = 'directorio'; ruta = $Path }
    New-Item -ItemType Directory -Path $Path -ErrorAction Stop | Out-Null
  }
}
function Test-RestoreCancellation {
  if (-not $script:Cancelled -and (Test-Path -LiteralPath $script:CancelPath)) {
    $script:Cancelled = $true
    Write-Host 'Cancelación solicitada. Se termina el archivo en curso y no se inicia el siguiente.'
  }
  return $script:Cancelled
}
function Get-RestoreCopyName([string]$Path) {
  $directory = Split-Path -Parent $Path
  $name = [IO.Path]::GetFileNameWithoutExtension($Path)
  $extension = [IO.Path]::GetExtension($Path)
  $candidate = Join-Path $directory ($name + ' copia' + $extension)
  $index = 2
  while (Test-Path -LiteralPath $candidate) {
    $candidate = Join-Path $directory ($name + ' copia (' + $index + ')' + $extension)
    $index++
  }
  return $candidate
}
function Get-RestoreFileHash([string]$Path) {
  $algorithm = [Security.Cryptography.SHA256]::Create()
  try {
    $stream = [IO.File]::OpenRead($Path)
    try {
      return [BitConverter]::ToString(
        $algorithm.ComputeHash($stream)
      ).Replace('-', '').ToLowerInvariant()
    } finally {
      $stream.Dispose()
    }
  } finally {
    $algorithm.Dispose()
  }
}
function Resolve-DuplicateAction([string]$Source, [string]$Target) {
  switch ($script:ConflictMode) {
    'SkipAll'      { return 'O' }
    'OverwriteAll' { return 'R' }
    'CopyAll'      { return 'C' }
    default {
      Write-Host ''
      Write-Host "Ya existe un archivo con el mismo nombre:"
      Write-Host "  Origen:  $Source"
      Write-Host "  Destino: $Target"
      do {
        $choice = (Read-Host 'Omitir [O], reemplazar [R], copiar [C] | Para todos: OmitirTodo [OT], ReemplazarTodo [RT], CopiarTodo [CT]').Trim().ToUpperInvariant()
      } while ($choice -notin @('O', 'R', 'C', 'OT', 'RT', 'CT'))
      switch ($choice) {
        'OT' { $script:ConflictMode = 'SkipAll'; return 'O' }
        'RT' { $script:ConflictMode = 'OverwriteAll'; return 'R' }
        'CT' { $script:ConflictMode = 'CopyAll'; return 'C' }
        default { return $choice }
      }
    }
  }
}
function Move-RestoreFile(
  [string]$Source,
  [string]$Target,
  [switch]$ReplaceExisting,
  [switch]$OutlookPst,
  [switch]$BrowserProfile
) {
  if (Test-RestoreCancellation) { return }
  if (
    -not $OutlookPst -and
    [IO.Path]::GetExtension($Source) -ieq '.pst'
  ) {
    Write-Host "PST omitido del movimiento general; se restaurará con su ruta de Outlook: $Source"
    return
  }
  $sourcePath = [IO.Path]::GetFullPath($Source)
  $Target = [IO.Path]::GetFullPath($Target)
  if ($sourcePath -ieq $Target) {
    Write-Host "Omitido (origen y destino son la misma ruta): $Target"
    return
  }
  if (Test-Path -LiteralPath $Target -PathType Container) {
    throw "El destino ya es una carpeta: $Target"
  }
  try {
    $sourceInfo = Get-Item -LiteralPath $Source -ErrorAction Stop
    $sourceHash = Get-RestoreFileHash $Source
  } catch {
    if ($_.CategoryInfo.Category -eq 'ObjectNotFound') {
      Write-Host "Omitido (el archivo ya no existe en el paquete): $Source"
      Add-RestoreWarning "Se omitió un archivo que ya no existe en el paquete: $Source"
      return
    }
    throw
  }
  $targetExisted = Test-Path -LiteralPath $Target -PathType Leaf
  if ($targetExisted) {
    $existingTarget = Get-Item -LiteralPath $Target -Force -ErrorAction Stop
    if (($existingTarget.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
      throw "Se rechazó un archivo de destino que es un punto de reanálisis: $Target"
    }
    $targetHash = Get-RestoreFileHash $Target
    if ($sourceHash -eq $targetHash) {
      Write-Host "Omitido (el archivo ya es idéntico): $Target"
      return
    }
    $choice = if ($ReplaceExisting) {
      'R'
    } else {
      Resolve-DuplicateAction -Source $Source -Target $Target
    }
    if ($choice -eq 'O') {
      Write-Host "Omitido (ya existe): $Target"
      return
    }
    if ($choice -eq 'C') {
      $Target = Get-RestoreCopyName $Target
      $targetExisted = $false
    }
  }
  Write-Host "Moviendo archivo: $Source -> $Target"
  $parent = Split-Path -Parent $Target
  Ensure-RestoreDirectory $parent
  $backupPath = $null
  if ($targetExisted) {
    $backupDirectory = Join-Path $script:TransactionDirectory 'originales'
    New-Item -ItemType Directory -Force -Path $backupDirectory | Out-Null
    $backupPath = Join-Path $backupDirectory ([guid]::NewGuid().ToString('N') + '.bak')
    $targetInfo = Get-Item -LiteralPath $Target -ErrorAction Stop
    Copy-Item -LiteralPath $Target -Destination $backupPath -Force -ErrorAction Stop
    $backupInfo = Get-Item -LiteralPath $backupPath -ErrorAction Stop
    $backupInfo.LastWriteTimeUtc = $targetInfo.LastWriteTimeUtc
    $backupInfo.Attributes = $targetInfo.Attributes
  }
  Write-TransactionEntry @{
    tipo = 'archivo'
    destino = $Target
    original = [bool]$targetExisted
    copia_original = $backupPath
    hash = $sourceHash
  }
  $originalAttributes = $null
  try {
    if ($targetExisted) {
      $targetInfo = Get-Item -LiteralPath $Target -ErrorAction Stop
      $originalAttributes = $targetInfo.Attributes
      if ($originalAttributes -band [IO.FileAttributes]::ReadOnly) {
        $targetInfo.Attributes = $originalAttributes -band (-bnot [IO.FileAttributes]::ReadOnly)
      }
      Remove-Item -LiteralPath $Target -Force -ErrorAction Stop
    }
    Move-Item -LiteralPath $Source -Destination $Target -Force -ErrorAction Stop
    $restoredInfo = $null
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
      try {
        $restoredInfo = Get-Item -LiteralPath $Target -ErrorAction Stop
        break
      } catch {
        if ($_.CategoryInfo.Category -ne 'ObjectNotFound') { throw }
      }
      if ($attempt -lt 19) { Start-Sleep -Milliseconds 250 }
    }
    if ($null -eq $restoredInfo) {
      throw "No se encontró el archivo restaurado tras moverlo: $Target"
    }
    $restoredHash = Get-RestoreFileHash $Target
    if ($sourceHash -ne $restoredHash) {
      throw "El archivo restaurado no coincide con el archivo de origen: $Target"
    }
    $restoredInfo.LastWriteTimeUtc = $sourceInfo.LastWriteTimeUtc
    if (
      $BrowserProfile -or
      $OutlookPst -or
      [IO.Path]::GetExtension($Target) -ieq '.ost'
    ) {
      $restoredInfo.Attributes = [IO.FileAttributes]::Archive
    } else {
      $restoredInfo.Attributes = $sourceInfo.Attributes
    }
    $script:CopiedFileCount++
    if (-not $script:CopyCounts.ContainsKey($script:CurrentCopyCategory)) {
      $script:CopyCounts[$script:CurrentCopyCategory] = 0
    }
    $script:CopyCounts[$script:CurrentCopyCategory]++
    Write-Host "Restaurado correctamente [$script:CurrentCopyCategory]: $Target (total: $script:CopiedFileCount)"
  } catch {
    if ($originalAttributes -and (Test-Path -LiteralPath $Target -PathType Leaf)) {
      (Get-Item -LiteralPath $Target).Attributes = $originalAttributes
    }
    throw
  }
}
function Register-RestoredChromiumProfiles(
  [string]$UserDataRoot,
  [string[]]$ProfileDirectories,
  [switch]$LocalStateWasRestored
) {
  if (-not $ProfileDirectories -or $ProfileDirectories.Count -eq 0) { return }
  $localStatePath = Join-Path $UserDataRoot 'Local State'
  $state = $null
  if (Test-Path -LiteralPath $localStatePath -PathType Leaf) {
    try {
      $state = [IO.File]::ReadAllText($localStatePath) |
        ConvertFrom-Json -ErrorAction Stop
    } catch {
      Add-RestoreWarning (
        "Local State no es JSON válido; se recreará con los perfiles restaurados: " +
        "$localStatePath"
      )
    }
  }
  if ($null -eq $state -or $state -isnot [pscustomobject]) {
    $state = [pscustomobject]@{}
  }
  if (
    $null -eq $state.PSObject.Properties['profile'] -or
    $null -eq $state.profile
  ) {
    $state | Add-Member -Force -MemberType NoteProperty -Name profile -Value ([pscustomobject]@{})
  }
  if ($state.profile -isnot [pscustomobject]) {
    $state.profile = [pscustomobject]@{}
  }
  $profileState = $state.profile
  if (
    $null -eq $profileState.PSObject.Properties['info_cache'] -or
    $null -eq $profileState.info_cache
  ) {
    $profileState | Add-Member -Force -MemberType NoteProperty -Name info_cache -Value ([pscustomobject]@{})
  }
  if ($profileState.info_cache -isnot [pscustomobject]) {
    $profileState.info_cache = [pscustomobject]@{}
  }
  $currentProfileInfo = $profileState.info_cache
  if ($null -eq $currentProfileInfo -or $currentProfileInfo -isnot [pscustomobject]) {
    throw "La metadata de perfiles de Chrome no tiene un formato reconocido: $localStatePath"
  }
  $profileInfo = [System.Collections.Generic.Dictionary[string, object]]::new(
    [System.StringComparer]::OrdinalIgnoreCase
  )
  foreach ($profileProperty in $currentProfileInfo.PSObject.Properties) {
    $profileInfo[$profileProperty.Name] = $profileProperty.Value
  }
  $profileState.info_cache = $profileInfo
  $addedProfile = $false
  foreach ($profileDirectory in $ProfileDirectories) {
    if (
      [string]::IsNullOrWhiteSpace($profileDirectory) -or
      $profileDirectory -match '[\\/:*?"<>|]' -or
      $profileDirectory -in @('.', '..')
    ) {
      continue
    }
    if (-not $profileInfo.ContainsKey($profileDirectory)) {
      $profileInfo[$profileDirectory] = [pscustomobject]@{
        name = $profileDirectory
        is_using_default_name = $true
        is_using_default_avatar = $true
        avatar_icon = 'chrome://theme/IDR_PROFILE_AVATAR_0'
      }
      $addedProfile = $true
    } else {
      $existingProfile = $profileInfo[$profileDirectory]
      $profileFolder = Join-Path $UserDataRoot $profileDirectory
      if (
        (Test-Path -LiteralPath $profileFolder -PathType Container) -and
        $null -ne $existingProfile
      ) {
        if (
          $null -eq $existingProfile.PSObject.Properties['name'] -or
          $null -eq $existingProfile.name
        ) {
          if ($null -eq $existingProfile.PSObject.Properties['name']) {
            $existingProfile | Add-Member -MemberType NoteProperty -Name name -Value $profileDirectory
          } else {
            $existingProfile.name = $profileDirectory
          }
          $addedProfile = $true
        }
      }
    }
  }
  $actualProfiles = @(
    Get-ChildItem -LiteralPath $UserDataRoot -Directory -Force -ErrorAction SilentlyContinue |
      Where-Object {
        $_.Name -ieq 'Default' -or
        $_.Name -match '^Profile \d+$'
      } |
      Select-Object -ExpandProperty Name
  )
  foreach ($profileDirectory in $actualProfiles) {
    if (-not $profileInfo.ContainsKey($profileDirectory)) {
      $profileInfo[$profileDirectory] = [pscustomobject]@{
        name = $profileDirectory
        is_using_default_name = $true
        is_using_default_avatar = $true
        avatar_icon = 'chrome://theme/IDR_PROFILE_AVATAR_0'
      }
      $addedProfile = $true
    }
  }
  if (-not $addedProfile) { return }
  $temporaryPath = Join-Path $UserDataRoot ('.Local State.' + [guid]::NewGuid().ToString('N') + '.tmp')
  try {
    $json = ConvertTo-Json -InputObject $state -Depth 100
    [IO.File]::WriteAllText(
      $temporaryPath,
      $json,
      [Text.UTF8Encoding]::new($false)
    )
    if ($LocalStateWasRestored) {
      $localStateInfo = Get-Item -LiteralPath $localStatePath -Force -ErrorAction Stop
      $localStateAttributes = $localStateInfo.Attributes
      if ($localStateAttributes -band [IO.FileAttributes]::ReadOnly) {
        $localStateInfo.Attributes = (
          $localStateAttributes -band (-bnot [IO.FileAttributes]::ReadOnly)
        )
      }
      Remove-Item -LiteralPath $localStatePath -Force -ErrorAction Stop
      [IO.File]::Move($temporaryPath, $localStatePath)
    } else {
      Move-RestoreFile $temporaryPath $localStatePath -ReplaceExisting
    }
    Add-RestoreApplied "Perfiles Chromium registrados en la lista de perfiles: $localStatePath"
  } finally {
    if (Test-Path -LiteralPath $temporaryPath -PathType Leaf) {
      try {
        Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction Stop
      } catch {
        Add-RestoreWarning "No se pudo quitar el archivo temporal de Local State $temporaryPath : $_"
      }
    }
  }
}
function Move-RestoreDirectory(
  [string]$Source,
  [string]$Target,
  [string[]]$ExcludedPaths = @(),
  [switch]$ReplaceExisting
) {
  if (Test-RestoreCancellation) { return }
  Ensure-RestoreDirectory $Target
  try {
    $entries = @(Get-ChildItem -LiteralPath $Source -Force -ErrorAction Stop)
  } catch {
    Add-RestoreFailure "No se pudo leer la carpeta $Source : $_" $Source
    return
  }
  foreach ($entry in $entries) {
    if (Test-RestoreCancellation) { break }
    if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) { continue }
    $destination = Join-Path $Target $entry.Name
    if ($entry.PSIsContainer) {
      if ($entry.Name -like 'Migracion_*') {
        Write-Host "Se omite un paquete de migracion anidado: $($entry.FullName)"
        continue
      }
      $excluded = $false
      foreach ($excludedPath in $ExcludedPaths) {
        if ($entry.FullName -ieq $excludedPath -or
            $entry.FullName.StartsWith($excludedPath.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase)) {
          $excluded = $true
          break
        }
      }
      if (-not $excluded) {
        Move-RestoreDirectory $entry.FullName $destination $ExcludedPaths -ReplaceExisting:$ReplaceExisting
      }
    } else {
      try {
        Move-RestoreFile $entry.FullName $destination -ReplaceExisting:$ReplaceExisting
      } catch {
        Add-RestoreFailure "No se pudo restaurar el archivo $($entry.FullName) en $destination : $_" $destination
      }
    }
  }
  try {
    $remaining = @(Get-ChildItem -LiteralPath $Source -Force -ErrorAction Stop)
    if ($remaining.Count -eq 0) {
      Remove-Item -LiteralPath $Source -Force -ErrorAction Stop
    }
  } catch {
    if ($_.CategoryInfo.Category -ne 'ObjectNotFound') {
      Add-RestoreWarning "No se pudo retirar una carpeta vacía del paquete $Source : $_"
    }
  }
}
$targetIsCurrent = $TargetProfile -ieq $activeProfile
$env:USERPROFILE = $TargetProfile
$env:APPDATA = Join-Path $TargetProfile 'AppData\Roaming'
$env:LOCALAPPDATA = Join-Path $TargetProfile 'AppData\Local'
$script:KnownFolderAliases = @{
  Desktop = @('Desktop', 'Escritorio')
  Documents = @('Documents', 'Documentos')
  Downloads = @('Downloads', 'Descargas')
  Pictures = @('Pictures', 'Imágenes', 'Imagenes', 'Images')
  Music = @('Music', 'Música', 'Musica')
  Videos = @('Videos', 'Vídeos')
  Favorites = @('Favorites', 'Favoritos')
}
function Get-ProfileKnownFolder([string]$Name) {
  if (-not $script:KnownFolderAliases.ContainsKey($Name)) {
    throw "Carpeta conocida no admitida: $Name"
  }
  foreach ($alias in $script:KnownFolderAliases[$Name]) {
    $candidate = Join-Path $TargetProfile $alias
    if (Test-Path -LiteralPath $candidate -PathType Container) {
      return [IO.Path]::GetFullPath($candidate).TrimEnd('\')
    }
  }
  return [IO.Path]::GetFullPath(
    (Join-Path $TargetProfile $script:KnownFolderAliases[$Name][0])
  ).TrimEnd('\')
}
function Resolve-ProfileDestination([string]$Path) {
  $fullPath = [IO.Path]::GetFullPath($Path)
  foreach ($folderName in $script:KnownFolderAliases.Keys) {
    foreach ($alias in $script:KnownFolderAliases[$folderName]) {
      $prefix = Join-Path $TargetProfile $alias
      if ($fullPath -ieq $prefix -or $fullPath.StartsWith(
        $prefix.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase
      )) {
        $knownFolder = Get-ProfileKnownFolder $folderName
        $suffix = $fullPath.Substring($prefix.TrimEnd('\').Length).TrimStart('\')
        if ($suffix) { return Join-Path $knownFolder $suffix }
        return $knownFolder
      }
    }
  }
  return $fullPath
}
$root = if ($PackageRoot) {
  [IO.Path]::GetFullPath($PackageRoot)
} else {
  Split-Path -Parent $PSScriptRoot
}
try {
  $configPath = Join-Path $root '06_Scripts_Windows11\restauracion_config.json'
  $config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
} catch {
  Add-RestoreFailure "No se pudo leer restauracion_config.json: $_" $configPath
  Write-Host "Restauración finalizada. Avisos/incidencias: $script:WarningCount."
  if (-not $NoPause) { Read-Host 'Pulse Intro para cerrar' }
  exit 1
}
Close-OutlookBeforeRestore
function Get-RestorePackageFiles([string]$Path) {
  $pending = [System.Collections.Generic.Stack[string]]::new()
  $excludedTopLevelDirectories = @(
    '00_Informe_Equipo', '01_Raiz_Disco',
    '02_Programas_No_Microsoft', '06_Scripts_Windows11'
  )
  $script:PackageScanDirectoryCount = 0
  if ($Path.Length -gt 240) {
    $script:PackageScanSkippedLong++
    return
  }
  $pending.Push($Path)
  while ($pending.Count -gt 0) {
    $current = $pending.Pop()
    $script:PackageScanDirectoryCount++
    if (($script:PackageScanDirectoryCount % 100) -eq 1) {
      Write-Host "Analizando el paquete: $script:PackageScanDirectoryCount carpeta(s) revisadas; actual: $current"
    }
    try {
      $entries = @(Get-ChildItem -LiteralPath $current -Force -ErrorAction Stop)
    } catch {
      $errorCode = $_.Exception.HResult -band 0xFFFF
      if ($errorCode -in @(2, 3)) {
        continue
      }
      $script:PackageScanErrorCount++
      if ($script:PackageScanErrorExamples.Count -lt 5) {
        $script:PackageScanErrorExamples.Add(
          "No se pudo revisar ${current}: $($_.Exception.Message)"
        )
      }
      continue
    }
    foreach ($entry in $entries) {
      if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        continue
      }
      if ($entry.PSIsContainer) {
        if (
          $current -ieq $Path -and
          $excludedTopLevelDirectories -contains $entry.Name
        ) {
          continue
        }
        if ($entry.Name -like 'Migracion_*') {
          $script:PackageScanSkippedPackages++
          continue
        }
        if ($entry.FullName.Length -gt 240) {
          $script:PackageScanSkippedLong++
          continue
        }
        $pending.Push($entry.FullName)
      } elseif ($entry.FullName.Length -gt 240) {
        $script:PackageScanSkippedLong++
      } else {
        Write-Output $entry
      }
    }
  }
}
$script:PackageScanErrorCount = 0
$script:PackageScanErrorExamples = [System.Collections.Generic.List[string]]::new()
$script:PackageScanSkippedPackages = 0
$script:PackageScanSkippedLong = 0
$transferFiles = @(Get-RestorePackageFiles $root)
if ($script:PackageScanErrorCount -gt 0) {
  $examples = $script:PackageScanErrorExamples -join '; '
  Add-RestoreWarning (
    "No se pudieron revisar $script:PackageScanErrorCount ruta(s) del paquete. Ejemplos: $examples"
  )
}
if ($script:PackageScanSkippedPackages -gt 0) {
  Add-RestoreWarning (
    "Se omitieron $script:PackageScanSkippedPackages paquete(s) de migracion anidado(s) durante el analisis."
  )
}
if ($script:PackageScanSkippedLong -gt 0) {
  Add-RestoreWarning (
    "Se omitieron $script:PackageScanSkippedLong ruta(s) de mas de 240 caracteres durante el analisis."
  )
}
function Get-TargetPstFiles([string]$OutlookPath, [string]$PackageRoot) {
  $pending = [System.Collections.Generic.Stack[string]]::new()
  $results = [System.Collections.Generic.List[object]]::new()
  $packagePath = [IO.Path]::GetFullPath($PackageRoot).TrimEnd('\')
  $excludedDirectories = @(
    'Windows', 'Windows.old', '$Recycle.Bin',
    'System Volume Information', 'Recovery', 'PerfLogs', 'Config.Msi',
    'Cache', 'Cache2', 'Caches', 'OfflineCache', 'StartupCache', 'Code Cache',
    'GPUCache', 'ShaderCache', 'Shader-Cache', 'DawnCache', 'CacheStorage',
    'Crashes', 'Thumbnails', 'Crashpad', 'Temp', 'Tmp',
    'Temporary Internet Files', 'Transactions', 'Transaction', 'Transacciones',
    'Transacción', 'MigracionWindows11'
  )
  $pending.Push($OutlookPath)
  while ($pending.Count -gt 0) {
    $current = $pending.Pop()
    try {
      $entries = @(Get-ChildItem -LiteralPath $current -Force -ErrorAction Stop)
    } catch {
      $errorCode = $_.Exception.HResult -band 0xFFFF
      if ($errorCode -notin @(2, 3)) {
        Add-RestoreWarning "No se pudo buscar PST en $current : $_"
      }
      continue
    }
    foreach ($entry in $entries) {
      if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) {
        continue
      }
      if ($entry.FullName -ieq $packagePath -or $entry.FullName.StartsWith(
        $packagePath + '\', [StringComparison]::OrdinalIgnoreCase
      )) {
        continue
      }
      if ($entry.PSIsContainer) {
        if ($entry.Name -like 'Migracion_*' -or
            $excludedDirectories -contains $entry.Name) {
          continue
        }
        if ($entry.FullName.Length -gt 240) {
          Add-RestoreWarning "Se omitió una ruta de PST de más de 240 caracteres: $($entry.FullName)"
          continue
        }
        $pending.Push($entry.FullName)
      } elseif ($entry.Extension -ieq '.pst') {
        if ($entry.FullName.Length -gt 240) {
          Add-RestoreWarning "Se omitió un PST de más de 240 caracteres: $($entry.FullName)"
          continue
        }
        $results.Add($entry)
      }
    }
  }
  return $results.ToArray()
}
function Get-PackagePstFiles([string]$PackageRoot, $PackageFiles) {
  $excludedDirectories = @(
    'Windows', 'Windows.old', '$Recycle.Bin',
    'System Volume Information', 'Recovery', 'PerfLogs', 'Config.Msi',
    'Cache', 'Cache2', 'Caches', 'OfflineCache', 'StartupCache', 'Code Cache',
    'GPUCache', 'ShaderCache', 'Shader-Cache', 'DawnCache', 'CacheStorage',
    'Crashes', 'Thumbnails', 'Crashpad', 'Temp', 'Tmp',
    'Temporary Internet Files', 'Transactions', 'Transaction', 'Transacciones',
    'Transacción', 'MigracionWindows11'
  )
  $results = [System.Collections.Generic.List[object]]::new()
  foreach ($file in $PackageFiles) {
    if ($file.Extension -ine '.pst') { continue }
    $relative = $file.FullName.Substring(
      $PackageRoot.TrimEnd('\').Length
    ).TrimStart('\')
    $parts = @($relative -split '[\\/]')
    $excluded = $false
    for ($index = 0; $index -lt $parts.Count; $index++) {
      if ($parts[$index] -like 'Migracion_*' -or
          $excludedDirectories -contains $parts[$index]) {
        $excluded = $true
        break
      }
    }
    if (-not $excluded) { $results.Add($file) }
  }
  return $results.ToArray()
}
function Get-PstHash([string]$Path) {
  if (-not $script:PstHashCache.ContainsKey($Path)) {
    $script:PstHashCache[$Path] = Get-RestoreFileHash $Path
  }
  return $script:PstHashCache[$Path]
}
function Get-IdenticalPstTarget($SourceInfo, [string]$SourceHash, $TargetFiles) {
  $sourcePath = [IO.Path]::GetFullPath($SourceInfo.FullName)
  foreach ($targetFile in $TargetFiles) {
    $targetPath = [IO.Path]::GetFullPath($targetFile.FullName)
    if ($sourcePath -ieq $targetPath) { return $targetPath }
    if ($SourceInfo.Length -ne $targetFile.Length) { continue }
    if ((Get-PstHash $targetPath) -eq $SourceHash) { return $targetPath }
  }
  return $null
}
function Get-UniquePstTarget([string]$Directory, $SourceInfo, [string]$Hash) {
  $candidate = Join-Path $Directory $SourceInfo.Name
  if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
    return $candidate
  }
  $candidate = Join-Path $Directory (
    $SourceInfo.BaseName + '_' + $Hash.Substring(0, 8) + $SourceInfo.Extension
  )
  $index = 2
  while (Test-Path -LiteralPath $candidate) {
    $candidate = Join-Path $Directory (
      $SourceInfo.BaseName + '_' + $Hash.Substring(0, 8) + '_' + $index +
      $SourceInfo.Extension
    )
    $index++
  }
  return $candidate
}
function Get-PstTargetPath($SourceInfo, [string]$DefaultDirectory) {
  $packagePrefix = [IO.Path]::GetFullPath($root).TrimEnd('\') + '\'
  $sourcePath = [IO.Path]::GetFullPath($SourceInfo.FullName)
  if (-not $sourcePath.StartsWith(
    $packagePrefix, [StringComparison]::OrdinalIgnoreCase
  )) {
    return Join-Path $DefaultDirectory $SourceInfo.Name
  }
  $relative = $sourcePath.Substring($packagePrefix.Length).Replace('/', '\')
  $outlookDataPrefix = '05_Outlook_Certificados\Datos_Outlook\'
  if ($relative.StartsWith(
    $outlookDataPrefix, [StringComparison]::OrdinalIgnoreCase
  )) {
    $appDataRelative = $relative.Substring($outlookDataPrefix.Length)
    $scopeEnd = $appDataRelative.IndexOf('\')
    if ($scopeEnd -gt 0) {
      $scope = $appDataRelative.Substring(0, $scopeEnd)
      $suffix = $appDataRelative.Substring($scopeEnd).TrimStart('\')
      $base = $null
      if ($scope -ieq 'Local') { $base = $env:LOCALAPPDATA }
      elseif ($scope -ieq 'Roaming') { $base = $env:APPDATA }
      elseif ($scope -ieq 'LocalLow') {
        $base = Join-Path $TargetProfile 'AppData\LocalLow'
      }
      if ($base -and $suffix) { return Join-Path $base $suffix }
    }
  }
  $profilePrefix = '03_Perfil\' + [string]$config.usuario_origen + '\'
  if ($config.usuario_origen -and $relative.StartsWith(
    $profilePrefix, [StringComparison]::OrdinalIgnoreCase
  )) {
    $profileRelative = $relative.Substring($profilePrefix.Length)
    return Resolve-ProfileDestination (Join-Path $TargetProfile $profileRelative)
  }
  $appDataPrefix = '04_AppData\' + [string]$config.usuario_origen + '\'
  if ($config.usuario_origen -and $relative.StartsWith(
    $appDataPrefix, [StringComparison]::OrdinalIgnoreCase
  )) {
    $appDataRelative = $relative.Substring($appDataPrefix.Length)
    $extraPrefix = 'AppData_Adicional\'
    if ($appDataRelative.StartsWith(
      $extraPrefix, [StringComparison]::OrdinalIgnoreCase
    )) {
      $appDataRelative = $appDataRelative.Substring($extraPrefix.Length)
    }
    $scopeEnd = $appDataRelative.IndexOf('\')
    if ($scopeEnd -gt 0) {
      $scope = $appDataRelative.Substring(0, $scopeEnd)
      $suffix = $appDataRelative.Substring($scopeEnd).TrimStart('\')
      $base = $null
      if ($scope -ieq 'Local') { $base = $env:LOCALAPPDATA }
      elseif ($scope -ieq 'Roaming') { $base = $env:APPDATA }
      elseif ($scope -ieq 'LocalLow') {
        $base = Join-Path $TargetProfile 'AppData\LocalLow'
      }
      if ($base -and $suffix) { return Join-Path $base $suffix }
    }
  }
  return Join-Path $DefaultDirectory $SourceInfo.Name
}
function Get-PstOriginalSourcePath($SourceInfo) {
  if (-not $config.perfil_origen) { return $null }
  $packagePrefix = [IO.Path]::GetFullPath($root).TrimEnd('\') + '\'
  $sourcePath = [IO.Path]::GetFullPath($SourceInfo.FullName)
  if (-not $sourcePath.StartsWith(
    $packagePrefix, [StringComparison]::OrdinalIgnoreCase
  )) { return $null }
  $relative = $sourcePath.Substring($packagePrefix.Length).Replace('/', '\')
  $profilePrefix = '03_Perfil\' + [string]$config.usuario_origen + '\'
  if ($config.usuario_origen -and $relative.StartsWith(
    $profilePrefix, [StringComparison]::OrdinalIgnoreCase
  )) {
    $profileRelative = $relative.Substring($profilePrefix.Length)
    return Join-Path ([string]$config.perfil_origen) $profileRelative
  }
  $outlookDataPrefix = '05_Outlook_Certificados\Datos_Outlook\'
  if ($relative.StartsWith(
    $outlookDataPrefix, [StringComparison]::OrdinalIgnoreCase
  )) {
    return Join-Path ([string]$config.perfil_origen) (
      'AppData\' + $relative.Substring($outlookDataPrefix.Length)
    )
  }
  $appDataPrefix = '04_AppData\' + [string]$config.usuario_origen + '\'
  if ($config.usuario_origen -and $relative.StartsWith(
    $appDataPrefix, [StringComparison]::OrdinalIgnoreCase
  )) {
    $appDataRelative = $relative.Substring($appDataPrefix.Length)
    $extraPrefix = 'AppData_Adicional\'
    if ($appDataRelative.StartsWith(
      $extraPrefix, [StringComparison]::OrdinalIgnoreCase
    )) {
      $appDataRelative = $appDataRelative.Substring($extraPrefix.Length)
    }
    if ($appDataRelative -match '^(?i:Local|Roaming|LocalLow)\\') {
      return Join-Path ([string]$config.perfil_origen) (
        'AppData\' + $appDataRelative
      )
    }
  }
  return $null
}
function Register-PstTarget(
  $SourceInfo,
  [string]$Target,
  [string]$RequestedTarget
) {
  $targetPath = [IO.Path]::GetFullPath($Target)
  $nameKey = $SourceInfo.Name.ToLowerInvariant()
  $script:PstTargetMap[$nameKey] = $targetPath
  $originalPath = Get-PstOriginalSourcePath $SourceInfo
  if ($originalPath) {
    $sourceKey = [IO.Path]::GetFullPath($originalPath).ToLowerInvariant()
    $script:PstSourceTargetMap[$sourceKey] = $targetPath
    $normalizedKey = [IO.Path]::GetFullPath($RequestedTarget).ToLowerInvariant()
    $script:PstSourceTargetMap[$normalizedKey] = $targetPath
    $script:PstSourceMappedNames[$nameKey] = $true
  }
}
function Update-PstSourcePaths([string]$Content) {
  $patterns = [System.Collections.Generic.List[string]]::new()
  $replacementByGroup = @{}
  $index = 0
  foreach ($sourcePstPath in $script:PstSourceTargetMap.Keys) {
    $targetPst = [string]$script:PstSourceTargetMap[$sourcePstPath]
    $normalGroup = 'PstPath' + $index
    $patterns.Add(
      '(?<' + $normalGroup + '>' + [regex]::Escape($sourcePstPath) + ')'
    )
    $replacementByGroup[$normalGroup] = $targetPst
    $index++
    $escapedGroup = 'PstPath' + $index
    $patterns.Add(
      '(?<' + $escapedGroup + '>' +
      [regex]::Escape($sourcePstPath.Replace('\', '\\')) + ')'
    )
    $replacementByGroup[$escapedGroup] = $targetPst.Replace('\', '\\')
    $index++
  }
  if ($patterns.Count -eq 0) { return $Content }
  $pattern = '(?i)' + ($patterns -join '|')
  $evaluator = [System.Text.RegularExpressions.MatchEvaluator]{
    param($match)
    foreach ($groupName in $replacementByGroup.Keys) {
      if ($match.Groups[$groupName].Success) {
        return [string]$replacementByGroup[$groupName]
      }
    }
    return $match.Value
  }.GetNewClosure()
  return [regex]::Replace($Content, $pattern, $evaluator)
}
function Restore-PstFiles($PackageFiles) {
  $script:PstHashCache = @{}
  $script:PstTargetMap = @{}
  $script:PstSourceTargetMap = @{}
  $script:PstSourceMappedNames = @{}
  $script:PstRestoredByHash = @{}
  $documentsPath = Get-ProfileKnownFolder 'Documents'
  $outlookFolderCandidates = @(
    (Join-Path $documentsPath 'Outlook Files'),
    (Join-Path $documentsPath 'Archivos de Outlook')
  )
  $outlookTarget = $outlookFolderCandidates |
    Where-Object { Test-Path -LiteralPath $_ -PathType Container } |
    Select-Object -First 1
  if (-not $outlookTarget) {
    $outlookTarget = Join-Path $documentsPath 'Archivos de Outlook'
  }
  $script:CurrentCopyCategory = 'Archivos PST de Outlook'
  $restored = 0
  $deduplicated = 0
  $configuredPstFiles = [System.Collections.Generic.List[object]]::new()
  $configuredPstPaths = [System.Collections.Generic.HashSet[string]]::new(
    [System.StringComparer]::OrdinalIgnoreCase
  )
  foreach ($item in @($config.archivos_outlook)) {
    if (-not $item -or -not $item.origen) { continue }
    $source = Join-Path $root ([string]$item.origen)
    if (-not $source.EndsWith('.pst', [StringComparison]::OrdinalIgnoreCase)) {
      continue
    }
    if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
      $expectedHash = [string]$item.sha256
      if ($expectedHash -notmatch '^[A-Fa-f0-9]{64}$') { continue }
      $sourceInfo = [pscustomobject]@{
        FullName = [IO.Path]::GetFullPath($source)
        Name = [IO.Path]::GetFileName($source)
        BaseName = [IO.Path]::GetFileNameWithoutExtension($source)
        Extension = [IO.Path]::GetExtension($source)
        Length = 0
      }
      $requestedTarget = Get-PstTargetPath $sourceInfo $outlookTarget
      $targetDirectory = Split-Path -Parent $requestedTarget
      $existingPstTarget = $null
      if (Test-Path -LiteralPath $requestedTarget -PathType Leaf) {
        if ((Get-PstHash $requestedTarget) -eq $expectedHash) {
          $existingPstTarget = $requestedTarget
        }
      }
      if (-not $existingPstTarget -and
          (Test-Path -LiteralPath $targetDirectory -PathType Container)) {
        foreach ($targetFile in @(Get-TargetPstFiles $targetDirectory $root)) {
          if ((Get-PstHash $targetFile.FullName) -eq $expectedHash) {
            $existingPstTarget = $targetFile.FullName
            break
          }
        }
      }
      if ($existingPstTarget) {
        Register-PstTarget $sourceInfo $existingPstTarget $requestedTarget
        $script:PstRestoredByHash[$expectedHash.ToLowerInvariant()] = (
          [IO.Path]::GetFullPath($existingPstTarget)
        )
      } else {
        Add-RestoreWarning (
          "El PST del paquete ya no está y no se encontró su copia restaurada: $source"
        )
      }
      continue
    }
    $source = [IO.Path]::GetFullPath($source)
    if ($configuredPstPaths.Add($source)) {
      $configuredPstFiles.Add((Get-Item -LiteralPath $source -Force -ErrorAction Stop))
    }
  }
  $allPstFiles = [System.Collections.Generic.List[object]]::new()
  foreach ($pst in $configuredPstFiles) { $allPstFiles.Add($pst) }
  foreach ($pst in $PackageFiles) {
    $source = [IO.Path]::GetFullPath($pst.FullName)
    if ($configuredPstPaths.Add($source)) { $allPstFiles.Add($pst) }
  }
  foreach ($pst in $allPstFiles) {
    if (Test-RestoreCancellation) { break }
    $targetDirectory = $outlookTarget
    try {
      $hash = Get-PstHash $pst.FullName
      $requestedTarget = Get-PstTargetPath $pst $outlookTarget
      $targetDirectory = Split-Path -Parent $requestedTarget
      $targetFiles = @()
      if (Test-Path -LiteralPath $targetDirectory -PathType Container) {
        $targetFiles = @(Get-TargetPstFiles $targetDirectory $root)
      }
      $identicalTarget = Get-IdenticalPstTarget $pst $hash $targetFiles
      if (-not $identicalTarget -and $script:PstRestoredByHash.ContainsKey($hash)) {
        $identicalTarget = [string]$script:PstRestoredByHash[$hash]
      }
      if ($identicalTarget) {
        if ([IO.Path]::GetFullPath($pst.FullName) -ine $identicalTarget) {
          Remove-Item -LiteralPath $pst.FullName -Force -ErrorAction Stop
          Write-Host "PST idéntico ya existente; se retiró la copia del paquete: $($pst.FullName)"
          $deduplicated++
        }
        Register-PstTarget $pst $identicalTarget $requestedTarget
        $script:PstRestoredByHash[$hash] = $identicalTarget
        continue
      }
      $target = Get-UniquePstTarget $targetDirectory $pst $hash
      Move-RestoreFile $pst.FullName $target -ReplaceExisting -OutlookPst
      if (Test-Path -LiteralPath $target -PathType Leaf) {
        Register-PstTarget $pst $target $requestedTarget
        $script:PstRestoredByHash[$hash] = [IO.Path]::GetFullPath($target)
        $restored++
      }
    } catch {
      Add-RestoreFailure "No se pudo restaurar el PST $($pst.FullName): $_" $targetDirectory
    }
  }
  if ($restored -gt 0) {
    Add-RestoreApplied "$restored archivo(s) PST movidos del paquete a sus carpetas de destino."
  }
  if ($deduplicated -gt 0) {
    Add-RestoreApplied (
      "$deduplicated copia(s) duplicada(s) del paquete se retiraron porque ya existía " +
      "el mismo PST en el destino."
    )
  }
  Write-Host "Los archivos OST no se copian a Documentos porque son cachés de correo."
}
$packagePstFiles = @(Get-PackagePstFiles $root $transferFiles)
Restore-PstFiles $packagePstFiles
Write-Host "Los PST se mueven desde el paquete a su ruta de origen conocida; los de rutas desconocidas se guardan en la carpeta Outlook de Documentos."
foreach ($file in $transferFiles) {
  $kind = $null
  if ($file.Extension -ieq '.html' -and $file.Name -match '(?i)(bookmark|marcador|favorit)') {
    $kind = 'marcadores'
  } elseif ($file.Extension -ieq '.csv' -and $file.Name -match '(?i)(password|contrase|clave|logins?|credential|credencial)') {
    $kind = 'contraseñas'
  }
  if (-not $kind) { continue }
  $normalizedPath = [regex]::Replace($file.FullName.ToLowerInvariant(), '[^a-z0-9]+', ' ')
  $matchedBrowsers = @()
  if ($normalizedPath -match '\bchrome\b|\bgoogle chrome\b') { $matchedBrowsers += 'Chrome' }
  if ($normalizedPath -match '\bedge\b|\bmicrosoft edge\b') { $matchedBrowsers += 'Edge' }
  if ($normalizedPath -match '\bbrave\b') { $matchedBrowsers += 'Brave' }
  if ($normalizedPath -match '\bfirefox\b|\bmozilla firefox\b') { $matchedBrowsers += 'Firefox' }
  $matchedBrowsers = @($matchedBrowsers | Select-Object -Unique)
  if ($matchedBrowsers.Count -ne 1) {
    Add-RestorePending "Importación de $kind pendiente: no se pudo asociar de forma inequívoca $($file.FullName) a un navegador."
    continue
  }
  $browser = $matchedBrowsers[0]
  if ($kind -eq 'contraseñas') {
    Add-RestorePending "CSV de contraseñas pendiente de confirmación en ${browser}: $($file.FullName). No se escribe directamente en la base cifrada ni se copia al Escritorio; borre el CSV de forma segura después de verificar la importación."
  } elseif ($browser -eq 'Firefox') {
    Add-RestorePending "Marcadores HTML pendientes en Firefox: $($file.FullName). Use Ctrl+Shift+O > Importar y respaldar > Importar marcadores desde HTML."
  } else {
    Add-RestorePending "Marcadores HTML pendientes de confirmación en ${browser}: $($file.FullName). Elija Importar desde HTML en el gestor de marcadores."
  }
}
$credentialInventory = $config.credenciales_windows
if ($null -eq $credentialInventory) {
  Write-Host 'Este paquete no incluye inventario de Credential Manager.'
} elseif ($credentialInventory.estado -eq 'Consultado') {
  $savedCredentials = @($credentialInventory.elementos)
  if ($savedCredentials.Count -eq 0) {
    Write-Host 'Credential Manager: no se detectaron credenciales guardadas en el usuario de origen.'
  } else {
    Write-Host 'Destinos con credenciales guardadas en el usuario de origen (sin contraseñas):'
    foreach ($credential in $savedCredentials) {
      $credentialUser = if ($credential.usuario) { $credential.usuario } else { '(no indicado)' }
      Write-Host " - $($credential.destino) | Tipo: $($credential.tipo) | Usuario: $credentialUser"
    }
    Write-Host 'Revise estos destinos y vuelva a autenticarse en Windows 11; las contraseñas no se transfieren.'
  }
} else {
  Write-Host "Inventario de Credential Manager: $($credentialInventory.nota)"
}
Write-Host "Restaurando datos en $TargetProfile (Modo duplicados: $script:ConflictMode)"
$lockedApps = @(Get-Process -Name outlook, thunderbird, winword, excel, powerpnt -ErrorAction SilentlyContinue)
if ($lockedApps.Count -gt 0) {
  $runningAppNames = ($lockedApps | Select-Object -ExpandProperty ProcessName -Unique) -join ', '
  Add-RestoreWarning "Aplicaciones abiertas detectadas ($runningAppNames). Ciérrelas para evitar archivos bloqueados o perfiles incompletos."
}
if ($config.programas_no_microsoft) {
  $programs = $config.programas_no_microsoft
  $inventory = Join-Path $root $programs.inventario
  if (Test-Path -LiteralPath $inventory) {
    Write-Host "Inventario y carpetas de programas no Microsoft incluidos en el paquete: $(Join-Path $root $programs.directorio)"
    Write-Host "Inventario: $inventory (las carpetas copiadas no sustituyen la reinstalación de los programas)."
  } else {
    Add-RestoreWarning "No se encontró el inventario de programas del paquete: $inventory"
  }
}
$script:CurrentCopyCategory = 'Raíz del equipo'
foreach ($item in $config.carpetas_raiz) {
  if (Test-RestoreCancellation) { break }
  $source = Join-Path $root $item
  if (Test-Path -LiteralPath $source) {
    $target = Join-Path $env:SystemDrive (Split-Path -Leaf $item)
    try {
      Move-RestoreDirectory $source $target
    } catch {
      Add-RestoreFailure "No se pudo restaurar la carpeta de raíz $source en $target : $_" $target
    }
  } else {
    Add-RestoreWarning "No se encontró en el paquete la carpeta de raíz: $source"
  }
}
$script:CurrentCopyCategory = 'Perfil de usuario'
foreach ($item in $config.carpetas_usuario) {
  if (Test-RestoreCancellation) { break }
  $source = Join-Path $root $item.origen
  if (Test-Path -LiteralPath $source) {
    $target = Resolve-ProfileDestination (
      [Environment]::ExpandEnvironmentVariables($item.destino)
    )
    try {
      Move-RestoreDirectory $source $target
    } catch {
      Add-RestoreFailure "No se pudo restaurar la carpeta $source en $target : $_" $target
    }
  } else {
    Add-RestoreWarning "No se encontró la carpeta de usuario en el paquete: $source"
  }
}
foreach ($item in $config.carpetas_perfil_extra) {
  if (Test-RestoreCancellation) { break }
  $source = Join-Path $root $item.origen
  if (Test-Path -LiteralPath $source) {
    $target = Join-Path $env:USERPROFILE $item.nombre
    try {
      Move-RestoreDirectory $source $target
    } catch {
      Add-RestoreFailure "No se pudo restaurar $source en $target : $_" $target
    }
  } else {
    Add-RestoreWarning "No se encontró la carpeta de perfil en el paquete: $source"
  }
}
foreach ($item in $config.archivos_usuario) {
  if (Test-RestoreCancellation) { break }
  $source = Join-Path $root $item
  if (Test-Path -LiteralPath $source) {
    $target = Join-Path $env:USERPROFILE (Split-Path -Leaf $item)
    try { Move-RestoreFile $source $target }
    catch { Add-RestoreFailure "No se pudo restaurar el archivo de usuario $source en $target : $_" $target }
  } else {
    Add-RestoreWarning "No se encontró el archivo de usuario en el paquete: $source"
  }
}
$script:CurrentCopyCategory = 'Raíz del equipo'
foreach ($item in $config.archivos_raiz) {
  if (Test-RestoreCancellation) { break }
  $source = Join-Path $root $item
  if (Test-Path -LiteralPath $source) {
    $target = Join-Path $env:SystemDrive (Split-Path -Leaf $item)
    try { Move-RestoreFile $source $target }
    catch { Add-RestoreFailure "No se pudo restaurar el archivo de raíz $source en $target : $_" $target }
  } else {
    Add-RestoreWarning "No se encontró el archivo de raíz en el paquete: $source"
  }
}
$browserMarkers = @($config.marcadores)
$browserEntries = @()
if ($config.navegadores) {
  $browserEntries = @($config.navegadores.PSObject.Properties)
}
$browserDataConfigured = $browserMarkers.Count -gt 0 -or $browserEntries.Count -gt 0
$thunderbirdDataConfigured = (
  @($config.datos_appdata | Where-Object {
    [string]$_.destino_relativo -match '(?i)(^|[\\/])Thunderbird([\\/]|$)'
  }).Count -gt 0
)
if ($browserDataConfigured) {
  Write-Host 'Chrome, Edge y Brave: se restauran marcadores, historial, favicons, Web Data y Preferences; se excluyen Login Data (-wal/-journal), Cookies y cachés.'
  Write-Host 'Firefox: se restauran profiles.ini, places.sqlite, favicons.sqlite, formhistory.sqlite y prefs.js; se excluyen logins.json, key4.db y cachés.'
  Write-Host 'Las contraseñas Chromium requieren exportación CSV o sincronización; para Firefox, use Firefox Sync o gestione las claves manualmente.'
}
$chromiumProfileFiles = @(
  'Bookmarks', 'History', 'Favicons', 'Web Data', 'Preferences',
  'Secure Preferences', 'Top Sites', 'Shortcuts', 'Network Action Predictor'
)
$firefoxProfileFiles = @('places.sqlite', 'favicons.sqlite', 'formhistory.sqlite', 'prefs.js')
$browserAllowedFiles = @{
  Chrome = $chromiumProfileFiles
  Edge = $chromiumProfileFiles
  Brave = $chromiumProfileFiles
  Firefox = @('profiles.ini') + $firefoxProfileFiles
}
$browserCacheDirectories = @(
  'Cache', 'Cache2', 'OfflineCache', 'StartupCache', 'Crashes', 'Thumbnails',
  'ShaderCache', 'Shader-Cache', 'Code Cache', 'GPUCache', 'GrShaderCache',
  'DawnCache', 'Crashpad', 'CacheStorage'
)
function Get-RelativePathCompatible([string]$BasePath, [string]$TargetPath) {
  $base = [IO.Path]::GetFullPath($BasePath).TrimEnd('\','/')
  $target = [IO.Path]::GetFullPath($TargetPath)
  $baseUri = [Uri]::new($base + '\')
  $targetUri = [Uri]::new($target)
  if ($baseUri.Scheme -ine $targetUri.Scheme) {
    throw "Las rutas no pertenecen al mismo esquema: $BasePath -> $TargetPath"
  }
  return [Uri]::UnescapeDataString(
    $baseUri.MakeRelativeUri($targetUri).ToString()
  ).Replace('/', '\')
}
function Test-FirefoxProfilesIniHasValidProfile([string]$FirefoxRoot) {
  $iniPath = Join-Path $FirefoxRoot 'profiles.ini'
  if (-not (Test-Path -LiteralPath $iniPath -PathType Leaf)) { return $false }
  try {
    $lines = [IO.File]::ReadAllLines($iniPath)
  } catch {
    return $false
  }
  foreach ($line in $lines) {
    if ($line -notmatch '^(\s*Path\s*=\s*)(.*)$') { continue }
    $profilePath = $Matches[2].Trim()
    if ([IO.Path]::IsPathRooted($profilePath)) {
      $candidate = [IO.Path]::GetFullPath($profilePath)
    } else {
      $candidate = [IO.Path]::GetFullPath((Join-Path $FirefoxRoot $profilePath))
    }
    if (
      (Test-Path -LiteralPath $candidate -PathType Container) -and
      (Test-Path -LiteralPath (Join-Path $candidate 'places.sqlite') -PathType Leaf)
    ) {
      return $true
    }
  }
  return $false
}
function Update-FirefoxProfilesIni(
  [string]$FirefoxRoot,
  [string[]]$RestoredProfileDirectories = @()
) {
  $iniPath = Join-Path $FirefoxRoot 'profiles.ini'
  if (-not (Test-Path -LiteralPath $iniPath -PathType Leaf)) { return }
  try {
    $lines = [IO.File]::ReadAllLines($iniPath)
  } catch {
    Add-RestoreWarning "No se pudo leer profiles.ini de Firefox: $_"
    return
  }
  $availableProfiles = @(
    Get-ChildItem -LiteralPath $FirefoxRoot -Directory -Recurse -Force -ErrorAction SilentlyContinue |
      Where-Object {
        (Test-Path -LiteralPath (Join-Path $_.FullName 'places.sqlite') -PathType Leaf)
      }
  )
  $restoredProfilePaths = [System.Collections.Generic.HashSet[string]]::new(
    [System.StringComparer]::OrdinalIgnoreCase
  )
  if ($RestoredProfileDirectories.Count -gt 0) {
    foreach ($profileDirectory in $RestoredProfileDirectories) {
      if ($profileDirectory) {
        [void]$restoredProfilePaths.Add(
          [IO.Path]::GetFullPath($profileDirectory)
        )
      }
    }
    $availableProfiles = @(
      $availableProfiles | Where-Object {
        $restoredProfilePaths.Contains([IO.Path]::GetFullPath($_.FullName))
      }
    )
  }
  $updated = $false
  $currentSection = $null
  for ($index = 0; $index -lt $lines.Count; $index++) {
    $line = $lines[$index]
    if ($line -match '^\s*\[([^\]]+)\]\s*$') {
      $currentSection = $Matches[1]
      continue
    }
    if ($line -notmatch '^(\s*Path\s*=\s*)(.*)$') { continue }
    $prefix = $Matches[1]
    $profilePath = $Matches[2].Trim()
    $candidate = $null
    if ([IO.Path]::IsPathRooted($profilePath)) {
      $candidate = [IO.Path]::GetFullPath($profilePath)
    } else {
      $candidate = [IO.Path]::GetFullPath((Join-Path $FirefoxRoot $profilePath))
    }
    if (
      (Test-Path -LiteralPath $candidate -PathType Container) -and
      (Test-Path -LiteralPath (Join-Path $candidate 'places.sqlite') -PathType Leaf) -and
      (
        $restoredProfilePaths.Count -eq 0 -or
        $restoredProfilePaths.Contains([IO.Path]::GetFullPath($candidate))
      )
    ) {
      continue
    }
    $leaf = [IO.Path]::GetFileName($profilePath.TrimEnd('\','/'))
    $match = @($availableProfiles | Where-Object { $_.Name -ieq $leaf } | Select-Object -First 1)
    if ($match.Count -eq 0 -and $availableProfiles.Count -gt 0) {
      $match = @($availableProfiles | Select-Object -First 1)
    }
    if ($match.Count -gt 0) {
      $relative = Get-RelativePathCompatible $FirefoxRoot $match[0].FullName
      $lines[$index] = $prefix + $relative
      $availableProfiles = @($availableProfiles | Where-Object { $_.FullName -ine $match[0].FullName })
      $updated = $true
    }
  }
  if ($updated) {
    $temporaryPath = Join-Path $FirefoxRoot (
      '.profiles.ini.' + [guid]::NewGuid().ToString('N') + '.tmp'
    )
    try {
      [IO.File]::WriteAllLines(
        $temporaryPath,
        $lines,
        [Text.UTF8Encoding]::new($false)
      )
      if (Test-Path -LiteralPath $iniPath -PathType Leaf) {
        $existingInfo = Get-Item -LiteralPath $iniPath -Force -ErrorAction Stop
        if ($existingInfo.Attributes -band [IO.FileAttributes]::ReadOnly) {
          $existingInfo.Attributes = (
            $existingInfo.Attributes -band (-bnot [IO.FileAttributes]::ReadOnly)
          )
        }
      }
      Move-Item -LiteralPath $temporaryPath -Destination $iniPath -Force -ErrorAction Stop
      Add-RestoreApplied "Rutas de perfiles Firefox actualizadas en $iniPath."
    } finally {
      if (Test-Path -LiteralPath $temporaryPath -PathType Leaf) {
        try {
          Remove-Item -LiteralPath $temporaryPath -Force -ErrorAction Stop
        } catch {
          Add-RestoreWarning "No se pudo quitar el temporal de profiles.ini $temporaryPath : $_"
        }
      }
    }
  }
}
$restoreBrowserProfilesAction = {
  $restoredBrowserTargets = [System.Collections.Generic.HashSet[string]]::new(
    [System.StringComparer]::OrdinalIgnoreCase
  )
  $restoreBrowserProfiles = -not $script:Cancelled
  if (($browserDataConfigured -or $thunderbirdDataConfigured) -and $restoreBrowserProfiles) {
    $browserProcesses = @(Get-OpenBrowserProcesses)
    foreach ($process in $browserProcesses) {
      if ($process.MainWindowHandle -eq 0) { continue }
      try {
        [void]$process.CloseMainWindow()
      } catch {
        Add-RestoreWarning "No se pudo solicitar el cierre normal de $($process.ProcessName): $_"
      }
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(15)
    do {
      $browserProcesses = @(Get-OpenBrowserProcesses)
      if ($browserProcesses.Count -eq 0 -or [DateTime]::UtcNow -ge $deadline) {
        break
      }
      Start-Sleep -Seconds 1
    } while ($true)
    if ($browserProcesses.Count -gt 0) {
      $runningBrowserNames = (
        $browserProcesses | Select-Object -ExpandProperty ProcessName -Unique
      ) -join ', '
      if ($NonInteractive) {
        Write-Output "__TRASPASO_BROWSER_FORCE_CLOSE__:$runningBrowserNames"
        $forceAnswer = [Console]::In.ReadLine()
      } else {
        $forceAnswer = Read-Host (
          "Siguen abiertos ($runningBrowserNames). Escriba FORZAR para cerrar esos procesos " +
          "y restaurar los perfiles, o Intro para omitir los perfiles"
        )
      }
      if ($forceAnswer -match '^(?i:FORZAR|FORCE)$') {
        $browserProcesses = @(Get-OpenBrowserProcesses)
        if ($browserProcesses.Count -gt 0) {
          $forcedBrowserNames = (
            $browserProcesses | Select-Object -ExpandProperty ProcessName -Unique
          ) -join ', '
          foreach ($process in $browserProcesses) {
            try {
              Stop-Process -Id $process.Id -Force -ErrorAction Stop
            } catch {
              Add-RestoreWarning (
                "No se pudo forzar el cierre de $($process.ProcessName) (PID $($process.Id)): $_"
              )
            }
          }
          $deadline = [DateTime]::UtcNow.AddSeconds(10)
          do {
            $browserProcesses = @(Get-OpenBrowserProcesses)
            if ($browserProcesses.Count -eq 0 -or [DateTime]::UtcNow -ge $deadline) {
              break
            }
            Start-Sleep -Seconds 1
          } while ($true)
          if ($browserProcesses.Count -gt 0) {
            $runningBrowserNames = (
              $browserProcesses | Select-Object -ExpandProperty ProcessName -Unique
            ) -join ', '
            Add-RestorePending (
              "No se pudieron cerrar todos los navegadores ($runningBrowserNames); se omitió su " +
              "restauración. El resto del paquete ya se ha procesado."
            )
            $restoreBrowserProfiles = $false
          } else {
            Add-RestoreWarning (
              "Se forzó el cierre de procesos de navegador ($forcedBrowserNames) con confirmación."
            )
          }
        }
      } else {
        Add-RestorePending (
          "No se forzó el cierre de los navegadores ($runningBrowserNames); se omitió la " +
          "restauración de sus perfiles. El resto del paquete ya se ha procesado."
        )
        $restoreBrowserProfiles = $false
      }
    }
  }
  if ($restoreBrowserProfiles) {
    $script:CurrentCopyCategory = 'Perfiles de navegador'
    foreach ($item in $browserMarkers) {
      if (Test-RestoreCancellation) { break }
      $markerSourceName = [IO.Path]::GetFileName([string]$item.origen)
      $markerRelativePath = [string]$item.destino_relativo
      $markerParts = @($markerRelativePath -split '[\\/]')
      $markerTargetName = [IO.Path]::GetFileName($markerRelativePath)
      $safeMarkerNames = $chromiumProfileFiles + $firefoxProfileFiles + @('profiles.ini', 'Local State')
      $safeMarker = (
        $safeMarkerNames -contains $markerSourceName -and
        $safeMarkerNames -contains $markerTargetName -and
        $markerSourceName -ieq $markerTargetName
      )
      if ($safeMarker -and $markerParts.Count -gt 1) {
        foreach ($part in $markerParts[0..($markerParts.Count - 2)]) {
          if ($browserCacheDirectories -contains $part) {
            $safeMarker = $false
            break
          }
        }
      }
      if (-not $safeMarker) {
        Add-RestoreWarning "Se omitió un marcador de navegador fuera de la lista permitida (credenciales o caché): $($item.origen)"
        continue
      }
      $source = Join-Path $root $item.origen
      $base = if ($item.base -eq 'Roaming') { $env:APPDATA } else { $env:LOCALAPPDATA }
      $target = Join-Path $base $item.destino_relativo
      if (Test-Path -LiteralPath $source) {
        try {
          $targetKey = [System.IO.Path]::GetFullPath($target)
          if ($restoredBrowserTargets.Add($targetKey)) {
            Move-RestoreFile $source $target -ReplaceExisting -BrowserProfile
          }
        } catch {
          Add-RestoreFailure "No se pudo restaurar el marcador $source en $target : $_" $target
        }
      } else {
        Add-RestoreWarning "No se encontró el marcador del paquete: $source"
      }
    }
    foreach ($browserEntry in $browserEntries) {
      $browser = $browserEntry.Value
      $browserName = [string]$browserEntry.Name
      if (-not $browserAllowedFiles.ContainsKey($browserName)) {
        Add-RestoreWarning "Se omitió el navegador no reconocido en el paquete: $browserName"
        continue
      }
      $base = if ($browser.base -eq 'Roaming') { $env:APPDATA } else { $env:LOCALAPPDATA }
      $targetRoot = Join-Path $base $browser.destino_raiz
      $restoredChromiumProfiles = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::OrdinalIgnoreCase
      )
      $restoredFirefoxProfiles = [System.Collections.Generic.HashSet[string]]::new(
        [System.StringComparer]::OrdinalIgnoreCase
      )
      foreach ($item in $browser.archivos) {
        if (Test-RestoreCancellation) { break }
        $relativePath = [string]$item.destino_relativo
        $relativeParts = @($relativePath -split '[\\/]')
        $fileName = [IO.Path]::GetFileName($relativePath)
        $sourceName = [IO.Path]::GetFileName([string]$item.origen)
        $allowedPath = $false
        if ($browserName -eq 'Firefox') {
          $allowedPath = (
            $sourceName -ieq $fileName -and (
              ($fileName -ieq 'profiles.ini' -and $relativeParts.Count -eq 1) -or
              ($firefoxProfileFiles -contains $fileName -and $relativeParts.Count -ge 2)
            )
          )
        } else {
          if ($fileName -ieq 'Local State' -and $relativeParts.Count -eq 1) {
            $allowedPath = $sourceName -ieq 'Local State'
          } else {
            $allowedPath = (
              $sourceName -ieq $fileName -and
              $browserAllowedFiles[$browserName] -contains $fileName -and
              $relativeParts.Count -eq 2 -and
              (
                $relativeParts[0] -ieq 'Default' -or
                $relativeParts[0] -match '^Profile \d+$'
              ) -and
              $relativeParts[0] -notin @('.', '..') -and
              $relativeParts[0] -notmatch '[\\/:*?"<>|]'
            )
          }
        }
        if ($allowedPath -and $relativeParts.Count -gt 1) {
          foreach ($part in $relativeParts[0..($relativeParts.Count - 2)]) {
            if ($browserCacheDirectories -contains $part) {
              $allowedPath = $false
              break
            }
          }
        }
        if (-not $allowedPath) {
          Add-RestoreWarning "Se omitió un archivo de navegador fuera de la lista permitida (credenciales o caché): $($item.origen)"
          continue
        }
        $source = Join-Path $root $item.origen
        if (Test-Path -LiteralPath $source -PathType Leaf) {
          $target = Join-Path $targetRoot $item.destino_relativo
          try {
            if (
              $browserName -eq 'Firefox' -and
              $fileName -ieq 'profiles.ini' -and
              (Test-FirefoxProfilesIniHasValidProfile $targetRoot)
            ) {
              continue
            }
            $targetKey = [System.IO.Path]::GetFullPath($target)
            if ($restoredBrowserTargets.Add($targetKey)) {
              Move-RestoreFile $source $target -ReplaceExisting
              if (
                $browserName -in @('Chrome', 'Edge', 'Brave') -and
                (Test-Path -LiteralPath $target -PathType Leaf) -and
                $relativeParts.Count -eq 2
              ) {
                [void]$restoredChromiumProfiles.Add($relativeParts[0])
              }
              if (
                $browserName -eq 'Firefox' -and
                (Test-Path -LiteralPath $target -PathType Leaf) -and
                $relativeParts.Count -ge 2
              ) {
                [void]$restoredFirefoxProfiles.Add(
                  [IO.Path]::GetFullPath((Split-Path -Parent $target))
                )
              }
            }
          } catch {
            Add-RestoreFailure "No se pudo restaurar el archivo de navegador $source en $target : $_" $target
          }
        } else {
          Add-RestoreWarning "No se encontró el archivo de perfil del navegador en el paquete: $source"
        }
      }
      if ($browserName -in @('Chrome', 'Edge', 'Brave') -and $restoredChromiumProfiles.Count -gt 0) {
        try {
          $localStateKey = [IO.Path]::GetFullPath((Join-Path $targetRoot 'Local State'))
          Register-RestoredChromiumProfiles `
            $targetRoot @($restoredChromiumProfiles) `
            -LocalStateWasRestored:$restoredBrowserTargets.Contains($localStateKey)
        } catch {
          Add-RestoreFailure (
            "No se pudieron registrar los perfiles de $browserName en su lista de perfiles: $_"
          ) (Join-Path $targetRoot 'Local State')
        }
      } elseif ($browserName -eq 'Firefox') {
        Update-FirefoxProfilesIni `
          -FirefoxRoot $targetRoot `
          -RestoredProfileDirectories @(
            $restoredFirefoxProfiles | ForEach-Object { $_ }
          )
      }
    }
  }
}
$script:CurrentCopyCategory = 'Correo y AppData'
foreach ($item in $config.datos_appdata) {
  if (Test-RestoreCancellation) { break }
  $source = Join-Path $root $item.origen
  if (Test-Path -LiteralPath $source) {
    $target = Join-Path $env:APPDATA $item.destino_relativo
    if ($item.destino_relativo.StartsWith('LocalLow\')) {
      $target = Join-Path (Join-Path $env:USERPROFILE 'AppData\LocalLow') $item.destino_relativo.Substring(9)
    } elseif ($item.destino_relativo.StartsWith('Local\')) {
      $target = Join-Path $env:LOCALAPPDATA $item.destino_relativo.Substring(6)
    } elseif ($item.destino_relativo.StartsWith('Roaming\')) {
      $target = Join-Path $env:APPDATA $item.destino_relativo.Substring(8)
    }
    $excludePaths = @()
    if ($item.excluir_directorios) {
      $excludePaths = @($item.excluir_directorios | ForEach-Object { Join-Path $source $_ })
    }
    $replaceExisting = $false
    if ($item.reemplazar) {
      $replaceExisting = [bool]$item.reemplazar
    }
    try {
      Move-RestoreDirectory $source $target $excludePaths -ReplaceExisting:$replaceExisting
    } catch {
      Add-RestoreFailure "No se pudo restaurar AppData $source en $target : $_" $target
    }
  } else {
    Add-RestoreWarning "No se encontró la carpeta AppData del paquete: $source"
  }
}
if (-not (Test-RestoreCancellation)) {
$targetRegistryRoot = $null
$registryHiveToUnload = $null
if ($targetIsCurrent) {
  $targetRegistryRoot = 'HKEY_CURRENT_USER'
} else {
  $targetSid = $null
  $profileListPath = 'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Windows NT\CurrentVersion\ProfileList'
  foreach ($profileKey in Get-ChildItem -LiteralPath $profileListPath -ErrorAction SilentlyContinue) {
    $profileImage = [Environment]::ExpandEnvironmentVariables(
      (Get-ItemProperty -LiteralPath $profileKey.PSPath -Name ProfileImagePath -ErrorAction SilentlyContinue).ProfileImagePath
    )
    if ($profileImage -and ([IO.Path]::GetFullPath($profileImage).TrimEnd('\') -ieq $TargetProfile)) {
      $targetSid = $profileKey.PSChildName
      break
    }
  }
  if ($targetSid) {
    if (Test-Path -LiteralPath "Registry::HKEY_USERS\$targetSid") {
      $targetRegistryRoot = "HKEY_USERS\$targetSid"
    } else {
      $hivePath = Join-Path $TargetProfile 'NTUSER.DAT'
      $mountName = 'TraspasoRestore_' + $PID
      if (Test-Path -LiteralPath $hivePath -PathType Leaf) {
        & reg.exe load "HKU\$mountName" $hivePath | Out-Null
        if ($LASTEXITCODE -eq 0) {
          $targetRegistryRoot = "HKEY_USERS\$mountName"
          $registryHiveToUnload = "HKU\$mountName"
        } else {
          Add-RestoreWarning "No se pudo cargar el registro del perfil seleccionado; se omite la importación de Outlook."
        }
      } else {
        Add-RestoreWarning "No se encontró NTUSER.DAT en el perfil seleccionado; se omite la importación de Outlook."
      }
    }
  } else {
    Add-RestoreWarning "No se pudo identificar el SID del usuario de destino; se omite la importación de Outlook."
  }
}
$sourceOutlookVersions = @($config.versiones_outlook_origen | ForEach-Object { [string]$_ })
$office2007RegistryFiles = @($config.registros_outlook | Where-Object {
  [IO.Path]::GetFileName([string]$_) -match '^Outlook_12(?:_|\.reg$)'
})
$hasOffice2007Outlook = (
  $sourceOutlookVersions -contains '12.0' -or
  $office2007RegistryFiles.Count -gt 0
)
$modernOutlookInstalled = $false
$modernOutlookRegistryPaths = @(
  'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Office\16.0\Outlook',
  'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\Microsoft\Office\16.0\Outlook',
  'Registry::HKEY_CURRENT_USER\SOFTWARE\Microsoft\Office\16.0\Outlook'
)
foreach ($registryPath in $modernOutlookRegistryPaths) {
  if (Test-Path -LiteralPath $registryPath) {
    $modernOutlookInstalled = $true
    break
  }
}
if (-not $modernOutlookInstalled) {
  $clickToRunPaths = @(
    'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Office\ClickToRun\Configuration',
    'Registry::HKEY_LOCAL_MACHINE\SOFTWARE\WOW6432Node\Microsoft\Office\ClickToRun\Configuration'
  )
  foreach ($clickToRunPath in $clickToRunPaths) {
    $clickToRun = Get-ItemProperty -LiteralPath $clickToRunPath -ErrorAction SilentlyContinue
    if ($clickToRun -and (
      ([string]$clickToRun.VersionToReport -match '^16\.') -or
      ([string]$clickToRun.ProductReleaseIds -match 'O365|Microsoft365|M365')
    )) {
      $modernOutlookInstalled = $true
      break
    }
  }
}
$skipOffice2007RegistryImport = $false
if ($hasOffice2007Outlook) {
  if ($modernOutlookInstalled) {
    $skipOffice2007RegistryImport = $true
    Add-RestorePending 'Se omitió la importación directa del perfil de Office 2007 (12.0) en un destino Office 16/Microsoft 365. Configure un perfil nuevo en Outlook y agregue los PST restaurados en Documents\Outlook Files.'
  } elseif ($NonInteractive) {
    $skipOffice2007RegistryImport = $true
    Add-RestorePending 'Se conservó el perfil heredado de Office 2007 en el paquete; no se importó automáticamente. Confirme la compatibilidad antes de configurarlo manualmente.'
  } else {
    Write-Warning 'El paquete contiene un perfil heredado de Office 2007 (12.0). Para Microsoft 365, configure un perfil nuevo y agregue los PST restaurados en Documents\Outlook Files; no importe el .reg heredado.'
    $legacyImportConfirmation = Read-Host 'Escriba IMPORTAR solo si ha confirmado que el destino es compatible con Office 2007'
    if ($legacyImportConfirmation -cne 'IMPORTAR') {
      $skipOffice2007RegistryImport = $true
      Add-RestorePending 'Se omitió la importación automática del perfil de Office 2007; configure el perfil de correo en Outlook y agregue los PST restaurados.'
    }
  }
}
foreach ($reg in $config.registros_outlook) {
  if (Test-RestoreCancellation) { break }
  $isOffice2007Registry = [IO.Path]::GetFileName([string]$reg) -match '^Outlook_12(?:_|\.reg$)'
  if ($isOffice2007Registry -and $skipOffice2007RegistryImport) {
    Write-Host "Perfil heredado de Office 2007 conservado en el paquete; no se importará: $reg"
    continue
  }
  $path = Join-Path $root $reg
  if (Test-Path -LiteralPath $path) {
    if (-not $targetRegistryRoot) {
      continue
    }
    $importPath = $path
    $normalizedPath = $null
    try {
      $sourceProfileRoots = @()
      if ($config.perfil_origen) {
        $sourceProfileRoots += [string]$config.perfil_origen
      }
      if ($config.usuario_origen) {
        $sourceProfileRoots += "C:\Users\$($config.usuario_origen)"
        $sourceProfileRoots += "C:\Usuarios\$($config.usuario_origen)"
      }
      $sourceProfileRoots = @($sourceProfileRoots | Select-Object -Unique)
      $needsProfileNormalization = $config.usuario_origen -and
        -not ($sourceProfileRoots | Where-Object { $_ -ieq $TargetProfile })
      $needsRegistryRedirect = $targetRegistryRoot -ne 'HKEY_CURRENT_USER'
      $needsPstRedirect = $script:PstTargetMap.Count -gt 0
      if ($needsProfileNormalization -or $needsRegistryRedirect -or $needsPstRedirect) {
        $bytes = [System.IO.File]::ReadAllBytes($path)
        $offset = 0
        if ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFF -and $bytes[1] -eq 0xFE) {
          $encoding = [System.Text.UnicodeEncoding]::new($false, $true, $true)
          $offset = 2
        } elseif ($bytes.Length -ge 2 -and $bytes[0] -eq 0xFE -and $bytes[1] -eq 0xFF) {
          $encoding = [System.Text.UnicodeEncoding]::new($true, $true, $true)
          $offset = 2
        } elseif ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
          $encoding = [System.Text.UTF8Encoding]::new($true, $true)
          $offset = 3
        } elseif ($bytes.Length -ge 4 -and $bytes[1] -eq 0 -and $bytes[3] -eq 0) {
          $encoding = [System.Text.UnicodeEncoding]::new($false, $false, $true)
        } else {
          $encoding = [System.Text.UTF8Encoding]::new($false, $true)
        }
        $content = $encoding.GetString($bytes, $offset, $bytes.Length - $offset)
        if ($needsPstRedirect) {
          $content = Update-PstSourcePaths $content
        }
        if ($needsProfileNormalization) {
          $targetProfilePath = $TargetProfile
          $targetEscaped = $targetProfilePath.Replace('\', '\\')
          $normalEvaluator = [System.Text.RegularExpressions.MatchEvaluator]{
            param($match)
            $targetProfilePath
          }
          $escapedEvaluator = [System.Text.RegularExpressions.MatchEvaluator]{
            param($match)
            $targetEscaped
          }
          foreach ($sourceRoot in $sourceProfileRoots) {
            $escapedSourceRoot = $sourceRoot.Replace('\', '\\')
            $normalPattern = [System.Text.RegularExpressions.Regex]::Escape($sourceRoot) + '(?=\\|$)'
            $escapedPattern = [System.Text.RegularExpressions.Regex]::Escape($escapedSourceRoot) + '(?=\\\\|$)'
            $content = [System.Text.RegularExpressions.Regex]::Replace(
              $content, $normalPattern, $normalEvaluator,
              [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
            $content = [System.Text.RegularExpressions.Regex]::Replace(
              $content, $escapedPattern, $escapedEvaluator,
              [System.Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
          }
        }
        if ($needsPstRedirect) {
          $content = Update-PstSourcePaths $content
        }
        if ($needsRegistryRedirect) {
          $content = $content.Replace('HKEY_CURRENT_USER', $targetRegistryRoot)
        }
        if ($needsPstRedirect) {
          foreach ($pstName in $script:PstTargetMap.Keys) {
            if ($script:PstSourceMappedNames.ContainsKey($pstName)) { continue }
            $targetPst = [string]$script:PstTargetMap[$pstName]
            $targetPstEscaped = $targetPst.Replace('\', '\\')
            $sourceName = $pstName
            $content = [regex]::Replace(
              $content,
              '(?i)' + [regex]::Escape($sourceName),
              $targetPst,
              [Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
            $content = [regex]::Replace(
              $content,
              '(?i)' + [regex]::Escape($sourceName.Replace('\', '\\')),
              $targetPstEscaped,
              [Text.RegularExpressions.RegexOptions]::IgnoreCase
            )
          }
        }
        $normalizedPath = Join-Path ([System.IO.Path]::GetTempPath()) (
          "migration-outlook-" + [guid]::NewGuid().ToString("N") + ".reg"
        )
        [System.IO.File]::WriteAllText($normalizedPath, $content, $encoding)
        $importPath = $normalizedPath
      }
      Write-Host "Importando perfiles Outlook: $importPath"
      & reg.exe import $importPath
      if ($LASTEXITCODE -ne 0) {
        Add-RestoreWarning "No se pudo importar $path; puede requerir Outlook cerrado y permisos."
      } else {
        Add-RestoreApplied "Perfil de Outlook importado: $path"
      }
    } catch {
      Add-RestoreWarning "No se pudo normalizar o importar el perfil Outlook $path : $_"
    } finally {
      if ($normalizedPath -and (Test-Path -LiteralPath $normalizedPath)) {
        Remove-Item -LiteralPath $normalizedPath -Force -ErrorAction SilentlyContinue
      }
    }
  } else {
    Add-RestoreWarning "No se encontró el archivo de registro Outlook del paquete: $path"
  }
}
if ($registryHiveToUnload) {
  & reg.exe unload $registryHiveToUnload | Out-Null
  if ($LASTEXITCODE -ne 0) {
    Add-RestoreWarning "No se pudo descargar la clave $registryHiveToUnload (código $LASTEXITCODE). Si sigue montada, ejecute manualmente: reg.exe unload $registryHiveToUnload"
  }
}
$pfxPaths = @(
  $transferFiles | Where-Object { $_.Extension -ieq '.pfx' } |
    Sort-Object -Property FullName
)
$script:PfxFoundCount = $pfxPaths.Count
if ($pfxPaths.Count -gt 0 -and -not (Test-RestoreCancellation)) {
  Write-Host "Certificados PFX encontrados en la carpeta de traspaso: $($pfxPaths.Count)"
  if (-not $targetIsCurrent) {
    Add-RestoreWarning "Los PFX se importarán en CurrentUser\My de la cuenta con sesión iniciada, no en el perfil de destino seleccionado."
  }
  foreach ($pfxFile in $pfxPaths) {
    if (Test-RestoreCancellation) { break }
    $password = $null
    $relativePfxPath = $pfxFile.FullName.Substring($root.TrimEnd('\').Length).TrimStart('\')
    if ($NonInteractive) {
      Add-RestorePending "PFX pendiente de importación manual: no se solicitó la contraseña en una consola ($relativePfxPath)."
      continue
    }
    try {
      $password = Read-Host "Contraseña para $relativePfxPath" -AsSecureString
      if (-not $password -or $password.Length -eq 0) {
        Add-RestorePending "PFX pendiente: no se proporcionó contraseña para $relativePfxPath."
        continue
      }
      $imported = @(
        Import-PfxCertificate -FilePath $pfxFile.FullName `
          -CertStoreLocation Cert:\CurrentUser\My `
          -Password $password -Exportable -ErrorAction Stop
      )
      if ($imported.Count -gt 0) {
        $thumbprints = ($imported | ForEach-Object { $_.Thumbprint }) -join ', '
        Add-RestoreApplied "PFX importado como exportable en CurrentUser\My: $relativePfxPath (huella(s): $thumbprints)"
        Write-Host "PFX importado como exportable: $relativePfxPath"
      } else {
        Add-RestorePending "PFX no importado: Windows no devolvió certificados para $relativePfxPath."
      }
    } catch {
      Add-RestorePending "Falló la importación del PFX $relativePfxPath en CurrentUser\My: $_"
    } finally {
      if ($password) { $password.Dispose() }
    }
  }
  if (Test-RestoreCancellation) { $script:Cancelled = $true }
}
}
if (-not (Test-RestoreCancellation)) {
  & $restoreBrowserProfilesAction
}
function Report-PackageRemainingItems([string]$PackageRoot) {
  if (-not (Test-Path -LiteralPath $PackageRoot -PathType Container)) { return }
  $remainingFiles = @(
    Get-ChildItem -LiteralPath $PackageRoot -Recurse -File -Force -ErrorAction SilentlyContinue
  )
  $remainingDirs = @(
    Get-ChildItem -LiteralPath $PackageRoot -Recurse -Directory -Force -ErrorAction SilentlyContinue
  )
  if ($remainingFiles.Count -eq 0 -and $remainingDirs.Count -eq 0) {
    Write-Host "PAQUETE_RESTANTE: vacío"
  } else {
    $topRemaining = @(
      Get-ChildItem -LiteralPath $PackageRoot -Force -ErrorAction SilentlyContinue |
        Select-Object -First 20 -ExpandProperty FullName
    )
    Write-Host ("PAQUETE_RESTANTE: {0} archivo(s), {1} carpeta(s). Conservados: {2}" -f
      $remainingFiles.Count, $remainingDirs.Count, ($topRemaining -join '; '))
  }
}
Report-PackageRemainingItems $root
foreach ($category in $script:CopyCounts.Keys) {
  $categoryCount = [int]$script:CopyCounts[$category]
  if ($categoryCount -gt 0) {
    Add-RestoreApplied "${category}: $categoryCount archivo(s) restaurado(s)."
  }
}
if ($script:CopiedFileCount -gt 0) {
  Add-RestoreApplied "Total restaurado desde el paquete: $script:CopiedFileCount archivo(s)."
}
if (Test-RestoreCancellation) { $script:Cancelled = $true }
if ($script:Cancelled) {
  $completionState = 'cancelada'
} elseif ($script:WarningCount -gt 0) {
  $completionState = 'completada_con_avisos'
} else {
  $completionState = 'completada'
}
$completion = @{
  id = $TransactionId
  estado = $completionState
  archivos_copiados = $script:CopiedFileCount
  pfx_encontrados = $script:PfxFoundCount
  avisos = $script:WarningCount
  avisos_detalle = @($script:WarningMessages.ToArray())
  fallos_detalle = @($script:FailureMessages.ToArray())
  aplicado = @($script:AppliedItems.ToArray())
  pendiente = @($script:PendingItems.ToArray())
}
if ($script:TransactionRegistered) {
  $completion | ConvertTo-Json -Compress | Set-Content -LiteralPath $transactionPointer -Encoding UTF8
}
$completion | ConvertTo-Json -Compress | Set-Content -LiteralPath (Join-Path $script:TransactionDirectory 'estado.json') -Encoding UTF8
if ($script:Cancelled) {
  Write-Host "Restauración cancelada después de restaurar $script:CopiedFileCount archivo(s). Los archivos ya restaurados se movieron al destino; el resto permanece en el paquete."
} else {
Write-Host "Restauración finalizada. Avisos/incidencias: $script:WarningCount."
Write-Host 'Revise los avisos y vuelva a autenticar correo/navegadores si lo solicitan.'
}
if (-not $NoPause) { Read-Host 'Pulse Intro para cerrar' }
if ($script:Cancelled) { exit 3 }
if ($script:WarningCount -gt 0) { exit 1 } else { exit 0 }
'''

NETWORK_PS = r'''$ErrorActionPreference = 'Continue'
$config = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'red_config.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$credentialInventory = $config.credenciales_windows
if ($null -eq $credentialInventory) {
  Write-Host 'Este paquete no incluye inventario de Credential Manager.'
} elseif ($credentialInventory.estado -eq 'Consultado') {
  $savedCredentials = @($credentialInventory.elementos)
  if ($savedCredentials.Count -eq 0) {
    Write-Host 'Credential Manager: no se detectaron credenciales guardadas en el usuario de origen.'
  } else {
    Write-Host 'Destinos con credenciales guardadas en el usuario de origen (sin contraseñas):'
    foreach ($credential in $savedCredentials) {
      $credentialUser = if ($credential.usuario) { $credential.usuario } else { '(no indicado)' }
      Write-Host " - $($credential.destino) | Tipo: $($credential.tipo) | Usuario: $credentialUser"
    }
    Write-Host 'Revise estos destinos y vuelva a autenticarse en Windows 11; las contraseñas no se transfieren.'
    Write-Host 'Los destinos anteriores son los nombres exactos registrados por Windows.'
    Write-Host 'Compare cada destino con las unidades mapeadas y los recursos compartidos del informe; vuelva a autenticarse en los que utilice.'
  }
} else {
  Write-Host "Inventario de Credential Manager: $($credentialInventory.nota)"
}
foreach ($item in $config.unidades) {
  if ($item.letra -match '^[A-Za-z]:$' -and $item.ruta_unc -like '\\*') {
    & net.exe use $item.letra $item.ruta_unc '/persistent:yes'
    if ($LASTEXITCODE -ne 0) { Write-Warning "No se pudo mapear $($item.letra) a $($item.ruta_unc)" }
  }
}
foreach ($share in $config.recursos_compartidos) {
  if ($share.nombre -and $share.ruta -and (Test-Path -LiteralPath $share.ruta)) {
    try {
      if (-not (Get-SmbShare -Name $share.nombre -ErrorAction SilentlyContinue)) {
        New-SmbShare -Name $share.nombre -Path $share.ruta -FullAccess 'Administrators' -ErrorAction Stop | Out-Null
      }
    } catch { Write-Warning "No se pudo recrear el recurso $($share.nombre): $_" }
  } else { Write-Warning "Ruta del recurso no disponible: $($share.ruta)" }
}
Write-Host 'Remapeo finalizado. Ejecute como administrador para recrear recursos compartidos.'
Read-Host 'Pulse Intro para cerrar'
'''


def _clean_app_name(raw_name):
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(raw_name or ""))
    cleaned = re.sub(r"\s*\([^)]*\)\s*", " ", cleaned)
    cleaned = re.sub(r"\s+v?\d+(?:\.\d+){1,4}.*$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -")
    return cleaned


def _write_winget_helper(destination, report):
    programs_dir = destination / PROGRAMS_DIRECTORY_NAME
    programs_dir.mkdir(parents=True, exist_ok=True)
    helper_path = programs_dir / WINGET_INSTALLER_NAME

    seen = set()
    entries = []
    for item in report.get("programas_no_microsoft", []):
        if not isinstance(item, dict):
            continue
        clean = _clean_app_name(item.get("nombre", ""))
        if not clean or clean.casefold() in seen:
            continue
        seen.add(clean.casefold())
        entries.append((clean, str(item.get("nombre", "")).strip()))

    lines = [
        "# Script orientativo generado automáticamente desde {}".format(
            PROGRAM_INVENTORY_NAME,
        ),
        "# Revisa cada línea antes de ejecutar: algunos programas requieren instalador propio o licencia.",
        "$ErrorActionPreference = 'Continue'",
        "if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) {",
        "  Write-Warning 'winget.exe no está disponible en este equipo.'",
        "  exit 1",
        "}",
    ]
    for clean, original in entries:
        escaped = clean.replace("'", "''")
        original_comment = " ".join(
            re.sub(r"[\x00-\x1f\x7f]+", " ", original).split()
        )
        lines.append("# Original: " + original_comment)
        lines.append(
            f"winget.exe install --name '{escaped}' --silent "
            "--accept-package-agreements --accept-source-agreements"
        )
    helper_path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")


def create_support_scripts(
    destination, report, profile_name, source_profile_path=None,
    extra_appdata_paths=None,
):
    scripts_dir = destination / "06_Scripts_Windows11"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    _write_winget_helper(destination, report)

    source_profile = Path("03_Perfil") / profile_name
    user_folders = [
        (("Desktop", "Escritorio"), "Desktop"),
        (("Documents", "Documentos"), "Documents"),
        (("Downloads", "Descargas"), "Downloads"),
        (("Pictures", "Imágenes", "Imagenes", "Images"), "Pictures"),
        (("Music", "Música", "Musica"), "Music"),
        (("Videos", "Vídeos"), "Videos"),
        (("Favorites", "Favoritos"), "Favorites"),
    ]
    folders = []
    appdata = []
    root_backup = destination / "01_Raiz_Disco"
    root_folders = [
        str(p.relative_to(destination))
        for p in root_backup.iterdir()
        if p.is_dir()
    ] if root_backup.exists() else []
    root_files = [
        str(p.relative_to(destination))
        for p in root_backup.iterdir()
        if p.is_file()
    ] if root_backup.exists() else []
    for aliases, windows_name in user_folders:
        for backup_name in aliases:
            if (destination / source_profile / backup_name).is_dir():
                folders.append({
                    "origen": str(source_profile / backup_name),
                    "destino": "%USERPROFILE%\\" + windows_name,
                })
    profile_backup = destination / source_profile
    known_names = {
        alias.casefold()
        for aliases, _ in user_folders
        for alias in aliases
    }
    profile_extras = [
        {"origen": str(p.relative_to(destination)), "nombre": p.name}
        for p in profile_backup.iterdir()
        if p.is_dir() and p.name.casefold() not in known_names
    ] if profile_backup.exists() else []
    profile_files = [
        str(p.relative_to(destination))
        for p in profile_backup.iterdir()
        if p.is_file()
    ] if profile_backup.exists() else []
    for rel in [
        "Roaming\\Thunderbird", "Local\\Thunderbird", "Local\\Google",
    ]:
        source = destination / "04_AppData" / profile_name / Path(rel)
        if source.exists():
            appdata_item = {
                "origen": str(Path("04_AppData") / profile_name / Path(rel)),
                "destino_relativo": rel,
            }
            if rel in {"Roaming\\Thunderbird", "Local\\Thunderbird"}:
                appdata_item["reemplazar"] = True
            if rel == "Local\\Google":
                appdata_item["excluir_directorios"] = ["Chrome\\User Data"]
            appdata.append(appdata_item)
    outlook_appdata = destination / "05_Outlook_Certificados" / "Datos_Outlook"
    for rel in [
        "Local\\Microsoft\\Outlook",
        "Roaming\\Microsoft\\Signatures",
        "Roaming\\Microsoft\\Firmas",
    ]:
        source = outlook_appdata / Path(rel)
        if source.exists():
            appdata.append({
                "origen": str(
                    Path("05_Outlook_Certificados") / "Datos_Outlook" / Path(rel)
                ),
                "destino_relativo": rel,
                "reemplazar": True,
            })
    for selected in extra_appdata_paths or []:
        relative = PureWindowsPath(str(selected))
        if (
            relative.is_absolute()
            or relative.drive
            or len(relative.parts) < 2
            or relative.parts[0].casefold() not in {"local", "roaming", "locallow"}
            or any(part in {".", ".."} for part in relative.parts)
        ):
            raise ValueError("La selección de AppData contiene una ruta no permitida.")
        extra_source = (
            Path("04_AppData") / profile_name / "AppData_Adicional"
            / Path(*relative.parts)
        )
        if (destination / extra_source).is_dir():
            appdata.append({
                "origen": str(extra_source),
                "destino_relativo": str(relative),
            })

    outlook_exports = []
    outlook_dir = destination / "05_Outlook_Certificados" / "Perfiles_Registro"
    if outlook_dir.exists():
        outlook_exports = [
            str(p.relative_to(destination))
            for p in outlook_dir.glob("*.reg")
        ]
    outlook_versions = sorted({
        "{}.0".format(match.group(1))
        for export in outlook_exports
        if (match := re.match(
            r"^Outlook_(\d+)(?:_|\.reg$)",
            Path(export).name,
            re.IGNORECASE,
        ))
    })
    cert_dir = destination / "05_Outlook_Certificados" / "Certificados_PFX"
    certs = [str(p.relative_to(destination)) for p in cert_dir.glob("*.pfx")] if cert_dir.exists() else []
    outlook_data_dir = destination / "05_Outlook_Certificados" / "Archivos_PST"
    outlook_data = _collect_pst_package_items(destination, outlook_data_dir)
    browser_specs = {
        "Chrome": ("Local", "Google\\Chrome\\User Data"),
        "Edge": ("Local", "Microsoft\\Edge\\User Data"),
        "Brave": ("Local", "BraveSoftware\\Brave-Browser\\User Data"),
        "Firefox": ("Roaming", "Mozilla\\Firefox"),
    }
    browser_data = {}
    browser_root = destination / "04_AppData" / profile_name / "Navegadores"
    if browser_root.exists():
        for browser, (base, destination_root) in browser_specs.items():
            browser_dir = browser_root / browser
            if not browser_dir.exists():
                continue
            files = []
            for item in browser_dir.rglob("*"):
                if not item.is_file() or item.is_symlink():
                    continue
                relative_path = item.relative_to(browser_dir)
                if not _is_supported_browser_package_file(browser, relative_path):
                    continue
                files.append({
                    "origen": str(item.relative_to(destination)),
                    "destino_relativo": str(relative_path),
                })
            if files:
                browser_data[browser] = {
                    "base": base,
                    "destino_raiz": destination_root,
                    "archivos": files,
                }
    config = {
        "usuario_origen": profile_name,
        "perfil_origen": (
            str(source_profile_path) if source_profile_path is not None else ""
        ),
        "carpetas_raiz": root_folders,
        "archivos_raiz": root_files,
        "programas_no_microsoft": {
            "directorio": PROGRAMS_DIRECTORY_NAME,
            "inventario": "{}\\{}".format(
                PROGRAMS_DIRECTORY_NAME, PROGRAM_INVENTORY_NAME,
            ),
            "script_winget": "{}\\{}".format(
                PROGRAMS_DIRECTORY_NAME, WINGET_INSTALLER_NAME,
            ),
        },
        "carpetas_usuario": folders,
        "carpetas_perfil_extra": profile_extras,
        "archivos_usuario": profile_files,
        "datos_appdata": appdata,
        "navegadores": browser_data,
        "archivos_outlook": outlook_data,
        "registros_outlook": outlook_exports,
        "versiones_outlook_origen": outlook_versions,
        "certificados_pfx": certs,
        "credenciales_windows": report.get("credenciales_windows", {}),
    }
    (scripts_dir / "restauracion_config.json").write_text(
        json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (scripts_dir / "Restaurar_Windows11.ps1").write_text(RESTORE_PS, encoding="utf-8-sig")
    (scripts_dir / "Restaurar_Windows11.bat").write_text(
        '@echo off\r\npowershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Restaurar_Windows11.ps1"\r\n',
        encoding="ascii",
    )

    network = {
        "unidades": report.get("red", {}).get("unidades_mapeadas", []),
        "recursos_compartidos": [
            share for share in report.get("recursos_compartidos", [])
            if not (
                report.get("equipo", {}).get("modo_origen")
                == "Disco conectado (offline)"
                and isinstance(share, dict)
                and _is_default_offline_users_share(
                    share.get("nombre"), share.get("ruta"),
                )
            )
        ],
        "credenciales_windows": report.get("credenciales_windows", {}),
    }
    (scripts_dir / "red_config.json").write_text(
        json.dumps(network, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (scripts_dir / "Remapear_Red_Windows11.ps1").write_text(NETWORK_PS, encoding="utf-8-sig")
    (scripts_dir / "Remapear_Red_Windows11.bat").write_text(
        '@echo off\r\npowershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Remapear_Red_Windows11.ps1"\r\n',
        encoding="ascii",
    )