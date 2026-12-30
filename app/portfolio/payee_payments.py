"""Calendar-year screening of observed payee payments, with no filing inference.

An account holder and a BBRE payee ID define a group. Never infer a payee,
tax identity, or filing entity from a statement label, contact or fund.
"""

from collections import Counter, defaultdict
from datetime import date
from functools import cache
import re

from sqlalchemy import and_, func, select
from sqlalchemy.orm import aliased

from app.models.accounts import Account, AccountType
from app.models.transactions import TransactionLine
from app.portfolio import models as m
from app.portfolio.observation_state import event_observation_array
from app.portfolio.payees import _observation_query, _stamp, _statement_label
from app.portfolio.review_workspace import current_records
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import cents, fail, get

DIRECT_RAILS = {"Cash", "Check", "ACH", "Wire", "Zelle", "FedNow", "RTP"}
BUCKETS = ("direct", "card", "transfer", "incoming", "review")


def _links(db):
    """Use explicit links only. A counterpart or return may be in another year."""
    card = m.CardActivity
    cards = {}
    for issuer, bank, kind in db.query(
        card.observation_id, card.bank_observation_id, card.kind
    ):
        cards[issuer] = "card_" + kind
        if bank:
            cards[bank] = "card_" + kind

    transfers = set()
    pairs = db.query(m.Event.source["observation_ids"]).filter(
        m.Event.kind.in_(["posted_internal_transfer", "posted_intercompany"])
    )
    if db.get_bind().dialect.name == "sqlite":
        # Match the existing JSON expression index. Transfer links require an
        # actual array and can legitimately point outside the statement year.
        array, is_array = event_observation_array()
        pairs = pairs.with_entities(array).filter(is_array)
    for (ids,) in pairs:
        if isinstance(ids, list):
            transfers.update(i for i in ids if type(i) is int)
    receipt = m.RequestRecord
    for pair in db.query(
        receipt.result["withdrawal_id"].as_integer(),
        receipt.result["deposit_id"].as_integer(),
    ).filter(receipt.operation == "link_classified_transfer"):
        transfers.update(pair)

    t = m.TransferAssociation
    components = Counter()
    for withdrawal, deposit, amount in db.query(
        t.withdrawal_id, t.deposit_id, t.amount_cents
    ).filter(
        t.amount_cents > 0,
        ~t.id.in_(select(t.supersedes_id).where(t.supersedes_id.is_not(None))),
    ):
        components[withdrawal] += amount
        components[deposit] += amount

    r = m.ResearchRecord
    applications = defaultdict(set)
    for source, settlement, kind in (
        current_records(db)
        .filter(r.kind == "application", r.payload["reverse"].as_boolean().is_(False))
        .with_entities(
            r.observation_id, r.related_observation_id, r.payload["kind"].as_string()
        )
    ):
        applications[source].add(kind)
        applications[settlement].add(kind)

    # A research record can dispute the recipient without retracting the
    # payee assignment. Superseding one conflict leaves any others in force.
    conflicts = {
        oid
        for (oid,) in current_records(db)
        .filter(
            r.kind == "research",
            r.payload["kind"].as_string() == "evidence_conflict",
        )
        .with_entities(r.observation_id)
    }
    return cards, transfers, components, applications, conflicts


