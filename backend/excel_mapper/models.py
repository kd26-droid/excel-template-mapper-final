# models.py

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
import json
import threading
import uuid
from datetime import timedelta
from rapidfuzz import fuzz
import logging

logger = logging.getLogger(__name__)
_MPN_CACHE_WRITE_LOCK = threading.Lock()
# How long a cached distributor lookup stays servable. Reads filter on it, so an
# expired row is ignored rather than deleted, and the next lookup overwrites it.
# 24h meant a sheet revisited the next day re-hit every provider API; part data
# does not churn nearly that fast.
MPN_CACHE_TTL = timedelta(days=14)

class MappingTemplate(models.Model):
    name = models.CharField(max_length=200)
    # Whose templates these are. FactWise's entity_id is the stable key; the
    # name is carried alongside so a list is readable without a lookup, exactly
    # as EditorDefaultSettings already does it.
    #
    # Blank means SHARED. Every template saved before scoping existed has no
    # entity, and deleting or reassigning them would lose work nobody asked us
    # to touch - so blank-entity rows stay visible to everyone, and a caller
    # with no entity (the app opened outside FactWise 4.0) still sees them.
    entity_id = models.CharField(max_length=120, blank=True, default='', db_index=True)
    entity_name = models.CharField(max_length=200, blank=True, default='', db_index=True)
    description = models.TextField(blank=True, null=True)
    template_headers = models.JSONField()  # List of template column names
    source_headers = models.JSONField()    # List of source column names used when created
    mappings = models.JSONField()          # Dict: {template_col: source_col}
    formula_rules = models.JSONField(default=list, blank=True)  # Formula rules for auto-tagging
    factwise_rules = models.JSONField(default=list, blank=True)  # Factwise ID rules
    default_values = models.JSONField(default=dict, blank=True)  # Default values for unmapped fields
    # Conditional default-value rules set on the mapping page:
    # {target_col: {column, operator, compare, then, else}}. Kept separate from
    # default_values because that field is a flat {field: string} map and the many
    # readers of it would break on a dict value.
    default_value_rules = models.JSONField(default=dict, blank=True)
    mpn_validation_metadata = models.JSONField(default=dict, blank=True)  # MPN validation metadata
    # Answers from the BOM structure gate, so reusing a template on the same
    # customer's next file does not re-ask which sheet is a BOM, whether it has
    # levels, or which column holds them. The identity half — finished good code,
    # sub-BOM part numbers — describes one specific assembly, so it is stored but
    # only replayed when it still fits the new sheet.
    bom_structure = models.JSONField(default=dict, blank=True)
    # Dynamic column counts
    tags_count = models.IntegerField(default=3)  # Number of Tags columns
    spec_pairs_count = models.IntegerField(default=3)  # Number of Specification Name/Value pairs
    customer_id_pairs_count = models.IntegerField(default=1)  # Number of Customer ID Name/Value pairs
    session_id = models.CharField(max_length=100)  # Original session ID
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    usage_count = models.IntegerField(default=0)
    
    class Meta:
        ordering = ['-created_at']
        db_table = 'excel_mapper_mapping_template'
        # One name per entity, not one name globally. Shared rows
        # (blank entity) still collide with each other, which is the
        # old behaviour and what we want for them.
        unique_together = [('entity_id', 'name')]
    
    def __str__(self):
        return self.name
    
    def increment_usage(self):
        """Increment usage count when template is used"""
        self.usage_count += 1
        self.save(update_fields=['usage_count'])
    
    def apply_to_headers(self, new_source_headers):
        """
        Apply this template's mappings to new source headers.
        Returns both old and new format results for backward compatibility
        """
        applied_mappings_dict = {}  # Old format for backward compatibility
        applied_mappings_list = []  # New format preserving duplicates
        mapping_confidence = {}

        # Handle different mapping formats
        if isinstance(self.mappings, list):
            # Direct list format (new format without wrapper)
            mappings_to_process = self.mappings
        elif isinstance(self.mappings, dict) and 'new_format' in self.mappings:
            # New format with wrapper - process ALL mappings
            mappings_to_process = self.mappings['new_format']
        else:
            mappings_to_process = None

        # Explicit saved mappings are user intent. Formula rules are applied to
        # the next available target during template application, so do not drop
        # direct Tag/Tag_N mappings here; doing so makes restored templates drift.

        # Process list-based mappings (both direct list and new_format)
        if mappings_to_process:
            logger.info(f"🔍 [TEMPLATE_MATCH] Processing {len(mappings_to_process)} mappings")
            for idx, mapping_item in enumerate(mappings_to_process):
                template_col = mapping_item.get('target', '')
                original_source_col = mapping_item.get('source', '')

                logger.info(f"🔍 [TEMPLATE_MATCH] Mapping {idx+1}/{len(mappings_to_process)}: '{original_source_col}' → '{template_col}'")

                matched_source_col = None
                confidence = 0.0

                # First try exact match
                if original_source_col in new_source_headers:
                    matched_source_col = original_source_col
                    confidence = 1.0  # Perfect match
                    logger.info(f"🔍 [TEMPLATE_MATCH]   ✅ EXACT match found: '{matched_source_col}'")
                else:
                    # Try fuzzy matching
                    logger.info(f"🔍 [TEMPLATE_MATCH]   ⚠️  No exact match, trying fuzzy matching...")
                    best_match, match_confidence = self._find_best_match(original_source_col, new_source_headers)
                    if best_match and match_confidence > 0.7:  # 70% confidence threshold
                        matched_source_col = best_match
                        confidence = match_confidence
                        logger.info(f"🔍 [TEMPLATE_MATCH]   ✅ FUZZY match found: '{matched_source_col}' (confidence: {confidence:.2f})")
                    else:
                        conf_str = f"{match_confidence:.2f}" if match_confidence is not None else "0.00"
                        logger.warning(f"🔍 [TEMPLATE_MATCH]   ❌ NO match found (best: '{best_match}', confidence: {conf_str})")

                # If we found a match, add to both formats
                if matched_source_col:
                    # Add to new format (preserves duplicates)
                    applied_mappings_list.append({
                        'source': matched_source_col,
                        'target': template_col
                    })
                    
                    # Add to old format (for backward compatibility, overwrites duplicates)
                    applied_mappings_dict[template_col] = matched_source_col
                    mapping_confidence[template_col] = confidence
        else:
            # Old format (dictionary)
            mappings_dict = self.mappings.get('old_format', self.mappings) if isinstance(self.mappings, dict) and 'old_format' in self.mappings else self.mappings
            for template_col, original_source_col in mappings_dict.items():
                matched_source_col = None
                confidence = 0.0
                
                # First try exact match
                if original_source_col in new_source_headers:
                    matched_source_col = original_source_col
                    confidence = 1.0  # Perfect match
                else:
                    # Try fuzzy matching
                    best_match, match_confidence = self._find_best_match(original_source_col, new_source_headers)
                    if best_match and match_confidence > 0.7:  # 70% confidence threshold
                        matched_source_col = best_match
                        confidence = match_confidence
                
                # If we found a match, add to both formats
                if matched_source_col:
                    applied_mappings_dict[template_col] = matched_source_col
                    applied_mappings_list.append({
                        'source': matched_source_col,
                        'target': template_col
                    })
                    mapping_confidence[template_col] = confidence
        
        # Calculate total template columns based on format
        if isinstance(self.mappings, list):
            # Direct list format
            total_template_columns = len(set(mapping.get('target', '') for mapping in self.mappings if isinstance(mapping, dict)))
        elif isinstance(self.mappings, dict) and 'new_format' in self.mappings:
            # New format with wrapper
            total_template_columns = len(set(mapping['target'] for mapping in self.mappings['new_format']))
        elif isinstance(self.mappings, dict):
            # Old format (dictionary)
            mappings_dict = self.mappings.get('old_format', self.mappings) if 'old_format' in self.mappings else self.mappings
            total_template_columns = len(mappings_dict)
        else:
            total_template_columns = 0
        
        return {
            'mappings': applied_mappings_dict,  # Old format for backward compatibility
            'mappings_new_format': applied_mappings_list,  # New format preserving duplicates  
            'confidence': mapping_confidence,
            'total_mapped': len(applied_mappings_dict),  # Unique columns mapped
            'total_mappings_with_duplicates': len(applied_mappings_list),  # All mappings including duplicates
            'total_template_columns': total_template_columns
        }
    
    def _find_best_match(self, target_header, available_headers):
        """Enhanced fuzzy matching with confidence score"""
        best_score = 0
        best_match = None
        
        target_normalized = target_header.lower().strip()
        
        for header in available_headers:
            header_normalized = header.lower().strip()
            
            # Try different similarity algorithms
            ratio_score = fuzz.ratio(target_normalized, header_normalized)
            token_sort_score = fuzz.token_sort_ratio(target_normalized, header_normalized)
            partial_score = fuzz.partial_ratio(target_normalized, header_normalized)
            
            # Take the best score from different algorithms
            score = max(ratio_score, token_sort_score, partial_score)
            
            if score > best_score:
                best_score = score
                best_match = header
        
        # Convert to 0-1 range
        confidence = best_score / 100.0
        
        return best_match, confidence
    
    def get_mapping_summary(self):
        """Get a summary of the mapping for display purposes"""
        # Handle both old and new database schemas
        try:
            formula_rules = getattr(self, 'formula_rules', []) or []
        except AttributeError:
            formula_rules = []
        
        try:
            default_values = getattr(self, 'default_values', {}) or {}
        except AttributeError:
            default_values = {}

        try:
            default_value_rules = getattr(self, 'default_value_rules', {}) or {}
        except AttributeError:
            default_value_rules = {}

        # Handle different mapping formats
        if isinstance(self.mappings, list):
            # Direct list format (new format without wrapper)
            mappings_list = self.mappings
            # Get unique template columns (targets)
            template_columns = list(set(mapping.get('target', '') for mapping in mappings_list if isinstance(mapping, dict)))
            # Get unique source columns  
            source_columns = list(set(mapping.get('source', '') for mapping in mappings_list if isinstance(mapping, dict)))
            total_mappings = len(mappings_list)
        elif isinstance(self.mappings, dict) and 'new_format' in self.mappings:
            # New format with wrapper
            mappings_list = self.mappings['new_format']
            # Get unique template columns (targets)
            template_columns = list(set(mapping['target'] for mapping in mappings_list))
            # Get unique source columns  
            source_columns = list(set(mapping['source'] for mapping in mappings_list))
            total_mappings = len(mappings_list)  # Count all mappings including duplicates
        elif isinstance(self.mappings, dict):
            # Old format (dictionary) or fallback
            mappings_dict = self.mappings.get('old_format', self.mappings) if 'old_format' in self.mappings else self.mappings
            template_columns = list(mappings_dict.keys())
            source_columns = list(mappings_dict.values())
            total_mappings = len(mappings_dict)
        else:
            # Fallback for unexpected formats
            template_columns = []
            source_columns = []
            total_mappings = 0
        
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description,
            'total_mappings': total_mappings,
            'template_columns': template_columns,
            'source_columns': source_columns,
            'formula_rules': formula_rules,  # Include formula rules with fallback
            'has_formulas': len(formula_rules) > 0,
            'default_values': default_values,  # Include default values with fallback
            'has_default_values': len(default_values) > 0,
            'default_value_rules': default_value_rules,  # Conditional if/else defaults
            'has_default_value_rules': len(default_value_rules) > 0,
            'factwise_rules': getattr(self, 'factwise_rules', []), # Include factwise rules
            'has_factwise_rules': len(getattr(self, 'factwise_rules', [])) > 0,
            # Column counts
            'tags_count': getattr(self, 'tags_count', 1),
            'spec_pairs_count': getattr(self, 'spec_pairs_count', 1),
            'customer_id_pairs_count': getattr(self, 'customer_id_pairs_count', 1),
            # The upload page reads this to decide whether the BOM structure gate
            # still needs to be shown for the file in hand.
            'bom_structure': getattr(self, 'bom_structure', {}) or {},
            'has_bom_structure': bool(getattr(self, 'bom_structure', {}) or {}),
            'created_at': self.created_at.isoformat(),
            'usage_count': self.usage_count
        }


