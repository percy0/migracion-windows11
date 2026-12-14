import asyncio
import io
import json
import subprocess
import threading
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from migration_app.ui import MigrationApp, run
from migration_app.support_scripts import RESTORE_PS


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


class LiveProgressTests(unittest.TestCase):
    def test_worker_progress_is_dispatched_to_ui_event_loop_and_updates_controls(self):
        app = MigrationApp.__new__(MigrationApp)
        app.page = SimpleNamespace(run_task=Mock())
        app._ui_loop = asyncio.new_event_loop()
        app.running = True
        app._pending_progress_updates = {}
        app._pending_progress_lock = threading.Lock()
        app._progress_flush_scheduled = False
        app.status_text = SimpleNamespace(value="")
        app.progress = SimpleNamespace(value=None)
        app.transfer_time_text = SimpleNamespace(value="", visible=True)
        app._operation_started_at = None
        app._estimated_total_seconds = None
        app._remaining_at_update = None
        app._remaining_updated_at = None
        app._elapsed_at_update = None
        app.page.update = Mock()

        def report_progress():
            app._step_progress("Copiando bloque: Perfil…", 0.6)
            app._step_progress("Copiando documentos…", 0.7)
            app._transfer_progress(5, 20)

        worker = threading.Thread(target=report_progress)
        try:
            worker.start()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            app._ui_loop.run_until_complete(asyncio.sleep(0))

            self.assertEqual(app.status_text.value, "Copiando documentos…")
            self.assertEqual(app.progress.value, 0.7)
            self.assertEqual(app._elapsed_at_update, 5)
            app.page.update.assert_called_once_with()
            app.page.run_task.assert_not_called()
        finally:
            app._ui_loop.close()

    def test_timer_shows_global_elapsed_total_and_remaining_estimate(self):
        app = MigrationApp.__new__(MigrationApp)
        app._operation_started_at = 100
        app._estimated_total_seconds = 200
        app._elapsed_at_update = 50
        app._remaining_at_update = 150
        app._remaining_updated_at = 110
        app.progress = SimpleNamespace(value=None)
        app.transfer_time_text = SimpleNamespace(value="")
        app.page = SimpleNamespace(update=Mock())

        with patch("migration_app.ui.time.monotonic", return_value=120):
            app._render_progress_clock(update=False)

        self.assertIn("Duración total aprox.: 2 min 40 s", app.transfer_time_text.value)
        self.assertIn("transcurrido: 20 s", app.transfer_time_text.value)
        self.assertIn("restante aprox.: 2 min 20 s", app.transfer_time_text.value)
        self.assertAlmostEqual(app.progress.value, 0.3)

    def test_starting_work_reveals_fixed_progress_panel(self):
        app = MigrationApp.__new__(MigrationApp)
        app._progress_clock_id = 0
        app.cancel_event = threading.Event()
        app.running = False
        app.start_button = SimpleNamespace(disabled=False)
        app.cancel_button = SimpleNamespace(visible=False, disabled=True)
        app.undo_button = SimpleNamespace(disabled=False)
        app.progress_region = SimpleNamespace(visible=False)
        app.progress_card = SimpleNamespace(visible=False)
        app.progress = SimpleNamespace(visible=False, value=0)
        app.transfer_time_text = SimpleNamespace(visible=True)
        app.status_text = SimpleNamespace(value="")
        app.page = SimpleNamespace(update=Mock(), run_task=Mock())
        app._log = Mock()

        app._begin("Preparando...")

        self.assertTrue(app.progress_region.visible)
        self.assertTrue(app.progress_card.visible)
        self.assertTrue(app.progress.visible)
        self.assertIsNone(app.progress.value)
        self.assertEqual(app.status_text.value, "Preparando...")
        app.page.run_task.assert_called_once_with(app._progress_clock, 1)


