"""Edit workflow-local equipment settings directly from the laboratory floor."""
import FreeSimpleGUI as sg
from app.system.storage import WorkflowDocument
from app.system.workflow_editor import (WorkflowEditorController, _show_equipment_node_dialog,
                                        _show_node_form_dialog)
from app.ui_styles import create_window


def ensure_floor_equipment_node(project, workflow, equipment_id):
    """Reuse a physical station's step, or register it in this workflow."""
    nodes = [n for n in workflow.graph.iter_nodes()
             if n.metadata.get('equipment_id') == equipment_id]
    if nodes:
        return nodes[0]
    controller = WorkflowEditorController(
        current_document=WorkflowDocument('floor', 'Floor workflow', workflow),
        on_change=project.mark_dirty, equipment_instances=project.floor.equipment_instances)
    node_id = controller.add_equipment_node(equipment_id)
    return workflow.get_node(node_id)


def connect_floor_equipment(project, workflow, equipment_id, *, parent=None):
    """Choose explicit workflow steps before adding a directional connection."""
    sources = [n for n in workflow.graph.iter_nodes()
               if n.metadata.get('equipment_id') == equipment_id]
    if len(sources) > 1:
        labels = {f'{n.widget.name} [{n.node_id}]': n for n in sources}
        picker = create_window('Choose Equipment Step', [
            [sg.Text('Choose the step whose outgoing connections you want to edit:')],
            [sg.Combo(list(labels), default_value=next(iter(labels)), key='step', readonly=True, size=(55, 1))],
            [sg.Button('Edit'), sg.Button('Cancel')]], parent=parent, modal=True)
        try:
            event, values = picker.read()
            if event != 'Edit':
                return False
            source = labels[values['step']]
        finally:
            picker.close()
    else:
        source = sources[0] if sources else None
    instance = next((item for item in project.floor.equipment_instances if item.instance_id == equipment_id), None)
    if (source and source.metadata.get('terminal_output')) or (instance and instance.equipment_type == 'reporting_station'):
        sg.popup_ok('Reporting Station is the end of the workflow and has no outgoing connections.',
                    title='Outgoing Connections', keep_on_top=True)
        return False
    choices = {}
    for node in workflow.graph.iter_nodes():
        if node is source:
            continue
        station_id = node.metadata.get('equipment_id') or node.metadata.get('attend_equipment_id')
        station = f' / {station_id}' if station_id else ''
        choices[f'{node.widget.name}{station} [{node.node_id}]'] = ('node', node.node_id)
    bound = {n.metadata.get('equipment_id') for n in workflow.graph.iter_nodes()}
    for item in project.floor.equipment_instances:
        if item.instance_id != equipment_id and item.instance_id not in bound:
            choices[f'Floor equipment [{item.instance_id}]'] = ('equipment', item.instance_id)
    outgoing = {edge.target for edge in workflow.graph.outgoing_edges(source.node_id)} if source else set()
    rows = [[sg.Checkbox(label, key=('target', label), default=kind == 'node' and ref_id in outgoing)]
            for label, (kind, ref_id) in choices.items()]
    dialog = create_window('Outgoing Connections', [
        [sg.Text(f'From: {equipment_id}' + (f' / {source.widget.name}' if source else ''))],
        [sg.Text('Check outgoing destinations. Uncheck a destination to remove its connection.')],
        [sg.Column(rows, size=(540, min(300, max(70, len(rows) * 30))),
                   scrollable=True, vertical_scroll_only=True)],
        [sg.Text('Save applies these connections. Save Project keeps them on disk.')],
        [sg.Button('Save'), sg.Button('Cancel')]], parent=parent, modal=True)
    try:
        event, values = dialog.read()
        if event != 'Save':
            return False
        targets = [ref for label, ref in choices.items() if values.get(('target', label), False)]
        if source is None and not targets:
            return False
        if source is None:
            source = ensure_floor_equipment_node(project, workflow, equipment_id)
        target_ids = {ensure_floor_equipment_node(project, workflow, ref_id).node_id
                      if kind == 'equipment' else ref_id for kind, ref_id in targets}
        for target_id in outgoing - target_ids:
            workflow.graph.disconnect_nodes(source.node_id, target_id)
        for target_id in target_ids - outgoing:
            workflow.graph.connect_nodes(source.node_id, target_id)
        if target_ids != outgoing:
            project.mark_dirty()
        return True
    finally:
        dialog.close()


def edit_floor_equipment(project, workflow, equipment_id, *, parent=None):
    nodes = [n for n in workflow.graph.iter_nodes()
             if n.metadata.get('equipment_id') == equipment_id
             or n.metadata.get('attend_equipment_id') == equipment_id]
    if not nodes:
        sg.popup_ok('This equipment has no settings in the selected workflow.\n'
                    'Connect it in Edit Workflow first.', title='Edit Equipment', keep_on_top=True)
        return False
    node = nodes[0]
    if len(nodes) > 1:
        labels = {f'{n.widget.name} [{n.node_id}]': n for n in nodes}
        dialog = create_window('Choose Equipment Step', [
            [sg.Text('This station is used by multiple steps. Choose settings to edit:')],
            [sg.Combo(list(labels), default_value=next(iter(labels)), key='step', readonly=True, size=(55, 1))],
            [sg.Button('Edit'), sg.Button('Cancel')]], parent=parent, modal=True)
        try:
            event, values = dialog.read()
            if event != 'Edit':
                return False
            node = labels[values['step']]
        finally:
            dialog.close()
    controller = WorkflowEditorController(
        current_document=WorkflowDocument('floor', 'Floor workflow', workflow),
        on_change=project.mark_dirty, equipment_instances=project.floor.equipment_instances)
    controller.selected_node_id = node.node_id
    if node.kind == 'equipment':
        settings = _show_equipment_node_dialog(controller, node)
        if settings is None:
            return False
        controller.bind_selected_equipment(**settings)
    else:
        settings = _show_node_form_dialog(node, controller.equipment_choices(), controller.configure_node_staff,
                                         active_scenario_name=workflow.active_scenario.name if workflow.active_scenario else None)
        if settings is None:
            return False
        controller.update_node_from_form(node.node_id, **settings)
    return True
