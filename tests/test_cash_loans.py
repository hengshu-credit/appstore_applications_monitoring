import json
import unittest
from unittest.mock import patch
from requests import Session

from appmon import app_groups
from appmon import cash_loans
from appmon.db import add_apps, key
from appmon.dispatcher import ready, run_batch
from appmon.intelligence import add_observation_target, claim_observation, save_observation
from appmon.keyword_stores import SearchResult
from appmon.keywords import add_targets, claim_target, save_search
from appmon.observation_stores import ObservationResult
from appmon.stores import Result
from appmon.monitor import save_result
from test_monitor import OceanBaseTestCase


class CashLoanTest(OceanBaseTestCase):
    def test_local_chart_and_keyword_candidates_require_verified_details(self):
        apple = dict(store='apple', country='mx', language='es')
        google = dict(store='google', country='th', language='th')
        add_observation_target(self.db, apple | dict(kind='chart', collection='top-free', category='6015'))
        chart = claim_observation(self.db, 60, 100)
        items = [dict(id=i, app_id=i, name='Finanzas') for i in ('12345', '23456')]
        save_observation(self.db, self.cfg, chart, ObservationResult(items, b'chart', 'fixture', 'range'), now=100)
        target = add_targets(self.db, [google | dict(keyword='เงินกู้')])['ids'][0]
        search = claim_target(self.db, 60, 100, target, refresh=True)
        save_search(self.db, self.cfg, search, SearchResult([dict(app_id='com.th.cash', name='Wallet')], b'kw', 'fixture'), now=100)
        self.assertFalse(self.db.execute('SELECT 1 FROM app_group_members').fetchone())
        self.assertTrue(ready(self.db, self.cfg, 'cash_loans', 101))
        from appmon.collection_lineage import queue_counts
        queued = queue_counts(self.db, self.cfg, 'all', 101)
        self.assertEqual(sum(r['n'] for r in queued if r['kind']=='cash_loans'),3)
        self.assertEqual(sum(r['n'] for r in queued if r['kind']=='pool'),0)

        class Store:
            session = Session()
            def fetch(self, job):
                descriptions = {'12345': 'Solicita tu préstamo personal desde la app.',
                                '23456': 'Calculadora de préstamos. Calcula tu cuota mensual.',
                                'com.th.cash': 'สมัครสินเชื่อส่วนบุคคลผ่านแอป'}
                return Result('ok', dict(name='Wallet', category_id='6015' if job['store']=='apple' else 'FINANCE',
                                         description=descriptions[job['app_id']]))

        with patch('appmon.stores.Client', return_value=Store()):
            for _ in range(3):
                self.assertEqual(run_batch(self.db, self.cfg, 'cash_loans')['ok'], 1)
        self.assertFalse(ready(self.db, self.cfg, 'cash_loans', 9999999999))
        rows = self.db.execute('SELECT g.name,m.* FROM app_group_members m JOIN app_groups g ON m.group_id=g.id ORDER BY store').fetchall()
        self.assertEqual([(r['name'], r['app_id'], r['country'], r['language']) for r in rows],
                         [('现金贷类APP','12345','mx','es'), ('现金贷类APP','com.th.cash','th','th')])
        self.assertEqual(self.db.execute('SELECT COUNT(*) n FROM watchlist').fetchone()['n'], 2)
        self.assertEqual(self.db.execute('SELECT app_id FROM app_permission_targets').fetchone()['app_id'], 'com.th.cash')
        event = self.db.execute("SELECT changes FROM events WHERE app_id='12345' AND kind='cash_loan_added'").fetchone()
        self.assertIn('préstamo', json.loads(event['changes'])['text'])
        member = rows[0]
        app_groups.remove_members(self.db, member['group_id'], {'ids':[member['id']]})
        job = apple | dict(app_id='12345', token='new')
        self.db.execute("UPDATE jobs SET token='new' WHERE app_id='12345'")
        save_result(self.db, self.cfg, job, Store().fetch(job))
        self.assertFalse(self.db.execute("SELECT 1 FROM app_group_members WHERE app_id='12345'").fetchone())

    def test_new_market_joins_renamed_group_once_and_preserves_existing_watch(self):
        scope = dict(store='google',app_id='com.example.wallet',country='ke',language='sw')
        group = app_groups.create(self.db, {'name':'现金贷类APP'})
        app_groups.update(self.db, group['id'], {'name':'借款观察','revision':group['revision']})
        with self.db:
            add_apps(self.db, [('google',scope['app_id'],None,None)], 'fixture')
            self.db.execute('''INSERT INTO watchlist(store,app_id,country,language,group_name,enabled,refresh_hours,created_at)
                VALUES(%s,%s,%s,%s,'客户自选',0,72,10)''',key(scope))
            cash_loans.queue(self.db, scope, [scope])
        self.assertFalse(ready(self.db,self.cfg,'cash_loans',100))
        self.db.execute("UPDATE watchlist SET enabled=1")
        for token in ('first','repeat'):
            self.db.execute('UPDATE jobs SET token=%s',(token,))
            save_result(self.db,self.cfg,scope | dict(token=token),Result('ok',dict(category='FINANCE',name='Mobi',description='Pata mkopo kupitia simu.')))
        self.assertEqual(self.db.execute('SELECT group_id FROM app_group_members').fetchall(),[{'group_id':group['id']}])
        self.assertEqual(self.db.execute('SELECT group_name,refresh_hours FROM watchlist').fetchone(),{'group_name':'客户自选','refresh_hours':72})
        self.assertEqual(self.db.execute("SELECT COUNT(*) n FROM events WHERE kind='cash_loan_added'").fetchone()['n'],1)
        self.assertEqual(self.db.execute('SELECT COUNT(*) n FROM app_groups').fetchone()['n'],1)


