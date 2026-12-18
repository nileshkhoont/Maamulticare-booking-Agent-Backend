import re

E164_PATTERN = re.compile(r"^\+[1-9]\d{6,14}$")

# A voice agent's tool Request Body is a template like {"full_name": "{{full_name}}"}. When the LLM
# doesn't fill an optional parameter, the platform may NOT drop that key — Edesy posted the token
# through verbatim, so we received the literal string "{{full_name}}" as if it were a value.
# (Proven 2026-09-22: appointment 6ab231d28faf632c4b6b04b4 ended up with notes "Cancelled:
# {{reason}}", written by our own cancel endpoint from a call whose transcript shows the model
# passed no `reason` at all; the same mechanism overwrote person 6ab0c5c603797df05d8d31bf's real
# name "Harsh" with the literal "{{full_name}}".) Anything still shaped like an unsubstituted
# template token is therefore an absent value, never real caller data.
UNRESOLVED_TEMPLATE_TOKEN = re.compile(r"^\s*\{\{[^{}]*\}\}\s*$")


def is_valid_e164(phone_number: str) -> bool:
    return bool(E164_PATTERN.match(phone_number))


def is_unresolved_placeholder(value: str | None) -> bool:
    return value is not None and bool(UNRESOLVED_TEMPLATE_TOKEN.match(value))


def strip_unresolved_placeholder(value: str | None) -> str | None:
    """Collapse an unsubstituted `{{token}}` down to None so it's treated as "not provided"."""
    return None if is_unresolved_placeholder(value) else value


# Words an agent sends when it doesn't know the caller's name — the main agent's prompt itself
# tells it to call identify_person with full_name="none" at the start of every call. They are
# never a real name.
_NO_NAME_WORDS = {"none", "null", "nil", "n/a", "unknown", "undefined"}


def clean_person_name(value: str | None) -> str | None:
    """A person's name as given to us, or None when no real name was given: empty text, an
    unsubstituted `{{token}}`, or a placeholder word such as "none". A person with no known name
    is stored with full_name None (the admin then shows the phone number) — never with the phone
    number copied into full_name, which made the agent believe the name was already known and
    skip asking for it.
    """
    value = strip_unresolved_placeholder(value)
    if value is None:
        return None
    value = value.strip()
    if not value or value.lower() in _NO_NAME_WORDS:
        return None
    return value


# What Sarvam's after-call extraction may write when the caller never said a location.
_NO_LOCATION_WORDS = _NO_NAME_WORDS | {
    "-", "na", "empty", "blank", "not mentioned", "not stated", "not provided", "not given",
    "not known", "not specified", "not available",
}
LOCATION_MAX_LENGTH = 120


def clean_location(value: str | None) -> str | None:
    """A caller's location as one clean line (at most LOCATION_MAX_LENGTH characters), or None
    when there is no real location: empty text, an unsubstituted `{{token}}`, or a placeholder
    such as "none" / "not mentioned"."""
    value = strip_unresolved_placeholder(value)
    if value is None:
        return None
    value = re.sub(r"\s+", " ", value).replace('"', "").strip(" .,;:")
    if not value or value.lower() in _NO_LOCATION_WORDS:
        return None
    return value[:LOCATION_MAX_LENGTH].strip(" .,;:")


def normalize_phone_number(raw: str) -> str:
    """Assumes India (+91) for a bare 10-digit number — every domestic caller/admin-entered
    number this business handles — and otherwise leaves the value alone. Never guesses a country
    code for a number that already has a '+' or doesn't look like a plain 10-digit Indian mobile
    number, so a genuine foreign (NRI) number is never mangled into a fake +91 one.

    Fixes a real 2026-09-25 incident: the same person (Person 6ab0c5c6..., "+917600181441",
    "Harsh") called in and Edesy's call.phone_number arrived as "7600181441" (no country code) on
    that particular call. An exact-string-match lookup treated it as a brand-new number and
    created a second Person ("Mahesh") for the same real phone. Called from every place a phone
    number is used to look up or create a Person (person_repository.get_by_phone /
    get_or_create_by_phone, and PersonCreate/PersonUpdate) so "+917600181441" and "7600181441"
    are always the same stored value going forward.
    """
    cleaned = re.sub(r"[\s\-()]", "", raw)
    if not cleaned:
        return raw
    if cleaned.startswith("+"):
        return cleaned
    if re.match(r"^\d{10}$", cleaned):
        return f"+91{cleaned}"
    # Sarvam's "User Identifier" (the inbound caller's number, sent by the main agent's tools) is
    # the domestic trunk format: a leading 0 + the 10-digit number, e.g. "07600181441".
    if re.match(r"^0\d{10}$", cleaned):
        return f"+91{cleaned[1:]}"
    if re.match(r"^91\d{10}$", cleaned):
        return f"+{cleaned}"
    return cleaned


def is_phone_number(raw: str) -> bool:
    """True when raw, once normalized (normalize_phone_number), is a phone number: '+' and 8-15
    digits. Sarvam's "User Identifier" is the dashboard user's login email on a browser test call
    (there is no phone), and normalize_phone_number passes anything it doesn't recognise through
    unchanged — so a value that fails this must never be used to find or create a Person.
    """
    return bool(re.fullmatch(r"\+\d{8,15}", normalize_phone_number(raw)))