class ColumnRule(models.Model):
    """A named, reusable fill/create-column operation.

    `rule` holds exactly the payload `fill_or_create_column` already accepts
    (value_mode, source_columns, condition, serial_*, ...) — the same shape a
    mapping template stores in its operation sequence. Saving one here just
    makes it reusable by name instead of only as part of a template.
    """
    name = models.CharField(max_length=200)
    # Whose templates these are. FactWise's entity_id is the stable key; the
    # name is carried alongside so a list is readable without a lookup, exactly
    # as EditorDefaultSettings already does it.
    #
    # Blank means SHARED. Every template saved before scoping existed has no
    # entity, and deleting or reassigning them would lose work nobody asked us
    # to touch - so blank-entity rows stay visible to everyone, and a caller
    # with no entity (the app opened outside FactWise 4.0) still sees them.
    entity_id = models.CharField(max_length=120, blank=True, default='', db_index=True)
    entity_name = models.CharField(max_length=200, blank=True, default='', db_index=True)
    description = models.TextField(blank=True, null=True)
    rule = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    usage_count = models.IntegerField(default=0)

    class Meta:
        ordering = ['-created_at']
        db_table = 'excel_mapper_column_rule'
        # One name per entity, not one name globally. Shared rows
        # (blank entity) still collide with each other, which is the
        # old behaviour and what we want for them.
        unique_together = [('entity_id', 'name')]

    def __str__(self):
        return self.name

    def increment_usage(self):
        self.usage_count += 1
        self.save(update_fields=['usage_count'])

    def get_summary(self):
        rule = self.rule or {}
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description,
            'rule': rule,
            'value_mode': rule.get('value_mode'),
            'target_column': rule.get('target_column'),
            'created_at': self.created_at.isoformat(),
            'usage_count': self.usage_count,
        }


