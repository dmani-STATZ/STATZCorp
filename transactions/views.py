from django.shortcuts import get_object_or_404, render
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_GET
from django.contrib.contenttypes.models import ContentType
from django.http import Http404

from contracts.services.company_scope import instance_in_company, is_company_scoped, scoped

from .models import Transaction
from .forms import TransactionForm, EditFieldForm
from .field_types import get_field_info, get_fk_label, WIDGET_FK_AUTOCOMPLETE, FK_SEARCH_CONFIG
from .utils import get_field_value_display, set_field_value, get_display_value


def _triples(app_label, model, fields):
    return {(app_label, model, field) for field in fields}


# Every (app_label, model, field) a template opens with openTransactionsEditModal.
# A field missing here cannot be read or written through transaction_edit_field.
EDITABLE_FIELDS = frozenset(
    _triples("contracts", "clin", (
        "item_number", "item_type", "clin_po_num", "ia", "fob", "nsn",
        "due_date", "order_qty", "uom", "unit_price", "item_value",
        "supplier", "supplier_due_date", "special_payment_terms",
        "price_per_unit", "quote_value", "ship_qty", "ship_date", "pod_date",
        "paid_amount", "paid_date", "wawf_payment", "wawf_recieved",
        "wawf_invoice", "special_payment_terms_paid",
    ))
    | _triples("contracts", "contract", (
        "contract_number", "po_number", "buyer", "award_date", "due_date",
        "sales_class", "solicitation_type", "contract_type", "nist", "status",
        "contract_value", "plan_gross", "planned_split",
    ))
    | _triples("contracts", "contractlevelcharge", (
        "label", "supplier", "estimated_amount", "billed_paid_amount",
        "payment_date", "invoice_number",
    ))
    | _triples("suppliers", "supplier", (
        "name", "cage_code", "dodaac", "allows_gsi", "supplier_type", "prime",
        "is_packhouse", "business_phone", "primary_phone", "business_email",
        "primary_email", "website_url", "probation", "conditional", "archived",
        "iso", "ppi", "special_terms",
    ))
)

def _require_object_in_company(request, model_class, object_id):
    """
    404 unless ``object_id`` is visible under the active company. Global models
    (Supplier, ...) always pass. A deleted company-owned row also 404s, since
    its owner can no longer be checked.
    """
    if model_class is None or not is_company_scoped(model_class):
        return
    company = getattr(request, "active_company", None)
    if not scoped(model_class._default_manager.all(), company).filter(pk=object_id).exists():
        raise Http404("Record not found")


CLIN_SHIPMENT_MONEY_FIELDS = frozenset({"paid_amount", "wawf_payment"})
# CLIN payment dates are rollups (MAX of the shipments) once a CLIN has shipments.
CLIN_SHIPMENT_DATE_FIELDS = frozenset({"paid_date", "wawf_recieved"})


@login_required
@require_GET
def transaction_list(request, content_type_id, object_id):
    """List all transactions for a given object (e.g. a contract). For modal or inline."""
    ct = get_object_or_404(ContentType, pk=content_type_id)
    _require_object_in_company(request, ct.model_class(), object_id)
    transactions = (
        Transaction.objects.filter(content_type=ct, object_id=object_id)
        .select_related("user")
        .order_by("-created_at")
    )
    return render(
        request,
        "transactions/partials/transaction_list.html",
        {"transactions": transactions, "content_type": ct, "object_id": object_id},
    )


@login_required
@require_GET
def transaction_detail(request, pk):
    """Detail of one transaction for the modal body (form with typed old/new value)."""
    transaction = get_object_or_404(Transaction.objects.select_related("user"), pk=pk)
    _require_object_in_company(
        request, transaction.content_type.model_class(), transaction.object_id
    )
    form = TransactionForm(
        content_type_id=transaction.content_type_id,
        field_name=transaction.field_name,
        instance=transaction,
    )
    return render(
        request,
        "transactions/partials/transaction_detail.html",
        {"transaction": transaction, "form": form},
    )


