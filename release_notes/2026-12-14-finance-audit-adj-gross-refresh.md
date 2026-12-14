---
id: 2026-12-14-finance-audit-adj-gross-refresh
title: Finance Audit Adj Gross stays correct after editing finance lines
published: false
publish_date: 2026-12-14
tags: [fixed, finance]
critical: false
---

On the Finance Audit page, adding, paying, or deleting a CLIN finance line
used to replace the CLIN's **Adj Gross** with a wrong number until you
reloaded the page. That number ignored Customer Pay, supplier Paid, and
finance lines on partial shipments.

The cell now keeps the same value the page shows on load.

The **Gross** figure under a CLIN's finance lines also changed. It used to
show the Item Value. It now shows income minus cost before finance lines:
Customer Pay (or Item Value if not paid yet) minus supplier Paid (or Quote
Value if not paid yet).
