"""
SAM.gov entity lookup view — uses SAMEntityCache (30-day TTL) with optional force refresh.
"""
import json
import logging
import re
from urllib.parse import urlsplit

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.http import JsonResponse
from django.shortcuts import render

from dibbs.services.sam_entity import get_or_fetch_cage

logger = logging.getLogger(__name__)

_website_validator = URLValidator(schemes=["http", "https"])
# "javascript:", "mailto:", "ftp:" ... — any explicit scheme that isn't http(s).
# A digit after the colon is a port on a bare host ("supplier.example:8080").
_OTHER_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.\-]*:(?!\d)")
# Malformed http(s) prefixes such as "https//host", "https:/host", "http:host".
_MALFORMED_HTTP_RE = re.compile(r"^https?(?://|:/?[^/])")


def _website_text(value):
    """SAM website as display text: trimmed string, or '' for blank / non-string."""
    if not isinstance(value, str):
        return ""
    return value.strip()


def _website_href(value):
    """
    Safe absolute href for the SAM entityURL, or '' when it can't be linked.

    SAM returns this field both with and without a scheme ("https://x.com",
    "www.x.com"), so blindly prefixing "http://" produced "http://https://x.com".
    """
    url = _website_text(value)
    if not url:
        return ""
    if "\\" in url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        return ""

    lower = url.lower()
    if lower.startswith("https://"):
        candidate = "https://" + url[len("https://"):]
    elif lower.startswith("http://"):
        candidate = "http://" + url[len("http://"):]
    elif url.startswith("//"):
        candidate = "https:" + url
    elif _MALFORMED_HTTP_RE.match(lower) or _OTHER_SCHEME_RE.match(lower):
        return ""
    else:
        candidate = "https://" + url

    try:
        _website_validator(candidate)
    except ValidationError:
        return ""
    parts = urlsplit(candidate)
    if not parts.hostname or "@" in parts.netloc:
        return ""
    return candidate


def _address_to_modal_shape(addr):
    """Map lookup_cage 'address' / 'mailing_address' dict to modal JSON keys."""
    if not addr:
        return None
    return {
        "line1": addr.get("street") or "",
        "line2": addr.get("street2") or "",
        "city": addr.get("city") or "",
        "state": addr.get("state") or "",
        "zip": addr.get("zip") or "",
    }


def _entity_lookup_json_payload(record, cage_code):
    """
    Flat JSON for ?fmt=json (workbench SAM modal). HTTP 200 always.
    """
    cage_code = record.cage_code or cage_code
    days = record.days_since_fetch
    fetch_error = record.fetch_error
    base_meta = {
        "days_since_fetch": days,
        "fetch_error": fetch_error,
    }
    if fetch_error:
        err = (record.raw_json or {}).get("error") or "Lookup failed."
        return {
            **base_meta,
            "error": err,
            "name": None,
            "cage_code": cage_code,
            "website": None,
            "physical_address": None,
            "mailing_address": None,
        }

    data = record.raw_json or {}
    if not data.get("found"):
        return {
            **base_meta,
            "error": f"No entity found for CAGE {cage_code}.",
            "name": None,
            "cage_code": cage_code,
            "website": None,
            "physical_address": None,
            "mailing_address": None,
        }

    entity_url = (data.get("entity_url") or "").strip() or None
    return {
        **base_meta,
        "error": None,
        "name": data.get("legal_name") or "",
        "cage_code": data.get("cage_code") or cage_code,
        "website": entity_url,
        "physical_address": _address_to_modal_shape(data.get("address")),
        "mailing_address": _address_to_modal_shape(data.get("mailing_address")),
    }


@login_required
def entity_lookup(request, cage_code):
    """
    GET /dibbs/entity/cage/<cage_code>/

    Cache-first SAM lookup via get_or_fetch_cage(). Renders read-only info card.
    GET ?fmt=json returns structured JSON for the workbench SAM modal (HTTP 200 always).
    GET ?refresh=1 forces a new SAM API fetch (HTML or JSON).
    """
    cage_code = (cage_code or "").strip().upper()
    force = request.GET.get("refresh") == "1"
    cache_record = get_or_fetch_cage(cage_code, force_refresh=force)

    if request.GET.get("fmt") == "json":
        return JsonResponse(_entity_lookup_json_payload(cache_record, cage_code))

    context = {
        "cage_code": cage_code,
        "cache_record": cache_record,
        "days_since_fetch": cache_record.days_since_fetch,
        "fetch_error": cache_record.fetch_error,
    }

    if cache_record.fetch_error:
        context["error"] = (cache_record.raw_json or {}).get("error") or (
            "SAM.gov lookup failed. Please try again later."
        )
    else:
        context["entity"] = cache_record.raw_json or {}
        raw_website = context["entity"].get("entity_url")
        context["website_text"] = _website_text(raw_website)
        context["website_href"] = _website_href(raw_website)
        if request.user.is_staff and context["entity"].get("debug_raw_json") is not None:
            context["debug_raw"] = json.dumps(
                context["entity"].get("debug_raw_json", {}),
                indent=2,
                default=str,
            )

    return render(request, "dibbs/entity_lookup.html", context)
