"""Market-scoped RPC batches with independent target leases and observations."""
import time
import uuid
from .collection_limits import blocked, cooling_stores, store_filter
from .ingest import disk_check
from .batch_limits import KEYWORD_BATCH_MAX,keyword_batch_size
from .stores import FetchError,CollectionDeferred
from .task_logs import Execution, BatchProgress,start_batch,INSERT_LOG
from .collection_batch import can_batch, retry_condition, NETWORK_ERRORS, persist_batch, batch_due_limit, RECOVERY_DUE_MAX


def claim_targets(db, table, lease_seconds, size, kind=None, *, on_claim=None, due_by=None, batch_window=None):
    if table not in ('keyword_targets','observation_targets','app_permission_targets'):
        raise ValueError('Unknown batch target table')
    now=time.time()
    due_by = now if due_by is None else due_by
    columns = "*,'en' language" if table=='app_permission_targets' else '*'
    extra = (' AND kind=%s' if kind is not None else '') + store_filter(db,now)
    extra_args = (kind,) if kind is not None else ()
    if kind is not None and (table!='observation_targets' or kind not in ('chart','reviews','featured')):
        raise ValueError('Unknown observation kind')
    with db:
        db.execute('INSERT INTO schedules VALUES(%s,0) ON DUPLICATE KEY UPDATE name=schedules.name',('claim:'+table,))
        from .collection_batch import claim_mode
        mode=claim_mode(db,'claim:'+table);retry=mode=='retry'
        first=None
        if mode!='fresh':
            first=db.claim(f'''SELECT {columns} FROM {table} WHERE enabled=1 AND due<=%s AND lease_until<=%s
                {extra} ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED''',(min(RECOVERY_DUE_MAX,due_by),now,*extra_args)).fetchone()
            if first:
                mode='fresh';retry=False
        if retry:
            first=db.claim(f'''SELECT {columns} FROM {table} FORCE INDEX (target_retry) WHERE enabled=1 AND due<=%s AND lease_until<=%s
                AND failures>0 {extra} ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED''',(due_by,now,*extra_args)).fetchone()
        elif mode=='scheduled':
            first=db.claim(f'''SELECT {columns} FROM {table} WHERE enabled=1 AND due<=%s AND lease_until<=%s
                AND failures=0 AND due>0 {extra} ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED''',(due_by,now,*extra_args)).fetchone()
        if not first and kind=='chart' and mode=='fresh' and due_by>=0:
            # Give routine overall/finance boards first access to the daily budget.
            # Explicit requests and the scheduled/retry turns retain their order.
            first=db.claim(f'''SELECT {columns} FROM {table} WHERE enabled=1 AND due<=%s AND lease_until<=%s
                AND (due<0 OR category IN ('','APPLICATION','6015','FINANCE')) {extra}
                ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED''',(due_by,now,*extra_args)).fetchone()
        if not first:
            retry=False;mode='fresh'
            first=db.claim(f'''SELECT {columns} FROM {table} WHERE enabled=1 AND due<=%s AND lease_until<=%s
                {extra} ORDER BY due,id LIMIT 1 FOR UPDATE SKIP LOCKED''',(due_by,now,*extra_args)).fetchone()
        if not first:
            return []
        rows=[first]
        same_protocol=table=='app_permission_targets'
        if batch_window is not None and first['store']=='google':
            from .batch_limits import window_key
            method = {'app_permission_targets':'xdSrCf','keyword_targets':'lGYRle',
                      'chart':'vyAe2','reviews':'UsvDTd'}[first.get('kind',table)]
            size=batch_window.limit(window_key(first,(method,)),size)
        if first['store']=='google' and (same_protocol or can_batch(first)) and size>1:
            kind=' AND kind=%s' if table=='observation_targets' else ''
            language = '' if table=='app_permission_targets' else ' AND language=%s'
            retry_filter='1=1' if same_protocol else retry_condition()
            extras=[' AND failures>0',' AND failures=0'] if retry else [' AND failures=0 AND due>0',' AND due<=0'] if mode=='scheduled' else ['']
            for failed in extras:
                remaining=min(size,KEYWORD_BATCH_MAX if table=='keyword_targets' else 100)-len(rows)
                if not remaining:break
                source=table+' FORCE INDEX (target_retry)' if failed==' AND failures>0' else table
                rows+=list(db.claim(f'''SELECT {columns} FROM {source} WHERE enabled=1 AND due<=%s AND lease_until<=%s
                    AND store='google' AND country=%s{language} AND {retry_filter} AND id<>%s{kind}'''+failed+'''
                    ORDER BY due,id LIMIT %s FOR UPDATE SKIP LOCKED''',
                    (batch_due_limit(first['due'],now),now,first['country'],*([first['language']] if language else []),*([] if same_protocol else [NETWORK_ERRORS]),first['id'],*([first['kind']] if kind else []),remaining)).fetchall())
        elif table=='observation_targets' and first['store']=='apple' and size>1 and can_batch(first):
            # Apple RSS/Today do not send the local target language. Only fan
            # out requests with the exact same storefront, feed and depth.
            rows+=db.claim("""SELECT * FROM observation_targets WHERE store='apple' AND kind=%s
                AND country=%s AND app_id=%s AND collection=%s AND category=%s AND depth=%s
                AND enabled=1 AND due<=%s AND lease_until<=%s AND id<>%s AND """+retry_condition()+"""
                ORDER BY due,id LIMIT %s FOR UPDATE SKIP LOCKED""",
                (first['kind'],first['country'],first['app_id'],first['collection'],first['category'],first['depth'],
                 batch_due_limit(first['due'],now),now,first['id'],NETWORK_ERRORS,size-1)).fetchall()
        from .task_windows import before_claim
        resource={'observation_targets':'targets','keyword_targets':'keywords','app_permission_targets':'permissions'}[table]
        rows=before_claim(db,resource,rows,time.time())
        if not rows:return []
        token=uuid.uuid4().hex
        db.execute(f'UPDATE {table} SET token=%s,lease_until=%s WHERE id IN ('+','.join('%s' for _ in rows)+')',
                   (token,now+lease_seconds,*[r['id'] for r in rows]))
        for row in rows:
            row['token']=token
        if on_claim:
            on_claim(rows)
    from .collection_lineage import record_dispatch
    lane = 'keywords' if table=='keyword_targets' else 'permissions' if table=='app_permission_targets' else first['kind']
    record_dispatch(db,lane,first['store'],len(rows))
    return rows


