import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, patch

from migration_app.engine import (
    MigrationEngine,
    is_locked_system_file,
    unlock_profile_folder,
    valid_profile_path,
)
from migration_app.reporting import (
    _offline_certificate_files,
    _offline_os_and_system,
    _thunderbird_profiles,
)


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

            unlock.assert_called_once_with(profile, engine.log)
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

            with patch("migration_app.engine.subprocess.run", side_effect=successful_command):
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


if __name__ == "__main__":
    unittest.main()
