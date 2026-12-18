import json
import tempfile
import unittest
from pathlib import Path

from migration_app.support_scripts import RESTORE_PS, create_support_scripts


class SupportScriptsTests(unittest.TestCase):
    def test_generated_config_contains_browser_and_outlook_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary)
            browser_root = (
                destination / "04_AppData" / "Usuario" / "Navegadores"
            )
            brave_profile = browser_root / "Brave" / "Default"
            firefox_profile = browser_root / "Firefox" / "Profiles" / "abc.default"
            brave_profile.mkdir(parents=True)
            firefox_profile.mkdir(parents=True)
            (browser_root / "Brave" / "Local State").write_text(
                "{}", encoding="utf-8",
            )
            (brave_profile / "Bookmarks").write_text("{}", encoding="utf-8")
            (browser_root / "Firefox" / "profiles.ini").write_text(
                "[Profile0]\n", encoding="utf-8",
            )
            (firefox_profile / "places.sqlite").write_bytes(b"sqlite")
            outlook_pst = (
                destination / "05_Outlook_Certificados" / "Archivos_PST" / "correo.pst"
            )
            outlook_pst.parent.mkdir(parents=True)
            outlook_pst.write_bytes(b"pst")
            outlook_ost = (
                destination
                / "05_Outlook_Certificados"
                / "Datos_Outlook"
                / "Local"
                / "Microsoft"
                / "Outlook"
                / "correo.ost"
            )
            outlook_ost.parent.mkdir(parents=True)
            outlook_ost.write_bytes(b"ost")

            create_support_scripts(
                destination,
                {
                    "credenciales_windows": {},
                    "red": {},
                    "equipo": {},
                    "recursos_compartidos": [],
                },
                "Usuario",
            )

            config = json.loads(
                (destination / "06_Scripts_Windows11" / "restauracion_config.json")
                .read_text(encoding="utf-8")
            )

            self.assertIn("Brave", config["navegadores"])
            self.assertIn("Firefox", config["navegadores"])
            self.assertEqual(
                config["navegadores"]["Brave"]["destino_raiz"],
                r"BraveSoftware\Brave-Browser\User Data",
            )
            self.assertEqual(
                config["navegadores"]["Firefox"]["destino_raiz"],
                r"Mozilla\Firefox",
            )
            self.assertEqual(
                config["archivos_outlook"][0]["destino_relativo"],
                "correo.pst",
            )
            outlook_appdata = next(
                item
                for item in config["datos_appdata"]
                if item["destino_relativo"] == r"Local\Microsoft\Outlook"
            )
            self.assertTrue(outlook_appdata["reemplazar"])

    def test_restore_script_recreates_invalid_chromium_local_state(self):
        self.assertIn(
            "Local State no es JSON válido; se recreará",
            RESTORE_PS,
        )
        self.assertIn(
            "$state.profile -isnot [pscustomobject]",
            RESTORE_PS,
        )
        self.assertIn(
            "[IO.File]::Move($temporaryPath, $localStatePath)",
            RESTORE_PS,
        )
        self.assertIn(
            "-LocalStateWasRestored:$restoredBrowserTargets.Contains($localStateKey)",
            RESTORE_PS,
        )

