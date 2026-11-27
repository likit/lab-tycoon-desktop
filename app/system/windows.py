import random
import datetime
import json

import FreeSimpleGUI as sg
import pandas as pd
import requests
import simpy
from FreeSimpleGUI import popup_quick_message
from sql_formatter.core import format_sql
from sqlalchemy import select, func, and_
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError
from tabulate import tabulate

from app.auth.windows import login_required, session_manager
from app.system.order_sources import (
    InMemoryOrderSource,
    SQLiteOrderSource,
    UploadedOrderValidationError,
    get_active_order_source,
    get_uploaded_order_source,
    load_uploaded_order_source,
    use_sqlite_order_source,
    use_uploaded_order_source,
    set_active_order_source,
)
from app.system.simulation_lis import (SimulationLISOrderSource, ScenarioLISOrderSource,
                                       choose_simulation_source, generate_scenario_lis_orders)
from app.system.events import DomainEventName, publish_domain_event
from app.system.models import engine, Test, LabOrder, Customer, LabOrderItem, User, Doctor
from app.system.model import Scenario, Workflow
from app.system.orchestration.rule_preview_ui import (
    build_order_preview_context_json,
    DEFAULT_CONTEXT_JSON,
    DEFAULT_RULE_NAME,
    build_stewardship_ai_summary,
    create_preview_snapshot,
    list_orders_flagged_by_current_rule,
    list_rule_drafts,
    load_default_candidate_rule_text,
    load_rule_draft_text,
    promote_rule_draft,
    preview_rule_draft,
    preview_rule_text,
    save_rule_draft_text,
    transition_rule_draft,
)
from app.system.order_sources import REQUIRED_UPLOADED_COLUMNS_ORDER
from app.system.signals.duplicate import detect_duplicate_candidate
from app.system.signals.repository import find_prior_orders_for_duplicate_check
from app.system.storage import WorkflowDocument, WorkflowRepository
from app.config import LOG_PATH, logger, config_dict, update_config_yaml
from app.ui_styles import create_window, DANGER_BUTTON_COLOR

_workflow_repository = WorkflowRepository()
_current_workflow_document: WorkflowDocument | None = None
_workflow_counter = 0
DUPLICATE_TRUE_ICON = "🔴"
DUPLICATE_FALSE_ICON = "🟢"


@login_required
def create_rule_preview_window():
    """Open a developer-facing read-only workflow rule preview window."""

    def popup_error(message: str) -> None:
        sg.popup_error(message, title="Rule Preview", keep_on_top=True)

    def popup_info(message: str) -> None:
        sg.popup_auto_close(message, title="Rule Preview", keep_on_top=True)

    def refresh_drafts(window: sg.Window) -> None:
        drafts = list_rule_drafts(window["-RULE-NAME-"].get())
        window["-DRAFTS-"].update(
            values=[
                [draft["draft_id"], draft["state"], draft["created_at"], draft["description"]]
                for draft in drafts
            ]
        )

    help_text = (
        "Preview only: this tool compares baseline and candidate rule behavior "
        "for a compact JSON context. It does not deploy rules, start workflows, "
        "or create live flags/notes."
    )
    left_panel = [
        [sg.Text("Rule name"), sg.Input(DEFAULT_RULE_NAME, key="-RULE-NAME-", size=(40, 1))],
        [
            sg.Text("Draft description"),
            sg.Input(key="-DRAFT-DESC-", size=(50, 1)),
            sg.Button("Save Draft", key="-SAVE-DRAFT-", bind_return_key=True),
            sg.Button("Refresh Drafts", key="-REFRESH-DRAFTS-"),
        ],
        [
            sg.Text("Approval snapshot id"),
            sg.Input(key="-SNAPSHOT-ID-", size=(40, 1)),
            sg.Button("Save Preview Snapshot", key="-SAVE-SNAPSHOT-"),
        ],
        [
            sg.Table(
                values=[],
                headings=["Draft ID", "State", "Created", "Description"],
                key="-DRAFTS-",
                num_rows=5,
                auto_size_columns=True,
                expand_x=True,
                enable_events=True,
            )
        ],
        [
            sg.Button("Load Selected Draft", key="-LOAD-DRAFT-"),
            sg.Button("Preview Selected Draft", key="-PREVIEW-DRAFT-"),
            sg.Button("Mark Reviewed", key="-MARK-REVIEWED-"),
            sg.Button("Approve Draft", key="-APPROVE-DRAFT-"),
            sg.Button(
                "Promote Selected Draft",
                key="-PROMOTE-DRAFT-",
                button_color=("white", "firebrick"),
            ),
        ],
        [
            sg.Text("Candidate YAML file"),
            sg.Input(key="-CANDIDATE-FILE-", size=(50, 1)),
            sg.FileBrowse("Browse", file_types=(("YAML", "*.yaml *.yml"),)),
            sg.Button("Load File", key="-LOAD-CANDIDATE-"),
        ],
        [sg.Text("Candidate rule YAML")],
        [
            sg.Multiline(
                load_default_candidate_rule_text(),
                key="-CANDIDATE-YAML-",
                size=(72, 18),
                font=("Courier", 11),
                expand_x=True,
            )
        ],
        [sg.Text("Test context JSON")],
        [
            sg.Text("Order ID"),
            sg.Input(key="-ORDER-CONTEXT-ID-", size=(16, 1)),
            sg.Button("Use Order Context", key="-USE-ORDER-CONTEXT-"),
        ],
        [
            sg.Multiline(
                DEFAULT_CONTEXT_JSON,
                key="-CONTEXT-JSON-",
                size=(72, 10),
                font=("Courier", 11),
                expand_x=True,
            )
        ],
        [
            sg.Button("Run Preview", key="-RUN-PREVIEW-", button_color=("white", "green")),
            sg.Button("Reset Example", key="-RESET-PREVIEW-"),
            sg.CloseButton("Close", button_color=DANGER_BUTTON_COLOR),
        ],
    ]

    right_panel = [
        [
            sg.Button("List Flagged Orders", key="-LIST-FLAGGED-"),
            sg.Text("Current baseline rule", font=("Arial", 11)),
        ],
        [
            sg.Table(
                values=[],
                headings=["Order ID", "HN", "Patient", "Ordered At", "Priority", "Test", "Reason"],
                key="-FLAGGED-ORDERS-",
                num_rows=8,
                auto_size_columns=True,
                expand_x=True,
                enable_events=True,
            )
        ],
        [sg.Text("Preview result")],
        [
            sg.Multiline(
                "",
                key="-PREVIEW-RESULT-",
                size=(76, 38),
                font=("Courier", 11),
                disabled=True,
                expand_x=True,
                expand_y=True,
            )
        ],
    ]

    layout = [
        [sg.Text("Workflow Rule Preview", font=("Arial", 20, "bold"))],
        [sg.Text(help_text, size=(130, 2))],
        [
            sg.Column(
                left_panel,
                vertical_alignment="top",
                expand_x=True,
                expand_y=True,
                scrollable=True,
            ),
            sg.VerticalSeparator(),
            sg.Column(
                right_panel,
                vertical_alignment="top",
                expand_x=True,
                expand_y=True,
            ),
        ],
    ]

    window = create_window(
        "Workflow Rule Preview",
        layout=layout,
        modal=True,
        resizable=True,
        size=(1400, 820),
        finalize=True,
        keep_on_top=True,
    )
    refresh_drafts(window)

    while True:
        event, values = window.read()
        if event in ("Exit", sg.WIN_CLOSED):
            break
        elif event == "-LOAD-CANDIDATE-":
            candidate_path = values.get("-CANDIDATE-FILE-")
            if not candidate_path:
                popup_error("Choose a candidate YAML file first.")
                continue
            try:
                window["-CANDIDATE-YAML-"].update(open(candidate_path, encoding="utf-8").read())
            except OSError as exc:
                popup_error(f"Could not load candidate file: {exc}")
        elif event == "-SAVE-DRAFT-":
            result = save_rule_draft_text(
                values["-RULE-NAME-"],
                window["-CANDIDATE-YAML-"].get(),
                values["-DRAFT-DESC-"],
            )
            if not result["ok"]:
                popup_error(result["error"])
                continue
            refresh_drafts(window)
            popup_info("Draft saved. It has not been promoted to baseline.")
        elif event == "-REFRESH-DRAFTS-":
            refresh_drafts(window)
        elif event == "-LOAD-DRAFT-":
            if not values["-DRAFTS-"]:
                popup_error("Select a draft first.")
                continue
            drafts = list_rule_drafts(values["-RULE-NAME-"])
            draft_id = drafts[values["-DRAFTS-"][0]]["draft_id"]
            result = load_rule_draft_text(values["-RULE-NAME-"], draft_id)
            if not result["ok"]:
                popup_error(result["error"])
                continue
            window["-CANDIDATE-YAML-"].update(result["content"])
        elif event == "-PREVIEW-DRAFT-":
            if not values["-DRAFTS-"]:
                popup_error("Select a draft first.")
                continue
            drafts = list_rule_drafts(values["-RULE-NAME-"])
            draft_id = drafts[values["-DRAFTS-"][0]]["draft_id"]
            result = preview_rule_draft(
                values["-RULE-NAME-"],
                window["-CONTEXT-JSON-"].get(),
                draft_id,
            )
            window["-PREVIEW-RESULT-"].update(json.dumps(result, indent=2))
        elif event == "-SAVE-SNAPSHOT-":
            if not values["-DRAFTS-"]:
                popup_error("Select a draft first.")
                continue
            drafts = list_rule_drafts(values["-RULE-NAME-"])
            draft_id = drafts[values["-DRAFTS-"][0]]["draft_id"]
            result = create_preview_snapshot(
                values["-RULE-NAME-"],
                draft_id,
                window["-CONTEXT-JSON-"].get(),
                note=values["-DRAFT-DESC-"],
            )
            if not result["ok"]:
                popup_error(result["error"])
                window["-PREVIEW-RESULT-"].update(json.dumps(result, indent=2))
                continue
            window["-SNAPSHOT-ID-"].update(result["snapshot"]["snapshot_id"])
            window["-PREVIEW-RESULT-"].update(json.dumps(result, indent=2))
        elif event in ("-MARK-REVIEWED-", "-APPROVE-DRAFT-"):
            if not values["-DRAFTS-"]:
                popup_error("Select a draft first.")
                continue
            drafts = list_rule_drafts(values["-RULE-NAME-"])
            draft_id = drafts[values["-DRAFTS-"][0]]["draft_id"]
            target_state = "reviewed" if event == "-MARK-REVIEWED-" else "approved"
            result = transition_rule_draft(
                values["-RULE-NAME-"],
                draft_id,
                target_state,
                note=values["-DRAFT-DESC-"],
                snapshot_id=(
                    values["-SNAPSHOT-ID-"].strip()
                    if target_state == "approved" and values["-SNAPSHOT-ID-"].strip()
                    else None
                ),
            )
            refresh_drafts(window)
            window["-PREVIEW-RESULT-"].update(json.dumps(result, indent=2))
            if not result["ok"]:
                popup_error(result["message"])
                continue
        elif event == "-PROMOTE-DRAFT-":
            if not values["-DRAFTS-"]:
                popup_error("Select a draft first.")
                continue
            confirmed = sg.popup_yes_no(
                "Promote this draft to the active baseline rule?\n\n"
                "This changes the baseline artifact used by future rule evaluation. "
                "It does not start workflows or create live flags/notes.",
                title="Confirm Rule Promotion",
            )
            if confirmed != "Yes":
                continue
            drafts = list_rule_drafts(values["-RULE-NAME-"])
            draft_id = drafts[values["-DRAFTS-"][0]]["draft_id"]
            result = promote_rule_draft(
                values["-RULE-NAME-"],
                draft_id,
                confirmation=True,
                note=values["-DRAFT-DESC-"],
            )
            if not result["ok"]:
                popup_error(result["message"])
                window["-PREVIEW-RESULT-"].update(json.dumps(result, indent=2))
                continue
            refresh_drafts(window)
            window["-CANDIDATE-YAML-"].update(load_default_candidate_rule_text())
            window["-PREVIEW-RESULT-"].update(json.dumps(result, indent=2))
            popup_info("Draft promoted to baseline.")
        elif event == "-RESET-PREVIEW-":
            window["-RULE-NAME-"].update(DEFAULT_RULE_NAME)
            window["-CANDIDATE-YAML-"].update(load_default_candidate_rule_text())
            window["-CONTEXT-JSON-"].update(DEFAULT_CONTEXT_JSON)
            window["-SNAPSHOT-ID-"].update("")
            window["-PREVIEW-RESULT-"].update("")
            refresh_drafts(window)
        elif event == "-USE-ORDER-CONTEXT-":
            order_id = values["-ORDER-CONTEXT-ID-"].strip()
            if not order_id:
                popup_error("Enter an order id first.")
                continue
            result = build_order_preview_context_json(order_id)
            if not result["ok"]:
                popup_error(result["error"])
                continue
            window["-CONTEXT-JSON-"].update(result["context_json"])
        elif event == "-LIST-FLAGGED-":
            result = list_orders_flagged_by_current_rule(values["-RULE-NAME-"])
            if not result["ok"]:
                popup_error(result["error"])
                continue
            flagged_rows = [
                [
                    order["order_id"],
                    order["hn"],
                    order["patient_name"],
                    order["ordered_at"],
                    order["priority"],
                    order["test_code"],
                    order["reason"],
                ]
                for order in result["orders"]
            ]
            window["-FLAGGED-ORDERS-"].update(values=flagged_rows)
            window["-PREVIEW-RESULT-"].update(json.dumps(result, indent=2))
        elif event == "-RUN-PREVIEW-":
            result = preview_rule_text(
                values["-RULE-NAME-"],
                window["-CONTEXT-JSON-"].get(),
                window["-CANDIDATE-YAML-"].get(),
            )
            window["-PREVIEW-RESULT-"].update(json.dumps(result, indent=2))

    window.close()


