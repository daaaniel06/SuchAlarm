"""Flat searches offline: parsers, filter rules, place checks, storing results and detail pages."""

import asyncio
import json
import os
import re
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import ClassVar
from unittest.mock import AsyncMock, patch

from suchalarm import digest, migrations, status, store, worker
from suchalarm.core import cadence, http
from suchalarm.core.browser import Unreadable
from suchalarm.models import TEMPLATE_CHARS
from suchalarm.wohnung import catalog, details, domain, outbox, pages, portals, sources, tables
from suchalarm.wohnung import worker as flats
from suchalarm.wohnung.domain import Listing, Profile, match, profile
from tests.helpers import TempDataTest

PROFILE: Profile = {
    'city': 'Berlin',
    'place': None,
    'radius': 0,
    'max_rent': 1300,
    'min_area': 50,
    'min_rooms': 2,
    'exclusions': ['WBS'],
    'exclude_words': [],
    'excluded_districts': [],
    'move_in_from': None,
    'move_in_by': None,
}
LISTING = Listing(
    'immoscout24',
    'https://www.immobilienscout24.de/expose/123456789',
    'Wohnung',
    place='10115 Berlin',
    rent=1200,
    cold_rent=950,
    area=60,
    rooms=2,
    exclusions_known=True,
)


def counts(listings, unread=None):
    """What sources.fetch and sources.more count on a page, for their stand-ins."""
    return {'listed': len(listings), 'unread': unread}


def flat(**changes):
    return Listing(**{**LISTING.__dict__, **changes})


def search(**changes):
    values = dict(
        id=1,
        kind='wohnung',
        query='Darmstadt',
        max_price=150000,
        excluded='',
        radius=0,
        sources=['immoscout24'],
        filters={'min_area': 0, 'min_rooms': 1, 'exclusions': []},
        active=1,
    )
    return {**values, **changes}


class TextTests(unittest.TestCase):
    def test_trait_detection(self):
        for text, expected in (
            ('Schöne Wohnung, kein WBS erforderlich, unbefristet', []),
            ('Nur mit WBS! Befristet bis 2027', ['WBS', 'Befristet']),
            ('TAUSCHWOHNUNG Weinbergstraße', ['Tauschwohnung']),
            ('Zimmer in netter WG, Mitbewohnerin gesucht', ['WG-Zimmer']),
            ('Die Wohnung eignet sich perfekt als WG für 2-3 Personen', []),
            ('Auch für eine WG geeignet, WG-tauglich, nicht WG geeignet', []),
            ('Zwischenmiete Dezember bis März', ['Befristet']),
            ('Wohnberechtigungsschein ist nicht erforderlich', []),
        ):
            self.assertEqual(domain.detect_traits(text), expected, text)

    def test_german_numbers(self):
        for text, value in (('1.234,50 €', 1234.5), ('55,36 m²', 55.36), ('950 € VB', 950), ('2 Zi.', 2), ('', None)):
            self.assertEqual(domain.number(text), value)

    def test_available_from(self):
        for text, iso in (
            ('15.10.2026', '2026-10-15'),
            ('01.12.26', '2026-12-01'),
            ('September 2026', '2026-09-01'),
            ('10/2026', '2026-10-01'),
            ('nach Vereinbarung', None),
            ('', None),
        ):
            self.assertEqual(domain.available_from(text), iso)
        self.assertEqual(domain.available_from('ab sofort'), date.today().isoformat())

    def test_publication_age_from_the_result_list(self):
        now = datetime(2026, 9, 23, 12, 0, tzinfo=UTC)
        self.assertEqual(domain.published_at('vor 26 Minuten', now), '2026-09-23T11:34:00+00:00')
        self.assertEqual(domain.published_at('vor einem Tag', now), '2026-09-22T12:00:00+00:00')
        self.assertEqual(domain.published_at('gerade eben', now), '2026-09-23T12:00:00+00:00')
        self.assertIsNone(domain.published_at('Montag', now))

    def test_wanted_ads_are_recognised_by_title(self):
        for title, wanted in (
            ('Suche 2-Zimmer-Wohnung in Potsdam', True),
            ('Junges Paar sucht Wohnung ab Dezember', True),
            ('1-2 Zimmer Wohnung in Schöneberg gesucht', True),
            ('Nachmieter gesucht für 2-Zimmer-Wohnung', False),
            ('Neue Mieter gesucht: 3 Zimmer Altbau', False),
            ('TAUSCHWOHNUNG Suche 3-Zimmer-Wohnung in Potsdam zum Tausch', False),
            ('Helle 2-Zimmer Wohnung mit Balkon', False),
            ('Single-Apartment sucht Mieter', False),  # NHW's own titles
            ('Schöne 3-Zimmer-Wohnung sucht neuen Mieter', False),
            ('Vermieter sucht ruhige Mieterin', False),
            ('Ruhiger Mieter sucht 2-Zimmer-Wohnung', True),
        ):
            self.assertIs(domain.is_wanted_ad(title), wanted, title)

    def test_only_kleinanzeigen_mixes_wanted_ads_among_offers(self):
        """The other portals list offers only: a landlord's playful title stays ("Wohnung gesucht, Haus gefunden",
        ImmoScout24 04.11.2026)."""
        title = 'Wohnung gesucht, Haus gefunden'
        self.assertEqual(match(flat(title=title), PROFILE)[0], 'matched')
        with patch.object(sources, 'centre', return_value=None):  # no place lookup
            self.assertEqual(len(sources.select([flat(title=title)], search(query='Berlin'))), 1)  # LISTING lies there
            seeker = flat(source='kleinanzeigen-wohnung', title='Suche 2-Zimmer-Wohnung in Darmstadt')
            self.assertEqual(sources.select([seeker], search(query='Berlin')), [])
        offer = {'type': 'EXPOSE_RESULT', 'item': {'id': '171321247', 'title': title, 'attributes': []}}
        self.assertEqual(len(portals.immoscout_parse({'resultListItems': [offer]})), 1)
        self.assertEqual(match(seeker, PROFILE)[0], 'excluded')


class FilterTests(unittest.TestCase):
    def test_excluded_districts_only_match_whole_names_in_the_location(self):
        wanted = {**PROFILE, 'city': 'Darmstadt', 'excluded_districts': ['Wixhausen', 'Eberstadt']}
        for place, expected in (
            ('64291 Darmstadt-Wixhausen', 'excluded'),
            ('Darmstadt, EBERSTADT', 'excluded'),
            ('64283 Darmstadt, Bessungen', 'matched'),
            ('Wixhausenstraße 12, Darmstadt', 'matched'),
            ('Darmstadt', 'matched'),
            ('', 'matched'),
        ):
            with self.subTest(place=place):
                item = flat(place=place, text='Gute Anbindung nach Eberstadt')
                self.assertEqual(match(item, wanted)[0], expected)

    def test_excluded_districts_are_local_filters_and_old_searches_keep_working(self):
        original = search()
        changed = search(filters={**original['filters'], 'excluded_districts': ['Eberstadt']})
        self.assertEqual(profile(changed)['excluded_districts'], ['Eberstadt'])
        self.assertEqual(profile(original)['excluded_districts'], [])
        for source in domain.SOURCES:
            with self.subTest(source=source):
                self.assertEqual(domain.query_text(source, original), domain.query_text(source, changed))

    def test_filter_boundaries(self):
        for changes, expected in (
            ({}, 'matched'),
            ({'rent': None}, 'matched'),  # 950 cold + 60 m² × 3 € ≈ 1130 warm
            ({'rent': None, 'cold_rent': 1200}, 'excluded'),  # ≈ 1380 warm
            ({'rent': None, 'cold_rent': None}, 'unclear'),
            ({'rent': 1301}, 'excluded'),
            ({'rent': 1300}, 'matched'),
            ({'area': 49.9}, 'excluded'),
            ({'area': None}, 'unclear'),
            ({'traits': ['WBS']}, 'excluded'),
            ({'traits': ['Befristet']}, 'matched'),
            ({'exclusions_known': False}, 'unclear'),
            ({'source': 'kleinanzeigen-wohnung', 'title': 'Paar sucht Wohnung'}, 'excluded'),
        ):
            self.assertEqual(match(flat(**changes), PROFILE)[0], expected, changes)

    def test_a_missing_area_or_room_count_only_matters_with_a_minimum(self):
        free = {**PROFILE, 'min_area': 0, 'min_rooms': 0}
        self.assertEqual(match(flat(area=None, rooms=None), free)[0], 'matched')
        self.assertEqual(match(flat(rooms=None), {**free, 'min_rooms': 2}), ('unclear', ['Zimmer fehlt']))

    def test_known_violation_beats_missing_data(self):
        self.assertEqual(match(flat(rent=None, area=None, traits=['WBS']), PROFILE)[0], 'excluded')

    def test_estimated_rent_from_cold_rent(self):
        self.assertEqual(domain.estimated_rent(flat(rent=None)), 1130)
        self.assertEqual(domain.estimated_rent(flat(rent=None, area=None)), 1188)  # +25 %
        self.assertIsNone(domain.estimated_rent(LISTING))  # a stated warm rent is never replaced
        self.assertEqual(
            match(flat(rent=None, cold_rent=1200), PROFILE), ('excluded', ['Warmmiete (geschätzt) zu hoch'])
        )

    def test_only_listings_that_can_still_fit_are_worth_a_detail_page(self):
        could = domain.could_match
        self.assertTrue(could(flat(rent=None, cold_rent=1200), PROFILE))  # the estimate may be too high
        self.assertTrue(could(flat(rent=None, cold_rent=None, area=None), PROFILE))
        self.assertFalse(could(flat(rent=None, cold_rent=1400), PROFILE))  # warm is only higher
        self.assertFalse(could(flat(rent=1400), PROFILE))
        self.assertFalse(could(flat(area=40), PROFILE))
        self.assertFalse(could(flat(traits=['WBS']), PROFILE))
        self.assertFalse(could(flat(source='kleinanzeigen-wohnung', title='Paar sucht Wohnung'), PROFILE))
        self.assertFalse(could(flat(title='Möbliert auf Zeit'), {**PROFILE, 'exclude_words': ['möbliert']}))
        self.assertFalse(could(flat(available_from='2027-03-01'), {**PROFILE, 'move_in_by': '2026-12-31'}))

    def test_own_exclusion_words_check_title_and_description(self):
        words = {**PROFILE, 'exclude_words': ['möbliert', 'Wohnen auf Zeit']}
        self.assertEqual(match(flat(text='Schöne Wohnung, voll MÖBLIERT'), words), ('excluded', ['Enthält „möbliert“']))
        self.assertEqual(match(flat(title='Wohnen auf Zeit in Bessungen'), words)[0], 'excluded')
        self.assertEqual(match(flat(exclusions_known=False), words)[0], 'unclear')

    def test_own_exclusion_words_use_whole_words_and_negation_like_product_searches(self):
        words = {**PROFILE, 'exclude_words': ['möbliert', 'Wohnen auf Zeit']}
        for text, verdict in (
            ('Die Wohnung ist unmöbliert.', 'matched'),
            ('Die Wohnung ist NICHT MÖBLIERT.', 'matched'),
            ('Kein Wohnen auf Zeit.', 'matched'),
            ('Keine weiteren Kosten, voll möbliert.', 'excluded'),
            ('Wohnen auf Zeit', 'excluded'),
            ('Nicht möbliert, das Schlafzimmer wird möbliert angeboten.', 'excluded'),
        ):
            with self.subTest(text=text):
                self.assertEqual(match(flat(text=text), words)[0], verdict)
        self.assertEqual(match(flat(text='Schöne Wohnung, voll MOBLIERT'), words), ('excluded', ['Enthält „möbliert“']))
        phrase = {**PROFILE, 'exclude_words': ['ohne Balkon']}
        self.assertEqual(match(flat(text='Wohnung ohne Balkon'), phrase), ('excluded', ['Enthält „ohne Balkon“']))

    def test_move_in_window(self):
        window = {**PROFILE, 'move_in_from': '2026-10-01', 'move_in_by': '2026-11-15'}
        for available, expected in (
            (None, 'matched'),
            ('2026-10-01', 'matched'),
            ('2026-12-01', 'excluded'),
            ('2026-09-01', 'excluded'),
        ):
            self.assertEqual(match(flat(available_from=available), window)[0], expected)

    def test_town_only_search_drops_neighbouring_towns(self):
        town = {
            **PROFILE,
            'city': 'Darmstadt',
            'place': {'kind': 'city', 'label': 'Darmstadt', 'query': 'Darmstadt'},
            'exclusions': [],
            'min_area': 0,
            'min_rooms': 1,
        }
        self.assertEqual(match(flat(place='64347 Griesheim'), town), ('excluded', ['Nicht in Darmstadt']))
        self.assertEqual(match(flat(place='64285 Darmstadt-Bessungen, Darmstadt'), town)[0], 'matched')
        self.assertEqual(match(flat(place='64347 Griesheim'), {**town, 'radius': 7})[0], 'matched')
        postcode = {**town, 'place': {'kind': 'plz', 'label': '64283 Darmstadt', 'query': '64283'}}
        self.assertEqual(match(flat(place='64285 Darmstadt'), postcode), ('excluded', ['Nicht in 64283']))

    def test_inside_a_polygon_with_a_hole(self):
        ring = [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0], [0.0, 0.0]]
        hole = [[4.0, 4.0], [6.0, 4.0], [6.0, 6.0], [4.0, 6.0], [4.0, 4.0]]
        area = {'type': 'MultiPolygon', 'coordinates': [[ring, hole]]}
        self.assertTrue(domain.inside(area, 2, 2))
        self.assertFalse(domain.inside(area, 5, 5))  # in the hole
        self.assertFalse(domain.inside(area, 11, 5))

    def test_a_district_search_keeps_its_towns(self):
        town = {**PROFILE, 'city': 'Darmstadt-Dieburg', 'exclusions': [], 'min_area': 0, 'min_rooms': 1}
        for kind, label in (
            ('district', 'Darmstadt-Dieburg'),
            ('district', 'Darmstadt-Dieburg (Kreis)'),
            ('city', 'Darmstadt-Dieburg (Kreis)'),
        ):
            with self.subTest(kind=kind, label=label):
                district = {**town, 'place': {'kind': kind, 'label': label, 'query': 'Darmstadt-Dieburg'}}
                self.assertEqual(match(flat(place='64807 Dieburg'), district)[0], 'matched')

    def test_a_postcode_search_judges_an_address_without_postcode_by_its_town(self):
        town = {**PROFILE, 'city': '64283', 'exclusions': [], 'min_area': 0, 'min_rooms': 1}
        postcode = {**town, 'place': {'kind': 'plz', 'label': '64283 Darmstadt', 'query': '64283'}}
        self.assertEqual(match(flat(place='Darmstadt, Musterweg 3'), postcode)[0], 'matched')  # NHW names no postcode
        self.assertEqual(match(flat(place='Griesheim, Musterweg 3'), postcode), ('excluded', ['Nicht in 64283']))
        typed = {**town, 'place': {'kind': 'plz', 'label': '64283', 'query': '64283'}}
        self.assertEqual(match(flat(place='Griesheim, Musterweg 3'), typed)[0], 'matched')  # town unknown: kept

    def test_distance_search_only_drops_flats_clearly_outside(self):
        centre = (49.8728, 8.6512)  # Darmstadt
        near = {**PROFILE, 'city': 'Darmstadt', 'radius': 5, 'exclusions': [], 'min_area': 0, 'min_rooms': 1}
        far = flat(place='Darmstadt', lat=49.80, lon=8.60)  # about 8,9 km
        self.assertEqual(match(far, near, centre)[0], 'excluded')
        self.assertEqual(match(flat(place='Darmstadt', lat=49.817, lon=8.645), near, centre)[0], 'matched')  # 6,2 km
        self.assertEqual(match(flat(place='Darmstadt'), near, centre)[0], 'matched')  # position unknown: kept
        self.assertEqual(match(far, near, None)[0], 'matched')  # centre not looked up yet: kept

    def test_a_stored_search_becomes_a_profile(self):
        stored = search(
            max_price=123450,
            excluded='möbliert, Wohnen  auf Zeit,',
            radius=5,
            filters={'min_area': 40, 'min_rooms': 2, 'exclusions': ['WBS', 'Unbekannt'], 'move_in_by': '2026-12-01'},
        )
        p = profile(stored)
        self.assertEqual((p['max_rent'], p['min_area'], p['min_rooms'], p['radius']), (1234.5, 40, 2, 5))
        self.assertEqual(
            (p['exclusions'], p['exclude_words'], p['move_in_by']),
            (['WBS'], ['möbliert', 'Wohnen auf Zeit'], '2026-12-01'),
        )

    def test_query_text_is_shared_where_the_portal_ignores_the_filters(self):
        cheap, dear = search(max_price=80000), search(max_price=150000)
        self.assertNotEqual(domain.query_text('immoscout24', cheap), domain.query_text('immoscout24', dear))
        self.assertNotEqual(domain.query_text('wg-gesucht', cheap), domain.query_text('wg-gesucht', dear))
        self.assertEqual(domain.query_text('immowelt', cheap), domain.query_text('immowelt', dear))
        self.assertEqual(domain.query_text('nhw', cheap), domain.query_text('nhw', search(query='Wiesbaden')))
        no_wbs = search(filters={'min_area': 0, 'min_rooms': 1, 'exclusions': ['WBS']})
        self.assertNotEqual(domain.query_text('immoscout24', no_wbs), domain.query_text('immoscout24', search()))
        self.assertEqual(domain.query_text('wg-gesucht', no_wbs), domain.query_text('wg-gesucht', search()))

    def test_detail_page_completes_a_card(self):
        card = flat(rent=None, traits=['Tauschwohnung'], exclusions_known=False)
        done = card.with_detail({'rent': 1250.0, 'area': None, 'traits': ['WBS'], 'text': 'Nur mit WBS'})
        self.assertEqual(
            (done.rent, done.area, done.traits, done.exclusions_known), (1250.0, 60, ['Tauschwohnung', 'WBS'], True)
        )


KLEINANZEIGEN_PAGE = """<main id="srchrslt-content"><ul>
<article class="aditem" data-adid="3515855658" data-href="/s-anzeige/helle-2-zimmer/3515855658-203-7965"><div><script type="application/ld+json">{"title":"x 999 €"}</script><img src="https://img.kleinanzeigen.de/api/v1/prod-ads/images/2a/abc?rule=$_2.AUTO" alt="">
<div><span>14480 Potsdam</span><span>(6 km)</span></div><h3><a href="/s-anzeige/helle-2-zimmer/3515855658-203-7965">Helle 2-Zimmer &amp; Balkon</a></h3>
<p>Schön</p><p class="price">1.050 €</p><span>62,5 m²</span><span>2 Zi.</span></div></article>
<article class="aditem" data-adid="3520717913" data-href="/s-anzeige/tauschwohnung/3520717913-203-7963"><h3><a>TAUSCHWOHNUNG Mitte</a></h3><p class="price">700 € VB</p></article>
<article class="aditem" data-adid="3520000001" data-href="/s-anzeige/paar-sucht/3520000001-203-7963"><h3><a>Junges Paar sucht 2-Zimmer-Wohnung</a></h3><p>900 €</p></article>
</ul></main>"""

KLEINANZEIGEN_DETAIL = """<meta property="og:title" content="Helle 2-Zimmer">
<h2 class="boxedarticle--price" id="viewad-price">1.050 €</h2>
<li class="addetailslist--detail">Wohnfläche<span class="addetailslist--detail--value" >62,5 m²</span></li>
<li class="addetailslist--detail">Zimmer<span class="addetailslist--detail--value" >2</span></li>
<li class="addetailslist--detail">Warmmiete<span class="addetailslist--detail--value" >1.290 €</span></li>
<li class="addetailslist--detail">Verfügbar ab<span class="addetailslist--detail--value" >November 2026</span></li>
<p id="viewad-description-text" itemprop="description">Ruhige Lage.<br/>Nur mit WBS.</p>"""

# Layout of 10/2026, shortened from a real result page.
WG_LIST = """<div class="col-sm-6"><a
    id="liste-details-ad-14081263"
    class="wgg-list-card offer_list_item  "
    data-id="14081263"
    href="/wohnungen-in-Darmstadt-Eberstadt.14081263.html"
    aria-label="Schöne 82 m2 Wohnung"
            >
    <div class="top-image-card-wrapper"><img class="top-image-card img-responsive " src="https://img.wg-gesucht.de/media/up/a.small.jpg" alt=""></div>
    <div class="card-content "><div class="horizontal-align-space-between vertical-align-center noprint price-row"><div>
        <span class="card-main-text">1300 &euro;</span><span class="card-subtitle">pro Monat</span></div></div>
        <h2 class="truncate_title noprint"><span class="card-main-text ad-title">Schöne 82 m2 Wohnung</span></h2>
        <div class="card-subtitle ad-subtitle noprint" title="3-Zimmer-Wohnung  · Darmstadt Eberstadt · Odenwaldstr. 46 B"><span>3-Zimmer-Wohnung</span></div>
        <div class="card-subtitle vertical-align-center noprint middle-row"><div><span class="size-value">82 m&sup2;</span></div>
            <div> 01.10.2026 </div><div class="text-right"></div></div>
        <div class="vertical-align-center noprint bottom-card"><span class="card-subtitle">11 Std.</span></div></div>
</a><div class="printonly"><a class="detailansicht" href="/wohnungen-in-Darmstadt-Eberstadt.14081263.html"><b>Schöne 82 m2 Wohnung</b></a></div></div>
<div class="col-sm-6"><a id="liste-details-ad-8832976" class="wgg-list-card offer_list_item  " data-id="8832976" href="/wohnungen-in-Darmstadt-Darmstadt.8832976.html" aria-label="Möbliert auf Zeit">
    <div class="card-content "><div class="price-row"><div><span class="card-main-text">800 &euro;</span></div></div>
        <div class="card-subtitle ad-subtitle noprint" title="1-Zimmer-Wohnung  · Darmstadt Darmstadt · Seeheimer Straße"><span></span></div>
        <div class="card-subtitle vertical-align-center noprint middle-row"><div><span class="size-value">30 m&sup2;</span></div>
            <div> 01.10.2026 - 31.03.2027 </div></div><div class="bottom-card"></div></div>
</a></div>"""

