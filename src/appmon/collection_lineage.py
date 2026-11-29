"""Operational collection lineage from queue identities and persisted observations."""
import logging
import time
from urllib.parse import urlsplit

from . import cash_loans, collection_tasks, collection_limits, dispatcher, pipelines
from .task_logs import emit
from .batch_limits import keyword_batch_size

log = logging.getLogger(__name__)
KINDS = dict(details='应用详情',keywords='关键词排名',chart='分类榜单',reviews='用户评论',
             featured='编辑推荐',permissions='声明权限',icons='应用图标',screenshots='应用截图',pool='全池详情',
             cash_loans='现金贷候选核验')
from .source_tasks import KINDS as SOURCE_KINDS
from . import ad_sources, ad_channels
KINDS.update(SOURCE_KINDS)
SOURCES = {
    'aso_file':('ASO 上传文件','本地持久化上传','消费者解析热度响应或关键词报告，不产生外部 HTTP 请求'),
    'google':('Google Play','play.google.com','详情、关键词、榜单、评论和权限；同市场合并 RPC'),
    'lookup':('Apple Lookup','itunes.apple.com/lookup','应用详情、开发者、版本、素材；同市场合并 ID'),
    'search':('Apple Search','search.itunes.apple.com / apps.apple.com','关键词搜索与排名；依地区采用原生或网页搜索'),
    'rss':('Apple RSS','itunes.apple.com/{country}/rss','分类榜单与近期评论'),
    'today':('Apple Today','apps.apple.com/{country}/iphone/today','编辑推荐卡片及应用'),
    'cdn':('商店图片 CDN','Google / Apple 图片域名','下载图标文件；缺少 URL 时会先读取商店详情'),
    'seed':('AppGoblin 种子','github.com/appgoblin-dev/appgoblin-data','公开应用目录及本地历史包导入'),
    'marketdata':('市场数据 API','数据管理中的授权接入','下载、收入、排名、评论和元数据；独立队列与配额'),
    'community':('公开元数据','数据管理中的接入地址','全球安装、活跃与收入参考；按需读取'),
    'directory':('安装指标','数据管理中的接入地址','Android 安装量参考；按需读取'),
    'web_feed':('网页趋势','数据管理中的 RSS 接入','网页搜索热点词；按需导入'),
    'ads':('Apple Ads','api.ads.apple.com/v1/insights','授权关键词热度'),
    'ad_repository':('Apple 广告资料库','adrepository.apple.com','公开广告位、文案和素材'),
    'ad_goblin':('AppGoblin 广告观察','appgoblin.info','应用推广素材、广告网络及月度广告主公开样本'),
    'ad_google':('Google 广告透明度中心','adstransparency.google.com','开发者域名样本与可核实的应用素材'),
    'ad_meta':('Meta 广告资料库','graph.facebook.com','Facebook、Instagram 等实际发布版位'),
    'ad_tiktok':('TikTok 商业内容库','open.tiktokapis.com','广告详情和应用下载链接'),
    'ad_reddit':('Reddit Ads','ads-api.reddit.com','授权账户广告与推广帖'),
}
SINKS = dict(details=('应用资料','listings / snapshots / app_metrics_daily','应用观察'),
             ad_tracking=('广告追踪','ad_observations / collection_source_tasks','广告记录'),
             aso_reports=('ASO 报告词库','keyword_reports / keyword_report_rows','关键词记录'),
             keywords=('关键词排名','keyword_runs / keyword_ranks','排名记录'),
             chart=('榜单记录','observation_runs / observation_items','榜单条目'),
             reviews=('评论归档','observation_runs / reviews','评论条目'),
             featured=('编辑推荐','observation_runs / observation_items','推荐条目'),
             permissions=('权限清单','app_permission_runs / app_permission_targets','权限声明'),
             icons=('图标缓存','app_icons + 图标文件','图标文件'),
             screenshots=('图片素材','app_media_assets / app_media_refs','图片文件'),
             seed=('应用池','apps / imports','导入行'),
             discovery=('发现应用 ID','discovery_runs / apps / jobs','发现记录'),
             marketdata=('来源归档与经营指标','marketdata_artifacts / app_metric_facts','来源记录'),
             signals=('关键词来源记录','keyword_source_fetches / keyword_signals','来源抓取'))


