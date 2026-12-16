from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
from django.utils.text import slugify
from django.core.exceptions import ValidationError
from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.db.models.signals import pre_save
from django.db.models import Sum
from django.dispatch import receiver
from django.core.validators import MinValueValidator
from decimal import Decimal
from django.conf import settings

from products.models import Nsn
from suppliers.models import Supplier


class Company(models.Model):
    name = models.CharField(max_length=150, unique=True)
    slug = models.SlugField(max_length=150, unique=True)
    is_active = models.BooleanField(default=True)
    enable_po_generator = models.BooleanField(
        default=False,
        help_text=(
            "When True, the 'Generate PO' button appears on the contract "
            "management page for this company. Leave False for companies that "
            "issue purchase orders through QuickBooks or another external system."
        ),
    )
    logo = models.FileField(upload_to='company-logos/', null=True, blank=True)
    primary_color = models.CharField(max_length=7, null=True, blank=True, help_text="Hex color like #004eb3")
    secondary_color = models.CharField(max_length=7, null=True, blank=True, help_text="Hex color like #e5e7eb")
    # SharePoint documents base URL (down to /sites/ inclusive). e.g. https://statzcorpgcch.sharepoint.us/sites
    sharepoint_base_url = models.CharField(max_length=255, null=True, blank=True, help_text="SharePoint base URL down to /sites/ (e.g. https://statzcorpgcch.sharepoint.us/sites)")
    sharepoint_site_name = models.CharField(max_length=64, null=True, blank=True, help_text="Site name after /sites/ (e.g. Statz, JVIC)")
    sharepoint_documents_path = models.CharField(max_length=255, null=True, blank=True, help_text="Path under Shared Documents to contract root (e.g. Statz-Public/data/V87/aFed-DOD)")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if not self.slug:
            base_slug = slugify(self.name) or "company"
            slug = base_slug
            index = 1
            while Company.objects.filter(slug=slug).exclude(pk=self.pk).exists():
                index += 1
                slug = f"{base_slug}-{index}"
            self.slug = slug
        super().save(*args, **kwargs)

    @classmethod
    def get_default_company(cls):
        company, _ = cls.objects.get_or_create(
            slug="company-a",
            defaults={"name": "Company A", "is_active": True},
        )
        return company

    @property
    def logo_url(self):
        try:
            return self.logo.url if self.logo else None
        except Exception:
            return None

    def get_primary_color(self):
        return self.primary_color or "#004eb3"

    def get_secondary_color(self):
        return self.secondary_color or "#e5e7eb"

class AuditModel(models.Model):
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='%(class)s_created')
    created_on = models.DateTimeField(default=timezone.now)
    modified_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='%(class)s_modified')
    modified_on = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self.id:
            self.created_on = timezone.now()
        self.modified_on = timezone.now()
        super().save(*args, **kwargs)


_DRIVE_GUARD_UNLOADED = object()


def _snapshot_drive_item_state(instance):
    """Record files_url / sharepoint_drive_item_id as loaded or last saved."""
    instance._loaded_files_url = instance.__dict__.get('files_url', _DRIVE_GUARD_UNLOADED)
    instance._loaded_drive_item_id = instance.__dict__.get(
        'sharepoint_drive_item_id', _DRIVE_GUARD_UNLOADED
    )
    instance._drive_item_id_confirmed = False


def _apply_drive_item_guard(instance, save_kwargs):
    """Clear a stale drive item id when files_url changed without a confirmed id."""
    if instance._state.adding or getattr(instance, '_drive_item_id_confirmed', False):
        return
    loaded_url = getattr(instance, '_loaded_files_url', _DRIVE_GUARD_UNLOADED)
    loaded_id = getattr(instance, '_loaded_drive_item_id', _DRIVE_GUARD_UNLOADED)
    if loaded_url is _DRIVE_GUARD_UNLOADED or loaded_id is _DRIVE_GUARD_UNLOADED:
        return
    current_id = instance.sharepoint_drive_item_id or ''
    if not current_id:
        return
    if (instance.files_url or '') != (loaded_url or '') and current_id == (loaded_id or ''):
        instance.sharepoint_drive_item_id = ''
        update_fields = save_kwargs.get('update_fields')
        if update_fields is not None and 'sharepoint_drive_item_id' not in update_fields:
            save_kwargs['update_fields'] = list(update_fields) + ['sharepoint_drive_item_id']


class Contract(AuditModel):
    company = models.ForeignKey('Company', on_delete=models.PROTECT, related_name='contracts', null=False, blank=True)
    idiq_contract = models.ForeignKey('IdiqContract', on_delete=models.CASCADE, null=True, blank=True)
    contract_number = models.CharField(max_length=25, null=True, blank=True, unique=True)
    pr_number = models.CharField(max_length=50, null=True, blank=True, verbose_name="PR Number")
    status = models.ForeignKey('ContractStatus', on_delete=models.CASCADE, null=True, blank=True)
    solicitation_type = models.CharField(max_length=50, null=True, blank=True, default='SDVOSB')
    prime = models.CharField(max_length=25, null=True, blank=True)
    prime_po_number = models.CharField(max_length=10, null=True, blank=True)
    date_closed = models.DateField(null=True, blank=True)
    date_canceled = models.DateField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='contract_closed_by',
    )
    cancelled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='contract_cancelled_by',
    )
    canceled_reason = models.ForeignKey('CanceledReason', on_delete=models.CASCADE, null=True, blank=True)
    po_number = models.CharField(max_length=10, null=True, blank=True) # maybe part of clin?
    tab_num = models.CharField(max_length=10, null=True, blank=True)  # maybe part of clin?
    buyer = models.ForeignKey('Buyer', on_delete=models.CASCADE, null=True, blank=True)
    contract_type = models.ForeignKey('ContractType', on_delete=models.CASCADE, null=True, blank=True)
    award_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    sales_class = models.ForeignKey('SalesClass', on_delete=models.CASCADE, null=True, blank=True)
    survey_date = models.DateField(null=True, blank=True)
    survey_type = models.CharField(max_length=10, null=True, blank=True)
    assigned_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='contract_assigned_user')
    assigned_date = models.DateField(null=True, blank=True)
    nist = models.BooleanField(null=True, blank=True)
    # CMMC (Cybersecurity Maturity Model Certification) requirement flags.
    # Auto-detected from the DD-1155 during intake (LLM-based) and manually
    # toggleable on the contract management screen. Independent booleans — a
    # single contract may carry more than one. No db_index: display flags,
    # not query predicates.
    cmmc_l1 = models.BooleanField(default=False)
    cmmc_l2_sa = models.BooleanField(default=False)
    cmmc_l2_c3pao = models.BooleanField(default=False)
    cmmc_l3 = models.BooleanField(default=False)
    files_url = models.CharField(max_length=400, null=True, blank=True)
    sharepoint_drive_item_id = models.CharField(
        max_length=128, blank=True, default='', db_index=True
    )
    reviewed = models.BooleanField(null=True, blank=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='contract_reviewed_by')
    reviewed_on = models.DateTimeField(null=True, blank=True)
    notes = GenericRelation('Note', related_query_name='contract')
    contract_value = models.FloatField(null=True, blank=True, default=0)
    planned_split = models.CharField(max_length=50, null=True, blank=True)
    plan_gross = models.DecimalField(max_digits=19, decimal_places=2, null=True, blank=True)
    # Contract-level Special Payment Terms (single source of truth)
    special_payment_terms = models.ForeignKey('SpecialPaymentTerms', on_delete=models.CASCADE, null=True, blank=True)
    payment_history = GenericRelation('PaymentHistory', related_query_name='contract')

    class Meta:
        db_table = 'contracts_contract'
        indexes = [
            # Foreign key indexes
            models.Index(fields=['idiq_contract'], name='contract_idiq_idx'),
            models.Index(fields=['status'], name='contract_status_idx'),
            models.Index(fields=['canceled_reason'], name='contract_cancel_reason_idx'),
            models.Index(fields=['buyer'], name='contract_buyer_idx'),
            models.Index(fields=['contract_type'], name='contract_type_idx'),
            models.Index(fields=['sales_class'], name='contract_sales_idx'),
            
            # Common search/filter fields
            models.Index(fields=['contract_number'], name='contract_number_idx'),
            models.Index(fields=['prime'], name='contract_prime_idx'),
            models.Index(fields=['prime_po_number'], name='contract_prime_po_number_idx'),
            models.Index(fields=['po_number'], name='contract_po_number_idx'),
            models.Index(fields=['tab_num'], name='contract_tab_num_idx'),
            models.Index(fields=['due_date'], name='contract_due_idx'),
            models.Index(fields=['award_date'], name='contract_award_idx'),
            models.Index(fields=['assigned_user'], name='contract_assigned_idx'),
            
            # Compound indexes for common query patterns
            models.Index(fields=['status', 'due_date'], name='contract_status_due_idx'),
            models.Index(fields=['reviewed'], name='contract_reviewed_idx'),
        ]

    def __str__(self):
        return f"Contract {self.contract_number}"

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        _snapshot_drive_item_state(instance)
        return instance

    def save(self, *args, **kwargs):
        if not self.company_id:
            self.company = Company.get_default_company()
        _apply_drive_item_guard(self, kwargs)
        super().save(*args, **kwargs)
        _snapshot_drive_item_state(self)
    
    @property
    def cmmc_any(self) -> bool:
        return bool(self.cmmc_l1 or self.cmmc_l2_sa or self.cmmc_l2_c3pao or self.cmmc_l3)

    @property
    def is_late(self) -> bool:
        """Evaluate shipment-based late status.

        This property queries CLINs and shipments unless the contract was loaded
        with ``late_status_clin_prefetch()``. Do not call it in an unprefetched
        loop over contracts.
        """
        from contracts.services.due_status import contract_is_late

        return contract_is_late(self)

    @property
    def total_split_value(self):
        from django.db.models import Sum
        return ClinSplit.objects.filter(
            clin__contract=self
        ).aggregate(total=Sum('split_value'))['total'] or 0

    @property
    def total_split_paid(self):
        from django.db.models import Sum
        return ClinSplit.objects.filter(
            clin__contract=self
        ).aggregate(total=Sum('split_paid'))['total'] or 0

    @property
    def adjusted_gross(self):
        """
        Contract-level realized adjusted gross profit.

        Formula: SUM(Clin.adjusted_gross) - packaging_deduction - charges_deduction

        where:
        charges_deduction = SUM(COALESCE(charge.billed_paid_amount, charge.estimated_amount))
        across ALL ContractLevelCharge rows, both action_type='charge' and 'advance' (CIA).
        CIA advances have estimated_amount always 0.00, so an unpaid advance contributes
        $0 to the deduction; once billed_paid_amount is set, that real cash paid to the
        supplier reduces adj gross exactly like a charge would (2026-07-17 fix — CIA
        advances were previously excluded here, which overstated adj gross by the full
        advance amount whenever the matching final CLIN payment only covered the
        remainder, e.g. SPE7L3-24-P-8222).

        packaging_deduction = COALESCE(amount_paid, quote_amount, 0) — the full packaging
        cost is deducted from adj gross. If paid, use the actual paid amount. If not yet
        paid, use the quoted amount as the estimate. Zero if no packaging exists.
        plan_gross is intentionally excluded — it is an independent planning benchmark.

        Clin.adjusted_gross already incorporates all finance line costs (CLIN-level
        and partial-scoped), so do NOT subtract finance_costs_total separately here —
        that would double-count finance costs.

        plan_gross is intentionally excluded. It is a planning benchmark ("what we
        thought we'd make") and is displayed separately on the Finance Audit page
        for comparison. It does not drive the Adj Gross number.

        NOTE: This property fires DB queries (CLIN fetch + packaging fetch).
        Do not call it inside loops over multiple contracts. Views that need
        contract-level adj gross in bulk must pre-aggregate (see FinanceAuditView).
        """
        clins_qs = self.clin_set.all()
        clin_adj_gross_sum = sum(
            (c.adjusted_gross for c in clins_qs),
            Decimal('0.00')
        )

        packaging_deduction = Decimal('0.00')
        try:
            pkg = self.packaging
            if pkg.amount_paid is not None and Decimal(str(pkg.amount_paid)) != Decimal('0'):
                packaging_deduction = Decimal(str(pkg.amount_paid))
            elif pkg.quote_amount is not None and Decimal(str(pkg.quote_amount)) != Decimal('0'):
                packaging_deduction = Decimal(str(pkg.quote_amount))
        except ContractPackaging.DoesNotExist:
            pass

        charges_deduction = Decimal('0.00')
        for charge in self.level_charges.all():
            if charge.billed_paid_amount is not None and Decimal(str(charge.billed_paid_amount)) != Decimal('0'):
                charges_deduction += Decimal(str(charge.billed_paid_amount))
            else:
                charges_deduction += Decimal(str(charge.estimated_amount))

        return clin_adj_gross_sum - packaging_deduction - charges_deduction

    def get_sharepoint_documents_url(self):
        """
        Build SharePoint folder URL for this contract's documents.
        Uses Company.sharepoint_base_url, sharepoint_site_name, sharepoint_documents_path when set;
        otherwise falls back to STATZ defaults.
        Closed/Cancelled contracts use Closed Contracts subfolder.
        For contracts under an IDIQ, path is: Contract {IDIQ number}/Delivery Order {this contract number}.
        Returns None if contract_number is missing.
        """
        from urllib.parse import quote
        if not self.contract_number:
            return None
        company = getattr(self, 'company', None)
        base_url = (company.sharepoint_base_url or '').strip().rstrip('/') if company else ''
        site_name = (company.sharepoint_site_name or '').strip() if company else ''
        docs_path = (company.sharepoint_documents_path or '').strip().rstrip('/') if company else ''
        if not base_url or not site_name or not docs_path:
            base_url = 'https://statzcorpgcch.sharepoint.us/sites'
            site_name = 'Statz'
            docs_path = 'Statz-Public/data/V87/aFed-DOD'
        base = f'{base_url}/{site_name}/Shared%20Documents/Forms/AllItems.aspx'
        root = f'/sites/{site_name}/Shared Documents/{docs_path}'
        status_desc = (self.status.description or '').strip() if self.status else ''
        closed_prefix = f'{root}/Closed Contracts/' if status_desc in ('Closed', 'Canceled') else f'{root}/'
        if self.idiq_contract and getattr(self.idiq_contract, 'contract_number', None):
            path = f'{closed_prefix}Contract {self.idiq_contract.contract_number}/Delivery Order {self.contract_number}'
        else:
            path = f'{closed_prefix}Contract {self.contract_number}'
        viewid = 'd4837fde%2D32f5%2D41cc%2Db723%2D09d5f692b2ea'
        return f'{base}?id={quote(path)}&viewid={viewid}'

    def get_sharepoint_relative_path(self):
        """
        Returns the relative SharePoint folder path for this contract,
        suitable for use with the Graph API (relative to the drive root).

        Path is built from Company.sharepoint_documents_path if configured,
        otherwise falls back to settings.SHAREPOINT_PATH_PREFIX, then
        to the hardcoded default 'Statz-Public/data/V87/aFed-DOD'.

        Examples:
            Regular contract:
                'Statz-Public/data/V87/aFed-DOD/Contract SPE3SE-26-V-0530/'

            Closed/Cancelled contract:
                'Statz-Public/data/V87/aFed-DOD/Closed Contracts/Contract SPE3SE-26-V-0530/'

            IDIQ Delivery Order (open):
                'Statz-Public/data/V87/aFed-DOD/Contract SPE3SE-26-V-0530/Delivery Order SPE7L0-26-F-3034/'

            IDIQ Delivery Order (closed/cancelled):
                'Statz-Public/data/V87/aFed-DOD/Closed Contracts/Contract SPE3SE-26-V-0530/Delivery Order SPE7L0-26-F-3034/'

        Returns:
            str: Relative path with trailing slash, or None if contract_number is missing.
        """
        from django.conf import settings

        if not self.contract_number:
            return None

        # Resolve the documents path prefix (company > settings > hardcoded default)
        company = getattr(self, 'company', None)
        docs_path = None
        if company:
            cp = (company.sharepoint_documents_path or '').strip().rstrip('/')
            if cp:
                docs_path = cp

        if not docs_path:
            docs_path = getattr(settings, 'SHAREPOINT_PATH_PREFIX', '').strip().rstrip('/')

        if not docs_path:
            docs_path = 'Statz-Public/data/V87/aFed-DOD'

        # Determine if this contract is closed or cancelled
        status_desc = (self.status.description or '').strip() if self.status else ''
        is_closed = status_desc in ('Closed', 'Canceled')

        # Build path segments
        if is_closed:
            base = f'{docs_path}/Closed Contracts'
        else:
            base = docs_path

        # IDIQ Delivery Order
        if self.idiq_contract and getattr(self.idiq_contract, 'contract_number', None):
            idiq_number = self.idiq_contract.contract_number
            path = f'{base}/Contract {idiq_number}/Delivery Order {self.contract_number}/'
        else:
            # Regular contract or IDIQ parent
            path = f'{base}/Contract {self.contract_number}/'

        return path


