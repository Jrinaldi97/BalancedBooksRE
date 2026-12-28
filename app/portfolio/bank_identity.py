"""Conservative overlap review for immutable bank and card observations."""

from collections import defaultdict

from app.portfolio.models import BankObservation, RequestRecord
from app.services.bank_identity import numeric_check


def source_index(db, data):
    """Validate source positions separately from mapped/provider identifiers.

    Row numbers within a command can change when a preview is paged. A physical
    position on a selected worksheet cannot. Retain the old source keys for
    existing observations and for direct commands without a physical position.
    """
    from app.portfolio.service import digest, fail

    records = []
    keys = set()
    positions = set()
    physical_ids = set()
    for number, row in enumerate(data.rows, 2):
        base = data.source_sha256
        if row.source_sheet is not None:
            base += f":sheet:{digest(row.source_sheet)}"
        if row.physical_row is not None:
            position = (row.source_sheet, row.physical_row)
            if position in positions or (
                row.external_id and row.external_id in physical_ids
            ):
                fail(
                    "conflicting_source",
                    f"Row {number} repeats a source position or identifier",
                )
            positions.add(position)
            if row.external_id:
                physical_ids.add(row.external_id)
        if row.external_id:
            key = "id:" + row.external_id
            keys.add(key)
        elif row.physical_row is not None:
            key = f"{base}:physical:{row.physical_row}"
        else:
            key = f"{base}:{number}"
        records.append((number, row, key))

    by_physical = defaultdict(list)
    by_ordinal = defaultdict(list)
    account = db.query(BankObservation).filter_by(account_id=data.account_id)
    known = {}
    for old in account.filter(
        BankObservation.source["sha256"].as_string() == data.source_sha256
    ):
        source = old.source
        sheet = source.get("sheet")
        if source.get("physical_row") is not None:
            by_physical[sheet, source["physical_row"]].append(old)
        by_ordinal[sheet, source.get("row")].append(old)
        known[old.source_key] = old

    keys = sorted(keys)
    for start in range(0, len(keys), 500):
        rows = account.filter(BankObservation.source_key.in_(keys[start : start + 500]))
        known.update((old.source_key, old) for old in rows)
    for number, row, key in records:
        # Some pre-upgrade imports have only a normalized row. Never let
        # remapping the ID column create a second copy of the same source.
        ordinal = by_ordinal[row.source_sheet, number]
        if row.physical_row is not None:
            identified = known.get(key)
            if (
                identified is not None
                and identified.source.get("sha256") == data.source_sha256
                and identified.source.get("physical_row") is not None
                and (identified.source.get("sheet"), identified.source["physical_row"])
                != (row.source_sheet, row.physical_row)
            ):
                fail(
                    "conflicting_source",
                    f"Row {number} reuses another source position's identifier",
                )
            prior = by_physical[row.source_sheet, row.physical_row] + [
                old for old in ordinal if old.source.get("physical_row") is None
            ]
        else:
            prior = [
                old
                for old in ordinal
                if not row.external_id
                or not old.source.get("provider_transaction_id")
                or old.source.get("physical_row") is not None
            ]
        if not prior:
            continue
        old = prior[0]
        if (
            len(prior) > 1
            or (old.source.get("provider_transaction_id") or None)
            != (row.external_id or None)
            or (key in known and known[key].id != old.id)
        ):
            fail(
                "conflicting_source",
                f"Row {number} has ambiguous or changed source identity",
            )
        known[key] = old
    return records, known


def _id_family(source):
    # A CSV row ID, a filename, or an old untyped reference does not establish
    # a bank ID namespace. Only the statement reader and verified issuer imports
    # supply these markers. An issuer's replacement card keeps its stable ID.
    if source.get("external_id_kind") == "ofx_fitid":
        return "ofx_fitid"
    if source.get("card_id"):
        return ("issuer", source["card_id"])
    return None


def _check(row):
    return (
        row.payment_rail == "Check" or row.source.get("external_id_kind") == "ofx_fitid"
    )


def could_be_same_line(a, b):
    """Necessary conditions only. Resolution still requires explicit evidence."""
    if a.account_id != b.account_id:
        return False
    family = _id_family(a.source)
    if family and family == _id_family(b.source):
        left = a.source.get("provider_transaction_id")
        right = b.source.get("provider_transaction_id")
        if left and right and left != right:
            return False
    if a.fingerprint == b.fingerprint:
        return True
    # Keep raw references and their historical fingerprints intact. Accept
    # zero padding only where at least one side actually identifies a check.
    number = numeric_check(a.reference)
    return bool(
        number
        and number == numeric_check(b.reference)
        and (_check(a) or _check(b))
        and a.date == b.date
        and a.amount_cents == b.amount_cents
        and a.description.strip() == b.description.strip()
    )


def can_resolve_duplicate(db, observation, original):
    """An existing retained line and its confirmed copies form one identity."""
    from app.portfolio.payees import slots

    if (
        original.status not in {"imported", "posted"}
        or observation.id == original.id
        or not could_be_same_line(observation, original)
    ):
        return False
    # Do not discard an established payee or direct a group to a different
    # original. A held line has no active payee slot until it is confirmed.
    payees = slots(db, [observation.id, original.id])
    assigned = payees.get(observation.id, {}).get("payee_id")
    if assigned and assigned != payees.get(original.id, {}).get("payee_id"):
        return False
    # The immutable command receipts include resolutions inside a batch.
    # Checking every direct member prevents an untyped CSV original from
    # joining two incompatible FITIDs or two different issuer payments.
    receipt = RequestRecord.result
    linked = (
        db.query(BankObservation, receipt["duplicate_of"].as_integer())
        .join(
            RequestRecord, receipt["observation_id"].as_integer() == BankObservation.id
        )
        .filter(
            RequestRecord.operation == "resolve_duplicate",
            receipt["duplicate_of"].as_integer().in_([observation.id, original.id]),
        )
    )
    return all(
        anchor == original.id and could_be_same_line(observation, member)
        for member, anchor in linked
    )


def _candidate_key(row):
    return (
        row.date,
        row.amount_cents,
        row.description.strip(),
        numeric_check(row.reference) or row.reference or "",
    )


def overlap_index(db, data):
    """Load relevant prior lines once, before this file starts adding rows.

    A batch of equal-value checks must not rescan the entire day's deposits
    or the rows it just added for every check number. The source-key lookup
    remains independent so a conflicting date on a known ID is still refused.
    """
    dates = sorted({r.date for r in data.rows})
    wanted = {_candidate_key(r) for r in data.rows}
    index = defaultdict(list)
    for start in range(0, len(dates), 500):
        rows = (
            db.query(BankObservation)
            .filter(
                BankObservation.account_id == data.account_id,
                BankObservation.date.in_(dates[start : start + 500]),
                BankObservation.status != "duplicate",
            )
            .order_by(BankObservation.id)
            .yield_per(500)
        )
        for row in rows:
            if row.source.get("sha256") != data.source_sha256:
                key = _candidate_key(row)
                if key in wanted:
                    index[key].append(row)
    return index


def overlapping_ids(index, row):
    return [
        other.id
        for other in index.get(_candidate_key(row), ())
        if could_be_same_line(row, other)
    ]