@login_required
def create_workflow_window():
    """Open the workflow manager window.

    This restores the earlier management view for saved workflows and
    scenarios, while delegating graph editing to a separate editor window.
    """

    def refresh_view(window: sg.Window) -> None:
        documents = _workflow_repository.list_documents()
        window["-WF-DOCS-"].update(
            values=[
                [document.workflow_id, document.name, len(document.workflow.widgets), len(document.workflow.scenarios)]
                for document in documents
            ]
        )

        active_workflow_id = config_dict.get("active_workflow_id")
        active_label = "None"
        if active_workflow_id:
            try:
                active_document = _workflow_repository.load(str(active_workflow_id))
            except Exception:
                active_label = f"{active_workflow_id} (missing)"
            else:
                active_label = f"{active_document.name} ({active_document.workflow_id})"
        window["-WF-ACTIVE-"].update(active_label)

        if _current_workflow_document is None:
            window["-WF-NAME-"].update("No workflow loaded")
            window["-WF-STATUS-"].update("Status: No workflow", text_color="#64748b")
            window["-WF-SUMMARY-"].update("Create a workflow to begin.")
            window["-WF-SCENARIOS-"].update(values=[])
            window["-WF-WIDGETS-"].update(values=[])
            return

        workflow = _current_workflow_document.workflow
        widget_rows = [[widget.name, widget.service_time, len(widget.downstream_widgets)]
                       for widget in workflow.widgets]
        scenario_rows = [
            [scenario.name, scenario.description or "-", len(scenario.widget_service_times)]
            for scenario in workflow.scenarios
        ]
        window["-WF-NAME-"].update(_current_workflow_document.name)
        window["-WF-STATUS-"].update("Status: Saved", text_color="#15803d")
        window["-WF-SUMMARY-"].update(
            f"Widgets: {len(workflow.widgets)} | Scenarios: {len(workflow.scenarios)}"
        )
        window["-WF-SCENARIOS-"].update(values=scenario_rows)
        window["-WF-WIDGETS-"].update(values=widget_rows)

    def set_status(window: sg.Window, text: str, color: str) -> None:
        window["-WF-STATUS-"].update(text, text_color=color)
        window.refresh()

    def set_active_workflow(document: WorkflowDocument | None) -> None:
        update_config_yaml(active_workflow_id=document.workflow_id if document is not None else None, active_project_id=None)

    def open_editor_for_workflow(selected_row: int | None = None) -> None:
        global _current_workflow_document

        if selected_row is not None:
            documents = _workflow_repository.list_documents()
            if 0 <= selected_row < len(documents):
                _current_workflow_document = _workflow_repository.load(documents[selected_row].workflow_id)
                logger.info("LOADED WORKFLOW: %s", _current_workflow_document.name)
                set_active_workflow(_current_workflow_document)

        if _current_workflow_document is None:
            popup_quick_message("Select or load a workflow before editing.", background_color="lightyellow")
            return

        from app.system.workflow_editor import open_workflow_editor_window

        open_workflow_editor_window(
            current_document=_current_workflow_document,
            repository=_workflow_repository,
        )

    layout = [
        [sg.Text("Workflow Editor", font=("Arial", 20, "bold"))],
        [
            sg.Text("Current workflow:"),
            sg.Text("No workflow loaded", key="-WF-NAME-"),
            sg.Text("Status: No workflow", key="-WF-STATUS-", text_color="#64748b"),
        ],
        [sg.Text("Create and inspect workflow models for the simulation engine.")],
        [sg.Text(f"Storage: {_workflow_repository.base_dir}", key="-WF-STORAGE-", size=(80, 1))],
        [sg.Text("Create a workflow to begin.", key="-WF-SUMMARY-")],
        [
            sg.Button("New Workflow", key="-WF-NEW-", button_color=("white", "green")),
            sg.Button("Load Selected", key="-WF-LOAD-"),
            sg.Button("Save Current", key="-WF-SAVE-"),
            sg.Button("Edit Selected Workflow", key="-WF-EDIT-"),
            sg.Button("Set Active", key="-WF-ACTIVE-SET-"),
            sg.Button("Add Scenario", key="-WF-ADD-SCENARIO-"),
            sg.CloseButton("Close", button_color=DANGER_BUTTON_COLOR),
        ],
        [
            sg.Text("Active workflow:"),
            sg.Text("None", key="-WF-ACTIVE-"),
        ],
        [sg.Text("Saved workflows", font=("Arial", 14, "bold"))],
        [
            sg.Table(
                values=[],
                headings=["ID", "Name", "Widgets", "Scenarios"],
                key="-WF-DOCS-",
                auto_size_columns=True,
                expand_x=True,
                num_rows=6,
                alternating_row_color="lightyellow",
                font=("Arial", 12),
                enable_events=True,
            )
        ],
        [sg.Text("Scenarios", font=("Arial", 14, "bold"))],
        [
            sg.Table(
                values=[],
                headings=["Scenario", "Description", "Overrides"],
                key="-WF-SCENARIOS-",
                auto_size_columns=True,
                expand_x=True,
                num_rows=4,
                alternating_row_color="lightgreen",
                font=("Arial", 12),
            )
        ],
        [sg.Text("Widgets", font=("Arial", 14, "bold"))],
        [
            sg.Table(
                values=[],
                headings=["Widget", "Service Time", "Outputs"],
                key="-WF-WIDGETS-",
                auto_size_columns=True,
                expand_x=True,
                expand_y=True,
                num_rows=10,
                alternating_row_color="lightblue",
                font=("Arial", 14),
            )
        ],
    ]

    window = create_window(
        "Workflow Editor",
        layout=layout,
        modal=True,
        resizable=True,
        finalize=True,
        keep_on_top=True,
    )
    window["-WF-DOCS-"].bind("<Double-Button-1>", " Double")
    refresh_view(window)

    global _current_workflow_document, _workflow_counter

    while True:
        event, values = window.read()
        if event in ("Exit", sg.WIN_CLOSED):
            break
        elif event == "-WF-NEW-":
            _workflow_counter += 1
            workflow_name = f"Workflow {_workflow_counter}"
            _current_workflow_document = WorkflowDocument.create(name=workflow_name)
            logger.info("CREATED NEW WORKFLOW: %s", workflow_name)
            set_active_workflow(_current_workflow_document)
            set_status(window, "Status: Saving...", "#b45309")
            _workflow_repository.save(_current_workflow_document)
            refresh_view(window)
            sg.popup_auto_close(
                f"{workflow_name} created.",
                title="Workflow",
                auto_close_duration=1,
            )
        elif event == "-WF-SAVE-":
            if _current_workflow_document is None:
                sg.popup_error("Create or load a workflow before saving.", title="Workflow")
                continue
            set_status(window, "Status: Saving...", "#b45309")
            saved_path = _workflow_repository.save(_current_workflow_document)
            logger.info("SAVED WORKFLOW: %s", _current_workflow_document.name)
            set_active_workflow(_current_workflow_document)
            refresh_view(window)
            sg.popup_auto_close(
                f"{_current_workflow_document.name} saved to {saved_path}.",
                title="Workflow",
                auto_close_duration=1,
            )
        elif event == "-WF-LOAD-" and values["-WF-DOCS-"]:
            selected_row = values["-WF-DOCS-"][0]
            documents = _workflow_repository.list_documents()
            selected_id = documents[selected_row].workflow_id
            _current_workflow_document = _workflow_repository.load(selected_id)
            logger.info("LOADED WORKFLOW: %s", _current_workflow_document.name)
            set_active_workflow(_current_workflow_document)
            refresh_view(window)
        elif event == "-WF-ACTIVE-SET-":
            selected_rows = values.get("-WF-DOCS-", [])
            if selected_rows:
                documents = _workflow_repository.list_documents()
                selected_row = selected_rows[0]
                if 0 <= selected_row < len(documents):
                    _current_workflow_document = _workflow_repository.load(documents[selected_row].workflow_id)
                    logger.info("SET ACTIVE WORKFLOW: %s", _current_workflow_document.name)
                    set_active_workflow(_current_workflow_document)
                    refresh_view(window)
                    sg.popup_quick_message(
                        f"{_current_workflow_document.name} is now the active workflow.",
                        background_color="lightgreen",
                    )
                    continue
            if _current_workflow_document is not None:
                set_active_workflow(_current_workflow_document)
                refresh_view(window)
                sg.popup_quick_message(
                    f"{_current_workflow_document.name} is now the active workflow.",
                    background_color="lightgreen",
                )
            else:
                sg.popup_error("Select a workflow to set it active.", title="Workflow")
        elif event == "-WF-EDIT-" or event == "-WF-DOCS- Double":
            selected_rows = values.get("-WF-DOCS-", [])
            open_editor_for_workflow(selected_rows[0] if selected_rows else None)
            refresh_view(window)
        elif event == "-WF-ADD-SCENARIO-":
            if _current_workflow_document is None:
                sg.popup_error("Create or load a workflow before adding scenarios.", title="Workflow")
                continue
            scenario_name = f"Scenario {len(_current_workflow_document.workflow.scenarios) + 1}"
            scenario = Scenario(
                name=scenario_name,
                description="Alternative run configuration",
            )
            _current_workflow_document.workflow.add_scenario(scenario)
            set_status(window, "Status: Saving...", "#b45309")
            _workflow_repository.save(_current_workflow_document)
            refresh_view(window)
            sg.popup_auto_close(
                f"{scenario_name} added.",
                title="Workflow",
                auto_close_duration=1,
            )

    window.close()


@login_required
def create_logging_window():
    logs = LOG_PATH.read_text(encoding='utf-8').splitlines(keepends=True)
    layout = [
        [sg.Multiline('\n'.join(logs), size=(80, 10), disabled=True,
                      font='Courier 13', horizontal_scroll=True, expand_x=True, expand_y=True)],
        [sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)],
    ]
    window = create_window('Program Logs', layout=layout, modal=True, resizable=True)
    while True:
        event, values = window.read()
        if event in ('Exit', sg.WIN_CLOSED):
            break
    window.close()


@login_required
def create_sql_window():
    layout = [
        [sg.Text('Results'), ],
        [sg.Multiline(key='-table-', size=(80, 10), reroute_stdout=True, disabled=True,
                      font='Courier 13', horizontal_scroll=True, expand_x=True, expand_y=True)],
        [sg.Button('Save Data', key='-save-data-')],
        [sg.Text('SQL Query')],
        [sg.Multiline(key='-query-', size=(80, 10), expand_y=True, expand_x=True,
                      focus=True, font='Courier 13 bold', text_color='blue')],
        [sg.Button('Run'), sg.Button('Format'), sg.Button('Save Query', key='-save-query-'),
         sg.Button('Clear'), sg.Button('Exit', button_color=DANGER_BUTTON_COLOR)],
        [sg.Text('Console')],
        [sg.Multiline(key='-console-', size=(80, 5), font='Courier 13 bold', expand_x=True, expand_y=True)]
    ]

    window = create_window('SQL Tools', layout=layout, modal=True, resizable=True)

    df = pd.DataFrame()

    while True:
        event, values = window.read()
        if event in ('Exit', sg.WIN_CLOSED):
            break
        elif event == 'Format':
            window['-query-'].update(format_sql(values['-query-']))
        elif event == 'Clear':
            window['-query-'].update('')
        elif event == '-save-query-':
            filepath = show_save_query_dialog()
            if filepath:
                if not filepath.endswith('sql'):
                    filepath += '.sql'
                    fo = open(filepath, 'w')
                    fo.write(values['-query-'])
                    fo.close()
                    sg.PopupQuickMessage('The query has been saved.')
            else:
                sg.PopupQuickMessage('No file has been chosen.')

        elif event == '-save-data-':
            if not df.empty:
                filepath = show_save_query_dialog()
                if filepath:
                    if not filepath.endswith('xlsx'):
                        filepath += '.xlsx'
                    df.to_excel(f'{filepath}', index=False)
                    sg.PopupQuickMessage('Data have been saved.')
            else:
                sg.PopupQuickMessage('The result data is empty.')

        elif event == 'Run':
            try:
                df = pd.read_sql_query(values['-query-'], con=engine)
            except Exception as e:
                window['-console-'].update(str(e), text_color_for_value='red')
                df = pd.DataFrame()
            else:
                window['-console-'].update(f'Total records = {len(df)}', text_color_for_value='green')
                window['-table-'].update('')
                print(tabulate(df, headers='keys', tablefmt='psql'))

    window.close()


