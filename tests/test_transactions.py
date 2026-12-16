import ctypes
import hashlib
import json
import os
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from migration_app.transactions import (
    TRANSACTION_ROOT,
    _allowed_target,
    _is_within,
    _replace_from_backup,
    count_journal_entries,
    delete_all_transactions,
    latest_transaction,
    revert_transaction,
)


class RevertTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.profile = Path(self.temporary.name)
        transaction_root = self.profile / TRANSACTION_ROOT
        self.transaction_id = uuid.uuid4().hex
        self.transaction = transaction_root / self.transaction_id
        (self.transaction / "originales").mkdir(parents=True)
        self.pointer = transaction_root / "ultima.json"
        self.target_directory = self.profile / "Documents"
        self.target_directory.mkdir()
        self.original = self.target_directory / "existing.txt"
        self.original.write_text("before", encoding="utf-8")
        self.backup = self.transaction / "originales" / "existing.bak"
        self.backup.write_text("before", encoding="utf-8")
        self.original.write_text("restored copy", encoding="utf-8")
        self.new_file = self.target_directory / "new.txt"
        self.new_file.write_text("new data", encoding="utf-8")
        entries = [
            {
                "tipo": "archivo",
                "destino": str(self.original),
                "original": True,
                "copia_original": str(self.backup),
                "hash": hashlib.sha256(b"restored copy").hexdigest(),
            },
            {
                "tipo": "archivo",
                "destino": str(self.new_file),
                "original": False,
                "copia_original": None,
                "hash": hashlib.sha256(b"new data").hexdigest(),
            },
        ]
        (self.transaction / "journal.jsonl").write_text(
            "\n".join(json.dumps(entry) for entry in entries) + "\n",
            encoding="utf-8",
        )
        self.pointer.parent.mkdir(parents=True, exist_ok=True)
        self.pointer.write_text(
            json.dumps({"id": self.transaction_id, "estado": "completada"}),
            encoding="utf-8",
        )

    def tearDown(self):
        self.temporary.cleanup()

    @unittest.skipUnless(
        os.name == "nt",
        "La comparación de rutas cortas es específica de Windows.",
    )
    def test_is_within_accepts_a_path_when_canonical_prefixes_differ(self):
        root = self.target_directory
        candidate = root / "new-folder" / "new.txt"

        with patch(
            "migration_app.transactions.os.path.commonpath",
            return_value=str(self.profile),
        ):
            self.assertTrue(_is_within(candidate, root))

    @unittest.skipUnless(
        os.name == "nt",
        "La comparaciÃ³n de rutas cortas es especÃ­fica de Windows.",
    )
    def test_allowed_target_accepts_a_short_path_alias_of_profile(self):
        get_short_path = ctypes.WinDLL("kernel32", use_last_error=True).GetShortPathNameW
        get_short_path.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint32]
        get_short_path.restype = ctypes.c_uint32
        short_path = ctypes.create_unicode_buffer(32768)
        length = get_short_path(str(self.profile), short_path, len(short_path))
        if not length:
            self.skipTest("Windows no proporcionÃ³ una ruta corta para el perfil.")

        alias = Path(short_path.value)
        profile = self.profile.resolve()
        if os.path.normcase(str(alias)) == os.path.normcase(str(profile)):
            self.skipTest("El perfil no tiene alias de ruta corta en esta unidad.")

        self.assertTrue(_allowed_target(alias / "Documents" / "new.txt", profile))

    def test_journal_entry_count_does_not_decode_full_json_lines(self):
        journal = self.transaction / "large-journal.jsonl"
        lines = [
            json.dumps({
                "tipo": "directorio",
                "ruta": 'un texto que contiene "tipo":"archivo"',
            }),
            json.dumps({
                "tipo": "archivo",
                "destino": "D:/Users/Alice/" + ("archivo" * 1000),
            }),
            json.dumps({"tipo": "archivo", "destino": "D:/Users/Alice/otro"}),
        ]
        journal.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with patch(
            "migration_app.transactions.json.loads",
            side_effect=AssertionError("No debería decodificar objetos completos"),
        ):
            self.assertEqual(count_journal_entries(journal, "archivo"), 2)

    def test_reverts_replacements_and_new_files(self):
        result = revert_transaction(self.profile)

        self.assertEqual(self.original.read_text(encoding="utf-8"), "before")
        self.assertFalse(self.new_file.exists())
        self.assertEqual(result["restaurados"], 1)
        self.assertEqual(result["eliminados"], 1)
        self.assertEqual(result["omitidos"], [])
        self.assertIsNone(latest_transaction(self.profile))

    def test_keeps_files_changed_after_restore(self):
        self.new_file.write_text("user change", encoding="utf-8")

        result = revert_transaction(self.profile)

        self.assertEqual(self.new_file.read_text(encoding="utf-8"), "user change")
        self.assertEqual(len(result["omitidos"]), 1)
        self.assertIsNotNone(latest_transaction(self.profile))

    def test_removes_created_directory_outside_profile_on_system_drive(self):
        directory = self.profile.parent / ("restored-root-" + uuid.uuid4().hex)
        directory.mkdir()
        restored_file = directory / "driver.txt"
        restored_file.write_text("restored", encoding="utf-8")
        journal = self.transaction / "journal.jsonl"
        entries = [
            {"tipo": "directorio", "ruta": str(directory)},
            {
                "tipo": "archivo",
                "destino": str(restored_file),
                "original": False,
                "copia_original": None,
                "hash": hashlib.sha256(b"restored").hexdigest(),
            },
        ]
        existing_entries = journal.read_text(encoding="utf-8")
        journal.write_text(
            "\n".join(json.dumps(entry) for entry in entries) + "\n" + existing_entries,
            encoding="utf-8",
        )

        result = revert_transaction(self.profile)

        self.assertFalse(directory.exists())
        self.assertEqual(result["errores"], [])
        self.assertFalse(any(str(directory) in skipped for skipped in result["omitidos"]))

    def test_reports_created_directory_that_contains_untracked_data(self):
        directory = self.profile.parent / ("restored-root-" + uuid.uuid4().hex)
        directory.mkdir()
        keep = directory / "user-file.txt"
        keep.write_text("keep", encoding="utf-8")
        journal = self.transaction / "journal.jsonl"
        existing_entries = journal.read_text(encoding="utf-8")
        journal.write_text(
            json.dumps({"tipo": "directorio", "ruta": str(directory)})
            + "\n" + existing_entries,
            encoding="utf-8",
        )

        result = revert_transaction(self.profile)

        self.assertTrue(directory.is_dir())
        self.assertEqual(keep.read_text(encoding="utf-8"), "keep")
        self.assertTrue(any(str(directory) in skipped for skipped in result["omitidos"]))

    def test_blocked_file_does_not_stop_reverting_other_entries(self):
        with patch(
            "migration_app.transactions._replace_from_backup",
            side_effect=PermissionError("archivo en uso"),
        ):
            result = revert_transaction(self.profile)

        self.assertFalse(self.new_file.exists())
        self.assertEqual(self.original.read_text(encoding="utf-8"), "restored copy")
        self.assertEqual(result["eliminados"], 1)
        self.assertEqual(result["restaurados"], 0)
        self.assertTrue(any("archivo en uso" in error for error in result["errores"]))
        self.assertIsNotNone(latest_transaction(self.profile))

    def test_failed_replace_restores_read_only_mode_and_removes_temporary_file(self):
        self.original.chmod(0o444)

        with patch(
            "migration_app.transactions.os.replace",
            side_effect=PermissionError("archivo bloqueado"),
        ):
            with self.assertRaises(PermissionError):
                _replace_from_backup(self.backup, self.original)

        self.assertEqual(self.original.read_text(encoding="utf-8"), "restored copy")
        self.assertFalse(self.original.stat().st_mode & 0o200)
        self.assertFalse(list(self.target_directory.glob(".traspaso-undo-*")))

    def test_exposes_previous_transaction_after_undoing_latest(self):
        previous_id = uuid.uuid4().hex
        previous = self.transaction.parent / previous_id
        previous.mkdir()
        (previous / "journal.jsonl").write_text("", encoding="utf-8")
        (previous / "estado.json").write_text(
            json.dumps({"id": previous_id, "estado": "completada"}),
            encoding="utf-8",
        )
        (self.transaction.parent / "historial.json").write_text(
            json.dumps([previous_id, self.transaction_id]),
            encoding="utf-8",
        )

        revert_transaction(self.profile)

        latest = latest_transaction(self.profile)
        self.assertIsNotNone(latest)
        self.assertEqual(latest["id"], previous_id)

    def test_deletes_all_transactions_without_touching_restored_files(self):
        extra_transaction = self.transaction.parent / uuid.uuid4().hex
        extra_transaction.mkdir()
        unrelated = self.profile / "Documents" / "keep.txt"
        unrelated.write_text("keep", encoding="utf-8")

        self.assertTrue(delete_all_transactions(self.profile))

        self.assertFalse(self.transaction.parent.exists())
        self.assertFalse(self.transaction.parent.parent.exists())
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep")
        self.assertIsNone(latest_transaction(self.profile))

    def test_keeps_migration_directory_when_other_data_remains(self):
        migration_root = self.transaction.parent.parent
        diagnostics = migration_root / "Diagnosticos"
        diagnostics.mkdir()
        keep = diagnostics / "keep.txt"
        keep.write_text("keep", encoding="utf-8")

        self.assertTrue(delete_all_transactions(self.profile))

        self.assertFalse(self.transaction.parent.exists())
        self.assertTrue(migration_root.is_dir())
        self.assertEqual(keep.read_text(encoding="utf-8"), "keep")

    def test_removes_empty_migration_directory_when_transactions_are_already_absent(self):
        migration_root = self.profile / TRANSACTION_ROOT.parent
        shutil.rmtree(self.transaction.parent)

        self.assertFalse(delete_all_transactions(self.profile))

        self.assertFalse(migration_root.exists())


if __name__ == "__main__":
    unittest.main()