def source_for(kind, store):
    if kind=='ad_google':return kind
    if kind in ad_channels.SOCIAL:return kind
    if kind=='ad_apple':return 'ad_repository' if store=='apple' else None
    if kind in ('ad_creatives','ad_rankings'):return 'ad_goblin'
    if kind in ('aso_popularity','aso_import') and store!='apple':return None
    if kind in SOURCE_KINDS:return 'ads' if kind=='aso_popularity' else 'aso_file'
    if kind in ('icons','screenshots'):return 'cdn'
    if store=='google':return 'google'
    return {'details':'lookup','pool':'lookup','cash_loans':'lookup','keywords':'search','chart':'rss','reviews':'rss','featured':'today'}.get(kind)


def http_source(url):
    parsed=urlsplit(url);host=parsed.hostname or '';path=parsed.path
    if host=='adrepository.apple.com':return 'ad_repository'
    if host in ('adstransparency.google.com','displayads-formats.googleusercontent.com'):return 'ad_google'
    if host in ('graph.facebook.com','open.tiktokapis.com','ads-api.reddit.com'):
        return {'graph.facebook.com':'ad_meta','open.tiktokapis.com':'ad_tiktok','ads-api.reddit.com':'ad_reddit'}[host]
    if host=='appgoblin.info' and ('/ad-creatives/' in path or '/top-mobile-advertisers/' in path):return 'ad_goblin'
    if host=='play.google.com':return 'google'
    if host=='search.itunes.apple.com' or '/search' in path and host=='apps.apple.com':return 'search'
    if host=='itunes.apple.com':return 'rss' if '/rss/' in path else 'lookup'
    if host=='rss.marketingtools.apple.com':return 'rss'
    if host=='apps.apple.com':return 'today'
    if any(host==suffix or host.endswith('.'+suffix) for suffix in ('googleusercontent.com','ggpht.com','mzstatic.com')):return 'cdn'
    return None


def record_http(db, store, url, status=None, elapsed=0, source=None, lane=None):
    source=source or http_source(url)
    if db is None or source not in SOURCES:return
    try:
        now=time.time()
        db.execute("INSERT IGNORE INTO schedules VALUES('lineage:http-since',%s)",(now,))
        emit(db,'http',source,'response','外部请求统计',details={
            'store':store,'status':status,'elapsed_ms':round(elapsed*1000),
            'failed':status is None or status>=400,'lane':lane or 'direct'})
    except Exception:
        log.warning('HTTP lineage counter unavailable')


def record_dispatch(db, lane, store, count):
    try:
        db.execute("INSERT IGNORE INTO schedules VALUES('lineage:dispatch-since',%s)",(time.time(),))
        emit(db,'dispatch',lane,'claimed','消费队列任务',details={'store':store,'tasks':count})
    except Exception:
        log.warning('Dispatch lineage counter unavailable')