class CashLoanRulesTest(unittest.TestCase):
    def test_only_loan_queries_and_finance_detail_categories_qualify(self):
        self.assertTrue(cash_loans.loan_query('mejores préstamos'))
        self.assertFalse(cash_loans.loan_query('Sloane Square'))
        self.assertFalse(cash_loans.loan_query('credit card'))
        local = {'name':'Wallet','description':'Apply for a personal loan.','genre_ids':['6000','6015']}
        self.assertTrue(cash_loans.evidence('apple',local))
        self.assertFalse(cash_loans.evidence('google',local))
        self.assertFalse(cash_loans.evidence('apple',local | {'name':'Loan calculator'}))

    def test_finance_category_and_affirmative_cash_lending_context(self):
        for store, category, description, expected in [
            ('apple', 6015, 'Apply for a personal loan and receive funds in your bank account.', True),
            ('google', 'FINANCE', 'We connect borrowers with licensed personal loan lenders.', True),
            ('apple', 'Finance', '申请现金贷款，额度以审批结果为准。', True),
            ('google', 'FINANCE', 'Ajukan pinjaman tunai langsung dari aplikasi.', True),
            ('apple', 6015, 'Personal loans on Paytm\nLoan amount: ₹50,000 to ₹25,00,000\nLoan tenure: 6–60 months', True),
            ('apple', 6015, 'Apply for a personal loan without paperwork.', True),
            ('google', 'FINANCE', 'No ofrecemos préstamos personales.', False),
            ('apple', 6015, 'No otorgamos créditos. Solicita tu préstamo hipotecario.', False),
            ('google', 'FINANCE', 'We are not a lender. We connect borrowers with licensed lenders.', True),
            ('apple', 6015, 'Do not apply for loans through our app.', False),
            ('apple', 6015, 'Use our loan calculator. Loan amount: $5000. Loan tenure: 18 months.', False),
            ('apple', 6015, 'We provide loan calculators and amortization schedules.', False),
            ('apple', 6015, 'Pedí un préstamo personal online desde tu celular.', True),
            ('google', 'FINANCE', 'ให้บริการสินเชื่อรายย่อยผ่านแอป', True),
            ('google', 'FINANCE', '₹5 लाख तक का लोन प्राप्त करें।', True),
            ('google', 'FINANCE', 'Tunatoa mikopo ya simu.', True),
            ('apple', 6015, 'Solicita tu préstamo para comprar una vivienda.', False),
            ('apple', 6015, 'We provide loan repayment reminders.', False),
            ('apple', 6015, 'Ứng dụng hướng dẫn đăng ký khoản vay.', False),
            ('apple', 6015, 'No garantizamos la aprobación. No ofrecemos préstamos.', False),
            ('google', 'FINANCE', 'Montant du prêt : 30 000 XOF. Durée du prêt : 91 à 320 jours.', True),
            ('apple', 6015, 'Jumlah Pinjaman: RM1,500 – RM25,000. Tempoh Pinjaman: 180 hari.', True),
            ('google', 'FINANCE', 'Monto máximo del préstamo: Q 20,000. Plazo máximo de devolución: 120 días.', True),
            ('google', 'FINANCE', 'Monto del préstamo hipotecario: $80,000. Plazo: 180 meses.', False),
            ('google', 'FINANCE', 'Kredit onlayn: mikroqarz olish uchun ilovani yuklab oling.', True),
            ('google', 'FINANCE', 'Cung cấp dịch vụ vay cá nhân trực tuyến.', True),
            ('apple', 6015, 'Montante do empréstimo: Kz 60.000. Período de reembolso: 91 a 360 dias.', True),
            ('apple', 6015, 'Our banking app lets you pay bills and apply for loans.', False),
            ('google', 'FINANCE', "Calculez vos chances d’obtenir un prêt personnel.", False),
            ('apple', 6015, 'Apply for a loan and get the money in your bank account.', True),
            ('google', 'GAME', 'Apply for a personal loan.', False),
            ('apple', '6015', 'Learn how to apply for a personal loan.', False),
            ('google', 'FINANCE', 'We do not offer personal loans. Track your repayments.', False),
            ('apple', 6015, 'Calculate your monthly loan repayments.', False),
            ('apple', 6015, 'Apply for a home loan or a car loan.', False),
            ('google', 'FINANCE', 'Apply for a credit card. Read our loan news.', False),
        ]:
            with self.subTest(description=description):
                self.assertEqual(bool(cash_loans.evidence(store, {'category_id':category,'description':description})), expected)
