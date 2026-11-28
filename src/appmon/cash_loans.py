"""Discover local loan listings and promote verified offers to the cash-loan group."""
import re
import unicodedata
from html import unescape

from . import app_permissions
from .catalog import listing_category
from .db import key
from .watchlist_import import GROUP

FINANCE = {'apple': '6015', 'google': 'FINANCE'}
PENDING_JOBS = '''cash_loan_checks c JOIN jobs j USING(store,app_id,country,language)
    LEFT JOIN watchlist w USING(store,app_id,country,language)'''
PENDING = "c.state='pending' AND w.id IS NULL"
MARKET = 'store=%s AND app_id=%s AND country=%s AND language=%s'

# Local query terms find candidates. Only the stronger offer expressions below
# can promote one, and only after a successful detail lookup in that market.
LOAN = re.compile(
    r'\b(?:loans?|borrowing|cash advances?|pr[eé]stamos?|empr[eé]stimos?|pr[êe]ts?|'
    r'pinjaman|pinjol|pautang|utang|mkopo|mikopo|khoản vay|vay|займ\w*|за[её]м|'
    r'микрокредит\w*|несие|mikroqarz|qarz|लोन|ऋण|قرض|قروض|وام)\b|'
    r'贷款|貸款|借钱|借錢|สินเชื่อ|เงินกู้|กู้เงิน|ঋণ|ණය', re.I)

OFFER = re.compile(
    r'\b(?:apply for|get|obtain|request|offer|provides?)\s+(?:(?:a|an|your|our|instant|quick|online|cash|personal|money|mobile|short.term)\s+){0,5}(?:loans?|cash advances?)\b|'
    r'\bborrow (?:cash|money)\b|\b(?:connect|match)(?:s|es)? (?:you|borrowers) (?:with|to) (?:\w+ ){0,3}lenders\b|'
    r'\b(?:solicit[aeá]|solicitar|pide|pedir|pedí|obt[eé]n|ofrecemos) (?:(?:tu|su|un|el|un nuevo) )?(?:pr[eé]stamos?|cr[eé]dito personal)\b|'
    r'\b(?:solicite|solicitar|peça|oferecemos|oferecer) (?:(?:seu|um|o) )?empr[eé]stimos?\b|'
    r'\b(?:demandez|demander|obtenez|obtenir) (?:votre |un )?prêt\b|'
    r'\b(?:ajukan|mengajukan|dapatkan|mohon|memohon) pinjaman\b|\b(?:omba|pata) mkopo\b|\b(?:tunatoa|linalotoa) mikopo\b|'
    r'\b(?:mag-?apply (?:para )?sa|kumuha ng) (?:loan|pautang)\b|'
    r'\b(?:đăng ký|đề nghị) (?:khoản )?vay\b|cung cấp dịch vụ vay cá nhân|'
    r'\b(?:оформить|оформите|получить|получите) (?:быстрый |онлайн[- ])?(?:за[её]м|займ|микрокредит|кредит онлайн)\b|'
    r'\b(?:mikroqarz|onlayn qarz) (?:olish|oling)\b|'
    r'(?:申请|申請|提供|办理|辦理)(?:个人|個人|线上|線上|小额|小額|现金|現金|信用|消费|消費){0,3}(?:贷款|貸款)|'
    r'(?:สมัคร|ยื่นขอ|ขอรับ|ให้บริการ|ขอ)(?:ขอ)?(?:สินเชื่อ|เงินกู้)|'
    r'(?:लोन|ऋण) (?:के लिए आवेदन|प्राप्त करें)|(?:ঋণের|লোনের) জন্য আবেদন|(?:قرض|قروض) (?:شخصي )?آن لائن حاصل|'
    r'(?:احصل على|طلب) قرض', re.I)

