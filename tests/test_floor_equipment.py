"""Floor equipment editing updates the project workflow through existing forms."""
import unittest
from unittest.mock import patch, Mock
from app.demo_project import create_demo_project
from app.system.floor_equipment import (edit_floor_equipment, ensure_floor_equipment_node,
                                        connect_floor_equipment)


class FloorEquipmentTests(unittest.TestCase):
    def test_outgoing_connections_reopen_checked_and_survive_project_save(self):
        from app.project_serializer import ProjectSerializer
        from pathlib import Path
        import tempfile
        project = create_demo_project()
        project.workflow = type(project.workflow)()
        source = ensure_floor_equipment_node(project, project.workflow, 'CENT-001')
        target = ensure_floor_equipment_node(project, project.workflow, 'CHEM-001')
        label = f'{target.widget.name} / CHEM-001 [{target.node_id}]'
        window = Mock()
        window.read.return_value = ('Save', {('target', label): True,
                                               ('target', 'Floor equipment [REPORT-001]'): True})
        with patch('app.system.floor_equipment.create_window', return_value=window):
            self.assertTrue(connect_floor_equipment(project, project.workflow, 'CENT-001'))
        self.assertEqual(len(project.workflow.graph.outgoing_edges(source.node_id)), 2)
        with tempfile.TemporaryDirectory() as directory:
            serializer = ProjectSerializer()
            loaded = serializer.load(serializer.save(project, Path(directory) / 'connections.ltp'))
        self.assertEqual(len(loaded.workflow.graph.outgoing_edges(source.node_id)), 2)
        before = loaded.workflow.to_dict()
        window.read.return_value = ('Cancel', {})
        with patch('app.system.floor_equipment.create_window', return_value=window), \
             patch('app.system.floor_equipment.sg.Checkbox', wraps=__import__('FreeSimpleGUI').Checkbox) as checkbox:
            self.assertFalse(connect_floor_equipment(loaded, loaded.workflow, 'CENT-001'))
        checked = [call.args[0] for call in checkbox.call_args_list if call.kwargs['default']]
        self.assertIn(label, checked)
        self.assertEqual(len(checked), 2)
        self.assertTrue(all(call.kwargs['key'][0] == 'target' for call in checkbox.call_args_list))
        self.assertEqual(loaded.workflow.to_dict(), before)

    def test_unchecking_removes_only_source_outgoing_connections(self):
        project = create_demo_project()
        workflow = type(project.workflow)()
        source = ensure_floor_equipment_node(project, workflow, 'CENT-001')
        target = ensure_floor_equipment_node(project, workflow, 'CHEM-001')
        incoming = workflow.create_node('Reception')
        workflow.graph.connect_nodes(incoming.node_id, source.node_id)
        workflow.graph.connect_nodes(source.node_id, target.node_id)
        window = Mock()
        window.read.return_value = ('Save', {})
        with patch('app.system.floor_equipment.create_window', return_value=window):
            self.assertTrue(connect_floor_equipment(project, workflow, 'CENT-001'))
        self.assertEqual(workflow.graph.outgoing_edges(source.node_id), [])
        self.assertEqual(len(workflow.graph.incoming_edges(source.node_id)), 1)

    def test_cancel_does_not_register_unbound_source(self):
        project = create_demo_project()
        workflow = type(project.workflow)()
        window = Mock()
        window.read.return_value = ('Cancel', {})
        with patch('app.system.floor_equipment.create_window', return_value=window):
            self.assertFalse(connect_floor_equipment(project, workflow, 'CENT-001'))
        self.assertEqual(workflow.graph.iter_nodes(), [])

    def test_reporting_station_cannot_add_outgoing_connections(self):
        project = create_demo_project()
        with patch('app.system.floor_equipment.sg.popup_ok'), \
             patch('app.system.floor_equipment.create_window') as window:
            self.assertFalse(connect_floor_equipment(project, project.workflow, 'REPORT-001'))
        window.assert_not_called()

    def test_selected_analyzer_settings_update_and_mark_project_dirty(self):
        project = create_demo_project()
        project.is_dirty = False
        settings = dict(equipment_id='CHEM-001', throughput=40, human_throughput=60,
                        capacity=2, required_staff=1, description='Updated', enabled=True)
        with patch('app.system.floor_equipment._show_equipment_node_dialog', return_value=settings):
            self.assertTrue(edit_floor_equipment(project, project.workflow, 'CHEM-001'))
        node = next(n for n in project.workflow.graph.iter_nodes() if n.metadata.get('equipment_id') == 'CHEM-001')
        self.assertEqual(node.widget.throughput, 40)
        self.assertEqual(node.widget.capacity, 2)
        self.assertTrue(project.is_dirty)

    def test_cancel_leaves_equipment_unchanged(self):
        project = create_demo_project()
        before = project.workflow.to_dict()
        with patch('app.system.floor_equipment._show_equipment_node_dialog', return_value=None):
            self.assertFalse(edit_floor_equipment(project, project.workflow, 'CENT-001'))
        self.assertEqual(project.workflow.to_dict(), before)

    def test_shared_station_prompts_for_step_before_editing(self):
        project = create_demo_project()
        window = Mock()
        window.read.return_value = ('Cancel', {})
        with patch('app.system.floor_equipment.create_window', return_value=window), \
             patch('app.system.floor_equipment._show_equipment_node_dialog') as edit:
            self.assertFalse(edit_floor_equipment(project, project.workflow, 'REPORT-001'))
            edit.assert_not_called()
            window.close.assert_called_once()
