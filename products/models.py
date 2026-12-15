from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone

from suppliers.models import Supplier


class AuditModel(models.Model):
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='products_%(class)s_created',
    )
    created_on = models.DateTimeField(default=timezone.now)
    modified_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name='products_%(class)s_modified',
    )
    modified_on = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self.id:
            self.created_on = timezone.now()
        self.modified_on = timezone.now()
        super().save(*args, **kwargs)


class Nsn(AuditModel):
    nsn_code = models.CharField(max_length=20, null=True, blank=True)
    nsn_normalized = models.CharField(
        max_length=13,
        blank=True,
        default='',
        editable=False,
        db_index=True,
    )
    description = models.TextField(null=True, blank=True)
    part_number = models.CharField(max_length=25, null=True, blank=True)
    revision = models.CharField(max_length=25, null=True, blank=True)
    notes = models.TextField(null=True, blank=True)
    unit_weight = models.DecimalField(
        max_digits=10, decimal_places=3, null=True, blank=True,
        help_text="Unit weight in pounds."
    )
    unit_length = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Unit length in inches."
    )
    unit_width = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Unit width in inches."
    )
    unit_height = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Unit height in inches."
    )
    packaging_notes = models.TextField(
        blank=True, default="",
        help_text="Hazmat, crating, ORM-D, or other special handling notes."
    )
    dimension_source_notes = models.TextField(
        blank=True, default="",
        help_text="Where the weight/dimension figures came from, e.g. 'vendor "
                  "spec sheet' or 'estimated from prior drawing'. Written by the "
                  "quote app's freight sub-modal."
    )
    dimensions_last_verified = models.DateField(
        null=True, blank=True,
        help_text="Date the weight/dimensions were last confirmed against a "
                  "real source. Stale dims produce bad freight adders."
    )
    directory_url = models.CharField(max_length=200, null=True, blank=True)
    suppliers = models.ManyToManyField(
        Supplier,
        related_name='capable_nsns',
        through='SupplierNSNCapability',
    )

    class Meta:
        db_table = 'contracts_nsn'

    def save(self, *args, **kwargs):
        from products.nsn_utils import normalize_nsn

        computed = normalize_nsn(self.nsn_code or '')
        self.nsn_normalized = computed if len(computed) <= 13 else ''
        super().save(*args, **kwargs)

    def __str__(self):
        return f"NSN {self.nsn_code}"


class SupplierNSNCapability(models.Model):
    nsn = models.ForeignKey(Nsn, on_delete=models.CASCADE)
    supplier = models.ForeignKey(Supplier, on_delete=models.CASCADE)
    lead_time_days = models.IntegerField(null=True, blank=True)
    price_reference = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    class Meta:
        db_table = 'supplier_nsn_capability'


class FlisPackagingLoad(models.Model):
    class Status(models.TextChoices):
        RUNNING = 'RUNNING'
        CURRENT = 'CURRENT'
        SUPERSEDED = 'SUPERSEDED'
        FAILED = 'FAILED'

    status = models.CharField(max_length=10, choices=Status.choices, default=Status.RUNNING)
    started_at = models.DateTimeField(default=timezone.now)
    finished_at = models.DateTimeField(null=True)
    run_by = models.CharField(max_length=150)
    source_dir = models.CharField(max_length=255)
    niins_wanted = models.PositiveIntegerField(default=0)
    packaging_rows_kept = models.PositiveIntegerField(default=0)
    freight_rows_kept = models.PositiveIntegerField(default=0)
    rows_read = models.JSONField(default=dict)
    error = models.TextField(blank=True)

    class Meta:
        db_table = 'products_flis_packaging_load'
        constraints = [
            models.UniqueConstraint(
                fields=['status'], condition=models.Q(status='CURRENT'), name='prod_flis_one_current',
            ),
        ]


class FlisPackaging(models.Model):
    load = models.ForeignKey(FlisPackagingLoad, on_delete=models.CASCADE, related_name='packaging')
    niin = models.CharField(max_length=9)
    pica_sica = models.CharField(max_length=1, blank=True)
    unpkg_weight = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    unpkg_length = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    unpkg_width = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    unpkg_height = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    pack_weight = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    pack_length = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    pack_width = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    pack_height = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    pack_cube = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    codes = models.JSONField(default=dict)
    unparsed = models.JSONField(default=dict)

    class Meta:
        db_table = 'products_flis_packaging'
        constraints = [
            models.UniqueConstraint(fields=['load', 'niin', 'pica_sica'], name='prod_flis_pack_key'),
        ]
        indexes = [models.Index(fields=['load', 'niin'], name='prod_flis_pack_niin')]


class FlisFreight(models.Model):
    load = models.ForeignKey(FlisPackagingLoad, on_delete=models.CASCADE, related_name='freight')
    niin = models.CharField(max_length=9)
    acty_cd = models.CharField(max_length=2, blank=True)
    nmfc = models.CharField(max_length=10, blank=True)
    nmfc_sub = models.CharField(max_length=5, blank=True)
    nmf_desc = models.CharField(max_length=100, blank=True)
    codes = models.JSONField(default=dict)

    class Meta:
        db_table = 'products_flis_freight'
        constraints = [
            models.UniqueConstraint(fields=['load', 'niin', 'acty_cd'], name='prod_flis_freight_key'),
        ]
        indexes = [models.Index(fields=['load', 'niin'], name='prod_flis_freight_niin')]
