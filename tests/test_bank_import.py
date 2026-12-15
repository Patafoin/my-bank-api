"""Import de relevés bancaires (décision 030) et ajustement de solde. Données fictives."""

import base64
import datetime as dt

import pytest

from my_bank_api.bank_import import (
    assign_import_ids,
    detect_format,
    key_similarity,
    label_key,
    parse_bank_amount,
    read_statement,
)
from my_bank_api.ms_import import ImportFileError

API = "/api/v1"


def b64(text: str, encoding: str = "utf-8") -> str:
    return base64.b64encode(text.encode(encoding)).decode()


# --- Montants, clés, formats ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "decimal", "cents"),
    [
        ("12,50", None, 1250),
        ("-12,50", None, -1250),
        ("12,50-", None, -1250),
        ("(12.50)", None, -1250),
        ("1 234,56 €", None, 123456),
        ("1.234,56", None, 123456),
        ("1,234.56", None, 123456),
        ("1,234", None, 123400),
        ("1.500", None, 150000),
        ("+3", None, 300),
        ("1.234", ",", 123400),
        ("0,5", None, 50),
        ("", None, None),
        ("  ", None, None),
    ],
)
def test_parse_bank_amount(raw, decimal, cents):
    assert parse_bank_amount(raw, decimal) == cents


def test_parse_bank_amount_rejects_three_decimals():
    with pytest.raises(ValueError):
        parse_bank_amount("1,2345", ",")


def test_label_key_drops_numbers_and_bank_words():
    a = label_key("PRLV SEPA ENERGIE PLUS FAC 12345 DU 03/11")
    b = label_key("PRLV SEPA ENERGIE PLUS FAC 98765 DU 03/12")
    assert a == b == "ENERGIE PLUS"
    assert label_key("CB SUPERMARCHE DU COIN 12/03 CARTE X1234") == "SUPERMARCHE COIN"
    assert label_key("Café « Léon » n°12") == "CAFE LEON"
    assert label_key("CB 1234 12/03") is None
    assert label_key("PAYPAL *STREAMINGCO") == "STREAMINGCO"


def test_key_similarity():
    assert key_similarity("ENERGIE PLUS", "ENERGIE PLUS") == 1
    assert key_similarity("HYPERMARCHE NORD LYON", "HYPERMARCHE PARIS") >= 0.75  # même enseigne en premier mot
    assert key_similarity("BOULANGERIE MARTIN", "PHARMACIE MARTIN") < 0.75
    assert key_similarity("", "X") == 0


def test_detect_format():
    assert detect_format(b"OFXHEADER:100\nDATA:OFXSGML\n<OFX>") == "ofx"
    assert detect_format(b'<?xml version="1.0"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08">') == "camt053"
    assert detect_format(b"!Type:Bank\nD01/01/2026\n") == "qif"
    assert detect_format(b":20:STARTUMS\n:25:NL00BANK0123456789\n:28C:1\n:60F:C260101EUR100,00\n:61:") == "mt940"
    assert detect_format(b"Date;Libelle;Montant\n") == "csv"
    assert detect_format(b"whatever", "releve.sta") == "mt940"


def test_import_ids_are_stable_and_rank_identical_lines():
    st = read_statement(b"Date;Libelle;Montant\n01/12/2026;CAFE;-2,00\n01/12/2026;CAFE;-2,00\n02/12/2026;CAFE;-2,00\n")
    ids = assign_import_ids(st.records)
    assert ids[0] != ids[1] and ids[1] == f"{ids[0]}:2" and ids[2] != ids[0]
    assert assign_import_ids(st.records) == ids


# --- Lecteurs ------------------------------------------------------------------------------------

CSV_FR = """Compte courant;FR76 0000 0000 0000
Solde au 05/12/2026;1 000,00

Date opération;Date valeur;Libellé;Débit euros;Crédit euros
01/12/2026;01/12/2026;CB SUPERMARCHE DU COIN 30/11;45,20;
02/12/2026;02/12/2026;VIR SEPA EMPLOYEUR SALAIRE;;2 100,00
03/12/2026;03/12/2026;PRLV SEPA ENERGIE PLUS FAC 12345;-80,00;
"""