class TagTemplate(models.Model):
    """
    Model for storing reusable smart tag formula rule templates
    """
    name = models.CharField(max_length=200)
    # Whose templates these are. FactWise's entity_id is the stable key; the
    # name is carried alongside so a list is readable without a lookup, exactly
    # as EditorDefaultSettings already does it.
    #
    # Blank means SHARED. Every template saved before scoping existed has no
    # entity, and deleting or reassigning them would lose work nobody asked us
    # to touch - so blank-entity rows stay visible to everyone, and a caller
    # with no entity (the app opened outside FactWise 4.0) still sees them.
    entity_id = models.CharField(max_length=120, blank=True, default='', db_index=True)
    entity_name = models.CharField(max_length=200, blank=True, default='', db_index=True)
    description = models.TextField(blank=True, null=True)
    formula_rules = models.JSONField(default=list, blank=True)  # Formula rules for auto-tagging
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    usage_count = models.IntegerField(default=0)
    
    class Meta:
        ordering = ['-created_at']
        db_table = 'excel_mapper_tag_template'
        # One name per entity, not one name globally. Shared rows
        # (blank entity) still collide with each other, which is the
        # old behaviour and what we want for them.
        unique_together = [('entity_id', 'name')]
    
    def __str__(self):
        return self.name
    
    def increment_usage(self):
        """Increment usage count when template is used"""
        self.usage_count += 1
        self.save(update_fields=['usage_count'])
    
    @property
    def total_rules(self):
        """Return the total number of formula rules in this template"""
        return len(self.formula_rules) if self.formula_rules else 0
    
    def get_template_summary(self):
        """Get a summary of the tag template for display purposes"""
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description,
            'formula_rules': self.formula_rules,
            'total_rules': self.total_rules,
            'created_at': self.created_at.isoformat(),
            'usage_count': self.usage_count
        }


class PDFSession(models.Model):
    """Model for tracking PDF processing sessions"""
    session_id = models.CharField(max_length=100, unique=True, default=uuid.uuid4)
    original_pdf_path = models.CharField(max_length=500)
    total_pages = models.IntegerField()
    processing_status = models.CharField(
        max_length=50,
        default='pending',
        choices=[
            ('pending', 'Pending'),
            ('processing', 'Processing'),
            ('completed', 'Completed'),
            ('failed', 'Failed'),
        ]
    )
    source_type = models.CharField(max_length=10, default='pdf')
    file_name = models.CharField(max_length=255, blank=True)
    file_size = models.BigIntegerField(null=True, blank=True)
    processing_metadata = models.JSONField(default=dict, blank=True)  # Store analysis results
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_pdf_session'
        ordering = ['-created_at']

    def __str__(self):
        return f"PDF Session {self.session_id} - {self.processing_status}"


class PDFPage(models.Model):
    """Model for storing PDF page information"""
    pdf_session = models.ForeignKey(PDFSession, on_delete=models.CASCADE, related_name='pages')
    page_number = models.IntegerField()
    image_path = models.CharField(max_length=500, blank=True)
    width = models.IntegerField(null=True, blank=True)
    height = models.IntegerField(null=True, blank=True)
    processed = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'excel_mapper_pdf_page'
        unique_together = ['pdf_session', 'page_number']
        ordering = ['page_number']

    def __str__(self):
        return f"Page {self.page_number} of {self.pdf_session.session_id}"


class PDFZone(models.Model):
    """Model for storing user-defined zones in PDF pages"""
    pdf_session = models.ForeignKey(PDFSession, on_delete=models.CASCADE, related_name='zones')
    page_number = models.IntegerField()
    zone_id = models.CharField(max_length=100)  # Unique identifier for the zone
    zone_type = models.CharField(
        max_length=20,
        choices=[
            ('header', 'Header'),
            ('table', 'Table Data'),
            ('text', 'Text')
        ],
        default='table'
    )
    coordinates = models.JSONField()  # {x, y, width, height} in pixels
    processing_status = models.CharField(
        max_length=20,
        default='pending',
        choices=[
            ('pending', 'Pending'),
            ('processing', 'Processing'),
            ('completed', 'Completed'),
            ('failed', 'Failed')
        ]
    )
    continuation_of = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='continuations'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'excel_mapper_pdf_zone'
        ordering = ['page_number', 'zone_id']
        unique_together = ['pdf_session', 'zone_id']

    def __str__(self):
        return f"Zone {self.zone_id} ({self.zone_type}) - Page {self.page_number}"


class PDFExtractionResult(models.Model):
    """Model for storing OCR extraction results"""
    pdf_session = models.ForeignKey(PDFSession, on_delete=models.CASCADE, related_name='extractions')

    # Extracted content
    extracted_headers = models.JSONField()  # List of detected headers with confidence
    extracted_data = models.JSONField()  # List of rows data
    confidence_scores = models.JSONField()  # Confidence scores for headers and data
    quality_metrics = models.JSONField(default=dict)  # Overall quality metrics

    # Processing metadata
    table_count = models.IntegerField(default=0)  # Number of tables detected
    processing_time_seconds = models.FloatField(null=True, blank=True)
    azure_operation_id = models.CharField(max_length=100, blank=True)  # Azure OCR operation ID

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'excel_mapper_pdf_extraction'
        ordering = ['-created_at']

    def __str__(self):
        return f"Extraction for {self.pdf_session.session_id} - {self.table_count} tables"


class MpnOAuthToken(models.Model):
    """Stores Digi‑Key OAuth tokens for MPN validation.
    Single-record usage (or per-tenant if extended later).
    """
    access_token = models.TextField()
    refresh_token = models.TextField()
    token_type = models.CharField(max_length=20, default='Bearer')
    scope = models.CharField(max_length=255, blank=True)
    expires_at = models.DateTimeField()
    # Locale context (optional; for cache scoping and audit)
    site = models.CharField(max_length=8, default='IN')
    lang = models.CharField(max_length=8, default='en')
    currency = models.CharField(max_length=8, default='INR')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_mpn_oauth_token'
        ordering = ['-updated_at']

    def __str__(self):
        return f"Digi-Key OAuth token exp={self.expires_at.isoformat()}"


def is_current_digikey_result(entry):
    """Whether a cached Digi-Key result answers what validation now asks.

    Results cached before specs, or - for a part Digi-Key found - before its
    manufacturer was kept, are misses: a hit left the provider's Manufacturer
    blank and its MFR Valid with nothing to compare. Re-fetched once per MPN as
    each is next used, rather than wiping the cache and paying for every part.
    """
    if not is_current_provider_result(entry):
        return False
    return not entry.get('valid') or 'manufacturer' in entry


def is_current_provider_result(entry):
    """Whether a cached result from any provider answers what validation now asks.

    A found part cached before packaging and media were kept is a miss, so it is
    re-fetched once when next used. A part the provider did not find has neither,
    so its cached answer still holds and costs nothing to keep.
    """
    if not isinstance(entry, dict) or 'specs' not in entry:
        return False
    return not entry.get('valid') or 'packs' in entry