@login_required
@require_GET
def fk_search(request):
    """
    AJAX endpoint for Tom Select FK autocomplete in the transaction edit modal.

    Returns JSON { "results": [{ "value": "<pk>", "label": "<display text>" }] }
    for a given FK field and search query.

    Required params: content_type_id, field_name, q (min 3 characters).
    Optional: limit (default 20, max 50).
    Only serves fields that get_field_info() resolves as WIDGET_FK_AUTOCOMPLETE.
    """
    content_type_id = request.GET.get("content_type_id")
    field_name = request.GET.get("field_name")
    q = request.GET.get("q", "").strip()
    try:
        limit = min(int(request.GET.get("limit", 20)), 50)
    except (ValueError, TypeError):
        limit = 20

    if not content_type_id or not field_name:
        return JsonResponse(
            {"error": "content_type_id and field_name are required"}, status=400
        )
    if len(q) < 3:
        return JsonResponse({"results": []})

    info = get_field_info(int(content_type_id), field_name)
    if not info or info.get("widget_type") != WIDGET_FK_AUTOCOMPLETE:
        return JsonResponse(
            {"error": "Field is not an AJAX FK autocomplete field"}, status=400
        )

    try:
        ct = ContentType.objects.get(pk=content_type_id)
        model_class = ct.model_class()
        if not model_class:
            return JsonResponse({"error": "Unknown model"}, status=404)
        fk_field = model_class._meta.get_field(field_name)
        related_model = fk_field.remote_field.model
    except Exception:
        return JsonResponse({"error": "Unknown model or field"}, status=404)

    model_name = related_model.__name__.lower()
    search_fields = FK_SEARCH_CONFIG.get(model_name)

    if not search_fields:
        # Generic fallback: try common label attributes
        for attr in ("name", "description"):
            if hasattr(related_model, attr):
                search_fields = [attr]
                break

    if not search_fields:
        return JsonResponse({"results": []})

    from django.db.models import Q
    q_filter = Q()
    for sf in search_fields:
        q_filter |= Q(**{f"{sf}__icontains": q})

    qs = related_model.objects.filter(q_filter).order_by(search_fields[0])[:limit]
    results = [
        {"value": str(obj.pk), "label": get_fk_label(obj)}
        for obj in qs
    ]
    return JsonResponse({"results": results})


