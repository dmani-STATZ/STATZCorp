"""
Company scoping for company-owned models: the one place that knows how each
model reaches its owning ``Company``.

Use these instead of a bare ``get_object_or_404(Model, pk=...)`` on anything
listed in ``COMPANY_PATHS``:

    clin = get_scoped_or_404(request, Clin, pk=clin_id)
    qs = scoped(Contract.objects.select_related("status"), request.active_company)

A record owned by another company is a 404, never a 403, so callers cannot
probe which ids exist. A missing active company is a ``PermissionDenied``.

Views that wrap their body in ``try / except Exception`` must re-raise
``Http404`` and ``PermissionDenied`` (see ``SCOPE_EXCEPTIONS``), or the
generic handler turns a scope miss into a 400/500 with the exception text.

New by-id routes on these models must be added to
``contracts/tests/test_company_isolation.py``.
"""
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db.models import Q, QuerySet
from django.http import Http404
from django.shortcuts import get_object_or_404

# Model label -> ORM path to its owning Company. Clin goes through its
# contract (``contract__company``) to match the existing scoped views.
COMPANY_PATHS = {
    "contracts.Contract": "company",
    "contracts.Clin": "contract__company",
    "contracts.ClinShipment": "clin__contract__company",
    "contracts.ClinSplit": "clin__contract__company",
    "contracts.ContractLevelCharge": "contract__company",
    "contracts.AcknowledgementLetter": "clin__contract__company",
    "contracts.ClinAcknowledgment": "clin__contract__company",
    "contracts.FolderTracking": "contract__company",
    "contracts.Note": "company",
    "contracts.NoteActivity": "note__company",
    "contracts.Reminder": "company",
    "contracts.GovAction": "company",
    "contracts.PurchaseOrder": "company",
    "contracts.TrackerSchema": "company",
    "contracts.ContractRecord": "schema__company",
}

# IdiqContract is deliberately NOT listed. It has a company FK, but every IDIQ
# that predates that column (migration 0081, 2026-06) was stamped company 1,
# so scoping the IDIQ pages could hide real IDIQs from other companies. Fix
# the data first, then add "contracts.IdiqContract": "company" and
# "contracts.IdiqContractDetails": "idiq_contract__company" here.

# Models where a NULL company means "not owned by any company" rather than
# "orphaned". Notes on a Supplier have no company and stay visible to everyone.
NULL_COMPANY_IS_GLOBAL = frozenset({"contracts.Note"})

# Re-raise these from a view's catch-all ``except Exception`` block.
SCOPE_EXCEPTIONS = (Http404, PermissionDenied)


def _label(model):
    return model._meta.label


def company_path(model):
    """The ORM path from ``model`` to its Company, or None when it is global."""
    return COMPANY_PATHS.get(_label(model))


def is_company_scoped(model):
    return _label(model) in COMPANY_PATHS


def scoped(model_or_qs, company):
    """Filter a model or queryset down to rows owned by ``company``."""
    if isinstance(model_or_qs, QuerySet):
        qs = model_or_qs
    else:
        qs = model_or_qs._default_manager.all()
    path = company_path(qs.model)
    if path is None:
        raise ImproperlyConfigured(
            f"{_label(qs.model)} is not in company_scope.COMPANY_PATHS."
        )
    if company is None:
        raise PermissionDenied("An active company is required.")
    condition = Q(**{path: company})
    if _label(qs.model) in NULL_COMPANY_IS_GLOBAL:
        condition |= Q(**{f"{path}__isnull": True})
    return qs.filter(condition)


def get_scoped_or_404(request, model_or_qs, **lookup):
    """``get_object_or_404`` limited to the request's active company."""
    company = getattr(request, "active_company", None)
    return get_object_or_404(scoped(model_or_qs, company), **lookup)


def instance_company_id(instance):
    """Follow ``COMPANY_PATHS`` on a loaded instance. None if any link is empty."""
    path = company_path(type(instance))
    if path is None:
        return None
    current = instance
    parts = path.split("__")
    for part in parts[:-1]:
        current = getattr(current, part, None)
        if current is None:
            return None
    return getattr(current, f"{parts[-1]}_id", None)


def instance_in_company(instance, company):
    """
    True when ``instance`` may be used under ``company``.

    Models outside ``COMPANY_PATHS`` (Supplier, Nsn, ...) are global and always
    pass. A scoped instance with no resolvable company passes only for models
    in ``NULL_COMPANY_IS_GLOBAL``.
    """
    if not is_company_scoped(type(instance)):
        return True
    if company is None:
        return False
    owner_id = instance_company_id(instance)
    if owner_id is None:
        return _label(type(instance)) in NULL_COMPANY_IS_GLOBAL
    return owner_id == company.pk