def queue_counts(db,cfg,store,now):
    query,args=collection_tasks.task_query(store=store)
    rows=list(db.execute(f'''SELECT kind,store,task_state,count(*) n,
        SUM(enabled=1 AND due<=%s AND lease_until<=%s AND (resource!='sources' OR failures<3)) eligible
        FROM ({query}) q GROUP BY kind,store,task_state''',(now,now,*args)).fetchall())
    pool=pipelines.settings(db,cfg,'pool');marks=','.join('%s' for _ in pool['countries'])
    clauses='' if store=='all' else ' AND j.store=%s'
    extra=() if store=='all' else (store,)
    scope=f"j.country NOT IN ({marks}) OR j.language<>%s"
    if pool['enabled']:
        state=f"CASE WHEN {scope} THEN 'out_of_scope' WHEN j.lease_until>%s THEN 'running' WHEN j.failures>0 THEN 'error' WHEN j.due<=%s THEN 'pending' ELSE 'scheduled' END"
        eligible=f"SUM(j.country IN ({marks}) AND j.language=%s AND j.due<=%s AND j.lease_until<=%s)"
        state_args=(*pool['countries'],pool['language'],now,now,*pool['countries'],pool['language'],now,now)
    else:
        state=f"CASE WHEN {scope} THEN 'out_of_scope' ELSE 'paused' END"
        eligible='0'
        state_args=(*pool['countries'],pool['language'])
    # Count the jobs index once, subtracting watches and pending one-shot checks.
    sql=f"SELECT j.store,{state} task_state,COUNT(*) n,{eligible} eligible FROM jobs j"
    total=db.execute(sql+' WHERE 1=1'+clauses+' GROUP BY j.store,task_state',(*state_args,*extra)).fetchall()
    watches=db.execute(sql+' JOIN watchlist w USING(store,app_id,country,language) WHERE 1=1'+clauses+' GROUP BY j.store,task_state',(*state_args,*extra)).fetchall()
    excluded={(r['store'],r['task_state']):r for r in watches}
    candidates=db.execute(f'''SELECT j.store,{state} pool_state,{eligible} pool_eligible,COUNT(*) n,
        CASE WHEN j.lease_until>%s THEN 'running' WHEN j.failures>0 THEN 'error'
             WHEN j.due<=%s THEN 'pending' ELSE 'scheduled' END task_state,
        SUM(j.due<=%s AND j.lease_until<=%s) eligible FROM {cash_loans.PENDING_JOBS}
        WHERE {cash_loans.PENDING}{clauses} GROUP BY j.store,pool_state,task_state''',
        (*state_args,now,now,now,now,*extra)).fetchall()
    for candidate in candidates:
        overlap=excluded.setdefault((candidate['store'],candidate['pool_state']),{'n':0,'eligible':0})
        overlap['n']+=candidate['n']
        overlap['eligible']+=candidate['pool_eligible']
        rows.append({k:candidate[k] for k in ('store','task_state','eligible','n')} | {'kind':'cash_loans'})
    for row in total:
        watch=excluded.get((row['store'],row['task_state']),{})
        row['n']-=watch.get('n',0)
        row['eligible']-=watch.get('eligible',0)
        if row['n']:rows.append(row|{'kind':'pool'})
    return rows


