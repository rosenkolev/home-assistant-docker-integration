"""Texts a store or an app gives per language ({en_US: ..., de: ...})."""

from __future__ import annotations

# Home Assistant's Chinese is by script, stores give the country
_LANGUAGE_ALIASES = {"zh-hans": "zh-cn", "zh-hant": "zh-tw"}


def locale(key) -> str:
    """One spelling of a language: en_US, en-us and EN_us are all en-us."""
    return str(key).strip().lower().replace("_", "-")


def text(value) -> str:
    """Text, from a number too; anything else (a list, an object) is no text."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return ""

    return str(value)


def translations(value) -> dict[str, str]:
    """{language: text} of a text given per language; a plain text has none."""
    if not isinstance(value, dict):
        return {}

    return {locale(k): t for k, v in value.items() if (t := text(v))}


def english(value) -> str:
    """The English text of a text given per language, else its first."""
    if not isinstance(value, dict):
        return text(value)

    texts = translations(value)
    for key in ("en-us", "en", "en-gb"):
        if texts.get(key):
            return texts[key]

    return next(iter(texts.values()), "")


def other_languages(value, english_text: str) -> dict[str, str]:
    """The translations of a text that differ from its English text."""
    return {k: t for k, t in translations(value).items() if t != english_text}


def pick_translation(texts: dict[str, str], language: str | None) -> str | None:
    """The text for a Home Assistant language (de, pt-BR, zh-Hans): the same
    language and country, else the same language (de matches de-de). None for
    English, unless the exact country is given: the English text is the default."""
    if not texts or not language:
        return None

    wanted = locale(language)
    wanted = _LANGUAGE_ALIASES.get(wanted, wanted)
    if wanted in texts:
        return texts[wanted]

    base = wanted.split("-")[0]
    if base == "en":
        return None

    # de-de before de-at for de: the language's own country first
    for key in (base, f"{base}-{base}"):
        if key in texts:
            return texts[key]

    return next((t for k, t in texts.items() if k.split("-")[0] == base), None)
