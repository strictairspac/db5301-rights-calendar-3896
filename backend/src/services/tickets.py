"""Signed gap-ticket copies and offline backfill.

Signing a gap ticket leaves copyright a self-contained copy that records the
original case, execution and signature.  After an old backup is restored the
copies are replayed: each one is verified against the restored originals and
written once, keyed by a digest of its signed content.  Copies that fail
verification, or whose original case is missing, are parked as ``held``.
"""

import hashlib
import json
import os
from datetime import datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as postgres_insert

from src.config.settings import ARTIFACTS, IS_MYSQL, engine
from src.constants.workflow import Status, TicketSource, TicketStatus
from src.models.tables import audit, cases, evidence, runs, tickets
from src.utils.encoding import canonical
from src.utils.time import utc_time

COPY_VERSION = 1
COPY_DIR = os.path.join(ARTIFACTS, 'ticket-copies')


def _digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def _default_batch():
    return datetime.now().astimezone().strftime('SIGN-%Y%m%d')


def _safe_name(value, fallback):
    cleaned = ''.join(char for char in (value or '') if char.isalnum() or char in '-_')
    return cleaned[:48] or fallback


def copy_payload(row):
    """Return the portable copy stored for copyright, safe to download and replay."""
    return {
        'copy_version': COPY_VERSION,
        'ticket_id': row['id'],
        'copy_key': row['copy_key'],
        'ticket_no': row['ticket_no'],
        'batch': row['batch'],
        'case': {'slug': row['case_slug'], 'title': row['case_title'], 'digest': row['case_digest']},
        'run': None if row['run_id'] is None else {
            'id': row['run_id'], 'owner': row['run_owner'], 'created_at': row['run_created_at']},
        'evidence': None if row['evidence_id'] is None else {
            'id': row['evidence_id'], 'digest': row['report_digest']},
        'report': row['report'],
        'report_digest': row['report_digest'],
        'signature': {'reviewer': row['reviewer'], 'note': row['review_note'],
                      'signed_at': row['signed_at']},
        'status': row['status'],
        'hold_reason': row['hold_reason'],
        'source': row['source'],
    }


def write_copy(payload):
    """Drop a JSON copy under the artifacts volume for the copyright group."""
    try:
        directory = os.path.join(COPY_DIR, _safe_name(payload.get('batch'), 'batch'))
        os.makedirs(directory, exist_ok=True)
        name = f"{_safe_name(payload.get('ticket_no'), 'ticket')}-{payload['copy_key'][:12]}.json"
        path = os.path.join(directory, name)
        temporary = path + '.tmp'
        with open(temporary, 'w', encoding='utf-8') as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(temporary, path)
    except OSError:
        # The database row remains the source of truth if the volume is read-only.
        pass


def _log(conn, actor, action, reference):
    conn.execute(audit.insert().values(actor=actor, action=action, reference=str(reference),
                                       created_at=utc_time()))


def _found(conn, table, identity):
    row = conn.execute(select(table).where(table.c.id == identity)).mappings().first()
    if row is None:
        raise HTTPException(404, '找不到该记录')
    return dict(row)


def _clean(value, label, maximum=64):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label}不能为空')
    text = value.strip()
    if len(text) > maximum:
        raise ValueError(f'{label}不能超过 {maximum} 个字符')
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError(f'{label}含无效字符')
    return text


def _signature_fields(raw):
    signature = raw.get('signature') if isinstance(raw, dict) else None
    if not isinstance(signature, dict):
        raise ValueError('副本缺少签署信息')
    reviewer = _clean(signature.get('reviewer'), '签署人', 40)
    signed_at = _clean(signature.get('signed_at'), '签署时间', 32)
    note = signature.get('note')
    if note is not None and not isinstance(note, str):
        raise ValueError('签署意见须为文本')
    return reviewer, (note or '').strip()[:500], signed_at


