from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from functools import wraps
from pathlib import Path

from .dialogue import DialoguePreferences
from .dialogue import preferences as dialogue_preferences
from .domain import Macro, Printer
from .orb_settings import preferences as orb_preferences


def serialized(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self.lock:
            return method(self, *args, **kwargs)
    return call


def data_directory() -> Path:
    path = Path(os.environ.get("LOCALAPPDATA", Path.home() / ".local" / "share")) / "KlippyAssistant"
    path.mkdir(parents=True, exist_ok=True)
    return path


class Store:
    """Only settings/operational event codes are persisted. No utterance API exists."""

    def __init__(self, path: Path):
        self.path = path.resolve()
        self.lock = threading.RLock()
        # Reported labels belong to a live enrollment and are rediscovered after restart.
        self._discovered_names: dict[str, tuple[str, ...]] = {}
        self.name_revision = 0
        self._reported_selection: tuple[str, int] | None = None
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS printers(id TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS macros(printer TEXT, name TEXT, value TEXT NOT NULL,
              PRIMARY KEY(printer,name));
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, timestamp TEXT DEFAULT CURRENT_TIMESTAMP,
              printer TEXT, code TEXT);
        """)
        self.db.commit()

    @serialized
    def close(self):
        self.db.close()

    @serialized
    def get(self, key, default=None):
        if key == "selected" and self._reported_selection:
            return self._reported_selection[0]
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    @serialized
    def set(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))
        if key == "selected":
            self._reported_selection = None

    @serialized
    def select_reported(self, printer_id, revision):
        # Do not restore a remotely named selection as a trusted local selection after restart.
        self.set("selected", None)
        self._reported_selection = (printer_id, revision)

    @serialized
    def selection_revision(self, printer_id):
        if self._reported_selection and self._reported_selection[0] == printer_id:
            return self._reported_selection[1]
        return None

    @serialized
    def printers(self):
        return [Printer.model_validate_json(r[0]) for r in self.db.execute("SELECT value FROM printers")]

    @serialized
    def discovered_names(self, printer):
        return self._discovered_names.get(printer.id, ()) if printer.approved else ()

    @serialized
    def update_discovered_names(self, printer, names):
        if printer.approved and printer in self.printers() and names != self.discovered_names(printer):
            self._discovered_names[printer.id] = names
            self.name_revision += 1

    @serialized
    def clear_discovered_names(self, printer_id):
        if self._discovered_names.pop(printer_id, ()):
            self.name_revision += 1

    @serialized
    def save_printer(self, printer: Printer):
        previous = next((p for p in self.printers() if p.id == printer.id), None)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO printers VALUES (?,?)", (printer.id, printer.model_dump_json()))
        if previous != printer:
            self.name_revision += 1
        if not printer.approved or previous is None or previous.url != printer.url:
            self._discovered_names.pop(printer.id, None)

    @serialized
    def remove_printer(self, printer_id):
        with self.db:
            self.db.execute("DELETE FROM macros WHERE printer=?", (printer_id,))
            self.db.execute("DELETE FROM printers WHERE id=?", (printer_id,))
            if self.get("selected") == printer_id:
                self.db.execute("DELETE FROM settings WHERE key='selected'")
        self._discovered_names.pop(printer_id, None)
        if self.selection_revision(printer_id) is not None:
            self._reported_selection = None
        self.name_revision += 1

    @serialized
    def macros(self, printer_id):
        return {m.name: m for (value,) in self.db.execute(
            "SELECT value FROM macros WHERE printer=?", (printer_id,)
        ) for m in [Macro.model_validate_json(value)]}

    @serialized
    def replace_macros(self, printer_id, macros):
        with self.db:
            self.db.execute("DELETE FROM macros WHERE printer=?", (printer_id,))
            self.db.executemany("INSERT INTO macros VALUES (?,?,?)", [
                (printer_id, m.name, m.model_dump_json()) for m in macros.values()
            ])

    @serialized
    def event(self, printer_id, code):
        allowed = {"disconnected", "connected", "fault", "mmu_fault", "paused", "command_sent", "outcome_unknown"}
        if code not in allowed:
            raise ValueError("Operational codes only")
        with self.db:
            self.db.execute("INSERT INTO events(printer,code) VALUES (?,?)", (printer_id, code))
            self.db.execute("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 1000)")

    @serialized
    def export(self, path: Path):
        # Macros/addresses are private user configuration. Never export credentials.
        payload = {"version": 3, "preferences": {key: self.get(key, default) for key, default in
                   (("followup_seconds", 30), ("confirmation_seconds", 30), ("spoken", True),
                    ("monitor_enabled", True), ("wake_threshold", .22), ("response_style", "brief"),
                    ("voice_orb", {}),('personality',{'style':'friendly','length':'short'}))}, "printers": [p.model_dump(mode="json") for p in self.printers()],
                   "selected": self.get("selected"), "listening": self.get("listening", {}),
                   "macros": {p.id: [m.model_dump(mode="json") for m in self.macros(p.id).values()]
                              for p in self.printers()}}
        waiting = self.get('limits_review_required', {})
        payload['restriction_candidates'] = {
            p.id: waiting.get(p.id, {'overrides': self.get('printer_limit_overrides', {}).get(p.id, {}),
                                     'heater_caps': self.get('heater_limits', {}).get(p.id, {})})
            for p in self.printers()
        }
        style,length = dialogue_preferences(self)
        payload['preferences']['personality'] = {'style':style,'length':length}
        payload['preferences']['response_style'] = {'short':'brief','standard':'conversational','detailed':'detailed'}[length]
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    @serialized
    def restore(self, path: Path):
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") not in (1, 2, 3):
            raise ValueError("Unsupported backup")
        printers = [Printer.model_validate_json(json.dumps(p)) for p in payload["printers"]]
        registries = {p.id: [Macro.model_validate_json(json.dumps(m)) for m in
                            payload.get("macros", {}).get(p.id, [])] for p in printers}
        if len({p.id for p in printers}) != len(printers):
            raise ValueError("Duplicate printer identifiers")
        for registry in registries.values():
            if len({m.name for m in registry}) != len(registry):
                raise ValueError("Duplicate macro names")
        preferences = payload.get("preferences", {})
        allowed = {"followup_seconds": (0, 120), "confirmation_seconds": (10, 120),
                   "wake_threshold": (.01, 1)}
        if not isinstance(preferences, dict) or set(preferences) - {*allowed, "spoken", "monitor_enabled", "response_style", "voice_orb",'personality'}:
            raise ValueError("Invalid preferences")
        for key, value in preferences.items():
            if key == "voice_orb":
                preferences[key] = orb_preferences(value).model_dump(mode="json")
            elif key=='personality':
                preferences[key] = DialoguePreferences.model_validate(value).model_dump(mode='json')
            elif key == "response_style":
                if not isinstance(value, str) or value not in {"brief", "conversational", "detailed"}:
                    raise ValueError("Invalid response style")
            elif key in allowed:
                low, high = allowed[key]
                if type(value) not in (int, float) or not low <= value <= high:
                    raise ValueError("Invalid preference range")
            elif type(value) is not bool:
                raise ValueError("Invalid preference type")
        if 'personality' in preferences:
            preferences['response_style'] = {'short':'brief','standard':'conversational','detailed':'detailed'}[preferences['personality']['length']]
        candidates = payload.get("restriction_candidates", {})
        if not isinstance(candidates, dict) or any(
            not isinstance(item, dict) or set(item) != {"overrides", "heater_caps"}
            or any(not isinstance(value, dict) for value in item.values()) for item in candidates.values()
        ):
            raise ValueError("Invalid restriction candidates")
        waiting = {p.id: candidates.get(p.id, self.get("limits_review_required", {}).get(p.id, {
            "overrides": self.get("printer_limit_overrides", {}).get(p.id, {}),
            "heater_caps": self.get("heater_limits", {}).get(p.id, {})
        })) for p in printers}
        # A SQLite online backup includes committed WAL pages before any mutation.
        backup = self.path.with_name(self.path.stem + ".before-restore-" + uuid.uuid4().hex[:12] + ".sqlite")
        destination = sqlite3.connect(backup)
        try:
            self.db.backup(destination)
        finally:
            destination.close()
        # Restored devices and macros require approval on this installation.
        with self.db:
            self.db.execute("DELETE FROM printers")
            self.db.execute("DELETE FROM macros")
            for p in printers:
                self.db.execute("INSERT INTO printers VALUES (?,?)", (p.id, p.model_copy(
                    update={"approved": False}).model_dump_json()))
                for m in registries[p.id]:
                    self.db.execute("INSERT INTO macros VALUES (?,?,?)", (p.id, m.name, m.model_copy(
                        update={"approved": False, "enabled": False, "reviewed": False}).model_dump_json()))
            self.db.execute("DELETE FROM settings WHERE key='selected'")
            for key, value in preferences.items():
                self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))
            # Heater bounds belong to a reviewed physical device, not a restored identifier.
            self.db.execute("DELETE FROM settings WHERE key='heater_limits'")
            self.db.execute("DELETE FROM settings WHERE key='printer_limit_overrides'")
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('limits_review_required',?)", (json.dumps(waiting),))
            self.db.execute("DELETE FROM settings WHERE key='remembered_choices'")
            # Recovery never silently restores immediate actions or an enabled microphone.
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('confirmations','{}')")
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('listening',?)",
                            (json.dumps({"mode": "manual", "enabled": False}),))
        self._discovered_names.clear()
        self._reported_selection = None
        self.name_revision += 1
        return backup


    @serialized
    def save_reviewed_limits(self, printer, overrides, heater_caps=None):
        if not printer.approved or printer not in self.printers() or self.get('selected') != printer.id:
            raise ValueError("Select the same approved printer before saving limits.")
        waiting = self.get('limits_review_required', {})
        if printer.id in waiting and heater_caps is None:
            raise ValueError("Review the restored heater and movement limits together.")
        changes = {'printer_limit_overrides': overrides}
        if heater_caps is not None:
            changes['heater_limits'] = heater_caps
        waiting.pop(printer.id, None)
        with self.db:
            for key, item in changes.items():
                entries = self.get(key, {})
                entries[printer.id] = item
                self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(entries)))
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('limits_review_required',?)", (json.dumps(waiting),))


class Credentials:
    """OS credential vault, excluded from SQLite, exports and diagnostic messages."""

    @staticmethod
    def get(printer_id):
        import keyring
        return keyring.get_password("KlippyAssistant", printer_id)

    @staticmethod
    def set(printer_id, secret):
        import keyring
        if secret:
            keyring.set_password("KlippyAssistant", printer_id, secret)
        else:
            try:
                keyring.delete_password("KlippyAssistant", printer_id)
            except keyring.errors.PasswordDeleteError:
                pass
