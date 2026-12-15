"""Import de relevés bancaires (décision 030) : CSV, OFX, CAMT.053, MT940 et QIF, dans un compte existant.

Contrairement à l'import de migration MS Comptes Bancaires (ms_import.py, comptes vides seulement), cet
import se répète : chaque ligne reçoit un identifiant (`import_id`, celui de la banque s'il existe, sinon une
empreinte date + montant + libellé), et une ligne déjà importée dans le compte est ignorée. Une ligne qui
correspond à une opération saisie à la main (même montant, date à ± `match_days` jours) la complète au lieu
d'en créer une seconde. Le libellé de la banque est gardé (`bank_label`) avec une clé de comparaison
(`bank_key`) qui sert, aux imports suivants, à proposer le tiers et la rubrique des lignes semblables.

Tout se calcule en deux temps : `preview` (rien n'est écrit) puis `apply` avec les choix de l'utilisateur.
"""

import csv
import datetime as dt
import hashlib
import html
import io
import json
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from xml.parsers import expat

from sqlalchemy import select
from sqlalchemy.orm import Session

from .balances import account_balances
from .i18n import tr
from .models import Account, ImportBatch, Payee, Split, Transaction, TxState
from .money import from_cents
from .ms_import import ImportFileError, decode, parse_qif

FORMATS = ("csv", "ofx", "camt053", "mt940", "qif")
MAX_RECORDS = 20000
CENT = Decimal("0.01")


class CsvMappingError(ImportFileError):
    """Colonnes d'un CSV non reconnues : l'aperçu renvoie quand même les colonnes lues pour qu'on les choisisse."""

    def __init__(self, message: str, csv_info: dict):
        super().__init__(message)
        self.csv = csv_info


@dataclass
class BankRecord:
    line: int
    date: dt.date
    amount: int  # centimes, signé
    label: str = ""
    payee: str | None = None  # contrepartie donnée par la banque (nom du créancier / débiteur)
    reference: str | None = None  # identifiant de l'opération dans le relevé, s'il est fiable
    number: str | None = None  # numéro de chèque


@dataclass
class Statement:
    format: str
    records: list[BankRecord] = field(default_factory=list)
    currency: str | None = None
    account_ref: str | None = None  # IBAN ou numéro de compte du relevé
    closing_balance: int | None = None
    closing_date: dt.date | None = None
    warnings: list[str] = field(default_factory=list)
    csv: dict | None = None  # CSV : correspondance utilisée, noms et aperçu des colonnes


# --- Montants et dates ---------------------------------------------------------------------------


def parse_bank_amount(raw: str | None, decimal: str | None = None) -> int | None:
    """Montant d'un relevé en centimes ; None si la cellule est vide.

    Accepte « 1 234,56 », « 1.234,56 », « 1,234.56 », « -12,50 », « 12,50- », « (12.50) », « +3 » et un
    symbole monétaire. `decimal` (« , » ou « . ») lève l'ambiguïté de « 1,234 » ; deviné sinon.
    """
    if raw is None:
        return None
    s = re.sub(r"[\s  '’]", "", raw)
    s = re.sub(r"[^0-9,.\-+()]", "", s)
    if not s or not re.search(r"\d", s):
        return None
    negative = False
    if s.startswith("(") and s.endswith(")"):
        negative, s = True, s[1:-1]
    if s.endswith("-"):
        negative, s = not negative, s[:-1]
    if s.startswith("+"):
        s = s[1:]
    elif s.startswith("-"):
        negative, s = not negative, s[1:]
    if decimal is None:
        last = max(s.rfind(","), s.rfind("."))
        if last < 0:
            decimal = "."
        else:
            sep, other = s[last], "." if s[last] == "," else ","
            # Le dernier séparateur est décimal, sauf s'il se répète (« 1.234.567 ») ou s'il est suivi de trois
            # chiffres sans autre séparateur avant lui (« 1,234 », « 1.500 ») : c'est alors celui des milliers.
            thousands = s.count(sep) > 1 or (len(s) - last - 1 == 3 and other not in s)
            decimal = other if thousands else sep
    s = s.replace(".", "").replace(",", ".") if decimal == "," else s.replace(",", "")
    try:
        value = Decimal(s)
    except InvalidOperation as err:
        raise ValueError(raw) from err
    if value != value.quantize(CENT):
        raise ValueError(raw)
    cents = int(value.quantize(CENT) * 100)
    return -cents if negative else cents


DATE_FORMATS = (
    "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y-%m-%d", "%Y/%m/%d", "%Y%m%d", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y",
    "%m/%d/%Y", "%m/%d/%y", "%d %b %Y", "%d %B %Y",
)


def _strip_time(value: str) -> str:
    value = value.strip()
    # « 2026-12-03T10:15:00 », « 03/12/2026 10:15 » : seule la date compte.
    return re.split(r"[T ](?=\d{1,2}:\d{2})", value)[0].strip()


def guess_date_format(values: list[str]) -> str | None:
    """Premier format qui lit toutes les valeurs non vides (jour avant mois quand les deux conviennent)."""
    values = [_strip_time(v) for v in values if v and v.strip()]
    if not values:
        return None
    for fmt in DATE_FORMATS:
        try:
            for v in values:
                dt.datetime.strptime(v, fmt)
        except ValueError:
            continue
        return fmt
    return None


def _parse_date(value: str, fmt: str, line: int) -> dt.date:
    try:
        return dt.datetime.strptime(_strip_time(value), fmt).date()
    except ValueError as err:
        raise ImportFileError(tr("ligne {line} : date illisible « {value} »", line=line, value=value.strip())) from err


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", html.unescape(text or "")).strip()


# --- Clé de libellé ------------------------------------------------------------------------------