def _case_fields(raw):
    item = raw.get('case') if isinstance(raw, dict) else None
    if not isinstance(item, dict):
        raise ValueError('副本缺少原档案信息')
    slug = _clean(item.get('slug'), '原档案标识')
    digest = _clean(item.get('digest'), '原档案校验码')
    if len(digest) != 64:
        raise ValueError('原档案校验码格式不正确')
    title = item.get('title')
    if title is not None and not isinstance(title, str):
        raise ValueError('原档案名称须为文本')
    return slug, (title or '').strip()[:120], digest


def _run_fields(raw):
    item = raw.get('run')
    if item is None:
        return None, None, None
    if not isinstance(item, dict):
        raise ValueError('原执行信息须为对象')
    identity = item.get('id')
    if identity is not None and (type(identity) is not int or identity <= 0):
        raise ValueError('原执行编号须为正整数')
    owner = item.get('owner')
    created_at = item.get('created_at')
    if owner is not None and (not isinstance(owner, str) or len(owner) > 40):
        raise ValueError('原执行经办格式不正确')
    if created_at is not None and (not isinstance(created_at, str) or len(created_at) > 32):
        raise ValueError('原执行时间格式不正确')
    return identity, (owner or '').strip()[:40] or None, (created_at or '').strip()[:32] or None


def _evidence_fields(raw):
    item = raw.get('evidence')
    if item is None:
        return None
    if not isinstance(item, dict):
        raise ValueError('原证据信息须为对象')
    identity = item.get('id')
    if identity is not None and (type(identity) is not int or identity <= 0):
        raise ValueError('原证据编号须为正整数')
    return identity


def copy_key(ticket_no, batch, case_slug, case_digest, run_id, run_created_at,
             report_digest, reviewer, signed_at):
    return _digest({
        'ticket_no': ticket_no,
        'batch': batch,
        'case_slug': case_slug,
        'case_digest': case_digest,
        'run_id': run_id,
        'run_created_at': run_created_at,
        'report_digest': report_digest,
        'reviewer': reviewer,
        'signed_at': signed_at,
    })


def _parse_copy(raw):
    if not isinstance(raw, dict):
        raise ValueError('副本须为对象')
    version = raw.get('copy_version', COPY_VERSION)
    if version != COPY_VERSION:
        raise ValueError('副本版本不受支持')
    ticket_no = _clean(raw.get('ticket_no'), '缺口单号')
    batch = _clean(raw.get('batch'), '签发批次')
    case_slug, case_title, case_digest = _case_fields(raw)
    run_id, run_owner, run_created_at = _run_fields(raw)
    evidence_id = _evidence_fields(raw)
    report = raw.get('report')
    if not isinstance(report, dict):
        raise ValueError('副本缺少证据报告')
    report_digest = _digest(report)
    declared = raw.get('report_digest')
    if declared is not None and declared != report_digest:
        raise ValueError('副本报告校验码不符')
    reviewer, note, signed_at = _signature_fields(raw)
    values = {
        'ticket_no': ticket_no,
        'batch': batch,
        'case_slug': case_slug,
        'case_title': case_title,
        'case_digest': case_digest,
        'run_id': run_id,
        'run_owner': run_owner,
        'run_created_at': run_created_at,
        'evidence_id': evidence_id,
        'report': report,
        'report_digest': report_digest,
        'reviewer': reviewer,
        'review_note': note,
        'signed_at': signed_at,
    }
    values['copy_key'] = copy_key(ticket_no, batch, case_slug, case_digest, run_id,
                                  run_created_at, report_digest, reviewer, signed_at)
    declared_key = raw.get('copy_key')
    if declared_key is not None and declared_key != values['copy_key']:
        raise ValueError('副本标识与内容不符')
    return values


def _insert_ignore(conn, values):
    if IS_MYSQL:
        statement = mysql_insert(tickets).values(**values).on_duplicate_key_update(
            copy_key=tickets.c.copy_key)
    else:
        statement = postgres_insert(tickets).values(**values).on_conflict_do_nothing(
            index_elements=['copy_key'])
    return conn.execute(statement).rowcount


