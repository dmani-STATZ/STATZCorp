import re

from django import forms
from django.core.exceptions import ValidationError

from quote.models import QuoteLeadContact, QuoteSupplierLead

_CAGE_RE = re.compile(r'^[A-Z0-9]{5}$')


class CageLookupForm(forms.Form):
    cage = forms.CharField(
        max_length=5,
        min_length=5,
        required=True,
        label='CAGE Code',
        widget=forms.TextInput(attrs={
            'autofocus': True,
            'autocomplete': 'off',
            'maxlength': 5,
            'class': 'form-control text-uppercase fs-5',
        }),
    )

    def clean_cage(self):
        value = self.cleaned_data['cage'].strip().upper()
        if not _CAGE_RE.match(value):
            raise ValidationError('CAGE must be exactly 5 letters or digits.')
        return value


class NsnLookupForm(forms.Form):
    """NSN Sources lookup: 13 characters, bare or hyphenated (4-2-3-4)."""

    nsn = forms.CharField(
        max_length=20,
        required=True,
        label='NSN',
        widget=forms.TextInput(attrs={
            'autofocus': True,
            'autocomplete': 'off',
            'maxlength': 20,
            'placeholder': '5340-01-123-4567',
            'class': 'form-control font-monospace fs-5',
        }),
    )

    def clean_nsn(self):
        from products.nsn_utils import normalize_nsn

        raw = self.cleaned_data['nsn'].strip()
        if not re.match(r'^[A-Za-z0-9 -]+$', raw):
            raise ValidationError('Enter a 13-digit NSN, e.g. 5340-01-123-4567 or 5340011234567.')
        value = normalize_nsn(raw)
        if not re.match(r'^[A-Z0-9]{13}$', value):
            raise ValidationError('Enter a 13-digit NSN, e.g. 5340-01-123-4567 or 5340011234567.')
        return value


class LeadForm(forms.ModelForm):
    """The lead fields a rep may set. Everything else is written by services/leads.py."""

    class Meta:
        model = QuoteSupplierLead
        fields = [
            'company_name', 'phone', 'website', 'general_email', 'city', 'state', 'zip', 'country',
            'status', 'notes', 'next_follow_up',
        ]

    def clean_website(self):
        value = (self.cleaned_data.get('website') or '').strip()
        if value and '://' not in value:
            value = 'https://' + value  # a bare domain; the model validator still allows only http(s)
        return value

    def clean(self):
        cleaned = super().clean()
        for name in ('company_name', 'phone', 'website', 'general_email', 'city', 'state', 'zip', 'country'):
            if isinstance(cleaned.get(name), str):
                cleaned[name] = cleaned[name].strip()
        return cleaned


class LeadContactForm(forms.ModelForm):
    class Meta:
        model = QuoteLeadContact
        fields = ['name', 'title', 'phone', 'email', 'is_sales', 'notes']

    def clean(self):
        cleaned = super().clean()
        for name in ('name', 'title', 'phone', 'email', 'notes'):
            if isinstance(cleaned.get(name), str):
                cleaned[name] = cleaned[name].strip()
        if not cleaned.get('phone') and not cleaned.get('email') and not self.has_error('email'):
            raise ValidationError({'phone': 'Give a phone number or an email address.'})
        return cleaned


class LeadActivityForm(forms.Form):
    kind = forms.ChoiceField(choices=[
        ('CALL', 'Call'), ('EMAIL', 'Email'), ('WEB_FORM', 'Web form'), ('NOTE', 'Note'),
    ])
    summary = forms.CharField(max_length=2000, widget=forms.Textarea(attrs={'rows': 3}))
    contact_id = forms.IntegerField(required=False, min_value=1)
    nsn = forms.CharField(required=False, max_length=20)
    sol_number = forms.CharField(required=False, max_length=30)

    def clean_summary(self):
        value = self.cleaned_data['summary'].strip()
        if not value:
            raise ValidationError('Write what happened.')
        return value

    def clean_nsn(self):
        from products.nsn_utils import normalize_nsn

        raw = (self.cleaned_data.get('nsn') or '').strip()
        if not raw:
            return ''
        value = normalize_nsn(raw)
        if not re.match(r'^[A-Z0-9]{13}$', value):
            raise ValidationError('NSN must be 13 characters.')
        return value

    def clean_sol_number(self):
        return (self.cleaned_data.get('sol_number') or '').strip().upper()