class GlobalMpnCache(models.Model):
    """
    Global persistent cache for MPN validation results.
    Stores MPN validation data across all sessions to avoid redundant API calls.
    """
    # Cache key components
    mpn_normalized = models.CharField(max_length=255, db_index=True)
    manufacturer_id = models.CharField(max_length=50, blank=True, null=True)
    site = models.CharField(max_length=8, default='IN')
    lang = models.CharField(max_length=8, default='en')
    currency = models.CharField(max_length=8, default='INR')

    # Validation results (JSON stored for flexibility)
    validation_data = models.JSONField()

    # Metadata
    is_valid = models.BooleanField(default=False)
    canonical_mpn = models.CharField(max_length=255, blank=True, null=True)  # Primary canonical MPN
    all_canonical_mpns = models.JSONField(default=list, blank=True)  # ALL canonical MPN options
    dkpn = models.CharField(max_length=100, blank=True, null=True)

    # Lifecycle info (for quick queries)
    status = models.CharField(max_length=50, blank=True, null=True)  # Active, NRND, Obsolete
    end_of_life = models.BooleanField(default=False)
    discontinued = models.BooleanField(default=False)

    # Cache management
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_accessed = models.DateTimeField(auto_now=True)
    access_count = models.IntegerField(default=0)

    class Meta:
        db_table = 'excel_mapper_global_mpn_cache'
        # Composite unique constraint for cache key
        unique_together = [['mpn_normalized', 'manufacturer_id', 'site', 'lang', 'currency']]
        indexes = [
            models.Index(fields=['mpn_normalized']),
            models.Index(fields=['is_valid']),
            models.Index(fields=['last_accessed']),
            models.Index(fields=['created_at']),
        ]
        ordering = ['-last_accessed']

    def __str__(self):
        status_info = f" ({self.status})" if self.status else ""
        return f"{self.mpn_normalized}{status_info} - Valid: {self.is_valid}"

    def increment_access(self):
        """Increment access count and update last accessed time"""
        self.access_count += 1
        from django.utils import timezone
        self.last_accessed = timezone.now()
        self.save(update_fields=['access_count', 'last_accessed'])

    @classmethod
    def create_cache_key(cls, mpn_norm: str, manufacturer_id: str = None,
                        site: str = 'IN', lang: str = 'en', currency: str = 'INR') -> str:
        """Create a cache key string for logging/debugging"""
        mid = manufacturer_id or 'any'
        return f"global_mpn:{mpn_norm}:{mid}:{site}:{lang}:{currency}"

    @classmethod
    def get_cached_result(cls, mpn_norm: str, manufacturer_id: str = None,
                         site: str = 'IN', lang: str = 'en', currency: str = 'INR'):
        """Get cached validation result if exists"""
        try:
            cache_entry = cls.objects.get(
                mpn_normalized=mpn_norm,
                manufacturer_id=manufacturer_id or '',
                site=site,
                lang=lang,
                currency=currency,
                updated_at__gte=timezone.now() - MPN_CACHE_TTL,
            )
            if not is_current_digikey_result(cache_entry.validation_data):
                return None
            cache_entry.increment_access()
            return cache_entry.validation_data
        except cls.DoesNotExist:
            return None

    @classmethod
    def get_cached_results(cls, mpn_norms, manufacturer_id: str = None,
                           site: str = 'IN', lang: str = 'en', currency: str = 'INR'):
        """Return cached results with one database query and no hit-time writes."""
        normalized = {str(value or '').strip() for value in mpn_norms}
        normalized.discard('')
        if not normalized:
            return {}

        entries = cls.objects.filter(
            mpn_normalized__in=normalized,
            manufacturer_id=manufacturer_id or '',
            site=site,
            lang=lang,
            currency=currency,
            updated_at__gte=timezone.now() - MPN_CACHE_TTL,
        ).only('mpn_normalized', 'validation_data')
        return {
            entry.mpn_normalized: entry.validation_data for entry in entries
            if is_current_digikey_result(entry.validation_data)
        }

    @classmethod
    def store_result(cls, mpn_norm: str, validation_data: dict, manufacturer_id: str = None,
                    site: str = 'IN', lang: str = 'en', currency: str = 'INR'):
        """Store validation result in global cache"""
        # Extract key fields for database columns (for quick queries)
        is_valid = validation_data.get('valid', False)
        canonical_mpn = validation_data.get('canonical_mpn', '')
        all_canonical_mpns = validation_data.get('all_canonical_mpns', [])  # NEW: Store all options
        dkpn = validation_data.get('dkpn', '')

        lifecycle = validation_data.get('lifecycle') or {}
        status = lifecycle.get('status', '')
        end_of_life = lifecycle.get('endOfLife', False)
        discontinued = lifecycle.get('discontinued', False)

        with _MPN_CACHE_WRITE_LOCK:
            cache_entry, created = cls.objects.update_or_create(
                mpn_normalized=mpn_norm,
                manufacturer_id=manufacturer_id or '',
                site=site,
                lang=lang,
                currency=currency,
                defaults={
                    'validation_data': validation_data,
                    'is_valid': is_valid,
                    'canonical_mpn': canonical_mpn,
                    'all_canonical_mpns': all_canonical_mpns,
                    'dkpn': dkpn,
                    'status': status,
                    'end_of_life': end_of_life,
                    'discontinued': discontinued,
                    'access_count': 1,
                }
            )

            if not created:
                cache_entry.increment_access()

        return cache_entry

    @classmethod
    def get_cache_stats(cls):
        """Get cache statistics"""
        from django.db.models import Count, Q
        from django.utils import timezone
        import datetime

        total_entries = cls.objects.count()
        valid_entries = cls.objects.filter(is_valid=True).count()
        invalid_entries = cls.objects.filter(is_valid=False).count()

        # Recent activity (last 7 days)
        week_ago = timezone.now() - datetime.timedelta(days=7)
        recent_access = cls.objects.filter(last_accessed__gte=week_ago).count()

        # Top accessed MPNs
        top_mpns = cls.objects.order_by('-access_count')[:10]

        return {
            'total_entries': total_entries,
            'valid_entries': valid_entries,
            'invalid_entries': invalid_entries,
            'recent_access_count': recent_access,
            'cache_hit_rate': f"{(recent_access/total_entries*100):.1f}%" if total_entries > 0 else "0%",
            'top_mpns': [{'mpn': entry.mpn_normalized, 'access_count': entry.access_count, 'valid': entry.is_valid} for entry in top_mpns]
        }

    @classmethod
    def cleanup_old_entries(cls, days_old: int = 365):
        """Clean up entries that haven't been accessed in X days"""
        from django.utils import timezone
        import datetime

        cutoff_date = timezone.now() - datetime.timedelta(days=days_old)
        old_entries = cls.objects.filter(last_accessed__lt=cutoff_date)
        count = old_entries.count()
        old_entries.delete()
        return count

    @classmethod
    def cleanup_invalid_entries(cls, days_old: int = 30):
        """Clean up invalid/error entries older than X days"""
        from django.utils import timezone
        import datetime

        cutoff_date = timezone.now() - datetime.timedelta(days=days_old)
        invalid_entries = cls.objects.filter(
            is_valid=False,
            created_at__lt=cutoff_date
        )
        count = invalid_entries.count()
        invalid_entries.delete()
        return count


class ProviderMpnCache(models.Model):
    """Persistent cross-workbook cache for non-DigiKey supplier results."""
    provider = models.CharField(max_length=20)
    scope = models.CharField(max_length=100, blank=True, default='')
    mpn_normalized = models.CharField(max_length=255)
    validation_data = models.JSONField()
    is_valid = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_provider_mpn_cache'
        constraints = [
            models.UniqueConstraint(
                fields=['provider', 'scope', 'mpn_normalized'],
                name='unique_provider_scope_mpn_cache',
            ),
        ]
        indexes = [
            models.Index(fields=['provider', 'scope', 'mpn_normalized']),
            models.Index(fields=['updated_at']),
        ]

    @classmethod
    def get_cached_result(cls, provider, mpn_norm, scope=''):
        return cls.objects.filter(
            provider=provider,
            scope=scope or '',
            mpn_normalized=mpn_norm,
            updated_at__gte=timezone.now() - MPN_CACHE_TTL,
        ).values_list('validation_data', flat=True).first()

    @classmethod
    def get_cached_results(cls, provider, mpn_norms, scope=''):
        normalized = {str(value or '').strip() for value in mpn_norms}
        normalized.discard('')
        if not normalized:
            return {}
        entries = cls.objects.filter(
            provider=provider,
            scope=scope or '',
            mpn_normalized__in=normalized,
            updated_at__gte=timezone.now() - MPN_CACHE_TTL,
        ).only('mpn_normalized', 'validation_data')
        return {entry.mpn_normalized: entry.validation_data for entry in entries}

    @classmethod
    def store_result(cls, provider, mpn_norm, validation_data, scope=''):
        with _MPN_CACHE_WRITE_LOCK:
            entry, _ = cls.objects.update_or_create(
                provider=provider,
                scope=scope or '',
                mpn_normalized=mpn_norm,
                defaults={
                    'validation_data': validation_data,
                    'is_valid': bool(validation_data.get('valid')),
                },
            )
        return entry