WG_DETAIL = """<h1><span>Schöne 82 m2 Wohnung</span></h1>
<span class="section_panel_detail"> Miete: </span></div><div><span class="section_panel_value"> 1100&euro; </span>
<span class="section_panel_detail"> Nebenkosten: </span></div><div><span class="section_panel_value"> 200&euro; </span>
<span class="section_panel_detail"> Sonstige Kosten: </span></div><div><span class="section_panel_value"> n.a. </span>
<span class="section_panel_detail"> Odenwaldstr. 46 B <br> 64297 Darmstadt Eberstadt </div> <h2> Verfügbarkeit </h2> frei ab:</span></div><div><span class="section_panel_value"> 01.10.2026 </span>
<div id="ad_description_text"><div id="freitext_0"><script>ads()</script> Ruhig, viel Grün. Nur mit WBS.</div></div><div class="panel">"""

IMMOSCOUT_PAGE = {
    'resultListItems': [
        {
            'type': 'EXPOSE_RESULT',
            'item': {
                'id': '171041588',
                'title': 'Helle Wohnung',
                'address': {'line': 'Gerlachstraße 41, 14480 Potsdam'},
                'pictures': [{'urlScaleAndCrop': 'https://pictures.immobilienscout24.de/x.jpg/%WIDTH%x%HEIGHT%/q'}],
                'attributes': [{'value': '748 €'}, {'value': '55,36 m²'}, {'value': '2 Zi.'}],
            },
        },
        {'type': 'ADVERTISEMENT', 'item': {}},
    ]
}

BAUVEREIN_MARKERS = {
    'objekte': [
        {'anbieterId': 1, 'lat': '49.8686', 'lon': '8.6566', 'vermarktungsart': 'MIETE_PACHT', 'nutzungsart': 'WOHNEN',
         'adresse': 'Karlstraße 22, 64283 Darmstadt', 'regionaler_zusatz': 'Kapellplatzviertel', 'id': 20068820,
         'verfuegbar_ab': '16.10.2026', 'wohnflaeche': 65.02, 'objekttitel': 'Charmante 2-Zimmer-Wohnung',
         'anzahl_zimmer': 2, 'gesamtpreis': 905, 'titelbild': {'pfad': '325-103-M-1.jpg'}},
        {'anbieterId': 1, 'lat': '49.8234', 'lon': '8.6979', 'vermarktungsart': 'MIETE_PACHT', 'nutzungsart': 'WOHNEN',
         'adresse': 'Bruchmühlenweg 8, 64367 Mühltal', 'id': 20078298, 'verfuegbar_ab': 'sofort', 'wohnflaeche': 77.82,
         'objekttitel': '3-Zimmer in Mühltal', 'anzahl_zimmer': 3, 'gesamtpreis': 1075, 'titelbild': {}},
        {'anbieterId': 1, 'lat': '49.80', 'lon': '8.64', 'vermarktungsart': 'MIETE_PACHT', 'nutzungsart': 'PARKEN',
         'adresse': 'Kirnbergerstraße 3, 64297 Darmstadt', 'id': 17913150, 'objekttitel': 'Garagenbox', 'gesamtpreis': 48},
    ]
}  # fmt: skip


def nhw_card(uid, identifier, title, location, facts):
    spans = ''.join(f'<span data-filtertype="{key}" data-filtervalue="{value}"></span>' for key, value in facts.items())
    return (
        f'<div class="immo--item" data-itemuid="{uid}"><img class="immo--item--image" alt="" src="/fileadmin/_processed_/{uid}.jpg" />'
        f'<span class="h4 immo--item--title cd-primary"><a href="/zuhause-finden/immobilie/{identifier}?cHash=abc">{title}</a></span>'
        f'<em class="immo--item--location small">{location}</em><div class="immo--filterdata">{spans}</div></div>'
    )


NHW_PAGE = (
    "<script>var tmplocation = { uid: 18903, title: 'x', position: { lat: parseFloat('49.8640'), lng: parseFloat('8.6490') }, };</script>"
    '<div class="immo--list">'
    + nhw_card(18903, '5000-S2133-001-102', 'Darmstadt: 2-Zimmer-Mietwohnung', 'Darmstadt, Eichbergstraße 12',
               {'anzahl_zimmer': '2', 'wohnflaeche': '63.06', 'warmmiete': '1451.90', 'nettokaltmiete': '1145.00', 'wbs': '0'})
    + nhw_card(19006, '5000-S3678-002-023', 'Single-Apartment sucht Mieter', 'Wiesbaden, Rudolf-Dyckerhoff-Straße 21',
               {'anzahl_zimmer': '1', 'wohnflaeche': '38.5', 'warmmiete': '610.00', 'nettokaltmiete': '450.00', 'wbs': '1'})
    + '</div>'
)  # fmt: skip


WG_FRANKFURT = {
    'total_items': '2',
    '_embedded': {
        'cities': [
            {'city_id': '41', 'city_name': 'Frankfurt am Main', 'city_and_state': 'Frankfurt am Main (Hessen)'},
            {'city_id': '40', 'city_name': 'Frankfurt (Oder)', 'city_and_state': 'Frankfurt (Oder) (Brandenburg)'},
        ]
    },
}


class WgCityTests(unittest.TestCase):
    def test_the_place_field_gets_the_bare_town(self):
        self.assertEqual(portals.wg_town('64283 Darmstadt, Hessen'), 'Darmstadt')
        self.assertEqual(portals.wg_town('Frankfurt (Oder)'), 'Frankfurt')
        self.assertEqual(
            portals.wg_cities_url('Mörfelden-Walldorf'),
            'https://www.wg-gesucht.de/api/location/cities/names/M%C3%B6rfelden-Walldorf',
        )

    def test_the_town_of_exactly_that_name_wins_over_the_first_suggestion(self):
        self.assertEqual(portals.wg_city(WG_FRANKFURT, 'Frankfurt am Main'), ('Frankfurt-am-Main', 41))
        self.assertEqual(portals.wg_city(WG_FRANKFURT, 'Frankfurt (Oder)'), ('Frankfurt-Oder', 40))
        self.assertEqual(portals.wg_city(WG_FRANKFURT, 'Frankfurt'), ('Frankfurt-am-Main', 41))  # the first

    def test_no_suggestion_is_no_town(self):
        self.assertIsNone(portals.wg_city({'_embedded': {'cities': []}}, 'Xyz'))

    def test_the_slug_is_written_like_the_site_does(self):
        self.assertEqual(portals.wg_slug('Mörfelden-Walldorf'), 'Moerfelden-Walldorf')
        self.assertEqual(portals.wg_slug('Groß-Umstadt'), 'Gross-Umstadt')
        self.assertEqual(portals.wg_slug('Frankfurt (Oder)'), 'Frankfurt-Oder')


