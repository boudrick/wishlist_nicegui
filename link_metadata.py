"""Lecture des informations d'une page d'achat (titre, image, site, prix).

Sert à préremplir les champs encore vides du formulaire de cadeau à
partir du lien du site marchand. Uniquement la bibliothèque standard :
``urllib`` pour la requête et ``html.parser`` pour l'analyse, afin de ne
rien ajouter aux dépendances du site.

La lecture est volontairement prudente :

- seules les URL http(s) publiques sont acceptées (pas d'adresse
  interne, ni de redirection vers une adresse interne) ;
- taille de réponse et temps de chargement limités ;
- toute erreur renvoie ``None`` plutôt que de faire échouer la page.
"""

import http.client
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser

USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/605.1.15 (KHTML, like Gecko) '
    'Version/17.0 Safari/605.1.15'
)
REQUEST_TIMEOUT = 6
MAX_BYTES = 512 * 1024

# Meta qui contiennent un prix (dans l'ordre de préférence).
_PRICE_META_KEYS = (
    'product:price:amount',
    'og:price:amount',
    'product:sale_price:amount',
    'price',
)
_CURRENCY_META_KEYS = (
    'product:price:currency',
    'og:price:currency',
    'pricecurrency',
)
_CHARSET_RE = re.compile(rb'charset\s*=\s*["\']?([\w-]+)', re.I)


# ============================================================
# Réseau
# ============================================================
def _normalize_url(url):
    """Complète le schéma manquant et retire le fragment."""
    value = str(url or '').strip()
    if not value:
        return ''
    if value.startswith('//'):
        value = 'https:' + value
    elif '://' not in value:
        value = 'https://' + value
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        return ''
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        return ''
    return urllib.parse.urlunsplit(parts._replace(fragment=''))


def _is_public_host(host):
    """Vrai si le nom se résout uniquement vers des adresses publiques."""
    host = str(host or '').strip('[]').split('%')[0]
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        address = str(info[4][0]).split('%')[0]
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def _is_safe_url(url):
    """Refuse les schémas exotiques et les adresses internes."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ('http', 'https'):
        return False
    if not parts.hostname:
        return False
    if parts.hostname.lower() in ('localhost', 'localhost.localdomain'):
        return False
    return _is_public_host(parts.hostname)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Vérifie chaque redirection avant de la suivre."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _is_safe_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _detect_charset(raw):
    match = _CHARSET_RE.search(raw[:4096])
    if match:
        return match.group(1).decode('ascii', 'ignore')
    return ''


def _decode(raw, charset):
    for encoding in (charset, 'utf-8', 'cp1252', 'latin-1'):
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode('utf-8', errors='replace')


# ============================================================
# Analyse HTML
# ============================================================
class _PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.title = ''
        self.image_src = ''
        self.json_ld = []
        self._title_parts = []
        self._in_title = False
        self._in_json_ld = False
        self._script_parts = []

    def handle_starttag(self, tag, attrs):
        attributes = {str(k).lower(): (v or '') for k, v in attrs}
        if tag == 'meta':
            key = (attributes.get('property') or attributes.get('name')
                   or attributes.get('itemprop') or '').strip().lower()
            content = attributes.get('content', '').strip()
            if key and content and key not in self.meta:
                self.meta[key] = content
        elif tag == 'link':
            rel = attributes.get('rel', '').lower()
            href = attributes.get('href', '').strip()
            if 'image_src' in rel and href and not self.image_src:
                self.image_src = href
        elif tag == 'title':
            self._in_title = True
        elif tag == 'script':
            self._in_json_ld = 'ld+json' in attributes.get('type', '').lower()
            self._script_parts = []

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_data(self, data):
        if self._in_title:
            self._title_parts.append(data)
        if self._in_json_ld:
            self._script_parts.append(data)

    def handle_endtag(self, tag):
        if tag == 'title':
            self._in_title = False
            if not self.title:
                self.title = ' '.join(''.join(self._title_parts).split())
        elif tag == 'script':
            if self._in_json_ld:
                raw = ''.join(self._script_parts).strip()
                if raw and len(self.json_ld) < 12:
                    self.json_ld.append(raw)
            self._in_json_ld = False
            self._script_parts = []


def _parse_html(html):
    parser = _PageParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # page HTML invalide : on garde ce qui a été lu
        pass
    return parser


# ============================================================
# Données structurées (JSON-LD)
# ============================================================
def _json_ld_products(blocks):
    """Liste les objets JSON-LD de type Product (y compris @graph)."""
    products = []
    pending = []
    for raw in blocks:
        try:
            pending.append(json.loads(raw))
        except ValueError:
            continue
    while pending:
        node = pending.pop(0)
        if isinstance(node, list):
            pending.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        types = node.get('@type')
        types = types if isinstance(types, list) else [types]
        if any(isinstance(t, str) and 'product' in t.lower()
               for t in types):
            products.append(node)
        for key in ('@graph', 'hasVariant', 'itemListElement'):
            value = node.get(key)
            if isinstance(value, (dict, list)):
                pending.append(value)
    return products


def _text(value):
    return str(value).strip() if value not in (None, '') else ''


def _image_from(value):
    """Extrait une URL d'image depuis les différentes formes JSON-LD."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return (_image_from(value.get('url'))
                or _image_from(value.get('contentUrl')))
    if isinstance(value, list):
        for item in value:
            found = _image_from(item)
            if found:
                return found
    return ''