def _expense_proofs(db, start, end):
    """Require an exact expense debit or a settlement of an expense payable.

    Use the bank-date management allocation to identify one candidate, then
    check its posting. A full suspense correction can be dated later. Neither
    the original payable nor a correction adds another observed payment.
    """
    a, e, j = m.ManagementAllocation, m.Event, m.JournalScope
    line, app, item = TransactionLine, m.ItemApplication, m.OpenItem
    returned_items = select(app.item_id).where(app.amount_cents < 0)
    # A direct expense must be the only effective posting for its observation.
    # Check the indexed correction edges of the candidate instead of loading
    # every revision in the company. Neither check has a date cutoff.
    revision = aliased(e)
    child = select(revision.id).where(revision.corrects_id == e.id).exists()
    sibling = (
        select(revision.id)
        .where(revision.corrects_id == e.corrects_id, revision.id != e.id)
        .exists()
    )
    proofs = defaultdict(list)
    q = (
        db.query(
            e.source["observation_id"].as_integer().label("observation_id"),
            e.id.label("event_id"),
            e.kind,
            e.corrects_id,
            a.entity_id,
            a.account_id,
            a.amount_cents,
            line.debit,
            app.item_id,
            app.amount_cents.label("settled"),
            item.kind.label("item_kind"),
            item.account_id.label("item_account_id"),
            app.item_id.in_(returned_items).label("has_return"),
            (child | sibling).label("revised"),
        )
        .select_from(a)
        .join(e, e.id == a.event_id)
        .join(j, and_(j.event_id == e.id, j.entity_id == a.entity_id))
        .join(Account, Account.id == a.account_id)
        .join(m.AccountScope, m.AccountScope.account_id == a.account_id)
        .outerjoin(
            line,
            and_(
                line.transaction_id == j.transaction_id,
                line.account_id == a.account_id,
            ),
        )
        .outerjoin(app, app.event_id == e.id)
        .outerjoin(item, item.id == app.item_id)
        .filter(
            a.date.between(start, end),
            a.amount_cents < 0,
            m.AccountScope.role.in_(["expense", "cogs"]),
            Account.account_type.in_([AccountType.EXPENSE, AccountType.COGS]),
            e.kind.in_(["bank", "correction", "settlement", "posted_pool_correction"]),
        )
    )
    for proof in q:
        if proof.kind in ("bank", "correction"):
            if cents(proof.debit) != -proof.amount_cents:
                continue
        elif (
            proof.item_kind != "expense"
            or proof.item_account_id != proof.account_id
            or proof.settled != -proof.amount_cents
        ):
            continue
        proofs[proof.observation_id].append(proof)
    return proofs


def _classify(row, links, proofs, open_reviews):
    """One reason per observation. Returns and mixed payments stay visible."""
    cards, transfers, components, applications, conflicts = links
    oid = row.observation_id
    if oid in cards:
        return "card", cards[oid]
    if row.role == "credit_card":
        return "card", "issuer_activity"
    if row.event_kind == "transfer" or oid in transfers:
        return "transfer", "linked_transfer"
    if oid in components:
        if components[oid] == abs(row.amount_cents):
            return "transfer", "transfer_components"
        return "review", "partial_transfer"
    if row.payment_rail == "Debit Card":
        return "card", "debit_card"
    if oid in applications:
        kinds = applications[oid]
        reason = "linked_" + next(iter(kinds)) if len(kinds) == 1 else "multiple_links"
        return ("incoming" if row.amount_cents > 0 else "review"), reason
    if row.event_kind == "settlement_return":
        return ("incoming" if row.amount_cents > 0 else "review"), "settlement_return"
    if row.amount_cents > 0:
        return "incoming", "receipt"
    if row.observation_status != "posted" or row.event_id is None:
        return "review", "unposted"
    if row.status != "confirmed" or row.payee_kind not in ("person", "entity"):
        return "review", "unresolved_payee"
    if row.holder_payee is not None:
        return "review", "portfolio_entity"
    if row.pooled:
        return "review", "pooled_bank"
    if row.payment_rail not in DIRECT_RAILS:
        return "review", "uncertain_rail"
    if oid in conflicts:
        return "review", "evidence_conflict"
    if oid in open_reviews:
        return "review", "open_classification_review"
    matches = proofs().get(oid, ())
    if len(matches) != 1:
        return "review", "expense_not_established"
    proof = matches[0]
    if (
        (proof.corrects_id or proof.event_id) != row.event_id
        or proof.entity_id != row.entity_id
        or proof.amount_cents != row.amount_cents
        or proof.revised
    ):
        return "review", "mixed_or_revised_posting"
    if proof.has_return:
        return "review", "item_has_return"
    return "direct", "expense_settlement" if proof.item_id else "expense_payment"


def _add(totals, bucket, amount):
    entry = totals.get(bucket)
    if entry is None:
        entry = totals[bucket] = dict(
            observations=0, outgoing_cents=0, incoming_cents=0
        )
    entry["observations"] += 1
    entry["outgoing_cents" if amount < 0 else "incoming_cents"] += abs(amount)