@login_required
def transaction_edit_field(request, content_type_id, object_id, field_name):
    """
    GET: Return HTML partial with edit form (table, field, old value, new value input) + history.
    POST: Validate, update model field, create Transaction, return JSON for page update.
    """
    ct = get_object_or_404(ContentType, pk=content_type_id)
    if (ct.app_label, ct.model, field_name) not in EDITABLE_FIELDS:
        return JsonResponse(
            {"success": False, "error": "This field cannot be edited here."},
            status=400,
        )
    model_class = ct.model_class()
    if not model_class:
        return JsonResponse({"success": False, "error": "Unknown model"}, status=404)
    try:
        instance = model_class.objects.get(pk=object_id)
    except model_class.DoesNotExist:
        return JsonResponse({"success": False, "error": "Record not found"}, status=404)
    if not instance_in_company(instance, getattr(request, "active_company", None)):
        return JsonResponse({"success": False, "error": "Record not found"}, status=404)

    try:
        field = model_class._meta.get_field(field_name)
    except LookupError:
        return JsonResponse({"success": False, "error": "Unknown field"}, status=404)

    field_info = get_field_info(content_type_id, field_name)
    if not field_info:
        return JsonResponse({"success": False, "error": "Field not supported"}, status=400)

    if request.method == "POST":
        if (
            model_class.__name__ == "Clin"
            and field_name == "pod_date"
            and instance.shipments.exists()
        ):
            return JsonResponse(
                {
                    "success": False,
                    "error": (
                        "POD Date is derived from the shipments. "
                        "Edit the shipment's POD Date in the Shipments popup."
                    ),
                },
                status=400,
            )
        if (
            model_class.__name__ == "Clin"
            and field_name in CLIN_SHIPMENT_MONEY_FIELDS
            and instance.shipments.exists()
        ):
            return JsonResponse(
                {
                    "success": False,
                    "error": "This CLIN has shipments. Edit Paid / Customer Pay on the shipments.",
                },
                status=400,
            )
        if (
            model_class.__name__ == "Clin"
            and field_name in CLIN_SHIPMENT_DATE_FIELDS
            and instance.shipments.exists()
        ):
            return JsonResponse(
                {
                    "success": False,
                    "error": "This CLIN has shipments. Edit dates on the shipments.",
                },
                status=400,
            )
        form = EditFieldForm(
            content_type_id=content_type_id,
            field_name=field_name,
            data=request.POST,
        )
        if not form.is_valid():
            error = (
                form.errors.get("new_value")
                or form.errors.get("note")
                or ["Invalid value"]
            )
            return JsonResponse(
                {"success": False, "error": error},
                status=400,
            )
        raw_new = form.cleaned_data.get("new_value") or ""
        note = form.cleaned_data.get("note") or None
        if not set_field_value(instance, field_name, raw_new):
            return JsonResponse({"success": False, "error": "Could not set value"}, status=400)
        instance._transaction_note = note
        try:
            instance.save(update_fields=[field_name])
        finally:
            del instance._transaction_note
        if model_class.__name__ == 'ClinShipment' and field_name == 'pod_date':
            from contracts.views.shipment_views import _sync_clin_ship_fields
            _sync_clin_ship_fields(instance.clin, request.user)
        # Reverse-derive the per-unit price when a CLIN contract value is edited.
        # The value the user typed is the source of truth; the per-unit price is
        # derived underneath and saved as its OWN save() so it gets its own
        # Transaction row (unit_price / price_per_unit are TRACKED). If order_qty
        # is missing or zero, the value stands alone and the per-unit is untouched.
        # NEVER recompute item_value/quote_value back from the rounded per-unit price.
        if model_class.__name__ == 'Clin' and field_name in ('item_value', 'quote_value'):
            from decimal import Decimal, InvalidOperation
            derive_map = {
                'item_value': 'unit_price',
                'quote_value': 'price_per_unit',
            }
            target_price_field = derive_map[field_name]
            qty = instance.order_qty
            value = getattr(instance, field_name, None)
            try:
                if qty is not None and Decimal(str(qty)) != Decimal('0') and value is not None:
                    derived = Decimal(str(value)) / Decimal(str(qty))
                    setattr(instance, target_price_field, derived)
                    instance.modified_by = request.user
                    # Separate save so the signal records a clean unit-price transaction.
                    instance.save(update_fields=[target_price_field, 'modified_by', 'modified_on'])
            except (InvalidOperation, ZeroDivisionError, TypeError):
                # Bad/zero qty -> leave value standing alone, do not crash the edit.
                pass
        derived = {}
        CLIN_FORWARD_DERIVE_FIELDS = {'order_qty', 'unit_price', 'price_per_unit'}
        if model_class.__name__ == 'Clin' and field_name in CLIN_FORWARD_DERIVE_FIELDS:
            from contracts.services.clin_compute import recompute_clin_derived_values
            derived = recompute_clin_derived_values(instance, request.user)
        # Keep Contract.po_number and every Clin.clin_po_num on that contract in sync.
        # View-layer only (mirrors derived-field pattern) so propagated saves audit
        # via signals without re-entering this cascade.
        po_sync = {}
        if model_class.__name__ == 'Clin' and field_name == 'clin_po_num':
            from contracts.services.clin_po_sync import sync_po_number
            po_sync = sync_po_number(instance, getattr(instance, 'clin_po_num'), request.user)
        elif model_class.__name__ == 'Contract' and field_name == 'po_number':
            from contracts.services.clin_po_sync import sync_po_number
            po_sync = sync_po_number(instance, getattr(instance, 'po_number'), request.user)
        new_display = get_display_value(instance, field_name)
        response_data = {
            "success": True,
            "field_name": field_name,
            "content_type_id": content_type_id,
            "object_id": object_id,
            "display_value": new_display,
        }
        if model_class.__name__ == 'Clin' and field_name in CLIN_FORWARD_DERIVE_FIELDS:
            response_data["derived_updates"] = {
                k: str(v) for k, v in derived.items()
            }
        if (
            (model_class.__name__ == 'Clin' and field_name == 'clin_po_num')
            or (model_class.__name__ == 'Contract' and field_name == 'po_number')
        ):
            response_data["po_sync_updates"] = po_sync
        if model_class.__name__ == 'Contract' and field_name == 'due_date':
            response_data["late_status"] = {
                "is_late": instance.is_late,
            }
        elif model_class.__name__ == 'Clin' and field_name in {
            'due_date',
            'supplier_due_date',
            'order_qty',
            'ship_qty',
            'ship_date',
        }:
            response_data["late_status"] = {
                "is_late": instance.is_late,
                "is_target_ship_late": instance.is_target_ship_late,
            }
        return JsonResponse(response_data)

    old_value_str = get_field_value_display(instance, field_name)
    # For AJAX FK autocomplete fields, compute the display label for the
    # currently-selected object so Tom Select can pre-populate the selection.
    initial_label = None
    if field_info.get("widget_type") == WIDGET_FK_AUTOCOMPLETE:
        related_obj = getattr(instance, field_name, None)
        if related_obj is not None:
            initial_label = get_fk_label(related_obj)

    form = EditFieldForm(
        content_type_id=content_type_id,
        field_name=field_name,
        initial_value=old_value_str,
        initial_label=initial_label,
    )
    transactions = (
        Transaction.objects.filter(content_type=ct, object_id=object_id, field_name=field_name)
        .select_related("user")
        .order_by("-created_at")[:20]
    )
    return render(
        request,
        "transactions/partials/transaction_edit.html",
        {
            "form": form,
            "table_name": ct.model,
            "field_name": field_name,
            "field_label": field_info.get("label", field_name),
            "old_value_display": get_display_value(instance, field_name),
            "transactions": transactions,
            "content_type_id": content_type_id,
            "object_id": object_id,
        },
    )
