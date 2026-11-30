import asyncio
import unittest
from types import SimpleNamespace

from migration_app.ui import MigrationApp


class ExitConfirmationTests(unittest.TestCase):
    def test_confirming_exit_closes_the_window(self):
        closed = False
        dialog_popped = False

        async def close_window():
            nonlocal closed
            closed = True

        def pop_dialog():
            nonlocal dialog_popped
            dialog_popped = True

        app = MigrationApp.__new__(MigrationApp)
        app._exit_confirmation_open = True
        app.page = SimpleNamespace(
            pop_dialog=pop_dialog,
            window=SimpleNamespace(prevent_close=True, close=close_window),
        )

        asyncio.run(app._close_application(None))

        self.assertFalse(app._exit_confirmation_open)
        self.assertTrue(dialog_popped)
        self.assertFalse(app.page.window.prevent_close)
        self.assertTrue(closed)
