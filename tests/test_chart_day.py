from datetime import date
import json
import time
from unittest.mock import patch

from appmon.chart_day import collect, plan, replay_finance, today
from appmon.observation_stores import ObservationResult
from test_monitor import OceanBaseTestCase


class ChartDayTest(OceanBaseTestCase):
    def test_missing_google_chart_covers_day_without_inventing_a_zero_rank_sample(self):
        key=('google','ad','ca','top-paid','')
        class Client:
            def fetch_observations(self, targets):
                return [ObservationResult([],b'','google-play-chart-rpc','chart_no_data_block')]
        with patch('appmon.chart_day.matrix',return_value=[key]):
            result=collect(self.db,self.cfg,'national','google',1,Client())
            self.assertEqual((result['unavailable'],result['saved'],result['errors']),(1,0,0))
            stats=plan(self.db,self.cfg,today(),'national','google')['stores']['google']
            self.assertEqual((stats['unavailable'],stats['observed'],stats['missing']),(1,0,0))
            self.assertEqual(collect(self.db,self.cfg,'national','google',1,Client())['batches'],0)

    def test_once_only_collects_gaps_and_preserves_paused_schedule(self):
        market = ('apple','mx','es','top-free','6015')
        db = self.db
        db.execute("""INSERT INTO observation_targets(kind,store,app_id,country,language,collection,category,enabled,due,depth)
            VALUES('chart','apple','','mx','es','top-free','6015',0,1234,50)""")
        class Client:
            def fetch_observation(self, t):
                return ObservationResult([dict(id='12345',app_id='12345',name='Wallet')],b'','apple-rss-chart','chart_source_limit')
        with patch('appmon.chart_day.matrix',return_value=[market]):
            self.assertEqual(plan(db,self.cfg,today(),'priority','all')['stores']['apple']['missing'],1)
            self.assertEqual(collect(db,self.cfg,'priority','all',1,Client())['saved'],1)
            self.assertEqual(collect(db,self.cfg,'priority','all',1,Client())['batches'],0)
        target=db.execute("SELECT enabled,due,depth FROM observation_targets").fetchone()
        self.assertEqual(target,dict(enabled=0,due=1234,depth=50))
        db.execute('DELETE FROM cash_loan_checks')
        now=time.time()
        payload=dict(name='Wallet',category_id=6015,description='Solicita tu préstamo personal hoy.')
        db.execute("""INSERT INTO listings(store,app_id,country,language,state,checked_at,last_success,misses,payload)
            VALUES('apple','12345','mx','es','available',%s,%s,0,%s)""",(now,now,json.dumps(payload)))
        result=replay_finance(db,today())
        self.assertEqual((result['queued'],result['reused_details'],result['added_to_group']),(1,1,1))
        self.assertEqual(replay_finance(db,today())['queued'],0)
        self.assertEqual(db.execute("SELECT COUNT(*) n FROM events WHERE kind='cash_loan_added'").fetchone()['n'],1)
        self.assertEqual(replay_finance(db,date(2020,1,1))['queued'],0)
