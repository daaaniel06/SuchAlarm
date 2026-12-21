"""Immowelt, fetched directly: the public SEO place page embeds offers in window["__UFRN_FETCHER__"]."""

import json
import logging
import re
from typing import Any
from urllib.parse import quote, urlsplit

from ...core.browser import Unreadable
from ..domain import (
    area,
    available_from,
    clip,
    detect_traits,
    line,
    money,
    number,
    rooms,
)
from .common import complete, json_pieces

log = logging.getLogger('suchalarm')

# The old address /suche/<place>/wohnungen/mieten redirects (301) to the place's SEO page, which answers
# HTTP 200 without DataDome and embeds up to 30 offers (relevance order, no pagination). Immowelt's
# /classified-search, /serp-bff/search, /classifiedList/ and /expose/ endpoints are gated by DataDome.

IMMOWELT = 'https://www.immowelt.de'
PAGE_SIZE = 30  # offers embedded on the SEO place page

_LZ_ALPHABET = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/='
_LZ_BASE = {char: index for index, char in enumerate(_LZ_ALPHABET)}


def immowelt_place_url(query):
    return f'{IMMOWELT}/suche/{quote(query.strip().casefold())}/wohnungen/mieten'


def immowelt_location(final_url, city):
    """The path of the place's page that the old address redirected to."""
    path = urlsplit(final_url).path
    if not re.fullmatch(r'/suche/mieten/wohnung/[\w-]+/[\w-]+/ad\w+', path, re.I):
        raise RuntimeError(f'Immowelt kennt den Ort „{city}“ nicht.')
    return path


def _decompress_lz_base64(encoded: str) -> str:
    """Decode LZ-String Base64 output as embedded by Immowelt's classified-serp-init-data."""
    if not encoded:
        return ''
    try:
        length = len(encoded)
        data_val = _LZ_BASE[encoded[0]]
        data_pos = 32
        data_idx = 1

        def read_bits(max_power: int) -> int:
            nonlocal data_val, data_pos, data_idx
            bits = 0
            power = 1
            while power != max_power:
                resb = data_val & data_pos
                data_pos >>= 1
                if data_pos == 0:
                    data_pos = 32
                    data_val = _LZ_BASE[encoded[data_idx]]
                    data_idx += 1
                bits |= (1 if resb > 0 else 0) * power
                power <<= 1
            return bits

        dictionary: list[str] = ['', '', '']
        enlarge_in = 4
        dict_size = 4
        num_bits = 3

        marker = read_bits(4)
        if marker == 0:
            char = chr(read_bits(256))
        elif marker == 1:
            char = chr(read_bits(65536))
        elif marker == 2:
            return ''
        else:
            raise Unreadable('Immowelt-Daten nicht lesbar (Antwort geändert).')

        dictionary.append(char)
        previous = char
        result = [char]

        while data_idx <= length:
            code = read_bits(1 << num_bits)
            if code == 0:
                dictionary.append(chr(read_bits(256)))
                code = dict_size
                dict_size += 1
                enlarge_in -= 1
            elif code == 1:
                dictionary.append(chr(read_bits(65536)))
                code = dict_size
                dict_size += 1
                enlarge_in -= 1
            elif code == 2:
                return ''.join(result)

            if enlarge_in == 0:
                enlarge_in = 1 << num_bits
                num_bits += 1

            if code < len(dictionary):
                entry = dictionary[code]
            elif code == dict_size:
                entry = previous + previous[0]
            else:
                raise Unreadable('Immowelt-Daten nicht lesbar (Antwort geändert).')

            result.append(entry)
            dictionary.append(previous + entry[0])
            dict_size += 1
            enlarge_in -= 1
            previous = entry

            if enlarge_in == 0:
                enlarge_in = 1 << num_bits
                num_bits += 1
        return ''
    except (KeyError, IndexError, ValueError) as exc:
        raise Unreadable('Immowelt-Daten nicht lesbar (Antwort geändert).') from exc


