from concurrent.futures import ThreadPoolExecutor
import time
from email.utils import formatdate
import requests
from unittest.mock import patch
from types import SimpleNamespace
from appmon import collection_limits as limits
from appmon.db import connect
from appmon.stores import Client, CollectionDeferred, FetchError
from test_monitor import OceanBaseTestCase


class CollectionLimitsTest(OceanBaseTestCase):
    def test_transient_errors_only_hold_the_affected_store(self):
        now = int(time.time())
        for store, other, status, header in [
                ('google', 'apple', 502, 'invalid'),
                ('apple', 'google', 503, formatdate(now+1800, usegmt=True)),
                ('google', 'apple', 503, '1800'),
                ('apple', 'google', None, None)]:
            with self.subTest(store=store, status=status, header=header):
                self.db.execute('DELETE FROM schedules')
                client=Client(self.cfg,self.db)
                response=SimpleNamespace(status_code=status, headers={'Retry-After':header})
                with patch('time.time', return_value=now), patch.object(
                        client.session,'get',return_value=response,side_effect=None if status else requests.Timeout()):
                    with self.assertRaises(FetchError) as caught:
                        client.get(store,'https://example.com')
                delay=caught.exception.retry_after
                if status==503:
                    self.assertEqual(delay,1800)
                else:
                    self.assertGreater(delay,3)
                    self.assertLessEqual(delay,60)
                with patch('time.time', return_value=now+3):
                    self.assertEqual(limits.admission(self.db,self.cfg,other),0)
                    with patch('appmon.stores.time.sleep',side_effect=AssertionError('worker held during store cooldown')), patch.object(client.session,'get') as send:
                        with self.assertRaises(CollectionDeferred):
                            client.get(store,'https://example.com')
                        send.assert_not_called()
                with patch('time.time',return_value=now+delay+1):
                    self.assertEqual(limits.admission(self.db,self.cfg,store),0)

    def test_cooling_store_cannot_monopolize_priority_dispatch_or_target_claims(self):
        from appmon import dispatcher
        from appmon.keywords import add_targets
        from appmon.target_batches import claim_targets
        market=dict(country='us',language='en',keyword='credit')
        add_targets(self.db,[market|{'store':'google'}],initial_due=-10,record_page=False)
        add_targets(self.db,[market|{'store':'apple'}])
        client=Client(self.cfg,self.db)
        with patch.object(client.session,'get',return_value=SimpleNamespace(status_code=503,headers={})):
            with self.assertRaises(FetchError): client.get('google','https://example.com')
        self.assertEqual(dispatcher.choose_batch(self.db,self.cfg),('keywords',None))
        rows=claim_targets(self.db,'keyword_targets',600,1)
        self.assertEqual([r['store'] for r in rows],['apple'])
        self.assertFalse(dispatcher.ready(self.db,self.cfg,'keywords',time.time()))

    def test_fresh_chart_claim_prioritizes_overall_and_finance_with_other_turns(self):
        from appmon.intelligence import add_observation_target
        from appmon.target_batches import claim_targets
        market=dict(store='apple',country='us',language='en',kind='chart')
        for category in ('6000','6015','','6001','6002','6003'):
            add_observation_target(self.db,market|{'category':category})
        self.db.execute("UPDATE observation_targets SET due=1 WHERE category='6003'")
        self.db.execute("UPDATE observation_targets SET due=-3 WHERE category='6002'")
        def next_chart():
            return claim_targets(self.db,'observation_targets',600,1,'chart')[0]['category']
        self.assertEqual([next_chart() for _ in range(4)],['6002','6015','','6003'])

    def test_daily_defaults_and_persisted_operator_overrides(self):
        self.assertEqual(self.cfg['collector_concurrency'],2)
        fresh=limits.settings(self.db,self.cfg)
        self.assertEqual((fresh['global_interval_seconds'],fresh['apple_interval_seconds'],fresh['google_interval_seconds']),(1.5,2,2.5))
        # Even deployments retaining 20-call batches have capacity for 312 Google boards per market. Each Apple RSS
        # board needs an individual request.
        self.assertGreater(86400/fresh['global_interval_seconds'],23975+250*16)
        self.assertGreater(86400/fresh['apple_interval_seconds'],23975)
        limits.save(self.db,self.cfg,{'global_interval_seconds':8,'daily_request_limit':5000})
        limits.save(self.db,self.cfg,{'paused':True})
        changed=limits.settings(self.db,self.cfg|{'apple_interval_seconds':4})
        self.assertEqual((changed['global_interval_seconds'],changed['daily_request_limit'],changed['apple_interval_seconds'],changed['paused']),
                         (8,5000,4,True))

    def test_waiting_request_is_cancelled_when_task_pauses(self):
        from appmon.keywords import add_targets
        from appmon.task_logs import execution
        from appmon.collection_tasks import control_tasks
        add_targets(self.db,[dict(store='google',country='us',language='en',keyword='test')])
        identifier=self.db.execute('SELECT id FROM keyword_targets').fetchone()['id']
        client=Client(self.cfg,self.db)
        limits.admission(self.db,self.cfg,'google')
        def pause(_):
            control_tasks(self.db,{'action':'pause','tasks':[dict(resource='keywords',id=identifier)]})
        with execution(self.db,client,'keywords',identifier,'test'):
            with patch('appmon.stores.time.sleep',side_effect=pause),patch.object(client.session,'get') as send:
                with self.assertRaises(FetchError):client.get('google','https://example.com')
                send.assert_not_called()
        self.assertIsNone(client.request_guard)

    def test_parallel_workers_share_both_store_budget_and_live_settings(self):
        limits.save(self.db,self.cfg,{'global_interval_seconds':10})
        def attempt(store):
            db=connect(self.cfg,initialize=False)
            try: return limits.admission(db,self.cfg,store)
            finally: db.close()
        with patch('appmon.collection_limits.time.time',return_value=100):
            with ThreadPoolExecutor(max_workers=4) as pool:
                result=list(pool.map(attempt,['google','apple','google','apple']))
        self.assertEqual(sorted(result),[0,10,10,10])
        limits.save(self.db,self.cfg,{'paused':True})
        self.assertIsNone(attempt('apple'))
        for value in (0,float('nan'),float('inf'),True,90000):
            with self.assertRaises(ValueError):limits.save(self.db,self.cfg,{'global_interval_seconds':value})

    def test_cooldown_rechecks_waiters_without_prebooking_slots(self):
        with patch('appmon.collection_limits.time.time',return_value=100):
            self.assertEqual(limits.admission(self.db,self.cfg,'google'),0)
            self.assertGreater(limits.admission(self.db,self.cfg,'apple'),0)
            self.assertEqual(limits.cooldown(self.db,self.cfg,'google',1800),1800)
        with patch('appmon.collection_limits.time.time',return_value=106):
            self.assertEqual(limits.admission(self.db,self.cfg,'apple'),1794)
        with patch('appmon.collection_limits.time.time',return_value=1900):
            self.assertEqual(limits.admission(self.db,self.cfg,'apple'),0)

    def test_paused_client_sends_no_request_and_429_cools_other_store(self):
        client=Client(self.cfg,self.db)
        limits.save(self.db,self.cfg,{'paused':True})
        with patch.object(client.session,'get') as send:
            with self.assertRaises(FetchError):client.get('google','https://example.com')
            send.assert_not_called()
        limits.save(self.db,self.cfg,{'paused':False})
        with patch.object(client.session,'get',return_value=SimpleNamespace(status_code=429,headers={'Retry-After':'1800'})):
            with self.assertRaises(FetchError) as caught:client.get('google','https://example.com')
        self.assertEqual(caught.exception.retry_after,1800)
        self.assertGreater(limits.admission(self.db,self.cfg,'apple'),1790)
