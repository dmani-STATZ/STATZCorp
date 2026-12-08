---
id: 2026-12-08-quote-agent-shadow-mode
title: Quote Agent (Shadow mode) and a daily AI spend cap
published: false
publish_date: 2026-12-08
tags: [new, sales]
critical: false
---

Superusers have a new **Agent** page in Quotes.

The **Quote Agent** reads the supplier replies that come into quotes@ and shows the quote it would have logged for each one: which solicitation and line it answers, the unit cost, days ARO, MOQ and part offered, plus checks such as a lead time longer than the solicitation allows or a part that isn't on the approved source list. It can match replies that don't mention a solicitation number by their NSN or part number.

It runs in **Shadow mode**. It saves nothing in the quoting workflow and never contacts a supplier. Turn it on or off with one button on the Agent page. The page shows how many quote replies came in, how many it could have logged, how many it matched without a SOL number, and how many need a person. Review any one against the original email and mark it Correct, Partly right or Wrong to build an accuracy number. **Export CSV** downloads the list.

A second tab, **RFQs it would send**, has its own on/off button. For each new solicitation the agent picks up to five suppliers it would send an RFQ to (from capability lists, approved sources and past DLA winners in the supplier directory), explains why, and shows the exact email it would send. **Nothing is sent and nothing goes into the RFQ Queue.** The page counts how many RFQ emails that would be per day, and you can type in the team's own daily count to compare.

The quote-replies agent works from the email scan, so **Email scanning** must be on. Settings has a new **Automatic scan spend per day** limit (default $2.00): automatic scans pause for the rest of the day once it's reached. Manual scans are not affected.