class ContractPackaging(AuditModel):
    """
    Packaging information for a contract. One contract may have at most one
    packhouse assignment. Some contracts have no packaging (services,
    repairs) — always guard access with `hasattr(contract, 'packaging')`
    or wrap in try/except `ContractPackaging.DoesNotExist`.

    Born during Processing (packhouse + quote_amount + notes captured by
    the analyst on the processing form) and copied here on finalization.
    Financial follow-up fields (amount_paid, payment_date, invoice_number)
    are populated later via the Finance Audit page.

    NOTE: We deliberately do NOT use `limit_choices_to={'is_packhouse': True}`
    on the packhouse FK. The `Supplier.is_packhouse` flag is treated as a
    sort/highlight hint in pickers, not as a hard filter. Some valid
    packhouse suppliers are not yet flagged, and analysts must be able
    to assign them without first editing the Supplier record.

    Upgrade path: If we ever need multiple packhouses per contract, change
    `contract` from OneToOneField to ForeignKey and add a `primary` boolean.
    Migration is straightforward.
    """
    contract = models.OneToOneField(
        'Contract',
        on_delete=models.CASCADE,
        related_name='packaging',
    )
    packhouse = models.ForeignKey(
        'suppliers.Supplier',
        on_delete=models.PROTECT,
        related_name='packaging_contracts',
    )
    quote_amount = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True,
    )
    amount_paid = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True,
    )
    payment_date = models.DateField(null=True, blank=True)
    invoice_number = models.CharField(max_length=100, null=True, blank=True)
    notes = models.TextField(null=True, blank=True)

    class Meta:
        verbose_name = 'Contract Packaging'
        verbose_name_plural = 'Contract Packaging'

    def __str__(self):
        return f"Packaging for {self.contract.contract_number} — {self.packhouse.name}"


class ContractLevelCharge(AuditModel):
    """
    Contract-level misc charges known at bid time (e.g. GSI Fee, Freight).
    Estimated amount reduces plan_gross at processing.
    Billed/paid amount (or estimated as fallback) reduces Contract.adjusted_gross.
    """
    contract = models.ForeignKey(
        'Contract',
        on_delete=models.CASCADE,
        related_name='level_charges',
    )
    label = models.CharField(max_length=100)
    ACTION_TYPE_CHOICES = [
        ('charge', 'Charge'),
        ('advance', 'CIA Advance'),
    ]
    action_type = models.CharField(
        max_length=20,
        choices=ACTION_TYPE_CHOICES,
        default='charge',
        help_text="'charge' is a misc contract-level cost (e.g. GSI Fee, Freight). "
                  "'advance' is a CIA pre-payment to the supplier. Both deduct from "
                  "adj_gross once billed_paid_amount is set — see Contract.adjusted_gross.",
    )
    estimated_amount = models.DecimalField(max_digits=10, decimal_places=2)
    billed_paid_amount = models.DecimalField(
        max_digits=10, decimal_places=2,
        null=True, blank=True,
        help_text="Actual billed/paid amount. Leave blank until invoice is settled."
    )
    supplier = models.ForeignKey(
        'suppliers.Supplier',
        on_delete=models.PROTECT,
        related_name='level_charges',
        null=True,
        blank=True,
        help_text="Optional. Populate only when this charge is paid to a different supplier "
                  "than the main contract supplier (e.g. a packhouse for packaging fees)."
    )
    payment_date = models.DateField(
        null=True,
        blank=True,
        help_text="Date the charge was paid."
    )
    invoice_number = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="Supplier invoice number for this charge."
    )

    class Meta:
        db_table = 'contracts_contractlevelcharge'
        ordering = ['created_on']

    def __str__(self):
        return f"{self.label}: ${self.estimated_amount}"

    @property
    def effective_amount(self):
        """COALESCE(billed_paid_amount, estimated_amount)  used for adj_gross deduction."""
        if self.billed_paid_amount is not None and self.billed_paid_amount != Decimal('0.00'):
            return self.billed_paid_amount
        return self.estimated_amount

    @property
    def variance(self):
        """estimated_amount - billed_paid_amount. None if not yet paid."""
        if self.billed_paid_amount is None:
            return None
        return self.estimated_amount - self.billed_paid_amount


class ContractStatus(models.Model):
    description = models.TextField(null=True, blank=True)

    def __str__(self):
        return self.description


class ContractStatusHistory(models.Model):
    """
    Append-only audit log of every contract status transition.

    The Contract.status field remains the source of truth for the contract's
    CURRENT state (cached for query performance). This table is the source of
    truth for the contract's status HISTORY. The two are kept in sync inside
    the same DB transaction whenever status changes.

    Phase 1: dual-write with legacy fields (closed_by, cancelled_by, etc.).
    Phase 2 (future): legacy fields are removed; this table is sole source.
    """
    contract = models.ForeignKey(
        'Contract',
        related_name='status_history',
        on_delete=models.CASCADE,
    )
    from_status = models.ForeignKey(
        'ContractStatus',
        related_name='+',
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        help_text="Null for the initial creation row.",
    )
    to_status = models.ForeignKey(
        'ContractStatus',
        related_name='+',
        on_delete=models.PROTECT,
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name='+',
        on_delete=models.PROTECT,
    )
    changed_at = models.DateTimeField(default=timezone.now)
    reason = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'contracts_contractstatushistory'
        ordering = ['-changed_at', '-id']
        indexes = [
            models.Index(fields=['contract', '-changed_at'], name='csh_contract_changed_at_idx'),
        ]
        verbose_name = 'Contract Status History'
        verbose_name_plural = 'Contract Status History'

    def __str__(self):
        from_label = self.from_status.description if self.from_status else '(initial)'
        return f"{self.contract.contract_number}: {from_label} → {self.to_status.description} @ {self.changed_at:%Y-%m-%d %H:%M}"


