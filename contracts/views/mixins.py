from django.core.exceptions import PermissionDenied

from contracts.services.company_scope import is_company_scoped, scoped


class ActiveCompanyQuerysetMixin:
    """
    Filters queryset by request.active_company. Models listed in
    contracts.services.company_scope.COMPANY_PATHS are scoped through that
    map (so CBVs and function views share one rule); any other model with a
    'company' ForeignKey is filtered on it directly.
    """

    def get_active_company(self):
        company = getattr(self.request, 'active_company', None)
        if not company:
            raise PermissionDenied("No active company set")
        return company

    def get_queryset(self):
        qs = super().get_queryset()
        model = getattr(self, 'model', None) or qs.model
        if is_company_scoped(model):
            return scoped(qs, self.get_active_company())
        if any(f.name == 'company' for f in model._meta.fields):
            qs = qs.filter(company=self.get_active_company())
        return qs