class StandaloneReportTests(unittest.TestCase):
    def test_report_action_uses_current_pc_and_selected_output_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = MigrationApp.__new__(MigrationApp)
            app.running = False
            app.report_source_group = SimpleNamespace(value="current")
            app.file_picker = SimpleNamespace(
                get_directory_path=self._directory_picker(temporary),
            )
            app.page = SimpleNamespace(pop_dialog=Mock(), run_thread=Mock())
            app.tracer = SimpleNamespace(clear_issues=Mock())
            app._begin = Mock()
            app._safe_path_component = MigrationApp._safe_path_component
            app._log = Mock()

            with (
                patch("migration_app.ui.current_profile", return_value=Path("C:/Users/Alice")),
                patch("migration_app.ui.current_user_name", return_value="Alice"),
                patch("migration_app.ui.platform.node", return_value="Equipo"),
                patch("migration_app.ui.time.strftime", return_value="20261214_120000"),
            ):
                asyncio.run(app._start_report_only())

        app.tracer.clear_issues.assert_called_once_with()
        app._begin.assert_called_once_with("Generando informe…")
        worker, source, profile, username, offline, report_dir = (
            app.page.run_thread.call_args.args
        )
        self.assertEqual(worker, app._report_worker)
        self.assertEqual(source, Path("C:/"))
        self.assertEqual(profile, Path("C:/Users/Alice"))
        self.assertEqual(username, "Alice")
        self.assertFalse(offline)
        self.assertEqual(
            report_dir,
            Path(temporary) / "Informe_Equipo_20261214_120000",
        )

    def test_report_action_uses_selected_offline_windows_profile(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = MigrationApp.__new__(MigrationApp)
            app.running = False
            app.report_source_group = SimpleNamespace(value="offline")
            app.report_drive_dropdown = SimpleNamespace(value="D:\\")
            app.report_profile_dropdown = SimpleNamespace(value="LegacyUser")
            app.file_picker = SimpleNamespace(
                get_directory_path=self._directory_picker(temporary),
            )
            app.page = SimpleNamespace(pop_dialog=Mock(), run_thread=Mock())
            app.tracer = SimpleNamespace(clear_issues=Mock())
            app._begin = Mock()
            app._safe_path_component = MigrationApp._safe_path_component
            app._log = Mock()
            profile_path = Path("D:/Users/LegacyUser")

            with (
                patch("migration_app.ui.valid_profile_path", return_value=profile_path) as valid,
                patch("migration_app.ui.platform.node", return_value="Equipo"),
                patch("migration_app.ui.time.strftime", return_value="20261214_120001"),
            ):
                asyncio.run(app._start_report_only())

        valid.assert_called_once_with(
            "D:\\", "LegacyUser", app._log, tracer=app.tracer,
        )
        worker, source, profile, username, offline, _report_dir = (
            app.page.run_thread.call_args.args
        )
        self.assertEqual(worker, app._report_worker)
        self.assertEqual(source, Path("D:\\"))
        self.assertEqual(profile, profile_path)
        self.assertEqual(username, "LegacyUser")
        self.assertTrue(offline)

    def test_report_worker_generates_report_without_executing_migration(self):
        app = MigrationApp.__new__(MigrationApp)
        app._log = Mock()
        app._transfer_progress = Mock()
        app._step_progress = Mock()
        app.cancel_event = threading.Event()
        app.tracer = SimpleNamespace(
            record_issue=Mock(),
            output_paths=Mock(return_value={}),
            write_diagnostics=Mock(),
        )
        app._finish = Mock()
        engine = Mock()
        report_dir = Path("C:/reports/standalone")

        with patch("migration_app.ui.MigrationEngine", return_value=engine):
            app._report_worker(
                Path("C:/"), Path("C:/Users/Alice"), "Alice",
                False, report_dir,
            )

        engine.generate_report_only.assert_called_once_with(report_dir)
        engine.execute.assert_not_called()
        app._finish.assert_called_once()
        self.assertEqual(
            app._finish.call_args.args[0]["operacion"],
            "report",
        )

    @staticmethod
    def _directory_picker(path):
        async def pick_directory(**_kwargs):
            return path
        return pick_directory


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
    def test_failed_or_cancelled_elevation_does_not_start_flet(self):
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
        flet_run.assert_not_called()
        tracer.record_issue.assert_called_once()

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


class SuggestedDestinationTests(unittest.TestCase):
    def test_intermediate_suggestion_is_rendered_before_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            existing = Path(temporary) / "Migracion_Anterior"
            existing.mkdir()
            suggested = Path(temporary) / "Migracion_Nueva"
            app = MigrationApp.__new__(MigrationApp)
            app.tracer = _mock_step_tracer()
            app.page = SimpleNamespace(update=Mock())
            app.method = "intermediate"
            app.intermediate_drive_dropdown = SimpleNamespace(value=temporary)
            app.intermediate_destination_field = SimpleNamespace(value=str(existing))
            app._intermediate_default_destination = str(existing)
            app._unique_package_directory = Mock(return_value=suggested)
            app._show_error = Mock()
            app._log = Mock()

            with (
                patch("migration_app.ui.current_profile", return_value=temporary),
                patch("migration_app.ui.current_user_name", return_value="Usuario"),
                patch(
                    "migration_app.ui.validate_destination",
                    side_effect=OSError("validación de prueba"),
                ),
            ):
                app._start_backup()

        self.assertEqual(app.intermediate_destination_field.value, str(suggested))
        app.page.update.assert_called_once_with()
        app._show_error.assert_called_once()

    def test_existing_docking_suggestion_is_replaced_before_destination_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            existing = Path(temporary) / "Migracion_Alice"
            existing.mkdir()
            suggested = Path(temporary) / "Migracion_Alice_2"
            profile = Path(temporary) / "Users" / "Alice"
            app = MigrationApp.__new__(MigrationApp)
            app.tracer = _mock_step_tracer()
            app.page = SimpleNamespace(update=Mock())
            app.method = "docking"
            app.docking_destination_field = SimpleNamespace(value=str(existing))
            app._docking_default_destination = str(existing)
            app.drive_dropdown = SimpleNamespace(value="D:\\")
            app.profile_dropdown = SimpleNamespace(value="Alice")
            app._unique_docking_destination = Mock(return_value=suggested)
            app._update_docking_destination_note = Mock()
            app._log = Mock()
            app._show_error = Mock()

            with (
                patch("migration_app.ui.valid_profile_path", return_value=profile),
                patch("migration_app.ui.is_admin", return_value=True),
                patch(
                    "migration_app.ui.validate_destination",
                    side_effect=OSError("validación de prueba"),
                ) as validate,
            ):
                app._start_backup()

        validate.assert_called_once_with(str(suggested))
        self.assertEqual(app.docking_destination_field.value, str(suggested))
        app.page.update.assert_called_once_with()

    def test_network_unique_folder_destination_is_shown_before_validation(self):
        destination = Path(r"\\servidor\traspasos\Migracion_PC_Usuario")
        app = MigrationApp.__new__(MigrationApp)
        app.tracer = _mock_step_tracer()
        app.page = SimpleNamespace(update=Mock())
        app.method = "network"
        app.action = "backup"
        app.network_path_field = SimpleNamespace(value=r"\\servidor\traspasos")
        app.network_path_note = SimpleNamespace(value="")
        app._unique_package_directory = Mock(return_value=destination)
        app._show_error = Mock()
        app._log = Mock()

        with (
            patch("migration_app.ui.current_profile", return_value=Path("C:/Users/Test")),
            patch("migration_app.ui.current_user_name", return_value="Usuario"),
            patch(
                "migration_app.ui.validate_destination",
                side_effect=OSError("validación de prueba"),
            ) as validate,
        ):
            app._start_backup()

            app._unique_package_directory.assert_called_once_with(r"\\servidor\traspasos")
        validate.assert_called_once_with(str(destination))
        self.assertIn(str(destination), app.network_path_note.value)
        app.page.update.assert_called_once_with()
        app._show_error.assert_called_once()


class AppDataSelectionTests(unittest.TestCase):
    def test_scan_populates_optional_folder_checkboxes(self):
        app = MigrationApp.__new__(MigrationApp)
        app.method = "network"
        app.action = "backup"
        app.page = SimpleNamespace(update=Mock())
        app.appdata_extra_folder_checks = {}
        app.appdata_extra_list = SimpleNamespace(controls=[])
        app.appdata_extra_status = SimpleNamespace(value="", color=None)

        with (
            patch("migration_app.ui.current_profile", return_value=Path("C:/Users/Alice")),
            patch(
                "migration_app.ui.discover_appdata_folders",
                return_value=[r"Local\Acme", r"Roaming\Contoso"],
            ),
        ):
            app._on_scan_appdata_folders(None)

        self.assertEqual(
            list(app.appdata_extra_folder_checks),
            [r"Local\Acme", r"Roaming\Contoso"],
        )
        self.assertTrue(all(
            not checkbox.value
            for checkbox in app.appdata_extra_folder_checks.values()
        ))
        self.assertIn("Marca", app.appdata_extra_status.value)

    def test_backup_passes_only_marked_appdata_folders_to_engine(self):
        app = MigrationApp.__new__(MigrationApp)
        app.tracer = _mock_step_tracer()
        app.method = "network"
        app.action = "backup"
        app.network_path_field = SimpleNamespace(value=r"\\server\share")
        app.network_path_note = SimpleNamespace(value="")
        app.block_checks = {
            "root": SimpleNamespace(value=True),
            "programs": SimpleNamespace(value=True),
            "profile": SimpleNamespace(value=True),
            "appdata": SimpleNamespace(value=True),
            "outlook": SimpleNamespace(value=True),
        }
        app.appdata_extra_folder_checks = {
            r"Local\Acme": SimpleNamespace(value=True),
            r"Roaming\Contoso": SimpleNamespace(value=False),
        }
        app.export_pfx = SimpleNamespace(value=False, visible=False)
        app._unique_package_directory = Mock(return_value=Path("C:/package"))
        app._update_network_destination_note = Mock()
        app._log = Mock()
        app._begin = Mock()
        app._show_error = Mock()
        app.page = SimpleNamespace(update=Mock(), run_thread=Mock())

        with (
            patch("migration_app.ui.current_profile", return_value=Path("C:/Users/Alice")),
            patch("migration_app.ui.current_user_name", return_value="Alice"),
            patch("migration_app.ui.validate_destination"),
        ):
            app._start_backup()

        self.assertEqual(
            app.page.run_thread.call_args.args[6]["appdata_extra"],
            [r"Local\Acme"],
        )
        app._show_error.assert_not_called()


class NetworkDiscoveryDispatchTests(unittest.TestCase):
    def test_network_worker_dispatches_completion_on_ui_loop(self):
        app = MigrationApp.__new__(MigrationApp)
        app._ui_loop = asyncio.new_event_loop()
        app.page = SimpleNamespace(run_task=Mock())
        result = SimpleNamespace(returncode=1, stderr="sin red", stdout="")

        try:
            with patch("migration_app.ui.subprocess.run", return_value=result):
                worker = threading.Thread(target=app._discover_network_worker)
                worker.start()
                worker.join(timeout=5)

            self.assertFalse(worker.is_alive())
            app.page.run_task.assert_not_called()
            app._ui_loop.run_until_complete(asyncio.sleep(0))
            callback, shares, errors = app.page.run_task.call_args.args
            self.assertEqual(callback, app._complete_network_discovery)
            self.assertEqual(shares, [])
            self.assertIn("sin red", errors[0])
        finally:
            app._ui_loop.close()


class NetworkPackageDetectionTests(unittest.TestCase):
    def test_single_discovered_share_is_selected_and_shows_unique_destination(self):
        app = MigrationApp.__new__(MigrationApp)
        app.action = "backup"
        app.method = "network"
        app.network_discovery_button = SimpleNamespace(disabled=True)
        app.network_share_dropdown = SimpleNamespace(options=[], value=None, visible=False)
        app.network_discovery_status = SimpleNamespace(value="", visible=False)
        app.network_path_field = SimpleNamespace(value="")
        app.network_path_note = SimpleNamespace(value="")
        app.network_package_dropdown = SimpleNamespace(options=[], value=None)
        app.network_package_status = SimpleNamespace(value="")
        app._migration_folder_name = Mock(return_value="Migracion_PC")
        app.page = SimpleNamespace(update=Mock(), run_thread=Mock())

        asyncio.run(app._complete_network_discovery([r"\\servidor\traspasos"], []))

        self.assertEqual(app.network_share_dropdown.value, r"\\servidor\traspasos")
        self.assertEqual(app.network_path_field.value, r"\\servidor\traspasos")
        self.assertIn(
            r"\\servidor\traspasos\Migracion_PC",
            app.network_path_note.value,
        )
        app.page.update.assert_called_once_with()

    def test_selected_share_detects_and_uses_its_unique_package(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "share"
            package = root / "Migracion_PC"
            scripts = package / "06_Scripts_Windows11"
            scripts.mkdir(parents=True)
            (scripts / "Restaurar_Windows11.ps1").write_text("script", encoding="utf-8")
            (scripts / "restauracion_config.json").write_text("{}", encoding="utf-8")
            target_profile = Path(temporary) / "target"
            app = MigrationApp.__new__(MigrationApp)
            app.method = "network"
            app.action = "restore"
            app.network_path_field = SimpleNamespace(value=str(root))
            app.network_package_dropdown = SimpleNamespace(
                options=[],
                value=None,
                visible=False,
            )
            app.network_package_status = SimpleNamespace(value="", visible=False)
            app._log = Mock()
            app.restore_confirmation = SimpleNamespace(value=True)
            app._restore_target_profile = Mock(return_value=target_profile)
            app._begin = Mock()
            app._show_error = Mock()
            app.tracer = _mock_step_tracer()
            app.page = SimpleNamespace(run_thread=Mock(), update=Mock())

            app._on_network_share_select(
                SimpleNamespace(control=SimpleNamespace(value=str(root)))
            )
            app.page.run_thread.assert_called_once_with(
                app._network_package_discovery_worker,
                str(root),
            )
            asyncio.run(app._complete_network_package_discovery(
                str(root),
                [package],
                "",
            ))
            app._start_restore()

        self.assertEqual(app.network_package_dropdown.value, str(package))
        self.assertEqual(app.page.run_thread.call_args.args[1], package)
        app._show_error.assert_not_called()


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
        app.docking_source_section = SimpleNamespace(visible=True)
        app.docking_restore_section = SimpleNamespace(visible=False)
        app.intermediate_card = SimpleNamespace(visible=True)
        app.network_card = SimpleNamespace(visible=True)
        app.docking_destination_field = SimpleNamespace(label="", hint_text="")
        app.intermediate_output_section = SimpleNamespace(visible=True)
        app.intermediate_restore_section = SimpleNamespace(visible=True)
        app.network_path_field = SimpleNamespace(label="")
        app.network_discovery_button = SimpleNamespace(visible=True)
        app.network_share_dropdown = SimpleNamespace(visible=True, options=[])
        app.network_discovery_status = SimpleNamespace(visible=True, value="")
        app.network_package_dropdown = SimpleNamespace(visible=True, options=[])
        app.network_package_status = SimpleNamespace(visible=True, value="")
        app.network_source_text = SimpleNamespace(visible=True)
        app.backup_options = SimpleNamespace(visible=True)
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
        self.assertFalse(app.docking_source_section.visible)
        self.assertTrue(app.docking_restore_section.visible)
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
        self.assertTrue(app.docking_source_section.visible)
        self.assertFalse(app.docking_restore_section.visible)
        for method in ("docking", "intermediate", "network"):
            app.method = method
            app.action = "restore"
            with (
                patch.object(MigrationApp, "_update_undo_availability"),
                patch.object(MigrationApp, "_update_export_availability"),
            ):
                app._update_method_controls()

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
            (scripts / "restauracion_config.json").write_text("{}", encoding="utf-8")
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
            app.page = SimpleNamespace(run_thread=Mock())

            with patch(
                "migration_app.ui.inspect_transfer_materials",
                return_value={
                    "documentos": [],
                    "importaciones_navegador": [],
                    "avisos": ["Miles de carpetas inaccesibles."],
                },
            ) as inspect_materials:
                app._start_restore()

            app.page.run_thread.assert_called_once()
            args = app.page.run_thread.call_args.args
            self.assertEqual(args[0], app._restore_worker)
            self.assertEqual(args[1], package)
            self.assertEqual(args[2], target_profile)
            self.assertEqual(args[3], app._active_transaction["id"])
            self.assertEqual(len(args), 4)
            inspect_materials.assert_not_called()
            app._show_error.assert_not_called()

    def test_restore_starts_while_browser_profiles_are_open(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "package"
            scripts = package / "06_Scripts_Windows11"
            scripts.mkdir(parents=True)
            (scripts / "Restaurar_Windows11.ps1").write_text("script", encoding="utf-8")
            (scripts / "restauracion_config.json").write_text(
                json.dumps({"navegadores": {"Chrome": {"archivos": []}}}),
                encoding="utf-8",
            )
            app = MigrationApp.__new__(MigrationApp)
            app.method = "docking"
            app.docking_destination_field = SimpleNamespace(value=str(package))
            app.restore_confirmation = SimpleNamespace(value=True)
            app._restore_target_profile = Mock(return_value=Path(temporary) / "target")
            app._begin = Mock()
            app._show_error = Mock()
            app.tracer = Mock()
            app.page = SimpleNamespace(run_thread=Mock())

            app._start_restore()

        app._show_error.assert_not_called()
        app._begin.assert_called_once()
        app.page.run_thread.assert_called_once()

    def test_docking_restore_detects_a_unique_local_package(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "Migracion_Equipo_Usuario"
            scripts = package / "06_Scripts_Windows11"
            scripts.mkdir(parents=True)
            (scripts / "Restaurar_Windows11.ps1").touch()
            (scripts / "restauracion_config.json").touch()
            (root / "Migracion_sin_paquete").mkdir()

            app = MigrationApp.__new__(MigrationApp)
            app.action = "restore"
            app._docking_default_destination = ""
            app.docking_destination_field = SimpleNamespace(value="")
            app.docking_package_dropdown = SimpleNamespace(value=None, options=[])
            app.docking_package_status = SimpleNamespace(value="")
            app.docking_destination_note = SimpleNamespace(value="")
            app._log = Mock()

            with patch.object(app, "_docking_package_search_root", return_value=root):
                app._refresh_docking_packages()

            self.assertEqual(app.docking_destination_field.value, str(package))
            self.assertEqual(app.docking_package_dropdown.value, str(package))
            self.assertEqual(len(app.docking_package_dropdown.options), 1)
            self.assertIn("automáticamente", app.docking_package_status.value)

    def test_docking_restore_does_not_guess_when_multiple_local_packages_exist(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("Migracion_Uno", "Migracion_Dos"):
                scripts = root / name / "06_Scripts_Windows11"
                scripts.mkdir(parents=True)
                (scripts / "Restaurar_Windows11.ps1").touch()
                (scripts / "restauracion_config.json").touch()

            app = MigrationApp.__new__(MigrationApp)
            app.action = "restore"
            app._docking_default_destination = ""
            app.docking_destination_field = SimpleNamespace(value="")
            app.docking_package_dropdown = SimpleNamespace(value=None, options=[])
            app.docking_package_status = SimpleNamespace(value="")
            app.docking_destination_note = SimpleNamespace(value="")
            app._log = Mock()

            with patch.object(app, "_docking_package_search_root", return_value=root):
                app._refresh_docking_packages()

            self.assertIsNone(app.docking_package_dropdown.value)
            self.assertEqual(app.docking_destination_field.value, "")
            self.assertEqual(len(app.docking_package_dropdown.options), 2)
            self.assertIn("2 paquetes", app.docking_package_status.value)

    def test_selecting_docking_restore_refreshes_local_package_list(self):
        app = MigrationApp.__new__(MigrationApp)
        app.method = "docking"
        app.action = "backup"
        app.restore_confirmation = SimpleNamespace(value=True)
        app._update_method_controls = Mock()
        app._refresh_docking_packages = Mock()
        app._update_docking_destination_note = Mock()
        app.page = SimpleNamespace(update=Mock())
        event = SimpleNamespace(control=SimpleNamespace(value="restore"))

        app._on_action_change(event)

        app._refresh_docking_packages.assert_called_once_with()
        app._update_docking_destination_note.assert_not_called()
        self.assertFalse(app.restore_confirmation.value)


class RetrySummaryTests(unittest.TestCase):
    def test_browser_force_close_dialog_requires_an_explicit_choice(self):
        for action_index, expected in ((0, False), (1, True)):
            app = MigrationApp.__new__(MigrationApp)
            app.page = SimpleNamespace(show_dialog=Mock(), pop_dialog=Mock())
            response_ready = threading.Event()
            response = {"force_close": False}

            asyncio.run(app._show_browser_force_close_dialog(
                "chrome, msedge",
                response,
                response_ready,
            ))

            dialog = app.page.show_dialog.call_args.args[0]
            self.assertIn("datos no guardados", dialog.content.value)
            self.assertIn("Google Chrome, Microsoft Edge", dialog.content.value)
            dialog.actions[action_index].on_click(None)

            self.assertTrue(response_ready.is_set())
            self.assertEqual(response["force_close"], expected)
            app.page.pop_dialog.assert_called_once()

    def test_retry_activates_only_failed_blocks_and_carries_previous_summary(self):
        app = MigrationApp.__new__(MigrationApp)
        app.page = SimpleNamespace(pop_dialog=Mock())
        app.action = "backup"
        app.block_checks = {
            "root": SimpleNamespace(value=True),
            "profile": SimpleNamespace(value=False),
            "appdata": SimpleNamespace(value=True),
        }
        app._start_backup = Mock()
        summary = {
            "bloques": [
                {"clave": "root", "estado": "Completado"},
                {"clave": "profile", "estado": "Fallido"},
            ],
        }

        app._retry_failed(summary)

        self.assertEqual(
            {key for key, control in app.block_checks.items() if control.value},
            {"profile"},
        )
        app._start_backup.assert_called_once_with(previous_summary=summary)

    def test_retry_summary_preserves_completed_blocks_and_replaces_failed_results(self):
        previous = {
            "estado": "Fallido",
            "bloques": [
                {"clave": "root", "bloque": "Raíz", "estado": "Completado", "detalle": "ya copiado"},
                {"clave": "profile", "bloque": "Perfil", "estado": "Fallido", "detalle": "error anterior"},
                {"clave": "appdata", "bloque": "AppData", "estado": "Fallido", "detalle": "error anterior 2"},
            ],
            "fallos": [
                {"bloque": "Perfil", "causa": "error anterior"},
                {"bloque": "AppData", "causa": "error anterior 2"},
            ],
            "avisos": ["aviso anterior"],
        }
        current = {
            "estado": "Fallido",
            "bloques": [
                {"clave": "root", "bloque": "Raíz", "estado": "Omitido", "detalle": "no repetido"},
                {"clave": "profile", "bloque": "Perfil", "estado": "Completado", "detalle": "reintento correcto"},
                {"clave": "appdata", "bloque": "AppData", "estado": "Fallido", "detalle": "sigue fallando"},
            ],
            "fallos": [{"bloque": "AppData", "causa": "error nuevo"}],
            "avisos": ["aviso nuevo"],
        }

        merged = MigrationApp._merge_retry_summary(previous, current)

        blocks = {block["clave"]: block for block in merged["bloques"]}
        self.assertEqual(blocks["root"]["estado"], "Completado")
        self.assertEqual(blocks["root"]["detalle"], "ya copiado")
        self.assertEqual(blocks["profile"]["detalle"], "reintento correcto")
        self.assertEqual(blocks["appdata"]["estado"], "Fallido")
        self.assertEqual(merged["fallos"], [{"bloque": "AppData", "causa": "error nuevo"}])
        self.assertEqual(merged["estado"], "Fallido")
        self.assertEqual(merged["avisos"], ["aviso anterior", "aviso nuevo"])

    def test_backup_worker_persists_merged_retry_summary(self):
        with tempfile.TemporaryDirectory() as temporary:
            engine = MagicMock()
            engine.execute.return_value = {
                "estado": "Completado",
                "bloques": [
                    {"clave": "root", "bloque": "Raíz", "estado": "Omitido"},
                    {"clave": "profile", "bloque": "Perfil", "estado": "Completado"},
                ],
                "fallos": [],
                "avisos": [],
            }
            engine.tracer.report_dir = Path(temporary)
            app = MigrationApp.__new__(MigrationApp)
            app.cancel_event = threading.Event()
            app.tracer = SimpleNamespace(output_paths=lambda: {})
            app._log = Mock()
            app._transfer_progress = Mock()
            app._finish = Mock()
            previous = {
                "bloques": [
                    {"clave": "root", "bloque": "Raíz", "estado": "Completado"},
                    {"clave": "profile", "bloque": "Perfil", "estado": "Fallido"},
                ],
                "fallos": [{"bloque": "Perfil", "causa": "anterior"}],
                "avisos": [],
            }

            with patch("migration_app.ui.MigrationEngine", return_value=engine):
                app._backup_worker(
                    Path("D:/"), Path("D:/Users/Alice"), "Alice",
                    Path(temporary), True, {"profile": True}, "", previous,
                )

        engine._write_summary.assert_called_once()
        persisted = engine._write_summary.call_args.args[0]
        self.assertEqual(persisted["estado"], "Completado")
        self.assertFalse(persisted["fallos"])
        self.assertEqual(persisted["bloques"][0]["estado"], "Completado")
        app._finish.assert_called_once_with(persisted)

    def test_restore_unload_warning_includes_mount_and_manual_command(self):
        self.assertIn("$registryHiveToUnload", RESTORE_PS)
        self.assertIn("reg.exe unload $registryHiveToUnload", RESTORE_PS)

    def test_restore_worker_passes_applied_and_pending_items_to_final_summary(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "target"
            transaction_id = "transaction"
            runtime = (
                target / "AppData" / "Local" / "MigracionWindows11"
                / "Transacciones" / transaction_id
            )
            runtime.mkdir(parents=True)
            (runtime / "estado.json").write_text(
                json.dumps({
                    "archivos_copiados": 4,
                    "pfx_encontrados": 1,
                    "aplicado": ["PFX importado en CurrentUser\\My."],
                    "pendiente": ["Importar passwords.csv en Chrome."],
                }),
                encoding="utf-8",
            )
            app = MigrationApp.__new__(MigrationApp)
            app.cancel_event = threading.Event()
            app._log = Mock()
            app._finish = Mock()
            app.tracer = SimpleNamespace(output_paths=lambda: {})
            app.page = SimpleNamespace(run_task=Mock())
            app._restore_transfer_materials = {
                "documentos": [{
                    "ruta": "CORREO.txt",
                    "contenido": "contraseña-privada-de-prueba",
                }],
                "importaciones_navegador": [],
                "avisos": [],
            }

            class CapturedInput(io.StringIO):
                def close(self):
                    self.captured = self.getvalue()
                    super().close()

            class FinishedProcess:
                def __init__(self):
                    self.stdout = io.StringIO(
                        "__TRASPASO_BROWSER_FORCE_CLOSE__:chrome, msedge\n"
                    )
                    self.stdin = CapturedInput()

                def poll(self):
                    return 0

                def wait(self):
                    return 0

            process = FinishedProcess()
            with (
                patch("migration_app.ui.subprocess.Popen", return_value=process) as popen,
                patch("migration_app.ui.current_profile", return_value=target),
                patch(
                    "migration_app.ui.inspect_transfer_materials",
                    return_value=app._restore_transfer_materials,
                ),
                patch.object(
                    app,
                    "_confirm_browser_process_termination",
                    return_value=True,
                ) as confirm_browser_close,
            ):
                app._restore_worker(
                    root / "package", target, transaction_id=transaction_id,
                )

        confirm_browser_close.assert_called_once_with("chrome, msedge")
        self.assertEqual(process.stdin.captured, "FORZAR\n")
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.PIPE)
        summary = app._finish.call_args.args[0]
        self.assertEqual(summary["aplicado"], ["PFX importado en CurrentUser\\My."])
        self.assertEqual(summary["pendiente"], ["Importar passwords.csv en Chrome."])
        self.assertTrue(any(
            "PFX" in item and "manualmente" in item
            for item in summary["avisos"]
        ))
        self.assertNotIn("contraseña-privada-de-prueba", json.dumps(summary))

    def test_restore_worker_joins_output_reader_with_timeout(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "target"
            target.mkdir()
            app = MigrationApp.__new__(MigrationApp)
            app.cancel_event = threading.Event()
            app._log = Mock()
            app._finish = Mock()
            app.tracer = SimpleNamespace(
                output_paths=lambda: {},
                delete_diagnostics=Mock(return_value=False),
            )
            process = SimpleNamespace(
                stdout=io.StringIO(""),
                poll=lambda: 0,
                wait=lambda: 0,
            )

            class FinishedQueue:
                def get(self, timeout=None):
                    return None

            class FinishedReader:
                def __init__(self):
                    self.join_timeout = None

                def start(self):
                    pass

                def join(self, timeout=None):
                    self.join_timeout = timeout

                def is_alive(self):
                    return False

            reader = FinishedReader()
            with (
                patch("migration_app.ui.subprocess.Popen", return_value=process),
                patch("migration_app.ui.current_profile", return_value=target),
                patch(
                    "migration_app.ui.inspect_transfer_materials",
                    return_value={
                        "documentos": [],
                        "importaciones_navegador": [],
                        "avisos": [],
                    },
                ),
                patch("migration_app.ui.queue.Queue", return_value=FinishedQueue()),
                patch("migration_app.ui.threading.Thread", return_value=reader),
            ):
                app._restore_worker(Path(temporary) / "package", target)

        self.assertEqual(reader.join_timeout, 5)

    def test_clean_restore_removes_package_and_local_transaction_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "target"
            package = root / "Migracion_Origen"
            scripts = package / "06_Scripts_Windows11"
            scripts.mkdir(parents=True)
            (scripts / "Restaurar_Windows11.ps1").write_text("script", encoding="utf-8")
            (scripts / "restauracion_config.json").write_text("{}", encoding="utf-8")
            (package / "datos.txt").write_text("dato", encoding="utf-8")
            transaction_id = "clean"
            runtime = (
                target / "AppData" / "Local" / "MigracionWindows11"
                / "Transacciones" / transaction_id
            )
            runtime.mkdir(parents=True)
            (runtime / "estado.json").write_text(
                json.dumps({"archivos_copiados": 1}),
                encoding="utf-8",
            )
            app = MigrationApp.__new__(MigrationApp)
            app.cancel_event = threading.Event()
            app._log = Mock()
            app._finish = Mock()
            app.tracer = SimpleNamespace(
                output_paths=lambda: {},
                delete_diagnostics=Mock(return_value=True),
            )

            class FinishedProcess:
                def poll(self):
                    return 0

                def wait(self):
                    return 0

            with (
                patch("migration_app.ui.subprocess.Popen", return_value=FinishedProcess()),
                patch("migration_app.ui.current_profile", return_value=target),
                patch(
                    "migration_app.ui.inspect_transfer_materials",
                    return_value={
                        "documentos": [],
                        "importaciones_navegador": [],
                        "avisos": [],
                    },
                ),
            ):
                app._restore_worker(
                    package, target, transaction_id=transaction_id,
                )

            summary = app._finish.call_args.args[0]
            self.assertEqual(summary["estado"], "Completado")
            self.assertFalse(package.exists())
            self.assertIn("se eliminó el paquete de origen", summary["bloques"][0]["detalle"])
            self.assertFalse(runtime.parent.exists())
            self.assertFalse(runtime.parent.parent.exists())
            app.tracer.delete_diagnostics.assert_called_once_with()

    def test_restore_worker_hides_console_streams_progress_and_reports_file_failures(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "target"
            package = root / "Migracion_ConAvisos"
            scripts = package / "06_Scripts_Windows11"
            scripts.mkdir(parents=True)
            (scripts / "Restaurar_Windows11.ps1").write_text("script", encoding="utf-8")
            (scripts / "restauracion_config.json").write_text("{}", encoding="utf-8")
            transaction_id = "streamed"
            runtime = (
                target / "AppData" / "Local" / "MigracionWindows11"
                / "Transacciones" / transaction_id
            )
            runtime.mkdir(parents=True)
            (runtime / "estado.json").write_text(
                json.dumps({
                    "archivos_copiados": 1,
                    "avisos_detalle": ["Hay aplicaciones abiertas."],
                    "fallos_detalle": [{
                        "ruta": str(target / "Documents" / "locked.docx"),
                        "causa": "No se pudo restaurar el archivo bloqueado.",
                    }],
                }),
                encoding="utf-8",
            )
            process = SimpleNamespace(
                stdout=io.StringIO(
                    "Restaurando perfil\nCopiado correctamente: documento.txt\n"
                ),
                poll=lambda: 0,
                wait=lambda: 0,
            )
            app = MigrationApp.__new__(MigrationApp)
            app.cancel_event = threading.Event()
            app._log = Mock()
            app._finish = Mock()
            app.tracer = SimpleNamespace(output_paths=lambda: {})
            app._restore_transfer_materials = {
                "documentos": [],
                "importaciones_navegador": [],
                "avisos": [],
            }

            with (
                patch("migration_app.ui.subprocess.Popen", return_value=process) as popen,
                patch("migration_app.ui.current_profile", return_value=target),
            ):
                app._restore_worker(
                    package, target, transaction_id=transaction_id,
                )

            self.assertTrue(package.exists())
            self.assertTrue(runtime.parent.exists())

        process_kwargs = popen.call_args.kwargs
        process_args = popen.call_args.args[0]
        self.assertEqual(process_kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)
        self.assertIs(process_kwargs["stdout"], subprocess.PIPE)
        self.assertIs(process_kwargs["stderr"], subprocess.STDOUT)
        self.assertIs(process_kwargs["stdin"], subprocess.PIPE)
        self.assertIn("-NonInteractive", process_args)
        self.assertIn("CopyAll", process_args)
        self.assertTrue(any(
            "Copiado correctamente" in call.args[0]
            for call in app._log.call_args_list
        ))
        summary = app._finish.call_args.args[0]
        self.assertEqual(summary["estado"], "Completado con avisos")
        self.assertEqual(
            summary["fallos"][0]["ruta"],
            str(target / "Documents" / "locked.docx"),
        )
        self.assertIn("Hay aplicaciones abiertas.", summary["avisos"])

    def test_restore_worker_reports_windows_control_c_exit_as_interrupted(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "target"
            transaction_id = "interrupted"
            runtime = (
                target / "AppData" / "Local" / "MigracionWindows11"
                / "Transacciones" / transaction_id
            )
            runtime.mkdir(parents=True)
            (runtime / "estado.json").write_text(
                json.dumps({"archivos_copiados": 2}),
                encoding="utf-8",
            )
            app = MigrationApp.__new__(MigrationApp)
            app.cancel_event = threading.Event()
            app._log = Mock()
            app._finish = Mock()
            app.tracer = SimpleNamespace(output_paths=lambda: {})
            app._restore_transfer_materials = {
                "documentos": [],
                "importaciones_navegador": [],
                "avisos": [],
            }

            class InterruptedProcess:
                def poll(self):
                    return 3221225786

                def wait(self):
                    return 3221225786

            with (
                patch("migration_app.ui.subprocess.Popen", return_value=InterruptedProcess()),
                patch("migration_app.ui.current_profile", return_value=target),
            ):
                app._restore_worker(
                    root / "package", target, transaction_id=transaction_id,
                )

        summary = app._finish.call_args.args[0]
        self.assertEqual(summary["estado"], "Interrumpido")
        self.assertFalse(summary["fallos"])
        self.assertIn("PowerShell se interrumpió", summary["bloques"][0]["detalle"])
        self.assertTrue(any("3221225786" in item for item in summary["avisos"]))

    def test_restore_worker_requests_cooperative_stop_and_reaps_powershell(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target = root / "target"
            runtime = (
                target / "AppData" / "Local" / "MigracionWindows11"
                / "Transacciones" / "transaction"
            )
            app = MigrationApp.__new__(MigrationApp)
            app.cancel_event = threading.Event()
            app._active_transaction = {"directory": runtime}
            app._active_operation = "restore"
            app._log = Mock(side_effect=[
                None,
                None,
                RuntimeError("UI logging failed"),
            ])
            app._finish = Mock()
            app.tracer = SimpleNamespace(output_paths=lambda: {})

            class FakeProcess:
                returncode = None
                waited = False

                def poll(self):
                    return self.returncode

                def wait(self, timeout=None):
                    self.waited = True
                    self.returncode = 3
                    return self.returncode

            process = FakeProcess()
            with (
                patch("migration_app.ui.subprocess.Popen", return_value=process),
                patch("migration_app.ui.time.sleep"),
                patch("migration_app.ui.time.monotonic", side_effect=[100, 116]),
            ):
                app._restore_worker(
                    root / "package", target, transaction_id="transaction",
                )

            self.assertTrue(process.waited)
            self.assertTrue((runtime / "cancel.requested").exists())
            self.assertTrue(app.cancel_event.is_set())
            app._finish.assert_called_once()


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


class CleanupPromptTests(unittest.TestCase):
    def test_cleanup_selects_the_only_valid_local_migration_package(self):
        package = Path("C:/Migracion_Test")
        app = MigrationApp.__new__(MigrationApp)
        app.running = False
        app._cleanup_target_profile = Path("C:/Users/Test")
        app._cleanup_target_package = None
        app._docking_package_search_root = Mock(return_value=Path("C:/"))
        app._discover_docking_packages = Mock(return_value=[package])
        app.page = SimpleNamespace(show_dialog=Mock())

        app._confirm_data_cleanup(None)

        self.assertEqual(app._cleanup_target_package, package)
        dialog = app.page.show_dialog.call_args.args[0]
        self.assertIn(str(package), dialog.content.value)

    def test_restore_summary_does_not_prompt_after_automatic_cleanup(self):
        app = MigrationApp.__new__(MigrationApp)
        app._restore_transfer_materials = {
            "documentos": [],
            "importaciones_navegador": [],
            "avisos": [],
        }
        app._cleanup_target_profile = Path("C:/Users/Test")
        app.page = SimpleNamespace(show_dialog=Mock())
        app._log = Mock()

        app._show_summary({
            "operacion": "restore",
            "estado": "Completado",
            "origen": "package",
            "destino": "C:/Users/Test",
            "bloques": [],
            "fallos": [],
            "avisos": [],
            "recomendacion_general": "Comprobación de prueba.",
        })

        dialog = app.page.show_dialog.call_args.args[0]
        action_labels = [action.content for action in dialog.actions]
        self.assertEqual(action_labels, ["Cerrar"])

    def test_starting_cleanup_closes_confirmation_before_showing_progress(self):
        events = []
        app = MigrationApp.__new__(MigrationApp)
        app._cleanup_target_package = Path("C:/Migracion_Test")
        app.cancel_event = threading.Event()
        app.cancel_button = SimpleNamespace(visible=True)
        app._begin = lambda message: events.append(("begin", message))
        app.page = SimpleNamespace(
            pop_dialog=lambda: events.append(("pop", None)),
            update=lambda: events.append(("update", None)),
            run_thread=lambda *args: events.append(("thread", args)),
        )

        app._start_data_cleanup(Path("C:/Users/Test"))

        self.assertEqual(events[0], ("pop", None))
        self.assertEqual(events[1][0], "begin")
        self.assertEqual(events[-1][0], "thread")
        self.assertEqual(events[-1][1][2], Path("C:/Migracion_Test"))

    def test_cleanup_completion_sets_finished_status_and_full_progress(self):
        app = MigrationApp.__new__(MigrationApp)
        app._progress_clock_id = 0
        app.start_button = SimpleNamespace(disabled=True)
        app.cancel_button = SimpleNamespace(visible=True, disabled=True)
        app.cleanup_button = SimpleNamespace(disabled=True)
        app.progress = SimpleNamespace(value=0.4)
        app.status_text = SimpleNamespace(value="")
        app.page = SimpleNamespace(update=Mock())
        app._update_undo_availability = Mock()
        app._render_progress_clock = Mock()
        messages = []

        async def append_log(message):
            messages.append(message)

        app._append_log = append_log
        asyncio.run(app._finish_data_cleanup(
            Path("C:/Users/Test"),
            True,
            True,
            True,
            [],
        ))

        self.assertEqual(app.status_text.value, "Borrado terminado")
        self.assertEqual(app.progress.value, 1.0)
        self.assertFalse(app.start_button.disabled)
        self.assertFalse(app.cancel_button.visible)
        self.assertFalse(app.cleanup_button.disabled)
        self.assertIn("Paquete eliminado: sí", messages[0])


class UiLifecycleGuardTests(unittest.TestCase):
    def test_finish_and_error_paths_work_before_controls_are_attached(self):
        app = MigrationApp.__new__(MigrationApp)
        app.tracer = _mock_step_tracer()
        app.status_text = SimpleNamespace(value="")
        app._restore_transfer_materials = {
            "documentos": [],
            "importaciones_navegador": [],
            "avisos": [],
        }

        asyncio.run(app._finish_on_ui({
            "estado": "Completado",
            "operacion": "backup",
            "fallos": [],
            "avisos": [],
            "bloques": [],
        }))
        self.assertEqual(app.status_text.value, "Datos copiados")

        app._show_error("Falta un dato obligatorio.")

        self.assertFalse(app.running)
        self.assertTrue(app._pending_log_messages)

    def test_activity_log_supports_log_box_alias(self):
        app = MigrationApp.__new__(MigrationApp)
        app.log_box = SimpleNamespace(value="")
        app.page = SimpleNamespace(update=Mock())

        asyncio.run(app._append_log("actividad"))

        self.assertEqual(app.log_box.value, "actividad")
        app.page.update.assert_called_once_with()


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

    def test_log_schedules_one_ui_flush_for_a_burst(self):
        app = MigrationApp.__new__(MigrationApp)
        app.log_text = SimpleNamespace(value="")
        app.page = SimpleNamespace(run_task=Mock(), update=Mock())
        app.tracer = None

        app._log("Primera")
        app._log("Segunda")
        app._log("Tercera")

        app.page.run_task.assert_called_once_with(app._append_log)
        asyncio.run(app._append_log())

        self.assertEqual(app.log_text.value, "Primera\nSegunda\nTercera")
        app.page.update.assert_called_once_with()