def immowelt_parse(html: str) -> tuple[list[dict[str, Any]], int | None]:
    """(cards, total) extracted from Immowelt's SEO place page HTML."""
    marker = re.search(r'window\["__UFRN_FETCHER__"\]\s*=\s*JSON\.parse\(', html)
    if not marker:
        raise Unreadable('Immowelt-Seite nicht lesbar (Layout geändert).')
    try:
        encoded_json, _ = json.JSONDecoder().raw_decode(html, marker.end())
        if not isinstance(encoded_json, str):
            raise Unreadable('Immowelt-Seite nicht lesbar (Layout geändert).')
        fetcher = json.loads(encoded_json)
    except (ValueError, TypeError) as exc:
        raise Unreadable('Immowelt-Seite nicht lesbar (Layout geändert).') from exc
    if not isinstance(fetcher, dict):
        raise Unreadable('Immowelt-Seite nicht lesbar (Layout geändert).')
    data = fetcher.get('data')
    raw = data.get('classified-serp-init-data') if isinstance(data, dict) else None
    if isinstance(raw, dict):
        payload = raw
    elif isinstance(raw, str):
        text = raw if raw.lstrip().startswith('{') else _decompress_lz_base64(raw)
        try:
            payload = json.loads(text)
        except ValueError as exc:
            raise Unreadable('Immowelt-Daten nicht lesbar (Antwort geändert).') from exc
    else:
        raise Unreadable('Immowelt-Daten nicht lesbar (Antwort geändert).')
    if not isinstance(payload, dict):
        raise Unreadable('Immowelt-Daten nicht lesbar (Antwort geändert).')
    props = payload.get('pageProps')
    if not isinstance(props, dict):
        raise Unreadable('Immowelt-Daten nicht lesbar (Antwort geändert).')
    ids = props.get('classifieds')
    offers_by_id = props.get('classifiedsData')
    if not isinstance(ids, list) or not isinstance(offers_by_id, dict):
        raise Unreadable('Immowelt-Angebote nicht lesbar (Antwort geändert).')
    total_raw = props.get('totalCount')
    total = total_raw if isinstance(total_raw, int) and not isinstance(total_raw, bool) else None
    # Strictly follow classifieds order: for empty places classifieds is [] while classifiedsData
    # still holds enlargedClassifieds from neighbouring towns.
    offers = [offers_by_id[cid] for cid in ids if isinstance(cid, str) and cid in offers_by_id]
    return immowelt_cards(offers), total


def immowelt_cards(offers):
    """Cards from Immowelt's offer contents. Only the labelled prices are read: rawData.price is the cold
    rent of one offer and the warm rent of the next."""
    if not isinstance(offers, list):
        raise Unreadable('Immowelt-Angebote nicht lesbar (Antwort geändert).')
    # The hard facts fill fields the labelled reading missed; the description would add a garden's m².
    cards = [
        (_card(offer), json_pieces([offer.get('hardFacts'), (offer.get('location') or {}).get('address')]))
        for offer in offers
        if _EXPOSE.fullmatch(offer.get('url') or '')
    ]
    return complete('Immowelt', cards)


_EXPOSE = re.compile(re.escape(IMMOWELT) + r'/expose/[\w-]+')


def _card(offer):
    description = offer.get('mainDescription') or {}
    facts = offer.get('hardFacts') or {}
    raw = offer.get('rawData') or {}
    address = (offer.get('location') or {}).get('address') or {}
    prices = {price.get('label'): number(price.get('value')) for price in facts.get('prices') or []}
    free = next((fact.get('value') for fact in facts.get('facts') or [] if fact.get('type') == 'availability'), None)
    text = f'{description.get("headline") or ""}\n{description.get("description") or ""}'
    traits = detect_traits(text)
    if raw.get('propertySubType') == 'FLATSHARING_ROOM' and 'WG-Zimmer' not in traits:
        traits.append('WG-Zimmer')
    city, district = address.get('city') or '', address.get('district') or ''
    place = [address.get('street'), f'{address.get("zipCode") or ""} {city}'.strip()]
    place += [district] if district != city else []
    picture = next(
        (
            image['url']
            for image in (offer.get('gallery') or {}).get('images') or []
            if image.get('url') and (image.get('classification') or {}).get('name') != 'LOGO'
        ),
        None,
    )
    return {
        'url': offer['url'],
        'title': line(description.get('headline') or facts.get('title') or 'Wohnung zur Miete'),
        'place': line(', '.join(part for part in place if part)),
        'rent': money(prices.get('Warmmiete')),
        'coldRent': money(prices.get('Kaltmiete')),
        'area': area((raw.get('surface') or {}).get('main')),
        'rooms': rooms(raw.get('nbroom')),
        'traits': traits,
        'availableFrom': available_from(free),
        'text': clip(text),
        'imageSource': picture + '?w=480&h=360' if picture else None,
    }