class ProviderCredential(models.Model):
    """Encrypted provider credentials for MPN validation.

    The current app does not have user accounts yet, so credentials are scoped
    by a caller-provided scope_id. A later auth/workspace model can map to this
    field without changing the provider records.
    """
    PROVIDER_DIGIKEY = 'digikey'
    PROVIDER_MOUSER = 'mouser'
    PROVIDER_ELEMENT14 = 'element14'
    PROVIDER_CHOICES = [
        (PROVIDER_DIGIKEY, 'DigiKey'),
        (PROVIDER_MOUSER, 'Mouser'),
        (PROVIDER_ELEMENT14, 'Element14'),
    ]

    scope_id = models.CharField(max_length=120, default='default', db_index=True)
    provider = models.CharField(max_length=30, choices=PROVIDER_CHOICES)
    encrypted_credentials = models.TextField(blank=True)
    configured = models.BooleanField(default=False)
    last_test_success = models.BooleanField(null=True, blank=True)
    last_test_message = models.CharField(max_length=500, blank=True)
    last_tested_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_provider_credential'
        unique_together = [['scope_id', 'provider']]
        indexes = [
            models.Index(fields=['scope_id', 'provider']),
            models.Index(fields=['provider', 'configured']),
        ]
        ordering = ['scope_id', 'provider']

    def __str__(self):
        return f"{self.scope_id}:{self.provider} configured={self.configured}"


class EditorDefaultSettings(models.Model):
    """Persistent blank-only editor defaults scoped by entity."""

    # FactWise's entity_id is the only stable key. The name was the key until
    # now, which meant a launch that spelled it differently — or two filing
    # entities that share a display name — either lost the row or shared one.
    # Nullable because rows written before this existed have no id, and because
    # a launch URL does not always carry one.
    entity_id = models.CharField(max_length=120, null=True, blank=True, unique=True, db_index=True)
    entity_name = models.CharField(max_length=200, db_index=True)
    item_type = models.CharField(max_length=80, blank=True, default='')
    procurement_item = models.BooleanField(null=True, blank=True)
    sales_item = models.BooleanField(null=True, blank=True)
    measurement_unit = models.CharField(max_length=80, blank=True, default='')
    item_code_rule = models.JSONField(default=dict, blank=True)
    # The Settings panel verbatim. The typed columns above are what the server
    # applies to rows itself; this is everything else the panel holds — the
    # copy / join / if-else item code modes, the rows-to-update choice, the
    # pinned column rules — which used to live only in the browser.
    ui_defaults = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_editor_default_settings'
        ordering = ['entity_name']

    def __str__(self):
        return f"Editor defaults for {self.entity_name}"


class BomCreationRecord(models.Model):
    """One BOM an entity has produced through the mapper: the count per entity.

    FactWise cannot answer "how many BOMs has this entity made": 4.0's
    enterprise_boms is keyed by enterprise and records the creating user, never
    the entity. So the mapper keeps its own ledger, written by the backend at
    the moment a BOM leaves it.

    A BOM counts once, the first time it is either exported as a sheet or
    created in FactWise. Identity is (entity, top-level BOM code): exporting it
    again, committing what was already exported, or re-running it with edited
    lines does not add a row - it bumps ``use_count`` and the ``last_*``
    fields. Sub-assemblies are inside their parent's tree, so only the
    top-level code is recorded.
    """

    EVENT_SHEET_EXPORT = 'sheet_export'
    EVENT_FACTWISE30_HANDOFF = 'factwise30_handoff'
    EVENT_FACTWISE40_COMMIT = 'factwise40_commit'
    EVENT_CHOICES = [
        (EVENT_SHEET_EXPORT, 'BOM sheet exported'),
        (EVENT_FACTWISE30_HANDOFF, 'BOM sheet handed to FactWise 3.0'),
        (EVENT_FACTWISE40_COMMIT, 'BOM created in FactWise 4.0'),
    ]

    entity_id = models.CharField(max_length=120, db_index=True)
    enterprise_id = models.CharField(max_length=120, blank=True, default='')
    # As the user typed it the first time; ``bom_key`` is what identity uses,
    # so `ABC-100` and `abc-100 ` are one BOM.
    bom_code = models.CharField(max_length=255)
    bom_key = models.CharField(max_length=255)
    first_event = models.CharField(max_length=32, choices=EVENT_CHOICES)
    first_session_id = models.CharField(max_length=120, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    last_event = models.CharField(max_length=32, choices=EVENT_CHOICES)
    last_session_id = models.CharField(max_length=120, blank=True, default='')
    last_used_at = models.DateTimeField(auto_now=True)
    # Every export/commit of this BOM, the first included. Not the count -
    # the count is the number of rows.
    use_count = models.PositiveIntegerField(default=1)

    class Meta:
        db_table = 'excel_mapper_bom_creation_record'
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['entity_id', 'bom_key'],
                                    name='uq_bom_creation_entity_bom_key'),
        ]

    def __str__(self):
        return f"{self.entity_id}:{self.bom_code}"

    def to_dict(self):
        return {
            'bom_code': self.bom_code,
            'first_event': self.first_event,
            'created_at': self.created_at.isoformat(),
            'last_event': self.last_event,
            'last_used_at': self.last_used_at.isoformat(),
            'use_count': self.use_count,
        }


class BomPlan(models.Model):
    """How many NEW BOMs an entity on this plan may produce per calendar month.

    Edited in Django admin. ``monthly_bom_limit`` blank means unlimited. A BOM
    uses a month's allowance only in the month it is first counted (see
    BomCreationRecord); exporting or committing it again never does.
    """

    name = models.CharField(max_length=80, unique=True)
    monthly_bom_limit = models.PositiveIntegerField(
        null=True, blank=True,
        help_text='New BOMs per calendar month (IST). Leave blank for unlimited.')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_bom_plan'
        ordering = ['monthly_bom_limit', 'name']

    def __str__(self):
        limit = 'unlimited' if self.monthly_bom_limit is None else f'{self.monthly_bom_limit}/month'
        return f'{self.name} ({limit})'


class EntityBomPlan(models.Model):
    """The plan an entity is on. An entity with no row here is unlimited."""

    entity_id = models.CharField(max_length=120, unique=True)
    plan = models.ForeignKey(BomPlan, on_delete=models.PROTECT, related_name='entities')
    note = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_entity_bom_plan'
        ordering = ['entity_id']
        verbose_name = 'entity BOM plan'

    def __str__(self):
        return f'{self.entity_id} → {self.plan.name}'


