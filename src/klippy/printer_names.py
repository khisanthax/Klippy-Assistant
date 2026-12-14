"""One local name registry shared by editing, testing and conversation selection."""
import re

from .domain import Printer
from .language import heat_intent, heating_request, incomplete_heat, normalize
from .safety import Rejected


def discovered_names(display_name, hostname):
    """Treat remote names as bounded labels. Never strip command words or units as a name."""
    reserved = {
        "a", "an", "the", "my", "on", "for", "to", "at", "and", "or", "then", "please",
        "yes", "no", "not", "never", "do", "confirm", "cancel", "stop", "emergency",
        "pause", "resume", "home", "move", "raise", "lower", "set", "heat", "warm", "bring",
        "run", "start", "print", "temperature", "bed", "extruder", "hotend", "nozzle", "heater",
        "degrees", "degree", "celsius", "fahrenheit", "minus", "negative", "point",
        "status", "what", "is", "switch", "select", "use", "klippy", "clippy",
        "are", "you", "when", "why", "where", "which", "how", "can", "could", "would",
        "dont", "cannot", "without", "avoid", "off", "shutdown", "restart", "reset", "abort",
    }
    generic = {"printer", "3d printer", "localhost", "raspberrypi", "mainsailos", "klipper", "moonraker", "mainsail"}
    names = {}
    for label in (display_name, hostname):
        if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{1,63}", label):
            continue
        label = re.sub(r"[ _-]+", " ", label).strip()
        key = normalize(label)
        if (key in generic or set(key.split()) & reserved or len(key.split()) > 6
                or not re.search(r"[a-z]{2}|[a-z]\d", key)
                or re.fullmatch(r"[gt]\d+|m\d{2,}", key)):
            continue
        names.setdefault(key, label)
    return tuple(names.values())


def with_discovered_names(printer, names):
    """Recognition-only copy. Keep manually saved aliases and device approval independent."""
    configured = {normalize(n) for n in (printer.name, *printer.aliases)}
    extra = tuple(n for n in names if normalize(n) not in configured)
    return printer.model_copy(update={"aliases": printer.aliases + extra}) if extra else printer


def with_spoken_number(printer):
    # Whisper sometimes spells a final spoken "one" as a Roman numeral.
    # Only extend a known multi-word name. Never replace a freestanding "I".
    labels = {normalize(n) for n in (printer.name, *printer.aliases)}
    extra = tuple(sorted(label[:-1] + "i" for label in labels
                         if re.fullmatch(r"[a-z]{3,}(?: [a-z]+)* 1", label)
                         and label[:-1] + "i" not in labels))
    return printer.model_copy(update={"aliases": printer.aliases + extra}) if extra else printer


def complete_heat(text, printer_id):
    try:
        return heat_intent(text, printer_id) is not None
    except Rejected:
        return False


def name_spans(printer, text):
    labels = {normalize(n) for n in (printer.name, *printer.aliases)}
    # Whisper may separate a short enrolled model name into letters and a number.
    # Search all printers for both forms so a conflicting label stays ambiguous.
    labels |= {re.sub(r"([a-z])(\d)", r"\1 \2", label) for label in labels
               if re.fullmatch(r"[a-z]{1,3}\d{1,3}", label)}
    spans = [(match.start(), match.end()) for label in labels if label
             for match in re.finditer(r"(?<!\w)" + re.escape(label) + r"(?!\w)", text)]
    from .limits import LimitsUnavailable
    from .motion import motion_request, parse_motion
    if motion_request(text):
        def complete(value):
            try:
                return parse_motion(value, printer.id) is not None
            except LimitsUnavailable:
                return False
        # Axis names/numbers/units in a complete movement are operands, not printers.
        if complete(text):
            return []
        return [(start, end) for start, end in spans if complete(
            re.sub(r'\s+(?:on|for)(?: the| my)?(?: printer)?\s*$', '',
                   ' '.join((text[:start] + ' ' + text[end:]).split())))]
    if not heating_request(text):
        return spans
    # An already complete request names a heater/value/unit, not another printer.
    # Otherwise a name is genuine only if removing that exact span leaves a full
    # heating request. This keeps 90 F intact in 'heat nozzle 90 F on F'.
    if complete_heat(text, printer.id) or incomplete_heat(text):
        return []
    genuine = []
    for start, end in spans:
        before, after = text[:start], text[end:]
        position = (re.search(r"\b(?:nozzle|hotend|hot end|extruder|bed|bad|temperature)\b", after)
                    or re.search(r"\b(?:on|for)(?: the| my)?(?: printer)?\s*$", before))
        remaining = " ".join((before + " " + after).split())
        if position and (complete_heat(remaining, printer.id) or incomplete_heat(remaining)):
            genuine.append((start, end))
    return genuine


def matching(printers, text):
    text = normalize(text)
    return [p for p in printers if name_spans(p, text)]


def remove_names(printer, text):
    text = normalize(text)
    characters = list(text)
    spans = name_spans(printer, text)
    for start, end in spans:
        characters[start:end] = " " * (end - start)
    result = " ".join("".join(characters).split())
    from .motion import motion_request
    if spans and motion_request(result):
        result = re.sub(r'\s+(?:on|for)(?: the| my)?(?: printer)?\s*$', '', result)
    return result


def validate_names(store, printer, name, aliases):
    value = Printer.model_validate({**printer.model_dump(), "name": name, "aliases": tuple(aliases)})
    labels = [value.name.casefold(), *(a.casefold() for a in value.aliases)]
    if any(not normalize(label) for label in labels):
        raise ValueError("Use recognizable words or numbers in each printer name or alias")
    if len(set(labels)) != len(labels):
        raise ValueError("A name or alias is repeated")
    for other in store.printers():
        if other.id != printer.id and {normalize(n) for n in (value.name, *value.aliases)} & {normalize(n) for n in (other.name, *other.aliases)}:
            raise ValueError(f"That name or alias is already used by {other.name}")
    return value


def rename(store, printer, name, aliases):
    value = validate_names(store, printer, name, aliases)
    store.save_printer(value)
    return value
