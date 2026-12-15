import base64
import binascii
import json

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import bank_import
from .. import profiles as prof
from ..balances import account_balances
from ..db import get_session
from ..errors import conflict, invalid, not_found
from ..i18n import tr
from ..models import Account, Category, ImportBatch, Payee
from ..ms_import import ImportFileError, QifFile, decode, run_import
from ..schedules import get_app_settings
from ..schemas import BankImportApply, BankImportIn, ImportSettings, ImportSettingsUpdate, Strict

router = APIRouter(prefix="/import", tags=["import"])


class QifIn(Strict):
    account: str = Field(min_length=1, max_length=100, description="Nom du compte (créé s'il n'existe pas)")
    content_base64: str = Field(description="Fichier QIF brut encodé en base64 (Windows-1252 ou UTF-8)")


class MsImportIn(Strict):
    files: list[QifIn] = Field(default_factory=list)
    payees_csv_base64: str | None = Field(None, description="Export CSV des tiers de MS Comptes Bancaires, en base64")
    dry_run: bool = Field(True, description="Simulation : rien n'est enregistré, le rapport est quand même calculé")
    profile_id: int | None = Field(None, description="Profil où tout est importé (décision 028) ; par défaut le premier")


def _raw(value: str, what: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as err:
        raise invalid(tr("{what} : base64 invalide", what=what)) from err


def _b64(value: str, what: str) -> str:
    return decode(_raw(value, what))


@router.post(
    "/ms",
    summary="Import des exports MS Comptes Bancaires (QIF par compte + tiers CSV)",
    description="Les comptes doivent être vides. Les virements entre comptes importés ensemble sont reconnus "
    "(même date, montants opposés, tiers = nom d'un des comptes) et reliés. Par défaut : simulation.",
)
def import_ms(data: MsImportIn, session: Session = Depends(get_session)) -> dict:
    files = [QifFile(f.account, _b64(f.content_base64, f.account)) for f in data.files]
    payees = _b64(data.payees_csv_base64, "tiers") if data.payees_csv_base64 else None
    try:
        report = run_import(session, files, payees, prof.resolve(session, data.profile_id))
    except ImportFileError as err:
        session.rollback()
        raise invalid(str(err)) from err
    if data.dry_run:
        session.rollback()
    else:
        session.commit()
    return {"dry_run": data.dry_run, **report}


# --- Relevés bancaires (décision 030) -------------------------------------------------------------


def _account(session: Session, account_id: int) -> Account:
    account = session.get(Account, account_id)
    if account is None:
        raise not_found("Compte", account_id)
    return account


def _saved_mapping(account: Account) -> dict | None:
    try:
        return (json.loads(account.import_settings or "{}") or {}).get("csv")
    except ValueError:
        return None


def _read(session: Session, account: Account, data: BankImportIn, keep_csv_errors: bool = False) -> bank_import.Statement:
    """Relevé lu ; pour un CSV sans correspondance fournie, celle du dernier import du compte puis, à défaut, devinée."""
    raw = _raw(data.content_base64, data.filename or tr("relevé"))
    given = data.csv.model_dump(exclude_unset=True) if data.csv else None  # null explicite = « aucune colonne »
    try:
        fmt = data.format if data.format != "auto" else bank_import.detect_format(raw, data.filename)
        saved = _saved_mapping(account) if fmt == "csv" and given is None else None
        if saved:
            try:
                return bank_import.read_statement(raw, fmt, data.filename, saved)
            except ImportFileError:
                pass  # autre banque ou autre présentation : correspondance devinée à nouveau
        return bank_import.read_statement(raw, fmt, data.filename, given)
    except bank_import.CsvMappingError as err:
        if keep_csv_errors:
            raise
        raise invalid(str(err)) from err
    except ImportFileError as err:
        raise invalid(str(err)) from err


def _match_days(session: Session, data: BankImportIn) -> int:
    return data.match_days if data.match_days is not None else get_app_settings(session).import_match_days


@router.post(
    "/bank/preview",
    summary="Aperçu de l'import d'un relevé (CSV, OFX, CAMT.053, MT940, QIF) : rien n'est enregistré",
    description="Chaque ligne est classée : `duplicate` (déjà importée dans ce compte), `match` (même montant qu'une "
    "opération saisie à la main à ± `match_days` jours : elle sera complétée et pointée) ou `new` (avec un tiers et une "
    "rubrique proposés d'après les libellés de banque déjà importés et les tiers existants). `unmatched` liste, dans "
    "l'autre sens, les opérations du compte sur la période du relevé qu'aucune ligne ne reconnaît (piste d'un écart "
    "de solde quand tout le relevé est déjà dans le compte).",
)
def bank_preview(data: BankImportIn, session: Session = Depends(get_session)) -> dict:
    account = _account(session, data.account_id)
    try:
        st = _read(session, account, data, keep_csv_errors=True)
    except bank_import.CsvMappingError as err:
        # Colonnes à choisir : réponse normale, sans lignes, avec les colonnes lues et l'erreur à afficher.
        return {
            "format": "csv", "account_id": account.id, "error": str(err), "csv": err.csv, "items": [], "warnings": [], "unmatched": [],
            "counts": {"total": 0, "new": 0, "match": 0, "duplicate": 0, "probable": 0}, "match_days": _match_days(session, data),
        }
    return bank_import.preview(session, account, st, _match_days(session, data))


def _payee_resolver(session: Session, profile_id: int):
    by_name = {p.name.casefold(): p.id for p in session.scalars(select(Payee).where(Payee.profile_id == profile_id))}

    def resolve(name: str | None) -> int | None:
        if not name or not name.strip():
            return None
        name = name.strip()[:100]
        if name.casefold() not in by_name:
            payee = Payee(profile_id=profile_id, name=name)
            session.add(payee)
            session.flush()
            by_name[name.casefold()] = payee.id
        return by_name[name.casefold()]

    return resolve


def _batch_out(batch: ImportBatch) -> dict:
    return {
        "id": batch.id,
        "account_id": batch.account_id,
        "created_at": batch.created_at,
        "format": batch.format,
        "filename": batch.filename,
        "first_date": batch.first_date,
        "last_date": batch.last_date,
        "created": batch.created_count,
        "matched": batch.matched_count,
        "skipped": batch.skipped_count,
    }


@router.post(
    "/bank",
    summary="Import d'un relevé dans un compte existant, avec les choix faits sur l'aperçu",
    description="Le fichier est relu et classé comme pour l'aperçu ; `decisions` remplace la proposition ligne par ligne. "
    "Une ligne déjà importée n'est jamais créée deux fois. Pour un CSV, la correspondance des colonnes est retenue pour "
    "le compte. Le lot peut être annulé (`DELETE /import/batches/{id}`).",
)
def bank_apply(data: BankImportApply, session: Session = Depends(get_session)) -> dict:
    account = _account(session, data.account_id)
    st = _read(session, account, data)
    refs: list = []
    decisions = {}
    for d in data.decisions:
        refs += [(Payee, d.payee_id), (Category, d.category_id)]
        decisions[d.index] = bank_import.Decision(
            index=d.index,
            action=d.action,
            transaction_id=d.transaction_id,
            payee_id=d.payee_id,
            payee_name=d.payee_name,
            category_id=d.category_id,
            label=d.label,
            payee_set="payee_id" in d.model_fields_set or "payee_name" in d.model_fields_set,
            category_set="category_id" in d.model_fields_set,
        )
    if any(i >= len(st.records) for i in decisions):
        raise invalid(tr("`decisions` : ligne {index} absente du fichier", index=max(decisions)))
    prof.check_refs(session, account.profile_id, refs)
    try:
        batch = bank_import.apply(
            session,
            account,
            st,
            _match_days(session, data),
            decisions,
            filename=data.filename,
            state=int(data.state),
            payee_resolver=_payee_resolver(session, account.profile_id),
        )
    except ImportFileError as err:
        session.rollback()
        raise invalid(str(err)) from err
    if st.format == "csv" and st.csv:
        account.import_settings = json.dumps({"csv": st.csv["mapping"]})
    session.commit()
    balances = account_balances(session, account)
    return {**_batch_out(batch), "balances": {k: f"{v:.2f}" for k, v in balances.items()}}


@router.get("/batches", summary="Imports de relevés déjà faits (les plus récents d'abord)")
def list_batches(
    account_id: int | None = None,
    limit: int = Query(50, ge=1, le=500),
    session: Session = Depends(get_session),
) -> list[dict]:
    stmt = select(ImportBatch).order_by(ImportBatch.id.desc()).limit(limit)
    if account_id is not None:
        stmt = stmt.where(ImportBatch.account_id == account_id)
    return [_batch_out(b) for b in session.scalars(stmt)]


@router.delete(
    "/batches/{batch_id}",
    summary="Annule un import : opérations créées supprimées, opérations complétées remises dans leur état d'avant",
)
def delete_batch(batch_id: int, session: Session = Depends(get_session)) -> dict:
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        raise not_found("Import", batch_id)
    try:
        result = bank_import.undo_batch(session, batch)
    except ImportFileError as err:
        session.rollback()
        raise conflict(str(err)) from err
    session.commit()
    return result


@router.get("/settings", response_model=ImportSettings, summary="Réglages de l'import de relevés")
def get_import_settings(session: Session = Depends(get_session)):
    return {"match_days": get_app_settings(session).import_match_days}


@router.patch("/settings", response_model=ImportSettings)
def update_import_settings(data: ImportSettingsUpdate, session: Session = Depends(get_session)):
    settings = get_app_settings(session)
    settings.import_match_days = data.match_days
    session.commit()
    return {"match_days": settings.import_match_days}


@router.get("/accounts/{account_id}/csv", summary="Correspondance de colonnes CSV retenue pour ce compte (null si aucune)")
def get_csv_mapping(account_id: int, session: Session = Depends(get_session)) -> dict | None:
    return _saved_mapping(_account(session, account_id))


@router.delete("/accounts/{account_id}/csv", status_code=204, summary="Oublie la correspondance de colonnes CSV du compte")
def delete_csv_mapping(account_id: int, session: Session = Depends(get_session)):
    account = _account(session, account_id)
    account.import_settings = None
    session.commit()
    return Response(status_code=204)
