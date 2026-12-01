import json

from app.errors import bad_request

LOCALIZE = "##LOCALIZE:"


def pack_localized_text(text: str, field: str, limit: int) -> str:
    """Validate Studio localization expressions and put English first for Sonolus fallback."""
    if len(text) > max(20_000, limit):
        raise bad_request("error.text.too_long", field=field, limit=max(20_000, limit))

    def pack(expression: str, translations: object) -> str:
        if (
            not isinstance(translations, dict)
            or not all(locale and isinstance(value, str) for locale, value in translations.items())
            or not translations.get("en", "").strip()
        ):
            raise bad_request("error.resource.invalid_localization", field=field)
        if any(len(value) > limit for value in translations.values()):
            raise bad_request("error.text.too_long", field=field, limit=limit)
        ordered = {"en": translations["en"], **translations}
        packed = expression + json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))
        try:
            packed.encode("utf-8")
        except UnicodeEncodeError:
            raise bad_request("error.resource.invalid_localization", field=field) from None
        return packed

    def parse(line: str) -> tuple[str, str] | None:
        rest = line
        while rest.startswith("#"):
            key, colon, value = rest.partition(":")
            if not colon or key == "##":
                return None
            if key == "##LOCALIZE":
                return line[: len(line) - len(rest)] + LOCALIZE, value
            rest = value
        return None

    lines = []
    plain_length = 0
    for line in text.split("\n"):
        localized = parse(line)
        if localized is None:
            lines.append(line)
            plain_length += len(line)
            continue
        prefix, payload = localized
        try:
            translations = json.loads(payload)
        except (ValueError, RecursionError):
            # Studio also accepts an entire expression with formatted JSON.
            if not lines:
                whole = parse(text)
                if whole:
                    try:
                        return pack(whole[0], json.loads(whole[1]))
                    except (ValueError, RecursionError):
                        pass
            raise bad_request("error.resource.invalid_localization", field=field) from None
        lines.append(pack(prefix, translations))
        plain_length += max(map(len, translations.values()))
    if plain_length + len(lines) - 1 > limit:
        raise bad_request("error.text.too_long", field=field, limit=limit)
    return "\n".join(lines)
