"""Counterparties for actual observations. A missing assignment means unresolved.

A left join gives every existing and future observation a slot without creating
a placeholder person or copying the entire bank register on every upgrade.
"""

from functools import lru_cache
import re
from sqlalchemy import and_, bindparam, case, func, or_, select
from sqlalchemy.orm import Query, aliased
from app.portfolio import models as m

Payee = m.Payee
Profile = m.PayeeProfile
Assignment = m.PayeeAssignment
Tax = m.PayeeTax
Observation = m.BankObservation
Scope = m.AccountScope
_SPACE = " \t\n\r\v\f\u00a0"
_CARD = re.compile(
    r"^(?:Buildium card )?(?:Charge|Merchant refund|Credit|Refund)(?:\s*\||:)\s*([^|]+)",
    re.I,
)
_ZELLE = {
    direction: re.compile(rf"^Zelle payment {direction} (.+?)(?: for | Conf#|$)", re.I)
    for direction in ("to", "from")
}
_PURCHASE = re.compile(
    r"^(?:POS Withdrawal\s+\(FIS\)|DEBIT CARD PURCHASE MERCHANT PURCHASE TERMINAL [0-9]+)\s+(.+)$",
    re.I,
)
_TRANSFER = re.compile(r"^Zelle Transfer Conf# [\w-]+;\s*(.+)$", re.I)
_SUFFIX = re.compile(r"\s+(?:X{3,}.*|\([^)]{4}\))$")


def _latest(model, column, key):
    version = aliased(model)
    return (
        select(func.max(version.revision))
        .where(getattr(version, column) == key)
        .correlate_except(version)
        .scalar_subquery()
    )


def _profile(db, ident, expected):
    from app.portfolio.service import fail, get

    get(db, Payee, ident)
    profile = (
        db.query(Profile)
        .filter_by(payee_id=ident)
        .order_by(Profile.revision.desc())
        .first()
    )
    if not profile or profile.revision != expected:
        fail("stale_payee", "Read the current payee profile before changing it")
    return profile


def _save(db, payee, actor, revision, profile, evidence):
    from app.portfolio.service import fail

    if payee.entity_id and profile["kind"] != "entity":
        fail("payee_kind", "An account holder is an entity")
    row = Profile(
        payee_id=payee.id, revision=revision, actor=actor, evidence=evidence, **profile
    )
    db.add(row)
    db.flush()
    return dict(
        payee_id=payee.id,
        revision=revision,
        display_name=row.display_name,
        financial_entries_added=False,
    )


def holder(db, entity, party, actor):
    payee = Payee(code=f"entity:{entity.id}", party_id=party.id, entity_id=entity.id)
    db.add(payee)
    db.flush()
    _save(
        db,
        payee,
        actor,
        1,
        dict(display_name=entity.name, legal_name=None, kind="entity", contact={}),
        "Maintained account holder",
    )


def create_payee(db, data, actor):
    from app.portfolio.service import get, fail

    if data.party_id:
        party = get(db, m.Party, data.party_id)
        if party.entity_id or party.kind in {
            "unresolved",
            "allocation_pending",
            "client_custody_pending",
        }:
            fail(
                "payee_party",
                "Select an identified party or use its existing entity profile",
            )
    if db.query(Payee.id).filter_by(code=data.code).first() or (
        data.party_id and db.query(Payee.id).filter_by(party_id=data.party_id).first()
    ):
        fail("duplicate_payee", "The payee code or linked party already exists")
    payee = Payee(code=data.code, party_id=data.party_id)
    db.add(payee)
    db.flush()
    return _save(
        db,
        payee,
        actor,
        1,
        dict(
            display_name=data.display_name,
            kind=data.kind,
            legal_name=data.legal_name,
            contact=data.contact.model_dump(exclude_none=True),
        ),
        data.evidence,
    )


def update_payee(db, data, actor):
    from app.portfolio.service import fail

    old = _profile(db, data.payee_id, data.expected_revision)
    current = {
        k: getattr(old, k) for k in ("display_name", "legal_name", "kind", "contact")
    }
    patch = data.model_dump(
        exclude_unset=True, exclude={"payee_id", "expected_revision", "evidence"}
    )
    contact = {**old.contact, **patch.pop("contact", {})}
    updated = {
        **current,
        **patch,
        "contact": {k: v for k, v in contact.items() if v is not None},
    }
    if updated == current:
        fail("unchanged_payee", "Provide at least one change")
    return _save(
        db,
        db.get(Payee, data.payee_id),
        actor,
        old.revision + 1,
        updated,
        data.evidence,
    )


