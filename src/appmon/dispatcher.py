"""Shared, demand-driven batch dispatch across all configured collection workers."""
import logging
import os
import socket
import time

from .collection_limits import blocked
from .db import connect
from .collection_batch import PAGE_DUE, IMMEDIATE_DUE_MAX, RECOVERY_DUE_MAX
from .batch_limits import APPLE_DETAIL_MAX,GOOGLE_RPC_MAX,BatchWindow

log = logging.getLogger(__name__)
LANES = ('details', 'keywords', 'chart', 'reviews', 'featured', 'permissions', 'icons', 'screenshots', 'pool', 'sources', 'cash_loans')


def ready(db, cfg, lane, now, *, due_by=None):
    due_by = now if due_by is None else due_by
    if lane=='screenshots':
        from .app_media import active_predicate
        return db.execute('SELECT 1 FROM app_media_assets a WHERE enabled=1 AND due<=%s AND lease_until<=%s AND '+active_predicate()+' LIMIT 1',(due_by,now)).fetchone() is not None
    if lane == 'sources':
        from .source_tasks import admitted
        return db.execute(f'SELECT 1 FROM collection_source_tasks WHERE {admitted()} AND enabled=1 AND due<=%s AND lease_until<=%s AND failures<3 LIMIT 1',(due_by,now)).fetchone() is not None
    if lane == 'cash_loans':
        from .cash_loans import PENDING_JOBS, PENDING
        sql = f'SELECT 1 FROM {PENDING_JOBS} WHERE {PENDING} AND j.due<=%s AND j.lease_until<=%s LIMIT 1'
        args = (due_by, now)
    elif lane == 'details':
        sql = '''SELECT 1 FROM watchlist w JOIN jobs j USING(store,app_id,country,language)
            WHERE w.enabled=1 AND j.due<=%s AND j.lease_until<=%s LIMIT 1'''
        args = (due_by, now)
    elif lane == 'pool':
        from .pipelines import configured
        enabled, pool = configured(db, cfg, 'pool')
        if not enabled:
            return False
        sql = '''SELECT 1 FROM jobs j WHERE due<=%s AND lease_until<=%s AND language=%s
            AND country IN ('''+','.join('%s' for _ in pool['countries'])+''')
            AND NOT EXISTS (SELECT 1 FROM watchlist w WHERE w.store=j.store AND w.app_id=j.app_id
                AND w.country=j.country AND w.language=j.language) LIMIT 1'''
        args = (now, now, pool['language'], *pool['countries'])
    else:
        table = {'keywords':'keyword_targets','permissions':'app_permission_targets','icons':'app_icons'}.get(lane,'observation_targets')
        sql = f'SELECT 1 FROM {table} WHERE enabled=1 AND due<=%s AND lease_until<=%s'
        args = (due_by, now)
        if table == 'observation_targets':
            sql += ' AND kind=%s'
            args += (lane,)
        if lane == 'icons':
            from .app_icons import eligible
            sql += ' AND requested=1 AND '+eligible(table)
            if cfg.get('media_scope','all')!='all':
                from .storage_policy import media_predicate
                sql+=" AND (request_mode<>'auto' OR "+media_predicate(table)+')'
        sql += ' LIMIT 1'
    return db.execute(sql,args).fetchone() is not None


def choose_batch(db, cfg):
    from .task_windows import advance,enroll_defaults
    now=time.time()
    advance(db,now)
    if blocked(db,cfg):
        enroll_defaults(db,now)
        from .storage_policy import storage_guard
        if not storage_guard(db,cfg) and db.execute("""SELECT 1 FROM collection_source_tasks WHERE enabled=1 AND due<=%s
            AND lease_until<=%s AND failures<3 AND kind IN ('aso_import','aso_report') LIMIT 1""",(time.time(),time.time())).fetchone():
            return 'sources', None
        return None, None
    with db:
        from .collection_batch import BatchWriter
        enroll_defaults(BatchWriter(db),now)
        # Serialize only the scheduling decision. HTTP happens outside this lock.
        db.execute("INSERT INTO schedules VALUES('dispatch:turn',0) ON DUPLICATE KEY UPDATE name=schedules.name")
        turn = db.execute("SELECT next_at FROM schedules WHERE name='dispatch:turn' FOR UPDATE").fetchone()['next_at']
        scores = {r['name'][9:]:r['next_at'] for r in db.execute("SELECT name,next_at FROM schedules WHERE name LIKE 'dispatch:%'").fetchall()}
        lanes=sorted(LANES,key=lambda name:scores.get(name,0))
        if cfg.get('collection_priority_mode')=='focus':
            preferred=[lane for lane in lanes if lane!='pool']
            lanes=(['pool']+preferred) if (int(turn)+1)%10==0 else (preferred+['pool'])
        now = time.time()
        priority_lanes = [lane for lane in lanes if lane != 'pool']
        # Most turns have only ordinary work. Probe each lane for either kind
        # of priority work before making a narrower pass for explicit refreshes.
        lane = next((lane for lane in priority_lanes if ready(db,cfg,lane,now,due_by=RECOVERY_DUE_MAX)), None)
        cutoff = None
        if lane is not None:
            candidates = priority_lanes[priority_lanes.index(lane):]
            urgent = next((name for name in candidates if ready(db,cfg,name,now,due_by=IMMEDIATE_DUE_MAX)), None)
            if urgent:
                lane,cutoff=urgent,IMMEDIATE_DUE_MAX
            else:
                page=next((name for name in candidates if ready(db,cfg,name,now,due_by=PAGE_DUE)),None)
                lane,cutoff=(page,PAGE_DUE) if page else (lane,RECOVERY_DUE_MAX)
        else:
            # Reserve routine turns for the daily chart backlog. Explicit
            # submissions were handled above; turn ten still serves the pool.
            if cfg.get('collection_priority_mode')=='focus' and 1 <= (int(turn)+1)%10 <= 7:
                lanes=['chart']+[name for name in lanes if name!='chart']
            lane = next((lane for lane in lanes if ready(db,cfg,lane,now)), None)
        if lane:
            db.execute("UPDATE schedules SET next_at=%s WHERE name='dispatch:turn'",(turn+1,))
            db.execute('INSERT INTO schedules VALUES(%s,%s) ON DUPLICATE KEY UPDATE next_at=VALUES(next_at)',
                       ('dispatch:'+lane,turn+1))
            return lane, cutoff
    return None, None