EXCLUSION = re.compile(
    r'\b(?:not|never|cannot|calculators?|calculadoras?|simulateur|kalkulator|simulador|'
    r'mortgage|mortgages|auto loan|car loan|home loan|student loan|business loan|payday calculator|'
    r'learn how|how to|guide to|tutorial|tips for|compare rates only|hipotecari\w*|vehicular|'
    r'inmobiliario|vivienda|imobiliário|no (?:ofrecemos|solicite|solicitar|otorgamos)|consultez notre guide|ne propose pas|tidak|bukan|'
    r'loan (?:repayment reminders?|guides?|advice|news|tips|tracking)|hướng dẫn|pinjaman (?:rumah|mobil)|'
    r'pembiayaan rumah|housing loan|prêt immobilier|calculer|calculez|chances d[’\x27]obtenir|без выдачи|руководство)\b|'
    r"n['’]offre pas|do[n’']t|calcul du prêt|компания не|не выда[её]м|калькулятор|"
    r'计算器|計算機|计算工具|不提供|不发放|不發放|如何申请|如何申請|房贷|房貸|车贷|車貸|'
    r'เครื่องคำนวณ|ไม่ให้บริการ|สินเชื่อบ้าน|สินเชื่อรถ|không cung cấp|máy tính', re.I)

# A product disclosure needs both an actual amount and numeric credit terms
# near the loan wording; a currency symbol or APR elsewhere is insufficient.
AMOUNT_LABEL = (r'loan amounts?|monto (?:m[íá]xim[oa] |mínimo )?del préstamo|montant du prêt|'
                r'(?:montante|valor) do empréstimo|jumlah pinjaman|kiasi cha mkopo|сумма займа|贷款额度|貸款額度')
PRODUCT = re.compile(r'\b(?:personal loans?|préstamos? personales?|empréstimo pessoal|pinjaman tunai)\b|'
                     r'现金贷款?|現金貸款?|สินเชื่อส่วนบุคคล|' + AMOUNT_LABEL, re.I)
AMOUNT = re.compile(r'(?:[$₹€£₱฿]|(?:' + AMOUNT_LABEL + r')\s*[:：]?\s*(?:(?:from|de|hasta) )?'
                    r'(?:[A-Z]{1,3}\s*)?)\s*\d', re.I)
TERM = re.compile(r'\d\s*(?:months?|days?|meses|días?|dias?|jours?|mois|hari|bulan|дней|个月|個月|天|เดือน)\b|'
                  r'(?:APR|年化利率)\s*[:：]?\s*\d', re.I)
TOOL_TITLE = re.compile(r'calculators?|calculadoras?|simulateur|kalkulator|simulador|'
                        r'калькулятор|计算器|計算機|เครื่องคำนวณ|máy tính', re.I)
# A general-purpose bank's bare "apply for loans" can refer to a mortgage or
# vehicle loan. Require personal borrowing or disbursement wording nearby.
GENERIC_OFFER = re.compile(r'(?:apply for|get|obtain|request|offer|provides?) (?:a |your |our )?loans?|'
                           r'(?:solicit[aeá]|solicitar|pedir|pedí) (?:(?:un|tu|su|el) )?pr[eé]stamos?|'
                           r'(?:obtenez|obtenir|demandez|demander) (?:un |votre )?prêt', re.I)
CASH_CONTEXT = re.compile(r'\b(?:personal(?:es)?|personnel|cash|payday|pr[eé]stamos? en efectivo|dinero|'
                          r'argent|efectivo|salary advance|(?:bank|mobile) (?:account|wallet)|cuenta bancaria)\b', re.I)


def loan_query(term):
    return bool(LOAN.search(unicodedata.normalize('NFKC', term)))