CSV_NL = """"Datum","Naam / Omschrijving","Rekening","Tegenrekening","Code","Af Bij","Bedrag (EUR)","Mutatiesoort","Mededelingen"
"20261201","Bakkerij Voorbeeld","NL00BANK0123456789","","BA","Af","4,50","Betaalautomaat","Pasvolgnr: 001 01-12-2026"
"20261202","Werkgever BV","NL00BANK0123456789","NL11BANK9876543210","OV","Bij","1500,00","Overschrijving","Salaris december"
"""


def test_csv_french_bank_with_preamble_and_debit_credit_columns():
    st = read_statement(CSV_FR.encode("cp1252"))
    m = st.csv["mapping"]
    assert (m["delimiter"], m["skip_lines"], m["header"]) == (";", 2, True)
    assert (m["date_column"], m["debit_column"], m["credit_column"], m["label_columns"]) == (0, 3, 4, [2])
    assert m["date_format"] == "%d/%m/%Y" and m["decimal"] == ","
    assert [(r.date, r.amount) for r in st.records] == [
        (dt.date(2026, 12, 1), -4520),
        (dt.date(2026, 12, 2), 210000),
        (dt.date(2026, 12, 3), -8000),  # débit déjà négatif : reste un débit
    ]
    assert st.records[0].label == "CB SUPERMARCHE DU COIN 30/11"
    assert st.csv["columns"][2] == "Libellé"


def test_csv_dutch_bank_with_sign_column():
    st = read_statement(CSV_NL.encode())
    m = st.csv["mapping"]
    assert (m["delimiter"], m["date_format"], m["sign_column"], m["amount_column"]) == (",", "%Y%m%d", 5, 6)
    assert [r.amount for r in st.records] == [-450, 150000]
    assert st.records[0].payee == "Bakkerij Voorbeeld"
    assert "Pasvolgnr" in st.records[0].label


def test_csv_explicit_mapping_without_header():
    raw = b"2026-12-01|Shop|-10.00|ID1\n2026-12-02|Shop|-11.00|ID2\n"
    st = read_statement(raw, "csv", csv_mapping={"date_column": 0, "amount_column": 2, "label_columns": [1], "reference_column": 3})
    assert st.csv["mapping"]["delimiter"] == "|" and st.csv["mapping"]["header"] is False
    assert [(r.amount, r.reference) for r in st.records] == [(-1000, "ID1"), (-1100, "ID2")]


def test_csv_without_amount_column_asks_for_mapping():
    with pytest.raises(ImportFileError, match="montant"):
        read_statement(b"Date;Libelle;Note\n01/12/2026;Shop;rien\n")


OFX = """OFXHEADER:100
DATA:OFXSGML
VERSION:102

<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><CURDEF>EUR
<BANKACCTFROM><BANKID>00000<ACCTID>0123456789<ACCTTYPE>CHECKING</BANKACCTFROM>
<BANKTRANLIST><DTSTART>20261201<DTEND>20261205
<STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261201120000<TRNAMT>-45.20<FITID>F001<NAME>SUPERMARCHE DU COIN<MEMO>CB 30/11
</STMTTRN>
<STMTTRN><TRNTYPE>CHECK<DTPOSTED>20261203<TRNAMT>-120.00<FITID>F002<CHECKNUM>0001234<NAME>CHEQUE 1234
</STMTTRN>
</BANKTRANLIST><LEDGERBAL><BALAMT>834.80<DTASOF>20261205</LEDGERBAL>
</STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>
"""


def test_ofx_sgml():
    st = read_statement(OFX.encode(), filename="releve.ofx")
    assert st.format == "ofx" and st.currency == "EUR" and st.account_ref == "0123456789"
    assert (st.closing_balance, st.closing_date) == (83480, dt.date(2026, 12, 5))
    first, second = st.records
    assert (first.date, first.amount, first.reference, first.payee) == (dt.date(2026, 12, 1), -4520, "F001", "SUPERMARCHE DU COIN")
    assert first.label == "SUPERMARCHE DU COIN CB 30/11"
    assert (second.number, second.amount) == ("0001234", -12000)


