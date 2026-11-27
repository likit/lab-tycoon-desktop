"""Manual LIS order and collection requirement dialogs."""
import webbrowser
from pathlib import Path

import FreeSimpleGUI as sg
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.auth.windows import session_manager
from app.system.models import Customer, Doctor, Test, User, engine
from app.system.manual_orders import Container, test_containers, ensure_schema, create_manual_order, labels_html
from app.ui_styles import create_window


def print_labels(order_ids):
    content = labels_html(order_ids)
    filename = sg.popup_get_file('Save printable barcode labels', save_as=True,
        default_extension='.html', file_types=(('HTML', '*.html'),))
    if not filename:
        return None
    path = Path(filename).resolve()
    path.write_text(content, encoding='utf-8')
    opened = webbrowser.open(path.as_uri())
    return path, opened


def configure_containers():
    ensure_schema()
    with Session(engine) as session:
        user = session.scalar(select(User).where(User.username == session_manager.current_user))
        if user is None or not user.has_role('admin'):
            sg.popup_error('An administrator must configure container requirements.')
            return
        tests = {f'{t.code} — {t.label}': t.id for t in session.scalars(select(Test).where(Test.active.is_(True)).order_by(Test.code))}
    layout = [[sg.Text('Test'), sg.Combo(list(tests), key='test', readonly=True, enable_events=True, size=(55, 1))],
        [sg.Text('Select every required container. Multiple selections mean ALL are required.')],
        [sg.Listbox([], key='containers', select_mode=sg.LISTBOX_SELECT_MODE_MULTIPLE, size=(70, 12))],
        [sg.Input(key='name', size=(40, 1)), sg.Button('Add container')],
        [sg.Button('Save requirements'), sg.Button('Close')]]
    window = create_window('Container requirements', layout, modal=True, finalize=True)
    def refresh(test_id=None):
        with Session(engine) as session:
            containers = {c.name: c.id for c in session.scalars(select(Container).order_by(Container.name))}
            selected = set(session.scalars(select(test_containers.c.container_id).where(test_containers.c.test_id == test_id))) if test_id else set()
        window['containers'].update(values=list(containers), set_to_index=[i for i, name in enumerate(containers) if containers[name] in selected])
        return containers
    containers = refresh()
    try:
        while True:
            event, values = window.read()
            if event in (sg.WIN_CLOSED, 'Close'):
                break
            try:
                if event == 'test':
                    containers = refresh(tests.get(values['test']))
                elif event == 'Add container':
                    name = values['name'].strip()
                    if not name:
                        raise ValueError('Enter a container name, including additive where applicable.')
                    with Session(engine) as session, session.begin():
                        session.add(Container(name=name))
                    window['name'].update('')
                    containers = refresh(tests.get(values['test']))
                elif event == 'Save requirements':
                    test_id = tests.get(values['test'])
                    if not test_id or not values['containers']:
                        raise ValueError('Select a test and at least one required container.')
                    with Session(engine) as session, session.begin():
                        session.execute(delete(test_containers).where(test_containers.c.test_id == test_id))
                        session.execute(test_containers.insert(), [{'test_id': test_id, 'container_id': containers[name]} for name in values['containers']])
                    sg.popup_ok('Container requirements saved.')
            except Exception as exc:
                sg.popup_error(str(exc))
    finally:
        window.close()


def _validate_order_snapshot(patient_label, doctor_label, test_labels, patient_id,
                             doctor_id, test_ids):
    """Reject selections whose displayed identity changed after the form opened."""
    with Session(engine) as session:
        patient = session.get(Customer, patient_id)
        if patient is None or patient_label != f'{patient.hn} — {patient.fullname} (ID {patient.id})':
            raise ValueError('The selected patient changed while this form was open. Close and reopen the order form, then select the patient again.')
        if doctor_id is not None:
            doctor = session.get(Doctor, doctor_id)
            if doctor is None or doctor_label != f'{doctor.fullname} (ID {doctor.id})':
                raise ValueError('The selected doctor changed while this form was open. Close and reopen the order form, then select the doctor again.')
        current_tests = {test.id: test for test in session.scalars(
            select(Test).where(Test.id.in_(test_ids), Test.active.is_(True)))}
        if len(current_tests) != len(test_ids) or any(
                test_labels[test_id] != f'{current_tests[test_id].code} — {current_tests[test_id].label}'
                for test_id in test_ids):
            raise ValueError('One or more selected tests changed while this form was open. Close and reopen the order form, then select the tests again.')


