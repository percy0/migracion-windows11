import ctypes
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

from migration_app.engine import (
    MigrationEngine,
    is_locked_system_file,
    relaunch_as_admin,
    unlock_profile_folder,
    valid_profile_path,
)
from migration_app.reporting import (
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


class OfflineInventoryPermissionTests(unittest.TestCase):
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
        return MigrationEngine(
            source, profile, "Alice", destination, True, {},
            "", log or (lambda _message: None),
        )

    def test_root_copy_and_size_estimate_skip_old_migration_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "D"
            profile = source / "Users" / "Alice"
            old_package = source / "migracion_anterior"
            old_package.mkdir(parents=True)
            profile.mkdir(parents=True)
            (old_package / "large.bin").write_bytes(b"old-package")
            (source / "keep.txt").write_bytes(b"keep")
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
            with patch("migration_app.engine.subprocess.Popen", return_value=process):
                engine._robocopy(source, destination / "Documents")

            self.assertTrue(process.terminated)
            self.assertFalse(process.killed)
            self.assertTrue(process.stdout.closed)
            self.assertTrue(any("copy completed" in message for message in messages))
            self.assertFalse(engine.failures)
            self.assertTrue(any("cancelación" in message for message in messages))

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
            self.assertTrue(any(str(profile) in message and "3" in message for message in messages))
            self.assertFalse(engine.failures)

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

            run.assert_called_once()
            self.assertFalse(engine.failures)
            self.assertTrue(any(message.startswith("AVISO:") for message in messages))


if __name__ == "__main__":
    unittest.main()