class ParserTests(unittest.TestCase):
    def test_kleinanzeigen_search_page_and_detail(self):
        cards = portals.kleinanzeigen_parse(KLEINANZEIGEN_PAGE)
        self.assertEqual(
            [c['url'] for c in cards],
            [
                'https://www.kleinanzeigen.de/s-anzeige/helle-2-zimmer/3515855658-203-7965',
                'https://www.kleinanzeigen.de/s-anzeige/tauschwohnung/3520717913-203-7963',
            ],
        )
        first = cards[0]
        self.assertEqual(
            (first['title'], first['place'], first['coldRent'], first['area'], first['rooms']),
            ('Helle 2-Zimmer & Balkon', '14480 Potsdam', 1050, 62.5, 2),
        )
        self.assertEqual(cards[1]['traits'], ['Tauschwohnung'])
        # Amounts in the title or the teaser are no rent: deposit, parking, kitchen.
        noisy = KLEINANZEIGEN_PAGE.replace('Helle 2-Zimmer &amp; Balkon', 'Helle 2 Zi., 40 m² Garten, Stellplatz 60 €')
        noisy = noisy.replace('<p>Schön</p>', '<p>Kaution 3.150 € (3 Kaltmieten), 3 Zi. möglich</p>')
        card = portals.kleinanzeigen_parse(noisy)[0]
        self.assertEqual((card['coldRent'], card['area'], card['rooms']), (1050, 62.5, 2))
        self.assertIn('Kaution', card['text'])
        self.assertTrue(first['imageSource'].endswith('rule=$_72.AUTO'))
        with self.assertRaises(Unreadable):
            portals.kleinanzeigen_parse('<html>Bitte bestätigen Sie, dass Sie kein Roboter sind</html>')
        self.assertEqual(portals.kleinanzeigen_parse('<main id="srchrslt-content">Leider keine Ergebnisse</main>'), [])
        detail = portals.kleinanzeigen_detail(KLEINANZEIGEN_DETAIL)
        self.assertEqual(
            (detail['rent'], detail['coldRent'], detail['traits'], detail['availableFrom']),
            (1290, 1050, ['WBS'], '2026-11-01'),
        )
        row = '<li class="addetailslist--detail">{}<span class="addetailslist--detail--value" >{}</span></li>'
        warm = row.format('Warmmiete', '1.290 €')
        costs = KLEINANZEIGEN_DETAIL.replace(warm, row.format('Nebenkosten', '150 €'))
        self.assertIsNone(portals.kleinanzeigen_detail(costs)['rent'])  # heating unknown: estimated, not stated
        heating = costs + row.format('Heizkosten', '80 €')
        self.assertEqual(portals.kleinanzeigen_detail(heating)['rent'], 1050 + 150 + 80)

    def test_kleinanzeigen_place_is_the_one_the_product_search_picks(self):
        """Both kinds keep Kleinanzeigen's place IDs under one key, so a postcode must lead to the same place."""
        answer = {'_0': 'Deutschland', '_3331': '64287 Darmstadt - Mathildenhöhe', '_4888': '64283 Darmstadt'}
        self.assertEqual(portals.kleinanzeigen_location(answer, '64283'), '4888')
        self.assertEqual(
            portals.kleinanzeigen_location({'_0': 'Deutschland', '_4888': 'Darmstadt'}, 'darmstadt'), '4888'
        )
        self.assertEqual(
            portals.kleinanzeigen_location({'_0': 'Deutschland', '_7': 'Darmstadt-Eberstadt'}, 'Darmstadt'), '7'
        )
        with self.assertRaises(RuntimeError):
            portals.kleinanzeigen_location({'_0': 'Deutschland'}, 'Xyz')
        # Kleinanzeigen lists no districts; its first suggestion is another place (live 17.11.2026).
        district = {'_0': 'Deutschland', '_4888': 'Darmstadt - Hessen', '_24053': 'Darme - Lingen (Ems)'}
        self.assertIsNone(portals.kleinanzeigen_location(district, 'Darmstadt-Dieburg', exact=True))
        self.assertEqual(portals.kleinanzeigen_location(district, 'Darmstadt-Dieburg'), '4888')  # a town: fuzzy
        self.assertEqual(
            portals.kleinanzeigen_location({'_0': 'Deutschland', '_4496': 'Dieburg - Hessen'}, 'Dieburg', exact=True),
            '4496',
        )

    def test_kleinanzeigen_search_url(self):
        swaps = {**PROFILE, 'radius': 10, 'min_area': 50, 'min_rooms': 2.5, 'exclusions': ['Tauschwohnung']}
        self.assertEqual(
            portals.kleinanzeigen_url(swaps, '3331'),
            'https://www.kleinanzeigen.de/s-wohnung-mieten/anzeige:angebote/sortierung:neuste/preis::1300/'
            'c203l3331r10+wohnung_mieten.qm_d:50%2C+wohnung_mieten.zimmer_d:2.5%2C?pageSize=100',
        )  # no swap_s filter: it would drop every ad that leaves the field empty

    def test_immoscout_search_and_detail(self):
        card = portals.immoscout_parse(IMMOSCOUT_PAGE)[0]
        self.assertEqual((card['coldRent'], card['area'], card['rooms']), (748, 55.36, 2))
        self.assertEqual(card['imageSource'], 'https://pictures.immobilienscout24.de/x.jpg/480x360/q')
        excluded = {**PROFILE, 'radius': 10, 'exclusions': ['WBS', 'Tauschwohnung']}
        url = portals.immoscout_url(excluded, '/de/x', (52.5, 13.4))
        self.assertIn('haspromotion=false', url)
        self.assertNotIn('exclusioncriteria', url)  # ignored by the portal
        self.assertNotIn('haspromotion', portals.immoscout_url({**PROFILE, 'exclusions': []}, '/de/x', None))
        self.assertIn('geocoordinates=52.50000%3B13.40000%3B10.0', url)
        detail = portals.immoscout_detail(
            {
                'sections': [
                    {'type': 'TOP_ATTRIBUTES', 'attributes': [{'label': 'Kaltmiete', 'text': '747,36 €'}, {'label': 'Warmmiete', 'text': '902,92 €'}]},
                    {'type': 'ATTRIBUTE_LIST', 'attributes': [{'label': 'Bezugsfrei ab:', 'text': '15.10.2026'}]},
                    {'type': 'TEXT_AREA', 'title': 'Sonstiges', 'text': 'Mietvertrag befristet auf 2 Jahre'},
                ]
            }
        )  # fmt: skip
        self.assertEqual(
            (detail['rent'], detail['traits'], detail['availableFrom']), (902.92, ['Befristet'], '2026-10-15')
        )
        parts = lambda *pairs: portals.immoscout_detail(  # noqa: E731
            {'sections': [{'attributes': [{'label': k, 'text': v} for k, v in pairs]}]}
        )
        cold, costs = ('Kaltmiete', '700 €'), ('Nebenkosten', '+150 €')
        self.assertEqual(parts(cold, costs, ('Heizkosten', '+80 €'))['rent'], 930)
        self.assertEqual(parts(cold, costs, ('Heizkosten', 'in Nebenkosten enthalten'))['rent'], 850)
        self.assertIsNone(parts(cold, costs, ('Heizkosten', 'keine Angabe'))['rent'])  # estimated instead
        self.assertIsNone(parts(cold, costs, ('Heizkosten', 'nicht in Nebenkosten enthalten'))['rent'])
        self.assertIsNone(parts(cold)['rent'])
        with self.assertRaises(Unreadable):
            portals.immoscout_parse({'error': 'x'})

    def test_immowelt_cards(self):
        # Offer contents as Immowelt's list answers them (29.10.2026), with made-up texts.
        offers = json.loads((Path(__file__).parent / 'fixtures' / 'immowelt' / 'list.json').read_text())
        new_build, ground_floor, room = portals.immowelt_cards(offers)  # a project page is no flat
        self.assertEqual(new_build['url'], 'https://www.immowelt.de/expose/11111111-2222-3333-4444-555555555555')
        self.assertEqual(
            (new_build['title'], new_build['place'], new_build['availableFrom']),
            ('Neubau mit Gemeinschaftsgarten', '64285 Darmstadt', '2028-06-01'),
        )
        self.assertEqual(
            (new_build['coldRent'], new_build['rent'], new_build['area'], new_build['rooms']), (335, None, 46, 2)
        )
        self.assertEqual(new_build['traits'], ['WBS'])
        self.assertEqual(new_build['imageSource'], 'https://mms.immowelt.de/b/b/b/b/front.jpg?w=480&h=360')  # no logo
        # The labelled prices count, not rawData.price (here the warm rent).
        self.assertEqual((ground_floor['coldRent'], ground_floor['rent'], ground_floor['area']), (795, 1106, 64.45))
        self.assertEqual(ground_floor['place'], 'Musterweg 15, 64291 Darmstadt, Wixhausen')
        self.assertEqual(
            (room['traits'], room['title'], room['imageSource']), (['WG-Zimmer'], 'Zimmer in der Innenstadt', None)
        )
        self.assertEqual(portals.immowelt_cards([]), [])
        with self.assertRaises(Unreadable):
            portals.immowelt_cards({'error': 'x'})

    def test_immowelt_location_and_parse(self):
        path = portals.immowelt_location(
            'https://www.immowelt.de/suche/mieten/wohnung/hessen/darmstadt-64283/ad08de2508', 'x'
        )
        self.assertEqual(path, '/suche/mieten/wohnung/hessen/darmstadt-64283/ad08de2508')
        with self.assertRaises(RuntimeError):
            portals.immowelt_location('https://www.immowelt.de/suche/darmstadt/wohnungen/mieten', 'x')

        def compress_lz_base64(uncompressed):
            alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/='
            bits_per_char = 6
            context_dictionary = {}
            context_dictionary_to_create = set()
            context_c = ''
            context_wc = ''
            context_w = ''
            context_enlarge_in = 2
            context_dict_size = 3
            context_num_bits = 2
            context_data = []
            context_data_val = 0
            context_data_position = 0

            def write_bit(bit):
                nonlocal context_data_val, context_data_position
                context_data_val = (context_data_val << 1) | bit
                if context_data_position == bits_per_char - 1:
                    context_data_position = 0
                    context_data.append(alphabet[context_data_val])
                    context_data_val = 0
                else:
                    context_data_position += 1

            def write_bits(value, count):
                for _ in range(count):
                    write_bit(value & 1)
                    value >>= 1

            def decrement_enlarge():
                nonlocal context_enlarge_in, context_num_bits
                context_enlarge_in -= 1
                if context_enlarge_in == 0:
                    context_enlarge_in = 1 << context_num_bits
                    context_num_bits += 1

            def emit_word(word):
                if word in context_dictionary_to_create:
                    code = ord(word[0])
                    if code < 256:
                        write_bits(0, context_num_bits)
                        write_bits(code, 8)
                    else:
                        write_bits(1, context_num_bits)
                        write_bits(code, 16)
                    decrement_enlarge()
                    context_dictionary_to_create.remove(word)
                else:
                    write_bits(context_dictionary[word], context_num_bits)
                decrement_enlarge()

            for ch in uncompressed:
                context_c = ch
                if context_c not in context_dictionary:
                    context_dictionary[context_c] = context_dict_size
                    context_dict_size += 1
                    context_dictionary_to_create.add(context_c)
                context_wc = context_w + context_c
                if context_wc in context_dictionary:
                    context_w = context_wc
                else:
                    emit_word(context_w)
                    context_dictionary[context_wc] = context_dict_size
                    context_dict_size += 1
                    context_w = context_c
            if context_w:
                emit_word(context_w)
            write_bits(2, context_num_bits)
            while True:
                context_data_val <<= 1
                if context_data_position == bits_per_char - 1:
                    context_data.append(alphabet[context_data_val])
                    break
                context_data_position += 1
            res = ''.join(context_data)
            return res + '=' * ((4 - len(res) % 4) % 4)

        def page_with(serp_value):
            fetcher = json.dumps({'data': {'classified-serp-init-data': serp_value}})
            return f'<script>window["__UFRN_FETCHER__"] = JSON.parse({json.dumps(fetcher)});</script>'

        offers = json.loads((Path(__file__).parent / 'fixtures' / 'immowelt' / 'list.json').read_text())
        by_id = {f'id-{i}': offer for i, offer in enumerate(offers)}
        payload = {'pageProps': {'totalCount': 42, 'classifieds': ['id-0', 'id-1', 'id-2'], 'classifiedsData': by_id}}
        cards, total = portals.immowelt_parse(page_with(compress_lz_base64(json.dumps(payload))))
        self.assertEqual((len(cards), total), (3, 42))
        self.assertEqual(cards[0]['url'], 'https://www.immowelt.de/expose/11111111-2222-3333-4444-555555555555')
        # Plain JSON string fallback is also accepted.
        cards_plain, total_plain = portals.immowelt_parse(page_with(json.dumps(payload)))
        self.assertEqual((len(cards_plain), total_plain), (3, 42))
        # Empty place: classifiedsData holds enlargedClassifieds from nearby towns, which must be ignored.
        empty = {
            'pageProps': {'totalCount': 0, 'classifieds': [], 'enlargedClassifieds': ['id-0'], 'classifiedsData': by_id}
        }
        self.assertEqual(portals.immowelt_parse(page_with(compress_lz_base64(json.dumps(empty)))), ([], 0))
        for bad in (
            '<html>no script</html>',
            '<script>window["__UFRN_FETCHER__"] = JSON.parse("bad");</script>',
            page_with('!!!'),
        ):
            with self.subTest(bad=bad[:30]), self.assertRaises(Unreadable):
                portals.immowelt_parse(bad)

    def test_ohne_makler_list_and_detail(self):
        # Layout of 31.10.2026 with made-up offers.
        listed, eberstadt = portals.om_parse(fixture('ohne-makler', 'list.html'))  # not the similar ones after it
        self.assertEqual(listed['url'], 'https://www.ohne-makler.net/immobilie/100001/')
        self.assertEqual(
            (listed['title'], listed['place'], listed['coldRent'], listed.get('rent'), listed['area'], listed['rooms']),
            ('Helle 2-Zimmer-Wohnung mit Einbauküche', '64283 Darmstadt', 755, None, 50, 2),
        )
        self.assertEqual(
            listed['imageSource'], 'https://media.ohne-makler.net/rs:fill:488:288/q:90/abc?sig=x&exp=1793321795'
        )
        self.assertEqual(
            (eberstadt['place'], eberstadt['area'], eberstadt['traits']),
            ('64297 Darmstadt (Eberstadt)', 100.5, ['WBS']),
        )
        lettered = fixture('ohne-makler', 'list.html').replace('href="/immobilie/100001/"', 'href="/immobilie/23pe4c/"')
        self.assertEqual(portals.om_parse(lettered)[0]['url'], 'https://www.ohne-makler.net/immobilie/23pe4c/')
        nothing = fixture('ohne-makler', 'list.html').replace(
            'Hier listen wir 2 Angebote für Wohnungen zur Miete in Darmstadt auf.', ''
        )
        self.assertEqual(portals.om_parse(nothing), [])  # then the page shows only similar offers
        with self.assertRaises(Unreadable):
            portals.om_parse('<html>Wartung</html>')
        detail = portals.om_detail(fixture('ohne-makler', 'detail.html'))
        self.assertEqual(
            (detail['coldRent'], detail['rent'], detail['area'], detail['rooms'], detail['availableFrom']),
            (755, 755 + 205, 50, 2, '2026-12-01'),
        )
        self.assertEqual(detail['place'], 'Musterstraße 21, 64283 Darmstadt')
        self.assertEqual(detail['traits'], ['Befristet'])
        self.assertIn('Bus vor der Tür', detail['text'])
        without_costs = fixture('ohne-makler', 'detail.html').replace('Summe Nebenkosten/Heizkosten', 'Mietsicherheit')
        self.assertIsNone(portals.om_detail(without_costs)['rent'])  # never guessed from the cold rent

    def test_ohne_makler_place_and_address(self):
        frankfurt = [
            {'model': 'CITY', 'id': 2, 'name': 'Frankfurt (Oder)'},
            {'model': 'CITY', 'id': 1, 'name': 'Frankfurt (Main)'},
            {'model': 'REGION', 'id': 3, 'name': 'Frankfurt am Main (Kreis)'},
        ]
        self.assertEqual(portals.om_town(frankfurt, 'Frankfurt am Main'), 'Frankfurt (Main)')
        self.assertEqual(portals.om_town(frankfurt, 'Frankfurt'), 'Frankfurt (Oder)')  # the site's first town
        self.assertIsNone(portals.om_town([], 'Xyz'))
        self.assertEqual(
            portals.om_path('Hessen', 'Bad Homburg (Höhe)'), '/immobilien/wohnung-mieten/hessen/bad-homburg-hohe/'
        )
        self.assertEqual(portals.om_path('Bayern', 'München'), '/immobilien/wohnung-mieten/bayern/munchen/')
        limits = {'max_rent': 899.5, 'min_area': 40.5, 'min_rooms': 2, 'radius': 0}
        self.assertEqual(
            portals.om_url('/immobilien/wohnung-mieten/hessen/darmstadt/', limits),
            'https://www.ohne-makler.net/immobilien/wohnung-mieten/hessen/darmstadt/?sort=date_desc&price_max=900&area_min=40&radius=0',
        )
        self.assertEqual(
            portals.om_url('/immobilien/wohnung-mieten/hessen/darmstadt/', {**limits, 'radius': 15, 'min_area': 0}, 2),
            'https://www.ohne-makler.net/immobilien/wohnung-mieten/hessen/darmstadt/?sort=date_desc&price_max=900&radius=25&page=2',
        )
        self.assertEqual(
            portals.om_url('64283', limits),
            'https://www.ohne-makler.net/immobilien/wohnung-mieten/?zip=64283&sort=date_desc&price_max=900&area_min=40',
        )

    def test_immobilien_de_list_and_detail(self):
        # Layout of 31.10.2026 with made-up offers: the schema.org data of the list and of an offer.
        flat, room = portals.id_parse(fixture('immobilien-de', 'list.html'))
        self.assertEqual(flat['url'], 'https://www.immobilien.de/expose/10000001')
        self.assertEqual(
            (flat['title'], flat['place'], flat['coldRent'], flat.get('rent'), flat['area'], flat['rooms']),
            ('Helle 2-Zimmer-Wohnung mit Einbauküche', '64283 Darmstadt', 755, None, 50, 2),
        )
        self.assertEqual(
            flat['imageSource'], 'https://immobilien-api.fly.dev/api/images/openimmo/feed/100001/0-Wohnzimmer.jpg'
        )
        self.assertEqual((room['area'], room['rooms'], room['traits']), (None, None, ['WG-Zimmer']))
        none = '<script type="application/ld+json">{"@graph":[{"@type":"BreadcrumbList"}]}</script>'
        self.assertEqual(portals.id_parse(none + '<p>Keine Ergebnisse für Deine Suche.</p>'), [])
        with self.assertRaises(Unreadable):
            portals.id_parse(none)
        page = fixture('immobilien-de', 'detail.html')
        detail = portals.id_detail(page)
        self.assertEqual(
            (detail['coldRent'], detail['rent'], detail['area'], detail['rooms'], detail['availableFrom']),
            (1750, 2020, 90, 4, '2026-12-01'),
        )
        self.assertEqual(detail['place'], 'Musterweg 10, 60325 Frankfurt am Main')
        self.assertEqual(
            (detail['traits'], detail['text']), (['WBS'], 'Vier Zimmer im ersten Stock. Keine WG, nur mit WBS.')
        )
        unstated = page.replace('>Warmmiete<', '>Gesamt<')
        self.assertEqual(portals.id_detail(unstated)['rent'], 1750 + 270)  # heating included in the running costs
        unknown_heating = unstated.replace('in Warmmiete enthalten', 'keine Angabe')
        self.assertIsNone(portals.id_detail(unknown_heating)['rent'])
        not_included = unstated.replace('in Warmmiete enthalten', 'nicht in Nebenkosten enthalten')
        self.assertIsNone(portals.id_detail(not_included)['rent'])
        net = page.replace('>Kaltmiete<', '>Nettokaltmiete<')
        self.assertEqual(portals.id_detail(net)['coldRent'], 1750)
        with self.assertRaises(Unreadable):
            portals.id_detail('<html>Exposé nicht gefunden</html>')

    def test_immobilien_de_place_and_address(self):
        frankfurt = {
            'cities': [
                {'name': 'Frankfurt', 'nameAddition': '(Oder)', 'slugToken': 'frankfurt', 'listingCount': 11},
                {'name': 'Frankfurt', 'nameAddition': 'am Main', 'slugToken': 'frankfurt2', 'listingCount': 205},
            ],
            'zips': [],
        }
        self.assertEqual(portals.id_city(frankfurt, 'Frankfurt am Main'), 'frankfurt2')
        self.assertEqual(portals.id_city(frankfurt, 'Frankfurt'), 'frankfurt2')  # the one with most offers
        self.assertEqual(portals.id_city(frankfurt, 'Frankfurt (Oder)'), 'frankfurt')
        self.assertIsNone(portals.id_city({'cities': []}, 'Xyz'))
        self.assertEqual(portals.id_town({'zips': [{'zip': '64283', 'city': 'Darmstadt'}]}), 'Darmstadt')
        self.assertEqual(
            portals.id_url('darmstadt', {'max_rent': 899.5, 'min_area': 40.5, 'min_rooms': 1.5}, 2),
            'https://www.immobilien.de/mieten/wohnung/darmstadt/?sort=newest&preis_bis=900&flaeche_von=40&zimmer_von=1&page=2',
        )

    def test_wg_gesucht_list_and_detail(self):
        p = {'max_rent': 700.5, 'min_area': 30.5, 'min_rooms': 1.5}
        self.assertEqual(
            portals.wg_url(('Darmstadt', 23), p, page=2),
            'https://www.wg-gesucht.de/wohnungen-in-Darmstadt.23.1+2.1.1.html?rMax=701&sMin=30&rmMin=1&limit=100',
        )
        self.assertEqual(
            portals.wg_url(('Darmstadt', 23), {'max_rent': 700, 'min_area': 0, 'min_rooms': 0}),
            'https://www.wg-gesucht.de/wohnungen-in-Darmstadt.23.1+2.1.0.html?rMax=700&limit=100',
        )
        excluded = {'max_rent': 700, 'min_area': 0, 'min_rooms': 0, 'exclusions': ['Tauschwohnung', 'Befristet']}
        self.assertEqual(
            portals.wg_url(('Darmstadt', 23), excluded),
            'https://www.wg-gesucht.de/wohnungen-in-Darmstadt.23.1+2.1.0.html?rMax=700&limit=100&exc=2'
            '&offer_filter=1&city_id=23&categories%5B%5D=1&categories%5B%5D=2&rent_types%5B%5D=2',
        )
        # A list without flats (live 04.11.2026): no offer, not an unreadable page.
        empty = '<h1>1-Zimmer-Wohnungen, Mietwohnungen in Darmstadt</h1>\n<h2 class="mb10">\n 0 Angebote in allen Kategorien in Darmstadt\n</h2>'
        self.assertEqual(
            portals.wg_parse(empty + '<a href="/wohnungen-in-Erzhausen.473.1+2.1.0.html">1 Angebot in Erzhausen</a>'),
            [],
        )
        with self.assertRaises(Unreadable):
            portals.wg_parse('<h2>3 Angebote in allen Kategorien in Darmstadt</h2>')  # cards there, but none read
        cards = portals.wg_parse(WG_LIST)
        self.assertEqual(
            [(c['rent'], c['area'], c['rooms'], c['availableFrom'], c['traits']) for c in cards],
            [(1300, 82, 3, '2026-10-01', []), (800, 30, 1, '2026-10-01', ['Befristet'])],
        )
        self.assertEqual(cards[0]['place'], 'Odenwaldstr. 46 B, Darmstadt, Eberstadt')
        # The live layout of 05.11.2026: another subtitle class, pictures loaded lazily (data-src).
        live = portals.wg_parse(fixture('wg-gesucht', 'list-2026-11.html'))
        self.assertEqual(
            [(c['rent'], c['area'], c['rooms'], c['place'], c['traits']) for c in live],
            [
                (860, 48, 2, 'Musterweg 1, Darmstadt', []),
                (880, 65, 2, 'Beispielstraße 2, Darmstadt, Hessen -', ['Befristet']),
            ],
        )
        self.assertTrue(all(c['imageSource'].startswith('https://img.wg-gesucht.de/') for c in live))
        # The live layout of 25.11.2026: size without its class, each part of the address line behind an icon.
        live = portals.wg_parse(fixture('wg-gesucht', 'list-2026-11-25.html'))
        self.assertEqual(
            [(c['rent'], c['area'], c['rooms'], c['place'], c['availableFrom'], c['traits']) for c in live],
            [
                (840, 30, 1, 'Musterweg 1, Darmstadt, Johannesviertel', '2026-11-25', []),
                (814, 19, 1, 'Beispielstraße 2, Darmstadt', '2026-11-25', ['Befristet']),
                (850, 40, 2, 'Musterweg 3, Darmstadt, Johannesviertel', '2026-11-25', []),
                (900, 53, 2, 'Beispielstraße, Darmstadt', '2026-12-01', ['Befristet']),
            ],
        )
        detail = portals.wg_detail(WG_DETAIL)
        self.assertEqual((detail['rent'], detail['coldRent'], detail['traits']), (1300, 1100, ['WBS']))
        self.assertNotIn('ads()', detail['text'])

    def test_bauverein_whole_stock(self):
        cards = portals.bauverein_parse(BAUVEREIN_MARKERS)
        self.assertEqual(
            [c['title'] for c in cards], ['Charmante 2-Zimmer-Wohnung', '3-Zimmer in Mühltal']
        )  # no garage
        self.assertTrue(cards[0]['url'].endswith('#/profile/845981__325-103-M/20068820'))
        self.assertIsNone(cards[1]['url'])  # no picture: the reference number is asked for separately
        self.assertEqual(portals.bauverein_identifier(cards[0]['url']), 20068820)

    def test_nhw_cards(self):
        cards = portals.nhw_parse(NHW_PAGE)
        self.assertEqual((cards[0]['rent'], cards[0]['coldRent'], cards[0]['lat']), (1451.9, 1145, 49.864))
        self.assertEqual(cards[1]['traits'], ['WBS'])  # "sucht Mieter" is a landlord offer
        self.assertEqual(portals.nhw_parse('<div class="immo--list"></div>'), [])
        with self.assertRaises(Unreadable):
            portals.nhw_parse('<html>Wartungsarbeiten</html>')

    def test_a_field_the_portal_misses_comes_from_the_card_text(self):
        # Kleinanzeigen renamed its price class: the cold rent comes from the text, the rest stays as read.
        renamed = re.sub(r'class="[^"]*(?:price|text-title3)[^"]*"', 'class="renamed"', KLEINANZEIGEN_PAGE)
        with self.assertLogs('suchalarm', 'WARNING') as logs:
            card = portals.kleinanzeigen_parse(renamed)[0]
        self.assertEqual((card['coldRent'], card['area'], card['fromText']), (1050, 62.5, ['coldRent']))
        self.assertIn(
            'Kleinanzeigen: Felder aus dem Kartentext ergänzt (Layout geändert?): coldRent 2×', logs.output[0]
        )
        self.assertIsNone(portals.own_reading(card)['coldRent'])
        # ohne-makler: price and size without their markup.
        renamed = re.sub(r'title="(?:Wohnfläche|Zimmer)"', 'title="renamed"', fixture('ohne-makler', 'list.html'))
        renamed = renamed.replace('block font-semibold', 'block renamed')
        with self.assertLogs('suchalarm', 'WARNING'):
            card = portals.om_parse(renamed)[0]
        self.assertEqual((card['coldRent'], card['area'], card['rooms']), (755, 50, 2))

    def test_the_text_fills_only_empty_fields_the_portal_reads(self):
        pieces = ['950 € warm', '70 m²', '3 Zimmer', '64283 Darmstadt', 'frei ab 01.12.2026']
        cold_portal = {'coldRent': None, 'area': 65, 'rooms': None, 'place': ''}
        with self.assertLogs('suchalarm', 'WARNING'):
            (card,) = portals.common.complete('Test', [(cold_portal, pieces)])
        # A warm rent is no cold rent, a known size stays, no move-in date where the portal reads none.
        self.assertEqual(
            card,
            {'coldRent': None, 'area': 65, 'rooms': 3, 'place': '64283 Darmstadt', 'fromText': ['place', 'rooms']},
        )
        self.assertEqual(portals.common.complete('Test', [({'area': 70}, pieces)]), [{'area': 70}])

    def test_a_field_the_detail_parser_misses_comes_from_the_labelled_page_text(self):
        # Kleinanzeigen renamed its detail list: the labelled values of the page fill in.
        renamed = KLEINANZEIGEN_DETAIL.replace('addetailslist--detail', 'renamed')
        with self.assertLogs('suchalarm', 'WARNING') as logs:
            detail = sources.read_detail('kleinanzeigen-wohnung', portals.kleinanzeigen_detail, renamed)
        self.assertEqual((detail['rent'], detail['area'], detail['rooms']), (1290, 62.5, 2))
        self.assertEqual(detail['fromText'], ['rent', 'area', 'rooms'])
        self.assertIn('Felder aus dem Seitentext ergänzt', logs.output[0])
        # An estimated warm rent stays unknown: only a stated one counts, never Immowelt's guess.
        estimated = '<p>geschätzte monatliche Warmmiete 1.106 €</p>'
        self.assertIsNone(
            sources.read_detail(
                'immowelt', lambda _: {'rent': None, 'coldRent': 750, 'area': 74, 'traits': []}, estimated
            )['rent']
        )
        # A page the parser reads fully is left as it is.
        complete = sources.read_detail('immobilien-de', portals.id_detail, fixture('immobilien-de', 'detail.html'))
        self.assertNotIn('fromText', complete)

    def test_a_text_value_of_the_detail_page_never_replaces_the_cards(self):
        card = Listing.from_card('wg-gesucht', {'url': 'https://example.org/1', 'rent': 900, 'area': None})
        done = card.with_detail({'rent': 2100, 'area': 55, 'traits': [], 'fromText': ['rent', 'area']})
        self.assertEqual((done.rent, done.area), (900, 55))  # the card's rent stays, the empty size is filled
        self.assertEqual(card.with_detail({'rent': 950, 'traits': []}).rent, 950)  # the parser's own value wins

    def test_labelled_values_need_their_value_right_behind_the_label(self):
        facts = portals.common.page_facts
        for pieces, field in (
            (['Warmmiete:', 'Kaution', '2100 €'], 'rent'),
            (['Warmmiete:', 'NK', '150 €'], 'rent'),
            (['Kaltmiete', '9,82 €/m²'], 'coldRent'),
            (['geschätzte monatliche Warmmiete', '1.106 €'], 'rent'),
            (['2', 'Zimmer', '1. OG'], 'rooms'),
        ):
            with self.subTest(pieces=pieces):
                self.assertIsNone(facts(pieces)[field])
        self.assertEqual(facts(['geschätzte Warmmiete 1.106 €', 'Warmmiete', '1.250 €'])['rent'], 1250)

    def test_a_card_price_is_no_deposit_or_running_cost(self):
        facts = portals.common.text_facts
        self.assertEqual(facts(['Kaution 450 €', 'Warmmiete 1.250 €'], warm=True)['rent'], 1250)
        self.assertEqual(facts(['NK 150 €', '900 €'])['coldRent'], 900)

    def test_wg_move_in_and_size_come_from_the_card_not_its_title(self):
        page = fixture('wg-gesucht', 'list-2026-11-25.html').replace(
            'Einzimmerwohnung in Darmstadt </span>', 'Einzimmerwohnung, 99 m² Garten, Besichtigung 15.12.2026 </span>'
        )
        first = portals.wg_parse(page)[0]
        self.assertEqual((first['area'], first['availableFrom']), (30, '2026-11-25'))
        last = portals.wg_parse(page + '<footer>Impressum 01.01.2030</footer>')[-1]
        self.assertEqual(last['availableFrom'], '2026-12-01')

    def test_labelled_values_of_a_page(self):
        facts = portals.common.page_facts(
            ['Kaltmiete', '9,82 €/m²', '540 €', 'Wohnfläche ca.', '55 m²', 'Zimmer:', '2', 'frei ab', '01.12.2026']
        )
        self.assertEqual(facts, {'rent': None, 'coldRent': 540, 'area': 55, 'rooms': 2, 'availableFrom': '2026-12-01'})
        self.assertIsNone(portals.common.page_facts(['2 Zimmer', '55 m²'])['rooms'])  # no label, no guess
        self.assertIsNone(portals.common.page_facts(['geschätzte Warmmiete', '900 €'])['rent'])

    def test_a_label_before_the_card_price_names_its_kind(self):
        facts = portals.common.text_facts
        self.assertEqual(facts(['Kaltmiete', '795 €', 'Warmmiete', '1.106 €'])['coldRent'], 795)
        self.assertEqual(
            (facts(['Warmmiete', '480 €'])['rent'], facts(['Warmmiete', '480 €'])['coldRent']), (480, None)
        )
        self.assertEqual(facts(['950 € warm'])['rent'], 950)
        self.assertEqual(facts(['950 €'], warm=True)['rent'], 950)

    def test_text_pieces_of_markup_and_data(self):
        self.assertEqual(
            portals.common.html_pieces('<p>840 &euro;<span>30 m²</span></p><script>x = "9 m²"</script> <b> </b>'),
            ['840 €', '30 m²'],
        )
        self.assertEqual(
            portals.common.json_pieces({'facts': [{'value': ' 65  m² '}, {'value': 3}], 'city': 'Darmstadt'}),
            ['65 m²', 'Darmstadt'],
        )

    def test_renamed_card_markup_falls_back_to_links_and_text(self):
        cards = portals.kleinanzeigen_parse(without_markup(KLEINANZEIGEN_PAGE))
        self.assertEqual(
            [c['url'] for c in cards],
            [
                'https://www.kleinanzeigen.de/s-anzeige/helle-2-zimmer/3515855658-203-7965',
                'https://www.kleinanzeigen.de/s-anzeige/tauschwohnung/3520717913-203-7963',
            ],
        )
        first = cards[0]
        self.assertEqual(
            (first['title'], first['place'], first['coldRent'], first['area'], first['rooms']),
            ('Helle 2-Zimmer & Balkon', '14480 Potsdam', 1050, 62.5, 2),
        )
        self.assertEqual(cards[1]['traits'], ['Tauschwohnung'])

        page = without_markup(WG_LIST) + '<a href="/wohnungen-in-Darmstadt.23.2.1.1.html">Seite 2</a>'
        cards = portals.wg_parse(page)
        self.assertEqual(
            [(c['rent'], c['coldRent'], c['area'], c['rooms'], c['availableFrom']) for c in cards],
            # the shortened second card names its rooms only in an attribute, the live page also in its text
            [(1300, None, 82, 3, '2026-10-01'), (800, None, 30, None, '2026-10-01')],
        )
        self.assertEqual(cards[0]['imageSource'], 'https://img.wg-gesucht.de/media/up/a.small.jpg')

        cards = portals.nhw_parse(without_markup(NHW_PAGE))
        self.assertEqual(cards[0]['url'], 'https://www.nhw.de/zuhause-finden/immobilie/5000-S2133-001-102')
        self.assertEqual(cards[1]['title'], 'Single-Apartment sucht Mieter')  # a landlord's offer stays

    def test_fallback_keeps_one_card_per_offer(self):
        html = (
            '<ul><li><a href="/expose/a"><img src="https://mms.immowelt.de/a.jpg"></a><h3>Altbau</h3>'
            '<p>950 € Warmmiete · 70 m² · 3 Zimmer</p><a href="/expose/a">Details</a></li>'
            '<li><h3>Neubau</h3><p>1.200 €</p><a href="https://www.immowelt.de/expose/b?ref=x">mehr</a></li></ul>'
        )
        first, second = portals.fallback_cards(
            html, r'^(?:https://www\.immowelt\.de)?/expose/[\w-]+$', 'https://www.immowelt.de'
        )
        self.assertEqual(
            (first['url'], first['title'], first['rent'], first['coldRent'], first['area'], first['rooms']),
            ('https://www.immowelt.de/expose/a', 'Altbau', 950, None, 70, 3),
        )
        self.assertEqual(first['imageSource'], 'https://mms.immowelt.de/a.jpg')
        self.assertEqual(
            (second['url'], second['title'], second['coldRent']), ('https://www.immowelt.de/expose/b', 'Neubau', 1200)
        )