def results(db,store,since,now):
    output=[]
    def collect(table,kind,unit,join='',store_field='store',count='1',time_field='observed_at'):
        scope='' if store=='all' else f' AND {store_field}=%s'
        args=(since,now) if store=='all' else (since,now,store)
        rows=db.execute(f'''SELECT {store_field} store,COUNT(*) attempts,SUM(outcome='error') errors,
            SUM(CASE WHEN outcome='ok' THEN {count} ELSE 0 END) records,MAX({time_field}) last_at
            FROM {table}{join} WHERE {time_field}>=%s AND {time_field}<=%s{scope} GROUP BY {store_field}''',args).fetchall()
        for row in rows:output.append(dict(source=source_for(kind,row['store']),sink=kind,kind=kind,unit=unit,**row))
    collect('requests','details','应用观察')
    scope = '' if store=='all' else ' AND store=%s'
    args = (since,now) if store=='all' else (since,now,store)
    ad_rows = db.execute('''SELECT kind,store,COUNT(*) attempts,SUM(JSON_EXTRACT(result,'$.returned')) records,
        MAX(success_at) last_at FROM collection_source_tasks WHERE kind IN %s AND success_at BETWEEN %s AND %s'''
        +scope+' GROUP BY kind,store', (tuple(ad_sources.KINDS),*args)).fetchall()
    for row in ad_rows:
        output.append(row|dict(source=source_for(row['kind'],row['store']),sink='ad_tracking',unit='广告记录',errors=None))
    collect('keyword_runs r','keywords','排名记录',' JOIN keyword_targets t ON t.id=r.target_id','t.store','COALESCE(r.returned_count,0)','r.observed_at')
    for kind in ('chart','reviews','featured'):
        collect('observation_runs r',kind,SINKS[kind][2],f" JOIN observation_targets t ON t.id=r.target_id AND t.kind='{kind}'",'t.store','COALESCE(r.returned_count,0)','r.observed_at')
    collect('app_permission_runs r','permissions','权限声明',' JOIN app_permission_targets t ON t.id=r.target_id','t.store',
        "COALESCE((SELECT SUM(JSON_LENGTH(g.items)) FROM JSON_TABLE(COALESCE(r.payload,'{}'),'$.*' COLUMNS(items JSON PATH '$')) g),0)",'r.observed_at')
    scope='' if store=='all' else ' AND i.store=%s';args=(since,now) if store=='all' else (since,now,store)
    icons=db.execute("""SELECT i.store,COUNT(*) attempts,SUM(l.event='error') errors,SUM(l.event='ok') records,
        MAX(l.created_at) last_at FROM collection_logs l JOIN app_icons i ON CAST(i.id AS CHAR)=l.target_key
        WHERE l.resource='icons' AND l.event IN ('ok','error') AND l.created_at BETWEEN %s AND %s"""+scope+' GROUP BY i.store',args).fetchall()
    for row in icons:output.append(dict(source='cdn',sink='icons',kind='icons',unit='图标采集结果',**row))
    media=db.execute("""SELECT i.store,COUNT(*) attempts,SUM(l.event='error') errors,SUM(l.event='ok') records,
        MAX(l.created_at) last_at FROM collection_logs l JOIN app_media_assets i ON CAST(i.id AS CHAR)=l.target_key
        WHERE l.resource='media' AND l.event IN ('ok','error') AND l.created_at BETWEEN %s AND %s"""+scope+' GROUP BY i.store',args).fetchall()
    for row in media:output.append(dict(source='cdn',sink='screenshots',kind='screenshots',unit='图片采集结果',**row))
    discoveries=db.execute("""SELECT SUBSTRING_INDEX(source,':',1) store,
        SUBSTRING_INDEX(SUBSTRING_INDEX(source,':',3),':',-1) kind,COUNT(*) attempts,
        SUM(error IS NOT NULL) errors,COALESCE(SUM(count),0) records,MAX(observed_at) last_at
        FROM discovery_runs WHERE observed_at BETWEEN %s AND %s GROUP BY store,kind""",(since,now)).fetchall()
    for row in discoveries:
        if row['store'] not in ('google','apple') or store!='all' and row['store']!=store:continue
        source='google' if row['store']=='google' else 'rss' if row['kind']=='chart' else 'lookup'
        output.append(row|dict(source=source,sink='discovery',kind='discovery',unit='发现记录'))
    if store=='all':
        for source,sink,table,count,field in [('seed','seed','imports','processed','finished'),('marketdata','marketdata','marketdata_artifacts','records','created_at')]:
            row=db.execute(f'SELECT COALESCE(SUM({count}),0) records,COUNT(*) attempts,MAX({field}) last_at FROM {table} WHERE {field} BETWEEN %s AND %s',(since,now)).fetchone()
            output.append(dict(source=source,sink=sink,kind=sink,unit=SINKS[sink][2],errors=None,store='all',**row))
    scope='' if store=='all' else ' AND r.store=%s';args=(since,now) if store=='all' else (since,now,store)
    rows=db.execute("""SELECT f.provider,r.store,COUNT(*) attempts,SUM(COALESCE(JSON_EXTRACT(f.metadata,'$.returned'),0)) records,
        MAX(f.observed_at) last_at FROM keyword_source_fetches f JOIN keyword_signal_runs r ON r.id=f.run_id
        WHERE f.observed_at BETWEEN %s AND %s"""+scope+' GROUP BY f.provider,r.store',args).fetchall()
    for row in rows:
        provider={'google_trends':'web_feed','apple_ads':'ads','apple_ads_platform':'ads'}.get(row['provider'],row['provider'])
        if provider in SOURCES:output.append(dict(source=provider,sink='signals',kind='signals',unit='热度记录',records=row['records'],last_at=row['last_at'],attempts=row['attempts'],errors=None,store=row['store']))
    reports=db.execute('''SELECT r.store,COUNT(*) attempts,SUM((SELECT COUNT(*) FROM keyword_report_rows k WHERE k.report_id=r.id)) records,
        MAX(r.imported_at) last_at FROM keyword_reports r WHERE r.imported_at BETWEEN %s AND %s'''+scope+' GROUP BY r.store',args).fetchall()
    for row in reports:output.append(dict(source='aso_file',sink='aso_reports',kind='aso_report',unit='关键词记录',errors=None,**row))
    return output