class DfasImportBatch(models.Model):
    """
    One row per uploaded DFAS payment file.
    Tracks who uploaded what, when, and the aggregate outcome.
    """
    company = models.ForeignKey(
        'Company',
        on_delete=models.PROTECT,
        related_name='dfas_import_batches',
    )
    filename = models.CharField(max_length=255)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name='+',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    # Aggregate counts (set when the batch is finalized / resolved)
    row_count = models.IntegerField(default=0)
    imported_count = models.IntegerField(default=0)
    skipped_count = models.IntegerField(default=0)
    duplicate_count = models.IntegerField(default=0)
    unmatched_count = models.IntegerField(default=0)
    error_count = models.IntegerField(default=0)

    STATUS_CHOICES = [
        ('uploaded', 'Uploaded (awaiting review)'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='uploaded',
    )

    class Meta:
        db_table = 'contracts_dfasimportbatch'
        ordering = ['-uploaded_at', '-id']
        indexes = [
            models.Index(fields=['company', '-uploaded_at'], name='dfas_batch_co_uploaded_idx'),
            models.Index(fields=['status'], name='dfas_batch_status_idx'),
        ]
        verbose_name = 'DFAS Import Batch'
        verbose_name_plural = 'DFAS Import Batches'

    def __str__(self):
        return f"{self.filename} ({self.uploaded_at:%Y-%m-%d %H:%M})"


class DfasImportRow(models.Model):
    """
    One row per line in an uploaded DFAS file.
    Stores the verbatim source data forever (audit + dedup), plus the
    resolution outcome (matched contract/CLIN, the resulting PaymentHistory
    row if imported, and the disposition status).

    Dedup mechanism: when a new batch is being matched, this table is queried
    on (raw_voucher_no, raw_invoice_no, raw_clin) WHERE status='imported' to
    detect rows that have already been imported in a prior batch.
    """
    batch = models.ForeignKey(
        DfasImportBatch,
        related_name='rows',
        on_delete=models.CASCADE,
    )

    # Source row data (verbatim from DFAS file, never normalized away)
    raw_contract_no = models.CharField(max_length=50, blank=True, default='')
    raw_call_no = models.CharField(max_length=50, blank=True, default='')
    raw_clin = models.CharField(max_length=20, blank=True, default='')
    raw_voucher_no = models.CharField(max_length=50, blank=True, default='')
    raw_invoice_no = models.CharField(max_length=50, blank=True, default='')
    raw_payment_date = models.DateField(null=True, blank=True)
    raw_check_eft_amount = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True,
    )
    raw_data = models.JSONField(
        default=dict,
        help_text="The full DFAS row as parsed (key/value of all columns) for audit + future use.",
    )

    # Resolution / matching outcome
    STATUS_CHOICES = [
        ('pending', 'Pending review'),
        ('matched', 'Matched (ready to import)'),
        ('clin_missing', 'Contract matched, CLIN not found'),
        ('contract_missing', 'No contract match'),
        ('shipment_missing', 'Shipment selection needed'),
        ('duplicate', 'Duplicate (previously imported)'),
        ('skipped', 'Skipped by user'),
        ('imported', 'Imported'),
        ('error', 'Error'),
    ]
    status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        default='pending',
    )

    matched_contract = models.ForeignKey(
        'Contract',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )
    matched_idiq = models.ForeignKey(
        'IdiqContract',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )
    matched_clin = models.ForeignKey(
        'Clin',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )

    matched_shipment = models.ForeignKey(
        'ClinShipment',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        help_text=(
            "The ClinShipment this DFAS payment is applied to. "
            "Auto-assigned when possible. Null for legacy CLINs without shipments."
        ),
    )
    payment_history = models.ForeignKey(
        'PaymentHistory',
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
        help_text="The PaymentHistory row this DFAS row was imported as (null until imported).",
    )

    # Diagnostics
    match_notes = models.TextField(
        blank=True, default='',
        help_text="Human-readable notes about how the row was matched (or why it wasn't).",
    )
    error_message = models.TextField(
        blank=True, default='',
        help_text="Set when status='error'.",
    )

    created_on = models.DateTimeField(auto_now_add=True)
    resolved_on = models.DateTimeField(null=True, blank=True)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )

    class Meta:
        db_table = 'contracts_dfasimportrow'
        ordering = ['batch', 'id']
        indexes = [
            models.Index(fields=['batch', 'status'], name='dfas_row_batch_status_idx'),
            models.Index(
                fields=['raw_voucher_no', 'raw_invoice_no', 'raw_clin'],
                name='dfas_row_dedup_idx',
            ),
            models.Index(fields=['status'], name='dfas_row_status_idx'),
        ]
        verbose_name = 'DFAS Import Row'
        verbose_name_plural = 'DFAS Import Rows'

    def __str__(self):
        return f"Row {self.id} ({self.raw_contract_no} / {self.raw_clin}) — {self.get_status_display()}"


class Clin(AuditModel):
    company = models.ForeignKey('Company', on_delete=models.PROTECT, related_name='clins', null=False, blank=True)
    ORIGIN_DESTINATION_CHOICES = [
        ('O', 'Origin'),
        ('D', 'Destination'),
    ]
    
    ITEM_TYPE_CHOICES = [
        ('P', 'Production'),
        ('G', 'GFAT'),
        ('C', 'CFAT'),
        ('L', 'PLT'),
        ('M', 'Miscellaneous'),
        ('Q', 'QN / PQDR'),
        ('D', 'PQDR'),
    ]

    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, null=True, blank=True)
    item_number = models.CharField(max_length=20, null=True, blank=True) # This is the Item Number of the CLIN 0001, 0002, etc.
    item_type = models.CharField(max_length=20, null=True, blank=True, choices=ITEM_TYPE_CHOICES) # This is the Type of CLIN (Production, GFAT, CFAT, PLT)  
    item_value = models.DecimalField(max_digits=19, decimal_places=4, null=True, blank=True) # This is the Value in $ for the CLIN
    unit_price = models.DecimalField(max_digits=19, decimal_places=4, null=True, blank=True) # This is the Unit Price in $ for the CLIN Data maps to PPP_Cont
    po_num_ext = models.CharField(max_length=5, null=True, blank=True) # What do we use this for?
    tab_num = models.CharField(max_length=10, null=True, blank=True)
    clin_po_num = models.CharField(max_length=10, null=True, blank=True) # What do we use this for?
    po_number = models.CharField(max_length=10, null=True, blank=True) # What do we use this for?
    clin_type = models.ForeignKey('ClinType', on_delete=models.CASCADE, null=True, blank=True)
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE, null=True, blank=True)
    nsn = models.ForeignKey(Nsn, on_delete=models.PROTECT, null=True, blank=True)
    ia = models.CharField(max_length=5, null=True, blank=True, choices=ORIGIN_DESTINATION_CHOICES) #Should this be two fields?
    fob = models.CharField(max_length=5, null=True, blank=True, choices=ORIGIN_DESTINATION_CHOICES)
    order_qty = models.FloatField(null=True, blank=True)
    uom = models.CharField(max_length=10, null=True, blank=True)
    ship_qty = models.FloatField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    supplier_due_date = models.DateField(null=True, blank=True)
    ship_date = models.DateField(null=True, blank=True)
    pod_date = models.DateField(null=True, blank=True)
    pod_complete = models.BooleanField(default=False)
    notes = GenericRelation('Note', related_query_name='clin')
    payment_history = GenericRelation('PaymentHistory', related_query_name='clin')

    # CLIN_Finance
    special_payment_terms = models.ForeignKey('SpecialPaymentTerms', on_delete=models.CASCADE, null=True, blank=True) # Moved to Contract
    special_payment_terms_paid = models.BooleanField(null=True, blank=True) # Moved to Contract
    price_per_unit = models.DecimalField(max_digits=19, decimal_places=2, null=True, blank=True) # data maps to PPP_Sup
    quote_value = models.DecimalField(max_digits=19, decimal_places=2, null=True, blank=True) # Possible name change to quote_value? this is being populated with contract value
    paid_amount = models.DecimalField(max_digits=19, decimal_places=2, null=True, blank=True)
    paid_date = models.DateField(null=True, blank=True)
    wawf_payment = models.DecimalField(max_digits=19, decimal_places=2, null=True, blank=True)
    wawf_recieved = models.DateField(null=True, blank=True)
    wawf_invoice = models.CharField(max_length=25, null=True, blank=True)
    special_payment_terms_interest = models.DecimalField(max_digits=19, decimal_places=2, null=True, blank=True)
    special_payment_terms_party = models.CharField(max_length=50, null=True, blank=True)

    # Log Fields (from old Gov Actions / Log section)
    log_status = models.TextField(null=True, blank=True)
    log_notes = models.TextField(null=True, blank=True)

    class Meta:
        db_table = 'contracts_clin'
        indexes = [
            # Foreign key indexes
            models.Index(fields=['contract'], name='clin_contract_idx'),
            models.Index(fields=['clin_type'], name='clin_type_idx'),
            models.Index(fields=['supplier'], name='clin_supplier_idx'),
            models.Index(fields=['nsn'], name='clin_nsn_idx'),
            models.Index(fields=['special_payment_terms'], name='clin_payment_terms_idx'),
            
            # Common search/filter fields
            models.Index(fields=['po_number'], name='clin_po_number_idx'),
            models.Index(fields=['tab_num'], name='clin_tab_num_idx'),
            models.Index(fields=['due_date'], name='clin_due_date_idx'),
            models.Index(fields=['supplier_due_date'], name='clin_supp_due_date_idx'),
            models.Index(fields=['ship_date'], name='clin_ship_date_idx'),
            
            # Compound indexes for common query patterns
            models.Index(fields=['contract', 'due_date'], name='clin_contract_due_idx'),
            models.Index(fields=['supplier', 'due_date'], name='clin_supp_due_idx'),
        ]

    def __str__(self):
        contract_number = self.contract.contract_number if self.contract else 'No Contract'
        return f"CLIN {self.id} for Contract {contract_number}"

    def save(self, *args, **kwargs):
        if not self.company_id:
            if self.contract and self.contract.company_id:
                self.company_id = self.contract.company_id
            else:
                self.company = Company.get_default_company()
        super().save(*args, **kwargs)
    
    @property
    def _shipping_completion_date(self):
        """Return the shipment date that completed the ordered quantity.

        This property queries child shipments unless they were prefetched with
        ``late_status_shipment_prefetch()``. Do not call it in an unprefetched
        loop over CLINs.
        """
        from contracts.services.due_status import clin_completion_ship_date

        return clin_completion_ship_date(self)

    @property
    def is_late(self) -> bool:
        """Return whether the completing shipment was after the CLIN due date."""
        from contracts.services.due_status import is_late

        return is_late(
            due_date=self.due_date,
            completion_date=self._shipping_completion_date,
        )

    @property
    def is_target_ship_late(self) -> bool:
        """Return whether completion was after the supplier target ship date."""
        from contracts.services.due_status import is_late

        return is_late(
            due_date=self.supplier_due_date,
            completion_date=self._shipping_completion_date,
        )

    @property
    def total_shipped(self):
        return self.shipments.aggregate(Sum('ship_qty'))['ship_qty__sum'] or 0

    @property
    def gross_before_finance(self):
        """
        Income minus cost for this CLIN, before finance lines.

        Income is wawf_payment when non-zero, else item_value. Cost is
        paid_amount when non-zero, else quote_value. adjusted_gross is this
        value minus every finance line's amount_billed. Do not recompute
        either formula anywhere else.
        """
        def coalesce_decimal(*values):
            for v in values:
                d = Decimal(str(v)) if v is not None else Decimal('0')
                if d != Decimal('0'):
                    return d
            return Decimal('0')

        income = coalesce_decimal(self.wawf_payment, self.item_value)
        cost = coalesce_decimal(self.paid_amount, self.quote_value)
        return income - cost

    @property
    def adjusted_gross(self):
        """
        Realized gross profit for this CLIN.

        Income side: use wawf_payment (actual customer payment received, may include
        government interest) if non-zero, otherwise fall back to item_value (contracted
        amount). This means adj_gross reflects realized income once the government pays,
        including any interest. Before payment lands, item_value is used as the projection.

        Cost side: use paid_amount (actual supplier payment) if populated and
        non-zero, otherwise fall back to quote_value (contracted supplier cost).

        Finance line costs (CLIN-level and partial-level) are subtracted from
        the result.

        Lifecycle examples:
        - At award:        adj_gross ~= item_value - quote_value - finance_costs  (no payment yet)
        - Post-payment:    adj_gross ~= wawf_payment - paid_amount - finance_costs  (actual realized)
        - With interest:   adj_gross ~= (item_value + interest) - paid_amount - finance_costs
        """
        gross = self.gross_before_finance

        prefetched = getattr(self, "_prefetched_objects_cache", None)
        if prefetched is not None and "finance_lines" in prefetched:
            finance_costs = Decimal("0.00")
            for line in prefetched["finance_lines"]:
                finance_costs += line.amount_billed or Decimal("0.00")
        else:
            finance_costs = (
                self.finance_lines.aggregate(total=Sum('amount_billed'))['total']
                or Decimal('0.00')
            )
        return gross - finance_costs