def choose(db, cfg):
    return choose_batch(db,cfg)[0]


def run_batch(db, cfg, lane, due_by=None):
    from .source_registry import collector_config
    cfg=collector_config(db,cfg,lane)
    if lane == 'sources':
        from .source_tasks import work
        return work(db,cfg,due_by=due_by)
    from .stores import Client
    from .keyword_stores import KeywordClient
    from .observation_stores import ObservationClient
    from .app_permissions import PermissionClient
    client = (PermissionClient if lane=='permissions' else KeywordClient if lane=='keywords' else ObservationClient if lane in ('chart','reviews','featured') else Client)(cfg,db)
    client.lineage_lane = lane
    size = cfg.get('google_rpc_batch_size',20)
    try:
        if lane=='screenshots':
            from .app_media import work
            return work(cfg,db,client,due_by=due_by)
        if lane in ('details','pool','cash_loans'):
            from .detail_batches import work_details
            return work_details(cfg,db,max(size,cfg.get('apple_lookup_batch_size',50)),client,
                                watchlist=lane=='details',managed=lane=='pool',cash_loans=lane=='cash_loans',max_requests=1,due_by=due_by)
        if lane == 'keywords':
            from .keywords import save_search
            from .target_batches import work_targets
            return work_targets(cfg,db,size,client,table='keyword_targets',resource='keywords',single='search',
                                multiple='search_many',save=save_search,max_batches=1,due_by=due_by)
        if lane in ('chart','reviews','featured'):
            from .intelligence import save_observation
            from .target_batches import work_targets
            return work_targets(cfg,db,size,client,table='observation_targets',resource='targets',single='fetch_observation',
                                multiple='fetch_observations',save=save_observation,max_batches=1,kind=lane,due_by=due_by)
        if lane == 'permissions':
            from .app_permissions import save_batch_result
            from .target_batches import work_targets
            return work_targets(cfg,db,size,client,table='app_permission_targets',resource='permissions',single='collect',
                                multiple='collect_many',save=save_batch_result,max_batches=1,due_by=due_by)
        from .app_icons import work_icons
        return work_icons(cfg,db,cfg.get('collection_batch_size',2000),client,max_requests=1,due_by=due_by)
    finally:
        client.session.close()


def dispatch_once(db, cfg, worker_id):
    from .ad_tracking import schedule_due
    name = 'collector:'+worker_id
    db.execute('INSERT INTO schedules VALUES(%s,%s) ON DUPLICATE KEY UPDATE next_at=VALUES(next_at)',(name,time.time()))
    schedule_due(db)
    lane, due_by = choose_batch(db,cfg)
    if lane is None:
        return {'processed':0,'lane':None}
    result = run_batch(db,cfg,lane,due_by)
    db.execute('INSERT INTO schedules VALUES(%s,%s) ON DUPLICATE KEY UPDATE next_at=VALUES(next_at)',(name,time.time()))
    return result | {'lane':lane}


def worker(cfg, role='collector'):
    from threading import Thread, Event
    from .rpc_coalescer import RpcCoalescer, LookupCoalescer
    coalescer=RpcCoalescer(GOOGLE_RPC_MAX)
    lookup=LookupCoalescer(APPLE_DETAIL_MAX)
    stop=Event()
    runtime=cfg | {'_batch_window':BatchWindow(),'_rpc_coalescer':coalescer,'_lookup_coalescer':lookup}
    threads=[Thread(target=_worker_loop,args=(runtime,role,stop),name=f'{role}-{i+1}',daemon=True)
             for i in range(cfg.get('collector_concurrency',2))]
    try:
        for thread in threads:thread.start()
        for thread in threads:thread.join()
    finally:
        stop.set()
        coalescer.close()
        lookup.close()


def _worker_loop(cfg, role, stop):
    from threading import current_thread
    from .collection import work_plans
    worker_id = f'{role}:{socket.gethostname()}:{os.getpid()}:{current_thread().name}'
    while not stop.is_set():
        db = None
        result = {'processed':0}
        try:
            db = connect(cfg,initialize=False)
            work_plans(db,100)
            result = dispatch_once(db,cfg,worker_id)
            if result['processed']:
                log.info('Collection batch %s %s',worker_id,result)
        except Exception as exc:
            code=exc.args[0] if exc.args and isinstance(exc.args[0],int) else '-'
            log.error('Collection batch failed: %s code=%s',type(exc).__name__,code)
        finally:
            if db is not None:
                db.close()
        if not result['processed']:
            stop.wait(5)


def status(db):
    now = time.time()
    workers = db.execute("SELECT name,next_at FROM schedules WHERE name LIKE %s AND next_at>=%s ORDER BY name",('collector:%',now-1800)).fetchall()
    return {'mode':'dynamic','workers':[{'name':r['name'][10:],'heartbeat':r['next_at']} for r in workers],
            'lanes':list(LANES)}
