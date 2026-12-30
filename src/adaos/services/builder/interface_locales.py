"""Interface languages understood by the AdaOS renderer."""

from __future__ import annotations

import re


INTERFACE_LOCALES = ("en", "ru", "fr", "ch", "ar")


def locale_code(value):
    code = str(value or "").strip().lower().replace("_", "-").split("-", 1)[0]
    code = "ch" if code == "zh" else code
    return code if code in INTERFACE_LOCALES else None


def locale_set(values):
    if not isinstance(values, (list, tuple)) or len(values) > len(INTERFACE_LOCALES):
        raise ValueError("An interface language set must contain supported renderer languages")
    codes = tuple(locale_code(value) for value in values)
    if None in codes or len(set(codes)) != len(codes):
        raise ValueError("Select distinct supported interface languages")
    return codes


def default_interface_locales(user_locale):
    return tuple(dict.fromkeys(("en", locale_code(user_locale) or "en")))


def current_interface_locales(fallback):
    from adaos.services.personalization_runtime import current_user_profile_service
    from adaos.services.policy.caller import current_caller

    actor = current_caller()
    if actor is not None and actor.kind == "user":
        try:
            profile = current_user_profile_service().get_profile(actor.id, actor=actor)
            language = locale_code(profile.language) or locale_code(profile.locale)
            if language:
                return default_interface_locales(language)
        except (RuntimeError, ValueError, PermissionError):
            pass
    return default_interface_locales(fallback)


_LANGUAGES = {
    "english": "en", "английский": "en", "russian": "ru", "русский": "ru", "french": "fr", "французский": "fr",
    "chinese": "ch", "китайский": "ch", "arabic": "ar", "арабский": "ar",
}
_SET_LANGUAGES = re.compile(r"(?:set interface languages(?: to)?|языки интерфейса)\s*[:=]?\s*(.+?)[.!]?", re.I)
_ADD_LANGUAGE = re.compile(r"(?:add (?:the )?interface language|добавь язык интерфейса|добавь язык)\s+([^\s.!]+)[.!]?", re.I)


def locale_request(statement):
    token = statement.strip().casefold()
    match = _ADD_LANGUAGE.fullmatch(token)
    if match:
        value = _LANGUAGES.get(match[1], match[1])
        if code := locale_code(value):
            return "add", code
    match = _SET_LANGUAGES.fullmatch(token)
    if match:
        values = [value.strip() for value in match[1].split(",")]
        if values and all(value in INTERFACE_LOCALES or value in _LANGUAGES for value in values):
            return "configure", tuple(dict.fromkeys(_LANGUAGES.get(value, value) for value in values))
    return None