class ClinShipment(AuditModel):
    """
    Model for tracking individual shipments for a CLIN.
    Allows multiple shipments to be recorded against a single CLIN.
    """
    clin = models.ForeignKey(Clin, on_delete=models.CASCADE, related_name='shipments')
    name = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="User-defined shipment name (e.g. 'Shipment 1'). Defaults to 'Shipment N' display when blank."
    )
    ship_qty = models.FloatField(null=True, blank=True)
    uom = models.CharField(max_length=10, null=True, blank=True)  # Unit of Measure
    ship_date = models.DateField(null=True, blank=True)
    comments = models.TextField(null=True, blank=True)
    pod_date = models.DateField(null=True, blank=True)

    # Financial fields — added for partial shipment financial tracking
    quote_value = models.DecimalField(
        max_digits=19, decimal_places=2,
        null=True, blank=True,
        help_text="Supplier cost for this shipment (ship_qty × price_per_unit). Auto-calculated but editable."
    )
    item_value = models.DecimalField(
        max_digits=19, decimal_places=2,
        null=True, blank=True,
        help_text="Contract value for this shipment (ship_qty × unit_price). Auto-calculated but editable."
    )
    paid_amount = models.DecimalField(
        max_digits=19, decimal_places=2,
        null=True, blank=True,
        help_text="Amount paid by government for this partial shipment."
    )
    wawf_payment = models.DecimalField(
        max_digits=19, decimal_places=2,
        null=True, blank=True,
        help_text="Customer pay / WAWF payment received for this partial shipment."
    )
    paid_date = models.DateField("Paid Date", null=True, blank=True)
    wawf_payment_date = models.DateField("Customer Pay Date", null=True, blank=True)

    @property
    def auto_quote_value(self):
        """Returns ship_qty × clin.price_per_unit as a suggested quote value."""
        if self.ship_qty is None:
            return Decimal('0.00')
        price = self.clin.price_per_unit if self.clin.price_per_unit else Decimal('0.00')
        return Decimal(str(self.ship_qty)) * Decimal(str(price))

    @property
    def auto_item_value(self):
        """Returns ship_qty × clin.unit_price as a suggested item value."""
        if self.ship_qty is None:
            return Decimal('0.00')
        price = self.clin.unit_price if self.clin.unit_price else Decimal('0.00')
        return Decimal(str(self.ship_qty)) * Decimal(str(price))

    @property
    def finance_lines_for_audit(self):
        """Returns finance lines attached to this specific partial shipment."""
        return self.finance_lines.annotate(
            amount_paid_sum=Sum('payments__amount')
        ).order_by('created_on')

    @property
    def finance_billed_sum(self):
        """Total amount billed across all finance lines for this shipment."""
        result = self.finance_lines.aggregate(
            total=Sum('amount_billed')
        )['total']
        return result or Decimal('0.00')

    class Meta:
        ordering = ['-ship_date', '-created_on']
        indexes = [
            models.Index(fields=['clin'], name='clinship_clin_idx'),
            models.Index(fields=['ship_date'], name='clinship_date_idx'),
            # Compound index for common query patterns
            models.Index(fields=['clin', 'ship_date'], name='clinship_clin_date_idx'),
        ]

    def __str__(self):
        return f"Shipment of {self.ship_qty} {self.uom} on {self.ship_date} for CLIN {self.clin.id}"


class ShipmentPaymentPlan(AuditModel):
    """Lazy planning overlay for a ClinShipment in the Supplier Payment Forecast.
    Stores Jenny's intentions only  never money, never 'paid' state (those derive
    from quote_value/paid_amount). Created on first action against a shipment."""
    shipment = models.OneToOneField(
        ClinShipment,
        on_delete=models.CASCADE,
        related_name="payment_plan",
    )
    planned_pay_date = models.DateField(null=True, blank=True)
    note = models.TextField(blank=True, default="")
    on_hold = models.BooleanField(default=False)

    def __str__(self):
        return f"PaymentPlan(shipment={self.shipment_id})"



class ClinSplit(models.Model):
    clin = models.ForeignKey(
        'Clin',
        on_delete=models.CASCADE,
        related_name='splits'
    )
    company_name = models.CharField(max_length=100)
    split_value = models.DecimalField(
        max_digits=19, decimal_places=2, null=True, blank=True
    )
    split_paid = models.DecimalField(
        max_digits=19, decimal_places=2, null=True, blank=True
    )
    percentage = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Split percentage for this company on this CLIN (e.g. 60.00 = 60%). "
                  "Percentages across all splits for a given CLIN should sum to 100. "
                  "Used by Recalc Splits to compute split_value from Adj Gross."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    modified_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['company_name']
        verbose_name = 'CLIN Split'
        verbose_name_plural = 'CLIN Splits'
        db_table = 'contracts_clinsplit'

    def __str__(self):
        return f"{self.company_name} Split for CLIN {self.clin.id}"


class PaymentHistory(AuditModel):
    """
    Model for tracking payment history for both Contracts and CLINs.
    Uses ContentType framework to allow generic relations to different models.
    """
    PAYMENT_TYPE_CHOICES = [
        # Contract-level payment types
        ('contract_value', 'Contract Value'),
        ('plan_gross', 'Plan Gross'),
        ('packaging_quote', 'Packaging Quote'),
        ('packaging_paid', 'Packaging Paid'),

        # CLIN-level payment types
        ('item_value', 'Item Value'),
        ('quote_value', 'Quote Value'),
        ('paid_amount', 'Paid Amount'),
        ('wawf_payment', 'Customer Payment'),  # display label; DB value remains wawf_payment

        # Partial shipment (ClinShipment) payment types
        ('partial_item_value', 'Partial Item Value'),
        ('partial_quote_value', 'Partial Quote Value'),
        ('partial_paid_amount', 'Partial Paid Amount'),
        ('partial_wawf_payment', 'Partial Customer Payment'),
    ]

    # Generic relation fields
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')

    # Payment details
    payment_type = models.CharField(max_length=50, choices=PAYMENT_TYPE_CHOICES)
    payment_amount = models.DecimalField(
        max_digits=15,
        decimal_places=2,
    )
    payment_date = models.DateField()
    payment_info = models.TextField(blank=True, null=True)
    reference_number = models.CharField(max_length=50, blank=True, null=True)
    
    class Meta:
        ordering = ['-payment_date', '-created_on']
        verbose_name_plural = 'Payment histories'
        indexes = [
            models.Index(fields=['content_type', 'object_id']),
            models.Index(fields=['payment_type']),
            models.Index(fields=['payment_date']),
        ]

    def __str__(self):
        return f"{self.content_object} - {self.get_payment_type_display()} - {self.payment_amount}"

    @property
    def entity_type(self):
        """Returns the type of entity this payment is associated with (e.g., 'contract' or 'clin')"""
        return self.content_type.model

    @classmethod
    def get_contract_payment_types(cls):
        """Returns payment types that are valid for contracts"""
        return [
            'contract_value',
            'plan_gross',
        ]

    @classmethod
    def get_clin_payment_types(cls):
        """Returns payment types that are valid for CLINs"""
        return [
            'item_value',
            'quote_value',
            'paid_amount',
            'wawf_payment',
        ]

    @classmethod
    def get_clinshipment_payment_types(cls):
        """Returns payment types valid for ClinShipment partials."""
        return [
            'partial_item_value',
            'partial_quote_value',
            'partial_paid_amount',
            'partial_wawf_payment',
        ]

    @classmethod
    def get_contract_packaging_payment_types(cls):
        """Returns payment types valid for ContractPackaging."""
        return ['packaging_quote', 'packaging_paid']

    def clean(self):
        """Validates that the payment type is appropriate for the content object"""
        if self.content_type.model == 'contract' and self.payment_type not in self.get_contract_payment_types():
            raise ValidationError({
                'payment_type': f'Payment type {self.get_payment_type_display()} is not valid for contracts'
            })
        elif self.content_type.model == 'clin' and self.payment_type not in self.get_clin_payment_types():
            raise ValidationError({
                'payment_type': f'Payment type {self.get_payment_type_display()} is not valid for CLINs'
            })
        elif self.content_type.model == 'clinshipment' and self.payment_type not in self.get_clinshipment_payment_types():
            raise ValidationError({
                'payment_type': f'Payment type {self.get_payment_type_display()} is not valid for partial shipments'
            })
        elif self.content_type.model == 'contractpackaging' and self.payment_type not in self.get_contract_packaging_payment_types():
            raise ValidationError({
                'payment_type': f'Payment type {self.get_payment_type_display()} is not valid for contract packaging'
            })
        super().clean()

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)


