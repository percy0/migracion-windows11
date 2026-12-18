import base64
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from migration_app.reporting import (
    NO_AUTOMATIZADO_ALTERNATIVAS,
    OUTLOOK_PROFILE_REGISTRY_PATHS,
    PASSWORD_NOTE,
    _credential_metadata,
    _credential_inventory_online,
    _connected_storage_inventory,
    _certificate_inventory,
    _offline_certificate_files,
    _offline_share_path,
    _outlook_profiles,
    _powershell,
    _windows_inventory,
    _format_storage_size,
    _storage_text,
    _thunderbird_profiles,
    _windows_version_label,
    _write_manual_guide,
    build_report,
    write_report,
)
from migration_app.support_scripts import (
    RESTORE_PS,
    _collect_pst_package_items,
    _is_default_offline_users_share,
    _write_winget_helper,
    create_support_scripts,
    delete_generated_package,
    inspect_transfer_materials,
)


class PowerShellEncodingTests(unittest.TestCase):
    def test_powershell_runner_preserves_unicode_in_encoded_script(self):
        completed = SimpleNamespace(returncode=0, stdout="{}", stderr="")
        with patch("migration_app.reporting.subprocess.run", return_value=completed) as run:
            output = _powershell("$result = 'tamaño';")

        command = run.call_args.args[0]
        encoded_script = command[command.index("-EncodedCommand") + 1]
        decoded_script = base64.b64decode(encoded_script).decode("utf-16le")

        self.assertEqual(output, "{}")
        self.assertIn("[System.Text.UTF8Encoding]::new($false)", decoded_script)
        self.assertIn("tamaño", decoded_script)
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")

    def test_selected_appdata_folders_are_mapped_to_their_original_scope(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "package"
            selected = (
                destination / "04_AppData" / "Alice" / "AppData_Adicional"
                / "LocalLow" / "Acme" / "Editor"
            )
            selected.mkdir(parents=True)
            signatures = (
                destination / "05_Outlook_Certificados" / "Datos_Outlook" / "Roaming"
                / "Microsoft" / "Signatures"
            )
            signatures.mkdir(parents=True)
            (signatures / "firma.htm").write_text("firma", encoding="utf-8")
            outlook = (
                destination / "05_Outlook_Certificados" / "Datos_Outlook" / "Local"
                / "Microsoft" / "Outlook"
            )
            outlook.mkdir(parents=True)

            create_support_scripts(
                destination,
                {
                    "programas_no_microsoft": [],
                    "red": {"unidades_mapeadas": []},
                    "recursos_compartidos": [],
                },
                "Alice",
                extra_appdata_paths=[r"LocalLow\Acme\Editor"],
            )
            config = json.loads(
                (
                    destination / "06_Scripts_Windows11"
                    / "restauracion_config.json"
                ).read_text(encoding="utf-8"),
            )

        self.assertIn(
            {
                "origen": (
                    "04_AppData/Alice/AppData_Adicional/LocalLow/Acme/Editor"
                    if os.name != "nt"
                    else r"04_AppData\Alice\AppData_Adicional\LocalLow\Acme\Editor"
                ),
                "destino_relativo": r"LocalLow\Acme\Editor",
            },
            config["datos_appdata"],
        )
        signatures_mapping = next(
            item for item in config["datos_appdata"]
            if item["destino_relativo"] == r"Roaming\Microsoft\Signatures"
        )
        self.assertIn(r"05_Outlook_Certificados\Datos_Outlook", signatures_mapping["origen"])
        outlook_mapping = next(
            item for item in config["datos_appdata"]
            if item["destino_relativo"] == r"Local\Microsoft\Outlook"
        )
        self.assertIn(r"05_Outlook_Certificados\Datos_Outlook", outlook_mapping["origen"])
        self.assertIn("AppData\\LocalLow", RESTORE_PS)
        self.assertIn(
            "Join-Path $env:APPDATA $item.destino_relativo.Substring(8)",
            RESTORE_PS,
        )

    def test_offline_share_path_ignores_non_iterable_and_non_string_values(self):
        self.assertIsNone(_offline_share_path(None))
        self.assertIsNone(_offline_share_path(42))
        self.assertEqual(_offline_share_path(["invalid", "Path=D:\\Shared"]), "D:\\Shared")

    def test_offline_users_share_is_not_written_to_network_config(self):
        self.assertTrue(_is_default_offline_users_share("Users", r"C:\Users"))
        self.assertFalse(_is_default_offline_users_share("Projects", r"C:\Projects"))
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "package"
            create_support_scripts(
                destination,
                {
                    "equipo": {"modo_origen": "Disco conectado (offline)"},
                    "programas_no_microsoft": [],
                    "red": {"unidades_mapeadas": []},
                    "recursos_compartidos": [
                        {"nombre": "Users", "ruta": r"C:\Users"},
                        {"nombre": "Projects", "ruta": r"D:\Projects"},
                    ],
                },
                "Alice",
            )
            network = json.loads(
                (destination / "06_Scripts_Windows11" / "red_config.json")
                .read_text(encoding="utf-8"),
            )

        self.assertEqual(
            network["recursos_compartidos"],
            [{"nombre": "Projects", "ruta": r"D:\Projects"}],
        )


class WindowsVersionDetectionTests(unittest.TestCase):
    def test_build_number_corrects_misleading_windows_product_name(self):
        self.assertEqual(
            _windows_version_label(
                "Windows 10 Pro", "24H2", "26100", 4651, "Client",
            ),
            "Windows 11 Pro 24H2 (compilación 26100.4651)",
        )

    def test_windows_10_release_and_build_are_reported(self):
        self.assertEqual(
            _windows_version_label(
                "Windows 10 Pro", "22H2", "19045", 5737, "Client",
            ),
            "Windows 10 Pro 22H2 (compilación 19045.5737)",
        )

    def test_server_and_older_windows_names_are_not_reclassified_by_build(self):
        self.assertEqual(
            _windows_version_label(
                "Windows Server 2025 Datacenter", "24H2", "26100", "", "Server",
            ),
            "Windows Server 2025 Datacenter 24H2 (compilación 26100)",
        )
        self.assertEqual(
            _windows_version_label("Windows 8.1 Pro", "", "9600"),
            "Windows 8.1 Pro (compilación 9600)",
        )


class HumanReadableReportTests(unittest.TestCase):
    def test_empty_storage_metadata_uses_readable_placeholders(self):
        self.assertEqual(_storage_text({}), "No detectado")
        self.assertEqual(_storage_text([]), "No detectado")
        self.assertEqual(_storage_text("  "), "No disponible")
        self.assertEqual(_format_storage_size({}), "No detectado")

    def test_connected_storage_recalculates_used_bytes_from_total_and_free(self):
        mocked_inventory = {
            "volumenes": [{
                "letra": "C:",
                "total_bytes": 958956302336,
                "libre_bytes": 833333399552,
                "usado_bytes": {},
            }],
            "discos_fisicos": [],
            "avisos": [],
        }
        with (
            patch("migration_app.reporting.os.name", "nt"),
            patch("migration_app.reporting._powershell_json", return_value=mocked_inventory),
        ):
            inventory = _connected_storage_inventory()

        self.assertEqual(
            inventory["volumenes"][0]["usado_bytes"],
            125622902784,
        )

    def test_power_shell_null_results_are_reported_as_invalid_inventory(self):
        with patch("migration_app.reporting._powershell_json", return_value=None):
            certificates = _certificate_inventory()
            with (
                patch("migration_app.reporting.os.name", "nt"),
                self.assertRaisesRegex(RuntimeError, "almacenamiento"),
            ):
                _connected_storage_inventory()
            with self.assertRaisesRegex(RuntimeError, "inventario de Windows"):
                _windows_inventory()

        self.assertEqual(len(certificates), 1)
        self.assertIn("No se pudo consultar", certificates[0]["nota"])

    def test_windows_inventory_selects_one_dhcp_interface_value(self):
        scripts = []

        def capture_script(script, **_kwargs):
            scripts.append(script)
            return {}

        with patch("migration_app.reporting._powershell_json", side_effect=capture_script):
            _windows_inventory()

        self.assertIn("@($iface)[0].Dhcp -eq 'Enabled'", scripts[0])

    def test_connected_storage_uses_volume_placeholders_and_consolidated_access_warning(self):
        returned_inventory = {
            "volumenes": [{
                "letra": "F:",
                "etiqueta": "",
                "total_bytes": None,
                "libre_bytes": None,
                "usado_bytes": None,
            }],
            "discos_fisicos": [],
            "avisos": [
                "El volumen F: aparece conectado, pero no se pudo acceder a su raíz. "
                "Tampoco se pudo consultar el espacio total/libre.",
            ],
        }
        scripts = []

        def capture_script(script, **_kwargs):
            scripts.append(script)
            return returned_inventory

        with (
            patch("migration_app.reporting.os.name", "nt"),
            patch("migration_app.reporting._powershell_json", side_effect=capture_script),
        ):
            inventory = _connected_storage_inventory()

        self.assertEqual(inventory["volumenes"][0]["etiqueta"], "(sin etiqueta)")
        self.assertEqual(len(inventory["avisos"]), 1)
        self.assertIn("($null -eq $total -or $null -eq $free)", scripts[0])
        self.assertIn("$volumeLabel = '(sin etiqueta)'", scripts[0])
        self.assertIn("$isNonUserPartition", scripts[0])
        self.assertIn("-not $isNonUserPartition", scripts[0])
        self.assertIn(".Trim('{}')", scripts[0])

    def test_connected_storage_does_not_warn_for_optical_drive_without_media(self):
        returned_inventory = {
            "volumenes": [],
            "discos_fisicos": [],
            "avisos": [],
        }
        scripts = []

        def capture_script(script, **_kwargs):
            scripts.append(script)
            return returned_inventory

        with (
            patch("migration_app.reporting.os.name", "nt"),
            patch("migration_app.reporting._powershell_json", side_effect=capture_script),
        ):
            inventory = _connected_storage_inventory()

        self.assertEqual(inventory["avisos"], [])
        self.assertIn("$isOptical = [int]$volume.DriveType -eq 5", scripts[0])
        self.assertIn("$opticalWithoutMedia = $isOptical", scripts[0])
        self.assertIn("-not $opticalWithoutMedia", scripts[0])

    def test_outlook_inventory_finds_legacy_office_profile_registry_paths(self):
        legacy_path = r"Software\Microsoft\Office\12.0\Outlook\Profiles"

        class FakeKey:
            def __init__(self, path):
                self.path = path

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def open_key(_root, path):
            if path == legacy_path or path == legacy_path + r"\LegacyProfile":
                return FakeKey(path)
            raise OSError("registry key not found")

        def enum_key(key, index):
            if key.path == legacy_path and index == 0:
                return "LegacyProfile"
            raise OSError("no more keys")

        with (
            patch("migration_app.reporting.winreg.OpenKey", side_effect=open_key),
            patch("migration_app.reporting.winreg.EnumKey", side_effect=enum_key),
            patch(
                "migration_app.reporting.winreg.EnumValue",
                side_effect=OSError("no more values"),
            ),
        ):
            profiles = _outlook_profiles(object())

        self.assertIn((legacy_path, "Outlook_12.reg"), OUTLOOK_PROFILE_REGISTRY_PATHS)
        self.assertEqual(profiles, [{
            "registro": legacy_path,
            "version_office": "12.0",
            "version_office_nombre": "Office 2007",
            "perfiles": [{
                "nombre": "LegacyProfile",
                "ruta_registro": legacy_path + r"\LegacyProfile",
                "version_office": "12.0",
                "version_office_nombre": "Office 2007",
                "cuentas_detectadas": [],
            }],
        }])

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
            "almacenamiento": {
                "volumenes": [],
                "discos_fisicos": [],
                "avisos": [],
            },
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
            guide_text = (Path(temporary) / "GUIA_PASOS_MANUALES.txt").read_text(
                encoding="utf-8",
            )
            guide_html = (Path(temporary) / "GUIA_PASOS_MANUALES.html").read_text(
                encoding="utf-8",
            )

        self.assertIn("nombre: Editor", text)
        self.assertIn("version: 1.0", text)
        self.assertNotIn('"nombre": "Editor"', text)
        self.assertIn("INFORME DE MIGRACIÓN", text)
        self.assertIn("Equipo &lt;origen&gt;", html)
        self.assertIn("<h2>PROGRAMAS NO MICROSOFT</h2>", html)
        self.assertIn("C:\\Apps\\Editor", html)
        self.assertIn("GUÍA DE PASOS MANUALES", guide_text)
        self.assertIn("PST", guide_text)
        self.assertIn("Certificados PFX", guide_html)
        self.assertIn("Activación de Windows y Office", guide_html)

    def test_manual_guide_explains_package_files_network_and_printer_steps(self):
        report = {
            "equipo": {
                "equipo": "PC-LAB",
                "usuario_origen": "Alice",
                "version_windows": "Windows 11 Pro",
                "raiz_origen": "D:\\",
                "modo_origen": "Disco conectado (offline)",
            },
            "red": {
                "adaptadores": [{
                    "nombre": "Ethernet",
                    "dhcp": False,
                    "ips": ["192.0.2.10"],
                    "mascaras": ["255.255.255.0"],
                    "puertas_enlace": ["192.0.2.1"],
                    "dns": ["192.0.2.53"],
                }],
                "unidades_mapeadas": [{
                    "letra": "Z:",
                    "ruta_unc": r"\\fileserver\documentos",
                }],
            },
            "recursos_compartidos": [{
                "nombre": "Publico",
                "ruta": "C:\\Publico",
                "descripcion": "Documentos del equipo",
            }],
            "credenciales_windows": {"nota": "No se incluyen contraseñas."},
            "impresoras": [{
                "nombre": "Impresora de red",
                "predeterminada": True,
                "puerto": "192.0.2.40",
                "tipo_conexion": "TCP/IP",
            }],
            "perfiles_correo": {
                "outlook": [{
                    "version_office": "12.0",
                    "version_office_nombre": "Office 2007",
                    "perfiles": [{
                        "nombre": "Correo",
                        "version_office": "12.0",
                        "version_office_nombre": "Office 2007",
                    }],
                }],
                "thunderbird": [],
            },
            "certificados": {"inventario": []},
            "programas_no_microsoft": [],
        }

        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "Migracion_PC-LAB_Alice"
            report_dir = package / "00_Informe_Equipo"
            report_dir.mkdir(parents=True)
            _write_manual_guide(report, report_dir)
            guide_text = (report_dir / "GUIA_PASOS_MANUALES.txt").read_text(
                encoding="utf-8",
            )

        for expected in (
            "Docking > Restaurar datos",
            str(package),
            "03_Perfil\\Alice",
            "192.0.2.10",
            "255.255.255.0",
            r"\\fileserver\documentos",
            "permisos",
            "192.0.2.40",
            "controlador",
            "Microsoft 365",
            "certmgr.msc",
            "Marcar esta clave como exportable",
            "chrome://password-manager/settings",
            "inicie sesión de nuevo",
            "Activación de Windows y Office",
        ):
            self.assertIn(expected, guide_text)

    def test_connected_storage_is_reported_in_all_formats_with_manual_guides(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "Users" / "Alice"
            profile.mkdir(parents=True)
            storage = {
                "volumenes": [{
                    "letra": "C:",
                    "etiqueta": "System",
                    "sistema_archivos": "NTFS",
                    "tipo": "Fijo",
                    "perfiles_windows": ["Users"],
                    "total_bytes": 1073741824,
                    "libre_bytes": 536870912,
                    "usado_bytes": 536870912,
                    "puntos_acceso": ["C:\\"],
                    "estado": "Accesible",
                }],
                "discos_fisicos": [{
                    "numero": 0,
                    "modelo": "NVMe Sample",
                    "tipo_interfaz": "NVMe",
                    "tamaño_bytes": 1073741824,
                    "estado": "Online",
                    "salud": "Healthy",
                    "letras": ["C:"],
                    "particiones": [{
                        "numero": 1,
                        "letra": "C:",
                        "tipo": "Basic",
                        "puntos_acceso": ["C:\\"],
                    }],
                }],
                "avisos": ["Volumen E: conectado sin acceso."],
            }
            with (
                patch("migration_app.reporting._windows_inventory", return_value={
                    "adaptadores": [],
                    "unidades_red": [],
                    "carpetas_compartidas": [],
                    "impresoras": [{
                        "nombre": "Office USB",
                        "puerto": "USB001",
                        "tipo_conexion": "USB",
                    }],
                    "programas_no_microsoft": [],
                }),
                patch("migration_app.reporting._connected_storage_inventory", return_value=storage),
                patch("migration_app.reporting._office_inventory_online", return_value={}),
                patch("migration_app.reporting._credential_inventory_online", return_value={
                    "estado": "Consultado", "usuario": "Alice",
                    "elementos": [], "nota": "Sin destinos registrados.",
                }),
                patch("migration_app.reporting._thunderbird_profiles", return_value=[]),
                patch("migration_app.reporting._certificate_inventory", return_value=[]),
                patch("migration_app.reporting.winreg.OpenKey", side_effect=OSError(2, "missing")),
            ):
                report = build_report(root, profile, "Alice", None, False)

            report_dir = root / "00_Informe_Equipo"
            text_path, json_path = write_report(report, report_dir)
            html = (report_dir / "INFORME_PC.html").read_text(encoding="utf-8")
            text = text_path.read_text(encoding="utf-8")
            json_report = json.loads(json_path.read_text(encoding="utf-8"))
            guide_html = (report_dir / "GUIA_PASOS_MANUALES.html").read_text(
                encoding="utf-8",
            )
            guide_text = (report_dir / "GUIA_PASOS_MANUALES.txt").read_text(
                encoding="utf-8",
            )
            guide_files_exist = all(
                (report_dir / filename).is_file()
                for filename in (
                    "GUIA_PASOS_MANUALES.html",
                    "GUIA_PASOS_MANUALES.txt",
                )
            )

        for value in (
            "C:", "System", "NTFS", "Fijo", "Users", "NVMe Sample", "NVMe",
            "1.0 GB", "512.0 MB", "Online", "Partición 1 C:",
            "Volumen E: conectado sin acceso.",
        ):
            self.assertIn(value, html)
            self.assertIn(value, text)
        self.assertIn("Office USB", html)
        self.assertIn("USB", html)
        self.assertEqual(
            json_report["almacenamiento"]["volumenes"][0]["total_bytes"],
            1073741824,
        )
        self.assertEqual(
            json_report["almacenamiento"]["discos_fisicos"][0]["tipo_interfaz"],
            "NVMe",
        )
        self.assertEqual(
            json_report["almacenamiento"]["avisos"],
            ["Volumen E: conectado sin acceso."],
        )
        self.assertTrue(any(
            "Volumen E: conectado sin acceso." in limitation
            for limitation in json_report["limitaciones"]
        ))
        self.assertIn("PFX", guide_html)
        self.assertIn("PST", guide_text)
        self.assertIn("Navegadores", guide_html)
        self.assertTrue(guide_files_exist)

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


class CredentialInventoryTests(unittest.TestCase):
    def test_metadata_extraction_never_includes_credential_blob(self):
        class Credential:
            TargetName = r"\\files01\finance"
            Type = 2
            UserName = "alice"

            @property
            def CredentialBlob(self):
                raise AssertionError("CredentialBlob must not be accessed")

        metadata = _credential_metadata(Credential())

        self.assertEqual(metadata, {
            "destino": r"\\files01\finance",
            "tipo": "Contraseña de dominio",
            "tipo_id": 2,
            "usuario": "alice",
        })
        self.assertNotIn("CredentialBlob", metadata)
        self.assertNotIn("password-must-not-be-read", repr(metadata))

    @unittest.skipUnless(os.name == "nt", "Windows Credential Manager API")
    def test_native_inventory_requests_all_credentials_without_reading_blobs(self):
        from unittest.mock import Mock

        advapi32 = SimpleNamespace(
            CredEnumerateW=Mock(return_value=1),
            CredFree=Mock(),
        )
        with patch("migration_app.reporting.ctypes.WinDLL", return_value=advapi32):
            inventory = _credential_inventory_online()

        self.assertEqual(advapi32.CredEnumerateW.call_args.args[1], 1)
        self.assertEqual(inventory["estado"], "Consultado")
        self.assertEqual(inventory["elementos"], [])
        advapi32.CredFree.assert_not_called()

    def test_online_credential_inventory_is_written_to_report_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "Users" / "Alice"
            profile.mkdir(parents=True)
            credentials = {
                "estado": "Consultado",
                "usuario": "Alice",
                "elementos": [{
                    "destino": r"\\files01\finance",
                    "tipo": "Contraseña de dominio",
                    "tipo_id": 2,
                    "usuario": "alice",
                }],
                "nota": "No se leyó ni guardó ninguna contraseña.",
            }
            with (
                patch("migration_app.reporting._windows_inventory", return_value={
                    "adaptadores": [], "unidades_red": [],
                    "carpetas_compartidas": [], "impresoras": [],
                    "programas_no_microsoft": [],
                }),
                patch("migration_app.reporting._office_inventory_online", return_value={}),
                patch("migration_app.reporting._credential_inventory_online", return_value=credentials),
                patch("migration_app.reporting._connected_storage_inventory", return_value={
                    "volumenes": [], "discos_fisicos": [], "avisos": [],
                }),
                patch("migration_app.reporting._thunderbird_profiles", return_value=[]),
                patch("migration_app.reporting._certificate_inventory", return_value=[]),
                patch("migration_app.reporting.winreg.OpenKey", side_effect=OSError(2, "missing")),
            ):
                report = build_report(root, profile, "Alice", None, False)
            text_path, json_path = write_report(report, root / "00_Informe_Equipo")
            html = (root / "00_Informe_Equipo" / "INFORME_PC.html").read_text(
                encoding="utf-8",
            )
            text = text_path.read_text(encoding="utf-8")
            json_text = json_path.read_text(encoding="utf-8")

        self.assertIn(r"\\files01\finance", text)
        self.assertIn("Contraseña de dominio", text)
        self.assertIn("alice", html)
        self.assertIn("credenciales_windows", json_text)
        self.assertNotIn("CredentialBlob", json_text)

    def test_offline_report_does_not_query_current_credential_manager(self):
        with tempfile.TemporaryDirectory() as temporary:
            profile = Path(temporary) / "Users" / "Alice"
            profile.mkdir(parents=True)
            with (
                patch("migration_app.reporting._credential_inventory_online") as query,
                patch("migration_app.reporting._thunderbird_profiles", return_value=[]),
                patch("migration_app.reporting._offline_certificate_files", return_value=[]),
                patch("migration_app.reporting._connected_storage_inventory", return_value={
                    "volumenes": [], "discos_fisicos": [], "avisos": [],
                }),
            ):
                report = build_report(
                    Path(temporary), profile, "Alice", None, True,
                    offline_system={"limitaciones": []},
                )

        query.assert_not_called()
        self.assertEqual(report["credenciales_windows"]["estado"], "No consultado")
        self.assertFalse(report["credenciales_windows"]["elementos"])

    def test_offline_report_normalizes_none_collections_before_writing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "Users" / "Alice"
            profile.mkdir(parents=True)
            offline_system = {
                "adaptadores": None,
                "recursos_compartidos": None,
                "impresoras": None,
                "programas_no_microsoft": None,
                "office": {
                    "instalaciones": None,
                    "cuentas": None,
                    "activacion": None,
                },
                "limitaciones": None,
            }
            storage = {
                "volumenes": None,
                "discos_fisicos": None,
                "avisos": None,
            }
            with (
                patch("migration_app.reporting._connected_storage_inventory", return_value=storage),
                patch("migration_app.reporting._offline_certificate_files", return_value=[]),
                patch("migration_app.reporting._thunderbird_profiles", return_value=[]),
            ):
                report = build_report(
                    root, profile, "Alice", None, True,
                    offline_system=offline_system,
                )
                write_report(report, root / "00_Informe_Equipo")

        self.assertEqual(report["red"]["adaptadores"], [])
        self.assertEqual(report["recursos_compartidos"], [])
        self.assertEqual(report["impresoras"], [])
        self.assertEqual(report["programas_no_microsoft"], [])
        self.assertEqual(report["office"]["instalaciones"], [])
        self.assertEqual(report["almacenamiento"]["volumenes"], [])
        self.assertEqual(report["almacenamiento"]["avisos"], [])

    def test_support_scripts_include_credentials_to_review_without_passwords(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "package"
            credential_inventory = {
                "estado": "Consultado",
                "usuario": "Alice",
                "elementos": [{
                    "destino": r"\\files01\finance",
                    "tipo": "Contraseña de dominio",
                    "tipo_id": 2,
                    "usuario": "alice",
                }],
                "nota": "No se leyó ni guardó ninguna contraseña.",
            }
            create_support_scripts(
                destination,
                {
                    "programas_no_microsoft": [],
                    "red": {"unidades_mapeadas": []},
                    "recursos_compartidos": [],
                    "credenciales_windows": credential_inventory,
                },
                "Alice",
            )
            scripts = destination / "06_Scripts_Windows11"
            restore_script = (scripts / "Restaurar_Windows11.ps1").read_text(
                encoding="utf-8-sig",
            )
            network_script = (scripts / "Remapear_Red_Windows11.ps1").read_text(
                encoding="utf-8-sig",
            )
            restore_config = json.loads(
                (scripts / "restauracion_config.json").read_text(encoding="utf-8"),
            )
            network_config = json.loads(
                (scripts / "red_config.json").read_text(encoding="utf-8"),
            )

        self.assertEqual(restore_config["credenciales_windows"], credential_inventory)
        self.assertEqual(network_config["credenciales_windows"], credential_inventory)
        self.assertIn("$credential.destino", restore_script)
        self.assertIn("$credential.destino", network_script)
        self.assertIn("las contraseñas no se transfieren", restore_script)
        self.assertIn("las contraseñas no se transfieren", network_script)
        self.assertIn("nombres exactos registrados por Windows", network_script)
        self.assertNotIn("CredentialBlob", restore_config.__repr__())


class OutlookCompatibilityPolicyTests(unittest.TestCase):
    def test_legacy_and_nonstandard_package_psts_are_collected_without_ost(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            legacy = (
                package / "05_Outlook_Certificados" / "Archivos_PST_OST"
                / "Documents" / "Outlook Files"
            )
            current = package / "05_Outlook_Certificados" / "Archivos_PST"
            legacy.mkdir(parents=True)
            current.mkdir(parents=True)
            (legacy / "archive.pst").write_bytes(b"legacy archive")
            (legacy / "cache.ost").write_bytes(b"mail cache")
            (current / "archive.pst").write_bytes(b"second archive")
            (current / "duplicate.pst").write_bytes(b"second archive")

            items = _collect_pst_package_items(package, current)

        self.assertEqual(len(items), 2)
        destinations = [item["destino_relativo"] for item in items]
        self.assertEqual(len({name.casefold() for name in destinations}), 2)
        self.assertTrue(all(name.casefold().endswith(".pst") for name in destinations))
        self.assertTrue(any("Archivos_PST_OST" in item["origen"] for item in items))

    def test_pst_in_appdata_outlook_is_collected_even_when_not_in_archive_folder(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            pst = (
                package / "05_Outlook_Certificados" / "Datos_Outlook"
                / "Local" / "Microsoft" / "Outlook" / "buzon.pst"
            )
            pst.parent.mkdir(parents=True)
            pst.write_bytes(b"appdata outlook pst")

            items = _collect_pst_package_items(
                package,
                package / "05_Outlook_Certificados" / "Archivos_PST",
            )

            self.assertEqual(len(items), 1)
            self.assertIn("Datos_Outlook", items[0]["origen"])
            self.assertTrue(items[0]["destino_relativo"].casefold().endswith(".pst"))

    def test_psts_in_preserved_profile_and_outlook_paths_are_found_without_archive_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            profile_pst = (
                package / "03_Perfil" / "Alice" / "Documents"
                / "Archivos de Outlook" / "archivo.pst"
            )
            appdata_pst = (
                package / "05_Outlook_Certificados" / "Datos_Outlook"
                / "Local" / "Microsoft" / "Outlook" / "buzon.pst"
            )
            profile_pst.parent.mkdir(parents=True)
            appdata_pst.parent.mkdir(parents=True)
            profile_pst.write_bytes(b"profile pst")
            appdata_pst.write_bytes(b"appdata pst")
            archive_dir = (
                package / "05_Outlook_Certificados" / "Archivos_PST"
            )

            items = _collect_pst_package_items(package, archive_dir)
            expected_origins = {
                str(profile_pst.relative_to(package)),
                str(appdata_pst.relative_to(package)),
            }
            self.assertFalse(archive_dir.exists())

        self.assertEqual(
            {item["origen"] for item in items},
            expected_origins,
        )


class BrowserProfilePolicyTests(unittest.TestCase):
    def test_office_2007_package_marks_legacy_version_and_keeps_pst_restore_data(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "package"
            registry_dir = destination / "05_Outlook_Certificados" / "Perfiles_Registro"
            registry_dir.mkdir(parents=True)
            (registry_dir / "Outlook_12.reg").write_text(
                "Windows Registry Editor Version 5.00\n",
                encoding="utf-8",
            )
            pst_dir = (
                destination / "05_Outlook_Certificados" / "Archivos_PST_OST"
                / "Documents" / "Outlook Files"
            )
            pst_dir.mkdir(parents=True)
            (pst_dir / "archivo.pst").write_bytes(b"pst")
            (pst_dir / "cache.ost").write_bytes(b"ost")

            create_support_scripts(
                destination,
                {
                    "programas_no_microsoft": [],
                    "red": {"unidades_mapeadas": []},
                    "recursos_compartidos": [],
                },
                "Alice",
                source_profile_path=r"C:\Users\Alice",
            )
            scripts_dir = destination / "06_Scripts_Windows11"
            config = json.loads(
                (scripts_dir / "restauracion_config.json").read_text(encoding="utf-8"),
            )
            restore_script = (scripts_dir / "Restaurar_Windows11.ps1").read_text(
                encoding="utf-8-sig",
            )

        self.assertEqual(config["versiones_outlook_origen"], ["12.0"])
        self.assertEqual(len(config["registros_outlook"]), 1)
        self.assertEqual(len(config["archivos_outlook"]), 1)
        self.assertEqual(
            Path(config["archivos_outlook"][0]["destino_relativo"]).name,
            "archivo.pst",
        )
        self.assertIn("$modernOutlookInstalled", restore_script)
        self.assertIn("$skipOffice2007RegistryImport", restore_script)
        self.assertIn("if ($modernOutlookInstalled)", restore_script)
        self.assertIn(
            "if ($isOffice2007Registry -and $skipOffice2007RegistryImport)",
            restore_script,
        )
        self.assertIn("Office 2007 (12.0)", restore_script)
        self.assertIn("configure un perfil nuevo", restore_script)
        self.assertEqual(config["archivos_outlook"][0]["destino_relativo"], "archivo.pst")
        self.assertIn("function Get-TargetPstFiles", restore_script)
        self.assertIn("function Restore-PstFiles", restore_script)
        self.assertIn("Get-ProfileKnownFolder 'Documents'", restore_script)
        self.assertIn("Los archivos OST no se copian a Documentos", restore_script)
        self.assertLess(
            restore_script.index("Restore-PstFiles $packagePstFiles"),
            restore_script.index("$office2007RegistryFiles"),
        )


class BrowserProfilePolicyTests(unittest.TestCase):
    def test_restore_registers_chromium_profiles_without_existing_local_state(self):
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if not powershell:
            self.skipTest("PowerShell no está disponible para probar el script generado.")

        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "package"
            target_profile = Path(temporary) / "target-profile"
            target_profile.mkdir()
            browser_root = package / "04_AppData" / "Alice" / "Navegadores"
            chrome_root = browser_root / "Chrome"
            chrome_root.mkdir(parents=True)
            (chrome_root / "Local State").write_text(
                json.dumps({
                    "profile": {
                        "info_cache": {
                            "Default": {"name": None},
                        },
                    },
                }),
                encoding="utf-8",
            )
            default_profile = chrome_root / "Default"
            default_profile.mkdir()
            (default_profile / "Bookmarks").write_text(
                "Chrome:Default:Bookmarks",
                encoding="utf-8",
            )

            create_support_scripts(
                package,
                {
                    "programas_no_microsoft": [],
                    "red": {"unidades_mapeadas": []},
                    "recursos_compartidos": [],
                },
                "Alice",
            )
            scripts = package / "06_Scripts_Windows11"
            restore_script = (
                RESTORE_PS.replace(
                    "Get-Process -Name chrome, msedge, brave, firefox, thunderbird "
                    "-ErrorAction SilentlyContinue",
                    "Get-Process -Name __no_browser_process__ -ErrorAction SilentlyContinue",
                )
                .replace(
                    "$targetIsCurrent = $TargetProfile -ieq $activeProfile",
                    "$targetIsCurrent = $true",
                )
            )
            (scripts / "Restaurar_Windows11.ps1").write_text(
                restore_script,
                encoding="utf-8-sig",
            )

            result = subprocess.run(
                [
                    powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                    str(scripts / "Restaurar_Windows11.ps1"),
                    "-TargetProfile", str(target_profile),
                    "-PackageRoot", str(package),
                    "-NonInteractive", "-NoPause",
                    "-ConflictMode", "SkipAll",
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )

            local_state = (
                target_profile / "AppData" / "Local" / "Google" / "Chrome"
                / "User Data" / "Local State"
            )
            self.assertTrue(
                local_state.is_file(),
                result.stdout + result.stderr,
            )
            state = json.loads(local_state.read_text(encoding="utf-8"))

        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        self.assertEqual(
            state["profile"]["info_cache"]["Default"]["name"],
            "Default",
        )

    def test_report_notes_do_not_claim_firefox_credentials_are_copied(self):
        notes = " ".join((PASSWORD_NOTE, *NO_AUTOMATIZADO_ALTERNATIVAS))

        self.assertIn("no se copian logins.json ni key4.db", notes)
        self.assertIn("Firefox Sync", notes)
        self.assertIn("exportación CSV", notes)
        self.assertNotIn("Firefox: se copian logins.json", notes)

    def test_support_package_and_restore_script_exclude_cross_pc_secrets(self):
        chromium_safe = {
            "Bookmarks", "History", "Favicons", "Web Data", "Preferences",
        }
        firefox_safe = {
            "profiles.ini", "places.sqlite", "favicons.sqlite",
            "formhistory.sqlite", "prefs.js",
        }
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "package"
            browser_root = destination / "04_AppData" / "Alice" / "Navegadores"
            for browser in ("Chrome", "Edge", "Brave"):
                for profile_name in ("Default", "Profile 1", "Profile 2"):
                    profile = browser_root / browser / profile_name
                    filenames = (
                        set(chromium_safe)
                        if profile_name == "Default" else {"Bookmarks"}
                    )
                    if profile_name == "Default":
                        filenames |= {
                            "Login Data", "Login Data-wal", "Login Data-journal",
                            "Cookies", "Cookies-journal",
                        }
                    for filename in filenames:
                        file_path = profile / filename
                        file_path.parent.mkdir(parents=True, exist_ok=True)
                        file_path.write_text(filename, encoding="utf-8")
                    if profile_name == "Default":
                        cache_file = profile / "Cache" / "Bookmarks"
                        cache_file.parent.mkdir()
                        cache_file.write_text("cache", encoding="utf-8")
                system_profile = browser_root / browser / "System Profile"
                system_profile.mkdir(parents=True)
                (system_profile / "Bookmarks").write_text(
                    "system profile",
                    encoding="utf-8",
                )

            firefox_root = browser_root / "Firefox"
            profile = firefox_root / "Profiles" / "abc.default-release"
            profile.mkdir(parents=True)
            for filename in firefox_safe:
                file_path = (
                    firefox_root / filename if filename == "profiles.ini"
                    else profile / filename
                )
                file_path.write_text(filename, encoding="utf-8")
            for filename in ("logins.json", "key4.db"):
                (profile / filename).write_text("credential", encoding="utf-8")
            cache_file = profile / "Cache2" / "places.sqlite"
            cache_file.parent.mkdir()
            cache_file.write_text("cache", encoding="utf-8")
            second_firefox_profile = firefox_root / "Profiles" / "other.default"
            second_firefox_profile.mkdir(parents=True)
            (second_firefox_profile / "places.sqlite").write_text(
                "second profile", encoding="utf-8",
            )

            create_support_scripts(
                destination,
                {
                    "programas_no_microsoft": [],
                    "red": {"unidades_mapeadas": []},
                    "recursos_compartidos": [],
                },
                "Alice",
            )
            config = json.loads(
                (destination / "06_Scripts_Windows11" / "restauracion_config.json")
                .read_text(encoding="utf-8"),
            )

        browsers = config["navegadores"]
        for browser in ("Chrome", "Edge", "Brave"):
            names = {
                Path(item["destino_relativo"]).name
                for item in browsers[browser]["archivos"]
            }
            self.assertEqual(names, chromium_safe)
            self.assertEqual(
                {
                    Path(item["destino_relativo"]).parts[0]
                    for item in browsers[browser]["archivos"]
                },
                {"Default", "Profile 1", "Profile 2"},
            )
        firefox_names = {
            Path(item["destino_relativo"]).name
            for item in browsers["Firefox"]["archivos"]
        }
        self.assertEqual(firefox_names, firefox_safe)
        self.assertIn(
            "Profiles/other.default/places.sqlite",
            {
                str(Path(item["destino_relativo"])).replace("\\", "/")
                for item in browsers["Firefox"]["archivos"]
            },
        )
        self.assertIn("Login Data (-wal/-journal)", RESTORE_PS)
        self.assertIn("logins.json, key4.db", RESTORE_PS)
        self.assertIn("CloseMainWindow()", RESTORE_PS)
        self.assertIn("Stop-Process -Id $process.Id -Force", RESTORE_PS)
        self.assertIn("Import-PfxCertificate", RESTORE_PS)
        self.assertIn(
            "Get-Process -Name chrome, msedge, brave, firefox, thunderbird",
            RESTORE_PS,
        )
        self.assertIn("$thunderbirdDataConfigured", RESTORE_PS)
        self.assertIn(
            "$relativeParts[0] -match '^Profile \\d+$'",
            RESTORE_PS,
        )
        self.assertLess(
            RESTORE_PS.index(
                "Get-Process -Name chrome, msedge, brave, firefox, thunderbird",
            ),
            RESTORE_PS.index("$restoreBrowserProfilesAction = {"),
        )

    def test_restore_moves_psts_to_known_paths_and_cleans_identical_package_copies(self):
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh")
        if not powershell:
            self.skipTest("PowerShell no está disponible para probar el script generado.")

        chromium_files = ("Bookmarks", "History", "Favicons", "Web Data", "Preferences")
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary) / "package"
            target_profile = Path(temporary) / "target-profile"
            browser_root = package / "04_AppData" / "Alice" / "Navegadores"
            profile_definitions = {
                "Chrome": {
                    "Default": chromium_files,
                    "Profile 1": ("Bookmarks", "Preferences"),
                    "Profile 2": ("History",),
                },
                "Edge": {
                    "Default": chromium_files,
                    "Profile 1": ("Bookmarks", "Favicons"),
                },
                "Brave": {"Default": chromium_files},
            }
            browser_contents = {}
            for browser, profiles in profile_definitions.items():
                for profile_name, filenames in profiles.items():
                    profile = browser_root / browser / profile_name
                    profile.mkdir(parents=True)
                    for filename in filenames:
                        content = "{}:{}:{}".format(browser, profile_name, filename)
                        (profile / filename).write_text(content, encoding="utf-8")
                        browser_contents[(browser, profile_name, filename)] = content
            system_profile = browser_root / "Chrome" / "System Profile"
            system_profile.mkdir(parents=True)
            (system_profile / "Bookmarks").write_text(
                "Chrome:System Profile:Bookmarks",
                encoding="utf-8",
            )

            firefox_root = browser_root / "Firefox"
            firefox_root.mkdir(parents=True)
            (firefox_root / "profiles.ini").write_text(
                "[Profile0]\nPath=Profiles/old.default-release\n",
                encoding="utf-8",
            )
            browser_contents[("Firefox", "", "profiles.ini")] = (
                "[Profile0]\nPath=Profiles/old.default-release\n"
            )
            for profile_name in ("alpha.default-release", "beta.default"):
                profile = firefox_root / "Profiles" / profile_name
                profile.mkdir(parents=True)
                content = "Firefox:" + profile_name
                (profile / "places.sqlite").write_text(content, encoding="utf-8")
                browser_contents[("Firefox", profile_name, "places.sqlite")] = content

            legacy_psts = (
                package / "05_Outlook_Certificados" / "Archivos_PST_OST"
                / "Documents" / "Outlook Files"
            )
            legacy_psts.mkdir(parents=True)
            (legacy_psts / "archive.pst").write_bytes(b"archive one")
            nonstandard_psts = package / "extra-data" / "mail"
            nonstandard_psts.mkdir(parents=True)
            (nonstandard_psts / "archive.pst").write_bytes(b"archive two")
            identical_psts = package / "extra-data" / "backup"
            identical_psts.mkdir(parents=True)
            (identical_psts / "archive.pst").write_bytes(b"archive one")
            (nonstandard_psts / "mailbox.pst").write_bytes(b"mailbox")
            appdata_psts = package / "04_AppData" / "Alice" / "Roaming" / "Vendor"
            appdata_psts.mkdir(parents=True)
            (appdata_psts / "inbox.pst").write_bytes(b"appdata mailbox")
            outlook_appdata_psts = (
                package / "05_Outlook_Certificados" / "Datos_Outlook"
                / "Local" / "Microsoft" / "Outlook"
            )
            outlook_appdata_psts.mkdir(parents=True)
            (outlook_appdata_psts / "mailbox.pst").write_bytes(
                b"local outlook mailbox",
            )
            (outlook_appdata_psts / "mailbox.ost").write_bytes(
                b"local outlook cache",
            )
            program_psts = package / "Program Files" / "Vendor" / "Outlook"
            program_psts.mkdir(parents=True)
            (program_psts / "legacy.pst").write_bytes(b"program files mailbox")
            (nonstandard_psts / "cache.ost").write_bytes(b"not a PST")
            profile_pst_directory = (
                package / "03_Perfil" / "Alice" / "Documents" / "Archivos de Outlook"
            )
            profile_pst_directory.mkdir(parents=True)
            (profile_pst_directory / "mailbox.pst").write_bytes(
                b"profile mailbox",
            )
            registry_directory = (
                package / "05_Outlook_Certificados" / "Perfiles_Registro"
            )
            registry_directory.mkdir(parents=True)
            (registry_directory / "Outlook_16.reg").write_text(
                r"""Windows Registry Editor Version 5.00

[HKEY_CURRENT_USER\Software\Microsoft\Office\16.0\Outlook\Profiles\Outlook]
"AppDataMailbox"="C:\\Users\\Alice\\AppData\\Local\\Microsoft\\Outlook\\mailbox.pst"
"AppDataCache"="C:\\Users\\Alice\\AppData\\Local\\Microsoft\\Outlook\\mailbox.ost"
"DocumentsMailbox"="C:\\Users\\Alice\\Documents\\Archivos de Outlook\\mailbox.pst"
""",
                encoding="utf-8",
            )

            create_support_scripts(
                package,
                {
                    "programas_no_microsoft": [],
                    "red": {"unidades_mapeadas": []},
                    "recursos_compartidos": [],
                },
                "Alice",
            )
            scripts = package / "06_Scripts_Windows11"
            config = json.loads(
                (scripts / "restauracion_config.json").read_text(encoding="utf-8"),
            )
            config["carpetas_usuario"] = [{
                "origen": "03_Perfil\\Alice\\Documents",
                "destino": "%USERPROFILE%\\Documents",
            }]
            config["navegadores"]["Chrome"]["archivos"].append({
                "origen": "04_AppData\\Alice\\Navegadores\\Chrome"
                "\\System Profile\\Bookmarks",
                "destino_relativo": "System Profile\\Bookmarks",
            })
            config["perfil_origen"] = r"C:\Users\Alice"
            target_documents = target_profile / "Documentos"
            target_documents.mkdir(parents=True)
            target_outlook = target_documents / "Outlook Files"
            target_outlook.mkdir()
            existing_appdata_pst = (
                target_profile / "AppData" / "Roaming" / "Vendor" / "inbox.pst"
            )
            existing_appdata_pst.parent.mkdir(parents=True)
            existing_appdata_pst.write_bytes(b"appdata mailbox")
            (target_documents / "old-mail").mkdir()
            (target_documents / "old-mail" / "existing.pst").write_bytes(
                b"unrelated existing",
            )
            browser_target = (
                target_profile / "AppData" / "Local" / "Google" / "Chrome"
                / "User Data" / "Profile 1" / "Bookmarks"
            )
            browser_target.parent.mkdir(parents=True)
            browser_target.write_text("previous value", encoding="utf-8")
            chrome_user_data = browser_target.parents[1]
            (chrome_user_data / "Local State").write_text(
                json.dumps({
                    "profile": {
                        "info_cache": {
                            "Default": {"name": "Perfil existente"},
                        },
                        "last_used": "Default",
                    },
                    "preserved_setting": "keep",
                }),
                encoding="utf-8",
            )
            target_firefox_root = (
                target_profile / "AppData" / "Roaming" / "Mozilla" / "Firefox"
            )
            stale_firefox_profile = (
                target_firefox_root / "Profiles" / "old.default-release"
            )
            stale_firefox_profile.mkdir(parents=True)
            (stale_firefox_profile / "places.sqlite").write_text(
                "stale Firefox profile",
                encoding="utf-8",
            )
            (target_firefox_root / "profiles.ini").write_text(
                "[Profile0]\nPath=Profiles/old.default-release\n",
                encoding="utf-8",
            )

            registry_capture = Path(temporary) / "registry-import-capture.reg"
            restore_script = (
                RESTORE_PS.replace(
                    "Get-Process -Name chrome, msedge, brave, firefox, thunderbird "
                    "-ErrorAction SilentlyContinue",
                    "Get-Process -Name __no_browser_process__ -ErrorAction SilentlyContinue",
                )
                .replace(
                    "$targetIsCurrent = $TargetProfile -ieq $activeProfile",
                    "$targetIsCurrent = $true",
                )
                .replace(
                    "& reg.exe import $importPath",
                    """[System.IO.File]::AppendAllText(
  $env:RESTORE_TEST_IMPORT_CAPTURE,
  [System.IO.File]::ReadAllText($importPath) + [Environment]::NewLine,
  [System.Text.UTF8Encoding]::new($false)
)
$LASTEXITCODE = 0""",
                )
            )
            restore_path = scripts / "Restaurar_Windows11.ps1"
            restore_path.write_text(restore_script, encoding="utf-8-sig")
            (scripts / "restauracion_config.json").write_text(
                json.dumps(config, ensure_ascii=False), encoding="utf-8",
            )

            command = [
                powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                str(restore_path), "-TargetProfile", str(target_profile),
                "-PackageRoot", str(package), "-NonInteractive", "-NoPause",
                "-ConflictMode", "SkipAll",
            ]
            restore_environment = os.environ.copy()
            restore_environment["RESTORE_TEST_IMPORT_CAPTURE"] = str(registry_capture)
            for _run in range(2):
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=90,
                    env=restore_environment,
                )
                self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
            self.assertTrue(
                (target_profile / "AppData" / "Local" / "Google" / "Chrome"
                 / "User Data" / "Default" / "Bookmarks").is_file(),
                result.stdout + result.stderr,
            )
            chrome_user_data = (
                target_profile / "AppData" / "Local" / "Google" / "Chrome"
                / "User Data"
            )
            chrome_local_state = json.loads(
                (chrome_user_data / "Local State").read_text(encoding="utf-8"),
            )
            self.assertIn(
                "Profile 1",
                chrome_local_state["profile"]["info_cache"],
            )
            self.assertEqual(
                chrome_local_state["profile"]["info_cache"]["Default"]["name"],
                "Perfil existente",
            )
            self.assertEqual(
                chrome_local_state["profile"]["last_used"],
                "Default",
            )
            self.assertEqual(chrome_local_state["preserved_setting"], "keep")
            firefox_profiles_ini = (
                target_firefox_root / "profiles.ini"
            ).read_text(encoding="utf-8")
            self.assertNotIn("old.default-release", firefox_profiles_ini)
            self.assertIn("Path=Profiles", firefox_profiles_ini)
            self.assertFalse(
                (browser_root / "Chrome" / "Profile 1" / "Bookmarks").exists(),
            )
            self.assertFalse(
                (
                    target_profile / "AppData" / "Local" / "Google" / "Chrome"
                    / "User Data" / "System Profile" / "Bookmarks"
                ).exists(),
            )
            expected_browser_contents = {}
            browser_target_roots = {
                "Chrome": Path("Google/Chrome/User Data"),
                "Edge": Path("Microsoft/Edge/User Data"),
                "Brave": Path("BraveSoftware/Brave-Browser/User Data"),
            }
            for browser, profiles in profile_definitions.items():
                target_root = (
                    target_profile / "AppData" / "Local"
                    / browser_target_roots[browser]
                )
                for profile_name, filenames in profiles.items():
                    for filename in filenames:
                        expected_browser_contents[
                            target_root / profile_name / filename
                        ] = browser_contents[(browser, profile_name, filename)]
            firefox_target_root = (
                target_profile / "AppData" / "Roaming" / "Mozilla" / "Firefox"
            )
            expected_browser_contents[firefox_target_root / "profiles.ini"] = (
                "[Profile0]\nPath=Profiles\\alpha.default-release\n"
            )
            for profile_name in ("alpha.default-release", "beta.default"):
                expected_browser_contents[
                    firefox_target_root / "Profiles" / profile_name / "places.sqlite"
                ] = browser_contents[("Firefox", profile_name, "places.sqlite")]
            expected_browser_contents[browser_target] = (
                "Chrome:Profile 1:Bookmarks"
            )
            pst_files = sorted(target_outlook.glob("*.pst"))
            target_appdata_outlook = (
                target_profile / "AppData" / "Local" / "Microsoft" / "Outlook"
            )
            target_profile_pst = (
                target_documents / "Archivos de Outlook" / "mailbox.pst"
            )
            for path, content in expected_browser_contents.items():
                with self.subTest(path=path):
                    self.assertEqual(path.read_text(encoding="utf-8"), content)
            self.assertEqual(len(pst_files), 4)
            self.assertEqual(
                {path.read_bytes() for path in pst_files},
                {
                    b"archive one",
                    b"archive two",
                    b"mailbox",
                    b"program files mailbox",
                },
            )
            self.assertEqual(
                (target_appdata_outlook / "mailbox.pst").read_bytes(),
                b"local outlook mailbox",
            )
            self.assertEqual(
                (target_appdata_outlook / "mailbox.ost").read_bytes(),
                b"local outlook cache",
            )
            self.assertEqual(
                target_profile_pst.read_bytes(),
                b"profile mailbox",
            )
            self.assertEqual(
                existing_appdata_pst.read_bytes(),
                b"appdata mailbox",
            )
            self.assertFalse((appdata_psts / "inbox.pst").exists())
            self.assertFalse((outlook_appdata_psts / "mailbox.pst").exists())
            self.assertFalse((outlook_appdata_psts / "mailbox.ost").exists())
            self.assertFalse((profile_pst_directory / "mailbox.pst").exists())
            self.assertFalse((legacy_psts / "archive.pst").exists())
            self.assertFalse((nonstandard_psts / "archive.pst").exists())
            self.assertFalse((nonstandard_psts / "mailbox.pst").exists())
            self.assertFalse((identical_psts / "archive.pst").exists())
            self.assertFalse((program_psts / "legacy.pst").exists())
            self.assertTrue(any(
                path.name.startswith("archive_") for path in pst_files
            ), [path.name for path in pst_files])
            captured_registry = registry_capture.read_text(encoding="utf-8")
            self.assertEqual(
                captured_registry.count("Windows Registry Editor Version 5.00"),
                2,
            )
            appdata_registry_prefix = (
                target_profile.name + "\\"
                + str(target_appdata_outlook.relative_to(target_profile))
                + "\\"
            )
            profile_registry_pst = (
                target_profile.name + "\\"
                + str(target_profile_pst.relative_to(target_profile))
            )
            for expected_reference in (
                appdata_registry_prefix + "mailbox.pst",
                appdata_registry_prefix + "mailbox.ost",
                profile_registry_pst,
            ):
                with self.subTest(reference=expected_reference):
                    self.assertEqual(
                        captured_registry.count(
                            expected_reference.replace("\\", "\\\\"),
                        ),
                        2,
                    )
            self.assertNotIn(
                r"C:\\Users\\Alice\\Documents\\Archivos de Outlook\\mailbox.pst",
                captured_registry,
            )


class RestoreMaterialsTests(unittest.TestCase):
    def test_winget_helper_quotes_names_and_strips_injected_lines(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            _write_winget_helper(
                package,
                {"programas_no_microsoft": [{
                    "nombre": "Vendor 'App'\nwinget.exe uninstall --all",
                }]},
            )
            script = (
                package
                / "02_Programas_No_Microsoft"
                / "instalar_winget_sugerido.ps1"
            ).read_text(encoding="utf-8-sig")

        self.assertIn("winget.exe install --name 'Vendor ''App''", script)
        self.assertFalse(any(
            line.startswith("winget.exe uninstall")
            for line in script.splitlines()
        ))

    def test_consumes_only_a_validated_standalone_migration_package(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "Migracion_Origen"
            scripts = package / "06_Scripts_Windows11"
            scripts.mkdir(parents=True)
            (scripts / "Restaurar_Windows11.ps1").write_text("script", encoding="utf-8")
            (scripts / "restauracion_config.json").write_text("{}", encoding="utf-8")
            read_only_file = package / "datos.txt"
            read_only_file.write_text("dato", encoding="utf-8")
            read_only_file.chmod(0o444)

            self.assertTrue(delete_generated_package(package))
            self.assertFalse(package.exists())

    def test_rejects_incomplete_or_non_package_directories(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            unrelated = root / "Documentos"
            unrelated.mkdir()
            package = root / "Migracion_Incompleta"
            package.mkdir()

            self.assertFalse(delete_generated_package(unrelated))
            with self.assertRaises(ValueError):
                delete_generated_package(package)
            self.assertTrue(package.exists())

    def test_transfer_material_scan_ignores_diagnostic_and_manual_guide_reports(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            report_directory = package / "00_Informe_Equipo"
            report_directory.mkdir()
            (report_directory / "DIAGNOSTICO_FALLOS.txt").write_text(
                "Informe del equipo y correo de prueba.",
                encoding="utf-8",
            )
            (report_directory / "GUIA_PASOS_MANUALES.txt").write_text(
                "Ficha de red y correo de prueba.",
                encoding="utf-8",
            )

            materials = inspect_transfer_materials(package)

        self.assertEqual(materials["documentos"], [])

    def test_transfer_material_scan_skips_embedded_migration_packages(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            old_package = package / "03_Perfil" / "Usuario" / "Pictures" / "Migracion_Anterior"
            old_package.mkdir(parents=True)
            (old_package / "CORREO.txt").write_text(
                "No debe previsualizarse desde un paquete antiguo.",
                encoding="utf-8",
            )

            materials = inspect_transfer_materials(package)

        self.assertEqual(materials["documentos"], [])

    def test_transfer_material_scan_skips_windows_reparse_points(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            junction = package / "junction"
            junction.mkdir()
            (junction / "CORREO.txt").write_text(
                "No debe revisarse a través de una unión.",
                encoding="utf-8",
            )
            real_lstat = os.lstat

            def mark_as_reparse_point(path):
                if Path(path) == junction:
                    return SimpleNamespace(
                        st_mode=stat.S_IFDIR,
                        st_file_attributes=0x400,
                    )
                return real_lstat(path)

            with patch(
                "migration_app.support_scripts.os.lstat",
                side_effect=mark_as_reparse_point,
            ):
                materials = inspect_transfer_materials(package)

        self.assertEqual(materials["documentos"], [])

    def test_transfer_material_scan_bounds_walk_warnings(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)

            def walk_with_errors(root, onerror):
                for index in range(12):
                    onerror(OSError("inaccesible-{}".format(index), str(root)))
                yield str(root), [], []

            with patch("migration_app.support_scripts.os.walk", side_effect=walk_with_errors):
                materials = inspect_transfer_materials(package)

        self.assertEqual(materials["documentos"], [])
        self.assertEqual(len(materials["avisos"]), 1)
        self.assertIn("12 rutas", materials["avisos"][0])
        self.assertIn("inaccesible-0", materials["avisos"][0])
        self.assertNotIn("inaccesible-11", materials["avisos"][0])

    def test_transfer_material_scan_does_not_warn_for_missing_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)

            def walk_with_missing_paths(root, onerror):
                for index in range(12):
                    onerror(FileNotFoundError(
                        2,
                        "The system cannot find the file specified",
                        str(package / "missing-{}".format(index)),
                    ))
                yield str(root), [], []

            with patch(
                "migration_app.support_scripts.os.walk",
                side_effect=walk_with_missing_paths,
            ):
                materials = inspect_transfer_materials(package)

        self.assertEqual(materials["avisos"], [])

    def test_transfer_material_scan_skips_paths_over_length_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            (package / ("long-" * 8)).mkdir()
            path_limit = len(str(package)) + 5

            with patch(
                "migration_app.support_scripts.TRANSFER_SCAN_PATH_LIMIT",
                path_limit,
            ):
                materials = inspect_transfer_materials(package)

        self.assertTrue(any(
            "1 ruta(s) de más de {} caracteres".format(path_limit) in warning
            for warning in materials["avisos"]
        ))

    def test_transfer_material_scan_skips_outlook_executable(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            (package / "OUTLOOK.EXE").write_bytes(b"not migration data")
            is_file = Path.is_file
            checked_outlook_files = []

            def track_is_file(path):
                if path.name.casefold() == "outlook.exe":
                    checked_outlook_files.append(path)
                return is_file(path)

            with patch(
                "migration_app.support_scripts.Path.is_file",
                track_is_file,
            ):
                materials = inspect_transfer_materials(package)

        self.assertEqual(checked_outlook_files, [])
        self.assertEqual(materials["documentos"], [])
        self.assertEqual(materials["importaciones_navegador"], [])

    def test_transfer_materials_are_previewed_and_browser_imports_are_mapped(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            (package / "CORREO.txt").write_text(
                "Usuario correo: prueba@example.invalid\nContraseña: clave-de-prueba",
                encoding="utf-8",
            )
            report_dir = package / "00_Informe_Equipo"
            report_dir.mkdir()
            (report_dir / "INFORME_PC.txt").write_text(
                "Equipo: PC-PRUEBA\nIP: 192.0.2.10\nDNS: 192.0.2.53",
                encoding="utf-8",
            )
            chrome_dir = package / "Chrome"
            chrome_dir.mkdir()
            (chrome_dir / "Bookmarks.html").write_text(
                "<!doctype html><title>Marcadores</title>",
                encoding="utf-8",
            )
            firefox_dir = package / "Firefox"
            firefox_dir.mkdir()
            (firefox_dir / "Firefox_Passwords.csv").write_text(
                "url,username,password\nhttps://example.invalid,user,secret",
                encoding="utf-8",
            )

            materials = inspect_transfer_materials(package)

            documents = {
                Path(item["ruta"]).name: item["contenido"]
                for item in materials["documentos"]
            }
            imports = {
                (item["navegador"], item["tipo"])
                for item in materials["importaciones_navegador"]
            }

        self.assertIn("Usuario correo", documents["CORREO.txt"])
        self.assertIn("192.0.2.10", documents["INFORME_PC.txt"])
        self.assertEqual(imports, {
            ("Chrome", "marcadores"),
            ("Firefox", "contraseñas"),
        })
        self.assertNotIn("secret", "\n".join(documents.values()))

    def test_mail_appdata_config_requests_replacement(self):
        with tempfile.TemporaryDirectory() as temporary:
            package = Path(temporary)
            thunderbird = (
                package / "04_AppData" / "Alice" / "Roaming" / "Thunderbird"
            )
            thunderbird.mkdir(parents=True)
            (thunderbird / "profiles.ini").write_text("[Profile0]", encoding="utf-8")
            outlook = (
                package / "05_Outlook_Certificados" / "Datos_Outlook"
                / "Local" / "Microsoft" / "Outlook"
            )
            outlook.mkdir(parents=True)
            (outlook / "mapisvc.inf").write_text("data", encoding="utf-8")

            create_support_scripts(
                package,
                {
                    "programas_no_microsoft": [],
                    "red": {"unidades_mapeadas": []},
                    "recursos_compartidos": [],
                },
                "Alice",
            )
            config_path = (
                package / "06_Scripts_Windows11" / "restauracion_config.json"
            )
            config = json.loads(config_path.read_text(encoding="utf-8"))
            replacements = {
                item["destino_relativo"]
                for item in config["datos_appdata"]
                if item.get("reemplazar")
            }
            self.assertIn(r"Roaming\Thunderbird", replacements)
            self.assertIn(r"Local\Microsoft\Outlook", replacements)

    def test_restore_script_prompts_per_pfx_and_prepares_browser_imports(self):
        self.assertIn("$transferFiles | Where-Object { $_.Extension -ieq '.pfx' }", RESTORE_PS)
        self.assertIn("function Get-RestorePackageFiles([string]$Path)", RESTORE_PS)
        self.assertIn("function Move-RestoreDirectory(", RESTORE_PS)
        self.assertIn("-ReplaceExisting:$ReplaceExisting", RESTORE_PS)
        self.assertIn('$replaceExisting = [bool]$item.reemplazar', RESTORE_PS)
        self.assertIn("$entry.Name -like 'Migracion_*'", RESTORE_PS)
        self.assertIn("Se omite un paquete de migracion anidado", RESTORE_PS)
        self.assertIn("$entry.FullName.Length -gt 240", RESTORE_PS)
        self.assertNotIn("-File -Recurse", RESTORE_PS)
        self.assertIn('Read-Host "Contraseña para $relativePfxPath" -AsSecureString', RESTORE_PS)
        self.assertIn("[switch]$NonInteractive", RESTORE_PS)
        self.assertIn("PFX pendiente de importación manual", RESTORE_PS)
        self.assertIn("Moviendo archivo: $Source -> $Target", RESTORE_PS)
        self.assertIn("Move-Item -LiteralPath $Source -Destination $Target", RESTORE_PS)
        self.assertNotIn("-CopyOnly", RESTORE_PS)
        self.assertIn("Close-OutlookBeforeRestore", RESTORE_PS)
        self.assertIn("Update-FirefoxProfilesIni", RESTORE_PS)
        self.assertIn("function Get-RelativePathCompatible", RESTORE_PS)
        self.assertIn(
            "Get-RelativePathCompatible $FirefoxRoot $match[0].FullName",
            RESTORE_PS,
        )
        self.assertNotIn("[IO.Path]::GetRelativePath", RESTORE_PS)
        self.assertIn("PAQUETE_RESTANTE:", RESTORE_PS)
        self.assertIn("$configuredPstPaths = [System.Collections.Generic.HashSet[string]]", RESTORE_PS)
        self.assertIn("foreach ($item in @($config.archivos_outlook))", RESTORE_PS)
        self.assertIn("Move-RestoreFile $pst.FullName $target -ReplaceExisting", RESTORE_PS)
        self.assertIn("Restaurado correctamente [$script:CurrentCopyCategory]", RESTORE_PS)
        self.assertIn("function Register-RestoredChromiumProfiles", RESTORE_PS)
        self.assertIn("info_cache", RESTORE_PS)
        self.assertIn("fallos_detalle = @($script:FailureMessages.ToArray())", RESTORE_PS)
        self.assertIn("-CertStoreLocation Cert:\\CurrentUser\\My", RESTORE_PS)
        self.assertIn("-Password $password -Exportable", RESTORE_PS)
        self.assertNotIn("Contraseña única para todos", RESTORE_PS)
        self.assertNotIn("Confirm-AndCloseBrowsers", RESTORE_PS)
        self.assertIn("CloseMainWindow()", RESTORE_PS)
        self.assertIn("Stop-Process -Id $process.Id -Force", RESTORE_PS)
        self.assertIn("$excludedTopLevelDirectories", RESTORE_PS)
        self.assertIn("__TRASPASO_BROWSER_FORCE_CLOSE__:", RESTORE_PS)
        self.assertIn("El resto del paquete ya se ha procesado", RESTORE_PS)
        self.assertGreater(
            RESTORE_PS.index("& $restoreBrowserProfilesAction"),
            RESTORE_PS.index("Import-PfxCertificate"),
        )
        self.assertIn("Move-RestoreFile $source $target -ReplaceExisting", RESTORE_PS)
        self.assertIn("Marcadores HTML pendientes", RESTORE_PS)
        self.assertNotIn("Start-Process -FilePath", RESTORE_PS)
        self.assertIn("ni se copia al Escritorio", RESTORE_PS)

    def test_generated_restore_script_is_utf8_and_has_correct_accents(self):
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "package"
            create_support_scripts(
                destination,
                {
                    "programas_no_microsoft": [],
                    "red": {"unidades_mapeadas": []},
                    "recursos_compartidos": [],
                },
                "Prueba",
                source_profile_path=Path("E:/Perfiles/Prueba"),
            )
            restore_path = (
                destination / "06_Scripts_Windows11" / "Restaurar_Windows11.ps1"
            )
            raw = restore_path.read_bytes()
            script = raw.decode("utf-8-sig")
            programs_dir = destination / "02_Programas_No_Microsoft"
            config = json.loads(
                (destination / "06_Scripts_Windows11" / "restauracion_config.json")
                .read_text(encoding="utf-8")
            )
            program_paths = config["programas_no_microsoft"]
            winget_helper_exists = (
                programs_dir / "instalar_winget_sugerido.ps1"
            ).is_file()

        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertIn("Contraseña para", script)
        self.assertIn("Se omitió la importación directa", script)
        self.assertNotIn("Ã", script)
        self.assertNotIn("\ufffd", script)
        self.assertNotIn("\u00c3", script)
        self.assertNotIn("\u00c2", script)
        self.assertEqual(program_paths["directorio"], "02_Programas_No_Microsoft")
        self.assertEqual(
            program_paths["inventario"],
            "02_Programas_No_Microsoft\\inventario.json",
        )
        self.assertEqual(
            program_paths["script_winget"],
            "02_Programas_No_Microsoft\\instalar_winget_sugerido.ps1",
        )
        self.assertTrue(winget_helper_exists)
        self.assertEqual(config["perfil_origen"], str(Path("E:/Perfiles/Prueba")))
        self.assertIn("$config.perfil_origen", script)


if __name__ == "__main__":
    unittest.main()