def eligible_source_statuses():
    # Most legacy rows omit at least one provider status. Keep absent and
    # JSON-null values eligible without normalizing an empty string per field.
    checks = []
    for key in ("activity_status", "status", "transaction_status"):
        value = Observation.source[key].as_string()
        checks.append(
            or_(
                value.is_(None),
                func.lower(func.trim(value, _SPACE)).notin_(["pending", "declined"]),
            )
        )
    return and_(*checks)


@lru_cache(maxsize=2)
def _observation_template(profiles):
    """Only the join structure is shared. No book, session, IDs or results."""
    # A paired transfer is evidence of the opposite account holder only when
    # both current events explicitly and reciprocally identify both bank legs.
    peer = aliased(Observation)
    bank = aliased(Scope)
    event = aliased(m.Event)
    other = aliased(m.Event)
    holder_payee = aliased(Payee)
    paired = event.source["paired_observation_id"].as_integer()
    reciprocal = and_(
        other.kind == "transfer",
        other.source["purpose"].as_string() == event.source["purpose"].as_string(),
        or_(
            and_(
                event.source["purpose"].as_string() == "internal",
                Scope.entity_id == bank.entity_id,
            ),
            and_(
                event.source["purpose"].as_string().in_(["repayment", "advance"]),
                Scope.entity_id != bank.entity_id,
            ),
        ),
        other.source["paired_observation_id"].as_integer() == Observation.id,
        other.source["observation_id"].as_integer() == peer.id,
        other.source["counterparty_entity_id"].as_integer() == Scope.entity_id,
        event.source["counterparty_entity_id"].as_integer() == bank.entity_id,
        event.source["observation_id"].as_integer() == Observation.id,
    )
    effective = case(
        (Assignment.id.is_not(None), Assignment.payee_id), else_=holder_payee.id
    )
    status = case(
        (Payee.id.is_(None), "unresolved"),
        (Assignment.id.is_not(None), "confirmed"),
        else_="linked_transfer",
    )
    columns = (
        Observation.id.label("observation_id"),
        Observation.account_id,
        Observation.date,
        Observation.amount_cents,
        Observation.description,
        Observation.reference,
        Observation.payment_rail,
        Observation.status.label("observation_status"),
        Observation.fingerprint,
        Observation.event_id,
        Scope.entity_id,
        Scope.role,
        Assignment.revision.label("assignment_revision"),
        Payee.id.label("payee_id"),
        status.label("status"),
        peer.id.label("paired_id"),
    )
    q = (
        Query(columns)
        .select_from(Observation)
        .join(Scope, Scope.account_id == Observation.account_id)
        .outerjoin(
            Assignment,
            and_(
                Assignment.observation_id == Observation.id,
                Assignment.revision
                == _latest(Assignment, "observation_id", Observation.id),
            ),
        )
        .outerjoin(
            event,
            and_(
                event.id == Observation.event_id,
                event.kind == "transfer",
                Observation.status == "posted",
                Scope.role == "bank",
                Assignment.id.is_(None),
            ),
        )
        .outerjoin(
            peer,
            and_(
                peer.id == paired,
                peer.status == "posted",
                peer.account_id != Observation.account_id,
                peer.amount_cents == -Observation.amount_cents,
            ),
        )
        .outerjoin(bank, and_(bank.account_id == peer.account_id, bank.role == "bank"))
        .outerjoin(other, and_(other.id == peer.event_id, reciprocal))
        .outerjoin(
            holder_payee,
            and_(holder_payee.entity_id == bank.entity_id, other.id.is_not(None)),
        )
        .outerjoin(Payee, Payee.id == effective)
        .filter(
            Scope.role.in_(["bank", "credit_card"]),
            Observation.status.in_(["imported", "posted"]),
            Observation.amount_cents != 0,
            eligible_source_statuses(),
        )
    )
    if profiles:
        q = q.outerjoin(
            Profile,
            and_(
                Profile.payee_id == Payee.id,
                Profile.revision == _latest(Profile, "payee_id", Payee.id),
            ),
        ).add_columns(
            Profile.display_name,
            Profile.legal_name,
            Profile.revision.label("profile_revision"),
        )
    return q, status