def evidence(store, payload):
    category = FINANCE[store]
    secondary = store=='apple' and category in map(str, payload.get('genre_ids') or [])
    if listing_category(store, payload) != category and not secondary:
        return None
    if TOOL_TITLE.search(payload.get('name') or ''):
        return None
    for field in ('name', 'subtitle', 'summary', 'description'):
        value = payload.get(field)
        if not isinstance(value, str):
            continue
        value = unicodedata.normalize('NFKC', unescape(value))
        value = re.sub(r'<(?:br\b[^>]*|/p)>', '\n', value, flags=re.I)
        for sentence in re.split(r'[\n.!?;。！？；]+', value):
            sentence = ' '.join(sentence.split())
            match = OFFER.search(sentence)
            if not match or EXCLUSION.search(sentence):
                continue
            if GENERIC_OFFER.fullmatch(match[0]) and not CASH_CONTEXT.search(sentence+' '+(payload.get('name') or '')):
                continue
            return {'category': category, 'field': field, 'match': match[0],
                    'text': sentence[max(0, match.start()-90):match.end()+130]}
        for product in PRODUCT.finditer(value):
            start = max(0, product.start()-60)
            excerpt = value[start:product.end()+240]
            if AMOUNT.search(excerpt) and TERM.search(excerpt) and not EXCLUSION.search(excerpt):
                return {'category': category, 'field': field, 'match': product[0], 'text': excerpt.strip()}
    return None


def queue(db, target, apps):
    rows = sorted({(target['store'], a['app_id'], target['country'], target['language']) for a in apps})
    db.executemany('''INSERT INTO jobs(store,app_id,country,language) VALUES(%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE app_id=jobs.app_id''', rows)
    db.executemany('''INSERT INTO cash_loan_checks(store,app_id,country,language,state) VALUES(%s,%s,%s,%s,'pending')
        ON DUPLICATE KEY UPDATE state=cash_loan_checks.state''', rows)


def finish(db, market):
    db.execute("UPDATE cash_loan_checks SET state='checked' WHERE "+MARKET+" AND state='pending'", market)


def bind_group(db, identifier):
    db.execute("""INSERT INTO app_group_rules(rule_name,group_id) VALUES('cash_loans',%s)
        ON DUPLICATE KEY UPDATE group_id=app_group_rules.group_id""", (identifier,))


def owner(db, now):
    query = "SELECT g.* FROM app_group_rules r JOIN app_groups g ON g.id=r.group_id WHERE r.rule_name='cash_loans'"
    group = db.execute(query).fetchone()
    if not group:
        db.execute("""INSERT INTO app_groups(name,description,created_at,updated_at) VALUES(%s,'按当地商店金融分类与借款业务文案自动识别',%s,%s)
            ON DUPLICATE KEY UPDATE name=app_groups.name""", (GROUP, now, now))
        bind_group(db, db.execute('SELECT id FROM app_groups WHERE name=%s', (GROUP,)).fetchone()['id'])
        group = db.execute(query).fetchone()
    return group


def include(db, job, now):
    market = key(job)
    check = db.execute('SELECT state FROM cash_loan_checks WHERE '+MARKET+' FOR UPDATE', market).fetchone()
    if check and check['state'] in ('included', 'excluded'):
        return False
    group = owner(db, now)
    added = db.execute('''INSERT IGNORE INTO app_group_members(group_id,store,app_id,country,language,added_at)
        VALUES(%s,%s,%s,%s,%s,%s)''', (group['id'], *market, now)).rowcount
    db.execute('''INSERT INTO cash_loan_checks(store,app_id,country,language,state) VALUES(%s,%s,%s,%s,'included')
        ON DUPLICATE KEY UPDATE state='included' ''', market)
    if not added:
        return False
    db.execute('''INSERT INTO watchlist(store,app_id,country,language,group_name,created_at) VALUES(%s,%s,%s,%s,%s,%s)
        ON DUPLICATE KEY UPDATE id=watchlist.id''', (*market, group['name'], now))
    if job['store']=='google' and db.execute('SELECT enabled FROM watchlist WHERE '+MARKET, market).fetchone()['enabled']:
        app_permissions.enqueue(db, [job])
    db.execute('UPDATE app_groups SET updated_at=GREATEST(updated_at,%s) WHERE id=%s', (now, group['id']))
    return True