def show_save_query_dialog():
    layout = [
        [sg.Input(key='-filepath-'), sg.FileSaveAs('Browse', file_types=(('Excel', 'xlsx'),))],
        [sg.Ok()]
    ]
    dialog = create_window('Save As', layout, modal=True)
    filepath = ''
    while True:
        event, values = dialog.read()
        if event in (sg.WIN_CLOSED,):
            break
        elif event == 'Ok':
            filepath = values['-filepath-']
            break

    dialog.close()
    return filepath


def show_open_order_data_dialog():
    layout = [
        [sg.Input(key='-filepath-'), sg.FileBrowse('Browse', file_types=(('Order Data', '*.csv *.xlsx'), ('CSV', '*.csv'), ('Excel', '*.xlsx')))],
        [sg.Ok()]
    ]
    dialog = create_window('Load Order Data', layout, modal=True)
    filepath = ''
    while True:
        event, values = dialog.read()
        if event in (sg.WIN_CLOSED,):
            break
        elif event == 'Ok':
            filepath = values['-filepath-']
            break

    dialog.close()
    return filepath


def load_all_tests():
    with Session(engine) as session:
        query = select(Test)
        tests = []
        for t in session.scalars(query):
            tests.append([
                t.code,
                t.label,
                t.desc,
                t.tmlt_code,
                t.tmlt_name,
                t.specimens.label,
                t.method.method,
                t.unit,
                t.price,
                t.active,
            ])
    return tests


@login_required
def create_test_list_window():
    tests = load_all_tests()
    layout = [
        [sg.Table(values=tests,
                  headings=['Code', 'Label', 'Description',
                            'TMLT Code', 'TMLT Name', 'Specimens',
                            'Method', 'Unit', 'Price', 'Active'],
                  key='-TABLE-', expand_x=True, expand_y=True, enable_events=True,
                  alternating_row_color='lightblue', auto_size_columns=False,
                  col_widths=[10, 20, 30, 12, 30, 18, 14, 10, 10, 8],
                  vertical_scroll_only=False, num_rows=12,
                  font=('Arial', 11),
                  )
         ],
        [
            sg.Button('Add TMLT Test', button_color=('white', 'green')),
            sg.Button('Add Custom Test', button_color=('white', 'green')),
            sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR),
        ],
    ]

    window = create_window('All Tests', layout=layout, modal=True, resizable=True, finalize=True)
    window['-TABLE-'].bind("<Double-Button-1>", " Double")

    while True:
        event, values = window.read()
        if event in ['Close', 'CloseButton', sg.WIN_CLOSED]:
            break
        elif event == 'Add TMLT Test':
            create_tmlt_test_window()
            tests = load_all_tests()
            window.find_element('-TABLE-').update(values=tests)
            window.refresh()
        elif event == '-TABLE- Double':
            code = tests[values['-TABLE-'][0]][0]
            with Session(engine) as session:
                query = session.query(Test).filter(Test.code == code)
                test = session.scalar(query)
                create_tmlt_test_edit_form_window(test.to_dict())
                tests = load_all_tests()
                window.find_element('-TABLE-').update(values=tests)
                window.refresh()
        elif event == 'Add Custom Test':
            create_custom_test_form_window()
            tests = load_all_tests()
            window.find_element('-TABLE-').update(values=tests)
            window.refresh()
    window.close()


TMLT_ACCESS_TOKEN_URL = 'https://tmltconnect.this.or.th:7243/api/TmltToken/GetToken'
TMLT_SEARCH_URL = 'https://tmltconnect.this.or.th:7243/10686/search'
HOSPITAL_CODE = '10686'


@login_required
def create_tmlt_test_window():
    try:
        resp = requests.post(TMLT_ACCESS_TOKEN_URL, json={'hospcode': HOSPITAL_CODE, 'provinceId': '12', 'amp': '01'})
    except requests.exceptions.ConnectionError as e:
        sg.popup_error(f'Connection Error: {e}')
        return
    else:
        if resp.status_code == 200:
            tmlt_access_token = resp.json().get('token')

    layout = [
        [sg.Text('Search Term'), sg.InputText(key='search')],
        [sg.Button('Submit'), sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)],
        [sg.Table(values=[],
                  headings=['TMLT Code', 'TMLT Name', 'Specimens', 'Method', 'Unit'],
                  key='-TABLE-', auto_size_columns=True, expand_x=True, expand_y=True, enable_events=True)]
    ]

    window = create_window('TMLT Test Search', layout=layout, modal=True, resizable=True, finalize=True)
    window['-TABLE-'].bind("<Double-Button-1>", " Double")

    while True:
        event, values = window.read()
        if event in ['CloseButton', sg.WIN_CLOSED]:
            break
        elif event == 'Submit':
            search = values.get('search')
            resp = requests.get(TMLT_SEARCH_URL,
                                headers={'Authorization': f'Bearer {tmlt_access_token}', 'Accept': 'application/json'},
                                params={'search': search}
                                )
            if resp.status_code == 200:
                records = []
                for rec in resp.json().get('tmltData'):
                    records.append([rec['tmltCode'],
                                    rec['tmltName'],
                                    rec['specimen'],
                                    rec['method'],
                                    rec['unit'],
                                    rec['cgdCode'],
                                    rec['cgdName'],
                                    rec['cgdPrice'],
                                    rec['orderType'],
                                    rec['scale'],
                                    rec['loincNum'],
                                    rec['panel'],
                                    rec['component'],
                                    ])
                window.find_element('-TABLE-').update(values=records)
                window.refresh()
            else:
                sg.popup_error('Error occurred. Could not fetch data from TMLT system.')
        elif event == '-TABLE- Double':
            try:
                row = values['-TABLE-'][0]
            except IndexError:
                pass
            else:
                create_tmlt_test_form_window(records[row])
    window.close()


def _test_container_field(test_id=None):
    from app.system.manual_orders import Container, test_containers, ensure_schema
    ensure_schema()
    with Session(engine) as session:
        options = {container.name: container.id for container in
                   session.scalars(select(Container).order_by(Container.name))}
        selected_ids = set(session.scalars(select(test_containers.c.container_id).where(
            test_containers.c.test_id == test_id))) if test_id is not None else set()
        user = session.scalar(select(User).where(User.username == session_manager.current_user))
        editable = user is not None and user.active and user.has_role('admin')
    note = 'Select all required containers; click to select or deselect.'
    if not options:
        note = 'Add container types using Order List → Container Requirements.'
    elif not editable:
        note = 'An administrator can change container requirements.'
    rows = [
        [sg.Text('Containers', size=(16, 1)),
         sg.Listbox(list(options), default_values=[name for name, container_id in options.items()
                    if container_id in selected_ids], key='_containers', size=(45, 4),
                    select_mode=sg.LISTBOX_SELECT_MODE_MULTIPLE, disabled=not editable)],
        [sg.Text('', size=(16, 1)), sg.Text(note)],
    ]
    return rows, options, editable


def _test_form_layout(layout):
    # Keep the action buttons visible on smaller screens as the form grows.
    return [[sg.Column(layout[:-1], scrollable=True, vertical_scroll_only=True,
                       size=(760, 600), expand_x=True, expand_y=True, key='-TEST-FORM-BODY-')], layout[-1]]


def _create_test_form_window(title, layout):
    window = create_window(title, layout=_test_form_layout(layout), modal=True, resizable=True)
    frame = window['-TEST-FORM-BODY-'].TKColFrame
    from app.ui_styles import lock_column_to_vertical_scroll
    lock_column_to_vertical_scroll(frame, window.TKroot)
    return window


@login_required
def create_tmlt_test_form_window(data):
    container_rows, container_options, containers_editable = _test_container_field()
    layout = [
        [sg.Text('Code', size=(16, 1)), sg.InputText(key='code')],
        [sg.Text('Label', size=(16, 1)), sg.InputText(key='label')],
        [sg.Text('Description', size=(16, 1)), sg.Multiline(data[1], size=(45, 5), key='desc')],
        [sg.Text('Price', size=(16, 1)), sg.InputText(key='price')],
        [sg.Text('TMLT Code', size=(16, 1)), sg.InputText(data[0], disabled=True, key='tmlt_code')],
        [sg.Text('TMLT Name', size=(16, 1)), sg.InputText(data[1], disabled=True, key='tmlt_name')],
        [sg.Text('Specimens', size=(16, 1)), sg.InputText(data[2], key='specimens')],
        *container_rows,
        [sg.Text('Component', size=(16, 1)), sg.InputText(data[12], key='component')],
        [sg.Text('Method', size=(16, 1)), sg.InputText(data[3], key='method')],
        [sg.Text('Unit', size=(16, 1)), sg.InputText(data[4], key='unit')],
        [sg.Text('CGD Code', size=(16, 1)), sg.InputText(data[5], disabled=True, key='cgd_code')],
        [sg.Text('CGD Name', size=(16, 1)), sg.InputText(data[6], key='cgd_name')],
        [sg.Text('CGD Price', size=(16, 1)), sg.InputText(data[7], key='cgd_price')],
        [sg.Text('Order Type', size=(16, 1)), sg.InputText(data[8], key='order_type')],
        [sg.Text('Scale', size=(16, 1)), sg.InputText(data[9], key='scale')],
        [sg.Text('LOINC Code', size=(16, 1)), sg.InputText(data[10], disabled=True, key='loinc_no')],
        [sg.Text('Panel', size=(16, 1)), sg.InputText(data[11], key='panel')],
        [sg.Text('Ref. Min', size=(16, 1)), sg.InputText(key='ref_min')],
        [sg.Text('Ref. Max', size=(16, 1)), sg.InputText(key='ref_max')],
        [sg.Text('Value Choices', size=(16, 1)), sg.Multiline(size=(45, 5), key='value_choices')],
        [sg.Button('Add', button_color=('white', 'green')), sg.CloseButton('Close', size=(8, 1), button_color=DANGER_BUTTON_COLOR)]
    ]

    window = _create_test_form_window('Test Form', layout)

    while True:
        event, values = window.read()
        if event in ['CloseButton', sg.WIN_CLOSED]:
            break
        elif event == 'Add':
            new_test = Test(**{key: value for key, value in values.items()
                               if key != '_containers'})
            with Session(engine) as session:
                session.add(new_test)
                if containers_editable:
                    from app.system.manual_orders import save_test_containers
                    session.flush()
                    save_test_containers(session, new_test.id,
                        [container_options[name] for name in values.get('_containers', [])])
                session.commit()
                logger.info(f'ADD NEW TMLT TEST: {values["code"]}')
                sg.popup_ok(f"{new_test} added.")
                break
    window.close()


