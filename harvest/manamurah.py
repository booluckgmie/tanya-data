"""ManaMurah adapter: pointers to https://manamurah.com, an independent consumer-price site built on the
government KPDN PriceCatcher programme (and FAMA's daily prices).

VERIFIED (read directly): the site's own https://manamurah.com/llms.txt, its MCP server card and its public JSON API,
which describe what each section holds. Page text on /kategori and /rangkaian sits behind a bot challenge, so those
pages are described from llms.txt and not read. No price value is stored here: this registry holds metadata only.

ManaMurah is not an agency. The records name KPDN (and FAMA) as the source agency, record ManaMurah as the
independent publisher, and set the reliability tier to 3: check headline prices against the official PriceCatcher
dataset (`pricecatcher` in this registry). Standard library only.
"""
API = 'https://manamurah.com/api/v2/mcp/'
SITE = 'https://manamurah.com'
LICENCE = {'name': 'Open Data Licence (Malaysia) for the underlying PriceCatcher data; ManaMurah asks for credit and a link back',
           'url': SITE + '/terms', 'basis': 'stated in ManaMurah llms.txt and terms'}
PUBLISHER = {'name': 'ManaMurah (independent project)', 'official': False,
             'note': 'Aggregates KPDN PriceCatcher and FAMA prices. Not published by either agency.'}
CAVEAT = ('Compiled by the independent ManaMurah project from KPDN PriceCatcher (and FAMA for the daily fresh-produce series), '
          'not by the agency. Weekly averages rest on however many shops reported that week, so items with few shops can swing sharply. '
          'ManaMurah asks users to credit it and link back, and does not allow automated scraping of its pages outside its MCP server and API '
          'within their rate limits. Check headline prices against the official PriceCatcher dataset before citing.')
BASIS = 'independent publisher: aggregates KPDN PriceCatcher prices, not published by the agency'


def rec(rid, kind, en, ms, desc_en, desc_ms, agencies, pages, access, freq, geo, begin, related=(), raw=('KPDN', 'ManaMurah')):
    return {
        'kind': kind, 'id': rid, 'title': {'en': en, 'ms': ms}, 'description': {'en': desc_en, 'ms': desc_ms},
        'category': {'en': 'Prices', 'ms': 'Harga', 'sub': 'Consumer prices'},
        'portals': ['manamurah'], 'agencies': agencies, 'tier': 3, 'tier_basis': BASIS, 'publisher': PUBLISHER,
        'access': access, 'pages': pages, 'licence': LICENCE, 'frequency': freq, 'geography': geo, 'geography_inferred': [],
        'demography': [], 'coverage': {'begin': begin, 'end': None}, 'data_as_of': None, 'last_updated': None, 'next_update': None,
        'columns': [], 'join_keys': [], 'methodology': 'Prices are collected daily by KPDN enumerators and the public through PriceCatcher and published as weekly averages (per ManaMurah).',
        'caveats': CAVEAT, 'related': list(related), 'see_also': [], 'source_agencies_raw': list(raw),
    }


def build_manamurah(ag, log):
    kpdn, _, _ = ag.resolve(['kpdn'])
    fama, _, _ = ag.resolve(['fama'])
    rel = ['pricecatcher', 'lookup_item', 'lookup_premise']
    page = lambda p: [{'portal': 'manamurah', 'url': SITE + p}]
    api = lambda q: [{'type': 'api', 'url': API + q, 'label': 'ManaMurah API (JSON)'}]
    out = [
        rec('manamurah:risikan_harga', 'dashboard', 'Price watch: weekly grocery price movement (ManaMurah)', 'Risikan Harga: pergerakan harga barang dapur mingguan (ManaMurah)',
            'Weekly movement in grocery prices across Malaysia: a heatmap by state and category, the national trend since 2022, cost of a typical meal and a shopping-list total, from KPDN PriceCatcher.',
            'Pergerakan harga barang dapur mingguan di seluruh Malaysia: peta haba negeri dan kategori, trend nasional, kos hidangan dan senarai belian daripada PriceCatcher.',
            kpdn, page('/dataviz'), api('top_movers?period=monthly&limit=5'), 'WEEKLY', ['NATIONAL', 'STATE'], 2022, rel),
        rec('manamurah:kategori', 'dashboard', 'Prices by item category (ManaMurah)', 'Harga mengikut kategori barang (ManaMurah)',
            'Shop prices grouped by item category (rice, chicken, vegetables, cooking oil and more), with price change over 1, 3, 6 and 12 months, from KPDN PriceCatcher.',
            'Harga barang dikumpulkan mengikut kategori, dengan perubahan harga 1, 3, 6 dan 12 bulan, daripada PriceCatcher KPDN.',
            kpdn, page('/kategori'), api('category_trends?months=12&scope=national'), 'WEEKLY', ['NATIONAL', 'STATE', 'DISTRICT'], 2022, rel),
        rec('manamurah:rangkaian', 'dashboard', 'Prices by retail chain (ManaMurah)', 'Harga mengikut rangkaian runcit (ManaMurah)',
            'Prices aggregated by retail chain (hypermarkets, supermarkets, minimarkets, sundry shops, wet markets), so one chain can be compared with another, from KPDN PriceCatcher.',
            'Harga dikumpulkan mengikut rangkaian runcit (hipermarket, pasar raya, mini market, kedai runcit, pasar basah) untuk membandingkan satu rangkaian dengan yang lain, daripada PriceCatcher KPDN.',
            kpdn, page('/rangkaian'), api('list_chains'), 'WEEKLY', ['NATIONAL', 'STATE'], 2022, rel),
        rec('manamurah:fama_daily', 'dashboard', 'FAMA daily fresh-produce prices (ManaMurah)', 'Harga harian FAMA bagi hasil segar (ManaMurah)',
            "National retail prices of about 40 fresh items (vegetables, fruit, onions, chicken, eggs) from FAMA's daily price guide, with 7-day moves and farm-gate and wholesale prices on each item page. A separate source from PriceCatcher.",
            'Harga runcit kebangsaan kira-kira 40 barang segar daripada Panduan Harga Harian FAMA, dengan pergerakan 7 hari serta harga ladang dan borong. Sumber berasingan daripada PriceCatcher.',
            fama, page('/fama'), api('fama_top_movers?level=RUNCIT&grain=national&days=7&limit=5'), 'DAILY', ['NATIONAL', 'STATE'], None, (), ('FAMA', 'ManaMurah')),
        rec('api:manamurah_api', 'api', 'ManaMurah price API and MCP server: item prices, shop comparisons, trends and movers', 'API dan pelayan MCP ManaMurah: harga barang, perbandingan kedai, trend dan pergerakan',
            'Public read-only JSON API and MCP server (15 tools) over KPDN PriceCatcher and FAMA prices: find the cheapest shop near a place, price history and change by item, category trends, top movers, region gaps (Semenanjung and Borneo) and basket cost.',
            'API JSON awam (baca sahaja) dan pelayan MCP (15 alat) untuk harga PriceCatcher KPDN dan FAMA: kedai termurah berhampiran, sejarah dan perubahan harga, trend kategori, pergerakan terbesar, jurang wilayah dan kos bakul.',
            kpdn, [{'portal': 'manamurah', 'url': SITE + '/llms.txt'}], api('list_chains') + [{'type': 'api', 'url': 'https://mcp.manamurah.com/mcp', 'label': 'MCP server (streamable HTTP)'}],
            'WEEKLY', ['NATIONAL', 'STATE', 'DISTRICT'], 2022, rel),
    ]
    log('ManaMurah: %d pointer records' % len(out))
    return out