# Mots ajoutés par les banques autour du nom du commerçant : moyen de paiement, sens, « facture du »…
# Retirés de la clé avec tout mot contenant un chiffre (dates, références, numéros de carte ou de facture).
STOP_WORDS = frozenset(
    """
    CB CARTE CARD CARTEBANCAIRE PAIEMENT PAIEMENTS PAYMENT PAY ACHAT ACHATS PURCHASE DEBIT CREDIT DIRECT
    PRLV PRELEVEMENT PRELEV PRLVSEPA SEPA VIR VIREMENT VIRT VIRSEPA INST INSTANTANE RECU RECUS EMIS EMIS
    TRANSFER TRANSFERT ECH ECHEANCE MANDAT REF REFERENCE NUM NO NR FAC FACT FACTURE INVOICE RETRAIT DAB
    GAB WITHDRAWAL ATM DE DU DES LE LA LES ET EN AU AUX POUR PAR SUR THE OF FOR AND TO FROM VON DER DIE DAS
    UND ZU IM AM VAN HET EEN EN BIJ AF NAAR BETAALAUTOMAAT BEA GEA IDEAL INCASSO OVERBOEKING ACCEPTGIRO
    PERIODIEKE OVERB TERMINAL PAS POS EC KARTENZAHLUNG LASTSCHRIFT UEBERWEISUNG UBERWEISUNG GUTSCHRIFT
    ZAHLUNG FOLGELASTSCHRIFT ERSTLASTSCHRIFT SEPALASTSCHRIFT EUR USD GBP CHF DATE TRANSACTION OPERATION
    PAYPAL SUMUP ZETTLE IZETTLE STRIPE LYDIA SQ WWW COM FR NL DE BE UK SA SAS SARL BV GMBH LTD INC NV EURL
    """.split()
)


