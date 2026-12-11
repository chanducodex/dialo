"""Custom AI fields: admins define what Claude extracts and which HubSpot property it fills."""
from __future__ import annotations

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse

from dialo_intel.accounts import Accounts
from dialo_intel.company_context import field_targets
from dialo_intel.config import Settings
from dialo_intel.fields_store import (HUBSPOT_OBJECTS, MEETING_TYPES, OUTPUT_TYPES, PRODUCTS, WRITE_RULES,
                                      FieldError, FieldStore, clean_field)
from dialo_intel.service import DialoService
from dialo_intel.web_common import Pages, go, require
from dialo_intel.web_meetings import MeetingAccess

HERE = "/settings/fields"
FORM_KEYS = ("name", "prompt", "output_type", "options", "hubspot_object", "hubspot_property", "write_rule",
             "product", "meeting_type")


def fields_router(service: DialoService, accounts: Accounts, settings: Settings, page: Pages,
                  access: MeetingAccess) -> APIRouter:
    router = APIRouter(prefix=HERE)
    if service.fields is None:          # built without one (tests): the page and the analysis share this store
        service.fields = FieldStore(settings.data_dir / "dialo.db")
    store: FieldStore = service.fields
    choices = {"output_types": OUTPUT_TYPES, "objects": HUBSPOT_OBJECTS, "rules": WRITE_RULES,
               "products": PRODUCTS, "meeting_types": MEETING_TYPES}

    def _targets(field=None) -> dict:
        """The products and meeting types a field may target: the Company context's once it is set up."""
        if service.company_context is None:
            return {"products": PRODUCTS, "meeting_types": MEETING_TYPES}
        keep = (field.product, field.meeting_type) if field is not None else ()
        return field_targets(service.company_context.current(), *keep)

    def _form(name, prompt, output_type, options, hubspot_object, hubspot_property, write_rule, product,
              meeting_type) -> dict:
        values = (name, prompt, output_type, options, hubspot_object, hubspot_property, write_rule, product,
                  meeting_type)
        return {k: str(v or "")[:2000] for k, v in zip(FORM_KEYS, values)}

    def _admin(request: Request):
        return require(request, "users.manage")

    @router.get("", response_class=HTMLResponse)
    def list_fields(request: Request):
        _admin(request)
        return page(request, "fields.html", fields=store.all(), editing=None, **{**choices, **_targets()})

    @router.get("/{field_id}", response_class=HTMLResponse)
    def edit_field(request: Request, field_id: int):
        _admin(request)
        found = store.get(field_id)
        if found is None:
            return go(HERE, error="That field doesn't exist.")
        return page(request, "fields.html", fields=store.all(), editing=found, **{**choices, **_targets(found)})

    @router.post("")
    def add_field(request: Request, name: str = Form(""), prompt: str = Form(""), output_type: str = Form(""),
                  options: str = Form(""), hubspot_object: str = Form(""), hubspot_property: str = Form(""),
                  write_rule: str = Form(""), product: str = Form("any"), meeting_type: str = Form("any")):
        actor = _admin(request)
        form = _form(name, prompt, output_type, options, hubspot_object, hubspot_property, write_rule, product,
                     meeting_type)
        try:
            added = store.add(clean_field(form, **_targets()))
        except FieldError as error:
            return go(HERE, error=str(error))
        accounts.users.log(actor.email, "custom field added", added.key, added.hubspot_property)
        return go(HERE, message=f"Field {added.name} added. New analyses fill it in.")

    @router.post("/{field_id}")
    def update_field(request: Request, field_id: int, name: str = Form(""), prompt: str = Form(""),
                     output_type: str = Form(""), options: str = Form(""), hubspot_object: str = Form(""),
                     hubspot_property: str = Form(""), write_rule: str = Form(""), product: str = Form("any"),
                     meeting_type: str = Form("any")):
        actor = _admin(request)
        if store.get(field_id) is None:
            return go(HERE, error="That field doesn't exist.")
        form = _form(name, prompt, output_type, options, hubspot_object, hubspot_property, write_rule, product,
                     meeting_type)
        try:
            updated = store.update(field_id, clean_field(form, **_targets(store.get(field_id))))
        except FieldError as error:
            return go(f"{HERE}/{field_id}", error=str(error))
        accounts.users.log(actor.email, "custom field changed", updated.key, updated.hubspot_property)
        return go(HERE, message=f"Field {updated.name} saved.")

    @router.post("/{field_id}/active")
    def toggle_field(request: Request, field_id: int, active: str = Form("")):
        actor = _admin(request)
        found = store.get(field_id)
        if found is None:
            return go(HERE, error="That field doesn't exist.")
        on = active == "on"
        try:
            store.set_active(field_id, on)
        except FieldError as error:
            return go(HERE, error=str(error))
        accounts.users.log(actor.email, f"custom field {'on' if on else 'off'}", found.key)
        return go(HERE, message=f"Field {found.name} is {'on' if on else 'off'}.")

    @router.post("/{field_id}/delete")
    def delete_field(request: Request, field_id: int):
        actor = _admin(request)
        found = store.get(field_id)
        if found is None:
            return go(HERE, error="That field doesn't exist.")
        store.delete(field_id)
        accounts.users.log(actor.email, "custom field deleted", found.key)
        return go(HERE, message=f"Field {found.name} deleted. Past analyses keep their values.")

    return router
