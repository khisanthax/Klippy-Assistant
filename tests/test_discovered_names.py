"""Synthetic Moonraker names and firmware limits through the desktop conversation path."""
import asyncio

import httpx
import pytest
from test_queries import QuerySimulator

from klippy.conversation import Conversation
from klippy.domain import Intent, Printer
from klippy.moonraker import Moonraker
from klippy.printer_names import discovered_names, rename
from klippy.queries import QueryService, QueryUnavailable, read
from klippy.safety import Rejected


@pytest.fixture
def discovery(rig):
    store, simulator, engine, clock = rig
    printer = rename(store, store.printers()[0], "A1", ["Workshop"])
    info = QuerySimulator()
    info.components.append("database")
    info.overrides["/printer/info"] = {"hostname": "atlas-one"}
    info.overrides["/server/database/item"] = {
        "namespace": "mainsail", "key": "general.printername", "value": "Atlas One",
    }

    def client(device):
        return Moonraker(device, transport=httpx.MockTransport(info.handle))

    service = QueryService(store, client, clock=lambda: clock[0])
    conversation = Conversation(engine, queries=service, clock=lambda: clock[0])
    return printer, info, service, conversation, simulator


async def test_automatic_names_route_bed_request_to_firmware_review(discovery):
    printer, info, service, conversation, simulator = discovery
    store, engine = service.store, conversation.engine
    store.set("confirmations", {"heat": False})
    store.set("selected", None)
    await service.refresh(printer, force=True)
    assert store.get("selected") is None
    assert store.discovered_names(printer) == ("Atlas One",)
    assert store.printers()[0].aliases == ("Workshop",)
    assert ("GET", "/server/database/item", {"namespace": "mainsail", "key": "general.printername"}) in info.calls
    assert all(method == "GET" for method, _, _ in info.calls)
    assert "A1" in await conversation.hear("Switch to Atlas One")
    assert "59.5" in await conversation.hear("What is the bed temperature on Atlas 1?")
    review = await conversation.hear("Can you set the Atlas 1 bed to 60 degrees?")
    assert "A1" in review and "60 degrees Celsius" in review
    assert Intent.model_validate_json(engine.pending.intent_json).params == {"heater": 1, "temperature": 60}
    assert store.get("heater_limits") is None and not simulator.writes
    token = engine.pending.token
    simulator.settings["heater_bed"]["max_temp"] = 50
    with pytest.raises(Rejected):
        await engine.confirm(token)
    assert not simulator.writes


@pytest.mark.parametrize("case", ["unknown", "over_max", "owner_cap", "printing"])
async def test_reported_name_never_bypasses_heating_safety(discovery, case):
    printer, _, service, conversation, simulator = discovery
    await service.refresh(printer)
    if case == "unknown":
        simulator.settings["heater_bed"].pop("max_temp")
    elif case == "over_max":
        simulator.settings["heater_bed"]["max_temp"] = 59
    elif case == "owner_cap":
        service.store.set("heater_limits", {printer.id: {"1": 59}})
    else:
        simulator.state = "printing"
    with pytest.raises(Rejected, match="limits|state"):
        await conversation.hear("Set the Atlas One bed to 60")
    assert not simulator.writes and conversation.engine.pending is None


async def test_ambiguous_detected_name_cannot_select_or_confirm(discovery):
    printer, _, service, conversation, simulator = discovery
    await service.refresh(printer)
    await conversation.hear("Heat Atlas One's bed to 60")
    token = conversation.engine.pending.token
    other = Printer(id="two", name="A2", url="http://127.0.0.1:7126", approved=True)
    service.store.save_printer(other)
    await service.refresh(other)
    with pytest.raises(Rejected, match="names changed"):
        await conversation.engine.confirm(token)
    with pytest.raises(Rejected, match="single printer"):
        await conversation.hear("Set the Atlas 1 bed to 60")
    assert service.store.get("selected") == printer.id and not simulator.writes


async def test_rename_and_lost_identity_clear_only_discovered_names(discovery):
    printer, info, service, conversation, simulator = discovery
    await service.refresh(printer)
    await conversation.hear("Heat Atlas 1 bed to 60")
    token = conversation.engine.pending.token
    info.overrides["/server/database/item"]["value"] = "Orion"
    info.overrides["/printer/info"] = {"hostname": "orion-two"}
    await service.refresh(printer, force=True)
    assert service.store.discovered_names(printer) == ("Orion", "orion two")
    with pytest.raises(Rejected, match="names changed"):
        await conversation.engine.confirm(token)
    service.notification(printer.id, {"method": "notify_klippy_disconnected"})
    assert not service.store.discovered_names(printer)
    assert "selected" in await conversation.hear("Use Workshop")
    assert not simulator.writes