def _by_key(conn, key):
    row = conn.execute(select(tickets).where(tickets.c.copy_key == key)).mappings().first()
    return dict(row) if row else None


def _same_execution(row, run_id, run_created_at, case_slug):
    """A ticket belongs to an execution only when id, creation time and case agree.

    Numeric run ids can be reused after a restore, so a different execution that
    happens to share the id must still be able to sign its own ticket.
    """
    if row['run_id'] != run_id:
        return False
    if row['run_created_at'] and run_created_at and row['run_created_at'] != run_created_at:
        return False
    if row['case_slug'] and case_slug and row['case_slug'] != case_slug:
        return False
    return True


def _execution_row(conn, copy):
    """Return the restored run only when it is the copy's original execution."""
    if copy['run_id'] is None:
        return None
    run = conn.execute(select(runs).where(runs.c.id == copy['run_id'])).mappings().first()
    if run is None:
        return None
    run = dict(run)
    # A row whose creation time differs is a different execution that merely
    # reused the numeric id; the original execution is not in this backup.
    if copy['run_created_at'] and run['created_at'] != copy['run_created_at']:
        return None
    return run


def _signed_for_execution(conn, run, case_slug):
    rows = conn.execute(select(tickets).where(
        tickets.c.run_id == run['id'], tickets.c.status == TicketStatus.SIGNED)
        .order_by(tickets.c.id)).mappings()
    for row in rows:
        row = dict(row)
        if _same_execution(row, run['id'], run['created_at'], case_slug):
            return row
    return None


def _signed_for_evidence(conn, identity, run, case_slug, report_digest):
    rows = conn.execute(select(tickets).where(
        tickets.c.evidence_id == identity, tickets.c.status == TicketStatus.SIGNED)
        .order_by(tickets.c.id)).mappings()
    for row in rows:
        row = dict(row)
        if (row['report_digest'] == report_digest
                and _same_execution(row, run['id'], run['created_at'], case_slug)):
            return row
    return None


