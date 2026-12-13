"""Searchable inventory; browsing never dispatches a printer operation."""
import json
from dataclasses import asdict

from PySide6.QtWidgets import (
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from .domain import Action
from .printer_names import with_discovered_names
from .query_catalog import CATALOG
from .safety import READ_ONLY


class QueryManager(QWidget):
    def __init__(self, store, service, refresh, voice_state, aliases, limits=None):
        super().__init__()
        self.store, self.service, self.voice_state = store, service, voice_state
        self.limits = limits
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Read-only information and state-changing operations are listed separately. Select a row for details."))
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search questions, synonyms, operations, macros or printer names")
        self.search.textChanged.connect(self.reload)
        layout.addWidget(self.search)
        for title, callback in (("Refresh approved-printer capabilities (read-only)", refresh),
                                ("Edit selected printer's voice aliases", aliases)):
            button = QPushButton(title)
            button.clicked.connect(callback)
            layout.addWidget(button)
        tabs = QTabWidget()
        self.queries, self.operations = QTableWidget(0, 6), QTableWidget(0, 6)
        for table, title in ((self.queries, "Read-only queries"), (self.operations, "State-changing operations && macros")):
            table.setHorizontalHeaderLabels(["Identifier", "Purpose / aliases", "Printers", "Voice availability", "Safety", "Capabilities / approval"])
            table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.itemSelectionChanged.connect(lambda table=table: self.inspect(table))
            tabs.addTab(table, title)
        layout.addWidget(tabs)
        self.detail = QTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(160)
        layout.addWidget(self.detail)
        self.details = {}
        self.reload()

    def reload(self):
        search = self.search.text().casefold()
        printers = self.store.printers()
        recognized = [with_discovered_names(p, self.store.discovered_names(p)) for p in printers]
        names = "; ".join(" / ".join((p.name, *p.aliases)) for p in recognized) or "No enrolled printers"
        queries, operations = [], []
        self.details = {}
        for spec in CATALOG.values():
            supported = "; ".join(f"{p.name}: {self.service.support(p.id, spec) if p.approved else 'not approved'}" for p in printers) or "Not verified"
            queries.append((spec.id, spec.description + " / " + "; ".join(spec.examples), names,
                            self.voice_state(), "READ ONLY", supported))
            self.details[spec.id] = json.dumps(asdict(spec), indent=2)
        for action in Action:
            if action in READ_ONLY:
                continue
            key = "operation:" + action.value
            operations.append((key, action.value.replace("_", " "), names, self.voice_state(),
                               "CHANGES PRINTER STATE", "Mandatory safety validation; confirmation policy applies"))
            self.details[key] = "Review and execution occur through the safety engine. Browsing this inventory sends no command."
            if action == Action.MOVE:
                operations[-1] = (key, 'Move X minus 20 / go to X 150 / raise Z by 10', names, self.voice_state(),
                                  'STATE CHANGE: MOVE / ALWAYS CONFIRM', 'Fresh verified Cartesian/CoreXY single-axis XYZ only')
                self.details[key] += '\nAbsolute destinations are MACHINE coordinates. Physical directions/bed moves require clarification. ' \
                                     'Active mesh/transforms, delta and other unsupported kinematics are blocked. Physical clearance is never inferred.'
                if self.limits:
                    self.details[key] += '\n' + json.dumps({p.name:self.limits.describe(p.id) for p in printers}, indent=2)
        for printer in recognized:
            for macro in self.store.macros(printer.id).values():
                key = f"macro:{printer.id}:{macro.name}"
                approved = printer.approved and macro.approved and macro.enabled and macro.reviewed
                operations.append((key, macro.description + " / " + ", ".join(macro.aliases),
                                    " / ".join((printer.name, *printer.aliases)),
                                   self.voice_state() if approved else "Unavailable: review/approval required",
                                   "MACRO: STATE CHANGE / ALWAYS CONFIRM", "Reviewed" if approved else "Needs review / excluded"))
                self.details[key] = "Macro " + macro.name + "\n" + "\n".join(macro.review_notes) + "\n" + macro.definition
        for table, rows in ((self.queries, queries), (self.operations, operations)):
            rows = [row for row in rows if search in " ".join(row).casefold()]
            table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    table.setItem(i, j, QTableWidgetItem(value))
            table.resizeColumnsToContents()
            table.setColumnWidth(0, 170)
            table.setColumnWidth(1, 280)
            table.setColumnWidth(2, 160)
            table.setColumnWidth(3, 190)
            table.setColumnWidth(4, 150)
            table.setColumnWidth(5, 300)

    def inspect(self, table):
        row = table.currentRow()
        item = table.item(row, 0) if row >= 0 else None
        if item:
            self.detail.setPlainText(self.details.get(item.text(), ""))
