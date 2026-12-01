import asyncio
import threading
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from migration_app.ui import MigrationApp, run


class StartupElevationTests(unittest.TestCase):
    def test_windows_admin_starts_flet_without_relaunching(self):
        with (
            patch("migration_app.ui.platform.system", return_value="Windows"),
            patch("migration_app.ui.is_admin", return_value=True) as is_admin,
            patch("migration_app.ui.relaunch_as_admin") as relaunch,
            patch("migration_app.ui.ft.run") as flet_run,
        ):
            run()

        is_admin.assert_called_once_with()
        relaunch.assert_not_called()
        flet_run.assert_called_once()

    def test_successful_elevation_exits_original_process_before_flet(self):
        with (
            patch("migration_app.ui.platform.system", return_value="Windows"),
            patch("migration_app.ui.is_admin", return_value=False),
            patch("migration_app.ui.relaunch_as_admin", return_value=True) as relaunch,
            patch("migration_app.ui.ft.run") as flet_run,
        ):
            run()

        relaunch.assert_called_once_with()
        flet_run.assert_not_called()

    def test_failed_or_cancelled_elevation_starts_flet_without_retry(self):
        with (
            patch("migration_app.ui.platform.system", return_value="Windows"),
            patch("migration_app.ui.is_admin", return_value=False),
            patch("migration_app.ui.relaunch_as_admin", return_value=False) as relaunch,
            patch("migration_app.ui.ft.run") as flet_run,
        ):
            run()

        relaunch.assert_called_once_with()
        flet_run.assert_called_once()

    def test_non_windows_starts_flet_without_elevation_checks(self):
        with (
            patch("migration_app.ui.platform.system", return_value="Linux"),
            patch("migration_app.ui.is_admin") as is_admin,
            patch("migration_app.ui.relaunch_as_admin") as relaunch,
            patch("migration_app.ui.ft.run") as flet_run,
        ):
            run()

        is_admin.assert_not_called()
        relaunch.assert_not_called()
        flet_run.assert_called_once()


class DockingRestoreTests(unittest.TestCase):
    def test_docking_enables_action_and_restore_confirmation(self):
        app = MigrationApp.__new__(MigrationApp)
        app.method = "docking"
        app.action = "restore"
        app.running = False
        app.cancel_event = threading.Event()
        app._active_operation = None
        app.action_card = SimpleNamespace(visible=False)
        app.docking_card = SimpleNamespace(visible=False)
        app.intermediate_card = SimpleNamespace(visible=True)
        app.network_card = SimpleNamespace(visible=True)
        app.docking_destination_field = SimpleNamespace(label="", hint_text="")
        app.intermediate_output_section = SimpleNamespace(visible=True)
        app.intermediate_restore_section = SimpleNamespace(visible=True)
        app.auto_exchange_folder = SimpleNamespace(visible=True)
        app.network_path_field = SimpleNamespace(label="")
        app.network_discovery_button = SimpleNamespace(visible=True)
        app.network_share_dropdown = SimpleNamespace(visible=True, options=[])
        app.network_discovery_status = SimpleNamespace(visible=True, value="")
        app.network_source_text = SimpleNamespace(visible=True)
        app.backup_options = SimpleNamespace(visible=True)
        app.browser_options_card = SimpleNamespace(visible=True)
        app.restore_card = SimpleNamespace(visible=False)
        app.restore_confirmation = SimpleNamespace(value=True)
        app.start_button = SimpleNamespace(disabled=True, content="", icon=None)
        app.cancel_button = SimpleNamespace(visible=True, disabled=False)

        with (
            patch.object(MigrationApp, "_update_undo_availability"),
            patch.object(MigrationApp, "_update_export_availability"),
        ):
            app._update_method_controls()

        self.assertTrue(app.action_card.visible)
        self.assertTrue(app.docking_card.visible)
        self.assertTrue(app.restore_card.visible)
        self.assertTrue(app.restore_confirmation.value)
        self.assertFalse(app.backup_options.visible)
        self.assertEqual(app.docking_destination_field.label, "Carpeta del paquete para restaurar")

        app.action_dropdown = SimpleNamespace(options=[])
        app._set_action_options()
        self.assertEqual(
            [option.text for option in app.action_dropdown.options],
            ["Extraer datos", "Restaurar datos"],
        )

    def test_docking_restore_uses_selected_package_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "package"
            scripts = package / "06_Scripts_Windows11"
            scripts.mkdir(parents=True)
            (scripts / "Restaurar_Windows11.ps1").touch()
            (scripts / "restauracion_config.json").touch()
            target_profile = Path(temporary) / "target-profile"
            app = MigrationApp.__new__(MigrationApp)
            app.method = "docking"
            app.docking_destination_field = SimpleNamespace(value=str(package))
            app.restore_confirmation = SimpleNamespace(value=True)
            app._restore_target_profile = Mock(return_value=target_profile)
            app._begin = Mock()
            app._restore_worker = Mock()
            app._show_error = Mock()
            app.open_password_manager = SimpleNamespace(value=False)
            app.page = SimpleNamespace(run_thread=Mock())

            app._start_restore()

            app.page.run_thread.assert_called_once()
            args = app.page.run_thread.call_args.args
            self.assertEqual(args[0], app._restore_worker)
            self.assertEqual(args[1], package)
            self.assertEqual(args[2], target_profile)
            app._show_error.assert_not_called()


class ExitConfirmationTests(unittest.TestCase):
    def test_confirming_exit_closes_the_window(self):
        closed = False
        dialog_popped = False
        events = []

        async def close_window():
            nonlocal closed
            events.append("close")
            closed = True

        def pop_dialog():
            nonlocal dialog_popped
            dialog_popped = True

        def update_window(window):
            events.append(("update", window))

        app = MigrationApp.__new__(MigrationApp)
        app._exit_confirmation_open = True
        window = SimpleNamespace(prevent_close=True, close=close_window)
        app.page = SimpleNamespace(
            pop_dialog=pop_dialog,
            update=update_window,
            window=window,
        )

        asyncio.run(app._close_application(None))

        self.assertFalse(app._exit_confirmation_open)
        self.assertTrue(dialog_popped)
        self.assertFalse(app.page.window.prevent_close)
        self.assertTrue(closed)
        self.assertEqual(events, [("update", window), "close"])