def _excerpt(text, limit):
    """Bound source clues and mask long account, tax and card number patterns."""
    if not text:
        return None
    text = " ".join(text.split())
    text = re.sub(
        r"[0-9](?:[ .()/-]*[0-9]){8,}",
        lambda m: "*****" + re.sub(r"[^0-9]", "", m[0])[-4:],
        text,
    )
    return text[:limit] or None


def _source_clues(db, page):
    """Load bank narratives only for review rows on the requested page."""
    requested = {r["observation_id"]: r for r in page if r["bucket"] == "review"}
    if not requested:
        return
    o = m.BankObservation
    for oid, description, reference in db.query(
        o.id, func.substr(o.description, 1, 512), o.reference
    ).filter(o.id.in_(requested)):
        row = requested[oid]
        row["source_clues"] = dict(
            description=_excerpt(description, 240),
            reference=_excerpt(reference, 80),
            statement_name=(
                _excerpt(
                    _statement_label(row["role"], row["amount_cents"], description), 160
                )
                if row["payee_status"] == "unresolved"
                else None
            ),
        )


def _screen(direct, review, unidentified):
    """Keep unresolved outflows visible even on a filtered direct-only page."""
    unknown = sum(t["outgoing_cents"] for t in unidentified.values())
    return dict(
        scope="All buckets for this year, holder, account, payee and status, before applying the bucket filter.",
        direct_outgoing_cents=direct,
        review_outgoing_cents=review,
        unidentified_review_outgoing_cents=unknown,
        unidentified_review_by_rail=unidentified,
        caution=(
            "No direct payments qualified. Other outflows still need review."
            if not direct and review
            else (
                "Review amounts may contain additional payments."
                if review
                else "This screen cannot establish completeness."
            )
        ),
    )


