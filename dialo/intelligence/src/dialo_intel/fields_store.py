"""Custom AI fields: what Claude extracts from each meeting, and the HubSpot property each one fills.

An admin defines a field with a name, a prompt, an output type, where it goes in HubSpot, how it is
written (overwrite, only if empty, append with date, or suggest only), and the product and meeting type
it applies to. The analysis asks Claude for exactly the active fields, each with a source quote.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from dialo_intel.db import connect

OUTPUT_TYPES = {"text": "Text", "number": "Number", "date": "Date", "dropdown": "Dropdown",
                "multi_select": "Multi-select", "yes_no": "Yes / no"}
HUBSPOT_OBJECTS = {"deal": "Deal", "contact": "Contact", "company": "Company", "ticket": "Ticket"}
WRITE_RULES = {"overwrite": "Overwrite", "if_empty": "Only if empty", "append": "Append with date",
               "suggest": "Suggest only (rep approves)"}
PRODUCTS = ("any", "PRIME", "ComplyScore", "AInfinity", "IT Services")
MEETING_TYPES = ("any", "discovery", "demo", "follow-up", "QBR", "internal", "RFP review", "other")
WITH_OPTIONS = ("dropdown", "multi_select")
# Dialo's own deal properties: a custom field may not overwrite them
RESERVED_PROPERTIES = frozenset({"dialo_lead_score", "dialo_sentiment", "dialo_sentiment_score", "dialo_risk_flags",
                                 "dialo_buying_signals", "dialo_next_step", "dialo_meeting_type",
                                 "dialo_last_meeting_date"})
# HubSpot's own core properties: a meeting transcript must never rename a deal, move its stage or change its owner
CORE_PROPERTIES = {
    "deal": frozenset({"dealname", "dealstage", "amount", "closedate", "pipeline", "hubspot_owner_id", "dealtype",
                       "description", "createdate", "closed_lost_reason", "closed_won_reason"}),
    "contact": frozenset({"email", "firstname", "lastname", "phone", "mobilephone", "company", "jobtitle",
                          "lifecyclestage", "hubspot_owner_id", "website", "address", "city", "state", "zip",
                          "country", "createdate"}),
    "company": frozenset({"name", "domain", "website", "phone", "industry", "lifecyclestage", "hubspot_owner_id",
                          "description", "address", "city", "state", "zip", "country", "numberofemployees",
                          "annualrevenue", "createdate"}),
    "ticket": frozenset({"subject", "content", "hs_pipeline", "hs_pipeline_stage", "hubspot_owner_id", "createdate"}),
}
PROPERTY_NAME = re.compile(r"[a-z][a-z0-9_]{0,99}")
MAX_NAME, MAX_PROMPT, MAX_OPTIONS, MAX_OPTION = 60, 500, 30, 100
MAX_ACTIVE = 20                    # the analysis keeps at most 20 custom fields (models.LIST_CAPS)


class FieldError(ValueError):
    """A field definition that can't be saved; the message says what to fix."""


@dataclass(frozen=True)
class FieldDef:
    key: str                       # snake_case, the key in the analysis
    name: str
    prompt: str
    output_type: str
    options: tuple[str, ...]
    hubspot_object: str
    hubspot_property: str
    write_rule: str
    product: str
    meeting_type: str
    active: bool = True
    id: int | None = None

    @property
    def rule_label(self) -> str:
        return WRITE_RULES[self.write_rule]


def _default(key, name, prompt, output_type="text", product="any") -> FieldDef:
    return FieldDef(key, name, prompt, output_type, (), "deal", f"dialo_cf_{key}", "overwrite", product, "any")


# The fields Dialo always extracted, so a fresh install behaves exactly as before
DEFAULT_FIELDS = (
    _default("payer_type", "Payer type", "What type of payer is the customer (commercial, Medicaid, Medicare, "
             "provider group)?", product="PRIME"),
    _default("number_of_providers", "Number of providers", "How many providers does the customer have?",
             "number", "PRIME"),
    _default("number_of_vendors", "Number of vendors", "How many third-party vendors are in scope?",
             "number", "ComplyScore"),
    _default("frameworks_in_scope", "Frameworks in scope", "Which compliance frameworks are in scope "
             "(SOC 2, HIPAA, ISO 27001...)?", product="ComplyScore"),
    _default("current_system", "Current system", "What system or vendor does the customer use today?"),
    _default("competitor", "Competitor mentioned", "Which competitor did the customer mention?"),
    _default("decision_date", "Decision date", "When will the customer decide?", "date"),
    _default("budget", "Budget stated", "What budget did the customer mention?"),
)


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:40]


def _options(raw: str) -> tuple[str, ...]:
    found = []
    for part in re.split(r"[,\n]", raw or ""):
        option = part.strip()
        if option and option not in found:
            found.append(option[:MAX_OPTION])
    return tuple(found[:MAX_OPTIONS])


def _choice(value: str, allowed, what: str) -> str:
    if value not in allowed:
        raise FieldError(f"Choose a valid {what}.")
    return value


def _property(prop: str, hubspot_object: str) -> str:
    if not PROPERTY_NAME.fullmatch(prop):
        raise FieldError("The HubSpot property is its internal name: lower case, letters, digits and _.")
    if prop in RESERVED_PROPERTIES:
        raise FieldError("That HubSpot property is one of Dialo's own scores; pick another.")
    if prop.startswith("hs_") or prop in CORE_PROPERTIES[hubspot_object]:
        raise FieldError("That is one of HubSpot's core properties; map the field to a custom property.")
    return prop