def sign(identity, ticket_no, batch, note, actor):
    """Reviewer signs the evidence and leaves copyright a verifiable copy."""
    with engine.begin() as conn:
        record = _found(conn, evidence, identity)
        run = _found(conn, runs, record['run_id'])
        case = conn.execute(select(cases).where(cases.c.id == run['case_id'])).mappings().first()
        if case is None:
            raise HTTPException(404, '找不到原档案')
        case = dict(case)
        conn.execute(select(cases.c.id).where(cases.c.id == case['id']).with_for_update())
        try:
            ticket_no = _clean(ticket_no, '缺口单号') if isinstance(ticket_no, str) and ticket_no.strip() \
                else f'GT-{identity:06d}'
            batch = _clean(batch, '签发批次') if isinstance(batch, str) and batch.strip() \
                else _default_batch()
            note = (note or '').strip()
            if len(note) > 500:
                raise ValueError('复核意见不能超过 500 个字符')
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        # A retry of the same signing returns the copy already on file, even if
        # the original execution has since moved on.  A request that would issue
        # a different ticket for the same evidence is a conflict, not a retry.
        same = _signed_for_evidence(conn, identity, run, case['slug'], record['digest'])
        if same is not None:
            expected = copy_key(ticket_no, batch, case['slug'], _digest(case['payload']),
                                run['id'], run['created_at'], record['digest'],
                                same['reviewer'], same['signed_at'])
            if expected != same['copy_key']:
                raise HTTPException(409, '该证据已签署为另一张缺口单')
            payload = copy_payload(same)
            write_copy(payload)
            return payload
        reviewed_at = record['reviewed_at']
        if reviewed_at is None:
            if not note:
                raise HTTPException(422, '复核意见不能为空')
            reviewed_at = utc_time()
            count = conn.execute(evidence.update().where(
                evidence.c.id == identity, evidence.c.reviewed_at.is_(None)).values(
                review_note=note, reviewer=actor, reviewed_at=reviewed_at)).rowcount
            if count != 1:
                raise HTTPException(409, '该证据已经复核')
        elif record['reviewer'] != actor:
            raise HTTPException(409, '该证据已由其他复核员签署')
        else:
            note = record['review_note'] or note
        # An execution that is still queued or running must not issue a ticket;
        # this also keeps a live run from issuing a second ticket after a copy
        # was backfilled for its number.
        if run['status'] in (Status.QUEUED, Status.RUNNING):
            raise HTTPException(409, '原执行仍在排队或执行中，暂不能出单')
        if _signed_for_execution(conn, run, case['slug']) is not None:
            raise HTTPException(409, '原执行已出单，不能重复出单')
        case_digest = _digest(case['payload'])
        report_digest = record['digest']
        key = copy_key(ticket_no, batch, case['slug'], case_digest, run['id'],
                       run['created_at'], report_digest, actor, reviewed_at)
        _insert_ignore(conn, {
            'copy_key': key, 'ticket_no': ticket_no, 'batch': batch,
            'case_slug': case['slug'], 'case_title': case['title'], 'case_digest': case_digest,
            'run_id': run['id'], 'run_owner': run['owner'], 'run_created_at': run['created_at'],
            'evidence_id': identity, 'report': record['report'], 'report_digest': report_digest,
            'reviewer': actor, 'review_note': note, 'signed_at': reviewed_at,
            'status': TicketStatus.SIGNED, 'source': TicketSource.SIGN, 'created_at': utc_time(),
        })
        row = _by_key(conn, key)
        if row is None:
            raise HTTPException(409, '该缺口单副本已存在')
        if row['status'] != TicketStatus.SIGNED:
            raise HTTPException(409, '该缺口单副本尚在搁置，需先核对原档案')
        _log(conn, actor, 'sign_ticket', row['id'])
        payload = copy_payload(row)
    write_copy(payload)
    return payload


def _verify(conn, copy):
    """Compare a copy with the restored originals; return a hold reason or None.

    The original archive is the case, so only a missing case or a case-content
    mismatch holds the copy.  Execution and evidence rows may be absent from the
    older backup, or their numeric ids may now be reused by a different record;
    neither contradicts the copy's own fingerprint, so the copy is still kept.
    """
    case = conn.execute(select(cases).where(cases.c.slug == copy['case_slug'])).mappings().first()
    if case is None:
        return '找不到原档案'
    conn.execute(select(cases.c.id).where(cases.c.id == case['id']).with_for_update())
    case = dict(case)
    if _digest(case['payload']) != copy['case_digest']:
        return '原档案内容与副本不符'
    if copy['run_id'] is not None:
        run = _execution_row(conn, copy)
        if run is not None and run['case_id'] != case['id']:
            return '原执行与副本不符'
    if copy['evidence_id'] is not None:
        record = conn.execute(select(evidence).where(
            evidence.c.id == copy['evidence_id'])).mappings().first()
        if record is not None:
            record = dict(record)
            same_run = copy['run_id'] is None or record['run_id'] == copy['run_id']
            if same_run and record['digest'] != copy['report_digest']:
                return '原证据校验码与副本不符'
            if same_run and record['reviewer'] and record['reviewer'] != copy['reviewer']:
                return '原证据签署人与副本不符'
            if same_run and record['reviewed_at'] and record['reviewed_at'] != copy['signed_at']:
                return '原证据签署时间与副本不符'
    return None


