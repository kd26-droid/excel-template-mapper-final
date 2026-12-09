"""
Element14 / Farnell / Newark API client for MPN validation.
"""
import logging
import os
import re

import requests
from django.core.cache import cache

from .provider_errors import ProviderUnavailable, classify_http_failure, format_provider_specs, pack_entry, ELEMENT14_NON_SPEC_LABELS

logger = logging.getLogger(__name__)


class Element14Client:
    """Element14 Product Search client."""

    API_BASE = "https://api.element14.com/catalog/products"

    def __init__(self, credentials=None, allow_env_fallback=True):
        credentials = credentials or {}
        self.api_key = credentials.get('api_key') or (os.environ.get('ELEMENT14_API_KEY') if allow_env_fallback else None)
        self.store_id = os.environ.get('ELEMENT14_STORE_ID', 'in.element14.com')
        if not self.api_key:
            logger.warning("ELEMENT14_API_KEY not configured")

    @staticmethod
    def normalize_mpn(mpn: str) -> str:
        if not mpn:
            return ""
        s = str(mpn).replace('\u00A0', ' ').strip().lower()
        s = s.replace(' ', '').replace('-', '')
        s = re.sub(r'[^\w]+$', '', s)
        for suf in ['g4', 't1', 'tr', 'reel', 'ct']:
            if s.endswith(suf):
                s = s[:-len(suf)]
        return s

    def search_keyword(self, mpn: str):
        if not self.api_key:
            return None

        params = {
            'term': f'manuPartNum:{mpn}',
            'storeInfo.id': self.store_id,
            'resultsSettings.offset': 0,
            'resultsSettings.numberOfResults': 10,
            # 'large', not 'medium': same call and same quota, but it is the only
            # response group that carries attributes[] - the parametric
            # specs - along with countryOfOrigin and the product image.
            'resultsSettings.responseGroup': 'large',
            'callInfo.responseDataFormat': 'json',
            'callInfo.apiKey': self.api_key,
        }

        try:
            logger.debug("ELEMENT14_API: searching MPN %s", mpn)
            resp = requests.get(self.API_BASE, params=params, timeout=30)
            # A failure that means we never got an answer must not look like
            # "no match" — otherwise an exhausted key reads as a clean run.
            unavailable = classify_http_failure(
                'element14', resp.status_code, resp.headers.get('Retry-After')
            )
            if unavailable:
                raise unavailable
            resp.raise_for_status()
            return resp.json()
        except ProviderUnavailable:
            raise
        except Exception as exc:
            logger.error("ELEMENT14_API: error for '%s': %s", mpn, exc)
            return None

    def _products_from_response(self, result):
        if not isinstance(result, dict):
            return []
        nested = result.get('manufacturerPartNumberSearchReturn')
        if isinstance(nested, dict):
            result = nested
        products = result.get('products')
        if isinstance(products, list):
            return products
        product = result.get('product')
        if isinstance(product, list):
            return product
        if isinstance(product, dict):
            return [product]
        return []

    def validate_mpn(self, mpn: str):
        if not mpn or not self.api_key:
            return None

        mpn_norm = self.normalize_mpn(mpn)
        cache_key = f"element14:mpn:{self.store_id}:{mpn_norm}"
        from ..models import ProviderMpnCache, is_current_provider_result
        persistent = ProviderMpnCache.get_cached_result('element14', mpn_norm, self.store_id)
            # A cached answer from before specs were collected cannot answer
            # the question now being asked, so it is a miss, not a hit. Re-fetched
            # once per MPN as each is next used, rather than wiping the cache and
            # paying for every part again at once.
        if is_current_provider_result(persistent):
            cache.set(cache_key, persistent, timeout=60 * 60 * 24)
            return persistent

        cached = cache.get(cache_key)
        if is_current_provider_result(cached):
            ProviderMpnCache.store_result('element14', mpn_norm, cached, self.store_id)
            return cached

        result = self.search_keyword(mpn)
        if not result:
            return None

        products = self._products_from_response(result)
        if not products:
            res = {
                'valid': False,
                'canonical_mpn': None,
                'all_canonical_mpns': [],
                'element14_part_number': None,
                'lifecycle': None,
                'category': None,
                'specs': '',
                'manufacturer': '',
            }
            cache.set(cache_key, res, timeout=60 * 60 * 24)
            ProviderMpnCache.store_result('element14', mpn_norm, res, self.store_id)
            return res

        first = products[0]
        candidates = []
        for product in products[:10]:
            candidate = product.get('translatedManufacturerPartNumber') or product.get('manufacturerPartNumber') or product.get('sku')
            if candidate:
                candidates.append(candidate)

        canonical = candidates[0] if candidates else None
        valid = self.normalize_mpn(canonical) == mpn_norm if canonical else False
        category = (
            first.get('categoryName')
            or first.get('displayName')
            or first.get('productStatus')
            or None
        )

        # Element14 lists each pack as its own SKU ("4164089" cut tape,
        # "4155078" full reel), saying which in unitOfMeasure.
        same_mpn = [
            product for product in products
            if self.normalize_mpn(product.get('translatedManufacturerPartNumber')
                                  or product.get('manufacturerPartNumber') or '') == mpn_norm
        ] if valid else []
        attribute_values = {
            str(attribute.get('attributeLabel') or '').strip().lower(): attribute.get('attributeValue')
            for attribute in first.get('attributes') or []
        }
        datasheets = first.get('datasheets') or []

        res = {
            'valid': valid,
            'canonical_mpn': canonical if valid else None,
            'all_canonical_mpns': candidates if valid else [],
            'element14_part_number': first.get('sku') or first.get('id'),
            # Taken as the API gives it. Element14 writes the whole title -
            # "KYOCERA AVX - 06035A221JAT2A - SMD Multilayer Ceramic Capacitor"
            # - so it reads longer than the other two, manufacturer and part
            # number included.
            'description': str(first.get('displayName') or '').strip(),
            'lifecycle': {
                'status': first.get('productStatus') or 'Unknown',
                'endOfLife': None,
                'discontinued': None,
            } if valid else None,
            'category': category if valid else None,
            # Element14 puts compliance and housekeeping flags in the same
            # array as the real specs, so they are dropped by name.
            # brandName is the manufacturer; vendorName is who sells it.
            'manufacturer': str(first.get('brandName') or '').strip(),
            'specs': format_provider_specs(
                (attribute.get('attributeLabel'), attribute.get('attributeValue'))
                for attribute in first.get('attributes') or []
                if str(attribute.get('attributeLabel') or '').strip().lower()
                not in ELEMENT14_NON_SPEC_LABELS
            ),
            # One SKU per pack, each with its own prices. The India store
            # prices in rupees; the API does not name the currency.
            'packs': [
                pack_entry(
                    product.get('translatedManufacturerPartNumber') or product.get('manufacturerPartNumber'),
                    [match.group(1)],
                    product.get('translatedMinimumOrderQuality'),
                    [[step.get('from'), step.get('cost')] for step in product.get('prices') or []],
                    'INR' if str(self.store_id).startswith('in.') else '',
                )
                for product in same_mpn
                for match in [re.search(r'SUPPLIED (?:ON|IN|AS) ([^)]+)',
                                        str(product.get('unitOfMeasure') or ''), re.I)]
                if match
            ],
            'media': format_provider_specs([
                ('Datasheet', (datasheets[0] or {}).get('url') if datasheets else ''),
                ('RoHS', first.get('rohsStatusCode')),
                ('MSL', attribute_values.get('msl')),
                ('ECCN', attribute_values.get('useccn')),
                ('Tariff code', attribute_values.get('tariffcode')),
                ('SVHC', attribute_values.get('svhc')),
            ]) if valid else '',
        }
        cache.set(cache_key, res, timeout=60 * 60 * 24)
        ProviderMpnCache.store_result('element14', mpn_norm, res, self.store_id)
        return res
