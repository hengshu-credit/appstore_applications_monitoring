"""Live, database-coordinated request admission; no future slots are pre-booked."""
import json
import math
import time
from email.utils import parsedate_to_datetime
from .db import dump

NAME = 'request-limits'
TRANSIENT_BACKOFF_SECONDS = 60


def settings(db, cfg):
    defaults = dict(global_interval_seconds=cfg.get('global_interval_seconds', 1.5),
                    google_interval_seconds=cfg['google_interval_seconds'],
                    apple_interval_seconds=cfg['apple_interval_seconds'],
                    cooldown_seconds=cfg.get('cooldown_seconds', 900),
                    daily_request_limit=cfg.get('daily_request_limit',0), paused=False)
    row = db.execute('SELECT settings FROM collection_controls WHERE name=%s', (NAME,)).fetchone()
    return defaults | (json.loads(row['settings']) if row else {})


def save(db, cfg, value):
    old = settings(db, cfg)
    if set(value) - set(old):
        raise ValueError('未知控频配置')
    result = old | value
    if type(result['paused']) is not bool:
        raise ValueError('暂停状态须为布尔值')
    for key in set(old) - {'paused'}:
        v = result[key]
        if key=='daily_request_limit':
            if type(v) is not int or not 0<=v<=10000000:
                raise ValueError('每日请求预算须为0–10000000的整数，0表示不限')
            continue
        low, high = (60, 86400) if key == 'cooldown_seconds' else (0.1, 3600)
        if type(v) not in (int,float) or not math.isfinite(v) or not low <= v <= high:
            raise ValueError(f'{key} 须在 {low}–{high} 秒之间')
    db.execute('''INSERT INTO collection_controls VALUES(%s,%s,%s)
        ON DUPLICATE KEY UPDATE settings=JSON_MERGE_PATCH(collection_controls.settings,VALUES(settings)),updated_at=VALUES(updated_at)''',
        (NAME, dump(value), time.time()))
    return settings(db,cfg)