CAMT = """<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.08">
 <BkToCstmrStmt><Stmt>
  <Acct><Id><IBAN>NL00BANK0123456789</IBAN></Id><Ccy>EUR</Ccy></Acct>
  <Bal><Tp><CdOrPrtry><Cd>OPBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">100.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-11-30</Dt></Dt></Bal>
  <Bal><Tp><CdOrPrtry><Cd>CLBD</Cd></CdOrPrtry></Tp><Amt Ccy="EUR">1595.50</Amt><CdtDbtInd>CRDT</CdtDbtInd><Dt><Dt>2026-12-02</Dt></Dt></Bal>
  <Ntry>
   <Amt Ccy="EUR">4.50</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts><Cd>BOOK</Cd></Sts>
   <BookgDt><Dt>2026-12-01</Dt></BookgDt><ValDt><Dt>2026-12-01</Dt></ValDt><AcctSvcrRef>REF-001</AcctSvcrRef>
   <NtryDtls><TxDtls><RltdPties><Cdtr><Pty><Nm>Bakkerij Voorbeeld</Nm></Pty></Cdtr></RltdPties>
    <RmtInf><Ustrd>Betaling pas 001</Ustrd></RmtInf></TxDtls></NtryDtls>
  </Ntry>
  <Ntry>
   <Amt Ccy="EUR">1500.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><Sts><Cd>BOOK</Cd></Sts>
   <BookgDt><DtTm>2026-12-02T09:00:00</DtTm></BookgDt><AcctSvcrRef>NOTPROVIDED</AcctSvcrRef>
   <NtryDtls><TxDtls><Refs><EndToEndId>E2E-42</EndToEndId></Refs>
    <RltdPties><Dbtr><Pty><Nm>Werkgever BV</Nm></Pty></Dbtr></RltdPties>
    <RmtInf><Ustrd>Salaris</Ustrd><Ustrd>december</Ustrd></RmtInf></TxDtls></NtryDtls>
  </Ntry>
  <Ntry>
   <Amt Ccy="EUR">9.99</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts><Cd>PDNG</Cd></Sts><BookgDt><Dt>2026-12-03</Dt></BookgDt>
  </Ntry>
 </Stmt></BkToCstmrStmt>
</Document>
"""


def test_camt053():
    st = read_statement(CAMT.encode())
    assert st.format == "camt053" and st.account_ref == "NL00BANK0123456789" and st.currency == "EUR"
    assert (st.closing_balance, st.closing_date) == (159550, dt.date(2026, 12, 2))
    assert len(st.records) == 2  # l'opération en attente (PDNG) n'est pas lue
    bakery, salary = st.records
    assert (bakery.amount, bakery.reference, bakery.payee) == (-450, "REF-001", "Bakkerij Voorbeeld")
    assert bakery.label == "Bakkerij Voorbeeld Betaling pas 001"
    assert (salary.date, salary.amount, salary.reference) == (dt.date(2026, 12, 2), 150000, "E2E-42")
    assert salary.label == "Werkgever BV Salaris december"


def test_camt053_rejects_entities():
    evil = '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><Document><BkToCstmrStmt/></Document>'
    with pytest.raises(ImportFileError, match="DTD"):
        read_statement(evil.encode())


@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be"])
def test_camt053_rejects_entities_in_utf16(encoding):
    # UTF-16 (avec BOM, lu par ElementTree) : la DTD n'apparaît pas dans le texte décodé, le parseur la voit.
    evil = '\ufeff<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE x [<!ENTITY a "aaaa">]><Document><BkToCstmrStmt/></Document>'
    with pytest.raises(ImportFileError, match="DTD"):
        read_statement(evil.encode(encoding), fmt="camt053")


MT940 = """{1:F01BANKNL2AXXXX0000000000}{2:I940BANKNL2AXXXXN}{4:
:20:STARTUMS
:25:NL00BANK0123456789
:28C:00001
:60F:C261130EUR100,00
:61:2612011201D4,50NMSCNONREF//BANKREF1
:86:/TRTP/SEPA OVERBOEKING/IBAN/NL11BANK9876543210/BIC/BANKNL2A/NAME/Bakkerij Voorbeeld/REMI/USTD//Betaling pas 001/
:61:2612310102C1500,00NTRFEIGEN/REF
:86:166?00GUTSCHRIFT?20Gehalt Dezember?21Danke?32ARBEITGEBER GMBH
:61:261203RD20,00NMSCNONREF
:86:Terugboeking incasso
:62F:C261203EUR1615,50
-}
"""


