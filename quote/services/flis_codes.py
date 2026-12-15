"""DLA FLIS code tables (CAGE status, RNCC, RNVC): the one place their labels and filter sets live."""

CAGE_STATUS_LABELS = {
    'A': 'Active',
    'C': 'Restraint',
    'E': 'Debarred',
    'F': 'Obsolete',
    'H': 'Obsolete',
    'N': 'Cancelled',
    'P': 'Cancelled',
    'R': 'Cancelled, replaced',
    'T': 'Joint venture',
    'U': "Mfr's rep (restraint)",
    'W': 'Individual (restraint)',
    'Y': 'Sells only through distributors',
}

RNCC_LABELS = {
    '1': 'Source control',
    '2': 'Definitive gov spec',
    '3': 'Design control ref',
    '4': 'Non-definitive gov spec',
    '5': 'Secondary ref',
    '6': 'Informative',
    '7': 'Vendor item drawing',
    '8': 'Reproduced',
    'A': 'Packaging',
    'C': 'Advisory',
    'D': 'Drawing number',
    'E': 'Replaced',
}

RNVC_LABELS = {
    '1': 'Not item-identifying alone',
    '2': 'Item-identifying',
    '3': 'Vendor ref',
    '8': 'Original item',
    '9': 'Superseded design control ref',
}

ACTIVE_STATUS = 'A'
# A catalog-only CAGE with one of these statuses is hidden by default.
INACTIVE_STATUSES = frozenset('EFHNPR')
# A catalog-only part identifies the item when RNVC is 2 and RNCC is one of these.
QUALIFYING_RNVC = '2'
QUALIFYING_RNCC = frozenset({'1', '3', '5'})

US_COUNTRY = 'UNITED STATES'


def _label(table: dict, code: str) -> str:
    code = (code or '').strip().upper()
    if not code:
        return 'Not given'
    label = table.get(code)
    return f'{code} {label}' if label else f'Code {code}'


def cage_status_label(code: str) -> str:
    return _label(CAGE_STATUS_LABELS, code)


def rncc_label(code: str) -> str:
    return _label(RNCC_LABELS, code)


def rnvc_label(code: str) -> str:
    return _label(RNVC_LABELS, code)


def rncc_name(code: str) -> str:
    """Label without the code, for chips ("DLA catalog · Source control")."""
    code = (code or '').strip().upper()
    return RNCC_LABELS.get(code) or (f'RNCC {code}' if code else 'reference')


def part_qualifies(rncc: str, rnvc: str) -> bool:
    return (rnvc or '').strip() == QUALIFYING_RNVC and (rncc or '').strip().upper() in QUALIFYING_RNCC


def is_inactive_status(code: str) -> bool:
    return (code or '').strip().upper() in INACTIVE_STATUSES


def is_us_or_blank(country: str) -> bool:
    value = (country or '').strip().upper()
    return value in ('', US_COUNTRY)