@login_required
def create_tmlt_test_edit_form_window(data):
    container_rows, container_options, containers_editable = _test_container_field(data['id'])
    layout = [
        [sg.Text('Code', size=(16, 1)), sg.InputText(data['code'], key='code')],
        [sg.Text('Label', size=(16, 1)), sg.InputText(data['label'], key='label')],
        [sg.Text('Description', size=(16, 1)), sg.Multiline(data['desc'], size=(45, 5), key='desc')],
        [sg.Text('Price', size=(16, 1)), sg.InputText(data['price'], key='price')],
        [sg.Text('TMLT Code', size=(16, 1)), sg.InputText(data['tmlt_code'], disabled=True, key='tmlt_code')],
        [sg.Text('TMLT Name', size=(16, 1)), sg.InputText(data['tmlt_name'], disabled=True, key='tmlt_name')],
        [sg.Text('Specimens', size=(16, 1)), sg.InputText(data['specimens'], key='specimens')],
        *container_rows,
        [sg.Text('Component', size=(16, 1)), sg.InputText(data['component'], key='component')],
        [sg.Text('Method', size=(16, 1)), sg.InputText(data['method'], key='method')],
        [sg.Text('Unit', size=(16, 1)), sg.InputText(data['unit'], key='unit')],
        [sg.Text('CGD Code', size=(16, 1)), sg.InputText(data['cgd_code'], disabled=True, key='cgd_code')],
        [sg.Text('CGD Name', size=(16, 1)), sg.InputText(data['cgd_name'], key='cgd_name')],
        [sg.Text('CGD Price', size=(16, 1)), sg.InputText(data['cgd_price'], key='cgd_price')],
        [sg.Text('Order Type', size=(16, 1)), sg.InputText(data['order_type'], key='order_type')],
        [sg.Text('Scale', size=(16, 1)), sg.InputText(data['scale'], key='scale')],
        [sg.Text('LOINC Code', size=(16, 1)), sg.InputText(data['loinc_no'], disabled=True, key='loinc_no')],
        [sg.Text('Panel', size=(16, 1)), sg.InputText(data['panel'], key='panel')],
        [sg.Text('Ref. Min', size=(16, 1)), sg.InputText(data['ref_min'], key='ref_min')],
        [sg.Text('Ref. Max', size=(16, 1)), sg.InputText(data['ref_max'], key='ref_max')],
        [sg.Text('Value Choices', size=(16, 1)),
         sg.Multiline(data['value_choices'], size=(45, 5), key='value_choices')],
        [sg.Checkbox('Active', default=data['active'], key='active')],
        [sg.Button('Update', button_color=('white', 'green')), sg.CloseButton('Close', size=(8, 1), button_color=DANGER_BUTTON_COLOR)]
    ]

    window = _create_test_form_window('Test Edit Form', layout)

    while True:
        event, values = window.read()
        if event in ['CloseButton', sg.WIN_CLOSED]:
            break
        elif event == 'Update':
            #TODO: add updater
            with Session(engine) as session:
                test = session.scalar(select(Test).where(Test.id == data['id']))
                test.update_from_dict({key: value for key, value in values.items()
                                       if key != '_containers'}, session, commit=False)
                session.add(test)
                if containers_editable:
                    from app.system.manual_orders import save_test_containers
                    session.flush()
                    save_test_containers(session, test.id,
                        [container_options[name] for name in values.get('_containers', [])])
                session.commit()
                logger.info(f'UPDATED TEST: {values["code"]}')
                sg.popup_ok(f"{test} data has been saved.")
                break
    window.close()


@login_required
def create_custom_test_form_window():
    container_rows, container_options, containers_editable = _test_container_field()
    layout = [
        [sg.Text('Code', size=(16, 1)), sg.InputText(key='code')],
        [sg.Text('Label', size=(16, 1)), sg.InputText(key='label')],
        [sg.Text('Description', size=(16, 1)), sg.Multiline(size=(45, 5), key='desc')],
        [sg.Text('Price', size=(16, 1)), sg.InputText(key='price')],
        [sg.Text('TMLT Code', size=(16, 1)), sg.InputText(key='tmlt_code')],
        [sg.Text('TMLT Name', size=(16, 1)), sg.InputText(key='tmlt_name')],
        [sg.Text('Specimens', size=(16, 1)), sg.InputText(key='specimens')],
        *container_rows,
        [sg.Text('Component', size=(16, 1)), sg.InputText(key='component')],
        [sg.Text('Method', size=(16, 1)), sg.InputText(key='method')],
        [sg.Text('Unit', size=(16, 1)), sg.InputText(key='unit')],
        [sg.Text('CGD Code', size=(16, 1)), sg.InputText(key='cgd_code')],
        [sg.Text('CGD Name', size=(16, 1)), sg.InputText(key='cgd_name')],
        [sg.Text('CGD Price', size=(16, 1)), sg.InputText(key='cgd_price')],
        [sg.Text('Order Type', size=(16, 1)), sg.InputText(key='order_type')],
        [sg.Text('Scale', size=(16, 1)), sg.InputText(key='scale')],
        [sg.Text('LOINC Code', size=(16, 1)), sg.InputText(key='loinc_no')],
        [sg.Text('Panel', size=(16, 1)), sg.InputText(key='panel')],
        [sg.Text('Ref. Min', size=(16, 1)), sg.InputText(key='ref_min')],
        [sg.Text('Ref. Max', size=(16, 1)), sg.InputText(key='ref_max')],
        [sg.Text('Valuce Choices', size=(16, 1)), sg.Multiline(size=(45, 5), key='value_choices')],
        [sg.Button('Add', button_color=('white', 'green')), sg.CloseButton('Close', size=(8, 1), button_color=DANGER_BUTTON_COLOR)]
    ]

    window = _create_test_form_window('Custom Test Form', layout)

    while True:
        event, values = window.read()
        if event in ['CloseButton', sg.WIN_CLOSED]:
            break
        elif event == 'Add':
            new_test = Test(**{key: value for key, value in values.items()
                               if key != '_containers'})
            with Session(engine) as session:
                session.add(new_test)
                if containers_editable:
                    from app.system.manual_orders import save_test_containers
                    session.flush()
                    save_test_containers(session, new_test.id,
                        [container_options[name] for name in values.get('_containers', [])])
                session.commit()
                logger.info(f'ADD NEW CUSTOM TEST: {values["code"]}')
                sg.popup_ok(f"{new_test} added.")
                break
    window.close()


def format_datetime(dt, datetime_format='%d/%m/%Y %H:%M:%S'):
    """A helper function that converts isodatetime to a datetime with a given format."""
    if not dt:
        return None
    return dt.strftime(datetime_format)