def test_mt940():
    st = read_statement(MT940.encode())
    assert st.format == "mt940" and st.account_ref == "NL00BANK0123456789" and st.currency == "EUR"
    assert (st.closing_balance, st.closing_date) == (161550, dt.date(2026, 12, 3))
    bakery, salary, reversal = st.records
    assert (bakery.date, bakery.amount, bakery.payee, bakery.reference) == (dt.date(2026, 12, 1), -450, "Bakkerij Voorbeeld", "BANKREF1")
    assert bakery.label == "Bakkerij Voorbeeld Betaling pas 001"
    # valeur le 31/12, comptabilisée le 02/01 : année suivante
    assert (salary.date, salary.amount, salary.payee, salary.reference) == (dt.date(2027, 1, 2), 150000, "ARBEITGEBER GMBH", "EIGEN/REF")
    assert salary.label == "ARBEITGEBER GMBH Gehalt DezemberDanke"
    assert (reversal.amount, reversal.label, reversal.reference) == (2000, "Terugboeking incasso", None)  # RD : crédit


def test_qif():
    st = read_statement(b"!Type:Bank\nD01/12/2026\nT-12,00\nPBOULANGERIE\nMpain\n^\n")
    assert st.format == "qif" and [(r.amount, r.label, r.payee) for r in st.records] == [(-1200, "BOULANGERIE pain", "BOULANGERIE")]


# --- API : aperçu, import, ré-import, rapprochement -----------------------------------------------


def preview(client, account_id, text, **kw):
    r = client.post(f"{API}/import/bank/preview", json={"account_id": account_id, "content_base64": b64(text), **kw})
    assert r.status_code == 200, r.text
    return r.json()


def apply(client, account_id, text, **kw):
    r = client.post(f"{API}/import/bank", json={"account_id": account_id, "content_base64": b64(text), **kw})
    assert r.status_code == 200, r.text
    return r.json()


STATEMENT = """Date;Libellé;Montant;Référence
01/12/2026;CB SUPERMARCHE DU COIN 30/11;-45,20;
02/12/2026;VIR SEPA EMPLOYEUR SALAIRE;2100,00;
03/12/2026;PRLV SEPA ENERGIE PLUS FAC 12345;-80,00;
"""


def test_preview_classifies_new_match_and_duplicate(client, make):
    account = make.account()
    manual = make.tx(account["id"], "-80.00", date="2026-11-28", label="Électricité")  # saisie à la main, 5 jours avant
    make.tx(account["id"], "-45.20", date="2026-10-01")  # même montant, trop loin
    p = preview(client, account["id"], STATEMENT)
    assert p["format"] == "csv" and p["match_days"] == 7
    assert [i["status"] for i in p["items"]] == ["new", "new", "match"]
    assert p["items"][2]["match"]["transaction_id"] == manual["id"] and p["items"][2]["match"]["day_gap"] == 5
    assert p["items"][2]["match"]["label"] == "Électricité" and p["items"][2]["match"]["category_id"] is None and not p["items"][2]["match"]["split"]
    assert p["counts"] == {"total": 3, "new": 2, "match": 1, "duplicate": 0, "probable": 0}
    # écart réglé à 3 jours : plus de rapprochement possible
    assert [i["status"] for i in preview(client, account["id"], STATEMENT, match_days=3)["items"]] == ["new", "new", "new"]
    r = client.patch(f"{API}/import/settings", json={"match_days": 3})
    assert r.json() == {"match_days": 3}
    assert preview(client, account["id"], STATEMENT)["items"][2]["status"] == "new"


def test_preview_lists_account_transactions_missing_from_the_statement(client, make):
    """Le sens inverse : tout le relevé est dans le compte, mais le compte a des opérations que la banque n'a pas."""
    account = make.account()
    manual = make.tx(account["id"], "-80.00", date="2026-12-03", label="Électricité")  # reconnue
    twin = make.tx(account["id"], "-80.00", date="2026-12-03", label="Électricité (doublon)")  # doublon saisi à la main
    early = make.tx(account["id"], "-12.00", date="2026-12-02", label="Pointée trop tôt", state=1)
    make.tx(account["id"], "-30.00", date="2026-11-30")  # avant la 1re ligne du relevé : hors période
    make.tx(account["id"], "-30.00", date="2026-12-04")  # après la dernière : hors période
    p = preview(client, account["id"], STATEMENT)
    assert p["items"][2]["match"]["transaction_id"] == manual["id"]
    unmatched = p["unmatched"]
    assert [u["transaction_id"] for u in unmatched] == [early["id"], twin["id"]]
    assert unmatched[0] == {
        "transaction_id": early["id"], "date": "2026-12-02", "amount": "-12.00", "label": "Pointée trop tôt",
        "payee_name": None, "state": 1, "imported": False,
    }
    # après l'import, les opérations créées depuis le relevé sont reconnues : il ne reste que les deux mêmes
    apply(client, account["id"], STATEMENT)
    assert [u["transaction_id"] for u in preview(client, account["id"], STATEMENT)["unmatched"]] == [early["id"], twin["id"]]


