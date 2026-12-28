"""Read-only recognition of two offsetting, pre-workflow card entries.

An older bank payment was first corrected from suspense to the card, then
reclassified from the card to clearing. The issuer's own posted observation
is the actual card movement. Never match by narrative, amount or date alone.
"""

from collections import Counter, defaultdict
import json

from sqlalchemy import func, or_, select

from app.models.transactions import Transaction, TransactionLine
from app.portfolio import models as m
from app.portfolio.check_register import _family
from app.portfolio.schemas import MAX_ID
from app.portfolio.service import cents

_LINK = "card_legacy_bank_link"
_FLOW = "card_payment_cashflow_scope_preservation"


def _identifier(value):
    return type(value) is int and 1 <= value <= MAX_ID


def _ids(db, values):
    # A long historical interval can contain hundreds of settlement pairs.
    if len(values) > 200 and db.get_bind().dialect.name == "sqlite":
        items = func.json_each(json.dumps(list(values))).table_valued("value")
        return select(items.c.value)
    return list(values)


def _journals(db, events):
    """Include every physical line, even if its scope or account is missing."""
    j, line, scope, dim = m.JournalScope, TransactionLine, m.AccountScope, m.LineScope
    allocated = select(m.LineAllocation.id).where(m.LineAllocation.line_id == line.id)
    adjusted = select(m.BasisAdjustment.id).where(
        m.BasisAdjustment.event_id == j.event_id
    )
    rows = defaultdict(list)
    for row in (
        db.query(
            j.event_id,
            j.transaction_id,
            j.entity_id,
            Transaction.date,
            Transaction.source_id,
            Transaction.source_type,
            line.account_id,
            line.debit,
            line.credit,
            scope.role,
            scope.entity_id.label("holder"),
            dim.line_id,
            dim.property_id,
            dim.unit_id,
            dim.fund_id,
            dim.counterparty_id,
            dim.item,
            (allocated.exists() | adjusted.exists()).label("revised"),
        )
        .select_from(j)
        .outerjoin(Transaction, Transaction.id == j.transaction_id)
        .outerjoin(line, line.transaction_id == j.transaction_id)
        .outerjoin(scope, scope.account_id == line.account_id)
        .outerjoin(dim, dim.line_id == line.id)
        .filter(j.event_id.in_(_ids(db, events)))
    ):
        rows[row.event_id].append(row)
    return rows


def _sides(rows, event, holder, amount, debit_role, credit_role):
    """Require one exact two-line journal. Retain dimensions for offset checks."""
    if len(rows) != 2 or rows[0].transaction_id != rows[1].transaction_id:
        return None
    if any(
        r.line_id is None
        or r.revised
        or r.entity_id != holder
        or r.holder != holder
        or r.date != event.date
        or r.source_id != event.id
        or r.source_type != "re_" + event.kind
        for r in rows
    ):
        return None
    debit, credit = rows if rows[0].debit else reversed(rows)
    if (debit.role, credit.role) != (debit_role, credit_role) or (
        cents(debit.debit),
        cents(debit.credit),
        cents(credit.debit),
        cents(credit.credit),
    ) != (amount, 0, 0, amount):
        return None
    return tuple(
        (r.account_id, r.property_id, r.unit_id, r.fund_id, r.counterparty_id, r.item)
        for r in (debit, credit)
    )


def _posted(row):
    return (
        row.status == "posted"
        and row.event_id is not None
        and isinstance(row.source, dict)
        and all(
            str(row.source.get(key, "")).strip().casefold()
            not in {"pending", "declined"}
            for key in ("activity_status", "status", "transaction_status")
        )
    )


def _issuer_identity(issuer, card_id, aliases):
    ref = issuer.source
    if (
        not _identifier(ref.get("card_id"))
        or ref["card_id"] != card_id
        or ref.get("activity_status") != "posted"
    ):
        return False
    if "card_alias_id" not in ref:
        return True
    alias_id = ref["card_alias_id"]
    if not _identifier(alias_id) or alias_id not in aliases:
        return False
    start, end = aliases[alias_id]
    return start <= issuer.date and (end is None or issuer.date <= end)


def _points_to(event, observation, other):
    source = event.source
    if not isinstance(source, dict):
        return False
    peer = source.get("paired_observation_id", other.id)
    return (
        _identifier(source.get("observation_id"))
        and source["observation_id"] == observation.id
        and _identifier(peer)
        and peer == other.id
        and "observation_ids" not in source
        and event.date == observation.date
    )