def review(
    db,
    year,
    entity_id=None,
    payee_id=None,
    account_id=None,
    threshold_cents=None,
    view="summary",
    bucket=None,
    offset=0,
    limit=50,
    expected_book_digest=None,
    status=None,
):
    """Page one observation population in two views, with identical totals."""
    if (
        type(year) is not int
        or not 1 <= year <= 9999
        or view not in ("summary", "transactions")
        or (bucket is not None and bucket not in BUCKETS)
        or status not in (None, "confirmed", "linked_transfer", "unresolved")
        or any(
            v is not None and (type(v) is not int or not 1 <= v <= MAX_ID)
            for v in (entity_id, payee_id, account_id, threshold_cents)
        )
        or type(offset) is not int
        or offset < 0
        or type(limit) is not int
        or not 1 <= limit <= 200
    ):
        fail(
            "payment_review_filter",
            "Check the year, scope, cents, view and page bounds",
        )
    digest = _stamp(db, offset, expected_book_digest)
    if entity_id is not None:
        get(db, m.Entity, entity_id)
    if payee_id is not None:
        get(db, m.Payee, payee_id)
    if account_id is not None:
        scope = get(db, m.AccountScope, account_id)
        if scope.role not in ("bank", "credit_card") or (
            entity_id is not None and scope.entity_id != entity_id
        ):
            fail(
                "payment_review_filter",
                "Choose a bank or card belonging to the selected account holder",
            )
    start, end = date(year, 1, 1), date(year, 12, 31)
    o, sc, p = m.BankObservation, m.AccountScope, m.Payee
    q, identity = _observation_query(db, match_status=status, match_payee_id=payee_id)
    q = (
        q.outerjoin(m.Event, m.Event.id == o.event_id)
        .with_entities(
            o.id.label("observation_id"),
            o.date,
            o.account_id,
            o.amount_cents,
            o.payment_rail,
            o.event_id,
            o.status.label("observation_status"),
            m.Event.kind.label("event_kind"),
            sc.entity_id,
            sc.role,
            sc.pooled,
            p.id.label("payee_id"),
            p.entity_id.label("holder_payee"),
            m.PayeeProfile.display_name,
            m.PayeeProfile.kind.label("payee_kind"),
            identity.label("status"),
        )
        .filter(o.date.between(start, end))
    )
    for column, value in (
        (sc.entity_id, entity_id),
        (o.account_id, account_id),
    ):
        if value is not None:
            q = q.filter(column == value)

    # Resolve proofs once in this read snapshot, only if a payment survives
    # the identity, transfer, rail and review checks. Never reuse across calls.
    @cache
    def proofs():
        return _expense_proofs(db, start, end)

    links = _links(db)
    r = m.ReviewItem
    open_reviews = {
        oid
        for (oid,) in db.query(r.observation_id).filter(
            r.observation_id.is_not(None),
            r.status == "open",
            r.code != "unallocated_property",
        )
    }
    totals, groups, reasons, rows = {}, {}, Counter(), []
    count = direct = pending = 0
    unidentified = {}
    for row in q.order_by(o.id).yield_per(500):
        selected, reason = _classify(row, links, proofs, open_reviews)
        if selected == "direct":
            direct -= row.amount_cents
        elif selected == "review" and row.amount_cents < 0:
            pending -= row.amount_cents
            if row.status == "unresolved":
                _add(
                    unidentified, row.payment_rail or "Other/Unknown", row.amount_cents
                )
        if bucket is not None and selected != bucket:
            continue
        _add(totals, selected, row.amount_cents)
        reasons[reason] += 1
        oid = row.observation_id
        if view == "summary":
            key = (row.entity_id, row.payee_id)
            if key not in groups:
                groups[key] = dict(
                    entity_id=row.entity_id,
                    payee_id=row.payee_id,
                    display_name=row.display_name,
                    observations=0,
                    sample_observation_id=oid,
                    totals={},
                    direct_cents=0,
                )
            group = groups[key]
            _add(group["totals"], selected, row.amount_cents)
            group["observations"] += 1
            if selected == "direct":
                group["direct_cents"] -= row.amount_cents
        elif offset <= count < offset + limit:
            entry = dict(
                observation_id=oid,
                date=row.date.isoformat(),
                entity_id=row.entity_id,
                account_id=row.account_id,
                role=row.role,
                amount_cents=row.amount_cents,
                payment_rail=row.payment_rail,
                observation_status=row.observation_status,
                event_id=row.event_id,
                payee_id=row.payee_id,
                display_name=row.display_name,
                payee_status=row.status,
                bucket=selected,
                reason=reason,
            )
            if selected == "direct":
                proof = proofs()[oid][0]
                entry.update(
                    expense_account_id=proof.account_id,
                    expense_event_id=proof.event_id,
                    item_id=proof.item_id,
                )
            rows.append(entry)
        count += 1
    size = count
    if view == "transactions":
        _source_clues(db, rows)
    if view == "summary":
        size = len(groups)
        rows = sorted(
            groups.values(),
            key=lambda g: (
                -g["direct_cents"],
                -g["observations"],
                g["sample_observation_id"],
            ),
        )[offset : offset + limit]
        for group in rows:
            group["meets_threshold"] = (
                group["direct_cents"] >= threshold_cents
                if threshold_cents is not None and group["direct_cents"]
                else None
            )

    return {
        "year": year,
        "view": view,
        "filters": dict(
            entity_id=entity_id,
            payee_id=payee_id,
            account_id=account_id,
            bucket=bucket,
            status=status,
        ),
        "threshold_cents": threshold_cents,
        "payment_screen": _screen(direct, pending, unidentified),
        "book_digest": digest,
        "observations": count,
        "totals": totals,
        "reason_counts": dict(reasons),
        **(
            {"group_count": size, "groups": rows}
            if view == "summary"
            else {"transactions": rows}
        ),
        "next_offset": offset + limit if offset + limit < size else None,
        "scope": (
            "Observed bank/card legs by statement date and account holder. "
            "Duplicate, possible duplicate, pending, declined and zero rows are excluded. "
            "Null payee IDs collect unidentified legs. Source clues are unverified. "
            "Direct includes only posted noncard expenses with a confirmed payee and known rail. "
            "Current evidence conflicts keep otherwise direct payments in review. "
            "The optional threshold compares only those gross cents per holder and payee within the filters. "
            "Incoming amounts are separate, never netted. Review returns, reimbursements, pooled funds, "
            "third-party networks, coverage, purpose and payer identity before relying on any total. "
            "No tax or filing determination. Use view=transactions and transaction_family for evidence."
        ),
    }
