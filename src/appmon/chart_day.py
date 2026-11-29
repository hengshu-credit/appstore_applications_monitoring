"""One-off storefront chart coverage for a Shanghai calendar day."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from itertools import islice
from math import ceil
import json
import time
import uuid

from . import cash_loans, collection_limits
from .chart_enrichment import matrix
from .charts import CHART_DEPTH
from .collection_batch import BatchWriter
from .db import dump, key as market_key
from .intelligence import save_observation
from .observation_stores import ObservationClient
from .source_registry import collector_config
from .stores import CollectionDeferred, FetchError

SHANGHAI = timezone(timedelta(hours=8))
FIELDS = ('store','country','language','collection','category')
LEGACY_NO_CHART = 'Google HTTP 200: no chart block in identified RPC response'


def today():
    return datetime.now(SHANGHAI).date()


def bounds(day):
    start = datetime.combine(day, datetime.min.time(), SHANGHAI)
    return start.timestamp(), (start+timedelta(days=1)).timestamp()


def scope_keys(scope, store):
    for key in matrix():
        platform, _, _, _, category = key
        if store != 'all' and platform != store:
            continue
        section = 'national' if not category else 'finance' if category == cash_loans.FINANCE[platform] else 'other'
        if scope in ('all', section) or scope == 'priority' and section in ('national', 'finance'):
            yield key


def daily_results(db, day):
    """Any valid sample covers its day even if a later attempt failed."""
    rows = db.execute("""SELECT t.store,t.country,t.language,t.collection,t.category,r.outcome,r.error
        FROM observation_runs r JOIN observation_targets t ON t.id=r.target_id
        WHERE t.kind='chart' AND r.observed_at>=%s AND r.observed_at<%s""", bounds(day)).fetchall()
    covered = {}
    for row in rows:
        key = tuple(row[k] for k in FIELDS)
        if row['outcome'] == 'ok':
            covered[key] = 'observed'
        elif row['outcome'] == 'unavailable' or row['error'] == LEGACY_NO_CHART:
            covered.setdefault(key, 'unavailable')
    return covered


def plan(db, cfg, day, scope, store, *, covered=None):
    covered = daily_results(db,day) if covered is None else covered
    scopes = defaultdict(Counter)
    markets = Counter()
    for key in scope_keys(scope,store):
        state = covered.get(key,'missing')
        scopes[key[0]][state] += 1
        if state == 'missing':
            markets[key[:3]] += 1
    limits = collection_limits.settings(db,cfg)
    batch = collector_config(db,cfg,'chart')['google_rpc_batch_size']
    calls = Counter()
    for (platform,_,_), n in markets.items():
        calls[platform] += n if platform=='apple' else ceil(n/batch)
    seconds = max([sum(calls.values()) * limits['global_interval_seconds']] +
                  [n * limits[s+'_interval_seconds'] for s,n in calls.items()])
    remaining = max(0,min(86400,int(bounds(day)[1]-time.time())))
    observed_rates = db.execute("""SELECT target_key,COUNT(*) requests FROM collection_logs
        WHERE resource='http' AND event='response' AND target_key IN ('rss','google')
        AND created_at>=%s AND JSON_UNQUOTE(JSON_EXTRACT(details,'$.lane'))='chart'
        GROUP BY target_key""",(time.time()-3600,)).fetchall()
    per_hour = {r['target_key']:r['requests'] for r in observed_rates}
    quota = limits['daily_request_limit']
    counters = {r['name']:r['next_at'] for r in db.execute(
        "SELECT name,next_at FROM schedules WHERE name IN ('quota:day','quota:used')").fetchall()}
    used = int(counters.get('quota:used',0)) if counters.get('quota:day')==int(time.time()//86400)*86400 else 0
    return dict(day=day.isoformat(),timezone='Asia/Shanghai',scope=scope,
                stores={s:dict(expected=sum(counts.values()), observed=counts['observed'],
                    unavailable=counts['unavailable'],missing=counts['missing'],
                    minimum_requests=calls[s],chart_http_last_hour=per_hour.get('rss' if s=='apple' else 'google',0))
                    for s,counts in scopes.items()},
                minimum_seconds=ceil(seconds),remaining_day_seconds=remaining,
                exceeds_time_budget=seconds>remaining,
                remaining_requests_this_utc_day=max(0,quota-used) if quota else None,
                note='请求下限按当前共享限速和可合并的市场计算；实际还受其他任务、冷却和网络耗时影响。')


def claim(db, keys, day, lease):
    token = uuid.uuid4().hex
    targets = []
    with db:
        for key in sorted(keys):
            db.execute("""INSERT INTO observation_targets(kind,app_id,store,country,language,collection,category,depth,enabled)
                VALUES('chart','',%s,%s,%s,%s,%s,%s,0) ON DUPLICATE KEY UPDATE id=observation_targets.id""",
                (*key,CHART_DEPTH[key[0]]))
            t = db.execute("""SELECT * FROM observation_targets WHERE kind='chart' AND app_id='' AND store=%s
                AND country=%s AND language=%s AND collection=%s AND category=%s FOR UPDATE""",key).fetchone()
            if t['lease_until'] > time.time():
                continue
            if db.execute("""SELECT 1 FROM observation_runs WHERE target_id=%s AND observed_at>=%s AND observed_at<%s
                AND (outcome IN ('ok','unavailable') OR error=%s) LIMIT 1""",(t['id'],*bounds(day),LEGACY_NO_CHART)).fetchone():
                continue
            if t['failures'] and t['due']>time.time() and t['enabled']:
                continue
            if not t['enabled'] and t['failures'] and t['latest_attempt_id']:
                last = db.execute('SELECT observed_at FROM observation_runs WHERE id=%s',(t['latest_attempt_id'],)).fetchone()
                if last and last['observed_at']+min(86400,60*2**min(10,t['failures']))>time.time():
                    continue
            db.execute('UPDATE observation_targets SET token=%s,lease_until=%s WHERE id=%s',(token,time.time()+lease,t['id']))
            targets.append(t | dict(token=token,depth=CHART_DEPTH[key[0]]))
    return targets


def collect(db,cfg,scope,store,max_batches,client=None):
    if type(max_batches) is not int or max_batches<1:
        raise ValueError('批次数必须大于零')
    day = today()
    cfg = collector_config(db,cfg,'chart')
    covered = daily_results(db,day)
    groups = defaultdict(list)
    for key in scope_keys(scope,store):
        if key not in covered:
            groups[key[:3]].append(key)
    # Interleave stores and markets; finish priority boards before other categories.
    batches = []
    for market, keys in groups.items():
        size = 1 if market[0]=='apple' else cfg['google_rpc_batch_size']
        for tier in (0,1):
            candidates = iter(k for k in keys if int(k[-1] not in ('','6015','FINANCE'))==tier)
            for n in range(len(keys)):
                part = list(islice(candidates,size))
                if not part:break
                batches.append((tier,n,market[1],market[0],part))
    counts = dict(batches=0,saved=0,errors=0,unavailable=0,deferred=0,stale=0)
    owned = client is None
    client = client or ObservationClient(cfg,db)
    client.lineage_lane = 'chart'
    excluded_stores = collection_limits.cooling_stores(db,time.time())
    try:
        for *_,keys in sorted(batches):
            if keys[0][0] in excluded_stores:continue
            if counts['batches']>=max_batches or today()!=day or collection_limits.blocked(db,cfg):break
            targets = claim(db,keys,day,max(900,cfg['lease_seconds']))
            if not targets:continue
            ids = tuple(t['id'] for t in targets)
            def guard():
                if today()!=day or db.execute("""SELECT COUNT(*) n FROM observation_targets WHERE id IN %s
                    AND token=%s AND lease_until>%s""",(ids,targets[0]['token'],time.time())).fetchone()['n']!=len(ids):
                    raise CollectionDeferred('补采窗口或租约已结束',1)
            client.request_guard = guard
            counts['batches'] += 1
            try:
                try:
                    guard()
                    results = client.fetch_observations(targets) if targets[0]['store']=='google' else [client.fetch_observation(targets[0])]
                except FetchError as exc:
                    results = [exc]*len(targets)
                observed_at = time.time()
                for t,result in zip(targets,results,strict=True):
                    if isinstance(result,CollectionDeferred) or observed_at>=bounds(day)[1]:
                        counts['deferred'] += 1
                        continue
                    failed = isinstance(result,FetchError)
                    with db:
                        saved = save_observation(BatchWriter(db),cfg,t,error=result if failed else None,
                                                 result=None if failed else result,now=observed_at)
                        if saved and not t['enabled']:
                            db.execute('UPDATE observation_targets SET due=%s WHERE id=%s AND enabled=0',(t['due'],t['id']))
                    if not saved:
                        counts['stale'] += 1
                    elif failed:
                        counts['errors'] += 1
                    elif getattr(result,'outcome','ok')=='unavailable':
                        counts['unavailable'] += 1
                    else:
                        counts['saved'] += 1
            finally:
                db.execute('UPDATE observation_targets SET token=NULL,lease_until=0 WHERE token=%s AND id IN %s',(targets[0]['token'],ids))
            excluded_stores = collection_limits.cooling_stores(db,time.time())
    finally:
        if owned:client.session.close()
    return counts


def replay_finance(db,day):
    seen = queued = evaluated = added = 0
    fresh_since = time.time()-86400
    for store,category in cash_loans.FINANCE.items():
        rows = db.execute("""SELECT DISTINCT t.country,t.language,o.item_id app_id FROM observation_targets t
            JOIN observation_runs r ON r.target_id=t.id JOIN observation_items o ON o.run_id=r.id
            WHERE t.kind='chart' AND t.store=%s AND t.category=%s AND r.outcome='ok'
            AND r.observed_at>=%s AND r.observed_at<%s ORDER BY t.country,t.language,o.item_id""",
            (store,category,*bounds(day))).fetchall()
        markets = defaultdict(list)
        for row in rows:markets[row['country'],row['language']].append(row['app_id'])
        seen += len(rows)
        for (country,language),ids in markets.items():
            target = dict(store=store,country=country,language=language)
            for offset in range(0,len(ids),500):
                batch = ids[offset:offset+500]
                with db:
                    existing = {r['app_id'] for r in db.execute("""SELECT app_id FROM cash_loan_checks WHERE store=%s
                        AND country=%s AND language=%s AND app_id IN %s""",(store,country,language,tuple(batch))).fetchall()}
                    missing = [dict(app_id=i) for i in batch if i not in existing]
                    if missing:
                        cash_loans.queue(db,target,missing)
                        queued += len(missing)
                    # The detail worker owns active leases. Reuse only verified,
                    # recent local-market details whose job is available to us.
                    fresh = db.execute("""SELECT j.store,j.app_id,j.country,j.language,l.last_success,l.payload
                        FROM jobs j JOIN listings l USING(store,app_id,country,language)
                        JOIN cash_loan_checks c USING(store,app_id,country,language)
                        LEFT JOIN watchlist w USING(store,app_id,country,language)
                        WHERE j.store=%s AND j.country=%s AND j.language=%s AND j.app_id IN %s
                        AND c.state='pending' AND j.failures=0 AND j.lease_until<=%s AND (w.id IS NULL OR w.enabled=1)
                        AND l.state='available' AND l.last_success>=%s AND l.payload IS NOT NULL
                        ORDER BY j.app_id FOR UPDATE SKIP LOCKED""",(store,country,language,tuple(batch),time.time(),fresh_since)).fetchall()
                    for row in fresh:
                        evaluated += 1
                        match = cash_loans.evidence(store,json.loads(row['payload']))
                        now = time.time()
                        if match and cash_loans.include(db,row,now):
                            match['detail_observed_at'] = row['last_success']
                            db.execute("""INSERT INTO events(store,app_id,country,language,observed_at,kind,changes)
                                VALUES(%s,%s,%s,%s,%s,'cash_loan_added',%s)""",(*market_key(row),now,dump(match)))
                            added += 1
                        cash_loans.finish(db,market_key(row))
    return dict(day=day.isoformat(),market_targets=seen,queued=queued,reused_details=evaluated,added_to_group=added)
