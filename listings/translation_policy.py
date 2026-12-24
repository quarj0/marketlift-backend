"""Public display translation policy for Marketlift.

Not an API accepting arbitrary text. Production callers must construct snapshots
from Listing.objects.public() and recheck before committing a worker result.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Literal

Locale = Literal["en", "pt-BR"]
Field = Literal["title", "description"]

_ALLOWED_LOCALES = frozenset(("en", "pt-BR"))
_FIELD_LIMITS = {"title": 180, "description": 5000}
_OUTPUT_LIMITS = {"title": 540, "description": 15000}
_MAX_IDS = 20

# Conservative screening, not a comprehensive PII detector. External processing
# must separately be approved and privacy terms established. Skip such fields;
# never remove or rewrite content in the original listing.
_CONTACT_OR_SECRET = re.compile(
    r"(?:"
    r"\b(?:https?://|www\.|mailto:|tel:)[^\s]+"
    r"|[\w.+-]+@[\w.-]+\.[a-z]{2,}"
    r"|(?<!\w)(?:\+?\d{1,3}[ .-]?)?(?:\(?\d{2,3}\)?[ .-]?)?\d{4,5}[ .-]?\d{4}(?!\w)"
    r"|\b\d{3}\.\d{3}\.\d{3}-\d{2}\b"
    r"|\b\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}\b"
    r"|\b(?:password|senha|token|secret|chave\s+pix|access[_ -]?key|api[_ -]?key)"
    r"\s*[:=]\s*\S+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r")",
    flags=re.IGNORECASE,
)


def normalize_locale(value: object) -> Locale:
    if not isinstance(value, str) or value not in _ALLOWED_LOCALES:
        raise ValueError("Unsupported translation locale")
    return value  # type: ignore[return-value]


def validate_listing_ids(values: object) -> tuple[uuid.UUID, ...]:
    if not isinstance(values, list) or not 1 <= len(values) <= _MAX_IDS:
        raise ValueError("Expect one to twenty listing IDs")
    validated: dict[uuid.UUID, None] = {}
    for item in values:
        if not isinstance(item, str):
            raise ValueError("Invalid listing ID")
        try:
            parsed = uuid.UUID(item)
        except (ValueError, AttributeError) as exc:
            raise ValueError("Invalid listing ID") from exc
        if item != str(parsed):
            raise ValueError("Invalid listing ID")
        validated[parsed] = None
    return tuple(validated)


def source_digest(title: str, description: str) -> str:
    # No normalization: any seller edit invalidates cached derived content.
    payload = json.dumps(
        [title, description], ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ListingSnapshot:
    listing_id: uuid.UUID
    title: str
    description: str
    is_public: bool

    @property
    def source_digest(self) -> str:
        return source_digest(self.title, self.description)


@dataclass(frozen=True)
class TranslationKey:
    listing_id: uuid.UUID
    source_digest: str
    target_locale: Locale
    engine_revision: str


@dataclass(frozen=True)
class ProviderField:
    """Adapter status, deliberately not provider raw response or logs."""

    text: str
    detected_source: str


def current_key(
    snapshot: ListingSnapshot, target_locale: Locale, engine_revision: str
) -> TranslationKey:
    locale = normalize_locale(target_locale)
    if not snapshot.is_public:
        raise ValueError("Listing is not public")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", engine_revision):
        raise ValueError("Invalid translation engine revision")
    return TranslationKey(
        snapshot.listing_id, snapshot.source_digest, locale, engine_revision
    )


def _screen(text: str) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    normalized = "".join(
        char for char in normalized if unicodedata.category(char) != "Cf"
    )
    return _CONTACT_OR_SECRET.search(normalized) is None


def _valid_text(text: object, max_length: int) -> bool:
    return (
        isinstance(text, str)
        and 0 < len(text) <= max_length
        and bool(text.strip())
        and all(
            char in "\n\r\t" or unicodedata.category(char) not in {"Cc", "Cs"}
            for char in text
        )
    )


def _language_family(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    # Provider may report Portuguese generically. Only the two supported
    # source families are admitted; ambiguous/other sources remain original.
    family = value.strip().lower().replace("_", "-").split("-")[0]
    return family if family in {"en", "pt"} else None


def eligible_field(field: Field, text: str) -> bool:
    return (
        field in _FIELD_LIMITS
        and _valid_text(text, _FIELD_LIMITS[field])
        and _screen(text)
    )


def valid_display_text(field: Field, original: str, translated: object) -> bool:
    return (
        eligible_field(field, original)
        and _valid_text(translated, _OUTPUT_LIMITS[field])
        and _screen(translated)
        and translated != original
        and len(translated.encode("utf-16-le")) // 2
        <= (1000 if field == "title" else 24000)
    )


def interpret_provider_field(
    field: Field, original: str, target: Locale, response: object
) -> tuple[Literal["translated", "original", "retry"], str | None]:
    """A provider response is suitable only for display, never source edits."""
    if not isinstance(response, ProviderField):
        return "retry", None
    family = _language_family(response.detected_source)
    if family is None or family == _language_family(target):
        return "original", None
    if (
        not valid_display_text(field, original, response.text)
        and response.text != original
    ):
        return "retry", None
    if response.text == original:
        return "original", None
    return "translated", response.text


# Workers AI requires an explicit source language. The browser locale is not
# evidence of the seller's language. Conservative lexical evidence avoids
# guessing on names, brands, numeric-only titles and mixed-language copy.
_PT = frozenset(
    "produto produtos usado usada usados usadas novo nova novos novas estado bom boa ótimo ótima perfeito perfeita venda vendo para com sem por mais muito pouco entrega retirada disponível disponivel tamanho cor preço preco mesa cadeira sofá sofa celular telemóvel telemovel bicicleta carro moto apartamento casa quarto aluguel aluguer vendido acompanha completo completa caixa original marcas funcionando funcionando perfeitamente funcionando garantia nota fiscal anos meses dias em uma um das dos não nao você voce seu sua são sao condições condicoes excelente conservação conservacao usado pouco somente aceito".split()
)
_EN = frozenset(
    "the this that these those product products used new condition good great excellent perfect selling sale sell for with without more very little delivery collection available size colour color price table chair couch sofa phone bicycle car motorcycle apartment house room rent sold includes complete box original marks working perfectly warranty receipt years months days in a an of not you your are only accept lightly hardly".split()
)


def detect_source_language(text: str) -> str | None:
    words = set(
        re.findall(r"[^\W\d_]+", unicodedata.normalize("NFKC", text).casefold())
    )
    pt = words & (_PT - _EN)
    en = words & (_EN - _PT)
    if len(pt) >= 2 and not en:
        return "pt"
    if len(en) >= 2 and not pt:
        return "en"
    if len(pt) >= 1 and not en and re.search(r"[ãõç]", text.casefold()):
        return "pt"
    return None


def source_for_target(field: Field, text: str, target: Locale) -> str | None:
    # Cap each provider payload at 1,800 UTF-8 bytes; overlong and uncertain
    # fields keep the original instead of being truncated or guessed.
    if not eligible_field(field, text) or len(text.encode("utf-8")) > 1800:
        return None
    source = detect_source_language(text)
    return source if source and source != _language_family(target) else None


def display_revision(title: str, description: str) -> str | None:
    if len(title) > 180 or len(description) > 5000:
        return None
    return source_digest(title, description)
