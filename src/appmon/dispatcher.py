"""Shared, demand-driven batch dispatch across all configured collection workers."""
import logging
import os
import socket
import time
import pymysql

from .collection_limits import blocked, cooling_stores, store_filter
from .db import connect
from .collection_batch import PAGE_DUE, IMMEDIATE_DUE_MAX, RECOVERY_DUE_MAX
from .batch_limits import APPLE_DETAIL_MAX,GOOGLE_RPC_MAX,BatchWindow,keyword_batch_size

log = logging.getLogger(__name__)
LANES = ('details', 'keywords', 'chart', 'reviews', 'featured', 'permissions', 'icons', 'screenshots', 'pool', 'sources', 'cash_loans')


def ready(db, cfg, lane, now, *, due_by=None, cooling=None):
    due_by = now if due_by is None else due_by
    if lane=='screenshots':
        from .app_media import candidates
        return next(candidates(db,now,due_by,cooling=cooling),None) is not None
    if lane == 'sources':
        from .source_tasks import admitted, LOCAL_TASKS
        scope=store_filter(db,now,cooling=cooling,allow=LOCAL_TASKS)
        return db.execute(f'SELECT 1 FROM collection_source_tasks WHERE {admitted()} AND enabled=1 AND due<=%s AND lease_until<=%s AND failures<3 {scope} LIMIT 1',(due_by,now)).fetchone() is not None
    if lane == 'cash_loans':
        from .cash_loans import PENDING_JOBS, PENDING
        sql = f'SELECT 1 FROM {PENDING_JOBS} WHERE {PENDING} AND j.due<=%s AND j.lease_until<=%s'
        args = (due_by, now)
    elif lane == 'details':
        sql = '''SELECT 1 FROM watchlist w JOIN jobs j USING(store,app_id,country,language)
            WHERE w.enabled=1 AND j.due<=%s AND j.lease_until<=%s'''
        args = (due_by, now)
    elif lane == 'pool':
        from .pipelines import configured
        enabled, pool = configured(db, cfg, 'pool')
        if not enabled:
            return False
        sql = '''SELECT 1 FROM jobs j WHERE due<=%s AND lease_until<=%s AND language=%s
            AND country IN ('''+','.join('%s' for _ in pool['countries'])+''')
            AND NOT EXISTS (SELECT 1 FROM watchlist w WHERE w.store=j.store AND w.app_id=j.app_id
                AND w.country=j.country AND w.language=j.language)'''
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
    column='j.store' if lane in ('cash_loans','details','pool') else 'store'
    return db.execute(sql+store_filter(db,now,column,cooling=cooling)+' LIMIT 1',args).fetchone() is not None


def defer_lane(db,lane,exc):
    code=exc.args[0] if exc.args and isinstance(exc.args[0],int) else '-'
    log.error('Collection lane %s failed: %s code=%s',lane,type(exc).__name__,code)
    db.execute('''INSERT INTO schedules VALUES(%s,%s)
        ON DUPLICATE KEY UPDATE next_at=GREATEST(schedules.next_at,VALUES(next_at))''',('dispatch-retry:'+lane,time.time()+60))


def preferred_batch(lanes,turn,focus,available):
    if focus:
        preferred=[lane for lane in lanes if lane!='pool']
        lanes=(['pool']+preferred) if (int(turn)+1)%10==0 else (preferred+['pool'])
    priority_lanes=[lane for lane in lanes if lane!='pool']
    lane=next((lane for lane in priority_lanes if available(lane,RECOVERY_DUE_MAX)),None)
    if lane is not None:
        candidates=priority_lanes[priority_lanes.index(lane):]
        for cutoff in (IMMEDIATE_DUE_MAX,PAGE_DUE):
            urgent=next((name for name in candidates if available(name,cutoff)),None)
            if urgent:return urgent,cutoff
        recovery=next((name for name in candidates if available(name,RECOVERY_DUE_MAX)),None)
        if recovery:return recovery,RECOVERY_DUE_MAX
    if focus and 1<=(int(turn)+1)%10<=7:
        lanes=['chart']+[name for name in lanes if name!='chart']
    return next((name for name in lanes if available(name,None)),None),None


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
    from .collection_batch import BatchWriter
    cooling=cooling_stores(db,now)
    failed={r['name'].split(':',1)[1] for r in db.execute(
        "SELECT name FROM schedules WHERE name LIKE 'dispatch-retry:%%' AND next_at>%s",(now,)).fetchall()}
    probes={}
    def available(lane,cutoff):
        if lane in failed:return False
        key=lane,cutoff
        if key not in probes:
            try:probes[key]=ready(db,cfg,lane,now,due_by=cutoff,cooling=cooling)
            except (pymysql.MySQLError,TimeoutError) as exc:
                defer_lane(db,lane,exc)
                failed.add(lane)
                return False
        return probes[key]

    # Readiness can span several pages. Other dispatchers can reserve turns
    # while we are probing. Reorder the cached probes if a peer wins our turn.
    while True:
        scores={r['name'][9:]:r['next_at'] for r in db.execute(
            "SELECT name,next_at FROM schedules WHERE name LIKE 'dispatch:%'").fetchall()}
        turn=scores.get('turn',0)
        lanes=sorted(LANES,key=lambda name:scores.get(name,0))
        lane,cutoff=preferred_batch(lanes,turn,cfg.get('collection_priority_mode')=='focus',available)
        with db:
            enroll_defaults(BatchWriter(db),now)
            if lane is None:return None,None
            db.execute("INSERT INTO schedules VALUES('dispatch:turn',0) ON DUPLICATE KEY UPDATE name=schedules.name")
            if not db.execute("UPDATE schedules SET next_at=%s WHERE name='dispatch:turn' AND next_at=%s",(turn+1,turn)).rowcount:
                continue
            db.execute('INSERT INTO schedules VALUES(%s,%s) ON DUPLICATE KEY UPDATE next_at=VALUES(next_at)',
                       ('dispatch:'+lane,turn+1))
            return lane, cutoff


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
    size = keyword_batch_size(cfg) if lane=='keywords' else cfg.get('google_rpc_batch_size',20)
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
    try:result=run_batch(db,cfg,lane,due_by)
    except (pymysql.MySQLError,TimeoutError) as exc:
        defer_lane(db,lane,exc)
        result={'processed':0,'error':1}
    db.execute('INSERT INTO schedules VALUES(%s,%s) ON DUPLICATE KEY UPDATE next_at=VALUES(next_at)',(name,time.time()))
    return result | {'lane':lane}


def worker(cfg, role='collector'):
    from threading import Thread, Event
    from .rpc_coalescer import RpcCoalescer, LookupCoalescer
    concurrency=cfg.get('collector_concurrency',2)
    if role=='keywords':
        concurrency=cfg.get('keyword_collector_concurrency',concurrency)
    coalescer=RpcCoalescer(GOOGLE_RPC_MAX,workers=concurrency if role=='keywords' else 1)
    lookup=LookupCoalescer(APPLE_DETAIL_MAX)
    stop=Event()
    runtime=cfg | {'_batch_window':BatchWindow(),'_rpc_coalescer':coalescer,'_lookup_coalescer':lookup}
    threads=[Thread(target=_worker_loop,args=(runtime,role,stop),name=f'{role}-{i+1}',daemon=True)
             for i in range(concurrency)]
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