def _ascii_upper(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().upper()


def label_tokens(text: str | None) -> list[str]:
    words = re.sub(r"[^A-Z0-9]+", " ", _ascii_upper(text or "")).split()
    return [
        w
        for w in words
        if len(w) > 1 and not any(c.isdigit() for c in w) and w not in STOP_WORDS and not re.fullmatch(r"X+", w)
    ]


def label_key(text: str | None) -> str | None:
    """Clé stable d'un libellé bancaire : « PRLV SEPA EDF FAC 12345 DU 03/11 » → « EDF »."""
    key = " ".join(label_tokens(text)[:8])[:200]
    return key or None


def key_similarity(a: str, b: str) -> float:
    """Proximité de deux clés (0 à 1) : part de mots communs rapportée à la clé la plus courte.

    Deux clés dont le premier mot (souvent l'enseigne) est le même, d'au moins 4 lettres, valent au moins 0,75 dès
    qu'elles partagent la moitié de leurs mots : « HYPERMARCHE NORD LYON » ≈ « HYPERMARCHE PARIS ».
    """
    ta, tb = a.split(), b.split()
    if not ta or not tb:
        return 0.0
    sa, sb = set(ta), set(tb)
    score = len(sa & sb) / min(len(sa), len(sb))
    if ta[0] == tb[0] and len(ta[0]) >= 4:
        score = max(score, 0.75)
    return score


SIMILAR = 0.75


# --- Détection du format -------------------------------------------------------------------------


def detect_format(raw: bytes, filename: str | None = None) -> str:
    head = raw[:4096].decode("latin-1").lstrip("﻿\r\n\t ")
    low = head.lower()
    ext = (filename or "").rsplit(".", 1)[-1].lower() if filename and "." in filename else ""
    if "bktocstmrstmt" in low or "camt.053" in low:
        return "camt053"
    if "ofxheader" in low or "<ofx>" in low or ext in ("ofx", "qfx"):
        return "ofx"
    if low.startswith("!type:") or low.startswith("!account") or ext == "qif":
        return "qif"
    if re.search(r"(^|\n):20:", head) and (":61:" in head or ":60f:" in low or ext in ("sta", "mt940", "940")):
        return "mt940"
    if ext in ("sta", "mt940", "940"):
        return "mt940"
    return "csv"


def _reject_dtd(text: str) -> None:
    # Pas d'entités ni de DTD dans un relevé : refusées d'office (expansion d'entités, fichiers externes).
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise ImportFileError(tr("fichier XML refusé : DTD ou entités non autorisées"))


class _DtdFound(Exception):
    pass


def _reject_xml_dtd(raw: bytes) -> None:
    """Même refus, vu par le parseur XML lui-même avant ElementTree.

    La recherche dans le texte décodé (UTF-8 ou Windows-1252) ne voit pas une DTD écrite dans un autre encodage
    (UTF-16…), qu'ElementTree lirait pourtant : c'est expat, qui détecte l'encodage comme ElementTree, qui juge.
    """

    def refuse(*_args) -> None:
        raise _DtdFound

    parser = expat.ParserCreate()
    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    try:
        parser.Parse(raw, True)
    except _DtdFound:
        raise ImportFileError(tr("fichier XML refusé : DTD ou entités non autorisées")) from None
    except (expat.ExpatError, ValueError):
        return  # XML mal formé ou encodage non pris en charge : signalé ensuite par ElementTree, avec son message


# --- OFX -----------------------------------------------------------------------------------------


def _ofx_value(block: str, tag: str) -> str | None:
    m = re.search(rf"<{tag}>([^<\r\n]*)", block, re.IGNORECASE)
    return _clean(m.group(1)) if m and m.group(1).strip() else None


def _ofx_date(value: str | None, line: int) -> dt.date:
    if not value or not re.match(r"\d{8}", value):
        raise ImportFileError(tr("ligne {line} : date illisible « {value} »", line=line, value=value or ""))
    return dt.datetime.strptime(value[:8], "%Y%m%d").date()


def parse_ofx(raw: bytes) -> Statement:
    text = decode(raw)
    _reject_dtd(text)
    st = Statement(format="ofx")
    st.currency = _ofx_value(text, "CURDEF")
    accounts = {a.strip() for a in re.findall(r"<ACCTID>([^<\r\n]*)", text, re.IGNORECASE)}
    st.account_ref = next(iter(accounts), None)
    if len(accounts) > 1:
        st.warnings.append(tr("le fichier contient plusieurs comptes : toutes leurs opérations sont lues"))
    ledger = re.search(r"<LEDGERBAL>(.*?)(</LEDGERBAL>|<AVAILBAL>|</STMTRS>|$)", text, re.IGNORECASE | re.DOTALL)
    if ledger:
        amount = _ofx_value(ledger.group(1), "BALAMT")
        when = _ofx_value(ledger.group(1), "DTASOF")
        if amount:
            st.closing_balance = parse_bank_amount(amount)
            st.closing_date = _ofx_date(when, 0) if when else None
    for m in re.finditer(r"<STMTTRN>(.*?)(?:</STMTTRN>|(?=<STMTTRN>)|(?=</BANKTRANLIST>))", text, re.IGNORECASE | re.DOTALL):
        block = m.group(1)
        line = text.count("\n", 0, m.start()) + 1
        amount_raw = _ofx_value(block, "TRNAMT")
        try:
            amount = parse_bank_amount(amount_raw)
        except ValueError:
            amount = None
        if amount is None:
            raise ImportFileError(tr("ligne {line} : montant illisible « {value} »", line=line, value=amount_raw or ""))
        name = _ofx_value(block, "NAME") or _ofx_value(block, "PAYEE")
        memo = _ofx_value(block, "MEMO")
        label = " ".join(x for x in (name, memo if memo and memo != name else None) if x)
        st.records.append(
            BankRecord(
                line=line,
                date=_ofx_date(_ofx_value(block, "DTPOSTED") or _ofx_value(block, "DTUSER"), line),
                amount=amount,
                label=label,
                payee=name,
                reference=_ofx_value(block, "FITID"),
                number=_ofx_value(block, "CHECKNUM"),
            )
        )
    return st


# --- CAMT.053 (ISO 20022) ------------------------------------------------------------------------


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(el: ET.Element | None, path: str) -> ET.Element | None:
    """Premier descendant suivant un chemin de noms locaux (« Amt », « BookgDt/Dt »), espaces de noms ignorés."""
    if el is None:
        return None
    current = [el]
    for part in path.split("/"):
        current = [c for e in current for c in e if _local(c.tag) == part]
        if not current:
            return None
    return current[0]


def _findall(el: ET.Element | None, name: str) -> list[ET.Element]:
    return [] if el is None else [c for c in el.iter() if _local(c.tag) == name]


def _text(el: ET.Element | None, path: str | None = None) -> str | None:
    node = _find(el, path) if path else el
    if node is None or node.text is None:
        return None
    return _clean(node.text) or None


def _camt_date(el: ET.Element | None, line: int) -> dt.date | None:
    value = _text(el, "Dt") or _text(el, "DtTm")
    if not value:
        return None
    try:
        return dt.date.fromisoformat(value[:10])
    except ValueError as err:
        raise ImportFileError(tr("ligne {line} : date illisible « {value} »", line=line, value=value)) from err


def _signed(amount_el: ET.Element | None, indicator: str | None, line: int) -> int:
    raw = _text(amount_el)
    try:
        cents = parse_bank_amount(raw, ".")
    except ValueError:
        cents = None
    if cents is None:
        raise ImportFileError(tr("ligne {line} : montant illisible « {value} »", line=line, value=raw or ""))
    return -abs(cents) if (indicator or "").upper() == "DBIT" else abs(cents)


def _party_name(tx: ET.Element | None, role: str) -> str | None:
    party = _find(tx, f"RltdPties/{role}")
    if party is None:
        return None
    return _text(party, "Nm") or _text(party, "Pty/Nm")


USELESS_REFS = {"NOTPROVIDED", "NONREF", "NONE", "N/A", "NA", "0"}


def _ref(value: str | None) -> str | None:
    return None if not value or value.upper() in USELESS_REFS else value


def parse_camt053(raw: bytes) -> Statement:
    text = decode(raw)
    _reject_dtd(text)
    _reject_xml_dtd(raw)
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as err:
        raise ImportFileError(tr("fichier XML illisible : {error}", error=str(err))) from err
    st = Statement(format="camt053")
    statements = _findall(root, "Stmt")
    if not statements:
        raise ImportFileError(tr("aucun relevé (élément « Stmt ») dans le fichier CAMT.053"))
    ibans = {_text(s, "Acct/Id/IBAN") or _text(s, "Acct/Id/Othr/Id") for s in statements} - {None}
    st.account_ref = next(iter(ibans), None)
    if len(ibans) > 1:
        st.warnings.append(tr("le fichier contient plusieurs comptes : toutes leurs opérations sont lues"))
    st.currency = _text(statements[0], "Acct/Ccy")
    for stmt in statements:
        for bal in [c for c in stmt if _local(c.tag) == "Bal"]:
            code = _text(bal, "Tp/CdOrPrtry/Cd")
            if code in ("CLBD", "CLAV") and (code == "CLBD" or st.closing_balance is None):
                amt = _find(bal, "Amt")
                st.closing_balance = _signed(amt, _text(bal, "CdtDbtInd"), 0)
                st.closing_date = _camt_date(_find(bal, "Dt"), 0)
                if st.currency is None and amt is not None:
                    st.currency = amt.get("Ccy")
        for n, entry in enumerate([c for c in stmt if _local(c.tag) == "Ntry"], start=1):
            status = _text(entry, "Sts/Cd") or _text(entry, "Sts")
            if status and status.upper() not in ("BOOK", "BOOKED"):
                continue  # en attente (PDNG) ou pour information : pas encore une opération du compte
            indicator = _text(entry, "CdtDbtInd")
            date = _camt_date(_find(entry, "BookgDt"), n) or _camt_date(_find(entry, "ValDt"), n)
            if date is None:
                raise ImportFileError(tr("ligne {line} : opération sans date ou sans montant", line=n))
            details = _findall(entry, "TxDtls")
            first = details[0] if details else None
            counterparty = _party_name(first, "Cdtr" if (indicator or "").upper() == "DBIT" else "Dbtr")
            remittance = [t.text.strip() for d in details for t in _findall(d, "Ustrd") if t.text and t.text.strip()]
            info = _text(first, "AddtlTxInf") or _text(entry, "AddtlNtryInf")
            label = " ".join(remittance) or info or ""
            if counterparty and counterparty.casefold() not in label.casefold():
                label = f"{counterparty} {label}".strip()
            reference = (
                _ref(_text(entry, "AcctSvcrRef"))
                or _ref(_text(entry, "NtryRef"))
                or _ref(_text(first, "Refs/AcctSvcrRef"))
                or _ref(_text(first, "Refs/EndToEndId"))
            )
            st.records.append(
                BankRecord(
                    line=n,
                    date=date,
                    amount=_signed(_find(entry, "Amt"), indicator, n),
                    label=_clean(label),
                    payee=counterparty,
                    reference=reference,
                )
            )
    return st


# --- MT940 ---------------------------------------------------------------------------------------

MT940_61 = re.compile(
    r"^(?P<value>\d{6})(?P<entry>\d{4})?(?P<mark>R?[CD])(?P<funds>[A-Z])?(?P<amount>\d+(?:,\d*)?)"
    r"(?P<type>[A-Z][A-Z0-9]{3})?(?P<ref>.*?)(?://(?P<bankref>.*))?$"
)


def _mt940_fields(text: str) -> list[tuple[str, str, int]]:
    fields: list[list] = []
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.rstrip()
        m = re.match(r"^:(\d{2}[A-Z]?):(.*)$", line)
        if m:
            fields.append([m.group(1), m.group(2), line_no, len(raw)])
        elif fields and not re.match(r"^(\{|-\}|-$)", line):
            tag, value, n, last_len = fields[-1]
            # :86: est coupé tous les 65 caractères : une ligne pleine se recolle sans espace.
            sep = "" if last_len >= 65 else ("\n" if tag == "61" else " ")
            fields[-1][1] = f"{value}{sep}{line}"
            fields[-1][3] = len(raw)
    return [(t, v, n) for t, v, n, _ in fields]


def _mt940_balance(value: str) -> tuple[int, dt.date, str] | None:
    m = re.match(r"^([CD])(\d{6})([A-Z]{3})([\d,]+)", value.strip())
    if not m:
        return None
    cents = parse_bank_amount(m.group(4), ",") or 0
    return (-cents if m.group(1) == "D" else cents), dt.datetime.strptime(m.group(2), "%y%m%d").date(), m.group(3)


def _mt940_details(value: str) -> tuple[str, str | None]:
    """Libellé et contrepartie d'un champ :86: (formats /NAME/…/REMI/… et ?20…?32 reconnus, sinon texte libre)."""
    text = value.replace("\n", " ")
    if re.search(r"/(NAME|REMI|TRTP)/", text):
        tags = dict(re.findall(r"/([A-Z]{2,4})/(.*?)(?=/[A-Z]{2,4}/|$)", text))
        name = _clean(tags.get("NAME")).strip("/ ") or None
        remi = _clean(tags.get("REMI", "")).removeprefix("USTD//").strip("/ ")
        return _clean(" ".join(x for x in (name, remi) if x) or text), name
    if re.match(r"^\d{3}\?", text):
        parts = dict(re.findall(r"\?(\d{2})([^?]*)", text))
        purpose = "".join(parts.get(f"{i}", "") for i in [*range(20, 30), *range(60, 64)])
        name = _clean(parts.get("32", "") + parts.get("33", "")) or None
        return _clean(" ".join(x for x in (name, purpose) if x)) or _clean(text), name
    return _clean(text), None


def parse_mt940(raw: bytes) -> Statement:
    text = decode(raw)
    st = Statement(format="mt940")
    pending: BankRecord | None = None
    for tag, value, line in _mt940_fields(text):
        if tag == "25":
            st.account_ref = st.account_ref or value.strip()
        elif tag in ("62F", "62M"):
            balance = _mt940_balance(value)
            if balance:
                st.closing_balance, st.closing_date, st.currency = balance
        elif tag in ("60F", "60M") and st.currency is None:
            balance = _mt940_balance(value)
            if balance:
                st.currency = balance[2]
        elif tag == "61":
            m = MT940_61.match(value.split("\n")[0].strip())
            if not m:
                raise ImportFileError(tr("ligne {line} : ligne :61: illisible", line=line))
            value_date = dt.datetime.strptime(m.group("value"), "%y%m%d").date()
            date = value_date
            if m.group("entry"):
                month, day = int(m.group("entry")[:2]), int(m.group("entry")[2:])
                year = value_date.year
                # Comptabilisée en janvier pour une valeur de décembre (ou l'inverse) : année voisine.
                if month == 1 and value_date.month == 12:
                    year += 1
                elif month == 12 and value_date.month == 1:
                    year -= 1
                try:
                    date = dt.date(year, month, day)
                except ValueError:
                    date = value_date
            cents = parse_bank_amount(m.group("amount"), ",") or 0
            sign = -1 if m.group("mark") in ("D", "RC") else 1
            refs = [_ref((m.group("ref") or "").strip()), _ref((m.group("bankref") or "").strip())]
            pending = BankRecord(line=line, date=date, amount=sign * abs(cents), reference="/".join(r for r in refs if r) or None)
            st.records.append(pending)
        elif tag == "86" and pending is not None:
            pending.label, pending.payee = _mt940_details(value)
            pending = None
    return st


# --- QIF -----------------------------------------------------------------------------------------


def parse_bank_qif(raw: bytes) -> Statement:
    st = Statement(format="qif")
    for r in parse_qif(decode(raw)):
        label = " ".join(x for x in (r.payee, r.label if r.label != r.payee else None) if x)
        st.records.append(BankRecord(line=r.line, date=r.date, amount=r.amount, label=_clean(label), payee=r.payee, number=r.number))
    return st


# --- CSV -----------------------------------------------------------------------------------------

DELIMITERS = (";", ",", "\t", "|")

# En-têtes reconnus (en minuscules, sans accents) : français, anglais, allemand, néerlandais, espagnol.
HEADER_HINTS = {
    "date": ("date operation", "date de l'operation", "date comptable", "date", "datum", "boekdatum", "buchungstag",
             "buchungsdatum", "fecha", "booking date", "transaction date", "posted"),
    "amount": ("montant", "amount", "bedrag", "betrag", "importe", "somme"),
    "debit": ("debit", "soll", "uitgaven", "withdrawal", "paid out", "cargo"),
    "credit": ("credit", "haben", "inkomsten", "deposit", "paid in", "abono"),
    "sign": ("af bij", "af/bij", "debit/credit", "sens", "d/c", "cdtdbtind", "soll/haben"),
    "label": ("libelle", "label", "description", "omschrijving", "mededelingen", "verwendungszweck", "memo",
              "details", "concepto", "narrative", "wording", "intitule", "naam / omschrijving", "naam/omschrijving"),
    "payee": ("tiers", "payee", "beneficiaire", "naam", "name", "begunstigter", "empfanger", "zahlungsempfanger",
              "auftraggeber", "counterparty", "merchant", "commercant", "tegenpartij"),
    "reference": ("reference", "ref", "referentie", "transaction id", "id", "fitid", "numero d'operation", "kenmerk"),
}
DEBIT_VALUES = ("d", "dbit", "debit", "débit", "af", "s", "soll", "-", "dr", "out", "cargo")


def _norm_header(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()).strip()


def _rows(text: str, delimiter: str) -> list[list[str]]:
    return [row for row in csv.reader(io.StringIO(text), delimiter=delimiter) if any(c.strip() for c in row)]


def _guess_delimiter(text: str) -> str:
    sample = "\n".join(text.splitlines()[:40])
    best, best_score = ";", -1
    for d in DELIMITERS:
        widths = Counter(len(r) for r in _rows(sample, d))
        width, count = max(widths.items(), key=lambda kv: (kv[1], kv[0]), default=(0, 0))
        score = count if width >= 3 else 0
        if score > best_score:
            best, best_score = d, score
    return best


def _is_amount(value: str) -> bool:
    if not re.search(r"\d", value or "") or re.search(r"[A-Za-z]{2,}|/", value):
        return False
    try:
        parse_bank_amount(value)
    except ValueError:
        return False
    return True


def _match_header(names: list[str], kind: str, taken: set[int]) -> int | None:
    hints = HEADER_HINTS[kind]
    normalized = [_norm_header(n) for n in names]
    for hint in hints:  # d'abord l'en-tête exact, dans l'ordre de préférence
        for i, n in enumerate(normalized):
            if i not in taken and n == hint:
                return i
    for hint in hints:
        for i, n in enumerate(normalized):
            if i not in taken and len(hint) >= 4 and hint in n:
                return i
    return None


def guess_csv_mapping(text: str, given: dict | None = None) -> tuple[dict, list[list[str]], list[str]]:
    """Correspondance des colonnes : celle donnée, complétée de ce qui se devine ; renvoie aussi lignes et en-têtes.

    Une colonne donnée à None (« aucune ») n'est pas devinée ; un réglage de lecture à None (séparateur, format de
    date, séparateur décimal…) l'est.
    """
    guessed_when_none = ("delimiter", "skip_lines", "header", "date_format", "decimal", "debit_values")
    m = {k: v for k, v in (given or {}).items() if not (v is None and k in guessed_when_none)}
    delimiter = m.get("delimiter") or _guess_delimiter(text)
    m["delimiter"] = delimiter
    rows = _rows(text, delimiter)
    if not rows:
        raise ImportFileError(tr("fichier CSV vide"))
    width = Counter(len(r) for r in rows).most_common(1)[0][0]
    if "skip_lines" not in m:
        # Lignes d'en-tête de la banque (titulaire, compte…) avant le tableau : sautées jusqu'à la première
        # ligne qui a la largeur du tableau.
        m["skip_lines"] = next((i for i, r in enumerate(rows) if len(r) == width), 0)
    body = rows[m["skip_lines"]:]
    if not body:
        raise ImportFileError(tr("fichier CSV vide"))
    first = body[0]
    if "header" not in m:
        m["header"] = not any(guess_date_format([c]) for c in first) and not any(_is_amount(c) for c in first)
    names = [c.strip() for c in first] if m["header"] else [tr("Colonne {n}", n=i + 1) for i in range(len(first))]
    data = body[1:] if m["header"] else body
    sample = data[:50]

    def column(i: int) -> list[str]:
        return [r[i] for r in sample if i < len(r)]

    taken: set[int] = {v for k, v in m.items() if k.endswith("_column") and isinstance(v, int)}
    taken |= set(m.get("label_columns") or [])
    if m["header"]:
        # « sign » avant « debit » / « credit » : une colonne « Débit/Crédit » est un sens, pas un montant.
        for kind in ("date", "amount", "sign", "debit", "credit", "payee", "reference"):
            key = f"{kind}_column"
            if key not in m:
                found = _match_header(names, kind, taken)
                if found is not None:
                    m[key] = found
                    taken.add(found)
        if "label_columns" not in m:
            found = _match_header(names, "label", taken)
            if found is not None:
                m["label_columns"] = [found]
                taken.add(found)
    if "date_column" not in m:
        m["date_column"] = next((i for i in range(width) if i not in taken and guess_date_format(column(i))), None)
        if m["date_column"] is not None:
            taken.add(m["date_column"])
    if "amount_column" not in m and "debit_column" not in m and "credit_column" not in m:
        candidates = [i for i in range(width) if i not in taken and column(i) and all(_is_amount(v) or not v.strip() for v in column(i))]
        if candidates:
            m["amount_column"] = candidates[0]
            taken.add(candidates[0])
    if "label_columns" not in m or m["label_columns"] is None:
        texts = [i for i in range(width) if i not in taken]
        if texts:
            m["label_columns"] = [max(texts, key=lambda i: sum(len(v) for v in column(i)))]
    if m.get("date_column") is not None and not m.get("date_format"):
        m["date_format"] = guess_date_format(column(m["date_column"]))
    if not m.get("decimal"):
        amount_cols = [m.get(k) for k in ("amount_column", "debit_column", "credit_column") if m.get(k) is not None]
        values = [v for i in amount_cols for v in column(i)]
        if any(re.search(r"\d,\d{1,2}\s*-?\)?$", v.strip()) for v in values):
            m["decimal"] = ","
        elif any(re.search(r"\d\.\d{1,2}\s*-?\)?$", v.strip()) for v in values):
            m["decimal"] = "."
        else:
            m["decimal"] = "." if delimiter == "," else ","
    return m, rows, names


def parse_csv(raw: bytes, mapping: dict | None = None) -> Statement:
    text = decode(raw)
    m, rows, names = guess_csv_mapping(text, mapping)
    st = Statement(format="csv")
    body = rows[m["skip_lines"] + (1 if m["header"] else 0):]
    st.csv = {"mapping": m, "columns": names, "sample": body[:5]}
    if m.get("date_column") is None:
        raise CsvMappingError(tr("CSV : colonne de date introuvable, à choisir"), st.csv)
    if m.get("amount_column") is None and m.get("debit_column") is None and m.get("credit_column") is None:
        raise CsvMappingError(tr("CSV : colonne de montant introuvable, à choisir"), st.csv)
    if not m.get("date_format"):
        raise CsvMappingError(tr("CSV : format de date non reconnu, à choisir"), st.csv)
    first_line = m["skip_lines"] + (2 if m["header"] else 1)
    try:
        _csv_records(st, body, m, first_line)
    except CsvMappingError:
        raise
    except ImportFileError as err:
        raise CsvMappingError(str(err), st.csv) from err
    return st


def _csv_records(st: Statement, body: list[list[str]], m: dict, first_line: int) -> None:
    debit_values = {v.casefold() for v in (m.get("debit_values") or DEBIT_VALUES)}

    def cell(row: list[str], key: str) -> str | None:
        i = m.get(key)
        return row[i] if i is not None and i < len(row) else None

    for n, row in enumerate(body):
        line = first_line + n
        date_raw = cell(row, "date_column")
        if not date_raw or not date_raw.strip():
            continue  # ligne de total ou de séparation
        try:
            if m.get("amount_column") is not None:
                amount = parse_bank_amount(cell(row, "amount_column"), m["decimal"])
                if amount is not None and m.get("sign_column") is not None:
                    sign = (cell(row, "sign_column") or "").strip().casefold()
                    amount = -abs(amount) if sign in debit_values else abs(amount)
            else:
                debit = parse_bank_amount(cell(row, "debit_column"), m["decimal"])
                credit = parse_bank_amount(cell(row, "credit_column"), m["decimal"])
                amount = None if debit is None and credit is None else abs(credit or 0) - abs(debit or 0)
        except ValueError as err:
            raise ImportFileError(tr("ligne {line} : montant illisible « {value} »", line=line, value=str(err))) from err
        if amount is None:
            raw = cell(row, "amount_column") if m.get("amount_column") is not None else cell(row, "debit_column") or cell(row, "credit_column")
            raise ImportFileError(tr("ligne {line} : montant illisible « {value} »", line=line, value=(raw or "").strip()))
        label = " ".join(_clean(row[i]) for i in (m.get("label_columns") or []) if i < len(row) and row[i].strip())
        payee = _clean(cell(row, "payee_column")) or None
        st.records.append(
            BankRecord(
                line=line,
                date=_parse_date(date_raw, m["date_format"], line),
                amount=amount,
                label=label or (payee or ""),
                payee=payee,
                reference=_ref(_clean(cell(row, "reference_column")) or None),
            )
        )


# --- Lecture d'un fichier ------------------------------------------------------------------------


def read_statement(raw: bytes, fmt: str | None = None, filename: str | None = None, csv_mapping: dict | None = None) -> Statement:
    fmt = fmt if fmt and fmt != "auto" else detect_format(raw, filename)
    parsers = {"ofx": parse_ofx, "camt053": parse_camt053, "mt940": parse_mt940, "qif": parse_bank_qif}
    st = parse_csv(raw, csv_mapping) if fmt == "csv" else parsers[fmt](raw)
    if not st.records:
        raise ImportFileError(tr("aucune opération trouvée dans le fichier"))
    if len(st.records) > MAX_RECORDS:
        raise ImportFileError(tr("plus de {n} opérations : découper le fichier", n=MAX_RECORDS))
    return st


def assign_import_ids(records: list[BankRecord]) -> list[str]:
    """Identifiant de chaque ligne : référence de la banque, sinon empreinte date|montant|libellé.

    Deux lignes identiques d'un même fichier (deux cafés le même jour) reçoivent un rang (:1, :2) : réimporter
    un relevé qui les contient toutes les deux ne crée rien, et une troisième apparue depuis est bien créée.
    """
    seen: Counter = Counter()
    ids = []
    for r in records:
        if r.reference:
            base = f"r:{r.reference}"[:90]
        else:
            digest = hashlib.sha1(f"{r.date.isoformat()}|{r.amount}|{_ascii_upper(r.label)}".encode()).hexdigest()[:24]
            base = f"h:{digest}"
        seen[base] += 1
        ids.append(base if seen[base] == 1 else f"{base}:{seen[base]}")
    return ids


# --- Suggestions (tiers, rubrique) ---------------------------------------------------------------


class Suggester:
    """Propose tiers et rubrique d'une ligne d'après l'historique du profil (opérations importées et tiers)."""

    def __init__(self, session: Session, profile_id: int):
        self.session = session
        accounts = select(Account.id).where(Account.profile_id == profile_id)
        rows = session.execute(
            select(Transaction.bank_key, Transaction.id, Transaction.payee_id)
            .where(Transaction.account_id.in_(accounts), Transaction.bank_key.is_not(None))
            .order_by(Transaction.date.desc(), Transaction.id.desc())
        ).all()
        self.by_key: dict[str, int] = {}  # clé → opération la plus récente qui la porte
        for key, tx_id, _ in rows:
            self.by_key.setdefault(key, tx_id)
        # Index mot → clés qui le contiennent : seules les clés partageant un mot sont comparées.
        self.by_word: dict[str, set[str]] = defaultdict(set)
        for key in self.by_key:
            for word in key.split():
                self.by_word[word].add(key)
        self.payees = [p for p in session.scalars(select(Payee).where(Payee.profile_id == profile_id)) if p.active]
        self.payee_by_name = {_ascii_upper(p.name).strip(): p for p in self.payees}
        self.payee_keys = sorted(
            ((label_tokens(p.name), p) for p in self.payees),
            key=lambda kp: -sum(len(w) for w in kp[0]),
        )
        self._category_cache: dict[int, int | None] = {}

    def _payee_category(self, payee: Payee) -> int | None:
        if payee.id not in self._category_cache:
            tx = self.session.scalar(
                select(Transaction)
                .where(Transaction.payee_id == payee.id)
                .order_by(Transaction.date.desc(), Transaction.id.desc())
                .limit(1)
            )
            category = tx.splits[0].category_id if tx is not None and len(tx.splits) == 1 else None
            self._category_cache[payee.id] = category or payee.default_category_id
        return self._category_cache[payee.id]

    def _from_tx(self, tx_id: int, source: str) -> dict:
        tx = self.session.get(Transaction, tx_id)
        payee = self.session.get(Payee, tx.payee_id) if tx.payee_id else None
        category = tx.splits[0].category_id if len(tx.splits) == 1 else None
        return {
            "payee_id": payee.id if payee else None,
            "payee_name": payee.name if payee else None,
            "category_id": category,
            "source": source,
            "transaction_id": tx.id,
        }

    def _from_payee(self, payee: Payee, source: str) -> dict:
        return {"payee_id": payee.id, "payee_name": payee.name, "category_id": self._payee_category(payee), "source": source}

    def suggest(self, record: BankRecord) -> dict:
        key = label_key(record.label)
        if key and key in self.by_key:
            return self._from_tx(self.by_key[key], "label")
        if record.payee:
            payee = self.payee_by_name.get(_ascii_upper(record.payee).strip())
            if payee is not None:
                return self._from_payee(payee, "payee")
        if key:
            best, best_score = None, 0.0
            others = set().union(*(self.by_word.get(w, set()) for w in key.split()))
            for other in sorted(others):
                score = key_similarity(key, other)
                tx_id = self.by_key[other]
                if score > best_score:
                    best, best_score = tx_id, score
            if best is not None and best_score >= SIMILAR:
                return self._from_tx(best, "similar")
        words = label_tokens(f"{record.payee or ''} {record.label}")
        for tokens, payee in self.payee_keys:
            n = len(tokens)
            if n and sum(len(w) for w in tokens) >= 3 and any(words[i : i + n] == tokens for i in range(len(words) - n + 1)):
                return self._from_payee(payee, "payee")
        if record.payee:
            return {"payee_id": None, "payee_name": record.payee[:100], "category_id": None, "source": "file"}
        return {"payee_id": None, "payee_name": None, "category_id": None, "source": None}


# --- Aperçu et import ----------------------------------------------------------------------------


def _manual_candidates(session: Session, account_id: int, start: dt.date, end: dt.date) -> list[Transaction]:
    """Opérations du compte saisies à la main (jamais rapprochées d'une ligne de relevé) sur la période."""
    return list(
        session.scalars(
            select(Transaction)
            .where(
                Transaction.account_id == account_id,
                Transaction.import_id.is_(None),
                Transaction.date >= start,
                Transaction.date <= end,
            )
            .order_by(Transaction.date, Transaction.id)
        )
    )


def _tx_summary(session: Session, tx: Transaction, record: BankRecord) -> dict:
    payee = session.get(Payee, tx.payee_id) if tx.payee_id else None
    return {
        "transaction_id": tx.id,
        "date": tx.date,
        "amount": from_cents(tx.amount),
        "label": tx.label,
        "payee_id": tx.payee_id,
        "payee_name": payee.name if payee else None,
        "category_id": tx.splits[0].category_id if len(tx.splits) == 1 else None,
        "split": len(tx.splits) > 1,
        "state": tx.state,
        "day_gap": abs((tx.date - record.date).days),
    }


def preview(session: Session, account: Account, st: Statement, match_days: int) -> dict:
    ids = assign_import_ids(st.records)
    # Lignes déjà importées dans ce compte (même identifiant) : l'opération correspondante est renvoyée dans `match`.
    already = {
        tx.import_id: tx
        for tx in session.scalars(select(Transaction).where(Transaction.account_id == account.id, Transaction.import_id.in_(ids)))
    }
    existing = set(already)
    suggester = Suggester(session, account.profile_id)
    fresh = [i for i, import_id in enumerate(ids) if import_id not in existing]
    # Doublons probables : la même opération déjà importée depuis un AUTRE fichier (OFX puis QIF ou CSV du même
    # relevé : identifiants différents, la référence de la banque n'étant pas dans tous les formats). Même montant,
    # date à ± match_days jours, opération importée que ce fichier ne reconnaît pas déjà ; plus petit écart de
    # dates d'abord (même clé de libellé à égalité), chacune une seule fois. Ignorées par défaut, créables quand même.
    likely: dict[int, Transaction] = {}
    if fresh:
        start = min(st.records[i].date for i in fresh) - dt.timedelta(days=match_days)
        end = max(st.records[i].date for i in fresh) + dt.timedelta(days=match_days)
        conditions = [
            Transaction.account_id == account.id,
            Transaction.import_id.is_not(None),
            Transaction.date >= start,
            Transaction.date <= end,
        ]
        if existing:
            conditions.append(Transaction.import_id.not_in(existing))  # celles que ce fichier reconnaît déjà
        imported = session.scalars(select(Transaction).where(*conditions)).all()
        by_amount_imported: dict[int, list[Transaction]] = defaultdict(list)
        for tx in imported:
            by_amount_imported[tx.amount].append(tx)
        pairs = []
        for i in fresh:
            r = st.records[i]
            key = label_key(r.label)
            for tx in by_amount_imported.get(r.amount, []):
                gap = abs((tx.date - r.date).days)
                if gap <= match_days:
                    pairs.append((gap, int(key != tx.bank_key), r.date, i, tx.id, tx))
        taken: set[int] = set()
        for _, _, _, i, tx_id, tx in sorted(pairs, key=lambda p: p[:5]):
            if i not in likely and tx_id not in taken:
                likely[i] = tx
                taken.add(tx_id)
        fresh = [i for i in fresh if i not in likely]
    # Rapprochement avec la saisie manuelle : plus petit écart de dates d'abord, chaque opération une seule fois.
    matches: dict[int, Transaction] = {}
    alternatives: dict[int, list[Transaction]] = defaultdict(list)
    if fresh:
        start = min(st.records[i].date for i in fresh) - dt.timedelta(days=match_days)
        end = max(st.records[i].date for i in fresh) + dt.timedelta(days=match_days)
        by_amount: dict[int, list[Transaction]] = defaultdict(list)
        for tx in _manual_candidates(session, account.id, start, end):
            by_amount[tx.amount].append(tx)
        pairs = []
        for i in fresh:
            r = st.records[i]
            for tx in by_amount.get(r.amount, []):
                gap = abs((tx.date - r.date).days)
                if gap <= match_days:
                    pairs.append((gap, r.date, i, tx.id, tx))
                    alternatives[i].append(tx)
        used: set[int] = set()
        for _, _, i, tx_id, tx in sorted(pairs, key=lambda p: p[:4]):
            if i not in matches and tx_id not in used:
                matches[i] = tx
                used.add(tx_id)
    items = []
    counts = Counter()
    for i, (r, import_id) in enumerate(zip(st.records, ids, strict=True)):
        if import_id in existing or i in likely:
            status = "duplicate"
        elif i in matches:
            status = "match"
        else:
            status = "new"
        counts[status] += 1
        items.append(
            {
                "index": i,
                "line": r.line,
                "date": r.date,
                "amount": from_cents(r.amount),
                "label": r.label,
                "payee": r.payee,
                "reference": r.reference,
                "import_id": import_id,
                "status": status,
                "match": (
                    _tx_summary(session, matches[i], r) if i in matches
                    else _tx_summary(session, likely[i], r) if i in likely
                    else _tx_summary(session, already[import_id], r) if import_id in already
                    else None
                ),
                "probable": i in likely,  # déjà importée depuis un autre fichier (sinon : même ligne, même identifiant)
                "candidates": [_tx_summary(session, tx, r) for tx in alternatives.get(i, [])] if status != "duplicate" else [],
                "suggestion": suggester.suggest(r) if status == "new" else None,
            }
        )
    warnings = list(st.warnings)
    if st.currency and st.currency.upper() != account.currency.upper():
        warnings.append(
            tr("relevé en {currency}, compte en {account_currency} : aucune conversion n'est faite",
               currency=st.currency.upper(), account_currency=account.currency)
        )
    return {
        "format": st.format,
        "account_id": account.id,
        "currency": st.currency,
        "account_ref": st.account_ref,
        "match_days": match_days,
        "first_date": min(r.date for r in st.records),
        "last_date": max(r.date for r in st.records),
        "counts": {
            "total": len(items), "new": counts["new"], "match": counts["match"], "duplicate": counts["duplicate"], "probable": len(likely),
        },
        "statement_balance": _balance_check(session, account, st, items),
        "items": items,
        "unmatched": _unmatched(session, account, st, [*already.values(), *likely.values(), *matches.values()]),
        "warnings": warnings,
        "csv": st.csv,
    }


def _unmatched(session: Session, account: Account, st: Statement, linked: list[Transaction]) -> list[dict]:
    """Opérations du compte sur la période du relevé (première à dernière date) qu'aucune ligne ne reconnaît.

    Le sens inverse de l'aperçu : quand toutes les lignes du fichier sont dans le compte mais que le solde ne colle
    pas, l'écart est ici (doublon saisi à la main, opération pointée trop tôt, montant mal saisi). Calculé d'après la
    proposition par défaut ; choisir une autre opération pour une ligne déplace l'écart, la carte en tient compte.
    """
    ids = {tx.id for tx in linked}
    start = min(r.date for r in st.records)
    end = max(r.date for r in st.records)
    rows = session.scalars(
        select(Transaction)
        .where(Transaction.account_id == account.id, Transaction.date >= start, Transaction.date <= end)
        .order_by(Transaction.date, Transaction.id)
    )
    out = []
    for tx in rows:
        if tx.id in ids:
            continue
        payee = session.get(Payee, tx.payee_id) if tx.payee_id else None
        out.append(
            {
                "transaction_id": tx.id,
                "date": tx.date,
                "amount": from_cents(tx.amount),
                "label": tx.label,
                "payee_name": payee.name if payee else None,
                "state": tx.state,
                "imported": tx.import_id is not None,  # venue d'un autre relevé (sinon : saisie à la main)
            }
        )
    return out


def _balance_check(session: Session, account: Account, st: Statement, items: list[dict]) -> dict | None:
    """Solde de fin du relevé comparé au solde pointé que le compte aura à cette date si tout est importé tel que proposé."""
    if st.closing_balance is None or st.closing_date is None:
        return None
    pointed = account_balances(session, account, st.closing_date)["pointed"]
    added = 0
    for item, r in zip(items, st.records, strict=True):
        if r.date > st.closing_date:
            continue
        if item["status"] == "new":
            added += r.amount
        elif item["status"] == "match" and item["match"]["state"] == TxState.NONE and item["match"]["date"] <= st.closing_date:
            added += r.amount
    after = pointed + from_cents(added)
    statement = from_cents(st.closing_balance)
    return {"date": st.closing_date, "statement": statement, "pointed_after_import": after, "difference": statement - after}


@dataclass
class Decision:
    index: int
    action: str  # create | match | skip
    transaction_id: int | None = None
    payee_id: int | None = None
    payee_name: str | None = None
    category_id: int | None = None
    label: str | None = None
    payee_set: bool = False  # tiers fourni par l'appelant (même vide), sinon celui de la suggestion
    category_set: bool = False


def apply(
    session: Session,
    account: Account,
    st: Statement,
    match_days: int,
    decisions: dict[int, Decision],
    *,
    filename: str | None,
    state: int,
    payee_resolver,
) -> ImportBatch:
    """Écrit l'import (flush, sans commit) : `decisions` par index de ligne, la proposition de l'aperçu sinon."""
    plan = preview(session, account, st, match_days)
    batch = ImportBatch(
        account_id=account.id,
        format=st.format,
        filename=(filename or None) and filename[:255],
        first_date=plan["first_date"],
        last_date=plan["last_date"],
    )
    session.add(batch)
    session.flush()
    undo = []
    used: set[int] = set()
    for item, r in zip(plan["items"], st.records, strict=True):
        i = item["index"]
        d = decisions.get(i)
        action = d.action if d else {"duplicate": "skip", "match": "match", "new": "create"}[item["status"]]
        if item["status"] == "duplicate" and action != "skip" and not (item["probable"] and action == "create"):
            action = "skip"  # même ligne déjà importée : jamais deux fois ; un doublon probable peut être créé quand même
        if action == "skip":
            batch.skipped_count += 1
            continue
        key = label_key(r.label)
        if action == "match":
            tx_id = (d.transaction_id if d and d.transaction_id else None) or (item["match"] or {}).get("transaction_id")
            tx = session.get(Transaction, tx_id) if tx_id else None
            if tx is None or tx.account_id != account.id or tx.import_id is not None or tx.amount != r.amount or tx.id in used:
                raise ImportFileError(
                    tr("ligne {line} : l'opération {id} ne peut pas être rapprochée de cette ligne (autre compte, autre "
                       "montant ou déjà rapprochée)", line=r.line, id=tx_id or "?")
                )
            used.add(tx.id)
            undo.append({"id": tx.id, "state": tx.state})
            tx.bank_label = r.label[:500] or None
            tx.bank_key = key
            tx.import_id = item["import_id"]
            tx.import_batch_id = batch.id
            if tx.state == TxState.NONE:
                tx.state = TxState.POINTED
            batch.matched_count += 1
            continue
        suggestion = item["suggestion"] or {}
        if d and d.payee_set:
            payee_id = d.payee_id if d.payee_id is not None else payee_resolver(d.payee_name)
        else:
            payee_id = suggestion.get("payee_id") or payee_resolver(suggestion.get("payee_name"))
        category_id = d.category_id if d and d.category_set else suggestion.get("category_id")
        label = (d.label if d and d.label is not None else r.label)[:500] or None
        session.add(
            Transaction(
                account_id=account.id,
                date=r.date,
                amount=r.amount,
                payee_id=payee_id,
                number=(r.number or None) and r.number[:30],
                label=label,
                state=state,
                bank_label=r.label[:500] or None,
                bank_key=key,
                import_id=item["import_id"],
                import_batch_id=batch.id,
                splits=[Split(amount=r.amount, category_id=category_id, position=0)],
            )
        )
        batch.created_count += 1
    batch.undo = json.dumps(undo)
    session.flush()
    return batch


def undo_batch(session: Session, batch: ImportBatch) -> dict:
    """Annule un lot : opérations créées supprimées, opérations rapprochées remises dans leur état d'avant."""
    restored = {u["id"]: u["state"] for u in json.loads(batch.undo or "[]")}
    txs = list(session.scalars(select(Transaction).where(Transaction.import_batch_id == batch.id)))
    created = [t for t in txs if t.id not in restored]
    locked = [t for t in created if t.state == TxState.RECONCILED or t.transfer_peer_id is not None]
    if locked:
        raise ImportFileError(
            tr("{n} opération(s) de cet import ont été rapprochées ou liées à un virement depuis : les dé-rapprocher "
               "ou les supprimer d'abord", n=len(locked))
        )
    for t in txs:
        if t.id in restored:
            t.bank_label = t.bank_key = t.import_id = None
            t.import_batch_id = None
            if t.state != TxState.RECONCILED:
                t.state = restored[t.id]
    for t in created:
        session.delete(t)
    session.flush()
    session.delete(batch)
    return {"deleted": len(created), "restored": len(restored)}