def test_apply_then_reimport_creates_nothing(client, make):
    account = make.account()
    manual = make.tx(account["id"], "-80.00", date="2026-12-01", label="Électricité")
    result = apply(client, account["id"], STATEMENT, filename="dec.csv")
    assert (result["created"], result["matched"], result["skipped"]) == (2, 1, 0)
    assert result["balances"]["pointed"] == "1974.80"  # tout vient de la banque : pointé
    tx = client.get(f"{API}/transactions/{manual['id']}").json()
    assert tx["state"] == 1 and tx["label"] == "Électricité" and tx["bank_label"] == "PRLV SEPA ENERGIE PLUS FAC 12345"
    assert tx["import_batch_id"] == result["id"]
    items = client.get(f"{API}/transactions", params={"account_id": account["id"]}).json()["items"]
    assert len(items) == 3
    # relevé suivant qui chevauche : seules les nouvelles lignes sont créées
    longer = STATEMENT + "04/12/2026;CB BOULANGERIE 03/12;-3,10;\n"
    p = preview(client, account["id"], longer)
    assert [i["status"] for i in p["items"]] == ["duplicate", "duplicate", "duplicate", "new"]
    dup = p["items"][2]  # doublon exact : l'opération déjà importée est donnée (ici la saisie manuelle complétée)
    assert not dup["probable"] and dup["match"]["transaction_id"] == manual["id"] and dup["match"]["label"] == "Électricité"
    again = apply(client, account["id"], longer)
    assert (again["created"], again["matched"], again["skipped"]) == (1, 0, 3)
    assert client.get(f"{API}/transactions", params={"account_id": account["id"]}).json()["total"] == 4
    # recherche dans le libellé de la banque
    found = client.get(f"{API}/transactions", params={"q": "ENERGIE"}).json()["items"]
    assert [t["id"] for t in found] == [manual["id"]]


def test_decisions_override_the_proposal(client, make):
    account = make.account()
    manual = make.tx(account["id"], "-80.00", date="2026-12-03")
    food = make.category("Alimentation")
    decisions = [
        {"index": 0, "action": "create", "payee_name": "Supermarché", "category_id": food["id"], "label": "Courses"},
        {"index": 1, "action": "skip"},
        {"index": 2, "action": "create"},  # pas la même opération que la saisie manuelle
    ]
    result = apply(client, account["id"], STATEMENT, decisions=decisions, state=0)
    assert (result["created"], result["matched"], result["skipped"]) == (2, 0, 1)
    txs = client.get(f"{API}/transactions", params={"account_id": account["id"], "order": "asc"}).json()["items"]
    courses = next(t for t in txs if t["label"] == "Courses")
    assert courses["state"] == 0 and courses["splits"][0]["category_id"] == food["id"]
    payee = client.get(f"{API}/payees/{courses['payee_id']}").json()
    assert payee["name"] == "Supermarché"
    assert client.get(f"{API}/transactions/{manual['id']}").json()["bank_label"] is None