def fixture(portal, name):
    return (Path(__file__).parent / 'fixtures' / portal / name).read_text()


def without_markup(html):
    """The page after a redesign: every class, id and test hook renamed away."""
    hooks = r'class|id|data-testid|data-adid|data-itemuid|data-filtertype|data-filtervalue'
    return re.sub(rf'\s(?:{hooks})="[^"]*"', '', html)


class TempData(TempDataTest):
    ENV: ClassVar[dict[str, str]] = {}

    def stored_search(self, **changes):
        values = search(**changes)
        with store.db() as conn:
            cursor = conn.execute(
                'INSERT INTO searches(query,max_price,excluded,sources,radius,filters,kind) VALUES (?,?,?,?,?,?,?)',
                (values['query'], values['max_price'], values['excluded'], json.dumps(values['sources']),
                 values['radius'], json.dumps(values['filters']), 'wohnung'),
            )  # fmt: skip
        return store.search(cursor.lastrowid)


class PlaceTests(TempData):
    def test_whole_stock_is_split_by_place_and_radius(self):
        stock = [
            Listing.from_card('bauverein', c | {'url': c['url'] or 'u'})
            for c in portals.bauverein_parse(BAUVEREIN_MARKERS)
        ]
        darmstadt = self.stored_search(query='Darmstadt', sources=['bauverein'])
        self.assertEqual([x.title for x in sources.select(stock, darmstadt)], ['Charmante 2-Zimmer-Wohnung'])
        cadence.save_location('osm', 'darmstadt', json.dumps([49.8728, 8.6512, 'Hessen']))
        around = self.stored_search(query='Darmstadt', radius=10, sources=['bauverein'])
        self.assertEqual(len(sources.select(stock, around)), 2)  # Mühltal is 6 km from the centre
        postcode = self.stored_search(query='64367', sources=['bauverein'])
        self.assertEqual([x.place for x in sources.select(stock, postcode)], ['Bruchmühlenweg 8, 64367 Mühltal'])

    def test_a_district_places_a_whole_stock_by_its_outline(self):
        district = self.stored_search(
            query='Darmstadt-Dieburg (Kreis)',
            sources=['nhw', 'immoscout24'],
            filters={
                'min_area': 0, 'min_rooms': 1, 'exclusions': [],
                'place': {'kind': 'district', 'label': 'Darmstadt-Dieburg (Kreis)', 'query': 'Darmstadt-Dieburg'},
            },
        )  # fmt: skip
        dieburg = flat(source='nhw', url='https://nhw/1', place='64807 Dieburg', lat=49.90, lon=8.84)
        kassel = flat(source='nhw', url='https://nhw/2', place='34117 Kassel', lat=51.31, lon=9.49)
        unplaced = flat(source='nhw', url='https://nhw/3', place='Dieburg')
        portal = flat(source='immoscout24', url='https://is24/1', place='64807 Dieburg')
        stock = [dieburg, kassel, unplaced, portal]
        self.assertEqual(sources.select(stock, district), [portal])  # outline not looked up yet: stock stays out
        # ... and the source waits, so an empty stock never becomes the search's starting point.
        self.assertEqual(sources.out_of_area(district, 'nhw'), 'Wartet auf den Umriss des Kreises')
        cadence.save_location('osm-area', 'darmstadt-dieburg', 'null')
        self.assertEqual(sources.out_of_area(district, 'nhw'), 'Kreis auf der Karte nicht gefunden')
        square = {'type': 'Polygon', 'coordinates': [[[8.6, 49.7], [9.0, 49.7], [9.0, 50.0], [8.6, 50.0], [8.6, 49.7]]]}
        cadence.save_location('osm-area', 'darmstadt-dieburg', json.dumps(square))
        self.assertEqual(sources.select(stock, district), [dieburg, portal])
        self.assertTrue(sources.needs_district_area(district))
        self.assertIsNone(sources.out_of_area(district, 'nhw'))  # the outline is known
        self.assertFalse(sources.needs_district_area(dict(district, radius=10)))

    def test_an_older_district_search_takes_its_whole_stock_in_anew(self):
        place = {'kind': 'city', 'label': 'Darmstadt-Dieburg (Kreis)', 'query': 'Darmstadt-Dieburg'}
        district = self.stored_search(query='Darmstadt-Dieburg (Kreis)', sources=['nhw', 'immoscout24'],
                                      filters={'min_area': 0, 'min_rooms': 1, 'exclusions': [], 'place': place})  # fmt: skip
        town = self.stored_search(query='Darmstadt', sources=['nhw'])
        for search_id in (district['id'], town['id']):
            pages.save_result(store.search(search_id), 'nhw', [], 0, time.time())  # the empty first result
        pages.save_result(district, 'immoscout24', [], 0, time.time())
        with store.db() as conn:
            conn.execute(f'PRAGMA wohnung.user_version={len(tables.MIGRATIONS) - 1}')
        store.init()
        with store.db() as conn:
            self.assertFalse(status.started(conn, district['id'], 'nhw'))  # starts over with its stock
            self.assertTrue(status.started(conn, district['id'], 'immoscout24'))
            self.assertTrue(status.started(conn, town['id'], 'nhw'))

    def test_a_place_a_portal_does_not_know_rests_the_source(self):
        flat_search = self.stored_search(query='Darmstadt-Dieburg', sources=['immowelt', 'kleinanzeigen-wohnung'])
        for source, key in (('immowelt', 'immowelt'), ('kleinanzeigen-wohnung', 'kleinanzeigen')):
            with self.subTest(source=source):
                self.assertIsNone(sources.out_of_area(flat_search, source))
                cadence.save_location(key, 'darmstadt-dieburg', sources.UNKNOWN_PLACE)
                self.assertEqual(sources.out_of_area(flat_search, source), 'Kennt diesen Ort nicht')

    def test_a_radius_search_without_a_position_goes_by_the_town(self):
        """Distance only where the centre and the flat's spot are known; else the town decides, so a landlord's
        whole stock never passes for want of a position (live NHW stock, 04.11.2026)."""

        def stock(source):
            return [
                flat(source=source, place='Darmstadt, Berliner Allee 16', lat=None, lon=None),
                flat(source=source, place='Kassel, Bunsenstraße 9', lat=51.3286, lon=9.5023),
                flat(source=source, place='Bad Wildungen, Sudetenstraße 19', lat=None, lon=None),
                flat(source=source, place='Pfungstadt, Moselstraße 20', lat=49.7976, lon=8.6154),
            ]

        def towns(source):
            around = self.stored_search(query='Darmstadt', radius=10, sources=[source])
            return [x.place.split(',')[0] for x in sources.select(stock(source), around)]

        for source in ('nhw', 'bauverein'):  # before the search's centre is looked up only the town counts
            self.assertEqual(towns(source), ['Darmstadt'], source)
        cadence.save_location('osm', 'darmstadt', json.dumps([49.8728, 8.6512, 'Hessen']))
        for source in ('nhw', 'bauverein'):
            self.assertEqual(towns(source), ['Darmstadt', 'Pfungstadt'], source)

    def test_a_postcode_search_keeps_the_regional_portals_flats_in_the_postcodes_town(self):
        centre, place = (49.8728, 8.6512), {'kind': 'plz', 'label': '64283 Darmstadt', 'query': '64283'}
        cadence.save_location('osm', '64283', json.dumps([*centre, 'Hessen']))
        postcode = self.stored_search(query='64283', sources=['nhw'], filters={**search()['filters'], 'place': place})
        stock = [
            flat(
                source='nhw', url='https://nhw.example/1', place='Darmstadt, Musterweg 3', lat=centre[0], lon=centre[1]
            ),
            flat(source='nhw', url='https://nhw.example/2', place='Griesheim, Musterweg 3', lat=49.86, lon=8.56),
        ]
        kept = sources.select(stock, postcode)
        self.assertEqual([x.place for x in kept], ['Darmstadt, Musterweg 3'])
        self.assertEqual(match(kept[0], profile(postcode), centre)[0], 'matched')

    def test_place_lookups_are_kept(self):
        answer = [{'lat': '49.87', 'lon': '8.65', 'address': {'state': 'Hessen'}}]
        with patch.object(sources.http, 'get_json', new=AsyncMock(return_value=answer)) as get:
            self.assertEqual(asyncio.run(sources.locate('Darmstadt')), (49.87, 8.65, 'Hessen'))
            self.assertEqual(asyncio.run(sources.locate(' darmstadt ')), (49.87, 8.65, 'Hessen'))
        self.assertEqual(get.await_count, 1)


class PageTests(TempData):
    def test_further_pages_reach_each_paged_portal(self):
        from contextlib import asynccontextmanager

        search = self.stored_search(query='Darmstadt')
        cadence.save_location('kleinanzeigen', 'darmstadt', '4868')
        cadence.save_location('immoscout24', 'darmstadt', '/de/hessen/darmstadt')
        cadence.save_location('wg-gesucht', 'darmstadt', '["Darmstadt", 23]')
        cadence.save_location('ohne-makler', 'darmstadt', '/immobilien/wohnung-mieten/hessen/darmstadt/')
        cadence.save_location('immobilien-de', 'darmstadt', 'darmstadt')

        @asynccontextmanager
        async def browser_page(hosts):
            yield object()  # the Playwright page

        visited = []

        async def load_page(page, source, url, *args, **kwargs):
            visited.append(url)
            return {'rows': [], 'html': '', 'text': '', 'total': 0}

        async def get_html(source, url, follow=False):
            visited.append(url)
            return 'keine Angebote'

        async def get_json(source, url, *args, **kwargs):
            visited.append(url)
            return {}

        with (
            patch.object(sources.browser, 'browser_page', browser_page),
            patch.object(sources.browser, 'load_page', load_page),
            patch.object(sources.http, 'get_html', get_html),
            patch.object(sources.http, 'get_json', get_json),
            patch.object(sources.portals, 'immoscout_parse', return_value=[]),
            patch.object(sources.portals, 'om_parse', return_value=[]),
            patch.object(sources.portals, 'id_parse', return_value=[]),
        ):
            for source in sources.PAGED:
                asyncio.run(sources.more(source, search, 2))
        self.assertIn('pagenumber=2&pagesize=100', visited[0])
        self.assertIn('/seite:2/', visited[1])
        self.assertIn('.1+2.1.1.html', visited[2])  # WG-Gesucht counts from 0
        self.assertTrue(all(url.endswith('&page=2') for url in visited[3:]), visited[3:])


class AreaTests(TempData):
    def test_regional_portals_rest_outside_their_area_without_a_request(self):
        postcode = self.stored_search(
            query='64283', filters={'place': {'kind': 'plz', 'label': '64283', 'query': '64283'}}
        )
        potsdam = self.stored_search(query='Potsdam')
        self.assertEqual(
            sources.out_of_area(postcode, 'wg-gesucht'), 'Sucht nur nach Ortsnamen, nicht nach Postleitzahl'
        )
        self.assertIsNone(sources.out_of_area(potsdam, 'wg-gesucht'))  # not looked up yet: asked
        cadence.save_location('wg-gesucht', 'potsdam', sources.UNKNOWN_PLACE)
        self.assertEqual(sources.out_of_area(potsdam, 'wg-gesucht'), 'Kennt diesen Ort nicht')
        self.assertIsNone(sources.out_of_area(potsdam, 'nhw'))  # place unknown yet: asked as before
        cadence.save_location('osm', 'potsdam', json.dumps([52.39, 13.06, 'Brandenburg']))
        self.assertEqual(sources.out_of_area(potsdam, 'nhw'), 'Nur in Hessen')
        self.assertEqual(sources.out_of_area(potsdam, 'bauverein'), 'Nur Darmstadt und Umgebung')
        mainz = self.stored_search(query='Mainz', radius=15)
        cadence.save_location('osm', 'mainz', json.dumps([50.0, 8.27, 'Rheinland-Pfalz']))
        self.assertIsNone(sources.out_of_area(mainz, 'nhw'))  # Wiesbaden lies within 15 km
        darmstadt = self.stored_search(query='Darmstadt')
        cadence.save_location('osm', 'darmstadt', json.dumps([49.87, 8.65, 'Hessen']))
        self.assertIsNone(sources.out_of_area(darmstadt, 'bauverein'))
        self.assertIsNone(sources.out_of_area(darmstadt, 'wg-gesucht'))

    def test_a_resting_search_never_stands_in_for_the_shared_stock(self):
        from suchalarm import scheduler

        cadence.save_location('osm', 'potsdam', json.dumps([52.39, 13.06, 'Brandenburg']))
        cadence.save_location('osm', 'darmstadt', json.dumps([49.87, 8.65, 'Hessen']))
        potsdam = self.stored_search(query='Potsdam', sources=['nhw'])
        darmstadt = self.stored_search(query='Darmstadt', sources=['nhw'])
        self.assertNotEqual(cadence.query_key('nhw', potsdam), cadence.query_key('nhw', darmstadt))
        jobs = []
        searches = [potsdam, darmstadt]
        for _ in range(2):
            job, _ = scheduler.plan(searches, False)
            jobs.append([s['id'] for s in job['searches']])
            scheduler.finish(job)
        self.assertIn([darmstadt['id']], jobs)  # Darmstadt has a job of its own

    def test_a_resting_portal_is_not_disturbed(self):
        potsdam = self.stored_search(query='Potsdam', sources=['wg-gesucht'])
        cadence.save_location('wg-gesucht', 'potsdam', sources.UNKNOWN_PLACE)
        fetch = AsyncMock()
        with patch.object(flats.sources, 'fetch', new=fetch):
            done = asyncio.run(worker.check(potsdam))
        fetch.assert_not_called()
        self.assertEqual(done, {'wg-gesucht'})
        with store.db() as conn:
            status = dict(conn.execute('SELECT error, note, count FROM source_status').fetchone())
        self.assertEqual(status, {'error': None, 'note': 'Kennt diesen Ort nicht', 'count': 0})


class WgLookupTests(TempData):
    def setUp(self):
        super().setUp()
        self.visited = []

    async def get_html(self, source, url, follow=False):
        self.visited.append((url, follow))
        return 'keine Angebote'

    def fetch(self, search, answer):
        with (
            patch.object(sources.http, 'get_json', new=AsyncMock(side_effect=answer)) as get_json,
            patch.object(sources.http, 'get_html', self.get_html),
        ):
            for _ in range(2):
                try:
                    asyncio.run(sources.cards('wg-gesucht', search))
                except RuntimeError as exc:
                    self.visited.append(str(exc))
        return get_json

    def test_a_town_is_looked_up_once_and_its_list_follows_in_the_same_fetch(self):
        frankfurt = self.stored_search(query='Frankfurt am Main', sources=['wg-gesucht'])
        get_json = self.fetch(frankfurt, [WG_FRANKFURT])
        self.assertEqual(get_json.await_count, 1)
        self.assertEqual(cadence.location('wg-gesucht', 'frankfurt am main'), '["Frankfurt-am-Main", 41]')
        page = 'https://www.wg-gesucht.de/wohnungen-in-Frankfurt-am-Main.41.1+2.1.0.html?rMax=1500&rmMin=1&limit=100'
        self.assertEqual(self.visited, [(page, True), (page, False)])

    def test_an_unknown_town_is_asked_once_and_then_rests(self):
        unknown = self.stored_search(query='Xyzqwv', sources=['wg-gesucht'])
        get_json = self.fetch(unknown, [sources.http.NotFound('Anbieter antwortet mit HTTP 404.')])
        self.assertEqual(get_json.await_count, 1)
        self.assertEqual(self.visited, ['WG-Gesucht kennt den Ort „Xyzqwv“ nicht.'] * 2)
        self.assertEqual(sources.out_of_area(unknown, 'wg-gesucht'), 'Kennt diesen Ort nicht')


class ImmoweltLookupTests(TempData):
    def test_place_is_resolved_once_and_cached(self):
        darmstadt = self.stored_search(query='Darmstadt', sources=['immowelt'])
        resolved = 'https://www.immowelt.de/suche/mieten/wohnung/hessen/darmstadt-64283/ad08de2508'
        visited = []

        async def get_html(source, url, follow=False):
            visited.append((source, url, follow))
            return 'html'

        with (
            patch.object(sources.http, 'redirect_url', new=AsyncMock(return_value=resolved)) as redirect_url,
            patch.object(sources.http, 'get_html', new=get_html),
            patch.object(portals, 'immowelt_parse', return_value=([], 0)),
        ):
            asyncio.run(sources.cards('immowelt', darmstadt))
            asyncio.run(sources.cards('immowelt', darmstadt))
        self.assertEqual(redirect_url.await_count, 1)
        self.assertEqual(
            cadence.location('immowelt', 'darmstadt'), '/suche/mieten/wohnung/hessen/darmstadt-64283/ad08de2508'
        )
        self.assertEqual(visited, [('immowelt', resolved, True), ('immowelt', resolved, False)])

    def test_unknown_place_caches_empty_and_rests_source(self):
        unknown = self.stored_search(query='Darmstadt-Dieburg', sources=['immowelt'])
        with patch.object(
            sources.http,
            'redirect_url',
            new=AsyncMock(side_effect=sources.http.NotFound('Anbieter antwortet mit HTTP 410.')),
        ) as redirect_url:
            with self.assertRaisesRegex(RuntimeError, 'Immowelt kennt den Ort „Darmstadt-Dieburg“ nicht'):
                asyncio.run(sources.cards('immowelt', unknown))
            with self.assertRaisesRegex(RuntimeError, 'Immowelt kennt den Ort „Darmstadt-Dieburg“ nicht'):
                asyncio.run(sources.cards('immowelt', unknown))
        self.assertEqual(redirect_url.await_count, 1)
        self.assertEqual(sources.out_of_area(unknown, 'immowelt'), 'Kennt diesen Ort nicht')