def _unreadable(raw, reason):
    """Reshape an unparseable copy so nothing is lost while it waits for review."""
    source = raw if isinstance(raw, dict) else {}
    ticket_no = source.get('ticket_no') if isinstance(source.get('ticket_no'), str) else ''
    batch = source.get('batch') if isinstance(source.get('batch'), str) else ''
    report = {'error': reason}
    return {
        'ticket_no': (ticket_no.strip()[:64] or '未知'),
        'batch': (batch.strip()[:64] or '未知'),
        'case_slug': None,
        'case_title': None,
        'case_digest': _digest(raw),
        'run_id': None,
        'run_owner': None,
        'run_created_at': None,
        'evidence_id': None,
        'report': report,
        'report_digest': _digest(report),
        'reviewer': '未知',
        'review_note': None,
        'signed_at': utc_time(),
        'copy_key': 'bad-' + _digest(raw)[:60],
    }


def _restore_one(conn, raw):
    try:
        copy = _parse_copy(raw)
    except (ValueError, TypeError) as exc:
        values = _unreadable(raw, str(exc))
        existing = _by_key(conn, values['copy_key'])
        if existing is None:
            _insert_ignore(conn, {**values, 'status': TicketStatus.HELD,
                                  'hold_reason': str(exc)[:300],
                                  'source': TicketSource.RESTORE, 'created_at': utc_time()})
            existing = _by_key(conn, values['copy_key'])
        return {'outcome': 'held', 'reason': str(exc), 'ticket_no': values['ticket_no'],
                'copy_key': values['copy_key'], 'ticket_id': (existing or {}).get('id')}
    existing = _by_key(conn, copy['copy_key'])
    if existing is not None and existing['status'] == TicketStatus.SIGNED:
        return {'outcome': 'duplicate', 'reason': None, 'ticket_no': copy['ticket_no'],
                'copy_key': copy['copy_key'], 'ticket_id': existing['id']}
    reason = _verify(conn, copy)
    values = {key: copy[key] for key in (
        'copy_key', 'ticket_no', 'batch', 'case_slug', 'case_title', 'case_digest',
        'run_id', 'run_owner', 'run_created_at', 'evidence_id', 'report',
        'report_digest', 'reviewer', 'review_note', 'signed_at')}
    if reason is not None:
        if existing is None:
            _insert_ignore(conn, {**values, 'status': TicketStatus.HELD,
                                  'hold_reason': reason[:300],
                                  'source': TicketSource.RESTORE, 'created_at': utc_time()})
            existing = _by_key(conn, copy['copy_key'])
        else:
            conn.execute(tickets.update().where(tickets.c.id == existing['id']).values(
                hold_reason=reason[:300]))
            existing = _by_key(conn, copy['copy_key'])
        return {'outcome': 'held', 'reason': reason, 'ticket_no': copy['ticket_no'],
                'copy_key': copy['copy_key'], 'ticket_id': (existing or {}).get('id')}
    if existing is not None:
        run = _execution_row(conn, copy)
        if run is not None and _signed_for_execution(conn, run, copy['case_slug']) is not None:
            # The execution already has a signed ticket; keep this copy parked
            # rather than discarding it, so a reviewer can compare the two.
            conn.execute(tickets.update().where(tickets.c.id == existing['id']).values(
                hold_reason='该原执行已有签发记录'))
            return {'outcome': 'held', 'reason': '该原执行已有签发记录',
                    'ticket_no': copy['ticket_no'], 'copy_key': copy['copy_key'],
                    'ticket_id': existing['id']}
        conn.execute(tickets.update().where(tickets.c.id == existing['id']).values(
            status=TicketStatus.SIGNED, hold_reason=None, source=TicketSource.RESTORE,
            run_id=copy['run_id'], run_owner=copy['run_owner'],
            run_created_at=copy['run_created_at'], evidence_id=copy['evidence_id']))
        _log(conn, 'restore', 'restore_ticket', existing['id'])
        return {'outcome': 'restored', 'reason': None, 'ticket_no': copy['ticket_no'],
                'copy_key': copy['copy_key'], 'ticket_id': existing['id']}
    if copy['run_id'] is not None:
        run = _execution_row(conn, copy)
        if run is not None:
            collision = _signed_for_execution(conn, run, copy['case_slug'])
            if collision is not None:
                _insert_ignore(conn, {**values, 'status': TicketStatus.HELD,
                                      'hold_reason': '该原执行已有签发记录',
                                      'source': TicketSource.RESTORE, 'created_at': utc_time()})
                held = _by_key(conn, copy['copy_key'])
                return {'outcome': 'held', 'reason': '该原执行已有签发记录',
                        'ticket_no': copy['ticket_no'], 'copy_key': copy['copy_key'],
                        'ticket_id': (held or {}).get('id')}
    _insert_ignore(conn, {**values, 'status': TicketStatus.SIGNED,
                          'source': TicketSource.RESTORE, 'created_at': utc_time()})
    row = _by_key(conn, copy['copy_key'])
    if row is None:
        raise RuntimeError('副本写入后无法读取')
    _log(conn, 'restore', 'restore_ticket', row['id'])
    return {'outcome': 'restored', 'reason': None, 'ticket_no': copy['ticket_no'],
            'copy_key': copy['copy_key'], 'ticket_id': row['id']}


