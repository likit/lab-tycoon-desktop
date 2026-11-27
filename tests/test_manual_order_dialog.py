"""Check dialog initialization without loading database configuration or Tk."""
import ast
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch


class ManualOrderDialogTests(unittest.TestCase):
    def test_startup_initializes_both_searches_and_cancel_cleans_up(self):
        path = Path(__file__).resolve().parents[1] / 'app/system/manual_order_ui.py'
        tree = ast.parse(path.read_text())
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                        and node.name == 'new_manual_order')
        session = MagicMock()
        patients = MagicMock()
        patients.all.return_value = [SimpleNamespace(id=1, hn='HN1', fullname='Alice Patient')]
        session.scalars.side_effect = [patients, [SimpleNamespace(id=2, fullname='Doctor Smith')], []]
        session_factory = MagicMock()
        session_factory.return_value.__enter__.return_value = session
        window = MagicMock()
        window.read.return_value = ('Cancel', {})
        namespace = dict(ensure_schema=MagicMock(), Session=session_factory, engine=object(),
                         Customer=MagicMock(), Doctor=MagicMock(), Test=MagicMock(),
                         select=MagicMock(), sg=MagicMock(WIN_CLOSED='closed'),
                         create_window=MagicMock(return_value=window))
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), 'exec'), namespace)
        with patch('app.searchable_combo.attach_suggestions') as attach:
            self.assertIsNone(namespace['new_manual_order']())
        self.assertEqual(attach.call_args_list[0].args[1],
                         {'HN1 — Alice Patient (ID 1)': 'hn1 alice patient'})
        self.assertEqual(attach.call_args_list[1].args[1],
                         {'Doctor Smith (ID 2)': 'doctor smith (id 2)'})
        self.assertEqual(attach.return_value.destroy.call_count, 2)
        window.close.assert_called_once()