class IntermediateArtifact(models.Model):
    """Durable file snapshot for merge, normalization, and mapping checkpoints."""

    FORMAT_XLSX = 'xlsx'
    FORMAT_CSV = 'csv'
    FORMAT_JSON = 'json'
    FORMAT_CHOICES = [
        (FORMAT_XLSX, 'Excel workbook'),
        (FORMAT_CSV, 'CSV'),
        (FORMAT_JSON, 'JSON'),
    ]

    session_id = models.CharField(max_length=120, db_index=True)
    artifact_type = models.CharField(max_length=80, db_index=True)
    label = models.CharField(max_length=255, blank=True)
    file_path = models.CharField(max_length=500)
    file_format = models.CharField(max_length=20, choices=FORMAT_CHOICES, default=FORMAT_XLSX)
    row_count = models.IntegerField(default=0)
    column_count = models.IntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'excel_mapper_intermediate_artifact'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['session_id', '-created_at']),
            models.Index(fields=['artifact_type', '-created_at']),
        ]

    def __str__(self):
        return f"{self.session_id}:{self.artifact_type}:{self.label or self.id}"


class BomWorkflowTemplate(models.Model):
    """Reusable BOM Normalizer workflow recipe for similar future source files."""

    name = models.CharField(max_length=200, unique=True)
    description = models.TextField(blank=True, null=True)
    source_signature = models.JSONField(default=dict, blank=True)
    workflow = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    usage_count = models.IntegerField(default=0)

    class Meta:
        db_table = 'excel_mapper_bom_workflow_template'
        ordering = ['-updated_at']
        indexes = [
            models.Index(fields=['name']),
            models.Index(fields=['-updated_at']),
        ]

    def __str__(self):
        return self.name

    def increment_usage(self):
        self.usage_count += 1
        self.save(update_fields=['usage_count', 'updated_at'])

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'description': self.description or '',
            'source_signature': self.source_signature or {},
            'workflow': self.workflow or {},
            'usage_count': self.usage_count,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }


class BomStructurePattern(models.Model):
    """Learned source-sheet layout used to prefill similar BOM normalizer runs."""

    name = models.CharField(max_length=200, blank=True, default='')
    structure_type = models.CharField(max_length=80, blank=True, default='')
    signature_hash = models.CharField(max_length=64, unique=True)
    source_signature = models.JSONField(default=dict, blank=True)
    structure_profile = models.JSONField(default=dict, blank=True)
    roles = models.JSONField(default=dict, blank=True)
    config = models.JSONField(default=dict, blank=True)
    workflow = models.JSONField(default=dict, blank=True)
    confidence = models.FloatField(default=0.0)
    sample_count = models.IntegerField(default=0)
    usage_count = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_bom_structure_pattern'
        ordering = ['-updated_at']
        indexes = [
            models.Index(fields=['structure_type', '-updated_at'], name='excel_mappe_structu_4f5739_idx'),
            models.Index(fields=['signature_hash'], name='excel_mappe_signatu_d4af8f_idx'),
        ]

    def __str__(self):
        return self.name or self.signature_hash

    def increment_usage(self):
        self.usage_count += 1
        self.save(update_fields=['usage_count', 'updated_at'])

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name or '',
            'structure_type': self.structure_type or '',
            'signature_hash': self.signature_hash,
            'source_signature': self.source_signature or {},
            'structure_profile': self.structure_profile or {},
            'roles': self.roles or {},
            'config': self.config or {},
            'workflow': self.workflow or {},
            'confidence': self.confidence,
            'sample_count': self.sample_count,
            'usage_count': self.usage_count,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }


class BomFieldPattern(models.Model):
    """One canonical backend interpretation for a detected BOM pattern."""

    SOURCE_FACTWISE = 'factwise'
    SOURCE_LEGACY = 'legacy'
    SOURCE_USER = 'user'
    SOURCE_CHOICES = [
        (SOURCE_FACTWISE, 'FactWise'),
        (SOURCE_LEGACY, 'Legacy import'),
        (SOURCE_USER, 'User'),
    ]

    pattern_key = models.CharField(max_length=512)
    shape = models.TextField(blank=True, default='')
    interpretation_hash = models.CharField(max_length=64)
    parser_rule = models.JSONField(default=dict)
    source_pattern = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        related_name='derived_patterns',
        blank=True,
        null=True,
    )
    source = models.CharField(max_length=16, choices=SOURCE_CHOICES)
    created_by_user_id = models.CharField(max_length=120, blank=True, null=True)
    created_by_entity_id = models.CharField(max_length=120, blank=True, null=True)
    is_active = models.BooleanField(default=True)
    usage_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_bom_field_pattern'
        ordering = ['pattern_key', '-updated_at']
        constraints = [
            models.UniqueConstraint(
                fields=['pattern_key', 'interpretation_hash'],
                name='bom_pattern_key_interpretation_uniq',
            ),
            models.CheckConstraint(
                check=(
                    models.Q(
                        source='factwise',
                        created_by_user_id__isnull=True,
                        created_by_entity_id__isnull=True,
                    )
                    | models.Q(
                        source='legacy',
                        created_by_user_id__isnull=True,
                        created_by_entity_id__isnull=True,
                    )
                    | (
                        models.Q(
                            source='user',
                            created_by_user_id__isnull=False,
                            created_by_entity_id__isnull=False,
                        )
                        & ~models.Q(created_by_user_id='')
                        & ~models.Q(created_by_entity_id='')
                    )
                ),
                name='bom_pattern_valid_creator',
            ),
        ]
        indexes = [
            models.Index(
                fields=['pattern_key', 'is_active'],
                name='bom_pattern_lookup_idx',
            ),
            models.Index(
                fields=['created_by_entity_id', 'pattern_key'],
                name='bom_pattern_creator_idx',
            ),
        ]

    def __str__(self):
        return f'{self.pattern_key}:{self.interpretation_hash[:12]}'


class BomEntityFieldPattern(models.Model):
    """An entity's approval of one canonical BOM field pattern."""

    field_pattern = models.ForeignKey(
        BomFieldPattern,
        on_delete=models.PROTECT,
        related_name='entity_approvals',
    )
    created_by_user_id = models.CharField(max_length=120)
    created_by_entity_id = models.CharField(max_length=120)
    structures = models.ManyToManyField(
        BomStructurePattern,
        through='BomEntityPatternStructure',
        through_fields=('entity_field_pattern', 'structure_pattern'),
        related_name='entity_field_pattern_approvals',
        blank=True,
    )
    is_active = models.BooleanField(default=True)
    usage_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_bom_entity_field_pattern'
        ordering = ['created_by_entity_id', 'field_pattern__pattern_key']
        constraints = [
            models.UniqueConstraint(
                fields=['created_by_entity_id', 'field_pattern'],
                name='bom_entity_pattern_unique',
            ),
            models.CheckConstraint(
                check=(
                    ~models.Q(created_by_user_id='')
                    & ~models.Q(created_by_entity_id='')
                ),
                name='bom_entity_creator_required',
            ),
        ]
        indexes = [
            models.Index(
                fields=['created_by_entity_id', 'is_active'],
                name='bom_entity_active_idx',
            ),
        ]

    def __str__(self):
        return f'{self.created_by_entity_id}:{self.field_pattern}'