class FinanceLineType(models.Model):
    name = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'contracts_financelinetype'
        ordering = ['name']

    def __str__(self):
        return self.name


class ContractFinanceLine(AuditModel):
    clin = models.ForeignKey('Clin', on_delete=models.CASCADE, related_name='finance_lines')
    partial = models.ForeignKey(
        'ClinShipment',
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='finance_lines',
        help_text='When set, this finance line is scoped to this partial shipment; when null, it is CLIN-level only.',
    )
    line_type = models.CharField(max_length=100)
    description = models.CharField(max_length=255, blank=True, null=True)
    amount_billed = models.DecimalField(max_digits=15, decimal_places=2)

    class Meta:
        db_table = 'contracts_contractfinanceline'
        ordering = ['clin', 'created_on']

    def __str__(self):
        return f"{self.line_type} — {self.clin} — ${self.amount_billed}"

    @property
    def amount_paid(self):
        return self.payments.aggregate(total=Sum('amount'))['total'] or Decimal('0.00')

    @property
    def amount_remaining(self):
        return self.amount_billed - self.amount_paid

    @property
    def payment_status(self):
        paid = self.amount_paid
        if paid <= 0:
            return 'UNPAID'
        elif paid >= self.amount_billed:
            return 'PAID'
        else:
            return 'PARTIAL'


class FinanceLinePayment(AuditModel):
    finance_line = models.ForeignKey(
        'ContractFinanceLine',
        on_delete=models.CASCADE,
        related_name='payments',
    )
    amount = models.DecimalField(
        max_digits=15,
        decimal_places=2,
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    payment_date = models.DateField()
    note = models.CharField(max_length=255, blank=True, null=True)

    class Meta:
        db_table = 'contracts_financelinepayment'
        ordering = ['payment_date', 'created_on']

    def __str__(self):
        return f"Payment ${self.amount} on {self.payment_date} for {self.finance_line}"


class IdiqContract(AuditModel):
    company = models.ForeignKey('Company', on_delete=models.PROTECT, related_name='idiq_contracts', default=1, null=False, blank=True)
    contract_number = models.CharField(max_length=50, null=True, blank=True)
    buyer = models.ForeignKey('Buyer', on_delete=models.CASCADE, null=True, blank=True)
    award_date = models.DateField(null=True, blank=True)

    term_length = models.IntegerField(null=True, blank=True)
    option_length = models.IntegerField(
        null=True,
        blank=True,
        help_text="Total option period length in months (e.g. 3 one-year options = 36).",
    )
    closed = models.BooleanField(null=True, blank=True)
    tab_num = models.CharField(max_length=10, null=True, blank=True)
    max_value = models.DecimalField(max_digits=19, decimal_places=2, null=True, blank=True)
    min_guarantee = models.DecimalField(max_digits=19, decimal_places=2, null=True, blank=True)
    alert_note = models.TextField(null=True, blank=True)
    files_url = models.CharField(max_length=200, null=True, blank=True)
    sharepoint_drive_item_id = models.CharField(max_length=128, blank=True, default='')
    notes = GenericRelation('Note', related_query_name='idiq_contract')

    class Meta:
        indexes = [
            # Foreign key indexes
            models.Index(fields=['buyer'], name='idiq_buyer_idx'),
            
            # Common search/filter fields
            models.Index(fields=['contract_number'], name='idiq_contract_num_idx'),
            models.Index(fields=['tab_num'], name='idiq_tab_num_idx'),
            models.Index(fields=['award_date'], name='idiq_award_idx'),
            models.Index(fields=['closed'], name='idiq_closed_idx'),
        ]

    def __str__(self):
        return f"IDIQ Contract {self.contract_number}"

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        _snapshot_drive_item_state(instance)
        return instance

    def save(self, *args, **kwargs):
        if not self.company_id:
            self.company = Company.get_default_company()
        _apply_drive_item_guard(self, kwargs)
        super().save(*args, **kwargs)
        _snapshot_drive_item_state(self)

    def get_sharepoint_documents_url(self):
        """
        Build a SharePoint folder URL for this IDIQ contract's documents.
        Uses Company-level SharePoint settings from the active company when available;
        otherwise falls back to STATZ defaults.
        Closed IDIQs (self.closed == True) use the 'Closed Contracts' subfolder.
        Returns None if contract_number is blank.

        NOTE: IdiqContract has no company FK. Resolve the active company using
        the same pattern as the rest of the app: import Company and call
        Company.get_default_company() as the fallback. However, since IdiqContract
        does not have a company FK, always use Company.get_default_company() here.
        """
        from urllib.parse import quote
        from contracts.models import Company

        if not self.contract_number:
            return None

        company = Company.get_default_company()
        base_url = (company.sharepoint_base_url or '').strip().rstrip('/') if company else ''
        site_name = (company.sharepoint_site_name or '').strip() if company else ''
        docs_path = (company.sharepoint_documents_path or '').strip().rstrip('/') if company else ''

        if not base_url or not site_name or not docs_path:
            base_url = 'https://statzcorpgcch.sharepoint.us/sites'
            site_name = 'Statz'
            docs_path = 'Statz-Public/data/V87/aFed-DOD'

        base = f'{base_url}/{site_name}/Shared%20Documents/Forms/AllItems.aspx'
        root = f'/sites/{site_name}/Shared Documents/{docs_path}'

        if self.closed:
            folder_path = f'{root}/Closed Contracts/Contract {self.contract_number}'
        else:
            folder_path = f'{root}/Contract {self.contract_number}'

        viewid = 'd4837fde%2D32f5%2D41cc%2Db723%2D09d5f692b2ea'
        return f'{base}?id={quote(folder_path)}&viewid={viewid}'


_IDIQ_DEPENDENT_LABELS = {
    'contract_set': 'Delivery orders',
    'idiqcontractdetails_set': 'NSN / supplier pairs',
    'scan_filing_logs': 'Scan filing logs',
    'notes': 'Notes',
}

# Scanner snapshots only. The FK is SET_NULL, so deleting the IDIQ unlinks the
# row and leaves the folder for the next scan. Never add a user-entered model here.
from contracts.models_folder_scan import ScannedFolder  # noqa: E402

IDIQ_DEPENDENT_EXEMPT_MODELS = (ScannedFolder,)

IDIQ_DELETE_BLOCKED_SUFFIX = (
    'Close this IDIQ only if it is genuinely finished. '
    'If it is a duplicate, it needs to be merged into the other record first.'
)


def get_idiq_dependents(idiq):
    """Return [(label, count)] for every relation to this IDIQ with count > 0.

    Walks ``_meta.related_objects`` plus GenericRelations so a new FK to
    IdiqContract blocks delete automatically. Scanner snapshots in
    ``IDIQ_DEPENDENT_EXEMPT_MODELS`` are skipped.
    """
    exempt = set(IDIQ_DEPENDENT_EXEMPT_MODELS)
    accessors = [
        rel.get_accessor_name()
        for rel in IdiqContract._meta.related_objects
        if rel.related_model not in exempt
    ]
    accessors += [
        f.name for f in IdiqContract._meta.private_fields
        if isinstance(f, GenericRelation)
    ]
    dependents = []
    for accessor in accessors:
        count = getattr(idiq, accessor).count()
        if count:
            label = _IDIQ_DEPENDENT_LABELS.get(accessor, accessor.replace('_', ' ').capitalize())
            dependents.append((label, count))
    return dependents


def idiq_delete_blocked_message(dependents):
    parts = ', '.join(f'{label} ({count})' for label, count in dependents)
    return f"This IDIQ can't be deleted because it still has: {parts}. {IDIQ_DELETE_BLOCKED_SUFFIX}"


class IdiqContractDetails(models.Model):
    idiq_contract = models.ForeignKey(IdiqContract, on_delete=models.CASCADE)
    nsn = models.ForeignKey(Nsn, on_delete=models.CASCADE)
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE)
    min_order_qty = models.CharField(max_length=50, null=True, blank=True)
    supplier_part_number = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text="Supplier's part number for this NSN (e.g. SMTC-18). "
                  "Parsed from IDIQ award document or entered manually.",
    )

    class Meta:
        indexes = [
            models.Index(fields=['idiq_contract'], name='idiq_details_contract_idx'),
            models.Index(fields=['nsn'], name='idiq_details_nsn_idx'),
            models.Index(fields=['supplier'], name='idiq_details_supplier_idx'),
            # Compound index for common query pattern
            models.Index(fields=['idiq_contract', 'nsn'], name='idiq_details_contract_nsn_idx'),
        ]

    def __str__(self):
        return f"Details for IDIQ Contract {self.idiq_contract.contract_number}"


class SpecialPaymentTerms(models.Model):
    code = models.CharField(max_length=5, null=True, blank=True)
    terms = models.CharField(max_length=30)
    net_days = models.IntegerField(
        null=True,
        blank=True,
        help_text=(
            "Number of days after the supplier ship date that payment is due. "
            "0 = due on ship (COD/COS). Leave blank if this term has no fixed "
            "day count  rows using it will be flagged 'no terms' in the "
            "payment forecast rather than given a fabricated due date."
        ),
    )

    def __str__(self):
        return self.terms


class Buyer(models.Model):
    description = models.TextField(null=True, blank=True)
    address = models.ForeignKey('Address', on_delete=models.CASCADE, null=True, blank=True)

    def __str__(self):
        return self.description

class ContractType(models.Model):
    description = models.TextField(null=True, blank=True)


    def __str__(self):
        return self.description

class ClinType(models.Model):
    description = models.TextField(null=True, blank=True)
    raw_text = models.TextField(null=True, blank=True)

    def __str__(self):
        return self.description

class CanceledReason(models.Model):
    description = models.TextField(null=True, blank=True)

    def __str__(self):
        return self.description

class SalesClass(models.Model):
    sales_team = models.TextField(null=True, blank=True)

    def __str__(self):
        return self.sales_team

class Note(AuditModel):
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.PositiveIntegerField()
    content_object = GenericForeignKey('content_type', 'object_id')
    note = models.TextField(null=True, blank=True)
    note_tag = models.CharField(max_length=20, blank=True, null=True, default='')
    assigned_to = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='assigned_notes',
    )
    company = models.ForeignKey('Company', on_delete=models.PROTECT, null=True, blank=True, related_name='notes')

    class Meta:
        indexes = [
            models.Index(fields=["content_type", "object_id"]),
        ]

    def __str__(self):
        return f"Note for {self.content_type.name} {self.object_id}"

    def save(self, *args, **kwargs):
        if not self.company_id and self.content_object is not None and hasattr(self.content_object, 'company_id'):
            self.company_id = getattr(self.content_object, 'company_id', None)
        super().save(*args, **kwargs)
    


