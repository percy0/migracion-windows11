import json
from contextlib import redirect_stdout
from io import StringIO
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from migration_app.engine import (
    MigrationEngine,
    StepTracer,
    _is_reparse_point,
    _registry_key_missing,
)


class StepTracerTests(unittest.TestCase):
    def _tracer(self, directory, trace_enabled=False):
        tracer = StepTracer(trace_enabled=trace_enabled)
        tracer.trace_path = Path(directory) / "traza_diagnostico.jsonl"
        tracer.diagnostic_path = Path(directory) / "DIAGNOSTICO_FALLOS.txt"
        tracer._emergency_trace_path = tracer.trace_path
        return tracer

    def test_records_step_events_and_structured_issue_details(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary, trace_enabled=True)
            terminal = StringIO()
            with redirect_stdout(terminal):
                with tracer.step(
                    "Copia de perfil",
                    operation="robocopy.exe",
                    path="D:\\Users\\Alice",
                ):
                    pass
                tracer.record_issue(
                    "error",
                    "WinError 5: Access is denied",
                    step="Copia de perfil",
                    path="D:\\Users\\Alice\\Documents",
                )
                diagnostics = tracer.write_diagnostics()
            events = [
                json.loads(line)
                for line in tracer.trace_path.read_text(encoding="utf-8").splitlines()
            ]
            document = diagnostics.read_text(encoding="utf-8")

        self.assertTrue({"inicio", "ok", "error"}.issubset(
            {event["status"] for event in events}
        ))
        self.assertTrue(all(
            "timestamp" in event and "step" in event and "operation" in event
            and "duration_ms" in event and "path" in event and "detail" in event
            for event in events
        ))
        self.assertIn("Acceso denegado", document)
        self.assertIn("Acción sugerida", document)
        self.assertIn("D:\\Users\\Alice\\Documents", document)
        self.assertEqual(len(terminal.getvalue().splitlines()), len(events))

    def test_trace_does_not_crash_when_stdout_is_unavailable(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary, trace_enabled=True)
            with patch("migration_app.engine.sys.stdout", None):
                tracer.record("Prueba", "ok")

            events = [
                json.loads(line)
                for line in tracer.trace_path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertEqual(events[0]["step"], "Prueba")
        self.assertEqual(events[0]["status"], "ok")

    def test_deleting_diagnostics_prevents_recreation_during_this_run(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "MigracionWindows11" / "Diagnosticos"
            tracer = StepTracer(trace_enabled=False)
            tracer.diagnostics_root = root
            tracer.trace_path = root / "session" / "traza_diagnostico.jsonl"
            tracer.diagnostic_path = root / "session" / "DIAGNOSTICO_FALLOS.txt"
            tracer._emergency_trace_path = tracer.trace_path
            tracer.record("Prueba", "ok")
            tracer.write_diagnostics()

            self.assertTrue(root.is_dir())
            self.assertTrue(tracer.delete_diagnostics())
            tracer.record("Evento posterior", "ok")
            tracer.finalize()

            self.assertFalse(root.exists())
            self.assertFalse(root.parent.exists())
            self.assertEqual(
                tracer.output_paths(),
                {"traza_diagnostico": "", "diagnostico_fallos": ""},
            )

    def test_deleting_diagnostics_keeps_migration_root_with_other_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "MigracionWindows11" / "Diagnosticos"
            transactions = root.parent / "Transacciones"
            transactions.mkdir(parents=True)
            keep = transactions / "keep.json"
            keep.write_text("keep", encoding="utf-8")
            tracer = StepTracer(trace_enabled=False)
            tracer.diagnostics_root = root
            tracer.trace_path = root / "session" / "traza_diagnostico.jsonl"
            tracer.diagnostic_path = root / "session" / "DIAGNOSTICO_FALLOS.txt"
            tracer._emergency_trace_path = tracer.trace_path

            self.assertFalse(tracer.delete_diagnostics())

            self.assertTrue(root.parent.is_dir())
            self.assertEqual(keep.read_text(encoding="utf-8"), "keep")

    def test_diagnoses_common_windows_failures_and_paths(self):
        cases = (
            (PermissionError(5, "Access is denied"), "", None, "Acceso denegado"),
            (FileNotFoundError(2, "not found"), "", None, "no existe"),
            (OSError(32, "sharing violation"), "", None, "bloqueado"),
            (None, "Unable to find the specified registry key or value", "HKU\\Offline\\Office", "no existe"),
            (None, "Path too long", "C:\\" + ("x" * 250), "longitud"),
            (None, "Paquete previo omitido", "D:\\Migracion_Antigua", "paquete previo"),
            (None, "Punto de reanálisis omitido", "D:\\Link", "reanálisis"),
        )
        for error, message, path, expected in cases:
            with self.subTest(message=message, path=path):
                result = StepTracer.diagnose_failure(
                    error=error, message=message, path=path,
                )
                self.assertIn(expected.casefold(), result["causa_probable"].casefold())
                self.assertTrue(result["accion_sugerida"])

    def test_specific_windows_errors_take_precedence_over_cancel_text(self):
        cases = (
            (PermissionError(5, "cancel: access is denied"), "Acceso denegado"),
            (FileNotFoundError(2, "cancel: file not found"), "no existe"),
            (OSError(3, "cancel: path not found"), "no encuentra la ruta"),
            (OSError(32, "cancel: sharing violation"), "bloqueado"),
        )
        for error, expected in cases:
            with self.subTest(error=error):
                result = StepTracer.diagnose_failure(error=error)
                self.assertIn(expected.casefold(), result["causa_probable"].casefold())

    def test_record_issue_uses_index_to_return_duplicate_issue(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            first = tracer.record_issue("error", "Permission denied", path="D:\\data")
            second = tracer.record_issue("error", "Permission denied", path="D:\\data")

        self.assertIs(second, first)
        self.assertEqual(len(tracer.issues()), 1)

    def test_warning_issue_deduplicates_repeated_missing_paths_by_diagnosis(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            first = tracer.record_issue(
                "aviso",
                "No se pudo revisar D:\\Missing\\One: [WinError 3]",
                step="Análisis del paquete",
                path="D:\\Missing\\One",
            )
            second = tracer.record_issue(
                "aviso",
                "No se pudo revisar D:\\Missing\\Two: [WinError 3]",
                step="Análisis del paquete",
                path="D:\\Missing\\Two",
            )

            document = tracer.write_diagnostics().read_text(encoding="utf-8")
            events = [
                json.loads(line)
                for line in tracer.trace_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]

        self.assertIs(second, first)
        self.assertEqual(len(tracer.issues()), 1)
        self.assertEqual(document.count("AVISO —"), 1)
        self.assertFalse(any(
            event["status"] == "aviso"
            and "D:\\Missing\\Two" in event["detail"]
            for event in events
        ))

    def test_localized_missing_registry_key_is_not_a_real_failure(self):
        result = SimpleNamespace(
            returncode=1,
            stderr="El sistema no ha podido encontrar la clave o el valor del Registro especificados.",
            stdout="",
        )

        self.assertTrue(_registry_key_missing(result))

    def test_permission_error_is_not_misclassified_as_reparse_point(self):
        with patch("migration_app.engine.os.lstat", side_effect=PermissionError(5, "Access is denied")):
            with self.assertRaises(PermissionError):
                _is_reparse_point("D:\\Archivos de programa")

    def test_summary_and_diagnostic_share_real_error_counts(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            tracer.record_issue(
                "error",
                "reg.exe query: Access is denied",
                step="Consulta de Outlook",
                path=r"HKU\Offline\Software\Microsoft\Office\16.0\Outlook\Profiles",
            )
            summary = {
                "estado": "Completado",
                "fallos": [],
                "avisos": [],
            }

            tracer.synchronize_summary(summary)
            document = tracer.write_diagnostics().read_text(encoding="utf-8")
            events = [
                json.loads(line)
                for line in tracer.trace_path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertEqual(summary["estado"], "Fallido")
        self.assertEqual(len(summary["fallos"]), 1)
        self.assertIn("Fallos detectados: 1", document)
        self.assertNotIn("No se detectaron fallos.", document)
        self.assertTrue(any(
            event["operation"] == "diagnostic_summary"
            and "Fallos detectados: 1" in event["detail"]
            for event in events
        ))

    def test_clearing_issues_prevents_old_failures_from_reappearing(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            tracer.record_issue(
                "error",
                "Marca la confirmación antes de restaurar en este equipo.",
                step="Validación de parámetros de restauración",
            )
            tracer.clear_issues()
            summary = {
                "estado": "Completado",
                "fallos": [],
                "avisos": [],
            }

            tracer.synchronize_summary(summary)

        self.assertEqual(summary["fallos"], [])
        self.assertEqual(tracer.issues(), [])

    def test_warning_summary_is_idempotent_clean_and_counted_once(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            tracer.record_issue(
                "aviso",
                "AVISO: ERROR: The system was unable to find the specified registry key or value.",
                step="Consulta de Outlook",
                path=r"HKU\Offline\Software\Microsoft\Office\16.0\Outlook\Profiles",
            )
            summary = {
                "estado": "Completado",
                "fallos": [],
                "avisos": [
                    "Aviso informativo: The system was unable to find the specified registry key or value.",
                ],
            }

            tracer.synchronize_summary(summary)
            tracer.synchronize_summary(summary)
            document = tracer.write_diagnostics().read_text(encoding="utf-8")

        self.assertEqual(len(summary["avisos"]), 1)
        self.assertEqual(document.count("Avisos relevantes: 1"), 1)
        self.assertNotIn("AVISO — Resumen del traspaso", document)
        self.assertNotIn("ERROR:", document)
        self.assertEqual(document.count("Causa probable:"), 1)

    def test_warning_step_removes_embedded_error_prefix_from_trace_and_report(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            token = tracer.begin_step(
                "Consulta de Outlook",
                operation="reg.exe query",
                path=r"HKU\Offline\Software\Microsoft\Office\16.0\Outlook\Profiles",
            )
            tracer.end_step(
                token,
                "aviso",
                detail="Código de salida: 1 | ERROR: clave no encontrada",
                error="ERROR: clave no encontrada",
                exit_code=1,
            )
            document = tracer.write_diagnostics().read_text(encoding="utf-8")
            events = [
                json.loads(line)
                for line in tracer.trace_path.read_text(encoding="utf-8").splitlines()
            ]

        warning_events = [event for event in events if event["status"] == "aviso"]
        self.assertTrue(warning_events)
        self.assertTrue(all(
            "ERROR:" not in event["detail"]
            and "ERROR:" not in event.get("error_original", "")
            for event in warning_events
        ))
        self.assertNotIn("ERROR:", document)
        self.assertIn("Aviso informativo:", document)

    def test_diagnoses_expected_missing_browser_files_and_unmounted_volumes(self):
        cases = (
            ("archivo de perfil no encontrado", "puede ser normal"),
            ("El volumen no tiene letra ni punto de acceso", "ruta de acceso directa"),
            ("El volumen F: aparece conectado, pero no se pudo acceder a su raíz", "conectado"),
        )
        for message, expected in cases:
            with self.subTest(message=message):
                result = StepTracer.diagnose_failure(message=message)
                self.assertIn(expected.casefold(), result["causa_probable"].casefold())
                self.assertTrue(result["accion_sugerida"])

    def test_locked_file_diagnosis_suggests_apps_from_path(self):
        cases = (
            (r"C:\Users\Alice\AppData\Local\Google\Chrome\User Data\Default\History", "chrome.exe"),
            (r"C:\Users\Alice\AppData\Local\Microsoft\Edge\User Data\Default\History", "msedge.exe"),
            (r"C:\Users\Alice\AppData\Local\BraveSoftware\Brave-Browser\User Data\Default\History", "brave.exe"),
            (r"C:\Users\Alice\AppData\Roaming\Mozilla\Firefox\places.sqlite", "firefox.exe"),
            (r"C:\Users\Alice\AppData\Local\Microsoft\Outlook\file.ost", "outlook.exe"),
            (r"C:\Users\Alice\AppData\Roaming\Thunderbird\Profiles\mail", "thunderbird.exe"),
            (r"C:\Program Files\Microsoft Office\WINWORD.EXE", "winword.exe"),
            (r"C:\Program Files\Microsoft Office\EXCEL.EXE", "excel.exe"),
            (r"C:\Program Files\Microsoft Office\POWERPNT.EXE", "powerpnt.exe"),
        )
        for path, process in cases:
            with self.subTest(path=path):
                result = StepTracer.diagnose_failure(
                    error=OSError(32, "sharing violation"),
                    path=path,
                )
                self.assertIn(process, result["causa_probable"])
                self.assertIn(process, result["accion_sugerida"])

    def test_robocopy_exit_codes_distinguish_information_from_real_failures(self):
        informative = StepTracer.diagnose_failure(
            operation="robocopy.exe",
            exit_code=1,
        )
        failed = StepTracer.diagnose_failure(
            operation="robocopy.exe",
            exit_code=8,
        )

        self.assertIn("informativo", informative["causa_probable"])
        self.assertIn("fallo real", failed["causa_probable"])
        self.assertIn("8", failed["causa_probable"])

    def test_no_issue_report_explicitly_says_no_failures(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            document = tracer.write_diagnostics().read_text(encoding="utf-8")

        self.assertIn("No se detectaron fallos.", document)
        self.assertIn("Avisos relevantes: 0", document)

    def test_diagnostics_fall_back_after_atomic_write_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tracer = self._tracer(root / "primary")
            tracer._emergency_trace_path = root / "emergency" / "traza_diagnostico.jsonl"
            tracer.record("Paso de prueba", "ok")
            write_atomically = StepTracer._write_text_atomically
            attempts = []

            def fail_primary_once(path, contents):
                if not attempts:
                    attempts.append(True)
                    raise PermissionError(5, "Access is denied", str(path))
                write_atomically(path, contents)

            with patch.object(
                StepTracer,
                "_write_text_atomically",
                side_effect=fail_primary_once,
            ):
                diagnostic = tracer.write_diagnostics()

            self.assertEqual(diagnostic, tracer._emergency_trace_path.with_name("DIAGNOSTICO_FALLOS.txt"))
            self.assertTrue(tracer._emergency_trace_path.exists())
            self.assertIn("No se pudo escribir", diagnostic.read_text(encoding="utf-8"))

    def test_early_engine_failure_writes_fallback_diagnostics(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            engine = MigrationEngine(
                Path(temporary) / "D",
                Path(temporary) / "D" / "Users" / "Alice",
                "Alice",
                Path(temporary) / "output",
                True,
                {},
                "",
                lambda _message: None,
                tracer=tracer,
            )

            with patch("migration_app.engine.is_admin", return_value=False):
                with self.assertRaises(Exception):
                    engine.execute()

            self.assertFalse((Path(temporary) / "output").exists())
            self.assertTrue(tracer.trace_path.exists())
            self.assertTrue(tracer.diagnostic_path.exists())
            document = tracer.diagnostic_path.read_text(encoding="utf-8")

        self.assertIn("sin privilegios elevados", document)
        self.assertIn("Comprobación de unidad de origen", document)
        self.assertIn("Fallos detectados:", document)
        self.assertGreaterEqual(document.count("ERROR"), 1)

    def test_subprocess_nonzero_exit_is_traced_and_diagnosed(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            result = SimpleNamespace(
                returncode=5,
                stderr="Access is denied",
                stdout="",
            )
            with patch("migration_app.engine.subprocess.run", return_value=result):
                tracer.run_subprocess(
                    ["icacls.exe", "D:\\Users\\Alice"],
                    "Permisos de perfil",
                    path="D:\\Users\\Alice",
                    nonzero_status="aviso",
                    capture_output=True,
                    text=True,
                )
            document = tracer.write_diagnostics().read_text(encoding="utf-8")
            events = [
                json.loads(line)
                for line in tracer.trace_path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertIn("Acceso denegado", document)
        self.assertTrue(any(event.get("exit_code") == 5 for event in events))

    def test_contextual_warning_suppresses_duplicate_subprocess_issue(self):
        with tempfile.TemporaryDirectory() as temporary:
            tracer = self._tracer(temporary)
            result = SimpleNamespace(
                returncode=1,
                stderr="The system was unable to find the specified registry key or value.",
                stdout="",
            )
            with patch("migration_app.engine.subprocess.run", return_value=result):
                tracer.run_subprocess(
                    ["reg.exe", "query", r"HKU\Offline\Missing"],
                    "Consulta de Outlook",
                    path=r"HKU\Offline\Missing",
                    status_for_result=lambda _result: "aviso",
                    record_issue_for_result=lambda _result: False,
                    capture_output=True,
                    text=True,
                )
            tracer.record_issue(
                "aviso",
                "No se exportó la clave porque no existe en el hive consultado.",
                step="Consulta de Outlook",
                path=r"HKU\Offline\Missing",
            )
            document = tracer.write_diagnostics().read_text(encoding="utf-8")
            events = [
                json.loads(line)
                for line in tracer.trace_path.read_text(encoding="utf-8").splitlines()
            ]

        self.assertEqual(document.count("Avisos relevantes: 1"), 1)
        self.assertEqual(len([event for event in events if event["status"] == "aviso"]), 2)


if __name__ == "__main__":
    unittest.main()