@login_required
def create_order_list_window():
    from app.order_source_preferences import remember_order_source

    def set_selected_order_source(source):
        set_active_order_source(source)
        try:
            remember_order_source(source)
        except OSError as exc:
            sg.popup_error(f'The source is selected for this session, but could not be saved: {exc}', keep_on_top=True)

    order_headings = ['ID', 'HN', 'Customer', 'Ordered At', 'Priority', 'Duplicate',
                      'Doctor', 'Status', 'Time', 'Items']
    flagged_order_headings = ['Order ID', 'HN', 'Patient', 'Ordered At', 'Priority', 'Test', 'Reason']
    source_options = ['SQLite', 'Uploaded file', 'Simulation']
    priority_chart_colors = {
        'urgent': '#d9534f',
        'routine': '#5cb85c',
    }

    def flagged_order_rows(flagged_orders):
        return [
            [
                order["order_id"],
                order["hn"],
                order["patient_name"],
                order["ordered_at"],
                order["priority"],
                order["test_code"],
                order["reason"],
            ]
            for order in flagged_orders
        ]

    def order_source_label():
        source = get_active_order_source()
        if isinstance(source, SimulationLISOrderSource):
            return 'Simulation'
        if isinstance(source, SQLiteOrderSource):
            return 'SQLite'
        return 'Uploaded file'

    def update_source_status(window, source):
        scenario_source = isinstance(source, ScenarioLISOrderSource)
        window['-GET-ORDER-'].update(disabled=scenario_source)
        window['-AUTO-RECEIVE-'].update(disabled=scenario_source)
        if isinstance(source, ScenarioLISOrderSource):
            message = (f'Simulation: {source.scenario.name} ({source.count()} orders)'
                       f'\nWorkflow: {source.choice.label}')
        elif isinstance(source, SimulationLISOrderSource):
            message = f'Simulation → LIS: {source.count()} orders\nRun {source.run_id[:8]}'
            if source.batch_id:
                message += f' · Batch {source.batch_id[:8]}'
        elif isinstance(source, SQLiteOrderSource):
            message = f'Data source: SQLite ({source.count()} orders)'
        else:
            message = f'Data source: Uploaded file ({source.count()} loaded orders)'
        window['-SOURCE-STATUS-'].update(message)

    def update_row_counts(window, order_rows, flagged_rows):
        window['-ORDER-COUNT-'].update(f'Total rows: {len(order_rows)}')
        window['-STEWARD-COUNT-'].update(f'Total rows: {len(flagged_rows)}')

    def priority_counts(orders):
        counts = {'urgent': 0, 'routine': 0}
        for order in orders:
            priority = str(getattr(order, 'priority', 'routine') or 'routine').lower()
            if priority in counts:
                counts[priority] += 1
        return counts

    def draw_priority_chart(window, orders):
        canvas = window['-PRIORITY-CHART-'].TKCanvas
        canvas.delete("all")
        counts = priority_counts(orders)
        total = sum(counts.values())

        canvas.create_text(
            180,
            16,
            text="Priority Mix",
            font=("Arial", 12, "bold"),
        )

        if total == 0:
            canvas.create_text(
                180,
                90,
                text="No orders",
                font=("Arial", 11),
                fill="#666666",
            )
            return

        x0, y0, x1, y1 = 20, 30, 120, 130
        start = 0.0
        for priority in ('routine', 'urgent'):
            count = counts[priority]
            if count <= 0:
                continue
            extent = (count / total) * 360.0
            if count == total:
                # Tk arcs with a 360-degree extent can render as an empty slice.
                canvas.create_oval(x0, y0, x1, y1,
                    fill=priority_chart_colors[priority], outline="white", width=2)
            else:
                canvas.create_arc(x0, y0, x1, y1, start=start, extent=extent,
                    fill=priority_chart_colors[priority], outline="white", width=2)
            start += extent

        legend_y = 52
        for priority in ('routine', 'urgent'):
            count = counts[priority]
            percent = round((count / total) * 100)
            canvas.create_rectangle(
                145,
                legend_y - 8,
                159,
                legend_y + 6,
                fill=priority_chart_colors[priority],
                outline="",
            )
            canvas.create_text(
                166,
                legend_y,
                anchor="w",
                text=f"{priority.title()}: {count} ({percent}%)",
                font=("Arial", 10), width=185,
            )
            legend_y += 40

    def show_stewardship_summary(order):
        summary = build_stewardship_ai_summary(order)
        layout = [
            [sg.Text("Stewardship Queue", font=("Arial", 18, "bold"))],
            [sg.Multiline(summary, size=(92, 18), font=("Arial", 13), disabled=True)],
            [sg.Button("Open Order", key="-OPEN-ORDER-"), sg.CloseButton("Close", button_color=DANGER_BUTTON_COLOR)],
        ]
        popup = create_window(
            f"Duplicate Review - Order {order['order_id']}",
            layout,
            modal=True,
            resizable=True,
            finalize=True,
        )
        event, _values = popup.read()
        popup.close()
        if event == "-OPEN-ORDER-":
            source = get_active_order_source()
            if isinstance(source, SQLiteOrderSource):
                create_order_item_list_window(order["order_id"])
            else:
                sg.popup_ok('Uploaded experiment orders are not stored in SQLite.', title='Stewardship Queue')

    def show_uploaded_order_summary(order):
        payload = {
            'order_id': getattr(order, 'id', ''),
            'patient_id': getattr(order, 'customer_id', ''),
            'test_code': order.order_items[0].test.code if getattr(order, 'order_items', None) else '',
            'order_time': format_datetime(getattr(order, 'order_datetime', None)) or '',
            'priority': getattr(order, 'priority', ''),
        }
        layout = [
            [sg.Text("Uploaded Order", font=("Arial", 18, "bold"))],
            [sg.Multiline(json.dumps(payload, indent=2), size=(72, 10), disabled=True)],
            [sg.CloseButton("Close", button_color=DANGER_BUTTON_COLOR)],
        ]
        popup = create_window('Uploaded Order Detail', layout, modal=True, resizable=True)
        popup.read()
        popup.close()

    def load_orders():
        data = []
        orders = get_active_order_source().list_orders()
        for order in orders:
                prior_orders = find_prior_orders_for_duplicate_check(order, orders)
                duplicate_candidate = detect_duplicate_candidate(order, prior_orders)
                if order.approved_at:
                    status = 'APPROVED'
                    status_datetime = format_datetime(order.approved_at)
                elif order.rejected_at:
                    status = 'REJECTED'
                    status_datetime = format_datetime(order.rejected_at)
                elif order.cancelled_at:
                    status = 'CANCELLED'
                    status_datetime = format_datetime(order.cancelled_at)
                elif order.received_at:
                    status = 'RECEIVED'
                    status_datetime = format_datetime(order.received_at)
                else:
                    status = 'PENDING'
                    status_datetime = ''

                customer = getattr(order, 'customer', None)
                doctor = getattr(order, 'doctor', None)
                data.append([
                    order.id,
                    getattr(customer, 'hn', ''),
                    getattr(customer, 'fullname', ''),
                    format_datetime(order.order_datetime) or '',
                    order.priority,
                    DUPLICATE_TRUE_ICON if duplicate_candidate else DUPLICATE_FALSE_ICON,
                    getattr(doctor, 'fullname', ''),
                    status,
                    status_datetime,
                    len(order.order_items),
                ])
        return data, orders

    def load_flagged_orders():
        result = list_orders_flagged_by_current_rule()
        if not result["ok"]:
            sg.popup_error(result["error"], title="Stewardship Queue")
            return []
        return result["orders"]

    def export_orders_to_excel(rows):
        export_rows = build_uploaded_order_export_rows()
        if not export_rows:
            sg.PopupQuickMessage('There are no order items available to export.')
            return

        filepath = show_save_query_dialog()
        if not filepath:
            sg.PopupQuickMessage('No file has been chosen.')
            return
        if not filepath.endswith('xlsx'):
            filepath += '.xlsx'

        df = pd.DataFrame(export_rows, columns=REQUIRED_UPLOADED_COLUMNS_ORDER)
        df.to_excel(filepath, index=False)
        sg.PopupQuickMessage('Orders have been saved in upload-compatible format.')

    def export_flagged_orders_to_excel(rows):
        export_rows = build_uploaded_review_export_rows(flagged_orders)
        if not export_rows:
            sg.PopupQuickMessage('The review queue is empty.')
            return

        filepath = show_save_query_dialog()
        if not filepath:
            sg.PopupQuickMessage('No file has been chosen.')
            return
        if not filepath.endswith('xlsx'):
            filepath += '.xlsx'

        df = pd.DataFrame(export_rows, columns=REQUIRED_UPLOADED_COLUMNS_ORDER)
        df.to_excel(filepath, index=False)
        sg.PopupQuickMessage('Review queue orders have been saved in upload-compatible format.')

    def build_uploaded_order_export_rows():
        export_rows = []
        for order in get_active_order_source().list_orders():
            customer = getattr(order, 'customer', None)
            patient_id = getattr(customer, 'hn', None) or getattr(order, 'customer_id', '')
            ordered_at = getattr(order, 'order_datetime', None)
            for item in getattr(order, 'order_items', []) or []:
                test = getattr(item, 'test', None)
                test_code = getattr(test, 'code', None)
                if not test_code:
                    continue
                export_rows.append({
                    'order_id': str(getattr(order, 'id', '')),
                    'patient_id': str(patient_id),
                    'test_code': str(test_code),
                    'order_time': ordered_at.isoformat() if ordered_at else '',
                    'priority': str(getattr(order, 'priority', 'routine') or 'routine'),
                })
        return export_rows

    def build_uploaded_review_export_rows(flagged_orders_local):
        return [
            {
                'order_id': str(order['order_id']),
                'patient_id': str(order['hn']),
                'test_code': str(order['test_code'] or ''),
                'order_time': str(order['ordered_at'] or ''),
                'priority': str(order['priority'] or 'routine'),
            }
            for order in flagged_orders_local
            if order.get('test_code')
        ]

    def refresh_source_views(window):
        rows, orders = load_orders()
        flagged_orders_local = load_flagged_orders()
        flagged_rows = flagged_order_rows(flagged_orders_local)
        order_table = window.find_element('-ORDER-TABLE-')
        order_table.update(values=rows)
        # A table refresh can leave selected row positions attached to new rows.
        order_table.Widget.selection_remove(order_table.Widget.selection())
        window.find_element('-STEWARD-TABLE-').update(values=flagged_rows)
        update_source_status(window, get_active_order_source())
        update_row_counts(window, rows, flagged_rows)
        draw_priority_chart(window, orders)
        return rows, flagged_orders_local, flagged_rows

    data, initial_orders = load_orders()
    flagged_orders = load_flagged_orders()
    flagged_data = flagged_order_rows(flagged_orders)

    layout = [
        [sg.Button('New Order', key='-NEW-MANUAL-ORDER-'),
         sg.Button('Print Container Labels', key='-PRINT-CONTAINER-LABELS-'),
         sg.Button('Container Requirements', key='-CONTAINER-REQUIREMENTS-')],
        [sg.Button('Analyze', key='-ANALYZE-SELECTED-ORDERS-'),
         sg.Button('Analyze All', key='-ANALYZE-ALL-ORDERS-'),
         sg.Text('Pending tests in selected orders, or all orders displayed below.')],
        [sg.TabGroup(
            [
                [
                    sg.Tab(
                        'Order List',
                        [
                            [sg.Text(f'Total rows: {len(data)}', key='-ORDER-COUNT-')],
                            [sg.Table(values=data, headings=order_headings,
                                      key="-ORDER-TABLE-", auto_size_columns=True,
                                      select_mode=sg.TABLE_SELECT_MODE_EXTENDED,
                                      alternating_row_color='lightblue',
                                      font=('Arial', 11),
                                      expand_x=True, expand_y=True,
                                      enable_events=True,
                                      num_rows=8,
                                      )],
                            [
                                sg.Push(),
                                sg.Canvas(
                                    key='-PRIORITY-CHART-',
                                    size=(360, 150),
                                    background_color='white',
                                ),
                            ],
                        ],
                    ),
                    sg.Tab(
                        'Stewardship Queue',
                        [
                            [sg.Text(f'Total rows: {len(flagged_data)}', key='-STEWARD-COUNT-')],
                            [sg.Table(values=flagged_data, headings=flagged_order_headings,
                                      key="-STEWARD-TABLE-", auto_size_columns=True,
                                      alternating_row_color='misty rose',
                                      font=('Arial', 11),
                                      expand_x=True, expand_y=True,
                                      enable_events=True,
                                      num_rows=8,
                                      )],
                        ],
                    ),
                ]
            ],
            key="-ORDER-TABS-",
            expand_x=True,
            expand_y=True,
        )],
        [
            sg.Text('Data source:'),
            sg.Combo(source_options, default_value=order_source_label(), key='-DATA-SOURCE-', readonly=True, enable_events=True),
            sg.Button('Load Uploaded File', key='-LOAD-UPLOADED-'),
            sg.Button('Load Simulated Orders', key='-LOAD-SIMULATION-'),
            ],
        [sg.Text('', key='-SOURCE-STATUS-', size=(72, 2)),
        ],
        [sg.Text('Number orders:'), sg.Input('1', key='-NUM-ORDERS-', size=(8, 1))],
        [sg.Checkbox('Auto receive all orders', key='-AUTO-RECEIVE-', enable_events=True)],
        [sg.Button('Get Order', key='-GET-ORDER-'),
         sg.Button('Download Orders', key='-DOWNLOAD-ORDERS-'),
         sg.Button('Download Review Queue', key='-DOWNLOAD-REVIEW-'),
         sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)],
        [sg.Multiline('', key='-ORDER-ACTIVITY-LOG-', size=(70, 2), disabled=True,
                      expand_x=True, autoscroll=True)],
    ]

    window = create_window('Order List', layout=layout, modal=True, resizable=True, finalize=True)
    window['-ORDER-TABLE-'].bind("<Double-Button-1>", " Double")
    window['-STEWARD-TABLE-'].bind("<Double-Button-1>", " Double")
    update_source_status(window, get_active_order_source())
    update_row_counts(window, data, flagged_data)
    draw_priority_chart(window, initial_orders)
    while True:
        event, values = window.read()
        if event in ('Close', 'Exit', sg.WIN_CLOSED):
            break
        elif event == '-CONTAINER-REQUIREMENTS-':
            from app.system.manual_order_ui import configure_containers
            configure_containers()
        elif event == '-NEW-MANUAL-ORDER-':
            from app.system.manual_order_ui import new_manual_order
            if new_manual_order() is not None:
                set_selected_order_source(use_sqlite_order_source())
                window['-DATA-SOURCE-'].update('SQLite')
                data, flagged_orders, flagged_data = refresh_source_views(window)
        elif event == '-PRINT-CONTAINER-LABELS-':
            from app.system.manual_order_ui import print_labels
            selected = values.get('-ORDER-TABLE-', [])
            if type(get_active_order_source()) is not SQLiteOrderSource or not selected:
                sg.popup_error('Select SQLite and one or more manually created orders to print labels.')
            else:
                try:
                    label_result = print_labels([data[index][0] for index in selected])
                except Exception as exc:
                    sg.popup_error(f'Could not save labels: {exc}')
                else:
                    if label_result is not None:
                        path, opened = label_result
                        message = f'Labels saved to {path}.'
                        if not opened:
                            message += ' They could not be opened automatically.'
                        sg.popup_ok(message)
        elif event in ('-ANALYZE-SELECTED-ORDERS-', '-ANALYZE-ALL-ORDERS-'):
            if not isinstance(get_active_order_source(), SQLiteOrderSource):
                sg.popup_error('Select SQLite or import a Simulation run to analyze LIS orders.', keep_on_top=True)
                continue
            selected = values.get('-ORDER-TABLE-', [])
            if event == '-ANALYZE-SELECTED-ORDERS-' and not selected:
                sg.popup_error('Select one or more orders first.', keep_on_top=True)
                continue
            order_ids = [row[0] for row in data] if event == '-ANALYZE-ALL-ORDERS-' else [data[index][0] for index in selected]
            from app.system.lis_analysis import pending_item_ids_for_orders
            item_ids = pending_item_ids_for_orders(order_ids)
            if not item_ids:
                sg.popup_ok('No pending eligible tests in these orders.', keep_on_top=True)
                continue
            summary = run_lis_workflow_analysis(item_ids, parent=window)
            if summary is not None:
                window['-ORDER-ACTIVITY-LOG-'].update(
                    f'{summary.workflow_name}: {summary.analyzed} tests analyzed; {summary.rejected} orders rejected; '
                    f'{summary.makespan * 60:.2f} simulated minutes. Run {summary.run_id}\n', append=True)
            data, flagged_orders, flagged_data = refresh_source_views(window)
        elif event == '-DATA-SOURCE-' and values['-DATA-SOURCE-'] == 'Simulation':
            source = choose_simulation_source(parent=window)
            if source is not None:
                set_selected_order_source(source)
            window['-DATA-SOURCE-'].update(order_source_label())
            data, flagged_orders, flagged_data = refresh_source_views(window)
        elif event == '-LOAD-SIMULATION-':
            source = get_active_order_source()
            if not isinstance(source, ScenarioLISOrderSource) or source.belongs_to_other_project():
                source = choose_simulation_source(parent=window)
                if source is None:
                    continue
            try:
                loaded = generate_scenario_lis_orders(source, count=values['-NUM-ORDERS-'])
            except (ValueError, TypeError, OverflowError, SQLAlchemyError) as exc:
                sg.popup_error(str(exc), keep_on_top=True)
                continue
            set_selected_order_source(loaded)
            window['-DATA-SOURCE-'].update('Simulation')
            data, flagged_orders, flagged_data = refresh_source_views(window)
            window['-ORDER-ACTIVITY-LOG-'].update(
                f'Added {int(values["-NUM-ORDERS-"])} orders from scenario {loaded.scenario.name}; '
                f'{loaded.scenario.parameters.get("arrival_distribution", "fixed")} arrivals, '
                f'interval/mean {float(loaded.scenario.parameters.get("interarrival_time", 0)) * 60:g} min; '
                f'STAT {float(loaded.scenario.parameters.get("stat_probability", 0)) * 100:g}%; '
                f'{len(data)} total displayed; '
                f'batch {loaded.batch_id[:8]}.\n', append=True)
        elif event == '-DATA-SOURCE-':
            if values['-DATA-SOURCE-'] == 'SQLite':
                set_selected_order_source(use_sqlite_order_source())
                data, flagged_orders, flagged_data = refresh_source_views(window)
            else:
                try:
                    set_selected_order_source(use_uploaded_order_source())
                except UploadedOrderValidationError as exc:
                    sg.popup_error(str(exc), title='Uploaded Orders')
                    window['-DATA-SOURCE-'].update('SQLite')
                    set_selected_order_source(use_sqlite_order_source())
                data, flagged_orders, flagged_data = refresh_source_views(window)
        elif event == '-LOAD-UPLOADED-':
            filepath = show_open_order_data_dialog()
            if not filepath:
                sg.PopupQuickMessage('No file has been chosen.')
                continue
            try:
                load_uploaded_order_source(filepath)
                window['-DATA-SOURCE-'].update('Uploaded file')
                set_selected_order_source(use_uploaded_order_source())
            except UploadedOrderValidationError as exc:
                sg.popup_error(str(exc), title='Uploaded Orders')
                continue
            data, flagged_orders, flagged_data = refresh_source_views(window)
        elif event == '-ORDER-TABLE- Double' and values['-ORDER-TABLE-']:
            if isinstance(get_active_order_source(), SQLiteOrderSource):
                create_order_item_list_window(data[values['-ORDER-TABLE-'][0]][0])
            else:
                order = get_active_order_source().get_order(data[values['-ORDER-TABLE-'][0]][0])
                if order is not None:
                    show_uploaded_order_summary(order)
            data, flagged_orders, flagged_data = refresh_source_views(window)
        elif event == '-STEWARD-TABLE- Double' and values['-STEWARD-TABLE-']:
            show_stewardship_summary(flagged_orders[values['-STEWARD-TABLE-'][0]])
            data, flagged_orders, flagged_data = refresh_source_views(window)
        elif event == '-DOWNLOAD-ORDERS-':
            export_orders_to_excel(data)
        elif event == '-DOWNLOAD-REVIEW-':
            export_flagged_orders_to_excel(flagged_data)
        elif event == '-GET-ORDER-':
            # TODO: add code to check if the simulations run successfully
            with Session(engine) as session:
                current_user = session.scalar(select(User).where(User.username == session_manager.current_user))
                query = select(func.count(User.id)).where(User.active == True)
                doctor_query = select(Doctor).order_by(func.random())
                num_staff = session.scalar(query)
                query = select(Customer).order_by(func.random())
                env = simpy.rt.RealtimeEnvironment(factor=0.1, strict=False)
                staff = simpy.Resource(env, capacity=num_staff)
                doctors = session.scalars(select(Doctor)).all()
                tests = session.scalars(select(Test).where(Test.active == True)).all()
                records = {}
                for i in range(int(values['-NUM-ORDERS-'])):
                    customer = session.scalar(query)
                    doctor = random.choice(doctors)
                    if len(tests) == 0:
                        sg.popup_ok(f"Add some tests first.")
                        break
                    order = LabOrder(customer=customer,
                                     doctor=doctor,
                                     priority=random.choice(('routine', 'urgent')),
                                     order_datetime=datetime.datetime.now())
                    if values['-AUTO-RECEIVE-']:
                        env.process(run_order_receive(env, order, staff, 1, 5, records))
                    n = random.randint(1, len(tests))
                    ordered_items = set()
                    for test in random.choices(tests, k=n):
                        if test not in ordered_items:
                            order_item = LabOrderItem(test=test)
                            order.order_items.append(order_item)
                            ordered_items.add(test)
                    session.add(order)
                    session.commit()
                    publish_domain_event(
                        DomainEventName.ORDER_CREATED,
                        {
                            "order_id": str(order.id),
                            "customer_id": str(customer.id),
                        },
                    )
                    logger.info(f'LAB ORDER ID={order.id} ORDERED AT {order.order_datetime}')
                env.run()
                print('Done.')
                for order, value in records.items():
                    t, rejected = value
                    if not rejected:
                        order.received_at = order.order_datetime + datetime.timedelta(minutes=t)
                        order.receiver = current_user
                        logger.info(f'LAB ORDER ID={order.id} RECEIVED AT {order.received_at}')
                    else:
                        order.reason = random.choice(['Improper specimens collection', 'Not enough specimens', 'Tests not available'])
                        order.rejected_at = order.order_datetime + datetime.timedelta(minutes=t)
                        order.rejecter = current_user
                        print(f'Rejected {order.id} because {order.reason}.')
                        logger.info(f'LAB ORDER ID={order.id} REJECTED AT {order.rejected_at}')
                    session.add(order)
                session.commit()
            data, flagged_orders, flagged_data = refresh_source_views(window)
            window.refresh()
            popup_quick_message("Order(s) have arrived.", background_color='lightgreen')
    window.close()


