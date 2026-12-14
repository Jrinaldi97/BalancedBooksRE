"""Local-only tax identifiers. No command-line secrets, MCP secrets or key file."""

import base64
import os
import re
import sys
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from app.portfolio import models as m


def _cipher(password, salt):
    if len(password) < 12:
        raise ValueError("Use a passphrase of at least 12 characters")
    kdf = Scrypt(salt=salt, length=32, n=2**16, r=8, p=1)
    return Fernet(base64.urlsafe_b64encode(kdf.derive(password.encode())))


def _context(payee, revision, kind):
    return f"BBRE-tax-v1:{payee.id}:{payee.code}:{revision}:{kind}:"


def _seal(payee, revision, kind, number, password):
    if kind not in {"EIN", "SSN", "ITIN", "TIN"} or not re.fullmatch(
        r"(?:[0-9]{9}|[0-9]{2}-[0-9]{7}|[0-9]{3}-[0-9]{2}-[0-9]{4})", number
    ):
        raise ValueError("Use a nine-digit US tax identifier")
    digits = number.replace("-", "")
    salt = os.urandom(16)
    payload = (_context(payee, revision, kind) + digits).encode()
    token = _cipher(password, salt).encrypt(payload)
    return m.PayeeTax(
        payee_id=payee.id,
        revision=revision,
        kind=kind,
        last_four=digits[-4:],
        sealed=salt.hex() + token.decode("ascii"),
    )


def _open(payee, row, password):
    prefix = _context(payee, row.revision, row.kind)
    try:
        raw = (
            _cipher(password, bytes.fromhex(row.sealed[:32]))
            .decrypt(row.sealed[32:].encode())
            .decode()
        )
        if not raw.startswith(prefix) or not raw.endswith(row.last_four):
            raise InvalidToken
        return raw[len(prefix) :]
    except (ValueError, InvalidToken) as exc:
        raise ValueError(
            "Cannot unlock this identifier. Check the passphrase and payee."
        ) from exc


def terminal(database, ident, action):
    import getpass
    import warnings
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    if (
        not ident
        or ident < 1
        or not database.is_file()
        or not all(s and s.isatty() for s in (sys.stdin, sys.stdout, sys.stderr))
    ):
        raise ValueError(
            "Select an existing company and --payee-id in a private interactive terminal"
        )
    warnings.simplefilter("error", getpass.GetPassWarning)
    with Session(create_engine("sqlite:///" + str(database))) as db:
        payee = db.get(m.Payee, ident)
        profile = (
            db.query(m.PayeeProfile)
            .filter_by(payee_id=ident)
            .order_by(m.PayeeProfile.revision.desc())
            .first()
        )
        if not payee or not profile:
            raise ValueError("Unknown payee")
        row = (
            db.query(m.PayeeTax)
            .filter_by(payee_id=ident)
            .order_by(m.PayeeTax.revision.desc())
            .first()
        )
        version = row.revision if row else 0
        expected_profile = profile.revision
        print(f"Company {database.name!a}, payee {ident}, {profile.display_name!a}")
        if row and row.sealed:
            number = _open(payee, row, getpass.getpass("Current passphrase: "))
            if action == "show":
                print(row.kind, number)
                return
        elif action != "set":
            raise ValueError("No current identifier")
        if action == "clear":
            new = m.PayeeTax(payee_id=ident, revision=version + 1)
            print("Clearing hides the current ID. Encrypted history is retained.")
        else:
            kind = input("Type (EIN, SSN, ITIN, TIN): ").strip().upper()
            number = getpass.getpass("Tax identifier: ").strip()
            if number != getpass.getpass("Repeat identifier: ").strip():
                raise ValueError("Identifiers do not match")
            print("Keep your passphrase separately. BBRE cannot recover it.")
            password = getpass.getpass("New passphrase (12+ characters): ")
            if password != getpass.getpass("Repeat passphrase: "):
                raise ValueError("Passphrases do not match")
            new = _seal(payee, version + 1, kind, number, password)
            print(kind, "ending in", new.last_four)
        if input("Type the payee ID to save: ").strip() != str(ident):
            raise ValueError("Cancelled")
        db.rollback()
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        current = (
            db.query(m.PayeeProfile)
            .filter_by(payee_id=ident)
            .order_by(m.PayeeProfile.revision.desc())
            .first()
        )
        latest = (
            db.query(m.PayeeTax)
            .filter_by(payee_id=ident)
            .order_by(m.PayeeTax.revision.desc())
            .first()
        )
        if (
            not current
            or current.revision != expected_profile
            or (latest.revision if latest else 0) != version
        ):
            raise ValueError("Payee changed. Start again.")
        db.add(new)
        db.query(m.Entity).update(
            {m.Entity.revision: m.Entity.revision + 1}, synchronize_session=False
        )
        db.commit()
        print("Saved tax revision", version + 1)