def _event_graph(db, selected, observed):
    """Find every competing reference, including ones outside the interval."""
    event = m.Event
    query = db.query(event.id, event.kind, event.date, event.corrects_id, event.source)
    events, children = {}, defaultdict(set)
    references, peers, items = defaultdict(set), defaultdict(set), Counter()
    sqlite = db.get_bind().dialect.name == "sqlite"
    if sqlite:
        # Use the same indexed original, scalar and batch roots as the check
        # register. Its recursive walk includes all correction descendants.
        targets = _ids(db, observed)
        family = _family(targets)
        for oid, eid in db.execute(select(family.c.oid, family.c.eid)):
            references[oid].add(eid)
        selected_ids = _ids(db, selected)
        query = query.filter(
            or_(
                event.id.in_(selected_ids),
                event.corrects_id.in_(selected_ids),
                event.kind == _LINK,
                (event.kind == "correction")
                & event.source["paired_observation_id"].as_integer().in_(targets),
            )
        )
    for row in query.yield_per(128):
        if row.id in selected or row.corrects_id in selected:
            events[row.id] = row
        if row.corrects_id is not None:
            children[row.corrects_id].add(row.id)
        ref = row.source
        if not isinstance(ref, dict):
            continue
        if not sqlite:
            # Other engines lack SQLite's JSON table functions. Stream once
            # and type-check optional IDs before use. Casting arbitrary source
            # strings or objects to an integer would abort PostgreSQL reads.
            batch = ref.get("observation_ids")
            ids = batch if isinstance(batch, list) else ()
            for oid in (ref.get("observation_id"), *ids):
                if _identifier(oid) and oid in observed:
                    references[oid].add(row.id)
        peer = ref.get("paired_observation_id")
        if (
            (row.id in events or row.kind in (_LINK, "correction"))
            and _identifier(peer)
            and peer in observed
        ):
            peers[peer].add(row.id)
        if (
            row.kind == _LINK
            and _identifier(ref.get("card_id"))
            and isinstance(ref.get("item"), str)
        ):
            items[ref["card_id"], ref["item"]] += 1
    return events, children, references, peers, items


def _candidate_pairs(candidates):
    groups = defaultdict(list)
    for candidate in candidates:
        eid, day, amount, kind, src, parent = candidate
        if kind in ("correction", _LINK) and _identifier(parent):
            groups[parent].append(candidate)
    pairs = []
    for parent, candidates_for_parent in groups.items():
        if len(candidates_for_parent) != 2:
            continue
        correction, link = sorted(
            candidates_for_parent, key=lambda row: row[3] == _LINK
        )
        eid, day, amount, kind, _, _ = correction
        lid, when, delta, label, src, _ = link
        if (
            kind != "correction"
            or label != _LINK
            or not _identifier(eid)
            or not _identifier(lid)
            or day != when
            or type(amount) is not int
            or type(delta) is not int
            or amount <= 0
            or delta != -amount
            or not isinstance(src, dict)
            or src.get("legacy_liability_reclassification") is not True
            or not isinstance(src.get("item"), str)
            or not src["item"].strip()
            or not all(
                _identifier(src.get(k))
                for k in ("observation_id", "paired_observation_id", "card_id")
            )
        ):
            continue
        pairs.append((parent, correction, link))
    return pairs