@login_required
def run_lis_workflow_analysis(item_ids, *, parent=None):
    from app.system.lis_analysis import (analysis_workflow_choices, default_analysis_workflow,
                                         remember_analysis_workflow)
    from sqlalchemy.exc import SQLAlchemyError
    from app.project import project_session
    from app.system.analysis_floor import LISAnalysisSession
    from app.system.floor_view import create_floor_view_window
    try:
        choices = analysis_workflow_choices()
        chosen = default_analysis_workflow(choices)
        documents = {choice.label: choice for choice in choices}
        document = chosen.document
    except (ValueError, OSError) as exc:
        sg.popup_error(str(exc), keep_on_top=True)
        return None
    scenario = document.workflow.active_scenario
    layout = [[sg.Text('Choose workflow', font=('Arial', 15, 'bold'))],
              [sg.Combo(list(documents), default_value=chosen.label, key='workflow', readonly=True,
                        enable_events=True, size=(60, 1))],
              [sg.Text(f'Active scenario: {scenario.name if scenario else "None"}', key='scenario')],
              [sg.Text('Your workflow selection is remembered for the next analysis.')],
              [sg.Text(f'{len(item_ids)} test(s) selected. Finished or cancelled work is skipped.')],
              [sg.Text('Unreceived orders start at reception; received orders start after reception.\n'
                       'Reporting and validation steps set dates using your reporter/approver permissions.')],
              [sg.Text('', key='status')],
              [sg.Button('Analyze'), sg.Button('Cancel')]]
    dialog = create_window('Analyze through active workflow', layout, modal=True, parent=parent)
    try:
        while True:
            event, values = dialog.read()
            if event in (sg.WIN_CLOSED, 'Cancel'):
                return None
            if event == 'workflow':
                choice = documents.get(values.get('workflow'))
                scenario = choice.document.workflow.active_scenario if choice else None
                dialog['scenario'].update(f'Active scenario: {scenario.name if scenario else "None"}')
            if event == 'Analyze':
                choice = documents.get(values.get('workflow'))
                if choice is None:
                    sg.popup_error('Select a workflow first.', keep_on_top=True)
                    continue
                document = choice.document
                dialog['status'].update('Running workflow simulation…')
                dialog.refresh()
                project = project_session.active_project
                if project is not None and project.project_id != choice.project_id:
                    project = None
                try:
                    remember_analysis_workflow(choice)
                    live = LISAnalysisSession(item_ids, workflow_document=document,
                        operator_username=session_manager.current_user, project=project)
                    summary = create_floor_view_window(live.floor_project, live_session=live,
                        modal=True, parent=dialog)
                    if live.error:
                        sg.popup_error(f'Analysis was not saved: {live.error}', keep_on_top=True)
                except (ValueError, OSError, SQLAlchemyError) as exc:
                    sg.popup_error(f'Analysis was not saved: {exc}', keep_on_top=True)
                    return None
                return summary
    finally:
        dialog.close()


@login_required
def create_order_item_list_window(lab_order_id):
    def load_item_list():
        with Session(engine) as session:
            query = select(LabOrder).where(LabOrder.id == lab_order_id)
            order = session.scalar(query)
            items = []
            for item in order.order_items:
                items.append([
                    item.id,
                    item.test.code,
                    item.test.tmlt_name,
                    item.value_string or '',
                    format_datetime(item.reported_at) or '',
                    item.reporter or '',
                    format_datetime(item.approved_at) or '',
                    item.approver or '',
                    format_datetime(item.finished_at) or '',
                    format_datetime(item.cancelled_at) or '',
                ])
            return items

    items = load_item_list()
    with Session(engine) as session:
        query = select(LabOrder).where(LabOrder.id == lab_order_id)
        order = session.scalar(query)

        is_order_rejected = order.rejected_at is not None
        is_order_cancelled = order.cancelled_at is not None
        is_order_received = order.received_at is not None
        is_order_approved = order.approved_at is not None

        desc = """
        The table displays a list of items in the order. Click the Reject button to reject the order or click the Cancel button to cancel the order.
        """
        layout = [
            [sg.Text('HN:'), sg.Text(order.customer.hn),
             sg.Text('Name:'), sg.Text(f"{order.customer.fullname}"),
             sg.Text('Ordered At:'), sg.Text(f"{format_datetime(order.order_datetime)}"),
             ],
            [sg.Table(values=items, headings=['Item ID', 'Code', 'Name', 'Result', 'Reported At',
                                              'Reporter', 'Approved At', 'Approver', 'Finished At', 'Cancelled At'],
                      key="-ORDER-ITEM-TABLE-",
                      select_mode=sg.TABLE_SELECT_MODE_EXTENDED,
                      auto_size_columns=True,
                      alternating_row_color='lightgrey',
                      font=('Arial', 16),
                      expand_y=True,
                      expand_x=True,
                      enable_events=True,
                      )
             ],
            [sg.Button('Analyze', disabled=is_order_rejected or is_order_cancelled or is_order_approved),
             sg.Button('Analyze All', disabled=is_order_rejected or is_order_cancelled or is_order_approved),
             sg.Text('Simulated analysis using the active workflow and scenario.')],
            [
                sg.Button('Accept', button_color=('white', 'green'),
                          disabled_button_color=('white', 'lightgrey'),
                          disabled=is_order_received or is_order_rejected or is_order_cancelled),
                sg.Button('Approve', button_color=('white', 'green'),
                          disabled_button_color=('white', 'lightgrey'),
                          disabled=not is_order_received or is_order_rejected or is_order_cancelled or is_order_approved),
                sg.Button('Reject', button_color=('white', 'red'),
                       disabled_button_color=('white', 'lightgrey'),
                       disabled=is_order_approved or is_order_rejected or is_order_cancelled),
                sg.Button('Cancel', button_color=('white', 'red'),
                       disabled_button_color=('white', 'lightgrey'),
                       disabled=is_order_cancelled or is_order_rejected or is_order_approved),
                sg.Button('FHIR Preview'),
                sg.Button('PPC-125 Preview'),
                sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)
            ],
            [sg.Text(f'RECEIVED at {format_datetime(order.received_at)} by {order.receiver}',
                     key='receive-banner', pad=(5, 5), visible=False)],
            [sg.Text(f'APPROVED at {format_datetime(order.approved_at)} by {order.approver}',
                     background_color='green', text_color='white', pad=(5, 5), key='approve-banner', visible=False)],
            [sg.Text(f'REJECTED at {format_datetime(order.rejected_at)}: {order.reason}',
                     background_color='red', text_color='white', pad=(5,5), key='reject-banner', visible=False)],
        ]

        window = create_window('Ordered Item List', layout=layout, modal=True, finalize=True, resizable=True)
        window['-ORDER-ITEM-TABLE-'].bind("<Double-Button-1>", " Double")
        if order.rejected_at:
            window['reject-banner'].update(visible=True)
        elif order.approved_at:
            window['approve-banner'].update(visible=True)
        elif order.received_at:
            window['receive-banner'].update(visible=True)
    while True:
        event, values = window.read()
        if event in ('Exit', 'Close', sg.WIN_CLOSED):
            break
        elif event == 'FHIR Preview':
            create_order_fhir_preview_window(lab_order_id, parent=window)
        elif event == 'PPC-125 Preview':
            create_ppc125_preview_window(lab_order_id, parent=window)
        elif event in ('Analyze', 'Analyze All'):
            selected = values.get('-ORDER-ITEM-TABLE-', [])
            if event == 'Analyze' and not selected:
                sg.popup_error('Select one or more tests to analyze.', keep_on_top=True)
                continue
            item_ids = [row[0] for row in items] if event == 'Analyze All' else [items[index][0] for index in selected]
            run_lis_workflow_analysis(item_ids, parent=window)
            items = load_item_list()
            window['-ORDER-ITEM-TABLE-'].update(values=items)
            with Session(engine) as refresh_session:
                refreshed = refresh_session.get(LabOrder, lab_order_id)
                if refreshed.received_at:
                    window['receive-banner'].update(
                        f'RECEIVED at {format_datetime(refreshed.received_at)} by {refreshed.receiver}', visible=True)
                    window['Accept'].update(disabled=True)
                    window['Approve'].update(disabled=bool(refreshed.approved_at or refreshed.rejected_at or refreshed.cancelled_at))
                if refreshed.approved_at:
                    window['approve-banner'].update(
                        f'APPROVED at {format_datetime(refreshed.approved_at)} by {refreshed.approver}', visible=True)
                    for key in ('Analyze', 'Analyze All', 'Reject', 'Cancel'):
                        window[key].update(disabled=True)
        elif event == '-ORDER-ITEM-TABLE- Double' and values['-ORDER-ITEM-TABLE-']:
            create_item_detail_window(items[values['-ORDER-ITEM-TABLE-'][0]][0])
            items = load_item_list()
            window.find_element('-ORDER-ITEM-TABLE-').update(values=items)
            window.refresh()
        elif event == 'Reject':
            resp = sg.popup_ok_cancel('Are you sure want to reject this order?', title='Order Rejection')
            if resp == 'OK':
                with Session(engine) as session:
                    current_user = session.scalar(select(User).where(User.username == session_manager.current_user))
                    order = session.scalar(select(LabOrder).where(LabOrder.id == lab_order_id))
                    order.rejected_at = datetime.datetime.now()
                    order.rejecter = current_user
                    order.reason, order.comment = create_reject_reason_window()
                    session.add(order)
                    session.commit()
                    logger.info(f'LAB ORDER ID={order.id} REJECTED AT {order.rejected_at}')
                    sg.popup_ok('Order has been rejected.')
                    window.find_element('Reject').update(disabled=True)
                    window.find_element('Approve').update(disabled=True)
                    window.find_element('Accept').update(disabled=True)
                    window.find_element('Cancel').update(disabled=True)
                    window.find_element('reject-banner').update(f'REJECTED at {format_datetime(order.rejected_at)} by {order.rejector}',
                                                                visible=True)
                    window.find_element('approve-banner').update(visible=False)
                    window.find_element('receive-banner').update(visible=False)
        elif event == 'Accept':
            resp = sg.popup_ok_cancel('Are you sure want to accept this order?', title='Order Rejection')
            if resp == 'OK':
                with Session(engine) as session:
                    current_user = session.scalar(select(User).where(User.username == session_manager.current_user))
                    order = session.scalar(select(LabOrder).where(LabOrder.id == lab_order_id))
                    order.received_at = datetime.datetime.now()
                    order.receiver = current_user
                    session.add(order)
                    session.commit()
                    logger.info(f'LAB ORDER ID={order.id} RECEIVED AT {order.received_at}')
                    sg.popup_ok('Order has been received.')
                    window.find_element('Accept').update(disabled=True)
                    window.find_element('reject-banner').update(visible=False)
                    window.find_element('approve-banner').update(visible=False)
                    window.find_element('receive-banner').update(f'RECEIVED at {format_datetime(order.received_at)} by {order.receiver}',
                                                                 visible=True)
        elif event == 'Approve':
            resp = sg.popup_ok_cancel('Are you sure want to approve this order?', title='Order Rejection')
            if resp == 'OK':
                with Session(engine) as session:
                    current_user = session.scalar(select(User).where(User.username == session_manager.current_user))
                    order = session.scalar(select(LabOrder).where(LabOrder.id == lab_order_id))
                    proceed = True
                    for item in order.order_items:
                        if not item.reported_at:
                            resp = sg.popup_ok_cancel('Some tests have not been reported. Do you want to proceed?', title='Order Approval')
                            if resp != 'OK':
                                proceed = False
                            break
                    if proceed:
                        order.approved_at = datetime.datetime.now()
                        order.approver = current_user
                        for item in order.order_items:
                            item.approved_at = order.approved_at
                            item.approver = current_user
                            session.add(item)
                        session.add(order)
                        session.commit()
                        logger.info(f'LAB ORDER ID={order.id} APPROVED AT {order.approved_at}')
                        sg.popup_ok('Order has been approved.')
                        items = load_item_list()
                        window.find_element('-ORDER-ITEM-TABLE-').update(values=items)
                        window.find_element('Reject').update(disabled=True)
                        window.find_element('Approve').update(disabled=True)
                        window.find_element('Accept').update(disabled=True)
                        window.find_element('Cancel').update(disabled=True)
                        window.find_element('reject-banner').update(visible=False)
                        window.find_element('approve-banner').update(f'APPROVED at {format_datetime(order.approved_at)} by {order.approver}',
                                                                     visible=True)
                        window.find_element('receive-banner').update(visible=False)
        elif event == 'Cancel':
            resp = sg.popup_ok_cancel('Are you sure want to cancel this order?', title='Order Cancellation')
            if resp == 'OK':
                with Session(engine) as session:
                    current_user = session.scalar(select(User).where(User.username == session_manager.current_user))
                    order = session.scalar(select(LabOrder).where(LabOrder.id == lab_order_id))
                    order.cencelled_at = datetime.datetime.now()
                    order.canceller = current_user
                    session.add(order)
                    session.commit()
                    logger.info(f'LAB ORDER ID={order.id} CANCELLED AT {order.cancelled_at}')
                    sg.popup_ok('Order has been cancelled.')
                break
    window.close()