def _offer_price(offers):
    """(prix, devise) depuis ``offers``, ou (None, '')."""
    if isinstance(offers, list):
        for offer in offers:
            price, currency = _offer_price(offer)
            if price is not None:
                return price, currency
        return None, ''
    if not isinstance(offers, dict):
        return None, ''
    price = offers.get('price')
    if price in (None, ''):
        price = offers.get('lowPrice')
    if price in (None, ''):
        spec = offers.get('priceSpecification')
        if isinstance(spec, dict):
            price = spec.get('price')
    if price in (None, ''):
        return None, ''
    return price, _text(offers.get('priceCurrency')).upper()


# ============================================================
# Prix / nom de site
# ============================================================
def _parse_price(value):
    """Convertit « 1 234,56 € », « $19.99 », 29.99… en float."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 2)
    text = str(value).replace('\u00a0', ' ').replace('\u202f', ' ')
    keep = re.sub(r'[^\d., ]', '', text).strip()
    if not keep:
        return None
    last = max(keep.rfind('.'), keep.rfind(','))
    decimals = ''
    integer = keep
    if last != -1:
        after = re.sub(r'\D', '', keep[last + 1:])
        if 1 <= len(after) <= 2:
            integer = keep[:last]
            decimals = after
    integer = re.sub(r'\D', '', integer)
    if not integer and not decimals:
        return None
    try:
        return round(float(f'{integer or 0}.{decimals or 0}'), 2)
    except ValueError:
        return None


def _site_from_url(url):
    host = (urllib.parse.urlsplit(url).hostname or '').lower()
    parts = [p for p in host.split('.') if p]
    if parts and parts[0] == 'www':
        parts = parts[1:]
    if not parts:
        return ''
    return parts[0].replace('-', ' ').title()


def _strip_site_suffix(title, *site_names):
    """Retire « … | Amazon » / « … - Fnac » de la fin du titre."""
    low = title.casefold()
    for site in site_names:
        site = _text(site).casefold()
        if not site:
            continue
        for separator in (' | ', ' – ', ' — ', ' - ', ' · ', ' :: '):
            if low.endswith(separator + site):
                candidate = title[:-(len(separator) + len(site))].strip()
                if len(candidate) > 3:
                    return candidate
    return title


# ============================================================
# Assemblage
# ============================================================
def _build_info(url, parser):
    meta = parser.meta
    product = (_json_ld_products(parser.json_ld) or [None])[0]

    title = ''
    image = ''
    price = None
    currency = ''
    if product:
        title = _text(product.get('name'))
        image = _image_from(product.get('image'))
        price, currency = _offer_price(product.get('offers'))

    if not title:
        title = (_text(meta.get('og:title'))
                 or _text(meta.get('twitter:title'))
                 or parser.title)
    if not image:
        image = (_text(meta.get('og:image'))
                 or _text(meta.get('og:image:url'))
                 or _text(meta.get('twitter:image'))
                 or parser.image_src)

    site = (_text(meta.get('og:site_name'))
            or _text(meta.get('application-name')))
    domain = _site_from_url(url)
    site = site or domain

    if price is None:
        for key in _PRICE_META_KEYS:
            if meta.get(key):
                price = _parse_price(meta[key])
                break
    else:
        price = _parse_price(price)
    if not currency:
        for key in _CURRENCY_META_KEYS:
            if meta.get(key):
                currency = _text(meta[key]).upper()
                break

    if image:
        try:
            image = urllib.parse.urljoin(url, image)
        except ValueError:
            image = ''

    title = _strip_site_suffix(title, site, domain)
    normalized = _normalize_url(url) or url
    return {
        'url': normalized,
        'title': title,
        'image': image,
        'site': site,
        'price': price,
        'currency': currency,
    }


def fetch_link_metadata(url):
    """Retourne les infos de la page, ou ``None`` si illisible.

    Résultat : ``{'url', 'title', 'image', 'site', 'price', 'currency'}``
    (les valeurs absentes sont des chaînes vides ou ``None``).
    """
    normalized = _normalize_url(url)
    if not normalized or not _is_safe_url(normalized):
        return None

    request = urllib.request.Request(normalized, headers={
        'User-Agent': USER_AGENT,
        'Accept': 'text/html,application/xhtml+xml;q=0.9,*/*;q=0.5',
        'Accept-Language': 'fr-FR,fr;q=0.9,en;q=0.7',
    })
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    try:
        with opener.open(request, timeout=REQUEST_TIMEOUT) as response:
            content_type = (response.headers.get('Content-Type') or '').lower()
            charset = response.headers.get_content_charset()
            raw = response.read(MAX_BYTES)
    except (urllib.error.URLError, http.client.HTTPException,
            OSError, ValueError):
        return None

    if (content_type and 'html' not in content_type
            and 'xml' not in content_type):
        return None

    text = _decode(raw, charset or _detect_charset(raw))
    return _build_info(normalized, _parse_html(text))
