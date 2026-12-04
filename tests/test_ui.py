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
        app.status_text = SimpleNamespace(value="")
        app.progress = SimpleNamespace(value=None)
        app.transfer_time_text = SimpleNamespace(value="", visible=True)
        app._operation_started_at = None
        app._estimated_total_seconds = None
        app._remaining_at_update = None
        app._remaining_updated_at = None
        app._elapsed_at_update = None
        app.page.update = Mock()

        app._step_progress("Copiando bloque: Perfil…", 0.6)

        callback, message, value = app.page.run_task.call_args.args
        self.assertEqual(callback, app._update_step_progress)
        self.assertEqual((message, value), ("Copiando bloque: Perfil…", 0.6))
        asyncio.run(app._update_step_progress(message, value))
        self.assertEqual(app.status_text.value, message)
        self.assertEqual(app.progress.value, 0.6)
        app.page.update.assert_called_once_with()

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
        app.docking_source_section = SimpleNamespace(visible=True)
        app.docking_restore_section = SimpleNamespace(visible=False)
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
            inspect_materials.assert_not_called()
            app._show_error.assert_not_called()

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
                    Path(temporary), True, {"profile": True}, "", False, previous,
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
                    return_value=app._restore_transfer_materials,
                ),
            ):
                app._restore_worker(
                    root / "package", target, transaction_id=transaction_id,
                )

        summary = app._finish.call_args.args[0]
        self.assertEqual(summary["aplicado"], ["PFX importado en CurrentUser\\My."])
        self.assertEqual(summary["pendiente"], ["Importar passwords.csv en Chrome."])
        self.assertTrue(any(
            "PFX" in item and "manualmente" in item
            for item in summary["avisos"]
        ))
        self.assertNotIn("contraseña-privada-de-prueba", json.dumps(summary))

    def test_clean_restore_consumes_package_and_local_transaction_data(self):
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
            self.assertFalse(runtime.parent.exists())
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
        self.assertIs(process_kwargs["stdin"], subprocess.DEVNULL)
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
    def test_restore_summary_offers_delete_or_keep_actions(self):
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
        self.assertIn("No, conservar datos", action_labels)
        self.assertIn("Sí, eliminar datos", action_labels)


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