@login_required
def create_item_detail_window(item_id):
    with Session(engine) as session:
        item = session.scalar(select(LabOrderItem).where(LabOrderItem.id == item_id))
        actions = [
            sg.Button('Approve',
                      button_color=('white', 'green'),
                      disabled_button_color=('white', 'lightgrey'),
                      disabled=item.approved_at is not None),
            sg.Button('Report',
                      button_color=('white', 'green'),
                      disabled_button_color=('white', 'lightgrey'),
                      disabled=item.reported_at is not None),
            sg.Button('Save', button_color=('white', 'green')),
            sg.Button('Cancel', button_color=('white', 'red'),
                      disabled_button_color=('white', 'lightgrey'),
                      disabled=item.cancelled_at is not None),
        ]

        if item.cancelled_at:
            is_item_cancelled = True
            actions = []
        else:
            is_item_cancelled = False

        layout = [
            [
                sg.Text('HN: ', font=('Arial', 16, 'bold')), sg.Text(item.order.customer.hn, font=('Arial', 16, 'bold')),
                sg.Text('Name: ', font=('Arial', 16, 'bold')), sg.Text(item.order.customer.fullname, font=('Arial', 16, 'bold')),
             ],
            [sg.Text('Code', font=('Arial', 14)), sg.InputText(item.test.code, disabled=True)],
            [sg.Text('Value', font=('Arial', 14)), sg.Input(item.value, key='-ITEM-VALUE-', disabled=is_item_cancelled)],
            [sg.Text('Comment', font=('Arial', 14))],
            [sg.Multiline(item.comment, key='-UPDATE-COMMENT-', size=(45, 10), disabled=is_item_cancelled)],
            actions,
            [sg.Button('Audit Trail'), sg.Button('FHIR Preview'), sg.Button('HL7 V2 Preview'),
             sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)],
        ]
    window = create_window('Lab Order Item Detail', layout=layout, modal=True, resizable=True)
    while True:
        event, values = window.read()
        if event in ('Exit', 'Close', sg.WIN_CLOSED):
            break
        elif event == 'Cancel':
            response = sg.popup_ok_cancel('Are you sure want to cancel this item?')
            if response == 'OK':
                with Session(engine) as session:
                    current_user = session.scalar(select(User).where(User.username == session_manager.current_user))
                    item = session.scalar(select(LabOrderItem).where(LabOrderItem.id == item_id))
                    item.cancelled_at = datetime.datetime.now()
                    item.canceller = current_user
                    session.add(item)
                    session.commit()
                    logger.info(f'LAB ORDER ITEM ID={item.id} CANCELLED AT {item.cancelled_at}')
                break
        elif event == 'Report':
            ready_to_report = False
            if values['-ITEM-VALUE-']:
                with Session(engine) as session:
                    item = session.scalar(select(LabOrderItem).where(LabOrderItem.id == item_id))
                    if values['-ITEM-VALUE-'] != item.value:
                        if not item.value:
                            sg.popup_error('Please save the result before reporting.')
                        else:
                            choice = sg.popup_ok_cancel(f'The results has changed but not saved. The current value is {item.value}. Do you want to report the new value?')
                            if choice == 'OK':
                                ready_to_report = True
                                value = values['-ITEM-VALUE-']
                    else:
                        value = item.value
                    if ready_to_report:
                        current_user = session.scalar(select(User).where(User.username == session_manager.current_user))
                        if current_user.has_role('reporter'):
                            response = sg.popup_ok_cancel('Are you sure want to report this item?')
                            if response == 'OK':
                                item.reported_at = datetime.datetime.now()
                                item._value = value
                                item.reporter = current_user
                                session.add(item)
                                session.commit()
                                logger.info(f'LAB ORDER ITEM ID={item.id} REPORTED AT {item.reported_at}')
                        else:
                            sg.popup_error(f'{current_user.username} has no permission to report.')
            else:
                sg.popup_error(f'The result is empty.')
        elif event == 'Approve':
            with Session(engine) as session:
                current_user = session.scalar(select(User).where(User.username == session_manager.current_user))
                if current_user.has_role('approver'):
                    response = sg.popup_ok_cancel('Are you sure want to approve this item?')
                    if response == 'OK':
                        item = session.scalar(select(LabOrderItem).where(LabOrderItem.id == item_id))
                        item.approved_at = datetime.datetime.now()
                        item.approver = current_user
                        session.add(item)
                        session.commit()
                        logger.info(f'LAB ORDER ITEM ID={item.id} APPROVED AT {item.approved_at}')
                        window.find_element('Approve').update(disabled=True)
                else:
                    sg.popup_error(f'{current_user.username} has no permission to approve.')
                break
        elif event == 'Save':
            response = sg.popup_ok_cancel('Are you sure want to update the data?')
            if response == 'OK':
                with Session(engine) as session:
                    item = session.scalar(select(LabOrderItem).where(LabOrderItem.id == item_id))
                    item._value = values['-ITEM-VALUE-']
                    item.comment = values['-UPDATE-COMMENT-']
                    if not item.updated_at:
                        item.finished_at = datetime.datetime.now()
                    item.updated_at = datetime.datetime.now()
                    item.approved_at = None
                    session.add(item)
                    session.commit()
                    logger.info(f'LAB ORDER ITEM ID={item.id} UPDATED AT {item.updated_at}')
                    sg.popup_ok('Results have been updated.')
                    window.find_element('Approve').update(disabled=False)
                break
        elif event == 'Audit Trail':
            create_lab_order_item_version_list_window(item_id)
        elif event == 'FHIR Preview':
            create_fhir_preview_window(item_id, parent=window)
        elif event == 'HL7 V2 Preview':
            create_hl7_preview_window(item_id, parent=window)
    window.close()


@login_required
def create_fhir_preview_window(item_id, *, parent=None):
    from app.system.fhir_preview import result_observation
    with Session(engine) as session:
        item = session.get(LabOrderItem, item_id)
        if item is None:
            sg.popup_error('This result no longer exists.')
            return
        payload = json.dumps(result_observation(item), ensure_ascii=False, indent=2, allow_nan=False)
    _show_fhir_json(payload, 'FHIR R4 · Observation · Saved result', parent=parent)


@login_required
def create_order_fhir_preview_window(order_id, *, parent=None):
    from app.system.fhir_preview import order_bundle
    with Session(engine) as session:
        order = session.get(LabOrder, order_id)
        if order is None:
            sg.popup_error('This order no longer exists.')
            return
        payload = json.dumps(order_bundle(order), ensure_ascii=False, indent=2, allow_nan=False)
    _show_fhir_json(payload, 'FHIR R4 · Order Bundle · All saved order items', parent=parent)


def _show_fhir_json(payload, heading, *, parent=None):
    layout = [
        [sg.Text(heading)],
        [sg.Text('Preview uses saved data. Save any edits before previewing.')],
        [sg.Multiline(payload, key='-FHIR-JSON-', size=(90, 30), disabled=True,
                      font=('Courier', 11), expand_x=True, expand_y=True)],
        [sg.Button('Copy JSON'), sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)],
    ]
    preview = create_window('FHIR Preview', layout, modal=True, parent=parent, resizable=True)
    try:
        while True:
            event, _ = preview.read()
            if event in (sg.WIN_CLOSED, 'Close'):
                break
            if event == 'Copy JSON':
                preview.TKroot.clipboard_clear()
                preview.TKroot.clipboard_append(payload)
    finally:
        preview.close()


@login_required
def create_hl7_preview_window(item_id, *, parent=None):
    from app.system.hl7_preview import result_message
    with Session(engine) as session:
        item = session.get(LabOrderItem, item_id)
        if item is None:
            sg.popup_error('This result no longer exists.')
            return
        payload = result_message(item)
    layout = [
        [sg.Text('HL7 v2.5.1 · ORU^R01 · Saved result')],
        [sg.Text('Preview uses saved data. Save any edits before previewing.')],
        [sg.Multiline(payload.replace('\r', '\n'), key='-HL7-MESSAGE-', size=(100, 22),
                      disabled=True, font=('Courier', 11), horizontal_scroll=True,
                      expand_x=True, expand_y=True)],
        [sg.Button('Copy Message'), sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)],
    ]
    preview = create_window('HL7 V2 Preview', layout, modal=True, parent=parent, resizable=True)
    try:
        while True:
            event, _ = preview.read()
            if event in (sg.WIN_CLOSED, 'Close'):
                break
            if event == 'Copy Message':
                preview.TKroot.clipboard_clear()
                preview.TKroot.clipboard_append(payload)
    finally:
        preview.close()