def _observation_query(db, *, match_status=None, match_payee_id=None, profiles=True):
    template, status = _observation_template(profiles)
    q = template.with_session(db)
    # Only a maintained account holder can be inferred from reciprocal bank
    # legs. For external payees and confirmed-only queries, use the assignment
    # indexes to narrow the observation set before inspecting source JSON.
    # Old and retracted assignments are candidates only. The latest revision
    # and the effective ID/status predicates below still decide membership.
    if match_status == "confirmed" or (
        match_payee_id is not None
        and db.query(Payee.entity_id).filter_by(id=match_payee_id).scalar() is None
    ):
        candidates = select(Assignment.observation_id)
        if match_payee_id is not None:
            candidates = candidates.where(Assignment.payee_id == match_payee_id)
        q = q.filter(Observation.id.in_(candidates))
    if match_payee_id is not None:
        q = q.filter(Payee.id == match_payee_id)
    if match_status is not None:
        q = q.filter(status == match_status)
    return q, status


def _statement_label(role, amount_cents, description):
    """Literal source labels are clues. They never assign a legal identity."""
    text = description.strip()
    if role == "credit_card":
        match = _CARD.match(text)
    else:
        direction = "to" if amount_cents < 0 else "from"
        match = _ZELLE[direction].match(text)
        if not match and amount_cents < 0:
            match = _PURCHASE.match(text)
        if not match:
            match = _TRANSFER.match(text)
    if match:
        return _SUFFIX.sub("", match[1].strip())[:250] or None


def _slot(row):
    from app.portfolio.service import digest

    result = dict(
        payee_id=row["payee_id"],
        display_name=row["display_name"],
        legal_name=row["legal_name"],
        status=row["status"],
        direction="to" if row["amount_cents"] < 0 else "from",
        assignment_revision=row["assignment_revision"] or 0,
        profile_revision=row["profile_revision"],
    )
    if row["status"] == "unresolved":
        result["statement_name"] = _statement_label(
            row["role"], row["amount_cents"], row["description"]
        )
    if row["status"] == "linked_transfer":
        result["paired_observation_id"] = row["paired_id"]
    result["payee_digest"] = digest(
        [
            row["observation_id"],
            row["fingerprint"],
            row["event_id"],
            row["observation_status"],
            row["account_id"],
            row["amount_cents"],
            row["date"],
            row["description"],
            row["reference"],
            result,
        ]
    )
    return result


@lru_cache(maxsize=1)
def _slot_statement():
    # Bound ID lists expand independently on every execution, including the
    # verification read after a payee assignment in the same transaction.
    template, _ = _observation_template(True)
    return template.filter(
        Observation.id.in_(bindparam("observation_ids", expanding=True))
    ).statement


def slots(db, ids):
    if not ids:
        return {}
    rows = db.execute(_slot_statement(), {"observation_ids": ids})
    return {r.observation_id: _slot(r._mapping) for r in rows}


def assign_payee(db, data, actor):
    return _assign(db, [data], actor)[0]


def assign_payees(db, data, actor):
    return dict(
        assignments=_assign(db, data.assignments, actor),
        atomic=True,
        financial_entries_added=False,
    )


def _assign(db, assignments, actor):
    """One snapshot, two bounded lookups and one flush for up to 200 legs."""
    from app.portfolio.service import fail

    ids = [item.observation_id for item in assignments]
    before = slots(db, ids)
    targets = {item.payee_id for item in assignments if item.payee_id}
    revisions = (
        dict(
            db.query(Profile.payee_id, func.max(Profile.revision))
            .filter(Profile.payee_id.in_(targets))
            .group_by(Profile.payee_id)
            .all()
        )
        if targets
        else {}
    )
    rows = []
    for data in assignments:
        old = before.get(data.observation_id)
        details = {"observation_id": data.observation_id}
        if not old:
            fail(
                "payee_scope",
                "Select a nonduplicate, nonzero bank or card observation",
                details,
            )
        if old["payee_digest"] != data.expected_payee_digest:
            fail("stale_payee", "Refresh the observation and its counterparty", details)
        if (
            data.payee_id
            and revisions.get(data.payee_id) != data.expected_profile_revision
        ):
            fail(
                "stale_payee",
                "Read the current payee profile before changing it",
                details,
            )
        if data.payee_id == old["payee_id"] and old["status"] != "linked_transfer":
            fail(
                "unchanged_payee",
                "The observation already has this assignment",
                details,
            )
        rows.append(
            Assignment(
                observation_id=data.observation_id,
                payee_id=data.payee_id,
                actor=actor,
                revision=old["assignment_revision"] + 1,
                evidence=data.evidence,
            )
        )
    db.add_all(rows)
    db.flush()
    after = slots(db, ids)
    return [
        dict(
            observation_id=i,
            previous_payee_id=before[i]["payee_id"],
            payee=after[i],
            financial_entries_added=False,
        )
        for i in ids
    ]


def _stamp(db, after_id, expected):
    from app.portfolio.reports import read_snapshot
    from app.portfolio.agent_exports import book_digest
    from app.portfolio.service import fail

    read_snapshot(db)
    stamp = book_digest(db)
    if (after_id or expected is not None) and expected != stamp:
        fail("stale_export", "Restart the payee query at the current book revision")
    return stamp


