import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from app.searchable_combo import attach_suggestions


class SearchableComboTests(unittest.TestCase):
    def setUp(self):
        self.combo = MagicMock()
        self.combo.get.return_value = ''
        self.combo.winfo_rooty.return_value = 20
        self.combo.winfo_rootx.return_value = 10
        self.combo.winfo_height.return_value = 25
        self.combo.winfo_width.return_value = 400
        self.combo.winfo_screenheight.return_value = 900
        self.callbacks = {}
        self.combo.bind.side_effect = lambda event, callback, **kw: self.callbacks.update({event: callback})
        self.popup = MagicMock()
        self.listing = MagicMock()
        self.listing.winfo_reqheight.return_value = 100
        self.records = {'HN001 — Alice': 'hn001 alice', 'HN002 — Bob': 'hn002 bob'}
        with patch('app.searchable_combo.tk.Toplevel', return_value=self.popup), patch('app.searchable_combo.ttk.Frame'), patch('app.searchable_combo.tk.Listbox', return_value=self.listing), patch('app.searchable_combo.ttk.Scrollbar'):
            attach_suggestions(self.combo, self.records)
        self.popup.reset_mock()

    def type_text(self, text):
        self.combo.get.return_value = text
        self.callbacks['<KeyRelease>'](SimpleNamespace(keysym='a'))

    def test_typing_opens_filtered_matches_without_taking_focus(self):
        self.type_text('ALIce')
        self.combo.configure.assert_called_with(values=['HN001 — Alice'])
        self.popup.deiconify.assert_called_once()
        self.combo.focus_set.assert_not_called()
        self.popup.focus_set.assert_not_called()
        self.popup.grab_set.assert_not_called()
        self.type_text('002')
        self.combo.configure.assert_called_with(values=['HN002 — Bob'])

    def test_no_match_and_clear_hide_popup(self):
        self.type_text('unknown')
        self.popup.withdraw.assert_called_once()
        self.popup.deiconify.assert_not_called()
        self.type_text('')
        self.combo.configure.assert_called_with(values=list(self.records))

    def test_arrow_and_enter_choose_explicit_patient(self):
        self.type_text('alice')
        self.popup.winfo_viewable.return_value = True
        self.listing.curselection.return_value = ()
        self.listing.size.return_value = 1
        self.assertEqual(self.callbacks['<Down>'](SimpleNamespace(keysym='Down')), 'break')
        self.listing.selection_set.assert_called_with(0)
        self.listing.curselection.return_value = (0,)
        self.listing.get.return_value = 'HN001 — Alice'
        self.assertEqual(self.callbacks['<Return>'](None), 'break')
        self.combo.set.assert_called_with('HN001 — Alice')
        self.combo.event_generate.assert_called_with('<<ComboboxSelected>>')
        self.popup.withdraw.assert_called()