@login_required
def create_ppc125_preview_window(order_id, *, parent=None):
    from app.system.ppc125_preview import order_preview
    with Session(engine) as session:
        order = session.get(LabOrder, order_id)
        if order is None:
            sg.popup_error('This order no longer exists.')
            return
        codes = list(dict.fromkeys(item.test.code for item in order.order_items if not item.cancelled_at))
    layout = [
        [sg.Text('PPC 125 Protocol v1.0 · LIS → Analyzer · Sample ID mode')],
        [sg.Text('Sample ID'), sg.Input(str(order_id), key='sample', size=(23, 1)),
         sg.Text('Disk'), sg.Input('1', key='disk', size=(3, 1)),
         sg.Text('Cup position'), sg.Input('1', key='position', size=(3, 1)),
         sg.Text('Diluent'), sg.Combo(['N', 'Y'], default_value='N', readonly=True, key='diluent', size=(3, 1))],
        [sg.Text('Specimen'), sg.Combo(['1 Serum', '2 Urine', '3 CSF', '4 Suprnt', '5 Others'],
            default_value='1 Serum', readonly=True, key='specimen'),
         sg.Text('Preview settings only; no message is sent.')],
        [sg.Text('Test mapping: LIS code=analyzer code (one per line)')],
        [sg.Multiline('\n'.join(f'{code}={code}' for code in codes), key='mapping', size=(90, 4), expand_x=True)],
        [sg.Button('Update Preview')],
        [sg.Text('', key='-PPC-NOTES-', size=(110, 4), expand_x=True)],
        [sg.TabGroup([[
            sg.Tab('Order records', [[sg.Multiline('', key='-PPC-RECORDS-', size=(110, 18),
                disabled=True, font=('Courier', 11), horizontal_scroll=True, expand_x=True, expand_y=True)]]),
            sg.Tab('Framed exchange', [[sg.Multiline('', key='-PPC-EXCHANGE-', size=(110, 18),
                disabled=True, font=('Courier', 11), horizontal_scroll=True, expand_x=True, expand_y=True)]]),
        ]], expand_x=True, expand_y=True)],
        [sg.Button('Copy Records'), sg.Button('Copy Exchange'),
         sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)],
    ]
    preview = create_window('PPC-125 Preview', layout, modal=True, parent=parent, resizable=True)
    result = None

    def update(values):
        nonlocal result
        result = None
        try:
            mapping = {}
            for line in values['mapping'].splitlines():
                if not line.strip():
                    continue
                source, separator, target = line.partition('=')
                if not separator or source.strip() not in codes or source.strip() in mapping:
                    raise ValueError('Each mapping must be a unique LIS code=analyzer code from this order.')
                mapping[source.strip()] = target.strip()
            with Session(engine) as session:
                order = session.get(LabOrder, order_id)
                if order is None:
                    raise ValueError('This order no longer exists.')
                result = order_preview(order, sample_id=values['sample'], disk=values['disk'],
                    position=values['position'], diluent=values['diluent'],
                    specimen=values['specimen'].split()[0], test_codes=mapping)
            preview['-PPC-RECORDS-'].update('\n'.join(result.records))
            preview['-PPC-EXCHANGE-'].update(result.exchange)
            preview['-PPC-NOTES-'].update('\n'.join(result.notes))
        except ValueError as exc:
            preview['-PPC-RECORDS-'].update('')
            preview['-PPC-EXCHANGE-'].update('')
            preview['-PPC-NOTES-'].update(str(exc))
        preview['Copy Records'].update(disabled=result is None)
        preview['Copy Exchange'].update(disabled=result is None)

    try:
        update(dict(sample=str(order_id), disk='1', position='1', diluent='N',
                    specimen='1 Serum', mapping='\n'.join(f'{code}={code}' for code in codes)))
        while True:
            event, values = preview.read()
            if event in (sg.WIN_CLOSED, 'Close'):
                break
            if event in ('Update Preview', 'Copy Records', 'Copy Exchange'):
                update(values)
            if result is not None and event in ('Copy Records', 'Copy Exchange'):
                payload = '\r'.join(result.records) + '\r' if event == 'Copy Records' else result.exchange
                preview.TKroot.clipboard_clear()
                preview.TKroot.clipboard_append(payload)
    finally:
        preview.close()


@login_required
def create_customer_list_window():
    data = []
    with Session(engine) as session:
        for customer in session.scalars(select(Customer)):
            data.append([
                customer.id, customer.hn, customer.fullname, customer.dob
            ])
    layout = [
        [sg.Text('Search'), sg.InputText(key='-QUERY-'), sg.Button('Go'),
         sg.Button('Clear', button_color=('white', 'red'))],
        [sg.Table(headings=['ID', 'HN', 'Name', 'DOB'],
                  values=data, key='-CUSTOMER-TABLE-', enable_events=True, expand_x=True, expand_y=True)],
        [sg.Exit(button_color=DANGER_BUTTON_COLOR)]
    ]

    flt_data = data
    window = create_window('Users',
                       layout=layout,
                       resizable=True,
                       modal=True,
                       finalize=True,
                       )
    window['-CUSTOMER-TABLE-'].bind("<Double-Button-1>", " Double")

    while True:
        event, values = window.read()
        if event in ['Exit', sg.WIN_CLOSED]:
            break
        elif event == '-CUSTOMER-TABLE- Double' and values['-CUSTOMER-TABLE-']:
            customer_id = flt_data[values['-CUSTOMER-TABLE-'][0]][0]
            create_customer_order_list_window(customer_id)
        elif event == 'Go':
            flt_data = []
            for cust in data:
                if values['-QUERY-'] in cust[1] or values['-QUERY-'] in cust[2]:
                    flt_data.append(cust)
            if not flt_data:
                flt_data = data
            window.find_element('-CUSTOMER-TABLE-').update(values=flt_data)
        elif event == 'Clear':
            window.find_element('-QUERY-').update('')
            window.find_element('-CUSTOMER-TABLE-').update(values=data)
    window.close()


@login_required
def create_customer_order_list_window(customer_id):
    with Session(engine) as session:
        query = select(Customer).where(Customer.id == customer_id)
        customer = session.scalar(query)
        treedata = sg.TreeData()
        for order in customer.orders:
            treedata.insert('',
                            f"Order-{order.id}",
                            f"Order:{order.id}",
                            [format_datetime(order.received_at)])
            for item in order.order_items:
                treedata.insert(f"Order-{order.id}", item.id, f"Item:{item.id}",
                                ['', item.test.code, item.test.label, item.value,
                                 format_datetime(item.finished_at),
                                 format_datetime(item.reported_at),
                                 item.reporter,
                                 item.approved_at,
                                 item.approver,
                                 ])
        layout = [
            [sg.Tree(data=treedata, headings=['Received At', 'Code', 'Label', 'Value',
                                              'Finished At', 'Reported At', 'Reporter',
                                              'Approved At', 'Approver'],
                     auto_size_columns=True, show_expanded=True, expand_y=True, expand_x=True)],
            [sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)]
        ]

        window = create_window('Customer Orders',
                           layout=layout,
                           resizable=True,
                           modal=True,
                           finalize=True)
        while True:
            event, values = window.read()
            if event in ['Exit', sg.WIN_CLOSED]:
                break
        window.close()


@login_required
def create_reject_reason_window():
    layout = [
        [sg.Text('Please select the reason:')],
        [sg.Combo(['Improper specimens collection', 'Not enough specimens', 'Tests not available'], key='-REASON-')],
        [sg.Multiline(size=(40, 10), key='-COMMENT-')],
        [sg.Ok('Submit'), sg.Cancel('Cancel')]
    ]
    window = create_window('Ordered Item List', layout=layout, modal=True, finalize=True)
    while True:
        event, values = window.read()
        if event in ('Exit', sg.WIN_CLOSED, 'Cancel', 'Submit'):
            break
    window.close()
    return values.get('-REASON-'), values.get('-COMMENT-')


@login_required
def create_lab_order_item_version_list_window(item_id):
    versions = []
    with Session(engine) as session:
        item = session.scalar(select(LabOrderItem).where(LabOrderItem.id == item_id))
        for n, ver in enumerate(item.versions, start=1):
            if ver._value:
                value = ver._value if ver.test.scale != 'Quantitative' else float(ver._value),
            else:
                value = None
            versions.append([
                n,
                value or '',
                format_datetime(ver.reported_at) or '',
                ver.reporter or '',
                format_datetime(ver.approved_at) or '',
                ver.approver or '',
                ver.comment,
                format_datetime(ver.updated_at) or '',
                ver.updater or '',
            ])

        layout = [
            [sg.Text('ID: '), sg.Text(item.id),
             sg.Text('Label: '), sg.Text(item.test.label),
             sg.Text('HN: '), sg.Text(item.order.customer.hn),
             sg.Text('Patient: '), sg.Text(item.order.customer.fullname),
             ],
            [sg.Table(values=versions, headings=['Version', 'Value', 'Reported At',
                                                 'Reporter', 'Approved At', 'Approver', 'Comment',
                                                 'Updated At', 'Updater'],
                      key="-VERSION-TABLE-",
                      auto_size_columns=True,
                      alternating_row_color='lightyellow',
                      font=('Arial', 16),
                      enable_events=True)
             ],
            [sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)]
        ]
        window = create_window('Lab Order Item Detail', layout=layout, modal=True, resizable=True)
    while True:
        event, values = window.read()
        if event in ('Exit', sg.WIN_CLOSED):
            break
    window.close()


@login_required
def create_analysis_window():
    def pending_rows():
        with Session(engine) as session:
            items = session.scalars(select(LabOrderItem).join(LabOrder).where(
                LabOrderItem.finished_at.is_(None), LabOrderItem.cancelled_at.is_(None),
                LabOrderItem.reported_at.is_(None), LabOrderItem.approved_at.is_(None),
                LabOrder.cancelled_at.is_(None), LabOrder.rejected_at.is_(None), LabOrder.approved_at.is_(None)
            ).order_by(LabOrderItem.id))
            return [[item.id, item.order_id, item.test.code, item.test.label,
                     format_datetime(item.order.received_at) if item.order.received_at else 'Not received',
                     item.order.customer.hn, item.order.customer.fullname] for item in items]

    rows = pending_rows()
    layout = [[sg.Text('Analyze through active workflow', font=('Arial', 18, 'bold'))],
              [sg.Text('Analyze selects highlighted tests; Analyze All sends every pending test shown below.')],
              [sg.Table(values=rows, headings=['Item ID', 'Order ID', 'Code', 'Test', 'Received At', 'HN', 'Patient'],
                        key='tests', select_mode=sg.TABLE_SELECT_MODE_EXTENDED, auto_size_columns=True,
                        expand_x=True, expand_y=True, num_rows=16)],
              [sg.Button('Analyze'), sg.Button('Analyze All'), sg.Button('Refresh'),
               sg.Push(), sg.CloseButton('Close', button_color=DANGER_BUTTON_COLOR)]]
    window = create_window('Analysis', layout, modal=True, resizable=True)
    try:
        while True:
            event, values = window.read()
            if event in (sg.WIN_CLOSED, 'Close'):
                break
            if event in ('Analyze', 'Analyze All'):
                selected = values.get('tests', [])
                if event == 'Analyze' and not selected:
                    sg.popup_error('Select one or more tests to analyze.', keep_on_top=True)
                    continue
                ids = [row[0] for row in rows] if event == 'Analyze All' else [rows[index][0] for index in selected]
                if not ids:
                    sg.popup_ok('No pending tests to analyze.', keep_on_top=True)
                    continue
                run_lis_workflow_analysis(ids, parent=window)
            if event in ('Analyze', 'Analyze All', 'Refresh'):
                rows = pending_rows()
                window['tests'].update(values=rows)
    finally:
        window.close()


def run_test(env, item, instrument, min_duration, max_duration, records):
    with instrument.request() as req:
        print(f'ID={item.id} {item.test.code} waiting to be analyzed...')
        yield req
        print(f'Analyzing ID={item.id} {item.test.code}...')
        yield env.timeout(random.randint(min_duration, max_duration))
        print(f'ID={item.id} {item.test.code} Done.')
        # print(print_stats(instrument))
    records[item] = env.now


def run_order_receive(env, order, staff, min_duration, max_duration, records):
    with staff.request() as req:
        yield req
        rejected = random.choices([True, False], weights=[0.05, 0.95], k=1)
        print(f'Receiving order {order.id}...')
        yield env.timeout(random.randint(min_duration, max_duration))
    records[order] = (env.now, rejected[0])