class ListedPlaceTests(TempData):
    """ohne-makler.net and immobilien.de find a town once through their place search."""

    def setUp(self):
        super().setUp()
        self.visited = []

    async def get_html(self, source, url, follow=False):
        self.visited.append((url, follow))
        if 'page=2' in url:
            raise sources.http.NotFound('Anbieter antwortet mit HTTP 404.')
        return '<script type="application/ld+json">{}</script>Keine Ergebnisse für Deine Suche'

    def cards(self, source, search, answers, page=1):
        with (
            patch.object(sources.http, 'get_json', new=AsyncMock(side_effect=answers)) as get_json,
            patch.object(sources.http, 'get_html', self.get_html),
            patch.object(sources, 'locate', new=AsyncMock(return_value=(49.87, 8.65, 'Hessen'))),
        ):
            try:
                return asyncio.run(sources.cards(source, search, page))[0], get_json
            except RuntimeError as exc:
                return str(exc), get_json

    def test_ohne_makler_builds_the_towns_path_once(self):
        darmstadt = self.stored_search(query='Darmstadt', sources=['ohne-makler'])
        answer = [{'model': 'CITY', 'id': 18150, 'name': 'Darmstadt'}]
        with patch.object(portals, 'om_parse', return_value=[]):
            _, get_json = self.cards('ohne-makler', darmstadt, [answer])
            self.cards('ohne-makler', darmstadt, [])
        self.assertEqual(get_json.await_count, 1)
        page = 'https://www.ohne-makler.net/immobilien/wohnung-mieten/hessen/darmstadt/?sort=date_desc&price_max=1500&radius=0'
        self.assertEqual(self.visited, [(page, True), (page, False)])

    def test_an_unknown_town_rests(self):
        unknown = self.stored_search(query='Xyzqwv', sources=['ohne-makler', 'immobilien-de'])
        self.assertEqual(self.cards('ohne-makler', unknown, [[]])[0], 'ohne-makler.net kennt den Ort „Xyzqwv“ nicht.')
        self.assertEqual(
            self.cards('immobilien-de', unknown, [{'cities': []}])[0], 'immobilien.de kennt den Ort „Xyzqwv“ nicht.'
        )
        self.assertEqual(sources.out_of_area(unknown, 'ohne-makler'), 'Kennt diesen Ort nicht')
        self.assertEqual(sources.out_of_area(unknown, 'immobilien-de'), 'Kennt diesen Ort nicht')

    def test_immobilien_de_finds_a_postcodes_town(self):
        place = {'query': '64283', 'label': '64283 Darmstadt', 'kind': 'plz'}
        filters = {'min_area': 0, 'min_rooms': 1, 'exclusions': [], 'place': place}
        postcode = self.stored_search(query='64283', filters=filters, sources=['immobilien-de'])
        town = {'cities': [{'name': 'Darmstadt', 'slugToken': 'darmstadt'}]}
        cards, get_json = self.cards(
            'immobilien-de', postcode, [{'zips': [{'zip': '64283', 'city': 'Darmstadt'}]}, town]
        )
        self.assertEqual((cards, get_json.await_count), ([], 2))
        self.assertEqual(
            self.visited,
            [('https://www.immobilien.de/mieten/wohnung/darmstadt/?sort=newest&preis_bis=1500&zimmer_von=1', True)],
        )
        self.assertEqual(self.cards('immobilien-de', postcode, [], page=2)[0], [])  # past the last page


class BauvereinTests(TempData):
    def test_a_fetch_that_waits_for_a_reference_continues_where_it_stopped(self):
        answers = []

        async def get_json(source, url, headers=None, data=None, follow=False):
            answers.append(url.rsplit('/', 1)[-1])
            if url.endswith('get-marker'):
                return BAUVEREIN_MARKERS
            if len(answers) == 2:
                raise cadence.Deferred(time.time() + 200, continuation=True)  # the next slot comes later
            return {
                'openimmo': {'anbieter': [{'immobilie': [{'verwaltung_techn': {'objektnr_extern': '607-8275-M'}}]}]}
            }

        with patch.object(sources.http, 'get_json', new=get_json):
            with self.assertRaises(cadence.Deferred):
                asyncio.run(sources._bauverein())
            cards = asyncio.run(sources._bauverein())
            asyncio.run(sources._bauverein())
        self.assertEqual(answers, ['get-marker', 'object-details', 'object-details'])  # no second stock request
        self.assertTrue(cards[1]['url'].endswith('#/profile/845981__607-8275-M/20078298'))


class BauvereinDetailTests(unittest.TestCase):
    def rent(self, **prices):
        offer = {'preise': {'nettokaltmiete': '700', **prices}}
        return portals.bauverein_detail({'openimmo': {'anbieter': [{'immobilie': [offer]}]}})['rent']

    def test_warm_rent_adds_heating_to_the_total(self):
        self.assertEqual(self.rent(warmmiete='990', gesamtmiete='850', heizkosten='90'), 990)
        self.assertEqual(self.rent(gesamtmiete='850', heizkosten='90'), 940)
        self.assertEqual(self.rent(gesamtmiete='850', heizkosten='90', heizkosten_enthalten=True), 850)
        self.assertIsNone(self.rent(gesamtmiete='850'))  # heating unknown: estimated from the cold rent instead
        self.assertIsNone(self.rent())


class UnreadTests(TempData):
    """The portals' own counts (live 04.11.2026) tell how many cards a page should hold; what the parser
    misses shows beside the source's result."""

    def test_each_portal_names_its_count(self):
        self.assertEqual(portals.immoscout_total({'totalResults': 153, 'resultListItems': []}), 153)
        self.assertIsNone(portals.immoscout_total({'resultListItems': []}))
        self.assertEqual(portals.kleinanzeigen_total('Mietwohnung 1 - 100 von 1.108 Mietwohnungen in Darmstadt'), 1108)
        self.assertIsNone(portals.kleinanzeigen_total('Leider keine Ergebnisse'))
        self.assertEqual(
            portals.wg_total('<h2 class="mb10">\n 53 Einzimmerwohnungen, Wohnungen | 221 Angebote</h2>'), 53
        )
        self.assertEqual(portals.wg_total('<h2 class="mb10">\n 0 Angebote in allen Kategorien in Darmstadt</h2>'), 0)
        self.assertEqual(portals.om_total(fixture('ohne-makler', 'list.html')), 2)
        self.assertEqual(portals.id_total('<h1>Wohnung mieten in Darmstadt: 6 aktuelle Angebote</h1>'), 6)
        self.assertIsNone(portals.id_total(fixture('immobilien-de', 'list.html')))

    def test_a_page_should_hold_a_full_page_or_the_rest(self):
        self.assertEqual(sources.unread('immoscout24', 1, 99, 153), 1)  # 100 on page one
        self.assertEqual(sources.unread('immoscout24', 2, 53, 153), 0)  # the rest on page two
        self.assertEqual(sources.unread('ohne-makler', 1, 9, 10), 1)
        self.assertEqual(sources.unread('wg-gesucht', 2, 0, 53), 0)  # past the end nothing is due
        self.assertIsNone(sources.unread('immoscout24', 1, 5, None))  # no count: no judgement
        self.assertIsNone(sources.unread('nhw', 1, 5, 7))  # a landlord's whole stock has no page size

    def test_the_source_shows_what_it_could_not_read_until_a_clean_result(self):
        flat_search = self.stored_search()
        found = [
            Listing.from_card('immoscout24', {'url': f'https://www.immobilienscout24.de/expose/{n}'}) for n in range(3)
        ]

        def check(unread):
            with patch.object(
                flats.sources, 'fetch', new=AsyncMock(return_value=(found, {'listed': 3, 'unread': unread}))
            ):
                asyncio.run(worker.check(flat_search))
            with store.db() as conn:
                return status.of(conn, flat_search['id'], 'immoscout24')['unread']

        self.assertEqual(check(1), 1)
        self.assertEqual(check(0), 0)
        self.assertIsNone(check(None))
        with store.db() as conn:  # a stock page adds what it missed
            pages.more_unread(conn, flat_search['id'], 'immoscout24', 2)
            self.assertEqual(status.of(conn, flat_search['id'], 'immoscout24')['unread'], 2)


class FieldWarningTests(TempData):
    def test_normal_portal_fixtures_have_no_field_warning(self):
        cards = {
            'immoscout24': portals.immoscout_parse(IMMOSCOUT_PAGE),
            'kleinanzeigen-wohnung': portals.kleinanzeigen_parse(KLEINANZEIGEN_PAGE),
            'wg-gesucht': portals.wg_parse(WG_LIST) + portals.wg_parse(fixture('wg-gesucht', 'list-2026-11.html')),
            'immowelt': portals.immowelt_cards(json.loads(fixture('immowelt', 'list.json'))),
            'ohne-makler': portals.om_parse(fixture('ohne-makler', 'list.html')),
            'immobilien-de': portals.id_parse(fixture('immobilien-de', 'list.html')),
            'bauverein': portals.bauverein_parse(BAUVEREIN_MARKERS),
            'nhw': portals.nhw_parse(NHW_PAGE),
        }
        self.assertEqual(cards.keys(), sources.LISTS.keys())
        self.assertEqual(cards.keys(), sources.CARD_FIELDS.keys())
        for source, found in cards.items():
            with self.subTest(source=source):
                listings = [Listing.from_card(source, card) for card in found]
                for listing in listings:
                    for field in sources.CARD_FIELDS[source]:
                        self.assertNotIn(getattr(listing, field), (None, ''), (listing.title, field))
                self.assertIsNone(sources.field_warning(source, listings * 5))

    def test_field_warning_needs_ten_cards_and_ninety_percent_missing(self):
        complete = flat(source='wg-gesucht')
        missing = replace(complete, rooms=None)
        for listings, extent in (
            ([], None),
            ([missing] * 9, None),  # five private ads saying only "VB" are no layout change
            ([missing] * 10, 'allen'),
            ([missing] * 17 + [complete] * 3, None),
            ([missing] * 18 + [complete] * 2, 'fast allen'),
        ):
            with self.subTest(cards=len(listings), extent=extent):
                warning = sources.field_warning('wg-gesucht', listings)
                expected = f'Seitenaufbau geändert? Zimmer fehlen bei {extent} Inseraten' if extent else None
                self.assertEqual(warning, expected)

    def test_kleinanzeigen_cards_saying_only_vb_warn_from_ten_cards(self):
        def page(count):
            return (
                '<main id="srchrslt-content"><ul>'
                + ''.join(
                    f'<article class="aditem" data-adid="35207179{n:02}" data-href="/s-anzeige/wohnung/35207179{n:02}-203-7963">'
                    f'<h3><a>Wohnung {n}</a></h3><p class="price">VB</p></article>'
                    for n in range(count)
                )
                + '</ul></main>'
            )

        for count, expected in ((9, None), (10, 'Seitenaufbau geändert? Kaltmieten fehlen bei allen Inseraten')):
            with self.subTest(cards=count):
                listings = [
                    Listing.from_card('kleinanzeigen-wohnung', c) for c in portals.kleinanzeigen_parse(page(count))
                ]
                self.assertEqual(len(listings), count)
                self.assertTrue(all(listing.cold_rent in (None, '') for listing in listings))
                self.assertEqual(sources.field_warning('kleinanzeigen-wohnung', listings), expected)

    def test_wg_layout_warning_keeps_hits_and_clears_on_a_clean_result(self):
        normal = fixture('wg-gesucht', 'list-2026-11.html')
        normal = ''.join(
            normal.replace('14314991', str(15000000 + 2 * n)).replace('14311839', str(15000001 + 2 * n))
            for n in range(5)
        )
        changed = re.sub(r'\btitle="[^"]*-Zimmer-[^"]*·[^"]*"', 'data-details="unknown"', normal)
        changed = changed.replace('top-image-card', 'unknown-image')
        broken = portals.wg_parse(changed)
        self.assertEqual(len(broken), 10)
        # The rooms come from the card's text ("2-Zimmer-Wohnung"); the warning still names what the layout lost.
        self.assertTrue(all(card['rooms'] == 2 and not card['place'] and not card['imageSource'] for card in broken))
        flat_search = self.stored_search(sources=['wg-gesucht'])

        def check(cards):
            with patch.object(sources, 'cards', new=AsyncMock(return_value=(cards, len(cards)))):
                result = asyncio.run(sources._page('wg-gesucht', flat_search))
            with patch.object(sources, 'fetch', new=AsyncMock(return_value=result)):
                asyncio.run(worker.check(flat_search))
            with store.db() as conn:
                return status.of(conn, flat_search['id'], 'wg-gesucht')

        shown = check(broken)
        self.assertEqual(shown['warning'], 'Seitenaufbau geändert? Zimmer, Ortsangaben fehlen bei allen Inseraten')
        self.assertIsNone(shown['error'])
        self.assertEqual((shown['count'], shown['failures'], shown['unread']), (10, 0, 0))
        self.assertEqual(len(catalog.listings(flat_search)), 10)
        self.assertIsNone(check(portals.wg_parse(normal))['warning'])

    def test_further_page_warning_lasts_until_the_next_regular_result(self):
        flat_search = self.stored_search()
        listings = [replace(LISTING, place='Darmstadt', url=f'{LISTING.url}{n}') for n in range(100)]
        pages.save_result(flat_search, 'immoscout24', listings, len(listings), time.time())
        warning = 'Seitenaufbau geändert? Zimmer fehlen bei allen Inseraten'
        with patch.object(
            sources, 'more', new=AsyncMock(return_value=([], {'listed': 5, 'unread': 0, 'warning': warning}))
        ):
            asyncio.run(pages.more_step())
        with store.db() as conn:
            self.assertEqual(status.of(conn, flat_search['id'], 'immoscout24')['warning'], warning)
            pages.more_unread(conn, flat_search['id'], 'immoscout24', 0)
            self.assertEqual(status.of(conn, flat_search['id'], 'immoscout24')['warning'], warning)
        pages.save_result(flat_search, 'immoscout24', listings[:5], 5, time.time())
        with store.db() as conn:
            self.assertIsNone(status.of(conn, flat_search['id'], 'immoscout24')['warning'])

    def test_field_warning_checks_the_page_before_local_place_filters(self):
        flat_search = self.stored_search()
        cards = [
            dict(
                url=f'https://www.immobilienscout24.de/expose/{n}',
                coldRent=900,
                area=60,
                place='Darmstadt' if n < 5 else 'Frankfurt',
                rooms=None if n < 5 else 2,
            )
            for n in range(10)
        ]
        with patch.object(sources, 'cards', new=AsyncMock(return_value=(cards, len(cards)))):
            found, counts = asyncio.run(sources.fetch('immoscout24', flat_search))
        self.assertEqual(len(found), 5)
        self.assertTrue(all(listing.rooms is None for listing in found))
        self.assertEqual(counts['listed'], 10)
        self.assertIsNone(counts['warning'])

    def test_existing_source_status_gets_warning_column(self):
        flat_search = self.stored_search()
        pages.save_result(flat_search, 'immoscout24', [], 0, time.time())
        with store.db() as conn:
            conn.execute('ALTER TABLE source_status DROP COLUMN warning')
            conn.execute(f'PRAGMA user_version={migrations.MIGRATIONS.index(migrations._add_status_warning)}')
        store.init()
        store.init()  # migrations also remain safe on the next startup
        with store.db() as conn:
            shown = status.of(conn, flat_search['id'], 'immoscout24')
        self.assertIsNone(shown['warning'])
        self.assertEqual((shown['count'], shown['started']), (0, 1))


class ConnectionTests(TempData):
    def test_readers_given_a_connection_use_it(self):
        """A second connection inside an open transaction waits for its write lock (database is locked) and does
        not see what the first one has not committed yet."""
        flat_search = self.stored_search()
        url = 'https://www.immobilienscout24.de/expose/1'
        fits = {'title': 'Wohnung', 'place': 'Darmstadt', 'rent': 900, 'area': 60, 'rooms': 2}
        body = json.dumps({'source': 'immoscout24', 'url': url, **fits})
        with store.db() as conn:
            conn.execute(
                "INSERT INTO listings(search_id,source,url,body,first_seen,last_seen) VALUES (?,'immoscout24',?,?,1,1)",
                (flat_search['id'], url, body),
            )
            self.assertEqual(len(catalog.listings(flat_search, conn)), 1)
            self.assertEqual(len(catalog.listings(flat_search)), 0)  # another connection does not see it yet
            store.queue(conn, flat_search['id'], url, 0, 1)
            self.assertEqual([s['id'] for s, _, _ in outbox.take_pending(conn)], [flat_search['id']])