def new_manual_order():
    ensure_schema()
    with Session(engine) as session:
        patient_records = session.scalars(select(Customer).order_by(Customer.hn)).all()
        patients = {f'{c.hn} — {c.fullname} (ID {c.id})': c.id for c in patient_records}
        patient_search = {f'{c.hn} — {c.fullname} (ID {c.id})':
                          f'{c.hn} {c.fullname}'.casefold() for c in patient_records}
        doctors = {'': None, **{f'{d.fullname} (ID {d.id})': d.id for d in session.scalars(select(Doctor).order_by(Doctor.fullname))}}
        doctor_search = {label: label.casefold() for label in doctors if label}
        tests = {f'{t.code} — {t.label}': t.id for t in session.scalars(select(Test).where(Test.active.is_(True)).order_by(Test.code))}
    layout = [
        [sg.Text('Patient / HN', size=(16, 1)),
         sg.Combo(list(patients), key='patient', readonly=False, size=(55, 1),
                  tooltip='Type a name or HN, then click a match or use Down and Enter.')],
        [sg.Text('Doctor (optional)', size=(16, 1)),
         sg.Combo(list(doctors), key='doctor', readonly=False, size=(55, 1),
                  tooltip='Type a doctor name, then click a match or use Down and Enter. Leave blank if not required.')],
        [sg.Text('Priority', size=(16, 1)),
         sg.Combo(['routine', 'urgent'], default_value='routine', key='priority', readonly=True)],
        [sg.Text('Select tests (click to select or deselect):')],
        [sg.Listbox(list(tests), key='tests', select_mode=sg.LISTBOX_SELECT_MODE_MULTIPLE, size=(85, 18), enable_events=True)],
        [sg.Text('Select one or more tests to review required containers.', key='requirements', size=(85, 5))],
        [sg.Button('Create order', key='create_order', disabled=True),
         sg.Button('Create and print labels', key='create_print', disabled=True),
         sg.Button('Cancel')]]
    window = create_window('New Order', layout, modal=True, finalize=True)
    from app.searchable_combo import attach_suggestions
    patient_suggestions = attach_suggestions(window['patient'].Widget, patient_search)
    doctor_suggestions = attach_suggestions(window['doctor'].Widget, doctor_search)
    try:
        while True:
            event, values = window.read()
            if event in (sg.WIN_CLOSED, 'Cancel'):
                return None
            if event == 'tests':
                selected_names = values.get('tests') or []
                selected_ids = [tests[name] for name in selected_names]
                names_by_test = {test_id: [] for test_id in selected_ids}
                with Session(engine) as session:
                    rows = session.execute(
                        select(test_containers.c.test_id, Container.name)
                        .join(Container, Container.id == test_containers.c.container_id)
                        .where(test_containers.c.test_id.in_(selected_ids))
                        .order_by(test_containers.c.test_id, Container.name)
                    )
                    for test_id, container_name in rows:
                        names_by_test[test_id].append(container_name)
                descriptions = [
                    name.split(' — ')[0] + ': ' + (', '.join(names_by_test[tests[name]])
                        or 'MISSING CONTAINER REQUIREMENTS')
                    for name in selected_names
                ]
                missing = any(not names_by_test[test_id] for test_id in selected_ids)
                status = '\n'.join(descriptions) if descriptions else 'Select one or more tests to review required containers.'
                if missing:
                    status += '\nConfigure requirements for every selected test before creating the order.'
                window['requirements'].update(status)
                window['create_order'].update(disabled=not selected_ids or missing)
                window['create_print'].update(disabled=not selected_ids or missing)
            elif event in ('create_order', 'create_print'):
                try:
                    if values.get('patient') not in patients:
                        raise ValueError('Choose a matching patient from the Patient / HN dropdown.')
                    if values.get('doctor', '') not in doctors:
                        raise ValueError('Choose a matching doctor from the dropdown, or clear the field.')
                    selected_test_ids = [tests[name] for name in values['tests']]
                    _validate_order_snapshot(
                        values['patient'], values.get('doctor', ''), values['tests'],
                        patients[values['patient']], doctors[values.get('doctor', '')],
                        selected_test_ids)
                    order_id = create_manual_order(patients.get(values['patient']),
                        selected_test_ids, values['priority'],
                        doctors.get(values['doctor']), session_manager.current_user)
                except Exception as exc:
                    sg.popup_error(str(exc))
                    continue
                if event == 'create_print':
                    try:
                        label_result = print_labels([order_id])
                    except Exception as exc:
                        sg.popup_error(
                            f'Order {order_id} was created, but labels could not be saved: {exc}'
                        )
                    else:
                        if label_result is None:
                            sg.popup_ok(f'Order {order_id} was created. Label saving was cancelled.')
                        elif label_result[1]:
                            sg.popup_ok(f'Order {order_id} created. Labels saved to {label_result[0]} and opened in your browser.')
                        else:
                            sg.popup_ok(f'Order {order_id} created. Labels saved to {label_result[0]}, but could not be opened automatically.')
                else:
                    sg.popup_ok(f'Order {order_id} created.')
                return order_id
    finally:
        patient_suggestions.destroy()
        doctor_suggestions.destroy()
        window.close()