class BomEntityPatternStructure(models.Model):
    """Where an entity-approved field-pattern interpretation was confirmed."""

    CONFIRMATION_APPLY = 'apply'
    CONFIRMATION_TEMPLATE = 'template'
    CONFIRMATION_MIGRATION = 'migration'
    CONFIRMATION_SYSTEM = 'system'
    CONFIRMATION_SOURCE_CHOICES = [
        (CONFIRMATION_APPLY, 'Apply patterns'),
        (CONFIRMATION_TEMPLATE, 'Workflow template'),
        (CONFIRMATION_MIGRATION, 'Legacy migration'),
        (CONFIRMATION_SYSTEM, 'System'),
    ]

    entity_field_pattern = models.ForeignKey(
        BomEntityFieldPattern,
        on_delete=models.PROTECT,
        related_name='structure_links',
    )
    structure_pattern = models.ForeignKey(
        BomStructurePattern,
        on_delete=models.PROTECT,
        related_name='entity_pattern_links',
    )
    pattern_key = models.CharField(max_length=512)
    created_by_user_id = models.CharField(max_length=120)
    created_by_entity_id = models.CharField(max_length=120)
    updated_by_user_id = models.CharField(max_length=120, blank=True, null=True)
    confirmation_source = models.CharField(
        max_length=20,
        choices=CONFIRMATION_SOURCE_CHOICES,
    )
    confirmation_session_id = models.CharField(max_length=120, blank=True, default='')
    is_active = models.BooleanField(default=True)
    version = models.PositiveIntegerField(default=1)
    usage_count = models.PositiveIntegerField(default=0)
    last_used_at = models.DateTimeField(blank=True, null=True)
    deactivated_by_user_id = models.CharField(max_length=120, blank=True, null=True)
    deactivated_at = models.DateTimeField(blank=True, null=True)
    deactivation_reason = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_bom_entity_pattern_structure'
        ordering = ['created_by_entity_id', 'pattern_key', '-updated_at']
        constraints = [
            models.UniqueConstraint(
                fields=['entity_field_pattern', 'structure_pattern'],
                name='bom_ent_struct_pair_uniq',
            ),
            models.UniqueConstraint(
                fields=['created_by_entity_id', 'structure_pattern', 'pattern_key'],
                condition=models.Q(is_active=True),
                name='bom_ent_struct_active_uniq',
            ),
            models.CheckConstraint(
                check=(
                    ~models.Q(pattern_key='')
                    & ~models.Q(created_by_user_id='')
                    & ~models.Q(created_by_entity_id='')
                    & ~models.Q(confirmation_source='')
                ),
                name='bom_ent_struct_creator_ck',
            ),
            models.CheckConstraint(
                check=(
                    models.Q(
                        is_active=True,
                        deactivated_at__isnull=True,
                        deactivated_by_user_id__isnull=True,
                    )
                    | models.Q(
                        is_active=False,
                        deactivated_at__isnull=False,
                        deactivated_by_user_id__isnull=False,
                    )
                ),
                name='bom_ent_struct_state_ck',
            ),
        ]
        indexes = [
            models.Index(
                fields=[
                    'created_by_entity_id',
                    'structure_pattern',
                    'pattern_key',
                    'is_active',
                ],
                name='bom_ent_struct_lookup_idx',
            ),
            models.Index(
                fields=['entity_field_pattern', 'is_active'],
                name='bom_ent_pattern_active_idx',
            ),
        ]

    def clean(self):
        super().clean()
        if not self.entity_field_pattern_id:
            return
        entity_pattern = self.entity_field_pattern
        if self.created_by_entity_id != entity_pattern.created_by_entity_id:
            raise ValidationError({
                'created_by_entity_id': 'Entity must match the entity-approved pattern.',
            })
        if self.pattern_key != entity_pattern.field_pattern.pattern_key:
            raise ValidationError({
                'pattern_key': 'Pattern key must match the canonical field pattern.',
            })

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f'{self.created_by_entity_id}:{self.pattern_key}:{self.structure_pattern}'


class ManufacturerDirectoryEntry(models.Model):
    """Canonical manufacturer used by BOM recognition."""

    STATUS_PENDING = 'pending'
    STATUS_VERIFIED = 'verified'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_VERIFIED, 'Verified'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    name = models.CharField(max_length=255)
    normalized_name = models.CharField(max_length=255, unique=True)
    source = models.CharField(max_length=64, default='seed')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING)
    confirmation_count = models.PositiveIntegerField(default=0)
    usage_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_manufacturer_directory'
        ordering = ['name']
        indexes = [
            models.Index(fields=['status', 'normalized_name']),
            models.Index(fields=['name']),
        ]

    def __str__(self):
        return self.name


class ManufacturerAlias(models.Model):
    """Searchable manufacturer spelling linked to one canonical manufacturer."""

    manufacturer = models.ForeignKey(
        ManufacturerDirectoryEntry,
        on_delete=models.CASCADE,
        related_name='aliases',
    )
    alias = models.CharField(max_length=255)
    normalized_alias = models.CharField(max_length=255, unique=True)
    source = models.CharField(max_length=64, default='seed')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_manufacturer_alias'
        ordering = ['alias']
        indexes = [models.Index(fields=['is_active', 'normalized_alias'])]

    def __str__(self):
        return f'{self.alias} -> {self.manufacturer.name}'


class MpnDirectoryEntry(models.Model):
    """Canonical MPN and its precomputed recognition signatures."""

    STATUS_PENDING = 'pending'
    STATUS_VERIFIED = 'verified'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = ManufacturerDirectoryEntry.STATUS_CHOICES

    mpn = models.CharField(max_length=255)
    normalized_mpn = models.CharField(max_length=255, unique=True)
    exact_pattern = models.CharField(max_length=255, blank=True, default='')
    grouped_pattern = models.CharField(max_length=255, blank=True, default='')
    character_classes = models.CharField(max_length=255, blank=True, default='')
    mpn_length = models.PositiveSmallIntegerField(default=0)
    source = models.CharField(max_length=64, default='seed')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING)
    confirmation_count = models.PositiveIntegerField(default=0)
    usage_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_mpn_directory'
        ordering = ['mpn']
        indexes = [
            models.Index(fields=['status', 'normalized_mpn']),
            models.Index(fields=['grouped_pattern']),
            models.Index(fields=['exact_pattern']),
        ]

    def __str__(self):
        return self.mpn


class MpnManufacturerPair(models.Model):
    """Verified or pending relationship between one MPN and manufacturer."""

    STATUS_PENDING = 'pending'
    STATUS_VERIFIED = 'verified'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = ManufacturerDirectoryEntry.STATUS_CHOICES

    mpn = models.ForeignKey(MpnDirectoryEntry, on_delete=models.CASCADE, related_name='manufacturer_pairs')
    manufacturer = models.ForeignKey(
        ManufacturerDirectoryEntry,
        on_delete=models.CASCADE,
        related_name='mpn_pairs',
    )
    source = models.CharField(max_length=64, default='seed')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING)
    confirmation_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_mpn_manufacturer_pair'
        ordering = ['mpn__mpn', 'manufacturer__name']
        constraints = [
            models.UniqueConstraint(fields=['mpn', 'manufacturer'], name='unique_mpn_manufacturer_pair'),
        ]
        indexes = [models.Index(fields=['status', 'mpn', 'manufacturer'])]

    def __str__(self):
        return f'{self.mpn.mpn} -> {self.manufacturer.name}'


class MpnPatternEntry(models.Model):
    """Aggregated MPN shape index used by the pattern scorer."""

    pattern_type = models.CharField(max_length=32)
    signature = models.CharField(max_length=255)
    occurrence_count = models.PositiveIntegerField(default=0)
    examples = models.JSONField(default=list, blank=True)
    source = models.CharField(max_length=64, default='seed')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'excel_mapper_mpn_pattern_entry'
        ordering = ['pattern_type', 'signature']
        constraints = [
            models.UniqueConstraint(fields=['pattern_type', 'signature'], name='unique_mpn_pattern_signature'),
        ]
        indexes = [models.Index(fields=['pattern_type', 'signature'])]

    def __str__(self):
        return f'{self.pattern_type}: {self.signature}'


