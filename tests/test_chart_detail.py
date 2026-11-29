import json
import time
from appmon import charts
from appmon.intelligence import add_observation_target, claim_observation, save_observation
from appmon.observation_stores import ChartFormatError, chart_result, google_chart_result
from appmon.monitor import raw_save
from test_monitor import OceanBaseTestCase


class ChartDetailTest(OceanBaseTestCase):
    def test_no_chart_attempt_retains_valid_snapshot_and_schedules_recheck(self):
        now=time.time()-300
        spec=dict(kind='chart',store='google',country='us',language='en',collection='top-paid',refresh_hours=1,depth=20)
        identifier=add_observation_target(self.db,spec)['id']
        def claim(at):
            return claim_observation(self.db,60,at,identifier,refresh=True)
        target=claim(now)
        previous=chart_result(target,[{'id':'com.a.app','app_id':'com.a.app'}],b'first','google-play-chart-rpc')
        save_observation(self.db,self.cfg,target,previous,now=now)
        missing=google_chart_result(target,[[None,None,None,[],False,['qgIMCgoKBlNUUkVBTRoA']]],b'second')
        save_observation(self.db,self.cfg,claim(now+1),missing,now=now+1)
        report=charts.detail(self.db,'google','us','en','top-paid')
        self.assertEqual(report['quality'],'unavailable')
        self.assertEqual(report['latest_attempt']['coverage'],'chart_no_data_block')
        self.assertEqual(report['items'][0]['app_id'],'com.a.app')
        self.assertEqual(report['sample']['requested_depth'],20)
        self.assertIsNone(report['target']['previous_success_id'])
        self.assertGreaterEqual(report['target']['due'],now+1+86400)
        self.assertEqual(report['target']['failures'],0)
        attempt=self.db.execute("SELECT r.returned_count,s.ordered_ids_sha256 FROM observation_runs r JOIN chart_samples s ON s.run_id=r.id WHERE r.outcome='unavailable'").fetchone()
        self.assertEqual(attempt,dict(returned_count=None,ordered_ids_sha256=None))
        self.assertEqual(charts.detail(self.db,'google','us','en','top-paid',as_of=now)['quality'],'historical')
        self.db.execute("UPDATE observation_runs SET outcome='error',coverage='unknown',error=%s WHERE id=%s",
                        ('Google HTTP 200: no chart block in identified RPC response',report['latest_attempt']['id']))
        legacy=charts.detail(self.db,'google','us','en','top-paid')
        self.assertEqual((legacy['quality'],legacy['latest_attempt']['outcome']),('unavailable','error'))
        save_observation(self.db,self.cfg,claim(now+2),error=ChartFormatError('unknown structure'),now=now+2)
        report=charts.detail(self.db,'google','us','en','top-paid')
        self.assertEqual((report['quality'],report['latest_attempt']['coverage']),('failed','chart_schema_error'))
        save_observation(self.db,self.cfg,claim(now+3),chart_result(target,[],b'empty','google-play-chart-rpc'),now=now+3)
        report=charts.detail(self.db,'google','us','en','top-paid')
        self.assertEqual((report['quality'],report['latest_success']['coverage'],report['items']),('fresh','chart_empty',[]))
        self.assertIsNone(report['sample']['same_order_countries'])

    def test_sampling_peers_compare_ordered_ids_depth_store_category_and_beijing_day(self):
        # 15:00 UTC and 15:59 UTC are the same Beijing day, 16:00 is the next day.
        start=24*3600+15*3600
        def seed(country,at,language='en',category='',collection='top-free',depth=2,ids=('1','2')):
            spec=dict(kind='chart',store='apple',country=country,language=language,collection=collection,category=category,depth=depth)
            target_id=add_observation_target(self.db,spec)['id']
            t=claim_observation(self.db,60,at,target_id,refresh=True)
            result=chart_result(t,[dict(id=app_id,app_id=app_id) for app_id in ids],b'raw','apple-rss-chart',
                                upstream_updated_at='1970-01-02T13:21:00Z')
            save_observation(self.db,self.cfg,t,result,now=at)
        seed('us',start)
        seed('gb',start+1)
        seed('gb',start+2,'fr')
        seed('ca',start+3,ids=('2','1'))
        seed('de',start+4,depth=3)
        seed('au',start+5,category='6015')
        seed('ie',start+6,collection='top-paid')
        seed('nz',start+3600)
        self.db.execute("UPDATE observation_targets SET depth=50 WHERE country='us'")
        report=charts.detail(self.db,'apple','us','en')
        sample=report['sample']
        self.assertEqual(sample['same_order_countries'],['gb'])
        self.assertEqual(sample['requested_depth'],2)
        self.assertEqual(sample['upstream_updated_at'],'1970-01-02T13:21:00Z')
        import hashlib
        self.assertEqual(sample['ordered_ids_sha256'],hashlib.sha256(b'1\n2').hexdigest())
        self.assertEqual(charts.detail(self.db,'apple','us','en',as_of=start)['sample']['same_order_countries'],[])

    def seed(self):
        at=time.time()-100
        target=add_observation_target(self.db,dict(kind='chart',store='apple',country='cn',language='zh-cn',collection='top-paid'))['id']
        self.db.execute("INSERT INTO observation_runs(target_id,observed_at,outcome,source,parser_version,coverage,returned_count) VALUES(%s,%s,'ok','fixture','v1','returned_chart_range',3)",(target,at))
        run=self.db.cursor.lastrowid
        for i in range(1,4):
            self.db.execute('INSERT INTO observation_items VALUES(%s,%s,%s,%s)',(run,str(i),i,json.dumps({'name':f'App {i}','developer':'Chart developer'})))
        self.db.execute('UPDATE observation_targets SET latest_success_id=%s WHERE id=%s',(run,target))
        return at

    def test_detail_includes_the_full_observed_range_and_market_scoped_metadata(self):
        at=self.seed()
        self.db.execute('INSERT INTO listings VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            ('apple','2','cn','zh-cn','available',at+1,at+1,0,json.dumps({'rating':4.8,'ratings':123,'price':6,'currency':'CNY','version':'2.0'}),'d'*64))
        self.db.execute('INSERT INTO listings VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
            ('apple','1','us','en','available',at,at,0,json.dumps({'price':999}),'e'*64))
        r=charts.detail(self.db,'apple','cn','zh-cn','top-paid',q='App 2')
        self.assertEqual(r['chart_count'],3);self.assertEqual(r['total'],1)
        self.assertEqual(r['items'][0]['position'],2)
        self.assertEqual(r['items'][0]['metadata']['currency'],'CNY')
        self.assertEqual(r['items'][0]['metadata_observed_at'],at+1)
        all_rows=charts.detail(self.db,'apple','cn','zh-cn','top-paid')
        self.assertIsNone(all_rows['sample'])
        self.assertEqual(all_rows['items'][0]['metadata'],{})
        self.assertEqual(charts.detail(self.db,'apple','cn','zh-cn','top-paid',offset=2)['items'][0]['position'],3)

    def test_historical_detail_excludes_later_app_metadata(self):
        at=self.seed()
        for t,rating in ((at-100,3.5),(at+20,4.9)):
            self.db.execute('INSERT INTO snapshots(store,app_id,country,language,observed_at,digest,raw_path,payload) VALUES(%s,%s,%s,%s,%s,%s,%s,%s)',
                ('apple','1','cn','zh-cn',t,'a'*64,'fixture.gz',json.dumps({'rating':rating})))
        r=charts.detail(self.db,'apple','cn','zh-cn','top-paid',as_of=at+10)
        self.assertEqual(r['items'][0]['metadata']['rating'],3.5)
        self.assertLess(r['items'][0]['metadata_observed_at'],r['latest_success']['observed_at'])
        with self.assertRaises(ValueError):charts.detail(self.db,'apple','cn','zh-cn',limit=500)

    def test_details_reuse_prices_and_category_in_the_saved_store_chart(self):
        at=self.seed()
        raw={'feed':{'entry':[{'id':{'attributes':{'im:id':'1'}},'im:price':{'attributes':{'amount':'6.00','currency':'CNY'}},
            'category':{'attributes':{'im:id':'6014','label':'Games'}}}]}}
        path=raw_save(self.cfg,json.dumps(raw).encode())
        self.db.execute("UPDATE observation_runs SET source='apple-rss-chart',raw_path=%s",(path,))
        result=charts.detail(self.db,'apple','cn','zh-cn','top-paid',cfg=self.cfg)
        row=result['items'][0]
        self.assertEqual(row['metadata']['price'],6)
        self.assertEqual(row['metadata']['category_id'],'6014')
        self.assertEqual(row['metadata_origin'],'chart')
        self.assertEqual(row['metadata_observed_at'],at)