def register(
    db,
    after_id=0,
    limit=50,
    expected_book_digest=None,
    payee_id=None,
    account_id=None,
    entity_id=None,
    status=None,
    start=None,
    end=None,
    observation_id=None,
    counts_only=False,
    direction=None,
    search=None,
):
    from app.portfolio.service import fail

    stamp = _stamp(db, after_id, expected_book_digest)
    if start and end and start > end:
        fail("payee_dates", "Choose an ordered date range")
    q, classification = _observation_query(
        db, match_status=status, match_payee_id=payee_id, profiles=not counts_only
    )
    for column, selected in (
        (Observation.account_id, account_id),
        (Observation.id, observation_id),
        (Scope.entity_id, entity_id),
    ):
        if selected is not None:
            q = q.filter(column == selected)
    if start:
        q = q.filter(Observation.date >= start)
    if end:
        q = q.filter(Observation.date <= end)
    if direction:
        q = q.filter(
            Observation.amount_cents < 0
            if direction == "to"
            else Observation.amount_cents > 0
        )
    if search:
        q = q.filter(
            or_(
                Observation.description.icontains(search, autoescape=True),
                Observation.reference.icontains(search, autoescape=True),
            )
        )
    if counts_only:
        rows = (
            q.with_entities(
                classification,
                Scope.role,
                func.count(),
                func.sum(
                    case(
                        (Observation.amount_cents < 0, -Observation.amount_cents),
                        else_=0,
                    )
                ),
                func.sum(
                    case(
                        (Observation.amount_cents > 0, Observation.amount_cents),
                        else_=0,
                    )
                ),
            )
            .group_by(classification, Scope.role)
            .all()
        )
        return dict(
            book_digest=stamp,
            observations=sum(r[2] for r in rows),
            groups=[
                dict(
                    status=s, role=role, count=n, outgoing_cents=out, incoming_cents=inc
                )
                for s, role, n, out, inc in rows
            ],
            scope="Observed legs. Includes both sides of transfers. Totals are not income or expenses.",
        )
    page = (
        q.filter(Observation.id > after_id)
        .order_by(Observation.id)
        .limit(limit + 1)
        .all()
    )
    result = []
    # Reuse one mapping for the page fields and the exact assignment digest.
    for record in page[:limit]:
        r = record._mapping
        row = dict(
            observation_id=r["observation_id"],
            account_id=r["account_id"],
            entity_id=r["entity_id"],
            role=r["role"],
            date=r["date"].isoformat(),
            amount_cents=r["amount_cents"],
            description=r["description"][:500],
            reference=r["reference"],
            payment_rail=r["payment_rail"],
            observation_status=r["observation_status"],
            payee=_slot(r),
        )
        if observation_id:
            row["history_truncated"] = (
                r["assignment_revision"] is not None and r["assignment_revision"] > 50
            )
            row["history"] = [
                dict(
                    revision=a.revision,
                    payee_id=a.payee_id,
                    actor=a.actor,
                    evidence=a.evidence,
                    created_at=a.created_at.isoformat(),
                )
                for a in db.query(Assignment)
                .filter_by(observation_id=observation_id)
                .order_by(Assignment.revision.desc())
                .limit(50)
            ]
        result.append(row)
    return dict(
        book_digest=stamp,
        transactions=result,
        next_after_id=page[limit - 1].observation_id if len(page) > limit else None,
    )


