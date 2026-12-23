"""Contract bridge for legacy panel calls. Never persists conversation text."""
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import uuid
from contract_store import Store
import checkpoints


@lru_cache(maxsize=64)
def store(path):
    return Store(path)


def ident(task):
    return str(uuid.UUID(task))


def envelope(project, oid=None):
    return dict(schema_version=1,id=oid or str(uuid.uuid4()),project_id=project,
                created_at=datetime.now(timezone.utc).isoformat())


def capture_checkpoint(store, conn, task, phase):
    """Persist recovery metadata without retaining prompt or reply content."""
    if phase not in {'prepared', 'dispatched', 'provider_confirmed', 'reported', 'unknown', 'failed'}:
        raise ValueError('invalid checkpoint phase')
    aid=str(uuid.uuid5(uuid.UUID(ident(task)),'attempt-1'))
    catalog=store.catalog(conn)
    if aid not in catalog:
        raise ValueError('Persistent attempt missing')
    attempt=catalog[aid]['data']
    if attempt['state'] not in {'prepared','dispatched','running','unknown'}:
        return None
    completed=['phase:'+phase, 'attempt_state:'+attempt['state']]
    session=attempt['provider_refs'].get('orca_session_id')
    if session:
        completed.append('orca_session_id:'+session)
    pending=({'unknown':['Reconcile exact Orca session and input digest before any resend'],
              'reported':['Independent validation required; delivery remains pending'],
              'failed':['Inspect failure; do not retry automatically']}.get(phase,
                        ['Observe persisted session; reconcile uncertain external effects']))
    context=dict(objective='Process persisted request sha256:'+attempt['input_digest']['value'],
                 completed=completed, pending=pending,
                 constraints=['No automatic resend', 'Provider retains conversation content',
                              'Checkpoint does not approve delivery'],
                 artifact_ids=sorted(e['data']['id'] for e in catalog.values()
                     if e['kind']=='Artifact' and e['data']['task_id']==attempt['task_id']
                     and e['data']['kind']!='checkpoint'))
    return checkpoints.save(store,aid,context,expected_revision=attempt['revision'],conn=conn)


def begin(store, conn, task, folder, message):
    project=str(uuid.uuid5(uuid.NAMESPACE_URL,str(folder.resolve()).casefold()))
    tid=ident(task)
    for entry in store.catalog(conn).values():
        item=entry['data']
        if entry['kind']=='Attempt' and item['project_id']==project and item['state'] in ('prepared','dispatched','running','unknown'):
            raise ValueError('Projeto possui tarefa persistente pendente; reconcilie antes de reenviar.')
    value=dict(envelope(project,tid),revision=1,kind='implementation',requirements=[{'id':'request','text':'Process local request; content retained only by provider'}],
        acceptance_criteria=[{'id':'report','description':'Record provider result without approving software','required_evidence_kinds':['report']}],
        dependencies=[],state='draft',delivery_decision='pending',policy_ref='panel-local-v1',retry_budget={'max_attempts':1,'used_attempts':1})
    store.insert('Task',value,conn=conn)
    for state in ('ready','running'):
        value=store.get(tid,conn=conn)
        store.transition('Task',tid,state,expected_revision=value['revision'],conn=conn)
    attempt=dict(envelope(project,str(uuid.uuid5(uuid.UUID(tid),'attempt-1'))),revision=1,task_id=tid,number=1,
        executor={'agent':'hermes','model':'provider-selected'},state='prepared',fencing_token=0,
        idempotency_key=tid,input_digest={'algorithm':'sha256','value':hashlib.sha256(message.strip().encode('utf-8')).hexdigest()},provider_refs={})
    store.insert('Attempt',attempt,conn=conn)


def advance(store,conn,task,state,reason=None):
    aid=str(uuid.uuid5(uuid.UUID(ident(task)),'attempt-1'))
    if aid not in store.catalog(conn):
        raise ValueError('Persistent attempt missing; dispatch refused')
    attempt=store.get(aid,conn=conn)
    store.transition('Attempt',aid,state,expected_revision=attempt['revision'],reason=reason,conn=conn)


def receipt(store,conn,task,session_id):
    aid=str(uuid.uuid5(uuid.UUID(ident(task)),'attempt-1'))
    value=store.get(aid,conn=conn)
    revision=value['revision']
    value['revision']=revision+1
    value['provider_refs']={'orca_session_id':session_id}
    store.update('Attempt',value,expected_revision=revision,conn=conn)


def settle(store,conn,task,status,reply=None):
    tid=ident(task)
    if tid not in store.catalog(conn):
        return
    value=store.get(tid,conn=conn)
    aid=str(uuid.uuid5(uuid.UUID(tid),'attempt-1'))
    attempt=store.get(aid,conn=conn)
    confirmed_report = (status=='done' and attempt['state']=='running'
                        and isinstance(reply,str) and bool(reply.strip())
                        and bool(attempt['provider_refs'].get('orca_session_id')))
    if confirmed_report:
        session=attempt['provider_refs']['orca_session_id']
        # Validate the provider identifier before using it in an internal path.
        session=str(uuid.UUID(session))
        artifact=dict(envelope(value['project_id'],str(uuid.uuid5(uuid.UUID(aid),'provider-report'))),
            task_id=tid,attempt_id=aid,kind='provider_report',location=f'provider/{session}/report',
            digest={'algorithm':'sha256','value':hashlib.sha256(reply.encode()).hexdigest()},author_id='hermes')
        store.insert('Artifact',artifact,conn=conn)
        evidence=dict(envelope(value['project_id'],str(uuid.uuid5(uuid.UUID(aid),'provider-report-evidence'))),
            task_id=tid,attempt_id=aid,artifact_refs=[{'id':artifact['id'],'digest':artifact['digest']}],
            criterion_ids=['report'],kind='provider_report',validator={'id':'panel-provider-observation','version':'1'},
            result='inconclusive',checked_at=artifact['created_at'],output_ref=artifact['id'])
        store.insert('Evidence',evidence,conn=conn)
    if attempt['state'] in {'prepared','dispatched','running','unknown'}:
        capture_checkpoint(store,conn,task,'reported' if confirmed_report else
                           'failed' if attempt['state']=='prepared' else 'unknown')
    if attempt['state']=='prepared':
        advance(store,conn,task,'failed','Monitor did not dispatch')
    elif attempt['state'] in ('dispatched','running'):
        advance(store,conn,task,'reported' if confirmed_report else 'unknown')
    value=store.get(tid,conn=conn)
    if value['state']=='running':
        store.transition('Task',tid,'validating' if confirmed_report else 'blocked',
                         expected_revision=value['revision'],reason='Provider result requires independent reconciliation',conn=conn)