class WorkerTests(TempData):
    def setUp(self):
        super().setUp()
        # Small pages keep these multi-page scenarios readable; the configured size decides fullness.
        size = patch.dict(sources.PAGE_SIZES, {'immoscout24': pages.FULL_PAGE})
        size.start()
        self.addCleanup(size.stop)

    def card(self, number, **changes):
        return Listing.from_card(
            'immoscout24',
            {'url': f'https://www.immobilienscout24.de/expose/{number}', 'title': f'Wohnung {number}',
             'place': 'Darmstadt', 'coldRent': 900, 'area': 60, 'rooms': 2, **changes},
        )  # fmt: skip

    def run_check(self, found, flat_search):
        with patch.object(flats.sources, 'fetch', new=AsyncMock(return_value=(found, counts(found)))):
            return asyncio.run(worker.check(flat_search))

    def due(self):
        with store.db() as conn:
            return [tuple(r) for r in conn.execute('SELECT page, tries FROM more_pages')]

    def test_wg_starting_stock_with_53_of_100_flats_does_not_plan_page_two(self):
        flat_search = self.stored_search(sources=['wg-gesucht'])
        listings = [replace(self.card(n), source='wg-gesucht') for n in range(53)]
        self.assertEqual(sources.PAGE_SIZES['wg-gesucht'], 100)
        pages.save_result(flat_search, 'wg-gesucht', listings, 53, time.time())
        self.assertEqual(self.due(), [])

    def test_unread_cards_count_towards_a_full_page_on_every_stock_page(self):
        flat_search = self.stored_search(sources=['wg-gesucht'])
        first = [replace(self.card(n), source='wg-gesucht') for n in range(53)]
        pages.save_result(flat_search, 'wg-gesucht', first, 53, time.time(), unread=47)
        self.assertEqual(self.due(), [(2, 0)])
        with patch.object(
            sources,
            'more',
            new=AsyncMock(return_value=([replace(self.card(100), source='wg-gesucht')], {'listed': 1, 'unread': 99})),
        ):
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [(3, 0)])
        with patch.object(sources, 'more', new=AsyncMock(return_value=([], {'listed': 0, 'unread': 53}))):
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [])

    def test_portals_without_page_size_keep_the_full_page_fallback(self):
        flat_search = self.stored_search()
        first = [self.card(n) for n in range(pages.FULL_PAGE)]
        with patch.dict(sources.PAGE_SIZES, {}, clear=True):
            pages.save_result(flat_search, 'immoscout24', first, len(first), time.time())
        self.assertEqual(self.due(), [(2, 0)])

    def test_a_full_page_of_new_flats_is_followed_by_the_next_pages(self):
        flat_search = self.stored_search()
        pages.save_result(
            flat_search, 'immoscout24', [self.card(0)], len([self.card(0)]), time.time()
        )  # the starting stock
        page = lambda start: [self.card(n) for n in range(start, start + pages.FULL_PAGE)]  # noqa: E731
        self.assertEqual(len(pages.save_result(flat_search, 'immoscout24', page(1), len(page(1)), time.time())), 15)
        self.assertEqual(self.due(), [(2, 0)])
        with patch.object(flats.sources, 'more', new=AsyncMock(return_value=(page(100), counts(page(100))))) as more:
            asyncio.run(pages.more_step())
            self.assertEqual(more.await_args.args[2], 2)
            self.assertEqual(self.due(), [(3, 0)])
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [])  # MAX_PAGE read; the second time page 3 held nothing new
        self.assertEqual(len(catalog.listings(flat_search)), 31)
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM listing_details').fetchone()[0], 30)
        pages.save_result(flat_search, 'immoscout24', page(200), len(page(200)), time.time())
        with patch.object(flats.sources, 'more', new=AsyncMock(side_effect=RuntimeError('weg'))):
            asyncio.run(pages.more_step())
            self.assertEqual(self.due(), [(2, 1)])  # one more try
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [])
        pages.save_result(flat_search, 'immoscout24', page(300)[:5], len(page(300)[:5]), time.time())
        self.assertEqual(self.due(), [])  # not a full page

    def test_a_new_search_reads_the_whole_stock_page_by_page(self):
        flat_search = self.stored_search()
        page = lambda start, size=pages.FULL_PAGE: [self.card(n) for n in range(start, start + size)]  # noqa: E731
        self.assertEqual(pages.save_result(flat_search, 'immoscout24', page(0), len(page(0)), time.time()), set())
        self.assertEqual(self.due(), [(2, 0)])
        with patch.object(flats.sources, 'more', new=AsyncMock(return_value=(page(100), counts(page(100))))):
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [(3, 0)])
        new = pages.save_result(
            flat_search, 'immoscout24', [self.card(500), *page(0)], len([self.card(500), *page(0)]), time.time()
        )
        self.assertEqual(new, {'https://www.immobilienscout24.de/expose/500'})
        self.assertEqual(self.due(), [(3, 0)])  # a regular check does not end the reading of the stock
        with patch.object(flats.sources, 'more', new=AsyncMock(return_value=(page(200, 3), counts(page(200, 3))))):
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [])  # the last page was not full
        rows = catalog.listings(flat_search)
        self.assertEqual(len(rows), 34)
        self.assertEqual(sorted(r['url'].rsplit('/', 1)[1] for r in rows if not r['start']), ['500'])
        order = [int(r['url'].rsplit('/', 1)[1]) for r in rows]  # newest first, also across the stock's pages
        self.assertEqual(order, [500, *range(15), *range(100, 115), 200, 201, 202])
        with store.db() as conn:
            pending = [r[0] for r in conn.execute('SELECT url FROM listing_details')]
        self.assertEqual(pending, ['https://www.immobilienscout24.de/expose/500'])  # the stock gets none

    def test_reading_the_stock_stops_at_a_page_without_unseen_flats(self):
        flat_search = self.stored_search()
        first = [self.card(n) for n in range(pages.FULL_PAGE)]
        pages.save_result(flat_search, 'immoscout24', first, len(first), time.time())
        with patch.object(
            flats.sources, 'more', new=AsyncMock(return_value=(first, counts(first)))
        ):  # the portal ignores the page
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [])

    def test_a_page_that_loaded_for_a_replaced_job_is_dropped(self):
        flat_search = self.stored_search()
        pages.save_result(flat_search, 'immoscout24', [self.card(1)], 1, time.time())  # the starting stock
        with store.db() as conn:
            pages.read_stock_again(conn, flat_search['id'], ['immoscout24'])

        async def edited_while_loading(source, search, page):
            with store.db() as conn:  # another limit while page 1 loads: a new job for page 1
                pages.read_stock_again(conn, flat_search['id'], ['immoscout24'])
            return [self.card(2)], {'listed': pages.FULL_PAGE, 'unread': None}

        with patch.object(flats.sources, 'more', new=edited_while_loading):
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [(1, 0)])  # the new job waits
        self.assertEqual([r['url'][-1] for r in catalog.listings(flat_search)], ['1'])  # the old page is dropped

    def test_a_paused_search_reads_no_further_pages_until_it_runs_again(self):
        flat_search = self.stored_search()
        first = [self.card(n) for n in range(pages.FULL_PAGE)]
        pages.save_result(flat_search, 'immoscout24', first, len(first), time.time())
        self.assertEqual(self.due(), [(2, 0)])
        more = AsyncMock(return_value=([], counts([])))
        with patch.object(flats.sources, 'more', new=more):
            with store.db() as conn:
                conn.execute('UPDATE searches SET active=0 WHERE id=?', (flat_search['id'],))
            self.assertIsNone(asyncio.run(pages.more_step()))
            more.assert_not_awaited()
            self.assertEqual(self.due(), [(2, 0)])  # kept for later
            with store.db() as conn:
                conn.execute('UPDATE searches SET active=1 WHERE id=?', (flat_search['id'],))
            asyncio.run(pages.more_step())
            more.assert_awaited_once()

    def test_a_page_is_full_by_what_the_portal_listed_not_what_fits_the_place(self):
        flat_search = self.stored_search()
        here = [self.card(n) for n in range(5)]  # the other ten offers of the page lie elsewhere
        pages.save_result(flat_search, 'immoscout24', here, pages.FULL_PAGE, time.time())
        self.assertEqual(self.due(), [(2, 0)])
        with patch.object(
            flats.sources, 'more', new=AsyncMock(return_value=([], {'listed': pages.FULL_PAGE, 'unread': None}))
        ):
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [(3, 0)])  # a page of only other places says nothing about the end
        pages.save_result(flat_search, 'immoscout24', here[:1], 1, time.time())
        self.assertEqual(self.due(), [(3, 0)])

    def test_a_burst_page_listing_one_flat_twice_still_counts_as_all_new(self):
        flat_search = self.stored_search()
        pages.save_result(flat_search, 'immoscout24', [self.card(0)], 1, time.time())  # the starting stock
        burst = [self.card(n) for n in range(1, pages.FULL_PAGE)] + [self.card(1)]
        pages.save_result(flat_search, 'immoscout24', burst, len(burst), time.time())
        self.assertEqual(self.due(), [(2, 0)])

    def test_a_changed_portal_limit_reads_the_stock_again_instead_of_mailing_old_flats(self):
        flat_search = self.stored_search()
        pages.save_result(flat_search, 'immoscout24', [self.card(1)], 1, time.time())  # the starting stock
        with store.db() as conn:
            pages.read_stock_again(conn, flat_search['id'], ['immoscout24', 'nhw'])
        self.assertEqual(self.due(), [(1, 0)])  # only paged portals
        older = [self.card(n) for n in range(2, 2 + pages.FULL_PAGE)]  # now within the wider limit
        self.assertEqual(pages.save_result(flat_search, 'immoscout24', older, len(older), time.time()), set())
        self.assertEqual(self.due(), [(2, 0)])
        new = pages.save_result(flat_search, 'immoscout24', [self.card(99), *older], 16, time.time())
        self.assertEqual(new, {'https://www.immobilienscout24.de/expose/99'})
        self.assertEqual(self.due(), [(2, 0)])  # the reading of the stock goes on

    def test_a_stock_read_again_goes_past_a_first_page_of_known_flats(self):
        """A higher rent limit: the newest flats were known already, the ones it lets in lie further back."""
        flat_search = self.stored_search()
        known = [self.card(n) for n in range(pages.FULL_PAGE)]
        pages.save_result(flat_search, 'immoscout24', known, len(known), time.time())  # the starting stock
        with store.db() as conn:
            conn.execute('DELETE FROM more_pages')
            pages.read_stock_again(conn, flat_search['id'], ['immoscout24'])
        with patch.object(flats.sources, 'more', new=AsyncMock(return_value=(known, counts(known)))):
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [(2, 0)])
        older = [self.card(n) for n in range(100, 103)]
        with patch.object(flats.sources, 'more', new=AsyncMock(return_value=(older, counts(older)))):
            asyncio.run(pages.more_step())
        self.assertEqual(self.due(), [])  # not full: the end
        self.assertEqual(len(catalog.listings(flat_search)), pages.FULL_PAGE + 3)
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM start_offers').fetchone()[0], pages.FULL_PAGE + 3)

    def test_a_failure_after_an_empty_start_does_not_make_the_first_flat_stock(self):
        flat_search = self.stored_search()
        self.assertEqual(pages.save_result(flat_search, 'immoscout24', [], 0, time.time()), set())  # the stock: none
        status.source_error(flat_search, 'immoscout24', time.time(), 'kaputt')
        new = pages.save_result(flat_search, 'immoscout24', [self.card(1)], 1, time.time())
        self.assertEqual(new, {'https://www.immobilienscout24.de/expose/1'})

    def test_first_result_is_the_stock_and_only_new_listings_get_a_detail_page(self):
        flat_search = self.stored_search()
        self.assertEqual(self.run_check([self.card(1), self.card(2)], flat_search), {'immoscout24'})
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM listing_details').fetchone()[0], 0)
        self.run_check([self.card(1), self.card(3), self.card(4, coldRent=5000)], flat_search)
        with store.db() as conn:
            pending = [r[0] for r in conn.execute('SELECT url FROM listing_details')]
        self.assertEqual(pending, ['https://www.immobilienscout24.de/expose/3'])  # 4 is too dear already on the card
        rows = catalog.listings(flat_search)
        self.assertEqual(sorted(r['url'][-1] for r in rows if r['start']), ['1', '2'])
        self.assertEqual(len(rows), 4)  # 2 only moved off the first page: it stays

    def test_whole_stock_drops_let_flats_and_paged_portals_keep_them_a_month(self):
        flat_search = self.stored_search(sources=['immoscout24', 'nhw'])
        landlord = [Listing.from_card('nhw', {'url': f'https://www.nhw.de/zuhause-finden/immobilie/{n}', 'title': 'W',
                                              'place': 'Darmstadt'}) for n in (1, 2)]  # fmt: skip
        pages.save_result(flat_search, 'nhw', landlord, len(landlord), time.time())
        pages.save_result(flat_search, 'nhw', landlord[:1], len(landlord[:1]), time.time())
        pages.save_result(
            flat_search,
            'immoscout24',
            [self.card(1), self.card(2)],
            len([self.card(1), self.card(2)]),
            time.time() - flats.KEEP_LISTINGS - 5,
        )
        pages.save_result(flat_search, 'immoscout24', [self.card(1)], len([self.card(1)]), time.time())
        urls = sorted(r['url'][-1] for r in catalog.listings(flat_search))
        self.assertEqual(urls, ['1', '1', '2'])  # nhw/2 was let, expose/2 is kept for now
        flats.cleanup()
        self.assertEqual(sorted(r['url'][-1] for r in catalog.listings(flat_search)), ['1', '1'])

    def test_detail_page_completes_the_listing(self):
        flat_search = self.stored_search(filters={'min_area': 0, 'min_rooms': 1, 'exclusions': ['WBS']})
        self.run_check([self.card(1)], flat_search)
        self.run_check([self.card(1), self.card(2)], flat_search)
        detail = {'rent': 1100.0, 'traits': ['WBS'], 'text': 'Nur mit WBS'}
        with (
            patch.object(flats.sources, 'detail', new=AsyncMock(return_value=detail)),
            patch.object(flats.cadence, 'ready_at', return_value=0),
        ):
            self.assertEqual(asyncio.run(details.detail_step()), 'https://www.immobilienscout24.de/expose/2')
            self.assertIsNone(asyncio.run(details.detail_step()))  # nothing left
        row = next(r for r in catalog.listings(flat_search) if r['url'].endswith('/2'))
        self.assertEqual((row['rent'], row['status'], row['reasons']), (1100.0, 'excluded', ['WBS']))

    def test_a_paused_search_gets_detail_pages_only_on_request(self):
        flat_search = self.stored_search()
        self.run_check([self.card(1)], flat_search)
        self.run_check([self.card(1), self.card(2)], flat_search)  # 2 is new: its detail page is queued
        with store.db() as conn:
            conn.execute('UPDATE searches SET active=0 WHERE id=?', (flat_search['id'],))
        detail = AsyncMock(return_value={'rent': 1000.0})
        with patch.object(flats.sources, 'detail', new=detail), patch.object(flats.cadence, 'ready_at', return_value=0):
            self.assertIsNone(asyncio.run(details.detail_step()))
            detail.assert_not_awaited()
            with store.db() as conn:
                self.assertTrue(details.request_detail(conn, 'https://www.immobilienscout24.de/expose/2'))
            self.assertEqual(asyncio.run(details.detail_step()), 'https://www.immobilienscout24.de/expose/2')

    def test_a_higher_rent_on_the_card_reads_the_detail_page_again(self):
        flat_search = self.stored_search(max_price=130000)
        self.run_check([self.card(1)], flat_search)
        self.run_check([self.card(1), self.card(2, rent=1000)], flat_search)
        with (
            patch.object(flats.sources, 'detail', new=AsyncMock(return_value={'rent': 1100.0})),
            patch.object(flats.cadence, 'ready_at', return_value=0),
        ):
            asyncio.run(details.detail_step())
        self.run_check([self.card(1), self.card(2, rent=1500)], flat_search)
        row = next(r for r in catalog.listings(flat_search) if r['url'].endswith('/2'))
        self.assertEqual((row['rent'], row['status'], row['details']), (1500, 'excluded', 'pending'))

    def test_the_starting_stock_is_completed_slowly_when_nothing_else_waits(self):
        flat_search = self.stored_search()
        details._backfilled.clear()
        stock = [self.card(1), self.card(2, coldRent=5000), self.card(3)]
        pages.save_result(flat_search, 'immoscout24', stock, len(stock), time.time() - 60)
        pages.save_result(flat_search, 'immoscout24', [*stock, self.card(4)], len([*stock, self.card(4)]), time.time())
        with patch.object(flats.cadence, 'ready_at', return_value=0):
            self.assertIsNone(details.backfill_step())  # the new listing 4 comes first
            with patch.object(flats.sources, 'detail', new=AsyncMock(return_value={'rent': 1000.0})):
                self.assertTrue(asyncio.run(details.detail_step()).endswith('/4'))
                first = details.backfill_step()
                self.assertIn(first[-1], '13')  # 2 is too dear already on the card
                self.assertIsNone(details.backfill_step())  # one at a time
                self.assertEqual(asyncio.run(details.detail_step()), first)
                self.assertIsNone(details.backfill_step())  # the portal waits BACKFILL_GAP
                second = details.backfill_step(now=time.time() + details.BACKFILL_GAP)
                self.assertEqual({first[-1], second[-1]}, {'1', '3'})
                asyncio.run(details.detail_step())
                self.assertIsNone(details.backfill_step(now=time.time() + 3 * details.BACKFILL_GAP))  # all done
        rows = {r['url'][-1]: r for r in catalog.listings(flat_search)}
        self.assertEqual([(rows[n]['price'], rows[n]['estimated'], rows[n]['start']) for n in '13'],
                         [(100000, False, True)] * 2)  # fmt: skip
        self.assertEqual(rows['2']['details'], 'available')
        outbox.queue_mails()
        with store.db() as conn:
            known = [r[0][-1] for r in conn.execute('SELECT url FROM outbox UNION SELECT url FROM notifications')]
        self.assertEqual(known, ['4'])  # the starting stock stays known, never mailed

    def test_failed_detail_pages_are_retried_then_given_up(self):
        flat_search = self.stored_search()
        self.run_check([self.card(1)], flat_search)
        self.run_check([self.card(1), self.card(2)], flat_search)
        with (
            patch.object(flats.sources, 'detail', new=AsyncMock(side_effect=RuntimeError('weg'))),
            patch.object(flats.cadence, 'ready_at', return_value=0),
        ):
            for _ in range(details.DETAIL_ATTEMPTS):
                asyncio.run(details.detail_step(now=time.time() + 86400))
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT state, attempts FROM listing_details').fetchone()[:], ('failed', 3))

    def test_a_refusal_after_two_failures_keeps_the_detail_page_queued(self):
        flat_search = self.stored_search()
        self.run_check([self.card(1)], flat_search)
        self.run_check([self.card(1), self.card(2)], flat_search)
        later = time.time() + 86400
        failing = AsyncMock(side_effect=[RuntimeError('weg'), RuntimeError('weg'), cadence.Refused('HTTP 403')])
        with (
            patch.object(flats.sources, 'detail', new=failing),
            patch.object(flats.cadence, 'ready_at', return_value=0),
        ):
            for _ in range(details.DETAIL_ATTEMPTS):
                asyncio.run(details.detail_step(now=later))
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT state, attempts FROM listing_details').fetchone()[:], ('pending', 2))
        reread = AsyncMock(return_value={'rent': 1000.0})
        with patch.object(flats.sources, 'detail', new=reread), patch.object(flats.cadence, 'ready_at', return_value=0):
            self.assertTrue(asyncio.run(details.detail_step(now=later + 86400)).endswith('/2'))  # after the pause
        reread.assert_awaited_once()
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT state FROM listing_details').fetchone()[0], 'done')

    def test_a_listing_whose_detail_page_is_gone_is_never_mailed(self):
        flat_search = self.stored_search()
        self.run_check([self.card(1)], flat_search)
        self.run_check([self.card(1), self.card(2)], flat_search)
        with (
            patch.object(flats.sources, 'detail', new=AsyncMock(side_effect=http.NotFound('HTTP 404'))),
            patch.object(flats.cadence, 'ready_at', return_value=0),
        ):
            asyncio.run(details.detail_step())
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT state FROM listing_details').fetchone()[0], 'gone')
        self.assertEqual([r['url'][-1] for r in catalog.listings(flat_search)], ['1'])  # deleted on the portal
        self.assertFalse(catalog.mailable(Listing(source='immoscout24', url='u', title='t'), 'matched', 'gone'))
        self.run_check([self.card(1), self.card(2)], flat_search)  # listed again the same day: still gone
        self.assertEqual([r['url'][-1] for r in catalog.listings(flat_search)], ['1'])
        with store.db() as conn:
            conn.execute('UPDATE listing_details SET created_at=created_at-?', (details.GONE_RECHECK + 1,))
        self.run_check([self.card(1), self.card(2)], flat_search)  # a day later: read again
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT state FROM listing_details').fetchone()[0], 'pending')
        self.assertEqual(sorted(r['url'][-1] for r in catalog.listings(flat_search)), ['1', '2'])

    def test_an_unclear_listing_is_mailable_once_nothing_is_left_to_learn(self):
        flat = Listing(source='immoscout24', url='u', title='t')
        self.assertFalse(catalog.mailable(flat, 'unclear', 'pending'))
        self.assertTrue(catalog.mailable(flat, 'unclear', 'done'))  # the detail page names no area either
        self.assertTrue(catalog.mailable(flat, 'unclear', 'failed'))

    def test_a_paused_search_does_not_hold_back_the_starting_stock_of_others(self):
        paused, active = self.stored_search(), self.stored_search()
        details._backfilled.clear()
        self.run_check([self.card(1)], paused)
        self.run_check([self.card(1), self.card(2)], paused)  # 2 waits for its detail page
        with store.db() as conn:
            conn.execute('UPDATE searches SET active=0 WHERE id=?', (paused['id'],))
        stock = [self.card(7), self.card(8)]
        pages.save_result(active, 'immoscout24', stock, len(stock), time.time())
        with patch.object(flats.cadence, 'ready_at', return_value=0):
            self.assertIn(details.backfill_step()[-1], '78')

    def test_stale_pending_detail_for_source_without_details_is_skipped(self):
        url = 'https://www.immowelt.de/expose/abc'
        with store.db() as conn:
            conn.execute(
                "INSERT INTO listing_details(url,source,state,created_at,requested) VALUES (?,'immowelt','pending',?,1)",
                (url, time.time()),
            )
        self.assertIsNone(asyncio.run(details.detail_step(now=time.time())))
        with store.db() as conn:
            row = conn.execute('SELECT state, attempts FROM listing_details').fetchone()
        self.assertEqual((row['state'], row['attempts']), ('pending', 0))

    def test_detail_pages_of_long_gone_listings_are_forgotten(self):
        flat_search = self.stored_search()
        self.run_check([self.card(1)], flat_search)
        self.run_check([self.card(1), self.card(2), self.card(3)], flat_search)
        self.run_check([self.card(1), self.card(3)], flat_search)  # 2 is no longer seen, 3 still listed
        with store.db() as conn:
            conn.execute("UPDATE listings SET last_seen=0 WHERE url LIKE '%/2'")
        self.assertEqual(flats.cleanup(now=time.time()), 1)  # the listing goes, its detail page is too recent
        # A month later nothing was seen again: listings 1 and 3 go, then the detail pages of 2 and 3.
        self.assertEqual(flats.cleanup(now=time.time() + flats.KEEP_DETAILS + 1), 4)
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM listing_details').fetchone()[0], 0)

    def test_a_sudden_empty_page_after_a_stock_is_a_failure(self):
        flat_search = self.stored_search()
        self.run_check([self.card(n) for n in range(6)], flat_search)
        self.run_check([], flat_search)
        with store.db() as conn:
            status = conn.execute('SELECT error, count FROM source_status').fetchone()
        self.assertIn('plötzlich keine Angebote', status['error'])
        self.assertEqual(len(catalog.listings(flat_search)), 6)  # the stock stays visible

    def test_an_empty_page_the_portal_confirms_is_no_failure(self):
        """Every flat let, or only offers elsewhere: the portal's own count or its page says so."""
        for found_counts, disturbed in (
            ({'listed': 0, 'unread': 0}, False),
            ({'listed': 12, 'unread': None}, False),
            ({'listed': 0, 'unread': 6}, True),  # the portal counts six, the parser read none: the layout changed
        ):
            flat_search = self.stored_search()
            self.run_check([self.card(n) for n in range(6)], flat_search)
            with patch.object(flats.sources, 'fetch', new=AsyncMock(return_value=([], found_counts))):
                asyncio.run(worker.check(flat_search))
            with store.db() as conn:
                row = status.of(conn, flat_search['id'], 'immoscout24')
            self.assertEqual(row['error'] is not None, disturbed, found_counts)

    def test_a_portal_that_stays_empty_stays_disturbed(self):
        """Also after a failure in between; a landlord's stock is not let because of an empty page."""
        flat_search = self.stored_search(query='Darmstadt', sources=['nhw'])
        self.run_check(
            [replace(self.card(n), source='nhw', url=f'https://www.nhw.de/w/{n}') for n in range(6)], flat_search
        )
        with patch.object(flats.sources, 'fetch', new=AsyncMock(side_effect=RuntimeError('Anbieter weg.'))):
            asyncio.run(worker.check(flat_search))
        for _ in range(2):
            self.run_check([], flat_search)
        with store.db() as conn:
            status = conn.execute('SELECT error FROM source_status').fetchone()
        self.assertIn('plötzlich keine Angebote', status['error'])
        self.assertEqual(len(catalog.listings(flat_search)), 6)

    def test_flat_searches_go_through_the_shared_worker_and_scheduler(self):
        from suchalarm import scheduler, worker

        flat_search = self.stored_search()
        with patch.object(flats.sources, 'fetch', new=AsyncMock(return_value=([self.card(1)], counts([1])))):
            asyncio.run(worker.check(flat_search))
        self.assertEqual(len(catalog.listings(flat_search)), 1)
        self.assertEqual(store.searches('wohnung')[0]['id'], flat_search['id'])
        self.assertEqual(store.searches('preis'), [])
        job, _ = scheduler.plan(store.searches(), False)
        self.assertEqual(job['source'], 'immoscout24')


class BrowserExtractTests(unittest.TestCase):
    def test_card_extract_is_a_function_expression_with_the_selector(self):
        script = sources._extract_cards(sources.KLEINANZEIGEN_CARDS)
        self.assertTrue(script.startswith('() => {'))
        self.assertIn('"article[data-adid]"', script)
        self.assertIn(".join('\\n')", script)


