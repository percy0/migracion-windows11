import ctypes
import hashlib
import io
import json
import os
import shutil
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import migration_app.engine as engine_module
from migration_app.engine import (
    MigrationEngine,
    detect_volumes,
    format_bytes,
    get_free_space_bytes,
    is_locked_system_file,
    discover_appdata_folders,
    offline_hive,
    relaunch_as_admin,
    unlock_profile_folder,
    validate_destination,
    valid_profile_path,
)
from migration_app.reporting import (
    OUTLOOK_PROFILE_REGISTRY_PATHS,
    _offline_certificate_files,
    _offline_os_and_system,
    _thunderbird_profiles,
)


class AdminRelaunchTests(unittest.TestCase):
    def test_relaunch_returns_false_if_windows_shell_api_is_unavailable(self):
        shell32 = SimpleNamespace(
            ShellExecuteW=Mock(side_effect=AttributeError("ShellExecuteW unavailable")),
        )
        with (
            patch("migration_app.engine.is_admin", return_value=False),
            patch.object(ctypes, "windll", SimpleNamespace(shell32=shell32), create=True),
        ):
            self.assertFalse(relaunch_as_admin())


class LockedSystemFileTests(unittest.TestCase):
    def test_detects_registry_hives_and_config_tree_paths(self):
        locked_paths = (
            r"D:\Users\Alice\NTUSER.DAT",
            r"D:\Users\Alice\NTUSER.DAT.LOG1",
            r"D:\Users\Alice\AppData\Local\USRCLASS.DAT.LOG2",
            r"D:\Users\Alice\ntuser.ini",
            r"D:\Windows\System32\config\SOFTWARE",
            r"D:\Windows\System32\config\Nested\file.txt",
            r"D:\Windows\System32\config\system.LOG1",
            r"D:\Users\Alice\security",
        )

        for path in locked_paths:
            with self.subTest(path=path):
                self.assertTrue(is_locked_system_file(path))

        self.assertFalse(is_locked_system_file(r"D:\Users\Alice\Documents\notes.txt"))

    def test_size_estimate_skips_locked_files_and_continues(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            profile = source / "Users" / "Alice"
            documents = profile / "Documents"
            config = source / "Windows" / "System32" / "config"
            documents.mkdir(parents=True)
            config.mkdir(parents=True)
            (source / "ordinary.txt").write_bytes(b"source")
            (source / "SOFTWARE").write_bytes(b"skip")
            (profile / "NTUSER.DAT").write_bytes(b"skip")
            (documents / "notes.txt").write_bytes(b"user-data")
            (documents / "USRCLASS.DAT.LOG1").write_bytes(b"skip")
            (config / "SOFTWARE").write_bytes(b"skip")

            engine = MigrationEngine(
                source, profile, "Alice", Path(temporary) / "output",
                True, {"root": True, "profile": True}, "", lambda _message: None,
            )

            self.assertEqual(engine._estimate_copy_bytes(), len(b"source") + len(b"user-data"))

    def test_profile_enumeration_unlocks_then_retries_on_permission_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "D" / "Users" / "Alice"
            (profile / "Documents").mkdir(parents=True)
            real_iterdir = Path.iterdir
            denied_once = []

            def deny_first_profile_scan(path):
                if path == profile and not denied_once:
                    denied_once.append(True)
                    raise PermissionError(5, "Access is denied", str(path))
                return real_iterdir(path)

            engine = MigrationEngine(
                profile.anchor, profile, "Alice", Path(temporary) / "output",
                True, {}, "", lambda _message: None,
            )
            with (
                patch("migration_app.engine.unlock_profile_folder", return_value=True) as unlock,
                patch.object(Path, "iterdir", deny_first_profile_scan),
            ):
                entries = list(engine._iterdir(profile, warn_only=True))

            unlock.assert_called_once_with(profile, engine.log, engine.tracer)
            self.assertEqual([entry.name for entry in entries], ["Documents"])

    def test_profile_validation_unlocks_offline_profile_on_access_denied(self):
        with tempfile.TemporaryDirectory() as temporary:
            users = Path(temporary) / "Users"
            profile = users / "Alice"
            profile.mkdir(parents=True)
            real_stat = Path.stat
            denied_once = []

            def deny_first_profile_stat(path, *args, **kwargs):
                if path == profile and not denied_once:
                    denied_once.append(True)
                    raise PermissionError(5, "Access is denied", str(path))
                return real_stat(path, *args, **kwargs)

            with (
                patch.object(Path, "stat", deny_first_profile_stat),
                patch("migration_app.engine.unlock_profile_folder", return_value=True) as unlock,
            ):
                selected = valid_profile_path(
                    users.parent, "Alice", lambda _message: None,
                )

            self.assertEqual(selected, profile)
            unlock.assert_called_once_with(profile, ANY)

    def test_unlock_is_limited_to_profile_and_known_user_folders(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "D" / "Users" / "Alice"
            (profile / "Documents").mkdir(parents=True)
            (profile / "AppData").mkdir()
            commands = []

            def successful_command(command, **_kwargs):
                commands.append(command)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                patch.dict(os.environ, {"USERNAME": "current-user"}),
                patch("migration_app.engine.is_admin", return_value=True),
                patch("migration_app.engine.subprocess.run", side_effect=successful_command),
            ):
                self.assertTrue(unlock_profile_folder(profile, lambda _message: None))

            targets = {
                command[2] if command[0] == "takeown.exe" else command[1]
                for command in commands
            }
            self.assertEqual(targets, {str(profile), str(profile / "Documents")})
            root_acl = next(
                command for command in commands
                if command[0] == "icacls.exe" and command[1] == str(profile)
            )
            self.assertIn("*S-1-5-32-544:RX", root_acl)
            self.assertNotIn("/T", root_acl)
            self.assertTrue(any(
                command[0] == "icacls.exe"
                and command[1] == str(profile)
                and "current-user:RX" in command
                for command in commands
            ))

    def test_unlock_warns_on_restricted_known_folder_and_continues(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "D" / "Users" / "Alice"
            documents = profile / "Documents"
            documents.mkdir(parents=True)
            log_messages = []
            commands = []
            real_lstat = os.lstat
            real_stat = Path.stat

            def deny_documents_lstat(path):
                if Path(path) == documents:
                    raise PermissionError(5, "Access is denied", str(path))
                return real_lstat(path)

            def deny_documents_stat(path, *args, **kwargs):
                if path == documents:
                    raise PermissionError(5, "Access is denied", str(path))
                return real_stat(path, *args, **kwargs)

            def successful_command(command, **_kwargs):
                commands.append(command)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with (
                patch("migration_app.engine.os.lstat", side_effect=deny_documents_lstat),
                patch.object(Path, "stat", deny_documents_stat),
                patch("migration_app.engine.is_admin", return_value=True),
                patch("migration_app.engine.subprocess.run", side_effect=successful_command),
            ):
                self.assertTrue(unlock_profile_folder(profile, log_messages.append))

            self.assertTrue(any(
                "Documents" in message and "AVISO:" in message
                for message in log_messages
            ))
            self.assertTrue(any(
                str(documents) in command
                for command in commands
            ))

    def test_unlock_does_not_run_permission_commands_without_elevation(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "D" / "Users" / "Alice"
            profile.mkdir(parents=True)
            log_messages = []
            with (
                patch("migration_app.engine.is_admin", return_value=False),
                patch("migration_app.engine.subprocess.run") as run,
            ):
                self.assertFalse(unlock_profile_folder(profile, log_messages.append))

            run.assert_not_called()
            self.assertTrue(any("sin elevación" in message for message in log_messages))


class OfflineHiveCleanupTests(unittest.TestCase):
    def test_user_hive_handle_closes_before_unload_and_logs_manual_command(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "Users" / "Alice"
            profile.mkdir(parents=True)
            (profile / "NTUSER.DAT").write_bytes(b"hive")
            messages = []

            class FakeKey:
                closed = False

                def Close(self):
                    self.closed = True

            key = FakeKey()

            def run(command, **_kwargs):
                if command[1] == "unload":
                    self.assertTrue(key.closed)
                    return SimpleNamespace(
                        returncode=1, stderr="hive busy", stdout="",
                    )
                return SimpleNamespace(returncode=0, stderr="", stdout="")

            with (
                patch("migration_app.reporting.winreg.OpenKey", return_value=key),
                patch("migration_app.engine.subprocess.run", side_effect=run),
            ):
                with offline_hive(profile, messages.append) as (mounted, error):
                    self.assertIs(mounted, key)
                    self.assertIsNone(error)

            self.assertTrue(key.closed)
            warning = next(message for message in messages if "reg unload" in message)
            self.assertIn("HKU\\TraspasoOffline_", warning)
            self.assertIn("reg unload HKU\\TraspasoOffline_", warning)


class OfflineInventoryPermissionTests(unittest.TestCase):
    def test_partial_hive_open_closes_prior_handle_before_unload(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "Windows" / "System32" / "config"
            config.mkdir(parents=True)
            (config / "SOFTWARE").write_bytes(b"software")
            (config / "SYSTEM").write_bytes(b"system")
            messages = []

            class FakeKey:
                closed = False

                def Close(self):
                    self.closed = True

            software_key = FakeKey()
            unload_commands = []

            def open_key(_root, subkey):
                if subkey.startswith("TraspasoSoftware"):
                    return software_key
                if subkey.startswith("TraspasoSystem"):
                    raise OSError(5, "Access is denied")
                raise AssertionError("Unexpected registry key: " + subkey)

            def run(command, **_kwargs):
                if command[1] == "unload":
                    unload_commands.append(command[-1])
                    self.assertTrue(software_key.closed)
                    return SimpleNamespace(
                        returncode=1, stderr="hive busy", stdout="",
                    )
                return SimpleNamespace(returncode=0, stderr="", stdout="")

            with (
                patch("migration_app.reporting.winreg.OpenKey", side_effect=open_key),
                patch("migration_app.reporting.subprocess.run", side_effect=run),
            ):
                inventory = _offline_os_and_system(Path(temporary), messages.append)

        self.assertEqual(len(unload_commands), 2)
        self.assertTrue(all(command.startswith("HKLM\\Traspaso") for command in unload_commands))
        limitations = "\n".join(inventory["limitaciones"])
        self.assertIn("reg unload HKLM\\Traspaso", limitations)
        self.assertTrue(any("reg unload HKLM\\Traspaso" in message for message in messages))

    def test_locked_hives_become_limitations_instead_of_raising(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            log_messages = []
            real_stat = Path.stat

            def deny_hive_access(path, *args, **kwargs):
                if path.name.casefold() in {"config", "software", "system"}:
                    raise PermissionError(5, "Access is denied", str(path))
                return real_stat(path, *args, **kwargs)

            with patch("migration_app.reporting.Path.stat", deny_hive_access):
                inventory = _offline_os_and_system(source, log_messages.append)

            self.assertTrue(inventory["limitaciones"])
            self.assertTrue(any(message.startswith("AVISO:") for message in log_messages))

    def test_profile_inventory_scanners_report_permission_warnings(self):
        profile = Path("D:/Users/Alice")
        warnings = []

        with patch(
            "migration_app.reporting._is_file",
            side_effect=PermissionError(5, "Access is denied"),
        ):
            self.assertEqual(_thunderbird_profiles(profile, warnings), [])

        with patch(
            "migration_app.reporting._is_directory",
            side_effect=PermissionError(5, "Access is denied"),
        ):
            self.assertEqual(_offline_certificate_files(profile, warnings), [])

        self.assertEqual(len(warnings), 2)


class CopyResilienceTests(unittest.TestCase):
    def _engine(self, source, profile, destination, log=None):
        engine = MigrationEngine(
            source, profile, "Alice", destination, True, {},
            "", log or (lambda _message: None),
        )
        engine._outlook_pst_scan_roots = Mock(return_value=[Path(source)])
        return engine

    def test_outlook_pst_scan_roots_only_include_selected_source_volume(self):
        source_root = Path("D:\\Users\\Alice")
        engine = self._engine(source_root, source_root, Path("D:\\package"))
        self.assertEqual(MigrationEngine._outlook_pst_scan_roots(engine), [source_root])

    @staticmethod
    @contextmanager
    def _mounted_test_hive():
        yield object(), None

    def test_total_duration_estimate_includes_preparation_elapsed_time(self):
        engine = self._engine(Path("D:/"), Path("D:/Users/Alice"), Path("D:/output"))
        engine.operation_started = 50

        with patch("migration_app.engine.time.monotonic", return_value=75):
            estimate = engine._estimate_total_duration(100)

        self.assertEqual(estimate, 125)

    def test_progress_reports_elapsed_from_operation_start(self):
        engine = self._engine(Path("D:/"), Path("D:/Users/Alice"), Path("D:/output"))
        engine.operation_started = 50
        engine.estimated_seconds = 125
        engine.progress = Mock()

        with patch("migration_app.engine.time.monotonic", return_value=75):
            engine._report_progress()

        engine.progress.assert_called_once_with(25, 125)

    def test_root_copy_and_size_estimate_skip_old_migration_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            profile = source / "Users" / "Alice"
            old_package = source / "migracion_anterior"
            old_package.mkdir(parents=True)
            profile.mkdir(parents=True)
            (old_package / "large.bin").write_bytes(b"old-package")
            (source / "keep.txt").write_bytes(b"keep")
            (source / "OUTLOOK.EXE").write_bytes(b"marker")
            nested = source / "extra"
            nested.mkdir()
            (nested / "OUTLOOK.EXE").write_bytes(b"nested marker")
            destination = Path(temporary) / "output"
            engine = self._engine(source, profile, destination)
            engine.blocks = {"root": True}

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_root()
                copied = engine._estimate_copy_bytes()

            self.assertEqual(copied, len(b"keep"))
            self.assertTrue(all(
                "migracion_anterior" not in str(call)
                for call in robocopy.call_args_list
            ))
            self.assertTrue(all(
                "OUTLOOK.EXE" not in call.kwargs.get("files", [])
                for call in robocopy.call_args_list
            ))

    def test_program_copy_and_estimate_skip_previous_migration_folders(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            previous = source / "Program Files" / "migracion_anterior"
            previous.mkdir(parents=True)
            (previous / "old-package.bin").write_bytes(b"old")
            profile = source / "Users" / "Alice"
            profile.mkdir(parents=True)
            destination = Path(temporary) / "output"
            engine = self._engine(source, profile, destination)
            engine.blocks = {"programs": True}

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_programs()
                estimated = engine._estimate_copy_bytes()

            robocopy.assert_not_called()
            self.assertEqual(estimated, 0)

    def test_program_copy_and_estimate_exclude_cache_logs_and_environments(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            program = source / "Program Files" / "Vendor" / "Example"
            profile = source / "Users" / "Alice"
            for directory in ("Cache", "Logs", "venv", "node_modules"):
                excluded = program / directory
                excluded.mkdir(parents=True)
                (excluded / "large.bin").write_bytes(b"excluded")
            program.mkdir(parents=True, exist_ok=True)
            (program / "application.exe").write_bytes(b"kept")
            profile.mkdir(parents=True)
            engine = self._engine(source, profile, Path(temporary) / "output")
            engine.blocks = {"programs": True}

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_programs()
                estimated = engine._estimate_copy_bytes()

            robocopy.assert_called_once()
            excluded_dirs = set(robocopy.call_args.kwargs["exclude_dirs"])
            self.assertTrue({"cache", "logs", "venv", "node_modules"} <= excluded_dirs)
            self.assertEqual(estimated, len(b"kept"))

    def test_certificate_export_requires_a_nonempty_password(self):
        messages = []
        engine = self._engine(Path("D:/"), Path("D:/Users/Alice"), Path("D:/output"), messages.append)

        with patch("migration_app.engine.subprocess.run") as run:
            engine._export_certificates(Path("D:/output/certificates"))

        run.assert_not_called()
        self.assertTrue(engine.failures)
        self.assertTrue(any("contraseña no vacía" in message for message in messages))

    def test_certificate_export_records_non_json_powershell_output(self):
        messages = []
        engine = self._engine(
            Path("D:/"), Path("D:/Users/Alice"), Path("D:/output"), messages.append,
        )
        engine.cert_password = "test-password"
        result = SimpleNamespace(returncode=0, stdout="PowerShell warning", stderr="")

        with tempfile.TemporaryDirectory() as temporary:
            with patch("migration_app.engine.subprocess.run", return_value=result):
                engine._export_certificates(Path(temporary) / "certificates")

        self.assertTrue(engine.failures)
        self.assertIn("No se pudo completar exportación de certificados", messages[-1])

    def test_execute_empty_exception_message_does_not_match_unrelated_issue(self):
        engine = self._engine(Path("D:/"), Path("D:/Users/Alice"), Path("D:/output"))
        engine.tracer = Mock()
        token = object()
        engine.tracer.begin_step.return_value = token
        engine.tracer.issues.return_value = [{
            "estado": "error",
            "error_original": "Un error distinto",
        }]
        engine._execute_inner = Mock(side_effect=RuntimeError(""))
        engine._write_diagnostics_safely = Mock()

        with self.assertRaisesRegex(RuntimeError, "^$"):
            engine.execute()

        engine.tracer.end_step.assert_called_once_with(
            token,
            "error",
            "",
            error=engine._execute_inner.side_effect,
            record_issue=True,
        )


    def test_unavailable_space_is_unknown_not_zero_and_does_not_block_network_destinations(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "share"
            with patch(
                "migration_app.engine.shutil.disk_usage",
                side_effect=OSError("el servidor no consulta espacio"),
            ):
                self.assertIsNone(get_free_space_bytes(destination))
                self.assertEqual(format_bytes(None), "no disponible")
                validate_destination(destination, required_bytes=100)

        engine = self._engine(
            Path("C:/"), Path("C:/Users/Alice"), Path("Z:/share"),
        )
        with patch("migration_app.engine.get_free_space_bytes", return_value=None):
            fits, free_bytes, needed = engine.check_capacity_fits(100)

        self.assertTrue(fits)
        self.assertIsNone(free_bytes)
        self.assertGreater(needed, 100)

    def test_detect_volumes_skips_unready_drives_and_includes_ready_network_drives(self):
        roots = {"C:\\": 3, "D:\\": 3, "E:\\": 2, "Z:\\": 4}
        mask = sum(1 << (ord(root[0]) - ord("A")) for root in roots)
        kernel32 = SimpleNamespace(
            GetLogicalDrives=Mock(return_value=mask),
            GetDriveTypeW=Mock(side_effect=lambda root: roots[root]),
        )
        with (
            patch.object(engine_module.ctypes, "windll", SimpleNamespace(kernel32=kernel32), create=True),
            patch("migration_app.engine.os.path.isdir", side_effect=lambda root: root != "E:\\"),
            patch("migration_app.engine.has_windows_profile", side_effect=lambda root: root == "D:\\"),
            patch.dict("os.environ", {"SystemDrive": "C:"}),
        ):
            self.assertEqual(detect_volumes(), ["D:\\", "Z:\\"])

    def test_profile_copy_and_estimate_skip_nested_migration_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            profile = source / "Users" / "Alice"
            pictures = profile / "Pictures"
            nested_package = pictures / "Migracion_Anterior"
            top_level_package = profile / "Migracion_Otra"
            pictures.mkdir(parents=True)
            nested_package.mkdir()
            top_level_package.mkdir()
            (pictures / "photo.jpg").write_bytes(b"photo")
            (nested_package / "large.bin").write_bytes(b"nested")
            (top_level_package / "large.bin").write_bytes(b"top-level")
            documents = profile / "Documents"
            documents.mkdir()
            (documents / "notes.txt").write_bytes(b"notes")
            destination = Path(temporary) / "output"
            engine = self._engine(source, profile, destination)
            engine.blocks = {"profile": True}

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_profile()
                estimated = engine._estimate_copy_bytes()

            self.assertEqual(estimated, len(b"photo") + len(b"notes"))
            profile_copy_calls = [
                call for call in robocopy.call_args_list
                if Path(call.args[0]).parent == profile
            ]
            self.assertFalse(any(
                Path(call.args[0]).name.startswith("Migracion_")
                for call in profile_copy_calls
            ))
            picture_call = next(
                call for call in profile_copy_calls
                if Path(call.args[0]).name == "Pictures"
            )
            self.assertIn(
                Path(engine_module._windows_long_path(nested_package, force=True)),
                picture_call.kwargs["exclude_dirs"],
            )
            self.assertNotIn("Migracion_*", picture_call.kwargs["exclude_dirs"])

    def test_outlook_mail_files_are_copied_from_known_documents_and_appdata_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            documents_outlook = profile / "Documents" / "Archivos de Outlook"
            appdata_outlook = (
                profile / "AppData" / "Local" / "Microsoft" / "Outlook"
            )
            (documents_outlook / "Subcarpeta").mkdir(parents=True)
            (appdata_outlook / "RoamCache").mkdir(parents=True)
            (documents_outlook / "Subcarpeta" / "archivo.pst").write_bytes(b"pst-docs")
            (documents_outlook / "archivo.ost").write_bytes(b"ost-docs")
            (appdata_outlook / "buzon.pst").write_bytes(b"pst-appdata")
            (appdata_outlook / "buzon.ost").write_bytes(b"ost-appdata")
            (appdata_outlook / "RoamCache" / "stream.dat").write_bytes(b"cache-data")
            destination = root / "package"
            engine = self._engine(source, profile, destination)
            engine.blocks = {"profile": True, "outlook": True}

            def copy_selected(
                source_dir, target_dir, files=None, include_outlook_files=False,
                exclude_files=None, **_kwargs,
            ):
                source_dir, target_dir = Path(source_dir), Path(target_dir)
                selected = (
                    [source_dir / name for name in files]
                    if files is not None
                    else [
                        Path(current) / name
                        for current, _, names in os.walk(source_dir)
                        for name in names
                    ]
                )
                for item in selected:
                    if (
                        "*.pst" in (exclude_files or [])
                        and item.suffix.casefold() == ".pst"
                    ):
                        continue
                    if (
                        "*.ost" in (exclude_files or [])
                        and item.suffix.casefold() == ".ost"
                    ):
                        continue
                    if (
                        item.suffix.casefold() in {".pst", ".ost"}
                        and not include_outlook_files
                    ):
                        continue
                    relative = item.relative_to(source_dir)
                    output = target_dir / relative
                    output.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, output)

            with (
                patch.object(engine, "_robocopy", side_effect=copy_selected) as robocopy,
                patch.object(engine, "_export_outlook_registry_profiles"),
            ):
                engine._copy_profile()
                engine._copy_outlook({"perfiles_correo": {"outlook": []}})

            copied_documents = (
                destination / "03_Perfil" / "Alice" / "Documents"
                / "Archivos de Outlook"
            )
            copied_appdata = (
                destination / "05_Outlook_Certificados" / "Datos_Outlook"
                / "Local" / "Microsoft" / "Outlook"
            )
            self.assertEqual(
                (copied_documents / "Subcarpeta" / "archivo.pst").read_bytes(),
                b"pst-docs",
            )
            self.assertEqual(
                (copied_documents / "archivo.ost").read_bytes(),
                b"ost-docs",
            )
            self.assertEqual((copied_appdata / "buzon.pst").read_bytes(), b"pst-appdata")
            self.assertEqual(
                (copied_appdata / "buzon.ost").read_bytes(),
                b"ost-appdata",
            )
            self.assertEqual(
                (copied_appdata / "RoamCache" / "stream.dat").read_bytes(),
                b"cache-data",
            )
            archive = destination / "05_Outlook_Certificados" / "Archivos_PST"
            self.assertFalse((archive / "buzon.pst").exists())
            self.assertFalse((archive / "archivo.pst").exists())
            outlook_calls = [
                call for call in robocopy.call_args_list
                if Path(call.args[0]) in {profile / "Documents", appdata_outlook}
            ]
            self.assertTrue(outlook_calls)
            self.assertTrue(all(
                call.kwargs.get("include_outlook_files")
                for call in outlook_calls
            ))

    @unittest.skipUnless(os.name == "nt", "Robocopy solo está disponible en Windows.")
    def test_real_robocopy_preserves_known_pst_paths_and_collects_other_locations(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            documents_pst = (
                profile / "Documents" / "Outlook Files" / "documents.pst"
            )
            appdata_pst = (
                profile / "AppData" / "Local" / "Microsoft" / "Outlook"
                / "mailbox.pst"
            )
            other_pst = source / "Archives" / "mailbox.pst"
            for path, content in (
                (documents_pst, b"documents pst"),
                (appdata_pst, b"appdata pst"),
                (other_pst, b"other pst"),
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            destination = root / "package"
            engine = self._engine(source, profile, destination)
            engine.blocks = {"profile": True, "outlook": True}

            with patch.object(engine, "_export_outlook_registry_profiles"):
                engine._copy_profile()
                engine._copy_outlook({"perfiles_correo": {"outlook": []}})

            self.assertEqual(
                (
                    destination / "03_Perfil" / "Alice" / "Documents"
                    / "Outlook Files" / "documents.pst"
                ).read_bytes(),
                b"documents pst",
            )
            self.assertEqual(
                (
                    destination / "05_Outlook_Certificados" / "Datos_Outlook"
                    / "Local" / "Microsoft" / "Outlook" / "mailbox.pst"
                ).read_bytes(),
                b"appdata pst",
            )
            self.assertEqual(
                (
                    destination / "05_Outlook_Certificados" / "Archivos_PST"
                    / "mailbox.pst"
                ).read_bytes(),
                b"other pst",
            )
            self.assertTrue(documents_pst.is_file())
            self.assertTrue(appdata_pst.is_file())
            self.assertTrue(other_pst.is_file())

    def test_robocopy_terminates_and_drains_output_on_cancel(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D" / "Documents"
            source.mkdir(parents=True)
            destination = Path(temporary) / "output"
            messages = []
            cancel_event = threading.Event()
            engine = self._engine(
                source.parent, source, destination, messages.append,
            )
            engine.cancel_event = cancel_event

            class FakeStdout:
                closed = False

                def __iter__(self):
                    yield "copy completed\n"

                def close(self):
                    self.closed = True

            class FakeProcess:
                def __init__(self):
                    self.stdout = FakeStdout()
                    self.returncode = None
                    self.poll_count = 0
                    self.terminated = False
                    self.killed = False

                def poll(self):
                    self.poll_count += 1
                    if self.poll_count == 1:
                        cancel_event.set()
                    return self.returncode

                def terminate(self):
                    self.terminated = True
                    self.returncode = 1

                def kill(self):
                    self.killed = True
                    self.returncode = 1

                def wait(self, timeout=None):
                    return self.returncode

            process = FakeProcess()
            real_thread = threading.Thread
            join_timeouts = []

            class TrackingThread(real_thread):
                def join(self, timeout=None):
                    join_timeouts.append(timeout)
                    return super().join(timeout)

            with (
                patch("migration_app.engine.subprocess.Popen", return_value=process) as popen,
                patch("migration_app.engine.threading.Thread", TrackingThread),
            ):
                engine._robocopy(source, destination / "Documents")

            self.assertTrue(process.terminated)
            self.assertFalse(process.killed)
            self.assertTrue(process.stdout.closed)
            self.assertTrue(any("copy completed" in message for message in messages))
            self.assertFalse(engine.failures)
            self.assertTrue(any("cancelación" in message for message in messages))
            self.assertEqual(join_timeouts, [5])
            if os.name == "nt":
                command = popen.call_args.args[0]
                self.assertFalse(command[1].startswith("\\\\?\\"))
                self.assertFalse(command[2].startswith("\\\\?\\"))

    def test_robocopy_codes_are_classified_in_block_results(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D" / "Documents"
            source.mkdir(parents=True)
            messages = []
            engine = self._engine(
                source.parent, source, Path(temporary) / "output", messages.append,
            )

            class FakeStdout:
                closed = False

                def __iter__(self):
                    return iter(())

                def close(self):
                    self.closed = True

            class FakeProcess:
                def __init__(self, code):
                    self.stdout = FakeStdout()
                    self.returncode = code

                def poll(self):
                    return self.returncode

                def wait(self, timeout=None):
                    return self.returncode

            for code, expected_status, expected_detail in (
                (1, "Completado", "1: se copiaron archivos"),
                (8, "Fallido", "fallo real de Robocopy"),
            ):
                with self.subTest(code=code):
                    engine.copy_stats = {}
                    engine.failures = []
                    engine.block_results = []
                    process = FakeProcess(code)
                    with patch("migration_app.engine.subprocess.Popen", return_value=process):
                        result = engine._run_block(
                            "Copia de prueba",
                            lambda: engine._robocopy(
                                source, Path(temporary) / "output" / "Documents",
                            ),
                            key="root",
                        )

                    self.assertEqual(result["estado"], expected_status)
                    self.assertIn(expected_detail, result["detalle"])
                    self.assertTrue(process.stdout.closed)

    def test_robocopy_avoids_backup_mode_without_admin_privileges(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D" / "Documents"
            source.mkdir(parents=True)
            engine = self._engine(
                source.parent, source, Path(temporary) / "output",
            )

            class FakeStdout:
                closed = False

                def __iter__(self):
                    return iter(())

                def close(self):
                    self.closed = True

            class FakeProcess:
                stdout = FakeStdout()

                def poll(self):
                    return 1

                def wait(self, timeout=None):
                    return 1

            with (
                patch("migration_app.engine.is_admin", return_value=False),
                patch("migration_app.engine.subprocess.Popen", return_value=FakeProcess()) as popen,
            ):
                engine._robocopy(source, Path(temporary) / "output" / "Documents")

        command = popen.call_args.args[0]
        self.assertIn("/Z", command)
        self.assertNotIn("/ZB", command)
        xf_position = command.index("/XF")
        self.assertIn("*.pst", command[xf_position + 1:])
        self.assertIn("*.ost", command[xf_position + 1:])
        self.assertIn("outlook.exe", command[xf_position + 1:])
        self.assertFalse(command[1].startswith("\\\\?\\"))
        self.assertFalse(command[2].startswith("\\\\?\\"))
        self.assertFalse(engine.failures)

    def test_robocopy_places_selected_files_before_options(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D" / "User Data" / "Default"
            source.mkdir(parents=True)
            engine = self._engine(
                source.parent, source, Path(temporary) / "output",
            )

            class FakeStdout:
                closed = False

                def __iter__(self):
                    return iter(())

                def close(self):
                    self.closed = True

            class FakeProcess:
                stdout = FakeStdout()

                def poll(self):
                    return 1

                def wait(self, timeout=None):
                    return 1

            with (
                patch("migration_app.engine.is_admin", return_value=False),
                patch(
                    "migration_app.engine.subprocess.Popen",
                    return_value=FakeProcess(),
                ) as popen,
            ):
                engine._robocopy(
                    source,
                    Path(temporary) / "output" / "Documents",
                    files=["Bookmarks", "History"],
                )

        command = popen.call_args.args[0]
        self.assertEqual(command[3:5], ["Bookmarks", "History"])
        self.assertLess(command.index("History"), command.index("/XF"))
        self.assertLess(command.index("History"), command.index("/XD"))
        self.assertFalse(engine.failures)

    def test_robocopy_failure_preserves_console_output_in_summary(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D" / "Documents"
            source.mkdir(parents=True)
            engine = self._engine(
                source.parent, source, Path(temporary) / "output",
            )

            class FakeStdout:
                closed = False

                def __iter__(self):
                    return iter(("ERROR: permisos insuficientes para la copia.\n",))

                def close(self):
                    self.closed = True

            class FakeProcess:
                stdout = FakeStdout()

                def poll(self):
                    return 16

                def wait(self, timeout=None):
                    return 16

            with patch(
                "migration_app.engine.subprocess.Popen",
                return_value=FakeProcess(),
            ):
                engine._robocopy(source, Path(temporary) / "output" / "Documents")

        self.assertIn("ERROR: permisos insuficientes", engine.failures[0]["causa"])

    def test_size_estimate_reports_winerror_three_during_walk(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            profile = source / "Users" / "Alice"
            folder = source / "Documents"
            folder.mkdir(parents=True)
            profile.mkdir(parents=True)
            messages = []
            engine = self._engine(source, profile, Path(temporary) / "output", messages.append)
            engine.blocks = {"root": True}
            real_walk = os.walk

            def failing_walk(path, onerror=None, **kwargs):
                if Path(path).name == folder.name:
                    onerror(OSError(3, "path not found", str(path)))
                    return iter(())
                return real_walk(path, onerror=onerror, **kwargs)

            with patch("migration_app.engine.os.walk", side_effect=failing_walk):
                engine._estimate_copy_bytes()

            self.assertTrue(any(
                str(folder) in message and "3" in message
                for message in messages
            ))

    def test_browser_and_outlook_walks_report_winerror_three(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            profile = source / "Users" / "Alice"
            firefox = profile / "AppData" / "Roaming" / "Mozilla" / "Firefox"
            firefox.mkdir(parents=True)
            messages = []
            engine = self._engine(source, profile, Path(temporary) / "output", messages.append)
            real_walk = os.walk

            def failing_walk(path, onerror=None, **kwargs):
                onerror(OSError(3, "path not found", str(path)))
                return iter(())

            with patch("migration_app.engine.os.walk", side_effect=failing_walk):
                engine._copy_browser_data(profile / "AppData", Path(temporary) / "browser")
                engine._copy_outlook({"perfiles_correo": {"outlook": []}})

            self.assertTrue(any(str(firefox) in message and "3" in message for message in messages))
            self.assertTrue(any(str(source) in message and "3" in message for message in messages))
            self.assertFalse(engine.failures)

    def test_browser_and_outlook_scans_skip_reparse_points_and_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "D" / "Users" / "Alice"
            firefox = profile / "AppData" / "Roaming" / "Mozilla" / "Firefox"
            linked = firefox / "Linked"
            output = firefox / "Output"
            linked.mkdir(parents=True)
            output.mkdir()
            (linked / "places.sqlite").write_bytes(b"linked")
            (linked / "mail.pst").write_bytes(b"linked")
            (output / "places.sqlite").write_bytes(b"destination")
            (output / "mail.pst").write_bytes(b"destination")
            engine = self._engine(
                profile.parents[1], profile, output,
            )

            def reparse_point(path, _details=None):
                return Path(path).name == "Linked"

            with (
                patch("migration_app.engine._is_reparse_point", side_effect=reparse_point) as reparse,
                patch.object(engine, "_robocopy") as robocopy,
            ):
                engine._copy_browser_data(
                    profile / "AppData", Path(temporary) / "browser-output",
                )
                engine._copy_outlook({"perfiles_correo": {"outlook": []}})

            self.assertTrue(any(Path(call.args[0]).name == "Linked" for call in reparse.call_args_list))
            robocopy.assert_not_called()
            self.assertFalse(engine.failures)

    def test_browser_copy_uses_only_cross_pc_safe_profile_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            appdata = profile / "AppData"
            destination = root / "output"
            chromium_names = (
                "Bookmarks", "History", "Favicons", "Web Data", "Preferences",
                "Login Data", "Login Data-wal", "Login Data-journal", "Cookies",
                "Cookies-journal",
            )
            expected_sources = set()

            for relative_root in (
                Path("Local/Google/Chrome/User Data"),
                Path("Local/Microsoft/Edge/User Data"),
                Path("Local/BraveSoftware/Brave-Browser/User Data"),
            ):
                browser_root = appdata / relative_root
                profile_names = (
                    ("Default", "Profile 1")
                    if "Google" in relative_root.parts else ("Default",)
                )
                for profile_name in profile_names:
                    browser_profile = browser_root / profile_name
                    for filename in chromium_names:
                        file_path = browser_profile / filename
                        file_path.parent.mkdir(parents=True, exist_ok=True)
                        file_path.write_text(filename, encoding="utf-8")
                        if filename in {
                            "Bookmarks", "History", "Favicons", "Web Data", "Preferences",
                        }:
                            expected_sources.add(file_path)
                    cache_file = browser_profile / "Cache" / "Bookmarks"
                    cache_file.parent.mkdir()
                    cache_file.write_text("cache", encoding="utf-8")

            firefox_root = appdata / "Roaming" / "Mozilla" / "Firefox"
            firefox_profile = firefox_root / "Profiles" / "abc.default-release"
            firefox_profile.mkdir(parents=True)
            profiles_ini = firefox_root / "profiles.ini"
            profiles_ini.write_text("[Profile0]\nPath=Profiles/abc.default-release\n", encoding="utf-8")
            expected_sources.add(profiles_ini)
            for filename in (
                "places.sqlite", "favicons.sqlite", "formhistory.sqlite", "prefs.js",
                "logins.json", "key4.db",
            ):
                file_path = firefox_profile / filename
                file_path.write_text(filename, encoding="utf-8")
                if filename in {
                    "places.sqlite", "favicons.sqlite", "formhistory.sqlite", "prefs.js",
                }:
                    expected_sources.add(file_path)
            cache_file = firefox_profile / "Cache2" / "places.sqlite"
            cache_file.parent.mkdir()
            cache_file.write_text("cache", encoding="utf-8")

            engine = self._engine(source, profile, destination)
            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_browser_data(appdata, root / "package")
                engine.blocks = {"appdata": True}
                estimated_bytes = engine._estimate_copy_bytes()

            copied_sources = {
                Path(call.args[0]) / filename
                for call in robocopy.call_args_list
                for filename in call.kwargs["files"]
            }
            expected_bytes = sum(
                source_file.stat().st_size for source_file in expected_sources
            )

        self.assertEqual(copied_sources, expected_sources)
        self.assertEqual(estimated_bytes, expected_bytes)
        self.assertFalse(engine.failures)

    def test_browser_copy_warns_for_missing_and_locked_profile_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            appdata = profile / "AppData"
            chromium_profile = (
                appdata / "Local" / "Google" / "Chrome" / "User Data" / "Default"
            )
            chromium_profile.mkdir(parents=True)
            (chromium_profile / "Bookmarks").write_bytes(b"bookmarks")
            locked_file = chromium_profile / "History"
            locked_file.write_bytes(b"history")
            firefox_root = appdata / "Roaming" / "Mozilla" / "Firefox"
            firefox_profile = firefox_root / "Profiles" / "default"
            firefox_profile.mkdir(parents=True)
            (firefox_profile / "places.sqlite").write_bytes(b"places")
            messages = []
            engine = self._engine(
                source, profile, root / "output", messages.append,
            )
            real_lstat = os.lstat

            def deny_history(path, *args, **kwargs):
                if Path(path) == locked_file:
                    raise OSError(32, "sharing violation", str(path))
                return real_lstat(path, *args, **kwargs)

            with (
                patch("migration_app.engine.os.lstat", side_effect=deny_history),
                patch.object(engine, "_robocopy"),
            ):
                engine._copy_browser_data(appdata, root / "package")

        warning = "\n".join(messages)
        self.assertNotIn("archivo de perfil no encontrado", warning)
        self.assertFalse(engine.failures)

    def test_google_robocopy_excludes_cache_names_and_chrome_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            google = profile / "AppData" / "Local" / "Google"
            (google / "Chrome" / "User Data" / "Default").mkdir(parents=True)
            (google / "Update").mkdir()
            (google / "Update" / "GoogleUpdate.exe").write_bytes(b"update")
            engine = self._engine(source, profile, root / "output")

            class FinishedProcess:
                stdout = io.StringIO("")

                def poll(self):
                    return 0

                def wait(self, **_kwargs):
                    return 0

            with patch(
                "migration_app.engine.subprocess.Popen",
                return_value=FinishedProcess(),
            ) as popen:
                engine._copy_appdata()

            command = popen.call_args.args[0]
            xd_positions = [
                index for index, value in enumerate(command) if value == "/XD"
            ]
            google_exclusions = command[xd_positions[-1] + 1:]
            self.assertEqual(
                google_exclusions[:8],
                [
                    "Cache", "Code Cache", "GPUCache", "ShaderCache",
                    "GrShaderCache", "DawnCache", "Crashpad", "CacheStorage",
                ],
            )
            self.assertTrue(any(
                value.casefold().endswith(r"\google\chrome")
                for value in google_exclusions
            ))
            self.assertFalse(any("Downloads" in value for value in google_exclusions))

    def test_google_chrome_only_data_does_not_create_empty_google_destination(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            google = profile / "AppData" / "Local" / "Google"
            chromium_profile = google / "Chrome" / "User Data" / "Default"
            chromium_profile.mkdir(parents=True)
            (chromium_profile / "Bookmarks").write_bytes(b"bookmarks")
            engine = self._engine(source, profile, root / "output")

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_appdata()

            self.assertFalse(any(
                call.args[1] == root / "output" / "04_AppData" / "Alice" / "Local" / "Google"
                for call in robocopy.call_args_list
            ))
            self.assertTrue(any(
                call.args[1] == root / "output" / "04_AppData" / "Alice"
                / "Navegadores" / "Chrome" / "Default"
                and call.kwargs.get("files") == ["Bookmarks"]
                for call in robocopy.call_args_list
            ))

    def test_browser_copy_finds_profiles_below_nonstandard_chromium_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            appdata = profile / "AppData"
            profile_files = {
                Path("Local/Google/Chrome/Profile 1"): ("Bookmarks", "Preferences"),
                Path("Local/Microsoft/Edge/Custom Data/Default"): ("History",),
                Path("Local/BraveSoftware/Brave-Browser/Profile 2"): ("Favicons",),
            }
            expected_sources = set()
            expected_targets = set()
            for relative, filenames in profile_files.items():
                browser_profile = appdata / relative
                browser_profile.mkdir(parents=True)
                browser = (
                    "Chrome" if "Google" in relative.parts else
                    "Edge" if "Microsoft" in relative.parts else "Brave"
                )
                for filename in filenames:
                    source_file = browser_profile / filename
                    source_file.write_bytes(filename.encode("utf-8"))
                    expected_sources.add(source_file)
                    expected_targets.add(
                        root / "package" / "Navegadores" / browser
                        / browser_profile.name
                    )
            engine = self._engine(source, profile, root / "output")
            engine.blocks = {"appdata": True}

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_browser_data(appdata, root / "package")
                estimated_bytes = engine._estimate_copy_bytes()

            copied_sources = {
                Path(call.args[0]) / filename
                for call in robocopy.call_args_list
                for filename in call.kwargs.get("files", [])
            }
            copied_targets = {
                call.args[1] for call in robocopy.call_args_list
            }
            expected_bytes = sum(path.stat().st_size for path in expected_sources)

        self.assertEqual(copied_sources, expected_sources)
        self.assertEqual(copied_targets, expected_targets)
        self.assertEqual(estimated_bytes, expected_bytes)

    def test_browser_copy_reports_existing_root_without_recognized_profiles(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            appdata = profile / "AppData"
            chrome_root = appdata / "Local" / "Google" / "Chrome"
            (chrome_root / "Application").mkdir(parents=True)
            messages = []
            engine = self._engine(source, profile, root / "output", messages.append)

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_browser_data(appdata, root / "package")

        robocopy.assert_not_called()
        self.assertTrue(any(
            "no se encontraron perfiles Chromium compatibles" in message
            and str(chrome_root) in message
            for message in messages
        ))

    def test_appdata_discovery_skips_windows_browser_and_already_copied_folders(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "Users" / "Alice"
            appdata = profile / "AppData"
            for relative in (
                "Local/Acme/Editor",
                "Local/Microsoft/Office",
                "Local/Microsoft/Windows",
                "Local/Microsoft/Edge/User Data",
                "Local/Google/Chrome/User Data",
                "Local/Thunderbird",
                "Roaming/Contoso/Mail",
                "Roaming/Mozilla/Firefox/Profiles",
                "Local/Packages/SomeApp",
                "Local/Cache",
            ):
                (appdata / relative).mkdir(parents=True)

            folders = discover_appdata_folders(profile)

        self.assertEqual(
            folders,
            [
                r"Local\Acme",
                r"Local\Microsoft\Office",
                r"Roaming\Contoso",
            ],
        )

    def test_selected_appdata_folder_is_copied_with_safe_exclusions(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "Users" / "Alice"
            selected = profile / "AppData" / "Roaming" / "Contoso"
            selected.mkdir(parents=True)
            engine = self._engine(profile.anchor, profile, Path(temporary) / "package")
            engine.blocks = {
                "appdata": True,
                "appdata_extra": [r"Roaming\Contoso"],
            }

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_appdata()

        robocopy.assert_called_once()
        self.assertEqual(robocopy.call_args.args[0], selected)
        self.assertEqual(
            robocopy.call_args.args[1],
            Path(temporary) / "package" / "04_AppData" / "Alice"
            / "AppData_Adicional" / "Roaming" / "Contoso",
        )
        self.assertIn("Cache", robocopy.call_args.kwargs["exclude_dirs"])
        self.assertIn("Login Data*", robocopy.call_args.kwargs["exclude_files"])

    def test_unselected_appdata_folders_are_not_copied(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "Users" / "Alice"
            (profile / "AppData" / "Roaming" / "Contoso").mkdir(parents=True)
            engine = self._engine(profile.anchor, profile, Path(temporary) / "package")
            engine.blocks = {"appdata": True, "appdata_extra": []}

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_appdata()

        robocopy.assert_not_called()

    def test_outlook_appdata_is_grouped_under_outlook_package_section(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "Users" / "Alice"
            source_paths = (
                Path("Local/Microsoft/Outlook"),
                Path("Roaming/Microsoft/Signatures"),
                Path("Roaming/Microsoft/Firmas"),
            )
            for relative in source_paths:
                source = profile / "AppData" / relative
                source.mkdir(parents=True)
                (source / "data.dat").write_bytes(b"data")
            package = root / "package"
            engine = self._engine(root, profile, package)

            with patch.object(engine, "_robocopy") as robocopy:
                engine._copy_appdata()
                robocopy.assert_not_called()

                with patch.object(engine, "_export_outlook_registry_profiles"):
                    engine._copy_outlook({"perfiles_correo": {"outlook": []}})

        self.assertEqual(
            {call.args[1] for call in robocopy.call_args_list},
            {
                package / "05_Outlook_Certificados" / "Datos_Outlook" / relative
                for relative in source_paths
            },
        )

    def test_browser_scan_ignores_firefox_background_tasks_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            appdata = profile / "AppData"
            firefox = appdata / "Roaming" / "Mozilla" / "Firefox"
            background = firefox / "Background Tasks Profiles"
            background.mkdir(parents=True)
            (firefox / "profiles.ini").write_text(
                "[Profile0]\nPath=Background Tasks Profiles\n",
                encoding="utf-8",
            )
            (background / "places.sqlite").write_bytes(b"background")
            messages = []
            engine = self._engine(
                source, profile, root / "output", messages.append,
            )

            with patch.object(engine, "_robocopy"):
                engine._copy_browser_data(appdata, root / "package")

        warning = "\n".join(messages)
        self.assertNotIn(str(background), warning)
        self.assertNotIn("favicons.sqlite", warning)
        self.assertNotIn("formhistory.sqlite", warning)

    def test_program_scan_skips_reparse_root_without_blocking(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            programs = source / "Program Files"
            programs.mkdir(parents=True)
            profile = source / "Users" / "Alice"
            profile.mkdir(parents=True)
            messages = []
            engine = self._engine(
                source, profile, Path(temporary) / "output", messages.append,
            )

            with (
                patch("migration_app.engine._is_reparse_point", return_value=True),
                patch.object(engine, "_robocopy") as robocopy,
            ):
                engine._copy_programs()

            robocopy.assert_not_called()
            self.assertFalse(engine.failures)
            self.assertTrue(any("reanálisis" in message for message in messages))
            self.assertEqual(len(engine.tracer._issues), 1)

    def test_unreadable_program_folder_is_a_warning_not_a_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            folder = source / "Program Files" / "Example"
            folder.mkdir(parents=True)
            profile = source / "Users" / "Alice"
            profile.mkdir(parents=True)
            messages = []
            engine = self._engine(
                source, profile, Path(temporary) / "output", messages.append,
            )
            real_stat = os.stat

            def deny_folder(path, *args, **kwargs):
                if Path(path) == folder:
                    raise PermissionError(5, "Access is denied", str(path))
                return real_stat(path, *args, **kwargs)

            with (
                patch("migration_app.engine.os.stat", side_effect=deny_folder),
                patch.object(engine, "_robocopy") as robocopy,
            ):
                engine._copy_programs()

            robocopy.assert_not_called()
            self.assertFalse(engine.failures)
            self.assertTrue(any(message.startswith("AVISO:") for message in messages))

    def test_missing_outlook_registry_key_is_not_a_blocking_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "Users" / "Alice"
            profile.mkdir(parents=True)
            engine = self._engine(
                Path(temporary), profile, Path(temporary) / "output",
            )
            engine.offline = False
            messages = []
            engine.log = messages.append
            missing = SimpleNamespace(
                returncode=1,
                stdout="ERROR: The system was unable to find the specified registry key or value.",
                stderr="",
            )
            report = {
                "perfiles_correo": {
                    "outlook": [{"registro": r"Software\Microsoft\Office\16.0\Outlook\Profiles"}],
                },
            }

            with patch("migration_app.engine.subprocess.run", return_value=missing) as run:
                engine._copy_outlook(report)

            self.assertEqual(run.call_count, len(OUTLOOK_PROFILE_REGISTRY_PATHS))
            self.assertFalse(engine.failures)
            self.assertTrue(any(message.startswith("AVISO:") for message in messages))

    def test_outlook_export_falls_back_to_found_version_and_traces_registry_separately(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "Users" / "Alice"
            profile.mkdir(parents=True)
            pst_file = profile / "Documents" / "archive.pst"
            pst_file.parent.mkdir()
            pst_file.write_bytes(b"pst")
            messages = []
            engine = self._engine(root, profile, root / "output", messages.append)
            detected_key = r"Software\Microsoft\Office\16.0\Outlook\Profiles"
            alternate_key = r"Software\Microsoft\Office\14.0\Outlook\Profiles"
            queried_keys = []
            exported_keys = []

            def registry_command(command, **_kwargs):
                if command[1] == "query":
                    key = command[2].split("\\", 2)[2]
                    queried_keys.append(key)
                    return SimpleNamespace(
                        returncode=0 if key == alternate_key else 1,
                        stdout="" if key == alternate_key else
                        "ERROR: The system was unable to find the specified registry key or value.",
                        stderr="",
                    )
                exported_keys.append(command[2].split("\\", 2)[2])
                output = Path(command[3])
                output.write_bytes(
                    b"Windows Registry Editor Version 5.00\n"
                    + ("HKEY_USERS\\TraspasoOffline_" + str(os.getpid())).encode("utf-16le")
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            def copy_selected(source, destination, files=None, **_kwargs):
                Path(destination).mkdir(parents=True, exist_ok=True)
                for filename in files or []:
                    shutil.copy2(Path(source) / filename, Path(destination) / filename)

            report = {"perfiles_correo": {"outlook": [{"registro": detected_key}]}}
            with (
                patch("migration_app.engine.subprocess.run", side_effect=registry_command),
                patch(
                    "migration_app.engine.offline_hive",
                    return_value=self._mounted_test_hive(),
                ) as mount_hive,
                patch.object(engine, "_robocopy", side_effect=copy_selected) as robocopy,
            ):
                engine._copy_outlook(report)

            mount_hive.assert_called_once()
            self.assertIn(detected_key, queried_keys)
            self.assertIn(alternate_key, queried_keys)
            self.assertEqual(exported_keys, [alternate_key])
            self.assertTrue(
                (root / "output" / "05_Outlook_Certificados" / "Perfiles_Registro"
                 / "Outlook_14.reg").is_file()
            )
            robocopy.assert_called_once()
            self.assertEqual(
                robocopy.call_args.args[1],
                root / "output" / "05_Outlook_Certificados" / "Archivos_PST",
            )
            self.assertEqual(robocopy.call_args.kwargs["files"], ["archive.pst"])
            self.assertTrue(robocopy.call_args.kwargs["include_outlook_files"])
            trace = Path(engine.tracer.trace_path).read_text(encoding="utf-8")
            self.assertIn(
                "Clave de Registro exportada: HKU\\\\",
                trace,
            )
            self.assertIn(alternate_key.replace("\\", "\\\\"), trace)
            self.assertIn("Archivos PST seleccionados para copia mediante Robocopy: 1", trace)
            self.assertTrue(any("exportado del Registro" in message for message in messages))
            self.assertTrue(any("PST seleccionados para copia" in message for message in messages))

    def test_outlook_collection_finds_psts_across_source_disk_and_skips_cache_and_ost(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            documents = profile / "Documentos"
            outlook = profile / "AppData" / "Local" / "Microsoft" / "Outlook"
            cache = outlook / "Cache"
            documents.mkdir(parents=True)
            cache.mkdir(parents=True)
            (documents / "archive.pst").write_bytes(b"same pst")
            duplicate = documents / "Outlook Files" / "archive-copy.pst"
            duplicate.parent.mkdir()
            duplicate.write_bytes(b"same pst")
            appdata_pst = outlook / "mailbox.pst"
            appdata_pst.write_bytes(b"mailbox")
            microsoft_appdata_pst = (
                profile / "AppData" / "Local" / "Microsoft" / "Office" / "Outlook"
                / "Mailbox" / "mail.pst"
            )
            microsoft_appdata_pst.parent.mkdir(parents=True)
            microsoft_appdata_pst.write_bytes(b"microsoft appdata")
            (outlook / "cache.ost").write_bytes(b"ost cache")
            (cache / "cached.pst").write_bytes(b"cache pst")
            roaming_pst = (
                profile / "AppData" / "Roaming" / "Vendor" / "mail.pst"
            )
            roaming_pst.parent.mkdir(parents=True)
            roaming_pst.write_bytes(b"roaming pst")
            outside_profile_pst = source / "Archives" / "mailbox.pst"
            outside_profile_pst.parent.mkdir(parents=True)
            outside_profile_pst.write_bytes(b"outside profile")
            windows_pst = source / "Windows" / "Mail" / "system.pst"
            windows_pst.parent.mkdir(parents=True)
            windows_pst.write_bytes(b"system")
            program_files_pst = source / "Program Files" / "Vendor" / "mail.pst"
            program_files_pst.parent.mkdir(parents=True)
            program_files_pst.write_bytes(b"program")
            engine = self._engine(source, profile, root / "output")

            def copy_selected(
                source_dir, destination, files=None, exclude_files=None, **_kwargs,
            ):
                source_dir = Path(source_dir)
                selected = (
                    [source_dir / filename for filename in files]
                    if files is not None
                    else [
                        Path(current) / filename
                        for current, _, names in os.walk(source_dir)
                        for filename in names
                    ]
                )
                for source_file in selected:
                    if (
                        "*.ost" in (exclude_files or [])
                        and source_file.suffix.casefold() == ".ost"
                    ):
                        continue
                    destination_file = (
                        Path(destination) / source_file.relative_to(source_dir)
                    )
                    destination_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source_file, destination_file)

            with (
                patch.object(engine, "_export_outlook_registry_profiles"),
                patch.object(engine, "_robocopy", side_effect=copy_selected) as robocopy,
            ):
                engine._copy_outlook({"perfiles_correo": {"outlook": []}})

            pst_output = root / "output" / "05_Outlook_Certificados" / "Archivos_PST"
            copied_known_appdata_pst = (
                root / "output" / "05_Outlook_Certificados" / "Datos_Outlook"
                / "Local" / "Microsoft" / "Outlook" / "mailbox.pst"
            )
            self.assertEqual(copied_known_appdata_pst.read_bytes(), b"mailbox")
            self.assertEqual(
                (pst_output / "mailbox.pst").read_bytes(),
                b"outside profile",
            )

        pst_calls = [
            call for call in robocopy.call_args_list
            if call.kwargs.get("include_outlook_files") and "files" in call.kwargs
        ]
        copied_sources = {
            Path(call.args[0]) / filename
            for call in pst_calls
            for filename in call.kwargs["files"]
        }
        self.assertEqual(
            copied_sources,
            {
                documents / "archive.pst",
                microsoft_appdata_pst,
                roaming_pst,
                outside_profile_pst,
                program_files_pst,
            },
        )
        self.assertNotIn(appdata_pst, copied_sources)
        self.assertTrue(all(
            call.args[1] == pst_output or pst_output in call.args[1].parents
            for call in pst_calls
        ))

    def test_outlook_collection_and_size_estimate_exclude_defender_trees(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            pst = source / "Archives" / "kept.pst"
            pst.parent.mkdir(parents=True)
            pst.write_bytes(b"kept")
            protected_paths = (
                source / "ProgramData" / "Microsoft"
                / "Windows Defender Advanced Threat Protection",
                source / "Program Files" / "Windows Defender Advanced Threat Protection",
            )
            for protected in protected_paths:
                protected.mkdir(parents=True)
            engine = self._engine(source, profile, root / "output")
            real_walk = os.walk
            visited_paths = []

            def track_walk(path, **kwargs):
                for current, directories, filenames in real_walk(path, **kwargs):
                    visited_paths.append(Path(current))
                    yield current, directories, filenames

            with (
                patch.object(engine, "_export_outlook_registry_profiles"),
                patch.object(engine, "_robocopy") as robocopy,
                patch("migration_app.engine.os.walk", side_effect=track_walk),
            ):
                engine._copy_outlook({"perfiles_correo": {"outlook": []}})

        self.assertTrue(any(
            pst.name in call.kwargs.get("files", [])
            for call in robocopy.call_args_list
        ))
        for protected in protected_paths:
            self.assertFalse(any(
                protected == visited or protected in visited.parents
                for visited in visited_paths
            ))
            self.assertFalse(any(
                protected == call.args[0] or protected in call.args[0].parents
                for call in robocopy.call_args_list
            ))

    def test_outlook_size_estimate_includes_files_copied_from_outlook_data_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "D"
            profile = source / "Users" / "Alice"
            documents = profile / "Documents"
            outlook_cache = (
                profile / "AppData" / "Local" / "Microsoft" / "Outlook" / "Cache"
            )
            external = source / "Archive"
            documents.mkdir(parents=True)
            outlook_cache.mkdir(parents=True)
            external.mkdir()
            (documents / "mail.pst").write_bytes(b"12345")
            (external / "other.pst").write_bytes(b"1234567")
            (external / "cache.ost").write_bytes(b"not counted")
            (outlook_cache / "cached.pst").write_bytes(b"not counted")
            (outlook_cache / "mail.ost").write_bytes(b"ost-data")
            defender_pst = (
                source / "Program Files" / "Windows Defender Advanced Threat Protection"
                / "Classification" / "Configuration" / "internal.pst"
            )
            defender_pst.parent.mkdir(parents=True)
            defender_pst.write_bytes(b"not migrated")
            engine = self._engine(source, profile, root / "output")
            engine.blocks = {"outlook": True}

            engine.blocks = {"outlook": True, "profile": True}
            self.assertEqual(
                engine._estimate_copy_bytes(),
                12 + len(b"not counted") + len(b"ost-data"),
            )

    def test_outlook_collection_keeps_same_name_different_psts_and_deduplicates_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "Users" / "Alice"
            first = profile / "Documents" / "Mailbox" / "archive.pst"
            second = profile / "Documents" / "Old" / "archive.pst"
            identical = profile / "Documents" / "Backup" / "archive.pst"
            for path, content in (
                (first, b"mailbox one"),
                (second, b"mailbox two"),
                (identical, b"mailbox one"),
            ):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            engine = self._engine(root, profile, root / "output")

            def copy_selected(source, destination, files=None, **_kwargs):
                if files:
                    destination = Path(destination)
                    destination.mkdir(parents=True, exist_ok=True)
                    for filename in files:
                        (destination / filename).write_bytes(
                            (Path(source) / filename).read_bytes(),
                        )

            with (
                patch.object(engine, "_export_outlook_registry_profiles"),
                patch.object(engine, "_robocopy", side_effect=copy_selected),
            ):
                engine._copy_outlook({"perfiles_correo": {"outlook": []}})

            output = root / "output" / "05_Outlook_Certificados" / "Archivos_PST"
            files = sorted(output.glob("*.pst"))
            hashes = {
                hashlib.sha256(path.read_bytes()).hexdigest()
                for path in files
            }

        self.assertEqual(len(files), 2)
        self.assertEqual(
            hashes,
            {
                hashlib.sha256(b"mailbox one").hexdigest(),
                hashlib.sha256(b"mailbox two").hexdigest(),
            },
        )
        self.assertIn("archive.pst", {path.name for path in files})
        self.assertTrue(any(path.name.startswith("archive_") for path in files))

    def test_outlook_2007_registry_export_traces_detected_version_and_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "Users" / "Alice"
            profile.mkdir(parents=True)
            messages = []
            engine = self._engine(root, profile, root / "output", messages.append)
            engine.offline = False
            office_2007_key = r"Software\Microsoft\Office\12.0\Outlook\Profiles"
            exported = []

            def registry_command(command, **_kwargs):
                if command[1] == "query":
                    self.assertEqual(command[2], "HKCU\\" + office_2007_key)
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                exported.append(command[2])
                Path(command[3]).write_bytes(b"Windows Registry Editor Version 5.00\n")
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            report = {
                "perfiles_correo": {
                    "outlook": [{
                        "registro": office_2007_key,
                        "version_office": "12.0",
                        "version_office_nombre": "Office 2007",
                        "perfiles": [{
                            "nombre": "Outlook",
                            "ruta_registro": office_2007_key + r"\Outlook",
                            "version_office": "12.0",
                        }],
                    }],
                },
            }
            with (
                patch("migration_app.engine.subprocess.run", side_effect=registry_command),
                patch.object(engine, "_robocopy"),
            ):
                engine._copy_outlook(report)

            self.assertEqual(exported, ["HKCU\\" + office_2007_key])
            self.assertTrue(
                (root / "output" / "05_Outlook_Certificados" / "Perfiles_Registro"
                 / "Outlook_12.reg").is_file()
            )
            traces = [
                json.loads(line) for line in Path(engine.tracer.trace_path).read_text(
                    encoding="utf-8",
                ).splitlines()
            ]
            attempt = next(
                entry for entry in traces
                if entry.get("operation") == "outlook_registry_candidate"
                and entry.get("status") == "inicio"
            )
            self.assertIn("Office 2007 (12.0)", attempt["detail"])
            self.assertEqual(attempt["path"], "HKCU\\" + office_2007_key)
            self.assertTrue(any(
                "Office 2007" in message and "12.0" in message
                for message in messages
            ))

    def test_outlook_registry_access_denied_remains_a_blocking_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "Users" / "Alice"
            profile.mkdir(parents=True)
            engine = self._engine(
                Path(temporary), profile, Path(temporary) / "output",
            )
            engine.offline = False
            result = SimpleNamespace(
                returncode=5,
                stdout="",
                stderr="ERROR: Access is denied.",
            )
            report = {
                "perfiles_correo": {
                    "outlook": [{"registro": r"Software\Microsoft\Office\16.0\Outlook\Profiles"}],
                },
            }

            with patch("migration_app.engine.subprocess.run", return_value=result):
                engine._copy_outlook(report)

            self.assertEqual(len(engine.failures), 1)
            self.assertIn("no se pudo consultar", engine.failures[0]["causa"].casefold())
            self.assertEqual(
                len([issue for issue in engine.tracer.issues() if issue["estado"] == "error"]),
                1,
            )

    def test_outlook_offline_export_remounts_hive_and_tries_detected_profile_subkey(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "Users" / "Alice"
            profile.mkdir(parents=True)
            messages = []
            engine = self._engine(root, profile, root / "output", messages.append)
            detected_key = r"Software\Microsoft\Office\16.0\Outlook\Profiles"
            detected_profile_path = detected_key + r"\Personal"
            queried_paths = []

            def registry_command(command, **_kwargs):
                if command[1] == "query":
                    queried_paths.append(command[2])
                    is_profile_subkey = command[2].endswith("\\" + detected_profile_path)
                    return SimpleNamespace(
                        returncode=0 if is_profile_subkey else 1,
                        stdout="" if is_profile_subkey else
                        "ERROR: The system was unable to find the specified registry key or value.",
                        stderr="",
                    )
                Path(command[3]).write_bytes(
                    b"Windows Registry Editor Version 5.00\n"
                    + ("HKEY_USERS\\TraspasoOffline_" + str(os.getpid())).encode("utf-16le")
                )
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            report = {
                "perfiles_correo": {
                    "outlook": [{
                        "registro": detected_key,
                        "perfiles": [{
                            "nombre": "Personal",
                            "ruta_registro": detected_profile_path,
                            "cuentas_detectadas": [],
                        }],
                    }],
                },
            }
            with (
                patch("migration_app.engine.subprocess.run", side_effect=registry_command),
                patch(
                    "migration_app.engine.offline_hive",
                    return_value=self._mounted_test_hive(),
                ) as mount_hive,
            ):
                engine._copy_outlook(report)

            mount_hive.assert_called_once()
            expected_registry_path = (
                "HKU\\TraspasoOffline_{}\\{}".format(os.getpid(), detected_profile_path)
            )
            self.assertEqual(
                queried_paths,
                [
                    "HKU\\TraspasoOffline_{}\\{}".format(os.getpid(), detected_key),
                    expected_registry_path,
                ],
            )
            output = (
                root / "output" / "05_Outlook_Certificados" / "Perfiles_Registro"
                / "Outlook_16_Personal.reg"
            )
            self.assertTrue(output.is_file())
            traces = [
                json.loads(line) for line in Path(engine.tracer.trace_path).read_text(
                    encoding="utf-8",
                ).splitlines()
            ]
            attempts = [
                entry for entry in traces
                if (
                    entry.get("operation") == "outlook_registry_candidate"
                    and entry.get("status") != "inicio"
                )
            ]
            self.assertEqual(
                [(entry["path"], entry["status"]) for entry in attempts],
                [
                    (
                        "HKU\\TraspasoOffline_{}\\{}".format(os.getpid(), detected_key),
                        "aviso",
                    ),
                    (expected_registry_path, "ok"),
                ],
            )
            self.assertFalse(engine.failures)


if __name__ == "__main__":
    unittest.main()
