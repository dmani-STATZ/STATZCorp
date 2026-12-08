"""
Quote app models.

Every model here is quote-owned: all quoting workflow state lives in quote_*
tables. References into `dibbs` (Solicitation, SolicitationLine, DibbsAward) and
`suppliers` (Supplier) are read-only -- the quote app never writes those rows.
See AGENTS_quote.md.
"""
from .agent import QuoteAgentBaseline, QuoteAgentProposal, QuoteAgentRfqPlan, QuoteAgentRun
from .base import AuditModel
from .bids import QuoteBid
from .flis import QuoteFlisCage, QuoteFlisLoad, QuoteFlisPart
from .leads import (
    QuoteCageExclusion,
    QuoteLeadActivity,
    QuoteLeadContact,
    QuoteSupplierLead,
)
from .matching import (
    QuoteCapabilityImport,
    QuoteSolicitationMatch,
    QuoteSupplierFSC,
    QuoteSupplierNSN,
)
from .email import (
    CLAIM_DURATION,
    QuoteEmail,
    QuoteEmailAttachment,
    QuoteEmailScan,
    QuoteEmailSolLink,
)
from .outcomes import BidOutcome
from .packhouse import QuotePackhouseRFQ
from .pipeline import QuoteEmailTriage, QuoteSenderBlock
from .quotes import QuoteSupplierQuote
from .rfq import QuoteRFQ
from .settings import QuoteSetting, QuoteSettingChange, QuoteTestSend
from .solicitation import QuoteSolicitation

__all__ = [
    'AuditModel',
    'CLAIM_DURATION',
    'BidOutcome',
    'QuoteAgentBaseline',
    'QuoteAgentProposal',
    'QuoteAgentRfqPlan',
    'QuoteAgentRun',
    'QuoteBid',
    'QuoteCageExclusion',
    'QuoteCapabilityImport',
    'QuoteEmail',
    'QuoteEmailAttachment',
    'QuoteEmailScan',
    'QuoteEmailSolLink',
    'QuoteEmailTriage',
    'QuoteFlisCage',
    'QuoteFlisLoad',
    'QuoteFlisPart',
    'QuoteLeadActivity',
    'QuoteLeadContact',
    'QuotePackhouseRFQ',
    'QuoteRFQ',
    'QuoteSenderBlock',
    'QuoteSetting',
    'QuoteSettingChange',
    'QuoteSolicitation',
    'QuoteSolicitationMatch',
    'QuoteSupplierFSC',
    'QuoteSupplierLead',
    'QuoteSupplierNSN',
    'QuoteSupplierQuote',
    'QuoteTestSend',
]