class ApiAndMailTests(TempData):
    ENV: ClassVar[dict[str, str]] = {'SMTP_HOST': 'smtp.example', 'SMTP_FROM': 'a@example.com'}

    def setUp(self):
        super().setUp()
        from fastapi.testclient import TestClient

        from suchalarm.app import app

        self.client = TestClient(app)

    def create(self, **changes):
        payload = {
            'kind': 'wohnung',
            'query': 'Darmstadt',
            'max_price': 130000,
            'sources': ['immoscout24', 'nhw'],
            'filters': {'min_area': 40, 'min_rooms': 2, 'exclusions': ['WBS']},
            **changes,
        }
        response = self.client.post('/api/searches', json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        return store.search(response.json()['id'])

    def card(self, number, **changes):
        return Listing.from_card(
            'immoscout24',
            {'url': f'https://www.immobilienscout24.de/expose/{number}', 'title': f'Wohnung {number}',
             'place': 'Darmstadt', 'rent': 1100, 'area': 60, 'rooms': 2, **changes},
        )  # fmt: skip

    def test_excluded_districts_are_saved_normalized_and_applied_to_notifications(self):
        flat_search = self.create(
            filters={'excluded_districts': [' Wixhausen ', 'Eberstadt', 'wixhausen'], 'exclusions': []}
        )
        self.assertEqual(flat_search['filters']['excluded_districts'], ['Wixhausen', 'Eberstadt'])
        with store.db() as conn:
            store.put_setting(conn, 'recipients', '["a@example.com"]')
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        pages.save_result(flat_search, 'immoscout24', [], 0, time.time())
        found = [
            self.card(1, place='Darmstadt-Eberstadt'),
            self.card(2, place='Darmstadt, Bessungen'),
            self.card(3, place='Darmstadt-Wixhausen'),
        ]
        pages.save_result(flat_search, 'immoscout24', found, len(found), time.time())
        with store.db() as conn:
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual([row[0] for row in conn.execute('SELECT url FROM outbox')], [found[1].url])
        rows = self.client.get('/api/state').json()['listings']
        self.assertEqual(
            {row['url']: row['status'] for row in rows},
            {found[0].url: 'excluded', found[1].url: 'matched', found[2].url: 'excluded'},
        )

    def test_removed_district_queues_missing_details_on_the_next_result(self):
        flat_search = self.create(filters={'excluded_districts': ['Eberstadt'], 'exclusions': ['WBS']})
        stock = self.card(1, place='Darmstadt, Bessungen')
        new = self.card(2, place='Darmstadt-Eberstadt')
        pages.save_result(flat_search, 'immoscout24', [stock], 1, time.time())
        pages.save_result(flat_search, 'immoscout24', [stock, new], 2, time.time())
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM listing_details').fetchone()[0], 0)
            store.put_setting(conn, 'recipients', '["test@example.com"]')
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        response = self.client.put(
            f'/api/searches/{flat_search["id"]}',
            json={
                'kind': 'wohnung',
                'query': 'Darmstadt',
                'max_price': 130000,
                'sources': flat_search['sources'],
                'filters': {'excluded_districts': [], 'exclusions': ['WBS']},
            },
        )
        self.assertEqual(response.status_code, 200)
        pages.save_result(store.search(flat_search['id']), 'immoscout24', [stock, new], 2, time.time())
        with store.db() as conn:
            self.assertEqual(
                [tuple(row) for row in conn.execute('SELECT url,state FROM listing_details')], [(new.url, 'pending')]
            )
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual([row[0] for row in conn.execute('SELECT url FROM outbox')], [new.url])

    def test_excluded_districts_reject_empty_overlong_and_too_many_names(self):
        for names in ([' '], ['x' * 81], [f'Ortsteil {n}' for n in range(21)]):
            with self.subTest(names=names):
                response = self.client.post(
                    '/api/searches',
                    json={
                        'kind': 'wohnung',
                        'query': 'Darmstadt',
                        'max_price': 130000,
                        'sources': ['nhw'],
                        'filters': {'excluded_districts': names},
                    },
                )
                self.assertEqual(response.status_code, 422)

    def test_flat_searches_are_created_and_edited_through_the_common_endpoint(self):
        created = self.create()
        self.assertEqual((created['kind'], created['filters']['place']['kind']), ('wohnung', 'city'))
        self.assertEqual(
            self.create(query='64283')['filters']['place'], {'kind': 'plz', 'label': '64283', 'query': '64283'}
        )
        bad = self.client.post(
            '/api/searches', json={'kind': 'wohnung', 'query': 'X', 'max_price': 1, 'sources': ['nhw']}
        )
        self.assertEqual(bad.status_code, 422)
        product = self.client.post('/api/searches', json={'query': 'Spiel', 'max_price': 500, 'sources': ['ebay']})
        self.assertEqual(store.search(product.json()['id'])['kind'], 'preis')  # no kind: a product search as before
        edit = {'kind': 'wohnung', 'query': 'Darmstadt', 'max_price': 140000, 'sources': ['nhw']}
        self.assertEqual(self.client.put(f'/api/searches/{created["id"]}', json=edit).status_code, 200)
        self.assertEqual(store.search(created['id'])['max_price'], 140000)
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM more_pages').fetchone()[0], 0)  # NHW has no pages
        paged = self.create(sources=['immoscout24', 'nhw'])
        self.client.put(f'/api/searches/{paged["id"]}', json={**edit, 'sources': ['immoscout24', 'nhw']})
        with store.db() as conn:
            due = [tuple(r) for r in conn.execute('SELECT source, page, stock FROM more_pages')]
        self.assertEqual(due, [('immoscout24', 1, pages.REREAD)])  # a higher rent limit: ImmoScout24 lists older flats
        wrong = self.client.put(f'/api/searches/{product.json()["id"]}', json=edit)
        self.assertEqual(wrong.status_code, 422)

    def test_state_lists_flats_and_the_watch_list_keeps_a_snapshot(self):
        flat_search = self.create()
        pages.save_result(flat_search, 'immoscout24', [self.card(1)], len([self.card(1)]), time.time())
        state = self.client.get('/api/state').json()
        row = state['listings'][0]
        self.assertEqual(
            (row['price'], row['status'], row['search_id'], row['kind']),
            (110000, 'unclear', flat_search['id'], 'wohnung'),
        )
        self.assertEqual(state['source_kinds']['nhw'], 'wohnung')
        self.assertEqual(state['sources']['kleinanzeigen-wohnung'], 'Kleinanzeigen')
        saved = self.client.post('/api/saved', json={'search_id': flat_search['id'], 'url': row['url'], 'saved': True})
        self.assertEqual(saved.status_code, 200)
        snapshot = self.client.get('/api/state').json()['saved'][0]
        self.assertEqual(
            (snapshot['price'], snapshot['detail'], snapshot['seller']), (110000, 'Darmstadt · 60 m² · 2 Zi.', '')
        )
        self.client.post('/api/hidden', json={'search_id': flat_search['id'], 'url': row['url'], 'hidden': True})
        self.assertEqual(self.client.get('/api/state').json()['listings'], [])

    def test_applying_keeps_the_flat_saved_and_the_template_is_stored(self):
        flat_search = self.create()
        pages.save_result(flat_search, 'immoscout24', [self.card(1)], len([self.card(1)]), time.time())
        url = self.card(1).url
        body = {'search_id': flat_search['id'], 'url': url, 'applied': True}
        self.assertEqual(self.client.post('/api/applied', json=body).status_code, 200)
        saved = self.client.get('/api/state').json()['saved']
        self.assertEqual((len(saved), saved[0]['url'], saved[0]['applied_at'] > 0), (1, url, True))
        self.client.post('/api/applied', json=dict(body, applied=False))
        self.assertIsNone(self.client.get('/api/state').json()['saved'][0]['applied_at'])  # still saved
        gone = self.client.post('/api/applied', json=dict(body, url='https://www.immobilienscout24.de/expose/9'))
        self.assertEqual(gone.status_code, 404)
        self.assertEqual(self.client.put('/api/template', json={'text': 'Hallo'}).status_code, 200)
        self.assertEqual(self.client.get('/api/state').json()['template'], 'Hallo')
        longest = '€\n' * (TEMPLATE_CHARS // 2)  # three bytes and an escape each: still within the request limit
        self.assertEqual(self.client.put('/api/template', json={'text': longest}).status_code, 200)
        self.assertEqual(self.client.put('/api/template', json={'text': 'x' * (TEMPLATE_CHARS + 1)}).status_code, 422)

    def test_taking_a_flat_off_the_watch_list_can_be_undone_after_it_left(self):
        flat_search = self.create()
        pages.save_result(flat_search, 'immoscout24', [self.card(1)], 1, time.time())
        body = {'search_id': flat_search['id'], 'url': self.card(1).url}
        self.client.post('/api/applied', json=dict(body, applied=True))
        before = self.client.get('/api/state').json()['saved']
        with store.db() as conn:
            conn.execute('DELETE FROM listings')  # the portal dropped it meanwhile
        self.client.post('/api/saved', json=dict(body, saved=False))
        self.assertEqual(self.client.get('/api/state').json()['saved'], [])
        self.assertEqual(self.client.post('/api/saved', json=dict(body, saved=True)).status_code, 200)
        self.assertEqual(self.client.get('/api/state').json()['saved'], before)  # with its "Beworben"

    def test_undoing_a_removal_keeps_a_newer_entry(self):
        flat_search = self.create()
        pages.save_result(flat_search, 'immoscout24', [self.card(1)], 1, time.time())
        body = {'search_id': flat_search['id'], 'url': self.card(1).url}
        self.client.post('/api/saved', json=dict(body, saved=True))
        self.client.post('/api/saved', json=dict(body, saved=False))
        self.client.post('/api/applied', json=dict(body, applied=True))  # meanwhile, in another tab
        self.client.post('/api/saved', json=dict(body, saved=True))  # the first tab's "Rückgängig"
        self.assertIsNotNone(self.client.get('/api/state').json()['saved'][0]['applied_at'])

    def test_the_starting_stock_gets_its_detail_page_on_request(self):
        flat_search = self.create()
        pages.save_result(
            flat_search, 'immoscout24', [self.card(1)], len([self.card(1)]), time.time()
        )  # the starting stock
        row = self.client.get('/api/state').json()['listings'][0]
        self.assertEqual(row['details'], 'available')
        self.assertEqual(self.client.post('/api/details', json={'url': row['url']}).status_code, 200)
        self.assertEqual(self.client.get('/api/state').json()['listings'][0]['details'], 'pending')
        with store.db() as conn:
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
        self.client.post('/api/details', json={'url': row['url']})
        self.assertEqual(self.client.get('/api/state').json()['listings'][0]['details'], 'done')  # read once
        missing = self.client.post('/api/details', json={'url': 'https://www.immobilienscout24.de/expose/9'})
        self.assertEqual(missing.status_code, 404)

    def test_a_picked_place_keeps_its_geopath_while_the_field_shows_it(self):
        pick = {'kind': 'city', 'label': 'Darmstadt', 'query': 'Darmstadt', 'geopath': '/de/hessen/darmstadt'}
        self.assertEqual(self.create(picked=pick)['filters']['place']['geopath'], '/de/hessen/darmstadt')
        typed = self.create(query='Darmstadt-Eberstadt', picked=pick)  # changed after picking
        self.assertNotIn('geopath', typed['filters']['place'])
        payload = {'kind': 'wohnung', 'query': 'Darmstadt', 'max_price': 1, 'sources': ['nhw']}
        bad = self.client.post('/api/searches', json=dict(payload, picked=dict(pick, geopath='https://evil')))
        self.assertEqual(bad.status_code, 422)

    def test_a_picked_district_keeps_its_kind(self):
        pick = {
            'kind': 'district',
            'label': 'Darmstadt-Dieburg (Kreis)',
            'query': 'Darmstadt-Dieburg',
            'geopath': '/de/hessen/darmstadt-dieburg-kreis',
        }
        self.assertEqual(self.create(query=pick['label'], picked=pick)['filters']['place'], pick)

    def test_place_suggestions_are_cached_and_spaced(self):
        entries = [
            {'entity': {'type': 'city', 'label': 'Darmstadt', 'geopath': {'uri': '/de/hessen/darmstadt?x=1'}}},
            {
                'entity': {
                    'type': 'district',
                    'label': 'Darmstadt-Dieburg (Kreis)',
                    'geopath': {'uri': '/de/hessen/darmstadt-dieburg-kreis'},
                }
            },
            {'entity': {'type': 'postcode', 'label': '64283 Darmstadt - Bessungen'}},
            {'entity': {'type': 'postcode', 'label': '64283 Darmstadt - Mitte'}},
            {'entity': {'type': 'quarter', 'label': 'Bessungen'}},
        ]
        sources._suggestions.clear()
        with patch.object(sources.http, '_download', return_value=json.dumps(entries).encode()) as download:
            first = self.client.get('/api/places', params={'q': 'Darm'}).json()
            self.client.get('/api/places', params={'q': ' darm '})
            self.assertEqual(
                self.client.get('/api/places', params={'q': 'Darmst'}).json(), []
            )  # spaced: ask again later
        self.assertEqual(
            [(x['kind'], x['label'], x['query'], x['geopath']) for x in first],
            [
                ('city', 'Darmstadt', 'Darmstadt', '/de/hessen/darmstadt'),
                ('district', 'Darmstadt-Dieburg (Kreis)', 'Darmstadt-Dieburg', '/de/hessen/darmstadt-dieburg-kreis'),
                ('plz', '64283 Darmstadt', '64283', None),
            ],
        )
        self.assertEqual(download.call_count, 1)
        self.assertEqual(self.client.get('/api/places', params={'q': 'Da'}).json(), [])

    def test_flat_snapshots_from_before_get_their_own_columns(self):
        flat_search = self.create()
        with store.db() as conn:
            conn.execute(
                'INSERT INTO saved(url,search_id,source,title,price,shipping,seller,condition,saved_at) '
                "VALUES ('u',?,'immoscout24','W',100000,NULL,'Darmstadt · 60 m²','geschätzt',0)",
                (flat_search['id'],),
            )
            conn.execute('PRAGMA user_version=0')  # every migration runs again
        store.init()
        with store.db() as conn:
            row = dict(conn.execute('SELECT seller, condition, detail, note FROM saved').fetchone())
        self.assertEqual(row, {'seller': '', 'condition': '', 'detail': 'Darmstadt · 60 m²', 'note': 'geschätzt'})

    def test_a_flat_without_rent_is_never_given_away_in_the_mail(self):
        from suchalarm import mailer

        search = {'kind': 'wohnung', 'query': 'Darmstadt', 'max_price': 130000}
        flat = {'kind': 'wohnung', 'title': 'Wohnung', 'price': None, 'estimated': False, 'place': 'Darmstadt',
                'area': 50, 'rooms': 2, 'source': 'immowelt', 'url': 'https://www.immowelt.de/expose/x'}  # fmt: skip
        self.assertEqual(mailer.entry_price((search, flat)), 'Miete offen')
        self.assertEqual(mailer.shipping_text((search, flat)), 'Miete im Inserat')
        message = mailer.compose_digest([(search, flat)], ['a@example.com'], 'b')
        self.assertEqual(message['Subject'], 'Wohnung: Wohnung')
        self.assertNotIn('verschenken', message.get_body(('plain',)).get_content())
        self.assertEqual(mailer.entry_price((search, dict(flat, price=101500, estimated=True))), '1.015,00 €')

    def test_clearing_starts_flat_searches_over_silently(self):
        flat_search = self.create()
        pages.save_result(flat_search, 'immoscout24', [self.card(1)], len([self.card(1)]), time.time())
        self.assertEqual(self.client.delete('/api/offers').status_code, 200)
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM source_status').fetchone()[0], 0)
        pages.save_result(
            flat_search, 'immoscout24', [self.card(1), self.card(2)], len([self.card(1), self.card(2)]), time.time()
        )
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM listing_details').fetchone()[0], 0)  # the stock again

    def test_flats_found_without_a_mailserver_are_known_when_one_is_configured(self):
        flat_search = self.create(sources=['immoscout24'], filters={'exclusions': []})
        with store.db() as conn:
            store.put_setting(conn, 'recipients', '["a@example.com"]')
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        pages.save_result(flat_search, 'immoscout24', [], 0, time.time())
        old = self.card(1)
        with patch.dict(os.environ, {'SMTP_HOST': '', 'SMTP_FROM': ''}):
            pages.save_result(flat_search, 'immoscout24', [old], 1, time.time())
            with store.db() as conn:
                conn.execute("UPDATE listing_details SET state='done', body='{}'")
            outbox.queue_mails()
            with store.db() as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
                self.assertEqual(conn.execute('SELECT url FROM notifications').fetchone()[0], old.url)
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM mail_log').fetchone()[0], 0)
        new = self.card(2)
        pages.save_result(flat_search, 'immoscout24', [old, new], 2, time.time())
        with store.db() as conn:
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual([row[0] for row in conn.execute('SELECT url FROM outbox')], [new.url])

    def test_new_fitting_flats_are_mailed_once_their_check_is_complete(self):
        from suchalarm import mailer

        flat_search = self.create(sources=['immoscout24'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': []})
        with store.db() as conn:
            store.put_setting(conn, 'recipients', json.dumps(['a@example.com']))
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        pages.save_result(
            flat_search, 'immoscout24', [self.card(1)], len([self.card(1)]), time.time()
        )  # the starting stock
        pages.save_result(
            flat_search,
            'immoscout24',
            [self.card(1), self.card(2), self.card(3, area=20)],
            len([self.card(1), self.card(2), self.card(3, area=20)]),
            time.time(),
        )
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)  # detail pages pending
            conn.execute("UPDATE listing_details SET state='done', body=?", (json.dumps({'text': 'ruhig'}),))
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual([r[0][-1] for r in conn.execute('SELECT url FROM outbox')], ['2'])  # 3 is too small
        with (
            patch.dict(os.environ, {'SMTP_HOST': 'mail', 'SMTP_FROM': 'bot@example.com'}),
            patch.object(mailer, 'deliver', return_value=[]) as deliver,
        ):
            asyncio.run(digest.send_digest())
        message = deliver.call_args[0][0]
        self.assertEqual(message['Subject'], 'Wohnung: Wohnung 2 für 1.100,00 € warm')
        html = message.get_body(('html',)).get_content()
        self.assertIn('neue Wohnung', html)
        self.assertIn('Inserat öffnen', html)
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)  # never twice

    def test_a_clear_match_does_not_wait_for_a_paused_detail_page_forever(self):
        flat_search = self.create(sources=['immoscout24'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': []})
        with store.db() as conn:
            store.put_setting(conn, 'recipients', json.dumps(['a@example.com']))
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        pages.save_result(
            flat_search, 'immoscout24', [self.card(1)], len([self.card(1)]), time.time()
        )  # the starting stock
        pages.save_result(
            flat_search, 'immoscout24', [self.card(1), self.card(2)], len([self.card(1), self.card(2)]), time.time()
        )
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)  # detail page pending
        outbox.queue_mails(time.time() + outbox.DETAIL_WAIT + 1)
        with store.db() as conn:
            self.assertEqual([r[0][-1] for r in conn.execute('SELECT url FROM outbox')], ['2'])

    def queued(self):
        with store.db() as conn:
            return sorted(r[0][-1] for r in conn.execute('SELECT url FROM outbox'))

    def test_a_known_flat_is_mailed_again_once_its_rent_falls(self):
        flat_search = self.create(sources=['immoscout24'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': []})
        with store.db() as conn:
            store.put_setting(conn, 'recipients', json.dumps(['a@example.com']))
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        dear = [self.card(1, rent=1400), self.card(2)]
        pages.save_result(
            flat_search, 'immoscout24', dear[:1], len(dear[:1]), time.time() - 60
        )  # the starting stock, too dear
        pages.save_result(flat_search, 'immoscout24', dear, len(dear), time.time() - 60)
        with store.db() as conn:
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
        outbox.queue_mails()
        self.assertEqual(self.queued(), ['2'])
        with store.db() as conn:  # the mail went out
            conn.execute(
                'INSERT INTO notifications(search_id,url,price,sent_at) SELECT search_id, url, price, ? FROM outbox',
                (time.time() - 30,),
            )
            conn.execute('DELETE FROM outbox')
        pages.save_result(flat_search, 'immoscout24', dear, len(dear), time.time())
        outbox.queue_mails()
        self.assertEqual(self.queued(), [])  # the same rent: nothing new
        pages.save_result(
            flat_search,
            'immoscout24',
            [self.card(1, rent=1200), self.card(2, rent=1000)],
            len([self.card(1, rent=1200), self.card(2, rent=1000)]),
            time.time(),
        )
        outbox.queue_mails()
        self.assertEqual(self.queued(), [])  # their detail pages are read first
        with store.db() as conn:
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
        outbox.queue_mails()
        self.assertEqual(self.queued(), ['1', '2'])  # 1 now fits, 2 is cheaper than mailed
        risen = [self.card(1, rent=1200), self.card(2, rent=1300)]
        pages.save_result(flat_search, 'immoscout24', risen, len(risen), time.time())
        with store.db() as conn:
            taken = [found['url'][-1] for _, found, _ in outbox.take_pending(conn)]
        self.assertEqual(taken, ['1'])  # 2 rose above what was mailed before the digest went out
        self.assertEqual(self.queued(), ['1'])

    def test_a_queued_flat_survives_a_wider_radius(self):
        flat_search = self.create(sources=['immoscout24'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': []})
        with store.db() as conn:
            store.put_setting(conn, 'recipients', json.dumps(['a@example.com']))
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        pages.save_result(flat_search, 'immoscout24', [], 0, time.time())
        pages.save_result(flat_search, 'immoscout24', [self.card(1)], 1, time.time())
        with store.db() as conn:
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
        outbox.queue_mails()
        self.assertEqual(self.queued(), ['1'])
        response = self.client.put(
            f'/api/searches/{flat_search["id"]}',
            json={'kind': 'wohnung', 'query': 'Darmstadt', 'max_price': 130000, 'radius': 10,
                  'sources': ['immoscout24'], 'filters': {'min_area': 40, 'min_rooms': 2, 'exclusions': []}},
        )  # fmt: skip
        self.assertEqual(response.status_code, 200, response.text)
        with store.db() as conn:  # the mail goes out before the portal is read again
            entries = outbox.take_pending(conn)
        self.assertEqual([offer['url'][-1] for _, offer, _ in entries], ['1'])
        wider = store.search(flat_search['id'])
        pages.save_result(wider, 'immoscout24', [self.card(1), self.card(2)], 2, time.time())
        rows = {row['url'][-1]: row for row in catalog.listings(wider)}
        self.assertEqual((rows['1']['start'], rows['2']['start']), (False, True))  # the rest is the new stock


def duplicates_close(first, second):
    from suchalarm.wohnung import duplicates

    return duplicates.same_photo({'photo_hash': first}, {'photo_hash': second})


class DuplicateTests(unittest.TestCase):
    def flat(self, url, source, seen, **facts):
        values = {'area': 62.0, 'rooms': 2.0, 'rent': 1000.0, 'cold_rent': 800.0, 'available_from': '2026-11-01',
                  'place': 'Heinrichstraße 12, 64283 Darmstadt', 'lat': None, 'lon': None}  # fmt: skip
        return {'url': url, 'source': source, 'first_seen': seen, **values, **facts}

    def test_the_same_flat_on_two_portals_is_one_group(self):
        from suchalarm.wohnung import duplicates

        a = self.flat('a', 'immoscout24', 100)
        b = self.flat('b', 'immowelt', 200, place='Heinrichstr. 12, 64283 Darmstadt', area=62.5, cold_rent=810.0)
        self.assertEqual(duplicates.groups([b, a]), {'a': 'a', 'b': 'a'})

    def test_an_immobilien_de_copy_of_an_ohne_makler_offer_is_one_flat(self):
        from suchalarm.wohnung import duplicates

        # Many immobilien.de offers come from ohne-makler.net; both detail pages name the street.
        a = self.flat('a', 'ohne-makler', 100, place='Musterstraße 21, 64283 Darmstadt', rent=960.0, cold_rent=755.0)
        b = self.flat('b', 'immobilien-de', 200, place='Musterstraße 21, 64283 Darmstadt', rent=960.0, cold_rent=755.0)
        self.assertEqual(duplicates.groups([a, b]), {'a': 'a', 'b': 'a'})

    def test_an_identical_photo_counts_as_the_same_place(self):
        from suchalarm.wohnung import duplicates

        a = self.flat('a', 'immoscout24', 100, place='Bessungen', photo_hash='f0f0f0f0f0f0f0f0')
        b = self.flat('b', 'kleinanzeigen-wohnung', 200, place='64285 Darmstadt', photo_hash='f0f0f0f0f0f0f0f1')
        self.assertEqual(duplicates.groups([a, b]), {'a': 'a', 'b': 'a'})
        other = dict(b, photo_hash='0f0f0f0f0f0f0f0f')  # another photo
        self.assertEqual(duplicates.groups([a, other]), {})
        self.assertEqual(duplicates.groups([a, dict(b, area=70.0)]), {})  # the photo alone is not enough

    def test_a_landlords_stock_picture_proves_nothing(self):
        from suchalarm.wohnung import duplicates

        photo = {'photo_hash': 'f0f0f0f0f0f0f0f0'}
        a = self.flat('a', 'immoscout24', 100, place='Darmstadt', **photo)
        b = self.flat('b', 'immowelt', 200, place='Darmstadt', **photo)
        self.assertEqual(duplicates.groups([a, b]), {'a': 'a', 'b': 'a'})
        # Vonovia: the same picture on a second flat of the same portal, or on a flat with other facts.
        same_portal = self.flat('c', 'immoscout24', 10_000_000, place='Darmstadt', **photo)
        other_flat = self.flat('c', 'wg-gesucht', 300, place='Darmstadt', area=48.0, **photo)
        for third in (same_portal, other_flat):
            self.assertEqual(duplicates.groups([a, b, third]), {}, third['source'])
        # Different postcodes contradict the photo.
        apart = dict(b, place='64289 Darmstadt')
        self.assertEqual(duplicates.groups([dict(a, place='64283 Darmstadt'), apart]), {})
        # A street and house number still link flats with a stock picture.
        street = {'place': 'Heinrichstraße 12, 64283 Darmstadt'}
        self.assertEqual(duplicates.groups([a | street, b | street, other_flat]), {'a': 'a', 'b': 'a'})

    def test_photo_fingerprints_survive_resizing_and_skip_placeholders(self):
        import io

        from PIL import Image

        from suchalarm.core import images

        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'DATA_DIR': folder}):
            images.root().mkdir()
            picture = Image.new('RGB', (480, 360))
            picture.putdata([((x * 7) % 256, (y * 3) % 256, (x + y) % 256) for y in range(360) for x in range(480)])
            names = {}
            for label, size, quality in (('big', (480, 360), 90), ('small', (240, 180), 60)):
                out = io.BytesIO()
                picture.resize(size).save(out, 'WEBP', quality=quality)
                names[label] = f'{label}.webp'
                (images.root() / names[label]).write_bytes(out.getvalue())
            Image.new('RGB', (320, 240), (200, 200, 200)).save(images.root() / 'grey.webp')
            big, small = images._fingerprint('big.webp'), images._fingerprint('small.webp')
            self.assertTrue(duplicates_close(big, small))
            self.assertIsNone(images._fingerprint('grey.webp'))  # a uniform placeholder proves nothing
            self.assertIsNone(images._fingerprint('missing.webp'))
            # One portal shows the 3:2 original, the other its centred 4:3 crop.
            import math

            wide = Image.new('L', (540, 360))
            wide.putdata([int(128 + 90 * math.sin(x / 37) * math.cos(y / 23) + 30 * math.sin((x + y) / 61))
                          for y in range(360) for x in range(540)])  # fmt: skip
            wide.save(images.root() / 'wide.webp', quality=90)
            wide.crop((30, 0, 510, 360)).resize((480, 360)).save(images.root() / 'crop.webp', quality=70)
            self.assertTrue(duplicates_close(images._fingerprint('wide.webp'), images._fingerprint('crop.webp')))
            images._fingerprint.cache_clear()

    def test_doubt_keeps_flats_apart(self):
        from suchalarm.wohnung import duplicates

        a = self.flat('a', 'immoscout24', 100)
        for other in (
            self.flat('b', 'immoscout24', 200),  # same portal: two flats
            self.flat('b', 'immowelt', 100 + duplicates.ADDRESS_WINDOW + 1),  # too far apart
            self.flat('b', 'immowelt', 200, area=70.0),
            self.flat('b', 'immowelt', 200, cold_rent=900.0),
            self.flat('b', 'immowelt', 200, place='Darmstadt'),  # no house: no evidence
            self.flat('b', 'immowelt', 200, available_from='2027-01-01'),
            self.flat('b', 'immowelt', 200, area=None),
        ):
            self.assertEqual(duplicates.groups([a, other]), {}, other)

    def test_the_address_links_flats_listed_days_apart_the_photo_only_hours(self):
        from suchalarm.wohnung import duplicates

        a = self.flat('a', 'immoscout24', 100)
        later = self.flat('b', 'immowelt', 100 + 4 * 86400)
        self.assertEqual(duplicates.groups([a, later]), {'a': 'a', 'b': 'a'})
        photo = {'place': 'Darmstadt', 'photo_hash': 'f0f0f0f0f0f0f0f0'}
        self.assertEqual(duplicates.groups([a | photo, later | photo]), {})
        # A portal listing the same flat again days later is no new build: the twin still links.
        repost = self.flat('c', 'immoscout24', 100 + 2 * 86400)
        self.assertEqual(duplicates.groups([a, repost, later]), {'a': 'a', 'b': 'a'})

    def test_half_rooms_and_cold_against_warm_rent_agree_at_one_address(self):
        from suchalarm.wohnung import duplicates

        a = self.flat('a', 'immoscout24', 100, rooms=2.5, rent=None, cold_rent=800.0)
        b = self.flat('b', 'kleinanzeigen-wohnung', 200, rent=1010.0, cold_rent=None)
        self.assertEqual(duplicates.groups([a, b]), {'a': 'a', 'b': 'a'})
        for other in (dict(b, rent=1400.0), dict(b, rent=700.0), dict(b, rooms=3.5)):
            self.assertEqual(duplicates.groups([a, other]), {}, other)
        # Without the address the photo needs comparable rents.
        photo = {'place': 'Darmstadt', 'photo_hash': 'f0f0f0f0f0f0f0f0'}
        self.assertEqual(duplicates.groups([a | photo, b | photo]), {})

    def test_listings_the_user_separated_stay_apart(self):
        from suchalarm.wohnung import duplicates

        a, b = self.flat('a', 'immoscout24', 100), self.flat('b', 'immowelt', 200)
        c = self.flat('c', 'wg-gesucht', 300)
        self.assertEqual(duplicates.groups([a, b, c], {frozenset(('a', 'b'))}), {'a': 'a', 'c': 'a'})

    def test_identical_units_of_a_new_build_are_never_linked(self):
        from suchalarm.wohnung import duplicates

        first, second = self.flat('a', 'immoscout24', 100), self.flat('b', 'immoscout24', 110)
        landlord = self.flat('c', 'bauverein', 120)
        self.assertEqual(duplicates.groups([first, second, landlord]), {})

    def test_exact_spot_counts_only_with_a_house_number(self):
        from suchalarm.wohnung import duplicates

        a = self.flat('a', 'nhw', 100, place='Eichbergstraße 12, Darmstadt', lat=49.864, lon=8.649)
        b = self.flat('b', 'immoscout24', 200, place='Eichberg Str 12a, 64285 Darmstadt', lat=49.8641, lon=8.6491)
        self.assertEqual(duplicates.groups([a, b]), {'a': 'a', 'b': 'a'})
        self.assertEqual(duplicates.street_key('Darmstadt, Eichbergstraße 12'), 'eichbergstr12|')  # NHW: town first
        self.assertEqual(duplicates.street_key('64285 Darmstadt, Bessungen'), None)
        # A postcode only one side names does not contradict the street.
        nhw = self.flat('a', 'nhw', 100, place='Darmstadt, Heinrichstraße 12')
        self.assertEqual(duplicates.groups([nhw, self.flat('b', 'immoscout24', 4 * 86400)]), {'a': 'a', 'b': 'a'})
        other_code = self.flat('b', 'immoscout24', 200, place='Heinrichstraße 12, 64289 Darmstadt')
        self.assertEqual(duplicates.groups([self.flat('a', 'nhw', 100), other_code]), {})

    def test_the_landlords_own_title_links_town_and_district(self):
        from suchalarm.wohnung import duplicates

        title = 'Kurzfristig frei: 3-Zimmer-Wohnung mit Balkon'
        a = self.flat('a', 'nhw', 100, place='Darmstadt', title=title, area=65.68)
        b = self.flat('b', 'immoscout24', 5000, place='Bessungen', title=title + ' ', area=65.68)
        self.assertEqual(duplicates.groups([a, b]), {'a': 'a', 'b': 'a'})
        for other in (
            dict(b, title='3-Zimmer-Wohnung'),  # too short to tell
            dict(b, title='Kurzfristig frei: 3-Zimmer-Wohnung mit Garten'),
            dict(b, area=66.2),  # identical title, another unit
            dict(b, first_seen=100 + duplicates.WINDOW + 1),
            dict(b, place='64289 Darmstadt') | {'title': title},
        ):
            self.assertEqual(duplicates.groups([dict(a, place='64285 Darmstadt'), other]), {}, other)


class DuplicateMailTests(ApiAndMailTests):
    def test_a_flat_on_two_portals_is_listed_and_mailed_once(self):
        flat_search = self.create(
            sources=['immoscout24', 'immowelt'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': []}
        )
        with store.db() as conn:
            store.put_setting(conn, 'recipients', json.dumps(['a@example.com']))
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        place = {'place': 'Heinrichstraße 12, 64283 Darmstadt'}
        pages.save_result(flat_search, 'immoscout24', [], 0, time.time())
        pages.save_result(flat_search, 'immowelt', [], 0, time.time())
        pages.save_result(
            flat_search, 'immoscout24', [self.card(1, **place)], len([self.card(1, **place)]), time.time()
        )
        copy = Listing.from_card('immowelt', {'url': 'https://www.immowelt.de/expose/x', 'title': 'Wohnung zur Miete',
                                              'rent': 1100, 'area': 60, 'rooms': 2, **place})  # fmt: skip
        pages.save_result(flat_search, 'immowelt', [copy], len([copy]), time.time() + 60)
        rows = catalog.listings(flat_search)
        leader = next(r for r in rows if r['source'] == 'immoscout24')
        self.assertEqual((leader['also'], leader['same_as']), (['immowelt'], None))
        self.assertEqual(leader['twins'][0]['source'], 'immowelt')
        self.assertEqual(next(r for r in rows if r['source'] == 'immowelt')['same_as'], leader['url'])
        with store.db() as conn:
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT url FROM outbox')], [leader['url']])

    def test_the_twin_that_fits_leads_and_is_mailed_when_the_first_one_is_too_dear(self):
        flat_search = self.create(
            sources=['immoscout24', 'immowelt'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': []}
        )
        with store.db() as conn:
            store.put_setting(conn, 'recipients', json.dumps(['a@example.com']))
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        place = {'place': 'Heinrichstraße 12, 64283 Darmstadt'}
        pages.save_result(flat_search, 'immoscout24', [], 0, time.time())
        pages.save_result(flat_search, 'immowelt', [], 0, time.time())
        dear = self.card(1, rent=1305, **place)  # above the search's 1.300 €
        pages.save_result(flat_search, 'immoscout24', [dear], len([dear]), time.time())
        fitting = Listing.from_card('immowelt', {'url': 'https://www.immowelt.de/expose/x', 'title': 'Wohnung zur Miete',
                                                 'rent': 1290, 'area': 60, 'rooms': 2, **place})  # fmt: skip
        pages.save_result(flat_search, 'immowelt', [fitting], len([fitting]), time.time() + 60)
        rows = {r['url']: r for r in catalog.listings(flat_search)}
        self.assertEqual((rows[fitting.url]['same_as'], rows[fitting.url]['copy']), (None, False))
        self.assertEqual((rows[dear.url]['same_as'], rows[dear.url]['copy']), (fitting.url, True))
        with store.db() as conn:
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT url FROM outbox')], [fitting.url])

    def test_the_fitting_twin_is_mailed_while_the_first_one_is_still_unclear(self):
        flat_search = self.create(
            sources=['immoscout24', 'wg-gesucht'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': ['WBS']}
        )
        with store.db() as conn:
            store.put_setting(conn, 'recipients', json.dumps(['a@example.com']))
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        place = {'place': 'Heinrichstraße 12, 64283 Darmstadt'}
        pages.save_result(flat_search, 'immoscout24', [], 0, time.time())
        pages.save_result(flat_search, 'wg-gesucht', [], 0, time.time())
        first = self.card(1, **place)
        pages.save_result(flat_search, 'immoscout24', [first], 1, time.time())
        twin = Listing.from_card('wg-gesucht', {'url': 'https://www.wg-gesucht.de/12345.html', 'title': 'Wohnung zur Miete',
                                                'rent': 1100, 'area': 60, 'rooms': 2, **place})  # fmt: skip
        pages.save_result(flat_search, 'wg-gesucht', [twin], 1, time.time() + 60)
        with store.db() as conn:  # the twin's detail page is read first
            conn.execute("UPDATE listing_details SET state='done', body='{}' WHERE url=?", (twin.url,))
        outbox.queue_mails()
        with store.db() as conn:  # then the first one's: it needs a WBS
            conn.execute(
                "UPDATE listing_details SET state='done', body=? WHERE url=?",
                (json.dumps({'traits': ['WBS']}), first.url),
            )
        outbox.queue_mails()
        with store.db() as conn:
            self.assertEqual([r[0] for r in conn.execute('SELECT url FROM outbox')], [twin.url])

    def test_a_copy_queued_before_its_twin_was_recognised_is_not_mailed(self):
        flat_search = self.create(
            sources=['immoscout24', 'immowelt'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': []}
        )
        with store.db() as conn:
            store.put_setting(conn, 'recipients', json.dumps(['a@example.com']))
            store.put_setting(conn, 'mail_enabled:wohnung', '1')
        place = {'place': 'Heinrichstraße 12, 64283 Darmstadt'}
        pages.save_result(flat_search, 'immoscout24', [], 0, time.time())
        pages.save_result(flat_search, 'immowelt', [], 0, time.time())
        pages.save_result(
            flat_search, 'immoscout24', [self.card(1, **place)], len([self.card(1, **place)]), time.time()
        )
        copy = Listing.from_card('immowelt', {'url': 'https://www.immowelt.de/expose/x', 'title': 'Wohnung zur Miete',
                                              'rent': 1100, 'area': 60, 'rooms': 2, **place})  # fmt: skip
        pages.save_result(flat_search, 'immowelt', [copy], len([copy]), time.time() + 60)
        with store.db() as conn:
            conn.execute("UPDATE listing_details SET state='done', body='{}'")
            for url in (copy.url, self.card(1).url):  # both queued while the twin was not known yet
                conn.execute(
                    'INSERT INTO outbox(search_id,url,price,created_at) VALUES (?,?,0,0)', (flat_search['id'], url)
                )
            entries = outbox.take_pending(conn)
        self.assertEqual([offer['url'] for _, offer, _ in entries], [self.card(1).url])

    def test_nicht_dieselbe_wohnung_separates_the_listings(self):
        flat_search = self.create(
            sources=['immoscout24', 'immowelt'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': []}
        )
        place = {'place': 'Heinrichstraße 12, 64283 Darmstadt'}
        pages.save_result(
            flat_search, 'immoscout24', [self.card(1, **place)], len([self.card(1, **place)]), time.time()
        )
        copy = Listing.from_card('immowelt', {'url': 'https://www.immowelt.de/expose/x', 'title': 'Wohnung zur Miete',
                                              'rent': 1100, 'area': 60, 'rooms': 2, **place})  # fmt: skip
        pages.save_result(flat_search, 'immowelt', [copy], len([copy]), time.time() + 60)
        leader = self.card(1).url
        self.assertEqual(next(r for r in catalog.listings(flat_search) if r['url'] == copy.url)['same_as'], leader)
        response = self.client.post('/api/separate', json={'search_id': flat_search['id'], 'url': leader})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(all(r['same_as'] is None and not r['also'] for r in catalog.listings(flat_search)))
        missing = self.client.post(
            '/api/separate', json={'search_id': flat_search['id'], 'url': 'https://nowhere.example'}
        )
        self.assertEqual(missing.status_code, 404)

    def test_the_hit_list_shows_the_twin_still_listed(self):
        flat_search = self.create(
            sources=['immoscout24', 'immowelt'], filters={'min_area': 40, 'min_rooms': 2, 'exclusions': []}
        )
        place = {'place': 'Heinrichstraße 12, 64283 Darmstadt'}
        old = time.time() - 3 * 86400
        pages.save_result(flat_search, 'immoscout24', [self.card(1, **place)], len([self.card(1, **place)]), old)
        copy = Listing.from_card('immowelt', {'url': 'https://www.immowelt.de/expose/x', 'title': 'Wohnung zur Miete',
                                              'rent': 1100, 'area': 60, 'rooms': 2, **place})  # fmt: skip
        pages.save_result(flat_search, 'immowelt', [copy], len([copy]), time.time())
        rows = {r['url']: r for r in catalog.listings(flat_search)}
        first, shown = rows[self.card(1).url], rows[copy.url]
        self.assertEqual((first['same_as'], first['copy']), (copy.url, False))  # gone from the portal
        self.assertEqual((shown['same_as'], shown['copy'], shown['also']), (None, True, ['immoscout24']))


class FlatMailCardTests(unittest.TestCase):
    def test_the_card_names_the_district_and_offers_every_portal(self):
        from suchalarm import mailer

        search = {'kind': 'wohnung', 'query': 'Darmstadt', 'max_price': 130000}
        flat = {'url': 'https://a.example/1', 'title': 'Helle Wohnung', 'place': 'Heinrichstraße 12, 64283 Darmstadt',
                'price': 98000, 'estimated': True, 'area': 62, 'rooms': 2, 'source': 'immoscout24',
                'twins': [{'source': 'immowelt', 'url': 'https://b.example/2', 'name': 'Immowelt'}]}  # fmt: skip
        message = mailer.compose_digest([(search, flat)], ['a@example.com'], 'b1')
        html = message.get_body(('html',)).get_content()
        for part in (
            '>Darmstadt<',
            'Heinrichstraße 12, 64283',
            '≈ 980,00 €',
            'Bei ImmoScout24 öffnen',
            'Bei Immowelt öffnen',
        ):
            self.assertIn(part, html)
        self.assertIn('Auch bei Immowelt: https://b.example/2', message.get_body(('plain',)).get_content())


if __name__ == '__main__':
    unittest.main()