def verified_card_pairs(db, account_id, candidates):
    """Return evidence for both correction IDs or neither, within the caller's snapshot."""
    pairs = _candidate_pairs(candidates)
    if not pairs:
        return {}

    card = (
        db.query(m.CardIdentity.id, m.CardIdentity.entity_id)
        .filter_by(account_id=account_id)
        .one_or_none()
    )
    if not card:
        return {}
    aliases = {
        ident: (start, end)
        for ident, start, end in db.query(
            m.CardAlias.id, m.CardAlias.start, m.CardAlias.end
        ).filter(m.CardAlias.card_id == card.id)
    }
    o, activity = m.BankObservation, m.CardActivity
    observed = {
        link[4][key]
        for _, _, link in pairs
        for key in ("observation_id", "paired_observation_id")
    }
    targets = _ids(db, observed)
    observations = {
        r.id: r
        for r in db.query(
            o.id,
            o.account_id,
            o.event_id,
            o.date,
            o.status,
            o.amount_cents,
            o.source,
            m.AccountScope.role,
            m.AccountScope.entity_id,
        )
        .join(m.AccountScope, m.AccountScope.account_id == o.account_id)
        .filter(o.id.in_(targets))
    }
    used = set()
    for issuer_id, bank_id in db.query(
        activity.observation_id, activity.bank_observation_id
    ).filter(
        or_(
            activity.observation_id.in_(targets),
            activity.bank_observation_id.in_(targets),
        )
    ):
        used.update((issuer_id, bank_id))

    selected = {i for parent, a, b in pairs for i in (parent, a[0], b[0])}
    selected.update(r.event_id for r in observations.values() if r.event_id)
    events, children, references, peers, items = _event_graph(db, selected, observed)
    postings = _journals(db, events)
    mapped = Counter(
        i for i, in db.query(o.event_id).filter(o.event_id.in_(_ids(db, events)))
    )
    verified = {}
    for parent, correction, link in pairs:
        eid, day, amount, _, _, _ = correction
        lid, _, _, _, source, _ = link
        bank = observations.get(source["observation_id"])
        issuer = observations.get(source["paired_observation_id"])
        if (
            not bank
            or not issuer
            or not _posted(bank)
            or not _posted(issuer)
            or bank.id in used
            or issuer.id in used
            or items[card.id, source["item"]] != 1
            or source["card_id"] != card.id
            or bank.role != "bank"
            or issuer.role != "credit_card"
            or issuer.account_id != account_id
            or not _issuer_identity(issuer, card.id, aliases)
            or bank.entity_id != card.entity_id
            or issuer.entity_id != card.entity_id
            or bank.event_id != parent
            or bank.date != day
            or bank.amount_cents != -amount
            or issuer.amount_cents != amount
        ):
            continue
        original, payment = events.get(parent), events.get(issuer.event_id)
        fix, offset = events.get(eid), events.get(lid)
        if (
            not original
            or not payment
            or not fix
            or not offset
            or any(
                r.kind != "bank" or r.corrects_id is not None or mapped[r.id] != 1
                for r in (original, payment)
            )
            or not _points_to(original, bank, issuer)
            or not _points_to(payment, issuer, bank)
            or not _points_to(fix, bank, issuer)
            or not _points_to(offset, bank, issuer)
            or fix.kind != "correction"
            or offset.kind != _LINK
            or fix.corrects_id != parent
            or offset.corrects_id != parent
            or fix.source != correction[4]
            or offset.source != source
            or offset.source.get("legacy_liability_reclassification") is not True
            or not _identifier(offset.source.get("card_id"))
            or any(mapped[r.id] for r in (fix, offset))
            or any(children[r.id] for r in (payment, fix, offset))
        ):
            continue

        def sides(row, debit, credit):
            return _sides(postings[row.id], row, card.entity_id, amount, debit, credit)

        paid = sides(original, "suspense_debit", "bank")
        applied = sides(fix, "credit_card", "suspense_debit")
        cleared = sides(offset, "asset", "credit_card")
        received = sides(payment, "credit_card", "asset")
        if (
            not all((paid, applied, cleared, received))
            or paid[1][0] != bank.account_id
            or applied[0][0] != account_id
            or paid[0] != applied[1]
            or applied[0] != cleared[1]
            or cleared != received[::-1]
        ):
            continue
        # The old cash-flow-only reclassification may be present. Its two
        # bank entries must cancel within the very same account and scope.
        extra = [events[i] for i in children[parent] - {eid, lid}]
        bank_events = {parent, eid, lid, *(r.id for r in extra)}
        if (
            references[bank.id] != bank_events
            or references[issuer.id] != {payment.id}
            or peers[bank.id] - {payment.id}
            or peers[issuer.id] - bank_events
        ):
            continue
        if len(extra) > 1 or any(
            r.kind != _FLOW
            or not _points_to(r, bank, issuer)
            or mapped[r.id]
            or children[r.id]
            or r.source.get("real_credit_card_account") != account_id
            or sides(r, "bank", "bank") != (paid[1], paid[1])
            for r in extra
        ):
            continue
        for current, counterpart in ((eid, lid), (lid, eid)):
            verified[current] = {
                "counterpart_event_id": counterpart,
                "original_bank_event_id": parent,
                "issuer_event_id": payment.id,
                "bank_observation_id": bank.id,
                "issuer_observation_id": issuer.id,
                "bank_date": bank.date.isoformat(),
                "issuer_date": issuer.date.isoformat(),
            }
    return verified
