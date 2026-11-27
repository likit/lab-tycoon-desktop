"""Regression checks for vertical form geometry and wheel event handling."""
import unittest
from unittest.mock import MagicMock

from app.ui_styles import lock_column_to_vertical_scroll


class TestFormScrollingTests(unittest.TestCase):
    def setUp(self):
        self.frame = MagicMock()
        self.root = MagicMock()
        self.frame.canvas.winfo_width.return_value = 760
        self.frame.TKFrame.winfo_reqheight.return_value = 1200
        lock_column_to_vertical_scroll(self.frame, self.root)

    def test_content_and_scroll_region_match_viewport_width(self):
        canvas = self.frame.canvas
        canvas.itemconfigure.assert_called_with(self.frame.frame_id, width=760, anchor='nw')
        canvas.coords.assert_called_with(self.frame.frame_id, 0, 0)
        canvas.configure.assert_called_with(confine=True, scrollregion=(0, 0, 760, 1200))
        canvas.xview_moveto.assert_called_with(0)
        canvas.yview_moveto.assert_not_called()

    def test_resize_updates_width_and_preserves_vertical_position(self):
        callback = self.frame.canvas.bind.call_args.args[1]
        self.frame.canvas.winfo_width.return_value = 900
        self.frame.canvas.reset_mock()
        callback(None)
        self.frame.canvas.configure.assert_called_with(confine=True, scrollregion=(0, 0, 900, 1200))
        self.frame.canvas.yview_moveto.assert_not_called()
        self.frame.TKFrame.bind.assert_called_once_with('<Configure>', callback, add='+')

    def test_sideways_wheel_is_stopped_before_global_bindings(self):
        self.assertEqual([call.args[0] for call in self.root.bind.call_args_list],
                         ['<Shift-MouseWheel>', '<Shift-Button-4>', '<Shift-Button-5>'])
        for call in self.root.bind.call_args_list:
            self.assertEqual(call.args[1](object()), 'break')
        self.frame.canvas.reset_mock()
        self.frame.xscroll(object())
        self.frame.canvas.xview_scroll.assert_not_called()
        self.root.bind_all.assert_not_called()