def normalize_copies(payload: Any):
    if isinstance(payload, dict) and isinstance(payload.get('copies'), list):
        copies = payload['copies']
    elif isinstance(payload, dict) and isinstance(payload.get('copy'), dict):
        copies = [payload['copy']]
    elif isinstance(payload, list):
        copies = payload
    elif isinstance(payload, dict):
        copies = [payload]
    else:
        raise HTTPException(422, '补单请求须包含副本列表')
    if not copies:
        raise HTTPException(422, '补单请求须包含至少一份副本')
    if len(copies) > 200:
        raise HTTPException(422, '单次最多补回 200 份副本')
    return copies


def restore(payload, actor):
    """Idempotently replay signed copies; each copy gets its own transaction."""
    results = []
    written = []
    for raw in normalize_copies(payload):
        try:
            with engine.begin() as conn:
                result = _restore_one(conn, raw)
                if result['outcome'] in ('restored', 'duplicate') and result.get('ticket_id'):
                    row = conn.execute(select(tickets).where(
                        tickets.c.id == result['ticket_id'])).mappings().first()
                    if row is not None:
                        written.append(copy_payload(dict(row)))
        except HTTPException:
            raise
        except Exception:
            # A single copy failing leaves it for the next retry; other copies
            # in the same request are unaffected.
            result = {'outcome': 'failed', 'reason': '补回失败，请重试', 'ticket_no': None,
                      'copy_key': None, 'ticket_id': None}
        results.append(result)
    for payload_copy in written:
        write_copy(payload_copy)
    return {
        'results': results,
        'restored': sum(1 for item in results if item['outcome'] == 'restored'),
        'held': sum(1 for item in results if item['outcome'] == 'held'),
        'duplicates': sum(1 for item in results if item['outcome'].startswith('duplicate')),
        'failed': sum(1 for item in results if item['outcome'] == 'failed'),
    }


def search(batch=None, ticket_no=None, status=None, source=None, run_id=None):
    conditions = []
    if batch:
        conditions.append(tickets.c.batch == batch.strip())
    if ticket_no:
        conditions.append(tickets.c.ticket_no == ticket_no.strip())
    if status:
        conditions.append(tickets.c.status == status.strip())
    if source:
        conditions.append(tickets.c.source == source.strip())
    if run_id:
        conditions.append(tickets.c.run_id == run_id)
    query = select(tickets).order_by(tickets.c.id.desc()).limit(200)
    if conditions:
        query = query.where(*conditions)
    with engine.connect() as conn:
        rows = [dict(row) for row in conn.execute(query).mappings()]
    return {'items': [copy_payload(row) for row in rows], 'count': len(rows)}


def batches():
    with engine.connect() as conn:
        rows = conn.execute(select(tickets.c.batch).distinct().order_by(
            tickets.c.batch.desc()).limit(100)).scalars()
        return {'items': list(rows)}


def download(identity):
    with engine.connect() as conn:
        return copy_payload(_found(conn, tickets, identity))