class AcknowledgementLetter(models.Model):
    SALUTATION_CHOICES = [
        ('Mr.', 'Mr.'),
        ('Mrs.', 'Mrs.'),
        ('Ms.', 'Ms.'),
        ('Dr.', 'Dr.'),
        ('Prof.', 'Prof.'),
        ('', 'None'),
    ]

    clin = models.ForeignKey('Clin', on_delete=models.CASCADE)
    letter_date = models.DateField(null=True, blank=True)
    salutation = models.CharField(max_length=10, choices=SALUTATION_CHOICES, null=True, blank=True)
    addr_fname = models.CharField(max_length=50, null=True, blank=True)
    addr_lname = models.CharField(max_length=50, null=True, blank=True)
    supplier = models.CharField(max_length=100, null=True, blank=True)
    st_address = models.CharField(max_length=100, null=True, blank=True)
    city = models.CharField(max_length=50, null=True, blank=True)
    state = models.CharField(max_length=20, null=True, blank=True)
    zip = models.CharField(max_length=10, null=True, blank=True)
    po = models.CharField(max_length=50, null=True, blank=True)
    po_ext = models.CharField(max_length=10, null=True, blank=True)
    contract_num = models.CharField(max_length=50, null=True, blank=True)
    statz_contact = models.CharField(max_length=100, null=True, blank=True)
    statz_contact_title = models.CharField(max_length=50, null=True, blank=True)
    statz_contact_phone = models.CharField(max_length=20, null=True, blank=True)
    statz_contact_email = models.EmailField(null=True, blank=True)
    fat_due_date = models.DateField(null=True, blank=True)
    plt_due_date = models.DateField(null=True, blank=True)
    supplier_due_date = models.DateField(null=True, blank=True)
    dpas_priority = models.CharField(max_length=10, null=True, blank=True)
    is_user_edited = models.BooleanField(
        default=False,
        help_text=(
            "Set to True when the letter is sent to the contract folder. "
            "While False, the prefill logic re-runs on every page open, "
            "overwriting all fields with current contract data."
        ),
    )
    created_on = models.DateTimeField(auto_now_add=True)
    modified_on = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='acknowledgement_letters_created')
    modified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='acknowledgement_letters_modified')

    class Meta:
        ordering = ['-modified_on']
        verbose_name = 'Acknowledgement Letter'
        verbose_name_plural = 'Acknowledgement Letters'

    def __str__(self):
        return f'Acknowledgement Letter for CLIN {self.clin.id} - {self.letter_date}'


class AcknowledgmentLetterTemplate(models.Model):
    sharepoint_file_id = models.CharField(max_length=500, default='')
    sharepoint_file_name = models.CharField(max_length=255, default='')
    rev_number = models.CharField(max_length=50)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, on_delete=models.SET_NULL,
        related_name='uploaded_ack_templates'
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=False)

    class Meta:
        ordering = ['-uploaded_at']

    def __str__(self):
        return f"Rev {self.rev_number} — {self.uploaded_at.date()}"

    def activate(self):
        """Deactivate all others and set this one active."""
        AcknowledgmentLetterTemplate.objects.exclude(pk=self.pk).update(is_active=False)
        self.is_active = True
        self.save(update_fields=['is_active'])

    @classmethod
    def get_active(cls):
        return cls.objects.filter(is_active=True).first()


class ClinAcknowledgment(AuditModel):
    clin = models.ForeignKey(Clin, on_delete=models.CASCADE)
    po_to_supplier_bool = models.BooleanField(null=True, blank=True)
    po_to_supplier_date = models.DateField(null=True, blank=True)
    po_to_supplier_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='clin_acknowledgment_po_to_supplier')
    clin_reply_bool = models.BooleanField(null=True, blank=True)
    clin_reply_date = models.DateField(null=True, blank=True)
    clin_reply_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='clin_acknowledgment_clin_reply')
    po_to_qar_bool = models.BooleanField(null=True, blank=True)
    po_to_qar_date = models.DateField(null=True, blank=True)
    po_to_qar_user = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='clin_acknowledgment_po_to_qar')

    def __str__(self):
        return f"Acknowledgment for CLIN {self.clin.id}"


class GovAction(AuditModel):
    """Gov Actions linked to Contract (PAR, RFV, ECP, QN, NCR, SWO tracking)."""
    ACTION_CHOICES = [
        ('PAR', 'PAR'),
        ('RFV', 'RFV'),
        ('ECP', 'ECP'),
        ('QN', 'QN'),
        ('NCR', 'NCR'),
        ('SWO', 'SWO'),
    ]
    REQUEST_CHOICES = [
        ('Admin', 'Admin'),
        ('Technical', 'Technical'),
        ('Extension', 'Extension'),
        ('Cancellation', 'Cancellation'),
        ('Qty Change', 'Qty Change'),
        ('Litigation', 'Litigation'),
        ('Price', 'Price'),
        ('Waiver', 'Waiver'),
        ('Other', 'Other'),
    ]
    INITIATED_CHOICES = [
        ('STATZ', 'STATZ'),
        ('Gov', 'Gov'),
        ('Supplier', 'Supplier'),
    ]
    company = models.ForeignKey('Company', on_delete=models.PROTECT, null=True, blank=True, related_name='gov_actions')
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name='gov_actions')
    action = models.CharField(max_length=20, choices=ACTION_CHOICES, null=True, blank=True)
    number = models.CharField(max_length=50, null=True, blank=True)
    request = models.CharField(max_length=30, choices=REQUEST_CHOICES, null=True, blank=True)
    date_submitted = models.DateField(null=True, blank=True)
    date_closed = models.DateField(null=True, blank=True)
    initiated = models.CharField(max_length=20, choices=INITIATED_CHOICES, null=True, blank=True)

    class Meta:
        db_table = 'contracts_govaction'
        ordering = ['-date_submitted', '-created_on']
        verbose_name = 'Gov Action'
        verbose_name_plural = 'Gov Actions'

    def __str__(self):
        return f"{self.get_action_display() or self.action} {self.number or ''} - {self.contract.contract_number}"

    def save(self, *args, **kwargs):
        if not self.company_id and self.contract_id:
            self.company_id = self.contract.company_id
        super().save(*args, **kwargs)


class Address(models.Model):
    address_line_1 = models.TextField(null=True, blank=True)
    address_line_2 = models.TextField(null=True, blank=True)
    city = models.TextField(null=True, blank=True)
    state = models.TextField(null=True, blank=True)
    zip = models.CharField(max_length=15, null=True, blank=True)

    def __str__(self):
        # Create a list of address components, filtering out None values
        address_parts = [
            self.address_line_1 or '',
            self.address_line_2 or '',
            self.city or '',
            self.state or '',
            self.zip or ''
        ]
        # Join non-empty parts with spaces
        return ' '.join(part for part in address_parts if part)

class NoteActivity(models.Model):
    """Action history follows its note through CLIN moves and deletion."""
    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name='activities')
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    occurred_at = models.DateTimeField(default=timezone.now)
    kind = models.CharField(max_length=24)
    detail = models.CharField(max_length=640, blank=True)
    reminder_id = models.PositiveIntegerField(null=True)

    class Meta:
        indexes = [models.Index(fields=['note', 'occurred_at'], name='note_activity_time')]


class Reminder(models.Model):
    reminder_title = models.CharField(max_length=50, null=True, blank=True)
    reminder_text = models.TextField(null=True, blank=True)
    reminder_date = models.DateField(null=True, blank=True)
    reminder_user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='created_reminders')
    reminder_completed = models.BooleanField(null=True, blank=True)
    reminder_completed_date = models.DateField(null=True, blank=True)
    reminder_completed_user = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='completed_reminders')
    note = models.ForeignKey('Note', on_delete=models.CASCADE, null=True, blank=True, related_name='note_reminders')
    company = models.ForeignKey('Company', on_delete=models.PROTECT, null=True, blank=True, related_name='reminders')
    original_reminder_date = models.DateField(null=True, blank=True)
    extension_count = models.PositiveSmallIntegerField(default=0)
    preset_key = models.CharField(max_length=20, blank=True, default='')

    class Meta:
        indexes = [
            models.Index(fields=["note"]),
        ]

    def __str__(self):
        note_type = "Standalone"
        if self.note:
            content_type = self.note.content_type.model
            object_id = self.note.object_id
            note_type = f"Note for {content_type.capitalize()} {object_id}"
        return f"{self.reminder_title} - {self.reminder_date.strftime('%Y-%m-%d') if self.reminder_date else 'No date'} ({note_type})"

class Expedite(models.Model):
    contract = models.ForeignKey(Contract, on_delete=models.CASCADE)
    initiated = models.BooleanField(null=True, blank=True, default=False)
    initiateddate = models.DateField(null=True, blank=True)
    initiatedby = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='expedite_initiated')
    successful = models.BooleanField(null=True, blank=True, default=False)
    successfuldate = models.DateField(null=True, blank=True)
    successfulby = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='expedite_successful')
    used = models.BooleanField(null=True, blank=True, default=False)
    useddate = models.DateField(null=True, blank=True)
    usedby = models.ForeignKey(User, on_delete=models.CASCADE, null=True, blank=True, related_name='expedite_used')
    
    class Meta:
        indexes = [
            models.Index(fields=['contract']),
        ]

    def __str__(self):
        return f"Expedite {self.contract.contract_number}"

class FolderStack(models.Model):
    name = models.CharField(max_length=20)
    description = models.TextField(null=True, blank=True)
    color = models.CharField(max_length=20)
    order = models.IntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    modified_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name

class FolderTracking(AuditModel):
    STACK_CHOICES = [
        ('0 - NONE', 'NONE'),
        ('1 - COS', 'COS'),
        ('2 - PACK', 'PACK'),
        ('3 - PROCESS', 'PROCESS'),
        ('4 - W4QAR', 'W4QAR'),
        ('5 - W4BOL', 'W4BOL'),
        ('6 - W4POS', 'W4POS'),
        ('7 - W4POD', 'W4POD'),
        ('8 - W4PAY', 'W4PAY'),
        ('9 - QSIGN', 'QSIGN'),
        ('10 - PAID', 'PAID'),
    ]

    STACK_COLORS = {
        '0 - NONE': 'white',
        '1 - COS': 'gold',
        '2 - PACK': 'blue',
        '3 - PROCESS': 'lightblue',
        '4 - W4QAR': 'yellow',
        '5 - W4BOL': 'green',
        '6 - W4POS': 'salmon',
        '7 - W4POD': 'lavender',
        '8 - W4PAY': 'grey',
        '9 - QSIGN': 'teal',
        '10 - PAID': 'red',
    }

    # Visible Fields
    stack_id = models.ForeignKey('FolderStack', on_delete=models.CASCADE, related_name='folder_tracking')
    stack = models.CharField(max_length=20, choices=STACK_CHOICES)
    contract = models.ForeignKey('Contract', on_delete=models.CASCADE, related_name='folder_tracking')
    partial = models.CharField(max_length=20, null=True, blank=True)
    rts_email = models.BooleanField(default=False)
    qb_inv = models.CharField(max_length=10, null=True, blank=True)
    wawf = models.BooleanField(default=False)
    wawf_qar = models.BooleanField(default=False)
    vsm_scn = models.CharField(max_length=20, null=True, blank=True)
    sir_scn = models.CharField(max_length=20, null=True, blank=True)
    tracking = models.CharField(max_length=20, null=True, blank=True)
    tracking_number = models.CharField(max_length=20, null=True, blank=True)
    sort_data = models.CharField(max_length=20, null=True, blank=True)
    note = models.TextField(null=True, blank=True)
    highlight = models.BooleanField(default=False)

    # Behind the scenes fields
    closed = models.BooleanField(default=False)
    date_added = models.DateField(auto_now_add=True)
    date_closed = models.DateField(null=True, blank=True)
    added_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='folder_tracking_added')
    closed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='folder_tracking_closed')

    class Meta:
        indexes = [
            models.Index(fields=['contract'], name='fld_track_contract_idx'),
            models.Index(fields=['stack'], name='fld_track_stack_idx'),
            models.Index(fields=['closed'], name='fld_track_closed_idx'),
            models.Index(fields=['date_added'], name='fld_track_added_idx'),
            models.Index(fields=['date_closed'], name='fld_track_dclosed_idx'),
            # Compound indexes for common query patterns
            models.Index(fields=['contract', 'stack'], name='fld_track_con_stack_idx'),
            models.Index(fields=['closed', 'stack'], name='fld_track_cls_stack_idx'),
        ]

    def __str__(self):
        return f"Folder Tracking - {self.contract.contract_number} ({self.stack})"

    @property
    def stack_color(self):
        return self.STACK_COLORS.get(self.stack, '')

    def close_record(self, user):
        """
        Close the record instead of deleting it
        """
        self.closed = True
        self.date_closed = timezone.now().date()
        self.closed_by = user
        self.modified_by = user
        self.save()

    def toggle_highlight(self, user):
        """
        Toggle the highlight status of the record
        """
        self.highlight = not self.highlight
        self.modified_by = user
        self.save()

