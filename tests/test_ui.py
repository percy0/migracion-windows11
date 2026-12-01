import asyncio
import threading
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from migration_app.ui import MigrationApp, run


def _mock_step_tracer():
    tracer = MagicMock()
    tracer.trace_path = Path("trace.jsonl")
    tracer.output_paths.return_value = {
        "traza_diagnostico": str(tracer.trace_path),
        "diagnostico_fallos": "DIAGNOSTICO_FALLOS.txt",
    }
    tracer.step.side_effect = lambda *args, **kwargs: nullcontext()
    tracer.begin_step.return_value = object()
    tracer.record_issue.return_value = {
        "causa_probable": "causa de prueba",
        "accion_sugerida": "acción de prueba",
    }
    return tracer


class StartupElevationTests(unittest.TestCase):
    def test_windows_admin_starts_flet_without_relaunching(self):
        tracer = _mock_step_tracer()
        with (
            patch("migration_app.ui.platform.system", return_value="Windows"),
            patch("migration_app.ui.is_admin", return_value=True) as is_admin,
            patch("migration_app.ui.relaunch_as_admin") as relaunch,
            patch("migration_app.ui.ft.run") as flet_run,
            patch("migration_app.ui.StepTracer", return_value=tracer),
        ):
            run()

        is_admin.assert_called_once_with()
        relaunch.assert_not_called()
        flet_run.assert_called_once()

    def test_successful_elevation_exits_original_process_before_flet(self):
        tracer = _mock_step_tracer()
        with (
            patch("migration_app.ui.platform.system", return_value="Windows"),
            patch("migration_app.ui.is_admin", return_value=False),
            patch("migration_app.ui.relaunch_as_admin", return_value=True) as relaunch,
            patch("migration_app.ui.ft.run") as flet_run,
            patch("migration_app.ui.StepTracer", return_value=tracer),
        ):
            run()

        relaunch.assert_called_once_with()
        flet_run.assert_not_called()

    def test_failed_or_cancelled_elevation_starts_flet_without_retry(self):
        tracer = _mock_step_tracer()
        with (
            patch("migration_app.ui.platform.system", return_value="Windows"),
            patch("migration_app.ui.is_admin", return_value=False),
            patch("migration_app.ui.relaunch_as_admin", return_value=False) as relaunch,
            patch("migration_app.ui.ft.run") as flet_run,
            patch("migration_app.ui.StepTracer", return_value=tracer),
        ):
            run()

        relaunch.assert_called_once_with()
        flet_run.assert_called_once()

    def test_non_windows_starts_flet_without_elevation_checks(self):
        tracer = _mock_step_tracer()
        with (
            patch("migration_app.ui.platform.system", return_value="Linux"),
            patch("migration_app.ui.is_admin") as is_admin,
            patch("migration_app.ui.relaunch_as_admin") as relaunch,
            patch("migration_app.ui.ft.run") as flet_run,
            patch("migration_app.ui.StepTracer", return_value=tracer),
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
        app.action = "backup"
        with (
            patch.object(MigrationApp, "_update_undo_availability"),
            patch.object(MigrationApp, "_update_export_availability"),
        ):
            app._update_method_controls()
        self.assertEqual(app.docking_destination_field.label, "El paquete se guardará en")
        self.assertIn("raíz", app.docking_destination_field.hint_text)

    def test_intermediate_discovery_handles_long_paths_and_winerror_three(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "Migracion_Anterior"
            scripts = package / "06_Scripts_Windows11"
            scripts.mkdir(parents=True)
            (scripts / "Restaurar_Windows11.ps1").touch()
            (scripts / "restauracion_config.json").touch()
            app = MigrationApp.__new__(MigrationApp)
            app._log = Mock()

            with patch(
                "migration_app.ui._windows_long_path",
                side_effect=lambda path, force=False: str(path),
            ) as long_path:
                packages = app._discover_intermediate_packages(root)

            self.assertEqual(packages, [package])
            self.assertGreater(long_path.call_count, 0)

            app._log.reset_mock()
            with patch.object(
                Path,
                "iterdir",
                side_effect=OSError(3, "path not found", str(root)),
            ):
                self.assertEqual(app._discover_intermediate_packages(root), [])
            app._log.assert_called_once()
            self.assertIn(str(root), app._log.call_args.args[0])
            self.assertIn("3", app._log.call_args.args[0])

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
            app.tracer = Mock()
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
        app.tracer = _mock_step_tracer()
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


class ActivityLogTests(unittest.TestCase):
    def test_activity_log_appends_and_keeps_only_recent_lines(self):
        app = MigrationApp.__new__(MigrationApp)
        app.log_text = SimpleNamespace(value="El registro de actividad y el resumen final aparecerán aquí.")
        app.page = SimpleNamespace(update=Mock())

        asyncio.run(app._append_log("Primera actividad"))
        self.assertEqual(app.log_text.value, "Primera actividad")

        app.log_text.value = "\n".join("línea {}".format(i) for i in range(250))
        asyncio.run(app._append_log("actividad reciente"))

        lines = app.log_text.value.splitlines()
        self.assertEqual(len(lines), 250)
        self.assertEqual(lines[-1], "actividad reciente")
        self.assertEqual(lines[0], "línea 1")
        self.assertEqual(app.page.update.call_count, 2)

    def test_activity_log_batches_burst_updates(self):
        app = MigrationApp.__new__(MigrationApp)
        app.log_text = SimpleNamespace(value="")
        app.page = SimpleNamespace(update=Mock())

        async def append_burst():
            await asyncio.gather(
                app._append_log("Primera"),
                app._append_log("Segunda"),
                app._append_log("Tercera"),
            )

        asyncio.run(append_burst())

        self.assertEqual(app.log_text.value, "Primera\nSegunda\nTercera")
        app.page.update.assert_called_once()
