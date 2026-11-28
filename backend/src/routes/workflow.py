from typing import Any

from fastapi import APIRouter, Body, Depends
from sqlalchemy import text
from starlette.responses import Response

from src.config.settings import cache, engine
from src.controllers.workflow import download
from src.models.tables import cases, evidence, runs
from src.schemas.workflow import CaseForm, LoginForm, ReviewForm
from src.services import domain, tickets as ticket_service, workflow
from src.services.security import current_user, login, operator, reviewer
from src.utils.encoding import canonical

router = APIRouter()


@router.get('/health')
def health():
    with engine.connect() as conn:
        conn.execute(text('SELECT 1')).scalar_one()
    cache.ping()
    return {'ok': True}


@router.post('/login')
def sign_in(form: LoginForm):
    return login(form.username, form.password)


@router.get('/spec')
def spec(_=Depends(current_user)):
    return domain.SPEC


@router.get('/cases')
def list_cases(_=Depends(current_user)):
    return workflow.recent(cases)


@router.post('/cases', status_code=201)
def create_case(form: CaseForm, actor=Depends(operator)):
    return workflow.make_case(form.title, form.payload, actor)


@router.get('/runs')
def list_runs(_=Depends(current_user)):
    return workflow.recent(runs)


@router.post('/cases/{case_id}/runs', status_code=202)
def start_run(case_id: int, actor=Depends(operator)):
    return workflow.enqueue(case_id, actor)


@router.get('/evidence')
def list_evidence(_=Depends(current_user)):
    return workflow.recent(evidence)


@router.get('/evidence/{identity}/download')
def export_evidence(identity: int, _=Depends(current_user)):
    return download(identity)


@router.post('/evidence/{identity}/review')
def review_evidence(identity: int, form: ReviewForm, actor=Depends(reviewer)):
    copy = ticket_service.sign(identity, form.ticket_no, form.batch, form.note, actor)
    with engine.connect() as conn:
        record = workflow.found(conn, evidence, identity)
    return {**record, 'copy': copy, 'ticket_id': copy['ticket_id'],
            'ticket_no': copy['ticket_no'], 'batch': copy['batch'],
            'copy_key': copy['copy_key']}


@router.get('/tickets')
def list_tickets(batch: str | None = None, ticket_no: str | None = None,
                 status: str | None = None, source: str | None = None,
                 run_id: int | None = None, _=Depends(current_user)):
    return ticket_service.search(batch, ticket_no, status, source, run_id)


@router.get('/tickets/batches')
def list_batches(_=Depends(current_user)):
    return ticket_service.batches()


@router.get('/tickets/{identity}')
def get_ticket(identity: int, _=Depends(current_user)):
    return ticket_service.download(identity)


@router.get('/tickets/{identity}/download')
def export_ticket(identity: int, _=Depends(current_user)):
    payload = ticket_service.download(identity)
    return Response(canonical(payload), media_type='application/json', headers={
        'Content-Disposition': f'attachment; filename="ticket-copy-{identity}.json"'})


@router.post('/tickets/restore')
def restore_tickets(form: Any = Body(...), actor=Depends(operator)):
    return ticket_service.restore(form, actor)