class ExportTiming(models.Model):
    row_count = models.IntegerField()
    export_time = models.FloatField()
    timestamp = models.DateTimeField(auto_now_add=True)
    filters_applied = models.JSONField(default=dict)

    @classmethod
    def get_estimated_time(cls, row_count):
        """
        Get estimated export time based on historical data.
        Uses weighted average of recent exports, giving more weight to:
        1. More recent exports
        2. Exports with similar row counts
        3. Exports with similar filters
        """
        if row_count <= 0:
            return 1  # Minimum 1 second for empty exports
            
        # Get the last 10 export timings, ordered by most recent
        recent_timings = cls.objects.order_by('-timestamp')[:10]
        
        if not recent_timings:
            # If no historical data, use a conservative estimate
            return max(1, row_count * 0.015)  # Base estimate of 15ms per row
            
        total_weight = 0
        weighted_time_per_row = 0
        
        for timing in recent_timings:
            # Calculate time per row for this export
            time_per_row = timing.export_time / timing.row_count if timing.row_count > 0 else 0
            
            # Calculate weights based on different factors
            recency_weight = 1.0  # Most recent entries get full weight
            if timing.timestamp:
                # Reduce weight for older entries (weight reduces by 10% per day, minimum 0.1)
                days_old = (timezone.now() - timing.timestamp).days
                recency_weight = max(0.1, 1.0 - (days_old * 0.1))
            
            # Size similarity weight (1.0 for exact match, decreasing as difference increases)
            size_ratio = min(timing.row_count, row_count) / max(timing.row_count, row_count)
            size_weight = size_ratio ** 2  # Square to emphasize similarity
            
            # Combine weights
            total_weight_this_entry = recency_weight * size_weight
            
            weighted_time_per_row += time_per_row * total_weight_this_entry
            total_weight += total_weight_this_entry
        
        # Calculate final weighted average time per row
        avg_time_per_row = (
            weighted_time_per_row / total_weight if total_weight > 0 
            else 0.015  # Default to 15ms per row if weights sum to 0
        )
        
        # Add 10% buffer for safety
        estimated_time = (avg_time_per_row * row_count) * 1.1
        
        # Ensure minimum of 1 second
        return max(1, estimated_time)


class ContractLogExportJob(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_RUNNING = 'running'
    STATUS_DONE = 'done'
    STATUS_FAILED = 'failed'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pending'),
        (STATUS_RUNNING, 'Running'),
        (STATUS_DONE, 'Done'),
        (STATUS_FAILED, 'Failed'),
    ]

    company = models.ForeignKey(Company, on_delete=models.CASCADE)
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    filters_applied = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=STATUS_PENDING)
    requested_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    row_count = models.IntegerField(null=True, blank=True)
    error_message = models.TextField(blank=True, default='')
    file_path = models.CharField(max_length=500, blank=True, default='')

    class Meta:
        ordering = ['-requested_at']


class TrackerSchema(models.Model):
    SYSTEM_COLUMN_IDS = ['__contract__', '__po__', '__close__']

    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='tracker_schemas')
    name = models.CharField(max_length=255)
    columns = models.JSONField(default=list)
    column_order = models.JSONField(default=list)
    system_col_widths = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    modified_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    def next_column_id(self):
        import random
        existing = {col['id'] for col in self.columns}
        while True:
            candidate = f"col_{random.randint(100, 9999)}"
            if candidate not in existing:
                return candidate

    def resolved_column_order(self):
        """Return the full display order, healing missing/stale IDs."""
        user_ids = [c['id'] for c in self.columns]
        all_ids = self.SYSTEM_COLUMN_IDS + user_ids
        saved = list(self.column_order or [])
        kept = [x for x in saved if x in all_ids]
        missing = [x for x in all_ids if x not in kept]
        return kept + missing


class ContractRecord(models.Model):
    schema = models.ForeignKey(TrackerSchema, on_delete=models.CASCADE, related_name='records')
    contract = models.ForeignKey('Contract', null=True, blank=True, on_delete=models.SET_NULL, related_name='tracker_records')
    data = models.JSONField(default=dict)
    ui_state = models.JSONField(default=dict)
    status_sort_index = models.IntegerField(default=0)
    is_closed = models.BooleanField(default=False)
    closed_at = models.DateTimeField(null=True, blank=True)
    date_added = models.DateField(auto_now_add=True)
    added_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='tracker_records_added')

    class Meta:
        ordering = ['status_sort_index', 'date_added']
        indexes = [
            models.Index(fields=['schema', 'status_sort_index']),
            models.Index(fields=['schema', 'is_closed']),
        ]

    def __str__(self):
        if self.contract:
            return f"Record {self.pk} — {self.contract.contract_number}"
        return f"Record {self.pk}"

    def is_highlighted(self):
        return self.ui_state.get('is_highlighted', False)


# =============================================================================
# CLIN Fix Tool (sunset cleanup)
# -----------------------------------------------------------------------------
# These models exist solely to support the legacy CLIN reclassification tool
# at /contracts/<pk>/clin-fix/. The feature is scheduled for removal once
# data cleanup is complete. Do not couple other features to these tables.
# =============================================================================


class ClinReclassificationLog(models.Model):
    """
    Audit log of every CLIN reclassification performed via the CLIN Fix tool.
    Stores a full JSON snapshot of the original Clin row so the conversion is
    recoverable if needed. Original Clin rows are hard-deleted after conversion.
    """
    DESTINATION_CHOICES = [
        ('contract_level_charge', 'Contract Level Cost'),
        ('finance_line', 'Contract Finance Line'),
        ('partial_shipment', 'Partial Shipment'),
        ('deleted', 'Deleted (Garbage Row)'),
    ]

    contract = models.ForeignKey(
        'Contract',
        on_delete=models.CASCADE,
        related_name='clin_reclassification_logs',
    )
    original_clin_id = models.IntegerField(
        help_text="The ID of the Clin row that was reclassified. Row no longer exists."
    )
    original_data = models.JSONField(
        help_text="Full snapshot of the original Clin row data, including all fields."
    )
    destination_type = models.CharField(max_length=25, choices=DESTINATION_CHOICES)
    destination_id = models.IntegerField(
        null=True, blank=True,
        help_text="ID of the new row created (ContractPackaging, ContractFinanceLine, or ClinShipment). Null for 'deleted'.",
    )
    notes_migrated_count = models.IntegerField(
        default=0,
        help_text="Number of Note rows migrated from the original Clin to the contract.",
    )
    payment_history_deleted_count = models.IntegerField(
        default=0,
        help_text="Number of PaymentHistory rows deleted with the original Clin.",
    )
    performed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='+',
    )
    performed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'contracts_clinreclassificationlog'
        ordering = ['-performed_at']
        indexes = [
            models.Index(fields=['contract', '-performed_at'], name='clinreclog_contract_idx'),
            models.Index(fields=['performed_by', '-performed_at'], name='clinreclog_user_idx'),
        ]

    def __str__(self):
        return f"Reclassified Clin {self.original_clin_id} → {self.get_destination_type_display()}"