def admission(db, cfg, store, ticket=None):
    if store not in ('google','apple'):
        raise ValueError('未知商店')
    from .storage_policy import storage_guard
    if 'data_dir' in cfg and storage_guard(db,cfg):return None
    with db:
        # Always lock global first, so separate processes cannot admit a burst.
        keys = ('rate:global', 'rate:'+store)
        for key in keys:
            # Acquire an exclusive lock directly; INSERT IGNORE's shared duplicate
            # lock can deadlock when multiple workers later upgrade to FOR UPDATE.
            db.execute('INSERT INTO schedules VALUES(%s,0) ON DUPLICATE KEY UPDATE name=schedules.name', (key,))
        rows = [db.execute('SELECT next_at FROM schedules WHERE name=%s FOR UPDATE',(k,)).fetchone() for k in keys]
        limits = settings(db, cfg)
        if limits['paused']:
            return None
        now = time.time()
        delay = max(0, *(r['next_at']-now for r in rows))
        if ticket:
            db.execute('DELETE FROM collection_request_waiters WHERE expires_at<=%s',(now,))
            db.execute('''INSERT INTO collection_request_waiters(token,store,expires_at) VALUES(%s,%s,%s)
                ON DUPLICATE KEY UPDATE expires_at=VALUES(expires_at)''',(ticket,store,now+30))
            if not delay:
                rates={r['name'][5:]:r['next_at'] for r in db.execute("SELECT name,next_at FROM schedules WHERE name IN ('rate:apple','rate:google')").fetchall()}
                eligible=[s for s in ('apple','google') if rates.get(s,0)<=now]
                head=db.execute('SELECT token FROM collection_request_waiters WHERE store IN ('+','.join('%s' for _ in eligible)+') ORDER BY id LIMIT 1',eligible).fetchone()
                if head and head['token']!=ticket:return 0.25
        if delay:
            return delay
        day = int(now//86400)*86400
        for key in ('quota:day','quota:used'):
            db.execute('INSERT IGNORE INTO schedules VALUES(%s,0)',(key,))
        quota_day = db.execute("SELECT next_at FROM schedules WHERE name='quota:day'").fetchone()['next_at']
        if quota_day != day:
            db.execute("UPDATE schedules SET next_at=%s WHERE name='quota:day'",(day,))
            db.execute("UPDATE schedules SET next_at=0 WHERE name='quota:used'")
        used = db.execute("SELECT next_at FROM schedules WHERE name='quota:used'").fetchone()['next_at']
        if limits['daily_request_limit'] and used>=limits['daily_request_limit']:
            return day+86400-now
        if delay == 0:
            for key, interval in zip(keys, (limits['global_interval_seconds'],limits[store+'_interval_seconds'])):
                db.execute('UPDATE schedules SET next_at=%s WHERE name=%s',(now+interval,key))
            db.execute("UPDATE schedules SET next_at=next_at+1 WHERE name='quota:used'")
            if ticket:db.execute('DELETE FROM collection_request_waiters WHERE token=%s',(ticket,))
        return delay


def withdraw(db,ticket):
    if db is None:return
    import pymysql
    try:db.execute('DELETE FROM collection_request_waiters WHERE token=%s',(ticket,))
    except pymysql.MySQLError:
        # A lost connection cannot clean up; the short heartbeat expiry releases the slot.
        pass


def retry_after_seconds(value):
    try:
        seconds = float(value)
    except (ValueError, TypeError):
        try:
            stamp = parsedate_to_datetime(value)
            if stamp.tzinfo is None:
                return 0
            seconds = stamp.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return 0
    return max(0, seconds) if math.isfinite(seconds) else 0


def cooldown(db, cfg, store, retry_after, *, shared=True):
    # A rejection at the shared egress holds both stores. Transient failures
    # keep a separate marker so workers can skip queued work for that store.
    keys = ('rate:global', 'rate:'+store) if shared else ('rate:'+store, 'backoff:'+store)
    delay = max(settings(db,cfg)['cooldown_seconds'] if shared else TRANSIENT_BACKOFF_SECONDS, retry_after)
    until = time.time()+delay
    with db:
        for key in keys:
            db.execute('''INSERT INTO schedules VALUES(%s,%s)
                ON DUPLICATE KEY UPDATE next_at=GREATEST(schedules.next_at,VALUES(next_at))''',
                (key,until))
    return delay


def cooling_stores(db, now):
    return {r['name'][8:] for r in db.execute(
        "SELECT name FROM schedules WHERE name IN ('backoff:apple','backoff:google') AND next_at>%s", (now,)).fetchall()}


def store_filter(db, now, column='store', *, cooling=None, allow=None):
    cooling = cooling_stores(db,now) if cooling is None else cooling
    if not cooling:
        return ''
    other = 'apple' if 'google' in cooling else 'google'
    available = '0=1' if len(cooling)==2 else f"{column}='{other}'"
    return f' AND ({available} OR {allow})' if allow else ' AND '+available


def blocked(db, cfg):
    """Avoid leasing a backlog while a global pause, long cooldown or budget blocks HTTP."""
    from .storage_policy import storage_guard
    if 'data_dir' in cfg and storage_guard(db,cfg):return True
    limits = settings(db,cfg)
    if limits['paused']:
        return True
    rows = {r['name']:r['next_at'] for r in db.execute(
        "SELECT name,next_at FROM schedules WHERE name IN ('rate:global','quota:day','quota:used')").fetchall()}
    now = time.time()
    # Lease just before the shared slot becomes available, rather than holding
    # whole batches and producing rate-wait logs throughout a long cooldown.
    prefetch=max(1,min(10,cfg.get('lease_seconds',600)-2*cfg['timeout_seconds']))
    return (rows.get('rate:global',0)-now > prefetch
            or bool(limits['daily_request_limit'] and rows.get('quota:day')==int(now//86400)*86400
                    and rows.get('quota:used',0)>=limits['daily_request_limit']))