def clean_field(form: dict, products=PRODUCTS, meeting_types=MEETING_TYPES) -> FieldDef:
    """A field from the admin form, or FieldError with what to fix. `products` and `meeting_types` are the targets
    allowed (the Company context's, when it is set up)."""
    name = str(form.get("name") or "").strip()[:MAX_NAME]
    key = slug(name)
    if not key:
        raise FieldError("Give the field a name.")
    prompt = str(form.get("prompt") or "").strip()
    if not prompt or len(prompt) > MAX_PROMPT:
        raise FieldError(f"Write the AI prompt (up to {MAX_PROMPT} characters).")
    output_type = _choice(str(form.get("output_type") or ""), OUTPUT_TYPES, "output type")
    options = _options(str(form.get("options") or "")) if output_type in WITH_OPTIONS else ()
    if output_type in WITH_OPTIONS and not options:
        raise FieldError("A dropdown or multi-select needs its options, separated by commas.")
    hubspot_object = _choice(str(form.get("hubspot_object") or ""), HUBSPOT_OBJECTS, "HubSpot object")
    prop = _property(str(form.get("hubspot_property") or "").strip(), hubspot_object)
    write_rule = _choice(str(form.get("write_rule") or ""), WRITE_RULES, "write rule")
    if write_rule == "append" and output_type != "text":
        raise FieldError("Append with date works only for text fields.")
    return FieldDef(key=key, name=name, prompt=prompt, output_type=output_type, options=options,
                    hubspot_object=hubspot_object, hubspot_property=prop, write_rule=write_rule,
                    product=_choice(str(form.get("product") or "any"), products, "product"),
                    meeting_type=_choice(str(form.get("meeting_type") or "any"), meeting_types, "meeting type"))


SCHEMA = """
CREATE TABLE IF NOT EXISTS custom_fields (
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, name TEXT NOT NULL, prompt TEXT NOT NULL,
    output_type TEXT NOT NULL, options TEXT NOT NULL, hubspot_object TEXT NOT NULL, hubspot_property TEXT NOT NULL,
    write_rule TEXT NOT NULL, product TEXT NOT NULL, meeting_type TEXT NOT NULL, active INTEGER NOT NULL,
    updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS custom_fields_meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
COLUMNS = ("id, key, name, prompt, output_type, options, hubspot_object, hubspot_property, write_rule, product, "
           "meeting_type, active")


def _row(row: tuple) -> FieldDef:
    (fid, key, name, prompt, output_type, options, obj, prop, rule, product, meeting_type, active) = row
    return FieldDef(key, name, prompt, output_type, tuple(json.loads(options)), obj, prop, rule, product,
                    meeting_type, bool(active), fid)


class FieldStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = connect(path)
        with self._lock, self._db:
            self._db.executescript(SCHEMA)
            seeded = self._db.execute("SELECT 1 FROM custom_fields_meta WHERE name = 'seeded'").fetchone()
            if not seeded:
                for field in DEFAULT_FIELDS:
                    self._insert(field)
                self._db.execute("INSERT INTO custom_fields_meta VALUES ('seeded', ?)", (_now(),))

    def _insert(self, field: FieldDef) -> int:
        cursor = self._db.execute(
            f"INSERT INTO custom_fields ({COLUMNS.replace('id, ', '', 1)}, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (field.key, field.name, field.prompt, field.output_type, json.dumps(list(field.options)),
             field.hubspot_object, field.hubspot_property, field.write_rule, field.product, field.meeting_type,
             int(field.active), _now()))
        return int(cursor.lastrowid)

    def _rows(self, where: str = "", params: tuple = ()) -> list[FieldDef]:
        with self._lock:
            found = self._db.execute(f"SELECT {COLUMNS} FROM custom_fields {where} ORDER BY id", params).fetchall()
        return [_row(r) for r in found]

    def all(self) -> list[FieldDef]:
        return self._rows()

    def active(self) -> list[FieldDef]:
        return self._rows("WHERE active = 1")

    def get(self, field_id: int) -> FieldDef | None:
        found = self._rows("WHERE id = ?", (int(field_id),))
        return found[0] if found else None

    def _room_for_one_more(self) -> None:
        if len(self.active()) >= MAX_ACTIVE:
            raise FieldError(f"At most {MAX_ACTIVE} fields can be on at once; turn one off first.")

    def add(self, field: FieldDef) -> FieldDef:
        if field.active:
            self._room_for_one_more()
        try:
            with self._lock, self._db:
                new_id = self._insert(field)
        except sqlite3.IntegrityError as error:
            raise FieldError(f"A field called {field.name!r} already exists.") from error
        return replace(field, id=new_id)

    def update(self, field_id: int, field: FieldDef) -> FieldDef:
        try:
            with self._lock, self._db:
                self._db.execute(
                    "UPDATE custom_fields SET key = ?, name = ?, prompt = ?, output_type = ?, options = ?, "
                    "hubspot_object = ?, hubspot_property = ?, write_rule = ?, product = ?, meeting_type = ?, "
                    "updated_at = ? WHERE id = ?",
                    (field.key, field.name, field.prompt, field.output_type, json.dumps(list(field.options)),
                     field.hubspot_object, field.hubspot_property, field.write_rule, field.product,
                     field.meeting_type, _now(), int(field_id)))
        except sqlite3.IntegrityError as error:
            raise FieldError(f"A field called {field.name!r} already exists.") from error
        return replace(field, id=int(field_id))

    def set_active(self, field_id: int, active: bool) -> None:
        found = self.get(field_id)
        if active and found is not None and not found.active:
            self._room_for_one_more()
        with self._lock, self._db:
            self._db.execute("UPDATE custom_fields SET active = ?, updated_at = ? WHERE id = ?",
                             (int(active), _now(), int(field_id)))

    def delete(self, field_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM custom_fields WHERE id = ?", (int(field_id),))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
