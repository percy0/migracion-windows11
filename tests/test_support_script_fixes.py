import unittest

from migration_app.support_scripts import RESTORE_PS


class SupportScriptFixTests(unittest.TestCase):
    def test_restore_script_recreates_invalid_chromium_local_state(self):
        self.assertIn(
            "$state = $null",
            RESTORE_PS,
        )
        self.assertIn(
            "Add-RestoreWarning (",
            RESTORE_PS,
        )
        self.assertIn(
            "$state.profile -isnot [pscustomobject]",
            RESTORE_PS,
        )

    def test_restore_script_uses_safe_chromium_profile_metadata(self):
        self.assertIn(
            "[System.Collections.Generic.Dictionary[string, object]]::new",
            RESTORE_PS,
        )
        self.assertIn(
            "$profileInfo.ContainsKey($profileDirectory)",
            RESTORE_PS,
        )
        self.assertNotIn(
            "$profileInfo | Add-Member -MemberType NoteProperty",
            RESTORE_PS,
        )

    def test_restore_script_retries_restored_file_verification(self):
        self.assertIn(
            "for ($attempt = 0; $attempt -lt 20; $attempt++)",
            RESTORE_PS,
        )
        self.assertIn(
            "Start-Sleep -Milliseconds 250",
            RESTORE_PS,
        )
        self.assertIn(
            "$sourceHash -ne $restoredHash",
            RESTORE_PS,
        )
        self.assertIn(
            "Remove-Item -LiteralPath $Target -Force -ErrorAction Stop",
            RESTORE_PS,
        )

    def test_restore_script_normalizes_browser_and_outlook_attributes(self):
        self.assertIn(
            "[switch]$BrowserProfile",
            RESTORE_PS,
        )
        self.assertIn(
            "$BrowserProfile -or",
            RESTORE_PS,
        )
        self.assertIn(
            "[IO.FileAttributes]::Archive",
            RESTORE_PS,
        )
        self.assertIn(
            "Move-RestoreFile $source $target -ReplaceExisting -BrowserProfile",
            RESTORE_PS,
        )
