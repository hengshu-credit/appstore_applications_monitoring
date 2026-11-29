"""Durable public observations, watchlists and non-estimated competitor evidence."""
import hashlib
import json
import math
import re
import time
import uuid

from .collection_batch import defer_single, pending_due_on_insert, target_settings_update
from .collection_limits import store_filter
from .db import add_apps, dump
from . import listing_status
from .ingest import valid_id, disk_check
from .keywords import observation, comparable, app_coverage
from .locales import validate_market
from .monitor import raw_save, save_result
from .stores import Client, CollectionDeferred, FetchError
from .catalog import BY_ID


def market(value, require_app=True):
    v = validate_market(value)
    app_id = str(value.get("app_id", ""))
    if require_app and not valid_id(v["store"], app_id):
        raise ValueError("Invalid app ID for this store")
    return v | {"app_id":app_id}


def hours(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or not 0.25 <= value <= 8760:
        raise ValueError("refresh_hours must be between 0.25 and 8760")
    return value


def text(value, limit=120):
    if not isinstance(value, str) or not value.strip() or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(f"Expected text of 1-{limit} characters")
    return value.strip()


def watch(db, value, merge_existing=False, *, initial_due=0, record_page=True):
    m = market(value)
    group = text(value.get("group_name", "重点应用"))
    interval = hours(value.get("refresh_hours", 24))
    with db:
        add_apps(db, [(m["store"], m["app_id"], None, None)], "watchlist")
        update = 'refresh_hours=LEAST(watchlist.refresh_hours,VALUES(refresh_hours))' if merge_existing else 'group_name=VALUES(group_name),refresh_hours=VALUES(refresh_hours)'
        db.execute('''INSERT INTO watchlist(store,app_id,country,language,group_name,refresh_hours,created_at)
            VALUES(%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE '''+update,
                   (m["store"], m["app_id"], m["country"], m["language"], group, interval, time.time()))
        db.execute('''INSERT INTO jobs(store,app_id,country,language,due) VALUES(%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE due='''+pending_due_on_insert('jobs'),
                   (m["store"], m["app_id"], m["country"], m["language"], initial_due))
        if initial_due<0 and record_page:
            from .task_windows import page_submitted
            key=tuple(m[k] for k in ('store','app_id','country','language'))
            identifier=db.execute('SELECT id FROM watchlist WHERE store=%s AND app_id=%s AND country=%s AND language=%s',key).fetchone()['id']
            page_submitted(db,'watchlist',[identifier])
    return m | {"group_name": group, "refresh_hours": interval}


def add_observation_target(db, value, preserve_existing=False, merge_existing=False, *, initial_due=0, record_page=True):
    kind = value.get("kind")
    if kind not in ("chart", "reviews", "featured"):
        raise ValueError("kind must be chart, reviews or featured")
    m = market(value, kind == "reviews")
    m["app_id"] = m["app_id"] if kind == "reviews" else ""
    collection = value.get("collection", "top-free") if kind == "chart" else ""
    if kind=='chart':
        from .charts import definition
        collection=definition(m['store'],collection)['base_collection']
    category = value.get("category", "") if kind == "chart" else ""
    if kind=='chart' and category and not definition(m['store'],collection)['category_supported']:
        raise ValueError('该商店公开新应用榜仅支持总榜，请选择全部分类')
    if kind == "featured" and m["store"] != "apple":
        raise ValueError("Featured observations currently support Apple Today")
    if collection not in ("", "top-free", "top-paid", "top-grossing", "new-free", "new-paid", "trending"):
        raise ValueError("Unknown chart collection")
    if not isinstance(category, str) or not re.fullmatch(r"[A-Za-z0-9_]{0,64}", category):
        raise ValueError("Invalid category identifier")
    if m["store"] == "apple" and category and not category.isdigit():
        raise ValueError("Apple categories use numeric genre IDs")
    if category and category != ('APPLICATION' if m['store']=='google' else ''):
        if category not in BY_ID[m['store']] or BY_ID[m['store']][category]['legacy']:
            raise ValueError('请选择该商店当前支持的官方分类')
    from .charts import CHART_DEPTH
    depth = value.get("depth", CHART_DEPTH[m["store"]] if kind=="chart" else 100)
    if type(depth) is not int or not 1 <= depth <= 500:
        raise ValueError("depth must be an integer from 1 to 500")
    interval = hours(value.get("refresh_hours", 24))
    identity = (kind, m["store"], m["app_id"], m["country"], m["language"], collection, category)
    with db:
        update = target_settings_update('observation_targets',initial_due,merge_existing,preserve_existing)
        db.execute('''INSERT INTO observation_targets(kind,store,app_id,country,language,collection,category,depth,refresh_hours,due)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON DUPLICATE KEY UPDATE '''+update,
                   (*identity, depth, interval, initial_due))
        row = db.execute('''SELECT id FROM observation_targets WHERE kind=%s AND store=%s AND app_id=%s
            AND country=%s AND language=%s AND collection=%s AND category=%s''', identity).fetchone()
        if initial_due<0 and record_page:
            from .task_windows import page_submitted
            page_submitted(db,'targets',[row['id']])
    return row


def claim_observation(db, lease_seconds, now=None, target_id=None, refresh=False):
    now = time.time() if now is None else now
    if refresh and target_id is None:raise ValueError('立即采集需要指定榜单目标')
    where='enabled=1 AND lease_until<=%s'+store_filter(db,now);args=[now]
    if not refresh:where+=' AND due<=%s';args.append(now)
    if target_id is not None:where+=' AND id=%s';args.append(target_id)
    with db:
        row = db.claim('SELECT * FROM observation_targets WHERE '+where+' ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED',args).fetchone()
        if not row:
            return None
        from .task_windows import before_claim
        if not before_claim(db,'targets',[row],now):return None
        row["token"] = uuid.uuid4().hex
        db.execute("UPDATE observation_targets SET token=%s,lease_until=%s WHERE id=%s",
                   (row["token"], now + lease_seconds, row["id"]))
        return row


def save_observation(db, cfg, target, result=None, error=None, now=None):
    now = time.time() if now is None else now
    if (result is None) == (error is None):
        raise ValueError("Provide one result or error")
    outcome = result.outcome if result else "error"
    coverage = result.coverage if result else "unknown"
    if error and target["kind"]=="chart":
        from .observation_stores import ChartFormatError
        details=getattr(error,'details',{})
        if isinstance(error,ChartFormatError) or details.get('stage')=='response_parse':
            coverage = "chart_schema_error"
        elif details.get("stage")=="http_request" or details.get("status_code"):
            coverage = "chart_request_error"
    if result:
        seen = set()
        for item in result.items:
            item_id = item.get("id")
            if not isinstance(item_id, str) or not item_id.isascii() or not 1 <= len(item_id) <= 512 or item_id in seen:
                raise ValueError("Duplicate or invalid observation item ID")
            seen.add(item_id)
            if target["kind"] == "reviews" and (len(item_id) > 255 or type(item.get("rating")) is not int or not 1 <= item["rating"] <= 5):
                raise ValueError("Invalid review")
        if len(result.items) > target["depth"]:
            raise ValueError("Observation exceeds configured depth")
    from .storage_policy import archive_raw
    raw = archive_raw(db,cfg,target['store'],[target.get('app_id')]+[i.get('app_id') for i in result.items]+
        [a for i in result.items for a in i.get('app_ids',[])],result.raw) if result else None
    with db:
        current = db.execute("SELECT * FROM observation_targets WHERE id=%s AND token=%s FOR UPDATE",
                             (target["id"], target["token"])).fetchone()
        if current is None:
            return False
        failures = current["failures"] + 1 if error else 0
        due = now + (max(min(86400, 60 * 2 ** min(failures, 10)), getattr(error, "retry_after", 0))
                     if error else current["refresh_hours"] * 3600)
        if not error and target['kind']=='chart' and current['refresh_hours']==24:
            from .charts import daily_slot
            due=daily_slot(target['store'],target['country'],target['collection'],now)+86400
        if not error and current['depth']>target['depth']:
            due = now
        if outcome=="unavailable":
            due = now + max(24,current["refresh_hours"])*3600
        db.execute('''INSERT INTO observation_runs(target_id,observed_at,outcome,source,parser_version,coverage,
            returned_count,raw_path,error) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s)''',
                   (target["id"], now, outcome, result.source if result else target["store"],
                    result.parser_version if result else "observations-v1", coverage,
                    len(result.items) if outcome=="ok" else None, raw, str(error) if error else None))
        run_id = db.cursor.lastrowid
        if result and target['kind']=='chart':
            from .charts import sample_day, ordered_ids_sha256
            digest=ordered_ids_sha256(item['id'] for item in result.items) if outcome=='ok' else None
            db.execute('''INSERT INTO chart_samples(run_id,sample_day,requested_depth,upstream_updated_at,ordered_ids_sha256)
                VALUES(%s,%s,%s,%s,%s)''',(run_id,sample_day(now),result.requested_depth,result.upstream_updated_at,digest))
        if outcome=="ok":
            if result.items:
                db.executemany("INSERT INTO observation_items VALUES(%s,%s,%s,%s)",
                               [(run_id,item['id'],i,dump(item)) for i,item in enumerate(result.items,1)])
            if target['kind']=='reviews' and result.items:
                db.executemany('''INSERT INTO reviews VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON DUPLICATE KEY UPDATE rating=VALUES(rating),content=VALUES(content),title=VALUES(title),
                        version=VALUES(version),published_at=VALUES(published_at),last_seen=VALUES(last_seen),payload=VALUES(payload)''',
                    [(target['store'],target['app_id'],target['country'],target['language'],item['id'],
                      item['rating'],item.get('content',''),item.get('title'),item.get('version'),item.get('published_at'),now,now,dump(item))
                     for item in result.items])
            elif target['kind']!='reviews':
                apps = [item for item in result.items if valid_id(target['store'],item.get('app_id',''))]
                if apps:
                    add_apps(db,[(target['store'],item['app_id'],item.get('name'),target['category'] or None) for item in apps],
                             f"{target['kind']}:{target['id']}",now)
                    from . import cash_loans
                    if target['kind']=='chart' and target['category']==cash_loans.FINANCE[target['store']]:
                        cash_loans.queue(db, target, apps)
                    from .app_icons import remember_many
                    remember_many(db,[((target['store'],item['app_id'],target['country'],target['language']),
                                       item.get('name'),item.get('icon')) for item in apps])
            db.execute('''UPDATE observation_targets SET previous_success_id=latest_success_id,
                latest_success_id=%s WHERE id=%s''', (run_id, target["id"]))
        db.execute('''UPDATE observation_targets SET latest_attempt_id=%s,failures=%s,last_error=%s,
            due=%s,lease_until=0,token=NULL WHERE id=%s''',
                   (run_id, failures, str(error) if error else None, due, target["id"]))
    return True


def observation_report(db, target_id, run_id=None):
    target = db.execute("SELECT * FROM observation_targets WHERE id=%s", (target_id,)).fetchone()
    if not target:
        raise ValueError("Unknown observation target")
    def run(identifier):
        return db.execute("SELECT * FROM observation_runs WHERE id=%s AND target_id=%s", (identifier, target_id)).fetchone() if identifier else None
    current = run(run_id or target["latest_success_id"])
    if run_id and not current:
        raise ValueError("Unknown run for target")
    previous = (db.execute("SELECT * FROM observation_runs WHERE target_id=%s AND id<%s AND outcome='ok' ORDER BY id DESC LIMIT 1",
                           (target_id, current["id"])).fetchone() if current else None)
    def items(r):
        return [json.loads(x["payload"]) | {"position": x["position"]} for x in db.execute(
            "SELECT * FROM observation_items WHERE run_id=%s ORDER BY position", (r["id"],)).fetchall()] if r else []
    rows, old_rows = items(current), items(previous) if comparable(current, previous) else []
    old = {x["id"]: x for x in old_rows}
    for row in rows:
        before = old.get(row["id"])
        row.update(previous_position=before["position"] if before else None,
                   change=before["position"] - row["position"] if before else None,
                   status="observed" if before or not previous else "entered_observed_range")
    seen = {x["id"] for x in rows}
    return {"target": {k: v for k, v in target.items() if k != "token"}, "latest_success": current,
            "latest_attempt": run(target["latest_attempt_id"]), "previous_success": previous,
            "stale": not current or bool(target["failures"]) or time.time() >= current["observed_at"] + target["refresh_hours"] * 3600,
            "items": rows, "left_observed_range": [x for x in old_rows if x["id"] not in seen],
            "history": db.execute("SELECT * FROM observation_runs WHERE target_id=%s ORDER BY id DESC LIMIT 100", (target_id,)).fetchall()}


def work_watchlist(cfg, db, limit=10, client=None, *, max_requests=None):
    from .detail_batches import work_details
    return work_details(cfg,db,limit,client or Client(cfg,db),watchlist=True,max_requests=max_requests)


def work_observations(cfg, db, limit=10, client=None):
    from .observation_stores import ObservationClient
    client = client or ObservationClient(cfg, db)
    if callable(getattr(client,'fetch_observations',None)):
        from .target_batches import work_targets
        return work_targets(cfg,db,limit,client,table='observation_targets',resource='targets',single='fetch_observation',multiple='fetch_observations',save=save_observation)
    count = dict(processed=0, ok=0, error=0, stale=0)
    for _ in range(limit):
        from .collection_limits import blocked
        if blocked(db,cfg):
            break
        disk_check(cfg["data_dir"], cfg["min_free_gb"])
        target = claim_observation(db, max(cfg["lease_seconds"], 900))
        if not target:
            break
        from .task_logs import execution
        with execution(db,client,'targets',target['id'],f"{target['kind']} / {target['store']} / {target['country']} / {target['app_id']}") as task_log:
            failure = None
            try:
                result = client.fetch_observation(target)
            except CollectionDeferred as exc:
                defer_single(db,'observation_targets',target,exc,task_log,count)
                continue
            except (FetchError, ValueError, KeyError, TypeError, IndexError) as exc:
                failure = exc
                error = exc if isinstance(exc, FetchError) else FetchError(f"Parser error: {type(exc).__name__}")
                accepted = save_observation(db, cfg, target, error=error)
                outcome = "error"
                detail = str(error) + "；已安排退避重试"
            else:
                accepted = save_observation(db, cfg, target, result=result)
                outcome = result.outcome
                detail = f"返回记录 {len(result.items)} 条" if outcome=="ok" else "已安排下次复核"
            from .pagination import completion_note
            task_log.finish(outcome,accepted,(completion_note(result) or detail) if failure is None else detail,error=failure)
        count["processed"] += 1
        key=outcome if accepted else "stale"
        count[key]=count.get(key,0)+1
    return count


def compare_apps(db, values):
    if not 2 <= len(values) <= 6:
        raise ValueError("Compare 2-6 apps in the same market")
    markets = [market(v) for v in values]
    if len({(m["store"], m["country"], m["language"]) for m in markets}) != 1:
        raise ValueError("Comparisons require the same store, country and language")
    columns, coverage = [], []
    for m in markets:
        listing = listing_status.listing(db,(m["store"], m["app_id"], m["country"], m["language"]))
        words = app_coverage(db, m["store"], m["app_id"], m["country"], m["language"])["coverage"]
        coverage.append({w["target"]["keyword"]: w for w in words if w["position"] is not None and not w["stale"]})
        columns.append(m | {"listing": listing, "payload": json.loads(listing["payload"]) if listing and listing["payload"] else None})
    union = sorted(set().union(*(set(c) for c in coverage)))
    matrix = [{"keyword": w, "positions": [c[w]["position"] if w in c else None for c in coverage],
               "observed_at": [c[w]["latest_success"]["observed_at"] if w in c else None for c in coverage]} for w in union]
    return {"apps": columns, "keywords": matrix,
            "common": sorted(set.intersection(*(set(c) for c in coverage))),
            "gaps_for_first": [w for w in union if w not in coverage[0]],
            "note": "Only fresh observations in the tracked keyword dictionary; absence is not zero traffic."}
