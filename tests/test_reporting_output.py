import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from migration_app.reporting import (
    _offline_certificate_files,
    _thunderbird_profiles,
    write_report,
)


class HumanReadableReportTests(unittest.TestCase):
    def test_writes_html_and_structured_text_without_changing_return_api(self):
        report = {
            "equipo": {
                "equipo": "Equipo <origen>",
                "usuario_origen": "Alice",
                "usuario_ejecucion": "Admin",
                "version_windows": "Windows 11",
                "sistema_operativo": "Windows",
                "modo_origen": "Docking",
                "raiz_origen": "D:\\",
                "fecha_informe": "2025-01-01",
            },
            "red": {"adaptadores": [], "unidades_mapeadas": []},
            "recursos_compartidos": [],
            "impresoras": [],
            "programas_no_microsoft": [
                {"nombre": "Editor", "version": "1.0", "rutas": ["C:\\Apps\\Editor"]},
            ],
            "office": {"producto": "Office"},
            "perfiles_correo": {"thunderbird": [], "outlook": []},
            "certificados": {"inventario": []},
            "limitaciones": [],
        }

        with tempfile.TemporaryDirectory() as temporary:
            text_path, json_path = write_report(report, Path(temporary))
            html_path = Path(temporary) / "INFORME_PC.html"

            self.assertEqual(text_path.name, "INFORME_PC.txt")
            self.assertEqual(json_path.name, "INFORME_PC.json")
            text = text_path.read_text(encoding="utf-8")
            html = html_path.read_text(encoding="utf-8")

        self.assertIn("nombre: Editor", text)
        self.assertIn("version: 1.0", text)
        self.assertNotIn('"nombre": "Editor"', text)
        self.assertIn("INFORME DE MIGRACIÓN", text)
        self.assertIn("Equipo &lt;origen&gt;", html)
        self.assertIn("<h2>PROGRAMAS NO MICROSOFT</h2>", html)
        self.assertIn("C:\\Apps\\Editor", html)

    def test_profile_and_certificate_read_errors_become_warnings(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary)
            thunderbird = profile / "AppData" / "Roaming" / "Thunderbird"
            cert_dir = (
                profile / "AppData" / "Roaming" / "Microsoft" / "SystemCertificates"
                / "My" / "Certificates"
            )
            thunderbird.mkdir(parents=True)
            cert_dir.mkdir(parents=True)
            ini = thunderbird / "profiles.ini"
            ini.write_text("[Profile0]\nName=Default\nPath=Profiles/default\n", encoding="utf-8")
            warnings = []
            real_read_text = Path.read_text
            real_iterdir = Path.iterdir

            def deny_profile_read(path, *args, **kwargs):
                if path == ini:
                    raise PermissionError(5, "Access is denied", str(path))
                return real_read_text(path, *args, **kwargs)

            def deny_certificate_scan(path):
                if path == cert_dir:
                    raise OSError(3, "path not found", str(path))
                return real_iterdir(path)

            with (
                patch("migration_app.reporting.Path.read_text", deny_profile_read),
                patch("migration_app.reporting.Path.iterdir", deny_certificate_scan),
            ):
                self.assertEqual(_thunderbird_profiles(profile, warnings), [])
                self.assertEqual(_offline_certificate_files(profile, warnings), [])

        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("profiles.ini" in warning for warning in warnings))
        self.assertTrue(any("Certificates" in warning for warning in warnings))


if __name__ == "__main__":
    unittest.main()