class DirectoryLearningEvent(models.Model):
    """Audit trail for values learned from a user-confirmed normalized BOM."""

    STATUS_PENDING = 'pending'
    STATUS_PROMOTED = 'promoted'
    STATUS_REJECTED = 'rejected'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_PROMOTED, 'Promoted'),
        (STATUS_REJECTED, 'Rejected'),
    ]

    structure = models.ForeignKey(
        BomStructurePattern,
        on_delete=models.SET_NULL,
        related_name='directory_learning_events',
        blank=True,
        null=True,
    )
    structure_signature = models.CharField(max_length=255, blank=True, default='', db_index=True)
    source_row = models.IntegerField(blank=True, null=True)
    raw_mpn = models.TextField(blank=True, default='')
    raw_manufacturer = models.TextField(blank=True, default='')
    normalized_mpn = models.CharField(max_length=255, blank=True, default='', db_index=True)
    normalized_manufacturer = models.CharField(max_length=255, blank=True, default='', db_index=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING)
    occurrence_count = models.PositiveIntegerField(default=1)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'excel_mapper_directory_learning_event'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['status', '-created_at'])]

    def __str__(self):
        return f'{self.raw_mpn or "No MPN"} / {self.raw_manufacturer or "No manufacturer"}'


class ProcessingTemplate(models.Model):
    """Global replayable processing template for an end-to-end upload workflow."""

    STATUS_DRAFT = 'draft'
    STATUS_ACTIVE = 'active'
    STATUS_ARCHIVED = 'archived'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Draft'),
        (STATUS_ACTIVE, 'Active'),
        (STATUS_ARCHIVED, 'Archived'),
    ]

    name = models.CharField(max_length=200)
    # Whose templates these are. FactWise's entity_id is the stable key; the
    # name is carried alongside so a list is readable without a lookup, exactly
    # as EditorDefaultSettings already does it.
    #
    # Blank means SHARED. Every template saved before scoping existed has no
    # entity, and deleting or reassigning them would lose work nobody asked us
    # to touch - so blank-entity rows stay visible to everyone, and a caller
    # with no entity (the app opened outside FactWise 4.0) still sees them.
    entity_id = models.CharField(max_length=120, blank=True, default='', db_index=True)
    entity_name = models.CharField(max_length=200, blank=True, default='', db_index=True)
    description = models.TextField(blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    version = models.IntegerField(default=1)
    source_requirements = models.JSONField(default=dict, blank=True)
    stages = models.JSONField(default=list, blank=True)
    provider_snapshot = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    usage_count = models.IntegerField(default=0)

    class Meta:
        db_table = 'excel_mapper_processing_template'
        # One name per entity, not one name globally. Shared rows
        # (blank entity) still collide with each other, which is the
        # old behaviour and what we want for them.
        unique_together = [('entity_id', 'name')]
        ordering = ['-updated_at']
        indexes = [
            models.Index(fields=['name']),
            models.Index(fields=['status', '-updated_at']),
        ]

    def __str__(self):
        return self.name

    def increment_usage(self):
        self.usage_count += 1
        self.save(update_fields=['usage_count', 'updated_at'])

    def to_dict(self, include_definition=True):
        data = {
            'id': self.id,
            'name': self.name,
            'description': self.description or '',
            'status': self.status,
            'version': self.version,
            'source_requirements': self.source_requirements or {},
            'stage_count': len(self.stages or []),
            'usage_count': self.usage_count,
            'metadata': self.metadata or {},
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }
        if include_definition:
            data.update({
                'stages': self.stages or [],
                'provider_snapshot': self.provider_snapshot or {},
            })
        return data


class Project(models.Model):
    """
    Model for storing projects that data can be exported to.
    """
    project_code = models.CharField(max_length=50, unique=True)
    project_name = models.CharField(max_length=255)
    description = models.TextField(blank=True, null=True)
    status = models.CharField(max_length=20, default='ONGOING', choices=[
        ('ONGOING', 'Ongoing'),
        ('COMPLETED', 'Completed'),
        ('ARCHIVED', 'Archived'),
    ])
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        db_table = 'excel_mapper_project'

    def __str__(self):
        return f"{self.project_code} ({self.project_name})"

    def to_dict(self):
        return {
            'project_id': self.id,
            'project_code': self.project_code,
            'project_name': self.project_name,
            'description': self.description or '',
            'status': self.status,
            'created_at': self.created_at.isoformat(),
            'updated_at': self.updated_at.isoformat(),
        }


class ZoneIntegrityValidator:
    """Validator for zone integrity and consistency"""

    @staticmethod
    def validate_zone_collection(zones):
        """Validate a collection of zones for integrity issues"""
        from django.utils import timezone

        issues = []

        # Check for overlapping header zones
        header_zones = [z for z in zones if z.zone_type == 'header']
        overlaps = ZoneIntegrityValidator._detect_zone_overlaps(header_zones)
        if overlaps:
            issues.append({
                'type': 'header_overlap',
                'severity': 'error',
                'zones': [str(z.id) for z in overlaps],
                'message': 'Header zones cannot overlap'
            })

        # Check for coverage gaps
        coverage_gaps = ZoneIntegrityValidator._detect_coverage_gaps(zones)
        if coverage_gaps:
            issues.append({
                'type': 'coverage_gap',
                'severity': 'warning',
                'gaps': coverage_gaps,
                'message': 'Potential table content not covered by zones'
            })

        # Check for duplicate columns
        duplicate_columns = ZoneIntegrityValidator._detect_duplicate_columns(zones)
        if duplicate_columns:
            issues.append({
                'type': 'duplicate_columns',
                'severity': 'warning',
                'duplicates': duplicate_columns,
                'message': 'Same headers detected across multiple pages'
            })

        return {
            'valid': len([i for i in issues if i['severity'] == 'error']) == 0,
            'issues': issues,
            'validated_at': timezone.now().isoformat()
        }

    @staticmethod
    def _detect_zone_overlaps(zones):
        """Detect overlapping zones on the same page"""
        overlaps = []
        zones_by_page = {}

        # Group zones by page
        for zone in zones:
            page = zone.page_number
            if page not in zones_by_page:
                zones_by_page[page] = []
            zones_by_page[page].append(zone)

        # Check for overlaps within each page
        for page_zones in zones_by_page.values():
            for i, zone1 in enumerate(page_zones):
                for zone2 in page_zones[i+1:]:
                    if ZoneIntegrityValidator._zones_overlap(zone1, zone2):
                        overlaps.extend([zone1, zone2])

        return overlaps

    @staticmethod
    def _zones_overlap(zone1, zone2):
        """Check if two zones overlap"""
        coords1 = zone1.pdf_coords
        coords2 = zone2.pdf_coords

        # Simple rectangle overlap check
        return not (
            coords1['x'] + coords1['width'] <= coords2['x'] or
            coords2['x'] + coords2['width'] <= coords1['x'] or
            coords1['y'] + coords1['height'] <= coords2['y'] or
            coords2['y'] + coords2['height'] <= coords1['y']
        )

    @staticmethod
    def _detect_coverage_gaps(zones):
        """Detect potential gaps in table coverage"""
        # This is a simplified implementation
        # In a real scenario, this would analyze the PDF layout
        gaps = []
        # TODO: Implement sophisticated gap detection
        return gaps

    @staticmethod
    def _detect_duplicate_columns(zones):
        """Detect duplicate column headers across zones"""
        duplicates = []
        # TODO: Implement header similarity detection
        return duplicates