def test_match_with_another_candidate_and_invalid_match(client, make):
    account = make.account()
    first = make.tx(account["id"], "-80.00", date="2026-12-03")
    second = make.tx(account["id"], "-80.00", date="2026-12-06")
    p = preview(client, account["id"], STATEMENT)
    assert p["items"][2]["match"]["transaction_id"] == first["id"]
    assert {c["transaction_id"] for c in p["items"][2]["candidates"]} == {first["id"], second["id"]}
    apply(client, account["id"], STATEMENT, decisions=[{"index": 2, "action": "match", "transaction_id": second["id"]}])
    assert client.get(f"{API}/transactions/{second['id']}").json()["import_batch_id"] is not None
    assert client.get(f"{API}/transactions/{first['id']}").json()["import_batch_id"] is None
    other = make.account("Livret")
    wrong = make.tx(other["id"], "-80.00", date="2026-12-25")
    lone = "Date;Libellé;Montant\n25/12/2026;PRLV AUTRE;-80,00\n"  # loin des -80 déjà importés : pas un doublon probable
    r = client.post(
        f"{API}/import/bank",
        json={"account_id": account["id"], "content_base64": b64(lone),
              "decisions": [{"index": 0, "action": "match", "transaction_id": wrong["id"]}]},
    )
    assert r.status_code == 422 and "ne peut pas être rapprochée" in r.json()["detail"]


def test_suggestions_from_bank_labels_and_payees(client, make):
    account = make.account()
    energy = make.category("Énergie")
    food = make.category("Alimentation")
    # Un tiers déjà connu (saisie manuelle) : reconnu dans le libellé de la banque.
    make.tx(account["id"], "-30.00", date="2026-10-01", payee_name="Supermarché du coin", category_id=food["id"])
    first = preview(client, account["id"], STATEMENT)
    assert first["items"][0]["suggestion"]["source"] == "payee"
    assert first["items"][0]["suggestion"]["payee_name"] == "Supermarché du coin"
    assert first["items"][0]["suggestion"]["category_id"] == food["id"]
    assert first["items"][2]["suggestion"]["source"] is None
    apply(client, account["id"], STATEMENT, decisions=[{"index": 2, "action": "create", "payee_name": "Énergie Plus", "category_id": energy["id"]}])
    # mois suivant : autre numéro de facture, même clé de libellé → même tiers, même rubrique
    nxt = "Date;Libellé;Montant\n03/01/2027;PRLV SEPA ENERGIE PLUS FAC 67890;-82,00\n05/01/2027;PRLV SEPA ENERGIE PLUS SERVICES;-5,00\n"
    p = preview(client, account["id"], nxt)
    s0, s1 = p["items"][0]["suggestion"], p["items"][1]["suggestion"]
    assert (s0["source"], s0["payee_name"], s0["category_id"]) == ("label", "Énergie Plus", energy["id"])
    assert (s1["source"], s1["payee_name"]) == ("similar", "Énergie Plus")
    applied = apply(client, account["id"], nxt)
    assert applied["created"] == 2
    txs = client.get(f"{API}/transactions", params={"account_id": account["id"], "start": "2027-01-01"}).json()["items"]
    assert all(t["splits"][0]["category_id"] == energy["id"] for t in txs)


def test_counterparty_from_file_becomes_payee(client, make):
    account = make.account(currency="EUR")
    p = preview(client, account["id"], CAMT)
    assert p["items"][0]["suggestion"] == {"payee_id": None, "payee_name": "Bakkerij Voorbeeld", "category_id": None, "source": "file"}
    assert p["statement_balance"]["statement"] == "1595.50"
    assert p["statement_balance"]["pointed_after_import"] == "1495.50"
    assert p["statement_balance"]["difference"] == "100.00"  # solde initial du compte non saisi
    apply(client, account["id"], CAMT)
    names = [x["name"] for x in client.get(f"{API}/payees").json()]
    assert "Bakkerij Voorbeeld" in names and "Werkgever BV" in names


def test_currency_warning(client, make):
    account = make.account(currency="CHF")
    p = preview(client, account["id"], OFX)
    assert any("aucune conversion" in w for w in p["warnings"])


def test_csv_mapping_is_remembered_per_account(client, make):
    account = make.account()
    text = "a|b|c\n2026-12-01|Shop|-10.00\n"
    r = client.post(f"{API}/import/bank/preview", json={"account_id": account["id"], "content_base64": b64(text)})
    assert r.status_code == 200
    mapping = {"delimiter": "|", "header": True, "date_column": 0, "amount_column": 2, "label_columns": [1], "decimal": "."}
    apply(client, account["id"], text, csv=mapping)
    assert client.get(f"{API}/import/accounts/{account['id']}/csv").json()["amount_column"] == 2
    p = preview(client, account["id"], "a|b|c\n2026-12-02|Other|-11.00\n")
    assert p["csv"]["mapping"]["amount_column"] == 2 and p["items"][0]["amount"] == "-11.00"
    assert client.delete(f"{API}/import/accounts/{account['id']}/csv").status_code == 204
    assert client.get(f"{API}/import/accounts/{account['id']}/csv").json() is None