def report(db,cfg,store='all',hours=24):
    if store not in ('all','google','apple') or hours not in (1,24,168):raise ValueError('请选择有效商店和统计窗口')
    now=time.time();since=now-hours*3600
    queues=queue_counts(db,cfg,store,now);observations=results(db,store,since,now)
    nodes=[];edges=[]
    def node(identifier,label,stage,**data):
        item=dict(id=identifier,label=label,stage=stage,**data);nodes.append(item);return item
    def edge(a,b,kind=None,count=None,unit='',**data):
        edges.append(dict(id=f'{a}>{b}:{kind}',source=a,target=b,label=f'{count:,} {unit}' if count is not None else '',
                          kind=kind,count=count,unit=unit,**data))
    event_args=(since,now) if store=='all' else (since,now,store)
    event_scope='' if store=='all' else " AND JSON_UNQUOTE(JSON_EXTRACT(details,'$.store'))=%s"
    claims=db.execute("""SELECT target_key,SUM(JSON_EXTRACT(details,'$.tasks')) tasks FROM collection_logs
        WHERE resource='dispatch' AND created_at BETWEEN %s AND %s"""+event_scope+' GROUP BY target_key',event_args).fetchall()
    claims={r['target_key']:int(r['tasks']) for r in claims}
    mixed_rows=db.execute("""SELECT target_key,JSON_UNQUOTE(JSON_EXTRACT(details,'$.store')) store,SUM(JSON_EXTRACT(details,'$.tasks')) tasks FROM collection_logs
        WHERE resource='dispatch_mixed' AND created_at BETWEEN %s AND %s"""+event_scope+' GROUP BY target_key,store',event_args).fetchall()
    mixed={s:{r['target_key']:int(r['tasks']) for r in mixed_rows if r['store']==s} for s in ('google','apple')}
    http_rows=db.execute("""SELECT target_key,JSON_UNQUOTE(JSON_EXTRACT(details,'$.lane')) lane,COUNT(*) requests,
        SUM(JSON_EXTRACT(details,'$.failed')=true) errors FROM collection_logs
        WHERE resource='http' AND created_at BETWEEN %s AND %s"""+event_scope+' GROUP BY target_key,lane',event_args).fetchall()
    http={}
    interactions={}
    for row in http_rows:
        item=http.setdefault(row['target_key'],{'requests':0,'errors':0})
        item['requests']+=row['requests'];item['errors']+=int(row['errors'] or 0)
        interactions[row['lane'],row['target_key']]=row['requests']
    submissions=db.execute("""SELECT IF(JSON_EXTRACT(p.specification,'$.input_source') IS NULL,'platform','external') origin,
        a.kind,COUNT(*) n FROM collection_plans p JOIN JSON_TABLE(p.actions,'$[*]' COLUMNS(kind VARCHAR(24) PATH '$.kind',store VARCHAR(16) PATH '$.value.store')) a
        WHERE p.created_at BETWEEN %s AND %s"""+('' if store=='all' else ' AND a.store=%s')+' GROUP BY origin,a.kind',event_args).fetchall()
    submitted={(r['origin'],r['kind']):r['n'] for r in submissions}
    top50=db.execute("""SELECT target_key,SUM(JSON_EXTRACT(details,'$.tasks')) tasks FROM collection_logs
        WHERE resource='top50_intake' AND created_at BETWEEN %s AND %s"""+event_scope+' GROUP BY target_key',event_args).fetchall()
    if top50:
        node('top50','全球榜单 Top50 联动',0,value=sum(int(r['tasks']) for r in top50),unit='已提交任务',
             note='各地区每日总榜与分类榜；启用联动后，前50名关联资料、评论、权限、应用名关键词及素材，已有图标优先复用',link='#collection?kind=chart')
        for row in top50:edge('top50','q:'+row['target_key'],row['target_key'],int(row['tasks']),'次任务提交')
    direct=db.execute("""SELECT kind,LEFT(source,12)='ad-schedule-' periodic,COUNT(*) n FROM collection_source_tasks
        WHERE source NOT IN ('collection-plan','user-ad-plan') AND created_at BETWEEN %s AND %s"""
        +('' if store=='all' else ' AND store=%s')+' GROUP BY kind,periodic',event_args).fetchall()
    periodic = [r for r in direct if r['periodic']]
    if periodic:
        node('ad-periodic','用户提交的周期广告任务',0,value=sum(r['n'] for r in periodic),unit='本轮来源任务',
             note='按用户设置的应用、市场、来源和间隔执行',link='#collection')
        for r in periodic:edge('ad-periodic','q:'+r['kind'],r['kind'],r['n'],'次任务提交')
    for row in direct:
        if not row['periodic']:submitted['platform',row['kind']]=submitted.get(('platform',row['kind']),0)+row['n']
    for identifier,label in [('platform','平台提交'),('external','系统 / API 提交')]:
        count=sum(n for (origin,_),n in submitted.items() if origin==identifier)
        node(identifier,label,0,value=count,unit='已提交任务',
            note='所选窗口和商店内已接收的任务需求，重复目标可共享队列',link='#collection?view=tasks')
    timer=node('timer','周期任务到期',0,value=sum(int(r['eligible'] or 0) for r in queues if r['kind'] not in SOURCE_KINDS and r['kind']!='cash_loans'),unit='可领取目标',note='周期是任务来源之一；一次性提交直接进入对应队列')
    control=collection_limits.settings(db,cfg);worker=dispatcher.status(db)
    for kind,label in KINDS.items():
        matching=[r for r in queues if r['kind']==kind];states={}
        for row in matching:states[row['task_state']]=states.get(row['task_state'],0)+int(row['n'])
        total=sum(states.values());eligible=sum(int(r['eligible'] or 0) for r in matching)
        link={'pool':'#collection?view=pipelines','cash_loans':'#groups'}.get(kind,'#collection?kind='+kind)
        node('q:'+kind,label,1,kind=kind,value=total,unit='共享目标',states=states,eligible=eligible,
             note='当前队列快照；同一目标可被多个计划复用',link=link)
        batch=cfg.get('apple_lookup_batch_size',50) if kind in ('details','pool','cash_loans') else cfg.get('google_rpc_batch_size',20)
        if kind=='keywords':batch=1 if store=='apple' else keyword_batch_size(cfg)
        if kind in ('featured','screenshots'):batch=1
        if kind in SOURCE_KINDS or kind=='icons':batch=cfg.get('collection_batch_size',2000)
        if kind=='ad_apple' or kind in ad_channels.SOCIAL:batch=1
        direct_claims=max(0,claims.get(kind,0)-sum(v.get(kind,0) for v in mixed.values())) if kind in claims else None
        node('d:'+kind,'动态分配 · '+label,2,kind=kind,value=direct_claims,unit='已消费任务',eligible=eligible,
             batch_limit=batch,workers=worker['workers'],paused=control['paused'],note='兼容商店、国家、语言和协议才组批；多个消费者共享额度',link='#collection?view=tasks')
        if kind=='cash_loans':
            for discovery in ('chart','keywords'):edge('q:'+discovery,'q:'+kind,kind)
        else:
            for origin in ('platform','external'):edge(origin,'q:'+kind,kind,submitted.get((origin,kind)),'次任务提交')
            if kind not in SOURCE_KINDS:edge('timer','q:'+kind,kind)
        edge('q:'+kind,'d:'+kind,kind,direct_claims,'次任务消费')
        for s,counts in mixed.items():
            if kind in counts:edge('q:'+kind,'d:mixed_'+s,kind,counts[kind],'次任务消费')
        by_source={}
        for row in matching:
            source=source_for(kind,row['store'])
            if source:by_source[source]=by_source.get(source,0)+int(row['n'])
        for target_store in (('google','apple') if store=='all' else (store,)):
            if kind=='permissions' and target_store!='google' or kind=='featured' and target_store!='apple':continue
            source=source_for(kind,target_store)
            if source:by_source.setdefault(source,0)
        for lane,source in interactions:
            if lane==kind:by_source.setdefault(source,0)
        for source,count in by_source.items():edge('d:'+kind,'s:'+source,kind,claims.get(kind) if source=='aso_file' else interactions.get((kind,source)),'次文件处理' if source=='aso_file' else '次 HTTP',tasks=count)
    google_capacity=max(cfg.get('google_rpc_batch_size',20),keyword_batch_size(cfg))
    for s,source,label,capacity in [('google','google','Google 联合批次',google_capacity),('apple','lookup','Apple 联合详情',cfg.get('apple_lookup_batch_size',50))]:
        if mixed[s] or ('mixed_'+s,source) in interactions:
            node('d:mixed_'+s,label,2,value=sum(mixed[s].values()),unit='已消费任务',batch_limit=capacity,
                 note='同国家、语言和请求身份的兼容任务合并；逻辑任务数量与实际 HTTP 分开计数',link='#collection')
            edge('d:mixed_'+s,'s:'+source,count=interactions.get(('mixed_'+s,source)),unit='次 HTTP',tasks=sum(mixed[s].values()))
    first=db.execute("SELECT next_at FROM schedules WHERE name='lineage:http-since'").fetchone()
    accounts={r['provider']:r['status'] for r in db.execute('SELECT provider,status FROM source_accounts').fetchall()}
    for source,(label,endpoint,note) in SOURCES.items():
        if store!='all' and source not in {source_for(kind,store) for kind in KINDS}:continue
        values=[r for r in observations if r['source']==source];events=http.get(source,{})
        handled=sum(int(r['attempts'] or 0) for r in values) if values else None
        if source=='ads' and 'aso_popularity' in claims:handled=claims['aso_popularity']
        if source=='aso_file' and any(k in claims for k in ('aso_import','aso_report')):handled=sum(claims.get(k,0) for k in ('aso_import','aso_report'))
        node('s:'+source,label,3,value=handled,unit='已处理任务',
             returned_records=sum(int(r['records'] or 0) for r in values) if values else None,
             allocated_tasks=sum(e.get('tasks',0) for e in edges if e['target']=='s:'+source),
             records=values,endpoint=endpoint,note=note,requests=int(events.get('requests',0)) if first and source in ('google','lookup','search','rss','today','cdn','marketdata','ads','ad_google','ad_repository','ad_goblin',*ad_channels.SOCIAL) else None,
             http_errors=int(events.get('errors') or 0),request_since=first['next_at'] if first else None,
             configured=accounts.get(source),link='#datasources' if source in ('marketdata','community','directory','web_feed') else '#collection?view=tasks')
    for sink,(label,tables,unit) in SINKS.items():
        values=[r for r in observations if r['sink']==sink]
        if store!='all' and sink in ('seed','marketdata'):continue
        node('out:'+sink,label,4,value=sum(int(r['attempts'] or 0) for r in values),unit='目标结果',tables=tables,
             returned_records=sum(int(r['records'] or 0) for r in values),
             records=values,note='所选窗口内已提交的目标结果，包含多次采样',
             link={'details':'#apps','keywords':'#keywords','chart':'#charts','reviews':'#reviews','marketdata':'#datasources'}.get(sink,'#collection'))
        by_source={}
        for row in values:
            if row['attempts'] or row['records']:
                by_source[row['source']]=by_source.get(row['source'],0)+int(row['records'] or 0)
        if sink in KINDS:
            for target_store in (('google','apple') if store=='all' else (store,)):
                if sink=='permissions' and target_store!='google' or sink=='featured' and target_store!='apple':continue
                source=source_for(sink,target_store)
                if source:by_source.setdefault(source,None)
        elif sink in ('seed','marketdata'):by_source.setdefault(sink,None)
        for source,count in by_source.items():edge('s:'+source,'out:'+sink,sink,count,unit,records=count)
    if store=='all':
        discovery=pipelines.settings(db,cfg,'discovery')
        schedules=db.execute("SELECT count(*) total,SUM(next_at<=%s) due FROM schedules WHERE name LIKE %s",(now,'discover:%')).fetchone()
        node('discovery','榜单 / 搜索 / 开发者发现',1,value=schedules['total'],unit='来源检查任务',
             note='由基础 monitor 流程执行，配置状态为'+('启用' if discovery['enabled'] else '暂停'),link='#collection?view=pipelines')
        for source in ('google','rss','lookup'):edge('discovery','s:'+source,'discovery',interactions.get(('discovery',source)),'次 HTTP')
        edge('out:discovery','q:pool','pool')
        jobs=db.execute('SELECT status,COUNT(*) n FROM marketdata_jobs GROUP BY status').fetchall()
        node('marketdata-jobs','授权来源队列',1,value=sum(r['n'] for r in jobs),unit='来源任务',states={r['status']:r['n'] for r in jobs},link='#datasources',note='市场数据 API 的独立队列；与公开商店采集分开配额')
        edge('external','marketdata-jobs');edge('marketdata-jobs','s:marketdata',count=http.get('marketdata',{}).get('requests'),unit='次 HTTP')
        node('seed-files','种子同步 / 文件导入',1,value=db.execute('SELECT COUNT(*) n FROM imports').fetchone()['n'],unit='导入批次',note='种子同步由 monitor 流程配置；也支持手动文件导入',link='#collection?view=tasks')
        edge('seed-files','s:seed');edge('out:seed','q:pool','pool')
        node('manual','按需数据查询',1,value=None,unit='即时调用',note='公开元数据、安装指标与网页趋势；ASO 请求由统一消费者处理',link='#datasources')
        for source in ('community','directory','web_feed'):edge('manual','s:'+source,count=http.get(source,{}).get('requests'),unit='次 HTTP')
    ids={n['id'] for n in nodes}
    return dict(nodes=nodes,edges=[e for e in edges if e['source'] in ids and e['target'] in ids],at=now,since=since,hours=hours,store=store,
                workers=worker['workers'],paused=control['paused'],http_since=first['next_at'] if first else None,
                notes=['节点数字为任务数量：队列采用当前快照，处理节点采用窗口内执行次数。连线标注实际提交、消费、HTTP 请求或入库交互量。',
                       '请求计数从启用埋点开始，一次批量 HTTP 只计一次；历史请求量和未持久化的返回条数显示 —。返回量采用每目标成功入库条数，含重复采样。',
                       '没有交互记录的连线不标数字。流动动画仅指示方向；未记录来源的旧目标不推断成某系统提交。'])
