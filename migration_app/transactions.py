"""Undo support for file restores."""

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from pathlib import Path


TRANSACTION_ROOT = Path("AppData") / "Local" / "MigracionWindows11" / "Transacciones"


def remove_empty_directory(directory):
    directory = Path(directory)
    try:
        directory.rmdir()
    except FileNotFoundError:
        return False
    except OSError as exc:
        if (
            exc.errno in {errno.EEXIST, errno.ENOTEMPTY}
            or getattr(exc, "winerror", None) == 145
        ):
            return False
        raise OSError(
            "No se pudo retirar la carpeta vacía {}: {}".format(directory, exc)
        ) from exc
    return True


def count_journal_entries(journal_path, entry_type):
    """Cuenta entradas de un tipo sin decodificar cada línea JSON completa."""
    expected_type = json.dumps(entry_type, ensure_ascii=True)
    pattern = re.compile(
        r'(?<!\\)"tipo"\s*:\s*{}\s*(?=,|}})'.format(re.escape(expected_type))
    )
    with Path(journal_path).open("r", encoding="utf-8-sig") as journal:
        return sum(
            1 for line in journal
            if pattern.search(line)
        )


def latest_transaction(profile):
    profile = Path(profile)
    root = profile / TRANSACTION_ROOT
    pointer = root / "ultima.json"
    if not pointer.is_file():
        return None

    data = json.loads(pointer.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("El registro de la última transacción no tiene un formato válido.")
    transaction_id = data.get("id", "")
    if not isinstance(transaction_id, str):
        raise ValueError("El identificador de la transacción guardada no es válido.")
    try:
        uuid.UUID(transaction_id)
    except ValueError as exc:
        raise ValueError("El identificador de la transacción guardada no es válido.") from exc
    try:
        transaction = (root / transaction_id).resolve()
        resolved_root = root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("No se pudo resolver la carpeta de seguridad de la transacción.") from exc
    if not _is_within(transaction, resolved_root):
        raise ValueError("La transacción apunta fuera de la carpeta de seguridad.")
    journal = transaction / "journal.jsonl"
    if data.get("estado") == "deshecha" or not journal.is_file():
        return None
    return {
        "id": transaction_id,
        "estado": data.get("estado", "desconocido"),
        "directorio": transaction,
        "journal": journal,
        "pointer": pointer,
        "perfil": profile.resolve(),
    }


def delete_all_transactions(profile):
    profile = Path(profile).resolve()
    root = profile / TRANSACTION_ROOT
    try:
        resolved_root = root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError("No se pudo resolver la carpeta de transacciones.") from exc
    if not _is_within(resolved_root, profile):
        raise ValueError("La carpeta de transacciones apunta fuera del perfil seleccionado.")

    current = root
    root_exists = True
    while current != profile:
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            if current == root:
                root_exists = False
            current = current.parent
            continue
        except OSError as exc:
            raise OSError("No se pudo comprobar {}: {}".format(current, exc)) from exc
        attributes = getattr(info, "st_file_attributes", 0)
        if stat.S_ISLNK(info.st_mode) or attributes & 0x400:
            raise ValueError(
                "Se rechazó borrar una carpeta de transacciones que es un punto de reanálisis: "
                + str(current)
            )
        current = current.parent

    if not root_exists:
        remove_empty_directory(root.parent)
        return False
    if not stat.S_ISDIR(os.lstat(root).st_mode):
        raise ValueError("La ruta de transacciones no es una carpeta: " + str(root))
    shutil.rmtree(root)
    remove_empty_directory(root.parent)
    return True


def _file_hash(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _same_path(path, root):
    if os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(root)):
        return True
    if os.name != "nt":
        return False
    try:
        return os.path.samefile(path, root)
    except OSError:
        return False


def _is_within(path, root):
    try:
        if os.path.commonpath((str(path), str(root))).casefold() == str(root).casefold():
            return True
    except ValueError:
        pass
    if os.name != "nt":
        return False
    current = Path(path)
    root = Path(root)
    while True:
        if _same_path(current, root):
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def _allowed_target(path, profile):
    system_drive = Path(os.environ.get("SystemDrive", "C:") + "\\").resolve()
    path = Path(os.path.abspath(path))
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return False
    root = next(
        (candidate for candidate in (profile, system_drive) if _is_within(resolved, candidate)),
        None,
    )
    if root is None:
        return False
    current = path
    while True:
        try:
            info = os.lstat(current)
            attributes = getattr(info, "st_file_attributes", 0)
        except FileNotFoundError:
            info = None
            attributes = 0
        except OSError:
            return False
        if attributes & 0x400 or (info is not None and stat.S_ISLNK(info.st_mode)):
            return False
        if _same_path(current, root):
            return True
        if not _is_within(current, root) or current.parent == current:
            return False
        current = current.parent


def _replace_from_backup(backup, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=".traspaso-undo-", delete=False
    ) as temporary:
        temporary_path = Path(temporary.name)
    original_mode = None
    operation_error = None
    try:
        shutil.copy2(backup, temporary_path)
        if target.exists():
            original_mode = target.stat().st_mode
            if not original_mode & stat.S_IWUSR:
                target.chmod(original_mode | stat.S_IWUSR)
        os.replace(temporary_path, target)
    except OSError as exc:
        operation_error = exc
        if original_mode is not None and target.exists():
            try:
                target.chmod(original_mode)
            except OSError as restore_error:
                raise OSError(
                    "{}; no se pudieron restaurar los atributos originales: {}"
                    .format(exc, restore_error)
                ) from exc
        raise
    finally:
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            if operation_error is not None:
                raise OSError(
                    "{}; tampoco se pudo limpiar el temporal {}: {}"
                    .format(operation_error, temporary_path, cleanup_error)
                ) from operation_error
            raise


def _remove_restored_file(target):
    original_mode = target.stat().st_mode
    try:
        if not original_mode & stat.S_IWUSR:
            target.chmod(original_mode | stat.S_IWUSR)
        target.unlink()
    except OSError as exc:
        if target.exists() and not original_mode & stat.S_IWUSR:
            try:
                target.chmod(original_mode)
            except OSError as restore_error:
                raise OSError(
                    "{}; no se pudieron restaurar los atributos originales: {}"
                    .format(exc, restore_error)
                ) from exc
        raise


def revert_transaction(profile):
    transaction = latest_transaction(profile)
    if transaction is None:
        raise ValueError("No hay una restauración pendiente de deshacer para este usuario.")

    profile = transaction["perfil"]
    transaction_dir = transaction["directorio"]
    entries = []
    with transaction["journal"].open("r", encoding="utf-8-sig") as journal:
        for line_number, line in enumerate(journal, 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    "El registro de deshacer está dañado en la línea {}.".format(line_number)
                ) from exc
            if not isinstance(entry, dict):
                raise ValueError(
                    "El registro de deshacer no es válido en la línea {}.".format(line_number)
                )
            kind = entry.get("tipo")
            if kind == "directorio":
                if not isinstance(entry.get("ruta"), str):
                    raise ValueError(
                        "Falta la ruta de carpeta en la línea {}.".format(line_number)
                    )
            elif kind == "archivo":
                if (
                    not isinstance(entry.get("destino"), str)
                    or not isinstance(entry.get("hash"), str)
                    or len(entry["hash"]) != 64
                    or any(character not in "0123456789abcdefABCDEF" for character in entry["hash"])
                    or not isinstance(entry.get("original"), bool)
                    or (
                        entry["original"]
                        and not isinstance(entry.get("copia_original"), str)
                    )
                ):
                    raise ValueError(
                        "La entrada de archivo no es válida en la línea {}.".format(line_number)
                    )
            else:
                raise ValueError(
                    "Tipo de entrada desconocido en la línea {}.".format(line_number)
                )
            entries.append(entry)

    restored = 0
    removed = 0
    skipped = []
    errors = []

    for entry in reversed(entries):
        if entry.get("tipo") == "directorio":
            directory = Path(entry.get("ruta", ""))
            if not directory.is_absolute() or not _allowed_target(directory, profile):
                errors.append("Ruta de carpeta no permitida: " + str(directory))
                continue
            try:
                directory.rmdir()
            except FileNotFoundError:
                pass
            except OSError as exc:
                try:
                    next(directory.iterdir())
                except StopIteration:
                    errors.append("No se pudo retirar la carpeta vacía {}: {}".format(directory, exc))
                except OSError as listing_error:
                    errors.append(
                        "No se pudo comprobar la carpeta {}: {}".format(directory, listing_error)
                    )
                else:
                    skipped.append(
                        "Se conservó la carpeta porque aún contiene datos: " + str(directory)
                    )
            continue

        if entry.get("tipo") != "archivo":
            errors.append("Se encontró una entrada desconocida en el registro de deshacer.")
            continue

        target = Path(entry.get("destino", ""))
        if not target.is_absolute() or not _allowed_target(target, profile):
            errors.append("Ruta de archivo no permitida: " + str(target))
            continue
        try:
            target.lstat()
        except FileNotFoundError:
            skipped.append("El archivo ya no existe: " + str(target))
            continue
        except OSError as exc:
            errors.append("No se pudo inspeccionar {}: {}".format(target, exc))
            continue
        try:
            if _file_hash(target) != entry.get("hash"):
                skipped.append("Se conservó porque cambió después de la restauración: " + str(target))
                continue
            if entry.get("original"):
                backup = Path(entry.get("copia_original", ""))
                if not backup.is_absolute() or not _is_within(backup.resolve(), transaction_dir):
                    errors.append("Copia original fuera de la carpeta de seguridad: " + str(target))
                    continue
                if not backup.is_file():
                    errors.append("Falta la copia original de: " + str(target))
                    continue
                _replace_from_backup(backup, target)
                restored += 1
            else:
                _remove_restored_file(target)
                removed += 1
        except OSError as exc:
            errors.append("No se pudo deshacer {}: {}".format(target, exc))

    pointer_data = json.loads(transaction["pointer"].read_text(encoding="utf-8-sig"))
    if not skipped and not errors:
        history_path = transaction["pointer"].parent / "historial.json"
        try:
            history = (
                json.loads(history_path.read_text(encoding="utf-8-sig"))
                if history_path.is_file() else []
            )
            if not isinstance(history, list):
                raise ValueError("El historial de transacciones no es una lista.")
            history = [item for item in history if item != transaction["id"]]
            for history_id in history:
                if not isinstance(history_id, str):
                    raise ValueError("El historial contiene un identificador no válido.")
                uuid.UUID(history_id)
            if history:
                previous_id = history[-1]
                uuid.UUID(previous_id)
                previous_status_path = transaction["pointer"].parent / previous_id / "estado.json"
                previous_status = json.loads(
                    previous_status_path.read_text(encoding="utf-8-sig")
                )
                if not isinstance(previous_status, dict):
                    raise ValueError("El estado de la transacción anterior no es válido.")
                pointer_data = {
                    "id": previous_id,
                    "estado": previous_status.get("estado", "desconocido"),
                }
            else:
                pointer_data["estado"] = "deshecha"
            history_path.write_text(
                json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except (OSError, ValueError, TypeError) as exc:
            errors.append("No se pudo actualizar el historial de deshacer: " + str(exc))
            pointer_data["estado"] = "deshacer_con_avisos"
    else:
        pointer_data["estado"] = "deshacer_con_avisos"
    temporary_pointer = transaction["pointer"].with_suffix(".tmp")
    try:
        temporary_pointer.write_text(
            json.dumps(pointer_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(temporary_pointer, transaction["pointer"])
    except OSError as exc:
        errors.append("No se pudo guardar el estado del deshacer: " + str(exc))
        temporary_pointer.unlink(missing_ok=True)

    return {
        "restaurados": restored,
        "eliminados": removed,
        "omitidos": skipped,
        "errores": errors,
        "directorio": str(transaction_dir),
    }