def test_invalid_files(client, make):
    account = make.account()
    r = client.post(f"{API}/import/bank/preview", json={"account_id": account["id"], "content_base64": "!!"})
    assert r.status_code == 422
    r = client.post(f"{API}/import/bank/preview", json={"account_id": account["id"], "content_base64": b64("Date;Libelle\n")})
    assert r.status_code == 200 and r.json()["error"]  # CSV sans ligne : colonnes à choisir, pas d'erreur HTTP
    r = client.post(f"{API}/import/bank/preview", json={"account_id": 999, "content_base64": b64(STATEMENT)})
    assert r.status_code == 404
    r = client.post(f"{API}/import/bank", json={"account_id": account["id"], "content_base64": b64(STATEMENT),
                                                "decisions": [{"index": 9, "action": "skip"}]})
    assert r.status_code == 422


def test_undo_batch(client, make):
    account = make.account()
    manual = make.tx(account["id"], "-80.00", date="2026-12-03", state=0)
    batch = apply(client, account["id"], STATEMENT)
    listed = client.get(f"{API}/import/batches", params={"account_id": account["id"]}).json()
    assert [b["id"] for b in listed] == [batch["id"]] and listed[0]["created"] == 2
    r = client.delete(f"{API}/import/batches/{batch['id']}")
    assert r.status_code == 200 and r.json() == {"deleted": 2, "restored": 1}
    tx = client.get(f"{API}/transactions/{manual['id']}").json()
    assert (tx["state"], tx["bank_label"], tx["import_batch_id"]) == (0, None, None)
    assert client.get(f"{API}/transactions", params={"account_id": account["id"]}).json()["total"] == 1
    assert client.get(f"{API}/import/batches").json() == []
    # le relevé peut ensuite être réimporté entièrement
    assert apply(client, account["id"], STATEMENT)["created"] == 2


def test_undo_refused_after_reconciliation(client, make):
    account = make.account()
    batch = apply(client, account["id"], STATEMENT)
    created = client.get(f"{API}/transactions", params={"account_id": account["id"]}).json()["items"][0]
    client.patch(f"{API}/transactions/{created['id']}/state", json={"state": 2})
    r = client.delete(f"{API}/import/batches/{batch['id']}")
    assert r.status_code == 409 and "rapprochées" in r.json()["detail"]
    assert client.get(f"{API}/transactions", params={"account_id": account["id"]}).json()["total"] == 3


def test_profile_deletion_and_account_move_carry_batches(client, make):
    profile = client.post(f"{API}/profiles", json={"name": "Autre"}).json()
    source = make.account("Source", profile_id=profile["id"])
    target = make.account("Cible", profile_id=profile["id"])
    batch = apply(client, source["id"], STATEMENT)
    r = client.post(f"{API}/accounts/{source['id']}/move", json={"target_id": target["id"]})
    assert r.status_code == 200, r.text
    assert client.get(f"{API}/import/batches", params={"account_id": target["id"]}).json()[0]["id"] == batch["id"]
    r = client.delete(f"{API}/profiles/{profile['id']}", params={"with_data": True})
    assert r.status_code == 204, r.text
    assert client.get(f"{API}/import/batches").json() == []


# --- Ajustement de solde (lot 1) ------------------------------------------------------------------