def directory(
    db, after_id=0, limit=50, expected_book_digest=None, payee_id=None, search=None
):
    stamp = _stamp(db, after_id, expected_book_digest)
    # Keep contacts, source evidence and even the tax suffix out of search
    # result sets. An explicit profile read still receives its masked detail.
    q = (
        db.query(
            Payee.id.label("payee_id"),
            Payee.code,
            Payee.entity_id,
            Payee.party_id,
            Profile.display_name,
            Profile.legal_name,
            Profile.kind,
            Profile.revision,
            and_(Tax.last_four.is_not(None), Tax.last_four != "").label("has_tax_id"),
        )
        .select_from(Payee)
        .join(
            Profile,
            and_(
                Profile.payee_id == Payee.id,
                Profile.revision == _latest(Profile, "payee_id", Payee.id),
            ),
        )
        .outerjoin(
            Tax,
            and_(
                Tax.payee_id == Payee.id,
                Tax.revision == _latest(Tax, "payee_id", Payee.id),
            ),
        )
        .filter(Payee.id > after_id)
    )
    if payee_id:
        q = q.filter(Payee.id == payee_id).add_columns(
            Profile.contact,
            Profile.evidence,
            Profile.actor,
            Tax.kind.label("tax_id_kind"),
            Tax.last_four,
        )
    if search:
        q = q.filter(
            or_(
                *(
                    c.icontains(search, autoescape=True)
                    for c in (Payee.code, Profile.display_name, Profile.legal_name)
                )
            )
        )
    page = q.order_by(Payee.id).limit(limit + 1).all()
    result = []
    for profile in page[:limit]:
        item = dict(
            payee_id=profile.payee_id,
            code=profile.code,
            entity_id=profile.entity_id,
            party_id=profile.party_id,
            display_name=profile.display_name,
            legal_name=profile.legal_name,
            kind=profile.kind,
            revision=profile.revision,
            has_tax_id=profile.has_tax_id,
        )
        if payee_id:
            item.update(
                contact=profile.contact,
                evidence=profile.evidence,
                actor=profile.actor,
                tax_id_kind=profile.tax_id_kind,
                tax_id_masked=(
                    "*****" + profile.last_four if profile.last_four else None
                ),
            )
        result.append(item)
    return dict(
        book_digest=stamp,
        payees=result,
        next_after_id=page[limit - 1].payee_id if len(page) > limit else None,
    )


def summary(
    db,
    entity_id,
    account_id,
    start,
    end,
    status,
    offset,
    limit,
    expected,
    *,
    period=None,
    metric=None,
    payee_id=None,
):
    """Group known IDs, literal unverified source labels and unidentified amounts separately."""
    from app.portfolio.service import fail
    from app.portfolio.periods import Columns

    stamp = _stamp(db, offset, expected)
    if start and end and start > end:
        fail("payee_dates", "Choose an ordered date range")
    if metric is not None and period is None:
        fail("period", "Choose a period for the selected measure")
    measures = ("observations", "incoming_cents", "outgoing_cents")
    columns = (
        Columns(
            start,
            end,
            period,
            metric if metric is not None else "outgoing_cents",
            measures,
        )
        if period is not None
        else None
    )
    q, classification = _observation_query(
        db, match_status=status, match_payee_id=payee_id
    )
    if entity_id:
        q = q.filter(Scope.entity_id == entity_id)
    if account_id:
        q = q.filter(Observation.account_id == account_id)
    if start:
        q = q.filter(Observation.date >= start)
    if end:
        q = q.filter(Observation.date <= end)
    groups = {}
    for oid, description, amount, holder, role, pid, name, legal, identity, posted in (
        q.with_entities(
            Observation.id,
            Observation.description,
            Observation.amount_cents,
            Scope.entity_id,
            Scope.role,
            Payee.id.label("payee_id"),
            Profile.display_name,
            Profile.legal_name,
            classification.label("status"),
            Observation.date,
        )
        .order_by(Observation.id)
        .yield_per(500)
    ):
        label = (
            _statement_label(role, amount, description)
            if identity == "unresolved"
            else None
        )
        key = (holder, identity, pid, label)
        if key not in groups:
            groups[key] = dict(
                entity_id=holder,
                payee_id=pid,
                status=identity,
                display_name=name,
                legal_name=legal,
                statement_name=label,
                observations=0,
                incoming_cents=0,
                outgoing_cents=0,
                sample_observation_id=oid,
            )
        item = groups[key]
        item["observations"] += 1
        field = "incoming_cents" if amount > 0 else "outgoing_cents"
        item[field] += abs(amount)
        if columns:
            day = posted.isoformat()
            columns.add(key, day, "observations", 1)
            columns.add(key, day, field, abs(amount))
    ordered = sorted(
        groups.values(), key=lambda r: (-r["observations"], r["sample_observation_id"])
    )
    extra = {}
    if columns:
        limit = columns.page_size(limit)
        totals = {name: sum(g[name] for g in ordered) for name in measures}
        extra = dict(totals=totals, **columns.metadata(totals))
        for group in ordered[offset : offset + limit]:
            key = (
                group["entity_id"],
                group["status"],
                group["payee_id"],
                group["statement_name"],
            )
            group["period_values"] = columns.values(group, key)
    return dict(
        **extra,
        book_digest=stamp,
        group_count=len(ordered),
        groups=ordered[offset : offset + limit],
        next_offset=offset + limit if len(ordered) > offset + limit else None,
        scope="Nonzero imported or posted bank and card observations by holder and current payee assignment. Excludes pending, declined, duplicate and held rows. Unresolved groups share only a statement label or lack one. Transfers include each observed leg. These are not expense or income totals.",
    )