async def test_optional_names_do_not_break_other_discovery(discovery):
    printer, info, service, _, _ = discovery
    info.components.remove("database")
    await service.refresh(printer)
    assert all(path != "/server/database/item" for _, path, _ in info.calls)
    assert service.store.discovered_names(printer) == ("atlas one",)
    info.components.append("database")
    info.overrides["/server/database/item"]["namespace"] = "wrong"
    info.overrides["/printer/info"] = {"hostname": "localhost"}
    await service.refresh(printer, force=True)
    assert not service.store.discovered_names(printer)
    assert "heater_bed" in service.capabilities[printer.id].objects


async def test_stale_name_result_after_endpoint_change_is_discarded(discovery):
    printer, info, service, _, _ = discovery
    pending, resume = asyncio.Event(), asyncio.Event()

    async def delayed(request):
        if request.url.path == "/server/database/item":
            pending.set()
            await resume.wait()
        return info.handle(request)

    service.clients = lambda p: Moonraker(p, transport=httpx.MockTransport(delayed))
    task = asyncio.create_task(service.refresh(printer))
    await asyncio.wait_for(pending.wait(), 3)
    updated = printer.model_copy(update={"url": "http://127.0.0.1:8000"})
    service.store.save_printer(updated)
    resume.set()
    await task
    assert not service.store.discovered_names(updated)


async def test_reported_selection_still_requires_review_for_followups(discovery):
    from klippy.storage import Store
    printer, info, service, conversation, simulator = discovery
    store = service.store
    store.set("confirmations", {"heat": False})
    await service.refresh(printer)
    await conversation.hear("Switch to Atlas One")
    assert "Confirm" in await conversation.hear("Heat the bed to 60")
    assert not simulator.writes
    await conversation.hear("Never mind")
    reopened = Store(store.path)
    try:
        assert reopened.get("selected") is None and not reopened.discovered_names(printer)
    finally:
        reopened.close()
    info.overrides["/server/database/item"]["value"] = "Orion"
    info.overrides["/printer/info"]["hostname"] = "orion"
    await service.refresh(printer, force=True)
    with pytest.raises(Rejected, match="names changed"):
        await conversation.hear("Heat the bed to 60")
    assert not simulator.writes
    await conversation.hear("Switch to Workshop")
    assert store.selection_revision(printer.id) is None


async def test_approval_required_and_generic_host_does_not_shadow_a_local_name(discovery):
    printer, info, service, _, _ = discovery
    pending = printer.model_copy(update={"approved": False})
    service.store.save_printer(pending)
    await service.refresh(pending)
    assert not service.store.discovered_names(pending)
    assert all(path != "/server/database/item" for _, path, _ in info.calls)
    service.store.save_printer(printer)
    info.overrides["/printer/info"] = {"hostname": "raspberrypi"}
    info.overrides["/server/database/item"]["value"] = "M1"
    await service.refresh(printer)
    assert service.store.discovered_names(printer) == ("M1",)


async def test_conflict_with_existing_local_name_fails_closed(discovery):
    printer, _, service, conversation, simulator = discovery
    service.store.save_printer(Printer(id="second", name="Atlas 1", url="http://127.0.0.1:7126", approved=True))
    await service.refresh(printer)
    with pytest.raises(Rejected, match="single printer"):
        await conversation.hear("Set the Atlas One bed to 60")
    assert not simulator.writes and conversation.engine.pending is None


@pytest.mark.parametrize("params", [
    {}, {"namespace": "mainsail"}, {"namespace": "mainsail", "key": "general"},
    {"namespace": "other", "key": "general.printername"},
    {"namespace": "mainsail", "key": "general.printername", "extra": "other"},
])
async def test_name_read_cannot_browse_database(params):
    with pytest.raises(QueryUnavailable):
        await read(None, "/server/database/item", params)


@pytest.mark.parametrize("label", [
    None, {}, "localhost", "Printer", "one", "60", "confirm", "do not", "heat bed",
    "M140", "http://host", "127.0.0.1", "one\nconfirm", "z" * 80,
])
def test_malformed_or_unsafe_device_names_are_ignored(label):
    assert discovered_names(label, None) == ()