def test_adjust_balance(client, make):
    account = make.account("Carte prépayée", opening_balance="50.00")
    make.tx(account["id"], "-10.00", date="2026-12-01")
    make.tx(account["id"], "-5.00", date="2026-12-20")  # après la date : non comptée
    r = client.post(f"{API}/accounts/{account['id']}/adjust-balance", json={"date": "2026-12-10", "balance": "32.50"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["before"], out["difference"], out["after"]) == ("40.00", "-7.50", "32.50")
    tx = out["transaction"]
    assert (tx["date"], tx["amount"], tx["label"], tx["state"]) == ("2026-12-10", "-7.50", "Ajustement de solde", 1)
    # déjà juste : rien n'est créé
    again = client.post(f"{API}/accounts/{account['id']}/adjust-balance", json={"date": "2026-12-10", "balance": "32.50"}).json()
    assert again["difference"] == "0.00" and again["transaction"] is None
    # langue du client, tiers et solde pointé
    r = client.post(
        f"{API}/accounts/{account['id']}/adjust-balance",
        json={"date": "2026-12-10", "balance": "100", "basis": "pointed", "state": 0, "payee_name": "Banque"},
        headers={"Accept-Language": "en"},
    )
    out = r.json()
    assert out["before"] == "42.50" and out["after"] == "100.00"  # 50 + ajustement pointé de -7,50
    assert out["transaction"]["label"] == "Balance adjustment" and out["transaction"]["state"] == 1
    assert client.post(f"{API}/accounts/999/adjust-balance", json={"balance": "1"}).status_code == 404


def test_preview_returns_columns_when_csv_mapping_is_unknown(client, make):
    account = make.account()
    text = "Quand;Quoi;Combien\nhier;Shop;dix\n"
    p = preview(client, account["id"], text)
    assert p["items"] == [] and "introuvable" in p["error"]
    assert p["csv"]["columns"] == ["Quand", "Quoi", "Combien"] and p["csv"]["sample"] == [["hier", "Shop", "dix"]]
    # l'import, lui, refuse
    r = client.post(f"{API}/import/bank", json={"account_id": account["id"], "content_base64": b64(text)})
    assert r.status_code == 422
    # ligne illisible avec une correspondance donnée : colonnes renvoyées aussi
    p = preview(client, account["id"], text, csv={"date_column": 0, "amount_column": 2, "date_format": "%d/%m/%Y"})
    assert p["error"] == "ligne 2 : montant illisible « dix »" and p["csv"]["mapping"]["amount_column"] == 2


def test_explicit_none_column_is_not_guessed(client, make):
    account = make.account()
    text = "Date;Libellé;Montant;Tiers\n01/12/2026;CB SHOP;-1,00;Shop SA\n"
    assert preview(client, account["id"], text)["csv"]["mapping"]["payee_column"] == 3
    p = preview(client, account["id"], text, csv={"payee_column": None, "delimiter": None})
    assert p["csv"]["mapping"]["payee_column"] is None and p["csv"]["mapping"]["delimiter"] == ";"
    assert p["items"][0]["payee"] is None


QIF_SAME = """!Type:Bank
D01/12/2026
T-45,20
PSUPERMARCHE DU COIN
^
D03/12/2026
T-80,00
PENERGIE PLUS
^
D02/12/2026
T2100,00
PEMPLOYEUR
^
D02/12/2026
T2100,00
PEMPLOYEUR
^
D20/12/2026
T-80,00
PENERGIE PLUS
^
"""


def test_same_statement_in_another_format_is_a_likely_duplicate(client, make):
    """OFX ou CSV importé, puis le même relevé en QIF : identifiants différents, mais déjà importé."""
    account = make.account()
    manual = make.tx(account["id"], "-80.00", date="2026-12-01")  # saisie à la main, complétée par le 1er import
    apply(client, account["id"], STATEMENT)
    p = preview(client, account["id"], QIF_SAME, match_days=7)
    statuses = [(i["status"], i["probable"]) for i in p["items"]]
    # 3 lignes déjà importées (dont celle complétée), un 2e salaire identique et un prélèvement 17 jours plus tard : nouveaux
    assert statuses == [("duplicate", True), ("duplicate", True), ("duplicate", True), ("new", False), ("new", False)], statuses
    assert p["items"][1]["match"]["transaction_id"] == manual["id"]
    assert p["counts"]["probable"] == 3 and p["counts"]["new"] == 2
    # créé quand même sur demande (doublon probable), jamais pour un doublon exact
    result = apply(client, account["id"], QIF_SAME, match_days=7, decisions=[{"index": 0, "action": "create"}])
    assert (result["created"], result["skipped"]) == (3, 2)
    again = preview(client, account["id"], QIF_SAME, match_days=7)
    # créées depuis ce QIF : doublons exacts ; ignorées : toujours des doublons probables
    assert [(i["status"], i["probable"]) for i in again["items"]] == [("duplicate", False), ("duplicate", True), ("duplicate", True), ("duplicate", False), ("duplicate", False)]
    assert apply(client, account["id"], QIF_SAME, decisions=[{"index": 0, "action": "create"}])["created"] == 0