class ClinReclassificationDraft(models.Model):
    """
    Autosaved draft state for the CLIN Fix tool. Stores in-progress
    reclassification decisions per user per CLIN. Deleted on successful
    commit. Unique per (contract, user, clin) so concurrent users don't
    overwrite each other.
    """
    DESTINATION_CHOICES = [
        ('contract_level_charge', 'Contract Level Cost'),
        ('finance_line', 'Contract Finance Line'),
        ('partial_shipment', 'Partial Shipment'),
        ('deleted', 'Deleted (Garbage Row)'),
    ]

    contract = models.ForeignKey(
        'Contract',
        on_delete=models.CASCADE,
        related_name='clin_reclassification_drafts',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='+',
    )
    clin = models.ForeignKey(
        'Clin',
        on_delete=models.CASCADE,
        related_name='+',
    )
    destination_type = models.CharField(max_length=25, choices=DESTINATION_CHOICES)
    staged_data = models.JSONField(
        default=dict,
        help_text="Destination-specific field values entered by the user.",
    )
    parent_clin = models.ForeignKey(
        'Clin',
        on_delete=models.CASCADE,
        null=True, blank=True,
        related_name='+',
        help_text="For partial_shipment destination: the Clin this partial belongs to.",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'contracts_clinreclassificationdraft'
        ordering = ['-updated_at']
        constraints = [
            models.UniqueConstraint(
                fields=['contract', 'user', 'clin'],
                name='unique_draft_per_clin_per_user',
            ),
        ]
        indexes = [
            models.Index(fields=['user', '-updated_at'], name='clinrecdraft_user_idx'),
            models.Index(fields=['contract', 'user'], name='clinrecdraft_contract_user_idx'),
        ]

    def __str__(self):
        return f"Draft (Clin {self.clin_id} → {self.destination_type}) by {self.user_id}"


class POSnippet(models.Model):
    company = models.ForeignKey(
        'Company',
        on_delete=models.CASCADE,
        related_name='po_snippets',
    )
    title = models.CharField(max_length=200)
    category = models.CharField(max_length=100, blank=True, default='')
    body = models.TextField()
    sort_order = models.IntegerField(default=0)

    class Meta:
        ordering = ['category', 'sort_order', 'title']
        verbose_name = 'PO Snippet'
        verbose_name_plural = 'PO Snippets'

    def __str__(self):
        return self.title


class CompanyPOProfile(models.Model):
    """Per-company letterhead / Ship-To block used when rendering POs.
    One row per Company. Edited in admin (values TBD with Barb)."""
    company = models.OneToOneField('Company', on_delete=models.CASCADE, related_name='po_profile')
    ship_to_name = models.CharField(max_length=150, blank=True, default='')
    ship_to_attn = models.CharField(max_length=150, blank=True, default='')
    ship_to_title = models.CharField(max_length=100, blank=True, default='')
    address_line_1 = models.CharField(max_length=200, blank=True, default='')
    address_line_2 = models.CharField(max_length=200, blank=True, default='')
    city = models.CharField(max_length=100, blank=True, default='')
    state = models.CharField(max_length=50, blank=True, default='')
    zip = models.CharField(max_length=15, blank=True, default='')
    phone = models.CharField(max_length=40, blank=True, default='')
    email = models.EmailField(blank=True, default='')
    cage_code = models.CharField(max_length=20, blank=True, default='')
    default_footer = models.TextField(blank=True, default='')
    signature_image_base64 = models.TextField(
        blank=True, default='',
        help_text=(
            "Base64-encoded data URL of the company signature image "
            "(e.g. data:image/png;base64,...). Rendered on printed POs. "
            "Set via the PO editor page signature modal or admin."
        ),
    )
    letterhead_html = models.TextField(
        blank=True, default='',
        help_text=(
            "Trusted, admin-authored HTML for the printed letterhead block "
            "(company legal name, CAGE codes, address, parent companies, "
            "phones, tagline). Rendered as-is next to the company logo."
        ),
    )
    contact_note = models.CharField(
        max_length=200, blank=True, default='',
        help_text="Optional extra line in the 'Per Contract' contact block (e.g. 'for shipping instructions').",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Company PO Profile'
        verbose_name_plural = 'Company PO Profiles'

    def __str__(self):
        return f"PO Profile — {self.company.name}"


class PurchaseOrder(AuditModel):
    """A purchase order issued for a Contract. Exactly one per Contract.
    Vendor is resolved from the contract's CLIN suppliers at creation
    (auto when one distinct supplier; user-selected when more than one).
    Document-only: NOT linked to finance, splits, or audit transactions."""
    company = models.ForeignKey('Company', on_delete=models.PROTECT, related_name='purchase_orders')
    contract = models.OneToOneField('Contract', on_delete=models.CASCADE, related_name='purchase_order')
    supplier = models.ForeignKey(Supplier, on_delete=models.PROTECT, null=True, blank=True, related_name='purchase_orders')
    po_number = models.CharField(
        max_length=30, blank=True, default='',
        help_text="Editable PO number including any revision suffix, e.g. J00121A.",
    )
    po_date = models.DateField(null=True, blank=True)
    footer = models.TextField(blank=True, default='')
    vendor_name = models.CharField(max_length=200, blank=True, default='')
    vendor_address = models.TextField(blank=True, default='')
    ship_to_name = models.CharField(max_length=200, blank=True, default='')
    ship_to_contact = models.TextField(
        blank=True, default='',
        help_text="Multi-line contact block: attn, title, note, phone, email.",
    )

    class Meta:
        ordering = ['-modified_on']
        verbose_name = 'Purchase Order'
        verbose_name_plural = 'Purchase Orders'

    def __str__(self):
        return f"PO {self.po_number or self.pk} — {self.contract.contract_number}"


class POLineItem(models.Model):
    purchase_order = models.ForeignKey('PurchaseOrder', on_delete=models.CASCADE, related_name='line_items')
    sort_order = models.IntegerField(default=0)
    activity = models.TextField(blank=True, default='')
    qty = models.DecimalField(max_digits=19, decimal_places=4, null=True, blank=True)
    rate = models.DecimalField(max_digits=19, decimal_places=4, null=True, blank=True)
    amount = models.DecimalField(max_digits=19, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ['sort_order', 'id']
        verbose_name = 'PO Line Item'
        verbose_name_plural = 'PO Line Items'

    def __str__(self):
        return f"Line {self.sort_order} of PO {self.purchase_order_id}"


class PartnerReconciliation(models.Model):
    """
    Represents a single partner commission reconciliation upload event.
    Stores the parsed comparison between a partner's Excel report and
    STATZWeb's ClinSplit records.
    """
    company = models.ForeignKey(
        'Company',
        on_delete=models.CASCADE,
        related_name='partner_reconciliations',
    )
    partner_name = models.CharField(max_length=100)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='partner_reconciliations',
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    filename = models.CharField(max_length=255, blank=True)
    notes = models.TextField(blank=True, default='')

    # Summary counts — populated by the reconcile service
    total_partner_rows = models.IntegerField(default=0)
    matched_count = models.IntegerField(default=0)
    amount_discrepancy_count = models.IntegerField(default=0)
    payment_discrepancy_count = models.IntegerField(default=0)
    missing_in_statz_count = models.IntegerField(default=0)
    missing_in_partner_count = models.IntegerField(default=0)

    class Meta:
        ordering = ['-uploaded_at']
        verbose_name = 'Partner Reconciliation'
        verbose_name_plural = 'Partner Reconciliations'

    def __str__(self):
        return f"{self.partner_name} reconciliation — {self.uploaded_at:%Y-%m-%d}"

    @property
    def total_rows(self):
        return self.rows.count()

    @property
    def has_issues(self):
        return (
            self.amount_discrepancy_count
            + self.payment_discrepancy_count
            + self.missing_in_statz_count
            + self.missing_in_partner_count
        ) > 0


class PartnerReconciliationRow(models.Model):
    """
    Represents one reconciled row — either from the partner's Excel or
    a contract in our DB the partner omitted entirely.
    """
    STATUS_MATCH = 'match'
    STATUS_AMOUNT_DISCREPANCY = 'amount_discrepancy'
    STATUS_PAYMENT_DISCREPANCY = 'payment_discrepancy'
    STATUS_MISSING_IN_STATZ = 'missing_in_statz'
    STATUS_MISSING_IN_PARTNER = 'missing_in_partner'

    STATUS_CHOICES = [
        (STATUS_MATCH, 'Match'),
        (STATUS_AMOUNT_DISCREPANCY, 'Amount Discrepancy'),
        (STATUS_PAYMENT_DISCREPANCY, 'Payment Discrepancy'),
        (STATUS_MISSING_IN_STATZ, 'Missing in STATZ'),
        (STATUS_MISSING_IN_PARTNER, 'Missing in Partner Report'),
    ]

    PARTNER_TAB_TO_BE_PAID = 'TO BE PAID'
    PARTNER_TAB_PAID = 'PAID TO MSC'
    PARTNER_TAB_MISSING_INFO = 'MISSING INFORMATION'

    reconciliation = models.ForeignKey(
        PartnerReconciliation,
        on_delete=models.CASCADE,
        related_name='rows',
    )
    # FK to Contract — null when missing_in_statz (contract not found)
    contract = models.ForeignKey(
        'Contract',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='reconciliation_rows',
    )

    # From partner's Excel
    partner_contract_number = models.CharField(max_length=100, blank=True, default='')
    partner_po_number = models.CharField(max_length=100, blank=True, default='')
    partner_award_amount = models.DecimalField(
        max_digits=19, decimal_places=2, null=True, blank=True
    )
    partner_commission_amount = models.DecimalField(
        max_digits=19, decimal_places=2, null=True, blank=True,
        help_text="Value from the partner's commission column (e.g. MSC/PPI column)"
    )
    # Which tab this row came from in the partner's Excel
    partner_tab = models.CharField(max_length=50, blank=True, default='')

    # Snapshot from our DB at upload time
    statz_split_value = models.DecimalField(
        max_digits=19, decimal_places=2, null=True, blank=True,
        help_text="SUM of ClinSplit.split_value for this partner on this contract"
    )
    statz_split_paid = models.DecimalField(
        max_digits=19, decimal_places=2, null=True, blank=True,
        help_text="SUM of ClinSplit.split_paid for this partner on this contract"
    )
    contract_status_at_upload = models.CharField(max_length=100, blank=True, default='')
    contract_date_closed = models.DateField(null=True, blank=True)

    # Reconciliation result
    status = models.CharField(max_length=30, choices=STATUS_CHOICES)
    amount_variance = models.DecimalField(
        max_digits=19, decimal_places=2, null=True, blank=True,
        help_text="partner_commission_amount minus statz_split_value. "
                  "Positive = partner claims more than we have. Negative = we have more."
    )

    class Meta:
        ordering = ['status', 'partner_contract_number']
        verbose_name = 'Partner Reconciliation Row'
        verbose_name_plural = 'Partner Reconciliation Rows'

    def __str__(self):
        return f"{self.partner_contract_number} — {self.get_status_display()}"


class DfasPaymentNotice(models.Model):
    """One DFAS payment-notice email and where it was filed. Read-only against Contract."""

    STATUS_NEW = 'new'
    STATUS_FILED = 'filed'
    STATUS_UNMATCHED = 'unmatched'
    STATUS_ERROR = 'error'
    STATUS_CHOICES = [
        (STATUS_NEW, 'New'),
        (STATUS_FILED, 'Filed'),
        (STATUS_UNMATCHED, 'Unmatched'),
        (STATUS_ERROR, 'Error'),
    ]
    UNMATCHED_REASON_CHOICES = [
        ('', ''),
        ('parse_failed', 'Parse failed'),
        ('multiple_payments', 'Multiple payments'),
        ('contract_not_found', 'Contract not found'),
        ('ambiguous_contract', 'Ambiguous contract'),
        ('folder_missing', 'Folder missing'),
        ('upload_failed', 'Upload failed'),
    ]

    message_hash = models.CharField(max_length=64, unique=True)
    internet_message_id = models.CharField(max_length=998, blank=True, default='')
    graph_message_id = models.CharField(max_length=512, blank=True, default='')
    received_at = models.DateTimeField(null=True, blank=True)
    cage_code = models.CharField(max_length=10, blank=True, default='')
    contract_number_raw = models.CharField(max_length=64, blank=True, default='')
    contract_number_base = models.CharField(max_length=13, blank=True, default='')
    contract_mod = models.CharField(max_length=32, blank=True, default='')
    call_number_raw = models.CharField(max_length=64, blank=True, default='')
    call_number_base = models.CharField(max_length=13, blank=True, default='')
    invoice_number = models.CharField(max_length=64, blank=True, default='')
    invoice_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    payment_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    payment_date = models.DateField(null=True, blank=True)
    contract = models.ForeignKey(
        'contracts.Contract',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='dfas_payment_notices',
        db_index=False,
    )
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_NEW)
    unmatched_reason = models.CharField(
        max_length=32,
        blank=True,
        default='',
        choices=UNMATCHED_REASON_CHOICES,
    )
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.TextField(blank=True, default='')
    sharepoint_folder_path = models.CharField(max_length=1024, blank=True, default='')
    sharepoint_file_name = models.CharField(max_length=255, blank=True, default='')
    sharepoint_item_id = models.CharField(max_length=255, blank=True, default='')
    source_folder = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'contracts_dfas_payment_notice'
        ordering = ['-received_at']

    def __str__(self):
        label = self.invoice_number or self.message_hash[:12]
        return f"DFAS {label} ({self.status})"


from contracts.models_folder_scan import (  # noqa: E402, F401
    FolderRepairLog,
    FolderReviewIgnore,
    FolderScanLog,
    FolderScanRun,
    ScannedFolder,
)