def work_targets(cfg, db, limit, client, *, table, resource, single, multiple, save, max_batches=None, kind=None, due_by=None):
    counts=dict(processed=0,ok=0,error=0,stale=0)
    batch_size=keyword_batch_size(cfg) if table=='keyword_targets' else cfg.get('google_rpc_batch_size',20)
    batches = 0
    while counts['processed']<limit and (max_batches is None or batches<max_batches):
        if blocked(db,cfg):
            break
        disk_check(cfg['data_dir'],cfg['min_free_gb'])
        logs=[]
        def started(rows):
            logs.extend(Execution(db,resource,row['id']) for row in rows)
            # Publish lease and start events together before any network request.
            start_batch(logs,[f"开始采集：{row['store']} / {row['country']} / {row['language']}；本批 {len(rows)} 个目标" for row in rows],transaction=False)
        rows=claim_targets(db,table,max(cfg['lease_seconds'],900),min(batch_size,limit-counts['processed']),kind,on_claim=started,due_by=due_by,
                           batch_window=getattr(client,'batch_window',None))
        if not rows:
            break
        batches += 1
        client.lineage_batch_key=rows[0]['token']
        client.lineage_tasks=len(rows)
        old_progress,old_guard=getattr(client,'progress',None),getattr(client,'request_guard',None)
        def guard():
            if old_guard:
                old_guard()
            active=db.execute(f'SELECT count(*) n FROM {table} WHERE enabled=1 AND token=%s AND lease_until>%s AND id IN ('+
                              ','.join('%s' for _ in rows)+')',(rows[0]['token'],time.time(),*[r['id'] for r in rows])).fetchone()['n']
            if active!=len(rows):
                raise CollectionDeferred('批次任务已暂停或租约已替换，等待重新组批',1)
        progress=BatchProgress(logs)
        client.request_guard,client.progress=guard,progress
        try:
            try:
                guard()
                batched=len(rows)>1 or rows[0]['store']=='google' and (table=='app_permission_targets' or can_batch(rows[0]))
                if rows[0]['store']=='apple':
                    results=[getattr(client,single)(rows[0])]*len(rows)
                else:
                    results=getattr(client,multiple)(rows) if batched else [getattr(client,single)(rows[0])]
                if len(results)!=len(rows):
                    raise FetchError('批次结果数量异常')
            except (FetchError,ValueError,TypeError,KeyError,IndexError) as exc:
                results=[exc if isinstance(exc,FetchError) else FetchError('批次解析失败：'+type(exc).__name__)]*len(rows)
            batch_cfg=cfg | {'_batch_raw_refs':{}}
            entries=list(zip(rows,results,logs))
            # A keyword can return 200 ranks. Bound DB transactions independently of the RPC size.
            commit_size=50 if table=='keyword_targets' else len(entries)
            for offset in range(0,len(entries),commit_size):
                portion=entries[offset:offset+commit_size]
                before_counts=counts.copy()
                app_keys=[]
                for row,result,_ in portion:
                    items=getattr(result,'apps',None) or getattr(result,'items',None)
                    if isinstance(items,(list,tuple)):
                        app_keys.extend((row['store'],str(item['app_id'])) for item in items if isinstance(item,dict) and item.get('app_id'))
                def save_results(writer):
                    events=[]
                    counts.clear();counts.update(before_counts)
                    for row,result,task_log in portion:
                        if isinstance(result,CollectionDeferred):
                            from .collection_batch import defer
                            accepted=defer(writer,table,row,result)
                            task_log.write('deferred' if accepted else 'stale',str(result),events=events)
                            counts['processed']+=1;counts['deferred']=counts.get('deferred',0)+int(bool(accepted))
                            counts['stale']+=int(not accepted)
                            continue
                        error=result if isinstance(result,FetchError) else None
                        accepted=save(writer,batch_cfg,row,error=error) if error else save(writer,batch_cfg,row,result=result)
                        outcome='error' if error else getattr(result,'outcome','ok')
                        from .pagination import completion_note
                        task_log.finish(outcome,accepted,completion_note(result) or '按目标独立保存，保留原采集深度与周期',error=error,events=events)
                        counts['processed']+=1
                        key=outcome if accepted else 'stale'
                        counts[key]=counts.get(key,0)+1
                    writer.executemany(INSERT_LOG,events)
                persist_batch(db,save_results,app_keys)
            if (any(isinstance(r,FetchError) and r.retry_after>=300 for r in results)
                    and rows[0]['store'] not in cooling_stores(db,time.time())):
                break
        finally:
            client.request_guard,client.progress=old_guard,old_progress
    return counts
